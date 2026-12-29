# -*- coding: utf-8 -*-
"""
河南四库（hngcjs.hnjs.henan.gov.cn）企业信息抓取 —— Web 服务版
核心抓取、解析、缓存、Excel 读写逻辑与桌面版《河南四库抓取工具》保持一致。
"""
import os
import re
import json
import time
import base64
import shutil
import datetime
import threading

import requests

BASE = "https://hngcjs.hnjs.henan.gov.cn"
OCR = os.environ.get("OCR_URL", "https://ocr.rzdbaba.cc.cd:1000/api/ocr")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

COL_SEQ = "序号"
COL_CODE = "社会统一信用代码"
COL_NAME = "公司名字"
COL_CERT = "资质证书号"
COL_ORG = "资质发证日期"
COL_END = "资质发证有效期"
# 兼容早期版本写过的表头，避免重复加列
COL_ALIAS = {COL_ORG: ("发证日期",), COL_END: ("发证有效期",)}
COL_SAFE = "安全生产许可证"
COL_VALID = "安全生产许可证有效日期"
COL_STATUS = "证书状态"
COL_NOTE = "备注"
COL_DATE = "查询日期"


# ---------------------------------------------------------------- 平台抓取
class Fetcher:
    def __init__(self, log):
        self.log = log
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"})
        self.ocr_s = requests.Session()
        self.token_ok = False

    def warm(self):
        try:
            self.s.cookies.clear()
            self.s.get(BASE + "/", timeout=25)
        except Exception as e:
            self.log("  打开首页失败：%s" % e)

    def _ocr(self, data):
        b64 = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        for i in range(10):
            try:
                r = self.ocr_s.post(OCR, json={"image": b64, "save": False},
                                    timeout=25, headers={"Connection": "close"})
                return (r.json().get("code") or "").strip()
            except Exception:
                time.sleep(0.3 + i * 0.2)
        return ""

    def solve_captcha(self):
        for a in range(15):
            try:
                r = self.s.get(BASE + "/captcha/captchaImage1", timeout=20,
                               params={"timestamp": int(time.time() * 1000)})
                code = self._ocr(r.content)
                if not code:
                    time.sleep(1.2)
                    continue
                t = self.s.get(BASE + "/setToken", params={"validateCode": code}, timeout=20)
                if '"code":0' in t.text.replace(" ", ""):
                    self.token_ok = True
                    self.log("  验证码通过（第 %d 次尝试）" % (a + 1))
                    return True
            except Exception as e:
                self.log("  验证码异常：%s" % str(e)[:80])
            time.sleep(1.0)
        self.token_ok = False
        return False

    def get_safety(self, code):
        for _ in range(3):
            try:
                r = self.s.get(BASE + "/companyTab/safetyProduction",
                               params={"tyshxydm": code}, timeout=30)
                r.encoding = "utf-8"
                t = r.text
                if "查询不到" in t:
                    return {}
                pairs = dict(re.findall(
                    r"<td>\s*([^<]+?)\s*[:：]?\s*</td>\s*<td>\s*(.*?)\s*</td>", t, re.S))
                name = (pairs.get("企业名称") or "").strip()
                lic = (pairs.get("安全生产许可证") or "").strip()
                valid = (pairs.get("有效日期") or "").strip()
                if not name and not lic:
                    return {}
                return {"corpName": name, "safetyLic": lic, "safetyValidTo": valid}
            except Exception as e:
                self.log("  安许查询异常：%s" % str(e)[:80])
                time.sleep(3)
        return {"error": "安许查询失败"}

    def get_detail(self, code):
        """企业详情页（免验证码）：证书状态等一律照抄网页原文，不做任何判断"""
        for _ in range(3):
            try:
                r = self.s.get(BASE + "/company/enterpriseDetail",
                               params={"corpcode": code}, timeout=30)
                r.encoding = "utf-8"
                t = r.text
                out = {}
                m = re.search(r"证书状态\s*[:：]?\s*</td>\s*<td>\s*([^<]*)", t)
                if m:
                    out["safetyStatus"] = m.group(1).strip()
                m = re.search(r'<div class="hdhd">.*?<h2>(.*?)</h2>', t, re.S)
                if m and m.group(1).strip() and "平台" not in m.group(1):
                    out["detailName"] = m.group(1).strip()
                m = re.search(r"安全生产许可证\s*[:：]?\s*</td>\s*<td>\s*([^<]*)", t)
                if m:
                    out["detailLic"] = m.group(1).strip()
                return out
            except Exception as e:
                self.log("  详情页异常：%s" % str(e)[:80])
                time.sleep(2)
        return {}

    def post_qual(self, code):
        data = {"corpcode": code, "pageSize": 200, "pageNumber": 1}
        for _ in range(4):
            try:
                r = self.s.post(BASE + "/companyTab/compQualificationList",
                                data=data, timeout=40)
                if r.status_code == 400 and "3303" in r.text:
                    if not self.solve_captcha():
                        return {"error": "验证码未通过"}
                    continue
                if r.status_code != 200:
                    time.sleep(2)
                    continue
                return r.json()
            except Exception as e:
                self.log("  资质查询异常：%s" % str(e)[:80])
                time.sleep(3)
        return {"error": "资质查询失败"}

    def fetch(self, code):
        rec = {"code": code, "date": datetime.date.today().isoformat()}
        safety = self.get_safety(code)
        if safety.get("error"):
            rec.update(safety)
            return rec
        rec.update(safety)
        # 证书状态：只照抄详情页网页上的文字（如“有效”“其他”），自己不判断
        detail = self.get_detail(code)
        rec["detailDone"] = True
        rec["safetyStatus"] = (detail.get("safetyStatus") or "").strip()
        if not rec.get("corpName") and detail.get("detailName"):
            rec["corpName"] = detail["detailName"]
        j = self.post_qual(code)
        if j.get("error"):
            rec["error"] = j["error"]
            return rec
        rows = j.get("rows") or []
        if not rec.get("corpName") and rows:
            rec["corpName"] = str(rows[0].get("corpname") or "").strip()
        certids, statuses, orgs, ends = [], [], [], []
        for r in rows:
            cid = str(r.get("certid") or "").strip()
            if cid and cid not in certids:
                certids.append(cid)
            st = {"1": "正常", "0": "注册人员不足"}.get(str(r.get("errorFlag")), "")
            if st and st not in statuses:
                statuses.append(st)
            od = norm_date(r.get("organdate"))
            if od and od not in orgs:
                orgs.append(od)
            # 发证有效期：enddate 为空时从资质名称里的日期（zzxenddate 字段）提取
            ed = norm_date(r.get("enddate")) or norm_date(r.get("zzxenddate"))
            if not ed:
                for d in extract_dates(r.get("mark")) + extract_dates(r.get("description")):
                    if d not in ends:
                        ends.append(d)
            if ed and ed not in ends:
                ends.append(ed)
        rec["certIds"] = "、".join(certids)
        rec["orgDates"] = "、".join(sorted(orgs))
        rec["endDates"] = "、".join(sorted(ends))
        rec["datesV2"] = True
        rec["qualStatus"] = "注册人员不足" if "注册人员不足" in statuses else ("正常" if statuses else "")
        return rec


def extract_dates(text):
    """从文字里提取 YYYY-MM-DD / YYYY年MM月DD日 等格式的日期，返回规范化的 YYYY-MM-DD 列表"""
    if not text:
        return []
    s = str(text)
    out = []
    pat = re.compile(r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})\s*日?")
    for m in pat.finditer(s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            dt = datetime.date(y, mo, d)
        except Exception:
            continue
        v = dt.strftime("%Y-%m-%d")
        if v not in out:
            out.append(v)
    return out


def norm_date(v):
    """平台日期字段可能是 'YYYY-MM-DD' 字符串，也可能是毫秒时间戳整数，统一成 YYYY-MM-DD"""
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        try:
            ts = float(v)
            if ts <= 0:
                return ""
            if ts > 1e11:      # 毫秒
                ts /= 1000.0
            return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        except Exception:
            return ""
    s = str(v).strip()
    if not s:
        return ""
    if s.isdigit():
        return norm_date(int(s))
    return s[:10]


def make_note(rec):
    """生成备注：网站没有对应数据时提示；资质异常另行标注"""
    if rec.get("error"):
        return rec["error"]
    miss = []
    if not (rec.get("corpName") or "").strip() and not (rec.get("safetyLic") or "").strip() \
            and not (rec.get("certIds") or "").strip():
        return "网站未查到该企业"
    if not (rec.get("safetyLic") or "").strip():
        miss.append("无安许")
    if not (rec.get("certIds") or "").strip():
        miss.append("无资质证书")
    if rec.get("qualStatus") == "注册人员不足":
        miss.append("资质异常：注册人员不足")
    return "；".join(miss)


# ---------------------------------------------------------------- Excel IO
class Workbook:
    """同时支持 .xls（xlrd+xlwt）和 .xlsx（openpyxl）"""

    def __init__(self, path, sheet=None):
        self.path = path
        self.ext = os.path.splitext(path)[1].lower()
        self.sheet = sheet

    def read(self):
        if self.ext == ".xls":
            import xlrd
            rb = xlrd.open_workbook(self.path, formatting_info=False)
            sh = rb.sheet_by_name(self.sheet) if self.sheet else rb.sheet_by_index(0)
            rows = [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
        else:
            import openpyxl
            wb = openpyxl.load_workbook(self.path, data_only=True)
            ws = wb[self.sheet] if self.sheet else wb.worksheets[0]
            rows = [[c.value for c in r] for r in ws.iter_rows()]
        if not rows:
            return [], []
        headers = [str(v).strip() if v is not None else "" for v in rows[0]]
        return headers, rows[1:]

    def sheet_names(self):
        if self.ext == ".xls":
            import xlrd
            return xlrd.open_workbook(self.path).sheet_names()
        import openpyxl
        return openpyxl.load_workbook(self.path, read_only=True).sheetnames

    def write(self, header_map, records, backup=True):
        """header_map: 列名->列下标(0基)；records: 代码->rec"""
        if backup:
            bak = os.path.splitext(self.path)[0] + "_备份" + \
                  datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + self.ext
            shutil.copy2(self.path, bak)
            self.last_backup = bak

        def val(rec, key):
            return (rec or {}).get(key, "") or ""

        for rec in records.values():
            if "safetyStatus" not in rec:
                rec["safetyStatus"] = ""

        if self.ext == ".xls":
            import xlrd
            from xlutils.copy import copy as xl_copy
            rb = xlrd.open_workbook(self.path, formatting_info=True)
            names = rb.sheet_names()
            sh = rb.sheet_by_name(self.sheet) if self.sheet else rb.sheet_by_index(0)
            wb = xl_copy(rb)
            ws = wb.get_sheet(names.index(sh.name))
            c_code = header_map[COL_CODE]
            last_col = max(sh.ncols - 1, 0)

            def put(r, c, v, style=None):
                """写值但沿用原单元格的字体/边框/底色，不重排样式"""
                rr = r if r < sh.nrows else 0
                xf = None
                try:
                    if c < sh.ncols:
                        xf = sh.cell_xf_index(rr, c)
                    elif sh.ncols:
                        xf = sh.cell_xf_index(rr, last_col)   # 新列照抄本行最后一列样式
                except Exception:
                    xf = None
                ws.write(r, c, v)
                if xf is not None:
                    try:
                        ws._Worksheet__rows[r]._Row__cells[c].xf_idx = xf
                    except Exception:
                        pass

            n = 0
            for name, idx in header_map.items():
                cur = sh.cell_value(0, idx) if idx < sh.ncols else ""
                cura = str(cur).strip()
                if name in COL_ALIAS and cura in COL_ALIAS[name]:
                    cura = ""      # 旧表头改名成新列名
                put(0, idx, cura if cura else name)
            for r in range(1, sh.nrows):
                code = str(sh.cell_value(r, c_code)).strip()
                rec = records.get(code)
                if not rec:
                    continue
                self._put(put, r, header_map, rec, val)
                n += 1
            wb.save(self.path)
            return n
        else:
            import openpyxl
            from copy import copy as _copy
            wb = openpyxl.load_workbook(self.path)
            ws = wb[self.sheet] if self.sheet else wb.worksheets[0]
            c_code = header_map[COL_CODE]
            last_col = ws.max_column

            def put(r, c, v, style=None):
                """r 为 1 基 Excel 行号；只改值，保留原样式；新列照抄本行最后一列样式"""
                cell = ws.cell(row=r, column=c + 1)
                cell.value = v
                if c + 1 > last_col:
                    try:
                        cell._style = _copy(ws.cell(row=r, column=last_col)._style)
                    except Exception:
                        pass

            n = 0
            for name, idx in header_map.items():
                cur = ws.cell(row=1, column=idx + 1).value
                cura = str(cur).strip() if cur is not None else ""
                if name in COL_ALIAS and cura in COL_ALIAS[name]:
                    cura = ""
                put(1, idx, cura if cura else name)
            for r in range(2, ws.max_row + 1):
                code = ws.cell(row=r, column=c_code + 1).value
                code = str(code).strip() if code is not None else ""
                rec = records.get(code)
                if not rec:
                    continue
                todo = [(col, rec.get(key, "")) for col, key in
                        ((COL_NAME, "corpName"), (COL_CERT, "certIds"),
                         (COL_ORG, "orgDates"), (COL_END, "endDates"),
                         (COL_SAFE, "safetyLic"), (COL_VALID, "safetyValidTo"),
                         (COL_STATUS, "safetyStatus"))]
                todo.append((COL_NOTE, make_note(rec)))
                todo.append((COL_DATE, rec.get("date", "")))
                for col, v in todo:
                    idx = header_map.get(col)
                    if idx is None or (v == "" and col != COL_NOTE):
                        continue
                    put(r, idx, v)
                n += 1
            wb.save(self.path)
            return n

    @staticmethod
    def _put(write, r, header_map, rec, val, style=None):
        for col, key in ((COL_NAME, "corpName"), (COL_CERT, "certIds"),
                         (COL_ORG, "orgDates"), (COL_END, "endDates"),
                         (COL_SAFE, "safetyLic"), (COL_VALID, "safetyValidTo"),
                         (COL_STATUS, "safetyStatus")):
            idx = header_map.get(col)
            if idx is None:
                continue
            v = rec.get(key, "")
            if v:
                write(r, idx, v)
        idx = header_map.get(COL_NOTE)
        if idx is not None:
            write(r, idx, make_note(rec))
        idx = header_map.get(COL_DATE)
        if idx is not None:
            write(r, idx, rec.get("date", ""))


def _header_map_from(headers):
    hmap = {}
    for i, h in enumerate(headers):
        h = (h or "").strip()
        if h and h not in hmap:
            hmap[h] = i
    for canon, alts in COL_ALIAS.items():
        if canon not in hmap:
            for a in alts:
                if a in hmap:
                    hmap[canon] = hmap[a]
                    break
    nxt = (max(hmap.values()) + 1) if hmap else 0
    for c in (COL_NOTE, COL_DATE, COL_NAME, COL_CERT, COL_ORG, COL_END,
              COL_SAFE, COL_VALID, COL_STATUS):
        if c not in hmap:
            hmap[c] = nxt
            nxt += 1
    return hmap


def _safe_name(name):
    """保留中文文件名，去掉路径与危险字符"""
    base = os.path.basename((name or "名单.xls").replace("\\", "/")).strip()
    base = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", base)
    return base or "名单.xls"


# ---------------------------------------------------------------- 服务状态
class SikuiService:
    def __init__(self, data_dir, log_fn):
        self.data_dir = data_dir
        self.upload_dir = os.path.join(data_dir, "uploads", "sikui")
        os.makedirs(self.upload_dir, exist_ok=True)
        self.log = log_fn
        self.lock = threading.RLock()

        self.path = None
        self.filename = ""
        self.sheets = []
        self.sheet = ""
        self.code_col = "B"
        self.start_row = 2
        self.speed = 15
        self.mode = "missing"
        self.stale_before = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()

        self.headers = []
        self.header_map = {}
        self.rows = []            # [(excel_row, code)]
        self.records = {}         # code -> rec
        self.cache_file = None
        self.view_rows = []       # 界面展示用行
        self._idx_of_code = {}    # code -> view_rows 下标（重复取最后一行，同桌面版）

        self.running = False
        self.paused = False
        self.stop_flag = threading.Event()
        self.pause_flag = threading.Event()
        self.worker = None
        self.progress = (0, 0)
        self.status = "就绪：请上传 Excel 文件"
        self.version = 0
        self.last_backup = ""
        self.last_written = 0
        self.written = False

    # ---------- 快照
    def snapshot(self, known_version=None):
        with self.lock:
            same = known_version is not None and str(known_version) == str(self.version)
            return {
                "ok": True,
                "version": self.version,
                "loaded": bool(self.path),
                "filename": self.filename,
                "sheets": list(self.sheets),
                "sheet": self.sheet,
                "code_col": self.code_col,
                "start_row": self.start_row,
                "speed": self.speed,
                "mode": self.mode,
                "stale_before": self.stale_before,
                "rows": None if same else [dict(r) for r in self.view_rows],
                "running": self.running,
                "paused": self.paused,
                "progress": {"cur": self.progress[0], "total": self.progress[1]},
                "status": self.status,
                "last_backup": self.last_backup,
                "last_written": self.last_written,
                "written": self.written,
            }

    # ---------- 上传 / 加载
    def upload(self, filename, content):
        if self.running:
            return {"ok": False, "msg": "正在抓取中，请先停止再上传新文件"}
        name = _safe_name(filename)
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".xls", ".xlsx"):
            return {"ok": False, "msg": "只支持 .xls / .xlsx 文件"}
        path = os.path.join(self.upload_dir, name)
        tmp = path + ".uploading"
        with open(tmp, "wb") as f:
            f.write(content)
        os.replace(tmp, path)
        return self._load(path, name, None, "B", 2)

    def configure(self, sheet=None, code_col=None, start_row=None, speed=None,
                  mode=None, stale_before=None):
        with self.lock:
            if self.running and (sheet is not None or code_col is not None or start_row is not None):
                return {"ok": False, "msg": "正在抓取中，不能切换工作表/列/起始行"}
            if sheet is not None:
                self.sheet = sheet
            if code_col is not None:
                self.code_col = str(code_col).strip().upper()[:1] or "B"
            if start_row is not None:
                try:
                    self.start_row = max(1, min(100000, int(start_row)))
                except Exception:
                    self.start_row = 2
            if speed is not None:
                try:
                    self.speed = max(1, min(30, int(speed)))
                except Exception:
                    self.speed = 15
            if mode in ("missing", "all", "stale"):
                self.mode = mode
            if stale_before is not None:
                self.stale_before = str(stale_before).strip()
        if sheet is not None or code_col is not None or start_row is not None:
            return self._load(self.path, self.filename, self.sheet, self.code_col, self.start_row)
        return self.snapshot()

    def _load(self, p, display_name, sheet, code_col, start_row):
        if not p or not os.path.exists(p):
            return {"ok": False, "msg": "请先上传 Excel 文件"}
        try:
            wb0 = Workbook(p)
            names = wb0.sheet_names()
            if sheet not in names:
                sheet = names[-1] if names else ""
            wb2 = Workbook(p, sheet)
            headers, rows = wb2.read()
        except Exception as e:
            self.log("读取 Excel 失败：%s" % e)
            return {"ok": False, "msg": "读取失败：%s" % e}

        with self.lock:
            self.path = p
            self.filename = display_name
            self.sheets = names
            self.sheet = sheet
            self.code_col = code_col if code_col else "B"
            self.start_row = int(start_row or 2)
            self.headers = headers
            self.header_map = _header_map_from(headers)
            ci = max(0, min(25, ord(self.code_col[0].upper()) - 65)) if self.code_col else 1

            self.cache_file = os.path.splitext(p)[0] + ".fetchcache.jsonl"
            self.records = {}
            if os.path.exists(self.cache_file):
                try:
                    with open(self.cache_file, encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            code = (rec.get("code") or "").strip() if isinstance(rec, dict) else ""
                            if not code:
                                continue
                            # 只报错、没抓到任何有效信息的记录不覆盖旧的好记录
                            if rec.get("error") and not (rec.get("corpName") or rec.get("certIds") or rec.get("safetyLic")):
                                continue
                            self.records[code] = rec
                    for rec in self.records.values():
                        if "safetyStatus" not in rec:
                            rec["safetyStatus"] = ""
                        if not rec.get("qualStatus") and rec.get("certStatus") in ("正常", "注册人员不足"):
                            rec["qualStatus"] = rec.get("certStatus")
                except Exception:
                    pass

            def cell(row, name):
                idx = self.header_map.get(name)
                if idx is None or idx >= len(row) or row[idx] is None:
                    return ""
                return str(row[idx]).strip()

            self.rows = []
            self.view_rows = []
            self._idx_of_code = {}
            for i, row in enumerate(rows):
                excel_row = i + 2
                if excel_row < self.start_row:
                    continue
                code = ""
                if ci < len(row) and row[ci] is not None:
                    code = str(row[ci]).strip()
                if not code or code.lower() == "nan":
                    continue
                self.rows.append((excel_row, code))
                rec = self.records.get(code, {})
                name = cell(row, COL_NAME) or rec.get("corpName", "")
                cert = cell(row, COL_CERT) or rec.get("certIds", "")
                org = cell(row, COL_ORG) or rec.get("orgDates", "")
                end = cell(row, COL_END) or rec.get("endDates", "")
                safe = cell(row, COL_SAFE) or rec.get("safetyLic", "")
                valid = cell(row, COL_VALID) or rec.get("safetyValidTo", "")
                status = cell(row, COL_STATUS) or rec.get("safetyStatus", "")
                note = cell(row, COL_NOTE) or (make_note(rec) if rec else "")
                date = cell(row, COL_DATE) or rec.get("date", "")
                tag = "ok" if (name or safe) else "miss"
                if rec.get("error"):
                    tag = "err"
                vr = {"row": excel_row, "code": code, "name": name, "cert": cert,
                      "org": org, "end": end, "safe": safe, "valid": valid,
                      "status": status, "note": note, "date": date, "tag": tag}
                self._idx_of_code[code] = len(self.view_rows)
                self.view_rows.append(vr)
            self.written = False
            self.last_written = 0
            self.last_backup = ""
            self.status = "就绪，共 %d 家" % len(self.view_rows)
            self.progress = (0, len(self.view_rows))
            self.version += 1

        self.log("已加载 %s，工作表 %s，共 %d 家" % (os.path.basename(p), sheet, len(self.view_rows)))
        self.log("缓存：%s（已有 %d 条）" % (os.path.basename(self.cache_file), len(self.records)))
        return self.snapshot()

    # ---------- 目标行
    def _target_rows(self, mode, stale_before):
        if mode == "stale":
            try:
                cutoff = datetime.date.fromisoformat(stale_before.strip()[:10])
            except Exception:
                raise ValueError("请在“查询日期早于”后填 YYYY-MM-DD，例如 2026-06-01")
            out = []
            for excel_row, code in self.rows:
                idx = self._idx_of_code.get(code)
                d = self.view_rows[idx]["date"].strip() if idx is not None else ""
                if not d:
                    out.append((excel_row, code))
                    continue
                try:
                    if datetime.date.fromisoformat(d[:10]) < cutoff:
                        out.append((excel_row, code))
                except Exception:
                    out.append((excel_row, code))
            return out
        out = []
        for excel_row, code in self.rows:
            rec = self.records.get(code, {})
            if mode == "all":
                out.append((excel_row, code))
                continue
            if not rec or rec.get("error"):
                out.append((excel_row, code))
                continue
            if not (rec.get("corpName") or rec.get("safetyLic") or rec.get("certIds")):
                out.append((excel_row, code))
                continue
            if not rec.get("detailDone"):
                out.append((excel_row, code))
                continue
            if "orgDates" not in rec:
                out.append((excel_row, code))
                continue
            if not rec.get("datesV2") and rec.get("certIds"):
                out.append((excel_row, code))
        return out

    def start(self, mode="missing", stale_before="", speed=15, codes=None):
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "正在抓取中"}
            if not self.rows:
                return {"ok": False, "msg": "请先加载 Excel 文件"}
            self.mode = mode if mode in ("missing", "all", "stale") else "missing"
            if stale_before:
                self.stale_before = str(stale_before).strip()
            try:
                self.speed = max(1, min(30, int(speed or 15)))
            except Exception:
                self.speed = 15
            if codes is None:
                try:
                    todo = self._target_rows(self.mode, self.stale_before)
                except ValueError as e:
                    return {"ok": False, "msg": str(e)}
            else:
                wanted = set(codes)
                todo = [(r, c) for r, c in self.rows if c in wanted]
                if not todo:
                    return {"ok": False, "msg": "请先勾选要重抓的行"}
            if not todo:
                return {"ok": False, "msg": "没有需要抓取的行（可切换“全部重抓”）"}
            self.stop_flag.clear()
            self.pause_flag.clear()
            self.running = True
            self.paused = False
            self.progress = (0, len(todo))
            self.status = "抓取中…"
            self.written = False
            interval = 60.0 / max(int(self.speed or 15), 1)
            self.log("开始抓取：共 %d 家，按 %d 家/分钟约需 %.1f 分钟"
                     % (len(todo), self.speed, len(todo) / max(self.speed, 1)))
            self.worker = threading.Thread(target=self._run, args=(todo, interval), daemon=True)
            self.worker.start()
            return {"ok": True, "count": len(todo), "snapshot": self.snapshot()}

    def toggle_pause(self):
        with self.lock:
            if not self.running:
                return {"ok": False, "paused": False}
            if self.pause_flag.is_set():
                self.pause_flag.clear()
                self.paused = False
                self.log("继续抓取")
            else:
                self.pause_flag.set()
                self.paused = True
                self.log("已暂停")
            return {"ok": True, "paused": self.paused}

    def stop(self):
        with self.lock:
            if not self.running:
                return {"ok": False}
            self.stop_flag.set()
            self.log("正在停止…")
            return {"ok": True}

    def _save_cache(self, rec):
        if not self.cache_file:
            return
        try:
            with open(self.cache_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _update_row(self, rec):
        code = rec.get("code")
        idx = self._idx_of_code.get(code)
        if idx is None:
            return
        vr = self.view_rows[idx]
        vr.update({
            "name": rec.get("corpName", ""),
            "cert": rec.get("certIds", ""),
            "org": rec.get("orgDates", ""),
            "end": rec.get("endDates", ""),
            "safe": rec.get("safetyLic", ""),
            "valid": rec.get("safetyValidTo", ""),
            "status": rec.get("safetyStatus", ""),
            "note": make_note(rec),
            "date": rec.get("date", ""),
            "tag": "err" if rec.get("error") else ("ok" if (rec.get("corpName") or rec.get("safetyLic")) else "miss"),
        })

    def _run(self, todo, interval=4.0):
        fetcher = Fetcher(self._slog)
        fetcher.warm()
        total = len(todo)
        fail_captcha = 0
        t0 = time.time()
        for i, (excel_row, code) in enumerate(todo, start=1):
            while self.pause_flag.is_set() and not self.stop_flag.is_set():
                time.sleep(0.3)
            if self.stop_flag.is_set():
                self.log("已停止（完成 %d/%d）" % (i - 1, total))
                break
            started = time.time()
            try:
                rec = fetcher.fetch(code)
            except Exception as e:
                rec = {"code": code, "error": "异常：" + str(e)[:60],
                       "date": datetime.date.today().isoformat()}
            rec["row"] = excel_row
            # 失败保留旧数据
            with self.lock:
                if rec.get("error"):
                    old = self.records.get(code) or {}
                    merged = dict(old)
                    merged.update({k: v for k, v in rec.items() if k in ("error", "date", "row")})
                    merged["code"] = code
                    merged.setdefault("row", excel_row)
                    rec = merged
                self.records[code] = rec
                self._save_cache(rec)
                self._update_row(rec)
                el = time.time() - t0
                eta = el / i * (total - i) / 60
                self.progress = (i, total)
                self.status = "%d/%d  剩余约 %.0f 分钟" % (i, total, eta)
                self.version += 1
            self.log("[%d/%d] %s %s %s %s" % (
                i, total, code, rec.get("corpName", ""), rec.get("safetyLic", ""),
                rec.get("error", "")))

            if rec.get("error", "").startswith("验证码"):
                fail_captcha += 1
                if fail_captcha >= 3:
                    self.log("连续 3 次验证码失败，已中止。请检查 OCR 服务后重试。")
                    break
            else:
                fail_captcha = 0

            spent = time.time() - started
            if spent < interval:
                end = time.time() + (interval - spent)
                while time.time() < end and not self.stop_flag.is_set():
                    time.sleep(0.05)
        with self.lock:
            self.running = False
            self.paused = False
            self.pause_flag.clear()
            self.status = "抓取结束"
            cur, tot = self.progress
            self.version += 1
        self.log("抓取结束（本次完成 %d/%d）" % (self.progress[0], total))

    def _slog(self, msg):
        self.log(msg)

    # ---------- 检查空缺
    def check_missing(self):
        with self.lock:
            if not self.path or not self.rows:
                return {"ok": False, "msg": "请先加载 Excel 文件", "count": 0}
            miss = 0
            for vr in self.view_rows:
                if not (vr.get("name") or "").strip() or not (vr.get("safe") or "").strip() \
                        or not (vr.get("cert") or "").strip():
                    miss += 1
                    vr["tag"] = "miss"
            self.version += 1
        self.log("空缺检查：%d 家（缺公司名/资质证书号/安许之一）" % miss)
        return {"ok": True, "count": miss}

    # ---------- 重抓选中
    def refetch(self, codes, speed=15):
        with self.lock:
            if self.running:
                self.log("正在抓取中，请先停止再重抓选中行")
                return {"ok": False, "msg": "正在抓取中，请先停止再重抓选中行"}
            if not codes:
                return {"ok": False, "msg": "请先勾选要重抓的行"}
            for code in codes:
                self.records.pop(code, None)
            if speed:
                try:
                    self.speed = max(1, min(30, int(speed)))
                except Exception:
                    pass
            self.stop_flag.clear()
            self.pause_flag.clear()
            todo = [(r, c) for r, c in self.rows if c in set(codes)]
            if not todo:
                return {"ok": False, "msg": "选中的行不在当前表格中"}
            self.running = True
            self.paused = False
            self.progress = (0, len(todo))
            self.status = "抓取中…"
            self.written = False
        self.log("重抓选中 %d 家" % len(todo))
        interval = 60.0 / max(int(self.speed or 15), 1)
        self.worker = threading.Thread(target=self._run, args=(todo, interval), daemon=True)
        self.worker.start()
        return {"ok": True, "count": len(todo), "snapshot": self.snapshot()}

    # ---------- 写回 Excel
    def write_back(self):
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "抓取仍在进行中，请等待结束或先停止"}
            if not self.path or not self.records:
                return {"ok": False, "msg": "没有可写入的数据"}
            path = self.path
            sheet = self.sheet
        try:
            wb = Workbook(path, sheet)
            headers, _ = wb.read()
            hmap = _header_map_from(headers)
            n = wb.write(hmap, self.records)
            bak = os.path.basename(getattr(wb, "last_backup", ""))
            with self.lock:
                self.last_backup = bak
                self.last_written = n
                self.written = True
                self.version += 1
            self.log("已写入 %d 行到 %s" % (n, os.path.basename(path)))
            if bak:
                self.log("原文件已备份：%s" % bak)
            return {"ok": True, "written": n, "backup": bak, "msg": "已写入 %d 行" % n}
        except Exception as e:
            self.log("写入失败：%s" % e)
            return {"ok": False, "msg": "写入失败：%s" % e}