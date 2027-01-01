(function () {
  const CONFIRM_PHRASES = new Set(['确认', '最终确认', '确认最终版', '确认最终版本', '确认本版', '确认这版', '确认这一版', '确认无误', '确认通过', '确认完成', '审核通过', '审核确认', '通过', '没问题', '没问题确认', '我确认', '我确认无误', '可以定稿', '同意定稿', '定稿', '就这样', '可以了']);
  const handles = new Map();

  const q = (selector) => document.querySelector(selector);
  const jobs = (workspace) => workspace?.original_dxf_jobs || [];
  const revisions = (workspace) => workspace?.original_dxf_revisions || [];

  function isConfirmation(content) {
    return CONFIRM_PHRASES.has(String(content || '').replace(/[\s\u3000，。！？、,.!?；;：:]+/g, ''));
  }

  function findJob(id) {
    return jobs(state.workspace).find(job => job.id === id) || null;
  }

  function latestJobForThread() {
    return jobs(state.workspace).filter(job => job.conversation_id === state.threadId).at(-1) || null;
  }

  function originalMode(workspace) {
    return jobs(workspace).length > 0;
  }

  function decorateCapabilities(caps) {
    const codex = Boolean(caps?.local_codex_available), ai = Boolean(caps?.ai_configured);
    const badge = q('#aiBadge');
    if (badge && codex) {
      badge.classList.toggle('on', true); badge.classList.toggle('off', false);
      badge.querySelector('span').textContent = ai ? '本地 Codex · 多模态已连接' : '本地 Codex 已连接';
    }
    const status = q('#assistantStatus');
    if (status && codex) status.textContent = ai ? '本地 Codex 与多模态已连接 · 可生成原位 DXF' : '本地 Codex 已连接 · 可生成原位 DXF';
  }

  function decorateAuditHtml(auditHtml) {
    if (!originalMode(state.workspace)) return auditHtml;
    return auditHtml + '<div class="original-flow-banner"><strong>原位 DXF 流程</strong><span>系统已完成审图，以下候选仅作分析参考，无需逐件确认。请在右侧项目助理的审图消息中选择保存位置并生成。</span></div>';
  }

  function partActionHtml(part) {
    if (!jobs(state.workspace).some(job => job.artifact_id === part.source_document_id)) return null;
    return '<span class="original-part-note">原位 DXF 流程 · 无需逐件确认</span>';
  }

  function sessionNote(job) {
    return job?.codex_thread_id ? `<p class="original-session-note">Codex 会话已保留在 NatureStone 项目目录：<code>${esc(job.codex_thread_id)}</code></p>` : '';
  }

  function actionCard(job) {
    if (!job) return '';
    if (job.status === 'confirmed') return `<div class="proposal-card original-dxf-card confirmed"><strong>最终版已确认 · 第 ${job.confirmed_revision} 版</strong><p>该版本由用户通过对话明确确认并锁定。</p>${sessionNote(job)}</div>`;
    if (job.status === 'generating') return '<div class="proposal-card original-dxf-card"><strong>本地 Codex 正在处理图纸…</strong><p>请保持页面打开，完成后会写入你选择的位置。</p></div>';
    if (job.status === 'generated') return `<div class="proposal-card original-dxf-card"><strong>第 ${job.current_revision} 版已生成，等待写入</strong><p>请打开保存窗口，把已生成的版本写入你选择的文件。</p>${sessionNote(job)}<button type="button" class="small-btn good original-generate" onclick="OriginalDxfUI.start('${job.id}',this)">打开保存窗口并保存已生成版本</button></div>`;
    const error = job.status === 'failed' && job.last_error ? `<p class="original-error-note">${esc(job.last_error)}</p>` : '';
    return `<div class="proposal-card original-dxf-card"><strong>生成原位 DXF</strong><p>点击后先弹出系统保存窗口，由你选择文件夹和文件名；确认后本地 Codex 才开始生成。</p>${sessionNote(job)}${error}<button type="button" class="small-btn good original-generate" onclick="OriginalDxfUI.start('${job.id}',this)">${job.status === 'failed' ? '重试并选择保存位置' : '生成原位 DXF 并选择保存位置'}</button></div>`;
  }

  function messageHtml(message) {
    const role = message.role === 'user' ? 'user' : 'assistant';
    const evidence = message.evidence?.length ? `<div class="evidence">依据：${message.evidence.map(item => esc(item.note)).join('；')}</div>` : '';
    const metadata = message.metadata || {};
    let card = '';
    if (metadata.event === 'drawing_analysis') card = actionCard(findJob(metadata.job_id));
    if (metadata.event === 'original_dxf_ready') {
      const job = findJob(metadata.job_id);
      const stateLabel = job?.status === 'confirmed' ? '已最终确认' : (job?.current_revision > metadata.revision ? '历史版本' : (job?.status === 'generated' ? '待写入' : '待你审阅'));
      card = `<div class="proposal-card original-dxf-card ${job?.status === 'confirmed' ? 'confirmed' : ''}"><strong>${stateLabel} · 第 ${metadata.revision} 版</strong><p>目标文件：${esc(metadata.filename || '')}</p></div>`;
    }
    if (metadata.event === 'original_dxf_confirmed') card = '<div class="proposal-card original-dxf-card confirmed"><strong>用户已通过对话最终确认</strong></div>';
    return `<div class="message ${role} ${esc(message.kind || 'chat')}">${esc(message.content)}${evidence}${card}</div>`;
  }

  async function ensureThreadReady() {
    if (!state.threadId) await ensureThread();
    return state.threadId;
  }

  async function uploadQuery() {
    const thread = await ensureThreadReady();
    return '&thread_id=' + encodeURIComponent(thread);
  }

  async function handleWritable(handle) {
    if (!handle) return false;
    try {
      let permission = typeof handle.queryPermission === 'function' ? await handle.queryPermission({ mode: 'readwrite' }) : 'granted';
      if (permission === 'prompt' && typeof handle.requestPermission === 'function') permission = await handle.requestPermission({ mode: 'readwrite' });
      return permission === 'granted';
    } catch (_) { return false; }
  }

  async function pickTarget(job, { force = false } = {}) {
    if (typeof window.showSaveFilePicker !== 'function') throw new Error('当前浏览器不支持系统保存窗口，请使用 Edge 或 Chrome 桌面版');
    const key = 'original-dxf:' + job.id;
    let handle = handles.get(job.id) || null;
    if (!force && !handle) { try { handle = await loadLastSlabDirectoryHandle(key); } catch (_) { handle = null; } }
    if (!force && handle && await handleWritable(handle)) {
      handles.set(job.id, handle); return handle;
    }
    const options = {
      id: 'naturestone-original-dxf',
      suggestedName: job.suggested_filename || '原位DXF.dxf',
      types: [{ description: 'DXF 原位图纸', accept: { 'application/dxf': ['.dxf'] } }],
      excludeAcceptAllOption: false,
    };
    if (handle) options.startIn = handle;
    const selected = await window.showSaveFilePicker(options);
    if (!selected.name.toLowerCase().endsWith('.dxf')) throw new Error('请把原位文件名设置为 .dxf 扩展名');
    handles.set(job.id, selected);
    try { await rememberSlabDirectoryHandle(selected, key); } catch (_) {}
    return selected;
  }

  async function fetchRevisionBlob(revisionId) {
    const response = await fetch('/api/original-dxf/revisions/' + encodeURIComponent(revisionId) + '/download?v=' + Date.now(), { headers: { 'X-User-Id': 'web-user', 'X-User-Role': 'admin' }, cache: 'no-store' });
    if (!response.ok) {
      let message = '读取生成的原位 DXF 失败 (' + response.status + ')';
      try { const body = await response.json(); message = body.error?.message || message; } catch (_) {}
      throw new Error(message);
    }
    const blob = await response.blob();
    if (!blob.size) throw new Error('生成的原位 DXF 为空，未写入文件');
    return blob;
  }

  async function writeRevision(revision, handle) {
    if (!await handleWritable(handle)) throw new Error('浏览器没有该文件的写入权限，请重新选择保存位置');
    const blob = await fetchRevisionBlob(revision.id);
    const writable = await handle.createWritable();
    try { await writable.write(blob); await writable.close(); } catch (error) { try { await writable.abort(); } catch (_) {} throw error; }
    return (await fetch('/api/original-dxf/revisions/' + encodeURIComponent(revision.id) + '/delivered', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-User-Id': 'web-user', 'X-User-Role': 'admin' }, body: JSON.stringify({ filename: handle.name }),
    }).then(async response => {
      if (!response.ok) { let message = '记录保存结果失败 (' + response.status + ')'; try { const body = await response.json(); message = body.error?.message || message; } catch (_) {} throw new Error(message); }
      return response.json();
    }));
  }

  async function refreshConversation() {
    state.workspace = await api('/api/projects/' + state.projectId);
    renderWorkspace();
    await loadMessages();
  }

  function appendEphemeral(box, role, content, pending = false) {
    const marker = pending ? ' pending original-pending' : '';
    box.insertAdjacentHTML('beforeend', `<div class="message ${role}${marker}">${esc(content)}</div>`);
    box.scrollTop = box.scrollHeight;
  }

  function removePending() { q('#assistantMessages .original-pending')?.remove(); }

  async function start(jobId, button) {
    if (state.busy) { toast('正在处理上一项任务，请稍候'); return; }
    const job = findJob(jobId); if (!job) return;
    if (button) button.disabled = true;
    state.busy = true;
    let box = null;
    try {
      let handle;
      try { handle = await pickTarget(job, { force: job.current_revision === 0 && job.status !== 'generated' }); }
      catch (error) { if (error?.name === 'AbortError') { toast('已取消选择保存位置'); return; } throw error; }
      box = q('#assistantMessages');
      appendEphemeral(box, 'user', '生成原位 DXF，并保存到我所选择的文件：' + handle.name);
      appendEphemeral(box, 'assistant', '正在调用本地 Codex 生成原位 DXF，请保持页面打开…', true);
      const result = await api('/api/original-dxf/jobs/' + encodeURIComponent(jobId) + '/generate', { method: 'POST' });
      await writeRevision(result.revision, handle);
      await refreshConversation();
      toast(`原位 DXF 第 ${result.revision.revision} 版已写入：${handle.name}`, 8000);
    } catch (error) {
      removePending();
      const target = box || q('#assistantMessages');
      if (target) appendEphemeral(target, 'error', error?.message || '生成原位 DXF 失败');
      toast(error?.message || '生成原位 DXF 失败', 8000);
      try { state.workspace = await api('/api/projects/' + state.projectId); renderWorkspace(); } catch (_) {}
    } finally {
      state.busy = false;
      if (button && button.isConnected) button.disabled = false;
    }
  }

  function shouldHandleChat(workspace, content) {
    return Boolean(state.threadId && jobs(workspace).some(job => job.conversation_id === state.threadId));
  }

  async function sendChat(content, input) {
    const job = latestJobForThread();
    if (!job) return false;
    const confirmation = isConfirmation(content);
    let handle = null;
    if (job.current_revision > 0 && job.status === 'review' && !confirmation) {
      try { handle = await pickTarget(job); }
      catch (error) { if (error?.name === 'AbortError') { toast('已取消选择保存位置，修改意见尚未提交'); return true; } toast(error?.message || '无法选择保存位置', 8000); return true; }
    }
    state.busy = true;
    const box = q('#assistantMessages');
    input.value = '';
    appendEphemeral(box, 'user', content);
    appendEphemeral(box, 'assistant', confirmation ? '正在记录最终确认…' : '正在交给本地 Codex 处理，请保持页面打开…', true);
    try {
      const result = await api('/api/conversations/' + encodeURIComponent(state.threadId) + '/messages', { method: 'POST', body: JSON.stringify({ content }) });
      if (result.requires_delivery) {
        if (!handle) throw new Error('当前文件尚未获得写入权限，请重新选择保存位置');
        await writeRevision(result.original_dxf_revision, handle);
        await refreshConversation();
        toast(`已根据意见生成第 ${result.original_dxf_revision.revision} 版并写回：${handle.name}`, 8000);
      } else {
        await refreshConversation();
      }
    } catch (error) {
      removePending();
      appendEphemeral(box, 'error', error?.message || '项目助理处理失败');
      toast(error?.message || '项目助理处理失败', 8000);
      try { state.workspace = await api('/api/projects/' + state.projectId); renderWorkspace(); } catch (_) {}
    } finally { state.busy = false; input.disabled = false; }
    return true;
  }

  window.OriginalDxfUI = { decorateCapabilities, decorateAuditHtml, partActionHtml, messageHtml, uploadQuery, start, shouldHandleChat, sendChat, isConfirmation };
})();
