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
  const embedded = scriptEl?.getAttribute("data-embedded") === "true";
  host.dataset.theme = isDark ? "dark" : "light";
  if (embedded) host.setAttribute("data-embedded", "");

  // Site builders may place the script in <head>, before a body exists.
  function mount() {
    if (!document.getElementById(host.id)) document.body.appendChild(host);
  }
  if (document.body) mount();
  else document.addEventListener("DOMContentLoaded", mount, { once: true });

  var shadow = host.attachShadow({ mode: "open" });
  const stylesheet = document.createElement("link");
  stylesheet.rel = "stylesheet";
  stylesheet.href = scriptEl?.getAttribute("data-css-url") || defaultOrigin + "/widget.css";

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

  wrap.hidden = true;
  stylesheet.onload = stylesheet.onerror = () => { wrap.hidden = false; };
  shadow.appendChild(stylesheet);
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
  panel.hidden = !embedded;
  if (embedded) {
    trigger.hidden = closeBtn.hidden = true;
    panel.setAttribute("role", "region");
  }
  trigger.setAttribute("aria-controls", "spPanel");
  trigger.setAttribute("aria-expanded", String(!panel.hidden));

  function toggle(forceOpen) {
    var open = typeof forceOpen === "boolean" ? forceOpen : panel.hidden;
    panel.hidden = !open;
    trigger.setAttribute("aria-expanded", String(open));
    if (open) {
      shadow.getElementById("spName").focus();
    } else {
      trigger.focus();
    }
  }

  trigger.addEventListener("click", function () { toggle(); });
  closeBtn.addEventListener("click", function () { toggle(false); });
  panel.addEventListener("keydown", function (evt) {
    if (!embedded && evt.key === "Escape") toggle(false);
  });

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
        if (res.status === 429) {
          const seconds = Number(res.headers.get("Retry-After"));
          statusEl.textContent = Number.isSafeInteger(seconds) && seconds > 0
            ? "Please wait " + seconds + (seconds === 1 ? " second" : " seconds") + " before trying again."
            : "Please wait a moment before trying again.";
          return null;
        }
        return res.json().then(function (data) {
          if (res.status === 409) delete form.dataset.submissionId;
          return { ok: res.ok && Boolean(data.event_id), data: data };
        });
      })
      .then(function (result) {
        if (result === null) return;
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
