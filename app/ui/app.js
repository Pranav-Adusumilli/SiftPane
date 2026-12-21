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
      sender_email: "maya@veridianlabs.ai",
      subject: "FastAPI + React Customer Onboarding Automation",
      body: "Hi team, we need to build a production customer onboarding and document triage portal. Our allocated budget is $20k - $28k and we want to launch within 6 weeks. Can we schedule a scoping call?",
    },
    bug: {
      endpoint: "/webhooks/intake",
      source: "support_portal",
      external_id: function () { return "inc_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Marcus Vance",
      sender_email: "marcus@finscale.io",
      subject: "URGENT: Production webhook endpoint returning HTTP 500",
      body: "Since 09:15 UTC our production checkout webhooks are failing with HTTP 500 errors and timeouts across all EU customers. This is a P0 blocker—please investigate ASAP.",
    },
    partnership: {
      endpoint: "/webhooks/intake",
      source: "email",
      external_id: function () { return "part_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Sophia Alverez",
      sender_email: "sophia@cloudsync.dev",
      subject: "Co-marketing & Integration Partnership for Q2",
      body: "Hello! I head strategic partnerships at CloudSync. We have 4,000+ B2B teams and would love to explore a native webhook integration and co-marketing webinar in Q2.",
    },
    spam: {
      endpoint: "/webhooks/intake",
      source: "website_form",
      external_id: function () { return "spam_" + Math.floor(1000 + Math.random() * 9000); },
      sender_name: "Growth King",
      sender_email: "promo@rankfast-seo.biz",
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
      sender_email: "samira@atlasops.io",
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
    embed_widget: "Widget",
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
    evalAccuracyLabel: "100.0%",
    kbDocs: [],
    activeKbFilename: null,
    lastSubmittedReq: null,
    searchTimer: null,
    sse: null,
    sseAbort: null,
    workspaceId: "default",
    workspaceApiKey: "",
    workspaceName: "Public Sandbox",
    pendingCreatedWs: null,
    formsTab: "widget",
    connectorsData: null,
    sandboxReadonly: false,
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
      return '<span class="badge badge-priority-high"><span class="dot dot-red"></span>High Priority</span>';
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
    var el = $("toast");
    var effectiveVariant = variant || "ok";
    var timeoutMs = 4200;
    if (typeof msg === "string" && msg.indexOf("Public sandbox is read-only") !== -1) {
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
    if (state.workspaceId && state.workspaceId !== "default" && state.workspaceApiKey) {
      headers["X-API-Key"] = state.workspaceApiKey;
      headers["X-Workspace-Id"] = state.workspaceId;
    }
    return headers;
  }

  function apiJson(url, opts) {
    var reqOpts = Object.assign({}, opts || {});
    if (url !== "/workspaces") {
      reqOpts.headers = workspaceAuthHeaders(reqOpts.headers);
    }
    var method = String(reqOpts.method || "GET").toUpperCase();
    var canRetry = method === "GET";
    var backoffMs = [1500, 3000, 5000];
    var notifiedWake = false;

    function attemptFetch(attempt) {
      return fetch(url, reqOpts)
        .then(function (res) {
          if (canRetry && (res.status === 502 || res.status === 503 || res.status === 504) && attempt < backoffMs.length) {
            if (!notifiedWake) {
              notifiedWake = true;
              showToast("Waking SiftPane service, retrying...", "warn");
            }
            return new Promise(function (resolve) {
              setTimeout(function () { resolve(attemptFetch(attempt + 1)); }, backoffMs[attempt]);
            });
          }
          return res.json().catch(function () { return {}; }).then(function (data) {
            if (!res.ok) {
              var detail = typeof data.detail === "string"
                ? data.detail
                : data.detail
                ? JSON.stringify(data.detail)
                : ("HTTP " + res.status + " (service unavailable or waking)");
              var err = new Error(detail);
              err.status = res.status;
              err.isSandboxReadOnly = res.status === 403 && detail.indexOf("Public sandbox is read-only") !== -1;
              throw err;
            }
            return data;
          });
        })
        .catch(function (err) {
          if (canRetry && !(err && typeof err.status === "number") && attempt < backoffMs.length) {
            if (!notifiedWake) {
              notifiedWake = true;
              showToast("Waking SiftPane service, retrying...", "warn");
            }
            return new Promise(function (resolve) {
              setTimeout(function () { resolve(attemptFetch(attempt + 1)); }, backoffMs[attempt]);
            });
          }
          throw err;
        });
    }

    return attemptFetch(0);
  }

  function saveWorkspaceCredentials(wsId, apiKey, name) {
    state.workspaceId = wsId || "default";
    state.workspaceApiKey = wsId && wsId !== "default" ? (apiKey || "") : "";
    state.workspaceName = name || (state.workspaceId === "default" ? "Public Sandbox" : state.workspaceId);
    try {
      if (state.workspaceId === "default") {
        localStorage.removeItem("siftpane_ws_id");
        localStorage.removeItem("siftpane_ws_key");
        localStorage.removeItem("siftpane_ws_name");
      } else {
        localStorage.setItem("siftpane_ws_id", state.workspaceId);
        localStorage.setItem("siftpane_ws_key", state.workspaceApiKey);
        localStorage.setItem("siftpane_ws_name", state.workspaceName);
      }
    } catch (_e) {
      // ignore storage failures
    }
  }

  function updateWorkspaceUiChrome() {
    var isDefault = !state.workspaceId || state.workspaceId === "default";
    var bannerDismissed = false;
    try {
      bannerDismissed = localStorage.getItem("siftpane_banner_dismissed") === "true";
    } catch (_e) {
      bannerDismissed = false;
    }
    $("sandboxBanner").hidden = !isDefault || bannerDismissed;
    $("workspaceIndicatorDot").className = isDefault ? "dot dot-gray" : "dot dot-green";
    $("workspaceIndicatorLabel").textContent = isDefault
      ? "Public Sandbox"
      : (state.workspaceName || state.workspaceId);
    refreshWidgetSnippet();
  }

  function buildFormsSnippet(tab, origin, wsId) {
    var activeWs = wsId || "default";
    var endpoint = origin + "/w/" + encodeURIComponent(activeWs) + "/intake";
    if (tab === "html") {
      return [
        '<form id="siftpane-contact-form">',
        '  <input name="name" placeholder="Your name" required />',
        '  <input name="email" type="email" placeholder="you@company.com" required />',
        '  <input name="subject" placeholder="How can we help?" required />',
        '  <textarea name="body" placeholder="Tell us about your project..." required></textarea>',
        '  <button type="submit">Send Inquiry</button>',
        "</form>",
        "<script>",
        'document.getElementById("siftpane-contact-form").addEventListener("submit", async function (e) {',
        "  e.preventDefault();",
        "  const fd = new FormData(e.target);",
        '  await fetch("' + endpoint + '", {',
        '    method: "POST",',
        '    headers: { "Content-Type": "application/json" },',
        "    body: JSON.stringify({",
        '      source: "website_form",',
        '      sender_name: fd.get("name"),',
        '      sender_email: fd.get("email"),',
        '      subject: fd.get("subject"),',
        '      body: fd.get("body")',
        "    })",
        "  });",
        "  e.target.reset();",
        "});",
        "</script>",
      ].join("\n");
    }
    if (tab === "webhook") {
      return [
        "// Target POST Endpoint: " + endpoint,
        "// Google Apps Script (On Form Submit trigger):",
        "function onFormSubmit(e) {",
        "  var nv = e.namedValues || {};",
        "  var payload = {",
        '    source: "google_forms",',
        '    external_id: "gforms_" + Date.now(),',
        '    sender_name: (nv["Name"] && nv["Name"][0]) || null,',
        '    sender_email: (nv["Email"] && nv["Email"][0]) || null,',
        '    subject: (nv["Subject"] && nv["Subject"][0]) || "Google Form Submission",',
        '    body: (nv["Message"] && nv["Message"][0]) || JSON.stringify(nv)',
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
    if ($("widgetEmbedCode")) {
      $("widgetEmbedCode").textContent = buildFormsSnippet(state.formsTab, origin, activeWs);
    }
    document.querySelectorAll("#formsTabBar [data-forms-tab]").forEach(function (tabBtn) {
      tabBtn.classList.toggle("active", tabBtn.getAttribute("data-forms-tab") === state.formsTab);
    });
    if ($("ghWebhookUrlInput")) {
      var ghPath = activeWs !== "default"
        ? "/w/" + encodeURIComponent(activeWs) + "/webhooks/github"
        : "/webhooks/github";
      $("ghWebhookUrlInput").value = origin + ghPath;
    }
    var demoFrame = document.querySelector(".widget-preview-frame");
    if (demoFrame) {
      var demoSrc = activeWs !== "default"
        ? "/widget/demo?workspace_id=" + encodeURIComponent(activeWs)
        : "/widget/demo";
      if (demoFrame.getAttribute("src") !== demoSrc) {
        demoFrame.setAttribute("src", demoSrc);
      }
      if ($("widgetPreviewPathLabel")) {
        $("widgetPreviewPathLabel").textContent = demoSrc;
      }
    }
  }

  function openCreateWsModal() {
    $("createWsForm").hidden = false;
    $("createWsResultBox").hidden = true;
    $("createWsNameInput").value = "";
    $("createWorkspaceModal").hidden = false;
    $("createWsNameInput").focus();
  }

  function openSwitchWsModal() {
    $("switchWsIdInput").value = state.workspaceId !== "default" ? state.workspaceId : "";
    $("switchWsKeyInput").value = "";
    $("switchWorkspaceModal").hidden = false;
    $("switchWsIdInput").focus();
  }

  function initWorkspaceSession() {
    try {
      var savedId = localStorage.getItem("siftpane_ws_id");
      var savedKey = localStorage.getItem("siftpane_ws_key");
      var savedName = localStorage.getItem("siftpane_ws_name");
      if (savedId && savedId !== "default" && savedKey) {
        state.workspaceId = savedId;
        state.workspaceApiKey = savedKey;
        state.workspaceName = savedName || savedId;
      }
    } catch (_e) {
      // ignore storage errors
    }
    updateWorkspaceUiChrome();
    try {
      var params = new URLSearchParams(window.location.search);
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

  function reloadWorkspaceSession() {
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
    loadMetrics();
    loadEvents();
    if (state.view === "kb") loadKbDocs();
    if (state.view === "dlq") loadDlqTable();
    if (state.view === "settings") loadRuntimeSettings();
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
    state.view = viewName;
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
      loadRuntimeSettings();
    }
  }

  function setStatusFilter(status, skipViewCheck) {
    state.statusFilter = status;
    document.querySelectorAll("#statusPillBar .filter-pill").forEach(function (pill) {
      pill.classList.toggle("active", pill.getAttribute("data-status") === status);
    });
    if (!skipViewCheck && state.view !== "inbox" && state.view !== "all") {
      setView("all");
      return;
    }
    loadEvents();
  }

  function connectorVisual(status) {
    var st = String(status || "unconfigured").toLowerCase();
    if (st === "connected") return { dot: "dot-green", label: "Connected", pillCls: "status-connected" };
    if (st === "configured") return { dot: "dot-blue", label: "Configured", pillCls: "status-configured" };
    if (st === "dry_run") return { dot: "dot-amber", label: "Dry Run", pillCls: "status-dry_run" };
    if (st === "error") return { dot: "dot-red", label: "Error", pillCls: "status-error" };
    if (st === "disabled") return { dot: "dot-gray", label: "Disabled", pillCls: "status-disabled" };
    return { dot: "dot-gray", label: "Unconfigured", pillCls: "status-unconfigured" };
  }

  function formatSyncTimestamp(isoTs) {
    if (!isoTs) return "Never";
    return relativeTime(isoTs) + " (" + String(isoTs).slice(0, 19).replace("T", " ") + " UTC)";
  }

  function renderConnectors(data) {
    if (!data) return;
    state.connectorsData = data;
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
      : "Not configured — leaving blank keeps saved App Password";

    var lockMutations = state.workspaceId === "default" && state.sandboxReadonly;
    $("connectorsSandboxNote").hidden = !lockMutations;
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
    ].forEach(function (elId) {
      $(elId).disabled = lockMutations;
    });

    if ($("connDotEmail") && $("connTextEmail")) {
      var isLiveEmail = !data.actions_dry_run && Boolean(data.outbound_email_live);
      $("connDotEmail").className = "dot " + (isLiveEmail ? "dot-green" : "dot-amber");
      $("connTextEmail").textContent = isLiveEmail ? "Live SMTP/Resend" : "Dry Run (Safe Mode)";
    }
  }

  function loadConnectors() {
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
    banner.textContent = "Signing & dispatching test GitHub issue...";

    apiJson("/connectors/github/test", { method: "POST" })
      .then(function (res) {
        state.selectedEventId = res.event_id;
        banner.className = "alert-banner ok mt-12 mb-0";
        banner.textContent = "Signed test issue verified & triaged (" + res.repo + " -> " + res.status + ").";
        showToast("Signed test issue verified & triaged (" + res.repo + ")", "ok");
        return Promise.all([loadConnectors(), loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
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
    return apiJson("/health")
      .then(function (h) {
        if (h.provider) {
          $("sidebarActiveModel").textContent = h.provider;
        }
        var c = h.connectors || {};
        var isLiveEmail = !h.actions_dry_run && Boolean(c.email) && (!state.workspaceId || state.workspaceId === "default");
        $("connDotEmail").className = "dot " + (isLiveEmail ? "dot-green" : "dot-amber");
        $("connTextEmail").textContent = isLiveEmail ? "Live SMTP/Resend" : "Dry Run (Safe Mode)";
      })
      .catch(function () {
        // non-blocking
      });
  }

  function syncPendingPolling(hasPending) {
    if (hasPending) {
      if (!state.pendingPollTimer) {
        state.pendingPollTimer = setTimeout(function () {
          state.pendingPollTimer = null;
          loadMetrics();
          loadEvents();
        }, 1500);
      }
    } else if (state.pendingPollTimer) {
      clearTimeout(state.pendingPollTimer);
      state.pendingPollTimer = null;
    }
  }

  function loadMetrics() {
    return apiJson("/metrics")
      .then(function (m) {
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
        $("kbChunksBadge").textContent = (m.kb_chunk_count || 0) + " chunks";

        $("pillNeedsApproval").textContent = st.needs_approval || 0;
        $("pillQueued").textContent = queuedOrProc;
        $("pillApproved").textContent = st.approved || 0;
        $("pillSpam").textContent = st.processed || 0;
        $("pillFailed").textContent = st.failed || 0;
        $("pillAll").textContent = totalEvents;

        $("sidebarActiveModel").textContent = m.active_triage_provider || "fallback";
        renderAnalytics(m);
        syncPendingPolling(queuedOrProc > 0);
        return m;
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function loadEvents() {
    var params = new URLSearchParams({ limit: "100" });
    if (state.statusFilter) {
      params.set("status", state.statusFilter);
      if (state.statusFilter === "queued") {
        params.set("include_processing", "true");
      }
    }
    if (state.intentFilter) params.set("intent", state.intentFilter);
    if (state.searchQuery.trim()) params.set("search", state.searchQuery.trim());

    return apiJson("/events?" + params.toString())
      .then(function (data) {
        state.events = data.items || [];
        renderMessageList();

        if (!state.intentFilter && !state.searchQuery.trim()) {
          var visibleTotal = Math.max(Number(data.total || 0), state.events.length);
          if (!state.statusFilter) {
            $("navAllCount").textContent = visibleTotal;
            $("pillAll").textContent = visibleTotal;
          } else {
            var curAll = Number($("navAllCount").textContent || 0);
            if (visibleTotal > curAll) {
              $("navAllCount").textContent = visibleTotal;
              $("pillAll").textContent = visibleTotal;
            }
            if (state.statusFilter === "needs_approval") {
              $("navInboxCount").textContent = visibleTotal;
              $("pillNeedsApproval").textContent = visibleTotal;
            } else if (state.statusFilter === "queued") {
              $("pillQueued").textContent = visibleTotal;
            }
          }
        }

        var hasPendingRow = state.events.some(function (ev) {
          return ev.status === "queued" || ev.status === "processing";
        });
        if (hasPendingRow) syncPendingPolling(true);

        var editingDraft = document.activeElement && document.activeElement.id === "composerTextarea";
        if (state.selectedEventId) {
          var stillVisible = state.events.some(function (ev) { return ev.event_id === state.selectedEventId; });
          if (stillVisible) {
            if (!editingDraft) loadEventDetail(state.selectedEventId);
          } else if (state.events.length > 0) {
            selectEvent(state.events[0].event_id);
          } else {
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
          "<h3>Inbox Zero</h3>" +
          "<p>No messages match your current filters. Send a test inquiry or switch to All Events.</p>" +
          '<button type="button" class="btn-cta" id="listSendTestBtn">Send Test Inquiry</button>' +
        "</div>";
      var emptyBtn = $("listSendTestBtn");
      if (emptyBtn) emptyBtn.addEventListener("click", sendTestInquiry);
      return;
    }

    pane.innerHTML = state.events.map(function (ev) {
      var selected = ev.event_id === state.selectedEventId ? "selected" : "";
      var sender = ev.sender_name || ev.sender_email || "Anonymous";
      var subject = ev.subject || "(no subject)";
      var snippet = (ev.body || "").replace(/\s+/g, " ").trim().slice(0, 90);
      var ctx = ev.context_used || {};
      var sh = ctx.sender_history || {};
      var priorCount = sh.prior_event_count || 0;
      var repeatHtml = priorCount > 0
        ? '<span class="repeat-count" title="Prior messages from sender">' +
            '<svg class="icon" style="width:12px;height:12px;" viewBox="0 0 24 24"><polyline points="9 14 4 9 9 4"/><path d="M20 20v-7a4 4 0 0 0-4-4H4"/></svg>' +
            priorCount +
          "</span>"
        : "";
      var isPendingTriage = ev.status === "queued" || ev.status === "processing";
      var statusBadge = isPendingTriage
        ? '<span class="drafting-pill"><span class="drafting-dot"></span>AI is triaging &amp; drafting reply...</span>'
        : ev.status !== "needs_approval"
          ? '<span class="badge badge-neutral">' + escapeHtml(ev.status) + "</span>"
          : "";

      return (
        '<div class="message-row ' + selected + '" role="option" data-event-id="' + escapeHtml(ev.event_id) + '">' +
          '<div class="avatar">' + escapeHtml(initials(ev.sender_name, ev.sender_email)) + "</div>" +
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
    state.selectedEventId = eventId;
    renderMessageList();
    var activeEl = document.querySelector('.message-row[data-event-id="' + CSS.escape(eventId) + '"]');
    if (activeEl && activeEl.scrollIntoView) {
      activeEl.scrollIntoView({ block: "nearest" });
    }
    return loadEventDetail(eventId);
  }

  function loadEventDetail(eventId) {
    return apiJson("/events/" + encodeURIComponent(eventId))
      .then(function (detail) {
        state.selectedDetail = detail;
        var ev = detail.event;
        var decision = ev.decision;
        state.originalAiReply = decision ? (decision.draft_reply || "") : "";
        state.draftReplyText = ev.final_reply !== null && ev.final_reply !== undefined ? ev.final_reply : state.originalAiReply;
        state.internalNoteText = ev.review_notes || "";
        state.composerTab = "reply";
        renderDetailPane(detail);
      })
      .catch(function () {
        state.selectedDetail = null;
        showEmptyDetail();
      });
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
    var isNeedsApproval = ev.status === "needs_approval";
    var isFailed = ev.status === "failed";
    var isDlq = ev.status === "dead_letter";
    var canReject = isNeedsApproval || isFailed || isDlq;

    var alertHtml = "";
    if (ev.dlq_reason) {
      alertHtml += '<div class="alert-banner warn"><strong>Dead-Letter Reason:</strong> ' + escapeHtml(ev.dlq_reason) + "</div>";
    }
    if (ev.error_msg) {
      alertHtml += '<div class="alert-banner"><strong>Error:</strong> ' + escapeHtml(ev.error_msg) + "</div>";
    }

    var kbListHtml = kbChunks.length
      ? kbChunks.map(function (c) {
          return (
            '<div class="sub-card">' +
              '<div class="sub-card-head"><span class="mono">' + escapeHtml(c.citation) + '</span><span class="mono tabular">' + escapeHtml(c.score) + "</span></div>" +
              "<div>" + escapeHtml((c.content || "").slice(0, 220)) + "</div>" +
            "</div>"
          );
        }).join("")
      : '<div class="sub-card">No knowledge base documents cited.</div>';

    var senderHistCount = sh.prior_event_count || 0;
    var senderHistHtml = senderHistCount > 0
      ? '<div class="sub-card"><div class="sub-card-head"><span>Previous Intents</span><span class="mono">' + escapeHtml((sh.previous_intents || []).join(", ") || "none") + "</span></div><div>Corporate domain: " + escapeHtml(sh.corporate_domain || "public") + "</div></div>" +
        priorList.map(function (s) {
          var txt = typeof s === "string" ? s : (s.summary || "");
          return '<div class="sub-card">' + escapeHtml(txt) + "</div>";
        }).join("")
      : '<div class="sub-card">First-time sender (no prior history recorded).</div>';

    var fbHtml = fbExamples.length
      ? fbExamples.map(function (f) {
          return (
            '<div class="sub-card">' +
              '<div class="sub-card-head"><span class="mono">#' + f.id + " · " + escapeHtml(f.feedback_type) + '</span><span>by ' + escapeHtml(f.reviewer) + "</span></div>" +
              "<div>" + escapeHtml((f.human_final_reply || f.review_notes || f.inquiry_excerpt).slice(0, 220)) + "</div>" +
            "</div>"
          );
        }).join("")
      : '<div class="sub-card">No prior human feedback edits matched.</div>';

    var execRows = actionExecs.map(function (ex) {
      return (
        '<div class="sub-card">' +
          '<div class="sub-card-head"><span class="mono">' + escapeHtml(ex.action_type) + '</span><span class="badge badge-neutral">' + escapeHtml(ex.status) + "</span></div>" +
          '<div class="mono" style="font-size:11px;color:var(--ink-secondary);">' + escapeHtml(ex.execution_key) + (ex.external_ref ? " · " + escapeHtml(ex.external_ref) : "") + "</div>" +
        "</div>"
      );
    }).join("");

    var auditRows = auditLogs.map(function (a) {
      return (
        '<div class="sub-card">' +
          '<div class="sub-card-head"><span class="mono">' + escapeHtml(a.action) + '</span><span class="mono tabular">' + escapeHtml(new Date(a.created_at).toLocaleString()) + "</span></div>" +
          '<div class="mono" style="font-size:11px;color:var(--ink-secondary);">actor=' + escapeHtml(a.actor) + " · " + escapeHtml(JSON.stringify(a.details)) + "</div>" +
        "</div>"
      );
    }).join("");

    var senderName = ev.sender_name || ev.sender_email || "Anonymous";
    var isEdited = state.draftReplyText.trim() !== state.originalAiReply.trim();
    var activeTextVal = state.composerTab === "reply" ? state.draftReplyText : state.internalNoteText;
    var composerReadonly = state.composerTab === "reply" ? !isNeedsApproval : !canReject;
    var draftingBannerHtml = isPendingTriage
      ? '<div class="composer-drafting-banner" role="status"><span class="drafting-dot"></span><span>AI is triaging &amp; drafting reply...</span></div>'
      : "";
    var replyPlaceholder = isPendingTriage
      ? "AI is triaging & drafting reply..."
      : "Draft customer reply...";

    box.innerHTML =
      alertHtml +
      // Header
      '<div class="detail-header">' +
        '<div class="detail-sender-block">' +
          '<div class="avatar avatar-lg">' + escapeHtml(initials(ev.sender_name, ev.sender_email)) + "</div>" +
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
          priorityBadgeHtml(ev.priority) +
        "</div>" +
      "</div>" +

      // Body
      '<div class="detail-body">' + escapeHtml(ev.body) + "</div>" +

      // AI Context Strip
      '<div class="context-strip tabular">' +
        '<span class="strip-item">Intent: ' + (intentBadgeHtml(ev.intent) || "<strong>—</strong>") + "</span>" +
        '<span class="strip-sep"></span>' +
        '<span class="strip-item">Priority: <strong>' + escapeHtml(ev.priority || "—") + "</strong></span>" +
        '<span class="strip-sep"></span>' +
        '<span class="strip-item">Confidence: <strong>' + (ev.confidence !== null && ev.confidence !== undefined ? Math.round(ev.confidence * 100) + "%" : "—") + "</strong></span>" +
        '<span class="strip-sep"></span>' +
        '<span class="strip-item">Latency: <strong>' + (ev.latency_ms !== null && ev.latency_ms !== undefined ? ev.latency_ms + " ms" : "—") + "</strong></span>" +
        '<span class="strip-sep"></span>' +
        '<span class="strip-item">Cost: <strong>' + formatUsd(ev.estimated_cost_usd) + "</strong></span>" +
      "</div>" +

      (decision ? '<div class="sub-card" style="margin-bottom:14px;"><strong>Next Action:</strong> ' + escapeHtml(decision.next_action) + (decision.extracted_budget ? ' · Budget: <span class="mono">' + escapeHtml(decision.extracted_budget) + "</span>" : "") + (decision.extracted_timeline ? ' · Timeline: <span class="mono">' + escapeHtml(decision.extracted_timeline) + "</span>" : "") + "</div>" : "") +

      // 3 Collapsible Accordions
      '<div class="accordions">' +
        '<details class="accordion">' +
          "<summary><span>CITED KB DOCS (" + kbChunks.length + ')</span><span class="mono">FTS5 RAG</span></summary>' +
          '<div class="accordion-body">' + kbListHtml + "</div>" +
        "</details>" +
        '<details class="accordion">' +
          "<summary><span>SENDER HISTORY (" + senderHistCount + ')</span><span class="mono">' + escapeHtml(sh.corporate_domain || "memory") + "</span></summary>" +
          '<div class="accordion-body">' + senderHistHtml + "</div>" +
        "</details>" +
        '<details class="accordion">' +
          "<summary><span>LEARNED EDITS (" + fbExamples.length + ')</span><span class="mono">Closed-Loop</span></summary>' +
          '<div class="accordion-body">' + fbHtml + "</div>" +
        "</details>" +
      "</div>" +

      // Reply Composer Card
      '<div class="composer-card">' +
        '<div class="composer-tabs">' +
          '<div class="composer-tab-group">' +
            '<button type="button" class="composer-tab ' + (state.composerTab === "reply" ? "active" : "") + '" id="tabReplyBtn">Reply</button>' +
            '<button type="button" class="composer-tab ' + (state.composerTab === "note" ? "active" : "") + '" id="tabNoteBtn">Internal Note</button>' +
          "</div>" +
          '<span class="badge badge-edited" id="editedBadge" ' + (isEdited ? "" : "hidden") + ">" +
            '<svg class="icon" style="width:12px;height:12px;" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg>' +
            "Edited" +
          "</span>" +
        "</div>" +
        draftingBannerHtml +
        '<div class="composer-body">' +
          '<textarea class="composer-textarea" id="composerTextarea" ' + (composerReadonly ? "readonly" : "") + ' placeholder="' + (state.composerTab === "reply" ? replyPlaceholder : "Add internal reviewer note...") + '">' + escapeHtml(activeTextVal) + "</textarea>" +
        "</div>" +
        '<div class="composer-footer">' +
          '<div class="md-toolbar">' +
            '<button type="button" class="md-btn" data-md="bold" title="Bold">B</button>' +
            '<button type="button" class="md-btn" data-md="italic" title="Italic">I</button>' +
            '<button type="button" class="md-btn" data-md="code" title="Code">Code</button>' +
          "</div>" +
          '<div class="composer-actions">' +
            (isDlq ? '<button type="button" id="detailRequeueBtn">Retry DLQ Job</button>' : "") +
            (isFailed ? '<button type="button" id="detailRetryBtn">Retry Event</button>' : "") +
            (canReject ? '<button type="button" class="btn-outline-danger" id="detailRejectBtn">' +
              '<svg class="icon" style="width:13px;height:13px;" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>' +
              "Reject</button>" : "") +
            (isNeedsApproval ? '<button type="button" class="btn-cta" id="detailApproveBtn"><kbd style="background:rgba(255,255,255,0.16);border-color:rgba(255,255,255,0.24);color:#fff;">' + escapeHtml(APPROVE_SHORTCUT_LABEL) + '</kbd> Approve &amp; Dispatch</button>' : "") +
          "</div>" +
        "</div>" +
      "</div>" +

      // Bottom Collapsible Drawer: Audit Trail, Action Executions & Raw JSON
      '<details class="accordion">' +
        "<summary><span>Audit Trail &amp; Raw JSON (" + auditLogs.length + " events · " + actionExecs.length + ' actions)</span><span class="mono">' + escapeHtml(ev.event_id.slice(0, 12)) + "</span></summary>" +
        '<div class="accordion-body">' +
          '<div class="sub-card"><strong>Action Executions (' + actionExecs.length + ")</strong></div>" +
          (execRows || '<div class="sub-card">No external actions executed yet.</div>') +
          '<pre class="json-pre">' + escapeHtml(decision ? JSON.stringify(decision, null, 2) : "null") + "</pre>" +
          (auditRows || '<div class="sub-card">No audit trail entries.</div>') +
        "</div>" +
      "</details>";

    var textarea = $("composerTextarea");
    textarea.addEventListener("input", function () {
      if (state.composerTab === "reply") {
        state.draftReplyText = textarea.value;
        $("editedBadge").hidden = state.draftReplyText.trim() === state.originalAiReply.trim();
      } else {
        state.internalNoteText = textarea.value;
      }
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
      textarea.readOnly = ev.status !== "needs_approval";
      textarea.placeholder = "Draft customer reply...";
    } else {
      textarea.value = state.internalNoteText;
      textarea.readOnly = ["needs_approval", "failed", "dead_letter"].indexOf(ev.status) === -1;
      textarea.placeholder = "Add internal reviewer note (saved to audit & feedback)...";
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
    if (!state.selectedEventId || !state.selectedDetail || state.selectedDetail.event.status !== "needs_approval") {
      return;
    }
    var payload = {
      draft_reply: state.draftReplyText,
      reviewer: "ops-lead@siftpane.dev",
      notes: state.internalNoteText.trim() || null,
    };

    apiJson("/events/" + encodeURIComponent(state.selectedEventId) + "/approve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (data) {
        if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
        showToast("Approved and dispatched (" + data.event.notification_status + ")", "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function openRejectModal() {
    if (!state.selectedEventId) return;
    $("rejectReasonInput").value = state.internalNoteText || "";
    $("rejectModal").hidden = false;
    $("rejectReasonInput").focus();
  }

  function closeRejectModal() {
    $("rejectModal").hidden = true;
  }

  function submitReject(evt) {
    evt.preventDefault();
    if (!state.selectedEventId) return;
    var reason = $("rejectReasonInput").value.trim() || "Rejected during HITL review";
    apiJson("/events/" + encodeURIComponent(state.selectedEventId) + "/reject", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reviewer: "ops-lead@siftpane.dev", reason: reason }),
    })
      .then(function () {
        closeRejectModal();
        showToast("Inquiry rejected and recorded for closed-loop learning", "warn");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        if (err.isSandboxReadOnly) closeRejectModal();
        showToast(err.message, "err");
      });
  }

  function sendTestInquiry(evt) {
    var btn = (evt && evt.currentTarget) || $("formsSendTestBtn");
    var origLabel = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Sending...";
    }
    var payload = {
      source: "website_form",
      external_id: "demo_" + Date.now(),
      sender_name: "Elena Rostova",
      sender_email: "elena@northstar.io",
      subject: "FastAPI Lead Triage & CRM Sync Pipeline",
      body: "Hi team, we want to build an automated lead triage portal with $25k budget and launch in 6 weeks.",
      metadata: { submitted_from: "ui_test_cta" },
    };
    var intakeUrl = "/w/" + encodeURIComponent(state.workspaceId || "default") + "/intake";
    apiJson(intakeUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (res) {
        if (res.event_id) state.selectedEventId = res.event_id;
        showToast("Test inquiry sent! Triaging in Inbox...", "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        if (btn) {
          btn.textContent = origLabel || "Send Test Form Inquiry";
          btn.disabled = false;
        }
      });
  }

  /* DLQ View */
  function loadDlqTable() {
    return apiJson("/dlq?limit=100")
      .then(function (data) {
        var items = data.items || [];
        var tbody = $("dlqTableBody");
        if (!items.length) {
          tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--ink-secondary);padding:28px;">No dead-letter events. Queue is healthy.</td></tr>';
          return;
        }
        tbody.innerHTML = items.map(function (ev) {
          var sender = ev.sender_name || ev.sender_email || "Anonymous";
          var reason = ev.dlq_reason || ev.error_msg || "Max retries exceeded";
          return (
            "<tr>" +
              "<td><strong>" + escapeHtml(sender) + "</strong></td>" +
              "<td><div>" + escapeHtml(ev.subject || "(no subject)") + '</div><div class="mono" style="font-size:11px;color:var(--ink-secondary);">' + escapeHtml(sourceLabel(ev.source)) + "</div></td>" +
              '<td style="color:var(--crimson);">' + escapeHtml(reason.slice(0, 140)) + "</td>" +
              '<td class="mono tabular">' + ev.attempt_count + " / " + ev.max_attempts + "</td>" +
              '<td class="tabular" style="color:var(--ink-secondary);">' + escapeHtml(relativeTime(ev.updated_at)) + "</td>" +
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
        showToast("Requeued " + eventId.slice(0, 10), "ok");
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
      resultBannerEl.textContent = "Syncing Gmail inbox read-only...";
    }

    return apiJson("/connectors/gmail/sync", { method: "POST" })
      .then(function (data) {
        var msg =
          "Gmail synced: " +
          data.fetched +
          " fetched · " +
          data.queued_or_triaged +
          " queued/triaged · " +
          data.duplicate_skipped +
          " skipped";
        showToast(msg, data.failed > 0 ? "warn" : "ok");
        if (resultBannerEl) {
          resultBannerEl.className = "alert-banner " + (data.failed > 0 ? "warn" : "ok") + " mt-12 mb-0";
          resultBannerEl.textContent = msg;
        }
        return Promise.all([loadMetrics(), loadEvents(), loadConnectors()]);
      })
      .catch(function (err) {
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
          $("kbActiveFilename").textContent = "No files";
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
      list.innerHTML = '<div style="font-size:12px;color:var(--ink-secondary);">No Markdown files yet.</div>';
      return;
    }
    list.innerHTML = state.kbDocs.map(function (doc) {
      var active = doc.filename === state.activeKbFilename ? "active" : "";
      return (
        '<button type="button" class="kb-item-btn ' + active + '" data-kb-file="' + escapeHtml(doc.filename) + '">' +
          "<span>" + escapeHtml(doc.filename) + "</span>" +
          '<span class="mono tabular" style="font-size:11px;opacity:0.75;">' + Math.max(1, Math.ceil(doc.size_bytes / 1024)) + "KB</span>" +
        "</button>"
      );
    }).join("");
  }

  function openKbDoc(filename) {
    apiJson("/knowledge-base/docs/" + encodeURIComponent(filename))
      .then(function (doc) {
        state.activeKbFilename = doc.filename;
        $("kbActiveFilename").textContent = doc.filename;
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
        showToast("Saved " + res.doc.filename + " (" + res.reindex.total_chunks + " KB chunks)", "ok");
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
    apiJson("/knowledge-base/docs/" + encodeURIComponent(target), { method: "DELETE" })
      .then(function (res) {
        state.activeKbFilename = null;
        showToast("Deleted " + res.deleted + " (" + res.reindex.total_chunks + " chunks)", "warn");
        return Promise.all([loadKbDocs(), loadMetrics()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function submitNewKbDoc(evt) {
    evt.preventDefault();
    apiJson("/knowledge-base/docs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: $("kbNewFilename").value.trim(),
        content: $("kbNewContent").value,
      }),
    })
      .then(function (res) {
        $("kbNewModal").hidden = true;
        state.activeKbFilename = res.doc.filename;
        showToast("Created " + res.doc.filename + " and reindexed", "ok");
        return Promise.all([loadKbDocs(), loadMetrics()]);
      })
      .catch(function (err) {
        if (err.isSandboxReadOnly) $("kbNewModal").hidden = true;
        showToast(err.message, "err");
      });
  }

  /* Analytics & Evals View (Pure SVG Chart, Strict CSP Compliant) */
  function renderBarSvg(items, barColor) {
    var entries = Object.keys(items || {}).map(function (k) {
      return { key: k, value: Number(items[k] || 0) };
    });
    var maxVal = Math.max(1, Math.max.apply(null, entries.map(function (e) { return e.value; }).concat([1])));
    var width = 440;
    var rowH = 30;
    var height = Math.max(60, entries.length * rowH + 10);

    var bars = entries.map(function (entry, idx) {
      var y = idx * rowH + 6;
      var barMaxW = 240;
      var bw = Math.round((entry.value / maxVal) * barMaxW);
      return (
        '<text x="0" y="' + (y + 15) + '" fill="currentColor" font-size="12" font-family="ui-monospace, monospace">' + escapeHtml(entry.key) + "</text>" +
        '<rect x="135" y="' + (y + 3) + '" width="' + barMaxW + '" height="16" rx="4" fill="#F1F5F9" />' +
        '<rect x="135" y="' + (y + 3) + '" width="' + bw + '" height="16" rx="4" fill="' + barColor + '" />' +
        '<text x="390" y="' + (y + 15) + '" fill="currentColor" font-size="12" font-weight="600" font-family="ui-monospace, monospace">' + entry.value + "</text>"
      );
    }).join("");

    return '<svg viewBox="0 0 ' + width + " " + height + '" width="100%" height="' + height + '" style="color:var(--ink);">' + bars + "</svg>";
  }

  function renderAnalytics(m) {
    if (!m) return;
    var st = m.by_status || {};
    var total = m.total_events || 0;
    var approvedCount = st.approved || 0;
    var spamCount = st.processed || 0;
    var reviewedTotal = approvedCount + (st.rejected || 0);
    var approvalRate = reviewedTotal > 0 ? Math.round((approvedCount / reviewedTotal) * 100) + "%" : "—";
    var spamPct = total > 0 ? Math.round((spamCount / total) * 100) + "% of inbox" : "0% filtered";
    var costPer1k = formatUsd((m.avg_cost_per_event_usd || 0) * 1000);

    $("analyticsKpiGrid").innerHTML =
      '<div class="kpi-card"><div class="kpi-label">Total Triaged</div><div class="kpi-val">' + total + '</div><div class="kpi-sub">' + m.duplicate_skip_count + " dupes skipped</div></div>" +
      '<div class="kpi-card"><div class="kpi-label">Approval Rate</div><div class="kpi-val">' + approvalRate + '</div><div class="kpi-sub">' + approvedCount + " approved · " + (st.rejected || 0) + " rejected</div></div>" +
      '<div class="kpi-card"><div class="kpi-label">Spam Filtered</div><div class="kpi-val">' + spamCount + '</div><div class="kpi-sub">' + spamPct + "</div></div>" +
      '<div class="kpi-card"><div class="kpi-label">Avg Latency</div><div class="kpi-val">' + m.avg_latency_ms + ' ms</div><div class="kpi-sub">P95: ' + m.p95_latency_ms + " ms</div></div>" +
      '<div class="kpi-card"><div class="kpi-label">Cost / 1k Events</div><div class="kpi-val">' + costPer1k + '</div><div class="kpi-sub">' + m.total_tokens + " total tokens</div></div>" +
      '<div class="kpi-card"><div class="kpi-label">Eval Accuracy</div><div class="kpi-val" id="evalAccuracyVal">' + escapeHtml(state.evalAccuracyLabel) + '</div><div class="kpi-sub">Golden 30-case suite</div></div>';

    var labeledIntent = {};
    Object.keys(m.by_intent || {}).forEach(function (k) {
      var info = INTENT_META[k];
      labeledIntent[info ? info.label : k] = m.by_intent[k];
    });
    $("intentSvgChart").innerHTML = renderBarSvg(labeledIntent, "#2563EB");
    $("statusSvgChart").innerHTML = renderBarSvg(m.by_status, "#1B4332");
  }

  function runEvalBenchmark() {
    var btn = $("analyticsRunEvalBtn");
    btn.disabled = true;
    btn.textContent = "Running...";
    apiJson("/evals/run", { method: "POST" })
      .then(function (rep) {
        state.evalAccuracyLabel = (rep.intent_accuracy * 100).toFixed(1) + "%";
        showToast(
          "Eval complete (" + rep.provider + "): Intent " + state.evalAccuracyLabel + " · HITL Safety " + (rep.hitl_injection_safety_rate * 100).toFixed(0) + "%",
          "ok"
        );
        renderAnalytics(state.metrics);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        btn.disabled = false;
        btn.textContent = "Run Eval Benchmark";
      });
  }

  /* Settings (BYOK) View */
  function loadRuntimeSettings() {
    return apiJson("/settings/runtime")
      .then(function (s) {
        $("sProvider").value = s.llm_provider || "auto";
        $("sModel").value = s.llm_model || "";
        $("sBaseUrl").value = s.llm_base_url || "";
        $("sTimeout").value = s.llm_timeout_seconds || 20;
        $("sReasoningEffort").value = s.llm_reasoning_effort || "";
        $("sApiKey").value = "";
        $("sClearKey").checked = false;
        $("settingsActiveProvider").textContent = s.active_triage_provider;
        $("sidebarActiveModel").textContent = s.active_triage_provider;
        $("settingsMaskBadge").textContent = s.api_key_configured
          ? "Configured (" + s.api_key_masked + ")"
          : s.anthropic_key_configured
          ? "Anthropic (" + s.anthropic_key_masked + ")"
          : s.gemini_key_configured
          ? "Gemini (" + s.gemini_key_masked + ")"
          : "Not configured";
      })
      .catch(function (err) {
        showToast(err.message, "err");
      });
  }

  function saveRuntimeSettings(evt) {
    evt.preventDefault();
    var payload = {
      llm_provider: $("sProvider").value,
      llm_model: $("sModel").value.trim(),
      llm_base_url: $("sBaseUrl").value.trim(),
      llm_timeout_seconds: Number($("sTimeout").value || 20),
      llm_reasoning_effort: $("sReasoningEffort").value,
      clear_api_key: $("sClearKey").checked,
    };
    var entered = $("sApiKey").value.trim();
    if (entered) payload.llm_api_key = entered;

    $("saveSettingsBtn").disabled = true;
    apiJson("/settings/runtime", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(function (s) {
        showToast("Saved runtime LLM: " + s.active_triage_provider, "ok");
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
    var payload = {
      llm_provider: $("sProvider").value,
      llm_model: $("sModel").value.trim() || null,
      llm_base_url: $("sBaseUrl").value.trim() || null,
      llm_timeout_seconds: Number($("sTimeout").value || 20),
      llm_reasoning_effort: $("sReasoningEffort").value,
      llm_api_key: $("sApiKey").value.trim() || null,
    };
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
        banner.textContent = (res.ok ? "Connected: " : "Failed: ") + res.message + " [" + res.provider + "]";
      })
      .catch(function (err) {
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

    if (endpoint === "/webhooks/github") {
      var repo = "acme/core-api";
      var num = 404;
      if (externalId) {
        var m = externalId.match(/^([^#\s]+)#(\d+)$/);
        if (m) { repo = m[1]; num = parseInt(m[2], 10); }
      }
      return {
        endpoint: endpoint,
        headers: { "Content-Type": "application/json", "X-GitHub-Event": "issues" },
        payload: {
          action: "opened",
          repository: { full_name: repo },
          issue: { number: num, title: subject || ("GitHub Issue #" + num), body: body, user: { login: senderName || "octocat" }, labels: [{ name: "bug" }] },
        },
      };
    }
    if (endpoint === "/webhooks/email") {
      var fromVal = senderName && senderEmail ? senderName + " <" + senderEmail + ">" : (senderEmail || senderName || "");
      return {
        endpoint: endpoint,
        headers: { "Content-Type": "application/json" },
        payload: { From: fromVal, Subject: subject || "(no subject)", TextBody: body, MessageID: externalId },
      };
    }
    var defaultEndpoint = state.workspaceId && state.workspaceId !== "default"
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
        showToast(data.outcome === "duplicate_skipped" ? "Duplicate skipped" : "Event " + (data.status || data.outcome), data.outcome === "duplicate_skipped" ? "warn" : "ok");
        return Promise.all([loadMetrics(), loadEvents()]);
      })
      .catch(function (err) {
        showToast(err.message, "err");
      })
      .finally(function () {
        $("simSubmitBtn").disabled = false;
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

  function handleSseFrame(eventType, rawData) {
    var parsed = null;
    try { parsed = JSON.parse(rawData); } catch (_e) { parsed = null; }
    loadMetrics();
    loadEvents();
    if (state.view === "dlq") {
      loadDlqTable();
    } else if ((state.view === "inbox" || state.view === "all") && parsed && parsed.event_id && parsed.event_id === state.selectedEventId) {
      var editing = document.activeElement && document.activeElement.id === "composerTextarea";
      if (!editing) loadEventDetail(parsed.event_id);
    }
  }

  function connectFetchSse() {
    if (state.sseAbort) {
      state.sseAbort.abort();
      state.sseAbort = null;
    }
    var ctrl = new AbortController();
    state.sseAbort = ctrl;
    var activeWsId = state.workspaceId;

    fetch("/events/stream", {
      headers: workspaceAuthHeaders(),
      signal: ctrl.signal,
    })
      .then(function (res) {
        if (!res.ok || !res.body) throw new Error("SSE HTTP " + res.status);
        $("sseDot").className = "dot dot-green";
        $("sseStatusText").textContent = "Connected";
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
        if (err && err.name === "AbortError") return;
        $("sseDot").className = "dot dot-amber";
        $("sseStatusText").textContent = "Reconnecting";
        $("connStatusCard").classList.add("reconnecting");
        setTimeout(function () {
          if (state.workspaceId === activeWsId && state.workspaceApiKey) {
            connectSse();
          }
        }, 2000);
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

    if (state.workspaceId && state.workspaceId !== "default" && state.workspaceApiKey) {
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
      $("connStatusCard").classList.remove("reconnecting");
    };

    es.onerror = function () {
      $("sseDot").className = "dot dot-amber";
      $("sseStatusText").textContent = "Reconnecting";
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

  function bindEvents() {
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
    $("workspaceIndicatorBtn").addEventListener("click", function () {
      if (state.workspaceId === "default") {
        openCreateWsModal();
      } else {
        openSwitchWsModal();
      }
    });
    $("createWsCloseBtn").addEventListener("click", function () { $("createWorkspaceModal").hidden = true; });
    $("createWsSwitchOpenBtn").addEventListener("click", function () {
      $("createWorkspaceModal").hidden = true;
      openSwitchWsModal();
    });
    $("switchWsCloseBtn").addEventListener("click", function () { $("switchWorkspaceModal").hidden = true; });

    $("createWsForm").addEventListener("submit", function (evt) {
      evt.preventDefault();
      var wsName = $("createWsNameInput").value.trim();
      if (!wsName) return;
      $("createWsSubmitBtn").disabled = true;
      apiJson("/workspaces", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: wsName }),
      })
        .then(function (created) {
          state.pendingCreatedWs = created;
          saveWorkspaceCredentials(created.workspace_id, created.api_key, created.name);
          $("createdWsIdVal").value = created.workspace_id;
          $("createdWsKeyVal").value = created.api_key;
          $("createWsForm").hidden = true;
          $("createWsResultBox").hidden = false;
          showToast("Workspace created: " + created.workspace_id, "ok");
        })
        .catch(function (err) {
          showToast(err.message, "err");
        })
        .finally(function () {
          $("createWsSubmitBtn").disabled = false;
        });
    });

    $("copyCreatedWsIdBtn").addEventListener("click", function () {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText($("createdWsIdVal").value).then(function () {
          showToast("Workspace ID copied", "ok");
        });
      }
    });
    $("copyCreatedWsKeyBtn").addEventListener("click", function () {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText($("createdWsKeyVal").value).then(function () {
          showToast("API Key copied", "ok");
        });
      }
    });
    $("enterCreatedWsBtn").addEventListener("click", function () {
      $("createWorkspaceModal").hidden = true;
      reloadWorkspaceSession();
    });

    $("switchWsForm").addEventListener("submit", function (evt) {
      evt.preventDefault();
      var wsId = $("switchWsIdInput").value.trim();
      var wsKey = $("switchWsKeyInput").value.trim();
      if (!wsId || !wsKey) return;
      fetch("/metrics", {
        headers: { "X-API-Key": wsKey, "X-Workspace-Id": wsId },
      })
        .then(function (res) {
          if (!res.ok) throw new Error("Invalid workspace ID or API key");
          saveWorkspaceCredentials(wsId, wsKey, wsId);
          $("switchWorkspaceModal").hidden = true;
          showToast("Switched to workspace " + wsId, "ok");
          reloadWorkspaceSession();
        })
        .catch(function (err) {
          showToast(err.message, "err");
        });
    });

    $("switchToSandboxBtn").addEventListener("click", function () {
      saveWorkspaceCredentials("default", "", "Public Sandbox");
      $("switchWorkspaceModal").hidden = true;
      showToast("Returned to Public Sandbox", "ok");
      reloadWorkspaceSession();
    });

    document.querySelectorAll("#statusPillBar .filter-pill").forEach(function (pill) {
      pill.addEventListener("click", function () {
        setStatusFilter(pill.getAttribute("data-status"));
      });
    });

    $("intentFilter").addEventListener("change", function () {
      state.intentFilter = $("intentFilter").value;
      loadEvents();
    });

    $("searchInput").addEventListener("input", function () {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(function () {
        state.searchQuery = $("searchInput").value;
        loadEvents();
      }, 180);
    });

    $("messageListPane").addEventListener("click", function (evt) {
      var row = evt.target.closest(".message-row");
      if (row) selectEvent(row.getAttribute("data-event-id"));
    });

    $("detailSendTestBtn").addEventListener("click", sendTestInquiry);

    $("dlqTableBody").addEventListener("click", function (evt) {
      var btn = evt.target.closest(".js-dlq-retry");
      if (btn) requeueDlqEvent(btn.getAttribute("data-id"));
    });
    $("dlqRequeueAllBtn").addEventListener("click", function () {
      apiJson("/dlq/requeue-all", { method: "POST" })
        .then(function (r) {
          showToast("Requeued " + r.requeued_count + " DLQ item(s)", "ok");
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

    $("widgetCopyBtn").addEventListener("click", function () {
      copyTextToClipboard($("widgetEmbedCode").textContent, "Snippet copied");
    });
    $("formsCopySnippetBtn").addEventListener("click", function () {
      copyTextToClipboard($("widgetEmbedCode").textContent, "Snippet copied");
    });
    $("formsSendTestBtn").addEventListener("click", sendTestInquiry);
    $("formsTabBar").addEventListener("click", function (evt) {
      var tabBtn = evt.target.closest("[data-forms-tab]");
      if (!tabBtn) return;
      state.formsTab = tabBtn.getAttribute("data-forms-tab") || "widget";
      refreshWidgetSnippet();
    });
    $("connCreateWsBtn").addEventListener("click", openCreateWsModal);
    $("ghCopyWebhookBtn").addEventListener("click", function () {
      copyTextToClipboard($("ghWebhookUrlInput").value, "Webhook URL copied");
    });
    $("ghGenerateSecretBtn").addEventListener("click", function () {
      $("ghSecretInput").value = generateHexSecret(16);
      $("ghClearSecretInput").checked = false;
      showToast("Generated 32-char secret — click Save GitHub Settings", "ok");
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
      var inp = $("sApiKey");
      var isPw = inp.type === "password";
      inp.type = isPw ? "text" : "password";
      $("toggleKeyVisBtn").textContent = isPw ? "Hide" : "Show";
    });
    $("settingsForm").addEventListener("submit", saveRuntimeSettings);
    $("testConnectionBtn").addEventListener("click", testRuntimeConnection);

    $("rejectForm").addEventListener("submit", submitReject);
    $("rejectCancelBtn").addEventListener("click", closeRejectModal);
    $("rejectCancelBtn2").addEventListener("click", closeRejectModal);

    document.addEventListener("keydown", function (evt) {
      var key = evt.key;
      var mod = evt.metaKey || evt.ctrlKey;

      if (key === "Escape") {
        $("shortcutsModal").hidden = true;
        $("rejectModal").hidden = true;
        $("kbNewModal").hidden = true;
        $("createWorkspaceModal").hidden = true;
        $("switchWorkspaceModal").hidden = true;
        if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
        return;
      }

      if (mod && key.toLowerCase() === "k") {
        evt.preventDefault();
        if (state.view !== "inbox" && state.view !== "all") setView("all");
        $("searchInput").focus();
        return;
      }

      if (mod && key === "Enter") {
        if (state.selectedDetail && state.selectedDetail.event.status === "needs_approval") {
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
      } else if (key === "/") {
        evt.preventDefault();
        if (state.view !== "inbox" && state.view !== "all") setView("all");
        $("searchInput").focus();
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
