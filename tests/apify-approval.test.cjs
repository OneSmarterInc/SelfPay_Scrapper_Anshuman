const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test'),
  assert = require('node:assert/strict'),
  fs = require('node:fs'),
  vm = require('node:vm');
const source = fs.readFileSync('static/apify.js', 'utf8');
test('bulk controls require pilot approval and separate paid consent', () => {
  const elements = {};
  const $ = (id) => (elements[id] ??= { value: '', checked: false, files: [], disabled: false });
  const job = {
    id: 'test',
    status: 'prepared',
    counts: {},
    batches: [{ state: 'pending' }],
    money: {},
    concurrency: 2,
    batch_max: 10,
    pilot_approved: false,
    pilot_ready: true,
  };
  const c = vm.createContext({
    $,
    apifySelected: () => job,
    apifyData: { configured: true, jobs: [job] },
    apifyBusy: false,
    apifyImporting: false,
    apifyConcurrencyDirty: false,
    document: { activeElement: null },
    apifyMoney: String,
    escapeHTML: String,
  });
  vm.runInContext(
    source.slice(
      sourceIndex(source, 'function renderApify('),
      sourceIndex(source, 'function apifyError('),
    ),
    c,
  );
  $('apifyPaidBulk').checked = true;
  c.renderApify();
  assert.equal($('apifyStartBulk').disabled, true);
  job.pilot_approved = true;
  $('apifyPaidBulk').checked = false;
  c.renderApify();
  assert.equal($('apifyStartBulk').disabled, true);
  $('apifyPaidBulk').checked = true;
  c.renderApify();
  assert.equal($('apifyStartBulk').disabled, false);
  job.pilot_approved = false;
  $('apifyQuality').checked = true;
  c.renderApify();
  assert.equal($('apifyApprovePilot').disabled, true);
  $('apifyBilling').checked = true;
  c.renderApify();
  assert.equal($('apifyApprovePilot').disabled, false);
});

test('uncapped plans are not described as having an account spending limit', () => {
  assert.match(source, /No per-run charge cap/);
  assert.match(source, /job\.account_budget_verified/);
});
