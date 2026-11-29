const { sourceIndex, statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync('static/app.js', 'utf8');
const ctx = vm.createContext({});
vm.runInContext(
  source.slice(
    sourceIndex(source, 'function pageWindow('),
    sourceIndex(source, 'function paginateList('),
  ),
  ctx,
);
test('pagination clamps after filtering and handles empty sets', () => {
  assert.equal(ctx.pageWindow(0, 4, 20).page, 0);
  assert.equal(ctx.pageWindow(0, 4, 20).end, 0);
  assert.equal(ctx.pageWindow(21, 8, 20).page, 1);
  assert.equal(ctx.pageWindow(21, 8, 20).start, 20);
  assert.equal(ctx.pageWindow(21, 8, 20).end, 21);
  assert.equal(ctx.pageWindow(40, 1, 20).pages, 2);
  assert.equal(ctx.pageWindow(40, -1, 20).page, 0);
});
