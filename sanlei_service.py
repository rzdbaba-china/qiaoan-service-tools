# -*- coding: utf-8 -*-
"""三类人员有效证书批量查询 —— Web 服务版（核心逻辑与桌面版 app.py 一致）"""
import datetime
import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from sanlei import fields as F
from sanlei.client import SiteClient, SiteBlockedError, mask_id, mask_name
from sanlei.exporter import export_xlsx
from sanlei.readers import read_name_list

DEFAULT_CFG = {
    "selected_fields": list(F.DEFAULT_SELECTED),
    "concurrency": 3,
    "interval": 0.5,
    "include_no_cert": True,
    "auto_export": True,
    "last_file": "",
}
CONC_CHOICES = ("1", "2", "3", "4", "5")


def _safe_name(name):
    base = os.path.basename((name or "名单.xls").replace("\\", "/")).strip()
    base = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", base)
    return base or "名单.xls"


class SanleiService:
    def __init__(self, data_dir, log_fn):
        self.data_dir = data_dir
        self.log = log_fn
        self.upload_dir = os.path.join(data_dir, "uploads", "sanlei")
        self.export_dir = os.path.join(data_dir, "exports", "sanlei")
        self.font_dir = os.path.join(data_dir, "字体缓存")
        self.cfg_path = os.path.join(data_dir, "config", "sanlei_config.json")
        for d in (self.upload_dir, self.export_dir, self.font_dir, os.path.dirname(self.cfg_path)):
            os.makedirs(d, exist_ok=True)

        self.lock = threading.RLock()
        self.cfg = self._load_cfg()
        self.file_path = ""
        self.file_name = ""
        self.persons = []
        self.meta = None
        self.results = {}
        self.running = False
        self.stop_event = threading.Event()
        self.blocked = False
        self.blocked_msg = ""
        self.stat = self._new_stat()
        self.done = 0
        self.total = 0
        self.start_ts = 0.0
        self.version = 0
        self.loaded = False
        self.load_status = "就绪：请上传名单文件（Excel/CSV）"
        self.final_status = ""
        self.last_export = None   # {"name":..., "rows":..., "cols":...}

    # ------------------------------------------------------------------ 配置
    def _load_cfg(self):
        cfg = dict(DEFAULT_CFG)
        cfg["selected_fields"] = list(DEFAULT_CFG["selected_fields"])
        try:
            with open(self.cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                sel = data.get("selected_fields")
                if isinstance(sel, list):
                    sel = [k for k in F.FIELD_KEYS if k in sel]
                    if sel:
                        cfg["selected_fields"] = sel
                for k in ("concurrency", "interval", "include_no_cert", "auto_export", "last_file"):
                    if k in data:
                        cfg[k] = data[k]
        except Exception:
            pass
        try:
            cfg["concurrency"] = max(1, min(5, int(cfg.get("concurrency", 3))))
        except Exception:
            cfg["concurrency"] = 3
        try:
            cfg["interval"] = max(0.0, min(10.0, float(cfg.get("interval", 0.5))))
        except Exception:
            cfg["interval"] = 0.5
        cfg["include_no_cert"] = bool(cfg.get("include_no_cert", True))
        cfg["auto_export"] = bool(cfg.get("auto_export", True))
        if not isinstance(cfg.get("last_file"), str):
            cfg["last_file"] = ""
        return cfg

    def _save_cfg(self):
        data = {
            "selected_fields": self.cfg["selected_fields"],
            "concurrency": self.cfg["concurrency"],
            "interval": self.cfg["interval"],
            "include_no_cert": self.cfg["include_no_cert"],
            "auto_export": self.cfg.get("auto_export", True),
            "last_file": self.cfg.get("last_file", ""),
        }
        try:
            os.makedirs(os.path.dirname(self.cfg_path), exist_ok=True)
            with open(self.cfg_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log("[配置] 保存设置失败：%s" % e)

    def update_config(self, payload):
        with self.lock:
            if self.running and ("selected_fields" in payload or "include_no_cert" in payload):
                return {"ok": False, "msg": "查询进行中，请停止或等待完成后再修改字段设置"}
            old = dict(self.cfg)
            if "selected_fields" in payload:
                sel = payload.get("selected_fields")
                if isinstance(sel, list):
                    sel = [k for k in F.FIELD_KEYS if k in sel]
                if not sel:
                    return {"ok": False, "msg": "至少保留一列"}
                self.cfg["selected_fields"] = sel
            if "include_no_cert" in payload:
                self.cfg["include_no_cert"] = bool(payload["include_no_cert"])
            if "auto_export" in payload:
                self.cfg["auto_export"] = bool(payload["auto_export"])
            if "concurrency" in payload:
                try:
                    self.cfg["concurrency"] = max(1, min(5, int(float(payload["concurrency"]))))
                except Exception:
                    pass
            if "interval" in payload:
                try:
                    self.cfg["interval"] = max(0.0, min(10.0, round(float(payload["interval"]), 2)))
                except Exception:
                    pass
            self._save_cfg()
            self.version += 1
            if "concurrency" in payload and self.cfg["concurrency"] != old.get("concurrency"):
                self.log("[设置] 并发线程数已切换为 %d 路（下次查询或下次任务生效）" % self.cfg["concurrency"])
            if "auto_export" in payload and self.cfg["auto_export"] != old.get("auto_export"):
                self.log("[设置] 查询完毕自动输出 Excel：%s" % ("开启" if self.cfg["auto_export"] else "关闭"))
            if "selected_fields" in payload:
                sel = self.cfg["selected_fields"]
                self.log("[设置] 已更新保留字段：共 %d 列（%s）；结果含无有效证书人员=%s；并发 %d 路，间隔 %.1f 秒"
                         % (len(sel), "、".join(F.FIELD_LABELS[k] for k in sel),
                            "是" if self.cfg["include_no_cert"] else "否",
                            self.cfg["concurrency"], self.cfg["interval"]))
        return {"ok": True, "cfg": self._cfg_view()}

    def _cfg_view(self):
        return {
            "selected_fields": [k for k in F.FIELD_KEYS if k in self.cfg["selected_fields"]],
            "concurrency": int(self.cfg["concurrency"]),
            "interval": float(self.cfg["interval"]),
            "include_no_cert": bool(self.cfg["include_no_cert"]),
            "auto_export": bool(self.cfg["auto_export"]),
            "fields": [{"key": k, "label": lb, "default": bool(d), "width": w}
                       for (k, lb, d, w) in F.FIELDS],
        }

    @staticmethod
    def _new_stat():
        return {"ok": 0, "no_valid": 0, "fail": 0, "certs": 0, "skip": 0}

    # ------------------------------------------------------------------ 状态
    def _rows_for_display(self):
        include_no = bool(self.cfg.get("include_no_cert", True))
        out = []
        for i in sorted(self.results.keys()):
            for row in self.results[i]:
                if not include_no and row.get("query_status") != "成功":
                    continue
                out.append(row)
        return out

    def _status_text(self):
        if self.running:
            el = (time.time() - self.start_ts) if self.start_ts else 0.0
            s = self.stat
            return ("共 %d 人 ｜ 已完成 %d/%d ｜ 有有效证书 %d 人（%d 本） ｜ 无有效证书 %d 人 ｜ 失败 %d 人 ｜ 用时 %.1f 秒"
                    % (self.total, self.done, self.total, s["ok"], s["certs"],
                       s["no_valid"], s["fail"], el))
        if self.blocked:
            return "任务已停止：站点防火墙拦截（ATD_FORBIDDEN），请稍后或更换网络再试"
        if self.final_status:
            return self.final_status
        if self.loaded:
            return self.load_status
        return "就绪：请上传名单文件（Excel/CSV）"

    def snapshot(self):
        with self.lock:
            cols = [k for k in F.FIELD_KEYS if k in self.cfg["selected_fields"]]
            rows = []
            for r in self._rows_for_display():
                st = str(r.get("query_status", ""))
                if st == "成功":
                    tag = "ok"
                elif "失败" in st or "异常" in st:
                    tag = "err"
                elif "停止" in st:
                    tag = "skip"
                else:
                    tag = "warn"
                item = {k: ("" if r.get(k) is None else str(r.get(k, ""))) for k in cols}
                item["_tag"] = tag
                rows.append(item)
            return {
                "ok": True,
                "version": self.version,
                "loaded": self.loaded,
                "filename": self.file_name,
                "total": self.total,
                "done": self.done,
                "running": self.running,
                "blocked": self.blocked,
                "blocked_msg": self.blocked_msg,
                "status": self._status_text(),
                "stat": dict(self.stat),
                "rows": rows,
                "cols": cols,
                "export": self.last_export,
                "cfg": self._cfg_view(),
            }

    # ------------------------------------------------------------------ 名单
    def restore_last(self):
        last = self.cfg.get("last_file") or ""
        if last and os.path.exists(last):
            self._load_file(last, os.path.basename(last), auto=True)

    def upload(self, filename, content):
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "正在查询中，请先停止或等待完成"}
        name = _safe_name(filename)
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".xls", ".xlsx", ".xlsm", ".csv"):
            return {"ok": False, "msg": "只支持 .xls / .xlsx / .xlsm / .csv 名单文件"}
        path = os.path.join(self.upload_dir, name)
        tmp = path + ".uploading"
        with open(tmp, "wb") as f:
            f.write(content)
        os.replace(tmp, path)
        return self._load_file(path, name)

    def _load_file(self, path, display_name, auto=False):
        try:
            persons, meta = read_name_list(path)
        except Exception as e:
            self.log("[名单] 读取失败：%s" % e)
            return {"ok": False, "msg": "读取失败：%s" % e}
        with self.lock:
            self.file_path = path
            self.file_name = display_name
            self.persons = persons
            self.meta = meta
            self.results = {}
            self.done = 0
            self.total = len(persons)
            self.stat = self._new_stat()
            self.start_ts = 0.0
            self.loaded = True
            self.blocked = False
            self.blocked_msg = ""
            self.final_status = ""
            self.load_status = ("已读取名单：%d 人（身份证号格式有效 %d 人，异常 %d 人）。点击“开始查询”。"
                                % (meta["total"], meta["valid"], meta["invalid"]))
            self.last_export = None
            self.cfg["last_file"] = path
            self._save_cfg()
            self.version += 1

        def col_desc(c):
            return ("第 %d 列" % (c + 1)) if c is not None else "无（自动编号）"

        self.log("=" * 78)
        self.log("[名单] 已读取文件：%s" % display_name)
        self.log("[名单] 表头定位：第 %d 行；序号=%s，姓名=%s，身份证号码=%s"
                 % (meta["header_row"], col_desc(meta["seq_col"]), col_desc(meta["name_col"]), col_desc(meta["id_col"])))
        self.log("[名单] 共 %d 人：身份证号格式有效 %d 人，格式异常 %d 人" % (meta["total"], meta["valid"], meta["invalid"]))
        return self.snapshot()

    # ------------------------------------------------------------------ 查询
    def start(self):
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "查询正在进行中"}
            if not self.persons:
                return {"ok": False, "msg": "请先上传并读取名单文件"}
            self._save_cfg()
            self.results = {}
            self.done = 0
            self.total = len(self.persons)
            self.stat = self._new_stat()
            self.start_ts = time.time()
            self.stop_event = threading.Event()
            self.blocked = False
            self.blocked_msg = ""
            self.final_status = ""
            self.last_export = None
            self.running = True
            self.version += 1
            self.log("=" * 78)
            self.log("[任务] 开始批量查询：共 %d 人 ｜ 并发 %d 路 ｜ 请求间隔 %.1f 秒 ｜ 仅保留“有效”证书 ｜ 输出 %d 列"
                     % (self.total, int(self.cfg["concurrency"]), float(self.cfg["interval"]),
                        len(self.cfg["selected_fields"])))
            threading.Thread(target=self._worker, daemon=True).start()
            return {"ok": True}

    def stop(self):
        with self.lock:
            if not self.running:
                return {"ok": False}
            self.stop_event.set()
            self.log("[任务] 已发出停止指令，等待进行中的请求结束…")
            return {"ok": True}

    def _worker(self):
        try:
            client = SiteClient(log=self.log, min_interval=float(self.cfg["interval"]))
            client.font_cache_dir = self.font_dir
            try:
                client.warmup()
            except SiteBlockedError as e:
                with self.lock:
                    self.blocked = True
                    self.blocked_msg = str(e)
                self.log("[拦截] %s" % e)
                self.log("[拦截] 任务立即终止，未再发送任何查询请求。")
                for i, person in enumerate(self.persons):
                    self.results[i] = [self._base_row(person, "已停止（站点拦截）", str(e))]
                with self.lock:
                    self.done = self.total
                    self.stat["skip"] = self.total
                    self.version += 1
                self._finish({"aborted": True, "elapsed": time.time() - self.start_ts})
                return
            except Exception as e:
                self.log("[错误] 会话初始化失败：%s" % e)
                for i, person in enumerate(self.persons):
                    self.results[i] = [self._base_row(person, "查询失败", "会话初始化失败：%s" % e)]
                with self.lock:
                    self.done = self.total
                    self.stat["fail"] = self.total
                    self.version += 1
                self._finish({"aborted": True, "elapsed": time.time() - self.start_ts})
                return

            conc = max(1, min(5, int(self.cfg["concurrency"])))
            ex = ThreadPoolExecutor(max_workers=conc)
            futs = {}
            for i, person in enumerate(self.persons):
                if self.stop_event.is_set():
                    break
                futs[ex.submit(self._query_one, client, i, person)] = i

            for fut in as_completed(futs):
                i = futs[fut]
                try:
                    rows, kind, n_cert, _elapsed = fut.result()
                except Exception as e:
                    person = self.persons[i]
                    self.log("[错误] 名单第 %s 行 %s：查询线程异常：%s" % (person["seq"], mask_id(person["id"]), e))
                    rows, kind, n_cert = [self._base_row(person, "查询失败", "程序异常：%s" % e)], "fail", 0
                with self.lock:
                    self.results[i] = rows
                    self.done += 1
                    if kind == "ok":
                        self.stat["ok"] += 1
                        self.stat["certs"] += n_cert
                    elif kind == "no_valid":
                        self.stat["no_valid"] += 1
                    elif kind == "skip":
                        self.stat["skip"] += 1
                    else:
                        self.stat["fail"] += 1
                    self.version += 1

            ex.shutdown(wait=True, cancel_futures=True)

            # 字体使用情况汇总：本地命中 / 联网入库 / 是否有遗漏字体
            self._log_font_summary(client)

            if self.stop_event.is_set():
                with self.lock:
                    for i, person in enumerate(self.persons):
                        if i not in self.results:
                            self.results[i] = [self._base_row(person, "已停止（未查询）")]
                    self.version += 1

            self._finish({"aborted": self.stop_event.is_set(), "elapsed": time.time() - self.start_ts})
        except Exception as e:
            self.log("[错误] 任务异常终止：%s" % e)
            self.log(traceback.format_exc().rstrip())
            self._finish({"aborted": True, "elapsed": time.time() - self.start_ts if self.start_ts else 0.0})

    def _finish(self, summary):
        with self.lock:
            self.running = False
            self.final_status = ""
        el = summary.get("elapsed") or ((time.time() - self.start_ts) if self.start_ts else 0.0)
        s = self.stat
        self.log("=" * 78)
        if summary.get("aborted"):
            self.log("[任务] 已停止：完成 %d/%d 人 ｜ 有有效证书 %d 人（共 %d 本） ｜ 无有效证书 %d 人 ｜ 失败/跳过 %d 人 ｜ 用时 %.1f 秒"
                     % (self.done, self.total, s["ok"], s["certs"], s["no_valid"], s["fail"] + s["skip"], el))
        else:
            self.log("[任务] 全部完成：%d 人 ｜ 有有效证书 %d 人（共 %d 本） ｜ 无有效证书 %d 人 ｜ 失败 %d 人 ｜ 用时 %.1f 秒"
                     % (self.total, s["ok"], s["certs"], s["no_valid"], s["fail"], el))
        self.log("[任务] 结果已显示在界面表格中；如需保存，点击“导出 Excel”，将按当前勾选保留的列导出。")
        self.log("=" * 78)

        if self.blocked:
            msg = self.blocked_msg or "站点防火墙拦截（ATD_FORBIDDEN）"
            self.log("[拦截] %s" % msg)
            self.log("[拦截] 任务已立即停止，未自动输出 Excel。请等待站点解封、更换网络/IP 或调低并发与请求频率后再试。")
            with self.lock:
                self.final_status = "任务已停止：站点防火墙拦截（ATD_FORBIDDEN），请稍后或更换网络再试"
                self.version += 1
            return

        # 查询完毕自动输出（正常跑完且勾选了“查询完毕自动输出Excel”时生效）
        if (not summary.get("aborted")) and self.cfg.get("auto_export", True):
            self._auto_export()
        with self.lock:
            self.version += 1

    def _log_font_summary(self, client):
        """任务结束后汇总字体本地化情况，并明确报告是否有遗漏（取不到）的字体。"""
        try:
            local_ids, net_ids, missing = client.font_usage_summary()
        except Exception as e:
            self.log("[字体汇总] 统计失败：%s" % e)
            return
        self.log("-" * 78)
        self.log("[字体汇总] 本次共涉及字体 %d 个：本地字体库命中 %d 个（未请求网络），联网下载并已入库 %d 个"
                 % (len(local_ids) + len(net_ids) + len(missing), len(local_ids), len(net_ids)))
        if local_ids:
            self.log("[字体汇总] 本地命中：%s" % "、".join(local_ids))
        if net_ids:
            self.log("[字体汇总] 新下载入库：%s" % "、".join(net_ids))
        if missing:
            self.log("[字体汇总] 发现遗漏字体 %d 个（本地无缓存且未能从站点获取，相关字段保留原文，需重查）：" % len(missing))
            for fid in sorted(missing):
                self.log("[字体汇总]   %s —— %s" % (fid, missing[fid]))
        else:
            self.log("[字体汇总] 未发现遗漏字体：本次用到的字体全部可用，且均已本地化保存在「字体缓存」文件夹")
        self.log("-" * 78)

    def _base_row(self, person, status, remark=""):
        r = {k: "" for k in F.FIELD_KEYS}
        full_id = str(person.get("id") or person.get("raw_id") or "")
        r["list_seq"] = str(person.get("seq", ""))
        r["input_name"] = str(person.get("name", ""))
        r["input_id"] = full_id
        r["sfzjhm"] = full_id
        r["query_status"] = status
        r["remark"] = remark
        r["query_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return r

    def _query_one(self, client, i, person):
        tag = "[%d/%d]" % (i + 1, self.total)
        t0 = time.time()
        if self.stop_event.is_set():
            return [self._base_row(person, "已停止（未查询）")], "skip", 0, 0.0
        if not person.get("valid"):
            self.log("%s 名单第 %s 行：身份证号“%s”格式异常（应为 18 位或 15 位），已跳过查询"
                     % (tag, person.get("seq"), person.get("raw_id") or "空"))
            return [self._base_row(person, "名单身份证号格式异常")], "fail", 0, 0.0

        name_m = mask_name(person["name"]) if person["name"] else "（无姓名）"
        id_m = mask_id(person["id"])
        prefix = "%s %s %s：" % (tag, name_m, id_m)
        self.log("%s开始查询" % prefix)
        try:
            res = client.query_person(person["id"], log_prefix=prefix)
        except SiteBlockedError as e:
            el = time.time() - t0
            is_first = not self.stop_event.is_set()
            with self.lock:
                self.blocked = True
                self.blocked_msg = str(e)
            self.stop_event.set()
            if is_first:
                self.log("%s[拦截] 查询过程中遇到站点防火墙拦截：%s（耗时 %.2fs）" % (prefix, e, el))
                self.log("%s[拦截] 已立即停止整个任务，不再继续请求站点，避免被封禁时间延长。" % prefix)
            return [self._base_row(person, "已停止（站点拦截）", str(e))], "skip", 0, el
        except Exception as e:
            el = time.time() - t0
            self.log("%s[失败] 查询出错：%s（耗时 %.2fs）" % (prefix, e, el))
            return [self._base_row(person, "查询失败", str(e))], "fail", 0, el

        total = int(res.get("records_total") or 0)
        valid = res.get("valid_records") or []
        if valid:
            rows = []
            for rec in valid:
                r = self._base_row(person, "成功")
                for k in ("xm", "xb", "sfzjlx", "aqscglrylx", "szqymc", "szqytyshxydm", "aqsckhhgzsbh",
                          "zszt", "certstatusdescription", "zw", "khjg", "issueddate", "fzrq",
                          "yxqksrq", "yxqjsrq", "isdz", "iskq", "aqscglindex", "rowguid"):
                    v = rec.get(k)
                    if k == "isdz":
                        if v in (True, 1, "1", "true", "True", "是"):
                            v = "是"
                        elif v in (False, 0, "0", "false", "False", "否"):
                            v = "否"
                        elif v is None:
                            v = ""
                        else:
                            v = str(v)
                    elif v is None:
                        v = ""
                    else:
                        v = str(v)
                    r[k] = v
                # 备注：状态为有效但有效期已过时提示
                yxq = r.get("yxqjsrq", "")
                if yxq and len(yxq) >= 10:
                    try:
                        if datetime.date.fromisoformat(yxq[:10]) < datetime.date.today():
                            r["remark"] = "状态为有效，但有效期结束日期已过，请核实"
                    except ValueError:
                        pass
                rows.append(r)
            el = time.time() - t0
            self.log("%s完成：有效证书 %d 本，耗时 %.2fs" % (prefix, len(rows), el))
            return rows, "ok", len(rows), el

        if total == 0:
            el = time.time() - t0
            self.log("%s完成：平台无该身份证号记录，无有效证书，耗时 %.2fs" % (prefix, el))
            return [self._base_row(person, "未查询到记录")], "no_valid", 0, el

        other = res.get("other_status") or {}
        other_txt = "、".join("%s×%d" % (k, v) for k, v in other.items()) or "非有效"
        el = time.time() - t0
        self.log("%s完成：平台共 %d 条记录但均非有效（%s），无有效证书，耗时 %.2fs" % (prefix, total, other_txt, el))
        return [self._base_row(person, "无有效证书", "平台共 %d 条记录，状态均非有效（%s）" % (total, other_txt))], "no_valid", 0, el

    # ------------------------------------------------------------------ 导出
    def _do_export(self, prefix):
        rows = self._rows_for_display()
        if not rows:
            return None
        keys = [k for k in F.FIELD_KEYS if k in self.cfg["selected_fields"]]
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        name = "%s_%s.xlsx" % (prefix, ts)
        path = os.path.join(self.export_dir, name)
        export_xlsx(path, rows, keys)
        with self.lock:
            self.last_export = {"name": name, "rows": len(rows), "cols": len(keys), "ts": time.time()}
            self.version += 1
        return path, name, len(rows), len(keys)

    def _auto_export(self):
        rows = self._rows_for_display()
        if not rows:
            self.log("[自动输出] 没有可输出的结果行，已跳过自动输出")
            return
        try:
            path, name, nr, nc = self._do_export("三类人员有效证书_查询结果")
        except Exception as e:
            self.log("[自动输出] 自动输出失败：%s" % e)
            return
        self.log("[自动输出] 查询完毕已自动输出 Excel：%d 行 × %d 列 → %s" % (nr, nc, name))
        with self.lock:
            self.final_status = "查询完毕，已自动输出 Excel：%s（共 %d 行）" % (name, nr)

    def export_excel(self):
        with self.lock:
            if self.running:
                return {"ok": False, "msg": "查询进行中，请等待完成后再导出"}
        if not self._rows_for_display():
            return {"ok": False, "msg": "当前没有可导出的查询结果，请先开始查询"}
        try:
            path, name, nr, nc = self._do_export("三类人员有效证书")
        except Exception as e:
            self.log("[导出] 导出失败：%s" % e)
            return {"ok": False, "msg": "导出失败：%s" % e}
        self.log("[导出] 已导出 %d 行 × %d 列 → %s" % (nr, nc, name))
        return {"ok": True, "name": name, "rows": nr, "cols": nc,
                "url": "/api/sanlei/download?name=" + name}

    def export_path(self, name):
        safe = os.path.basename(name)
        p = os.path.join(self.export_dir, safe)
        if os.path.isfile(p):
            return p
        return None