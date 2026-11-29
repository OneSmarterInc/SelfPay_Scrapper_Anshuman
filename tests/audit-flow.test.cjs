const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test'),
  assert = require('node:assert/strict'),
  fs = require('node:fs'),
  vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8'),
  cloud = fs.readFileSync('static/apify.js', 'utf8');
test('directory reflects applied MRI/CT offers when legacy scope is blank', () => {
  const c = vm.createContext({ hasNumericPrice: (v) => /USD|\$/.test(v || '') });
  vm.runInContext(
    source.slice(
      sourceIndex(source, 'function directoryPriceSummary('),
      sourceIndex(source, 'function renderDirectory('),
    ),
    c,
  );
  const summary = c.directoryPriceSummary({
    baseline: '',
    original_mri: 'MRI brain: USD 399',
    original_ct: 'CT chest: USD 249',
  });
  assert.match(summary, /399/);
  assert.match(summary, /249/);
  assert.doesNotMatch(summary, /No current supported/);
  assert.equal(c.directoryPriceSummary({ baseline: 'Quote required' }), 'Quote required');
});
test('cloud imports open the actual findings and center details', async () => {
  const calls = [];
  const c = vm.createContext({
    window: {},
    openJob: async (id) => calls.push(id),
    document: { querySelector: () => ({ click: () => calls.push('centers') }) },
    error: () => assert.fail('Unexpected error'),
  });
  const start = sourceIndex(cloud, 'window.openApifyReview=');
  vm.runInContext(cloud.slice(start, sourceIndex(cloud, "if(currentView==='scan'", start)), c);
  await c.window.openApifyReview('cloud-scan');
  assert.deepEqual(calls, ['cloud-scan', 'centers']);
});
test('center evidence dialog contains raw quotes and source checks', () => {
  assert.match(source, /evidence:\s*p\?\.evidence\s*\|\|\s*o\.evidence/);
  assert.match(source, /data\.verification_status/);
  assert.match(source, /data\.content_sha256/);
});
const historyCode = source.slice(
  sourceIndex(source, 'let changeGeneration='),
  sourceIndex(
    source,
    "document.addEventListener('click',async event=>{const el=event.target.closest('button');if(!el)return;try{if(el.dataset.proposalReview)",
  ),
);
test('change history requests only the selected server page', async () => {
  const calls = [],
    elements = { changeRows: { innerHTML: '' } };
  const c = vm.createContext({
    listPages: { changes: { page: 2, size: 10 } },
    api: async (path) => {
      calls.push(path);
      return { total: 25, offset: 20, items: [] };
    },
    renderListPager: () => {},
    $: (id) => elements[id],
    escapeHTML: String,
    empty: () => '<p>Empty</p>',
    AbortSignal,
  });
  vm.runInContext(historyCode, c);
  await c.loadChanges();
  assert.match(calls[0], /paginated=true&offset=20&limit=10/);
  assert.equal(c.listPages.changes.page, 2);
});
