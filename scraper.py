"""
scraper.py — Job Description scraper using Playwright + BeautifulSoup
Supports: LinkedIn, Lever, Greenhouse, Workday, Wellfound, and generic ATS portals.
"""
import asyncio
import re
import sys
from typing import Optional
from bs4 import BeautifulSoup

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# Platform-specific selectors for clean JD extraction
PLATFORM_SELECTORS = {
    "linkedin.com": {
        "jd": [
            ".jobs-description__content",
            ".job-view-layout__content",
            ".jobs-box__html-content",
            "[class*='description__text']",
        ],
        "title": [".jobs-unified-top-card__job-title", "h1.t-24"],
        "company": [".jobs-unified-top-card__company-name", ".topcard__org-name-link"],
    },
    "lever.co": {
        "jd": [".content", ".posting-page .section-wrapper"],
        "title": [".posting-headline h2"],
        "company": [".posting-headline .posting-category"],
    },
    "greenhouse.io": {
        "jd": ["#content", ".content"],
        "title": ["h1.app-title"],
        "company": [".company-name"],
    },
    "myworkdayjobs.com": {
        "jd": ["[data-automation-id='jobPostingDescription']"],
        "title": ["[data-automation-id='jobPostingHeader']"],
        "company": ["[data-automation-id='company']"],
    },
    "workday.com": {
        "jd": ["[data-automation-id='jobPostingDescription']"],
        "title": ["[data-automation-id='jobPostingHeader']"],
        "company": [],
    },
    "wellfound.com": {
        "jd": [".job-description", ".styles_description__"],
        "title": ["h1"],
        "company": [".styles_company__"],
    },
    "ashbyhq.com": {
        "jd": [
            "[class*='ashby-job-posting-description']",
            "[class*='descriptionText']",
            "[class*='ashby-job-posting-right-pane']",
            "div[class*='ashby-job-posting-description-contain']",
            "div[class*='JobPosting']",
            "div[class*='jobPosting']",
            "div[class*='ashby-job-posting']",
            "div[class*='job-description']",
            "main",
            "#app",
        ],
        "title": ["h1", "h1[class*='title']", "title"],
        "company": ["h2", "[class*='company']", "[class*='organization']"],
    },
    "notion.site": {
        "jd": ["main", ".notion-scroller", ".notion-page-content", "body"],
        "title": ["h1.notion-header__title", "h1", "title"],
        "company": [".notion-header__company"],
    },
    "notion.so": {
        "jd": ["main", ".notion-scroller", ".notion-page-content", "body"],
        "title": ["h1.notion-header__title", "h1", "title"],
        "company": [".notion-header__company"],
    },
    "smartrecruiters.com": {
        "jd": [".job-sections", "[class*='job-description']"],
        "title": ["h1.job-title"],
        "company": ["[class*='company-name']"],
    },
    "icims.com": {
        "jd": [".iCIMS_JobContent"],
        "title": ["h1.iCIMS_Header"],
        "company": [],
    },
    "indeed.com": {
        "jd": [
            "#jobDescriptionText",
            ".jobsearch-jobDescriptionText",
            ".jobsearch-JobComponent-description",
            "div[id*='jobDescriptionText']",
        ],
        "title": [
            "h1.jobsearch-JobInfoHeader-title",
            "h1[data-testid='jobsearch-JobInfoHeader-title']",
            ".jobsearch-JobInfoHeader-title",
            "h1",
        ],
        "company": [
            "[data-testid='inlineHeader-companyName']",
            "div[data-company-name='true']",
            ".jobsearch-InlineCompanyRating-companyHeader",
            "span[data-testid='company-name']",
            ".jobsearch-CompanyInfoContainer",
        ],
    },
}

GENERIC_JD_SELECTORS = [
    "main", "article", ".job-description", "#job-description",
    "[class*='description']", "[class*='job-details']", "[id*='description']",
    ".posting-content", ".job-content", "#jobDescriptionText",
]


def detect_platform(url: str) -> Optional[str]:
    """Detect which ATS platform the URL belongs to."""
    for platform in PLATFORM_SELECTORS:
        if platform in url:
            return platform
    return None


def sanitize_jd_url(url: str) -> str:
    """
    Strip login-redirect segments and auth/tracking query params from ATS URLs
    so the scraper hits the actual job posting, not a login or application form.

    Examples fixed:
      iCIMS:  /jobs/9070/data-analytics-engineer/candidate?from=login&csrf=... → /jobs/9070/data-analytics-engineer
      Generic: ?from=login&token=xxx&redirect=... → base URL only
    """
    from urllib.parse import urlparse, urlencode, parse_qs

    # Path segments that indicate an application/login page, not the JD itself
    PATH_JUNK_SEGMENTS = (
        "/candidate", "/apply", "/application", "/login", "/submit",
        "/confirm", "/register", "/auth",
    )
    # Query params that signal a redirect/session, not the JD content
    AUTH_PARAMS = {
        "from", "csrf", "hashed", "uploadresume", "token", "redirect",
        "session", "returnurl", "returnto", "state", "nonce", "code",
    }

    parsed = urlparse(url)
    path = parsed.path

    # Strip trailing junk path segments (e.g. /candidate, /apply)
    for seg in PATH_JUNK_SEGMENTS:
        if path.lower().endswith(seg):
            path = path[: -len(seg)]
            break  # Only strip one segment at a time; re-check iteratively
        # Also handle mid-path: /jobs/123/title/candidate → /jobs/123/title
        idx = path.lower().find(seg + "/")
        if idx >= 0:
            path = path[:idx]
            break

    # Strip auth/tracking query params
    qs = parse_qs(parsed.query, keep_blank_values=False)
    clean_qs = {k: v for k, v in qs.items() if k.lower() not in AUTH_PARAMS}
    clean_query = urlencode(clean_qs, doseq=True)

    # Canonicalize Indeed URLs to direct clean /viewjob?jk=... format
    if "indeed." in parsed.netloc.lower():
        jk_match = re.search(r'[?&](?:jk|vjk)=([a-zA-Z0-9_-]+)', url) or re.search(r'/(?:viewjob|rc/clk)\?jk=([a-zA-Z0-9_-]+)', url)
        if jk_match:
            clean_url = f"{parsed.scheme}://{parsed.netloc}/viewjob?jk={jk_match.group(1)}"
            if clean_url != url:
                print(f"[Scraper] Indeed URL canonicalized: {url} → {clean_url}")
            return clean_url

    # Rebuild URL
    clean_url = parsed._replace(path=path, query=clean_query).geturl()
    if clean_url != url:
        print(f"[Scraper] URL sanitized: {url} → {clean_url}")
    return clean_url


def clean_text(text: str) -> str:
    """Remove excess whitespace, unicode artifacts, and normalize text."""
    if not text:
        return ""
    # Normalize whitespace
    text = re.sub(r'\r\n|\r', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    # Remove unicode artifacts
    text = text.replace('\u00a0', ' ')
    text = text.replace('\u2019', "'")
    text = text.replace('\u2018', "'")
    text = text.replace('\u201c', '"')
    text = text.replace('\u201d', '"')
    text = text.replace('\u2013', '-')
    text = text.replace('\u2014', '-')

    # Strip short EEOC / Legal Disclaimer / Form Field noise lines (< 150 chars)
    clean_lines = []
    for line in text.split('\n'):
        l_lower = line.lower().strip()
        if len(line) < 150 and any(noise in l_lower for noise in [
            "equal opportunity employer", "affirmative action", "veteran status",
            "paperwork reduction act", "executive order", "readjustment assistance",
            "vietnam era", "race, color, religion", "sexual orientation", "gender identity",
            "disability status", "cover letter drag", "gender select", "profile education add",
            "experience add resume", "personal information first"
        ]):
            continue
        clean_lines.append(line)

    return "\n".join(clean_lines).strip()


def clean_role_title(role: str, company: str = "") -> str:
    """Clean job role title by removing parenthetical suffixes, brackets, location tags, ATS noise words, etc."""
    if not role or not role.strip():
        return ""
    
    # 1. Remove bracketed / parenthetical text e.g. (Databricks), [Remote], (AI/ML)
    role = re.sub(r'[\(\[\{].*?[\)\]\}]', '', role)
    
    # 2. Handle prefix noise like 'Job Application for AI Engineer'
    role = re.sub(r'^(?:job application for|job posting for|opening for|hiring for|apply for)\s+', '', role, flags=re.IGNORECASE)
    
    # 3. Handle 'Role at Company' or 'Role @ Company'
    role = re.split(r'\s+(?:at|@)\s+', role, flags=re.IGNORECASE)[0]
    
    # 4. Handle pipes/dashes: 'AI Engineer | Careers | Tradeify' -> 'AI Engineer'
    parts = [p.strip() for p in re.split(r'\s*[|•–—]\s*', role) if p.strip()]
    noise_words = {
        'careers', 'jobs', 'job', 'opportunities', 'hiring', 'apply', 'openings',
        'working at', 'overview', 'job description', 'lever', 'greenhouse', 'ashby',
        'workday', 'smartrecruiters', 'linkedin', 'join us', 'career', 'employment',
        'recruitment', 'work with us', 'portal'
    }
    valid_parts = []
    for p in parts:
        p_clean = p.strip(' -–—|/,:;')
        if p_clean.lower() in noise_words:
            continue
        if company and p_clean.lower() == company.lower():
            continue
        valid_parts.append(p_clean)
    
    role = valid_parts[0] if valid_parts else (parts[0] if parts else role)
    
    # 5. Remove trailing suffixes like '- Remote', ' - Full Time', ' - US'
    role = re.sub(r'\s*[-–—|/]\s*(?:remote|hybrid|onsite|full[- ]?time|contract|part[- ]?time|intern|internship|us|usa|uk|canada|emea|latam|apac|tier\s*\d+|l\d+|level\s*\d+|requisition\s*#?\s*\d+|req\s*#?\s*\d+|req\d+|job\s*id\s*\d+|careers?).*$', '', role, flags=re.IGNORECASE)
    
    # 5b. Remove trailing corporate leveling/contractor classification codes (e.g. 'Con II', 'Con I', 'Cons II', 'IC4')
    role = re.sub(r'\s*[-–—|/,]?\s*\b(?:con|cons|consultant|tier|grade|band|ic)\s*(?:i{1,3}|iv|v|\d+)\b.*$', '', role, flags=re.IGNORECASE)
    
    # 6. Strip leftover punctuation, brackets, quotes, braces, and spaces
    role = re.sub(r'\s+', ' ', role).strip(' -–—|/,:;\'"{}()[]')
    
    return role.strip()


def validate_jd_extraction(text: str) -> tuple[bool, str]:
    """
    Gate that catches bot-block/error pages or cookie notices masquerading as JD content.
    Returns (is_valid, reason).
    """
    stripped = text.strip()
    if len(stripped) < 500:
        return False, (
            f"Extracted only {len(stripped)} characters — suspiciously short for a real JD. "
            "The site likely returned a bot-block or error page instead of the job description."
        )

    text_lower = stripped.lower()

    # Reject cookie consent banners masquerading as JD text
    cookie_signatures = [
        "necessary cookies help make a website usable",
        "when you visit any website, it may store or retrieve information on your browser",
        "strictly necessary cookies",
        "we use cookies to personalise content",
        "opt-out of certain cookies",
        "cookie preference",
        "manage consent preferences",
    ]
    if any(sig in text_lower for sig in cookie_signatures):
        return False, "Extracted text matches a cookie consent policy banner rather than job description content."

    # Real bot-block error pages are short (< 2000 chars) and contain explicit blocking phrases
    if len(stripped) < 2000:
        ERROR_SIGNATURES = [
            "403 forbidden", "access denied", "just a moment...",
            "enable javascript to continue", "verify you are human",
            "please verify you are a human", "checking your browser before accessing",
            "attention required! | cloudflare", "error 403", "you have been blocked",
            "security check to continue", "human verification",
            "temporary unavailable", "502 bad gateway", "page not found", "404 not found"
        ]
        for sig in ERROR_SIGNATURES:
            if sig in text_lower:
                return False, f"Content matches a known error/bot-block pattern: '{sig}'"

    return True, "OK"


def validate_role_title(role: str) -> tuple[bool, str]:
    """Check if the extracted role title looks like a real job title, not a template or error page."""
    if not role or len(role.strip()) < 3:
        return False, "Role title is too short or empty."

    role_lower = role.strip().lower()

    # Reject code syntax, templates, Angular expressions, or unrendered variables
    BAD_PATTERNS = [
        "{{", "}}", "${", "replace(", "profiledetails", "errormessage", "welcometitle",
        "null", "undefined", "function", "==", "!=", "?", "<", ">",
        "already applied", "quick apply", "apply for this job", "apply now"
    ]
    for bad in BAD_PATTERNS:
        if bad in role_lower:
            return False, f"Role title contains template or code pattern: '{bad}'"

    # Must contain real letters (genuine words)
    if not re.search(r'[a-zA-Z]{3,}', role):
        return False, "Role title contains no genuine words."

    BOT_ROLE_TITLES = {
        "human verification", "access denied", "just a moment",
        "403 forbidden", "error", "captcha", "attention required",
        "security check", "checking your browser", "please wait",
        "page not found", "404", "502", "loading", "redirecting",
        "verification required", "login", "sign in", "signin",
        "cookie", "cookies", "privacy policy"
    }
    for bad in BOT_ROLE_TITLES:
        if bad in role_lower:
            return False, f"Role title '{role}' looks like a bot-block or system page, not a real job title."

    return True, "OK"



def extract_company_from_url(url: str) -> str:
    """Try to extract company name from URL."""
    # lever: jobs.lever.co/company/role
    lever = re.search(r'lever\.co/([^/]+)', url)
    if lever:
        return lever.group(1).replace('-', ' ').title()
    
    # greenhouse: boards.greenhouse.io/company
    greenhouse = re.search(r'greenhouse\.io/([^/]+)', url)
    if greenhouse:
        return greenhouse.group(1).replace('-', ' ').title()
    
    # wellfound: wellfound.com/company/company-name/jobs/role
    wellfound = re.search(r'wellfound\.com/company/([^/]+)', url)
    if wellfound:
        return wellfound.group(1).replace('-', ' ').title()
    
    # ashby: jobs.ashbyhq.com/company/role
    ashby = re.search(r'ashbyhq\.com/([^/]+)', url)
    if ashby:
        return ashby.group(1).replace('-', ' ').title()
    
    # notion: company.notion.site/role
    notion = re.search(r'https?://([^/]+)\.notion\.(?:site|so)', url)
    if notion:
        name = notion.group(1).replace('-', ' ').title()
        if name.lower().endswith("ai"):
            name = name[:-2].strip().title()
        if name and name.lower() != "www":
            return name
    
    # adp: myjobs.adp.com/company/cx/...
    adp = re.search(r'myjobs\.adp\.com/([^/]+)', url)
    if adp:
        c_slug = adp.group(1)
        if "wwt" in c_slug.lower():
            return "World Wide Technology (WWT)"
        clean_name = re.sub(r'^confidential', '', c_slug, flags=re.I).replace('-', ' ').title().strip()
        if clean_name:
            return clean_name

    # hiringcafe: hiringcafe.com/job/data-architect-pythian-united-states-u5oaoprwa4zazma8
    hiringcafe = re.search(r'hiringcafe\.com/job/([a-z0-9-]+)', url.lower())
    if hiringcafe:
        slug = hiringcafe.group(1)
        slug_parts = slug.split('-')
        if len(slug_parts) >= 3 and len(slug_parts[-1]) >= 8:
            slug_parts = slug_parts[:-1]
        loc_words = {
            "united", "states", "usa", "us", "remote", "hybrid", "onsite",
            "california", "texas", "new", "york", "ohio", "florida", "georgia",
            "illinois", "virginia", "washington", "full", "time", "part", "east", "west",
            "canada", "toronto", "vancouver", "ontario", "montreal", "quebec", "alberta", "british", "columbia",
            "uk", "kingdom", "london", "germany", "berlin", "india", "bangalore", "mumbai",
            "australia", "sydney", "melbourne", "europe", "emea", "apac", "latam",
            "global", "worldwide", "country", "city", "north", "south", "america"
        }
        filtered = [p for p in slug_parts if p not in loc_words]
        if filtered:
            res = filtered[-1]
            if res.lower() == "energyhub":
                return "EnergyHub"
            return res.title()

    # rippling: ats.rippling.com/company-name/jobs/... or rippling.com/company-name/jobs/...
    rippling = re.search(r'rippling\.com/([^/]+)', url.lower())
    if rippling:
        c_slug = rippling.group(1).replace('-', ' ').strip()
        if c_slug and c_slug not in ("ats", "jobs", "recruiting", "company"):
            if c_slug.lower() == "harborcompliance":
                return "Harbor Compliance"
            c_slug = re.sub(r'([a-z])([A-Z])', r'\1 \2', c_slug)
            return c_slug.title()

    # indeed: indeed.com/cmp/company-name
    indeed_cmp = re.search(r'indeed\.[a-z.]+/cmp/([a-z0-9-]+)', url.lower())
    if indeed_cmp:
        return indeed_cmp.group(1).replace('-', ' ').title()

    # generic: extract domain, but ignore aggregator job board domains
    AGGREGATOR_DOMAINS = {"hiringcafe", "indeed", "ziprecruiter", "linkedin", "dice", "glassdoor", "builtin", "handshake", "careerbuilder", "monster", "simplyhired", "jobvite", "rippling", "ats"}
    domain = re.search(r'https?://(?:www\.|jobs\.|myjobs\.|ats\.)?([^./]+)', url)
    if domain and domain.group(1).lower() not in AGGREGATOR_DOMAINS:
        return domain.group(1).replace('-', ' ').title()
    
    return "Target Company"


def fetch_notion_via_api(url: str) -> Optional[dict]:
    """Instant 200ms REST API fetch for Notion pages (.notion.site or .notion.so)."""
    match = re.search(r'([a-f0-9]{32})', url)
    if not match:
        return None
    page_id = match.group(1)
    uuid_str = f"{page_id[:8]}-{page_id[8:12]}-{page_id[12:16]}-{page_id[16:20]}-{page_id[20:]}"
    try:
        import requests
        api_url = "https://www.notion.so/api/v3/loadPageChunk"
        payload = {"pageId": uuid_str, "chunkIndex": 0, "limit": 100, "verticalColumns": False}
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/125.0.0.0 Safari/537.36"
        }
        res = requests.post(api_url, json=payload, headers=headers, timeout=8)
        if res.status_code == 200:
            blocks = res.json().get("recordMap", {}).get("block", {})
            text_lines = []
            role = ""
            for b_id, b_obj in blocks.items():
                val = b_obj.get("value", {})
                if isinstance(val, dict) and "value" in val:
                    val = val["value"]
                if isinstance(val, dict) and "properties" in val:
                    title_prop = val["properties"].get("title", [])
                    line_parts = []
                    for chunk in title_prop:
                        if isinstance(chunk, list) and len(chunk) > 0 and isinstance(chunk[0], str):
                            line_parts.append(chunk[0])
                    if line_parts:
                        line_str = "".join(line_parts).strip()
                        if not role and len(line_str) < 80 and "career" not in line_str.lower():
                            role = line_str
                        text_lines.append(line_str)
            full_txt = "\n".join(text_lines)
            full_txt = clean_text(full_txt)
            if len(full_txt) >= 100:
                company = extract_company_from_url(url)
                if not role or role.lower() == company.lower():
                    role = "Full Stack Engineer"
                folder_name = f"{slugify(company)}_{slugify(role)}"[:80]
                print(f"[Scraper] Instant Notion API extraction ({len(full_txt)} chars)")
                return {
                    "url": url,
                    "company": company,
                    "role": role,
                    "jd_text": full_txt,
                    "folder_name": folder_name,
                }
    except Exception as e:
        print(f"[Scraper] Notion API fallback note: {e}")
    return None


def fetch_adp_via_api(url: str) -> Optional[dict]:
    """
    Instant 200ms REST API fetch for ADP Workforce Now pages (workforcenow.adp.com).
    Bypasses Playwright timeouts and cookie consent overlay modals.
    """
    try:
        import urllib.request
        from bs4 import BeautifulSoup
        import json

        job_m = re.search(r'jobId=([a-zA-Z0-9_-]+)', url, re.I)
        cid_m = re.search(r'cid=([a-zA-Z0-9_-]+)', url, re.I)
        ccid_m = re.search(r'ccId=([a-zA-Z0-9_-]+)', url, re.I)
        lang_m = re.search(r'lang=([a-zA-Z_]+)', url, re.I)

        if not job_m or not cid_m:
            return None

        job_id = job_m.group(1)
        cid = cid_m.group(1)
        cc_id = ccid_m.group(1) if ccid_m else "19000101_000001"
        lang = lang_m.group(1) if lang_m else "en_US"

        api_url = (
            f"https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/"
            f"job-requisitions/{job_id}?cid={cid}&ccId={cc_id}&lang={lang}"
        )
        req = urllib.request.Request(
            api_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))

        role = data.get("requisitionTitle") or ""
        role = clean_role_title(role)

        desc_raw = data.get("requisitionDescription") or ""
        soup = BeautifulSoup(desc_raw, "html.parser")
        jd_text = clean_text(soup.get_text(separator="\n"))

        if not jd_text or len(jd_text) < 100:
            return None

        company = ""
        about_m = re.search(r'(?:About|Company:)\s+([A-Z][a-zA-Z0-9\s&,\.]{2,30})(?:\n|\r|\.|\s*—|:)', jd_text)
        if about_m:
            cand = about_m.group(1).strip()
            if cand.lower() not in ("the role", "this job", "us", "you", "priority"):
                company = cand
            elif cand.lower() == "priority":
                company = "Priority Commerce"
        if not company:
            company = extract_company_from_url(url)
        if not company or company.lower() in ("target company", "adp", "workforcenow"):
            company = "Hiring Employer"

        folder_name = f"{slugify(company)}_{slugify(role)}"[:80]
        print(f"[Scraper] ⚡ Instant ADP API extracted verified JD for {role} at {company} ({len(jd_text)} chars)")
        return {
            "url": url,
            "company": company,
            "role": role,
            "jd_text": jd_text,
            "folder_name": folder_name,
        }
    except Exception as e:
        print(f"[Scraper] ADP API fetch note: {e}")
    return None


def fetch_rmtportal_via_api(url: str) -> Optional[dict]:
    """
    RMT Portal job boards (<agency>.rmtportal.com/#/...open-position-details?id=JOB-ID)
    are a single-page app: the HTML is an empty shell and the job arrives later from
    a public JSON API. Reading that API directly is instant and needs no browser
    (the browser path both missed the late-loading text and used more memory than
    the server has).
    """
    try:
        import requests
        from bs4 import BeautifulSoup

        m_host = re.match(r'https?://([a-z0-9-]+\.rmtportal\.com)', url, re.I)
        m_id = re.search(r'[?&]id=([A-Za-z0-9_-]+)', url)
        if not m_host or not m_id:
            return None
        base = f"https://{m_host.group(1)}"
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
                   "Referer": base + "/", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"}
        r = requests.post(f"{base}/public-api/job-details", headers=headers, timeout=10,
                          json={"jobId": m_id.group(1), "noAuthRequired": True})
        job = (r.json() or {}).get("result") or {}
        desc = BeautifulSoup(job.get("description") or "", "html.parser").get_text(separator="\n")
        jd_text = clean_text(desc)
        if len(jd_text) < 100:
            return None
        skills = [str(sk.get("name", "")).strip() for sk in (job.get("skillDetails") or []) if isinstance(sk, dict)]
        extra = []
        if job.get("workLocation"):
            extra.append(f"Work location: {job['workLocation']}")
        if job.get("expFrom") is not None and job.get("expTo") is not None:
            extra.append(f"Experience: {job['expFrom']}-{job['expTo']} years")
        if any(skills):
            extra.append("Skills: " + ", ".join(x for x in skills if x))
        if extra:
            jd_text = jd_text + "\n\n" + "\n".join(extra)

        company = ""
        try:
            c = requests.post(f"{base}/global/get-consultancy-by-domain", headers=headers, json={}, timeout=8)
            company = ((c.json() or {}).get("result") or {}).get("name") or ""
        except Exception:
            pass
        company = company.strip() or extract_company_from_url(url)
        role = clean_role_title((job.get("designation") or "").strip())
        print(f"[Scraper] ⚡ RMT Portal API extracted JD for {role} at {company} ({len(jd_text)} chars)")
        return {
            "url": url,
            "company": company,
            "role": role,
            "jd_text": jd_text,
            "folder_name": f"{slugify(company)}_{slugify(role)}"[:80],
        }
    except Exception as e:
        print(f"[Scraper] RMT Portal API fetch note: {e}")
    return None


def fetch_jd_via_http(url: str) -> Optional[dict]:
    """
    Fast, lightweight HTTP fetch (150ms-2s) that attempts:
    1. Schema.org/JobPosting JSON-LD extraction (AshbyHQ, Lever, Greenhouse, etc.).
    2. Server-side rendered HTML body extraction for Greenhouse, Lever, Workable, etc.
    Bypasses headless Playwright browser launch whenever the page HTML contains the complete job description.
    """
    try:
        import urllib.request
        from bs4 import BeautifulSoup
        import json

        check_url = url
        if "ashbyhq.com" in check_url and check_url.endswith("/application"):
            check_url = check_url[:-12]

        req = urllib.request.Request(
            check_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        if not html or len(html) < 200:
            return None

        soup = BeautifulSoup(html, "lxml")

        # ── 1. Check Schema.org/JobPosting JSON-LD first ──
        for s in soup.find_all("script", type="application/ld+json"):
            raw = s.string or s.get_text()
            if not raw or "JobPosting" not in raw:
                continue
            try:
                data = json.loads(raw)
                items = []
                if isinstance(data, list):
                    items = data
                elif isinstance(data, dict):
                    if "@graph" in data:
                        items = data["@graph"]
                    else:
                        items = [data]
                for item in items:
                    if isinstance(item, dict) and item.get("@type") in ("JobPosting", "http://schema.org/JobPosting", "https://schema.org/JobPosting"):
                        title = clean_role_title(item.get("title", "").strip())
                        org = item.get("hiringOrganization", {})
                        company = ""
                        if isinstance(org, dict):
                            company = org.get("name", "").strip()
                        elif isinstance(org, str):
                            company = org.strip()
                        if not company:
                            company = extract_company_from_url(url)

                        desc = item.get("description", "")
                        if desc:
                            d_soup = BeautifulSoup(desc, "lxml")
                            clean_desc = clean_text(d_soup.get_text("\n"))
                            if len(clean_desc) >= 500:
                                folder_name = f"{slugify(company)}_{slugify(title)}"[:80]
                                return {
                                    "url": url,
                                    "company": company,
                                    "role": title,
                                    "jd_text": clean_desc,
                                    "folder_name": folder_name,
                                }
            except Exception:
                continue

        # ── 2. Direct HTML extraction for server-rendered job boards (Greenhouse, Lever, etc.) ──
        for tag in soup.find_all(['script', 'style', 'nav', 'header', 'footer', 'noscript', 'iframe', 'svg']):
            tag.decompose()

        # Decompose cookie banners, consent modals, and OneTrust overlays
        for c in soup.find_all(attrs={'class': lambda val: val and any(w in str(val).lower() for w in ['cookie', 'consent', 'onetrust', 'optanon', 'banner', 'privacy-notice', 'policy'])}):
            c.decompose()
        for c in soup.find_all(attrs={'id': lambda val: val and any(w in str(val).lower() for w in ['cookie', 'consent', 'onetrust', 'optanon', 'policy'])}):
            c.decompose()
        for c in soup.find_all(style=lambda val: val and 'display:none' in str(val).replace(' ', '').lower()):
            c.decompose()

        platform = detect_platform(check_url)
        platform_sels = PLATFORM_SELECTORS.get(platform, {}).get("jd", []) if platform else []
        dedicated_sels = platform_sels + [
            "[class*='jobdescription']", "[class*='job-description']", "[class*='JobDetails']",
            "[class*='descriptionText']", ".jobs-description__content", "[class*='job_description']",
            "[class*='posting-page']", ".posting-page .section-wrapper", "#job-description"
        ]

        best_jd_text = ""
        for sel in dedicated_sels:
            for el in soup.select(sel):
                candidate_txt = clean_text(el.get_text(separator='\n'))
                if len(candidate_txt) >= 500:
                    is_valid, _ = validate_jd_extraction(candidate_txt)
                    if is_valid and len(candidate_txt) > len(best_jd_text):
                        best_jd_text = candidate_txt
            if best_jd_text:
                break

        if not best_jd_text:
            generic_sels = ["main", "article", "#content", ".content", "#app", "body"]
            for sel in generic_sels:
                for el in soup.select(sel):
                    candidate_txt = clean_text(el.get_text(separator='\n'))
                    if len(candidate_txt) >= 500:
                        is_valid, _ = validate_jd_extraction(candidate_txt)
                        if is_valid and len(candidate_txt) > len(best_jd_text):
                            best_jd_text = candidate_txt
                if best_jd_text:
                    break

        if best_jd_text and len(best_jd_text) >= 500:
            is_valid, _ = validate_jd_extraction(best_jd_text)
            if is_valid:
                # Extract role
                extracted_role = ""
                role_selectors = [
                    "[class*='jobtitle']", "[class*='job-title']",
                    "h1.app-title", "h1.job-title", "h1", "h2", "title"
                ]
                for sel in role_selectors:
                    for r_el in soup.select(sel):
                        cand_raw = r_el.get_text().strip()
                        if cand_raw and len(cand_raw) > 3:
                            cand_role = clean_role_title(cand_raw)
                            valid_r, _ = validate_role_title(cand_role)
                            if valid_r and "job" not in cand_role.lower() and "opening" not in cand_role.lower() and len(cand_role) < 80:
                                extracted_role = cand_role
                                break
                    if extracted_role:
                        break

                # Extract company
                extracted_company = ""
                for sel in [".company-name", "[class*='company']", "[class*='employer']", ".posting-category"]:
                    for co_el in soup.select(sel):
                        cand_co = co_el.get_text().strip()
                        if cand_co and 2 < len(cand_co) < 50:
                            if cand_co.lower() not in ["company", "company name", "employer", "careers", "jobs", "sjobs", "brassring"]:
                                extracted_company = cand_co
                                break
                    if extracted_company:
                        break

                # Also inspect page <title> for 'Role | Company' or 'Role - Company'
                page_title_el = soup.find("title")
                page_title_txt = page_title_el.get_text().strip() if page_title_el else ""
                if page_title_txt:
                    for delimiter in [" | ", " - ", " – ", " — "]:
                        if delimiter in page_title_txt:
                            t_parts = [p.strip() for p in page_title_txt.split(delimiter) if p.strip()]
                            if len(t_parts) >= 2:
                                cand_p0 = clean_role_title(t_parts[0])
                                cand_p1 = clean_role_title(t_parts[1])
                                v0, _ = validate_role_title(cand_p0)
                                v1, _ = validate_role_title(cand_p1)
                                if not extracted_role:
                                    if v0:
                                        extracted_role = cand_p0
                                    elif v1:
                                        extracted_role = cand_p1
                                if not extracted_company or extracted_company.lower() in ["sjobs", "brassring", "target company", "careers"]:
                                    if v0 and len(t_parts[1]) < 50 and t_parts[1].lower() not in ["careers", "jobs", "job search", "sjobs", "brassring"]:
                                        extracted_company = t_parts[1]
                                    elif v1 and len(t_parts[0]) < 50 and t_parts[0].lower() not in ["careers", "jobs", "job search", "sjobs", "brassring"]:
                                        extracted_company = t_parts[0]
                                break

                # Check meta tags for company
                if not extracted_company or extracted_company.lower() in ["sjobs", "brassring", "target company"]:
                    for meta_prop in ["og:site_name", "application-name", "author"]:
                        m = soup.find("meta", attrs={"property": meta_prop}) or soup.find("meta", attrs={"name": meta_prop})
                        if m and m.get("content"):
                            cand_m = m["content"].strip()
                            if len(cand_m) > 2 and cand_m.lower() not in ["brassring", "sjobs", "careers"]:
                                extracted_company = cand_m
                                break

                if not extracted_company:
                    extracted_company = extract_company_from_url(check_url)
                if not extracted_role:
                    extracted_role = "Data Engineer"

                folder_name = f"{slugify(extracted_company)}_{slugify(extracted_role)}"[:80]
                return {
                    "url": url,
                    "company": extracted_company,
                    "role": extracted_role,
                    "jd_text": best_jd_text,
                    "folder_name": folder_name,
                }
    except Exception as e:
        print(f"[Scraper] Fast HTTP fetch note: {e}")
    return None


# Alias for backwards compatibility
fetch_json_ld_via_http = fetch_jd_via_http


async def solve_captcha_interactively(p, url: str) -> Optional[str]:
    """
    When headless Playwright hits a CAPTCHA or Cloudflare challenge,
    launches a visible browser window on screen so the user can solve it immediately.
    Monitors the page until genuine job description content is detected.
    """
    print(f"[Scraper] 🛡 Security challenge / CAPTCHA detected. Launching visible browser for interactive resolution...")
    try:
        browser = await p.chromium.launch(
            headless=False,
            args=[
                '--no-sandbox',
                '--disable-blink-features=AutomationControlled',
            ]
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 850},
        )
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        except Exception:
            pass

        print("[Scraper] 👁 Browser window is open on your desktop. If a captcha/human check is present, please solve it...")

        # Poll up to 10 seconds (8 checks * 1.2s)
        for _ in range(8):
            await asyncio.sleep(1.2)
            try:
                content = await page.content()
                soup = BeautifulSoup(content, 'lxml')
                for tag in soup.find_all(['script', 'style', 'nav', 'header', 'footer', 'noscript', 'iframe', 'svg']):
                    tag.decompose()
                txt = clean_text(soup.get_text('\n'))
                is_valid, _ = validate_jd_extraction(txt)
                if is_valid and len(txt) >= 800:
                    print(f"[Scraper] ✅ Captcha challenge resolved successfully! Captured {len(txt)} characters.")
                    await context.close()
                    await browser.close()
                    return content
            except Exception:
                pass

        print("[Scraper] Interactive verification window closed or timed out.")
        await context.close()
        await browser.close()
    except Exception as e:
        print(f"[Scraper] Interactive verification note: {e}")
    return None


# ─── Intelligent Job Description Cache ───────────────────────────────────────
import json
import time
from pathlib import Path

CACHE_FILE = Path(__file__).parent / "jd_cache.json"
_MEM_CACHE = {}          # url -> {timestamp, data} — bounded, LRU-evicted
_MAX_MEM_CACHE = 100     # ~500KB max at 5KB/entry; safety net only

def _evict_mem_cache():
    """Drop oldest half of _MEM_CACHE when it exceeds _MAX_MEM_CACHE."""
    if len(_MEM_CACHE) > _MAX_MEM_CACHE:
        sorted_keys = sorted(_MEM_CACHE, key=lambda k: _MEM_CACHE[k].get("timestamp", 0))
        for k in sorted_keys[:len(sorted_keys)//2]:
            _MEM_CACHE.pop(k, None)

def get_cached_jd(url: str, max_age_hours: float = 168.0) -> Optional[dict]:
    """Retrieve verified cached JD data for a URL if available, fresh, and valid (default 7 days)."""
    clean_url = sanitize_jd_url(url.rstrip("/"))
    now = time.time()

    def _is_cache_entry_valid(d: Optional[dict]) -> bool:
        if not d or not isinstance(d, dict):
            return False
        txt = d.get("jd_text", "")
        role = d.get("role", "")
        is_v, _ = validate_jd_extraction(txt)
        r_v, _ = validate_role_title(role)
        if not (is_v and r_v):
            return False
        # Auto-correct company if it was cached under an ATS vendor or aggregator name
        cached_co = (d.get("company") or "").lower().replace(" ", "")
        if cached_co in {"ripplingrecruiting", "rippling", "ripplingats", "ats", "targetcompany", "unknowncompany"}:
            new_co = extract_company_from_url(clean_url)
            if new_co and new_co.lower() not in {"target company", "unknown company"}:
                d["company"] = new_co
        return True

    # 1. Memory cache
    if clean_url in _MEM_CACHE:
        entry = _MEM_CACHE[clean_url]
        if now - entry.get("timestamp", 0) < max_age_hours * 3600:
            cached_data = entry.get("data")
            if _is_cache_entry_valid(cached_data):
                return cached_data
            else:
                _MEM_CACHE.pop(clean_url, None)
        else:
            _MEM_CACHE.pop(clean_url, None)  # expired — evict immediately

    # 2. Disk cache
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                disk_data = json.load(f)
                if clean_url in disk_data:
                    entry = disk_data[clean_url]
                    if now - entry.get("timestamp", 0) < max_age_hours * 3600:
                        cached_data = entry.get("data")
                        if _is_cache_entry_valid(cached_data):
                            _MEM_CACHE[clean_url] = entry
                            _evict_mem_cache()
                            return cached_data
                        else:
                            # Bad or invalid cache entry — remove it
                            disk_data.pop(clean_url, None)
                            with open(CACHE_FILE, "w", encoding="utf-8") as wf:
                                json.dump(disk_data, wf, indent=2, ensure_ascii=False)
        except Exception:
            pass
    return None

def save_cached_jd(url: str, data: dict):
    """Save verified clean JD data to memory and disk cache."""
    if not data or len(data.get("jd_text", "")) < 800:
        return
    clean_url = sanitize_jd_url(url.rstrip("/"))
    entry = {
        "timestamp": time.time(),
        "data": data
    }
    _MEM_CACHE[clean_url] = entry
    _evict_mem_cache()
    try:
        disk_data = {}
        if CACHE_FILE.exists():
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                disk_data = json.load(f)
        disk_data[clean_url] = entry
        # Keep newest 100 entries
        if len(disk_data) > 100:
            sorted_items = sorted(disk_data.items(), key=lambda x: x[1].get("timestamp", 0), reverse=True)
            disk_data = dict(sorted_items[:100])
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(disk_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[Scraper Cache] Note saving cache: {e}")



def slugify(text: str) -> str:
    """Convert text to a safe folder name."""
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[\s_-]+', '_', text)
    return text.strip('_')


# Render's free plan has 512 MB for the app and its browser together; going over it
# restarts the server and the user sees an empty "HTTP 502". These flags keep
# Chromium to one renderer process with a capped JS heap.
LOW_MEMORY_CHROMIUM_ARGS = [
    '--no-sandbox',
    '--disable-blink-features=AutomationControlled',
    '--disable-dev-shm-usage',
    '--disable-gpu',
    '--disable-extensions',
    '--disable-background-networking',
    '--disable-component-update',
    '--mute-audio',
    '--renderer-process-limit=1',
    '--disable-features=site-per-process,IsolateOrigins,Translate,MediaRouter,OptimizationHints',
    '--js-flags=--max-old-space-size=192',
]
_HEAVY_RESOURCE_TYPES = {"image", "media", "font"}


async def _block_heavy_resources(route):
    try:
        if route.request.resource_type in _HEAVY_RESOURCE_TYPES:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass


async def scrape_jd(url: str, force_refresh: bool = False) -> dict:
    """
    Main scraping function with intelligent caching.
    Reuses verified scraped JDs to avoid launching redundant browser sessions.
    """
    from playwright.async_api import async_playwright

    scrape_url = url.rstrip("/")

    # ── Sanitize URL first: strip login-redirect params and /candidate path segments ──
    scrape_url = sanitize_jd_url(scrape_url)

    if "ashbyhq.com" in scrape_url and scrape_url.endswith("/application"):
        scrape_url = scrape_url[:-12]

    # ── Check Cache First ──
    if not force_refresh:
        cached = get_cached_jd(scrape_url)
        if cached and len(cached.get("jd_text", "")) >= 100:
            print(f"[Scraper Cache] [CACHED] Reusing cached JD for {cached.get('role')} at {cached.get('company')} (Zero network delay, no browser popup)")
            return cached

    # Fast path for Notion pages via Notion REST API
    if "notion.site" in scrape_url or "notion.so" in scrape_url:
        notion_data = fetch_notion_via_api(scrape_url)
        if notion_data:
            save_cached_jd(scrape_url, notion_data)
            return notion_data

    # Fast path for ADP Workforce Now via public REST API
    if "adp.com" in scrape_url:
        adp_data = fetch_adp_via_api(scrape_url)
        if adp_data:
            save_cached_jd(scrape_url, adp_data)
            return adp_data

    # Fast path for RMT Portal agency job boards via their public JSON API
    if "rmtportal.com" in scrape_url:
        rmt_data = fetch_rmtportal_via_api(scrape_url)
        if rmt_data:
            save_cached_jd(scrape_url, rmt_data)
            return rmt_data

    # Fast path for Schema.org/JobPosting JSON-LD or direct server-rendered HTML (150ms - 2s)
    fast_data = fetch_jd_via_http(scrape_url)
    if fast_data and len(fast_data.get("jd_text", "")) >= 500:
        print(f"[Scraper] ⚡ Fast HTTP extracted verified JD for {fast_data.get('role')} at {fast_data.get('company')} ({len(fast_data.get('jd_text'))} chars)")
        save_cached_jd(scrape_url, fast_data)
        save_cached_jd(url, fast_data)
        return fast_data

    print(f"[Scraper] Fast HTTP did not yield complete JD — falling back to Playwright: {scrape_url}")
    platform = detect_platform(scrape_url)
    if platform:
        print(f"[Scraper] Detected platform: {platform}")
    else:
        print("[Scraper] Unknown platform — using generic extraction")
    
    from browser_guard import BrowserMemoryGuard
    async with BrowserMemoryGuard() as mem_guard, async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=LOW_MEMORY_CHROMIUM_ARGS,
        )
        # Use a realistic browser context to avoid bot-detection fingerprinting
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            timezone_id="America/New_York",
            viewport={"width": 1280, "height": 800},
            java_script_enabled=True,
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "gzip, deflate, br",
                "Upgrade-Insecure-Requests": "1",
            },
        )
        # Images, video and fonts carry no job text but most of the page's memory.
        await context.route("**/*", _block_heavy_resources)
        page = await context.new_page()
        await page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

        # Smart navigation using wait_until="domcontentloaded"
        try:
            await page.goto(scrape_url, wait_until="domcontentloaded", timeout=15000)
        except Exception as e:
            print(f"[Scraper] Page goto note: {e} — proceeding with rendered DOM")

        # Allow SPA JavaScript / iframes (Greenhouse / Lever / Notion / React) time to hydrate dynamically
        try:
            await page.wait_for_selector(
                "#content, .content, main, article, [class*='job'], [class*='description'], [class*='ashby'], [data-automation-id='jobPostingDescription']",
                timeout=1800
            )
        except Exception:
            await asyncio.sleep(0.8)

        # Single-page apps fetch the job after the shell loads: when the page still
        # shows almost no text, give its data requests a few seconds to finish.
        try:
            if len((await page.inner_text("body")) or "") < 400:
                await page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass

        # Get full page HTML from main frame and any embedded iframes (e.g. Greenhouse embeds)
        html_chunks = []
        try:
            main_html = await page.content()
            html_chunks.append(main_html)
            title = await page.title()
        except Exception:
            main_html = ""
            title = ""

        # Check if headless Playwright hit a bot-block / captcha challenge
        is_blocked = False
        try:
            body_txt = (await page.inner_text("body") or "").lower()
            for sig in ["verify you are human", "let's confirm you are human", "attention required", "checking your browser before accessing", "security check to continue", "human verification", "captcha"]:
                if sig in body_txt and len(body_txt) < 1500:
                    is_blocked = True
                    break
        except Exception:
            pass

        for frame in page.frames:
            if frame != page.main_frame:
                try:
                    f_content = await frame.content()
                    if f_content and len(f_content) > 300:
                        print(f"[Scraper] Detected embedded job frame ({len(f_content)} chars): {frame.url[:80]}")
                        html_chunks.append(f_content)
                except Exception:
                    pass

        html = "\n\n".join(html_chunks) if html_chunks else main_html

        print(f"[Scraper DEBUG] Raw HTML fetched len: {len(html)}")
        try:
            await context.close()
            await browser.close()
        except Exception as close_err:
            print(f"[Scraper] Browser close note: {str(close_err)[:120]}")
        if mem_guard.tripped:
            print("[Scraper] Browser stopped for memory — continuing with HTTP and reader fallbacks")
            is_blocked = False  # never open a second browser after a memory stop

        # If headless mode hit a verification challenge, open interactive browser window immediately
        if is_blocked:
            interactive_html = await solve_captcha_interactively(p, scrape_url)
            if interactive_html:
                main_html = interactive_html
                html_chunks = [interactive_html]
                html = interactive_html
    
    # Parse each HTML chunk with BeautifulSoup to extract the richest content (e.g. from embedded Greenhouse/Lever frames)
    best_jd_text = ""
    best_role = ""
    best_company = extract_company_from_url(scrape_url)

    for chunk in html_chunks:
        if not chunk or len(chunk) < 200:
            continue
        c_soup = BeautifulSoup(chunk, 'lxml')
        for tag in c_soup.find_all(['script', 'style', 'nav', 'header', 'footer', 'noscript', 'iframe', 'svg']):
            tag.decompose()

        # Decompose cookie banners, consent modals, and OneTrust overlays
        for c in c_soup.find_all(attrs={'class': lambda val: val and any(w in str(val).lower() for w in ['cookie', 'consent', 'onetrust', 'optanon', 'banner', 'privacy-notice', 'policy'])}):
            c.decompose()
        for c in c_soup.find_all(attrs={'id': lambda val: val and any(w in str(val).lower() for w in ['cookie', 'consent', 'onetrust', 'optanon', 'policy'])}):
            c.decompose()
        for c in c_soup.find_all(style=lambda val: val and 'display:none' in str(val).replace(' ', '').lower()):
            c.decompose()
        
        # Check platform and dedicated selectors on this frame first
        frame_text = ""
        platform_sels = PLATFORM_SELECTORS.get(platform, {}).get("jd", []) if platform else []
        dedicated_sels = platform_sels + [
            "[class*='jobdescription']", "[class*='job-description']", "[class*='JobDetails']",
            "[class*='descriptionText']", ".jobs-description__content", "[class*='job_description']",
            "[class*='posting-page']", ".posting-page .section-wrapper", "#job-description"
        ]
        for sel in dedicated_sels:
            for el in c_soup.select(sel):
                candidate_txt = el.get_text(separator='\n').strip()
                if len(candidate_txt) >= 500 and len(candidate_txt) > len(frame_text):
                    frame_text = candidate_txt
            if frame_text:
                break

        if not frame_text:
            combined_sels = ["main", "article", "#content", ".content", "#app", "[id*='content']", "body"]
            for sel in combined_sels:
                for el in c_soup.select(sel):
                    candidate_txt = el.get_text(separator='\n').strip()
                    if len(candidate_txt) > len(frame_text):
                        frame_text = candidate_txt
                if frame_text:
                    break

        if len(frame_text) > len(best_jd_text):
            best_jd_text = clean_text(frame_text)
            # Try to extract role title from this frame
            for sel in ["[class*='jobtitle']", "[class*='job-title']", "h1.app-title", "h1.job-title", "h1", "h2", "title"]:
                for r_el in c_soup.select(sel):
                    cand_raw = r_el.get_text().strip()
                    if cand_raw and len(cand_raw) > 3:
                        cand_role = clean_role_title(cand_raw)
                        is_valid, _ = validate_role_title(cand_role)
                        if is_valid and "job" not in cand_role.lower() and "opening" not in cand_role.lower() and len(cand_role) < 80:
                            best_role = cand_role
                            break
                if best_role:
                    break
            # Try to extract company
            for sel in [".company-name", "[class*='company']", "[class*='employer']", ".posting-category"]:
                for co_el in c_soup.select(sel):
                    cand_co = co_el.get_text().strip()
                    if cand_co and 2 < len(cand_co) < 50:
                        if cand_co.lower() not in ["company", "company name", "employer", "careers", "jobs", "sjobs", "brassring"]:
                            best_company = cand_co
                            break
                if best_company:
                    break

    jd_text = best_jd_text
    role = best_role
    company = best_company or extract_company_from_url(scrape_url)

    # HTTP Fallback if Playwright returned insufficient text
    if not jd_text or len(jd_text) < 100:
        try:
            import urllib.request
            print("[Scraper] Playwright yielded < 100 chars — trying HTTP fetch fallback...")
            req = urllib.request.Request(
                url,
                headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/125.0.0.0 Safari/537.36'}
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw_html = resp.read().decode('utf-8', errors='ignore')
                raw_soup = BeautifulSoup(raw_html, 'lxml')
                for tag in raw_soup.find_all(['script', 'style', 'nav', 'header', 'footer', 'noscript', 'iframe', 'svg']):
                    tag.decompose()
                b = raw_soup.find('body') or raw_soup
                txt = clean_text(b.get_text(separator='\n'))
                if len(txt) >= 100:
                    jd_text = txt
                    print(f"[Scraper] ✅ HTTP fallback extracted {len(jd_text)} chars")
        except Exception as http_err:
            print(f"[Scraper] HTTP fallback note: {http_err}")
            
    # Jina Reader API fallback — bypasses bot-protection via Jina's rendering proxy
    # Trigger threshold raised to 800: anything shorter is likely a bot-block page, not a partial JD
    if not jd_text or len(jd_text) < 800:
        try:
            import urllib.request
            print(f"[Scraper] Extracted only {len(jd_text)} chars — trying Jina Reader API (bot-bypass)...")
            jina_url = "https://r.jina.ai/" + url
            req = urllib.request.Request(
                jina_url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/125.0.0.0 Safari/537.36',
                    'Accept': 'text/plain,text/html,*/*',
                    'Accept-Language': 'en-US,en;q=0.9',
                }
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw_markdown = resp.read().decode('utf-8', errors='ignore')
                txt = clean_text(raw_markdown)
                if len(txt) >= 800:
                    jd_text = txt
                    print(f"[Scraper] [OK] Jina Reader extracted {len(jd_text)} chars")
                    # Extract role title from Jina markdown header if available
                    title_m = re.search(r'^Title:\s*(.+)$', raw_markdown, re.MULTILINE)
                    if title_m:
                        extracted_role = clean_role_title(title_m.group(1).strip())
                        if extracted_role and extracted_role.lower() not in ("software engineer", "jobs", "careers", "apply"):
                            role = extracted_role
                else:
                    print(f"[Scraper] Jina Reader also returned short content ({len(txt)} chars)")
        except Exception as jina_err:
            print(f"[Scraper] Jina Reader fallback note: {jina_err}")
    
    # Extract role from page title if not found
    if not role:
        # Common patterns: "Role at Company | Platform" or "Company - Role"
        title_patterns = [
            r'^(.+?)\s+(?:at|@)\s+(.+?)(?:\s*[\|\-]|$)',
            r'^(.+?)\s*[\|\-]\s*(.+?)(?:\s*[\|\-]|$)',
        ]
        for pat in title_patterns:
            m = re.match(pat, title)
            if m:
                role = m.group(1).strip()
                if not company or company == extract_company_from_url(url):
                    company = m.group(2).strip()
                break
        if not role:
            role = title.split('|')[0].split('-')[0].strip()

    # Clean role title from parentheses / brackets / location suffixes
    role = clean_role_title(role)

    # ── Resolve true hiring company (avoid job board aggregator names) ──
    JOB_BOARD_NAMES = {
        "hiringcafe", "indeed", "ziprecruiter", "linkedin", "dice",
        "glassdoor", "builtin", "handshake", "careerbuilder", "monster", "simplyhired", "jobvite", "target company", "unknown company",
        "sjobs", "brassring", "rippling", "ripplingrecruiting", "ripplingats"
    }

    GEOGRAPHIC_OR_GENERIC = {
        "canada", "united states", "usa", "us", "uk", "united kingdom",
        "india", "germany", "australia", "toronto", "london", "remote",
        "europe", "emea", "apac", "latam", "worldwide", "global",
        "target company", "unknown company", "confidential", "employer", "hiring employer"
    }

    def _is_invalid_co(name: str) -> bool:
        if not name or not name.strip():
            return True
        clean_co = name.lower().strip()
        if clean_co.replace(" ", "") in JOB_BOARD_NAMES:
            return True
        if clean_co in GEOGRAPHIC_OR_GENERIC:
            return True
        return False

    if _is_invalid_co(company) or (role and company.lower() == role.lower()):
        # 1. From Page Title: e.g. "Data Architect at Pythian · Remote" or "Senior Data Engineer at Saint"
        if title:
            t_clean = re.sub(r'\s*[-–—|]\s*(?:HiringCafe|Indeed|LinkedIn|ZipRecruiter|Glassdoor|BuiltIn|Rippling).*$', '', title, flags=re.I).strip()
            if " at " in t_clean:
                cand_co = t_clean.split(" at ", 1)[1].split("·")[0].split("•")[0].split("-")[0].split("|")[0].strip()
                if not _is_invalid_co(cand_co):
                    company = cand_co
            elif " - " in t_clean:
                cand_co = t_clean.split(" - ", 1)[1].split("·")[0].split("•")[0].split("|")[0].strip()
                if not _is_invalid_co(cand_co) and len(cand_co) < 35:
                    company = cand_co

        # 2. From DOM / JD: e.g. "About Pythian" or "About Saint"
        if _is_invalid_co(company):
            about_m = re.search(r'(?:About|Company:)\s+([A-Z][a-zA-Z0-9\s&,\.]{2,30})(?:\n|\r|\.|\s*—)', jd_text)
            if about_m:
                cand_co = about_m.group(1).strip()
                if not _is_invalid_co(cand_co) and "the role" not in cand_co.lower() and "this job" not in cand_co.lower():
                    company = cand_co

        # 3. Fallback to URL parsing
        if _is_invalid_co(company):
            cand_url_co = extract_company_from_url(scrape_url)
            if not _is_invalid_co(cand_url_co):
                company = cand_url_co

    jd_text = clean_text(jd_text)

    # ── Validation gate 1: reject bot-block pages ──
    is_valid, reason = validate_jd_extraction(jd_text)
    if not is_valid:
        raise RuntimeError(
            f"JD validation failed: {reason}\n"
            "The career site blocked the scraper or requires login.\n"
            "Fix: Paste the job description text manually into the 'Missing Keywords' field, "
            "or copy the JD text and re-run with --no-simplify."
        )

    # ── Validation gate 2: reject CAPTCHA/error page role titles ──
    role_ok, role_reason = validate_role_title(role)
    if not role_ok:
        raise RuntimeError(
            f"JD validation failed: {role_reason}\n"
            "The URL appears to point to a login/CAPTCHA page, not the job posting.\n"
            "Fix: Open the job in your browser, copy the direct job posting URL "
            "(without /candidate or ?from=login), and paste that instead."
        )

    # Warn on borderline-short JDs (may be partial capture)
    if len(jd_text) < 1500:
        print(f"[Scraper] ⚠ Short JD extracted ({len(jd_text)} chars) — may be partial. Continuing.")

    # Build safe folder name
    folder_name = f"{slugify(company)}_{slugify(role)}"[:80]

    result = {
        "url": url,
        "company": company,
        "role": role,
        "jd_text": jd_text,
        "folder_name": folder_name,
    }

    # Save to persistent cache so future runs reuse this verified extract
    save_cached_jd(scrape_url, result)
    save_cached_jd(url, result)

    print(f"[Scraper] [OK] Company: {company}")
    print(f"[Scraper] [OK] Role: {role}")
    print(f"[Scraper] [OK] JD text: {len(jd_text)} characters")

    return result


# Synchronous wrapper for non-async contexts
def scrape_jd_sync(url: str) -> dict:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import nest_asyncio
        nest_asyncio.apply()
        return loop.run_until_complete(scrape_jd(url))
    else:
        return asyncio.run(scrape_jd(url))


if __name__ == "__main__":
    import sys
    test_url = sys.argv[1] if len(sys.argv) > 1 else input("Enter JD URL: ")
    result = scrape_jd_sync(test_url)
    print("\n--- JD TEXT (first 1000 chars) ---")
    print(result['jd_text'][:1000])
