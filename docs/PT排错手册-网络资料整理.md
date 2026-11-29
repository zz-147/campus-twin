# PT/思科配置排错手册（网络资料整理，未全部实测）

> 来源：Cisco 官方文档与社区、CCNA 社区、CSDN 实战文章的网络资料整理（2026-11-29 检索），
> **未在本项目全部实测**；本项目已实测验证的坑见《PT配置命令报错对照.md》。
> 用途：搭建/改造拓扑遇到故障时按现象对照排查；生成器输出的配置已规避大部分坑。

## 一、"Invalid input detected" 的四种通用原因

1. **命令模式错误（最常见）**：在 `(config)#` 全局模式下敲 `show` 等 EXEC 模式命令。
   改法：先 `exit` 退出，或加 `do` 前缀（`do show ip route`）。
2. **PT 简化 IOS 未实现该命令**：PT 只实现真实 IOS 的子集（如 `ip http server`、
   `show inventory` 在部分 PT 版本不可用）——报错≠你语法错了。用 `?` 查当前模式
   可用命令，或对照 PT 官方支持命令表（ptnetacad.net help）。
3. **拼写/参数错**：`^` 符号指向出错位置；Tab 补全 + `?` 逐段确认。
4. **敲错命令触发 DNS 解析卡死**：输入不存在命令后长时间无响应——`no ip domain-lookup`
   关掉（本项目所有设备配置已含此行）。

## 二、Trunk / VLAN 类故障

### native VLAN 不匹配

- 现象：日志刷 `%CDP-4-NATIVE_VLAN_MISMATCH`；线是好的但业务时通时断、DHCP 间歇失败。
- 原因：trunk 两端 native VLAN 不同（默认都是 1，一端改过就对不上）。
- 改法：两端 `show interfaces trunk` 对比 Port / Vlans allowed / Native 列；不一致的一端
  `switchport trunk native vlan <id>` 改成一致（或两端都不动 native）。

### allowed VLAN 不一致 / VLAN 未创建

- 现象：某 VLAN 跨交换机不通，同交换机内正常。
- 排查：两端 `show interfaces trunk` 的 allowed 列表都要包含该 VLAN；`show vlan brief`
  确认端口已划入该 VLAN 且 VLAN 存在（划 access vlan 会自动创建，但 trunk 放行不会）。
- 改法：trunk 上 `switchport trunk allowed vlan add <id>`（注意用 add 追加，直接覆盖
  会把其他 VLAN 挤掉）；确认对端也放行。

### 端口没划 VLAN / 划错

- 现象：终端 ping 不通网关，但同 VLAN 其他终端正常。
- 排查：`show vlan brief` 看端口归属；`show interfaces status`（如支持）。
- 改法：`switchport mode access` + `switchport access vlan <id>`。

## 三、OSPF 邻居故障

### 卡在 INIT

- 含义：收到对方 Hello 但对方收不到我的（单向 Hello）。
- 常见原因：ACL 拦了协议包、hello/dead 定时器不一致、子网掩码不一致、区域号不一致、单向链路。
- 排查：两端对比 `show ip ospf interface <int>`（hello/dead/area/掩码）。

### 卡在 EXSTART/EXCHANGE

- 含义：Hello 正常但数据库描述包（DBD）协商不过去——**几乎总是 MTU 不匹配**。
- 改法：两端 MTU 改一致；或一侧 `ip ospf mtu-ignore`（PT 对该命令支持视版本而定）。

### 邻居为空

- 排查顺序：接口 up/up 且直连 ping 通 → `router ospf` 的 network 宣告覆盖互联网段且
  两端 area 一致 → 掩码一致（/30 对 /30）→ `show ip ospf interface` 确认接口已启用 OSPF。
- 注意：PT 里设备刚启动 OSPF 要等 1~2 分钟。

## 四、HSRP 类故障

- 现象：终端 ping 网关虚地址不通；两台都 Active；主恢复不回切。
- 排查：同一 VLAN 的 standby 组号与虚地址两端一致；priority 高者为主；需要回切必须配
  `standby <group> preempt`；两核心之间必须有互联链路（心跳断了各自为政）。
- 验证：`show standby brief`。

## 五、DHCP 类故障

### 中继（ip helper-address）不生效

- 排查顺序：
  1. helper 指向的地址是**DHCP 服务器本身**（指错服务器 IP 是最高频错误）；
  2. 路由器/三层设备 DHCP 服务开着（`service dhcp`，PT 路由器上默认可开）；
  3. 网关 SVI 到服务器之间路由可达（SVI up、有回程路由）；
  4. 服务器地址池的 network/gateway 覆盖中继网段、池没有与其他网段重叠；
  5. PC 端口 access VLAN 与池网段对应。
- 验证：PC `ipconfig /renew` 拿到池内地址。

## 六、NAT 类故障

- 现象：内网上不了外网；`show ip nat translations` 为空。
- 排查顺序：
  1. inside/outside 方向没标反（内网口 inside、外网口 outside）；
  2. NAT ACL 匹配了要转换的源网段（permit 了没有？deny 了不该 deny 的？）；
  3. overload 出口配置生效（PT 不接受 SVI 作 overload 出口时用地址池指同一地址）；
  4. 默认路由指向外网方向存在。
- 验证：内网 ping 外网后 `show ip nat translations` 有表项；外网主动进内网被拒（NAT≠防火墙，出入向 ACL 另行检查）。

## 七、端口安全（port-security）误锁

- 现象：换了台设备接上（或 sticky MAC 换口），端口变 err-disabled（橙黄灯），日志
  `%PORTSECURITY-2-PSECURE_VIOLATION` / `psecure-violation`。
- 恢复步骤（PT 标准做法）：
  1. `show port-security interface <int>` 确认 violation；
  2. 清掉旧 sticky MAC：接口配置下 `no switchport port-security mac-address sticky <mac>`
     （或整条 sticky 重学）；
  3. `shutdown` + `no shutdown` 重新拉起端口（PT 对 errdisable 自动恢复支持有限，就用这对命令）；
  4. 可选：`errdisable recovery cause psecure-violation` + `errdisable recovery interval <秒>`。
- 注意：sticky MAC 写进 running-config，只 shut/no shut 不清 sticky 会再次 err-disable。

## 八、STP / 环路类

- 现象：全网卡顿、MAC 表震荡、CPU 飙升、广播包指数增长——典型二层环路。
- 排查：找重复链路（同一对设备之间两条线）；接终端的口没开 portfast 时拓扑变化会瞬断。
- 改法：接入终端口 `spanning-tree portfast`（只限接终端，接交换机的口开了会埋环路隐患）；
  冗余链路交给 STP，不要私自并线；排查期间可临时拔可疑线观察风暴是否停止。

## 九、通用排查流程（自底向上）

1. 物理层：线连对口了吗（注意 4331 三层口/二层口区别）、接口 up/up？
2. 二层：VLAN 存在？端口划对？trunk 两端 allowed/native 一致？
3. 三层：地址/掩码对？网关指向对？路由表有去程+回程？
4. 业务层：DHCP 池/helper、NAT 方向/ACL、ACL 顺序（先 permit 特例后 deny 大段）；
5. 全程用 `show` 验证而不是猜——每改一步 show 一次。

## 参考来源

- Cisco 官方：Errdisable 端口恢复、OSPF EXSTART（MTU）TAC 文档、PT 官方支持命令表
  （ptnetacad.net/help）
- Cisco Community：crypto map 与隧道口、DHCP VLAN 中继、SVI 三层命令受限等主题帖
- CCNA 社区（Reddit r/ccna / r/Cisco）：GRE 隧道路由缺失、native VLAN 不匹配、端口安全 sticky
- CSDN 校园网实战系列：VLAN/OSPF/NAT 排错、抓包验证、trunk 两端对比法
- Network Engineering Stack Exchange / Spiceworks / Ping Labz 等 DHCP 中继与 VLAN 排错帖

## 十、常见问题速答

- **端口被端口安全锁死了怎么恢复？**——这是 err-disable 状态（换设备接上/sticky MAC 换口触发）。清掉旧 sticky MAC（`no switchport port-security mac-address sticky <mac>`）再 `shutdown` + `no shutdown` 拉起端口；只 shut/no shut 不清 sticky 会再次锁死。
- **交换机之间的线灯是绿的但有的 VLAN 不通？**——查 trunk 两端 `show interfaces trunk` 的 allowed 列表和 native VLAN 是否一致（native mismatch 常见日志 `%CDP-4-NATIVE_VLAN_MISMATCH`）。
- **配了默认路由还是上不了网？**——按顺序查：NAT inside/outside 方向 → NAT ACL 是否 permit 源网段 → overload 出口（SVI 不行就用地址池）→ 外网口 ACL 没把回包拦掉。
- **OSPF 邻居一直是 INIT/EXSTART 不变 FULL？**——INIT 是单向 Hello（查 ACL/掩码/区域/timer），EXSTART 几乎总是 MTU 不匹配（两端改一致或 ip ospf mtu-ignore）。
- **PC 拿不到 DHCP 地址？**——helper 指到 DHCP 服务器本机了吗（指错 IP 最高频）→ `service dhcp` 开了吗 → 网关到服务器路由通吗 → 池的 network 覆盖这个网段吗。
