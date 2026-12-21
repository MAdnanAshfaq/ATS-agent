"""One deterministic report on a tailored resume, used everywhere it is judged.

The pipeline gate, the results panel and HollaBuddy all read this same report,
so the same resume always gets the same findings. Nothing here calls an LLM.
The limits it checks live in resume_rules.py, which the pipeline also uses to
fix them, so "the pipeline passed" and "HollaBuddy found no issues" agree.

Each finding says who can fix it:
  - "pipeline": the tailoring pipeline fixes it automatically (and re-checks).
  - "master":   it comes from a fact the pipeline must keep (title, dates, the
                template), so only an edit to the master resume changes it.
  - "you":      needs a decision from the candidate.

Keywords and numbers added beyond the master resume are the owner's intended
design (the resume is converted to the job) and are listed as interview-prep
topics, not issues. What IS an issue is a bullet that keeps none of the
candidate's real work in that role, copies the job posting, or is vague filler:
the conversion must be built from the master resume, not invented beside it.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional

from ats_scoring import (
    keyword_present,
    keywords_added_beyond,
    resume_json_text,
    resume_prose_text,
    score_docx,
    score_text,
)

# Year a tool became common in industry job posts. A bullet claiming it in a role
# that ended earlier is a claim an interviewer can disprove from the dates alone.
TOOL_ERA = {
    "langchain": 2022, "llamaindex": 2023, "chatgpt": 2022, "gpt-4": 2023, "gpt-3": 2020,
    "llm": 2022, "llms": 2022, "large language models": 2022, "generative ai": 2022, "genai": 2022,
    "rag": 2022, "retrieval-augmented generation": 2022, "prompt engineering": 2022,
    "vector database": 2021, "pinecone": 2021, "weaviate": 2020, "chroma": 2023, "milvus": 2020,
    "openai": 2020, "hugging face": 2018, "transformers": 2018, "copilot": 2021,
    "microsoft fabric": 2023, "fabric": 2023, "onelake": 2023, "databricks": 2015, "delta lake": 2019,
    "unity catalog": 2022, "dbt": 2018, "snowflake": 2016, "airbyte": 2021, "fivetran": 2017,
    "kubernetes": 2016, "k8s": 2016, "terraform": 2016, "docker": 2014, "github actions": 2019,
    "argo": 2019, "mlflow": 2018, "kubeflow": 2018, "dagster": 2020, "prefect": 2019,
    "apache airflow": 2016, "airflow": 2016, "apache iceberg": 2019, "iceberg": 2019,
    "apache kafka": 2012, "kafka": 2012, "apache spark": 2014, "pyspark": 2015, "spark": 2014,
    "fastapi": 2019, "next.js": 2017, "react": 2014, "typescript": 2014, "vue": 2015, "svelte": 2019,
    "graphql": 2016, "rust": 2016, "polars": 2021, "duckdb": 2020, "bigquery": 2012, "redshift": 2013,
    "aws lambda": 2015, "lambda": 2015, "azure synapse": 2020, "synapse": 2020, "power bi": 2015,
    "looker": 2014, "tableau": 2010, "streamlit": 2019, "gradio": 2020,
}

_SEVERITY_ORDER = {"blocker": 0, "warning": 1, "info": 2}
_BELIEVABILITY = {"credibility", "facts", "keyword_stuffing", "new_claims", "length", "grounding", "copied_jd", "vague",
                  "artifact", "redundancy", "padding"}


def _year_span(dates: str) -> tuple[Optional[int], Optional[int]]:
    """('2019 – Present') -> (2019, current year); unknown parts are None."""
    text = str(dates or "")
    years = [int(y) for y in re.findall(r"(?:19|20)\d{2}", text)]
    start = years[0] if years else None
    if re.search(r"\b(present|current|now|today)\b", text, re.I):
        end = date.today().year
    else:
        end = years[-1] if years else None
    return start, end


def era_violations(resume: dict, keywords: list[str]) -> list[dict]:
    """Job keywords placed only in roles that ended before the tool existed.
    Only the job's keywords are checked: common words like "react" elsewhere in a
    bullet are not tool claims."""
    out = []
    roles = [e for e in (resume.get("experience") or []) if isinstance(e, dict)]
    for term in dict.fromkeys(keywords or []):
        era = TOOL_ERA.get(str(term).lower())
        if not era:
            continue
        placed, plausible = [], False
        for e in roles:
            text = "\n".join(str(b) for b in (e.get("bullets") or []))
            if not keyword_present(term, text):
                continue
            _, end = _year_span(e.get("dates"))
            placed.append(e)
            if end is None or end >= era:
                plausible = True
        if placed and not plausible:
            out.append({"keyword": term, "era": era,
                        "where": "; ".join(f"{e.get('company', '?')} ({e.get('dates', '?')})" for e in placed)})
    return out


def _fixed_fact_findings(resume: dict, base_resume: Optional[dict]) -> list[dict]:
    if not base_resume:
        return []
    out = []
    base_roles = [e for e in (base_resume.get("experience") or []) if isinstance(e, dict)]
    new_roles = [e for e in (resume.get("experience") or []) if isinstance(e, dict)]
    for i, b in enumerate(base_roles):
        if i >= len(new_roles):
            out.append({"severity": "blocker", "category": "facts", "fix": "pipeline",
                        "issue": f"The role at {b.get('company', '?')} from your master resume is missing."})
            continue
        n = new_roles[i]
        for field in ("company", "title", "dates"):
            bv, nv = str(b.get(field) or "").strip(), str(n.get(field) or "").strip()
            if bv and nv and bv != nv:
                out.append({"severity": "blocker", "category": "facts", "fix": "pipeline",
                            "issue": f"{field.title()} changed from '{bv}' to '{nv}'. Companies, titles and dates must match your master resume."})
    return out


def _classify_voice(msg: str) -> dict:
    if msg.startswith("Suspicious employment date"):
        return {"severity": "warning", "category": "dates", "fix": "master",
                "issue": msg + " Add 'Present' to your current role in the master resume if you still work there."}
    return {"severity": "warning", "category": "writing_style", "fix": "pipeline", "issue": msg}


def _classify_ats(msg: str) -> dict:
    if msg.startswith("Gate 3"):
        return {"severity": "warning", "category": "title_match", "fix": "you",
                "issue": msg + " Your real titles are kept as-is; decide whether to add the suggested equivalent in your master resume."}
    if msg.startswith("Gate 4"):
        return {"severity": "warning", "category": "date_format", "fix": "master",
                "issue": msg + " Dates are copied from your master resume; change the format there."}
    if msg.startswith("Gate 2"):
        return {"severity": "warning", "category": "parse_safety", "fix": "master", "issue": msg}
    return {"severity": "warning", "category": "keyword_density", "fix": "pipeline", "issue": msg}


def build_resume_report(
    resume: dict,
    base_resume: Optional[dict] = None,
    keywords: Optional[list[str]] = None,
    role: str = "",
    platform: Any = None,
    docx_path: Optional[str] = None,
    jd_text: str = "",
    company: str = "",
    confirmed_text: str = "",
) -> dict[str, Any]:
    """Measure a tailored resume. Same inputs always give the same report.

    Coverage and believability are reported side by side: must-have keywords must
    appear in bullets, nice-to-have keywords may sit in Skills only, and the
    believability checks (eras, stuffing, new numbers, length caps) guard the other side.

    confirmed_text: experience the candidate typed for this run (custom bullets);
    tools named there count as theirs, like tools in the master resume."""
    from human_voice_audit import audit_ats_compliance, audit_resume_dict
    from platform_rules import get_profile, get_safe_mode_profile
    import resume_rules as rr

    resume = resume if isinstance(resume, dict) else {}
    base = base_resume or {}
    keywords = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    tiers = (rr.split_keyword_tiers(keywords, jd_text, master_text=resume_json_text(base), confirmed_text=confirmed_text)
             if jd_text else {"must_have": list(keywords), "nice_to_have": []})
    must, nice = tiers["must_have"], tiers["nice_to_have"]
    unconfirmed = tiers.get("unconfirmed_tools") or []
    skills_only = tiers.get("skills_only") or []
    unheld = tiers.get("unheld_credentials") or []
    themes = rr.extract_core_themes(jd_text, company=company) if jd_text else []
    profile = platform
    if profile is None or isinstance(profile, str):
        try:
            profile = get_profile(profile) if profile else get_safe_mode_profile()
        except Exception:
            profile = get_safe_mode_profile()

    findings: list[dict] = []

    def add(severity: str, category: str, fix: str, issue: str) -> None:
        findings.append({"severity": severity, "category": category, "fix": fix, "issue": issue})

    # ── Coverage ──────────────────────────────────────────────────────────────
    if docx_path:
        cov = score_docx(docx_path, keywords, jd_text)
        for pf in cov.get("parse_findings") or []:
            add("blocker" if pf.get("severity") == "critical" else "warning", "parse_safety", "master", pf.get("issue", ""))
        source = "delivered_docx"
    else:
        cov = score_text(resume_json_text(resume), keywords, jd_text)
        source = "resume_json"
    missing = list(cov.get("missing") or [])
    must_missing_file = [k for k in must if k in missing]
    nice_missing_file = [k for k in nice if k in missing]
    # A practice the job asks for ("snowflake schemas") that nothing in the master
    # resume backs cannot be written in without bluffing, and practices are not
    # listed in Skills: it is the candidate's call (add the work to the master if
    # they have done it), not a pipeline failure.
    if base:
        _mt = resume_json_text(base) + "\n" + (confirmed_text or "")
        unbacked = [k for k in must_missing_file if not rr.is_tool_keyword(k)
                    and not keyword_present(k, _mt, allow_aliases=True)]
        if unbacked:
            must_missing_file = [k for k in must_missing_file if k not in unbacked]
            add("info", "keywords", "you",
                f"The job asks for {', '.join(unbacked)}, and nothing in your master resume shows that work, so it "
                f"was not written in. If you have done it, add it to your master resume.")
    if must_missing_file:
        add("blocker", "keywords", "pipeline", f"Must-have keyword(s) not in the resume at all: {', '.join(must_missing_file)}.")
    if nice_missing_file:
        # Skills already hold as many unbacked tools as is credible: leaving the
        # rest out is the padding rule working, so it is the candidate's call.
        if base and len(rr.unevidenced_skills(base, resume, exempt=skills_only)) >= rr.MAX_UNEVIDENCED_SKILLS:
            add("info", "keywords", "you",
                f"Left out of Skills because nothing in your resume backs them (add them to your master resume if you "
                f"have used them): {', '.join(nice_missing_file)}.")
        else:
            add("warning", "keywords", "pipeline", f"Nice-to-have keyword(s) not even in Skills: {', '.join(nice_missing_file)}.")
    prose = resume_prose_text(resume)
    must_not_in_bullets = [k for k in must if k not in missing and not keyword_present(k, prose)]
    if must_not_in_bullets:
        add("blocker", "keywords", "pipeline",
            f"Must-have keyword(s) only in Skills, not in any bullet or the summary: {', '.join(must_not_in_bullets)}.")
    nice_skills_only = [k for k in nice if k not in missing and not keyword_present(k, prose)]
    theme_gaps = rr.missing_themes(resume, themes)
    # A theme nothing in the master shows (mentoring, people leadership...) cannot be
    # written in without inventing it: the candidate decides, the pipeline does not.
    unbacked_themes = set(rr.unsupported_themes(base, themes, confirmed_text)) if base else set()
    fixable_gaps = [t for t in theme_gaps if t not in unbacked_themes]
    ask_gaps = [t for t in theme_gaps if t in unbacked_themes]
    if fixable_gaps:
        add("warning", "core_themes", "pipeline",
            "Core responsibilities of this job not shown in the summary or the two most recent roles: "
            + "; ".join(fixable_gaps) + ".")
    if ask_gaps:
        add("info", "core_themes", "you",
            "The job stresses " + "; ".join(ask_gaps) + ", which your master resume does not show. It was not "
            "written in. If you have done this work, tell HollaBuddy or add it to your master resume.")
    show_in_work = [k for k in (tiers.get("show_in_work") or []) if k in missing]
    if show_in_work:
        add("info", "keywords", "you",
            "Job practices not in your resume's words: " + ", ".join(show_in_work) + ". They were not forced into "
            "lines; use the job's term where your real work does it (or tell HollaBuddy which line does).")
    summary_kws = [k for k in keywords if keyword_present(k, str(resume.get("summary") or ""))]
    if len(summary_kws) > rr.MAX_SUMMARY_KEYWORDS:
        add("warning", "keyword_stuffing", "pipeline",
            f"The summary lists {len(summary_kws)} job keywords (limit {rr.MAX_SUMMARY_KEYWORDS}); it reads as a tool list.")
    real_title = rr.summary_claims_unheld_title(str(resume.get("summary") or ""), role, base) if base else ""
    if real_title:
        add("warning", "summary", "pipeline",
            f"The summary presents you as '{role}', a title you have not held. Lead with your real title "
            f"'{real_title}' and your years, then bridge to the role (e.g. '{real_title} with N years ..., focused on ...').")
    if role and resume.get("summary") and not rr.summary_names_target(resume.get("summary") or "", role):
        add("warning", "summary", "pipeline",
            f"The summary does not connect your background to the target role '{role}'.")

    # ── Believability ─────────────────────────────────────────────────────────
    findings += _fixed_fact_findings(resume, base)
    for v in era_violations(resume, keywords):
        add("blocker", "credibility", "pipeline",
            f"'{v['keyword']}' is claimed at {v['where']}, but it only came into common use around {v['era']}. "
            f"An interviewer can spot this from the dates. Move it to a later role.")
    stuffed = rr.stuffed_bullets(base, resume, keywords) if base else []
    for sb in stuffed:
        add("warning", "keyword_stuffing", "pipeline",
            f"A bullet at {sb['company']} crams {len(sb['keywords'])} new job keywords ({', '.join(sb['keywords'])}); "
            f"keep at most {rr.MAX_NEW_KEYWORDS_PER_BULLET} per bullet: '{sb['bullet'][:90]}'")
    roles = [e for e in (resume.get("experience") or []) if isinstance(e, dict)]
    base_roles = [e for e in (base.get("experience") or []) if isinstance(e, dict)]
    for i, e in enumerate(roles):
        mcount = len(base_roles[i].get("bullets") or []) if i < len(base_roles) else len(e.get("bullets") or [])
        cap = rr.role_cap(i, mcount)
        n = len(e.get("bullets") or [])
        if n > cap:
            add("warning", "length", "pipeline",
                f"{e.get('company', '?')} has {n} bullets (limit {cap} for this position; master had {mcount}).")
    total_bullets = sum(len(e.get("bullets") or []) for e in roles)
    if total_bullets > rr.MAX_TOTAL_BULLETS:
        add("warning", "length", "pipeline", f"{total_bullets} bullets in total (limit {rr.MAX_TOTAL_BULLETS}).")
    words = rr.prose_word_count(resume)
    if words > rr.MAX_PROSE_WORDS:
        add("warning", "length", "pipeline", f"Summary and bullets run {words} words (limit {rr.MAX_PROSE_WORDS}, about two pages).")
    skills = [str(s) for s in (resume.get("skills") or [])]
    dupes = rr.duplicate_skills(skills)
    if dupes:
        add("warning", "skills", "pipeline", "Duplicate skills: " + "; ".join(" / ".join(g) for g in dupes) + ".")
    if len(skills) > rr.MAX_SKILLS:
        add("warning", "skills", "pipeline", f"{len(skills)} skills listed (limit {rr.MAX_SKILLS}).")
    # ── Human credibility: is this still the candidate's own work? ─────────────
    ungrounded = rr.ungrounded_bullets(base, resume) if base else []
    for ub in ungrounded:
        add("warning", "grounding", "pipeline",
            f"A bullet at {ub['company']} keeps nothing of your real work there (no shared system, data or number), "
            f"so it reads as invented. Rebuild it from one of that role's master bullets: '{ub['bullet'][:100]}'")
    for dn in (rr.dropped_master_numbers(base, resume) if base else []):
        add("warning", "grounding", "pipeline",
            f"Real numbers from your master resume at {dn['company']} were dropped ({', '.join(dn['numbers'])}). "
            f"Put them back in the matching bullets: " + " | ".join(b[:110] for b in dn["bullets"][:3]))
    for db in (rr.dropped_master_bullets(base, resume) if base else []):
        add("warning", "grounding", "pipeline",
            f"At {db['company']}, {len(db['bullets'])} of your own bullet(s) no longer show up anywhere, so their "
            f"evidence is gone. Bring back their real work: " + " | ".join(b[:110] for b in db["bullets"][:3]))
    copied = rr.copied_jd_phrases(resume, rr.jd_core_text(jd_text, company), base) if jd_text else []
    for cp in copied:
        add("warning", "copied_jd", "pipeline",
            f"{'The summary' if cp['company'] == 'Summary' else 'A bullet at ' + cp['company']} repeats the job posting word for word "
            f"('{cp['phrase']}'). Say what you did in your own words: '{cp['bullet'][:90]}'")
    for sw in (rr.swapped_tools(base, resume, keywords) if base else []):
        add("warning", "grounding", "pipeline",
            f"A rewrite at {sw['company']} swapped your real {', '.join(sw['removed'])} for {', '.join(sw['added'])}, "
            f"which changes a fact. Keep {', '.join(sw['removed'])} and add the new tool alongside only if it fits: "
            f"master '{sw['master'][:90]}' -> '{sw['bullet'][:90]}'")
    vague = rr.vague_bullets(resume)
    for vb in vague:
        add("warning", "vague", "pipeline", f"A bullet at {vb['company']} {vb['why']}: '{vb['bullet'][:100]}'")
    for co in rr.mixed_tense_roles(resume):
        add("warning", "writing_style", "pipeline", f"{co} mixes present and past tense across its bullets; use one tense per role.")

    # ── Impact, scale, hierarchy, tone: how a recruiter skims ────────────────
    impact = rr.impact_gaps(resume, base, confirmed_text)
    ask_results = []
    for g in impact[:3]:
        if g["bullets"] >= 2 and g["impact_share"] < rr.MIN_IMPACT_SHARE:
            add("warning", "impact", "pipeline",
                f"At {g['company']}, {len(g['task_only'])} of {g['bullets']} bullets list duties without saying what "
                f"changed because of the work. Lead with the result your master resume supports (what it enabled, "
                f"who used it, what it replaced or prevented), then how: " + " | ".join(b[:80] for b in g["task_only"][:3]))
            if not g["master_outcomes"]:
                ask_results.append(g["company"])
        if g["bullets"] >= 2 and len(g["no_scale"]) * 2 > g["bullets"]:
            add("warning", "impact", "pipeline",
                f"At {g['company']}, {len(g['no_scale'])} of {g['bullets']} bullets give no scale (data volume, feeds, "
                f"users, partners, frequency or SLA). Reuse the figures your master resume gives for that role: "
                + " | ".join(b[:80] for b in g["no_scale"][:3]))
    if ask_results:
        add("info", "impact", "you",
            f"Your master resume gives no measured results for {', '.join(ask_results)}. Tell HollaBuddy one real result "
            f"per key bullet (time saved, errors or cost cut, users or partners served, before -> after) and it will be "
            f"written in; nothing is made up without it.")
    invented = rr.unsupported_results(resume, base, confirmed_text) if base else []
    for ur in invented:
        add("warning", "padding", "pipeline",
            f"A bullet at {ur['company']} claims a result your master resume does not give ({', '.join(ur['words'])}); "
            f"say what you did, and ask the candidate for the real result: '{ur['bullet'][:90]}'")
    templ = rr.templated_openers(resume)
    if templ:
        add("warning", "redundancy", "pipeline",
            f"{len(templ)} bullets use the same '<Result> by <doing>' template, which reads as generated. Vary the "
            f"structure: " + " | ".join(t[:60] for t in templ[:3]))
    weak = rr.weak_tone_bullets(resume)
    for w in weak:
        add("warning", "tone", "pipeline",
            f"A bullet at {w['company']} opens with '{w['opener']}', which reads as support work, not ownership. Open "
            f"with what you did yourself; if you led it, say so: '{w['bullet'][:90]}'")
    tone_gap = rr.seniority_tone_gap(resume, role)
    if tone_gap:
        add("warning", "tone", "pipeline",
            f"For a '{role}' role only {int(tone_gap['share'] * 100)}% of your two most recent roles' bullets open with "
            f"ownership (designed, owned, led, standardized, drove). Open the lines you owned that way, truthfully: "
            + " | ".join(b[:70] for b in tone_gap["weak"][:3]))
    flat = rr.flat_hierarchy_roles(resume, must)
    for fh in flat:
        add("warning", "hierarchy", "pipeline",
            f"At {fh['company']} the strongest bullet is buried below routine work; put it first: '{fh['buried'][:90]}'")
    dense = rr.keyword_dense_lines(resume, keywords, base)
    for dl in dense:
        add("warning", "keyword_stuffing", "pipeline",
            f"{'The summary' if dl['company'] == 'Summary' else 'A bullet at ' + dl['company']} packs {len(dl['keywords'])} "
            f"job keywords ({', '.join(dl['keywords'])}) into one line; it reads as written for a bot. Keep the one or two "
            f"the work really used and let Skills carry the rest: '{dl['bullet'][:90]}'")

    # ── Polish: broken AI edits ───────────────────────────────────────────────
    artifacts = rr.artifact_issues(resume)
    for a in artifacts:
        add("warning", "artifact", "pipeline",
            f"{'The summary' if a['company'] == 'Summary' else ('A skill' if a['company'] == 'Skills' else 'A bullet at ' + a['company'])} "
            f"{a['why']}: '{a['bullet'][:100]}'")
    # ── Redundancy: the same keyword, phrase or story repeated ────────────────
    overused = rr.overused_keywords(resume, keywords, base)
    for o in overused:
        if o["count"] > o["limit"]:
            add("warning", "redundancy", "pipeline",
                f"'{o['keyword']}' is repeated in {o['count']} lines (limit {o['limit']}); keep it in the "
                f"{o['limit']} lines where it did the most and say what the other lines did instead.")
        for t in o["doubled_in"][:2]:
            add("warning", "redundancy", "pipeline", f"'{o['keyword']}' appears twice in one line: '{t[:100]}'")
    phrases = rr.repeated_phrases(resume, base)
    for ph in phrases:
        add("warning", "redundancy", "pipeline",
            f"The phrase '{ph['phrase']}' is reused in {ph['count']} lines; word each line for its own work.")
    dups = rr.near_duplicate_bullets(resume, base)
    for d in dups:
        add("warning", "redundancy", "pipeline",
            f"Two bullets {'at ' + d['company'] if d['same_role'] else 'in different roles'} say nearly the same thing; "
            f"merge them or make the second about different work: '{d['first'][:70]}' / '{d['bullet'][:70]}'")
    # ── Padding: claims with nothing behind them ──────────────────────────────
    # The one tool listed per job requirement (see apply_system_rules) is deliberate, not padding.
    picks = [r["by"][0] for r in (cov.get("requirements") or []) if r["met"] and len(r["by"]) == 1]
    bare = rr.unevidenced_skills(base, resume, exempt=list(skills_only) + picks) if base else []
    if len(bare) > rr.MAX_UNEVIDENCED_SKILLS:
        add("warning", "padding", "pipeline",
            f"{len(bare)} skills appear nowhere in your experience or master resume (limit {rr.MAX_UNEVIDENCED_SKILLS}); "
            f"a recruiter reads that as padding: {', '.join(bare)}.")
    claimed = rr.unconfirmed_tool_lines(resume, unconfirmed)
    for c in claimed:
        add("warning", "padding", "pipeline",
            f"{'The summary' if c['company'] == 'Summary' else 'A bullet at ' + c['company']} claims "
            f"{', '.join(c['tools'])}, which your master resume does not show you using. An interviewer will ask about "
            f"it; keep it in Skills and describe the work with the tools you really used: '{c['bullet'][:90]}'")
    if skills_only:
        add("info", "keywords", "you",
            f"The job asks for {', '.join(skills_only)}. They are in your Skills (so ATS scans find them) but not in "
            f"your experience, because your master resume does not show you using them. If you have used one, add it "
            f"to your master resume (Skills or a bullet) or to this run's experience notes, and it will be written into "
            f"your experience.")
    if unheld:
        add("info", "keywords", "you",
            f"The job asks for {', '.join(unheld)}, which your master resume does not list, so it was not added. "
            f"If you hold it, add it to your master resume.")
    inflated = rr.inflated_claims(resume, base) if base else []
    for ic in inflated:
        add("warning", "padding", "pipeline",
            f"{'The summary' if ic['company'] == 'Summary' else 'A bullet at ' + ic['company']} {ic['why']}; "
            f"show it with a concrete result instead: '{ic['bullet'][:90]}'")
    overloaded = rr.overloaded_roles(base, resume, keywords) if base else []
    for ol in overloaded:
        add("warning", "padding", "pipeline",
            f"{ol['company']} now names {len(ol['keywords'])} tools your master resume never showed there "
            f"(limit {ol['limit']} for that position): {', '.join(ol['keywords'])}. Keep the ones the job needs most "
            f"and move the rest to Skills.")

    claims = rr.new_claims(base, resume) if base else []
    if confirmed_text:
        # Numbers the candidate gave us (run notes, chat answers) are theirs, not new claims.
        told = {rr._norm_number(t) for t in rr._numbers_in(confirmed_text)}
        claims = [c for c in claims if any(rr._norm_number(t) not in told for t in c["numbers"])]
    if len(claims) > rr.MAX_NEW_NUMERIC_CLAIMS:
        add("warning", "new_claims", "pipeline",
            f"{len(claims)} bullets state numbers that are not in your master resume (limit {rr.MAX_NEW_NUMERIC_CLAIMS}).")
    for b in rr.bullets_with_too_many_numbers(resume):
        add("warning", "new_claims", "pipeline", f"Bullet has more than {rr.MAX_NUMBERS_PER_BULLET} numbers: '{b[:90]}'")

    # ── Writing style and ATS format (the same audits the pipeline runs) ─────
    voice = audit_resume_dict(resume)
    real_numbers_lost = bool(rr.dropped_master_numbers(base, resume)) if base else True
    for m in voice.get("findings", []):
        if m.startswith("Low quantified impact") and not real_numbers_lost:
            # Every real number is already used; asking for more would only
            # produce invented metrics or "by X%" placeholders.
            add("info", "new_claims", "master",
                m + " Every number in your master resume is already used; add real figures there to raise this.")
        else:
            findings.append(_classify_voice(m))
    ats = audit_ats_compliance(resume, ats_profile=profile, jd_keywords=keywords, jd_title=role)
    findings += [_classify_ats(m) for m in ats.get("findings", [])]

    # De-duplicate and sort so the same resume always lists findings in the same order.
    uniq, seen = [], set()
    for f in findings:
        key = (f["category"], f["issue"])
        if f["issue"] and key not in seen:
            seen.add(key)
            uniq.append(f)
    uniq.sort(key=lambda f: (_SEVERITY_ORDER.get(f["severity"], 9), f["category"], f["issue"]))

    added = keywords_added_beyond(base, resume_json_text(resume), keywords) if base_resume else []
    blockers = [f for f in uniq if f["severity"] == "blocker"]
    pipeline_fixable = [f for f in uniq if f["fix"] == "pipeline"]
    # Lost real evidence, invented-looking claims and keyword stuffing are what make
    # a recruiter reject a resume that passed the ATS scan: never call that "ready".
    serious = [f for f in pipeline_fixable
               if f["category"] in ("grounding", "credibility", "keyword_stuffing", "copied_jd", "new_claims")]
    if blockers or serious:
        verdict = "needs_fixes"
    elif pipeline_fixable:
        verdict = "ready_with_minor_issues"
    else:
        verdict = "ready"

    return {
        "verdict": verdict,
        "keyword_score": cov.get("score"),
        "keywords_total": len(keywords),
        "keywords_matched": cov.get("matched", []),
        "keywords_missing": missing,
        "keywords_skills_only": must_not_in_bullets + nice_skills_only,
        "must_have": must,
        "nice_to_have": nice,
        "skills_only_required": skills_only,
        "unconfirmed_tools": unconfirmed,
        "unheld_credentials": unheld,
        "core_themes": themes,
        "score_source": source,
        "coverage": {
            "file_keyword_score": cov.get("score"),
            "must_have_in_bullets": f"{len(must) - len(must_not_in_bullets) - len(must_missing_file)}/{len(must)}",
            "nice_to_have_in_file": f"{len(nice) - len(nice_missing_file)}/{len(nice)}",
            "nice_to_have_skills_only": nice_skills_only,
            "core_themes_shown": f"{len(themes) - len(theme_gaps)}/{len(themes)}",
            "missing_themes": theme_gaps,
        },
        "believability": {
            "flags": sum(1 for f in uniq if f["category"] in _BELIEVABILITY),
            "era_flags": sum(1 for f in uniq if f["category"] == "credibility"),
            "stuffed_bullets": len(stuffed),
            "ungrounded_bullets": len(ungrounded),
            "copied_jd_phrases": len(copied),
            "vague_bullets": len(vague),
            "artifacts": len(artifacts),
            "overused_keywords": len([o for o in overused if o["count"] > o["limit"]]),
            "repeated_phrases": len(phrases),
            "near_duplicate_bullets": len(dups),
            "unevidenced_skills": len(bare),
            "inflated_claims": len(inflated),
            "unconfirmed_tool_claims": len(claimed),
            "overloaded_roles": len(overloaded),
            "new_numeric_claims": len(claims),
            "bullets_total": total_bullets,
            "bullets_by_role": [{"company": e.get("company", ""), "bullets": len(e.get("bullets") or []),
                                 "master": len(base_roles[i].get("bullets") or []) if i < len(base_roles) else None}
                                for i, e in enumerate(roles)],
            "prose_words": words,
        },
        "impact": {
            "roles": [{"company": g["company"], "bullets": g["bullets"], "with_result": g["bullets"] - len(g["task_only"]),
                       "with_scale": g["bullets"] - len(g["no_scale"])} for g in impact],
            "weak_openers": len(weak),
            "senior_ownership_share": tone_gap["share"] if tone_gap else None,
            "buried_strengths": len(flat),
            "keyword_dense_lines": len(dense),
            "unsupported_results": len(invented),
            "templated_openers": len(templ),
        },
        "findings": uniq,
        "counts": {
            "blocker": len(blockers),
            "warning": sum(1 for f in uniq if f["severity"] == "warning"),
            "pipeline_fixable": len(pipeline_fixable),
            "from_master": sum(1 for f in uniq if f["fix"] == "master"),
            "needs_you": sum(1 for f in uniq if f["fix"] == "you"),
        },
        "interview_prep": added,
        "interview_prep_claims": claims,
        "style": {"voice_score": voice.get("score"), "burstiness_cv": voice.get("burstiness_cv"),
                  "mean_bullet_words": voice.get("mean_bullet_words")},
        "platform": getattr(profile, "display_name", "Safe Mode"),
    }


def report_as_text(report: dict) -> str:
    """Plain-text rendering for prompts and logs."""
    if not report:
        return "No measured report available."
    lines = [
        f"Verdict: {report.get('verdict')}",
        f"Keyword coverage: {report.get('keyword_score')}% of {report.get('keywords_total')} job keywords "
        f"(measured on {report.get('score_source')})",
    ]
    cov, bel = report.get("coverage") or {}, report.get("believability") or {}
    if cov:
        lines.append(f"Coverage: must-have keywords in bullets {cov.get('must_have_in_bullets')}, "
                     f"nice-to-have in file {cov.get('nice_to_have_in_file')} (Skills-only is fine for these), "
                     f"core themes shown {cov.get('core_themes_shown')}")
    if bel:
        lines.append(f"Believability: {bel.get('flags', 0)} flag(s); era flags {bel.get('era_flags', 0)}, "
                     f"stuffed bullets {bel.get('stuffed_bullets', 0)}, ungrounded bullets {bel.get('ungrounded_bullets', 0)}, "
                     f"copied JD phrases {bel.get('copied_jd_phrases', 0)}, new numeric claims {bel.get('new_numeric_claims', 0)}, "
                     f"{bel.get('bullets_total')} bullets, {bel.get('prose_words')} words")
    if report.get("keywords_missing"):
        lines.append("Missing keywords: " + ", ".join(report["keywords_missing"]))
    findings = report.get("findings") or []
    if findings:
        lines.append(f"Findings ({len(findings)}):")
        for f in findings:
            lines.append(f"- [{f['severity']}] [{f['category']}] [fix: {f['fix']}] {f['issue']}")
    else:
        lines.append("Findings: none.")
    if report.get("interview_prep"):
        lines.append("Interview prep, keywords added beyond the master resume (intentional, NOT issues): "
                     + ", ".join(report["interview_prep"]))
    claims = report.get("interview_prep_claims") or []
    if claims:
        lines.append("Interview prep, new numbers/claims to be ready to explain (intentional, NOT issues):")
        for c in claims:
            lines.append(f"- {c.get('company')}: {', '.join(c.get('numbers') or [])} in '{str(c.get('bullet'))[:100]}'")
    return "\n".join(lines)
