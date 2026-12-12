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
      ".badge { position: fixed; right: 16px; bottom: 16px; z-index: 2147483647; display: inline-flex; align-items: center; gap: 6px; padding: 6px 11px; border-radius: 999px; color: #fff; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: 0 6px 20px rgba(15, 23, 42, 0.25); user-select: none; border: 1px solid rgba(255,255,255,0.2); }",
      ".badge.lane { background: linear-gradient(135deg, #2563eb, #7c3aed); }",
      ".badge.base { background: #334155; }",
      ".pop { position: fixed; right: 16px; bottom: 58px; z-index: 2147483647; width: 210px; background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 5px; box-shadow: 0 12px 30px rgba(15, 23, 42, 0.16); display: none; flex-direction: column; gap: 2px; }",
      ".pop.open { display: flex; }",
      ".pop-item { border: 0; background: transparent; text-align: left; padding: 7px 10px; border-radius: 7px; font: inherit; font-size: 12.5px; color: #1e293b; cursor: pointer; text-decoration: none; }",
      ".pop-item:hover { background: #f1f5f9; }",
      ".mask { position: fixed; inset: 0; z-index: 2147483647; background: rgba(15, 23, 42, 0.52); backdrop-filter: blur(2px); display: none; align-items: center; justify-content: center; padding: 16px; }",
      ".mask.open { display: flex; }",
      ".modal { width: min(960px, 95vw); height: min(720px, 88vh); background: #fff; border-radius: 12px; border: 1px solid #cbd5e1; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(15, 23, 42, 0.34); }",
      ".head { padding: 12px 16px; border-bottom: 1px solid #e2e8f0; background: #f8fafc; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }",
      ".title { font-size: 14px; font-weight: 700; }",
      ".tabs { padding: 8px 16px; border-bottom: 1px solid #e2e8f0; background: #ffffff; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".tab-btn { border: 1px solid #e2e8f0; background: #f8fafc; color: #475569; border-radius: 7px; padding: 5px 11px; font-size: 12px; cursor: pointer; font-weight: 500; }",
      ".tab-btn.active { background: #2563eb; border-color: #2563eb; color: #fff; font-weight: 600; }",
      ".btn { border: 1px solid #cbd5e1; background: #fff; color: #334155; border-radius: 7px; padding: 5px 10px; font-size: 12px; cursor: pointer; }",
      ".btn.primary { background: #2563eb; border-color: #2563eb; color: #fff; font-weight: 600; }",
      ".btn.danger { background: #dc2626; border-color: #dc2626; color: #fff; font-weight: 600; }",
      ".input { padding: 5px 8px; border: 1px solid #cbd5e1; border-radius: 7px; font-size: 12px; color: #0f172a; background: #fff; }",
      ".body { flex: 1; min-height: 0; padding: 14px 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; }",
      ".row { border: 1px solid #e2e8f0; border-radius: 8px; padding: 9px 12px; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }",
      ".row.hit { border-color: #93c5fd; background: #f8faff; }",
      ".pill { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }",
      ".pill.lane { background: #dcfce7; color: #166534; }",
      ".pill.base { background: #f1f5f9; color: #64748b; }",
      ".pre { margin: 0; background: #0f172a; color: #e2e8f0; border-radius: 8px; padding: 10px 12px; font-size: 11.5px; line-height: 1.48; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow: auto; white-space: pre-wrap; min-height: 220px; flex: 1; }",
      ".toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".split { flex: 1; min-height: 0; display: grid; grid-template-columns: 44% 56%; gap: 12px; }"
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
    var title = document.createElement("span");
    title.className = "title";
    title.textContent = "LaneBox Workbench (" + (meta.tag || "baseline") + ")";
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn";
    closeBtn.textContent = "Esc Close";
    head.appendChild(title);
    head.appendChild(closeBtn);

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
      try {
        var tok = String(localStorage.getItem(TOKEN_KEY) || "").trim();
        if (tok) hdrs["Authorization"] = "Bearer " + tok;
      } catch (e) {}
      req.headers = hdrs;
      return fetch(meta.apiBase + path, req).then(function (resp) {
        return resp.json().catch(function () {
          return {};
        }).then(function (d) {
          if (!resp.ok) throw new Error((d && d.error) || "HTTP " + resp.status);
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
            var left = document.createElement("strong");
            left.textContent = svc.service || "-";
            var right = document.createElement("div");
            right.className = "toolbar";
            var pill = document.createElement("span");
            pill.className = "pill " + (svc.route_mode === "lane" ? "lane" : "base");
            pill.textContent = svc.route_mode === "lane" ? "Lane Hit" : "Baseline Fallback";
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
          bar.appendChild(svcSel);
          bar.appendChild(execPill);

          var split = document.createElement("div");
          split.className = "split";
          var left = document.createElement("div");
          left.style.cssText = "display:flex;flex-direction:column;gap:8px;";
          var handlerInp = document.createElement("input");
          handlerInp.className = "input";
          handlerInp.placeholder = "@XxlJob handler name";
          var paramInp = document.createElement("textarea");
          paramInp.className = "input";
          paramInp.style.minHeight = "80px";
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
          left.appendChild(handlerInp);
          left.appendChild(paramInp);
          left.appendChild(actRow);

          var pre = document.createElement("pre");
          pre.className = "pre";
          pre.textContent = "Select or trigger a handler to view execution logs...";
          split.appendChild(left);
          split.appendChild(pre);

          body.appendChild(bar);
          body.appendChild(split);

          var curRunId = 0;

          function loadHandlers() {
            stopXxlPoll();
            apiFetch("/api/v1/xxl/" + encodeURIComponent(svcSel.value) + "/" + encodeURIComponent(meta.tag) + "/handlers")
              .then(function (d) {
                var ex = d.executor || {};
                execPill.className = "pill " + (ex.online ? "lane" : "base");
                execPill.textContent = ex.online ? "online :" + ex.port : "offline";
                if (!handlerInp.value && d.handlers && d.handlers.length) {
                  handlerInp.value = d.handlers[0].handler || "";
                }
              })
              .catch(function (err) {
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
              if (reset) pre.textContent = d.log_content || "";
              else if (d.log_content) pre.textContent += (pre.textContent ? "\n" : "") + d.log_content;
              if (!d.is_end && d.run && d.run.status === "running") {
                xxlPollTimer = setTimeout(function () {
                  pollRunLog(runId, Number(d.next_from_line || fromLine), false);
                }, 1500);
              }
            }).catch(function (err) {
              pre.textContent += "\n[poll error] " + err.message;
            });
          }

          trigBtn.addEventListener("click", function () {
            stopXxlPoll();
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
