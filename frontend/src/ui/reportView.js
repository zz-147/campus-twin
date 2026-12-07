/**
 * 运维报表页：可用率、故障单、变更、告警、维护窗口、被拒请求，按「近 24 小时 / 近 7 天 / 近 30 天」切换。
 *
 * - 数据来自 GET /api/reports/ops?window=（后端纯计算，不经过大模型），这里只负责排版；
 * - 可用率的分母是平台实际采到数据的时间，所以观测覆盖率和后端给的口径说明（notes）必须和数字
 *   一起出现——否则一个 100% 会误导，平台没在采的那段时间不在分母里；
 * - 导出走 GET /api/reports/ops/export.md?window=，和页面是同一份数据；
 * - 只在页面激活时刷新（main.js 的 setView 调用 refresh），不随快照推送重绘。
 */
import { API_BASE } from '../api/client.js';
import { authHeaders } from '../api/authToken.js';
import { escapeHtml as esc } from './format.js';

const WINDOWS = [
  ['24h', '近 24 小时'],
  ['7d', '近 7 天'],
  ['30d', '近 30 天'],
];
const DEFAULT_WINDOW = '7d';
/** 对象明细默认最多显示这么多行，再多的点「展开」 */
const ROW_LIMIT = 30;
/** 可用率的配色门槛，与后端通知卡片的语气一致：低于 99 算问题，低于 99.9 算提醒 */
const AVAIL_WARN = 99.9;
const AVAIL_BAD = 99.0;
/** 观测覆盖率低于这个百分数时标黄 */
const LOW_COVERAGE = 90;
/** 变更状态的展示顺序与配色 */
const CHANGE_ORDER = ['verified', 'applying', 'unverified', 'failed', 'rolled_back', 'rollback_failed'];
const CHANGE_TONES = {
  applying: 'warn', unverified: 'warn', rolled_back: 'warn', failed: 'bad', rollback_failed: 'bad',
};
const SEVERITY_TONES = { critical: 'bad', warning: 'warn' };
/** 报表里的三块对象明细：键 → 账本里的类别 → 标题 */
const ENTITY_SCOPES = { devices: 'device', hosts: 'host', links: 'link' };
const ENTITY_TITLES = { devices: '设备可用率', hosts: '主机可用率', links: '链路中断记录' };

/** 百分数 → 文本；null（观测时长不足）显示为 — */
function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
  return `${Number(value).toFixed(digits)}%`;
}

function availClass(value) {
  if (value === null || value === undefined) return '';
  if (value < AVAIL_BAD) return 'bad';
  if (value < AVAIL_WARN) return 'warn';
  return 'ok';
}

/** 去掉多余的 0：1.50 → 1.5，2.00 → 2 */
function num(value, digits = 1) {
  return String(Number(Number(value || 0).toFixed(digits)));
}

/** 分钟数 → 文本；不足 1 分钟的显示秒 */
function fmtMinutes(minutes) {
  const value = Number(minutes);
  if (minutes === null || minutes === undefined || Number.isNaN(value)) return '—';
  if (value > 0 && value < 1) return `${Math.round(value * 60)} 秒`;
  if (value < 60) return `${num(value, 1)} 分钟`;
  return `${num(value / 60, 2)} 小时`;
}

/** 小时数 → 文本；不足 1 小时的显示分钟 */
function fmtHours(hours) {
  const value = Number(hours) || 0;
  if (value > 0 && value < 1) return `${Math.round(value * 60)} 分钟`;
  return `${num(value, 2)} 小时`;
}

/** [{key, label, count}] → 横向条形（数值最大的那条占满；tones 按 key 取配色） */
function distBars(entries, tones = {}) {
  const list = entries.filter((entry) => Number(entry.count) > 0);
  if (!list.length) return '<p class="ops-note">无</p>';
  const max = Math.max(...list.map((entry) => Number(entry.count)));
  const rows = list.map((entry) => {
    const width = ((Number(entry.count) / max) * 100).toFixed(1);
    return `<div class="report-bar-row">
        <span class="report-bar-label" title="${esc(entry.label)}">${esc(entry.label)}</span>
        <span class="report-bar-track"><span class="report-bar-fill ${tones[entry.key] || ''}" style="width:${width}%"></span></span>
        <b>${esc(entry.count)}</b>
      </div>`;
  });
  return `<div class="report-bars">${rows.join('')}</div>`;
}

/** {key: count} + 文案表 → [{key, label, count}]，顺序由 order 决定，没登记的排在后面 */
function labeledCounts(counts, labels, order = []) {
  return Object.entries(counts || {})
    .map(([key, count]) => ({ key, label: labels[key] || key, count }))
    .sort((a, b) => {
      const ia = order.indexOf(a.key);
      const ib = order.indexOf(b.key);
      return (ia < 0 ? order.length : ia) - (ib < 0 ? order.length : ib);
    });
}

export class ReportView {
  constructor(root, { admin, onToast }) {
    this.admin = admin;
    this.onToast = onToast;
    this.el = { body: root.getElementById('report-body'), sub: root.getElementById('report-sub') };
    this.range = DEFAULT_WINDOW;
    // 对象明细的两个视图状态：「只看有不可用记录的」（默认开：报表先看出了问题的）、「展开全部」
    this.onlyDown = { devices: true, hosts: true };
    this.expanded = { devices: false, hosts: false, links: false };
    this.data = null;
    // 请求序号：慢响应回来时如果用户已经切了窗口，就丢弃，避免数据和页签对不上
    this.requestSeq = 0;
    this.el.body?.addEventListener('click', (event) => this._onClick(event));
    this.el.body?.addEventListener('change', (event) => this._onChange(event));
  }

  // ------------------------------------------------------------------ //
  // 数据
  // ------------------------------------------------------------------ //
  async refresh() {
    const body = this.el.body;
    if (!body) return;
    const seq = ++this.requestSeq;
    body.innerHTML = '<div class="table-empty">正在生成报表…</div>';
    if (this.el.sub) this.el.sub.textContent = '—';
    try {
      const data = await this.admin.fetchOpsReport(this.range);
      if (seq !== this.requestSeq) return;
      this.data = data || {};
      this._render();
    } catch (error) {
      if (seq !== this.requestSeq) return;
      body.innerHTML = `<div class="table-empty">报表生成失败：${esc(error?.message || error)}</div>`;
    }
  }

  // ------------------------------------------------------------------ //
  // 交互
  // ------------------------------------------------------------------ //
  _onClick(event) {
    const button = event.target.closest('[data-report-action]');
    if (!button || button.disabled) return undefined;
    const action = button.dataset.reportAction;
    if (action === 'window') {
      const range = button.dataset.value;
      if (!WINDOWS.some(([key]) => key === range) || range === this.range) return undefined;
      this.range = range;
      this.expanded = { devices: false, hosts: false, links: false };
      this.refresh();
      return undefined;
    }
    if (action === 'refresh') {
      this.refresh();
      return undefined;
    }
    if (action === 'expand') {
      const key = button.dataset.key;
      if (key in this.expanded) {
        this.expanded[key] = !this.expanded[key];
        this._render();
      }
      return undefined;
    }
    if (action === 'export') return this._exportMarkdown();
    return undefined;
  }

  _onChange(event) {
    const key = event.target.dataset.reportFilter;
    if (!key || !(key in this.onlyDown)) return;
    this.onlyDown[key] = event.target.checked;
    this.expanded[key] = false;
    this._render();
  }

  async _exportMarkdown() {
    this.onToast?.('正在导出报表…');
    try {
      const response = await fetch(
        `${API_BASE}/api/reports/ops/export.md?window=${encodeURIComponent(this.range)}`,
        { headers: { Accept: 'text/markdown', ...authHeaders() } },
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `ops-report-${this.range}-${new Date().toISOString().slice(0, 10)}.md`;
      link.click();
      URL.revokeObjectURL(url);
      this.onToast?.('报表已下载');
    } catch (error) {
      this.onToast?.(`导出失败：${error?.message || error}`, 'error');
    }
    return undefined;
  }

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //
  _metric(label, value, tone, hint) {
    return `<div class="ops-metric ${tone || ''}">
        <span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(hint)}</small>
      </div>`;
  }

  _render() {
    const report = this.data || {};
    const obs = report.observation || {};
    const devices = report.devices || {};
    const hosts = report.hosts || {};
    const incidents = report.incidents || {};
    const coverage = obs.coverage || {};
    const observed = obs.observed_hours || {};

    const slaTone = incidents.sla_compliance == null ? '' : incidents.sla_compliance < 100 ? 'bad' : '';
    const unresolvedTone = incidents.unresolved_critical ? 'bad' : incidents.unresolved ? 'warn' : '';
    const coverageTone = coverage.device == null ? '' : coverage.device < LOW_COVERAGE ? 'warn' : '';

    this.el.body.innerHTML = `
      <div class="page-toolbar report-toolbar">
        ${WINDOWS.map(([key, label]) => `<button type="button" class="page-filter ${key === this.range ? 'active' : ''}" data-report-action="window" data-value="${key}">${label}</button>`).join('')}
        <span class="ops-spacer"></span>
        <button type="button" class="btn mini" data-report-action="refresh">刷新</button>
        <button type="button" class="btn mini" data-report-action="export">导出 Markdown</button>
      </div>
      <div class="ops-metrics report-metrics">
        ${this._metric('设备平均可用率', pct(devices.average), availClass(devices.average), `共 ${devices.total ?? 0} 台 · ${devices.with_downtime ?? 0} 台出现过不可用`)}
        ${this._metric('主机平均可用率', pct(hosts.average), availClass(hosts.average), `共 ${hosts.total ?? 0} 台 · ${hosts.with_downtime ?? 0} 台出现过不可用`)}
        ${this._metric('SLA 达成率', pct(incidents.sla_compliance), slaTone, `MTTA ${fmtMinutes(incidents.mtta_minutes)} · MTTR ${fmtMinutes(incidents.mttr_minutes)}`)}
        ${this._metric('未结故障单', String(incidents.unresolved ?? 0), unresolvedTone, `窗口内新建 ${incidents.total ?? 0} 张 · 严重未结 ${incidents.unresolved_critical ?? 0} 张`)}
        ${this._metric('观测覆盖率（设备）', pct(coverage.device, 1), coverageTone, `观测 ${fmtHours(observed.device)} / 共 ${num(obs.calendar_hours ?? 0, 1)} 小时`)}
      </div>
      ${this._renderNotes(report.notes)}
      <div class="report-grid">
        ${this._renderCoverageCard(obs)}
        ${this._renderIncidentCard(incidents)}
        ${this._renderEntityCard('devices', devices, obs)}
        ${this._renderEntityCard('hosts', hosts, obs)}
        ${this._renderEntityCard('links', report.links || {}, obs)}
        ${this._renderChangeAlertCard(report.changes || {}, report.alerts || {})}
        ${this._renderOpsCard(report.maintenance || {}, report.access || {})}
      </div>`;

    const activeWindow = WINDOWS.find(([key]) => key === this.range) || WINDOWS[0];
    if (this.el.sub) {
      this.el.sub.textContent = `${activeWindow[1]} · 生成于 ${report.generated_at_iso || '—'}`;
    }
  }

  /** 口径说明 + 这份报表的局限：提醒级标黄，放在最显眼的位置 */
  _renderNotes(notes) {
    const list = Array.isArray(notes) ? notes : [];
    if (!list.length) return '';
    const items = list.map((note) => {
      const text = typeof note === 'string' ? note : note?.text;
      const warn = typeof note === 'object' && note !== null && note.level === 'warning';
      return `<p class="report-note ${warn ? 'warn' : ''}">${esc(text)}</p>`;
    });
    return `<div class="report-notes">${items.join('')}</div>`;
  }

  _renderCoverageCard(obs) {
    const series = Array.isArray(obs.series) ? obs.series : [];
    const daily = Number(obs.calendar_hours || 24) > 24;
    const bucketMinutes = daily ? 1440 : 60;
    const totalDown = ['devices', 'hosts', 'links']
      .reduce((sum, key) => sum + Number(this.data?.[key]?.downtime_minutes || 0), 0);
    return `<section class="ops-card report-card">
      <div class="ops-card-head"><h3>观测覆盖与不可用</h3><span class="ops-muted">${daily ? '按天' : '按小时'}</span></div>
      ${this._strip('设备观测', series, 'device', bucketMinutes, fmtHours(obs.observed_hours?.device))}
      ${this._strip('主机观测', series, 'host', bucketMinutes, fmtHours(obs.observed_hours?.host))}
      ${this._strip('不可用', series, 'down', bucketMinutes, fmtMinutes(totalDown))}
      <p class="ops-note">浅色柱是该时段里平台实际采到数据的时间占比，空档说明平台没在采（停机 / PT 关闭 / NC 不可达），不计入可用率；红色柱是各对象的不可用时长合计。</p>
    </section>`;
  }

  /** 一条时间条：label + 一排柱子 + 汇总值，下面标首尾时间 */
  _strip(label, series, kind, bucketMinutes, valueText) {
    const maxDown = Math.max(0, ...series.map((item) => Number(item.downtime_minutes || 0)));
    const columns = series.map((item) => {
      let ratio;
      let title;
      if (kind === 'down') {
        const minutes = Number(item.downtime_minutes || 0);
        ratio = maxDown > 0 ? minutes / maxDown : 0;
        title = `${item.label}：不可用 ${fmtMinutes(minutes)}`;
      } else {
        const minutes = Number(item.observed_minutes?.[kind] || 0);
        ratio = minutes / bucketMinutes;
        title = `${item.label}：观测 ${fmtMinutes(minutes)}`;
      }
      // 有数据但很矮的柱子也留一点高度，否则 1 分钟的观测在图上根本看不见
      const height = ratio > 0 ? Math.max(ratio * 100, 8) : 0;
      return `<i class="report-col ${kind === 'down' ? 'down' : ''}" style="--h:${height.toFixed(1)}%" title="${esc(title)}"></i>`;
    });
    const first = series[0]?.label || '';
    const last = series.length > 1 ? series[series.length - 1].label : '';
    return `<div class="report-strip">
        <span class="report-strip-label">${esc(label)}</span>
        <div class="report-strip-bars" role="img" aria-label="${esc(`${label}的时间分布`)}">${columns.join('')}</div>
        <span class="report-strip-value">${esc(valueText)}</span>
        <span></span>
        <div class="report-strip-axis"><span>${esc(first)}</span><span>${esc(last)}</span></div>
        <span></span>
      </div>`;
  }

  _renderIncidentCard(incidents) {
    const bySeverity = labeledCounts(incidents.by_severity, incidents.severity_labels || {}, [
      'critical', 'warning', 'info',
    ]);
    const byCategory = labeledCounts(incidents.by_category, incidents.category_labels || {})
      .sort((a, b) => Number(b.count) - Number(a.count));
    const review = incidents.unreviewed
      ? `${incidents.unreviewed} 张已解决的单待复盘`
      : '已解决的单都已复盘';
    const items = incidents.action_items_total
      ? ` · 改进项 ${incidents.action_items_total} 条，未完成 ${incidents.action_items_open} 条`
      : '';
    return `<section class="ops-card report-card">
      <div class="ops-card-head"><h3>故障单与复盘</h3><span class="ops-muted">统计窗口内建的单</span></div>
      <dl class="report-facts">
        <div><dt>新建</dt><dd>${esc(incidents.total ?? 0)}</dd></div>
        <div><dt>已解决</dt><dd>${esc(incidents.resolved ?? 0)}</dd></div>
        <div><dt>未结</dt><dd class="${incidents.unresolved_critical ? 'bad' : incidents.unresolved ? 'warn' : ''}">${esc(incidents.unresolved ?? 0)}</dd></div>
        <div><dt>超时升级</dt><dd>${esc(incidents.escalated ?? 0)}</dd></div>
        <div><dt>SLA 违约</dt><dd class="${incidents.sla_breached ? 'bad' : ''}">${esc(incidents.sla_breached ?? 0)}</dd></div>
        <div><dt>SLA 达成率</dt><dd class="report-facts-pct">${esc(pct(incidents.sla_compliance))}</dd></div>
      </dl>
      <p class="ops-note">MTTA ${esc(fmtMinutes(incidents.mtta_minutes))} · MTTR ${esc(fmtMinutes(incidents.mttr_minutes))}；未结的单里严重 ${esc(incidents.unresolved_critical ?? 0)} 张</p>
      <h4 class="report-subhead">按级别</h4>
      ${distBars(bySeverity, SEVERITY_TONES)}
      <h4 class="report-subhead">复盘类别 <small class="ops-muted">已保存 ${esc(incidents.postmortems_saved ?? 0)} 份</small></h4>
      ${incidents.postmortems_saved ? distBars(byCategory) : '<p class="ops-note">还没有保存过复盘。</p>'}
      <p class="ops-note">${esc(review)}${esc(items)}</p>
    </section>`;
  }

  /** 一类对象的可用率明细；链路没有"当前清单"，只列出现过中断的 */
  _renderEntityCard(key, block, obs) {
    const rows = Array.isArray(block.rows) ? block.rows : [];
    const filterable = key !== 'links';
    const filtered = filterable ? rows.filter((row) => !this.onlyDown[key] || row.downtime_minutes > 0) : rows;
    const shown = this.expanded[key] ? filtered : filtered.slice(0, ROW_LIMIT);
    const scope = ENTITY_SCOPES[key];
    const sufficient = obs.sufficient?.[scope] !== false;

    let table;
    if (!rows.length) {
      table = `<div class="table-empty">${
        key === 'links' ? '统计窗口内没有链路中断记录。' : '统计窗口内没有这类对象的数据。'
      }</div>`;
    } else if (!filtered.length) {
      table = '<div class="table-empty">统计窗口内没有不可用记录。</div>';
    } else {
      const bodyRows = shown.map((row) => `<tr>
          <td class="report-entity-name" title="${esc(row.id)}">${esc(row.name)}${
            // 链路没有"当前清单"可比（present 为 null），不标；只有清单里找不到的对象才标
            row.present === false ? ' <small class="ops-muted">（已不在清单）</small>' : ''
          }</td>
          <td><span class="badge-cell ${availClass(row.availability)}">${esc(pct(row.availability))}</span>${
            row.availability == null ? ' <small class="ops-muted">观测不足</small>' : ''
          }</td>
          <td class="report-num">${row.downtime_minutes > 0 ? esc(fmtMinutes(row.downtime_minutes)) : '—'}</td>
        </tr>`);
      table = `<table class="data-table ops-table report-entity-table">
          <thead><tr><th>对象</th><th>可用率</th><th>不可用</th></tr></thead>
          <tbody>${bodyRows.join('')}</tbody>
        </table>`;
    }

    const summary = block.inventory === false
      ? `${rows.length} 条出现过中断 · 累计 ${fmtMinutes(block.downtime_minutes)}`
      : `平均 ${pct(block.average)} · ${block.with_downtime ?? 0} / ${rows.length} 出现过不可用 · 累计 ${
        fmtMinutes(block.downtime_minutes)
      }`;
    const checkbox = filterable
      ? `<label class="report-check"><input type="checkbox" data-report-filter="${key}" ${
        this.onlyDown[key] ? 'checked' : ''
      }>只看有不可用记录的</label>`
      : '';
    const expand = filtered.length > ROW_LIMIT
      ? `<button type="button" class="btn mini" data-report-action="expand" data-key="${key}">${
        this.expanded[key] ? '收起' : `展开全部 ${filtered.length} 条`
      }</button>`
      : '';
    const foot = checkbox || expand ? `<div class="report-card-foot">${checkbox}${expand}</div>` : '';
    return `<section class="ops-card report-card">
      <div class="ops-card-head"><h3>${ENTITY_TITLES[key]}</h3><span class="ops-muted">${esc(summary)}</span></div>
      ${sufficient ? '' : `<p class="ops-note">这类对象的观测时长不足 ${esc(
        num(obs.min_observed_minutes ?? 10, 0)
      )} 分钟，暂不给出可用率数字。</p>`}
      ${table}${foot}
    </section>`;
  }

  _renderChangeAlertCard(changes, alerts) {
    const byStatus = labeledCounts(changes.by_status, changes.status_labels || {}, CHANGE_ORDER);
    const bySeverity = labeledCounts(alerts.by_severity, alerts.severity_labels || {}, [
      'critical', 'warning', 'info',
    ]);
    const byType = labeledCounts(alerts.by_type, alerts.type_labels || {})
      .sort((a, b) => Number(b.count) - Number(a.count));
    const flaps = Array.isArray(alerts.top_flaps) ? alerts.top_flaps.slice(0, 3) : [];
    // 窗口内一次都没有的小节只写一句话，不摆一排"无"
    const changeBody = changes.total
      ? `${distBars(byStatus, CHANGE_TONES)}
         <p class="ops-note">失败 ${esc(changes.failed ?? 0)} 次 · 已回滚 ${esc(changes.rolled_back ?? 0)} 次 · 回滚失败 ${
           esc(changes.rollback_failed ?? 0)
         } 次</p>`
      : '<p class="ops-note">统计窗口内没有变更。</p>';
    const alertBody = alerts.total
      ? `${distBars(bySeverity, SEVERITY_TONES)}
         ${distBars(byType)}
         <p class="ops-note">当前仍活跃 ${esc(alerts.active_now ?? 0)} 条${
           alerts.complete === false
             ? ` · 告警明细只保留 ${esc(alerts.retention_days)} 天，以上只覆盖保留期内的部分`
             : ''
         }</p>
         ${
           flaps.length
             ? `<h4 class="report-subhead">抖动最多</h4>
                <ul class="report-list">${flaps
                  .map((item) => `<li><span title="${esc(item.dedup_key || '')}">${esc(item.title)}</span><b>${esc(item.count)} 次</b></li>`)
                  .join('')}</ul>`
             : ''
         }`
      : '<p class="ops-note">统计窗口内没有告警。</p>';
    return `<section class="ops-card report-card">
      <div class="ops-card-head"><h3>变更</h3><span class="ops-muted">窗口内共 ${esc(changes.total ?? 0)} 次</span></div>
      ${changeBody}
      <div class="ops-card-head report-subhead"><h3>告警</h3><span class="ops-muted">窗口内共 ${
        esc(alerts.total ?? 0)
      } 条</span></div>
      ${alertBody}
    </section>`;
  }

  _renderOpsCard(maintenance, access) {
    return `<section class="ops-card report-card wide">
      <div class="report-ops-grid">
        <div>
          <div class="ops-card-head"><h3>维护窗口</h3></div>
          <dl class="report-facts">
            <div><dt>窗口内生效</dt><dd>${esc(maintenance.windows ?? 0)} 个</dd></div>
            <div><dt>合计时长</dt><dd>${esc(num(maintenance.hours ?? 0, 2))} 小时</dd></div>
            <div><dt>对可用率的影响</dt><dd class="report-facts-text">不计不可用</dd></div>
          </dl>
          <p class="ops-note">维护窗口内被抑制的告警是计划内的事，不算不可用；数据照采，观测时长照记。</p>
        </div>
        <div>
          <div class="ops-card-head"><h3>访问控制</h3></div>
          <dl class="report-facts">
            <div><dt>被拒绝的操作</dt><dd class="${access.rejected ? 'warn' : ''}">${esc(access.rejected ?? 0)} 次</dd></div>
            <div><dt>其中没过门禁</dt><dd class="${access.denied ? 'bad' : ''}">${esc(access.denied ?? 0)} 次</dd></div>
            <div><dt>详见</dt><dd class="report-facts-text">审计日志</dd></div>
          </dl>
          <p class="ops-note">被拒 = 策略 / 校验没通过的写请求；没过门禁 = 跨站来源或令牌不对，请求没进业务逻辑。</p>
        </div>
      </div>
    </section>`;
  }
}
