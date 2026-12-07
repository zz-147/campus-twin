/**
 * 浮层面板拖动：按住把手拖动改变 left/top，位置持久化到 localStorage。
 *
 * - 拖动阈值 5px：5px 以内视为点击，不干扰把手上的按钮；
 * - 双击把手恢复默认位置；
 * - options.disabled() 返回 true 时禁止拖动（如 AI 面板放大态、AI 整页视图）；
 * - 安全区约束：面板永远不能盖住顶栏（.topbar）和侧边导航（.side-nav）——
 *   恢复与拖动两条路径都走同一个 clamp（历史脏数据加载时自愈）。
 */
export function makeDraggable(el, handle, { storageKey = null, disabled = null } = {}) {
  if (!el || !handle) return;

  /** 安全区下界：顶栏高度 / 侧边导航宽度，各留 8px 呼吸位。 */
  const safeOrigin = () => {
    const bar = document.querySelector('.topbar');
    const nav = document.querySelector('.side-nav');
    return {
      minTop: bar ? bar.getBoundingClientRect().height + 8 : 8,
      minLeft: nav ? nav.getBoundingClientRect().width + 8 : 8,
    };
  };

  /** 把 left/top 夹进安全区（同时保证面板至少露出 120px 宽 / 80px 高）。 */
  const clampPos = (left, top) => {
    const { minLeft, minTop } = safeOrigin();
    const maxLeft = Math.max(minLeft, window.innerWidth - Math.min(el.offsetWidth + 12, window.innerWidth * 0.6));
    const maxTop = Math.max(minTop, window.innerHeight - Math.min(el.offsetHeight + 12, window.innerHeight * 0.5));
    return [Math.min(Math.max(left, minLeft), maxLeft), Math.min(Math.max(top, minTop), maxTop)];
  };

  /**
   * 写入 left/top 并清掉 right/bottom，避免 CSS 定位互相拉扯。
   *
   * 注意两点：
   * 1. 四个方向必须用长写属性逐个设置。inset 是 top/right/bottom/left 的简写，
   *    在写完 left/top 之后再赋 `inset` 会把它们一起重置成 auto，元素就退回静态位置
   *    （面板会跳到容器左上角、互相叠在导航栏后面）。
   * 2. 原本靠 bottom 锚定的面板（如右侧信息坞）清掉 bottom 后会退回内容高度。
   *    设备速览这类长列表会因此撑到屏幕外、列表也不再滚动，所以先把渲染高度钉住。
   */
  let pinnedHeight = false;
  const applyPos = (left, top) => {
    if (el.style.bottom !== 'auto' && !el.style.height) {
      el.style.height = `${el.offsetHeight}px`;
      pinnedHeight = true;
    }
    el.style.left = `${left}px`;
    el.style.top = `${top}px`;
    el.style.right = 'auto';
    el.style.bottom = 'auto';
  };

  const reset = () => {
    el.style.left = '';
    el.style.top = '';
    el.style.right = '';
    el.style.bottom = '';
    el.style.inset = '';
    // 只清自己钉的高度；用户用 resize 把手调过的高度不动
    if (pinnedHeight) {
      el.style.height = '';
      pinnedHeight = false;
    }
    if (storageKey) {
      try {
        localStorage.removeItem(storageKey);
      } catch {
        /* 忽略 */
      }
    }
  };

  // 恢复上次拖动的位置（夹进当前视口的安全区；历史脏数据自动自愈）。
  // disabled() 为真时不恢复：整页视图（如 AI 运维）要让自己的 CSS 生效，
  // 不能被内联 left/top 压住。
  const restore = () => {
    if (!storageKey || (disabled && disabled())) return;
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
      if (saved && Number.isFinite(saved.left) && Number.isFinite(saved.top)) {
        const [left, top] = clampPos(saved.left, saved.top);
        applyPos(left, top);
      }
    } catch {
      /* 忽略坏数据 */
    }
  };
  restore();

  handle.addEventListener('dblclick', reset);
  handle.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    if (event.target.closest('button, input, select, textarea, a, .stat-notify')) return;
    if (disabled && disabled()) return;
    const startX = event.clientX;
    const startY = event.clientY;
    const rect = el.getBoundingClientRect();
    const originLeft = rect.left;
    const originTop = rect.top;
    let dragging = false;

    const onMove = (moveEvent) => {
      const dx = moveEvent.clientX - startX;
      const dy = moveEvent.clientY - startY;
      if (!dragging) {
        if (Math.hypot(dx, dy) < 5) return;
        dragging = true;
        document.body.classList.add('panel-dragging');
        handle.classList.add('dragging');
      }
      const [left, top] = clampPos(originLeft + dx, originTop + dy);
      applyPos(left, top);
      moveEvent.preventDefault();
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      document.body.classList.remove('panel-dragging');
      handle.classList.remove('dragging');
      if (dragging && storageKey) {
        try {
          localStorage.setItem(
            storageKey,
            JSON.stringify({ left: el.offsetLeft, top: el.offsetTop }),
          );
        } catch {
          /* 忽略 */
        }
      }
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    event.preventDefault();
  });

  return { reset, restore };
}

/**
 * 浮层面板拖拽调大小：右下角把手，宽度/高度独立拖动，持久化到 localStorage。
 *
 * - 约束：min 260×180；max 视口 60%（且不越过顶栏下缘）；
 * - 双击把手恢复默认尺寸（CSS 定义）；
 * - 与 makeDraggable 互不干扰（分别管位置与尺寸）。
 */
export function makeResizable(
  el,
  { storageKey = null, gripClass = 'panel-resize-grip', disabled = null } = {},
) {
  if (!el) return null;

  const MIN_W = 260;
  const MIN_H = 180;
  const TOP_SAFE = 80; // 顶栏 72px + 8px

  const clampSize = (width, height) => {
    const maxW = Math.max(MIN_W, window.innerWidth * 0.6);
    const maxH = Math.max(MIN_H, window.innerHeight - TOP_SAFE - 8);
    return [
      Math.min(Math.max(width, MIN_W), Math.round(maxW)),
      Math.min(Math.max(height, MIN_H), Math.round(maxH)),
    ];
  };

  const applySize = (width, height) => {
    const [w, h] = clampSize(width, height);
    el.style.width = `${w}px`;
    el.style.height = `${h}px`;
    // 内容上限（如 max-height:36vh）会钳住显式高度——拖拽时解除，上限由 clampSize 接管
    el.style.maxHeight = 'none';
    el.style.bottom = 'auto';
  };

  const reset = () => {
    el.style.width = '';
    el.style.height = '';
    el.style.maxHeight = '';
    el.style.bottom = '';
    if (storageKey) {
      try {
        localStorage.removeItem(storageKey);
      } catch {
        /* 忽略 */
      }
    }
  };

  // 恢复上次调整的尺寸（夹进当前视口）。
  // disabled() 为真时不恢复：整页视图要让自己的 CSS 生效，不能被内联 width/height 压住。
  const restore = () => {
    if (!storageKey || (disabled && disabled())) return;
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
      if (saved && Number.isFinite(saved.width) && Number.isFinite(saved.height)) {
        applySize(saved.width, saved.height);
      }
    } catch {
      /* 忽略坏数据 */
    }
  };
  restore();

  const grip = document.createElement('div');
  grip.className = gripClass;
  grip.title = '拖动调整大小（双击复位）';
  grip.setAttribute('aria-label', '调整面板大小');
  el.appendChild(grip);

  grip.addEventListener('dblclick', reset);
  grip.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    if (disabled && disabled()) return;
    event.stopPropagation();
    event.preventDefault();
    const startX = event.clientX;
    const startY = event.clientY;
    const rect = el.getBoundingClientRect();
    const originW = rect.width;
    const originH = rect.height;
    let resizing = false;

    const onMove = (moveEvent) => {
      const dx = moveEvent.clientX - startX;
      const dy = moveEvent.clientY - startY;
      if (!resizing) {
        if (Math.hypot(dx, dy) < 3) return;
        resizing = true;
        document.body.classList.add('panel-dragging');
      }
      applySize(originW + dx, originH + dy);
      moveEvent.preventDefault();
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      document.body.classList.remove('panel-dragging');
      if (resizing && storageKey) {
        try {
          localStorage.setItem(
            storageKey,
            JSON.stringify({ width: el.offsetWidth, height: el.offsetHeight }),
          );
        } catch {
          /* 忽略 */
        }
      }
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  });

  return { reset, restore };
}
