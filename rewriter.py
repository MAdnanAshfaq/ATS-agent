"""
rewriter.py — Gemini resume rewriter with strict keyword injection.

GOAL: Inject EVERY missing keyword from Simplify into the resume naturally
so the ATS score hits 90%+. Uses a 3-pass retry loop with escalating
strictness if keywords remain missing after the first attempt.
"""

import json
import os
import re
import sys
import time
from typing import Optional
from google import genai
from google.genai import types
from gemini_client import get_gemini_client, is_quota_error, rotate_key, get_all_gemini_keys

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _get_gemini_client():
    """Initialize and return the Gemini client from key pool."""
    return get_gemini_client()


def _clean_json_response(text: str) -> str:
    """Strip markdown code fences from Gemini's JSON response."""
    text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.MULTILINE)
    text = re.sub(r"\s*```$", "", text.strip(), flags=re.MULTILINE)
    return text.strip()


def _validate_resume_structure(data: dict) -> bool:
    """Validate the rewritten resume has the required top-level keys."""
    required = {"summary", "skills", "experience"}
    return required.issubset(set(data.keys()))


def _build_resume_text(resume: dict) -> str:
    """Flatten the resume dict to plain text for keyword presence checking."""
    parts = []
    if isinstance(resume.get("summary"), str):
        parts.append(resume["summary"])
    if isinstance(resume.get("skills"), list):
        parts.extend(resume["skills"])
    for exp in resume.get("experience", []):
        if isinstance(exp.get("title"), str):
            parts.append(exp["title"])
        for b in exp.get("bullets", []):
            if isinstance(b, str):
                parts.append(b)
    for proj in resume.get("projects", []):
        if isinstance(proj.get("description"), str):
            parts.append(proj["description"])
        for t in proj.get("tech_stack", []):
            if isinstance(t, str):
                parts.append(t)
    return " ".join(parts).lower()


# Known multi-word tech & ATS skill phrases to preserve when splitting space-separated dumps
_KNOWN_MULTI_WORD_PHRASES = [
    "machine learning", "deep learning", "data science", "data engineering", "data analytics",
    "cloud computing", "rest api", "rest apis", "restful api", "restful apis",
    "ci/cd", "ci / cd", "unit testing", "integration testing", "system testing",
    "front end", "back end", "full stack", "frontend development", "backend development",
    "prompt engineering", "natural language processing", "computer vision", "generative ai",
    "artificial intelligence", "business intelligence", "agile methodology", "scrum master",
    "object oriented programming", "software development lifecycle", "sdlc",
    "version control", "test driven development", "tdd", "continuous integration", "continuous deployment",
    "relational database", "nosql database", "distributed systems", "microservices architecture",
    "event driven architecture", "message queue", "search engine optimization", "seo",
    "user experience", "user interface", "ui/ux", "ui / ux",
    "project management", "product management", "supply chain", "customer relationship management",
    "big data", "data warehouse", "data lake", "business analyst", "quality assurance",
    # Modern Data Engineering, Cloud, & Platform Compounds
    "unity catalog", "data factory", "azure data factory", "direct lake", "delta lake",
    "delta live tables", "microsoft fabric", "palantir foundry", "power bi",
    "azure synapse", "azure devops", "adls gen2", "google cloud platform", "cloud storage",
    "google bigquery", "amazon web services", "aws glue", "aws lambda", "aws emr", "aws athena",
    "amazon redshift", "amazon s3", "amazon kinesis", "dynamodb", "repository governance",
    "dataset versioning", "audit readiness", "data governance", "data modeling", "data lineage",
    "gis platforms", "geospatial data", "spatial analysis", "apache spark", "apache airflow",
    "apache kafka", "pyspark", "github actions", "gitlab ci", "docker compose"
]


def sanitize_keywords_list(keywords) -> list[str]:
    """
    Decomposes any bundled/pasted keywords (comma, newline, semicolon, pipe,
    tabs, bullet points, middle dots, numbering, space-separated Gemini outputs,
    copied HTML badges) into clean, distinct, deduplicated individual keywords.
    Guarantees no broken split compounds, no Frankenstein pairings, and no garbage fragments.
    """
    if not keywords:
        return []

    if isinstance(keywords, str):
        keywords = [keywords]

    cleaned = []
    seen = set()

    for item in keywords:
        if not item or not isinstance(item, str):
            continue

        text = item.strip()
        # 1. Strip conversational introductory garbage from Gemini, ChatGPT, or Job descriptions
        text = re.sub(
            r'^(?:(?:certainly|sure|here\s+(?:are|is)(?:\s+the)?|extracted|suggested|relevant|recommended)?\s*(?:keywords?|skills?|technologies|ats\s+keywords?|key\s+terms?)(?:\s+(?:extracted\s+)?from\s+(?:the\s+)?(?:job|jd|description|posting|role|resume))?(?:\s*\(\d+\))?[:\s-]+)+',
            '', text, flags=re.IGNORECASE
        )
        # Strip markdown formatting like bold **keyword** or *keyword* or `code`
        text = re.sub(r'[\*`]+', '', text)
        # Strip outer JSON brackets
        text = re.sub(r'^\[\s*|\s*\]$', '', text)

        # Fix errant comma splits inside compound terms before parsing
        text = re.sub(r'\bUnity\s*,\s*Catalog\b', 'Unity Catalog', text, flags=re.I)
        text = re.sub(r'\bData\s*,\s*Factory\b', 'Data Factory', text, flags=re.I)
        text = re.sub(r'\bDirect\s*,\s*Lake\b', 'Direct Lake', text, flags=re.I)
        text = re.sub(r'\bDelta\s*,\s*Lake\b', 'Delta Lake', text, flags=re.I)
        text = re.sub(r'\bPower\s*,\s*BI\b', 'Power BI', text, flags=re.I)
        text = re.sub(r'\bPalantir\s*,\s*Foundry\b', 'Palantir Foundry', text, flags=re.I)
        text = re.sub(r'\bMicrosoft\s*,\s*Fabric\b', 'Microsoft Fabric', text, flags=re.I)
        text = re.sub(r'\bAudit\s*,\s*Readiness\b', 'Audit Readiness', text, flags=re.I)
        text = re.sub(r'\bRepository\s*,\s*Governance\b', 'Repository Governance', text, flags=re.I)
        text = re.sub(r'\bDataset\s*,\s*Versioning\b', 'Dataset Versioning', text, flags=re.I)

        # 2. Replace numbered list markers like '1. ', '2) ', '[1]', '(1)' with commas
        text = re.sub(r'(?:^|\s+)(?:\d+[\.\)]|\[\d+\]|\(\d+\))\s+', ', ', text)

        # 3. Replace bullets, middle dots, and symbols with commas
        text = re.sub(r'[\r\n;|•●○▪▫■□◆◇◦∙⁃‣▶✓✔·⋅・\t]+', ', ', text)

        # 4. Replace dashes, slashes, pluses, and/& with spaces around them with commas (preserves CI/CD, C++)
        text = re.sub(r'\s+[\-\–\—\‒\―\/\\]\s+', ', ', text)
        text = re.sub(r'\s+\+\s+', ', ', text)
        text = re.sub(r'\s+(?:and|&)\s+', ', ', text, flags=re.IGNORECASE)

        # 5. Replace 2 or more whitespace characters with single space
        text = re.sub(r'\s{2,}', ' ', text)

        # 6. Only check space-separated splitting if there are no commas AND text is a long dump (>= 6 words)
        # Avoid splitting valid 2-4 word skill phrases (e.g. "Microsoft Fabric OneLake", "Azure Data Factory")
        if ',' not in text:
            raw_words = [w for w in text.strip().split() if w]
            if len(raw_words) >= 6:
                transformed = text
                # Protect quotes
                transformed = re.sub(r'["\']([^"\']+)["\']', lambda m: m.group(1).replace(' ', '_SPACE_'), transformed)
                # Protect known multi-word phrases
                for phrase in _KNOWN_MULTI_WORD_PHRASES:
                    pattern = r'\b' + re.escape(phrase) + r'\b'
                    transformed = re.sub(pattern, lambda m: m.group(0).replace(' ', '_SPACE_'), transformed, flags=re.IGNORECASE)
                # Split remaining spaces to commas
                transformed = re.sub(r'\s+', ', ', transformed)
                text = transformed.replace('_SPACE_', ' ')

        # Split on commas
        sub_items = re.split(r',+', text)

        for sub in sub_items:
            kw = sub.strip()
            # Strip leading bullets, symbols, dashes, quotes
            kw = re.sub(r'^[\s\-\*\•\·\●\▪\▫\◆\–\—\+]+', '', kw)
            kw = kw.strip(' "\'`;:[]{}')
            if kw and len(kw) > 1:
                lower = kw.lower()
                if lower not in seen:
                    seen.add(lower)
                    cleaned.append(kw)

    # Post-process through skills_cleaner for ecosystem integrity, stitching, and deduplication
    try:
        from skills_cleaner import clean_technical_skills_list
        return clean_technical_skills_list(cleaned)
    except Exception:
        return cleaned



def verify_dynamic_keywords(rewritten_json_output: dict, simplify_keywords: list) -> tuple[list, list]:
    """
    Dynamically checks the newly generated resume text using strict word boundaries,
    ensuring it exactly matches how keyword_matcher and Simplify read it.
    """
    simplify_keywords = sanitize_keywords_list(simplify_keywords)
    # Flatten the JSON values into a clean string pool
    content_pool = json.dumps(rewritten_json_output).lower()
    missing_gaps = []
    embedded = []
    
    for word in simplify_keywords:
        kw = word.lower().strip()
        if not kw:
            continue
            
        # If the item is a long sentence (> 5 words or > 40 chars), check if its core key terms appear
        if len(kw.split()) > 5 or len(kw) > 40:
            key_terms = [w for w in re.findall(r'\b[a-zA-Z0-9\+\#\.\-]{3,}\b', kw) 
                         if w.lower() not in ("with", "and", "the", "for", "from", "that", "this", "have", "been", "work", "team", "your", "their", "perform", "support", "across", "company", "member", "ownership", "goal", "customer", "expectations", "closely", "ensure", "meets", "delivers", "optimal", "consult", "complicated", "enhance", "expertise", "multiple", "several", "coordinate", "embrace", "opportunity", "expand", "both", "functionally", "technically", "scale", "maintain", "wide", "variety", "flexibility", "diverse", "geographically", "distributed")]
            
            matched_terms = [t for t in key_terms if t.lower() in content_pool]
            if key_terms and (len(matched_terms) / len(key_terms)) >= 0.35:
                embedded.append(word)
            else:
                missing_gaps.append(word)
            continue

        # Handle acronyms and parenthesized terms (e.g. "Kusto Query Language (KQL)")
        paren_match = re.match(r'^(.*?)\s*\((.*?)\)$', kw)
        if paren_match:
            full_part = paren_match.group(1).strip()
            abbr_part = paren_match.group(2).strip()
            if (full_part and re.search(r'\b' + re.escape(full_part) + r'\b', content_pool)) or \
               (abbr_part and re.search(r'\b' + re.escape(abbr_part) + r'\b', content_pool)) or \
               kw in content_pool:
                embedded.append(word)
                continue

        # Normal single/multi-word keyword
        escaped_word = re.escape(kw)
        if kw.endswith('.js') or '+' in kw or '.' in kw or '(' in kw:
            pattern = re.compile(r'(?:^|[^a-zA-Z0-9])' + escaped_word + r'(?:$|[^a-zA-Z0-9])')
        else:
            pattern = re.compile(r'\b' + escaped_word + r'\b')
            
        if pattern.search(content_pool):
            embedded.append(word)
        else:
            missing_gaps.append(word)
            
    if missing_gaps:
        print(f"[Rewriter] [FAIL] Guardrail Tripped! Missed keywords for this run: {missing_gaps}")
        return embedded, missing_gaps
        
    print("[Rewriter] [OK] 100% Dynamic Keyword Alignment Verified!")
    return embedded, []


def _check_keyword_coverage(resume: dict, keywords: list) -> tuple[list, list]:
    """Wrapper for verify_dynamic_keywords to maintain backwards compatibility."""
    return verify_dynamic_keywords(resume, keywords)
def _build_prompt(
    base_resume: dict,
    jd_text: str,
    missing_keywords: list,
    company: str,
    role: str,
    attempt: int,
    still_missing_from_last_attempt: Optional[list] = None,
    custom_bullets: str = "",
    keyword_contexts: Optional[dict[str, str]] = None,
) -> tuple[str, str]:
    """
    Build the system + user prompt for Gemini.
    Escalates strictness on retry attempts.
    """
    prompt_resume = {k: v for k, v in base_resume.items() if k != "_raw_text"}
    raw_text_context = ""
    if "_raw_text" in base_resume and base_resume["_raw_text"]:
        raw_text_context = f"\nORIGINAL UNFORMATTED RESUME TEXT:\n{base_resume['_raw_text']}\n"

    # User-specified custom bullet points to inject
    custom_bullets_section = ""
    if custom_bullets and custom_bullets.strip():
        custom_bullets_section = f"""
===================================================================
USER-SPECIFIED CUSTOM BULLETS & RESPONSIBILITIES TO INJECT:
===================================================================
{custom_bullets.strip()}

INSTRUCTION:
The user explicitly wants the above responsibilities/accomplishments integrated into their latest work experience bullets. 
Naturally weave, expand, and adapt them into high-impact, professional, active-voice bullet points for {role} at {company}.
"""

    context_section = ""
    if keyword_contexts:
        ctx_items = []
        for kw, ctx in keyword_contexts.items():
            if ctx and ctx.strip():
                ctx_items.append(f'- "{kw}": JD Context: "{ctx.strip()}"')
            else:
                ctx_items.append(f'- "{kw}"')
        if ctx_items:
            context_section = f"""
===================================================================
MISSING KEYWORDS WITH EXACT JOB DESCRIPTION CONTEXT:
===================================================================
Pay careful attention to the EXACT domain meaning and context in which these keywords appear in the job description:
{chr(10).join(ctx_items)}
Do NOT treat keywords generically or misapply their technical meaning.
"""

    kw_list_str = json.dumps(missing_keywords, indent=2)

    if attempt == 1 or not still_missing_from_last_attempt:
        missing_instruction = f"""
MISSING KEYWORDS TO INJECT ({len(missing_keywords)} total):
{kw_list_str}

{context_section}

Inject ALL of these keywords naturally across summary, skills, experience bullets, and projects.
Every single keyword must appear at least once in the rewritten output."""""
    else:
        still_missing_str = (
            json.dumps(still_missing_from_last_attempt, indent=2)
            if isinstance(still_missing_from_last_attempt, list)
            else str(still_missing_from_last_attempt)
        )
        missing_instruction = f"""
CRITICAL RETRY — ATTEMPT {attempt}:
The previous rewrite FAILED because the following keywords were STILL MISSING:
{still_missing_str}

You MUST explicitly inject every single one of the above keywords.
Add them directly into:
1. The "skills" list (add missing tools/technologies verbatim)
2. The "experience" bullet points (write bullets specifically demonstrating use of these tools)
3. The "summary" (incorporate key methodologies/frameworks)
"""

    from system_knowledge import brief as _brief
    system_prompt = _brief("Standard Rewriter") + f"""
You are a dynamic ATS Optimization Engine tailoring a candidate's resume for a brand-new job application.

DYNAMIC INPUT DATA:
- MASTER_PROFILE: {json.dumps(prompt_resume, indent=2, ensure_ascii=False)}
- MISSING_KEYWORDS_FROM_SIMPLIFY: {json.dumps(missing_keywords, indent=2)}

YOUR ARCHITECTURAL PROTOCOLS:

1. MANDATORY MULTI-ROLE PRESERVATION (DO NOT DELETE PREVIOUS JOBS):
You MUST preserve ALL work experience entries present in MASTER_PROFILE.
If MASTER_PROFILE contains multiple roles, your output "experience" array MUST contain ALL of them with their exact company names and dates.
Never drop, truncate, or omit past jobs from the candidate's history.

2. HARD SKILLS PRESERVATION & TECHNICAL ECOSYSTEM INTEGRITY:
You MUST preserve ALL primary hard technical skills (programming languages, databases, cloud infrastructure, frameworks, technical tools) from MASTER_PROFILE.
NEVER delete the candidate's core technical stack!
The "skills" array must ONLY contain concise technical tools (1 to 4 words each). NEVER put full sentences, duties, or descriptions into "skills".

CRITICAL TECHNICAL INTEGRITY & ACCURACY RULES:
- ZERO FRANKENSTEIN MASHUPS: Never combine distinct vendor ecosystems into hybrid names!
  • OneLake is Microsoft Fabric (storage engine); Unity Catalog and Delta Lake belong to Databricks. NEVER output "Databricks OneLake"!
  • Direct Lake is Power BI's semantic model storage mode in Microsoft Fabric, not a Cloud & DevOps platform. NEVER output "Azure (Direct Lake)".
  • Palantir Foundry is a standalone enterprise data & ontology platform.
  • AWS tools (S3, Glue, EMR, Athena, Redshift, Lambda) belong to AWS.
  • GCP tools (BigQuery, Dataflow, Dataproc, GCS, Vertex AI) belong to Google Cloud.
  • NEVER cross-contaminate vendors (no "AWS BigQuery", "Google Redshift", "Snowflake Unity Catalog").
- ZERO WORD FRAGMENTS & NEVER SPLIT COMPOUND TOOLS:
  Compound tools MUST be written as single multi-word items without internal commas:
  "Unity Catalog" (NEVER "Unity, Catalog")
  "Data Factory" (NEVER "Data, Factory")
  "Direct Lake" (NEVER "Direct, Lake")
  "Power BI" (NEVER "Power, BI")
  "Palantir Foundry" (NEVER "Palantir, Foundry")
  "Microsoft Fabric" (NEVER "Microsoft, Fabric")
  NEVER output single-word fragments like "Direct", "Lake", "Data", "Factory", "HR", "governance".
- ZERO DUPLICATE ENTRIES:
  Do NOT list both "Microsoft Azure" and "Azure" — pick "Microsoft Azure".
  Do NOT duplicate "Data Factory" or any other tool.
- JOB DESCRIPTION PRIORITY ALIGNMENT:
  Ensure all primary platforms and tools required by the job posting (e.g. PySpark, Palantir Foundry, Unity Catalog, AWS/GCP, GIS/Geospatial Data, Dataset Versioning, Repository Governance, Audit Readiness) are present in the skills array and demonstrated in experience bullets.

3. QUANTIFIED IMPACT & EVIDENCE-BACKED SENIORITY:
Every rewritten bullet MUST include concrete numbers, percentages, dollar amounts, scale metrics, or time/cost savings (e.g., "reduced query latency by 45%", "scaled throughput to 5M+ daily requests", "automated CI/CD pipelines saving 8 hours weekly", "cut cloud compute costs by $60K/year").
Avoid naked activity verbs ("built", "managed", "led", "assisted") without measurable scale or outcome.
Do NOT make unsubstantiated claims in the summary. Any major methodology or capability claimed in the summary MUST be grounded in a specific project or achievement in the experience bullets.

4. SUBSTANTIVE BULLETS & ZERO EMPTY BULLETS / PLACEHOLDERS:
Every bullet point MUST be a complete, professional, high-impact sentence (15 to 28 words).
NEVER output blank bullets, lone bullet symbols ("•"), incomplete phrases, or template placeholders (e.g. "[Company]", "[Metric]").
Eliminate generic filler ("passionate about delivering quality", "detail-oriented team player").
Vary action verbs across bullets — do NOT repeat the same opening verb (e.g. don't start multiple bullets with "Engineered" or "Implemented").

5. DATE AUTHENTICITY & CURRENT EMPLOYMENT:
Preserve authentic employment dates. For the candidate's most recent/current role, the date MUST specify "Present" (e.g., "2021 – Present" or "Jan 2022 – Present") unless the user explicitly specified a past departure date. Never leave a current role ending in the current year without "Present".

6. CROSS-SECTION CONSISTENCY:
Ensure 100% consistency between skills and experience: any primary technical tool highlighted in the experience bullets MUST also appear in the skills section, and vice versa.

7. MANDATORY BULLET COUNT RETENTION:
For EACH role in the experience section, output the EXACT same number of bullet points as present in the base resume. NEVER compress, truncate, or drop any accomplishments.

8. OUTPUT SCHEMATIC:
Return the updated resume strictly as a valid JSON object matching the exact keys and ALL experience roles of MASTER_PROFILE so the docx script runs smoothly.

JSON OUTPUT FORMAT (return all experiences from MASTER_PROFILE):
{{
  "target_role": "A generic, professional version of the job title matching {role}",
  "summary": "2-4 sentence professional summary targeting {role} at {company}",
  "skills": ["skill1", "skill2", ...],
  "experience": [
    {{
      "title": "Role Title",
      "company": "Exact Company Name from MASTER_PROFILE", 
      "dates": "Exact Dates from MASTER_PROFILE",
      "location": "Location or Remote",
      "bullets": ["bullet1", "bullet2", ...]
    }}
  ],
  "projects": [
    {{
      "name": "string",
      "tech_stack": ["string"],
      "description": "string",
      "url": "string"
    }}
  ]
}}"""

    user_prompt = f"""TARGET: {role} at {company}

{missing_instruction}

{custom_bullets_section}

JOB DESCRIPTION:
{jd_text}

BASE RESUME:
{json.dumps(prompt_resume, indent=2, ensure_ascii=False)}
{raw_text_context}

IMPORTANT: Before returning, verify every single missing keyword appears in your output.
Return ONLY valid JSON now."""

    return system_prompt, user_prompt


def rewrite_resume(
    base_resume: dict,
    jd_text: str,
    missing_keywords: list,
    company: str,
    role: str,
    max_retries: int = 3,
    custom_bullets: str = "",
    keyword_contexts: Optional[dict[str, str]] = None,
) -> dict:
    """
    Rewrite the resume to inject ALL missing keywords using Gemini.

    Runs up to max_retries attempts with escalating strictness:
    - Attempt 1: inject all missing keywords + custom experience bullets
    - Attempt 2: strict retry targeting only still-missing keywords
    - Attempt 3: maximum urgency, manual injection fallback

    Returns:
        Merged resume dict with rewritten content + original metadata.
    """
    client = _get_gemini_client()
    missing_keywords = sanitize_keywords_list(missing_keywords)

    if not missing_keywords and not (custom_bullets and custom_bullets.strip()):
        print("[Rewriter] No missing keywords or custom bullets — returning base resume unchanged")
        return base_resume

    from gemini_client import get_candidate_models, record_model_failure, record_model_success
    still_missing = None
    last_valid_resume = None

    for attempt in range(1, max_retries + 1):
        system_prompt, user_prompt = _build_prompt(
            base_resume=base_resume,
            jd_text=jd_text,
            missing_keywords=missing_keywords,
            company=company,
            role=role,
            attempt=attempt,
            still_missing_from_last_attempt=still_missing,
            custom_bullets=custom_bullets,
            keyword_contexts=keyword_contexts,
        )

        model_succeeded = False
        data = None
        candidate_models = get_candidate_models()
        for model in candidate_models:
            for m_retry in range(2):
                print(f"[Rewriter] Attempt {attempt}/{max_retries} with {model} (try {m_retry+1})...")
                print(f"[Rewriter] Target: {len(missing_keywords)} keywords to inject")

                try:
                    from gemini_client import get_standard_genai_config, extract_clean_text
                    cfg = get_standard_genai_config(
                        model_name=model,
                        max_output_tokens=8192,
                        temperature=0.35 if attempt == 1 else 0.25,
                        top_p=0.9,
                        is_json=True,
                    )
                    response = client.models.generate_content(
                        model=model,
                        contents=[
                            types.Content(
                                role="user",
                                parts=[types.Part(text=system_prompt + "\n\n" + user_prompt)],
                            )
                        ],
                        config=cfg,
                    )

                    raw_text = extract_clean_text(response)
                    if not raw_text:
                        raise ValueError(f"Model {model} returned empty text")
                    cleaned = _clean_json_response(raw_text)
                    data = json.loads(cleaned)
                    record_model_success(model)

                    if not _validate_resume_structure(data):
                        raise ValueError(f"Missing required keys. Got: {list(data.keys())}")

                    model_succeeded = True
                    break
                except Exception as e:
                    record_model_failure(model, e)
                    err_str = str(e).upper()
                    print(f"[Rewriter] Model {model} (try {m_retry+1}) note: {e}")
                    if "503" in err_str or "UNAVAILABLE" in err_str or "HIGH DEMAND" in err_str or "OVERLOADED" in err_str or "504" in err_str or "DEADLINE" in err_str:
                        if m_retry == 0:
                            time.sleep(0.8)
                            continue
                        keys = get_all_gemini_keys()
                        if len(keys) > 1:
                            rotate_key(reason=f"Rewriter 503/504 Failover ({model})")
                            client = _get_gemini_client()
                        break
                    elif is_quota_error(e):
                        keys = get_all_gemini_keys()
                        if len(keys) > 1:
                            rotate_key(reason=f"Rewriter Failover ({model})")
                            client = _get_gemini_client()
                        break
                    else:
                        break
            if model_succeeded:
                break

        if not model_succeeded or not data:
            print(f"[Rewriter] All candidate models busy on attempt {attempt}. Rotating key and backing off...")
            keys = get_all_gemini_keys()
            if len(keys) > 1:
                rotate_key(reason=f"Rewriter attempt {attempt} all models busy")
                client = _get_gemini_client()
            time.sleep(min(1.5 * attempt, 4.0))
            continue

        try:
            # Merge with original resume (preserve contact, education, certifications, etc.)
            merged = dict(base_resume)
            merged.update(data)
            for k in ("education", "certifications", "contact", "name", "projects"):
                if k in base_resume and (k not in merged or not merged[k]):
                    merged[k] = base_resume[k]
            merged.pop("_raw_text", None)

            # Guarantee all experiences from base_resume are preserved
            base_exp = base_resume.get("experience", [])
            rewritten_exp = merged.get("experience", [])
            existing_companies = {e.get("company", "").lower().strip() for e in rewritten_exp if isinstance(e, dict)}
            for orig_e in base_exp:
                orig_comp = orig_e.get("company", "").lower().strip()
                if orig_comp not in existing_companies:
                    t_show = orig_e.get("title") or orig_e.get("role") or "Data Engineer"
                    print(f"[Rewriter] Retaining missing past experience: {t_show} at {orig_e.get('company')}")
                    rewritten_exp.append(orig_e)

            # Ensure every experience entry has valid non-None title and role
            for exp in rewritten_exp:
                if isinstance(exp, dict):
                    c_name = exp.get("company", "").strip().lower()
                    if not exp.get("title") or not exp.get("role"):
                        for orig_e in base_exp:
                            if orig_e.get("company", "").strip().lower() == c_name:
                                t_val = orig_e.get("title") or orig_e.get("role")
                                if t_val:
                                    if not exp.get("title"):
                                        exp["title"] = t_val
                                    if not exp.get("role"):
                                        exp["role"] = t_val
                                break
                    if not exp.get("title"):
                        exp["title"] = exp.get("role") or "Data Engineer"
                    if not exp.get("role"):
                        exp["role"] = exp.get("title") or "Data Engineer"


            # Clean skills array: remove full sentences or duties and extract atomic skills
            cleaned_skills = []
            sentence_skills = []
            for s in merged.get("skills", []):
                s_str = str(s).strip()
                words = s_str.split()
                if len(words) > 4 or s_str.endswith(".") or (words and words[0].lower() in (
                    "perform", "design", "collaborate", "coordinate", "execute", "debug",
                    "plan", "maintain", "build", "work", "support", "embrace", "implement", "develop"
                )):
                    sentence_skills.append(s_str.rstrip("."))
                    tech_tokens = (
                        "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "Go", "Rust", "SQL", "HTML", "CSS", "Bash",
                        "React", "React Native", "Vue", "Angular", "Next.js", "Node.js", "Express", "FastAPI", "Django", "Spring Boot",
                        "PostgreSQL", "MySQL", "MongoDB", "Redis", "Elasticsearch", "Snowflake", "BigQuery", "Databricks", "Spark",
                        "AWS", "Azure", "GCP", "Docker", "Kubernetes", "Terraform", "CI/CD", "Jenkins", "GitHub Actions", "Git",
                        "Agile", "Scrum", "REST APIs", "GraphQL", "Microservices", "Salesforce", "HubSpot", "Jira", "Tableau", "Power BI"
                    )
                    for token in tech_tokens:
                        if token.lower() in s_str.lower() and token not in cleaned_skills:
                            cleaned_skills.append(token)
                else:
                    if s_str not in cleaned_skills:
                        cleaned_skills.append(s_str)

            # ── HARD MAIN SKILLS PRESERVATION (Never delete candidate's core technical tools) ──
            SOFT_SKILLS = {
                "team player", "communication", "leadership", "critical thinking", "problem solving",
                "cross-functional collaboration", "agile methodology", "time management", "detail-oriented",
                "mentorship", "adaptability", "presentation skills", "stakeholder management",
                "strategic planning", "creativity", "work ethic", "organizational skills",
                "decision making", "interpersonal skills", "multitasking", "collaboration", "negotiation",
                "conflict resolution", "analytical thinking", "active listening", "emotional intelligence"
            }
            base_skills = [str(s).strip() for s in base_resume.get("skills", []) if s and str(s).strip()]
            final_skills = list(base_skills)
            final_skills_lower = {s.lower() for s in final_skills}

            # Add newly rewritten technical skills from the job description
            for s in cleaned_skills:
                s_clean = s.strip()
                if s_clean.lower() not in final_skills_lower and len(s_clean.split()) <= 4:
                    final_skills.append(s_clean)
                    final_skills_lower.add(s_clean.lower())

            for kw in (missing_keywords or []):
                kw_clean = str(kw).strip()
                if len(kw_clean.split()) <= 3 and kw_clean.lower() not in final_skills_lower:
                    final_skills.append(kw_clean)
                    final_skills_lower.add(kw_clean.lower())

            # Weave any stray sentence responsibilities into the latest role bullets
            if sentence_skills and rewritten_exp:
                latest_bullets = rewritten_exp[0].get("bullets", [])
                for sent in sentence_skills:
                    if not any(sent.lower()[:30] in b.lower() for b in latest_bullets):
                        clean_b = sent[0].upper() + sent[1:]
                        if not clean_b.endswith("."):
                            clean_b += "."
                        latest_bullets.append(clean_b)
                rewritten_exp[0]["bullets"] = latest_bullets

            # Bullet sanitization across all roles (purge broken/empty bullets, ensure complete sentences)
            for exp_entry in rewritten_exp:
                raw_bullets = exp_entry.get("bullets", [])
                clean_b_list = []
                for b in raw_bullets:
                    if not b or not isinstance(b, str):
                        continue
                    b_clean = b.strip()
                    b_clean = re.sub(r'^[•·▪▸►\*\-]\s*', '', b_clean)
                    b_clean = re.sub(r'^\d+[\.\)]\s*', '', b_clean).strip()
                    if len(b_clean) < 20 or len(b_clean.split()) < 4:
                        continue
                    if b_clean and b_clean[0].islower():
                        b_clean = b_clean[0].upper() + b_clean[1:]
                    if b_clean and not b_clean.endswith(('.', '!', '?')):
                        b_clean += '.'
                    if b_clean not in clean_b_list:
                        clean_b_list.append(b_clean)
                if not clean_b_list and exp_entry.get("company"):
                    for orig in base_exp:
                        if orig.get("company") == exp_entry.get("company"):
                            clean_b_list = orig.get("bullets", [])
                            break
                exp_entry["bullets"] = clean_b_list

            # ── CROSS-SECTION CONSISTENCY (Sync technical tools mentioned in bullets into skills) ──
            TECH_VOCAB = (
                "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "Go", "Rust", "SQL", "HTML", "CSS", "Bash",
                "React", "React Native", "Vue", "Angular", "Next.js", "Node.js", "Express", "FastAPI", "Django", "Spring Boot",
                "PostgreSQL", "MySQL", "MongoDB", "Redis", "Elasticsearch", "Snowflake", "BigQuery", "Redshift", "Databricks", "Spark", "PySpark",
                "AWS", "Azure", "GCP", "Docker", "Kubernetes", "Terraform", "Ansible", "CI/CD", "Jenkins", "GitHub Actions", "Git",
                "Kafka", "Airflow", "dbt", "GraphQL", "REST APIs", "Microservices", "Salesforce", "HubSpot", "Tableau", "Power BI"
            )
            all_bullets_str = " ".join(" ".join(e.get("bullets", [])) for e in rewritten_exp).lower()
            for tech in TECH_VOCAB:
                if re.search(r'\b' + re.escape(tech.lower()) + r'\b', all_bullets_str):
                    if tech.lower() not in final_skills_lower:
                        final_skills.append(tech)
                        final_skills_lower.add(tech.lower())

            merged["skills"] = final_skills

            # ── DATE & LOCATION PRESERVATION & NORMALIZATION ──
            for i, exp_entry in enumerate(rewritten_exp):
                # 1. Backfill dates if omitted by LLM
                dates = str(exp_entry.get("dates") or exp_entry.get("date") or exp_entry.get("period") or exp_entry.get("duration") or "").strip()
                if not dates:
                    # Match by company in base_exp
                    c_name = exp_entry.get("company", "").strip().lower()
                    for orig_e in base_exp:
                        orig_c = orig_e.get("company", "").strip().lower()
                        if orig_c and (orig_c in c_name or c_name in orig_c):
                            dates = str(orig_e.get("dates") or orig_e.get("date") or "").strip()
                            if not exp_entry.get("location"):
                                exp_entry["location"] = orig_e.get("location", "")
                            break
                    # If still empty, match by index
                    if not dates and i < len(base_exp):
                        dates = str(base_exp[i].get("dates") or base_exp[i].get("date") or "").strip()
                        if not exp_entry.get("location"):
                            exp_entry["location"] = base_exp[i].get("location", "")

                if i == 0 and dates:
                    if re.search(r'[-–—]\s*202[4-6]$', dates.strip()) and not re.search(r'\b(present|current)\b', dates, re.IGNORECASE):
                        start_part = re.split(r'[-–—]', dates)[0].strip()
                        dates = f"{start_part} – Present"
                if " - " in dates:
                    dates = dates.replace(" - ", " – ")
                exp_entry["dates"] = dates

                # Also ensure location is backfilled if missing
                if not exp_entry.get("location"):
                    c_name = exp_entry.get("company", "").strip().lower()
                    for orig_e in base_exp:
                        orig_c = orig_e.get("company", "").strip().lower()
                        if orig_c and (orig_c in c_name or c_name in orig_c):
                            exp_entry["location"] = orig_e.get("location", "")
                            break

            merged["experience"] = rewritten_exp

            # Verify keyword coverage
            embedded, still_missing = _check_keyword_coverage(merged, missing_keywords)
            coverage_pct = round(len(embedded) / len(missing_keywords) * 100) if missing_keywords else 100

            print(f"[Rewriter] Coverage: {len(embedded)}/{len(missing_keywords)} keywords embedded ({coverage_pct}%)")

            if still_missing:
                print(f"[Rewriter] Still missing ({len(still_missing)}): {still_missing[:8]}"
                      + (f"... +{len(still_missing)-8} more" if len(still_missing) > 8 else ""))
            else:
                print(f"[Rewriter] [OK] All {len(missing_keywords)} keywords successfully embedded!")

            last_valid_resume = merged

            # If we hit 90%+ coverage or all keywords embedded, we're done
            if coverage_pct >= 90 or not still_missing:
                return merged

            # If coverage is < 90%, retry
            if attempt < max_retries:
                print(f"[Rewriter] Coverage {coverage_pct}% < 90%. Retrying with stricter prompt...")
                time.sleep(1)
                continue

        except Exception as e:
            print(f"[Rewriter] Attempt {attempt}/{max_retries} processing error: {e}")
            if attempt < max_retries:
                time.sleep(0.5)
            continue

    # All retries exhausted — do a final manual injection pass
    if last_valid_resume and still_missing:
        print(f"[Rewriter] Max retries reached. Manually injecting {len(still_missing)} remaining keywords...")
        last_valid_resume = _manual_keyword_injection(last_valid_resume, still_missing)

    if last_valid_resume:
        # Final coverage check
        embedded, final_missing = _check_keyword_coverage(last_valid_resume, missing_keywords)
        coverage_pct = round(len(embedded) / len(missing_keywords) * 100) if missing_keywords else 100
        print(f"[Rewriter] Final coverage: {coverage_pct}% ({len(embedded)}/{len(missing_keywords)} keywords)")
        return last_valid_resume

    print("[Rewriter] ⚠️ All Gemini models experienced sustained high demand (503). Applying deterministic keyword injection fallback.")
    import copy
    fallback_resume = _manual_keyword_injection(copy.deepcopy(base_resume), missing_keywords or [])
    fallback_resume.pop("_raw_text", None)
    return fallback_resume


def _manual_keyword_injection(resume: dict, still_missing: list) -> dict:
    """
    Force-injects remaining short items directly into skills array matching
    the structural requirements of your base resume profile.
    Long phrases (> 3 words) are ignored to prevent bizarre skills.
    """
    if "skills" not in resume or not isinstance(resume["skills"], list):
        resume["skills"] = []
        
    for kw in still_missing:
        # Ignore long sentences/phrases that Simplify extracted but the LLM couldn't weave in
        if len(kw.split()) > 3:
            print(f"[Rewriter] Skipping manual injection for long phrase: '{kw}'")
            continue
            
        if kw not in resume["skills"]:
            resume["skills"].append(kw)
            
    return resume


if __name__ == "__main__":
    """Quick test of the rewriter."""
    import sys

    resume_path = os.path.join(os.path.dirname(__file__), "base_resume.json")
    if not os.path.exists(resume_path):
        print("ERROR: base_resume.json not found. Run pdf_to_resume.py first.")
        sys.exit(1)

    with open(resume_path, "r", encoding="utf-8") as f:
        base_resume = json.load(f)

    test_jd = """
    Senior Full Stack Engineer — React, TypeScript, GraphQL, Node.js, PostgreSQL, 
    Redis, AWS, Docker, Kubernetes, CI/CD, REST APIs, Agile, Microservices.
    """
    test_missing = ["GraphQL", "Kubernetes", "Redis", "CI/CD", "Microservices"]

    result = rewrite_resume(base_resume, test_jd, test_missing, "TestCo", "Senior Engineer")
    print("\n--- SUMMARY ---")
    print(result.get("summary"))
    print("\n--- SKILLS ---")
    print(result.get("skills"))
