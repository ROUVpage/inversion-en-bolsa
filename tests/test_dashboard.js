const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

test('scores remain independent and disappear when their market data expires', () => {
  let now = 0;
  const timers = [];
  const elements = {};
  const element = () => ({
    textContent: '', innerHTML: '', title: '',
    classList: { add() {}, remove() {}, toggle() {} },
  });
  const context = {
    Intl, Date, Math, Number, Object, String, Map, JSON,
    performance: { now: () => now },
    setTimeout: (fn, delay) => {
      const timer = { fn, at: now + delay, cancelled: false };
      timers.push(timer);
      return timer;
    },
    clearTimeout: (timer) => { if (timer) timer.cancelled = true; },
    document: {
      querySelector: (selector) => elements[selector] ||= element(),
      querySelectorAll: () => [],
    },
  };
  vm.createContext(context);
  const file = path.join(__dirname, '..', 'app', 'static', 'app.js');
  const source = fs.readFileSync(file, 'utf8').replace(/\ninit\(\);\s*$/, '\n')
    + '\nthis.testApi = {state, scheduleScoreExpiry, renderPreview, chartHtml};';
  vm.runInContext(source, context);
  const { state, scheduleScoreExpiry, renderPreview } = context.testApi;
  state.config = { execution: { max_spread_pct: 0.08 }, meta: { score_threshold: 60 }, assets: Object.fromEntries(['QLD', 'USO', 'TLT'].map((ticker, index) => [
    ticker, { name: ticker, priority: index + 1, expected_return: '-' },
  ])) };
  const asset = (ticker) => ({
    ticker, state: 'Operable', score_total: 65,
    macro_score: 45, news_score: 20, news_headlines: { positive: 4, negative: 3 }, microstructure: [], vetoes: [],
    requirements: { threshold: 60, trend_15m_bullish: true, barras_15m: '11/15', price_above_vwap: false, veto_noticias: false, spread_ok: true, blocked_reasons: ['El precio no está por encima del VWAP.'] },
  });
  const serverTime = Date.parse('2026-12-24T12:30:00Z');
  const result = {
    updated_at: new Date(serverTime).toISOString(),
    assets: { QLD: asset('QLD'), TLT: { ...asset('TLT'), score_indicative: true, score_price: 99.995 } },
    recommended: 'QLD',
    orb_rejected: { TLT: 'ORB no confirma' },
    unavailable: { USO: ['uso_above_vwap'] },
    quotes: { QLD: { last_price: 100, trade_at: new Date(serverTime - 50_000).toISOString(), price_age_seconds: 50, open_0930: 98, close_0945: 99, trend_15m_bullish: true, vwap: 99, vwap_lag_min: 2, barras_15m: '11/15', price_above_vwap: false }, TLT: { bid: 99.99, ask: 100, spread_pct: 0.01, last_price: null } },
    score_expires_at_et: {
      QLD: new Date(serverTime + 10_000).toISOString(),
      TLT: new Date(serverTime + 20_000).toISOString(),
    },
  };
  state.latest = result;
  scheduleScoreExpiry(result, 0);
  assert.match(elements['#asset-grid'].innerHTML, /macro_score 45\/65 · news_score 20\/35/);
  assert.match(elements['#asset-grid'].innerHTML, /Último 100 · Antigüedad al actualizar 50 s/);
  assert.match(elements['#asset-grid'].innerHTML, /price &gt; vwap no · veto_noticias no · spread_ok sí/);
  assert.match(elements['#asset-grid'].innerHTML, /Bloqueo: El precio no está por encima del VWAP\./);
  assert.match(elements['#asset-grid'].innerHTML, /65<span> \/ 100/);
  assert.match(elements['#asset-grid'].innerHTML, /—<span> \/ 100/);
  assert.match(elements['#asset-grid'].innerHTML, /Datos pendientes/);
  assert.match(elements['#asset-grid'].innerHTML, /Orientativa \(precio medio bid\/ask\)/);
  assert.match(elements['#asset-grid'].innerHTML, /Precio medio orientativo: 99,995 \(no es última operación\)/);
  assert.match(elements['#asset-grid'].innerHTML, /No operable: Última operación no disponible o caducada/);
  assert.match(elements['#asset-grid'].innerHTML, /Descartado en la ventana ORB/);
  assert.match(elements['#asset-grid'].innerHTML, /Apertura 09:30 98 · Cierre 09:45 99 · Vela alcista sí/);
  assert.match(elements['#asset-grid'].innerHTML, /VWAP regular \(retraso 2 min\) 99 · Precio &gt; VWAP no/);
  assert.match(elements['#asset-grid'].innerHTML, /barras_15m: 11\/15/);
  assert.match(elements['#asset-grid'].innerHTML, /Vela alcista pendiente/);
  state.charts = { ok: true, mode: 'live', start_et: '2026-12-24T09:30:00-05:00', end_et: '2026-12-24T09:50:00-05:00', symbols: { QLD: [
    { t: '2026-12-24T09:30:00-05:00', open: 100, close: 101, vwap: 100.5 },
    { t: '2026-12-24T09:31:00-05:00', open: 101, close: 102, vwap: 101 },
  ], TLT: [] } };
  const chart = context.testApi.chartHtml('QLD');
  assert.match(chart, /EN DIRECTO/);
  assert.match(chart, /class="chart-price" points="16\.0,75\.0 32\.0,5\.0"/);
  assert.match(context.testApi.chartHtml('TLT'), /Sin barras todavía/);
  renderPreview({
    shares: 0.123456789, limit_price: 100, estimated_max_loss_usd: 1,
    risk_budget_usd: 1, position_value_usd: 12.35, mode: 'Paper', stop_loss_pct: -3,
  });
  assert.match(elements['#preview-result'].innerHTML, /PARTICIPACIÓN/);
  assert.match(elements['#preview-result'].innerHTML, /0,123456789/);

  const advance = (time) => {
    now = time;
    const timer = timers.find((item) => !item.cancelled && item.at <= now);
    assert.ok(timer);
    timer.cancelled = true;
    timer.fn();
  };
  advance(10_001);
  assert.equal(result.assets.QLD, undefined);
  assert.ok(result.assets.TLT);
  assert.equal(result.quotes.QLD.last_price, 100);
  assert.match(elements['#asset-grid'].innerHTML, /No válido para entrada/);
  assert.equal(result.recommended, null);
  assert.equal(elements['#recommended-ticker'].textContent, 'LIQUIDEZ');
  advance(20_001);
  assert.equal(Object.keys(result.assets).length, 0);
  advance(130_001);
  assert.equal(result.quotes.QLD.last_price, null);
});
