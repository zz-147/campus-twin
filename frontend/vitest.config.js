import { defineConfig } from 'vitest/config';

// 前端单测：只测纯函数（数据归一化 / Markdown 渲染），不需要 DOM 环境。
export default defineConfig({
  test: {
    include: ['src/**/*.test.js'],
    environment: 'node',
    reporters: ['default'],
  },
});
