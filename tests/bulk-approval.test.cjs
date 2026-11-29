const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const s = fs.readFileSync('static/app.js', 'utf8');
const code = s.slice(
  sourceIndex(s, 'function bulkEligible('),
  sourceIndex(s, "$('approveAll').onclick"),
);
test('bulk approval excludes conflicts and nonpending updates', () => {
  const c = vm.createContext({});
  vm.runInContext(code, c);
  const items = [
    { id: 1, kind: 'fill', status: 'pending' },
    { id: 2, kind: 'conflict', status: 'pending' },
    { id: 3, kind: 'price_evidence', status: 'applied' },
    { id: 4, kind: 'new_record', status: 'pending' },
    { id: 5, kind: 'fill', status: 'invalidated' },
  ];
  assert.equal(
    c
      .bulkEligible(items)
      .map((p) => p.id)
      .join(','),
    '1,4',
  );
});
test('bulk approval handles all pages in API-sized batches without applying', async () => {
  const calls = [];
  const c = vm.createContext({
    api: async (path, options) => calls.push([path, JSON.parse(options.body)]),
  });
  vm.runInContext(code, c);
  let progress = 0;
  await c.approveProposalBatches(
    Array.from({ length: 405 }, (_, i) => String(i)),
    (n) => (progress = n),
  );
  assert.deepEqual(
    calls.map((x) => x[1].ids.length),
    [200, 200, 5],
  );
  assert.ok(calls.every((x) => x[0] === '/api/enrichment/review' && x[1].status === 'approved'));
  assert.equal(progress, 405);
});
test('failed batch stops with completed progress intact', async () => {
  let calls = 0,
    progress = 0;
  const c = vm.createContext({
    api: async () => {
      if (++calls === 2) throw Error('offline');
    },
  });
  vm.runInContext(code, c);
  await assert.rejects(
    c.approveProposalBatches(
      Array.from({ length: 405 }, (_, i) => String(i)),
      (n) => (progress = n),
    ),
    /offline/,
  );
  assert.equal(progress, 200);
  assert.equal(calls, 2);
});

test('bulk approval excludes possible existing locations', () => {
  const c = vm.createContext({});
  vm.runInContext(code, c);
  assert.equal(
    c.bulkEligible([
      { id: 1, kind: 'new_record', status: 'pending', duplicate_candidates: [{ id: 'D-1' }] },
    ]).length,
    0,
  );
});

test('page rejection respects visible centers, filters and protected states', () => {
  const helper = s.slice(
    sourceIndex(s, 'function rejectablePageIds('),
    sourceIndex(s, 'function bulkEligible('),
  );
  const c = vm.createContext({});
  vm.runInContext(helper, c);
  const ids = c.rejectablePageIds(
    [{ proposal_ids: ['a', 'b', 'a', 'c', 'filtered'] }],
    [
      { id: 'a', status: 'pending' },
      { id: 'b', status: 'approved' },
      { id: 'c', status: 'applied' },
      { id: 'offpage', status: 'pending' },
    ],
  );
  assert.equal(ids.join(','), 'a,b');
});

test('bulk approval includes contact additions', () => {
  const c = vm.createContext({});
  vm.runInContext(code, c);
  assert.equal(c.bulkEligible([{ id: 'p', kind: 'contact_add', status: 'pending' }]).length, 1);
});
