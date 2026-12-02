"""
outreach_generator.py - write, review and track outreach sequences.

Per contact the system writes a short sequence (first email, two follow-ups and a
LinkedIn note) shaped by who the person is (hiring manager, recruiter, peer, exec).
HollaBuddy then reviews it against the job and the candidate's real record and
FIXES what breaks the rules: unsourced numbers, AI tells, placeholders, length,
missing opt-out. What it cannot fix is returned as findings for the user.

Nothing here sends email. Steps move draft -> sent only when the user marks them.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from outreach_context import PERSONA_LABELS, _llm_json, new_id

# Day offsets from the first email, per persona.
SEQUENCE_DAYS = {
    "recruiter": (0, 3, 8),
    "hiring_manager": (0, 4, 10),
    "peer": (0, 4, 10),
    "skip_level": (0, 5, 12),
}

FIRST_EMAIL_MAX_WORDS = {"hiring_manager": 130, "recruiter": 120, "peer": 110, "skip_level": 120}
FOLLOWUP_MAX_WORDS = (0, 90, 60)
LINKEDIN_MAX_CHARS = 300

OPT_OUT_LINE = "If this isn't relevant, no worries. I won't follow up again."

REPLY_CLASSES = ("interested", "referral", "redirect", "not_now", "not_interested",
                 "opt_out", "auto_reply", "bounce", "other")

_PLAYBOOKS = {
    "recruiter": """RECRUITER playbook
- Email 1: say you applied for the role (include the req ID and the date applied if given), then 2-3 short lines
  mapping your strongest proof points to the top requirements, then ask them to take a look / flag it to the team.
  It is fine to say the resume is attached.
- Follow-up 1: one more proof point they have not seen yet. Same ask, shorter.
- Follow-up 2: two or three lines, polite close.""",
    "hiring_manager": """HIRING MANAGER playbook
- Email 1: open with the thing their team needs most (top requirement 1) and the ONE proof point that shows you
  have done it. Mention you applied. Ask for a 15-minute chat, or who the right person is. No attachment.
- Follow-up 1: a second requirement + proof point. Same small ask.
- Follow-up 2: two or three lines, polite close.""",
    "peer": """PEER playbook
- Email 1: a genuine, specific question about how the team works with the main tool/problem of the role, one line on
  your related work (one proof point), mention you applied. Do NOT ask for a referral yet.
- Follow-up 1: thank-you tone, short, and a soft ask: would they be open to passing your name to the hiring manager.
- Follow-up 2: two lines, polite close.""",
    "skip_level": """FOUNDER / EXEC playbook
- Email 1: one line on why the company/role caught your eye (only from the job posting), the ONE proof point most
  relevant to their top requirement, mention you applied, ask who owns the hire or for a short chat.
- Follow-up 1: a second proof point, same ask, shorter.
- Follow-up 2: two lines, polite close.""",
}

_OUTREACH_CLICHES = [
    "i hope this email finds you well", "i hope this finds you well", "i am writing to", "i'm writing to",
    "i wanted to reach out", "just following up", "just checking in", "bumping this", "touch base",
    "circle back", "passionate about", "i am excited to", "i'm excited to", "would love to pick your brain",
    "perfect fit", "ideal candidate", "dream job", "rockstar", "ninja", "synergy", "game-changer",
    "thrilled", "esteemed", "humbly",
]


# ── Time helpers ───────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _parse(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


# ── Grounding: which numbers is the candidate allowed to state ─────────────────

_NUM_RE = re.compile(r"(?<![\w.])(\$?\d[\d,]*(?:\.\d+)?)(\s?(?:%|x|k|m|b|bn|mm|\+)?)(?![\w])", re.IGNORECASE)


def _number_tokens(text: str) -> set[str]:
    out = set()
    for m in _NUM_RE.finditer(text or ""):
        out.add(m.group(1).replace(",", "").lstrip("$"))
    return out


def allowed_numbers(*sources: Any) -> set[str]:
    out: set[str] = set()
    for s in sources:
        text = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, default=str)
        out |= _number_tokens(text)
    return out


def ungrounded_numbers(text: str, allowed: set[str]) -> list[str]:
    """Numbers that state a result or scale but appear nowhere in the candidate's record or the job."""
    bad = []
    for m in _NUM_RE.finditer(text or ""):
        raw, suffix = m.group(1), (m.group(2) or "").strip()
        value = raw.replace(",", "").lstrip("$")
        is_metric = bool(suffix) or raw.startswith("$")
        try:
            small = float(value) <= 31
        except ValueError:
            small = False
        if small and not is_metric:
            continue  # "15-minute chat", "2 years", dates
        if value not in allowed:
            bad.append(m.group(0).strip())
    return bad


# ── Deterministic checks ───────────────────────────────────────────────────────

def _banned_terms() -> list[str]:
    terms = list(_OUTREACH_CLICHES)
    try:
        from human_voice_audit import load_ai_tells
        tells = load_ai_tells()
        terms += [t for t in tells.get("banned_words", []) if isinstance(t, str)]
        terms += [t for t in tells.get("cliche_openers", []) if isinstance(t, str)]
    except Exception:
        pass
    seen, out = set(), []
    for t in terms:
        t = t.lower().strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'’-]+\b", text or ""))


def auto_fix(text: str) -> str:
    """Fixes that need no judgement: dashes, stray whitespace, markdown."""
    t = text or ""
    t = t.replace(" — ", ", ").replace("—", ", ").replace(" – ", ", ")
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def check_step(step: dict, persona: str, allowed: set[str], banned: list[str]) -> list[str]:
    """Problems with one step. Empty list means it passes."""
    issues = []
    body = step.get("body") or ""
    text = f"{step.get('subject') or ''}\n{body}"
    low = text.lower()

    for term in banned:
        if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", low):
            issues.append(f'Uses "{term}", which reads as generic or AI-written.')
    if re.search(r"\[[^\]]{1,40}\]|\{\{|\}\}|<[A-Za-z ]{2,30}>|\bX{2,}%?|\bN users\b", text):
        issues.append("Contains a placeholder that was never filled in.")
    for n in ungrounded_numbers(body, allowed):
        issues.append(f'States "{n}", which is not in your resume or the job posting.')

    if step["channel"] == "linkedin":
        if len(body) > LINKEDIN_MAX_CHARS:
            issues.append(f"LinkedIn note is {len(body)} characters; the limit is {LINKEDIN_MAX_CHARS}.")
    else:
        idx = step.get("step", 0)
        limit = FIRST_EMAIL_MAX_WORDS.get(persona, 120) if idx == 0 else FOLLOWUP_MAX_WORDS[min(idx, 2)]
        wc = _word_count(body.replace(OPT_OUT_LINE, ""))  # the required opt-out line is free
        if wc > limit * 1.25:
            issues.append(f"{wc} words, far over {limit}; cut it down.")
        elif wc > limit:
            issues.append(f"{wc} words; keep it under {limit} so it gets read.")
        if idx == 0 and not (step.get("subject") or "").strip():
            issues.append("Missing subject line.")
        if idx == 0 and persona == "hiring_manager" and re.search(r"\battach", low):
            issues.append("Don't attach a resume in a first email to a hiring manager; link or offer it instead.")
        if body.count("?") > 2:
            issues.append("More than two questions; keep one clear ask.")
    return issues


# ── Sequence generation ────────────────────────────────────────────────────────

def _context_block(campaign: dict) -> str:
    ctx = campaign.get("context") or {}
    lines = [f"Company: {ctx.get('company') or campaign.get('company')}",
             f"Role: {ctx.get('role') or campaign.get('role')}"]
    if ctx.get("req_id"):
        lines.append(f"Req ID: {ctx['req_id']}")
    if campaign.get("applied_at"):
        lines.append(f"Candidate applied on: {campaign['applied_at'][:10]}")
    else:
        lines.append("Candidate applied on: (not recorded; say 'I applied' without a date)")
    if ctx.get("team_hint"):
        lines.append(f"Team: {ctx['team_hint']}")
    hooks = ctx.get("hooks") or []
    if hooks:
        lines.append("\nCOMPANY FACTS (from their own website; mention at most ONE, only if it fits naturally):")
        lines.extend(f"- {h.get('fact')}" for h in hooks)
    else:
        lines.append("\nCOMPANY FACTS: none researched. Say nothing about the company beyond the job posting.")
    lines.append("\nTOP REQUIREMENTS -> candidate's proof (use ONLY these proofs for claims about results):")
    for i, r in enumerate(ctx.get("top_requirements") or [], start=1):
        proof = r.get("proof_point") or "(no direct proof; do not claim this one)"
        where = f" [{r['proof_where']}]" if r.get("proof_where") else ""
        lines.append(f"{i}. {r.get('requirement')} -> {proof}{where}")
    return "\n".join(lines)


def _empty_steps(persona: str) -> list[dict]:
    days = SEQUENCE_DAYS.get(persona, SEQUENCE_DAYS["hiring_manager"])
    steps = [{"id": new_id("st"), "step": i, "channel": "email", "day": d, "subject": "", "body": "",
              "status": "draft", "due_at": "", "sent_at": ""} for i, d in enumerate(days)]
    steps.append({"id": new_id("st"), "step": 0, "channel": "linkedin", "day": 0, "subject": "", "body": "",
                  "status": "draft", "due_at": "", "sent_at": ""})
    return steps


def _fallback_sequence(campaign: dict, contact: dict, candidate: dict) -> dict:
    """Plain, honest sequence built only from the context pack (used when no model answers)."""
    ctx = campaign.get("context") or {}
    role, company = ctx.get("role") or campaign.get("role"), ctx.get("company") or campaign.get("company")
    reqs = [r for r in ctx.get("top_requirements") or [] if r.get("proof_point")]
    first = contact.get("first_name") or "there"
    p1 = reqs[0] if reqs else None
    p2 = reqs[1] if len(reqs) > 1 else None
    req = f" (req {ctx['req_id']})" if ctx.get("req_id") else ""
    line1 = (f"Your posting puts weight on {p1['requirement']}. In my current work: {p1['proof_point'].rstrip('.')}."
             if p1 else f"My background lines up with what the {role} posting asks for.")
    ask = {"recruiter": "Could you take a look and flag it to the team if it fits?",
           "peer": "How does the team split work on this day to day?"}.get(
        contact.get("persona"), "Would you be open to a 15-minute chat, or point me to the right person?")
    e1 = f"Hi {first},\n\nI applied for the {role} role at {company}{req}. {line1}\n\n{ask}"
    e2 = (f"Hi {first},\n\nOne more relevant example on {p2['requirement']}: {p2['proof_point'].rstrip('.')}.\n\n{ask}"
          if p2 else f"Hi {first},\n\nFollowing up on my note about the {role} role. {ask}")
    e3 = f"Hi {first},\n\nI'll leave it here. Thanks for reading, and good luck with the hire."
    li = f"Hi {first}, I applied for the {role} role at {company} and would like to connect."
    return {"emails": [{"subject": f"{role} application", "body": e1}, {"body": e2}, {"body": e3}],
            "linkedin_note": li[:LINKEDIN_MAX_CHARS], "grounding": [], "source": "rules"}


def _current_drafts_block(contact: dict, revising: bool) -> str:
    """On a rewrite, the writer revises what's there (keeping what works) instead of
    starting over, and never repeats what was already sent."""
    steps = (contact.get("sequence") or {}).get("steps") or []
    if not steps:
        return ""

    def label(st):
        return "LinkedIn note" if st["channel"] == "linkedin" else ("Email 1" if st["step"] == 0 else f"Follow-up {st['step']}")

    def line(st, n):
        subj = f"{st.get('subject')} | " if st.get("subject") else ""
        return f"- {label(st)}: {subj}{(st.get('body') or '')[:n]}"

    sent = [st for st in steps if st.get("status") == "sent"]
    drafts = [st for st in steps if st.get("status") == "draft" and (st.get("body") or "").strip()]
    out = ""
    nl = "\n"
    if sent:
        out += (nl + "ALREADY SENT (the new messages continue from these and must not repeat them; "
                "return them unchanged in their slots):" + nl + nl.join(line(st, 700) for st in sent) + nl)
    if revising and drafts:
        out += (nl + "CURRENT DRAFTS (revise these per the instruction; keep what already works):" + nl
                + nl.join(line(st, 900) for st in drafts) + nl)
    return out


def _person_block(contact: dict) -> str:
    notes = (contact.get("notes") or "").strip()
    if not notes:
        return ""
    return (f"\nWHAT THE CANDIDATE KNOWS ABOUT {contact.get('full_name') or 'THIS PERSON'} (their own notes; true):\n"
            f"{notes[:1500]}\nUse what helps (how they're connected, what this person works on) in email 1, "
            "in plain words. Don't add to it or exaggerate it.\n")


def _generate_raw(campaign: dict, contact: dict, candidate: dict, master: dict, instruction: str) -> dict:
    persona = contact.get("persona") or "hiring_manager"
    from system_knowledge import brief as _brief
    custom = f'\nUSER\'S INSTRUCTION (follow it unless it breaks a rule): "{instruction.strip()}"\n' if instruction.strip() else ""
    custom += _current_drafts_block(contact, bool(instruction.strip()))
    prompt = _brief("Outreach Writer (cold emails to people at the company; every claim must come from the proofs given)") + f"""
Write a short cold-outreach sequence from {candidate.get('name') or 'the candidate'} to
{contact.get('full_name')} ({contact.get('title') or PERSONA_LABELS.get(persona)}) about the role below.
Goal: a reply that leads to an interview. The reader is busy and gets many of these.

{_context_block(campaign)}
{_person_block(contact)}
CANDIDATE (background only; result claims must come from the proofs above):
Summary: {(master.get('summary') or '')[:600]}
Skills: {', '.join(s for s in (master.get('skills') or []) if isinstance(s, str))[:400]}

{_PLAYBOOKS.get(persona, _PLAYBOOKS['hiring_manager'])}
{custom}
RULES
- Plain text. Sound like a real person writing one email, not a template. Short sentences, varied length.
- Address them by first name ("Hi {contact.get('first_name') or ''},"). No sign-off or signature; it is added later.
- Every result, number, tool or scope claim must come from the proofs listed above. Never add a number.
- Never pretend familiarity ("loved your post", "big fan") and never invent facts about the company.
- One clear ask per email. No "I hope this finds you well", "I'm writing to", "just following up", "passionate".
- Email 1: max {FIRST_EMAIL_MAX_WORDS.get(persona, 120)} words, specific subject line (max 8 words, no clickbait).
- Follow-up 1: max 90 words and must add something new. Follow-up 2: max 60 words and end with exactly:
  "{OPT_OUT_LINE}"
- LinkedIn note: max 280 characters, no links.

Return JSON:
{{
  "emails": [
    {{"subject": "...", "body": "..."}},
    {{"body": "..."}},
    {{"body": "..."}}
  ],
  "linkedin_note": "...",
  "grounding": [{{"claim": "short claim made", "source": "proof N | posting"}}]
}}"""
    result = _llm_json(prompt, "Outreach Writer", temperature=0.55, max_tokens=1800)
    if isinstance(result, dict) and isinstance(result.get("emails"), list) and len(result["emails"]) >= 3:
        result["source"] = "llm"
        return result
    return _fallback_sequence(campaign, contact, candidate)


def _fill_steps(raw: dict, persona: str, signature: str) -> list[dict]:
    steps = _empty_steps(persona)
    emails = raw.get("emails") or []
    subject0 = auto_fix(str((emails[0] or {}).get("subject") or "")).strip().strip('"') if emails else ""
    for s in steps:
        if s["channel"] == "email":
            e = emails[s["step"]] if s["step"] < len(emails) and isinstance(emails[s["step"]], dict) else {}
            s["body"] = auto_fix(str(e.get("body") or ""))
            s["subject"] = subject0 if s["step"] == 0 else (f"Re: {subject0}" if subject0 else "")
        else:
            s["body"] = auto_fix(str(raw.get("linkedin_note") or ""))[:LINKEDIN_MAX_CHARS]
    _ensure_opt_out(steps)
    for s in steps:
        if s["channel"] == "email" and signature and signature not in s["body"]:
            s["signature"] = signature
    return steps


def _ensure_opt_out(steps: list[dict]) -> None:
    """The last email of the sequence always lets them opt out."""
    last = max((s for s in steps if s["channel"] == "email"), key=lambda s: s["step"], default=None)
    if last and last.get("status", "draft") == "draft" and "won't follow up" not in last["body"].lower() and "will not follow up" not in last["body"].lower():
        last["body"] = f"{last['body'].rstrip()}\n\n{OPT_OUT_LINE}"


def _fix_with_llm(steps: list[dict], issues: dict[str, list[str]], campaign: dict) -> dict[str, dict]:
    flagged = [s for s in steps if issues.get(s["id"])]
    if not flagged:
        return {}
    payload = [{"id": s["id"], "kind": "linkedin" if s["channel"] == "linkedin" else f"email {s['step'] + 1}",
                "subject": s["subject"] if s["step"] == 0 and s["channel"] == "email" else "",
                "body": s["body"], "problems": issues[s["id"]]} for s in flagged]
    from system_knowledge import brief as _brief
    prompt = _brief("HollaBuddy, reviewing outreach emails (fix them, do not just report)") + f"""
Fix each message below so every listed problem is gone. Keep the meaning, the ask and the person's name.
Use only these proofs for any result or number; if a number is not here, remove it rather than change it:

{_context_block(campaign)}

Keep emails short and plain. Keep the final follow-up's closing line "{OPT_OUT_LINE}" if present.

Return JSON: {{"fixed": [{{"id": "...", "subject": "...", "body": "..."}}]}}

MESSAGES:
{json.dumps(payload, ensure_ascii=False, indent=1)}"""
    result = _llm_json(prompt, "HollaBuddy Outreach Review", temperature=0.3, max_tokens=1600)
    out = {}
    if isinstance(result, dict):
        for item in result.get("fixed") or []:
            if isinstance(item, dict) and item.get("id") and item.get("body"):
                out[item["id"]] = item
    return out


def review_steps(steps: list[dict], campaign: dict, persona: str, allowed: set[str], use_llm: bool = True) -> dict:
    """HollaBuddy review: check, fix what it can, report what's left. Mutates steps in place."""
    banned = _banned_terms()
    reviewable = [s for s in steps if s["status"] == "draft"]
    before = {s["id"]: check_step(s, persona, allowed, banned) for s in reviewable}
    changes: list[str] = []
    # Only hard problems cost a model call; a slightly long email is just reported.
    hard = {k: [p for p in v if not p.endswith("so it gets read.")] for k, v in before.items()}
    if use_llm and any(hard.values()):
        fixes = _fix_with_llm(reviewable, hard, campaign)
        for s in reviewable:
            fx = fixes.get(s["id"])
            if not fx:
                continue
            candidate = dict(s, body=auto_fix(fx["body"]))
            if s["channel"] == "email" and s["step"] == 0 and fx.get("subject"):
                candidate["subject"] = auto_fix(fx["subject"]).strip('"')
            # Keep the fix only if it is no worse than what we had.
            if len(check_step(candidate, persona, allowed, banned)) <= len(before[s["id"]]):
                label = "LinkedIn note" if s["channel"] == "linkedin" else f"Email {s['step'] + 1}"
                changes.append(f"{label}: fixed " + "; ".join(p.rstrip('.') for p in hard[s["id"]])[:300])
                s["body"], s["subject"] = candidate["body"], candidate["subject"]
        subject0 = next((s["subject"] for s in steps if s["channel"] == "email" and s["step"] == 0), "")
        for s in steps:
            if s["channel"] == "email" and s["step"] > 0 and s["status"] == "draft" and subject0:
                s["subject"] = f"Re: {subject0}"
        _ensure_opt_out(steps)
    findings = []
    for s in reviewable:
        label = "LinkedIn note" if s["channel"] == "linkedin" else f"Email {s['step'] + 1}"
        for p in check_step(s, persona, allowed, banned):
            findings.append({"step_id": s["id"], "label": label, "issue": p})
    return {"reviewed_at": _iso(_now()), "changes": changes, "findings": findings, "passed": not findings}


def generate_sequence(campaign: dict, contact: dict, master: dict, candidate: dict,
                      allowed: set[str], instruction: str = "", use_llm: bool = True) -> dict:
    """New sequence for a contact. Steps already sent are kept as they are."""
    persona = contact.get("persona") or "hiring_manager"
    raw = _generate_raw(campaign, contact, candidate, master, instruction) if use_llm \
        else _fallback_sequence(campaign, contact, candidate)
    new_steps = _fill_steps(raw, persona, candidate.get("signature", ""))

    old = (contact.get("sequence") or {}).get("steps") or []
    sent = {(s["channel"], s["step"]): s for s in old if s.get("status") in ("sent", "skipped")}
    steps = [sent.get((s["channel"], s["step"]), s) for s in new_steps]
    if any(s["channel"] == "email" and s["step"] == 0 and s["status"] == "sent" for s in steps):
        subject0 = next(s["subject"] for s in steps if s["channel"] == "email" and s["step"] == 0)
        for s in steps:
            if s["channel"] == "email" and s["step"] > 0 and s["status"] == "draft":
                s["subject"] = f"Re: {subject0}"

    review = review_steps(steps, campaign, persona, allowed, use_llm=use_llm)
    sequence = {"generated_at": _iso(_now()), "source": raw.get("source", "llm"),
                "instruction": instruction.strip()[:500], "steps": steps,
                "grounding": raw.get("grounding") or [], "review": review}
    schedule(sequence)
    return sequence


# ── Scheduling & state changes ─────────────────────────────────────────────────

def schedule(sequence: dict) -> None:
    """Set due dates: first email + LinkedIn note due now; follow-ups relative to when email 1 was sent."""
    steps = sequence.get("steps") or []
    first = next((s for s in steps if s["channel"] == "email" and s["step"] == 0), None)
    anchor = _parse(first.get("sent_at")) if first else None
    for s in steps:
        if s["status"] != "draft":
            continue
        if s["step"] == 0:
            s["due_at"] = s.get("due_at") or _iso(_now())
        elif anchor:
            s["due_at"] = _iso(anchor + timedelta(days=int(s.get("day") or 0)))
        else:
            s["due_at"] = ""


def _find_step(contact: dict, step_id: str) -> dict:
    for s in (contact.get("sequence") or {}).get("steps") or []:
        if s["id"] == step_id:
            return s
    raise KeyError("Step not found")


def mark_step(contact: dict, step_id: str, action: str) -> dict:
    """action: 'sent' | 'skip' | 'undo'. Returns the step."""
    if contact.get("status") in ("bounced", "opted_out"):
        raise ValueError(f"This contact is {contact['status'].replace('_', ' ')}; nothing more can be sent.")
    seq = contact.get("sequence") or {}
    step = _find_step(contact, step_id)
    if step["status"] == "stopped" and action != "undo":
        raise ValueError("This sequence stopped because they replied.")
    if action == "sent":
        if step["channel"] == "email" and step["step"] > 0:
            prev = next((s for s in seq["steps"] if s["channel"] == "email" and s["step"] == step["step"] - 1), None)
            if prev and prev["status"] == "draft":
                raise ValueError("Send the earlier email first (or skip it).")
        step["status"], step["sent_at"] = "sent", _iso(_now())
        from outreach_context import add_tag
        add_tag(contact, "contacted")
        if step["channel"] == "email" and step["step"] == 0:
            contact["contacted_at"] = step["sent_at"]
        if contact.get("status") == "new":
            contact["status"] = "active"
    elif action == "skip":
        step["status"], step["sent_at"] = "skipped", ""
    elif action == "undo":
        step["status"], step["sent_at"] = "draft", ""
    else:
        raise ValueError("Unknown action")
    schedule(seq)
    return step


def edit_step(contact: dict, step_id: str, subject: Optional[str], body: Optional[str],
              campaign: dict, allowed: set[str]) -> dict:
    step = _find_step(contact, step_id)
    if step["status"] != "draft":
        raise ValueError("This message was already sent or skipped.")
    if body is not None:
        step["body"] = auto_fix(body)[: (LINKEDIN_MAX_CHARS if step["channel"] == "linkedin" else 5000)]
    if subject is not None and step["channel"] == "email":
        step["subject"] = subject.strip()[:200]
        if step["step"] == 0:
            for s in contact["sequence"]["steps"]:
                if s["channel"] == "email" and s["step"] > 0 and s["status"] == "draft":
                    s["subject"] = f"Re: {step['subject']}" if step["subject"] else ""
    # Re-check the whole sequence (deterministic only, the user's words are not rewritten).
    contact["sequence"]["review"] = review_steps(contact["sequence"]["steps"], campaign,
                                                 contact.get("persona") or "hiring_manager", allowed, use_llm=False)
    return step


_ANSWERED_TAGS = {"replied", "not_interested", "call", "referred", "interview", "offer"}


def manual_followup_state(contact: dict, now: Optional[datetime] = None) -> Optional[dict]:
    """Follow-up reminders for someone contacted outside the app's own sequence
    (tagged Contacted, own email). Same spacing as the generated sequences:
    e.g. hiring manager: day 4 and day 10 after first contact."""
    now = now or _now()
    if contact.get("status") not in ("new", "active") or contact.get("followups_stopped"):
        return None
    if set(contact.get("tags") or []) & _ANSWERED_TAGS:
        return None
    steps = (contact.get("sequence") or {}).get("steps") or []
    if any(s["channel"] == "email" and s["status"] == "sent" for s in steps):
        return None  # the app's sequence schedules these
    start = _parse(contact.get("contacted_at") or "")
    if not start:
        return None
    days = SEQUENCE_DAYS.get(contact.get("persona") or "", SEQUENCE_DAYS["hiring_manager"])
    done_list = contact.get("manual_followups") or []
    done, total = len(done_list), len(days) - 1
    if done >= total:
        return {"step": done, "total": total, "finished": True, "due": False, "next_at": ""}
    last = (_parse(done_list[-1]) or start) if done else start
    next_at = last + timedelta(days=days[done + 1] - days[done])
    snooze = _parse(contact.get("followup_snooze_until") or "")
    if snooze and snooze > next_at:
        next_at = snooze
    due = next_at <= now
    return {"step": done + 1, "total": total, "finished": False, "due": due, "next_at": _iso(next_at),
            "overdue_days": max(0, (now - next_at).days) if due else 0}


def record_manual_followup(contact: dict, action: str, days: int = 2) -> None:
    """action: done | snooze | stop | resume"""
    if action == "done":
        contact.setdefault("manual_followups", []).append(_iso(_now()))
        contact["followup_snooze_until"] = ""
    elif action == "snooze":
        contact["followup_snooze_until"] = _iso(_now() + timedelta(days=max(1, min(int(days or 2), 30))))
    elif action == "stop":
        contact["followups_stopped"] = True
    elif action == "resume":
        contact["followups_stopped"] = False
    else:
        raise ValueError("Unknown follow-up action")


def due_items(campaign: dict, now: Optional[datetime] = None) -> list[dict]:
    """Steps ready to send today across a campaign's contacts (app-written sequences
    and follow-ups for people contacted by hand)."""
    now = now or _now()
    out = []
    for c in campaign.get("contacts") or []:
        if c.get("status") not in ("new", "active"):
            continue
        manual = manual_followup_state(c, now)
        if manual and manual["due"]:
            out.append({"job_key": campaign.get("job_key"), "company": campaign.get("company"),
                        "role": campaign.get("role"), "contact_id": c["id"], "contact_name": c.get("full_name"),
                        "persona": c.get("persona"), "step_id": "", "channel": "email", "kind": "manual",
                        "step": manual["step"], "due_at": manual["next_at"], "overdue_days": manual["overdue_days"]})
        steps = (c.get("sequence") or {}).get("steps") or []
        for s in steps:
            if s["status"] != "draft":
                continue
            due = _parse(s.get("due_at"))
            if not due or due > now:
                continue
            if s["channel"] == "email" and s["step"] > 0:
                prev = next((p for p in steps if p["channel"] == "email" and p["step"] == s["step"] - 1), None)
                if prev and prev["status"] == "draft":
                    continue
            out.append({"job_key": campaign.get("job_key"), "company": campaign.get("company"),
                        "role": campaign.get("role"), "contact_id": c["id"], "contact_name": c.get("full_name"),
                        "persona": c.get("persona"), "step_id": s["id"], "channel": s["channel"], "kind": "sequence",
                        "step": s["step"], "due_at": s["due_at"],
                        "overdue_days": max(0, (now - due).days)})
    return out


# ── Replies ────────────────────────────────────────────────────────────────────

def _classify_reply_rules(text: str) -> str:
    t = (text or "").lower()
    if any(k in t for k in ("delivery status notification", "undeliverable", "address not found",
                            "mail delivery failed", "could not be delivered")):
        return "bounce"
    if any(k in t for k in ("out of office", "out of the office", "on leave", "away until", "automatic reply", "auto-reply")):
        return "auto_reply"
    if any(k in t for k in ("unsubscribe", "remove me", "stop emailing", "do not contact", "don't contact")):
        return "opt_out"
    if any(k in t for k in ("not interested", "no longer", "position has been filled", "role has been filled",
                            "moved forward with other", "not a fit")):
        return "not_interested"
    if any(k in t for k in ("reach out to", "talk to", "speak with", "contact ", "cc'd", "cc’d", "looping in")):
        return "redirect"
    if any(k in t for k in ("referred", "referral", "i'll refer", "i will refer", "pass your", "forwarded your")):
        return "referral"
    if any(k in t for k in ("let's chat", "happy to chat", "schedule", "calendly", "available", "set up a call", "interview")):
        return "interested"
    if any(k in t for k in ("next quarter", "not right now", "later this year", "check back")):
        return "not_now"
    return "other"


def classify_reply(text: str, campaign: dict, contact: dict, candidate: dict, use_llm: bool = True) -> dict:
    """Classify a reply and draft the candidate's answer."""
    text = (text or "").strip()[:6000]
    result = None
    # Bounces, out-of-office and unsubscribe need no model and no drafted answer.
    rule = _classify_reply_rules(text)
    if rule in ("bounce", "auto_reply", "opt_out"):
        use_llm = False
    if use_llm and text:
        from system_knowledge import brief as _brief
        prompt = _brief("HollaBuddy, handling a reply to the candidate's outreach") + f"""
{contact.get('full_name')} ({contact.get('title') or PERSONA_LABELS.get(contact.get('persona'), '')}) replied to
{candidate.get('name') or 'the candidate'}'s outreach about this role.

{_context_block(campaign)}

THEIR REPLY:
\"\"\"{text}\"\"\"

Return JSON:
{{
  "classification": one of {list(REPLY_CLASSES)},
  "summary": "one line: what they said / want",
  "suggested_response": "the candidate's reply, plain text, under 120 words, no signature. Empty for bounce/auto_reply/opt_out.",
  "next_step": "one short line telling the candidate what to do next",
  "referred_contact": {{"full_name": "", "title": "", "email": ""}} or null
}}
Classes: interested = wants to talk/move forward; referral = will refer or forwarded; redirect = names someone else
to contact; not_now = maybe later; not_interested = no; opt_out = asks not to be contacted; auto_reply = out of office;
bounce = delivery failure."""
        result = _llm_json(prompt, "Reply Classifier", temperature=0.3, max_tokens=900)
    if not isinstance(result, dict) or result.get("classification") not in REPLY_CLASSES:
        cls = _classify_reply_rules(text)
        result = {"classification": cls, "summary": "", "suggested_response": "",
                  "next_step": "", "referred_contact": None}
    ref = result.get("referred_contact")
    if not (isinstance(ref, dict) and (ref.get("full_name") or "").strip()):
        result["referred_contact"] = None
    result["suggested_response"] = auto_fix(str(result.get("suggested_response") or ""))
    return result


def apply_reply(campaign: dict, contact: dict, text: str, analysis: dict) -> dict:
    """Record a reply and update the contact, its sequence and the campaign."""
    cls = analysis.get("classification", "other")
    entry = {"id": new_id("rp"), "received_at": _iso(_now()), "text": (text or "").strip()[:6000], **analysis}
    contact.setdefault("replies", []).append(entry)
    stop = cls != "auto_reply"
    if stop:
        for s in (contact.get("sequence") or {}).get("steps") or []:
            if s["status"] == "draft":
                s["status"] = "stopped"
    if cls == "bounce":
        contact["status"], contact["email_status"] = "bounced", "bounced"
    elif cls == "opt_out":
        contact["status"] = "opted_out"
    elif cls != "auto_reply":
        contact["status"] = "replied"
    if cls not in ("auto_reply", "bounce"):
        from outreach_context import add_tag
        add_tag(contact, "replied")
        if cls == "referral":
            add_tag(contact, "referred")
        elif cls == "not_interested":
            add_tag(contact, "not_interested")
    if cls not in ("auto_reply", "bounce", "opt_out") and campaign.get("status") in ("draft", "active"):
        campaign["status"] = "replied"
    return entry


# ── Results ────────────────────────────────────────────────────────────────────

POSITIVE = ("interested", "referral", "redirect")


def stats(campaigns: list[dict]) -> dict:
    """Reply and conversion rates overall and per persona, for people actually contacted
    (sent from here, or tagged Contacted/Replied by hand)."""
    from outreach_context import CONVERTED_TAGS
    rows: dict[str, dict] = {}
    blank = {"contacted": 0, "replied": 0, "positive": 0, "bounced": 0, "converted": 0}
    total = dict(blank)
    tag_counts: dict[str, int] = {}
    for camp in campaigns:
        for c in camp.get("contacts") or []:
            tags = set(c.get("tags") or [])
            for t in tags:
                tag_counts[t] = tag_counts.get(t, 0) + 1
            steps = (c.get("sequence") or {}).get("steps") or []
            replies = [r for r in c.get("replies") or [] if r.get("classification") != "auto_reply"]
            contacted = any(s.get("status") == "sent" for s in steps) or bool(tags & {"contacted", "replied"}) \
                or bool(replies) or bool(tags & set(CONVERTED_TAGS))
            if not contacted:
                continue
            row = rows.setdefault(c.get("persona") or "other", dict(blank))
            bounced = c.get("status") == "bounced" or any(r.get("classification") == "bounce" for r in replies)
            replied = any(r.get("classification") != "bounce" for r in replies) or "replied" in tags
            positive = any(r.get("classification") in POSITIVE for r in replies) or bool(tags & set(CONVERTED_TAGS))
            converted = bool(tags & set(CONVERTED_TAGS))
            for bucket in (row, total):
                bucket["contacted"] += 1
                bucket["replied"] += int(replied)
                bucket["positive"] += int(positive)
                bucket["bounced"] += int(bounced)
                bucket["converted"] += int(converted)

    def rate(b):
        delivered = b["contacted"] - b["bounced"]
        return round(100 * b["replied"] / delivered) if delivered > 0 else None

    return {
        "total": {**total, "reply_rate": rate(total)},
        "by_persona": {k: {**v, "reply_rate": rate(v)} for k, v in rows.items()},
        "interviewing": sum(1 for c in campaigns if c.get("status") == "interviewing"),
        "tags": tag_counts,
    }
