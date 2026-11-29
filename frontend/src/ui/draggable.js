/**
 * 浮层面板拖动：按住把手拖动改变 left/top，位置持久化到 localStorage。
 *
 * - 拖动阈值 5px：5px 以内视为点击，不干扰把手上的按钮；
 * - 双击把手恢复默认位置；
 * - options.disabled() 返回 true 时禁止拖动（如 AI 面板放大态、AI 整页视图）。
 */
function applyPos(el, left, top) {
  el.style.left = `${left}px`;
  el.style.top = `${top}px`;
  el.style.right = 'auto';
  el.style.bottom = 'auto';
}

export function makeDraggable(el, handle, { storageKey = null, disabled = null } = {}) {
  if (!el || !handle) return;
  const reset = () => {
    el.style.left = '';
    el.style.top = '';
    el.style.right = '';
    el.style.bottom = '';
    if (storageKey) {
      try {
        localStorage.removeItem(storageKey);
      } catch {
        /* 忽略 */
      }
    }
  };

  // 恢复上次拖动的位置
  if (storageKey) {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
      if (
        saved &&
        Number.isFinite(saved.left) &&
        Number.isFinite(saved.top) &&
        saved.left >= 0 &&
        saved.top >= 0 &&
        saved.left < window.innerWidth - 80 &&
        saved.top < window.innerHeight - 60
      ) {
        applyPos(el, saved.left, saved.top);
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
      const left = Math.min(Math.max(originLeft + dx, 4), window.innerWidth - 140);
      const top = Math.min(Math.max(originTop + dy, 4), window.innerHeight - 80);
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
