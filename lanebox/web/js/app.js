(function () {
  "use strict";

  var TOKEN_KEY = "lanebox_api_token_v1";
  var currentBaseDomain = "";
  var configuredServices = { backend: [], frontend: [] };
  var logsState = { service: "", tag: "" };
  var xxlState = { service: "", tag: "", runId: 0, pollTimer: null };
  var smokeState = { tag: "" };
  var configState = { service: "", tag: "" };

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function getToken() {
    try {
      return String(localStorage.getItem(TOKEN_KEY) || "").trim();
    } catch (e) {
      return "";
    }
  }

  function setToken(tok) {
    try {
      if (tok) localStorage.setItem(TOKEN_KEY, tok);
      else localStorage.removeItem(TOKEN_KEY);
    } catch (e) {}
  }

  function absorbQueryToken() {
    try {
      var u = new URL(location.href);
      var qTok = String(u.searchParams.get("token") || "").trim();
      if (qTok) {
        setToken(qTok);
        u.searchParams.delete("token");
        var clean = u.pathname + (u.searchParams.toString() ? "?" + u.searchParams.toString() : "") + u.hash;
        window.history.replaceState({}, document.title, clean);
      }
    } catch (e) {}
  }

  function apiFetch(path, opts) {
    var reqOpts = Object.assign({ method: "GET" }, opts || {});
    var headers = Object.assign({ Accept: "application/json" }, reqOpts.headers || {});
    var tok = getToken();
    if (tok) headers["Authorization"] = "Bearer " + tok;
    reqOpts.headers = headers;
    return fetch(path, reqOpts).then(function (resp) {
      return resp.json().catch(function () {
        return {};
      }).then(function (body) {
        if (!resp.ok) {
          throw new Error((body && body.error) || "HTTP " + resp.status);
        }
        return body;
      });
    });
  }

  function showBanner(msg) {
    var banner = document.getElementById("status-banner");
    if (!banner) return;
    if (!msg) {
      banner.hidden = true;
      banner.textContent = "";
    } else {
      banner.hidden = false;
      banner.textContent = msg;
    }
  }

  function laneEntryUrl(ln) {
    if (currentBaseDomain === "localhost" && ln && ln.tag) {
      return "http://" + ln.tag + ".localhost:8088/";
    }
    return (ln && ln.url) || "#";
  }

  function statusBadgeClass(meta) {
    if (meta && meta.sleeping) return "badge warn";
    var st = String((meta && meta.container_status) || "").toLowerCase();
    if (st.indexOf("up") === 0) return "badge ok";
    return "badge err";
  }

  function stopXxlPoll() {
    if (xxlState.pollTimer) {
      clearTimeout(xxlState.pollTimer);
      xxlState.pollTimer = null;
    }
  }

  function populateDeployServices() {
    var kindSel = document.getElementById("deploy-kind");
    var svcSel = document.getElementById("deploy-service");
    var xmxInp = document.getElementById("deploy-xmx");
    if (!kindSel || !svcSel) return;
    var kind = kindSel.value === "frontend" ? "frontend" : "backend";
    var list = configuredServices[kind] || [];
    svcSel.textContent = "";
    if (!list.length) {
      var noneOpt = document.createElement("option");
      noneOpt.value = "";
      noneOpt.textContent = "(no configured " + kind + " services)";
      svcSel.appendChild(noneOpt);
    } else {
      list.forEach(function (name) {
        var o = document.createElement("option");
        o.value = name;
        o.textContent = name;
        svcSel.appendChild(o);
      });
    }
    if (xmxInp) {
      xmxInp.disabled = kind === "frontend";
      if (kind === "frontend") xmxInp.value = "";
    }
  }

  function openDeployModal() {
    var dlg = document.getElementById("deploy-dialog");
    if (!dlg) return;
    populateDeployServices();
    var stBox = document.getElementById("deploy-status-box");
    if (stBox) {
      stBox.hidden = true;
      stBox.textContent = "";
    }
    dlg.showModal();
  }

  function submitDeployModal() {
    var kind = (document.getElementById("deploy-kind") || {}).value || "backend";
    var service = (document.getElementById("deploy-service") || {}).value || "";
    var branch = String((document.getElementById("deploy-branch") || {}).value || "").trim();
    var tag = String((document.getElementById("deploy-tag") || {}).value || "").trim();
    var xmx = String((document.getElementById("deploy-xmx") || {}).value || "").trim();
    var ifRunning = (document.getElementById("deploy-if-running") || {}).value || "queue";
    var forceClean = !!((document.getElementById("deploy-force-clean") || {}).checked);
    var stBox = document.getElementById("deploy-status-box");

    if (!service || !branch) {
      if (stBox) {
        stBox.hidden = false;
        stBox.textContent = "Service and branch are required.";
      }
      return;
    }
    if (stBox) {
      stBox.hidden = false;
      stBox.textContent = "Submitting deployment job...";
    }
    apiFetch("/api/v1/deploy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        kind: kind,
        service: service,
        branch: branch,
        tag: tag,
        jvm_xmx: xmx,
        if_running: ifRunning,
        force_clean: forceClean
      })
    })
      .then(function (d) {
        var job = d.job || {};
        if (stBox) {
          stBox.hidden = false;
          stBox.textContent = "Queued " + (job.job_id || "") + " for " + (job.service || service) + " [" + (job.tag || tag || branch) + "].";
        }
        loadAll();
      })
      .catch(function (err) {
        if (stBox) {
          stBox.hidden = false;
          stBox.textContent = "Deploy rejected: " + err.message;
        }
      });
  }

  function loadTokensList() {
    var tbody = document.getElementById("tokens-tbody");
    if (!tbody) return;
    tbody.textContent = "";
    apiFetch("/api/v1/tokens")
      .then(function (d) {
        var list = Array.isArray(d.tokens) ? d.tokens : [];
        tbody.textContent = "";
        if (!list.length) {
          var tr = document.createElement("tr");
          var td = el("td", "lane-meta", "No personal tokens issued yet.");
          td.colSpan = 6;
          tr.appendChild(td);
          tbody.appendChild(tr);
          return;
        }
        list.forEach(function (t) {
          var tr = document.createElement("tr");
          var prefTd = document.createElement("td");
          prefTd.appendChild(el("code", "", (t.token_prefix || "") + "..."));
          tr.appendChild(prefTd);
          tr.appendChild(el("td", "", t.operator || "-"));
          tr.appendChild(el("td", "", t.label || "-"));
          var stTd = document.createElement("td");
          var isRevoked = !!t.revoked_at;
          stTd.appendChild(el("span", isRevoked ? "badge err" : "badge ok", isRevoked ? "revoked" : "active"));
          tr.appendChild(stTd);
          tr.appendChild(el("td", "", t.created_at || "-"));
          var actTd = document.createElement("td");
          if (!isRevoked) {
            var revBtn = el("button", "btn sm danger", "Revoke");
            revBtn.type = "button";
            revBtn.addEventListener("click", function () {
              apiFetch("/api/v1/tokens/" + encodeURIComponent(t.token_id), { method: "DELETE" })
                .then(function () {
                  loadTokensList();
                  loadAll();
                })
                .catch(function (err) {
                  showBanner("Token revoke failed: " + err.message);
                });
            });
            actTd.appendChild(revBtn);
          } else {
            actTd.appendChild(el("span", "lane-meta", "-"));
          }
          tr.appendChild(actTd);
          tbody.appendChild(tr);
        });
      })
      .catch(function (err) {
        var tr = document.createElement("tr");
        var td = el("td", "lane-meta", "Failed to load tokens: " + err.message);
        td.colSpan = 6;
        tr.appendChild(td);
        tbody.appendChild(tr);
      });
  }

  function openTokensModal() {
    var dlg = document.getElementById("tokens-dialog");
    if (!dlg) return;
    var box = document.getElementById("tok-issued-box");
    if (box) {
      box.hidden = true;
      box.textContent = "";
    }
    dlg.showModal();
    loadTokensList();
  }

  function issuePersonalToken() {
    var op = String((document.getElementById("tok-operator") || {}).value || "").trim();
    var lbl = String((document.getElementById("tok-label") || {}).value || "").trim();
    var box = document.getElementById("tok-issued-box");
    apiFetch("/api/v1/tokens", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operator: op, label: lbl })
    })
      .then(function (d) {
        var info = d.token_info || {};
        if (box) {
          box.hidden = false;
          box.textContent = "";
          box.appendChild(el("div", "", "Issued token for " + (info.operator || "-") + " (shown once):"));
          var row = el("div", "dialog-toolbar", "");
          var code = el("code", "", info.token || "");
          var copyBtn = el("button", "btn sm", "Copy");
          copyBtn.type = "button";
          copyBtn.addEventListener("click", function () {
            if (navigator.clipboard && info.token) {
              navigator.clipboard.writeText(info.token).then(function () {
                copyBtn.textContent = "Copied";
              }).catch(function () {});
            }
          });
          row.appendChild(code);
          row.appendChild(copyBtn);
          box.appendChild(row);
        }
        loadTokensList();
        loadAll();
      })
      .catch(function (err) {
        if (box) {
          box.hidden = false;
          box.textContent = "Issue failed: " + err.message;
        }
      });
  }

  function openLogsModal(service, tag) {
    var dlg = document.getElementById("logs-dialog");
    if (!dlg) return;
    logsState.service = service;
    logsState.tag = tag;
    var pill = document.getElementById("logs-target-pill");
    if (pill) pill.textContent = service + " · " + tag;
    var sumBox = document.getElementById("logs-summary-box");
    if (sumBox) {
      sumBox.hidden = true;
      sumBox.textContent = "";
    }
    var lvl = document.getElementById("logs-level");
    if (lvl) lvl.value = "";
    var qry = document.getElementById("logs-query");
    if (qry) qry.value = "";
    dlg.showModal();
    fetchDialogLogs();
  }

  function fetchDialogLogs() {
    var pre = document.getElementById("logs-pre");
    if (!pre || !logsState.service || !logsState.tag) return;
    var lvl = (document.getElementById("logs-level") || {}).value || "";
    var kw = String((document.getElementById("logs-query") || {}).value || "").trim();
    pre.textContent = "Fetching logs...";
    var url =
      "/api/v1/logs/" +
      encodeURIComponent(logsState.service) +
      "/" +
      encodeURIComponent(logsState.tag) +
      "?lines=120" +
      (lvl ? "&level=" + encodeURIComponent(lvl) : "") +
      (kw ? "&q=" + encodeURIComponent(kw) : "");
    apiFetch(url)
      .then(function (d) {
        pre.textContent = d.logs || "(no matching log lines)";
      })
      .catch(function (err) {
        pre.textContent = "Log fetch failed: " + err.message;
      });
  }

  function fetchDialogLogSummary() {
    var sumBox = document.getElementById("logs-summary-box");
    if (!sumBox || !logsState.service || !logsState.tag) return;
    sumBox.hidden = false;
    sumBox.textContent = "Computing log summary...";
    apiFetch(
      "/api/v1/logs/" + encodeURIComponent(logsState.service) + "/" + encodeURIComponent(logsState.tag) + "/summary"
    )
      .then(function (d) {
        sumBox.textContent = "";
        sumBox.appendChild(
          el("div", "", "Container: " + (d.container || "-") + " · Errors: " + (d.error_count || 0) + " · Warns: " + (d.warn_count || 0))
        );
        var tops = Array.isArray(d.top_errors) ? d.top_errors : [];
        if (!tops.length) {
          sumBox.appendChild(el("div", "lane-meta", "No ERROR signatures found in recent log tail."));
        } else {
          tops.slice(0, 5).forEach(function (t) {
            sumBox.appendChild(el("code", "", "[" + (t.count || 1) + "x] " + (t.signature || "")));
          });
        }
      })
      .catch(function (err) {
        sumBox.textContent = "Summary error: " + err.message;
      });
  }

  function renderXxlChips(handlers) {
    var box = document.getElementById("xxl-handlers-list");
    var inp = document.getElementById("xxl-handler-input");
    if (!box) return;
    box.textContent = "";
    if (!handlers || !handlers.length) {
      box.appendChild(el("div", "lane-meta", "No @XxlJob handlers discovered."));
      return;
    }
    var cur = inp ? inp.value.trim() : "";
    handlers.forEach(function (h) {
      var chip = el("button", "chip" + (cur === h.handler ? " active" : ""), "");
      chip.type = "button";
      chip.appendChild(el("strong", "", h.handler || ""));
      chip.appendChild(el("span", "lane-meta", (h.simple_class ? h.simple_class + "." : "") + (h.method || "")));
      chip.addEventListener("click", function () {
        if (inp) inp.value = h.handler || "";
        Array.prototype.forEach.call(box.children, function (c) {
          c.classList.remove("active");
        });
        chip.classList.add("active");
      });
      box.appendChild(chip);
    });
  }

  function renderXxlRuns(runs) {
    var box = document.getElementById("xxl-runs-list");
    if (!box) return;
    box.textContent = "";
    if (!runs || !runs.length) {
      box.appendChild(el("div", "lane-meta", "No recent runs recorded."));
      return;
    }
    runs.slice(0, 8).forEach(function (r) {
      var chip = el("button", "chip" + (Number(r.run_id) === xxlState.runId ? " active" : ""), "");
      chip.type = "button";
      chip.appendChild(el("span", "", "#" + r.run_id + " · " + (r.handler || "")));
      var stCls = r.status === "succeeded" ? "badge ok" : r.status === "running" ? "badge warn" : "badge err";
      chip.appendChild(el("span", stCls, r.status || "-"));
      chip.addEventListener("click", function () {
        stopXxlPoll();
        xxlState.runId = Number(r.run_id || 0);
        var inp = document.getElementById("xxl-handler-input");
        if (inp && r.handler) inp.value = r.handler;
        if (xxlState.runId > 0) pollXxlRunLog(xxlState.runId, 1, true);
      });
      box.appendChild(chip);
    });
  }

  function loadXxlHandlers() {
    if (!xxlState.service || !xxlState.tag) return;
    stopXxlPoll();
    var execPill = document.getElementById("xxl-exec-pill");
    var inp = document.getElementById("xxl-handler-input");
    if (execPill) {
      execPill.className = "badge";
      execPill.textContent = "probing...";
    }
    apiFetch("/api/v1/xxl/" + encodeURIComponent(xxlState.service) + "/" + encodeURIComponent(xxlState.tag) + "/handlers")
      .then(function (d) {
        var ex = d.executor || {};
        if (execPill) {
          execPill.className = ex.online ? "badge ok" : "badge err";
          execPill.textContent = ex.online ? "online :" + ex.port : "offline";
        }
        if (inp && !inp.value && d.handlers && d.handlers.length) {
          inp.value = d.handlers[0].handler || "";
        }
        renderXxlChips(d.handlers || []);
        renderXxlRuns(d.recent_runs || []);
      })
      .catch(function (err) {
        if (execPill) {
          execPill.className = "badge err";
          execPill.textContent = "error: " + err.message;
        }
      });
  }

  function pollXxlRunLog(runId, fromLine, reset) {
    var dlg = document.getElementById("xxl-dialog");
    if (!dlg || !dlg.open || runId !== xxlState.runId) return;
    var pre = document.getElementById("xxl-log-pre");
    var pill = document.getElementById("xxl-run-pill");
    var title = document.getElementById("xxl-run-title");
    apiFetch(
      "/api/v1/xxl/" +
        encodeURIComponent(xxlState.service) +
        "/" +
        encodeURIComponent(xxlState.tag) +
        "/runs/" +
        encodeURIComponent(String(runId)) +
        "/log?from_line=" +
        encodeURIComponent(String(fromLine))
    )
      .then(function (d) {
        if (!dlg.open || runId !== xxlState.runId) return;
        var r = d.run || {};
        var st = r.status || "running";
        if (pill) {
          pill.className = st === "succeeded" ? "badge ok" : st === "running" ? "badge warn" : "badge err";
          pill.textContent = st;
        }
        if (title) {
          title.textContent = "run #" + runId + (r.handler ? " · " + r.handler : "") + (r.handle_code ? " · code=" + r.handle_code : "");
        }
        if (pre) {
          if (reset) pre.textContent = d.log_content || "";
          else if (d.log_content) pre.textContent += (pre.textContent ? "\n" : "") + d.log_content;
        }
        if (!d.is_end && st === "running") {
          xxlState.pollTimer = setTimeout(function () {
            pollXxlRunLog(runId, Number(d.next_from_line || fromLine), false);
          }, 1500);
        } else {
          apiFetch("/api/v1/xxl/" + encodeURIComponent(xxlState.service) + "/" + encodeURIComponent(xxlState.tag) + "/handlers")
            .then(function (hd) {
              renderXxlRuns(hd.recent_runs || []);
            })
            .catch(function () {});
        }
      })
      .catch(function (err) {
        if (pre) pre.textContent += "\n[poll error] " + err.message;
      });
  }

  function openXxlModal(service, tag) {
    var dlg = document.getElementById("xxl-dialog");
    if (!dlg) return;
    stopXxlPoll();
    xxlState.service = service;
    xxlState.tag = tag;
    xxlState.runId = 0;
    var pill = document.getElementById("xxl-target-pill");
    if (pill) pill.textContent = service + " · " + tag;
    var inp = document.getElementById("xxl-handler-input");
    if (inp) inp.value = "";
    var runPill = document.getElementById("xxl-run-pill");
    if (runPill) {
      runPill.className = "badge";
      runPill.textContent = "idle";
    }
    var runTitle = document.getElementById("xxl-run-title");
    if (runTitle) runTitle.textContent = "Select or trigger a handler";
    var pre = document.getElementById("xxl-log-pre");
    if (pre) pre.textContent = "Waiting for trigger...";
    dlg.showModal();
    loadXxlHandlers();
  }

  function openSmokeModal(tag) {
    var dlg = document.getElementById("smoke-dialog");
    if (!dlg) return;
    smokeState.tag = tag;
    var pill = document.getElementById("smoke-tag-pill");
    if (pill) pill.textContent = tag;
    var metaBox = document.getElementById("smoke-meta");
    if (metaBox) {
      metaBox.hidden = true;
      metaBox.textContent = "";
    }
    var pre = document.getElementById("smoke-pre");
    if (pre) pre.textContent = "Click \"Run Smoke\" to probe through the edge ingress...";
    dlg.showModal();
  }

  function runDialogSmoke() {
    if (!smokeState.tag) return;
    var method = (document.getElementById("smoke-method") || {}).value || "GET";
    var pathVal = String((document.getElementById("smoke-path") || {}).value || "/").trim() || "/";
    var metaBox = document.getElementById("smoke-meta");
    var pre = document.getElementById("smoke-pre");
    if (pre) pre.textContent = "Probing " + method + " " + pathVal + " ...";
    apiFetch("/api/v1/smoke", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tag: smokeState.tag, method: method, path: pathVal })
    })
      .then(function (d) {
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "";
          metaBox.appendChild(
            el(
              "div",
              "",
              "HTTP " +
                (d.http_status || 0) +
                " · " +
                (d.latency_ms || 0) +
                " ms · Host: " +
                (d.host || "-") +
                " · Header: " +
                (d.lane_header || "X-Lane-Tag") +
                "=" +
                (d.tag || "") +
                (d.trace_id ? " · Trace: " + d.trace_id : "")
            )
          );
        }
        var raw = d.body_preview || "(empty response body)";
        try {
          raw = JSON.stringify(JSON.parse(raw), null, 2);
        } catch (e) {}
        if (pre) pre.textContent = raw;
      })
      .catch(function (err) {
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "Probe error: " + err.message;
        }
        if (pre) pre.textContent = err.message;
      });
  }

  function renderOverview(statusData) {
    var container = document.getElementById("overview-cards");
    if (!container) return;
    container.textContent = "";
    var nodes = Array.isArray(statusData.nodes) ? statusData.nodes : [];
    var memLabel = String(statusData.min_free_mem_mb || 0) + " MB floor";
    if (nodes.length) {
      var freeSum = nodes.reduce(function (acc, n) {
        return acc + (n.healthy ? Number(n.mem_available_mb || 0) : 0);
      }, 0);
      memLabel = String(freeSum) + " MB (" + String(nodes.length) + " node" + (nodes.length > 1 ? "s" : "") + ")";
    }
    var cards = [
      { label: "Active Lanes", value: String((statusData.lanes || []).length) },
      { label: "Backend Instances", value: String((statusData.backend || []).length) },
      { label: "Cluster Free Mem", value: memLabel },
      { label: "Default TTL", value: String(statusData.ttl_days || 3) + " d" }
    ];
    cards.forEach(function (c) {
      var card = el("div", "stat-card");
      card.appendChild(el("div", "stat-label", c.label));
      card.appendChild(el("div", "stat-value", c.value));
      container.appendChild(card);
    });
  }

  function renderLanes(lanes) {
    var grid = document.getElementById("lanes-grid");
    var countEl = document.getElementById("lanes-count");
    if (countEl) countEl.textContent = String(lanes.length);
    if (!grid) return;
    grid.textContent = "";
    if (!lanes.length) {
      grid.appendChild(el("div", "lane-meta", "No active swimlanes found."));
      return;
    }
    lanes.forEach(function (ln) {
      var card = el("article", "lane-card");
      var head = el("div", "lane-card-head");
      head.appendChild(el("code", "", ln.tag));
      var badges = el("div", "");
      badges.style.display = "flex";
      badges.style.gap = "6px";
      if (ln.running_count > 0) badges.appendChild(el("span", "badge ok", "up " + ln.running_count));
      if (ln.sleeping_count > 0) badges.appendChild(el("span", "badge warn", "sleep " + ln.sleeping_count));
      if (ln.abnormal_count > 0) badges.appendChild(el("span", "badge err", "abnormal " + ln.abnormal_count));
      head.appendChild(badges);
      card.appendChild(head);

      var href = laneEntryUrl(ln);
      var urlLink = el("a", "lane-link", href);
      urlLink.href = href;
      urlLink.target = "_blank";
      urlLink.rel = "noopener";
      card.appendChild(urlLink);

      var bList = Array.isArray(ln.backends) ? ln.backends : [];
      if (bList.length) {
        var pillsWrap = el("div", "svc-pills");
        bList.forEach(function (b) {
          pillsWrap.appendChild(el("span", "badge", (b.service || "-") + "@" + (b.branch || "lane")));
        });
        card.appendChild(pillsWrap);
      }

      card.appendChild(el("div", "lane-meta", "Operators: " + ((ln.operators || []).join(", ") || "-")));
      card.appendChild(el("div", "lane-meta", "Earliest TTL: " + (ln.earliest_expires_at || "-")));

      var actions = el("div", "lane-actions");
      var smokeBtn = el("button", "btn sm", "Smoke");
      smokeBtn.type = "button";
      smokeBtn.addEventListener("click", function () {
        openSmokeModal(ln.tag);
      });
      var sleepBtn = el("button", "btn sm", ln.sleeping_count > 0 && ln.running_count === 0 ? "Wake All" : "Sleep All");
      sleepBtn.type = "button";
      sleepBtn.addEventListener("click", function () {
        var act = ln.sleeping_count > 0 && ln.running_count === 0 ? "wake" : "sleep";
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag) + "/" + act, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        })
          .then(loadAll)
          .catch(function (err) {
            showBanner(act + " failed: " + err.message);
          });
      });
      var renewBtn = el("button", "btn sm", "Renew +3d");
      renewBtn.type = "button";
      renewBtn.addEventListener("click", function () {
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag) + "/renew", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ days: 3 })
        })
          .then(loadAll)
          .catch(function (err) {
            showBanner("Renew failed: " + err.message);
          });
      });
      var tdBtn = el("button", "btn sm danger", "Teardown");
      tdBtn.type = "button";
      tdBtn.addEventListener("click", function () {
        if (!window.confirm("Teardown all containers in lane " + ln.tag + "?")) return;
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag), { method: "DELETE" })
          .then(loadAll)
          .catch(function (err) {
            showBanner("Teardown failed: " + err.message);
          });
      });
      actions.appendChild(smokeBtn);
      actions.appendChild(sleepBtn);
      actions.appendChild(renewBtn);
      actions.appendChild(tdBtn);
      card.appendChild(actions);
      grid.appendChild(card);
    });
  }

  function renderBackends(list, xmxDefaults) {
    var tbody = document.getElementById("backend-tbody");
    var countEl = document.getElementById("backend-count");
    if (countEl) countEl.textContent = String(list.length);
    if (!tbody) return;
    tbody.textContent = "";
    if (!list.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No backend instances registered.");
      emptyTd.colSpan = 7;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }
    list.forEach(function (b) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "", b.service || "-"));
      var tagTd = document.createElement("td");
      tagTd.appendChild(el("code", "", b.tag || "-"));
      tr.appendChild(tagTd);

      var stTd = document.createElement("td");
      stTd.appendChild(el("span", statusBadgeClass(b), b.sleeping ? "sleeping" : (b.container_status || "-")));
      tr.appendChild(stTd);

      var xmxTd = document.createElement("td");
      xmxTd.appendChild(el("code", "", b.jvm_xmx || (xmxDefaults && xmxDefaults[b.service]) || "1024m"));
      tr.appendChild(xmxTd);

      tr.appendChild(el("td", "", (b.branch || "-") + " (" + (b.commit || "-") + ")"));
      tr.appendChild(el("td", "", b.expires_at || "-"));

      var actTd = el("td", "row-actions");
      var logsBtn = el("button", "btn sm", "Logs");
      logsBtn.type = "button";
      logsBtn.addEventListener("click", function () {
        openLogsModal(b.service, b.tag);
      });
      var xxlBtn = el("button", "btn sm", "XXL-JOB");
      xxlBtn.type = "button";
      xxlBtn.addEventListener("click", function () {
        openXxlModal(b.service, b.tag);
      });
      var cfgBtn = el("button", "btn sm", "Config");
      cfgBtn.type = "button";
      cfgBtn.addEventListener("click", function () {
        openConfigModal(b.service, b.tag);
      });
      var restartBtn = el("button", "btn sm", "Restart");
      restartBtn.type = "button";
      restartBtn.addEventListener("click", function () {
        apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag) + "/restart", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        })
          .then(loadAll)
          .catch(function (err) {
            showBanner("Restart failed: " + err.message);
          });
      });
      var sleepBtn = el("button", "btn sm", b.sleeping ? "Wake" : "Sleep");
      sleepBtn.type = "button";
      sleepBtn.addEventListener("click", function () {
        var act = b.sleeping ? "wake" : "sleep";
        apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag) + "/" + act, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        })
          .then(loadAll)
          .catch(function (err) {
            showBanner(act + " failed: " + err.message);
          });
      });
      var tdBtn = el("button", "btn sm danger", "Teardown");
      tdBtn.type = "button";
      tdBtn.addEventListener("click", function () {
        if (!window.confirm("Teardown " + b.service + " (" + b.tag + ")?")) return;
        apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag), { method: "DELETE" })
          .then(loadAll)
          .catch(function (err) {
            showBanner("Teardown failed: " + err.message);
          });
      });
      actTd.appendChild(logsBtn);
      actTd.appendChild(xxlBtn);
      actTd.appendChild(cfgBtn);
      actTd.appendChild(restartBtn);
      actTd.appendChild(sleepBtn);
      actTd.appendChild(tdBtn);
      tr.appendChild(actTd);

      tbody.appendChild(tr);
    });
  }

  function renderFrontends(list) {
    var tbody = document.getElementById("frontend-tbody");
    var countEl = document.getElementById("frontend-count");
    if (countEl) countEl.textContent = String(list.length);
    if (!tbody) return;
    tbody.textContent = "";
    if (!list.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No frontend lanes deployed.");
      emptyTd.colSpan = 5;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }
    list.forEach(function (f) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "", f.service || f.repo || "frontend"));
      var tagTd = document.createElement("td");
      tagTd.appendChild(el("code", "", f.tag || "-"));
      tr.appendChild(tagTd);
      tr.appendChild(el("td", "", (f.branch || "-") + (f.commit ? " (" + f.commit + ")" : "")));
      tr.appendChild(el("td", "", f.expires_at || "-"));
      var pathTd = document.createElement("td");
      pathTd.appendChild(el("code", "", f.entry_path || f.dist_path || "-"));
      tr.appendChild(pathTd);
      tbody.appendChild(tr);
    });
  }

  function openConfigModal(service, tag) {
    var dlg = document.getElementById("config-dialog");
    if (!dlg) return;
    configState.service = service;
    configState.tag = tag;
    var pill = document.getElementById("config-target-pill");
    if (pill) pill.textContent = service + " · " + tag;
    var metaBox = document.getElementById("config-meta");
    if (metaBox) metaBox.hidden = true;
    var pre = document.getElementById("config-preview-pre");
    if (pre) pre.textContent = "Loading overrides...";
    dlg.showModal();
    apiFetch("/api/v1/config/" + encodeURIComponent(service) + "/" + encodeURIComponent(tag))
      .then(function (d) {
        var inp = document.getElementById("config-yaml-input");
        if (inp) inp.value = d.raw_yaml || "";
        if (metaBox && d.updated_at) {
          metaBox.hidden = false;
          metaBox.textContent = "Updated by " + (d.updated_by || "-") + " at " + d.updated_at;
        }
        if (pre) pre.textContent = JSON.stringify(d.overrides || {}, null, 2);
      })
      .catch(function (err) {
        if (pre) pre.textContent = "Load failed: " + err.message;
      });
  }

  function saveConfigOverrides() {
    if (!configState.service || !configState.tag) return;
    var yamlText = String((document.getElementById("config-yaml-input") || {}).value || "");
    var metaBox = document.getElementById("config-meta");
    var pre = document.getElementById("config-preview-pre");
    apiFetch("/api/v1/config/" + encodeURIComponent(configState.service) + "/" + encodeURIComponent(configState.tag), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ yaml: yamlText })
    })
      .then(function (d) {
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "Saved overrides (" + Object.keys(d.overrides || {}).length + " key(s)). Restart container to apply.";
        }
        if (pre) pre.textContent = JSON.stringify(d.overrides || {}, null, 2);
        loadAll();
      })
      .catch(function (err) {
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "Save failed: " + err.message;
        }
      });
  }

  function clearConfigOverrides() {
    if (!configState.service || !configState.tag) return;
    var metaBox = document.getElementById("config-meta");
    var pre = document.getElementById("config-preview-pre");
    apiFetch("/api/v1/config/" + encodeURIComponent(configState.service) + "/" + encodeURIComponent(configState.tag), {
      method: "DELETE"
    })
      .then(function () {
        var inp = document.getElementById("config-yaml-input");
        if (inp) inp.value = "";
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "Cleared all overrides for " + configState.service + " [" + configState.tag + "].";
        }
        if (pre) pre.textContent = "{}";
        loadAll();
      })
      .catch(function (err) {
        if (metaBox) {
          metaBox.hidden = false;
          metaBox.textContent = "Clear failed: " + err.message;
        }
      });
  }

  function openMqModal() {
    var dlg = document.getElementById("mq-dialog");
    if (!dlg) return;
    var list = document.getElementById("mq-recent-list");
    if (list) list.textContent = "";
    dlg.showModal();
    apiFetch("/api/v1/mq/topics")
      .then(function (d) {
        var sel = document.getElementById("mq-topic-select");
        if (!sel) return;
        sel.textContent = "";
        var topics = Array.isArray(d.topics) ? d.topics : Array.isArray(d.all_topics) ? d.all_topics : [];
        topics.forEach(function (t) {
          var opt = document.createElement("option");
          opt.value = t;
          opt.textContent = t;
          sel.appendChild(opt);
        });
      })
      .catch(function (err) {
        var pre = document.getElementById("mq-result-pre");
        if (pre) pre.textContent = "Failed loading topics: " + err.message;
      });
  }

  function queryMqMessages() {
    var topic = String((document.getElementById("mq-topic-select") || {}).value || "").trim();
    var tag = String((document.getElementById("mq-tag-input") || {}).value || "").trim();
    var pre = document.getElementById("mq-result-pre");
    var list = document.getElementById("mq-recent-list");
    if (!topic) return;
    if (pre) pre.textContent = "Querying recent messages...";
    apiFetch("/api/v1/mq/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ topic: topic, tag: tag, limit: 10 })
    })
      .then(function (d) {
        var msgs = Array.isArray(d.messages) ? d.messages : [];
        if (list) {
          list.textContent = "";
          msgs.forEach(function (m, idx) {
            var chip = el("button", "chip", (m.msg_id || "#" + (idx + 1)));
            chip.type = "button";
            chip.addEventListener("click", function () {
              var bodyEl = document.getElementById("mq-msg-body");
              if (bodyEl) bodyEl.value = typeof m.body === "string" ? m.body : JSON.stringify(m.body || m, null, 2);
            });
            list.appendChild(chip);
          });
        }
        if (pre) pre.textContent = JSON.stringify(d, null, 2);
      })
      .catch(function (err) {
        if (pre) pre.textContent = "Query failed: " + err.message;
      });
  }

  function replayMqMessage() {
    var topic = String((document.getElementById("mq-topic-select") || {}).value || "").trim();
    var tag = String((document.getElementById("mq-tag-input") || {}).value || "").trim();
    var bodyVal = String((document.getElementById("mq-msg-body") || {}).value || "");
    var pre = document.getElementById("mq-result-pre");
    if (!topic || !tag) {
      if (pre) pre.textContent = "Topic and target lane tag are required.";
      return;
    }
    if (pre) pre.textContent = "Replaying message to lane " + tag + "...";
    apiFetch("/api/v1/mq/replay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ topic: topic, tag: tag, body: bodyVal })
    })
      .then(function (d) {
        if (pre) pre.textContent = JSON.stringify(d, null, 2);
      })
      .catch(function (err) {
        if (pre) pre.textContent = "Replay failed: " + err.message;
      });
  }

  function renderJobs(jobs) {
    var tbody = document.getElementById("jobs-tbody");
    var countEl = document.getElementById("jobs-count");
    if (countEl) countEl.textContent = String(jobs.length);
    if (!tbody) return;
    tbody.textContent = "";
    if (!jobs.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No deployment jobs yet.");
      emptyTd.colSpan = 7;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }
    jobs.forEach(function (j) {
      var tr = document.createElement("tr");
      var idTd = document.createElement("td");
      idTd.appendChild(el("code", "", j.job_id || "-"));
      tr.appendChild(idTd);
      tr.appendChild(el("td", "", (j.kind || "-") + " " + (j.service || "-")));
      tr.appendChild(el("td", "", (j.tag || "-") + " / " + (j.branch || "-")));
      var stTd = document.createElement("td");
      var stCls = j.status === "succeeded" ? "badge ok" : j.status === "failed" ? "badge err" : "badge warn";
      stTd.appendChild(el("span", stCls, (j.status || "-") + (j.stage ? " (" + j.stage + ")" : "")));
      tr.appendChild(stTd);
      tr.appendChild(el("td", "", j.operator || "-"));
      tr.appendChild(el("td", "", j.updated_at || "-"));

      var actTd = document.createElement("td");
      if (j.status === "queued") {
        var cancelBtn = el("button", "btn sm danger", "Cancel");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", function () {
          apiFetch("/api/v1/jobs/" + encodeURIComponent(j.job_id) + "/cancel", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          })
            .then(loadAll)
            .catch(function (err) {
              showBanner("Cancel failed: " + err.message);
            });
        });
        actTd.appendChild(cancelBtn);
      } else {
        actTd.appendChild(el("span", "lane-meta", j.failure_summary ? j.failure_summary.slice(0, 60) : "-"));
      }
      tr.appendChild(actTd);

      tbody.appendChild(tr);
    });
  }

  function renderAudit(items) {
    var tbody = document.getElementById("audit-tbody");
    if (!tbody) return;
    tbody.textContent = "";
    items.forEach(function (a) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "", a.ts || "-"));
      tr.appendChild(el("td", "", a.operator || "-"));
      var actTd = document.createElement("td");
      actTd.appendChild(el("code", "", a.action || "-"));
      tr.appendChild(actTd);
      tr.appendChild(el("td", "", a.target || "-"));
      tr.appendChild(el("td", "", a.tag || "-"));
      tr.appendChild(el("td", "", a.detail || "-"));
      tbody.appendChild(tr);
    });
  }

  function loadAll() {
    showBanner("");
    apiFetch("/api/v1/health")
      .then(function (h) {
        currentBaseDomain = String(h.base_domain || "").trim().toLowerCase();
        var proj = document.getElementById("project-pill");
        var hdr = document.getElementById("header-pill");
        if (proj) proj.textContent = h.project + " · " + h.base_domain;
        if (hdr) hdr.textContent = h.lane_header || "X-Lane-Tag";
      })
      .catch(function (err) {
        showBanner("Health check failed: " + err.message);
      });

    Promise.all([
      apiFetch("/api/v1/status"),
      apiFetch("/api/v1/jobs"),
      apiFetch("/api/v1/audit?limit=25"),
      apiFetch("/api/v1/plugins").catch(function () { return null; })
    ])
      .then(function (res) {
        var st = res[0];
        var jres = res[1];
        var aud = res[2];
        var plugs = res[3];
        configuredServices.backend = Array.isArray(st.configured_backend_services) ? st.configured_backend_services : [];
        configuredServices.frontend = Array.isArray(st.configured_frontend_services) ? st.configured_frontend_services : [];
        var opPill = document.getElementById("operator-pill");
        if (opPill) opPill.textContent = st.operator || "authenticated";
        var mqBtn = document.getElementById("open-mq-btn");
        if (mqBtn && plugs && Array.isArray(plugs.plugins)) {
          var hasMq = plugs.plugins.some(function (p) { return p.plugin_id === "rocketmq" && p.enabled === "true"; });
          mqBtn.hidden = !hasMq;
        }
        renderOverview(st);
        renderLanes(st.lanes || []);
        renderBackends(st.backend || [], st.service_default_xmx || {});
        renderFrontends(st.frontend || []);
        renderJobs((jres && jres.jobs) || []);
        renderAudit((aud && aud.items) || []);
      })
      .catch(function (err) {
        if (!getToken() && String(err.message || "").indexOf("401") >= 0) {
          showBanner("Sign in via SSO or enter an API token above to inspect live lanes and instances.");
        } else {
          showBanner("API error: " + err.message);
        }
      });
  }

  document.addEventListener("DOMContentLoaded", function () {
    absorbQueryToken();
    var tokenInput = document.getElementById("token-input");
    if (tokenInput) tokenInput.value = getToken();
    document.getElementById("save-token-btn")?.addEventListener("click", function () {
      setToken(tokenInput ? tokenInput.value.trim() : "");
      loadAll();
    });
    document.getElementById("refresh-btn")?.addEventListener("click", loadAll);

    document.getElementById("open-deploy-btn")?.addEventListener("click", openDeployModal);
    document.getElementById("deploy-close-btn")?.addEventListener("click", function () { document.getElementById("deploy-dialog")?.close(); });
    document.getElementById("deploy-kind")?.addEventListener("change", populateDeployServices);
    document.getElementById("deploy-submit-btn")?.addEventListener("click", submitDeployModal);

    document.getElementById("open-tokens-btn")?.addEventListener("click", openTokensModal);
    document.getElementById("tokens-close-btn")?.addEventListener("click", function () { document.getElementById("tokens-dialog")?.close(); });
    document.getElementById("tok-issue-btn")?.addEventListener("click", issuePersonalToken);

    var logsDlg = document.getElementById("logs-dialog");
    document.getElementById("logs-close-btn")?.addEventListener("click", function () { logsDlg?.close(); });
    document.getElementById("logs-fetch-btn")?.addEventListener("click", fetchDialogLogs);
    document.getElementById("logs-level")?.addEventListener("change", fetchDialogLogs);
    document.getElementById("logs-summary-btn")?.addEventListener("click", fetchDialogLogSummary);

    var xxlDlg = document.getElementById("xxl-dialog");
    xxlDlg?.addEventListener("close", stopXxlPoll);
    document.getElementById("xxl-close-btn")?.addEventListener("click", function () { xxlDlg?.close(); });
    document.getElementById("xxl-refresh-btn")?.addEventListener("click", loadXxlHandlers);
    document.getElementById("xxl-trigger-btn")?.addEventListener("click", function () {
      stopXxlPoll();
      var handlerVal = String((document.getElementById("xxl-handler-input") || {}).value || "").trim();
      var paramsVal = String((document.getElementById("xxl-params-input") || {}).value || "");
      var pre = document.getElementById("xxl-log-pre");
      var pill = document.getElementById("xxl-run-pill");
      if (pill) {
        pill.className = "badge warn";
        pill.textContent = "triggering";
      }
      apiFetch("/api/v1/xxl/" + encodeURIComponent(xxlState.service) + "/" + encodeURIComponent(xxlState.tag) + "/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ handler: handlerVal, params: paramsVal })
      })
        .then(function (d) {
          var run = d.run || {};
          xxlState.runId = Number(run.run_id || 0);
          if (pre) pre.textContent = "Triggered run #" + xxlState.runId + "...\n";
          if (xxlState.runId > 0) pollXxlRunLog(xxlState.runId, 1, true);
        })
        .catch(function (err) {
          if (pill) {
            pill.className = "badge err";
            pill.textContent = "failed";
          }
          if (pre) pre.textContent = "Trigger failed: " + err.message;
        });
    });
    document.getElementById("xxl-kill-btn")?.addEventListener("click", function () {
      stopXxlPoll();
      var handlerVal = String((document.getElementById("xxl-handler-input") || {}).value || "").trim();
      var pre = document.getElementById("xxl-log-pre");
      apiFetch("/api/v1/xxl/" + encodeURIComponent(xxlState.service) + "/" + encodeURIComponent(xxlState.tag) + "/kill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ handler: handlerVal, run_id: xxlState.runId })
      })
        .then(function () {
          if (xxlState.runId > 0) pollXxlRunLog(xxlState.runId, 1, true);
        })
        .catch(function (err) {
          if (pre) pre.textContent = "Kill failed: " + err.message;
        });
    });

    var smokeDlg = document.getElementById("smoke-dialog");
    document.getElementById("smoke-close-btn")?.addEventListener("click", function () { smokeDlg?.close(); });
    document.getElementById("smoke-run-btn")?.addEventListener("click", runDialogSmoke);
    document.querySelectorAll(".smoke-preset").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var inp = document.getElementById("smoke-path");
        if (inp) inp.value = btn.getAttribute("data-path") || "/";
        runDialogSmoke();
      });
    });

    document.getElementById("config-close-btn")?.addEventListener("click", function () { document.getElementById("config-dialog")?.close(); });
    document.getElementById("config-save-btn")?.addEventListener("click", saveConfigOverrides);
    document.getElementById("config-clear-btn")?.addEventListener("click", clearConfigOverrides);

    document.getElementById("open-mq-btn")?.addEventListener("click", openMqModal);
    document.getElementById("mq-close-btn")?.addEventListener("click", function () { document.getElementById("mq-dialog")?.close(); });
    document.getElementById("mq-query-btn")?.addEventListener("click", queryMqMessages);
    document.getElementById("mq-replay-btn")?.addEventListener("click", replayMqMessage);

    loadAll();
  });
})();
