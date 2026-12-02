"""
outreach_routes.py - HTTP API for the Outreach tab.

Built as a blueprint factory so app.py only passes in how to find the current
user, their output folder, settings and master resume (and tests can pass stubs).

All routes are per-user: a campaign key is only ever looked up under the
logged-in user's name.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from flask import Blueprint, jsonify, request

import email_finder
import outreach_store as store
from outreach_context import (
    MAX_CONTACTS_PER_CAMPAIGN, PERSONA_LABELS, PERSONAS, build_context, candidate_profile,
    make_contact, parse_contacts_csv,
)
from outreach_generator import (
    allowed_numbers, apply_reply, classify_reply, due_items, edit_step, generate_sequence, mark_step,
)

CAMPAIGN_STATUSES = ("draft", "active", "replied", "interviewing", "closed")
MAX_CSV_BYTES = 2 * 1024 * 1024


def _err(message: str, code: int = 400):
    return jsonify({"success": False, "error": message}), code


def _summary(c: dict) -> dict:
    contacts = c.get("contacts") or []
    steps = [s for ct in contacts for s in ((ct.get("sequence") or {}).get("steps") or [])]
    return {
        "job_key": c.get("job_key"), "company": c.get("company"), "role": c.get("role"),
        "url": c.get("url"), "status": c.get("status"), "applied_at": c.get("applied_at"),
        "contacts": len(contacts),
        "sent": sum(1 for s in steps if s.get("status") == "sent"),
        "replies": sum(len(ct.get("replies") or []) for ct in contacts),
        "due": len(due_items(c)),
        "updated_at": c.get("updated_at"),
    }


def create_outreach_blueprint(
    login_required: Callable,
    get_username: Callable[[], str],
    get_output_dir: Callable[[], Path],
    get_settings: Callable[[], dict],
    load_master_resume: Callable[[], dict],
    use_llm: bool = True,
) -> Blueprint:
    bp = Blueprint("outreach", __name__, url_prefix="/api/outreach")

    @contextmanager
    def _llm_scope(settings: dict | None = None, offset: int = 0) -> Iterator[dict]:
        """Pin this thread to the user's keys, preferring ones no other feature is
        using right now (so outreach never slows a resume run), then unpin."""
        info: dict = {}
        try:
            from gemini_client import pin_thread_for_feature
            # Short emails: a stalled connection should fail over fast instead of waiting 30s.
            info = pin_thread_for_feature(settings if settings is not None else (get_settings() or {}),
                                          owner="outreach", offset=offset, timeout_seconds=20)
        except Exception:
            pass
        try:
            yield info
        finally:
            try:
                from gemini_client import clear_thread_gemini_keys
                clear_thread_gemini_keys()
            except Exception:
                pass

    def _learn_from(user: str, out: Path, camp: dict, contacts: list[dict], source: str) -> None:
        """Learn the company's email format from confirmed addresses; fill in the domain."""
        confirmed = [c for c in contacts if c.get("email") and c.get("email_status") == "verified"]
        ctx = camp.setdefault("context", {})
        if not ctx.get("company_domain"):
            for c in contacts:
                d = (c.get("email") or "").split("@")[-1]
                if c.get("email") and d not in email_finder.FREE_MAIL:
                    ctx["company_domain"] = d
                    break
        if confirmed:
            with store.email_patterns(user, out) as patterns:
                for c in confirmed:
                    email_finder.learn(patterns, c["email"], c["full_name"], source)

    def _load(job_key: str) -> tuple[str, Path, str, dict]:
        user, out = get_username(), get_output_dir()
        key = store.normalize_job_key(job_key)
        camp = store.get_campaign(user, out, key)
        if camp is None:
            raise LookupError("Outreach campaign not found")
        return user, out, key, camp

    def _contact(camp: dict, contact_id: str) -> dict:
        for c in camp.get("contacts") or []:
            if c.get("id") == contact_id:
                return c
        raise LookupError("Contact not found")

    def _allowed(user: str, out: Path, camp: dict, master: dict) -> set[str]:
        run = store.load_run(user, out, camp["job_key"]) or {}
        return allowed_numbers(master, run.get("tailored_resume") or {}, run.get("jd_text") or "",
                               camp.get("context") or {}, camp.get("applied_at") or "")

    def _respond(camp: dict, **extra: Any):
        return jsonify({"success": True, "campaign": camp, "summary": _summary(camp), **extra})

    def _guard(fn: Callable) -> Callable:
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except LookupError as e:
                return _err(str(e).strip("'\""), 404)
            except ValueError as e:
                return _err(str(e), 400)
        wrapper.__name__ = fn.__name__
        return login_required(wrapper)

    # ── Campaigns ──────────────────────────────────────────────────────────────

    @bp.route("/meta", methods=["GET"])
    @_guard
    def meta():
        return jsonify({"personas": [{"id": p, "label": PERSONA_LABELS[p]} for p in PERSONAS],
                        "statuses": list(CAMPAIGN_STATUSES), "max_contacts": MAX_CONTACTS_PER_CAMPAIGN})

    @bp.route("/campaigns", methods=["GET"])
    @_guard
    def list_campaigns():
        camps = store.list_campaigns(get_username(), get_output_dir())
        return jsonify({"success": True, "campaigns": [_summary(c) for c in camps]})

    @bp.route("/campaigns", methods=["POST"])
    @_guard
    def create_campaign():
        data = request.get_json(silent=True) or {}
        user, out = get_username(), get_output_dir()
        key = store.normalize_job_key(data.get("job_key", ""))
        rebuild = bool(data.get("rebuild"))
        existing = store.get_campaign(user, out, key)
        if existing and not rebuild:
            return _respond(existing, created=False)
        run = store.load_run(user, out, key)
        if not run:
            return _err("That job isn't in your history any more.", 404)
        with _llm_scope():
            context = build_context(run, use_llm=use_llm)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key) or {
                "job_key": key, "status": "draft", "applied_at": "", "contacts": [],
                "created_at": store.now_iso(),
            }
            camp.update({"company": context["company"], "role": context["role"], "url": context["url"],
                         "context": context})
            store.save_campaign(user, out, camp)
        return _respond(camp, created=not existing)

    @bp.route("/campaigns/<job_key>", methods=["GET"])
    @_guard
    def get_campaign(job_key):
        _, _, _, camp = _load(job_key)
        return _respond(camp)

    @bp.route("/campaigns/<job_key>", methods=["PATCH"])
    @_guard
    def update_campaign(job_key):
        data = request.get_json(silent=True) or {}
        user, out, key, _ = _load(job_key)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            if "status" in data:
                if data["status"] not in CAMPAIGN_STATUSES:
                    raise ValueError("Unknown status")
                camp["status"] = data["status"]
            if "applied_at" in data:
                camp["applied_at"] = str(data["applied_at"] or "")[:10]
            if isinstance(data.get("top_requirements"), list):
                reqs = []
                for r in data["top_requirements"][:6]:
                    if isinstance(r, dict) and str(r.get("requirement") or "").strip():
                        reqs.append({"requirement": str(r["requirement"]).strip()[:200],
                                     "proof_point": str(r.get("proof_point") or "").strip()[:600],
                                     "proof_where": str(r.get("proof_where") or "").strip()[:160]})
                camp["context"]["top_requirements"] = reqs
            if "company_domain" in data:
                d = email_finder.normalize_domain(str(data["company_domain"] or ""))
                if data["company_domain"] and not d:
                    raise ValueError("That doesn't look like a domain (e.g. northwind.com).")
                camp["context"]["company_domain"] = d
            if "req_id" in data:
                camp["context"]["req_id"] = str(data["req_id"] or "").strip()[:40]
            store.save_campaign(user, out, camp)
        return _respond(camp)

    @bp.route("/campaigns/<job_key>", methods=["DELETE"])
    @_guard
    def delete_campaign(job_key):
        user, out, key, _ = _load(job_key)
        store.delete_campaign(user, out, key)
        return jsonify({"success": True})

    # ── Contacts ───────────────────────────────────────────────────────────────

    def _add_contacts(user: str, out: Path, key: str, new: list[dict]) -> tuple[dict, list[str], int]:
        blocked = store.opted_out_emails(user, out)
        skipped: list[str] = []
        added = 0
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            emails = {c["email"] for c in camp["contacts"] if c.get("email")}
            for c in new:
                if len(camp["contacts"]) >= MAX_CONTACTS_PER_CAMPAIGN:
                    skipped.append(f"{c['full_name']}: limit of {MAX_CONTACTS_PER_CAMPAIGN} people per job reached")
                    continue
                if c["email"] and c["email"] in blocked:
                    skipped.append(f"{c['full_name']}: asked not to be contacted")
                    continue
                if c["email"] and c["email"] in emails:
                    skipped.append(f"{c['full_name']}: already in this campaign")
                    continue
                if not c["company"]:
                    c["company"] = camp.get("company") or ""
                camp["contacts"].append(c)
                emails.add(c["email"])
                added += 1
            _learn_from(user, out, camp, new, "Apollo-verified address")
            store.save_campaign(user, out, camp)
        return camp, skipped, added

    def _other_campaign_warnings(user: str, out: Path, key: str, contacts: list[dict]) -> list[str]:
        emails = {c["email"] for c in contacts if c.get("email")}
        warnings = []
        for other in store.list_campaigns(user, out):
            if other.get("job_key") == key:
                continue
            for c in other.get("contacts") or []:
                if c.get("email") in emails:
                    warnings.append(f"{c['full_name']} is also in your outreach for {other.get('role')} "
                                    f"at {other.get('company')}. Avoid emailing them twice.")
        return warnings

    @bp.route("/campaigns/<job_key>/contacts", methods=["POST"])
    @_guard
    def add_contact(job_key):
        user, out, key, _ = _load(job_key)
        contact = make_contact(request.get_json(silent=True) or {}, source="manual")
        camp, skipped, added = _add_contacts(user, out, key, [contact])
        if not added:
            return _err(skipped[0] if skipped else "Contact not added")
        return _respond(camp, warnings=_other_campaign_warnings(user, out, key, [contact]))

    @bp.route("/campaigns/<job_key>/contacts/import", methods=["POST"])
    @_guard
    def import_contacts(job_key):
        user, out, key, _ = _load(job_key)
        if "file" in request.files:
            raw = request.files["file"].read(MAX_CSV_BYTES + 1)
        else:
            raw = ((request.get_json(silent=True) or {}).get("csv") or "").encode("utf-8")
        if len(raw) > MAX_CSV_BYTES:
            return _err("CSV is too large (2 MB max).")
        contacts, errors = parse_contacts_csv(raw.decode("utf-8-sig", errors="replace"))
        if not contacts:
            return _err(errors[0] if errors else "No contacts found in the CSV.")
        camp, skipped, added = _add_contacts(user, out, key, contacts)
        return _respond(camp, added=added, skipped=skipped + errors,
                        warnings=_other_campaign_warnings(user, out, key, contacts))

    @bp.route("/campaigns/<job_key>/contacts/<contact_id>", methods=["PATCH"])
    @_guard
    def update_contact(job_key, contact_id):
        data = request.get_json(silent=True) or {}
        user, out, key, _ = _load(job_key)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            c = _contact(camp, contact_id)
            base = dict(c)
            if "full_name" in data:
                base.pop("first_name", None)
            merged = make_contact({**base, **{k: v for k, v in data.items() if k in (
                "full_name", "title", "email", "email_status", "linkedin_url", "persona", "notes")}},
                source=c.get("source", "manual"))
            old_email = c.get("email")
            if merged["email"] and merged["email"] != old_email:
                others = {x["email"] for x in camp["contacts"] if x["id"] != c["id"] and x.get("email")}
                if merged["email"] in others:
                    raise ValueError("Someone in this campaign already has that email.")
                if merged["email"] in store.opted_out_emails(user, out):
                    raise ValueError("That person asked not to be contacted.")
            for k in ("full_name", "first_name", "title", "email", "email_status", "linkedin_url", "persona", "notes"):
                c[k] = merged[k]
            if merged["email"] and merged["email"] != old_email:
                c["email_suggestion"] = None
                if c.get("status") == "bounced":
                    # New address after a bounce: the emails never arrived, so the sequence starts over.
                    c["status"] = "new"
                    for st in (c.get("sequence") or {}).get("steps") or []:
                        if st["channel"] == "email":
                            st["status"], st["sent_at"], st["due_at"] = "draft", "", ""
                    if c.get("sequence"):
                        from outreach_generator import schedule
                        schedule(c["sequence"])
            if data.get("status") in ("new", "active", "replied", "stopped", "bounced", "opted_out"):
                c["status"] = data["status"]
            _learn_from(user, out, camp, [c], "Apollo-verified address")
            store.save_campaign(user, out, camp)
        return _respond(camp)

    @bp.route("/campaigns/<job_key>/contacts/<contact_id>", methods=["DELETE"])
    @_guard
    def delete_contact(job_key, contact_id):
        user, out, key, _ = _load(job_key)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            _contact(camp, contact_id)
            camp["contacts"] = [c for c in camp["contacts"] if c["id"] != contact_id]
            store.save_campaign(user, out, camp)
        return _respond(camp)

    # ── Sequences ──────────────────────────────────────────────────────────────

    @bp.route("/campaigns/<job_key>/contacts/<contact_id>/generate", methods=["POST"])
    @_guard
    def generate(job_key, contact_id):
        data = request.get_json(silent=True) or {}
        user, out, key, camp = _load(job_key)
        contact = _contact(camp, contact_id)
        if contact.get("status") in ("bounced", "opted_out"):
            raise ValueError(f"{contact['full_name']} is {contact['status'].replace('_', ' ')}.")
        master = load_master_resume() or {}
        candidate = candidate_profile(master)
        with _llm_scope():
            sequence = generate_sequence(camp, contact, master, candidate, _allowed(user, out, camp, master),
                                         instruction=str(data.get("instruction") or ""), use_llm=use_llm)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            c = _contact(camp, contact_id)
            c["sequence"] = sequence
            store.save_campaign(user, out, camp)
        return _respond(camp)

    @bp.route("/campaigns/<job_key>/contacts/<contact_id>/steps/<step_id>", methods=["PATCH"])
    @_guard
    def update_step(job_key, contact_id, step_id):
        data = request.get_json(silent=True) or {}
        user, out, key, camp = _load(job_key)
        allowed = _allowed(user, out, camp, load_master_resume() or {})
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            c = _contact(camp, contact_id)
            action = data.get("action")
            if action in ("sent", "skip", "undo"):
                if action == "sent" and c.get("email_status") == "bounced":
                    raise ValueError("This email address bounced. Find a working address first.")
                mark_step(c, step_id, action)
                if action == "sent" and camp.get("status") == "draft":
                    camp["status"] = "active"
            else:
                try:
                    edit_step(c, step_id, data.get("subject"), data.get("body"), camp, allowed)
                except KeyError:
                    raise LookupError("Step not found")
            store.save_campaign(user, out, camp)
        return _respond(camp)

    # ── Replies ────────────────────────────────────────────────────────────────

    @bp.route("/campaigns/<job_key>/contacts/<contact_id>/replies", methods=["POST"])
    @_guard
    def log_reply(job_key, contact_id):
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError("Paste the reply text first.")
        user, out, key, camp = _load(job_key)
        contact = _contact(camp, contact_id)
        with _llm_scope():
            analysis = classify_reply(text, camp, contact, candidate_profile(load_master_resume() or {}),
                                      use_llm=use_llm)
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            c = _contact(camp, contact_id)
            entry = apply_reply(camp, c, text, analysis)
            cls = analysis.get("classification")
            if c.get("email") and cls == "bounce":
                # That address format failed for this company: suggest the next one.
                with store.email_patterns(user, out) as patterns:
                    email_finder.mark_failed(patterns, c["email"], c["full_name"])
                    domain = c["email"].split("@", 1)[1]
                    nxt = [x for x in email_finder.candidates(c["full_name"], domain, patterns.get(domain), limit=6)
                           if x["email"] != c["email"] and x["email"] not in (c.get("tried_emails") or [])]
                c.setdefault("tried_emails", []).append(c["email"])
                c["email_suggestion"] = nxt[0] if nxt else None
            elif c.get("email") and cls not in ("auto_reply", "opt_out"):
                with store.email_patterns(user, out) as patterns:
                    email_finder.learn(patterns, c["email"], c["full_name"], "got a reply")
            store.save_campaign(user, out, camp)
        return _respond(camp, reply=entry)

    @bp.route("/campaigns/<job_key>/generate-all", methods=["POST"])
    @_guard
    def generate_all(job_key):
        """Write messages for everyone who has none yet, in parallel on separate free keys."""
        data = request.get_json(silent=True) or {}
        user, out, key, camp = _load(job_key)
        todo = [c for c in camp.get("contacts") or []
                if not c.get("sequence") and c.get("status") in ("new", "active")]
        if not todo:
            raise ValueError("Everyone already has messages. Use Rewrite on a person to change theirs.")
        master = load_master_resume() or {}
        candidate = candidate_profile(master)
        allowed = _allowed(user, out, camp, master)
        settings = get_settings() or {}
        instruction = str(data.get("instruction") or "")
        with _llm_scope(settings) as info:
            free = int(info.get("free") or 0)
        # Two requests per free key stays well inside free-tier rate limits; if every key is
        # busy with another feature, go one at a time so we don't slow that feature down.
        workers = max(1, min(len(todo), 4, free * 2)) if free else 1

        def work(i_contact):
            i, contact = i_contact
            with _llm_scope(settings, offset=i):
                return contact["id"], generate_sequence(camp, contact, master, candidate, allowed,
                                                        instruction=instruction, use_llm=use_llm)

        results: dict[str, dict] = {}
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="outreach_gen") as pool:
            for c, fut in [(c, pool.submit(work, (i, c))) for i, c in enumerate(todo)]:
                try:
                    cid, seq = fut.result()
                    results[cid] = seq
                except Exception as e:  # one failure shouldn't lose the others
                    errors.append(f"{c['full_name']}: {str(e)[:160]}")
        with store.campaign_lock(user, key):
            camp = store.get_campaign(user, out, key)
            for c in camp["contacts"]:
                if c["id"] in results and not c.get("sequence"):
                    c["sequence"] = results[c["id"]]
            store.save_campaign(user, out, camp)
        return _respond(camp, written=len(results), skipped=errors, parallel=workers)

    @bp.route("/campaigns/<job_key>/email-guess", methods=["POST"])
    @_guard
    def email_guess(job_key):
        """Likely work emails for a name at the company: free, no API."""
        data = request.get_json(silent=True) or {}
        user, out, key, camp = _load(job_key)
        full_name = str(data.get("full_name") or "").strip()
        if data.get("contact_id"):
            full_name = _contact(camp, data["contact_id"])["full_name"]
        if not full_name:
            raise ValueError("Enter the person's name first.")
        ctx = camp.get("context") or {}
        domain = email_finder.normalize_domain(str(data.get("domain") or "")) or ctx.get("company_domain") or ""
        if not domain:
            return jsonify({"success": True, "domain": "", "candidates": [], "needs_domain": True})
        if domain != ctx.get("company_domain"):
            with store.campaign_lock(user, key):
                fresh = store.get_campaign(user, out, key)
                fresh.setdefault("context", {})["company_domain"] = domain
                store.save_campaign(user, out, fresh)
        known = store.get_email_patterns(user, out).get(domain)
        tried = set()
        if data.get("contact_id"):
            tried = set(_contact(camp, data["contact_id"]).get("tried_emails") or [])
        cands = [c for c in email_finder.candidates(full_name, domain, known, limit=6) if c["email"] not in tried][:4]
        return jsonify({"success": True, "domain": domain, "candidates": cands,
                        "mx": email_finder.domain_accepts_mail(domain),
                        "known_pattern": (known or {}).get("pattern")})

    # ── Due queue ──────────────────────────────────────────────────────────────

    @bp.route("/due", methods=["GET"])
    @_guard
    def due():
        items = []
        for c in store.list_campaigns(get_username(), get_output_dir()):
            if c.get("status") in ("closed",):
                continue
            items.extend(due_items(c))
        items.sort(key=lambda i: (-i["overdue_days"], i["due_at"]))
        return jsonify({"success": True, "items": items, "count": len(items)})

    return bp
