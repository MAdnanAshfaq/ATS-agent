"""Recruiter review: the "ask Gemini if this resume is a good fit" step, built in.

After the deterministic gate, an LLM reads the finished resume the way a
skeptical recruiter and hiring manager would (fit for the role, ATS match,
interview odds) and returns flags that quote the exact line and propose a fix.

The review only proposes. Every fix is applied one at a time and kept only if
it passes the same deterministic rules the pipeline uses: built from the master
resume, no invented numbers, no placeholders, no copied job-posting text, no
lost must-have keyword, and the measured report not getting worse. Anything
that needs facts only the candidate has (a real metric, experience they may
not have) is handed to them, never made up.

A second review scores the fixed resume, so the numbers shown describe the
file the candidate downloads.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional

import resume_rules as rr
from ats_scoring import keyword_present, resume_json_text, resume_prose_text

MAX_FIXES = 12
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def enabled() -> bool:
    return os.environ.get("RECRUITER_REVIEW", "1").strip().lower() not in ("0", "false", "off", "no")


def _view(resume: dict) -> dict:
    return {
        "summary": resume.get("summary") or "",
        "skills": list(resume.get("skills") or []),
        "experience": [{"company": e.get("company", ""), "title": e.get("title") or e.get("role") or "",
                        "dates": e.get("dates", ""), "bullets": list(e.get("bullets") or [])}
                       for e in (resume.get("experience") or []) if isinstance(e, dict)],
        "education": resume.get("education") or [],
        "certifications": resume.get("certifications") or [],
    }


_MEASURED_CATS = ("impact", "tone", "hierarchy", "keyword_stuffing", "redundancy", "padding", "artifact", "vague",
                  "copied_jd", "grounding", "summary", "core_themes", "writing_style")


def measured_issues(report: Optional[dict]) -> list[str]:
    """The report's line-level findings the review should propose fixes for."""
    return [f["issue"] for f in ((report or {}).get("findings") or [])
            if f.get("fix") == "pipeline" and f.get("category") in _MEASURED_CATS][:25]


def build_prompt(resume: dict, master: dict, jd_text: str, role: str, company: str,
                 keywords: Optional[list] = None, unshown_tools: Optional[list] = None,
                 measured: Optional[list] = None, confirmed_text: str = "") -> str:
    unshown = [str(k) for k in (unshown_tools or [])]
    keywords = [str(k) for k in (keywords or []) if str(k) not in unshown]
    master_view = {k: v for k, v in _view(master).items() if k != "summary"}
    from system_knowledge import brief
    return brief("Recruiter Review step") + f"""
In this step you act as a skeptical senior recruiter and the hiring manager for "{role}" at {company}.
A candidate tailored their resume to this job. Judge it as you would before deciding whether to call them:
1. Is it a good fit for the role?
2. Will it pass the ATS keyword screen?
3. How likely is an interview, and what would make you hesitate?

The candidate's MASTER RESUME is their real history. The tailored resume re-words that real work in this job's
vocabulary ({", ".join(keywords[:40]) or "see the posting"}) on purpose; re-wording real work is fine. Flag a
keyword's placement only when it is not believable: wrong era for the dates, wrong industry for that company, beyond
the title's seniority, crammed in with other tools, or it inflates the scope of the real work.
Job tools the candidate has NOT shown ({", ".join(unshown) or "none"}) are deliberately listed in Skills only, so ATS
scans find them; do NOT flag them in Skills. DO flag any bullet or summary line that claims one of them as work done,
and rewrite it with the tools the master really shows for that role.
Anything else the master does not support (new numbers, new duties, other new tools) IS a credibility risk.

Flag every problem a careful reviewer would raise, for example:
- artifact: unfinished placeholders ("X%", "[metric]"), awkward or broken edits, grammar slips, doubled words
- redundancy: the same keyword, phrase or achievement repeated across lines; two bullets saying the same thing
- stuffing: tools crammed into a line, a keyword forced where it does not fit the work
- padding: skills or claims nothing backs up, inflated wording, more scope or years than the history shows
- credibility: a tool outside its era or the company's business, a claim that does not fit the title or seniority,
  numbers that look invented, a line copied from the job posting
- impact: a bullet that lists a duty ("Built pipelines", "Wrote queries") instead of what changed because of it.
  Rewrite it to lead with the result the master supports (what it enabled, who used it, what it replaced or
  prevented), then how. If the master gives no result for it, use "candidate" and ask for the real one
  (e.g. "What did the Airflow migration change: run time, failures, hours saved?").
- scale: a bullet with no volume, complexity or stakes; add the figures the master gives for that role (records,
  feeds, members, partners, tenants, frequency, SLA), or ask the candidate.
- hierarchy: the strongest work buried under routine upkeep (the system reorders bullets strongest-first by itself;
  flag a line only if its wording hides how important it was).
- tone: passive, execution-heavy openers ("helped with", "worked on", "responsible for", "used") on a senior
  resume. Rewrite to open with what the candidate did themselves, but only claim ownership ("led", "owned",
  "architected", "drove") where the master shows it; otherwise ask the candidate whether they led it.
- gap: a must-have requirement the resume does not show
- fit / format: anything else that hurts fit, readability or ATS parsing

For each flag:
- "line": copy the EXACT text from the tailored resume (a full bullet, a summary sentence, or one Skills item).
  Use "" only for something missing from the resume.
- "action": "rewrite" (you give the replacement), "remove" (the line should go), "add" (real work from the master
  resume that the tailored resume dropped: "where" is that role's company, "line" is "", and "rewrite" is the bullet,
  built only from that master bullet), or "candidate" (only the candidate can fix it: a real metric, or experience
  the master does not show).
- "rewrite": for "rewrite", the full replacement line. Build it ONLY from facts in the master resume (same role):
  keep its real tools, numbers and domain, keep every job keyword the original line had (except, for a
  "credibility" flag, a tool that role's master bullets never show: leave that one out), plain past tense, one
  sentence, under 28 words. NEVER invent a number, tool, title, employer or years. NEVER write a placeholder.
  NEVER copy the job posting's wording. If a fix would need a fact the master does not give, use "candidate".
- "ask": for "candidate", the one question to ask them (e.g. "How many claims per month did this pipeline load?").

{_measured_block(measured)}{_confirmed_block(confirmed_text)}Scores are your honest estimates (0-100) for THIS resume as it stands, not after your fixes.

Return ONLY JSON:
{{"fit_score": 0, "ats_score": 0, "interview_probability": 0,
  "verdict": "one or two sentences a recruiter would say",
  "strengths": ["up to 3 short points"],
  "flags": [{{"severity": "high|medium|low", "category": "impact|scale|hierarchy|tone|artifact|redundancy|stuffing|padding|credibility|gap|fit|format",
             "where": "Summary | Skills | <company>", "line": "exact text", "problem": "what a recruiter would think",
             "action": "rewrite|remove|candidate", "rewrite": "", "ask": ""}}]}}

JOB DESCRIPTION:
{(jd_text or "")[:9000]}

MASTER RESUME (real history):
{json.dumps(master_view, ensure_ascii=False, separators=(',', ':'))}

TAILORED RESUME TO REVIEW:
{json.dumps(_view(resume), ensure_ascii=False, separators=(',', ':'))}"""


def _measured_block(measured: Optional[list]) -> str:
    if not measured:
        return ""
    return ("THE SYSTEM'S CHECKS ALREADY FOUND THESE (fix each one: a rewrite flag, or a candidate question when only "
            "they know the fact):\n" + "\n".join(f"- {m}" for m in measured) + "\n\n")


def _confirmed_block(confirmed_text: str) -> str:
    if not (confirmed_text or "").strip():
        return ""
    return ("THE CANDIDATE TOLD US (counts as fact, like the master resume; use these results, numbers and tools in "
            "the matching lines):\n" + confirmed_text.strip()[:3000] + "\n\n")


def _clamp(v: Any) -> Optional[int]:
    try:
        return max(0, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return None


def normalize_review(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    flags = []
    for f in raw.get("flags") or []:
        if not isinstance(f, dict) or not str(f.get("problem") or "").strip():
            continue
        action = str(f.get("action") or "").strip().lower()
        flags.append({
            "severity": str(f.get("severity") or "medium").lower() if str(f.get("severity") or "").lower() in SEVERITY_RANK else "medium",
            "category": str(f.get("category") or "other").strip().lower(),
            "where": str(f.get("where") or "").strip(),
            "line": str(f.get("line") or "").strip(),
            "problem": str(f.get("problem") or "").strip(),
            "action": action if action in ("rewrite", "remove", "candidate", "add") else "candidate",
            "rewrite": str(f.get("rewrite") or "").strip(),
            "ask": str(f.get("ask") or "").strip(),
        })
    flags.sort(key=lambda f: SEVERITY_RANK.get(f["severity"], 9))
    return {
        "fit_score": _clamp(raw.get("fit_score")),
        "ats_score": _clamp(raw.get("ats_score")),
        "interview_probability": _clamp(raw.get("interview_probability")),
        "verdict": str(raw.get("verdict") or "").strip(),
        "strengths": [str(s).strip() for s in (raw.get("strengths") or []) if str(s).strip()][:3],
        "flags": flags,
    }


def review(resume: dict, master: dict, jd_text: str, role: str, company: str, keywords: Optional[list] = None,
           llm: Optional[Callable[..., Any]] = None, unshown_tools: Optional[list] = None,
           measured: Optional[list] = None, confirmed_text: str = "") -> Optional[dict]:
    if llm is None:
        from danis_engine import _call_json_llm as llm
    raw = llm(build_prompt(resume, master, jd_text, role, company, keywords, unshown_tools, measured, confirmed_text),
              temperature=0.2, max_tokens=8192, label="Recruiter Review")
    return normalize_review(raw)


# ── Locating and applying one fix ────────────────────────────────────────────
def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w%+$.,-]+", " ", (t or "").lower())).strip(" .")


def locate(resume: dict, line: str) -> Optional[tuple]:
    """('summary', start, end) | ('bullet', role_idx, bullet_idx) | ('skill', idx), or None."""
    if not line:
        return None
    target = _norm(line)
    roles = [e for e in (resume.get("experience") or []) if isinstance(e, dict)]
    best, best_score = None, 0.0
    for i, e in enumerate(roles):
        for j, b in enumerate(e.get("bullets") or []):
            if _norm(str(b)) == target:
                return ("bullet", i, j)
            score = rr._overlap(str(b), line)
            if score > best_score:
                best, best_score = ("bullet", i, j), score
    for i, s in enumerate(resume.get("skills") or []):
        if _norm(str(s)) == target:
            return ("skill", i)
    summary = str(resume.get("summary") or "")
    if summary and _norm(summary) == target:
        return ("summary", 0, len(summary))
    # A summary sentence or clause, never a lone word ("Snowflake" is not a line).
    if len(line.split()) >= 4 and line in summary:
        k = summary.index(line)
        return ("summary", k, k + len(line))
    return best if best_score >= 0.75 else None


_RESULT_CLAIM = rr.RESULT_CLAIM
_LEAD_CLAIM = re.compile(r"^\s*(?:led|lead|owned|own|architected|drove|spearheaded|directed|headed|managed|"
                         r"championed|founded)\b", re.I)


# Reviewer categories that mean "this line claims something the candidate did not do".
FALSE_CLAIM_CATEGORIES = ("credibility", "padding")


def unbacked_in_role(keywords: list[str], line: str, role_master: list[str], confirmed_text: str = "") -> list[str]:
    """Job keywords in a line that this role's own master bullets (and what the
    candidate has confirmed) never show: removing them from that line is honest."""
    if not role_master:
        return []
    source = "\n".join(role_master) + "\n" + (confirmed_text or "")
    return [k for k in keywords if keyword_present(k, line) and not keyword_present(k, source)]


def _line_problems(new: str, old: str, where: str, role_master: list[str], master: dict,
                   jd_core: str, keywords: list[str], unshown: Optional[list[str]] = None,
                   confirmed_text: str = "", role: str = "", false_claim: bool = False) -> list[str]:
    """Why a proposed line is not acceptable (empty list = acceptable)."""
    why = []
    if where == "summary" and role and rr.summary_claims_unheld_title(new, role, master)             and not rr.summary_claims_unheld_title(old, role, master):
        why.append(f"presents the candidate as '{role}', a title they have not held")
    if not new or len(new.split()) < 4:
        why.append("too short")
    limit = 75 if where == "summary" else 30
    if len(new.split()) > limit:
        why.append("too long")
    probe = {"summary": new} if where == "summary" else {"experience": [{"company": "x", "bullets": [new]}]}
    if rr.artifact_issues(probe):
        why.append("has a placeholder or broken text")
    master_nums = {rr._norm_number(t) for t in rr._numbers_in(resume_json_text(master) + "\n" + (confirmed_text or ""))}
    old_nums = {rr._norm_number(t) for t in rr._numbers_in(old)}
    invented = [t for t in rr._numbers_in(new) if rr._norm_number(t) not in master_nums | old_nums]
    if invented:
        why.append("adds a number your master resume does not have (" + ", ".join(invented) + ")")
    m = rr._INFLATED.search(new)
    if m and not re.search(re.escape(m.group(0)), resume_json_text(master), re.I):
        why.append(f"inflated wording ('{m.group(0)}')")
    # A result is a claim: "reduced time-to-insight" needs a source like a number does.
    # Purpose ("to enable", "so partners see") is fine; a measured-sounding gain is not.
    gained = [m.group(0) for m in _RESULT_CLAIM.finditer(new) if not re.search(
        r"\b" + re.escape(re.sub(r"(?:ting|ing|ed|es|e|s)$", "", m.group(0).lower())[:5] or m.group(0)), old + "\n" + "\n".join(role_master) + "\n" + (confirmed_text or ""), re.I)]
    if gained:
        why.append("claims a result the master resume does not give (" + ", ".join(gained) + "); ask the candidate for it")
    lead = _LEAD_CLAIM.match(new)
    if lead and not _LEAD_CLAIM.match(old):
        root = lead.group(0).strip().lower()[:4]
        if not re.search(r"\b" + re.escape(root), "\n".join(role_master) + "\n" + (confirmed_text or ""), re.I):
            why.append(f"claims ownership ('{lead.group(0).strip()}') your master resume does not show for that role")
    if where == "bullet":
        hits = [k for k in keywords if keyword_present(k, new)]
        if len(hits) >= rr.MAX_KEYWORDS_PER_LINE and len(hits) > len([k for k in keywords if keyword_present(k, old)]):
            why.append("packs more job keywords into the line")
    if jd_core and rr.copied_jd_phrases(probe, jd_core, master):
        why.append("copies the job posting")
    unshown = list(unshown or [])
    # Taking a tool the candidate has not shown out of a line is the fix, not a loss.
    # So is taking out a keyword this role's own master bullets never show, when the
    # reviewer flagged the line as a false claim (AWS written into an Azure-only job).
    excused = set(unshown) | set(unbacked_in_role(keywords, old, role_master, confirmed_text) if false_claim else [])
    dropped = [k for k in keywords if k not in excused and keyword_present(k, old) and not keyword_present(k, new)]
    claims = [k for k in unshown if keyword_present(k, new)]
    if claims:
        why.append("claims a tool your master resume does not show: " + ", ".join(claims))
    if rr.lost_confirmed_results(old, new, confirmed_text):
        why.append("leaves out a result the candidate confirmed")
    if dropped:
        why.append("drops job keyword(s) the line carried: " + ", ".join(dropped))
    added = [k for k in keywords if keyword_present(k, new) and not keyword_present(k, old)
             and not keyword_present(k, "\n".join(role_master))]
    if len(added) > 1:
        why.append("adds several new tools: " + ", ".join(added))
    if where == "bullet" and role_master and not (set(rr._numbers_in(new)) & set(rr._numbers_in("\n".join(role_master)))) \
            and rr.bullet_grounding(new, role_master) < rr.GROUNDING_MIN:
        why.append("is not built from your real work in that role")
    return why


RESTORE_GROUNDING = 0.4   # a restored bullet must be mostly the master bullet's own words


def _evidence_gaps(report: dict) -> int:
    """How many master bullets the report says no longer show up anywhere."""
    n = 0
    for f in report.get("findings") or []:
        m = re.search(r"(\d+) of your own bullet\(s\) no longer show up", str(f.get("issue") or ""))
        if f.get("category") == "grounding" and m:
            n += int(m.group(1))
    return n


def _role_index(roles: list[dict], where: str) -> Optional[int]:
    w = (where or "").strip().lower()
    if not w:
        return None
    for i, e in enumerate(roles):
        c = str(e.get("company") or "").strip().lower()
        if c and (c == w or c in w or w in c):
            return i
    return None


def restore_problems(f: dict, roles: list[dict], master_roles: list[dict], master: dict, jd_core: str,
                     keywords: list[str], unshown_tools: Optional[list[str]], confirmed_text: str,
                     role: str) -> tuple[list[str], Optional[int]]:
    """Why an "add" (put dropped master work back) cannot be applied, and the role index."""
    i = _role_index(roles, f.get("where", ""))
    if i is None or i >= len(master_roles):
        return ["names no role of the resume to put it back in"], None
    new = str(f.get("rewrite") or "").strip()
    mb = [str(b) for b in (master_roles[i].get("bullets") or [])]
    if len(roles[i].get("bullets") or []) >= rr.role_cap(i, len(mb)):
        return ["that role is at its bullet limit (ask HollaBuddy to swap it for a weaker bullet)"], i
    why = _line_problems(new, "", "bullet", mb, master, jd_core, keywords, unshown_tools, confirmed_text, role)
    if new and rr.bullet_grounding(new, mb) < RESTORE_GROUNDING:
        why.append("is not real work from that role's master bullets")
    if any(rr._overlap(new, str(b)) >= rr.NEAR_DUPLICATE for b in roles[i].get("bullets") or []):
        why.append("repeats a bullet the role already has")
    return why, i


def apply_fixes(resume: dict, master: dict, rev: dict, *, keywords: list[str], must_have: list[str],
                jd_text: str, company: str, report_fn: Callable[[dict], dict],
                shape_fn: Callable[[dict], dict] = lambda r: r,
                unshown_tools: Optional[list[str]] = None, confirmed_text: str = "",
                role: str = "") -> tuple[dict, list[dict], list[dict]]:
    """Apply the review's rewrite/remove fixes one at a time, keeping each only if
    the line passes the rules and the measured report does not get worse.
    Returns (resume, applied, rejected)."""
    current = json.loads(json.dumps(resume))
    report = report_fn(current)
    jd_core = rr.jd_core_text(jd_text, company) if jd_text else ""
    master_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)]
    applied, rejected = [], []

    def must_gaps(rep: dict) -> int:
        return len([k for k in rep["keywords_missing"] if k in must_have]) + \
            len([k for k in rep["keywords_skills_only"] if k in must_have])

    for f in [f for f in rev.get("flags") or [] if f["action"] in ("rewrite", "remove", "add")][:MAX_FIXES]:
        excused: list[str] = []  # must-haves this fix may honestly move to Skills only
        cand = json.loads(json.dumps(current))
        roles = [e for e in (cand.get("experience") or []) if isinstance(e, dict)]
        if f["action"] == "add":
            # Real master work the tailoring dropped: put it back in its own role.
            why, i = restore_problems(f, roles, master_roles, master, jd_core, keywords, unshown_tools,
                                      confirmed_text, role)
            if why:
                rejected.append({**f, "why": "; ".join(why)})
                continue
            roles[i].setdefault("bullets", []).append(f["rewrite"])
            old = ""
            loc = ("add",)
        else:
            loc = locate(current, f["line"])
        if loc is None:
            rejected.append({**f, "why": "could not find that line in the resume"})
            continue
        if loc[0] == "add":
            pass
        elif loc[0] == "bullet":
            _, i, j = loc
            old = str(roles[i]["bullets"][j])
            if f["action"] == "remove":
                if len(roles[i]["bullets"]) <= rr.MIN_BULLETS_PER_ROLE:
                    rejected.append({**f, "why": "that role would have too few bullets"})
                    continue
                del roles[i]["bullets"][j]
            else:
                mb = [str(b) for b in (master_roles[i].get("bullets") or [])] if i < len(master_roles) else []
                false_claim = f.get("category") in FALSE_CLAIM_CATEGORIES
                why = _line_problems(f["rewrite"], old, "bullet", mb, master, jd_core, keywords, unshown_tools, confirmed_text, role,
                                     false_claim=false_claim)
                if why:
                    rejected.append({**f, "why": "; ".join(why)})
                    continue
                if false_claim:
                    excused = [k for k in unbacked_in_role(keywords, old, mb, confirmed_text)
                               if not keyword_present(k, f["rewrite"])]
                roles[i]["bullets"][j] = f["rewrite"]
        elif loc[0] == "summary":
            _, a, b = loc
            summary = str(cand.get("summary") or "")
            old = summary[a:b]
            if f["action"] == "remove":
                new_summary = (summary[:a] + summary[b:]).strip()
                if len(new_summary.split()) < 12:
                    rejected.append({**f, "why": "the summary would be too short"})
                    continue
            else:
                new_summary = summary[:a] + f["rewrite"] + summary[b:]
                why = _line_problems(new_summary, summary, "summary", [], master, jd_core, keywords, unshown_tools, confirmed_text,
                                     role)
                if why:
                    rejected.append({**f, "why": "; ".join(why)})
                    continue
            cand["summary"] = re.sub(r"\s{2,}", " ", new_summary).strip()
        else:
            _, k = loc
            old = str(cand["skills"][k])
            if f["action"] != "remove" or any(keyword_present(m, old) for m in must_have):
                rejected.append({**f, "why": "skills are only removed, and never a must-have keyword"})
                continue
            del cand["skills"][k]

        cand = shape_fn(cand)
        new_report = report_fn(cand)
        # A must-have that leaves a line only because that role never did it is a
        # credibility fix: it stays in Skills, and that move alone is not "worse".
        moved = [k for k in must_have if k in new_report["keywords_skills_only"]
                 and k not in report["keywords_skills_only"]]
        honest_move = bool(moved) and set(moved) <= set(excused)
        # Real evidence put back is worth a style nit it may bring (rhythm, impact),
        # as long as the "your own work is gone" finding really went away.
        restored = f["action"] == "add" and _evidence_gaps(new_report) < _evidence_gaps(report)
        worse = (new_report["counts"]["blocker"] > report["counts"]["blocker"] + (1 if honest_move else 0)
                 or must_gaps(new_report) > must_gaps(report) + (len(moved) if honest_move else 0)
                 or len(new_report["keywords_missing"]) > len(report["keywords_missing"])
                 or new_report["counts"]["pipeline_fixable"] > report["counts"]["pipeline_fixable"]
                 + (1 if honest_move or restored else 0))
        if worse:
            rejected.append({**f, "why": "it would make the measured checks worse (lost keyword or new issue)"})
            continue
        current, report = cand, new_report
        applied.append({"severity": f["severity"], "category": f["category"], "where": f["where"],
                        "problem": f["problem"], "old": old,
                        "new": f["rewrite"] if f["action"] in ("rewrite", "add") else "(removed)"})
    return current, applied, rejected


def run(resume: dict, master: dict, *, jd_text: str, role: str, company: str, keywords: list[str],
        must_have: list[str], report_fn: Callable[[dict], dict], shape_fn: Callable[[dict], dict] = lambda r: r,
        log: Callable[..., None] = lambda *a, **k: None,
        llm: Optional[Callable[..., Any]] = None,
        unshown_tools: Optional[list[str]] = None, confirmed_text: str = "") -> tuple[dict, Optional[dict]]:
    """Review, fix what can be fixed safely, re-review. Returns (resume, summary).
    The review is handed the report's own findings (impact, tone, stuffing, ...)
    so it proposes a fix for each, not only what it happens to notice."""
    first = review(resume, master, jd_text, role, company, keywords, llm=llm, unshown_tools=unshown_tools,
                   measured=measured_issues(report_fn(resume)), confirmed_text=confirmed_text)
    if not first:
        log("The recruiter review could not run (model unavailable); the resume is unchanged.", "warning")
        return resume, None
    log(f"First read: fit {first['fit_score']}, ATS {first['ats_score']}, interview chance "
        f"{first['interview_probability']}%. {len(first['flags'])} flag(s): "
        + "; ".join(f["problem"][:80] for f in first["flags"][:4]), "working")
    fixed, applied, rejected = apply_fixes(resume, master, first, keywords=keywords, must_have=must_have,
                                           jd_text=jd_text, company=company, report_fn=report_fn, shape_fn=shape_fn,
                                           unshown_tools=unshown_tools, confirmed_text=confirmed_text,
                                           role=role)
    final = first
    if applied:
        log(f"Applied {len(applied)} fix(es); {len(rejected)} suggestion(s) rejected by the rules. Re-reviewing...", "working")
        final = review(fixed, master, jd_text, role, company, keywords, llm=llm, unshown_tools=unshown_tools,
                       measured=measured_issues(report_fn(fixed)), confirmed_text=confirmed_text) or first
    still = [f for f in final["flags"] if f["action"] != "candidate"] if final is not first else \
        [f for f in first["flags"] if f["action"] != "candidate" and not any(a["problem"] == f["problem"] for a in applied)]
    summary = {
        "before": {k: first[k] for k in ("fit_score", "ats_score", "interview_probability")},
        "after": {k: final[k] for k in ("fit_score", "ats_score", "interview_probability")},
        "verdict": final["verdict"],
        "strengths": final["strengths"],
        "fixed": applied,
        "rejected": [{"problem": r["problem"], "line": r["line"], "why": r["why"]} for r in rejected],
        "remaining": [{"severity": f["severity"], "category": f["category"], "where": f["where"],
                       "line": f["line"], "problem": f["problem"]} for f in still],
        "needs_you": [{"severity": f["severity"], "where": f["where"], "problem": f["problem"],
                       "ask": f["ask"] or f["problem"]} for f in final["flags"] if f["action"] == "candidate"],
        "rounds": 2 if final is not first else 1,
    }
    # The system's own questions (results and ownership no source gives), so the
    # candidate is always asked even when the AI reviewer did not think to.
    have = " ".join(q["ask"] for q in summary["needs_you"])
    for q in candidate_questions(fixed, master, confirmed_text, role):
        if q["line"][:60] not in have:
            summary["needs_you"].append({"severity": "medium", "where": q["where"], "problem": q["kind"], "ask": q["ask"]})
    a = summary["after"]
    log(f"Recruiter verdict: fit {a['fit_score']}, ATS {a['ats_score']}. "
        f"{len(applied)} fixed, {len(summary['remaining'])} left, {len(summary['needs_you'])} need your input.",
        "success" if not summary["remaining"] else "warning")
    return fixed, summary


# ── Questions only the candidate can answer ──────────────────────────────────
MAX_QUESTIONS = 5


def candidate_questions(resume: dict, master: dict, confirmed_text: str = "", role: str = "") -> list[dict]:
    """Results and ownership the resume needs but no source gives: one short
    question per line, recent roles first. Lines the candidate already spoke
    about in confirmed_text are skipped."""
    told = confirmed_text or ""
    asked: list[dict] = []
    for g in rr.impact_gaps(resume, master, told)[:2]:
        for b in g["task_only"]:
            if told and rr._overlap(b, told) >= 0.3:
                continue
            asked.append({"where": g["company"], "line": b, "kind": "result",
                          "ask": f"At {g['company']}, what changed because of this? \"{b[:110]}\" "
                                 f"(time saved, failures or cost cut, people or partners served, before -> after)"})
    senior = bool(rr.seniority_tone_gap(resume, role)) if role else False
    for w in rr.weak_tone_bullets(resume):
        if senior or w["opener"].lower().startswith(("helped", "assisted", "worked", "participated", "contributed",
                                                     "supported", "involved")):
            asked.append({"where": w["company"], "line": w["bullet"], "kind": "ownership",
                          "ask": f"Did you own or lead this at {w['company']}, or support someone who did? "
                                 f"\"{w['bullet'][:110]}\""})
    # Ownership questions first (they change the voice of a whole line), then results.
    asked.sort(key=lambda q: q["kind"] != "ownership")
    return asked[:MAX_QUESTIONS]


# ── On demand: what HollaBuddy runs when asked "is this a good fit?" ─────────
def review_and_fix(resume: dict, master: dict, *, jd_text: str, role: str, company: str, keywords: list[str],
                   platform: Any = None, confirmed_text: str = "",
                   llm: Optional[Callable[..., Any]] = None) -> dict:
    """Check a saved tailored resume the way the pipeline's last steps do, and fix
    it: the shared rule pass, then the recruiter review with validated fixes.

    Returns {"resume": fixed resume, "changed": bool, "rule_notes": [...],
    "review": review summary or None, "report_before": ..., "report_after": ...}."""
    from resume_report import build_resume_report

    keywords = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    tiers = rr.split_keyword_tiers(keywords, jd_text, master_text=resume_json_text(master or {}),
                                   confirmed_text=confirmed_text)

    def report_fn(r: dict) -> dict:
        return build_resume_report(r, master, keywords, role, platform, jd_text=jd_text, company=company,
                                   confirmed_text=confirmed_text)

    def shape_fn(r: dict) -> dict:
        return rr.apply_system_rules(r, master, keywords=keywords, jd_text=jd_text, role=role,
                                     confirmed_text=confirmed_text, tiers=tiers)[0]

    report_before = report_fn(resume)
    polished, notes = rr.apply_system_rules(resume, master, keywords=keywords, jd_text=jd_text, role=role,
                                            confirmed_text=confirmed_text, tiers=tiers)
    fixed, summary = run(polished, master, jd_text=jd_text, role=role, company=company, keywords=keywords,
                         must_have=tiers["must_have"], report_fn=report_fn, shape_fn=shape_fn, llm=llm,
                         unshown_tools=tiers.get("unconfirmed_tools") or [], confirmed_text=confirmed_text)
    strip = lambda r: {k: v for k, v in r.items() if not str(k).startswith("_")}
    return {
        "questions": candidate_questions(fixed, master, confirmed_text, role),
        "resume": fixed,
        "changed": strip(fixed) != strip(resume),
        "rule_notes": notes,
        "review": summary,
        "report_before": report_before,
        "report_after": report_fn(fixed),
    }


def review_as_text(result: dict) -> str:
    """The on-demand review in a form HollaBuddy can read and explain."""
    if not result:
        return "No review was run for this message."
    lines = []
    rev = result.get("review")
    rb, ra = result.get("report_before") or {}, result.get("report_after") or {}
    lines.append(f"Measured report: verdict {rb.get('verdict')} -> {ra.get('verdict')}; ATS keyword score "
                 f"{rb.get('keyword_score')}% -> {ra.get('keyword_score')}%; must-have in bullets "
                 f"{(ra.get('coverage') or {}).get('must_have_in_bullets')}; blockers "
                 f"{(rb.get('counts') or {}).get('blocker')} -> {(ra.get('counts') or {}).get('blocker')}.")
    if result.get("rule_notes"):
        lines.append("Fixed by the system's rules: " + " ".join(result["rule_notes"]))
    if rev:
        b, a = rev["before"], rev["after"]
        lines.append(f"Recruiter review (AI estimate, not a measurement): fit {b['fit_score']} -> {a['fit_score']}, "
                     f"ATS {b['ats_score']} -> {a['ats_score']}, interview chance {b['interview_probability']}% -> "
                     f"{a['interview_probability']}%. Verdict: {rev['verdict']}")
        if rev["strengths"]:
            lines.append("Strengths: " + "; ".join(rev["strengths"]))
        for f in rev["fixed"]:
            if not f["old"]:
                lines.append(f"PUT BACK ({f['category']}): {f['problem']} | restored your own work: \"{f['new'][:140]}\"")
                continue
            lines.append(f"FIXED ({f['category']}): {f['problem']} | was: \"{f['old'][:140]}\" | now: \"{f['new'][:140]}\"")
        for r in rev["rejected"][:6]:
            lines.append(f"NOT APPLIED (rule check): {r['problem']} | why: {r['why']}")
        for f in rev["remaining"]:
            lines.append(f"STILL OPEN ({f['severity']}, {f['category']}, {f['where']}): {f['problem']} | line: \"{f['line'][:140]}\"")
        for q in rev["needs_you"]:
            lines.append(f"NEEDS THE CANDIDATE ({q['where']}): {q['ask']}")
    else:
        lines.append("The recruiter review could not run (model unavailable); only the measured checks and rule fixes above apply.")
    for f in (ra.get("findings") or []):
        if f.get("fix") == "pipeline" and f.get("category") in ("impact", "tone", "hierarchy", "keyword_stuffing"):
            lines.append(f"STILL OPEN (measured, {f['category']}): {f['issue'][:240]}")
    if not rev:
        for q in result.get("questions") or []:
            lines.append(f"NEEDS THE CANDIDATE ({q['kind']}): {q['ask']}")
    for f in (ra.get("findings") or []):
        if f.get("fix") in ("master", "you"):
            lines.append(f"REPORT ({f['fix']}): {f['issue'][:220]}")
    lines.append("The fixed resume " + ("IS being saved now and the Word/PDF files rebuilt." if result.get("changed")
                                        else "did not change: nothing passed the checks that was worth applying."))
    return "\n".join(lines)
