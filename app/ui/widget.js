(function () {
  "use strict";

  var scriptEl = document.currentScript;
  if (!scriptEl) {
    var scripts = document.getElementsByTagName("script");
    scriptEl = scripts[scripts.length - 1];
  }

  var scriptSrc = (scriptEl && scriptEl.src) || window.location.href;
  var defaultOrigin;
  try {
    defaultOrigin = new URL(scriptSrc, window.location.href).origin;
  } catch (_err) {
    defaultOrigin = window.location.origin;
  }

  var endpoint =
    (scriptEl && scriptEl.getAttribute("data-endpoint")) ||
    defaultOrigin + "/webhooks/intake";
  var title = (scriptEl && scriptEl.getAttribute("data-title")) || "Contact";
  var theme = (scriptEl && scriptEl.getAttribute("data-theme")) || "light";
  var isDark = theme.toLowerCase() === "dark";

  if (document.getElementById("siftpane-widget-host")) {
    return;
  }

  var host = document.createElement("div");
  host.id = "siftpane-widget-host";
  host.style.position = "fixed";
  host.style.right = "calc(12px + env(safe-area-inset-right, 0px))";
  host.style.bottom = "calc(12px + env(safe-area-inset-bottom, 0px))";
  host.style.zIndex = "2147483000";
  document.body.appendChild(host);

  var shadow = host.attachShadow({ mode: "open" });

  var bg = isDark ? "#121417" : "#FFFFFF";
  var bgSub = isDark ? "#17191D" : "#F7F8FA";
  var border = isDark ? "#22252A" : "#E5E7EB";
  var ink = isDark ? "#F1F5F9" : "#0F172A";
  var muted = isDark ? "#94A3B8" : "#64748B";
  var btnBg = "#2563eb";
  var btnHover = "#1d4ed8";
  var btnInk = "#FFFFFF";

  var style = document.createElement("style");
  style.textContent =
    ":host { all: initial; font-family: Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; color-scheme: " + (isDark ? "dark" : "light") + "; }\n" +
    "* { box-sizing: border-box; }\n" +
    "button { font-family: inherit; min-height: 44px; }\n" +
    ".sp-wrap { display: flex; flex-direction: column; align-items: flex-end; gap: 10px; max-width: calc(100vw - 24px - env(safe-area-inset-right, 0px) - env(safe-area-inset-left, 0px)); }\n" +
    ".sp-panel { width: 340px; max-width: 100%; background: " + bg + "; color: " + ink + "; border: 1px solid " + border + "; border-radius: 10px; box-shadow: 0 12px 32px rgba(15,23,42,0.12); max-height: calc(100vh - 80px); max-height: calc(100dvh - 80px - env(safe-area-inset-bottom, 0px) - env(safe-area-inset-top, 0px)); overflow-y: auto; overflow-wrap: anywhere; display: none; }\n" +
    ".sp-panel.open { display: block; }\n" +
    ".sp-head { display: flex; align-items: center; justify-content: space-between; padding: 4px 6px 4px 14px; border-bottom: 1px solid " + border + "; background: " + bgSub + "; }\n" +
    ".sp-title { font-size: 16px; font-weight: 600; margin: 0; letter-spacing: -0.01em; }\n" +
    ".sp-close { background: transparent; border: none; color: " + muted + "; cursor: pointer; min-width: 44px; font-size: 21px; line-height: 1; border-radius: 4px; }\n" +
    ".sp-close:hover { color: " + ink + "; }\n" +
    ".sp-form { padding: 14px; display: flex; flex-direction: column; gap: 10px; }\n" +
    ".sp-field { display: flex; flex-direction: column; gap: 4px; }\n" +
    ".sp-label { font-size: 14px; font-weight: 500; color: " + muted + "; }\n" +
    ".sp-input, .sp-textarea { width: 100%; min-width: 0; min-height: 42px; border: 1px solid " + border + "; background: " + bg + "; color: " + ink + "; border-radius: 6px; padding: 7px 10px; font-size: 16px; font-family: inherit; outline: none; }\n" +
    ".sp-input:focus, .sp-textarea:focus { border-color: #2563EB; }\n" +
    ".sp-textarea { min-height: 82px; resize: vertical; }\n" +
    ".sp-submit { background: " + btnBg + "; color: " + btnInk + "; border: 1px solid " + btnBg + "; border-radius: 6px; padding: 8px 12px; font-size: 15px; font-weight: 500; cursor: pointer; }\n" +
    ".sp-submit:hover:not(:disabled) { background: " + btnHover + "; border-color: " + btnHover + "; }\n" +
    ".sp-submit:disabled { opacity: 0.6; cursor: not-allowed; }\n" +
    ".sp-status { font-size: 14px; line-height: 1.4; min-height: 16px; color: " + muted + "; }\n" +
    ".sp-status:empty { display: none; } .sp-status.ok { color: " + (isDark ? "#6ee7b7" : "#166534") + "; }\n" +
    ".sp-status.err { color: " + (isDark ? "#fca5a5" : "#dc2626") + "; }\n" +
    ".sp-trigger { display: inline-flex; align-items: center; gap: 8px; max-width: 100%; background: " + btnBg + "; color: " + btnInk + "; border: 1px solid " + btnBg + "; border-radius: 8px; padding: 10px 15px; font-size: 15px; font-weight: 500; cursor: pointer; box-shadow: 0 4px 12px rgba(15,23,42,0.14); }\n" +
    "#spTriggerLabel { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }\n" +
    ".sp-trigger:hover { background: " + btnHover + "; border-color: " + btnHover + "; }\n";

  var wrap = document.createElement("div");
  wrap.className = "sp-wrap";
  wrap.innerHTML =
    '<div class="sp-panel" id="spPanel" role="dialog" aria-label="SiftPane Contact Inquiry">' +
      '<div class="sp-head">' +
        '<h3 class="sp-title"></h3>' +
        '<button type="button" class="sp-close" id="spClose" aria-label="Close">&times;</button>' +
      "</div>" +
      '<form class="sp-form" id="spForm">' +
        '<div class="sp-field"><label class="sp-label" for="spName">Name</label><input class="sp-input" id="spName" placeholder="Alex Rivera" /></div>' +
        '<div class="sp-field"><label class="sp-label" for="spEmail">Email</label><input class="sp-input" id="spEmail" type="email" placeholder="alex@company.com" required /></div>' +
        '<div class="sp-field"><label class="sp-label" for="spSubject">Subject</label><input class="sp-input" id="spSubject" placeholder="Project inquiry or question" required /></div>' +
        '<div class="sp-field"><label class="sp-label" for="spBody">Message</label><textarea class="sp-textarea" id="spBody" placeholder="How can we help?" required></textarea></div>' +
        '<button type="submit" class="sp-submit" id="spSubmit">Send Message</button>' +
        '<div class="sp-status" role="status" id="spStatus"></div>' +
      "</form>" +
    "</div>" +
    '<button type="button" class="sp-trigger" id="spTrigger">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>' +
      '<span id="spTriggerLabel"></span>' +
    "</button>";

  shadow.appendChild(style);
  shadow.appendChild(wrap);

  shadow.querySelector(".sp-title").textContent = "SiftPane · " + title;
  shadow.getElementById("spTriggerLabel").textContent = title;

  var panel = shadow.getElementById("spPanel");
  var trigger = shadow.getElementById("spTrigger");
  var closeBtn = shadow.getElementById("spClose");
  var form = shadow.getElementById("spForm");
  var statusEl = shadow.getElementById("spStatus");
  var submitBtn = shadow.getElementById("spSubmit");

  const preview = scriptEl && scriptEl.getAttribute("data-preview") === "true";
  if (preview) {
    submitBtn.disabled = true;
    submitBtn.textContent = "Preview only";
    form.querySelectorAll("input, textarea").forEach(field => { field.readOnly = true; });
  }
  if (scriptEl?.hasAttribute("data-preview") && window.self !== window.top) {
    panel.classList.add("open");
  }
  trigger.setAttribute("aria-controls", "spPanel");
  trigger.setAttribute("aria-expanded", String(panel.classList.contains("open")));

  function toggle(forceOpen) {
    var open = typeof forceOpen === "boolean" ? forceOpen : !panel.classList.contains("open");
    panel.classList.toggle("open", open);
    trigger.setAttribute("aria-expanded", String(open));
    if (open) {
      shadow.getElementById("spName").focus();
    } else {
      trigger.focus();
    }
  }

  trigger.addEventListener("click", function () { toggle(); });
  closeBtn.addEventListener("click", function () { toggle(false); });

  form.addEventListener("submit", function (evt) {
    evt.preventDefault();
    if (preview) return;
    submitBtn.disabled = true;
    statusEl.className = "sp-status";
    statusEl.textContent = "Sending...";

    var extId = form.dataset.submissionId || ("widget_" + crypto.randomUUID());
    form.dataset.submissionId = extId;
    var payload = {
      source: "embed_widget",
      external_id: extId,
      sender_name: shadow.getElementById("spName").value.trim() || null,
      sender_email: shadow.getElementById("spEmail").value.trim() || null,
      subject: shadow.getElementById("spSubject").value.trim() || null,
      body: shadow.getElementById("spBody").value,
      metadata: {
        adapter: "embed_widget",
        page_url: window.location.origin + window.location.pathname
      }
    };

    if (scriptEl?.hasAttribute("data-preview")) payload.metadata.submitted_from = "ui_test_cta";

    fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (res) {
        return res.json().then(function (data) {
          if (res.status === 409) delete form.dataset.submissionId;
          return { ok: res.ok && Boolean(data.event_id), data: data };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          throw new Error((result.data && result.data.detail) || "Submission failed");
        }
        statusEl.className = "sp-status ok";
        statusEl.textContent = "Message received. Reference: " + String(result.data.event_id).slice(0, 10);
        delete form.dataset.submissionId;
        form.reset();
      })
      .catch(function (err) {
        statusEl.className = "sp-status err";
        statusEl.textContent = "We couldn’t confirm delivery. Please try again.";
      })
      .finally(function () {
        submitBtn.disabled = false;
      });
  });
})();
