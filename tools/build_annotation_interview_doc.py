# -*- coding: utf-8 -*-
"""数据标注实习面试问答手册（胡秦铖）→ DOCX。"""
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

OUT = Path(r"D:\胡秦铖_数据标注实习_面试问答手册.docx")
FONT = "微软雅黑"
DARK = RGBColor(0x22, 0x22, 0x22)
ACCENT = RGBColor(0x1F, 0x4E, 0x79)
GRAY = RGBColor(0x66, 0x66, 0x66)
RED = RGBColor(0xB0, 0x3A, 0x2E)
GREEN = RGBColor(0x1E, 0x7D, 0x4F)


def set_font(run, size=None, bold=None, color=None):
    run.font.name = FONT
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.append(rf)
    for a in ("w:eastAsia", "w:ascii", "w:hAnsi"):
        rf.set(qn(a), FONT)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color


def para(doc, text="", size=10.5, bold=False, color=DARK, before=0, after=3, line=1.25, indent=None):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    if indent is not None:
        pf.left_indent = Cm(indent)
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    pf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    pf.line_spacing = line
    r = p.add_run(text)
    set_font(r, size=size, bold=bold, color=color)
    return p


def h1(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(12)
    p.paragraph_format.space_after = Pt(4)
    r = p.add_run(text)
    set_font(r, size=14, bold=True, color=ACCENT)
    ppr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "2")
    bottom.set(qn("w:color"), "1F4E79")
    pbdr.append(bottom)
    ppr.append(pbdr)


def h2(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(text)
    set_font(r, size=11.5, bold=True, color=RGBColor(0x2E, 0x5E, 0x8C))


def bullet(doc, text, size=10.5, color=DARK):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Cm(0.5)
    pf.first_line_indent = Cm(-0.35)
    pf.space_before = Pt(0)
    pf.space_after = Pt(2)
    pf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    pf.line_spacing = 1.2
    r = p.add_run("• ")
    set_font(r, size=size, bold=True, color=ACCENT)
    r2 = p.add_run(text)
    set_font(r2, size=size, color=color)


def quote(doc, text, color=DARK):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Cm(0.6)
    pf.space_before = Pt(1)
    pf.space_after = Pt(3)
    pf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    pf.line_spacing = 1.25
    r = p.add_run(text)
    set_font(r, size=10.5, bold=False, color=color)
    # 左侧竖线
    ppr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), "12")
    left.set(qn("w:space"), "8")
    left.set(qn("w:color"), "1F4E79")
    pbdr.append(left)
    ppr.append(pbdr)


doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.top_margin, sec.bottom_margin = Cm(2.0), Cm(1.8)
sec.left_margin, sec.right_margin = Cm(2.0), Cm(1.8)

# 封面标题
p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
p.paragraph_format.space_after = Pt(2)
r = p.add_run("数据标注实习面试问答手册")
set_font(r, size=22, bold=True, color=ACCENT)
p = doc.add_paragraph()
p.alignment = WD_ALIGN_PARAGRAPH.CENTER
p.paragraph_format.space_after = Pt(14)
r = p.add_run("胡秦铖 · 2027 届 · 数据标注实习生（文本 / 图像方向）")
set_font(r, size=11, color=GRAY)

# 使用说明
h1(doc, "一、使用说明")
para(doc, "这份手册配合《胡秦铖_数据标注实习生_简历》使用，覆盖数据标注实习面试最高频的 10 个问题、30 秒自我介绍模板、"
          "简历项目速查数字，以及面试前的准备清单。建议面试前 1 小时通读一遍，重点背熟「30 秒自我介绍」和「项目怎么讲」两节。")
para(doc, "原则只有一条：不装、不编、能验证。你的标注经历来自个人实践，不是公司实习——如实说，反而更稳。", color=RED, bold=True)

# 核心策略
h1(doc, "二、三条核心策略")
bullet(doc, "承认起点，不编经历：没有公司标注实习就直说“个人实践/课程项目”，把重点放在流程理解、质量意识和可上手上。")
bullet(doc, "用流程回答，不用感受回答：每个问题都落到「怎么定规范、怎么标、怎么质检、怎么返修」四件事上，显得专业、可信。")
bullet(doc, "主动暴露边界：工具写到“了解”，数字要能解释；不确定的地方说“我会先问清楚再标”，这是标注岗最看重的品质。")

# 万能框架
h1(doc, "三、万能回答框架")
para(doc, "任何标注问题都可以套这个结构，避免东一句西一句：")
quote(doc, "是什么（定义/类型） → 怎么做（流程/规范） → 我做过什么（个人实践） → 怎么保证质量（抽检/复核/返修） → 我的态度（耐心/稳定/能接受考核）")

# 高频问题
h1(doc, "四、高频问题与参考回答")

qa = [
    ("1. 你为什么投数据标注实习？",
     "我做过数据相关的项目，发现自己对“把数据整理干净、标得一致”这件事比较有耐心；标注是 AI 落地的基础，"
     "我想从数据质量做起，也愿意长期做。我 2027 届，可稳定实习 6 个月以上。",
     "追问“为什么不做开发”：可以说“开发也做，但我想先把数据这层理解透；标注做得好，后面做模型/评测都受益”。"),
    ("2. 你了解数据标注吗？标注类型有哪些？",
     "了解。常见分文本（分类、实体标注、意图、问答对）、图像（拉框、目标检测、语义分割、关键点）、语音（转写、校对）、"
     "视频和点云。标注的核心不是“画框”，而是按统一规范产出可用的数据。",
     "追问“你做过哪类”：如实说文本类为主、图像拉框做过基础练习，不夸大。"),
    ("3. 你做过什么标注项目？",
     "做过校园网络故障场景的标注练习：整理 5 台设备、6 台终端的数据，定义 4 类标签——故障根因、故障设备、处置动作、证据字段；"
     "标了 38 条故障场景，按 20% 抽检复核，修正 12 处歧义样本，最后用脚本校验标签缺失和格式。",
     "追问“举个歧义例子”：端口 shutdown 和链路中断看起来都是“不通”，但根因标签不同——所以要先写判定标准。"),
    ("4. 标注规范怎么定？",
     "先定分类体系：每类标签的定义、正反例、边界案例；再试标 10–20 条对齐口径，确认后批量标；规范写成文档、做版本管理；"
     "遇到新情况先记录再更新，不自己偷偷改。",
     "追问“规范谁写”：个人实践里是我自己写；实际工作中会先看公司规范，有疑问标注下来找负责人对齐。"),
    ("5. 怎么保证标注质量？",
     "三步：① 自检，标完按清单自查；② 抽检/交叉复核，一般 10%–20%；③ 错误归因返修，统计错误类型和一致性（Kappa 或一致率），"
     "把高频错误写进规范。目标是把错误率控制在 2%–3% 以内。",
     "追问“Kappa 是什么”：衡量多人标注一致性的指标，0.8 以上算高度一致，低于 0.6 说明规则有歧义、要重新对齐。"),
    ("6. 遇到规则不清或歧义怎么办？",
     "不猜。先标记疑问样本，统一找负责人对齐口径，确认后写进规范再返修；不确定的宁可先留空问清楚，也不自己发挥。",
     "这是加分题，态度比答案重要：面试官想看你会不会“自作主张”。"),
    ("7. 标注工具会用吗？",
     "Label Studio、doccano、CVAT 我了解标注流程，能快速上手；Excel / 飞书多维表格我比较熟，批量整理、校验、统计都能做；"
     "也会用 Python 脚本做清洗和格式检查。",
     "⚠️ 别把“了解”说成“精通”；有条件提前装 Label Studio 标 10 条，面试时底气完全不一样。"),
    ("8. 这个工作很重复枯燥，你能坚持吗？",
     "可以。我做项目时经常要逐条核对几十上百条数据，习惯了先定规范再批量做；重复工作我会用脚本和表格减少机械操作，"
     "把精力放在判断边界案例上。",
     "追问“能接受绩效/淘汰”：直接说可以接受培训和考核，态度要稳定。"),
    ("9. AI 都能预标注了，还需要人吗？",
     "AI 预标注提效，但边界案例、口径统一、质量抽检还是要人；人做的是“定标准 + 判歧义 + 保质量”，这也是我想做的部分。",
     "别贬低 AI，也别夸大人的不可替代性——强调“人机配合”。"),
    ("10. 你还有什么想问我的？",
     "我想了解两件事：一是团队现在主要做哪类标注（文本/图像/语音）、日均量级大概多少；二是新人培训和质量考核的标准，比如抽检比例、返修率要求。",
     "这两个反问能体现你关心交付质量，而不是只关心待遇；薪资等问题留到 HR 环节再问。"),
]

for q, a, follow in qa:
    h2(doc, q)
    para(doc, "参考回答：", bold=True, size=10.5, after=1)
    quote(doc, a)
    para(doc, "追问准备：" + follow, size=9.5, color=GRAY, after=4)

# 30 秒自我介绍
h1(doc, "五、30 秒自我介绍（背熟）")
quote(doc, "我是胡秦铖，网络工程本科 2027 届。做过数据整理和标注练习：定义过 4 类标签、标了 38 条故障场景、按 20% 抽检修正歧义；"
           "也用 Excel 和 Python 做过数据清洗和校验。我比较有耐心、重视规范和数据质量，能稳定实习 6 个月以上，接受培训和考核。")

# 数字速查
h1(doc, "六、简历项目数字速查（面试被问时用）")
rows = [
    ("项目 1：校园网络故障场景标注", "5 台设备 / 6 台终端；4 类标签；38 条场景；20% 抽检；修正 12 处"),
    ("项目 2：电商问数 SQL 标注", "8 张表 / 60+ 字段；200 条问题→SQL 标注对；每批 20% 交叉复核；修正 30+ 条"),
    ("项目 3：研报文档清洗与引用标注", "50+ 份文档；200+ 文本片段标注；50 条评测问题；15% 抽检；修订 20+ 条"),
]
table = doc.add_table(rows=1, cols=2)
table.style = "Table Grid"
hdr = table.rows[0].cells
for i, t in enumerate(["项目", "关键数字"]):
    hdr[i].text = ""
    r = hdr[i].paragraphs[0].add_run(t)
    set_font(r, size=10, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))
    tcPr = hdr[i]._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "1F4E79")
    tcPr.append(shd)
for a, b in rows:
    cells = table.add_row().cells
    r = cells[0].paragraphs[0].add_run(a)
    set_font(r, size=9.5, bold=True)
    r = cells[1].paragraphs[0].add_run(b)
    set_font(r, size=9.5)

para(doc, "提醒：数字要能自圆其说。面试前建议真做一遍最小版（一张 Excel + 一份标注规范），被追问时能拿出东西。", color=RED, size=9.5, before=4)

# 工具边界
h1(doc, "七、工具与能力边界（别说过头）")
bullet(doc, "可以写/说：Label Studio、doccano、CVAT、LabelImg「了解流程，能快速上手」。")
bullet(doc, "可以写/说：Excel 函数/透视表、飞书多维表格、Python 清洗脚本、SQL 查询「熟练/能独立完成」。")
bullet(doc, "不要写/说：标注工具「精通/多年经验」、公司标注项目经历、量化到小数点后两位的准确率。")

# 准备清单
h1(doc, "八、面试前 24 小时清单")
for t in [
    "通读本手册 + 简历，确保每个数字都能解释。",
    "背熟 30 秒自我介绍（录一遍音听节奏）。",
    "动手做一张「标注示例表」（Excel：样本/标签/判定依据/备注），面试可展示。",
    "装一次 Label Studio 或打开官方 demo，知道界面长什么样。",
    "准备 2 个反问：团队标注量级/质检流程？新人培训与考核标准？",
    "确认简历联系方式（邮箱域名等）无误，可稳定实习时间说清楚。",
]:
    bullet(doc, t)

# 三个不要
h1(doc, "九、三个不要")
para(doc, "① 不要编造公司标注实习经历——追问细节必露馅。", color=RED, bold=True)
para(doc, "② 不要把「了解」说成「精通」——可能被要求现场操作。", color=RED, bold=True)
para(doc, "③ 不要说「我从来没标错过」——说做法和目标错误率，更可信。", color=RED, bold=True)

para(doc, "—— 祝你面试顺利 ——", size=9, color=GRAY, before=12)

OUT.parent.mkdir(parents=True, exist_ok=True)
doc.save(OUT)
check = Document(OUT)
print("已生成:", OUT)
print("段落数:", len([p for p in check.paragraphs if p.text.strip()]), "| 表格:", len(check.tables))
