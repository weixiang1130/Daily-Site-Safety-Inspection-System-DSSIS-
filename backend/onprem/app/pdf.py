# -*- coding: utf-8 -*-
"""PDF 產出（存查用）。

使用 reportlab 內建的 Adobe 繁體中文 CID 字型 MSung-Light，
不需要額外字型檔，Windows / Linux 皆可直接執行。
"""
import os
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from .db import BASE_DIR

FONT = "MSung-Light"
pdfmetrics.registerFont(UnicodeCIDFont(FONT))

PDF_DIR = os.path.join(BASE_DIR, "uploads", "pdf")
os.makedirs(PDF_DIR, exist_ok=True)

RESULT_LABEL = {"pass": "合格", "fail": "不合格", "na": "不適用"}

title_style = ParagraphStyle("t", fontName=FONT, fontSize=15, leading=20,
                             alignment=1, spaceAfter=4)
sub_style = ParagraphStyle("s", fontName=FONT, fontSize=9, leading=13, alignment=1,
                           textColor=colors.HexColor("#555555"))
cell = ParagraphStyle("c", fontName=FONT, fontSize=8, leading=11)
cell_c = ParagraphStyle("cc", fontName=FONT, fontSize=8, leading=11, alignment=1)
head = ParagraphStyle("h", fontName=FONT, fontSize=8.5, leading=11, alignment=1)
body = ParagraphStyle("b", fontName=FONT, fontSize=9, leading=14)
h2 = ParagraphStyle("h2", fontName=FONT, fontSize=10.5, leading=15, spaceBefore=8,
                    spaceAfter=3)


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont(FONT, 7.5)
    canvas.setFillColor(colors.HexColor("#777777"))
    canvas.drawString(15 * mm, 10 * mm,
                      f"本文件由職安填報系統於 {datetime.now():%Y-%m-%d %H:%M} 產出，"
                      f"電子簽名紀錄存於系統資料庫")
    canvas.drawRightString(195 * mm, 10 * mm, f"第 {doc.page} 頁")
    canvas.restoreState()


def _sig_table(signatures):
    """簽名區塊：每欄一個角色，含手寫簽名圖與簽署時間。"""
    if not signatures:
        return Paragraph("（尚未簽核）", body)
    roles, imgs, times = [], [], []
    for s in signatures:
        roles.append(Paragraph(s.role, head))
        path = os.path.join(BASE_DIR, s.image_path) if not os.path.isabs(s.image_path) \
            else s.image_path
        if os.path.exists(path):
            imgs.append(Image(path, width=32 * mm, height=14 * mm, kind="proportional"))
        else:
            imgs.append(Paragraph("", cell_c))
        # 現場共用同一組帳號，signer_name 只是帳號名、代表不了實際簽名的人，
        # 手寫簽名圖才是。印帳號名反而誤導（看似某人親簽），故留白只保簽署時間。
        times.append(Paragraph(f"{s.signed_at:%Y-%m-%d %H:%M}", cell_c))
    t = Table([roles, imgs, times], colWidths=[180 / max(len(roles), 1) * mm] * len(roles))
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 1), (-1, 1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 4),
    ]))
    return t


def build_inspection_pdf(insp, results, findings, signatures) -> str:
    """產出自主檢查表 PDF，回傳相對於專案根目錄的路徑。"""
    fname = f"INSP-{insp.id:06d}-{insp.form_code}-{insp.inspect_date:%Y%m%d}.pdf"
    fpath = os.path.join(PDF_DIR, fname)
    doc = SimpleDocTemplate(
        fpath, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=18 * mm,
        title=insp.form.title,
    )
    story = [
        Paragraph(insp.form.title, title_style),
        Paragraph(f"單號 INSP-{insp.id:06d}", sub_style),
        Spacer(1, 5),
    ]

    meta = [[
        # 兩張建照、同一塊工地：工程名稱後標註棟別，存查文件才分得出
        # 這張表是在哪一棟做的檢查
        Paragraph("<b>工程名稱</b>", cell),
        Paragraph(f"{insp.site.name}（{insp.building}）" if insp.building
                  else insp.site.name, cell),
        Paragraph("<b>檢查日期</b>", cell), Paragraph(f"{insp.inspect_date:%Y-%m-%d}", cell),
    ], [
        Paragraph("<b>檢查地點</b>", cell), Paragraph(insp.location or "－", cell),
        Paragraph("<b>天氣</b>", cell), Paragraph(insp.weather or "－", cell),
    ], [
        # 以填報時填寫的姓名為準，未填才退回帳號名稱：現場共用同一組帳號，
        # 帳號名稱答不出「這張表是誰檢查的」。
        Paragraph("<b>檢查人員</b>", cell),
        Paragraph(insp.inspector_name or insp.inspector.display_name, cell),
        Paragraph("<b>提交時間</b>", cell),
        Paragraph(f"{insp.submitted_at:%Y-%m-%d %H:%M}" if insp.submitted_at else "－", cell),
    ]]
    mt = Table(meta, colWidths=[24 * mm, 66 * mm, 24 * mm, 66 * mm])
    mt.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f2f2f2")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#f2f2f2")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story += [mt, Spacer(1, 8)]

    rows = [[Paragraph("類別", head), Paragraph("檢查項目", head),
             Paragraph("合格", head), Paragraph("不合格", head),
             Paragraph("查驗結果／改善措施", head)]]
    styles = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (2, 1), (3, -1), "CENTER"),
    ]
    for idx, r in enumerate(results, start=1):
        ok = "✓" if r.result == "pass" else ("－" if r.result == "na" else "")
        ng = "✓" if r.result == "fail" else ""
        rows.append([
            Paragraph(r.item.category or "", cell_c),
            Paragraph(f"{r.item.seq}. {r.item.text}", cell),
            Paragraph(ok, cell_c), Paragraph(ng, cell_c),
            Paragraph(r.remark or "", cell),
        ])
        if r.result == "fail":
            styles.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#fdecec")))
    t = Table(rows, colWidths=[20 * mm, 78 * mm, 12 * mm, 16 * mm, 54 * mm], repeatRows=1)
    t.setStyle(TableStyle(styles))
    story += [t, Spacer(1, 10)]

    if findings:
        story.append(Paragraph("<b>本次開立缺失</b>", h2))
        frows = [[Paragraph(x, head) for x in
                  ("缺失單號", "災害類別", "缺失內容", "責任廠商／人", "改善方式", "狀態")]]
        for f in findings:
            action = "當場改善" if f.action_type == "onsite" else \
                f"限期改善（{f.due_date:%m/%d}前）" if f.due_date else "限期改善"
            frows.append([
                Paragraph(f"F{f.id:06d}", cell_c),
                Paragraph(f.hazard_label or "", cell_c),
                Paragraph(f.description, cell),
                Paragraph(f"{f.vendor.name if f.vendor else ''}／"
                          f"{f.responsible_person or ''}", cell),
                Paragraph(action, cell_c),
                Paragraph({"open": "改善中", "fixed": "待複驗",
                           "verified": "已複驗", "closed": "已結案"}
                          .get(f.status, f.status), cell_c),
            ])
        ft = Table(frows, colWidths=[20 * mm, 20 * mm, 58 * mm, 32 * mm, 30 * mm, 20 * mm],
                   repeatRows=1)
        ft.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story += [ft, Spacer(1, 10)]

    story.append(KeepTogether([Paragraph("<b>簽核</b>", h2), _sig_table(signatures)]))
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return os.path.relpath(fpath, BASE_DIR).replace("\\", "/")


def build_coordination_pdf(co, attendees, findings, signatures) -> str:
    """產出每日協議、巡視及處理紀錄表 PDF。"""
    fname = f"COORD-{co.id:06d}-{co.work_date:%Y%m%d}.pdf"
    fpath = os.path.join(PDF_DIR, fname)
    doc = SimpleDocTemplate(
        fpath, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=18 * mm,
        title="每日協議、巡視及處理紀錄表",
    )
    story = [
        Paragraph("每日協議、巡視及處理紀錄表", title_style),
        Paragraph(f"單號 COORD-{co.id:06d}", sub_style),
        Spacer(1, 5),
    ]

    meta = [[
        Paragraph("<b>工程名稱</b>", cell),
        Paragraph(f"{co.site.name}（{co.building}）" if co.building
                  else co.site.name, cell),
        Paragraph("<b>開會日期</b>", cell), Paragraph(f"{co.meeting_date:%Y-%m-%d}", cell),
        Paragraph("<b>作業日期</b>", cell), Paragraph(f"{co.work_date:%Y-%m-%d}", cell),
    ]]
    mt = Table(meta, colWidths=[22 * mm, 44 * mm, 22 * mm, 30 * mm, 22 * mm, 40 * mm])
    mt.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f2f2f2")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#f2f2f2")),
        ("BACKGROUND", (4, 0), (4, -1), colors.HexColor("#f2f2f2")),
    ]))
    story += [mt, Spacer(1, 8)]

    rows = [[Paragraph(x, head) for x in ("作業項目", "供應商", "職種", "參加協議人員", "作業內容")]]
    for a in attendees:
        rows.append([
            Paragraph(a.work_item or "", cell),
            Paragraph(a.vendor_name or (a.vendor.name if a.vendor else ""), cell),
            Paragraph(a.trade or "", cell),
            Paragraph(f"{a.person_name or ''}"
                      f"{'（' + a.employee_no + '）' if a.employee_no else ''}", cell),
            Paragraph(a.work_content or "", cell),
        ])
    at = Table(rows, colWidths=[34 * mm, 30 * mm, 22 * mm, 40 * mm, 54 * mm], repeatRows=1)
    at.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story += [at, Spacer(1, 8)]

    story.append(Paragraph("<b>一、協議事項</b>（應具體指明何處、何事、何人）", h2))
    story.append(Paragraph((co.agreement_text or "－").replace("\n", "<br/>"), body))

    story.append(Paragraph("<b>二、巡視結果</b>", h2))
    if findings:
        frows = [[Paragraph(x, head) for x in
                  ("項次", "災害類別", "缺失內容", "責任廠商／人", "改善方式")]]
        for i, f in enumerate(findings, 1):
            action = "當場改善" if f.action_type == "onsite" else \
                f"限期改善（{f.due_date:%m/%d}前）" if f.due_date else "限期改善"
            frows.append([
                Paragraph(str(i), cell_c), Paragraph(f.hazard_label or "", cell_c),
                Paragraph(f.description, cell),
                Paragraph(f"{f.vendor.name if f.vendor else ''}／"
                          f"{f.responsible_person or ''}", cell),
                Paragraph(action, cell_c),
            ])
        ft = Table(frows, colWidths=[12 * mm, 22 * mm, 68 * mm, 40 * mm, 38 * mm],
                   repeatRows=1)
        ft.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8e8e8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(ft)
    else:
        story.append(Paragraph(co.patrol_text or "本日巡視未發現缺失。", body))

    story.append(Paragraph("<b>三、處理情形</b>（說明停止作業、扣款及要求改善情形）", h2))
    story.append(Paragraph((co.handling_text or "－").replace("\n", "<br/>"), body))

    story += [Spacer(1, 10), KeepTogether([Paragraph("<b>簽核</b>", h2),
                                           _sig_table(signatures)])]
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return os.path.relpath(fpath, BASE_DIR).replace("\\", "/")


# ==========================================================================
# 監視器畫面危害查核單
# ==========================================================================
def _cctv_footer(canvas, doc):
    # 與自主檢查表不同：這張單沒有電子簽名，是印出來到現場查核、手寫簽名
    canvas.saveState()
    canvas.setFont(FONT, 7.5)
    canvas.setFillColor(colors.HexColor("#777777"))
    canvas.drawString(15 * mm, 10 * mm,
                      f"本查核單依監視器畫面初判於 {datetime.now():%Y-%m-%d %H:%M} 產出，"
                      f"內容須經現場查核確認；簽名以紙本為準")
    canvas.drawRightString(195 * mm, 10 * mm, f"第 {doc.page} 頁")
    canvas.restoreState()


SEVERITY_TEXT = {3: "高（可能立即造成重傷或死亡）", 2: "中（有明確缺失、有人暴露）",
                 1: "低（環境缺失，暫時無人暴露）"}


def build_cctv_check_pdf(ctx: dict) -> bytes:
    """產出單一危害項目的查核單，回傳 PDF 位元組（不落地存檔）。

    ctx 由 cctv_hazards.report_context() 組好。這是「查核單」不是缺失單：
    畫面初判要有人到現場確認，屬實才由查核人員依一般流程開立缺失，
    所以處置、責任廠商、簽名都留白給現場手寫（第一階段：列印→簽名→掃描）。
    """
    from html import escape as e
    from io import BytesIO

    f = ctx["finding"]
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=18 * mm,
        title=f"監視器畫面危害查核單 CV-{ctx['finding_id']:06d}",
    )
    grid = [("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
    shade = colors.HexColor("#f2f2f2")

    story = [
        Paragraph("監視器畫面危害查核單", title_style),
        Paragraph(f"單號 CV-{ctx['finding_id']:06d}", sub_style),
        Spacer(1, 5),
    ]

    cam = f"{ctx['label']}（{ctx['camera']}）" if ctx.get("label") else ctx["camera"]
    people = "－" if ctx.get("people_count") is None else f"約 {ctx['people_count']} 人"
    meta = [
        [Paragraph("<b>工程名稱</b>", cell), Paragraph(e(ctx["site_name"]), cell),
         Paragraph("<b>畫面位置</b>", cell), Paragraph(e(cam), cell)],
        [Paragraph("<b>拍攝時間</b>", cell), Paragraph(f"{ctx['taken_at']:%Y-%m-%d %H:%M:%S}", cell),
         Paragraph("<b>初判時間</b>", cell),
         Paragraph(f"{ctx['reviewed_at']:%Y-%m-%d %H:%M}" if ctx.get("reviewed_at") else "－", cell)],
        [Paragraph("<b>畫面人數</b>", cell), Paragraph(people, cell),
         Paragraph("<b>推定工項</b>", cell), Paragraph(e(ctx.get("work_items") or "－"), cell)],
    ]
    mt = Table(meta, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm])
    mt.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (0, -1), shade),
                                   ("BACKGROUND", (2, 0), (2, -1), shade)]))
    story += [mt, Spacer(1, 6)]

    if ctx.get("image"):
        img = Image(BytesIO(ctx["image"]), width=180 * mm, height=101 * mm, kind="proportional")
        cap = Paragraph(f"畫面中標號 {ctx['no']} 的框為本查核項目"
                        + ("；灰色框為同畫面其他初判項目" if ctx.get("others") else ""), sub_style)
        story += [img, cap, Spacer(1, 6)]
    else:
        story += [Paragraph("（截圖檔已依保留天數刪除，僅留文字紀錄）", body), Spacer(1, 6)]

    sev = f.get("severity") or 1
    hz = [
        [Paragraph("<b>危害類別</b>", cell), Paragraph(f"{e(f['category'])}（標號 {ctx['no']}）", cell),
         Paragraph("<b>嚴重度</b>", cell), Paragraph(SEVERITY_TEXT.get(sev, str(sev)), cell)],
        [Paragraph("<b>位置</b>", cell), Paragraph(e(f.get("location") or "－"), cell), "", ""],
        [Paragraph("<b>狀況描述</b>", cell), Paragraph(e(f["description"]), cell), "", ""],
        [Paragraph("<b>改善建議</b>", cell), Paragraph(e(f.get("suggestion") or "－"), cell), "", ""],
        [Paragraph("<b>法規依據</b>", cell), Paragraph(e(f.get("basis") or "－"), cell), "", ""],
    ]
    ht = Table(hz, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm])
    ht.setStyle(TableStyle(grid + [
        ("BACKGROUND", (0, 0), (0, -1), shade), ("BACKGROUND", (2, 0), (2, 0), shade),
        ("SPAN", (1, 1), (3, 1)), ("SPAN", (1, 2), (3, 2)),
        ("SPAN", (1, 3), (3, 3)), ("SPAN", (1, 4), (3, 4)),
        ("BACKGROUND", (3, 0), (3, 0), colors.HexColor(
            {3: "#fdecec", 2: "#fff4e0"}.get(sev, "#eef7ee"))),
    ]))
    story += [KeepTogether([Paragraph("<b>一、初判內容</b>", h2), ht])]

    if ctx.get("scene"):
        story.append(Paragraph(f"畫面描述：{e(ctx['scene'])}", body))
    if ctx.get("others"):
        story.append(Paragraph("同畫面其他初判項目：" + "；".join(
            f"{o['no']}. {e(o['category'])}（{o['severity_label']}）{e(o['description'])}"
            for o in ctx["others"]), body))

    # 二、現場查核（手寫）。已在系統查核過的帶出結果與缺失單號，不必再手抄
    box, yes = "□", "■"
    line = "＿＿＿＿＿＿＿＿＿＿"
    chk = ctx.get("check") or {}
    confirmed, dismissed = chk.get("status") == "confirmed", chk.get("status") == "dismissed"
    when = (chk.get("checked_at") or "").replace("T", " ")
    check_time = (f"{e(when)}（系統紀錄，查核人：{e(chk.get('checker_name') or '')}）" if chk
                  else "＿＿＿年＿＿月＿＿日　＿＿時＿＿分")
    result = (f"{yes if confirmed else box} 屬實　　{box} 部分屬實　　"
              f"{yes if dismissed else box} 現場已排除／不成立"
              + (f"（說明：{e(chk.get('note') or '')}）" if dismissed and chk.get("note")
                 else f"（說明：{line}{line}）"))
    issued = (f"{box} 否　　{yes} 是（缺失單號：{e(chk.get('finding_no') or '')}）" if confirmed
              else f"{yes if dismissed else box} 否　　{box} 是（缺失單號：{line}）")
    check = [
        [Paragraph("<b>查核時間</b>", cell),
         Paragraph(check_time, cell),
         Paragraph("<b>查核地點</b>", cell), Paragraph("", cell)],
        [Paragraph("<b>查核結果</b>", cell),
         Paragraph(result, cell), "", ""],
        [Paragraph("<b>責任廠商</b>", cell), Paragraph("", cell),
         Paragraph("<b>責任人</b>", cell), Paragraph("", cell)],
        [Paragraph("<b>處置方式</b><br/>（可複選）", cell),
         Paragraph(f"{box} 立即改善　　{box} 限期改善（＿＿月＿＿日前）　　"
                   f"{box} 代工　　{box} 扣款", cell), "", ""],
        [Paragraph("<b>是否開立缺失</b>", cell),
         Paragraph(issued, cell), "", ""],
        [Paragraph("<b>改善情形</b>", cell), Paragraph("", cell), "", ""],
        [Paragraph("<b>改善後照片</b>", cell),
         Paragraph("（黏貼或另附；照片上傳不等於改善完成，須經安衛人員覆驗）", sub_style), "", ""],
    ]
    ct = Table(check, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm],
               rowHeights=[10 * mm, 12 * mm, 10 * mm, 10 * mm, 9 * mm, 20 * mm, 38 * mm])
    ct.setStyle(TableStyle(grid + [
        ("BACKGROUND", (0, 0), (0, -1), shade), ("BACKGROUND", (2, 0), (2, 0), shade),
        ("BACKGROUND", (2, 2), (2, 2), shade),
        ("SPAN", (1, 1), (3, 1)), ("SPAN", (1, 3), (3, 3)), ("SPAN", (1, 4), (3, 4)),
        ("SPAN", (1, 5), (3, 5)), ("SPAN", (1, 6), (3, 6)),
        ("VALIGN", (1, 5), (3, 6), "TOP"),
    ]))
    story += [KeepTogether([Paragraph("<b>二、現場查核（由查核人員填寫）</b>", h2), ct])]

    # 三、簽名（集中在最後，列印後手寫）
    roles = ["查核人員", "責任廠商", "安衛人員覆驗", "工地主任"]
    sig = Table([[Paragraph(r, head) for r in roles],
                 [""] * len(roles),
                 [Paragraph("日期：　　／　　", cell_c)] * len(roles)],
                colWidths=[45 * mm] * len(roles), rowHeights=[7 * mm, 18 * mm, 7 * mm])
    sig.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee"))]))
    story += [KeepTogether([Paragraph("<b>三、簽名</b>", h2), sig])]

    doc.build(story, onFirstPage=_cctv_footer, onLaterPages=_cctv_footer)
    return buf.getvalue()
