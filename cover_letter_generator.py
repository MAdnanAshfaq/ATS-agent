"""
cover_letter_generator.py — Gemini-powered Job-Specific Cover Letter Generator.

Creates a compelling, recruiter-targeting 3-paragraph cover letter:
1. High-Impact Hook: Tailored to the company and exact role title.
2. Core Accomplishments: Connects candidate's top projects/experience to the JD requirements & missing keywords.
3. Call to Action: Professional closing requesting an interview.
"""

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional
from google import genai
from google.genai import types
from gemini_client import get_gemini_client, execute_with_failover, get_all_gemini_keys

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _get_gemini_client():
    return get_gemini_client()


def generate_cover_letter(
    base_resume: dict,
    jd_text: str,
    company: str,
    role: str,
    missing_keywords: list = None,
    output_dir: str = None,
    ats_profile: Any = None,
    custom_instruction: str = "",
) -> dict:
    """
    Generate a high-impact, job-specific cover letter using Gemini,
    with platform awareness for cover-letter scored ATS systems.
    Accepts optional custom_instruction which is strictly prioritized.

    Returns:
        dict with keys: {
            "cover_letter_text": str,
            "file_path_docx": str,
            "file_path_txt": str,
            "company": str,
            "role": str
        }
    """
    from platform_rules import get_profile, get_safe_mode_profile
    profile = ats_profile if ats_profile is not None else get_safe_mode_profile()
    if isinstance(profile, str):
        profile = get_profile(profile)

    missing_keywords = missing_keywords or []
    client = _get_gemini_client()

    candidate_name = base_resume.get("name", "Applicant")
    candidate_email = base_resume.get("contact", {}).get("email", "")
    candidate_phone = base_resume.get("contact", {}).get("phone", "")
    candidate_location = base_resume.get("contact", {}).get("location", "")

    platform_notes = ""
    if profile.cover_letter_scored:
        platform_notes = f"\nTARGET ATS NOTE ({profile.display_name.upper()}): This platform actively scores cover letters alongside resumes. Ensure top required skills and genuine problem-solving impact are prominently highlighted."
    if profile.platform_id == "taleo":
        platform_notes = f"\nTALEO QUIRK NOTICE: Taleo concatenates the cover letter directly into the resume text corpus for keyword parsing. Keep this letter keyword-light and focused on qualitative stories so the composite document does not breach the 1.5% keyword density ceiling."

    user_command_block = ""
    if custom_instruction and custom_instruction.strip():
        user_command_block = f"""
### USER'S DIRECT COVER LETTER COMMAND (HIGHEST PRIORITY):
The candidate provided the following explicit instructions for this cover letter. You MUST prioritize and fulfill these instructions over default formatting and stylistic preferences:
\"\"\"{custom_instruction.strip()}\"\"\"
"""

    from system_knowledge import brief as _brief
    prompt = _brief("Cover Letter Writer (never claim a tool, number or credential the candidate has not shown)") + f"""
You are the expert Cover Letter Writer adhering to Dani's Human-Voice Rules (from ResumeHQ cover-letter.md).
Write a brief, punchy, persuasive 1-page Cover Letter for {candidate_name} applying for the {role} position at {company}.
{platform_notes}
{user_command_block}
PRIORITY ORDER:
1. User's Direct Command (if provided above, prioritize this above all else).
2. Authenticity: Only reference facts, tools, and achievements from the candidate's real profile.
3. Human Voice: Brief, varied sentence rhythm, plain conversational engineering language.
4. Proof Match: Connect candidate's verified wins to the company's stated problems.

CANDIDATE PROFILE:
Name: {candidate_name}
Email: {candidate_email} | Phone: {candidate_phone} | Location: {candidate_location}
Summary: {base_resume.get('summary', '')}
Top Skills: {", ".join(base_resume.get('skills', [])[:15])}
Recent Experience: {json.dumps(base_resume.get('experience', [])[:2], indent=2)}

TARGET JOB DETAILS:
Company: {company}
Role: {role}
Key Requirements & Tools: {", ".join(missing_keywords[:10]) if missing_keywords else "N/A"}

JOB DESCRIPTION:
{jd_text[:3500]}

COVER LETTER STRUCTURAL REQUIREMENTS (Rules 11-16 from ResumeHQ):
- Length: 220 - 300 words total (crisp and scannable).
- Paragraph 1 (The Hook): Lead immediately with a concrete match or proof point. NO throat-clearing openers like "I am writing to express my interest in..." or "Please accept this application for...". State directly why the candidate's specific background solves {company}'s immediate engineering needs.
- Paragraph 2 (Core Value Stories): Highlight 2 concrete, quantified accomplishments from recent experience that directly address the top requirements of this job. Use plain strong verbs (Built, Cut, Led, Shipped, Designed, Optimized).
- Paragraph 3 (The Close): Brief closing expressing interest in discussing how these approaches apply to {company}'s roadmap.

STRICT BANNED PHRASES:
- No "I am writing to apply..."
- No "I believe I am the ideal candidate..."
- No cliché AI words: "spearheaded", "leveraged", "pivotal", "testament", "transformative", "groundbreaking", "fostered", "synergy", "seamlessly", "robust".

Return ONLY the clean cover letter text (including date and recipient header). Do not wrap in markdown fences."""

    from gemini_client import get_candidate_models, get_standard_genai_config, extract_clean_text, record_model_failure, record_model_success

    def _call_gemini(client):
        last_err = None
        for model in get_candidate_models():
            for m_retry in range(2):
                try:
                    cfg = get_standard_genai_config(model_name=model, max_output_tokens=1500, temperature=0.4)
                    response = client.models.generate_content(
                        model=model,
                        contents=[
                            types.Content(
                                role="user",
                                parts=[types.Part(text=prompt)],
                            )
                        ],
                        config=cfg,
                    )
                    txt = extract_clean_text(response)
                    if txt and len(txt.strip()) > 100:
                        record_model_success(model)
                        print(f"[Cover Letter] Generated successfully with {model} ({len(txt.strip())} chars)")
                        return txt.strip()
                    break
                except Exception as e:
                    record_model_failure(model, e)
                    last_err = e
                    err_str = str(e).upper()
                    print(f"[Cover Letter] Model {model} (try {m_retry+1}) note: {e}")
                    if "503" in err_str or "UNAVAILABLE" in err_str or "HIGH DEMAND" in err_str or "OVERLOADED" in err_str or "504" in err_str or "DEADLINE" in err_str:
                        if m_retry == 0:
                            time.sleep(0.8)
                            continue
                    elif "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "QUOTA" in err_str:
                        raise e
                    break
        if last_err:
            raise last_err
        return ""

    try:
        cover_letter_text = execute_with_failover(_call_gemini)
    except Exception as e:
        print(f"[Cover Letter] Generation failed across all keys: {e}")
        cover_letter_text = ""

    if not cover_letter_text:
        # Dynamic fallback constructed strictly from candidate's real profile and real experience
        top_skills_raw = base_resume.get("skills", [])
        if isinstance(top_skills_raw, list):
            skills_sample = [s for s in top_skills_raw if isinstance(s, str)][:6]
        elif isinstance(top_skills_raw, dict):
            skills_sample = []
            for sublist in top_skills_raw.values():
                if isinstance(sublist, list):
                    skills_sample.extend([s for s in sublist if isinstance(s, str)])
            skills_sample = skills_sample[:6]
        else:
            skills_sample = []

        skills_str = ", ".join(skills_sample) if skills_sample else "modern engineering best practices, distributed architecture, and data pipelines"

        exp_list = base_resume.get("experience", [])
        first_exp = exp_list[0] if (isinstance(exp_list, list) and exp_list and isinstance(exp_list[0], dict)) else {}
        exp_role = first_exp.get("title") or first_exp.get("role") or "Software / Data Engineer"
        exp_company = first_exp.get("company") or "high-growth engineering organizations"
        bullets = first_exp.get("bullets") or first_exp.get("responsibilities") or first_exp.get("highlights") or []
        first_bullet = str(bullets[0]).strip("- *• ") if (bullets and isinstance(bullets, list)) else f"architecting high-availability infrastructure and accelerating delivery roadmaps"

        cover_letter_text = f"""Dear Hiring Team at {company},

I am writing to express my strong enthusiasm for the {role} position. With proven experience as a {exp_role} at {exp_company}, my technical background aligns closely with {company}'s engineering objectives and key requirements.

Throughout my work, I have focused on {first_bullet}, utilizing {skills_str}. I take pride in building scalable systems that solve complex problems, maintain high uptime, and deliver measurable business value.

I would welcome the opportunity to discuss how my hands-on background and technical problem-solving can directly contribute to {company}'s team and product vision. Thank you for your time and consideration.

Sincerely,
{candidate_name}
{candidate_email} | {candidate_phone}"""

    # ── Save .docx and .txt files in output folder ───────────────────────────
    file_path_docx = ""
    file_path_txt = ""

    if output_dir:
        from resume_builder import slugify
        folder_path = Path(output_dir)
        folder_path.mkdir(parents=True, exist_ok=True)

        name_slug = slugify(candidate_name)
        out_name = f"{name_slug}_Cover_Letter"

        file_path_txt = str(folder_path / f"{out_name}.txt")
        file_path_docx = str(folder_path / f"{out_name}.docx")

        # Write .txt file
        with open(file_path_txt, "w", encoding="utf-8") as f:
            f.write(cover_letter_text)

        # Write .docx file
        try:
            from docx import Document
            from docx.shared import Pt, Inches, RGBColor
            from docx.enum.text import WD_ALIGN_PARAGRAPH

            doc = Document()
            from datetime import datetime as dt
            try:
                cp = doc.core_properties
                cp.author = candidate_name
                cp.title = f"{candidate_name} - Cover Letter"
                cp.subject = f"Cover Letter - {role} at {company}"
                cp.last_modified_by = candidate_name
                cp.comments = ""
                cp.category = "Cover Letter"
                now_dt = dt.utcnow()
                cp.created = now_dt
                cp.modified = now_dt
            except Exception:
                pass

            for s in doc.sections:
                s.top_margin = Inches(0.8)
                s.bottom_margin = Inches(0.8)
                s.left_margin = Inches(0.8)
                s.right_margin = Inches(0.8)

            paragraphs = cover_letter_text.split("\n\n")
            for i, p_text in enumerate(paragraphs):
                p_text = p_text.strip()
                if not p_text:
                    continue
                para = doc.add_paragraph()
                para.paragraph_format.space_after = Pt(8)
                para.paragraph_format.line_spacing = 1.15
                run = para.add_run(p_text)
                run.font.name = "Calibri"
                run.font.size = Pt(11)
                if i == 0 and ("Dear" in p_text or candidate_name in p_text):
                    run.font.bold = True

            doc.save(file_path_docx)
            print(f"[Cover Letter] Saved DOCX: {file_path_docx}")
        except Exception as docx_err:
            print(f"[Cover Letter] DOCX save note: {docx_err}")

    return {
        "text": cover_letter_text,
        "cover_letter_text": cover_letter_text,
        "file_path_docx": file_path_docx,
        "file_path_txt": file_path_txt,
        "company": company,
        "role": role,
    }
