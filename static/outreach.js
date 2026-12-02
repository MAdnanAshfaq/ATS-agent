/* Outreach tab: job-anchored cold outreach (contacts, sequences, review, replies).
 * Talks to /api/outreach/*. Uses escapeHtml() and showToast() from app.js. */
(function () {
  "use strict";

  const API = "/api/outreach";
  const PERSONA_LABELS = {
    hiring_manager: "Hiring manager",
    recruiter: "Recruiter",
    peer: "Peer on the team",
    skip_level: "Founder / exec",
  };
  const EMAIL_STATUS = {
    verified: "Verified email",
    guessed: "Guessed email",
    unverified: "Unverified email",
    unknown: "Email not checked",
    bounced: "Bounced",
  };
  const CONTACT_STATUS = {
    new: "Not contacted",
    active: "In sequence",
    replied: "Replied",
    stopped: "Stopped",
    bounced: "Bounced",
    opted_out: "Opted out",
  };
  const REPLY_LABELS = {
    interested: "Interested",
    referral: "Referral",
    redirect: "Pointed to someone else",
    not_now: "Not right now",
    not_interested: "Not interested",
    opt_out: "Asked not to be contacted",
    auto_reply: "Auto-reply",
    bounce: "Bounced",
    other: "Other",
  };
  const CAMPAIGN_STATUS = {
    draft: "Draft",
    active: "Active",
    replied: "Got a reply",
    interviewing: "Interviewing",
    closed: "Closed",
  };

  const state = { campaigns: [], current: null, busy: new Set(), openContacts: new Set() };

  const esc = (v) => (typeof escapeHtml === "function" ? escapeHtml(v == null ? "" : String(v)) : String(v == null ? "" : v));
  const toast = (msg, type) => (typeof showToast === "function" ? showToast(msg, type) : console.log(msg));
  const $ = (id) => document.getElementById(id);

  async function api(path, opts = {}) {
    const init = { method: opts.method || "GET", headers: {} };
    if (opts.body instanceof FormData) {
      init.body = opts.body;
    } else if (opts.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    const res = await fetch(API + path, init);
    let data = {};
    try { data = await res.json(); } catch (_) { /* non-JSON */ }
    if (!res.ok || data.success === false) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function fmtDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }

  function dueLabel(step) {
    if (step.status === "sent") return `Sent ${fmtDate(step.sent_at)}`;
    if (step.status === "skipped") return "Skipped";
    if (step.status === "stopped") return "Stopped (they replied)";
    if (!step.due_at) return step.channel === "email" ? `Day ${step.day}, after email 1 is sent` : "";
    const due = new Date(step.due_at);
    const now = new Date();
    if (due <= now) {
      const days = Math.floor((now - due) / 86400000);
      return days > 0 ? `Due, ${days}d overdue` : "Due today";
    }
    return `Due ${fmtDate(step.due_at)}`;
  }

  function stepLabel(step) {
    if (step.channel === "linkedin") return "LinkedIn note";
    return step.step === 0 ? "Email 1" : `Follow-up ${step.step}`;
  }

  function fullBody(step) {
    return step.signature ? `${step.body}\n\n${step.signature}` : step.body;
  }

  async function copy(text, what) {
    try {
      await navigator.clipboard.writeText(text);
      toast(`${what} copied`, "success");
    } catch (_) {
      toast("Couldn't copy. Select the text and copy it manually.", "error");
    }
  }

  function setBusy(key, on) {
    if (on) state.busy.add(key); else state.busy.delete(key);
    document.querySelectorAll(`[data-busy-key="${CSS.escape(key)}"]`).forEach((el) => {
      el.disabled = on;
      el.classList.toggle("is-loading", on);
    });
  }

  /* ── Data loading ─────────────────────────────────────────────────────── */

  async function refresh() {
    populateJobSelect();
    try {
      const data = await api("/campaigns");
      state.campaigns = data.campaigns || [];
      renderCampaignList();
    } catch (e) {
      $("or-campaign-list").innerHTML = `<p class="or-muted">${esc(e.message)}</p>`;
    }
    loadDue();
  }

  async function loadDue() {
    try {
      const data = await api("/due");
      renderDue(data.items || []);
    } catch (_) { /* badge stays as is */ }
  }

  function historyJobs() {
    try {
      // `allHistoryApplications` is a top-level `let` in app.js (shared global scope).
      // eslint-disable-next-line no-undef
      return typeof allHistoryApplications !== "undefined" ? allHistoryApplications : [];
    } catch (_) {
      return [];
    }
  }

  function populateJobSelect() {
    const sel = $("or-job-select");
    if (!sel) return;
    const jobs = historyJobs();
    const keep = sel.value;
    if (!jobs.length) {
      sel.innerHTML = `<option value="">No processed jobs yet</option>`;
      return;
    }
    sel.innerHTML = `<option value="">Choose a job from history…</option>` + jobs.map((j) => {
      const key = (j.log_file_name || "").replace(/\.json$/i, "");
      return `<option value="${esc(key)}">${esc(j.company || "Unknown")} · ${esc(j.role || "Role")}</option>`;
    }).join("");
    if (keep) sel.value = keep;
  }

  async function openCampaign(jobKey, { create = false } = {}) {
    if (!jobKey) return;
    const main = $("or-main");
    main.innerHTML = `<div class="or-card or-empty"><i class="fa-solid fa-spinner fa-spin"></i>
      <h3>${create ? "Reading the job…" : "Loading…"}</h3>
      <p>${create ? "Finding what the posting stresses and which of your bullets prove it." : ""}</p></div>`;
    try {
      const data = create
        ? await api("/campaigns", { method: "POST", body: { job_key: jobKey } })
        : await api(`/campaigns/${encodeURIComponent(jobKey)}`);
      state.current = data.campaign;
      state.openContacts = new Set();
      upsertSummary(data.summary);
      render();
    } catch (e) {
      if (!create && /not found/i.test(e.message)) return openCampaign(jobKey, { create: true });
      main.innerHTML = `<div class="or-card or-empty"><i class="fa-solid fa-triangle-exclamation"></i><h3>Couldn't open outreach</h3><p>${esc(e.message)}</p></div>`;
    }
  }

  function upsertSummary(summary) {
    if (!summary) return;
    const i = state.campaigns.findIndex((c) => c.job_key === summary.job_key);
    if (i >= 0) state.campaigns[i] = summary; else state.campaigns.unshift(summary);
    renderCampaignList();
  }

  function applyResponse(data) {
    state.current = data.campaign;
    upsertSummary(data.summary);
    render();
    loadDue();
    (data.warnings || []).forEach((w) => toast(w, "warning"));
  }

  /* ── Rendering: sidebar & due strip ───────────────────────────────────── */

  function renderCampaignList() {
    const el = $("or-campaign-list");
    if (!el) return;
    if (!state.campaigns.length) {
      el.innerHTML = `<p class="or-muted">None yet. Pick a job above.</p>`;
      return;
    }
    const cur = state.current && state.current.job_key;
    el.innerHTML = state.campaigns.map((c) => `
      <button type="button" class="or-campaign ${c.job_key === cur ? "is-active" : ""}" data-action="open-campaign" data-key="${esc(c.job_key)}">
        <span class="or-campaign-co">${esc(c.company || "Unknown")}</span>
        <span class="or-campaign-role">${esc(c.role || "")}</span>
        <span class="or-campaign-meta">
          <span class="or-chip or-chip-${esc(c.status)}">${esc(CAMPAIGN_STATUS[c.status] || c.status)}</span>
          ${c.contacts} people · ${c.sent} sent${c.replies ? ` · ${c.replies} repl${c.replies === 1 ? "y" : "ies"}` : ""}
          ${c.due ? `<span class="or-due-dot">${c.due} due</span>` : ""}
        </span>
      </button>`).join("");
  }

  function renderDue(items) {
    const badge = $("outreach-due-count");
    if (badge) {
      badge.textContent = items.length;
      badge.classList.toggle("hidden", !items.length);
    }
    const el = $("or-due");
    if (!el) return;
    if (!items.length) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    el.classList.remove("hidden");
    el.innerHTML = `<div class="or-due-title"><i class="fa-solid fa-clock"></i> Ready to send (${items.length})</div>
      <div class="or-due-list">${items.slice(0, 12).map((i) => `
        <button type="button" class="or-due-item" data-action="open-due" data-key="${esc(i.job_key)}" data-contact="${esc(i.contact_id)}">
          <strong>${esc(i.channel === "linkedin" ? "LinkedIn note" : i.step === 0 ? "Email 1" : `Follow-up ${i.step}`)}</strong>
          to ${esc(i.contact_name)} <span class="or-muted">· ${esc(i.company)}</span>
          ${i.overdue_days ? `<span class="or-overdue">${i.overdue_days}d overdue</span>` : ""}
        </button>`).join("")}</div>`;
  }

  /* ── Rendering: campaign ──────────────────────────────────────────────── */

  function render() {
    const c = state.current;
    const main = $("or-main");
    if (!c || !main) return;
    const ctx = c.context || {};
    const reqs = ctx.top_requirements || [];
    const contacts = c.contacts || [];

    main.innerHTML = `
      <div class="or-card">
        <div class="or-job-head">
          <div>
            <div class="or-job-co">${esc(c.company)}</div>
            <div class="or-job-role">${esc(c.role)}</div>
            <div class="or-job-meta">
              ${ctx.req_id ? `<span>Req ${esc(ctx.req_id)}</span>` : ""}
              ${ctx.team_hint ? `<span>${esc(ctx.team_hint)}</span>` : ""}
              ${c.url ? `<a href="${esc(c.url)}" target="_blank" rel="noopener noreferrer">View posting <i class="fa-solid fa-arrow-up-right-from-square"></i></a>` : ""}
            </div>
          </div>
          <div class="or-job-controls">
            <label class="or-field"><span>Status</span>
              <select class="form-input" data-action="campaign-status">
                ${Object.entries(CAMPAIGN_STATUS).map(([k, v]) => `<option value="${k}" ${c.status === k ? "selected" : ""}>${v}</option>`).join("")}
              </select>
            </label>
            <label class="or-field"><span>Applied on</span>
              <input type="date" class="form-input" data-action="applied-at" value="${esc((c.applied_at || "").slice(0, 10))}">
            </label>
          </div>
        </div>
        ${!c.applied_at ? `<div class="or-hint"><i class="fa-solid fa-lightbulb"></i> Apply first, then reach out 1 to 3 days later, so the recruiter can find your application. Set the date you applied and the messages will mention it.</div>` : ""}
      </div>

      <div class="or-card">
        <div class="or-card-title-row">
          <div class="or-card-title">What they need → your proof</div>
          <button type="button" class="btn btn-ghost-sm" data-action="rebuild" data-busy-key="rebuild" title="Read the job again">
            <i class="fa-solid fa-rotate"></i> Re-read job
          </button>
        </div>
        <p class="or-muted">Messages only claim results from these bullets. A requirement with no proof is never claimed.</p>
        ${reqs.length ? `<ol class="or-reqs">${reqs.map((r) => `
          <li><div class="or-req">${esc(r.requirement)}</div>
            ${r.proof_point
              ? `<div class="or-proof">${esc(r.proof_point)}${r.proof_where ? ` <span class="or-muted">(${esc(r.proof_where)})</span>` : ""}</div>`
              : `<div class="or-proof or-proof-none">No bullet proves this. It won't be claimed.</div>`}
          </li>`).join("")}</ol>` : `<p class="or-muted">The job text wasn't saved with this run, so there's nothing to match yet. Messages will stay general.</p>`}
      </div>

      <div class="or-card">
        <div class="or-card-title">Who to contact</div>
        <p class="or-muted">Search these titles at ${esc(c.company)} in Apollo, then add 3 to 5 people. Verified emails only, where you can.</p>
        <div class="or-personas">${(ctx.personas || []).map((p) => `
          <div class="or-persona">
            <div class="or-persona-head"><strong>${esc(PERSONA_LABELS[p.persona] || p.persona)}</strong>
              <button type="button" class="btn-icon-subtle" data-action="copy-titles" data-titles="${esc((p.titles || []).join(", "))}" title="Copy titles for Apollo search"><i class="fa-regular fa-copy"></i></button>
            </div>
            <div class="or-persona-titles">${(p.titles || []).map((t) => `<span class="or-chip">${esc(t)}</span>`).join("")}</div>
            <div class="or-muted or-small">${esc(p.why || "")}</div>
          </div>`).join("")}</div>
      </div>

      <div class="or-card">
        <div class="or-card-title-row">
          <div class="or-card-title">People (${contacts.length})</div>
          <div class="or-row-actions">
            <label class="btn btn-secondary btn-sm or-file-btn" title="Apollo: select people → Export → CSV">
              <i class="fa-solid fa-file-csv"></i> Import Apollo CSV
              <input type="file" accept=".csv,text/csv" data-action="import-csv" hidden>
            </label>
            <button type="button" class="btn btn-secondary btn-sm" data-action="toggle-add"><i class="fa-solid fa-user-plus"></i> Add person</button>
          </div>
        </div>
        <form class="or-add hidden" id="or-add-form" autocomplete="off">
          <div class="or-grid">
            <label class="or-field"><span>Name *</span><input class="form-input" name="full_name" required maxlength="120"></label>
            <label class="or-field"><span>Title</span><input class="form-input" name="title" maxlength="160" placeholder="e.g. Engineering Manager"></label>
            <label class="or-field"><span>Email</span><input class="form-input" name="email" type="email" maxlength="200"></label>
            <label class="or-field"><span>Email status</span>
              <select class="form-input" name="email_status">
                <option value="verified">Verified</option><option value="guessed">Guessed</option>
                <option value="unknown" selected>Not checked</option>
              </select></label>
            <label class="or-field"><span>LinkedIn URL</span><input class="form-input" name="linkedin_url" maxlength="300"></label>
            <label class="or-field"><span>Who they are</span>
              <select class="form-input" name="persona">
                <option value="">Work it out from the title</option>
                ${Object.entries(PERSONA_LABELS).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}
              </select></label>
          </div>
          <div class="or-row-actions"><button type="submit" class="btn btn-primary btn-sm" data-busy-key="add">Add</button>
            <button type="button" class="btn btn-ghost-sm" data-action="toggle-add">Cancel</button></div>
        </form>
        ${contacts.length ? contacts.map(renderContact).join("") : `<p class="or-muted">No one yet.</p>`}
      </div>

      <div class="or-footer">
        <button type="button" class="btn btn-ghost-sm or-danger-text" data-action="delete-campaign"><i class="fa-solid fa-trash"></i> Delete this outreach</button>
      </div>`;
    renderCampaignList();
  }

  function renderContact(ct) {
    const seq = ct.sequence;
    const open = state.openContacts.has(ct.id);
    const emailWarn = ct.email && ct.email_status !== "verified";
    const genKey = `gen-${ct.id}`;
    const steps = seq ? seq.steps : [];
    const sentCount = steps.filter((s) => s.status === "sent").length;
    return `
      <div class="or-contact ${open ? "is-open" : ""}" id="or-contact-${esc(ct.id)}">
        <div class="or-contact-head" data-action="toggle-contact" data-contact="${esc(ct.id)}">
          <div class="or-contact-id">
            <strong>${esc(ct.full_name)}</strong>
            <span class="or-muted">${esc(ct.title || "")}</span>
          </div>
          <div class="or-contact-chips">
            <span class="or-chip">${esc(PERSONA_LABELS[ct.persona] || ct.persona)}</span>
            <span class="or-chip or-chip-${esc(ct.status)}">${esc(CONTACT_STATUS[ct.status] || ct.status)}</span>
            ${seq ? `<span class="or-muted or-small">${sentCount}/${steps.length} sent</span>` : ""}
            <i class="fa-solid fa-chevron-down or-caret"></i>
          </div>
        </div>
        ${open ? `<div class="or-contact-body">
          <div class="or-contact-info">
            ${ct.email ? `<span><i class="fa-regular fa-envelope"></i> ${esc(ct.email)}</span>
              <span class="or-chip ${emailWarn ? "or-chip-warn" : "or-chip-ok"}">${esc(EMAIL_STATUS[ct.email_status] || ct.email_status)}</span>`
              : `<span class="or-muted">No email. Use the LinkedIn note, or find their email in Apollo.</span>`}
            ${ct.linkedin_url ? `<a href="${esc(ct.linkedin_url)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-linkedin"></i> Profile</a>` : ""}
            <select class="form-input or-inline-select" data-action="contact-persona" data-contact="${esc(ct.id)}" title="Who they are">
              ${Object.entries(PERSONA_LABELS).map(([k, v]) => `<option value="${k}" ${ct.persona === k ? "selected" : ""}>${v}</option>`).join("")}
            </select>
            <button type="button" class="btn-icon-subtle or-danger-text" data-action="delete-contact" data-contact="${esc(ct.id)}" title="Remove"><i class="fa-solid fa-trash"></i></button>
          </div>
          ${emailWarn && ct.email_status !== "bounced" ? `<div class="or-hint or-hint-warn">This email isn't verified. Guessed addresses often bounce, and bounces hurt your inbox's reputation.</div>` : ""}

          <div class="or-generate">
            <input class="form-input" placeholder="Optional: anything to steer the messages (e.g. mention I'm relocating to Austin)" data-instruction="${esc(ct.id)}" maxlength="500" value="${esc((seq && seq.instruction) || "")}">
            <button type="button" class="btn btn-primary btn-sm" data-action="generate" data-contact="${esc(ct.id)}" data-busy-key="${esc(genKey)}" ${["bounced", "opted_out"].includes(ct.status) ? "disabled" : ""}>
              <i class="fa-solid fa-wand-magic-sparkles"></i> ${seq ? "Rewrite unsent" : "Write messages"}
            </button>
          </div>

          ${seq ? renderReview(seq) + steps.map((s) => renderStep(ct, s)).join("") + renderReplies(ct) : ""}
        </div>` : ""}
      </div>`;
  }

  function renderReview(seq) {
    const r = seq.review || {};
    const changes = r.changes || [];
    const findings = r.findings || [];
    if (!changes.length && !findings.length) {
      return `<div class="or-review or-review-ok"><i class="fa-solid fa-circle-check"></i> HollaBuddy checked these against the job and your resume. Nothing to fix.</div>`;
    }
    return `<div class="or-review ${findings.length ? "or-review-warn" : "or-review-ok"}">
      ${changes.length ? `<div><i class="fa-solid fa-robot"></i> <strong>HollaBuddy fixed:</strong><ul>${changes.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
      ${findings.length ? `<div><i class="fa-solid fa-triangle-exclamation"></i> <strong>Still worth a look:</strong><ul>${findings.map((f) => `<li><strong>${esc(f.label)}:</strong> ${esc(f.issue)}</li>`).join("")}</ul></div>` : ""}
    </div>`;
  }

  function renderStep(ct, s) {
    const editable = s.status === "draft";
    const isLi = s.channel === "linkedin";
    const ids = `data-contact="${esc(ct.id)}" data-step="${esc(s.id)}"`;
    const busy = `data-busy-key="step-${esc(s.id)}"`;
    return `
      <div class="or-step or-step-${esc(s.status)}">
        <div class="or-step-head">
          <strong>${esc(stepLabel(s))}</strong>
          <span class="or-muted or-small">${esc(dueLabel(s))}</span>
        </div>
        ${!isLi ? `<input class="form-input or-subject" ${ids} data-field="subject" value="${esc(s.subject)}" placeholder="Subject" ${editable && s.step === 0 ? "" : "readonly"}>` : ""}
        <textarea class="form-input or-body" ${ids} data-field="body" rows="${isLi ? 3 : 7}" ${isLi ? 'maxlength="300"' : ""} ${editable ? "" : "readonly"}>${esc(s.body)}</textarea>
        ${isLi ? `<div class="or-small or-muted" data-counter="${esc(s.id)}">${(s.body || "").length}/300</div>` : ""}
        ${!isLi && s.signature ? `<pre class="or-signature">${esc(s.signature)}</pre>` : ""}
        <div class="or-step-actions">
          ${editable ? `<button type="button" class="btn btn-ghost-sm" data-action="save-step" ${ids} ${busy}><i class="fa-solid fa-floppy-disk"></i> Save edits</button>` : ""}
          ${isLi
            ? `<button type="button" class="btn btn-secondary btn-sm" data-action="copy-body" ${ids}><i class="fa-regular fa-copy"></i> Copy</button>
               ${ct.linkedin_url ? `<a class="btn btn-secondary btn-sm" href="${esc(ct.linkedin_url)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-linkedin"></i> Open profile</a>` : ""}`
            : `<button type="button" class="btn btn-secondary btn-sm" data-action="copy-email" ${ids}><i class="fa-regular fa-copy"></i> Copy</button>
               ${ct.email && editable ? `<button type="button" class="btn btn-secondary btn-sm" data-action="mailto" ${ids}><i class="fa-solid fa-envelope-open-text"></i> Open in email app</button>` : ""}`}
          ${editable ? `<button type="button" class="btn btn-primary btn-sm" data-action="mark-sent" ${ids} ${busy}><i class="fa-solid fa-check"></i> I sent it</button>
            <button type="button" class="btn btn-ghost-sm" data-action="skip" ${ids} ${busy}>Skip</button>`
            : s.status !== "stopped" ? `<button type="button" class="btn btn-ghost-sm" data-action="undo" ${ids} ${busy}>Undo</button>` : ""}
        </div>
      </div>`;
  }

  function renderReplies(ct) {
    const replies = ct.replies || [];
    const key = `reply-${ct.id}`;
    return `
      <div class="or-replies">
        <div class="or-card-title">Replies</div>
        ${replies.map((r) => `
          <div class="or-reply">
            <div class="or-reply-head"><span class="or-chip or-chip-reply-${esc(r.classification)}">${esc(REPLY_LABELS[r.classification] || r.classification)}</span>
              <span class="or-muted or-small">${esc(fmtDate(r.received_at))}</span></div>
            ${r.summary ? `<div>${esc(r.summary)}</div>` : ""}
            ${r.next_step ? `<div class="or-small"><strong>Next:</strong> ${esc(r.next_step)}</div>` : ""}
            ${r.referred_contact ? `<div class="or-small">Suggested contact: <strong>${esc(r.referred_contact.full_name)}</strong> ${esc(r.referred_contact.title || "")} ${esc(r.referred_contact.email || "")}
              <button type="button" class="btn btn-ghost-sm" data-action="add-referred" data-contact="${esc(ct.id)}" data-reply="${esc(r.id)}"><i class="fa-solid fa-user-plus"></i> Add</button></div>` : ""}
            ${r.suggested_response ? `<details class="or-suggested"><summary>Suggested answer</summary>
              <pre>${esc(r.suggested_response)}</pre>
              <button type="button" class="btn btn-secondary btn-sm" data-action="copy-text" data-text="${esc(r.suggested_response)}"><i class="fa-regular fa-copy"></i> Copy</button></details>` : ""}
          </div>`).join("")}
        <textarea class="form-input" rows="3" placeholder="Got a reply? Paste it here. Follow-ups to this person stop, and HollaBuddy drafts your answer." data-reply-input="${esc(ct.id)}"></textarea>
        <button type="button" class="btn btn-secondary btn-sm" data-action="log-reply" data-contact="${esc(ct.id)}" data-busy-key="${esc(key)}"><i class="fa-solid fa-reply"></i> Log reply</button>
      </div>`;
  }

  /* ── Actions ──────────────────────────────────────────────────────────── */

  function findStep(contactId, stepId) {
    const ct = (state.current.contacts || []).find((c) => c.id === contactId);
    const s = ct && ct.sequence && ct.sequence.steps.find((x) => x.id === stepId);
    return { ct, s };
  }

  function readStepInputs(contactId, stepId) {
    const sel = (f) => document.querySelector(`[data-contact="${CSS.escape(contactId)}"][data-step="${CSS.escape(stepId)}"][data-field="${f}"]`);
    const subj = sel("subject");
    const body = sel("body");
    return { subject: subj ? subj.value : undefined, body: body ? body.value : undefined };
  }

  function campaignPath() {
    return `/campaigns/${encodeURIComponent(state.current.job_key)}`;
  }

  async function run(key, fn) {
    if (state.busy.has(key)) return;
    setBusy(key, true);
    try {
      await fn();
    } catch (e) {
      toast(e.message, "error");
      setBusy(key, false);
      if (state.current) render(); // restore buttons whose label was swapped for a spinner
      return;
    }
    setBusy(key, false);
  }

  async function saveStepIfChanged(contactId, stepId) {
    const { s } = findStep(contactId, stepId);
    if (!s || s.status !== "draft") return;
    const v = readStepInputs(contactId, stepId);
    const changed = (v.body !== undefined && v.body !== s.body) || (v.subject !== undefined && v.subject !== s.subject);
    if (!changed) return;
    const data = await api(`${campaignPath()}/contacts/${contactId}/steps/${stepId}`, { method: "PATCH", body: v });
    state.current = data.campaign;
  }

  async function onClick(e) {
    const el = e.target.closest("[data-action]");
    if (!el || !$("tab-outreach").contains(el)) return;
    const action = el.dataset.action;
    const contactId = el.dataset.contact;
    const stepId = el.dataset.step;
    if (["campaign-status", "applied-at", "contact-persona", "import-csv"].includes(action)) return; // change events

    switch (action) {
      case "open-campaign":
        return openCampaign(el.dataset.key);
      case "open-due":
        state.openContacts.add(el.dataset.contact);
        await openCampaign(el.dataset.key);
        state.openContacts.add(el.dataset.contact);
        render();
        document.getElementById(`or-contact-${el.dataset.contact}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      case "toggle-contact":
        if (e.target.closest("select, button, a, input, textarea")) return;
        if (state.openContacts.has(contactId)) state.openContacts.delete(contactId); else state.openContacts.add(contactId);
        return render();
      case "toggle-add": {
        e.preventDefault();
        $("or-add-form")?.classList.toggle("hidden");
        return;
      }
      case "copy-titles":
        return copy(el.dataset.titles, "Titles");
      case "copy-text":
        return copy(el.dataset.text, "Text");
      case "copy-body": {
        const v = readStepInputs(contactId, stepId);
        return copy(v.body || "", "Note");
      }
      case "copy-email": {
        const { s } = findStep(contactId, stepId);
        const v = readStepInputs(contactId, stepId);
        const text = `Subject: ${v.subject ?? s.subject}\n\n${fullBody({ ...s, body: v.body ?? s.body })}`;
        return copy(text, "Email");
      }
      case "mailto": {
        const { ct, s } = findStep(contactId, stepId);
        const v = readStepInputs(contactId, stepId);
        const body = fullBody({ ...s, body: v.body ?? s.body });
        window.location.href = `mailto:${encodeURIComponent(ct.email)}?subject=${encodeURIComponent(v.subject ?? s.subject)}&body=${encodeURIComponent(body)}`;
        return;
      }
      case "save-step":
        return run(`step-${stepId}`, async () => {
          await saveStepIfChanged(contactId, stepId);
          render();
          toast("Saved. HollaBuddy re-checked it.", "success");
        });
      case "mark-sent":
      case "skip":
      case "undo":
        return run(`step-${stepId}`, async () => {
          if (action === "mark-sent") await saveStepIfChanged(contactId, stepId);
          const data = await api(`${campaignPath()}/contacts/${contactId}/steps/${stepId}`, {
            method: "PATCH", body: { action: action === "mark-sent" ? "sent" : action },
          });
          applyResponse(data);
          if (action === "mark-sent") toast("Marked as sent. Follow-ups are scheduled.", "success");
        });
      case "generate":
        return run(`gen-${contactId}`, async () => {
          const input = document.querySelector(`[data-instruction="${CSS.escape(contactId)}"]`);
          el.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Writing and reviewing…`;
          const data = await api(`${campaignPath()}/contacts/${contactId}/generate`, {
            method: "POST", body: { instruction: input ? input.value : "" },
          });
          state.openContacts.add(contactId);
          applyResponse(data);
        });
      case "delete-contact":
        if (!confirm("Remove this person and their messages?")) return;
        return run(`del-${contactId}`, async () => {
          applyResponse(await api(`${campaignPath()}/contacts/${contactId}`, { method: "DELETE" }));
        });
      case "log-reply":
        return run(`reply-${contactId}`, async () => {
          const ta = document.querySelector(`[data-reply-input="${CSS.escape(contactId)}"]`);
          const text = ta ? ta.value.trim() : "";
          if (!text) throw new Error("Paste the reply text first.");
          el.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Reading reply…`;
          const data = await api(`${campaignPath()}/contacts/${contactId}/replies`, { method: "POST", body: { text } });
          applyResponse(data);
          const cls = data.reply && data.reply.classification;
          toast(`Reply logged: ${REPLY_LABELS[cls] || cls}`, cls === "interested" || cls === "referral" ? "success" : "info");
        });
      case "add-referred": {
        const ct = state.current.contacts.find((c) => c.id === contactId);
        const r = ct && (ct.replies || []).find((x) => x.id === el.dataset.reply);
        if (!r || !r.referred_contact) return;
        return run(`ref-${r.id}`, async () => {
          const data = await api(`${campaignPath()}/contacts`, { method: "POST", body: { ...r.referred_contact, notes: `Suggested by ${ct.full_name}` } });
          applyResponse(data);
          toast("Added. Write their messages when you're ready.", "success");
        });
      }
      case "rebuild":
        return run("rebuild", async () => {
          const data = await api("/campaigns", { method: "POST", body: { job_key: state.current.job_key, rebuild: true } });
          applyResponse(data);
          toast("Job re-read.", "success");
        });
      case "delete-campaign":
        if (!confirm("Delete this outreach, its people and messages? The job itself stays in History.")) return;
        return run("del-campaign", async () => {
          await api(campaignPath(), { method: "DELETE" });
          state.campaigns = state.campaigns.filter((c) => c.job_key !== state.current.job_key);
          state.current = null;
          $("or-main").innerHTML = `<div class="or-card or-empty"><i class="fa-solid fa-paper-plane"></i><h3>Deleted</h3><p>Pick another job to start.</p></div>`;
          renderCampaignList();
          loadDue();
        });
      default:
        return undefined;
    }
  }

  async function onChange(e) {
    const el = e.target;
    if (!$("tab-outreach").contains(el)) return;
    const action = el.dataset.action;
    if (action === "campaign-status" || action === "applied-at") {
      const body = action === "campaign-status" ? { status: el.value } : { applied_at: el.value };
      return run("campaign", async () => applyResponse(await api(campaignPath(), { method: "PATCH", body })));
    }
    if (action === "contact-persona") {
      return run(`persona-${el.dataset.contact}`, async () => {
        applyResponse(await api(`${campaignPath()}/contacts/${el.dataset.contact}`, { method: "PATCH", body: { persona: el.value } }));
        toast("Updated. Rewrite the messages to match.", "info");
      });
    }
    if (action === "import-csv" && el.files && el.files[0]) {
      const fd = new FormData();
      fd.append("file", el.files[0]);
      el.value = "";
      return run("import", async () => {
        const data = await api(`${campaignPath()}/contacts/import`, { method: "POST", body: fd });
        applyResponse(data);
        toast(`Added ${data.added} ${data.added === 1 ? "person" : "people"}.`, data.added ? "success" : "warning");
        (data.skipped || []).slice(0, 4).forEach((s) => toast(s, "warning"));
      });
    }
    return undefined;
  }

  function onInput(e) {
    const el = e.target;
    if (el.matches && el.matches("textarea[data-field='body'][maxlength='300']")) {
      const counter = document.querySelector(`[data-counter="${CSS.escape(el.dataset.step)}"]`);
      if (counter) counter.textContent = `${el.value.length}/300`;
    }
  }

  async function onSubmit(e) {
    if (e.target.id !== "or-add-form") return;
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target).entries());
    await run("add", async () => {
      const data = await api(`${campaignPath()}/contacts`, { method: "POST", body });
      applyResponse(data);
      toast("Added.", "success");
    });
  }

  /* ── Public entry points ──────────────────────────────────────────────── */

  window.openOutreachForJob = function (logFileName) {
    const key = String(logFileName || "").replace(/\.json$/i, "");
    if (typeof switchTab === "function") switchTab("outreach");
    openCampaign(key, { create: true });
  };

  window.Outreach = { refresh, open: openCampaign };

  document.addEventListener("DOMContentLoaded", () => {
    const tab = $("tab-outreach");
    if (!tab) return;
    tab.addEventListener("click", onClick);
    tab.addEventListener("change", onChange);
    tab.addEventListener("input", onInput);
    tab.addEventListener("submit", onSubmit);
    $("or-start-btn")?.addEventListener("click", () => {
      const key = $("or-job-select").value;
      if (!key) return toast("Choose a job first.", "warning");
      openCampaign(key, { create: true });
    });
    // Due badge on load; history may still be loading, so fill the job picker again shortly.
    loadDue();
    setTimeout(populateJobSelect, 2500);
  });
})();
