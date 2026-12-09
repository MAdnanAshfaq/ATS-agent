"""tailoring_memory.py - what the system has learned about tailoring THIS candidate's resume.

Every run measures the writer's draft before the quality gate and the recruiter
review fix it. Until now those findings were thrown away, so the next run made
the same mistakes and "fix the rest" had the same work to do every time. This
module keeps, per user:

- runs:     which kinds of mistake each recent draft made (lesson ids) and how many
            pipeline-fixable issues it had, so the trend is measurable.
- examples: real before -> after fixes (recruiter review, HollaBuddy "fix the rest")
            for each kind of mistake, taken from this candidate's own resumes.
- facts:    what the candidate confirmed in chat (a tool they used, a real result,
            work they led). Every later run treats these as evidence, like a run's
            experience notes, so a question is asked once, not on every job.

The writer gets a short block built from it (writer_block): only the mistakes that
keep coming back, each with a concrete fix. That replaces nothing: the gate, the
review and "fix the rest" still check and fix every run.

Storage: one JSON document per user, table user_memory (name "tailoring") in DB
mode, <output_dir>/memory/tailoring.json in file mode.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

import resume_rules as rr

logger = logging.getLogger(__name__)

NAME = "tailoring"
MAX_RUNS = 20          # recent runs kept for the trend
WINDOW = 10            # runs a lesson is counted over
MIN_RUNS = 2           # a mistake becomes a lesson once it shows up in this many of them
MAX_LESSONS = 5        # lessons given to the writer (more would be another wall of rules)
MAX_EXAMPLES = 2       # real fixes kept per lesson
MAX_FACTS = 40

# What to do instead, per kind of mistake. Concrete and short: the writer's prompt
# already has the full rules; these say which ones this candidate's drafts break.
LESSONS: dict[str, str] = {
    "evidence": ("Rewrite each master bullet; never replace it. Every bullet keeps its master bullet's own system, data, "
                 "people served and numbers (copied exactly), and every master bullet of a role is still on the page."),
    "stuffing": (f"At most {rr.MAX_NEW_KEYWORDS_PER_BULLET} new job keywords per bullet and each keyword in at most "
                 f"{rr.MAX_KEYWORD_MENTIONS} lines. A bullet without a keyword is better than one that reads as a list."),
    "padding": ("Put a tool only in a role whose own master bullets show it. A tool the job wants that a role never "
                "used stays in Skills (e.g. no AWS in a role whose master shows only Azure)."),
    "copied": "Never reuse 5 or more words in a row from the job posting; describe the candidate's own work in plain words.",
    "impact": ("Open each bullet with what the candidate did themselves (built, designed, owned) and close it with what it "
               "served or changed, as the master states for that role. Never open with Used, Supported or Worked on."),
    "rhythm": "Vary bullet length on purpose: in every role mix short bullets (10-14 words) with longer ones (20-28 words).",
    "themes": ("Show each of the job's core responsibilities through real work in the summary or a bullet of the two most "
               "recent roles."),
    "summary": "Open the summary with the candidate's real most recent title and real years, then bridge to the target role.",
    "claims": "Add no number the master does not have, and no tool in a role that ended before that tool was in use.",
    "artifact": "No placeholders (X%, [metric], N users), labels or broken text.",
    "skills": f"Keep Skills to at most {rr.MAX_SKILLS} short items, the master's own skills first.",
}

# Short names for progress logs and the UI.
LESSONS_SHORT: dict[str, str] = {
    "evidence": "dropping your real bullets and numbers", "stuffing": "keyword stuffing",
    "padding": "tools in roles that never used them", "copied": "copied job-posting wording",
    "impact": "duty lists without outcome or ownership", "rhythm": "same-length bullets",
    "themes": "missing core responsibilities", "summary": "summary title", "claims": "invented numbers or eras",
    "artifact": "placeholders and broken text", "skills": "overlong Skills list",
}

# Report categories (resume_report) -> lesson.
_REPORT_LESSON = {
    "grounding": "evidence", "keyword_stuffing": "stuffing", "keyword_density": "stuffing", "redundancy": "stuffing",
    "padding": "padding", "copied_jd": "copied", "impact": "impact", "tone": "impact", "hierarchy": "impact",
    "vague": "impact", "core_themes": "themes", "summary": "summary", "new_claims": "claims", "credibility": "claims",
    "artifact": "artifact", "skills": "skills",
}
# Recruiter review flag categories (recruiter_review) -> lesson. Its "credibility"
# flags are mostly tools placed where that role never used them.
_REVIEW_LESSON = {
    "credibility": "padding", "padding": "padding", "stuffing": "stuffing", "redundancy": "stuffing",
    "impact": "impact", "scale": "impact", "tone": "impact", "hierarchy": "impact",
    "artifact": "artifact", "format": "artifact",
}


def lesson_for(category: str, issue: str = "") -> Optional[str]:
    """The lesson a report finding belongs to (None: not a writing mistake)."""
    category = (category or "").strip().lower()
    if category == "writing_style":
        text = (issue or "").lower()
        if "burstiness" in text or "length" in text:
            return "rhythm"
        if "quantified" in text or "number" in text:
            return "evidence"
        return None
    return _REPORT_LESSON.get(category)


def lesson_for_review(category: str) -> Optional[str]:
    return _REVIEW_LESSON.get((category or "").strip().lower())


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def empty() -> dict:
    return {"version": 1, "runs": [], "examples": {}, "facts": []}


def _normalized(mem: Any) -> dict:
    out = empty()
    if isinstance(mem, dict):
        out["runs"] = [r for r in mem.get("runs") or [] if isinstance(r, dict)][-MAX_RUNS:]
        out["examples"] = {k: [e for e in v if isinstance(e, dict)][-MAX_EXAMPLES:]
                           for k, v in (mem.get("examples") or {}).items() if k in LESSONS and isinstance(v, list)}
        out["facts"] = [f for f in mem.get("facts") or [] if isinstance(f, dict) and f.get("text")][-MAX_FACTS:]
    return out


# ── Recording ────────────────────────────────────────────────────────────────

def _pipeline_findings(findings: Optional[Iterable[dict]]) -> list[dict]:
    return [f for f in findings or [] if isinstance(f, dict) and f.get("fix") == "pipeline"]


def add_examples(mem: dict, fixed: Optional[Iterable[dict]]) -> int:
    """Keep real fixes (recruiter review / "fix the rest": old -> new) as examples."""
    n = 0
    for f in fixed or []:
        if not isinstance(f, dict):
            continue
        old, new = str(f.get("old") or "").strip(), str(f.get("new") or "").strip()
        lesson = lesson_for_review(f.get("category", ""))
        if not lesson or not old or not new or new == "(removed)" or old == new:
            continue
        bucket = mem["examples"].setdefault(lesson, [])
        if any(e.get("before") == old for e in bucket):
            continue
        bucket.append({"before": old[:300], "after": new[:300], "why": str(f.get("problem") or "")[:200], "at": _now()})
        del bucket[:-MAX_EXAMPLES]
        n += 1
    return n


def record_run(mem: dict, *, draft_findings: Optional[Iterable[dict]], final_findings: Optional[Iterable[dict]] = None,
               fixed: Optional[Iterable[dict]] = None, company: str = "", role: str = "") -> dict:
    """Add one pipeline run: what the writer's draft got wrong, and what was still
    open after the gate and review. Returns the run entry."""
    draft = _pipeline_findings(draft_findings)
    left = _pipeline_findings(final_findings)
    entry = {
        "at": _now(),
        "company": (company or "")[:80],
        "role": (role or "")[:80],
        "draft_issues": len(draft),
        "draft": sorted({l for f in draft if (l := lesson_for(f.get("category", ""), f.get("issue", "")))}),
        "left_issues": len(left),
        "left": sorted({l for f in left if (l := lesson_for(f.get("category", ""), f.get("issue", "")))}),
    }
    mem["runs"].append(entry)
    del mem["runs"][:-MAX_RUNS]
    add_examples(mem, fixed)
    return entry


def seed_from_history(mem: dict, history: Iterable[dict]) -> int:
    """Start from runs made before this memory existed (newest first, as stored).
    Their reports hold what was still open after the fixes, a lower bound of what
    the drafts got wrong, so these runs count for lessons but not for the
    draft-issue average. Returns the number of runs added."""
    n = 0
    for item in reversed([h for h in history or [] if isinstance(h, dict)][:WINDOW]):
        rep = item.get("resume_report")
        if not isinstance(rep, dict):
            continue
        entry = record_run(mem, draft_findings=rep.get("findings"), final_findings=rep.get("findings"),
                           fixed=(item.get("recruiter_review") or {}).get("fixed"),
                           company=item.get("company", ""), role=item.get("role", ""))
        entry["draft_issues"] = None
        entry["seeded"] = True
        if item.get("timestamp"):
            entry["at"] = str(item["timestamp"])[:25]
        n += 1
    return n


def _recent_history(username: str, output_dir: Optional[Path]) -> list[dict]:
    try:
        import db as db_layer
        if username and db_layer.is_db_available():
            return db_layer.db_recent_run_data(username, WINDOW)
    except Exception as e:
        logger.warning(f"[Memory] history read note: {e}")
    logs = Path(output_dir) / "logs" if output_dir else None
    if not logs or not logs.exists():
        return []
    out = []
    for p in sorted(logs.glob("run_*.json"), key=lambda q: q.stat().st_mtime, reverse=True)[:WINDOW]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def load_for_run(username: str, output_dir: Optional[Path]) -> dict:
    """The memory a pipeline run starts from; the first time, seeded from the
    user's saved runs so learning starts with the history already there."""
    mem = load(username, output_dir)
    if mem["runs"]:
        return mem
    try:
        with editing(username, output_dir) as fresh:
            if not fresh["runs"]:
                seed_from_history(fresh, _recent_history(username, output_dir))
            mem = json.loads(json.dumps(fresh))
    except Exception as e:
        logger.warning(f"[Memory] seed note: {e}")
    return mem


_FACT_SPLIT = re.compile(r"[\n\r]+")


def add_facts(mem: dict, text: str, source: str = "chat") -> list[str]:
    """Remember what the candidate confirmed about their own work. Returns the new ones."""
    have = {f["text"].strip().lower() for f in mem["facts"]}
    added = []
    for line in _FACT_SPLIT.split(text or ""):
        fact = re.sub(r"\s+", " ", line).strip(" .;-")
        if len(fact) < 8 or len(fact) > 300 or fact.lower() in have:
            continue
        mem["facts"].append({"text": fact, "source": source, "at": _now()})
        have.add(fact.lower())
        added.append(fact)
    del mem["facts"][:-MAX_FACTS]
    return added


def forget_fact(mem: dict, index: int) -> bool:
    if 0 <= index < len(mem["facts"]):
        del mem["facts"][index]
        return True
    return False


# ── Reading ──────────────────────────────────────────────────────────────────

def recurring(mem: dict, window: int = WINDOW, min_runs: int = MIN_RUNS) -> list[tuple[str, int, int]]:
    """(lesson, runs it appeared in, runs looked at), most frequent first."""
    recent = [r for r in mem.get("runs") or []][-window:]
    counts = Counter(l for r in recent for l in set(r.get("draft") or []) if l in LESSONS)
    return [(l, n, len(recent)) for l, n in counts.most_common() if n >= min_runs]


def writer_block(mem: dict, limit: int = MAX_LESSONS) -> str:
    """The lessons the writer gets: mistakes this candidate's drafts keep making,
    each with what to do instead and, where one exists, a real fix as the example."""
    rows = recurring(mem)[:limit]
    if not rows:
        return ""
    lines = [f"LESSONS FROM THIS CANDIDATE'S LAST {rows[0][2]} DRAFTS (the checks caught these mistakes again and "
             "again; avoid them in this draft):"]
    for i, (lesson, n, total) in enumerate(rows, 1):
        lines.append(f"{i}. {LESSONS[lesson]} (caught in {n} of {total} drafts)")
        ex = (mem.get("examples") or {}).get(lesson) or []
        if ex:
            e = ex[-1]
            lines.append(f'   A fix from an earlier job (shows the kind of change; do not reuse its words): '
                         f'"{e["before"]}" -> "{e["after"]}"')
    return "\n".join(lines)


def facts_text(mem: dict) -> str:
    return "\n".join(f["text"] for f in mem.get("facts") or [])


def draft_trend(mem: dict, window: int = WINDOW) -> Optional[float]:
    """Average pipeline-fixable issues in the writer's drafts over recent runs."""
    recent = [r.get("draft_issues") for r in (mem.get("runs") or [])[-window:] if isinstance(r.get("draft_issues"), int)]
    return round(sum(recent) / len(recent), 1) if recent else None


def memory_as_text(mem: dict, saved_now: Optional[list[str]] = None) -> str:
    """What HollaBuddy is told the system remembers about this candidate."""
    parts = []
    if saved_now:
        parts.append("SAVED FROM THIS MESSAGE (every future resume uses it as fact): " + "; ".join(saved_now))
    facts = [f["text"] for f in mem.get("facts") or []]
    if facts:
        parts.append(f"Facts the candidate confirmed earlier ({len(facts)}): " + "; ".join(facts[-12:]))
    rows = recurring(mem)
    if rows:
        parts.append("Mistakes recent drafts kept making, now given to the writer to avoid: "
                     + "; ".join(f"{LESSONS_SHORT.get(l, l)} ({n} of {t} drafts)" for l, n, t in rows[:MAX_LESSONS]))
    avg = draft_trend(mem)
    if avg is not None:
        parts.append(f"Average issues in the writer's draft before fixing, last {min(WINDOW, len(mem['runs']))} runs: {avg}")
    return "\n".join(parts) or "Nothing learned yet (no runs recorded)."


def summary(mem: dict) -> dict:
    """What the system remembers, for the UI / API."""
    return {
        "lessons": [{"id": l, "lesson": LESSONS[l], "seen_in": n, "of_runs": t,
                     "examples": (mem.get("examples") or {}).get(l) or []} for l, n, t in recurring(mem)],
        "facts": [{"index": i, **f} for i, f in enumerate(mem.get("facts") or [])],
        "runs": len(mem.get("runs") or []),
        "draft_issues_avg": draft_trend(mem),
        "recent_runs": (mem.get("runs") or [])[-WINDOW:],
    }


# ── Storage ──────────────────────────────────────────────────────────────────

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _file(output_dir: Optional[Path]) -> Optional[Path]:
    return Path(output_dir) / "memory" / f"{NAME}.json" if output_dir else None


def load(username: str, output_dir: Optional[Path] = None) -> dict:
    try:
        import db as db_layer
        if username and db_layer.is_db_available():
            doc = db_layer.db_get_user_memory(username, NAME)
            if doc is not None:
                return _normalized(doc)
    except Exception as e:
        logger.warning(f"[Memory] DB load note: {e}")
    p = _file(output_dir)
    if p and p.exists():
        try:
            return _normalized(json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            logger.warning(f"[Memory] file load note: {e}")
    return empty()


def save(username: str, output_dir: Optional[Path], mem: dict) -> bool:
    mem = _normalized(mem)
    try:
        import db as db_layer
        if username and db_layer.is_db_available():
            if db_layer.db_put_user_memory(username, NAME, mem):
                return True
    except Exception as e:
        logger.warning(f"[Memory] DB save note: {e}")
    p = _file(output_dir)
    if not p:
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mem, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        return True
    except Exception as e:
        logger.warning(f"[Memory] file save note: {e}")
        return False


@contextmanager
def editing(username: str, output_dir: Optional[Path]) -> Iterator[dict]:
    """Load, change and save one user's memory without losing a concurrent update."""
    key = username or str(output_dir or "")
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:
        mem = load(username, output_dir)
        yield mem
        save(username, output_dir, mem)


def update(username: str, output_dir: Optional[Path], fn: Callable[[dict], Any]) -> Any:
    """Apply fn to the memory and save it; never raises (memory must not break a run)."""
    try:
        with editing(username, output_dir) as mem:
            return fn(mem)
    except Exception as e:
        logger.warning(f"[Memory] update note: {e}")
        return None
