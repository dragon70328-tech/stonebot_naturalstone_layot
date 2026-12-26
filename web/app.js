const $ = (s) => document.querySelector(s);
const state = { projectId: localStorage.getItem('ns_project') || '', projects: [], workspace: null, caps: null, threadId: localStorage.getItem('ns_thread') || '', strategy: 'balanced', activePlanId: '', busy: false };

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
function toast(message) { const el = $('#toast'); el.textContent = message; el.classList.add('show'); clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('show'), 3500); }
function fmtNumber(n, digits = 1) { return Number(n || 0).toFixed(digits).replace(/\.0+$/, ''); }
function timeLabel(v) { if (!v) return ''; return new Date(v).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }); }

async function boot() {
  $('#projectForm').addEventListener('submit', createProject);
  $('#newProjectBtn').onclick = () => $('#projectDialog').showModal();
  $('#welcomeCreate').onclick = () => $('#projectDialog').showModal();
  $('#projectSelect').onchange = async e => { state.projectId = e.target.value; state.threadId = ''; localStorage.setItem('ns_project', state.projectId); await loadWorkspace(); };
  $('#drawingFile').onchange = uploadDrawing;
  $('#toggleSlabForm').onclick = () => $('#slabForm').classList.toggle('hidden');
  $('#slabForm').onsubmit = createSlab;
  document.querySelectorAll('[data-strategy]').forEach(b => b.onclick = () => { state.strategy = b.dataset.strategy; document.querySelectorAll('[data-strategy]').forEach(x => x.classList.toggle('active', x === b)); generatePlan(); });
  $('#chatForm').onsubmit = sendChat;
  $('#chatInput').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(e); } });
  try {
    [state.caps, state.projects] = await Promise.all([api('/api/capabilities'), api('/api/projects')]);
    renderCapabilities(); renderProjectOptions();
    if (state.projectId && !state.projects.some(p => p.id === state.projectId)) state.projectId = '';
    if (!state.projectId && state.projects.length) state.projectId = state.projects.at(-1).id;
    if (state.projectId) await loadWorkspace(); else showWelcome();
  } catch (e) { toast(e.message); showWelcome(); }
}

function renderCapabilities() {
  const badge = $('#aiBadge'), on = state.caps.ai_configured;
  badge.classList.toggle('on', on); badge.classList.toggle('off', !on);
  badge.querySelector('span').textContent = on ? `多模态已连接 · ${state.caps.ai_model}` : '多模态待配置';
  $('#assistantStatus').textContent = on ? `视觉与对话已连接 · ${state.caps.ai_model}` : '未配置模型；核心审图与排板仍可使用';
}
function renderProjectOptions() {
  const select = $('#projectSelect'); select.innerHTML = '<option value="">尚未选择</option>' + state.projects.map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join(''); select.value = state.projectId;
}
function showWelcome() { $('#welcome').classList.remove('hidden'); $('#projectView').classList.add('hidden'); }

async function createProject(e) {
  e.preventDefault(); const name = $('#newProjectName').value.trim(); if (!name) return;
  try {
    const project = await api('/api/projects', { method: 'POST', body: JSON.stringify({ name, description: $('#newProjectDescription').value.trim() }) });
    state.projects.push(project); state.projectId = project.id; localStorage.setItem('ns_project', project.id); $('#projectDialog').close(); $('#projectForm').reset(); renderProjectOptions(); await loadWorkspace(); toast('项目已建立');
  } catch (err) { toast(err.message); }
}
async function loadWorkspace() {
  state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace();
  const savedThread = localStorage.getItem('ns_thread_' + state.projectId);
  if (savedThread) { state.threadId = savedThread; try { await loadMessages(); } catch (_) { state.threadId = ''; } }
}

function renderWorkspace() {
  const w = state.workspace; $('#welcome').classList.add('hidden'); $('#projectView').classList.remove('hidden'); $('#projectName').textContent = w.project.name; $('#projectDescription').textContent = w.project.description || `创建于 ${timeLabel(w.project.created_at)} · 项目 ${w.project.id}`;
  const confirmedParts = w.parts.filter(p => p.status === 'confirmed').length, confirmedSlabs = w.slabs.filter(s => s.status === 'confirmed' && s.scan_cleanup_id).length;
  const cleanups = w.scan_cleanups || [], confirmedCleanups = cleanups.filter(s => s.status === 'confirmed').length;
  const steps = [[confirmedParts > 0, `图纸 ${confirmedParts}/${w.parts.length}`], [confirmedCleanups > 0, `扫描清理 ${confirmedCleanups}/${cleanups.length}`], [confirmedSlabs > 0, `大板 ${confirmedSlabs}/${w.slabs.length}`], [w.plans.length > 0, `方案 ${w.plans.length}`], [w.plans.some(p => p.status === 'final'), '已定稿']];
  $('#flowSteps').innerHTML = steps.map(([done, text]) => `<span class="flow-step ${done ? 'done' : ''}">${text}</span>`).join(''); renderParts(); renderSlabs(); renderPlans(); window.ScanCleanupUI?.setProject(state.projectId);
}

function renderParts() {
  const parts = state.workspace.parts; const box = $('#partsList');
  if (!parts.length) { box.className = 'item-list empty-state'; box.innerHTML = '还没有图纸。上传一份 DXF 或 PDF 开始。'; return; }
  box.className = 'item-list';
  box.innerHTML = parts.map(p => {
    const findings = p.findings.map(f => `<div class="finding"><b>${esc(f.title)}</b> · ${esc(f.detail)} ${f.status === 'proposed' ? `<button class="small-btn" onclick="resolveFinding('${p.id}','${f.id}')">标为已处理</button>` : esc(f.status)}</div>`).join('');
    return `<div class="part-row"><div><strong>${esc(p.code)} <span class="tag ${p.status === 'confirmed' ? 'ok' : ''}">${p.status === 'confirmed' ? '已确认' : '识别候选'}</span></strong><small>${p.name} · 板厚 ${fmtNumber(p.thickness_um / 1000)} mm · ${p.outline.length} 个顶点</small>${findings}</div><div class="actions">${p.status === 'confirmed' ? '' : `<button class="small-btn good" ${p.findings.some(f => f.severity === 'error' && f.status !== 'resolved') || !p.outline.length ? 'disabled' : ''} onclick="confirmPart('${p.id}')">人工确认</button>`}</div></div>`;
  }).join('');
}
window.confirmPart = async id => { try { await api(`/api/parts/${id}/confirm`, { method: 'POST' }); await loadWorkspace(); toast('零件已人工确认'); } catch (e) { toast(e.message); } };
window.resolveFinding = async (pid, fid) => { try { await api(`/api/parts/${pid}/findings/${fid}`, { method: 'POST', body: JSON.stringify({ decision: 'resolved' }) }); await loadWorkspace(); } catch (e) { toast(e.message); } };

async function uploadDrawing(e) {
  const file = e.target.files[0]; if (!file) return; e.target.value = '';
  try { e.target.closest('label').classList.add('disabled'); const r = await api(`/api/projects/${state.projectId}/artifacts?kind=drawing&filename=${encodeURIComponent(file.name)}`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer() }); await loadWorkspace(); toast(r.parts.length ? `已读取 ${r.parts.length} 个几何候选，等待人工确认` : `PDF 已接收，读取 ${r.observations.length} 条文字候选`); } catch (err) { toast(err.message); await loadWorkspace(); } finally { e.target.closest('label').classList.remove('disabled'); }
}

function renderSlabs() {
  const slabs = state.workspace.slabs, box = $('#slabsList');
  if (!slabs.length) { box.innerHTML = '<div class="empty-state" style="grid-column:1/-1">录入第一张待加工大板。系统只把已标定、已确认的轮廓和瑕疵用于排板。</div>'; return; }
  box.innerHTML = slabs.map(s => `<article class="slab-card-ui"><header><b>${esc(s.label)}</b><span class="tag ${s.status === 'confirmed' && s.scan_cleanup_id ? 'ok' : ''}">${s.status === 'confirmed' ? (s.scan_cleanup_id ? '扫描清理已确认 · 可排板' : '旧版手工录入 · 仅存档') : s.status === 'draft' ? '待确认' : esc(s.status)}</span></header><div class="slab-preview"></div><div class="slab-meta"><span>${fmtNumber(Math.max(...s.outline.map(p => p.x)) / 1000)} × ${fmtNumber(Math.max(...s.outline.map(p => p.y)) / 1000)} mm</span><span>L* ${s.surface.mean_lab[0]} · 纹理 ${s.surface.vein_angle_deg}°</span></div><div class="slab-meta"><span>标定：${s.calibration.method === 'uncalibrated' ? '未标定' : '已标定'} · 人工瑕疵避让区 ${s.restrictions.filter(r => r.status === 'confirmed').length}</span>${s.status === 'confirmed' ? '' : `<button class="small-btn good" onclick="confirmSlab('${s.id}')">人工确认</button>`}</div></article>`).join('');
}
window.confirmSlab = async id => { try { await api(`/api/slabs/${id}/confirm`, { method: 'POST' }); await loadWorkspace(); toast('大板已确认并锁定为排板依据'); } catch (e) { toast(e.message); } };
async function createSlab(e) {
  e.preventDefault(); const num = id => Number($(id).value);
  const body = { label: $('#slabLabel').value.trim(), width_mm: num('#slabWidth'), height_mm: num('#slabHeight'), calibration: { method: 'fiducial', pixels_per_mm_x: 2, pixels_per_mm_y: 2, origin_px: [0, 0] }, surface: { mean_lab: [num('#labL'), num('#labA'), num('#labB')], vein_angle_deg: num('#veinAngle'), vein_strength: num('#veinStrength'), color_variation: num('#colorVar'), source: 'manual' } };
  try { await api(`/api/projects/${state.projectId}/slabs`, { method: 'POST', body: JSON.stringify(body) }); $('#slabLabel').value = 'A' + String(state.workspace.slabs.length + 1).padStart(2, '0'); $('#slabForm').classList.add('hidden'); await loadWorkspace(); toast('大板草稿已保存，请核对后人工确认'); } catch (err) { toast(err.message); }
}

async function generatePlan() {
  if (state.busy) return; if (!state.workspace.parts.some(p => p.status === 'confirmed') || !state.workspace.slabs.some(s => s.status === 'confirmed' && s.scan_cleanup_id)) { toast('请先人工确认至少一个零件，并在“大板扫描资料清理”中确认一张大板；旧版手工录入大板不能直接排板'); return; }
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
async function loadMessages() { const messages = await api(`/api/conversations/${state.threadId}/messages`); const box = $('#assistantMessages'); box.innerHTML = '<div class="message assistant">我会读取项目里的已确认零件、大板和方案。所有业务调整都会先给你看草案。</div>' + messages.map(m => `<div class="message ${m.role === 'user' ? 'user' : 'assistant'}">${esc(m.content)}${m.evidence?.length ? `<div class="evidence">依据：${m.evidence.map(e => esc(e.note)).join('；')}</div>` : ''}</div>`).join(''); box.scrollTop = box.scrollHeight; }
async function sendChat(e) {
  if (e) e.preventDefault(); const input = $('#chatInput'), content = input.value.trim(); if (!content || state.busy) return; if (!state.projectId) { toast('请先选择项目'); return; }
  try { state.busy = true; await ensureThread(); const box = $('#assistantMessages'); box.insertAdjacentHTML('beforeend', `<div class="message user">${esc(content)}</div>`); input.value = ''; box.insertAdjacentHTML('beforeend', '<div class="message assistant pending">正在查看项目依据…</div>'); box.scrollTop = box.scrollHeight; const r = await api(`/api/conversations/${state.threadId}/messages`, { method: 'POST', body: JSON.stringify({ content }) }); box.querySelector('.pending')?.remove(); box.insertAdjacentHTML('beforeend', `<div class="message assistant">${esc(r.message.content)}${r.message.evidence?.length ? `<div class="evidence">依据：${r.message.evidence.map(e => esc(e.note)).join('；')}</div>` : ''}${r.proposal ? proposalHtml(r.proposal) : ''}</div>`); box.scrollTop = box.scrollHeight; } catch (err) { document.querySelector('.pending')?.remove(); $('#assistantMessages').insertAdjacentHTML('beforeend', `<div class="message error">${esc(err.message)}</div>`); toast(err.message); } finally { state.busy = false; }
}
function proposalHtml(p) { return `<div class="proposal-card"><strong>待你确认 · ${esc(p.summary)}</strong><p>模型只生成了草案，确认前项目要求与方案没有改变。</p><div><button class="small-btn good" onclick="decideProposal('${p.id}','confirm',this)">确认并应用</button> <button class="small-btn" onclick="decideProposal('${p.id}','reject',this)">放弃</button></div></div>`; }
window.decideProposal = async (id, action, el) => { el.closest('.proposal-card').querySelectorAll('button').forEach(b => b.disabled = true); try { const p = await api(`/api/proposals/${id}/${action}`, { method: 'POST' }); el.closest('.proposal-card').innerHTML = `<strong>${p.status === 'confirmed' ? '已由人员确认并应用' : '已放弃'}</strong>`; if (p.status === 'confirmed') { state.workspace = await api(`/api/projects/${state.projectId}`); renderWorkspace(); } } catch (e) { el.closest('.proposal-card').querySelectorAll('button').forEach(b => b.disabled = false); toast(e.message); } };

boot();

