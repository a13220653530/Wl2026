"""导出模块：Excel / CSV / Word / PDF / JSON。

对外只暴露 build_* 函数，统一返回 bytes，由 app.py 负责响应头与文件名。
生成的文件均使用标准格式，可被 Excel、WPS、Word、Adobe Reader 等直接打开。
"""
from __future__ import annotations

import csv
import io
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import analytics

# 图表明细里最多展示的行数，避免超大文件导致打开缓慢
DETAIL_LIMIT_DOCX = 300
DETAIL_LIMIT_PDF = 240
CHART_OK = True


def _fmt_bool(value: Any) -> str:
    return "是" if value else "否"


def cell_text(field: str, value: Any) -> str:
    """把数据库值转成人类可读文本。"""
    if field in analytics.BOOL_FIELDS:
        return _fmt_bool(value)
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _records(vehicles: List[Dict[str, Any]]) -> List[List[str]]:
    return [[cell_text(f, v.get(f)) for f, _ in analytics.EXPORT_COLUMNS] for v in vehicles]


# ---------------------------------------------------------------- CSV
def build_csv(vehicles: List[Dict[str, Any]], overview: Optional[Dict[str, Any]] = None) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in analytics.EXPORT_COLUMNS])
    writer.writerows(_records(vehicles))
    # 带 BOM，Excel 双击打开不乱码
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


# ---------------------------------------------------------------- Excel
def build_xlsx(vehicles: List[Dict[str, Any]], overview: Dict[str, Any],
               meta: Optional[Dict[str, str]] = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    meta = meta or {}
    wb = Workbook()
    primary = "1E5EFF"
    head_fill = PatternFill("solid", fgColor=primary)
    head_font = Font(color="FFFFFF", bold=True, size=11)
    thin = Side(style="thin", color="DCE1EA")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ---- 明细 ----
    ws = wb.active
    ws.title = "车辆明细"
    headers = [label for _, label in analytics.EXPORT_COLUMNS]
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 30

    # 批量写入（逐格设置样式在几千行时非常慢），斑马纹交给表格样式完成
    records = _records(vehicles)
    for row in records:
        ws.append(row)
    if records:
        ref = f"A1:{get_column_letter(len(headers))}{len(records) + 1}"
        table = Table(displayName="VehicleTable", ref=ref)
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9", showFirstColumn=False,
                                              showLastColumn=False, showRowStripes=True,
                                              showColumnStripes=False)
        ws.add_table(table)
        # 仅对数值列设置格式，避免影响打开速度
        num_cols = {
            "rated_power": "0.00", "tail_lift_mass_kg": "0.00",
            "rated_speed": "0", "mileage_km": "0", "passenger_count": "0",
        }
        for idx, (field, _label) in enumerate(analytics.EXPORT_COLUMNS, start=1):
            fmt = num_cols.get(field)
            if not fmt:
                continue
            letter = get_column_letter(idx)
            for r in range(2, len(records) + 2):
                ws[f"{letter}{r}"].number_format = fmt

    widths = {
        "号牌号码": 12, "车辆类型": 18, "所有人": 14, "品牌型号": 18,
        "车辆识别代号": 22, "发动机号码": 16, "出厂日期": 12, "注册日期": 12,
        "填表时间": 20, "最后修改": 20, "使用性质": 10, "驱动形式": 10,
    }
    for c, label in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(c)].width = widths.get(label, 11)
    ws.freeze_panes = "B2"

    # ---- 汇总 ----
    ws2 = wb.create_sheet("统计汇总")
    ws2.column_dimensions["A"].width = 4
    ws2.column_dimensions["B"].width = 22
    ws2.column_dimensions["C"].width = 20
    ws2.column_dimensions["D"].width = 4
    ws2.column_dimensions["E"].width = 24
    ws2.column_dimensions["F"].width = 14

    title_cell = ws2.cell(row=1, column=2, value=meta.get("title", "车辆信息统计汇总"))
    title_cell.font = Font(size=16, bold=True, color="16305C")
    ws2.merge_cells(start_row=1, start_column=2, end_row=1, end_column=6)
    sub = ws2.cell(row=2, column=2, value=f"统计范围：{meta.get('range_text', '全部数据')}    生成时间：{meta.get('generated_at', '')}")
    sub.font = Font(size=9, color="6B7688")
    ws2.merge_cells(start_row=2, start_column=2, end_row=2, end_column=6)

    row = 4
    ws2.cell(row=row, column=2, value="一、总体指标").font = Font(size=12, bold=True, color=primary)
    row += 1
    ws2.cell(row=row, column=2, value="指标").fill = head_fill
    ws2.cell(row=row, column=2).font = head_font
    ws2.cell(row=row, column=3, value="数值").fill = head_fill
    ws2.cell(row=row, column=3).font = head_font
    for label, value in analytics.summary_rows(overview):
        row += 1
        ws2.cell(row=row, column=2, value=label).border = border
        c = ws2.cell(row=row, column=3, value=value)
        c.border = border
        c.alignment = Alignment(horizontal="left")

    def dist_table(start_row: int, title: str, col: int, rows: List[Dict[str, Any]]):
        ws2.cell(row=start_row, column=col, value=title).font = Font(size=12, bold=True, color=primary)
        r = start_row + 1
        ws2.cell(row=r, column=col, value="名称").fill = head_fill
        ws2.cell(row=r, column=col).font = head_font
        ws2.cell(row=r, column=col + 1, value="数量").fill = head_fill
        ws2.cell(row=r, column=col + 1).font = head_font
        ws2.cell(row=r, column=col + 2, value="占比").fill = head_fill
        ws2.cell(row=r, column=col + 2).font = head_font
        for item in rows[:12]:
            r += 1
            ws2.cell(row=r, column=col, value=item["name"]).border = border
            ws2.cell(row=r, column=col + 1, value=item["count"]).border = border
            pc = ws2.cell(row=r, column=col + 2, value=f"{item['ratio']}%")
            pc.border = border
        return r

    dist_table(5, "二、车型分布（Top 10）", 5, overview["by_type"])

    row += 2
    ws2.cell(row=row, column=2, value="三、按检测站分布").font = Font(size=12, bold=True, color=primary)
    row += 1
    for head, col in (("检测站", 2), ("数量", 3)):
        ws2.cell(row=row, column=col, value=head).fill = head_fill
        ws2.cell(row=row, column=col).font = head_font
    for item in overview["by_station"] or []:
        row += 1
        ws2.cell(row=row, column=2, value=item["name"]).border = border
        ws2.cell(row=row, column=3, value=item["count"]).border = border

    row += 2
    ws2.cell(row=row, column=2, value="四、使用性质分布").font = Font(size=12, bold=True, color=primary)
    row += 1
    for head, col in (("使用性质", 2), ("数量", 3), ("占比", 5)):
        ws2.cell(row=row, column=col, value=head).fill = head_fill
        ws2.cell(row=row, column=col).font = head_font
    for item in overview["by_use_nature"]:
        row += 1
        ws2.cell(row=row, column=2, value=item["name"]).border = border
        ws2.cell(row=row, column=3, value=item["count"]).border = border
        ws2.cell(row=row, column=5, value=f"{item['ratio']}%").border = border

    # ---- 自动分析 ----
    ws3 = wb.create_sheet("自动分析")
    ws3.column_dimensions["A"].width = 4
    ws3.column_dimensions["B"].width = 26
    ws3.column_dimensions["C"].width = 92
    r = 2
    ws3.cell(row=r, column=2, value="自动分析结论").font = Font(size=16, bold=True, color="16305C")
    r += 2
    for item in overview["insights"]:
        ws3.cell(row=r, column=2, value=item["title"]).font = Font(bold=True, color=primary)
        c = ws3.cell(row=r, column=3, value=item["text"])
        c.alignment = Alignment(wrap_text=True, vertical="top")
        ws3.row_dimensions[r].height = 30
        r += 1

    r += 1
    ws3.cell(row=r, column=2, value="数据质量问题").font = Font(size=12, bold=True, color="B45309")
    r += 1
    if overview["quality"]["issues"]:
        for issue in overview["quality"]["issues"]:
            ws3.cell(row=r, column=2, value=f"共 {issue['count']} 条").border = border
            c = ws3.cell(row=r, column=3, value=issue["text"] + ("　示例：" + "、".join(issue["samples"]) if issue["samples"] else ""))
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.border = border
            ws3.row_dimensions[r].height = 26
            r += 1
    else:
        ws3.cell(row=r, column=3, value="未发现明显异常。").font = Font(color="16A34A")

    ws3.cell(row=r + 2, column=3, value="开发者：刘子才").font = Font(size=9, color="6B7688")

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


# ---------------------------------------------------------------- 图表
def chart_png(kind: str, data: List[Dict[str, Any]], title: str = "",
              width: float = 7.2, height: float = 3.1) -> Optional[bytes]:
    """用 matplotlib 生成中文图表 PNG；失败时返回 None，报告自动跳过图表。"""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager

        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        ]
        font_path = next((p for p in candidates if os.path.exists(p)), None)
        prop = font_manager.FontProperties(fname=font_path) if font_path else None

        labels = [str(d["label"] if "label" in d else d["name"]) for d in data]
        values = [d["count"] for d in data]
        if not labels:
            return None

        fig, ax = plt.subplots(figsize=(width, height), dpi=200)
        fig.patch.set_facecolor("white")
        if kind == "line":
            ax.plot(range(len(labels)), values, color="#1E5EFF", linewidth=2.2,
                    marker="o", markersize=4.5, markerfacecolor="white", markeredgewidth=2)
            ax.fill_between(range(len(labels)), values, color="#1E5EFF", alpha=0.08)
            step = max(1, len(labels) // 8)
            ax.set_xticks(range(0, len(labels), step))
            ax.set_xticklabels([labels[i] for i in range(0, len(labels), step)], rotation=0)
        elif kind == "barh":
            order = list(range(len(labels)))[::-1]
            ax.barh([labels[i] for i in order], [values[i] for i in order],
                    color="#1E5EFF", height=0.62)
            for i in order:
                ax.text(values[i] + max(values) * 0.01, labels[i], str(values[i]),
                        va="center", fontsize=8, color="#4B5563")
        else:
            ax.bar(range(len(labels)), values, color="#1E5EFF", width=0.62)
            step = max(1, len(labels) // 8)
            ax.set_xticks(range(0, len(labels), step))
            ax.set_xticklabels([labels[i] for i in range(0, len(labels), step)])

        if title:
            ax.set_title(title, fontsize=11, color="#16305C", pad=10, fontproperties=prop)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#DCE1EA")
        ax.spines["bottom"].set_color("#DCE1EA")
        ax.tick_params(colors="#6B7688", labelsize=8)
        ax.grid(axis="y" if kind != "barh" else "x", color="#EEF1F6", linewidth=1)
        ax.set_axisbelow(True)
        if prop:
            for label in ax.get_xticklabels() + ax.get_yticklabels():
                label.set_fontproperties(prop)
            for label in ax.get_yticklabels():
                label.set_fontproperties(prop)
        fig.tight_layout()
        bio = io.BytesIO()
        fig.savefig(bio, format="png", bbox_inches="tight", facecolor="white")
        plt.close(fig)
        return bio.getvalue()
    except Exception:
        return None


# ---------------------------------------------------------------- Word
def build_docx(vehicles: List[Dict[str, Any]], overview: Dict[str, Any],
               meta: Optional[Dict[str, str]] = None) -> bytes:
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    meta = meta or {}
    doc = Document()

    # 页面与默认字体
    section = doc.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(2.0)
    section.right_margin = Cm(2.0)
    section.top_margin = Cm(2.0)
    section.bottom_margin = Cm(1.8)

    style = doc.styles["Normal"]
    style.font.name = "微软雅黑"
    style.font.size = Pt(9.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    primary = RGBColor(0x1E, 0x5E, 0xFF)
    dark = RGBColor(0x16, 0x30, 0x5C)
    muted = RGBColor(0x6B, 0x76, 0x88)

    def para(text="", size=9.5, bold=False, color=None, align=None, space_after=4, indent=False):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(space_after)
        p.paragraph_format.line_spacing = 1.35
        if align is not None:
            p.alignment = align
        run = p.add_run(text)
        run.font.size = Pt(size)
        run.bold = bold
        run.font.name = "微软雅黑"
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
        if color is not None:
            run.font.color.rgb = color
        return p

    def heading(text: str):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        p.paragraph_format.space_after = Pt(6)
        run = p.add_run(text)
        run.bold = True
        run.font.size = Pt(12.5)
        run.font.color.rgb = dark
        run.font.name = "微软雅黑"
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
        # 左侧色条
        pPr = p._p.get_or_add_pPr()
        borders = OxmlElement("w:pBdr")
        left = OxmlElement("w:left")
        left.set(qn("w:val"), "single")
        left.set(qn("w:sz"), "18")
        left.set(qn("w:space"), "6")
        left.set(qn("w:color"), "1E5EFF")
        borders.append(left)
        pPr.append(borders)
        p.paragraph_format.left_indent = Cm(0.22)
        return p

    def shade(cell, color: str):
        tcPr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), color)
        tcPr.append(shd)

    def table(headers: List[str], rows: List[List[str]], widths: Optional[List[float]] = None,
              font_size=8.5):
        t = doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdr = t.rows[0].cells
        for i, h in enumerate(headers):
            hdr[i].text = ""
            p = hdr[i].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p.add_run(h)
            run.bold = True
            run.font.size = Pt(font_size)
            run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            run.font.name = "微软雅黑"
            run._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
            shade(hdr[i], "1E5EFF")
        for r_idx, row in enumerate(rows):
            cells = t.add_row().cells
            for i, value in enumerate(row):
                cells[i].text = ""
                p = cells[i].paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT if i else WD_ALIGN_PARAGRAPH.CENTER
                run = p.add_run(str(value))
                run.font.size = Pt(font_size)
                run.font.name = "微软雅黑"
                run._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
                if r_idx % 2 == 1:
                    shade(cells[i], "F6F8FC")
        if widths:
            for row in t.rows:
                for i, w in enumerate(widths):
                    row.cells[i].width = Cm(w)
        return t

    # ---- 页眉页脚 ----
    header_p = section.header.paragraphs[0]
    header_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    hr = header_p.add_run("车辆信息协作录入系统 · 统计报告")
    hr.font.size = Pt(8)
    hr.font.color.rgb = muted
    hr.font.name = "微软雅黑"
    hr._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    footer_p = section.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fr = footer_p.add_run("开发者：刘子才　|　第 ")
    fr.font.size = Pt(8)
    fr.font.color.rgb = muted
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    footer_p._p.append(fld)
    fr2 = footer_p.add_run(" 页")
    fr2.font.size = Pt(8)
    fr2.font.color.rgb = muted

    # ---- 封面标题 ----
    para(meta.get("title", "车辆信息统计报告"), 20, True, dark,
         WD_ALIGN_PARAGRAPH.CENTER, 6)
    para(f"统计范围：{meta.get('range_text', '全部数据')}　|　生成时间：{meta.get('generated_at', '')}",
         9, False, muted, WD_ALIGN_PARAGRAPH.CENTER, 14)

    heading("一、总体概况")
    summary_pairs = analytics.summary_rows(overview)
    summary_table = []
    for i in range(0, len(summary_pairs), 2):
        left = summary_pairs[i]
        right = summary_pairs[i + 1] if i + 1 < len(summary_pairs) else ("", "")
        summary_table.append([left[0], left[1], right[0], right[1]])
    table(["指标", "数值", "指标", "数值"], summary_table,
          widths=[4.0, 4.2, 4.0, 4.2], font_size=9)

    # ---- 图表 ----
    charts = []
    if overview["trend_monthly"]:
        png = chart_png("line", overview["trend_monthly"], "月度录入趋势")
        if png:
            charts.append((png, "图 1　月度录入趋势"))
    if overview["by_type"]:
        png = chart_png("barh", overview["by_type"][:8], "车型分布 Top 8")
        if png:
            charts.append((png, "图 2　车型分布 Top 8"))

    for png, caption in charts:
        doc.add_picture(io.BytesIO(png), width=Cm(16.2))
        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
        para(caption, 8, False, muted, WD_ALIGN_PARAGRAPH.CENTER, 8)

    heading("二、分布明细")
    rows = [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_type"][:10]]
    if rows:
        para("车型分布（Top 10）", 9.5, True, primary, space_after=4)
        table(["车型", "数量", "占比"], rows, widths=[8.4, 3.2, 3.2])

    if overview["by_station"]:
        para("检测站分布", 9.5, True, primary, space_after=4)
        table(["检测站", "数量", "占比"],
              [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_station"]],
              widths=[8.4, 3.2, 3.2])

    if overview["by_use_nature"]:
        para("使用性质分布", 9.5, True, primary, space_after=4)
        table(["使用性质", "数量", "占比"],
              [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_use_nature"][:8]],
              widths=[8.4, 3.2, 3.2])

    heading("三、自动分析结论")
    for item in overview["insights"]:
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(4)
        p.paragraph_format.line_spacing = 1.4
        dot = p.add_run("● ")
        dot.font.size = Pt(8)
        dot.font.color.rgb = {"good": RGBColor(0x16, 0xA3, 0x4A),
                              "warn": RGBColor(0xB4, 0x53, 0x09),
                              "bad": RGBColor(0xDC, 0x26, 0x26)}.get(item["level"], primary)
        title = p.add_run(item["title"] + "：")
        title.bold = True
        title.font.size = Pt(9.5)
        title.font.name = "微软雅黑"
        title._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
        body = p.add_run(item["text"])
        body.font.size = Pt(9.5)
        body.font.name = "微软雅黑"
        body._element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    heading("四、数据质量")
    q = overview["quality"]
    para(f"数据质量评分：{q['score']} 分（满分 100）。评分依据号牌、车型、VIN、品牌型号、所有人、"
         f"额定功率、行驶里程、出厂日期八项关键字段的填写完整度，并对异常记录扣分。", 9)
    if q["issues"]:
        table(["问题", "涉及条数", "示例"],
              [[i["text"].split("（")[0], str(i["count"]), "、".join(i["samples"][:3])] for i in q["issues"]],
              widths=[8.0, 2.6, 4.2])
    else:
        para("未发现明显的缺失或异常，数据质量良好。", 9, False, RGBColor(0x16, 0xA3, 0x4A))

    # ---- 明细 ----
    heading("五、车辆明细")
    shown = vehicles[:DETAIL_LIMIT_DOCX]
    if len(vehicles) > len(shown):
        para(f"共 {len(vehicles)} 条，本报告展示前 {len(shown)} 条；完整明细请导出 Excel。", 8, False, muted)
    detail_cols = [
        ("plate_number", "号牌"), ("vehicle_type", "车型"), ("owner", "所有人"),
        ("brand_model", "品牌型号"), ("vin", "VIN"), ("rated_power", "功率kW"),
        ("mileage_km", "里程km"), ("use_nature", "使用性质"), ("recorder", "录入人"),
        ("created_at", "填表时间"),
    ]
    table([label for _, label in detail_cols],
          [[cell_text(f, v.get(f)) for f, _ in detail_cols] for v in shown],
          widths=[1.7, 2.1, 1.5, 2.0, 2.8, 1.0, 1.0, 1.1, 0.9, 2.2], font_size=7.2)

    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()


# ---------------------------------------------------------------- PDF
def _pdf_html(vehicles: List[Dict[str, Any]], overview: Dict[str, Any],
              meta: Dict[str, str]) -> str:
    import html as _html

    def esc(value: Any) -> str:
        return _html.escape(str(value if value is not None else ""))

    k = overview["kpi"]

    def kpi_card(label: str, value: str, sub: str = "") -> str:
        return (f'<div class="kpi"><div class="kpi-l">{esc(label)}</div>'
                f'<div class="kpi-v">{esc(value)}</div>'
                f'<div class="kpi-s">{esc(sub)}</div></div>')

    kpis = "".join([
        kpi_card("车辆总数", f"{k['total']}", "辆"),
        kpi_card("本月新增", f"{k['this_month']}", f"上月 {k['prev_month']} 辆"),
        kpi_card("今日新增", f"{k['today']}", "辆"),
        kpi_card("涉及车型", f"{k['type_count']}", "种"),
        kpi_card("平均功率", "—" if k["avg_power"] is None else f"{k['avg_power']}", "kW"),
        kpi_card("平均里程", "—" if k["avg_mileage"] is None else f"{k['avg_mileage']:,}", "km"),
        kpi_card("空气悬架", f"{k['air_rate']}", "%"),
        kpi_card("数据质量", f"{overview['quality']['score']}", "分"),
    ])

    def simple_table(headers: List[str], rows: List[List[str]]) -> str:
        head = "".join(f"<th>{esc(h)}</th>" for h in headers)
        body = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
        return f'<table class="grid"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'

    summary = simple_table(["指标", "数值"],
                           [[a, b] for a, b in analytics.summary_rows(overview)])

    dist_rows = [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_type"][:10]]
    dist = simple_table(["车型", "数量", "占比"], dist_rows) if dist_rows else '<p class="muted">暂无数据</p>'

    station = ""
    if overview["by_station"]:
        station = "<h3>检测站分布</h3>" + simple_table(
            ["检测站", "数量", "占比"],
            [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_station"]])

    insights = "".join(
        f'<div class="insight {esc(i["level"])}"><span class="dot"></span>'
        f'<div><b>{esc(i["title"])}</b>　{esc(i["text"])}</div></div>'
        for i in overview["insights"])

    q = overview["quality"]
    if q["issues"]:
        quality = simple_table(["问题", "条数", "示例"],
                               [[i["text"].split("（")[0], str(i["count"]), "、".join(i["samples"][:3])]
                                for i in q["issues"]])
    else:
        quality = '<p class="ok">未发现明显异常，数据质量良好。</p>'

    shown = vehicles[:DETAIL_LIMIT_PDF]
    cols = [("plate_number", "号牌"), ("vehicle_type", "车型"), ("owner", "所有人"),
            ("brand_model", "品牌型号"), ("vin", "VIN"), ("rated_power", "功率kW"),
            ("mileage_km", "里程km"), ("created_at", "填表时间"), ("recorder", "录入人")]
    detail = simple_table([label for _, label in cols],
                          [[cell_text(f, v.get(f)) for f, _ in cols] for v in shown])
    more = (f'<p class="muted">共 {len(vehicles)} 条，本报告展示前 {len(shown)} 条，'
            f'完整明细请导出 Excel。</p>' if len(vehicles) > len(shown) else "")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<style>
@page {{
  size: A4; margin: 16mm 13mm 15mm;
  @bottom-center {{ content: "第 " counter(page) " 页 / 共 " counter(pages) " 页";
                   font-size: 7.5pt; color: #8A94A6; }}
  @top-right {{ content: "车辆信息协作录入系统 · 统计报告"; font-size: 7.5pt; color: #8A94A6; }}
}}
* {{ box-sizing: border-box; }}
body {{ font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; font-size: 8.6pt;
        color: #1C2434; line-height: 1.55; }}
h1 {{ font-size: 19pt; color: #16305C; text-align: center; margin: 0 0 4px; letter-spacing: 1px; }}
.sub {{ text-align: center; color: #6B7688; font-size: 8pt; margin-bottom: 14px; }}
h2 {{ font-size: 11.5pt; color: #16305C; border-left: 3.5px solid #1E5EFF;
      padding-left: 7px; margin: 14px 0 7px; }}
h3 {{ font-size: 9.5pt; color: #1E5EFF; margin: 10px 0 5px; }}
.kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin: 4px 0 6px; }}
.kpi {{ border: 1px solid #E3E8F0; border-radius: 5px; padding: 6px 8px;
        background: #F8FAFE; }}
.kpi-l {{ font-size: 7pt; color: #6B7688; }}
.kpi-v {{ font-size: 14pt; font-weight: 700; color: #1E5EFF; line-height: 1.2; }}
.kpi-s {{ font-size: 6.8pt; color: #8A94A6; }}
table.grid {{ width: 100%; border-collapse: collapse; margin: 3px 0 8px; }}
table.grid th {{ background: #1E5EFF; color: #fff; font-weight: 600; font-size: 7.8pt;
                 padding: 4px 5px; text-align: left; }}
table.grid td {{ border-bottom: 1px solid #E3E8F0; padding: 3.4px 5px; font-size: 7.6pt; }}
table.grid tbody tr:nth-child(even) td {{ background: #F7F9FC; }}
.insight {{ display: flex; gap: 6px; padding: 4px 6px; border-radius: 4px; margin-bottom: 3px;
            background: #F8FAFE; align-items: flex-start; }}
.insight .dot {{ width: 6px; height: 6px; border-radius: 50%; background: #1E5EFF;
                 margin-top: 4.5px; flex: none; }}
.insight.good .dot {{ background: #16A34A; }}
.insight.warn .dot {{ background: #D97706; }}
.insight.bad .dot {{ background: #DC2626; }}
.muted {{ color: #6B7688; font-size: 7.5pt; }}
.ok {{ color: #16A34A; }}
.foot {{ margin-top: 12px; border-top: 1px solid #E3E8F0; padding-top: 6px;
         text-align: center; color: #8A94A6; font-size: 7pt; }}
</style></head>
<body>
<h1>{esc(meta.get('title', '车辆信息统计报告'))}</h1>
<div class="sub">统计范围：{esc(meta.get('range_text', '全部数据'))}　|　生成时间：{esc(meta.get('generated_at', ''))}　|　开发者：刘子才</div>
<h2>一、总体概况</h2>
<div class="kpis">{kpis}</div>
{summary}
<h2>二、分布明细</h2>
<h3>车型分布（Top 10）</h3>
{dist}
{station}
<h2>三、自动分析结论</h2>
{insights}
<h2>四、数据质量</h2>
<p>数据质量评分：<b>{q['score']}</b> 分（满分 100），依据八项关键字段的填写完整度与异常记录综合计算。</p>
{quality}
<h2>五、车辆明细</h2>
{more}
{detail}
<div class="foot">本报告由车辆信息协作录入系统自动生成 · 开发者：刘子才</div>
</body></html>"""


def build_pdf(vehicles: List[Dict[str, Any]], overview: Dict[str, Any],
              meta: Optional[Dict[str, str]] = None) -> bytes:
    """优先用 WeasyPrint 排版；缺少系统依赖时自动退回 ReportLab，保证任何环境都能出 PDF。"""
    meta = meta or {}
    try:
        from weasyprint import HTML
        html = _pdf_html(vehicles, overview, meta)
        return HTML(string=html).write_pdf()
    except Exception:
        return _pdf_reportlab(vehicles, overview, meta)


def _pdf_reportlab(vehicles: List[Dict[str, Any]], overview: Dict[str, Any],
                   meta: Dict[str, str]) -> bytes:
    """纯 Python PDF 兜底方案，使用内置中文 CID 字体，无需安装 GTK。"""
    import xml.sax.saxutils as sax

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import (Image, Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    font = "STSong-Light"
    try:
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    except Exception:
        font = "Helvetica"

    primary = colors.HexColor("#1E5EFF")
    dark = colors.HexColor("#16305C")
    muted = colors.HexColor("#6B7688")

    h1 = ParagraphStyle("h1", fontName=font, fontSize=18, leading=24, textColor=dark,
                        alignment=1, spaceAfter=4)
    sub = ParagraphStyle("sub", fontName=font, fontSize=8, leading=12, textColor=muted,
                         alignment=1, spaceAfter=10)
    h2 = ParagraphStyle("h2", fontName=font, fontSize=11, leading=16, textColor=dark,
                        spaceBefore=10, spaceAfter=5)
    body = ParagraphStyle("body", fontName=font, fontSize=8, leading=12, textColor=colors.HexColor("#1C2434"))
    small = ParagraphStyle("small", fontName=font, fontSize=7, leading=10, textColor=muted)
    cell = ParagraphStyle("cell", fontName=font, fontSize=7, leading=9.5)
    cell_h = ParagraphStyle("cellh", fontName=font, fontSize=7.5, leading=10, textColor=colors.white)

    def esc(value: Any) -> str:
        return sax.escape(str(value if value is not None else ""))

    def grid(headers: List[str], rows: List[List[str]], widths: List[float]) -> Table:
        data = [[Paragraph(esc(h), cell_h) for h in headers]]
        for row in rows:
            data.append([Paragraph(esc(c), cell) for c in row])
        t = Table(data, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), primary),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E3E8F0")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F9FC")]),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]))
        return t

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=14 * mm, bottomMargin=16 * mm,
                            title=meta.get("title", "车辆信息统计报告"),
                            author="刘子才")

    def footer(canvas, _doc):
        canvas.saveState()
        canvas.setFont(font, 7)
        canvas.setFillColor(muted)
        canvas.drawCentredString(A4[0] / 2, 8 * mm, f"第 {_doc.page} 页    开发者：刘子才")
        canvas.restoreState()

    story: List[Any] = [
        Paragraph(esc(meta.get("title", "车辆信息统计报告")), h1),
        Paragraph(esc(f"统计范围：{meta.get('range_text', '全部数据')}　|　生成时间：{meta.get('generated_at', '')}"), sub),
        Paragraph("一、总体概况", h2),
    ]

    summary = analytics.summary_rows(overview)
    half = (len(summary) + 1) // 2
    rows = []
    for i in range(half):
        left = summary[i]
        right = summary[i + half] if i + half < len(summary) else ("", "")
        rows.append([left[0], left[1], right[0], right[1]])
    story.append(grid(["指标", "数值", "指标", "数值"], rows, [40 * mm, 45 * mm, 40 * mm, 45 * mm]))

    for data, title in ((overview["trend_monthly"], "月度录入趋势"),
                        (overview["by_type"][:8], "车型分布 Top 8")):
        if not data:
            continue
        png = chart_png("line" if "趋势" in title else "barh", data, title)
        if png:
            story.append(Spacer(1, 5))
            story.append(Image(io.BytesIO(png), width=170 * mm, height=68 * mm))

    story.append(Paragraph("二、分布明细", h2))
    if overview["by_type"]:
        story.append(Paragraph("车型分布（Top 10）", body))
        story.append(grid(["车型", "数量", "占比"],
                          [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_type"]],
                          [100 * mm, 35 * mm, 35 * mm]))
    if overview["by_station"]:
        story.append(Spacer(1, 4))
        story.append(Paragraph("检测站分布", body))
        story.append(grid(["检测站", "数量", "占比"],
                          [[x["name"], str(x["count"]), f"{x['ratio']}%"] for x in overview["by_station"]],
                          [100 * mm, 35 * mm, 35 * mm]))

    story.append(Paragraph("三、自动分析结论", h2))
    for item in overview["insights"]:
        story.append(Paragraph(f"● <b>{esc(item['title'])}</b>　{esc(item['text'])}", body))
        story.append(Spacer(1, 1.5))

    story.append(Paragraph("四、数据质量", h2))
    q = overview["quality"]
    story.append(Paragraph(f"数据质量评分：<b>{q['score']}</b> 分（满分 100）。", body))
    if q["issues"]:
        story.append(grid(["问题", "条数", "示例"],
                          [[i["text"].split("（")[0], str(i["count"]), "、".join(i["samples"][:3])]
                           for i in q["issues"]],
                          [95 * mm, 20 * mm, 55 * mm]))
    else:
        story.append(Paragraph("未发现明显异常，数据质量良好。", body))

    story.append(Paragraph("五、车辆明细", h2))
    cols = [("plate_number", "号牌"), ("vehicle_type", "车型"), ("owner", "所有人"),
            ("brand_model", "品牌型号"), ("vin", "VIN"), ("rated_power", "功率kW"),
            ("mileage_km", "里程km"), ("created_at", "填表时间")]
    shown = vehicles[:120]
    story.append(grid([label for _, label in cols],
                      [[cell_text(f, v.get(f)) for f, _ in cols] for v in shown],
                      [18 * mm, 23 * mm, 16 * mm, 22 * mm, 31 * mm, 12 * mm, 13 * mm, 25 * mm]))
    if len(vehicles) > len(shown):
        story.append(Paragraph(esc(f"共 {len(vehicles)} 条，本报告展示前 {len(shown)} 条，完整明细请导出 Excel。"), small))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
