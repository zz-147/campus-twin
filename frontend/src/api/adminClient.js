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
        response.status === 404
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

  fetchAudit(limit = 20) {
    return this._request(`/api/audit?limit=${encodeURIComponent(limit)}`);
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
}

export { API_BASE };
