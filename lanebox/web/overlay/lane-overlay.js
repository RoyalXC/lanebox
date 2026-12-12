(function () {
  "use strict";

  var HOST_ID = "__lanebox_overlay_host";
  var TOKEN_KEY = "lanebox_api_token_v1";

  function detectMeta() {
    var runtime = window.LANEBOX || {};
    var tag = String(runtime.tag || "").trim();
    var apiBase = String(runtime.apiBase || "").replace(/\/$/, "");
    var controlUrl = String(runtime.controlUrl || (apiBase || location.origin));
    if (!tag) {
      var parts = String(location.hostname || "").split(".");
      if (parts.length >= 3 && parts[0] !== "deploy" && parts[0] !== "baseline") {
        tag = parts[0];
      }
    }
    return { tag: tag, isLane: !!tag, apiBase: apiBase, controlUrl: controlUrl };
  }

  function buildStyles() {
    return [
      ":host { all: initial; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #0f172a; }",
      "* { box-sizing: border-box; }",
      ".badge { position: fixed; right: 16px; bottom: 16px; z-index: 2147483647; display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border-radius: 999px; color: #fff; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: 0 6px 20px rgba(15, 23, 42, 0.25); user-select: none; }",
      ".badge.lane { background: linear-gradient(135deg, #2563eb, #7c3aed); }",
      ".badge.base { background: #334155; }",
      ".pop { position: fixed; right: 16px; bottom: 56px; z-index: 2147483647; width: 205px; background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 5px; box-shadow: 0 12px 30px rgba(15, 23, 42, 0.16); display: none; flex-direction: column; gap: 2px; }",
      ".pop.open { display: flex; }",
      ".pop-item { border: 0; background: transparent; text-align: left; padding: 7px 10px; border-radius: 7px; font: inherit; font-size: 12.5px; color: #1e293b; cursor: pointer; text-decoration: none; }",
      ".pop-item:hover { background: #f1f5f9; }",
      ".mask { position: fixed; inset: 0; z-index: 2147483647; background: rgba(15, 23, 42, 0.52); display: none; align-items: center; justify-content: center; padding: 16px; }",
      ".mask.open { display: flex; }",
      ".modal { width: min(860px, 94vw); max-height: 84vh; background: #fff; border-radius: 12px; border: 1px solid #cbd5e1; display: flex; flex-direction: column; overflow: hidden; }",
      ".head { padding: 12px 16px; border-bottom: 1px solid #e2e8f0; background: #f8fafc; display: flex; align-items: center; justify-content: space-between; gap: 10px; }",
      ".title { font-size: 14px; font-weight: 700; }",
      ".btn { border: 1px solid #cbd5e1; background: #fff; color: #334155; border-radius: 7px; padding: 5px 10px; font-size: 12px; cursor: pointer; }",
      ".body { padding: 14px 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }",
      ".row { border: 1px solid #e2e8f0; border-radius: 8px; padding: 9px 12px; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }",
      ".row.hit { border-color: #93c5fd; background: #f8faff; }",
      ".pill { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }",
      ".pill.lane { background: #dcfce7; color: #166534; }",
      ".pill.base { background: #f1f5f9; color: #64748b; }"
    ].join("\n");
  }

  function init() {
    if (!document.body) return;
    var old = document.getElementById(HOST_ID);
    if (old) old.remove();

    var meta = detectMeta();
    var host = document.createElement("div");
    host.id = HOST_ID;
    document.body.appendChild(host);
    var shadow = host.attachShadow({ mode: "open" });

    var style = document.createElement("style");
    style.textContent = buildStyles();
    shadow.appendChild(style);

    var badge = document.createElement("button");
    badge.type = "button";
    badge.className = "badge " + (meta.isLane ? "lane" : "base");
    badge.textContent = meta.isLane ? "LANE: " + meta.tag : "BASELINE";
    shadow.appendChild(badge);

    var pop = document.createElement("div");
    pop.className = "pop";
    var btnMatrix = document.createElement("button");
    btnMatrix.type = "button";
    btnMatrix.className = "pop-item";
    btnMatrix.textContent = "Routing Matrix";
    var linkCtrl = document.createElement("a");
    linkCtrl.className = "pop-item";
    linkCtrl.href = meta.controlUrl;
    linkCtrl.target = "_blank";
    linkCtrl.rel = "noopener";
    linkCtrl.textContent = "LaneBox Console";
    var btnHide = document.createElement("button");
    btnHide.type = "button";
    btnHide.className = "pop-item";
    btnHide.textContent = "Hide Badge";
    pop.appendChild(btnMatrix);
    pop.appendChild(linkCtrl);
    pop.appendChild(btnHide);
    shadow.appendChild(pop);

    var mask = document.createElement("div");
    mask.className = "mask";
    var modal = document.createElement("div");
    modal.className = "modal";
    var head = document.createElement("div");
    head.className = "head";
    var title = document.createElement("span");
    title.className = "title";
    title.textContent = "LaneBox Routing Matrix (" + (meta.tag || "baseline") + ")";
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn";
    closeBtn.textContent = "Close";
    head.appendChild(title);
    head.appendChild(closeBtn);

    var body = document.createElement("div");
    body.className = "body";
    modal.appendChild(head);
    modal.appendChild(body);
    mask.appendChild(modal);
    shadow.appendChild(mask);

    function loadMatrix() {
      body.textContent = "Loading routing matrix...";
      var hdrs = { Accept: "application/json" };
      try {
        var tok = String(localStorage.getItem(TOKEN_KEY) || "").trim();
        if (tok) hdrs["Authorization"] = "Bearer " + tok;
      } catch (e) {}

      var url = meta.apiBase + "/api/v1/lanes?tag=" + encodeURIComponent(meta.tag || "baseline");
      fetch(url, { headers: hdrs, credentials: "include" })
        .then(function (resp) {
          return resp.json().then(function (d) {
            if (!resp.ok) throw new Error((d && d.error) || "HTTP " + resp.status);
            return d;
          });
        })
        .then(function (data) {
          body.textContent = "";
          var rows = Array.isArray(data.services_matrix) ? data.services_matrix : [];
          if (!rows.length) {
            body.textContent = "No services configured.";
            return;
          }
          rows.forEach(function (svc) {
            var row = document.createElement("div");
            row.className = "row" + (svc.route_mode === "lane" ? " hit" : "");
            var left = document.createElement("strong");
            left.textContent = svc.service || "-";
            var pill = document.createElement("span");
            pill.className = "pill " + (svc.route_mode === "lane" ? "lane" : "base");
            pill.textContent = svc.route_mode === "lane" ? "Lane Hit" : "Baseline Fallback";
            row.appendChild(left);
            row.appendChild(pill);
            body.appendChild(row);
          });
        })
        .catch(function (err) {
          body.textContent = "Failed to load matrix: " + err.message;
        });
    }

    badge.addEventListener("click", function () {
      pop.classList.toggle("open");
    });
    btnHide.addEventListener("click", function () {
      pop.classList.remove("open");
      badge.style.display = "none";
    });
    btnMatrix.addEventListener("click", function () {
      pop.classList.remove("open");
      mask.classList.add("open");
      loadMatrix();
    });
    closeBtn.addEventListener("click", function () {
      mask.classList.remove("open");
    });
    mask.addEventListener("click", function (e) {
      if (e.target === mask) mask.classList.remove("open");
    });
    window.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        pop.classList.remove("open");
        mask.classList.remove("open");
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
