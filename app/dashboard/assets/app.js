/* Main Dashboard Controller for AI Trader (6-Planet Architecture) */
(function () {
  "use strict";

  const DEFAULT_WATCHLIST = [
    "AUDCAD", "AUDJPY", "AUDUSD", "BTCUSD", "ETHUSD", "EURAUD",
    "EURCAD", "EURCHF", "EURGBP", "EURJPY", "EURNZD", "EURUSD",
    "GBPAUD", "GBPCAD", "GBPCHF", "GBPJPY", "GBPNZD", "GBPUSD",
    "NZDUSD", "USDCAD", "USDCHF", "USDJPY", "XAGUSD", "XAUUSD",
  ];

  const STAGE_LABELS = {
    news_expert: "1. News Expert",
    entry_expert: "2. Entry Expert",
    risk_officer: "3. Risk & Portfolio Officer",
    trade_council: "4. Trade Council Hub",
    execution: "5. Capital.com Execution",
    management_expert: "6. Management Expert",
  };

  const ui = {
    reducedMotion: false,
    watchlistOrder: [...DEFAULT_WATCHLIST],
    selectedIdx: 0,
    selectedTf: null,
    selectedStage: "trade_council",
    logFilter: "all",
    realState: null,
    stageMap: {},
    candles: {},
    candlesStamp: "",
    chartSig: "",
    lastStateText: "",
    lastActiveStage: null,
    inFlight: false,
    again: false,
    online: true,
    pollTimer: null,
  };

  // Scan pipeline order; used to tell finished stages from ones still queued in a running cycle.
  const CYCLE_ORDER = [
    "starting", "eligibility", "market_analysis", "news_expert", "entry_expert",
    "risk_officer", "trade_council", "execution", "complete",
  ];
  const PRE_STAGE_LABELS = {
    starting: "Starting cycle",
    eligibility: "Checking markets",
    market_analysis: "Loading candles",
    complete: "Cycle complete",
  };

  const $ = (id) => document.getElementById(id);

  // Only touch the DOM when the value actually changed; keeps polling renders cheap.
  function setText(id, value) {
    const el = typeof id === "string" ? $(id) : id;
    if (!el) return;
    const next = String(value ?? "");
    if (el.textContent !== next) el.textContent = next;
  }

  function setHtml(el, html) {
    if (!el || el._lastHtml === html) return;
    el._lastHtml = html;
    el.innerHTML = html;
  }

  function fmtMoney(val, currency = "USD") {
    const n = Number(val);
    if (!Number.isFinite(n)) return "—";
    return `${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${currency}`;
  }

  function fmtPrice(val) {
    if (val == null || val === "" || !Number.isFinite(Number(val))) return "—";
    return window.TraderChart ? window.TraderChart.formatPrice(Number(val)) : String(val ?? "—");
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(typeof ts === "number" ? ts * 1000 : ts);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().slice(11, 19) + " UTC";
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  async function apiPost(url, body) {
    const res = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function showToast(msg, kind = "success") {
    const box = $("toastBox");
    if (!box) return;
    ["success", "error", "info", "warn"].forEach((t) => box.classList.remove(t));
    box.classList.add(kind);
    box.textContent = msg;
    box.classList.add("hidden");
    void box.offsetWidth;
    box.classList.remove("hidden");
    clearTimeout(box._timer);
    box._timer = setTimeout(() => box.classList.add("hidden"), 4200);
  }

  function setButtonState(state) {
    const startBtn = $("btnSchedStart");
    const pauseBtn = $("btnSchedPause");
    const scanBtn = $("btnSchedRunOnce");
    if (!startBtn) return;
    const running = state === "running";
    const paused = state === "paused";
    startBtn.className = `btn ${running ? "btn-running" : "btn-ready"}`;
    startBtn.textContent = running ? "Running" : paused ? "Resume" : "Start";
    pauseBtn.className = `btn ${paused ? "btn-paused" : "btn-ghost"}`;
    pauseBtn.textContent = paused ? "Paused" : "Pause";
    if (scanBtn) scanBtn.disabled = running;
  }

  function applyReducedMotion(enabled) {
    ui.reducedMotion = Boolean(enabled);
    document.body.classList.toggle("reduced-motion", ui.reducedMotion);
    const btn = $("btnReducedMotion");
    if (btn) {
      btn.setAttribute("aria-pressed", String(ui.reducedMotion));
      btn.innerHTML = `<span class="mono">MOTION: ${ui.reducedMotion ? "OFF" : "ON"}</span>`;
    }
  }

  function selectStage(stageId) {
    ui.selectedStage = stageId;
    document.querySelectorAll(".stage-chip").forEach((el) => {
      el.classList.toggle("selected", el.dataset.stage === stageId);
    });
    const info = ui.stageMap[stageId] || { status: "idle", summary: "No data recorded yet." };
    const status = String(info.status || "idle").toUpperCase();
    const elapsed = status === "RUNNING" && info.started_at
      ? ` · ${Math.max(0, Math.round(Date.now() / 1000 - Number(info.started_at)))}s`
      : "";
    setText("inspectorTitle", STAGE_LABELS[stageId] || stageId);
    setText("inspectorMeta", status + elapsed);
    const parts = [info.summary || "Waiting for cycle."];
    if (info.detail && info.detail !== info.summary) parts.push(info.detail);
    const el = $("stageInspectorText");
    if (el) {
      setText(el, parts.join(" — "));
      el.classList.toggle("is-running", status === "RUNNING");
      el.classList.toggle("is-error", status === "ERROR");
    }
    if (window.Constellation3D) window.Constellation3D.update(ui.stageMap, stageId);
  }

  function buildStageMapFromReal(state) {
    const schedStage = state?.scheduler?.current_stage || "";
    const stageInfo = state?.scheduler?.stage_info || {};
    const last = state?.last_cycle || {};
    const liveManagement = state?.scheduler?.management_result || {};
    const newsBiases = state?.news_biases || last.news_biases || {};
    const newsCount = Object.keys(newsBiases).length;
    const entryDecisions = state?.entry_decisions?.length ? state.entry_decisions : (last.entry_decisions || []);
    const riskReviews = state?.risk_reviews?.length ? state.risk_reviews : (last.risk_reviews || []);
    const council = Object.keys(state?.council_meeting || {}).length ? state.council_meeting : (last.council_meeting || {});
    const managementActions = liveManagement.actions || last.management_actions || [];
    const executionResults = state?.scheduler?.execution_results || last.execution_results || [];
    const cycleRunning = Boolean(state?.scheduler?.current_cycle_id);
    const activeIdx = CYCLE_ORDER.indexOf(schedStage);
    const liveStatus = String(stageInfo.status || "running").toLowerCase();

    const activeBadge = $("activePlanetBadge");
    if (activeBadge) {
      let badge = "IDLE";
      if (schedStage) {
        const label = STAGE_LABELS[schedStage] || PRE_STAGE_LABELS[schedStage] || schedStage;
        // Pre-stages have no planet, so their live progress is surfaced in the badge itself.
        badge = STAGE_LABELS[schedStage] || !stageInfo.summary
          ? `${label}: ${liveStatus.toUpperCase()}`
          : `${label} — ${stageInfo.summary}`;
      }
      setText(activeBadge, badge);
      activeBadge.title = stageInfo.summary || "";
    }

    const resolve = (stage, hasData, doneSummary, idleSummary, detail) => {
      if (schedStage === stage) {
        return { status: liveStatus, summary: stageInfo.summary || "Working…", started_at: stageInfo.started_at };
      }
      const idx = CYCLE_ORDER.indexOf(stage);
      if (cycleRunning && idx >= 0 && activeIdx >= 0) {
        if (idx > activeIdx) return { status: "queued", summary: "Queued — waiting for earlier stages of this cycle." };
        if (!hasData) return { status: "done", summary: "Finished this cycle — nothing to report." };
      }
      return hasData ? { status: "done", summary: doneSummary, detail } : { status: "idle", summary: idleSummary };
    };
    const list = (items, fmt, max = 8) => {
      const shown = items.slice(0, max).map(fmt).filter(Boolean).join(", ");
      return items.length > max ? `${shown} +${items.length - max} more` : shown;
    };
    const verdicts = Array.isArray(council.verdicts) ? council.verdicts : [];

    return {
      news_expert: resolve(
        "news_expert", newsCount > 0,
        `Assessed macro & news bias for ${newsCount} pairs.`, "Awaiting cycle.",
        list(Object.entries(newsBiases), ([inst, b]) => `${inst} ${typeof b === "object" && b ? (b.bias || "NEUTRAL") : b}`),
      ),
      entry_expert: resolve(
        "entry_expert", entryDecisions.length > 0,
        `${entryDecisions.length} entry evaluation(s) recorded.`, "Awaiting 24x7 scan.",
        list(entryDecisions, (d) => `${d.instrument || "?"} ${d.tool || ""}${d.args?.direction ? " " + d.args.direction : ""}`.trim()),
      ),
      risk_officer: resolve(
        "risk_officer", riskReviews.length > 0,
        `Audited ${riskReviews.length} proposed setup(s).`, "Audits correlation, spread & limits.",
        list(riskReviews, (r) => `${r.instrument || "?"}: ${r.decision || "—"}`),
      ),
      trade_council: resolve(
        "trade_council", Boolean(council.market_outlook),
        council.market_outlook, "Convenes every scan after News, Entry & Risk finish.",
        list(verdicts, (v) => `${v.instrument || "?"}: ${v.decision || "—"}`),
      ),
      management_expert: resolve(
        "management_expert", managementActions.length > 0,
        `${managementActions.length} position check(s) logged.`, "Runs independently when open positions exist.",
        list(managementActions, (m) => `${m.instrument || m.deal_id || "?"} ${m.tool || m.action || ""}`.trim(), 6),
      ),
      execution: resolve(
        "execution", executionResults.length > 0,
        `${executionResults.length} order result(s).`, "Validates dealing rules, margin & confirms.",
        list(executionResults, (x) => `${x.instrument || x.action || "?"}: ${x.status || x.result?.status || "—"}`),
      ),
    };
  }

  function updateStageUI(stageMap) {
    ui.stageMap = stageMap;
    const statusIds = {
      news_expert: "stageStatusNews",
      entry_expert: "stageStatusEntry",
      risk_officer: "stageStatusRisk",
      trade_council: "stageStatusCouncil",
      management_expert: "stageStatusMgmt",
      execution: "stageStatusExec",
    };
    Object.entries(statusIds).forEach(([key, elId]) => {
      const info = stageMap[key] || { status: "idle" };
      const el = $(elId);
      setText(el, String(info.status || "idle").toUpperCase());
      const chip = document.querySelector(`.stage-chip[data-stage="${key}"]`);
      if (chip) {
        chip.classList.toggle("running", info.status === "running");
        chip.classList.toggle("done", info.status === "done");
        chip.classList.toggle("error", info.status === "error");
        chip.classList.toggle("queued", info.status === "queued");
      }
    });
    // Follow the model that just became active so its live progress is always on screen.
    const active = Object.keys(stageMap).find((k) => stageMap[k].status === "running") || null;
    if (active && active !== ui.lastActiveStage) ui.selectedStage = active;
    ui.lastActiveStage = active;
    selectStage(ui.selectedStage);
  }

  function renderCouncilRoom(state) {
    const last = state?.last_cycle || {};
    const council = Object.keys(state?.council_meeting || {}).length ? state.council_meeting : (last.council_meeting || {});
    const outlookEl = $("councilOutlook");
    const transcriptEl = $("councilTranscript");
    const verdictsEl = $("councilVerdicts");
    const badgeEl = $("councilVerdictBadge");
    if (!outlookEl || !transcriptEl || !verdictsEl) return;

    outlookEl.textContent = council.market_outlook || "এখনো কোনো স্ক্যান মিটিং হয়নি।";
    const lines = Array.isArray(council.debate_transcript) ? council.debate_transcript : [];
    transcriptEl.innerHTML = lines.length
      ? lines.map((l) => `<div class="council-line"><span class="council-speaker">[${escapeHtml(l.agent)} · ${escapeHtml(l.stance)}]</span>${escapeHtml(l.statement)}</div>`).join("")
      : `<div class="text-muted" style="font-size:12px;">কাউন্সিল বিতর্ক স্ক্যান শেষ হলে এখানে দেখা যাবে।</div>`;

    const verdicts = Array.isArray(council.verdicts) ? council.verdicts : [];
    const approved = verdicts.filter((v) => v.decision === "APPROVE").length;
    if (badgeEl) badgeEl.textContent = verdicts.length ? `${approved}/${verdicts.length} APPROVED` : (council.market_outlook ? "MET" : "STANDBY");
    verdictsEl.innerHTML = verdicts.map((v) => {
      const cls = v.decision === "APPROVE" ? "approve" : "veto";
      return `<span class="verdict-chip ${cls}" title="${escapeHtml(v.reason)}">${escapeHtml(v.instrument)}: ${escapeHtml(v.decision)}</span>`;
    }).join("");
  }

  function getActiveRows() {
    const state = ui.realState || {};
    const last = state.last_cycle || {};
    const biases = (Object.keys(state.news_biases || {}).length ? state.news_biases : last.news_biases) || {};
    const skippedList = (state.skipped_instruments?.length ? state.skipped_instruments : last.skipped_instruments) || [];
    const entries = (state.entry_decisions?.length ? state.entry_decisions : last.entry_decisions) || [];
    const riskReviews = (state.risk_reviews?.length ? state.risk_reviews : last.risk_reviews) || [];
    const councilVerdicts = (state.council_meeting?.verdicts || last.council_meeting?.verdicts || []);
    const liveMgmt = state.scheduler?.management_result?.actions || [];
    const mgmt = liveMgmt.length ? liveMgmt : (last.management_actions || state.management_actions || []);
    const liveSummaries = state.summaries || {};
    const liveWatchlist = state.watchlist || {};
    // Fix {} truthiness bug: only prefer last_cycle.watchlist if non-empty
    const cycleWatch = last.watchlist && Object.keys(last.watchlist).length > 0 ? last.watchlist : liveWatchlist;
    const openPositions = state.positions || [];

    return ui.watchlistOrder.map((inst) => {
      const skipPair = skippedList.find((x) => (Array.isArray(x) ? x[0] === inst : x.instrument === inst));
      const skipReason = Array.isArray(skipPair) ? skipPair[1] : skipPair?.reason;
      const biasInfo = biases[inst] || liveSummaries[inst]?.news_bias || {};
      const newsBias = typeof biasInfo === "object" ? (biasInfo.bias || "NEUTRAL") : (biasInfo || "NEUTRAL");
      const newsReason = typeof biasInfo === "object" ? (biasInfo.reason || "সংবাদ তথ্য নেই।") : "সংবাদ তথ্য নেই।";
      const liveWatch = liveWatchlist[inst] || {};
      const instrumentSummary = liveSummaries[inst] || {};
      const summaryTimeframes = instrumentSummary.timeframes || {};
      const firstAvailableTf = Object.keys(summaryTimeframes).find((tf) => summaryTimeframes[tf]?.candles > 0);
      const fallbackTf = firstAvailableTf || "15m";

      const open = entries.find((e) => e.tool === "open_position" && e.instrument === inst);
      const proposed = entries.find((e) => e.tool === "propose_setup" && e.instrument === inst);
      const vetoed = entries.find((e) => e.tool === "council_veto" && e.instrument === inst);
      const skipDecision = entries.find((e) => e.tool === "skip" && e.instrument === inst);
      const primary = open || vetoed || proposed;
      const a = primary?.args || {};
      const result = open?.result || vetoed?.result || {};
      const riskItem = riskReviews.find((r) => r.instrument === inst);
      const verdictItem = councilVerdicts.find((v) => v.instrument === inst);
      const posForInst = openPositions.find((p) => (p.instrument || p.epic) === inst);
      const mg = mgmt.find((m) => m.instrument === inst || (posForInst && m.deal_id === (posForInst.deal_id || posForInst.dealId)));

      const reasonText = skipDecision?.args?.reason || skipDecision?.result?.reason || skipReason || liveWatch.skip_reason || "";
      const hasCandles = Object.keys(summaryTimeframes).some((tf) => (summaryTimeframes[tf]?.candles || 0) > 0);

      let decision = "WAIT";
      if (open) decision = result.status === "filled" ? `${a.direction || "BUY"} OPEN` : "REJECTED";
      else if (vetoed || verdictItem?.decision === "VETO") decision = "VETO";
      else if (proposed) decision = `PROPOSED ${a.direction || ""}`;
      else if (skipDecision || skipReason || liveWatch.skip_reason) decision = "SKIP";
      else if (!hasCandles && Object.keys(liveWatchlist).length > 0) decision = "NO DATA";

      let execLabel = "No order submitted";
      if (open) {
        execLabel = result.status === "filled"
          ? `FILLED @ ${result.entry_price ?? a.entry} · Deal ${result.deal_id || "—"}`
          : `Rejected: ${result.reason || result.error || "unknown"}`;
      } else if (vetoed || verdictItem?.decision === "VETO") {
        execLabel = `Council VETO: ${verdictItem?.reason || result.reason || ""}`;
      } else if (reasonText) {
        execLabel = `Skipped: ${reasonText}`;
      }

      const activeTf = ui.selectedTf || a.timeframe || fallbackTf;
      const candlesByTf = ui.candles[inst] || state.candles?.[inst] || {};
      const tfSummary = summaryTimeframes[activeTf] || {};
      const technicalData = tfSummary.candles > 0
        ? `Trend ${tfSummary.trend || "—"}; RSI ${tfSummary.rsi14 ?? "—"}; ATR ${tfSummary.atr14 ?? "—"}.`
        : "এই টাইমফ্রেমে পর্যাপ্ত ক্যান্ডেল ডেটা নেই।";

      const riskReviewText = [
        riskItem ? `Risk Officer (${riskItem.decision}): ${riskItem.reason}` : "",
        verdictItem ? `Council (${verdictItem.decision}): ${verdictItem.reason}` : "",
      ].filter(Boolean).join(" | ") || "কাউন্সিল/রিস্ক রিভিউ নেই।";

      const mgmtText = [
        mg?.args?.reason || mg?.result?.reason || "",
        execLabel,
      ].filter(Boolean).join(" · ");

      return {
        instrument: inst,
        bid: cycleWatch[inst]?.bid ?? liveWatch.bid ?? a.entry ?? null,
        news_bias: newsBias,
        news_reason: newsReason,
        timeframe: activeTf,
        setup: primary ? `${a.direction || "SETUP"} ${a.timeframe || activeTf}` : (reasonText ? "Skipped" : `${tfSummary.trend || "7-TF"} ${activeTf}`),
        decision,
        is_eligible: !skipReason && !liveWatch.skip_reason && hasCandles,
        entry: a.entry ?? null,
        sl: a.stop_loss ?? null,
        tp: a.take_profit ?? null,
        rsi: tfSummary.rsi14 != null ? String(tfSummary.rsi14) : "—",
        candles: candlesByTf[activeTf] || [],
        tech_reason: a.reason || reasonText || technicalData,
        risk_reason: riskReviewText,
        mgmt_reason: mgmtText,
      };
    });
  }

  function renderWatchlist(rows) {
    const tbody = $("watchlistBody");
    if (!tbody) return;
    let eligibleCount = 0;

    setHtml(tbody, rows.map((r, idx) => {
      if (r.is_eligible) eligibleCount++;
      const biasCls = r.news_bias === "BULLISH" ? "tag-bull" : r.news_bias === "BEARISH" ? "tag-bear" : "tag-neut";
      const decCls = r.decision.includes("OPEN") ? "tag-bull" : (r.decision === "VETO" || r.decision === "REJECTED") ? "tag-bear" : (r.decision === "SKIP" || r.decision === "NO DATA") ? "tag-warn" : "tag-neut";
      const selCls = idx === ui.selectedIdx ? "selected" : "";
      return `<tr class="${selCls}" data-idx="${idx}">
        <td class="mono"><strong>${escapeHtml(r.instrument)}</strong></td>
        <td class="mono">${r.bid != null ? escapeHtml(fmtPrice(r.bid)) : "—"}</td>
        <td><span class="tag ${biasCls}">${escapeHtml(r.news_bias)}</span></td>
        <td>${escapeHtml(r.setup)}</td>
        <td><span class="tag ${decCls}">${escapeHtml(r.decision)}</span></td>
      </tr>`;
    }).join(""));

    setText("watchlistEligibleBadge", `${eligibleCount} / ${rows.length} eligible`);
  }

  async function loadCandles(inst) {
    if (!inst) return;
    const sched = ui.realState?.scheduler || {};
    // Refetch when the instrument or scan changes, and every 5s while a cycle is still loading candles.
    const tick = sched.current_cycle_id ? Math.floor(Date.now() / 5000) : 0;
    const stamp = [inst, sched.last_scan_time || "", sched.current_stage || "", tick].join("|");
    if (ui.candlesStamp === stamp) return;
    ui.candlesStamp = stamp;
    try {
      const data = await apiGet(`/api/candles?instrument=${encodeURIComponent(inst)}`);
      ui.candles[inst] = data.candles || {};
      if (ui.watchlistOrder[ui.selectedIdx] === inst) renderTradeBrief(getActiveRows());
    } catch (_) {
      ui.candlesStamp = "";
    }
  }

  function renderTradeBrief(rows) {
    if (!rows.length) return;
    const total = rows.length;
    ui.selectedIdx = ((ui.selectedIdx % total) + total) % total;
    const r = rows[ui.selectedIdx];

    $("briefInstrument").textContent = r.instrument;
    $("briefTimeframe").textContent = r.timeframe || "15m";
    $("briefDecisionPill").textContent = r.decision;
    $("briefCounter").textContent = `${ui.selectedIdx + 1} / ${total}`;

    document.querySelectorAll("#tfTabs .tf-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tf === r.timeframe);
    });

    $("briefEntry").textContent = r.entry != null ? fmtPrice(r.entry) : "—";
    $("briefSl").textContent = r.sl != null ? fmtPrice(r.sl) : "—";
    $("briefTp").textContent = r.tp != null ? fmtPrice(r.tp) : "—";
    $("briefRsi").textContent = r.rsi || "—";

    $("briefNewsReason").textContent = r.news_reason || "—";
    $("briefTechReason").textContent = r.tech_reason || "—";
    $("briefRiskReason").textContent = r.risk_reason || "—";
    $("briefMgmtReason").textContent = r.mgmt_reason || "—";

    loadCandles(r.instrument);
    const candles = r.candles || [];
    const lastCandle = candles[candles.length - 1];
    const chartSig = [
      r.instrument, r.timeframe, r.entry, r.sl, r.tp, r.bid, candles.length,
      lastCandle ? JSON.stringify(lastCandle) : "",
    ].join("|");
    if (window.TraderChart && chartSig !== ui.chartSig) {
      ui.chartSig = chartSig;
      window.TraderChart.update({
        instrument: r.instrument,
        entry: r.entry,
        sl: r.sl,
        tp: r.tp,
        timeframe: r.timeframe,
        fallbackPrice: r.bid || 1.095,
        candles: r.candles || [],
        syntheticAllowed: false,
      });
    }
  }

  function stepBrief(delta) {
    ui.selectedTf = null;
    const rows = getActiveRows();
    const total = rows.length || 24;
    ui.selectedIdx = (ui.selectedIdx + delta + total) % total;
    const refreshed = getActiveRows();
    renderWatchlist(refreshed);
    renderTradeBrief(refreshed);
  }

  function renderPositions(positions, currency = "USD") {
    const tbody = $("positionsBody");
    if (!tbody) return;
    $("positionsBadge").textContent = `${positions.length} open`;
    if (!positions.length) {
      setHtml(tbody, `<tr><td colspan="7" class="text-muted">No open positions</td></tr>`);
      return;
    }
    setHtml(tbody, positions.map((p) => {
      const pnl = Number(p.pnl ?? p.profitLoss ?? 0);
      const pnlCls = pnl >= 0 ? "text-lime" : "text-red";
      return `<tr>
        <td class="mono">${escapeHtml(p.dealId || p.deal_id || "—")}</td>
        <td class="mono"><strong>${escapeHtml(p.instrument || p.epic || "—")}</strong></td>
        <td class="mono">${escapeHtml(p.direction || "—")}</td>
        <td class="mono">${escapeHtml(p.size ?? "—")}</td>
        <td class="mono">${fmtPrice(p.entry_price ?? p.entryLevel ?? p.level)}</td>
        <td class="mono">${fmtPrice(p.stopLevel ?? p.stop_level)} / ${fmtPrice(p.limitLevel ?? p.limit_level)}</td>
        <td class="mono ${pnlCls}">${fmtMoney(pnl, currency)}</td>
      </tr>`;
    }).join(""));
  }

  function renderActivity(items, errors) {
    const list = $("activityList");
    const errBadge = $("errCountBadge");
    if (errBadge) errBadge.textContent = String((errors || []).length);
    if (!list) return;
    const source = ui.logFilter === "errors" ? (errors || []) : (items || []);
    if (!source.length) {
      setHtml(list, `<div class="activity-item"><span class="activity-time">—</span><span>${ui.logFilter === "errors" ? "No errors or warnings recorded." : "No activity recorded yet."}</span></div>`);
      return;
    }
    setHtml(list, source.slice(0, 50).map((it) => {
      const lvl = it.level || "INFO";
      const cls = lvl === "ERROR" ? "text-red" : lvl === "WARN" ? "text-amber" : "text-lime";
      return `<div class="activity-item">
        <span class="activity-time">${escapeHtml(fmtTime(it.timestamp_utc || it.timestamp || it.created_at))}</span>
        <div><span class="mono ${cls}">[${escapeHtml(lvl)}]</span> ${escapeHtml(it.message || it.summary || "")}</div>
      </div>`;
    }).join(""));
  }

  function updateCountdownDisplay(nextScanTs) {
    if (!nextScanTs) {
      $("kpiCountdown").textContent = "Next: —";
      return;
    }
    const diff = Math.max(0, Math.floor(Number(nextScanTs) - Date.now() / 1000));
    const m = Math.floor(diff / 60);
    const s = diff % 60;
    $("kpiCountdown").textContent = `Next: ${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function renderAll() {
    const st = ui.realState;
    if (!st) return;
    if (Array.isArray(st.watchlist_order) && st.watchlist_order.length) ui.watchlistOrder = st.watchlist_order;

    const mode = String(st.mode || "observe").toLowerCase();
    document.querySelectorAll(".mode-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === mode));

    const acct = st.account || {};
    const connected = Boolean(acct.connected);
    $("connPill").textContent = connected ? "CONNECTED" : "UNAVAILABLE";
    $("connPill").className = `pill pill-conn ${connected ? "ok" : "err"}`;

    const sched = st.scheduler || {};
    const schedState = String(sched.state || "idle").toLowerCase();
    $("schedPill").textContent = schedState.toUpperCase();
    $("schedPill").className = `pill pill-sched ${schedState}`;
    setButtonState(schedState);
    if ($("btnSchedRunOnce")) $("btnSchedRunOnce").disabled = schedState === "running" || Boolean(sched.current_cycle_id);

    const cur = acct.currency || "USD";
    const bal = acct.balance ?? acct.deposit;
    const eq = acct.equity ?? bal;
    const positions = st.positions || [];
    const floatPnl = acct.floating_pnl ?? positions.reduce((a, p) => a + Number(p.pnl || 0), 0);
    const realized = acct.realized_pnl_utc_day ?? 0;

    $("kpiBalance").textContent = connected ? fmtMoney(bal, cur) : "Unavailable";
    $("kpiCurrency").textContent = cur;
    $("kpiEquity").textContent = connected ? fmtMoney(eq, cur) : "Unavailable";
    $("kpiAvailable").textContent = connected ? `Avail: ${fmtMoney(acct.available, cur)}` : "No broker session";
    $("kpiFloatingPnl").textContent = fmtMoney(floatPnl, cur);
    $("kpiFloatingPnl").className = `kpi-value mono ${Number(floatPnl) >= 0 ? "text-lime" : "text-red"}`;
    $("kpiOpenCount").textContent = `${positions.length} open`;
    $("kpiRealizedPnl").textContent = fmtMoney(realized, cur);
    $("kpiAccountId").textContent = `Account: ${acct.account_id || "—"}`;
    $("kpiLastScan").textContent = fmtTime(sched.last_scan_time);
    updateCountdownDisplay(sched.next_scan_time);

    const settings = st.settings || {};
    if (document.activeElement?.tagName !== "INPUT") {
      if (settings.scan_interval_minutes != null) $("inputInterval").value = settings.scan_interval_minutes;
      if (settings.management_interval_minutes != null) $("inputManagementInterval").value = settings.management_interval_minutes;
      if (settings.max_concurrent_trades != null) $("inputMaxTrades").value = settings.max_concurrent_trades;
      if (settings.max_risk_percent != null) $("inputMaxRisk").value = settings.max_risk_percent;
    }

    const maxTrades = Number(settings.max_concurrent_trades || 3);
    const maxRisk = Number(settings.max_risk_percent || 2);
    const parkedDeals = new Set((acct.closed_market_deals || []).map(String));
    const usedSlots = positions.filter((p) => !parkedDeals.has(String(p.deal_id || p.dealId || ""))).length;
    const usedRisk = Number(acct.used_risk_percent ?? 0);
    $("slotsUsageText").textContent = `${usedSlots} / ${maxTrades}${parkedDeals.size ? ` · ${parkedDeals.size} market-closed` : ""}`;
    $("slotsUsageText").title = parkedDeals.size
      ? `${parkedDeals.size} position(s) temporarily parked while their market is closed`
      : "";
    $("slotsMeterFill").style.width = `${Math.min(100, (usedSlots / Math.max(1, maxTrades)) * 100)}%`;
    $("slotsMeterFill").classList.toggle("danger", usedSlots >= maxTrades);
    $("riskUsageText").textContent = `${usedRisk.toFixed(2)}% / ${maxRisk}%`;
    $("riskMeterFill").style.width = `${Math.min(100, (usedRisk / Math.max(0.1, maxRisk)) * 100)}%`;
    $("riskMeterFill").classList.toggle("danger", usedRisk >= maxRisk);

    updateStageUI(buildStageMapFromReal(st));
    renderCouncilRoom(st);
    const rows = getActiveRows();
    renderWatchlist(rows);
    renderTradeBrief(rows);
    renderPositions(positions, cur);
    renderActivity(st.activity || [], st.errors || []);
  }

  function setOnline(online) {
    if (ui.online === online) return;
    ui.online = online;
    if (!online) {
      setText("connPill", "DASHBOARD OFFLINE");
      $("connPill").className = "pill pill-conn err";
      showToast("Lost connection to the bot server — retrying…", "error");
    } else {
      showToast("Reconnected to the bot server", "success");
    }
  }

  async function refreshRealState() {
    if (ui.inFlight) {
      // A caller wants fresh data while a poll is in the air: run once more right after it lands.
      ui.again = true;
      return;
    }
    ui.inFlight = true;
    try {
      const res = await fetch("/api/state?lite=1", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = await res.text();
      const wasOffline = !ui.online;
      setOnline(true);
      if (text !== ui.lastStateText || wasOffline) {
        ui.lastStateText = text;
        const data = JSON.parse(text);
        const previousCycle = ui.realState?.scheduler?.current_cycle_id;
        ui.realState = data;
        const currentCycle = data?.scheduler?.current_cycle_id;
        if (previousCycle && !currentCycle && data?.last_cycle?.cycle_id === previousCycle) {
          if (data.last_cycle.status === "error") showToast("Scan finished with errors — check Debug Console", "error");
          else if (data.last_cycle.status === "no_eligible") showToast("Scan finished — no eligible instruments", "warn");
          else showToast("Scan & Trade Council complete", "success");
        }
        renderAll();
      } else if (ui.lastActiveStage) {
        selectStage(ui.selectedStage);
      }
    } catch (_) {
      setOnline(false);
    } finally {
      ui.inFlight = false;
      if (ui.again) {
        ui.again = false;
        await refreshRealState();
      }
    }
  }

  function schedulePoll() {
    clearTimeout(ui.pollTimer);
    const sched = ui.realState?.scheduler || {};
    const busy = Boolean(sched.current_cycle_id || sched.current_stage);
    const delay = document.hidden ? 10000 : busy ? 1000 : 2500;
    ui.pollTimer = setTimeout(async () => {
      await refreshRealState();
      schedulePoll();
    }, delay);
  }

  function bindEvents() {
    async function switchMode(target, confirmText) {
      document.querySelectorAll(".mode-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === target));
      if (ui.realState) ui.realState.mode = target;
      const payload = { bot_mode: target };
      if (confirmText) payload.confirm = confirmText;
      try {
        const res = await apiPost("/api/mode", payload);
        showToast(res.message || `Switched to ${target.toUpperCase()}`, "success");
        refreshRealState();
      } catch (err) {
        showToast("Mode switch failed: " + (err.message || err), "error");
        refreshRealState();
      }
    }

    document.querySelectorAll(".mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.mode;
        const current = String(ui.realState?.mode || "observe").toLowerCase();
        if (target === current) return;
        if (target === "live") {
          $("liveConfirmInput").value = "";
          $("liveModal").classList.remove("hidden");
          setTimeout(() => $("liveConfirmInput").focus(), 40);
          return;
        }
        showToast(`Switching to ${target.toUpperCase()}...`, "info");
        switchMode(target);
      });
    });

    if ($("btnLiveCancel")) $("btnLiveCancel").addEventListener("click", () => $("liveModal").classList.add("hidden"));
    if ($("btnLiveConfirm")) {
      $("btnLiveConfirm").addEventListener("click", async () => {
        if ($("liveConfirmInput").value.trim().toUpperCase() !== "LIVE") {
          showToast("Please type LIVE to confirm.", "warn");
          return;
        }
        $("liveModal").classList.add("hidden");
        await switchMode("live", "LIVE");
      });
    }

    $("btnReducedMotion").addEventListener("click", async () => {
      const next = !ui.reducedMotion;
      applyReducedMotion(next);
      try { await apiPost("/api/settings", { reduced_motion: next }); } catch (_) {}
    });

    document.querySelectorAll(".stage-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        selectStage(chip.dataset.stage);
        if (window.Constellation3D) window.Constellation3D.flyToStage(chip.dataset.stage);
      });
    });

    document.querySelectorAll("#tfTabs .tf-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        ui.selectedTf = btn.dataset.tf;
        const rows = getActiveRows();
        renderTradeBrief(rows);
      });
    });

    [$("btnLogAll"), $("btnLogErr")].forEach((btn) => {
      if (!btn) return;
      btn.addEventListener("click", () => {
        ui.logFilter = btn.dataset.logfilter;
        $("btnLogAll").classList.toggle("active", ui.logFilter === "all");
        $("btnLogErr").classList.toggle("active", ui.logFilter === "errors");
        renderActivity(ui.realState?.activity || [], ui.realState?.errors || []);
      });
    });

    $("watchlistBody").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-idx]");
      if (!tr) return;
      ui.selectedIdx = Number(tr.dataset.idx);
      ui.selectedTf = null;
      const rows = getActiveRows();
      renderWatchlist(rows);
      renderTradeBrief(rows);
    });

    $("btnBriefPrev").addEventListener("click", () => stepBrief(-1));
    $("btnBriefNext").addEventListener("click", () => stepBrief(1));

    document.addEventListener("keydown", (e) => {
      if (e.target && ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
      if (e.key === "ArrowLeft") stepBrief(-1);
      if (e.key === "ArrowRight") stepBrief(1);
    });

    $("btnSchedStart").addEventListener("click", async () => {
      const paused = String(ui.realState?.scheduler?.state || "") === "paused";
      try {
        await apiPost("/api/scheduler", { action: paused ? "resume" : "start" });
        await refreshRealState();
        showToast(paused ? "Scheduler resumed" : "Scheduler started", "success");
      } catch (err) {
        showToast("Could not start scheduler: " + (err.message || err), "error");
      }
    });

    $("btnSchedPause").addEventListener("click", async () => {
      try {
        await apiPost("/api/scheduler", { action: "pause" });
        await refreshRealState();
        showToast("Scheduler paused", "warn");
      } catch (err) {
        showToast("Could not pause scheduler: " + (err.message || err), "error");
      }
    });

    $("btnSchedRunOnce").addEventListener("click", async () => {
      showToast("Manual scan started — watch the 6 planets illuminate...", "info");
      try {
        await apiPost("/api/scheduler", { action: "run_once" });
        await refreshRealState();
      } catch (err) {
        showToast("Scan failed: " + (err.message || err), "error");
      }
    });

    $("limitsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiPost("/api/settings", {
          scan_interval_minutes: Number($("inputInterval").value),
          management_interval_minutes: Number($("inputManagementInterval").value),
          max_concurrent_trades: Number($("inputMaxTrades").value),
          max_risk_percent: Number($("inputMaxRisk").value),
        });
        await refreshRealState();
        showToast("Limits applied cleanly", "success");
      } catch (err) {
        showToast("Failed to update settings: " + (err.message || err), "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      applyReducedMotion(true);
    }
    bindEvents();
    refreshRealState().then(schedulePoll);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshRealState().then(schedulePoll);
    });
    if (window.Constellation3D) {
      window.Constellation3D.init($("constellation3dCanvas"), selectStage);
      window.addEventListener("resize", () => window.Constellation3D.resize());
      if ($("btn3dZoomIn")) $("btn3dZoomIn").addEventListener("click", () => window.Constellation3D.zoomBy(0.78));
      if ($("btn3dZoomOut")) $("btn3dZoomOut").addEventListener("click", () => window.Constellation3D.zoomBy(1.28));
      if ($("btn3dReset")) $("btn3dReset").addEventListener("click", () => window.Constellation3D.resetView());
    }
    setInterval(() => {
      if (ui.realState?.scheduler?.next_scan_time) updateCountdownDisplay(ui.realState.scheduler.next_scan_time);
    }, 1000);
  });
})();
