/* 大板扫描图清理分项：独立于排板脚本，所有坐标与画布均使用原始扫描像素。 */
(() => {
  const $ = (selector) => document.querySelector(selector);
  const palette = [
    { kind: 'crack', label: '裂纹', color: '#EF4444' },
    { kind: 'hole', label: '孔洞', color: '#84CC16' },
    { kind: 'discoloration', label: '色斑 / 污染', color: '#F97316' },
    { kind: 'edge_damage', label: '崩边 / 边损', color: '#8B5CF6' },
  ];
  const labLegend = [['lighter', '底色偏浅', '#FBBF24'], ['darker', '底色偏深', '#4F46E5']];
  const state = {
    projectId: '', items: [], activeId: '', record: null, images: {}, strokes: [], dirty: false,
    tool: 'crack', brushWidth: 12, sensitivity: 1, showLab: false, showAudit: false,
    draft: null, token: 0, loading: false, viewMode: 'pan', zoom: 1, fitZoom: 1, minZoom: 0.05, maxZoom: 6,
    panX: 0, panY: 0, viewReady: false, panDrag: null,
  };
  const notify = (message, duration = 3500) => { if (typeof window.toast === 'function') window.toast(message, duration); };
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

  function colorJudgmentOf(record) {
    const status = record.color_difference_judgment?.status || 'unjudged';
    if (status === 'color_difference') return { status, label: '人工判定：色差板', short: '色差板', className: 'color-flagged' };
    if (status === 'not_color_difference') return { status, label: '人工判定：不算色差板', short: '非色差板', className: 'color-normal' };
    return { status: 'unjudged', label: '单板属性待人工判定', short: '属性未判定', className: 'color-unjudged' };
  }

  function shadeOf(record) {
    const tolerance = record.base_color_tolerance;
    if (!tolerance) return { title: '待生成', text: '底色容差组待生成' };
    return { title: `${tolerance.group_label.replace('底色容差组 ', '')}组`, text: `${tolerance.group_label} · ${tolerance.group_size}张` };
  }

  function renderList() {
    const box = $('#cleanupList');
    const resetButton = $('#cleanupResetAll'); if (resetButton) resetButton.disabled = !state.items.length || state.loading;
    if (!state.items.length) {
      box.className = 'cleanup-list empty-state'; box.innerHTML = '还没有扫描清理档案。上传一张或多张 JPEG、PNG 或 TIFF 大板扫描图开始。'; return;
    }
    box.className = 'cleanup-list cleanup-files';
    box.innerHTML = state.items.map((record) => {
      const status = statusOf(record);
      const judgment = colorJudgmentOf(record);
      const shade = shadeOf(record);
      const cls = record.status === 'confirmed' ? 'confirmed' : record.lab_review?.status === 'candidate' ? 'review' : '';
      const marks = record.defects?.length || 0;
      return `<button type="button" class="cleanup-file ${record.id === state.activeId ? 'active' : ''}" data-cleanup="${record.id}"><span class="scanlet"></span><span style="min-width:0;flex:1"><strong>${esc(record.label)}</strong><small>${record.width_px} × ${record.height_px} px · ${esc(shade.text)} · ${marks} 处手工标记 · ${esc(status.text)} · ${esc(judgment.short)}</small></span><span class="tag ${judgment.status === 'not_color_difference' && record.status === 'confirmed' ? 'ok' : ''} ${judgment.className}">${esc(judgment.short)}</span></button>`;
    }).join('');
    box.querySelectorAll('[data-cleanup]').forEach((button) => { button.onclick = () => openCleanup(button.dataset.cleanup); });
  }

  async function openCleanup(cleanupId) {
    state.activeId = cleanupId; state.images = {}; state.draft = null; state.panDrag = null; state.dirty = false; state.viewMode = 'pan'; state.viewReady = false;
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
    // 已归档大板只保留一张最终PNG；过程图层已按归档规则清理。
    const archivedOnly = !record.layers?.original;
    // 浏览器通常不能直接解码 TIFF；原 TIFF 已由后端解码并生成同尺寸 PNG 复核图层。
    const keys = archivedOnly ? ['final_effect_base'] : ['contour_overlay', 'final_effect_base'];
    if (!archivedOnly && record.original_media_type !== 'image/tiff') keys.unshift('original');
    if (!archivedOnly && (record.lab_review?.status === 'candidate' || record.layers?.lab_overlay)) keys.push('lab_overlay');
    if (!archivedOnly && record.layers?.defect_overlay) keys.push('defect_overlay');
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

  function colorJudgmentHtml(record) {
    const judgment = record.color_difference_judgment || { status: 'unjudged' };
    const meta = colorJudgmentOf(record); const locked = record.status === 'confirmed';
    const recorded = judgment.reviewed_at ? `<p>人工记录：${esc(judgment.reviewed_by || '')} · ${esc(timeLabel(judgment.reviewed_at))}${judgment.note ? ` · 备注：${esc(judgment.note)}` : ''}</p>` : '';
    if (locked) {
      const message = meta.status === 'color_difference' ? '本板已由人工判为色差板并锁定，单独归类，不进入常规一致底色排板库存。' : '本板已由人工判定不算色差板，可按底色分组进入后续库存与常规排板。';
      return `<section class="cleanup-color-judgment ${meta.className}"><div class="color-judgment-head"><div><span class="color-judgment-eyebrow">单板判定</span><h4>这张大板是否算色差板？</h4></div><span class="color-decision-badge">${esc(meta.label)}</span></div><div class="cleanup-notice ${meta.status === 'color_difference' ? 'review' : 'done'}">${message}</div>${recorded}</section>`;
    }
    return `<section class="cleanup-color-judgment ${meta.className}"><div class="color-judgment-head"><div><span class="color-judgment-eyebrow">单板判定 · 人工选项</span><h4>这张大板是否算色差板？</h4></div><span class="color-decision-badge">${esc(meta.label)}</span></div><p class="color-judgment-help">由人根据整板底色的实际观感判断。Lab候选、纹理掩膜和测量数值只作辅助，系统不会自动把板判为色差板；定稿前可随时改选。</p><div class="color-choice-row"><button type="button" class="color-choice ${meta.status === 'not_color_difference' ? 'active' : ''}" data-color-judgment="not_color_difference"><b>不算色差板</b><small>板内底色自然变化可接受，可按底色组入库</small></button><button type="button" class="color-choice ${meta.status === 'color_difference' ? 'active' : ''}" data-color-judgment="color_difference"><b>算色差板</b><small>单独归类，不进入常规一致底色排板库存</small></button></div><label class="color-judgment-note">人工判定备注（可选）<input id="cleanupColorNote" type="text" maxlength="300" value="${esc(judgment.note || '')}" placeholder="例如：板内底色过渡自然，可接受；或：右侧底色明显发灰，单独归类"></label>${recorded}</section>`;
  }

  function shadeParameterHtml(record) {
    const tolerance = record.base_color_tolerance;
    if (!tolerance) return '<div class="cleanup-base-shade pending"><div><span>系统底色容差分组</span><b>待系统生成</b></div><small>完成 Lab 底色分析后自动按 ΔE* 容差分组</small></div>';
    const name = tolerance.group_label.replace('底色容差组 ', '');
    const center = (tolerance.group_center_lab || []).map((v) => Number(v).toFixed(2));
    const nearest = tolerance.nearest_other_group_delta_e;
    let relation = '当前项目只有这一组容差底色。';
    if (nearest !== null && nearest !== undefined) {
      if (tolerance.depth_relation === 'clear_depth_separate') relation = `与最近异组 ΔL*=${Number(tolerance.nearest_other_group_delta_l).toFixed(2)}，绝对值≥4，提示明显分属不同深浅区。`;
      else if (tolerance.depth_relation === 'transition_depth_3_to_4') relation = `与最近异组 ΔL*=${Number(tolerance.nearest_other_group_delta_l).toFixed(2)}，落入3～4深浅过渡门槛，需重点复核。`;
      else relation = `与最近异组 ΔL*=${Number(tolerance.nearest_other_group_delta_l).toFixed(2)}，绝对值＜3；区分主要来自偏黄、偏冷或发白等色偏，不能单靠深浅判断。`;
    }
    const nearestLine = nearest !== null && nearest !== undefined ? `最近异组中心 ΔE*=${Number(nearest).toFixed(2)} ${nearest <= tolerance.accept_delta_e ? '≤' : '＞'} ${tolerance.accept_delta_e}` : '其他组：尚无';
    return `<div class="cleanup-base-shade"><div class="shade-main"><span>系统自动判定 · 恢复底色容差分组</span><b>${esc(name)}<small>组</small></b><em>${tolerance.group_size} 张同组</em></div><div class="shade-detail"><p><strong>验收容差 ΔE*≤${tolerance.accept_delta_e} 合格</strong>；本板距本组中心 <b>ΔE*=${Number(tolerance.distance_to_center_delta_e).toFixed(2)}</b>，在容差内。${nearestLine}。</p><p>本组底色中心 Lab：L* ${center[0]}，a* ${center[1]}，b* ${center[2]} · 分组键 <code>${esc(tolerance.group_id)}</code></p><p class="shade-scale-note">${esc(relation)} 此参数由系统自动生成，不替代人工“是否算色差板”的判断。</p></div></div>`;
  }

  function labBoxHtml(record) {
    const review = record.lab_review || {}; const summary = review.summary || {}; const classes = summary.classes || {};
    const counts = labLegend.map(([key, label, color]) => `<div class="cleanup-lab-count"><i style="background:${color}"></i><span>${label}</span><b>${fmt(classes[key]?.percent_of_board || 0, 1)}%</b></div>`).join('');
    const separation = summary.base_separation || {};
    const textureNote = separation.texture_pixels !== undefined ? `已先分离纹理：${esc(separation.polarity_label || '')}，约 ${fmt(separation.texture_percent_of_board, 1)}% 的纹理像素单独记入保护掩膜，不参与色差着色。` : '先恢复石材底色，再判断底色深浅，纹理不当作色差。';
    const emptyNote = summary.candidate_pixels === 0 ? '<div class="cleanup-notice done">当前灵敏度未发现超过阈值的底色深浅差异。可调高灵敏度复核细微变化。</div>' : '';
    if (record.status === 'confirmed') {
      return `<div class="cleanup-box"><h4>Lab 底色复核 · 已归档</h4><div class="cleanup-notice done">人工已确认底色差异记录。半透明颜色只保存在复核图层，最终底图与取纹效果不含这些颜色。</div><div class="cleanup-lab-counts">${counts}</div><p>记录于 ${esc(timeLabel(review.reviewed_at))} · ${esc(review.reviewed_by || '')} · 共 ${summary.candidate_pixels || 0} 个候选像素。</p></div>`;
    }
    if (review.status === 'candidate') {
      return `<div class="cleanup-box"><h4>Lab 底色深浅 · 待人工判断</h4><p>${textureNote} 琥珀色只表示底层底色偏浅，靛蓝色只表示底层底色偏深；沿石纹延伸的灰色纹脉不属于色差。</p>${emptyNote}<div class="cleanup-lab-legend">${labLegend.map(([, label, color]) => `<span><i style="width:9px;height:9px;border-radius:2px;background:${color};opacity:.72"></i>${label}</span>`).join('')}</div><div class="cleanup-lab-counts">${counts}</div><label class="cleanup-range">底色识别灵敏度 <b>${fmt(state.sensitivity, 1)}</b><input id="cleanupSensitivity" type="range" min="0.5" max="2.5" step="0.1" value="${state.sensitivity}"></label><div class="cleanup-actions"><button class="button ghost" id="cleanupAnalyzeLab">重新分析</button><button class="button good" id="cleanupConfirmLab">人工确认正确并隐藏颜色</button></div></div>`;
    }
    if (review.status === 'confirmed') {
      return `<div class="cleanup-box"><h4>Lab 底色 · 人工已确认</h4><div class="cleanup-notice">底色判断已记录，半透明颜色默认隐藏。可继续用彩色标记笔标注瑕疵，再确认整板清理完成。</div><div class="cleanup-lab-counts">${counts}</div><div class="cleanup-actions"><button class="button ghost" id="cleanupAnalyzeLab">重新分析底色</button></div></div>`;
    }
    return `<div class="cleanup-box"><h4>Lab 底色复核</h4><p>${esc(summary.note || '尚未生成底色候选。')}</p></div>`;
  }

  function defectBoxHtml(record) {
    const locked = record.status === 'confirmed';
    const count = state.strokes.length;
    const tools = palette.map((item) => `<button type="button" class="cleanup-tool ${!locked && state.viewMode === 'ink' && state.tool === item.kind ? 'active' : ''}" data-tool="${item.kind}" ${locked ? 'disabled' : ''}><i style="background:${item.color}"></i>${item.label}</button>`).join('');
    if (locked) return `<div class="cleanup-box"><h4>人工瑕疵标记 · 已存档</h4><div class="cleanup-tool-grid">${tools}</div><p>已记录 <span class="cleanup-strokes-count">${count}</span> 笔瑕疵，已写入排板避让区。标记颜色为人工复核记录，不画入最终效果底图。</p></div>`;
    return `<div class="cleanup-box"><h4>彩色标记笔 · 人工瑕疵</h4><div class="cleanup-tool-grid">${tools}</div><label class="cleanup-range">笔宽 <b id="cleanupWidthLabel">${state.brushWidth} px</b><input id="cleanupBrushWidth" type="range" min="4" max="60" step="2" value="${state.brushWidth}"></label><p>直接在左侧大板图上按住拖动。笔画保存在原始像素坐标；确认整板后才会成为排板硬避让区。<span class="cleanup-strokes-count">已标 ${count} 笔</span></p><div class="cleanup-actions"><button class="button ghost" id="cleanupUndo" ${count ? '' : 'disabled'}>撤销一笔</button><button class="button danger" id="cleanupClear" ${count ? '' : 'disabled'}>清空</button><button class="button secondary" id="cleanupSaveDefects">保存标记</button></div></div>`;
  }

  function actionsHtml(record) {
    const locked = record.status === 'confirmed';
    const judged = (record.color_difference_judgment?.status || 'unjudged') !== 'unjudged';
    const canFinish = !locked && record.lab_review?.status === 'confirmed' && judged;
    const flagged = record.color_difference_judgment?.status === 'color_difference';
    const archivedOnly = !record.layers?.original;
    const checkbox = record.layers?.lab_overlay ? `<label class="cleanup-layer-toggle"><input id="cleanupShowLab" type="checkbox" ${state.showLab ? 'checked' : ''}><span>${locked ? '显示已归档复核图层（默认隐藏，仅供追溯）' : record.lab_review?.status === 'confirmed' ? '查看已隐藏的 Lab 复核颜色' : '显示 Lab 半透明复核颜色'}</span></label>` : '';
    const downloads = ['original', 'final_effect_base', 'contour_overlay', 'lab_review_preview', 'lab_texture_mask', 'defect_review_preview'].filter((key) => record.layers?.[key]).map((key) => `<a class="cleanup-download" href="${layerUrl(record, key)}" target="_blank" rel="noopener">${({ original: '原图', final_effect_base: archivedOnly ? '归档展示图' : '无叠色底图', contour_overlay: '轮廓识别图', lab_review_preview: 'Lab 复核快照', lab_texture_mask: '纹理剔除掩膜', defect_review_preview: '瑕疵标记快照' })[key]}</a>`).join('');
    const lockedNotice = flagged ? '<div class="cleanup-notice review">此清理档案已锁定为色差板并单独归档；系统已自动建立实测大板档案，请到下方“大板建档”审核。</div>' : '<div class="cleanup-notice done">此清理档案已确认锁定；系统已自动建立实测大板档案，请到下方“大板建档”审核宽高、轮廓、底色和纹理参数。</div>';
    const storageNote = archivedOnly ? `已归档图片：<code>${esc(record.archive_image_path || record.layers?.final_effect_base || '')}</code>。过程文件已清理；重新判定时会从无标注底图恢复工作区。` : `独立保存位置：<code>data/scan_cleanups/${esc(record.id)}</code>。原图字节、原始 ${record.width_px}×${record.height_px} 分辨率保持不变。`;
    return `<div class="cleanup-box"><h4>保存与最终显示</h4>${checkbox}<div class="cleanup-files-row">${downloads}</div><p>${storageNote}</p>${locked ? `${lockedNotice}<div class="cleanup-actions"><button class="button reopen" id="cleanupReopen">↻ 重新判定 / 标注瑕疵</button></div><p>重新打开后会恢复已有的 ${record.defects?.length || 0} 笔人工瑕疵供增删修改，并把Lab判断、是否色差板及大板审核恢复为待人工重新确认；重新确认并审核通过后覆盖原归档图。</p>` : `<div class="cleanup-actions"><button class="button primary" id="cleanupFinish" ${canFinish ? '' : 'disabled'}>确认整板清理完成</button></div><p>${canFinish ? (flagged ? '确认后将锁定为色差板并单独归类；不会进入常规一致底色排板库存。' : '确认后将锁定轮廓、Lab 记录、单板判定和人工瑕疵，并生成常规排板用大板及避让区。') : '须先完成 Lab 底色人工判断和“这张板是否算色差板”的单板人工判定，才可确认整板清理。'}</p>`}</div>`;
  }

  function renderEditor() {
    const record = state.record; const editor = $('#cleanupEditor');
    if (!record) { editor.classList.add('hidden'); editor.innerHTML = ''; return; }
    const status = statusOf(record); editor.classList.remove('hidden');
    const archivedOnly = !record.layers?.original; const panMode = archivedOnly || state.viewMode === 'pan';
    editor.innerHTML = `<div class="cleanup-editor"><div class="cleanup-editor-head"><div><h3>${esc(record.label)} <span class="tag">${esc(record.original_filename)}</span></h3><p>分项编号 ${esc(record.id)} · 原始指纹 ${esc(record.original_sha256).slice(0, 12)}… · ${esc(timeLabel(record.updated_at))}</p></div><span class="cleanup-status ${status.className}">${esc(status.text)}</span></div>${metricsHtml(record)}${shadeParameterHtml(record)}${colorJudgmentHtml(record)}<div class="cleanup-stage"><div class="cleanup-canvas-shell ${record.status === 'confirmed' ? 'confirmed' : ''} ${panMode ? 'pan-mode' : 'ink-mode'} ${archivedOnly ? 'archived-only' : ''}" id="cleanupCanvasShell"><canvas id="cleanupCanvas" width="${record.width_px}" height="${record.height_px}" aria-label="大板扫描清理复核画布"></canvas><div class="cleanup-view-tools">${archivedOnly ? '' : `<button type="button" id="cleanupPanTool" class="${panMode ? 'active' : ''}" title="选择移动工具后，按住鼠标左键拖动画布">✋ 移动</button>`}<button type="button" id="cleanupZoomOut" title="缩小">－</button><span class="zoom-readout" id="cleanupZoomLabel">100%</span><button type="button" id="cleanupZoomIn" title="放大">＋</button><button type="button" id="cleanupZoomFit" title="恢复适合窗口">适合窗口</button></div><span class="cleanup-view-hint">滚轮缩放 · 抓手模式按住左键拖动</span><span class="cleanup-res-badge" id="cleanupResBadge">原始 ${record.width_px} × ${record.height_px} px · 画布未缩放像素</span></div><div class="cleanup-side">${labBoxHtml(record)}${defectBoxHtml(record)}${actionsHtml(record)}</div></div></div>`;
    bindEditor(record); paintCanvas();
  }

  function applyCanvasView() {
    const canvas = $('#cleanupCanvas'); if (!canvas) return;
    canvas.style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
    const label = $('#cleanupZoomLabel'); if (label) label.textContent = `${Math.round(state.zoom * 100)}%`;
  }

  function fitCanvasView() {
    const canvas = $('#cleanupCanvas'), shell = $('#cleanupCanvasShell'); if (!canvas || !shell) return;
    const rect = shell.getBoundingClientRect(); if (!rect.width || !rect.height) return;
    const margin = 18; state.fitZoom = Math.max(0.03, Math.min((rect.width - margin * 2) / canvas.width, (rect.height - margin * 2) / canvas.height));
    state.zoom = state.fitZoom; state.minZoom = state.fitZoom * 0.8; state.maxZoom = Math.max(6, state.fitZoom * 18);
    state.panX = (rect.width - canvas.width * state.zoom) / 2; state.panY = (rect.height - canvas.height * state.zoom) / 2; state.viewReady = true; applyCanvasView();
  }

  function zoomCanvasAt(factor, clientX, clientY) {
    const canvas = $('#cleanupCanvas'), shell = $('#cleanupCanvasShell'); if (!canvas || !shell) return;
    if (!state.viewReady) fitCanvasView();
    const rect = shell.getBoundingClientRect(); const anchorX = clientX === undefined ? rect.width / 2 : clientX - rect.left; const anchorY = clientY === undefined ? rect.height / 2 : clientY - rect.top;
    const oldZoom = state.zoom; const nextZoom = Math.max(state.minZoom, Math.min(state.maxZoom, oldZoom * factor)); if (Math.abs(nextZoom - oldZoom) < 1e-6) return;
    const sourceX = (anchorX - state.panX) / oldZoom, sourceY = (anchorY - state.panY) / oldZoom;
    state.zoom = nextZoom; state.panX = anchorX - sourceX * nextZoom; state.panY = anchorY - sourceY * nextZoom; applyCanvasView();
  }

  function bindEditor(record) {
    const canvas = $('#cleanupCanvas'), shell = $('#cleanupCanvasShell'); if (!canvas || !shell) return;
    const editable = record.status !== 'confirmed';
    requestAnimationFrame(() => { if (state.viewReady) applyCanvasView(); else fitCanvasView(); });
    shell.addEventListener('wheel', (event) => { event.preventDefault(); zoomCanvasAt(Math.exp(-event.deltaY * 0.0012), event.clientX, event.clientY); }, { passive: false });
    $('#cleanupZoomIn')?.addEventListener('click', () => zoomCanvasAt(1.25)); $('#cleanupZoomOut')?.addEventListener('click', () => zoomCanvasAt(0.8)); $('#cleanupZoomFit')?.addEventListener('click', fitCanvasView);
    if (editable) {
      $('#cleanupPanTool')?.addEventListener('click', () => { state.viewMode = 'pan'; renderEditor(); });
      document.querySelectorAll('[data-color-judgment]').forEach((button) => { button.onclick = () => judgeColorDifference(button.dataset.colorJudgment); });
      canvas.addEventListener('pointerdown', (event) => {
        if (event.button !== undefined && event.button !== 0 && event.button !== 1) return;
        if (state.viewMode === 'pan' || event.button === 1) {
          state.panDrag = { pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, panX: state.panX, panY: state.panY };
          canvas.setPointerCapture?.(event.pointerId); shell.classList.add('panning'); event.preventDefault(); return;
        }
        const point = pointOnCanvas(event); state.draft = { kind: state.tool, width_px: state.brushWidth, color_hex: colorOf(state.tool), points: [point] }; state.strokes.push(state.draft); state.dirty = true;
        canvas.setPointerCapture?.(event.pointerId); event.preventDefault(); updateDefectControls(); paintCanvas();
      });
      canvas.addEventListener('pointermove', (event) => {
        if (state.panDrag) { state.panX = state.panDrag.panX + event.clientX - state.panDrag.startX; state.panY = state.panDrag.panY + event.clientY - state.panDrag.startY; applyCanvasView(); event.preventDefault(); return; }
        if (!state.draft) return; const point = pointOnCanvas(event); const last = state.draft.points.at(-1);
        if (Math.hypot(point[0] - last[0], point[1] - last[1]) < 0.8) return;
        state.draft.points.push(point); drawSegment(canvas.getContext('2d'), last, point, state.draft); event.preventDefault();
      });
      const finish = () => { if (state.panDrag) { state.panDrag = null; shell.classList.remove('panning'); return; } if (!state.draft) return; state.draft = null; paintCanvas(); };
      canvas.addEventListener('pointerup', finish); canvas.addEventListener('pointercancel', finish); canvas.addEventListener('lostpointercapture', finish);
      document.querySelectorAll('[data-tool]').forEach((button) => { button.onclick = () => { state.viewMode = 'ink'; state.tool = button.dataset.tool; renderEditor(); }; });
      const widthInput = $('#cleanupBrushWidth'); if (widthInput) widthInput.oninput = () => { state.brushWidth = Number(widthInput.value); $('#cleanupWidthLabel').textContent = `${state.brushWidth} px`; };
      $('#cleanupUndo')?.addEventListener('click', () => { state.strokes.pop(); state.dirty = true; renderEditor(); });
      $('#cleanupClear')?.addEventListener('click', () => { state.strokes = []; state.dirty = true; renderEditor(); });
      $('#cleanupSaveDefects')?.addEventListener('click', saveDefects);
    } else {
      canvas.addEventListener('pointerdown', (event) => { if (event.button !== undefined && event.button !== 0 && event.button !== 1) return; state.panDrag = { pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, panX: state.panX, panY: state.panY }; canvas.setPointerCapture?.(event.pointerId); shell.classList.add('panning'); event.preventDefault(); });
      canvas.addEventListener('pointermove', (event) => { if (!state.panDrag) return; state.panX = state.panDrag.panX + event.clientX - state.panDrag.startX; state.panY = state.panDrag.panY + event.clientY - state.panDrag.startY; applyCanvasView(); event.preventDefault(); });
      const stopPan = () => { if (state.panDrag) { state.panDrag = null; shell.classList.remove('panning'); } }; canvas.addEventListener('pointerup', stopPan); canvas.addEventListener('pointercancel', stopPan); canvas.addEventListener('lostpointercapture', stopPan);
    }
    const sensitivityInput = $('#cleanupSensitivity'); if (sensitivityInput) sensitivityInput.oninput = () => { state.sensitivity = Number(sensitivityInput.value); sensitivityInput.closest('label').querySelector('b').textContent = fmt(state.sensitivity, 1); };
    $('#cleanupAnalyzeLab')?.addEventListener('click', analyzeLab); $('#cleanupConfirmLab')?.addEventListener('click', confirmLab); $('#cleanupFinish')?.addEventListener('click', finishCleanup); $('#cleanupReopen')?.addEventListener('click', reopenCleanup);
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
    const ctx = canvas.getContext('2d'), images = state.images; const archivedOnly = !record.layers?.original;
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
    const badge = $('#cleanupResBadge'); if (badge) badge.textContent = archivedOnly ? `已归档展示图 · 含轮廓/内缩/人工瑕疵/尺寸 · ${record.width_px} × ${record.height_px} px` : (finalView && !state.showAudit ? `最终显示 · 无 Lab/瑕疵叠色 · 原始 ${record.width_px} × ${record.height_px} px` : `${record.width_px} × ${record.height_px} px · 原始像素坐标画布`);
  }

  function replaceRecord(record, { preserveStrokes = false } = {}) {
    state.record = record; state.items = state.items.map((item) => item.id === record.id ? record : item);
    if (!preserveStrokes) { state.strokes = (record.defects || []).map((stroke) => ({ ...stroke, points: stroke.points.map((point) => [...point]) })); state.dirty = false; }
    state.sensitivity = record.lab_review?.sensitivity || state.sensitivity; state.showLab = record.lab_review?.overlay_visible === true && record.status !== 'confirmed'; state.showAudit = false;
    renderList(); renderEditor(); loadImages(record);
  }

  async function uploadScan(event) {
    const input = event.target;
    const files = Array.from(input.files || []);
    if (!files.length) return;
    if (!state.projectId) { notify('请先选择项目'); input.value = ''; return; }
    const projectId = state.projectId;
    const label = input.closest('label');
    const labelText = document.getElementById('scanCleanupUploadText') || label.lastChild;
    const originalText = labelText.textContent;
    const resetButton = $('#cleanupResetAll'); const resetWasDisabled = resetButton?.disabled;
    const total = files.length; const succeeded = []; const failed = [];
    try {
      label.classList.add('disabled'); input.disabled = true; if (resetButton) resetButton.disabled = true;
      for (let index = 0; index < total; index += 1) {
        const file = files[index];
        labelText.textContent = total > 1 ? ` 正在识别 ${index + 1}/${total}…` : ' 保存原图并识别轮廓…';
        try {
          const params = new URLSearchParams({ filename: file.name, label: file.name.replace(/\.[^.]+$/, '') });
          const result = await api(`/api/projects/${projectId}/scan-cleanups?${params}`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer() });
          succeeded.push(result.cleanup);
        } catch (error) {
          failed.push({ name: file.name, message: error.message || '上传失败' });
        }
      }
    } finally {
      input.value = ''; input.disabled = false; label.classList.remove('disabled'); labelText.textContent = originalText;
      if (resetButton) resetButton.disabled = resetWasDisabled;
    }
    const last = succeeded.at(-1);
    if (last && state.projectId === projectId) { state.activeId = last.id; await refresh(last.id); }
    if (total === 1) {
      if (last) notify('原始扫描已保存；轮廓、尺寸与 Lab 底色候选已生成，请人工复核');
      else notify(`上传失败：${failed[0]?.message || '未知错误'}`, 8000);
    } else if (!failed.length) {
      notify(`已上传 ${succeeded.length} 张大板扫描图；轮廓、尺寸与 Lab 底色候选已生成，${succeeded.length > 1 ? '请逐张' : ''}人工复核`);
    } else {
      const reasons = failed.map((item) => `${item.name}（${item.message}）`).join('；');
      notify(succeeded.length ? `已完成 ${succeeded.length}/${total} 张；失败：${reasons}` : `全部 ${total} 张上传失败：${reasons}`, 8000);
    }
  }

  async function analyzeLab() {
    const record = state.record; if (!record || record.status === 'confirmed') return;
    try { setBusy('正在分离纹理并恢复底色…'); state.sensitivity = Number($('#cleanupSensitivity')?.value || state.sensitivity); const updated = await api(`/api/scan-cleanups/${record.id}/lab/analyze`, { method: 'POST', body: JSON.stringify({ sensitivity: state.sensitivity }) }); replaceRecord(updated); notify('已剔除纹理并更新底色深浅候选；半透明颜色仅供人工判断'); } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function confirmLab() {
    const record = state.record; if (!record) return;
    try { setBusy('正在记录人工判断…'); const updated = await api(`/api/scan-cleanups/${record.id}/lab/confirm`, { method: 'POST' }); replaceRecord(updated); notify('底色判断已记录；半透明颜色已隐藏，最终底图保持原色'); } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function judgeColorDifference(decision) {
    const record = state.record; if (!record || record.status === 'confirmed') return;
    const note = $('#cleanupColorNote')?.value.trim() || '';
    try {
      setBusy('正在记录单板人工判定…');
      const updated = await api(`/api/scan-cleanups/${record.id}/color-judgment`, { method: 'POST', body: JSON.stringify({ decision, note }) });
      replaceRecord(updated, { preserveStrokes: state.dirty });
      notify(decision === 'color_difference' ? '人工已判定：算色差板；该板将单独归类，不进入常规一致底色库存' : '人工已判定：不算色差板；可按底色分组进入后续库存');
    } catch (error) { notify(error.message); } finally { setBusy(''); }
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
    if ((record.color_difference_judgment?.status || 'unjudged') === 'unjudged') { notify('请先由人工选择这张大板算不算色差板'); return; }
    try {
      setBusy('正在锁定清理资料并生成避让区…'); let current = record;
      if (state.dirty) { current = await persistDefects(record, state.strokes); replaceRecord(current); await new Promise((resolve) => setTimeout(resolve, 0)); }
      const updated = await api(`/api/scan-cleanups/${record.id}/confirm`, { method: 'POST' }); state.record = updated; state.items = state.items.map((item) => item.id === updated.id ? updated : item); state.strokes = updated.defects || []; state.dirty = false; state.showLab = false; state.showAudit = false; renderList(); renderEditor(); await loadImages(updated); notify('清理档案已锁定，瑕疵避让区已生成；系统实测大板档案已建立，请在下方大板建档审核通过'); if (typeof window.loadWorkspace === 'function') await window.loadWorkspace();
    } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function reopenCleanup() {
    const record = state.record; if (!record || record.status !== 'confirmed' || state.loading) return;
    try {
      setBusy('正在从无标注归档底图恢复工作区并重新分析…');
      const updated = await api(`/api/scan-cleanups/${record.id}/reopen`, { method: 'POST' });
      state.items = state.items.map((item) => item.id === record.id ? updated : item); state.activeId = record.id; state.record = updated; state.viewReady = false; state.viewMode = 'pan'; state.dirty = false;
      renderList(); renderEditor(); await loadImages(updated);
      notify('已恢复为可重新判定状态；原有瑕疵笔画已保留，请重新判断底色、是否色差板、修改瑕疵并确认清理');
      if (typeof window.loadWorkspace === 'function') await window.loadWorkspace();
    } catch (error) { notify(error.message); } finally { setBusy(''); }
  }

  async function resetAllCleanups() {
    if (!state.projectId || !state.items.length || state.loading) return;
    const message = `确认清除本项目全部 ${state.items.length} 张大板的扫描判定吗？\n\n将删除：全部扫描清理档案、Lab人工判断、是否色差板结论、人工瑕疵标记、已归档图片以及由它们生成的大板建档。\n\n不会删除你桌面或电脑中的原始扫描图片。清除后需要重新上传扫描图并再次人工判定。此操作不可撤销。`;
    if (!window.confirm(message)) return;
    try {
      state.loading = true; const result = await api(`/api/projects/${state.projectId}/scan-cleanups/reset`, { method: 'POST', body: JSON.stringify({ confirm: true }) });
      state.items = []; state.activeId = ''; state.record = null; state.images = {}; state.strokes = []; state.viewReady = false;
      renderList(); clearEditor(); notify(`已清空 ${result.cleared_boards} 张大板的本次判定、瑕疵和归档图片，可以重新上传扫描图`);
      if (typeof window.loadWorkspace === 'function') await window.loadWorkspace(); await refresh();
    } catch (error) { notify(error.message); } finally { state.loading = false; }
  }

  function setBusy(text) {
    state.loading = Boolean(text); const editor = $('#cleanupEditor'); if (!editor) return;
    editor.querySelectorAll('button,input').forEach((node) => { if (text) { node.dataset.wasDisabled = node.disabled ? '1' : ''; node.disabled = true; } else if (node.dataset.wasDisabled !== undefined) { node.disabled = node.dataset.wasDisabled === '1'; delete node.dataset.wasDisabled; } });
    if (text) notify(text);
  }

  $('#scanCleanupFile')?.addEventListener('change', uploadScan);
  $('#cleanupResetAll')?.addEventListener('click', resetAllCleanups);
  window.ScanCleanupUI = { setProject, refresh, palette };
  // 防止主工作台先完成首屏渲染、而本分项脚本随后才挂载时漏掉首次加载。
  const initialProject = localStorage.getItem('ns_project');
  if (initialProject) setTimeout(() => { if (state.projectId !== initialProject || !state.items.length) setProject(initialProject); }, 0);
})();
