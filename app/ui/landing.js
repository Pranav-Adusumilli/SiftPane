(function () {
  "use strict";

  try {
    var saved = localStorage.getItem("siftpane_theme");
    if (saved === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
    }
  } catch (_e) {
    // ignore storage errors
  }

  // Silently warm Postgres compute in the background while visitor reads landing page
  function warmBackend(attempt) {
    if (typeof fetch !== "function") return;
    fetch("/health", { cache: "no-store" })
      .then(function (res) {
        if ((res.status === 502 || res.status === 503 || res.status === 504) && attempt < 2) {
          setTimeout(function () { warmBackend(attempt + 1); }, 1500 * (attempt + 1));
        }
      })
      .catch(function () {
        if (attempt < 2) {
          setTimeout(function () { warmBackend(attempt + 1); }, 1500 * (attempt + 1));
        }
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { warmBackend(0); });
  } else {
    warmBackend(0);
  }
})();
