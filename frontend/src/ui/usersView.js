/**
 * 账号管理整页（仅管理员）。
 *
 * - 数据来自 GET /api/users；新建 / 改角色 / 停用 / 重置口令都走管理员接口，
 *   后端同时写审计（用户管理只能由有登录态的管理员操作，服务令牌不行）；
 * - 角色含义：管理员（全部写操作 + 用户管理）/ 值班员（运维写操作）/ 只读（仅 GET）；
 * - 改角色、停用、重置口令都会让目标账号的旧会话立即失效（后端 token_version +1）。
 */
import { confirmDialog } from './dialog.js';
import { sessionUser } from '../api/authToken.js';

const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

const ROLE_OPTIONS = [
  { value: 'admin', label: '管理员' },
  { value: 'operator', label: '值班员' },
  { value: 'viewer', label: '只读' },
];

function fmtTime(epoch) {
  const ms = Number(epoch) * 1000;
  if (!Number.isFinite(ms) || !epoch) return '—';
  return new Date(ms).toLocaleString('zh-CN', { hour12: false });
}

export class UsersView {
  constructor(root, { admin, onToast } = {}) {
    this.root = root;
    this.admin = admin;
    this.onToast = onToast;
    this.el = {
      body: root.getElementById('users-body'),
      sub: root.getElementById('users-sub'),
    };
    this.data = null;
    this.requestSeq = 0;
    this.el.body?.addEventListener('click', (event) => this._onClick(event));
  }

  async refresh() {
    const body = this.el.body;
    if (!body) return;
    const user = sessionUser();
    if (user?.role !== 'admin') {
      if (this.el.sub) this.el.sub.textContent = '需要管理员登录';
      body.innerHTML =
        '<div class="table-empty">账号管理只对管理员开放，请用管理员账号登录后再试。</div>';
      return;
    }
    const seq = ++this.requestSeq;
    if (!this.data) body.innerHTML = '<div class="table-empty">正在加载账号…</div>';
    try {
      const data = await this.admin.fetchUsers();
      if (seq !== this.requestSeq) return;
      this.data = data || {};
      this._render();
    } catch (error) {
      if (seq !== this.requestSeq) return;
      const detail = String(error?.detail || error?.message || error);
      body.innerHTML = `<div class="table-empty">账号加载失败：${esc(detail)}</div>`;
      if (this.el.sub) this.el.sub.textContent = '—';
    }
  }

  _render() {
    const body = this.el.body;
    const users = Array.isArray(this.data?.users) ? this.data.users : [];
    const current = String(this.data?.current || sessionUser()?.username || '');
    if (this.el.sub) {
      this.el.sub.textContent = `共 ${users.length} 个账号 · 角色：管理员 / 值班员 / 只读`;
    }
    const rows = users
      .map((user) => {
        const self = user.username === current;
        const role = ROLE_OPTIONS.find((item) => item.value === user.role);
        const badges = [
          `<span class="badge-cell ${user.disabled ? 'bad' : 'ok'}">${user.disabled ? '已停用' : '启用中'}</span>`,
        ];
        if (self) badges.push('<span class="badge-cell warn">当前账号</span>');
        const toggleLabel = user.disabled ? '启用' : '停用';
        return `<tr>
          <td>
            <strong>${esc(user.display_name || user.username)}</strong>
            ${user.display_name ? `<br><small class="ops-muted">${esc(user.username)}</small>` : ''}
          </td>
          <td><span class="badge-cell">${esc(role?.label || user.role_label || user.role)}</span></td>
          <td>${badges.join(' ')}</td>
          <td>${esc(fmtTime(user.created_at))}</td>
          <td class="users-actions">
            <button type="button" class="btn mini" data-users-action="edit" data-username="${esc(user.username)}">编辑</button>
            <button type="button" class="btn mini" data-users-action="reset" data-username="${esc(user.username)}">重置密码</button>
            <button type="button" class="btn mini${user.disabled ? '' : ' ghost'}" data-users-action="toggle"
              data-username="${esc(user.username)}" data-disabled="${user.disabled ? '1' : '0'}"
              ${self && !user.disabled ? 'disabled title="不能停用自己的账号"' : ''}>${toggleLabel}</button>
          </td>
        </tr>`;
      })
      .join('');
    body.innerHTML = `
      <div class="page-toolbar users-toolbar">
        <button type="button" class="btn primary" data-users-action="create">新建账号</button>
        <button type="button" class="btn ghost" data-users-action="refresh">刷新</button>
        <span class="page-sub">角色变更 / 停用 / 重置口令后，目标账号的旧会话立即失效</span>
      </div>
      <table class="data-table users-table">
        <thead><tr><th>账号</th><th>角色</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="5" class="table-empty">还没有账号</td></tr>'}</tbody>
      </table>`;
  }

  async _onClick(event) {
    const button = event.target.closest('[data-users-action]');
    if (!button || button.disabled) return;
    const action = button.dataset.usersAction;
    if (action === 'refresh') return this.refresh();
    if (action === 'create') return this._createUser();
    if (action === 'edit') return this._editUser(button.dataset.username);
    if (action === 'reset') return this._resetPassword(button.dataset.username);
    if (action === 'toggle') {
      return this._toggleUser(button.dataset.username, button.dataset.disabled === '1');
    }
    return undefined;
  }

  async _createUser() {
    const values = await confirmDialog({
      title: '新建账号',
      message: '用户名只能是 ASCII 字母 / 数字 / 点 / 下划线 / 连字符；口令至少 6 位。',
      confirmText: '创建',
      fields: [
        { name: 'username', label: '用户名', placeholder: '例如 zhangsan', required: true },
        { name: 'display_name', label: '显示名（可选）', placeholder: '例如 张三' },
        {
          name: 'role', label: '角色', type: 'select', value: 'operator',
          options: ROLE_OPTIONS.map((item) => ({ value: item.value, label: item.label })),
        },
        { name: 'password', label: '初始密码', type: 'password', placeholder: '至少 6 位', required: true },
      ],
    });
    if (!values) return;
    try {
      await this.admin.createUser({
        username: values.username,
        display_name: values.display_name || '',
        role: values.role || 'operator',
        password: values.password,
      });
      this.onToast?.(`已创建账号：${values.username}`);
      this.data = null;
      await this.refresh();
    } catch (error) {
      this.onToast?.(`创建失败：${this._errorText(error)}`, 'error');
    }
  }

  async _editUser(username) {
    const user = (this.data?.users || []).find((item) => item.username === username);
    if (!user) return;
    const values = await confirmDialog({
      title: `编辑账号：${username}`,
      message: '改角色或停用会让该账号的旧会话立即失效。',
      confirmText: '保存',
      fields: [
        {
          name: 'display_name', label: '显示名', value: user.display_name || '',
          placeholder: '例如 张三',
        },
        {
          name: 'role', label: '角色', type: 'select', value: user.role,
          options: ROLE_OPTIONS.map((item) => ({ value: item.value, label: item.label })),
        },
        {
          name: 'disabled', label: '账号状态', type: 'select', value: user.disabled ? '1' : '0',
          options: [
            { value: '0', label: '启用' },
            { value: '1', label: '停用' },
          ],
        },
      ],
    });
    if (!values) return;
    try {
      await this.admin.updateUser(username, {
        display_name: values.display_name || '',
        role: values.role,
        disabled: values.disabled === '1',
      });
      this.onToast?.(`已更新账号：${username}`);
      this.data = null;
      await this.refresh();
    } catch (error) {
      this.onToast?.(`更新失败：${this._errorText(error)}`, 'error');
    }
  }

  async _resetPassword(username) {
    const values = await confirmDialog({
      title: `重置密码：${username}`,
      message: '重置后该账号的旧会话全部失效，需要把新密码线下告知本人。',
      confirmText: '重置',
      fields: [
        { name: 'new_password', label: '新密码（至少 6 位）', type: 'password', required: true },
      ],
    });
    if (!values) return;
    try {
      await this.admin.resetUserPassword(username, values.new_password);
      this.onToast?.(`已重置 ${username} 的密码`);
      await this.refresh();
    } catch (error) {
      this.onToast?.(`重置失败：${this._errorText(error)}`, 'error');
    }
  }

  async _toggleUser(username, disabled) {
    const next = !disabled;
    const ok = await confirmDialog({
      title: next ? `停用账号：${username}` : `启用账号：${username}`,
      message: next
        ? '停用后该账号无法登录，已签发的会话立即失效。'
        : '启用后该账号可以重新登录。',
      confirmText: next ? '停用' : '启用',
      danger: next,
    });
    if (!ok) return;
    try {
      await this.admin.updateUser(username, { disabled: next });
      this.onToast?.(`已${next ? '停用' : '启用'}账号：${username}`);
      this.data = null;
      await this.refresh();
    } catch (error) {
      this.onToast?.(`操作失败：${this._errorText(error)}`, 'error');
    }
  }

  _errorText(error) {
    return String(error?.detail || error?.message || error || '未知错误');
  }
}
