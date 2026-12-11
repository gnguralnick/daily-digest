"use strict";

// All fetches are relative so the app works behind the /service/daily-digest/ proxy.

// ---------- Status / landing page: kick off generation and poll ----------
function initStatusPage() {
  const genBtn = document.getElementById("generate");
  if (!genBtn) return false; // not the status page

  const stage = document.getElementById("stage");
  const stageText = document.getElementById("stage-text");
  const err = document.getElementById("err");

  const STAGE_LABEL = {
    fetching: "Reading your inbox",
    pull_requests: "Reading your pull requests",
    processing: "Summarizing each email",
  };

  function showStage(s) {
    genBtn.style.display = "none";
    stage.style.display = "flex";
    const label = STAGE_LABEL[s.stage] || "Working";
    stageText.textContent =
      s.total > 0 ? `${label}… ${s.done}/${s.total}` : `${label}…`;
  }

  async function poll() {
    try {
      const res = await fetch("api/status");
      const s = await res.json();
      if (s.state === "ready") { location.reload(); return; }
      if (s.state === "error") {
        stage.style.display = "none";
        genBtn.style.display = "";
        genBtn.disabled = false;
        err.style.display = "block";
        err.textContent = s.error || "Something went wrong. Try again.";
        return;
      }
      if (s.state === "generating") showStage(s);
      setTimeout(poll, 900);
    } catch (e) {
      setTimeout(poll, 1500);
    }
  }

  async function start() {
    genBtn.disabled = true;
    err.style.display = "none";
    stage.style.display = "flex";
    stageText.textContent = "Starting…";
    try {
      await fetch("api/generate", { method: "POST" });
    } catch (e) { /* the poll loop surfaces any error */ }
    poll();
  }

  genBtn.addEventListener("click", start);
  if (document.body.dataset.generating === "true") poll();
  return true;
}

// ---------- Digest page: per-email triage + dismiss, filters, view original ----------
function initDigestPage() {
  const progressLine = document.getElementById("progress-line");
  if (!progressLine) return false; // not the digest page

  const caughtUp = document.getElementById("caught-up");
  const stack = document.querySelector(".stack");
  const secnav = document.querySelector(".secnav");
  const finalizeRow = document.getElementById("finalize-row");
  const finalizeBtn = document.getElementById("finalize-all");
  const undoTray = document.getElementById("undo-tray");

  // Human-readable destination names, for the undo toast.
  const DEST_LABEL = { keep: "kept in inbox", archive: "Archive", trash: "Trash", receipts: "Receipts" };

  async function postJSON(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error("request failed");
    return res.json();
  }

  // Read a card's chosen destination (falling back to Archive, the default).
  function decisionOf(card) {
    const sel = card.querySelector(".triage button[aria-pressed='true']");
    return sel ? sel.dataset.decision : "archive";
  }

  // A card maps to one or more Gmail message ids. An ordinary email card is one
  // id (data-id); a PR card folds several (data-ids), and triage applies to all.
  function messageIdsOf(card) {
    if (card.dataset.ids) return card.dataset.ids.split(",").filter(Boolean);
    return card.dataset.id ? [card.dataset.id] : [];
  }

  // How many emails a set of cards stands for (a folded line holds several).
  function emailCount(cards) {
    return Array.from(cards).reduce((n, card) => n + messageIdsOf(card).length, 0);
  }

  // Keep the section bar and the boxes honest as cards leave (dismiss, finalize,
  // hide sender) or come back (undo): per-section email counts, and any box,
  // group, or section left with nothing to triage hides. The Events section
  // stays while it lists events, even once the emails they came from are gone.
  function updateSectionHeads() {
    if (!stack) return;
    stack.querySelectorAll(".nl, .grp").forEach((box) => {
      if (box.id === "hidden-stack") return;
      const cards = box.querySelectorAll(".card");
      box.hidden = cards.length === 0;
      // A group heading counts its emails, as the section bar does; a
      // newsletter counts its issues, shown only while there are two or more.
      const groupCount = box.querySelector("[data-group-count]");
      if (groupCount) groupCount.textContent = String(emailCount(cards));
      const issueCount = box.querySelector("[data-issue-count]");
      if (issueCount) {
        issueCount.textContent = `${cards.length} issues`;
        issueCount.hidden = cards.length < 2;
      }
    });
    stack.querySelectorAll(".dsec").forEach((sec) => {
      const n = emailCount(sec.querySelectorAll(".card"));
      const keep = n > 0 || (sec.dataset.section === "events" && sec.querySelector(".day"));
      sec.classList.toggle("hidden", !keep);
      const badge = secnav && secnav.querySelector(`[data-count-for="${sec.dataset.section}"]`);
      if (badge) {
        badge.textContent = String(n);
        badge.closest("a").classList.toggle("empty", n === 0);
      }
    });
  }

  // updateProgress is the single authority for the remaining-count UI: it drives
  // the "to go" line, the finalize row, and the empty/all-caught-up state, so
  // any add (undo restore) or removal (dismiss, finalize) just calls it.
  function updateProgress() {
    const left = emailCount(stack.querySelectorAll(".card"));
    const done = left === 0;
    progressLine.textContent = left ? `${left} to go` : "";
    stack.style.display = done ? "none" : "";
    if (secnav) secnav.style.display = done ? "none" : "";
    if (caughtUp) caughtUp.hidden = !done;
    if (finalizeRow) finalizeRow.style.display = done ? "none" : "";
    if (finalizeBtn && !finalizeBtn.disabled) finalizeBtn.textContent = `Finalize all ${left} remaining`;
    updateHiddenGroup();
    updateSectionHeads();
  }

  // Dismiss commits the Gmail change immediately, then removes the card but keeps
  // it (and its position) in memory behind a 5-second undo toast. If undo fires,
  // the Gmail change is reversed and the card slides back into place.
  function dismissWithUndo(card, messageIds, decision) {
    const anchor = card.nextElementSibling; // where to slot the card back on undo
    const parent = card.parentNode;
    card.classList.add("dismissing");
    setTimeout(() => {
      card.remove();
      updateProgress();
      showUndoToast(card, anchor, parent, messageIds, decision);
    }, 260);
  }

  function showUndoToast(card, anchor, parent, messageIds, decision) {
    if (!undoTray) return;
    const toast = document.createElement("div");
    toast.className = "undo-toast";
    toast.innerHTML = `<span class="undo-msg">Moved to <b></b>.</span><button class="undo-btn">Undo</button>`;
    toast.querySelector("b").textContent = DEST_LABEL[decision] || decision;
    undoTray.appendChild(toast);

    const timer = setTimeout(() => toast.remove(), 5000);
    toast.querySelector(".undo-btn").addEventListener("click", async () => {
      clearTimeout(timer);
      const ub = toast.querySelector(".undo-btn");
      ub.disabled = true;
      ub.textContent = "Undoing…";
      try {
        await postJSON("api/undo", { message_ids: messageIds, decision });
      } catch (e) {
        ub.disabled = false;
        ub.textContent = "Undo";
        return;
      }
      // Restore the card at its original spot (append if its old neighbour is gone).
      if (anchor && anchor.parentNode === parent) parent.insertBefore(card, anchor);
      else parent.appendChild(card);
      card.classList.remove("dismissing");
      const d = card.querySelector(".dismiss");
      if (d) { d.disabled = false; d.innerHTML = d.dataset.label || "Dismiss &#8594;"; }
      toast.remove();
      updateProgress();
    });
  }

  // Triage is a per-card radio: exactly one destination selected. The buttons sit
  // inside a line's summary, so a press must not also open or close the line.
  document.querySelectorAll(".triage").forEach((group) => {
    group.addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      e.preventDefault();
      e.stopPropagation();
      group.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", "false"));
      btn.setAttribute("aria-pressed", "true");
    });
  });

  // Dismiss: apply this one email's selected destination to Gmail, then remove
  // it behind a 5-second undo toast.
  document.querySelectorAll(".dismiss").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.preventDefault(); // inside a line's summary: don't toggle the line
      e.stopPropagation();
      const card = btn.closest(".card");
      const decision = decisionOf(card);
      const ids = messageIdsOf(card);
      btn.dataset.label = btn.dataset.label || btn.innerHTML;
      btn.disabled = true;
      btn.textContent = "…";
      try {
        await postJSON("api/act", { message_ids: ids, decision });
      } catch (e) {
        btn.disabled = false;
        btn.textContent = "Retry";
        return;
      }
      dismissWithUndo(card, ids, decision);
    });
  });

  // Finalize all: apply every remaining card's chosen destination. The server
  // runs the batch on a background thread; the client starts it, then polls for
  // progress and drops each card as its Gmail change lands. Because the work is
  // off-request and only short status polls cross the wire, a slow inbox no
  // longer risks an intermediary timing out the one long request.
  const finalizeError = document.getElementById("finalize-error");
  function showFinalizeError(msg) {
    if (!finalizeError) return;
    finalizeError.textContent = msg;
    finalizeError.hidden = !msg;
  }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const FINALIZE_POLL_MS = 700;
  const FINALIZE_MAX_POLLS = 600; // ~7 min ceiling; the loop exits as soon as the run reports done

  // Poll finalize progress, removing each card as the server confirms it landed
  // and updating the button's "Filing… done/total" label. Returns the final
  // status object once the run is done, or null if it never settled in time.
  async function pollFinalizeProgress(cardById, submitted) {
    for (let i = 0; i < FINALIZE_MAX_POLLS; i++) {
      let status;
      try {
        const res = await fetch("api/act-all/status");
        if (!res.ok) throw new Error("request failed");
        status = await res.json();
      } catch (e) {
        await sleep(FINALIZE_POLL_MS); // transient; keep polling within the ceiling
        continue;
      }
      // A folded line stands for several emails: drop each one from the line as
      // it lands, and the line itself only once all of them have, so an email
      // that failed stays on the page to retry rather than vanishing with its line.
      (status.results || []).forEach((r) => {
        if (!r.ok || !submitted.has(r.message_id)) return;
        const card = cardById.get(r.message_id);
        if (!card) return;
        const left = messageIdsOf(card).filter((id) => id !== r.message_id);
        card.dataset.ids = left.join(",");
        if (!left.length) card.remove();
      });
      const total = status.total || submitted.size;
      finalizeBtn.textContent = `Filing… ${status.done}/${total}`;
      if (status.state === "done") return status;
      // "idle" means no run is in flight -- the server restarted and lost the
      // in-memory run. Stop rather than spin for the whole ceiling; a refresh
      // shows the true state (handled emails don't come back).
      if (status.state === "idle") return null;
      await sleep(FINALIZE_POLL_MS);
    }
    return null;
  }

  if (finalizeBtn) {
    finalizeBtn.addEventListener("click", async () => {
      const cards = Array.from(stack.querySelectorAll(".card"));
      if (!cards.length) return;
      showFinalizeError("");
      finalizeBtn.disabled = true;
      finalizeBtn.textContent = "Finalizing…";
      // Expand each card into one item per Gmail id (a PR card folds several),
      // mapping every id back to its card so the poll can drop the card when any
      // of its emails lands. Same decision applies to all of a card's emails.
      const items = [];
      const cardById = new Map();
      cards.forEach((card) => {
        const decision = decisionOf(card);
        messageIdsOf(card).forEach((id) => {
          items.push({ message_id: id, decision });
          cardById.set(id, card);
        });
      });
      const submitted = new Set(items.map((it) => it.message_id));

      // Kick off the run. If the POST itself fails, the run may still have started
      // server-side (the response was lost, not the request) -- so check the run
      // state before giving up. A run that's "running" OR already "done" is real
      // (the poll reconciles it by submitted id); only a fresh "idle" means the
      // request never landed. Reconciling by id makes accepting "done" safe even
      // against a stale prior run -- non-matching results simply clear no cards.
      let accepted = false;
      try {
        await postJSON("api/act-all", { items });
        accepted = true;
      } catch (e) {
        try {
          const res = await fetch("api/act-all/status");
          const st = res.ok ? await res.json() : null;
          accepted = !!st && (st.state === "running" || st.state === "done");
        } catch (e2) {
          accepted = false;
        }
      }
      if (!accepted) {
        finalizeBtn.disabled = false;
        showFinalizeError("Couldn't reach the server. Nothing was sent — try again.");
        updateProgress();
        return;
      }

      const status = await pollFinalizeProgress(cardById, submitted);
      finalizeBtn.disabled = false;
      // Counted in emails, not lines: a folded line may have filed only some of its own.
      const left = emailCount(cards.filter((card) => card.isConnected));
      const filed = submitted.size - left;
      if (!status) {
        showFinalizeError(
          left
            ? `Filed ${filed} so far. ${left} still pending — refresh to confirm, then retry any that remain.`
            : ""
        );
      } else if (left === 0) {
        showFinalizeError(""); // every card landed
      } else {
        const firstFail = (status.results || []).find((r) => submitted.has(r.message_id) && !r.ok);
        const detail = firstFail && firstFail.error ? ` (${firstFail.error})` : "";
        showFinalizeError(
          filed > 0
            ? `Filed ${filed}, but ${left} couldn't be sent${detail}. They're still here — try again.`
            : `None could be sent${detail}. Nothing was changed — try again.`
        );
      }
      updateProgress();
    });
  }

  // Save-for-later: articles ("Read later") and events ("Save event") both save
  // to the same persistent store, tagged by kind, and toggle on re-click.
  function bindSaveButtons(selector, kind, listName) {
    document.querySelectorAll(selector).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const url = btn.dataset.url;
        const on = btn.getAttribute("aria-pressed") === "true";
        btn.setAttribute("aria-pressed", on ? "false" : "true");
        btn.disabled = true;
        const endpoint = on ? "api/reading-list/remove" : "api/reading-list/add";
        // A "read later" on an email whose body IS the article carries its message
        // id, so the server can attach the email's own HTML as the saved content.
        const item = { url, kind, title: btn.dataset.title || url, source: btn.dataset.source || "", subtitle: btn.dataset.subtitle || "" };
        // Every save names the email it came from, so the server can record its
        // sender; a "self article" also asks for the email's own HTML as content.
        if (btn.dataset.messageId) item.message_id = btn.dataset.messageId;
        if (btn.dataset.selfArticle === "1") item.self_article = true;
        const payload = on ? { url, kind } : { items: [item] };
        try {
          const res = await postJSON(endpoint, payload);
          // The server may store a different address than the button's (a resolved
          // tracking link, or an emailed essay's web page); remember it so a second
          // click removes the item that was actually saved.
          if (!on && res.urls && res.urls[0]) btn.dataset.url = res.urls[0];
          if (window[listName]) window[listName].reload();
        } catch (e) {
          btn.setAttribute("aria-pressed", on ? "true" : "false"); // revert on failure
        }
        btn.disabled = false;
      });
    });
  }
  bindSaveButtons(".readlater", "article", "readingList");
  bindSaveButtons(".save-event", "event", "eventList");

  // Reply / Forward: a compose box over the page that sends from the inbox the
  // email landed in, with the original quoted beneath the reader's text.
  const composeModal = document.getElementById("compose-modal");
  const composeForm = document.getElementById("compose-form");
  const composeTitle = document.getElementById("compose-title");
  const composeTo = document.getElementById("compose-to");
  const composeSubject = document.getElementById("compose-subject");
  const composeBody = document.getElementById("compose-body");
  const composeNote = document.getElementById("compose-note");
  const composeError = document.getElementById("compose-error");
  const composeSend = document.getElementById("compose-send");
  let composing = null; // { messageId, mode }

  function prefixed(subject, prefix) {
    return subject.toLowerCase().startsWith(prefix.toLowerCase()) ? subject : `${prefix} ${subject}`;
  }
  function showComposeError(msg) {
    composeError.textContent = msg;
    composeError.hidden = !msg;
  }
  function closeCompose() {
    composeModal.classList.remove("show");
    composing = null;
  }
  function openCompose(btn) {
    const mode = btn.dataset.mode;
    // A folded line holds several emails, so each button names its own.
    composing = { messageId: btn.dataset.messageId, mode };
    const subject = btn.dataset.subject || "";
    composeTitle.textContent = mode === "reply" ? "Reply" : "Forward";
    composeTo.value = mode === "reply" ? (btn.dataset.to || "") : "";
    composeSubject.value = mode === "reply" ? prefixed(subject, "Re:") : prefixed(subject, "Fwd:");
    composeBody.value = "";
    composeNote.textContent = mode === "reply"
      ? "The original email is quoted below your reply."
      : "The original email is included below your message (attachments aren't).";
    showComposeError("");
    composeSend.disabled = false;
    composeSend.textContent = "Send";
    composeModal.classList.add("show");
    (mode === "reply" ? composeBody : composeTo).focus();
  }
  if (composeModal) {
    document.querySelectorAll(".compose-btn").forEach((btn) => btn.addEventListener("click", () => openCompose(btn)));
    document.getElementById("compose-close").addEventListener("click", closeCompose);
    document.getElementById("compose-cancel").addEventListener("click", closeCompose);
    composeModal.addEventListener("click", (e) => { if (e.target === composeModal) closeCompose(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && composing) closeCompose(); });
    composeForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!composing) return;
      if (!composeTo.value.trim()) { showComposeError("Add at least one recipient."); return; }
      const sent = composing;
      composeSend.disabled = true;
      composeSend.textContent = "Sending…";
      showComposeError("");
      let data = null;
      try {
        const res = await fetch("api/send", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message_id: sent.messageId, mode: sent.mode,
            to: composeTo.value, subject: composeSubject.value, body: composeBody.value,
          }),
        });
        data = await res.json();
      } catch (err) {
        data = { ok: false, error: "Couldn't reach the server. Nothing was sent." };
      }
      if (!data || !data.ok) {
        composeSend.disabled = false;
        composeSend.textContent = "Send";
        showComposeError((data && data.error) || "Sending failed. Nothing was sent.");
        return;
      }
      closeCompose();
      showNotice(sent.mode === "reply" ? "Reply sent." : "Forwarded.");
    });
  }

  // A plain, self-dismissing note in the undo tray, optionally with one action.
  function showNotice(text, actionLabel, onAction) {
    if (!undoTray) return;
    const toast = document.createElement("div");
    toast.className = "undo-toast";
    toast.innerHTML = `<span class="undo-msg"></span>`;
    toast.querySelector(".undo-msg").textContent = text;
    const timer = setTimeout(() => toast.remove(), 5000);
    if (actionLabel) {
      const b = document.createElement("button");
      b.className = "undo-btn";
      b.textContent = actionLabel;
      b.addEventListener("click", () => { clearTimeout(timer); b.disabled = true; onAction(); });
      toast.appendChild(b);
    }
    undoTray.appendChild(toast);
  }

  // Hide sender: every card from that address (and, server-side, every future
  // one) collapses into the "Hidden senders" group at the bottom. Unhide puts
  // them back in the main list, in their normal order, via a reload.
  const hiddenGroup = document.getElementById("hidden-group");
  const hiddenStack = document.getElementById("hidden-stack");
  const hiddenCount = document.getElementById("hidden-count");
  function updateHiddenGroup() {
    if (!hiddenGroup) return;
    const n = emailCount(hiddenStack.querySelectorAll(".card"));
    hiddenCount.textContent = String(n);
    hiddenGroup.hidden = n === 0;
    const navCount = document.getElementById("hidden-nav-count");
    if (navCount) navCount.textContent = String(n);
  }
  async function unhideSender(email) {
    try {
      await postJSON("api/senders/unhide", { email });
    } catch (e) {
      showNotice("Couldn't unhide that sender. Try again.");
      return false;
    }
    location.reload();
    return true;
  }
  document.querySelectorAll(".sender-toggle").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const email = btn.dataset.email;
      btn.disabled = true;
      if (btn.dataset.action === "unhide") {
        if (!(await unhideSender(email))) btn.disabled = false;
        return;
      }
      try {
        await postJSON("api/senders/hide", { email, name: btn.dataset.name || "" });
      } catch (e) {
        btn.disabled = false;
        btn.textContent = "Failed — retry";
        return;
      }
      stack.querySelectorAll(`.card[data-hidden="0"]`).forEach((card) => {
        if (card.dataset.sender !== email || card.closest("#hidden-stack")) return;
        card.dataset.hidden = "1";
        const t = card.querySelector(".sender-toggle");
        if (t) {
          t.dataset.action = "unhide";
          t.textContent = "Unhide sender";
          t.title = "Show mail from this sender in the main list again";
          t.disabled = false;
        }
        hiddenStack.appendChild(card);
      });
      updateHiddenGroup();
      updateProgress();
      showNotice(`Mail from ${btn.dataset.name || email} now goes to Hidden senders.`, "Undo", () => unhideSender(email));
    });
  });

  // View original in a sandboxed modal
  const modal = document.getElementById("modal");
  const frame = document.getElementById("modal-frame");
  const title = document.getElementById("modal-title");
  function closeModal() { modal.classList.remove("show"); frame.src = "about:blank"; }
  document.getElementById("modal-close").addEventListener("click", closeModal);
  modal.addEventListener("click", (e) => { if (e.target === modal) closeModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
  document.querySelectorAll(".view-original").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.id;
      title.textContent = btn.dataset.title || "Original message";
      frame.src = `api/original/${id}`;
      modal.classList.add("show");
    });
  });

  // Regenerate (footer link, and the "all caught up" button)
  const regenError = document.getElementById("regen-error");
  function showRegenError(msg) {
    if (!regenError) return;
    regenError.textContent = msg;
    regenError.hidden = false;
  }
  async function regenerate(btn, busyText) {
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = busyText;
    if (regenError) regenError.hidden = true;
    try {
      await fetch("api/generate", { method: "POST" });
    } catch (e) { /* the poll loop below surfaces any error */ }
    // Poll until generation actually finishes rather than reloading blind: a
    // fast failure (e.g. expired Gmail credentials) would otherwise reload
    // straight back to the stale digest with no explanation.
    async function poll() {
      let s;
      try {
        const res = await fetch("api/status");
        s = await res.json();
      } catch (e) { setTimeout(poll, 1500); return; }
      if (s.state === "ready") { location.reload(); return; }
      if (s.state === "error") {
        btn.disabled = false;
        btn.textContent = original;
        showRegenError(s.error || "Something went wrong. Try again.");
        return;
      }
      setTimeout(poll, 900);
    }
    poll();
  }
  const regen = document.getElementById("regen");
  if (regen) regen.addEventListener("click", () => regenerate(regen, "Regenerating…"));
  const regenCaught = document.getElementById("regen-caught");
  if (regenCaught) regenCaught.addEventListener("click", () => regenerate(regenCaught, "Checking…"));

  updateProgress();
  return true;
}

// ---------- Saved lists: persistent, prunable backlogs (both pages) ----------
// One implementation drives two lists -- saved articles ("Reading list") and
// saved events -- distinguished by cfg.kind. Both read the same /api/reading-list
// store and filter to their own kind; each has its own floating widget + modal.
function initSavedList(cfg) {
  const openBtn = document.getElementById(cfg.openBtnId);
  const modal = document.getElementById(cfg.modalId);
  if (!openBtn || !modal) return;

  const body = document.getElementById(cfg.bodyId);
  const closeBtn = document.getElementById(cfg.closeId);
  const openAllBtn = document.getElementById(cfg.openAllId);
  const clearAllBtn = document.getElementById(cfg.clearAllId);
  const countEl = document.getElementById(cfg.countId);
  let currentItems = []; // latest loaded items, so "Open all" can read the URLs synchronously

  function esc(s) {
    return (s || "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function render(items) {
    if (countEl) countEl.textContent = String(items.length);
    openBtn.classList.toggle("empty", !items.length); // dims the count badge when nothing is saved
    if (openAllBtn) openAllBtn.hidden = !items.length;
    if (clearAllBtn) clearAllBtn.hidden = !items.length;
    if (!items.length) {
      body.innerHTML = `<div class="rl-empty">${cfg.emptyHtml}</div>`;
      return;
    }
    let html = "";
    let day = null;
    items.forEach((it) => {
      if (it.added_day !== day) { day = it.added_day; html += `<div class="rl-day">${esc(day)}</div>`; }
      const meta = it.subtitle || it.source; // events show when/location; articles show source
      html += `<div class="rl-item" data-url="${esc(it.url)}">
        <div class="rl-main">
          <div class="rl-title"><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a></div>
          ${meta ? `<div class="rl-src">${esc(meta)}</div>` : ""}
        </div>
        <button class="rl-remove" data-url="${esc(it.url)}">Remove</button>
      </div>`;
    });
    body.innerHTML = html;
    body.querySelectorAll(".rl-remove").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await fetch("api/reading-list/remove", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: btn.dataset.url, kind: cfg.kind }),
        });
        reload();
      });
    });
  }

  async function reload() {
    try {
      const res = await fetch("api/reading-list");
      const data = await res.json();
      currentItems = (data.items || []).filter((it) => (it.kind || "article") === cfg.kind);
      render(currentItems);
    } catch (e) { /* leave prior state */ }
  }

  function open() { reload(); modal.classList.add("show"); }
  function close() { modal.classList.remove("show"); }

  // Open all: launch every saved item in its own tab. Must run synchronously in
  // the click handler (no await first) or the browser blocks the pop-ups.
  if (openAllBtn) {
    openAllBtn.addEventListener("click", () => {
      currentItems.forEach((it) => window.open(it.url, "_blank", "noopener"));
    });
  }

  // Remove all: clear every saved item of this kind at once. Confirm first, since
  // it wipes the whole list and there's no undo.
  if (clearAllBtn) {
    clearAllBtn.addEventListener("click", async () => {
      if (!currentItems.length) return;
      if (!window.confirm(cfg.clearConfirm)) return;
      clearAllBtn.disabled = true;
      try {
        await fetch("api/reading-list/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: cfg.kind }),
        });
      } catch (e) { /* leave prior state; reload reflects the truth either way */ }
      clearAllBtn.disabled = false;
      reload();
    });
  }

  openBtn.addEventListener("click", open);
  closeBtn.addEventListener("click", close);
  modal.addEventListener("click", (e) => { if (e.target === modal) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });

  window[cfg.registryName] = { reload };
  reload(); // populate the count badge on load
}

initSavedList({
  kind: "article", registryName: "readingList",
  openBtnId: "open-readinglist", modalId: "rl-modal", bodyId: "rl-body",
  closeId: "rl-close", openAllId: "rl-openall", clearAllId: "rl-clearall", countId: "rl-count",
  emptyHtml: 'Nothing saved yet. Mark an article “Read later” to add it here.',
  clearConfirm: "Remove all saved articles from your reading list?",
});
initSavedList({
  kind: "event", registryName: "eventList",
  openBtnId: "open-eventlist", modalId: "ev-modal", bodyId: "ev-body",
  closeId: "ev-close", openAllId: "ev-openall", clearAllId: "ev-clearall", countId: "ev-count",
  emptyHtml: 'No events saved yet. Tap “Save event” on an event to add it here.',
  clearConfirm: "Remove all saved events?",
});
initStatusPage() || initDigestPage();
