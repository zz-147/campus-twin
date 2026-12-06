/**
 * 身份凭据：登录会话（Bearer）与服务令牌（X-API-Token）。
 *
 * 两种凭据并存，用途不同：
 * - **登录会话**：浏览器里用用户名 / 口令登录后，后端签发 HMAC 令牌；存 localStorage，
 *   所有写请求带 `Authorization: Bearer <token>`。会话自带角色，能通过管理员校验；
 * - **服务令牌**：部署时配置的 API_TOKEN，前端在控制台执行一次
 *   `localStorage.setItem('api_token', '<令牌>')` 后自动携带 `X-API-Token`；
 *   它只是"服务对服务"的凭据，不能管理账号（后端明确拒绝）。
 *
 * 两种都没有时，写请求在默认配置（AUTH_REQUIRED=true）下会被后端拒绝 401，
 * 页面会弹出登录框；GET 只读请求不受影响。
 */

const SESSION_KEY = 'campus_session';
const API_TOKEN_KEY = 'api_token';

function readStorage(key) {
  try {
    return String(localStorage.getItem(key) || '');
  } catch {
    return ''; // 隐私模式 / localStorage 不可用
  }
}

function writeStorage(key, value) {
  try {
    if (value === null || value === undefined || value === '') localStorage.removeItem(key);
    else localStorage.setItem(key, String(value));
  } catch {
    /* 忽略：存不下就只在当前页面内存里用（下面有内存兜底） */
  }
}

/** 内存兜底：localStorage 不可用时至少让当前页面登录态可用 */
let memorySession = null;

// --------------------------------------------------------------------------- //
// 会话
// --------------------------------------------------------------------------- //
/** 当前登录会话（{token, username, role, role_label, display_name, expires_at}）；未登录返回 null。 */
export function getSession() {
  const raw = readStorage(SESSION_KEY);
  if (!raw) return memorySession;
  try {
    const session = JSON.parse(raw);
    if (!session || typeof session !== 'object' || !session.token) return memorySession;
    // 本地先判过期，避免每次请求才被后端拒绝
    if (session.expires_at && Number(session.expires_at) * 1000 <= Date.now()) {
      clearSession();
      return null;
    }
    return session;
  } catch {
    return memorySession;
  }
}

/** 保存登录会话（登录成功后调用）。 */
export function setSession(session) {
  if (!session?.token) {
    clearSession();
    return null;
  }
  memorySession = session;
  writeStorage(SESSION_KEY, JSON.stringify(session));
  notifyChanged();
  return session;
}

/** 清除登录会话（退出登录 / 改密后旧令牌失效 / 后端判定过期）。 */
export function clearSession() {
  memorySession = null;
  writeStorage(SESSION_KEY, '');
  notifyChanged();
}

/** 当前登录用户信息；未登录返回 null。 */
export function sessionUser() {
  const session = getSession();
  if (!session) return null;
  return {
    username: String(session.username || ''),
    displayName: String(session.display_name || ''),
    role: String(session.role || 'viewer'),
    roleLabel: String(session.role_label || '只读'),
  };
}

/** 是否是管理员（用户管理页只对管理员显示）。 */
export function isAdmin() {
  return sessionUser()?.role === 'admin';
}

/** 登录态是否可用于写操作（admin / operator）。 */
export function canWrite() {
  const user = sessionUser();
  return Boolean(user && user.role !== 'viewer');
}

function notifyChanged() {
  try {
    window.dispatchEvent(new CustomEvent('campus-auth-changed'));
  } catch {
    /* 非浏览器环境（测试）忽略 */
  }
}

// --------------------------------------------------------------------------- //
// 服务令牌（兼容旧部署）
// --------------------------------------------------------------------------- //
/** 读取本地保存的服务令牌；localStorage 不可用（隐私模式等）时返回空串。 */
export function apiToken() {
  return readStorage(API_TOKEN_KEY);
}

// --------------------------------------------------------------------------- //
// 请求头
// --------------------------------------------------------------------------- //
/**
 * 身份请求头：有登录会话带 Bearer，有服务令牌带 X-API-Token（可同时存在）。
 * 供所有需要鉴权的请求（写操作、账号接口、导出）复用。
 */
export function authHeaders() {
  const headers = {};
  const token = getSession()?.token;
  if (token) headers.Authorization = `Bearer ${token}`;
  const legacy = apiToken();
  if (legacy) headers['X-API-Token'] = legacy;
  return headers;
}
