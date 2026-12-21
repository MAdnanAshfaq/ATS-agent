"""ai_text_detector.py - does a text read as AI-written? Measured on this server.

Two open RoBERTa classifiers (8-bit ONNX, about 126 MB each) run on the CPU, so no
text leaves the server and no API key or notebook is needed:

- "general": the verdict shown to the user. On our samples it called every AI text
  AI and most human texts human.
- "strict":  trained on many generators; it also flags a good share of real human
  writing, so it is a second opinion, never the verdict alone.

The models load in a separate short-lived process, one at a time: the web worker
lives in 512 MB and must get the memory back. They are downloaded once (pinned
revision, checksum verified). `python ai_text_detector.py --download` does that at
build time.

Detectors make mistakes, mostly on short text. A score is an estimate, not proof.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MODELS = {
    "general": {
        "repo": "hbhanushali/fakespot-ai-detector-onnx", "rev": "e2fddfefe101446f4626061424e156c9058092e0",
        "files": {"onnx/model_quantized.onnx": "281ef30951446c20ef87a2dc3f37d8c68d17a241fee6b57adc13b78d162cd563",
                  "tokenizer.json": "4bf7b274c877a8143bc7f24e0423191a4250428c4e78055a77b921f61efc367d"}},
    "strict": {
        "repo": "onnx-community/tmr-ai-text-detector-ONNX", "rev": "b9aa251e5bcda7e429fcc936767d921435945b60",
        "files": {"onnx/model_quantized.onnx": "a1ff8a917090467375ceaf47667459e431217d5691df463c57b7194624f3ff79",
                  "tokenizer.json": "1f33749d010b4d63908e5c174c341622cb45039dd73a139dcd95bd74cc7e304b"}},
}
MAX_TOKENS = 512
WINDOW_WORDS = 300        # longer texts are scored in windows and averaged
RELIABLE_WORDS = 80       # below this a detector is close to guessing
IDLE_SECONDS = 45         # the process gives its memory back after this long unused
NEEDED_MB = 250           # one loaded model plus its Python process


class DetectorUnavailable(RuntimeError):
    """The detector cannot run right now; the message says why."""


def models_dir() -> Path:
    return Path(os.getenv("DETECTOR_MODEL_DIR") or Path(__file__).parent / "models_cache")


def windows(text: str) -> list[str]:
    words = str(text or "").split()
    if len(words) <= WINDOW_WORDS:
        return [str(text or "").strip()]
    n = -(-len(words) // WINDOW_WORDS)
    size = -(-len(words) // n)
    return [" ".join(words[i:i + size]) for i in range(0, len(words), size)]


# ── Model files ──────────────────────────────────────────────────────────────
def _fetch(name: str) -> Path:
    """The model's folder, downloading what is missing."""
    import httpx
    spec = MODELS[name]
    folder = models_dir() / name
    folder.mkdir(parents=True, exist_ok=True)
    for file, sha in spec["files"].items():
        dest = folder / Path(file).name
        if dest.exists():
            continue
        tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.part")
        digest = hashlib.sha256()
        try:
            url = f"https://huggingface.co/{spec['repo']}/resolve/{spec['rev']}/{file}"
            with httpx.stream("GET", url, follow_redirects=True, timeout=60.0) as r:
                r.raise_for_status()
                with open(tmp, "wb") as out:
                    for chunk in r.iter_bytes(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
            if digest.hexdigest() != sha:
                raise DetectorUnavailable(f"downloaded detector file {file} is not the expected one")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    return folder


# ── The scoring process ──────────────────────────────────────────────────────
def _worker() -> None:
    """Reads {"model", "texts"} lines on stdin, writes {"scores"} lines on stdout."""
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer
    out = sys.stdout
    sys.stdout = sys.stderr          # nothing else may write into the protocol
    loaded, session, tok, inputs = None, None, None, []
    for line in sys.stdin:
        try:
            job = json.loads(line)
            if job["model"] != loaded:
                session = tok = None      # free the first model before loading the next
                folder = _fetch(job["model"])
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.enable_cpu_mem_arena = False
                session = ort.InferenceSession(str(folder / "model_quantized.onnx"), opts, providers=["CPUExecutionProvider"])
                tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
                tok.no_padding()
                tok.enable_truncation(MAX_TOKENS)
                inputs, loaded = [i.name for i in session.get_inputs()], job["model"]
            scores = []
            for text in job["texts"]:
                ids = tok.encode(text).ids
                feed = {"input_ids": np.array([ids], dtype=np.int64), "attention_mask": np.ones((1, len(ids)), dtype=np.int64)}
                z = session.run(None, {k: v for k, v in feed.items() if k in inputs})[0][0]
                e = np.exp(z - z.max())
                scores.append(float(e[1] / e.sum()))     # both models: label 1 = AI
            reply = {"scores": scores}
        except Exception as exc:
            loaded = None
            reply = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        out.write(json.dumps(reply) + "\n")
        out.flush()


_LOCK = threading.Lock()
_PROC: Optional[subprocess.Popen] = None
_LAST_USE = 0.0


def _stop() -> None:
    global _PROC
    proc, _PROC = _PROC, None
    if proc and proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


atexit.register(_stop)


def _reap() -> None:
    while True:
        time.sleep(5)
        with _LOCK:
            if _PROC is None:
                return
            if time.time() - _LAST_USE > IDLE_SECONDS:
                _stop()
                return


def _check_memory() -> None:
    from browser_guard import memory_limit_mb, memory_used_mb
    limit, used = memory_limit_mb(), memory_used_mb()
    if limit and used is not None and limit - used < NEEDED_MB:
        raise DetectorUnavailable("the server is busy with another job right now; try again in a minute")


def _ask(model: str, texts: list[str], timeout: float) -> list[float]:
    global _PROC, _LAST_USE
    if not _LOCK.acquire(timeout=timeout):
        raise DetectorUnavailable("the detector is busy; try again in a moment")
    try:
        if _PROC is None or _PROC.poll() is not None:
            _check_memory()
            env = {k: v for k, v in os.environ.items() if not re.search(r"KEY|SECRET|PASSWORD|TOKEN|DATABASE", k, re.I)}
            _PROC = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--worker"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", env=env)
            threading.Thread(target=_reap, daemon=True).start()
        proc = _PROC
        killer = threading.Timer(timeout, proc.kill)     # a stuck process must not hold the request
        killer.start()
        try:
            proc.stdin.write(json.dumps({"model": model, "texts": texts}) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
        except OSError as exc:
            raise DetectorUnavailable(f"the detector stopped ({exc})")
        finally:
            killer.cancel()
        _LAST_USE = time.time()
        if not line:
            _stop()
            raise DetectorUnavailable("the detector could not start or ran out of time")
        reply = json.loads(line)
        if "error" in reply:
            _stop()
            raise DetectorUnavailable(reply["error"])
        return reply["scores"]
    finally:
        _LOCK.release()


# ── Public API ───────────────────────────────────────────────────────────────
def score(texts: list[str], model: str = "general", timeout: float = 90.0) -> list[float]:
    """P(AI) from 0 to 1 for each text. Raises DetectorUnavailable."""
    parts = [windows(t) for t in texts]
    flat = [w for p in parts for w in p]
    if not flat:
        return []
    got = iter(_ask(model, flat, timeout))
    out = []
    for p in parts:
        weights = [max(1, len(w.split())) for w in p]
        out.append(sum(next(got) * w for w in weights) / sum(weights))
    return out


def detect(text: str) -> dict:
    """Both opinions on one text, in the shape the AI Lab page shows."""
    general, strict = score([text])[0], score([text], "strict")[0]
    ai = round(general * 100, 1)
    words = len(text.split())
    note = "Short text: detectors are often wrong below about 80 words, so treat this as a hint." if words < RELIABLE_WORDS else \
        ("The two detectors disagree; the strict one also flags a lot of real human writing." if (general < .5) != (strict < .5) else "")
    return {"ai_probability": ai, "human_probability": round(100 - ai, 1), "verdict": "AI" if ai >= 50 else "Human",
            "label": "AI-Generated" if ai >= 50 else "Likely Human", "model": "Built-in detector (runs on this server)",
            "classifier_prob": ai, "strict_prob": round(strict * 100, 1), "note": note, "words": words}


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker()
    elif "--download" in sys.argv:
        for _name in MODELS:
            print("AI text detector ready:", _fetch(_name))
