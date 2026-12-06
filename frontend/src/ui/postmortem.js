/**
 * 故障复盘面板：挂在故障单页某一行下面的展开区里。
 *
 * - 事实部分（摘要 / 指标 / 时间线 / 关联情况）由后端从平台数据现算，这里只读展示；
 * - 判断部分（类别 / 根因 / 做得好的 / 待改进的 / 改进项）在这里编辑，点「保存」才落库；
 * - 「AI 草稿」向后端要一份草稿填进表单（不保存）。后端拿不到大模型结果时给的是规则模板，
 *   来源会随保存一起记下；
 * - 「导出 Markdown」下载后端渲染好的文档。
 *
 * 面板实例由 OpsViews 持有：外层列表每重绘一次，就把本实例重新挂到新的容器上，
 * 表单里没保存的内容因此不会丢。
 */
import { API_BASE } from '../api/client.js';
import { authHeaders } from '../api/authToken.js';
import { confirmDialog } from './dialog.js';
import { escapeHtml as esc, formatDateTime } from './format.js';

const ENGINE_LABELS = { llm: '大模型草稿', template: '规则模板草稿' };
const TEXT_FIELDS = ['root_cause', 'what_went_well', 'what_went_wrong'];
const FIELD_LABELS = { root_cause: '根因', what_went_well: '做得好的', what_went_wrong: '待改进的' };
const FIELD_PLACEHOLDERS = {
  root_cause: '这次故障的原因是什么？不确定就写“待确认”和下一步排查方向',
  what_went_well: '这次处置里值得保持的做法（发现及时、认领快、备注清楚……）',
  what_went_wrong: '下次可以改进的地方（升级、超时、缺备注……）',
};
const OPERATOR_LABELS = { 'web-ui': '页面操作', agent: 'AI 助手', api: 'API 调用', system: '系统' };

const operatorName = (value) => OPERATOR_LABELS[value] || value || '';

export class PostmortemPanel {
  constructor({ admin, incidentId, deviceName, onToast, onSaved }) {
    this.admin = admin;
    this.incidentId = incidentId;
    this.deviceName = deviceName;
    this.onToast = onToast;
    this.onSaved = onSaved;
    this.host = null;
    this.doc = null;
    // 表单里的"判断"（编辑中），保存后与 doc.review 一致
    this.review = null;
    // 当前表单内容来自哪份草稿 {engine, generated_at}；人工从空白填起时为 null
    this.draft = null;
    this.busy = false;
    this._handlers = {
      click: (event) => this._onClick(event),
      input: (event) => this._onInput(event),
      change: (event) => this._onChange(event),
      keydown: (event) => this._onKeydown(event),
    };
  }

  // ------------------------------------------------------------------ //
  // 状态
  // ------------------------------------------------------------------ //
  _reviewFrom(review) {
    return {
      category: review?.category || 'unknown',
      root_cause: review?.root_cause || '',
      what_went_well: review?.what_went_well || '',
      what_went_wrong: review?.what_went_wrong || '',
      action_items: (review?.action_items || []).map((item) => ({
        text: item?.text || '',
        done: Boolean(item?.done),
      })),
    };
  }

  get dirty() {
    if (!this.doc || !this.review) return false;
    const saved = this._reviewFrom(this.doc.review);
    const current = this._reviewFrom(this.review);
    return JSON.stringify(saved) !== JSON.stringify(current);
  }

  // ------------------------------------------------------------------ //
  // 挂载与加载
  // ------------------------------------------------------------------ //
  async mount(host) {
    const fresh = this.host !== host;
    this.host = host;
    if (fresh) {
      for (const [type, handler] of Object.entries(this._handlers)) host.addEventListener(type, handler);
    }
    if (!this.doc) {
      await this.load();
      return;
    }
    this.render();
  }

  async load() {
    this.host.innerHTML = '<div class="table-empty">正在加载复盘…</div>';
    try {
      this.doc = await this.admin.fetchPostmortem(this.incidentId);
      this.review = this._reviewFrom(this.doc.review);
      this.render();
    } catch (error) {
      this.host.innerHTML = `<div class="table-empty">复盘加载失败：${esc(error?.message || error)}</div>`;
    }
  }

  _setBusy(flag) {
    this.busy = flag;
    for (const button of this.host?.querySelectorAll('[data-pm-action]') || []) {
      button.disabled = flag;
    }
  }

  // ------------------------------------------------------------------ //
  // 交互
  // ------------------------------------------------------------------ //
  _onInput(event) {
    const target = event.target;
    if (!this.review) return;
    if (target.dataset.pmField && TEXT_FIELDS.includes(target.dataset.pmField)) {
      this.review[target.dataset.pmField] = target.value;
    } else if (target.dataset.pmItem !== undefined) {
      const item = this.review.action_items[Number(target.dataset.pmItem)];
      if (item) item.text = target.value;
    }
    this._syncStatus();
  }

  _onChange(event) {
    const target = event.target;
    if (!this.review) return;
    if (target.dataset.pmField === 'category') {
      this.review.category = target.value;
      this._syncStatus();
      return;
    }
    if (target.dataset.pmToggle !== undefined) {
      const item = this.review.action_items[Number(target.dataset.pmToggle)];
      if (item) {
        item.done = target.checked;
        target.closest('li')?.querySelector('.pm-item-text')?.classList.toggle('done', item.done);
      }
      this._syncStatus();
    }
  }

  _onKeydown(event) {
    if (event.key === 'Enter' && event.target.dataset?.pmNew !== undefined) {
      event.preventDefault();
      this._addItem();
    }
  }

  async _onClick(event) {
    const button = event.target.closest('[data-pm-action]');
    if (!button || button.disabled) return;
    const action = button.dataset.pmAction;
    if (action === 'draft') return this._draft();
    if (action === 'save') return this._save();
    if (action === 'export') return this._export();
    if (action === 'add') return this._addItem();
    if (action === 'remove') {
      this.review.action_items.splice(Number(button.dataset.index), 1);
      this.render();
    }
    return undefined;
  }

  _addItem() {
    const input = this.host.querySelector('[data-pm-new]');
    const text = String(input?.value || '').trim();
    if (!text) {
      this.onToast?.('先写改进项内容再添加', 'warn');
      return;
    }
    this.review.action_items.push({ text, done: false });
    this.render();
    this.host.querySelector('[data-pm-new]')?.focus();
  }

  async _draft() {
    if (this.busy) return;
    // 表单里有内容就先确认：没保存的修改、或者已经保存过的结论，都会被草稿盖掉
    if (this.dirty || this.doc?.review?.saved) {
      const ok = await confirmDialog({
        title: '用草稿覆盖当前内容？',
        message: `${this.dirty ? '表单里有未保存的修改' : '已经保存过一份复盘'}，生成草稿会覆盖类别、根因、做得好的、待改进的和改进项${
          this.dirty ? '。' : '（保存前原结论仍在，点「保存」才会替换）。'
        }`,
        confirmText: '覆盖',
        danger: true,
      });
      if (!ok) return;
    }
    this._setBusy(true);
    const button = this.host.querySelector('[data-pm-action="draft"]');
    if (button) button.textContent = '正在生成…';
    try {
      const draft = await this.admin.draftPostmortem(this.incidentId);
      this.review = this._reviewFrom(draft);
      this.draft = { engine: draft.engine, generated_at: draft.generated_at };
      this.render();
      this.onToast?.(
        draft.engine === 'llm' ? 'AI 草稿已填入，请核对后保存' : '大模型不可用，已填入规则模板草稿，请核对后保存',
        draft.engine === 'llm' ? 'info' : 'warn',
      );
    } catch (error) {
      this.onToast?.(`生成草稿失败：${error?.message || error}`, 'error');
    } finally {
      this._setBusy(false);
      if (button?.isConnected) button.textContent = 'AI 草稿';
    }
  }

  async _save() {
    this._setBusy(true);
    const payload = {
      ...this.review,
      action_items: this.review.action_items
        .map((item) => ({ text: String(item.text || '').trim(), done: Boolean(item.done) }))
        .filter((item) => item.text),
    };
    if (this.draft) payload.ai = { engine: this.draft.engine, generated_at: this.draft.generated_at };
    try {
      this.doc = await this.admin.savePostmortem(this.incidentId, payload);
      this.review = this._reviewFrom(this.doc.review);
      this.draft = null;
      this.render();
      this.onToast?.('复盘已保存');
      this.onSaved?.(); // 外层刷新故障单列表（时间线多了一条「保存复盘」），再重新挂回本面板
    } catch (error) {
      this.onToast?.(`保存失败：${error?.message || error}`, 'error');
    } finally {
      this._setBusy(false);
    }
  }

  async _export() {
    if (this.dirty) this.onToast?.('有未保存的修改，导出的是已保存的版本', 'warn');
    try {
      const response = await fetch(
        `${API_BASE}/api/incidents/${this.incidentId}/postmortem/export.md`,
        { headers: { Accept: 'text/markdown', ...authHeaders() } },
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `postmortem-${this.incidentId}.md`;
      link.click();
      URL.revokeObjectURL(url);
      this.onToast?.('复盘已导出');
    } catch (error) {
      this.onToast?.(`导出失败：${error?.message || error}`, 'error');
    }
  }

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //
  _syncStatus() {
    const status = this.host?.querySelector('.pm-status');
    if (!status || !this.doc) return;
    const review = this.doc.review || {};
    const engine = this.draft?.engine || review.ai?.engine;
    let text;
    if (this.dirty) {
      text = '有未保存的修改';
    } else if (review.saved) {
      text = `已保存 · ${review.updated_by || '—'} 于 ${formatDateTime(review.updated_at)}`;
    } else {
      text = '结论尚未填写';
    }
    if (engine) text += ` · 草稿来源：${ENGINE_LABELS[engine] || engine}`;
    status.textContent = text;
    status.classList.toggle('dirty', this.dirty);
  }

  render() {
    if (!this.host || !this.doc) return;
    const { incident, facts } = this.doc;
    const metrics = facts.metrics || {};
    const device = incident.device_id
      ? String(this.deviceName?.(incident.device_id) || incident.device_id)
      : '';
    const chips = [
      ['发现方式', facts.detection?.label || '—', false],
      ['MTTA', metrics.mtta_label || '未认领', false],
      ['MTTR', metrics.mttr_label || '—', false],
      ['SLA', metrics.sla_breached
        ? `违约（${metrics.sla_minutes} 分钟）`
        : metrics.mttr_label ? `${metrics.sla_minutes} 分钟内解决` : '—', Boolean(metrics.sla_breached)],
      ...(Number(metrics.escalation_level) > 0 ? [['升级', `第 ${metrics.escalation_level} 级`, true]] : []),
      ...(Number(metrics.clock_paused_minutes) > 0 ? [['计时顺延', `${metrics.clock_paused_minutes} 分钟`, false]] : []),
      ...(device ? [['设备', device, false]] : []),
    ];
    const timeline = (facts.timeline || []).map((event) => {
      // 分派事件的 detail 是责任人名字，单独一个名字看不懂，补上前缀
      const detail = event.detail && event.label === '分派' ? `责任人：${event.detail}` : event.detail;
      return `
      <li>
        <time class="pm-time">${esc(event.at_iso)}</time>
        <span class="pm-source pm-source-${esc(event.source)}">${esc(event.source_label)}</span>
        <span class="pm-event">${esc(event.label)}</span>
        ${detail ? `<small>${esc(detail)}</small>` : ''}
        ${event.operator && !['system', 'web-ui'].includes(event.operator)
          ? `<small class="ops-muted">${esc(operatorName(event.operator))}</small>` : ''}
      </li>`;
    }).join('');

    const related = facts.related_alerts || [];
    const changes = facts.changes_before || [];
    const history = facts.alert_history || [];
    const repeats = facts.repeats || {};
    const factsLines = [
      `同设备在故障期间的其它告警：${related.length
        ? related.map((item) => esc(`${item.title}（${item.severity === 'critical' ? '严重' : '警告'}）`)).join('、')
        : '无'}`,
      `故障发生前 ${esc(facts.change_lookback_minutes ?? 60)} 分钟内的变更：${changes.length
        ? changes.map((item) => esc(`${item.title}（${Math.round(item.minutes_before)} 分钟前，${item.operator || '-'}）`)).join('、')
        : '无'}`,
      `同类故障：${esc(repeats.label || '近 7 天 0 次、近 30 天 0 次')}`,
      ...(history.length ? [`该告警近 30 天的其它发生：${history.map((item) => esc(
        `${item.first_seen_at ? formatDateTime(item.first_seen_at) : '—'} → ${item.cleared_at ? formatDateTime(item.cleared_at) : '—'}（${item.duration_label}）`,
      )).join('、')}`] : []),
    ];
    const categories = this.doc.categories || [];
    const categoryOptions = categories.map((item) => (
      `<option value="${esc(item.key)}"${item.key === this.review.category ? ' selected' : ''}>${esc(item.label)}</option>`
    )).join('');
    const items = this.review.action_items.map((item, index) => `
      <li>
        <input type="checkbox" data-pm-toggle="${index}" aria-label="第 ${index + 1} 条已完成" ${item.done ? 'checked' : ''}>
        <input type="text" class="pm-item-text ${item.done ? 'done' : ''}" data-pm-item="${index}" value="${esc(item.text)}" aria-label="第 ${index + 1} 条改进项">
        <button type="button" class="pm-remove" data-pm-action="remove" data-index="${index}" aria-label="删除这条改进项">×</button>
      </li>`).join('');

    this.host.innerHTML = `
      <div class="pm">
        <div class="pm-head">
          <div>
            <div class="pm-title">故障复盘 #${esc(incident.id)} · ${esc(incident.title)}</div>
            <p class="pm-summary">${esc(facts.summary)}</p>
          </div>
          <div class="pm-actions">
            <span class="pm-status"></span>
            <button type="button" class="btn mini" data-pm-action="draft">AI 草稿</button>
            <button type="button" class="btn mini primary" data-pm-action="save">保存</button>
            <button type="button" class="btn mini" data-pm-action="export">导出 Markdown</button>
          </div>
        </div>
        <div class="pm-metrics">
          ${chips.map(([label, value, bad]) => (
            `<span class="pm-chip ${bad ? 'bad' : ''}">${esc(label)}<strong>${esc(value)}</strong></span>`
          )).join('')}
        </div>
        <div class="pm-grid">
          <section class="pm-col">
            <h4>时间线</h4>
            <ol class="pm-timeline">${timeline || '<li><small>（没有事件）</small></li>'}</ol>
            <h4>关联情况</h4>
            <ul class="pm-facts">${factsLines.map((line) => `<li>${line}</li>`).join('')}</ul>
          </section>
          <section class="pm-col">
            <h4>复盘结论</h4>
            <div class="ops-form">
              <div class="ops-field">
                <label for="pm-category-${esc(incident.id)}">类别</label>
                <select id="pm-category-${esc(incident.id)}" data-pm-field="category">${categoryOptions}</select>
              </div>
              ${TEXT_FIELDS.map((key) => `
                <div class="ops-field wide">
                  <label for="pm-${key}-${esc(incident.id)}">${FIELD_LABELS[key]}</label>
                  <textarea id="pm-${key}-${esc(incident.id)}" data-pm-field="${key}" rows="3"
                            placeholder="${esc(FIELD_PLACEHOLDERS[key])}">${esc(this.review[key])}</textarea>
                </div>`).join('')}
              <div class="ops-field wide">
                <label>改进项</label>
                <ul class="pm-items">${items}</ul>
                <div class="pm-add">
                  <input type="text" data-pm-new maxlength="200" placeholder="添加一条改进项，回车确认" aria-label="新增改进项">
                  <button type="button" class="btn mini" data-pm-action="add">添加</button>
                </div>
              </div>
            </div>
            <p class="pm-note">事实部分（摘要 / 时间线 / 关联情况）由平台数据自动汇总，每一项都能在告警、故障单和变更记录里查到出处；
              结论由人确认后才生效。「AI 草稿」只把内容填进表单，不会自动保存。</p>
          </section>
        </div>
      </div>`;
    this._syncStatus();
    this._setBusy(this.busy);
  }
}
