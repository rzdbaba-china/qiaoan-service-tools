# -*- coding: utf-8 -*-
"""
侨安服务工具合集 —— 统一 Web 服务
三个工具合并在一个容器里：
  1) 四库查询服务（默认）：河南四库企业信息抓取
  2) 三类人员证书查询：住建部平台三类人员有效证书批量查询
  3) 个人全量获取：河南政务服务网证照地址获取
每个工具保留独立运行日志（界面实时显示 + /data/logs 按天落盘）。
"""
import os
import sys
import json
import time
import re
import base64
import shutil
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
PORT = int(os.environ.get("PORT") or 8765)
BIND = os.environ.get("BIND") or "0.0.0.0"

for sub in ("uploads/sikui", "uploads/sanlei", "exports/sanlei", "logs", "config",
            "字体缓存", "证照地址清单"):
    os.makedirs(os.path.join(DATA_DIR, sub), exist_ok=True)

# ---- hnzwfw_web 模块在导入时读取这些环境变量 ----
os.environ["OUT_DIR"] = os.path.join(DATA_DIR, "证照地址清单")
os.environ.setdefault("TEMP", "/tmp")
os.environ.setdefault("TMPDIR", "/tmp")
os.environ.setdefault("NO_BROWSER", "1")

LOG_DIR = os.path.join(DATA_DIR, "logs")
CONFIG_DIR = os.path.join(DATA_DIR, "config")


# ---------------------------------------------------------------- 日志存储
class ToolLog:
    def __init__(self, tool, chinese):
        self.tool = tool
        self.chinese = chinese
        self.lines = []
        self.lock = threading.Lock()

    def _file_path(self):
        return os.path.join(LOG_DIR, "%s_%s.log" % (self.tool, time.strftime("%Y-%m-%d")))

    def append_raw(self, line, persist=True):
        line = str(line).rstrip("\r\n")
        with self.lock:
            self.lines.append(line)
            if len(self.lines) > 50000:
                self.lines = self.lines[-30000:]
        if persist:
            try:
                with open(self._file_path(), "a", encoding="utf-8") as f:
                    f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
            except Exception:
                pass

    def log(self, msg):
        self.append_raw("[%s] %s" % (time.strftime("%H:%M:%S"), msg))

    def chunk(self, since):
        with self.lock:
            n = len(self.lines)
            reset = False
            if since > n or since < 0:
                since = 0
                reset = True
            chunk = self.lines[since:]
            return chunk, since + len(chunk), reset

    def today_file(self):
        return self._file_path()


SIKUI_LOG = ToolLog("sikui", "四库查询服务")
SANLEI_LOG = ToolLog("sanlei", "三类人员证书查询")
HN_LOG = ToolLog("hnzwfw", "个人全量获取")

# ---------------------------------------------------------------- 三个服务
from sikui import SikuiService          # noqa: E402
from sanlei_service import SanleiService  # noqa: E402

SIKUI = SikuiService(DATA_DIR, SIKUI_LOG.log)
SANLEI = SanleiService(DATA_DIR, SANLEI_LOG.log)

# ---- 导入 hnzwfw_web，并接管它的日志落盘与参数文件位置 ----
import hnzwfw_web as HW  # noqa: E402


def _hn_params_file():
    return os.path.join(CONFIG_DIR, "hnzwfw_params.json")


HW.params_file = _hn_params_file
_orig_hn_log = HW.log


def _hn_log(msg):
    _orig_hn_log(msg)
    try:
        with HW.LOCK:
            line = HW.S["logs"][-1] if HW.S["logs"] else str(msg)
    except Exception:
        line = str(msg)
    HN_LOG.append_raw(line)


HW.log = _hn_log

try:
    SANLEI.restore_last()
except Exception as e:
    SANLEI_LOG.log("[名单] 启动时恢复上次名单失败：%s" % e)


# ---------------------------------------------------------------- HTTP 工具
def parse_multipart(content_type, body):
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not m:
        raise ValueError("缺少 multipart boundary")
    boundary = b"--" + (m.group(1) or m.group(2)).strip().encode()
    fields, files = {}, {}
    for part in body.split(boundary)[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        htext = head.decode("utf-8", "replace")
        nm = re.search(r'name="([^"]*)"', htext)
        if not nm:
            continue
        name = nm.group(1)
        fm = re.search(r'filename="([^"]*)"', htext)
        if fm:
            files[name] = (fm.group(1), data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---------- 响应辅助
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, b, "application/json; charset=utf-8")

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        return self.rfile.read(n) if n > 0 else b""

    def _json_body(self):
        raw = self._body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _err(self, msg, code=200):
        self._json({"ok": False, "msg": msg}, code)

    def _file(self, path, name, ctype="application/octet-stream"):
        if not path or not os.path.isfile(path):
            self._err("文件不存在", 404)
            return
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, ctype, {
            "Content-Disposition": "attachment; filename=\"file\"; filename*=UTF-8''%s" % quote(name),
            "X-Filename": quote(name),
        })

    # ---------- GET
    def do_GET(self):
        u = urlparse(self.path)
        p, qs = u.path, parse_qs(u.query)
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(BASE_DIR, "index.html"), "rb") as f:
                    b = f.read()
                self._send(200, b, "text/html; charset=utf-8")
            elif p == "/api/health":
                self._json({"ok": True, "name": "侨安服务工具合集",
                            "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            elif p == "/api/sikui/state":
                self._api_sikui_state(qs)
            elif p == "/api/sikui/download":
                if not SIKUI.path:
                    self._err("还没有上传 Excel 文件")
                    return
                ctype = "application/vnd.ms-excel" if SIKUI.path.lower().endswith(".xls") \
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                self._file(SIKUI.path, SIKUI.filename or os.path.basename(SIKUI.path), ctype)
            elif p == "/api/sanlei/state":
                self._api_sanlei_state(qs)
            elif p == "/api/sanlei/download":
                name = (qs.get("name") or [""])[0]
                fp = SANLEI.export_path(name)
                if not fp:
                    self._err("导出文件不存在", 404)
                    return
                self._file(fp, os.path.basename(fp),
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            elif p == "/api/hnzwfw/state":
                self._api_hnzwfw_state(qs)
            elif p == "/api/hnzwfw/qr":
                with HW.LOCK:
                    b = HW.S["qr_png"]
                if not b:
                    self._send(204, b"", "image/png")
                else:
                    self._send(200, b, "image/png")
            elif p == "/api/hnzwfw/params":
                self._json({"ok": True, "params": HW.load_params()})
            elif p == "/api/hnzwfw/dl":
                self._api_hnzwfw_download(qs)
            elif p == "/api/logfile":
                tool = (qs.get("tool") or ["sikui"])[0]
                store = {"sikui": SIKUI_LOG, "sanlei": SANLEI_LOG, "hnzwfw": HN_LOG}.get(tool)
                if not store:
                    self._err("未知工具", 404)
                    return
                fp = store.today_file()
                if os.path.isfile(fp):
                    name = os.path.basename(fp)
                    with open(fp, "rb") as f:
                        data = f.read()
                else:
                    with store.lock:
                        data = ("\n".join(store.lines) + "\n").encode("utf-8")
                    name = "%s_%s.log" % (tool, time.strftime("%Y-%m-%d"))
                self._send(200, data, "text/plain; charset=utf-8", {
                    "Content-Disposition": "attachment; filename=\"log.txt\"; filename*=UTF-8''%s" % quote(name),
                    "X-Filename": quote(name),
                })
            else:
                self._err("not found", 404)
        except Exception as e:
            traceback.print_exc()
            self._err("服务异常：%s" % e, 500)

    # ---------- POST
    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p == "/api/sikui/upload":
                self._sikui_upload()
            elif p == "/api/sikui/load":
                d = self._json_body()
                res = SIKUI.configure(sheet=d.get("sheet"), code_col=d.get("code_col"),
                                      start_row=d.get("start_row"), speed=d.get("speed"),
                                      mode=d.get("mode"), stale_before=d.get("stale_before"))
                self._json(res)
            elif p == "/api/sikui/start":
                d = self._json_body()
                res = SIKUI.start(mode=d.get("mode", "missing"),
                                  stale_before=d.get("stale_before", ""),
                                  speed=d.get("speed", 15))
                self._json(res)
            elif p == "/api/sikui/pause":
                self._json(SIKUI.toggle_pause())
            elif p == "/api/sikui/stop":
                self._json(SIKUI.stop())
            elif p == "/api/sikui/check_missing":
                self._json(SIKUI.check_missing())
            elif p == "/api/sikui/refetch":
                d = self._json_body()
                res = SIKUI.refetch(d.get("codes") or [], speed=d.get("speed"))
                self._json(res)
            elif p == "/api/sikui/write":
                self._json(SIKUI.write_back())
            elif p == "/api/sanlei/upload":
                self._sanlei_upload()
            elif p == "/api/sanlei/config":
                d = self._json_body()
                res = SANLEI.update_config(d)
                self._json(res)
            elif p == "/api/sanlei/start":
                res = SANLEI.start()
                self._json(res)
            elif p == "/api/sanlei/stop":
                self._json(SANLEI.stop())
            elif p == "/api/sanlei/export":
                self._json(SANLEI.export_excel())
            elif p == "/api/hnzwfw/start":
                self._hnzwfw_start()
            elif p == "/api/hnzwfw/logout":
                threading.Thread(target=HW.clear_login_state, daemon=True).start()
                self._json({"ok": True})
            elif p == "/api/hnzwfw/params":
                self._hnzwfw_save_params()
            elif p == "/api/hnzwfw/all":
                if HW.S.get("running"):
                    self._json({"ok": False, "msg": "当前任务还没结束"})
                elif not HW.S.get("sess") or not HW.S.get("all"):
                    self._json({"ok": False, "msg": "请先登录获取一次，再补取"})
                else:
                    threading.Thread(target=HW.fetch_all_rest, daemon=True).start()
                    self._json({"ok": True})
            elif p == "/api/hnzwfw/cancel":
                HW.CANCEL.set()
                self._json({"ok": True})
            else:
                self._err("not found", 404)
        except Exception as e:
            traceback.print_exc()
            self._err("服务异常：%s" % e, 500)

    # ---------- 上传
    def _sikui_upload(self):
        fields, files = parse_multipart(self.headers.get("Content-Type", ""), self._body())
        item = files.get("file")
        if not item:
            self._err("请选择要上传的 Excel 文件")
            return
        filename, content = item
        res = SIKUI.upload(filename, content)
        if not res.get("ok"):
            self._json(res)
            return
        self._json(res)

    def _sanlei_upload(self):
        fields, files = parse_multipart(self.headers.get("Content-Type", ""), self._body())
        item = files.get("file")
        if not item:
            self._err("请选择要上传的名单文件")
            return
        filename, content = item
        res = SANLEI.upload(filename, content)
        if not res.get("ok"):
            self._json(res)
            return
        self._json(res)

    # ---------- 状态 + 日志
    def _with_log(self, tool, since, payload):
        store = {"sikui": SIKUI_LOG, "sanlei": SANLEI_LOG, "hnzwfw": HN_LOG}[tool]
        if tool == "hnzwfw":
            return payload
        chunk, new_since, reset = store.chunk(since)
        payload["logs"] = chunk
        payload["since"] = new_since
        payload["reset"] = reset
        return payload

    def _api_sikui_state(self, qs):
        since = int((qs.get("since") or ["0"])[0] or 0)
        v = (qs.get("v") or [""])[0]
        # 版本一致时 snapshot 内部不再复制/返回 rows，避免 800+ 行每次轮询都全量序列化
        data = SIKUI.snapshot(known_version=v or None)
        self._json(self._with_log("sikui", since, data))

    def _api_sanlei_state(self, qs):
        since = int((qs.get("since") or ["0"])[0] or 0)
        v = (qs.get("v") or [""])[0]
        data = SANLEI.snapshot()
        if v and str(data["version"]) == v:
            data["rows"] = None
        self._json(self._with_log("sanlei", since, data))

    def _api_hnzwfw_state(self, qs):
        since = int((qs.get("since") or ["0"])[0] or 0)
        with HW.LOCK:
            logs_all = list(HW.S["logs"])
            n = len(logs_all)
            reset = False
            if since > n or since < 0:
                since = 0
                reset = True
            chunk = logs_all[since:]
            data = {
                "running": HW.S["running"], "done": HW.S["done"], "ok": HW.S["ok"],
                "msg": HW.S["msg"], "status": HW.S["status"], "prog": HW.S["prog"],
                "total": HW.S["total"], "qr_ver": HW.S["qr_ver"],
                "need_face": HW.S["need_face"], "qr_tip": HW.S.get("qr_tip", ""),
                "out": HW.S["out"] or HW.desk_out(), "links": HW.S["links"],
                "logs": chunk, "since": since + len(chunk), "reset": reset,
            }
        self._json(data)

    # ---------- 个人全量获取（委托 hnzwfw_web）
    def _hnzwfw_start(self):
        d = self._json_body()
        if HW.S["running"]:
            self._err("已有任务在跑")
            return
        acc = (d.get("account") or "").strip()
        pwd = d.get("password") or ""
        out = (d.get("out") or "").strip() or HW.desk_out()
        mode = str(d.get("mode") or d.get("kind") or "personal").lower()
        if mode not in ("personal", "corp", "wx", "license"):
            mode = "personal"
        try:
            limit = int(d.get("limit") or 0)
        except Exception:
            limit = 0

        def _num(key, dflt, lo, hi):
            try:
                v = int(d.get(key))
            except Exception:
                v = dflt
            return max(lo, min(hi, v))

        dft = HW.load_params()
        workers = _num("workers", dft["workers"], 0, 32)
        tmo = _num("timeout", dft["timeout"], 5, 120)
        retries = _num("retries", dft["retries"], 1, 6)
        if mode in ("personal", "corp") and (not acc or not pwd):
            self._err("请填写账号和密码")
            return
        with HW.LOCK:
            HW.S.update(running=True, done=False, ok=False, msg="", logs=[], prog=0, total=0,
                        qr_ver=0, qr_png=b"", need_face=False, status="启动中", out=out, links=[],
                        sess=None, cids=[], rows=[], qr_tip="",
                        workers=workers, tmo=tmo, retries=retries)
        HW.CANCEL.clear()
        threading.Thread(target=HW.task,
                         args=(acc, pwd, out, limit, mode, workers, tmo, retries),
                         daemon=True).start()
        self._json({"ok": True})

    def _hnzwfw_save_params(self):
        try:
            d = self._json_body()
        except Exception:
            self._err("参数错误")
            return

        def _g(key, dflt, lo, hi):
            try:
                v = int(d.get(key))
            except Exception:
                v = dflt
            return max(lo, min(hi, v))

        cur = HW.load_params()
        p = {"workers": _g("workers", cur["workers"], 0, 32),
             "timeout": _g("timeout", cur["timeout"], 5, 120),
             "retries": _g("retries", cur["retries"], 1, 6)}
        if HW.save_params(p):
            self._json({"ok": True, "params": p})
        else:
            self._err("写不进参数文件")

    def _api_hnzwfw_download(self, qs):
        """把证照文件取回来直接以附件形式给浏览器下载（同 hnzwfw_web.Hd._download）"""
        try:
            idx = int((qs.get("i") or ["0"])[0]) - 1
        except Exception:
            idx = -1
        sess, cids, rows = HW.S.get("sess"), HW.S.get("cids") or [], HW.S.get("rows") or []
        if not sess or idx < 0 or idx >= len(cids):
            self._err("没有可下载的记录，请先获取一次", 400)
            return
        cid = cids[idx]
        row = rows[idx] if idx < len(rows) else {}
        raw, err = None, ""
        for _ in range(3):
            try:
                j = sess.post(HW.T.W + "/web/certificate/base64File",
                              json={"certificateId": cid}, timeout=90).json()
                arr = j.get("data") or []
                if arr and arr[0].get("base64"):
                    raw = base64.b64decode(arr[0]["base64"])
                    break
                err = "%s %s" % (j.get("code"), str(j.get("message"))[:30])
            except Exception as e:
                err = type(e).__name__
            time.sleep(1.5)
        if not raw:
            msg = "下载失败：" + (err or "无内容")
            if "201" in err or "人脸" in err:
                msg = "下载失败：人脸核验已过期，请重新扫码后再下载"
            self._err(msg, 502)
            return
        ext = ".ofd" if raw[:2] == b"PK" else (".pdf" if raw[:4] == b"%PDF" else ".bin")
        safe = re.sub(r'[\\/:*?"<>|（）()]', "_", str(row.get("证照编号") or "cert"))
        fn = "%02d_%s%s" % (idx + 1, safe[:40], ext)
        self._send(200, raw, "application/octet-stream", {
            "Content-Disposition": "attachment; filename=\"cert%s\"; filename*=UTF-8''%s" % (ext, quote(fn)),
            "X-Filename": quote(fn),
        })


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    srv = Server((BIND, PORT), Handler)
    print("侨安服务工具合集已启动: http://%s:%d/  数据目录: %s" % (BIND, PORT, DATA_DIR), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()