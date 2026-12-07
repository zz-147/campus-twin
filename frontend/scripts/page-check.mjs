#!/usr/bin/env node
/**
 * 页面检查脚本（无头 Edge + CDP）：打开构建产物，切到指定视图，读 DOM、截图。
 *
 * 用法：node scripts/page-check.mjs <audit|postmortem|reports> [baseUrl]
 *   后端需先启动（默认 8000），前端需已在 baseUrl 提供构建产物（默认 5199）。
 *
 * 依赖同目录的 cdp-lib.mjs（零依赖），截图与临时浏览器目录默认写到
 * scripts/.page-check/（已 gitignore），可用 PAGE_CHECK_OUT 覆盖。
 *
 * 鉴权：审计日志与故障复盘草稿按项目规则要求登录（匿名访问返回 401），
 * 因此本脚本会先登录再检查。凭据取自环境变量，默认用仓库文档里的初始管理员：
 *   CAMPUS_USER=admin CAMPUS_PASS=admin123 node scripts/page-check.mjs audit
 *   CAMPUS_API=http://127.0.0.1:8000   后端地址（默认同左）
 * 登录失败时不会静默通过：auth 步骤会记录失败原因，后续断言照常执行并报错。
 */
import { mkdirSync, rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { attachPage, closeBrowser, findBrowser, launchBrowser, sleep } from './cdp-lib.mjs';

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
const OUT_DIR = process.env.PAGE_CHECK_OUT || join(SCRIPT_DIR, '.page-check');
const mode = process.argv[2] || 'audit';
const baseUrl = process.argv[3] || 'http://127.0.0.1:5199/';
const apiBase = (process.env.CAMPUS_API || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const user = process.env.CAMPUS_USER || 'admin';
const pass = process.env.CAMPUS_PASS || 'admin123';
const port = 9340 + Math.floor(Math.random() * 400);
const profileDir = join(OUT_DIR, `.profile-${port}`);

/** 登录换会话令牌；失败返回 { ok:false, reason }，不抛错（由调用方记录后继续） */
async function login() {
  try {
    const response = await fetch(`${apiBase}/api/auth/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: user, password: pass }),
    });
    if (!response.ok) {
      return { ok: false, reason: `HTTP ${response.status} ${response.statusText}` };
    }
    const session = await response.json();
    if (!session?.token) return { ok: false, reason: '响应里没有 token' };
    return { ok: true, session };
  } catch (error) {
    return { ok: false, reason: String(error?.message || error) };
  }
}

const errorsBefore = `
  window.__errs = window.__errs || [];
  if (!window.__errHooked) {
    window.__errHooked = true;
    window.addEventListener('error', (e) => window.__errs.push('error: ' + (e.message || e)));
    window.addEventListener('unhandledrejection', (e) => window.__errs.push('rejection: ' + String(e.reason)));
  }
  true;
`;

const out = { mode, steps: [] };
const record = (name, value) => {
  out.steps.push({ name, value });
};

mkdirSync(OUT_DIR, { recursive: true });
const browserPath = findBrowser();
const browser = await launchBrowser({ browserPath, port, profileDir, width: 1600, height: 960 });
let cdp = null;
try {
  cdp = await attachPage({ port, pageUrl: baseUrl });
  await cdp.waitFor(`!!document.querySelector('#nav-audit') && document.getElementById('loading-overlay')?.classList.contains('hidden')`, 30000, '首屏没有加载完成');
  await cdp.evaluate(errorsBefore);

  // 先登录：会话写进 localStorage 后重载，页面启动时才会带上 Bearer
  const auth = await login();
  if (auth.ok) {
    await cdp.evaluate(
      `localStorage.setItem('campus_session', ${JSON.stringify(JSON.stringify(auth.session))}); true`,
    );
    await cdp.send('Page.reload', { ignoreCache: true });
    await cdp.waitFor(`!!document.querySelector('#nav-audit') && document.getElementById('loading-overlay')?.classList.contains('hidden')`, 30000, '登录后重载没有完成');
    await cdp.evaluate(errorsBefore);
    record('auth', {
      ok: true,
      username: auth.session.username,
      role: auth.session.role,
      displayName: auth.session.display_name,
    });
  } else {
    record('auth', { ok: false, user, reason: auth.reason });
  }

  record('first-screen', await cdp.evaluate(`document.body.dataset.view`));

  if (mode === 'audit') {
    await cdp.evaluate(`document.getElementById('nav-audit').click(); true`);
    await cdp.waitFor(`!!document.querySelector('#audit-body table.audit-table')`, 12000, '审计页没有渲染出表格');
    record('view', await cdp.evaluate(`document.body.dataset.view`));
    record('sub', await cdp.evaluate(`document.getElementById('audit-sub').textContent`));
    record('cards', await cdp.evaluate(`[...document.querySelectorAll('#audit-body .ops-metric')].map((el) => el.innerText.replace(/\\n/g, ' | '))`));
    record('filters', await cdp.evaluate(`[...document.querySelectorAll('#audit-body select')].map((el) => ({ name: el.dataset.audit, value: el.value, options: [...el.options].map((o) => o.textContent) }))`));
    record('rows', await cdp.evaluate(`document.querySelectorAll('#audit-body table.audit-table tbody tr:not(.ops-detail-row)').length`));
    record('first-rows', await cdp.evaluate(`[...document.querySelectorAll('#audit-body table.audit-table tbody tr:not(.ops-detail-row)')].slice(0, 6).map((tr) => [...tr.children].map((td) => td.innerText.replace(/\\n/g, ' ')).join(' ｜ '))`));
    record('pager', await cdp.evaluate(`document.querySelector('.audit-pager span')?.textContent`));
    record('nav-active', await cdp.evaluate(`document.querySelector('.nav-btn.active')?.textContent.trim()`));
    await cdp.screenshot(join(OUT_DIR, 'audit-1.png'));

    // 筛选：类型 = 故障单
    await cdp.evaluate(`(() => { const el = document.querySelector('select[data-audit="family"]'); el.value = 'incident'; el.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await cdp.waitFor(`document.querySelector('.audit-pager span')?.textContent.includes('共') && document.querySelectorAll('#audit-body table.audit-table tbody tr:not(.ops-detail-row)').length > 0`, 10000, '按类型筛选后没有结果');
    record('filtered-family', await cdp.evaluate(`({ pager: document.querySelector('.audit-pager span').textContent, actions: [...document.querySelectorAll('#audit-body table.audit-table tbody tr:not(.ops-detail-row) td:nth-child(3)')].map((td) => td.innerText.split(' · ')[0]), active: document.querySelector('select[data-audit="family"]').value })`));
    // 筛选：结果 = 仅被拒
    await cdp.evaluate(`(() => { const el = document.querySelector('select[data-audit="result"]'); el.value = 'rejected'; el.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await sleep(900);
    record('filtered-rejected', await cdp.evaluate(`({ pager: document.querySelector('.audit-pager span').textContent, results: [...document.querySelectorAll('#audit-body table.audit-table tbody tr:not(.ops-detail-row) td:nth-child(5)')].map((td) => td.innerText) })`));
    // 关键字
    await cdp.evaluate(`(() => { const el = document.querySelector('input[data-audit="q"]'); el.value = '不存在的关键字zzz'; el.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await cdp.waitFor(`document.querySelector('#audit-body .table-empty') !== null`, 10000, '关键字无结果时没有空状态');
    record('empty-state', await cdp.evaluate(`document.querySelector('#audit-body .table-empty').textContent`));
    // 恢复：全部时间 + 清空筛选
    await cdp.evaluate(`(() => { for (const name of ['range', 'family', 'operator', 'result', 'q']) { const el = document.querySelector('[data-audit="' + name + '"]'); if (name === 'range') el.value = '0'; else el.value = ''; el.dispatchEvent(new Event('change', { bubbles: true })); } return true; })()`);
    await cdp.waitFor(`!!document.querySelector('#audit-body table.audit-table')`, 10000, '清空筛选后表格没有恢复');
    record('all-time', await cdp.evaluate(`({ pager: document.querySelector('.audit-pager span').textContent, sub: document.getElementById('audit-sub').textContent })`));
    // 展开详情
    await cdp.evaluate(`document.querySelector('[data-audit-action="detail"]').click(); true`);
    await cdp.waitFor(`!!document.querySelector('#audit-body .audit-detail')`, 5000, '详情没有展开');
    record('detail', await cdp.evaluate(`[...document.querySelectorAll('#audit-body .audit-detail dt, #audit-body .audit-detail dd')].map((el) => el.textContent)`));
    await cdp.screenshot(join(OUT_DIR, 'audit-2.png'));
  } else if (mode === 'postmortem') {
    const pmState = `(() => {
      const root = document.querySelector('.ops-postmortem');
      if (!root) return null;
      const val = (sel) => root.querySelector(sel)?.value ?? null;
      return {
        status: root.querySelector('.pm-status')?.textContent,
        category: val('[data-pm-field="category"]'),
        root_cause: val('[data-pm-field="root_cause"]'),
        what_went_well: val('[data-pm-field="what_went_well"]'),
        what_went_wrong: val('[data-pm-field="what_went_wrong"]'),
        items: [...root.querySelectorAll('.pm-item-text')].map((el) => el.value),
      };
    })()`;
    await cdp.evaluate(`document.getElementById('nav-incidents').click(); true`);
    // 默认页签是"未处理"，可能没有单（空状态）：只要不再是"正在加载"就算渲染完
    await cdp.waitFor(`!document.getElementById('incidents-body').innerText.includes('正在加载')`, 12000, '故障单页没有渲染出来');
    await cdp.evaluate(`[...document.querySelectorAll('[data-ops="incident-filter"]')].find((b) => b.dataset.value === 'resolved')?.click(); true`);
    await cdp.waitFor(`!document.getElementById('incidents-body').innerText.includes('正在加载') && !!document.querySelector('[data-ops="incident-postmortem"]')`, 10000, '已解决列表里没有复盘按钮');
    record('resolved-rows', await cdp.evaluate(`[...document.querySelectorAll('#incidents-body table.ops-table tbody tr:not(.ops-detail-row)')].map((tr) => tr.children[1].innerText.split('\\n')[0])`));
    await cdp.evaluate(`document.querySelector('[data-ops="incident-postmortem"]').click(); true`);
    await cdp.waitFor(`!!document.querySelector('.ops-postmortem .pm')`, 12000, '复盘面板没有渲染出来');
    record('pm-title', await cdp.evaluate(`document.querySelector('.pm-title')?.textContent`));
    record('pm-summary', await cdp.evaluate(`document.querySelector('.pm-summary')?.textContent`));
    record('pm-chips', await cdp.evaluate(`[...document.querySelectorAll('.pm-chip')].map((el) => el.innerText.replace(/\\n/g, ' '))`));
    record('pm-timeline', await cdp.evaluate(`[...document.querySelectorAll('.pm-timeline li')].map((li) => li.innerText.replace(/\\n/g, ' | '))`));
    record('pm-facts', await cdp.evaluate(`[...document.querySelectorAll('.pm-facts li')].map((li) => li.innerText)`));
    record('before-draft', await cdp.evaluate(pmState));
    await cdp.evaluate(`[...document.querySelectorAll('#view-incidents, #view-incidents *')].forEach((el) => { el.scrollTop = 0; }); window.scrollTo(0, 0); true`);
    await cdp.screenshot(join(OUT_DIR, 'postmortem-1.png'));
    record('item-row-boxes', await cdp.evaluate(`[...document.querySelectorAll('.pm-items li')].map((li) => [...li.children].map((el) => { const r = el.getBoundingClientRect(); return el.tagName + ':' + Math.round(r.width) + 'x' + Math.round(r.height); }))`));
    // AI 草稿：Agent 未起时后端给规则模板草稿，起了则走真实模型。
    // 面板里已有保存过的内容时会弹确认框；草稿按钮重新可点才算草稿真正返回
    await cdp.evaluate(`document.querySelector('[data-pm-action="draft"]').click(); true`);
    await sleep(400);
    record('draft-confirm-shown', await cdp.evaluate(`!!document.querySelector('#confirm-ok')`));
    await cdp.evaluate(`document.querySelector('#confirm-ok')?.click(); true`);
    await cdp.waitFor(
      `document.querySelector('[data-pm-action="draft"]')?.disabled === false
        && document.querySelector('[data-pm-action="draft"]')?.textContent === 'AI 草稿'
        && document.querySelector('.pm-status')?.textContent.includes('有未保存的修改')`,
      40000,
      '草稿没有填进表单',
    );
    record('after-draft', await cdp.evaluate(pmState));
    // 人工修改 + 添加改进项（重绘后输入框的值应来自面板状态，不是丢失）
    await cdp.evaluate(`(() => {
      const root = document.querySelector('.ops-postmortem');
      const el = root.querySelector('[data-pm-field="root_cause"]');
      el.value += '（人工补充：已现场确认）';
      el.dispatchEvent(new Event('input', { bubbles: true }));
      const add = root.querySelector('[data-pm-new]');
      add.value = '人工添加的改进项';
      root.querySelector('[data-pm-action="add"]').click();
      return true;
    })()`);
    record('after-edit', await cdp.evaluate(pmState));
    await cdp.evaluate(`document.querySelector('[data-pm-action="save"]').click(); true`);
    await cdp.waitFor(
      `document.querySelector('[data-pm-action="save"]')?.disabled === false
        && document.querySelector('.pm-status')?.textContent.startsWith('已保存')`,
      15000,
      '保存后状态没有变成已保存',
    );
    record('after-save', await cdp.evaluate(pmState));
    record('item-row-boxes-after', await cdp.evaluate(`[...document.querySelectorAll('.pm-items li')].map((li) => [...li.children].map((el) => { const r = el.getBoundingClientRect(); return el.tagName + ':' + Math.round(r.width) + 'x' + Math.round(r.height); }))`));
    await cdp.evaluate(`[...document.querySelectorAll('#view-incidents, #view-incidents *')].forEach((el) => { el.scrollTop = 0; }); window.scrollTo(0, 0); true`);
    await cdp.screenshot(join(OUT_DIR, 'postmortem-2.png'));
    await cdp.evaluate(`document.querySelector('.pm').scrollIntoView({ block: 'start' }); true`);
    await cdp.screenshot(join(OUT_DIR, 'postmortem-3.png'));
    // 收起再展开：内容应从后端读回
    await cdp.evaluate(`document.querySelector('[data-ops="incident-postmortem"]').click(); true`);
    await cdp.evaluate(`document.querySelector('[data-ops="incident-postmortem"]').click(); true`);
    await cdp.waitFor(`!!document.querySelector('.ops-postmortem .pm') && document.querySelector('.pm-status')?.textContent.startsWith('已保存')`, 10000, '重新展开后没有读回已保存的复盘');
    record('reopened', await cdp.evaluate(pmState));
    // 故障单时间线里应有「保存复盘」
    await cdp.evaluate(`document.querySelector('[data-ops="incident-postmortem"]').click(); true`);
    await cdp.evaluate(`document.querySelector('[data-ops="incident-detail"]').click(); true`);
    await cdp.waitFor(`!!document.querySelector('#incidents-body .ops-timeline')`, 5000, '时间线没有展开');
    record('incident-timeline-last', await cdp.evaluate(`[...document.querySelectorAll('#incidents-body .ops-timeline li')].slice(-2).map((li) => li.innerText)`));
  } else if (mode === 'reports') {
    const waitTab = (key) =>
      cdp.waitFor(
        `document.querySelector('.report-toolbar .page-filter.active')?.dataset.value === '${key}'
          && !!document.querySelector('#report-body .report-grid')`,
        15000,
        `报表页没有切到 ${key}`,
      );
    const snapshot = `(() => {
      const body = document.getElementById('report-body');
      const text = (el) => (el ? el.innerText.replace(/\\n/g, ' | ') : null);
      return {
        sub: document.getElementById('report-sub').textContent,
        metrics: [...body.querySelectorAll('.report-metrics .ops-metric')].map((el) => ({
          label: el.querySelector('span')?.textContent,
          value: el.querySelector('strong')?.textContent,
          hint: el.querySelector('small')?.textContent,
          tone: [...el.classList].filter((name) => name !== 'ops-metric').join(' '),
        })),
        notes: [...body.querySelectorAll('.report-note')].map((el) => (el.classList.contains('warn') ? '[提醒] ' : '[口径] ') + el.textContent),
        cards: [...body.querySelectorAll('.report-card')].map((card) => ({
          title: card.querySelector('.ops-card-head h3')?.textContent,
          summary: card.querySelector('.ops-card-head .ops-muted')?.textContent,
          rows: card.querySelectorAll('tbody tr').length,
          firstRows: [...card.querySelectorAll('tbody tr')].slice(0, 4).map((tr) => [...tr.children].map((td) => td.innerText.replace(/\\n/g, ' ')).join(' ｜ ')),
          bars: [...card.querySelectorAll('.report-bar-row')].map((row) => row.innerText.replace(/\\n/g, ' ')),
          list: [...card.querySelectorAll('.report-list li')].map((li) => li.innerText.replace(/\\n/g, ' ')),
          facts: [...card.querySelectorAll('.report-facts')].map((dl) => dl.innerText.replace(/\\n/g, ' ')),
          notesInCard: [...card.querySelectorAll('.ops-note')].map((el) => el.innerText),
          strips: [...card.querySelectorAll('.report-strip')].map((strip) => ({
            label: strip.querySelector('.report-strip-label')?.textContent,
            value: strip.querySelector('.report-strip-value')?.textContent,
            axis: [...strip.querySelectorAll('.report-strip-axis span')].map((el) => el.textContent),
            cols: strip.querySelectorAll('.report-col').length,
            lit: [...strip.querySelectorAll('.report-col')].filter((col) => parseFloat(getComputedStyle(col, '::after').height) > 0).length,
            colWidth: Math.round(strip.querySelector('.report-col')?.getBoundingClientRect().width || 0),
            titles: [...strip.querySelectorAll('.report-col')].slice(0, 3).map((col) => col.title),
          })),
          foot: card.querySelector('.report-card-foot')?.innerText.replace(/\\n/g, ' ') || null,
          box: (() => {
            const r = card.getBoundingClientRect();
            return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
          })(),
        })),
      };
    })()`;
    const entityRows = `(() => {
      const card = [...document.querySelectorAll('.report-card')].find((item) => item.querySelector('tbody'));
      return card ? [...card.querySelectorAll('tbody tr')].map((tr) => [...tr.children].map((td) => td.innerText.replace(/\\n/g, ' ')).join(' ｜ ')) : null;
    })()`;

    await cdp.evaluate(`document.getElementById('nav-reports').click(); true`);
    await waitTab('7d');
    record('view', await cdp.evaluate(`document.body.dataset.view`));
    record('nav-active', await cdp.evaluate(`document.querySelector('.nav-btn.active')?.textContent.trim()`));
    record('7d', await cdp.evaluate(snapshot));
    await cdp.evaluate(`[...document.querySelectorAll('#view-reports, #view-reports *')].forEach((el) => { el.scrollTop = 0; }); true`);
    await cdp.screenshot(join(OUT_DIR, 'reports-1.png'));
    await cdp.evaluate(`[...document.querySelectorAll('#report-body .report-card')].find((card) => card.querySelector('[data-report-filter="devices"]'))?.scrollIntoView({ block: 'start' }); true`);
    await cdp.screenshot(join(OUT_DIR, 'reports-2.png'));

    await cdp.evaluate(`document.querySelector('[data-report-action="window"][data-value="24h"]').click(); true`);
    await waitTab('24h');
    record('24h', await cdp.evaluate(snapshot));
    await cdp.evaluate(`[...document.querySelectorAll('#view-reports, #view-reports *')].forEach((el) => { el.scrollTop = 0; }); true`);
    await cdp.screenshot(join(OUT_DIR, 'reports-3.png'));

    await cdp.evaluate(`document.querySelector('[data-report-action="window"][data-value="30d"]').click(); true`);
    await waitTab('30d');
    const thirty = await cdp.evaluate(snapshot);
    record('30d', { ...thirty, cards: thirty.cards.map((card) => ({ title: card.title, summary: card.summary, strips: card.strips })) });

    // 回到近 7 天。明细默认只显示有不可用记录的：取消勾选看全量，再勾回去看筛选
    await cdp.evaluate(`document.querySelector('[data-report-action="window"][data-value="7d"]').click(); true`);
    await waitTab('7d');
    const cardRows = (key) => `(() => {
      const card = [...document.querySelectorAll('.report-card')].find((item) => item.querySelector('[data-report-filter="${key}"]'));
      if (!card) return null;
      const box = card.querySelector('[data-report-filter="${key}"]').checked;
      const rows = [...card.querySelectorAll('tbody tr')].map((tr) => [...tr.children].map((td) => td.innerText.replace(/\\n/g, ' ')).join(' ｜ '));
      const empty = card.querySelector('.table-empty')?.textContent || null;
      return { checked: box, count: rows.length, rows: rows.slice(0, 6), empty, foot: card.querySelector('.report-card-foot')?.innerText.replace(/\\n/g, ' ') || null };
    })()`;
    record('default-devices', await cdp.evaluate(cardRows('devices')));
    record('default-hosts', await cdp.evaluate(cardRows('hosts')));
    await cdp.evaluate(`[...document.querySelectorAll('.report-card')].find((card) => card.querySelector('[data-report-filter="devices"]'))?.scrollIntoView({ block: 'start' }); true`);
    await cdp.screenshot(join(OUT_DIR, 'reports-4.png'));
    for (const key of ['devices', 'hosts']) {
      await cdp.evaluate(`[...document.querySelectorAll('.report-card')].find((card) => card.querySelector('[data-report-filter="${key}"]'))?.querySelector('[data-report-filter="${key}"]').click(); true`);
    }
    await sleep(300);
    record('all-devices', await cdp.evaluate(cardRows('devices')));
    record('all-hosts', await cdp.evaluate(cardRows('hosts')));
    await cdp.screenshot(join(OUT_DIR, 'reports-5.png'));
    // 把筛选勾回去，再看近 24 小时：设备没有不可用记录 → 空状态，勾选框还在
    for (const key of ['devices', 'hosts']) {
      await cdp.evaluate(`[...document.querySelectorAll('.report-card')].find((card) => card.querySelector('[data-report-filter="${key}"]'))?.querySelector('[data-report-filter="${key}"]').click(); true`);
    }
    await cdp.evaluate(`document.querySelector('[data-report-action="window"][data-value="24h"]').click(); true`);
    await waitTab('24h');
    record('24h-devices-no-downtime', await cdp.evaluate(cardRows('devices')));
    record('24h-hosts', await cdp.evaluate(cardRows('hosts')));
    await cdp.evaluate(`[...document.querySelectorAll('.report-card')].find((card) => card.querySelector('[data-report-filter="devices"]'))?.scrollIntoView({ block: 'start' }); true`);
    await cdp.screenshot(join(OUT_DIR, 'reports-6.png'));
  } else {
    throw new Error(`未知模式：${mode}`);
  }

  record('page-errors', await cdp.evaluate(`window.__errs`));
  record('runtime-error-box', await cdp.evaluate(`document.getElementById('runtime-error')?.classList.contains('hidden') ? 'hidden' : document.getElementById('runtime-error')?.textContent`));
  out.ok = true;
} catch (error) {
  out.ok = false;
  out.error = String(error?.stack || error);
  if (cdp) {
    try {
      await cdp.screenshot(join(OUT_DIR, `${mode}-error.png`));
    } catch {
      /* 截图失败不影响结论 */
    }
  }
} finally {
  await closeBrowser({ browser, cdp, profileDir });
  try {
    rmSync(profileDir, { recursive: true, force: true });
  } catch {
    /* Windows 文件锁，忽略 */
  }
}
console.log(JSON.stringify(out, null, 1));
process.exit(out.ok ? 0 : 1);
