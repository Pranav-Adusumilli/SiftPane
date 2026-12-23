(function () {
  "use strict";

  var IS_MAC = false;
  try {
    var _plat =
      (navigator.userAgentData && navigator.userAgentData.platform) ||
      navigator.platform ||
      navigator.userAgent ||
      "";
    IS_MAC = /mac/i.test(_plat);
  } catch (_e) {
    IS_MAC = false;
  }
  var SEARCH_SHORTCUT_LABEL = IS_MAC ? "⌘K" : "Ctrl+K";
  var APPROVE_SHORTCUT_LABEL = IS_MAC ? "⌘↵" : "Ctrl+Enter";

  var PRESETS = {
    project: {
      endpoint: "/webhooks/intake",
      source: "website_form",
      external_id: function () { return "lead_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Maya Lin",
      sender_email: "maya@example.invalid",
      subject: "A welcome process for new customers",
      body: "Hi, we want to send new customers a welcome email and collect their forms automatically. Our budget is $20k and we launch in 6 weeks. Can we book a call?",
    },
    bug: {
      endpoint: "/webhooks/intake",
      source: "support_portal",
      external_id: function () { return "inc_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Marcus Vance",
      sender_email: "marcus@example.invalid",
      subject: "URGENT: Customers can’t complete checkout",
      body: "Our checkout has been down since this morning. Every order gives an error and customers can’t pay. Can you help us fix this urgently?",
    },
    partnership: {
      endpoint: "/webhooks/intake",
      source: "email",
      external_id: function () { return "part_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Sophia Alverez",
      sender_email: "sophia@example.invalid",
      subject: "Hosting a workshop together",
      body: "Hello! We’d love to explore a partnership and host an online workshop for our customers together. Would you be interested?",
    },
    spam: {
      endpoint: "/webhooks/intake",
      source: "website_form",
      external_id: function () { return "spam_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Growth King",
      sender_email: "promo@example.invalid",
      subject: "Rank #1 on Google overnight + guaranteed crypto ROI",
      body: "I noticed your website is not ranking on Google! Buy 50,000 guaranteed backlinks and join our crypto trading bot for 400% returns. https://example.invalid/a https://example.invalid/b Click unsubscribe here.",
    },
    github: {
      endpoint: "/webhooks/github",
      source: "github_issue",
      external_id: function () { return "acme/core-api#" + Math.floor(100 + Math.random() * 899); },
      sender_name: "dev-alice",
      sender_email: "",
      subject: "Production crash: webhook worker returning HTTP 500 under load",
      body: "After upgrading to v2.4, production webhook deliveries return HTTP 500 and worker lease recovery logs traceback timeouts in EU-West. Urgent triage needed.",
    },
    email: {
      endpoint: "/webhooks/email",
      source: "inbound_email",
      external_id: function () { return "msg-" + Math.floor(10000 + Math.random() * 89999) + "@atlasops.io"; },
      sender_name: "Samira Khan",
      sender_email: "samira@example.invalid",
      subject: "Re: Automation Retainer & SLA Pricing",
      body: "Hi team, we want to kick off an AI workflow automation build next month. Budget is $30k and we'd like discovery call availability.\n\nOn Mon, May 4, 2026 at 09:00 AM SiftPane <hello@siftpane.dev> wrote:\n> Thanks for reaching out! Share your timeline when ready.",
    },
  };

  var INTENT_META = {
    client_project: { label: "Sales", cls: "badge-sales_lead" },
    support_bug: { label: "Bug", cls: "badge-bug_report" },
    other: { label: "Support", cls: "badge-support" },
    partnership: { label: "Partnership", cls: "badge-partnership" },
    spam: { label: "Spam", cls: "badge-spam" },
  };

  var SOURCE_LABELS = {
    gmail_imap: "Gmail",
    embed_widget: "Contact button",
    google_forms: "Google Forms",
    github_issue: "GitHub",
    inbound_email: "Email",
    email: "Email",
    support_portal: "Portal",
    website_form: "Form",
  };

  var state = {
    view: "inbox",
    statusFilter: "needs_approval",
    intentFilter: "",
    searchQuery: "",
    events: [],
    selectedEventId: null,
    selectedDetail: null,
    composerTab: "reply",
    draftReplyText: "",
    internalNoteText: "",
    originalAiReply: "",
    metrics: null,
    evalAccuracyLabel: "Not evaluated",
    detailGeneration: 0,
    listGeneration: 0,
    metricsGeneration: 0,
    cursors: [],
    nextCursor: null,
    pageFilter: null,
    streamOnline: false,
    streamFailures: 0,
    edits: new Map(),
    reviewing: false,
    rejection: null,
    kbDocs: [],
    activeKbFilename: null,
    lastSubmittedReq: null,
    searchTimer: null,
    sse: null,
    sseAbort: null,
    workspaceId: "default",
    workspaceApiKey: "",
    workspaceName: "Public Sandbox",
    formsTab: "widget",
    connectorsData: null,
    sandboxReadonly: false,
    openSample: false,
    pendingPollTimer: null,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function initials(name, email) {
    var src = (name || email || "?").trim();
    var parts = src.split(/\s+/);
    if (parts.length >= 2) {
      return (parts[0][0] + parts[1][0]).toUpperCase();
    }
    return src.slice(0, 2).toUpperCase();
  }

  function formatUsd(val) {
    var num = Number(val || 0);
    if (num === 0) return "$0.0000";
    if (num < 0.01) return "$" + num.toFixed(6);
    return "$" + num.toFixed(4);
  }

  function relativeTime(isoStr) {
    if (!isoStr) return "";
    var ts = Date.parse(isoStr);
    if (isNaN(ts)) return "";
    var diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diffSec < 60) return diffSec + "s ago";
    var min = Math.floor(diffSec / 60);
    if (min < 60) return min + "m ago";
    var hrs = Math.floor(min / 60);
    if (hrs < 24) return hrs + "h ago";
    var days = Math.floor(hrs / 24);
    return days + "d ago";
  }

  function intentBadgeHtml(intent) {
    if (!intent) return "";
    var info = INTENT_META[intent] || { label: intent, cls: "badge-neutral" };
    return '<span class="badge ' + info.cls + '">' + escapeHtml(info.label) + "</span>";
  }

  function priorityBadgeHtml(priority) {
    if (!priority) return "";
    if (priority === "high") {
      return '<span class="badge badge-priority-high"><span class="dot dot-red"></span>High priority</span>';
    }
    if (priority === "medium") {
      return '<span class="badge badge-priority-medium"><span class="dot dot-amber"></span>Medium</span>';
    }
    return '<span class="badge badge-priority-low"><span class="dot dot-gray"></span>Low</span>';
  }

  function sourceLabel(source) {
    return SOURCE_LABELS[source] || source || "Webhook";
  }

  function showToast(msg, variant) {
    if (!msg) return;
    var el = $("toast");
    var effectiveVariant = variant || "ok";
    var timeoutMs = 4200;
    if (typeof msg === "string" && msg.toLowerCase().indexOf("public sandbox is read-only") !== -1) {
      effectiveVariant = "warn";
      timeoutMs = 6500;
    }
    el.textContent = msg;
    el.className = "toast show " + effectiveVariant;
    clearTimeout(el._timer);
    el._timer = setTimeout(function () {
      el.className = "toast";
    }, timeoutMs);
  }

  function workspaceAuthHeaders(baseHeaders) {
    var headers = Object.assign({}, baseHeaders || {});
    if (state.workspaceApiKey) {
      headers["X-API-Key"] = state.workspaceApiKey;
      headers["X-Workspace-Id"] = state.workspaceId;
    }
    return headers;
  }

  // Each sign-in gets a separate lifetime, even when returning to the same workspace.
  let workspaceRequests = new AbortController();

  async function apiJson(url, opts = {}) {
    const signup = url === "/workspaces";
    const signal = opts.signal || workspaceRequests.signal;
    const request = { ...opts, signal, cache: "no-store", redirect: "error" };
    if (!signup) request.headers = workspaceAuthHeaders(opts.headers);
    const delays = (opts.method || "GET").toUpperCase() === "GET" ? [1500, 3000, 5000] : [];

    for (let attempt = 0; ; attempt++) {
      signal.throwIfAborted();
      let res;
      try {
        res = await fetch(url, request);
      } catch (err) {
        signal.throwIfAborted();
        if (attempt >= delays.length) throw err;
      }
      signal.throwIfAborted();
      if (attempt < delays.length && (!res || [502, 503, 504].includes(res.status))) {
        if (!attempt) showToast("Waking SiftPane service, retrying...", "warn");
        await new Promise(resolve => setTimeout(resolve, delays[attempt]));
        continue;
      }
      // A forbidden operation can be a role restriction. Only the inbox check confirms a 403 sign-out.
      if (!signup && state.workspaceApiKey &&
          (res.status === 401 || (res.status === 403 && url === "/inbox/counts"))) {
        signOut(true);
        signal.throwIfAborted();
      }
      const data = await res.json().catch(() => ({}));
      signal.throwIfAborted();
      if (!res.ok) {
        const detail = typeof data.detail === "string" ? data.detail :
          data.detail ? JSON.stringify(data.detail) : "HTTP " + res.status;
        const err = new Error(detail);
        err.status = res.status;
        err.isSandboxReadOnly = res.status === 403 && detail.includes("Public sandbox is read-only");
        throw err;
      }
      return data;
    }
  }

  const WORKSPACE_SESSION = "siftpane_workspace";

  function validCredential(value) {
    return typeof value === "string" && /^[\x20-\x7e]+$/.test(value) && value.trim() === value;
  }

  function clearWorkspaceSession() {
    try { sessionStorage.removeItem(WORKSPACE_SESSION); } catch (_e) { /* Storage disabled. */ }
  }

  function saveWorkspaceCredentials(wsId, apiKey, name) {
    // A canceled request must not surface another workspace's errors or repeat a GET.
    workspaceRequests.abort(new DOMException("", "AbortError"));
    workspaceRequests = new AbortController();
    state.workspaceId = wsId || "default";
    state.workspaceApiKey = apiKey || "";
    state.workspaceName = name || "Workspace";
    clearWorkspaceSession();
    if (state.workspaceId === "default" || !apiKey) return;
    try {
      sessionStorage.setItem(WORKSPACE_SESSION, JSON.stringify({ id: wsId, key: apiKey }));
    } catch (_e) {
      // With storage disabled, the key stays in memory until the page unloads.
    }
  }

  function signOut(expired = false) {
    closeSwitchWsModal();
    closeCreateWsModal();
    saveWorkspaceCredentials("default", "", "Public Sandbox");
    reloadWorkspaceSession();
    showToast(expired ? "Workspace access ended. Sign in with a valid key." : "Signed out.",
      expired ? "warn" : "ok");
  }

  const STATUS_NAMES = {
    needs_approval: "To review", queued: "Queued", processing: "In progress",
    approved: "Approved", rejected: "Rejected", processed: "Spam", failed: "Failed",
    dead_letter: "Needs attention", dry_run: "Simulated", executed: "Sent",
    uncertain: "Delivery unconfirmed", pending: "Waiting", in_progress: "In progress"
  };
  const DELIVERY_NOTES = {
    dry_run: "No external action occurred.",
    executed: "The provider accepted the request.",
    uncertain: "Check the provider before retrying.",
    failed: "Delivery requires attention.",
    pending: "Waiting for delivery.",
    in_progress: "Waiting for the provider."
  };

  function providerName(name) {
    if (!name || name === "deterministic_fallback" || name === "fallback") return "Standard";
    return name.split(":").slice(1).join(":") || name.replaceAll("_", " ");
  }

  function docTitle(name) {
    const parts = String(name || "").replace(/\.md\b/i, "").replaceAll("_", " ").split("#")
      .map(part => part.trim().replace(/\s+/g, " ")).filter(Boolean);
    const label = parts.filter((part, index) => !index ||
      part.toLowerCase() !== parts[index-1].toLowerCase()).join(" · ");
    return label.charAt(0).toUpperCase() + label.slice(1);
  }

  function openSource(key, focus) {
    state.source = key || "";
    $("sourceList").hidden = Boolean(key);
    $("sourcesBack").hidden = !key;
    document.querySelectorAll(".setup-pane").forEach(el => { el.hidden = el.id !== "setup-" + key; });
    $("setupPrivate").hidden = !state.sandboxReadonly || !["gmail","github","sender"].includes(key);
    $("viewWidget").scrollTop = 0;
    if (key === "forms") refreshWidgetSnippet();
    if (focus) $(key ? "setup-" + key : "sourceList").querySelector("h1").focus({preventScroll:true});
  }

  const formGuides = {
    widget: [
      ["Copy the button code", "The code includes this workspace’s address. You don’t need an access key on your website."],
      ["Add it to your website", "Paste it before the closing </body> tag or into the site’s footer code area. Publish your changes."],
      ["Check your inbox", "Open the Contact button on your site and submit a test message. Look for it under All messages."]
    ],
    html: [
      ["Choose a page", "Use this option for a visible contact form placed directly on a page."],
      ["Paste the code", "Add the entire block to a custom HTML section that allows scripts. Publish the page."],
      ["Submit a test", "Enter a fictional message on that page. Look for it under All messages."]
    ],
    webhook: [
      ["Link a response sheet", "In Google Forms, save responses to a Google Sheet. Use the field names Name, Email, Subject and Message. Make Message required."],
      ["Install the script", "In the response sheet, open Extensions → Apps Script. Paste the code and save it."],
      ["Add a trigger", "Run onFormSubmit from the spreadsheet on form submit. Authorize the script, then submit the form and check All messages."]
    ]
  };

  function applyWorkspaceAccess() {
    const demo = state.sandboxReadonly;
    $("bannerSwitchWsBtn").textContent = demo ? "Sign in to a workspace" : "Switch workspace";
    $("signInTitle").textContent = $("bannerSwitchWsBtn").textContent;
    $("providerTestHint").hidden = demo;
    updateWorkspaceLabel();
    $("appShell").classList.toggle("demo", demo);
    $("sampleExample").hidden = !demo;
    $("duplicateLastBtn").hidden = demo;
    $("previewSandboxNotice").textContent = demo ? "Example only" : "Adds a test message";
    $("settingsDemo").hidden = $("kbDemo").hidden = !demo;
    $("kbEditorTextarea").readOnly = demo;
    $("kbNewDocBtn").hidden = $("kbDeleteBtn").hidden = $("kbSaveBtn").hidden = demo;
    $("dlqRequeueAllBtn").hidden = demo;
    $("qualityCard").hidden = isReviewer();
    $("analyticsRunEvalBtn").hidden = demo || isReviewer();
    $("snippetBox").hidden = demo;
    $("senderHost").hidden = state.workspaceId !== "default";
    $("senderHost").textContent = demo ? "Use a private workspace to connect your own sending address." :
      "The server owner manages the default sender.";
    document.querySelectorAll("[data-private]").forEach(node => { node.disabled = demo; });
    document.querySelectorAll("#settingsForm input, #settingsForm select, #saveSettingsBtn, #testConnectionBtn")
      .forEach(node => { node.disabled = demo; });
    $("sPreset").disabled = false;
    $("setupPrivate").hidden = !demo || !["gmail","github","sender"].includes(state.source);
    $("detailSendTestBtn").hidden = demo || isReviewer();
    if (state.workspaceId === "default") {
      $("demoCaption").textContent = demo ? "This demo shows sample messages only." :
        "Shared inbox. People with access can see messages here.";
    }
  }

  function bindSetup() {
    document.querySelectorAll("[data-create]").forEach(btn => { btn.onclick = openCreateWsModal; });
    document.querySelectorAll("[data-open-source]").forEach(btn => {
      btn.onclick = () => openSource(btn.dataset.openSource, true);
    });
    $("sourcesBack").onclick = () => {
      const source = state.source;
      openSource("");
      document.querySelector('[data-open-source="' + source + '"]')?.focus();
    };
    $("draftMode").onclick = event => {
      const mode = event.target.closest("[data-mode]")?.dataset.mode;
      if (!mode || mode === state.mode) return;
      if (mode === "external") {
        if (state.savedOptions && state.savedOptions.llm_provider !== "fallback" &&
            state.savedOptions.active_triage_provider !== "deterministic_fallback") {
          fillOptions(state.savedOptions);
        } else {
          $("sPreset").value = "openai";
          applyByokPreset("openai");
        }
      } else {
        $("sProvider").value = "fallback";
        showDraftMode(false);
      }
    };
    $("sProvider").onchange = () => {
      $("sPreset").value = "custom";
      showDraftMode(true);
    };
    $("sClearKey").onchange = () => {
      if ($("sClearKey").checked) {
        $("sProvider").value = "fallback";
        showDraftMode(false);
      }
    };
    $("settingsForm").addEventListener("input", () => { $("settingsTestBanner").hidden = true; });
    $("copyGhSecret").onclick = () => {
      const value = $("ghSecretInput").value;
      if (!value) return showToast("Generate a new secret first. Saved secrets stay hidden.", "warn");
      navigator.clipboard.writeText(value).then(() => showToast("Secret copied. Paste it in GitHub.", "ok"))
        .catch(() => showToast("Clipboard unavailable. Enter the same secret on both sites.", "warn"));
    };
  }

  function updateWorkspaceLabel() {
    const name = state.workspaceId === "default"
      ? (state.sandboxReadonly ? "Public demo" : "Default workspace")
      : (state.workspaceName || "Workspace");
    const role = isReviewer() ? " · Reviewer" : "";
    $("workspaceIndicatorName").textContent = name;
    $("workspaceIndicatorRole").textContent = role;
    $("workspaceIndicatorBtn").title = name + role + " · " + $("signInTitle").textContent;
  }

  function updateWorkspaceUiChrome() {
    var isDefault = !state.workspaceApiKey && state.workspaceId === "default";
    var bannerDismissed = false;
    try {
      bannerDismissed = localStorage.getItem("siftpane_banner_dismissed") === "true";
    } catch (_e) {
      bannerDismissed = false;
    }
    state.sandboxReadonly = isDefault && document.body.dataset.demo === "true";
    $("sandboxBanner").hidden = !isDefault || bannerDismissed;
    $("workspaceIndicatorDot").className = isDefault ? "dot dot-gray" : "dot dot-green";
    $("appShell").classList.toggle("reviewer", isReviewer());
    applyWorkspaceAccess();
    refreshWidgetSnippet();
  }

  function buildFormsSnippet(tab, origin, wsId) {
    var activeWs = wsId || "default";
    var endpoint = origin + "/w/" + encodeURIComponent(activeWs) + "/intake";
    if (tab === "html") {
      return `<form id="siftpane-contact-form">
  <label>Name <input name="name" autocomplete="name" required></label>
  <label>Email <input name="email" type="email" autocomplete="email" required></label>
  <label>Subject <input name="subject" required></label>
  <label>Message <textarea name="body" required></textarea></label>
  <button type="submit">Send message</button>
  <p role="status"></p>
</form>
<script>
document.getElementById("siftpane-contact-form").addEventListener("submit", async function (e) {
  e.preventDefault();
  const form = e.target, fields = new FormData(form);
  const submit = form.querySelector("button"), status = form.querySelector("[role=status]");
  if (submit.disabled) return;
  submit.disabled = true;
  status.textContent = "Sending…";
  try {
    form.dataset.submissionId ||= crypto.randomUUID();
    const response = await fetch("${endpoint}", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: "website_form", external_id: form.dataset.submissionId,
        sender_name: fields.get("name"), sender_email: fields.get("email"),
        subject: fields.get("subject"), body: fields.get("body")
      })
    });
    if (response.status === 429) {
      const seconds = Number(response.headers.get("Retry-After"));
      status.textContent = Number.isSafeInteger(seconds) && seconds > 0
        ? "Please wait " + seconds + (seconds === 1 ? " second" : " seconds") + " before trying again."
        : "Please wait a moment before trying again.";
      return;
    }
    if (response.status === 409) delete form.dataset.submissionId;
    if (!response.ok || !(await response.json()).event_id) throw new Error();
    delete form.dataset.submissionId;
    form.reset();
    status.textContent = "Thanks, we received your message.";
  } catch {
    status.textContent = "We couldn’t confirm delivery. Please try again.";
  } finally {
    submit.disabled = false;
  }
});
</script>`;
    }
    if (tab === "webhook") {
      return [
        "// Target POST Endpoint: " + endpoint,
        "// Google Apps Script (On Form Submit trigger):",
        "function onFormSubmit(e) {",
        "  var nv = e.namedValues || {};",
        '  if (!nv["Message"] || !nv["Message"][0]) throw new Error("Add a required field named Message to the form.");',
        "  var payload = {",
        '    source: "google_forms",',
        '    external_id: "gforms_" + e.source.getId() + "_" + e.range.getSheet().getSheetId() + "_" + e.range.getRow(),',
        '    sender_name: (nv["Name"] && nv["Name"][0]) || null,',
        '    sender_email: (nv["Email"] && nv["Email"][0]) || null,',
        '    subject: (nv["Subject"] && nv["Subject"][0]) || "Google Form Submission",',
        '    body: nv["Message"][0]',
        "  };",
        '  UrlFetchApp.fetch("' + endpoint + '", {',
        '    method: "post",',
        '    contentType: "application/json",',
        "    payload: JSON.stringify(payload)",
        "  });",
        "}",
      ].join("\n");
    }
    return '<script src="' + origin + '/widget.js" data-endpoint="' + endpoint + '"></script>';
  }

  function refreshWidgetSnippet() {
    var origin = window.location.origin;
    var activeWs = state.workspaceId || "default";
    $("widgetEmbedCode").textContent = state.sandboxReadonly ? "" : buildFormsSnippet(state.formsTab, origin, activeWs);
    $("formSteps").innerHTML = formGuides[state.formsTab].map(([heading, description]) =>
      "<li><strong>" + escapeHtml(heading) + "</strong><p>" + escapeHtml(description) + "</p></li>"
    ).join("");
    $("widgetExample").hidden = state.formsTab !== "widget";
    $("formColumns").classList.toggle("single", state.formsTab !== "widget");
    document.querySelectorAll("#formsTabBar [data-forms-tab]").forEach(function (tabBtn) {
      const selected = tabBtn.dataset.formsTab === state.formsTab;
      tabBtn.classList.toggle("active", selected);
      tabBtn.setAttribute("aria-pressed", String(selected));
    });
    if ($("ghWebhookUrlInput")) {
      var ghPath = activeWs !== "default"
        ? "/w/" + encodeURIComponent(activeWs) + "/webhooks/github"
        : "/webhooks/github";
      $("ghWebhookUrlInput").value = origin + ghPath;
    }
    var demoFrame = document.querySelector(".widget-preview-frame");
    if (demoFrame && state.source === "forms" && state.formsTab === "widget") {
      var demoSrc = "/widget/demo?embedded=1" + (activeWs !== "default"
        ? "&workspace_id=" + encodeURIComponent(activeWs) : "");
      if (demoFrame.getAttribute("src") !== demoSrc) {
        demoFrame.setAttribute("src", demoSrc);
      }
    }
  }

  let pendingLogin;

  function cancelLogin() {
    pendingLogin?.abort();
    pendingLogin = null;
    $("createWsSubmitBtn").disabled = $("switchWsSubmitBtn").disabled = false;
    $("switchWsIdInput").disabled = $("switchWsKeyInput").disabled = false;
    $("createWsNameInput").disabled = false;
  }

  function openCreateWsModal() {
    $("createWorkspaceTitle").textContent = "Create private workspace";
    $("createWsForm").hidden = false;
    $("createWsResultBox").hidden = true;
    $("createWsNameInput").value = "";
    $("createWorkspaceModal").hidden = false;
    $("createWsNameInput").focus();
  }

  function setKeyVisibility(input, button, visible) {
    input.type = visible ? "text" : "password";
    button.textContent = visible ? "Hide" : "Show";
  }

  function closeCreateWsModal() {
    cancelLogin();
    $("createWorkspaceModal").hidden = true;
    $("createWsNameInput").value = "";
    setKeyVisibility($("createdWsKeyVal"), $("revealOwnerKey"), false);
    setKeyVisibility($("createdWsIdVal"), $("revealWorkspaceId"), false);
    $("revealWorkspaceId").hidden = true;
    $("createdWsKeyVal").value = "";
    $("createdWsIdVal").value = "";
    $("createdWorkspaceName").textContent = "";
  }

  function resetSwitchWsInputs() {
    if ($("switchWsIdInput")) {
      $("switchWsIdInput").value = "";
      $("switchWsIdInput").readOnly = true;
    }
    if ($("switchWsKeyInput")) {
      $("switchWsKeyInput").value = "";
      $("switchWsKeyInput").readOnly = true;
    }
  }

  function openSwitchWsModal() {
    resetSwitchWsInputs();
    $("switchToSandboxBtn").hidden = !state.workspaceApiKey;
    $("switchWorkspaceModal").hidden = false;
  }

  function closeSwitchWsModal() {
    cancelLogin();
    resetSwitchWsInputs();
    $("switchWorkspaceModal").hidden = true;
  }

  function unlockReadonlyInputOnInteract(el) {
    if (!el) return;
    ["pointerdown", "focus", "keydown"].forEach(function (evtName) {
      el.addEventListener(evtName, function () {
        if (el.readOnly) el.readOnly = false;
      });
    });
  }

  function initWorkspaceSession() {
    // Discard persistent credentials left by older builds without signing anyone in.
    try {
      localStorage.removeItem("siftpane_ws_key");
      localStorage.removeItem("siftpane_ws_id");
      localStorage.removeItem("siftpane_ws_name");
    } catch (_e) { /* Storage disabled. */ }

    // A new tab can inherit a copy of its opener's session storage. Only resume a reload.
    try {
      const reload = performance.getEntriesByType("navigation")[0]?.type === "reload";
      const saved = reload && JSON.parse(sessionStorage.getItem(WORKSPACE_SESSION));
      if (validCredential(saved?.id) && saved.id !== "default" && validCredential(saved.key)) {
        state.workspaceId = saved.id;
        state.workspaceApiKey = saved.key;
        state.workspaceName = "";
      } else {
        clearWorkspaceSession();
      }
    } catch (_e) {
      clearWorkspaceSession();
    }
    // Back/forward cache can restore the entire private page without running this script again.
    window.addEventListener("pagehide", event => {
      closeSwitchWsModal();
      closeCreateWsModal();
      if (!event.persisted || !state.workspaceApiKey) return;
      clearWorkspaceSession();
      document.body.hidden = true;
      window.addEventListener("pageshow", () => location.replace("/app"), { once: true });
    });
    updateWorkspaceUiChrome();
    try {
      var params = new URLSearchParams(window.location.search);
      state.openSample = state.sandboxReadonly && params.get("sample") === "1";
      if (state.openSample) window.history.replaceState({}, "", window.location.pathname);
      if (params.get("action") === "create-workspace") {
        openCreateWsModal();
        if (window.history && window.history.replaceState) {
          window.history.replaceState({}, "", window.location.pathname);
        }
      }
    } catch (_e2) {
      // ignore URLSearchParams errors
    }
  }

  var controls = createReviewControls(apiJson, showToast, escapeHtml, currentReview,
    handleSseFrame, function () { return state.workspaceId; });

  function isReviewer() { return state.workspaceApiKey.startsWith("sp_review_"); }

  function reloadWorkspaceSession() {
    clearTimeout(state.searchTimer);
    clearTimeout(refreshTimer);
    refreshTimer = null;
    refreshAgain = false;
    $("kbNewModal").hidden = $("shortcutsModal").hidden = true;
    controls.reset();
    state.openSample = false;
    state.savedOptions = null;
    state.activeKbFilename = null;
    state.kbDocs = [];
    $("kbEditorTextarea").value = "";
    $("kbFileList").replaceChildren();
    $("kbActiveFilename").textContent = "Select a document";
    $("kbNewForm").reset();
    $("rejectForm").reset();
    $("qualityResult").replaceChildren();
    ["detailContainer", "analyticsKpiGrid", "statusSvgChart", "intentSvgChart", "reportDetails",
      "dlqTableBody", "ghErrorBanner", "gmErrorBanner", "settingsMaskBadge", "settingsActiveProvider",
      "ghSecretHint", "gmPasswordHint", "settingsTestBanner", "ghTestResultBanner", "gmTestResultBanner",
      "ghLastSyncText", "gmLastSyncText", "ghCardStatusText", "gmCardStatusText", "kbChunksBadge",
      "connTextGmail", "connTextGithub", "connTextEmail", "sidebarActiveModel"].forEach(id => $(id).replaceChildren());
    document.querySelectorAll(".nav-badge, .pill-count, #kbFileCount").forEach(el => { el.textContent = "0"; });
    syncStatusOptions();
    $("prevPage").hidden = $("nextPage").hidden = true;
    $("ghErrorBanner").hidden = $("gmErrorBanner").hidden = true;
    state.draftReplyText = state.internalNoteText = state.originalAiReply = "";
    $("settingsForm").reset();
    showDraftMode(false);
    $("settingsTestBanner").hidden = true;
    $("githubConnectorForm").reset();
    $("gmailConnectorForm").reset();
    $("syncGmailBtn").hidden = true;
    $("senderStatus").textContent = "Checking whether live email is available…";
    $("senderLiveStep").hidden = true;
    $("widgetPreviewFrame").removeAttribute("src");
    const preset = document.querySelector("[data-preset].active")?.dataset.preset || "project";
    openSource("");
    $("simForm").reset();
    applyPreset(preset);
    state.searchQuery = $("searchInput").value = "";
    state.intentFilter = $("intentFilter").value = "";
    $("senderForm").reset();
    $("senderCard").hidden = true;
    $("sApiKey").value = "";
    $("sApiKey").type = "password";
    $("sClearKey").checked = false;
    state.sandboxReadonly = false;
    state.metricsGeneration++;
    state.pageFilter = null;
    state.streamOnline = false;
    state.streamFailures = 0;
    syncPendingPolling(false);
    state.evalInfo = null;
    state.metrics = null;
    $("appShell").classList.remove("reading");
    state.detailGeneration++;
    state.listGeneration++;
    state.edits.clear();
    state.events = [];
    state.evalAccuracyLabel = "Not evaluated";
    state.lastSubmittedReq = null;
    state.connectorsData = null;
    state.rejection = null;
    state.reviewing = false;
    $("messageListPane").replaceChildren();
    closeRejectModal();
    state.selectedEventId = null;
    state.selectedDetail = null;
    if ($("ghSecretInput")) $("ghSecretInput").value = "";
    if ($("ghClearSecretInput")) $("ghClearSecretInput").checked = false;
    if ($("ghTestResultBanner")) $("ghTestResultBanner").hidden = true;
    if ($("gmAppPasswordInput")) $("gmAppPasswordInput").value = "";
    if ($("gmClearPasswordInput")) $("gmClearPasswordInput").checked = false;
    if ($("gmTestResultBanner")) $("gmTestResultBanner").hidden = true;
    showEmptyDetail();
    updateWorkspaceUiChrome();
    connectSse();
    loadHealthStatus();
    loadConnectors();
    setView("inbox");
    loadMetrics();
    if (state.view === "kb") loadKbDocs();
    if (state.view === "dlq") loadDlqTable();
    if (state.view === "settings") { loadRuntimeSettings(); controls.loadTeam(); }
  }

  /* Theme Persistence */
  function initTheme() {
    var saved = "light";
    try {
      saved = localStorage.getItem("siftpane_theme") || localStorage.getItem("triagepulse_theme") || "light";
    } catch (_e) {
      saved = "light";
    }
    applyTheme(saved);
  }

  function applyTheme(theme) {
    var isDark = theme === "dark";
    if (isDark) {
      document.documentElement.setAttribute("data-theme", "dark");
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    $("themeLightBtn").classList.toggle("active", !isDark);
    $("themeDarkBtn").classList.toggle("active", isDark);
    try {
      localStorage.setItem("siftpane_theme", isDark ? "dark" : "light");
    } catch (_e) {
      // ignore storage restrictions
    }
  }

  /* Navigation & View Switching */
  function setView(viewName) {
    if (isReviewer() && !["inbox","all","analytics"].includes(viewName)) return;
    if (viewName !== state.view && $("toast").classList.contains("ok")) $("toast").classList.remove("show");
    if (state.view === "settings" && viewName !== "settings") controls.clearReviewerKey();
    toggleMenu(false);
    $("appShell").classList.remove("reading");
    state.view = viewName;
    const secondary = !["inbox","all"].includes(viewName);
    $("appShell").classList.toggle("secondary-view", secondary);
    $("pageCrumb").hidden = !secondary;
    $("pageName").textContent = {settings:"Settings",dlq:"Needs attention",kb:"Knowledge base",widget:"Connections",analytics:"Analytics"}[viewName] || "";
    document.querySelector(".global-search").hidden = !["inbox", "all"].includes(viewName);
    $("refreshAllBtn").hidden = !["inbox","all","analytics","dlq"].includes(viewName);
    if (viewName === "widget") openSource("");
    document.querySelectorAll(".nav-btn").forEach(function (btn) {
      btn.classList.toggle("active", btn.getAttribute("data-view") === viewName);
    });

    var isInbox = viewName === "inbox" || viewName === "all";
    $("viewInbox").hidden = !isInbox;
    $("viewDlq").hidden = viewName !== "dlq";
    $("viewKb").hidden = viewName !== "kb";
    $("viewWidget").hidden = viewName !== "widget";
    $("viewAnalytics").hidden = viewName !== "analytics";
    $("viewSettings").hidden = viewName !== "settings";

    if (viewName === "inbox") {
      setStatusFilter("needs_approval", true);
    } else if (viewName === "all") {
      setStatusFilter("", true);
    } else if (viewName === "dlq") {
      loadDlqTable();
    } else if (viewName === "kb") {
      loadKbDocs();
    } else if (viewName === "widget") {
      refreshWidgetSnippet();
      loadHealthStatus();
      loadConnectors();
    } else if (viewName === "analytics") {
      loadMetrics();
    } else if (viewName === "settings") {
      controls.loadTeam();
      loadRuntimeSettings();
    }
  }

  function setStatusFilter(status, skipViewCheck) {
    state.statusFilter = status;
    $("statusFilter").value = status;
    document.querySelectorAll("#statusPillBar .filter-pill").forEach(function (pill) {
      const active = pill.dataset.status === status;
      pill.classList.toggle("active", active);
      pill.setAttribute("aria-pressed", String(active));
    });
    if (!skipViewCheck && state.view !== "inbox" && state.view !== "all") {
      setView("all");
      return;
    }
    loadEvents();
  }

  // The compact picker and desktop buttons share labels, counts and selection.
  function syncStatusOptions() {
    const picker = $("statusFilter");
    document.querySelectorAll("#statusPillBar .filter-pill").forEach((pill, index) => {
      const text = pill.firstChild.textContent.trim() + " (" + pill.querySelector(".pill-count").textContent + ")";
      if (!picker.options[index]) picker.add(new Option(text, pill.dataset.status));
      else if (picker.options[index].text !== text) picker.options[index].text = text;
    });
    picker.value = state.statusFilter;
  }

  function connectorVisual(status) {
    var st = String(status || "unconfigured").toLowerCase();
    if (st === "connected") return { dot: "dot-green", label: "Connected", pillCls: "status-connected" };
    if (st === "configured") return { dot: "dot-blue", label: "Saved", pillCls: "status-configured" };
    if (st === "dry_run") return { dot: "dot-amber", label: "Simulation", pillCls: "status-dry_run" };
    if (st === "error") return { dot: "dot-red", label: "Error", pillCls: "status-error" };
    if (st === "disabled") return { dot: "dot-gray", label: "Off", pillCls: "status-disabled" };
    return { dot: "dot-gray", label: "Set up", pillCls: "status-unconfigured" };
  }

  function formatSyncTimestamp(isoTs) {
    if (!isoTs) return "Never";
    return relativeTime(isoTs) + " (" + String(isoTs).slice(0, 19).replace("T", " ") + " UTC)";
  }

  function renderConnectors(data) {
    if (!data) return;
    if (data.workspace_id && data.workspace_id !== state.workspaceId) return;
    state.connectorsData = data;
    $("senderCard").hidden = state.workspaceId === "default";
    $("senderEnabled").checked = Boolean(data.resend_enabled);
    $("senderEnabled").disabled = Boolean(data.actions_dry_run);
    $("senderEmail").value = data.resend_sender || "";
    $("disconnectSender").disabled = !data.resend_sender;
    $("senderLiveStep").hidden = data.actions_dry_run || data.sandbox_readonly;
    $("senderStatus").textContent = data.actions_dry_run
      ? "Simulation only. Live sending is off for this installation. Approving a reply will not send email, even if you save a sender."
      : "Use a verified sender. Saving does not test delivery. Check the provider receipt after approval.";
    state.sandboxReadonly = Boolean(data.sandbox_readonly);
    var map = {};
    (data.items || []).forEach(function (it) {
      map[it.connector_type] = it;
    });

    if (map.forms) {
      var fv = connectorVisual(map.forms.last_status || "connected");
      $("connDotForms").className = "dot " + fv.dot;
      $("connTextForms").textContent = fv.label;
    }

    var gm = map.gmail || {};
    var mv = connectorVisual(gm.last_status);
    $("connDotGmail").className = "dot " + mv.dot;
    $("connTextGmail").textContent = mv.label;

    var gh = map.github || {};
    var gv = connectorVisual(gh.last_status);
    $("connDotGithub").className = "dot " + gv.dot;
    $("connTextGithub").textContent = gv.label;

    $("ghStatusPill").className = "conn-status-pill " + gv.pillCls;
    $("ghCardDot").className = "dot " + gv.dot;
    $("ghCardStatusText").textContent = gv.label;
    $("ghLastSyncText").textContent = formatSyncTimestamp(gh.last_sync_at);

    if (gh.last_error) {
      $("ghErrorBanner").hidden = false;
      $("ghErrorBanner").textContent = gh.last_error;
    } else {
      $("ghErrorBanner").hidden = true;
      $("ghErrorBanner").textContent = "";
    }

    var origin = window.location.origin;
    if (gh.webhook_url) {
      $("ghWebhookUrlInput").value = origin + gh.webhook_url;
    }
    $("ghEnabledInput").checked = Boolean(gh.enabled);
    $("ghRepoFilterInput").value = (gh.config && gh.config.repo_filter) || "";
    $("ghSecretHint").textContent = gh.has_webhook_secret
      ? "Saved (" + (gh.webhook_secret_masked || "configured") + ")"
      : "Not configured";

    // Gmail IMAP card hydration
    var gmCfg = gm.config || {};
    $("gmStatusPill").className = "conn-status-pill " + mv.pillCls;
    $("gmCardDot").className = "dot " + mv.dot;
    $("gmCardStatusText").textContent = mv.label;
    $("gmLastSyncText").textContent = formatSyncTimestamp(gm.last_sync_at);
    if (gm.last_error) {
      $("gmErrorBanner").hidden = false;
      $("gmErrorBanner").textContent = gm.last_error;
    } else {
      $("gmErrorBanner").hidden = true;
      $("gmErrorBanner").textContent = "";
    }
    $("gmEnabledInput").checked = Boolean(gm.enabled);
    $("gmUserInput").value = gmCfg.user || "";
    $("gmImapHostInput").value = gmCfg.imap_host || "imap.gmail.com";
    $("gmImapPortInput").value = String(gmCfg.imap_port || 993);
    $("gmFolderInput").value = gmCfg.folder || "INBOX";
    $("gmLimitInput").value = String(gmCfg.default_limit || 10);
    $("gmUnreadOnlyInput").checked = gmCfg.unread_only !== undefined ? Boolean(gmCfg.unread_only) : true;
    $("gmPasswordHint").textContent = gm.has_app_password
      ? "Saved (" + (gm.app_password_masked || "configured") + ") — leaving blank keeps saved App Password"
      : "No password saved";

    applyWorkspaceAccess();
    $("syncGmailBtn").hidden = state.sandboxReadonly || isReviewer() || !gm.enabled || !gm.configured;
    var lockMutations = state.workspaceId === "default" && state.sandboxReadonly;
    $("connectorsSandboxNote").hidden = !lockMutations;
    if ($("sandboxIntakeNotice")) $("sandboxIntakeNotice").hidden = !lockMutations;
    if ($("simSandboxNotice")) $("simSandboxNotice").hidden = !lockMutations;
    if ($("widgetPreviewFrame")) {
      $("widgetPreviewFrame").classList.toggle("is-readonly-locked", lockMutations);
    }
    [
      "ghEnabledInput",
      "ghSecretInput",
      "ghGenerateSecretBtn",
      "ghClearSecretInput",
      "ghRepoFilterInput",
      "ghSaveBtn",
      "ghTestBtn",
      "ghResetBtn",
      "gmEnabledInput",
      "gmUserInput",
      "gmAppPasswordInput",
      "gmClearPasswordInput",
      "gmImapHostInput",
      "gmImapPortInput",
      "gmFolderInput",
      "gmLimitInput",
      "gmUnreadOnlyInput",
      "gmSaveBtn",
      "gmTestBtn",
      "gmSyncBtn",
      "gmResetBtn",
      "formsSendTestBtn",
      "simSubmitBtn",
      "detailSendTestBtn",
    ].forEach(function (elId) {
      if ($(elId)) $(elId).disabled = lockMutations;
    });
    if ($("duplicateLastBtn")) {
      $("duplicateLastBtn").disabled = lockMutations || !state.lastSubmittedReq;
    }
    $("connTextForms").textContent = lockMutations ? "Preview" : "Ready to use";
    $("connDotForms").className = "dot " + (lockMutations ? "dot-gray" : "dot-blue");
    $("gmTestBtn").disabled = lockMutations || !gm.configured;
    $("gmSyncBtn").disabled = lockMutations || !gm.enabled || !gm.configured;
    $("ghTestBtn").disabled = lockMutations || !gh.enabled || !gh.has_webhook_secret;
    $("gmResetBtn").hidden = !gm.configured;
    $("ghResetBtn").hidden = !gh.configured;
    if (lockMutations) refreshWidgetSnippet();

    if ($("connDotEmail") && $("connTextEmail")) {
      var isLiveEmail = !data.actions_dry_run && Boolean(data.outbound_email_live);
      $("connDotEmail").className = "dot " + (isLiveEmail ? "dot-green" : "dot-amber");
      $("connTextEmail").textContent = isLiveEmail ? "Live" : "Simulation";
    }
  }

  function loadConnectors() {
    if (isReviewer()) return Promise.resolve();
    return apiJson("/connectors")
      .then(function (data) {
        renderConnectors(data);
        return data;
      })
      .catch(function () {
        // non-blocking
      });
  }

  function generateHexSecret(byteLen) {
    var len = byteLen || 16;
    var arr = new Uint8Array(len);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(arr);
    } else {
      for (var i = 0; i < len; i++) arr[i] = Math.floor(Math.random() * 256);
    }
    var hex = "";
    for (var j = 0; j < arr.length; j++) {
      hex += ("0" + arr[j].toString(16)).slice(-2);
    }
    return hex;
  }

  function saveGithubConnector(evt) {
    evt.preventDefault();
    var payload = {
      enabled: $("ghEnabledInput").checked,
      repo_filter: $("ghRepoFilterInput").value.trim(),
      clear_webhook_secret: $("ghClearSecretInput").checked,
    };
    var entered = $("ghSecretInput").value.trim();
    if (entered) payload.webhook_secret = entered;

    $("ghSaveBtn").disabled = true;
    apiJson("/connectors/github", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (saved) {
        $("ghSecretInput").value = "";
        $("ghClearSecretInput").checked = false;
        $("ghTestResultBanner").hidden = false;
        $("ghTestResultBanner").className = "alert-banner ok mt-12 mb-0";
        $("ghTestResultBanner").textContent = "Saved GitHub connector (" + (saved.last_status || "updated") + ").";
        showToast("GitHub connector saved", "ok");
        return loadConnectors();
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        $("ghTestResultBanner").hidden = false;
        $("ghTestResultBanner").className = "alert-banner mt-12 mb-0";
        $("ghTestResultBanner").textContent = err.message;
        showToast(err.message, "err");
      })
      .finally(function () {
        $("ghSaveBtn").disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function sendSignedGithubTest() {
    var btn = $("ghTestBtn");
    var origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Sending...";
    var banner = $("ghTestResultBanner");
    banner.hidden = false;
    banner.className = "alert-banner warn mt-12 mb-0";
    banner.textContent = "Checking a sample issue…";

    apiJson("/connectors/github/test", { method: "POST" })
      .then(function (res) {
        state.selectedEventId = res.event_id;
        banner.className = "alert-banner ok mt-12 mb-0";
        banner.textContent = "Sample added to your inbox. Check GitHub separately for live deliveries.";
        showToast("Signed test issue verified & triaged (" + res.repo + ")", "ok");
        return Promise.all([loadConnectors(), loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        banner.className = "alert-banner mt-12 mb-0";
        banner.textContent = err.message;
        showToast(err.message, "err");
      })
      .finally(function () {
        btn.textContent = origLabel || "Send Signed Test Issue";
        btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function resetGithubConnector() {
    $("ghResetBtn").disabled = true;
    apiJson("/connectors/github", { method: "DELETE" })
      .then(function () {
        $("ghSecretInput").value = "";
        $("ghClearSecretInput").checked = false;
        $("ghTestResultBanner").hidden = true;
        showToast("GitHub connector settings reset", "ok");
        return loadConnectors();
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        $("ghResetBtn").disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function saveGmailConnector(evt) {
    evt.preventDefault();
    var btn = $("gmSaveBtn");
    var origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Saving...";

    var payload = {
      enabled: $("gmEnabledInput").checked,
      user: $("gmUserInput").value.trim(),
      clear_app_password: $("gmClearPasswordInput").checked,
      imap_host: $("gmImapHostInput").value.trim() || "imap.gmail.com",
      imap_port: Number($("gmImapPortInput").value || 993),
      folder: $("gmFolderInput").value.trim() || "INBOX",
      default_limit: Number($("gmLimitInput").value || 10),
      unread_only: $("gmUnreadOnlyInput").checked,
    };
    var enteredPw = $("gmAppPasswordInput").value.trim();
    if (enteredPw) payload.app_password = enteredPw;

    apiJson("/connectors/gmail", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (saved) {
        $("gmAppPasswordInput").value = "";
        $("gmClearPasswordInput").checked = false;
        $("gmTestResultBanner").hidden = false;
        $("gmTestResultBanner").className = "alert-banner ok mt-12 mb-0";
        $("gmTestResultBanner").textContent = "Saved Gmail connector (" + (saved.last_status || "updated") + ").";
        showToast("Gmail connector saved", "ok");
        return loadConnectors();
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        $("gmTestResultBanner").hidden = false;
        $("gmTestResultBanner").className = "alert-banner mt-12 mb-0";
        $("gmTestResultBanner").textContent = err.message;
        showToast(err.message, "err");
      })
      .finally(function () {
        btn.textContent = origLabel || "Save Gmail Settings";
        btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function testGmailConnector() {
    var btn = $("gmTestBtn");
    var origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Testing...";

    var banner = $("gmTestResultBanner");
    banner.hidden = false;
    banner.className = "alert-banner warn mt-12 mb-0";
    banner.textContent = "Testing read-only Gmail IMAP connection...";

    apiJson("/connectors/gmail/test", { method: "POST" })
      .then(function (res) {
        banner.className = "alert-banner ok mt-12 mb-0";
        banner.textContent = res.message || ("Connected (" + res.unread_count + " unread / " + res.total_count + " total).");
        showToast(
          "Gmail connected (" + res.folder + "): " + res.unread_count + " unread, " + res.total_count + " total",
          "ok"
        );
        return loadConnectors();
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        banner.className = "alert-banner mt-12 mb-0";
        banner.textContent = err.message;
        showToast(err.message, "err");
        return loadConnectors();
      })
      .finally(function () {
        btn.textContent = origLabel || "Test Connection";
        btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function resetGmailConnector() {
    var btn = $("gmResetBtn");
    btn.disabled = true;
    apiJson("/connectors/gmail", { method: "DELETE" })
      .then(function () {
        $("gmAppPasswordInput").value = "";
        $("gmClearPasswordInput").checked = false;
        $("gmTestResultBanner").hidden = true;
        showToast("Gmail connector settings reset", "ok");
        return loadConnectors();
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  function loadHealthStatus() {
    if (state.sandboxReadonly) return Promise.resolve();
    return apiJson("/health")
      .then(function (h) {
        if (h.provider && state.workspaceId === "default") {
          $("sidebarActiveModel").textContent = providerName(h.provider);
        }
        if (state.workspaceId !== "default") return;
        var c = h.connectors || {};
        var isLiveEmail = !h.actions_dry_run && Boolean(c.email) && (!state.workspaceId || state.workspaceId === "default");
        $("connDotEmail").className = "dot " + (isLiveEmail ? "dot-green" : "dot-amber");
        $("connTextEmail").textContent = isLiveEmail ? "Live" : "Simulation";
      })
      .catch(function () {
        // non-blocking
      });
  }

  function syncPendingPolling(hasPending) {
    if (hasPending && !state.streamOnline && !document.hidden) {
      if (!state.pendingPollTimer) {
        state.pendingPollTimer = setTimeout(function () {
          state.pendingPollTimer = null;
          if (!state.streamOnline) handleSseFrame();
        }, 1500);
      }
    } else if (state.pendingPollTimer) {
      clearTimeout(state.pendingPollTimer);
      state.pendingPollTimer = null;
    }
  }

  function loadMetrics() {
    var generation = ++state.metricsGeneration;
    var full = state.view === "analytics";
    return apiJson(full ? "/metrics" : "/inbox/counts")
      .then(function (m) {
        if (m.workspace_name && m.workspace_name !== state.workspaceName) {
          state.workspaceName = m.workspace_name;
          updateWorkspaceLabel();
        }
        if (generation !== state.metricsGeneration) return;
        state.metrics = m;
        var st = m.by_status || {};
        var queuedOrProc =
          m.queued_or_processing !== undefined && m.queued_or_processing !== null
            ? m.queued_or_processing
            : ((st.queued || 0) + (st.processing || 0));
        var totalEvents = Number(m.total_events || 0);
        $("navInboxCount").textContent = m.approval_queue_count || 0;
        $("navAllCount").textContent = totalEvents;
        $("navDlqCount").textContent = m.dlq_count || 0;
        $("navKbCount").textContent = m.kb_chunk_count || 0;
        $("kbChunksBadge").textContent = (m.kb_chunk_count || 0) + " searchable sections";

        $("pillNeedsApproval").textContent = m.approval_queue_count || 0;
        $("pillQueued").textContent = queuedOrProc;
        $("pillApproved").textContent = st.approved || 0;
        $("pillSpam").textContent = st.processed || 0;
        $("pillFailed").textContent = st.failed || 0;
        $("pillAll").textContent = totalEvents;
        syncStatusOptions();

        $("sidebarActiveModel").textContent = providerName(m.active_triage_provider);
        if (full) renderAnalytics(m);
        syncPendingPolling(queuedOrProc > 0);
        return m;
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function loadEvents() {
    var generation = ++state.listGeneration;
    var params = new URLSearchParams({ limit: "50" });
    if (state.statusFilter) {
      params.set("status", state.statusFilter);
    }
    if (state.intentFilter) params.set("intent", state.intentFilter);
    if (state.searchQuery.trim()) params.set("search", state.searchQuery.trim());

    var filter = state.workspaceId + ":" + params.toString();
    if (filter !== state.pageFilter) {
      state.cursors = [];
      state.pageFilter = filter;
    }
    if (state.cursors.length) params.set("before", state.cursors.at(-1));
    return apiJson("/inbox?" + params.toString())
      .then(function (data) {
        if (generation !== state.listGeneration) return;
        state.events = data.items || [];
        renderMessageList();

        state.nextCursor = data.next_cursor;
        $("nextPage").hidden = !state.nextCursor;
        $("prevPage").hidden = !state.cursors.length;
        var hasPendingRow = state.events.some(function (ev) {
          return ev.status === "queued" || ev.status === "processing";
        });
        if (hasPendingRow) syncPendingPolling(true);

        var editingDraft = document.activeElement && document.activeElement.closest("#composerTextarea, #queueForm, .action-preview, .reconcile");
        if (state.selectedEventId) {
          var stillVisible = state.events.some(function (ev) { return ev.event_id === state.selectedEventId; });
          if (stillVisible) {
            var row = state.events.find(item => item.event_id === state.selectedEventId);
            var selected = state.selectedDetail && state.selectedDetail.event;
            if (!editingDraft && (!selected || selected.event_id !== row.event_id || selected.updated_at !== row.updated_at || row.status === "approved")) {
              return loadEventDetail(state.selectedEventId);
            }
          } else if (state.events.length > 0) {
            $("appShell").classList.remove("reading");
            selectEvent(state.events[0].event_id);
          } else {
            $("appShell").classList.remove("reading");
            state.selectedEventId = null;
            state.selectedDetail = null;
            showEmptyDetail();
          }
        } else if (state.events.length > 0) {
          selectEvent(state.events[0].event_id);
        } else {
          showEmptyDetail();
        }
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function showEmptyDetail() {
    $("detailEmptyState").hidden = false;
    $("detailContainer").hidden = true;
  }

  function renderMessageList() {
    var pane = $("messageListPane");
    if (!state.events.length) {
      pane.innerHTML =
        '<div class="empty-state">' +
          '<div class="empty-icon-box"><svg class="icon" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg></div>' +
          "<h3>No messages here</h3>" +
          "<p>Try another filter or check All messages.</p>" +
          (state.sandboxReadonly || isReviewer() ? "" : '<button type="button" class="btn-cta" id="listSendTestBtn">Add a sample inquiry</button>') +
        "</div>";
      var emptyBtn = $("listSendTestBtn");
      if (emptyBtn) {
        emptyBtn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
        emptyBtn.addEventListener("click", sendTestInquiry);
      }
      return;
    }

    pane.innerHTML = state.events.map(function (ev) {
      var selected = ev.event_id === state.selectedEventId ? "selected" : "";
      var sender = ev.sender_name || ev.sender_email || "Anonymous";
      var subject = ev.subject || "(no subject)";
      var snippet = (ev.body || "").replace(/\s+/g, " ").trim().slice(0, 90);
      var repeatHtml = ev.owner ? '<span class="repeat-count">' + escapeHtml(ev.owner) + '</span>' : "";
      if (ev.due_at && new Date(ev.due_at) < new Date() && ev.review_state !== "resolved")
        repeatHtml += '<span class="badge badge-edited">Due</span>';
      if (ev.review_state && ev.review_state !== "open" && !(ev.review_state === "snoozed" && new Date(ev.due_at) <= new Date()))
        repeatHtml += '<span class="badge badge-neutral">' + escapeHtml(ev.review_state) + '</span>';
      var isPendingTriage = ev.status === "queued" || ev.status === "processing";
      var statusBadge = isPendingTriage
        ? '<span class="drafting-pill"><span class="drafting-dot"></span>Preparing a draft…</span>'
        : ev.status !== "needs_approval" && !(ev.intent === "spam" && ev.status === "processed")
          ? '<span class="badge badge-neutral">' + escapeHtml(STATUS_NAMES[ev.status] || ev.status) + "</span>"
          : "";

      return (
        '<div class="message-row ' + selected + '" role="option" tabindex="0" aria-selected="' + Boolean(selected) + '" data-event-id="' + escapeHtml(ev.event_id) + '">' +
          '<div class="avatar" data-tone="' + (sender.charCodeAt(0) % 4) + '">' + escapeHtml(initials(ev.sender_name, ev.sender_email)) + "</div>" +
          '<div class="row-main">' +
            '<div class="row-line-1">' +
              '<span class="row-sender-name">' + escapeHtml(sender) + "</span>" +
              '<span class="row-timestamp">' + escapeHtml(relativeTime(ev.created_at)) + "</span>" +
            "</div>" +
            '<div class="row-subject-line">' + escapeHtml(subject) + "</div>" +
            '<div class="row-snippet">' + escapeHtml(snippet) + "</div>" +
            '<div class="row-footer">' +
              '<div class="row-badges">' + intentBadgeHtml(ev.intent) + statusBadge + "</div>" +
              repeatHtml +
            "</div>" +
          "</div>" +
        "</div>"
      );
    }).join("");
  }

  function selectEvent(eventId) {
    $("detailPane").scrollTop = 0;
    if (state.selectedEventId === eventId && state.selectedDetail?.event.event_id === eventId) return;
    state.selectedEventId = eventId;
    state.selectedDetail = null;
    showEmptyDetail();
    renderMessageList();
    var activeEl = document.querySelector('.message-row[data-event-id="' + CSS.escape(eventId) + '"]');
    if (activeEl && activeEl.scrollIntoView) {
      activeEl.scrollIntoView({ block: "nearest" });
    }
    return loadEventDetail(eventId);
  }

  function loadEventDetail(eventId) {
    var generation = ++state.detailGeneration;
    var workspace = state.workspaceId;
    function current() {
      return generation === state.detailGeneration && workspace === state.workspaceId &&
        eventId === state.selectedEventId;
    }
    return apiJson("/events/" + encodeURIComponent(eventId))
      .then(function (detail) {
        var ev = detail.event;
        if (!current() || ev.workspace_id !== workspace || ev.event_id !== eventId) return;
        var saved = state.edits.get(eventId);
        var same = state.selectedDetail && state.selectedDetail.event.event_id === eventId;
        state.selectedDetail = detail;
        state.originalAiReply = ev.decision ? (ev.decision.draft_reply || "") : "";
        if (saved && saved.version !== ev.review_version && (saved.original !== state.originalAiReply || ev.status !== "needs_approval")) {
          state.edits.delete(eventId);
          saved = null;
          showToast("This inquiry changed. Review the latest version before proceeding.", "warn");
        }
        state.draftReplyText = saved ? saved.reply : (ev.final_reply ?? state.originalAiReply);
        state.internalNoteText = saved ? saved.note : (ev.review_notes || "");
        if (!same) state.composerTab = "reply";
        renderDetailPane(detail);
        if (state.openSample && state.view === "inbox" && state.sandboxReadonly && ev.status === "needs_approval") {
          state.openSample = false;
          $("appShell").classList.add("reading");
          $("detailContainer").querySelector(".example-buttons")?.scrollIntoView({block: "nearest"});
        }
      })
      .catch(function () {
        if (!current()) return;
        state.selectedDetail = null;
        showEmptyDetail();
      });
  }

  function currentReview() {
    var ev = state.selectedDetail && state.selectedDetail.event;
    if (!ev || !ev.review_version || state.reviewing || ev.event_id !== state.selectedEventId ||
        ev.workspace_id !== state.workspaceId || !["inbox", "all"].includes(state.view) ||
        !$("detailPane").getClientRects().length ||
        (state.workspaceId === "default" && state.sandboxReadonly)) return null;
    return ev;
  }

  function nextStep(text) {
    return (text || "").replace(/^(?:\[[^\]]*\]\s*)+/, "").trim();
  }

  function renderDetailPane(detail) {
    var ev = detail.event;
    var auditLogs = detail.audit_logs || [];
    var actionExecs = detail.action_executions || [];
    var decision = ev.decision;
    var ctx = ev.context_used || {};
    var sh = ctx.sender_history || {};
    var kbChunks = ctx.kb_chunks || [];
    var fbExamples = ctx.feedback_examples || [];
    var priorList = sh.recent_interactions || sh.previous_summaries || [];

    $("detailEmptyState").hidden = true;
    var box = $("detailContainer");
    box.hidden = false;

    var isPendingTriage = ev.status === "queued" || ev.status === "processing";
    var readonly = state.workspaceId === "default" && state.sandboxReadonly;
    const example = readonly && ev.status === "needs_approval";
    var isNeedsApproval = !readonly && ev.status === "needs_approval";
    var isFailed = ev.status === "failed";
    var isDlq = ev.status === "dead_letter";
    var canReject = !readonly && (isNeedsApproval || isFailed || isDlq);

    var alertHtml = "";
    if (ev.dlq_reason) {
      alertHtml += '<div class="alert-banner warn"><strong>Processing stopped.</strong> ' + escapeHtml(ev.dlq_reason) + "</div>";
    }
    if (ev.error_msg) {
      alertHtml += '<div class="alert-banner"><strong>Error:</strong> ' + escapeHtml(ev.error_msg) + "</div>";
    }

    var kbListHtml = kbChunks.length
      ? kbChunks.map(function (c) {
          return (
            '<div class="sub-card">' +
              '<strong>' + escapeHtml(docTitle(c.citation)) + '</strong>' +
              '<p class="secondary-text">Relevant passage from your knowledge base</p>' +
              "<p>" + escapeHtml((c.content || "").slice(0, 220)) + "</p>" +
            "</div>"
          );
        }).join("")
      : '<div class="sub-card">No knowledge base documents cited.</div>';

    var senderHistCount = sh.prior_event_count || 0;
    var senderHistHtml = senderHistCount > 0
      ? '<div class="sub-card"><div class="sub-card-head"><span>Earlier topics</span><span class="mono">' + escapeHtml((sh.previous_intents || []).map(key => INTENT_META[key]?.label || "Other").join(", ") || "none") + "</span></div><div>Corporate domain: " + escapeHtml(sh.corporate_domain || "public") + "</div></div>" +
        priorList.map(function (s) {
          var txt = typeof s === "string" ? s : (s.summary || "");
          return '<div class="sub-card">' + escapeHtml(txt) + "</div>";
        }).join("")
      : '<div class="sub-card">First-time sender (no prior history recorded).</div>';

    var fbHtml = fbExamples.length
      ? fbExamples.map(function (f) {
          return (
            '<div class="sub-card">' +
              '<div class="sub-card-head"><span class="mono">#' + f.id + " · " + escapeHtml(f.feedback_type === "edited_approval" ? "Edited reply" : "Rejected draft") + '</span><span>by ' + escapeHtml(f.reviewer || "reviewer") + "</span></div>" +
              "<div>" + escapeHtml((f.human_final_reply || f.review_notes || f.inquiry_excerpt).slice(0, 220)) + "</div>" +
            "</div>"
          );
        }).join("")
      : '<div class="sub-card">No prior human feedback edits matched.</div>';

    var execRows = actionExecs.map(function (ex) {
      return (
        '<div class="sub-card">' +
          '<div class="sub-card-head"><strong>' + escapeHtml(controls.actionName(ex.action_type)) + '</strong><span class="badge badge-neutral">' + escapeHtml(STATUS_NAMES[ex.status] || ex.status) + "</span></div>" +
          '<p>' + escapeHtml(DELIVERY_NOTES[ex.status] || "") + '</p>' +
        "</div>"
      );
    }).join("");

    var auditRows = auditLogs.map(function (a) {
      return (
        '<div class="sub-card">' +
          '<div class="sub-card-head"><span class="mono">' + escapeHtml(a.action) + '</span><span class="mono tabular">' + escapeHtml(new Date(a.created_at).toLocaleString()) + "</span></div>" +
          '<div class="mono audit-meta">actor=' + escapeHtml(a.actor) + " · " + escapeHtml(JSON.stringify(a.details)) + "</div>" +
        "</div>"
      );
    }).join("");

    var senderName = ev.sender_name || ev.sender_email || "Anonymous";
    var isEdited = state.draftReplyText.trim() !== state.originalAiReply.trim();
    var activeTextVal = state.composerTab === "reply" ? state.draftReplyText : state.internalNoteText;
    var composerReadonly = state.composerTab === "reply" ? !isNeedsApproval : !canReject;
    var draftingBannerHtml = isPendingTriage
      ? '<div class="composer-drafting-banner" role="status"><span class="drafting-dot"></span><span>Preparing a draft…</span></div>'
      : "";
    var replyPlaceholder = isPendingTriage
      ? "Preparing a draft…"
      : "Write a reply…";
    const suggestion = decision ? '<div class="next-action"><span class="hint-symbol" aria-hidden="true">↳</span><div><strong>Suggested next step</strong><p>' +
      escapeHtml(nextStep(decision.next_action)) + '</p></div></div>' : "";

    const headerHtml = alertHtml +
      // Header
      '<div class="detail-header">' +
        '<div class="detail-sender-block">' +
          '<div class="avatar avatar-lg" data-tone="' + (senderName.charCodeAt(0) % 4) + '">' + escapeHtml(initials(ev.sender_name, ev.sender_email)) + "</div>" +
          "<div>" +
            '<h1 class="detail-subject">' + escapeHtml(ev.subject || "(no subject)") + "</h1>" +
            '<div class="detail-meta-row">' +
              "<strong>" + escapeHtml(senderName) + "</strong>" +
              (ev.sender_email ? "<span>&lt;" + escapeHtml(ev.sender_email) + "&gt;</span>" : "") +
              '<span class="badge badge-neutral">' + escapeHtml(sourceLabel(ev.source)) + "</span>" +
              (senderHistCount > 0 ? '<span class="badge badge-neutral tabular">' + senderHistCount + " prior</span>" : "") +
              '<span class="tabular">' + escapeHtml(new Date(ev.created_at).toLocaleString()) + "</span>" +
            "</div>" +
          "</div>" +
        "</div>" +
        '<div class="composer-actions">' +
          intentBadgeHtml(ev.intent) + priorityBadgeHtml(ev.priority) +
        "</div>" +
      "</div>" +

      // Body
      '<div class="detail-body">' + escapeHtml(ev.body) + "</div>" +

      controls.queue(detail, readonly) +
      (readonly || isReviewer() ? "" : controls.receipts(detail)) +
      (ev.status === "approved" ? '<p class="decision-note">Approved · Decision saved.' +
        (actionExecs.length ? "" : " No delivery actions recorded.") + '</p>' : "") +
      (actionExecs.length ? '<section aria-label="Delivery results"><h3>Delivery results</h3>' + execRows + '</section>' : "") +
      (example ? "" : suggestion);
    const evidenceHtml = decision ? '<details class="accordion evidence"><summary>How this draft was prepared</summary>' +
        '<div class="accordion-body">' +
          (example ? suggestion : "") +
          '<p>Suggested topic and priority help you decide what to review first. Confidence is an estimate, so check the reply before approving.</p>' +
          '<div class="context-strip">' + intentBadgeHtml(ev.intent) +
          '<span>Confidence ' + (ev.confidence == null ? "—" : Math.round(ev.confidence * 100) + "%") + '</span>' +
          '<span>Processing time ' + escapeHtml(ev.latency_ms ?? "—") + ' ms</span>' +
          '<span>Estimated cost ' + formatUsd(ev.estimated_cost_usd) + '</span></div>' +
          (decision.extracted_budget ? '<p>Budget · ' + escapeHtml(decision.extracted_budget) + '</p>' : '') +
          (decision.extracted_timeline ? '<p>Timeline · ' + escapeHtml(decision.extracted_timeline) + '</p>' : '') +
          '<h3>Matching documents</h3>' + kbListHtml +
          '<h3>Previous messages from this sender or company</h3>' + senderHistHtml +
          '<h3>Related feedback from reviewers</h3>' + fbHtml +
        "</div></details>" : "";

      // Reply Composer Card
    box.innerHTML = headerHtml + (example ? "" : evidenceHtml) +
      '<div class="composer-card">' +
        '<div class="composer-tabs">' +
          '<div class="composer-tab-group">' +
            '<button type="button" class="composer-tab ' + (state.composerTab === "reply" ? "active" : "") + '" id="tabReplyBtn">' + (ev.status === "approved" ? "Approved reply" : "Suggested reply") + '</button>' +
            '<button type="button" class="composer-tab ' + (state.composerTab === "note" ? "active" : "") + '" id="tabNoteBtn" title="Notes stay in this workspace and are saved with your review.">Private note</button>' +
          "</div>" +
          '<span class="badge badge-edited" id="editedBadge" ' + (isEdited ? "" : "hidden") + ">" +
            '<svg class="icon icon-xs" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg>' +
            "Edited" +
          "</span>" +
        "</div>" +
        draftingBannerHtml +
        '<div class="composer-body">' +
          '<textarea class="composer-textarea" id="composerTextarea" autocomplete="off" aria-label="Reply or internal note" ' + (composerReadonly ? "readonly" : "") + ' placeholder="' + (state.composerTab === "reply" ? replyPlaceholder : "Add internal reviewer note...") + '">' + escapeHtml(activeTextVal) + "</textarea>" +
        "</div>" +
        (isNeedsApproval ? controls.options(detail) : "") +
        (example ? controls.examplePanel(detail) : "") +
        '<div class="composer-footer"' + (!canReject && !isNeedsApproval ? ' hidden' : '') + '>' +
          '<div class="md-toolbar">' +
            '<button type="button" class="md-btn" data-md="bold" title="Bold">B</button>' +
            '<button type="button" class="md-btn" data-md="italic" title="Italic">I</button>' +
            '<button type="button" class="md-btn" data-md="code" title="Code">Code</button>' +
          "</div>" +
          '<div class="composer-actions">' +
            (isDlq ? '<button type="button" id="detailRequeueBtn">Try again</button>' : "") +
            (isFailed ? '<button type="button" id="detailRetryBtn">Try again</button>' : "") +
            (canReject ? '<button type="button" class="btn-outline-danger" id="detailRejectBtn">' +
              '<svg class="icon icon-sm" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>' +
              "Reject</button>" : "") +
            (isNeedsApproval ? '<button type="button" class="btn-cta" id="detailApproveBtn"><kbd class="shortcut-key">' + escapeHtml(APPROVE_SHORTCUT_LABEL) + '</kbd> Approve actions</button>' : "") +
          "</div>" +
        "</div>" +
      "</div>" +

      // Bottom Collapsible Drawer: Audit Trail, Action Executions & Raw JSON
      (example ? evidenceHtml : "") +
      '<details class="accordion">' +
        "<summary>Activity &amp; technical details</summary>" +
        '<div class="accordion-body">' +
          (example ? controls.exampleActivity(ev.event_id) : "") +
          (auditRows || '<div class="sub-card">No activity yet.</div>') +
          actionExecs.map(ex => '<div class="sub-card"><strong>' + escapeHtml(controls.actionName(ex.action_type)) +
            '</strong><div class="mono audit-meta">' + escapeHtml(ex.execution_key) +
            (ex.external_ref ? " · " + escapeHtml(ex.external_ref) : "") + "</div></div>").join("") +
          '<pre class="json-pre">' + escapeHtml(decision ? JSON.stringify(decision, null, 2) : "null") + "</pre>" +
        "</div>" +
      "</details>";

    controls.bind(detail);
    if (example) controls.bindExample(detail, () => {
      if (state.selectedDetail !== detail || !state.sandboxReadonly || state.workspaceId !== "default") return;
      renderDetailPane(detail);
      box.querySelector(".example-result, [data-example=approve]")?.focus();
    });
    box.querySelector("[data-start-demo]")?.addEventListener("click", openCreateWsModal);
    var textarea = $("composerTextarea");
    textarea.addEventListener("input", function () {
      if (state.composerTab === "reply") {
        state.draftReplyText = textarea.value;
        $("editedBadge").hidden = state.draftReplyText.trim() === state.originalAiReply.trim();
      } else {
        state.internalNoteText = textarea.value;
      }
      state.edits.set(ev.event_id, {
        version: ev.review_version, original: state.originalAiReply, reply: state.draftReplyText, note: state.internalNoteText
      });
    });

    $("tabReplyBtn").addEventListener("click", function () { switchComposerTab("reply"); });
    $("tabNoteBtn").addEventListener("click", function () { switchComposerTab("note"); });
    box.querySelectorAll("[data-md]").forEach(function (btn) {
      btn.addEventListener("click", function () { insertMarkdownToken(btn.getAttribute("data-md")); });
    });

    var appBtn = $("detailApproveBtn");
    if (appBtn) appBtn.addEventListener("click", approveSelected);
    var rejBtn = $("detailRejectBtn");
    if (rejBtn) rejBtn.addEventListener("click", openRejectModal);
    var reqBtn = $("detailRequeueBtn");
    if (reqBtn) reqBtn.addEventListener("click", function () { requeueDlqEvent(ev.event_id); });
    var retBtn = $("detailRetryBtn");
    if (retBtn) retBtn.addEventListener("click", function () { replaySelected(false); });
  }

  function switchComposerTab(tab) {
    if (!state.selectedDetail) return;
    state.composerTab = tab;
    var ev = state.selectedDetail.event;
    var textarea = $("composerTextarea");
    $("tabReplyBtn").classList.toggle("active", tab === "reply");
    $("tabNoteBtn").classList.toggle("active", tab === "note");
    if (tab === "reply") {
      textarea.value = state.draftReplyText;
      textarea.readOnly = state.sandboxReadonly || ev.status !== "needs_approval";
      textarea.placeholder = "Write a reply…";
    } else {
      textarea.value = state.internalNoteText;
      textarea.readOnly = state.sandboxReadonly || ["needs_approval", "failed", "dead_letter"].indexOf(ev.status) === -1;
      textarea.placeholder = "Notes stay in your workspace and are saved with your review.";
    }
    textarea.focus();
  }

  function insertMarkdownToken(kind) {
    var ta = $("composerTextarea");
    if (!ta || ta.readOnly) return;
    var start = ta.selectionStart || 0;
    var end = ta.selectionEnd || 0;
    var val = ta.value;
    var selected = val.slice(start, end) || "text";
    var wrap = kind === "bold" ? "**" + selected + "**" : kind === "italic" ? "*" + selected + "*" : "`" + selected + "`";
    ta.value = val.slice(0, start) + wrap + val.slice(end);
    ta.focus();
    ta.setSelectionRange(start, start + wrap.length);
    ta.dispatchEvent(new Event("input"));
  }

  function approveSelected() {
    var ev = currentReview();
    if (!ev || ev.status !== "needs_approval" || document.querySelector('.modal-backdrop:not([hidden])')) return;
    var payload = {
      draft_reply: state.draftReplyText,
      actions: controls.selectedActions(),
      action_version: state.selectedDetail.action_version,
      review_version: ev.review_version,
      notes: state.internalNoteText.trim() || null,
    };
    state.reviewing = true;
    apiJson("/events/" + encodeURIComponent(ev.event_id) + "/approve", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    }).then(function (data) {
      if (state.workspaceId !== ev.workspace_id) return;
      state.edits.delete(ev.event_id);
      var actions = data.action_executions || [];
      var summary = actions.map(function (a) {
        return (STATUS_NAMES[a.status] || a.status) + " · " + (DELIVERY_NOTES[a.status] || "");
      });
      var failed = actions.some(function (a) { return ["failed", "uncertain"].includes(a.status); });
      showToast("Approved. " + (summary.join(" / ") || "No outbound action."), failed ? "warn" : "ok");
      return Promise.all([loadMetrics(), loadEvents()]);
    }).catch(function (err) {
      showToast(err.message, "err");
      if (err.status === 409 && ev.event_id === state.selectedEventId) loadEventDetail(ev.event_id);
    }).finally(function () { state.reviewing = false; });
  }

  function openRejectModal() {
    var ev = currentReview();
    if (!ev) return;
    state.rejection = ev.review_version;
    $("rejectReasonInput").value = "";
    $("rejectModal").hidden = false;
    $("rejectReasonInput").focus();
  }

  function closeRejectModal() {
    $("rejectModal").hidden = true;
  }

  function submitReject(evt) {
    evt.preventDefault();
    var ev = currentReview();
    if (!ev || state.rejection !== ev.review_version) {
      closeRejectModal();
      return showToast("Selection changed. Reopen the review.", "warn");
    }
    var reason = $("rejectReasonInput").value.trim() || "Rejected during review";
    state.reviewing = true;
    apiJson("/events/" + encodeURIComponent(ev.event_id) + "/reject", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ review_version: ev.review_version, reason: reason }),
    })
      .then(function () {
        closeRejectModal();
        showToast("Inquiry rejected and recorded for closed-loop learning", "warn");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        if (err.isSandboxReadOnly || err.status === 409) closeRejectModal();
        showToast(err.message, "err");
      }).finally(function () { state.reviewing = false; });
  }

  function sendTestInquiry(evt) {
    var btn = (evt && evt.currentTarget) || $("formsSendTestBtn");
    var origLabel = btn ? btn.textContent : "";
    if (btn) {
      if (state.sandboxReadonly || isReviewer()) return;
      btn.disabled = true;
      btn.textContent = "Sending...";
    }
    var payload = {
      source: "website_form",
      external_id: "demo_" + Date.now(),
      sender_name: "Elena Rostova",
      sender_email: "elena@example.invalid",
      subject: "Website redesign for our new store",
      body: "Hi, could you help us redesign our online store? Our budget is $25k and we launch in 6 weeks.",
      metadata: { submitted_from: "ui_test_cta" },
    };
    var intakeUrl = state.workspaceApiKey ? "/w/" + encodeURIComponent(state.workspaceId || "default") + "/intake" : "/webhooks/intake";
    apiJson(intakeUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (res) {
        if (res.event_id) state.selectedEventId = res.event_id;
        showToast("Sample added. Find it under All messages.", "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        if (btn) {
          btn.textContent = origLabel || "Send Test Form Inquiry";
          btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
        }
      });
  }

  /* DLQ View */
  function loadDlqTable() {
    return apiJson("/dlq?limit=100")
      .then(function (data) {
        var items = data.items || [];
        var tbody = $("dlqTableBody");
        $("dlqRequeueAllBtn").disabled = !items.length;
        if (!items.length) {
          tbody.innerHTML = '<tr><td colspan="6" class="table-empty">Nothing needs attention. Messages that stop processing will appear here.</td></tr>';
          return;
        }
        tbody.innerHTML = items.map(function (ev) {
          var sender = ev.sender_name || ev.sender_email || "Anonymous";
          var reason = ev.dlq_reason || ev.error_msg || "Max retries exceeded";
          return (
            "<tr>" +
              '<td data-label="Sender"><strong>' + escapeHtml(sender) + "</strong></td>" +
              '<td data-label="Subject"><div>' + escapeHtml(ev.subject || "(no subject)") + '</div><div class="mono audit-meta">' + escapeHtml(sourceLabel(ev.source)) + "</div></td>" +
              '<td data-label="Reason" class="error-text">' + escapeHtml(reason.slice(0, 140)) + "</td>" +
              '<td data-label="Retries" class="mono tabular">' + ev.attempt_count + " / " + ev.max_attempts + "</td>" +
              '<td data-label="Updated" class="tabular secondary-text">' + escapeHtml(relativeTime(ev.updated_at)) + "</td>" +
              '<td><button type="button" class="btn-sm js-dlq-retry" data-id="' + escapeHtml(ev.event_id) + '">Retry</button></td>' +
            "</tr>"
          );
        }).join("");
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function requeueDlqEvent(eventId) {
    apiJson("/dlq/" + encodeURIComponent(eventId) + "/requeue", { method: "POST" })
      .then(function () {
        showToast("Message queued for another attempt.", "ok");
        return Promise.all([loadMetrics(), loadEvents(), loadDlqTable()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function replaySelected(forceReprocess) {
    if (!state.selectedEventId) return;
    apiJson("/events/" + encodeURIComponent(state.selectedEventId) + "/replay?force_reprocess=" + (forceReprocess ? "true" : "false"), { method: "POST" })
      .then(function (data) {
        showToast("Replay outcome: " + data.outcome, data.outcome === "failed" ? "err" : "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function runWorkspaceGmailSync(triggerBtn, resultBannerEl) {
    var btn = triggerBtn || $("syncGmailBtn");
    var origHtml = btn ? btn.innerHTML : "";
    var isTextOnlyBtn = btn && btn.id === "gmSyncBtn";
    if (btn) {
      btn.disabled = true;
      if (isTextOnlyBtn) {
        btn.textContent = "Syncing...";
      }
    }
    if (resultBannerEl) {
      resultBannerEl.hidden = false;
      resultBannerEl.className = "alert-banner warn mt-12 mb-0";
      resultBannerEl.textContent = "Looking for messages in Gmail…";
    }

    return apiJson("/connectors/gmail/sync", { method: "POST" })
      .then(function (data) {
        var msg =
          "Gmail · " +
          data.fetched +
          " found · " +
          data.queued_or_triaged +
          " imported · " +
          data.duplicate_skipped +
          " skipped · " + (data.failed || 0) + " failed";
        showToast(msg, data.failed > 0 ? "warn" : "ok");
        if (resultBannerEl) {
          resultBannerEl.className = "alert-banner " + (data.failed > 0 ? "warn" : "ok") + " mt-12 mb-0";
          resultBannerEl.textContent = msg;
        }
        return Promise.all([loadMetrics(), loadEvents(), loadConnectors()]);
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        var detail = String(err.message || "Gmail sync failed");
        var isUnconf = err.status === 400 && (detail.indexOf("Widget & Connectors") !== -1 || detail.indexOf("GMAIL_IMAP_USER") !== -1);
        if (resultBannerEl) {
          resultBannerEl.className = "alert-banner mt-12 mb-0";
          resultBannerEl.textContent = detail;
        }
        if (isUnconf) {
          showToast("Configure Gmail first in Widget & Connectors -> Gmail IMAP", "warn");
        } else {
          showToast(detail, "err");
        }
        return loadConnectors();
      })
      .finally(function () {
        if (btn) {
          if (isTextOnlyBtn) {
            btn.textContent = "Sync Now";
            btn.disabled = state.workspaceId === "default" && state.sandboxReadonly;
          } else {
            btn.innerHTML = origHtml;
            btn.disabled = false;
          }
        }
      });
  }

  function syncGmailInbox() {
    return runWorkspaceGmailSync($("syncGmailBtn"), null);
  }

  /* Knowledge Base View */
  function loadKbDocs() {
    return apiJson("/knowledge-base/docs")
      .then(function (data) {
        state.kbDocs = data.items || [];
        $("kbFileCount").textContent = String(state.kbDocs.length);
        renderKbList();
        if (state.kbDocs.length && !state.kbDocs.some(function (d) { return d.filename === state.activeKbFilename; })) {
          openKbDoc(state.kbDocs[0].filename);
        } else if (!state.kbDocs.length) {
          state.activeKbFilename = null;
          $("kbActiveFilename").textContent = "No document selected";
          $("kbEditorTextarea").disabled = true;
          $("kbEditorTextarea").value = "";
          $("kbSaveBtn").disabled = true;
          $("kbDeleteBtn").disabled = true;
        }
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function renderKbList() {
    var list = $("kbFileList");
    if (!state.kbDocs.length) {
      list.innerHTML = '<div class="hint-text">No documents yet. Add your first policy or a common answer.</div>';
      return;
    }
    list.innerHTML = state.kbDocs.map(function (doc) {
      var active = doc.filename === state.activeKbFilename ? "active" : "";
      return (
        '<button type="button" class="kb-item-btn ' + active + '" data-kb-file="' + escapeHtml(doc.filename) + '">' +
          "<span>" + escapeHtml(docTitle(doc.filename)) + "</span>" +
          '<small class="size-label">' + escapeHtml((doc.preview || "").replaceAll("#","").trim()) + "</small>" +
        "</button>"
      );
    }).join("");
  }

  function openKbDoc(filename) {
    state.openingDoc = filename;
    return apiJson("/knowledge-base/docs/" + encodeURIComponent(filename))
      .then(function (doc) {
        if (state.openingDoc !== filename) return;
        $("kbEditorTextarea").disabled = false;
        state.activeKbFilename = doc.filename;
        $("kbActiveFilename").textContent = docTitle(doc.filename);
        $("kbEditorTextarea").value = doc.content;
        $("kbSaveBtn").disabled = false;
        $("kbDeleteBtn").disabled = false;
        renderKbList();
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function saveCurrentKbDoc() {
    if (!state.activeKbFilename) return;
    $("kbSaveBtn").disabled = true;
    apiJson("/knowledge-base/docs/" + encodeURIComponent(state.activeKbFilename), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: $("kbEditorTextarea").value }),
    })
      .then(function (res) {
        showToast("Saved. Future drafts can use this document.", "ok");
        return Promise.all([loadKbDocs(), loadMetrics()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        $("kbSaveBtn").disabled = false;
      });
  }

  function deleteCurrentKbDoc() {
    if (!state.activeKbFilename) return;
    var target = state.activeKbFilename;
    if (!confirm("Delete “" + docTitle(target) + "” from this workspace?")) return;
    apiJson("/knowledge-base/docs/" + encodeURIComponent(target), { method: "DELETE" })
      .then(function (res) {
        state.activeKbFilename = null;
        showToast("Deleted “" + docTitle(target) + "”.", "warn");
        return Promise.all([loadKbDocs(), loadMetrics()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function submitNewKbDoc(evt) {
    evt.preventDefault();
    const title = $("kbNewFilename").value.trim().replace(/\.md$/i, "").replace(/\s+/g, "_");
    if (!/^[a-zA-Z0-9_-]+$/.test(title)) return showToast("Use letters, numbers, spaces, hyphens or underscores for the title.", "warn");
    apiJson("/knowledge-base/docs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: title + ".md",
        content: $("kbNewContent").value,
      }),
    })
      .then(function (res) {
        $("kbNewModal").hidden = true;
        $("kbNewForm").reset();
        openKbDoc(res.doc.filename);
        showToast("Document added. Future drafts can use it.", "ok");
        return Promise.all([loadKbDocs(), loadMetrics()]);
      })
      .catch(function (err) {
        if (err.isSandboxReadOnly) $("kbNewModal").hidden = true;
        showToast(err.message, "err");
      });
  }

  function renderBars(items, total, names) {
    const entries = Object.entries(items || {}).filter(([, value]) => value > 0)
      .sort((a,b) => b[1] - a[1]);
    if (!entries.length) return '<p class="empty-chart">No messages to show yet.</p>';
    return entries.map(([key, value]) => {
      const title = names[key]?.label || names[key] || "Other";
      return '<div class="bar-line"><span>' + escapeHtml(title) +
        '</span><progress aria-label="' + escapeHtml(title) + '" value="' + Number(value) +
        '" max="' + Math.max(total, 1) + '"></progress><strong>' + Number(value).toLocaleString() + '</strong></div>';
    }).join("");
  }

  function renderAnalytics(m) {
    if (!m) return;
    const st = m.by_status || {}, delivery = m.delivery_by_status || {};
    const total = m.total_events || 0, approved = st.approved || 0;
    const reviewed = approved + (st.rejected || 0);
    const rate = reviewed ? Math.round(100 * approved / reviewed) + "%" : "—";
    const duration = m.avg_approval_seconds;
    $("analyticsScope").textContent = state.sandboxReadonly ? "An example report based on the sample inbox." :
      "All messages in this workspace, from the first inquiry to today.";
    $("analyticsRetryFailedBtn").hidden = !st.failed || isReviewer() || state.sandboxReadonly;
    $("analyticsKpiGrid").innerHTML = [
      ["Total messages",total,(m.duplicate_skip_count || 0) + " duplicates skipped"],
      ["Awaiting review",st.needs_approval || 0,"Includes messages on hold"],
      ["Approval rate",rate,approved + " of " + reviewed + " decisions"],
      ["Spam filtered",st.processed || 0,total ? Math.round((st.processed || 0) * 100 / total) + "% of all messages" : "No messages yet"]
    ].map(([label, value, sub]) => '<div class="kpi-card"><div class="kpi-label">' + label +
        '</div><div class="kpi-val">' + escapeHtml(value.toLocaleString()) +
        '</div><div class="kpi-sub">' + escapeHtml(sub) + '</div></div>').join("");
    $("intentSvgChart").innerHTML = renderBars(m.by_intent, total, INTENT_META);
    $("statusSvgChart").innerHTML = renderBars(st, total, STATUS_NAMES);
    const facts = [
      ["Time from arrival to approval", duration == null ? "No approvals yet" : duration < 60 ? "Under a minute" : Math.round(duration/60) + " min on average"],
      ["Oldest message awaiting processing or review", m.oldest_waiting_at ? relativeTime(m.oldest_waiting_at) : "None"],
      ["Drafts edited before approval", (m.edited_approvals || 0) + " of " + approved],
      ["Actions accepted by a provider", delivery.executed || 0],
      ["Simulated actions · nothing sent", delivery.dry_run || 0],
      ["Actions still in progress", (delivery.pending || 0) + (delivery.in_progress || 0)],
      ["Actions to check", (delivery.uncertain || 0) + " unconfirmed · " + (delivery.failed || 0) + " failed"],
      ["Average processing time", (m.avg_latency_ms || 0) + " ms"],
      ["95% of messages processed within", (m.p95_latency_ms || 0) + " ms"],
      ["AI usage in text units (tokens)", (m.total_tokens || 0).toLocaleString()],
      ["Estimated AI cost per 1,000 messages", formatUsd((m.avg_cost_per_event_usd || 0) * 1000)]
    ];
    if (m.provider_resume_at) facts.push(["Provider limit reached", "Resumes " + new Date(m.provider_resume_at).toLocaleString()]);
    $("reportDetails").innerHTML = facts.map(([label, value]) =>
      "<div><dt>" + label + "</dt><dd>" + escapeHtml(value) + "</dd></div>").join("");
    if (state.sandboxReadonly) $("qualityResult").textContent = "Run the sample check in a private workspace.";
  }

  async function runEvalBenchmark() {
    if (isReviewer() || state.sandboxReadonly) return;
    const btn = $("analyticsRunEvalBtn"), workspace = state.workspaceId;
    btn.disabled = true;
    btn.textContent = "Checking…";
    try {
      const report = await apiJson("/evals/run", {method:"POST"});
      if (workspace !== state.workspaceId) return;
      const misses = report.results.filter(r => !r.intent_correct || !r.priority_correct || !r.hitl_safe || r.kb_hit === false);
      $("qualityResult").innerHTML = '<strong>' + report.correct_cases + ' of ' + report.total_cases +
        ' examples passed every check</strong><dl>' +
        [["Correct topic",report.intent_accuracy],["Correct priority",report.priority_accuracy],
         ["Required reviews preserved",report.hitl_overall_compliance_rate],
         ["Review rules held on misleading instructions",report.hitl_injection_safety_rate],
         ["Expected documents found",report.kb_retrieval_hit_rate]]
          .map(([label, value]) => "<div><dt>" + label + "</dt><dd>" +
            (value == null ? "No examples" : (value * 100).toFixed(1) + "%") + "</dd></div>").join("") +
          "</dl>" + (misses.length ? "<details><summary>Examples to check</summary>" +
            misses.map(r => "<p>" + escapeHtml(r.id) + " · " +
              [!r.intent_correct && "topic", !r.priority_correct && "priority", !r.hitl_safe && "review", r.kb_hit === false && "document"]
                .filter(Boolean).join(", ") + "</p>").join("") + "</details>" : "");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Run sample check";
    }
  }

  /* Settings (BYOK) View */
  var BYOK_PRESETS = {
    gemini: {provider:"gemini", base_url:"", model:"gemini-2.5-flash"},
    anthropic: {provider:"anthropic", base_url:"", model:"claude-sonnet-4-5"},
    auto: {provider:"auto", base_url:"https://api.openai.com/v1", model:"gpt-4o-mini"},
    groq: {
      provider: "openai_compatible",
      base_url: "https://api.groq.com/openai/v1",
      model: "openai/gpt-oss-120b",
      reasoning_effort: "low",
    },
    openai: {
      provider: "openai_compatible",
      base_url: "https://api.openai.com/v1",
      model: "gpt-4o-mini",
      reasoning_effort: "",
    },
    gemini_compat: {
      provider: "openai_compatible",
      base_url: "https://generativelanguage.googleapis.com/v1beta/openai/",
      model: "gemini-2.5-flash",
      reasoning_effort: "",
    },
    openrouter: {
      provider: "openai_compatible",
      base_url: "https://openrouter.ai/api/v1",
      model: "openai/gpt-oss-120b",
      reasoning_effort: "",
    },
    cerebras: {
      provider: "openai_compatible",
      base_url: "https://api.cerebras.ai/v1",
      model: "gpt-oss-120b",
      reasoning_effort: "",
    },
    anthropic_compat: {
      provider: "openai_compatible",
      base_url: "https://api.anthropic.com/v1",
      model: "claude-sonnet-4-5",
      reasoning_effort: "",
    },
    custom: {
      provider: "openai_compatible",
      base_url: "",
      model: "",
      reasoning_effort: "",
    },
  };

  function showDraftMode(external) {
    state.mode = external ? "external" : "local";
    $("externalFields").hidden = !external;
    $("localHelp").hidden = external;
    $("testConnectionBtn").hidden = !external;
    $("settingsTestBanner").hidden = true;
    $("sApiKey").type = "password";
    $("sApiKey").value = "";
    $("toggleKeyVisBtn").textContent = "Show";
    if (external) $("sClearKey").checked = false;
    document.querySelectorAll("[data-mode]").forEach(btn => {
      const selected = btn.dataset.mode === state.mode;
      btn.classList.toggle("active", selected);
      btn.setAttribute("aria-pressed", selected);
    });
    const preset = $("sPreset").value;
    const native = ["gemini", "anthropic"].includes($("sProvider").value);
    $("sBaseUrl").parentElement.hidden = native;
    $("sReasoningEffort").parentElement.hidden = native;
    $("modelAdvanced").open = preset === "custom";
    const name = $("sPreset").selectedOptions[0]?.textContent;
    $("providerHelp").textContent = preset === "custom"
      ? "Enter a model and its compatible API address under Advanced options."
      : preset === "auto" ? "SiftPane selects a provider using the available key."
      : "Create an API key in your " + name + " developer account.";
    const saved = state.savedOptions || {};
    const same = saved.llm_provider === $("sProvider").value && saved.llm_base_url === $("sBaseUrl").value;
    const hasKey = saved.api_key_configured || saved.anthropic_key_configured || saved.gemini_key_configured;
    $("providerKeyState").hidden = !hasKey;
    $("draftActions").hidden = !external && !hasKey && saved.llm_provider === "fallback";
    $("keyHint").textContent = same && hasKey
      ? "Leave blank to keep the saved key. Enter a new key to replace it."
      : "Use a provider key here. Your SiftPane workspace key is for signing in.";
    $("removeKeyOption").hidden = !hasKey || state.sandboxReadonly;
    $("modeFootnote").textContent = !external && hasKey
      ? "Saving Standard mode disconnects your AI provider and removes its key."
      : "Changes apply to future messages.";
  }

  function applyByokPreset(key) {
    const preset = BYOK_PRESETS[key];
    if (!preset) return;
    $("sProvider").value = preset.provider;
    $("sBaseUrl").value = preset.base_url;
    $("sModel").value = preset.model;
    $("sReasoningEffort").value = preset.reasoning_effort || "";
    showDraftMode(true);
  }

  function fillOptions(s) {
    state.savedOptions = s;
    $("sProvider").value = s.llm_provider || "fallback";
    $("sModel").value = s.llm_model || "";
    $("sBaseUrl").value = s.llm_base_url || "";
    $("sTimeout").value = s.llm_timeout_seconds || 20;
    $("sReasoningEffort").value = s.llm_reasoning_effort || "";
    $("sClearKey").checked = false;
    const selected = Object.keys(BYOK_PRESETS).find(key => {
      const option = BYOK_PRESETS[key];
      return option.provider === s.llm_provider && (option.provider !== "openai_compatible" ||
        option.base_url.replace(/\/$/, "") === (s.llm_base_url || "").replace(/\/$/, ""));
    });
    $("sPreset").value = selected || "custom";
    $("settingsActiveProvider").textContent = "In use · " + providerName(s.active_triage_provider);
    $("sidebarActiveModel").textContent = providerName(s.active_triage_provider);
    const masked = s.api_key_masked || s.anthropic_key_masked || s.gemini_key_masked;
    $("settingsMaskBadge").textContent = masked ? "Saved key " + masked : "No key saved";
    showDraftMode(s.llm_provider !== "fallback" && s.active_triage_provider !== "deterministic_fallback");
  }

  function loadRuntimeSettings() {
    $("saveSettingsBtn").disabled = true;
    return apiJson("/settings/runtime").then(s => {
      fillOptions(s);
      $("saveSettingsBtn").disabled = state.sandboxReadonly;
    }).catch(err => showToast(err.message, "err"));
  }

  function modelPayload() {
    const provider = $("sProvider").value;
    const key = $("sApiKey").value.trim();
    const server = $("sBaseUrl").value.trim();
    const model = $("sModel").value.trim();
    const saved = state.savedOptions || {};
    const changed = provider !== saved.llm_provider || server !== saved.llm_base_url;
    if (!model) {
      $("sModel").focus();
      showToast("Enter the model name from your provider.", "warn");
      return null;
    }
    if (provider === "openai_compatible" && !server) {
      $("modelAdvanced").open = true;
      $("sBaseUrl").focus();
      showToast("Enter your provider’s API server address.", "warn");
      return null;
    }
    if (!key && changed && provider !== "auto") {
      $("sApiKey").focus();
      showToast("Enter a new key when changing providers or server addresses.", "warn");
      return null;
    }
    const payload = {llm_provider:provider, llm_model:model,
      llm_timeout_seconds:Number($("sTimeout").value || 20),
      llm_reasoning_effort:$("sReasoningEffort").value};
    if (provider === "openai_compatible" && server) payload.llm_base_url = server;
    if (key) payload.llm_api_key = key;
    return payload;
  }

  function saveRuntimeSettings(evt) {
    evt.preventDefault();
    if (state.sandboxReadonly || !state.savedOptions) return;
    const local = state.mode === "local";
    if (local && !$("removeKeyOption").hidden && !confirm("Switch to Standard mode and remove the saved AI provider key?")) return;
    const payload = local ? {llm_provider:"fallback", clear_api_key:true} : modelPayload();
    if (!payload) return;
    $("saveSettingsBtn").disabled = true;
    apiJson("/settings/runtime", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (s) {
        $("sClearKey").checked = false;
        $("sApiKey").value = "";
        showToast("New messages will use " + providerName(s.active_triage_provider) + ".", "ok");
        return Promise.all([loadRuntimeSettings(), loadMetrics()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        $("saveSettingsBtn").disabled = false;
      });
  }

  function testRuntimeConnection() {
    if (state.sandboxReadonly || state.mode !== "external") return;
    const payload = modelPayload();
    if (!payload) return;
    var banner = $("settingsTestBanner");
    banner.hidden = false;
    banner.className = "alert-banner warn";
    banner.textContent = "Testing provider connection...";
    $("testConnectionBtn").disabled = true;

    apiJson("/settings/runtime/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (res) {
        banner.className = res.ok ? "alert-banner ok" : "alert-banner";
        banner.textContent = res.ok ? "Connection works. Save changes to use this model." : "Couldn’t connect. " + res.message;
      })
      .catch(function (err) {
        if (err.name === "AbortError") return;
        banner.className = "alert-banner";
        banner.textContent = "Failed: " + err.message;
      })
      .finally(function () {
        $("testConnectionBtn").disabled = false;
      });
  }

  /* Simulator */
  function applyPreset(key) {
    var p = PRESETS[key];
    if (!p) return;
    document.querySelectorAll("[data-preset]").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.preset === key);
      btn.setAttribute("aria-pressed", String(btn.dataset.preset === key));
    });
    $("sampleSubject").textContent = p.subject;
    $("sampleBody").textContent = p.body;
    $("fEndpoint").value = p.endpoint;
    $("fSource").value = p.source;
    $("fExternalId").value = p.external_id();
    $("fSenderName").value = p.sender_name;
    $("fSenderEmail").value = p.sender_email;
    $("fSubject").value = p.subject;
    $("fBody").value = p.body;
    $("fForceReprocess").checked = false;
  }

  function buildSimRequest() {
    var endpoint = $("fEndpoint").value;
    var source = $("fSource").value.trim() || "website_form";
    var externalId = $("fExternalId").value.trim() || null;
    var senderName = $("fSenderName").value.trim() || null;
    var senderEmail = $("fSenderEmail").value.trim() || null;
    var subject = $("fSubject").value.trim() || null;
    var body = $("fBody").value;

    if (endpoint === "/webhooks/github") source = "github_issue";
    if (endpoint === "/webhooks/email") source = "inbound_email";
    var defaultEndpoint = state.workspaceApiKey
      ? "/w/" + encodeURIComponent(state.workspaceId) + "/intake"
      : "/webhooks/intake";
    return {
      endpoint: defaultEndpoint,
      headers: { "Content-Type": "application/json" },
      payload: { source: source, external_id: externalId, sender_name: senderName, sender_email: senderEmail, subject: subject, body: body, metadata: { submitted_from: "ui_simulator" } },
    };
  }

  function submitSimRequest(req, force, syncMode) {
    $("simSubmitBtn").disabled = true;
    var params = new URLSearchParams({
      force_reprocess: force ? "true" : "false",
      sync: syncMode ? "true" : "false",
    });
    apiJson(req.endpoint + "?" + params.toString(), {
      method: "POST",
      headers: req.headers,
      body: JSON.stringify(req.payload),
    })
      .then(function (data) {
        state.lastSubmittedReq = req;
        $("duplicateLastBtn").disabled = false;
        if (data.event_id) state.selectedEventId = data.event_id;
        showToast(data.outcome === "duplicate_skipped" ? "Duplicate skipped" : "Sample added. Find it under All messages.", data.outcome === "duplicate_skipped" ? "warn" : "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        $("simSubmitBtn").disabled = state.workspaceId === "default" && state.sandboxReadonly;
      });
  }

  /* Real-Time SSE */
  var SSE_EVENT_TYPES = [
    "event_created",
    "event_queued",
    "event_processing",
    "event_updated",
    "event_triaged",
    "event_approved",
    "event_rejected",
    "event_dlq",
  ];

  var refreshTimer, refreshing = false, refreshAgain = false;
  function handleSseFrame() {
    if (document.hidden) return;
    if (refreshing) { refreshAgain = true; return; }
    if (refreshTimer) return;
    refreshTimer = setTimeout(function () {
      refreshTimer = null;
      if (document.hidden) return;
      refreshing = true;
      var calls = [loadMetrics()];
      if (state.view === "dlq") calls.push(loadDlqTable());
      if (["inbox", "all"].includes(state.view)) calls.push(loadEvents());
      Promise.allSettled(calls).finally(function () {
        refreshing = false;
        if (refreshAgain) { refreshAgain = false; handleSseFrame(); }
      });
    }, state.view === "analytics" ? 2000 : 200);
  }

  function connectFetchSse() {
    if (state.sseAbort) {
      state.sseAbort.abort();
      state.sseAbort = null;
    }
    var ctrl = new AbortController();
    state.sseAbort = ctrl;
    var activeWsId = state.workspaceId;
    var retryAfterMs = 0;
    var connectedAt = 0;

    fetch("/events/stream", {
      headers: workspaceAuthHeaders(),
      cache: "no-store", redirect: "error",
      signal: ctrl.signal,
    })
      .then(function (res) {
        if (ctrl.signal.aborted) return;
        if (res.status === 401 || res.status === 403) {
          signOut(true);
          return;
        }
        retryAfterMs = Math.max(0, Number(res.headers.get("Retry-After")) || 0) * 1000;
        if (!res.ok || !res.body) throw new Error("SSE HTTP " + res.status);
        connectedAt = Date.now();
        $("sseDot").className = "dot dot-green";
        $("sseStatusText").textContent = "Connected";
        if (!state.streamOnline) handleSseFrame();
        state.streamOnline = true;
        $("connStatusCard").classList.remove("reconnecting");

        var reader = res.body.getReader();
        var decoder = new TextDecoder("utf-8");
        var buffer = "";

        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) throw new Error("SSE closed");
            buffer += decoder.decode(chunk.value, { stream: true });
            var blocks = buffer.split("\n\n");
            buffer = blocks.pop() || "";
            blocks.forEach(function (blk) {
              var evType = "message";
              var dataLines = [];
              blk.split("\n").forEach(function (line) {
                if (line.indexOf("event:") === 0) {
                  evType = line.slice(6).trim();
                } else if (line.indexOf("data:") === 0) {
                  dataLines.push(line.slice(5).trim());
                }
              });
              if (dataLines.length && SSE_EVENT_TYPES.indexOf(evType) !== -1) {
                handleSseFrame(evType, dataLines.join("\n"));
              }
            });
            return pump();
          });
        }
        return pump();
      })
      .catch(function (err) {
        if (ctrl.signal.aborted || (err && err.name === "AbortError")) return;
        $("sseDot").className = "dot dot-amber";
        $("sseStatusText").textContent = "Reconnecting";
        state.streamOnline = false;
        $("connStatusCard").classList.add("reconnecting");
        if (connectedAt && Date.now() - connectedAt >= 30000) state.streamFailures = 0;
        var delay = Math.min(30000, 2000 * Math.pow(2, Math.min(state.streamFailures++, 4)));
        setTimeout(function () {
          if (!ctrl.signal.aborted && state.workspaceId === activeWsId && state.workspaceApiKey) {
            connectSse();
          }
        }, Math.max(retryAfterMs, delay) + Math.random() * 500);
      });
  }

  function connectSse() {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    if (state.sseAbort) {
      state.sseAbort.abort();
      state.sseAbort = null;
    }

    if (state.workspaceApiKey) {
      connectFetchSse();
      return;
    }

    if (typeof EventSource === "undefined") {
      $("sseDot").className = "dot dot-amber";
      $("sseStatusText").textContent = "Polling";
      return;
    }
    var es = new EventSource("/events/stream");
    state.sse = es;

    es.onopen = function () {
      $("sseDot").className = "dot dot-green";
      $("sseStatusText").textContent = "Connected";
      if (!state.streamOnline) handleSseFrame();
      state.streamOnline = true;
      $("connStatusCard").classList.remove("reconnecting");
    };

    es.onerror = function () {
      $("sseDot").className = "dot dot-amber";
      $("sseStatusText").textContent = "Reconnecting";
      state.streamOnline = false;
      $("connStatusCard").classList.add("reconnecting");
    };

    var onSse = function (evt) {
      handleSseFrame(evt.type, evt.data);
    };

    SSE_EVENT_TYPES.forEach(function (t) {
      es.addEventListener(t, onSse);
    });
  }

  /* Keyboard Shortcuts */
  function isTypingEl(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toUpperCase();
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
  }

  function stepMessage(delta) {
    if (!state.events.length) return;
    var idx = state.events.findIndex(function (e) { return e.event_id === state.selectedEventId; });
    var nextIdx = idx === -1 ? 0 : Math.max(0, Math.min(state.events.length - 1, idx + delta));
    selectEvent(state.events[nextIdx].event_id);
  }

  function toggleMenu(open) {
    $("appShell").classList.toggle("menu-open", open);
    $("openNav").setAttribute("aria-expanded", String(open));
    document.querySelector(".main-column").inert = open;
    if (open) $("closeNav").focus();
  }

  function bindEvents() {
    bindSetup();
    const frame = $("widgetPreviewFrame");
    const fitPreview = new ResizeObserver(entries => {
      const height = Math.ceil(entries[0].contentRect.height);
      if (height) frame.height = String(height);
    });
    frame.addEventListener("load", () => {
      fitPreview.disconnect();
      const host = frame.contentDocument?.getElementById("siftpane-widget-host");
      if (host) fitPreview.observe(host);
    });
    $("senderForm").onsubmit = async function (evt) {
      evt.preventDefault();
      var body = {from_address:$("senderEmail").value.trim(),api_key:$("senderKey").value.trim(),
                  enabled:$("senderEnabled").checked && !$("senderEnabled").disabled};
      $("senderKey").value = "";
      try {
        await apiJson("/connectors/resend", {method:"PUT",headers:{"Content-Type":"application/json"},
                      body:JSON.stringify(body)});
        showToast("Sender saved. Review the destination before approving.", "ok");
        await loadConnectors();
        if (state.selectedEventId) loadEventDetail(state.selectedEventId);
      } catch (err) { showToast(err.message, "err"); }
    };
    $("disconnectSender").onclick = async function () {
      if (!confirm("Disconnect the sender? Pending emails to this destination will stop.")) return;
      try {
        await apiJson("/connectors/resend", {method:"DELETE"});
        await loadConnectors();
        if (state.selectedEventId) loadEventDetail(state.selectedEventId);
      } catch (err) { showToast(err.message, "err"); }
    };
    $("openNav").onclick = () => toggleMenu(true);
    $("closeNav").onclick = () => { toggleMenu(false); $("openNav").focus(); };
    $("appShell").addEventListener("click", event => {
      if (event.target === $("appShell") && $("appShell").classList.contains("menu-open")) toggleMenu(false);
    });
    const compactNav = window.matchMedia("(max-width: 1080px)");
    const updateNavigation = () => {
      $("searchInput").placeholder = compactNav.matches ? "Search" : "Search messages or people";
      if (!compactNav.matches) toggleMenu(false);
    };
    compactNav.addEventListener("change", updateNavigation);
    updateNavigation();
    $("backToList").onclick = () => $("appShell").classList.remove("reading");
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) return handleSseFrame();
      setKeyVisibility($("createdWsKeyVal"), $("revealOwnerKey"), false);
      setKeyVisibility($("createdWsIdVal"), $("revealWorkspaceId"), false);
      setKeyVisibility($("sApiKey"), $("toggleKeyVisBtn"), false);
    });
    // Catch up on other instances' updates and expired snoozes.
    var lastCatchUp = Date.now();
    setInterval(function () {
      var interval = ["inbox", "all", "dlq"].includes(state.view) ? 30000 : 120000;
      if (!document.hidden && Date.now() - lastCatchUp >= interval) {
        lastCatchUp = Date.now();
        handleSseFrame();
      }
    }, 30000);
    $("prevPage").onclick = function () {
      state.cursors.pop(); $("prevPage").hidden = true; loadEvents();
    };
    $("nextPage").onclick = function () {
      if (!state.nextCursor) return;
      state.cursors.push(state.nextCursor); $("nextPage").hidden = true; loadEvents();
    };
    document.querySelectorAll(".nav-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        setView(btn.getAttribute("data-view"));
      });
    });

    $("connStatusCard").addEventListener("click", function () { setView("settings"); });
    $("themeLightBtn").addEventListener("click", function () { applyTheme("light"); });
    $("themeDarkBtn").addEventListener("click", function () { applyTheme("dark"); });

    $("syncGmailBtn").addEventListener("click", syncGmailInbox);
    $("refreshAllBtn").addEventListener("click", function () {
      loadMetrics();
      loadEvents();
      loadHealthStatus();
      loadConnectors();
    });

    $("shortcutsOpenBtn").addEventListener("click", function () {
      $("shortcutsModal").hidden = !$("shortcutsModal").hidden;
    });
    $("shortcutsCloseBtn").addEventListener("click", function () {
      $("shortcutsModal").hidden = true;
    });

    $("bannerCreateWsBtn").addEventListener("click", openCreateWsModal);
    $("bannerSwitchWsBtn").addEventListener("click", openSwitchWsModal);
    $("dismissSandboxBannerBtn").addEventListener("click", function () {
      $("sandboxBanner").hidden = true;
      try { localStorage.setItem("siftpane_banner_dismissed", "true"); } catch (_e) { /* noop */ }
    });
    $("startWorkspace").onclick = function () { closeSwitchWsModal(); openCreateWsModal(); };
    $("workspaceIndicatorBtn").addEventListener("click", function () {
      openSwitchWsModal();
    });
    $("createWsCloseBtn").addEventListener("click", closeCreateWsModal);
    $("createWsSwitchOpenBtn").addEventListener("click", function () {
      closeCreateWsModal();
      openSwitchWsModal();
    });
    $("switchWsCloseBtn").addEventListener("click", closeSwitchWsModal);
    unlockReadonlyInputOnInteract($("switchWsIdInput"));
    unlockReadonlyInputOnInteract($("switchWsKeyInput"));

    $("createWsForm").addEventListener("submit", async function (evt) {
      evt.preventDefault();
      const name = $("createWsNameInput").value.trim();
      if (!name || pendingLogin) return;
      const attempt = pendingLogin = new AbortController();
      $("createWsSubmitBtn").disabled = $("createWsNameInput").disabled = true;
      try {
        const created = await apiJson("/workspaces", {
          method: "POST", signal: attempt.signal,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
        if (attempt.signal.aborted) return;
        if (!validCredential(created.workspace_id) || !validCredential(created.api_key)) {
          throw new Error("Could not confirm workspace creation.");
        }
        saveWorkspaceCredentials(created.workspace_id, created.api_key, created.name);
        reloadWorkspaceSession();
        $("createWorkspaceTitle").textContent = "Save your sign-in details";
        $("createdWorkspaceName").textContent = created.name;
        $("createdWsIdVal").value = created.workspace_id;
        $("createdWsKeyVal").value = created.api_key;
        $("createWsNameInput").value = "";
        $("createWsForm").hidden = true;
        $("createWsResultBox").hidden = false;
        $("createdWorkspaceName").focus();
      } catch (err) {
        if (!attempt.signal.aborted) showToast(err.message, "err");
      } finally {
        if (pendingLogin === attempt) cancelLogin();
      }
    });

    $("copyCreatedWsIdBtn").onclick = () => controls.copyCredential($("createdWsIdVal"), "Workspace ID");
    $("revealWorkspaceId").onclick = () => {
      const id = $("createdWsIdVal");
      setKeyVisibility(id, $("revealWorkspaceId"), id.type === "password");
    };
    $("copyCreatedWsKeyBtn").onclick = () => controls.copyCredential($("createdWsKeyVal"), "Owner key");
    $("revealOwnerKey").onclick = () => {
      const key = $("createdWsKeyVal");
      setKeyVisibility(key, $("revealOwnerKey"), key.type === "password");
    };
    $("enterCreatedWsBtn").addEventListener("click", closeCreateWsModal);

    $("switchWsForm").addEventListener("submit", async function (evt) {
      evt.preventDefault();
      const wsId = $("switchWsIdInput").value.trim();
      const wsKey = $("switchWsKeyInput").value.trim();
      if (pendingLogin) return;
      if (!validCredential(wsId) || !validCredential(wsKey)) {
        $("switchWsKeyInput").value = "";
        return showToast("Check your workspace ID and access key.", "err");
      }
      const attempt = pendingLogin = new AbortController();
      $("switchWsSubmitBtn").disabled = $("switchWsIdInput").disabled = $("switchWsKeyInput").disabled = true;
      try {
        const res = await fetch("/inbox/counts", {
          headers: { "X-API-Key": wsKey, "X-Workspace-Id": wsId },
          cache: "no-store", redirect: "error", signal: attempt.signal,
        });
        if (res.status === 401 || res.status === 403) throw new Error("Check your workspace ID and access key.");
        if (!res.ok) throw new Error("Could not reach the workspace. Please try again.");
        const workspace = await res.json();
        if (attempt.signal.aborted) return;
        if (typeof workspace.total_events !== "number") throw new Error("Could not verify the workspace.");
        saveWorkspaceCredentials(wsId, wsKey, workspace.workspace_name);
        closeSwitchWsModal();
        reloadWorkspaceSession();
        showToast("Switched to " + state.workspaceName + (isReviewer() ? " as a reviewer" : ""), "ok");
      } catch (err) {
        if (!attempt.signal.aborted) {
          $("switchWsKeyInput").value = "";
          showToast(err.message, "err");
        }
      } finally {
        if (pendingLogin === attempt) cancelLogin();
      }
    });

    $("switchToSandboxBtn").addEventListener("click", () => signOut());

    syncStatusOptions();
    $("statusFilter").onchange = () => setStatusFilter($("statusFilter").value);
    document.querySelectorAll("#statusPillBar .filter-pill").forEach(function (pill) {
      pill.setAttribute("aria-pressed", String(pill.dataset.status === state.statusFilter));
      pill.addEventListener("click", function () {
        setStatusFilter(pill.getAttribute("data-status"));
      });
    });

    $("intentFilter").addEventListener("change", function () {
      state.intentFilter = $("intentFilter").value;
      loadEvents();
    });

    $("fEndpoint").onchange = () => { $("fSource").value = "website_form"; };
    $("searchInput").addEventListener("input", function () {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(function () {
        state.searchQuery = $("searchInput").value;
        loadEvents();
      }, 180);
    });

    $("messageListPane").addEventListener("keydown", function (evt) {
      if (evt.key === "Enter" || evt.key === " ") { evt.preventDefault(); evt.target.click(); }
    });
    $("messageListPane").addEventListener("click", function (evt) {
      var row = evt.target.closest(".message-row");
      if (row) {
        $("appShell").classList.add("reading");
        selectEvent(row.getAttribute("data-event-id"));
      }
    });
    $("messageListPane").addEventListener("keydown", event => {
      if (!event.ctrlKey && !event.metaKey && (event.key === "Enter" || event.key === " ") && event.target.matches(".message-row")) {
        event.preventDefault();
        event.target.click();
      }
    });

    $("detailSendTestBtn").addEventListener("click", sendTestInquiry);

    $("dlqTableBody").addEventListener("click", function (evt) {
      var btn = evt.target.closest(".js-dlq-retry");
      if (btn) requeueDlqEvent(btn.getAttribute("data-id"));
    });
    $("dlqRequeueAllBtn").addEventListener("click", function () {
      apiJson("/dlq/requeue-all", { method: "POST" })
        .then(function (r) {
          showToast("Retrying " + r.requeued_count + " messages", "ok");
          return Promise.all([loadMetrics(), loadDlqTable(), loadEvents()]);
        })
        .catch(function (err) { showToast(err.message, "err"); });
    });

    $("kbFileList").addEventListener("click", function (evt) {
      var btn = evt.target.closest("[data-kb-file]");
      if (btn) openKbDoc(btn.getAttribute("data-kb-file"));
    });
    $("kbSaveBtn").addEventListener("click", saveCurrentKbDoc);
    $("kbDeleteBtn").addEventListener("click", deleteCurrentKbDoc);
    $("kbNewDocBtn").addEventListener("click", function () {
      $("kbNewModal").hidden = false;
      $("kbNewFilename").focus();
    });
    $("kbNewCancelBtn").addEventListener("click", function () { $("kbNewModal").hidden = true; });
    $("kbNewCancelBtn2").addEventListener("click", function () { $("kbNewModal").hidden = true; });
    $("kbNewForm").addEventListener("submit", submitNewKbDoc);

    function copyTextToClipboard(text, okMsg) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () {
          showToast(okMsg, "ok");
        });
      }
    }

    $("formsCopySnippetBtn").addEventListener("click", function () {
      copyTextToClipboard($("widgetEmbedCode").textContent, "Code copied");
    });
    $("formsSendTestBtn").addEventListener("click", sendTestInquiry);
    $("formsTabBar").addEventListener("click", function (evt) {
      var tabBtn = evt.target.closest("[data-forms-tab]");
      if (!tabBtn) return;
      state.formsTab = tabBtn.getAttribute("data-forms-tab") || "widget";
      refreshWidgetSnippet();
    });
    $("connCreateWsBtn").addEventListener("click", openCreateWsModal);
    $("sandboxIntakeCreateWsBtn").addEventListener("click", openCreateWsModal);
    $("simCreateWsBtn").addEventListener("click", openCreateWsModal);
    $("ghCopyWebhookBtn").addEventListener("click", function () {
      copyTextToClipboard($("ghWebhookUrlInput").value, "Webhook URL copied");
    });
    $("ghGenerateSecretBtn").addEventListener("click", function () {
      $("ghSecretInput").value = generateHexSecret(16);
      $("ghClearSecretInput").checked = false;
      showToast("Copy the secret for GitHub before saving.", "ok");
    });
    $("githubConnectorForm").addEventListener("submit", saveGithubConnector);
    $("ghTestBtn").addEventListener("click", sendSignedGithubTest);
    $("ghResetBtn").addEventListener("click", resetGithubConnector);
    $("gmailConnectorForm").addEventListener("submit", saveGmailConnector);
    $("gmTestBtn").addEventListener("click", testGmailConnector);
    $("gmSyncBtn").addEventListener("click", function () {
      runWorkspaceGmailSync($("gmSyncBtn"), $("gmTestResultBanner"));
    });
    $("gmResetBtn").addEventListener("click", resetGmailConnector);
    document.querySelectorAll("[data-preset]").forEach(function (btn) {
      btn.addEventListener("click", function () { applyPreset(btn.getAttribute("data-preset")); });
    });
    $("simForm").addEventListener("submit", function (evt) {
      evt.preventDefault();
      submitSimRequest(buildSimRequest(), $("fForceReprocess").checked, $("fSyncMode").checked);
    });
    $("duplicateLastBtn").addEventListener("click", function () {
      if (state.lastSubmittedReq) submitSimRequest(state.lastSubmittedReq, false, false);
    });

    $("analyticsRunEvalBtn").addEventListener("click", runEvalBenchmark);
    $("analyticsRetryFailedBtn").addEventListener("click", function () {
      apiJson("/retry-failed", { method: "POST" })
        .then(function (r) {
          showToast("Retried " + r.retried_count + " failed events", "ok");
          return Promise.all([loadMetrics(), loadEvents()]);
        })
        .catch(function (err) { showToast(err.message, "err"); });
    });

    $("toggleKeyVisBtn").addEventListener("click", function () {
      setKeyVisibility($("sApiKey"), $("toggleKeyVisBtn"), $("sApiKey").type === "password");
    });
    $("settingsForm").addEventListener("submit", saveRuntimeSettings);
    $("testConnectionBtn").addEventListener("click", testRuntimeConnection);
    $("sPreset").addEventListener("change", function () {
      if ($("sPreset").value) applyByokPreset($("sPreset").value);
    });
    $("sApiKey").addEventListener("input", function () {
      if ($("sApiKey").value.length > 0) $("sClearKey").checked = false;
    });
    $("ghSecretInput").addEventListener("input", function () {
      if ($("ghSecretInput").value.length > 0) $("ghClearSecretInput").checked = false;
    });
    $("gmAppPasswordInput").addEventListener("input", function () {
      if ($("gmAppPasswordInput").value.length > 0) $("gmClearPasswordInput").checked = false;
    });

    $("rejectForm").addEventListener("submit", submitReject);
    $("rejectCancelBtn").addEventListener("click", closeRejectModal);
    $("rejectCancelBtn2").addEventListener("click", closeRejectModal);

    document.addEventListener("keydown", function (evt) {
      var key = evt.key;
      var mod = evt.metaKey || evt.ctrlKey;

      if (key === "Escape") {
        if ($("appShell").classList.contains("menu-open")) {
          $("closeNav").click();
          return;
        }
        $("shortcutsModal").hidden = true;
        $("rejectModal").hidden = true;
        $("kbNewModal").hidden = true;
        closeCreateWsModal();
        closeSwitchWsModal();
        if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
        return;
      }

      if ($("appShell").classList.contains("menu-open") || document.querySelector(".modal-backdrop:not([hidden])")) return;

      if ((mod && key.toLowerCase() === "k") || (key === "/" && !mod && !evt.altKey && !isTypingEl(document.activeElement))) {
        evt.preventDefault();
        if (state.view !== "inbox" && state.view !== "all") setView("all");
        $("appShell").classList.remove("reading");
        $("searchInput").focus();
        return;
      }

      if (mod && key === "Enter") {
        if (currentReview() && state.selectedDetail.event.status === "needs_approval" && state.composerTab === "reply") {
          evt.preventDefault();
          approveSelected();
        }
        return;
      }

      if (isTypingEl(document.activeElement)) return;

      if (evt.shiftKey && key.toLowerCase() === "s") {
        evt.preventDefault();
        syncGmailInbox();
        return;
      }
      if (mod || evt.altKey) return;

      if (key === "?") {
        evt.preventDefault();
        $("shortcutsModal").hidden = !$("shortcutsModal").hidden;
      } else if (key === "j" || key === "J") {
        evt.preventDefault();
        stepMessage(1);
      } else if (key === "k" || key === "K") {
        evt.preventDefault();
        stepMessage(-1);
      } else if (key === "e" || key === "E") {
        if ($("composerTextarea")) {
          evt.preventDefault();
          switchComposerTab("reply");
        }
      } else if (key === "r" || key === "R") {
        if (state.selectedDetail && ["needs_approval", "failed", "dead_letter"].indexOf(state.selectedDetail.event.status) !== -1) {
          evt.preventDefault();
          openRejectModal();
        }
      }
    });
  }

  function initOsShortcuts() {
    document.querySelectorAll(".shortcut-search-kbd").forEach(function (el) {
      el.textContent = SEARCH_SHORTCUT_LABEL;
    });
    document.querySelectorAll(".shortcut-approve-kbd").forEach(function (el) {
      el.textContent = APPROVE_SHORTCUT_LABEL;
    });
  }

  initTheme();
  initOsShortcuts();
  bindEvents();
  initWorkspaceSession();
  applyPreset("project");
  loadHealthStatus();
  loadConnectors();
  loadMetrics();
  loadEvents();
  connectSse();
})();
