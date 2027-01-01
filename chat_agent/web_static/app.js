(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  const ui = {
    main: byId('chat-main'), sidebar: byId('sidebar'), openDrawer: byId('open-sidebar'),
    skip: document.querySelector('.skip-link'),
    closeDrawer: byId('close-sidebar'), backdrop: byId('drawer-backdrop'),
    newSession: byId('new-session'), sessionList: byId('session-list'), historyHint: byId('history-hint'),
    title: byId('chat-title'), details: byId('chat-details'), model: byId('model-badge'),
    branchOrigin: byId('branch-origin'), sessionActions: byId('session-actions'),
    editSession: byId('edit-session'), branch: byId('branch-session'), delete: byId('delete-session'),
    newDialog: byId('new-session-dialog'), newForm: byId('new-session-form'), newName: byId('new-session-name'),
    newWorkspace: byId('new-session-workspace'), newError: byId('new-session-error'),
    cancelNew: byId('cancel-new-session'), confirmNew: byId('confirm-new-session'),
    settingsDialog: byId('settings-dialog'), settingsForm: byId('settings-form'), settingsName: byId('settings-name'),
    settingsWorkspace: byId('settings-workspace'), settingsError: byId('settings-error'),
    cancelSettings: byId('cancel-settings'), saveSettings: byId('save-settings'),
    deleteDialog: byId('delete-dialog'), deleteTitle: byId('delete-session-title'), deleteId: byId('delete-session-id'),
    deleteError: byId('delete-error'), cancelDelete: byId('cancel-delete'), confirmDelete: byId('confirm-delete'),
    connectionPanel: byId('connection-panel'), connectionMessage: byId('connection-message'),
    retry: byId('retry-sessions'), scroll: byId('chat-scroll'), empty: byId('empty-chat'),
    examples: byId('examples'), conversation: byId('conversation'), truncated: byId('history-truncated'),
    messages: byId('messages'), messageTemplate: byId('message-template'),
    composer: byId('composer'), input: byId('message-input'), send: byId('send-message'),
    error: byId('chat-error'), status: byId('compose-status'),
    dialog: byId('approval-dialog'), action: byId('approval-action'), path: byId('approval-path'),
    effect: byId('approval-effect'), approvalError: byId('approval-error'),
    deny: byId('approval-deny'), allow: byId('approval-allow'),
  };
  const token = document.querySelector('meta[name="agent-token"]')?.content;
  const mobile = window.matchMedia('(max-width: 700px)');
  const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });
  const state = {
    sessions: [], session: null, model: '', configured: null, defaultWorkspace: '',
    connectionError: '', busy: false, stream: false, approval: null, deletion: null, dialog: null,
  };
  const drafts = new Map();
  let composing = false;
  let scrollFrame = 0;

  class RequestError extends Error {}
  const messageFor = (error, fallback) => error instanceof RequestError ? error.message : fallback;
  const sessionPath = (id) => `/api/sessions/${encodeURIComponent(id)}`;
  const sessionId = (session) => session && typeof session.id === 'string' && session.id ? session.id : null;
  const currentId = () => sessionId(state.session);

  function setText(element, text) {
    element.textContent = text;
    element.hidden = !text;
  }

  async function request(path, { json, stream = false } = {}) {
    if (!token || token === '__AGENT_TOKEN__') {
      throw new RequestError('缺少本地访问令牌。请通过 Agent 启动时显示的本地地址打开此页面。');
    }
    const headers = { 'X-Agent-Token': token, Accept: stream ? 'application/x-ndjson' : 'application/json' };
    // 即使页面采用 no-referrer 策略，同源 POST 请求也要保留 Origin 请求头。
    const options = { headers, cache: 'no-store', mode: 'same-origin', redirect: 'error', referrerPolicy: 'same-origin' };
    if (json !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.method = 'POST';
      options.body = JSON.stringify(json);
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch {
      throw new RequestError('无法连接本地 Agent，请检查服务是否正在运行。');
    }
    if (!response.ok) {
      const failure = await response.json().catch(() => null);
      throw new RequestError(typeof failure?.error === 'string' && failure.error
        ? failure.error
        : `本地 Agent 请求失败（HTTP ${response.status}）。`);
    }
    if (stream) return response;
    return response.json().catch(() => { throw new RequestError('本地 Agent 返回了无法识别的数据。'); });
  }

  function sessionLocked() {
    return Boolean(state.busy || state.stream || state.deletion || state.dialog);
  }

  function canChat() {
    return state.configured === true && !state.watching && !sessionLocked();
  }

  function syncControls() {
    const locked = sessionLocked();
    byId('background-send').hidden=Boolean(state.watching);
    byId('background-send').textContent=state.stream?'转到后台':'后台发送';
    byId('background-send').disabled=state.stream?!readerHandle:!canChat()||!ui.input.value.trim();
    byId('budget-open').hidden=!!(state.stream||state.watching);
    const persisted = currentId() !== null;
    ui.sessionActions.hidden = !persisted;
    ui.editSession.disabled = !persisted || locked;
    ui.branch.disabled = ui.delete.disabled = !persisted || locked;
    ui.newSession.disabled = state.configured === null || locked;
    ui.retry.disabled = locked;
    for (const button of ui.sessionList.querySelectorAll('button')) button.disabled = locked;
    ui.input.disabled = state.configured !== true;
    const adding = Boolean((state.stream || state.watching) && currentRun);
    ui.input.readOnly = locked && !adding;
    ui.input.placeholder = adding ? '补充本次任务的要求…' : '输入消息…';
    byId('update-line').hidden = !adding;
    ui.send.disabled = !(canChat() || adding) || !ui.input.value.trim();
    for (const button of ui.examples.querySelectorAll('button')) button.disabled = !canChat();
  }

  function sessionTitle(session) {
    const title = typeof session.title === 'string' ? session.title.trim() : '';
    return title && title !== '未设置目标' ? title : `会话 ${session.id}`;
  }

  function sessionWorkspace(session) {
    const value = typeof session?.workspace === 'string' ? session.workspace.trim() : '';
    return value || state.defaultWorkspace;
  }

  function workspaceLabel(path) {
    const parts = path.split(/[\\/]+/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : path;
  }

  function branchMetadata(session) {
    const parent = session?.parent_id;
    return typeof parent === 'string' && parent.trim() ? `分支自会话 #${parent}` : '';
  }

  function sessionMetadata(session) {
    const details = [];
    if (typeof session.status === 'string' && session.status.trim() && session.status !== '未设置') {
      details.push(session.status.trim());
    }
    if (typeof session.updated_at === 'string') {
      const date = new Date(session.updated_at);
      if (Number.isFinite(date.getTime())) details.push(dateFormat.format(date));
    }
    const workspace = sessionWorkspace(session);
    if (workspace) details.push(workspaceLabel(workspace));
    return details;
  }

  function renderSessions() {
    const focusId = document.activeElement?.dataset.sessionId;
    state.sessions.sort((a, b) => {
      const delta = (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0);
      return delta || b.id.localeCompare(a.id, 'zh-CN', { numeric: true });
    });
    const list = document.createDocumentFragment();
    let focusButton;
    for (const session of state.sessions) {
      const item = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'session-button';
      button.dataset.sessionId = session.id;
      if (session.id === currentId()) button.setAttribute('aria-current', 'true');
      if (session.id === focusId) focusButton = button;
      const title = document.createElement('span');
      title.className = 'session-title';
      title.textContent = sessionTitle(session);
      button.title = title.textContent;
      const metadata = sessionMetadata(session);
      const origin = branchMetadata(session);
      if (origin) metadata.unshift(origin);
      if (title.textContent !== `会话 ${session.id}`) metadata.unshift(`#${session.id}`);
      const meta = document.createElement('span');
      meta.className = 'session-meta';
      meta.textContent = metadata.join(' · ');
      button.append(title);
      if (meta.textContent) button.append(meta);
      item.append(button);
      list.append(item);
    }
    ui.sessionList.replaceChildren(list);
    setText(ui.historyHint, state.sessions.length ? '' : state.configured === null
      ? (state.connectionError ? '暂时无法读取会话。' : '正在读取会话…') : '暂无历史会话');
    renderHeading();
    syncControls();
    if (focusButton && !focusButton.disabled) focusButton.focus({ preventScroll: true });
  }

  function renderHeading() {
    ui.title.textContent = state.session ? sessionTitle(state.session) : '新会话';
    const details = state.session ? [`会话编号 ${state.session.id}`, ...sessionMetadata(state.session)] : [];
    setText(ui.details, details.join(' · '));
    const workspace = state.session ? sessionWorkspace(state.session) : '';
    if (state.session && workspace) {
      ui.details.title = `工作区：${workspace}`;
      ui.details.textContent = `${details.join(' · ')} · 工作区 ${workspace}`;
      ui.details.dataset.workspace = workspace;
    } else {
      ui.details.removeAttribute('title');
      ui.details.dataset.workspace = '';
    }
    const origin = branchMetadata(state.session);
    setText(ui.branchOrigin, origin);
    ui.branchOrigin.title = origin;
    setText(ui.model, state.model);
    ui.model.title = state.model;
  }

  function renderConnection() {
    const text = state.connectionError || (state.configured === false
      ? '尚未配置 DeepSeek API 密钥。请在项目根目录的 .env 中设置 DEEPSEEK_API_KEY，重启网页服务，然后刷新本页。' : '');
    ui.connectionPanel.hidden = !text;
    ui.connectionMessage.textContent = text;
    ui.retry.hidden = !state.connectionError;
  }

  async function refreshSessions() {
    try {
      const data = await request('/api/sessions');
      if (!Array.isArray(data?.sessions) || typeof data.configured !== 'boolean') {
        throw new RequestError('本地 Agent 返回了无法识别的会话列表。');
      }
      state.sessions = data.sessions.filter(sessionId);
      state.model = typeof data.model === 'string' ? data.model : '';
      state.configured = data.configured;
      state.defaultWorkspace = typeof data.default_workspace === 'string' ? data.default_workspace : '';
      state.connectionError = '';
      state.session = state.sessions.find((session) => session.id === currentId()) || state.session;
    } catch (error) {
      state.connectionError = messageFor(error, '无法读取会话列表，请重新连接。');
    }
    renderConnection();
    renderSessions();
  }

  async function loadSessions() {
    if (sessionLocked()) return;
    state.busy = true;
    syncControls();
    try {
      await refreshSessions();
    } finally {
      state.busy = false;
      syncControls();
    }
  }

  function saveSession(session) {
    if (!sessionId(session)) throw new RequestError('本地 Agent 返回了无效的会话编号。');
    state.session = session;
    state.sessions = [...state.sessions.filter((item) => item.id !== session.id), session];
    renderSessions();
  }

  async function createSession(options = {}) {
    const data = await request('/api/sessions', {
      json: { title: options.title || '', workspace: options.workspace || state.defaultWorkspace },
    });
    saveSession(data?.session);
    newUsage = data.context;
    return data?.session;
  }

  function closeNewDialog() {
    if (state.dialog === 'new' && ui.confirmNew.disabled) return;
    state.dialog = null;
    if (ui.newDialog.open) ui.newDialog.close();
    setText(ui.newError, '');
    syncControls();
    ui.newSession.focus({ preventScroll: true });
  }

  function openNewDialog() {
    if (state.configured !== true || sessionLocked()) return;
    state.dialog = 'new';
    ui.newName.value = '';
    ui.newWorkspace.value = state.defaultWorkspace;
    ui.confirmNew.disabled = false;
    setText(ui.newError, '');
    syncControls();
    ui.newDialog.showModal();
    ui.newName.focus();
  }

  async function submitNewDialog() {
    if (state.dialog !== 'new' || ui.confirmNew.disabled) return;
    const title = ui.newName.value.trim();
    const workspace = ui.newWorkspace.value.trim();
    if (title.length > 120) {
      setText(ui.newError, '会话名称不能超过 120 个字符。');
      return;
    }
    ui.confirmNew.disabled = ui.cancelNew.disabled = true;
    setText(ui.newError, '');
    try {
      await createSession({ title, workspace });
    } catch (error) {
      ui.confirmNew.disabled = ui.cancelNew.disabled = false;
      setText(ui.newError, messageFor(error, '无法创建会话，请重试。'));
      ui.newWorkspace.focus();
      return;
    }
    ui.confirmNew.disabled = ui.cancelNew.disabled = false;
    state.dialog = null;
    ui.newDialog.close();
    // 窄屏从抽屉新建成功后同步解除主面板的交互锁。
    closeDrawer(false);
    setConversation(null);
    restoreDraft();
    // 恢复草稿不会触发输入事件，解除弹窗锁后需主动更新按钮。
    syncControls();
    ui.status.textContent = '已创建会话。';
    if (!mobile.matches && !ui.input.disabled) ui.input.focus({ preventScroll: true });
  }

  function closeSettingsDialog() {
    if (state.dialog === 'settings' && ui.saveSettings.disabled) return;
    state.dialog = null;
    if (ui.settingsDialog.open) ui.settingsDialog.close();
    setText(ui.settingsError, '');
    syncControls();
    ui.editSession.focus({ preventScroll: true });
  }

  function openSettingsDialog() {
    if (!currentId() || sessionLocked()) return;
    state.dialog = 'settings';
    ui.settingsName.value = sessionTitle(state.session) === `会话 ${state.session.id}` ? '' : state.session.title;
    ui.settingsWorkspace.value = sessionWorkspace(state.session);
    ui.saveSettings.disabled = ui.cancelSettings.disabled = false;
    setText(ui.settingsError, '');
    syncControls();
    ui.settingsDialog.showModal();
    ui.settingsName.focus();
    ui.settingsName.select();
  }

  async function submitSettingsDialog() {
    const id = currentId();
    if (state.dialog !== 'settings' || !id || ui.saveSettings.disabled) return;
    const title = ui.settingsName.value.trim();
    const workspace = ui.settingsWorkspace.value.trim();
    if (title.length > 120) {
      setText(ui.settingsError, '会话名称不能超过 120 个字符。');
      return;
    }
    ui.saveSettings.disabled = ui.cancelSettings.disabled = true;
    setText(ui.settingsError, '');
    try {
      const data = await request(`${sessionPath(id)}/settings`, { json: { title, workspace } });
      if (sessionId(data?.session) !== id) throw new RequestError('本地 Agent 返回了无法识别的会话信息。');
      saveSession(data.session);
      chosen=null;
      reloadBoard();
    } catch (error) {
      ui.saveSettings.disabled = ui.cancelSettings.disabled = false;
      setText(ui.settingsError, messageFor(error, '无法保存会话设置，请重试。'));
      ui.settingsWorkspace.focus();
      return;
    }
    ui.saveSettings.disabled = ui.cancelSettings.disabled = false;
    state.dialog = null;
    ui.settingsDialog.close();
    syncControls();
    ui.status.textContent = '会话设置已保存。';
    ui.main.focus({ preventScroll: true });
  }

  function renderConversation() {
    const hasConversation = Boolean(ui.messages.firstElementChild) || !ui.truncated.hidden;
    ui.conversation.hidden = !hasConversation;
    ui.empty.hidden = hasConversation;
  }

  function isAtEnd() {
    return ui.scroll.scrollHeight - ui.scroll.clientHeight - ui.scroll.scrollTop < 85;
  }

  function scrollToEnd() {
    if (scrollFrame) return;
    scrollFrame = window.requestAnimationFrame(() => {
      scrollFrame = 0;
      ui.scroll.scrollTop = ui.scroll.scrollHeight;
    });
  }

  function addMessage(role, text) {
    const message = ui.messageTemplate.content.firstElementChild.cloneNode(true);
    message.classList.add(`message--${role}`);
    message.querySelector('.message-role').textContent = role === 'user' ? '你' : '十一agent';
    const body = message.querySelector('.message-text');
    body.textContent = text;
    const copy = message.querySelector('.copy-button');
    if (role === 'assistant' && navigator.clipboard?.writeText) {
      copy.hidden = !text;
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(body.textContent);
          ui.status.textContent = '已复制回复。';
        } catch {
          ui.status.textContent = '无法访问剪贴板，请选中文本后复制。';
        }
      });
    }
    ui.messages.append(message);
    return { message, body, copy };
  }

  function addNotice(text) {
    const follow = isAtEnd();
    const notice = document.createElement('p');
    notice.className = 'transcript-notice';
    notice.setAttribute('role', 'status');
    const label = document.createElement('strong');
    label.textContent = '提示：';
    notice.append(label, document.createTextNode(text));
    ui.messages.append(notice);
    renderConversation();
    if (follow) scrollToEnd();
  }

  const cleanToolText = (value, limit) => {
    if (typeof value !== 'string') return '';
    const text = value.replace(/[\r\n\t]+/g, ' ').trim();
    return text.length > limit ? `${text.slice(0, limit).trimEnd()}…` : text;
  };

  function toolSummaryText(items) {
    const verbs = [];
    let running = '';
    for (const item of items) {
      const verb = typeof item?.verb === 'string' ? item.verb.trim() : '';
      if (!verb) continue;
      if (item.running) { running = verb; continue; }
      if (!verbs.includes(verb)) verbs.push(verb);
    }
    if (running) return `${verbs.length ? `已${verbs.join('，')}，` : ''}正在${running}…`;
    if (!verbs.length) return '使用工具';
    return `已${verbs.join('，')}${verbs.length >= 3 ? '等' : ''}`;
  }

  // 每批调用折叠为一行，展开后可查看操作对象、
  // 实时进度和错误信息。使用原生 <details> 元素，
  // 方便键盘和屏幕阅读器用户操作。
  function executionTree(before = null) {
    const nodes = new Map();
    const labels = {running:'执行中', completed:'完成', ok:'完成', failed:'失败', error:'错误',
      partial:'部分完成', blocked:'受阻', unsupported:'能力缺失', needs_input:'待补充',
      skipped:'已跳过', uncertain:'待核实', unverified:'未核验',reconsider:'请求重审'};
    return node => {
      let view = nodes.get(node.id);
      if (!view) {
        const box = document.createElement('details');
        box.className = 'execution-node';
        const title = document.createElement('summary');
        const note = document.createElement('div');
        box.append(title, note);
        if (node.parent) nodes.get(node.parent)?.box.append(box);
        else ui.messages.insertBefore(box, before);
        box.open = node.status === 'running' && node.depth < 3;
        view = {box, title, note};
        nodes.set(node.id, view);
      }
      view.title.textContent = (node.kind === 'decision' ? '执行树' : node.title) + ' · ' +
        (labels[node.status] || node.status);
      const lines=[];
      if(node.peer) lines.push('分支 '+node.peer+' · 继承至第 '+node.inherited_through+' 轮 · 独立压缩 '+(node.compactions||0)+' 次');
      if(node.execution) lines.push(...executionLines(node.execution));
      if(node.detail) lines.push(node.detail);
      for(const m of node.letters||[]) lines.push('✉ → '+(m.to==='all'?'全体同伴':m.to)+' · '+m.body);
      view.note.textContent = lines.join('\n');
      view.note.hidden = !lines.length;
      if (!node.parent && node.status === 'completed') view.box.open = false;
    };
  }

  function executionLines(plan) {
    const lines = ['局部目标 · '+plan.local];
    plan.steps.forEach((step,i) => lines.push((i+1)+' · '+step));
    for (const change of plan.revisions) {
      lines.push('调整原因 · '+change.reason+' · '+change.source);
    }
    for (const check of plan.checks) {
      lines.push(check.id+' · '+check.condition+' · '+(check.evidence.join('、') || '待取证'));
    }
    if (plan.duplicates) lines.push('已复用 '+plan.duplicates+' 次检索');
    if (plan.issue) lines.push(plan.issue);
    return lines;
  }

  function createToolBlock() {
    const details = document.createElement('details');
    details.className = 'tool-log';
    const summary = document.createElement('summary');
    summary.className = 'tool-log-head';
    const label = document.createElement('span');
    label.className = 'tool-log-label';
    const count = document.createElement('span');
    count.className = 'tool-log-count';
    summary.append(label, count);
    const list = document.createElement('ol');
    list.className = 'tool-log-items';
    details.append(summary, list);
    const block = { details, label, count, list, items: [], manual: false };
    // 只有实际点击才算手动操作，通过程序展开面板不会触发点击事件。
    summary.addEventListener('click', () => { block.manual = true; });
    return block;
  }

  function setToolExpanded(block, expanded) {
    if (block.details.open !== expanded) block.details.open = expanded;
  }

  function refreshToolBlock(block) {
    block.label.textContent = toolSummaryText(block.items);
    block.count.textContent = String(block.items.length);
    block.details.classList.toggle('tool-log--error', block.items.some((entry) => entry.failed));
    block.details.classList.toggle('tool-log--running', block.items.some((entry) => entry.running));
  }

  function paintToolRow(entry) {
    const state = entry.running ? 'running' : entry.failed ? 'error' : entry.skipped ? 'skipped' : 'done';
    entry.row.className = `tool-log-item tool-log-item--${state}`;
    entry.mark.textContent = entry.running ? '···' : entry.failed ? '✕' : entry.skipped ? '–' : '✓';
    entry.mark.setAttribute('aria-label', entry.running ? '执行中' : entry.failed ? '未完成'
      : entry.skipped ? '未执行' : '完成');
    if (entry.detail) {
      if (!entry.detailNode) {
        entry.detailNode = document.createElement('span');
        entry.detailNode.className = 'tool-log-detail';
        entry.row.append(entry.detailNode);
      }
      entry.detailNode.textContent = entry.detail;
      entry.detailNode.title = entry.detail;
    } else if (entry.detailNode) {
      entry.detailNode.remove();
      entry.detailNode = null;
    }
  }

  function appendToolItem(block, item, running = false) {
    const entry = {
      verb: cleanToolText(item?.verb, 24) || '调用工具',
      target: cleanToolText(item?.target, 120),
      detail: running ? '' : cleanToolText(item?.detail, 200),
      failed: !running && item?.status === 'error',
      skipped: !running && item?.status === 'skipped',
      running,
      row: document.createElement('li'),
      mark: document.createElement('span'),
      detailNode: null,
    };
    entry.mark.className = 'tool-log-mark';
    entry.mark.setAttribute('role', 'img');
    const verb = document.createElement('span');
    verb.className = 'tool-log-verb';
    verb.textContent = entry.verb;
    entry.row.append(verb);
    if (entry.target) {
      const target = document.createElement('span');
      target.className = 'tool-log-target';
      target.textContent = entry.target;
      target.title = entry.target;
      entry.row.append(target);
    }
    entry.row.append(entry.mark);
    paintToolRow(entry);
    block.items.push(entry);
    block.list.append(entry.row);
    refreshToolBlock(block);
    return entry;
  }

  // 工具按顺序执行，因此下一条结果对应第一行未完成的调用。
  function settleToolItem(block, item) {
    const pending = block.items.find((entry) => entry.running);
    if (!pending) return appendToolItem(block, item);
    pending.running = false;
    pending.failed = item?.status === 'error';
    pending.skipped = item?.status === 'skipped';
    pending.detail = cleanToolText(item?.detail, 200);
    paintToolRow(pending);
    refreshToolBlock(block);
    return pending;
  }

  function addToolBlock(items) {
    const block = createToolBlock();
    for (const item of items) appendToolItem(block, item);
    ui.messages.append(block.details);
    return block;
  }

  let currentRun = null;
  let newUsage = null;
  const stopTask = byId('stop-task');

  function showSessionTotals(totals) {
    const line = byId('session-totals');
    line.hidden = !totals?.runs;
    if (line.hidden) return;
    const tokens = (totals.input_tokens + totals.output_tokens).toLocaleString('zh-CN');
    const partial = totals.measured < totals.requests ? '（部分）' : '';
    const seconds = (totals.elapsed_ms / 1000).toFixed(1);
    line.textContent = '会话累计 · ' + totals.runs + ' 轮 · ' + tokens + ' token' + partial +
      ' · ' + seconds + ' 秒 · 子 Agent ' + totals.child_calls + ' 次 · 压缩请求 ' + totals.compression_calls + ' 次';
  }

  function showStats(info) {
    if (info.session_totals) showSessionTotals(info.session_totals);
    const fmt = n => n.toLocaleString('zh-CN');
    const labels = {main: '主模型', compression: '压缩中', child: '子 Agent'};
    byId('run-stats').hidden = false;
    byId('stats-phase').textContent = info.active ? labels[info.category] : '本轮';
    const pending = info.requests - Number(info.active) > info.measured;
    byId('stats-total').textContent = info.measured
      ? fmt(info.input_tokens + info.output_tokens) + (pending ? '（部分）' : '') : '—';
    byId('stats-io').textContent = info.measured
      ? '输入 ' + fmt(info.input_tokens) + ' · 输出 ' + fmt(info.output_tokens) + ' · 主输入峰值 ' + fmt(info.main_peak || 0) : '等待用量回传';
    if (!info.measured && info.category === 'end') byId('stats-io').textContent = '未返回用量';
    byId('stats-cache').textContent = info.cache_input
      ? fmt(info.cached_tokens) + ' (' + (100 * info.cached_tokens / info.cache_input).toFixed(1) + '%)' : '—';
    byId('stats-child').textContent = fmt(info.child_calls);
    byId('stats-compress').textContent = fmt(info.compression_calls);
  }

  function showContext(info) {
    const meter = byId('context-meter');
    meter.hidden = !info?.limit;
    if (meter.hidden) return;
    const { used, limit, phase, done, total, cycle, compactions } = info;
    const percent = used / limit * 100;
    const bar = byId('context-bar');
    bar.value = Math.min(percent, 100);
    bar.classList.toggle('high', percent >= 75);
    byId('context-percent').textContent = percent.toFixed(1) + '%';
    byId('context-count').textContent = (info.executor ? '执行层约 ' : '主会话约 ') +
      used.toLocaleString('zh-CN') + ' / ' + limit.toLocaleString('zh-CN') + ' token';
    const progress = byId('context-progress');
    const compressing = phase === 'history' || phase === 'fragment';
    progress.hidden = !compressing;
    let note = '';
    if (compressing) {
      progress.value = total ? 100 * done / total : 0;
      note = phase === 'history' ? '压缩历史 · ' + done + ' / ' + total + ' 轮' :
        '压缩任务材料 · ' + Math.floor(progress.value) + '%';
    } else if (phase === 'deferred') {
      note = '压缩未完成，下轮重试';
    } else if (phase === 'overflow') {
      note = '模型窗口超限，正在缩短输入并重试…';
    } else if (phase === 'continue') {
      note = '检查点已保存，正在自动续轮…';
    } else if (compactions) {
      note = '已自动压缩 ' + compactions + ' 次';
    }
    if (cycle) note += (note ? ' · ' : '') + '自动续轮 ' + cycle;
    byId('context-phase').textContent = note;
    byId('context-work').hidden = !note;
    if (info.run && phase !== 'idle') {
      if (currentRun!==info.run) {
        currentRun=info.run;
        chosen=null;
        syncControls();
        reloadBoard();
      }
      stopTask.hidden = false;
    }
    if (phase === 'idle') stopTask.hidden = true;
  }

  stopTask.addEventListener('click', async () => {
    const run = currentRun;
    if (!run) return;
    stopTask.disabled = true;
    ui.status.textContent = '等待当前操作结束后停止…';
    try {
      await request(sessionPath(currentId()) + '/stop', { json: { run } });
    } catch (error) {
      if (currentRun === run) {
        stopTask.disabled = false;
        setText(ui.error, messageFor(error, '未能停止任务。'));
      }
    }
  });

  function setConversation(data) {
    if (state.watching) {
      state.watching=false;
      watched=null;
      currentRun=null;
      stopTask.hidden=true;
      closeApproval();
    }
    chosen=null;
    reloadBoard();
    showSessionTotals(data?.session_totals);
    byId('run-stats').hidden = true;
    showContext(data?.context || (currentId() ? newUsage : null));
    newUsage = null;
    ui.messages.replaceChildren();
    ui.truncated.hidden = !data?.history_truncated;
    if (Array.isArray(data?.messages)) {
      for (const item of data.messages) {
        if ((item?.role === 'user' || item?.role === 'assistant') && typeof item.content === 'string') {
          if (item.tree?.length > 1) item.tree.forEach(executionTree());
          else if (item.role === 'assistant' && Array.isArray(item.tools) && item.tools.length) {
            addToolBlock(item.tools);
          }
          addMessage(item.role, item.content);
        }
      }
    }
    renderConversation();
    scrollToEnd();
  }

  function fitInput() {
    ui.input.style.height = 'auto';
    ui.input.style.height = `${ui.input.scrollHeight}px`;
  }

  function restoreDraft() {
    ui.input.value = drafts.get(currentId()) || '';
    fitInput();
  }

  async function navigateTo(id) {
    if (state.busy || state.stream || state.configured === null) return;
    const fromDrawer = ui.sidebar.classList.contains('is-open');
    closeDrawer(false);
    state.busy = true;
    setText(ui.error, '');
    ui.status.textContent = id === null ? '正在新建会话…' : '正在读取会话…';
    syncControls();
    let succeeded = false;
    try {
      if (id === null) {
        await createSession();
        setConversation(null);
      } else {
        const data = await request(sessionPath(id));
        if (!Array.isArray(data?.messages) || sessionId(data.session) !== id) {
          throw new RequestError('本地 Agent 返回了无法识别的会话记录。');
        }
        saveSession(data.session);
        setConversation(data);
      }
      restoreDraft();
      succeeded = true;
    } catch (error) {
      setText(ui.error, messageFor(error, id === null ? '无法新建会话，请重试。' : '无法打开会话，请重试。'));
    } finally {
      state.busy = false;
      ui.status.textContent = '';
      syncControls();
      if (fromDrawer || document.activeElement === document.body) {
        if (succeeded && !mobile.matches && !ui.input.disabled) ui.input.focus({ preventScroll: true });
        else ui.main.focus({ preventScroll: true });
      }
    }
  }

  async function branchCurrent() {
    const id = currentId();
    if (!id || sessionLocked()) return;
    state.busy = true;
    setText(ui.error, '');
    ui.status.textContent = '正在复制会话和记忆…';
    syncControls();
    let completed = false;
    try {
      const data = await request(`${sessionPath(id)}/branch`, { json: {} });
      if (!sessionId(data?.session) || data.session.id === id || data.session.parent_id !== id || !Array.isArray(data.messages)) {
        throw new RequestError('本地 Agent 返回了无法识别的分支。');
      }
      saveSession(data.session);
      setConversation(data);
      restoreDraft();
      completed = true;
    } catch (error) {
      setText(ui.error, messageFor(error, '无法创建会话分支，请重试。'));
    } finally {
      state.busy = false;
      ui.status.textContent = completed ? '已切换到新分支。' : '';
      syncControls();
      if (completed && !mobile.matches && !ui.input.disabled) ui.input.focus({ preventScroll: true });
    }
  }

  function openDelete() {
    const id = currentId();
    if (!id || sessionLocked()) return;
    state.deletion = { id, pending: false };
    ui.deleteTitle.textContent = sessionTitle(state.session);
    ui.deleteId.textContent = `#${id}`;
    ui.cancelDelete.disabled = ui.confirmDelete.disabled = false;
    setText(ui.deleteError, '');
    syncControls();
    ui.deleteDialog.showModal();
    ui.cancelDelete.focus();
  }

  function cancelDelete() {
    if (!state.deletion || state.deletion.pending) return;
    state.deletion = null;
    ui.deleteDialog.close();
    syncControls();
    ui.delete.focus({ preventScroll: true });
  }

  async function confirmDelete() {
    const deletion = state.deletion;
    if (!deletion || deletion.pending || currentId() !== deletion.id) return;
    deletion.pending = true;
    ui.cancelDelete.disabled = ui.confirmDelete.disabled = true;
    setText(ui.deleteError, '');
    try {
      const data = await request(`${sessionPath(deletion.id)}/delete`, { json: { confirm: true } });
      if (data?.ok !== true) throw new RequestError('本地 Agent 未确认删除。');
    } catch (error) {
      deletion.pending = false;
      ui.cancelDelete.disabled = ui.confirmDelete.disabled = false;
      setText(ui.deleteError, messageFor(error, '无法删除会话，请重试。'));
      ui.cancelDelete.focus();
      return;
    }
    state.deletion = null;
    drafts.delete(deletion.id);
    state.sessions = state.sessions.filter((item) => item.id !== deletion.id);
    state.session = null;
    ui.deleteDialog.close();
    setText(ui.error, '');
    setConversation(null);
    restoreDraft();
    renderSessions();
    ui.status.textContent = '会话已移到本地回收站。';
    ui.main.focus({ preventScroll: true });
  }

  function openDrawer() {
    if (!mobile.matches) return;
    ui.sidebar.inert = false;
    ui.sidebar.classList.add('is-open');
    ui.backdrop.hidden = false;
    ui.openDrawer.setAttribute('aria-expanded', 'true');
    ui.closeDrawer.focus();
    ui.main.inert = ui.skip.inert = true;
  }

  function closeDrawer(returnFocus = true) {
    const wasOpen = ui.sidebar.classList.contains('is-open');
    ui.main.inert = ui.skip.inert = false;
    ui.sidebar.classList.remove('is-open');
    ui.sidebar.inert = mobile.matches;
    ui.backdrop.hidden = true;
    ui.openDrawer.setAttribute('aria-expanded', 'false');
    if (wasOpen && returnFocus && mobile.matches) ui.openDrawer.focus({ preventScroll: true });
  }

  function closeApproval() {
    state.approval = null;
    if (ui.dialog.open) ui.dialog.close();
  }

  function showApproval(event) {
    if (typeof event.id !== 'string' || !event.id ||
        [event.action, event.path, event.effect].some((value) => typeof value !== 'string')) {
      throw new RequestError('收到无效的审批请求，本轮未继续执行。');
    }
    if (state.approval && !state.approval.sending) {
      if (state.approval.id === event.id) return;
      throw new RequestError('收到重叠的审批请求，本轮未继续执行。');
    }
    closeDrawer(false);
    state.approval = { id: event.id, sending: false };
    ui.dialog.querySelector('.approval-details').dataset.operation = event.action;
    const labels = { write_code: '新建代码', edit_code: '写入代码', run_project_tests: '运行项目测试', make_directory: '新建目录', create_empty_file: '新建空文件',
      paper_cut_preflight: '剪纸素材预检', paper_cut_build: '构建剪纸工程', paper_cut_demo: '构建虚构样例', paper_cut_render: '渲染剪纸视频' };
    ui.action.textContent = Object.prototype.hasOwnProperty.call(labels, event.action) ? labels[event.action] : event.action || '—';
    ui.path.textContent = event.path || '—';
    ui.effect.textContent = event.effect || '—';
    ui.deny.disabled = ui.allow.disabled = false;
    setText(ui.approvalError, '');
    ui.status.textContent = '等待本地操作审批…';
    if (!ui.dialog.open) ui.dialog.showModal();
    ui.deny.focus();
  }

  async function submitApproval(approved) {
    const approval = state.approval;
    if (!approval || approval.sending) return;
    approval.sending = true;
    ui.deny.disabled = ui.allow.disabled = true;
    setText(ui.approvalError, '');
    try {
      const data = await request(`/api/approvals/${encodeURIComponent(approval.id)}`, { json: { approved } });
      if (data?.ok !== true) throw new RequestError('本地 Agent 未确认审批结果。');
      if (state.approval !== approval) return;
      closeApproval();
      ui.status.textContent = '正在等待回复…';
    } catch (error) {
      if (state.approval !== approval) return;
      approval.sending = false;
      ui.deny.disabled = ui.allow.disabled = false;
      setText(ui.approvalError, messageFor(error, '未能提交审批结果，请重试。'));
      ui.deny.focus();
    }
  }

  async function readStream(response, onEvent) {
    if (!response.body) throw new RequestError('当前浏览器无法读取流式回复。');
    const reader = response.body.getReader();
    readerHandle=reader;
    syncControls();
    const decoder = new TextDecoder('utf-8', { fatal: true });
    let pending = '';
    const acceptLine = (line) => {
      if (!line.trim()) return false;
      let event;
      try { event = JSON.parse(line); } catch { throw new RequestError('本地 Agent 返回了无效的流式数据。'); }
      if (typeof event?.type !== 'string') throw new RequestError('本地 Agent 返回了无效的流式事件。');
      return onEvent(event);
    };
    try {
      while (true) {
        const { value, done } = await reader.read();
        pending += done ? decoder.decode() : decoder.decode(value, { stream: true });
        let lineEnd;
        while ((lineEnd = pending.indexOf('\n')) !== -1) {
          const line = pending.slice(0, lineEnd);
          pending = pending.slice(lineEnd + 1);
          if (acceptLine(line)) return;
        }
        if (done) {
          if (acceptLine(pending)) return;
          throw new RequestError('回复意外中断，未收到完成信号。可重新打开该会话确认保存状态。');
        }
      }
    } finally {
      void reader.cancel().catch(() => {});
      readerHandle=null;
      reader.releaseLock();
    }
  }

  async function sendMessage() {
    const text = ui.input.value.trim();
    if ((state.stream || state.watching) && currentRun) return submitUpdate('note');
    if (!text || !canChat()) return;
    const draftId = currentId();
    state.stream = true;
    byId('run-stats').hidden = true;
    let started = performance.now();
    let timer;
    const tick = () => {
      byId('stats-time').textContent = ((performance.now() - started) / 1000).toFixed(1) + ' 秒';
    };
    setText(ui.error, '');
    ui.status.textContent = '正在等待回复…';
    syncControls();
    let assistant;
    let toolBlock = null;
    let tree = null;
    let root = null;
    let copyAvailable = false;
    let completed = false;
    try {
      if (!state.session) await createSession();
      const response = await request(`${sessionPath(currentId())}/chat`, { json: { text, limits:nextLimits }, stream: true });
      byId("limits").reset();
      drafts.delete(draftId);
      ui.input.value = '';
      fitInput();
      addMessage('user', text);
      assistant = addMessage('assistant', '');
      copyAvailable = Boolean(navigator.clipboard?.writeText);
      const content = document.createTextNode('');
      assistant.body.append(content);
      renderConversation();
      scrollToEnd();
      await readStream(response, (event) => {
        switch (event.type) {
          case 'tree':
            if (!event.node.parent) root = event.node;
            if (!tree && event.node.parent) {
              tree = executionTree(assistant.message);
              tree(root);
            }
            if (tree) tree(event.node);
            break;
          case 'stats':
            showStats(event);
            started = performance.now() - event.elapsed_ms;
            tick();
            if (event.category === 'end') clearInterval(timer);
            else if (!timer) timer = setInterval(tick, 200);
            break;
          case 'context':
            showContext(event);
            break;
          case 'chunk':
            if (typeof event.text === 'string' && event.text) {
              const follow = isAtEnd();
              if (!content.data) ui.status.textContent = '正在生成回复…';
              content.appendData(event.text);
              if (follow) scrollToEnd();
            }
            break;
          case 'notice':
            if (typeof event.text === 'string' && event.text) addNotice(event.text);
            break;
          case 'tool': {
            if (tree) {
              ui.status.textContent = event.phase === 'start' ? '正在执行：' + event.verb : '正在核对执行结果…';
              break;
            }
            const follow = isAtEnd();
            if (!toolBlock) {
              toolBlock = createToolBlock();
              ui.messages.insertBefore(toolBlock.details, assistant.message);
            }
            if (event.phase === 'start') {
              appendToolItem(toolBlock, event, true);
              // 长时间构建或渲染时保持面板展开，让用户能看到进度。
              setToolExpanded(toolBlock, true);
              ui.status.textContent = `正在执行：${cleanToolText(event.verb, 24) || '工具'}`;
            } else {
              const entry = settleToolItem(toolBlock, event);
              ui.status.textContent = entry.failed ? `未完成：${entry.verb}`
                : entry.skipped ? `未执行：${entry.verb}` : `已完成：${entry.verb}`;
              if (!toolBlock.manual && toolBlock.items.every((item) => !item.running)) {
                setToolExpanded(toolBlock, false);
              }
            }
            renderConversation();
            if (follow) scrollToEnd();
            break;
          }
          case 'approval':
            showApproval(event);
            break;
          case 'approval_decided':
            if(state.approval?.id===event.id) closeApproval();
            break;
          case 'approval_expired':
            if (state.approval?.id === event.id) {
              closeApproval();
              addNotice('本地操作审批已超时，未执行操作。');
              ui.status.textContent = '审批已超时，未执行操作。';
            }
            break;
          case 'error':
            throw new RequestError(typeof event.text === 'string' && event.text ? event.text : '本轮回复未能完成。');
          case 'done': {
            const follow = isAtEnd();
            // 保存的最终回答可能不包含工具调用前已输出的文字。
            if (typeof event.text === 'string' && event.text) content.data = event.text;
            if (follow) scrollToEnd();
            return true;
          }
        }
        return false;
      });
      completed = true;
    } catch (error) {
      if (transition) return;
      if (draftId === null && currentId() !== null && !assistant) {
        drafts.delete(null);
        drafts.set(currentId(), ui.input.value);
      }
      setText(ui.error, messageFor(error, '回复意外中断。请检查本地 Agent 是否仍在运行。'));
    } finally {
      clearInterval(timer);
      if (!completed && tree && root) tree({...root, status: 'failed', detail: '任务中断，请核对已执行的步骤。'});
      closeApproval();
      currentRun = null;
      stopTask.hidden = true;
      stopTask.disabled = false;
      if (!completed) byId('context-work').hidden = true;
      if (toolBlock && !completed) {
        for (const entry of toolBlock.items.filter((item) => item.running)) {
          entry.running = false;
          entry.failed = true;
          entry.detail = entry.detail || '本轮在工具执行过程中中断，未确认结果。';
          paintToolRow(entry);
        }
        refreshToolBlock(toolBlock);
      }
      if (assistant) {
        if (!assistant.body.textContent) assistant.message.remove();
        else assistant.copy.hidden = !copyAvailable;
        renderConversation();
      }
      if (completed) {
        ui.status.textContent = '回复已完成。';
        await refreshSessions();
      } else {
        ui.status.textContent = '';
      }
      state.stream = false;
      if(transition) {transition=false;await navigateTo(currentId());void syncLive();}
      reloadBoard();
      syncControls();
      if (document.activeElement === document.body && !mobile.matches && !ui.input.disabled) {
        ui.input.focus({ preventScroll: true });
      }
    }
  }

  ui.openDrawer.addEventListener('click', openDrawer);
  ui.closeDrawer.addEventListener('click', () => closeDrawer());
  ui.backdrop.addEventListener('click', () => closeDrawer());
  mobile.addEventListener('change', () => {
    const focusInSidebar = ui.sidebar.contains(document.activeElement);
    closeDrawer(false);
    if (focusInSidebar && mobile.matches) ui.openDrawer.focus({ preventScroll: true });
    fitInput();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (ui.sidebar.classList.contains('is-open')) {
      event.preventDefault();
      closeDrawer();
    }
  });
  ui.newSession.addEventListener('click', openNewDialog);
  ui.editSession.addEventListener('click', openSettingsDialog);
  ui.cancelNew.addEventListener('click', closeNewDialog);
  ui.newForm.addEventListener('submit', (event) => {
    event.preventDefault();
    void submitNewDialog();
  });
  ui.newDialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    closeNewDialog();
  });
  ui.cancelSettings.addEventListener('click', closeSettingsDialog);
  ui.settingsForm.addEventListener('submit', (event) => {
    event.preventDefault();
    void submitSettingsDialog();
  });
  ui.settingsDialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    closeSettingsDialog();
  });
  ui.branch.addEventListener('click', () => void branchCurrent());
  ui.delete.addEventListener('click', openDelete);
  ui.cancelDelete.addEventListener('click', cancelDelete);
  ui.confirmDelete.addEventListener('click', () => void confirmDelete());
  ui.deleteDialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    cancelDelete();
  });
  ui.sessionList.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-session-id]');
    if (button) void navigateTo(button.dataset.sessionId);
  });
  ui.retry.addEventListener('click', () => void loadSessions());
  ui.examples.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-prompt]');
    if (!button || !canChat()) return;
    const draft = ui.input.value;
    ui.input.value = draft.trim() ? `${draft}\n${button.dataset.prompt}` : button.dataset.prompt;
    ui.input.dispatchEvent(new Event('input'));
    ui.input.focus();
  });
  ui.input.addEventListener('compositionstart', () => { composing = true; });
  ui.input.addEventListener('compositionend', () => { composing = false; });
  ui.input.addEventListener('input', () => {
    if (ui.input.value) drafts.set(currentId(), ui.input.value);
    else drafts.delete(currentId());
    fitInput();
    syncControls();
  });
  ui.input.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey ||
        event.isComposing || composing || event.keyCode === 229) return;
    event.preventDefault();
    if (!ui.send.disabled) ui.composer.requestSubmit();
  });
  ui.composer.addEventListener('submit', (event) => {
    event.preventDefault();
    void sendMessage();
  });
  ui.deny.addEventListener('click', () => void submitApproval(false));
  ui.allow.addEventListener('click', () => void submitApproval(true));
  ui.dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    void submitApproval(false);
  });

  closeDrawer(false);
  // 任务和版本均取自服务端，过期的异步响应不能覆盖新会话。
  const boardPane = byId('board-pane');
  let board = {tasks: [], updates: [], version: 0};
  let chosen = null, boardRequest = 0, selected = null, editing = null;
  const labels = {running:'进行中', completed:'已结束', paused:'待恢复', partial:'部分完成',reconsider:'请求重审',
    failed:'中断', blocked:'受阻', interrupted:'中断', unverified:'未核实', unsupported:'缺少能力',
    uncertain:'待核实', needs_input:'待补充', active:'生效中', disabled:'已禁用', candidate:'候选', expired:'已失效'};
  function element(tag, text, parent) {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  }
  function action(parent, title, fn) {
    const el = element('button', title, parent);
    el.type = 'button';
    el.addEventListener('click', fn);
    return el;
  }
  function drawBoard() {
    const summary = byId('board-summary'), list = byId('task-list');
    list.replaceChildren();
    summary.replaceChildren();
    selected = board.tasks.find(t => t.id === chosen) || board.tasks[board.tasks.length-1];
    byId('board-version').textContent = 'v'+ (selected?.version || 0);
    byId('correct').hidden = !selected;
    if (!selected) {
      summary.textContent = '发出第一条消息后，在这里核对目标与执行计划。';
      element('p','暂无任务',list);
      return;
    }
    element('small','用户目标 · '+labels[selected.status],summary);
    element('p', selected.goal, summary);
    for (const p of selected.plan) {
      element('small','计划 v'+p.version+' · '+(labels[p.status] || p.status),summary);
      element('p',p.objective,summary);
      if (p.rationale) element('p','选择依据 · '+p.rationale,summary);
      if (p.depends_on) element('small','依赖历史轮次 · '+p.depends_on,summary);
      if (p.constraints) element('p','约束 · '+p.constraints,summary);
      if (p.execution) {
        for (const line of executionLines(p.execution)) element('p',line,summary);
      } else if (p.acceptance) element('p','验收 · '+p.acceptance,summary);
      if (p.stop_reason && p.execution?.issue !== p.stop_reason) element('p','停止原因 · '+p.stop_reason,summary);
      if (p.summary) element('p','执行报告 · '+p.summary,summary);
      if(p.turn && p.node && !state.stream && !state.watching) {
        action(summary,'接续分支 '+(p.peer||'')+' · 第 '+p.turn+' 轮',()=>{
          ui.input.value='继续分支 #'+p.node+' '+ui.input.value;
          ui.input.dispatchEvent(new Event('input'));
          document.body.classList.remove('board-open');
          ui.input.focus();
        });
      }
    }
    for (const file of selected.receipts) {
      const base = file.root === 'project' ? '项目目录 / ' : '工作区 / ';
      const size = file.kind === 'file' ? ' · '+file.bytes+' B' : '';
      const verified = file.verified ? ' · '+file.rows+' 行 × '+file.columns+' 列 · 已逐行核对' : '';
      element('p','✓ '+base+file.path+size+verified,summary);
    }
    if (selected.messages?.length) {
      const letters=element('details','',summary);
      element('summary','分支通信 · '+selected.messages.length,letters);
      for(const m of selected.messages) {
        element('small',m.kind==='verdict'?'重审结果':m.kind==='alert'?'分支 '+m.sender+' 请求重审':
          '分支 '+m.sender+' → '+(m.to==='all'?'全体同伴':m.to),letters);
        element('p',m.body,letters);
      }
    }
    const updates = board.updates.filter(u=>u.task===selected.id);
    for (const u of updates) {
      element('small','v'+u.version+' · '+(u.applied?'已送达':'待处理'),summary);
      element('p',u.text,summary);
    }
    if (!state.stream && !state.watching && (selected.status!=='completed' || updates.some(u=>!u.applied))) {
      action(summary,'继续此任务',()=>{
        ui.input.value = '继续任务 #'+selected.id+' '+ui.input.value;
        ui.input.dispatchEvent(new Event('input'));
        document.body.classList.remove('board-open');
        ui.input.focus();
      });
    }
    for (const t of [...board.tasks].reverse()) {
      const pending = board.updates.some(u=>u.task===t.id && !u.applied);
      const button = action(list,t.goal,()=>{chosen=t.id;drawBoard();boardPane.scrollTop=0;});
      button.setAttribute('aria-pressed',String(t.id===selected.id));
      element('small',(labels[t.status]||t.status)+' · '+t.id.slice(0,6)+(pending?' · 有补充':''),button);
    }
  }
  async function refreshBoard() {
    const id = currentId(), ticket = ++boardRequest;
    const data = id ? await request(sessionPath(id)+'/board') : {tasks:[],updates:[],version:0};
    if (ticket!==boardRequest || id!==currentId()) return;
    board = data;
    drawBoard();
  }
  function reloadBoard() {
    void refreshBoard().catch(error=>setText(ui.error,messageFor(error,'读取任务板失败。')));
  }
  byId('board-toggle').onclick = ()=>{
    document.body.classList.remove('board-hidden');
    document.body.classList.add('board-open');
    reloadBoard();
  };
  byId('board-close').onclick = ()=>{
    document.body.classList.remove('board-open');
    document.body.classList.add('board-hidden');
  };
  function adjustKind(text) {
    return /停止任务|马上停|暂停执行|撤回授权|(?:不要|禁止|别再|停止)(?:再|继续)?(?:写入|修改|删除|操作|执行)/.test(text)?'adjust':'note';
  }
  async function submitUpdate(kind, modal=false) {
    const box = modal ? byId('correct-text') : ui.input;
    const text = box.value.trim();
    const errorBox = modal ? byId('correct-error') : ui.error;
    if (!text || text.length>2000) return setText(errorBox,'补充要求应为 1 至 2000 字。');
    const id=currentId();
    try {
      if (!modal) await refreshBoard();
      const target = modal ? editing : {task:board.tasks[board.tasks.length-1]?.id,version:board.version};
      if (!target?.task || id!==currentId() || (!modal && !currentRun)) throw new Error('任务已结束，请重新发送。');
      const json = {...target,text,kind:kind==='adjust'?kind:adjustKind(text)};
      if (!modal) json.run=currentRun;
      await request(sessionPath(id)+'/board',{json});
      if (id!==currentId()) return;
      if (modal) byId('correct-dialog').close();
      else if (box.value.trim()===text) {
        box.value='';
        box.dispatchEvent(new Event('input'));
      }
      setText(errorBox,'');
      ui.status.textContent=json.kind==='adjust'?'已保存指正，等待暂停':'补充已入队，请在任务板查看状态';
      reloadBoard();
    } catch(error) {
      setText(errorBox,messageFor(error,'补充未提交，请刷新后重试。'));
      reloadBoard();
    }
  }
  byId('correct').onclick=()=>{
    editing={task:selected.id,version:board.version};
    byId('correct-goal').textContent=selected.goal;
    byId('correct-text').value='';
    byId('correct-error').textContent='';
    byId('correct-pause').hidden=selected.status!=='running';
    byId('correct-dialog').showModal();
  };
  byId('correct-close').onclick=()=>byId('correct-dialog').close();
  byId('correct-send').onclick=()=>submitUpdate('note',true);
  byId('correct-pause').onclick=()=>submitUpdate('adjust',true);
  byId('adjust').onclick=()=>submitUpdate('adjust');

  // 经验只作为文本展示，用户编辑、禁用和删除都通过会话授权接口提交。
  let flows=[];
  let role='decision', libraryRows=[];
  function displayLibrary() {
    byId('teach').hidden=role==='workflow';
    const list=byId('library-items');
    list.replaceChildren();
    for (const tab of byId('library-tabs').children) tab.setAttribute('aria-pressed',String(tab.dataset.role===role));
    if(role==='workflow') {
      element('p','仅在同一工作区、相同要求下复用。确认后重新读取文件，不复用旧结果。',list);
      if(!flows.length) element('p','暂无多步只读候选。',list);
      for(const flow of flows) {
        const card=element('article','',list);
        const approved=flow.status==='approved';
        element('strong',({approved:'已确认',disabled:'已停用',candidate:'候选',expired:'已过期'})[flow.status]+' · '+flow.count+' 次',card);
        for(const step of flow.steps) element('p','读取 '+step.path+' · 从第 '+(step.start_line||1)+' 行开始，共 '+(step.line_count||40)+' 行',card);
        for(const yes of [true,false]) action(card,yes?'确认复用':'停用',async()=>{
          try {
            flows=(await request(sessionPath(currentId())+'/workflows',{json:{id:flow.id,approved:yes}})).items;
            displayLibrary();
          } catch(e) {byId('library-error').textContent=messageFor(e,'无法更新流程');}
        }).disabled=(yes&&approved)||(!yes&&flow.status==='disabled');
      }
      return;
    }
    for (const row of libraryRows.filter(item=>item.role===role)) {
      const card=element('article','',list);
      element('strong',row.title+' · '+labels[row.status],card);
      element('p',row.lesson,card);
      element('small','成功 '+row.success+'  /  失败 '+row.failure+' · '+new Date(row.updated*1000).toLocaleDateString(),card);
      const refs=element('details','',card);
      element('summary','查看来源',refs);
      for(const source of row.sources) element('p','会话 '+source.session+' · '+source.task+' · '+(source.ok?'成功':'未通过'),refs);
      for (const [op,label] of [['up','👍 赞同'],['down','👎 不适用'],['edit','编辑'],['disable','禁用'],['delete','删除']]) {
        action(card,label,()=>{
          const data={id:row.id,action:op};
          if (op==='edit') {
            data.text=window.prompt('编辑并确认经验，最多 240 字',row.lesson);
            if (!data.text) return;
          }
          if (op==='delete' && !window.confirm('删除这条经验和它的统计？')) return;
          void library(data);
        });
      }
    }
    if (!list.children.length) element('p',currentId()?'还没有这类经验。执行任务后，候选经验会出现在这里。':'先打开一个会话，查看该工作区积累的经验。',list);
  }
  async function library(json) {
    byId('library-error').textContent='';
    const id=currentId();
    try {
      const result=id?await request(sessionPath(id)+'/experience',{json}):{items:[]};
      if (currentId()!==id) return;
      flows=id?(await request(sessionPath(id)+'/workflows')).items:[];
      if(currentId()!==id) return;
      libraryRows=result.items;
      if(json?.action==='teach') byId('teach').reset();
      displayLibrary();
    } catch(error) {byId('library-error').textContent=messageFor(error,'无法更新经验。');}
  }
  byId('teach').onsubmit=e=>{
    e.preventDefault();
    const fields=e.currentTarget.elements;
    if(role!=='workflow') void library({action:'teach',role,scene:fields.scene.value,text:fields.lesson.value});
  };
  byId('library-open').onclick=()=>{
    closeDrawer(false);
    libraryRows=[];
    flows=[];
    displayLibrary();
    byId('library').showModal();
    void library();
  };
  byId('library-close').onclick=()=>byId('library').close();
  for (const tab of byId('library-tabs').children) tab.onclick=()=>{role=tab.dataset.role;displayLibrary();};

  // 仅电脑管理共享入口，配对后的设备共用同一套对话和审批接口。
  const onComputer = location.hostname==='127.0.0.1';
  const shareDialog = byId('phone');
  let pairingBusy=false, pairingVersion=0;
  async function pairing(json) {
    // 用户操作可以抢先于后台刷新，旧响应不能覆盖关闭后的状态。
    if (!onComputer || (pairingBusy && !json)) return;
    const version=++pairingVersion;
    pairingBusy=true;
    if (json) byId('phone-start').disabled=byId('phone-stop').disabled=true;
    try {
      const {addresses,sharing} = await request('/api/sharing',{json});
      if (version!==pairingVersion) return;
      byId('phone-badge').textContent=sharing?(sharing.paired?'已配对':'已开启'):'↗';
      byId('phone-setup').hidden=!!sharing;
      byId('phone-info').hidden=!sharing;
      byId('phone-error').textContent='';
      if (!sharing) {
        const select=byId('phone-address'), previous=select.value;
        select.replaceChildren();
        for (const address of addresses) select.add(new Option(address,address));
        if(addresses.includes(previous)) select.value=previous;
        byId('phone-start').disabled=!addresses.length;
        if (!addresses.length) byId('phone-error').textContent='没有检测到局域网 IPv4 地址，请连接 Wi-Fi 或有线网络。';
      } else {
        byId('phone-url').textContent=sharing.url;
        byId('phone-fingerprint').textContent=sharing.fingerprint;
        const expired=sharing.locked||!sharing.seconds;
        byId('phone-code').textContent=expired?'已失效':sharing.paired?'已连接':sharing.pin;
        byId('phone-expiry').textContent=expired?'请关闭共享后重新开启。':sharing.paired?
          '登录有效期还剩约 '+Math.ceil(sharing.seconds/60)+' 分钟。':'一次性配对码还剩 '+sharing.seconds+' 秒。';
      }
    } catch(error) {
      if (version===pairingVersion) byId('phone-error').textContent=messageFor(error,'无法更新共享状态。');
    } finally {
      if (version===pairingVersion) {
        pairingBusy=false;
        byId('phone-stop').disabled=false;
        byId('phone-start').disabled=!byId('phone-address').options.length;
      }
    }
  }
  byId('phone-open').hidden=!onComputer;
  byId('phone-open').onclick=()=>{shareDialog.showModal();void pairing();};
  byId('phone-start').onclick=()=>pairing({action:'start',address:byId('phone-address').value});
  byId('phone-stop').onclick=()=>pairing({action:'stop'});
  byId('phone-close').onclick=()=>shareDialog.close();
  if (onComputer) void pairing();

  // 另一个页面可以中途加入，不重复提交原始消息。任务结束后从正式存档替换临时显示。
  let nextLimits={}, transition=false, readerHandle=null, lastJobs={tasks:[],recent:[]};
  byId('budget-open').onclick=()=>byId('budget').showModal();
  byId('budget-close').onclick=()=>byId('budget').close();
  function clearLimits() {
    nextLimits={};
    byId('budget-open').textContent='任务预算';
  }
  byId('limits').onreset=clearLimits;
  byId('limits').onsubmit=event=>{
    event.preventDefault();
    clearLimits();
    for(const [k,v] of new FormData(event.target)) if(v) nextLimits[k]=Number(v);
    if(Object.keys(nextLimits).length) byId('budget-open').textContent='已设预算';
    byId('budget').close();
  };
  byId('background-send').onclick=async()=>{
    if (state.stream && readerHandle) {
      transition=true;
      await readerHandle.cancel().catch(()=>{});
      return;
    }
    const text=ui.input.value.trim();
    if(!canChat() || !text) return;
    const from=currentId();
    state.busy=true;
    syncControls();
    try {
      if(!from) await createSession();
      await request(sessionPath(currentId())+'/chat',{json:{text,limits:nextLimits,background:true}});
      byId('limits').reset();
      drafts.delete(from);
      ui.input.value='';
      fitInput();
      renderHeading();
      ui.status.textContent='已交给后台，可切换会话。';
    } catch(e) {setText(ui.error,messageFor(e,'无法提交任务。'));}
    finally {state.busy=false;syncControls();void syncLive();}
  };
  function drawJobs(data) {
    lastJobs=data;
    const tasks=data.tasks||[];
    byId('running-count').textContent=tasks.length;
    if(!byId('tasks').open) return;
    const list=byId('active-jobs');
    list.replaceChildren();
    if(!tasks.length) element('p','暂无运行中的任务',list);
    for(const item of [...tasks,...(data.recent||[]).slice().reverse()]) {
      if(!item.activity && (tasks.some(t=>t.session===item.session)||!state.sessions.some(s=>s.id===item.session))) continue;
      const line=item.activity?(item.waiting?'等待审批':item.activity)+' · '+item.elapsed+' 秒\n'+item.question:
        (item.error?'已中断 · '+item.error:'已结束');
      const button=action(list,'会话 '+item.session+' · '+line,()=>{
        if(state.stream) {ui.status.textContent='请先将当前任务转到后台';byId('tasks').close();return;}
        byId('tasks').close();
        void navigateTo(item.session);
      });
      if(!item.activity) button.className='idle';
    }
  }
  byId('tasks-close').onclick=()=>byId('tasks').close();
  byId('tasks-open').onclick=async()=>{
    closeDrawer(false);
    byId('tasks').showModal();
    drawJobs(lastJobs);
    const list=byId('event-list');
    list.replaceChildren();
    try {
      drawJobs(await request('/api/live'));
      if(currentId()) {
        const data=await request(sessionPath(currentId())+'/events');
        const names={dispatch:'派遣',report:'子任务返回',prepare:'准备归档',commit:'提交',start:'启动',update:'用户指正',paused:'暂停',failed:'失败',interrupted:'中断',import:'导入'};
        for(const e of data.events) element('div',new Date(e.at*1000).toLocaleTimeString()+' · '+(names[e.kind]||e.kind)+' · v'+e.version+' · '+e.run.slice(0,6),list);
      }
    } catch(e) {element('p',messageFor(e,'无法读取任务'),list);}
  };
  let watched=null, liveRevision=-1, polling=false, liveSession=null;
  byId('live-open').onclick=()=>{if(liveSession) void navigateTo(liveSession);};
  async function syncLive() {
    if (polling || document.hidden || state.busy || state.stream || state.deletion || state.dialog) return;
    polling=true;
    const id=currentId();
    try {
      const data=await request(id?sessionPath(id)+'/live':'/api/live');
      if (id!==currentId() || state.stream || state.busy || state.dialog || state.deletion) return;
      drawJobs(data);
      const changed=liveRevision!==data.revision;
      liveRevision=data.revision;
      liveSession=data.session;
      byId('live-banner').hidden=!data.running;
      byId('live-open').hidden=id===data.session;
      if (data.running) {
        byId('live-label').textContent='会话 '+data.session+' · '+(data.approval?'等待审批':data.activity)+' · '+data.elapsed+' 秒';
      }
      if (changed && data.session) void refreshSessions();
      if (watched && data.running && data.session===id && watched.run!==data.run) {
        await navigateTo(id);
        return;
      }
      if (data.running && !id && !onComputer && !ui.input.value) {
        await navigateTo(data.session);
        return;
      }
      if (data.running && data.session===id) {
        if (!watched || watched.run!==data.run) {
          addMessage('user',data.question);
          watched={run:data.run,reply:addMessage('assistant',''),updated:0};
          watched.tree=executionTree(watched.reply.message);
          currentRun=data.run;
          state.watching=true;
          stopTask.disabled=false;
          renderConversation();
          scrollToEnd();
        }
        const follow=isAtEnd();
        if (data.tree?.length>1) data.tree.forEach(watched.tree);
        watched.reply.body.textContent=data.answer||data.activity+'…';
        if (follow) scrollToEnd();
        if (data.context) showContext(data.context);
        if (data.stats) showStats(data.stats);
        if (Date.now()-watched.updated>2500) {watched.updated=Date.now();reloadBoard();}
        if (state.approval && state.approval.id!==data.approval?.id) closeApproval();
        if (data.approval && !state.approval) showApproval(data.approval);
        syncControls();
      } else if (watched || (changed && data.session===id && !data.running)) {
        watched=null;
        state.watching=false;
        currentRun=null;
        stopTask.hidden=true;
        closeApproval();
        syncControls();
        if (id) await navigateTo(id);
        if (data.error && id===data.session) setText(ui.error,data.error);
      }
    } catch(error) {
      if (state.watching || !onComputer) {
        byId('live-banner').hidden=false;
        byId('live-open').hidden=true;
        byId('live-label').textContent='连接已断开，正在重试。登录过期时请刷新网页。';
      }
    } finally {polling=false;}
  }
  setInterval(()=>{
    if (shareDialog.open && !byId('phone-info').hidden) void pairing();
    void syncLive();
  },1500);
  document.addEventListener('visibilitychange',()=>void syncLive());

  window.mountKnowledge({currentId,sessionPath,request,closeDrawer,messageFor});
  void loadSessions().then(syncLive);
})();
