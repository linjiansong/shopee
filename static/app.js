const form = document.querySelector('#search-form');
const input = document.querySelector('#image-input');
const includeImage = document.querySelector('#include-image');
const imageDraft = document.querySelector('#image-draft');
const maxMB = Number(input.dataset.maxMb) || 10;
const dropzone = document.querySelector('#dropzone');
const preview = document.querySelector('#preview');
const dropTitle = document.querySelector('#drop-title');
const submitButton = document.querySelector('#submit-button');
const statusBox = document.querySelector('#status');
let selectedFile = null;

function selectFile(file) {
  if (!file || input.disabled) return;
  const allowed = ['image/jpeg', 'image/png', 'image/webp', 'image/gif'];
  if (!allowed.includes(file.type)) return showStatus('请上传 JPEG、PNG、WebP 或 GIF 图片。', true);
  if (file.size > maxMB * 1024 * 1024) return showStatus(`图片大小不能超过 ${maxMB} MB。`, true);
  if (selectedFile) URL.revokeObjectURL(preview.src);
  selectedFile = file;
  document.querySelector('#results-section').hidden = true;
  preview.src = URL.createObjectURL(file);
  preview.hidden = false;
  dropTitle.textContent = file.name;
  submitButton.disabled = false;
  statusBox.hidden = true;
}
function showStatus(message, error = false, loading = false) {
  statusBox.hidden = false;
  statusBox.className = `status${error ? ' error' : ''}${loading ? ' loading' : ''}`;
  statusBox.textContent = message;
  if (loading) {
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    statusBox.prepend(spinner);
  }
}
async function readSearch(response) {
  const type = response.headers.get('content-type') || '';
  if (!type.includes('application/x-ndjson')) {
    if (!type.includes('application/json')) throw new Error(`服务未返回搜索数据（HTTP ${response.status}）。`);
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || '请求失败，请稍后重试。');
    return data;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      const lines = (buffer + decoder.decode(value, { stream: !done })).split('\n');
      if (!done) buffer = lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === 'error') throw new Error(event.detail);
        if (event.type === 'result') return event.data;
        if (event.type === 'progress') showStatus(event.message, false, true);
      }
      if (done) break;
    }
    throw new Error('连接提前结束，未收到最终结果。请检查服务端日志。');
  } finally {
    reader.releaseLock();
  }
}
input.addEventListener('change', () => selectFile(input.files[0]));
for (const event of ['dragenter', 'dragover']) dropzone.addEventListener(event, e => { e.preventDefault(); dropzone.classList.add('dragging'); });
for (const event of ['dragleave', 'drop']) dropzone.addEventListener(event, e => { e.preventDefault(); dropzone.classList.remove('dragging'); });
dropzone.addEventListener('drop', e => selectFile(e.dataTransfer.files[0]));
form.addEventListener('submit', async event => {
  event.preventDefault();
  if (!selectedFile || submitButton.disabled) return;
  input.disabled = includeImage.disabled = imageDraft.disabled = submitButton.disabled = true;
  document.querySelector('#results-section').hidden = true;
  showStatus('正在上传商品图片…', false, true);
  try {
    statusBox.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    const body = new FormData();
    body.append('file', selectedFile);
    body.append('include_image', String(includeImage.checked));
    body.append('image_draft', String(imageDraft.checked));
    const response = await fetch('/api/search', {
      method: 'POST', body, headers: { Accept: 'application/x-ndjson' },
    });
    const payload = await readSearch(response);
    const count = renderResults(payload);
    if (count === 0) {
      statusBox.replaceChildren();
      statusBox.hidden = true;
      document.querySelector('#results-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
    } else {
      const stats = payload.stats;
      const summary = stats ? `用时 ${stats.elapsed_seconds} 秒，搜索返回 ${stats.raw} 条，去重后有 ${stats.candidates} 个商品，` : '';
      showStatus(`搜索完成。${summary}入选 ${count} 个。${payload.page ? 'HTML 已保存。' : '未生成 HTML。'}`);
      statusBox.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (error) {
    showStatus(error.message || '网络连接失败，请稍后重试。', true);
  } finally {
    statusBox.classList.remove('loading');
    statusBox.querySelector('.spinner')?.remove();
    input.disabled = includeImage.disabled = imageDraft.disabled = submitButton.disabled = false;
  }
});
function escapeHTML(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
}
function renderResults(data) {
  prepareShopee(data, selectedFile);
  const results = Array.isArray(data.results) ? data.results : [];
  document.querySelector('#generated-page').hidden = !data.page;
  if (data.page) {
    document.querySelector('#generated-page strong').textContent = data.page.draft ? '已保存原图草稿 · 待核实' : '已保存 HTML 商品页';
    document.querySelector('#page-title').textContent = data.page.title;
    document.querySelector('#page-link').href = data.page.url;
    document.querySelector('#page-download').href = data.page.download_url;
  }
  document.querySelector('#matched-title').hidden = results.length === 0;
  document.querySelector('#empty-title').hidden = results.length > 0;
  document.querySelector('#result-count').textContent = results.length || '';
  document.querySelector('#product-label').textContent = data.product || '';
  document.querySelector('#features').innerHTML = (data.visual_features || []).slice(0, 8).map(x => `<span class="feature-chip">${escapeHTML(x)}</span>`).join('');
  const cards = results.map((item, index) => `<article class="result-card">
    <div class="card-top"><span class="market-badge">${escapeHTML(item.marketplace)}</span><span class="rank">候选 ${String(index + 1).padStart(2, '0')}</span></div>
    <h3>${escapeHTML(item.title)}</h3><p class="description">${escapeHTML(item.description || '此页面未提供可用的商品描述摘要。')}</p>
    <div class="score-row"><span>主图相似度 <b class="score match">${Number(item.match_score) || 0}%</b></span></div>
    <a class="card-link" href="${escapeHTML(item.url)}" target="_blank" rel="noopener noreferrer">查看商品页面 <svg viewBox="0 0 24 24"><path d="M14 4h6v6m-11 5L20 4M18 13v6a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h6"/></svg></a>
  </article>`).join('');
  document.querySelector('#results').innerHTML = cards;
  const review = results.length === 0 ? (data.review || []) : [];
  document.querySelector('#review').hidden = review.length === 0;
  document.querySelector('#review-links').innerHTML = review.map(item => `<article class="result-card">
    <div class="card-top"><span class="market-badge">${escapeHTML(item.marketplace)}</span>
      <span>主图相似度 ${Number(item.match_score)} 分 · ${item.same_product ? '低于入选分数' : '未判为同款'}</span></div>
    <h3>${escapeHTML(item.title)}</h3>
    <a class="card-link" href="${escapeHTML(item.url)}" target="_blank" rel="noopener noreferrer">核对商品主图 ↗</a>
  </article>`).join('');
  document.querySelector('#notice').textContent = data.notice || '';
  document.querySelector('#results-section').hidden = false;
  return results.length;
}
