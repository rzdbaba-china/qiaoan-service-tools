# -*- coding: utf-8 -*-
"""读取名单表格（.xls / .xlsx / .xlsm / .csv），自动定位「序号 / 姓名 / 身份证号码」列。"""

import csv
import os
import re
import shutil
import tempfile

ID18_RE = re.compile(r"^\d{17}[\dX]$")
ID15_RE = re.compile(r"^\d{15}$")


def _clean_cell(v):
    if v is None:
        return ""
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return str(v).strip()
    return str(v).strip()


def normalize_id(v):
    s = _clean_cell(v)
    if not s:
        return ""
    for ch in (" ", "\u3000", "\t", "\r", "\n", "\u00a0"):
        s = s.replace(ch, "")
    s = s.lstrip("'`’‘")
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s.upper()


def _load_rows(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xls":
        import xlrd
        wb = xlrd.open_workbook(path)
        sh = wb.sheet_by_index(0)
        return [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    if ext == ".csv":
        last_err = None
        for enc in ("utf-8-sig", "gbk", "gb18030", "utf-8"):
            try:
                with open(path, "r", encoding=enc, newline="") as f:
                    return [row for row in csv.reader(f)]
            except UnicodeDecodeError as e:
                last_err = e
                continue
        raise ValueError("CSV 文件编码无法识别：%s" % last_err)
    raise ValueError("不支持的文件格式：%s（支持 .xls / .xlsx / .csv）" % os.path.basename(path))


def _load_rows_with_fallback(path):
    """文件被 Excel/WPS 占用时，先以只读共享方式复制到临时文件再读。"""
    try:
        return _load_rows(path)
    except PermissionError:
        pass
    except OSError as e:
        # 部分占用场景不是 PermissionError 而是通用 OSError，统一走复制兜底
        first_err = e
    else:
        first_err = None
    ext = os.path.splitext(path)[1].lower()
    fd, tmp = tempfile.mkstemp(suffix=ext)
    os.close(fd)
    try:
        with open(path, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return _load_rows(tmp)
    except Exception:
        raise first_err or RuntimeError("无法读取文件（可能正被其他程序占用）：%s" % path)
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass


def read_name_list(path):
    """读取名单，返回 (persons, meta)。

    persons: [{'seq': '1', 'name': '张三', 'id': '4101...001X', 'valid': True, 'raw_id': '...'}, ...]
    meta:    列定位与统计信息
    """
    if not os.path.exists(path):
        raise FileNotFoundError("找不到名单文件：%s" % path)
    rows = _load_rows_with_fallback(path)

    header_idx = None
    id_col = name_col = seq_col = None
    for ri in range(min(len(rows), 12)):
        row = rows[ri]
        tid = tname = tseq = None
        for ci, cell in enumerate(row):
            text = _clean_cell(cell)
            if not text:
                continue
            if tid is None and ("身份证" in text or text in ("证件号码", "证件号", "证件编号")):
                tid = ci
            if tname is None and "姓名" in text and "身份证" not in text:
                tname = ci
            if tseq is None and "序号" in text:
                tseq = ci
        if tid is not None:
            header_idx, id_col, name_col, seq_col = ri, tid, tname, tseq
            break

    if header_idx is None:
        raise ValueError("未在前 12 行中找到“身份证”列，请确认表格包含“姓名 / 身份证号码”等表头")

    persons = []
    auto = 0
    for ri in range(header_idx + 1, len(rows)):
        row = rows[ri]
        if row is None:
            continue
        cells = list(row)
        max_col = max(id_col, name_col or 0, seq_col or 0)
        if len(cells) <= max_col:
            cells += [None] * (max_col + 1 - len(cells))
        raw_id = _clean_cell(cells[id_col])
        name = _clean_cell(cells[name_col]) if name_col is not None else ""
        if not raw_id and not name:
            continue
        pid = normalize_id(raw_id)
        auto += 1
        if seq_col is not None:
            sv = _clean_cell(cells[seq_col])
            if sv.endswith(".0") and sv[:-2].isdigit():
                sv = sv[:-2]
            seq = sv or str(auto)
        else:
            seq = str(auto)
        valid = bool(ID18_RE.match(pid) or ID15_RE.match(pid))
        persons.append({
            "seq": seq,
            "name": name,
            "id": pid,
            "valid": valid,
            "raw_id": raw_id,
        })

    if not persons:
        raise ValueError("名单文件中没有读到数据行")

    valid_n = sum(1 for p in persons if p["valid"])
    meta = {
        "header_row": header_idx + 1,
        "id_col": id_col,
        "name_col": name_col,
        "seq_col": seq_col,
        "total": len(persons),
        "valid": valid_n,
        "invalid": len(persons) - valid_n,
    }
    return persons, meta