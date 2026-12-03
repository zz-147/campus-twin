# -*- coding: utf-8 -*-
"""生成「现场演示速查卡」PNG（面试现场手机看/打印）。"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(r"D:\zdsh\campus-twin\docs\现场演示速查卡.png")
W = 1200
FONT = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"

BG = (13, 20, 32)
CARD = (22, 34, 52)
CYAN = (56, 189, 248)
GREEN = (74, 222, 128)
AMBER = (251, 191, 36)
RED = (248, 113, 113)
TEXT = (226, 232, 240)
MUTED = (148, 163, 184)

font_title = ImageFont.truetype(FONT_BOLD, 46)
font_h1 = ImageFont.truetype(FONT_BOLD, 32)
font_h2 = ImageFont.truetype(FONT_BOLD, 26)
font_body = ImageFont.truetype(FONT, 23)
font_small = ImageFont.truetype(FONT, 20)


def wrap(draw, text, font, max_w):
    lines = []
    for raw in text.split("\n"):
        if not raw:
            lines.append("")
            continue
        line = ""
        for ch in raw:
            if draw.textlength(line + ch, font=font) <= max_w:
                line += ch
            else:
                if line:
                    lines.append(line)
                line = ch
        lines.append(line)
    return lines


def main():
    pad = 44
    blocks = []

    def title(t):
        blocks.append(("title", t))

    def h1(t, color=CYAN):
        blocks.append(("h1", (t, color)))

    def h2(t):
        blocks.append(("h2", t))

    def body(t, color=TEXT):
        blocks.append(("body", (t, color)))

    def gap(h=10):
        blocks.append(("gap", h))

    title("现场演示速查卡")
    body("校园网络数字孪生运维平台 · 面试现场版（打印/手机看）", MUTED)
    gap(18)

    h1("0 · 开始前 60 秒自检")
    body("① PT 打开 campus-final.pkt，NC 开启 Real World Access（58000）")
    body("② 双击 tools\\demo_start.cmd，浏览器 http://127.0.0.1:5173/ 按 F5")
    body("③ 顶部应显示：PT NC 真实采集 / 已连接 / 5·5 设备 / 新鲜度 < 2s", GREEN)
    body("异常：tools\\demo_stop.cmd → 重新 demo_start.cmd", AMBER)
    gap(16)

    h1("1 · 推荐演示顺序（8 分钟）")
    steps = [
        ("大屏真实数据（30s）", "点设备看详情；指数据来源/新鲜度"),
        ("真实故障注入（60s）", "PT shutdown → 5s 内大屏 critical 告警；no shutdown → 恢复"),
        ("AI 排障（60s）", "问「教学楼 PC-JX1 掉线了，帮我排查」；展开执行 trace"),
        ("路径追踪（30s）", "PC-JX1 → Server-1，4 跳高亮"),
        ("加设备（60s）", "问「教学楼加一台 PC」→ 接入方案 + 操作卡片，确认后出现在 3D 场景"),
        ("配置文档（40s）", "回答底部「下载配置文档」按钮→ 打开含完整 CLI；代码块「复制」"),
        ("删除设备（30s）", "问「把刚才加的设备删掉」→ 危险确认卡片 → 确认移除"),
        ("飞书通知（40s）", "PT 注入故障 → 飞书群红卡；恢复 → 绿卡"),
        ("测试证明（60s）", "pytest 209 / 291；口述 38 场景 100%（离线 mock）"),
        ("收尾（20s）", "可实习、感谢"),
    ]
    for i, (a, b) in enumerate(steps, 1):
        body(f"{i:02d}. {a}  —  {b}", TEXT)
    gap(16)

    h1("2 · 面试官说「现场测一下」→ 给他选")
    for t in [
        "想看真实数据？ → 在 PT 关一个端口，5 秒看告警",
        "想看 AI？ → 问：整体状态 / PC-JX1 掉线排查 / 教学楼加一台 PC",
        "想看我写代码？ → 打开配置文档 artifact + agent 工具 trace",
        "想看测试？ → 现场跑 pytest（后端约 20s，Agent 约 80s）",
        "想看知识库？ → 问 NC 约束/配置问题，看 [K1] 引用",
    ]:
        body("• " + t)
    gap(16)

    h1("3 · 命令速查")
    for t in [
        "cd D:\\zdsh\\campus-twin",
        ".\\tools\\demo_start.cmd        # 一键启动（PT 需已开）",
        ".\\tools\\demo_stop.cmd         # 停止",
        "# 测试（离线）",
        ".venv\\Scripts\\python.exe -m pytest backend/tests -q -o addopts=''",
        ".venv\\Scripts\\python.exe -m pytest agent\\tests -q -o addopts=''",
        "# 38 场景评测 / RAG 评测",
        "cd agent; ..\\.venv\\Scripts\\python.exe -m app.agent.eval.run_eval",
        "..\\.venv\\Scripts\\python.exe -m app.agent.rag.eval_rag",
    ]:
        body(t, GREEN if t.startswith("#") else TEXT)
    gap(16)

    h1("4 · AI 问题模板（直接复制）")
    for i, q in enumerate([
        "现在整体网络状态怎么样？",
        "教学楼 PC-JX1 掉线了，帮我排查。",
        "我想在实训楼加一台 2960 交换机，怎么配置？（会生成配置文档）",
        "把刚才加的设备删掉。",
        "把已恢复的告警清空。（危险确认卡片，点取消即可）",
        "帮我读一下 configs/core-3650.txt 里的 VLAN 配置（MCP）",
    ], 1):
        body(f"{i}. {q}")
    gap(16)

    h1("5 · PT 故障注入步骤")
    body("1. 双击 SW-JX-2960 → CLI → enable → configure terminal")
    body("2. interface FastEthernet0/1 → shutdown（等大屏 5s 出告警）")
    body("3. no shutdown（等恢复；飞书群收到绿色恢复卡片）")
    gap(16)

    h1("6 · 翻车兜底")
    fails = [
        ("PT 崩 / NC 掉线", "重启 PT + NC；或说明用预录视频"),
        ("LLM 超时", "换简单问题重试；说明网络受限"),
        ("大屏没数据", "刷新；demo_stop → demo_start"),
        ("飞书没网", "用本地接收器演示日志，或跳过"),
        ("端口被占", "demo_stop 再 demo_start"),
        ("要求跑测试", "先 backend（20s）再 agent（80s），别同时跑"),
    ]
    for a, b in fails:
        body(f"• {a} → {b}", TEXT)
    gap(16)

    h1("7 · 口径提醒", RED)
    for t in [
        "「5 秒告警」要配合 PT 操作展示，不是嘴上说",
        "38 场景 100% 是离线 mock 评测，主动说明限定条件",
        "演示数据 / 仿真环境要主动标注，不藏",
        "加设备后先确认卡片，再演示「删除刚才加的」，否则会指向旧设备",
    ]:
        body("• " + t, AMBER)
    gap(16)

    h1("8 · 时间分配")
    body("3 分钟：1 + 2 + 3（大屏/故障/AI）")
    body("5 分钟：1 + 2 + 3 + 5 + 8（+加设备+飞书）")
    body("8 分钟：全部顺序")

    # 渲染
    tmp = Image.new("RGB", (W, 100))
    d = ImageDraw.Draw(tmp)
    y = pad
    rendered = []
    for kind, payload in blocks:
        if kind == "title":
            font, color = font_title, TEXT
            lines = wrap(d, payload, font, W - 2 * pad)
        elif kind == "h1":
            text, color = payload
            font = font_h1
            lines = wrap(d, text, font, W - 2 * pad)
        elif kind == "h2":
            font, color = font_h2, CYAN
            lines = wrap(d, payload, font, W - 2 * pad)
        elif kind == "body":
            text, color = payload
            font = font_body
            lines = wrap(d, text, font, W - 2 * pad)
        else:
            y += payload
            continue
        for ln in lines:
            rendered.append((ln, font, color, y))
            y += int(font.size * 1.5)
        y += 6

    H = y + pad
    img = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(img)
    # 顶部渐变条
    for i in range(6):
        dr.rectangle([0, i, W, i + 1], fill=CYAN if i < 3 else (30, 64, 90))
    for ln, font, color, yy in rendered:
        dr.text((pad, yy), ln, font=font, fill=color)
    img.save(OUT)
    print("已生成:", OUT, img.size)


if __name__ == "__main__":
    main()
