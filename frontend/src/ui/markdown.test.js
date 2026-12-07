import { describe, expect, it } from 'vitest';

import { renderMarkdown } from './markdown.js';

describe('renderMarkdown 安全性', () => {
  it('转义原始 HTML，脚本不会变成标签', () => {
    const html = renderMarkdown('<script>alert(1)</script>');
    expect(html).not.toContain('<script>');
    expect(html).toContain('&lt;script&gt;');
  });

  it('代码块内容整体转义', () => {
    const html = renderMarkdown('```\n<script>x</script>\n```');
    expect(html).not.toContain('<script>x</script>');
    expect(html).toContain('&lt;script&gt;');
  });

  it('链接只允许 http(s)，javascript: 置为 #', () => {
    const ok = renderMarkdown('[文档](https://example.com/a)');
    expect(ok).toContain('href="https://example.com/a"');

    const bad = renderMarkdown('[点我](javascript:alert(1))');
    expect(bad).not.toContain('javascript:');
    expect(bad).toContain('href="#"');
  });

  it('属性注入被转义', () => {
    const html = renderMarkdown('[x](https://a.com/"onmouseover="alert(1))');
    // 引号被转义（双重转义为 &amp;quot;），无法闭合 href 属性注入新属性
    expect(html).not.toContain('"onmouseover="');
    expect(html).toContain('&amp;quot;');
  });
});

describe('renderMarkdown 语法', () => {
  it('标题 / 加粗 / 行内代码', () => {
    const html = renderMarkdown('# 标题\n\n这是 **加粗** 和 `code`');
    expect(html).toContain('<h1');
    expect(html).toContain('<strong>加粗</strong>');
    expect(html).toContain('<code>code</code>');
  });

  it('无序列表与分割线', () => {
    const html = renderMarkdown('- 一\n- 二\n\n---');
    expect(html).toContain('<ul');
    expect(html.match(/<li>/g)).toHaveLength(2);
    expect(html).toContain('<hr');
  });

  it('表格渲染表头与单元格', () => {
    const html = renderMarkdown('| A | B |\n| --- | --- |\n| 1 | 2 |');
    expect(html).toContain('<table');
    expect(html).toContain('<th>A</th>');
    expect(html).toContain('<td>1</td>');
  });

  it('空输入返回空串', () => {
    expect(renderMarkdown('')).toBe('');
    expect(renderMarkdown(null)).toBe('');
  });
});
