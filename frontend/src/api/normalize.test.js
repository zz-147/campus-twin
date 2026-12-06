import { describe, expect, it } from 'vitest';

import {
  deriveStatusKind,
  normalizeAlert,
  parseTimestamp,
} from './normalize.js';

describe('parseTimestamp', () => {
  it('epoch 秒 / 毫秒统一为秒', () => {
    expect(parseTimestamp(1700000000)).toBe(1700000000);
    expect(parseTimestamp(1700000000000)).toBe(1700000000);
  });

  it('ISO 字符串按 UTC 解析', () => {
    expect(parseTimestamp('2026-12-06T08:00:00Z')).toBe(
      Date.parse('2026-12-06T08:00:00Z') / 1000,
    );
  });

  it('空值与非法字符串返回 null', () => {
    expect(parseTimestamp('')).toBeNull();
    expect(parseTimestamp(null)).toBeNull();
    expect(parseTimestamp(undefined)).toBeNull();
    expect(parseTimestamp('not-a-date')).toBeNull();
  });
});

describe('deriveStatusKind', () => {
  it('不可达优先于其它状态', () => {
    expect(deriveStatusKind({ reachability: 'Unreachable', collectionStatus: 'Managed' }))
      .toBe('unreachable');
  });

  it('已纳管', () => {
    expect(deriveStatusKind({ collectionStatus: 'Managed' })).toBe('managed');
  });

  it('主机 ping 成功视为在线', () => {
    expect(deriveStatusKind({ pingStatus: 'SUCCESS' })).toBe('managed');
  });

  it('无信息时归为 unknown', () => {
    expect(deriveStatusKind({})).toBe('unknown');
  });
});

describe('normalizeAlert', () => {
  it('映射关键字段与依赖抑制标记', () => {
    const entry = normalizeAlert({
      id: 7,
      alert_type: 'metric_high',
      severity: 'warning',
      title: '指标超阈值：cpu_pct',
      detail: '连续 3 轮高于阈值',
      state: 'active',
      dedup_key: 'metric_high:d1:cpu_pct:-',
      device_id: 'd1',
      suppressed_by: 'device_unreachable:d1',
      observed_at: 1700000000,
    });

    expect(entry.alertId).toBe(7);
    expect(entry.alertType).toBe('metric_high');
    expect(entry.severity).toBe('warning');
    expect(entry.state).toBe('active');
    expect(entry.suppressedBy).toBe('device_unreachable:d1');
    expect(entry.maintenance).toBe(false);
    expect(entry.observedAt).toBe(1700000000);
  });

  it('维护标注透传', () => {
    const entry = normalizeAlert({
      alert_type: 'host_down',
      severity: 'critical',
      title: '主机离线',
      state: 'active',
      maintenance: true,
      maintenance_window: '夜间割接',
    });
    expect(entry.maintenance).toBe(true);
    expect(entry.maintenanceWindow).toBe('夜间割接');
  });

  it('空对象兜底为可用结构', () => {
    const entry = normalizeAlert({});
    expect(typeof entry.title).toBe('string');
    expect(entry.severity).toBeTruthy();
    expect(entry.suppressedBy).toBe('');
  });
});
