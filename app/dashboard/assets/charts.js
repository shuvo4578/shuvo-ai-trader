/* Offline HTML5 Canvas Candlestick Chart for Trade Brief */
(function (global) {
  "use strict";

  const state = {
    candles: [],
    entry: null,
    sl: null,
    tp: null,
    instrument: "EURUSD",
    hoverIdx: -1,
  };

  function generateSyntheticCandles(seedPrice, count = 48) {
    const base = Number(seedPrice) > 0 ? Number(seedPrice) : 1.095;
    const vol = base * 0.0014;
    const out = [];
    let p = base * 0.992;
    let hash = 7;
    for (let i = 0; i < count; i++) {
      hash = (hash * 1103515245 + 12345) & 0x7fffffff;
      const r1 = ((hash % 1000) / 1000) - 0.48;
      hash = (hash * 1103515245 + 12345) & 0x7fffffff;
      const r2 = ((hash % 1000) / 1000);
      const o = p;
      const c = o + r1 * vol * 2.2;
      const h = Math.max(o, c) + r2 * vol;
      const l = Math.min(o, c) - (1 - r2) * vol;
      out.push({ o, h, l, c, t: `-${count - i}c` });
      p = c;
    }
    return out;
  }

  function normalizeCandles(raw, fallbackPrice, syntheticAllowed) {
    if (!Array.isArray(raw) || raw.length === 0) {
      return syntheticAllowed ? generateSyntheticCandles(fallbackPrice) : [];
    }
    return raw.slice(-60).map((c, idx) => {
      if (c.openPrice && c.closePrice) {
        return {
          o: Number(c.openPrice.bid ?? c.openPrice),
          h: Number(c.highPrice?.bid ?? c.highPrice ?? c.openPrice.bid),
          l: Number(c.lowPrice?.bid ?? c.lowPrice ?? c.openPrice.bid),
          c: Number(c.closePrice.bid ?? c.closePrice),
          t: c.snapshotTimeUTC ? String(c.snapshotTimeUTC).slice(11, 16) : `#${idx}`,
        };
      }
      return {
        o: Number(c.o ?? c.open ?? fallbackPrice ?? 1),
        h: Number(c.h ?? c.high ?? fallbackPrice ?? 1),
        l: Number(c.l ?? c.low ?? fallbackPrice ?? 1),
        c: Number(c.c ?? c.close ?? fallbackPrice ?? 1),
        t: c.t || `#${idx}`,
      };
    });
  }

  function formatPrice(val) {
    if (!Number.isFinite(val)) return "—";
    if (val >= 1000) return val.toFixed(2);
    if (val >= 10) return val.toFixed(3);
    return val.toFixed(5);
  }

  function draw() {
    const canvas = document.getElementById("tradeBriefChart");
    if (!canvas) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(280, Math.floor(rect.width));
    const h = Math.max(180, Math.floor(rect.height));
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // Clear background
    ctx.fillStyle = "#0a0d0b";
    ctx.fillRect(0, 0, w, h);

    const candles = state.candles;
    if (!candles.length) {
      ctx.fillStyle = "rgba(148,163,184,0.75)";
      ctx.font = "12px DM Mono, monospace";
      ctx.textAlign = "center";
      ctx.fillText("No real closed candles available", w / 2, h / 2);
      return;
    }

    const pad = { top: 14, right: 64, bottom: 20, left: 10 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    let minP = Infinity;
    let maxP = -Infinity;
    for (const c of candles) {
      if (c.l < minP) minP = c.l;
      if (c.h > maxP) maxP = c.h;
    }
    [state.entry, state.sl, state.tp].forEach((lvl) => {
      if (Number.isFinite(lvl) && lvl > 0) {
        if (lvl < minP) minP = lvl;
        if (lvl > maxP) maxP = lvl;
      }
    });
    const span = Math.max(maxP - minP, 1e-6);
    minP -= span * 0.08;
    maxP += span * 0.08;
    const yOf = (p) => pad.top + ((maxP - p) / (maxP - minP)) * plotH;

    // Subtle horizontal grid
    ctx.strokeStyle = "rgba(255,255,255,0.05)";
    ctx.lineWidth = 1;
    ctx.font = "10px 'DM Mono', monospace";
    ctx.fillStyle = "#8b968e";
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + (plotH / 4) * i;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      const priceVal = maxP - ((maxP - minP) / 4) * i;
      ctx.fillText(formatPrice(priceVal), w - pad.right + 5, y + 3);
    }

    // Horizontal level lines (Entry / SL / TP)
    const drawLevel = (val, color, label) => {
      if (!Number.isFinite(val) || val <= 0) return;
      const y = yOf(val);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = color;
      ctx.fillText(label, pad.left + 4, Math.max(12, y - 3));
    };
    drawLevel(state.entry, "#38bdf8", "ENTRY");
    drawLevel(state.sl, "#f43f5e", "SL");
    drawLevel(state.tp, "#bdff3c", "TP");

    // Candles
    const step = plotW / candles.length;
    const bodyW = Math.max(2, Math.min(9, step * 0.65));

    candles.forEach((c, i) => {
      const x = pad.left + i * step + step / 2;
      const up = c.c >= c.o;
      const color = up ? "#bdff3c" : "#f43f5e";
      const yH = yOf(c.h);
      const yL = yOf(c.l);
      const yO = yOf(c.o);
      const yC = yOf(c.c);

      ctx.strokeStyle = color;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(x, yH);
      ctx.lineTo(x, yL);
      ctx.stroke();

      ctx.fillStyle = color;
      const top = Math.min(yO, yC);
      const bh = Math.max(1.5, Math.abs(yC - yO));
      ctx.fillRect(x - bodyW / 2, top, bodyW, bh);
    });

    // Crosshair on hover
    if (state.hoverIdx >= 0 && state.hoverIdx < candles.length) {
      const x = pad.left + state.hoverIdx * step + step / 2;
      ctx.save();
      ctx.setLineDash([2, 3]);
      ctx.strokeStyle = "rgba(255,255,255,0.28)";
      ctx.beginPath();
      ctx.moveTo(x, pad.top);
      ctx.lineTo(x, h - pad.bottom);
      ctx.stroke();
      ctx.restore();
    }
  }

  function bindHover() {
    const canvas = document.getElementById("tradeBriefChart");
    const tooltip = document.getElementById("chartTooltip");
    if (!canvas || !tooltip) return;

    canvas.addEventListener("mousemove", (e) => {
      if (!state.candles.length) return;
      const rect = canvas.getBoundingClientRect();
      const padLeft = 10;
      const padRight = 64;
      const plotW = rect.width - padLeft - padRight;
      const relX = e.clientX - rect.left - padLeft;
      const idx = Math.floor((relX / plotW) * state.candles.length);
      if (idx < 0 || idx >= state.candles.length) {
        state.hoverIdx = -1;
        tooltip.classList.add("hidden");
        draw();
        return;
      }
      state.hoverIdx = idx;
      const c = state.candles[idx];
      tooltip.innerHTML =
        `<div>${c.t}</div>` +
        `<div>O: ${formatPrice(c.o)} H: ${formatPrice(c.h)}</div>` +
        `<div>L: ${formatPrice(c.l)} C: ${formatPrice(c.c)}</div>`;
      tooltip.style.left = Math.min(rect.width - 150, Math.max(8, e.clientX - rect.left + 12)) + "px";
      tooltip.style.top = "10px";
      tooltip.classList.remove("hidden");
      draw();
    });

    canvas.addEventListener("mouseleave", () => {
      state.hoverIdx = -1;
      tooltip.classList.add("hidden");
      draw();
    });
  }

  window.addEventListener("resize", draw);
  document.addEventListener("DOMContentLoaded", bindHover);

  global.TraderChart = {
    update(opts) {
      state.instrument = opts.instrument || "EURUSD";
      state.entry = opts.entry ? Number(opts.entry) : null;
      state.sl = opts.sl ? Number(opts.sl) : null;
      state.tp = opts.tp ? Number(opts.tp) : null;
      state.candles = normalizeCandles(
        opts.candles,
        opts.fallbackPrice,
        Boolean(opts.syntheticAllowed)
      );
      draw();
    },
    formatPrice,
  };
})(window);
