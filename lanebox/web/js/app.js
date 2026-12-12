(function () {
  "use strict";

  var TOKEN_KEY = "lanebox_api_token_v1";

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

  function renderOverview(statusData) {
    var container = document.getElementById("overview-cards");
    if (!container) return;
    container.textContent = "";
    var cards = [
      { label: "Active Lanes", value: String((statusData.lanes || []).length) },
      { label: "Backend Instances", value: String((statusData.backend || []).length) },
      { label: "Min Free Mem", value: String(statusData.min_free_mem_mb || 0) + " MB" },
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

      card.appendChild(el("div", "lane-meta", "Operators: " + ((ln.operators || []).join(", ") || "-")));
      card.appendChild(el("div", "lane-meta", "Earliest TTL: " + (ln.earliest_expires_at || "-")));

      var actions = el("div", "lane-actions");
      var sleepBtn = el("button", "btn", ln.sleeping_count > 0 && ln.running_count === 0 ? "Wake All" : "Sleep All");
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
      var renewBtn = el("button", "btn", "Renew +3d");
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
      actions.appendChild(sleepBtn);
      actions.appendChild(renewBtn);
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
      emptyTd.colSpan = 6;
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
      tr.appendChild(el("td", "", b.sleeping ? "sleeping" : (b.container_status || "-")));
      tr.appendChild(el("td", "", b.jvm_xmx || (xmxDefaults && xmxDefaults[b.service]) || "1024m"));
      tr.appendChild(el("td", "", (b.branch || "-") + " (" + (b.commit || "-") + ")"));
      tr.appendChild(el("td", "", b.expires_at || "-"));
      tbody.appendChild(tr);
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
      emptyTd.colSpan = 6;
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
      tr.appendChild(el("td", "", (j.status || "-") + (j.stage ? " (" + j.stage + ")" : "")));
      tr.appendChild(el("td", "", j.operator || "-"));
      tr.appendChild(el("td", "", j.updated_at || "-"));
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
      tr.appendChild(el("td", "", a.action || "-"));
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
        var proj = document.getElementById("project-pill");
        var hdr = document.getElementById("header-pill");
        if (proj) proj.textContent = h.project + " · " + h.base_domain;
        if (hdr) hdr.textContent = h.lane_header || "X-Lane-Tag";
      })
      .catch(function (err) {
        showBanner("Health check failed: " + err.message);
      });

    if (!getToken()) {
      showBanner("Enter an API token above to inspect live lanes, backend instances, and audit logs.");
      return;
    }

    Promise.all([
      apiFetch("/api/v1/status"),
      apiFetch("/api/v1/jobs"),
      apiFetch("/api/v1/audit?limit=25")
    ])
      .then(function (res) {
        var st = res[0];
        var jres = res[1];
        var aud = res[2];
        var opPill = document.getElementById("operator-pill");
        if (opPill) opPill.textContent = st.operator || "authenticated";
        renderOverview(st);
        renderLanes(st.lanes || []);
        renderBackends(st.backend || [], st.service_default_xmx || {});
        renderJobs((jres && jres.jobs) || []);
        renderAudit((aud && aud.items) || []);
      })
      .catch(function (err) {
        showBanner("API error: " + err.message);
      });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var tokenInput = document.getElementById("token-input");
    if (tokenInput) tokenInput.value = getToken();
    document.getElementById("save-token-btn")?.addEventListener("click", function () {
      setToken(tokenInput ? tokenInput.value.trim() : "");
      loadAll();
    });
    document.getElementById("refresh-btn")?.addEventListener("click", loadAll);
    loadAll();
  });
})();
