const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test'),
  assert = require('node:assert/strict'),
  fs = require('node:fs'),
  vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');
test('directory select all asks for matching record IDs across pages', async () => {
  const nodes = {
    directorySearch: { value: 'Center' },
    categoryFilter: { value: '' },
    gapFilter: { value: '' },
  };
  const c = vm.createContext({
    URLSearchParams,
    AbortSignal,
    api: async (url) => {
      const query = new URL(url, 'http://localhost').searchParams;
      assert.equal(query.get('q'), 'Center');
      assert.equal(query.get('ids_only'), 'true');
      return { ids: Array.from({ length: 44 }, (_, i) => String(i + 1)) };
    },
    selected: new Set(),
    $: (id) => nodes[id] || (nodes[id] = {}),
    renderDirectory: () => {},
  });
  vm.runInContext(
    source.slice(
      sourceIndex(source, 'function directoryQuery(){'),
      sourceIndex(source, 'async function loadDirectory(){'),
    ),
    c,
  );
  const line = statementSource(source, "$('selectAllRecords').onclick");
  vm.runInContext(line, c);
  await nodes.selectAllRecords.onclick();
  assert.equal(c.selected.size, 44);
  assert.ok(c.selected.has('44'));
  assert.ok(!c.selected.has('0'));
});
test('review select all covers pending and approved across pages only', () => {
  const nodes = {};
  const c = vm.createContext({
    reviewSelected: new Set(),
    filteredProposals: () => [
      { id: 'p', status: 'pending' },
      { id: 'a', status: 'approved' },
      { id: 'x', status: 'applied' },
    ],
    $: (id) => nodes[id] || (nodes[id] = {}),
    renderProposals: () => {},
  });
  vm.runInContext(statementSource(source, "$('selectAllUpdates').onclick"), c);
  nodes.selectAllUpdates.onclick();
  assert.equal([...c.reviewSelected].join(','), 'p,a');
});
