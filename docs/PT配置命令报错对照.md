# PT 配置命令报错对照表（实际踩坑记录）

> 来源：2026-11-24～29 在 Packet Tracer 9.0.0 里逐台搭建校园网拓扑的真实排障记录。
> 用途：①手工粘贴配置报错时对照排查；②理解平台「生成配置」为什么长那样——
> **生成器已把这些坑全部内置规避**，照它输出的配置贴不会踩下面绝大多数坑。
> 注意：个别命令报错不代表粘贴失败，要看完整段执行完、最后 write memory 是否 OK。

## 一、报错原文 → 原因 → 改法

### `% Invalid input detected` — crypto map / tunnel 系列在 SVI 上

- 现象：`interface Vlan90` 下 `crypto map CMAP` 报 Invalid input；`tunnel source Vlan90`（名字与 IP 两种形式）都报 Invalid input；同命令在物理三层口（如 Gi0/0/0）正常。
- 原因：PT 对 SVI（交换虚拟接口）裁剪了加密/隧道功能，与命令语法无关。
- 改法：出口互联放弃隧道/加密，用明文静态路由；IPsec 配置备好留档，生产环境挂物理三层口。

### `% Invalid input detected` — 二层交换口上配 `ip address`

- 现象：ISR4331 的 Gi0/1/0～Gi0/1/3、Gi0/2/0～Gi0/2/3 下 `ip address` 报 Invalid input；`no switchport` 报 Incomplete command。
- 原因：这些口是二层交换模块口，不是三层路由口。三层口只有 Gi0/0/0～Gi0/0/2，其中 Gi0/0/2 在连线菜单里选不到。
- 改法（WAN 口标准套路）：`interface Gi0/1/0` 下 `switchport mode access` + `switchport access vlan 90` → `interface Vlan90` 下配 `ip address` / `ip nat outside`。ISP 侧同理用 Vlan91。

### `% Invalid input detected` — ACL 里的 `time-exceeded`

- 现象：`permit icmp any … time-exceeded` 报 Invalid input；同族的 `echo-reply`、`unreachable` 正常。
- 代价：校内 tracert 外网时中间跳显示 `* * *`（平台路径追踪走 NC flow-analysis，不受影响）。
- 改法：出口 ACL 不写这一行。

### `% Invalid input detected` — 全局 `vlan 90` 命令

- 现象：ISR4331 上敲 `vlan 90` 报 Invalid input；但 `switchport access vlan 90` 会提示 `Creating vlan 90` 自动创建。
- 改法：不用先建 VLAN，直接划 access vlan。

### `% Invalid input detected` — 隧道接口 `description`

- 现象：`interface Tunnel0` 下 `description …` 报 Invalid input；同接口的 `ip address` / `tunnel source` / `tunnel destination` 正常。
- 影响：纯外观，参数不受影响。

### `% Incomplete command` / 被拒删 — crypto 对象删除顺序

- 现象：先删 `crypto ipsec transform-set` 被拒（对象仍被 crypto map 引用）。
- 改法：删除顺序必须是 crypto map（挂接口的那条）→ transform-set → IKE 策略；被引用对象不可先删。

### 命令"没报错但没生效" — 接口模式下的全局命令被静默丢弃

- 现象：补丁里 `interface Tunnel0` 段之后紧跟 `ip route …`，粘贴无报错但路由不在表里。
- 原因：接口配置段之间只有 `!` 注释分隔——注释不会退出接口模式，全局命令落在接口模式里被 PT 静默丢弃（真 IOS 会接受子模式下的全局命令）。
- 改法：接口段之后显式 `exit` 再写全局命令；贴完用 `show ip route | include <目标>` 验证关键路由确实在表里。手工敲过的 /32 主机路由出现过"当时无报错、后来消失"的情况——关键路由必须复查。

### NAT — `interface Vlan90` 不能作 overload 出口

- 现象：`ip nat inside source list 1 interface Vlan90 overload` 不被接受。
- 改法：用地址池指同一个地址：`ip nat pool WAN 10.0.1.2 10.0.1.2 netmask 255.255.255.252` + `ip nat inside source list NAT-OK pool WAN overload`。

### 粘贴整段配置被吞 — `enable` 弹 Password 提示

- 现象：设备已有 enable 密码时，整段粘贴里的 `enable` 行弹出 Password 提示并吞掉下一行，后面全部命令落在用户模式报 Invalid input。
- 改法：粘贴前先手动 `enable` 输密码，看到 `#` 提示符再整段粘贴（生成器输出的配置已含 `enable` + `configure terminal`，手动先 enable 过就没事）。

### 粘贴时机 — 控制台空闲/命令执行中

- 现象：控制台空闲后处于 "Press RETURN" 状态，粘贴的第一行被当作回车吃掉；ping 等命令执行中粘进来的行被丢弃。
- 改法：粘贴前先敲一下回车；逐条送需要回显结果的命令（如 ping）。

### NC 不认 — 2911 型号

- 现象：NC 清单里 2911 列为 Unsupported，健康度上不去。
- 改法：路由器一律用 ISR4331。

## 二、模型能力速查（配置前先看）

| 设备 | 三层口 | 二层口 | WAN 地址套路 | 备注 |
|---|---|---|---|---|
| ISR4331 | Gi0/0/0～0/0/2（0/0/2 连线选不到） | Gi0/1/0～0/1/3、Gi0/2/0～0/2/3 | 划 access vlan → Vlan90/91 SVI 承载 | 无全局 vlan 命令；NC 支持 |
| 3650-24PS | Gi1/0/1～24（no switchport 作三层） | 同号口二层用 | SVI + HSRP | 启动要 1~2 分钟 |
| 2960-24TT | — | Gi0/1～2 上行 + Fa0/1～24 终端 | Vlan1/Vlan10 管理地址 | ip default-gateway 指网关 |

通用规则：交换机间互联 `switchport mode trunk` + `switchport trunk allowed vlan …`；跨网段网关 `ip routing`（三层）+ SVI；二层管理 `ip default-gateway`。

## 三、贴完配置的验证清单

1. `write memory` 返回 OK（最后一段必须有，否则重启丢配置）；
2. `show ip interface brief`——关键口 up/up、地址正确；
3. `show ip route`——静态路由/默认路由在表（重点复查 /32 与浮动备份路由）；
4. `show ip ospf neighbor`——FULL 才算通；
5. `show standby brief`——一台 Active 一台 Standby；
6. `show interfaces trunk`——allowed vlan 与设计一致；
7. `show ip nat translations`——内网 ping 外网后有表项；
8. NC 里设备 1~2 分钟后变 Managed（发现种子不能用 HSRP 虚地址）。

## 四、已知但不用处理的怪癖

- NC 清单"管理地址"由 NC 自己挑某个接口地址显示（规则不明），不影响纳管与采集；
- NC 主机表会留下残留记录：一是空 id 的记录（API 删不掉）；二是主机换 IP 后旧地址那条——不会消失，
  而且 ping 永远失败（PC-TS1 从 192.168.40.21 换到 192.168.60.21 后实测出现）。平台已容错：空 id 按备用键
  去重，同 MAC 的多条按一块网卡合并（保留 ping 成功的），不会再因此误报主机离线；
- NC 告警/健康问题的时间戳滞后于实际状态（平台用双时间基准 corrected）。
