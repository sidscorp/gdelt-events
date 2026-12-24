let pillType = 'keyword';

function setType(type) {
  pillType = type;
  document.querySelectorAll('.type-toggle button').forEach(b => b.classList.remove('active'));
  event.target.classList.add('active');
  document.getElementById('keywordFields').style.display = type === 'keyword' ? '' : 'none';
  document.getElementById('semanticFields').style.display = type === 'semantic' ? '' : 'none';
}

function updateThreshold() {
  const val = document.getElementById('pillThreshold').value / 100;
  document.getElementById('thresholdDisplay').textContent = val.toFixed(2);
}

async function createPillFromPortal() {
  const name = document.getElementById('pillName').value.trim();
  const errEl = document.getElementById('createError');
  const successEl = document.getElementById('createSuccess');
  errEl.textContent = ''; successEl.textContent = '';
  if (!name) { errEl.textContent = 'Name required.'; return; }

  let body;
  if (pillType === 'semantic') {
    const description = document.getElementById('pillDescription').value.trim();
    if (!description || description.length < 10) {
      errEl.textContent = 'Description must be at least 10 characters.';
      return;
    }
    const threshold = document.getElementById('pillThreshold').value / 100;
    const scanDays = parseInt(document.getElementById('pillScanDays').value);
    body = { name, pill_type: 'semantic', description, similarity_threshold: threshold, scan_days: scanDays };
  } else {
    const keywords = document.getElementById('pillKeywords').value.trim();
    const scanDesc = document.getElementById('pillScanDesc').checked;
    if (!keywords) { errEl.textContent = 'Keywords required.'; return; }
    body = { name, pill_type: 'keyword', keywords, scan_description: scanDesc };
  }

  const btn = document.getElementById('createPill');
  try {
    btn.disabled = true;
    btn.textContent = 'Creating…';

    const resp = await fetch('/api/pills', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || '',
      },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) { errEl.textContent = data.error || 'Failed'; return; }

    successEl.textContent = `"${name}" created. The initial scan is queued. This page will refresh automatically.`;
    document.getElementById('pillName').value = '';
    document.getElementById('pillKeywords').value = '';
    document.getElementById('pillDescription').value = '';
    setTimeout(() => location.reload(), 3000);
  } catch (err) {
    errEl.textContent = 'Network error: ' + err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Create Pill';
  }
}

async function deletePill(id, name) {
  if (!confirm('Delete "' + name + '" and its topic matches?')) return;
  const response = await fetch('/api/pills/' + id, {
    method: 'DELETE',
    headers: {'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]')?.content || ''},
  });
  if (response.ok) document.getElementById('pill-' + id)?.remove();
  else document.getElementById('createError').textContent = 'Unable to delete this pill. Please try again.';
}
