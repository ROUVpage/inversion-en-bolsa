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

function renderAssets(results = null) {
  const assets = state.config.assets;
  const entries = Object.entries(assets);
  const host = $('#asset-grid');
  host.innerHTML = entries.map(([ticker, asset]) => {
    const result = results?.[ticker];
    const score = result?.score_total ?? 0;
    const stateName = result?.state ?? 'Liquidez';
    const stateClass = stateName === 'Operable' ? 'operable' : stateName === 'En Veto' ? 'veto' : 'liquidity';
    const fillClass = stateName === 'En Veto' ? 'veto' : stateName === 'Operable' ? '' : 'liquidity';
    const scoreDisplay = score < 0 ? '−100' : String(score);
    const width = Math.max(0, Math.min(score, 100));
    const vetoLabel = result?.vetoes?.[0] || '';
    return `<article class="asset-card ${result?.ticker === state.latest?.recommended ? 'is-recommended' : ''} ${stateName === 'En Veto' ? 'is-veto' : ''}">
      <div class="asset-top"><div class="ticker-name"><strong>${ticker}</strong><small>${asset.name}</small></div><span class="priority">${asset.priority}.º</span></div>
      <div class="asset-top"><span class="state-tag ${stateClass}">${stateName}</span>${result?.ticker === state.latest?.recommended ? '<span class="soft-tag">SELECCIÓN</span>' : ''}</div>
      <div class="score-row"><div class="score-value">${scoreDisplay}<span> / 100</span></div><div class="score-caption">${result ? `US ${result.scores.us} · Socios ${result.scores.partners} · Contexto ${result.scores.context}` : 'sin evaluar'}</div></div>
      <div class="score-track"><div class="score-fill ${fillClass}" style="width:${width}%"></div></div>
      <div class="card-foot"><span>${result?.conflict ? 'Conflicto → score 0' : vetoLabel ? 'Veto automático' : result?.microstructure_failures?.length ? 'Filtro pendiente' : 'Retorno guía'}</span><b>${vetoLabel || asset.expected_return}</b></div>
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
  setView('overview');
  showToast(selected ? `Selección del día: ${selected}` : 'Sin entrada: permanecer en liquidez.');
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
  host.innerHTML = `<div class="preview-grid"><div class="preview-metric"><span>ACCIONES</span><b>${preview.shares}</b></div><div class="preview-metric"><span>PRECIO LÍMITE</span><b>$${formatNumber(preview.limit_price)}</b></div><div class="preview-metric"><span>PÉRDIDA MÁX.</span><b>$${formatNumber(preview.estimated_max_loss_usd)}</b></div><div class="preview-metric"><span>PRESUPUESTO RIESGO</span><b>$${formatNumber(preview.risk_budget_usd)}</b></div><div class="preview-metric"><span>VALOR POSICIÓN</span><b>$${formatNumber(preview.position_value_usd)}</b></div><div class="preview-metric"><span>MODO</span><b>${preview.mode}</b></div></div><div class="preview-actions"><small>Preview sin envío · riesgo basado en SL inicial de ${preview.stop_loss_pct}%</small>${preview.paper_ready ? '<button class="button button-primary" id="submit-paper">Confirmar orden Paper</button>' : '<button class="button button-quiet" disabled title="Configura credenciales Paper en .env">Paper no conectado</button>'}</div>`;
  $('#submit-paper')?.addEventListener('click', () => confirmOrder(preview));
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

function confirmOrder(preview) {
  showConfirm({
    title: `Enviar compra Paper de ${preview.ticker}`,
    copy: `Se enviará una orden límite Paper de ${preview.shares} acciones a $${formatNumber(preview.limit_price)}. Pérdida máxima estimada: $${formatNumber(preview.estimated_max_loss_usd)}.`,
    confirmLabel: 'Enviar orden Paper',
    action: async () => {
      const response = await api('/api/order/submit', { method: 'POST', body: JSON.stringify({ ...orderValues(), confirmed: true }) });
      showToast(`Orden Paper enviada: ${response.order.id}`);
    },
  });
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

async function loadStatus() {
  try {
    const status = await api('/api/status');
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
}

async function init() {
  try {
    state.config = await api('/api/config');
    renderInputs();
    renderAssets();
    renderCountryOptions();
    renderLibrary();
    renderRiskTable();
    attachEvents();
    renderClock();
    setInterval(renderClock, 1000);
    await loadStatus();
    setInterval(loadStatus, 30000);
  } catch (error) {
    showToast(`No se pudo iniciar el dashboard: ${error.message}`, true);
  }
}

init();
