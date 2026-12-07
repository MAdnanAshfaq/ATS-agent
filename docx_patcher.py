"""
docx_patcher.py - In-place DOCX editor that preserves original styling with 100% fidelity.

Instead of building a new DOCX from scratch, this module:
1. Loads the user's original master DOCX template
2. In-place patches:
   - Professional Summary (without altering section styling)
   - Technical Skills rows (categorized or atomic, preserving bold labels)
   - 1-to-1 sequential experience bullets per role across all canonical companies
3. Preserves all original layout, fonts, colors, margins, and section borders.
4. Saves directly to the job's output directory.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from resume_builder import _categorize_skills, sanitize_text
from docx.enum.text import WD_ALIGN_PARAGRAPH


def slugify(text: str) -> str:
    text = re.sub(r'[^\w\s-]', '', str(text))
    text = re.sub(r'[\s_-]+', '_', text)
    return text.strip('_')


def _get_para_full_text(para) -> str:
    """Get full text of a paragraph across all runs."""
    return "".join(run.text for run in para.runs)


SYMBOL_FONTS = {
    'symbol', 'symbolmt', 'wingdings', 'wingdings 2', 'wingdings 3',
    'webdings', 'mt extra', 'marlett', 'ms outlook'
}


def _sanitize_run_font(run, fallback_font: str = "Calibri"):
    """Reset symbol or private-use icon fonts to normal document font to prevent character corruption."""
    if run and run.font and run.font.name:
        if run.font.name.strip().lower() in SYMBOL_FONTS:
            run.font.name = fallback_font


def _set_para_text_preserve_format(para, new_text: str):
    """
    Replace paragraph text while preserving the formatting of runs.
    If the paragraph has a label prefix (e.g. bold 'Languages: '),
    it preserves run[0]'s label and formatting, and puts new text into run[1].
    Otherwise, preserves run formatting and puts new text in the appropriate run,
    strictly sanitizing any Symbol/Wingdings font names to prevent gibberish characters.
    """
    if not para.runs:
        run = para.add_run(new_text)
        _sanitize_run_font(run)
        return

    full_orig = _get_para_full_text(para).strip()

    # Check if there is a bold/distinct label prefix (e.g. "Languages:", "Cloud & DevOps:", "Tools & Platforms:")
    colon_idx = full_orig.find(":")
    if colon_idx != -1 and colon_idx < 35 and len(para.runs) > 1:
        label_prefix = full_orig[:colon_idx + 1].strip()
        r0_text = para.runs[0].text.strip()
        # If run[0] matches the label prefix
        if r0_text.startswith(label_prefix) or label_prefix.startswith(r0_text):
            # Strip label from new_text if already present in new_text
            val = new_text
            if val.startswith(label_prefix):
                val = val[len(label_prefix):].strip()
            _sanitize_run_font(para.runs[0])
            _sanitize_run_font(para.runs[1])
            para.runs[0].text = label_prefix + " "
            para.runs[1].text = val
            for r in para.runs[2:]:
                r.text = ""
            return

    # If run[0] is just a symbol / bullet glyph (or SymbolMT font) and run[1] has actual body font:
    r0 = para.runs[0]
    r0_is_symbol = bool(r0.font and r0.font.name and r0.font.name.strip().lower() in SYMBOL_FONTS)
    r0_is_glyph = r0.text.strip() in ('•', '·', '▪', '-', '*', '▸', '►', '')

    if len(para.runs) > 1 and (r0_is_symbol or r0_is_glyph):
        r0.text = ""
        target_run = para.runs[1]
        _sanitize_run_font(target_run)
        target_run.text = new_text
        for run in para.runs[2:]:
            run.text = ""
        return

    # Standard replacement: keep formatting of run[0], clear others
    _sanitize_run_font(r0)
    r0.text = new_text
    for run in para.runs[1:]:
        run.text = ""


def _delete_paragraph(para):
    """Physically remove paragraph element from document XML to prevent empty bullet points."""
    p = para._element
    if p.getparent() is not None:
        p.getparent().remove(p)


def _normalize(text: str) -> str:
    """Normalize text for comparison."""
    return re.sub(r'\s+', ' ', text.lower().strip())


def _fuzzy_match_score(a: str, b: str) -> float:
    """Simple word-overlap ratio between two strings."""
    a_words = set(_normalize(a).split())
    b_words = set(_normalize(b).split())
    if not a_words or not b_words:
        return 0.0
    intersection = a_words & b_words
    return len(intersection) / max(len(a_words), len(b_words))


def _iter_table_paragraphs(table):
    """Recursively yield all paragraphs in all table cells."""
    for row in table.rows:
        for cell in row.cells:
            for para in cell.paragraphs:
                yield para
            for nested_table in cell.tables:
                yield from _iter_table_paragraphs(nested_table)


def _get_all_paragraphs_from_doc(doc):
    """
    Yield all paragraphs from both body AND table cells, in document order.
    Critical for DOCX files with table-based layouts.
    """
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    def iter_blocks(parent):
        for child in parent.element.body:
            tag = child.tag.split('}')[-1] if '}' in child.tag else child.tag
            if tag == 'p':
                yield Paragraph(child, parent)
            elif tag == 'tbl':
                yield from _iter_table_paragraphs(Table(child, parent))

    yield from iter_blocks(doc)


def _is_section_header(text: str) -> bool:
    """
    Check if a paragraph text looks like a major section header.
    Strictly avoids false positives on educational degree lines, job titles, or date lines.
    """
    if not text:
        return False
    norm = _normalize(text)
    clean = re.sub(r'^[•·▪▸►\*0-9.\-\s]+', '', norm).strip()
    clean = re.sub(r'[:|;]$', '', clean).strip()

    # Lines with tabs or graduation/employment years (e.g. 2019, 2021) are NEVER section headers
    if '\t' in text or re.search(r'\b(19|20)\d{2}\b', clean):
        return False

    # Lines with degree phrases or job titles are NEVER section headers
    if any(k in clean for k in ("bachelor", "master", "doctor", "phd", "degree in", "science in", "arts in", "engineer", "developer", "architect", "analyst")):
        return False

    exact_headers = {
        "professional summary", "summary", "executive summary", "career profile", "profile",
        "technical skills", "skills", "skills & competencies", "core competencies",
        "professional experience", "work experience", "experience", "employment history",
        "education", "academic background", "certifications", "licenses & certifications",
        "projects", "key projects", "awards", "publications", "affiliations"
    }
    if clean in exact_headers:
        return True

    if len(clean) <= 35:
        primary_kws = (
            "summary", "skills", "experience", "education",
            "certifications", "certificates", "projects"
        )
        if any(kw == clean or clean.startswith(kw) or clean.endswith(kw) for kw in primary_kws):
            return True

    return False



# Row-label words for each category _categorize_skills returns.
_CATEGORY_LABEL_WORDS = {
    "Languages": ("lang", "programming", "code"),
    "Cloud & Platforms": ("cloud", "platform", "infra"),
    "Databases & Storage": ("database", "storage", "warehouse", "db"),
    "Frameworks & Tools": ("framework", "librar", "tool", "stack", "devops"),
    "Architecture & Methodologies": ("architect", "methodolog", "practice", "modeling", "governance", "process"),
    "Compliance & Security": ("compliance", "security", "regulat", "governance"),
}


def patch_docx_with_rewritten_resume(
    original_docx_path: str,
    rewritten_resume: dict,
    company: str,
    role: str,
    output_dir: str = None,
    ats_profile: Any = None,
) -> str:
    """
    Patch the original DOCX with rewritten content, preserving 100% of formatting,
    with platform format enforcement for strict ATS platforms (e.g. Workday, Taleo).

    Args:
        original_docx_path: Path to the user's original uploaded/baseline DOCX
        rewritten_resume: The tailored resume dict
        company: For output folder naming
        role: For output folder naming
        output_dir: Base output directory
        ats_profile: Optional AtsProfile or string key for format constraints

    Returns:
        Path to the patched DOCX file
    """
    from docx import Document
    from platform_rules import get_profile, get_safe_mode_profile

    profile = ats_profile if ats_profile is not None else get_safe_mode_profile()
    if isinstance(profile, str):
        profile = get_profile(profile)

    if not os.path.exists(original_docx_path):
        raise FileNotFoundError(f"Original DOCX not found: {original_docx_path}")

    # Set up output path
    if output_dir is None:
        output_dir = os.path.join(os.path.dirname(__file__), "output")

    # Name files after the plain job title: a note like "(Acme equivalent)" belongs nowhere in a filename.
    from scraper import clean_role_title
    name_role = clean_role_title(role or "", company or "") or role or "Resume"
    folder_name = f"{slugify(company)}_{slugify(name_role)}"[:80]
    folder_path = Path(output_dir) / folder_name
    folder_path.mkdir(parents=True, exist_ok=True)

    # Derive candidate name for file
    name = slugify(rewritten_resume.get("name") or "Resume")
    out_filename = f"{name}_{slugify(company)}_{slugify(name_role)}"[:120] + ".docx"
    out_path = folder_path / out_filename

    # Copy original to output (we edit the copy)
    shutil.copy2(original_docx_path, out_path)
    print(f"[Patcher] Copied original DOCX to: {out_path}")

    doc = Document(str(out_path))

    # ── Platform Format Enforcement (§4.6 & Acceptance Criteria #2) ──────────
    if not profile.allows_tables:
        has_table_in_doc = len(doc.tables) > 0
        has_table_in_resume = bool(rewritten_resume.get("_has_tables", False))
        if has_table_in_doc or has_table_in_resume:
            # Clean up temp output before raising
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except Exception:
                    pass
            raise ValueError(
                f"ATS Format Violation on {profile.display_name}: Tables are strictly prohibited. "
                f"The target ATS parser scrambles table cell order during ingestion. "
                f"Export refused until tables are removed."
            )

    all_paras = list(_get_all_paragraphs_from_doc(doc))
    print(f"[Patcher] Found {len(all_paras)} paragraphs in original DOCX")

    # Enforce keep_with_next on all major section headers to prevent orphaned headers across page breaks
    for p in all_paras:
        p_txt = _get_para_full_text(p).strip()
        if _is_section_header(p_txt):
            p.paragraph_format.keep_with_next = True

    # ── 1. Patch Target Role (if present in header) ───────────────────────────
    if "target_role" in rewritten_resume:
        target_role = rewritten_resume["target_role"]
    else:
        target_role = role or ""

    if len(all_paras) > 1:
        p1_text = _get_para_full_text(all_paras[1]).strip()
        # If paragraph 1 is a role subtitle (short, not email/phone)
        if (2 <= len(p1_text) <= 60 or p1_text.lower() == "resume") and "@" not in p1_text and not p1_text.startswith("+"):
            if target_role:
                from scraper import clean_role_title
                clean_r = clean_role_title(target_role)
                if p1_text.isupper() and p1_text.lower() != "resume":
                    clean_r = clean_r.upper()
                else:
                    clean_r = clean_r.title()
                if clean_r:
                    _set_para_text_preserve_format(all_paras[1], clean_r)
                    all_paras[1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                    print(f"[Patcher] Updated target role subtitle to: {clean_r} (centered)")
            else:
                # Explicit empty string: user requested title removal under their name
                _set_para_text_preserve_format(all_paras[1], "")
                print(f"[Patcher] Cleared target role subtitle under candidate name as requested")

    # ── 1b. Harmonize Contact Header (Deduplicate & Eliminate Stray LinkedIn) ─
    contact = rewritten_resume.get("contact", {})
    if isinstance(contact, dict) and contact:
        contact_parts = []
        seen_items = set()

        def _add_c(val, is_ph=False):
            if not val:
                return
            s = sanitize_text(str(val)).strip()
            if not s:
                return
            if is_ph:
                if any(k in s.lower() for k in ("linkedin", "http", "github", "www.", ".com")) or re.search(r'[a-zA-Z]', s):
                    return
            norm = s.lower().rstrip('/')
            if norm not in seen_items:
                seen_items.add(norm)
                contact_parts.append(s)

        _add_c(contact.get("email"))
        _add_c(contact.get("phone"), is_ph=True)
        _add_c(contact.get("location"))
        _add_c(contact.get("linkedin"))
        _add_c(contact.get("github"))
        _add_c(contact.get("portfolio"))

        if contact_parts:
            unified_contact = "   |   ".join(contact_parts)
            contact_idx = 1
            if len(all_paras) > 2:
                p1_txt = _get_para_full_text(all_paras[1]).strip()
                if p1_txt and "@" not in p1_txt and not p1_txt.startswith("+") and not any(k in p1_txt.lower() for k in ("linkedin", ".com", "|")):
                    contact_idx = 2

            # Locate first major section header
            first_hdr_idx = len(all_paras)
            for idx in range(contact_idx, len(all_paras)):
                if _is_section_header(_get_para_full_text(all_paras[idx])):
                    first_hdr_idx = idx
                    break

            if contact_idx < first_hdr_idx:
                _set_para_text_preserve_format(all_paras[contact_idx], unified_contact)
                all_paras[contact_idx].alignment = WD_ALIGN_PARAGRAPH.CENTER
                print(f"[Patcher] Harmonized unified contact line: {unified_contact}")

                # Delete any extra contact/stray paragraphs before first header (e.g. duplicate LinkedIn on line 3)
                for extra_p in list(all_paras[contact_idx + 1:first_hdr_idx]):
                    _delete_paragraph(extra_p)
                all_paras = list(_get_all_paragraphs_from_doc(doc))

    # ── 2. Patch Professional Summary ─────────────────────────────────────────
    rewritten_summary = rewritten_resume.get("summary", "").strip()
    if rewritten_summary:
        summary_patched = False
        for i, para in enumerate(all_paras):
            text = _normalize(_get_para_full_text(para))
            if text in ("professional summary", "summary", "executive summary", "profile", "career profile"):
                # The next non-empty paragraph is the summary content
                for j in range(i + 1, min(i + 4, len(all_paras))):
                    cand_text = _get_para_full_text(all_paras[j]).strip()
                    if cand_text and not _is_section_header(cand_text):
                        _set_para_text_preserve_format(all_paras[j], rewritten_summary)
                        print(f"[Patcher] Updated summary paragraph under header '{text}'")
                        summary_patched = True
                        break
            if summary_patched:
                break

        # Fallback: find paragraph with highest overlap or length > 50 before experience
        if not summary_patched:
            for para in all_paras[:8]:
                text = _get_para_full_text(para).strip()
                if len(text) > 60 and not _is_section_header(text) and "@" not in text:
                    _set_para_text_preserve_format(para, rewritten_summary)
                    print(f"[Patcher] Updated summary paragraph (fallback detection)")
                    break

    # ── 3. Patch Technical Skills Rows ────────────────────────────────────────
    rewritten_skills = rewritten_resume.get("skills", [])
    if rewritten_skills:
        clean_skills = [sanitize_text(s) for s in rewritten_skills if s and len(sanitize_text(s)) <= 40]
        categorized = _categorize_skills(clean_skills)

        # Locate the skills section
        skills_start_idx = None
        for i, para in enumerate(all_paras):
            text = _normalize(_get_para_full_text(para))
            if any(h in text for h in ("skills", "competencies", "expertise", "proficiencies", "areas of knowledge", "tools")) and len(text) < 45:
                skills_start_idx = i
                break

        if skills_start_idx is not None:
            # Look at paragraphs following the skills header until next section header
            skill_paras = []
            for j in range(skills_start_idx + 1, min(skills_start_idx + 15, len(all_paras))):
                cand_text = _get_para_full_text(all_paras[j]).strip()
                if not cand_text:
                    continue
                if _is_section_header(cand_text):
                    break
                skill_paras.append(all_paras[j])

            # Check if paragraphs have labeled categories (e.g. "Languages:", "Cloud & DevOps:", "Sales Strategy:")
            labeled_rows = []
            for p in skill_paras:
                p_txt = _get_para_full_text(p).strip()
                c_idx = p_txt.find(":")
                if c_idx != -1 and c_idx < 40:
                    label = p_txt[:c_idx].strip()
                    orig_content = p_txt[c_idx + 1:].strip()
                    labeled_rows.append((p, label, orig_content))

            if labeled_rows:
                # ── UNIVERSAL & PROFESSION-AGNOSTIC SKILLS PRESERVATION ──
                # 1. Parse existing items in each labeled row directly from candidate's template
                row_items_map = {}
                placed_skills_lower = set()

                for p, label, orig_content in labeled_rows:
                    existing_items = [
                        re.sub(r'^[•·▪\-*\s]+|[•·▪\-*\s]+$', '', it).strip()
                        for it in re.split(r'[,|;•·▪]\s*', orig_content)
                        if it.strip() and len(it.strip()) <= 45
                    ]
                    row_items_map[label] = list(existing_items)
                    for it in existing_items:
                        placed_skills_lower.add(it.lower())

                # 2. Distribute any newly added/tailored skills that were not already in a row
                unplaced_skills = [s for s in clean_skills if s.lower() not in placed_skills_lower]

                for s in unplaced_skills:
                    s_lower = s.lower()
                    best_label = None

                    # Check which row label best matches this skill. The category
                    # names come from _categorize_skills; each maps to the words a
                    # template's row label uses for it.
                    category = next((c for c, items in categorized.items() if s in items), "")
                    label_words = _CATEGORY_LABEL_WORDS.get(category, ())
                    for _, label, _ in labeled_rows:
                        l_lower = label.lower()
                        if any(w in l_lower for w in label_words):
                            best_label = label
                            break
                    if not best_label:
                        # The skill's own words in a row label, matched as whole words
                        # (so "data governance" does not land in "Databases").
                        for _, label, _ in labeled_rows:
                            label_tokens = set(re.findall(r"[a-z0-9+#]+", label.lower()))
                            if any(len(w) > 3 and w in label_tokens for w in re.findall(r"[a-z0-9+#]+", s_lower)):
                                best_label = label
                                break

                    # Fallback: find row with general name (tools, platforms, competencies, skills)
                    if not best_label:
                        for _, label, _ in labeled_rows:
                            l_lower = label.lower()
                            if any(k in l_lower for k in ("tool", "platform", "competenc", "skill", "technolog", "software", "system")):
                                best_label = label
                                break
                    # Last fallback: append to the last row
                    if not best_label and labeled_rows:
                        best_label = labeled_rows[-1][1]

                    if best_label and best_label in row_items_map:
                        if s.lower() not in {it.lower() for it in row_items_map[best_label]}:
                            row_items_map[best_label].append(s)
                            placed_skills_lower.add(s.lower())

                # 3. Update each labeled row in-place preserving formatting
                for p, label, _ in labeled_rows:
                    items = row_items_map.get(label, [])
                    seen = set()
                    deduped = [x for x in items if not (x.lower() in seen or seen.add(x.lower()))]
                    if deduped:
                        new_content = f"{label}: {', '.join(deduped)}"
                        _set_para_text_preserve_format(p, new_content)
                        print(f"[Patcher] Updated skills row '{label}': {len(deduped)} items")

                # If any skills from clean_skills are STILL unplaced, append to the last row
                final_unplaced = [s for s in clean_skills if s.lower() not in placed_skills_lower]
                if final_unplaced and labeled_rows:
                    last_p, last_label, _ = labeled_rows[-1]
                    curr_text = _get_para_full_text(last_p)
                    extended_text = curr_text.rstrip(", ") + ", " + ", ".join(final_unplaced)
                    _set_para_text_preserve_format(last_p, extended_text)
                    print(f"[Patcher] Appended {len(final_unplaced)} remaining skills to '{last_label}'")

            elif skill_paras:
                # Single or multi-paragraph unlabelled skills list
                all_skills_str = ", ".join(clean_skills)
                _set_para_text_preserve_format(skill_paras[0], all_skills_str)
                print(f"[Patcher] Updated generic skills paragraph with {len(clean_skills)} skills")

    # ── 4. Patch Experience Bullets (Zero-Exempt 1-to-1 Sequential Mapping) ───
    rewritten_exp = rewritten_resume.get("experience", [])
    total_replacements = 0

    # 1. Locate where the Experience section actually starts in the Word document!
    exp_section_idx = -1
    for i, para in enumerate(all_paras):
        p_txt = _get_para_full_text(para).strip()
        p_norm = _normalize(p_txt)
        if any(h in p_norm for h in ("experience", "work history", "employment history", "professional experience")) and len(p_norm) < 40 and _is_section_header(p_txt):
            exp_section_idx = i
            print(f"[Patcher] Identified Experience section header at paragraph {i}: '{p_txt}'")
            break

    # If an experience section header was found, role search MUST start strictly after it!
    # If no header was found, role search MUST NEVER start in the top header/summary/skills zone (at minimum after paragraph 6)
    search_start_idx = (exp_section_idx + 1) if exp_section_idx != -1 else min(6, len(all_paras))

    # Collect indices of role header paragraphs
    role_anchors = []
    for exp_idx, exp in enumerate(rewritten_exp):
        comp = _normalize(exp.get("company", ""))
        title = _normalize(exp.get("title", ""))
        best_para_idx = None
        best_score = 0.0

        for i in range(search_start_idx, len(all_paras)):
            para = all_paras[i]
            text = _normalize(_get_para_full_text(para))
            if not text or _is_section_header(text):
                continue
            # Score against company and title
            score = 0.0
            if comp and comp in text:
                score += 0.6
            if title and title in text:
                score += 0.5
            if score > best_score and score >= 0.5:
                best_score = score
                best_para_idx = i

        if best_para_idx is not None:
            # If the best match is line 2 (e.g. company name) and line 1 above it is the title/date,
            # or vice versa, the true start of this role block is the earlier paragraph.
            start_idx = best_para_idx
            if best_para_idx > search_start_idx:
                prev_text = _normalize(_get_para_full_text(all_paras[best_para_idx - 1]))
                if title and title in prev_text and not _is_section_header(prev_text):
                    start_idx = best_para_idx - 1
                elif comp and comp in prev_text and not _is_section_header(prev_text):
                    start_idx = best_para_idx - 1
            
            if start_idx < search_start_idx:
                start_idx = search_start_idx

            role_anchors.append((exp_idx, start_idx, exp))
            print(f"[Patcher] Located role '{exp.get('company')}' starting at paragraph {start_idx}")

    # Fallback: if no roles matched by company/title, map sequentially to role header paragraphs in experience section
    if not role_anchors and rewritten_exp and search_start_idx < len(all_paras):
        print(f"[Patcher] Fallback: mapping {len(rewritten_exp)} roles sequentially starting from paragraph {search_start_idx}")
        current_exp_idx = 0
        for i in range(search_start_idx, len(all_paras)):
            p_txt = _get_para_full_text(all_paras[i]).strip()
            if _is_section_header(p_txt):
                break
            # Detect role header line (tab separated or contains date range)
            if ("\t" in p_txt or re.search(r'\b(20\d\d|19\d\d)\s*[-–—]\s*(20\d\d|present)\b', p_txt, re.IGNORECASE)) and current_exp_idx < len(rewritten_exp):
                role_anchors.append((current_exp_idx, i, rewritten_exp[current_exp_idx]))
                print(f"[Patcher] Fallback located role '{rewritten_exp[current_exp_idx].get('company')}' at paragraph {i}")
                current_exp_idx += 1

    # Sort role anchors by paragraph index
    role_anchors.sort(key=lambda x: x[1])

    # Now for each role, define its paragraph range and patch bullets
    for r_i, (exp_idx, anchor_idx, exp) in enumerate(role_anchors):
        comp = _normalize(exp.get("company", ""))
        title = _normalize(exp.get("title", ""))
        
        # Determine end index: next role anchor or next section header
        if r_i + 1 < len(role_anchors):
            end_idx = role_anchors[r_i + 1][1]
        else:
            # Last role: find next section header or end of document
            end_idx = len(all_paras)
            for j in range(anchor_idx + 1, len(all_paras)):
                p_text = _get_para_full_text(all_paras[j]).strip()
                if _is_section_header(p_text):
                    end_idx = j
                    break

        # Header lines can span 1 or 2 paragraphs (e.g. Title line + Company line)
        content_start = anchor_idx + 1
        all_paras[anchor_idx].paragraph_format.keep_with_next = True
        if content_start < end_idx:
            next_p_text = _normalize(_get_para_full_text(all_paras[content_start]))
            if (comp and comp in next_p_text) or (title and title in next_p_text) or any(loc in next_p_text for loc in ("remote", "usa", "ca", "ny", "tx")):
                all_paras[content_start].paragraph_format.keep_with_next = True
                content_start += 1

        # Update role dates if present in exp and different from template (e.g. 2021 - 2026 -> 2021 - Present)
        role_dates = sanitize_text(str(exp.get("dates", ""))).replace('\u2013', '-').replace('\u2014', '-').strip()
        if role_dates:
            check_paras = [all_paras[anchor_idx]]
            if content_start > anchor_idx + 1:
                check_paras.append(all_paras[anchor_idx + 1])
            for p_cand in check_paras:
                for run in p_cand.runs:
                    if re.search(r'\b\d{4}\s*[-–—]\s*(?:\d{4}|present)\b', run.text, re.IGNORECASE):
                        run.text = re.sub(r'\b\d{4}\s*[-–—]\s*(?:\d{4}|present)\b', role_dates, run.text, flags=re.IGNORECASE)
                        print(f"[Patcher] Updated date run to '{role_dates}' for {exp.get('company')}")
                        break

        # Collect bullet paragraphs in range (content_start .. end_idx)
        role_bullet_paras = []
        for p_idx in range(content_start, end_idx):
            p = all_paras[p_idx]
            p_text = _get_para_full_text(p).strip()
            # Skip empty, location lines (very short), or dates
            if not p_text or len(p_text) < 10:
                continue
            # Skip if this line looks like a role title or company or date range
            if re.search(r'\b(20\d\d|19\d\d)\s*[-–—]\s*(20\d\d|present)\b', p_text, re.IGNORECASE):
                continue
            
            # Check if it looks like a bullet or description
            is_bullet = (
                p.style.name.startswith("List")
                or p_text.startswith(('•', '·', '▪', '-', '*'))
                or len(p_text) >= 20
            )
            if is_bullet:
                role_bullet_paras.append(p)

        valid_bullets = [
            sanitize_text(b).lstrip("•·▪-* ").strip()
            for b in exp.get("bullets", [])
            if b and len(sanitize_text(b).strip()) >= 8
        ]
        print(f"[Patcher] Role '{exp.get('company')}': {len(role_bullet_paras)} original bullets, {len(valid_bullets)} valid new bullets")

        # 1-to-1 sequential mapping
        for b_i, clean_b in enumerate(valid_bullets):
            if b_i < len(role_bullet_paras):
                target_para = role_bullet_paras[b_i]
                _set_para_text_preserve_format(target_para, clean_b)
                total_replacements += 1
            else:
                # If there are more new bullets than original paragraphs, clone bullet formatting
                if role_bullet_paras:
                    last_p = role_bullet_paras[-1]
                    new_p = doc.add_paragraph(style=last_p.style)
                    # CRITICAL: doc.add_paragraph() appends to the document body end!
                    # Move new_p in XML immediately after last_p so it stays inside this role section!
                    last_p._p.addnext(new_p._p)
                    new_p.paragraph_format.left_indent = last_p.paragraph_format.left_indent
                    new_p.paragraph_format.first_line_indent = last_p.paragraph_format.first_line_indent
                    new_p.paragraph_format.space_before = last_p.paragraph_format.space_before
                    new_p.paragraph_format.space_after = last_p.paragraph_format.space_after
                    new_p.paragraph_format.line_spacing = last_p.paragraph_format.line_spacing
                    run = new_p.add_run(clean_b)
                    if last_p.runs:
                        run.font.name = last_p.runs[0].font.name
                        run.font.size = last_p.runs[0].font.size
                        if last_p.runs[0].font.color and last_p.runs[0].font.color.rgb:
                            run.font.color.rgb = last_p.runs[0].font.color.rgb
                    last_p = new_p
                    role_bullet_paras.append(new_p)
                    total_replacements += 1

        # If original had more bullets than new, PHYSICALLY DELETE excess paragraphs (never leave empty bullets!)
        if len(role_bullet_paras) > len(valid_bullets):
            for extra_p in role_bullet_paras[len(valid_bullets):]:
                _delete_paragraph(extra_p)

    print(f"[Patcher] Total bullet replacements made: {total_replacements}")

    # ── 5. Patch Education (High-Fidelity Preservation & In-Place Update) ────
    rewritten_edu = rewritten_resume.get("education", [])
    if rewritten_edu:
        edu_header_idx = None
        for i, para in enumerate(all_paras):
            text = _normalize(_get_para_full_text(para))
            if any(k in text for k in ("education", "academic background", "academic history")) and _is_section_header(text):
                edu_header_idx = i
                break

        if edu_header_idx is not None:
            edu_paras = []
            for j in range(edu_header_idx + 1, min(edu_header_idx + 12, len(all_paras))):
                cand_text = _get_para_full_text(all_paras[j]).strip()
                if not cand_text:
                    continue
                if _is_section_header(cand_text):
                    break
                edu_paras.append(all_paras[j])

            if edu_paras and len(rewritten_edu) > 0:
                first_edu = rewritten_edu[0]
                inst = sanitize_text(first_edu.get("institution", "")).strip()
                deg = sanitize_text(first_edu.get("degree", "")).strip()
                fld = sanitize_text(first_edu.get("field", "")).strip()
                gdate = sanitize_text(first_edu.get("graduation_date", "")).strip()

                # Clean any corrupted characters like '\ufffd'
                deg = deg.replace('\ufffd', "'").replace('?', "'") if deg else deg

                deg_patched = False
                inst_patched = False

                for ep in edu_paras:
                    ep_text = _get_para_full_text(ep).strip()
                    ep_norm = ep_text.lower()
                    is_deg = any(w in ep_norm for w in ("bachelor", "master", "phd", "b.s", "m.s", "associate", "bba", "bs", "ms", "degree", "diploma"))

                    # Identify Degree line vs Institution line
                    if (not deg_patched and is_deg) or (not deg_patched and not inst_patched and len(edu_paras) == 2 and not any(w in ep_norm for w in ("university", "college", "institute", "school"))):
                        deg_line = f"{deg} in {fld}" if (deg and fld and not deg.lower().endswith("in")) else (deg or fld)
                        if "\t" in ep_text and gdate:
                            deg_line = f"{deg_line}\t{gdate}"
                        elif gdate and not any(gdate in _get_para_full_text(other) for other in edu_paras):
                            deg_line = f"{deg_line}  |  {gdate}"
                        _set_para_text_preserve_format(ep, deg_line)
                        deg_patched = True
                        print(f"[Patcher] Preserved & patched education degree: {deg_line}")
                    elif not inst_patched and inst:
                        _set_para_text_preserve_format(ep, inst)
                        inst_patched = True
                        print(f"[Patcher] Preserved & patched education institution: {inst}")
                    elif not inst_patched and not inst:
                        # If template had corrupted font string like 'P t t i T l' or single spaced letters:
                        if re.match(r'^([A-Za-z]\s+)+[A-Za-z]$', ep_text) or any(c in ep_text for c in ('\ufffd', '')):
                            _set_para_text_preserve_format(ep, "")


    # Final sweep: purge any stray empty bullet points or orphaned list markers across entire document
    for p in list(doc.paragraphs):
        p_txt = _get_para_full_text(p).strip()
        is_list = bool(p.style and p.style.name and p.style.name.startswith("List"))
        if is_list:
            clean_txt = p_txt.lstrip("•·▪-* ").strip()
            if not clean_txt or len(clean_txt) < 3:
                _delete_paragraph(p)

    # Scrub metadata & set candidate properties
    try:
        cand_name = rewritten_resume.get("name") or "Candidate"
        cp = doc.core_properties
        cp.author = cand_name
        cp.title = f"{cand_name} - Resume"
        cp.last_modified_by = cand_name
        cp.comments = ""
        cp.subject = role or "Resume"
        cp.category = "Resume"
    except Exception:
        pass

    # Save patched document
    doc.save(str(out_path))
    print(f"[Patcher] Successfully saved patched DOCX: {out_path}")

    return str(out_path)


def get_original_docx_path(user_data_dir: Optional[str | Path] = None) -> str | None:
    """
    Returns the path to the user's original uploaded DOCX.
    Checks user_data_dir first, then falls back to repository root.
    """
    candidates = []
    if user_data_dir:
        u_dir = Path(user_data_dir)
        docx_cand = u_dir / "master_resume_original.docx"
        if not docx_cand.exists():
            try:
                import db as db_layer
                if db_layer.is_db_available():
                    uname = u_dir.name
                    dbytes = db_layer.db_get_resume_docx(uname)
                    if dbytes:
                        u_dir.mkdir(parents=True, exist_ok=True)
                        with open(docx_cand, "wb") as f:
                            f.write(dbytes)
            except Exception:
                pass
        candidates.extend([
            docx_cand,
            u_dir / "master_resume_original.pdf",
        ])

    base_dir = Path(__file__).parent
    candidates.extend([
        base_dir / "master_resume_original.docx",
        base_dir / "master_resume_original.pdf",
    ])

    for p in candidates:
        if p.exists() and str(p).endswith(".docx"):
            return str(p)

    return None
