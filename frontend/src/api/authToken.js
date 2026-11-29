/**
 * 可选的写接口令牌（X-API-Token）。
 *
 * 后端 / Agent 配置了 API_TOKEN 环境变量后，所有写请求（POST/DELETE/PUT/PATCH）
 * 都必须携带该头，否则 401。部署方式：在浏览器控制台执行一次
 * `localStorage.setItem('api_token', '<令牌>')`，前端所有写请求自动携带；
 * 未配置时（默认开发/演示模式）不携带任何头，行为不变。
 */

/** 读取本地保存的令牌；localStorage 不可用（隐私模式等）时返回空串。 */
export function apiToken() {
  try {
    return String(localStorage.getItem('api_token') || '');
  } catch {
    return '';
  }
}

/** 有令牌才返回鉴权头，避免发送空值的头。 */
export function authHeaders() {
  const token = apiToken();
  return token ? { 'X-API-Token': token } : {};
}
