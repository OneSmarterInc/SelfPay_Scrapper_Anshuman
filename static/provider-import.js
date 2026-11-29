const documentProviders = {
  ihs: 'https://www.imaginghealthcare.com/pricing/',
  inview: 'https://inviewimaging.com/cash-prices/',
  firstlook: 'https://www.firstlookmri.com/book-your-package.html',
};

$('documentScanType').onchange = () => window.setScanMode('document');
$('documentProvider').onchange = () => {
  $('documentSource').value = documentProviders[$('documentProvider').value];
  $('documentRecord').value = '';
  $('documentFile').value = '';
  $('documentApproval').value = '';
  $('documentScope').value = '';
  resetDocumentConsent();
};

function resetDocumentConsent() {
  $('documentApproved').checked = false;
  $('documentImportStatus').textContent = '';
  $('documentImportError').hidden = true;
}
$('documentFile').addEventListener('change', resetDocumentConsent);

function importedDocumentMarkup(metadata) {
  if (!metadata) return '';
  const key = String(metadata.id || '');
  const download = /^document-[a-f0-9]{64}$/.test(key)
    ? `<a class="button secondary" href="/api/provider-imports/${key}/file" download>Download original file</a>`
    : '';
  return `<div class="provider-import-provenance"><h2>Imported provider evidence</h2><p>${escapeHTML(metadata.name)} · Document date ${escapeHTML(metadata.document_date)}</p><p>Covered scope: ${escapeHTML(metadata.facility_scope)}</p><p>Approval reference: ${escapeHTML(metadata.approval_reference)}</p><p class="helper">Permission is user-attested. The live website was not rechecked. Review the original file, exact branch and fee scope before approving updates.</p>${download}<details><summary>File integrity</summary><p class="source-meta">SHA-256: ${escapeHTML(metadata.sha256)}</p></details></div>`;
}

async function readProviderFile(file) {
  if (!file || !/\.(pdf|csv|json|xlsx)$/i.test(file.name))
    throw new Error('Choose a text PDF, CSV, JSON or Excel (.xlsx) file.');
  if (!file.size || file.size > 10 * 1024 * 1024)
    throw new Error('Choose a nonempty file up to 10 MB.');
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = () => reject(new Error('Could not read the file. Select it again.'));
    reader.readAsDataURL(file);
  });
}

$('providerImportForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const submit = $('documentImportSubmit');
  if (submit.disabled) return;
  submit.disabled = true;
  submit.textContent = 'Importing…';
  $('documentImportError').hidden = true;
  $('documentImportStatus').textContent = 'Reading and validating the provider file locally…';
  try {
    const file = $('documentFile').files[0];
    const content = await readProviderFile(file);
    const result = await api('/api/provider-imports', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        provider: $('documentProvider').value,
        provider_approved: $('documentApproved').checked,
        name: file.name,
        content,
        source_url: $('documentSource').value.trim(),
        document_date: $('documentDate').value,
        approval_reference: $('documentApproval').value.trim(),
        facility_scope: $('documentScope').value.trim(),
        record_id: $('documentRecord').value.trim(),
      }),
    });
    $('documentImportStatus').textContent = result.duplicate
      ? 'This source was already imported. Opening the saved findings; reviews are preserved.'
      : 'Imported. Opening findings for review.';
    await openJob(result.id);
  } catch (err) {
    $('documentImportStatus').textContent = '';
    $('documentImportError').textContent = err.message || String(err);
    $('documentImportError').hidden = false;
  } finally {
    submit.disabled = false;
    submit.textContent = 'Import for review';
  }
});

document.addEventListener('change', (event) => {
  const checkbox = event.target.closest('[data-import-confirm]');
  if (!checkbox) return;
  const button = checkbox.closest('.import-source-review').querySelector('[data-import-approve]');
  button.disabled = !checkbox.checked;
});

document.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-import-approve]');
  if (!button || button.disabled) return;
  const proposal = proposalIndex.get(button.dataset.importApprove);
  if (!proposal?.document_import || proposal.status !== 'needs_review') return;
  button.disabled = true;
  try {
    await api('/api/enrichment/review', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: [proposal.id], status: 'approved', manual_override: true }),
    });
    $('applyNotice').textContent =
      'Imported source manually approved. Use Apply to save the reviewed update.';
    $('applyNotice').hidden = false;
    await reloadReviewAfterChange();
  } catch (err) {
    error(err);
    button.disabled = false;
  }
});
