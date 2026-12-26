/* 大板扫描资料清理分项：独立于排板脚本，所有坐标与画布均使用原始扫描像素。 */
(() => {
  const $ = (selector) => document.querySelector(selector);
  const palette = [
    { kind: 'crack', label: '裂纹', color: '#EF4444' },
    { kind: 'hole', label: '孔洞', color: '#84CC16' },
    { kind: 'discoloration', label: '色斑 / 污染', color: '#F97316' },
    { kind: 'edge_damage', label: '崩边 / 边损', color: '#8B5CF6' },
  ];
  const labLegend = [
    ['lighter', '底色偏亮', '#FBBF24'], ['darker', '底色偏暗', '#4F46E5'],
    ['warmer', '底色偏暖', '#EC4899'], ['cooler', '底色偏冷', '#0EA5E9'],
  ];
  const state = {
    projectId: '', items: [], activeId: '', record: null, images: {}, strokes: [], dirty: false,
    tool: 'crack', brushWidth: 12, sensitivity: 1, showLab: false, showAudit: false,
    draft: null, token: 0, loading: false,
  };
  const notify = (message) => { if (typeof window.toast === 'function') window.toast(message); };
  const fmt = (n, digits = 2) => Number(n || 0).toFixed(digits);
  const esc = (value = '') => String(value).replace(/[&<>'"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[c]));
  const timeLabel = (value) => value ? new Date(value).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
  const colorOf = (kind) => palette.find((item) => item.kind === kind)?.color || '#EF4444';

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}), 'X-User-Id': 'web-user', 'X-User-Role': 'admin' };
    if (options.body && typeof options.body === 'string' && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, { ...options, headers, cache: 'no-store' });
    if (!response.ok) {
      let message = `请求失败 (${response.status})`;
      try { const body = await response.json(); message = body.error?.message || body.detail?.[0]?.msg || message; } catch (_) {}
      throw new Error(message);
    }
    return response.json();
  }

  function clearEditor(message = '') {
    state.record = null; state.images = {}; state.strokes = [];
    const editor = $('#cleanupEditor'); editor.classList.add('hidden'); editor.innerHTML = message ? `<div class="cleanup-notice review">${esc(message)}</div>` : '';
  }

  async function setProject(projectId) {
    if (!projectId) { state.projectId = ''; state.items = []; state.activeId = ''; renderList(); clearEditor(); return; }
    const changed = state.projectId !== projectId;
    state.projectId = projectId;
    if (changed) { state.activeId = ''; clearEditor(); }
    await refresh(changed ? '' : state.activeId);
  }

  async function refresh(preferId = state.activeId) {
    if (!state.projectId) return;
    const projectId = state.projectId; const ticket = ++state.token;
    try {
      const items = await api(`/api/projects/${projectId}/scan-cleanups`);
      if (ticket !== state.token || projectId !== state.projectId) return;
      state.items = items;
      if (preferId && items.some((item) => item.id === preferId)) state.activeId = preferId;
      else if (state.activeId && items.some((item) => item.id === state.activeId)) { /* 保留当前选择 */ }
      else state.activeId = items.at(-1)?.id || '';
      renderList();
      if (state.activeId) await openCleanup(state.activeId); else clearEditor();
    } catch (error) { notify(error.message); renderList(); }
  }

  function statusOf(record) {
    if (record.status === 'confirmed') return { text: '清理完成 · 已确认', className: 'confirmed' };
    if (record.status === 'uploaded') return { text: '等待识别', className: '' };
    if (record.lab_review?.status === 'candidate') return { text: '待人工判断', className: 'review' };
    if (record.lab_review?.status === 'confirmed') return { text: '底色已确认 · 待完成', className: 'review' };
    return { text: '清理草稿', className: '' };
  }

  function renderList() {
    const box = $('#cleanupList');
    if (!state.items.length) {
      box.className = 'cleanup-list empty-state'; box.innerHTML = '还没有扫描清理档案。上传一张 JPEG 或 PNG 大板扫描图开始。'; return;
    }
    box.className = 'cleanup-list cleanup-files';
    box.innerHTML = state.items.map((record) => {
      const status = statusOf(record);
      const cls = record.status === 'confirmed' ? 'confirmed' : record.lab_review?.status === 'candidate' ? 'review' : '';
      const marks = record.defects?.length || 0;
      return `<button type="button" class="cleanup-file ${record.id === state.activeId ? 'active' : ''}" data-cleanup="${record.id}"><span class="scanlet"></span><span style="min-width:0;flex:1"><strong>${esc(record.label)}</strong><small>${record.width_px} × ${record.height_px} px · ${marks} 处手工标记 · ${esc(status.text)}</small></span><span class="tag ${cls === 'confirmed' ? 'ok' : ''}" style="${cls === 'review' ? 'background:#fae8cf;color:#87501f' : ''}">${record.status === 'confirmed' ? '已存档' : '草稿'}</span></button>`;
    }).join('');
    box.querySelectorAll('[data-cleanup]').forEach((button) => { button.onclick = () => openCleanup(button.dataset.cleanup); });
  }

  async function openCleanup(cleanupId) {
    state.activeId = cleanupId; state.images = {}; state.draft = null; state.dirty = false;
    const record = state.items.find((item) => item.id === cleanupId);
    if (!record) { clearEditor(); return; }
    state.record = record;
    state.strokes = (record.defects || []).map((stroke) => ({ ...stroke, points: stroke.points.map((point) => [...point]) }));
    state.tool = state.tool || 'crack';
    state.sensitivity = record.lab_review?.sensitivity || 1;
    state.showLab = record.lab_review?.overlay_visible === true && record.status !== 'confirmed';
    state.showAudit = false;
    if (!record.lab_review?.summary?.classes && record.lab_review?.status === 'candidate') state.showLab = true;
    renderList(); renderEditor();
    await loadImages(record);
  }

  function layerUrl(record, key) { return `/api/scan-cleanups/${record.id}/layers/${key}?v=${encodeURIComponent(record.updated_at || record.created_at || '')}`; }

  async function loadImages(record) {
    const ticket = ++state.token;
    const keys = ['original', 'contour_overlay', 'final_effect_base'];
    if (record.lab_review?.status === 'candidate' || record.layers?.lab_overlay) keys.push('lab_overlay');
    if (record.layers?.defect_overlay) keys.push('defect_overlay');
    try {
      const entries = await Promise.all(keys.map((key) => new Promise((resolve, reject) => {
        const image = new Image(); image.onload = () => resolve([key, image]); image.onerror = () => reject(new Error(`图层 ${key} 读取失败`)); image.src = layerUrl(record, key);
      })));
      if (ticket !== state.token || state.record?.id !== record.id) return;
      state.images = Object.fromEntries(entries);
      paintCanvas();
    } catch (error) { notify(error.message); }
  }

  function metricsHtml(record) {
    const m = record.measurement || {};
    return `<div class="cleanup-metrics">
      <div class="cleanup-metric"><span>实际外接尺寸</span><strong>${fmt(m.width_mm, 1)} × ${fmt(m.height_mm, 1)}<small>mm</small></strong></div>
      <div class="cleanup-metric"><span>板面净面积</span><strong>${fmt(m.area_m2, 4)}<small>m²</small></strong></div>
      <div class="cleanup-metric"><span>内退 ${record.contour_inset_mm} mm 可用区</span><strong>${fmt(record.usable_area_m2, 4)}<small>m²</small></strong></div>
      <div class="cleanup-metric"><span>原始扫描分辨率 · 未改变</span><strong>${record.width_px} × ${record.height_px}<small>px</small></strong></div>
    </div>`;
  }

  function labBoxHtml(record) {
    const review = record.lab_review || {}; const summary = review.summary || {}; const classes = summary.classes || {};
    const counts = labLegend.map(([key, label, color]) => `<div class="cleanup-lab-count"><i style="background:${color}"></i><span>${label}</span><b>${fmt(classes[key]?.percent_of_board || 0, 1)}%</b></div>`).join('');
    if (record.status === 'confirmed') {
      return `<div class="cleanup-box"><h4>Lab 底色复核 · 已归档</h4><div class="cleanup-notice done">人工已确认底色差异记录。半透明颜色只保存在复核图层，最终底图与取纹效果不含这些颜色。</div><div class="cleanup-lab-counts">${counts}</div><p>记录于 ${esc(timeLabel(review.reviewed_at))} · ${esc(review.reviewed_by || '')} · 共 ${summary.candidate_pixels || 0} 个候选像素。</p></div>`;
    }
    if (review.status === 'candidate') {
      return `<div class="cleanup-box"><h4>Lab 底色候选 · 待人工判断</h4><p>已分析 L*、a*、b* 三通道。画布中的半透明颜色只是候选，请判断是否准确；不准确可调整灵敏度后重新分析。</p><div class="cleanup-lab-legend">${labLegend.map(([, label, color]) => `<span><i style="width:9px;height:9px;border-radius:2px;background:${color};opacity:.72"></i>${label}</span>`).join('')}</div><div class="cleanup-lab-counts">${counts}</div><label class="cleanup-range">识别灵敏度 <b>${fmt(state.sensitivity, 1)}</b><input id="cleanupSensitivity" type="range" min="0.5" max="2.5" step="0.1" value="${state.sensitivity}"></label><div class="cleanup-actions"><button class="button ghost" id="cleanupAnalyzeLab">重新分析</button><button class="button good" id="cleanupConfirmLab">人工确认正确并隐藏颜色</button></div></div>`;
    }
    if (review.status === 'confirmed') {
      return `<div class="cleanup-box"><h4>Lab 底色 · 人工已确认</h4><div class="cleanup-notice">底色判断已记录，半透明颜色默认隐藏。可继续用彩色标记笔标注瑕疵，再确认整板清理完成。</div><div class="cleanup-lab-counts">${counts}</div><div class="cleanup-actions"><button class="button ghost" id="cleanupAnalyzeLab">重新分析底色</button></div></div>`;
    }
    return `<div class="cleanup-box"><h4>Lab 底色复核</h4><p>${esc(summary.note || '尚未生成底色候选。')}</p></div>`;
  }

  function defectBoxHtml(record) {
    const locked = record.status === 'confirmed';
    const count = state.strokes.length;
    const tools = palette.map((item) => `<button type="button" class="cleanup-tool ${!locked && state.tool === item.kind ? 'active' : ''}" data-tool="${item.kind}" ${locked ? 'disabled' : ''}><i style="background:${item.color}"></i>${item.label}</button>`).join('');
    if (locked) return `<div class="cleanup-box"><h4>人工瑕疵标记 · 已存档</h4><div class="cleanup-tool-grid">${tools}</div><p>已记录 <span class="cleanup-strokes-count">${count}</span> 笔瑕疵，已写入排板避让区。标记颜色为人工复核记录，不画入最终效果底图。</p></div>`;
    return `<div class="cleanup-box"><h4>彩色标记笔 · 人工瑕疵</h4><div class="cleanup-tool-grid">${tools}</div><label class="cleanup-range">笔宽 <b id="cleanupWidthLabel">${state.brushWidth} px</b><input id="cleanupBrushWidth" type="range" min="4" max="60" step="2" value="${state.brushWidth}"></label><p>直接在左侧大板图上按住拖动。笔画保存在原始像素坐标；确认整板后才会成为排板硬避让区。<span class="cleanup-strokes-count">已标 ${count} 笔</span></p><div class="cleanup-actions"><button class="button ghost" id="cleanupUndo" ${count ? '' : 'disabled'}>撤销一笔</button><button class="button danger" id="cleanupClear" ${count ? '' : 'disabled'}>清空</button><button class="button secondary" id="cleanupSaveDefects">保存标记</button></div></div>`;
  }

  function actionsHtml(record) {
    const locked = record.status === 'confirmed';
    const canFinish = !locked && record.lab_review?.status === 'confirmed';
    const checkbox = record.layers?.lab_overlay ? `<label class="cleanup-layer-toggle"><input id="cleanupShowLab" type="checkbox" ${state.showLab ? 'checked' : ''}><span>${locked ? '显示已归档复核图层（默认隐藏，仅供追溯）' : record.lab_review?.status === 'confirmed' ? '查看已隐藏的 Lab 复核颜色' : '显示 Lab 半透明复核颜色'}</span></label>` : '';
    const downloads = ['original', 'final_effect_base', 'contour_overlay', 'lab_review_preview', 'defect_review_preview'].filter((key) => record.layers?.[key]).map((key) => `<a class="cleanup-download" href="${layerUrl(record, key)}" target="_blank" rel="noopener">${({ original: '原图', final_effect_base: '无叠色底图', contour_overlay: '轮廓识别图', lab_review_preview: 'Lab 复核快照', defect_review_preview: '瑕疵标记快照' })[key]}</a>`).join('');
    return `<div class="cleanup-box"><h4>保存与最终显示</h4>${checkbox}<div class="cleanup-files-row">${downloads}</div><p>独立保存位置：<code>data/scan_cleanups/${esc(record.id)}</code>。原图字节、原始 ${record.width_px}×${record.height_px} 分辨率保持不变。</p>${locked ? '<div class="cleanup-notice done">此清理档案已确认锁定，并生成一张可供后续排板使用的已确认大板。</div>' : `<div class="cleanup-actions"><button class="button primary" id="cleanupFinish" ${canFinish ? '' : 'disabled'}>确认整板清理完成</button></div><p>${canFinish ? '确认后将锁定轮廓、Lab 记录和人工瑕疵，并生成排板用大板及避让区。' : '须先完成上方 Lab 底色人工判断，才可确认整板清理。'}</p>`}</div>`;
  }

  function renderEditor() {
    const record = state.record; const editor = $('#cleanupEditor');
    if (!record) { editor.classList.add('hidden'); editor.innerHTML = ''; return; }
    const status = statusOf(record); editor.classList.remove('hidden');
    editor.innerHTML = `<div class="cleanup-editor"><div class="cleanup-editor-head"><div><h3>${esc(record.label)} <span class="tag">${esc(record.original_filename)}</span></h3><p>分项编号 ${esc(record.id)} · 原始指纹 ${esc(record.original_sha256.slice(0, 12))}… · ${esc(timeLabel(record.updated_at))}</p></div><span class="cleanup-status ${status.className}">${esc(status.text)}</span></div>${metricsHtml(record)}<div class="cleanup-stage"><div class="cleanup-canvas-shell ${record.status === 'confirmed' ? 'confirmed' : ''}" id="cleanupCanvasShell"><canvas id="cleanupCanvas" width="${record.width_px}" height="${record.height_px}" aria-label="大板扫描清理复核画布"></canvas><span class="cleanup-res-badge" id="cleanupResBadge">原始 ${record.width_px} × ${record.height_px} px · 画布未缩放像素</span></div><div class="cleanup-side">${labBoxHtml(record)}${defectBoxHtml(record)}${actionsHtml(record)}</div></div></div>`;
    bindEditor(record); paintCanvas();
  }

  function bindEditor(record) {
    const canvas = $('#cleanupCanvas'); if (!canvas) return;
    const editable = record.status !== 'confirmed';
    if (editable) {
      canvas.style.cursor = 'crosshair';
      canvas.addEventListener('pointerdown', (event) => {
        if (event.button !== undefined && event.button !== 0) return;
        const point = pointOnCanvas(event); state.draft = { kind: state.tool, width_px: state.brushWidth, color_hex: colorOf(state.tool), points: [point] }; state.strokes.push(state.draft); state.dirty = true;
        canvas.setPointerCapture?.(event.pointerId); event.preventDefault(); updateDefectControls(); paintCanvas();
      });
      canvas.addEventListener('pointermove', (event) => {
        if (!state.draft) return; const point = pointOnCanvas(event); const last = state.draft.points.at(-1);
        if (Math.hypot(point[0] - last[0], point[1] - last[1]) < 0.8) return;
        state.draft.points.push(point); drawSegment(canvas.getContext('2d'), last, point, state.draft); event.preventDefault();
      });
      const finish = () => { if (!state.draft) return; state.draft = null; paintCanvas(); };
      canvas.addEventListener('pointerup', finish); canvas.addEventListener('pointercancel', finish);
      canvas.addEventListener('lostpointercapture', finish);
      document.querySelectorAll('[data-tool]').forEach((button) => { button.onclick = () => { state.tool = button.dataset.tool; renderEditor(); }; });
      const widthInput = $('#cleanupBrushWidth'); if (widthInput) widthInput.oninput = () => { state.brushWidth = Number(widthInput.value); $('#cleanupWidthLabel').textContent = `${state.brushWidth} px`; };
      $('#cleanupUndo')?.addEventListener('click', () => { state.strokes.pop(); state.dirty = true; renderEditor(); });
      $('#cleanupClear')?.addEventListener('click', () => { state.strokes = []; state.dirty = true; renderEditor(); });
      $('#cleanupSaveDefects')?.addEventListener('click', saveDefects);
    }
    const sensitivityInput = $('#cleanupSensitivity'); if (sensitivityInput) sensitivityInput.oninput = () => { state.sensitivity = Number(sensitivityInput.value); sensitivityInput.closest('label').querySelector('b').textContent = fmt(state.sensitivity, 1); };
    $('#cleanupAnalyzeLab')?.addEventListener('click', analyzeLab); $('#cleanupConfirmLab')?.addEventListener('click', confirmLab); $('#cleanupFinish')?.addEventListener('click', finishCleanup);
    const checkbox = $('#cleanupShowLab'); if (checkbox) checkbox.onchange = () => { state.showLab = checkbox.checked; paintCanvas(); };
  }

  function updateDefectControls() {
    const record = state.record; if (!record || record.status === 'confirmed') return;
    const box = document.querySelector('.cleanup-side'); if (!box) return;
    // 只更新计数与按钮状态，避免拖动时重建画布。
    const countNode = document.querySelector('.cleanup-strokes-count'); if (countNode) countNode.textContent = `已标 ${state.strokes.length} 笔`;
    const undo = $('#cleanupUndo'), clear = $('#cleanupClear'); if (undo) undo.disabled = !state.strokes.length; if (clear) clear.disabled = !state.strokes.length;
  }

  function pointOnCanvas(event) {
    const canvas = $('#cleanupCanvas'); const rect = canvas.getBoundingClientRect();
    const x = Math.max(0, Math.min(canvas.width - 1, (event.clientX - rect.left) * canvas.width / rect.width));
    const y = Math.max(0, Math.min(canvas.height - 1, (event.clientY - rect.top) * canvas.height / rect.height));
    return [Math.round(x * 10) / 10, Math.round(y * 10) / 10];
  }

  function drawStroke(ctx, stroke) {
    const points = stroke.points; if (!points.length) return;
    const color = stroke.color_hex || colorOf(stroke.kind); ctx.save(); ctx.fillStyle = color; ctx.strokeStyle = color; ctx.lineWidth = stroke.width_px; ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    if (points.length === 1) { ctx.beginPath(); ctx.arc(points[0][0], points[0][1], stroke.width_px / 2, 0, Math.PI * 2); ctx.fill(); }
    else { ctx.beginPath(); ctx.moveTo(points[0][0], points[0][1]); for (let i = 1; i < points.length; i += 1) ctx.lineTo(points[i][0], points[i][1]); ctx.stroke(); }
    ctx.restore();
  }

  function drawSegment(ctx, from, to, stroke) {
    ctx.save(); ctx.strokeStyle = stroke.color_hex || colorOf(stroke.kind); ctx.lineWidth = stroke.width_px; ctx.lineCap = 'round'; ctx.lineJoin = 'round'; ctx.beginPath(); ctx.moveTo(from[0], from[1]); ctx.lineTo(to[0], to[1]); ctx.stroke(); ctx.restore();
  }

  function paintCanvas() {
    const record = state.record, canvas = $('#cleanupCanvas'); if (!record || !canvas) return;
    const ctx = canvas.getContext('2d'), images = state.images;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const finalView = record.status === 'confirmed';
    const base = finalView ? images.final_effect_base : (images.contour_overlay || images.original);
    if (base) ctx.drawImage(base, 0, 0);
    if (finalView) {
      if (state.showAudit) { if (images.lab_overlay) ctx.drawImage(images.lab_overlay, 0, 0); if (images.defect_overlay) ctx.drawImage(images.defect_overlay, 0, 0); }
    } else {
      if (state.showLab && images.lab_overlay) ctx.drawImage(images.lab_overlay, 0, 0);
      state.strokes.forEach((stroke) => drawStroke(ctx, stroke));
    }
    const badge = $('#cleanupResBadge'); if (badge) badge.textContent = finalView && !state.showAudit ? `最终显示 · 无 Lab/瑕疵叠色 · 原始 ${record.width_px} × ${record.height_px} px` : `${record.width_px} × ${record.height_px} px · 原始像素坐标画布`;
  }

  function replaceRecord(record, { preserveStrokes = false } = {}) {
    state.record = record; state.items = state.items.map((item) => item.id === record.id ? record : item);
    if (!preserveStrokes) { state.strokes = (record.defects || []).map((stroke) => ({ ...stroke, points: stroke.points.map((point) => [...point]) })); state.dirty = false; }
    state.sensitivity = record.lab_review?.sensitivity || state.sensitivity; state.showLab = record.lab_review?.overlay_visible === true && record.status !== 'confirmed'; state.showAudit = false;
    renderList(); renderEditor(); loadImages(record);
  }

  async function uploadScan(event) {
    const input = event.target; const file = input.files[0]; if (!file || !state.projectId) { if (!state.projectId) notify('请先选择项目'); return; }
    const label = input.closest('label'); const originalText = label.lastChild.textContent;
    try {
      label.classList.add('disabled'); label.lastChild.textContent = ' 保存原图并识别轮廓…';
      const params = new URLSearchParams({ filename: file.name, label: file.name.replace(/\.[^.]+$/, '') });
      const result = await api(`/api/projects/${state.projectId}/scan-cleanups?${params}`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer() });
      state.activeId = result.cleanup.id; await refresh(result.cleanup.id); notify('原始扫描已保存；轮廓、尺寸与 Lab 底色候选已生成，请人工复核');
    } catch (error) { notify(error.message); } finally { input.value = ''; label.classList.remove('disabled'); label.lastChild.textContent = originalText; }
  }

  async function analyzeLab() {
    const record = state.record; if (!record || record.status === 'confirmed') return;
    try { setBusy('正在按 Lab 通道分析底色…'); state.sensitivity = Number($('#cleanupSensitivity')?.value || state.sensitivity); const updated = await api(`/api/scan-cleanups/${record.id}/lab/analyze`, { method: 'POST', body: JSON.stringify({ sensitivity: state.sensitivity }) }); replaceRecord(updated); notify('Lab 底色候选已更新；半透明颜色仅供人工判断'); } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function confirmLab() {
    const record = state.record; if (!record) return;
    try { setBusy('正在记录人工判断…'); const updated = await api(`/api/scan-cleanups/${record.id}/lab/confirm`, { method: 'POST' }); replaceRecord(updated); notify('底色判断已记录；半透明颜色已隐藏，最终底图保持原色'); } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function persistDefects(record, strokes) {
    const body = { strokes: strokes.map((stroke) => ({ kind: stroke.kind, width_px: stroke.width_px, points: stroke.points, note: stroke.note || '' })) };
    return api(`/api/scan-cleanups/${record.id}/defects`, { method: 'PUT', body: JSON.stringify(body) });
  }

  async function saveDefects() {
    const record = state.record; if (!record || record.status === 'confirmed') return;
    try { setBusy('正在保存人工瑕疵图层…'); const updated = await persistDefects(record, state.strokes); replaceRecord(updated); notify(`已保存 ${updated.defects.length} 笔人工瑕疵标记`); } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function finishCleanup() {
    const record = state.record; if (!record) return;
    if (record.lab_review?.status !== 'confirmed') { notify('请先人工判断 Lab 底色是否正确'); return; }
    try {
      setBusy('正在锁定清理资料并生成避让区…'); let current = record;
      if (state.dirty) { current = await persistDefects(record, state.strokes); replaceRecord(current); await new Promise((resolve) => setTimeout(resolve, 0)); }
      const updated = await api(`/api/scan-cleanups/${record.id}/confirm`, { method: 'POST' }); state.record = updated; state.items = state.items.map((item) => item.id === updated.id ? updated : item); state.strokes = updated.defects || []; state.dirty = false; state.showLab = false; state.showAudit = false; renderList(); renderEditor(); await loadImages(updated); notify('整板扫描清理已确认存档；最终显示已隐藏所有复核颜色，并生成排板用大板与瑕疵避让区'); if (typeof window.loadWorkspace === 'function') await window.loadWorkspace();
    } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  function setBusy(text) {
    state.loading = Boolean(text); const editor = $('#cleanupEditor'); if (!editor) return;
    editor.querySelectorAll('button,input').forEach((node) => { if (text) { node.dataset.wasDisabled = node.disabled ? '1' : ''; node.disabled = true; } else if (node.dataset.wasDisabled !== undefined) { node.disabled = node.dataset.wasDisabled === '1'; delete node.dataset.wasDisabled; } });
    if (text) notify(text);
  }

  $('#scanCleanupFile')?.addEventListener('change', uploadScan);
  window.ScanCleanupUI = { setProject, refresh, palette };
})();
