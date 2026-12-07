/**
 * 入口装配层。
 *
 * 数据流：
 *   后端 REST /api/* + WebSocket /ws
 *     → api/client.js（连接、重连、快照聚合）
 *     → api/normalize.js（字段归一化 / 状态分类 / W3 时间基准）
 *     → scene/items.js（楼栋归属 + 落位 + 活跃告警匹配）
 *     → scene/CampusScene.js（3D 渲染 + 点击聚焦）
 *     → ui/hud.js（顶部状态栏 / 告警列表 / 右侧信息坞）
 *
 * AI 通道（独立于大屏数据）：
 *   ui/aiPanel.js → api/agentClient.js → agent 服务 :8100（真实 DeepSeek）
 *   agent 不可用时只在 AI 页签提示“未连接”，不影响 3D 大屏与告警展示。
 *
 * 真实性约束：页面上的设备 / 主机 / 告警全部来自后端响应；
 * 后端不可用时显示“未连接”，只有用户手动打开“演示数据”开关才加载内置 mock，
 * 且界面会一直显示“演示数据 · 非真实采集”水印。
 */
import './styles.css';
import { API_BASE, DataClient } from './api/client.js';
import { authHeaders } from './api/authToken.js';
import { AGENT_BASE, AgentClient } from './api/agentClient.js';
import { AdminClient } from './api/adminClient.js';
import { buildAlertEntries, countActiveEntries } from './api/alertsView.js';
import { normalizeSnapshot, normalizeNotifyStatus } from './api/normalize.js';
import { demoBundle } from './api/mock.js';
import { buildSceneItems, summarizeSceneItems } from './scene/items.js';
import { fallbackSceneConfig } from './scene/sceneConfig.js';
import { CampusScene } from './scene/CampusScene.js';
import { Hud } from './ui/hud.js';
import { PageViews } from './ui/pageViews.js';
import { OpsViews } from './ui/opsViews.js';
import { TopologyDesigner } from './ui/topologyDesigner.js';
import { AiPanel } from './ui/aiPanel.js';
import { AuditView } from './ui/auditView.js';
import { ReportView } from './ui/reportView.js';
import { SecurityView } from './ui/securityView.js';
import { AuthUI } from './ui/auth.js';
import { UsersView } from './ui/usersView.js';
import { NewDevicesBanner } from './ui/newDevices.js';
import { PathPanel } from './ui/pathPanel.js';
import { ObservabilityPanel } from './ui/observability.js';
import { NotifySettings } from './ui/notifySettings.js';
import { confirmDialog } from './ui/dialog.js';

/** 页面运行态（不含任何设备数据；设备数据只在 snapshot 里） */
const state = {
  backendOnline: false,
  mockEnabled: false,
  demo: false,
  snapshot: null,
  items: [],
  itemsByKey: new Map(),
  liveAlerts: [],
  selectedKey: null,
  // W10：告警视图 / 根因分组 / 路径追踪 / 通知状态
  alertView: 'all',
  alertGroups: null,
  alertGroupsError: '',
  pathTrace: null,
  notifyStatus: null,
};

let scene = null;
let hud = null;
let client = null;
let aiPanel = null;
let agent = null;
let admin = null;
let newDeviceBanner = null;
let pathPanel = null;
let obsPanel = null;
let notifySettings = null;
let pageViews = null;
let opsViews = null;
let auditView = null;
let reportView = null;
let securityView = null;
let authUI = null;
let usersView = null;
let topologyDesigner = null;
let designConfigDevice = null;
let designAiActionId = null;

// --------------------------------------------------------------------------- //
// 启动
// --------------------------------------------------------------------------- //
function boot() {
  hud = new Hud(document, {
    onToggleRotate: (checked) => scene?.setAutoRotate(checked),
    onToggleMock: (checked) => setMockEnabled(checked),
    onRefresh: () => {
      hud.toast('正在刷新数据…');
      client?.refresh();
    },
    onResetView: () => scene?.resetView(),
    onDeselect: () => scene?.clearSelection(),
    onRosterPick: (key) => {
      const item = state.itemsByKey.get(key);
      if (item) scene?.selectItem(item.key);
    },
    onAlertDevice: (deviceName) => focusDeviceByName(deviceName),
    // W9：告警数据管理（删除/静默）+ 清空已恢复
    onAlertAction: (payload) => handleAlertAction(payload),
    onClearCleared: () => handleClearCleared(),
    // 智能巡检：立即巡检按钮
    onInspection: () => handleInspection(),
    // W10：告警视图切换 / 通知测试
    onAlertViewChange: (view) => setAlertView(view),
    onNotifyTest: () => handleNotifyTest(),
    // W16：通知设置对话框（飞书 Webhook 配置）
    onNotifyConfig: () => openNotifySettings(),
  });

  // 自动旋转默认关闭：7×24 挂着的大屏不该持续占用 GPU；用户的选择持久化
  try {
    const rotateToggle = document.getElementById('toggle-rotate');
    if (rotateToggle) {
      rotateToggle.checked = localStorage.getItem('autoRotate') === '1';
      rotateToggle.addEventListener('change', () => {
        try {
          localStorage.setItem('autoRotate', rotateToggle.checked ? '1' : '0');
        } catch {
          /* 忽略：隐私模式下 localStorage 可能不可用 */
        }
      });
      // 系统开启「减少动态效果」时强制关闭并锁死
      if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
        rotateToggle.checked = false;
        rotateToggle.disabled = true;
      }
    }
  } catch {
    /* 忽略 */
  }

  // 告警面板折叠状态恢复
  try {
    hud.setAlertsCollapsed(localStorage.getItem('alertsPanelCollapsed') === '1');
  } catch {
    /* 忽略 */
  }

  // 两个浮窗的隐藏状态恢复
  try {
    hud.setAlertsHidden(localStorage.getItem('alertsPanelHidden') === '1');
    hud.setDockHidden(localStorage.getItem('rightDockHidden') === '1');
  } catch {
    /* 忽略 */
  }

  admin = new AdminClient();
  // 左侧导航 + 整页视图（拓扑/设备/告警中心/巡检；AI 复用右侧信息坞展开）
  topologyDesigner = new TopologyDesigner({
    root: document,
    handlers: { onError: (message) => hud?.toast(message, 'error') },
  });
  bindTopologyDesigner();
  document.getElementById('btn-export-alerts')?.addEventListener('click', () => handleExportAlertsCsv());
  pageViews = new PageViews(document, {
    onViewChange: (view) => setView(view),
    onTopologyTab: (tab) => {
      if (tab === 'design') loadTopologyDesign();
    },
    onRunInspection: () => handleInspection(true),
    onAlertAction: (payload) => handleAlertAction(payload),
  });
  // 真实运维整页：变更管理（下发 / 回滚 / 纳管）+ 故障单（含维护窗口）
  opsViews = new OpsViews(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
    // 运维页写操作成功后重拉数据：维护窗口的增删改会反映到告警列表的“维护中”标注
    onDataChanged: () => client?.refresh(),
    // 故障单里的 device_id 是 NC 的设备 UUID，按当前快照换算成主机名显示
    deviceName: (deviceId) => {
      const target = String(deviceId || '').trim().toLowerCase();
      const device = (state.snapshot?.devices || []).find(
        (item) =>
          String(item.id).toLowerCase() === target ||
          String(item.hostname).toLowerCase() === target,
      );
      return device?.hostname || resolveDeviceName(deviceId);
    },
  });
  // 审计日志整页：所有写操作留痕（含被门禁拒绝的请求），可筛选 / 分页 / 导出
  auditView = new AuditView(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
  });
  // 运维报表整页：可用率 / 故障单 / 变更 / 告警 / 维护窗口 / 被拒请求，按 24 小时 / 7 天 / 30 天切换
  reportView = new ReportView(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
  });
  // 安全事件整页：资产基线 / 非法接入 / 位置变化 / IP 冲突 / ARP·DDoS 演练
  securityView = new SecurityView(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
  });
  // 登录 / 账号入口：顶部用户区；账号管理整页只对管理员显示
  authUI = new AuthUI(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
    onViewUsers: () => setView('users'),
    onChanged: (user) => {
      // 登录态变化时：停在账号页且已不是管理员 → 回大屏；仍是管理员则刷新列表
      if ((document.body.dataset.view || 'dashboard') !== 'users') return;
      if (user?.role === 'admin') usersView?.refresh();
      else setView('dashboard');
    },
  });
  usersView = new UsersView(document, {
    admin,
    onToast: (message, type) => hud?.toast(message, type),
  });
  authUI.init();
  setView('dashboard');
  // W16：通知设置对话框（懒创建 DOM；配置接口 404 时优雅降级）
  notifySettings = new NotifySettings(document, {
    onSave: (payload) => handleNotifyConfigSave(payload),
    onTest: () => handleNotifyDialogTest(),
    onChange: () => updateDebugStats(),
  });
  // AI 面板放大/还原与页签联动：切走 AI 页签或离开 AI 视图时自动还原，避免放大后回不去
  hud.onTabSwitch = (tabName) => {
    if (tabName !== 'ai') aiPanel?.setExpanded(false);
  };
  pathPanel = new PathPanel(document, {
    onTrace: (sourceIp, destIp) => handlePathTrace(sourceIp, destIp),
    onClear: () => handlePathClear(),
  });
  newDeviceBanner = new NewDevicesBanner(document, {
    onConfirm: (payload) => handleNewDeviceConfirm(payload),
    onRemove: (payload) => handleNewDeviceRemove(payload),
    onViewConfig: (payload) => handleNewDeviceConfig(payload),
  });

  hud.setLoading(true, '正在初始化数字孪生场景…', '正在构建 4 栋楼宇与设备标记');
  window.addEventListener('error', (event) => {
    hud?.setError(`前端脚本运行错误：${event.message || event.error}`);
  });
  window.addEventListener('unhandledrejection', (event) => {
    hud?.setError(`未处理的异步错误：${event.reason?.message || event.reason}`);
  });

  // AI 运维助手（独立服务 :8100，不阻塞 3D 大屏初始化）
  agent = new AgentClient();
  aiPanel = new AiPanel(document, {
    agent,
    onStatus: (status) => hud?.setAiStatus(status),
    onToast: (message, type) => hud?.toast(message, type),
    // W9：Agent action 执行成功后刷新告警/场景数据
    onDataChanged: () => {
      hud?.toast('数据已刷新');
      client?.refresh();
      // AI 确认卡片执行了故障单 / 变更类动作：停在运维页时同步刷新
      opsViews?.refreshIfVisible();
      // AI 生成的拓扑草案经确认保存后，刷新规划画布（画布页签可见时）
      if (pageViews?.topologyTab === 'design') loadTopologyDesign();
    },
  });

  // W15-P2：可观测性页签（懒加载，不阻塞主流程；接口未就绪时仅该页签降级）
  obsPanel = new ObservabilityPanel(document, {
    onLoad: (options) => loadObservabilityData(options),
    onLoadTrace: (traceId) => agent.trace(traceId),
    onChange: () => updateDebugStats(),
  });
  document.getElementById('tab-obs')?.addEventListener('click', () => {
    obsPanel.setCurrentConversation(aiPanel?.conversationId || null);
    obsPanel.load();
  });

  try {
    scene = new CampusScene(document.getElementById('scene-root'), {
      onSelect: (item) => {
        state.selectedKey = item.key;
        hud.hideTooltip(); // 选中后由右侧详情面板展示，悬浮提示收起
        hud.setSelectedItem(item, { focusTab: true });
        updateDebugStats();
      },
      onDeselect: () => {
        state.selectedKey = null;
        hud.setSelectedItem(null);
        updateDebugStats();
      },
      onHover: (item, event) => {
        if (item && event) hud.showTooltip(item, event);
        else hud.hideTooltip();
      },
    });
  } catch (error) {
    hud.setError(`3D 场景初始化失败（浏览器可能未启用 WebGL）：${error?.message || error}`);
    hud.setLoading(false);
    return;
  }

  scene.setAutoRotate(hud.isAutoRotateEnabled());
  hud.setLoading(true, '正在连接后端…', `API：${API_BASE}`);
  client = new DataClient({
    onSnapshot: handleSnapshot,
    onAlert: handleLiveAlert,
    onAlertsCleared: handleAlertsCleared,
    onConnection: handleConnection,
    onStatus: handleStatus,
  });
  client.start();

  // 楼栋在场景初始化时已经渲染；无论后端是否就绪，1.2s 后都收起加载遮罩
  setTimeout(() => hud.setLoading(false), 1200);

  // 浏览器控制台调试入口（只读 + 手动刷新，不影响页面逻辑）
  window.__campusTwin = {
    state,
    apiBase: API_BASE,
    agentBase: AGENT_BASE,
    refresh: () => client.refresh(),
    get scene() {
      return scene;
    },
    get ai() {
      return aiPanel;
    },
    get agent() {
      return agent;
    },
    get admin() {
      return admin;
    },
    get newDeviceBanner() {
      return newDeviceBanner;
    },
    get pathPanel() {
      return pathPanel;
    },
    get obsPanel() {
      return obsPanel;
    },
    get notifySettings() {
      return notifySettings;
    },
    get auth() {
      return authUI;
    },
    get usersView() {
      return usersView;
    },
  };

  updateDebugStats();
}

// --------------------------------------------------------------------------- //
// 数据回调
// --------------------------------------------------------------------------- //
function handleSnapshot(snapshot) {
  const wasDemo = state.demo;
  state.backendOnline = true;
  state.demo = Boolean(snapshot.demo);
  state.snapshot = snapshot;
  applySnapshot(snapshot);
  if (wasDemo && !state.demo) {
    hud.toast('后端已连接，已自动切回真实采集数据');
  }
}

function handleConnection({ online, changed, wsOpen, apiBase, error }) {
  const wasOnline = state.backendOnline;
  state.backendOnline = online;
  hud.setConnection({ online, wsOpen, apiBase, error });
  if (online) {
    hud.setError('');
    return;
  }
  if (!changed) return;
  if (state.mockEnabled) {
    activateDemo();
  } else if (!state.demo) {
    clearSceneData();
    if (wasOnline) hud.toast('后端连接中断，真实数据不可用', 'error');
  }
}

function handleLiveAlert(alert) {
  if (!alert) return;
  // W3：info 级是设备上线/新增链路的“一次性信息事件”，不进告警列表
  if (alert.state === 'info' || alert.severity === 'info') {
    hud.toast(`实时事件：${alert.title}`);
    return;
  }
  state.liveAlerts = [alert, ...state.liveAlerts.filter((item) => item.key !== alert.key)].slice(0, 30);
  if (state.snapshot && !state.demo) {
    refreshSceneFromSnapshot();
    renderAlertPanel();
  }
  hud.toast(`实时告警：${alert.title}`, alert.severity === 'critical' ? 'error' : 'warn');
}

/** W3：恢复事件被 pipeline 聚合为一条摘要（不再逐条刷屏） */
function handleAlertsCleared(summary) {
  if (!summary) return;
  const clearedKeys = new Set(
    (summary.items || []).map((item) => `alert:${item.dedup_key || item.dedupKey || ''}`),
  );
  state.liveAlerts = state.liveAlerts.filter((alert) => !clearedKeys.has(alert.key));
  if (state.snapshot && !state.demo) {
    refreshSceneFromSnapshot();
    renderAlertPanel();
  }
  hud.toast(summary.summary || `本轮清除 ${summary.count || 0} 条告警`, 'warn');
}

function handleStatus(status) {
  if (!status || !state.snapshot || state.demo) return;
  // 采集状态变化（如 NC 掉线变 stale）：只更新状态栏，不重建场景
  state.snapshot.stale = Boolean(status.stale);
  state.snapshot.collect.driver = status.driver || state.snapshot.collect.driver;
  if (status.detection) state.snapshot.detection = state.snapshot.detection || status.detection;
  if (status.hosts_observed_at) {
    state.snapshot.freshness.observedAtIso = status.hosts_observed_at;
  }
  hud.updateStats(state.snapshot, { demo: false });
  updateDebugStats();
}

// --------------------------------------------------------------------------- //
// 场景 / UI 数据应用
// --------------------------------------------------------------------------- //
function applySnapshot(snapshot) {
  // W9：先把配置驱动的楼栋应用到 3D 场景（配置变化时动态重建），再应用设备条目
  if (snapshot.sceneConfig?.buildings?.length) {
    scene.setBuildings(snapshot.sceneConfig.buildings);
  }
  state.items = buildSceneItems(snapshot, state.liveAlerts);
  state.itemsByKey = new Map(state.items.map((item) => [item.key, item]));
  scene.applyItems(state.items, snapshot.topology?.links || []);
  hud.setRosterItems(state.items);
  hud.updateStats(snapshot, { demo: state.demo });
  hud.setSceneMeta(snapshot.sceneMeta || {});
  hud.setNotifyStatus(snapshot.notifyStatus);
  hud.renderAlertTrend(snapshot.alertsTrend);
  pageViews?.refreshVisible(snapshot);
  state.notifyStatus = snapshot.notifyStatus || null;
  renderAlertPanel();
  hud.setSelectedItem(state.selectedKey ? state.itemsByKey.get(state.selectedKey) : null);
  hud.setDemo(state.demo);
  hud.setLoading(false);
  // W9：新设备（pending）提示条
  newDeviceBanner?.update(snapshot.pendingDevices || [], snapshot.sceneConfig?.buildings || []);
  // W10：路径追踪端点下拉 + 数据刷新后自动重绘路径（不重复拉镜头）
  pathPanel?.setEndpoints(state.items, snapshot.pendingDevices || []);
  if (state.pathTrace) scene.setPathTrace(state.pathTrace, { focus: false });
  // W10：分组视图下数据刷新后重新拉取根因分组
  if (state.alertView === 'groups') loadAlertGroups();
  updateDebugStats();
}

function refreshSceneFromSnapshot() {
  if (!state.snapshot) return;
  state.items = buildSceneItems(state.snapshot, state.liveAlerts);
  state.itemsByKey = new Map(state.items.map((item) => [item.key, item]));
  scene.applyItems(state.items, state.snapshot.topology?.links || []);
  hud.setRosterItems(state.items);
  if (state.selectedKey) {
    hud.setSelectedItem(state.itemsByKey.get(state.selectedKey) || null);
  }
  newDeviceBanner?.update(
    state.snapshot.pendingDevices || [],
    state.snapshot.sceneConfig?.buildings || [],
  );
  pathPanel?.setEndpoints(state.items, state.snapshot.pendingDevices || []);
  if (state.pathTrace) scene.setPathTrace(state.pathTrace, { focus: false });
  updateDebugStats();
}

/** 统一渲染告警列表（W3 生命周期统计 + 检测引擎 + W7.1 stale_source 语义 + W10 根因分组） */
function renderAlertPanel() {
  if (!state.snapshot) {
    hud.renderAlerts([], { active: 0, cleared: 0, detection: null });
    return;
  }
  const entries = buildAlertEntries(state.snapshot, state.liveAlerts, { resolveDeviceName });
  const summary = state.snapshot.alertsSummary || {};
  // 活跃数只认 active alerts（stale_source 的 issue 不计入）
  const activeFromEntries = countActiveEntries(entries);
  const meta = {
    active: Math.max(Number(summary.active) || 0, activeFromEntries),
    cleared: Number(summary.cleared) || 0,
    total: summary.total,
    detection: state.snapshot.detection,
  };
  hud.setAlertView(state.alertView);
  if (state.alertView === 'groups') {
    if (state.alertGroups) {
      hud.renderAlertGroups(state.alertGroups, entries, meta);
      hud.setGroupsHint(
        `根因分组 ${state.alertGroups.length} 组` +
          (state.alertGroups.some((group) => group.suppressed_count)
            ? ' · 被抑制成员灰显展示'
            : ''),
      );
    } else if (state.alertGroupsError) {
      // 分组接口未就绪/失败：降级显示普通告警列表，避免面板空白
      hud.setGroupsHint(state.alertGroupsError, 'warn');
      hud.renderAlerts(entries, meta);
    } else {
      hud.setGroupsHint('正在加载根因分组…');
      hud.renderAlerts(entries, meta);
    }
    return;
  }
  hud.setGroupsHint('');
  hud.renderAlerts(entries, meta);
}

/** W10：切换「全部 / 按根因分组」视图 */
function setAlertView(view) {
  state.alertView = view === 'groups' ? 'groups' : 'all';
  hud.setAlertView(state.alertView);
  if (state.alertView === 'groups') {
    state.alertGroups = null;
    state.alertGroupsError = '';
    hud.setGroupsHint('正在加载根因分组…');
    renderAlertPanel();
    loadAlertGroups();
  } else {
    hud.setGroupsHint('');
    renderAlertPanel();
  }
  updateDebugStats();
}

/** W10：拉取告警根因分组（GET /api/alerts/groups?state=active） */
async function loadAlertGroups() {
  if (!admin || state.demo) return;
  try {
    const data = await admin.alertGroups('active');
    state.alertGroups = Array.isArray(data?.groups) ? data.groups : [];
    state.alertGroupsError = '';
    if (state.alertView === 'groups') renderAlertPanel();
  } catch (error) {
    state.alertGroups = null;
    state.alertGroupsError =
      error?.kind === 'unsupported'
        ? '根因分组服务未就绪（后端 /api/alerts/groups 未上线）'
        : `根因分组加载失败：${error?.message || error}`;
    if (state.alertView === 'groups') renderAlertPanel();
  } finally {
    updateDebugStats();
  }
}

function clearSceneData() {
  state.snapshot = null;
  state.items = [];
  state.itemsByKey = new Map();
  state.selectedKey = null;
  state.demo = false;
  state.alertGroups = null;
  state.alertGroupsError = '';
  state.pathTrace = null;
  // 回到默认 4 栋楼布局（后端离线时不残留上次配置的场景）
  scene.setBuildings(fallbackSceneConfig().buildings);
  scene.applyItems([], []);
  scene.clearPath();
  pathPanel?.clearView();
  pathPanel?.setEndpoints([], []);
  hud.updateStats(null, { demo: false });
  hud.setSceneMeta({ source: 'fallback', version: 0, counts: { buildings: 4, devices: 0 } });
  hud.renderAlerts([], { active: 0, cleared: 0, detection: null });
  hud.setNotifyStatus(null);
  hud.setSelectedItem(null);
  hud.setDemo(false);
  hud.setGroupsHint('');
  newDeviceBanner?.update([], []);
  obsPanel?.reset();
  updateDebugStats();
}

// --------------------------------------------------------------------------- //
// 演示数据开关（默认关闭；仅后端离线时生效）
// --------------------------------------------------------------------------- //
function setMockEnabled(enabled) {
  state.mockEnabled = Boolean(enabled);
  if (state.mockEnabled && !state.backendOnline) {
    activateDemo();
  } else if (!state.mockEnabled && state.demo) {
    clearSceneData();
    hud.toast('已关闭演示数据');
  } else if (state.mockEnabled && state.backendOnline) {
    hud.toast('后端在线，当前展示真实采集数据；离线时将自动启用演示数据');
  }
}

function activateDemo() {
  const snapshot = normalizeSnapshot(demoBundle());
  state.snapshot = snapshot;
  state.demo = true;
  applySnapshot(snapshot);
  hud.toast('已切换到内置演示数据（非真实采集）', 'warn');
}

// --------------------------------------------------------------------------- //
// 告警列表 / 定位
// --------------------------------------------------------------------------- //
/** 告警里的 device_id 可能是设备/主机 UUID，用当前场景条目映射回主机名 */
function resolveDeviceName(deviceId) {
  const target = String(deviceId || '').trim().toLowerCase();
  if (!target) return '';
  const item = state.items.find(
    (candidate) =>
      String(candidate.id).toLowerCase() === target ||
      String(candidate.hostname).toLowerCase() === target,
  );
  return item ? item.hostname : deviceId;
}

function focusDeviceByName(deviceName) {
  const target = String(deviceName || '').trim().toLowerCase();
  if (!target) return;
  const item = state.items.find((candidate) => String(candidate.hostname).toLowerCase() === target);
  if (item) {
    scene.selectItem(item.key);
  } else {
    hud.toast(`设备「${deviceName}」不在当前设备快照中`, 'warn');
  }
}

// --------------------------------------------------------------------------- //
// W9：告警数据管理（删除 / 清空已恢复 / 静默，不依赖 Agent）
// --------------------------------------------------------------------------- //
function handleAdminError(error, actionLabel) {
  const detail = String(error?.detail || '').trim();
  if (error?.status === 401 || error?.kind === 'unauthorized') {
    // 未登录 / 会话过期：直接弹登录框，别让人只看到一个看不懂的 401
    authUI?.openLogin(true);
    hud.toast(`${actionLabel}失败：${detail || '请先登录'}`, 'warn');
    return;
  }
  if (error?.status === 403 || error?.kind === 'forbidden') {
    hud.toast(`${actionLabel}失败：${detail || '没有权限'}`, 'error');
    return;
  }
  if (error?.kind === 'unsupported') {
    hud.toast(`后端 W9 接口尚未就绪：${actionLabel}失败（404）`, 'warn');
  } else {
    hud.toast(`${actionLabel}失败：${detail || error?.message || error}`, 'error');
  }
}

async function handleAlertAction({ action, alertId } = {}) {
  if (!alertId) return;
  if (action === 'silence') {
    const confirmed = await confirmDialog({
      title: '静默活跃告警',
      message:
        '静默后该活跃告警不再提醒，但记录仍保留、故障不会被删除；如需恢复提醒请等待故障恢复。',
      confirmText: '静默',
    });
    if (!confirmed) return;
    try {
      await admin.silenceAlert(alertId);
      hud.toast('已静默该活跃告警');
      client.refresh();
    } catch (error) {
      handleAdminError(error, '静默告警');
    }
    return;
  }
  if (action !== 'delete') return;
  const confirmed = await confirmDialog({
    title: '删除已恢复告警',
    message: '将软删除该条已恢复告警（写入审计日志，10 秒内可撤销）。',
    confirmText: '删除',
    danger: true,
  });
  if (!confirmed) return;
  try {
    await admin.deleteAlert(alertId);
    hud.toast('已删除该条告警', 'info', {
      actionLabel: '撤销',
      duration: 10000,
      onAction: async () => {
        try {
          await admin.restoreAlert(alertId);
          hud.toast('已撤销删除');
          client.refresh();
        } catch (error) {
          handleAdminError(error, '撤销删除');
        }
      },
    });
    client.refresh();
  } catch (error) {
    handleAdminError(error, '删除告警');
  }
}

async function handleClearCleared() {
  const summary = state.snapshot?.alertsSummary || {};
  const clearedCount = Math.max(0, Number(summary.cleared) || 0);
  const confirmed = await confirmDialog({
    title: '清空已恢复告警',
    message: `将清空 ${clearedCount} 条已恢复告警（软删除并写入审计日志）。活跃告警不会被删除。`,
    confirmText: '清空已恢复',
    danger: true,
  });
  if (!confirmed) return;
  try {
    const result = await admin.clearClearedAlerts();
    hud.toast(`已清空 ${result?.deleted ?? clearedCount} 条已恢复告警`);
    client.refresh();
  } catch (error) {
    handleAdminError(error, '清空已恢复告警');
  }
}

// --------------------------------------------------------------------------- //
// 智能巡检：立即巡检（POST /api/inspection/run，通知开启时同时推送飞书卡片）
// --------------------------------------------------------------------------- //
// --------------------------------------------------------------------------- //
// 左侧导航：视图切换
// --------------------------------------------------------------------------- //
function setView(name) {
  const view = name || 'dashboard';
  const previous = document.body.dataset.view || 'dashboard';
  document.body.dataset.view = view;
  pageViews?.setActive(view);
  if (view === 'ai') {
    hud?.switchTab('ai');
    aiPanel?.setExpanded(true);
    // 清掉拖动/调大小留下的内联几何，让整页 CSS 生效（否则面板会缩在一侧）
    hud?.setDockPageMode(true);
    // 整页下历史会话是常驻左栏，进入时加载一次
    aiPanel?.ensureHistoryLoaded();
  } else if (previous === 'ai' && view !== 'ai') {
    aiPanel?.setExpanded(false);
    hud?.setDockPageMode(false);
  }
  if (view === 'alerts') pageViews?.refreshAlerts(state.snapshot);
  if (view === 'topology') pageViews?.refreshTopology(state.snapshot);
  if (view === 'devices') pageViews?.refreshDevices(state.snapshot);
  if (view === 'inspection') pageViews?.refreshInspection(admin);
  if (view === 'changes') opsViews?.refreshChanges();
  if (view === 'incidents') opsViews?.refreshIncidents();
  if (view === 'security') securityView?.refresh();
  if (view === 'audit') auditView?.refresh();
  if (view === 'reports') reportView?.refresh();
  if (view === 'users') usersView?.refresh();
}

async function handleInspection(fromPage = false) {
  if (state.demo) {
    hud.toast('演示数据模式下不执行巡检', 'warn');
    return;
  }
  hud.toast('正在巡检：聚合设备 / 主机 / 告警 / 采集状态…');
  try {
    const result = await admin.runInspection();
    const report = result?.report || {};
    const lines = report.summary || [];
    const aiSummary = report.ai_summary?.summary || '';
    if (!fromPage) {
      hud.toast(`巡检完成：${lines[0] || '报告已生成'}`, 'info');
      if (aiSummary) hud.toast(`AI 解读：${aiSummary}`);
      for (const line of (aiSummary ? lines.slice(1, 2) : lines.slice(1, 4))) hud.toast(line);
    }
    pageViews?.refreshInspection(admin);
  } catch (error) {
    handleAdminError(error, '巡检');
  }
}

// --------------------------------------------------------------------------- //
// 拓扑搭建助手：画布草案保存 / 生成配置 / 应用到 3D 场景（AI 草案共用同一画布）
// --------------------------------------------------------------------------- //
function bindTopologyDesigner() {
  document.getElementById('design-save')?.addEventListener('click', async () => {
    try {
      const result = await admin.saveTopologyDesign(topologyDesigner.getDesign(), { source: 'manual' });
      hud?.toast(`拓扑草案已保存（v${result?.version ?? '?'}）`);
      await loadTopologyDesign();
    } catch (error) {
      handleAdminError(error, '保存拓扑草案');
    }
  });

  document.getElementById('design-generate')?.addEventListener('click', async () => {
    try {
      const result = await admin.generateTopologyConfigs();
      topologyDesigner.load(result?.design, { sourceLabel: '已生成配置' });
      hud?.toast(`配置生成完成：${Object.keys(result?.design?.generated_configs || {}).length} 台设备`);
      openDesignConfigModal(result?.design);
    } catch (error) {
      handleAdminError(error, '生成配置');
    }
  });

  document.getElementById('design-apply')?.addEventListener('click', async () => {
    try {
      const result = await admin.applyTopologyDesign();
      hud?.toast(`已应用到 3D 场景：${result?.applied ?? 0} 台设备（pending，等 NC 发现）`);
      client?.refresh();
    } catch (error) {
      handleAdminError(error, '应用到场景');
    }
  });

  document.getElementById('design-clear')?.addEventListener('click', async () => {
    const confirmed = await confirmDialog({
      title: '清空拓扑草案',
      message: '将清空画布上的设计（不影响 3D 场景与真实网络）。继续？',
      confirmText: '清空',
      danger: true,
    });
    if (!confirmed) return;
    try {
      await admin.clearTopologyDesign();
      await loadTopologyDesign();
      hud?.toast('拓扑草案已清空');
    } catch (error) {
      handleAdminError(error, '清空拓扑草案');
    }
  });

  document.getElementById('design-config-close')?.addEventListener('click', () => {
    document.getElementById('design-config-modal')?.setAttribute('hidden', '');
  });

  // ---- 导出 / 导入 / 从实测导入 ----
  document.getElementById('design-export')?.addEventListener('click', () => {
    const design = topologyDesigner.getDesign();
    if (!design.devices?.length) {
      hud?.toast('画布是空的，没有可导出的设计', 'warn');
      return;
    }
    const blob = new Blob([JSON.stringify(design, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'topology-design.json';
    link.click();
    URL.revokeObjectURL(url);
    hud?.toast(`已导出设计（${design.devices.length} 台设备）——同学可再导入自己的画布`);
  });

  document.getElementById('design-import')?.addEventListener('click', () => {
    document.getElementById('design-import-file')?.click();
  });
  document.getElementById('design-import-file')?.addEventListener('change', async (event) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    try {
      const payload = JSON.parse(await file.text());
      if (topologyDesigner.importDesign(payload)) {
        hud?.toast(`已导入设计：${payload.devices.length} 台设备（检查后点「保存草案」生效）`);
      }
    } catch (error) {
      hud?.toast(`导入失败：${error?.message || '文件不是合法 JSON'}`, 'error');
    }
  });

  document.getElementById('design-import-live')?.addEventListener('click', () => {
    importDesignFromLive();
  });

  // ---- AI 拓扑规划助手（拓扑页内嵌；与 AI 运维面板共用同一 Agent 服务） ----
  document.getElementById('design-ai-send')?.addEventListener('click', () => {
    askDesignAi();
  });
  document.getElementById('design-ai-input')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      askDesignAi();
    }
  });
  document.getElementById('design-ai-confirm')?.addEventListener('click', async () => {
    if (!designAiActionId) return;
    const button = document.getElementById('design-ai-confirm');
    button.disabled = true;
    setDesignAiStatus('正在保存草案…');
    try {
      const result = await agent.confirmAction(designAiActionId);
      designAiActionId = null;
      document.getElementById('design-ai-result')?.setAttribute('hidden', '');
      setDesignAiStatus('草案已保存 ✓');
      hud?.toast('AI 拓扑草案已保存，画布已加载');
      await loadTopologyDesign();
    } catch (error) {
      setDesignAiStatus(`保存失败：${error?.message || error}`);
      button.disabled = false;
    }
  });
  document.getElementById('design-ai-cancel')?.addEventListener('click', () => {
    designAiActionId = null;
    document.getElementById('design-ai-result')?.setAttribute('hidden', '');
    setDesignAiStatus('已放弃该方案');
  });
  document.getElementById('design-config-copy')?.addEventListener('click', async () => {
    const configs = topologyDesigner.configs || {};
    const text = configs[designConfigDevice];
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      hud?.toast(`已复制 ${designConfigDevice} 的配置`);
    } catch {
      hud?.toast('复制失败：请手动选中配置文本复制', 'warn');
    }
  });
  document.getElementById('design-config-download')?.addEventListener('click', () => {
    const configs = topologyDesigner.configs || {};
    const names = Object.keys(configs);
    if (!names.length) return;
    const text = names
      .map((name) => `! ================ ${name} ================\n${configs[name]}`)
      .join('\n\n');
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'topology-configs.txt';
    link.click();
    URL.revokeObjectURL(url);
    hud?.toast(`已下载 ${names.length} 台设备的配置`);
  });
}

function setDesignAiStatus(text) {
  const el = document.getElementById('design-ai-status');
  if (el) el.textContent = text;
}

/** 拓扑页内嵌 AI 规划助手：一句话需求 -> 方案文本 + 确认保存草案。 */
async function askDesignAi() {
  const input = document.getElementById('design-ai-input');
  const question = (input?.value || '').trim();
  if (!question) {
    hud?.toast('先描述一下需求，例如：帮我设计一个两栋楼双核心带分校区的拓扑', 'warn');
    return;
  }
  if (designAiActionId) {
    hud?.toast('上一份方案还没处理（确认或放弃）', 'warn');
    return;
  }
  const send = document.getElementById('design-ai-send');
  if (send) send.disabled = true;
  setDesignAiStatus('AI 正在生成方案（15~40 秒）…');
  try {
    const data = await agent.chat(question);
    const action = (data.actions || []).find((item) => item.type === 'save_topology_draft');
    const resultEl = document.getElementById('design-ai-result');
    if (!action) {
      // 模型没给草案（如纯聊天）：只展示回答
      if (resultEl) resultEl.setAttribute('hidden', '');
      setDesignAiStatus(`回答完成（${Math.round((data.elapsedMs || 0) / 1000)} 秒），但没有生成设计草案`);
      const answerEl = document.getElementById('design-ai-answer');
      if (answerEl) {
        answerEl.textContent = data.answer || '（无回答）';
        resultEl?.removeAttribute('hidden');
        document.getElementById('design-ai-confirm')?.setAttribute('hidden', '');
      }
      return;
    }
    designAiActionId = action.id;
    const answerEl = document.getElementById('design-ai-answer');
    if (answerEl) answerEl.textContent = data.answer || '';
    document.getElementById('design-ai-confirm')?.removeAttribute('hidden');
    resultEl?.removeAttribute('hidden');
    setDesignAiStatus(`方案已生成（${Math.round((data.elapsedMs || 0) / 1000)} 秒），点下方确认保存`);
  } catch (error) {
    setDesignAiStatus(`生成失败：${error?.message || error}`);
    hud?.toast(`AI 规划失败：${error?.message || error}`, 'error');
  } finally {
    if (send) send.disabled = false;
  }
}

/** 把当前 NC 采集的实测拓扑反向转成设计稿（现网 -> 可编辑蓝图）。 */
function importDesignFromLive() {
  const snapshot = state.snapshot;
  const devices = snapshot?.devices || [];
  const hosts = snapshot?.hosts || [];
  const links = snapshot?.topology?.links || [];
  if (!devices.length) {
    hud?.toast('还没有实测拓扑数据（后端未连接或未采集）', 'warn');
    return;
  }
  const nameOfDevice = new Map(devices.map((d) => [d.id, d.hostname || d.id]));

  // 主机名 -> 角色（与配置生成器的校园网家族对齐；NC 控制器排除）
  const roleOfName = (hostname) => {
    const name = String(hostname || '');
    if (/^NC/i.test(name)) return null;
    if (/^SW-CORE/i.test(name)) return 'core';
    if (/^RTR-EDGE/i.test(name)) return 'edge';
    if (/^RTR-ISP/i.test(name)) return 'isp';
    if (/^RTR-BRANCH/i.test(name)) return 'branch';
    if (/^RTR-/i.test(name)) return 'edge';
    if (/^SW-/i.test(name)) return 'access';
    if (/^SRV-/i.test(name)) return 'server';
    if (/^AP-/i.test(name)) return 'ap';
    if (/^PC-/i.test(name)) return 'pc';
    return 'access';
  };

  const layerY = { edge: 80, isp: 80, branch: 160, core: 240, access: 400, pc: 520, server: 520, ap: 320 };
  const counters = {};
  const designDevices = [];
  const seenNames = new Set();
  const addDevice = (hostname, role, ip) => {
    if (!hostname || role == null || seenNames.has(hostname)) return;
    seenNames.add(hostname);
    counters[role] = (counters[role] || 0) + 1;
    designDevices.push({
      name: hostname,
      role,
      model: '',
      building_id: null,
      x: Math.min(60 + (counters[role] - 1) * 130, 940),
      y: layerY[role] ?? 400,
      vlans: [],
      access_vlan: null,
      ...(ip ? { mgmt_ip: ip } : {}),
    });
  };
  for (const device of devices) {
    addDevice(nameOfDevice.get(device.id), roleOfName(device.hostname || device.id), device.managementIp || device.management_ip);
  }
  const hostNameById = new Map();
  for (const host of hosts) {
    const hostname = host.hostname || host.id;
    hostNameById.set(host.id, hostname);
    addDevice(hostname, roleOfName(hostname), host.ip);
  }

  // 链路：设备间用实测拓扑；终端接其接入设备（hosts.connectedDeviceName）
  const designLinks = [];
  const seenLink = new Set();
  const pushLink = (a, b) => {
    if (!a || !b || a === b || !seenNames.has(a) || !seenNames.has(b)) return;
    const key = a < b ? `${a}~${b}` : `${b}~${a}`;
    if (seenLink.has(key)) return;
    seenLink.add(key);
    const roleA = roleOfName(a);
    const roleB = roleOfName(b);
    const routers = ['edge', 'isp', 'branch'];
    let type = 'trunk';
    if ((roleA === 'core' && routers.includes(roleB)) || (roleB === 'core' && routers.includes(roleA))) type = 'routed';
    if (routers.includes(roleA) && routers.includes(roleB)) type = 'routed';
    designLinks.push({ source: a, target: b, type });
  };
  for (const link of links) {
    pushLink(nameOfDevice.get(link.source), nameOfDevice.get(link.target));
  }
  for (const host of hosts) {
    pushLink(hostNameById.get(host.id), host.connectedDeviceName || host.connected_device_name);
  }

  const renamed = designDevices.filter((d) => !/^(PC|SW|SRV|AP|RTR|NC)-/.test(d.name)).length;
  if (!topologyDesigner.importDesign({
    buildings: [],
    devices: designDevices,
    links: designLinks,
    vlan_plan: [],
  })) return;
  setDesignAiStatus('');
  hud?.toast(
    `已从实测拓扑生成设计稿：${designDevices.length} 台设备 / ${designLinks.length} 条链路` +
    (renamed ? `（${renamed} 台命名不规范已保留原名，保存前请改名）` : '') +
    '——调整后点「保存草案」',
  );
}

async function handleExportAlertsCsv() {
  hud?.toast('正在导出告警 CSV…');
  try {
    const response = await fetch(`${API_BASE}/api/alerts/export.csv?limit=1000&state=all`, {
      headers: { Accept: 'text/csv', ...authHeaders() },
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `alerts-${new Date().toISOString().slice(0, 10)}.csv`;
    link.click();
    URL.revokeObjectURL(url);
    hud?.toast('告警 CSV 已下载');
  } catch (error) {
    hud?.toast(`导出失败：${error?.message || error}`, 'error');
  }
}

async function loadTopologyDesign() {
  if (!topologyDesigner) return;
  try {
    const design = await admin.fetchTopologyDesign();
    topologyDesigner.load(design);
  } catch (error) {
    handleAdminError(error, '加载拓扑草案');
  }
}

function openDesignConfigModal(design) {
  const modal = document.getElementById('design-config-modal');
  const list = document.getElementById('design-config-list');
  const view = document.getElementById('design-config-view');
  const warnings = document.getElementById('design-warnings');
  const configs = design?.generated_configs || {};
  const names = Object.keys(configs);
  if (!modal || !list || !names.length) return;
  const warnList = design?.warnings || [];
  const precheck = design?.precheck || null;
  if (warnings) {
    const lines = [];
    if (precheck) {
      const issues = precheck.issues || [];
      if (issues.length) {
        lines.push(`预检：${issues.filter((i) => i.level === 'error').length} 个错误 / ${issues.filter((i) => i.level === 'warning').length} 个提醒（对照 PT 已知陷阱）`);
        for (const issue of issues.slice(0, 6)) {
          lines.push(`· [${issue.level === 'error' ? '错误' : '提醒'}] ${issue.device}: ${issue.rule} — ${issue.message}`);
        }
      } else {
        lines.push(`预检：对照 ${Math.round((precheck.checked_rules || 0) / Math.max(1, names.length))} 条 PT 陷阱规则全部通过 ✓（生成器已内置规避）`);
      }
    }
    if (warnList.length) {
      lines.push(`设计提示（不影响生成）:\n${warnList.map((w) => `· ${w}`).join('\n')}`);
    }
    if (lines.length) {
      warnings.hidden = false;
      const hasIssue = precheck && (precheck.issues || []).length > 0;
      warnings.classList.toggle('has-issues', Boolean(hasIssue));
      warnings.textContent = lines.join('\n');
    } else {
      warnings.hidden = true;
    }
  }
  const sub = document.getElementById('design-config-sub');
  if (sub) sub.textContent = `共 ${names.length} 台设备`;
  list.innerHTML = names
    .map((name, index) =>
      `<button data-config-device="${name}" class="${index === 0 ? 'active' : ''}">${name}</button>`)
    .join('');
  list.querySelectorAll('[data-config-device]').forEach((button) => {
    button.addEventListener('click', () => showDesignConfig(button.dataset.configDevice, configs));
  });
  designConfigDevice = names[0];
  if (view) view.textContent = configs[names[0]] || '';
  modal.removeAttribute('hidden');
}

function showDesignConfig(name, configs) {
  designConfigDevice = name;
  const view = document.getElementById('design-config-view');
  if (view) view.textContent = configs[name] || '';
  const list = document.getElementById('design-config-list');
  for (const button of list?.querySelectorAll('[data-config-device]') || []) {
    button.classList.toggle('active', button.dataset.configDevice === name);
  }
}

// --------------------------------------------------------------------------- //
// W9：新设备确认 / 撤销（配置驱动场景自动发现）
// --------------------------------------------------------------------------- //
async function handleNewDeviceConfirm({ name, buildingId } = {}) {
  if (!name) return;
  const pending = (state.snapshot?.pendingDevices || []).find((device) => device.name === name);
  const buildings = state.snapshot?.sceneConfig?.buildings || [];
  // 推断出楼栋的设备按推断结果入楼；没推断出的才退到第一栋楼
  const targetBuildingId =
    buildingId ||
    pending?.buildingId ||
    pending?.inferredBuildingId ||
    buildings[0]?.id ||
    state.items.find((item) => item.hostname === name)?.buildingId;
  if (!targetBuildingId) {
    hud.toast('无法确定该设备所属楼栋，请先在提示条中选择楼栋', 'warn');
    return;
  }
  try {
    // 未推断出楼栋的设备：先写入楼栋位置（upsert），再确认
    if (!pending?.buildingId) {
      await admin.upsertBuildingDevice(targetBuildingId, {
        name,
        hostname: name,
        type: pending?.type || 'unknown',
        status: 'pending',
        ...(pending?.model ? { model: pending.model } : {}),
        ...(pending?.ip ? { ip: pending.ip } : {}),
      });
    }
    await admin.confirmSceneDevice(name);
    hud.toast(`已确认新设备「${name}」加入场景`);
    client.refresh();
  } catch (error) {
    handleAdminError(error, '确认新设备');
  }
}

async function handleNewDeviceRemove({ name } = {}) {
  if (!name) return;
  const confirmed = await confirmDialog({
    title: '撤销新设备',
    message: `将从场景配置中移除「${name}」。该操作会写入审计日志。`,
    confirmText: '撤销加入',
    danger: true,
  });
  if (!confirmed) return;
  try {
    await admin.removeSceneDevice(name);
    hud.toast(`已撤销新设备「${name}」`);
    client.refresh();
  } catch (error) {
    handleAdminError(error, '撤销新设备');
  }
}

function handleNewDeviceConfig({ name } = {}) {
  const pending = (state.snapshot?.pendingDevices || []).find((device) => device.name === name);
  if (!pending) return;
  console.info('[campus-twin] 新设备场景配置：', pending);
  hud.toast(`「${name}」场景配置已输出到浏览器控制台`);
}

// --------------------------------------------------------------------------- //
// W10：路径追踪 / 通知测试
// --------------------------------------------------------------------------- //
async function handlePathTrace(sourceIp, destIp) {
  if (!admin) return;
  pathPanel?.setLoading(true);
  try {
    const trace = await admin.pathTrace(sourceIp, destIp);
    if (!trace || trace.ok === false) {
      const message = trace?.error || '路径追踪失败（后端未返回有效路径）';
      state.pathTrace = null;
      scene.clearPath();
      pathPanel?.renderError(message);
      hud.toast(message, 'error');
      updateDebugStats();
      return;
    }
    state.pathTrace = trace;
    scene.setPathTrace(trace, { focus: true });
    pathPanel?.renderTrace(trace);
    const traceStatus = String(trace.trace_status || trace.status || 'complete').toLowerCase();
    hud.toast(
      traceStatus === 'complete'
        ? `路径追踪完成：${trace.hops?.length || 0} 跳，3D 场景已高亮`
        : '路径仅部分可达，已在 3D 场景标记断点',
      traceStatus === 'complete' ? 'info' : 'warn',
    );
    updateDebugStats();
  } catch (error) {
    state.pathTrace = null;
    scene.clearPath();
    const message =
      error?.kind === 'unsupported'
        ? '路径追踪服务未就绪（后端 /api/path-trace 未上线）'
        : `路径追踪失败：${error?.message || error}`;
    pathPanel?.renderError(message);
    hud.toast(message, 'error');
    updateDebugStats();
  }
}

function handlePathClear() {
  state.pathTrace = null;
  scene.clearPath();
  pathPanel?.clearView();
  updateDebugStats();
}

async function handleNotifyTest() {
  if (!admin) return;
  hud.setNotifyTestBusy(true);
  try {
    const result = await admin.notifyTest();
    const sent = result?.ok !== false && !result?.error;
    const message = sent
      ? result?.message || '测试通知已发送（Webhook 返回成功）'
      : `测试通知发送失败${result?.error ? `：${result.error}` : ''}`;
    hud.toast(message, sent ? 'info' : 'error');
    client?.refresh(); // 刷新通知状态（last_sent_at / sent_count）
  } catch (error) {
    const message =
      error?.kind === 'unsupported'
        ? '通知服务未就绪（后端 /api/notify/test 未上线）'
        : `发送测试通知失败：${error?.message || error}`;
    hud.toast(message, 'error');
  } finally {
    hud.setNotifyTestBusy(false);
  }
}

// --------------------------------------------------------------------------- //
// W16：通知设置对话框（飞书 Webhook 配置）
// --------------------------------------------------------------------------- //
function applyNotifyStatus(status) {
  if (!status) return;
  if (state.snapshot) state.snapshot.notifyStatus = status;
  state.notifyStatus = status;
  hud.setNotifyStatus(status);
}

async function openNotifySettings() {
  if (!notifySettings) return;
  // 先用最新快照打开，再异步拉一次 status 保证数据新鲜（404 时保留快照并提示）
  notifySettings.open(state.snapshot?.notifyStatus || state.notifyStatus || null);
  if (!admin) return;
  try {
    const raw = await admin.notifyStatus();
    const status = normalizeNotifyStatus(raw);
    if (status) {
      notifySettings.updateStatus(status, { syncForm: true });
      applyNotifyStatus(status);
    }
  } catch (error) {
    notifySettings.setHint(
      error?.kind === 'unsupported'
        ? '通知服务未就绪（GET /api/notify/status 不可用），仅可查看当前快照'
        : `通知状态刷新失败：${error?.message || error}`,
      'warn',
    );
  }
}

async function handleNotifyConfigSave(payload) {
  if (!admin || !notifySettings) return;
  notifySettings.setBusy(true, 'save');
  try {
    const result = await admin.notifyConfig(payload);
    const savedStatus = normalizeNotifyStatus(result?.status || result);
    notifySettings.clearWebhookInput();
    if (savedStatus) {
      notifySettings.updateStatus(savedStatus, { syncForm: true });
      applyNotifyStatus(savedStatus);
    }
    notifySettings.setResult('配置已保存，正在发送测试通知…', 'info');
    hud.toast('通知配置已保存');
    // 「保存并测试」：保存成功后立即发一条测试消息（失败只提示，不回滚配置）
    try {
      const testResult = await admin.notifyTest();
      const sent = testResult?.ok !== false && !testResult?.error;
      const testStatus = normalizeNotifyStatus(testResult?.status);
      if (testStatus) {
        notifySettings.updateStatus(testStatus);
        applyNotifyStatus(testStatus);
      }
      notifySettings.setResult(
        sent ? '配置已保存，测试通知发送成功' : '配置已保存，但测试通知发送失败',
        sent ? 'ok' : 'warn',
      );
      hud.toast(sent ? '配置已保存，测试通知已发送' : '配置已保存，测试通知发送失败', sent ? 'info' : 'error');
    } catch (testError) {
      const testMessage =
        testError?.kind === 'unsupported'
          ? '配置已保存，但测试通知接口未就绪'
          : `配置已保存，但测试通知失败：${testError?.message || testError}`;
      notifySettings.setResult(testMessage, 'warn');
      hud.toast(testMessage, 'warn');
    }
    client?.refresh();
  } catch (error) {
    const unsupported = error?.kind === 'unsupported';
    const message = unsupported
      ? '通知配置接口未就绪（后端 POST /api/notify/config 未上线），配置未保存'
      : `保存通知配置失败：${error?.message || error}`;
    notifySettings.setResult(message, unsupported ? 'warn' : 'error');
    hud.toast(message, unsupported ? 'warn' : 'error');
    // URL 不进 console：错误提示中仅使用后端给的 message，不含请求体
  } finally {
    notifySettings.setBusy(false);
    updateDebugStats();
  }
}

async function handleNotifyDialogTest() {
  if (!admin || !notifySettings) return;
  notifySettings.setBusy(true, 'test');
  try {
    const result = await admin.notifyTest();
    const sent = result?.ok !== false && !result?.error;
    const status = normalizeNotifyStatus(result?.status);
    if (status) {
      notifySettings.updateStatus(status);
      applyNotifyStatus(status);
    }
    notifySettings.setResult(
      sent ? '测试通知发送成功' : '测试通知发送失败',
      sent ? 'ok' : 'warn',
    );
    hud.toast(sent ? '测试通知已发送' : '测试通知发送失败', sent ? 'info' : 'error');
    client?.refresh();
  } catch (error) {
    const unsupported = error?.kind === 'unsupported';
    const message = unsupported
      ? '通知服务未就绪（POST /api/notify/test 未上线）'
      : `发送测试通知失败：${error?.message || error}`;
    notifySettings.setResult(message, unsupported ? 'warn' : 'error');
    hud.toast(message, unsupported ? 'warn' : 'error');
  } finally {
    notifySettings.setBusy(false);
    updateDebugStats();
  }
}

// --------------------------------------------------------------------------- //
// W15-P2：可观测性数据加载（metrics / traces / RAG；接口 404 时返回错误由面板降级）
// --------------------------------------------------------------------------- //
async function loadObservabilityData({ filterCurrent = false, conversationId = null } = {}) {
  if (!agent) return {};
  const targetConversation = filterCurrent ? conversationId : null;
  const [metricsResult, tracesResult, ragResult] = await Promise.allSettled([
    agent.metricsAgent(),
    targetConversation
      ? agent.traces({ conversationId: targetConversation, limit: 20 })
      : agent.traces({ limit: 20 }),
    agent.ragReport(),
  ]);
  const pick = (result) => (result.status === 'fulfilled' ? result.value : null);
  const pickError = (result) => (result.status === 'rejected' ? result.reason : null);
  const noConversation = filterCurrent && !targetConversation;
  return {
    metrics: pick(metricsResult),
    metricsError: pickError(metricsResult),
    traces: noConversation ? { count: 0, items: [] } : pick(tracesResult),
    tracesError: noConversation ? null : pickError(tracesResult),
    rag: pick(ragResult),
    ragError: pickError(ragResult),
    noConversation,
  };
}

// --------------------------------------------------------------------------- //
// 自测辅助：把场景/数据/AI 统计写进隐藏节点，便于 --dump-dom / 控制台核对
// --------------------------------------------------------------------------- //
function updateDebugStats() {
  const node = document.getElementById('dev-stats');
  if (!node) return;
  const objectStats = scene?.getObjectStats?.() || {};
  const pathStats = scene?.getPathStats?.() || {};
  const itemSummary = summarizeSceneItems(state.items, state.snapshot?.sceneConfig);
  const freshness = state.snapshot?.freshness || {};
  const sceneMeta = state.snapshot?.sceneMeta || {};
  const notify = state.snapshot?.notifyStatus || null;
  const streamDebug = aiPanel?.getStreamDebug?.() || null;
  const obsDebug = obsPanel?.getDebug?.() || null;
  const notifySettingsDebug = notifySettings?.getDebug?.() || null;
  const groupSuppressed = Array.isArray(state.alertGroups)
    ? state.alertGroups.reduce(
        (sum, group) => sum + (Number(group.suppressed_count) || (group.members || []).filter((m) => m.suppressed_by).length),
        0,
      )
    : 0;
  node.textContent = JSON.stringify({
    api: API_BASE,
    agentBase: AGENT_BASE,
    online: state.backendOnline,
    demo: state.demo,
    // W9：配置驱动场景统计（楼栋数不再是写死的 4）
    buildings: itemSummary.buildings,
    sceneSource: sceneMeta.source ?? 'fallback',
    sceneVersion: sceneMeta.version ?? 0,
    scenePendingDevices: (state.snapshot?.pendingDevices || []).length,
    pendingMarkers: objectStats.pendingMarkers ?? 0,
    highlightedMarkers: objectStats.highlightedMarkers ?? 0,
    buildingHighlighting: objectStats.buildingHighlighting ?? false,
    lastNewMarkers: objectStats.lastNewMarkers ?? 0,
    objects: objectStats.objects ?? null,
    nodes: objectStats.nodes ?? null,
    markers: objectStats.markers ?? null,
    links: objectStats.links ?? null,
    alertMarkers: objectStats.alertMarkers ?? null,
    devices: itemSummary.devices,
    hosts: itemSummary.hosts,
    controllers: itemSummary.controllers,
    pending: itemSummary.pending,
    source: state.snapshot?.source ?? null,
    stale: state.snapshot?.stale ?? null,
    capturedAt: state.snapshot?.capturedAtIso ?? null,
    observedAt: freshness.observedAtIso ?? null,
    snapshotAgeSeconds: freshness.snapshotAgeSeconds ?? null,
    alertsActive: state.snapshot?.alertsSummary?.active ?? 0,
    alertsCleared: state.snapshot?.alertsSummary?.cleared ?? 0,
    alertsTotal: state.snapshot?.alertsSummary?.total ?? 0,
    // W7.1：区分“真正的活跃 issue”和“NC 滞后（stale_source）issue”
    issuesTotal: state.snapshot?.issues?.length ?? 0,
    issuesActive: state.snapshot?.summary?.issuesActive ?? 0,
    issuesStale: state.snapshot?.summary?.issuesStale ?? 0,
    detectionEngine: state.snapshot?.detection?.engine ?? null,
    aiOnline: aiPanel?.status?.online ?? false,
    aiProvider: aiPanel?.status?.provider ?? null,
    aiModel: aiPanel?.status?.model ?? null,
    aiBusy: aiPanel?.isBusy?.() ?? false,
    aiConversationId: aiPanel?.conversationId ?? null,
    // W12：流式 SSE 指标（事件顺序 / token 拼接 / 停止 / 回退 / 引用）
    aiStreamEvents: streamDebug?.events?.join(',') ?? '',
    aiStreamStages: (streamDebug?.stages || []).map((stage) => stage.stage).join(','),
    aiStreamTokens: streamDebug?.tokensJoined?.length ?? 0,
    aiStreamChunks: streamDebug?.tokenChunks ?? 0,
    aiStreamStopped: Boolean(streamDebug?.stopped),
    aiStreamFallback: Boolean(streamDebug?.fallback),
    aiCitations: streamDebug?.citations ?? 0,
    // W15：可观测性页签
    obsLoaded: Boolean(obsDebug?.loaded),
    obsMetricsAvailable: Boolean(obsDebug?.metricsAvailable),
    obsTracesCount: obsDebug?.tracesCount ?? 0,
    obsRagAvailable: Boolean(obsDebug?.ragAvailable),
    obsExpanded: obsDebug?.expanded ?? 0,
    obsError: obsDebug?.error ?? '',
    // W10：路径追踪 / 告警根因分组 / 通知状态
    pathActive: Boolean(pathStats.active),
    pathHops: pathStats.hops ?? 0,
    pathBreakpoint: Boolean(pathStats.breakpoint),
    pathBreakpointDevice: pathStats.breakpointDevice ?? null,
    pathObjects: pathStats.objects ?? 0,
    pathLabels: pathStats.labels ?? 0,
    pathSourceIp: state.pathTrace?.source_ip ?? null,
    pathDestIp: state.pathTrace?.dest_ip ?? null,
    pathStatus: state.pathTrace?.trace_status ?? null,
    alertView: state.alertView,
    alertGroupsCount: Array.isArray(state.alertGroups) ? state.alertGroups.length : null,
    alertGroupsSuppressed: groupSuppressed,
    alertGroupsError: state.alertGroupsError || '',
    notifyAvailable: Boolean(notify?.available),
    notifyEnabled: Boolean(notify?.enabled),
    notifyType: notify?.type ?? null,
    notifySentCount: notify?.sentCount ?? null,
    notifyFailedCount: notify?.failedCount ?? null,
    notifyOnRecovery: Boolean(notify?.onRecovery),
    notifyLastPayloadKind: notify?.lastPayloadKind ?? null,
    // W16：通知设置对话框状态
    notifyConfigOpen: Boolean(notifySettingsDebug?.open),
    notifyConfigBusy: Boolean(notifySettingsDebug?.busy),
    notifyConfigAvailable: Boolean(notifySettingsDebug?.available),
    notifyConfigError: notifySettingsDebug?.error || '',
    selected: state.selectedKey,
    updatedAt: new Date().toISOString(),
  });
}

// --------------------------------------------------------------------------- //
try {
  boot();
} catch (error) {
  // 极端情况下（容器缺失等）保证页面有可读错误，而不是白屏
  const runtimeError = document.getElementById('runtime-error');
  if (runtimeError) {
    runtimeError.textContent = `初始化失败：${error?.message || error}`;
    runtimeError.classList.remove('hidden');
  }
  const loadingText = document.getElementById('loading-text');
  if (loadingText) loadingText.textContent = `初始化失败：${error?.message || error}`;
  console.error('[campus-twin] 初始化失败', error);
}
