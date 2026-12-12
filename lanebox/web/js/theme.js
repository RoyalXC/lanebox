(function () {
  "use strict";

  var STORAGE_KEY = "lanebox_color_scheme_v1";
  var mql = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function readStoredScheme() {
    try {
      var val = localStorage.getItem(STORAGE_KEY);
      return val === "dark" || val === "light" ? val : null;
    } catch (e) {
      return null;
    }
  }

  function effectiveScheme(stored) {
    if (stored === "dark" || stored === "light") return stored;
    return mql && mql.matches ? "dark" : "light";
  }

  function applyColorScheme(scheme) {
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute("content", scheme === "dark" || scheme === "light" ? scheme : "light dark");
    }
    var btn = document.getElementById("theme-toggle-btn");
    if (btn) {
      var eff = effectiveScheme(scheme);
      btn.textContent = eff === "dark" ? "Light Mode" : "Dark Mode";
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    applyColorScheme(readStoredScheme());
    var btn = document.getElementById("theme-toggle-btn");
    if (btn) {
      btn.addEventListener("click", function () {
        var next = effectiveScheme(readStoredScheme()) === "dark" ? "light" : "dark";
        try {
          localStorage.setItem(STORAGE_KEY, next);
        } catch (e) {}
        applyColorScheme(next);
      });
    }
  });

  window.addEventListener("storage", function (ev) {
    if (ev.key === STORAGE_KEY) applyColorScheme(readStoredScheme());
  });
  if (mql && mql.addEventListener) {
    mql.addEventListener("change", function () {
      if (!readStoredScheme()) applyColorScheme(null);
    });
  }
})();
