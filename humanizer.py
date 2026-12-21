"""humanizer.py - rewrite AI-sounding text so it reads like a person wrote it, and check that it does.

One prompt saying "sound human, vary sentence length" does not work: measured on the
detector, its output still scored 94% AI. What this module does instead:

1. One model call writes several ways to say every sentence, in the movement of
   passages real people wrote (or of the user's own writing).
2. Code throws away every alternative that changes a number, name, tool or
   placeholder, or that looks sloppy (abbreviations, no capital, no full stop).
3. A second model call reads the rest next to the original and strikes every one that
   adds, loses or garbles something.
4. The detectors on this server (ai_text_detector) pick, among the approved ones, the
   combination that reads most human. That search costs no model calls.

The result carries the score before and after. A sentence with no acceptable
alternative stays as it was. No tricks that would hurt the reader or an ATS: no typos
on purpose, look-alike letters or hidden characters.

The score is measured on the detectors the search optimizes, so it flatters the result:
in testing a third detector that took no part (ModernBERT) still called rewrites AI.
"""
from __future__ import annotations

import json
import math
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

DATA = Path(__file__).parent / "data"
MAX_CHARS = 9000
CHUNK_UNITS = 14          # sentences (or bullets) rewritten and searched together
CHUNK_WORDS = 260         # the detector reads about this much at once
ALTERNATIVES = 6
MAX_ROUNDS = 2            # calls for alternatives per chunk
TARGET = 0.30             # mean of the detectors; plenty of human writing scores higher
BUDGET_SECONDS = 110.0
MIN_CALL_SECONDS = 12.0   # do not start a model call that cannot finish

STYLES = {
    "professional": "It goes to an employer: polite and competent, in the plain words a person uses with a colleague they respect. "
                    "No slang and no chattiness.",
    "conversational": "Relaxed and direct, the way the person would say it out loud. Contractions are welcome.",
    "academic": "Careful and precise, in the writer's own voice. Keep the terms of the field and any hedging that carries meaning.",
}

_BULLET = re.compile(r"^\s*(?:[•·▪▸►*\-–]|\d+[.)])\s+")


# ── Facts: what a rewrite may not touch ──────────────────────────────────────
_NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}
_NUMBER_WORDS.update({w: str(10 * i) for i, w in enumerate("ten twenty thirty forty fifty sixty seventy eighty ninety".split(), 1)})
_NUM = re.compile(r"[$€£]?\d[\d,]*(?:\.\d+)?")


def numbers(text: str) -> set[str]:
    return {n.strip("$€£").replace(",", "").rstrip(".") for n in _NUM.findall(text or "")}


def _word_numbers(text: str) -> set[str]:
    return {_NUMBER_WORDS[w] for w in re.findall(r"[a-z]+", (text or "").lower()) if w in _NUMBER_WORDS}


_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+#./&-]*[A-Za-z0-9+#]|[A-Z]")
_SENTENCE_START = re.compile(r"(?:(?:^|\n)\s*(?:(?:[•·▪▸►*\-–]|\d+[.)])\s*)?|[.!?:;]\s+|[\"“(\[])$")
_PLAIN_CAPS = {"I", "I'm", "I've", "OK", "Hi", "Hello", "Dear", "Mr", "Ms", "Dr", "PS", "TL", "DR"}


def names(text: str) -> dict[str, str]:
    """Names, tools and acronyms: {lowercase: as written}. A capital at the start of a
    sentence proves nothing, so only words with a capital elsewhere count there."""
    out = {}
    for m in _TOKEN.finditer(text or ""):
        w = m.group(0).rstrip(".-/")
        if not w or w in _PLAIN_CAPS:
            continue
        inner = any(c.isupper() for c in w[1:]) or any(c.isdigit() for c in w)
        if inner or (w[0].isupper() and len(w) > 1 and not _SENTENCE_START.search(text[max(0, m.start() - 6):m.start()])):
            out[w.lower()] = w
    return out


def _lines(text: str) -> list[str]:
    return [l for l in (text or "").splitlines() if l.strip()]


def is_list(text: str) -> bool:
    ls = _lines(text)
    return bool(ls) and sum(bool(_BULLET.match(l)) for l in ls) >= max(1, len(ls) * 0.6)


def fact_problems(original: str, new: str) -> list[str]:
    """Why a version is not acceptable; [] when every fact is intact."""
    why = []
    have, want = numbers(new), numbers(original)
    lost = want - have - _word_numbers(new)
    added = have - want - _word_numbers(original)
    if lost:
        why.append("left out the number(s) " + ", ".join(sorted(lost)))
    if added:
        why.append("added the number(s) " + ", ".join(sorted(added)))
    low = new.lower()
    was = names(original)
    # "Building Information Modeling (BIM)" may become "BIM": the short form says it.
    spelled = set()
    for a in names(new).values():
        if a.isupper() and 2 <= len(a) <= 6 and a in original:
            long = re.search(r"\b" + r"[ -]".join(c + r"[a-z]+" for c in a if c.isalpha()) + r"\b", original)
            spelled |= set(re.split(r"[ -]", long.group(0).lower())) if long else set()
    gone = [w for k, w in was.items() if k not in low and k not in spelled]
    if gone:
        why.append("left out " + ", ".join(gone[:8]))
    old_low = original.lower()
    fresh = [w for k, w in names(new).items() if k not in old_low]
    if fresh:
        why.append("added " + ", ".join(fresh[:8]))
    held = [p for p in re.findall(r"\[[^\]\n]{2,40}\]", original) if p not in new]
    if held:
        why.append("left out " + ", ".join(held))
    return why


_SLOPPY = re.compile(r"(?:^|\s)&(?:\s|$)|\b(?:yrs?|exp|infra|etc|gonna|wanna|kinda|stuff|lol|btw|tbh)\b|\.\.\.|!!|[\u200b-\u200f]", re.I)


def keeps_substance(original: str, new: str) -> bool:
    """Without the model's reading, only alternatives that stay close are trusted."""
    from resume_rules import _content_words
    words = _content_words(original)
    return not words or len(words & _content_words(new)) / len(words) >= 0.5


def sloppy(original: str, new: str) -> bool:
    """An alternative that could not be sent to anyone as it is."""
    return (not new or not (new[0].isupper() or new[0].isdigit() or new[0] in "$[\"\u201c") or new[-1] not in ".!?"
            or len(new.split()) < min(4, len(original.split())) or len(new.split()) > len(original.split()) * 1.6 + 8
            or any(len(m.group(0)) and m.group(0).lower() not in original.lower() for m in _SLOPPY.finditer(new)))


# ── Style signals that need no model ─────────────────────────────────────────
def _banned() -> list[str]:
    try:
        return list(json.loads((DATA / "ai_tells.json").read_text(encoding="utf-8")).get("banned_words") or [])
    except Exception:
        return []


def tells(text: str) -> list[str]:
    low = (text or "").lower()
    return [w for w in _banned() if w not in ("dynamic", "cornerstone") and re.search(r"\b" + re.escape(w) + r"\b", low)]


def rhythm(text: str) -> float:
    """How uneven the sentence lengths are (0 = all the same)."""
    n = [len(s.split()) for s in re.split(r"[.!?\n]+", text or "") if s.strip()]
    if len(n) < 2:
        return 0.0
    mean = sum(n) / len(n)
    return (sum((x - mean) ** 2 for x in n) / len(n)) ** 0.5 / mean


def choppiness(parts: list[str]) -> float:
    """Detectors reward a string of tiny sentences and "I ... I ... I"; readers do not."""
    if len(parts) < 3:
        return 0.0
    sents = [s for p in parts for s in re.split(r"(?<=[.!?])\s+", p) if s]
    short = sum(len(s.split()) < 6 for s in sents) / len(sents)
    first = [s.split()[0].lower() for s in sents]
    runs = sum(a == b == c for a, b, c in zip(first, first[1:], first[2:]))
    return 4.0 * max(0.0, short - 0.25) + 0.8 * runs


# ── Text <-> sentences ───────────────────────────────────────────────────────
_ABBREV = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|Inc|Ltd|Co|Corp|No|e\.g|i\.e|U\.S)|\b[A-Z])\.$")


def _sentences(line: str) -> list[str]:
    out: list[str] = []
    for s in re.split(r"(?<=[.!?])\s+(?=[\"\u201c(\[]?[A-Z0-9])", line.strip()):
        if out and _ABBREV.search(out[-1]):
            out[-1] += " " + s
        else:
            out.append(s)
    return [s for s in out if s]


def units(text: str) -> list[dict]:
    """The text as pieces that are rewritten one by one. "lead" is what stands before
    each (space, line breaks, bullet mark), so joining gives the same layout back.
    A bullet is one piece; a heading or greeting without a full stop is left alone."""
    out: list[dict] = []
    gap = ""
    for line in text.strip().splitlines():
        if not line.strip():
            gap += "\n"
            continue
        mark = _BULLET.match(line)
        start = ("\n" + gap if out else "") + (mark.group(0) if mark else "")
        gap = ""
        body = line[mark.end():].strip() if mark else line.strip()
        pieces = [body] if mark else _sentences(body)
        for k, s in enumerate(pieces):
            fixed = len(s.split()) < 4 or (not mark and len(pieces) == 1 and s[-1] not in ".!?" and len(s.split()) < 12)
            out.append({"lead": start if k == 0 else " ", "text": s, "bullet": bool(mark), "fixed": fixed})
    return out


def join(us: list[dict], texts: list[str]) -> str:
    return "".join(u["lead"] + t for u, t in zip(us, texts)).strip()


def chunks(us: list[dict]) -> list[list[dict]]:
    out: list[list[dict]] = []
    n = 0
    for u in us:
        w = len(u["text"].split())
        if not out or len(out[-1]) >= CHUNK_UNITS or n + w > CHUNK_WORDS:
            out.append([])
            n = 0
        out[-1].append(u)
        n += w
    return out


# ── Prompts ──────────────────────────────────────────────────────────────────
def samples() -> list[str]:
    try:
        return [s["text"] for s in json.loads((DATA / "human_samples.json").read_text(encoding="utf-8"))["samples"]]
    except Exception:
        return []


def alternatives_prompt(us: list[dict], style: str, shown: list[str], own_voice: bool, avoid: Optional[list[str]] = None) -> str:
    listed = "\n".join(f"{i + 1}. {u['text']}" for i, u in enumerate(us) if not u["fixed"])
    context = "\n\nThe other sentences of the text, for context only: " + " ".join(u["text"] for u in us if u["fixed"]) \
        if any(u["fixed"] for u in us) else ""
    whose = "the person this text is for. Sound like them" if own_voice else "different real people"
    bullets = "\n- These are resume bullets: no \"I\", no \"we\". Start with a past-tense verb for what was done (\"Built\", \"Cut\"), never with an -ing word." if any(u["bullet"] for u in us) else ""
    fix = "\n- Earlier versions were rejected. Do not repeat this: " + "; ".join(dict.fromkeys(avoid)) if avoid else ""
    joined = "\n\n".join(shown)
    return f"""Below are passages written by {whose}.

PASSAGES (take how they move, never what they say):
{joined}

Each numbered SENTENCE below was written by a machine for a real person. For each one write {ALTERNATIVES} ways that person would
really put it, moving like the passages. {STYLES.get(style, STYLES["professional"])}

Make the {ALTERNATIVES} truly different in where they start, how long they are and how they are built:
1. short and plain
2. as said out loud across a table, joined with "and", "but" or "so"
3. starting from the thing, the time or the problem instead of the person
4. split into two sentences of very different length
5. one long sentence that runs on a little, the way people talk when there is more to say
6. direct, with the simplest words possible

Rules:
- Same facts, same strength: keep every number, name, tool and claim of the sentence. "Helped" stays helped, "led" stays led. Add no
  fact, reason, opinion or feeling. Keep [placeholders] as they are.
- Ordinary words. Never "leverage", "insights", "drive", "commitment to", "crucial", "essential", "ensure", "seamless". A phrase that only
  praises may shrink to a few plain words, but the sentence must still say something true and useful.
- Complete, correct sentences that start with a capital and end with a full stop. No abbreviations the original does not use, no slang.
- They are read one after the other, so each must follow from the one before.{bullets}{fix}

SENTENCES:
{listed}{context}

Return JSON: {{"1": ["...", ...], "2": [...]}} using the sentence numbers above."""


def check_prompt(us: list[dict], options: list[list[str]]) -> str:
    rows = "\n".join(f"{i + 1}. ORIGINAL: {u['text']}\n" + "\n".join(f"   {i + 1}{chr(97 + k)}. {t}" for k, t in enumerate(ts))
                     for i, (u, ts) in enumerate(zip(us, options)) if ts)
    return f"""Below each ORIGINAL sentence are other ways to say it. List the ones that must not be used, because they:
- state a fact, duty, result, reason, opinion or feeling the ORIGINAL does not state or clearly imply;
- make a claim clearly stronger or weaker, or drop a concrete fact (a tool, a task, a result, who it was for);
- are ungrammatical, meaningless on their own, or too casual to send to an employer.
Plainer words are fine. Dropping praise and filler ("dedicated", "rigorous", "innovative") is fine. A different order is fine.
Do not report style. Usually most are fine.

{rows}

Return JSON: {{"reject": {{"<id like 2c>": "<why, max 8 words>"}}}} or {{"reject": {{}}}}."""


# ── The engine ───────────────────────────────────────────────────────────────
def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)      # near 0 or 1 the raw score hides which text is better
    return math.log(p / (1 - p))


def _tidy(value: Any, original: str) -> str:
    text = re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""
    text = _BULLET.sub("", text)
    if not re.search(r"[—–]", original):
        text = re.sub(r"\s*—\s*|\s+–\s+", ", ", text)
    return text


class _Chunk:
    """One stretch of text: its alternatives and the best combination so far."""

    def __init__(self, us: list[dict]):
        self.us = us
        self.options: list[list[str]] = [[] for _ in us]
        self.texts = [u["text"] for u in us]
        self.avoid: list[str] = []

    def sift(self, raw: Any) -> list[list[str]]:
        """The new alternatives that keep the facts and could be sent as they are."""
        out: list[list[str]] = [[] for _ in self.us]
        for i, u in enumerate(self.us):
            got = raw.get(str(i + 1)) if isinstance(raw, dict) and not u["fixed"] else None
            for value in got if isinstance(got, list) else []:
                t = _tidy(value, u["text"])
                if u["bullet"] and u["text"][-1] not in ".!?":
                    t = t.rstrip(".") + "."
                if t in self.options[i] + out[i] or sloppy(u["text"], t):
                    continue
                if u["bullet"] and re.match(r"(?:I|We|My|[A-Z][a-z]+ing)\b", t):
                    continue
                why = fact_problems(u["text"], t)
                if why:
                    self.avoid += why
                    continue
                out[i].append(t)
        return out

    def choices(self, i: int) -> list[str]:
        return self.options[i] or [self.us[i]["text"]]

    def finished(self, texts: list[str]) -> str:
        shown = [t.rstrip(".") if u["bullet"] and u["text"][-1] not in ".!?" else t for u, t in zip(self.us, texts)]
        return join(self.us, shown)


def humanize(text: str, *, llm: Callable[[str, float], Any], score: Callable[[list[str], str], list[float]],
             style: str = "professional", voice: str = "", budget: float = BUDGET_SECONDS,
             rng: Optional[random.Random] = None, clock: Callable[[], float] = time.time) -> dict:
    """llm(prompt, temperature) -> parsed JSON or None. score(texts, model) -> P(AI) list,
    raising when the detector cannot run. Returns the result with its measurements."""
    rng = rng or random.Random()
    end = clock() + budget
    text, voice = text.strip(), voice.strip()
    pool = samples()
    state: dict = {"on": True, "why": "", "tried": 0, "unread": False, "error": "", "sec": 0.0}

    def ask(prompt: str, temperature: float) -> Any:
        try:
            return llm(prompt, temperature)
        except Exception as exc:
            state["error"] = str(exc)
            return None

    def measure(texts: list[str], model: str) -> Optional[list[float]]:
        if not state["on"]:
            return None
        began = clock()
        try:
            got = score(texts, model)
            state["sec"] = (clock() - began) / max(1, len(texts))
            return got
        except Exception as exc:
            state["on"], state["why"] = False, str(exc)
            return None

    def affordable(most: int, seconds: float) -> int:
        """How many texts can be scored in that time: a small server is ~10x slower than a PC."""
        return most if state["sec"] <= 0 else max(1, min(most, int(seconds / state["sec"])))

    def search(c: _Chunk, until: float) -> None:
        """Best combination: a few random starts, then one sentence at a time."""
        seen: dict[str, tuple[float, list[str]]] = {}

        def cost(candidates: list[list[str]]) -> list[float]:
            got = measure([c.finished(t) for t in candidates], "strict")
            out = [(_logit(p) if got else 3 * len(tells(" ".join(t))) - 4 * rhythm(" ".join(t))) + choppiness(t)
                   for t, p in zip(candidates, got or [0.0] * len(candidates))]
            for t, v in zip(candidates, out):
                seen[" ".join(t)] = (v, t)
            state["tried"] += len(candidates)
            return out

        n = len(c.us)
        starts = [[rng.choice(c.choices(i)) for i in range(n)] for _ in range(affordable(6, (until - clock()) * 0.4))]
        if all(t in c.choices(i) for i, t in enumerate(c.texts)):
            starts.append(list(c.texts))
        values = cost(starts)
        best = min(range(len(starts)), key=values.__getitem__)
        current, value = starts[best], values[best]
        for _ in range(3):
            improved = False
            for i in rng.sample(range(n), n):
                others = [t for t in c.choices(i) if t != current[i]]
                if not others or clock() > until:
                    continue
                others = rng.sample(others, affordable(len(others), until - clock()))
                tries = [current[:i] + [t] + current[i + 1:] for t in others]
                values = cost(tries)
                k = min(range(len(tries)), key=values.__getitem__)
                if values[k] < value - 1e-6:
                    current, value, improved = tries[k], values[k], True
            if not improved:
                break
        # The other detector chooses among the leaders.
        leaders = [t for _, t in sorted(seen.values(), key=lambda x: x[0])[:affordable(6, 12)]]
        second = measure([c.finished(t) for t in leaders], "general")
        if second:
            first = [seen[" ".join(t)][0] for t in leaders]
            k = min(range(len(leaders)), key=lambda j: first[j] + _logit(second[j]))
            current = leaders[k]
        c.texts = current

    def mean(c: _Chunk) -> float:
        g, s = measure([c.finished(c.texts)], "general"), measure([c.finished(c.texts)], "strict")
        return (g[0] + s[0]) / 2 if g and s else 0.0

    us = units(text)
    parts = [_Chunk(p) for p in chunks(us)]
    before_g, before_s = measure([text], "general"), measure([text], "strict")
    for k, c in enumerate(parts):
        stop = clock() + (end - clock()) / (len(parts) - k)      # a fair share of the time for each part
        if all(u["fixed"] for u in c.us):
            continue
        for turn in range(MAX_ROUNDS):
            if stop - clock() < MIN_CALL_SECONDS:
                break
            # A second turn is for the sentences that still have little to choose from.
            todo = c.us if turn == 0 else [{**u, "fixed": u["fixed"] or len(o) >= 4} for u, o in zip(c.us, c.options)]
            if all(u["fixed"] for u in todo):
                todo = c.us
            shown = [voice[:3500]] if voice else rng.sample(pool, min(5, len(pool)))
            fresh = c.sift(ask(alternatives_prompt(todo, style, shown, bool(voice), c.avoid[-5:]), 1.0))
            if not any(fresh):
                if state["error"]:
                    break
                continue
            read = ask(check_prompt(c.us, fresh), 0.0) if stop - clock() > 5 else None
            reject = read.get("reject") if isinstance(read, dict) else None
            if isinstance(reject, dict):
                struck = {str(k).strip().lower().rstrip("."): str(v) for k, v in reject.items()}
                c.avoid += [v[:80] for v in struck.values()]
                fresh = [[t for k, t in enumerate(ts) if f"{i + 1}{chr(97 + k)}" not in struck] for i, ts in enumerate(fresh)]
            else:
                state["unread"] = True
                fresh = [[t for t in ts if keeps_substance(u["text"], t)] for u, ts in zip(c.us, fresh)]
            for i, ts in enumerate(fresh):
                c.options[i] += ts
            search(c, clock() + (stop - clock()) * (0.5 if turn == 0 else 0.9))
            if mean(c) <= TARGET:
                break

    result = "".join((("" if i == 0 else c.us[0]["lead"]) + c.finished(c.texts)) for i, c in enumerate(parts))
    changed = [t != u["text"] for c in parts for u, t in zip(c.us, c.texts)]
    after_g, after_s = measure([result], "general"), measure([result], "strict")
    worse = bool(before_g and before_s and after_g and after_s
                 and after_g[0] + after_s[0] > before_g[0] + before_s[0] + 0.05)
    if worse:
        result, changed, after_g, after_s = text, [False] * len(changed), before_g, before_s
    pct = lambda v: round(100 * v[0], 1) if v else None
    notes = []
    if worse:
        notes.append("Nothing was changed: your text already reads more human than every rewrite.")
    elif not any(changed):
        notes.append("Nothing was changed: no rewrite kept every fact. Try again, or add some of your own writing.")
    elif state["unread"]:
        notes.append("Read it through before you send it: the automatic check for changed meaning did not finish.")
    if not state["on"]:
        notes.append(f"Not scored: the detector could not run ({state['why']}).")
    elif any(changed) and after_g and after_g[0] >= 0.5:
        vague = not numbers(text) and len(names(text)) < 3
        notes.append("It still reads as AI. " + ("The text has no concrete details; add what really happened (a number, a name, one "
                     "thing that went wrong) and run it again." if vague else "Paste some of your own writing below and run it again."))
    if any(changed) and after_g:
        notes.append("The score is from this app's own detectors, which the rewrite was chosen with. Another AI checker may still flag it.")
    if len(text.split()) < 80:
        notes.append("Short text: detectors are often wrong below about 80 words, even about human writing.")
    return {"text": result, "changed": any(changed), "sentences": len(us), "sentences_changed": sum(changed),
            "ai_before": pct(before_g), "ai_after": pct(after_g), "strict_before": pct(before_s), "strict_after": pct(after_s),
            "combinations": state["tried"], "notes": notes, "error": state["error"]}
