/**
 * 左侧导航切换出的整页视图：拓扑管理 / 设备管理 / 告警中心 / 巡检报告。
 *
 * - 视图切换由 main.js 通过 setActive(name) + body[data-view] 的 CSS 完成；
 *   AI 运维视图复用右侧信息坞展开为整页（main.js 里 hud.switchTab('ai')）。
 * - 数据都来自快照（snapshot.devices / topology / alerts）与 admin 客户端（巡检、
 *   告警操作），只在对应视图激活时刷新，避免后台无谓渲染。
 */
import { STATUS_META } from '../api/normalize.js';

/** 告警类型的中文文案（未收录的显示原始 type） */
const ALERT_TYPE_LABELS = {
  device_isolation: '设备隔离',
  host_down: '主机离线',
  device_unreachable: '设备不可达',
  device_offline: '设备离线',
  link_down: '链路中断',
  health_issue: '健康问题',
  metric_high: '指标超阈值',
  device_online: '设备上线',
  link_up: '链路恢复',
  security_rogue_host: '非法接入',
  security_host_changed: '接入位置异常',
  security_ip_conflict: 'IP 冲突',
  security_arp_spoof: 'ARP 欺骗演练',
  security_ddos: 'DDoS 演练',
};

const esc = (value) =>
  String(value ?? '—').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

function fmtTime(entry) {
  const raw = entry?.observedAtIso ?? entry?.observed_at_iso ?? entry?.observedAt ?? entry?.observed_at;
  if (!raw) return '—';
  if (typeof raw === 'string' && raw.includes('T')) return raw.slice(11, 19);
  const date = new Date(Number(raw) * 1000);
  return Number.isFinite(date.getTime()) ? date.toLocaleTimeString('zh-CN', { hour12: false }) : '—';
}

export class PageViews {
  constructor(root, handlers = {}) {
    const byId = (id) => root.getElementById(id);
    this.handlers = handlers;
    this.active = 'dashboard';
    this.alertFilter = 'active';
    this.el = {
      topologySub: byId('topology-sub'),
      topologyBody: byId('topology-tbody'),
      livePane: byId('topology-live-pane'),
      designPane: byId('topology-design-pane'),
      devicesSub: byId('devices-sub'),
      devicesBody: byId('devices-tbody'),
      alertsPageSub: byId('alerts-page-sub'),
      alertsPageList: byId('alerts-page-list'),
      inspectionBody: byId('inspection-body'),
      runInspection: byId('btn-run-inspection-page'),
      sections: Array.from(root.querySelectorAll('.page-view')),
      filters: Array.from(root.querySelectorAll('.page-filter')),
      navButtons: Array.from(root.querySelectorAll('.nav-btn')),
    };

    for (const button of this.el.filters) {
      button.addEventListener('click', () => {
        this.alertFilter = button.dataset.alertState || 'active';
        for (const item of this.el.filters) item.classList.toggle('active', item === button);
        this._alertsForce = true; // 过滤条件变了必须重绘
        if (this.lastSnapshot) this.refreshAlerts(this.lastSnapshot);
      });
    }
    this.el.runInspection?.addEventListener('click', () => this.handlers.onRunInspection?.());
    // 拓扑管理页签：实测链路（NC 采集表）/ 拓扑规划（画布编辑器）
    this.topologyTab = 'live';
    this.topologyTabs = Array.from(root.querySelectorAll('#topology-tabs .view-tab'));
    for (const tab of this.topologyTabs) {
      tab.addEventListener('click', () => this.setTopologyTab(tab.dataset.topologyTab));
    }
    for (const button of this.el.navButtons) {
      button.addEventListener('click', () => this.handlers.onViewChange?.(button.dataset.view));
    }
  }

  setTopologyTab(name) {
    this.topologyTab = name === 'design' ? 'design' : 'live';
    for (const tab of this.topologyTabs) {
      tab.classList.toggle('active', tab.dataset.topologyTab === this.topologyTab);
    }
    const live = this.el.livePane;
    const design = this.el.designPane;
    if (live) live.hidden = this.topologyTab !== 'live';
    if (design) design.hidden = this.topologyTab !== 'design';
    this.handlers.onTopologyTab?.(this.topologyTab);
  }

  setActive(name) {
    this.active = name;
    for (const section of this.el.sections) {
      section.classList.toggle('active', section.dataset.page === name);
    }
    for (const button of this.el.navButtons) {
      button.classList.toggle('active', button.dataset.view === name);
    }
  }

  /** 快照到达时只刷新当前激活的视图（dashboard 视图由 hud 负责，跳过） */
  refreshVisible(snapshot) {
    if (!snapshot) return;
    if (this.active === 'topology') this.refreshTopology(snapshot);
    if (this.active === 'devices') this.refreshDevices(snapshot);
    if (this.active === 'alerts') this.refreshAlerts(snapshot);
  }

  refreshTopology(snapshot) {
    if (!this.el.topologyBody) return;
    const links = snapshot?.topology?.links || [];
    const labelOf = new Map(
      (snapshot?.topology?.nodes || []).map((node) => [node.id, node.label || node.id]),
    );
    const deviceNameOf = new Map(
      (snapshot?.devices || []).map((device) => [device.id, device.hostname]),
    );
    const nameOf = (id) => deviceNameOf.get(id) || labelOf.get(id) || id;
    const up = links.filter((link) => link.up).length;
    if (this.el.topologySub) {
      this.el.topologySub.textContent = `${links.length} 条链路 · ${up} 条正常 · ${links.length - up} 条异常`;
    }
    this.el.topologyBody.innerHTML = links.length
      ? links
          .map((link) => {
            const ok = Boolean(link.up);
            return `<tr>
              <td>${esc(nameOf(link.source))}</td>
              <td>${esc(link.startPortName)}</td>
              <td>${esc(nameOf(link.target))}</td>
              <td>${esc(link.endPortName)}</td>
              <td><span class="badge-cell ${ok ? 'ok' : 'bad'}">${ok ? 'up' : esc(link.linkStatus || 'down')}</span></td>
            </tr>`;
          })
          .join('')
      : '<tr><td colspan="5" class="table-empty">暂无拓扑数据</td></tr>';
  }

  refreshDevices(snapshot) {
    if (!this.el.devicesBody) return;
    const devices = snapshot?.devices || [];
    const managed = devices.filter((device) => device.statusKind === 'managed').length;
    if (this.el.devicesSub) {
      this.el.devicesSub.textContent = `共 ${devices.length} 台 · ${managed} 台在线`;
    }
    this.el.devicesBody.innerHTML = devices.length
      ? devices
          .map((device) => {
            const meta = device.statusMeta || STATUS_META[device.statusKind] || { label: device.statusKind, css: '#829ab5' };
            const model = device.platformId || device.family || device.deviceType || '—';
            return `<tr>
              <td>${esc(device.hostname)}</td>
              <td>${esc(model)}</td>
              <td>${esc(device.managementIp)}</td>
              <td><span class="badge-cell" style="color:${meta.css}">${esc(meta.label)}</span></td>
              <td>${esc(device.collectionStatus || '—')}</td>
            </tr>`;
          })
          .join('')
      : '<tr><td colspan="5" class="table-empty">暂无设备数据</td></tr>';
  }

  refreshAlerts(snapshot) {
    this.lastSnapshot = snapshot;
    if (!this.el.alertsPageList) return;
    // 告警集没变化时跳过整段 DOM 重建（快照每 5 秒一次，告警低频变化）
    const version = snapshot?.alertsVersion;
    if (version && this._alertsVersion === version && !this._alertsForce) return;
    this._alertsVersion = version ?? null;
    this._alertsForce = false;
    const entries = (snapshot?.alerts || [])
      .filter((entry) => this.alertFilter === 'all' || entry.state === this.alertFilter);
    const activeCount = (snapshot?.alerts || []).filter((entry) => entry.state === 'active').length;
    if (this.el.alertsPageSub) {
      this.el.alertsPageSub.textContent =
        `当前视图：${this.alertFilter === 'all' ? '全部' : this.alertFilter === 'active' ? '活跃' : '已恢复'} · 活跃 ${activeCount} 条`;
    }
    this.el.alertsPageList.innerHTML = entries.length
      ? entries
          .map((entry) => {
            const actions =
              entry.state === 'active'
                ? '<button type="button" class="alert-clear-btn" data-page-action="silence" data-alert-id="' + esc(entry.id) + '">静默</button>'
                : '<button type="button" class="alert-clear-btn" data-page-action="delete" data-alert-id="' + esc(entry.id) + '">删除</button>';
            const stale = entry.staleSource ? ' <span class="badge-cell">NC 记录滞后</span>' : '';
            // 维护窗口内：告警照常入库，只是不通知、不自动建单（后端在告警上打标）
            const maintenance = entry.maintenance
              ? ` <span class="badge-cell warn">维护中${entry.maintenanceWindow ? `：${esc(entry.maintenanceWindow)}` : ''}</span>`
              : '';
            // 依赖抑制：上游设备故障中，这条衍生告警只展示不通知
            const suppressed = entry.suppressedBy
              ? ' <span class="badge-cell">上游故障抑制</span>'
              : '';
            const typeLabel = ALERT_TYPE_LABELS[entry.alertType] || entry.alertType;
            return `<li class="page-alert-item${entry.maintenance ? ' maintenance' : ''}">
              <span class="page-alert-sev ${esc(entry.severity)}">${esc(entry.severity)}</span>
              <span class="page-alert-main">
                <strong>${esc(entry.title)}</strong>
                <small>${esc(fmtTime(entry))} · ${esc(typeLabel)}${stale}${maintenance}${suppressed}</small>
              </span>
              ${actions}
            </li>`;
          })
          .join('')
      : '<li class="table-empty">当前过滤条件下没有告警</li>';
    for (const button of this.el.alertsPageList.querySelectorAll('[data-page-action]')) {
      button.addEventListener('click', () => {
        this.handlers.onAlertAction?.({
          action: button.dataset.pageAction,
          alertId: button.dataset.alertId,
        });
      });
    }
  }

  async refreshInspection(admin) {
    const body = this.el.inspectionBody;
    if (!body) return;
    body.innerHTML = '<div class="table-empty">正在加载最近巡检报告…</div>';
    try {
      const doc = await admin.inspectionLatest();
      // 历史下拉：最新 + 最近 10 份（按 generated_at 去重）
      const select = document.getElementById('inspection-history');
      if (select) {
        try {
          const history = await admin.fetchInspectionHistory();
          const seen = new Set();
          const options = ['<option value="">最新报告</option>'];
          for (const item of history.reports || []) {
            const key = String(item.generated_at);
            if (seen.has(key)) continue;
            seen.add(key);
            const label = `${new Date(key * 1000).toLocaleString('zh-CN', { hour12: false })} · ${item.trigger === 'manual' ? '手动' : '定时'}`;
            options.push(`<option value="${key}">${label}</option>`);
          }
          select.innerHTML = options.join('');
          select.hidden = options.length <= 1;
        } catch {
          select.hidden = true;
        }
        select.onchange = async () => {
          if (!select.value) return this.refreshInspection(admin);
          try {
            const doc = await admin.fetchInspectionReport(select.value);
            this._renderInspectionDoc(doc);
          } catch {
            body.innerHTML = '<div class="table-empty">这份历史报告读取失败</div>';
          }
        };
      }
      this._renderInspectionDoc(doc);
    } catch (error) {
      body.innerHTML = `<div class="table-empty">巡检报告加载失败：${esc(error?.message || error)}</div>`;
    }
  }

  _renderInspectionDoc(doc) {
    const body = this.el.inspectionBody;
    try {
      const report = doc?.report;
      if (!doc?.available || !report) {
        body.innerHTML = '<div class="table-empty">还没有巡检报告，点击右上角「立即巡检」生成</div>';
        return;
      }
      const devices = report.devices || {};
      const hosts = report.hosts || {};
      const alerts = report.alerts || {};
      const issues = report.issues || {};
      const collection = report.collection || {};
      const generated = report.generated_at
        ? new Date(report.generated_at * 1000).toLocaleString('zh-CN', { hour12: false })
        : '—';
      const flaps = (alerts.top_flaps || [])
        .map((item) => `${esc(item.title || item.dedup_key)} ×${item.count}`)
        .join('、');
      const ai = report.ai_summary || {};
      const aiList = (items) => (Array.isArray(items) && items.length
        ? `<ul>${items.map((item) => `<li>${esc(item)}</li>`).join('')}</ul>`
        : '');
      // 逐项检查表 + 健康得分：后端按固定口径逐项判定（pass / warn / fail），不靠大模型下结论
      const checks = Array.isArray(report.checks) ? report.checks : [];
      const hasScore = typeof report.score === 'number';
      const countOf = (status) => checks.filter((check) => check.status === status).length;
      const scoreBlock = !hasScore ? '' : `
        <div class="inspection-score">
          <div class="inspection-score-ring grade-${esc(String(report.grade || ''))}"><strong>${esc(report.score)}</strong><span>${esc(report.grade || '')}</span></div>
          <div class="inspection-score-meta">
            <div>${countOf('pass')} 项通过 · ${countOf('warn')} 项注意 · ${countOf('fail')} 项异常</div>
            <small>异常项扣全分、注意项扣半分，按权重折算成 0~100</small>
          </div>
        </div>`;
      const checksTable = !checks.length ? '' : `
        <div class="inspection-checks-head">逐项检查表</div>
        <table class="data-table inspection-checks">
          <thead><tr><th>检查项</th><th>类别</th><th>结果</th><th>说明</th></tr></thead>
          <tbody>${checks.map((check) => `
            <tr class="check-${esc(check.status)}">
              <td>${esc(check.title)}</td>
              <td>${esc(check.category)}</td>
              <td><span class="badge-cell ${check.status === 'pass' ? 'ok' : check.status === 'fail' ? 'bad' : 'warn'}">${esc(check.status_label || check.status)}</span></td>
              <td>${esc(check.detail)}</td>
            </tr>`).join('')}</tbody>
        </table>`;
      // AI 解读：后端生成报告时向 Agent 取的“结论 + 风险 + 建议”；没有这段就不渲染
      const aiBlock = ai.summary ? `
        <div class="inspection-ai">
          <div class="inspection-ai-head">AI 解读<span class="inspection-ai-engine">${ai.engine === 'llm' ? '大模型' : '规则模板'}</span></div>
          <div class="inspection-ai-text">${esc(ai.summary)}</div>
          ${(ai.risks || []).length ? `<div class="inspection-ai-label">风险</div>${aiList(ai.risks)}` : ''}
          ${(ai.actions || []).length ? `<div class="inspection-ai-label">建议</div>${aiList(ai.actions)}` : ''}
        </div>` : '';
      body.innerHTML = `
        <div class="page-head" style="margin:0 0 8px">
          <span class="page-sub">生成于 ${esc(generated)} · ${report.trigger === 'manual' ? '手动触发' : '定时巡检'}</span>
        </div>
        ${scoreBlock}
        ${checksTable}
        <table class="data-table">
          <tbody>
            <tr><th>设备</th><td>${devices.reachable}/${devices.total} 台在线 · 链路 ${devices.links}</td></tr>
            <tr><th>主机</th><td>${hosts.ok}/${hosts.total} 台可达</td></tr>
            <tr><th>告警</th><td>活跃 ${alerts.active} · 最近 24 小时 ${alerts.last24h} 条</td></tr>
            <tr><th>NC 问题</th><td>${issues.active} 条（其中 NC 记录滞后 ${issues.stale_source}）</td></tr>
            <tr><th>采集</th><td>${collection.stale ? '异常' : '正常'}（累计 ${collection.polls} 轮，失败 ${collection.collect_errors} 次）</td></tr>
            <tr><th>抖动最多</th><td>${flaps || '—'}</td></tr>
          </tbody>
        </table>
        <div class="inspection-summary">
          ${(report.summary || []).map((line) => `<div>· ${esc(line)}</div>`).join('')}
        </div>
        ${aiBlock}`;
    } catch (error) {
      body.innerHTML = `<div class="table-empty">巡检报告加载失败：${esc(error?.message || error)}</div>`;
    }
  }
}
