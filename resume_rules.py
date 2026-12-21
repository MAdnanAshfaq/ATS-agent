"""Deterministic resume rules shared by the pipeline and the resume report.

Every limit and check here is used in two places:
  - danis_engine applies the fixes before delivery, and
  - resume_report measures the same things afterwards,
so when the pipeline says a resume passed, HollaBuddy (which reads the report)
agrees. Nothing in this module calls an LLM.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from ats_scoring import keyword_present, resume_json_text

# ── Limits (one place, used by both the pipeline and the report) ──────────────
MAX_NEW_KEYWORDS_PER_BULLET = 2      # job keywords a bullet may carry beyond the master resume
MAX_ADDED_BULLETS_PER_ROLE = 2       # bullets a role may gain over the master resume
ROLE_BULLET_CAPS = (7, 6, 5, 4)      # most recent role first; older roles use the last value
MIN_BULLETS_PER_ROLE = 2
MAX_TOTAL_BULLETS = 22
MAX_PROSE_WORDS = 800                # summary + bullets; about two pages with skills and education
MAX_SKILLS = 40
MAX_NUMBERS_PER_BULLET = 2
MAX_NEW_NUMERIC_CLAIMS = 3        # invented metrics are the easiest bluff to catch in an interview
MAX_THEMES = 6
MAX_SUMMARY_KEYWORDS = 5          # job keywords in the summary; more reads as a tool list
MAX_FORCED_CONCEPTS = 2           # job practices the master never names that must still appear verbatim


# ── Keyword tiers: must-have vs nice-to-have ──────────────────────────────────
_NICE_MARKERS = re.compile(
    r"\b(nice[- ]to[- ]have|a plus|is a plus|are a plus|bonus|preferred|preferably|ideally|"
    r"familiarity|exposure to|desirable|optional|good to have|not required|would be great)\b", re.I)
_NICE_HEADING = re.compile(r"\b(nice[- ]to[- ]haves?|preferred|bonus|plus|desirable|good to haves?)\b", re.I)
_REQ_HEADING = re.compile(r"\b(requirements?|required|qualifications|must[- ]have|what you('ll| will) (do|bring|need)|"
                          r"responsibilities|you will|you have|about you|skills)\b", re.I)


def _jd_lines(jd_text: str) -> list[tuple[str, bool]]:
    """Split the JD into sentences tagged with whether they sit in a nice-to-have section."""
    out, in_nice = [], False
    for raw in re.split(r"\n+", jd_text or ""):
        line = raw.strip()
        if not line:
            continue
        is_heading = len(line) <= 70 and (line.endswith(":") or len(line.split()) <= 6)
        if is_heading and _NICE_HEADING.search(line):
            in_nice = True
        elif is_heading and _REQ_HEADING.search(line):
            in_nice = False
        for sent in re.split(r"(?<=[.!?;])\s+", line):
            if sent.strip():
                out.append((sent.strip(), in_nice))
    return out


# A sentence that offers choices: "a BI tool (Metabase, Hex, Looker or Tableau)",
# "Epic or Cerner", "Airbyte or another tool (ex: Airflow)". The job needs ONE of them.
_EXAMPLE_MARKER = re.compile(r"\b(?:e\.g\.|ex:|for example|such as|including)|\(\s*(?:e\.g|ex)\b", re.I)
_ALTERNATIVES = re.compile(r"\b(?:or|ex:|e\.g\.|such as|like|similar|another|any of|one of)\b|/", re.I)


def keyword_alternative_groups(keywords: Iterable[Any], jd_text: str) -> list[list[str]]:
    """Groups of job keywords the JD lists as interchangeable choices."""
    kws = [str(k).strip() for k in keywords or [] if str(k).strip()]
    groups: list[list[str]] = []
    for sent, _ in _jd_lines(jd_text):
        if not _ALTERNATIVES.search(sent):
            continue
        hits = [k for k in kws if keyword_present(k, sent)]
        # Keywords nested in another hit ("dbt" inside "dbt Semantic Layer") are not choices.
        hits = [k for k in hits if not any(k != o and keyword_present(k, o) for o in hits)]
        if len(hits) < 2:
            continue
        # Only keywords joined by the choice words count, not every tool in the sentence.
        hits.sort(key=lambda k: sent.lower().find(k.lower()))
        joined = [hits[0]]
        for prev, cur in zip(hits, hits[1:]):
            a, b = sent.lower().find(prev.lower()) + len(prev), sent.lower().find(cur.lower())
            gap = sent[a:b] if 0 <= a <= b else ""
            if len(gap) <= 40 and (re.fullmatch(r"[\s,;/()]*", gap) or _ALTERNATIVES.search(gap)):
                joined.append(cur)
            else:
                if len(joined) > 1:
                    groups.append(joined)
                joined = [cur]
        if len(joined) > 1:
            groups.append(joined)
    return groups


def split_keyword_tiers(keywords: Iterable[Any], jd_text: str, master_text: str = "",
                        confirmed_text: str = "") -> dict[str, list[str]]:
    """Tiers for the resume, plus what the candidate can honestly claim.

    must_have / nice_to_have: see _split_required. Then, when the candidate's
    history is known (master resume plus any experience they typed for this
    run), job TOOLS they have never shown move out of must_have: they go in
    Skills (ATS scanners read it) but never into a bullet or the summary, where
    a recruiter reads them as padding and an interviewer will probe them.
    Concepts ("data modeling", "stakeholder management") are re-wordings of real
    work, not new claims, but forcing every one of them verbatim into bullets is
    what makes a resume read as written for a bot ("established CI pipelines,
    metric governance and clear documentation"). So only the
    MAX_FORCED_CONCEPTS concepts the job stresses most stay must-have; the other
    unshown concepts go to `show_in_work`: used in the job's words only where a
    real bullet does that work, never forced and never listed in Skills.
    Credentials the candidate does not list (PMP, RN licence) are never added.

    Extra keys: unconfirmed_tools (all job tools they have not shown),
    skills_only (the required ones among them), unheld_credentials, show_in_work."""
    tiers = _split_required(keywords, jd_text, master_text)
    evidence = "\n".join(t for t in (master_text, confirmed_text) if t)
    tiers.update({"unconfirmed_tools": [], "skills_only": [], "unheld_credentials": [], "show_in_work": []})
    if not evidence.strip():
        return tiers
    unshown_concepts = []
    for k in tiers["must_have"] + tiers["nice_to_have"]:
        if keyword_present(k, evidence, allow_aliases=True):
            continue
        if is_credential_keyword(k):
            tiers["unheld_credentials"].append(k)
        elif is_tool_keyword(k):
            tiers["unconfirmed_tools"].append(k)
        else:
            unshown_concepts.append(k)
    held_back = set(tiers["unheld_credentials"])
    tiers["skills_only"] = [k for k in tiers["must_have"] if k in tiers["unconfirmed_tools"]]
    must_concepts = [k for k in tiers["must_have"] if k in unshown_concepts]
    if len(must_concepts) > MAX_FORCED_CONCEPTS:
        stress = {k: sum(1 for s, nice in _jd_lines(jd_text) if not nice and keyword_present(k, s)) for k in must_concepts}
        ranked = sorted(must_concepts, key=lambda k: (-stress[k], must_concepts.index(k)))
        tiers["show_in_work"] = ranked[MAX_FORCED_CONCEPTS:]
    soft = set(tiers["show_in_work"]) | {k for k in tiers["nice_to_have"] if k in unshown_concepts}
    tiers["show_in_work"] = [k for k in tiers["must_have"] + tiers["nice_to_have"] if k in soft]
    tiers["must_have"] = [k for k in tiers["must_have"]
                          if k not in held_back and k not in tiers["skills_only"] and k not in soft]
    tiers["nice_to_have"] = [k for k in tiers["nice_to_have"] if k not in held_back and k not in soft] + tiers["skills_only"]
    return tiers


# Words that make a keyword a practice or area of work rather than a product.
_CONCEPT_WORDS = re.compile(
    r"\b(?:management|manage|modell?ing|models?|analysis|analytics|design|development|testing|tests?|communication|"
    r"leadership|strategy|planning|engineering|architecture|governance|quality|reporting|optimi[sz]ation|"
    r"collaboration|documentation|operations|support|security|compliance|research|mentoring|automation|integration|"
    r"pipelines?|warehousing|visuali[sz]ation|storytelling|forecasting|budgeting|stakeholders?|agile|scrum|kanban|"
    r"learning|science|intelligence|statistics|care|sales|marketing|accounting|auditing|onboarding|training|"
    r"troubleshooting|monitoring|observability|lineage|cataloging|ingestion|transformation|processing|mining|"
    r"methodolog\w*|practices?|principles|skills|experience|problem[- ]solving|ownership|cross[- ]functional)\b", re.I)
# Acronyms naming a kind of work or system, not a product someone could not have used.
_GENERIC_ACRONYMS = {"iac", "infrastructure as code", "etl", "elt", "ci/cd", "cicd", "ci", "cd", "api", "apis", "rest", "kpi", "kpis", "sla", "slas", "ehr", "emr",
                     "crm", "erp", "bi", "qa", "ux", "ui", "saas", "b2b", "b2c", "okr", "okrs", "ml", "ai", "nlp",
                     "oop", "sdlc", "mvp", "roi", "p&l", "seo", "sem", "hris", "ats", "pos", "olap", "oltp", "cdc"}
# Products usually written in lowercase, which the capital-letter test would miss.
_LOWERCASE_TOOLS = {"dbt", "pandas", "numpy", "pytorch", "tensorflow", "scikit-learn", "sklearn", "spark", "pyspark",
                    "kafka", "airflow", "docker", "kubernetes", "terraform", "git", "jira", "excel", "tableau",
                    "snowflake", "bigquery", "redshift", "postgres", "postgresql", "mysql", "mongodb", "redis",
                    "react", "vue", "angular", "node", "node.js", "django", "flask", "fastapi", "keras", "matplotlib",
                    "airbyte", "fivetran", "dagster", "prefect", "looker", "metabase", "hex", "sigma", "databricks",
                    "salesforce", "hubspot", "quickbooks", "sap", "workday", "netsuite", "figma", "jenkins", "ansible"}
_CREDENTIAL = re.compile(
    r"\b(?:certifi\w*|certified|licen[cs]\w*|accredit\w*|board[- ]certified|PMP|CAPM|CPA|CFA|CMA|CIA|CISSP|CISA|CISM|"
    r"CEH|OSCP|CCNA|CCNP|CCIE|CompTIA|Security\+|Network\+|A\+|SHRM-?C?P?|PHR|SPHR|RN|LPN|BSN|NP|BLS|ACLS|PALS|"
    r"NREMT|CDL|Six Sigma|Lean Six Sigma|CSM|PSM|SAFe|ITIL|PE license|Series \d+)(?![\w+])", re.I)


def is_credential_keyword(keyword: str) -> bool:
    """A certification or licence: never claimed unless the candidate lists it."""
    k = str(keyword or "").strip()
    # The short acronyms are only credentials in capitals ("RN", not "rn" inside a word).
    m = _CREDENTIAL.search(k)
    return bool(m) and (len(m.group(0)) > 3 or m.group(0).isupper() or not m.group(0).isalpha())


def is_tool_keyword(keyword: str) -> bool:
    """A named product, platform, language or system (Snowflake, Epic, Python,
    Salesforce) as opposed to a practice ("data modeling", "patient care")."""
    k = str(keyword or "").strip()
    low = k.lower()
    if not k or low in _GENERIC_ACRONYMS:
        return False
    if low in _LOWERCASE_TOOLS or low in _SYN_INDEX and not _CONCEPT_WORDS.search(k):
        return True
    if _CONCEPT_WORDS.search(k):
        # A practice is named by its head (last) word: "data modeling", "Stakeholder
        # Management". A capitalised name whose head is not a practice word is a
        # product or protocol even if it contains one ("Model Context Protocol
        # servers"), and claiming it needs evidence like any tool.
        words = re.findall(r"[A-Za-z][\w+#.-]*", k)
        if not (re.search(r"[A-Z]", k) and len(words) >= 2 and not _CONCEPT_WORDS.fullmatch(words[-1])):
            return False
    return bool(re.search(r"[A-Z]|\d|[+#]|\w\.\w", k))


def _split_required(keywords: Iterable[Any], jd_text: str, master_text: str = "") -> dict[str, list[str]]:
    """must_have: the JD asks for it in at least one sentence outside a nice-to-have
    section without softening words. nice_to_have: every mention is softened
    ("a plus", "preferred", "familiarity with") or sits under a Nice-to-have heading.

    When the JD offers choices ("Looker or Tableau"), only ONE of them is a
    must-have: the one the candidate already has, else the one the JD stresses
    most. The others are nice-to-have (Skills is enough), so the resume never
    claims every alternative at once."""
    lines = _jd_lines(jd_text)
    # Lines before the first job-section heading describe the company ("we pull
    # data from HubSpot"): context, not a requirement, when such headings exist.
    intro = set()
    raw_lines = [l.strip() for l in (jd_text or "").splitlines() if l.strip()]
    first_job = next((i for i, l in enumerate(raw_lines)
                      if len(l) <= 70 and (_REQ_HEADING.search(l) or _JOB_HEADING.search(l))), None)
    if first_job:
        for l in raw_lines[:first_job]:
            intro.update(s.strip() for s in re.split(r"(?<=[.!?;])\s+", l) if s.strip())

    def soft(sentence: str, in_nice: bool, kw: str) -> bool:
        if in_nice or _NICE_MARKERS.search(sentence) or sentence in intro:
            return True
        # Named only as an example of a category: "ELT tools (e.g., Fivetran, Airbyte)".
        ex = _EXAMPLE_MARKER.search(sentence)
        pos = sentence.lower().find(kw.lower())
        return bool(ex) and pos > ex.start()

    must, nice = [], []
    for kw in dict.fromkeys(str(k).strip() for k in keywords or [] if str(k).strip()):
        mentions = [(s, n) for s, n in lines if keyword_present(kw, s)]
        if mentions and all(soft(s, n, kw) for s, n in mentions):
            nice.append(kw)
        else:
            must.append(kw)
    for group in keyword_alternative_groups(must + nice, jd_text):
        in_must = [k for k in group if k in must]
        if len(in_must) < 2:
            continue
        owned = [k for k in in_must if master_text and keyword_present(k, master_text, allow_aliases=True)]
        keep = owned[0] if owned else max(
            in_must, key=lambda k: (sum(1 for s, n in lines if keyword_present(k, s) and not n), -in_must.index(k)))
        for k in in_must:
            if k != keep:
                must.remove(k)
                nice.append(k)
    return {"must_have": must, "nice_to_have": nice}


# ── Core role themes ──────────────────────────────────────────────────────────
# (name, what the JD says, evidence a resume shows it)
THEMES = [
    ("End-to-end ownership",
     r"end[- ]to[- ]end|\bown(?:s|ing|ership)?\b[^.]{0,40}\b(?:features?|products?|services?|systems?|roadmap)|from (?:design|concept|idea) to (?:production|launch|deployment)",
     r"end[- ]to[- ]end|\bowned\b|\bownership\b|from (?:design|scratch|concept) (?:to|through)|took [^.]{0,40} (?:to|into) production"),
    ("Mentoring and technical leadership",
     r"mentor|coach|technical leadership|tech lead|lead (?:a |the )?team|guide (?:junior|other) engineers|grow (?:the )?team",
     r"mentor|coached|\bled (?:a |the )?(?:team|squad|group)|tech lead|onboarded|trained \d+|guided \d*\s*(?:junior|engineers)"),
    ("Working with product and cross-functional teams",
     r"cross[- ]functional|product (?:managers?|teams?|partners?|owners?)|partner with (?:product|design|business|stakeholders)|collaborat\w* (?:closely )?with (?:product|design|business|stakeholders|data scientists)",
     r"cross[- ]functional|product (?:managers?|teams?|owners?)|with (?:product|design|business|stakeholders|data scientists|analysts)|partnered with|stakeholders?"),
    ("System design and architecture",
     r"architect|system design|design (?:scalable|distributed|resilient)|distributed systems|technical design",
     r"architecture|distributed|system design|\bdesigned\b[^.]{0,60}\b(?:system|platform|service|pipeline|schema|api)s?\b"),
    ("Reliability and production operations",
     r"on[- ]call|reliabilit|observability|monitoring|incident|\bslas?\b|\bslos?\b|uptime|production support",
     r"on[- ]call|incident|monitor|alert|uptime|\bslas?\b|\bslos?\b|observab|reliab|recovery"),
    ("Performance and scale",
     r"scal(?:e|able|ability|ing)\b|performance|latency|high[- ]throughput|large[- ]scale|millions of",
     r"scal(?:e|ed|able|ing)|latency|throughput|faster|performance|\d+(?:\.\d+)?\s*(?:[mkb]|million|billion|tb|gb|pb)\b"),
    ("Data quality and governance",
     r"data quality|governance|lineage|data contracts?|data validation|master data",
     r"data quality|governance|lineage|contracts?|validat|reconcil|tests? (?:on|for) (?:data|pipelines)"),
    ("Security and compliance",
     r"security|compliance|hipaa|soc ?2|gdpr|\bpii\b|\bphi\b|access control|privacy",
     r"security|compliance|hipaa|soc ?2|gdpr|\bpii\b|\bphi\b|access control|encrypt|privacy|audit"),
    ("Shipping user-facing product",
     r"user[- ]facing|customer[- ]facing|product features|front[- ]end|user experience|\bux\b",
     r"user[- ]facing|customer|front[- ]end|\bui\b|\busers?\b|features?\b|dashboards?"),
    ("Putting AI/ML into production",
     r"(?:llm|ai|ml|genai|generative ai|machine learning)[- ]powered|deploy\w* (?:ml|models?|llms?)|mlops|model (?:serving|deployment|evaluation|monitoring)|llm evaluation",
     r"\bmodels?\b|\bllms?\b|inference|evaluation|mlops|deployed[^.]{0,40}model|rag\b|retrieval"),
    # Themes for non-engineering roles, so the same pipeline serves any profession.
    ("Customer, client or patient outcomes",
     r"\b(?:customer|client|patient|guest|student)s?\b (?:relationships?|satisfaction|success|experience|care|outcomes|retention)|account management",
     r"\b(?:customers?|clients?|patients?|guests?|students?|accounts?)\b|retention|satisfaction|\bnps\b|\bcsat\b"),
    ("Revenue and growth",
     r"\brevenue\b|\bquotas?\b|sales targets?|business development|new business|grow (?:the )?(?:book|pipeline|territory|accounts)",
     r"revenue|\$\d|quota|\bsales\b|\bgrew\b|pipeline|\bdeals?\b|bookings|territory"),
    ("Process improvement and efficiency",
     r"process improvement|continuous improvement|\blean\b|six sigma|improve (?:processes|workflows|efficiency)|operational efficiency",
     r"\breduced\b|\bcut\b|faster|efficien|streamlin|process|saved|automat"),
    ("Budget and financial management",
     r"\bbudgets?\b|cost control|\bp&l\b|forecasting|financial (?:planning|reporting)",
     r"budget|\$\d|\bcosts?\b|p&l|forecast|savings?"),
    ("Testing and engineering quality",
     r"code reviews?|testing|test[- ]driven|unit tests|engineering best practices|code quality",
     r"code reviews?|\btests?\b|testing|ci/cd|reviewed|test coverage"),
]


def extract_core_themes(jd_text: str, limit: int = MAX_THEMES, company: str = "") -> list[str]:
    """3-6 main responsibilities of the job, ranked by how often the JD stresses them.
    Read from the job content only (no company name, benefits or legal text)."""
    text = jd_core_text(jd_text or "", company)
    scored = []
    for i, (name, jd_pat, _) in enumerate(THEMES):
        hits = len(re.findall(jd_pat, text, re.I))
        if hits:
            scored.append((-hits, i, name))
    scored.sort()
    return [name for _, _, name in scored[:limit]]


def theme_evidence_text(resume: dict) -> str:
    """Summary + bullets of the two most recent roles: where a recruiter looks first."""
    parts = [str(resume.get("summary") or "")]
    for e in [e for e in (resume.get("experience") or []) if isinstance(e, dict)][:2]:
        parts += [str(b) for b in (e.get("bullets") or [])]
    return "\n".join(parts)


def unsupported_themes(master: dict, themes: list[str], confirmed_text: str = "") -> list[str]:
    """Themes nothing in the candidate's history shows (e.g. mentoring for someone
    who never mentored). The pipeline must not write these in; only the candidate
    can say whether they did that work."""
    if not master:
        return []
    text = "\n".join([resume_json_text(master), confirmed_text or ""])
    patterns = {name: ev for name, _, ev in THEMES}
    return [t for t in themes if t in patterns and not re.search(patterns[t], text, re.I)]


def missing_themes(resume: dict, themes: list[str]) -> list[str]:
    text = theme_evidence_text(resume)
    patterns = {name: ev for name, _, ev in THEMES}
    return [t for t in themes if t in patterns and not re.search(patterns[t], text, re.I)]


# ── Numbers and new claims ────────────────────────────────────────────────────
_NUMBER = re.compile(r"\$?\d[\d,]*(?:\.\d+)?\s*(?:%|percent|x\b|[kKmMbB]\b|\+)?")


def _numbers_in(text: str) -> list[str]:
    out = []
    for m in _NUMBER.finditer(text or ""):
        token = m.group(0).strip()
        digits = re.sub(r"[^\d.]", "", token).strip(".")
        # Years (2019) and single digits in dates or versions are not claims.
        if not digits or re.fullmatch(r"(19|20)\d{2}", digits):
            continue
        out.append(token)
    return out


def _norm_number(token: str) -> str:
    return re.sub(r"[^\d.]", "", token).strip(".").lstrip("0") or "0"


def new_claims(master: dict, final: dict) -> list[dict]:
    """Bullets stating numbers (metrics, team size, scale) the master resume never shows."""
    master_numbers = {_norm_number(t) for t in _numbers_in(resume_json_text(master or {}))}
    claims = []
    summary = str(final.get("summary") or "")
    s_nums = [t for t in _numbers_in(summary) if _norm_number(t) not in master_numbers]
    if s_nums:
        claims.append({"company": "Summary", "numbers": s_nums, "bullet": summary})
    for e in final.get("experience") or []:
        if not isinstance(e, dict):
            continue
        for b in e.get("bullets") or []:
            nums = [t for t in _numbers_in(str(b)) if _norm_number(t) not in master_numbers]
            if nums:
                claims.append({"company": e.get("company", ""), "numbers": nums, "bullet": str(b)})
    return claims


_RANGE = re.compile(r"(\d[\d,]*)\s*[-–]\s*(\d[\d,]*)")


def bullets_with_too_many_numbers(final: dict) -> list[str]:
    # A range like "20-40" is one figure, not two.
    return [str(b) for e in (final.get("experience") or []) if isinstance(e, dict)
            for b in (e.get("bullets") or []) if len(_numbers_in(_RANGE.sub(r"\1", str(b)))) > MAX_NUMBERS_PER_BULLET]


# ── Keyword stuffing ─────────────────────────────────────────────────────────
def stuffed_bullets(master: dict, final: dict, keywords: list[str]) -> list[dict]:
    """Bullets carrying more than MAX_NEW_KEYWORDS_PER_BULLET job keywords that the
    master resume never showed (the cram-everything-into-one-bullet pattern)."""
    master_text = resume_json_text(master or {})
    new_kws = [k for k in keywords if not keyword_present(k, master_text, allow_aliases=True)]
    out = []
    for e in final.get("experience") or []:
        if not isinstance(e, dict):
            continue
        for b in e.get("bullets") or []:
            hits = [k for k in new_kws if keyword_present(k, str(b))]
            if len(hits) > MAX_NEW_KEYWORDS_PER_BULLET:
                out.append({"company": e.get("company", ""), "keywords": hits, "bullet": str(b)})
    return out


# ── Skills de-duplication ─────────────────────────────────────────────────────
# True synonyms only (PySpark and Spark are different skills, so they are not merged).
_SKILL_SYNONYMS = [
    ["postgresql", "postgres"], ["amazon web services", "aws"], ["google cloud platform", "gcp", "google cloud"],
    ["microsoft azure", "azure"], ["kubernetes", "k8s"], ["javascript", "js"], ["typescript", "ts"],
    ["ci/cd", "cicd", "ci cd", "continuous integration/continuous delivery", "continuous integration and continuous delivery"],
    ["node.js", "nodejs", "node js", "node"], ["react", "react.js", "reactjs"], ["vue", "vue.js", "vuejs"],
    ["next.js", "nextjs"], ["machine learning", "ml"], ["artificial intelligence", "ai"],
    ["large language models", "large language model", "llm", "llms"], ["natural language processing", "nlp"],
    ["rest api", "rest apis", "restful api", "restful apis", "rest"], ["etl", "extract, transform, load"],
    ["apache airflow", "airflow"], ["apache kafka", "kafka"], ["apache spark", "spark"],
    ["infrastructure as code", "iac"], ["github actions", "gh actions"], ["microsoft sql server", "sql server", "mssql"],
    ["power bi", "powerbi"], ["scikit-learn", "sklearn", "scikit learn"], ["tensorflow", "tf"],
    ["retrieval-augmented generation", "retrieval augmented generation", "rag"], ["mongodb", "mongo"],
    ["elasticsearch", "elastic search"], ["amazon s3", "aws s3", "s3"], ["aws lambda", "lambda"],
]
_SYN_INDEX = {term: group[0] for group in _SKILL_SYNONYMS for term in group}


def _skill_base(text: str) -> str:
    t = re.sub(r"\s*/\s*", "/", (text or "").strip().lower())
    t = re.sub(r"\s+", " ", t).strip(" .,;")
    if t.startswith("apache ") and t[7:] in _SYN_INDEX:
        t = t[7:]
    if t in _SYN_INDEX:
        return _SYN_INDEX[t]
    # Plural tolerance: "rest apis" ~ "rest api", "data pipelines" ~ "data pipeline".
    if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
        singular = t[:-1]
        return _SYN_INDEX.get(singular, singular)
    return t


def skill_keys(skill: str) -> set[str]:
    """Canonical keys for a skill; "Amazon Web Services (AWS)" yields both names' keys."""
    s = str(skill or "")
    keys = {_skill_base(s)}
    m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", s)
    if m:
        keys |= {_skill_base(m.group(1)), _skill_base(m.group(2))}
    return {k for k in keys if k}


def duplicate_skills(skills: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    key_to_group: dict[str, int] = {}
    for s in skills or []:
        ks = skill_keys(s)
        idx = next((key_to_group[k] for k in ks if k in key_to_group), None)
        if idx is None:
            groups.append([s])
            idx = len(groups) - 1
        else:
            groups[idx].append(s)
        for k in ks:
            key_to_group[k] = idx
    return [g for g in groups if len(g) > 1]


def dedupe_skills(skills: list[str], jd_text: str = "", keep_first: Optional[list[str]] = None) -> list[str]:
    """Merge near-duplicates (PostgreSQL/Postgres, AWS/Amazon Web Services, CI/CD/CI/ CD).
    The kept spelling is the one the job description uses literally, otherwise the first seen."""
    order: list[list[str]] = []
    key_to_group: dict[str, int] = {}
    for s in skills or []:
        s = str(s).strip()
        if not s:
            continue
        ks = skill_keys(s)
        idx = next((key_to_group[k] for k in ks if k in key_to_group), None)
        if idx is None:
            order.append([s])
            idx = len(order) - 1
        else:
            order[idx].append(s)
        for k in ks:
            key_to_group[k] = idx
    out = []
    for group in order:
        in_jd = [s for s in group if jd_text and keyword_present(s, jd_text)]
        out.append(in_jd[0] if in_jd else group[0])
    return out


def cap_skills(skills: list[str], keywords: list[str], prose: str, limit: int = MAX_SKILLS,
               master: Optional[dict] = None, protected: Optional[list[str]] = None,
               extra_choices: Optional[Iterable[str]] = None) -> list[str]:
    """Keep the Skills list readable and believable, and tailored. Always kept: job
    keywords the candidate's work backs, and `protected` required job tools the ATS
    scan must find. Then the posting's other tools (cap_unevidenced_skills has
    already limited the unbacked ones to a few), and only then the candidate's own
    skills this job does not ask for: those are what a tailored Skills section
    trims first (a 40-item master list otherwise crowded out the job's tools).
    `extra_choices` are the other options of a list the resume already meets ("Hex,
    Looker, or Tableau" with Hex listed): unbacked, they rank below the candidate's
    own skills, since listing every option is padding."""
    if len(skills) <= limit:
        return skills
    master_keys = {k for s in ((master or {}).get("skills") or []) for k in skill_keys(str(s))}
    prot = set(protected or [])
    extra = {str(k).lower() for k in (extra_choices or [])}

    def rank(s: str) -> int:
        is_kw = any(skill_keys(s) & skill_keys(k) or keyword_present(k, s) for k in keywords)
        backed = keyword_present(s, prose) or bool(skill_keys(s) & master_keys) or (not master and is_kw)
        if is_kw and backed:
            return 0
        if s in prot:
            return 1
        if is_kw and s.lower() in extra and not backed:
            return 4
        return 2 if is_kw else (3 if backed else 4)

    ranks = [rank(s) for s in skills]
    must_keep = {i for i, r in enumerate(ranks) if r <= 1}
    rest = sorted((i for i in range(len(skills)) if i not in must_keep), key=lambda i: (ranks[i], i))
    keep = must_keep | set(rest[:max(0, limit - len(must_keep))])
    return [s for i, s in enumerate(skills) if i in keep]


# ── Bullet caps and trimming ──────────────────────────────────────────────────
def role_cap(index: int, master_count: int) -> int:
    by_position = ROLE_BULLET_CAPS[min(index, len(ROLE_BULLET_CAPS) - 1)]
    return max(MIN_BULLETS_PER_ROLE, min(by_position, master_count + MAX_ADDED_BULLETS_PER_ROLE))


def prose_word_count(resume: dict) -> int:
    parts = [str(resume.get("summary") or "")]
    for e in resume.get("experience") or []:
        if isinstance(e, dict):
            parts += [str(b) for b in (e.get("bullets") or [])]
    return len(" ".join(parts).split())


def _bullet_relevance(bullet: str, must: list[str], nice: list[str], theme_patterns: list[str],
                      master_bullets: Optional[list[str]] = None) -> int:
    score = 3 * sum(1 for k in must if keyword_present(k, bullet))
    # The candidate's own work, rewritten, outranks a generic keyword bullet:
    # it is what makes the resume believable and what they can talk about.
    if master_bullets:
        g = bullet_grounding(bullet, master_bullets)
        score += 6 if g >= 0.4 else (3 if g >= GROUNDING_MIN else -3)
    score += sum(1 for k in nice if keyword_present(k, bullet))
    score += 2 * sum(1 for p in theme_patterns if re.search(p, bullet, re.I))
    score += 2 if _numbers_in(bullet) else 0  # measurable bullets are worth keeping
    return score


def trim_bullets(final: dict, master: dict, must: list[str], nice: list[str], themes: list[str]) -> tuple[dict, list[str]]:
    """Enforce per-role caps, the total-bullet cap and the length budget by dropping
    the bullets that matter least for this job. A bullet that is the only place a
    must-have keyword appears in prose is never dropped. Returns (resume, dropped)."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    roles = [e for e in (out.get("experience") or []) if isinstance(e, dict)]
    master_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)]
    theme_patterns = [ev for name, _, ev in THEMES if name in themes]
    dropped: list[str] = []

    def protected(role: dict, idx: int) -> bool:
        bullet = str(role["bullets"][idx])
        others = [str(out.get("summary") or "")]
        for e in roles:
            others += [str(b) for j, b in enumerate(e.get("bullets") or []) if not (e is role and j == idx)]
        other_text = "\n".join(others)
        if any(keyword_present(k, bullet) and not keyword_present(k, other_text) for k in must):
            return True
        # The only evidence of a core theme in the summary or the two most recent
        # roles (where the report looks for it) is kept too.
        role_pos = next(i for i, e in enumerate(roles) if e is role)
        if role_pos < 2 and theme_patterns:
            recent = [str(out.get("summary") or "")]
            for e in roles[:2]:
                recent += [str(b) for j, b in enumerate(e.get("bullets") or []) if not (e is role and j == idx)]
            recent_text = "\n".join(recent)
            if any(re.search(p, bullet, re.I) and not re.search(p, recent_text, re.I) for p in theme_patterns):
                return True
        return False

    def drop_one(role: dict, floor: int) -> bool:
        bl = role.get("bullets") or []
        if len(bl) <= floor:
            return False
        pos = next(i for i, e in enumerate(roles) if e is role)
        mb = [str(b) for b in (master_roles[pos].get("bullets") or [])] if pos < len(master_roles) else []
        ranked = sorted(range(len(bl)), key=lambda i: (_bullet_relevance(str(bl[i]), must, nice, theme_patterns, mb), -i))
        for i in ranked:
            if not protected(role, i):
                dropped.append(str(bl[i]))
                del bl[i]
                return True
        return False

    for i, role in enumerate(roles):
        mcount = len((master_roles[i].get("bullets") or [])) if i < len(master_roles) else len(role.get("bullets") or [])
        cap = role_cap(i, mcount)
        while len(role.get("bullets") or []) > cap and drop_one(role, cap):
            pass

    def total() -> int:
        return sum(len(e.get("bullets") or []) for e in roles)

    # Total cap and length budget: trim from the oldest roles first.
    while total() > MAX_TOTAL_BULLETS or prose_word_count(out) > MAX_PROSE_WORDS:
        if not any(drop_one(role, MIN_BULLETS_PER_ROLE) for role in reversed(roles)):
            break
    return out, dropped


# ── Summary bridge ────────────────────────────────────────────────────────────
_TITLE_STOP = {"senior", "junior", "lead", "staff", "principal", "sr", "jr", "ii", "iii", "iv", "i",
               "engineer", "developer", "manager", "specialist", "the", "and", "for", "with", "remote"}


def summary_names_target(summary: str, role: str) -> bool:
    words = [w for w in re.findall(r"[a-z0-9+#.]+", (role or "").lower()) if w not in _TITLE_STOP and len(w) > 1]
    if not words:
        return True
    s = (summary or "").lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", s) for w in words)


# ── Human credibility: grounded rewrites, not invented or copied ones ─────────
# The tailored resume is a CONVERSION of the master resume toward the job: every
# bullet should still be recognisably the candidate's own work (their systems,
# data, domain and numbers) re-angled in the job's language. These checks catch
# the patterns recruiters read as bluffing: bullets with no root in the master,
# sentences lifted from the JD, vague "supported / participated" filler, the
# master's real numbers disappearing, and tense flipping inside one role.

# Sections of a posting that describe the employer, pay or legal policy rather
# than the job. Themes are read from the job content only, so a company called
# "Harbor Compliance" or an EEO paragraph does not become a "compliance" theme.
_BOILERPLATE_HEADING = re.compile(
    r"^\s*(accommodations?|compensation|salary|pay (?:range|transparency)|benefits|perks|what we offer|"
    r"equal (?:employment )?opportunity|eeo\b|notice regarding|privacy|disclaimer|legal|"
    r"about (?:us|the company|our company)|who we are|our (?:values|mission|story)|why (?:join|work)|"
    r"life at|working at|great place to work|the pay range)", re.I)
_JOB_HEADING = re.compile(
    r"^\s*(key )?(responsibilities|requirements|qualifications|what you('ll| will)|you will|you have|"
    r"skills|nice[- ]to[- ]haves?|preferred|must[- ]haves?|about (?:the|this) (?:role|job|team|position)|the role)", re.I)
_BOILERPLATE_LINE = re.compile(
    r"equal opportunity employer|discriminat|reasonable accommodation|salary range|base salary|401\(k\)|"
    r"pay transparency|protected (?:by law|veteran)|background check|e-verify|opt out", re.I)


def jd_core_text(jd_text: str, company: str = "") -> str:
    """The job content of a posting: boilerplate sections and lines dropped, and
    the company's own name removed (its words are not job requirements)."""
    out, skipping = [], False
    for raw in (jd_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        short = len(line) <= 70
        if short and _BOILERPLATE_HEADING.search(line):
            skipping = True
            continue
        if short and _JOB_HEADING.search(line):
            skipping = False
        if skipping or _BOILERPLATE_LINE.search(line):
            continue
        out.append(line)
    text = "\n".join(out)
    name = (company or "").strip()
    if len(name) > 2:
        text = re.sub(re.escape(name), " ", text, flags=re.I)
    return text


_STOP = set("""a an the and or of to in on for with by at from into over across via as is are was were be been
this that these those it its their our your his her them they we you i using used use while within per than then
so such also more most both each all any new data""".split())


def _content_words(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9][a-z0-9+#./-]*", (text or "").lower())
    out = set()
    for w in words:
        w = w.strip("./-")
        if len(w) < 3 or w in _STOP or re.fullmatch(r"[\d.,%+-]+", w):
            continue
        # crude stem so "pipelines"/"pipeline" and "monitored"/"monitor" meet
        for suf in ("ings", "ing", "ies", "ed", "es", "s"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def bullet_grounding(bullet: str, master_bullets: list[str]) -> float:
    """Share of a bullet's content words found in the most similar master bullet
    of the same role (1.0 = a light rewrite, ~0 = nothing of the original left)."""
    words = _content_words(bullet)
    if not words or not master_bullets:
        return 0.0
    best = max(len(words & _content_words(m)) / len(words) for m in master_bullets)
    return round(best, 2)


GROUNDING_MIN = 0.2   # below this a bullet has no visible root in the master role


def _role_pairs(master: dict, final: dict):
    m_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)]
    f_roles = [e for e in (final.get("experience") or []) if isinstance(e, dict)]
    for i, e in enumerate(f_roles):
        m = m_roles[i] if i < len(m_roles) else {}
        yield e, [str(b) for b in (m.get("bullets") or [])]


def ungrounded_bullets(master: dict, final: dict) -> list[dict]:
    """Bullets that keep nothing of the candidate's real work in that role: no
    shared systems/data/domain words and none of the master's numbers."""
    out = []
    for e, mb in _role_pairs(master or {}, final):
        if not mb:
            continue
        m_nums = {_norm_number(t) for b in mb for t in _numbers_in(b)}
        for b in e.get("bullets") or []:
            b = str(b)
            if any(_norm_number(t) in m_nums for t in _numbers_in(b)):
                continue
            g = bullet_grounding(b, mb)
            if g < GROUNDING_MIN:
                out.append({"company": e.get("company", ""), "bullet": b, "grounding": g})
    return out


CARRIED_MIN = 0.5   # share of a master bullet's content words the tailored role must still show
RESTORED_MAX_WORDS = 28   # a restored bullet stays within the bullet word cap


def _master_units(bullet: str) -> list[str]:
    """A master bullet that packs several sentences is several pieces of evidence;
    each is checked (and restored) on its own."""
    parts = [p.strip() for p in re.split(r"(?<=[.;!?])\s+(?=[A-Z])", str(bullet).strip()) if p.strip()]
    return parts or [str(bullet).strip()]


def _carried(master_bullet: str, role_text_words: set[str], have_numbers: set[str]) -> bool:
    words = _content_words(master_bullet)
    if not words:
        return True
    nums = {_norm_number(t) for t in _numbers_in(master_bullet)}
    if nums and not nums <= have_numbers:
        return False
    return len(words & role_text_words) / len(words) >= CARRIED_MIN


_FACT_FRAME = re.compile(r'^At [^:]{1,80}: | \(result of: ".*"\)$')


def lost_confirmed_results(old: str, new: str, confirmed_text: str) -> list[str]:
    """Things the candidate confirmed that `old` says and `new` no longer does."""
    out = []
    for line in (confirmed_text or "").splitlines():
        fact = _FACT_FRAME.sub("", _FACT_FRAME.sub("", line.strip()))
        words = _content_words(fact)
        if not words or bullet_grounding(fact, [old]) < 0.6:
            continue
        gone = {_norm_number(t) for t in _numbers_in(fact)} & {_norm_number(t) for t in _numbers_in(old)}
        if bullet_grounding(fact, [new]) < 0.4 or gone - {_norm_number(t) for t in _numbers_in(new)}:
            out.append(fact)
    return out


def dropped_master_bullets(master: dict, final: dict) -> list[dict]:
    """Master bullets whose work no longer shows anywhere in the tailored role:
    the rewrite dropped real evidence (a system, a result, a number) instead of
    converting it. Recruiters judge on that evidence; keywords do not replace it."""
    out = []
    for e, mb in _role_pairs(master or {}, final):
        bl = [str(b) for b in (e.get("bullets") or [])]
        words = set().union(*[_content_words(b) for b in bl]) if bl else set()
        nums = {_norm_number(t) for b in bl for t in _numbers_in(b)}
        lost = [u for b in mb for u in _master_units(b) if not _carried(u, words, nums)]
        if lost:
            out.append({"company": e.get("company", ""), "bullets": lost})
    return out


def restore_dropped_master_bullets(final: dict, master: dict, must: list[str], nice: list[str],
                                   themes: list[str]) -> tuple[dict, list[str]]:
    """Put back the candidate's own bullets that a rewrite lost, most relevant to
    the job first, while the role has room under its bullet cap. They are real,
    so they are restored in the candidate's words."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    roles = [e for e in (out.get("experience") or []) if isinstance(e, dict)]
    m_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)] if master else []
    theme_patterns = [ev for name, _, ev in THEMES if name in (themes or [])]
    restored = 0
    for i, role in enumerate(roles):
        if i >= len(m_roles):
            break
        mb = [str(b).strip() for b in (m_roles[i].get("bullets") or []) if str(b).strip()]
        bl = role.setdefault("bullets", [])
        room = role_cap(i, len(mb)) - len(bl)
        if room <= 0:
            continue
        words = set().union(*[_content_words(str(b)) for b in bl]) if bl else set()
        nums = {_norm_number(t) for b in bl for t in _numbers_in(str(b))}
        lost = []
        for b in mb:
            units = [u for u in _master_units(b) if not _carried(u, words, nums)]
            units.sort(key=lambda u: -_bullet_relevance(u, must, nice, theme_patterns))
            kept, n = [], 0
            for u in units:   # the most relevant lost pieces of this bullet, within the word cap
                w = len(u.split())
                if kept and n + w > RESTORED_MAX_WORDS:
                    continue
                kept.append(u)
                n += w
            if kept:
                text = " ".join(u if u.endswith((".", "!", "?")) else u.rstrip(";") + "." for u in kept)
                lost.append(text)
        lost.sort(key=lambda b: -_bullet_relevance(b, must, nice, theme_patterns))
        for b in lost[:room]:
            bl.append(b)
            restored += 1
    notes = [f"Restored {restored} of your own bullet(s) the rewrite had dropped, so your real evidence "
             f"(systems, results, numbers) stays on the page."] if restored else []
    return out, notes


_YEARS = re.compile(r"\b(\d{1,2})\+?\s*(years?|yrs?)\b", re.I)


def restore_summary_years(final: dict, master: dict) -> tuple[dict, list[str]]:
    """Years of experience are a fixed fact: the summary states the number the
    master resume states (or, when it states none, never more than the dates)."""
    summary = str(final.get("summary") or "")
    m = _YEARS.search(summary)
    if not m or not master:
        return final, []
    stated = _YEARS.search(str(master.get("summary") or ""))
    real = int(stated.group(1)) if stated else None
    if real is None:
        dated = career_years(master)
        if dated is None or int(m.group(1)) <= dated + 1:
            return final, []
        real = dated
    if int(m.group(1)) == real:
        return final, []
    new = summary[:m.start(1)] + str(real) + summary[m.end(1):]
    return dict(final, summary=new), [f"The summary said {m.group(1)} years; your master resume says {real}. Corrected."]


def dropped_master_numbers(master: dict, final: dict) -> list[dict]:
    """Real numbers (scale, counts, results) a role had in the master resume that
    the tailored version of that role no longer shows anywhere."""
    out = []
    for e, mb in _role_pairs(master or {}, final):
        have = {_norm_number(t) for b in (e.get("bullets") or []) for t in _numbers_in(str(b))}
        have |= {_norm_number(t) for t in _numbers_in(str(final.get("summary") or ""))}
        lost = []
        for b in mb:
            for t in _numbers_in(b):
                if _norm_number(t) not in have and t not in lost:
                    lost.append(t)
        if lost:
            out.append({"company": e.get("company", ""), "numbers": lost,
                        "bullets": [b for b in mb if any(t in b for t in lost)]})
    return out


def copied_jd_phrases(final: dict, jd_text: str, master: Optional[dict] = None, n: int = 5) -> list[dict]:
    """Summary/bullets that reuse a run of n+ words straight from the job posting
    (and not from the candidate's own master resume). Recruiters notice their own
    posting read back to them."""
    def toks(t):
        return re.findall(r"[a-z0-9][a-z0-9+#/-]*", (t or "").lower())

    def grams(ws, k):
        return {" ".join(ws[i:i + k]) for i in range(len(ws) - k + 1)}

    jd_toks = toks(jd_text)
    if len(jd_toks) < n:
        return []
    own_toks = toks(resume_json_text(master or {})) if master else []
    items = [("Summary", str(final.get("summary") or ""))]
    for e in final.get("experience") or []:
        if isinstance(e, dict):
            items += [(e.get("company", ""), str(b)) for b in (e.get("bullets") or [])]
    out = []
    for where, text in items:
        ws = toks(text)
        # A verbatim run of n words, or two separate (n-1)-word runs: the second
        # catches lightly reworded copies ("organized into clear staging...").
        found = []
        for k, need in ((n, 1), (n - 1, 2)):
            hits = [g for g in grams(ws, k) if g in grams(jd_toks, k) and g not in grams(own_toks, k)
                    and sum(1 for w in g.split() if w not in _STOP) >= 3]
            if len(hits) >= need:
                found = hits
                break
        if found:
            out.append({"company": where, "bullet": text, "phrase": max(found, key=len)})
    return out


_VAGUE = [
    (re.compile(r"^(?:supported|assisted|helped|participated|contributed|involved)\b", re.I),
     "opens with a supporting-role verb; say what you built or owned"),
    (re.compile(r"\b(?:systems?|platforms?|tools?|technologies|solutions?) like\b", re.I),
     "names tools as examples ('systems like X') instead of what you did with them"),
    (re.compile(r"\b(?:such as|e\.g\.|familiarity with|exposure to|experience with)\b", re.I),
     "reads like the job posting, not like work you did"),
    (re.compile(r"\b(?:copilot|claude|chatgpt|gpt-?\d?|ai tools?)\b[^.]{0,70}\b(?:tasks|work|productivity|output|velocity|efficiency)\b", re.I),
     "AI-tool mention with no concrete use or result"),
    (re.compile(r"\b(?:various|multiple|several) (?:stakeholders|teams|tasks|projects)\b", re.I),
     "vague plural instead of who or what specifically"),
]


def vague_bullets(final: dict) -> list[dict]:
    out = []
    for e in final.get("experience") or []:
        if not isinstance(e, dict):
            continue
        for b in e.get("bullets") or []:
            for pat, why in _VAGUE:
                if pat.search(str(b)):
                    out.append({"company": e.get("company", ""), "bullet": str(b), "why": why})
                    break
    return out


# Tense: one tense per role. A role mixing "Apply…/Run…" with "Built…/Authored…"
# reads as pasted together. Mixed roles are normalised to past tense.
_IRREGULAR_PAST = {
    "build": "built", "run": "ran", "lead": "led", "write": "wrote", "make": "made", "drive": "drove",
    "cut": "cut", "set": "set", "grow": "grew", "take": "took", "keep": "kept", "hold": "held",
    "bring": "brought", "teach": "taught", "sell": "sold", "find": "found", "win": "won", "give": "gave",
    "send": "sent", "spend": "spent", "begin": "began", "rebuild": "rebuilt", "rewrite": "rewrote",
    "oversee": "oversaw", "undertake": "undertook", "split": "split", "put": "put",
}
_PRESENT_VERBS = set(_IRREGULAR_PAST) | set("""own apply implement tune share design develop deliver maintain manage
create migrate model monitor automate optimize optimise integrate partner collaborate support define document
ingest transform deploy architect engineer establish standardize standardise reduce improve increase scale
mentor review test validate secure govern orchestrate schedule configure enable provide produce analyze analyse
author ship launch triage resolve investigate refactor consolidate unify publish expose serve load extract
prototype evaluate plan coordinate translate train streamline handle guide track report""".split())
_PAST_IRREGULAR_SET = set(_IRREGULAR_PAST.values())
_DOUBLE_FINAL = {"plan", "ship", "scan", "map", "tag", "log", "drop", "stop", "step", "plug"}


def _past_of(verb: str) -> str:
    v = verb.lower()
    if v in _IRREGULAR_PAST:
        p = _IRREGULAR_PAST[v]
    elif v.endswith("e"):
        p = v + "d"
    elif re.search(r"[^aeiou]y$", v):
        p = v[:-1] + "ied"
    elif v in _DOUBLE_FINAL:
        p = v + v[-1] + "ed"
    else:
        p = v + "ed"
    return p[0].upper() + p[1:] if verb[:1].isupper() else p


def _opener_tense(sentence: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", sentence or "")
    if not m:
        return ""
    w = m.group(1).lower()
    if w in _PRESENT_VERBS:
        return "present"
    if w.endswith("ed") or w in _PAST_IRREGULAR_SET:
        return "past"
    return ""


def _sentences(bullet: str) -> list[str]:
    return re.split(r"(?<=[.;])\s+(?=[A-Z])", str(bullet or "").strip())


def mixed_tense_roles(final: dict) -> list[str]:
    out = []
    for e in final.get("experience") or []:
        if not isinstance(e, dict):
            continue
        tenses = {_opener_tense(s) for b in (e.get("bullets") or []) for s in _sentences(b)} - {""}
        if len(tenses) > 1:
            out.append(e.get("company", ""))
    return out


def normalize_tense(final: dict) -> dict:
    """Rewrite present-tense openers to past tense in any role that mixes tenses."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    mixed = set(mixed_tense_roles(out))
    for e in out.get("experience") or []:
        if not isinstance(e, dict) or e.get("company", "") not in mixed:
            continue
        fixed = []
        for b in e.get("bullets") or []:
            parts = []
            for s in _sentences(b):
                m = re.match(r"(\s*)([A-Za-z]+)(.*)", s, re.S)
                if m and _opener_tense(s) == "present":
                    s = m.group(1) + _past_of(m.group(2)) + m.group(3)
                parts.append(s)
            fixed.append(" ".join(parts))
        e["bullets"] = fixed
    return out


def summary_claims_unheld_title(summary: str, role: str, master: dict) -> str:
    """If the summary presents the candidate AS the target role (a title they have
    never held), return their real most-recent title; else "". Bridging is fine
    ("Data Engineer ... focused on analytics engineering"); claiming is not."""
    role_l = (role or "").strip().lower()
    titles = [str(e.get("title") or e.get("role") or "").strip() for e in (master.get("experience") or [])
              if isinstance(e, dict)]
    titles = [t for t in titles if t]
    if not role_l or not titles or any(role_l in t.lower() or t.lower() in role_l for t in titles):
        return ""
    opening = " ".join(re.findall(r"[A-Za-z][\w&/+-]*", summary or "")[:8]).lower()
    # Opening with a title they really hold ("Senior Data Engineer" for a "Lead Data
    # Engineer" job) is honest, even though the target's core words are in it.
    if any(t.lower() in opening for t in titles):
        return ""
    core = re.sub(r"^(senior|junior|lead|staff|principal|sr\.?|jr\.?)\s+", "", role_l)
    if core and core in opening:
        return titles[0]
    return ""


def restore_summary_title(final: dict, role: str, master: dict) -> tuple[dict, list[str]]:
    """A summary that opens as the target role ("Analytics Engineer with 8 years")
    claims a title the candidate never held: open with their real title instead,
    and keep the target as the bridge ("..., focused on analytics engineering")."""
    summary = str(final.get("summary") or "")
    real = summary_claims_unheld_title(summary, role, master) if master and role else ""
    if not real:
        return final, []
    core = re.sub(r"^(senior|junior|lead|staff|principal|sr\.?|jr\.?)\s+", "", role.strip(), flags=re.I)
    m = re.search(r"(?:(?:senior|junior|lead|staff|principal|sr\.?|jr\.?)\s+)?" + re.escape(core) + r"s?\b",
                  summary[:120], re.I)
    if not m:
        return final, []
    new = summary[:m.start()] + real + summary[m.end():]
    if not re.search(re.escape(core), new, re.I):
        field = core.lower()
        for a, b in (("engineer", "engineering"), ("developer", "development"), ("manager", "management"),
                     ("designer", "design"), ("scientist", "science"), ("analyst", "analysis")):
            if field.endswith(a):
                field = field[: -len(a)] + b
                break
        # The bridge goes at the end of the first sentence, where the title is.
        first = re.search(r"[.!?](?:\s|$)", new)
        cut = first.start() if first else len(new.rstrip(" ."))
        new = new[:cut] + f", focused on {field}" + new[cut:]
    out = dict(final, summary=new)
    return out, [f"The summary opened as '{m.group(0)}', a title you have not held; it now opens with your real "
                 f"title '{real}'."]


def swapped_tools(master: dict, final: dict, keywords: Optional[list[str]] = None) -> list[dict]:
    """A rewrite that keeps a master bullet's story but swaps its real tool for a
    different one ("dbt models in SQL" -> "models in Python"). That changes a fact
    the candidate will be asked about."""
    terms = list(dict.fromkeys([str(s).strip() for s in (master.get("skills") or []) if str(s).strip()]
                               + [str(k).strip() for k in (keywords or []) if str(k).strip()]))
    out = []
    for e, mb in _role_pairs(master or {}, final):
        for b in e.get("bullets") or []:
            b = str(b)
            best = max(mb, key=lambda m: len(_content_words(b) & _content_words(m)), default="")
            if not best or bullet_grounding(b, [best]) < 0.4:
                continue
            removed = [t for t in terms if keyword_present(t, best) and not keyword_present(t, b)]
            added = [t for t in terms if keyword_present(t, b) and not keyword_present(t, best)]
            # "Spark SQL" -> "SQL" is a shortening, not a swap.
            removed = [t for t in removed if not any(keyword_present(a, t) or keyword_present(t, a) for a in added)]
            if removed and added:
                out.append({"company": e.get("company", ""), "bullet": b, "master": best,
                            "removed": removed, "added": added})
    return out


# ── Polish, redundancy and padding ────────────────────────────────────────────
# Three red flags recruiters raise on tailored resumes that the checks above do
# not cover:
#   1. Artifacts: unfinished AI placeholders ("by X%", "[Tool]"), leaked
#      instructions, doubled words and broken punctuation left by an edit.
#   2. Redundancy: one job keyword repeated in bullet after bullet, the same
#      phrase reused across bullets, two bullets that say the same thing.
#   3. Padding: a Skills list of tools the resume never shows being used,
#      inflated self-description ("expert", "extensive"), more years than the
#      dates allow, and an old role suddenly carrying a stack of new tools.

MAX_KEYWORD_MENTIONS = 3            # summary/bullets one job keyword may appear in (unless the master does more)
MAX_UNEVIDENCED_SKILLS = 6          # Skills items not in the master resume and not used in any bullet
NEW_KEYWORDS_PER_ROLE = (6, 4, 3)   # new job keywords a role's bullets may carry; most recent first
NEAR_DUPLICATE = 0.6                # content-word overlap at which two bullets say the same thing

_PLACEHOLDER = re.compile(
    r"\[[^\]\n]{0,40}\]|\{[^}\n]{0,40}\}|<[A-Za-z_][^<>\n]{0,30}>"
    r"|\b(?:TBD|TBA|TODO|XX+|lorem ipsum)\b"
    r"|(?i:\b(?:insert|add) (?:a |the )?(?:metric|number|percentage|tool|company|name|result)\b|\bplaceholder\b)"
    r"|(?<![\w$.])[XNY]\s?(?:%|\+(?=\s)|x\b|[kKmM]\b)|\$\s?[XNY]\b"
    r"|\b(?:by|of|to|in|for|over|across|than|within|under|about|nearly|around|serving|managing)\s+[XNY]{1,2}\b(?![\w.%-])"
    r"|(?<![\w$.-])[XN]{1,2}\s+(?:hours?|days?|weeks?|months?|years?|minutes?|seconds?|ms|users?|clients?|customers?|"
    r"patients?|accounts?|teams?|projects?|records?|tickets?|people|engineers?|stores?|sites?|members?|students?)\b"
    r"|\?\?|…|\.{3}")
_PLACEHOLDER_CLAUSE = re.compile(
    r",?\s*\b(?:by|of|to|over|from|at|for|across|about|nearly|around|up to)\s+(?:~\s*)?"
    r"(?:\[[^\]]{0,30}\]\s?(?:%|percent|x\b)?|[XNY]{1,3}\s?(?:%|percent|x\b))(?=[\s,.;]|$)")
_LEAKED_META = re.compile(
    r"\b(?:as per|per|from|in) (?:the )?(?:JD|job description|job posting)\b|\b(?:the|this) JD\b|_keyword"
    r"|\((?:must[- ]have|nice[- ]to[- ]have|keyword)\)"
    r"|^\s*(?:Note|Keyword|Keywords|Bullet|Rewritten|Original|Summary)\s*:", re.I)
# Lowercase only, so "Plan A." or "Python 3 and Go." style endings are not flagged.
_DANGLING_END = re.compile(r"\b(?:and|or|with|to|for|of|using|by|the|a|an|via|while|including)\s*[.!]?\s*$")
_DOUBLE_USING = re.compile(r"\busing\b[^.;]{1,60}\busing\b", re.I)
_DOUBLED_WORD = re.compile(r"\b([A-Za-z]{2,})(\s+\1\b)+", re.I)
_DOUBLED_OK = {"that", "had", "very"}


def _placeholder_hits(text: str) -> list[str]:
    return [m.group(0) for m in _PLACEHOLDER.finditer(text or "")]


def _broken(text: str) -> bool:
    return bool(_placeholder_hits(text) or _LEAKED_META.search(text or ""))


def clean_text_artifacts(text: str) -> str:
    """Safe, meaning-preserving fixes for edit debris: markdown, doubled words,
    spaces before punctuation, doubled punctuation, empty brackets and
    placeholder metric clauses ("cut costs by X%" -> "cut costs")."""
    if not isinstance(text, str):
        return text
    t = text.replace("**", "").replace("__", "")
    t = re.sub(r"^\s*#+\s*", "", t)
    t = _PLACEHOLDER_CLAUSE.sub("", t)
    t = _DOUBLED_WORD.sub(lambda m: m.group(0) if m.group(1).lower() in _DOUBLED_OK else m.group(1), t)
    t = re.sub(r"\(\s*\)|\[\s*\]", "", t)
    t = re.sub(r"\s+([,.;:!?)])", r"\1", t)
    t = re.sub(r"\(\s+", "(", t)
    t = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", t)
    t = re.sub(r"[,;:]\s*([.!?])", r"\1", t)
    t = re.sub(r"(?<!\.)\.\s*\.(?!\.)", ".", t)
    # No case changes: "dbt", "iOS" and "npm" are spelled that way on purpose.
    return re.sub(r"\s{2,}", " ", t).strip()


def clean_resume_artifacts(final: dict) -> dict:
    """clean_text_artifacts over the summary, every bullet and every skill."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    if isinstance(out.get("summary"), str):
        out["summary"] = clean_text_artifacts(out["summary"])
    for e in out.get("experience") or []:
        if isinstance(e, dict) and isinstance(e.get("bullets"), list):
            e["bullets"] = [clean_text_artifacts(b) if isinstance(b, str) else b for b in e["bullets"]]
    if isinstance(out.get("skills"), list):
        out["skills"] = [clean_text_artifacts(s) if isinstance(s, str) else s for s in out["skills"]]
    return out


def _prose_units(final: dict) -> list[tuple[str, str]]:
    """(where, text) for the summary and every experience bullet."""
    units = []
    if str(final.get("summary") or "").strip():
        units.append(("Summary", str(final.get("summary"))))
    for e in final.get("experience") or []:
        if isinstance(e, dict):
            units += [(e.get("company", ""), str(b)) for b in (e.get("bullets") or [])]
    return units


def artifact_issues(final: dict) -> list[dict]:
    """Lines a recruiter would read as a broken AI edit: unfinished placeholders,
    leaked instructions, unbalanced brackets, a sentence that trails off, a tool
    list glued on with a second "using", or debris clean_text_artifacts fixes."""
    out = []
    items = _prose_units(final) + [("Skills", str(s)) for s in (final.get("skills") or [])]
    for where, text in items:
        why = ""
        ph = _placeholder_hits(text)
        prose = where != "Skills"
        if ph:
            why = f"has an unfinished placeholder ({ph[0]})"
        elif _LEAKED_META.search(text):
            why = "contains leftover instructions or job-posting labels"
        elif prose and (text.count("(") != text.count(")") or text.count('"') % 2):
            why = "has an unclosed bracket or quote"
        elif prose and _DANGLING_END.search(text):
            why = "trails off mid-sentence"
        elif prose and _DOUBLE_USING.search(text):
            why = "tacks tools on with a second 'using', which reads as a keyword add-on"
        elif clean_text_artifacts(text) != text.strip():
            why = "has doubled words or broken punctuation"
        if why:
            out.append({"company": where, "bullet": text, "why": why})
    return out


def repair_placeholders(final: dict, master: dict) -> tuple[dict, list[str]]:
    """Last-resort fix for lines that still hold a placeholder or leaked
    instruction after clean-up: a bullet goes back to its closest master bullet
    of the same role (real work, real numbers) not already shown, or is dropped
    if the role keeps enough bullets; a summary loses that sentence. Never
    invents text. Returns (resume, notes)."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    notes: list[str] = []
    summary = str(out.get("summary") or "")
    if summary and _broken(summary):
        kept = [s for s in re.split(r"(?<=[.!?])\s+", summary) if s and not _broken(s)]
        if kept:
            out["summary"] = " ".join(kept)
            notes.append("Summary: removed a sentence with a placeholder.")
    for e, mb in _role_pairs(master or {}, out):
        bl = [str(b) for b in (e.get("bullets") or [])]
        if not any(_broken(b) for b in bl):
            continue
        new_bl: list[str] = []
        for i, b in enumerate(bl):
            if not _broken(b):
                new_bl.append(b)
                continue
            shown = set(new_bl) | set(bl[i + 1:])
            options = [m for m in mb if m not in shown and not _broken(m)]
            remaining = len(new_bl) + len(bl) - i - 1
            if options:
                new_bl.append(max(options, key=lambda m: len(_content_words(b) & _content_words(m))))
                notes.append(f"{e.get('company', '')}: replaced a bullet holding a placeholder with your real master bullet.")
            elif remaining >= MIN_BULLETS_PER_ROLE:
                notes.append(f"{e.get('company', '')}: dropped a bullet holding a placeholder.")
            else:
                new_bl.append(b)
        e["bullets"] = new_bl
    out["skills"] = [s for s in (out.get("skills") or []) if not _broken(str(s))]
    return out, notes


def _count_term(term: str, text: str) -> int:
    # Part of a hyphenated name is a different tool: "dbt-expectations", "T-SQL".
    return len(re.findall(r"(?<![\w-])" + re.escape(str(term).lower()) + r"(?![\w-])", (text or "").lower()))


def overused_keywords(final: dict, keywords: list[str], master: Optional[dict] = None) -> list[dict]:
    """Job keywords repeated across more lines than a person would naturally
    write them (more than MAX_KEYWORD_MENTIONS, or more than the master resume
    itself does), or twice inside one line."""
    units = _prose_units(final)
    m_units = _prose_units(master or {})
    out = []
    for k in dict.fromkeys(str(k).strip() for k in (keywords or []) if str(k).strip()):
        count = sum(1 for _, t in units if keyword_present(k, t))
        limit = max(MAX_KEYWORD_MENTIONS, sum(1 for _, t in m_units if keyword_present(k, t)))
        doubled = [t for _, t in units if _count_term(k, t) > 1]
        if count > limit or doubled:
            out.append({"keyword": k, "count": count, "limit": limit, "doubled_in": doubled})
    return out


def repeated_phrases(final: dict, master: Optional[dict] = None, n: int = 3, min_lines: int = 3) -> list[dict]:
    """Word-for-word phrases (n words, at least two of them meaningful) reused in
    min_lines or more lines, unless the master resume already repeats them."""
    def grams(text):
        ws = re.findall(r"[a-z0-9][a-z0-9+#/-]*", (text or "").lower())
        return {" ".join(ws[i:i + n]) for i in range(len(ws) - n + 1)
                if sum(1 for w in ws[i:i + n] if w not in _STOP and not w.isdigit()) >= 2}

    def counts(units):
        c: dict[str, int] = {}
        for _, t in units:
            for g in grams(t):
                c[g] = c.get(g, 0) + 1
        return c

    have, had = counts(_prose_units(final)), counts(_prose_units(master or {}))
    rep = {g: c for g, c in have.items() if c >= min_lines and c > had.get(g, 0)}
    kept: list[str] = []
    for g in sorted(rep, key=lambda g: (-rep[g], g)):
        if not any(set(g.split()) <= set(k.split()) or set(k.split()) <= set(g.split()) for k in kept):
            kept.append(g)
    return [{"phrase": g, "count": rep[g]} for g in kept[:5]]


def _overlap(a: str, b: str) -> float:
    wa, wb = _content_words(a), _content_words(b)
    if min(len(wa), len(wb)) < 5:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def near_duplicate_bullets(final: dict, master: Optional[dict] = None) -> list[dict]:
    """Pairs of bullets that tell the same story twice (unless the master resume
    itself already has that pair: the tailoring did not add the repetition)."""
    def bullets(r):
        items = []
        for e in (r or {}).get("experience") or []:
            if isinstance(e, dict):
                items += [(e.get("company", ""), str(b)) for b in (e.get("bullets") or [])]
        return items

    items = bullets(final)
    mb = [b for _, b in bullets(master)]
    m_pairs = [(mb[i], mb[j]) for i in range(len(mb)) for j in range(i + 1, len(mb))
               if _overlap(mb[i], mb[j]) >= NEAR_DUPLICATE]
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            ov = _overlap(items[i][1], items[j][1])
            a, b = items[i][1], items[j][1]
            if any((_overlap(a, x) >= NEAR_DUPLICATE and _overlap(b, y) >= NEAR_DUPLICATE) or
                   (_overlap(a, y) >= NEAR_DUPLICATE and _overlap(b, x) >= NEAR_DUPLICATE) for x, y in m_pairs):
                continue
            if ov >= NEAR_DUPLICATE:
                out.append({"company": items[j][0], "first": items[i][1], "bullet": items[j][1],
                            "same_role": items[i][0] == items[j][0], "overlap": round(ov, 2)})
    return out


def drop_duplicate_bullets(final: dict, keywords: list[str]) -> tuple[dict, list[str]]:
    """Remove the later of two near-identical bullets in the same role when the
    role keeps enough bullets and nothing is lost (every job keyword and number
    it carries still shows elsewhere)."""
    import json as _json
    from ats_scoring import resume_prose_text
    out = _json.loads(_json.dumps(final))
    dropped: list[str] = []
    for e in out.get("experience") or []:
        if not isinstance(e, dict):
            continue
        bl = [str(b) for b in (e.get("bullets") or [])]
        i = 1
        while i < len(bl):
            if len(bl) > MIN_BULLETS_PER_ROLE and any(_overlap(bl[j], bl[i]) >= NEAR_DUPLICATE for j in range(i)):
                cand = bl[:i] + bl[i + 1:]
                e["bullets"] = cand
                rest = resume_prose_text(out)
                rest_nums = {_norm_number(x) for x in _numbers_in(rest)}
                if all(keyword_present(k, rest) for k in keywords if keyword_present(k, bl[i])) and \
                        all(_norm_number(t) in rest_nums for t in _numbers_in(bl[i])):
                    dropped.append(bl[i])
                    bl = cand
                    continue
                e["bullets"] = bl
            i += 1
        e["bullets"] = bl
    return out, dropped


def unevidenced_skills(master: dict, final: dict, exempt: Optional[list[str]] = None) -> list[str]:
    """Skills the master resume never mentions and no bullet or the summary
    shows being used: claims with nothing behind them. `exempt` are tools the
    job requires that are deliberately listed in Skills only (for the ATS scan);
    they are not padding."""
    from ats_scoring import resume_prose_text
    master_text = resume_json_text(master or {})
    prose = resume_prose_text(final)
    ex = {k for e in (exempt or []) for k in skill_keys(str(e))}
    return [str(s) for s in (final.get("skills") or [])
            if not keyword_present(str(s), master_text, allow_aliases=True) and not keyword_present(str(s), prose)
            and not (skill_keys(str(s)) & ex)]


def cap_unevidenced_skills(final: dict, master: dict, keywords: list[str],
                           limit: int = MAX_UNEVIDENCED_SKILLS,
                           exempt: Optional[list[str]] = None) -> tuple[list[str], list[str]]:
    """Keep the Skills list honest: a skill with no evidence anywhere stays only
    if it is a job keyword, and then only the first `limit` of them in the order
    given (pass keywords must-have first). Skills that are neither in the master,
    nor used in a bullet, nor asked for by the job are dropped.
    Returns (skills, dropped)."""
    skills = [str(s) for s in (final.get("skills") or [])]
    bare = set(unevidenced_skills(master, final, exempt=exempt))
    if not bare:
        return skills, []
    rank: dict[str, int] = {}
    for i, k in enumerate(keywords or []):
        for s in skills:
            if s in bare and s not in rank and (skill_keys(s) & skill_keys(str(k))):
                rank[s] = i
    allowed = set(sorted(rank, key=rank.get)[:limit])
    kept = [s for s in skills if s not in bare or s in allowed]
    return kept, [s for s in skills if s not in kept]


_INFLATED = re.compile(
    r"\b(?:expert(?:ise)? (?:in|with|at)|deep (?:expertise|experience|knowledge)|"
    r"extensive (?:experience|expertise|knowledge|background)|mastery of|highly (?:proficient|skilled|experienced)|"
    r"advanced proficiency|proven track record|world[- ]class|best[- ]in[- ]class|thought leader|guru|ninja|rockstar|"
    r"industry[- ]leading|unparalleled|exceptional(?:ly)?|top[- ]tier|subject matter expert)\b", re.I)


def career_years(master: dict) -> Optional[int]:
    """Years from the first role's start to the last role's end, per the dates."""
    from datetime import date as _date
    starts, ends = [], []
    for e in (master or {}).get("experience") or []:
        if not isinstance(e, dict):
            continue
        text = str(e.get("dates") or e.get("date") or "")
        years = [int(y) for y in re.findall(r"(?:19|20)\d{2}", text)]
        if years:
            starts.append(years[0])
            ends.append(_date.today().year if re.search(r"present|current|now", text, re.I) else years[-1])
    return (max(ends) - min(starts)) if starts else None


def inflated_claims(final: dict, master: dict) -> list[dict]:
    """Self-description a recruiter discounts as padding ("expert in",
    "extensive experience") unless the master resume says it too, and a
    years-of-experience claim the dates cannot support."""
    master_text = resume_json_text(master or {})
    out = []
    for where, text in _prose_units(final):
        m = _INFLATED.search(text)
        if m and not re.search(re.escape(m.group(0)), master_text, re.I):
            out.append({"company": where, "bullet": text, "why": f"uses inflated wording ('{m.group(0)}')"})
    real = career_years(master)
    summary = str(final.get("summary") or "")
    if real is not None:
        for y in re.findall(r"\b(\d{1,2})\+?\s*(?:years?|yrs?)\b", summary, re.I):
            if int(y) > real + 1:
                out.append({"company": "Summary", "bullet": summary,
                            "why": f"claims {y} years but your dates show about {real}"})
                break
    return out


def new_keyword_cap(index: int) -> int:
    return NEW_KEYWORDS_PER_ROLE[min(index, len(NEW_KEYWORDS_PER_ROLE) - 1)]


def overloaded_roles(master: dict, final: dict, keywords: list[str]) -> list[dict]:
    """Roles whose bullets now name more new job keywords (ones the master never
    showed) than a person could credibly have picked up in that position."""
    master_text = resume_json_text(master or {})
    new_kws = [k for k in dict.fromkeys(keywords or []) if not keyword_present(k, master_text, allow_aliases=True)]
    out = []
    for i, e in enumerate(e for e in (final.get("experience") or []) if isinstance(e, dict)):
        text = "\n".join(str(b) for b in (e.get("bullets") or []))
        hits = [k for k in new_kws if keyword_present(k, text)]
        if len(hits) > new_keyword_cap(i):
            out.append({"company": e.get("company", ""), "keywords": hits, "limit": new_keyword_cap(i)})
    return out


# ── Tools the candidate has not shown: Skills only ───────────────────────────
# A tool the master resume never shows, placed in a bullet, is the "credibility
# gap" recruiters flag first ("they used Fabric, not Snowflake"). Such tools are
# listed in Skills (ATS scanners read it) and taken out of bullets and the summary.

_TOOL_NOUNS = (r"(?:connectors?|pipelines?|jobs?|dags?|tasks?|models?|tables?|dashboards?|reports?|platform|"
               r"warehouse|cluster|workflows?|instances?|environment|stack|integration|scripts?|queries|apis?)")


def unconfirmed_tool_lines(final: dict, tools: list[str]) -> list[dict]:
    """Summary/bullets that claim a job tool the candidate has not shown."""
    out = []
    for where, text in _prose_units(final):
        hits = [t for t in tools if keyword_present(t, text)]
        if hits:
            out.append({"company": where, "bullet": text, "tools": hits})
    return out


def _strip_tool(text: str, tool: str) -> str:
    """Take one tool out of a sentence the way an editor would: from a list
    ("Power BI and Tableau dashboards" -> "Power BI dashboards"), or a trailing
    "using/in/with <tool>" phrase. Returns the text unchanged if no safe cut fits."""
    t = re.escape(tool)
    b, e = r"(?<![\w+#.-])", r"(?![\w+#-])"
    cuts = [
        rf"\(\s*{b}{t}{e}\s*\)",
        # "A, Tool, and B" -> "A and B"
        (rf",\s*{b}{t}{e},\s*(and|or)\s+", r" \1 "),
        # "Power BI and Tableau dashboards" -> "Power BI dashboards" (the noun is shared)
        rf",?\s*\b(?:and|or|&)\s+{b}{t}{e}(?=\s|[,.;]|$)",
        rf"{b}{t}{e}(?:\s+{_TOOL_NOUNS})?\s*(?:,\s*(?:and\s+|or\s+)?|\s+and\s+|\s+or\s+|\s*/\s*|\s*&\s*)",
        rf",?\s*\b(?:using|with|via|on|in|into|through|across)\s+(?:the\s+)?{b}{t}{e}(?:\s+{_TOOL_NOUNS})?"
        rf"(?=\s*(?:[,.;]|$|\b(?:to|for|and|across|with|so|that|while)\b))",
    ]
    for cut in cuts:
        pattern, repl = cut if isinstance(cut, tuple) else (cut, " ")
        new = re.sub(pattern, repl, text, count=1, flags=re.I)
        if new != text:
            return clean_text_artifacts(new)
    return text


def strip_unconfirmed_tools(final: dict, master: dict, tools: list[str]) -> tuple[dict, list[str]]:
    """Remove job tools the candidate has not shown from bullets and the summary
    (they stay in Skills). A line that cannot be cut cleanly goes back to its
    closest master bullet, or is dropped if the role keeps enough bullets.
    Returns (resume, notes)."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    notes: list[str] = []
    tools = [t for t in dict.fromkeys(tools or []) if str(t).strip()]
    if not tools:
        return out, notes

    def cut(text: str) -> tuple[str, list[str]]:
        removed = []
        for t in tools:
            for _ in range(3):
                if not keyword_present(t, text):
                    break
                new = _strip_tool(text, t)
                if new == text:
                    break
                text = new
            if not keyword_present(t, text):
                removed.append(t)
        return text, removed

    def clean_line(text: str, original: str) -> bool:
        probe = {"experience": [{"company": "x", "bullets": [text]}]}
        return (not any(keyword_present(t, text) for t in tools) and len(text.split()) >= 6
                and not artifact_issues(probe) and text != original)

    summary = str(out.get("summary") or "")
    if summary and any(keyword_present(t, summary) for t in tools):
        sentences = re.split(r"(?<=[.!?])\s+", summary)
        kept = []
        for s in sentences:
            if not any(keyword_present(t, s) for t in tools):
                kept.append(s)
                continue
            new, removed = cut(s)
            if clean_line(new, s):
                kept.append(new)
        if kept:
            out["summary"] = " ".join(kept)
            notes.append("Summary: kept tools you have not shown out of the summary (they are in Skills).")

    for e, mb in _role_pairs(master or {}, out):
        bl = [str(b) for b in (e.get("bullets") or [])]
        if not any(keyword_present(t, b) for b in bl for t in tools):
            continue
        new_bl: list[str] = []
        for i, b in enumerate(bl):
            hits = [t for t in tools if keyword_present(t, b)]
            if not hits:
                new_bl.append(b)
                continue
            new, removed = cut(b)
            if clean_line(new, b):
                new_bl.append(new)
                notes.append(f"{e.get('company', '')}: removed {', '.join(removed)} from a bullet (in Skills instead).")
                continue
            shown = set(new_bl) | set(bl[i + 1:])
            options = [m for m in mb if m not in shown]
            if options:
                new_bl.append(max(options, key=lambda m: len(_content_words(b) & _content_words(m))))
                notes.append(f"{e.get('company', '')}: restored your real bullet in place of one claiming {', '.join(hits)}.")
            elif len(new_bl) + len(bl) - i - 1 >= MIN_BULLETS_PER_ROLE:
                notes.append(f"{e.get('company', '')}: dropped a bullet claiming {', '.join(hits)}.")
            else:
                new_bl.append(b)
        e["bullets"] = new_bl
    return out, notes


# ── Impact, scale, hierarchy and seniority tone ──────────────────────────────
# What a recruiter skims for in six seconds: does each line say what changed
# because of the work (impact), how big it was (scale), and is the strongest
# work first (hierarchy) in the voice of someone who owned it (tone)?
_OUTCOME = re.compile(
    r"\d\s*(?:%|percent|x\b)|\$\s?\d|\b(?:cut|cutting|reduc\w*|sav\w*|lower\w*|shrank|shrunk|eliminat\w*|"
    r"increas\w*|improv\w*|grew|grow\w*|boost\w*|rais\w*|doubl\w*|tripl\w*|accelerat\w*|speed\w* up|sped up|"
    r"prevent\w*|avoid\w*|recover\w*|freed|freeing|unblock\w*|enabl\w*|allow\w*|letting|let\b|so (?:that )?\w+|"
    r"resulting in|which (?:let|cut|saved|gave|kept|meant)|giving|keeping|from \S+ (?:to|down to) \S+|"
    r"under \d|within \d|in (?:minutes|seconds|hours) instead|replac\w* (?:manual|weekly|monthly)|"
    r"(?:zero|no) (?:missed|failed|manual|downtime|incidents?)|on[- ]time|adopted by|used by|serving)\b",
    re.I)
_SCALE = re.compile(
    r"\d|\b(?:daily|nightly|hourly|real[- ]time|streaming|millions?|billions?|thousands?|hundreds?|dozens?|"
    r"[tgp]b\b|terabytes?|petabytes?|company[- ]wide|enterprise[- ]wide|org[- ]wide|global\w*|nationwide|"
    r"sla\w*|every (?:day|night|hour)|across (?:all|every)|multi[- ]tenant|production)\b", re.I)
_WEAK_OPENER = re.compile(
    r"^\s*(?:helped(?: (?:with|to))?|worked (?:on|with|in)|assisted(?: (?:with|in))?|participated in|"
    r"(?:was )?involved in|(?:was )?responsible for|tasked with|contributed to|supported|was part of|"
    r"handled|did|used|utili[sz]ed|leveraged|performed|completed|attended|got)\b", re.I)
_OWNERSHIP_OPENER = re.compile(
    r"^\s*(?:architected|designed|owned|own|led|lead|drove|standardi[sz]ed|established|built|launched|created|"
    r"defined|migrated|rebuilt|consolidated|scaled|spearheaded|introduced|shipped|delivered|mentored|cut|"
    r"reduced|automated|engineered|developed|authored|implemented|modeli?led|unified|replaced|rolled out|"
    r"set up|founded|grew|negotiated|directed|managed|ran|wrote|redesigned|overhauled|productionized)\b", re.I)
_ROUTINE = re.compile(
    r"\b(?:on[- ]call|runbooks?|maintain\w*|triag\w*|tickets?|ad[- ]hoc|documentation|monitor\w*|"
    r"day[- ]to[- ]day|routine|attended|meetings?|status reports?)\b", re.I)
_SENIOR_TARGET = re.compile(r"\b(?:senior|sr\.?|staff|lead|principal|head|director|manager|architect|vp|chief)\b", re.I)
OWNERSHIP_SHARE_SENIOR = 0.5     # share of a senior candidate's recent bullets that should open with ownership
MIN_IMPACT_SHARE = 0.4           # share of a role's bullets that should say what changed because of the work
MAX_KEYWORDS_PER_LINE = 4        # job keywords in one bullet before it reads like a list for a bot


def _bullet_parts(final: dict):
    for i, e in enumerate(r for r in (final.get("experience") or []) if isinstance(r, dict)):
        for j, b in enumerate(e.get("bullets") or []):
            yield i, j, e, str(b)


def has_outcome(bullet: str) -> bool:
    return bool(_OUTCOME.search(bullet or ""))


def has_scale(bullet: str) -> bool:
    return bool(_SCALE.search(bullet or ""))


def weak_opener(bullet: str) -> str:
    m = _WEAK_OPENER.match(bullet or "")
    return m.group(0).strip() if m else ""


def bullet_strength(bullet: str, must: Optional[list[str]] = None) -> int:
    """How hard a bullet sells: result and scale first, ownership voice, then the
    job's must-have keywords; routine upkeep and support-role verbs count against."""
    b = str(bullet or "")
    s = 0
    s += 4 if has_outcome(b) else 0
    s += 2 if _numbers_in(b) else (1 if has_scale(b) else 0)
    s += 2 if _OWNERSHIP_OPENER.match(b) else 0
    s -= 3 if weak_opener(b) else 0
    s -= 2 if _ROUTINE.search(b) else 0
    s -= 5 if any(p.search(b) for p, _ in _VAGUE) else 0   # filler never leads a role
    s += min(2, sum(1 for k in (must or []) if keyword_present(k, b)))
    return s


def flat_hierarchy_roles(final: dict, must: Optional[list[str]] = None) -> list[dict]:
    """Roles whose strongest bullet is buried: the opening bullet is clearly weaker
    than one further down."""
    out = []
    for e in final.get("experience") or []:
        bl = [str(b) for b in (e.get("bullets") or [])] if isinstance(e, dict) else []
        if len(bl) < 3:
            continue
        scores = [bullet_strength(b, must) for b in bl]
        best = max(range(len(bl)), key=lambda k: scores[k])
        if scores[best] - scores[0] >= 3 or (best >= len(bl) // 2 and scores[best] - scores[0] >= 2):
            out.append({"company": e.get("company", ""), "buried": bl[best], "first": bl[0]})
    return out


def order_bullets_by_strength(final: dict, must: Optional[list[str]] = None) -> tuple[dict, list[str]]:
    """Strongest work first in every role (stable, so equal bullets keep their order)."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    notes = []
    flat = {f["company"] for f in flat_hierarchy_roles(out, must)}
    for e in out.get("experience") or []:
        if not isinstance(e, dict) or e.get("company", "") not in flat:
            continue
        bl = [str(b) for b in (e.get("bullets") or [])]
        e["bullets"] = [b for _, b in sorted(enumerate(bl), key=lambda p: (-bullet_strength(p[1], must), p[0]))]
        notes.append(f"Moved the strongest bullet to the top at {e.get('company', '?')}.")
    return out, notes


def impact_gaps(final: dict, master: Optional[dict] = None, confirmed_text: str = "") -> list[dict]:
    """Per role: bullets that only list duties (no result) and bullets with no
    scale. 'master_has' says whether the master gives that role any result or
    figure the line could use; when it does not, only the candidate can supply one."""
    m_roles = [e for e in ((master or {}).get("experience") or []) if isinstance(e, dict)]
    out = []
    for i, e in enumerate(r for r in (final.get("experience") or []) if isinstance(r, dict)):
        bl = [str(b) for b in (e.get("bullets") or [])]
        if not bl:
            continue
        mb = [str(b) for b in (m_roles[i].get("bullets") or [])] if i < len(m_roles) else []
        src = "\n".join(mb) + "\n" + (confirmed_text or "")   # a result the candidate confirmed is real

        def unbacked(b: str, src: str = src) -> str:
            # A gain word the master never states ("Accelerated ...") is not a result.
            if not master:
                return b
            return RESULT_CLAIM.sub(lambda m: m.group(0) if _supported(m.group(0), src) else "", b)
        task = [b for b in bl if not has_outcome(unbacked(b))]
        no_scale = [b for b in bl if not has_scale(b)]
        unused_outcomes = [b for b in mb if has_outcome(b) and bullet_grounding(b, bl) < 0.5]
        out.append({"company": e.get("company", ""), "bullets": len(bl), "task_only": task, "no_scale": no_scale,
                     "impact_share": round(1 - len(task) / len(bl), 2), "master_outcomes": unused_outcomes})
    return out


def weak_tone_bullets(final: dict) -> list[dict]:
    return [{"company": e.get("company", ""), "bullet": b, "opener": weak_opener(b)}
            for _, _, e, b in _bullet_parts(final) if weak_opener(b)]


def seniority_tone_gap(final: dict, role: str) -> Optional[dict]:
    """For a senior target, the two most recent roles should read as ownership,
    not execution. Returns the shortfall, or None."""
    if not _SENIOR_TARGET.search(role or ""):
        return None
    bl = [b for i, _, e, b in _bullet_parts(final) if i < 2]
    if len(bl) < 3:
        return None
    owned = [b for b in bl if _OWNERSHIP_OPENER.match(b)]
    share = len(owned) / len(bl)
    if share >= OWNERSHIP_SHARE_SENIOR:
        return None
    return {"share": round(share, 2), "weak": [b for b in bl if not _OWNERSHIP_OPENER.match(b)]}


def keyword_dense_lines(final: dict, keywords: list[str], master: Optional[dict] = None) -> list[dict]:
    """Lines carrying more job keywords than a person would naturally write,
    beyond what the matching master bullet already had (the candidate's own
    tool lists are left alone)."""
    m_roles = [e for e in ((master or {}).get("experience") or []) if isinstance(e, dict)]
    out = []
    summary = str(final.get("summary") or "")
    for sent in re.split(r"(?<=[.!?])\s+", summary):
        hits = [k for k in keywords if keyword_present(k, sent)]
        if len(hits) >= MAX_KEYWORDS_PER_LINE:
            out.append({"company": "Summary", "bullet": sent, "keywords": hits})
    for i, _, e, b in _bullet_parts(final):
        hits = [k for k in keywords if keyword_present(k, b)]
        if len(hits) < MAX_KEYWORDS_PER_LINE:
            continue
        mb = [str(x) for x in (m_roles[i].get("bullets") or [])] if i < len(m_roles) else []
        own = max((sum(1 for k in keywords if keyword_present(k, x)) for x in mb if _overlap(x, b) >= 0.3), default=0)
        if len(hits) > own:
            out.append({"company": e.get("company", ""), "bullet": b, "keywords": hits})
    return out


def _gerund_to_past(word: str) -> str:
    base = word[:-3]
    low = base.lower()
    if not base:
        return word
    if low in _PRESENT_VERBS:
        return _past_of(base)
    if low + "e" in _PRESENT_VERBS:
        return _past_of(base + "e")     # automating -> automated, managing -> managed
    if len(low) >= 3 and low[-1] == low[-2] and low[-1] not in "aeiouls":
        return _past_of(base[:-1])      # running -> ran, shipping -> shipped
    if re.search(r"(?:at|iz|is|uc|ag|ov|ur|ar|id|ud|ut|ib|ens|rg|dg)$", low):
        return _past_of(base + "e")
    return _past_of(base)


# Phrases that already claim the duty; only the voice changes. ("Worked on" and
# "helped" are participation, so they are not upgraded to ownership here.)
_DUTY_LEAD = re.compile(r"^\s*(?:was\s+)?(?:responsible for|tasked with|in charge of|charged with)\s+(\w+ing)\b\s*", re.I)


def strengthen_openers(final: dict, master: Optional[dict] = None) -> tuple[dict, list[str]]:
    """Fix execution-voice openers without overstating the work:
    "Responsible for maintaining X" -> "Maintained X" (same claim, active voice),
    and a weak opener on a line rewritten from a master bullet that opened with
    an ownership verb gets the candidate's own verb back. "Helped/assisted" on
    work the master never shows them owning is left for the candidate to confirm."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    m_roles = [e for e in ((master or {}).get("experience") or []) if isinstance(e, dict)]
    notes = []
    for i, e in enumerate(r for r in (out.get("experience") or []) if isinstance(r, dict)):
        mb = [str(b) for b in (m_roles[i].get("bullets") or [])] if i < len(m_roles) else []
        fixed = []
        for b in e.get("bullets") or []:
            b = str(b)
            new = b
            m = _DUTY_LEAD.match(b)
            if m:
                rest = b[m.end():]
                new = _gerund_to_past(m.group(1)).capitalize() + (" " + rest if rest else "")
            elif weak_opener(b) and mb:
                # Compared sentence by sentence: "Built X. Worked with HR on Y." must
                # not turn the second sentence into "Built HR on Y".
                src = max((u for x in mb for u in _master_units(x)), key=lambda u: _overlap(u, b))
                om = _OWNERSHIP_OPENER.match(src)
                if om and _overlap(src, b) >= 0.35:
                    verb = om.group(0).strip()
                    verb = _past_of(verb) if verb.lower() in _PRESENT_VERBS else verb
                    w = _WEAK_OPENER.match(b)
                    new = verb[0].upper() + verb[1:] + " " + b[w.end():].lstrip()
            if new != b:
                notes.append(f"Opened with what you did: '{b[:60]}' -> '{new[:60]}'.")
            fixed.append(new)
        e["bullets"] = fixed
    return out, notes


# ── Results nobody gave, and the "<Result> by <doing>" template ──────────────
# "Accelerated risk stratification by modeling gold marts" reads as impact to a
# word-pattern check, but the gain is invented when the master never says it,
# and five bullets built the same way read as a template to a recruiter.
RESULT_CLAIM = re.compile(
    r"\b(?:reduc\w+|cut(?:ting)?|sav(?:ed|ing)|lower(?:ed|ing)|increas\w+|improv\w+|boost\w+|accelerat\w+|"
    r"speed\w*|sped|grew|scal(?:ed|ing)|optimi[sz]\w+|doubl\w+|tripl\w+|eliminat\w+|prevent\w+|minimi[sz]\w+|"
    r"maximi[sz]\w+|streamlin\w+|enhanc\w+|faster|fewer|higher)\b", re.I)
_TEMPLATE_OPENER = re.compile(r"^\s*([A-Za-z]+ed)\s+(.{2,70}?)\s+(?:by|through|via)\s+([a-z]+ing)\b\s*(.*)$", re.S)
_GENERIC_OBJECT = re.compile(r"^(?:the\s+)?(?:performance|efficiency|speed|reliability|quality|scalability|"
                             r"productivity|operations|processes|workflows?)$", re.I)
TEMPLATE_REPEAT = 3   # this many "<Result> by <doing>" openers reads as a template


def _word_root(word: str) -> str:
    return re.sub(r"(?:ting|ing|ied|ed|es|e|s)$", "", word.lower())[:5] or word.lower()


def _supported(word: str, source: str) -> bool:
    return bool(re.search(r"\b" + re.escape(_word_root(word)), source or "", re.I))


def _role_sources(final: dict, master: Optional[dict], confirmed_text: str = ""):
    m_roles = [e for e in ((master or {}).get("experience") or []) if isinstance(e, dict)]
    for i, e in enumerate(r for r in (final.get("experience") or []) if isinstance(r, dict)):
        mb = "\n".join(str(b) for b in (m_roles[i].get("bullets") or [])) if i < len(m_roles) else ""
        yield e, mb + "\n" + (confirmed_text or "")


def unsupported_results(final: dict, master: Optional[dict], confirmed_text: str = "") -> list[dict]:
    """Bullets claiming a gain (accelerated, improved, reduced...) that the
    master role and the candidate's own notes never state."""
    if not master:
        return []
    out = []
    for e, source in _role_sources(final, master, confirmed_text):
        for b in e.get("bullets") or []:
            words = [m.group(0) for m in RESULT_CLAIM.finditer(str(b)) if not _supported(m.group(0), source)]
            if words:
                out.append({"company": e.get("company", ""), "bullet": str(b), "words": words})
    return out


def templated_openers(final: dict) -> list[str]:
    hits = [str(b) for _, _, _, b in _bullet_parts(final) if _TEMPLATE_OPENER.match(str(b))]
    return hits if len(hits) >= TEMPLATE_REPEAT else []


def _base_verb(past: str) -> str:
    w = past.lower()
    if w.endswith("ied"):
        return w[:-3] + "y"
    if re.search(r"(?:ured|ated|abled|aled|ized|ised|ided|uded|ored|ved|ced|ged|sed|zed)$", w):
        return w[:-1]
    return w[:-2] if w.endswith("ed") else w


def untemplate_outcomes(final: dict, master: Optional[dict], confirmed_text: str = "") -> tuple[dict, list[str]]:
    """Rewrite "<Result> <object> by <doing> <rest>" as "<Did> <rest>, <purpose>"
    when the result is not in the master (an invented gain) or the resume leans
    on the template. Gain verbs keep only the object ("..., for risk
    stratification"); purpose verbs keep their meaning ("..., to protect partner data")."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    templated = len(templated_openers(out)) >= TEMPLATE_REPEAT
    notes = []
    for e, source in _role_sources(out, master, confirmed_text):
        fixed = []
        for b in e.get("bullets") or []:
            b = str(b)
            m = _TEMPLATE_OPENER.match(b)
            if not m:
                fixed.append(b)
                continue
            verb, obj, gerund, rest = m.groups()
            # "Prevented stale data" states a purpose ("to prevent stale data"), not a measured gain.
            gain = bool(RESULT_CLAIM.fullmatch(verb)) and not re.match(r"(?:prevent|eliminat)", verb, re.I)
            if (gain and _supported(verb, source)) or (not gain and not templated):
                fixed.append(b)
                continue
            body = (_gerund_to_past(gerund).capitalize() + (" " + rest.strip() if rest.strip() else "")).rstrip(" .;")
            obj = obj.strip().rstrip(",")
            if _GENERIC_OBJECT.match(obj):
                purpose = ""
            elif gain:
                purpose = f", for {obj}"
            else:
                purpose = f", to {_base_verb(verb)} {obj}"
            new = body + purpose + "."
            notes.append(f"Said what you did instead of a result your master resume does not give: '{b[:60]}' -> '{new[:60]}'.")
            fixed.append(new)
        e["bullets"] = fixed
    return out, notes


# ── One rule pass for every path that changes a resume ───────────────────────
def restore_fixed_facts(final: dict, master: dict) -> tuple[dict, list[str]]:
    """Company, title, dates and location of each role always come from the
    master resume (matched by company, else by position)."""
    import json as _json
    out = _json.loads(_json.dumps(final))
    m_roles = [e for e in (master.get("experience") or []) if isinstance(e, dict)]
    notes = []
    for i, e in enumerate(r for r in (out.get("experience") or []) if isinstance(r, dict)):
        co = str(e.get("company") or "").strip().lower()
        m = next((r for r in m_roles if co and str(r.get("company") or "").strip().lower() == co), None)
        if m is None and i < len(m_roles):
            m = m_roles[i]
        if not m:
            continue
        for field, alt in (("company", None), ("title", "role"), ("dates", "date"), ("location", None)):
            real = str(m.get(field) or (m.get(alt) if alt else "") or "").strip()
            have = str(e.get(field) or "").strip()
            if real and have != real:
                if have:
                    notes.append(f"Restored your real {field} '{real}' (was '{have}').")
                e[field] = real
                if field == "title" and "role" in e:
                    e["role"] = real
    return out, notes


def apply_system_rules(resume: dict, master: dict, *, keywords: Optional[list[str]] = None, jd_text: str = "",
                       confirmed_text: str = "", tiers: Optional[dict] = None,
                       role: str = "") -> tuple[dict, list[str]]:
    """The deterministic fixes every resume gets, whichever path produced it (the
    pipeline, the recruiter review, a HollaBuddy refine): clean edit debris, keep
    unshown tools out of lines, replace placeholders with real master bullets,
    drop duplicate bullets, never list an unheld credential, merge duplicate
    skills and cap padding. Bullet trimming is left to the caller (a refine may
    add bullets on request). Returns (resume, notes)."""
    keywords = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if tiers is None:
        tiers = (split_keyword_tiers(keywords, jd_text, master_text=resume_json_text(master or {}),
                                     confirmed_text=confirmed_text)
                 if keywords and jd_text else {"must_have": keywords, "nice_to_have": []})
    unshown = tiers.get("unconfirmed_tools") or []
    skills_only = tiers.get("skills_only") or []
    unheld = set(tiers.get("unheld_credentials") or [])
    notes: list[str] = []

    out = clean_resume_artifacts(normalize_tense(resume))
    if master:
        out, n = restore_fixed_facts(out, master)
        notes += n
        out, n = restore_summary_title(out, role, master)
        notes += n
        out, n = restore_summary_years(out, master)
        notes += n
        out, n = strip_unconfirmed_tools(out, master, unshown)
        notes += list(dict.fromkeys(n))
        out, n = repair_placeholders(out, master)
        notes += n
    out, dropped = drop_duplicate_bullets(out, keywords)
    if dropped:
        notes.append(f"Dropped {len(dropped)} bullet(s) that repeated another bullet of the same role.")
    out, n = strengthen_openers(out, master)
    notes += n
    if master:
        out, n = untemplate_outcomes(out, master, confirmed_text)
        notes += n
    out, n = order_bullets_by_strength(out, list(tiers.get("must_have") or []))
    notes += n
    from ats_scoring import resume_prose_text
    skills = [s for s in (out.get("skills") or []) if str(s) not in unheld]
    # Required tools the candidate has not shown stay listed in Skills for the ATS scan.
    for t in skills_only:
        if not any(skill_keys(t) & skill_keys(str(s)) for s in skills):
            skills.append(t)
    out["skills"] = dedupe_skills(skills, jd_text)
    # Every requirement of the job still unmet gets ONE of its tools in Skills
    # (one per list of choices), so the ATS scan credits it with the least padding.
    added, extra_choices = [], []
    if keywords and jd_text:
        from ats_scoring import score_text
        cov = score_text(resume_json_text(out), keywords, jd_text)
        extra_choices = list(cov.get("alternatives_covered") or [])
        for req in cov.get("requirements") or []:
            # Optional and company-context terms ("we pull data from HubSpot") are
            # not requirements: listing a tool nothing backs for them is padding.
            if req["met"] or not req.get("required"):
                continue
            pick = next((k for k in req["terms"] if k not in unheld and is_tool_keyword(k)
                         and not is_credential_keyword(k)), None)
            if pick:
                out["skills"].append(pick)
                added.append(pick)
        if added:
            notes.append(f"Listed in Skills so the ATS scan credits the job's requirement (one per list of choices): "
                         f"{', '.join(added)}.")
    if master:
        out["skills"], padded = cap_unevidenced_skills(
            out, master, list(tiers.get("must_have") or []) + list(tiers.get("nice_to_have") or []) + keywords,
            exempt=list(skills_only) + added)
        if padded:
            notes.append(f"Left {len(padded)} unbacked skill(s) out of Skills: {', '.join(padded)}.")
    out["skills"] = cap_skills(out["skills"], keywords, resume_prose_text(out), master=master,
                               protected=list(skills_only) + added, extra_choices=extra_choices)
    return out, notes
