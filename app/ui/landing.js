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
})();
