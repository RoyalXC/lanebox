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

  function systemScheme() {
    return mql && mql.matches ? "dark" : "light";
  }

  function effectiveScheme(stored) {
    if (stored === "dark" || stored === "light") return stored;
    return systemScheme();
  }

  function applyColorScheme(stored) {
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute("content", stored === "dark" || stored === "light" ? stored : "light dark");
    }
    var btn = document.getElementById("theme-toggle-btn");
    var lbl = document.getElementById("theme-toggle-label");
    var eff = effectiveScheme(stored);
    var nextText = eff === "dark" ? "Switch to light theme" : "Switch to dark theme";
    if (btn) {
      btn.setAttribute("aria-label", nextText);
      btn.setAttribute("title", nextText);
    }
    if (lbl) {
      lbl.textContent = nextText;
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    applyColorScheme(readStoredScheme());
    var btn = document.getElementById("theme-toggle-btn");
    if (btn) {
      btn.addEventListener("click", function () {
        var target = effectiveScheme(readStoredScheme()) === "dark" ? "light" : "dark";
        var sys = systemScheme();
        try {
          if (target === sys) {
            localStorage.removeItem(STORAGE_KEY);
          } else {
            localStorage.setItem(STORAGE_KEY, target);
          }
        } catch (e) {}
        applyColorScheme(target === sys ? null : target);
      });
    }
  });

  window.addEventListener("storage", function (ev) {
    if (ev.key === STORAGE_KEY) applyColorScheme(readStoredScheme());
  });
})();
