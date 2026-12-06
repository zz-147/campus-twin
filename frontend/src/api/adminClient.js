/**
 * W9 数据管理客户端：告警删除/清空/静默/撤销、场景配置确认/删除/新增、审计查询。
 *
 * 所有写操作统一带 `X-Operator: web-ui` 头（后端审计用），接口路径遵循
 * docs/W9-Agent扩展设计.md；后端 W9 接口未就绪时抛 `kind='unsupported'` 的门槛错误，
 * 由 UI 提示“后端暂不支持”，不影响其它功能。
 */
import { API_BASE } from './client.js';
import { authHeaders } from './authToken.js';

const OPERATOR = 'web-ui';

export class AdminError extends Error {
  constructor(message, { kind = 'unknown', status = null, detail = '' } = {}) {
    super(message);
    this.name = 'AdminError';
    this.kind = kind;
    this.status = status;
    this.detail = detail;
  }
}

async function requestJson(url, { method = 'GET', body = null, timeoutMs = 8000, operator = OPERATOR } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      method,
      cache: 'no-store',
      signal: controller.signal,
      headers: {
        Accept: 'application/json',
        'X-Operator': operator,
        ...authHeaders(),
        ...(body !== null && body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      ...(body !== null && body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      let detail = '';
      if (payload && typeof payload.detail === 'string') detail = payload.detail;
      else if (payload && typeof payload.message === 'string') detail = payload.message;
      const kind =
        response.status === 401
          ? 'unauthorized'
          : response.status === 403
            ? 'forbidden'
            : response.status === 404
              ? 'unsupported'
              : response.status === 409
                ? 'conflict'
                : response.status === 422
                  ? 'invalid'
                  : response.status >= 500
                    ? 'server'
                    : 'http';
      throw new AdminError(
        `后端接口返回 ${response.status}${detail ? `：${detail}` : ''}`,
        { kind, status: response.status, detail },
      );
    }
    return payload ?? {};
  } catch (error) {
    if (error instanceof AdminError) throw error;
    if (error?.name === 'AbortError') throw new AdminError('请求超时', { kind: 'timeout' });
    throw new AdminError(`后端未连接：${error?.message || error}`, { kind: 'offline' });
  } finally {
    clearTimeout(timer);
  }
}

export class AdminClient {
  constructor({ baseUrl = API_BASE, operator = OPERATOR } = {}) {
    this.baseUrl = String(baseUrl || API_BASE).replace(/\/+$/, '');
    this.operator = operator;
  }

  _request(path, options = {}) {
    return requestJson(`${this.baseUrl}${path}`, { ...options, operator: this.operator });
  }

  // ---- 告警数据管理（不依赖 Agent） ----
  deleteAlert(alertId) {
    return this._request(`/api/alerts/${encodeURIComponent(alertId)}`, { method: 'DELETE' });
  }

  clearClearedAlerts({ before = null } = {}) {
    return this._request('/api/alerts/clear', {
      method: 'POST',
      body: before ? { scope: 'cleared', before } : { scope: 'cleared' },
    });
  }

  silenceAlert(alertId) {
    return this._request(`/api/alerts/${encodeURIComponent(alertId)}/silence`, {
      method: 'POST',
      body: {},
    });
  }

  restoreAlert(alertId) {
    return this._request(`/api/alerts/${encodeURIComponent(alertId)}/restore`, {
      method: 'POST',
      body: {},
    });
  }

  /**
   * 审计日志（时间倒序）。params 可选：limit / offset / family / operator / result /
   * since / until / q / action；空值不会拼进查询串。返回 {total, items, facets, families, labels}。
   */
  fetchAudit(params = {}) {
    const query = new URLSearchParams();
    Object.entries(params || {}).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== '') query.set(key, value);
    });
    const search = query.toString();
    return this._request(`/api/audit${search ? `?${search}` : ''}`);
  }

  // ---- 场景配置管理 ----
  fetchScene() {
    return this._request('/api/scene');
  }

  fetchPendingScene() {
    return this._request('/api/scene/pending');
  }

  addBuilding(building) {
    return this._request('/api/scene/buildings', { method: 'POST', body: building });
  }

  upsertBuildingDevice(buildingId, device) {
    return this._request(
      `/api/scene/buildings/${encodeURIComponent(buildingId)}/devices`,
      { method: 'POST', body: device },
    );
  }

  confirmSceneDevice(name) {
    return this._request(`/api/scene/devices/${encodeURIComponent(name)}/confirm`, {
      method: 'POST',
      body: {},
    });
  }

  removeSceneDevice(name) {
    return this._request(`/api/scene/devices/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    });
  }

  // ---- 智能巡检 ----
  /** 立即巡检：后端生成报告、落盘并推送通知 */
  runInspection() {
    return this._request('/api/inspection/run', { method: 'POST', body: {}, timeoutMs: 15000 });
  }

  /** 最近一份巡检报告（启动时从 data/inspection_latest.json 恢复） */
  inspectionLatest() {
    return this._request('/api/inspection');
  }

  // ---- W10：路径追踪 / 告警根因分组 / Webhook 通知 ----
  /** NC flow-analysis 可能要轮询 30s，前端超时放宽到 40s */
  pathTrace(sourceIp, destIp, { timeoutMs = 40000 } = {}) {
    return this._request('/api/path-trace', {
      method: 'POST',
      body: { source_ip: sourceIp, dest_ip: destIp },
      timeoutMs,
    });
  }

  alertGroups(state = 'active') {
    return this._request(`/api/alerts/groups?state=${encodeURIComponent(state)}`);
  }

  notifyStatus() {
    return this._request('/api/notify/status');
  }

  notifyTest(kind = 'test') {
    // task-33：/api/notify/test 支持 kind=test|recovery（默认 test，避免误发恢复通知）
    return this._request('/api/notify/test', {
      method: 'POST',
      body: { kind },
      timeoutMs: 20000,
    });
  }

  /**
   * W16/task-33：保存通知配置（Webhook URL / 类型 / 最低等级 / 恢复通知 / 启用）。
   * URL 只通过请求体传给后端，前端不打印、不回显明文。
   */
  notifyConfig(payload, { timeoutMs = 15000 } = {}) {
    return this._request('/api/notify/config', {
      method: 'POST',
      body: payload || {},
      timeoutMs,
    });
  }

  // ---- 安全事件：资产基线 + 非法接入/位置变化/IP 冲突 + 演练 ----
  securityOverview() {
    return this._request('/api/security/overview');
  }

  securityAssets({ status = 'all', limit = 200 } = {}) {
    return this._request(
      `/api/security/assets?status=${encodeURIComponent(status)}&limit=${encodeURIComponent(limit)}`,
    );
  }

  confirmSecurityAsset(mac) {
    return this._request(`/api/security/assets/${encodeURIComponent(mac)}/confirm`, {
      method: 'POST',
      body: {},
    });
  }

  ignoreSecurityAsset(mac) {
    return this._request(`/api/security/assets/${encodeURIComponent(mac)}/ignore`, {
      method: 'POST',
      body: {},
    });
  }

  injectSecurityArpSpoof(payload) {
    return this._request('/api/debug/security/arp-spoof', {
      method: 'POST',
      body: payload || {},
    });
  }

  injectSecurityDdos(payload) {
    return this._request('/api/debug/security/ddos', {
      method: 'POST',
      body: payload || {},
    });
  }

  resetSecuritySimulation() {
    return this._request('/api/debug/security/reset', { method: 'POST', body: {} });
  }

  fetchInspectionHistory() {
    return this._request('/api/inspection/history');
  }

  fetchInspectionReport(generatedAt) {
    return this._request(`/api/inspection/report?generated_at=${encodeURIComponent(generatedAt)}`);
  }

  resetScene() {
    return this._request('/api/scene/reset', { method: 'POST', body: {} });
  }

  // ---- 拓扑搭建助手（设计草案 → 生成配置 → 应用到场景） ----
  fetchTopologyDesign() {
    return this._request('/api/topology-design');
  }

  saveTopologyDesign(design, { source = 'manual' } = {}) {
    return this._request('/api/topology-design', {
      method: 'POST',
      body: { ...(design || {}), source },
    });
  }

  generateTopologyConfigs() {
    return this._request('/api/topology-design/generate', { method: 'POST', body: {} });
  }

  applyTopologyDesign() {
    return this._request('/api/topology-design/apply', { method: 'POST', body: {} });
  }

  clearTopologyDesign() {
    return this._request('/api/topology-design', { method: 'DELETE' });
  }

  // ---- 真实运维：变更闭环（下发 → 回读验证 → 不一致自动回滚） ----
  /** 当前能否下发变更、支持哪几类、不可用的原因 */
  changeCapabilities() {
    return this._request('/api/changes/capabilities', { timeoutMs: 15000 });
  }

  /** NC 当前保存的网络级设置（NTP / Syslog / NetFlow / DNS / AAA）+ 表单结构 */
  networkSettings() {
    return this._request('/api/changes/settings', { timeoutMs: 15000 });
  }

  /**
   * 下发网络级设置（合并语义，只传要改的字段）。
   * 成功返回变更记录（status=verified）；失败为 502，message 里带原因与回滚结果。
   */
  applyNetworkSettings(patch) {
    return this._request('/api/changes/settings', {
      method: 'POST',
      body: { patch: patch || {} },
      timeoutMs: 30000,
    });
  }

  /** 回滚一条变更：恢复为变更前的值并回读验证（后进先出） */
  rollbackChange(changeId) {
    return this._request(`/api/changes/${encodeURIComponent(changeId)}/rollback`, {
      method: 'POST',
      body: {},
      timeoutMs: 30000,
    });
  }

  /** 把设备加入 NC 纳管（后端会等 NC 完成发现，最长约 20 秒） */
  onboardDevice(ipAddress) {
    return this._request('/api/changes/onboard', {
      method: 'POST',
      body: { ip_address: ipAddress },
      timeoutMs: 40000,
    });
  }

  fetchChanges(limit = 50) {
    return this._request(`/api/changes?limit=${encodeURIComponent(limit)}`);
  }

  // ---- 真实运维：故障单 ----
  /** status 不传 = 全部；未处理传 'open,acknowledged' */
  fetchIncidents(status = '', limit = 100) {
    const query = status ? `?status=${encodeURIComponent(status)}&limit=${limit}` : `?limit=${limit}`;
    return this._request(`/api/incidents${query}`);
  }

  /** ack / assign / resolve / close / notes（body 见后端 schemas） */
  incidentAction(incidentId, action, body = {}) {
    return this._request(`/api/incidents/${encodeURIComponent(incidentId)}/${action}`, {
      method: 'POST',
      body,
    });
  }

  createIncident(payload) {
    return this._request('/api/incidents', { method: 'POST', body: payload });
  }

  // ---- 故障复盘（只有已解决 / 已关闭的单能复盘）----
  /** 复盘文档：{incident, facts（事实，后端现算）, review（判断）, categories} */
  fetchPostmortem(incidentId) {
    return this._request(`/api/incidents/${encodeURIComponent(incidentId)}/postmortem`);
  }

  /** 保存复盘的“判断”部分，返回完整文档 */
  savePostmortem(incidentId, review) {
    return this._request(`/api/incidents/${encodeURIComponent(incidentId)}/postmortem`, {
      method: 'POST',
      body: review,
    });
  }

  /** 生成复盘草稿（不保存）：{category, root_cause, what_went_well, what_went_wrong, action_items, engine, generated_at} */
  draftPostmortem(incidentId) {
    return this._request(`/api/incidents/${encodeURIComponent(incidentId)}/postmortem/draft`, {
      method: 'POST',
      body: {},
      timeoutMs: 30000, // 会调用大模型，比普通请求慢
    });
  }

  closeResolvedIncidents() {
    return this._request('/api/incidents/close-resolved', { method: 'POST', body: {} });
  }

  // ---- 运维报表（可用率 / 故障单 / 变更 / 告警 / 维护窗口 / 被拒请求；后端纯计算）----
  /** range 取 24h / 7d / 30d。返回 {window, period, observation, devices, hosts, links, incidents, changes, alerts, maintenance, access, summary, notes, tone} */
  fetchOpsReport(range = '7d') {
    return this._request(`/api/reports/ops?window=${encodeURIComponent(range)}`);
  }

  // ---- 真实运维：维护窗口（期间告警不通知、不自动建单） ----
  maintenanceWindows() {
    return this._request('/api/maintenance-windows');
  }

  saveMaintenanceWindow(payload, windowId = null) {
    return windowId
      ? this._request(`/api/maintenance-windows/${encodeURIComponent(windowId)}`, {
          method: 'PUT',
          body: payload,
        })
      : this._request('/api/maintenance-windows', { method: 'POST', body: payload });
  }

  deleteMaintenanceWindow(windowId) {
    return this._request(`/api/maintenance-windows/${encodeURIComponent(windowId)}`, {
      method: 'DELETE',
    });
  }

  // ---- 登录与账号（app/api_auth.py）----
  /** 用户名 / 口令换会话令牌；失败抛 AdminError（401 账号密码错、429 失败次数过多、403 停用） */
  login(username, password) {
    return this._request('/api/auth/login', {
      method: 'POST',
      body: { username, password },
    });
  }

  /** 当前登录身份；未登录返回 {authenticated:false}（不抛错） */
  me() {
    return this._request('/api/auth/me');
  }

  /** 自己改自己的密码；成功后旧会话立即失效 */
  changePassword(oldPassword, newPassword) {
    return this._request('/api/auth/change-password', {
      method: 'POST',
      body: { old_password: oldPassword, new_password: newPassword },
    });
  }

  /** 账号清单（管理员；含角色 / 停用状态，不含口令哈希） */
  fetchUsers() {
    return this._request('/api/users');
  }

  createUser(payload) {
    return this._request('/api/users', { method: 'POST', body: payload });
  }

  /** 更新账号：role / display_name / disabled 任选 */
  updateUser(username, patch) {
    return this._request(`/api/users/${encodeURIComponent(username)}`, {
      method: 'PUT',
      body: patch || {},
    });
  }

  /** 管理员重置某账号口令；该账号旧会话立即失效 */
  resetUserPassword(username, newPassword) {
    return this._request(`/api/users/${encodeURIComponent(username)}/password`, {
      method: 'POST',
      body: { new_password: newPassword },
    });
  }
}

export { API_BASE };
