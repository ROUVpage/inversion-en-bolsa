const state = { config: null, latest: null, indicators: {}, pendingAction: null, orderPreview: null, toastTimer: null };
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.detail || `Error HTTP ${response.status}`);
  return body;
}

function showToast(message, error = false) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.classList.toggle('error', error);
  toast.classList.add('show');
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => toast.classList.remove('show'), 3400);
}

function formatNumber(value, digits = 2) {
  return new Intl.NumberFormat('es-ES', { maximumFractionDigits: digits }).format(value);
}

function setView(name) {
  $$('.view').forEach((view) => view.classList.toggle('active', view.id === `view-${name}`));
  $$('.nav-link').forEach((button) => button.classList.toggle('active', button.dataset.view === name));
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

const CHART_TITLES = { live: 'EN DIRECTO', window: 'VENTANA DE HOY', session: 'ÚLTIMA SESIÓN' };
const HEALTH_CHARTS = { LLY: 'Eli Lilly', ABBV: 'AbbVie', MRK: 'Merck & Co.', UNH: 'UnitedHealth Group', JNJ: 'Johnson & Johnson' };
const CHART_VIEW_KEY = 'market-chart-view';

function setChartView(view, persist = true) {
  state.chartView = view === 'health' ? 'health' : 'markets';
  state.charts = null;
  const health = state.chartView === 'health';
  $('#asset-grid').hidden = health;
  $('#health-chart-grid').hidden = !health;
  const toggle = $('#chart-view-toggle');
  toggle.textContent = health ? 'Ver 4 mercados' : 'Ver 5 empresas Salud';
  toggle.setAttribute('aria-pressed', String(health));
  if (persist) {
    try { localStorage.setItem(CHART_VIEW_KEY, state.chartView); }
    catch (error) { showToast(`No se pudo guardar la vista de gráficas: ${error.message}`, true); }
  }
  if (health) {
    $('#health-chart-grid').innerHTML = Object.entries(HEALTH_CHARTS).map(([ticker, name]) =>
      `<article class="asset-card"><div class="ticker-name"><strong>${ticker}</strong><small>${name}</small></div><div class="chart-box" data-chart="${ticker}">${chartHtml(ticker)}</div></article>`
    ).join('');
  } else {
    $$('[data-chart]', $('#asset-grid')).forEach((host) => { host.innerHTML = chartHtml(host.dataset.chart); });
  }
}

function restoreChartView() {
  let chartView = 'markets';
  try { chartView = localStorage.getItem(CHART_VIEW_KEY) || 'markets'; }
  catch (error) { showToast(`No se pudo recuperar la vista de gráficas: ${error.message}`, true); }
  setChartView(chartView, false);
}

function chartHtml(ticker) {
  const data = state.charts;
  if (!data) return '<p class="chart-empty">Cargando gráfica…</p>';
  if (!data.ok) return '<p class="chart-empty">Gráfica no disponible</p>';
  const points = data.symbols[ticker] || [];
  const madrid = (value) => new Date(value).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit' });
  const day = new Date(data.start_et).toLocaleDateString('es-ES', { timeZone: 'America/New_York', day: '2-digit', month: '2-digit' });
  const head = `<div class="chart-head"><span class="${data.mode === 'live' ? 'chart-live' : ''}">${CHART_TITLES[data.mode]} · ${day}</span>`;
  if (!points.length) return `${head}</div><p class="chart-empty">Sin barras todavía</p>`;
  const start = Date.parse(data.start_et);
  const span = Date.parse(data.end_et) - start;
  const openPrice = Date.parse(points[0].t) === start ? points[0].open : null;
  const values = points.flatMap((point) => [point.close, point.vwap, openPrice]).filter(Number.isFinite);
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (high === low) { high += 0.01; low -= 0.01; }
  const x = (time) => ((time - start) / span * 320).toFixed(1);
  const y = (value) => (145 - (value - low) / (high - low) * 140).toFixed(1);
  // Cada barra se dibuja al cierre de su minuto.
  const line = (key) => points.filter((point) => Number.isFinite(point[key]))
    .map((point) => `${x(Date.parse(point.t) + 60000)},${y(point[key])}`).join(' ');
  const last = points[points.length - 1];
  const marker = x(start + 15 * 60000);
  return `${head}<b>${formatNumber(last.close)} $</b></div>
    <svg class="chart" viewBox="0 0 320 150" preserveAspectRatio="none" role="img" aria-label="Precio y VWAP de ${ticker}">
      <line class="chart-marker" x1="${marker}" x2="${marker}" y1="0" y2="150"/>
      ${openPrice == null ? '' : `<line class="chart-open" x1="0" x2="320" y1="${y(openPrice)}" y2="${y(openPrice)}"/>`}
      <polyline class="chart-vwap" points="${line('vwap')}"/>
      <polyline class="chart-price" points="${line('close')}"/>
    </svg>
    <div class="chart-axis"><span>${madrid(data.start_et)}</span><span>${formatNumber(low)} – ${formatNumber(high)} $</span><span>${madrid(data.end_et)} Madrid</span></div>`;
}

async function loadCharts() {
  const view = state.chartView || 'markets';
  let charts;
  try {
    charts = await api(view === 'health' ? '/api/charts?view=health' : '/api/charts');
  } catch (error) {
    charts = { ok: false, error: error.message };
  }
  if ((state.chartView || 'markets') !== view) return;
  state.charts = charts;
  const grid = $(view === 'health' ? '#health-chart-grid' : '#asset-grid');
  $$('[data-chart]', grid).forEach((host) => { host.innerHTML = chartHtml(host.dataset.chart); });
}

function requirementsHtml(req) {
  const flag = (value) => value == null ? 'pendiente' : value ? 'sí' : 'no';
  return `<div class="card-foot"><span>Requisitos (umbral ${req.threshold}): trend_15m_bullish ${flag(req.trend_15m_bullish)} · barras_15m ${req.barras_15m ?? '—'} · price &gt; vwap ${flag(req.price_above_vwap)} · veto_noticias ${flag(req.veto_noticias)} · spread_ok ${flag(req.spread_ok)}</span></div>
      ${req.blocked_reasons.length ? `<div class="card-foot"><span>Bloqueo: ${req.blocked_reasons.join(' · ')}</span></div>` : ''}`;
}

function renderAssets(results = null, pending = false, quotes = {}, observationDates = {}, unavailable = {}, calculatedAt = null) {
  const assets = state.config.assets;
  const entries = Object.entries(assets);
  const host = $('#asset-grid');
  host.innerHTML = entries.map(([ticker, asset]) => {
    const result = results?.[ticker];
    const score = result?.score_total;
    const orbRejected = !pending && state.latest?.orb_rejected?.[ticker];
    const stateName = orbRejected && result?.state !== 'En Veto'
      ? 'Liquidez' : pending || unavailable[ticker] ? 'Datos pendientes' : (result?.state ?? 'Liquidez');
    const stateClass = stateName === 'Operable' ? 'operable' : stateName === 'En Veto' ? 'veto' : 'liquidity';
    const fillClass = stateName === 'En Veto' ? 'veto' : stateName === 'Operable' ? '' : 'liquidity';
    const scoreDisplay = pending || score == null ? '—' : (score < 0 ? '−100' : String(score));
    const width = pending ? 0 : Math.max(0, Math.min(score ?? 0, 100));
    const vetoLabel = result?.vetoes?.[0] || '';
    const market = quotes[ticker];
    const reasons = [];
    if (market && market.last_price == null) reasons.push('Última operación no disponible o caducada');
    if (market && market.spread_pct == null) reasons.push('Spread no disponible o caducado');
    if (market && market.spread_pct > state.config.execution.max_spread_pct) reasons.push('Spread fuera de límite');
    if (result?.vetoes?.length) reasons.push('Veto activo');
    if (orbRejected) reasons.push('Descartado en la ventana ORB');
    if (result?.microstructure_failures?.length) reasons.push('Filtros de microestructura no cumplidos');
    if (result && result.score_total >= 0 && result.score_total < state.config.meta.score_threshold) reasons.push('Puntuación insuficiente');
    const fredKey = ticker === 'KRE' ? 'hy_spread_change_bps' : ticker === 'USO' ? 'wti_fred_change_pct' : 'cpi_pce_actual_pp';
    const fredDate = observationDates?.[fredKey];
    const fredPeriod = typeof fredDate === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(fredDate) ? fredDate : null;
    const marketValue = (value, digits = 2) => Number.isFinite(value) ? formatNumber(value, digits) : '—';
    const selected = result && result.ticker === state.latest?.recommended;
    const calculated = calculatedAt && !Number.isNaN(Date.parse(calculatedAt))
      ? new Date(calculatedAt).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : null;
    return `<article class="asset-card ${selected ? 'is-recommended' : ''} ${stateName === 'En Veto' ? 'is-veto' : ''}">
      <div class="asset-top"><div class="ticker-name"><strong>${ticker}</strong><small>${asset.name}</small></div><span class="priority">${asset.priority}.º</span></div>
      <div class="asset-top"><span class="state-tag ${stateClass}">${stateName}</span>${selected ? '<span class="soft-tag">SELECCIÓN</span>' : ''}</div>
      <div class="chart-box" data-chart="${ticker}">${chartHtml(ticker)}</div>
      <div class="score-row"><div class="score-value">${scoreDisplay}<span> / 100</span></div><div class="score-caption">${result ? `${result.score_indicative ? 'Orientativa (precio medio bid/ask) · ' : ''}macro_score ${result.macro_score ?? '—'}/65 · news_score ${result.news_score ?? '—'}/35 (${result.news_headlines?.positive ?? 0}+ / ${result.news_headlines?.negative ?? 0}−)` : 'sin evaluar'}</div></div>
      ${result?.requirements ? requirementsHtml(result.requirements) : ''}
      <div class="score-track"><div class="score-fill ${fillClass}" style="width:${width}%"></div></div>
      <div class="card-foot"><span>${market ? `Bid ${marketValue(market.bid)} · Ask ${marketValue(market.ask)}` : (result?.conflict ? 'Conflicto → score 0' : vetoLabel ? 'Veto automático' : result?.microstructure_failures?.length ? 'Filtro pendiente' : 'Retorno guía')}</span><b>${vetoLabel || asset.expected_return}</b></div>
      ${market ? `<div class="card-foot"><span>Último ${marketValue(market.last_price)} · Antigüedad al actualizar ${market.last_price != null && Number.isFinite(market.price_age_seconds) ? `${Math.max(0, Math.floor(market.price_age_seconds))} s` : '—'}${market.last_price != null && market.entry_price_fresh === false ? ' · No válido para entrada' : ''} · Spread ${marketValue(market.spread_pct, 4)}%</span></div><div class="card-foot"><span>VWAP puntuación ${marketValue(market.score_vwap)} · OR ${marketValue(market.OR_Low)}–${marketValue(market.OR_High)}${market.or_complete ? '' : ' (parcial)'}</span></div>` : ''}
      ${market ? `<div class="card-foot"><span>barras_15m: ${market.barras_15m ?? '—'} · Apertura 09:30 ${marketValue(market.open_0930)} · Cierre 09:45 ${marketValue(market.close_0945)} · Vela alcista ${market.trend_15m_bullish == null ? 'pendiente' : market.trend_15m_bullish ? 'sí' : 'no'}${market.errors?.trend ? ` · ${market.errors.trend}` : ''}</span></div><div class="card-foot"><span>VWAP regular (retraso ${market.vwap_lag_min == null ? '—' : `${market.vwap_lag_min} min`}) ${marketValue(market.vwap)} · Precio &gt; VWAP ${market.price_above_vwap == null ? 'pendiente' : market.price_above_vwap ? 'sí' : 'no'}</span></div>` : ''}
      ${result?.score_indicative ? `<div class="card-foot"><span>Precio medio orientativo: ${marketValue(result.score_price, 4)} (no es última operación)</span></div>` : ''}
      ${fredPeriod ? `<div class="card-foot"><span>FRED: periodo observado ${fredPeriod}</span></div>` : ''}
      ${result && calculated ? `<div class="card-foot"><span>Cálculo: ${calculated} Madrid</span></div>` : ''}
      ${unavailable[ticker] ? `<div class="card-foot"><span>Datos pendientes: ${unavailable[ticker].join(', ')}</span></div>` : ''}
      ${reasons.length ? `<div class="card-foot"><span>No operable: ${reasons.join(' · ')}</span></div>` : ''}
      ${result?.unverified_vetoes?.length ? `<div class="card-foot"><span>Vetos sin datos: ${result.unverified_vetoes.join(', ')}</span></div>` : ''}
    </article>`;
  }).join('');
}

function renderInputs() {
  const groups = new Map();
  for (const input of state.config.inputs) {
    if (!groups.has(input.group)) groups.set(input.group, []);
    groups.get(input.group).push(input);
  }
  $('#indicator-groups').innerHTML = [...groups.entries()].map(([group, inputs]) => `<section class="indicator-group"><div class="group-heading"><h3>${group}</h3><span>${inputs.length} campos</span></div><div class="input-grid">${inputs.map((input) => {
    if (input.type === 'boolean') return `<label class="check-label"><input type="checkbox" data-key="${input.key}"><span>${input.label}</span></label>`;
    if (input.type === 'pair') return `<div class="pair-field"><div class="pair-title">${input.label}<em>${input.unit || ''} · diferencia automática</em></div><div class="pair-inputs"><label>Real<input type="number" data-key="${input.actual_key}" step="${input.step || 'any'}" placeholder="—"></label><label>Consenso<input type="number" data-key="${input.consensus_key}" step="${input.step || 'any'}" placeholder="—"></label></div></div>`;
    return `<label><span>${input.label}<em>${input.unit || ''}</em></span><input type="number" data-key="${input.key}" step="${input.step || 'any'}" placeholder="—"></label>`;
  }).join('')}</div></section>`).join('');
}

function collectIndicators() {
  const indicators = {};
  $$('[data-key]', $('#macro-form')).forEach((input) => {
    if (input.type === 'checkbox') {
      if (input.checked) indicators[input.dataset.key] = true;
      return;
    }
    if (input.value.trim() !== '') indicators[input.dataset.key] = Number(input.value);
  });
  for (const [target, [actualKey, consensusKey]] of Object.entries(state.config.derived_differences)) {
    if (indicators[actualKey] !== undefined && indicators[consensusKey] !== undefined) {
      indicators[target] = indicators[actualKey] - indicators[consensusKey];
    }
  }
  state.indicators = indicators;
  return indicators;
}

function renderMicrostructure(results) {
  const allChecks = Object.entries(results).flatMap(([ticker, result]) => result.microstructure.map((check) => ({ ticker, ...check })));
  $('#micro-summary').innerHTML = allChecks.length ? allChecks.map((check) => `<div class="micro-row"><span class="micro-status ${check.passed ? 'pass' : check.veto ? 'fail' : 'pending'}">${check.passed == null ? '?' : check.passed ? '✓' : check.veto ? '!' : '×'}</span><span><b>${check.ticker}</b> · ${check.label}${check.passed == null ? ' (sin datos)' : ''}</span></div>`).join('') : '<p>No hay filtros configurados.</p>';
}

async function calculate() {
  const result = await api('/api/calculate', {
    method: 'POST',
    body: JSON.stringify({ indicators: collectIndicators() }),
  });
  state.latest = result;
  $('#eval-time').textContent = `${result.evaluation_time.slice(0, 5)} ET`;
  const selected = result.recommended;
  $('#recommended-ticker').textContent = selected || 'LIQUIDEZ';
  const selectedResult = selected ? result.assets[selected] : null;
  $('#recommendation-detail').textContent = selectedResult
    ? `${selectedResult.name} · score ${selectedResult.score_total}/100 · entrada sujeta a filtros y ventana operativa.`
    : 'Ningún activo supera score, vetos y filtros de microestructura. Mantener liquidez.';
  $('#recommendation').classList.toggle('no-trade', !selected);
  renderAssets(result.assets);
  renderMicrostructure(result.assets);
  updateExecutionLabel();
  setView('overview');
  showToast(selected ? `Selección del día: ${selected}` : 'Sin entrada: permanecer en liquidez.');
}

function updateExecutionLabel(active = null) {
  const target = $('#execution-mode-label');
  if (!target) return;
  if (active) {
    target.textContent = active.mode_label;
    return;
  }
  const ticker = state.latest?.recommended;
  if (!ticker) {
    target.textContent = 'LIQUIDEZ';
    return;
  }
  const score = state.latest.assets[ticker].score_total;
  target.textContent = score >= 80
    ? 'MODO ESTRELLA 50%+50% (08:32 ET → antes de 09:50 ET)'
    : 'MODO ORB (09:45–09:50 ET)';
}

let liveScoreTimer = null;
let liveRequestId = 0;

function renderLiveResult(result) {
  $('#recommended-ticker').textContent = result.recommended || 'LIQUIDEZ';
  const selected = result.recommended ? result.assets[result.recommended] : null;
  $('#recommendation-detail').textContent = selected
    ? `${selected.name} · score ${selected.score_total}/100 · filtros sujetos a datos actualizados.`
    : 'La fuente actual no permite una entrada operable. Mantener liquidez.';
  renderAssets(result.assets, false, result.quotes || {}, result.indicator_observation_dates || {},
    result.unavailable || {}, result.updated_at);
  renderMicrostructure(result.assets);
  updateExecutionLabel();
}

function scheduleScoreExpiry(result, requestStarted) {
  clearTimeout(liveScoreTimer);
  const serverTime = Date.parse(result.updated_at);
  const deadlines = Object.fromEntries(Object.entries(result.score_expires_at_et || {})
    .map(([ticker, expiresAt]) => [ticker, requestStarted + Date.parse(expiresAt) - serverTime]));
  const priceDeadlines = Object.fromEntries(Object.entries(result.quotes || {})
    .filter(([, quote]) => quote.last_price != null && Number.isFinite(Date.parse(quote.trade_at)))
    .map(([ticker, quote]) => [ticker, requestStarted + Date.parse(quote.trade_at) + 180_000 - serverTime]));

  function expire() {
    if (state.latest !== result) return;
    const now = performance.now();
    for (const [ticker, deadline] of Object.entries(deadlines)) {
      if (!Number.isFinite(deadline) || deadline <= now) {
        delete result.assets[ticker];
        if (result.quotes?.[ticker]) {
          const quote = result.quotes[ticker];
          quote.entry_price_fresh = false;
          for (const field of ['bid', 'ask', 'spread_pct', 'vwap', 'score_vwap', 'OR_High', 'OR_Low',
            'open_0930', 'close_0945', 'trend_15m_bullish', 'price_above_vwap', 'barras_15m', 'vwap_lag_min']) {
            quote[field] = null;
          }
        }
        result.unavailable[ticker] = ['datos de mercado caducados'];
        delete deadlines[ticker];
        result.recommended = null;
        result.blocked_reason = 'Datos de mercado caducados; esperando la próxima lectura.';
        for (const asset of Object.values(result.assets)) {
          if (asset.state !== 'En Veto') asset.state = 'Liquidez';
        }
        $('#live-analysis-status').textContent = `LIQUIDEZ: ${result.blocked_reason}`;
        $('#live-analysis-indicator').title = $('#live-analysis-status').textContent;
        $('#live-analysis-indicator').classList.add('error');
      }
    }
    for (const [ticker, deadline] of Object.entries(priceDeadlines)) {
      if (!Number.isFinite(deadline) || deadline <= now) {
        result.quotes[ticker].last_price = null;
        delete priceDeadlines[ticker];
      }
    }
    renderLiveResult(result);
    const remaining = [...Object.values(deadlines), ...Object.values(priceDeadlines)];
    if (remaining.length) liveScoreTimer = setTimeout(expire, Math.max(0, Math.min(...remaining) - performance.now()));
  }
  expire();
}

async function refreshLiveAnalysis() {
  const requestId = ++liveRequestId;
  const requestStarted = performance.now();
  try {
    const result = await api('/api/live-analysis');
    if (requestId !== liveRequestId) return;
    const status = $('#live-analysis-status');
    const updated = $('#live-analysis-updated');
    const marketErrors = Object.entries(result.market?.symbols || {}).flatMap(([ticker, item]) =>
      Object.values(item.errors || {}).map((error) => `${ticker}: ${error}`));
    $('#market-data-status').textContent = [result.market?.error, ...marketErrors].filter(Boolean).join(' · ');
    if (!result.ok) {
      clearTimeout(liveScoreTimer);
      state.latest = null;
      status.textContent = `Análisis pausado: ${result.error}`;
      $('#live-analysis-indicator')?.classList.add('error');
      $('#live-analysis-indicator').title = status.textContent;
      updated.textContent = result.source;
      $('#recommended-ticker').textContent = 'LIQUIDEZ';
      $('#recommendation-detail').textContent = 'La fuente no está completa. Completa los indicadores para iniciar el análisis.';
      renderAssets(null, true, result.quotes || {});
      $('#micro-summary').innerHTML = '<p>Microestructura pendiente hasta que la fuente macro esté completa.</p>';
      updateExecutionLabel();
      return;
    }
    $('#live-analysis-indicator')?.classList.remove('error');
    status.textContent = result.blocked_reason ? `LIQUIDEZ: ${result.blocked_reason}` : `Análisis continuo activo · ${result.source}`;
    $('#live-analysis-indicator').title = status.textContent;
    updated.textContent = result.market?.updated_at_et
      ? `Mercado ${new Date(result.market.updated_at_et).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' })}`
      : 'Mercado pendiente';
    state.latest = result;
    result.unavailable = result.unavailable || {};
    scheduleScoreExpiry(result, requestStarted);
  } catch (error) {
    if (requestId !== liveRequestId) return;
    clearTimeout(liveScoreTimer);
    state.latest = null;
    $('#recommended-ticker').textContent = 'LIQUIDEZ';
    $('#recommendation-detail').textContent = 'No hay datos actuales para evaluar la sesión.';
    renderAssets(null, true);
    $('#micro-summary').innerHTML = '<p>Microestructura pendiente hasta recibir datos actuales.</p>';
    $('#live-analysis-status').textContent = `Análisis continuo sin respuesta: ${error.message}`;
    $('#live-analysis-indicator')?.classList.add('error');
    $('#live-analysis-indicator').title = $('#live-analysis-status').textContent;
  }
}

function renderExecution(snapshot) {
  const active = snapshot.active;
  updateExecutionLabel(active);
  $('#execution-stage').textContent = active?.stage || snapshot.stage || 'SIN SESIÓN';
  const stop = $('#stop-state');
  stop.textContent = snapshot.stop_status;
  stop.classList.toggle('virtual', snapshot.stop_status.startsWith('VIRTUAL'));
  stop.classList.toggle('native', snapshot.stop_status.startsWith('NATIVO'));
  stop.classList.toggle('idle', snapshot.stop_status === 'SIN POSICIÓN');
  const phase1 = active?.phase1 || {};
  const phase2 = active?.phase2 || {};
  $('#execution-spread').textContent = phase1.spread_pct == null ? '--' : `${formatNumber(phase1.spread_pct, 4)}%`;
  $('#execution-or-high').textContent = phase2.or_high == null ? '--' : `$${formatNumber(phase2.or_high)}`;
  $('#execution-vwap').textContent = phase2.vwap == null ? '--' : `$${formatNumber(phase2.vwap)}`;
  $('#execution-price').textContent = phase2.price == null ? '--' : `$${formatNumber(phase2.price)}`;
  $('#phase1-status').textContent = phase1.status || 'PRE-MERCADO';
  $('#phase2-status').textContent = phase2.status || 'ORB + VWAP';
  $('#phase1-step').classList.toggle('complete', ['FILLED', 'ORDER_SENT', 'SKIPPED_SPREAD'].includes(phase1.status));
  $('#phase2-step').classList.toggle('complete', ['CONFIRMED', 'NO_CONFIRMATION', 'ORDER_SENT'].includes(phase2.status));
  if (active?.last_error) $('#execution-stage').title = active.last_error;
}

function executionSeed() {
  const ticker = state.latest?.recommended;
  if (!ticker) throw new Error('Calcula primero un activo operable con score y sin veto.');
  const result = state.latest.assets[ticker];
  const fx = Number($('#eur-per-usd').value);
  if (!Number.isFinite(fx) || fx <= 0) throw new Error('Introduce el cambio EUR por USD para registrar métricas en ambas monedas.');
  return {
    ticker,
    score_total: result.score_total,
    veto: result.state === 'En Veto',
    indicators: state.indicators,
    capital_usd: Number($('#execution-capital').value),
    eur_per_usd: fx,
  };
}

async function startExecution(mode, confirmed = false) {
  const response = await api('/api/execution/start', {
    method: 'POST',
    body: JSON.stringify({ ...executionSeed(), mode, confirmed }),
  });
  if (!response.started) {
    showToast(response.reason || 'Sin entrada: LIQUIDEZ.');
  } else {
    showToast(mode === 'paper' ? 'Ejecución Paper armada según horario ET.' : 'Simulación iniciada; no se enviarán órdenes.');
  }
  renderExecution(response);
}

async function loadExecution() {
  try {
    const snapshot = await api('/api/execution');
    renderExecution(snapshot);
  } catch (error) {
    $('#execution-stage').textContent = 'API NO DISPONIBLE';
  }
}

async function loadTracker() {
  try {
    const tracker = await api('/api/tracker');
    const metrics = tracker.metrics;
    $('#tracker-count').textContent = metrics.paper_closed_trades;
    $('#tracker-win-rate').textContent = `${formatNumber(metrics.win_rate_pct)}%`;
    $('#tracker-net-usd').textContent = `$${formatNumber(metrics.net_usd)}`;
    $('#tracker-net-eur').textContent = metrics.net_eur == null ? '--' : `€${formatNumber(metrics.net_eur)}`;
    $('#tracker-table-body').innerHTML = tracker.trades.length ? tracker.trades.map((trade) => `<tr><td>${new Date(trade.date_et).toLocaleString('es-ES', { timeZone: 'America/New_York' })}</td><td>${trade.ticker}</td><td>${trade.score_total}</td><td>${trade.mode}</td><td>${trade.execution}</td><td>${formatNumber(trade.result_pct)}%</td><td>${trade.result_usd == null ? '--' : `$${formatNumber(trade.result_usd)}`}</td><td>${trade.result_eur == null ? '--' : `€${formatNumber(trade.result_eur)}`}</td></tr>`).join('') : '<tr><td colspan="8">Aún no hay operaciones cerradas.</td></tr>';
  } catch (error) {
    showToast(error.message, true);
  }
}

async function loadHealthAudit() {
  const body = $('#audit-table-body');
  try {
    const audit = await api('/api/health-audit');
    body.replaceChildren();
    for (const record of [...audit.records].reverse()) {
      const timestamp = new Date(record.timestamp);
      const stamp = Number.isNaN(timestamp.getTime()) ? '—' :
        `${timestamp.toLocaleString('es-ES', { timeZone: 'America/New_York' })} / ${timestamp.toLocaleString('es-ES', { timeZone: 'Europe/Madrid' })}`;
      const result = record.resultado_final == null ? '—' : JSON.stringify(record.resultado_final);
      const cells = [record.fecha, stamp, record.ticker, record.fase1_score, record.fase2_score,
        record.score_total, record.veto == null ? '—' : record.veto ? 'Sí' : 'No', record.motivo_veto, record.motivo_bloqueo,
        record.accion, record.precio_entrada, record.vwap, record.stop_loss, record.take_profit_x2, result];
      const row = document.createElement('tr');
      for (const value of cells) {
        const cell = document.createElement('td');
        cell.textContent = value == null ? '—' : String(value);
        row.appendChild(cell);
      }
      body.appendChild(row);
    }
    $('#audit-status').textContent = audit.error ? `Error de auditoría: ${audit.error}` :
      audit.records.length ? `${audit.records.length} registros` : 'Sin registros de auditoría.';
  } catch (error) {
    $('#audit-status').textContent = `Auditoría no disponible: ${error.message}`;
  }
}

function renderCountryOptions() {
  const countries = state.config.country_library;
  $('#country-filter').innerHTML = '<option value="">Todos los países</option>' + countries.map((country) => `<option value="${country.code}">${country.country}</option>`).join('');
}

function renderLibrary() {
  const query = $('#library-search').value.trim().toLocaleLowerCase('es');
  const countryFilter = $('#country-filter').value;
  const blockFilter = $('#block-filter').value;
  const impactFilter = $('#impact-filter').value;
  const results = [];
  let count = 0;
  for (const country of state.config.country_library) {
    if (countryFilter && country.code !== countryFilter) continue;
    const blocks = [];
    for (const block of country.blocks) {
      if (blockFilter && !block.type.startsWith(blockFilter)) continue;
      const factors = [];
      for (const [impact, items] of [['high', block.high], ['context', block.context]]) {
        if (impactFilter && impact !== impactFilter) continue;
        for (const factor of items) {
          const sourceNames = factor.sources.map((key) => state.config.sources[key]?.name || key).join(' ');
          const text = `${country.country} ${block.type} ${factor.title} ${factor.detail} ${sourceNames}`.toLocaleLowerCase('es');
          if (query && !text.includes(query)) continue;
          count += 1;
          const label = impact === 'high' ? 'CAMBIO GRANDE · ALTO IMPACTO' : 'CONTEXTO · MEDIO/LARGO PLAZO';
          const links = factor.sources.map((key) => {
            const source = state.config.sources[key];
            return source ? `<a href="${source.url}" target="_blank" rel="noopener noreferrer">${source.name}</a>` : '';
          }).join('');
          factors.push(`<article class="factor-card"><div class="factor-meta"><i class="impact-mark ${impact}"></i>${block.type} · ${label}</div><h3>${factor.title}</h3><p>${factor.detail}</p><div class="source-links">${links}</div></article>`);
        }
      }
      if (factors.length) blocks.push(factors.join(''));
    }
    if (blocks.length) results.push(`<section class="country-section"><header class="country-title"><h2>${country.country}</h2><span>${blocks.length} bloques · ${country.code}</span></header><div class="factor-grid">${blocks.join('')}</div></section>`);
  }
  $('#factor-count').textContent = `${count} factores`;
  $('#library-results').innerHTML = results.join('') || '<div class="empty-state">No hay factores que coincidan con esos filtros.</div>';
}

function renderRiskTable() {
  $('#order-ticker').innerHTML = Object.entries(state.config.assets).map(([ticker, asset]) => `<option value="${ticker}">${ticker} · prioridad ${asset.priority}</option>`).join('');
  $('#risk-table-body').innerHTML = Object.entries(state.config.assets).map(([ticker, asset]) => `<tr><td>${ticker}</td><td>${asset.initial_stop_pct.toFixed(1)}%</td><td>+${asset.breakeven_trigger_pct.toFixed(1)}%</td><td>+${asset.trailing_start_pct.toFixed(1)}%</td><td>+${asset.trailing_initial_stop_pct.toFixed(1)}%</td><td>+${asset.trailing_step_trigger_pct.toFixed(1)}%</td><td>+${asset.trailing_step_raise_pct.toFixed(1)}%</td><td>15:52 ET</td></tr>`).join('');
}

function renderPreview(preview) {
  const host = $('#preview-result');
  host.classList.add('ready');
  host.innerHTML = `<div class="preview-grid"><div class="preview-metric"><span>PARTICIPACIÓN</span><b>${formatNumber(preview.shares, 9)}</b></div><div class="preview-metric"><span>PRECIO LÍMITE</span><b>$${formatNumber(preview.limit_price)}</b></div><div class="preview-metric"><span>PÉRDIDA MÁX.</span><b>$${formatNumber(preview.estimated_max_loss_usd)}</b></div><div class="preview-metric"><span>PRESUPUESTO RIESGO</span><b>$${formatNumber(preview.risk_budget_usd)}</b></div><div class="preview-metric"><span>VALOR POSICIÓN</span><b>$${formatNumber(preview.position_value_usd)}</b></div><div class="preview-metric"><span>MODO</span><b>${preview.mode}</b></div></div><div class="preview-actions"><small>Preview sin envío · stop inicial ${preview.stop_loss_pct}% · las entradas se activan desde el motor escalonado.</small></div>`;
}

function orderValues() {
  return {
    ticker: $('#order-ticker').value,
    account_capital_usd: Number($('#account-capital').value),
    risk_pct: Number($('#risk-percent').value),
    entry_price: Number($('#entry-price').value),
  };
}

function showConfirm({ title, copy, confirmLabel, action, danger = false }) {
  state.pendingAction = action;
  $('#dialog-title').textContent = title;
  $('#dialog-copy').textContent = copy;
  $('#dialog-confirm').textContent = confirmLabel;
  $('#dialog-confirm').classList.toggle('button-danger', danger);
  $('#dialog-confirm').classList.toggle('button-primary', !danger);
  $('#confirm-dialog').showModal();
}

function renderClock() {
  const now = new Date();
  const format = (timezone, options) => new Intl.DateTimeFormat('es-ES', { timeZone: timezone, ...options }).format(now);
  $('#clock-et').textContent = format('America/New_York', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  $('#date-et').textContent = format('America/New_York', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' });
  $('#clock-madrid').textContent = format('Europe/Madrid', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  $('#date-madrid').textContent = format('Europe/Madrid', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' });
  updateCountdown(now);
}

function etTarget(now, hour, minute, second) {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(now);
  const part = (type) => Number(parts.find((item) => item.type === type).value);
  const targetParts = { year: part('year'), month: part('month'), day: part('day'), hour, minute, second };
  let target = new Date(Date.UTC(targetParts.year, targetParts.month - 1, targetParts.day, hour, minute, second));
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const zoned = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }).formatToParts(target);
    const get = (type) => Number(zoned.find((item) => item.type === type).value);
    const shownUtc = Date.UTC(get('year'), get('month') - 1, get('day'), get('hour'), get('minute'), get('second'));
    const wantedUtc = Date.UTC(targetParts.year, targetParts.month - 1, targetParts.day, hour, minute, second);
    target = new Date(target.getTime() + wantedUtc - shownUtc);
  }
  return target;
}

function updateCountdown(now) {
  const schedule = [
    { label: 'Datos económicos · 08:30 ET', time: [8, 30, 0] },
    { label: 'Apertura · 09:30:05 ET', time: [9, 30, 5] },
    { label: 'Cierre obligatorio · 15:52 ET', time: [15, 52, 0] },
  ];
  let next = schedule.map((event) => ({ ...event, target: etTarget(now, ...event.time) })).find((event) => event.target > now);
  if (!next) {
    const tomorrow = new Date(now.getTime() + 86400000);
    next = { ...schedule[0], target: etTarget(tomorrow, ...schedule[0].time) };
  }
  const remaining = Math.max(0, Math.floor((next.target - now) / 1000));
  const hours = String(Math.floor(remaining / 3600)).padStart(2, '0');
  const minutes = String(Math.floor((remaining % 3600) / 60)).padStart(2, '0');
  const seconds = String(remaining % 60).padStart(2, '0');
  $('#countdown').textContent = `${hours}:${minutes}:${seconds}`;
  $('#next-event').textContent = next.label;
  $('#eval-time').textContent = '09:30:05 ET';
  const marketTime = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(now);
  const [hoursNow, minutesNow] = marketTime.split(':').map(Number);
  const marketMinute = hoursNow * 60 + minutesNow;
  $('#session-label').textContent = marketMinute >= 570 && marketMinute < 952 ? 'SESIÓN EN CURSO' : 'ESPERANDO APERTURA';
}

async function loadAutopilotStatus() {
  try {
    const status = await api('/api/autopilot');
    $('#autopilot-state').textContent = status.status || 'ESPERANDO 07:45 ET';
    $('#autopilot-next').textContent = `Próxima tarea: ${status.next_task || '--'}`;
    const studyTime = status.daily_study_at_et ? new Date(status.daily_study_at_et) : null;
    const studyTimes = studyTime ? ` · ET ${studyTime.toLocaleString('es-ES', { timeZone: 'America/New_York' })} · Madrid ${studyTime.toLocaleString('es-ES', { timeZone: 'Europe/Madrid' })}` : '';
    $('#daily-study-status').textContent = `Estudio diario: ${status.daily_study_status || 'pendiente'}${studyTimes}${status.daily_study_error ? ` · ${status.daily_study_error}` : ''}`;
    const manualTime = status.manual_study_at_et ? new Date(status.manual_study_at_et) : null;
    const manualTimes = manualTime ? ` · ET ${manualTime.toLocaleString('es-ES', { timeZone: 'America/New_York' })} · Madrid ${manualTime.toLocaleString('es-ES', { timeZone: 'Europe/Madrid' })}` : '';
    $('#manual-study-status').textContent = `Estudio manual: ${status.manual_study_status || 'sin ejecutar'}${manualTimes}${status.manual_study_error ? ` · ${status.manual_study_error}` : ''}`;
    $('#macro-study-now').disabled = status.manual_study_status === 'running';
    $('#autopilot-mode').textContent = status.auto_trade_enabled ? 'Órdenes automáticas: HABILITADAS' : 'Órdenes y stops automáticos: DESHABILITADOS';
    if (!status.auto_trade_enabled && status.simulated_scores) {
      $('#autopilot-mode').textContent += ` · Score simulado: ${Object.entries(status.simulated_scores).map(([ticker, score]) => `${ticker} ${score}`).join(' · ')}`;
    }
    $('#autopilot-times').textContent = status.market_time_et && status.market_time_madrid
      ? `ET ${new Date(status.market_time_et).toLocaleTimeString('es-ES', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', second: '2-digit' })} · CET ${new Date(status.market_time_madrid).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' })}`
      : 'ET / CET';
  } catch (error) {
    $('#autopilot-state').textContent = 'Planificador no disponible';
  }
}

async function loadCollectorStatus() {
  const label = $('#collector-state');
  try {
    const status = await api('/api/collector');
    label.textContent = `RECOLECTOR: ${status.active ? 'ACTIVO' : 'PAUSADO'}`;
    label.classList.toggle('paused', !status.active);
    $('#collector-read').textContent = `Última lectura de auto_indicators.json: ${status.last_read_at ? new Date(status.last_read_at).toLocaleString('es-ES') : '--'}`;
    $('#collector-news').textContent = `Nuevos en la última lectura · RSS: ${status.rss_new ?? '--'} · Alpaca: ${status.alpaca_new ?? '--'} · Fuentes: ${(status.sources_ok || []).length} correctas / ${(status.sources_failed || []).length} fallidas`;
    $('#collector-error').textContent = [status.error, ...(status.rss_warnings || []), status.alpaca_warning].filter(Boolean).join(' · ');
  } catch (error) {
    label.textContent = 'RECOLECTOR: PAUSADO';
    label.classList.add('paused');
    $('#collector-error').textContent = `Estado no disponible: ${error.message}`;
  }
}

async function loadHealthCacheStatus() {
  try {
    const status = await api('/api/health-cache');
    const companies = status.cache?.companies || {};
    const details = ['LLY', 'ABBV', 'MRK', 'UNH', 'JNJ'].map((ticker) => {
      const item = companies[ticker];
      if (!item) return `${ticker}: pendiente`;
      const valuation = item.status === 'ok' ? 'PER guardado' : `error ${item.error || 'desconocido'}`;
      const financial = item.financial_status === 'partial' ? 'SEC parcial' : `SEC ${item.financial_error || 'pendiente'}`;
      return `${ticker}: ${valuation} · ${financial}`;
    }).join(' · ');
    $('#health-cache-refresh').disabled = status.running;
    $('#health-cache-status').textContent = `${status.notice} ${status.running ? 'Actualizando… · ' : ''}${details}${status.error ? ` · ${status.error}` : ''}`;
  } catch (error) {
    $('#health-cache-refresh').disabled = false;
    $('#health-cache-status').textContent = `Caché PER no disponible: ${error.message}`;
  }
}

async function loadAutomaticStatus() {
  try {
    const status = await api('/api/automatic');
    state.automatic = status;
    const button = $('#automatic-switch');
    button.disabled = false;
    button.textContent = status.enabled ? 'Desactivar modo automático' : 'Activar modo automático';
    $('#automatic-source').textContent = `Fuente: ${status.source}${status.last_session ? ` · última sesión ${status.last_session}` : ''}`;
    const evaluation = status.last_evaluation_at ? ` · última evaluación ${new Date(status.last_evaluation_at).toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}` : '';
    const mode = status.enabled ? 'Entradas automáticas activadas' : 'Entradas automáticas desactivadas';
    const safety = status.auto_trade_enabled ? '' : ' · AUTO_TRADE_ENABLED=false: órdenes y stops bloqueados';
    const lastStatus = ['Armado', 'Detenido', 'Nuevas entradas desactivadas'].includes(status.last_status) ? '' : ` · ${status.last_status}`;
    $('#automatic-status-text').textContent = `${mode}${safety}${lastStatus}${status.last_error ? ` · ${status.last_error}` : ''}${evaluation}`;
  } catch (error) {
    state.automatic = null;
    $('#automatic-switch').disabled = true;
    $('#automatic-status-text').textContent = error.message;
  }
}

async function loadStatus() {
  try {
    const status = await api('/api/status');
    state.connection = status.connection;
    const paperReady = status.connection.configured && status.connection.paper;
    $('#mode-pill').innerHTML = `<i></i> ${paperReady ? 'PAPER' : 'SIMULACIÓN'}`;
    $('#mode-pill').classList.toggle('paper', paperReady);
    $('#connection-mode').innerHTML = `<i></i> ${paperReady ? 'PAPER' : 'SIMULACIÓN'}`;
    $('#connection-mode').classList.toggle('paper', paperReady);
    $('#connection-title').textContent = status.connection.configured ? (paperReady ? 'Credenciales Paper detectadas' : 'Credenciales live bloqueadas') : 'Sin credenciales configuradas';
    $('#connection-message').textContent = status.connection.message;
    $('#connection-environment').textContent = status.connection.paper ? 'Paper Trading' : 'Simulación';
    $('#connection-indicator').classList.toggle('ready', paperReady);
    $('#api-status').textContent = 'API local: conectada';
  } catch (error) {
    $('#api-status').textContent = 'API local: sin conexión';
    $('#connection-title').textContent = 'API local no disponible';
    $('#connection-message').textContent = error.message;
  }
}

function formatCurrency(value, currency = 'USD') {
  return new Intl.NumberFormat('es-ES', { style: 'currency', currency, maximumFractionDigits: 2 }).format(value);
}

async function loadAccountSummary() {
  try {
    const account = await api('/api/account/summary');
    state.accountSummary = account;
    const currency = account.currency || 'USD';
    const simulated = account.simulated === true;
    const positions = account.positions || [];
    const hasOperation = positions.length > 0;
    const sessionClass = account.session_pnl == null ? '' : account.session_pnl >= 0 ? 'positive' : 'negative';
    $('#account-connection').textContent = simulated ? 'SIMULACIÓN · LOCAL' : `PAPER CONECTADO · ${currency}`;
    $('#account-equity').textContent = formatCurrency(account.equity, currency);
    $('#account-cash').textContent = formatCurrency(account.cash, currency);
    $('#active-operation-summary').hidden = !hasOperation;
    $('#account-holdings').hidden = !hasOperation;
    if (hasOperation) {
      $('#account-assets-value').textContent = formatCurrency(account.assets_value, currency);
      $('#account-position-count').textContent = `${positions.length} posición${positions.length === 1 ? '' : 'es'} activa${positions.length === 1 ? '' : 's'}`;
      const unrealizedPnl = positions.reduce((sum, position) => sum + Number(position.unrealized_pnl || 0), 0);
      const unrealizedPct = account.assets_value > 0 ? unrealizedPnl / (account.assets_value - unrealizedPnl) * 100 : 0;
      $('#account-return-pct').textContent = `${unrealizedPct >= 0 ? '+' : ''}${formatNumber(unrealizedPct)}%`;
      $('#account-return-pct').className = unrealizedPct >= 0 ? 'positive' : 'negative';
      $('#account-session-pnl').textContent = `P&L no realizado: ${formatCurrency(unrealizedPnl, currency)}`;
      $('#account-session-pnl').className = unrealizedPnl >= 0 ? 'positive' : 'negative';
      $('#account-updated').textContent = `Actualizado ${new Date().toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' })} Madrid`;
      $('#account-positions-body').innerHTML = positions.map((position) => `<tr><td>${position.ticker}</td><td>${formatNumber(position.quantity, 9)}</td><td>${formatCurrency(position.current_price, currency)}</td><td>${formatCurrency(position.market_value, currency)}</td><td class="${position.unrealized_pnl >= 0 ? 'positive' : 'negative'}">${formatCurrency(position.unrealized_pnl, currency)}</td><td class="${position.unrealized_return_pct >= 0 ? 'positive' : 'negative'}">${position.unrealized_return_pct >= 0 ? '+' : ''}${formatNumber(position.unrealized_return_pct)}%</td></tr>`).join('');
    }
    $('#account-message').textContent = simulated
      ? 'Saldo simulado local; el panel financiero real aparece al conectar Alpaca Paper.'
      : 'Saldo sincronizado con Alpaca Paper. Los activos y su rentabilidad aparecen solo con posiciones abiertas.';
    if (!simulated && Number.isFinite(Number(account.equity))) {
      $('#account-capital').value = Math.round(Number(account.equity));
    }
  } catch (error) {
    $('#account-connection').textContent = 'SIN CONEXIÓN ALPACA';
    $('#account-equity').textContent = '--';
    $('#account-cash').textContent = '--';
    $('#active-operation-summary').hidden = true;
    $('#account-holdings').hidden = true;
    $('#account-message').textContent = error.message;
  }
}

function attachEvents() {
  $$('.nav-link').forEach((button) => button.addEventListener('click', () => setView(button.dataset.view)));
  $$('[data-goto]').forEach((button) => button.addEventListener('click', () => setView(button.dataset.goto)));
  $('#macro-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    try { await calculate(); } catch (error) { showToast(error.message, true); }
  });
  $('#clear-inputs').addEventListener('click', () => {
    $('#macro-form').reset();
    state.indicators = {};
    state.latest = null;
    renderAssets();
    $('#recommended-ticker').textContent = 'LIQUIDEZ';
    $('#recommendation-detail').textContent = 'Introduce los indicadores macro para evaluar la sesión.';
    $('#micro-summary').innerHTML = '<p>Calcula los datos para comprobar los filtros de cada ETF.</p>';
  });
  ['library-search', 'country-filter', 'block-filter', 'impact-filter'].forEach((id) => $(`#${id}`).addEventListener(id === 'library-search' ? 'input' : 'change', renderLibrary));
  $('#order-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      state.orderPreview = await api('/api/order/preview', { method: 'POST', body: JSON.stringify(orderValues()) });
      renderPreview(state.orderPreview);
    } catch (error) { showToast(error.message, true); }
  });
  $('#dialog-confirm').addEventListener('click', async (event) => {
    event.preventDefault();
    const action = state.pendingAction;
    $('#confirm-dialog').close('confirm');
    state.pendingAction = null;
    if (action) {
      try { await action(); } catch (error) { showToast(error.message, true); }
    }
  });
  $('#close-all-button').addEventListener('click', () => showConfirm({
    title: 'Cerrar todas las posiciones Paper',
    copy: 'Se solicitará a Alpaca cerrar todas las posiciones abiertas y cancelar órdenes pendientes de la cuenta Paper. Esta acción no se puede deshacer.',
    confirmLabel: 'Cerrar todo',
    danger: true,
    action: async () => {
      const response = await api('/api/positions/close-all', { method: 'POST', body: JSON.stringify({ confirmed: true }) });
      showToast(`Cierre enviado. Posiciones: ${response.closed_positions.length}`);
    },
  }));
  $('#account-refresh').addEventListener('click', loadAccountSummary);
  $('#automatic-switch').addEventListener('click', () => {
    if (!state.automatic) return;
    const enabled = !state.automatic.enabled;
    const safety = state.automatic.auto_trade_enabled
      ? 'El bloqueo global permite órdenes Paper; las demás salvaguardas siguen vigentes.'
      : 'AUTO_TRADE_ENABLED=false: no se enviarán órdenes ni se gestionarán stops.';
    const copy = enabled
      ? `Se permitirán nuevas evaluaciones de entrada. ${safety}`
      : `Se bloquearán nuevas entradas. ${state.automatic.auto_trade_enabled ? 'Se solicitará cancelar las compras automáticas pendientes y continuará la protección existente.' : 'Las órdenes ya enviadas no se cancelarán ni se gestionarán stops mientras el bloqueo global esté activo.'} ${safety}`;
    showConfirm({
      title: enabled ? 'Activar modo automático' : 'Desactivar modo automático',
      copy,
      confirmLabel: enabled ? 'Activar' : 'Desactivar',
      danger: !enabled,
      action: async () => {
        try {
          await api('/api/automatic', { method: 'POST', body: JSON.stringify({ enabled, confirmed: true }) });
          showToast(enabled ? 'Modo automático activado.' : 'Nuevas entradas automáticas desactivadas.');
        } finally {
          await loadAutomaticStatus();
        }
      },
    });
  });
  $('#macro-study-now').addEventListener('click', async () => {
    const button = $('#macro-study-now');
    button.disabled = true;
    try {
      await api('/api/macro-study/run-now', { method: 'POST' });
      showToast('Estudio macroeconómico iniciado.');
      await loadAutopilotStatus();
    } catch (error) {
      button.disabled = false;
      showToast(error.message, true);
    }
  });
  $('#health-cache-refresh').addEventListener('click', async () => {
    const button = $('#health-cache-refresh');
    button.disabled = true;
    try {
      await api('/api/health-cache/refresh', { method: 'POST' });
      showToast('Actualización del PER iniciada.');
      await loadHealthCacheStatus();
    } catch (error) {
      button.disabled = false;
      showToast(error.message, true);
    }
  });
  $('#use-alpaca-balance').addEventListener('click', () => {
    const account = state.accountSummary;
    if (!account || account.simulated) {
      showToast('Conecta Alpaca Paper para usar el saldo real de esa cuenta.', true);
      return;
    }
    $('#account-capital').value = Math.round(Number(account.equity));
    showToast('Capital establecido al equity actual de Alpaca.');
  });
  $$('[data-risk]').forEach((button) => button.addEventListener('click', () => {
    $$('[data-risk]').forEach((item) => item.classList.remove('active'));
    button.classList.add('active');
    $('#risk-percent').value = button.dataset.risk;
  }));
}

function renderPdfSources() {
  const urls = state.config.document_urls || [];
  const input = $('#pdf-source-search');
  const render = () => {
    const query = input.value.trim().toLowerCase();
    const filtered = urls.filter((url) => url.toLowerCase().includes(query));
    $('#pdf-source-count').textContent = `${filtered.length} enlaces`;
    $('#pdf-source-results').innerHTML = filtered.map((url) => {
      const label = url.replace(/^https?:\/\//, '').replace(/\/$/, '')
      return `<a href="${url}" target="_blank" rel="noopener noreferrer"><span>${label}</span><small>${url}</small></a>`;
    }).join('') || '<div class="empty-state">No hay enlaces que coincidan.</div>';
  };
  input.addEventListener('input', render);
  render();
}

async function init() {
  try {
    state.config = await api('/api/config');
    renderInputs();
    renderAssets(null, true);
    restoreChartView();
    $('#chart-view-toggle').addEventListener('click', () => {
      setChartView(state.chartView === 'health' ? 'markets' : 'health');
      loadCharts();
    });
    renderCountryOptions();
    renderLibrary();
    renderPdfSources();
    renderRiskTable();
    attachEvents();
    renderClock();
    setInterval(renderClock, 1000);
    await loadStatus();
    await loadAutomaticStatus();
    await loadAutopilotStatus();
    await loadCollectorStatus();
    await loadHealthCacheStatus();
    setInterval(loadAutopilotStatus, 5000);
    setInterval(loadAutomaticStatus, 30000);
    setInterval(loadCollectorStatus, 5000);
    setInterval(loadHealthCacheStatus, 5000);
    await loadAccountSummary();
    await loadTracker();
    await loadHealthAudit();
    loadCharts();
    setInterval(loadCharts, 10000);
    await refreshLiveAnalysis();
    setInterval(refreshLiveAnalysis, 30000);
    setInterval(loadStatus, 30000);
    setInterval(loadAccountSummary, 30000);
    setInterval(loadTracker, 15000);
    setInterval(loadHealthAudit, 30000);
  } catch (error) {
    showToast(`No se pudo iniciar el dashboard: ${error.message}`, true);
  }
}

init();
