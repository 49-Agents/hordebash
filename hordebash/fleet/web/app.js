(function () {
  "use strict";

  var POLL_MS = 5000;
  var ERROR_BACKOFF_MS = 60000;
  var STALE_AFTER_MS = 15000;

  var CLIENT_LABELS = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "gemini": "Gemini",
    "deepseek": "deep (local)"
  };

  var PROVIDER_LABELS = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "gemini": "Gemini · agy",
    "deepseek": "deepseek"
  };

  var WORKFLOW_LABELS = {
    "waiting_for_release": "waiting for release",
    "planning": "planning",
    "working": "working",
    "question_pending": "question pending",
    "reviewing": "reviewing",
    "in_review": "in review",
    "approved": "approved",
    "rotating": "rotating",
    "continued": "continued",
    "waiting_for_usage": "waiting for usage",
    "disconnected": "disconnected",
    "idle": "idle"
  };

  var WORKFLOW_TONES = {
    "working": "live",
    "planning": "live",
    "reviewing": "live",
    "continued": "live",
    "in_review": "reported",
    "waiting_for_release": "reported",
    "question_pending": "reported",
    "approved": "reported",
    "rotating": "limited",
    "waiting_for_usage": "limited",
    "disconnected": "limited",
    "idle": "idle"
  };

  var SAMPLE_SOURCE_LABELS = {
    "app_server": "app server",
    "client_event": "client event",
    "readiness": "readiness",
    "none": "no windows"
  };

  var BENCH_REASON_LABELS = {
    "usage_limit": "usage limit",
    "auth_required": "auth required"
  };

  var state = {
    snapshot: null,
    lastFreshGeneration: null,
    lastFreshAtMs: 0,
    isStale: false,
    lastError: false,
    frozenCounts: null,
    selectedSessionByRun: {},
    pollTimerId: null,
    staleTimerId: null,
    inFlight: false
  };

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function mapLabel(table, value) {
    if (typeof value === "string" && Object.prototype.hasOwnProperty.call(table, value)) {
      return table[value];
    }
    return "unknown";
  }

  function formatUtcTime(iso) {
    if (!iso || typeof iso !== "string") {
      return "—";
    }
    var ms = Date.parse(iso);
    if (Number.isNaN(ms)) {
      return "—";
    }
    var d = new Date(ms);
    var hh = String(d.getUTCHours()).padStart(2, "0");
    var mm = String(d.getUTCMinutes()).padStart(2, "0");
    var ss = String(d.getUTCSeconds()).padStart(2, "0");
    return hh + ":" + mm + ":" + ss;
  }

  function formatUtcDate(iso) {
    if (!iso || typeof iso !== "string") {
      return "";
    }
    var ms = Date.parse(iso);
    if (Number.isNaN(ms)) {
      return "";
    }
    var months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
    var d = new Date(ms);
    return d.getUTCDate() + " " + months[d.getUTCMonth()] + " " + d.getUTCFullYear();
  }

  function formatUtcDateTime(iso) {
    if (!iso || typeof iso !== "string") {
      return "unknown";
    }
    var ms = Date.parse(iso);
    if (Number.isNaN(ms)) {
      return "unknown";
    }
    var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    var d = new Date(ms);
    var hh = String(d.getUTCHours()).padStart(2, "0");
    var mm = String(d.getUTCMinutes()).padStart(2, "0");
    return d.getUTCDate() + " " + months[d.getUTCMonth()] + " · " + hh + ":" + mm;
  }

  function formatAge(ageSeconds) {
    if (ageSeconds === null || ageSeconds === undefined || typeof ageSeconds !== "number") {
      return "unavailable";
    }
    if (ageSeconds < 60) {
      return Math.max(0, Math.round(ageSeconds)) + "s ago";
    }
    if (ageSeconds < 3600) {
      return Math.round(ageSeconds / 60) + " min ago";
    }
    return Math.round(ageSeconds / 3600) + "h ago";
  }

  function isValidSnapshot(data) {
    if (!data || typeof data !== "object") {
      return false;
    }
    if (data.schema !== 1 || !Number.isInteger(data.generation)) {
      return false;
    }
    return (
      Array.isArray(data.runs) &&
      Array.isArray(data.sessions) &&
      Array.isArray(data.accounts) &&
      Array.isArray(data.events)
    );
  }

  function computeFleetCounts(snapshot) {
    var working = 0;
    var inReview = 0;
    var onHold = 0;
    for (var i = 0; i < snapshot.runs.length; i++) {
      var counts = snapshot.runs[i].counts || {};
      working += Number(counts.active || 0);
      inReview += Number(counts.in_review || 0);
      onHold += Number(counts.on_hold || 0);
    }
    var activeTurns = 0;
    for (var j = 0; j < snapshot.accounts.length; j++) {
      activeTurns += Number(snapshot.accounts[j].active_turns || 0);
    }
    var benched = 0;
    var staleSamples = 0;
    for (var k = 0; k < snapshot.accounts.length; k++) {
      var acct = snapshot.accounts[k];
      if (acct.availability === "benched") {
        benched += 1;
      }
      if (acct.sample_age_s !== null && acct.sample_age_s !== undefined && acct.sample_age_s > 600) {
        staleSamples += 1;
      }
    }
    var byRun = {};
    for (var r = 0; r < snapshot.runs.length; r++) {
      var run = snapshot.runs[r];
      var rc = run.counts || {};
      byRun[run.id] = {
        sessions: Number(rc.sessions || 0),
        active: Number(rc.active || 0),
        in_review: Number(rc.in_review || 0),
        on_hold: Number(rc.on_hold || 0)
      };
    }
    return {
      working: working,
      inReview: inReview,
      onHold: onHold,
      activeTurns: activeTurns,
      benched: benched,
      staleSamples: staleSamples,
      byRun: byRun
    };
  }

  function buildSessionTree(sessions) {
    var byId = {};
    var children = {};
    var roots = [];
    for (var i = 0; i < sessions.length; i++) {
      byId[sessions[i].id] = sessions[i];
      children[sessions[i].id] = [];
    }
    for (var j = 0; j < sessions.length; j++) {
      var s = sessions[j];
      if (s.parent && Object.prototype.hasOwnProperty.call(byId, s.parent) && s.parent !== s.id) {
        children[s.parent].push(s);
      } else {
        roots.push(s);
      }
    }
    var ordered = [];
    var visited = {};
    function visit(node, depth) {
      if (visited[node.id]) {
        return;
      }
      visited[node.id] = true;
      ordered.push({ session: node, depth: depth });
      var kids = children[node.id] || [];
      for (var k = 0; k < kids.length; k++) {
        visit(kids[k], depth + 1);
      }
    }
    for (var r = 0; r < roots.length; r++) {
      visit(roots[r], 0);
    }
    for (var m = 0; m < sessions.length; m++) {
      if (!visited[sessions[m].id]) {
        visit(sessions[m], 0);
      }
    }
    return ordered;
  }

  function parseRoute() {
    var raw = window.location.hash || "#map";
    if (raw === "#map") {
      return { screen: "map", runId: null };
    }
    if (raw === "#accounts") {
      return { screen: "accounts", runId: null };
    }
    if (raw === "#run") {
      return { screen: "run", runId: null };
    }
    if (raw.indexOf("#run/") === 0) {
      return { screen: "run", runId: raw.slice(5) || null };
    }
    return { screen: "fleet", runId: null };
  }

  function makeStateBadge(workflow) {
    var tone = Object.prototype.hasOwnProperty.call(WORKFLOW_TONES, workflow)
      ? WORKFLOW_TONES[workflow]
      : "idle";
    var label = mapLabel(WORKFLOW_LABELS, workflow);
    return el("span", "state " + tone, label);
  }

  function makeMetric(label, value, total) {
    var wrap = el("div", "metric");
    wrap.appendChild(el("dt", null, label));
    var dd = el("dd", "figure", String(value));
    if (total !== undefined && total !== null) {
      dd.appendChild(el("span", null, " / " + total));
    }
    wrap.appendChild(dd);
    return wrap;
  }

  function formatEventText(ev) {
    var subjects = Array.isArray(ev.subjects) && ev.subjects.length ? ev.subjects.join(", ") : "";
    switch (ev.action) {
      case "run_opened":
        return "run " + ev.run + " opened";
      case "session_started":
        return (subjects || "session") + " started";
      case "start_switch_changed":
        return (subjects || "session") + " start switch changed";
      case "plan_published":
        return "plan v" + (ev.version != null ? ev.version : "?") + " published";
      case "plan_released":
        return "plan v" + (ev.version != null ? ev.version : "?") + " released";
      case "task_assigned":
        return (subjects || "worker") + " assigned";
      case "report_submitted":
        return (subjects || "worker") + " submitted round " + (ev.round != null ? ev.round : "?");
      case "changes_requested":
        return (subjects || "result") + " changes requested" + (ev.round != null ? " (round " + ev.round + ")" : "");
      case "result_approved":
        return (subjects || "result") + " approved" + (ev.version != null ? " v" + ev.version : "");
      case "account_benched":
        return (ev.from_account || "account") + " benched";
      case "account_switched":
        return (
          (subjects || "session") +
          " switched " +
          (ev.from_account || "?") +
          " → " +
          (ev.to_account || "?") +
          (ev.retained_changes === true ? " · changes retained" : "")
        );
      case "question_asked":
        return (subjects || "session") + " asked question";
      case "question_answered":
        return (subjects || "question") + " answered";
      case "session_stopped":
        return (subjects || "session") + " stopped";
      default:
        return (subjects ? subjects + " · " : "") + "unknown event";
    }
  }

  function renderHeaderAndStatus(snapshot, route) {
    var navMap = document.getElementById("nav-map");
    var navFleet = document.getElementById("nav-fleet");
    var navRun = document.getElementById("nav-run");
    var navAccounts = document.getElementById("nav-accounts");

    var firstRunId = snapshot && snapshot.runs.length ? snapshot.runs[0].id : null;
    var activeRunId = route.runId || firstRunId;
    navRun.setAttribute("href", activeRunId ? "#run/" + activeRunId : "#run");
    navRun.textContent = activeRunId ? "run " + activeRunId : "run";

    var links = [
      [navMap, route.screen === "map"],
      [navFleet, route.screen === "fleet"],
      [navRun, route.screen === "run"],
      [navAccounts, route.screen === "accounts"]
    ];
    for (var i = 0; i < links.length; i++) {
      var link = links[i][0];
      var active = links[i][1];
      if (active) {
        link.classList.add("is-active");
        link.setAttribute("aria-current", "page");
      } else {
        link.classList.remove("is-active");
        link.removeAttribute("aria-current");
      }
    }

    var stamp = document.getElementById("header-stamp");
    clear(stamp);
    stamp.appendChild(el("span", null, "read only"));
    if (snapshot) {
      stamp.appendChild(el("span", "sep", "/"));
      stamp.appendChild(
        el("span", null, "gen " + snapshot.generation + (snapshot.complete === false ? " partial" : ""))
      );
      stamp.appendChild(el("span", "sep", "/"));
      stamp.appendChild(el("span", null, formatUtcTime(snapshot.observed_at) + " UTC"));
    }
    if (state.isStale) {
      stamp.appendChild(el("span", "badge-stale", "stale"));
    }

    var banner = document.getElementById("status-banner");
    clear(banner);
    if (snapshot && (state.isStale || state.lastError)) {
      banner.hidden = false;
      if (state.isStale) {
        banner.appendChild(el("span", "badge-stale", "stale"));
        banner.appendChild(
          el(
            "span",
            null,
            "No fresh generation for 15 s — displaying frozen counts from generation " +
              snapshot.generation +
              "."
          )
        );
      }
      if (state.lastError) {
        banner.appendChild(
          el("span", null, "Refresh failed; showing last good data and backing off to 60 s.")
        );
      }
    } else {
      banner.hidden = true;
    }

    var footerMeta = document.getElementById("footer-meta");
    if (snapshot) {
      footerMeta.textContent =
        "generation " +
        snapshot.generation +
        " · observed " +
        formatUtcTime(snapshot.observed_at) +
        " UTC" +
        (state.isStale ? " · stale" : "");
    } else {
      footerMeta.textContent = "snapshot unavailable · retrying every 60 s";
    }
  }

  function renderFleet(snapshot, counts) {
    var section = document.getElementById("screen-fleet");
    section.classList.toggle("is-stale", state.isStale);

    var lede = document.getElementById("fleet-lede");
    clear(lede);
    var runCount = snapshot.runs.length;
    var sessionCount = snapshot.sessions.length;
    if (runCount === 0 && sessionCount === 0) {
      lede.textContent = "Valid empty fleet — zero active runs or sessions.";
    } else {
      lede.appendChild(
        document.createTextNode(
          sessionCount +
            (sessionCount === 1 ? " session across " : " sessions across ") +
            runCount +
            (runCount === 1 ? " run." : " runs.")
        )
      );
      for (var i = 0; i < snapshot.sessions.length; i++) {
        var sess = snapshot.sessions[i];
        if (sess.attempt > 1 || sess.workflow === "continued" || sess.workflow === "rotating") {
          lede.appendChild(document.createTextNode(" "));
          var link = el("a", null, sess.id + " is on attempt " + sess.attempt + ".");
          link.setAttribute("href", "#run/" + sess.run);
          lede.appendChild(link);
          break;
        }
      }
    }

    var metrics = document.getElementById("fleet-metrics");
    clear(metrics);
    metrics.appendChild(makeMetric("working now", counts.working));
    metrics.appendChild(makeMetric("in review", counts.inReview));
    metrics.appendChild(makeMetric("on hold", counts.onHold));

    var meta = document.getElementById("fleet-meta");
    clear(meta);
    meta.appendChild(
      el(
        "span",
        "status-line",
        counts.activeTurns + (counts.activeTurns === 1 ? " active turn" : " active turns")
      )
    );
    var dateText = formatUtcDate(snapshot.observed_at);
    if (dateText) {
      meta.appendChild(el("span", null, dateText));
    }

    var body = document.getElementById("fleet-body");
    clear(body);
    if (snapshot.runs.length === 0 && snapshot.sessions.length === 0) {
      body.appendChild(el("div", "empty-panel", "No runs or sessions are currently registered in this fleet."));
      return;
    }

    var table = el("table", "sessions");
    table.setAttribute("aria-label", "Sessions grouped by run, parent and role");
    var colgroup = document.createElement("colgroup");
    var widths = ["21%", "9%", "15%", "18%", "10%", "16%", "11%"];
    for (var w = 0; w < widths.length; w++) {
      var col = document.createElement("col");
      col.style.width = widths[w];
      colgroup.appendChild(col);
    }
    table.appendChild(colgroup);

    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    var cols = ["session", "parent", "backend", "model", "account", "state", "last active"];
    for (var c = 0; c < cols.length; c++) {
      var th = el("th", null, cols[c]);
      th.setAttribute("scope", "col");
      headRow.appendChild(th);
    }
    thead.appendChild(headRow);
    table.appendChild(thead);

    var sessionsByRun = {};
    for (var sIdx = 0; sIdx < snapshot.sessions.length; sIdx++) {
      var s = snapshot.sessions[sIdx];
      if (!Object.prototype.hasOwnProperty.call(sessionsByRun, s.run)) {
        sessionsByRun[s.run] = [];
      }
      sessionsByRun[s.run].push(s);
    }

    for (var rIdx = 0; rIdx < snapshot.runs.length; rIdx++) {
      var run = snapshot.runs[rIdx];
      var runSessions = sessionsByRun[run.id] || [];
      var tbody = document.createElement("tbody");

      var rh = el("tr", "runhead");
      var rth = document.createElement("th");
      rth.setAttribute("colspan", "7");
      rth.setAttribute("scope", "rowgroup");
      var trail = el("span", "trail");
      var rLink = el("a", null, "run " + run.id + " ↗");
      rLink.setAttribute("href", "#run/" + run.id);
      trail.appendChild(rLink);
      var planDesc = run.version != null ? " · v" + run.version + " " + run.release : "";
      var revDesc = run.reviewer ? " · rev " + run.reviewer : "";
      trail.appendChild(
        el(
          "span",
          "subtitle",
          (run.mode === "plan" ? "plan only" : "build") +
            " / " +
            run.phase +
            planDesc +
            revDesc +
            " / " +
            runSessions.length +
            (runSessions.length === 1 ? " session" : " sessions")
        )
      );
      rth.appendChild(trail);
      rh.appendChild(rth);
      tbody.appendChild(rh);

      var tree = buildSessionTree(runSessions);
      for (var tIdx = 0; tIdx < tree.length; tIdx++) {
        var item = tree[tIdx];
        var sessObj = item.session;
        var cappedDepth = Math.min(item.depth, 5);
        var tr = document.createElement("tr");
        if (cappedDepth > 0) {
          tr.className = "depth-" + cappedDepth;
        }

        var tdSession = document.createElement("td");
        var nameSpan = el("span", "name");
        nameSpan.appendChild(document.createTextNode(sessObj.role + " "));
        var idLink = el("a", "code", sessObj.id);
        idLink.setAttribute("href", "#run/" + run.id);
        nameSpan.appendChild(idLink);
        tdSession.appendChild(nameSpan);
        tr.appendChild(tdSession);

        tr.appendChild(el("td", "code", sessObj.parent || "root"));
        tr.appendChild(el("td", null, mapLabel(CLIENT_LABELS, sessObj.client)));

        var tdModel = document.createElement("td");
        var modelText = sessObj.model + (sessObj.effort ? " · " + sessObj.effort : "");
        tdModel.appendChild(document.createTextNode(modelText));
        if (sessObj.selection || sessObj.model_status) {
          tdModel.appendChild(
            el(
              "span",
              "sub",
              (sessObj.selection || "default") +
                (sessObj.model_status ? " · " + sessObj.model_status : "")
            )
          );
        }
        tr.appendChild(tdModel);

        tr.appendChild(el("td", "code", sessObj.account || "—"));

        var tdState = document.createElement("td");
        tdState.appendChild(makeStateBadge(sessObj.workflow));
        var stateSubs = [];
        if (sessObj.reviewer) {
          stateSubs.push("rev " + sessObj.reviewer);
        }
        if (sessObj.runtime && sessObj.runtime !== "active") {
          stateSubs.push("runtime " + sessObj.runtime);
        }
        if (stateSubs.length) {
          tdState.appendChild(el("span", "sub", stateSubs.join(" · ")));
        }
        tr.appendChild(tdState);

        tr.appendChild(el("td", "time", formatUtcTime(sessObj.active_at)));
        tbody.appendChild(tr);
      }

      table.appendChild(tbody);
    }

    body.appendChild(table);
  }

  function renderRun(snapshot, counts, requestedRunId) {
    var section = document.getElementById("screen-run");
    section.classList.toggle("is-stale", state.isStale);

    var runs = snapshot.runs;
    var run = null;
    if (requestedRunId) {
      for (var i = 0; i < runs.length; i++) {
        if (runs[i].id === requestedRunId) {
          run = runs[i];
          break;
        }
      }
    } else if (runs.length > 0) {
      run = runs[0];
    }

    var kicker = document.getElementById("run-kicker");
    var title = document.getElementById("run-title");
    var lede = document.getElementById("run-lede");
    var planMeta = document.getElementById("run-plan-meta");
    var switcher = document.getElementById("run-switcher");
    var metrics = document.getElementById("run-metrics");
    var attemptBand = document.getElementById("run-attempt-band");
    var attemptDetail = document.getElementById("run-attempt-detail");
    var teamList = document.getElementById("run-team");
    var eventList = document.getElementById("run-events");

    clear(kicker);
    clear(lede);
    clear(planMeta);
    clear(switcher);
    clear(metrics);
    clear(attemptDetail);
    clear(teamList);
    clear(eventList);

    if (runs.length > 1) {
      switcher.hidden = false;
      for (var sw = 0; sw < runs.length; sw++) {
        var swRun = runs[sw];
        var swLink = el("a", run && run.id === swRun.id ? "is-current" : null, swRun.id);
        swLink.setAttribute("href", "#run/" + swRun.id);
        switcher.appendChild(swLink);
      }
    } else {
      switcher.hidden = true;
    }

    kicker.appendChild(document.createTextNode("02 \u00a0 / \u00a0 "));
    var backLink = el("a", null, "fleet");
    backLink.setAttribute("href", "#fleet");
    kicker.appendChild(backLink);

    if (!run) {
      title.textContent = requestedRunId ? "run " + requestedRunId : "no runs";
      lede.textContent = requestedRunId
        ? "This run ID is not present in the current snapshot."
        : "No runs are currently active in this fleet.";
      kicker.appendChild(document.createTextNode(" \u00a0 / \u00a0 unavailable"));
      attemptBand.hidden = true;
      teamList.appendChild(el("li", null, "No sessions."));
      eventList.appendChild(el("div", "event", "No events."));
      return;
    }

    kicker.appendChild(
      document.createTextNode(" \u00a0 / \u00a0 " + (run.mode === "plan" ? "plan only" : "build"))
    );
    title.textContent = "run " + run.id;

    var planLabel = run.plan != null ? "plan " + run.plan : "no plan";
    var versionLabel = run.version != null ? "v" + run.version : "unversioned";
    lede.textContent =
      "Phase " +
      run.phase +
      ". " +
      planLabel +
      " · " +
      versionLabel +
      " (" +
      run.release +
      "). Reviewer: " +
      (run.reviewer || "none") +
      ".";

    planMeta.appendChild(el("span", null, "phase: " + run.phase));
    planMeta.appendChild(el("span", null, "plan: " + (run.plan != null ? run.plan : "none") + " · " + versionLabel));
    planMeta.appendChild(el("span", null, "release: " + run.release));
    planMeta.appendChild(el("span", null, "reviewer: " + (run.reviewer || "none")));

    var rc = counts.byRun[run.id] || { sessions: 0, active: 0, in_review: 0, on_hold: 0 };
    metrics.appendChild(makeMetric("sessions", rc.sessions));
    metrics.appendChild(makeMetric("working now", rc.active));
    metrics.appendChild(makeMetric("in review", rc.in_review));
    metrics.appendChild(makeMetric("on hold", rc.on_hold));

    var runSessions = [];
    for (var sIdx = 0; sIdx < snapshot.sessions.length; sIdx++) {
      if (snapshot.sessions[sIdx].run === run.id) {
        runSessions.push(snapshot.sessions[sIdx]);
      }
    }

    var runEvents = [];
    for (var eIdx = 0; eIdx < snapshot.events.length; eIdx++) {
      if (snapshot.events[eIdx].run === run.id) {
        runEvents.push(snapshot.events[eIdx]);
      }
    }
    runEvents.sort(function (a, b) {
      return Number(b.seq || 0) - Number(a.seq || 0);
    });
    runEvents = runEvents.slice(0, 20);

    var selectedId = state.selectedSessionByRun[run.id];
    var selectedSession = null;
    for (var fIdx = 0; fIdx < runSessions.length; fIdx++) {
      if (runSessions[fIdx].id === selectedId) {
        selectedSession = runSessions[fIdx];
        break;
      }
    }
    if (!selectedSession && runSessions.length > 0) {
      for (var pIdx = 0; pIdx < runSessions.length; pIdx++) {
        var cand = runSessions[pIdx];
        if (cand.attempt > 1 || cand.workflow === "continued" || cand.workflow === "rotating") {
          selectedSession = cand;
          break;
        }
      }
      if (!selectedSession) {
        selectedSession = runSessions[0];
      }
      state.selectedSessionByRun[run.id] = selectedSession.id;
    }

    if (selectedSession) {
      attemptBand.hidden = false;
      var switchEvent = null;
      for (var seIdx = 0; seIdx < runEvents.length; seIdx++) {
        var ev = runEvents[seIdx];
        if (
          ev.action === "account_switched" &&
          Array.isArray(ev.subjects) &&
          ev.subjects.indexOf(selectedSession.id) !== -1
        ) {
          switchEvent = ev;
          break;
        }
      }

      var leftCol = document.createElement("div");
      leftCol.appendChild(
        el(
          "div",
          "kicker",
          selectedSession.id +
            " \u00a0 / \u00a0 " +
            selectedSession.role +
            " \u00a0 / \u00a0 attempt " +
            String(selectedSession.attempt).padStart(2, "0")
        )
      );
      var headline =
        selectedSession.attempt > 1 || selectedSession.workflow === "continued"
          ? "one conversation"
          : mapLabel(WORKFLOW_LABELS, selectedSession.workflow);
      leftCol.appendChild(el("h2", null, headline));
      var narrative =
        switchEvent
          ? selectedSession.id +
            " switched from " +
            (switchEvent.from_account || "previous") +
            " to " +
            (switchEvent.to_account || selectedSession.account || "current") +
            " at " +
            formatUtcTime(switchEvent.at) +
            " UTC" +
            (switchEvent.retained_changes === true ? ", retaining edits and conversation history." : ".")
          : "Bound to " +
            mapLabel(CLIENT_LABELS, selectedSession.client) +
            " (" +
            (selectedSession.selection || "default") +
            " choice, " +
            (selectedSession.model_status || "requested") +
            "). Start switch is " +
            (selectedSession.can_start ? "on" : "off") +
            ".";
      leftCol.appendChild(el("p", null, narrative));
      attemptDetail.appendChild(leftCol);

      var pairs = el("dl", "pairs");
      function addField(labelText, valueNodeOrText) {
        var field = el("div", "field");
        field.appendChild(el("dt", null, labelText));
        var dd = document.createElement("dd");
        if (typeof valueNodeOrText === "string") {
          dd.textContent = valueNodeOrText;
        } else {
          dd.appendChild(valueNodeOrText);
        }
        field.appendChild(dd);
        pairs.appendChild(field);
      }

      addField("backend", mapLabel(CLIENT_LABELS, selectedSession.client));
      addField(
        "model",
        selectedSession.model +
          (selectedSession.effort ? " · " + selectedSession.effort : "") +
          " (" +
          (selectedSession.model_status || "requested") +
          ")"
      );
      if (switchEvent && switchEvent.from_account) {
        var acctLink = el(
          "a",
          null,
          switchEvent.from_account + " → " + (switchEvent.to_account || selectedSession.account || "—") + " ↗"
        );
        acctLink.setAttribute("href", "#accounts");
        addField("account change", acctLink);
      } else {
        addField("account", selectedSession.account || "none");
      }
      addField(
        "workflow / runtime",
        mapLabel(WORKFLOW_LABELS, selectedSession.workflow) + " · " + (selectedSession.runtime || "unknown")
      );
      addField(
        "parent / reviewer",
        "parent " + (selectedSession.parent || "root") + " · reviewer " + (selectedSession.reviewer || "none")
      );
      addField(
        "last active / heartbeat",
        formatUtcTime(selectedSession.active_at) + " / " + formatUtcTime(selectedSession.heartbeat_at) + " UTC"
      );

      attemptDetail.appendChild(pairs);
    } else {
      attemptBand.hidden = true;
    }

    var tree = buildSessionTree(runSessions);
    if (tree.length === 0) {
      var emptyLi = el("li", null);
      emptyLi.appendChild(el("span", "branch-btn", "No sessions in this run."));
      teamList.appendChild(emptyLi);
    } else {
      for (var tIdx = 0; tIdx < tree.length; tIdx++) {
        var node = tree[tIdx];
        var sess = node.session;
        var li = document.createElement("li");
        var capped = Math.min(node.depth, 5);
        if (capped > 0) {
          li.className = "depth-" + capped;
        }
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "branch-btn";
        btn.setAttribute("aria-pressed", selectedSession && selectedSession.id === sess.id ? "true" : "false");
        btn.setAttribute("data-session-id", sess.id);
        btn.addEventListener("click", (function (targetRunId, targetSessId) {
          return function () {
            state.selectedSessionByRun[targetRunId] = targetSessId;
            render();
          };
        })(run.id, sess.id));

        var leftSpan = el("span", "name");
        leftSpan.appendChild(document.createTextNode(sess.role + " "));
        var codeSpan = el("span", "code");
        codeSpan.appendChild(document.createTextNode(sess.id + " "));
        codeSpan.appendChild(el("span", "startflag", sess.can_start ? "can start" : "cannot start"));
        if (sess.reviewer) {
          codeSpan.appendChild(el("span", "startflag", "rev " + sess.reviewer));
        }
        leftSpan.appendChild(codeSpan);
        btn.appendChild(leftSpan);
        btn.appendChild(makeStateBadge(sess.workflow));
        li.appendChild(btn);
        teamList.appendChild(li);
      }
    }

    if (runEvents.length === 0) {
      eventList.appendChild(el("div", "event", "No events recorded for this run."));
    } else {
      for (var evIdx = 0; evIdx < runEvents.length; evIdx++) {
        var rowEv = runEvents[evIdx];
        var evDiv = el("div", "event");
        evDiv.appendChild(el("span", "time", formatUtcTime(rowEv.at)));
        evDiv.appendChild(el("span", null, formatEventText(rowEv)));
        eventList.appendChild(evDiv);
      }
    }
  }

  function renderWindowCell(windows, dataLabel) {
    var td = document.createElement("td");
    td.setAttribute("data-label", dataLabel);
    if (!windows || windows.length === 0) {
      td.textContent = "unknown";
      return td;
    }
    var stack = el("div", "window-stack");
    for (var i = 0; i < windows.length; i++) {
      var win = windows[i];
      var block = document.createElement("div");
      if (win.used === null || win.used === undefined) {
        block.appendChild(el("span", null, (windows.length > 1 ? win.scope + ": " : "") + "unknown"));
      } else {
        var pct = Math.max(0, Math.min(100, Math.round(Number(win.used) * 100)));
        var measure = el("span", "measure");
        measure.appendChild(el("span", "ticks", pct + "%"));
        var rail = el("span", "rail");
        var fill = el("span", "rail-fill");
        fill.style.width = pct + "%";
        rail.appendChild(fill);
        measure.appendChild(rail);
        block.appendChild(measure);
      }
      var subParts = [];
      if (win.scope && (win.scope === "daily" || win.scope === "monthly" || windows.length > 1)) {
        subParts.push(win.scope);
      }
      if (win.resets_at) {
        subParts.push(formatUtcDateTime(win.resets_at));
      }
      if (subParts.length) {
        block.appendChild(el("span", "sub", subParts.join(" · ")));
      }
      stack.appendChild(block);
    }
    td.appendChild(stack);
    return td;
  }

  function renderAccounts(snapshot, counts) {
    var section = document.getElementById("screen-accounts");
    section.classList.toggle("is-stale", state.isStale);

    var lede = document.getElementById("accounts-lede");
    var totalAccts = snapshot.accounts.length;
    lede.textContent =
      totalAccts +
      (totalAccts === 1 ? " subscription in pool. " : " subscriptions in pool. ") +
      counts.benched +
      " benched, " +
      counts.staleSamples +
      " stale.";

    var metrics = document.getElementById("accounts-metrics");
    clear(metrics);
    metrics.appendChild(makeMetric("active turns", counts.activeTurns));
    metrics.appendChild(makeMetric("benched", counts.benched));
    metrics.appendChild(makeMetric("stale reading", counts.staleSamples));

    var body = document.getElementById("accounts-body");
    clear(body);
    if (snapshot.accounts.length === 0) {
      body.appendChild(el("div", "empty-panel", "No accounts configured in this snapshot."));
      return;
    }

    var activeSessionsByAccount = {};
    for (var sIdx = 0; sIdx < snapshot.sessions.length; sIdx++) {
      var s = snapshot.sessions[sIdx];
      if (s.account && s.runtime === "active") {
        if (!Object.prototype.hasOwnProperty.call(activeSessionsByAccount, s.account)) {
          activeSessionsByAccount[s.account] = [];
        }
        activeSessionsByAccount[s.account].push(s.id);
      }
    }

    var table = el("table", "accounts");
    table.setAttribute("aria-label", "Usage, limit and last sample for each subscription");
    var colgroup = document.createElement("colgroup");
    var widths = ["16%", "18%", "18%", "18%", "14%", "16%"];
    for (var w = 0; w < widths.length; w++) {
      var col = document.createElement("col");
      col.style.width = widths[w];
      colgroup.appendChild(col);
    }
    table.appendChild(colgroup);

    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    var headers = ["account", "availability", "five hours", "week / other", "turns", "sample"];
    for (var h = 0; h < headers.length; h++) {
      var th = el("th", null, headers[h]);
      th.setAttribute("scope", "col");
      headRow.appendChild(th);
    }
    thead.appendChild(headRow);
    table.appendChild(thead);

    var tbody = document.createElement("tbody");
    for (var i = 0; i < snapshot.accounts.length; i++) {
      var acct = snapshot.accounts[i];
      var isOldSample = acct.sample_age_s !== null && acct.sample_age_s !== undefined && acct.sample_age_s > 600;
      var tr = document.createElement("tr");
      if (isOldSample) {
        tr.className = "old";
      }

      var tdAlias = el("td", "alias", acct.alias);
      tdAlias.appendChild(el("span", "sub", mapLabel(PROVIDER_LABELS, acct.provider)));
      if (acct.email) {
        var mail = el("span", "sub", acct.email);
        mail.style.overflowWrap = "anywhere";
        tdAlias.appendChild(mail);
      }
      tr.appendChild(tdAlias);

      var tdAvail = document.createElement("td");
      var availTone = "idle";
      var availText = acct.availability || "unknown";
      if (acct.availability === "benched" || acct.availability === "waiting") {
        availTone = "limited";
      } else if (acct.availability === "available" && Number(acct.active_turns || 0) > 0) {
        availTone = "live";
        availText = "in use";
      }
      tdAvail.appendChild(el("span", "state " + availTone, availText));
      var availSubs = [];
      if (acct.bench_reason) {
        availSubs.push(mapLabel(BENCH_REASON_LABELS, acct.bench_reason));
      }
      if (acct.bench_until) {
        availSubs.push("until " + formatUtcDateTime(acct.bench_until) + (acct.estimate ? " est" : ""));
      }
      if (isOldSample) {
        availSubs.push("usage stale");
      }
      if (availSubs.length) {
        tdAvail.appendChild(el("span", "sub", availSubs.join(" · ")));
      }
      tr.appendChild(tdAvail);

      var fiveHour = [];
      var otherWindows = [];
      var windows = Array.isArray(acct.windows) ? acct.windows : [];
      for (var wi = 0; wi < windows.length; wi++) {
        if (windows[wi].scope === "5h") {
          fiveHour.push(windows[wi]);
        } else {
          otherWindows.push(windows[wi]);
        }
      }
      tr.appendChild(renderWindowCell(fiveHour, "5 h used"));
      tr.appendChild(renderWindowCell(otherWindows, "week / other"));

      var tdTurns = el("td", null, String(acct.active_turns != null ? acct.active_turns : 0));
      tdTurns.setAttribute("data-label", "turns");
      var boundList = activeSessionsByAccount[acct.alias];
      if (boundList && boundList.length) {
        tdTurns.appendChild(el("span", "sub", boundList.join(", ")));
      }
      tr.appendChild(tdTurns);

      var tdSample = el("td", null, formatAge(acct.sample_age_s));
      tdSample.setAttribute("data-label", "sample");
      tdSample.appendChild(el("span", "sub", mapLabel(SAMPLE_SOURCE_LABELS, acct.sample_source)));
      tr.appendChild(tdSample);

      tbody.appendChild(tr);
    }

    table.appendChild(tbody);
    body.appendChild(table);
  }

  function render() {
    var route = parseRoute();
    var snapshot = state.snapshot;
    renderHeaderAndStatus(snapshot, route);

    var screenUnavailable = document.getElementById("screen-unavailable");
    var screenMap = document.getElementById("screen-map");
    var screenFleet = document.getElementById("screen-fleet");
    var screenRun = document.getElementById("screen-run");
    var screenAccounts = document.getElementById("screen-accounts");

    document.body.classList.toggle("on-map", Boolean(snapshot) && route.screen === "map");
    if (!snapshot) {
      screenUnavailable.hidden = false;
      screenMap.hidden = true;
      screenFleet.hidden = true;
      screenRun.hidden = true;
      screenAccounts.hidden = true;
      return;
    }

    screenUnavailable.hidden = true;
    var counts = state.isStale && state.frozenCounts ? state.frozenCounts : computeFleetCounts(snapshot);

    screenMap.hidden = route.screen !== "map";
    screenFleet.hidden = route.screen !== "fleet";
    screenRun.hidden = route.screen !== "run";
    screenAccounts.hidden = route.screen !== "accounts";

    // map.js draws the chart; it is told about every render, also when another screen is open.
    document.dispatchEvent(new CustomEvent("fleet-render", {
      detail: { snapshot: snapshot, shown: route.screen === "map", stale: state.isStale, eventText: formatEventText }
    }));

    if (route.screen === "map") {
      return;
    }
    if (route.screen === "fleet") {
      renderFleet(snapshot, counts);
    } else if (route.screen === "run") {
      renderRun(snapshot, counts, route.runId);
    } else {
      renderAccounts(snapshot, counts);
    }
  }

  function clearTimers() {
    if (state.pollTimerId !== null) {
      window.clearTimeout(state.pollTimerId);
      state.pollTimerId = null;
    }
    if (state.staleTimerId !== null) {
      window.clearInterval(state.staleTimerId);
      state.staleTimerId = null;
    }
  }

  function ensureStaleWatcher() {
    if (state.staleTimerId !== null || document.visibilityState === "hidden") {
      return;
    }
    state.staleTimerId = window.setInterval(function () {
      if (state.snapshot && !state.isStale && Date.now() - state.lastFreshAtMs >= STALE_AFTER_MS) {
        state.isStale = true;
        render();
      }
    }, 1000);
  }

  function scheduleNextPoll(delayMs) {
    if (state.pollTimerId !== null) {
      window.clearTimeout(state.pollTimerId);
      state.pollTimerId = null;
    }
    if (document.visibilityState === "hidden") {
      return;
    }
    state.pollTimerId = window.setTimeout(fetchSnapshot, delayMs);
  }

  function fetchSnapshot() {
    if (document.visibilityState === "hidden" || state.inFlight) {
      return;
    }
    state.inFlight = true;
    window
      .fetch("/v1/snapshot", { cache: "no-store", credentials: "same-origin" })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("http_" + resp.status);
        }
        return resp.json();
      })
      .then(function (data) {
        if (!isValidSnapshot(data)) {
          throw new Error("invalid_snapshot");
        }
        state.lastError = false;
        if (state.lastFreshGeneration === null || data.generation > state.lastFreshGeneration) {
          state.lastFreshGeneration = data.generation;
          state.lastFreshAtMs = Date.now();
          state.isStale = false;
          state.snapshot = data;
          state.frozenCounts = computeFleetCounts(data);
        } else if (Date.now() - state.lastFreshAtMs >= STALE_AFTER_MS) {
          state.isStale = true;
        }
        render();
        ensureStaleWatcher();
        scheduleNextPoll(POLL_MS);
      })
      .catch(function () {
        state.lastError = true;
        if (state.snapshot && Date.now() - state.lastFreshAtMs >= STALE_AFTER_MS) {
          state.isStale = true;
        }
        render();
        ensureStaleWatcher();
        scheduleNextPoll(ERROR_BACKOFF_MS);
      })
      .finally(function () {
        state.inFlight = false;
      });
  }

  window.addEventListener("hashchange", function () {
    render();
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") {
      clearTimers();
    } else {
      ensureStaleWatcher();
      fetchSnapshot();
    }
  });

  render();
  if (document.visibilityState !== "hidden") {
    fetchSnapshot();
  }
})();
