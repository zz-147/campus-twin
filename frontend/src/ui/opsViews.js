/**
 * 真实运维整页视图：变更管理（下发 → 回读验证 → 回滚）/ 故障单（含维护窗口、故障复盘）。
 *
 * - 数据全部来自后端 /api/changes*、/api/incidents*、/api/maintenance-windows，
 *   只在对应视图激活时拉取，不跟随 5 秒快照刷新；
 * - 写操作一律经 confirmDialog 二次确认：会改到真实网络的（下发 / 回滚 / 纳管）
 *   用红色危险样式，并在确认框里列出逐项改动；
 * - 网络级设置表单按后端返回的 schema 渲染，只提交用户改动过的字段
 *   （NC 的 PUT 是合并语义，提交没改的字段等于白白扩大变更面）；
 * - 已解决 / 已关闭的故障单可以展开复盘面板（见 ui/postmortem.js）。
 */
import { confirmDialog } from './dialog.js';
import { PostmortemPanel } from './postmortem.js';

const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

const CHANGE_STATUS = {
  applying: { label: '下发中', cls: 'warn' },
  verified: { label: '已验证', cls: 'ok' },
  failed: { label: '失败', cls: 'bad' },
  unverified: { label: '待确认', cls: 'warn' },
  rolled_back: { label: '已回滚', cls: 'warn' },
  rollback_failed: { label: '回滚失败', cls: 'bad' },
};
const HISTORY_LABELS = {
  created: '预检通过，开始下发',
  submitted: 'NC 已受理',
  verified: '回读验证通过',
  failed: '下发失败',
  unverified: '已受理，等待纳管结果',
  auto_rollback: '验证不一致，自动回滚',
  rollback_verified: '回滚后回读验证通过',
  rollback_failed: '回滚后回读验证未通过',
  manual_rollback: '人工发起回滚',
};
const SOURCE_LABELS = { 'web-ui': '页面操作', agent: 'AI 助手', api: 'API 调用', system: '系统' };
const INCIDENT_STATUS = {
  open: { label: '待处理', cls: 'bad' },
  acknowledged: { label: '处理中', cls: 'warn' },
  resolved: { label: '已解决', cls: 'ok' },
  closed: { label: '已关闭', cls: '' },
};
const SEVERITY_LABELS = { critical: '严重', warning: '警告', info: '提示' };
const REPEAT_LABELS = { none: '不重复', daily: '每天', weekly: '每周' };
const INCIDENT_VERBS = { ack: '认领', assign: '分派', notes: '备注', resolve: '标记解决', close: '关闭' };
const IPV4_RE = /^(?:\d{1,3}\.){3}\d{1,3}$/;
const VALID_IP = (value) =>
  IPV4_RE.test(value) && value.split('.').every((part) => Number(part) <= 255);

function fmtDateTime(epoch) {
  const ms = Number(epoch) * 1000;
  if (!Number.isFinite(ms) || !epoch) return '—';
  return new Date(ms).toLocaleString('zh-CN', { hour12: false });
}

const pad = (n) => String(n).padStart(2, '0');

/** epoch 秒 -> <input type="datetime-local"> 的本地时间值 */
function toLocalInput(epoch) {
  const d = new Date(Number(epoch) * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fromLocalInput(value) {
  const ms = new Date(String(value)).getTime();
  return Number.isFinite(ms) ? Math.round(ms / 1000) : NaN;
}

function minutes(value) {
  return value === null || value === undefined ? '—' : `${value} 分钟`;
}

export class OpsViews {
  constructor(root, { admin, onToast, onDataChanged, deviceName }) {
    this.admin = admin;
    this.onToast = onToast;
    this.onDataChanged = onDataChanged;
    this.deviceName = deviceName;
    this.el = {
      changesBody: root.getElementById('changes-body'),
      changesSub: root.getElementById('changes-sub'),
      incidentsBody: root.getElementById('incidents-body'),
      incidentsSub: root.getElementById('incidents-sub'),
    };
    this.capabilities = null;
    this.settingsDoc = null;
    this.changes = [];
    this.expandedChangeId = null;
    this.incidents = [];
    this.incidentMetrics = {};
    this.incidentFilter = 'open,acknowledged';
    this.expandedIncidentId = null;
    // 正在展开复盘面板的故障单；面板实例跨重绘复用，表单里没保存的内容不会丢
    this.postmortemId = null;
    this.postmortemPanel = null;
    this.windows = [];
    this.busy = false;

    // 事件委托：两页的按钮都在 here 处理，重绘后不用逐个绑
    this.el.changesBody?.addEventListener('click', (event) => this._onChangeClick(event));
    this.el.changesBody?.addEventListener('input', (event) => {
      if (event.target.dataset.settingGroup !== undefined) this._renderDiff();
    });
    this.el.incidentsBody?.addEventListener('click', (event) => this._onIncidentClick(event));
  }

  activeView() {
    return document.querySelector('.page-view.active')?.dataset.page || '';
  }

  /** AI 确认卡片执行完动作后调用：当前停在运维页就刷新 */
  refreshIfVisible() {
    const view = this.activeView();
    if (view === 'changes') return this.refreshChanges();
    if (view === 'incidents') return this.refreshIncidents();
    return Promise.resolve();
  }

  // ------------------------------------------------------------------ //
  // 变更管理
  // ------------------------------------------------------------------ //
  async refreshChanges() {
    const body = this.el.changesBody;
    if (!body) return;
    if (!this.capabilities) body.innerHTML = '<div class="table-empty">正在加载变更能力…</div>';
    try {
      const [capabilities, history] = await Promise.all([
        this.admin.changeCapabilities(),
        this.admin.fetchChanges(50),
      ]);
      this.capabilities = capabilities || {};
      this.changes = history?.changes || [];
      if (!this.settingsDoc) {
        try {
          this.settingsDoc = await this.admin.networkSettings();
        } catch {
          this.settingsDoc = null; // 数据源不支持 / NC 不可达：原因显示在能力条里
        }
      }
      this._renderChanges();
    } catch (error) {
      body.innerHTML = `<div class="table-empty">变更信息加载失败：${esc(error?.message || error)}</div>`;
    }
  }

  _renderChanges() {
    const body = this.el.changesBody;
    const caps = this.capabilities || {};
    const kinds = caps.kinds || [];
    const availableKinds = kinds.filter((kind) => kind.available).map((kind) => kind.label);
    // 做不了的也写明原因，别让人以为平台“什么都能改”
    const unavailableKinds = kinds
      .filter((kind) => !kind.available)
      .map((kind) => `${kind.label}${kind.note ? `（${kind.note}）` : ''}`);
    const reasons = (caps.reasons || []).map((item) => esc(item)).join('；');
    const banner = caps.available
      ? `<div class="ops-banner ok"><strong>变更通道可用</strong>：可下发 ${esc(availableKinds.join('、'))} · NC 可达 · AI 助手${
          caps.agent_allowed ? '已被允许发起（仍需人工确认）' : '只能提议，由人在本页执行'
        }${unavailableKinds.length ? `<br><span class="ops-muted">暂不支持：${esc(unavailableKinds.join('；'))}</span>` : ''}</div>`
      : `<div class="ops-banner bad"><strong>当前不能下发变更</strong>：${reasons || '原因未知'}${
          unavailableKinds.length ? `<br><span class="ops-muted">另有暂不支持：${esc(unavailableKinds.join('；'))}</span>` : ''
        }</div>`;
    if (this.el.changesSub) {
      this.el.changesSub.textContent = caps.available
        ? `可下发 ${availableKinds.length} 类 · 最近 ${this.changes.length} 条变更`
        : '变更通道不可用';
    }
    body.innerHTML = `
      ${banner}
      <div class="ops-grid">
        <section class="ops-card">
          <div class="ops-card-head">
            <h3>网络级设置</h3>
            <span class="page-sub">只提交改动过的字段 · 下发后回读验证，不一致自动回滚</span>
          </div>
          ${this._renderSettingsForm(caps.available)}
          <div class="ops-actions">
            <button type="button" class="btn primary" data-ops="apply" ${caps.available ? '' : 'disabled'}>下发变更</button>
            <button type="button" class="btn" data-ops="reset">重置</button>
          </div>
          <div id="ops-diff"></div>
        </section>
        <section class="ops-card">
          <div class="ops-card-head">
            <h3>设备纳管</h3>
            <span class="page-sub">加入 NC 清单，等 NC 完成发现后回读确认</span>
          </div>
          <div class="ops-row">
            <input id="ops-onboard-ip" placeholder="设备管理 IP，如 10.0.0.9" ${caps.available ? '' : 'disabled'} />
            <button type="button" class="btn" data-ops="onboard" ${caps.available ? '' : 'disabled'}>纳管</button>
          </div>
          <p class="ops-note">使用 NC 里已保存的 CLI 凭据发起发现；已受理但 20 秒内未完成的记为「待确认」，可撤销。</p>
        </section>
      </div>
      <section class="ops-card">
        <div class="ops-card-head">
          <h3>变更历史</h3>
          <span class="page-sub">最近 ${this.changes.length} 条 · 回滚按后进先出 · 点「详情」看逐条时间线</span>
        </div>
        ${this._renderChangesTable()}
      </section>`;
    this._renderDiff();
  }

  _renderSettingsForm(available) {
    if (!this.settingsDoc) {
      return '<div class="table-empty">读不到 NC 的网络级设置（数据源不支持或 NC 不可达）。</div>';
    }
    const schema = this.settingsDoc.schema || [];
    const current = this.settingsDoc.settings || {};
    // 标量字段排在前面按列铺开；列表字段（textarea）独占一整行，避免行高参差
    const scalars = schema.filter((group) => !group.list);
    const lists = schema.filter((group) => group.list);
    return `<div class="ops-form">
      ${scalars.map((group) => this._renderGroup(group, current[group.id])).join('')}
      ${lists.map((group) => this._renderGroup(group, current[group.id])).join('')}
    </div>`;
  }

  _renderGroup(group, current) {
    const fields = group.fields || [];
    if (group.list) {
      const lines = (current || []).map((item) =>
        fields.map((field) => item[field.name] || '').filter(Boolean).join(' '));
      const hint = fields.length > 1 ? '，地址与域名用空格隔开' : '';
      return `<div class="ops-field wide">
        <label>${esc(group.label)}<small>（每行一条${hint}；清空 = 删除全部）</small></label>
        <textarea data-setting-group="${esc(group.id)}" rows="${Math.max(2, lines.length + 1)}"
          placeholder="${esc(fields.map((field) => field.label).join(' '))}">${esc(lines.join('\n'))}</textarea>
      </div>`;
    }
    return fields.map((field) => {
      const placeholder =
        field.type === 'ip' ? 'IPv4 地址，留空 = 不配置' : field.type === 'port' ? '1~65535' : '';
      return `<div class="ops-field">
        <label>${esc(field.label)}</label>
        <input data-setting-group="${esc(group.id)}" data-setting-field="${esc(field.name)}"
          value="${esc(current?.[field.name] ?? '')}" placeholder="${esc(placeholder)}"
          ${field.type === 'port' ? 'inputmode="numeric"' : ''} />
      </div>`;
    }).join('');
  }

  _renderChangesTable() {
    if (!this.changes.length) {
      return '<div class="table-empty">还没有变更记录。在上方修改设置后点「下发变更」。</div>';
    }
    const rows = this.changes.map((change) => {
      const status = CHANGE_STATUS[change.status] || { label: esc(change.status), cls: '' };
      const source = SOURCE_LABELS[change.source] || esc(change.source || '—');
      const canRollback =
        (change.kind === 'network_settings' && change.status === 'verified') ||
        (change.kind === 'onboard_device' && change.status === 'unverified');
      const rollbackLabel = change.kind === 'onboard_device' ? '撤销' : '回滚';
      const expanded = this.expandedChangeId === change.id;
      return `<tr>
          <td>#${esc(change.id)}</td>
          <td>${esc(fmtDateTime(change.created_at))}</td>
          <td>${esc(change.title)}</td>
          <td>${esc(change.operator)} <small class="ops-muted">(${source})</small></td>
          <td><span class="badge-cell ${status.cls}">${status.label}</span></td>
          <td class="ops-actions-cell">
            ${canRollback ? `<button type="button" class="btn mini danger" data-ops="rollback" data-id="${esc(change.id)}">${rollbackLabel}</button>` : ''}
            <button type="button" class="btn mini" data-ops="detail" data-id="${esc(change.id)}">${expanded ? '收起' : '详情'}</button>
          </td>
        </tr>
        ${expanded ? `<tr class="ops-detail-row"><td colspan="6">${this._renderChangeDetail(change)}</td></tr>` : ''}`;
    });
    return `<table class="data-table ops-table">
      <thead><tr><th>#</th><th>时间</th><th>变更</th><th>发起</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${rows.join('')}</tbody>
    </table>`;
  }

  _renderChangeDetail(change) {
    const result = change.result || {};
    const history = Array.isArray(result.history) ? result.history : [];
    const rollback = result.auto_rollback || result.manual_rollback;
    const items = history.map((item) => `<li>${esc(fmtDateTime(item.at))} · ${esc(HISTORY_LABELS[item.event] || item.event)}${
      item.detail ? ` <small class="ops-muted">${esc(item.detail)}</small>` : ''
    }${item.operator && item.operator !== 'web-ui' ? ` <small class="ops-muted">（${esc(SOURCE_LABELS[item.operator] || item.operator)}）</small>` : ''}</li>`);
    return `<ul class="ops-timeline">${items.join('') || '<li>无时间线</li>'}</ul>
      ${rollback ? `<div class="ops-note">回滚：${rollback.verified ? '已恢复为变更前的值并通过回读' : '未能恢复，需要人工处理'}${
        rollback.mismatches?.length ? `（${esc(rollback.mismatches.join('；'))}）` : ''
      }</div>` : ''}
      ${change.error ? `<div class="ops-error">${esc(change.error)}</div>` : ''}`;
  }

  /** 表单 → patch（只含改动过的字段），直接返回后端要的形态 */
  _collectPatch() {
    const patch = {};
    const schema = this.settingsDoc?.schema || [];
    const current = this.settingsDoc?.settings || {};
    for (const input of this.el.changesBody.querySelectorAll('[data-setting-group]')) {
      const groupId = input.dataset.settingGroup;
      const group = schema.find((item) => item.id === groupId);
      if (!group) continue;
      if (group.list) {
        const fields = group.fields || [];
        // 逗号/分号与换行都算条目分隔；单字段列表一行可以写多个地址，多字段列表每行是“地址 域名”
        const rows = input.value
          .split(/\r?\n/)
          .flatMap((line) => line.split(/[，,;；]/))
          .map((line) => line.trim().replace(/\s+/g, ' '))
          .filter(Boolean);
        const items =
          fields.length === 1
            ? rows.flatMap((row) => row.split(' ')).filter(Boolean).map((value) => ({ [fields[0].name]: value }))
            : rows.map((row) => {
                const parts = row.split(' ');
                const item = {};
                fields.forEach((field, index) => { item[field.name] = parts[index] || ''; });
                return item;
              });
        const norm = (list) => (list || [])
          .map((item) => fields.map((field) => String(item[field.name] || '')).join(' ').trim())
          .filter(Boolean);
        if (JSON.stringify(norm(items)) !== JSON.stringify(norm(current[groupId]))) patch[groupId] = items;
      } else {
        const field = input.dataset.settingField;
        const value = input.value.trim();
        if (value !== String(current[groupId]?.[field] ?? '')) {
          patch[groupId] = { ...(patch[groupId] || {}), [field]: value };
        }
      }
    }
    return patch;
  }

  _validatePatch(patch) {
    const schema = this.settingsDoc?.schema || [];
    for (const [groupId, value] of Object.entries(patch)) {
      const group = schema.find((item) => item.id === groupId);
      for (const field of group?.fields || []) {
        const values = group.list ? (value || []).map((item) => item[field.name]) : [value?.[field.name]];
        for (const raw of values) {
          if (raw === undefined) continue;
          const text = String(raw);
          if (field.type === 'ip' && text && !VALID_IP(text)) {
            return `${field.label}不是合法的 IPv4 地址：${text}`;
          }
          if (field.type === 'port' && text && !(Number.isInteger(Number(text)) && Number(text) >= 1 && Number(text) <= 65535)) {
            return `${field.label}必须是 1~65535 的整数：${text}`;
          }
        }
      }
    }
    return '';
  }

  /** 逐项改动说明（确认框与表单下方的实时预览共用） */
  _diffLines(patch) {
    const schema = this.settingsDoc?.schema || [];
    const current = this.settingsDoc?.settings || {};
    const text = (group, item) =>
      (group.fields || []).map((field) => item?.[field.name]).filter((v) => v !== '' && v !== null && v !== undefined).join(' ') || '（清空）';
    const lines = [];
    for (const [groupId, value] of Object.entries(patch)) {
      const group = schema.find((item) => item.id === groupId) || { label: groupId, fields: [] };
      if (group.list) {
        const before = (current[groupId] || []).map((item) => text(group, item)).join('，') || '（清空）';
        const after = (value || []).map((item) => text(group, item)).join('，') || '（清空）';
        lines.push(`${group.label}：${before} → ${after}`);
      } else {
        for (const [field, after] of Object.entries(value)) {
          const fieldLabel = (group.fields || []).find((item) => item.name === field)?.label || field;
          const before = String(current[groupId]?.[field] ?? '') || '（清空）';
          lines.push(`${fieldLabel}：${before} → ${after || '（清空）'}`);
        }
      }
    }
    return lines;
  }

  /** 表单下方的实时预览：逐项列出“原值 → 新值”；格式有问题就地提示，不用等到点下发 */
  _renderDiff() {
    const target = this.el.changesBody?.querySelector('#ops-diff');
    if (!target) return;
    const patch = this._collectPatch();
    const lines = this._diffLines(patch);
    if (!lines.length) {
      target.innerHTML = '';
      return;
    }
    const problem = this._validatePatch(patch);
    const available = Boolean(this.capabilities?.available);
    const head = problem || `${lines.length} 项改动${available ? '待下发' : '（通道关闭，只能预览）'}`;
    target.innerHTML = `<div class="ops-diff${problem ? ' bad' : ''}">
      <div>${esc(head)}</div>
      ${problem ? '' : `<ul>${lines.map((line) => `<li>${esc(line)}</li>`).join('')}</ul>`}
    </div>`;
  }

  async _onChangeClick(event) {
    const button = event.target.closest('button[data-ops]');
    if (!button || this.busy) return;
    const op = button.dataset.ops;
    if (op === 'reset') {
      this.settingsDoc = null;
      return this.refreshChanges();
    }
    if (op === 'detail') {
      const id = Number(button.dataset.id);
      this.expandedChangeId = this.expandedChangeId === id ? null : id;
      return this._renderChanges();
    }
    if (op === 'apply') return this._applyPatch();
    if (op === 'onboard') return this._onboard();
    if (op === 'rollback') return this._rollback(Number(button.dataset.id));
    return undefined;
  }

  async _applyPatch() {
    const patch = this._collectPatch();
    if (!Object.keys(patch).length) return this.onToast?.('没有改动：先修改任意字段再下发', 'warn');
    const problem = this._validatePatch(patch);
    if (problem) return this.onToast?.(problem, 'error');
    const lines = this._diffLines(patch);
    const confirmed = await confirmDialog({
      title: '下发网络级设置',
      message: `将向 NC 提交 ${lines.length} 项改动并回读验证；验证不一致会自动恢复为变更前的值。\n\n${lines.join('\n')}`,
      confirmText: '确认下发',
      danger: true,
    });
    if (!confirmed) return;
    this.busy = true;
    this.onToast?.('正在下发并回读验证…');
    try {
      const record = await this.admin.applyNetworkSettings(patch);
      this.onToast?.(`变更 #${record?.id ?? '?'} 已下发，回读验证通过`);
    } catch (error) {
      this._ackDialog('变更没有成功', error);
    } finally {
      this.busy = false;
      this.settingsDoc = null; // 回读后的现值以服务器为准
      await this.refreshChanges();
    }
    return undefined;
  }

  async _rollback(id) {
    const change = this.changes.find((item) => item.id === id);
    const confirmed = await confirmDialog({
      title: change?.kind === 'onboard_device' ? '撤销设备纳管' : '回滚变更',
      message: change?.kind === 'onboard_device'
        ? `将撤销变更 #${id}：删除这次纳管提交的发现记录。`
        : `将回滚变更 #${id}「${change?.title || ''}」：把这次触及的设置恢复为变更前的值，并回读核对。`,
      confirmText: change?.kind === 'onboard_device' ? '撤销纳管' : '确认回滚',
      danger: true,
    });
    if (!confirmed) return;
    this.busy = true;
    try {
      const record = await this.admin.rollbackChange(id);
      this.onToast?.(`变更 #${record?.id ?? id} 已回滚，回读验证通过`);
    } catch (error) {
      this._ackDialog('回滚没有成功', error);
    } finally {
      this.busy = false;
      this.settingsDoc = null;
      await this.refreshChanges();
    }
  }

  async _onboard() {
    const input = this.el.changesBody.querySelector('#ops-onboard-ip');
    const ip = String(input?.value || '').trim();
    if (!VALID_IP(ip)) return this.onToast?.('请填写合法的设备管理 IP（IPv4）', 'error');
    const confirmed = await confirmDialog({
      title: '设备纳管',
      message: `将把设备 ${ip} 加入 NC 纳管（使用 NC 已保存的 CLI 凭据发起发现）。设备已在清单中时后端会拒绝。`,
      confirmText: '确认纳管',
      danger: true,
    });
    if (!confirmed) return;
    this.busy = true;
    this.onToast?.('已提交，等待 NC 完成发现…');
    try {
      const record = await this.admin.onboardDevice(ip);
      if (record?.status === 'verified') this.onToast?.(`设备 ${ip} 已纳管（变更 #${record.id}）`);
      else this.onToast?.(`NC 已受理但暂未完成纳管，记为待确认（变更 #${record?.id ?? '?'}）`, 'warn');
      if (input) input.value = '';
    } catch (error) {
      this._ackDialog('纳管没有成功', error);
    } finally {
      this.busy = false;
      await this.refreshChanges();
    }
  }

  /** 变更失败的原因往往很长（含回滚结果），toast 放不下，用弹窗完整展示 */
  async _ackDialog(title, error) {
    this.onToast?.(`${title}：${error?.detail || error?.message || error}`, 'error');
    await confirmDialog({
      title,
      message: `${error?.message || error}\n\n变更历史里有完整的时间线。`,
      confirmText: '知道了',
    });
  }

  // ------------------------------------------------------------------ //
  // 故障单 + 维护窗口
  // ------------------------------------------------------------------ //
  async refreshIncidents() {
    const body = this.el.incidentsBody;
    if (!body) return;
    try {
      const [doc, windowsDoc] = await Promise.all([
        this.admin.fetchIncidents(this.incidentFilter, 100),
        this.admin.maintenanceWindows(),
      ]);
      this.incidents = doc?.incidents || [];
      this.incidentMetrics = doc?.metrics || {};
      this.windows = windowsDoc?.windows || [];
      this._renderIncidents();
    } catch (error) {
      body.innerHTML = `<div class="table-empty">故障单加载失败：${esc(error?.message || error)}</div>`;
    }
  }

  _renderIncidents() {
    const body = this.el.incidentsBody;
    const metrics = this.incidentMetrics;
    const unresolved = metrics.unresolved || 0;
    const filters = [
      ['open,acknowledged', '未处理'],
      ['resolved', '已解决'],
      ['', '全部'],
    ];
    if (this.el.incidentsSub) {
      this.el.incidentsSub.textContent =
        `未处理 ${unresolved} · MTTA ${minutes(metrics.mtta_minutes)} · MTTR ${minutes(metrics.mttr_minutes)}`;
    }
    body.innerHTML = `
      <div class="ops-metrics">
        <div class="ops-metric ${unresolved ? 'warn' : ''}">
          <span>未处理</span><strong>${esc(unresolved)}</strong>
          <small>待处理 ${esc(metrics.open ?? 0)} · 处理中 ${esc(metrics.acknowledged ?? 0)}</small>
        </div>
        <div class="ops-metric ${metrics.sla_breached ? 'bad' : ''}">
          <span>24 小时新建</span><strong>${esc(metrics.total ?? 0)}</strong>
          <small>超过 SLA ${esc(metrics.sla_breached ?? 0)} · 升级 ${esc(metrics.escalated ?? 0)}</small>
        </div>
        <div class="ops-metric">
          <span>MTTA 平均响应</span><strong>${esc(minutes(metrics.mtta_minutes))}</strong>
          <small>${esc(metrics.acknowledged_count ?? 0)} 单已认领</small>
        </div>
        <div class="ops-metric">
          <span>MTTR 平均恢复</span><strong>${esc(minutes(metrics.mttr_minutes))}</strong>
          <small>${esc(metrics.resolved_count ?? 0)} 单已解决</small>
        </div>
        <div class="ops-metric">
          <span>SLA 达成率</span><strong>${metrics.sla_compliance === null || metrics.sla_compliance === undefined ? '—' : `${esc(metrics.sla_compliance)}%`}</strong>
          <small>SLA ${esc(metrics.window_hours ?? 24)} 小时窗口</small>
        </div>
      </div>
      <div class="page-toolbar">
        ${filters.map(([value, label]) => `<button type="button" class="page-filter ${this.incidentFilter === value ? 'active' : ''}" data-ops="incident-filter" data-value="${value}">${label}</button>`).join('')}
        <span class="ops-spacer"></span>
        <button type="button" class="btn mini primary" data-ops="incident-new">+ 新建故障单</button>
        <button type="button" class="btn mini" data-ops="incident-close-resolved">关闭全部已解决</button>
      </div>
      ${this._renderIncidentTable()}
      <section class="ops-card">
        <div class="ops-card-head">
          <h3>维护窗口</h3>
          <span class="page-sub">窗口内告警照常入库，只是不通知、不自动建单；结束后仍在活跃的告警会自动建单</span>
          <button type="button" class="btn mini primary" data-ops="window-new">+ 新建窗口</button>
        </div>
          ${this._renderWindows()}
      </section>`;
    this._mountPostmortem();
  }

  /** 把复盘面板挂到当前展开的那一行下面（列表每重绘一次都要重新挂） */
  _mountPostmortem() {
    const host = this.el.incidentsBody?.querySelector('[data-postmortem]');
    if (!host) {
      this.postmortemPanel = null;
      return;
    }
    const id = Number(host.dataset.postmortem);
    if (!this.postmortemPanel || this.postmortemPanel.incidentId !== id) {
      this.postmortemPanel = new PostmortemPanel({
        admin: this.admin,
        incidentId: id,
        deviceName: this.deviceName,
        onToast: (message, type) => this.onToast?.(message, type),
        // 保存后重拉列表：时间线多了「保存复盘」；重绘后本面板会被重新挂回去
        onSaved: () => this.refreshIncidents(),
      });
    }
    this.postmortemPanel.mount(host);
  }

  _renderIncidentTable() {
    if (!this.incidents.length) {
      return '<div class="table-empty">当前没有故障单。严重级告警会自动建单，也可以点右上角「新建故障单」。</div>';
    }
    const rows = this.incidents.map((incident) => {
      const id = incident.id;
      const status = INCIDENT_STATUS[incident.status] || { label: esc(incident.status), cls: '' };
      const open = incident.status === 'open' || incident.status === 'acknowledged';
      const breached = Boolean(incident.breached) || (open && Number(incident.sla_remaining_minutes) < 0);
      const sla = open
        ? `${breached ? '已超时' : '剩余'} ${breached ? minutes(Math.abs(Number(incident.sla_remaining_minutes || 0))) : minutes(incident.sla_remaining_minutes)}`
        : `${minutes(incident.mttr_minutes)} 解决`;
      const button = (action, label, cls = 'mini') =>
        `<button type="button" class="btn ${cls}" data-ops="incident-${action}" data-id="${esc(id)}">${label}</button>`;
      const actions = [
        incident.status === 'open' ? button('ack', '认领', 'mini primary') : '',
        open ? button('assign', '分派') : '',
        open ? button('note', '备注') : '',
        open ? button('resolve', '解决') : '',
        incident.status === 'resolved' ? button('close', '关闭') : '',
        `<button type="button" class="btn mini" data-ops="incident-detail" data-id="${esc(id)}">${this.expandedIncidentId === id ? '收起' : '时间线'}</button>`,
      ].join('');
      const escalation = Number(incident.escalation_level || 0) > 0 ? ` <small class="ops-error">第 ${esc(incident.escalation_level)} 级升级</small>` : '';
      const expanded = this.expandedIncidentId === id;
      const reviewable = incident.status === 'resolved' || incident.status === 'closed';
      const reviewing = this.postmortemId === id;
      const postmortemButton = reviewable
        ? `<button type="button" class="btn mini ${reviewing ? 'primary' : ''}" data-ops="incident-postmortem" data-id="${esc(id)}">复盘</button>`
        : '';
      // device_id 是 NC 的设备 UUID，界面上换成主机名
      const device = incident.device_id
        ? String(this.deviceName?.(incident.device_id) || incident.device_id)
        : '';
      return `<tr>
          <td>#${esc(id)}</td>
          <td>${esc(incident.title)}<small class="ops-muted"> · ${esc(fmtDateTime(incident.opened_at))}${device ? ` · ${esc(device)}` : ''}</small></td>
          <td><span class="page-alert-sev ${esc(incident.severity)}">${esc(SEVERITY_LABELS[incident.severity] || incident.severity)}</span></td>
          <td><span class="badge-cell ${status.cls}">${status.label}</span>${escalation}</td>
          <td>${esc(incident.assignee || '未分派')}</td>
          <td class="${breached ? 'ops-error' : ''}">${esc(sla)}<small class="ops-muted"> / 已用时 ${minutes(incident.age_minutes)}</small></td>
          <td class="ops-actions-cell">${actions}${postmortemButton}</td>
        </tr>
        ${expanded ? `<tr class="ops-detail-row"><td colspan="7">
          <ul class="ops-timeline">${(incident.timeline || []).map((item) => `<li>${esc(fmtDateTime(item.at))} · ${esc(item.label || item.event)}${
            item.operator && item.operator !== 'web-ui' ? ` <small class="ops-muted">（${esc(SOURCE_LABELS[item.operator] || item.operator)}）</small>` : ''
          }${item.detail ? ` <small class="ops-muted">${esc(item.detail)}</small>` : ''}</li>`).join('')}</ul>
          ${incident.resolution ? `<div class="ops-note">处理结论：${esc(incident.resolution)}</div>` : ''}
        </td></tr>` : ''}
        ${reviewing ? `<tr class="ops-detail-row"><td colspan="7">
          <div class="ops-postmortem" data-postmortem="${esc(id)}"><div class="table-empty">正在加载复盘…</div></div>
        </td></tr>` : ''}`;
    });
    return `<table class="data-table ops-table">
      <thead><tr><th>#</th><th>故障</th><th>级别</th><th>状态</th><th>责任人</th><th>SLA</th><th>操作</th></tr></thead>
      <tbody>${rows.join('')}</tbody>
    </table>`;
  }

  _renderWindows() {
    if (!this.windows.length) {
      return '<div class="table-empty">没有维护窗口。计划内割接前先建一个，期间的告警就不会刷屏、也不会建出故障单。</div>';
    }
    const rows = this.windows.map((window) => {
      const scope = window.scope?.all
        ? '全网'
        : ['device_ids', 'host_ids', 'link_ids']
            .filter((key) => window.scope?.[key]?.length)
            .map((key) => `${{ device_ids: '设备', host_ids: '主机', link_ids: '链路' }[key]} ${window.scope[key].join('、')}`)
            .join('；') || '（空）';
      const state = !window.enabled
        ? { label: '已停用', cls: '' }
        : window.active_now
          ? { label: '进行中', cls: 'warn' }
          : { label: '未开始', cls: '' };
      const span = window.active_now ? window.current_span : window.next_span;
      return `<tr>
          <td>${esc(window.name)}${window.note ? `<small class="ops-muted"> · ${esc(window.note)}</small>` : ''}</td>
          <td>${esc(scope)}</td>
          <td>${span ? `${esc(fmtDateTime(span[0]))} ~ ${esc(fmtDateTime(span[1]))}` : '—'}</td>
          <td>${esc(REPEAT_LABELS[window.repeat_mode] || window.repeat_mode)}</td>
          <td><span class="badge-cell ${state.cls}">${state.label}</span></td>
          <td class="ops-actions-cell">
            <button type="button" class="btn mini" data-ops="window-edit" data-id="${esc(window.id)}">编辑</button>
            <button type="button" class="btn mini danger" data-ops="window-delete" data-id="${esc(window.id)}">删除</button>
          </td>
        </tr>`;
    });
    return `<table class="data-table ops-table">
      <thead><tr><th>名称</th><th>范围</th><th>时间</th><th>重复</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${rows.join('')}</tbody>
    </table>`;
  }

  async _onIncidentClick(event) {
    const button = event.target.closest('button[data-ops]');
    if (!button || this.busy) return;
    const op = button.dataset.ops;
    const id = Number(button.dataset.id);
    if (op === 'incident-filter') {
      this.incidentFilter = button.dataset.value || '';
      this.postmortemId = null;
      return this.refreshIncidents();
    }
    if (op === 'incident-detail') {
      this.expandedIncidentId = this.expandedIncidentId === id ? null : id;
      this.postmortemId = null; // 时间线与复盘面板一次只展开一个
      return this._renderIncidents();
    }
    if (op === 'incident-postmortem') {
      this.postmortemId = this.postmortemId === id ? null : id;
      this.expandedIncidentId = null;
      return this._renderIncidents();
    }
    if (op === 'incident-new') return this._incidentNew();
    if (op === 'incident-close-resolved') return this._closeResolved();
    if (op === 'window-new') return this._windowEdit(null);
    if (op === 'window-edit') return this._windowEdit(this.windows.find((window) => window.id === id));
    if (op === 'window-delete') return this._windowDelete(id);
    const incident = this.incidents.find((item) => item.id === id);
    if (!incident) return undefined;
    const title = `故障单 #${id}「${incident.title}」`;
    const assigneeField = { name: 'assignee', label: '责任人', placeholder: '如 张三' };
    const noteField = (label, required = false) => ({ name: 'note', label, type: 'textarea', required });
    let apiAction = '';
    let body = {};
    if (op === 'incident-ack') {
      apiAction = 'ack';
      const values = await confirmDialog({
        title: `认领 ${title}`, confirmText: '认领',
        fields: [{ ...assigneeField, label: '责任人（留空 = 记为你自己）' }],
      });
      if (!values) return undefined;
      body = { assignee: values.assignee || null, note: '' };
    } else if (op === 'incident-assign') {
      apiAction = 'assign';
      const values = await confirmDialog({
        title: `分派 ${title}`, confirmText: '分派',
        fields: [{ ...assigneeField, required: true, value: incident.assignee || '' }],
      });
      if (!values) return undefined;
      body = { assignee: values.assignee };
    } else if (op === 'incident-note') {
      apiAction = 'notes';
      const values = await confirmDialog({ title: `备注 ${title}`, confirmText: '保存', fields: [noteField('处理备注', true)] });
      if (!values) return undefined;
      body = { note: values.note };
    } else if (op === 'incident-resolve') {
      apiAction = 'resolve';
      const values = await confirmDialog({ title: `标记解决 ${title}`, confirmText: '标记解决', fields: [noteField('处理结论（可选）')] });
      if (!values) return undefined;
      body = { note: values.note };
    } else if (op === 'incident-close') {
      apiAction = 'close';
      const values = await confirmDialog({ title: `关闭 ${title}`, confirmText: '关闭', fields: [noteField('结单说明（可选）')] });
      if (!values) return undefined;
      body = { note: values.note };
    }
    if (!apiAction) return undefined;
    return this._run(`${INCIDENT_VERBS[apiAction]}成功`, () => this.admin.incidentAction(id, apiAction, body));
  }

  async _incidentNew() {
    const values = await confirmDialog({
      title: '新建故障单', confirmText: '创建',
      fields: [
        { name: 'title', label: '故障标题', required: true, placeholder: '如 图书馆三楼断网' },
        { name: 'severity', label: '级别', type: 'select', value: 'warning', options: [
          { value: 'critical', label: '严重' }, { value: 'warning', label: '警告' }, { value: 'info', label: '提示' },
        ] },
        { name: 'device_id', label: '相关设备（可选）', placeholder: '如 SW-LIB-2960' },
        { name: 'detail', label: '现象描述（可选）', type: 'textarea' },
      ],
    });
    if (!values) return undefined;
    return this._run('故障单已创建', () => this.admin.createIncident({
      title: values.title,
      severity: values.severity,
      device_id: values.device_id || null,
      detail: values.detail || '',
    }));
  }

  async _closeResolved() {
    // 待关闭数量不能按当前过滤后的列表数（停在“未处理”视图时列表里本来就没有已解决的单）
    let pending = [];
    try {
      pending = (await this.admin.fetchIncidents('resolved', 1000))?.incidents || [];
    } catch (error) {
      return this.onToast?.(`读取已解决故障单失败：${error?.detail || error?.message || error}`, 'error');
    }
    if (!pending.length) return this.onToast?.('没有已解决待关闭的故障单', 'warn');
    const confirmed = await confirmDialog({
      title: '批量关闭故障单',
      message: `将关闭 ${pending.length} 张已解决的故障单（已解决 → 已关闭），确认执行？`,
      confirmText: `关闭 ${pending.length} 张`,
    });
    if (!confirmed) return undefined;
    return this._run(null, async () => {
      const result = await this.admin.closeResolvedIncidents();
      this.onToast?.(`已关闭 ${result?.closed ?? 0} 张故障单`);
      // 关完切回“未处理”，免得停在一个空列表上
      if (this.incidentFilter === 'resolved') this.incidentFilter = 'open,acknowledged';
    });
  }

  async _windowEdit(window) {
    const scopeText = !window
      ? ''
      : window.scope?.all
        ? 'all'
        : ['device_ids', 'host_ids', 'link_ids'].flatMap((key) => window.scope?.[key] || []).join('，');
    const values = await confirmDialog({
      title: window ? `编辑维护窗口「${window.name}」` : '新建维护窗口',
      confirmText: window ? '保存' : '创建',
      fields: [
        { name: 'name', label: '窗口名称', required: true, value: window?.name || '' , placeholder: '如 核心交换机割接' },
        { name: 'scope', label: '范围：all = 全网；否则填设备/主机名，逗号分隔', value: scopeText, placeholder: 'all 或 SW-CORE, SW-JX-2960' },
        { name: 'starts_at', label: '开始时间', type: 'datetime-local', required: true, value: window ? toLocalInput(window.starts_at) : toLocalInput(Date.now() / 1000) },
        { name: 'ends_at', label: '结束时间', type: 'datetime-local', required: true, value: window ? toLocalInput(window.ends_at) : toLocalInput(Date.now() / 1000 + 3600) },
        { name: 'repeat_mode', label: '重复', type: 'select', value: window?.repeat_mode || 'none', options: [
          { value: 'none', label: '不重复' }, { value: 'daily', label: '每天' }, { value: 'weekly', label: '每周' },
        ] },
        { name: 'enabled', label: '启用', type: 'select', value: window?.enabled === false ? 'false' : 'true', options: [
          { value: 'true', label: '启用' }, { value: 'false', label: '停用' },
        ] },
        { name: 'note', label: '备注（可选）', type: 'textarea', value: window?.note || '' },
      ],
    });
    if (!values) return undefined;
    const startsAt = fromLocalInput(values.starts_at);
    const endsAt = fromLocalInput(values.ends_at);
    if (!Number.isFinite(startsAt) || !Number.isFinite(endsAt)) {
      return this.onToast?.('开始 / 结束时间不合法', 'error');
    }
    const ids = String(values.scope || 'all').split(/[，,]/).map((item) => item.trim()).filter(Boolean);
    const scope = ids.length === 0 || (ids.length === 1 && ids[0].toLowerCase() === 'all')
      ? 'all'
      : { device_ids: ids };
    return this._run(window ? '维护窗口已保存' : '维护窗口已创建', () =>
      this.admin.saveMaintenanceWindow({
        name: values.name,
        scope,
        starts_at: startsAt,
        ends_at: endsAt,
        repeat_mode: values.repeat_mode,
        enabled: values.enabled !== 'false',
        note: values.note || '',
      }, window?.id ?? null));
  }

  async _windowDelete(id) {
    const window = this.windows.find((item) => item.id === id);
    const confirmed = await confirmDialog({
      title: '删除维护窗口',
      message: `将删除「${window?.name || `#${id}`}」。删除后其中的告警恢复通知，并会在下一轮对账时建故障单。`,
      confirmText: '删除',
      danger: true,
    });
    if (!confirmed) return undefined;
    return this._run('维护窗口已删除', () => this.admin.deleteMaintenanceWindow(id));
  }

  /** 执行一个写操作：成功 toast + 刷新，失败 toast（后端 detail 是中文原因） */
  async _run(successMessage, action) {
    this.busy = true;
    try {
      await action();
      if (successMessage) this.onToast?.(successMessage);
      // 维护窗口的增删改会改变告警列表的“维护中”标注，通知外层重拉告警
      this.onDataChanged?.();
    } catch (error) {
      this.onToast?.(`${error?.detail || error?.message || error}`, 'error');
    } finally {
      this.busy = false;
      await this.refreshIncidents();
    }
    return undefined;
  }
}

