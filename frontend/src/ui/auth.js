/**
 * 登录 / 账号入口：顶部用户区 + 登录、改密、退出对话框。
 *
 * - 未登录：顶部显示「未登录 · 只读」，点击弹登录框；登录成功后会话存 localStorage，
 *   所有写请求自动带 `Authorization: Bearer`（见 api/authToken.js）。
 * - 已登录：顶部显示「显示名 · 角色」，点击可改自己的密码、退出；管理员多一个
 *   「账号管理」入口（切到整页视图 users）。
 * - 后端不可达时保留本地会话（只影响写操作，读数据本来就不需要登录）。
 * - 会话过期 / 被后端判定无效：调用方（main.js）拿到 401 后调用 openLogin(true)，
 *   这里会清掉本地会话再让重新登录。
 */
import {
  clearSession,
  getSession,
  sessionUser,
  setSession,
} from '../api/authToken.js';

const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

export class AuthUI {
  constructor(root, { admin, onToast, onChanged, onViewUsers } = {}) {
    this.root = root;
    this.admin = admin;
    this.onToast = onToast;
    this.onChanged = onChanged;
    this.onViewUsers = onViewUsers;
    this.overlay = null;
    this.mode = 'login';
    this.busy = false;
    this.el = { chip: root.getElementById('user-chip') };
    this.el.chip?.addEventListener('click', () => this.open());
    this.el.chip?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        this.open();
      }
    });
  }

  /** 启动时校验本地会话是否仍然有效（后端不可达时保留，不误清）。 */
  async init() {
    const session = getSession();
    if (session) {
      try {
        const me = await this.admin.me();
        if (!me?.authenticated) {
          clearSession();
        } else {
          // 后端返回最新的显示名 / 角色（管理员改过角色后无需重新登录也能看到）
          setSession({
            ...session,
            username: me.username || session.username,
            role: me.role || session.role,
            role_label: me.role_label || session.role_label,
            display_name: me.display_name || session.display_name,
            expires_at: me.expires_at || session.expires_at,
          });
        }
      } catch {
        /* 后端离线：保留本地会话，写操作时再提示 */
      }
    }
    this.render();
  }

  render() {
    const user = sessionUser();
    const chip = this.el.chip;
    if (chip) {
      chip.classList.toggle('logged-in', Boolean(user));
      chip.classList.toggle('admin', user?.role === 'admin');
      chip.setAttribute('role', 'button');
      chip.setAttribute('tabindex', '0');
      chip.title = user
        ? `${user.displayName || user.username}（${user.roleLabel}） · 点击管理账号`
        : '未登录（只读） · 点击登录';
      chip.innerHTML = user
        ? `<span class="user-chip-dot" aria-hidden="true"></span>
           <span class="user-chip-text">
             <strong>${esc(user.displayName || user.username)}</strong>
             <small>${esc(user.roleLabel)}</small>
           </span>`
        : `<span class="user-chip-dot" aria-hidden="true"></span>
           <span class="user-chip-text">
             <strong>未登录</strong>
             <small>只读</small>
           </span>`;
    }
    // 账号管理入口只对管理员显示（后端也会再校验一次）
    const navUsers = this.root.getElementById('nav-users');
    navUsers?.classList.toggle('hidden', user?.role !== 'admin');
    this.onChanged?.(user);
  }

  open() {
    if (sessionUser()) this._openAccount();
    else this.openLogin();
  }

  /** 打开登录框；expired=true 时先清掉失效会话并给出提示。 */
  openLogin(expired = false) {
    if (expired) {
      clearSession();
      this.render();
    }
    this._ensureOverlay();
    this.mode = 'login';
    const { title, desc, body, ok, cancel } = this.ui;
    title.textContent = '登录';
    desc.textContent = expired
      ? '登录会话已过期或失效，请重新登录后继续写操作。'
      : '登录后可执行运维写操作；不登录仍可查看数据大屏（只读）。';
    body.innerHTML = `
      <label class="auth-field">
        <span>用户名</span>
        <input type="text" id="auth-username" autocomplete="username" autofocus
               maxlength="32" placeholder="例如 admin" />
      </label>
      <label class="auth-field">
        <span>密码</span>
        <input type="password" id="auth-password" autocomplete="current-password"
               maxlength="128" placeholder="请输入密码" />
      </label>
      <div class="auth-hint">首次部署的初始管理员账号见 README；登录后请立即修改密码。</div>`;
    ok.textContent = '登录';
    ok.classList.remove('danger');
    cancel.textContent = '取消';
    this._showError('');
    this._openOverlay();
    this._onSubmit = () => this._submitLogin();
    this._onOk = () => this._submitLogin();
    this._bindCommon();
    body.querySelector('#auth-username')?.focus();
  }

  _openAccount() {
    const user = sessionUser();
    if (!user) return this.openLogin();
    this._ensureOverlay();
    this.mode = 'account';
    const { title, desc, body, ok, cancel } = this.ui;
    title.textContent = '我的账号';
    desc.textContent = '登录身份由后端令牌确定；改密码或被停用后，旧会话会立即失效。';
    body.innerHTML = `
      <div class="auth-identity">
        <span class="auth-avatar" aria-hidden="true">${esc((user.displayName || user.username || '?').slice(0, 1))}</span>
        <span>
          <strong>${esc(user.displayName || user.username)}</strong>
          <small>${esc(user.username)} · ${esc(user.roleLabel)}</small>
        </span>
      </div>
      <div class="auth-account-actions">
        <button type="button" class="btn" id="auth-change-password">修改密码</button>
        ${user.role === 'admin' ? '<button type="button" class="btn" id="auth-open-users">账号管理</button>' : ''}
      </div>`;
    ok.textContent = '退出登录';
    ok.classList.add('danger');
    cancel.textContent = '关闭';
    this._showError('');
    this._openOverlay();
    this._onSubmit = null;
    this._onOk = () => this.logout();
    this._bindCommon();
    body.querySelector('#auth-change-password')?.addEventListener('click', () => this._openChangePassword());
    body.querySelector('#auth-open-users')?.addEventListener('click', () => {
      this._closeOverlay();
      this.onViewUsers?.();
    });
  }

  _openChangePassword() {
    this._ensureOverlay();
    this.mode = 'password';
    const { title, desc, body, ok, cancel } = this.ui;
    title.textContent = '修改密码';
    desc.textContent = '修改成功后旧会话全部失效，需要用新密码重新登录。';
    body.innerHTML = `
      <label class="auth-field">
        <span>当前密码</span>
        <input type="password" id="auth-old-password" autocomplete="current-password" maxlength="128" />
      </label>
      <label class="auth-field">
        <span>新密码（至少 6 位）</span>
        <input type="password" id="auth-new-password" autocomplete="new-password" maxlength="128" />
      </label>
      <label class="auth-field">
        <span>确认新密码</span>
        <input type="password" id="auth-confirm-password" autocomplete="new-password" maxlength="128" />
      </label>`;
    ok.textContent = '确认修改';
    ok.classList.remove('danger');
    cancel.textContent = '返回';
    this._showError('');
    this._openOverlay();
    this._onSubmit = () => this._submitChangePassword();
    this._onOk = () => this._submitChangePassword();
    this._bindCommon();
    body.querySelector('#auth-old-password')?.focus();
  }

  async _submitLogin() {
    if (this.busy) return;
    const username = this.overlay.querySelector('#auth-username')?.value.trim() || '';
    const password = this.overlay.querySelector('#auth-password')?.value || '';
    if (!username || !password) {
      this._showError('请输入用户名和密码');
      return;
    }
    this._setBusy(true, '登录中…');
    try {
      const session = await this.admin.login(username, password);
      setSession(session);
      this._closeOverlay();
      const label = session.display_name || session.username;
      this.onToast?.(`已登录：${label}（${session.role_label || session.role}）`, 'info');
      this.render();
    } catch (error) {
      this._showError(this._errorText(error));
    } finally {
      this._setBusy(false);
    }
  }

  async _submitChangePassword() {
    if (this.busy) return;
    const oldPassword = this.overlay.querySelector('#auth-old-password')?.value || '';
    const newPassword = this.overlay.querySelector('#auth-new-password')?.value || '';
    const confirm = this.overlay.querySelector('#auth-confirm-password')?.value || '';
    if (!oldPassword || !newPassword) {
      this._showError('请填写当前密码和新密码');
      return;
    }
    if (newPassword !== confirm) {
      this._showError('两次输入的新密码不一致');
      return;
    }
    if (newPassword.length < 6) {
      this._showError('新密码至少 6 位');
      return;
    }
    this._setBusy(true, '保存中…');
    try {
      await this.admin.changePassword(oldPassword, newPassword);
      clearSession();
      this.render();
      this.onToast?.('密码已修改，请用新密码重新登录', 'info');
      this.openLogin(true);
    } catch (error) {
      this._showError(this._errorText(error));
    } finally {
      this._setBusy(false);
    }
  }

  logout() {
    clearSession();
    this._closeOverlay();
    this.render();
    this.onToast?.('已退出登录，当前为只读模式', 'info');
  }

  // ------------------------------------------------------------------ //
  // 对话框基础
  // ------------------------------------------------------------------ //
  _ensureOverlay() {
    if (this.overlay) return this.overlay;
    const overlay = document.createElement('div');
    overlay.id = 'auth-overlay';
    overlay.className = 'confirm-overlay hidden';
    overlay.innerHTML = `
      <div class="confirm-dialog auth-dialog" role="dialog" aria-modal="true" aria-labelledby="auth-title">
        <div class="confirm-title" id="auth-title">登录</div>
        <div class="confirm-message" id="auth-desc"></div>
        <form class="auth-body" id="auth-body" autocomplete="on"></form>
        <div class="auth-error hidden" id="auth-error" role="alert"></div>
        <div class="confirm-actions">
          <button type="button" class="btn ghost" id="auth-cancel">取消</button>
          <button type="button" class="btn primary" id="auth-ok">登录</button>
        </div>
      </div>`;
    overlay.addEventListener('click', (event) => {
      if (event.target === overlay) this._closeOverlay();
    });
    // 提前存好各节点引用：不依赖 querySelectorAll 的返回顺序（按钮顺序与文案会随模式变化）
    this.ui = {
      title: overlay.querySelector('#auth-title'),
      desc: overlay.querySelector('#auth-desc'),
      body: overlay.querySelector('#auth-body'),
      ok: overlay.querySelector('#auth-ok'),
      cancel: overlay.querySelector('#auth-cancel'),
      error: overlay.querySelector('#auth-error'),
    };
    this.ui.cancel?.addEventListener('click', () => {
      if (this.mode === 'password') this._openAccount();
      else this._closeOverlay();
    });
    this.ui.body?.addEventListener('submit', (event) => {
      event.preventDefault();
      this._onSubmit?.();
    });
    this.ui.ok?.addEventListener('click', () => this._onOk?.());
    document.body.appendChild(overlay);
    this.overlay = overlay;
    return overlay;
  }

  _bindCommon() {
    if (!this.overlay) return;
    // 关闭上次绑定的键盘监听（同一个 overlay 复用，避免叠监听）
    if (this._keyHandler) document.removeEventListener('keydown', this._keyHandler);
    this._keyHandler = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        if (this.mode === 'password') this._openAccount();
        else this._closeOverlay();
      }
    };
    document.addEventListener('keydown', this._keyHandler);
  }

  _openOverlay() {
    this.overlay?.classList.remove('hidden');
    const first = this.overlay?.querySelector('#auth-body input, #auth-body button');
    setTimeout(() => first?.focus(), 30);
  }

  _closeOverlay() {
    this.overlay?.classList.add('hidden');
    if (this._keyHandler) {
      document.removeEventListener('keydown', this._keyHandler);
      this._keyHandler = null;
    }
    this._setBusy(false);
  }

  _showError(text) {
    const el = this.overlay?.querySelector('#auth-error');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('hidden', !text);
  }

  _setBusy(busy, label = '') {
    this.busy = Boolean(busy);
    const ok = this.overlay?.querySelector('#auth-ok');
    if (!ok) return;
    ok.disabled = this.busy;
    if (this.busy) {
      ok.dataset.label = ok.textContent;
      ok.textContent = label || '处理中…';
    } else if (ok.dataset.label) {
      ok.textContent = ok.dataset.label;
      delete ok.dataset.label;
    }
  }

  _errorText(error) {
    const detail = String(error?.detail || '').trim();
    if (detail) return detail;
    const message = String(error?.message || error || '').trim();
    // AdminError 的 message 形如「后端接口返回 401：用户名或密码不正确」；已提取 detail
    return message || '操作失败，请稍后重试';
  }
}
