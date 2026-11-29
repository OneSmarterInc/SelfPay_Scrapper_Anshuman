const { statementSource } = require('./helpers/frontend-source.cjs');
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync('static/provider-import.js', 'utf8');

test('import provenance escapes source text and only links a valid retained import ID', () => {
  const context = vm.createContext({
    escapeHTML: (v) =>
      String(v ?? '')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;'),
  });
  vm.runInContext(statementSource(source, 'function importedDocumentMarkup'), context);
  const html = context.importedDocumentMarkup({
    id: 'document-' + 'a'.repeat(64),
    name: '<script>alert(1)</script>',
    document_date: '2026-01-01',
    facility_scope: 'Test branch',
    approval_reference: '<img src=x>',
    sha256: 'b'.repeat(64),
  });
  assert.ok(!html.includes('<script>') && !html.includes('<img'));
  assert.ok(
    html.includes('Download original file') && html.includes('live website was not rechecked'),
  );
  assert.ok(!context.importedDocumentMarkup({ id: '../outside' }).includes('href='));
});

test('unsupported, empty and oversized files fail before FileReader or upload', async () => {
  const context = vm.createContext({});
  vm.runInContext(statementSource(source, 'async function readProviderFile'), context);
  for (const file of [
    null,
    { name: 'file.exe', size: 10 },
    { name: 'file.pdf', size: 0 },
    { name: 'file.xlsx', size: 11 * 1024 * 1024 },
  ])
    await assert.rejects(context.readProviderFile(file));
});

test('only unresolved imported proposals expose explicit manual source approval', () => {
  const app = fs.readFileSync('static/app.js', 'utf8');
  const context = vm.createContext({ escapeHTML: (v) => String(v ?? '') });
  vm.runInContext(statementSource(app, 'function proposalActions'), context);
  const imported = context.proposalActions({
    id: 'test',
    status: 'needs_review',
    kind: 'price_evidence',
    document_import: { id: 'document-' + 'a'.repeat(64) },
  });
  assert.ok(imported.includes('data-import-confirm') && imported.includes('data-import-approve'));
  assert.ok(imported.includes('disabled') && imported.includes('Apply is still required'));
  assert.ok(
    !context
      .proposalActions({ id: 'test', status: 'needs_review', kind: 'price_evidence' })
      .includes('data-import-approve'),
  );
});

test('changing a source file requires a fresh authorization confirmation', () => {
  const elements = {
    documentApproved: { checked: true },
    documentImportStatus: { textContent: 'Imported' },
    documentImportError: { hidden: false },
  };
  const context = vm.createContext({ $: (id) => elements[id] });
  vm.runInContext(statementSource(source, 'function resetDocumentConsent'), context);
  context.resetDocumentConsent();
  assert.equal(elements.documentApproved.checked, false);
  assert.equal(elements.documentImportStatus.textContent, '');
  assert.equal(elements.documentImportError.hidden, true);
});
