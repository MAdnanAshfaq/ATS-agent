"""
danis_engine.py — Advanced Multi-Agent Resume & Cover Letter Tailoring Engine.
Directly implements the 4-role native team workflow and Rules 0–16 from ResumeHQ (jananthan30/Resume-Builder).

Roles:
1. Researcher: Extracts atomic hard requirements, soft requirements, and target competencies from the JD.
2. Writer: Rewrites resume using strict Rules 0-16 (front-loaded value, plain verbs, burstiness, zero deadwood).
3. Auditor: Independent gatekeeper running Claim Provenance Audit and Human Voice Audit (exit 0 gate).
4. Editor: Corrects any explicit auditor findings if audit fails.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Optional

from google import genai
from google.genai import types

from gemini_client import (
    get_gemini_client, is_quota_error, rotate_key, get_all_gemini_keys,
    get_standard_genai_config, get_candidate_models, record_model_failure, record_model_success
)
from human_voice_audit import audit_resume_dict, load_ai_tells


def _clean_json(text: str) -> str:
    """Strip markdown code fences and extraneous text from LLM responses, returning
    the first complete JSON object or array (models sometimes append a second
    value or prose after it, which json.loads rejects as "Extra data")."""
    text = re.sub(r'^```(?:json)?\s*', '', text.strip(), flags=re.MULTILINE)
    text = re.sub(r'\s*```$', '', text.strip(), flags=re.MULTILINE).strip()
    starts = [i for i in (text.find('{'), text.find('[')) if i >= 0]
    if starts:
        start = min(starts)
        try:
            _, end = json.JSONDecoder().raw_decode(text[start:])
            return text[start:start + end]
        except ValueError:
            pass
    match = re.search(r'(\{[\s\S]*\})', text)
    if match:
        return match.group(1).strip()
    return text


# Every cliché opener in data/ai_tells.json has a plain replacement here, so the
# auditor never re-flags an opener the cleanup could have fixed.
_OPENER_VERB_SWAPS = {
    "spearheaded": "Led", "spearhead": "Lead", "spearheading": "Leading",
    "leveraged": "Used", "leverage": "Use", "leveraging": "Using",
    "utilized": "Used", "utilize": "Use", "utilizing": "Using",
    "facilitated": "Ran", "facilitate": "Run", "facilitating": "Running",
    "ensured": "Maintained", "ensure": "Maintain", "ensuring": "Maintaining",
    "demonstrated": "Showed", "demonstrate": "Show", "demonstrating": "Showing",
    "collaborated": "Worked", "collaborate": "Work", "collaborating": "Working",
    "streamlined": "Simplified", "streamline": "Simplify", "streamlining": "Simplifying",
    "championed": "Led", "champion": "Lead", "championing": "Leading",
    "fostered": "Built", "foster": "Build", "fostering": "Building",
    "harnessed": "Used", "harness": "Use", "harnessing": "Using",
    "navigated": "Handled", "navigate": "Handle", "navigating": "Handling",
    "liaised": "Worked", "liaise": "Work", "liaising": "Working",
    "interfaced": "Worked", "interface": "Work", "interfacing": "Working",
    "orchestrated": "Coordinated", "orchestrate": "Coordinate", "orchestrating": "Coordinating",
    "pioneered": "Introduced", "pioneer": "Introduce", "pioneering": "Introducing",
    "revolutionized": "Overhauled", "revolutionize": "Overhaul", "revolutionizing": "Overhauling",
    "architected": "Designed", "architect": "Design", "architecting": "Designing",
    "empowered": "Enabled", "empower": "Enable", "empowering": "Enabling",
    "elevated": "Improved", "elevate": "Improve", "elevating": "Improving",
    "unlocked": "Delivered", "unlock": "Deliver", "unlocking": "Delivering",
    "synergized": "Combined", "synergize": "Combine", "synergizing": "Combining",
}

# Mid-sentence swaps for every banned word/phrase in data/ai_tells.json that has
# no technical meaning. "dynamic" is only swapped in non-technical phrases, so
# "dynamic programming" or "dynamic SQL" survive.
_ANYWHERE_SWAPS = [
    (r"\bleveraging\b", "using"), (r"\butilizing\b", "using"), (r"\butilize\b", "use"),
    (r"\bseamlessly\b", "smoothly"), (r"\bseamless\b", "smooth"),
    (r"\bcutting-edge\b", "modern"), (r"\bstate-of-the-art\b", "modern"),
    (r"\ba testament to\b", "proof of"), (r"\btapestry\b", "mix"), (r"\btestament\b", "proof"),
    (r"\bpivotal\b", "key"), (r"\btransformative\b", "major"), (r"\btransformational\b", "major"),
    (r"\bgroundbreaking\b", "new"), (r"\btrailblazing\b", "new"),
    (r"\bsynergies\b", "gains"), (r"\bsynergy\b", "collaboration"),
    (r"\brobust\b", "reliable"), (r"\bholistic\b", "end-to-end"), (r"\bmultifaceted\b", "varied"),
    (r"\bgame-changer\b", "major improvement"), (r"\bbeacon\b", "example"),
    (r"\b(?-i:cornerstone)\b", "core"), (r"\blinchpin\b", "core"), (r"\bvibrant\b", "active"),
    (r"\bparamount\b", "essential"), (r"\brelentless\b", "steady"), (r"\bunwavering\b", "steady"),
    (r"\bcrucible\b", "test"), (r"\bmyriad of\b", "many"), (r"\bmyriad\b", "many"),
    (r"\ba plethora of\b", "many"), (r"\bplethora of\b", "many"), (r"\bplethora\b", "many"),
    (r"\bdelved into\b", "dug into"), (r"\bdelving into\b", "digging into"), (r"\bdelve into\b", "dig into"),
    (r"\bdelved\b", "dug"), (r"\bdelving\b", "digging"), (r"\bdelve\b", "dig"),
    (r"\bplayed a (?:vital|key|pivotal|critical) role in\b", "worked on"), (r"\bplay a vital role in\b", "work on"),
    (r"\bserves as a\b", "is a"), (r"\bserved as a\b", "was a"),
    (r"\bstands as a\b", "is a"), (r"\bstood as a\b", "was a"),
    (r"\bdeep dive\b", "detailed review"), (r"\bat the forefront of\b", "leading"),
    (r"\bat the forefront\b", "in the lead"), (r"\bever-evolving\b", "changing"),
    (r"\bfast-paced environment\b", "fast-moving team"), (r"\bdeeply rooted\b", "grounded"),
    (r"\bit is worth noting that\s*", ""), (r"\bit is worth noting\s*", ""),
    (r"\bdynamic(?= (?:and|team|teams|environment|environments|professional|leader|individual|role|workplace|company))", "fast-moving"),
]


def _swap_keep_case(match: re.Match, replacement: str) -> str:
    word = match.group(0)
    return replacement[0].upper() + replacement[1:] if word[:1].isupper() else replacement


def _clean_phrase(text: str) -> str:
    if not isinstance(text, str):
        return text
    res = text
    for pat, rep in _ANYWHERE_SWAPS:
        res = re.sub(pat, lambda m, r=rep: _swap_keep_case(m, r), res, flags=re.IGNORECASE)
    res = re.sub(r"(^|(?<=[.!?]\s))(?:Furthermore|Moreover|Additionally|Consequently|Notably|In summary|In conclusion),\s*(\w)",
                 lambda m: m.group(1) + m.group(2).upper(), res)
    # Mid-sentence connectives the auditor bans.
    res = re.sub(r",?\s*\b(?:moreover|furthermore|additionally|consequently|notably)\b,?", lambda m: "," if m.group(0).startswith(",") else "", res, flags=re.IGNORECASE)
    import resume_rules as _rr
    res = _rr.clean_text_artifacts(res)
    if res[:1].islower():
        res = res[0].upper() + res[1:]
    return res


def _clean_bullet(text: str) -> str:
    if not isinstance(text, str):
        return text
    res = _clean_phrase(text)
    m = re.match(r"^(\W*)([A-Za-z]+)(.*)$", res, flags=re.S)
    if m and m.group(2).lower() in _OPENER_VERB_SWAPS:
        res = m.group(1) + _OPENER_VERB_SWAPS[m.group(2).lower()] + m.group(3)
    return res


def deterministic_voice_cleanup(draft_resume: dict) -> dict:
    """Local cleanup of AI clichés (0 API calls). Verb swaps apply only to the
    first word of a bullet; mid-sentence swaps only to non-technical filler words."""
    if not isinstance(draft_resume, dict):
        return draft_resume
    try:
        cleaned = json.loads(json.dumps(draft_resume))
    except Exception:
        cleaned = dict(draft_resume)

    if isinstance(cleaned.get("summary"), str):
        s = cleaned["summary"]
        for opener in (r"^[Rr]esults-driven\s+", r"^[Rr]esults-oriented\s+", r"^[Dd]ynamic and experienced\s+",
                       r"^[Ss]easoned\s+", r"^[Pp]assionate and dedicated\s+", r"^[Hh]ighly motivated\s+"):
            s = re.sub(opener, "", s)
        s = s[:1].upper() + s[1:] if s else s
        cleaned["summary"] = _clean_phrase(s)

    for exp in cleaned.get("experience", []) or []:
        if isinstance(exp, dict) and isinstance(exp.get("bullets"), list):
            exp["bullets"] = [_clean_bullet(b) for b in exp["bullets"] if isinstance(b, str)]
    for pr in cleaned.get("projects", []) or []:
        if isinstance(pr, dict) and isinstance(pr.get("bullets"), list):
            pr["bullets"] = [_clean_bullet(b) for b in pr["bullets"] if isinstance(b, str)]
    _diversify_openers(cleaned)
    return cleaned


# Alternates used when one opener starts 3+ bullets (the auditor flags that),
# including openers the swaps above produce, so the cleanup never creates the repeat.
# Only one-word swaps that stay grammatical with any object ("Automated X" ->
# "Scripted X"). Verbs with no safe drop-in are left for the Editor rather than
# producing an awkward line, and no alternate is a supporting-role or cliche verb.
_OPENER_ALTERNATES = {
    "led": ["Directed", "Headed", "Ran"], "used": ["Applied", "Employed"],
    "worked": ["Partnered"], "built": ["Created", "Developed"],
    "designed": ["Planned", "Engineered"], "developed": ["Built", "Created", "Wrote"],
    "implemented": ["Deployed", "Introduced"], "created": ["Built", "Wrote"],
    "improved": ["Raised", "Boosted"], "reduced": ["Cut", "Lowered", "Trimmed"],
    "managed": ["Ran", "Oversaw"], "maintained": ["Operated", "Managed"],
    "automated": ["Scripted"], "coordinated": ["Organized", "Managed"],
    "simplified": ["Reworked"], "migrated": ["Moved", "Ported"], "optimized": ["Tuned", "Improved"],
    "delivered": ["Shipped", "Completed", "Launched"],
    "handled": ["Managed", "Resolved"], "introduced": ["Launched", "Started"],
    "overhauled": ["Rebuilt", "Reworked", "Redesigned"], "combined": ["Merged", "Unified"],
    "wrote": ["Authored", "Drafted"], "deployed": ["Shipped", "Released"], "integrated": ["Connected", "Linked"],
}


def _diversify_openers(resume: dict) -> None:
    """Keep any opener to at most 2 bullets across the resume by swapping the
    3rd+ use for an unused alternate. Mutates resume in place."""
    from collections import Counter
    bullet_lists = [e["bullets"] for e in (resume.get("experience") or [])
                    if isinstance(e, dict) and isinstance(e.get("bullets"), list)]
    counts = Counter()
    for bl in bullet_lists:
        for b in bl:
            m = re.match(r"^\W*([A-Za-z]+)", b) if isinstance(b, str) else None
            if m:
                counts[m.group(1).lower()] += 1
    seen = Counter()
    for bl in bullet_lists:
        for i, b in enumerate(bl):
            m = re.match(r"^(\W*)([A-Za-z]+)(.*)$", b, flags=re.S) if isinstance(b, str) else None
            if not m:
                continue
            verb = m.group(2).lower()
            seen[verb] += 1
            if seen[verb] <= 2 or verb not in _OPENER_ALTERNATES:
                continue
            for alt in _OPENER_ALTERNATES[verb]:
                alt_key = alt.split()[0].lower()
                if counts[alt_key] < 2:
                    bl[i] = m.group(1) + alt + m.group(3)
                    counts[alt_key] += 1
                    counts[verb] -= 1
                    break


def run_researcher_phase(
    jd_text: str,
    company: str,
    role: str,
    client: Optional[genai.Client] = None,
    missing_keywords: Optional[list[str]] = None,
    keyword_contexts: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """
    Role 1: Researcher.
    Converts raw JD and keyword contexts into an atomic requirement rubric locally (0 API calls).
    Preserves 100% of user API calls and RPM limits for the Writer phase.
    """
    hard_reqs = []
    soft_reqs = []
    if keyword_contexts:
        for kw, ctx in keyword_contexts.items():
            if ctx and len(ctx.strip()) > 8:
                hard_reqs.append(ctx.strip())
            else:
                hard_reqs.append(f"Demonstrated experience with {kw}")
    elif missing_keywords:
        hard_reqs = [f"Hands-on experience with {kw}" for kw in missing_keywords[:10]]

    if jd_text:
        for line in jd_text.splitlines():
            l_strip = line.strip().lstrip("-*• ")
            if any(w in l_strip.lower() for w in ["collaborat", "lead", "communicat", "agile", "cross-functional", "mentor"]):
                if 15 < len(l_strip) < 160 and l_strip not in soft_reqs:
                    soft_reqs.append(l_strip)
                    if len(soft_reqs) >= 4:
                        break

    canonical_titles = [role.strip()] if role else []
    # Derive canonical industry title variants
    if role:
        clean_r = role.strip()
        for prefix in ["Senior ", "Lead ", "Principal ", "Staff ", "Junior ", "Associate "]:
            if clean_r.startswith(prefix):
                base_title = clean_r[len(prefix):].strip()
                if base_title not in canonical_titles:
                    canonical_titles.append(base_title)
        if "Data Engineer" in clean_r and "Big Data Engineer" not in canonical_titles:
            canonical_titles.append("Big Data Engineer")
        if "Software Engineer" in clean_r and "Backend Engineer" not in canonical_titles:
            canonical_titles.append("Backend Engineer")

    # Keyword Evidence Matrix: 3 Tiers
    keyword_matrix = {
        "tier_1_hard_requirements": hard_reqs[:10],
        "tier_2_soft_competencies": soft_reqs[:5],
        "tier_3_canonical_titles": canonical_titles,
    }

    return {
        "role_title": role,
        "jd_text": jd_text,
        "company_name": company,
        "hard_requirements": hard_reqs[:10],
        "soft_requirements": soft_reqs[:5],
        "key_buzzwords_and_acronyms": missing_keywords or [],
        "keyword_matrix": keyword_matrix,
        "canonical_title_variants": canonical_titles,
    }


def run_writer_phase(
    base_resume: dict,
    research_rubric: dict,
    missing_keywords: list[str],
    company: str,
    role: str,
    custom_bullets: str,
    client: genai.Client,
    model_name: str = "gemini-flash-lite-latest",
    keyword_contexts: Optional[dict[str, str]] = None,
    ats_profile: Any = None,
    target_keywords: Optional[list[str]] = None,
    must_have: Optional[list[str]] = None,
    nice_to_have: Optional[list[str]] = None,
    core_themes: Optional[list[str]] = None,
    unshown_tools: Optional[list[str]] = None,
    show_in_work: Optional[list[str]] = None,
    unbacked_themes: Optional[list[str]] = None,
    lessons: str = "",
    remembered_facts: str = "",
) -> dict[str, Any]:
    """
    Role 2: Writer.
    Applies Rules 0–16 (Human Voice, So What test, Front-load value, Plain strong verbs)
    AND injects target ATS platform constraints (phrasing style, density ceiling, date format).
    """
    from platform_rules import get_profile, get_safe_mode_profile
    profile = ats_profile if ats_profile is not None else get_safe_mode_profile()
    if isinstance(profile, str):
        profile = get_profile(profile)

    ai_tells = load_ai_tells()
    _openers = [w for w in ai_tells.get("cliche_openers", []) if w.endswith("ed")]
    cliche_list = ", ".join(dict.fromkeys([w.capitalize() for w in _openers]
                                          + ["Supported", "Assisted", "Helped", "Participated in", "Contributed to"]))
    banned_list = ", ".join(ai_tells.get("banned_words", []))

    custom_section = ""
    if custom_bullets and custom_bullets.strip():
        custom_section = f"""
===================================================================
USER-SPECIFIED EXPERIENCE POINTS (MANDATORY TO INJECT INTO BULLETS):
===================================================================
The user explicitly wants these accomplishments/responsibilities added into their recent experience:
{custom_bullets.strip()}
Weave these points into the candidate's recent work experience bullets, writing them in an active, specific voice that fits the candidate's field.
"""

    facts_section = ""
    if remembered_facts and remembered_facts.strip():
        facts_section = f"""
FACTS THE CANDIDATE CONFIRMED EARLIER (true; use them as evidence in the role they belong to where they fit this job, never stretch them):
{remembered_facts.strip()}
"""
    lessons_section = f"\n{lessons.strip()}\n" if lessons and lessons.strip() else ""

    context_section = ""
    if keyword_contexts:
        ctx_items = []
        _must_set = set(must_have) if must_have is not None else None
        for kw, ctx in keyword_contexts.items():
            if _must_set is not None and kw not in _must_set:
                continue  # nice-to-have: Skills only, never pushed into bullets
            if ctx and ctx.strip():
                ctx_items.append(f'- "{kw}": JD Context: "{ctx.strip()}"')
            else:
                ctx_items.append(f'- "{kw}"')
        if ctx_items:
            context_section = f"""
===================================================================
MISSING KEYWORDS WITH EXACT JOB DESCRIPTION CONTEXT:
===================================================================
Pay careful attention to the EXACT domain meaning and context in which these keywords appear in the job description.
Do NOT treat keywords generically or hallucinate unrelated domain meanings (e.g. if 'forecasting' is used for predictive time-series data pipelines, do NOT write weather or financial forecasting):
{chr(10).join(ctx_items)}
Weave these technologies into relevant work experience bullets adhering strictly to how the target company uses them.
"""

    ats_section = f"""
TARGET ATS: {profile.display_name} ({profile.matching_style} matching)
- {"Exact-match ATS: it credits a keyword only when the JD's exact spelling appears. Use the keyword verbatim, never a synonym in its place." if profile.matching_style == "exact_weighted" else "Semantic ATS plus recruiter search: use the JD's exact spelling at least once, then natural phrasing around it."}
- Repetition: each keyword 1-3 times across the whole resume (skills line + 1-2 bullets). Never stack the same keyword in consecutive bullets.
- Dates: copy every role's dates exactly as given in the master resume."""

    all_targets = list(dict.fromkeys([str(k).strip() for k in (target_keywords or []) if str(k).strip()] + [str(k).strip() for k in missing_keywords if str(k).strip()]))
    base_exp = [e for e in base_resume.get("experience", []) if isinstance(e, dict)]
    import resume_rules as _rr
    roles_block = "\n".join(
        f"  {i + 1}. {e.get('title') or e.get('role') or ''} | {e.get('company', '')} | {e.get('dates') or e.get('date') or ''} | "
        f"{len(e.get('bullets') or [])} master bullets | at most {_rr.role_cap(i, len(e.get('bullets') or []))} bullets"
        for i, e in enumerate(base_exp)
    )
    must_list = [k for k in (must_have if must_have is not None else all_targets)]
    nice_list = [k for k in (nice_to_have or []) if k not in must_list]
    themes_list = list(core_themes or [])

    from system_knowledge import brief as _brief
    system_prompt = _brief("Writer") + f"""
You are the Writer on a resume-tailoring team. You rewrite the candidate's master resume for ONE job so that it (a) passes the employer's ATS keyword screen and (b) reads as a credible, specific, human-written resume to the recruiter who opens it next.

{ats_section}

FIXED FACTS (copy exactly, never change, never add):
- Employers, job titles, employment dates and locations: exactly the roles listed under ROLES below, in the same order. No new employers, no renamed titles.
- Education, degrees, schools, certifications, licences, awards, contact details: unchanged. Never add a certification or degree.
- Total years of experience: as implied by the dates. Never state a larger number.

HOW TO CONVERT (the most important rule):
- This works for ANY profession (engineering, nursing, sales, finance, teaching, operations, design...). Use the vocabulary of the candidate's field and of this job, never another field's.
- You are CONVERTING the candidate's real resume toward this job, not writing a new one. Every bullet you output is a rewrite of a specific master bullet from the SAME role: keep its real work, tools, people served, setting, scale and numbers, and re-angle it toward what this job cares about, in this job's vocabulary.
- Attach a job keyword to real work that role already did, never to a generic new sentence. Examples of the move: an engineer's "built reporting tables for risk analysis" becomes "Modeled risk reporting tables as tested dbt models"; a nurse's "cared for 6 post-op patients per shift" becomes "Managed 6 post-op patients per shift, charting care plans in Epic"; a sales rep's "grew a 40-account territory" becomes "Grew a 40-account territory using Salesforce pipeline reviews".
- Keep every relevant number and specific from the master (team sizes, patients, accounts, revenue, volumes, latencies, budgets, counts). Dropping them is what makes a resume sound generic.
- Write a brand-new bullet only when no master bullet of that role can carry a must-have keyword, and even then build it from that company's real data, users and domain.
- KEEP THE EVIDENCE: a role keeps as many bullets as its master role has (up to its limit in ROLES). Every master bullet's system, data, people served, result and number must still be on the page; combine two master bullets only when they describe the same work. A recruiter decides on this evidence, so losing it to make room for keywords makes the resume weaker, not stronger.
- Domain fit: a tool goes where that company's business would plausibly use it. Do not put ERP, construction, finance or other industry systems at a company whose business is unrelated.
- Seniority fit: senior roles own, design and lead. Never "supported the X team", "participated in", "assisted", "helped".
- Never claim work the master does not show: no mentoring, people leadership, hiring, team management or architecture ownership unless a master bullet says so. Never change the years of experience the master states.
- Never copy the job posting's sentences or phrases (no run of 5+ words from it). Describe the candidate's work in plain words.
- AI tools (Copilot, Claude, ChatGPT): only when the job asks for them, at most one mention in the whole resume, tied to a concrete use and result (e.g. "drafted first-pass reports with ChatGPT and verified every figure"). Never "for <job> tasks".

WHAT YOU WRITE:
1. KEYWORD COVERAGE WITHOUT STUFFING.
   - Every MUST-HAVE keyword appears VERBATIM (the JD's spelling) in at least one experience bullet or the summary, placed into a converted master bullet as described above, matching how the JD context uses it.
   - NICE-TO-HAVE keywords go in Skills only. Put one in a bullet or the summary only when the master resume already shows that tool or something it directly replaces; never claim a nice-to-have tool as work you did otherwise. Tools the hiring company merely uses (named in their intro) are not the candidate's experience.
   - At most {_rr.MAX_NEW_KEYWORDS_PER_BULLET} keywords the master resume does not already show per bullet. Never cram a list of tools into one bullet.
   - JOB PRACTICES (listed in the request) are optional: use the job's term for one only in a bullet whose real work IS that practice, at most one practice per bullet, and never stack practices in the summary. Leaving one out is better than a line that reads as a keyword list ("established CI pipelines, metric governance and clear documentation"). If a role needs more, write one new, specific bullet for them in that role instead of stuffing existing ones.
2. PLACEMENT that survives an interview:
   - Put each keyword in the role where it is most believable for that title, seniority, team and company domain. The most recent role carries most new technology.
   - Respect technology eras: never place a tool in a role that ended before the tool was widely used (e.g. LLMs/GenAI/LangChain/vector databases not before 2022; dbt not before 2018; Kubernetes not before 2016; Snowflake not before 2016; Terraform not before 2016). If no role fits a keyword's era, use the most recent role.
   - Keep every technology used correctly: right vendor (no "AWS BigQuery"), right layer (orchestration vs storage vs compute), right verb (you deploy to Kubernetes, model data in dbt, orchestrate with Airflow).
3. BULLETS:
   - Each role tells ONE coherent story that fits its title and dates: what that team owned and what the candidate delivered. New responsibilities must fit that story.
   - Respect each role's "at most N bullets" limit in ROLES (at most {_rr.MAX_ADDED_BULLETS_PER_ROLE} more than the master; older roles get fewer). When a role is over its limit, drop or shorten the master bullets that matter least for THIS job.
   - Whole resume: at most {_rr.MAX_TOTAL_BULLETS} bullets and about {_rr.MAX_PROSE_WORDS} words of summary + bullets (two pages).
   - Shape: strong past-tense verb + what you built or changed + the tool + the result. Past tense for every bullet, including the current role (one tense across the resume).
   - Length varies on purpose: mix short bullets (10-14 words) with longer ones (20-28 words). Never more than 28 words.
   - Numbers: reuse the master resume's real numbers in the bullets they came from, copied EXACTLY as written (keep ranges like "20-40" and signs like "100,000+"; never round, average or drop them). Do NOT invent metrics (percentages, accuracy rates, counts of pull requests, pipelines or tickets); at most {_rr.MAX_NEW_NUMERIC_CLAIMS} new numbers in the whole resume, and only ones that follow directly from the master. A bullet without a number is better than a made-up one. Never more than one number per bullet.
   - Vary openers: no verb starts more than 2 bullets in the whole resume.
   - Write what the candidate did, never the JD's wording about it: no "such as", "e.g.", "experience with", "familiarity with", "a tool like". Name the exact tool once, as used.
   - Keep the resume tight: add a new bullet only when no existing bullet can carry the keyword naturally.
4. CORE THEMES: the job's main responsibilities are listed under CORE THEMES. Show each one through a converted master bullet of the two most recent roles (or the summary), as something the candidate really did with their own specifics, never by restating the JD.
5. SUMMARY: 2-3 sentences, at most 60 words. Open with the candidate's real most-recent title (or field) and real years of experience, then bridge to "{role}" (pattern: "<real title> with <N> years in <real field>, focused on <what this role needs>: ..."). If the target role is the same as the real title, simply lead with it. Include one concrete fact from the master (domain, scale or a number) and at most 4 must-have keywords woven into a sentence about the work. Never a list of tools. Never treat the hiring company's name or industry words as the candidate's skills. No clichés.
6. SKILLS: a flat list of short items (1-4 words each), no duplicates or synonyms of each other (not both "PostgreSQL" and "Postgres", not both "AWS" and "Amazon Web Services"); use the JD's spelling. Include the must-have and nice-to-have keywords. No sentences.

7. NO PADDING, NO REPETITION, NO DEBRIS:
   - Each job keyword appears in at most {_rr.MAX_KEYWORD_MENTIONS} bullet/summary lines and never twice in one line. Every bullet adds new information; two bullets never tell the same story.
   - Do not reuse the same phrase across bullets.
   - Never describe the candidate as "expert", "extensive experience", "proven track record" or "deep expertise"; show it with a fact. Never claim more years than the dates show.
   - Never write a placeholder ("X%", "[metric]", "N users", "TBD"); a bullet without a number is fine. No markdown, notes or labels like "Keyword:".
   - A role names at most {_rr.NEW_KEYWORDS_PER_ROLE[0]} (most recent), {_rr.NEW_KEYWORDS_PER_ROLE[1]} (second) or {_rr.NEW_KEYWORDS_PER_ROLE[2]} (older roles) tools its master bullets never showed.
   - Skills: the master's skills plus the job's keywords; never other tools the resume does not show.
8. IMPACT, SCALE, HIERARCHY, OWNERSHIP:
   - Show what the work was for or what it changed, using only what the master gives for that role (who used it, what it served, a result it states). Put it where it reads naturally, often as a closing clause (", so partners see only their own members", ", serving search under 200 ms").
   - NEVER invent a gain: "accelerated", "improved", "scaled", "optimized", "reduced", "boosted" only when the master says so for that role. NEVER build bullets on the template "<Result> X by <doing> Y"; a recruiter reads several of those as generated. Vary the structure.
   - Show scale wherever the master gives it: data volume, number of feeds, users, partners, tenants, frequency, SLA.
   - Order each role's bullets strongest first; routine upkeep (on-call, runbooks, monitoring) goes last.
   - Open with what the candidate did themselves (designed, built, owned, led, standardized) where the master shows it; never "helped with", "worked on", "responsible for", "used". Never turn "helped" into "led".
   - At most {_rr.MAX_KEYWORDS_PER_LINE - 1} job keywords in one bullet; write it for a person.

VOICE:
- Plain, specific, engineer-to-engineer. Would a sharp engineer say this out loud in an interview without wincing?
- Never start a bullet with: {cliche_list}.
- Never use: {banned_list}, "responsible for", "successfully", "various", "utilize".

SELF-CHECK BEFORE ANSWERING:
- Every MUST-HAVE keyword appears verbatim in a bullet or the summary (list where in "_keyword_placement").
- Every bullet can be traced to a master bullet of the same role, keeps its real specifics, and copies no phrase from the job posting.
- No bullet swaps the master's real tool for a different one (keep "dbt models in SQL" as dbt and SQL; add a tool beside it, never instead of it).
- No bullet carries more than {_rr.MAX_NEW_KEYWORDS_PER_BULLET} new keywords; no role exceeds its bullet limit.
- Every role from ROLES is present with its exact company, title and dates.
- No bullet over 28 words; no verb opens more than 2 bullets.

ROLES (fixed, in order):
{roles_block}

OUTPUT: one JSON object, nothing else:
{{
  "target_role": "{role}",
  "summary": "2-3 sentences",
  "skills": ["Skill", "..."],
  "experience": [
    {{"title": "exact master title", "company": "exact master company", "dates": "exact master dates", "location": "master location", "bullets": ["...", "..."]}}
  ],
  "projects": [],
  "_keyword_placement": {{"Keyword": "Company it was placed under"}}
}}"""

    user_prompt = f"""TARGET JOB: {role} at {company}

MUST-HAVE KEYWORDS (each verbatim in a bullet or the summary):
{json.dumps(must_list, ensure_ascii=False)}

NICE-TO-HAVE KEYWORDS (Skills only, unless the master already shows them):
{json.dumps(nice_list, ensure_ascii=False)}

TOOLS THE CANDIDATE HAS NOT SHOWN (Skills list ONLY; never in a bullet or the summary, an interviewer would expose it; describe that work with the tools the master really shows):
{json.dumps(list(unshown_tools or []), ensure_ascii=False)}

CORE THEMES (show each in the summary or a recent-role bullet, through work the master really shows):
{json.dumps(themes_list, ensure_ascii=False)}

THEMES THE JOB STRESSES THAT THE MASTER DOES NOT SHOW (do NOT write these in; the candidate has not said they did this work):
{json.dumps(list(unbacked_themes or []), ensure_ascii=False)}

JOB PRACTICES (optional; the job's term only where a real bullet does that work, at most one per bullet, never forced):
{json.dumps(list(show_in_work or []), ensure_ascii=False)}

MUST-HAVE KEYWORDS THE MASTER RESUME DOES NOT SHOW YET (attach each to a converted master bullet in the most believable role; nice-to-have ones stay in Skills):
{json.dumps([k for k in missing_keywords if k in must_list], ensure_ascii=False)}

HARD REQUIREMENTS FROM THE JD:
{json.dumps(research_rubric.get("hard_requirements", []), ensure_ascii=False)}
{context_section}
{custom_section}
{facts_section}
MASTER RESUME:
{json.dumps({k: v for k, v in base_resume.items() if not str(k).startswith('_')}, ensure_ascii=False, separators=(',', ':'))}

{lessons_section}
Write the tailored resume JSON now."""

    from gemini_client import (
        is_key_invalid_error, mark_key_dead, get_active_key,
        extract_retry_delay, get_candidate_models, record_model_failure, record_model_success,
        extract_clean_text
    )

    last_err = None
    keys = get_all_gemini_keys()
    # Ensure at least 3 attempts across candidate models even on single key to ride out 503 spikes
    max_attempts = max(3, len(keys))

    for attempt in range(1, max_attempts + 1):
        models = get_candidate_models()
        for model_name in models:
            for m_retry in range(2):
                try:
                    current_client = get_gemini_client()
                    response = current_client.models.generate_content(
                        model=model_name,
                        contents=[types.Content(role="user", parts=[types.Part(text=system_prompt + "\n\n" + user_prompt)])],
                        config=get_standard_genai_config(model_name=model_name, max_output_tokens=16384, temperature=0.3, is_json=True),
                    )
                    raw_text = extract_clean_text(response)
                    if not raw_text:
                        raise ValueError(f"Model {model_name} returned empty text or only thought tokens")
                    record_model_success(model_name)
                    parsed = json.loads(_clean_json(raw_text))
                    return deterministic_voice_cleanup(parsed)
                except Exception as e:
                    last_err = e
                    err_str = str(e).upper()
                    print(f"[Dani's Engine - Writer] {model_name} (try {m_retry+1}) note: {e}")

                    if is_key_invalid_error(e):
                        mark_key_dead(get_active_key(), reason="API key invalid")
                        if get_all_gemini_keys():
                            rotate_key(reason="Purged invalid key")
                        break

                    record_model_failure(model_name, e)

                    if "503" in err_str or "UNAVAILABLE" in err_str or "HIGH DEMAND" in err_str or "OVERLOADED" in err_str:
                        if m_retry == 0:
                            time.sleep(1.0)
                            continue
                        else:
                            break
                    elif is_quota_error(e):
                        keys = get_all_gemini_keys()
                        if len(keys) > 1:
                            rotate_key(reason=f"Quota exhausted on {model_name}")
                        break
                    else:
                        break

        # If all candidate models on this attempt hit 503/errors, pause with backoff before next attempt
        if attempt < max_attempts:
            keys = get_all_gemini_keys()
            if len(keys) > 1:
                rotate_key(reason=f"Attempt {attempt} models busy — rotating key")
            backoff_delay = min(1.5 * attempt, 4.0)
            print(f"[Dani's Engine - Writer] All candidate models busy on attempt {attempt}. Backing off {backoff_delay:.1f}s...")
            time.sleep(backoff_delay)

    # If Gemini experienced sustained API overload, fall back to the resilient rewriter engine
    # so the user's pipeline NEVER fails with an uncaught exception
    try:
        from rewriter import rewrite_resume
        print(f"[Dani's Engine - Writer] ⚠️ Gemini busy after {max_attempts} attempts. Falling back to resilient rewriter pass: {last_err}")
        fallback_res = rewrite_resume(
            base_resume=base_resume,
            jd_text=research_rubric.get("jd_text", ""),
            missing_keywords=missing_keywords,
            company=company,
            role=role,
            custom_bullets=custom_bullets,
            keyword_contexts=keyword_contexts,
        )
        if fallback_res and isinstance(fallback_res, dict):
            return deterministic_voice_cleanup(fallback_res)
    except Exception as fallback_err:
        print(f"[Dani's Engine - Writer] Fallback rewriter error: {fallback_err}")

    print(f"[Dani's Engine - Writer] ⚠️ Sustained API overload across all keys/models ({last_err}). Falling back to base resume with keyword injection.")
    import copy
    safe_fallback = copy.deepcopy(base_resume)
    safe_fallback.pop("_raw_text", None)
    if missing_keywords:
        existing_skills = list(safe_fallback.get("skills", [])) if isinstance(safe_fallback.get("skills"), list) else []
        existing_lower = {str(s).lower() for s in existing_skills}
        for kw in missing_keywords:
            kw_s = str(kw).strip()
            if kw_s and len(kw_s.split()) <= 3 and kw_s.lower() not in existing_lower:
                existing_skills.append(kw_s)
                existing_lower.add(kw_s.lower())
        safe_fallback["skills"] = existing_skills
    return deterministic_voice_cleanup(safe_fallback)


def reduce_keyword_density_to_ceiling(
    resume_dict: dict,
    ats_profile: Any = None,
    jd_keywords: Optional[list[str]] = None,
) -> dict:
    """
    Deterministically revises down over-stuffed keywords so density complies with
    ats_profile.keyword_density_ceiling (§4.4, §4.5 & Acceptance Criteria #5).
    Replaces redundant repetitions with natural phrasing/pronouns without losing truth.
    """
    from platform_rules import get_profile, get_safe_mode_profile
    profile = ats_profile if ats_profile is not None else get_safe_mode_profile()
    if isinstance(profile, str):
        profile = get_profile(profile)

    ceiling = getattr(profile, "keyword_density_ceiling", 0.015)
    if not jd_keywords:
        return resume_dict

    try:
        cleaned = json.loads(json.dumps(resume_dict))
    except Exception:
        cleaned = dict(resume_dict)

    # Extract all prose text to count total words exactly as audit_ats_compliance does
    full_text_parts = []
    if cleaned.get("summary"):
        full_text_parts.append(str(cleaned["summary"]))
    for sk in cleaned.get("skills", []):
        full_text_parts.append(str(sk))
    for exp in cleaned.get("experience", []):
        if exp.get("title"):
            full_text_parts.append(str(exp["title"]))
        if exp.get("company"):
            full_text_parts.append(str(exp["company"]))
        for b in exp.get("bullets", []):
            full_text_parts.append(str(b))
    for pr in cleaned.get("projects", []):
        if isinstance(pr, dict):
            full_text_parts.append(str(pr.get("name", "")))
            for b in pr.get("bullets", []):
                full_text_parts.append(str(b))
        elif isinstance(pr, str):
            full_text_parts.append(pr)

    combined_text = " ".join(full_text_parts)
    words = [w.lower() for w in re.findall(r'[a-zA-Z0-9_\-\+\#\.]+', combined_text)]
    total_words = max(1, len(words))

    # For each keyword, calculate allowable occurrences
    for kw in jd_keywords:
        if not kw or len(kw.strip()) < 2:
            continue
        kw_clean = kw.strip()
        pattern = re.compile(r'\b' + re.escape(kw_clean) + r'\b', re.IGNORECASE)
        matches = len(pattern.findall(combined_text))

        # Target occurrences: strictly below or equal to platform density ceiling
        max_allowed = max(1, int(total_words * ceiling))
        while max_allowed > 1 and (max_allowed / total_words > ceiling):
            max_allowed -= 1

        if matches > max_allowed:
            surplus = matches - max_allowed
            replaced = 0
            for exp in reversed(cleaned.get("experience", [])):
                new_bullets = []
                for b in exp.get("bullets", []):
                    b_str = str(b)
                    while surplus > replaced and pattern.search(b_str):
                        b_str = pattern.sub("the technology", b_str, count=1)
                        replaced += 1
                    new_bullets.append(b_str)
                exp["bullets"] = new_bullets
                if replaced >= surplus:
                    break

    return cleaned


def run_editor_phase(
    draft_resume: dict,
    audit_findings: list[str],
    client: genai.Client,
    ats_profile: Any = None,
    jd_keywords: Optional[list[str]] = None,
    extra_findings: Optional[list[str]] = None,
    base_resume: Optional[dict] = None,
) -> dict[str, Any]:
    """
    Role 4: Editor.
    Fixes audit findings. Applies deterministic voice and ATS keyword density cleanup (0 API calls).
    Only calls LLM if unresolvable findings remain. extra_findings are issues the
    voice/ATS audits do not detect themselves (e.g. a tool placed before its era).
    """
    cleaned_draft = deterministic_voice_cleanup(draft_resume)

    re_audit = audit_resume_dict(cleaned_draft)
    from human_voice_audit import audit_ats_compliance
    re_ats = audit_ats_compliance(cleaned_draft, ats_profile=ats_profile, jd_keywords=jd_keywords)

    if not extra_findings and (re_audit.get("passed") or not re_audit.get("findings")) and (re_ats.get("passed") or not re_ats.get("findings")):
        print(f"[Dani's Engine - Editor] Deterministic regex & density cleanup resolved all audit findings! (0 API calls burned)")
        return cleaned_draft

    combined_to_fix = list(re_audit.get("findings", []))
    for f in list(re_ats.get("findings", [])) + list(extra_findings or []):
        if f not in combined_to_fix:
            combined_to_fix.append(f)

    from system_knowledge import brief as _brief
    system_prompt = _brief("Editor") + """
You are the Editor in Dani's Multi-Agent Resume Team.
The Auditor has flagged specific human-voice, AI-tell, or ATS keyword density findings in the draft resume.
Your task is to fix ONLY the flagged lines while preserving all facts, numbers, tools, and experiences.
Every technology keyword in a line you edit must still appear, spelled exactly the same, after your edit: ATS matching depends on it.
Never change a company, title, date or location. Keep every role and at least as many bullets per role.

Replace any cliché opener with a plain strong action verb (Built, Designed, Cut, Led, Shipped, Automated, Improved).
Replace any banned AI words with plain equivalents.
Shorten overlong sentences to under 24 words.
If a bullet crams too many new keywords, keep at most 2 in it and move the rest into another bullet of the same role (or drop nice-to-have ones; they stay in Skills).
If core themes are missing, rewrite the summary or a recent-role bullet to show them as something the candidate did.
If there are too many new numbers, remove the least believable ones; never more than one number per bullet.
If the summary does not name the target role, rewrite it to bridge the candidate's background to that role.
The summary always opens with the candidate's REAL most recent title and years; never call the candidate by a title they have not held, never repeat the role name twice, and never pair a tool with a wrong verb (no "writes GitHub code").
If keyword density ceiling was exceeded, replace redundant repetitions with pronouns or synonyms so total occurrences decrease.
If a bullet "keeps nothing of your real work", rebuild it from the most related bullet of the SAME role in the MASTER RESUME below: keep the master's system, data, domain and numbers, and keep the job keyword it carried.
If real master numbers were dropped, put them back into the matching bullets of that role.
If a rewrite "swapped your real" tool for another, restore the master's tool in that bullet; a new tool may sit beside it only if it truly fits that work.
If a line repeats the job posting word for word, rewrite it as what the candidate did, in plain words.
If a bullet is vague ("supported", "participated in", "systems like X", AI tools "for tasks"), rewrite it as a specific thing the candidate built or owned, or fold its keyword into another bullet of that role.
If a line has an unfinished placeholder ("X%", "[metric]", "N users", "TBD"), leftover instructions, a trailing fragment or doubled words, rewrite it as a complete sentence. Never fill a placeholder with a made-up number: use a real number from that role in the MASTER RESUME, or drop the number.
If a keyword is repeated in too many lines, keep it only in the lines where it did the most, and rewrite the others to say what that work actually did.
If a phrase is reused across lines, or two bullets say nearly the same thing, give each bullet its own distinct work from the MASTER RESUME, or merge the two into one.
If a line uses inflated wording ("expert in", "extensive experience", "proven track record") or claims more years than the dates show, replace it with the concrete fact behind it.
If a line "claims" a tool your master resume does not show, take that tool out of the line and describe the same work with the tools the MASTER RESUME shows for that role (the tool stays in Skills).
If a role names too many tools its master never showed, keep the ones the job needs most there and take the others out of that role's bullets (they stay in Skills).

Return the fully corrected resume as valid JSON."""

    master_block = ""
    if base_resume:
        master_roles = [{"company": e.get("company"), "bullets": e.get("bullets")}
                        for e in (base_resume.get("experience") or []) if isinstance(e, dict)]
        master_block = ("\nMASTER RESUME (the candidate's real work; source material for grounding fixes):\n"
                        + json.dumps({"experience": master_roles}, ensure_ascii=False, separators=(',', ':')) + "\n")

    user_prompt = f"""AUDITOR FINDINGS TO FIX:
{json.dumps(combined_to_fix or audit_findings, indent=2)}

DRAFT RESUME TO EDIT:
{json.dumps(cleaned_draft, ensure_ascii=False, separators=(',', ':'))}
{master_block}
Return the corrected JSON now."""

    from gemini_client import get_candidate_models, record_model_failure, record_model_success, extract_clean_text
    models = get_candidate_models()
    for model_name in models:
        for m_retry in range(2):
            try:
                current_client = get_gemini_client()
                response = current_client.models.generate_content(
                    model=model_name,
                    contents=[types.Content(role="user", parts=[types.Part(text=system_prompt + "\n\n" + user_prompt)])],
                    config=get_standard_genai_config(model_name=model_name, max_output_tokens=8192, temperature=0.2, is_json=True),
                )
                raw_text = extract_clean_text(response)
                if not raw_text:
                    continue
                record_model_success(model_name)
                return json.loads(_clean_json(raw_text))
            except Exception as e:
                record_model_failure(model_name, e)
                err_str = str(e).upper()
                print(f"[Dani's Engine - Editor] {model_name} (try {m_retry+1}) note: {e}")
                if "503" in err_str or "UNAVAILABLE" in err_str or "HIGH DEMAND" in err_str or "OVERLOADED" in err_str or "504" in err_str or "DEADLINE" in err_str:
                    if m_retry == 0:
                        time.sleep(0.8)
                        continue
                    else:
                        keys = get_all_gemini_keys()
                        if len(keys) > 1:
                            rotate_key(reason=f"Editor 503/504 Failover ({model_name})")
                        break
                elif is_quota_error(e):
                    keys = get_all_gemini_keys()
                    if len(keys) > 1:
                        rotate_key(reason=f"Editor Failover ({model_name})")
                    break
                else:
                    break

    return cleaned_draft


def _call_json_llm(prompt: str, temperature: float = 0.3, max_tokens: int = 16384, label: str = "LLM") -> Optional[Any]:
    """One JSON-mode Gemini call across the model cascade and key pool; None on failure."""
    from gemini_client import get_candidate_models, record_model_failure, record_model_success, extract_clean_text
    for attempt in range(2):
        for model_name in get_candidate_models():
            try:
                client = get_gemini_client()
                response = client.models.generate_content(
                    model=model_name,
                    contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
                    config=get_standard_genai_config(model_name=model_name, max_output_tokens=max_tokens,
                                                     temperature=temperature, is_json=True),
                )
                raw = extract_clean_text(response)
                if not raw:
                    continue
                record_model_success(model_name)
                return json.loads(_clean_json(raw))
            except Exception as e:
                record_model_failure(model_name, e)
                print(f"[Dani's Engine - {label}] {model_name} note: {str(e)[:160]}")
                if is_quota_error(e) and len(get_all_gemini_keys()) > 1:
                    rotate_key(reason=f"{label} quota")
        time.sleep(1.5)
    return None


def run_keyword_weave_phase(
    draft: dict,
    absent_keywords: list[str],
    keyword_contexts: Optional[dict[str, str]] = None,
    role: str = "",
    company: str = "",
) -> dict:
    """Targeted pass for keywords that are still not in any bullet: rewrite or add
    bullets so each appears verbatim, leaving everything else untouched."""
    experience = [e for e in (draft.get("experience") or []) if isinstance(e, dict)]
    if not absent_keywords or not experience:
        return draft
    ctx_lines = "\n".join(
        f'- "{k}": {(keyword_contexts or {}).get(k, "").strip() or "(no JD sentence found)"}' for k in absent_keywords
    )
    from system_knowledge import brief as _brief
    prompt = _brief("Keyword Weave step") + f"""
You are editing the EXPERIENCE section of a resume tailored for "{role}" at {company}.

These keywords are not yet in any bullet. Each must appear VERBATIM (exact spelling below) in at least one bullet:
{ctx_lines}

Rules:
- For each keyword, rewrite the single most related existing bullet to include it, keeping that bullet's real system, data, domain and numbers. Add ONE new bullet only if no bullet can carry it, built from that company's real data and domain. Never put more than 2 of these keywords in one bullet.
- The tool must fit the company's business and the role's seniority. No "supported", "assisted", "participated in", no "systems like X".
- Do not copy phrases from the job posting; describe the candidate's work.
- Do not add a bullet to a role that already has 7 or more bullets; rewrite one of its weakest bullets instead.
- Place each tool only in a role whose dates fit the era the tool was in common use; otherwise use the most recent role.
- Use each technology correctly for how the JD context above uses it. Strong past-tense verb first, 10-28 words. Keep the bullet's real numbers; never add a new number and never write a placeholder ("X%", "[metric]", "N users").
- Do not add a keyword to a bullet if it already appears in 3 or more bullets, and never end a bullet with a tacked-on "using X" tool list.
- Describe what was done, not the JD's wording: never "such as", "e.g.", "experience with", "a tool like".
- Do NOT change any company, title, dates or location. Do NOT remove or reword bullets you are not using for a keyword.
- Return ONLY the JSON array of roles in the same order and shape as given.

EXPERIENCE (JSON):
{json.dumps(experience, ensure_ascii=False, separators=(',', ':'))}"""
    result = _call_json_llm(prompt, temperature=0.25, label="Weave")
    if isinstance(result, dict):
        result = result.get("experience")
    if not isinstance(result, list) or len(result) != len(experience):
        return draft
    new_exp = []
    for orig, upd in zip(experience, result):
        if not isinstance(upd, dict) or not isinstance(upd.get("bullets"), list):
            new_exp.append(orig)
            continue
        merged = dict(orig)
        bullets = [str(b).strip() for b in upd["bullets"] if str(b).strip()]
        # Never let the weave shrink a role below its previous bullet count.
        merged["bullets"] = bullets if len(bullets) >= len(orig.get("bullets") or []) else orig.get("bullets", [])
        new_exp.append(merged)
    out = dict(draft)
    out["experience"] = new_exp
    return out


def run_unstuff_phase(resume: dict, base_resume: dict, keywords: list[str], must_have: list[str], role: str = "",
                      core_themes: Optional[list[str]] = None) -> tuple[dict, int]:
    """Fix keyword stuffing by REDISTRIBUTING keywords across each role's existing
    bullets (not by adding bullets, which would push a role over its limit and
    force trimming). Also rewrites a summary that lists too many tools.

    The rewrite is accepted only if deterministic checks pass: fewer stuffed
    bullets, every must-have keyword still in prose, no role over its bullet
    limit, no fewer bullets with numbers, no core theme lost, and companies,
    titles and dates unchanged. Returns (resume, items_fixed)."""
    import resume_rules as rr
    from ats_scoring import keyword_present, resume_prose_text
    out = json.loads(json.dumps(resume))
    roles = [e for e in (out.get("experience") or []) if isinstance(e, dict)]
    base_roles = [e for e in (base_resume.get("experience") or []) if isinstance(e, dict)]
    before_stuffed = rr.stuffed_bullets(base_resume, out, keywords)
    summary_hits = [k for k in keywords if keyword_present(k, str(out.get("summary") or ""))]
    fix_summary = len(summary_hits) > rr.MAX_SUMMARY_KEYWORDS
    if not before_stuffed and not fix_summary:
        return out, 0

    caps = [rr.role_cap(i, len((base_roles[i].get("bullets") or [])) if i < len(base_roles) else len(e.get("bullets") or []))
            for i, e in enumerate(roles)]
    from ats_scoring import resume_json_text
    master_text = resume_json_text(base_resume or {})
    new_kws = [k for k in keywords if not keyword_present(k, master_text, allow_aliases=True)]
    exp_view = [{"title": e.get("title", ""), "company": e.get("company", ""), "dates": e.get("dates", ""),
                 "max_bullets": caps[i], "bullets": e.get("bullets") or []} for i, e in enumerate(roles)]
    from system_knowledge import brief as _brief
    prompt = _brief("Rebalance step") + f"""
You are fixing keyword stuffing in a resume tailored for "{role}".
Some bullets cram several tools into one sentence. Rewrite the EXPERIENCE so that:
- No bullet contains more than {rr.MAX_NEW_KEYWORDS_PER_BULLET} of these NEW KEYWORDS: {json.dumps(new_kws, ensure_ascii=False)}
- Spread them by rewriting OTHER existing bullets of the same role to carry one or two each (keep each bullet's real work, numbers and meaning). A keyword may move to another role only if that role's dates fit when the tool was in common use.
- Keep each role's number of bullets the same, never above its max_bullets.
- Every one of these MUST-HAVE keywords stays in some bullet, spelled exactly: {json.dumps(must_have, ensure_ascii=False)}
- Keep every number that is already in a bullet.
- Keep showing these core responsibilities of the job in the two most recent roles (they are checked): {json.dumps(list(core_themes or []), ensure_ascii=False)}
- Bullets: strong verb first, 10-26 words, specific work, no lists of tools, no "such as".
- Never change title, company or dates.
{"Also rewrite the SUMMARY as 2-3 sentences (max 60 words) that bridges the candidate's background to the role and names at most " + str(rr.MAX_SUMMARY_KEYWORDS) + " tools; never a list of tools." if fix_summary else ""}

EXPERIENCE:
{json.dumps(exp_view, ensure_ascii=False, indent=1)}
{"CURRENT SUMMARY: " + json.dumps(out.get("summary") or "", ensure_ascii=False) if fix_summary else ""}

Return ONLY JSON: {{"experience": [{{"title": "...", "company": "...", "dates": "...", "bullets": ["..."]}}]{', "summary": "..."' if fix_summary else ""}}}"""
    def numeric_bullets(r):
        return sum(1 for e in (r.get("experience") or []) if isinstance(e, dict)
                   for b in (e.get("bullets") or []) if rr._numbers_in(str(b)))

    feedback = ""
    for attempt in range(2):
        result = _call_json_llm(prompt + feedback, temperature=0.2, max_tokens=8192, label="Rebalance")
        if not isinstance(result, dict):
            return out, 0
        candidate, checks, fixed_summary = _apply_rebalance(out, result, caps, roles, keywords, must_have,
                                                            base_resume, before_stuffed, fix_summary, core_themes, numeric_bullets)
        if all(checks.values()):
            return candidate, (len(before_stuffed) - len(rr.stuffed_bullets(base_resume, candidate, keywords))) + int(fixed_summary)
        failed = [k for k, v in checks.items() if not v]
        print(f"[Dani's Engine - Rebalance] attempt {attempt + 1} rejected: {failed}")
        feedback = ("\n\nYOUR PREVIOUS ANSWER FAILED THESE CHECKS: " + ", ".join(failed)
                    + ". Fix them: keep every number, keep the core responsibilities listed above visible, "
                    "keep every must-have keyword, and keep each role within max_bullets.")
    return out, 0


def _apply_rebalance(out, result, caps, roles, keywords, must_have, base_resume, before_stuffed, fix_summary, core_themes, numeric_bullets):
    import resume_rules as rr
    from ats_scoring import keyword_present, resume_prose_text
    candidate = json.loads(json.dumps(out))
    cand_roles = [e for e in (candidate.get("experience") or []) if isinstance(e, dict)]
    new_roles = [e for e in (result.get("experience") or []) if isinstance(e, dict)]
    if len(new_roles) == len(cand_roles):
        for i, (cur, upd) in enumerate(zip(cand_roles, new_roles)):
            bl = [str(b).strip() for b in (upd.get("bullets") or []) if str(b).strip()]
            if bl and len(bl) <= max(caps[i], len(cur.get("bullets") or [])):
                cur["bullets"] = bl  # facts (title/company/dates) stay from `cur`
    fixed_summary = False
    if fix_summary and isinstance(result.get("summary"), str) and result["summary"].strip():
        ns = result["summary"].strip()
        if len([k for k in keywords if keyword_present(k, ns)]) <= rr.MAX_SUMMARY_KEYWORDS and len(ns.split()) <= 70:
            candidate["summary"] = ns
            fixed_summary = True
    candidate = deterministic_voice_cleanup(candidate)
    prose_after = resume_prose_text(candidate)
    themes = list(core_themes or [])
    checks = {
        "less stuffing": len(rr.stuffed_bullets(base_resume, candidate, keywords)) < len(before_stuffed) or (fixed_summary and not before_stuffed),
        "must-have kept": all(keyword_present(k, prose_after) for k in must_have if keyword_present(k, resume_prose_text(out))),
        "within limits": all(len(e.get("bullets") or []) <= max(caps[i], len(roles[i].get("bullets") or []))
                             for i, e in enumerate(cand_roles)),
        "numbers kept": numeric_bullets(candidate) >= numeric_bullets(out),
        "themes kept": len(rr.missing_themes(candidate, themes)) <= len(rr.missing_themes(out, themes)),
    }
    return candidate, checks, fixed_summary


def _keywords_absent_from_prose(resume: dict, keywords: list[str]) -> list[str]:
    from ats_scoring import keyword_present, resume_prose_text
    prose = resume_prose_text(resume)
    return [k for k in keywords if not keyword_present(k, prose)]


def execute_danis_engine_pipeline(
    base_resume: dict,
    jd_text: str,
    missing_keywords: list[str],
    company: str,
    role: str,
    custom_bullets: str = "",
    log_callback: Optional[Callable[[int, str, str, Optional[dict], str], None]] = None,
    keyword_contexts: Optional[dict[str, str]] = None,
    ats_profile: Any = None,
    target_keywords: Optional[list[str]] = None,
    lessons: str = "",
    remembered_facts: str = "",
    confirmed_results: Optional[list[dict]] = None,
    recurring_mistakes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Main Orchestrator for Dani's Multi-Agent Engine.
    Executes:
    1. Researcher (JD Rubric & 3-Tier Keyword Matrix Extraction)
    2. Writer (Rules 0-16 Grounded Drafting with JD Domain Context & ATS Profile Constraints)
    3. Auditor (Human Voice & 4-Gate ATS Compliance Verification)
    4. Editor (Targeted Fixes if Voice or ATS Audit flags issues)
    5. Post-Processing & Multi-Role Guarantee
    """
    from platform_rules import get_profile, get_safe_mode_profile
    from human_voice_audit import audit_resume_dict, audit_ats_compliance

    profile = ats_profile if ats_profile is not None else get_safe_mode_profile()
    if isinstance(profile, str):
        profile = get_profile(profile)

    def log(step: int, title: str, desc: str, data: dict = None, status: str = "working"):
        if log_callback:
            log_callback(step, title, desc, data, status)
        print(f"[Dani's Engine] [{status.upper()}] Step {step}: {title} — {desc}")

    client = get_gemini_client()
    # What the candidate has confirmed (this run's experience notes plus facts they
    # told HollaBuddy before) counts as evidence in every check below.
    confirmed = "\n".join(t.strip() for t in (custom_bullets, remembered_facts) if t and t.strip())
    all_targets = list(dict.fromkeys(
        [str(k).strip() for k in (target_keywords or []) if str(k).strip()]
        + [str(k).strip() for k in (missing_keywords or []) if str(k).strip()]
    ))
    # Must-have keywords go in bullets; nice-to-have ones may sit in Skills only.
    # The report uses the same split, so "covered" means the same thing everywhere.
    import resume_rules as rr
    from ats_scoring import resume_json_text as _rjt
    tiers = rr.split_keyword_tiers(all_targets, jd_text, master_text=_rjt(base_resume or {}),
                                   confirmed_text=confirmed)
    must_have, nice_to_have = tiers["must_have"], tiers["nice_to_have"]
    unconfirmed_tools = tiers["unconfirmed_tools"]
    skills_only = tiers["skills_only"]
    unheld_credentials = tiers["unheld_credentials"]
    if unconfirmed_tools or unheld_credentials:
        log(4, "Honest Claims",
            (f"Tools your master resume does not show go in Skills only, never in your experience: {', '.join(unconfirmed_tools)}. "
             if unconfirmed_tools else "")
            + (f"Credentials you do not list are not added: {', '.join(unheld_credentials)}." if unheld_credentials else ""),
            data={"unconfirmed_tools": unconfirmed_tools, "skills_only": skills_only,
                  "unheld_credentials": unheld_credentials}, status="success")
    core_themes = rr.extract_core_themes(jd_text, company=company)
    # Only themes the candidate's history supports are written in; the rest (e.g.
    # mentoring for someone who never mentored) would be invented, so they are asked.
    unbacked_themes = rr.unsupported_themes(base_resume, core_themes, confirmed)
    core_themes = [t for t in core_themes if t not in unbacked_themes]
    show_in_work = tiers.get("show_in_work") or []
    if unbacked_themes or show_in_work:
        log(4, "Honest Claims",
            (f"The job stresses {', '.join(unbacked_themes)}; your master resume does not show it, so it is not "
             f"written in (tell HollaBuddy if you have done it). " if unbacked_themes else "")
            + (f"Job practices used only where your real work does them, never forced: {', '.join(show_in_work)}."
               if show_in_work else ""),
            data={"unbacked_themes": unbacked_themes, "show_in_work": show_in_work}, status="success")
    log(4, "Keyword Tiers",
        f"{len(must_have)} must-have keyword(s) for bullets, {len(nice_to_have)} nice-to-have for Skills"
        + (f" ({', '.join(nice_to_have)})" if nice_to_have else "")
        + (f"; core themes: {', '.join(core_themes)}" if core_themes else ""),
        data={"must_have": must_have, "nice_to_have": nice_to_have, "core_themes": core_themes}, status="success")

    # Step 1: Researcher Phase (Deterministic & local - preserves 100% quota for Writer)
    log(4, "Dani's Researcher", f"Extracting 3-tier keyword matrix for {role} at {company}...", status="working")
    research_rubric = run_researcher_phase(
        jd_text, company, role, client,
        missing_keywords=missing_keywords, keyword_contexts=keyword_contexts
    )
    log(4, "Dani's Researcher", f"Extracted {len(research_rubric.get('hard_requirements', []))} hard requirements & {len(research_rubric.get('canonical_title_variants', []))} canonical title variants.", status="success")

    # Step 2: Writer Phase (Rules 0-16 + ATS Constraints)
    # Plan-then-write (bullet_plan): code keeps every master bullet and decides
    # where each keyword goes; the model only rewrites one bullet at a time to
    # that plan. The single-prompt writer below is the fallback.
    draft = None
    import bullet_plan
    if bullet_plan.enabled():
        log(4, "Planned Writer", "Planning each bullet from your master resume and where each job keyword honestly fits...",
            status="working")
        try:
            draft = bullet_plan.write(
                base_resume, role=role, company=company, must_have=must_have, nice_to_have=nice_to_have,
                practices=show_in_work, unshown=unconfirmed_tools, contexts=keyword_contexts or {},
                confirmed_text=confirmed, facts=remembered_facts, lessons=lessons, notes=custom_bullets,
                results=confirmed_results, strict=recurring_mistakes,
                log=lambda m: log(4, "Planned Writer", m, status="working"))
        except Exception as e:
            print(f"[Dani's Engine] Planned writer error: {e}")
            draft = None
        if draft:
            stats = draft.pop("_plan", {})
            draft = deterministic_voice_cleanup(draft)
            log(4, "Planned Writer", "Draft written bullet by bullet from your own work.", data={"plan": stats},
                status="success")
        else:
            log(4, "Planned Writer", "The planner's model was unavailable; using the single-pass writer.", status="warning")
    planned = draft is not None
    if not planned:
        log(4, "Dani's Writer", f"Drafting resume tailored for {profile.display_name} (Cap: {profile.keyword_density_ceiling*100:.1f}%, Dates: {profile.date_format})...", status="working")
    draft = draft or run_writer_phase(
        base_resume=base_resume,
        research_rubric=research_rubric,
        missing_keywords=missing_keywords,
        company=company,
        role=role,
        custom_bullets=custom_bullets,
        client=client,
        keyword_contexts=keyword_contexts,
        ats_profile=profile,
        target_keywords=all_targets,
        must_have=must_have,
        nice_to_have=nice_to_have,
        core_themes=core_themes,
        unshown_tools=unconfirmed_tools,
        show_in_work=show_in_work,
        unbacked_themes=unbacked_themes,
        lessons=lessons,
        remembered_facts=remembered_facts,
    )
    if not planned:
        log(4, "Dani's Writer", f"Draft created with strict human-voice protocols & {profile.display_name} phrasing rules.", status="success")

    # Step 2.5: Cover Letter Generation (§4.4 & Acceptance Criteria #3)
    # If target ATS actively scores cover letters (e.g. Greenhouse, Taleo), generate one before Auditor runs
    cover_letter_text = draft.get("_cover_letter", "")
    if getattr(profile, "cover_letter_scored", False) and not cover_letter_text:
        try:
            from cover_letter_generator import generate_cover_letter
            log(4, "Dani's Writer", f"Generating mandatory cover letter ({profile.display_name} actively scores cover letters)...", status="working")
            cl_dict = generate_cover_letter(
                base_resume=base_resume,
                company=company,
                role=role,
                missing_keywords=missing_keywords,
                ats_profile=profile,
            )
            cover_letter_text = cl_dict.get("text", "")
            draft["_cover_letter"] = cover_letter_text
            log(4, "Dani's Writer", f"Generated cover letter tailored for {profile.display_name} scoring.", status="success")
        except Exception as cl_err:
            print(f"[Dani's Engine] Cover letter auto-generation note: {cl_err}")

    # Step 3: Auditor Phase (Human Voice + 4-Gate ATS Compliance)
    log(5, "Dani's Auditor", f"Running Human Voice & {profile.display_name} 4-Gate ATS Compliance Audit...", status="working")
    audit_report = audit_resume_dict(draft)
    ats_report = audit_ats_compliance(draft, ats_profile=profile, jd_keywords=missing_keywords, jd_title=role)

    all_passed = audit_report["passed"] and ats_report["passed"]
    combined_findings = list(audit_report.get("findings", []))
    for f in ats_report.get("findings", []):
        if f not in combined_findings:
            combined_findings.append(f)

    log(5, "Dani's Auditor",
        f"Voice Score: {audit_report['score']}% (CV: {audit_report['burstiness_cv']}) | ATS ({profile.display_name}) Score: {ats_report['score']}%",
        data={"voice_audit": audit_report, "ats_audit": ats_report},
        status="success" if all_passed else "warning")

    # Step 4: Editor Phase (if findings exist). Not after the planned writer: the
    # Editor rewrites the whole resume in one pass and undid the planner's checked
    # bullets (dropped real tools, moved keywords). What the audit found there is
    # left to the Final Quality Gate, whose edits are kept only if they improve.
    if planned and not all_passed and combined_findings:
        log(5, "Dani's Editor", f"Skipped: every bullet was already checked against your own work; the quality gate "
            f"handles the {len(combined_findings)} style note(s).", status="success")
    elif not all_passed and combined_findings:
        log(5, "Dani's Editor", f"Correcting {len(combined_findings)} auditor findings...", status="working")
        draft = run_editor_phase(draft, combined_findings, client, ats_profile=profile, jd_keywords=missing_keywords)
        re_audit = audit_resume_dict(draft)
        re_ats_audit = audit_ats_compliance(draft, ats_profile=profile, jd_keywords=missing_keywords, jd_title=role)
        ats_report = re_ats_audit
        log(5, "Dani's Editor", f"Corrected draft re-audited. Voice: {re_audit['score']}%, ATS: {re_ats_audit['score']}%", data={"voice_audit": re_audit, "ats_audit": re_ats_audit}, status="success")

    # Step 4.5: Keyword coverage loop: every MUST-HAVE keyword must sit in a bullet
    # or the summary (nice-to-have ones may stay in Skills). Up to 2 weave passes.
    absent = _keywords_absent_from_prose(draft, must_have)
    for weave_round in range(2):
        if not absent:
            break
        log(5, "Keyword Coverage", f"{len(absent)} keyword(s) not yet in any bullet: {', '.join(absent[:12])}. Weaving pass {weave_round + 1}...", status="working")
        woven = run_keyword_weave_phase(draft, absent, keyword_contexts=keyword_contexts, role=role, company=company)
        woven = _keep_real_evidence(draft, deterministic_voice_cleanup(woven), base_resume, confirmed)
        still = _keywords_absent_from_prose(woven, must_have)
        if len(still) < len(absent):
            draft, absent = woven, still
        else:
            break
    if must_have:
        log(5, "Keyword Coverage",
            f"{len(must_have) - len(absent)}/{len(must_have)} must-have keywords placed in bullets/summary"
            + (f"; {len(absent)} only in Skills: {', '.join(absent)}" if absent else ""),
            data={"in_prose": [k for k in must_have if k not in absent], "skills_only": absent},
            status="success" if not absent else "warning")

    # Step 5: Post-Processing & Multi-Role Guarantee
    merged = dict(base_resume)
    merged.update(draft)
    for k in ("education", "certifications", "contact", "name", "projects"):
        if k in base_resume and (k not in merged or not merged[k]):
            merged[k] = base_resume[k]

    # Guarantee strict canonical company mapping from base_resume (prevent hallucinated companies like Apex Systems)
    base_exp = base_resume.get("experience", [])
    raw_rewritten_exp = merged.get("experience", [])
    final_exp = []

    canonical_companies = [e.get("company", "").strip() for e in base_exp if isinstance(e, dict)]
    canonical_lower = [c.lower() for c in canonical_companies]

    # Map rewritten experiences to canonical base experiences
    for idx, orig_e in enumerate(base_exp):
        orig_comp = orig_e.get("company", "").strip()
        orig_comp_lower = orig_comp.lower()

        # Find matching rewritten entry
        matched_rewrite = None
        for rew in raw_rewritten_exp:
            if not isinstance(rew, dict):
                continue
            rew_comp = rew.get("company", "").strip().lower()
            if rew_comp and orig_comp_lower and (rew_comp == orig_comp_lower or orig_comp_lower in rew_comp or rew_comp in orig_comp_lower):
                matched_rewrite = rew
                break

        if matched_rewrite:
            # Use rewritten entry but FORCE canonical company, title, dates from base_resume
            entry = dict(matched_rewrite)
            entry["company"] = orig_e.get("company") or entry.get("company")
            entry_title = orig_e.get("title") or orig_e.get("role") or entry.get("title") or entry.get("role") or "Data Engineer"
            entry["title"] = entry_title
            entry["role"] = entry_title
            entry["dates"] = orig_e.get("dates") or orig_e.get("date") or entry.get("dates") or ""
            entry["location"] = orig_e.get("location") or entry.get("location") or ""
            final_exp.append(entry)
        else:
            # If LLM omitted or renamed, check if LLM produced an entry at the same index
            if idx < len(raw_rewritten_exp) and isinstance(raw_rewritten_exp[idx], dict):
                entry = dict(raw_rewritten_exp[idx])
                entry["company"] = orig_e.get("company") or entry.get("company")
                entry_title = orig_e.get("title") or orig_e.get("role") or entry.get("title") or entry.get("role") or "Data Engineer"
                entry["title"] = entry_title
                entry["role"] = entry_title
                entry["dates"] = orig_e.get("dates") or orig_e.get("date") or entry.get("dates") or ""
                entry["location"] = orig_e.get("location") or entry.get("location") or ""
                final_exp.append(entry)
            else:
                entry = dict(orig_e)
                entry_title = orig_e.get("title") or orig_e.get("role") or "Data Engineer"
                entry["title"] = entry_title
                entry["role"] = entry_title
                final_exp.append(entry)

    # Bullet sanitization across all experiences (purge 2-word lead-in fragments, ensure complete sentences)
    for exp_entry in final_exp:
        raw_bullets = exp_entry.get("bullets", [])
        clean_bullets = []
        for b in raw_bullets:
            if not b or not isinstance(b, str):
                continue
            b_clean = b.strip()
            # Strip leading bullet glyphs or numbering
            b_clean = re.sub(r'^[•·▪▸►\*\-]\s*', '', b_clean)
            b_clean = re.sub(r'^\d+[\.\)]\s*', '', b_clean).strip()

            # Filter out short fragments (< 25 chars or < 4 words, e.g. "Streamed data.", "Core duties:")
            if len(b_clean) < 25 or len(b_clean.split()) < 4:
                continue

            # Capitalize first character
            if b_clean and b_clean[0].islower():
                b_clean = b_clean[0].upper() + b_clean[1:]

            # Ensure it ends with a period
            if b_clean and not b_clean.endswith(('.', '!', '?')):
                b_clean += '.'

            # Check for substring duplicates within the same role
            is_fragment = False
            for existing in clean_bullets:
                if b_clean.lower() in existing.lower() or existing.lower() in b_clean.lower():
                    if len(existing) >= len(b_clean):
                        is_fragment = True
                        break
            if not is_fragment and b_clean not in clean_bullets:
                clean_bullets.append(b_clean)

        # If all bullets were somehow dropped, fall back to base bullets
        if not clean_bullets and exp_entry.get("company"):
            for orig in base_exp:
                if orig.get("company") == exp_entry.get("company"):
                    clean_bullets = orig.get("bullets", [])
                    break
        exp_entry["bullets"] = clean_bullets

    merged["experience"] = final_exp

    # ── MASTER SKILLS ZERO-LOSS GUARANTEE ──
    # Always retain 100% of the candidate's master resume skills verbatim
    base_skills = [str(s).strip() for s in base_resume.get("skills", []) if s and str(s).strip()]
    final_skills = list(base_skills)
    final_skills_lower = {s.lower() for s in final_skills}

    # Only append verified technical missing keywords / new tools from the draft
    for s in draft.get("skills", []):
        s_str = str(s).strip()
        words = s_str.split()
        if len(words) <= 4 and not s_str.endswith(".") and len(s_str) < 35:
            if s_str.lower() not in final_skills_lower:
                final_skills.append(s_str)
                final_skills_lower.add(s_str.lower())

    # Job TOOLS go in Skills with the JD's spelling (literal ATS match). Practices
    # ("documentation", "code review", "observability") are shown in the work, not
    # listed: a Skills line of generic nouns reads as padding to a recruiter.
    from ats_scoring import keyword_present
    final_skills = [s for s in final_skills if s not in unheld_credentials]
    skills_blob = "\n".join(final_skills)
    for kw in all_targets:
        kw_clean = str(kw).strip()
        if kw_clean in unheld_credentials or kw_clean in show_in_work or not rr.is_tool_keyword(kw_clean):
            continue
        if kw_clean and len(kw_clean.split()) <= 4 and not keyword_present(kw_clean, skills_blob):
            final_skills.append(kw_clean)
            skills_blob += "\n" + kw_clean

    merged["skills"] = final_skills
    merged.pop("_keyword_placement", None)

    def _shape(resume: dict) -> dict:
        """Put back real master evidence a rewrite dropped, then the system's shared
        rule pass (resume_rules.apply_system_rules, also used by the recruiter review
        and HollaBuddy refines), then the bullet limits."""
        from ats_scoring import resume_prose_text
        resume, restored = rr.restore_dropped_master_bullets(resume, base_resume, must_have, nice_to_have, core_themes)
        shaped, notes = rr.apply_system_rules(resume, base_resume, keywords=all_targets, jd_text=jd_text, role=role,
                                              confirmed_text=confirmed, tiers=tiers)
        notes = restored + notes
        if notes:
            log(5, "System Rules", " ".join(dict.fromkeys(notes)), status="success")
        shaped, dropped = rr.trim_bullets(shaped, base_resume, must_have, nice_to_have, core_themes)
        if dropped:
            shaped["skills"] = rr.cap_skills(shaped["skills"], all_targets, resume_prose_text(shaped),
                                             master=base_resume, protected=tiers.get("skills_only") or [])
            log(5, "Length Limits", f"Dropped {len(dropped)} bullet(s) that matter least for this job to stay within the length limits.",
                data={"dropped": dropped}, status="success")
        return shaped

    merged = _shape(merged)

    # Step 6: Final gate. The same report HollaBuddy and the History card show is
    # run here, and everything the pipeline is allowed to fix is fixed before
    # delivery, so a later audit does not rediscover it.
    from resume_report import build_resume_report
    report = build_resume_report(merged, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed)

    # What the writer's draft got wrong before anything fixed it: the system learns
    # from this (tailoring_memory) so the next draft does not repeat it.
    draft_findings = [{"category": f["category"], "fix": f["fix"], "issue": f["issue"][:300]}
                      for f in report["findings"] if f["fix"] == "pipeline"]

    def _must_gaps(rep: dict) -> int:
        return len([k for k in rep["keywords_missing"] if k in must_have]) + \
            len([k for k in rep["keywords_skills_only"] if k in must_have])

    for gate_round in range(3):
        fixable = [f for f in report["findings"] if f["fix"] == "pipeline"]
        if not fixable:
            break
        log(5, "Final Quality Gate",
            f"Round {gate_round + 1}: fixing {len(fixable)} issue(s) before delivery: "
            + "; ".join(f["issue"][:90] for f in fixable[:4]),
            status="working")
        if any(f["category"] in ("keyword_stuffing", "summary") for f in fixable):
            unstuffed, n_fixed = run_unstuff_phase(merged, base_resume, all_targets, must_have, role, core_themes)
            if n_fixed:
                unstuffed = _shape(unstuffed)
                un_report = build_resume_report(unstuffed, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed)
                if _must_gaps(un_report) <= _must_gaps(report) and un_report["counts"]["blocker"] <= report["counts"]["blocker"] \
                        and un_report["counts"]["pipeline_fixable"] < report["counts"]["pipeline_fixable"]:
                    merged, report = unstuffed, un_report
                    log(5, "Final Quality Gate", f"Spread keywords across bullets: fixed {n_fixed} stuffed bullet(s)/summary.", status="success")
                    fixable = [f for f in report["findings"] if f["fix"] == "pipeline"]
                    if not fixable:
                        break
        era_or_kw = [f["issue"] for f in fixable if f["category"] in
                     ("credibility", "keywords", "core_themes", "keyword_stuffing", "new_claims", "summary",
                      "grounding", "copied_jd", "vague", "artifact", "redundancy", "padding",
                      "impact", "tone", "hierarchy")]
        if any(f["category"] in ("impact", "tone") for f in fixable):
            era_or_kw.append(
                "IMPACT RULES: each bullet says what the work was for or what it changed (who used it, what it served, "
                "a result) and its scale, using ONLY results and figures the master resume gives for that role, often "
                "as a closing clause. Never invent a gain verb (accelerated, improved, scaled, optimized) and never use "
                "the '<Result> X by <doing> Y' template. Open with the verb for what the candidate did themselves (designed, built, owned, led, "
                "standardized) only where the master shows they did it; never turn 'helped' into 'led'. Never invent "
                "a number or a result.")
        if any("Low quantified impact" in f["issue"] for f in fixable):
            # Restore the candidate's REAL numbers first, before inventing any.
            real = [str(b) for e in (base_resume.get("experience") or []) if isinstance(e, dict)
                    for b in (e.get("bullets") or []) if rr._numbers_in(str(b))][:10]
            if real:
                era_or_kw.append("Too few bullets carry a number. Reuse these REAL numbers from the master resume in the "
                                 "matching bullets (same role) before adding any new number: " + " | ".join(real))
        edited = run_editor_phase(merged, [f["issue"] for f in fixable], client,
                                  ats_profile=profile, jd_keywords=all_targets, extra_findings=era_or_kw,
                                  base_resume=base_resume)
        candidate = _shape(_keep_real_evidence(merged, _merge_text_edits(merged, edited), base_resume, confirmed))
        new_report = build_resume_report(candidate, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed)
        lost_kw = len(new_report["keywords_missing"]) > len(report["keywords_missing"]) or \
            _must_gaps(new_report) > _must_gaps(report)
        if lost_kw:
            # The rewrite fixed credibility issues but dropped a must-have keyword:
            # put the keyword back into the rewritten version rather than throwing
            # the whole fix away (which would ship the invented/copied bullets).
            before = set(_keywords_absent_from_prose(merged, must_have))
            lost = [k for k in _keywords_absent_from_prose(candidate, must_have) if k not in before]
            if lost:
                log(5, "Final Quality Gate", f"Re-placing {len(lost)} keyword(s) the rewrite dropped: {', '.join(lost)}", status="working")
                repaired = _shape(_keep_real_evidence(candidate, deterministic_voice_cleanup(
                    run_keyword_weave_phase(candidate, lost, keyword_contexts=keyword_contexts, role=role, company=company)),
                    base_resume, confirmed))
                rep2 = build_resume_report(repaired, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed)
                if _must_gaps(rep2) <= _must_gaps(report) and len(rep2["keywords_missing"]) <= len(report["keywords_missing"]):
                    candidate, new_report, lost_kw = repaired, rep2, False
        improved = (new_report["counts"]["blocker"] <= report["counts"]["blocker"]
                    and new_report["counts"]["pipeline_fixable"] < report["counts"]["pipeline_fixable"])
        if improved and not lost_kw:
            merged, report = candidate, new_report
        else:
            why = "it would lose a must-have keyword" if lost_kw else (
                f"issues went {report['counts']['pipeline_fixable']} -> {new_report['counts']['pipeline_fixable']}, "
                f"blockers {report['counts']['blocker']} -> {new_report['counts']['blocker']}")
            log(5, "Final Quality Gate", f"Kept the previous version: the edit was not an improvement ({why}).", status="warning")
            break
    remaining = [f for f in report["findings"] if f["fix"] == "pipeline"]
    log(5, "Final Quality Gate",
        f"Verdict: {report['verdict']} | {report['counts']['blocker']} blocker(s), "
        f"{len(remaining)} auto-fixable left, {report['counts']['from_master']} from master resume, "
        f"{report['counts']['needs_you']} need your decision",
        data={"report": report}, status="success" if not remaining else "warning")

    # Step 7: Recruiter review. The resume is read the way a recruiter and hiring
    # manager would (fit, ATS, interview odds). Its fixes are kept only when they
    # pass the same rules and do not make the measured report worse.
    import recruiter_review
    recruiter_summary = None
    if recruiter_review.enabled():
        log(6, "Recruiter Review", "Reading the finished resume as a recruiter and hiring manager would...", status="working")
        try:
            merged, recruiter_summary = recruiter_review.run(
                merged, base_resume, jd_text=jd_text, role=role, company=company, keywords=all_targets,
                must_have=must_have, shape_fn=_shape, unshown_tools=unconfirmed_tools,
                confirmed_text=confirmed,
                report_fn=lambda r: build_resume_report(r, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed),
                log=lambda msg, status="working": log(6, "Recruiter Review", msg,
                                                      data=None, status=status))
            if recruiter_summary:
                report = build_resume_report(merged, base_resume, all_targets, role, profile, jd_text=jd_text, company=company,
                                 confirmed_text=confirmed)
                log(6, "Recruiter Review", "Review complete.", data={"recruiter_review": recruiter_summary},
                    status="success" if not recruiter_summary["remaining"] else "warning")
        except Exception as review_err:
            print(f"[Dani's Engine - Recruiter Review] note: {review_err}")
    absent = report["keywords_skills_only"]

    # Final audits run on the resume as shipped (after all merges), so the
    # numbers shown to the user describe this exact resume.
    final_voice = audit_resume_dict(merged)
    final_ats = audit_ats_compliance(merged, ats_profile=profile, jd_keywords=all_targets or missing_keywords, jd_title=role)
    merged["_ats_platform"] = profile.platform_id
    merged["_ats_profile"] = profile.to_dict()
    merged["_ats_audit"] = final_ats
    merged["_voice_audit"] = final_voice
    merged["_keyword_coverage"] = {
        "targets": all_targets,
        "in_prose": [k for k in all_targets if k not in absent],
        "skills_only": absent,
    }
    merged["_report"] = report
    merged["_draft_findings"] = draft_findings
    if recruiter_summary:
        merged["_recruiter_review"] = recruiter_summary
    return merged


def _keep_real_evidence(before: dict, after: dict, master: dict, confirmed_text: str = "") -> dict:
    """Undo, bullet by bullet, a rewrite that lost a real tool, number, piece of
    master work or confirmed result the line had. Weaving "Python" in by taking "Spark SQL" out changes a fact, and a gate
    that then rejects the whole edit loses the good changes with the bad one."""
    import resume_rules as rr
    from ats_scoring import keyword_present
    tools = [str(s).strip() for s in (master.get("skills") or []) if str(s).strip() and len(str(s).split()) <= 4]
    out = json.loads(json.dumps(after))
    old_roles = [e for e in (before.get("experience") or []) if isinstance(e, dict)]
    new_roles = [e for e in (out.get("experience") or []) if isinstance(e, dict)]
    m_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)]
    for i, (o, n) in enumerate(zip(old_roles, new_roles)):
        mb = [str(b) for b in (m_roles[i].get("bullets") or [])] if i < len(m_roles) else []
        real, units = "\n".join(mb), [u for b in mb for u in rr._master_units(b)]
        ob, nb = [str(b) for b in o.get("bullets") or []], [str(b) for b in n.get("bullets") or []]
        for j, (old, new) in enumerate(zip(ob, nb)):
            if old == new or old in nb:      # unchanged, or only moved
                continue
            lost = [t for t in tools if keyword_present(t, old) and keyword_present(t, real) and not keyword_present(t, new)]
            nums = {rr._norm_number(t) for t in rr._numbers_in(old)} & {rr._norm_number(t) for t in rr._numbers_in(real)}
            role_text = "\n".join(nb)
            lost = [t for t in lost if not keyword_present(t, role_text)]   # still shown in another line of the role
            old_words, old_nums = rr._content_words(old), {rr._norm_number(t) for t in rr._numbers_in(old)}
            words, have = rr._content_words(role_text), {rr._norm_number(t) for t in rr._numbers_in(role_text)}
            gone = any(rr._carried(u, old_words, old_nums) and not rr._carried(u, words, have) for u in units)
            # A real result ("to cut runtime") reworded into a plain duty is a loss too.
            gone = gone or any(rr._supported(m.group(0), real) and not rr._supported(m.group(0), role_text)
                               for m in rr.RESULT_CLAIM.finditer(old))
            if lost or gone or rr.lost_confirmed_results(old, new, confirmed_text) or nums - {rr._norm_number(t) for t in rr._numbers_in(role_text)}:
                nb[j] = old
        n["bullets"] = nb
    return out


def _merge_text_edits(current: dict, edited: Any) -> dict:
    """Take only the summary and bullet text from an Editor result. Roles, facts,
    skills and every other field stay exactly as in `current`, and a role never
    ends up with fewer bullets than it had."""
    out = json.loads(json.dumps(current))
    if not isinstance(edited, dict):
        return out
    if isinstance(edited.get("summary"), str) and edited["summary"].strip():
        out["summary"] = edited["summary"].strip()
    cur_roles = [e for e in (out.get("experience") or []) if isinstance(e, dict)]
    new_roles = [e for e in (edited.get("experience") or []) if isinstance(e, dict)]
    for i, role in enumerate(cur_roles):
        if i >= len(new_roles):
            break
        nb = [str(b).strip() for b in (new_roles[i].get("bullets") or []) if str(b).strip()]
        if len(nb) >= len(role.get("bullets") or []):
            role["bullets"] = nb
    return deterministic_voice_cleanup(out)

