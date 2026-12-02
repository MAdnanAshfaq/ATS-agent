"""
company_research.py - a few sourced facts about the company for outreach hooks.

Reads the company's own homepage and about page (plain HTTP, no browser), asks the
model for up to three short hooks, and keeps a hook only if its supporting quote
really appears on the page. One model call per company; nothing is invented.
"""

from __future__ import annotations

import re
from typing import Optional

PAGES = ("", "/about", "/about-us", "/company")
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def fetch_pages(domain: str, timeout: float = 8.0, max_pages: int = 2) -> list[dict]:
    """[{url, text}] for the homepage and the first about-style page that answers."""
    import httpx
    from bs4 import BeautifulSoup
    out: list[dict] = []
    with httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": _UA}) as client:
        for path in PAGES:
            if len(out) >= max_pages:
                break
            url = f"https://{domain}{path}"
            try:
                r = client.get(url)
            except Exception:
                continue
            if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form"]):
                tag.decompose()
            text = _norm(soup.get_text(" "))
            if len(text) > 200 and not any(_norm(p["text"])[:300] == text[:300] for p in out):
                out.append({"url": str(r.url), "text": text[:6000]})
    return out


def find_hooks(company: str, role: str, domain: str, use_llm: bool = True,
               pages: Optional[list[dict]] = None) -> dict:
    pages = pages if pages is not None else fetch_pages(domain)
    if not pages:
        return {"hooks": [], "pages": [], "error": f"Couldn't read {domain}."}
    if not use_llm:
        return {"hooks": [], "pages": [p["url"] for p in pages], "error": ""}
    from outreach_context import _llm_json
    from system_knowledge import brief as _brief
    corpus = "\n\n".join(f"[PAGE {i}] {p['url']}\n{p['text']}" for i, p in enumerate(pages))
    prompt = _brief("Outreach Researcher (only facts stated on the pages below)") + f"""
A candidate applying for "{role}" at {company} wants one or two specific, true things to mention when
emailing people there. From the company's own pages below, pick up to 3 facts that someone in that role
would care about (product, customers, scale, mission, recent launch). Skip generic slogans.

Return JSON: {{"hooks": [{{"fact": "one short line in plain words", "quote": "exact sentence copied from the page", "page": <page number>}}]}}
The quote must be copied character for character from the page text. If nothing specific is there, return an empty list.

{corpus[:9000]}"""
    result = _llm_json(prompt, "Company Research", temperature=0.2, max_tokens=700)
    hooks = []
    for h in (result or {}).get("hooks") or []:
        if not isinstance(h, dict):
            continue
        quote, fact = _norm(h.get("quote")), _norm(h.get("fact"))
        page = h.get("page") if isinstance(h.get("page"), int) and 0 <= h.get("page") < len(pages) else None
        if not quote or not fact or len(quote) < 15:
            continue
        haystack = [p for p in ([pages[page]] if page is not None else pages)]
        src = next((p for p in haystack if quote.lower() in p["text"].lower()), None)
        if not src:
            continue  # not on the page: drop it rather than risk a made-up fact
        hooks.append({"fact": fact[:200], "quote": quote[:300], "url": src["url"]})
        if len(hooks) >= 3:
            break
    return {"hooks": hooks, "pages": [p["url"] for p in pages], "error": ""}
