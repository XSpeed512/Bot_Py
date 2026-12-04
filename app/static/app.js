"use strict";

const TOKEN = document.querySelector('meta[name="app-token"]').content;
const $ = (id) => document.getElementById(id);

const STRATEGY_LABELS = {
  breakout: "Breakout", pullback_trend: "Pullback", mean_reversion: "Mean Reversion", trend_following: "Trend Following",
};
const strategyLabel = (name) => STRATEGY_LABELS[name] || name || "–";
const money = (v) => (v == null ? "–" : v.toLocaleString("it-IT", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const fixed = (v, d = 2) => (v == null ? "–" : v.toLocaleString("it-IT", { minimumFractionDigits: d, maximumFractionDigits: d }));
const percent = (v) => (v == null ? "–" : `${(v * 100).toFixed(1).replace(".", ",")}%`);
const signed = (v) => (v == null ? "–" : `${v > 0 ? "+" : ""}${money(v)}`);
const tone = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const shortTime = (v) => (v ? String(v).slice(0, 16).replace("T", " ") : "–");
const pf = (v) => (v == null ? "–" : fixed(v));

function esc(value) {
  const node = document.createElement("span");
  node.textContent = value == null ? "" : String(value);
  return node.innerHTML;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-App-Token": TOKEN },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "Risposta non valida dall'app.");
  return data;
}

function toast(text, isError = false) {
  const node = $("toast");
  node.textContent = text;
  node.className = isError ? "toast err" : "toast";
  node.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.hidden = true; }, isError ? 7000 : 3500);
}

function confirmAction(title, text, action) {
  const dialog = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-yes").textContent = action;
  // L'evento "close" può ritardare a finestra non visibile: si decide sul clic
  return new Promise((resolve) => {
    const finish = (answer) => {
      dialog.removeEventListener("click", onClick);
      dialog.removeEventListener("cancel", onCancel);
      dialog.close();
      resolve(answer);
    };
    const onClick = (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      event.preventDefault();
      finish(button.value === "yes");
    };
    const onCancel = (event) => {
      event.preventDefault();
      finish(false);
    };
    dialog.addEventListener("click", onClick);
    dialog.addEventListener("cancel", onCancel);
    dialog.showModal();
  });
}

function table(node, columns, rows, emptyText, rowAttrs) {
  if (!rows.length) {
    node.innerHTML = `<tbody><tr><td class="empty">${esc(emptyText)}</td></tr></tbody>`;
    return;
  }
  const head = columns.map((c) => `<th class="${c.num ? "num" : ""}">${esc(c.label)}</th>`).join("");
  const body = rows.map((row, index) => {
    const cells = columns.map((c) => {
      const cls = [c.num ? "num" : "", c.tone ? tone(c.tone(row)) : ""].join(" ").trim();
      return `<td class="${cls}">${esc(c.value(row))}</td>`;
    }).join("");
    return `<tr ${rowAttrs ? rowAttrs(row, index) : ""}>${cells}</tr>`;
  }).join("");
  node.innerHTML = `<thead><tr>${head}</tr></thead><tbody>${body}</tbody>`;
}

/* ── Navigazione ─────────────────────────────── */
const PAGES = ["dashboard", "trade", "strategie", "backtest"];
const LOADERS = { dashboard: refreshDashboard, trade: loadTrades, strategie: loadStrategies, backtest: loadBacktest };
let currentPage = "dashboard";

function showPage() {
  const wanted = location.hash.slice(1);
  currentPage = PAGES.includes(wanted) ? wanted : "dashboard";
  PAGES.forEach((name) => { $(`page-${name}`).hidden = name !== currentPage; });
  document.querySelectorAll(".topbar nav a").forEach((a) => {
    const on = a.dataset.page === currentPage;
    a.classList.toggle("on", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  LOADERS[currentPage]();
}
window.addEventListener("hashchange", showPage);

/* ── Stato ───────────────────────────────────── */
let status = null;

function blockText(s) {
  if (s.kill_switch) return "bloccate, kill switch";
  if (!s.running) return "–";
  return s.block_reason ? `bloccate: ${s.block_reason}` : "consentite";
}

function renderStatus(s) {
  status = s;
  const box = $("st-bot");
  let text = "Bot fermo", cls = "state";
  if (s.stopping && s.running) { text = "Arresto in corso"; cls = "state warn"; }
  else if (s.running && s.stale) { text = "Bot bloccato"; cls = "state bad"; }
  else if (s.running) { text = s.paper ? "Bot attivo, paper" : "Bot attivo"; cls = "state ok"; }
  box.className = cls;
  box.lastElementChild.textContent = text;

  const account = s.account;
  $("st-mt5").textContent = account ? "collegato" : "non raggiungibile";
  $("st-mt5").className = account ? "" : "neg";
  $("st-account").textContent = account ? `${account.dataset} 1:${account.leverage}` : "–";
  const balance = account ? account.balance : s.balance;
  const equity = account ? account.equity : s.equity;
  const currency = account ? ` ${account.currency}` : "";
  $("st-balance").textContent = balance == null ? "–" : money(balance) + currency;
  $("st-equity").textContent = equity == null ? "–" : money(equity) + currency;
  $("st-today").textContent = signed(s.today_pnl);
  $("st-today").className = tone(s.today_pnl);
  $("st-block").textContent = blockText(s);
  $("st-block").className = s.kill_switch || s.block_reason ? "neg" : "";
  $("st-beat").textContent = s.heartbeat_age == null ? "–" : `${Math.round(s.heartbeat_age)} s fa`;

  $("btn-start").disabled = s.running || s.supervised;
  $("btn-start").textContent = s.paper_app ? "Avvia in paper" : "Avvia";
  $("btn-stop").disabled = !(s.running || s.supervised) || s.stopping;
  $("btn-kill").classList.toggle("on", s.kill_switch);
  $("btn-kill").textContent = s.kill_switch ? "Riattiva entrate" : "Kill switch";
  let note = "";
  if (s.kill_switch) note = "Kill switch attivo: niente nuove entrate. Le posizioni aperte restano aperte.";
  else if (s.running && !s.supervised) note = "Avviato fuori dall'app, senza riavvio automatico.";
  else if (s.running) note = "Chiudere questa finestra non ferma il bot.";
  $("cmd-note").textContent = note;

  const chip = $("freeze-chip");
  if (s.freeze.known && s.freeze.unchanged) {
    chip.textContent = "Configurazione congelata";
    chip.className = "freeze ok";
  } else if (s.freeze.known) {
    chip.textContent = "Configurazione cambiata";
    chip.className = "freeze bad";
    chip.title = s.freeze.changed.join(", ");
  } else {
    chip.textContent = "";
    chip.className = "freeze";
  }
}

async function refreshStatus() {
  try {
    renderStatus(await api("/api/status"));
  } catch (error) {
    $("st-bot").className = "state bad";
    $("st-bot").lastElementChild.textContent = "App non raggiungibile";
  }
}

/* ── Comandi ─────────────────────────────────── */
function bindCommand(id, handler) {
  $(id).addEventListener("click", async () => {
    try {
      await handler();
      await refreshStatus();
    } catch (error) {
      toast(error.message, true);
    }
  });
}

bindCommand("btn-start", async () => {
  const account = status && status.account ? status.account.dataset : "sconosciuto";
  const paper = status && status.paper_app;
  const text = paper
    ? "Il bot parte in paper mode: nessun ordine viene inviato."
    : `Il bot parte sul conto ${account} e può aprire ordini.`;
  if (await confirmAction("Avviare il bot?", text, "Avvia")) {
    await api("/api/bot/start", {});
    toast("Avvio richiesto: il primo battito arriva in pochi secondi.");
  }
});
bindCommand("btn-stop", async () => {
  if (await confirmAction("Fermare il bot?", "Le posizioni aperte restano sul broker con stop e target, ma break-even e trailing si fermano.", "Ferma")) {
    await api("/api/bot/stop", {});
    toast("Arresto richiesto.");
  }
});
bindCommand("btn-kill", async () => {
  const active = !(status && status.kill_switch);
  const text = active
    ? "Blocca le nuove entrate. Non chiude le posizioni aperte e resta attivo anche dopo un riavvio."
    : "Il bot torna a poter aprire nuovi trade.";
  if (await confirmAction(active ? "Attivare il kill switch?" : "Riattivare le entrate?", text, active ? "Attiva" : "Riattiva")) {
    await api("/api/bot/kill-switch", { active });
  }
});
bindCommand("btn-mt5", () => api("/api/mt5/open", {}));

/* ── Grafico ─────────────────────────────────── */
let chart = null, candleSeries = null, equitySeries = null, priceLines = [];
let chartMode = "price", pendingFocus = null, chartKey = "", chartDataset = "";

function css(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function setupChart() {
  chart = LightweightCharts.createChart($("chart"), {
    autoSize: true,
    layout: { background: { color: "transparent" }, textColor: css("--muted"), fontFamily: "Segoe UI, system-ui, sans-serif" },
    grid: { vertLines: { color: css("--line") }, horzLines: { color: css("--line") } },
    rightPriceScale: { borderColor: css("--line") },
    timeScale: { borderColor: css("--line"), timeVisible: true, secondsVisible: false },
    localization: { locale: "it-IT" },
  });
  candleSeries = chart.addCandlestickSeries({
    upColor: css("--good"), downColor: css("--bad"), wickUpColor: css("--good"), wickDownColor: css("--bad"), borderVisible: false,
  });
  equitySeries = chart.addLineSeries({ color: css("--accent"), lineWidth: 2, visible: false });
}

function timeframeSeconds() {
  return { M15: 900, H1: 3600, H4: 14400, D1: 86400 }[$("chart-timeframe").value] || 3600;
}

function buildMarkers(markers) {
  const step = timeframeSeconds();
  return markers.map((m) => {
    const time = m.time - (m.time % step);
    if (m.kind === "entry") {
      return { time, position: m.buy ? "belowBar" : "aboveBar", shape: m.buy ? "arrowUp" : "arrowDown",
        color: m.buy ? css("--good") : css("--bad"), text: strategyLabel(m.text) };
    }
    return { time, position: "inBar", shape: "circle", color: (m.pnl || 0) >= 0 ? css("--good") : css("--bad"),
      text: m.pnl == null ? "" : signed(m.pnl) };
  }).sort((a, b) => a.time - b.time);
}

function drawPositionLines(positions) {
  priceLines.forEach((line) => candleSeries.removePriceLine(line));
  priceLines = [];
  positions.filter((p) => p.symbol === $("chart-symbol").value).forEach((p) => {
    const add = (price, color, title) => {
      if (price) priceLines.push(candleSeries.createPriceLine({ price, color, lineWidth: 1, lineStyle: 2, title }));
    };
    add(p.entry, css("--accent"), `${p.direction} ${p.volume}`);
    add(p.stop_loss, css("--bad"), "Stop");
    add(p.take_profit, css("--good"), "Target");
  });
}

async function loadChart() {
  if (!chart) return;
  const priceMode = chartMode === "price";
  candleSeries.applyOptions({ visible: priceMode });
  equitySeries.applyOptions({ visible: !priceMode });
  $("chart-symbol").disabled = !priceMode;
  $("chart-timeframe").disabled = !priceMode;
  const note = $("chart-note");
  try {
    if (priceMode) {
      const symbol = $("chart-symbol").value, timeframe = $("chart-timeframe").value;
      const query = new URLSearchParams({ symbol, timeframe });
      if (chartDataset) query.set("dataset", chartDataset);
      const data = await api(`/api/chart?${query}`);
      if (symbol !== $("chart-symbol").value || timeframe !== $("chart-timeframe").value) return;
      candleSeries.setData(data.candles);
      candleSeries.setMarkers(buildMarkers(data.markers));
      note.textContent = data.available ? "Dati del conto MT5, ora italiana" : "Terminale MT5 non raggiungibile";
      const key = `${symbol}|${timeframe}`;
      if (pendingFocus) {
        const span = timeframeSeconds() * 60;
        chart.timeScale().setVisibleRange({ from: pendingFocus.time - span, to: pendingFocus.time + span });
        pendingFocus = null;
      } else if (key !== chartKey && data.candles.length) {
        chart.timeScale().setVisibleLogicalRange({ from: data.candles.length - 150, to: data.candles.length + 5 });
      }
      chartKey = key;
    } else {
      const data = await api("/api/equity");
      equitySeries.setData(data.points);
      note.textContent = data.points.length ? "Saldo dopo ogni trade chiuso" : "Nessun trade chiuso in questa demo";
      chart.timeScale().fitContent();
      chartKey = "";
    }
  } catch (error) {
    note.textContent = error.message;
  }
}

$("chart-mode").addEventListener("click", (event) => {
  const mode = event.target.dataset.mode;
  if (!mode) return;
  chartMode = mode;
  [...$("chart-mode").children].forEach((b) => b.classList.toggle("on", b.dataset.mode === mode));
  loadChart();
});
$("chart-symbol").addEventListener("change", () => { chartDataset = ""; loadChart(); refreshPositions(); });
$("chart-timeframe").addEventListener("change", loadChart);

function focusTrade(row) {
  const moment = Date.parse(row.open_time.endsWith("Z") || /[+-]\d\d:\d\d$/.test(row.open_time) ? row.open_time : `${row.open_time}Z`);
  if (Number.isNaN(moment)) return;
  $("chart-symbol").value = row.symbol;
  chartMode = "price";
  [...$("chart-mode").children].forEach((b) => b.classList.toggle("on", b.dataset.mode === "price"));
  pendingFocus = { time: Math.floor(moment / 1000) };
  chartDataset = row.dataset;
  location.hash = "#dashboard";
  loadChart();
}

/* ── Dashboard ───────────────────────────────── */
async function refreshPositions() {
  try {
    const data = await api("/api/positions");
    if (chart) drawPositionLines(data.positions);
    table($("dash-positions"), [
      { label: "Simbolo", value: (p) => p.symbol },
      { label: "Lato", value: (p) => p.direction },
      { label: "Strategia", value: (p) => strategyLabel(p.strategy) },
      { label: "Lotti", num: true, value: (p) => fixed(p.volume) },
      { label: "Entrata", num: true, value: (p) => p.entry },
      { label: "Stop", num: true, value: (p) => p.stop_loss || "–" },
      { label: "Target", num: true, value: (p) => p.take_profit || "–" },
      { label: "P&L", num: true, value: (p) => signed(p.profit), tone: (p) => p.profit },
    ], data.positions, data.available ? "Nessuna posizione aperta." : "Terminale MT5 non raggiungibile.");
  } catch (error) { /* il prossimo aggiornamento riprova */ }
}

async function refreshLogs() {
  try {
    const { logs } = await api("/api/logs");
    $("log-list").innerHTML = logs.length
      ? logs.map((l) => `<li class="${esc(l.level)}"><time>${esc(l.time.slice(5, 16))}</time>${esc(l.text)}</li>`).join("")
      : '<li class="muted">Nessun evento importante.</li>';
  } catch (error) { /* il prossimo aggiornamento riprova */ }
}

async function refreshDashStrategies() {
  try {
    const data = await api("/api/strategies");
    $("dash-strat-note").textContent = "";
    table($("dash-strategies"), [
      { label: "Strategia", value: (s) => strategyLabel(s.name) },
      { label: "Trade", num: true, value: (s) => s.live.trades },
      { label: "Vincenti", num: true, value: (s) => percent(s.live.win_rate) },
      { label: "PF", num: true, value: (s) => pf(s.live.profit_factor) },
      { label: "Netto", num: true, value: (s) => signed(s.live.net_pnl), tone: (s) => s.live.net_pnl },
      { label: "PF backtest", num: true, value: (s) => pf(s.backtest && s.backtest.profit_factor) },
    ], data.strategies, "Nessuna strategia attiva.");
  } catch (error) { /* il prossimo aggiornamento riprova */ }
}

async function refreshRecent() {
  try {
    const data = await api("/api/trades?limit=25");
    const rows = data.trades.filter((t) => t.close_time).slice(0, 6);
    recentRows = rows;
    table($("dash-recent"), [
      { label: "Chiuso", value: (t) => shortTime(t.close_time) },
      { label: "Simbolo", value: (t) => t.symbol },
      { label: "Lato", value: (t) => t.direction },
      { label: "Strategia", value: (t) => strategyLabel(t.strategy) },
      { label: "Uscita", value: (t) => t.exit_reason || "–" },
      { label: "Netto", num: true, value: (t) => signed(t.pnl), tone: (t) => t.pnl },
    ], rows, "Nessun trade chiuso in questa demo.", (_t, i) => `class="link" data-recent="${i}" tabindex="0"`);
  } catch (error) { /* il prossimo aggiornamento riprova */ }
}
let recentRows = [];
$("dash-recent").addEventListener("click", (event) => {
  const row = event.target.closest("[data-recent]");
  if (row) focusTrade(recentRows[Number(row.dataset.recent)]);
});

function refreshDashboard() {
  refreshPositions(); refreshLogs(); refreshDashStrategies(); refreshRecent(); loadChart();
}

/* ── Trade ───────────────────────────────────── */
const PAGE_SIZE = 50;
let tradeOffset = 0, tradeTotal = 0, tradeRows = [], tradeDatasetReady = false, tradeRequest = 0;

async function loadTrades() {
  const query = new URLSearchParams({ limit: PAGE_SIZE, offset: tradeOffset, symbol: $("tr-symbol").value, strategy: $("tr-strategy").value });
  if (tradeDatasetReady && $("tr-dataset").value) query.set("dataset", $("tr-dataset").value);
  const request = ++tradeRequest;
  try {
    const data = await api(`/api/trades?${query}`);
    if (request !== tradeRequest) return;
    if (!tradeDatasetReady) {
      const chosen = (status && status.dataset) || "demo";
      const names = [...new Set([chosen, ...data.datasets])];
      $("tr-dataset").innerHTML = names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
      $("tr-dataset").value = chosen;
      tradeDatasetReady = true;
    }
    tradeRows = data.trades;
    tradeTotal = data.total;
    table($("tr-table"), [
      { label: "Ticket", value: (t) => t.ticket || "–" },
      { label: "Aperto (UTC)", value: (t) => shortTime(t.open_time) },
      { label: "Chiuso (UTC)", value: (t) => shortTime(t.close_time) },
      { label: "Simbolo", value: (t) => t.symbol },
      { label: "Lato", value: (t) => t.direction },
      { label: "Strategia", value: (t) => strategyLabel(t.strategy) },
      { label: "Regime", value: (t) => t.regime || "–" },
      { label: "Lotti", num: true, value: (t) => fixed(t.lot_size) },
      { label: "Entrata", num: true, value: (t) => t.entry },
      { label: "Stop", num: true, value: (t) => t.stop_loss },
      { label: "Target", num: true, value: (t) => t.take_profit },
      { label: "Uscita", value: (t) => t.exit_reason || t.result || "–" },
      { label: "Netto", num: true, value: (t) => signed(t.pnl), tone: (t) => t.pnl },
      { label: "R", num: true, value: (t) => (t.risk_amount > 0 && t.pnl != null ? fixed(t.pnl / t.risk_amount) : "–"), tone: (t) => t.pnl },
    ], tradeRows, "Nessun trade con questi filtri. I trade della nuova demo compariranno qui.",
    (_t, i) => `class="link" data-trade="${i}" tabindex="0" title="Mostra sul grafico"`);
    $("tr-count").textContent = `${tradeTotal} trade`;
    const page = Math.floor(tradeOffset / PAGE_SIZE) + 1;
    $("tr-page").textContent = `Pagina ${page} di ${Math.max(1, Math.ceil(tradeTotal / PAGE_SIZE))}`;
    $("tr-prev").disabled = tradeOffset === 0;
    $("tr-next").disabled = tradeOffset + PAGE_SIZE >= tradeTotal;
  } catch (error) {
    toast(error.message, true);
  }
}
["tr-dataset", "tr-symbol", "tr-strategy"].forEach((id) => {
  $(id).addEventListener("change", () => { tradeOffset = 0; loadTrades(); });
});
$("tr-prev").addEventListener("click", () => { tradeOffset = Math.max(0, tradeOffset - PAGE_SIZE); loadTrades(); });
$("tr-next").addEventListener("click", () => { tradeOffset += PAGE_SIZE; loadTrades(); });
$("tr-table").addEventListener("click", (event) => {
  const row = event.target.closest("[data-trade]");
  if (row) focusTrade(tradeRows[Number(row.dataset.trade)]);
});

/* ── Strategie ───────────────────────────────── */
async function loadStrategies() {
  try {
    const data = await api("/api/strategies");
    const lock = $("st-lock");
    if (data.freeze.known && !data.freeze.unchanged) {
      lock.className = "banner bad";
      lock.textContent = `Configurazione diversa da quella congelata: ${data.freeze.changed.join(", ")}. La demo in corso non è più confrontabile con il backtest.`;
    } else {
      lock.className = "banner";
      lock.textContent = "Demo in corso: strategie in sola lettura. Modificarle ora invaliderebbe il confronto con il backtest.";
    }
    $("st-cards").innerHTML = data.strategies.map((s) => {
      const c = s.settings, b = s.backtest, l = s.live;
      const list = (v) => (Array.isArray(v) ? v.join(", ") : v == null ? "–" : v);
      return `<article class="panel card">
        <h2>${esc(strategyLabel(s.name))}<span class="tag ${c.enabled ? "on" : ""}">${c.enabled ? "attiva" : "spenta"}</span></h2>
        <dl class="kv">
          <dt>Demo: trade</dt><dd>${esc(l.trades)}</dd>
          <dt>Demo: PF</dt><dd>${esc(pf(l.profit_factor))}</dd>
          <dt>Demo: netto</dt><dd class="${tone(l.net_pnl)}">${esc(signed(l.net_pnl))}</dd>
          <dt>Backtest: trade</dt><dd>${esc(b ? b.trades : "–")}</dd>
          <dt>Backtest: PF</dt><dd>${esc(pf(b && b.profit_factor))}</dd>
          <dt>Backtest: netto</dt><dd class="${tone(b && b.net_pnl)}">${esc(signed(b && b.net_pnl))}</dd>
        </dl>
        <dl class="kv">
          <dt>Regimi</dt><dd>${esc(list(c.regimes))}</dd>
          <dt>Sessioni</dt><dd>${esc(list(c.session_filter))}</dd>
          <dt>Confidence minima</dt><dd>${esc(c.min_confidence ?? "–")}</dd>
          <dt>Stop / target (ATR)</dt><dd>${esc(c.sl_atr_multiplier ?? "–")} / ${esc(c.tp_atr_multiplier ?? "–")}</dd>
          <dt>Break-even / trailing (R)</dt><dd>${esc(c.breakeven_r ?? "–")} / ${esc(c.trailing_start_r ?? "–")}</dd>
        </dl>
      </article>`;
    }).join("");
  } catch (error) {
    toast(error.message, true);
  }
}
$("new-strategy").addEventListener("submit", async (event) => {
  event.preventDefault();
  const result = $("new-result");
  try {
    const data = await api("/api/strategies/create", { name: $("new-name").value.trim() });
    result.className = "form-result ok";
    result.textContent = `Creato ${data.path}. Il bot non lo usa finché non lo registri.`;
    $("new-name").value = "";
  } catch (error) {
    result.className = "form-result err";
    result.textContent = error.message;
  }
});

/* ── Backtest ────────────────────────────────── */
let selectedResult = null, btListRendered = "";

function renderBtState(state) {
  const box = $("bt-progress");
  if (state.exit_code === null && !state.running) { box.hidden = true; }
  else {
    box.hidden = false;
    const minutes = Math.floor((state.elapsed || 0) / 60), seconds = (state.elapsed || 0) % 60;
    $("bt-state").textContent = state.running
      ? `In corso da ${minutes} min ${seconds} s`
      : state.exit_code === 0 ? "Backtest completato" : `Backtest terminato con errore (codice ${state.exit_code})`;
    $("bt-output").textContent = state.lines.join("\n");
  }
  $("bt-run").disabled = state.running;
  $("bt-replay").disabled = state.running;
}

async function loadBacktest() {
  try {
    const data = await api("/api/backtest");
    renderBtState(data.state);
    const signature = JSON.stringify([data.results.map((r) => r.id), selectedResult]);
    if (signature === btListRendered) return;
    btListRendered = signature;
    table($("bt-list"), [
      { label: "Esecuzione", value: (r) => r.id },
      { label: "Trade", num: true, value: (r) => r.trades },
      { label: "PF", num: true, value: (r) => pf(r.profit_factor) },
      { label: "Netto", num: true, value: (r) => signed(r.net_pnl), tone: (r) => r.net_pnl },
      { label: "DD max", num: true, value: (r) => (r.max_drawdown_pct == null ? "–" : `${fixed(r.max_drawdown_pct, 1)}%`) },
      { label: "Tipo", value: (r) => (r.kind === "demo_replay" ? "replay demo" : r.walk_forward ? "walk-forward" : "backtest") },
    ], data.results, "Nessun risultato salvato.",
    (r) => `class="link ${r.id === selectedResult ? "sel" : ""}" data-result="${esc(r.id)}" tabindex="0"`);
    if (selectedResult === null && data.results.length) showResult(data.results[0].id);
  } catch (error) {
    toast(error.message, true);
  }
}

function metricCards(m) {
  const items = [
    ["Trade", m.trades], ["Profit factor", pf(m.profit_factor)], ["Netto", signed(m.net_pnl)],
    ["Rendimento medio", `${fixed(m.expectancy_r, 3)} R`], ["Vincenti", percent(m.win_rate)],
    ["Drawdown max", `${fixed(m.max_drawdown_pct, 1)}%`],
  ];
  return `<div class="metrics">${items.map(([k, v]) => `<div class="metric"><small>${esc(k)}</small><b>${esc(v)}</b></div>`).join("")}</div>`;
}

function groupTable(title, group) {
  const rows = Object.entries(group || {});
  return `<div><h3>${esc(title)}</h3><div class="table-wrap"><table>
    <thead><tr><th>Nome</th><th class="num">Trade</th><th class="num">PF</th><th class="num">R medio</th><th class="num">Netto</th></tr></thead>
    <tbody>${rows.map(([name, g]) => `<tr><td>${esc(strategyLabel(name))}</td><td class="num">${esc(g.trades)}</td><td class="num">${esc(pf(g.profit_factor))}</td><td class="num">${esc(fixed(g.expectancy_r, 3))}</td><td class="num ${tone(g.net_pnl)}">${esc(signed(g.net_pnl))}</td></tr>`).join("")}</tbody>
  </table></div></div>`;
}

const COMPARISON_STATUS = {
  uguale: "Uguale", diverso: "Diverso", solo_live: "Solo nella demo", solo_backtest: "Solo nel backtest",
};
const DIFF_LABELS = { volume: "volume", stop_loss: "stop", take_profit: "target", exit_reason: "uscita" };

function comparisonTable(c) {
  const n = c.counts;
  const side = (s, field) => (s && s[field] != null ? s[field] : "–");
  const rows = c.trades.map((t) => {
    const cls = t.status === "uguale" ? "pos" : "neg";
    const diffs = t.differences.map((d) => DIFF_LABELS[d] || d).join(", ");
    return `<tr><td>${esc(t.entry_hour.slice(0, 16).replace("T", " "))}</td><td>${esc(t.symbol)}</td><td>${esc(t.direction)}</td>
      <td>${esc(strategyLabel(t.strategy))}</td><td class="${cls}">${esc(COMPARISON_STATUS[t.status] || t.status)}${diffs ? ` (${esc(diffs)})` : ""}</td>
      <td class="num">${esc(side(t.live, "stop_loss"))} / ${esc(side(t.sim, "stop_loss"))}</td>
      <td class="num">${esc(side(t.live, "volume"))} / ${esc(side(t.sim, "volume"))}</td>
      <td class="num">${esc(t.live ? signed(t.live.pnl) : "–")} / ${esc(t.sim ? signed(t.sim.pnl) : "–")}</td></tr>`;
  }).join("");
  return `<h3>Confronto con la demo</h3>
    <div class="metrics">
      <div class="metric"><small>Uguali</small><b>${esc(n.uguale)}</b></div>
      <div class="metric"><small>Diversi</small><b>${esc(n.diverso)}</b></div>
      <div class="metric"><small>Solo nella demo</small><b>${esc(n.solo_live)}</b></div>
      <div class="metric"><small>Solo nel backtest</small><b>${esc(n.solo_backtest)}</b></div>
    </div>
    <p class="muted">Ore in UTC. Nelle colonne: valore della demo / valore del backtest. Per i trade ancora aperti il risultato del backtest è a fine dati.</p>
    <div class="table-wrap"><table><thead><tr><th>Ingresso</th><th>Simbolo</th><th>Lato</th><th>Strategia</th><th>Esito</th>
    <th class="num">Stop</th><th class="num">Lotti</th><th class="num">Netto</th></tr></thead><tbody>${rows || '<tr><td class="empty">Nessun trade.</td></tr>'}</tbody></table></div>`;
}

async function showResult(id) {
  selectedResult = id;
  btListRendered = "";
  const box = $("bt-detail");
  try {
    const r = await api(`/api/backtest/result?id=${encodeURIComponent(id)}`);
    const hours = r.active_periods ? `, ${r.active_periods.length} sessioni reali del bot`
      : r.operating_hours ? `, orario ${esc(r.operating_hours.start_hour)}-${esc(r.operating_hours.end_hour)} lun-ven` : ", bot sempre acceso";
    let html = `<h2>${r.kind === "demo_replay" ? "Replay della demo" : "Esecuzione"} ${esc(id)}</h2><p class="muted">Periodo ${esc(String(r.period[0]).slice(0, 10))} – ${esc(String(r.period[1]).slice(0, 10))}${hours}</p>`;
    html += metricCards(r.metrics);
    html += `<div class="columns">${groupTable("Per strategia", r.by_strategy)}${groupTable("Per simbolo", r.by_symbol)}</div>`;
    if (r.walk_forward) {
      const w = r.walk_forward;
      html += `<h3>Walk-forward, periodi fuori campione</h3>${metricCards(w.oos)}<p class="muted">Rischio di overfitting: ${esc(w.overfit_risk)}</p>
      <div class="table-wrap"><table><thead><tr><th>Periodo</th><th>Dal</th><th>Al</th><th class="num">Trade</th><th class="num">R medio</th><th class="num">Netto</th></tr></thead>
      <tbody>${w.folds.map((f) => `<tr><td>${esc(f.fold)}</td><td>${esc(f.out_of_sample[0])}</td><td>${esc(f.out_of_sample[1])}</td><td class="num">${esc(f.oos.trades)}</td><td class="num">${esc(fixed(f.oos.expectancy_r, 3))}</td><td class="num ${tone(f.oos.net_pnl)}">${esc(signed(f.oos.net_pnl))}</td></tr>`).join("")}</tbody></table></div>`;
    }
    if (r.demo_comparison) html += comparisonTable(r.demo_comparison);
    if (r.monte_carlo) {
      const c = r.monte_carlo;
      html += `<h3>Monte Carlo, ${esc(c.runs)} simulazioni</h3><div class="metrics">
        <div class="metric"><small>Rendimento mediano</small><b>${esc(fixed(c.median_return_pct, 1))}%</b></div>
        <div class="metric"><small>Intervallo 5°-95°</small><b>${esc(fixed(c.p5_return_pct, 1))}% / ${esc(fixed(c.p95_return_pct, 1))}%</b></div>
        <div class="metric"><small>Drawdown al 95°</small><b>${esc(fixed(c.p95_max_drawdown_pct, 1))}%</b></div>
        <div class="metric"><small>Probabilità di rovina</small><b>${esc(fixed(c.prob_of_ruin * 100, 1))}%</b></div>
      </div>`;
    }
    box.innerHTML = html;
    box.hidden = false;
    loadBacktest();
  } catch (error) {
    toast(error.message, true);
  }
}
$("bt-list").addEventListener("click", (event) => {
  const row = event.target.closest("[data-result]");
  if (row) showResult(row.dataset.result);
});
$("bt-replay").addEventListener("click", async () => {
  const error = $("bt-error");
  error.textContent = "";
  try {
    await api("/api/backtest/replay", {});
    btListRendered = "";
    selectedResult = null;
    loadBacktest();
  } catch (err) {
    error.className = "form-result err";
    error.textContent = err.message;
  }
});
$("bt-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = $("bt-error");
  error.textContent = "";
  try {
    await api("/api/backtest/start", {
      years: Number($("bt-years").value), balance: $("bt-balance").value,
      walk_forward: $("bt-wf").checked, monte_carlo: $("bt-mc").checked,
    });
    btListRendered = "";
    loadBacktest();
  } catch (err) {
    error.className = "form-result err";
    error.textContent = err.message;
  }
});

/* ── Avvio ───────────────────────────────────── */
async function init() {
  setupChart();
  const meta = await api("/api/meta");
  const options = (values, all) => (all ? `<option value="">${all}</option>` : "") +
    values.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`).join("");
  $("chart-symbol").innerHTML = options(meta.symbols);
  $("chart-timeframe").innerHTML = options(meta.timeframes);
  $("chart-timeframe").value = "H1";
  $("tr-symbol").innerHTML = options(meta.symbols, "Tutti");
  $("tr-strategy").innerHTML = '<option value="">Tutte</option>' +
    Object.entries(STRATEGY_LABELS).map(([k, v]) => `<option value="${k}">${v}</option>`).join("");
  await refreshStatus();
  showPage();

  setInterval(refreshStatus, 3000);
  setInterval(() => {
    if (document.hidden) return;
    if (currentPage === "dashboard") { refreshPositions(); refreshLogs(); }
    if (currentPage === "backtest") loadBacktest();
  }, 5000);
  setInterval(() => {
    if (document.hidden || currentPage !== "dashboard") return;
    if (chartMode === "price") loadChart();
    refreshDashStrategies(); refreshRecent();
  }, 30000);
}
init().catch((error) => toast(error.message, true));
