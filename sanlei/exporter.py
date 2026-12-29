# -*- coding: utf-8 -*-
"""导出查询结果为 Excel（.xlsx），只输出用户勾选保留的列。"""

import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .fields import FIELD_LABELS, WRAP_KEYS


def export_xlsx(path, rows, selected_keys):
    """rows: [dict(字段key -> 值)]；selected_keys: 要保留输出的字段 key 列表。"""
    keys = [k for k in selected_keys if k in FIELD_LABELS]
    if not keys:
        raise ValueError("没有选择任何要输出的列")

    wb = Workbook()
    ws = wb.active
    ws.title = "有效证书查询结果"

    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_font = Font(name="微软雅黑", size=10, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F4E79")
    body_font = Font(name="微软雅黑", size=10)

    headers = [FIELD_LABELS.get(k, k) for k in keys]
    ws.append(headers)
    for ci in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=ci)
        c.font = head_font
        c.fill = head_fill
        c.border = border
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    widths = []
    for k in keys:
        mx = len(FIELD_LABELS.get(k, k)) * 2
        for r in rows:
            v = r.get(k)
            if v is not None:
                mx = max(mx, len(str(v)))
        widths.append(min(max(mx + 2, 8), 46))
    for ci, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(ci)].width = w

    for row in rows:
        ws.append([("" if row.get(k) is None else str(row.get(k))) for k in keys])

    for ri in range(2, len(rows) + 2):
        for ci, k in enumerate(keys, 1):
            c = ws.cell(row=ri, column=ci)
            c.font = body_font
            c.border = border
            c.number_format = "@"
            c.alignment = Alignment(vertical="center", wrap_text=(k in WRAP_KEYS))

    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(keys)), len(rows) + 1)

    # 第二个工作表：导出说明
    ws2 = wb.create_sheet("导出说明")
    ws2.column_dimensions["A"].width = 16
    ws2.column_dimensions["B"].width = 80
    info = [
        ("导出时间", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("数据来源", "全国工程质量安全监管信息平台公共服务门户（https://zlaq.mohurd.gov.cn）"),
        ("查询范围", "按名单身份证号查询，仅保留证书状态为“有效”的证书"),
        ("数据行数", str(len(rows))),
        ("导出列数", str(len(keys))),
        ("保留字段", "、".join(FIELD_LABELS.get(k, k) for k in keys)),
    ]
    for i, (a, b) in enumerate(info, 1):
        ca = ws2.cell(row=i, column=1, value=a)
        cb = ws2.cell(row=i, column=2, value=b)
        ca.font = Font(name="微软雅黑", size=10, bold=True)
        cb.font = Font(name="微软雅黑", size=10)
        cb.alignment = Alignment(wrap_text=True, vertical="center")

    wb.save(path)