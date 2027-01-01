const $ = (s) => document.querySelector(s);
const BASE_TITLE = 'NatureStone · 天然石材审图与排板';
const state = { projectId: localStorage.getItem('ns_project') || '', projects: [], workspace: null, caps: null, threadId: localStorage.getItem('ns_thread') || '', strategy: 'balanced', activePlanId: '', busy: false, editingSlabId: '', savingSlabId: '', savingDirectoryHandle: null, lastSlabDirectoryHandle: null, editingProjectId: '', archiveDestinations: new Map(), archiveErrors: new Map(), archiveHandledProject: '', archiveHandledIds: new Set(), archiveBusy: false };

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}), 'X-User-Id': 'web-user', 'X-User-Role': 'admin' };
  if (options.body && typeof options.body === 'string' && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, { ...options, headers });
  if (!res.ok) {
    let msg = `请求失败 (${res.status})`;
    try { const body = await res.json(); msg = body.error?.message || body.detail?.[0]?.msg || msg; } catch (_) {}
    const error = new Error(msg); error.status = res.status; throw error;
  }
  return res.status === 204 ? null : res.json();
}
const esc = (v = '') => String(v).replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
function toast(message, duration = 3500) { const el = $('#toast'); el.textContent = message; el.classList.add('show'); clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('show'), duration); }
function fmtNumber(n, digits = 1) { return Number(n || 0).toFixed(digits).replace(/\.0+$/, ''); }
function timeLabel(v) { if (!v) return ''; return new Date(v).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }); }

async function boot() {
  $('#projectForm').addEventListener('submit', saveProject);
  $('#newProjectBtn').onclick = () => openProjectDialog();
  $('#welcomeCreate').onclick = () => openProjectDialog();
  $('#renameProjectBtn').onclick = () => openProjectDialog(state.projectId);
  $('#cancelProjectBtn').onclick = () => $('#projectDialog').close();
  $('#projectDialog').addEventListener('close', () => { state.editingProjectId = ''; $('#projectForm').reset(); });
  $('#projectSelect').onchange = async e => { state.projectId = e.target.value; state.threadId = ''; localStorage.setItem('ns_project', state.projectId); await loadWorkspace(); };
  $('#drawingFile').onchange = uploadDrawing;
  document.querySelectorAll('[data-strategy]').forEach(b => b.onclick = () => { state.strategy = b.dataset.strategy; document.querySelectorAll('[data-strategy]').forEach(x => x.classList.toggle('active', x === b)); generatePlan(); });
  $('#chatForm').onsubmit = sendChat;
  $('#slabEditForm')?.addEventListener('submit', submitSlabEdit);
  $('#slabSaveForm')?.addEventListener('submit', submitSlabSave);
  $('#cancelSlabEdit')?.addEventListener('click', () => $('#slabEditDialog').close());
  $('#cancelSlabSave')?.addEventListener('click', () => $('#slabSaveDialog').close());
  $('#pickSlabSaveDirectory')?.addEventListener('click', chooseSlabSaveDirectory);
  $('#slabEditDialog')?.addEventListener('close', () => { state.editingSlabId = ''; });
  $('#slabSaveDialog')?.addEventListener('close', () => { state.savingSlabId = ''; state.savingDirectoryHandle = null; });
  $('#openArchiveWindowBtn')?.addEventListener('click', openArchiveWindow);
  $('#closeArchiveWindowBtn')?.addEventListener('click', () => $('#archiveWindowDialog').close());
  $('#runArchiveBatchBtn')?.addEventListener('click', runArchiveBatch);
  $('#archiveWindowDialog')?.addEventListener('close', () => { state.archiveErrors.clear(); setArchiveDialogError(''); });
  $('#chatInput').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(e); } });
  try {
    [state.caps, state.projects] = await Promise.all([api('/api/capabilities'), api('/api/projects')]);
    renderCapabilities();
    if (state.projectId && !state.projects.some(p => p.id === state.projectId)) state.projectId = '';
    if (!state.projectId && state.projects.length) state.projectId = state.projects.at(-1).id;
    renderProjectOptions();
    if (state.projectId) await loadWorkspace(); else showWelcome();
  } catch (e) { toast(e.message); showWelcome(); }
}

function renderCapabilities() {
  const badge = $('#aiBadge'), on = state.caps.ai_configured;
  badge.classList.toggle('on', on); badge.classList.toggle('off', !on);
  badge.querySelector('span').textContent = on ? `多模态已连接 · ${state.caps.ai_model}` : '多模态待配置';
  $('#assistantStatus').textContent = on ? `视觉与对话已连接 · ${state.caps.ai_model}` : '未配置模型；核心审图与排板仍可使用';
  window.OriginalDxfUI?.decorateCapabilities(state.caps);
}
function renderProjectOptions() {
  const select = $('#projectSelect'); select.innerHTML = '<option value="">尚未选择</option>' + state.projects.map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join(''); select.value = state.projectId;
}
function showWelcome() { $('#welcome').classList.remove('hidden'); $('#projectView').classList.add('hidden'); document.title = BASE_TITLE; }

function openProjectDialog(projectId = '') {
  const project = state.projects.find(p => p.id === projectId);
  state.editingProjectId = project?.id || '';
  $('#projectDialogEyebrow').textContent = project ? '修改项目' : '新项目';
  $('#projectDialogTitle').textContent = project ? '修改项目档案' : '为一批石材建立独立档案';
  $('#submitProject').textContent = project ? '保存修改' : '创建项目';
  $('#newProjectName').value = project?.name || ''; $('#newProjectDescription').value = project?.description || '';
  $('#projectDialog').showModal();
  requestAnimationFrame(() => { const input = $('#newProjectName'); input.focus(); input.select(); });
}

async function saveProject(e) {
  e.preventDefault(); const name = $('#newProjectName').value.trim(); if (!name) { toast('请输入项目名称'); $('#newProjectName').focus(); return; }
  const editingId = state.editingProjectId, button = $('#submitProject'); button.disabled = true;
  try {
    const payload = JSON.stringify({ name, description: $('#newProjectDescription').value.trim() });
    const project = editingId ? await api(`/api/projects/${editingId}`, { method: 'PATCH', body: payload }) : await api('/api/projects', { method: 'POST', body: payload });
    if (editingId) { const index = state.projects.findIndex(p => p.id === editingId); if (index >= 0) state.projects[index] = project; } else state.projects.push(project);
    state.projectId = project.id; localStorage.setItem('ns_project', project.id); $('#projectDialog').close(); renderProjectOptions(); await loadWorkspace(); toast(editingId ? '项目名称已更新' : '项目已建立');
  } catch (err) { toast(err.message); } finally { button.disabled = false; }
}
async function loadWorkspace() {
  state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace();
  const savedThread = localStorage.getItem('ns_thread_' + state.projectId);
  if (savedThread) { state.threadId = savedThread; try { await loadMessages(); } catch (_) { state.threadId = ''; } }
  if (!state.threadId && state.workspace.original_dxf_jobs?.length) {
    state.threadId = state.workspace.original_dxf_jobs.at(-1).conversation_id;
    localStorage.setItem('ns_thread_' + state.projectId, state.threadId);
    try { await loadMessages(); } catch (_) { state.threadId = ''; }
  }
}

function renderWorkspace() {
  const w = state.workspace; $('#welcome').classList.add('hidden'); $('#projectView').classList.remove('hidden'); $('#projectName').textContent = w.project.name; document.title = `${w.project.name} · NatureStone`; $('#projectDescription').textContent = w.project.description || `创建于 ${timeLabel(w.project.created_at)} · 项目 ${w.project.id}`;
  const confirmedSlabs = w.slabs.filter(s => s.status === 'confirmed' && s.scan_cleanup_id).length;
  const cleanups = w.scan_cleanups || [], confirmedCleanups = cleanups.filter(s => s.status === 'confirmed').length;
  const steps = [[confirmedCleanups > 0, `扫描清理 ${confirmedCleanups}/${cleanups.length}`], [confirmedSlabs > 0, `大板 ${confirmedSlabs}/${w.slabs.length}`], [w.plans.length > 0, `方案 ${w.plans.length}`], [w.plans.some(p => p.status === 'final'), '已定稿']];
  $('#flowSteps').innerHTML = steps.map(([done, text]) => `<span class="flow-step ${done ? 'done' : ''}">${text}</span>`).join(''); renderParts(); renderSlabs(); renderPlans(); window.ScanCleanupUI?.setProject(state.projectId); window.ArchiveTrayUI?.sync();
}

function renderParts() {
  // 上传区只保留一个按钮；审图分析、生成、修改与确认均在项目助理对话中完成。
  const box = $('#partsList');
  if (box) { box.classList.add('hidden'); box.innerHTML = ''; }
}
window.confirmPart = async id => { try { await api(`/api/parts/${id}/confirm`, { method: 'POST' }); await loadWorkspace(); toast('零件已人工确认'); } catch (e) { toast(e.message); } };
window.resolveFinding = async (pid, fid) => { try { await api(`/api/parts/${pid}/findings/${fid}`, { method: 'POST', body: JSON.stringify({ decision: 'resolved' }) }); await loadWorkspace(); } catch (e) { toast(e.message); } };
window.decideAuditIssue = async (reportId, issueIndex, decision, button) => { if (button) button.disabled = true; try { await api(`/api/audit-reports/${reportId}/issues/${issueIndex}/decision`, { method: 'POST', body: JSON.stringify({ decision }) }); await loadWorkspace(); toast(decision === 'dismissed' ? '已忽略该图纸级问题' : '已将该图纸级问题标为已处理'); } catch (e) { if (button) button.disabled = false; toast(e.message); } };

async function uploadDrawing(e) {
  const file = e.target.files[0]; if (!file) return; e.target.value = '';
  try {
    e.target.closest('label').classList.add('disabled');
    const threadQuery = file.name.toLowerCase().endsWith('.dxf') && window.OriginalDxfUI ? await window.OriginalDxfUI.uploadQuery() : '';
    const r = await api(`/api/projects/${state.projectId}/artifacts?kind=drawing&filename=${encodeURIComponent(file.name)}${threadQuery}`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer() });
    await loadWorkspace();
    toast(r.original_dxf_job ? `审图完成：分析结果已发送到项目助理，请选择保存位置生成原位 DXF` : r.parts.length ? `已读取 ${r.parts.length} 个几何候选，等待人工确认` : `PDF 已接收，读取 ${r.observations.length} 条文字候选`, 7000);
  } catch (err) { toast(err.message); await loadWorkspace(); } finally { e.target.closest('label').classList.remove('disabled'); }
}

function renderSlabs() {
  const slabs = state.workspace.slabs, box = $('#slabsList');
  if (!slabs.length) { box.innerHTML = '<div class="empty-state" style="grid-column:1/-1">还没有实测大板档案。完成“大板扫描图清理”并确认后，系统会自动识别宽高、轮廓和表面参数，再在此等待人工审核。</div>'; return; }
  box.innerHTML = slabs.map(s => {
    const xs = s.outline.map(p => p.x / 1000), ys = s.outline.map(p => p.y / 1000);
    const width = s.measured_width_um ? s.measured_width_um / 1000 : Math.max(...xs) - Math.min(...xs), height = s.measured_height_um ? s.measured_height_um / 1000 : Math.max(...ys) - Math.min(...ys);
    const measured = Boolean(s.scan_cleanup_id), confirmed = s.status === 'confirmed', draft = s.status === 'draft';
    const badge = confirmed ? (measured ? '系统实测 · 人工已审核' : '旧版手工录入 · 仅存档') : draft ? (measured ? '系统实测 · 待人工审核' : '待确认') : esc(s.status);
    const lab = s.surface.mean_lab.map(v => Number(v).toFixed(2)).join(' / ');
    const image = measured ? `<img class="slab-archive-img" src="/api/scan-cleanups/${s.scan_cleanup_id}/layers/final_effect_base?v=${encodeURIComponent(s.corrected_at || s.id)}" alt="${esc(s.label)} 实测归档图">` : '<div class="slab-preview"></div>';
    const edited = s.corrected_by ? `<p class="slab-correction-note">已人工校正 · ${esc(s.corrected_by)} · ${esc(timeLabel(s.corrected_at))}${s.correction_note ? ' · ' + esc(s.correction_note) : ''}</p>` : '';
    return `<article class="slab-card-ui"><header><b>${esc(s.label)}</b><span class="tag ${confirmed && measured ? 'ok' : ''}">${badge}</span></header>${image}<div class="slab-meta"><span><b>${fmtNumber(width, 2)} × ${fmtNumber(height, 2)} mm</b></span><span>恢复底色 L*a*b* ${lab}</span></div><div class="slab-meta"><span>纹理角度 ${fmtNumber(s.surface.vein_angle_deg, 2)}° · 纹理强度 ${fmtNumber(s.surface.vein_strength, 3)}</span><span>底色波动 ${fmtNumber(s.surface.color_variation, 3)}</span></div><div class="slab-meta"><span>${s.outline.length} 轮廓顶点 · 人工瑕疵避让区 ${s.restrictions.filter(r => r.status === 'confirmed').length}</span><span>来源：${s.surface.source === 'measured' ? '扫描实测' : esc(s.surface.source)}</span></div>${edited}<div class="slab-card-actions"><div class="buttons">${measured ? `<button class="button ghost" onclick="openSlabEdit('${s.id}')">编辑</button><button class="button secondary" onclick="openSlabSave('${s.id}')">保存</button>` : ''}</div>${confirmed ? '' : `<button class="button primary" onclick="confirmSlab('${s.id}')">${measured ? '审核通过并建档' : '人工确认'}</button>`}</div></article>`;
  }).join('');
}
window.confirmSlab = async id => { try { await api(`/api/slabs/${id}/confirm`, { method: 'POST' }); await loadWorkspace(); toast('已审核通过：系统实测尺寸、轮廓、底色和纹理参数锁定为排板依据'); } catch (e) { toast(e.message); } };

window.openSlabEdit = id => {
  const s = state.workspace.slabs.find(item => item.id === id); if (!s) return; state.editingSlabId = id;
  const xs = s.outline.map(p => p.x / 1000), ys = s.outline.map(p => p.y / 1000);
  $('#slabEditTitle').textContent = `编辑实测参数 · ${s.label}`;
  $('#slabEditWidth').value = s.measured_width_um ? s.measured_width_um / 1000 : (Math.max(...xs) - Math.min(...xs)).toFixed(2);
  $('#slabEditHeight').value = s.measured_height_um ? s.measured_height_um / 1000 : (Math.max(...ys) - Math.min(...ys)).toFixed(2);
  $('#slabEditL').value = s.surface.mean_lab[0]; $('#slabEditA').value = s.surface.mean_lab[1]; $('#slabEditB').value = s.surface.mean_lab[2];
  $('#slabEditAngle').value = s.surface.vein_angle_deg; $('#slabEditStrength').value = s.surface.vein_strength; $('#slabEditVariation').value = s.surface.color_variation; $('#slabEditNote').value = '';
  $('#slabEditDialog').showModal();
};
async function submitSlabEdit(e) {
  e.preventDefault(); const id = state.editingSlabId; if (!id) return; const button = $('#submitSlabEdit');
  const body = { width_mm: Number($('#slabEditWidth').value), height_mm: Number($('#slabEditHeight').value), mean_lab: [Number($('#slabEditL').value), Number($('#slabEditA').value), Number($('#slabEditB').value)], vein_angle_deg: Number($('#slabEditAngle').value), vein_strength: Number($('#slabEditStrength').value), color_variation: Number($('#slabEditVariation').value), note: $('#slabEditNote').value.trim() };
  try { button.disabled = true; await api(`/api/slabs/${id}/measured`, { method: 'POST', body: JSON.stringify(body) }); $('#slabEditDialog').close(); state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); window.ArchiveTrayUI?.requeue(id); toast('实测参数校正已保存，并已重绘带新尺寸的归档展示图'); } catch (err) { toast(err.message); } finally { button.disabled = false; }
}

const SLAB_SAVE_DB = 'naturestone-ui-state', SLAB_SAVE_STORE = 'handles', SLAB_SAVE_HANDLE_KEY = 'last-slab-save-directory';
function setSlabSaveError(message = '') {
  const box = $('#slabSaveError'); if (!box) return;
  box.textContent = message; box.classList.toggle('hidden', !message);
}
function slabSavePngName(value) {
  let name = value.trim();
  if (!name) throw new Error('请填写文件名');
  if (!name.toLowerCase().endsWith('.png')) name += '.png';
  if (name === '.png' || name === '..png' || /[<>:"/\\|?*\x00-\x1f]/.test(name) || /[. ]$/.test(name.replace(/\.png$/i, ''))) throw new Error('文件名包含不可用字符，请修改后重试');
  return name;
}
function slabSaveSubfolderParts(value) {
  const normalized = value.trim().replace(/\\/g, '/');
  if (!normalized) return [];
  if (normalized.startsWith('/') || /^[A-Za-z]:/.test(normalized)) throw new Error('新建子文件夹请填写所选文件夹内的相对路径');
  const parts = normalized.split('/').filter(Boolean);
  for (const part of parts) {
    if (part === '.' || part === '..' || /[<>:"|?*\x00-\x1f]/.test(part) || /[. ]$/.test(part)) throw new Error('子文件夹名称包含不可用字符：' + part);
  }
  return parts;
}
async function loadLastSlabDirectoryHandle(key = SLAB_SAVE_HANDLE_KEY) {
  if (!window.indexedDB) return null;
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(SLAB_SAVE_DB, 1);
    request.onupgradeneeded = () => { if (!request.result.objectStoreNames.contains(SLAB_SAVE_STORE)) request.result.createObjectStore(SLAB_SAVE_STORE); };
    request.onerror = () => reject(request.error || new Error('无法读取上次保存位置'));
    request.onsuccess = () => {
      const db = request.result;
      try {
        const get = db.transaction(SLAB_SAVE_STORE, 'readonly').objectStore(SLAB_SAVE_STORE).get(key);
        get.onsuccess = () => { db.close(); resolve(get.result || null); };
        get.onerror = () => { db.close(); reject(get.error || new Error('无法读取上次保存位置')); };
      } catch (err) { db.close(); reject(err); }
    };
  });
}
async function rememberSlabDirectoryHandle(handle, key = SLAB_SAVE_HANDLE_KEY) {
  if (!window.indexedDB) return;
  await new Promise((resolve, reject) => {
    const request = indexedDB.open(SLAB_SAVE_DB, 1);
    request.onupgradeneeded = () => { if (!request.result.objectStoreNames.contains(SLAB_SAVE_STORE)) request.result.createObjectStore(SLAB_SAVE_STORE); };
    request.onerror = () => reject(request.error || new Error('无法记住保存位置'));
    request.onsuccess = () => {
      const db = request.result;
      try {
        const transaction = db.transaction(SLAB_SAVE_STORE, 'readwrite');
        transaction.objectStore(SLAB_SAVE_STORE).put(handle, key);
        transaction.oncomplete = () => { db.close(); resolve(); };
        transaction.onerror = () => { db.close(); reject(transaction.error || new Error('无法记住保存位置')); };
        transaction.onabort = () => { db.close(); reject(transaction.error || new Error('无法记住保存位置')); };
      } catch (err) { db.close(); reject(err); }
    };
  });
}
async function fetchSlabArchiveBlob(id) {
  const response = await fetch('/api/slabs/' + encodeURIComponent(id) + '/archive-image?v=' + Date.now(), { headers: { 'X-User-Id': 'web-user', 'X-User-Role': 'admin' }, cache: 'no-store' });
  if (!response.ok) {
    let message = '读取归档图片失败 (' + response.status + ')';
    try { const body = await response.json(); message = body.error?.message || body.detail?.[0]?.msg || message; } catch (_) {}
    throw new Error(message);
  }
  const blob = await response.blob();
  if (!blob.size) throw new Error('归档图片内容为空，未写入文件');
  return blob;
}
async function writeSlabArchiveFile(rootHandle, parts, filename, blob) {
  let folder = rootHandle;
  for (const part of parts) folder = await folder.getDirectoryHandle(part, { create: true });
  const fileHandle = await folder.getFileHandle(filename, { create: true });
  const writable = await fileHandle.createWritable();
  try { await writable.write(blob); await writable.close(); } catch (err) { try { await writable.abort(); } catch (_) {} throw err; }
  return parts.concat(filename).join('\\');
}
window.openSlabSave = async id => {
  const s = state.workspace.slabs.find(item => item.id === id); if (!s) return;
  state.savingSlabId = id; state.savingDirectoryHandle = null; setSlabSaveError('');
  const number = s.label.split('·')[0].trim(), material = s.label.includes('·') ? s.label.split('·')[1].trim() : '大板';
  $('#slabSaveTitle').textContent = '保存带标注归档图 · ' + s.label;
  $('#slabSaveFilename').value = number + '_' + material + '_实测档案.png';
  const browserCanPick = typeof window.showDirectoryPicker === 'function';
  const directoryInput = $('#slabSaveDirectory'), subfolderInput = $('#slabSaveSubfolder');
  if (browserCanPick) {
    directoryInput.readOnly = true; directoryInput.value = '正在恢复上次文件夹…'; directoryInput.placeholder = '请点击右侧“选择文件夹…”';
    $('#slabSaveHint').textContent = '默认使用上次保存的文件夹，可直接点“保存图片”；也可重新选择位置。填写相对子文件夹后，保存时会逐级创建文件夹并写入 PNG 文件。';
  } else {
    directoryInput.readOnly = false; directoryInput.value = localStorage.getItem('ns_last_save_dir') || 'C:/Users/drago/Desktop/大板归档'; directoryInput.placeholder = '例如：C:\\Users\\drago\\Desktop\\大板归档\\B组';
    $('#slabSaveHint').textContent = '当前浏览器不支持文件夹选择器，请填写完整文件夹路径；可在下方追加相对子文件夹。保存时会自动建立完整目录并写入 PNG 文件，扩展名会自动补全。';
  }
  subfolderInput.value = localStorage.getItem('ns_last_save_subfolder') || '';
  $('#slabSaveDialog').showModal();
  if (!browserCanPick) return;
  let handle = state.lastSlabDirectoryHandle;
  if (!handle) { try { handle = await loadLastSlabDirectoryHandle(); } catch (_) { handle = null; } }
  if (state.savingSlabId !== id || !$('#slabSaveDialog').open || state.savingDirectoryHandle) return;
  if (handle) {
    state.lastSlabDirectoryHandle = handle; state.savingDirectoryHandle = handle;
    directoryInput.value = handle.name || '上次选择的文件夹';
  } else { directoryInput.value = ''; directoryInput.placeholder = '请点击右侧“选择文件夹…”'; }
};
async function chooseSlabSaveDirectory() {
  if (typeof window.showDirectoryPicker !== 'function') { setSlabSaveError('当前浏览器不支持文件夹选择器，请直接填写完整文件夹路径'); return; }
  const button = $('#pickSlabSaveDirectory'), input = $('#slabSaveDirectory');
  const originalText = button.textContent; setSlabSaveError('');
  try {
    button.disabled = true; button.textContent = '等待选择文件夹…';
    const options = { id: 'naturestone-slab-archive', mode: 'readwrite' };
    const startHandle = state.savingDirectoryHandle || state.lastSlabDirectoryHandle;
    if (startHandle) options.startIn = startHandle;
    const handle = await window.showDirectoryPicker(options);
    state.savingDirectoryHandle = handle;
    input.value = handle.name || '已选择文件夹';
  } catch (err) {
    if (err?.name !== 'AbortError') { const message = err?.message || '无法打开文件夹选择器，请确认使用支持该功能的浏览器'; setSlabSaveError(message); toast(message, 8000); }
  } finally { button.disabled = false; button.textContent = originalText; }
}
async function submitSlabSave(e) {
  e.preventDefault(); const id = state.savingSlabId; if (!id) return;
  const button = $('#submitSlabSave'), cancelButton = $('#cancelSlabSave'), pickButton = $('#pickSlabSaveDirectory');
  const subfolderText = $('#slabSaveSubfolder').value.trim(); setSlabSaveError('');
  let filename, subfolders;
  try { filename = slabSavePngName($('#slabSaveFilename').value); subfolders = slabSaveSubfolderParts(subfolderText); }
  catch (err) { setSlabSaveError(err.message); toast(err.message, 8000); return; }
  const browserCanPick = typeof window.showDirectoryPicker === 'function';
  const handle = state.savingDirectoryHandle;
  if (browserCanPick && !handle) { const message = '请先点击“选择文件夹…”选择保存位置'; setSlabSaveError(message); toast(message); pickButton.focus(); return; }
  const originalText = button.textContent;
  try {
    button.disabled = true; if (cancelButton) cancelButton.disabled = true; if (pickButton) pickButton.disabled = true;
    if (browserCanPick) {
      if (typeof handle.requestPermission === 'function') {
        button.textContent = '等待浏览器确认文件夹写入权限…';
        const permission = await handle.requestPermission({ mode: 'readwrite' });
        if (permission !== 'granted') throw new Error('未获得该文件夹的写入权限，请点击“选择文件夹…”重新选择');
      }
      button.textContent = '正在读取最新归档图…';
      const blob = await fetchSlabArchiveBlob(id);
      button.textContent = '正在建立文件夹并保存…';
      const relative = await writeSlabArchiveFile(handle, subfolders, filename, blob);
      state.lastSlabDirectoryHandle = handle; localStorage.setItem('ns_last_save_subfolder', subfolderText);
      try { await rememberSlabDirectoryHandle(handle); } catch (_) {}
      state.archiveDestinations.set(id, handle); try { await rememberSlabDirectoryHandle(handle, 'archive-slab:' + id); } catch (_) {}
      $('#slabSaveDialog').close(); window.ArchiveTrayUI?.markArchived(id);
      toast('已保存到上次文件夹「' + (handle.name || '已选择') + '」：' + relative, 8000);
    } else {
      const directory = $('#slabSaveDirectory').value.trim(); if (!directory) { const message = '请填写完整保存文件夹路径'; setSlabSaveError(message); toast(message); return; }
      const targetDirectory = subfolders.length ? directory.replace(/[\\/]+$/, '') + '\\' + subfolders.join('\\') : directory;
      button.textContent = '正在建立文件夹并保存…';
      const result = await api('/api/slabs/' + id + '/save-image', { method: 'POST', body: JSON.stringify({ directory: targetDirectory, filename }) });
      localStorage.setItem('ns_last_save_dir', directory); localStorage.setItem('ns_last_save_subfolder', subfolderText);
      $('#slabSaveDialog').close(); window.ArchiveTrayUI?.markArchived(id); toast('已保存：' + result.saved_to, 8000);
    }
  } catch (err) { const message = err?.message || '保存失败，请检查文件夹写入权限后重试'; setSlabSaveError(message); toast(message, 8000); }
  finally { button.disabled = false; if (cancelButton) cancelButton.disabled = false; if (pickButton) pickButton.disabled = false; button.textContent = originalText; }
}

function archiveHandledStorageKey() { return 'ns_archive_handled_' + state.projectId; }
function syncArchiveHandled() {
  if (state.archiveHandledProject === state.projectId) return;
  state.archiveHandledProject = state.projectId;
  try { state.archiveHandledIds = new Set(JSON.parse(localStorage.getItem(archiveHandledStorageKey()) || '[]')); } catch (_) { state.archiveHandledIds = new Set(); }
  state.archiveErrors.clear();
}
function persistArchiveHandled() {
  try { localStorage.setItem(archiveHandledStorageKey(), JSON.stringify(Array.from(state.archiveHandledIds))); } catch (_) {}
}
function archiveEligibleSlabs() {
  const slabs = state.workspace?.slabs || [];
  return slabs.filter(s => s.scan_cleanup_id && s.surface?.source === 'measured' && (s.status === 'draft' || s.status === 'confirmed'));
}
function archivePendingSlabs() {
  syncArchiveHandled();
  return archiveEligibleSlabs().filter(s => !state.archiveHandledIds.has(s.id));
}
function syncArchiveTray() {
  const tray = $('#archiveTray'); if (!tray) return;
  syncArchiveHandled();
  const pending = archivePendingSlabs();
  tray.classList.toggle('hidden', !pending.length);
  if (pending.length) $('#archiveTraySummary').textContent = pending.length + ' 张大板暂存待归档：' + pending.map(s => s.label).join('、');
  if ($('#archiveWindowDialog')?.open && !state.archiveBusy) renderArchiveQueue();
}
function setArchiveDialogError(message = '') {
  const box = $('#archiveQueueError'); if (!box) return;
  box.textContent = message; box.classList.toggle('hidden', !message);
}
function archiveDefaultFilename(slab) {
  const number = slab.label.split('·')[0].trim(), material = slab.label.includes('·') ? slab.label.split('·')[1].trim() : '大板';
  return number + '_' + material + '_实测档案.png';
}
async function hydrateArchiveDestination(id) {
  if (state.archiveDestinations.has(id)) return;
  let handle = null;
  try { handle = await loadLastSlabDirectoryHandle('archive-slab:' + id); } catch (_) { handle = null; }
  if (!handle) {
    if (!state.lastSlabDirectoryHandle) { try { state.lastSlabDirectoryHandle = await loadLastSlabDirectoryHandle(); } catch (_) {} }
    handle = state.lastSlabDirectoryHandle;
  }
  if (handle) state.archiveDestinations.set(id, handle);
}
function updateArchiveBatchButton() {
  const button = $('#runArchiveBatchBtn'); if (!button) return;
  const count = document.querySelectorAll('#archiveQueueList .archive-pick:checked').length;
  button.disabled = state.archiveBusy || count === 0;
  button.textContent = state.archiveBusy ? '正在统一归档…' : '统一归档所选（' + count + '）';
  const closeButton = $('#closeArchiveWindowBtn'); if (closeButton) closeButton.disabled = state.archiveBusy;
}
function renderArchiveQueue() {
  const list = $('#archiveQueueList'); if (!list) return;
  const pending = archivePendingSlabs();
  if (!pending.length) {
    list.innerHTML = '<div class="empty-state">归档窗口中没有待归档的大板。</div>';
    updateArchiveBatchButton(); return;
  }
  list.innerHTML = pending.map(s => {
    const handle = state.archiveDestinations.get(s.id), error = state.archiveErrors.get(s.id) || '';
    const statusNote = s.status === 'confirmed' ? '建档已审核 · 可随时归档' : '整板清理已确认 · 建档待人工审核，可先归档当前展示图';
    return '<div class="archive-row ' + (error ? 'is-failed' : '') + '" data-archive-row="' + s.id + '">' +
      '<input type="checkbox" class="archive-pick" data-archive-id="' + s.id + '" checked aria-label="选择归档 ' + esc(s.label) + '">' +
      '<img src="/api/scan-cleanups/' + s.scan_cleanup_id + '/layers/final_effect_base?v=' + encodeURIComponent(s.corrected_at || s.id) + '" alt="' + esc(s.label) + ' 归档预览">' +
      '<div class="archive-row-info"><strong>' + esc(s.label) + '</strong><small>' + statusNote + '</small>' +
      '<div class="archive-row-dest"><span class="archive-dest-label ' + (handle ? 'ready' : '') + '">' + (handle ? '保存到：' + esc(handle.name || '已选择文件夹') : '尚未选择保存位置') + '</span>' +
      '<button type="button" class="button ghost archive-pick-dir" data-archive-dir="' + s.id + '">' + (handle ? '重新选择…' : '选择位置…') + '</button></div>' +
      (error ? '<span class="archive-row-error">' + esc(error) + '</span>' : '') + '</div></div>';
  }).join('');
  list.querySelectorAll('[data-archive-dir]').forEach(button => { button.onclick = () => chooseArchiveDestination(button.dataset.archiveDir); });
  list.querySelectorAll('.archive-pick').forEach(box => { box.onchange = updateArchiveBatchButton; });
  updateArchiveBatchButton();
}
async function openArchiveWindow() {
  const pending = archivePendingSlabs();
  if (!pending.length) { toast('归档窗口中没有待归档的大板'); return; }
  state.archiveErrors.clear(); setArchiveDialogError('');
  await Promise.all(pending.map(s => hydrateArchiveDestination(s.id)));
  renderArchiveQueue();
  $('#archiveWindowDialog').showModal();
}
async function chooseArchiveDestination(id) {
  if (typeof window.showDirectoryPicker !== 'function') { setArchiveDialogError('当前浏览器不支持文件夹选择器，请使用 Edge 或 Chrome 桌面版'); return; }
  const slab = archiveEligibleSlabs().find(s => s.id === id); if (!slab) return;
  const button = document.querySelector('[data-archive-dir="' + id + '"]'); const originalText = button?.textContent || '选择位置…';
  try {
    if (button) { button.disabled = true; button.textContent = '等待选择…'; }
    const options = { id: 'naturestone-slab-archive', mode: 'readwrite' };
    const existing = state.archiveDestinations.get(id);
    if (existing) options.startIn = existing;
    const handle = await window.showDirectoryPicker(options);
    state.archiveDestinations.set(id, handle); state.archiveErrors.delete(id); setArchiveDialogError('');
    try { await rememberSlabDirectoryHandle(handle, 'archive-slab:' + id); } catch (_) {}
    renderArchiveQueue();
  } catch (err) {
    if (err?.name !== 'AbortError') { const message = err?.message || '无法选择保存位置'; state.archiveErrors.set(id, message); renderArchiveQueue(); }
    else if (button) { button.disabled = false; button.textContent = originalText; }
  }
}
async function runArchiveBatch() {
  if (state.archiveBusy) return;
  const ids = Array.from(document.querySelectorAll('#archiveQueueList .archive-pick:checked')).map(box => box.dataset.archiveId);
  if (!ids.length) { setArchiveDialogError('请至少勾选一张要归档的大板'); return; }
  state.archiveBusy = true; state.archiveErrors.clear(); setArchiveDialogError(''); renderArchiveQueue();
  const succeeded = [], failed = [];
  for (const id of ids) {
    const slab = archiveEligibleSlabs().find(s => s.id === id);
    try {
      if (!slab) throw new Error('该大板已不在待归档范围');
      const handle = state.archiveDestinations.get(id);
      if (!handle) throw new Error('尚未选择保存位置');
      if (typeof handle.requestPermission === 'function') {
        const permission = await handle.requestPermission({ mode: 'readwrite' });
        if (permission !== 'granted') throw new Error('未获得该文件夹的写入权限，请重新选择位置');
      }
      const blob = await fetchSlabArchiveBlob(id);
      const relative = await writeSlabArchiveFile(handle, [], archiveDefaultFilename(slab), blob);
      state.lastSlabDirectoryHandle = handle;
      try { await rememberSlabDirectoryHandle(handle); await rememberSlabDirectoryHandle(handle, 'archive-slab:' + id); } catch (_) {}
      succeeded.push({ id, label: slab.label, folder: handle.name || '已选择文件夹', relative });
    } catch (err) { failed.push(id); state.archiveErrors.set(id, err?.message || '归档失败'); }
  }
  state.archiveBusy = false;
  for (const item of succeeded) window.ArchiveTrayUI.markArchived(item.id);
  if (!failed.length) {
    $('#archiveWindowDialog').close(); window.ArchiveTrayUI.sync();
    toast('已统一归档 ' + succeeded.length + ' 张大板：' + succeeded.map(item => item.label).join('、'), 8000);
    return;
  }
  renderArchiveQueue();
  const summary = succeeded.length ? '已归档 ' + succeeded.length + ' 张；' : '';
  setArchiveDialogError(summary + failed.length + ' 张未完成，已保留在归档窗口中。请检查下方红色原因后重试。');
  toast(summary + failed.length + ' 张归档失败，失败项仍保留在归档窗口', 8000);
}
window.ArchiveTrayUI = {
  sync: syncArchiveTray,
  open: openArchiveWindow,
  enqueue(id) { syncArchiveHandled(); state.archiveHandledIds.delete(id); persistArchiveHandled(); syncArchiveTray(); },
  markArchived(id) { syncArchiveHandled(); state.archiveHandledIds.add(id); state.archiveErrors.delete(id); persistArchiveHandled(); syncArchiveTray(); },
  requeue(id) { syncArchiveHandled(); state.archiveHandledIds.delete(id); persistArchiveHandled(); syncArchiveTray(); },
};

async function generatePlan() {
  if (state.busy) return; if (!state.workspace.parts.some(p => p.status === 'confirmed') || !state.workspace.slabs.some(s => s.status === 'confirmed' && s.scan_cleanup_id)) { toast('请先人工确认至少一个零件，并在“大板扫描图清理”中确认一张大板；旧版手工录入大板不能直接排板'); return; }
  state.busy = true; renderPlansLoading();
  try { const plan = await api(`/api/projects/${state.projectId}/plans`, { method: 'POST', body: JSON.stringify({ strategy: state.strategy }) }); state.activePlanId = plan.id; state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); toast('方案已生成并通过独立校验'); } catch (e) { state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); toast(e.message); } finally { state.busy = false; }
}
function renderPlansLoading() { $('#planArea').className = 'empty-state'; $('#planArea').innerHTML = '<span class="spin" style="border-color:#9eb5a8;border-top-color:#28594b"></span>　正在检查边界、避让、间距并生成可复核方案…'; }

function renderPlans() {
  const plans = state.workspace.plans, box = $('#planArea'); if (!plans.length) { box.className = 'empty-state'; box.innerHTML = '确认零件与大板后，在上方选择侧重点生成方案。'; return; }
  if (!state.activePlanId || !plans.some(p => p.id === state.activePlanId)) state.activePlanId = plans.at(-1).id;
  const plan = plans.find(p => p.id === state.activePlanId); box.className = '';
  if (!plan.metrics) { box.innerHTML = `<div class="empty-state">方案未通过校验：${esc(plan.validation.join('；'))}</div>`; return; }
  box.innerHTML = `<div class="plan-shell"><div class="plan-top"><div class="canvas-wrap">${planSvg(plan)}</div><div><div class="metric-grid"><div class="metric"><span>成品面积</span><strong>${(plan.metrics.part_area_mm2 / 1e6).toFixed(2)} <small>m²</small></strong></div><div class="metric"><span>综合出材率</span><strong>${(plan.metrics.gross_yield * 100).toFixed(1)}<small>%</small></strong></div><div class="metric"><span>可用区利用率</span><strong>${(plan.metrics.usable_yield * 100).toFixed(1)}<small>%</small></strong></div><div class="metric"><span>使用大板</span><strong>${plan.metrics.used_slabs}<small> 张</small></strong></div></div><div class="score-row"><i style="width:${plan.scores.color * 100}%;background:#b9926d"></i><i style="width:${plan.scores.continuity * 100}%;background:#4f7d6d"></i><i style="width:${plan.scores.vein * 100}%;background:#7e9fae"></i><i style="width:${plan.scores.yield_score * 100}%;background:#bfbea9"></i></div><div class="score-legend"><span>色系 ${Math.round(plan.scores.color * 100)}</span><span>衔接 ${Math.round(plan.scores.continuity * 100)}</span><span>纹理 ${Math.round(plan.scores.vein * 100)}</span><span>出材 ${Math.round(plan.scores.yield_score * 100)}</span></div><div class="slab-meta"><span>估计锯缝 ${fmtNumber(plan.metrics.estimated_kerf_mm2 / 1e6, 3)} m²</span><span>尾料 ${fmtNumber(plan.metrics.tail_mm2 / 1e6, 2)} m²</span></div></div></div>${planTabs(plans)}${placementRows(plan)}${plan.status === 'final' ? finalBar(plan) : `<div class="final-bar"><span>方案 ${esc(plan.id)} · v${plan.version} 已通过独立几何校验</span><button class="button primary" onclick="finalizePlan('${plan.id}')">定稿并生成交付文件</button></div>`}</div>`;
}
function planTabs(plans) { return `<div class="strategy-group">${plans.map(p => `<button class="chip ${p.id === state.activePlanId ? 'active' : ''}" onclick="selectPlan('${p.id}')">${({ yield: '出材优先', balanced: '均衡', effect: '效果优先' })[p.strategy]} · ${(p.metrics?.gross_yield * 100 || 0).toFixed(1)}%</button>`).join('')}</div>`; }
window.selectPlan = id => { state.activePlanId = id; renderPlans(); };
function polygonPoints(points) { return points.map(p => p.join(',')).join(' '); }
function rotated(part, item) { let pts = part.outline.map(p => [p.x, p.y]); const a = ((item.rotation_deg % 360) + 360) % 360; pts = pts.map(([x, y]) => a === 90 ? [-y, x] : a === 180 ? [-x, -y] : a === 270 ? [y, -x] : [x, y]); const minx = Math.min(...pts.map(p => p[0])), miny = Math.min(...pts.map(p => p[1])); return pts.map(([x, y]) => [(x - minx + item.dx_um) / 1000, (y - miny + item.dy_um) / 1000]); }
function planSvg(plan) {
  const slabIds = [...new Set(plan.placements.map(p => p.slab_id))];
  const slabs = state.workspace.slabs.filter(s => slabIds.includes(s.id)); const maxX = Math.max(...slabs.flatMap(s => s.outline.map(p => p.x / 1000))) + 40, maxY = Math.max(...slabs.flatMap(s => s.outline.map(p => p.y / 1000))) + 40;
  let body = ''; for (const s of slabs) {
    body += `<g transform="translate(0,${maxY}) scale(1,-1)"><polygon points="${polygonPoints(s.outline.map(p => [p.x / 1000, p.y / 1000]))}" fill="#e8e1d4" stroke="#5c625a" stroke-width="3"/>${s.restrictions.filter(r => r.status === 'confirmed').map(r => `<polygon points="${polygonPoints(r.outline.map(p => [p.x / 1000, p.y / 1000]))}" fill="#c7624f" fill-opacity=".55" stroke="#9d392a" stroke-width="2"/>`).join('')}${plan.placements.filter(p => p.slab_id === s.id).map(p => { const part = state.workspace.parts.find(x => x.id === p.part_id); return `<polygon points="${polygonPoints(rotated(part, p))}" fill="#6e9a88" fill-opacity=".62" stroke="#214f42" stroke-width="3"/>`; }).join('')}</g>`;
    for (const p of plan.placements.filter(x => x.slab_id === s.id)) { const part = state.workspace.parts.find(x => x.id === p.part_id), pts = rotated(part, p), cx = pts.reduce((a, v) => a + v[0], 0) / pts.length, cy = pts.reduce((a, v) => a + v[1], 0) / pts.length; body += `<text x="${cx}" y="${maxY - cy}" text-anchor="middle" font-size="24" fill="#173b31" font-weight="700">${esc(part.code)}</text>`; }
    body += `<text x="18" y="32" font-size="24" fill="#4e554e" font-weight="700">${esc(s.label)}</text>`;
  }
  return `<svg viewBox="-25 -25 ${maxX + 50} ${maxY + 75}" role="img" aria-label="排板方案几何预览">${body}</svg>`;
}
function placementRows(plan) { return `<div class="placements">${plan.placements.map(p => { const part = state.workspace.parts.find(x => x.id === p.part_id); return `<div class="placement-row"><span><b>${esc(part.code)}</b> · ${Math.round(p.dx_um / 1000)} / ${Math.round(p.dy_um / 1000)} mm · ${p.rotation_deg}° ${p.locked ? '· 已锁定' : ''}</span><span class="controls"><button class="small-btn" onclick="nudge('${p.part_id}',10000,0)">→ 10</button><button class="small-btn" onclick="nudge('${p.part_id}',-10000,0)">← 10</button><button class="small-btn" onclick="toggleLock('${p.part_id}',${!p.locked})">${p.locked ? '解锁' : '锁定'}</button></span></div>`; }).join('')}</div>`; }
async function mutateMove(partId, payload) { try { const p = await api(`/api/plans/${state.activePlanId}/placements/${partId}`, { method: 'POST', body: JSON.stringify(payload) }); state.activePlanId = p.id; state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); toast('方案已更新并重新通过校验'); } catch (e) { await loadWorkspace(); toast(e.message); } }
window.nudge = (pid, dx, dy) => { const p = state.workspace.plans.find(x => x.id === state.activePlanId).placements.find(x => x.part_id === pid); mutateMove(pid, { dx_um: p.dx_um + dx, dy_um: p.dy_um + dy }); };
window.toggleLock = (pid, locked) => mutateMove(pid, { locked });
function finalBar(plan) { const b = state.workspace.lastBundle || state.workspace.exports?.findLast(x => x.plan_id === plan.id && x.plan_version === plan.version); if (b) state.workspace.lastBundle = b; return `<div class="final-bar"><span>已由 ${esc(plan.finalized_by)} 定稿 · 导出摘要 ${esc(plan.export_digest?.slice(0, 12))}…</span><span class="downloads"><button class="button secondary" ${b ? '' : 'disabled'} onclick="downloadBundle()">下载 PDF / DXF / CSV</button></span></div>`; }
window.finalizePlan = async id => { try { const result = await api(`/api/plans/${id}/finalize`, { method: 'POST' }); state.workspace = await api(`/api/projects/${state.projectId}`); state.workspace.lastBundle = result.bundle; state.activePlanId = id; renderWorkspace(); renderPlans(); toast('三个文件已从同一版本生成，DXF 回读通过'); } catch (e) { toast(e.message); } };
window.downloadBundle = () => { const b = state.workspace.lastBundle; if (!b) return; ['pdf_artifact_id', 'dxf_artifact_id', 'csv_artifact_id'].forEach(id => window.open(`/api/artifacts/${b[id]}/download`, '_blank')); };

async function ensureThread() { if (state.threadId) return; const r = await api(`/api/projects/${state.projectId}/conversations`, { method: 'POST' }); state.threadId = r.conversation.id; localStorage.setItem('ns_thread_' + state.projectId, state.threadId); }
async function loadMessages() {
  const messages = await api(`/api/conversations/${state.threadId}/messages`);
  const box = $('#assistantMessages');
  box.innerHTML = '<div class="message assistant">已连接本地 Codex。上传 DXF 后我会把审图分析发到这里；选择保存位置后生成原位 DXF，审阅后可直接回复“确认”或继续提出修改意见。</div>' + messages.map(m => window.OriginalDxfUI?.messageHtml(m) || `<div class="message ${m.role === 'user' ? 'user' : 'assistant'}">${esc(m.content)}${m.evidence?.length ? `<div class="evidence">依据：${m.evidence.map(e => esc(e.note)).join('；')}</div>` : ''}</div>`).join('');
  box.scrollTop = box.scrollHeight;
}
async function sendChat(e) {
  if (e) e.preventDefault(); const input = $('#chatInput'), content = input.value.trim(); if (!content || state.busy) return; if (!state.projectId) { toast('请先选择项目'); return; }
  if (window.OriginalDxfUI?.shouldHandleChat(state.workspace, content)) { await window.OriginalDxfUI.sendChat(content, input); return; }
  try { state.busy = true; await ensureThread(); const box = $('#assistantMessages'); box.insertAdjacentHTML('beforeend', `<div class="message user">${esc(content)}</div>`); input.value = ''; box.insertAdjacentHTML('beforeend', '<div class="message assistant pending">正在查看项目依据…</div>'); box.scrollTop = box.scrollHeight; const r = await api(`/api/conversations/${state.threadId}/messages`, { method: 'POST', body: JSON.stringify({ content }) }); box.querySelector('.pending')?.remove(); box.insertAdjacentHTML('beforeend', `<div class="message assistant">${esc(r.message.content)}${r.message.evidence?.length ? `<div class="evidence">依据：${r.message.evidence.map(e => esc(e.note)).join('；')}</div>` : ''}${r.proposal ? proposalHtml(r.proposal) : ''}</div>`); box.scrollTop = box.scrollHeight; } catch (err) { document.querySelector('.pending')?.remove(); $('#assistantMessages').insertAdjacentHTML('beforeend', `<div class="message error">${esc(err.message)}</div>`); toast(err.message); } finally { state.busy = false; }
}
function proposalHtml(p) { return `<div class="proposal-card"><strong>待你确认 · ${esc(p.summary)}</strong><p>模型只生成了草案，确认前项目要求与方案没有改变。</p><div><button class="small-btn good" onclick="decideProposal('${p.id}','confirm',this)">确认并应用</button> <button class="small-btn" onclick="decideProposal('${p.id}','reject',this)">放弃</button></div></div>`; }
window.decideProposal = async (id, action, el) => { el.closest('.proposal-card').querySelectorAll('button').forEach(b => b.disabled = true); try { const p = await api(`/api/proposals/${id}/${action}`, { method: 'POST' }); el.closest('.proposal-card').innerHTML = `<strong>${p.status === 'confirmed' ? '已由人员确认并应用' : '已放弃'}</strong>`; if (p.status === 'confirmed') { state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); } } catch (e) { el.closest('.proposal-card').querySelectorAll('button').forEach(b => b.disabled = false); toast(e.message); } };

boot();

