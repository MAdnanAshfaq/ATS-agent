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
  const OUTCOME_TAGS = {
    contacted: "Contacted",
    replied: "Replied",
    call: "Call booked",
    referred: "Referred",
    interview: "Interview",
    offer: "Offer",
    not_interested: "Not interested",
  };
  const CONVERTED = ["call", "referred", "interview", "offer"];
  const tagLabel = (t) => OUTCOME_TAGS[t] || t;
  const CAMPAIGN_STATUS = {
    draft: "Draft",
    active: "Active",
    replied: "Got a reply",
    interviewing: "Interviewing",
    closed: "Closed",
  };

  const state = { campaigns: [], current: null, busy: new Set(), openContacts: new Set(), mail: null, composer: {}, openDetails: new Set() };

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

  function searchLinks(company, titles) {
    const t = (titles || []).slice(0, 3);
    const orTitles = t.map((x) => `"${x}"`).join(" OR ");
    const google = `https://www.google.com/search?q=${encodeURIComponent(`site:linkedin.com/in (${orTitles}) "${company}"`)}`;
    const linkedin = `https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(`${t[0] || ""} ${company}`.trim())}`;
    return { google, linkedin };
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
    await loadMail();
    loadStats();
    checkInbox(false);
  }

  async function loadMail() {
    try {
      state.mail = (await api("/mail")).mail;
    } catch (_) {
      state.mail = null;
    }
    renderMail();
    if (state.current) render(); // show or hide "Send now"
  }

  async function loadStats() {
    try {
      renderStats((await api("/stats")).stats);
    } catch (_) { /* optional */ }
  }

  async function checkInbox(force) {
    if (!state.mail || !state.mail.configured || state.mail.imap_status !== "ok") return;
    try {
      const data = await api("/replies/check", { method: "POST", body: { force: !!force } });
      if (data.new) {
        data.replies.forEach((r) => toast(`${r.contact} (${r.company}): ${REPLY_LABELS[r.classification] || r.classification}`,
          ["interested", "referral"].includes(r.classification) ? "success" : "info"));
        if (state.current) await openCampaign(state.current.job_key);
        const list = await api("/campaigns");
        state.campaigns = list.campaigns || [];
        renderCampaignList();
        loadDue();
        loadStats();
      } else if (force) {
        toast(data.skipped ? "Checked a moment ago. Nothing new." : `No new replies (${data.watched || 0} people watched).`, "info");
      }
      if (!data.skipped) state.mail.last_checked = new Date().toISOString();
      renderMail();
    } catch (e) {
      if (force) toast(e.message, "error");
    }
  }

  function renderStats(st) {
    const card = $("or-stats-card");
    if (!card) return;
    if (!st || !st.total.contacted) { card.hidden = true; return; }
    card.hidden = false;
    const pct = (v) => (v === null || v === undefined ? "—" : `${v}%`);
    const rows = Object.entries(st.by_persona).map(([k, v]) => `
      <div class="or-stat-row"><span>${esc(PERSONA_LABELS[k] || k)}</span><span>${v.replied}/${v.contacted - v.bounced}</span><strong>${pct(v.reply_rate)}</strong></div>`).join("");
    $("or-stats").innerHTML = `
      <div class="or-stat-big"><strong>${pct(st.total.reply_rate)}</strong><span>reply rate · ${st.total.contacted} contacted${st.total.converted ? ` · ${st.total.converted} converted` : ""}${st.total.positive ? ` · ${st.total.positive} positive` : ""}${st.interviewing ? ` · ${st.interviewing} interviewing` : ""}</span></div>
      ${rows}
      ${st.total.bounced ? `<div class="or-small or-muted">${st.total.bounced} bounced (not counted)</div>` : ""}
      ${Object.keys(st.tags || {}).length ? `<div class="or-tags or-stat-tags">${Object.entries(st.tags).sort((a, b) => b[1] - a[1]).map(([t, n]) => `<span class="or-chip ${CONVERTED.includes(t) ? "or-chip-converted" : "or-chip-tag"}">${esc(tagLabel(t))} ${n}</span>`).join("")}</div>` : ""}`;
  }

  function renderMail() {
    const box = $("or-mail");
    const badge = $("or-mail-badge");
    if (!box) return;
    const m = state.mail || {};
    const canSend = m.configured && m.smtp_status === "ok";
    if (badge) {
      badge.textContent = !m.configured ? "Not connected" : canSend ? "Sending + replies" : m.imap_status === "ok" ? "Replies only" : "Check settings";
      badge.className = `or-chip ${!m.configured ? "" : canSend ? "or-chip-ok" : "or-chip-warn"}`;
    }
    const status = m.configured ? `
      <div class="or-mail-status">
        <div><i class="fa-solid ${m.smtp_status === "ok" ? "fa-circle-check or-ok" : "fa-circle-info or-warn"}"></i>
          <strong>Sending:</strong> ${m.smtp_status === "ok" ? `works (${m.sent_today || 0}/${m.daily_cap} new today)` : esc(m.smtp_message || "not tested")}</div>
        <div><i class="fa-solid ${m.imap_status === "ok" ? "fa-circle-check or-ok" : "fa-circle-xmark or-bad"}"></i>
          <strong>Replies:</strong> ${m.imap_status === "ok" ? "checked automatically" : esc(m.imap_message || "not tested")}</div>
        ${m.imap_status === "ok" ? `<div class="or-row-actions"><button type="button" class="btn btn-ghost-sm" data-action="check-inbox" data-busy-key="inbox"><i class="fa-solid fa-inbox"></i> Check replies now</button>
          ${m.last_checked ? `<span class="or-small or-muted">Last checked ${esc(fmtDate(m.last_checked))} ${esc(new Date(m.last_checked).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }))}</span>` : ""}</div>` : ""}
      </div>` : `<p class="or-muted">Optional. Connect your own mailbox so replies and bounces are picked up automatically (and emails can be sent from here where the server allows it).</p>`;
    box.innerHTML = `${status}
      <details class="or-mail-form">
        <summary>${m.configured ? "Change account" : "Connect email"}</summary>
        <form id="or-mail-form" autocomplete="off">
          <label class="or-field"><span>Your email</span><input class="form-input" name="email" type="email" value="${esc(m.email || "")}" required></label>
          <label class="or-field"><span>App password ${m.has_password ? "(saved; leave blank to keep)" : ""}</span>
            <input class="form-input" name="password" type="password" autocomplete="new-password" placeholder="16-character app password"></label>
          <p class="or-small or-muted">Gmail: turn on 2-Step Verification, then create one at <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noopener noreferrer">myaccount.google.com/apppasswords</a>. Never your normal password. It's stored encrypted.</p>
          <label class="or-field"><span>Name shown to recipients</span><input class="form-input" name="from_name" value="${esc(m.from_name || "")}" maxlength="80"></label>
          <label class="or-field"><span>New emails per day (max 40)</span><input class="form-input" name="daily_cap" type="number" min="1" max="40" value="${esc(m.daily_cap || 25)}"></label>
          <details class="or-small"><summary>Other providers (server settings)</summary>
            <div class="or-grid">
              <label class="or-field"><span>SMTP host</span><input class="form-input" name="smtp_host" value="${esc(m.smtp_host || "")}"></label>
              <label class="or-field"><span>SMTP port</span><input class="form-input" name="smtp_port" value="${esc(m.smtp_port || "")}"></label>
              <label class="or-field"><span>IMAP host</span><input class="form-input" name="imap_host" value="${esc(m.imap_host || "")}"></label>
              <label class="or-field"><span>IMAP port</span><input class="form-input" name="imap_port" value="${esc(m.imap_port || "")}"></label>
            </div></details>
          <div class="or-row-actions">
            <button type="submit" class="btn btn-primary btn-sm" data-busy-key="mail-save"><i class="fa-solid fa-plug"></i> Save &amp; test</button>
            ${m.configured ? `<button type="button" class="btn btn-ghost-sm or-danger-text" data-action="mail-remove">Disconnect</button>` : ""}
          </div>
        </form>
      </details>`;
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
          ${c.contacts} ${c.contacts === 1 ? "person" : "people"} · ${c.sent} sent${c.replies ? ` · ${c.replies} repl${c.replies === 1 ? "y" : "ies"}` : ""}${c.converted ? ` · <span class="or-win">${c.converted} converted</span>` : ""}
          ${c.due ? `<span class="or-due-dot">${c.due} due</span>` : ""}
        </span>
      </button>`).join("");
  }

  const isFollowup = (i) => i.kind === "manual" || (i.channel === "email" && i.step > 0);

  function renderDue(items) {
    const followups = items.filter(isFollowup);
    const firsts = items.filter((i) => !isFollowup(i));
    const badge = $("outreach-due-count");
    if (badge) {
      badge.textContent = items.length;
      badge.classList.toggle("hidden", !items.length);
      badge.classList.toggle("tab-badge-alert", followups.length > 0);
      badge.title = followups.length
        ? `${followups.length} follow-up${followups.length === 1 ? "" : "s"} due${firsts.length ? `, ${firsts.length} first message${firsts.length === 1 ? "" : "s"} ready` : ""}`
        : `${firsts.length} message${firsts.length === 1 ? "" : "s"} ready to send`;
    }
    notifyOncePerDay(followups);
    const el = $("or-due");
    if (!el) return;
    if (!items.length) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    el.classList.remove("hidden");
    const item = (i) => {
      const label = i.channel === "linkedin" ? "LinkedIn note" : i.step === 0 ? "Email 1" : `Follow-up ${i.step}`;
      const ids = `data-key="${esc(i.job_key)}" data-contact="${esc(i.contact_id)}"`;
      return `<div class="or-due-row">
        <button type="button" class="or-due-item" data-action="open-due" ${ids}>
          <strong>${esc(label)}</strong> to ${esc(i.contact_name)} <span class="or-muted">· ${esc(i.company)}</span>
          ${i.overdue_days ? `<span class="or-overdue">${i.overdue_days}d overdue</span>` : `<span class="or-due-today">today</span>`}
        </button>
        ${i.kind === "manual" ? `<button type="button" class="btn btn-ghost-sm" data-action="due-followup" data-fu="done" ${ids} data-busy-key="fu-${esc(i.contact_id)}" title="You sent the follow-up yourself"><i class="fa-solid fa-check"></i> Done</button>
          <button type="button" class="btn btn-ghost-sm" data-action="due-followup" data-fu="snooze" ${ids} data-busy-key="fu-${esc(i.contact_id)}" title="Remind me in 2 days">Snooze 2d</button>` : ""}
      </div>`;
    };
    el.innerHTML = `
      ${followups.length ? `<div class="or-due-title"><i class="fa-solid fa-bell"></i> Follow-ups due (${followups.length})
          <span class="or-muted or-small">Reply in the same thread: short, with one new point.</span></div>
        <div class="or-due-list">${followups.slice(0, 12).map(item).join("")}</div>` : ""}
      ${firsts.length ? `<div class="or-due-title or-due-title-secondary"><i class="fa-solid fa-paper-plane"></i> Ready to send (${firsts.length})</div>
        <div class="or-due-list">${firsts.slice(0, 12).map(item).join("")}</div>` : ""}`;
  }

  function notifyOncePerDay(followups) {
    if (!followups.length) return;
    const today = new Date().toISOString().slice(0, 10);
    try {
      if (localStorage.getItem("or-followup-notified") === today) return;
      localStorage.setItem("or-followup-notified", today);
    } catch (_) { /* private mode: notify anyway */ }
    if (!document.querySelector(".tab-content.active#tab-outreach")) {
      toast(`${followups.length} outreach follow-up${followups.length === 1 ? " is" : "s are"} due. Open the Outreach tab.`, "info");
    }
  }

  function followupBanner(ct) {
    const fu = ct.followup;
    const ids = `data-contact="${esc(ct.id)}" data-busy-key="fu-${esc(ct.id)}"`;
    const contactedRow = ["new", "active"].includes(ct.status) && !(ct.sequence && (ct.sequence.steps || []).some((s) => s.channel === "email" && s.status === "sent"))
      ? `<label class="or-inline-field">Contacted on
           <input type="date" class="form-input or-date" data-action="contacted-at" data-contact="${esc(ct.id)}" value="${esc((ct.contacted_at || "").slice(0, 10))}" max="${new Date().toISOString().slice(0, 10)}"></label>` : "";
    if (fu && fu.due) {
      return `<div class="or-followup or-followup-due" role="status">
        <div><i class="fa-solid fa-bell"></i> <strong>Follow-up ${fu.step} of ${fu.total} is due</strong>${fu.overdue_days ? ` <span class="or-overdue">${fu.overdue_days}d overdue</span>` : ""}.
          Reply in the same thread with one short, new point. ${contactedRow}</div>
        <div class="or-row-actions">
          ${ct.email ? `<a class="btn btn-secondary btn-sm" href="https://mail.google.com/mail/#search/${encodeURIComponent(`to:${ct.email}`)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-google"></i> Find thread in Gmail</a>` : ""}
          <button type="button" class="btn btn-primary btn-sm" data-action="followup" data-fu="done" ${ids}><i class="fa-solid fa-check"></i> I followed up</button>
          <button type="button" class="btn btn-ghost-sm" data-action="followup" data-fu="snooze" ${ids}>Snooze 2 days</button>
          <button type="button" class="btn btn-ghost-sm" data-action="followup" data-fu="stop" ${ids}>Stop reminders</button>
        </div></div>`;
    }
    if (fu && !fu.finished) {
      return `<div class="or-followup"><i class="fa-regular fa-clock"></i> Follow-up ${fu.step} of ${fu.total} on <strong>${esc(fmtDate(fu.next_at))}</strong>. You'll see it here and on the Outreach tab when it's due. ${contactedRow}
        <button type="button" class="or-link-btn" data-action="followup" data-fu="stop" ${ids}>Stop reminders</button></div>`;
    }
    if (fu && fu.finished) {
      return `<div class="or-followup"><i class="fa-solid fa-flag-checkered"></i> All follow-ups done. No more reminders for ${esc(ct.first_name || "them")}. ${contactedRow}</div>`;
    }
    if (ct.followups_stopped && ct.contacted_at && ["new", "active"].includes(ct.status)) {
      return `<div class="or-followup">Follow-up reminders are off. ${contactedRow}
        <button type="button" class="or-link-btn" data-action="followup" data-fu="resume" ${ids}>Turn back on</button></div>`;
    }
    // App-written sequence: say when the next follow-up is.
    const steps = (ct.sequence && ct.sequence.steps) || [];
    const next = steps.find((s) => s.channel === "email" && s.step > 0 && s.status === "draft" && s.due_at);
    if (next && ["new", "active"].includes(ct.status)) {
      const due = new Date(next.due_at) <= new Date();
      return `<div class="or-followup ${due ? "or-followup-due" : ""}"><i class="fa-${due ? "solid fa-bell" : "regular fa-clock"}"></i> ${due ? `<strong>Follow-up ${next.step} is due now</strong>. It's below, ready to send.` : `Follow-up ${next.step} on <strong>${esc(fmtDate(next.due_at))}</strong>.`}</div>`;
    }
    if (contactedRow && ["new", "active"].includes(ct.status)) {
      return `<div class="or-followup"><span>Reached out yourself? ${contactedRow}</span> <span class="or-muted or-small">Set the day you contacted them and you'll be reminded when to follow up.</span></div>`;
    }
    return "";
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
        <div class="or-hooks">
          <div class="or-card-title-row">
            <div class="or-small"><strong>Company facts</strong> <span class="or-muted">from their own website, at most one per email</span></div>
            <button type="button" class="btn btn-ghost-sm" data-action="research" data-busy-key="research" ${ctx.company_domain ? "" : 'disabled title="Add the company domain below first"'}>
              <i class="fa-solid fa-magnifying-glass"></i> ${(ctx.hooks || []).length ? "Look again" : "Find facts"}</button>
          </div>
          ${(ctx.hooks || []).length ? `<ul>${ctx.hooks.map((h) => `<li>${esc(h.fact)} <a href="${esc(h.url)}" target="_blank" rel="noopener noreferrer" title="${esc(h.quote)}">source</a></li>`).join("")}</ul>`
            : ctx.researched_at ? `<p class="or-small or-muted">Nothing specific on their site. Messages won't mention the company beyond the posting.</p>` : ""}
        </div>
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
            <div class="or-persona-links">${(() => { const l = searchLinks(c.company, p.titles); return `
              <a href="${esc(l.google)}" target="_blank" rel="noopener noreferrer" title="Google search of LinkedIn profiles"><i class="fa-brands fa-google"></i> Find on Google</a>
              <a href="${esc(l.linkedin)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-linkedin"></i> LinkedIn</a>
              <a href="https://app.apollo.io/#/people" target="_blank" rel="noopener noreferrer" title="Paste the copied titles into Apollo's Job Titles filter"><i class="fa-solid fa-magnifying-glass"></i> Apollo</a>`; })()}
            </div>
          </div>`).join("")}</div>
        <label class="or-field or-domain-field"><span>Company email domain (for guessing emails)</span>
          <input class="form-input" data-action="company-domain" value="${esc(ctx.company_domain || "")}" placeholder="e.g. ${esc((c.company || "company").toLowerCase().replace(/[^a-z0-9]/g, ""))}.com" maxlength="100">
        </label>
      </div>

      <div class="or-card">
        <div class="or-card-title-row">
          <div class="or-card-title">People (${contacts.length})</div>
          <div class="or-row-actions">
            <label class="btn btn-secondary btn-sm or-file-btn" title="Apollo: select people → Export → CSV">
              <i class="fa-solid fa-file-csv"></i> Import Apollo CSV
              <input type="file" accept=".csv,text/csv" data-action="import-csv" hidden>
            </label>
            <button type="button" class="btn btn-secondary btn-sm" data-action="toggle-add"><i class="fa-solid fa-user-plus"></i> Add people</button>
            ${(() => { const n = contacts.filter((x) => !x.sequence && ["new", "active"].includes(x.status)).length;
              return n ? `<button type="button" class="btn btn-primary btn-sm" data-action="generate-all" data-busy-key="generate-all"><i class="fa-solid fa-wand-magic-sparkles"></i> Write for ${n === 1 ? "1 person" : `all ${n}`}</button>` : ""; })()}
          </div>
        </div>
        <form class="or-add hidden" id="or-add-form" autocomplete="off">
          <div class="or-grid">
            <label class="or-field"><span>Name *</span><input class="form-input" name="full_name" required maxlength="120"></label>
            <label class="or-field"><span>Title</span><input class="form-input" name="title" maxlength="160" placeholder="e.g. Engineering Manager"></label>
            <label class="or-field"><span>Email <button type="button" class="or-link-btn" data-action="guess-form-email">Guess it</button></span><input class="form-input" name="email" type="email" maxlength="200"></label>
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
          <label class="or-field"><span>Context <span class="or-muted">(optional: how you know them, what they work on, who referred you)</span></span>
            <textarea class="form-input" name="notes" rows="2" maxlength="1500" placeholder="e.g. Met at PyCon; leads the data platform team; Sara from my bootcamp works with her"></textarea></label>
          <div class="or-guesses" id="or-form-guesses"></div>
          <div class="or-row-actions"><button type="submit" class="btn btn-primary btn-sm" data-busy-key="add">Add</button>
            <button type="button" class="btn btn-ghost-sm" data-action="toggle-add">Cancel</button></div>
          <details class="or-paste">
            <summary>Or paste several at once</summary>
            <textarea class="form-input" id="or-paste-list" rows="4" placeholder="One person per line: Name, Title, email&#10;Jamie Rivera, Engineering Manager, jamie@northwind.com&#10;Sam Lee, Technical Recruiter"></textarea>
            <label class="or-check"><input type="checkbox" id="or-paste-verified" checked> These emails are verified in Apollo</label>
            <button type="button" class="btn btn-secondary btn-sm" data-action="paste-list" data-busy-key="paste-list"><i class="fa-solid fa-paste"></i> Add these people</button>
          </details>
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
            ${(ct.tags || []).length
              ? (ct.tags || []).map((t) => `<span class="or-chip ${CONVERTED.includes(t) ? "or-chip-converted" : "or-chip-tag"}">${esc(tagLabel(t))}</span>`).join("")
              : `<span class="or-chip or-chip-${esc(ct.status)}">${esc(CONTACT_STATUS[ct.status] || ct.status)}</span>`}
            ${(ct.followup && ct.followup.due) || steps.some((s) => s.channel === "email" && s.step > 0 && s.status === "draft" && s.due_at && new Date(s.due_at) <= new Date() && ["new", "active"].includes(ct.status))
              ? `<span class="or-chip or-chip-warn"><i class="fa-solid fa-bell"></i>&nbsp;Follow-up due</span>` : ""}
            ${seq ? `<span class="or-muted or-small">${sentCount}/${steps.length} sent</span>` : ""}
            <i class="fa-solid fa-chevron-down or-caret"></i>
          </div>
        </div>
        ${open ? `<div class="or-contact-body">
          ${ct.email_suggestion ? `<div class="or-hint or-hint-warn">That address bounced. Next most likely:
            <button type="button" class="or-guess" data-action="use-guess" data-contact="${esc(ct.id)}" data-email="${esc(ct.email_suggestion.email)}">${esc(ct.email_suggestion.email)}</button>
            The emails will start over for the new address.</div>` : ""}
          ${followupBanner(ct)}
          ${renderThread(ct)}
          ${renderComposer(ct)}
          ${renderReplyBox(ct)}
          ${renderTags(ct)}
          <details class="or-details" ${state.openDetails.has(ct.id) ? "open" : ""}>
            <summary data-action="toggle-details" data-contact="${esc(ct.id)}">Details: email, context, who they are</summary>
            <div class="or-details-body">
              <div class="or-contact-info">
                <span class="or-email-edit">
                  <input class="form-input" type="email" data-email-input="${esc(ct.id)}" value="${esc(ct.email)}" placeholder="Paste email from Apollo" maxlength="200">
                  <select class="form-input or-inline-select" data-email-status="${esc(ct.id)}">
                    ${["verified", "guessed", "unknown"].map((k) => `<option value="${k}" ${ct.email_status === k ? "selected" : ""}>${esc(EMAIL_STATUS[k])}</option>`).join("")}
                    ${ct.email_status === "bounced" ? `<option value="bounced" selected>Bounced</option>` : ""}
                  </select>
                  <button type="button" class="btn btn-ghost-sm" data-action="save-email" data-contact="${esc(ct.id)}" data-busy-key="email-${esc(ct.id)}">Save</button>
                  <button type="button" class="or-link-btn" data-action="guess-contact-email" data-contact="${esc(ct.id)}">Guess</button>
                </span>
                ${ct.linkedin_url ? `<a href="${esc(ct.linkedin_url)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-linkedin"></i> Profile</a>` : ""}
                <select class="form-input or-inline-select" data-action="contact-persona" data-contact="${esc(ct.id)}" title="Who they are">
                  ${Object.entries(PERSONA_LABELS).map(([k, v]) => `<option value="${k}" ${ct.persona === k ? "selected" : ""}>${v}</option>`).join("")}
                </select>
                <button type="button" class="btn-icon-subtle or-danger-text" data-action="delete-contact" data-contact="${esc(ct.id)}" title="Remove this person"><i class="fa-solid fa-trash"></i></button>
              </div>
              <div class="or-guesses" id="or-guesses-${esc(ct.id)}"></div>
              ${emailWarn && ct.email_status !== "bounced" ? `<div class="or-hint or-hint-warn">This email isn't verified. Guessed addresses often bounce, and bounces hurt your inbox's reputation.</div>` : ""}
              ${renderNotes(ct)}
            </div>
          </details>
        </div>` : ""}
      </div>`;
  }

  function renderNotes(ct) {
    return `
      <div class="or-notes">
        <label class="or-field"><span>Context about ${esc(ct.first_name || "them")} <span class="or-muted">(used when writing messages)</span></span>
          <textarea class="form-input" rows="2" maxlength="1500" data-notes-input="${esc(ct.id)}" placeholder="How you know them, what they work on, who referred you, what you talked about...">${esc(ct.notes || "")}</textarea></label>
        <button type="button" class="btn btn-ghost-sm" data-action="save-notes" data-contact="${esc(ct.id)}" data-busy-key="notes-${esc(ct.id)}"><i class="fa-solid fa-floppy-disk"></i> Save context</button>
      </div>`;
  }

  function renderTags(ct) {
    const tags = ct.tags || [];
    const custom = tags.filter((t) => !OUTCOME_TAGS[t]);
    return `
      <div class="or-tags">
        <span class="or-small or-muted">Outcome:</span>
        ${Object.entries(OUTCOME_TAGS).map(([k, v]) => `<button type="button" class="or-tag ${tags.includes(k) ? "is-on" : ""} ${CONVERTED.includes(k) ? "or-tag-win" : ""}" data-action="toggle-tag" data-contact="${esc(ct.id)}" data-tag="${esc(k)}" aria-pressed="${tags.includes(k)}">${esc(v)}</button>`).join("")}
        ${custom.map((t) => `<button type="button" class="or-tag is-on" data-action="toggle-tag" data-contact="${esc(ct.id)}" data-tag="${esc(t)}" title="Remove tag">${esc(t)} <i class="fa-solid fa-xmark"></i></button>`).join("")}
        <input class="form-input or-tag-input" data-tag-input="${esc(ct.id)}" placeholder="+ own tag" maxlength="30">
      </div>`;
  }

  /* Conversation: what was sent and what came back, oldest first. */
  function renderThread(ct) {
    const steps = (ct.sequence && ct.sequence.steps) || [];
    const sent = steps.filter((s) => s.status === "sent");
    const lastSent = sent.slice().sort((x, y) => String(y.sent_at).localeCompare(String(x.sent_at)))[0];
    const items = [];
    sent.forEach((s) => items.push({ at: s.sent_at, html: `
      <div class="or-msg or-msg-out">
        <div class="or-msg-meta">${s.channel === "linkedin" ? '<i class="fa-brands fa-linkedin"></i> LinkedIn note' : s.step === 0 ? "Email" : `Follow-up ${s.step}`} · ${esc(fmtDate(s.sent_at))}
          ${lastSent && s.id === lastSent.id ? `<button type="button" class="or-link-btn" data-action="undo" data-contact="${esc(ct.id)}" data-step="${esc(s.id)}" data-busy-key="step-${esc(s.id)}" title="Mark as not sent">Undo</button>` : ""}</div>
        <div class="or-bubble">${s.channel === "email" && s.step === 0 && s.subject ? `<div class="or-bubble-subject">${esc(s.subject)}</div>` : ""}${esc(s.body)}</div>
      </div>` }));
    if (ct.contacted_at && !sent.some((s) => s.channel === "email")) {
      items.push({ at: ct.contacted_at, html: `<div class="or-msg-system">You reached out on your own · ${esc(fmtDate(ct.contacted_at))}</div>` });
    }
    (ct.manual_followups || []).forEach((at, i) => items.push({ at, html: `<div class="or-msg-system">You followed up${(ct.manual_followups || []).length > 1 ? ` (${i + 1})` : ""} · ${esc(fmtDate(at))}</div>` }));
    (ct.replies || []).forEach((r) => items.push({ at: r.received_at, html: `
      <div class="or-msg or-msg-in">
        <div class="or-msg-meta">${esc(ct.first_name || ct.full_name)} · ${esc(fmtDate(r.received_at))}
          <span class="or-chip or-chip-reply-${esc(r.classification)}">${esc(REPLY_LABELS[r.classification] || r.classification)}</span></div>
        <div class="or-bubble">${esc(r.text || r.summary || "")}</div>
        ${r.next_step || r.suggested_response || r.referred_contact ? `<div class="or-msg-assist">
          ${r.next_step ? `<div><i class="fa-solid fa-robot"></i> <strong>Next:</strong> ${esc(r.next_step)}</div>` : ""}
          ${r.referred_contact ? `<div>Suggested contact: <strong>${esc(r.referred_contact.full_name)}</strong> ${esc(r.referred_contact.title || "")} ${esc(r.referred_contact.email || "")}
            <button type="button" class="or-link-btn" data-action="add-referred" data-contact="${esc(ct.id)}" data-reply="${esc(r.id)}"><i class="fa-solid fa-user-plus"></i> Add</button></div>` : ""}
          ${r.suggested_response ? `<details class="or-suggested"><summary>Suggested answer</summary><pre>${esc(r.suggested_response)}</pre>
            <button type="button" class="btn btn-secondary btn-sm" data-action="copy-text" data-text="${esc(r.suggested_response)}"><i class="fa-regular fa-copy"></i> Copy</button></details>` : ""}
        </div>` : ""}
      </div>` }));
    if (!items.length) return "";
    items.sort((x, y) => String(x.at || "").localeCompare(String(y.at || "")));
    return `<div class="or-thread">${items.map((i) => i.html).join("")}</div>`;
  }

  /* Only the next message to send is shown; the rest wait their turn. */
  function renderComposer(ct) {
    const seq = ct.sequence;
    const genKey = `gen-${ct.id}`;
    const canWrite = !["bounced", "opted_out"].includes(ct.status);
    if (!seq) {
      if (!["new", "active"].includes(ct.status) || (ct.replies || []).length) return "";
      return `<div class="or-composer or-composer-empty">
        <label class="or-field"><span><strong>How should HollaBuddy write it?</strong> <span class="or-muted">Tone, what to mention, what to ask for. Leave empty for a standard first email.</span></span>
          <textarea class="form-input" rows="2" data-instruction="${esc(ct.id)}" maxlength="500" placeholder="e.g. Keep it under 80 words, mention my Kafka migration at Strive, ask for a 15-minute call"></textarea></label>
        <div class="or-row-actions">
          <button type="button" class="btn btn-primary btn-sm" data-action="generate" data-contact="${esc(ct.id)}" data-busy-key="${esc(genKey)}" ${canWrite ? "" : "disabled"}>
            <i class="fa-solid fa-wand-magic-sparkles"></i> Write it</button>
          <span class="or-small or-muted">You can edit everything it writes. Or write your own email and set "Contacted on" above.</span>
        </div></div>`;
    }
    if (!["new", "active"].includes(ct.status)) return "";
    const order = (s) => (s.channel === "email" ? s.step * 2 : 1);
    const drafts = seq.steps.filter((s) => s.status === "draft").sort((x, y) => order(x) - order(y));
    if (!drafts.length) return "";
    const preferLi = !ct.email;
    const chosen = drafts.find((s) => s.id === state.composer[ct.id])
      || (preferLi ? drafts.find((s) => s.channel === "linkedin") : null) || drafts[0];
    // One switch: between the LinkedIn note and the next email.
    const other = chosen.channel === "linkedin"
      ? drafts.find((s) => s.channel === "email")
      : drafts.find((s) => s.channel === "linkedin");
    const others = other ? [other] : [];
    const review = (seq.review && (seq.review.findings || []).length) ? renderReview(seq) : "";
    return `<div class="or-composer">
      <div class="or-composer-head"><span><strong>Next:</strong> ${esc(stepLabel(chosen))} <span class="or-muted">· ${esc(dueLabel(chosen))}</span></span>
        ${others.map((o) => `<button type="button" class="or-link-btn" data-action="pick-draft" data-contact="${esc(ct.id)}" data-step="${esc(o.id)}">${o.channel === "linkedin" ? '<i class="fa-brands fa-linkedin"></i> LinkedIn note instead' : `<i class="fa-regular fa-envelope"></i> ${esc(stepLabel(o))} instead`}</button>`).join("")}</div>
      ${review}
      <div class="or-small or-muted"><i class="fa-solid fa-pen"></i> Click into the text to edit it yourself, then Save edits.</div>
      ${renderStep(ct, chosen)}
      <div class="or-rewrite">
        <input class="form-input" data-instruction="${esc(ct.id)}" maxlength="500"
          placeholder="Or tell HollaBuddy what to change: shorter, warmer, mention X, different ask..." aria-label="What to change">
        <button type="button" class="btn btn-secondary btn-sm" data-action="generate" data-contact="${esc(ct.id)}" data-step="${esc(chosen.id)}" data-busy-key="gen-${esc(ct.id)}">
          <i class="fa-solid fa-wand-magic-sparkles"></i> Rewrite</button>
      </div>
      ${seq.instruction ? `<div class="or-small or-muted">Last instruction: “${esc(seq.instruction)}”</div>` : ""}
    </div>`;
  }

  function renderReplyBox(ct) {
    const steps = (ct.sequence && ct.sequence.steps) || [];
    const reached = steps.some((s) => s.status === "sent") || ct.contacted_at || (ct.replies || []).length;
    if (!reached) return "";
    return `<div class="or-replybox">
      <textarea class="form-input" rows="2" placeholder="They replied? Paste it or say what they said in your own words." data-reply-input="${esc(ct.id)}"></textarea>
      <button type="button" class="btn btn-secondary btn-sm" data-action="log-reply" data-contact="${esc(ct.id)}" data-busy-key="reply-${esc(ct.id)}" title="Follow-ups stop and HollaBuddy suggests your answer"><i class="fa-solid fa-reply"></i> Log reply</button>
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
        ${!isLi ? `<input class="form-input or-subject" ${ids} data-field="subject" value="${esc(s.subject)}" placeholder="Subject" ${editable && s.step === 0 ? "" : "readonly"}>` : ""}
        <textarea class="form-input or-body" ${ids} data-field="body" rows="${isLi ? 3 : Math.min(22, Math.max(7, String(s.body || "").split(/\n/).length + Math.ceil(String(s.body || "").length / 95)))}" ${isLi ? 'maxlength="300"' : ""} ${editable ? "" : "readonly"}>${esc(s.body)}</textarea>
        ${isLi ? `<div class="or-small or-muted" data-counter="${esc(s.id)}">${(s.body || "").length}/300</div>` : ""}
        ${!isLi && s.signature ? `<pre class="or-signature">${esc(s.signature)}</pre>` : ""}
        <div class="or-step-actions">
          ${editable ? `<button type="button" class="btn btn-ghost-sm" data-action="save-step" ${ids} ${busy}><i class="fa-solid fa-floppy-disk"></i> Save edits</button>` : ""}
          ${isLi
            ? `<button type="button" class="btn btn-secondary btn-sm" data-action="copy-body" ${ids}><i class="fa-regular fa-copy"></i> Copy</button>
               ${ct.linkedin_url ? `<a class="btn btn-secondary btn-sm" href="${esc(ct.linkedin_url)}" target="_blank" rel="noopener noreferrer"><i class="fa-brands fa-linkedin"></i> Open profile</a>` : ""}`
            : `${ct.email && editable && state.mail && state.mail.configured && state.mail.smtp_status === "ok"
                  ? `<button type="button" class="btn btn-primary btn-sm" data-action="send-now" ${ids} ${busy}><i class="fa-solid fa-paper-plane"></i> Send now</button>` : ""}
               <button type="button" class="btn btn-secondary btn-sm" data-action="copy-email" ${ids}><i class="fa-regular fa-copy"></i> Copy</button>
               ${ct.email && editable && s.step === 0 ? `<button type="button" class="btn btn-secondary btn-sm" data-action="gmail" ${ids} title="Opens a Gmail draft with this email filled in"><i class="fa-brands fa-google"></i> Open in Gmail</button>` : ""}
               ${ct.email && editable && s.step > 0 ? `<a class="btn btn-secondary btn-sm" href="https://mail.google.com/mail/#search/${encodeURIComponent(`to:${ct.email}`)}" target="_blank" rel="noopener noreferrer" title="Open your first email in Gmail, click Reply, and paste this follow-up so it stays in the same thread"><i class="fa-brands fa-google"></i> Reply in Gmail thread</a>` : ""}
               ${ct.email && editable ? `<button type="button" class="btn btn-ghost-sm" data-action="mailto" ${ids}><i class="fa-solid fa-envelope-open-text"></i> Email app</button>` : ""}`}
          ${editable ? `<button type="button" class="btn btn-primary btn-sm" data-action="mark-sent" ${ids} ${busy}><i class="fa-solid fa-check"></i> I sent it</button>
            <button type="button" class="btn btn-ghost-sm" data-action="skip" ${ids} ${busy}>Skip</button>`
            : ""}
        </div>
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

  async function saveEmail(contactId, email, status) {
    const data = await api(`${campaignPath()}/contacts/${contactId}`, {
      method: "PATCH", body: { email, email_status: email ? status : "unknown" },
    });
    applyResponse(data);
    toast(email ? "Email saved." : "Email cleared.", "success");
  }

  async function showGuesses(box, body, onPick) {
    if (!box) return;
    if (body.full_name !== undefined && !body.full_name) throw new Error("Enter the person's name first.");
    box.innerHTML = `<span class="or-muted"><i class="fa-solid fa-spinner fa-spin"></i> Working out their email…</span>`;
    const data = await api(`${campaignPath()}/email-guess`, { method: "POST", body });
    if (data.needs_domain) {
      box.innerHTML = `<span class="or-muted">Add the company's email domain under "Who to contact" first (e.g. northwind.com).</span>`;
      document.querySelector("[data-action='company-domain']")?.focus();
      return;
    }
    if (!data.candidates.length) {
      box.innerHTML = `<span class="or-muted">Couldn't build an address from that name.</span>`;
      return;
    }
    const mx = data.mx === false ? `<div class="or-hint or-hint-warn">${esc(data.domain)} doesn't seem to receive email. Check the domain.</div>` : "";
    box.innerHTML = `${mx}<div class="or-small or-muted">Pick one. ${data.known_pattern ? "The first follows a format confirmed at this company." : "Unconfirmed formats: send to one person first and watch for a bounce."}</div>
      <div class="or-guess-list">${data.candidates.map((g, i) => `
        <button type="button" class="or-guess" data-pick="${i}" title="${esc(g.why)}">${esc(g.email)}<span>${esc(g.why)}</span></button>`).join("")}</div>`;
    box.querySelectorAll("[data-pick]").forEach((b) => b.addEventListener("click", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const g = data.candidates[Number(b.dataset.pick)];
      box.innerHTML = "";
      Promise.resolve(onPick(g.email)).catch((err) => toast(err.message, "error"));
    }));
  }

  async function onClick(e) {
    const el = e.target.closest("[data-action]");
    if (!el || !$("tab-outreach").contains(el)) return;
    const action = el.dataset.action;
    const contactId = el.dataset.contact;
    const stepId = el.dataset.step;
    if (["campaign-status", "applied-at", "contact-persona", "import-csv", "company-domain", "contacted-at"].includes(action)) return; // change events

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
          // Rewriting: keep the user's own edits as the starting point.
          if (stepId) await saveStepIfChanged(contactId, stepId);
          el.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> ${stepId ? "Rewriting…" : "Writing and reviewing…"}`;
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
      case "check-inbox":
        return run("inbox", async () => checkInbox(true));
      case "mail-remove":
        if (!confirm("Disconnect this email account? Sent emails stay sent.")) return;
        return run("mail-remove", async () => {
          state.mail = (await api("/mail", { method: "POST", body: { remove: true } })).mail;
          renderMail();
          if (state.current) render();
        });
      case "research":
        return run("research", async () => {
          el.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Reading their site…`;
          const data = await api(`${campaignPath()}/research`, { method: "POST", body: {} });
          applyResponse(data);
          const n = (data.campaign.context.hooks || []).length;
          toast(data.research.error || (n ? `Found ${n} fact${n === 1 ? "" : "s"}. Rewrite messages to use them.` : "Nothing specific found."), n ? "success" : "info");
        });
      case "gmail": {
        const { ct, s } = findStep(contactId, stepId);
        const v = readStepInputs(contactId, stepId);
        const url = `https://mail.google.com/mail/?view=cm&fs=1&to=${encodeURIComponent(ct.email)}&su=${encodeURIComponent(v.subject ?? s.subject)}&body=${encodeURIComponent(fullBody({ ...s, body: v.body ?? s.body }))}`;
        window.open(url, "_blank", "noopener");
        toast("Send it in Gmail, then click \"I sent it\" here.", "info");
        return;
      }
      case "send-now":
        return run(`step-${stepId}`, async () => {
          await saveStepIfChanged(contactId, stepId);
          const path = `${campaignPath()}/contacts/${contactId}/steps/${stepId}/send`;
          let data;
          try {
            data = await api(path, { method: "POST", body: {} });
          } catch (err) {
            if (!/isn't verified/.test(err.message) || !confirm(err.message)) throw err;
            data = await api(path, { method: "POST", body: { confirm_unverified: true } });
          }
          applyResponse(data);
          loadMail();
          toast(`Sent to ${data.sent_to}. Follow-ups are scheduled.`, "success");
        });
      case "generate-all":
        return run("generate-all", async () => {
          el.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Writing and reviewing…`;
          const data = await api(`${campaignPath()}/generate-all`, { method: "POST", body: {} });
          (data.campaign.contacts || []).forEach((x) => { if (x.sequence) state.openContacts.add(x.id); });
          applyResponse(data);
          toast(`Wrote messages for ${data.written} ${data.written === 1 ? "person" : "people"}.`, "success");
          (data.skipped || []).forEach((m) => toast(m, "warning"));
        });
      case "guess-form-email": {
        e.preventDefault();
        const form = $("or-add-form");
        const name = form.elements.full_name.value.trim();
        return run("guess-form", async () => showGuesses($("or-form-guesses"), { full_name: name }, (email) => {
          form.elements.email.value = email;
          form.elements.email_status.value = "guessed";
        }));
      }
      case "guess-contact-email":
        return run(`guess-${contactId}`, async () => showGuesses($(`or-guesses-${contactId}`), { contact_id: contactId },
          (email) => saveEmail(contactId, email, "guessed")));
      case "use-guess":
        return run(`email-${contactId}`, async () => saveEmail(contactId, el.dataset.email, "guessed"));
      case "save-email": {
        const email = document.querySelector(`[data-email-input="${CSS.escape(contactId)}"]`).value.trim();
        const status = document.querySelector(`[data-email-status="${CSS.escape(contactId)}"]`).value;
        return run(`email-${contactId}`, async () => saveEmail(contactId, email, status));
      }
      case "pick-draft":
        state.composer[contactId] = stepId;
        return render();
      case "toggle-details": {
        const det = el.closest("details");
        if (det && det.open) state.openDetails.delete(contactId); else state.openDetails.add(contactId);
        return undefined;
      }
      case "followup":
        return run(`fu-${contactId}`, async () => {
          applyResponse(await api(`${campaignPath()}/contacts/${contactId}/followup`, { method: "POST", body: { action: el.dataset.fu, days: 2 } }));
          toast({ done: "Logged. The next reminder is scheduled.", snooze: "Snoozed for 2 days.", stop: "No more reminders for this person.", resume: "Reminders are back on." }[el.dataset.fu], "success");
        });
      case "due-followup":
        return run(`fu-${contactId}`, async () => {
          const data = await api(`/campaigns/${encodeURIComponent(el.dataset.key)}/contacts/${contactId}/followup`, { method: "POST", body: { action: el.dataset.fu, days: 2 } });
          if (state.current && state.current.job_key === el.dataset.key) applyResponse(data); else { upsertSummary(data.summary); loadDue(); }
          toast(el.dataset.fu === "done" ? "Logged. The next reminder is scheduled." : "Snoozed for 2 days.", "success");
        });
      case "save-notes":
        return run(`notes-${contactId}`, async () => {
          const box = document.querySelector(`[data-notes-input="${CSS.escape(contactId)}"]`);
          applyResponse(await api(`${campaignPath()}/contacts/${contactId}`, { method: "PATCH", body: { notes: box ? box.value : "" } }));
          toast("Context saved. It's used the next time messages are written.", "success");
        });
      case "toggle-tag":
        return saveTags(contactId, (tags) => tags.includes(el.dataset.tag) ? tags.filter((t) => t !== el.dataset.tag) : [...tags, el.dataset.tag]);
      case "paste-list":
        return run("paste-list", async () => {
          const lines = ($("or-paste-list").value || "").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
          if (!lines.length) throw new Error("Paste at least one line: Name, Title, email");
          const verified = $("or-paste-verified").checked;
          const q = (v) => `"${String(v || "").replace(/"/g, '""')}"`;
          const rows = lines.map((line) => {
            const emailMatch = line.match(/[^\s,;<>]+@[^\s,;<>]+\.[A-Za-z]{2,}/);
            const email = emailMatch ? emailMatch[0] : "";
            const rest = line.replace(email, "").split(/[,;\t|]/).map((x) => x.trim()).filter(Boolean);
            return [rest[0] || "", rest.slice(1).join(", "), email, email ? (verified ? "Verified" : "Guessed") : ""].map(q).join(",");
          });
          const csv = "Name,Title,Email,Email Status\n" + rows.join("\n");
          const data = await api(`${campaignPath()}/contacts/import`, { method: "POST", body: { csv } });
          applyResponse(data);
          toast(`Added ${data.added} ${data.added === 1 ? "person" : "people"}.`, data.added ? "success" : "warning");
          (data.skipped || []).slice(0, 4).forEach((m) => toast(m, "warning"));
        });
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
    if (action === "company-domain") {
      return run("domain", async () => {
        applyResponse(await api(campaignPath(), { method: "PATCH", body: { company_domain: el.value.trim() } }));
        toast("Domain saved.", "success");
      });
    }
    if (action === "contacted-at") {
      return run(`contacted-${el.dataset.contact}`, async () => {
        applyResponse(await api(`${campaignPath()}/contacts/${el.dataset.contact}`, { method: "PATCH", body: { contacted_at: el.value } }));
        toast("Saved. Follow-up reminders count from that day.", "success");
      });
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

  async function saveTags(contactId, change) {
    const ct = (state.current.contacts || []).find((x) => x.id === contactId);
    if (!ct) return;
    const tags = change([...(ct.tags || [])]);
    await run(`tags-${contactId}`, async () => {
      applyResponse(await api(`${campaignPath()}/contacts/${contactId}`, { method: "PATCH", body: { tags } }));
      loadStats();
    });
  }

  function onKeydown(e) {
    const el = e.target;
    if (e.key === "Enter" && el.matches && el.matches(".or-rewrite input[data-instruction]")) {
      e.preventDefault();
      el.parentElement.querySelector("button[data-action='generate']")?.click();
      return;
    }
    if (e.key === "Enter" && el.dataset && el.dataset.tagInput) {
      e.preventDefault();
      const v = el.value.trim();
      if (v) saveTags(el.dataset.tagInput, (tags) => [...tags, v]);
    }
  }

  function onInput(e) {
    const el = e.target;
    if (el.matches && el.matches("textarea[data-field='body'][maxlength='300']")) {
      const counter = document.querySelector(`[data-counter="${CSS.escape(el.dataset.step)}"]`);
      if (counter) counter.textContent = `${el.value.length}/300`;
    }
  }

  async function onSubmit(e) {
    if (e.target.id === "or-mail-form") {
      e.preventDefault();
      const body = Object.fromEntries(new FormData(e.target).entries());
      return run("mail-save", async () => {
        const data = await api("/mail", { method: "POST", body });
        state.mail = data.mail;
        renderMail();
        if (state.current) render();
        const m = data.mail;
        toast(m.imap_status === "ok" ? (m.smtp_status === "ok" ? "Connected. You can send from here." : "Connected for replies. Send with Open in Gmail.") : m.imap_message, m.imap_status === "ok" ? "success" : "error");
      });
    }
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
    tab.addEventListener("keydown", onKeydown);
    tab.addEventListener("submit", onSubmit);
    $("or-start-btn")?.addEventListener("click", () => {
      const key = $("or-job-select").value;
      if (!key) return toast("Choose a job first.", "warning");
      openCampaign(key, { create: true });
    });
    // Due badge on load; history may still be loading, so fill the job picker again shortly.
    loadDue();
    setTimeout(populateJobSelect, 2500);
    // Keep the tab badge current while the app stays open.
    setInterval(() => { if (document.visibilityState === "visible") loadDue(); }, 10 * 60 * 1000);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") loadDue(); });
  });
})();
