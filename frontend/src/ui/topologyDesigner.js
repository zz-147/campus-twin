/**
 * 拓扑搭建助手：SVG 画布编辑器（拓扑规划页签）。
 *
 * - 器件栏选角色后点画布放置；「连线」模式点两台设备建链路（类型按角色自动推断）；
 * - 选中设备/链路出侧边表单（名称 / VLAN / 楼栋 / 删除）；拖动移动设备；
 * - VLAN 计划与楼栋在侧栏维护；数据结构对齐后端 /api/topology-design：
 *   { buildings:[{id,name}], devices:[{name,role,model,building_id,x,y,vlans,access_vlan}],
 *     links:[{source,target,type}], vlan_plan:[{vlan_id,name,subnet}] }
 * - AI 生成的草案经 load() 灌入同一画布，人工可继续修改后保存。
 */

const CANVAS_W = 1000;
const CANVAS_H = 560;

const ROLE_META = {
  core: { label: '核心', color: '#e2a63d', shape: 'rect' },
  access: { label: '接入', color: '#7ee2b8', shape: 'rect' },
  edge: { label: '出口', color: '#fbbf77', shape: 'circle' },
  isp: { label: 'ISP', color: '#e8a0bf', shape: 'circle' },
  branch: { label: '分校区', color: '#c9b6f4', shape: 'circle' },
  pc: { label: 'PC', color: '#9aa7b8', shape: 'dot' },
  server: { label: '服务器', color: '#9aa7b8', shape: 'dot' },
  ap: { label: 'AP', color: '#9aa7b8', shape: 'dot' },
};

const ROLE_DEFAULT_MODEL = {
  core: '3650-24PS',
  access: '2960-24TT',
  edge: 'ISR4331',
  isp: 'ISR4331',
  branch: 'ISR4331',
};

const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[ch]);

export class TopologyDesigner {
  constructor({ root, handlers = {} } = {}) {
    this.handlers = handlers;
    this.design = { buildings: [], devices: [], links: [], vlan_plan: [] };
    this.mode = 'select'; // select | link | place:<role>
    this.placePrefix = 'SW';
    this.selected = null; // {type:'device'|'link', id}
    this.linkFrom = null; // 连线模式的起点设备名
    this.dirty = false;
    this.configs = null; // 最近一次生成的 {device: cli}
    // 视图缩放/平移（viewBox 驱动：设备世界坐标不变，改可视窗口）
    this.zoom = 1;
    this.panX = 0;
    this.panY = 0;

    this.root = root;
    this.svg = root.getElementById('design-canvas');
    this.statusEl = root.getElementById('designer-status');
    this.selectionEl = root.getElementById('designer-selection');
    this.vlanRowsEl = root.getElementById('design-vlan-rows');
    this.buildingRowsEl = root.getElementById('design-building-rows');
    this.hintEl = root.getElementById('designer-hint');

    this._bindChips();
    this._bindCanvas();
    this._bindZoomControls();
    this._bindSideButtons();
    this._updateViewBox();
    this.render();
  }

  // ------------------------------------------------------------------ //
  // 数据进出
  // ------------------------------------------------------------------ //
  load(design, { sourceLabel = '后端草案' } = {}) {
    this.design = {
      buildings: Array.isArray(design?.buildings) ? design.buildings.map((b) => ({ ...b })) : [],
      devices: Array.isArray(design?.devices) ? design.devices.map((d) => ({ ...d })) : [],
      links: Array.isArray(design?.links) ? design.links.map((l) => ({ ...l })) : [],
      vlan_plan: Array.isArray(design?.vlan_plan) ? design.vlan_plan.map((v) => ({ ...v })) : [],
    };
    this.configs = design?.generated_configs && typeof design.generated_configs === 'object'
      ? design.generated_configs
      : null;
    this.warnings = Array.isArray(design?.warnings) ? design.warnings : [];
    this.selected = null;
    this.linkFrom = null;
    this.dirty = false;
    this._setStatus(`${sourceLabel}：v${design?.version ?? 0} · ${this.design.devices.length} 台设备 / ${this.design.links.length} 条链路`);
    this.render();
  }

  getDesign() {
    return JSON.parse(JSON.stringify(this.design));
  }

  /**
   * 导入设计 JSON（文件 / 分享草案）。轻校验结构合法后灌入画布；
   * 不自动保存——用户在画布检查调整后自己点「保存草案」。
   */
  importDesign(payload) {
    if (!payload || typeof payload !== 'object') {
      this.handlers.onError?.('导入失败：文件内容不是 JSON 对象');
      return false;
    }
    const devices = Array.isArray(payload.devices) ? payload.devices : [];
    const links = Array.isArray(payload.links) ? payload.links : [];
    if (!devices.length) {
      this.handlers.onError?.('导入失败：设计里没有任何设备');
      return false;
    }
    const names = new Set();
    for (const device of devices) {
      const name = String(device?.name || '');
      const role = String(device?.role || '');
      if (!name || !ROLE_META[role]) {
        this.handlers.onError?.(`导入失败：设备 ${name || '(空)'} 的名字或角色非法`);
        return false;
      }
      if (names.has(name)) {
        this.handlers.onError?.(`导入失败：设备重名 ${name}`);
        return false;
      }
      names.add(name);
    }
    for (const link of links) {
      if (!names.has(String(link?.source)) || !names.has(String(link?.target))) {
        this.handlers.onError?.(`导入失败：链路引用了不存在的设备 ${link?.source} - ${link?.target}`);
        return false;
      }
    }
    this.load({
      ...payload,
      devices,
      links,
      generated_configs: null,
      warnings: Array.isArray(payload.warnings) ? payload.warnings : [],
    }, { sourceLabel: '已导入' });
    return true;
  }

  markDirty() {
    this.dirty = true;
    this._setStatus(`${this._summary()}（未保存）`);
  }

  _summary() {
    return `${this.design.devices.length} 台设备 / ${this.design.links.length} 条链路`;
  }

  _setStatus(text) {
    if (this.statusEl) this.statusEl.textContent = text;
  }

  // ------------------------------------------------------------------ //
  // 工具栏
  // ------------------------------------------------------------------ //
  _bindChips() {
    const chips = this.root.getElementById('designer-chips');
    if (!chips) return;
    chips.addEventListener('click', (event) => {
      const chip = event.target.closest('.chip');
      if (!chip) return;
      for (const item of chips.querySelectorAll('.chip')) item.classList.remove('active');
      chip.classList.add('active');
      if (chip.dataset.mode) {
        this.mode = chip.dataset.mode;
        this.linkFrom = null;
        this.hintEl.textContent = this.mode === 'link'
          ? '连线模式：点第一台设备，再点第二台。核心↔接入自动 trunk，路由器↔核心自动 routed。'
          : '放置：点器件后点画布；连线：点两台设备；拖动移动；空白拖动平移；滚轮缩放；点选中元素右上角 × 删除。';
      } else if (chip.dataset.role) {
        this.mode = `place:${chip.dataset.role}`;
        this.placePrefix = chip.dataset.prefix || 'SW';
        this.placeRole = chip.dataset.role;
        this.hintEl.textContent = `放置模式（${chip.textContent.trim()}）：在画布上点击放置，自动命名。Esc 或点「选择」退出。`;
      }
    });
  }

  _bindCanvas() {
    let dragging = null; // {name, startX, startY, originX, originY, moved}
    let panning = null; // {startClientX, startClientY, startPanX, startPanY, moved}
    this.svg.addEventListener('pointerdown', (event) => {
      // 阻止浏览器默认行为：文本选择 / SVG 元素拖拽预览（Edge 会弹复制搜索浮层）
      event.preventDefault();
      const delDevice = event.target.closest('[data-del-device]');
      const delLink = event.target.closest('[data-del-link]');
      if (delDevice) {
        this.removeDevice(delDevice.dataset.delDevice);
        return;
      }
      if (delLink) {
        this.removeLink(delLink.dataset.delLink);
        return;
      }
      const node = event.target.closest('[data-device]');
      if (node) {
        const name = node.dataset.device;
        const device = this.design.devices.find((d) => d.name === name);
        if (!device) return;
        if (this.mode === 'link') {
          this._handleLinkClick(name);
          return;
        }
        if (this.mode === 'select') {
          const point = this._svgPoint(event);
          dragging = { name, startX: point.x, startY: point.y, originX: device.x, originY: device.y, moved: false };
          this.svg.setPointerCapture(event.pointerId);
        }
        return;
      }
      // 空白处：select 模式下拖动 = 平移画布
      if (this.mode === 'select') {
        panning = {
          startClientX: event.clientX,
          startClientY: event.clientY,
          startPanX: this.panX,
          startPanY: this.panY,
          moved: false,
        };
        this.svg.setPointerCapture(event.pointerId);
      }
    });
    this.svg.addEventListener('pointermove', (event) => {
      if (panning) {
        const rect = this.svg.getBoundingClientRect();
        const scale = rect.width / (CANVAS_W / this.zoom) || 1;
        const dx = (event.clientX - panning.startClientX) / scale;
        const dy = (event.clientY - panning.startClientY) / scale;
        if (!panning.moved && Math.hypot(dx, dy) < 3) return;
        panning.moved = true;
        this.panX = panning.startPanX - dx;
        this.panY = panning.startPanY - dy;
        this._updateViewBox();
        return;
      }
      if (!dragging) return;
      const point = this._svgPoint(event);
      const dx = point.x - dragging.startX;
      const dy = point.y - dragging.startY;
      if (!dragging.moved && Math.hypot(dx, dy) < 4) return;
      dragging.moved = true;
      const device = this.design.devices.find((d) => d.name === dragging.name);
      if (!device) return;
      device.x = Math.round(Math.min(Math.max(dragging.originX + dx, 24), CANVAS_W - 24));
      device.y = Math.round(Math.min(Math.max(dragging.originY + dy, 24), CANVAS_H - 24));
      this._renderCanvasOnly();
    });
    const finishDrag = (event) => {
      if (panning) {
        // 单击（没有拖动）空白 = 取消选择
        if (!panning.moved && this.mode === 'select') this._select(null);
        panning = null;
      }
      if (dragging) {
        // 单击/拖完设备都选中它：侧栏出编辑表单（含删除按钮）+ 画布出 × 徽标
        if (dragging.moved) this.markDirty();
        this._select({ type: 'device', id: dragging.name });
      }
      dragging = null;
    };
    this.svg.addEventListener('pointerup', finishDrag);
    this.svg.addEventListener('pointerleave', finishDrag);
    // 滚轮缩放（以鼠标位置为锚点）
    this.svg.addEventListener('wheel', (event) => {
      event.preventDefault();
      const anchor = this._svgPoint(event);
      const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
      this._zoomAt(factor, anchor.x, anchor.y);
    }, { passive: false });
    this.svg.addEventListener('click', (event) => {
      const linkNode = event.target.closest('[data-link]');
      if (linkNode) {
        // 点链路 = 选中（侧栏改类型/删除；画布出 × 徽标）
        if (this.mode === 'select') this._select({ type: 'link', id: linkNode.dataset.link });
        return;
      }
      if (event.target.closest('[data-device]')) return;
      if (event.target.closest('[data-del-device]') || event.target.closest('[data-del-link]')) return;
      const point = this._svgPoint(event);
      if (this.mode?.startsWith('place:')) {
        this._addDevice(this.placeRole, point.x, point.y);
        return;
      }
      if (this.mode === 'select') this._select(null);
    });
    this.svg.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') this._resetToSelect();
    });
    // 双击设备/链路 = 删除（简单直接；侧栏也有删除按钮）
    this.svg.addEventListener('dblclick', (event) => {
      const node = event.target.closest('[data-device]');
      const edge = event.target.closest('[data-link]');
      if (node) this.removeDevice(node.dataset.device);
      else if (edge) this.removeLink(edge.dataset.link);
    });
  }

  // ------------------------------------------------------------------ //
  // 缩放 / 平移（viewBox 驱动）
  // ------------------------------------------------------------------ //
  _updateViewBox() {
    const w = CANVAS_W / this.zoom;
    const h = CANVAS_H / this.zoom;
    this.svg.setAttribute('viewBox', `${this.panX} ${this.panY} ${w} ${h}`);
    const label = this.root.getElementById('zoom-label');
    if (label) label.textContent = `${Math.round(this.zoom * 100)}%`;
  }

  _zoomAt(factor, cx, cy) {
    const newZoom = Math.min(3, Math.max(0.35, this.zoom * factor));
    if (newZoom === this.zoom) return;
    // 保持锚点的世界坐标在屏幕上不动：pan' = c - (c - pan) * zoom'/zoom
    this.panX = cx - (cx - this.panX) * (this.zoom / newZoom);
    this.panY = cy - (cy - this.panY) * (this.zoom / newZoom);
    this.zoom = newZoom;
    this._updateViewBox();
  }

  _bindZoomControls() {
    const wrap = this.root.querySelector('.designer-canvas-wrap');
    if (!wrap) return;
    const controls = document.createElement('div');
    controls.className = 'canvas-zoom';
    controls.innerHTML = `
      <button type="button" data-zoom="out" title="缩小" aria-label="缩小画布">−</button>
      <span id="zoom-label">100%</span>
      <button type="button" data-zoom="in" title="放大" aria-label="放大画布">＋</button>
      <button type="button" data-zoom="fit" title="复位视图" aria-label="复位视图">⌂</button>`;
    wrap.appendChild(controls);
    controls.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-zoom]');
      if (!btn) return;
      const kind = btn.dataset.zoom;
      if (kind === 'in') this._zoomAt(1.25, CANVAS_W / 2, CANVAS_H / 2);
      else if (kind === 'out') this._zoomAt(1 / 1.25, CANVAS_W / 2, CANVAS_H / 2);
      else {
        this.zoom = 1;
        this.panX = 0;
        this.panY = 0;
        this._updateViewBox();
      }
    });
  }

  _svgPoint(event) {
    const ctm = this.svg.getScreenCTM();
    if (!ctm) return { x: 0, y: 0 };
    const pt = this.svg.createSVGPoint();
    pt.x = event.clientX;
    pt.y = event.clientY;
    const mapped = pt.matrixTransform(ctm.inverse());
    return { x: mapped.x, y: mapped.y };
  }

  _bindSideButtons() {
    this.root.getElementById('design-vlan-add')?.addEventListener('click', () => {
      this.design.vlan_plan.push({ vlan_id: '', name: '', subnet: '' });
      this._renderVlanRows();
      this.markDirty();
    });
    this.root.getElementById('design-building-add')?.addEventListener('click', () => {
      const input = this.root.getElementById('design-building-name');
      const name = (input?.value || '').trim();
      if (!name) return;
      if (this.design.buildings.some((b) => b.name === name)) return;
      const id = `b-${Date.now().toString(36)}`;
      this.design.buildings.push({ id, name });
      if (input) input.value = '';
      this._renderBuildingRows();
      this.markDirty();
    });
  }

  // ------------------------------------------------------------------ //
  // 增删改
  // ------------------------------------------------------------------ //
  _addDevice(role, x, y) {
    const prefix = this.root.querySelector(`#designer-chips .chip[data-role="${role}"]`)?.dataset.prefix || 'SW';
    let index = 1;
    let name = `${prefix}-${role === 'core' ? 'CORE-' : ''}${index}`;
    while (this.design.devices.some((d) => d.name === name)) {
      index += 1;
      name = `${prefix}-${role === 'core' ? 'CORE-' : ''}${index}`;
    }
    // 放置时吸附到 10px 网格
    const px = Math.round(x / 10) * 10;
    const py = Math.round(y / 10) * 10;
    const device = {
      name,
      role,
      model: ROLE_DEFAULT_MODEL[role] || '',
      building_id: null,
      x: Math.min(Math.max(px, 24), CANVAS_W - 24),
      y: Math.min(Math.max(py, 24), CANVAS_H - 24),
      vlans: [],
      access_vlan: null,
    };
    this.design.devices.push(device);
    this.markDirty();
    this._select({ type: 'device', id: name });
    this._renderCanvasOnly();
  }

  _autoLinkType(a, b) {
    const roleOf = (name) => this.design.devices.find((d) => d.name === name)?.role || '';
    const ra = roleOf(a);
    const rb = roleOf(b);
    const routers = ['edge', 'isp', 'branch'];
    if ((ra === 'core' && routers.includes(rb)) || (rb === 'core' && routers.includes(ra))) return 'routed';
    if (routers.includes(ra) && routers.includes(rb)) return 'routed';
    return 'trunk';
  }

  _handleLinkClick(name) {
    if (!this.linkFrom) {
      this.linkFrom = name;
      this._setStatus(`连线：起点 ${name}，再点另一台设备`);
      this._renderCanvasOnly();
      return;
    }
    if (this.linkFrom === name) {
      this.linkFrom = null;
      this._renderCanvasOnly();
      return;
    }
    const a = this.linkFrom;
    const b = name;
    const exists = this.design.links.some(
      (l) => (l.source === a && l.target === b) || (l.source === b && l.target === a),
    );
    if (!exists) {
      this.design.links.push({ source: a, target: b, type: this._autoLinkType(a, b) });
      this.markDirty();
    }
    this.linkFrom = null;
    this._setStatus(`已连线 ${a} ⇄ ${b}`);
    this._renderCanvasOnly();
  }

  removeDevice(name) {
    this.design.devices = this.design.devices.filter((d) => d.name !== name);
    this.design.links = this.design.links.filter((l) => l.source !== name && l.target !== name);
    if (this.selected?.type === 'device' && this.selected.id === name) this.selected = null;
    this.markDirty();
    this.render();
  }

  removeLink(id) {
    this.design.links = this.design.links.filter((l) => this._linkId(l) !== id);
    if (this.selected?.type === 'link' && this.selected.id === id) this.selected = null;
    this.markDirty();
    this.render();
  }

  _linkId(link) {
    return `${link.source}~${link.target}`;
  }

  _select(selection) {
    this.selected = selection;
    this._renderCanvasOnly();
    this._renderSelection();
  }

  _resetToSelect() {
    this.mode = 'select';
    this.linkFrom = null;
    const chips = this.root.getElementById('designer-chips');
    for (const item of chips?.querySelectorAll('.chip') || []) {
      item.classList.toggle('active', item.dataset.mode === 'select');
    }
    if (this.hintEl) {
      this.hintEl.textContent = '选择模式：拖动设备移动、空白拖动平移画布、滚轮缩放；点选中元素右上角 × 删除。';
    }
    this._renderCanvasOnly();
  }

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //
  render() {
    this._renderCanvasOnly();
    this._renderSelection();
    this._renderVlanRows();
    this._renderBuildingRows();
  }

  _renderCanvasOnly() {
    const parts = ['<rect x="0" y="0" width="1000" height="560" class="canvas-bg" />'];
    // 楼栋底色块
    for (const building of this.design.buildings) {
      const inside = this.design.devices.filter((d) => d.building_id === building.id);
      const xs = inside.map((d) => d.x);
      const ys = inside.map((d) => d.y);
      const cx = xs.length ? Math.min(...xs) - 60 : 60;
      const cy = ys.length ? Math.min(...ys) - 44 : 60;
      const w = xs.length ? Math.max(...xs) - Math.min(...xs) + 120 : 220;
      const h = ys.length ? Math.max(...ys) - Math.min(...ys) + 110 : 180;
      parts.push(
        `<g class="canvas-building"><rect x="${cx}" y="${cy}" width="${w}" height="${h}" rx="10" />` +
        `<text x="${cx + 10}" y="${cy + 20}">${esc(building.name)}</text></g>`,
      );
    }
    // 链路
    for (const link of this.design.links) {
      const a = this.design.devices.find((d) => d.name === link.source);
      const b = this.design.devices.find((d) => d.name === link.target);
      if (!a || !b) continue;
      const id = this._linkId(link);
      const active = this.selected?.type === 'link' && this.selected.id === id;
      parts.push(
        `<g data-link="${esc(id)}" class="canvas-link ${link.type} ${active ? 'selected' : ''}">` +
        `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" />` +
        `<text x="${(a.x + b.x) / 2}" y="${(a.y + b.y) / 2 - 6}">${esc(link.type || 'trunk')}</text></g>`,
      );
    }
    // 连线模式起点高亮
    if (this.linkFrom) {
      const from = this.design.devices.find((d) => d.name === this.linkFrom);
      if (from) {
        parts.push(`<circle cx="${from.x}" cy="${from.y}" r="26" class="link-origin" />`);
      }
    }
    // 设备
    for (const device of this.design.devices) {
      const meta = ROLE_META[device.role] || ROLE_META.access;
      const selected = this.selected?.type === 'device' && this.selected.id === device.name;
      const w = device.role === 'core' || device.role === 'access' ? 84 : 60;
      const h = device.role === 'core' || device.role === 'access' ? 40 : 40;
      const label = `${device.name}`;
      const sub = meta.label;
      if (meta.shape === 'circle') {
        parts.push(
          `<g data-device="${esc(device.name)}" class="canvas-node ${device.role} ${selected ? 'selected' : ''}">` +
          `<circle cx="${device.x}" cy="${device.y}" r="${w / 2}" fill="${meta.color}" />` +
          `<text x="${device.x}" y="${device.y - 2}">${esc(label)}</text>` +
          `<text x="${device.x}" y="${device.y + 12}" class="sub">${esc(sub)}</text></g>`,
        );
      } else {
        parts.push(
          `<g data-device="${esc(device.name)}" class="canvas-node ${device.role} ${selected ? 'selected' : ''}">` +
          `<rect x="${device.x - w / 2}" y="${device.y - h / 2}" width="${w}" height="${h}" rx="6" fill="${meta.color}" />` +
          `<text x="${device.x}" y="${device.y - 2}">${esc(label)}</text>` +
          `<text x="${device.x}" y="${device.y + 12}" class="sub">${esc(sub)}</text></g>`,
        );
      }
      // 选中时在右上角画删除徽标（点一下即删；双击/侧栏删除仍可用）
      if (selected) {
        const bx = device.x + w / 2 - 2;
        const by = device.y - h / 2 - 2;
        parts.push(
          `<g data-del-device="${esc(device.name)}" class="canvas-del">` +
          `<circle cx="${bx}" cy="${by}" r="10" />` +
          `<text x="${bx}" y="${by + 4}">×</text></g>`,
        );
      }
    }
    // 选中的链路：中点删除徽标
    if (this.selected?.type === 'link') {
      const link = this.design.links.find((l) => this._linkId(l) === this.selected.id);
      if (link) {
        const a = this.design.devices.find((d) => d.name === link.source);
        const b = this.design.devices.find((d) => d.name === link.target);
        if (a && b) {
          const mx = (a.x + b.x) / 2 + 22;
          const my = (a.y + b.y) / 2 - 16;
          parts.push(
            `<g data-del-link="${esc(this._linkId(link))}" class="canvas-del">` +
            `<circle cx="${mx}" cy="${my}" r="10" />` +
            `<text x="${mx}" y="${my + 4}">×</text></g>`,
          );
        }
      }
    }
    this.svg.innerHTML = parts.join('');
  }

  _renderSelection() {
    if (!this.selectionEl) return;
    if (!this.selected) {
      this.selectionEl.innerHTML = '<p class="designer-empty">未选中任何元素。<br>点画布中的设备或链路进行编辑；双击删除。</p>';
      return;
    }
    if (this.selected.type === 'device') {
      const device = this.design.devices.find((d) => d.name === this.selected.id);
      if (!device) return;
      const buildingOptions = this.design.buildings
        .map((b) => `<option value="${esc(b.id)}" ${device.building_id === b.id ? 'selected' : ''}>${esc(b.name)}</option>`)
        .join('');
      this.selectionEl.innerHTML = `
        <h4>设备 ${esc(device.name)}</h4>
        <label>名称 <input id="sel-name" value="${esc(device.name)}" /></label>
        <label>所属楼栋
          <select id="sel-building">
            <option value="">— 未分配 —</option>
            ${buildingOptions}
          </select>
        </label>
        <label>业务 VLAN（逗号分隔，留空自动） <input id="sel-vlans" value="${esc((device.vlans || []).join(','))}" /></label>
        <p class="designer-note">角色：${esc(ROLE_META[device.role]?.label || device.role)} · 型号 ${esc(device.model || '自动')}</p>
        <button class="btn danger mini" id="sel-delete">删除设备（含链路）</button>`;
      this.selectionEl.querySelector('#sel-name')?.addEventListener('change', (event) => {
        const newName = event.target.value.trim();
        if (!newName || newName === device.name) return;
        if (this.design.devices.some((d) => d.name === newName)) {
          this.handlers.onError?.(`设备名 ${newName} 已存在`);
          return;
        }
        const oldName = device.name;
        device.name = newName;
        for (const link of this.design.links) {
          if (link.source === oldName) link.source = newName;
          if (link.target === oldName) link.target = newName;
        }
        this.selected.id = newName;
        this.markDirty();
        this.render();
      });
      this.selectionEl.querySelector('#sel-building')?.addEventListener('change', (event) => {
        device.building_id = event.target.value || null;
        this.markDirty();
        this._renderCanvasOnly();
      });
      this.selectionEl.querySelector('#sel-vlans')?.addEventListener('change', (event) => {
        const vlans = event.target.value.split(',').map((v) => parseInt(v.trim(), 10)).filter((v) => Number.isFinite(v) && v > 0);
        device.vlans = vlans;
        this.markDirty();
      });
      this.selectionEl.querySelector('#sel-delete')?.addEventListener('click', () => this.removeDevice(device.name));
      return;
    }
    // 链路
    const link = this.design.links.find((l) => this._linkId(l) === this.selected.id);
    if (!link) return;
    this.selectionEl.innerHTML = `
      <h4>链路 ${esc(link.source)} ⇄ ${esc(link.target)}</h4>
      <label>类型
        <select id="sel-link-type">
          <option value="trunk" ${link.type === 'trunk' ? 'selected' : ''}>trunk（二层，交换机间）</option>
          <option value="routed" ${link.type === 'routed' ? 'selected' : ''}>routed（三层互联）</option>
        </select>
      </label>
      <button class="btn danger mini" id="sel-link-delete">删除链路</button>`;
    this.selectionEl.querySelector('#sel-link-type')?.addEventListener('change', (event) => {
      link.type = event.target.value;
      this.markDirty();
      this._renderCanvasOnly();
    });
    this.selectionEl.querySelector('#sel-link-delete')?.addEventListener('click', () => this.removeLink(this.selected.id));
  }

  _renderVlanRows() {
    if (!this.vlanRowsEl) return;
    const rows = this.design.vlan_plan.length
      ? this.design.vlan_plan.map((vlan, index) => `
        <div class="vlan-row" data-vlan-index="${index}">
          <input class="vlan-id" placeholder="VLAN" value="${esc(vlan.vlan_id)}" />
          <input class="vlan-name" placeholder="名称" value="${esc(vlan.name)}" />
          <input class="vlan-subnet" placeholder="192.168.x.0/24" value="${esc(vlan.subnet)}" />
          <button class="btn mini danger" data-vlan-del>×</button>
        </div>`).join('')
      : '<p class="designer-note">未手动指定——生成配置时按接入交换机自动分配（20,30,…）。</p>';
    this.vlanRowsEl.innerHTML = rows;
    for (const row of this.vlanRowsEl.querySelectorAll('.vlan-row')) {
      const index = Number(row.dataset.vlanIndex);
      const vlan = this.design.vlan_plan[index];
      row.querySelector('.vlan-id')?.addEventListener('change', (event) => {
        vlan.vlan_id = parseInt(event.target.value, 10) || '';
        this.markDirty();
      });
      row.querySelector('.vlan-name')?.addEventListener('change', (event) => {
        vlan.name = event.target.value.trim();
        this.markDirty();
      });
      row.querySelector('.vlan-subnet')?.addEventListener('change', (event) => {
        vlan.subnet = event.target.value.trim();
        this.markDirty();
      });
      row.querySelector('[data-vlan-del]')?.addEventListener('click', () => {
        this.design.vlan_plan.splice(index, 1);
        this.markDirty();
        this._renderVlanRows();
      });
    }
  }

  _renderBuildingRows() {
    if (!this.buildingRowsEl) return;
    const countByBuilding = new Map();
    for (const device of this.design.devices) {
      const key = device.building_id || '_none';
      countByBuilding.set(key, (countByBuilding.get(key) || 0) + 1);
    }
    const rows = this.design.buildings.length
      ? this.design.buildings.map((building) => `
        <div class="building-row" data-building-id="${esc(building.id)}">
          <span>${esc(building.name)}</span>
          <small>${countByBuilding.get(building.id) || 0} 台设备</small>
          <button class="btn mini danger" data-building-del>×</button>
        </div>`).join('')
      : '<p class="designer-note">没有楼栋——设备可以不分配楼栋，应用到场景时会进「待规划区」。</p>';
    this.buildingRowsEl.innerHTML = rows;
    for (const row of this.buildingRowsEl.querySelectorAll('.building-row')) {
      const id = row.dataset.buildingId;
      row.querySelector('[data-building-del]')?.addEventListener('click', () => {
        this.design.buildings = this.design.buildings.filter((b) => b.id !== id);
        for (const device of this.design.devices) {
          if (device.building_id === id) device.building_id = null;
        }
        this.markDirty();
        this.render();
      });
    }
  }
}
