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
            A fact can belong to one employer and one master bullet ("about"):
            the planner then writes it into that very bullet.
- suggestions: work the candidate typed for one job or added by hand in an editor.
            It may be a duty pasted from a posting, so it is a fact only after
            they confirm it with one click.
- dismissed: questions and suggestions they said no to; never asked again.

What no source gives (the result of a master bullet) is asked once (questions).

The writer gets a short block built from it (writer_block): only the mistakes that
keep coming back, each with a concrete fix. That replaces nothing: the gate, the
review and "fix the rest" still check and fix every run.

Storage: one JSON document per user, table user_memory (name "tailoring") in DB
mode, <output_dir>/memory/tailoring.json in file mode.
"""

from __future__ import annotations

import hashlib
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
MAX_SUGGESTIONS = 12   # unconfirmed lines waiting for a yes or no
MAX_QUESTIONS = 5      # result questions shown at a time
MAX_DISMISSED = 200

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
    return {"version": 1, "runs": [], "examples": {}, "facts": [], "suggestions": [], "dismissed": []}


def _normalized(mem: Any) -> dict:
    out = empty()
    if isinstance(mem, dict):
        out["runs"] = [r for r in mem.get("runs") or [] if isinstance(r, dict)][-MAX_RUNS:]
        out["examples"] = {k: [e for e in v if isinstance(e, dict)][-MAX_EXAMPLES:]
                           for k, v in (mem.get("examples") or {}).items() if k in LESSONS and isinstance(v, list)}
        out["facts"] = [f for f in mem.get("facts") or [] if isinstance(f, dict) and f.get("text")][-MAX_FACTS:]
        out["suggestions"] = [s for s in mem.get("suggestions") or []
                              if isinstance(s, dict) and s.get("text") and s.get("id")][-MAX_SUGGESTIONS:]
        out["dismissed"] = [str(d) for d in mem.get("dismissed") or []][-MAX_DISMISSED:]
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


def add_facts(mem: dict, text: str, source: str = "chat", company: str = "", about: str = "") -> list[str]:
    """Remember what the candidate confirmed about their own work. Returns the new ones."""
    have = {f["text"].strip().lower() for f in mem["facts"]}
    added = []
    for line in _FACT_SPLIT.split(text or ""):
        fact = re.sub(r"\s+", " ", line).strip(" .;-")
        if len(fact) < 8 or len(fact) > 300 or fact.lower() in have:
            continue
        entry = {"text": fact, "source": source, "at": _now()}
        if company:
            entry["company"] = company[:80]
        if about:
            entry["about"] = about[:400]
        mem["facts"].append(entry)
        have.add(fact.lower())
        added.append(fact)
    del mem["facts"][:-MAX_FACTS]
    return added


def forget_fact(mem: dict, index: int) -> bool:
    if 0 <= index < len(mem["facts"]):
        del mem["facts"][index]
        return True
    return False


# ── What only the candidate can confirm ──────────────────────────────────────

def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9+#%]+", str(text or "").lower()))


def _id(*parts: str) -> str:
    return hashlib.sha1("|".join(_key(p) for p in parts).encode("utf-8")).hexdigest()[:12]


# Sentences that describe the job, the employer or a requirement. Pasted into the
# experience box they are not something the candidate did.
_POSTING_LINE = re.compile(
    r"^\W*(?:we(?:'re|\u2019re| are| offer| need| want| value| believe| seek| expect| provide)\b|our (?:team|company|client|mission|ideal|engineers|culture|customers)\b|you(?:'ll|\u2019ll|r)?\b|at least \d|minimum\b|must (?:have|be)\b|requires?\b|required\b|"
    r"preferred\b|\d+\+? years\b|(?:strong|solid|proven|deep|hands[- ]on|working|extensive|excellent|good|advanced)\b"
    r"[^.]{0,50}\b(?:experience|understanding|knowledge|skills?|background|proficiency|ability)\b|"
    r"(?:experience|proficiency|familiarity|expertise) (?:with|in|using)\b|(?:knowledge|understanding) of\b|ability to\b|"
    r"(?:bachelor|master)(?:'s|\u2019s|s)?\b[^.]{0,20}\bdegree\b)"
    r"|\b(?:is (?:seeking|looking for|hiring)|we are (?:looking|seeking|building|hiring)|we(?:'re|\u2019re) (?:looking|seeking|hiring)|"
    r"you will|you(?:'ll|\u2019ll)|you focus on|the ideal candidate|the successful candidate|equal opportunity|"
    r"or (?:foreign )?equivalent (?:degree|experience))\b", re.I)
_FIRST_PERSON = re.compile(r"^\W*(?:i|i've|i\u2019ve|my)\b", re.I)


def is_posting_line(line: str) -> bool:
    """True for a line about the job ("We are looking for", "At least 4 years of ...")."""
    return bool(_POSTING_LINE.search(line or "")) and not _FIRST_PERSON.match(line or "")


def split_experience_notes(text: str) -> tuple[str, list[str]]:
    """The experience box without the lines that describe the job rather than the
    candidate's work. Returns (usable text, lines left out)."""
    keep, out = [], []
    for line in str(text or "").splitlines():
        (out if is_posting_line(line) else keep).append(line)
    return "\n".join(keep).strip(), [l.strip() for l in out if l.strip()]


def _master_units(master: Optional[dict], roles: Optional[int] = None) -> list[tuple[str, str]]:
    """(employer, one piece of work) from the master resume."""
    exp = [e for e in (master or {}).get("experience") or [] if isinstance(e, dict)][:roles]
    return [(str(e.get("company") or ""), u) for e in exp for b in e.get("bullets") or [] for u in rr._master_units(str(b))]


def suggest(mem: dict, lines: Iterable[str], *, master: Optional[dict] = None, source: str = "box", company: str = "") -> list[str]:
    """Queue work the candidate typed for a yes or no. Lines the master already
    shows, known facts and refused lines are skipped. Returns the new ones."""
    own = [u for _, u in _master_units(master)]
    known = {_key(f["text"]) for f in mem["facts"]} | {_key(s["text"]) for s in mem["suggestions"]}
    added = []
    for raw in lines or []:
        text = re.sub(r"\s+", " ", str(raw or "")).strip(" .;-*\u2022\t")
        sid = _id("suggestion", text)
        if len(text.split()) < 4 or not 8 <= len(text) <= 300 or is_posting_line(text) \
                or _key(text) in known or sid in mem["dismissed"]:
            continue
        master_nums = {rr._norm_number(t) for u in own for t in rr._numbers_in(u)}
        new_number = any(rr._norm_number(t) not in master_nums for t in rr._numbers_in(text))
        if own and rr.bullet_grounding(text, own) >= 0.6 and not new_number:
            continue
        mem["suggestions"].append({"id": sid, "text": text, "source": source, "for": (company or "")[:80], "at": _now()})
        known.add(_key(text))
        added.append(text)
    del mem["suggestions"][:-MAX_SUGGESTIONS]
    return added


def learn_from_notes(mem: dict, text: str, *, master: Optional[dict] = None, company: str = "") -> dict:
    """The experience box of one run: "I ..." sentences are the candidate's word and
    are kept; anything else may be a pasted duty, so it waits for their yes."""
    lines = [l.strip(" -*\u2022\t") for l in str(text or "").splitlines() if l.strip()]
    mine = [l for l in lines if _FIRST_PERSON.match(l)]
    return {"facts": add_facts(mem, "\n".join(mine), source="box") if mine else [],
            "suggestions": suggest(mem, [l for l in lines if l not in mine], master=master, company=company)}


def learn_from_edit(mem: dict, before: Optional[dict], after: Optional[dict], *, master: Optional[dict] = None,
                    company: str = "") -> list[str]:
    """Work the candidate wrote into a tailored resume by hand: bullets that say
    something neither the resume before the edit nor the master said."""
    def bullets(r):
        return [str(b) for e in (r or {}).get("experience") or [] if isinstance(e, dict) for b in e.get("bullets") or []]
    old = bullets(before)
    if not old:
        return []
    old_keys = {_key(b) for b in old}
    old_nums = {rr._norm_number(t) for b in old for t in rr._numbers_in(b)}
    fresh = [b for b in bullets(after) if _key(b) not in old_keys
             and (rr.bullet_grounding(b, old) < 0.6 or any(rr._norm_number(t) not in old_nums for t in rr._numbers_in(b)))]
    return suggest(mem, fresh, master=master, source="edit", company=company)


def questions(mem: dict, master: Optional[dict], limit: int = MAX_QUESTIONS) -> list[dict]:
    """One question per piece of recent work whose result the master never states.
    No draft can fix those lines without inventing something, so the candidate is
    asked once and the answer is used in that bullet from then on."""
    answered = {_key(f.get("about", "")) for f in mem.get("facts") or [] if f.get("about")}
    out = []
    for company, unit in _master_units(master, roles=2):
        qid = _id("result", company, unit)
        if rr.has_outcome(unit) or _key(unit) in answered or qid in (mem.get("dismissed") or []):
            continue
        out.append({"id": qid, "company": company, "about": unit,
                    "ask": "What changed because of this work? (time saved, errors or cost cut, who used it)"})
    return out[:limit]


def answer(mem: dict, qid: str, text: str, master: Optional[dict]) -> Optional[str]:
    """Store the answer to a question as a fact tied to its bullet."""
    q = next((q for q in questions(mem, master, limit=1000) if q["id"] == qid), None)
    if not q:
        return None
    added = add_facts(mem, re.sub(r"\s+", " ", str(text or "")), source="answer", company=q["company"], about=q["about"])
    return added[0] if added else None


def confirm(mem: dict, sid: str, company: str = "") -> Optional[str]:
    """The candidate said a suggested line is true (at `company`)."""
    s = next((s for s in mem["suggestions"] if s["id"] == sid), None)
    if not s:
        return None
    mem["suggestions"].remove(s)
    add_facts(mem, s["text"], source=s.get("source", "box"), company=company)
    return s["text"]


def dismiss(mem: dict, item_id: str) -> bool:
    """Never ask this question / show this suggestion again."""
    if not re.fullmatch(r"[0-9a-f]{12}", item_id or ""):
        return False
    mem["suggestions"] = [s for s in mem["suggestions"] if s["id"] != item_id]
    if item_id not in mem["dismissed"]:
        mem["dismissed"].append(item_id)
        del mem["dismissed"][:-MAX_DISMISSED]
    return True


def results(mem: dict) -> list[dict]:
    """Confirmed results tied to a master bullet, for the planner."""
    return [{"company": f.get("company", ""), "about": f["about"], "text": f["text"]}
            for f in mem.get("facts") or [] if f.get("about")]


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
    def line(f: dict) -> str:
        where = f"At {f['company']}: " if f.get("company") else ""
        about = f' (result of: "{f["about"]}")' if f.get("about") else ""
        return where + f["text"] + about
    return "\n".join(line(f) for f in mem.get("facts") or [])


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


def summary(mem: dict, master: Optional[dict] = None) -> dict:
    """What the system remembers and what it still needs to be told, for the UI / API."""
    exp = [e for e in (master or {}).get("experience") or [] if isinstance(e, dict)]
    asks, waiting = questions(mem, master), list(mem.get("suggestions") or [])
    return {
        "questions": asks,
        "suggestions": waiting,
        "pending": len(asks) + len(waiting),
        "companies": [str(e.get("company") or "") for e in exp if e.get("company")],
        "master": {"roles": len(exp), "bullets": sum(len(e.get("bullets") or []) for e in exp),
                   "skills": len((master or {}).get("skills") or [])} if exp else None,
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
