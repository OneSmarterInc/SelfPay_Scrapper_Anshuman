let apifyImporting = false,
  apifyData = null,
  apifyBusy = false,
  apifyTimer,
  apifyLoading = false;
let apifyConcurrencyDirty = false;
let pendingApifySelection = null,
  apifyHistoryPage = 0,
  apifyRunningLoading = false;
window.setScanMode = function (mode) {
  const cloud = mode === 'apify';
  const documentImport = mode === 'document';
  $('normalScanType').checked = !cloud && !documentImport;
  $('apifyScanType').checked = cloud;
  $('documentScanType').checked = documentImport;
  $('providerImportPanel').hidden = !documentImport;
  $('normalScanPanel').hidden = cloud || documentImport;
  $('apifyScanPanel').hidden = !cloud;
  if (cloud) window.loadApifyPortal?.();
  else {
    clearTimeout(apifyTimer);
    $('apifyToken').value = '';
  }
};
$('normalScanType').onchange = () => window.setScanMode('normal');
$('apifyScanType').onchange = () => window.setScanMode('apify');
const apifyMoney = (value) =>
  Number(value || 0).toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: 4,
  });
function apifySelected() {
  return apifyData?.jobs.find((job) => job.id === $('apifyJob').value);
}
function renderApify() {
  const job = apifySelected(),
    running = apifyData?.running;
  $('apifyConnection').textContent = apifyData?.configured ? 'Token connected' : 'Not connected';
  $('apifyConnect').disabled = apifyBusy || running || !$('apifyToken').value.trim();
  $('apifyJob').disabled = apifyBusy || !apifyData?.jobs.length;
  $('apifyPrepareWorkbook').disabled = apifyBusy || !$('apifyWorkbook').files.length;
  $('apifyImport').disabled = apifyBusy || !job?.import_ready;
  $('apifyImport').textContent = apifyImporting
    ? 'Importing saved results...'
    : 'Import saved results';
  $('apifyPlan').textContent = job
    ? `${apifyMoney(job.budget_usd)} budget Ã‚Â· ${apifyMoney(job.reserve_usd)} reserve Ã‚Â· ${job.run_cap_usd === null ? (job.account_budget_verified ? 'Verified account limit' : 'No per-run charge cap') : apifyMoney(job.run_cap_usd) + ' per run'}`
    : 'Upload an Excel file to prepare a scan.';
  if (job) {
    const counts = Object.entries(job.counts)
      .map(([state, count]) => `${count} ${state.replaceAll('_', ' ')}`)
      .join(' Ã‚Â· ');
    $('apifyStatus').textContent =
      `${job.status.replaceAll('_', ' ')} Ã‚Â· Batches: ${counts} Ã‚Â· Reported spend ${apifyMoney(job.money.actual_usd)} Ã‚Â· Reserved ${apifyMoney(job.money.reserved_usd)}`;
  } else $('apifyStatus').textContent = 'Upload a workbook to prepare a scan.';
  if (job && !apifyConcurrencyDirty && document.activeElement !== $('apifyConcurrency'))
    $('apifyConcurrency').value = job.concurrency || 2;
  $('apifySaveConcurrency').disabled = apifyBusy || !job;
  $('apifyCheckCapacity').disabled = apifyBusy || !apifyData?.configured;
  $('apifyParallelSummary').textContent = job
    ? `${job.concurrency} parallel batches Ã‚Â· Up to ${job.batch_max} URLs per batch`
    : '';
  const remaining =
    (job?.crawl_mode && job.crawl_finished < job.crawl_centers) ||
    job?.batches.some((b) =>
      ['pending', 'running', 'downloading', 'billing_pending'].includes(b.state),
    );
  $('apifyStartPilot').disabled =
    apifyBusy ||
    running ||
    !job ||
    !apifyData?.configured ||
    !$('apifyPaidPilot').checked ||
    job.pilot_ready ||
    job.pilot_approved;
  $('apifyApprovePilot').disabled =
    apifyBusy ||
    running ||
    !job?.pilot_ready ||
    job.pilot_approved ||
    !$('apifyQuality').checked ||
    !$('apifyBilling').checked;
  $('apifyStartBulk').disabled =
    !job?.pilot_approved ||
    !$('apifyPaidBulk').checked ||
    apifyBusy ||
    running ||
    !job ||
    !remaining ||
    !apifyData?.configured ||
    job.batches.some((b) => ['submitting', 'submission_unknown'].includes(b.state));
  $('apifyStartBulk').textContent =
    running && apifyData.phase === 'bulk'
      ? 'Bulk runningÃ¢â‚¬Â¦'
      : job?.batches.some((b) => b.state !== 'pending')
        ? 'Resume bulk scan'
        : 'Start bulk scan';
  $('apifyPauseScheduling').disabled =
    apifyBusy || !running || apifyData.active_job !== job?.id || apifyData.pause_requested;
  $('apifyPauseScheduling').textContent =
    apifyData?.pause_requested && running
      ? 'Waiting for active batchesÃ¢â‚¬Â¦'
      : 'Pause after current batches';
  $('apifyActiveRuns').innerHTML = (job?.batches || [])
    .filter((b) => b.run_id && ['running', 'downloading', 'billing_pending'].includes(b.state))
    .map(
      (b) =>
        `<div class="apify-run-row"><span>Batch ${b.position + 1} Ã‚Â· ${escapeHTML(b.remote_status || b.state)}</span><a href="https://console.apify.com/view/runs/${encodeURIComponent(b.run_id)}" target="_blank" rel="noopener noreferrer">Open Apify run</a></div>`,
    )
    .join('');
}
function apifyError(message = '') {
  $('apifyError').textContent = message;
  $('apifyError').hidden = !message;
}
window.loadApifyPortal = async function () {
  clearTimeout(apifyTimer);
  if (apifyLoading) return;
  apifyLoading = true;
  try {
    apifyData = await api('/api/apify/portal', { signal: AbortSignal.timeout(25000) });
    const selected = $('apifyJob').value;
    const signature = apifyData.jobs.map((j) => j.id).join(',');
    if ($('apifyJob').dataset.jobs !== signature) {
      $('apifyJob').innerHTML = apifyData.jobs.length
        ? apifyData.jobs
            .map(
              (j) =>
                `<option value="${escapeHTML(j.id)}">${j.unique_primary_urls.toLocaleString()} unique URLs / ${j.source_records.toLocaleString()} records (${escapeHTML(j.id.slice(0, 8))})</option>`,
            )
            .join('')
        : '<option value="">No prepared jobs</option>';
      $('apifyJob').dataset.jobs = signature;
      if (apifyData.jobs.some((j) => j.id === selected)) $('apifyJob').value = selected;
    }
    if (pendingApifySelection && apifyData.jobs.some((j) => j.id === pendingApifySelection)) {
      $('apifyJob').value = pendingApifySelection;
      pendingApifySelection = null;
      $('apifyJob').onchange();
    }
    renderApify();
    const rejected = apifySelected()?.batches.find((b) => b.state === 'submission_rejected');
    apifyError();
    if (apifyData.error) apifyError(apifyData.error);
    else if (rejected)
      apifyError(
        `${rejected.error || 'Submission rejected'}. No run was started. ${rejected.error?.includes('403') ? 'Check Apify token permissions and account access, reconnect, then approve a retry.' : 'Correct the issue, then approve a retry.'}`,
      );
  } catch (err) {
    apifyError('Could not load Apify status. ' + err.message);
  } finally {
    apifyLoading = false;
    if (currentView === 'scan' && $('apifyScanType').checked)
      apifyTimer = setTimeout(window.loadApifyPortal, 5000);
  }
};
$('apifyJob').addEventListener('change', () => {
  for (const id of ['apifyPaidPilot', 'apifyQuality', 'apifyBilling', 'apifyPaidBulk'])
    $(id).checked = false;
  renderApify();
});
$('apifyToken').addEventListener('input', renderApify);
$('apifyShowToken').onclick = () => {
  const show = $('apifyToken').type === 'password';
  $('apifyToken').type = show ? 'text' : 'password';
  $('apifyShowToken').textContent = show ? 'Hide' : 'Show';
  $('apifyShowToken').setAttribute('aria-pressed', String(show));
};
$('apifyTokenForm').onsubmit = async (event) => {
  event.preventDefault();
  if (apifyBusy || !$('apifyToken').value.trim()) return;
  apifyBusy = true;
  apifyError();
  const secret = $('apifyToken').value;
  $('apifyToken').value = '';
  $('apifyToken').type = 'password';
  $('apifyShowToken').textContent = 'Show';
  $('apifyShowToken').setAttribute('aria-pressed', 'false');
  renderApify();
  $('apifyConnect').textContent = 'ConnectingÃ¢â‚¬Â¦';
  try {
    await api('/api/apify/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: secret }),
    });
    await window.loadApifyPortal();
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    $('apifyConnect').textContent = 'Connect token';
    renderApify();
  }
};
$('apifyJob').onchange = () => {
  apifyConcurrencyDirty = false;
  $('apifyResults').hidden = true;
  apifyError();
  renderApify();
};
$('apifyWorkbook').onchange = () => {
  $('apifyWorkbookStatus').hidden = true;
  $('apifyWorkbookError').hidden = true;
  renderApify();
};
$('apifyWorkbookForm').onsubmit = async (event) => {
  event.preventDefault();
  const input = $('apifyWorkbook');
  if (apifyBusy || !input.files.length) return;
  const status = $('apifyWorkbookStatus'),
    failure = $('apifyWorkbookError');
  apifyBusy = true;
  input.disabled = true;
  failure.hidden = true;
  status.hidden = false;
  status.textContent = 'Preparing batchesÃ¢â‚¬Â¦';
  renderApify();
  try {
    const [file] = await scanWorkbooks([...input.files]);
    const job = await api('/api/apify/prepare-excel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(file),
    });
    pendingApifySelection = job.job_id;
    input.value = '';
    status.textContent = `${job.source_records.toLocaleString()} provider rows Ã‚Â· ${job.unique_urls.toLocaleString()} unique URLs Ã‚Â· ${job.seed_batches} starting ${job.seed_batches === 1 ? 'batch' : 'batches'}.`;
    await window.loadApifyPortal();
  } catch (err) {
    status.hidden = true;
    failure.textContent = err.message;
    failure.hidden = false;
  } finally {
    input.disabled = false;
    apifyBusy = false;
    renderApify();
  }
};
$('apifyRefresh').onclick = () => {
  apifyError();
  window.loadApifyPortal();
};
$('apifyImport').onclick = async () => {
  if ($('apifyImport').disabled) return;
  const job = apifySelected();
  apifyBusy = true;
  apifyImporting = true;
  apifyError();
  renderApify();
  try {
    const result = await api('/api/apify/jobs/' + encodeURIComponent(job.id) + '/import', {
      method: 'POST',
    });
    await window.openApifyReview(result.scan_id);
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    apifyImporting = false;
    renderApify();
  }
};
window.openApifyReview = async (scanId) => {
  try {
    await openJob(scanId);
    document.querySelector('[data-tab="centers"]').click();
  } catch (err) {
    error(err);
  }
};
if (currentView === 'scan' && $('apifyScanType').checked) window.loadApifyPortal();

$('apifyConcurrency').oninput = () => {
  apifyConcurrencyDirty = true;
};
$('apifyConcurrencyForm').onsubmit = async (event) => {
  event.preventDefault();
  if (apifyBusy || !apifySelected()) return;
  const value = Number($('apifyConcurrency').value);
  if (!Number.isInteger(value) || value < 1 || value > 32) {
    apifyError('Enter a whole number from 1 to 32.');
    return;
  }
  apifyBusy = true;
  apifyError();
  renderApify();
  try {
    await api('/api/apify/jobs/' + encodeURIComponent(apifySelected().id) + '/concurrency', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ concurrency: value }),
    });
    apifyConcurrencyDirty = false;
    await window.loadApifyPortal();
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    renderApify();
  }
};
$('apifyCheckCapacity').onclick = async () => {
  if ($('apifyCheckCapacity').disabled) return;
  $('apifyCheckCapacity').disabled = true;
  $('apifyCapacity').textContent = 'Checking account limitsÃ¢â‚¬Â¦';
  try {
    const data = await api('/api/apify/capacity');
    $('apifyCapacity').textContent =
      `Account: ${data.max_runs} run slots, ${data.active_runs} in use, ${data.available_runs} available Ã‚Â· ${Number(data.available_memory_gb).toFixed(1)} GB cloud RAM available. Checked ${new Date().toLocaleTimeString()}.`;
  } catch (err) {
    $('apifyCapacity').textContent = err.message;
  } finally {
    renderApify();
  }
};
for (const id of ['apifyPaidPilot', 'apifyQuality', 'apifyBilling', 'apifyPaidBulk'])
  $(id).onchange = renderApify;
async function pilotAction(action, body) {
  const job = apifySelected();
  if (!job) return;
  apifyBusy = true;
  apifyError();
  renderApify();
  try {
    await api('/api/apify/jobs/' + encodeURIComponent(job.id) + '/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    await window.loadApifyPortal();
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    renderApify();
  }
}
$('apifyStartPilot').onclick = () => {
  if (!$('apifyStartPilot').disabled)
    pilotAction('pilot', { confirm_paid: $('apifyPaidPilot').checked });
};
$('apifyApprovePilot').onclick = () => {
  if (!$('apifyApprovePilot').disabled)
    pilotAction('approve-pilot', {
      confirm_quality: $('apifyQuality').checked,
      confirm_billing: $('apifyBilling').checked,
    });
};
$('apifyStartBulk').onclick = async () => {
  if ($('apifyStartBulk').disabled) return;
  const job = apifySelected();
  apifyBusy = true;
  apifyError();
  renderApify();
  const options = (body) => ({
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  try {
    await api(
      '/api/apify/jobs/' + encodeURIComponent(job.id) + '/bulk',
      options({ confirm_paid: $('apifyPaidBulk').checked }),
    );
    await window.loadApifyPortal();
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    renderApify();
  }
};
$('apifyPauseScheduling').onclick = async () => {
  if ($('apifyPauseScheduling').disabled) return;
  apifyBusy = true;
  apifyError();
  renderApify();
  try {
    await api('/api/apify/jobs/' + encodeURIComponent(apifySelected().id) + '/pause-scheduling', {
      method: 'POST',
    });
    await window.loadApifyPortal();
  } catch (err) {
    apifyError(err.message);
  } finally {
    apifyBusy = false;
    renderApify();
  }
};

async function loadApifyActivity() {
  if (apifyRunningLoading) return;
  apifyRunningLoading = true;
  const target = $('apifyRunningRows');
  try {
    const { jobs } = await api('/api/apify/activity', { signal: AbortSignal.timeout(15000) });
    if (currentView !== 'running') return;
    target.innerHTML =
      jobs
        .map(
          (job) =>
            `<article class="history-item"><div><strong>Apify scan Ã‚Â· ${job.unique_primary_urls.toLocaleString()} unique URLs</strong>${badge(job.status.replaceAll('_', ' '))}<p>${job.source_records.toLocaleString()} source records Ã‚Â· ${Object.entries(
              job.counts,
            )
              .map(([state, count]) => `${count} ${escapeHTML(state.replaceAll('_', ' '))}`)
              .join(
                ' Ã‚Â· ',
              )}</p></div><button class="secondary" data-apify-manage="${escapeHTML(job.id)}">Manage Apify scan</button></article>`,
        )
        .join('') || '<p class="helper">No Apify scans running.</p>';
  } catch (err) {
    if (currentView === 'running')
      target.textContent = 'Apify status could not refresh. ' + err.message;
  } finally {
    apifyRunningLoading = false;
  }
}

window.loadApifyListings = async function (page, imported = []) {
  if (page === 'running') return loadApifyActivity();
  const target = $('apifyHistoryRows');
  try {
    const data = await api('/api/apify/jobs');
    if (currentView !== page) return;
    const importedIds = new Set(imported.filter((j) => j.provider === 'apify').map((j) => j.id));
    const activeStates = [
      'running',
      'downloading',
      'billing_pending',
      'submitting',
      'submission_unknown',
    ];
    const label = (j) =>
      j.batches.some((b) => b.state === 'submission_rejected')
        ? 'Start rejected'
        : j.status.replaceAll('_', ' ');
    const jobs = data.jobs
      .filter((j) => j.batches.some((b) => b.run_id || b.state !== 'pending'))
      .filter(
        (j) =>
          !importedIds.has('apify-' + j.id) ||
          j.status === 'paused' ||
          j.batches.some((b) => activeStates.includes(b.state)),
      );
    const pages = Math.ceil(jobs.length / 10);
    apifyHistoryPage = Math.min(apifyHistoryPage, Math.max(0, pages - 1));
    const visible =
      page === 'history' ? jobs.slice(apifyHistoryPage * 10, apifyHistoryPage * 10 + 10) : jobs;
    target.innerHTML =
      visible
        .map(
          (j) =>
            `<article class="history-item"><div><strong>Apify scan Ã‚Â· ${j.unique_primary_urls.toLocaleString()} unique URLs</strong>${badge(label(j))}<p>${escapeHTML(new Date(j.created_at).toLocaleString())} Ã‚Â· ${j.source_records.toLocaleString()} source records Ã‚Â· ${Object.entries(
              j.counts,
            )
              .map(([status, count]) => `${count} ${escapeHTML(status.replaceAll('_', ' '))}`)
              .join(
                ' Ã‚Â· ',
              )}</p>${j.batches.some((b) => b.state === 'submission_rejected') ? `<p role="status">${escapeHTML(j.batches.find((b) => b.state === 'submission_rejected').error || 'Start rejected')} Ã‚Â· Not running; needs attention.</p>` : ''}</div><button class="secondary" data-apify-manage="${escapeHTML(j.id)}">Manage Apify scan</button></article>`,
        )
        .join('') +
      (page === 'history' && pages > 1
        ? `<div class="pagination"><span>Apify scans: page ${apifyHistoryPage + 1} of ${pages}</span><div><button class="secondary" data-apify-page="-1" ${apifyHistoryPage === 0 ? 'disabled' : ''}>Previous</button><button class="secondary" data-apify-page="1" ${apifyHistoryPage >= pages - 1 ? 'disabled' : ''}>Next</button></div></div>`
        : '');
  } catch (err) {
    if (currentView === page)
      target.textContent = 'Apify scan list could not refresh. ' + err.message;
  }
};
document.addEventListener('click', (event) => {
  const manage = event.target.closest('[data-apify-manage]');
  if (manage) {
    pendingApifySelection = manage.dataset.apifyManage;
    window.setScanMode('apify');
    view('scan');
  }
  const page = event.target.closest('[data-apify-page]');
  if (page) {
    apifyHistoryPage += Number(page.dataset.apifyPage);
    loadHistory().catch(error);
  }
});
