(function () {
  "use strict";

  var TOKEN_KEY = "lanebox_api_token_v1";
  var currentBaseDomain = "";
  var configuredServices = { backend: [], frontend: [] };
  var lastStatusData = null;

  var logsState = { service: "", tag: "", streamCtrl: null, streaming: false };
  var jobState = { jobId: "", streamCtrl: null };
  var xxlState = { service: "", tag: "", runId: 0, pollTimer: null, handlers: [] };
  var smokeState = { tag: "" };
  var configState = { service: "", tag: "" };

  var jobsPager = { page: 1, pageSize: 10, q: "", status: "", operator: "" };
  var auditPager = { page: 1, pageSize: 10, q: "", action: "", operator: "" };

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

  function showToast(msg, kind) {
    var region = document.getElementById("toast-region");
    if (!region || !msg) return;
    var node = el("div", "toast" + (kind ? " " + kind : ""), msg);
    region.appendChild(node);
    setTimeout(function () {
      node.remove();
    }, 3200);
  }

  function copyText(text, label) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        showToast((label || "Text") + " copied to clipboard", "ok");
      }).catch(function () {});
    }
  }

  function setupDialogLightDismissPolyfill() {
    if ("closedBy" in HTMLDialogElement.prototype) return;
    var outside = function (e, dlg) {
      var r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    document.querySelectorAll('dialog[closedby="any"]').forEach(function (dlg) {
      var pressedOutside = false;
      dlg.addEventListener("pointerdown", function (e) {
        pressedOutside = dlg.open && outside(e, dlg);
      });
      dlg.addEventListener("pointerup", function (e) {
        if (pressedOutside && dlg.open && outside(e, dlg)) {
          dlg.close();
        }
        pressedOutside = false;
      });
    });
  }

  function streamSse(url, callbacks) {
    var ctrl = new AbortController();
    var headers = { Accept: "text/event-stream" };
    var tok = getToken();
    if (tok) headers["Authorization"] = "Bearer " + tok;
    fetch(url, { headers: headers, signal: ctrl.signal })
      .then(function (resp) {
        if (!resp.ok || !resp.body) {
          throw new Error("HTTP " + resp.status);
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder();
        var buf = "";
        function pump() {
          return reader.read().then(function (res) {
            if (res.done) {
              if (callbacks.onDone) callbacks.onDone();
              return;
            }
            buf += decoder.decode(res.value, { stream: true });
            var frames = buf.split("\n\n");
            buf = frames.pop() || "";
            frames.forEach(function (frame) {
              var evName = "message";
              var dataLines = [];
              frame.split("\n").forEach(function (line) {
                if (line.indexOf("event:") === 0) {
                  evName = line.slice(6).trim();
                } else if (line.indexOf("data:") === 0) {
                  dataLines.push(line.slice(5).trim());
                }
              });
              if (dataLines.length && callbacks.onEvent) {
                var raw = dataLines.join("\n");
                var parsed = raw;
                try {
                  parsed = JSON.parse(raw);
                } catch (e) {}
                callbacks.onEvent(evName, parsed);
              }
            });
            return pump();
          });
        }
        return pump();
      })
      .catch(function (err) {
        if (err && err.name === "AbortError") return;
        if (callbacks.onError) callbacks.onError(err);
      });
    return ctrl;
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

  function meterClass(pct) {
    if (pct >= 88) return "meter-fill err";
    if (pct >= 72) return "meter-fill warn";
    return "meter-fill";
  }

  function closeRowPopover() {
    var pop = document.getElementById("row-action-popover");
    if (!pop) return;
    if (typeof pop.hidePopover === "function" && pop.matches(":popover-open")) {
      try { pop.hidePopover(); } catch (e) {}
    }
    pop.removeAttribute("data-open");
  }

  function openRowActionPopover(triggerBtn, b) {
    var pop = document.getElementById("row-action-popover");
    if (!pop) return;
    closeRowPopover();
    pop.textContent = "";

    function addBtn(label, cls, onClick) {
      var item = el("button", cls ? "popover-item " + cls : "popover-item", label);
      item.type = "button";
      item.addEventListener("click", function () {
        closeRowPopover();
        onClick();
      });
      pop.appendChild(item);
    }

    addBtn("XXL-JOB Direct", "", function () { openXxlModal(b.service, b.tag); });
    addBtn("Restart Container", "", function () {
      apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag) + "/restart", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      })
        .then(function () {
          showToast("Restarted " + b.service + " [" + b.tag + "]", "ok");
          loadAll();
        })
        .catch(function (err) { showBanner("Restart failed: " + err.message); });
    });
    addBtn(b.sleeping ? "Wake Service" : "Sleep Service", "", function () {
      var act = b.sleeping ? "wake" : "sleep";
      apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag) + "/" + act, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      })
        .then(function () {
          showToast((act === "wake" ? "Woke " : "Slept ") + b.service + " [" + b.tag + "]", "ok");
          loadAll();
        })
        .catch(function (err) { showBanner(act + " failed: " + err.message); });
    });
    addBtn("Redeploy...", "", function () {
      openDeployModal({
        kind: "backend",
        service: b.service,
        branch: b.branch || "",
        tag: b.tag || "",
        xmx: b.jvm_xmx || ""
      });
    });

    pop.appendChild(el("div", "popover-sep", ""));
    addBtn("Teardown Instance", "danger", function () {
      if (!window.confirm("Teardown " + b.service + " (" + b.tag + ")?")) return;
      apiFetch("/api/v1/services/" + encodeURIComponent(b.service) + "/" + encodeURIComponent(b.tag), { method: "DELETE" })
        .then(function () {
          showToast("Torndown " + b.service + " [" + b.tag + "]", "ok");
          loadAll();
        })
        .catch(function (err) { showBanner("Teardown failed: " + err.message); });
    });

    if (typeof pop.showPopover === "function") {
      try {
        pop.showPopover();
      } catch (e) {
        pop.setAttribute("data-open", "true");
      }
    } else {
      pop.setAttribute("data-open", "true");
    }

    var tr = triggerBtn.getBoundingClientRect();
    var pr = pop.getBoundingClientRect();
    var popW = pr.width || 180;
    var popH = pr.height || 200;
    var left = Math.min(Math.max(8, tr.right - popW), Math.max(8, window.innerWidth - popW - 8));
    var top = tr.bottom + 6;
    if (top + popH > window.innerHeight - 10 && tr.top - popH - 6 > 8) {
      top = tr.top - popH - 6;
    }
    pop.style.left = Math.round(left) + "px";
    pop.style.top = Math.round(top) + "px";
  }

  function stopLogsStream() {
    if (logsState.streamCtrl) {
      logsState.streamCtrl.abort();
      logsState.streamCtrl = null;
    }
    logsState.streaming = false;
    var btn = document.getElementById("logs-stream-btn");
    if (btn) {
      btn.textContent = "Live Stream";
      btn.className = "btn";
    }
  }

  function stopJobStream() {
    if (jobState.streamCtrl) {
      jobState.streamCtrl.abort();
      jobState.streamCtrl = null;
    }
  }

  function stopXxlPoll() {
    if (xxlState.pollTimer) {
      clearTimeout(xxlState.pollTimer);
      xxlState.pollTimer = null;
    }
  }

  function populateDeployServices(preferredService) {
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
      if (preferredService && list.indexOf(preferredService) >= 0) {
        svcSel.value = preferredService;
      }
    }
    if (xmxInp) {
      xmxInp.disabled = kind === "frontend";
      if (kind === "frontend") xmxInp.value = "";
    }
  }

  function openDeployModal(prefill) {
    var dlg = document.getElementById("deploy-dialog");
    if (!dlg) return;
    var kindEl = document.getElementById("deploy-kind");
    if (kindEl && prefill && prefill.kind) kindEl.value = prefill.kind;
    populateDeployServices(prefill && prefill.service ? prefill.service : "");
    var brEl = document.getElementById("deploy-branch");
    var tagEl = document.getElementById("deploy-tag");
    var xmxEl = document.getElementById("deploy-xmx");
    if (prefill) {
      if (brEl && prefill.branch != null) brEl.value = prefill.branch;
      if (tagEl && prefill.tag != null) tagEl.value = prefill.tag;
      if (xmxEl && prefill.xmx != null) xmxEl.value = prefill.xmx;
    }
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
          stBox.textContent = "";
          var row = el("div", "dialog-toolbar", "");
          row.appendChild(el("span", "", "Queued " + (job.job_id || "") + " for " + (job.service || service) + " [" + (job.tag || tag || branch) + "]."));
          if (job.job_id) {
            var viewBtn = el("button", "btn sm primary", "View Build Log");
            viewBtn.type = "button";
            viewBtn.addEventListener("click", function () {
              document.getElementById("deploy-dialog")?.close();
              openJobModal(job.job_id);
            });
            row.appendChild(viewBtn);
          }
          stBox.appendChild(row);
        }
        showToast("Submitted job " + (job.job_id || ""), "ok");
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
          tr.appendChild(el("td", "tabular", t.created_at || "-"));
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
                .catch(function (err) { showBanner("Token revoke failed: " + err.message); });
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
            copyText(info.token || "", "API Token");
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
    stopLogsStream();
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
    stopLogsStream();
    var lvl = (document.getElementById("logs-level") || {}).value || "";
    var kw = String((document.getElementById("logs-query") || {}).value || "").trim();
    pre.textContent = "Fetching logs...";
    var url =
      "/api/v1/logs/" +
      encodeURIComponent(logsState.service) +
      "/" +
      encodeURIComponent(logsState.tag) +
      "?lines=160" +
      (lvl ? "&level=" + encodeURIComponent(lvl) : "") +
      (kw ? "&q=" + encodeURIComponent(kw) : "");
    apiFetch(url)
      .then(function (d) {
        pre.textContent = d.logs || "(no matching log lines)";
        pre.scrollTop = pre.scrollHeight;
      })
      .catch(function (err) {
        pre.textContent = "Log fetch failed: " + err.message;
      });
  }

  function toggleLogsStream() {
    var btn = document.getElementById("logs-stream-btn");
    var pre = document.getElementById("logs-pre");
    if (!logsState.service || !logsState.tag || !pre) return;
    if (logsState.streaming) {
      stopLogsStream();
      return;
    }
    logsState.streaming = true;
    if (btn) {
      btn.textContent = "Stop Stream";
      btn.className = "btn danger";
    }
    pre.textContent = "";
    var streamUrl =
      "/api/v1/logs/" +
      encodeURIComponent(logsState.service) +
      "/" +
      encodeURIComponent(logsState.tag) +
      "/stream?lines=120&max_wait=120";
    logsState.streamCtrl = streamSse(streamUrl, {
      onEvent: function (ev, payload) {
        if (ev === "log" && payload && payload.line != null) {
          pre.textContent += payload.line + "\n";
          pre.scrollTop = pre.scrollHeight;
        }
      },
      onDone: function () {
        stopLogsStream();
      },
      onError: function (err) {
        pre.textContent += "\n[stream error] " + err.message + "\n";
        stopLogsStream();
      }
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

  function renderJobMeta(job) {
    var box = document.getElementById("job-meta-box");
    var stPill = document.getElementById("job-status-pill");
    var retryBtn = document.getElementById("job-retry-btn");
    var cancelBtn = document.getElementById("job-cancel-btn");
    var st = String((job && job.status) || "-");
    if (stPill) {
      stPill.className = st === "succeeded" ? "badge ok" : st === "failed" || st === "cancelled" ? "badge err" : "badge warn";
      stPill.textContent = st + (job && job.stage ? " (" + job.stage + ")" : "");
    }
    var active = st === "queued" || st === "running";
    if (retryBtn) retryBtn.hidden = active || !job;
    if (cancelBtn) cancelBtn.hidden = st !== "queued";
    if (!box || !job) return;
    box.textContent = "";
    box.appendChild(
      el("div", "", (job.kind || "-") + " · " + (job.service || "-") + " · tag=" + (job.tag || "-") + " · branch=" + (job.branch || "-"))
    );
    box.appendChild(
      el("div", "lane-meta", "Operator: " + (job.operator || "-") + " · Created: " + (job.created_at || "-") + " · Updated: " + (job.updated_at || "-"))
    );
    if (job.failure_summary) {
      box.appendChild(el("div", "", "Failure: " + job.failure_summary));
    }
  }

  function openJobModal(jobId) {
    var dlg = document.getElementById("job-dialog");
    if (!dlg || !jobId) return;
    stopJobStream();
    jobState.jobId = jobId;
    var idPill = document.getElementById("job-id-pill");
    var pre = document.getElementById("job-log-pre");
    if (idPill) idPill.textContent = jobId;
    if (pre) pre.textContent = "Loading job details...";
    dlg.showModal();

    apiFetch("/api/v1/jobs/" + encodeURIComponent(jobId) + "/log?lines=400")
      .then(function (d) {
        var job = d.job || {};
        renderJobMeta(job);
        if (job.status === "queued" || job.status === "running") {
          if (pre) pre.textContent = "";
          jobState.streamCtrl = streamSse(
            "/api/v1/jobs/" + encodeURIComponent(jobId) + "/stream?max_wait=180",
            {
              onEvent: function (ev, payload) {
                if (!dlg.open || jobState.jobId !== jobId) return;
                if (ev === "log" && payload && payload.line != null && pre) {
                  pre.textContent += payload.line + "\n";
                  pre.scrollTop = pre.scrollHeight;
                } else if (ev === "done" && payload) {
                  apiFetch("/api/v1/jobs/" + encodeURIComponent(jobId)).then(function (jd) {
                    if (jd.job) renderJobMeta(jd.job);
                    loadJobsPage();
                  }).catch(function () {});
                }
              },
              onDone: function () {
                stopJobStream();
              },
              onError: function (err) {
                if (pre) pre.textContent += "\n[stream error] " + err.message + "\n";
                stopJobStream();
              }
            }
          );
        } else {
          if (pre) {
            pre.textContent = d.logs || "(no job log output recorded)";
            pre.scrollTop = pre.scrollHeight;
          }
        }
      })
      .catch(function (err) {
        if (pre) pre.textContent = "Failed to load job log: " + err.message;
      });
  }

  function openMatrixModal(tag) {
    var dlg = document.getElementById("matrix-dialog");
    var pill = document.getElementById("matrix-tag-pill");
    var tbody = document.getElementById("matrix-tbody");
    if (!dlg || !tbody) return;
    if (pill) pill.textContent = tag;
    tbody.textContent = "";
    var loadTr = document.createElement("tr");
    var loadTd = el("td", "lane-meta", "Loading routing matrix...");
    loadTd.colSpan = 4;
    loadTr.appendChild(loadTd);
    tbody.appendChild(loadTr);
    dlg.showModal();

    apiFetch("/api/v1/lanes?tag=" + encodeURIComponent(tag))
      .then(function (d) {
        tbody.textContent = "";
        var rows = Array.isArray(d.services) ? d.services : [];
        if (!rows.length) {
          var emptyTr = document.createElement("tr");
          var emptyTd = el("td", "lane-meta", "No configured backend services.");
          emptyTd.colSpan = 4;
          emptyTr.appendChild(emptyTd);
          tbody.appendChild(emptyTr);
          return;
        }
        rows.forEach(function (s) {
          var tr = document.createElement("tr");
          tr.appendChild(el("td", "", s.service || "-"));
          var hitTd = document.createElement("td");
          var isHit = !!(s.in_lane && !s.sleeping);
          hitTd.appendChild(
            el("span", isHit ? "badge ok" : "badge", isHit ? "LANE HIT (" + tag + ")" : "BASELINE FALLBACK")
          );
          tr.appendChild(hitTd);
          tr.appendChild(el("td", "", (s.branch || "-") + (s.http_port ? " :" + s.http_port : "")));
          var stTd = document.createElement("td");
          stTd.appendChild(el("span", s.sleeping ? "badge warn" : "badge", s.sleeping ? "sleeping" : (s.container_status || "-")));
          tr.appendChild(stTd);
          tbody.appendChild(tr);
        });
      })
      .catch(function (err) {
        tbody.textContent = "";
        var errTr = document.createElement("tr");
        var errTd = el("td", "lane-meta", "Failed: " + err.message);
        errTd.colSpan = 4;
        errTr.appendChild(errTd);
        tbody.appendChild(errTr);
      });
  }

  function renderXxlChips() {
    var box = document.getElementById("xxl-handlers-list");
    var inp = document.getElementById("xxl-handler-input");
    var q = String((document.getElementById("xxl-search-input") || {}).value || "").trim().toLowerCase();
    if (!box) return;
    box.textContent = "";
    var list = (xxlState.handlers || []).filter(function (h) {
      if (!q) return true;
      return (
        String(h.handler || "").toLowerCase().indexOf(q) >= 0 ||
        String(h.class_name || "").toLowerCase().indexOf(q) >= 0 ||
        String(h.method || "").toLowerCase().indexOf(q) >= 0
      );
    });
    if (!list.length) {
      box.appendChild(el("div", "lane-meta", "No matching @XxlJob handlers."));
      return;
    }
    var cur = inp ? inp.value.trim() : "";
    list.forEach(function (h) {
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
    runs.slice(0, 10).forEach(function (r) {
      var chip = el("button", "chip" + (Number(r.run_id) === xxlState.runId ? " active" : ""), "");
      chip.type = "button";
      chip.appendChild(el("span", "", "#" + r.run_id + " · " + (r.handler || "")));
      var stCls = r.status === "succeeded" ? "badge ok" : r.status === "running" ? "badge warn" : "badge err";
      chip.appendChild(el("span", stCls, r.status || "-"));
      chip.addEventListener("click", function () {
        stopXxlPoll();
        xxlState.runId = Number(r.run_id || 0);
        var inp = document.getElementById("xxl-handler-input");
        var pInp = document.getElementById("xxl-params-input");
        if (inp && r.handler) inp.value = r.handler;
        if (pInp && r.params != null) pInp.value = r.params;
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
        xxlState.handlers = Array.isArray(d.handlers) ? d.handlers : [];
        if (inp && !inp.value && xxlState.handlers.length) {
          inp.value = xxlState.handlers[0].handler || "";
        }
        renderXxlChips();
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
          pre.scrollTop = pre.scrollHeight;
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
    xxlState.handlers = [];
    var pill = document.getElementById("xxl-target-pill");
    if (pill) pill.textContent = service + " · " + tag;
    var inp = document.getElementById("xxl-handler-input");
    if (inp) inp.value = "";
    var srch = document.getElementById("xxl-search-input");
    if (srch) srch.value = "";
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

  function appendMeter(card, pct) {
    var track = el("div", "meter-track");
    var fill = el("div", meterClass(pct));
    fill.style.width = Math.max(2, Math.min(100, Math.round(pct))) + "%";
    track.appendChild(fill);
    card.appendChild(track);
  }

  function renderOverview(statusData) {
    var container = document.getElementById("overview-cards");
    if (!container) return;
    container.textContent = "";
    var nodes = Array.isArray(statusData.nodes) ? statusData.nodes : [];
    var sum = statusData.overview_summary || {};
    var lanes = Array.isArray(statusData.lanes) ? statusData.lanes : [];
    var bes = Array.isArray(statusData.backend) ? statusData.backend : [];

    var availSum = 0;
    var totMemSum = 0;
    var diskUsed = 0;
    var diskTot = 0;
    var cpuCores = 0;
    var loadMax = 0;
    nodes.forEach(function (n) {
      if (!n.healthy) return;
      availSum += Number(n.mem_available_mb || 0);
      totMemSum += Number(n.mem_total_mb || 0);
      diskUsed += Number(n.disk_used_gb || 0);
      diskTot += Number(n.disk_total_gb || 0);
      cpuCores += Number(n.cpu_cores || 0);
      loadMax = Math.max(loadMax, Number(n.load1 || 0));
    });

    // 1. Active Lanes
    var c1 = el("div", "stat-card");
    c1.appendChild(el("div", "stat-label", "Active Lanes"));
    c1.appendChild(el("div", "stat-value", String(lanes.length)));
    c1.appendChild(
      el(
        "div",
        "stat-sub",
        "Up " + (sum.running_backends != null ? sum.running_backends : bes.length) +
          " · Sleep " + (sum.sleeping_backends || 0) +
          (sum.abnormal_backends ? " · Err " + sum.abnormal_backends : "")
      )
    );
    container.appendChild(c1);

    // 2. Cluster Memory
    var c2 = el("div", "stat-card");
    c2.appendChild(el("div", "stat-label", "Cluster Free Memory"));
    c2.appendChild(el("div", "stat-value", Math.round(availSum) + " MB"));
    if (totMemSum > 0) {
      var usedMem = Math.max(0, totMemSum - availSum);
      var memPct = Math.round((usedMem * 100) / totMemSum);
      appendMeter(c2, memPct);
      c2.appendChild(el("div", "stat-sub", usedMem + " / " + totMemSum + " MB used (" + memPct + "%) · floor " + (statusData.min_free_mem_mb || 0) + " MB"));
    } else {
      c2.appendChild(el("div", "stat-sub", nodes.length + " node(s) · floor " + (statusData.min_free_mem_mb || 0) + " MB"));
    }
    container.appendChild(c2);

    // 3. Disk & CPU
    var c3 = el("div", "stat-card");
    c3.appendChild(el("div", "stat-label", "Host Storage & CPU"));
    if (diskTot > 0) {
      var dPct = Math.round((diskUsed * 100) / diskTot);
      c3.appendChild(el("div", "stat-value", diskUsed.toFixed(1) + " / " + diskTot.toFixed(0) + " GB"));
      appendMeter(c3, dPct);
      c3.appendChild(el("div", "stat-sub", dPct + "% used · " + cpuCores + " cores · load " + loadMax.toFixed(2)));
    } else {
      c3.appendChild(el("div", "stat-value", cpuCores ? cpuCores + " cores" : String(nodes.length) + " nodes"));
      c3.appendChild(el("div", "stat-sub", "load1=" + loadMax.toFixed(2)));
    }
    container.appendChild(c3);

    // 4. 24h Deploys
    var d24 = sum.deploy_stats_24h || {};
    var c4 = el("div", "stat-card");
    c4.appendChild(el("div", "stat-label", "24h Deployments"));
    c4.appendChild(el("div", "stat-value", String(d24.total || 0)));
    c4.appendChild(
      el(
        "div",
        "stat-sub",
        "Success " + (d24.success_rate != null ? d24.success_rate : 100) + "% · active=" + ((sum.active_jobs || 0) + (sum.queued_jobs || 0))
      )
    );
    container.appendChild(c4);

    // 5. Instances & TTL
    var c5 = el("div", "stat-card");
    c5.appendChild(el("div", "stat-label", "Backend & Default TTL"));
    c5.appendChild(el("div", "stat-value", bes.length + " · " + (statusData.ttl_days || 3) + "d"));
    c5.appendChild(el("div", "stat-sub", "Frontend " + ((statusData.frontend || []).length) + " · nodes " + nodes.length));
    container.appendChild(c5);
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
      var urlRow = el("div", "lane-url-row");
      var urlLink = el("a", "lane-link", href);
      urlLink.href = href;
      urlLink.target = "_blank";
      urlLink.rel = "noopener";
      var cpBtn = el("button", "btn sm", "Copy");
      cpBtn.type = "button";
      cpBtn.addEventListener("click", function () { copyText(href, "Lane URL"); });
      urlRow.appendChild(urlLink);
      urlRow.appendChild(cpBtn);
      card.appendChild(urlRow);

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
      var matrixBtn = el("button", "btn sm", "Matrix");
      matrixBtn.type = "button";
      matrixBtn.addEventListener("click", function () { openMatrixModal(ln.tag); });

      var smokeBtn = el("button", "btn sm", "Smoke");
      smokeBtn.type = "button";
      smokeBtn.addEventListener("click", function () { openSmokeModal(ln.tag); });

      var sleepBtn = el("button", "btn sm", ln.sleeping_count > 0 && ln.running_count === 0 ? "Wake All" : "Sleep All");
      sleepBtn.type = "button";
      sleepBtn.addEventListener("click", function () {
        var act = ln.sleeping_count > 0 && ln.running_count === 0 ? "wake" : "sleep";
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag) + "/" + act, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        })
          .then(function () {
            showToast("Lane " + ln.tag + ": " + act + " done", "ok");
            loadAll();
          })
          .catch(function (err) { showBanner(act + " failed: " + err.message); });
      });

      var renewBtn = el("button", "btn sm", "Renew +3d");
      renewBtn.type = "button";
      renewBtn.addEventListener("click", function () {
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag) + "/renew", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ days: 3 })
        })
          .then(function () {
            showToast("Renewed " + ln.tag + " +3d", "ok");
            loadAll();
          })
          .catch(function (err) { showBanner("Renew failed: " + err.message); });
      });

      var tdBtn = el("button", "btn sm danger", "Teardown");
      tdBtn.type = "button";
      tdBtn.addEventListener("click", function () {
        if (!window.confirm("Teardown all containers in lane " + ln.tag + "?")) return;
        apiFetch("/api/v1/lanes/" + encodeURIComponent(ln.tag), { method: "DELETE" })
          .then(function () {
            showToast("Torndown lane " + ln.tag, "ok");
            loadAll();
          })
          .catch(function (err) { showBanner("Teardown failed: " + err.message); });
      });

      actions.appendChild(matrixBtn);
      actions.appendChild(smokeBtn);
      actions.appendChild(sleepBtn);
      actions.appendChild(renewBtn);
      actions.appendChild(tdBtn);
      card.appendChild(actions);
      grid.appendChild(card);
    });
  }

  function renderBackends(list, xmxDefaults, overrideCounts) {
    var tbody = document.getElementById("backend-tbody");
    var countEl = document.getElementById("backend-count");
    var q = String((document.getElementById("backend-search") || {}).value || "").trim().toLowerCase();
    var stFilter = String((document.getElementById("backend-status-filter") || {}).value || "");

    var filtered = (list || []).filter(function (b) {
      var stLow = String(b.container_status || "").toLowerCase();
      var state = b.sleeping ? "sleeping" : stLow.indexOf("up") === 0 ? "up" : "abnormal";
      if (stFilter && state !== stFilter) return false;
      if (q) {
        var hay = (b.service + " " + b.tag + " " + b.branch + " " + (b.operator || "")).toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      return true;
    });

    if (countEl) countEl.textContent = filtered.length === list.length ? String(list.length) : filtered.length + "/" + list.length;
    if (!tbody) return;
    tbody.textContent = "";
    if (!filtered.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No backend instances match current filter.");
      emptyTd.colSpan = 7;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }

    filtered.forEach(function (b) {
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
      var ovCnt = Number((overrideCounts && overrideCounts[b.service + ":" + b.tag]) || 0);
      if (ovCnt > 0) {
        xmxTd.appendChild(document.createTextNode(" "));
        xmxTd.appendChild(el("span", "badge cfg", "Cfg " + ovCnt));
      }
      tr.appendChild(xmxTd);

      tr.appendChild(el("td", "", (b.branch || "-") + " (" + (b.commit || "-") + ")"));
      tr.appendChild(el("td", "tabular", b.expires_at || "-"));

      var actTd = el("td", "row-actions");
      var logsBtn = el("button", "btn sm", "Logs");
      logsBtn.type = "button";
      logsBtn.addEventListener("click", function () { openLogsModal(b.service, b.tag); });

      var cfgBtn = el("button", "btn sm", ovCnt > 0 ? "Config (" + ovCnt + ")" : "Config");
      cfgBtn.type = "button";
      cfgBtn.addEventListener("click", function () { openConfigModal(b.service, b.tag); });

      var moreBtn = el("button", "btn sm", "More");
      moreBtn.type = "button";
      moreBtn.setAttribute("aria-label", "More actions for " + b.service + " " + b.tag);
      moreBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        openRowActionPopover(moreBtn, b);
      });

      actTd.appendChild(logsBtn);
      actTd.appendChild(cfgBtn);
      actTd.appendChild(moreBtn);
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
      tr.appendChild(el("td", "tabular", f.expires_at || "-"));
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
    var baseWrap = document.getElementById("config-baseline-wrap");
    if (baseWrap) baseWrap.hidden = true;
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

  function loadConfigBaseline() {
    if (!configState.service || !configState.tag) return;
    var baseWrap = document.getElementById("config-baseline-wrap");
    var basePre = document.getElementById("config-baseline-pre");
    if (baseWrap) baseWrap.hidden = false;
    if (basePre) basePre.textContent = "Fetching upstream baseline...";
    apiFetch("/api/v1/config/" + encodeURIComponent(configState.service) + "/" + encodeURIComponent(configState.tag) + "?include_baseline=1")
      .then(function (d) {
        if (!basePre) return;
        if (d.baseline_yaml) basePre.textContent = d.baseline_yaml;
        else basePre.textContent = d.baseline_error || "(empty upstream config)";
      })
      .catch(function (err) {
        if (basePre) basePre.textContent = "Failed: " + err.message;
      });
  }

  function saveConfigOverrides(triggerRefresh) {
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
        if (pre) pre.textContent = JSON.stringify(d.overrides || {}, null, 2);
        var msg = "Saved overrides (" + Object.keys(d.overrides || {}).length + " key(s)).";
        if (!triggerRefresh) {
          if (metaBox) {
            metaBox.hidden = false;
            metaBox.textContent = msg + " Restart or refresh actuator to apply.";
          }
          showToast(msg, "ok");
          loadAll();
          return;
        }
        return apiFetch(
          "/api/v1/config/" + encodeURIComponent(configState.service) + "/" + encodeURIComponent(configState.tag) + "/refresh",
          { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) }
        ).then(function (rr) {
          var suffix = rr.refreshed ? " Actuator refreshed (HTTP " + (rr.http_status || 200) + ")." : " Refresh skipped: " + (rr.detail || "-");
          if (metaBox) {
            metaBox.hidden = false;
            metaBox.textContent = msg + suffix;
          }
          showToast(msg + suffix, rr.refreshed ? "ok" : "warn");
          loadAll();
        });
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
        showToast("Cleared overrides", "ok");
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
            var chip = el("button", "chip", m.msg_id || "#" + (idx + 1));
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
        showToast("Replayed MQ message to " + tag, "ok");
      })
      .catch(function (err) {
        if (pre) pre.textContent = "Replay failed: " + err.message;
      });
  }

  function populateSelectOptions(selectEl, values, placeholder) {
    if (!selectEl) return;
    var cur = selectEl.value;
    selectEl.textContent = "";
    var first = document.createElement("option");
    first.value = "";
    first.textContent = placeholder;
    selectEl.appendChild(first);
    (values || []).forEach(function (v) {
      var o = document.createElement("option");
      o.value = v;
      o.textContent = v;
      selectEl.appendChild(o);
    });
    if (cur && (values || []).indexOf(cur) >= 0) selectEl.value = cur;
  }

  function renderPaginationBar(containerId, meta, onPageChange) {
    var box = document.getElementById(containerId);
    if (!box) return;
    box.textContent = "";
    if (!meta) return;
    var summary = "Page " + meta.page + " / " + meta.total_pages + " · showing " + meta.filtered_total + " (total " + meta.total + ")";
    box.appendChild(el("span", "tabular", summary));
    var btns = el("div", "row-actions");
    var prevBtn = el("button", "btn sm", "Prev");
    prevBtn.type = "button";
    prevBtn.disabled = meta.page <= 1;
    prevBtn.addEventListener("click", function () { onPageChange(meta.page - 1); });
    var nextBtn = el("button", "btn sm", "Next");
    nextBtn.type = "button";
    nextBtn.disabled = meta.page >= meta.total_pages;
    nextBtn.addEventListener("click", function () { onPageChange(meta.page + 1); });
    btns.appendChild(prevBtn);
    btns.appendChild(nextBtn);
    box.appendChild(btns);
  }

  function renderJobs(jobs, pgMeta) {
    var tbody = document.getElementById("jobs-tbody");
    var countEl = document.getElementById("jobs-count");
    if (countEl) countEl.textContent = pgMeta ? String(pgMeta.total || jobs.length) : String(jobs.length);
    if (pgMeta && Array.isArray(pgMeta.operators)) {
      populateSelectOptions(document.getElementById("jobs-operator-filter"), pgMeta.operators, "All Operators");
    }
    renderPaginationBar("jobs-pagination", pgMeta, function (p) {
      jobsPager.page = p;
      loadJobsPage();
    });
    if (!tbody) return;
    tbody.textContent = "";
    if (!jobs.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No matching deployment jobs.");
      emptyTd.colSpan = 7;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }
    jobs.forEach(function (j) {
      var tr = document.createElement("tr");
      var idTd = document.createElement("td");
      var logLinkBtn = el("button", "btn sm", j.job_id || "-");
      logLinkBtn.type = "button";
      logLinkBtn.title = "View live/stored build log";
      logLinkBtn.addEventListener("click", function () { openJobModal(j.job_id); });
      idTd.appendChild(logLinkBtn);
      tr.appendChild(idTd);
      tr.appendChild(el("td", "", (j.kind || "-") + " " + (j.service || "-")));
      tr.appendChild(el("td", "", (j.tag || "-") + " / " + (j.branch || "-")));
      var stTd = document.createElement("td");
      var stCls = j.status === "succeeded" ? "badge ok" : j.status === "failed" || j.status === "cancelled" ? "badge err" : "badge warn";
      stTd.appendChild(el("span", stCls, (j.status || "-") + (j.stage ? " (" + j.stage + ")" : "")));
      tr.appendChild(stTd);
      tr.appendChild(el("td", "", j.operator || "-"));
      tr.appendChild(el("td", "tabular", j.updated_at || "-"));

      var actTd = el("td", "row-actions");
      var logBtn = el("button", "btn sm", "Log");
      logBtn.type = "button";
      logBtn.addEventListener("click", function () { openJobModal(j.job_id); });
      actTd.appendChild(logBtn);

      if (j.status === "queued") {
        var cancelBtn = el("button", "btn sm danger", "Cancel");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", function () {
          apiFetch("/api/v1/jobs/" + encodeURIComponent(j.job_id) + "/cancel", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          })
            .then(function () {
              showToast("Cancelled " + j.job_id, "ok");
              loadAll();
            })
            .catch(function (err) { showBanner("Cancel failed: " + err.message); });
        });
        actTd.appendChild(cancelBtn);
      } else if (j.status !== "running") {
        var retryBtn = el("button", "btn sm", "Retry");
        retryBtn.type = "button";
        retryBtn.addEventListener("click", function () {
          apiFetch("/api/v1/jobs/" + encodeURIComponent(j.job_id) + "/retry", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({})
          })
            .then(function (res) {
              var nj = (res && res.job) || {};
              showToast("Retried as " + (nj.job_id || "new job"), "ok");
              loadAll();
            })
            .catch(function (err) { showBanner("Retry failed: " + err.message); });
        });
        actTd.appendChild(retryBtn);
      }
      tr.appendChild(actTd);

      tbody.appendChild(tr);
    });
  }

  function renderAudit(items, pgMeta) {
    var tbody = document.getElementById("audit-tbody");
    var countEl = document.getElementById("audit-count");
    if (countEl) countEl.textContent = pgMeta ? String(pgMeta.total || items.length) : String(items.length);
    if (pgMeta) {
      if (Array.isArray(pgMeta.actions)) populateSelectOptions(document.getElementById("audit-action-filter"), pgMeta.actions, "All Actions");
      if (Array.isArray(pgMeta.operators)) populateSelectOptions(document.getElementById("audit-operator-filter"), pgMeta.operators, "All Operators");
    }
    renderPaginationBar("audit-pagination", pgMeta, function (p) {
      auditPager.page = p;
      loadAuditPage();
    });
    if (!tbody) return;
    tbody.textContent = "";
    if (!items.length) {
      var emptyTr = document.createElement("tr");
      var emptyTd = el("td", "lane-meta", "No matching audit records.");
      emptyTd.colSpan = 6;
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
      return;
    }
    items.forEach(function (a) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "tabular", a.ts || "-"));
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

  function loadJobsPage() {
    var qUrl =
      "/api/v1/jobs?page=" +
      jobsPager.page +
      "&page_size=" +
      jobsPager.pageSize +
      (jobsPager.q ? "&q=" + encodeURIComponent(jobsPager.q) : "") +
      (jobsPager.status ? "&status=" + encodeURIComponent(jobsPager.status) : "") +
      (jobsPager.operator ? "&operator=" + encodeURIComponent(jobsPager.operator) : "");
    return apiFetch(qUrl).then(function (jres) {
      renderJobs((jres && jres.jobs) || [], (jres && jres.pagination) || null);
    });
  }

  function loadAuditPage() {
    var aUrl =
      "/api/v1/audit?page=" +
      auditPager.page +
      "&page_size=" +
      auditPager.pageSize +
      (auditPager.q ? "&q=" + encodeURIComponent(auditPager.q) : "") +
      (auditPager.action ? "&action=" + encodeURIComponent(auditPager.action) : "") +
      (auditPager.operator ? "&operator=" + encodeURIComponent(auditPager.operator) : "");
    return apiFetch(aUrl).then(function (aud) {
      renderAudit((aud && aud.items) || [], (aud && aud.pagination) || null);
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
      loadJobsPage(),
      loadAuditPage(),
      apiFetch("/api/v1/plugins").catch(function () { return null; })
    ])
      .then(function (res) {
        var st = res[0];
        var plugs = res[3];
        lastStatusData = st;
        configuredServices.backend = Array.isArray(st.configured_backend_services) ? st.configured_backend_services : [];
        configuredServices.frontend = Array.isArray(st.configured_frontend_services) ? st.configured_frontend_services : [];
        var opPill = document.getElementById("operator-pill");
        if (opPill) opPill.textContent = st.operator || "authenticated";
        var mqBtn = document.getElementById("open-mq-btn");
        if (mqBtn && plugs && Array.isArray(plugs.plugins)) {
          var hasMq = plugs.plugins.some(function (p) { return p.plugin_id === "rocketmq" && (p.enabled === true || p.enabled === "true"); });
          mqBtn.hidden = !hasMq;
        }
        renderOverview(st);
        renderLanes(st.lanes || []);
        renderBackends(st.backend || [], st.service_default_xmx || {}, st.override_counts || {});
        renderFrontends(st.frontend || []);
      })
      .catch(function (err) {
        if (!getToken() && String(err.message || "").indexOf("401") >= 0) {
          showBanner("Sign in via SSO or enter an API token above to inspect live lanes and instances.");
        } else {
          showBanner("API error: " + err.message);
        }
      });
  }

  function debounce(fn, delayMs) {
    var timer = null;
    return function () {
      var args = arguments;
      if (timer) clearTimeout(timer);
      timer = setTimeout(function () {
        timer = null;
        fn.apply(null, args);
      }, delayMs);
    };
  }

  document.addEventListener("DOMContentLoaded", function () {
    absorbQueryToken();
    setupDialogLightDismissPolyfill();

    document.addEventListener("click", function (ev) {
      var pop = document.getElementById("row-action-popover");
      if (pop && pop.getAttribute("data-open") === "true" && !pop.contains(ev.target)) {
        closeRowPopover();
      }
    });

    var tokenInput = document.getElementById("token-input");
    if (tokenInput) tokenInput.value = getToken();
    document.getElementById("save-token-btn")?.addEventListener("click", function () {
      setToken(tokenInput ? tokenInput.value.trim() : "");
      loadAll();
    });
    document.getElementById("refresh-btn")?.addEventListener("click", loadAll);

    var rerenderBe = function () {
      if (lastStatusData) renderBackends(lastStatusData.backend || [], lastStatusData.service_default_xmx || {}, lastStatusData.override_counts || {});
    };
    document.getElementById("backend-search")?.addEventListener("input", rerenderBe);
    document.getElementById("backend-status-filter")?.addEventListener("change", rerenderBe);

    document.getElementById("jobs-search")?.addEventListener("input", debounce(function (ev) {
      jobsPager.q = String(ev.target.value || "").trim();
      jobsPager.page = 1;
      loadJobsPage().catch(function () {});
    }, 220));
    document.getElementById("jobs-status-filter")?.addEventListener("change", function (ev) {
      jobsPager.status = String(ev.target.value || "");
      jobsPager.page = 1;
      loadJobsPage().catch(function () {});
    });
    document.getElementById("jobs-operator-filter")?.addEventListener("change", function (ev) {
      jobsPager.operator = String(ev.target.value || "");
      jobsPager.page = 1;
      loadJobsPage().catch(function () {});
    });
    document.getElementById("jobs-page-size")?.addEventListener("change", function (ev) {
      jobsPager.pageSize = Number(ev.target.value || 10);
      jobsPager.page = 1;
      loadJobsPage().catch(function () {});
    });

    document.getElementById("audit-search")?.addEventListener("input", debounce(function (ev) {
      auditPager.q = String(ev.target.value || "").trim();
      auditPager.page = 1;
      loadAuditPage().catch(function () {});
    }, 220));
    document.getElementById("audit-action-filter")?.addEventListener("change", function (ev) {
      auditPager.action = String(ev.target.value || "");
      auditPager.page = 1;
      loadAuditPage().catch(function () {});
    });
    document.getElementById("audit-operator-filter")?.addEventListener("change", function (ev) {
      auditPager.operator = String(ev.target.value || "");
      auditPager.page = 1;
      loadAuditPage().catch(function () {});
    });
    document.getElementById("audit-page-size")?.addEventListener("change", function (ev) {
      auditPager.pageSize = Number(ev.target.value || 10);
      auditPager.page = 1;
      loadAuditPage().catch(function () {});
    });

    document.getElementById("open-deploy-btn")?.addEventListener("click", function () { openDeployModal(null); });
    document.getElementById("deploy-close-btn")?.addEventListener("click", function () { document.getElementById("deploy-dialog")?.close(); });
    document.getElementById("deploy-kind")?.addEventListener("change", function () { populateDeployServices(""); });
    document.getElementById("deploy-submit-btn")?.addEventListener("click", submitDeployModal);

    document.getElementById("open-tokens-btn")?.addEventListener("click", openTokensModal);
    document.getElementById("tokens-close-btn")?.addEventListener("click", function () { document.getElementById("tokens-dialog")?.close(); });
    document.getElementById("tok-issue-btn")?.addEventListener("click", issuePersonalToken);

    var logsDlg = document.getElementById("logs-dialog");
    logsDlg?.addEventListener("close", stopLogsStream);
    document.getElementById("logs-close-btn")?.addEventListener("click", function () { logsDlg?.close(); });
    document.getElementById("logs-fetch-btn")?.addEventListener("click", fetchDialogLogs);
    document.getElementById("logs-level")?.addEventListener("change", fetchDialogLogs);
    document.getElementById("logs-stream-btn")?.addEventListener("click", toggleLogsStream);
    document.getElementById("logs-summary-btn")?.addEventListener("click", fetchDialogLogSummary);
    document.getElementById("logs-copy-btn")?.addEventListener("click", function () {
      copyText((document.getElementById("logs-pre") || {}).textContent || "", "Service log");
    });

    var jobDlg = document.getElementById("job-dialog");
    jobDlg?.addEventListener("close", stopJobStream);
    document.getElementById("job-close-btn")?.addEventListener("click", function () { jobDlg?.close(); });
    document.getElementById("job-copy-btn")?.addEventListener("click", function () {
      copyText((document.getElementById("job-log-pre") || {}).textContent || "", "Build log");
    });
    document.getElementById("job-retry-btn")?.addEventListener("click", function () {
      if (!jobState.jobId) return;
      apiFetch("/api/v1/jobs/" + encodeURIComponent(jobState.jobId) + "/retry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      })
        .then(function (res) {
          var nj = (res && res.job) || {};
          showToast("Retried as " + (nj.job_id || "new job"), "ok");
          loadAll();
          if (nj.job_id) openJobModal(nj.job_id);
        })
        .catch(function (err) { showBanner("Retry failed: " + err.message); });
    });
    document.getElementById("job-cancel-btn")?.addEventListener("click", function () {
      if (!jobState.jobId) return;
      apiFetch("/api/v1/jobs/" + encodeURIComponent(jobState.jobId) + "/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      })
        .then(function () {
          showToast("Cancelled " + jobState.jobId, "ok");
          loadAll();
          openJobModal(jobState.jobId);
        })
        .catch(function (err) { showBanner("Cancel failed: " + err.message); });
    });

    document.getElementById("matrix-close-btn")?.addEventListener("click", function () {
      document.getElementById("matrix-dialog")?.close();
    });

    var xxlDlg = document.getElementById("xxl-dialog");
    xxlDlg?.addEventListener("close", stopXxlPoll);
    document.getElementById("xxl-close-btn")?.addEventListener("click", function () { xxlDlg?.close(); });
    document.getElementById("xxl-refresh-btn")?.addEventListener("click", loadXxlHandlers);
    document.getElementById("xxl-search-input")?.addEventListener("input", renderXxlChips);
    document.getElementById("xxl-copy-btn")?.addEventListener("click", function () {
      copyText((document.getElementById("xxl-log-pre") || {}).textContent || "", "XXL-JOB log");
    });
    document.getElementById("xxl-trigger-btn")?.addEventListener("click", function () {
      stopXxlPoll();
      var handlerVal = String((document.getElementById("xxl-handler-input") || {}).value || "").trim();
      var paramsVal = String((document.getElementById("xxl-params-input") || {}).value || "");
      var blockStrategy = String((document.getElementById("xxl-block-strategy") || {}).value || "SERIAL_EXECUTION");
      var timeoutSec = Number((document.getElementById("xxl-timeout-input") || {}).value || 0);
      var shardIdx = Number((document.getElementById("xxl-shard-index") || {}).value || 0);
      var shardTot = Number((document.getElementById("xxl-shard-total") || {}).value || 1);
      var pre = document.getElementById("xxl-log-pre");
      var pill = document.getElementById("xxl-run-pill");
      if (pill) {
        pill.className = "badge warn";
        pill.textContent = "triggering";
      }
      apiFetch("/api/v1/xxl/" + encodeURIComponent(xxlState.service) + "/" + encodeURIComponent(xxlState.tag) + "/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          handler: handlerVal,
          params: paramsVal,
          block_strategy: blockStrategy,
          timeout: timeoutSec,
          broadcast_index: shardIdx,
          broadcast_total: shardTot
        })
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
    document.getElementById("config-load-baseline-btn")?.addEventListener("click", loadConfigBaseline);
    document.getElementById("config-save-btn")?.addEventListener("click", function () { saveConfigOverrides(false); });
    document.getElementById("config-save-refresh-btn")?.addEventListener("click", function () { saveConfigOverrides(true); });
    document.getElementById("config-clear-btn")?.addEventListener("click", clearConfigOverrides);

    document.getElementById("open-mq-btn")?.addEventListener("click", openMqModal);
    document.getElementById("mq-close-btn")?.addEventListener("click", function () { document.getElementById("mq-dialog")?.close(); });
    document.getElementById("mq-query-btn")?.addEventListener("click", queryMqMessages);
    document.getElementById("mq-replay-btn")?.addEventListener("click", replayMqMessage);

    loadAll();
  });
})();
