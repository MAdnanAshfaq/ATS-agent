"""
outreach_context.py - turn one processed job (a history run) into the context an
outreach campaign needs, and normalise the people it will contact.

- build_context(run)       -> top requirements, each paired with the tailored bullet
                              that proves it, plus req ID, company domain, team hint
- suggest_personas(...)    -> who to contact and which titles to search in Apollo
- classify_persona(title)  -> hiring_manager | recruiter | peer | skip_level
- parse_contacts_csv(text) -> contacts from an Apollo export (or any CSV)

LLM calls go through the app's provider layer; every function has a rule-based
fallback so a campaign can still be built when no model answers.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

PERSONAS = ("hiring_manager", "recruiter", "peer", "skip_level")

PERSONA_LABELS = {
    "hiring_manager": "Hiring manager",
    "recruiter": "Recruiter",
    "peer": "Peer on the team",
    "skip_level": "Founder / exec",
}

MAX_CONTACTS_PER_CAMPAIGN = 8

_ATS_HOSTS = (
    "greenhouse.io", "lever.co", "myworkdayjobs.com", "workday.com", "ashbyhq.com",
    "smartrecruiters.com", "workable.com", "bamboohr.com", "icims.com", "taleo.net",
    "jobvite.com", "linkedin.com", "indeed.com", "wellfound.com", "ycombinator.com",
    "notion.site", "adp.com", "glassdoor.com", "breezy.hr", "recruitee.com",
    "teamtailor.com", "personio.de", "personio.com", "rippling.com", "dover.com",
    "simplify.jobs", "ziprecruiter.com", "builtin.com", "otta.com", "welcometothejungle.com",
)


# ── Small helpers ──────────────────────────────────────────────────────────────

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def collect_bullets(resume: dict) -> list[dict]:
    """Flatten a resume into [{text, where}] for experience and project bullets."""
    out: list[dict] = []
    if not isinstance(resume, dict):
        return out
    for exp in resume.get("experience") or []:
        if not isinstance(exp, dict):
            continue
        where = " at ".join(x for x in (exp.get("title") or exp.get("role"), exp.get("company")) if x)
        for b in exp.get("bullets") or exp.get("responsibilities") or []:
            if isinstance(b, str) and _norm(b):
                out.append({"text": _norm(b), "where": where})
    for proj in resume.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        where = f"Project: {proj.get('name') or proj.get('title') or ''}".strip()
        for b in proj.get("bullets") or proj.get("highlights") or []:
            if isinstance(b, str) and _norm(b):
                out.append({"text": _norm(b), "where": where})
    return out


def _keyword_list(run: dict) -> list[str]:
    raw = run.get("target_keywords") or run.get("embedded_keywords") or run.get("missing_keywords") or []
    out: list[str] = []
    for k in raw:
        if isinstance(k, str):
            term = k
        elif isinstance(k, dict):
            term = k.get("keyword") or k.get("term") or k.get("name") or ""
        else:
            continue
        term = _norm(term)
        if term and term.lower() not in {x.lower() for x in out}:
            out.append(term)
    return out


# ── Deterministic extraction ───────────────────────────────────────────────────

_REQ_PATTERNS = [
    r"(?:req(?:uisition)?\.?\s*(?:id|#|number|no\.?)?|job\s*(?:id|#|number|code)|posting\s*id|reference(?:\s*(?:no\.?|number|#))?)\s*[:#]?\s*([A-Z]{0,4}[-_]?\d{3,10}(?:[-_]\d{1,4})?)",
    r"\b(JR[-_]?\d{4,9})\b",
    r"\b(R[-_]\d{4,9})\b",
    r"\b(REQ[-_]?\d{3,9})\b",
]


def extract_req_id(jd_text: str, url: str = "") -> str:
    text = jd_text or ""
    for pat in _REQ_PATTERNS:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return m.group(1).upper()
    if url:
        try:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            if qs.get("gh_jid"):
                return qs["gh_jid"][0]
            m = re.search(r"/jobs?/(\d{5,12})(?:[/?]|$)", parsed.path)
            if m:
                return m.group(1)
            m = re.search(r"_(R?\d{5,10})(?:[/?-]|$)", parsed.path)
            if m and "workday" in parsed.netloc:
                return m.group(1)
        except Exception:
            pass
    return ""


def company_domain_from_url(url: str) -> str:
    """Company domain from the job URL, or "" when the URL is an ATS / job board."""
    try:
        host = (urlparse(url or "").netloc or "").lower().split(":")[0]
    except Exception:
        return ""
    if not host:
        return ""
    if any(host == h or host.endswith("." + h) for h in _ATS_HOSTS):
        return ""
    for prefix in ("www.", "careers.", "jobs.", "career.", "apply.", "work."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def _best_bullet_for(term: str, bullets: list[dict]) -> Optional[dict]:
    """Bullet that best evidences a requirement: exact phrase first, then word overlap."""
    t = term.lower()
    for b in bullets:
        if t in b["text"].lower():
            return b
    words = {w for w in re.findall(r"[a-z0-9+#.]{3,}", t)}
    if not words:
        return None
    best, best_score = None, 0
    for b in bullets:
        bw = set(re.findall(r"[a-z0-9+#.]{3,}", b["text"].lower()))
        score = len(words & bw)
        if score > best_score:
            best, best_score = b, score
    return best if best_score >= max(1, len(words) // 2) else None


def fallback_requirements(run: dict, bullets: list[dict], limit: int = 5) -> list[dict]:
    out = []
    used = set()
    for term in _keyword_list(run):
        b = _best_bullet_for(term, [x for x in bullets if x["text"] not in used])
        out.append({
            "requirement": term,
            "proof_point": b["text"] if b else "",
            "proof_where": b["where"] if b else "",
        })
        if b:
            used.add(b["text"])
        if len(out) >= limit:
            break
    return out


# ── Personas ───────────────────────────────────────────────────────────────────

_FAMILY_TITLES = [
    (("data engineer", "analytics engineer", "data platform", "etl"),
     ["Data Engineering Manager", "Head of Data", "Director of Data Engineering"]),
    (("data scientist", "machine learning", "ml engineer", "ai engineer", "applied scientist"),
     ["Machine Learning Manager", "Head of Data Science", "Director of AI"]),
    (("data analyst", "business intelligence", "bi "),
     ["Analytics Manager", "Head of Analytics", "Director of Business Intelligence"]),
    (("devops", "sre", "site reliability", "platform", "infrastructure", "cloud"),
     ["Infrastructure Engineering Manager", "Head of Platform", "Director of Engineering"]),
    (("engineer", "developer", "programmer", "software"),
     ["Engineering Manager", "Director of Engineering", "Head of Engineering"]),
    (("product manager", "product owner"),
     ["Director of Product", "Head of Product", "Group Product Manager"]),
    (("designer", "ux", "ui "),
     ["Design Manager", "Head of Design", "Director of Design"]),
    (("marketing", "growth", "seo", "content"),
     ["Head of Marketing", "Marketing Director", "Growth Lead"]),
    (("sales", "account executive", "business development", "sdr", "bdr"),
     ["Sales Manager", "Head of Sales", "VP Sales"]),
    (("customer success", "support"),
     ["Customer Success Manager", "Head of Customer Success"]),
]


def _is_technical(role: str) -> bool:
    r = role.lower()
    return any(k in r for k in ("engineer", "developer", "data", "machine learning", "devops", "sre", "software", "scientist"))


def default_personas(role: str) -> list[dict]:
    r = f" {(role or '').lower()} "
    hm_titles = ["Hiring Manager", "Department Head"]
    for keys, titles in _FAMILY_TITLES:
        if any(k in r for k in keys):
            hm_titles = titles
            break
    recruiter_titles = (["Technical Recruiter", "Talent Acquisition Partner", "Recruiter"]
                        if _is_technical(role) else ["Recruiter", "Talent Acquisition Partner", "Talent Acquisition Manager"])
    clean_role = re.sub(r"\s*[\(\[].*?[\)\]]", "", role or "").strip() or "Team member"
    peer_titles = [clean_role]
    if not clean_role.lower().startswith("senior"):
        peer_titles.append(f"Senior {clean_role}")
    return [
        {"persona": "hiring_manager", "titles": hm_titles, "why": "Decides on the hire. Highest-value contact."},
        {"persona": "recruiter", "titles": recruiter_titles, "why": "Owns the pipeline for this req and can flag your application."},
        {"persona": "peer", "titles": peer_titles, "why": "Can tell you about the team and may refer you."},
        {"persona": "skip_level", "titles": ["Founder", "CTO", "VP Engineering"] if _is_technical(role) else ["Founder", "CEO", "COO"],
         "why": "Only at small companies (under ~50 people), where founders often hire directly."},
    ]


def classify_persona(title: str) -> str:
    t = f" {(title or '').lower()} "
    if any(k in t for k in ("recruit", "talent", "sourcer", "sourcing", " people partner", " hr ", "human resources", "people operations")):
        return "recruiter"
    if any(k in t for k in ("founder", " ceo", " cto", " coo", "chief ", "president", " vp ", "vice president", " vp,")):
        return "skip_level"
    if any(k in t for k in ("manager", "head of", " head ", "director", "lead")):
        return "hiring_manager"
    return "peer"


# ── LLM-backed context ─────────────────────────────────────────────────────────

def _llm_json(prompt: str, label: str, temperature: float = 0.2, max_tokens: int = 4096) -> Any:
    try:
        from danis_engine import _call_json_llm
        return _call_json_llm(prompt, temperature=temperature, max_tokens=max_tokens, label=label)
    except Exception as e:
        print(f"[Outreach - {label}] LLM unavailable: {str(e)[:160]}")
        return None


def build_context(run: dict, use_llm: bool = True) -> dict:
    """Context pack for a campaign, derived from one history run."""
    company = _norm(run.get("company"))
    role = _norm(run.get("role"))
    url = run.get("url") or ""
    jd_text = run.get("jd_text") or ""
    tailored = run.get("tailored_resume") or {}
    bullets = collect_bullets(tailored)

    context: dict[str, Any] = {
        "company": company,
        "role": role,
        "url": url,
        "req_id": extract_req_id(jd_text, url),
        "company_domain": company_domain_from_url(url),
        "team_hint": "",
        "top_requirements": [],
        "personas": default_personas(role),
        "source": "rules",
        "has_jd": bool(jd_text.strip()),
        "has_tailored_resume": bool(bullets),
    }

    result = None
    if use_llm and jd_text.strip():
        numbered = "\n".join(f"{i}. {b['text']}  [{b['where']}]" for i, b in enumerate(bullets[:60]))
        from system_knowledge import brief as _brief
        prompt = _brief("Outreach Researcher (pick only from the numbered bullets; never invent evidence)") + f"""
A candidate has applied for "{role}" at {company}. Before they email people at the company, find
what the hiring team cares about most and the candidate's single best proof for each.

Return JSON:
{{
  "top_requirements": [
    {{"requirement": "short phrase in plain words, e.g. 'run Spark pipelines in production'",
      "proof_index": <number of the bullet below that best proves it, or null if none truly does>}}
  ],
  "team_hint": "team / department / reporting line named in the posting, or empty",
  "hiring_manager_titles": ["2-3 realistic titles of the person this role reports to"],
  "peer_titles": ["1-2 titles of people who would do the same job on that team"],
  "company_size": "startup | mid | large | unknown"
}}

Rules:
- 3 to 5 requirements, most important first: what the posting stresses (title, repeated, "must").
- A proof must actually show the requirement. Use each bullet at most once. Null beats a weak match.
- Titles must be ones people really hold (searchable in a people database), no invented titles.

JOB DESCRIPTION:
{jd_text[:6000]}

CANDIDATE'S TAILORED BULLETS:
{numbered or "(none)"}"""
        result = _llm_json(prompt, "Context", max_tokens=1200)

    if isinstance(result, dict) and isinstance(result.get("top_requirements"), list):
        reqs, used = [], set()
        for item in result["top_requirements"][:5]:
            if not isinstance(item, dict) or not _norm(item.get("requirement")):
                continue
            idx = item.get("proof_index")
            proof = None
            if isinstance(idx, int) and 0 <= idx < len(bullets) and idx not in used:
                proof = bullets[idx]
                used.add(idx)
            reqs.append({
                "requirement": _norm(item["requirement"]),
                "proof_point": proof["text"] if proof else "",
                "proof_where": proof["where"] if proof else "",
            })
        if reqs:
            context["top_requirements"] = reqs
            context["source"] = "llm"
        context["team_hint"] = _norm(result.get("team_hint"))[:160]
        context["company_size"] = result.get("company_size") if result.get("company_size") in ("startup", "mid", "large") else "unknown"
        hm = [_norm(t) for t in result.get("hiring_manager_titles") or [] if _norm(t)][:3]
        peers = [_norm(t) for t in result.get("peer_titles") or [] if _norm(t)][:2]
        for p in context["personas"]:
            if p["persona"] == "hiring_manager" and hm:
                p["titles"] = hm
            if p["persona"] == "peer" and peers:
                p["titles"] = peers

    if not context["top_requirements"]:
        context["top_requirements"] = fallback_requirements(run, bullets)
    context.setdefault("company_size", "unknown")
    return context


# ── Contacts ───────────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

_CSV_ALIASES = {
    "first_name": ("first name", "firstname", "first"),
    "last_name": ("last name", "lastname", "last", "surname"),
    "full_name": ("name", "full name", "fullname", "person name", "contact name"),
    "title": ("title", "job title", "position", "headline"),
    "email": ("email", "email address", "work email", "business email", "e-mail"),
    "email_status": ("email status", "email_status", "email confidence", "verification status"),
    "linkedin_url": ("person linkedin url", "linkedin url", "linkedin", "linkedin profile", "profile url"),
    "company": ("company", "company name", "organization", "organization name", "account name"),
}


def _header_map(headers: list[str]) -> dict[str, str]:
    norm = {h: re.sub(r"[_\s]+", " ", (h or "").strip().lower()) for h in headers}
    out: dict[str, str] = {}
    for field, aliases in _CSV_ALIASES.items():
        for h, n in norm.items():
            if n in aliases:
                out[field] = h
                break
    return out


def normalize_email_status(value: str) -> str:
    v = (value or "").strip().lower()
    if not v:
        return "unknown"
    if "unverif" in v or "unavailable" in v or "invalid" in v:
        return "unverified"
    if "verif" in v or v in ("valid", "deliverable", "safe"):
        return "verified"
    if "guess" in v or "likely" in v or "catch" in v or "accept_all" in v or "risky" in v:
        return "guessed"
    if "bounce" in v:
        return "bounced"
    return "unknown"


# Outcome tags the candidate sets by hand (plus any short custom tag).
OUTCOME_TAGS = {
    "contacted": "Contacted", "replied": "Replied", "call": "Call booked", "referred": "Referred",
    "interview": "Interview", "offer": "Offer", "not_interested": "Not interested",
}
CONVERTED_TAGS = ("call", "referred", "interview", "offer")


def normalize_tags(tags) -> list[str]:
    """Known tag keys stay as keys; custom tags are kept as short plain text."""
    if isinstance(tags, str):
        tags = [t for t in tags.split(",")]
    out: list[str] = []
    labels = {v.lower(): k for k, v in OUTCOME_TAGS.items()}
    for t in tags or []:
        t = _norm(str(t))[:30]
        if not t:
            continue
        key = t if t in OUTCOME_TAGS else labels.get(t.lower(), t)
        if key.lower() not in {x.lower() for x in out}:
            out.append(key)
    return out[:12]


def add_tag(contact: dict, tag: str) -> None:
    contact["tags"] = normalize_tags(list(contact.get("tags") or []) + [tag])


def make_contact(data: dict, source: str = "manual") -> dict:
    """Validate and normalise one contact. Raises ValueError on bad input."""
    first = _norm(data.get("first_name"))
    last = _norm(data.get("last_name"))
    full = _norm(data.get("full_name") or data.get("name")) or " ".join(x for x in (first, last) if x)
    if not full:
        raise ValueError("Contact needs a name")
    if not first:
        first = full.split(" ")[0]
    email = _norm(data.get("email")).lower()
    if email and not _EMAIL_RE.match(email):
        raise ValueError(f"Invalid email: {email}")
    linkedin = _norm(data.get("linkedin_url"))
    if linkedin and not linkedin.lower().startswith("http"):
        linkedin = "https://" + linkedin.lstrip("/")
    title = _norm(data.get("title"))
    persona = data.get("persona") if data.get("persona") in PERSONAS else classify_persona(title)
    status = data.get("email_status")
    email_status = status if status in ("verified", "guessed", "unverified", "unknown", "bounced") else normalize_email_status(status or "")
    if not email:
        email_status = "unknown"
    return {
        "id": new_id("ct"),
        "full_name": full,
        "first_name": first,
        "title": title,
        "persona": persona,
        "email": email,
        "email_status": email_status,
        "linkedin_url": linkedin,
        "company": _norm(data.get("company")),
        "source": source,
        "status": "new",
        "notes": str(data.get("notes") or "").strip()[:1500],
        "tags": normalize_tags(data.get("tags")),
        "sequence": None,
        "replies": [],
    }


def parse_contacts_csv(text: str) -> tuple[list[dict], list[str]]:
    """Contacts from CSV text (Apollo export or similar). Returns (contacts, errors)."""
    text = (text or "").lstrip("﻿")
    if not text.strip():
        return [], ["The CSV file is empty."]
    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    hmap = _header_map(reader.fieldnames or [])
    if not ({"full_name", "first_name"} & hmap.keys()):
        return [], ["Couldn't find a name column (expected 'First Name' / 'Last Name' or 'Name')."]
    contacts, errors = [], []
    for i, row in enumerate(reader, start=2):
        data = {field: row.get(col, "") for field, col in hmap.items()}
        try:
            contacts.append(make_contact(data, source="csv"))
        except ValueError as e:
            errors.append(f"Row {i}: {e}")
    return contacts, errors


# ── Candidate signature ────────────────────────────────────────────────────────

def candidate_profile(master: dict) -> dict:
    master = master if isinstance(master, dict) else {}
    contact = master.get("contact") or {}
    links = [contact.get(k) for k in ("linkedin", "portfolio", "github") if contact.get(k)]
    name = _norm(master.get("name"))
    sig_lines = [name] + [str(l) for l in links[:2]]
    if contact.get("phone"):
        sig_lines.append(str(contact["phone"]))
    return {
        "name": name,
        "first_name": name.split(" ")[0] if name else "",
        "email": contact.get("email") or "",
        "linkedin": contact.get("linkedin") or "",
        "signature": "\n".join(x for x in sig_lines if x),
    }
