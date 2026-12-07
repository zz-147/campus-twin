/**
 * 审计日志页：谁在什么时候对什么做了什么，成功还是被拒。
 *
 * - 数据来自 GET /api/audit（时间倒序；可按时间范围 / 动作类型 / 操作来源 / 结果 / 关键字筛选，分页）；
 * - 筛选下拉的候选与计数来自同一响应的 facets。facets 只按时间和关键字收窄，所以下拉里的
 *   数字是"放宽这一项后能有多少条"，切换筛选时才有参照；
 * - 导出走 GET /api/audit/export.csv，筛选条件与当前列表一致；
 * - 只在页面激活时刷新（main.js 的 setView 调用 refresh），不随快照推送重绘。
 */
import { API_BASE } from '../api/client.js';
import { authHeaders } from '../api/authToken.js';
import { escapeHtml as esc, formatDateTime } from './format.js';

// "近 N 秒"；0 = 全部时间。每次查询时现算 since
const RANGES = [
  [String(3600), '近 1 小时'],
  [String(86400), '近 24 小时'],
  [String(7 * 86400), '近 7 天'],
  ['0', '全部时间'],
];
const RESULTS = [
  ['ok', '仅成功'],
  ['rejected', '仅被拒'],
];
const PAGE_SIZE = 50;
const DETAIL_VALUE_MAX = 160;

/** entries: [[value, label], ...]；blankLabel 为 null 时不加"全部"那一项 */
function selectOptions(entries, selected, blankLabel) {
  const current = String(selected ?? '');
  const blank = blankLabel === null ? '' : `<option value=""${current ? '' : ' selected'}>${esc(blankLabel)}</option>`;
  const body = entries.map(([value, label]) => {
    const active = String(value) === current ? ' selected' : '';
    return `<option value="${esc(value)}"${active}>${esc(label)}</option>`;
  });
  return blank + body.join('');
}

export class AuditView {
  constructor(root, { admin, onToast }) {
    this.admin = admin;
    this.onToast = onToast;
    this.el = {
      body: root.getElementById('audit-body'),
      sub: root.getElementById('audit-sub'),
    };
    this.filters = { range: '86400', family: '', operator: '', result: '', q: '', offset: 0 };
    this.data = null;
    this.expandedId = null;
    // 请求序号：慢响应回来时如果用户已经改了筛选，就丢弃，避免列表和筛选条件对不上
    this.requestSeq = 0;
    this.el.body?.addEventListener('change', (event) => this._onChange(event));
    this.el.body?.addEventListener('click', (event) => this._onClick(event));
  }

  // ------------------------------------------------------------------ //
  // 数据
  // ------------------------------------------------------------------ //
  _params() {
    const { range, family, operator, result, q, offset } = this.filters;
    const params = { limit: PAGE_SIZE, offset };
    if (range !== '0') params.since = Math.floor(Date.now() / 1000) - Number(range);
    if (family) params.family = family;
    if (operator) params.operator = operator;
    if (result) params.result = result;
    if (q) params.q = q;
    return params;
  }

  async refresh() {
    const body = this.el.body;
    if (!body) return;
    const seq = ++this.requestSeq;
    if (!this.data) body.innerHTML = '<div class="table-empty">正在加载审计日志…</div>';
    try {
      const data = await this.admin.fetchAudit(this._params());
      if (seq !== this.requestSeq) return;
      this.data = data || {};
      if (this.expandedId && !this.data.items?.some((item) => item.id === this.expandedId)) {
        this.expandedId = null;
      }
      this._render();
    } catch (error) {
      if (seq !== this.requestSeq) return;
      body.innerHTML = `<div class="table-empty">审计日志加载失败：${esc(error?.message || error)}</div>`;
      if (this.el.sub) this.el.sub.textContent = '—';
    }
  }

  /** 筛选变了：回到第一页再查 */
  _reload({ resetPage = false } = {}) {
    if (resetPage) this.filters.offset = 0;
    this.expandedId = null;
    return this.refresh();
  }

  // ------------------------------------------------------------------ //
  // 交互
  // ------------------------------------------------------------------ //
  _onChange(event) {
    const name = event.target.dataset.audit;
    // 关键字输入框在回车 / 失焦时触发 change，和下拉一样处理
    if (!name || !(name in this.filters) || name === 'offset') return;
    this.filters[name] = event.target.value;
    return this._reload({ resetPage: true });
  }

  _onClick(event) {
    const button = event.target.closest('[data-audit-action]');
    if (!button || button.disabled) return;
    const action = button.dataset.auditAction;
    if (action === 'export') return this._exportCsv();
    if (action === 'refresh') return this.refresh();
    if (action === 'detail') {
      const id = Number(button.dataset.id);
      this.expandedId = this.expandedId === id ? null : id;
      this._render();
      return;
    }
    if (action === 'prev') {
      this.filters.offset = Math.max(0, this.filters.offset - PAGE_SIZE);
      return this._reload();
    }
    if (action === 'next') {
      this.filters.offset += PAGE_SIZE;
      return this._reload();
    }
    return undefined;
  }

  async _exportCsv() {
    // 导出不带分页，其余筛选与当前列表一致
    const { limit, offset, ...filters } = this._params();
    const query = new URLSearchParams(filters).toString();
    this.onToast?.('正在导出审计 CSV…');
    try {
      const response = await fetch(`${API_BASE}/api/audit/export.csv${query ? `?${query}` : ''}`, {
        headers: { Accept: 'text/csv', ...authHeaders() },
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `audit-${new Date().toISOString().slice(0, 10)}.csv`;
      link.click();
      URL.revokeObjectURL(url);
      this.onToast?.('审计 CSV 已下载');
    } catch (error) {
      this.onToast?.(`导出失败：${error?.message || error}`, 'error');
    }
  }

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //
  _render() {
    const body = this.el.body;
    const data = this.data || {};
    const items = data.items || [];
    const facets = data.facets || {};
    const families = data.families || [];
    const familyLabel = Object.fromEntries(families.map((item) => [item.key, item.label]));
    const operatorLabel = data.labels?.operators || {};
    const nameOf = (operator) => operatorLabel[operator] || operator || '—';
    const actions = facets.actions || [];
    const countOf = (key) =>
      actions.filter((entry) => entry.family === key).reduce((sum, entry) => sum + entry.count, 0);
    const operators = facets.operators || [];
    const rejected = facets.results?.rejected || 0;
    const rangeLabel = RANGES.find(([value]) => value === this.filters.range)?.[1] || '';

    const familyOptions = families.map((item) => [item.key, `${item.label}（${countOf(item.key)}）`]);
    const operatorOptions = operators.map((entry) => [entry.operator, `${nameOf(entry.operator)}（${entry.count}）`]);

    const cards = `
      <div class="ops-metrics audit-metrics">
        <div class="ops-metric">
          <span>${esc(rangeLabel)}记录</span><strong>${esc(facets.total ?? 0)}</strong>
          <small>按时间范围与关键字统计</small>
        </div>
        <div class="ops-metric ${rejected ? 'bad' : ''}">
          <span>被拒 / 失败</span><strong>${esc(rejected)}</strong>
          <small>含被门禁拦截的跨站写请求</small>
        </div>
        <div class="ops-metric">
          <span>操作来源</span><strong>${esc(operators.length)}</strong>
          <small>${esc(operators.map((entry) => nameOf(entry.operator)).join(' · ') || '—')}</small>
        </div>
        <div class="ops-metric">
          <span>最近一条</span><strong class="audit-metric-time">${esc(formatDateTime(facets.latest_at_iso))}</strong>
          <small>当前筛选共 ${esc(data.total ?? 0)} 条</small>
        </div>
      </div>`;

    const toolbar = `
      <div class="page-toolbar audit-toolbar">
        <select class="page-filter" data-audit="range" aria-label="时间范围">${selectOptions(RANGES, this.filters.range, null)}</select>
        <select class="page-filter" data-audit="family" aria-label="动作类型">${selectOptions(familyOptions, this.filters.family, '全部类型')}</select>
        <select class="page-filter" data-audit="operator" aria-label="操作来源">${selectOptions(operatorOptions, this.filters.operator, '全部来源')}</select>
        <select class="page-filter" data-audit="result" aria-label="结果">${selectOptions(RESULTS, this.filters.result, '全部结果')}</select>
        <input class="page-filter audit-search" type="search" data-audit="q" aria-label="关键字"
               placeholder="对象 / 详情关键字，回车查询" value="${esc(this.filters.q)}">
        <span class="ops-spacer"></span>
        <button type="button" class="btn mini" data-audit-action="refresh">刷新</button>
        <button type="button" class="btn mini" data-audit-action="export">导出 CSV</button>
      </div>`;

    const total = data.total || 0;
    const start = total ? this.filters.offset + 1 : 0;
    const end = Math.min(this.filters.offset + items.length, total);
    const pager = `
      <div class="page-toolbar audit-pager">
        <span>第 ${start}–${end} 条，共 ${esc(total)} 条</span>
        <span class="ops-spacer"></span>
        <button type="button" class="btn mini" data-audit-action="prev" ${this.filters.offset <= 0 ? 'disabled' : ''}>上一页</button>
        <button type="button" class="btn mini" data-audit-action="next" ${end >= total ? 'disabled' : ''}>下一页</button>
      </div>`;

    body.innerHTML = cards + toolbar + this._renderTable(items, familyLabel) + pager;
    if (this.el.sub) {
      this.el.sub.textContent = `${rangeLabel} ${facets.total ?? 0} 条 · 被拒 ${rejected} 条`;
    }
  }

  _renderTable(items, familyLabel) {
    if (!items.length) return '<div class="table-empty">当前筛选条件下没有审计记录。</div>';
    const rows = items.map((item) => {
      const rejected = item.result === 'rejected';
      const anonymous = item.operator === 'anonymous';
      const expanded = this.expandedId === item.id;
      const family = item.family ? `<small class="ops-muted"> · ${esc(familyLabel[item.family] || item.family)}</small>` : '';
      return `<tr>
          <td class="audit-mono">${esc(formatDateTime(item.created_at_iso))}</td>
          <td class="audit-operator"><span class="badge-cell ${anonymous ? 'bad' : ''}">${esc(item.operator_label || item.operator)}</span></td>
          <td>${esc(item.action_label || item.action)}${family}</td>
          <td class="audit-mono">${esc(item.target || '—')}</td>
          <td><span class="badge-cell ${rejected ? 'bad' : 'ok'}">${esc(item.result_label || item.result)}</span></td>
          <td class="ops-actions-cell">
            <button type="button" class="btn mini" data-audit-action="detail" data-id="${esc(item.id)}">${expanded ? '收起' : '详情'}</button>
          </td>
        </tr>
        ${expanded ? `<tr class="ops-detail-row"><td colspan="6">${this._renderDetail(item)}</td></tr>` : ''}`;
    });
    return `<table class="data-table ops-table audit-table">
      <thead><tr><th>时间</th><th>操作来源</th><th>动作</th><th>对象</th><th>结果</th><th></th></tr></thead>
      <tbody>${rows.join('')}</tbody>
    </table>`;
  }

  /** 详情是后端存的 JSON：逐项展示；解析不了就原样显示 */
  _renderDetail(item) {
    let parsed = null;
    try {
      parsed = JSON.parse(item.detail || '');
    } catch {
      parsed = null;
    }
    const entries = parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? Object.entries(parsed)
      : [['detail', item.detail]];
    const rows = entries
      .filter(([, value]) => value !== null && value !== undefined && value !== '')
      .map(([key, value]) => {
        const text = typeof value === 'string' ? value : JSON.stringify(value);
        const shown = text.length > DETAIL_VALUE_MAX ? `${text.slice(0, DETAIL_VALUE_MAX)}…` : text;
        return `<dt>${esc(key)}</dt><dd>${esc(shown)}</dd>`;
      });
    return `<dl class="audit-detail">${rows.join('') || '<dt>detail</dt><dd>（无）</dd>'}</dl>`;
  }
}
