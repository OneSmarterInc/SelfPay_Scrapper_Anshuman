const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test'),
  assert = require('node:assert/strict'),
  fs = require('node:fs'),
  vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
const c = vm.createContext({});
vm.runInContext(
  source.slice(
    sourceIndex(source, 'function dashboardBar('),
    sourceIndex(source, 'function renderDashboardData('),
  ),
  c,
);
test('dashboard bars stay finite for empty data and clamp at 100 percent', () => {
  assert.doesNotMatch(c.dashboardBar(0, 0), /NaN|Infinity/);
  assert.match(c.dashboardBar(8, 4), /width="100"/);
});
test('dashboard uses the server summary without downloading the directory', () => {
  const load = source.slice(
    sourceIndex(source, 'async function loadDashboard('),
    sourceIndex(source, "$('refreshDashboard').onclick"),
  );
  assert.match(load, /api\(\s*'\/api\/dashboard'/);
  assert.doesNotMatch(load, /\/api\/directory|correctDashboardPriceGaps/);
});
