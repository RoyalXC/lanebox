(function () {
  "use strict";

  var HOST_ID = "__lanebox_overlay_host";
  var TOKEN_KEY = "lanebox_api_token_v1";
  var SCHEME_KEY = "lanebox_color_scheme_v1";
  var EXCLUDED_HOSTS = { deploy: true, baseline: true, www: true, localhost: true };
  var TAG_RE = /^[a-z0-9][a-z0-9.-]{0,62}$/;

  function detectMeta() {
    var runtime = window.LANEBOX || {};
    var tag = String(runtime.tag || "").trim().toLowerCase();
    var apiBase = String(runtime.apiBase || "").replace(/\/$/, "");
    var controlUrl = String(runtime.controlUrl || (apiBase || location.origin));
    var defaultToken = String(runtime.defaultToken || "").trim();

    if (!tag) {
      var host = String(location.hostname || "").trim().toLowerCase();
      var parts = host ? host.split(".") : [];
      if (parts.length >= 3 && !EXCLUDED_HOSTS[parts[0]]) {
        tag = parts[0];
      } else if (parts.length === 2 && parts[1] === "localhost" && !EXCLUDED_HOSTS[parts[0]]) {
        tag = parts[0];
      }
      if (!tag) {
        try {
          var qTag = String(new URLSearchParams(location.search).get("lane") || "").trim().toLowerCase();
          if (qTag && TAG_RE.test(qTag) && !EXCLUDED_HOSTS[qTag]) {
            tag = qTag;
          }
        } catch (e) {}
      }
    }

    return {
      tag: tag,
      isLane: !!tag,
      apiBase: apiBase,
      controlUrl: controlUrl,
      defaultToken: defaultToken
    };
  }

  function detectColorScheme() {
    try {
      var saved = localStorage.getItem(SCHEME_KEY);
      if (saved === "dark" || saved === "light") return saved;
    } catch (e) {}
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function buildStyles() {
    return [
      ":host {",
      "  all: initial;",
      "  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;",
      "  --bg: #ffffff;",
      "  --surface: #f8fafc;",
      "  --surface-hover: #f1f5f9;",
      "  --ink: #0f172a;",
      "  --ink-muted: #475569;",
      "  --ink-subtle: #64748b;",
      "  --border: #e2e8f0;",
      "  --border-strong: #cbd5e1;",
      "  --accent: #2563eb;",
      "  --accent-soft: #eff6ff;",
      "  --accent-border: #93c5fd;",
      "  --ok-bg: #dcfce7;",
      "  --ok-ink: #166534;",
      "  --ok-border: #86efac;",
      "  --warn-bg: #fef3c7;",
      "  --warn-ink: #92400e;",
      "  --err-bg: #fee2e2;",
      "  --err-ink: #991b1b;",
      "  --pre-bg: #0b0f19;",
      "  --pre-ink: #e2e8f0;",
      "  color: var(--ink);",
      "}",
      ":host([data-theme='dark']) {",
      "  --bg: #0c0c0e;",
      "  --surface: #141417;",
      "  --surface-hover: #1b1b1f;",
      "  --ink: #f4f4f6;",
      "  --ink-muted: #a1a1aa;",
      "  --ink-subtle: #71717a;",
      "  --border: rgba(255, 255, 255, 0.1);",
      "  --border-strong: rgba(255, 255, 255, 0.18);",
      "  --accent: #3b82f6;",
      "  --accent-soft: rgba(59, 130, 246, 0.16);",
      "  --accent-border: rgba(96, 165, 250, 0.45);",
      "  --ok-bg: rgba(34, 197, 94, 0.14);",
      "  --ok-ink: #4ade80;",
      "  --ok-border: rgba(74, 222, 128, 0.32);",
      "  --warn-bg: rgba(245, 158, 11, 0.14);",
      "  --warn-ink: #fbbf24;",
      "  --err-bg: rgba(239, 68, 68, 0.15);",
      "  --err-ink: #f87171;",
      "  --pre-bg: #050507;",
      "  --pre-ink: #e4e4e7;",
      "}",
      "* { box-sizing: border-box; }",
      ".badge { position: fixed; right: 16px; bottom: 16px; z-index: 2147483647; display: inline-flex; align-items: center; gap: 7px; padding: 7px 13px; border-radius: 999px; color: #fff; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35); user-select: none; border: 1px solid rgba(255,255,255,0.22); letter-spacing: 0.01em; }",
      ".badge.lane { background: linear-gradient(135deg, #2563eb, #6d28d9); }",
      ".badge.base { background: #27272a; }",
      ".badge-dot { width: 7px; height: 7px; border-radius: 999px; background: #4ade80; box-shadow: 0 0 8px rgba(74,222,128,0.8); }",
      ".badge.base .badge-dot { background: #a1a1aa; box-shadow: none; }",
      ".pop { position: fixed; right: 16px; bottom: 60px; z-index: 2147483647; width: 224px; background: var(--bg); border: 1px solid var(--border-strong); border-radius: 12px; padding: 6px; box-shadow: 0 16px 36px rgba(0, 0, 0, 0.32); display: none; flex-direction: column; gap: 2px; }",
      ".pop.open { display: flex; }",
      ".pop-item { border: 0; background: transparent; text-align: left; padding: 8px 10px; border-radius: 8px; font: inherit; font-size: 12.5px; color: var(--ink); cursor: pointer; text-decoration: none; display: block; }",
      ".pop-item:hover { background: var(--surface-hover); }",
      ".mask { position: fixed; inset: 0; z-index: 2147483647; background: rgba(0, 0, 0, 0.68); backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; padding: 16px; }",
      ".mask.open { display: flex; }",
      ".modal { width: min(980px, 95vw); height: min(740px, 90vh); background: var(--bg); color: var(--ink); border-radius: 14px; border: 1px solid var(--border-strong); display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 28px 70px rgba(0, 0, 0, 0.55); }",
      ".head { padding: 11px 16px; border-bottom: 1px solid var(--border); background: var(--surface); display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }",
      ".head-left, .head-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".title { font-size: 14px; font-weight: 700; }",
      ".tabs { padding: 8px 16px; border-bottom: 1px solid var(--border); background: var(--bg); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".tab-btn { border: 1px solid var(--border); background: var(--surface); color: var(--ink-muted); border-radius: 8px; padding: 5px 12px; font-size: 12px; cursor: pointer; font-weight: 500; }",
      ".tab-btn:hover { border-color: var(--border-strong); color: var(--ink); }",
      ".tab-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }",
      ".btn { border: 1px solid var(--border-strong); background: var(--surface); color: var(--ink); border-radius: 8px; padding: 5px 10px; font-size: 12px; cursor: pointer; font-weight: 500; }",
      ".btn:hover { border-color: var(--accent); }",
      ".btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }",
      ".btn.danger { background: #dc2626; border-color: #dc2626; color: #fff; font-weight: 600; }",
      ".input { padding: 5px 9px; border: 1px solid var(--border-strong); border-radius: 8px; font-size: 12px; color: var(--ink); background: var(--surface); outline: none; }",
      ".input:focus { border-color: var(--accent); }",
      ".body { flex: 1; min-height: 0; padding: 14px 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; }",
      ".row { border: 1px solid var(--border); background: var(--surface); border-radius: 10px; padding: 10px 13px; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }",
      ".row.hit { border-color: var(--accent-border); background: var(--accent-soft); }",
      ".row-sub { font-size: 11.5px; color: var(--ink-muted); margin-top: 2px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }",
      ".pill { font-size: 11px; padding: 2px 9px; border-radius: 999px; font-weight: 600; border: 1px solid transparent; }",
      ".pill.lane { background: var(--ok-bg); color: var(--ok-ink); border-color: var(--ok-border); }",
      ".pill.base { background: var(--surface-hover); color: var(--ink-muted); border-color: var(--border); }",
      ".pill.warn { background: var(--warn-bg); color: var(--warn-ink); }",
      ".pill.err { background: var(--err-bg); color: var(--err-ink); }",
      ".pre { margin: 0; background: var(--pre-bg); color: var(--pre-ink); border: 1px solid var(--border); border-radius: 10px; padding: 11px 13px; font-size: 11.5px; line-height: 1.5; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow: auto; white-space: pre-wrap; min-height: 220px; flex: 1; }",
      ".toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".split { flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(280px, 43%) 1fr; gap: 12px; }",
      ".left-col, .right-col { display: flex; flex-direction: column; gap: 8px; min-height: 0; }",
      ".section-lbl { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--ink-subtle); }",
      ".chip-list { display: flex; flex-direction: column; gap: 5px; max-height: 132px; overflow-y: auto; }",
      ".chip { text-align: left; border: 1px solid var(--border); background: var(--surface); color: var(--ink); border-radius: 8px; padding: 6px 9px; cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; }",
      ".chip:hover { border-color: var(--border-strong); background: var(--surface-hover); }",
      ".chip.active { border-color: var(--accent); background: var(--accent-soft); }",
      ".chip-sub { font-size: 11px; color: var(--ink-muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }",
      ".runs-list { display: flex; flex-direction: column; gap: 5px; flex: 1; min-height: 70px; overflow-y: auto; }",
      "@media (max-width: 760px) { .split { grid-template-columns: 1fr; } }"
    ].join("\n");
  }

  function init() {
    if (!document.body) return;
    var old = document.getElementById(HOST_ID);
    if (old) old.remove();

    var meta = detectMeta();
    var memToken = "";
    try {
      memToken = String(localStorage.getItem(TOKEN_KEY) || "").trim();
    } catch (e) {}
    if (!memToken && meta.defaultToken) {
      memToken = meta.defaultToken;
    }

    function getToken() {
      try {
        var stored = String(localStorage.getItem(TOKEN_KEY) || "").trim();
        if (stored) return stored;
      } catch (e) {}
      return memToken;
    }

    function saveToken(val) {
      memToken = String(val || "").trim();
      try {
        if (memToken) localStorage.setItem(TOKEN_KEY, memToken);
        else localStorage.removeItem(TOKEN_KEY);
      } catch (e) {}
    }

    var host = document.createElement("div");
    host.id = HOST_ID;
    host.setAttribute("data-theme", detectColorScheme());
    document.body.appendChild(host);
    var shadow = host.attachShadow({ mode: "open" });

    var style = document.createElement("style");
    style.textContent = buildStyles();
    shadow.appendChild(style);

    var badge = document.createElement("button");
    badge.type = "button";
    badge.className = "badge " + (meta.isLane ? "lane" : "base");
    var badgeDot = document.createElement("span");
    badgeDot.className = "badge-dot";
    var badgeText = document.createElement("span");
    badgeText.textContent = meta.isLane ? "LANE: " + meta.tag : "BASELINE";
    badge.appendChild(badgeDot);
    badge.appendChild(badgeText);
    shadow.appendChild(badge);

    var pop = document.createElement("div");
    pop.className = "pop";
    var btnMatrix = document.createElement("button");
    btnMatrix.type = "button";
    btnMatrix.className = "pop-item";
    btnMatrix.textContent = "Routing Matrix";
    var btnLogs = document.createElement("button");
    btnLogs.type = "button";
    btnLogs.className = "pop-item";
    btnLogs.textContent = "Quick Logs";
    var btnXxl = document.createElement("button");
    btnXxl.type = "button";
    btnXxl.className = "pop-item";
    btnXxl.textContent = "Trigger XXL-JOB";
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
    pop.appendChild(btnLogs);
    pop.appendChild(btnXxl);
    pop.appendChild(linkCtrl);
    pop.appendChild(btnHide);
    shadow.appendChild(pop);

    var mask = document.createElement("div");
    mask.className = "mask";
    var modal = document.createElement("div");
    modal.className = "modal";
    var head = document.createElement("div");
    head.className = "head";

    var headLeft = document.createElement("div");
    headLeft.className = "head-left";
    var title = document.createElement("span");
    title.className = "title";
    title.textContent = "LaneBox Workbench";
    var lanePill = document.createElement("span");
    lanePill.className = "pill " + (meta.isLane ? "lane" : "base");
    lanePill.textContent = meta.tag || "baseline";
    var tokPill = document.createElement("span");
    tokPill.className = "pill base";
    headLeft.appendChild(title);
    headLeft.appendChild(lanePill);
    headLeft.appendChild(tokPill);

    var headRight = document.createElement("div");
    headRight.className = "head-right";
    var tokInp = document.createElement("input");
    tokInp.type = "password";
    tokInp.className = "input";
    tokInp.placeholder = "API Token";
    tokInp.style.width = "148px";
    tokInp.value = getToken();
    var tokSaveBtn = document.createElement("button");
    tokSaveBtn.type = "button";
    tokSaveBtn.className = "btn";
    tokSaveBtn.textContent = "Connect";
    var themeBtn = document.createElement("button");
    themeBtn.type = "button";
    themeBtn.className = "btn";
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn";
    closeBtn.textContent = "Esc Close";
    headRight.appendChild(tokInp);
    headRight.appendChild(tokSaveBtn);
    headRight.appendChild(themeBtn);
    headRight.appendChild(closeBtn);
    head.appendChild(headLeft);
    head.appendChild(headRight);

    function syncThemeUi() {
      var cur = host.getAttribute("data-theme") || detectColorScheme();
      themeBtn.textContent = cur === "dark" ? "Light" : "Dark";
    }

    function syncTokenPill(ok) {
      if (ok === true) {
        tokPill.className = "pill lane";
        tokPill.textContent = "API Connected";
      } else if (ok === false) {
        tokPill.className = "pill err";
        tokPill.textContent = "Auth Error";
      } else if (getToken()) {
        tokPill.className = "pill base";
        tokPill.textContent = "Token Ready";
      } else {
        tokPill.className = "pill warn";
        tokPill.textContent = "Token Needed";
      }
    }

    syncThemeUi();
    syncTokenPill(null);

    var tabs = document.createElement("div");
    tabs.className = "tabs";
    var tMatrix = document.createElement("button");
    tMatrix.type = "button";
    tMatrix.className = "tab-btn active";
    tMatrix.textContent = "Routing Matrix";
    var tLogs = document.createElement("button");
    tLogs.type = "button";
    tLogs.className = "tab-btn";
    tLogs.textContent = "Quick Logs";
    var tXxl = document.createElement("button");
    tXxl.type = "button";
    tXxl.className = "tab-btn";
    tXxl.textContent = "XXL-JOB";
    tabs.appendChild(tMatrix);
    tabs.appendChild(tLogs);
    tabs.appendChild(tXxl);

    var body = document.createElement("div");
    body.className = "body";
    modal.appendChild(head);
    modal.appendChild(tabs);
    modal.appendChild(body);
    mask.appendChild(modal);
    shadow.appendChild(mask);

    var activeTab = "matrix";
    var laneServices = [];
    var xxlPollTimer = null;

    function stopXxlPoll() {
      if (xxlPollTimer) {
        clearTimeout(xxlPollTimer);
        xxlPollTimer = null;
      }
    }

    function apiFetch(path, opts) {
      var req = Object.assign({ method: "GET", credentials: "include" }, opts || {});
      var hdrs = Object.assign({ Accept: "application/json" }, req.headers || {});
      var tok = getToken();
      if (tok) hdrs["Authorization"] = "Bearer " + tok;
      req.headers = hdrs;
      return fetch(meta.apiBase + path, req).then(function (resp) {
        return resp.json().catch(function () {
          return {};
        }).then(function (d) {
          if (!resp.ok) {
            if (resp.status === 401 || resp.status === 403) syncTokenPill(false);
            throw new Error((d && d.error) || "HTTP " + resp.status);
          }
          syncTokenPill(true);
          return d;
        });
      });
    }

    function setTab(nextTab) {
      activeTab = nextTab;
      tMatrix.className = "tab-btn" + (activeTab === "matrix" ? " active" : "");
      tLogs.className = "tab-btn" + (activeTab === "logs" ? " active" : "");
      tXxl.className = "tab-btn" + (activeTab === "xxl" ? " active" : "");
      stopXxlPoll();
      if (activeTab === "matrix") renderMatrix();
      else if (activeTab === "logs") renderLogs();
      else renderXxl();
    }

    function ensureLaneServices() {
      return apiFetch("/api/v1/lanes?tag=" + encodeURIComponent(meta.tag || "baseline")).then(function (data) {
        laneServices = Array.isArray(data.lane_services) ? data.lane_services : [];
        return data;
      });
    }

    function renderMatrix() {
      body.textContent = "Loading routing matrix...";
      ensureLaneServices()
        .then(function (data) {
          if (activeTab !== "matrix") return;
          body.textContent = "";
          var rows = Array.isArray(data.services_matrix) ? data.services_matrix : [];
          if (!rows.length) {
            body.textContent = "No services configured.";
            return;
          }
          rows.forEach(function (svc) {
            var row = document.createElement("div");
            row.className = "row" + (svc.route_mode === "lane" ? " hit" : "");

            var left = document.createElement("div");
            var name = document.createElement("strong");
            name.textContent = svc.service || "-";
            left.appendChild(name);
            var sub = document.createElement("div");
            sub.className = "row-sub";
            sub.textContent =
              svc.route_mode === "lane"
                ? (svc.branch || "lane") + " · " + (svc.container_status || "running") + " · " + (svc.jvm_xmx || "")
                : "shared baseline fallback";
            left.appendChild(sub);

            var right = document.createElement("div");
            right.className = "toolbar";
            var pill = document.createElement("span");
            pill.className = "pill " + (svc.route_mode === "lane" ? "lane" : "base");
            pill.textContent = svc.route_mode === "lane" ? "Lane Hit (" + meta.tag + ")" : "Baseline Fallback";
            right.appendChild(pill);
            row.appendChild(left);
            row.appendChild(right);
            body.appendChild(row);
          });
        })
        .catch(function (err) {
          body.textContent = "Failed to load matrix: " + err.message;
        });
    }

    function renderLogs() {
      body.textContent = "Loading services...";
      ensureLaneServices()
        .then(function () {
          if (activeTab !== "logs") return;
          body.textContent = "";
          if (!laneServices.length || !meta.tag) {
            body.textContent = "No lane backend service deployed for logs.";
            return;
          }
          var bar = document.createElement("div");
          bar.className = "toolbar";
          var svcSel = document.createElement("select");
          svcSel.className = "input";
          laneServices.forEach(function (s) {
            var o = document.createElement("option");
            o.value = s.service;
            o.textContent = s.service;
            svcSel.appendChild(o);
          });
          var lvlSel = document.createElement("select");
          lvlSel.className = "input";
          [["", "All Levels"], ["ERROR", "ERROR"], ["WARN", "WARN"]].forEach(function (p) {
            var o = document.createElement("option");
            o.value = p[0];
            o.textContent = p[1];
            lvlSel.appendChild(o);
          });
          var qInp = document.createElement("input");
          qInp.className = "input";
          qInp.placeholder = "Filter keyword...";
          var fetchBtn = document.createElement("button");
          fetchBtn.type = "button";
          fetchBtn.className = "btn primary";
          fetchBtn.textContent = "Fetch Logs";
          bar.appendChild(svcSel);
          bar.appendChild(lvlSel);
          bar.appendChild(qInp);
          bar.appendChild(fetchBtn);

          var pre = document.createElement("pre");
          pre.className = "pre";
          pre.textContent = "Fetching logs...";

          function runFetch() {
            pre.textContent = "Fetching logs...";
            var q =
              "/api/v1/logs/" +
              encodeURIComponent(svcSel.value) +
              "/" +
              encodeURIComponent(meta.tag) +
              "?lines=100" +
              (lvlSel.value ? "&level=" + encodeURIComponent(lvlSel.value) : "") +
              (qInp.value.trim() ? "&q=" + encodeURIComponent(qInp.value.trim()) : "");
            apiFetch(q)
              .then(function (d) {
                pre.textContent = d.logs || "(no matching log lines)";
              })
              .catch(function (err) {
                pre.textContent = "Log fetch error: " + err.message;
              });
          }

          fetchBtn.addEventListener("click", runFetch);
          svcSel.addEventListener("change", runFetch);
          lvlSel.addEventListener("change", runFetch);
          body.appendChild(bar);
          body.appendChild(pre);
          runFetch();
        })
        .catch(function (err) {
          body.textContent = "Failed to load lane services: " + err.message;
        });
    }

    function renderXxl() {
      body.textContent = "Loading XXL-JOB workbench...";
      ensureLaneServices()
        .then(function () {
          if (activeTab !== "xxl") return;
          body.textContent = "";
          if (!laneServices.length || !meta.tag) {
            body.textContent = "No lane backend service deployed for XXL-JOB.";
            return;
          }
          var bar = document.createElement("div");
          bar.className = "toolbar";
          var svcSel = document.createElement("select");
          svcSel.className = "input";
          laneServices.forEach(function (s) {
            var o = document.createElement("option");
            o.value = s.service;
            o.textContent = s.service;
            svcSel.appendChild(o);
          });
          var execPill = document.createElement("span");
          execPill.className = "pill base";
          execPill.textContent = "probing...";
          var refreshBtn = document.createElement("button");
          refreshBtn.type = "button";
          refreshBtn.className = "btn";
          refreshBtn.textContent = "Refresh";
          bar.appendChild(svcSel);
          bar.appendChild(execPill);
          bar.appendChild(refreshBtn);

          var split = document.createElement("div");
          split.className = "split";

          var left = document.createElement("div");
          left.className = "left-col";
          var handlersLbl = document.createElement("div");
          handlersLbl.className = "section-lbl";
          handlersLbl.textContent = "Discovered @XxlJob Handlers";
          var chipList = document.createElement("div");
          chipList.className = "chip-list";
          var handlerInp = document.createElement("input");
          handlerInp.className = "input";
          handlerInp.placeholder = "@XxlJob handler name";
          var paramInp = document.createElement("textarea");
          paramInp.className = "input";
          paramInp.style.minHeight = "66px";
          paramInp.placeholder = "executorParams (optional)";
          var actRow = document.createElement("div");
          actRow.className = "toolbar";
          var trigBtn = document.createElement("button");
          trigBtn.type = "button";
          trigBtn.className = "btn primary";
          trigBtn.textContent = "Trigger";
          var killBtn = document.createElement("button");
          killBtn.type = "button";
          killBtn.className = "btn danger";
          killBtn.textContent = "Kill";
          actRow.appendChild(trigBtn);
          actRow.appendChild(killBtn);

          var runsLbl = document.createElement("div");
          runsLbl.className = "section-lbl";
          runsLbl.textContent = "Recent Runs";
          var runsList = document.createElement("div");
          runsList.className = "runs-list";

          left.appendChild(handlersLbl);
          left.appendChild(chipList);
          left.appendChild(handlerInp);
          left.appendChild(paramInp);
          left.appendChild(actRow);
          left.appendChild(runsLbl);
          left.appendChild(runsList);

          var right = document.createElement("div");
          right.className = "right-col";
          var runHead = document.createElement("div");
          runHead.className = "toolbar";
          var runStatusPill = document.createElement("span");
          runStatusPill.className = "pill base";
          runStatusPill.textContent = "idle";
          var runTitle = document.createElement("span");
          runTitle.className = "row-sub";
          runTitle.textContent = "Execution Log";
          runHead.appendChild(runStatusPill);
          runHead.appendChild(runTitle);
          var pre = document.createElement("pre");
          pre.className = "pre";
          pre.textContent = "Select a handler chip or type a handler name, then click Trigger...";
          right.appendChild(runHead);
          right.appendChild(pre);

          split.appendChild(left);
          split.appendChild(right);

          body.appendChild(bar);
          body.appendChild(split);

          var curRunId = 0;

          function renderChips(handlers) {
            chipList.textContent = "";
            if (!handlers || !handlers.length) {
              var empty = document.createElement("div");
              empty.className = "row-sub";
              empty.textContent = "No @XxlJob handlers discovered; type handler name manually.";
              chipList.appendChild(empty);
              return;
            }
            var curName = handlerInp.value.trim();
            handlers.forEach(function (h) {
              var btn = document.createElement("button");
              btn.type = "button";
              btn.className = "chip" + (curName === h.handler ? " active" : "");
              var nSpan = document.createElement("strong");
              nSpan.textContent = h.handler || "";
              var mSpan = document.createElement("span");
              mSpan.className = "chip-sub";
              mSpan.textContent = (h.simple_class ? h.simple_class + "." : "") + (h.method || "");
              btn.appendChild(nSpan);
              btn.appendChild(mSpan);
              btn.addEventListener("click", function () {
                handlerInp.value = h.handler || "";
                Array.prototype.forEach.call(chipList.children, function (c) {
                  c.classList.remove("active");
                });
                btn.classList.add("active");
              });
              chipList.appendChild(btn);
            });
          }

          function renderRecentRuns(runs) {
            runsList.textContent = "";
            if (!runs || !runs.length) {
              var none = document.createElement("div");
              none.className = "row-sub";
              none.textContent = "No recent triggers yet.";
              runsList.appendChild(none);
              return;
            }
            runs.slice(0, 8).forEach(function (r) {
              var btn = document.createElement("button");
              btn.type = "button";
              btn.className = "chip" + (Number(r.run_id) === curRunId ? " active" : "");
              var leftTxt = document.createElement("span");
              leftTxt.textContent = "#" + r.run_id + " " + (r.handler || "");
              var stPill = document.createElement("span");
              stPill.className = "pill " + (r.status === "succeeded" ? "lane" : r.status === "running" ? "warn" : "err");
              stPill.textContent = r.status || "unknown";
              btn.appendChild(leftTxt);
              btn.appendChild(stPill);
              btn.addEventListener("click", function () {
                curRunId = Number(r.run_id || 0);
                stopXxlPoll();
                if (r.handler) handlerInp.value = r.handler;
                if (curRunId > 0) pollRunLog(curRunId, 1, true);
              });
              runsList.appendChild(btn);
            });
          }

          function loadHandlers() {
            stopXxlPoll();
            apiFetch("/api/v1/xxl/" + encodeURIComponent(svcSel.value) + "/" + encodeURIComponent(meta.tag) + "/handlers")
              .then(function (d) {
                var ex = d.executor || {};
                execPill.className = "pill " + (ex.online ? "lane" : "err");
                execPill.textContent = ex.online ? "online :" + ex.port : "offline";
                if (!handlerInp.value && d.handlers && d.handlers.length) {
                  handlerInp.value = d.handlers[0].handler || "";
                }
                renderChips(d.handlers || []);
                renderRecentRuns(d.recent_runs || []);
              })
              .catch(function (err) {
                execPill.className = "pill err";
                execPill.textContent = "error: " + err.message;
              });
          }

          function pollRunLog(runId, fromLine, reset) {
            if (!mask.classList.contains("open") || activeTab !== "xxl" || runId !== curRunId) return;
            apiFetch(
              "/api/v1/xxl/" +
                encodeURIComponent(svcSel.value) +
                "/" +
                encodeURIComponent(meta.tag) +
                "/runs/" +
                encodeURIComponent(String(runId)) +
                "/log?from_line=" +
                encodeURIComponent(String(fromLine))
            ).then(function (d) {
              if (!mask.classList.contains("open") || activeTab !== "xxl" || runId !== curRunId) return;
              var r = d.run || {};
              var st = r.status || "running";
              runStatusPill.className = "pill " + (st === "succeeded" ? "lane" : st === "running" ? "warn" : "err");
              runStatusPill.textContent = st;
              runTitle.textContent = "run #" + runId + (r.handler ? " · " + r.handler : "") + (r.handle_code ? " · code=" + r.handle_code : "");
              if (reset) pre.textContent = d.log_content || "";
              else if (d.log_content) pre.textContent += (pre.textContent ? "\n" : "") + d.log_content;
              if (!d.is_end && st === "running") {
                xxlPollTimer = setTimeout(function () {
                  pollRunLog(runId, Number(d.next_from_line || fromLine), false);
                }, 1500);
              } else {
                apiFetch("/api/v1/xxl/" + encodeURIComponent(svcSel.value) + "/" + encodeURIComponent(meta.tag) + "/handlers")
                  .then(function (hd) {
                    renderRecentRuns(hd.recent_runs || []);
                  })
                  .catch(function () {});
              }
            }).catch(function (err) {
              pre.textContent += "\n[poll error] " + err.message;
            });
          }

          trigBtn.addEventListener("click", function () {
            stopXxlPoll();
            runStatusPill.className = "pill warn";
            runStatusPill.textContent = "triggering";
            apiFetch("/api/v1/xxl/" + encodeURIComponent(svcSel.value) + "/" + encodeURIComponent(meta.tag) + "/trigger", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ handler: handlerInp.value.trim(), params: paramInp.value })
            }).then(function (d) {
              var run = d.run || {};
              curRunId = Number(run.run_id || 0);
              pre.textContent = "Triggered run #" + curRunId + "...\n";
              if (curRunId > 0) pollRunLog(curRunId, 1, true);
            }).catch(function (err) {
              runStatusPill.className = "pill err";
              runStatusPill.textContent = "failed";
              pre.textContent = "Trigger failed: " + err.message;
            });
          });

          killBtn.addEventListener("click", function () {
            stopXxlPoll();
            apiFetch("/api/v1/xxl/" + encodeURIComponent(svcSel.value) + "/" + encodeURIComponent(meta.tag) + "/kill", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ handler: handlerInp.value.trim(), run_id: curRunId })
            }).then(function () {
              if (curRunId > 0) pollRunLog(curRunId, 1, true);
            }).catch(function (err) {
              pre.textContent = "Kill failed: " + err.message;
            });
          });

          refreshBtn.addEventListener("click", loadHandlers);
          svcSel.addEventListener("change", loadHandlers);
          loadHandlers();
        })
        .catch(function (err) {
          body.textContent = "Failed to load XXL workbench: " + err.message;
        });
    }

    function openModal(tab) {
      pop.classList.remove("open");
      mask.classList.add("open");
      setTab(tab || "matrix");
    }

    function closeModal() {
      stopXxlPoll();
      mask.classList.remove("open");
    }

    tokSaveBtn.addEventListener("click", function () {
      saveToken(tokInp.value.trim());
      syncTokenPill(null);
      setTab(activeTab);
    });
    themeBtn.addEventListener("click", function () {
      var cur = host.getAttribute("data-theme") || detectColorScheme();
      var next = cur === "dark" ? "light" : "dark";
      host.setAttribute("data-theme", next);
      try {
        localStorage.setItem(SCHEME_KEY, next);
      } catch (e) {}
      syncThemeUi();
    });

    badge.addEventListener("click", function () {
      pop.classList.toggle("open");
    });
    btnHide.addEventListener("click", function () {
      pop.classList.remove("open");
      badge.style.display = "none";
    });
    btnMatrix.addEventListener("click", function () { openModal("matrix"); });
    btnLogs.addEventListener("click", function () { openModal("logs"); });
    btnXxl.addEventListener("click", function () { openModal("xxl"); });
    tMatrix.addEventListener("click", function () { setTab("matrix"); });
    tLogs.addEventListener("click", function () { setTab("logs"); });
    tXxl.addEventListener("click", function () { setTab("xxl"); });
    closeBtn.addEventListener("click", closeModal);
    mask.addEventListener("click", function (e) {
      if (e.target === mask) closeModal();
    });
    window.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        pop.classList.remove("open");
        closeModal();
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
