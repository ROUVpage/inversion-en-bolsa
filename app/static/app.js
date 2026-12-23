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

function pairedMadridTime(etTime) {
  const [hours, minutes, seconds] = etTime.split(':').map(Number);
  const target = etTarget(new Date(), hours, minutes, seconds);
  const madrid = new Intl.DateTimeFormat('es-ES', {
    timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).format(target);
  return `${etTime} ET / ${madrid} Madrid`;
}

function updateExecutionTimes() {
  if (!state.config) return;
  const schedule = state.config.execution;
  $('#phase1-clock').textContent = pairedMadridTime(schedule.premarket_entry_time_et);
  $('#phase2-clock').textContent = pairedMadridTime(schedule.orb_confirm_time_et);
  $('#execution-times').textContent = `APERTURA ${pairedMadridTime(schedule.regular_open_et)} · CIERRE ${pairedMadridTime(schedule.hard_exit_et)}`;
}

function setView(name) {
  $$('.view').forEach((view) => view.classList.toggle('active', view.id === `view-${name}`));
  $$('.nav-link').forEach((button) => button.classList.toggle('active', button.dataset.view === name));
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function renderAssets(results = null, pending = false, quotes = {}) {
  const assets = state.config.assets;
  const entries = Object.entries(assets);
  const host = $('#asset-grid');
  host.innerHTML = entries.map(([ticker, asset]) => {
    const result = results?.[ticker];
    const score = result?.score_total;
    const stateName = pending ? 'Datos pendientes' : (result?.state ?? 'Liquidez');
    const stateClass = stateName === 'Operable' ? 'operable' : stateName === 'En Veto' ? 'veto' : 'liquidity';
    const fillClass = stateName === 'En Veto' ? 'veto' : stateName === 'Operable' ? '' : 'liquidity';
    const scoreDisplay = pending ? '—' : (score == null ? '0' : (score < 0 ? '−100' : String(score)));
    const width = pending ? 0 : Math.max(0, Math.min(score ?? 0, 100));
    const vetoLabel = result?.vetoes?.[0] || '';
    return `<article class="asset-card ${result?.ticker === state.latest?.recommended ? 'is-recommended' : ''} ${stateName === 'En Veto' ? 'is-veto' : ''}">
      <div class="asset-top"><div class="ticker-name"><strong>${ticker}</strong><small>${asset.name}</small></div><span class="priority">${asset.priority}.º</span></div>
      <div class="asset-top"><span class="state-tag ${stateClass}">${stateName}</span>${result?.ticker === state.latest?.recommended ? '<span class="soft-tag">SELECCIÓN</span>' : ''}</div>
      <div class="score-row"><div class="score-value">${scoreDisplay}<span> / 100</span></div><div class="score-caption">${result ? `US ${result.scores.us} · Socios ${result.scores.partners} · Contexto ${result.scores.context}` : 'sin evaluar'}</div></div>
      <div class="score-track"><div class="score-fill ${fillClass}" style="width:${width}%"></div></div>
      <div class="card-foot"><span>${quotes?.[ticker] ? `Bid ${formatNumber(quotes[ticker].bid)} · Ask ${formatNumber(quotes[ticker].ask)}` : (result?.conflict ? 'Conflicto → score 0' : vetoLabel ? 'Veto automático' : result?.microstructure_failures?.length ? 'Filtro pendiente' : 'Retorno guía')}</span><b>${vetoLabel || asset.expected_return}</b></div>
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
  $('#micro-summary').innerHTML = allChecks.length ? allChecks.map((check) => `<div class="micro-row"><span class="micro-status ${check.passed ? 'pass' : check.veto ? 'fail' : 'pending'}">${check.passed ? '✓' : check.veto ? '!' : '×'}</span><span><b>${check.ticker}</b> · ${check.label}</span></div>`).join('') : '<p>No hay filtros configurados.</p>';
}

async function calculate() {
  const result = await api('/api/calculate', {
    method: 'POST',
    body: JSON.stringify({ indicators: collectIndicators(), fomc_mode: $('#fomc-toggle').checked }),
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
    ? 'MODO ESTRELLA 50%+50% (08:32 ET → 09:45 ET)'
    : 'MODO ORB (100% a las 09:45 ET)';
}

async function refreshLiveAnalysis() {
  try {
    const result = await api('/api/live-analysis');
    const status = $('#live-analysis-status');
    const updated = $('#live-analysis-updated');
    if (!result.ok) {
      status.textContent = `Análisis pausado: ${result.error}`;
      $('#live-analysis-indicator')?.classList.add('error');
      updated.textContent = result.source;
      $('#recommended-ticker').textContent = 'LIQUIDEZ';
      $('#recommendation-detail').textContent = 'La fuente no está completa. Completa los indicadores para iniciar el análisis.';
      renderAssets(null, true);
      $('#micro-summary').innerHTML = '<p>Microestructura pendiente hasta que la fuente macro esté completa.</p>';
      return;
    }
    $('#live-analysis-indicator')?.classList.remove('error');
    status.textContent = `Análisis continuo activo · ${result.source}`;
    updated.textContent = `Actualizado ${new Date(result.updated_at).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
    state.latest = result;
    $('#recommended-ticker').textContent = result.recommended || 'LIQUIDEZ';
    const selected = result.recommended ? result.assets[result.recommended] : null;
    $('#recommendation-detail').textContent = selected
      ? `${selected.name} · score ${selected.score_total}/100 · filtros sujetos a datos actualizados.`
      : 'La fuente actual no permite una entrada operable. Mantener liquidez.';
    renderAssets(result.assets, false, result.quotes || {});
    renderMicrostructure(result.assets);
  } catch (error) {
    $('#live-analysis-status').textContent = `Análisis continuo sin respuesta: ${error.message}`;
    $('#live-analysis-indicator')?.classList.add('error');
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
  host.innerHTML = `<div class="preview-grid"><div class="preview-metric"><span>ACCIONES</span><b>${preview.shares}</b></div><div class="preview-metric"><span>PRECIO LÍMITE</span><b>$${formatNumber(preview.limit_price)}</b></div><div class="preview-metric"><span>PÉRDIDA MÁX.</span><b>$${formatNumber(preview.estimated_max_loss_usd)}</b></div><div class="preview-metric"><span>PRESUPUESTO RIESGO</span><b>$${formatNumber(preview.risk_budget_usd)}</b></div><div class="preview-metric"><span>VALOR POSICIÓN</span><b>$${formatNumber(preview.position_value_usd)}</b></div><div class="preview-metric"><span>MODO</span><b>${preview.mode}</b></div></div><div class="preview-actions"><small>Preview sin envío · stop inicial ${preview.stop_loss_pct}% · las entradas se activan desde el motor escalonado.</small></div>`;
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
  updateExecutionTimes();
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
  const fomc = $('#fomc-toggle').checked;
  const schedule = [
    { label: 'Datos económicos · 08:30 ET', time: [8, 30, 0] },
    { label: fomc ? 'Evaluación FOMC · 14:05 ET' : 'Apertura · 09:30:05 ET', time: fomc ? [14, 5, 0] : [9, 30, 5] },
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
  $('#eval-time').textContent = `${fomc ? '14:05:00' : '09:30:05'} ET`;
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
    $('#autopilot-times').textContent = status.market_time_et && status.market_time_madrid
      ? `ET ${new Date(status.market_time_et).toLocaleTimeString('es-ES', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', second: '2-digit' })} · CET ${new Date(status.market_time_madrid).toLocaleTimeString('es-ES', { timeZone: 'Europe/Madrid', hour: '2-digit', minute: '2-digit', second: '2-digit' })}`
      : 'ET / CET';
  } catch (error) {
    $('#autopilot-state').textContent = 'Planificador no disponible';
  }
}

async function loadAutomaticStatus() {
  try {
    const status = await api('/api/automatic');
    $('#automatic-toggle').checked = Boolean(status.enabled);
    $('#automatic-capital').value = status.capital_usd;
    $('#automatic-source').textContent = `Fuente: ${status.source}${status.last_session ? ` · última sesión ${status.last_session}` : ''}`;
    const evaluation = status.last_evaluation_at ? ` · última evaluación ${new Date(status.last_evaluation_at).toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}` : '';
    $('#automatic-status-text').textContent = status.last_error ? `${status.last_status}: ${status.last_error}${evaluation}` : `${status.last_status}${evaluation}`;
  } catch (error) {
    $('#automatic-status-text').textContent = error.message;
  }
}

async function loadNewsReport() {
  const status = $('#news-report-status');
  const output = $('#news-report-output');
  status.textContent = 'Consultando noticias Alpaca…';
  try {
    const report = await api('/api/news-report');
    status.textContent = `${report.article_count} artículos · ${report.disclaimer}`;
    const tickerCards = Object.entries(report.tickers).map(([ticker, data]) => {
      const evidence = data.evidence.slice(0, 3).map((item) => item.url
        ? `<a href="${item.url}" target="_blank" rel="noopener noreferrer">${item.headline || 'Noticia'}</a>`
        : `<span>${item.headline || 'Noticia'}</span>`).join('');
      return `<article class="news-ticker-card"><header><strong>${ticker}</strong><span class="news-tone ${data.tone.toLowerCase()}">${data.tone}</span></header><small>${data.article_count} artículos · +${data.positive_signals} / −${data.negative_signals}</small><div class="news-evidence">${evidence || '<span>Sin evidencia vinculada</span>'}</div></article>`;
    }).join('');
    const flags = Object.entries(report.suggested_qualitative_flags).map(([key, value]) => `<span class="news-flag ${value ? 'active' : ''}">${key}: ${value ? 'sí' : 'no'}</span>`).join('');
    output.innerHTML = `<div class="news-ticker-grid">${tickerCards}</div><div class="news-flags"><p class="eyebrow">SEÑALES CUALITATIVAS SUGERIDAS</p>${flags}</div>`;
  } catch (error) {
    status.textContent = error.message;
    output.innerHTML = '';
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
      $('#account-positions-body').innerHTML = positions.map((position) => `<tr><td>${position.ticker}</td><td>${formatNumber(position.quantity, 4)}</td><td>${formatCurrency(position.current_price, currency)}</td><td>${formatCurrency(position.market_value, currency)}</td><td class="${position.unrealized_pnl >= 0 ? 'positive' : 'negative'}">${formatCurrency(position.unrealized_pnl, currency)}</td><td class="${position.unrealized_return_pct >= 0 ? 'positive' : 'negative'}">${position.unrealized_return_pct >= 0 ? '+' : ''}${formatNumber(position.unrealized_return_pct)}%</td></tr>`).join('');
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
  $('#fomc-toggle').addEventListener('change', updateCountdown.bind(null, new Date()));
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
  $('#news-report-refresh')?.addEventListener('click', loadNewsReport);
  $('#automatic-run-now').addEventListener('click', async () => {
    try {
      const status = await api('/api/automatic/run-now', { method: 'POST' });
      $('#automatic-status-text').textContent = status.last_status;
      showToast(status.last_error || status.last_status);
      await loadExecution();
    } catch (error) {
      showToast(error.message, true);
    }
  });
  $('#automatic-save').addEventListener('click', async () => {
    try {
      const status = await api('/api/automatic', {
        method: 'POST',
        body: JSON.stringify({ enabled: $('#automatic-toggle').checked, capital_usd: Number($('#automatic-capital').value), eur_per_usd: 0.92 }),
      });
      $('#automatic-status-text').textContent = status.last_status;
      showToast(status.enabled ? 'Modo automático armado. Solo se abrirán posiciones Paper.' : 'Modo automático detenido.');
    } catch (error) {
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
    renderCountryOptions();
    renderLibrary();
    renderPdfSources();
    renderRiskTable();
    attachEvents();
    renderClock();
    setInterval(renderClock, 1000);
    await loadStatus();
    await loadNewsReport();
    await loadAutomaticStatus();
    await loadAutopilotStatus();
    setInterval(loadAutopilotStatus, 5000);
    await loadAccountSummary();
    await loadTracker();
    await refreshLiveAnalysis();
    setInterval(refreshLiveAnalysis, 5000);
    setInterval(loadStatus, 30000);
    setInterval(loadNewsReport, 60000);
    setInterval(loadAccountSummary, 30000);
    setInterval(loadTracker, 15000);
  } catch (error) {
    showToast(`No se pudo iniciar el dashboard: ${error.message}`, true);
  }
}

init();
