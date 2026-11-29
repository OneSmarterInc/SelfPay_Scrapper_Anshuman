const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
const code = source.slice(
  sourceIndex(source, 'function scanDuration('),
  sourceIndex(source, "$('refreshRunning').onclick"),
);
function fixture(jobs, detail) {
  const nodes = { runningSummary: {}, runningRows: {} };
  let polls = 0;
  const ctx = {
    runningTimer: null,
    runningGeneration: 0,
    runningBusy: false,
    currentView: 'running',
    pauseSupported: true,
    document: { querySelectorAll: () => [] },
    $: (id) => nodes[id],
    api: async (url) => (url === '/api/scans' ? jobs : detail),
    clearTimeout: () => {},
    setInterval: () => {},
    setTimeout: () => {
      polls++;
      return 1;
    },
    escapeHTML: (s) => String(s ?? '').replaceAll('<', '&lt;'),
    link: (url) => url,
    empty: (title) => title,
    error: () => {},
    Date,
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  return { ctx, nodes, polls: () => polls };
}
test('running dashboard shows real counts, source, and pause action', async () => {
  const f = fixture([{ id: 'one', status: 'running' }], {
    id: 'one',
    status: 'running',
    created_at: '2026-11-24T00:00:00Z',
    hospitals: [{ name: 'Hospital' }],
    pages: [{ status: 'read' }, { status: 'blocked' }, { status: 'reading' }],
    results: [{}],
    contacts: [],
    current_url: 'https://example.com/prices',
  });
  await f.ctx.loadRunning();
  assert.match(f.nodes.runningRows.innerHTML, /2<\/strong> pages processed/);
  assert.match(f.nodes.runningRows.innerHTML, /data-running-action="pause"/);
  assert.match(f.nodes.runningRows.innerHTML, /example.com\/prices/);
  assert.equal(f.polls(), 1);
});
test('paused scan shows resume and saved checkpoint', async () => {
  const f = fixture([{ id: 'one', status: 'paused' }], {
    id: 'one',
    status: 'paused',
    created_at: '2026-11-24T00:00:00Z',
    hospitals: [{ name: 'Hospital' }],
    pages: [],
    results: [],
  });
  await f.ctx.loadRunning();
  assert.match(f.nodes.runningRows.innerHTML, /data-running-action="resume"/);
  assert.match(f.nodes.runningRows.innerHTML, /Progress saved locally/);
  assert.match(f.nodes.runningRows.innerHTML, /data-running-action="pause"[^>]+disabled/);
});
test('hidden dashboard cannot render or continue polling', async () => {
  const f = fixture([], {});
  f.ctx.currentView = 'directory';
  await f.ctx.loadRunning();
  assert.equal(f.nodes.runningRows.innerHTML, undefined);
  assert.equal(f.polls(), 0);
});

test('active timer advances while paused timer freezes', () => {
  const f = fixture([], {});
  assert.equal(f.ctx.scanDuration(3661), '01:01:01');
  const paused = f.ctx.scanTimeMarkup({
    status: 'paused',
    active_seconds: 90,
    timer_updated_at: '2020-01-01T00:00:00Z',
  });
  assert.match(paused, /00:01:30/);
  assert.match(paused, /data-scan-since="0"/);
  const running = f.ctx.scanTimeMarkup({
    status: 'running',
    active_seconds: 60,
    timer_updated_at: new Date(Date.now() - 10000).toISOString(),
  });
  assert.match(running, /00:01:10/);
});

test('parallel scan shows every active center and completed count', async () => {
  const detail = {
    id: 'four',
    status: 'running',
    created_at: '2026-11-24T00:00:00Z',
    concurrency: 4,
    completed_centers: 7,
    hospitals: Array.from({ length: 10 }, (_, i) => ({ name: 'Hospital ' + i })),
    pages: [],
    results: [],
    contacts: [],
    active_centers: Array.from({ length: 4 }, (_, i) => ({
      index: i,
      name: 'Active center ' + i,
      status: 'running',
      current_url: 'https://example' + i + '.com/prices',
      pages: i,
      prices: 1,
    })),
  };
  const f = fixture([{ id: 'four', status: 'running' }], detail);
  await f.ctx.loadRunning();
  for (let i = 0; i < 4; i++) {
    assert.match(f.nodes.runningRows.innerHTML, new RegExp('Active center ' + i));
    assert.match(f.nodes.runningRows.innerHTML, new RegExp('example' + i));
  }
  assert.match(f.nodes.runningRows.innerHTML, /7 \/ 10/);
  assert.match(f.nodes.runningRows.innerHTML, /up to 4/);
});
