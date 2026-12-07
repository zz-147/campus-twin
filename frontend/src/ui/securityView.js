/**
 * 安全事件整页：资产基线 / 非法接入 / 位置变化 / IP 冲突 / ARP·DDoS 演练。
 *
 * 数据来源说明：
 * - 非法接入、位置变化、IP 冲突来自 NC /host 的真实 MAC/IP/端口数据；
 * - ARP 欺骗、DDoS 为仿真演练（PT 无 ARP/DAI 日志与接口计数器），
 *   事件会带 source=simulator，页面明确标“仿真”，不冒充真实抓包。
 */
const TYPE_LABELS = {
  security_rogue_host: '非法接入',
  security_host_changed: '接入位置异常',
  security_ip_conflict: 'IP 冲突',
  security_arp_spoof: 'ARP 欺骗演练',
  security_ddos: 'DDoS 演练',
};

const STATUS_LABELS = {
  known: '白名单',
  pending: '待确认',
  ignored: '已忽略',
};

const SEVERITY_LABELS = {
  critical: '严重',
  warning: '警告',
  info: '提示',
};

const esc = (value) =>
  String(value ?? '—').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

function fmtTime(value) {
  if (!value) return '—';
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return '—';
  const date = new Date(seconds * 1000);
  return Number.isFinite(date.getTime())
    ? date.toLocaleTimeString('zh-CN', { hour12: false })
    : '—';
}

export class SecurityView {
  constructor(root, { admin, onToast } = {}) {
    this.admin = admin;
    this.onToast = onToast;
    const byId = (id) => root.getElementById(id);
    this.el = {
      sub: byId('security-sub'),
      known: byId('sec-known'),
      pending: byId('sec-pending'),
      active: byId('sec-active'),
      sim: byId('sec-sim'),
      alertsBody: byId('security-alerts-body'),
      assetsBody: byId('security-assets-body'),
      refresh: byId('btn-security-refresh'),
      arpIp: byId('sec-arp-ip'),
      arpMac: byId('sec-arp-mac'),
      ddosDevice: byId('sec-ddos-device'),
      ddosIf: byId('sec-ddos-if'),
      arpBtn: byId('btn-sec-arp'),
      ddosBtn: byId('btn-sec-ddos'),
      resetBtn: byId('btn-sec-sim-reset'),
    };
    this._loading = false;
    this.el.refresh?.addEventListener('click', () => this.refresh());
    this.el.arpBtn?.addEventListener('click', () => this._injectArp());
    this.el.ddosBtn?.addEventListener('click', () => this._injectDdos());
    this.el.resetBtn?.addEventListener('click', () => this._resetSimulation());
    this.el.assetsBody?.addEventListener('click', (event) => {
      const button = event.target.closest('button[data-action]');
      if (!button) return;
      this._assetAction(button.dataset.mac, button.dataset.action);
    });
    // 页面停留时每 5 秒跟随采集轮次刷新（演练告警在下一轮出现）
    setInterval(() => {
      if (document.body.dataset.view === 'security') this.refresh();
    }, 5000);
  }

  async refresh() {
    if (!this.admin || this._loading) return;
    this._loading = true;
    try {
      const [overview, assets] = await Promise.all([
        this.admin.securityOverview(),
        this.admin.securityAssets({ status: 'all', limit: 500 }),
      ]);
      this._renderOverview(overview);
      this._renderAssets(assets?.items || []);
    } catch (error) {
      this.onToast?.(`安全事件加载失败：${error?.message || error}`, 'error');
    } finally {
      this._loading = false;
    }
  }

  _renderOverview(overview) {
    const assets = overview?.assets || {};
    const alerts = overview?.alerts || {};
    const simulated = Array.isArray(overview?.simulated) ? overview.simulated : [];
    if (this.el.known) this.el.known.textContent = String(assets.known ?? 0);
    if (this.el.pending) this.el.pending.textContent = String(assets.pending ?? 0);
    if (this.el.active) this.el.active.textContent = String(alerts.count ?? 0);
    if (this.el.sim) this.el.sim.textContent = String(simulated.length);
    if (this.el.sub) {
      this.el.sub.textContent = `${assets.total ?? 0} 台资产 · ${alerts.count ?? 0} 条活跃安全事件 · ${simulated.length} 个演练事件`;
    }
    this._renderAlerts(alerts.items || []);
  }

  _renderAlerts(items) {
    if (!this.el.alertsBody) return;
    if (!items.length) {
      this.el.alertsBody.innerHTML = '<tr><td colspan="5" class="table-empty">暂无活跃安全事件</td></tr>';
      return;
    }
    this.el.alertsBody.innerHTML = items
      .map((item) => {
        const typeLabel = TYPE_LABELS[item.alert_type] || item.alert_type;
        const source = item.source === 'simulator' ? '仿真' : '真实';
        return `<tr>
          <td>${esc(typeLabel)}</td>
          <td>${esc(item.title)}</td>
          <td>${esc(SEVERITY_LABELS[item.severity] || item.severity)}</td>
          <td>${esc(source)}</td>
          <td>${esc(fmtTime(item.observed_at))}</td>
        </tr>`;
      })
      .join('');
  }

  _renderAssets(items) {
    if (!this.el.assetsBody) return;
    if (!items.length) {
      this.el.assetsBody.innerHTML = '<tr><td colspan="6" class="table-empty">暂无资产基线（等待首轮 /host 采集）</td></tr>';
      return;
    }
    this.el.assetsBody.innerHTML = items
      .map((asset) => {
        const status = String(asset.status || 'pending');
        const statusLabel = STATUS_LABELS[status] || status;
        const access = [asset.device_name, asset.interface].filter(Boolean).join(' / ') || '—';
        const baseline = [asset.device_name, asset.interface, asset.ip].filter(Boolean).join(' / ');
        const current = [asset.last_device_name, asset.last_interface, asset.last_ip]
          .filter(Boolean)
          .join(' / ');
        const location =
          current && current !== baseline
            ? `<div class="ops-muted">当前：${esc(current)}</div>`
            : '';
        const actions = [
          status !== 'known'
            ? `<button type="button" class="btn small ghost" data-action="confirm" data-mac="${esc(asset.mac)}">确认</button>`
            : '',
          status !== 'ignored'
            ? `<button type="button" class="btn small ghost danger" data-action="ignore" data-mac="${esc(asset.mac)}">忽略</button>`
            : '',
        ].join('');
        return `<tr>
          <td>${esc(asset.hostname || '—')}${location}</td>
          <td>${esc(asset.mac)}</td>
          <td>${esc(asset.ip || '—')}</td>
          <td>${esc(access)}</td>
          <td><span class="security-status ${esc(status)}">${esc(statusLabel)}</span></td>
          <td>${actions || '—'}</td>
        </tr>`;
      })
      .join('');
  }

  async _assetAction(mac, action) {
    if (!mac || !action) return;
    try {
      if (action === 'confirm') {
        await this.admin.confirmSecurityAsset(mac);
        this.onToast?.(`已确认资产 ${mac}（下一轮检测清除对应告警）`);
      } else if (action === 'ignore') {
        await this.admin.ignoreSecurityAsset(mac);
        this.onToast?.(`已忽略资产 ${mac}`);
      }
      await this.refresh();
    } catch (error) {
      this.onToast?.(`资产操作失败：${error?.message || error}`, 'error');
    }
  }

  async _injectArp() {
    const hostIp = String(this.el.arpIp?.value || '').trim();
    const fakeMac = String(this.el.arpMac?.value || '').trim();
    if (!hostIp || !fakeMac) {
      this.onToast?.('请填写目标 IP 与伪造 MAC', 'warn');
      return;
    }
    try {
      await this.admin.injectSecurityArpSpoof({ host_ip: hostIp, fake_mac: fakeMac, seconds: 300 });
      this.onToast?.('已注入 ARP 欺骗演练，下一轮检测生成告警');
      await this.refresh();
    } catch (error) {
      this.onToast?.(`演练注入失败：${error?.message || error}`, 'error');
    }
  }

  async _injectDdos() {
    const device = String(this.el.ddosDevice?.value || '').trim();
    const interfaceName = String(this.el.ddosIf?.value || '').trim();
    if (!device) {
      this.onToast?.('请填写演练设备', 'warn');
      return;
    }
    try {
      await this.admin.injectSecurityDdos({
        device,
        interface: interfaceName || null,
        seconds: 300,
      });
      this.onToast?.('已注入 DDoS 演练，下一轮检测生成告警');
      await this.refresh();
    } catch (error) {
      this.onToast?.(`演练注入失败：${error?.message || error}`, 'error');
    }
  }

  async _resetSimulation() {
    try {
      const result = await this.admin.resetSecuritySimulation();
      this.onToast?.(`已清除 ${result?.cleared ?? 0} 个演练事件`);
      await this.refresh();
    } catch (error) {
      this.onToast?.(`清除演练失败：${error?.message || error}`, 'error');
    }
  }
}
