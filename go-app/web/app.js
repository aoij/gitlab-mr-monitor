(() => {
  const state = {
    view: 'overview',
    snapshot: null,
    selectedTaskName: '',
    logTabIndex: 0,
    logTabs: [],
    exceptionPath: '',
    arDetail: null,
    arSelectedIid: 0,
    arCheckedIids: new Set(),
    arReportPath: '',
    arReportRaw: '',
    histReports: [],
    histSelectedPath: '',
    commentIid: 0,
    commentWebUrl: '',
    comments: [],
    commentChecked: new Set(),
    arPollTimer: null,
    mainTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function escHtml(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function showToast(msg, type = 'info') {
    const stack = $('toastStack');
    const el = document.createElement('div');
    el.className = 'toast' + (type === 'ok' ? ' toast-ok' : type === 'err' ? ' toast-err' : '');
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  let backendDisconnected = false;

  function markDisconnected() {
    backendDisconnected = true;
    const b = $('disconnectedBanner');
    if (b) b.style.display = 'flex';
  }

  function clearDisconnected() {
    backendDisconnected = false;
    const b = $('disconnectedBanner');
    if (b) b.style.display = 'none';
  }

  async function api(url, opts = {}) {
    let res;
    try {
      res = await fetch(url, {
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
        ...opts,
      });
    } catch {
      markDisconnected();
      throw new Error('监控后台连接已断开（可能已重启或退出），请关闭此窗口并从托盘重新打开');
    }
    clearDisconnected();
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || data.message || `请求失败 (${res.status})`);
    }
    return data;
  }

  // 轻量防 XSS 的 Markdown 渲染器（带风险严重度徽章高亮）
  function renderMarkdown(md, metaRows = []) {
    let html = '';
    if (metaRows.length > 0) {
      html += '<div class="md-meta">' + metaRows.map(([k, v, cls]) =>
        `<div class="md-meta-row"><span class="md-meta-key">${escHtml(k)}</span><span class="${cls || ''}">${escHtml(v)}</span></div>`
      ).join('') + '</div>';
    }
    const lines = String(md || '').replace(/\r\n?/g, '\n').split('\n');
    let inCode = false;
    let inList = false;
    const out = [];
    const inline = (txt) => {
      let s = escHtml(txt);
      s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
      s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
      s = s.replace(/\[(严重|高)\]/g, '<span class="sev-high">[$1]</span>');
      s = s.replace(/\[(中|待确认)\]/g, '<span class="sev-med">[$1]</span>');
      s = s.replace(/\[(低)\]/g, '<span class="sev-low">[$1]</span>');
      return s;
    };
    const closeList = () => { if (inList) { out.push('</ul>'); inList = false; } };

    for (const line of lines) {
      if (line.trim().startsWith('```')) {
        closeList();
        if (!inCode) { out.push('<pre><code>'); inCode = true; }
        else { out.push('</code></pre>'); inCode = false; }
        continue;
      }
      if (inCode) { out.push(escHtml(line) + '\n'); continue; }
      const t = line.trim();
      if (!t) { closeList(); continue; }
      const hm = t.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        closeList();
        const lv = hm[1].length;
        out.push(`<h${lv}>${inline(hm[2])}</h${lv}>`);
        continue;
      }
      const lm = t.match(/^[-*]\s+(.+)$/);
      if (lm) {
        if (!inList) { out.push('<ul>'); inList = true; }
        out.push(`<li>${inline(lm[1])}</li>`);
        continue;
      }
      closeList();
      out.push(`<p>${inline(t)}</p>`);
    }
    closeList();
    if (inCode) out.push('</code></pre>');
    return html + out.join('');
  }

  function statusBadge(status) {
    const map = { '正常': 'badge-ok', '注意': 'badge-warn', '异常': 'badge-err' };
    return `<span class="badge ${map[status] || 'badge-muted'}">${escHtml(status || '-')}</span>`;
  }

  function outcomeClass(out) {
    if (/需要修复/.test(out)) return 'badge-err';
    if (/通过|建议合并|批准/.test(out)) return 'badge-ok';
    if (/超时|未完成|阻塞|兜底/.test(out)) return 'badge-warn';
    return 'badge-muted';
  }

  function switchView(view) {
    if (view === 'plan') {
      switchView('overview');
      openScheduleModal();
      return;
    }
    const valid = ['overview', 'autoreview', 'history', 'exceptions', 'logs'];
    if (!valid.includes(view)) view = 'overview';
    state.view = view;
    location.hash = '#' + view;

    document.querySelectorAll('#mainNav .seg-tab').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-' + view));
    // 仅在“任务总览”展示顶部 KPI 卡片，切到自动审查/历史报告/日志页时释放约 100px 纵向阅读空间
    const kpiGrid = document.querySelector('.kpi-grid');
    if (kpiGrid) kpiGrid.style.display = (view === 'overview') ? 'grid' : 'none';

    if (view === 'overview') loadOverview(false);
    else if (view === 'autoreview') {
      loadAutoReviewDetail(false).then(() => {
        if (!state._didRemoteSync) {
          state._didRemoteSync = true;
          triggerRemoteFilterRefresh(true);
        }
      });
    } else if (view === 'history') loadHistoryReports();
    else if (view === 'exceptions') loadExceptions();
    else if (view === 'logs') loadLogs();
  }

  // ==================== 1. 任务总览 ====================
  async function loadOverview(force = false) {
    const btn = $('btnRefresh');
    if (force) { btn.disabled = true; btn.textContent = '刷新中...'; }
    try {
      const snap = await api(`/api/snapshot?force=${force ? 1 : 0}`);
      state.snapshot = snap;
      renderOverview(snap);
    } catch (e) {
      showToast('刷新监控快照失败：' + e.message, 'err');
    } finally {
      btn.disabled = false; btn.textContent = '立即刷新';
    }
  }

  function renderOverview(snap) {
    const overall = snap.overall || '正常';
    const badge = $('overallBadge');
    badge.className = 'status-pill ' + (overall === '正常' ? 'status-ok' : overall === '注意' ? 'status-warn' : 'status-err');
    $('overallText').textContent = `总体状态：${overall}`;
    $('lastRefreshLabel').textContent = `最后刷新：${snap.refreshed_at || '-'}`;

    const tasks = snap.tasks || [];
    const ok = tasks.filter((t) => t.status === '正常').length;
    const warn = tasks.filter((t) => t.status === '注意').length;
    const err = tasks.filter((t) => t.status === '异常').length;

    $('kpiTasks').textContent = String(tasks.length);
    const hEl = $('kpiHealthy');
    hEl.textContent = err > 0 ? `${ok} 正常 / ${err} 异常` : warn > 0 ? `${ok} 正常 / ${warn} 注意` : `${ok} 正常`;
    hEl.style.color = err > 0 ? 'var(--danger)' : warn > 0 ? 'var(--warning)' : 'var(--success)';

    const pEl = $('kpiPending');
    pEl.textContent = String(snap.auto_review_pending_count ?? 0);
    pEl.style.color = (snap.auto_review_pending_count > 0) ? 'var(--warning)' : 'var(--text)';
    $('kpiReports').textContent = String(snap.auto_review_report_count ?? 0);

    // 提测通知人下拉框与禅道自动流转开关
    const sel = $('recipientSelect');
    if (document.activeElement !== sel && Array.isArray(snap.recipient_options)) {
      sel.innerHTML = snap.recipient_options.map((r) => `<option value="${escHtml(r.name)}">${escHtml(r.name)}</option>`).join('');
      if (snap.notification_settings?.recipient_name) sel.value = snap.notification_settings.recipient_name;
    }
    const ztChk = $('autoZentaoCheck');
    if (ztChk && snap.notification_settings && typeof snap.notification_settings.auto_transition_zentao === 'boolean') {
      ztChk.checked = snap.notification_settings.auto_transition_zentao;
    }

    // 任务表
    const tbody = $('taskTbody');
    tbody.innerHTML = tasks.map((t, idx) => {
      let rc = t.result_code || '-';
      let rcCls = '';
      if (rc === '267009') { rc = '运行中'; rcCls = 'style="color:var(--primary);font-weight:700"'; }
      else if (rc === '2147946720') { rc = '已跳过'; rcCls = 'style="color:var(--warning)"'; }
      const isDisabled = /Disabled|PAUSED/i.test(t.task_state || '');
      const selCls = state.selectedTaskName === t.task_name ? 'selected' : '';
      return `<tr class="${selCls}" data-task="${escHtml(t.task_name)}" data-idx="${idx}">
        <td class="cell-bold">${escHtml(t.name)}</td>
        <td style="text-align:center">${statusBadge(t.status)}</td>
        <td style="text-align:center">${escHtml(t.interval)}</td>
        <td style="text-align:center">${escHtml(t.last_run)}</td>
        <td style="text-align:center">${escHtml(t.next_run)}</td>
        <td style="text-align:center" ${rcCls}>${escHtml(rc)}</td>
        <td title="${escHtml(t.message)}">${escHtml(t.message)}</td>
        <td class="td-actions" style="text-align:right">
          <span class="cell-actions">
            <button class="btn btn-xs" data-act="run" data-task="${escHtml(t.task_name)}">执行</button>
            <button class="btn btn-xs" data-act="toggle" data-task="${escHtml(t.task_name)}">${isDisabled ? '启用' : '禁用'}</button>
            <button class="btn btn-xs btn-subtle" data-act="dir" data-dir="${escHtml(t.runtime_dir)}">目录</button>
          </span>
        </td>
      </tr>`;
    }).join('');

    // 扫描项目表
    const projects = snap.projects || [];
    $('projectTbody').innerHTML = projects.map((p) => `<tr>
      <td class="cell-bold">${escHtml(p.project)}</td>
      <td style="text-align:center">${escHtml(p.last_scan)}</td>
      <td style="text-align:center">${escHtml(p.watched)}</td>
      <td style="text-align:center">${escHtml(p.notified)}</td>
    </tr>`).join('');

    updateTaskDetailStrip();
  }

  function updateTaskDetailStrip() {
    const tasks = state.snapshot?.tasks || [];
    const cur = tasks.find((t) => t.task_name === state.selectedTaskName);
    $('taskDetailStrip').textContent = cur
      ? `[${cur.name} · ${cur.status}]  ${cur.message}`
      : '提示：单击任务行查看完整说明；双击进入对应日志或自动审查控制台。';
  }

  // ==================== 2. 自动审查控制台 ====================
  async function loadAutoReviewDetail(quiet = false) {
    try {
      const detail = await api('/api/autoreview/detail');
      state.arDetail = detail;
      renderAutoReview(detail);
    } catch (e) {
      if (!quiet) showToast('加载自动审查状态失败：' + e.message, 'err');
    }
  }

  function renderAutoReview(d) {
    const h = d.health || {};
    const card = $('arStatusCard');
    card.className = 'ar-status-card ' + (h.status === '正常' ? 'st-ok' : h.status === '注意' ? 'st-warn' : 'st-err');
    $('arStatusMain').textContent = `● ${h.status || '未知'} · ${h.message || ''}`;
    const subParts = [`最近执行：${h.last_run || '-'}`, `下次巡检：${h.next_run || '-'}`].concat(d.live_lines || []);
    $('arStatusSub').textContent = subParts.join('    |    ');

    $('btnArStop').disabled = !h.is_run_active;
    $('btnArToggleSched').textContent = h.schedule_paused ? '恢复巡检' : '暂停巡检';

    // 实时审查可视化进度条
    const lp = d.live_progress || {};
    const progWrap = $('arProgressWrap');
    if (lp.active) {
      progWrap.style.display = 'flex';
      const pct = lp.tool_budget > 0 ? Math.max(6, lp.percent || 0) : 35;
      $('arProgressFill').style.width = `${pct}%`;
      const parts = [];
      if (lp.elapsed_text) parts.push(`已耗时 ${lp.elapsed_text}`);
      if (lp.tool_calls > 0) parts.push(lp.tool_budget > 0 ? `工具调用 ${lp.tool_calls}/${lp.tool_budget}（${lp.percent}%）` : `工具调用 ${lp.tool_calls} 次`);
      if (lp.current_action) parts.push(lp.current_action);
      else if (lp.stage) parts.push(lp.stage);
      $('arProgressMeta').textContent = parts.join('  ·  ');
    } else {
      progWrap.style.display = 'none';
    }

    const refBtn = $('btnArRefreshRemote');
    refBtn.disabled = !!d.filter_refreshing;
    refBtn.textContent = d.filter_refreshing ? '同步中...' : '刷新列表';

    // 模型下拉初始化（避免用户正编辑时覆盖）
    const mSel = $('arModelSelect');
    const eSel = $('arEffortSelect');
    if (mSel.options.length === 0 && Array.isArray(d.model_order)) {
      mSel.innerHTML = d.model_order.map((m) => `<option value="${escHtml(m)}">${escHtml(m)}</option>`).join('');
      const chosenModel = d.settings?.follow_codex_config ? d.follow_label : d.settings?.model;
      mSel.value = chosenModel;
      syncEffortDropdown(chosenModel, d.settings?.reasoning_effort);
    }

    $('arOverviewPre').textContent = d.progress_text || '尚无运行概况。';
    renderPendingTable();
  }

  function syncEffortDropdown(modelVal, targetEffort) {
    const d = state.arDetail;
    if (!d) return;
    const eSel = $('arEffortSelect');
    if (modelVal === d.follow_label) {
      const eff = d.runtime?.effort || targetEffort || 'high';
      eSel.innerHTML = `<option value="${escHtml(eff)}">${escHtml(eff)}</option>`;
      eSel.value = eff;
      eSel.disabled = true;
    } else {
      eSel.disabled = false;
      const list = d.efforts_by_model?.[modelVal] || ['low', 'medium', 'high', 'xhigh'];
      eSel.innerHTML = list.map((ef) => `<option value="${escHtml(ef)}">${escHtml(ef)}</option>`).join('');
      eSel.value = list.includes(targetEffort) ? targetEffort : (list.includes('xhigh') ? 'xhigh' : list[0]);
    }
  }

  function renderPendingTable() {
    const all = state.arDetail?.pending || [];
    const kw = $('arSearch').value.trim().toLowerCase();
    const onlyAtt = $('arOnlyAttention').checked;
    const filtered = all.filter((it) => {
      if (onlyAtt && !it.needs_attention) return false;
      if (kw) {
        const hay = `!${it.iid} ${it.title} ${it.author} ${it.branch} ${it.current_state}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
    $('arQueueCount').textContent = `共 ${filtered.length} / ${all.length} 条`;

    if (!filtered.some((x) => x.iid === state.arSelectedIid)) {
      state.arSelectedIid = filtered[0]?.iid || 0;
    }

    $('arPendingTbody').innerHTML = filtered.map((it) => {
      const stCls = it.is_reviewing ? 'badge-info'
        : it.current_state === '已审核通过' ? 'badge-ok'
        : /待审核|待重新审核|可手动重审|旧 head|待复查/.test(it.current_state) ? 'badge-warn' : 'badge-muted';
      const checked = state.arCheckedIids.has(it.iid) && it.reviewable ? 'checked' : '';
      const selCls = it.iid === state.arSelectedIid ? 'selected' : '';
      return `<tr class="${selCls}" data-iid="${it.iid}">
        <td style="text-align:center"><input type="checkbox" class="ar-chk" data-iid="${it.iid}" ${checked} ${it.reviewable ? '' : 'disabled'} /></td>
        <td class="cell-bold">!${it.iid}</td>
        <td title="${escHtml(it.title)}">${escHtml(it.title)}</td>
        <td>${escHtml(it.author)}</td>
        <td title="${escHtml(it.branch)}">${escHtml(it.branch)}</td>
        <td title="${escHtml(it.current_state)}"><span class="badge ${stCls}">${escHtml(it.current_state)}</span></td>
        <td style="text-align:center">${escHtml(it.updated_at)}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:24px">当前筛选条件下暂无待审 MR</td></tr>';

    renderSelectedPendingPreview();
  }

  async function renderSelectedPendingPreview() {
    const item = (state.arDetail?.pending || []).find((x) => x.iid === state.arSelectedIid);
    const openBtn = $('btnArOpenReportFile');
    const copyBtn = $('btnArCopyReport');
    if (!item) {
      state.arReportPath = '';
      state.arReportRaw = '';
      openBtn.style.display = 'none';
      copyBtn.style.display = 'none';
      $('arReportMd').innerHTML = '<p class="muted-label">点击上方任意一条 MR，即可在此即时预览最新代码审查报告。</p>';
      return;
    }
    if (item.report?.report_path) {
      state.arReportPath = item.report.report_path;
      openBtn.style.display = 'inline-flex';
      copyBtn.style.display = 'inline-flex';
      const meta = [
        ['审核结论', item.report.outcome, `badge ${outcomeClass(item.report.outcome)}`],
        ['风险分布', item.report.risk, ''],
        ['目标 PR', `!${item.iid} ${item.title}`, 'cell-bold'],
        ['当前状态', item.current_state, ''],
        ['审查 head', item.reviewed_head_sha || item.head_sha, ''],
      ];
      try {
        const res = await api('/api/autoreview/report-content?path=' + encodeURIComponent(item.report.report_path));
        state.arReportRaw = res.content || '';
        $('arReportMd').innerHTML = renderMarkdown(state.arReportRaw, meta);
      } catch (e) {
        state.arReportRaw = '';
        $('arReportMd').innerHTML = renderMarkdown('报告读取失败：' + e.message, meta);
      }
    } else {
      state.arReportPath = '';
      state.arReportRaw = '';
      openBtn.style.display = 'none';
      copyBtn.style.display = 'none';
      const meta = [
        ['审核结论', '尚未生成审核报告', 'badge badge-muted'],
        ['目标 PR', `!${item.iid} ${item.title}`, 'cell-bold'],
        ['当前状态', item.current_state, ''],
        ['分支', item.branch, ''],
        ['head_sha', item.head_sha || '-', ''],
      ];
      if (item.is_reviewing && state.arDetail?.live_lines?.length) {
        state.arDetail.live_lines.forEach((ln) => meta.push(['实时进度', ln, '']));
      }
      $('arReportMd').innerHTML = renderMarkdown('', meta);
    }
  }

  async function triggerRemoteFilterRefresh(silent = false) {
    try {
      const res = await api('/api/autoreview/refresh', { method: 'POST' });
      if (res.started) {
        $('btnArRefreshRemote').disabled = true;
        $('btnArRefreshRemote').textContent = '同步中...';
        if (!silent) showToast('正在后台同步最新 GitLab MR 列表...');
      }
    } catch (e) {
      if (!silent) showToast('刷新列表失败：' + e.message, 'err');
    }
  }

  // ==================== 3. 历史审核报告 ====================
  async function loadHistoryReports() {
    try {
      const data = await api('/api/autoreview/reports');
      state.histReports = data.reports || [];
      $('histSummary').textContent = `近 30 天共 ${data.total} 份报告 · 通过/批准 ${data.pass} · 需要修复 ${data.fix} · 超时/未完成 ${data.timeout}`;
      renderHistoryTable();
    } catch (e) {
      showToast('加载历史报告失败：' + e.message, 'err');
    }
  }

  function renderHistoryTable() {
    const kw = $('histSearch').value.trim().toLowerCase();
    const outFilter = $('histOutcome').value;
    const filtered = state.histReports.filter((r) => {
      if (kw && !`!${r.iid} ${r.title} ${r.model} ${r.outcome}`.toLowerCase().includes(kw)) return false;
      if (outFilter !== '全部') {
        const o = r.outcome || '';
        const ok = outFilter === '审核通过' ? /通过|建议合并/.test(o)
          : outFilter === '需要修复' ? /需要修复/.test(o)
          : outFilter === '审查超时' ? /超时|未完成/.test(o)
          : outFilter === '已批准' ? /批准/.test(o)
          : !/通过|建议合并|需要修复|超时|未完成|批准/.test(o);
        if (!ok) return false;
      }
      return true;
    });
    $('histCount').textContent = `显示 ${filtered.length} / ${state.histReports.length} 份`;
    if (!filtered.some((r) => r.report_path === state.histSelectedPath)) {
      state.histSelectedPath = filtered[0]?.report_path || '';
    }
    $('histTbody').innerHTML = filtered.map((r) => {
      const sel = r.report_path === state.histSelectedPath ? 'selected' : '';
      return `<tr class="${sel}" data-path="${escHtml(r.report_path)}">
        <td>${escHtml(r.reviewed_at)}</td>
        <td class="cell-bold">!${r.iid}</td>
        <td title="${escHtml(r.title)}">${escHtml(r.title)}</td>
        <td><span class="badge ${outcomeClass(r.outcome)}">${escHtml(r.outcome)}</span></td>
        <td>${escHtml(r.risk)}</td>
        <td title="${escHtml(r.model)}">${escHtml(r.model)}</td>
        <td style="text-align:center">${escHtml(r.reasoning_effort)}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:24px">没有匹配的历史报告</td></tr>';

    renderSelectedHistoryReport();
  }

  async function renderSelectedHistoryReport() {
    const rep = state.histReports.find((r) => r.report_path === state.histSelectedPath);
    if (!rep) {
      $('histReportMd').innerHTML = '<p class="muted-label">没有可展示的历史审核报告。</p>';
      return;
    }
    const meta = [
      ['审核结论', rep.outcome, `badge ${outcomeClass(rep.outcome)}`],
      ['风险分布', rep.risk, ''],
      ['目标 PR', `!${rep.iid} ${rep.title}`, 'cell-bold'],
      ['报告路径', rep.report_path, ''],
    ];
    try {
      const res = await api('/api/autoreview/report-content?path=' + encodeURIComponent(rep.report_path));
      $('histReportMd').innerHTML = renderMarkdown(res.content, meta);
    } catch (e) {
      $('histReportMd').innerHTML = renderMarkdown('报告读取失败：' + e.message, meta);
    }
  }

  // ==================== 4. 异常记录 & 运行日志 ====================
  async function loadExceptions() {
    try {
      const data = await api('/api/exceptions?tail=150');
      state.exceptionPath = data.path || '';
      const pre = $('exceptionPre');
      pre.textContent = data.content || '尚未记录到监控异常。';
      pre.scrollTop = pre.scrollHeight;
    } catch (e) {
      showToast('读取异常记录失败：' + e.message, 'err');
    }
  }

  async function loadLogs() {
    const tail = $('logTailSelect').value || '50';
    try {
      const data = await api(`/api/logs?tail=${tail}`);
      state.logTabs = data.tabs || [];
      renderActiveLogTab();
    } catch (e) {
      showToast('读取运行日志失败：' + e.message, 'err');
    }
  }

  function renderActiveLogTab() {
    document.querySelectorAll('#logSubTabs .sub-tab').forEach((b) =>
      b.classList.toggle('active', Number(b.dataset.log) === state.logTabIndex));
    const cur = state.logTabs[state.logTabIndex];
    const pre = $('logPre');
    pre.textContent = cur ? cur.content : '正在加载...';
    pre.scrollTop = pre.scrollHeight;
  }

  // ==================== 5. 执行计划模态窗 ====================
  async function openScheduleModal() {
    $('scheduleModal').style.display = 'flex';
    $('scheduleTbody').innerHTML = '<tr><td colspan="4" style="text-align:center;padding:20px;color:var(--muted)">正在读取 Windows 计划任务...</td></tr>';
    try {
      const data = await api('/api/schedule');
      $('scheduleTbody').innerHTML = (data.items || []).map((it) => `<tr data-sched="${escHtml(it.scheduled_task_name)}">
        <td style="text-align:center"><input type="checkbox" class="sched-en" ${it.enabled ? 'checked' : ''} /></td>
        <td class="cell-bold">${escHtml(it.display_name)}</td>
        <td><input type="datetime-local" class="input sched-next" style="width:190px" value="${escHtml(it.next_run)}" /></td>
        <td><input type="number" class="input sched-int" style="width:100px" min="1" max="1440" value="${it.interval_minutes}" /></td>
      </tr>`).join('');
    } catch (e) {
      showToast('读取执行计划失败：' + e.message, 'err');
      $('scheduleModal').style.display = 'none';
    }
  }

  // ==================== 6. 评论管理模态窗 ====================
  async function openCommentModal(iid, title, webUrl) {
    state.commentIid = iid;
    state.commentWebUrl = webUrl || `https://gitlab.example.com/group/your-repo/-/merge_requests/${iid}`;
    state.commentChecked.clear();
    $('commentModalTitle').textContent = `评论管理 - !${iid} ${title || ''}`;
    $('commentModalStatus').textContent = '正在异步加载 GitLab 自动审查评论...';
    $('commentTbody').innerHTML = '';
    $('commentPreview').textContent = '加载中...';
    $('commentModal').style.display = 'flex';
    await loadComments();
  }

  async function loadComments() {
    $('commentModalStatus').textContent = '正在异步加载 GitLab 自动审查评论...';
    try {
      const data = await api(`/api/autoreview/comments?iid=${state.commentIid}`);
      state.comments = data.comments || [];
      const unresolved = state.comments.filter((c) => !c.resolved).length;
      const resolved = state.comments.filter((c) => c.resolved).length;
      const suppressed = state.comments.filter((c) => c.suppressed).length;
      $('commentModalStatus').textContent = `共 ${state.comments.length} 条自动审查评论（未解决 ${unresolved} 条 / 已解决 ${resolved} 条 / 本地已忽略 ${suppressed} 条）；勾选后可批量删除或忽略。`;
      renderCommentsTable();
    } catch (e) {
      $('commentModalStatus').textContent = '加载评论失败：' + e.message;
    }
  }

  function visibleComments() {
    const onlyUnresolved = $('cmtOnlyUnresolved').checked;
    return state.comments.filter((c) => !onlyUnresolved || !c.resolved);
  }

  function renderCommentsTable() {
    const list = visibleComments();
    const visibleIds = new Set(list.map((c) => c.note_id));
    for (const id of Array.from(state.commentChecked)) {
      if (!visibleIds.has(id)) state.commentChecked.delete(id);
    }
    const lvMap = { critical: '严重', high: '高', medium: '中', low: '低' };
    $('commentTbody').innerHTML = list.map((c, idx) => {
      const lv = lvMap[c.level] || c.level;
      const lvCls = c.suppressed || c.resolved ? 'badge-muted' : (lv === '严重' || lv === '高' ? 'badge-err' : lv === '中' ? 'badge-warn' : 'badge-info');
      const statusText = c.resolved ? '已解决' : c.suppressed ? '已忽略' : '未解决';
      const chk = state.commentChecked.has(c.note_id) ? 'checked' : '';
      return `<tr data-idx="${idx}" data-note="${c.note_id}" class="${c.suppressed || c.resolved ? 'cell-muted' : ''}">
        <td style="text-align:center"><input type="checkbox" class="cmt-chk" data-note="${c.note_id}" ${chk} /></td>
        <td style="text-align:center"><span class="badge ${lvCls}">${escHtml(lv)}</span></td>
        <td title="${escHtml(c.file)}">${escHtml(c.file)}</td>
        <td style="text-align:center">${escHtml(c.line)}</td>
        <td title="${escHtml(c.title)}">${escHtml(c.title)}</td>
        <td style="text-align:center">${statusText}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:20px">暂无符合条件的评论</td></tr>';

    if (list[0]) renderCommentPreview(list[0]);
    else $('commentPreview').textContent = '当前筛选下没有可展示的自动审查评论。';
  }

  function renderCommentPreview(c) {
    const meta = [
      ['级别', c.level, ''],
      ['文件', `${c.file}:${c.line}`, ''],
      ['标题', c.title, 'cell-bold'],
      ['状态', c.resolved ? '已解决，不再计入待处理评论' : c.suppressed ? '未解决；本地已忽略，后续不重复生成' : '未解决，仍待处理', ''],
    ];
    $('commentPreview').innerHTML = renderMarkdown(c.body_preview || '', meta);
  }

  async function applyCommentAction(suppressOnly) {
    const ids = Array.from(state.commentChecked);
    if (ids.length === 0) { showToast('请先勾选要处理的评论', 'err'); return; }
    if (!suppressOnly && !confirm(`确定从 GitLab 删除选中的 ${ids.length} 条自动审查评论，并在后续审查中忽略同一问题？`)) return;
    $('commentModalStatus').textContent = suppressOnly ? '正在写入忽略台账...' : '正在删除评论并写入忽略台账...';
    try {
      const data = await api('/api/autoreview/comments/action', {
        method: 'POST',
        body: JSON.stringify({ iid: state.commentIid, note_ids: ids, suppress_only: suppressOnly }),
      });
      const okCount = (data.results || []).filter((r) => r.status === 'deleted' || r.status === 'suppressed').length;
      showToast(suppressOnly ? `已忽略 ${okCount} 条评论` : `已删除 ${okCount} 条评论并写入忽略台账`, 'ok');
      state.commentChecked.clear();
      await loadComments();
    } catch (e) {
      showToast('处理评论失败：' + e.message, 'err');
    }
  }

  // ==================== 拖拽分屏（自动记忆高度） ====================
  function bindSplitters() {
    document.querySelectorAll('.split-handle').forEach((handle) => {
      const topEl = handle.previousElementSibling;
      const key = 'mr_mon_split_' + (handle.dataset.split || 'default');
      const savedH = Number(localStorage.getItem(key));
      if (savedH >= 110 && savedH <= 540) topEl.style.height = savedH + 'px';

      handle.addEventListener('mousedown', (ev) => {
        ev.preventDefault();
        const startY = ev.clientY;
        const startH = topEl.getBoundingClientRect().height;
        let lastH = startH;
        const onMove = (e) => {
          lastH = Math.max(110, Math.min(540, Math.round(startH + (e.clientY - startY))));
          topEl.style.height = lastH + 'px';
        };
        const onUp = () => {
          localStorage.setItem(key, String(lastH));
          window.removeEventListener('mousemove', onMove);
          window.removeEventListener('mouseup', onUp);
        };
        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
      });
    });
  }

  function hideContextMenu() {
    const m = $('mrContextMenu');
    if (m) m.style.display = 'none';
  }

  function showMrContextMenu(x, y, item) {
    const menu = $('mrContextMenu');
    menu.querySelector('[data-ctx="audit"]').disabled = !item.reviewable;
    menu.querySelector('[data-ctx="openReport"]').disabled = !(item.report && item.report.report_path);
    menu.style.display = 'flex';
    const mw = menu.offsetWidth || 186;
    const mh = menu.offsetHeight || 170;
    const left = Math.min(x, window.innerWidth - mw - 8);
    const top = Math.min(y, window.innerHeight - mh - 8);
    menu.style.left = Math.max(6, left) + 'px';
    menu.style.top = Math.max(6, top) + 'px';
  }

  // ==================== SSE 实时事件 ====================
  function connectSSE() {
    const es = new EventSource('/api/events');
    let probeTimer = null;
    es.onopen = () => {
      if (probeTimer) { clearTimeout(probeTimer); probeTimer = null; }
      clearDisconnected();
    };
    es.onerror = () => {
      if (probeTimer) return;
      probeTimer = setTimeout(async () => {
        probeTimer = null;
        try {
          const r = await fetch('/api/snapshot?light=1', { credentials: 'same-origin' });
          if (r.ok) { clearDisconnected(); return; }
        } catch {}
        markDisconnected();
        try { es.close(); } catch {}
      }, 2500);
    };
    es.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === 'shutdown') {
          markDisconnected();
          try { es.close(); } catch {}
          window.close();
          return;
        }
        if (msg.type === 'navigate' && msg.view) switchView(msg.view);
        else if (msg.type === 'refresh') {
          if (state.view === 'overview') loadOverview(false);
          else if (state.view === 'autoreview') loadAutoReviewDetail(true);
        } else if (msg.type === 'autoreview_updated') {
          if (state.view === 'autoreview') loadAutoReviewDetail(true);
          else if (state.view === 'overview') loadOverview(false);
        } else if (msg.type === 'filter_refreshed') {
          if (!msg.ok && msg.error) showToast('GitLab 列表同步失败（暂用上次快照）', 'err');
          if (state.view === 'autoreview') loadAutoReviewDetail(true);
          if (state.view === 'overview') loadOverview(false);
        }
      } catch {}
    };
  }

  // ==================== 事件绑定 ====================
  function initEvents() {
    bindSplitters();

    document.querySelectorAll('#mainNav .seg-tab').forEach((b) =>
      b.addEventListener('click', () => switchView(b.dataset.view)));
    document.querySelectorAll('.kpi-card').forEach((c) =>
      c.addEventListener('click', () => switchView(c.dataset.nav)));

    $('btnRefresh').addEventListener('click', () => {
      if (state.view === 'overview') loadOverview(true);
      else if (state.view === 'autoreview') triggerRemoteFilterRefresh(false);
      else if (state.view === 'history') loadHistoryReports();
      else if (state.view === 'exceptions') loadExceptions();
      else if (state.view === 'logs') loadLogs();
    });

    $('btnRunNotify').addEventListener('click', async () => {
      try {
        const res = await api('/api/tasks/run', { method: 'POST', body: JSON.stringify({ task_name: 'all_notify' }) });
        showToast(res.message || '已触发全部通知类任务', 'ok');
        loadOverview(true);
      } catch (e) { showToast(e.message, 'err'); }
    });

    $('btnSchedule').addEventListener('click', openScheduleModal);
    const saveNotifyConfig = async (hintPrefix) => {
      try {
        const autoZentao = !!$('autoZentaoCheck')?.checked;
        const res = await api('/api/recipient', {
          method: 'POST',
          body: JSON.stringify({
            recipient_name: $('recipientSelect').value,
            auto_transition_zentao: autoZentao,
          }),
        });
        const s = res.settings;
        const ztTxt = s.auto_transition_zentao ? '已开启合 dev 自动流转禅道' : '已关闭禅道自动流转';
        showToast(`${hintPrefix || '提测配置已保存'}：${s.recipient_name}（${ztTxt}）`, 'ok');
      } catch (e) { showToast(e.message, 'err'); }
    };
    $('btnSaveRecipient').addEventListener('click', () => saveNotifyConfig('提测通知人已保存'));
    $('autoZentaoCheck').addEventListener('change', () => saveNotifyConfig('禅道自动流转已更新'));

    // 任务表点击/快捷操作/双击
    $('taskTbody').addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-act]');
      if (btn) {
        e.stopPropagation();
        const act = btn.dataset.act;
        if (act === 'run') {
          try {
            const res = await api('/api/tasks/run', { method: 'POST', body: JSON.stringify({ task_name: btn.dataset.task }) });
            showToast(res.message || '已触发执行', 'ok');
            loadOverview(true);
          } catch (err) { showToast(err.message, 'err'); }
        } else if (act === 'toggle') {
          try {
            const res = await api('/api/tasks/toggle', { method: 'POST', body: JSON.stringify({ task_name: btn.dataset.task }) });
            showToast(res.message, 'ok');
            loadOverview(true);
          } catch (err) { showToast(err.message, 'err'); }
        } else if (act === 'dir') {
          api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'dir', target: btn.dataset.dir }) }).catch((err) => showToast(err.message, 'err'));
        }
        return;
      }
      const tr = e.target.closest('tr[data-task]');
      if (tr) {
        state.selectedTaskName = tr.dataset.task;
        $('taskTbody').querySelectorAll('tr').forEach((r) => r.classList.toggle('selected', r === tr));
        updateTaskDetailStrip();
      }
    });

    $('taskTbody').addEventListener('dblclick', (e) => {
      const tr = e.target.closest('tr[data-idx]');
      if (!tr) return;
      const idx = Number(tr.dataset.idx);
      const t = state.snapshot?.tasks?.[idx];
      if (!t) return;
      if (t.is_auto_review) switchView('autoreview');
      else { state.logTabIndex = idx; switchView('logs'); }
    });

    // 自动审查事件
    $('arModelSelect').addEventListener('change', (e) => syncEffortDropdown(e.target.value, $('arEffortSelect').value));
    $('btnArSaveModel').addEventListener('click', async () => {
      try {
        const res = await api('/api/autoreview/settings', {
          method: 'POST',
          body: JSON.stringify({ model: $('arModelSelect').value, reasoning_effort: $('arEffortSelect').value }),
        });
        showToast(res.message, 'ok');
        loadAutoReviewDetail(true);
      } catch (e) { showToast(e.message, 'err'); }
    });
    $('btnArRunNow').addEventListener('click', async () => {
      try {
        const res = await api('/api/autoreview/run', { method: 'POST' });
        showToast(res.message, 'ok');
        loadAutoReviewDetail(true);
      } catch (e) { showToast(e.message, 'err'); }
    });
    $('btnArStop').addEventListener('click', async () => {
      if (!confirm('确定要强制中止当前正在执行的自动审查吗？')) return;
      try {
        const res = await api('/api/autoreview/stop', { method: 'POST' });
        showToast(res.message, 'ok');
        loadAutoReviewDetail(true);
      } catch (e) { showToast(e.message, 'err'); }
    });
    $('btnArToggleSched').addEventListener('click', async () => {
      const paused = !!state.arDetail?.health?.schedule_paused;
      try {
        const res = await api('/api/autoreview/schedule', { method: 'POST', body: JSON.stringify({ enabled: paused }) });
        showToast(res.message, 'ok');
        loadAutoReviewDetail(true);
      } catch (e) { showToast(e.message, 'err'); }
    });
    $('btnArRefreshRemote').addEventListener('click', () => triggerRemoteFilterRefresh(false));
    $('btnArGotoHistory').addEventListener('click', () => switchView('history'));
    $('arSearch').addEventListener('input', renderPendingTable);
    if (localStorage.getItem('mr_mon_only_attention') === '1') $('arOnlyAttention').checked = true;
    $('arOnlyAttention').addEventListener('change', () => {
      localStorage.setItem('mr_mon_only_attention', $('arOnlyAttention').checked ? '1' : '0');
      renderPendingTable();
    });
    const savedTail = localStorage.getItem('mr_mon_log_tail');
    if (savedTail && ['20', '50', '100', '200'].includes(savedTail)) $('logTailSelect').value = savedTail;

    $('btnArSelectAll').addEventListener('click', () => {
      (state.arDetail?.pending || []).forEach((it) => { if (it.reviewable) state.arCheckedIids.add(it.iid); });
      renderPendingTable();
    });
    $('btnArClearCheck').addEventListener('click', () => { state.arCheckedIids.clear(); renderPendingTable(); });
    $('btnArOpenUrl').addEventListener('click', () => {
      const item = (state.arDetail?.pending || []).find((x) => x.iid === state.arSelectedIid);
      if (item?.web_url) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'url', target: item.web_url }) });
    });
    $('btnArComments').addEventListener('click', () => {
      const item = (state.arDetail?.pending || []).find((x) => x.iid === state.arSelectedIid);
      if (!item) { showToast('请先在队列中选择一个 MR', 'err'); return; }
      openCommentModal(item.iid, item.title, item.web_url);
    });
    $('btnArSubmit').addEventListener('click', async () => {
      const ids = Array.from(state.arCheckedIids);
      if (ids.length === 0) { showToast('请先勾选可审核的 MR', 'err'); return; }
      try {
        const res = await api('/api/autoreview/submit', { method: 'POST', body: JSON.stringify({ iids: ids }) });
        showToast(res.message, 'ok');
        state.arCheckedIids.clear();
        loadAutoReviewDetail(true);
      } catch (e) { showToast(e.message, 'err'); }
    });
    $('btnArCopyReport').addEventListener('click', () => {
      if (state.arReportRaw) navigator.clipboard.writeText(state.arReportRaw).then(() => showToast('已复制完整 Markdown 报告', 'ok'));
    });
    $('btnArOpenReportFile').addEventListener('click', () => {
      if (state.arReportPath) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: state.arReportPath }) });
    });

    // 待审 MR 右键快捷菜单
    $('arPendingTbody').addEventListener('contextmenu', (e) => {
      const tr = e.target.closest('tr[data-iid]');
      if (!tr) return;
      e.preventDefault();
      state.arSelectedIid = Number(tr.dataset.iid);
      $('arPendingTbody').querySelectorAll('tr').forEach((r) => r.classList.toggle('selected', r === tr));
      renderSelectedPendingPreview();
      const item = (state.arDetail?.pending || []).find((x) => x.iid === state.arSelectedIid);
      if (item) showMrContextMenu(e.clientX, e.clientY, item);
    });
    $('mrContextMenu').addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-ctx]');
      if (!btn || btn.disabled) return;
      hideContextMenu();
      const item = (state.arDetail?.pending || []).find((x) => x.iid === state.arSelectedIid);
      if (!item) return;
      switch (btn.dataset.ctx) {
        case 'audit':
          try {
            const res = await api('/api/autoreview/submit', { method: 'POST', body: JSON.stringify({ iids: [item.iid] }) });
            showToast(res.message, 'ok');
            loadAutoReviewDetail(true);
          } catch (err) { showToast(err.message, 'err'); }
          break;
        case 'comments':
          openCommentModal(item.iid, item.title, item.web_url);
          break;
        case 'openUrl':
          if (item.web_url) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'url', target: item.web_url }) });
          break;
        case 'copyUrl':
          if (item.web_url) navigator.clipboard.writeText(item.web_url).then(() => showToast('已复制 MR 链接', 'ok'));
          break;
        case 'openReport':
          if (item.report?.report_path) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: item.report.report_path }) });
          break;
      }
    });
    window.addEventListener('click', hideContextMenu);

    $('arPendingTbody').addEventListener('click', (e) => {
      const chk = e.target.closest('input.ar-chk');
      if (chk) {
        e.stopPropagation();
        const id = Number(chk.dataset.iid);
        if (chk.checked) state.arCheckedIids.add(id); else state.arCheckedIids.delete(id);
        return;
      }
      const tr = e.target.closest('tr[data-iid]');
      if (tr) {
        state.arSelectedIid = Number(tr.dataset.iid);
        $('arPendingTbody').querySelectorAll('tr').forEach((r) => r.classList.toggle('selected', r === tr));
        renderSelectedPendingPreview();
      }
    });
    $('arPendingTbody').addEventListener('dblclick', (e) => {
      const tr = e.target.closest('tr[data-iid]');
      if (!tr || e.target.closest('input')) return;
      const item = (state.arDetail?.pending || []).find((x) => x.iid === Number(tr.dataset.iid));
      if (item?.web_url) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'url', target: item.web_url }) });
    });

    document.querySelectorAll('#arBottomTabs .sub-tab').forEach((b) => {
      b.addEventListener('click', () => {
        document.querySelectorAll('#arBottomTabs .sub-tab').forEach((x) => x.classList.toggle('active', x === b));
        $('arPreviewPane').style.display = b.dataset.sub === 'preview' ? 'block' : 'none';
        $('arOverviewPane').style.display = b.dataset.sub === 'overview' ? 'block' : 'none';
      });
    });

    // 历史报告事件
    $('histSearch').addEventListener('input', renderHistoryTable);
    $('histOutcome').addEventListener('change', renderHistoryTable);
    $('histTbody').addEventListener('click', (e) => {
      const tr = e.target.closest('tr[data-path]');
      if (!tr) return;
      state.histSelectedPath = tr.dataset.path;
      $('histTbody').querySelectorAll('tr').forEach((r) => r.classList.toggle('selected', r === tr));
      renderSelectedHistoryReport();
    });
    $('histTbody').addEventListener('dblclick', () => {
      if (state.histSelectedPath) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: state.histSelectedPath }) });
    });
    $('btnHistOpen').addEventListener('click', () => {
      if (state.histSelectedPath) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: state.histSelectedPath }) });
    });
    $('btnHistLocate').addEventListener('click', () => {
      if (state.histSelectedPath) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'select', target: state.histSelectedPath }) });
    });
    $('btnHistCopy').addEventListener('click', () => {
      if (state.histSelectedPath) navigator.clipboard.writeText(state.histSelectedPath).then(() => showToast('已复制报告路径到剪贴板', 'ok'));
    });

    // 异常与日志事件
    $('btnOpenExcFile').addEventListener('click', () => {
      if (state.exceptionPath) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: state.exceptionPath }) }).catch((e) => showToast(e.message, 'err'));
    });
    $('btnCopyExc').addEventListener('click', () => navigator.clipboard.writeText($('exceptionPre').textContent).then(() => showToast('已复制异常内容', 'ok')));

    document.querySelectorAll('#logSubTabs .sub-tab').forEach((b) => {
      b.addEventListener('click', () => { state.logTabIndex = Number(b.dataset.log); renderActiveLogTab(); });
    });
    $('logTailSelect').addEventListener('change', () => {
      localStorage.setItem('mr_mon_log_tail', $('logTailSelect').value);
      loadLogs();
    });
    $('btnOpenLogFile').addEventListener('click', () => {
      const cur = state.logTabs[state.logTabIndex];
      if (cur?.path) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'file', target: cur.path }) }).catch((e) => showToast(e.message, 'err'));
    });
    $('btnOpenLogDir').addEventListener('click', () => {
      const cur = state.logTabs[state.logTabIndex];
      if (cur?.dir) api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'dir', target: cur.dir }) }).catch((e) => showToast(e.message, 'err'));
    });
    $('btnCopyLog').addEventListener('click', () => navigator.clipboard.writeText($('logPre').textContent).then(() => showToast('已复制日志内容', 'ok')));

    // 执行计划弹窗
    $('btnSaveSchedule').addEventListener('click', async () => {
      const rows = Array.from($('scheduleTbody').querySelectorAll('tr[data-sched]'));
      const items = rows.map((tr) => ({
        scheduled_task_name: tr.dataset.sched,
        enabled: tr.querySelector('.sched-en').checked,
        next_run: tr.querySelector('.sched-next').value,
        interval_minutes: Number(tr.querySelector('.sched-int').value) || 10,
      }));
      const btn = $('btnSaveSchedule');
      btn.disabled = true; btn.textContent = '保存中...';
      try {
        const res = await api('/api/schedule', { method: 'POST', body: JSON.stringify({ items }) });
        showToast(res.message, 'ok');
        $('scheduleModal').style.display = 'none';
        loadOverview(true);
      } catch (e) {
        showToast(e.message, 'err');
      } finally {
        btn.disabled = false; btn.textContent = '保存并生效';
      }
    });

    // 评论管理弹窗
    $('btnCmtAll').addEventListener('click', () => { visibleComments().forEach((c) => state.commentChecked.add(c.note_id)); renderCommentsTable(); });
    $('btnCmtClear').addEventListener('click', () => { state.commentChecked.clear(); renderCommentsTable(); });
    $('btnCmtDelete').addEventListener('click', () => applyCommentAction(false));
    $('btnCmtIgnore').addEventListener('click', () => applyCommentAction(true));
    $('cmtOnlyUnresolved').addEventListener('change', renderCommentsTable);
    $('btnCmtRefresh').addEventListener('click', loadComments);
    $('btnCmtOpenMr').addEventListener('click', () => api('/api/system/open', { method: 'POST', body: JSON.stringify({ action: 'url', target: state.commentWebUrl }) }));
    $('commentTbody').addEventListener('click', (e) => {
      const chk = e.target.closest('input.cmt-chk');
      if (chk) {
        e.stopPropagation();
        const id = Number(chk.dataset.note);
        if (chk.checked) state.commentChecked.add(id); else state.commentChecked.delete(id);
        return;
      }
      const tr = e.target.closest('tr[data-note]');
      if (tr) {
        const c = state.comments.find((x) => x.note_id === Number(tr.dataset.note));
        if (c) renderCommentPreview(c);
      }
    });

    // 模态窗关闭与全局快捷键
    document.querySelectorAll('[data-close]').forEach((b) =>
      b.addEventListener('click', () => { $(b.dataset.close).style.display = 'none'; }));
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        hideContextMenu();
        $('scheduleModal').style.display = 'none';
        $('commentModal').style.display = 'none';
      } else if (e.key === 'F5') {
        e.preventDefault();
        $('btnRefresh').click();
      }
    });

    $('btnCloseStaleWin')?.addEventListener('click', () => window.close());

    // 窗口可见时的轻定时兜底（主推送走 SSE mtime 实时变更通知，隐藏或断连时完全停止）
    state.mainTimer = setInterval(() => {
      if (document.hidden || backendDisconnected) return;
      if (state.view === 'overview') loadOverview(false);
    }, 30000);
    state.arPollTimer = setInterval(() => {
      if (document.hidden || backendDisconnected) return;
      if (state.view === 'autoreview') loadAutoReviewDetail(true);
    }, 15000);
  }

  initEvents();
  connectSSE();
  const initialView = (location.hash || '#overview').replace(/^#/, '');
  if (initialView !== 'overview') {
    // 顺手预热 KPI 数字
    loadOverview(false);
  }
  switchView(initialView);
})();
