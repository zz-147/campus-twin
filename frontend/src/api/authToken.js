/**
 * 身份凭据：登录会话（Bearer）。
 *
 * 浏览器用用户名 / 口令登录后，后端签发 HMAC 令牌存 localStorage；
 * 所有写请求（后端 + Agent）带 `Authorization: Bearer <token>`。
 *
 * Agent 侧收到 Authorization 后通过 contextvar 透传给后端做实际权限校验
 * （身份委托），因此前端不需要也不应该再部署 X-API-Token 之类的服务令牌。
 *
 * 没有登录会话时，默认配置（AUTH_REQUIRED=true）下写请求会被后端拒绝 401，
 * 页面弹出登录框；GET 只读请求不受影响。
 */

const SESSION_KEY = 'campus_session';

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
// 请求头
// --------------------------------------------------------------------------- //
/**
 * 身份请求头：仅带登录会话的 Bearer（身份委托已完成）。
 * 供所有需要鉴权的请求（写操作、账号接口、导出、Agent 对话/确认）复用。
 * Agent 侧从 Authorization 提取用户会话透传给后端，后端按真实角色校验。
 */
export function authHeaders() {
  const token = getSession()?.token;
  return token ? { Authorization: `Bearer ${token}` } : {};
}
