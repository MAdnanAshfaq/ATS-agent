"""Plan-then-write: the default writer of Dani's Engine.

The old writer got one large prompt (~60 rules plus the whole master resume) and
had to decide everything at once: which bullets to keep, where each job keyword
goes, and how to word it. A fast model drops some of those rules every run; the
quality gate then spends its rounds undoing the mistakes, and what it cannot undo
is left for "fix the rest".

Here every decision that has a right answer is made by code:
- every master bullet gets a slot (a long multi-sentence bullet is split when the
  role has room; the two most similar bullets are merged when it has too many);
- each job keyword goes to at most one slot, in a role whose dates fit the tool's
  era, never more than MAX_NEW_KEYWORDS_PER_BULLET new ones per slot and never past
  the role's new-keyword cap; tools the candidate has not shown are never assigned
  (they stay in Skills only), and a job practice goes only where the model says the
  real work IS that practice.
The model is asked two narrow things: which bullets' real work a keyword fits (a
ranking the code may overrule) and how to reword each slot to its plan. Each
rewrite is checked against its own source; one that fails is retried once with
the reasons, and otherwise the candidate's own words are kept.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional

import resume_rules as rr
from ats_scoring import keyword_present

MAX_WORDS = 28
WORD_SLACK = 2              # a rewrite may run this far over before it is sent back
SPLIT_MIN_WORDS = 30        # a multi-sentence master bullet this long is split when the role has room
MERGE_MIN_OVERLAP = 0.2     # two bullets this similar tell one story and may share a slot
GROUNDING_MIN = 0.35        # share of a rewrite's content words that must come from its source
MAX_RANKED = 3              # slots the model may name per keyword
MAX_SUMMARY_KEYWORDS = 3
MAX_PRACTICES = 4           # job practices (observability, code quality...) named in the whole resume
MAX_NOTE_BULLETS = 3        # experience points typed for this run that become bullets


def enabled() -> bool:
    return os.getenv("PLANNED_WRITER", "1").strip().lower() not in ("0", "false", "off", "no")


# ── Slots: one per piece of real evidence ────────────────────────────────────
def _words(text: str) -> int:
    return len(str(text or "").split())


def _roles(resume: dict) -> list[dict]:
    return [e for e in (resume.get("experience") or []) if isinstance(e, dict)]


def build_slots(master: dict) -> list[dict]:
    """[{id, role, sources, kind}] in master order. kind: rewrite | split | merge."""
    out = []
    for i, e in enumerate(_roles(master)):
        mb = [str(b).strip() for b in (e.get("bullets") or []) if str(b).strip()]
        cap = rr.role_cap(i, len(mb))
        slots = [{"id": f"r{i}b{j}", "role": i, "sources": [b], "kind": "rewrite"} for j, b in enumerate(mb)]
        # Too many for the role: merge the pair that tells the same story. If no
        # pair does, every bullet keeps its slot and the length rules pick later.
        while len(slots) > cap:
            best, pair = 0.0, None
            for a in range(len(slots)):
                for b in range(a + 1, len(slots)):
                    if len(slots[a]["sources"]) + len(slots[b]["sources"]) > 2:
                        continue
                    ov = rr._overlap(" ".join(slots[a]["sources"]), " ".join(slots[b]["sources"]))
                    if ov > best:
                        best, pair = ov, (a, b)
            if pair is None or best < MERGE_MIN_OVERLAP:
                break
            a, b = pair
            slots[a] = {**slots[a], "sources": slots[a]["sources"] + slots[b]["sources"], "kind": "merge"}
            del slots[b]
        # Room left: a long bullet packing several facts becomes two bullets, so
        # none of its evidence has to be cut to fit the word limit.
        while len(slots) < cap:
            cands = [s for s in slots if s["kind"] == "rewrite" and _words(s["sources"][0]) > SPLIT_MIN_WORDS
                     and len(rr._master_units(s["sources"][0])) >= 2]
            if not cands:
                break
            s = max(cands, key=lambda x: _words(x["sources"][0]))
            units = rr._master_units(s["sources"][0])
            half, total, n = 0, _words(s["sources"][0]), 0
            for k, u in enumerate(units[:-1]):   # cut where the two halves are closest in length
                n += _words(u)
                if abs(total - 2 * n) < abs(total - 2 * half) or half == 0:
                    half, cut = n, k + 1
            k = slots.index(s)
            slots[k:k + 1] = [{"id": s["id"] + "a", "role": i, "sources": [" ".join(units[:cut])], "kind": "split"},
                              {"id": s["id"] + "b", "role": i, "sources": [" ".join(units[cut:])], "kind": "split"}]
        out.extend(slots)
    return out


def _source(slot: dict) -> str:
    return " ".join(slot["sources"])


def _same_text(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def attach_results(slots: list[dict], results: Optional[list[dict]]) -> int:
    """Give each slot the result the candidate confirmed for its master bullet."""
    n = 0
    for r in results or []:
        about = _same_text(r.get("about"))
        s = next((s for s in slots if about and about in _same_text(_source(s)) and not s.get("result")), None)
        if s and str(r.get("text") or "").strip():
            s["result"] = str(r["text"]).strip()
            n += 1
    return n


SHORT_SOURCE = 18   # a bullet with this little in it reads best short
SHORT_MAX = 18
RESULT_ROOM = 8     # extra words a bullet may use to say the result the candidate confirmed


def set_lengths(slots: list[dict]) -> None:
    """Drafts that keep coming out the same length get a length per bullet, from how
    much the candidate's own bullet has to say."""
    for s in slots:
        if s.get("result"):
            continue
        s["length"] = "short" if _words(_source(s)) <= SHORT_SOURCE else "long"


# ── Keyword plan ─────────────────────────────────────────────────────────────
def _role_end_year(role: dict) -> Optional[int]:
    from resume_report import _year_span
    return _year_span(role.get("dates") or role.get("date") or "")[1]


def _era_ok(keyword: str, role: dict) -> bool:
    from resume_report import TOOL_ERA
    era = TOOL_ERA.get(str(keyword).lower())
    end = _role_end_year(role)
    return not era or end is None or end >= era


def _code_score(keyword: str, context: str, slot: dict) -> float:
    """Fallback fit when the model names no slot: shared words with the keyword and
    the job sentence it came from, with a small lean to recent roles."""
    src = rr._content_words(_source(slot))
    want = rr._content_words(keyword + " " + (context or ""))
    if not src or not want:
        return 0.0
    return len(src & want) / len(want) + (0.05 if slot["role"] == 0 else 0.0)


def plan(slots: list[dict], master: dict, *, must_have: list[str], practices: list[str],
         unshown: list[str], ranking: Optional[dict] = None, contexts: Optional[dict] = None) -> dict:
    """Assign keywords to slots. Returns {"add": {slot_id: [must-have]}, "may": {slot_id: [practice]},
    "keep": {slot_id: [kw already there]}, "unplaced": [must-haves no slot could honestly take],
    "summary": [kw]}."""
    roles = _roles(master)
    ranking = ranking or {}
    contexts = contexts or {}
    unshown_l = {str(t).lower() for t in unshown or []}
    by_id = {s["id"]: s for s in slots}
    all_terms = list(dict.fromkeys(list(must_have) + list(practices)))
    keep = {s["id"]: [k for k in all_terms if keyword_present(k, _source(s))] for s in slots}
    add: dict[str, list[str]] = {s["id"]: [] for s in slots}
    may: dict[str, list[str]] = {s["id"]: [] for s in slots}   # practices: optional, used only if natural
    role_new = {i: 0 for i in range(len(roles))}
    has_practice: set[str] = set()

    shown = [k for k in must_have if any(k in v for v in keep.values())]
    to_place = [k for k in must_have if k not in shown and str(k).lower() not in unshown_l]

    def allowed(k: str, sid: str, practice: bool) -> bool:
        s = by_id.get(sid)
        if s is None or s["role"] >= len(roles):
            return False
        if not _era_ok(k, roles[s["role"]]):
            return False
        if len(add[sid]) >= rr.MAX_NEW_KEYWORDS_PER_BULLET:
            return False
        if role_new[s["role"]] >= rr.new_keyword_cap(s["role"]):
            return False
        # A practice gets a bullet of its own: never beside a must-have or another practice.
        if practice and (sid in has_practice or add[sid]):
            return False
        return True

    def ranked(k: str) -> list[str]:
        ids = ranking.get(k) or ranking.get(str(k).lower()) or []
        return [str(x) for x in ids if str(x) in by_id][:MAX_RANKED]

    def options(k: str) -> int:
        return sum(1 for s in slots if allowed(k, s["id"], False))

    unplaced = []
    # Hardest first: the keyword with the fewest believable homes picks before the others fill them.
    for k in sorted(to_place, key=lambda k: (len(ranked(k)) or 99, options(k))):
        picks = ranked(k)
        # The code's own guess only when the model gave no answer for this keyword;
        # when it said no bullet does that work, the keyword is not forced in.
        if k not in ranking and str(k).lower() not in ranking:
            picks += [s["id"] for s in sorted(slots, key=lambda s: -_code_score(k, contexts.get(k, ""), s))
                      if _code_score(k, contexts.get(k, ""), s) > 0]
        sid = next((x for x in picks if allowed(k, x, False)), None)
        if sid is None:
            unplaced.append(k)
            continue
        add[sid].append(k)
        role_new[by_id[sid]["role"]] += 1
    # Practices are optional: only where the model says the real work IS that
    # practice, one per bullet, never forced by code.
    for k in practices:
        if k in must_have or any(k in v for v in keep.values()):
            continue
        if len(has_practice) >= MAX_PRACTICES:
            break
        sid = next((x for x in ranked(k) if allowed(k, x, True)), None)
        if sid:
            may[sid].append(k)
            role_new[by_id[sid]["role"]] += 1
            has_practice.add(sid)
    summary = [k for k in must_have if str(k).lower() not in unshown_l][:MAX_SUMMARY_KEYWORDS]
    return {"add": add, "may": may, "keep": keep, "unplaced": unplaced, "summary": summary}


# ── Prompts ──────────────────────────────────────────────────────────────────
def _slot_lines(slots: list[dict], master: dict) -> str:
    roles = _roles(master)
    lines = []
    for s in slots:
        r = roles[s["role"]]
        lines.append(f'{s["id"]} [{r.get("title") or r.get("role") or ""}, {r.get("company", "")}, '
                     f'{r.get("dates") or r.get("date") or ""}]: {_source(s)}')
    return "\n".join(lines)


def rank_prompt(slots: list[dict], master: dict, keywords: list[str], contexts: dict, role: str, company: str) -> str:
    kw_lines = "\n".join(f'- "{k}": {(contexts.get(k) or "").strip()[:220] or "(no job sentence)"}' for k in keywords)
    return f"""You match a job's keywords to a candidate's REAL work for "{role}" at {company}.

Below are the candidate's own resume bullets, each with an id, the role and its dates.
For each keyword, list up to {MAX_RANKED} bullet ids whose real work the keyword would describe ACCURATELY:
the bullet already does that work or directly uses that kind of tool, so an interviewer would accept the keyword
there. Best fit first. Respect dates: no tool in a role that ended before the tool was in common use.
Return [] for a keyword no bullet really does. Never pick a bullet just to place the keyword.

KEYWORDS (with the job sentence each comes from):
{kw_lines}

BULLETS:
{_slot_lines(slots, master)}

Return ONLY JSON: {{"<keyword>": ["<id>", ...], ...}}"""


def write_prompt(slots: list[dict], master: dict, p: dict, *, role: str, company: str, years: Optional[int],
                 facts: str = "", lessons: str = "", feedback: Optional[dict] = None,
                 summary_fix: Optional[dict] = None) -> str:
    roles = _roles(master)
    items = []
    for s in slots:
        r = roles[s["role"]]
        item = {"id": s["id"], "role": f'{r.get("title") or r.get("role") or ""}, {r.get("company", "")}',
                "source": s["sources"] if s["kind"] == "merge" else _source(s)}
        if p["add"].get(s["id"]):
            item["add"] = p["add"][s["id"]]
        if p.get("may", {}).get(s["id"]):
            item["may_add"] = p["may"][s["id"]]
        if p["keep"].get(s["id"]):
            item["keep"] = p["keep"][s["id"]]
        if s.get("result"):
            item["result"] = s["result"]
            item["length"] = f"at most {MAX_WORDS + RESULT_ROOM - 2} words"
        if s.get("length"):
            item["length"] = f"at most {SHORT_MAX - 2} words" if s["length"] == "short" else f"22-{MAX_WORDS} words"
        if feedback and s["id"] in feedback:
            item["your_last_try"] = feedback[s["id"]]["text"]
            item["fix_this"] = feedback[s["id"]]["problems"]
        items.append(item)
    recent = roles[0] if roles else {}
    with_summary = feedback is None or summary_fix is not None
    summary_task = "" if not with_summary else f"""
SUMMARY: 2-3 sentences, at most 60 words. Open with the candidate's real title "{recent.get("title") or ""}"{
        f" and {years} years of experience" if years else ""} (never a title they have not held), then what they offer a
"{role}". Use one concrete fact from the master summary below (domain, scale or a number). Use these keywords only where a
sentence about real work needs them, never as a list of skills: {json.dumps(p["summary"], ensure_ascii=False)}.
Never write "expertise", "robust", "offering", "proven", "passionate", "results-driven" or "seeking".
MASTER SUMMARY: {str(master.get("summary") or "")[:900]}
""" + (f"YOUR LAST SUMMARY: {summary_fix['text']}\nFIX THIS IN IT: {'; '.join(summary_fix['problems'])}\n"
       if summary_fix else "")
    facts_block = f"\nFACTS THE CANDIDATE CONFIRMED (true; usable as evidence in the role they belong to):\n{facts.strip()}\n" \
        if facts and facts.strip() else ""
    lessons_block = f"\n{lessons.strip()}\n" if lessons and lessons.strip() else ""
    return f"""You rewrite a candidate's own resume bullets for one job: "{role}" at {company}.
Each item below is ONE bullet to write. "source" is the candidate's real bullet (two sources: merge them into one
bullet that keeps the facts of both). "add" lists job keywords to work in; "keep" lists job keywords the source
already has.

RULES FOR EVERY BULLET:
1. Keep the source's real work: its systems, data, people served, domain, and every number exactly as written
   ("20-40", "100,000+", "T+8 hour").
2. Put each "add" keyword in verbatim (exact spelling) as the plain name of the work it describes, the way an
   engineer would say it ("Modeled the gold marts..." for data modeling, "...with freshness alerts for observability"
   is wrong; "Set up observability for the feeds: freshness checks and pipeline alerts" is right). Never attach it
   with "via", "through", "featuring" or "including", and never stack it in front of another noun.
   Keep every "keep" keyword.
   "may_add" is OPTIONAL: use it only if it is the natural name for what this bullet already does; if it would
   read as a label stuck on ("...for data modeling risk stratification", "...with solution design and SQL"), leave
   it out. Leaving it out is always fine.
3. Add nothing else: no other tool, number, result, scope or job keyword the source does not state. Never write
   improved/reduced/accelerated/optimized unless the source says it.
4. Past tense, starting with a strong verb of what the candidate did. Never start with Helped, Assisted, Supported,
   Participated, Worked on, Executed, Performed or Responsible for. Keep the source's level of ownership: "Built" stays built (never
   "Architected", "Led" or "Spearheaded" unless the source says so), and "with the X team" never becomes "led".
5. At most {MAX_WORDS} words. One sentence, or two short ones if the source has two separate facts. Keep every
   tool the source names. Vary the length across bullets the way a person writes: some short (10-15 words),
   some long (20-28 words), never all the same.
6. Plain words. Never "such as", "e.g.", "experience with", "leveraged", "utilized", "spearheaded".
7. Vary the opening verbs: no verb opens more than two bullets.
   If an item has "length", follow it.
8. If an item has "result", the candidate confirmed it: say it in the bullet, with its numbers exactly as given, usually
   as the closing clause. It counts as part of the source.
9. If an item has "fix_this", your last try broke those rules: rewrite it from the source again, fixing them.
{facts_block}{lessons_block}{summary_task}
ITEMS:
{json.dumps(items, ensure_ascii=False, indent=0)}

Return ONLY JSON: {{{'"summary": "...", ' if with_summary else ""}"bullets": {{"<id>": "<bullet>", ...}}}}"""


# ── Checking one rewrite against its own source ──────────────────────────────
_WEAK_OPENER = re.compile(r"^\s*(executed|performed|helped|assisted|supported|participated|worked on|responsible for|"
                          r"utilized|leveraged)\b", re.I)
_SUMMARY_BANNED = re.compile(r"\b(expertise|robust|offer(?:s|ing)?|proven|passionate|results[- ]driven|seeking|"
                             r"track record|dynamic)\b", re.I)
MAX_SUMMARY_WORDS = 60


def check_summary(text: str, master: dict, must_have: list[str], unshown: list[str], company: str = "") -> list[str]:
    text = str(text or "").strip()
    if not text:
        return ["empty"]
    problems = []
    if company and len(company) > 2 and company.lower() in text.lower() \
            and company.lower() not in json.dumps(master, ensure_ascii=False).lower():
        problems.append(f'names the hiring company "{company}"; the summary describes the candidate, not the job')
    if _words(text) > MAX_SUMMARY_WORDS + 5:
        problems.append(f"over {MAX_SUMMARY_WORDS} words")
    banned = sorted({m.group(0).lower() for m in _SUMMARY_BANNED.finditer(text)})
    if banned:
        problems.append("uses filler a recruiter skips: " + ", ".join(banned))
    for t in unshown or []:
        if keyword_present(t, text) and not keyword_present(t, str(master.get("summary") or "")):
            problems.append(f"claims {t}, which the candidate has not shown")
    listed = [k for k in must_have if keyword_present(k, text)]
    if len(listed) > MAX_SUMMARY_KEYWORDS + 1:
        problems.append("reads as a keyword list: " + ", ".join(listed))
    new = _nums(text) - _nums(json.dumps(master, ensure_ascii=False))
    if new:
        problems.append("new number(s) the master does not give: " + ", ".join(sorted(new)))
    return problems


_OWNERSHIP = re.compile(r"^\s*(led|architected|spearheaded|drove|directed|headed|owned|championed|founded)\b", re.I)
# Words that may follow a practice keyword without it becoming a stacked label.
_CONNECTORS = set("""for of in on with and to across so that into from by at as or while when which under over per
is was were the a an""".split())
_PRACTICE_NOUNS = set("""standards practices patterns rules checks tests reviews pipelines pipeline workflows workflow
layer process processes framework frameworks approach plan plans strategy""".split())


def _stacked(keyword: str, text: str) -> bool:
    """A practice used as an adjective on other nouns ("data modeling risk
    stratification", "observability pipeline alerting") or tacked on with "with"."""
    k = re.escape(keyword)
    nxt = re.search(k + r"\s+([A-Za-z][\w-]*)(?:\s+([A-Za-z][\w-]*))?", text, re.I)
    if nxt:
        w1, w2 = nxt.group(1).lower(), (nxt.group(2) or "").lower()
        if w1 not in _CONNECTORS and w1 not in _PRACTICE_NOUNS:
            return True
        if w1 in _PRACTICE_NOUNS and w2 and w2 not in _CONNECTORS:
            return True
    return bool(re.search(r"\b(?:with|and)\s+" + k + r"\s+and\b", text, re.I))


def _nums(text: str) -> set[str]:
    return {rr._norm_number(t) for t in rr._numbers_in(text or "")}


def check(slot: dict, text: str, p: dict, *, job_keywords: list[str], unshown: list[str],
          confirmed_text: str = "", tools: Optional[list[str]] = None) -> list[str]:
    """The rules a rewrite must meet; [] when it passes. `tools` are the candidate's
    real tools (master skills): one the source names must stay in the rewrite."""
    text = str(text or "").strip()
    if not text:
        return ["empty"]
    src = _source(slot)
    result = str(slot.get("result") or "")
    confirmed_text = "\n".join(t for t in (confirmed_text, result) if t)
    problems = []
    if slot.get("length") == "short" and _words(text) > max(SHORT_MAX, _words(src)):
        problems.append(f"too long for this bullet; at most {SHORT_MAX - 2} words")
    if result:
        if _nums(result) - _nums(text) or (not _nums(result) and rr.bullet_grounding(result, [text]) < 0.4):
            problems.append(f'leaves out the result the candidate confirmed: "{result}"')
    # A merged or two-part bullet must still tell every part.
    words = rr._content_words(text)
    for unit in [u for x in slot["sources"] for u in rr._master_units(x)] if slot.get("kind") != "note" else []:
        if not rr._carried(unit, words, _nums(text)):
            problems.append(f'loses this part of the source: "{unit[:140]}"')
    if _words(text) > MAX_WORDS + (RESULT_ROOM if result else WORD_SLACK):
        problems.append(f"over {MAX_WORDS} words")
    gone = [t for t in tools or [] if keyword_present(t, src) and not keyword_present(t, text)]
    # "Spark SQL" kept as "SQL", or "Fabric Warehouse" inside a longer name, is not a loss.
    gone = [t for t in gone if not any(keyword_present(t, o) or keyword_present(o, t)
                                       for o in tools or [] if o != t and keyword_present(o, text))]
    if gone:
        problems.append("dropped the source's real tool(s): " + ", ".join(gone))
    for k in p["add"].get(slot["id"], []) + p["keep"].get(slot["id"], []):
        if not keyword_present(k, text):
            problems.append(f'missing the keyword "{k}"')
    may = p.get("may", {}).get(slot["id"], [])
    planned = set(p["add"].get(slot["id"], [])) | set(p["keep"].get(slot["id"], [])) | set(may)
    for k in job_keywords:
        if k not in planned and keyword_present(k, text) and not keyword_present(k, src) \
                and not keyword_present(k, confirmed_text):
            problems.append(f'adds "{k}", which this bullet was not given')
    for t in unshown or []:
        if keyword_present(t, text) and not keyword_present(t, src):
            problems.append(f'claims {t}, which the candidate has not shown')
    new = _nums(text) - _nums(src) - _nums(confirmed_text)
    if new:
        problems.append("new number(s) the source does not give: " + ", ".join(sorted(new)))
    lost = _nums(src) - _nums(text)
    if lost:
        problems.append("dropped the source's number(s): " + ", ".join(sorted(lost)))
    if rr.bullet_grounding(text, slot["sources"] + ([src + " " + result] if result else [])) < GROUNDING_MIN:
        problems.append("drifted away from the source's real work")
    claims = [m.group(0) for m in rr.RESULT_CLAIM.finditer(text) if not rr._supported(m.group(0), src + "\n" + confirmed_text)]
    if claims:
        problems.append("claims a result the source does not state: " + ", ".join(claims))
    for k in p["add"].get(slot["id"], []) + [m for m in may if keyword_present(m, text)]:
        if re.search(r"\b(?:via|through|featuring|leveraging|including)\s+(?:the\s+)?" + re.escape(k) + r"\b", text, re.I):
            problems.append(f'"{k}" is tacked on ("via/through {k}"); name the work it describes instead')
        if re.search(r"\busing\s+(?:the\s+)?" + re.escape(k) + r"\s*\.?\s*$", text, re.I) and not rr.is_tool_keyword(k):
            problems.append(f'"{k}" is tacked on at the end; name the work it describes instead')
    for k in [m for m in may if keyword_present(m, text)] + \
            [a for a in p["add"].get(slot["id"], []) if not rr.is_tool_keyword(a)]:
        if _stacked(k, text):
            problems.append(f'"{k}" reads as a label stuck on; use it as the name of the work or leave it out')
    weak = _WEAK_OPENER.match(text)
    if weak:
        problems.append(f'opens with the weak verb "{weak.group(1)}"')
    lead = _OWNERSHIP.match(text)
    if lead and not _OWNERSHIP.match(src) and not re.search(r"\b(?:led|lead|owned?|architect\w*|drove|headed|directed)\b",
                                                             src + "\n" + confirmed_text, re.I):
        problems.append(f'opens with "{lead.group(1)}", but the source does not show the candidate led or owned it')
    if rr._placeholder_hits(text) or rr._broken(text):
        problems.append("placeholder or broken ending")
    return problems


# ── The writer ───────────────────────────────────────────────────────────────
def write(master: dict, *, role: str, company: str, must_have: list[str], nice_to_have: list[str],
          practices: list[str], unshown: list[str], contexts: Optional[dict] = None,
          confirmed_text: str = "", facts: str = "", lessons: str = "",
          notes: str = "", results: Optional[list[dict]] = None, strict: Optional[list[str]] = None,
          llm: Optional[Callable[..., Any]] = None,
          log: Callable[[str], None] = lambda m: None) -> Optional[dict]:
    """A draft in the writer's format ({summary, skills, experience, projects}) plus
    "_plan" stats, or None when the model is unavailable (the caller falls back)."""
    if llm is None:
        from danis_engine import _call_json_llm as llm
    roles = _roles(master)
    slots = build_slots(master)
    if not slots:
        return None
    # Experience points the candidate typed for this run become bullets of their
    # most recent role, written from their own words.
    lines = [l.strip(" -*•\t") for l in (notes or "").splitlines()]
    for n, line in enumerate([l for l in lines if _words(l) >= 4][:MAX_NOTE_BULLETS]):
        slots.append({"id": f"note{n}", "role": 0, "sources": [line], "kind": "note"})
    n_results = attach_results(slots, results)
    if "rhythm" in (strict or []):
        set_lengths(slots)
    contexts = contexts or {}
    unshown = [str(t) for t in unshown or []]
    unshown_l = {t.lower() for t in unshown}
    rank_terms = [k for k in list(dict.fromkeys(list(must_have) + list(practices)))
                  if str(k).lower() not in unshown_l
                  and not any(keyword_present(k, _source(s)) for s in slots)]
    ranking = {}
    if rank_terms:
        raw = llm(rank_prompt(slots, master, rank_terms, contexts, role, company),
                  temperature=0.1, max_tokens=4096, label="Planner")
        if isinstance(raw, dict):
            ranking = {str(k): v for k, v in raw.items() if isinstance(v, list)}
    p = plan(slots, master, must_have=must_have, practices=practices, unshown=unshown,
             ranking=ranking, contexts=contexts)
    n_add = sum(len(v) for v in p["add"].values())
    log(f"Planned {len(slots)} bullet(s) from your {sum(len(e.get('bullets') or []) for e in roles)} master bullet(s); "
        f"{n_add} must-have keyword(s) assigned to the work they fit"
        + (f", {sum(len(v) for v in p['may'].values())} job practice(s) offered where the work really is that practice"
           if any(p["may"].values()) else "")
        + (f"; no believable home for: {', '.join(p['unplaced'])} (Skills only)" if p["unplaced"] else "")
        + (f"; {n_results} result(s) you confirmed go into the bullets they belong to" if n_results else "") + ".")

    years = rr.career_years(master)
    job_keywords = list(dict.fromkeys(list(must_have) + list(nice_to_have) + list(practices)))
    tools = [str(s).strip() for s in master.get("skills") or [] if str(s).strip() and len(str(s).split()) <= 4]
    raw = llm(write_prompt(slots, master, p, role=role, company=company, years=years, facts=facts, lessons=lessons),
              temperature=0.3, max_tokens=8192, label="Planned Writer")
    if not isinstance(raw, dict) or not isinstance(raw.get("bullets"), dict):
        return None
    texts = {str(k): str(v).strip() for k, v in raw["bullets"].items() if isinstance(v, (str, int, float))}
    summary = str(raw.get("summary") or "").strip() or str(master.get("summary") or "")

    def failures() -> dict:
        out = {}
        for s in slots:
            why = check(s, texts.get(s["id"], ""), p, job_keywords=job_keywords, unshown=unshown,
                        confirmed_text=confirmed_text, tools=tools)
            if why:
                out[s["id"]] = {"text": texts.get(s["id"], ""), "problems": why}
        return out

    bad = failures()
    retried = len(bad)
    s_why = check_summary(summary, master, must_have, unshown, company)
    if bad or s_why:
        again = llm(write_prompt([s for s in slots if s["id"] in bad], master, p, role=role, company=company,
                                 years=years, facts=facts, lessons=lessons, feedback=bad,
                                 summary_fix={"text": summary, "problems": s_why} if s_why else None),
                    temperature=0.2, max_tokens=8192, label="Planned Writer (fixes)")
        if isinstance(again, dict) and isinstance(again.get("bullets"), dict):
            for k, v in again["bullets"].items():
                if str(k) in bad and isinstance(v, str) and v.strip():
                    texts[str(k)] = v.strip()
        if s_why and isinstance(again, dict) and str(again.get("summary") or "").strip():
            summary = str(again["summary"]).strip()
            s_why = check_summary(summary, master, must_have, unshown, company)
        bad = failures()
    if s_why and master.get("summary"):
        summary = str(master["summary"])   # the candidate's own summary; the rule pass tailors its title line

    # A slot that still fails keeps the candidate's own words (a merge keeps both).
    experience = []
    for i, e in enumerate(roles):
        bullets = []
        for s in (x for x in slots if x["role"] == i):
            if s["id"] in bad:
                own = list(s["sources"])
                if s.get("result"):   # never dropped silently, even if the line runs long
                    r = s["result"].rstrip(".")
                    own[-1] = f"{own[-1].rstrip('.')}. {r[0].upper() + r[1:]}."
                bullets.extend(own)
            else:
                bullets.append(texts[s["id"]])
        experience.append({"title": e.get("title") or e.get("role") or "", "company": e.get("company", ""),
                           "dates": e.get("dates") or e.get("date") or "", "location": e.get("location", ""),
                           "bullets": bullets})
    log(f"Wrote {len(slots) - len(bad)} of {len(slots)} bullet(s) to plan"
        + (f" ({retried} needed a second try)" if retried else "")
        + (f"; kept your own words for {len(bad)} that broke the rules" if bad else "") + ".")
    skills = [str(s) for s in master.get("skills") or []] + [k for k in list(must_have) + list(nice_to_have)
                                                             if rr.is_tool_keyword(k)]
    return {"target_role": role, "summary": summary, "skills": list(dict.fromkeys(skills)),
            "experience": experience, "projects": master.get("projects") or [],
            "_plan": {"slots": len(slots), "assigned": n_add, "unplaced": p["unplaced"],
                      "retried": retried, "kept_own_words": sorted(bad)}}
