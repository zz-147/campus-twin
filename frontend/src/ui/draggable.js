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

  const reset = () => {
    el.style.left = '';
    el.style.top = '';
    el.style.right = '';
    el.style.bottom = '';
    el.style.inset = '';
    if (storageKey) {
      try {
        localStorage.removeItem(storageKey);
      } catch {
        /* 忽略 */
      }
    }
  };

  // 恢复上次拖动的位置（夹进当前视口的安全区；历史脏数据自动自愈）
  if (storageKey) {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
      if (saved && Number.isFinite(saved.left) && Number.isFinite(saved.top)) {
        const [left, top] = clampPos(saved.left, saved.top);
        applyPos(el, left, top);
      }
    } catch {
      /* 忽略坏数据 */
    }
  }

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
      applyPos(el, left, top);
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
}
