"use strict";

const BANDS = [
  { key: "<=10", title: "RSI 10以下の銘柄", id: "band-le10" },
  { key: "10-15", title: "RSI 10〜15の銘柄", id: "band-10-15" },
  { key: "15-20", title: "RSI 15〜20の銘柄", id: "band-15-20" },
];

function fmtVol(v) {
  if (v == null) return "";
  return "出来高 " + v.toLocaleString("ja-JP");
}
function fmtChange(c) {
  if (c == null) return "";
  const cls = c < 0 ? "down" : c > 0 ? "up" : "";
  const sign = c > 0 ? "+" : "";
  return `<span class="change ${cls}">${sign}${c.toFixed(2)}%</span>`;
}

function fmtPrice(v) {
  return v.toLocaleString("ja-JP", { maximumFractionDigits: 1 });
}
function niceStep(raw) {
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const m = raw / p;
  if (m <= 1) return p;
  if (m <= 2) return 2 * p;
  if (m <= 2.5) return 2.5 * p;
  if (m <= 5) return 5 * p;
  return 10 * p;
}
function fmtDateTick(iso, kind, isFirst) {
  const [y, m, d] = iso.split("-").map(Number);
  if (kind === "weekly") return `${y}/${m}`;
  return isFirst ? `${y}/${m}/${d}` : `${m}/${d}`;
}

function drawChart(canvas, points, volumes, kind) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || points.length < 2) return;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const closes = points.map(p => p[1]);
  const min = Math.min(...closes), max = Math.max(...closes);
  const pad = (max - min) * 0.08 || 1;
  const lo = min - pad, hi = max + pad;

  // --- layout: Y labels on the left, date labels along the bottom ---
  const axisFont = "10px 'Noto Sans Mono',monospace";
  ctx.font = axisFont;
  const yStep = niceStep((hi - lo) / 4);
  const yTicks = [];
  for (let v = Math.ceil(lo / yStep) * yStep; v <= hi; v += yStep) yTicks.push(v);
  if (!yTicks.length) yTicks.push(lo, hi);
  const yLabelW = Math.max(...yTicks.map(v => ctx.measureText(fmtPrice(v)).width));
  const padL = Math.ceil(yLabelW) + 8;   // room for price labels (never clipped)
  const padR = 6;
  const padT = 6;
  const xAxisH = 18;                      // room for date labels
  const plotW = w - padL - padR;
  const plotH = h - padT - xAxisH;
  const volH = volumes ? Math.round(plotH * 0.18) : 0;
  const priceH = plotH - volH;
  const plotBottom = padT + plotH;
  const X = i => padL + (i / (closes.length - 1)) * plotW;
  const Y = v => padT + (1 - (v - lo) / (hi - lo)) * priceH;

  // --- X ticks: ~5-6 evenly spaced points, first and last included ---
  const target = w < 480 ? 5 : 6;
  const tickCount = Math.min(target, closes.length);
  const xIdx = [];
  for (let k = 0; k < tickCount; k++) {
    const i = Math.round(k * (closes.length - 1) / (tickCount - 1));
    if (!xIdx.length || xIdx[xIdx.length - 1] !== i) xIdx.push(i);
  }

  // --- gridlines (behind everything) ---
  ctx.lineWidth = 1;
  // horizontal gridlines + price labels
  ctx.strokeStyle = "#e3e9f1";
  ctx.fillStyle = "#5b6b82";
  ctx.textAlign = "right"; ctx.textBaseline = "middle";
  for (const v of yTicks) {
    const y = Math.round(Y(v)) + 0.5;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + plotW, y); ctx.stroke();
    ctx.fillText(fmtPrice(v), padL - 5, Y(v));
  }
  // vertical gridlines aligned with the date ticks
  ctx.strokeStyle = "#e9eef5";
  for (const i of xIdx) {
    const x = Math.round(X(i)) + 0.5;
    ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, plotBottom); ctx.stroke();
  }
  // baseline under the plot
  ctx.strokeStyle = "#c9d3e0";
  ctx.beginPath();
  ctx.moveTo(padL, plotBottom + 0.5); ctx.lineTo(padL + plotW, plotBottom + 0.5);
  ctx.stroke();

  // --- volume bars ---
  if (volumes) {
    const vmax = Math.max(...volumes.map(v => v || 0), 1);
    ctx.fillStyle = "rgba(37,99,235,.35)";
    const bw = Math.max(1, plotW / closes.length - 1);
    volumes.forEach((v, i) => {
      if (!v) return;
      const bh = (v / vmax) * volH;
      ctx.fillRect(X(i) - bw / 2, plotBottom - bh, bw, bh);
    });
  }

  // --- price line + light area fill ---
  const rising = closes[closes.length - 1] >= closes[0];
  const lineColor = rising ? "#059669" : "#dc2626";
  ctx.beginPath();
  closes.forEach((c, i) => { i ? ctx.lineTo(X(i), Y(c)) : ctx.moveTo(X(i), Y(c)); });
  ctx.strokeStyle = lineColor; ctx.lineWidth = 1.8; ctx.stroke();
  ctx.lineTo(X(closes.length - 1), padT + priceH);
  ctx.lineTo(X(0), padT + priceH);
  ctx.closePath();
  ctx.fillStyle = rising ? "rgba(5,150,105,.08)" : "rgba(220,38,38,.08)";
  ctx.fill();

  // --- date labels (clamped so they never clip at the edges) ---
  ctx.fillStyle = "#5b6b82";
  ctx.textAlign = "left"; ctx.textBaseline = "top";
  let prevLabel = "";
  xIdx.forEach((i, k) => {
    const label = fmtDateTick(points[i][0], kind, k === 0);
    if (label === prevLabel) return; // avoid duplicate labels (weekly)
    prevLabel = label;
    const tw = ctx.measureText(label).width;
    let x = X(i) - tw / 2;
    x = Math.max(0, Math.min(x, w - tw));
    ctx.fillText(label, x, plotBottom + 4);
  });
}

function drawSpark(canvas, values) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || values.length < 2) return;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr);
  const min = Math.min(...values), max = Math.max(...values), span = (max - min) || 1;
  ctx.strokeStyle = "#059669"; ctx.lineWidth = 1.6; ctx.beginPath();
  values.forEach((v, i) => {
    const x = (i / (values.length - 1)) * (w - 4) + 2;
    const y = 3 + (1 - (v - min) / span) * (h - 6);
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.stroke();
}

function stockDetail(s) {
  const shape = s.shape
    ? `<h4>チャート形状：${s.shape.label}</h4><p>5日騰落率 ${s.shape.change5}% ／ 20日騰落率 ${s.shape.change20}% ／ 直近20日安値からの戻り ${s.shape.rebound_from_low}%</p>`
    : `<h4>チャート形状</h4><p class="nodata">価格履歴データを取得できなかったため、形状判定とチャートは表示できません。</p>`;
  const chart = (s.daily && s.daily.length > 1)
    ? `<div class="tabs"><button class="tab active" data-t="daily">日足（約6か月）</button><button class="tab" data-t="weekly">週足（約2年）</button></div><canvas class="chart"></canvas><p class="stats mono"></p>`
    : "";
  return `<h4>リスク判定：${s.risk.label}</h4><p>${s.risk.basis}</p>${shape}${chart}`;
}

function render(data) {
  document.getElementById("meta").textContent =
    `レポート日: ${data.report_date} ／ 該当 ${data.count}銘柄 ／ 生成: ${data.generated_at.replace("T", " ").slice(0, 16)}`;
  const wrap = document.getElementById("bands");
  wrap.innerHTML = "";
  for (const band of BANDS) {
    const list = data.stocks.filter(s => s.band === band.key);
    if (!list.length) continue;
    const sec = document.createElement("section");
    sec.className = "band";
    sec.id = band.id;
    sec.innerHTML = `<h2>${band.title} <span class="count">${list.length}銘柄</span></h2>`;
    for (const s of list) {
      const el = document.createElement("div");
      el.className = "stock";
      const shapeBadge = s.shape ? `<span class="badge shape">${s.shape.label}</span>` : "";
      el.innerHTML = `
        <button class="stock-row" aria-expanded="false">
          <span class="code">${s.code}</span>
          <span class="name">${s.name}</span>
          <span class="badge ${s.risk.level}">${s.risk.label}</span>
          ${shapeBadge}
          <span class="rsi"><small>RSI</small> ${s.rsi}</span>
          <span class="price">${s.close != null ? s.close.toLocaleString("ja-JP") + "円" : "-"}</span>
          ${fmtChange(s.change)}
          <span class="vol">${fmtVol(s.volume)}</span>
          <span class="caret">▾</span>
        </button>
        <div class="detail">${stockDetail(s)}</div>`;
      const row = el.querySelector(".stock-row");
      const detail = el.querySelector(".detail");
      row.addEventListener("click", () => {
        const open = detail.classList.toggle("open");
        row.setAttribute("aria-expanded", open);
        el.querySelector(".caret").textContent = open ? "▴" : "▾";
        if (open) setupChart(el, s);
      });
      sec.appendChild(el);
    }
    wrap.appendChild(sec);
  }
  renderRebounds(data);
}

function setupChart(el, s) {
  const canvas = el.querySelector("canvas.chart");
  if (!canvas) return;
  const stats = el.querySelector(".stats");
  const show = (kind) => {
    if (kind === "daily") {
      drawChart(canvas, s.daily, s.daily.map(p => p[2]), "daily");
      const f = s.daily[0], l = s.daily[s.daily.length - 1];
      stats.textContent = `${f[0]} 〜 ${l[0]} ／ 期間騰落 ${(((l[1] / f[1]) - 1) * 100).toFixed(2)}%`;
    } else {
      drawChart(canvas, s.weekly, null, "weekly");
      const f = s.weekly[0], l = s.weekly[s.weekly.length - 1];
      stats.textContent = s.weekly.length > 1 ? `${f[0]} 〜 ${l[0]} ／ 期間騰落 ${(((l[1] / f[1]) - 1) * 100).toFixed(2)}%` : "週足データなし";
    }
    el.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.t === kind));
  };
  el.querySelectorAll(".tab").forEach(b => b.addEventListener("click", () => show(b.dataset.t)));
  requestAnimationFrame(() => show("daily"));
}

function reboundDetail(r) {
  if (r.daily && r.daily.length > 1) {
    return `<div class="tabs"><button class="tab active" data-t="daily">日足（約6か月）</button><button class="tab" data-t="weekly">週足（約2年）</button></div><canvas class="chart"></canvas><p class="stats mono"></p>`;
  }
  return `<p class="nodata">この銘柄はチャートデータを取得できませんでした。</p>`;
}

function renderRebounds(data) {
  const box = document.getElementById("rebounds");
  if (!data.rebounds || !data.rebounds.length) {
    box.innerHTML = `<div class="empty">現在 ${data.tracking_count}銘柄を追跡中です。底から5%以上切り返した銘柄が出ると、ここに記録されます（底の日から日が浅い期間は該当がありません）。</div>`;
    return;
  }
  box.innerHTML = "";
  for (const r of data.rebounds) {
    if (!r.weekly) r.weekly = [];
    const el = document.createElement("div");
    el.className = "rebound-item";
    el.innerHTML = `
      <button class="stock-row rebound-row" aria-expanded="false">
        <span class="code">${r.code}</span>
        <span class="name">${r.name}</span>
        <span class="rise">+${r.max_rise_pct}%</span>
        <span class="mono">底 ${r.bottom_date} ${r.bottom_close.toLocaleString("ja-JP")}円 (RSI ${r.bottom_rsi}) → 最高 ${r.peak_close.toLocaleString("ja-JP")}円</span>
        <span class="mono">現在 ${r.latest_change_pct}% ／ ${r.days_recorded}営業日記録 ／ ${r.status}</span>
        <canvas class="spark"></canvas>
        <span class="caret">▾</span>
      </button>
      <div class="rebound-progress"><div class="progress"><i style="width:${r.progress_pct}%"></i></div></div>
      <div class="detail">${reboundDetail(r)}</div>`;
    const row = el.querySelector(".rebound-row");
    const detail = el.querySelector(".detail");
    row.addEventListener("click", () => {
      const open = detail.classList.toggle("open");
      row.setAttribute("aria-expanded", open);
      el.querySelector(".caret").textContent = open ? "▴" : "▾";
      if (open) setupChart(el, r);
    });
    box.appendChild(el);
    requestAnimationFrame(() => drawSpark(el.querySelector("canvas.spark"), r.spark));
  }
}

fetch("data/data.json")
  .then(r => r.json())
  .then(render)
  .catch(e => { document.getElementById("meta").textContent = "データの読み込みに失敗しました: " + e; });
