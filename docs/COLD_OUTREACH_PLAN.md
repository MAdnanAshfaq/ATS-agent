# Cold Outreach — Implementation Plan

> Status: **Phase 1 implemented** (see §12) · Owner: core · Builds on: `job_history` runs, HollaBuddy, multi-provider LLM layer

## 1. Goal

The system already produces a tailored resume and cover letter per job. Those get an
application *in*; they do not get a human to *read* it. This feature adds an **Outreach**
tab that turns a processed job into a short, targeted, human-approved outreach campaign
to the people who decide on that role, with the explicit goal of **interviews**.

### Principles (non-negotiable)

1. **Job-anchored.** Every outreach campaign belongs to one `run_id`. No context-free mailing.
2. **Rule 0 applies.** Every claim in a message must trace to the master resume or to a
   sourced company fact. No invented metrics, no fake familiarity ("loved your talk…").
3. **Human in the loop.** The system drafts, HollaBuddy reviews and fixes, the user approves.
   Nothing is ever sent without an explicit user action.
4. **Few, precise contacts.** 3–5 people per job, not lists of 50. This is not a bulk mailer.
5. **Compliant by default.** Real identity, easy opt-out, verified emails only, low volume,
   no LinkedIn automation.

### Non-goals

- Mass email campaigns, tracking pixels, open/click tracking, inbox warm-up.
- Automating LinkedIn (connection requests, DMs). LinkedIn content is copy-paste only.
- Scraping personal emails from the web. Contact data comes from Apollo, CSV, or manual entry.

---

## 2. User flow

```
History / current run ──► Outreach tab (run_id selected)
        │
        ├─ 1. Job Context Pack      (auto, from job_history.run_data)
        ├─ 2. Company Brief          (auto, sourced hooks from company site/news)
        ├─ 3. Target Personas        (auto from JD: HM / recruiter / peer / skip-level)
        ├─ 4. Find Contacts          (Apollo search → user picks → reveal email | CSV | manual)
        ├─ 5. Generate Sequences     (per contact: email D0, follow-up D3-4, final D8-10, LinkedIn note)
        ├─ 6. HollaBuddy Review      (grounding, human voice, specificity — fixes, not just flags)
        ├─ 7. Approve & Send         (Gmail draft | SMTP send | copy / mailto)
        ├─ 8. Due-Today Queue        (follow-ups surface when due; one-click send)
        └─ 9. Replies                (detect → classify → stop sequence → HollaBuddy drafts reply
                                      → job status moves to "Interviewing")
```

Entry points:
- **Pipeline result card** (after `/api/run` completes): "Start outreach for this job" button.
- **History tab** row action: "Outreach" — opens the tab pre-selected on that `run_id`.
- **Outreach tab** itself: job picker (searchable list from `/api/history`).

---

## 3. Step-by-step design

### 3.1 Job Context Pack

Built server-side from the existing run log (`job_history.run_data`, or `logs/run_*.json` in
file mode). Already available fields: `company`, `role`, `url`, `jd_text`, `tailored_resume`,
`cover_letter_text`, `target_keywords`, `embedded_keywords`, `ats_platform`, `recruiter_review`.

Derived once per run and cached on the campaign:

| Field | How |
|---|---|
| `company_domain` | From job URL / careers host; fallback LLM guess + user confirm |
| `top_requirements` (3–5) | LLM over `jd_text`, ranked by emphasis (title, repetition, "must") |
| `proof_points` | For each requirement, the single tailored bullet that best evidences it (reuse keyword matcher + LLM pick; must exist verbatim in `tailored_resume`) |
| `req_id` | Regex over JD / URL (Greenhouse, Lever, Workday patterns) |
| `team_hint` | Team / department / reporting line mentioned in the JD |
| `applied_at` | New field; user sets it ("I applied on…"), default = run date |

`proof_points` is the core advantage over generic outreach tools: the message to a hiring
manager references *their* #1 requirement with *your* real evidence for it.

### 3.2 Company Brief

- Reuse `scraper.py` HTTP fetch for: company homepage, `/about`, `/blog` or engineering blog,
  and the careers page. Optional news search (provider-pluggable; off by default).
- LLM extracts up to 3 **hooks**: `{text, source_url, date}`. Hooks without a `source_url` are
  discarded. Hooks older than ~12 months are de-prioritised.
- Also extracts: company size band, HQ timezone (used for send-time suggestions).

### 3.3 Target Personas

The LLM maps JD + company size to concrete Apollo title queries:

| Persona | Why | Example titles | Default ask |
|---|---|---|---|
| `hiring_manager` | Decides; highest value | "Engineering Manager, Platform", "Head of Data" | 15-min chat / "who's the right person" |
| `recruiter` | Owns the req pipeline | "Technical Recruiter", "Talent Partner – Engineering" | Flag application (req ID) |
| `peer` | Team insight, referral | Same title as role, same team | Team question → soft referral |
| `skip_level` | Only if company < ~50 ppl | Founder, CTO, VP Eng | Same as HM |

Output: `personas[] = {persona, title_queries[], seniorities[], priority}`. User can edit before search.

### 3.4 Find Contacts

Three sources share one data model (`outreach_contacts`):

1. **Manual** — name, title, email, LinkedIn URL.
2. **CSV import** — Apollo export (and generic CSV with column mapping).
3. **Apollo API** (user's own key, stored in settings):
   - **Search** people by `organization domain + person_titles + person_seniorities`.
     Search results are cheap/free and usually do *not* include emails.
   - Show ranked candidates (title match to persona, seniority, team keywords, recency).
   - **Reveal** (enrichment / people match) is a separate, credit-consuming call — triggered
     only for contacts the user ticks. Show remaining credits / a confirmation.
   - Persist `email_status` (`verified`, `guessed`, `unavailable`, …).

Rules:
- Default: only `verified` emails can enter a send step. `guessed` require explicit override.
- De-duplicate by email and by `apollo_id` across all of a user's campaigns; warn if a
  contact was already emailed for another job at the same company (avoid spamming one person).
- Hard cap: 5 active contacts per campaign (configurable, max 8).

### 3.5 Generate Sequences

New module `outreach_generator.py`. One LLM call per contact produces a structured sequence:

```json
{
  "steps": [
    {"step": 0, "channel": "email",    "day": 0,  "subject": "...", "body": "..."},
    {"step": 1, "channel": "email",    "day": 3,  "subject": "Re: ...", "body": "..."},
    {"step": 2, "channel": "email",    "day": 9,  "subject": "Re: ...", "body": "..."},
    {"step": 0, "channel": "linkedin", "day": 0,  "body": "<=300 chars connection note"}
  ],
  "grounding": [{"claim": "...", "source": "proof_point|hook|master_resume", "ref": "..."}]
}
```

Persona playbooks (prompt-level constraints):

- **Recruiter**: "Applied for {role} ({req_id}) on {applied_at}" → 3-line fit mapped to top
  requirements → resume attached or linked. ≤ 110 words.
- **Hiring manager**: one sourced hook *or* none → one proof point for their #1 requirement →
  low-friction ask. No attachment in step 0. ≤ 120 words.
- **Peer**: genuine question about the team/stack → mention application → no referral ask in
  step 0; soft ask in step 1.
- **Follow-up 1**: adds *new* value (second proof point or a hook), never "just bumping".
- **Follow-up 2**: 2–3 lines, polite close, explicit opt-out.

Global constraints: plain text, no emojis, no buzzwords from `ai_signs.json`, real signature
(name, LinkedIn, portfolio, phone optional), one opt-out line in follow-ups
("If this isn't relevant, no worries — I won't follow up again.").

The `grounding` array is mandatory: every factual claim must point at a proof point, hook,
or master-resume field. It powers the review step.

### 3.6 HollaBuddy Review (review **and fix**)

Consistent with HollaBuddy's role elsewhere: it does not just report, it repairs.

Checks, in order:
1. **Grounding** — each `grounding.claim` verified against master resume / hooks. Unverifiable
   claims are rewritten or removed.
2. **Specificity** — "could this exact email be sent to another company?" If yes, rewrite with
   the job's requirement/proof point.
3. **Human voice** — reuse `human_voice_audit` tells + `ai_detector` score; rewrite flagged lines.
4. **Length & ask** — word limits per persona, exactly one clear ask.
5. **Compliance** — identity + opt-out present in follow-ups; no misleading subject lines
   ("Re:" only on actual follow-ups in the same thread).

Output: fixed sequence + a short change list shown in the UI (same pattern as resume report).

### 3.7 Approve & Send

Per step, the user can **Edit → Approve**. Approved steps then go out through one of three
delivery modes (user setting):

| Mode | How | Pros | Cons |
|---|---|---|---|
| `manual` (default, Phase 1) | Copy buttons + `mailto:` link | Zero setup | No thread tracking |
| `smtp` (Phase 2) | User's Gmail/Outlook SMTP with app password; IMAP for replies | Simple, works self-hosted, reply detection | App password storage; not for public multi-tenant |
| `gmail_api` (Phase 2b) | OAuth; create **draft** (user hits send) or send | Best UX, threads native | `gmail.compose/send` = sensitive scope, reading replies = restricted scope → Google verification needed for public use; fine in testing mode (≤100 test users) |

Send guardrails:
- Max new first-touch emails/day per user: 25 (setting, hard ceiling 40).
- Randomised spacing between sends (≥ 90 s) when sending a batch.
- Suggested send window: Tue–Thu, 08:00–10:30 in the **recipient's** timezone (from company brief).
- Nudge: if `applied_at` is empty, prompt "Apply first, then reach out" (outreach 24–72 h after
  applying performs better and gives the recruiter something to find).
- Follow-ups are sent in the **same thread** (store `message_id` / `thread_id`, set
  `In-Reply-To` / `References` for SMTP).

### 3.8 Due-Today Queue

The app runs on Render, where free instances sleep — background schedulers are unreliable.
So follow-ups are **not** auto-sent. Instead:

- Each step has `due_at`. The Outreach tab (and a badge on the nav tab) shows **Due today**.
- One click per item: review → send. Overdue items stay at the top.
- Optional later: APScheduler for always-on deployments, behind a setting, still respecting
  the guardrails above.

### 3.9 Replies

- `smtp` mode: IMAP poll on tab open (+ manual "Check replies"), match by `In-Reply-To` /
  `References` / thread subject + sender.
- `gmail_api` mode: `threads.get` for each active thread.
- `manual` mode: user clicks "Got a reply" and pastes it.

On a reply:
1. **Stop** remaining steps for that contact (status `stopped_reply`).
2. **Classify** (LLM): `interested`, `referral`, `redirect` (names another person → offer to
   add them as a contact), `not_now`, `not_interested`, `auto_reply` (OOO → reschedule, do not
   stop), `bounce`.
3. HollaBuddy drafts a response grounded in the job context (e.g. availability slots for
   `interested`).
4. Job status update: `interested`/`referral` → campaign + job marked **Interviewing pipeline**.

Bounces mark the contact `bounced`, stop its sequence, and count against the source's quality.

---

## 4. Data model

> **As built (Phase 1):** one table, `outreach_campaigns (username, job_key, data, updated_at)`, holding each
> campaign (context, contacts, sequences, replies) as one JSON document; file mode uses
> `<user_output_dir>/outreach/<job_key>.json`. Per-campaign data is small and always read whole, so this keeps
> DB and file mode on one code path. The normalised schema below is the target if Phase 3 analytics need SQL
> queries across campaigns.

Postgres (added to `SCHEMA_SQL` in `db.py`, idempotent `CREATE TABLE IF NOT EXISTS`), with
JSON-file fallback under `<user_output_dir>/outreach/` to keep file mode working.

```sql
CREATE TABLE IF NOT EXISTS outreach_campaigns (
    id              SERIAL PRIMARY KEY,
    username        VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
    run_id          VARCHAR(120) REFERENCES job_history(run_id) ON DELETE CASCADE,
    status          VARCHAR(30) DEFAULT 'draft',   -- draft|active|paused|interviewing|closed
    applied_at      TIMESTAMP,
    context_pack    TEXT DEFAULT '{}',             -- 3.1 derived fields (JSON)
    company_brief   TEXT DEFAULT '{}',             -- 3.2 hooks (JSON)
    personas        TEXT DEFAULT '[]',             -- 3.3 (JSON)
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW(),
    UNIQUE (username, run_id)
);

CREATE TABLE IF NOT EXISTS outreach_contacts (
    id              SERIAL PRIMARY KEY,
    campaign_id     INT REFERENCES outreach_campaigns(id) ON DELETE CASCADE,
    username        VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
    full_name       TEXT,
    title           TEXT,
    persona         VARCHAR(30),                   -- hiring_manager|recruiter|peer|skip_level
    email           TEXT,
    email_status    VARCHAR(30),                   -- verified|guessed|unavailable|bounced
    linkedin_url    TEXT,
    source          VARCHAR(20),                   -- apollo|csv|manual|redirect
    apollo_id       TEXT,
    rank            INT,
    status          VARCHAR(30) DEFAULT 'new',     -- new|active|replied|stopped|bounced|opted_out
    created_at      TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS outreach_messages (
    id              SERIAL PRIMARY KEY,
    contact_id      INT REFERENCES outreach_contacts(id) ON DELETE CASCADE,
    step            INT,
    channel         VARCHAR(20),                   -- email|linkedin
    subject         TEXT,
    body            TEXT,
    grounding       TEXT DEFAULT '[]',
    review          TEXT DEFAULT '{}',             -- HollaBuddy change list
    status          VARCHAR(20) DEFAULT 'draft',   -- draft|approved|sent|skipped|stopped
    due_at          TIMESTAMP,
    sent_at         TIMESTAMP,
    message_id      TEXT,                          -- RFC 5322 Message-ID / Gmail id
    thread_id       TEXT
);

CREATE TABLE IF NOT EXISTS outreach_events (
    id              SERIAL PRIMARY KEY,
    message_id      INT REFERENCES outreach_messages(id) ON DELETE CASCADE,
    type            VARCHAR(30),                   -- reply|bounce|auto_reply|opt_out|note
    classification  VARCHAR(30),
    payload         TEXT DEFAULT '{}',
    created_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_outreach_msg_due ON outreach_messages(status, due_at);
CREATE INDEX IF NOT EXISTS idx_outreach_contact_email ON outreach_contacts(username, email);
```

`user_settings` additions (via `ALTER TABLE … ADD COLUMN IF NOT EXISTS`, like existing columns):
`apollo_api_key`, `outreach_delivery` (`manual|smtp|gmail_api`), `smtp_config` (JSON: host,
port, user, app password), `imap_config`, `gmail_oauth` (JSON tokens), `outreach_signature`,
`outreach_daily_cap`.

**Secrets:** the new credentials (Apollo key, SMTP app password, OAuth refresh token) are
encrypted at rest with Fernet using an `OUTREACH_SECRET_KEY` env var. (Worth migrating the
existing LLM keys to the same helper afterwards.)

Note on `run_id` FK: `job_history` rows can be deleted from the History tab. `ON DELETE
CASCADE` deletes the campaign with them; the History delete confirmation should warn when an
active campaign exists.

---

## 5. Backend modules & API

### New modules

| File | Responsibility |
|---|---|
| `outreach_context.py` | Build Job Context Pack from run log; proof-point selection; req-id extraction |
| `company_research.py` | Fetch + extract sourced hooks, size band, timezone (reuses `scraper.py` fetch) |
| `apollo_client.py` | Search, reveal, credit check; rate-limit + retry; response normalisation |
| `outreach_generator.py` | Persona playbooks → structured sequences with grounding |
| `outreach_review.py` | HollaBuddy review-and-fix pass (grounding, specificity, voice, compliance) |
| `outreach_delivery.py` | `manual` / `smtp` / `gmail_api` adapters behind one interface: `send(msg) -> ids`, `create_draft(msg)`, `fetch_replies(threads)` |
| `outreach_store.py` | DB + file-mode persistence (mirrors `db.py` patterns) |

All LLM calls go through the existing provider layer (`set_thread_llm_from_settings` /
`llm_providers`), so outreach works with whatever provider the user has active.

### Routes (all `@login_required`, scoped to `current_user`)

```
GET    /api/outreach/campaigns                      list (with due counts)
POST   /api/outreach/campaigns                      {run_id} → create + build context pack
GET    /api/outreach/campaigns/<id>                 full campaign (contacts, messages, events)
PATCH  /api/outreach/campaigns/<id>                 applied_at, status, personas
POST   /api/outreach/campaigns/<id>/research        (re)build company brief
POST   /api/outreach/campaigns/<id>/apollo/search   persona → candidates (not persisted)
POST   /api/outreach/campaigns/<id>/contacts        add (manual | from candidates | redirect)
POST   /api/outreach/campaigns/<id>/contacts/import CSV upload
POST   /api/outreach/contacts/<id>/reveal           Apollo reveal (credit-consuming, confirm)
POST   /api/outreach/contacts/<id>/generate         sequence + HollaBuddy review
PATCH  /api/outreach/messages/<id>                  edit / approve / skip
POST   /api/outreach/messages/<id>/send             deliver via configured mode (guardrails)
POST   /api/outreach/messages/<id>/draft            Gmail draft (gmail_api mode)
GET    /api/outreach/due                            due-today queue across campaigns
POST   /api/outreach/replies/check                  poll IMAP / Gmail for active threads
POST   /api/outreach/messages/<id>/reply            manual reply paste → classify
GET    /api/outreach/oauth/google/start|callback    gmail_api mode
```

Long steps (research + generation for several contacts) stream progress over the existing
SSE pattern (`/api/stream/<run_id>`-style), so the UI shows "Researching…", "Drafting for
Jane (Hiring Manager)…", "HollaBuddy reviewing…".

---

## 6. Frontend

- New nav tab in `templates/index.html`: `data-tab="outreach"` → `<section id="tab-outreach">`.
- Logic in `static/app.js` (new `Outreach` section; follow existing tab patterns and
  `style.css` tokens — light/dark already handled by `theme.js`).
- Layout:
  - **Left:** campaign list (company · role · status · due badge) + "New from history".
  - **Main, top:** Job Context Pack card (top requirements ↔ proof points, applied date,
    req ID), Company Brief hooks with source links.
  - **Main, middle:** Contacts table (persona chip, email status, sequence progress dots).
  - **Drawer:** per-contact sequence editor — each step editable, HollaBuddy change list,
    Approve / Send / Copy / Open in mail client; LinkedIn note with character counter + copy.
  - **Due today** strip at top of the tab; nav-tab badge with count.
- Settings tab (`tab-setup`): Outreach section — Apollo key (with "Test" button like LLM
  keys), delivery mode, SMTP/IMAP fields or "Connect Gmail", signature, daily cap.
- History tab: "Outreach" row action + campaign status chip.
- HollaBuddy chat: pass active campaign into `pipeline_state` so the user can ask
  "rewrite the HM email shorter" or "who else should I contact?".

---

## 7. Compliance, privacy & safety

- **CAN-SPAM / general:** real sender identity, honest subject lines, opt-out honoured
  immediately (`opted_out` contact status blocks all further sends to that email, globally
  for the user).
- **GDPR (EU/UK contacts):** legitimate-interest basis only for low-volume, role-relevant
  contact; store minimal fields; "Delete contact" hard-deletes; opt-out line in every
  follow-up.
- **Data isolation:** all queries filter by `username`, as in existing tables. Contacts are
  never shared across users. Nothing is sent to third parties beyond Apollo (user's key) and
  the user's own mail provider.
- **Apollo ToS:** use the user's own key and credits; no bulk export beyond the campaign.
- **LinkedIn:** generate text only; never automate actions.
- **Abuse limits:** daily caps, per-campaign contact cap, no sending to `guessed`/`bounced`
  emails without override, no sends without an approved step.

---

## 8. Phases & milestones

### Phase 1 — MVP (manual delivery)
Value with zero external integrations.
- [x] Schema + file-mode store (`outreach_store.py`)
- [x] Job Context Pack incl. proof points + req ID (`outreach_context.py`)
- [x] Persona derivation
- [x] Contacts: manual + CSV (Apollo export) import
- [x] Sequence generation + HollaBuddy review-and-fix
- [x] Outreach tab UI, history entry point, copy / `mailto:` / LinkedIn note
- [x] Manual status tracking ("Sent", "Got a reply" + paste → classify)
- [x] Due-today queue (computed from `due_at`)

**Exit criteria:** from a history run, a user can produce reviewed, grounded, persona-specific
sequences for 3 contacts in under 5 minutes and track them to a reply.

### Phase 2 — Integrations
- [ ] Apollo client: search → pick → reveal, credit visibility
- [ ] Company research hooks with sources
- [ ] SMTP send + IMAP reply detection, threading headers
- [ ] Encrypted secret storage helper
- [ ] Send guardrails (caps, spacing, recipient-timezone window)

### Phase 2b — Gmail API (optional)
- [ ] OAuth flow, draft creation, send, thread polling
- [ ] Runs in Google "testing" mode; document verification path before any public launch

### Phase 3 — Closed loop & learning
- [ ] Reply classification → automatic stop / reschedule / redirect-to-new-contact
- [ ] Job status pipeline (`applied → outreach → replied → interviewing → offer/closed`)
- [ ] Analytics: reply rate by persona, step, template variant, company size
- [ ] Learning loop (like `ats_learning.py`): promote phrasing/structure patterns that earn
      replies, per persona; never at the expense of grounding rules
- [ ] Optional APScheduler auto-send for always-on deployments (off by default)

---

## 9. Testing

- **Unit:** context-pack derivation (proof points must exist verbatim in `tailored_resume`),
  req-id regexes per ATS, CSV column mapping, Apollo response normalisation (fixtures),
  guardrail logic (caps, opted-out block, verified-only).
- **LLM contract tests:** generator output validates against the sequence JSON schema; every
  claim has a grounding entry; word limits per persona; banned-phrase list from `ai_signs.json`.
- **Review tests:** seeded ungrounded claim / generic line / AI tell → HollaBuddy fixes it.
- **Delivery:** SMTP against a local debug server (`aiosmtpd`); threading headers on follow-ups;
  IMAP reply matching with fixture mailboxes.
- **E2E (Playwright, already a dependency):** history → outreach → add contact → generate →
  approve → copy; due-today badge updates.

---

## 10. Success metrics

- Time from completed run → approved first-touch emails (target < 5 min for 3 contacts).
- % of generated claims that pass grounding without edits.
- Reply rate per persona and per step (tracked per user; used by the Phase 3 learning loop).
- Interviews attributed to outreach (reply classified `interested`/`referral` → interview).
- Bounce rate (< 3%; higher means the email-verification rule is being bypassed too often).

---

## 11. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Apollo free tier / API limits, credit burn | CSV path in Phase 1; reveal only on explicit pick; show credits |
| Gmail OAuth verification for public use | SMTP/IMAP default for self-hosting; Gmail API in testing mode only until verified |
| Render sleep breaks scheduled sends | Due-today queue instead of background sends |
| Deliverability / spam flags | Plain text, no tracking, daily caps, spacing, verified emails only |
| Messages sound AI-written | HollaBuddy voice pass + `ai_detector` gate before approve |
| Fabricated familiarity or metrics | Mandatory grounding array, review rejects unsourced claims |
| Contacting the same person repeatedly | Cross-campaign dedupe + warnings, global opt-out list |
| Secrets leakage | Fernet-encrypted settings, never logged, masked in UI |

---

## 12. Implementation status

Phase 1 is in the codebase:

| Piece | Where |
|---|---|
| Storage (DB + file mode, per-campaign lock) | `outreach_store.py`, table in `db.py` |
| Context pack, personas, Apollo/CSV import | `outreach_context.py` |
| Sequences, HollaBuddy review-and-fix, scheduling, replies | `outreach_generator.py` |
| API (`/api/outreach/...`) | `outreach_routes.py`, registered in `app.py` |
| Outreach tab | `templates/index.html`, `static/outreach.js`, `static/outreach.css` |
| Entry from History cards | `static/app.js` ("Outreach" button) |
| Tests | `tests/test_outreach.py` |

Next: Phase 2 (Apollo API search/reveal, SMTP/IMAP delivery, company research hooks).

### Cost-free finding & key isolation (added)

No paid API is required:

- **People:** per-persona one-click Google (`site:linkedin.com/in`) and LinkedIn searches, plus a link to the
  Apollo web app (free account). Nothing is scraped; the user opens the results.
- **Emails:** paste from Apollo (single, list paste, or CSV export), or **Guess**: `email_finder.py` builds likely
  addresses from the company's format. Formats are learned per domain from Apollo-verified addresses and from
  addresses that got a reply; a bounce marks a guessed format as failed and suggests the next one. The domain's
  MX record is checked over DNS-over-HTTPS. No SMTP probing (blocked on most hosts, unreliable, risks blacklisting).
- **LLM keys:** outreach pins the user's keys that no other feature used in the last 2 minutes
  (`gemini_client.pin_thread_for_feature`), so it never competes with a running resume pipeline; "Write for all"
  runs up to 2 people per free key in parallel and goes one at a time when every key is busy.
- **Call budget:** 1 call per job (context), 1 per person (writing) plus 1 only when the draft has a hard
  problem (unsourced number, placeholder, cliché), 0–1 per reply (bounces, out-of-office and unsubscribes are
  handled by rules).

### Sending, replies, research and results (added)

- **Email account** (Outreach tab, left): your own address + an app password, stored encrypted (Fernet, key
  derived from `AUTH_SECRET_KEY`). Saving tests both directions.
- **Sending:** "Send now" over SMTP where the server allows it: plain text, follow-ups threaded with
  `In-Reply-To`/`References`, daily cap on new emails (default 25, max 40), 20 s minimum between sends,
  confirmation for unverified addresses. **Render's free tier blocks outbound SMTP (25/465/587)**; the app
  detects this and the UI offers "Open in Gmail" (prefilled draft) and "Reply in Gmail thread" for follow-ups.
  Running locally (Start_Agent.bat) or on a paid Render instance enables "Send now".
- **Replies & bounces:** IMAP (993, not blocked) is checked when the tab opens (at most every 5 min) or on demand.
  Replies are classified, sequences stop, bounces trigger the next email guess, and each message is recorded once.
- **Company facts:** homepage/about page read over HTTP; up to 3 facts, each kept only if its quote is on the page.
- **Results:** reply rate overall and per persona (bounces excluded), positives, interviewing count.
- Not built, by choice: Apollo API (paid), Gmail API (OAuth verification; testing-mode tokens expire weekly),
  background auto-send (Render free instances sleep).
