# -*- coding: utf-8 -*-
"""住建部「全国工程质量安全监管信息平台公共服务门户」查询客户端。

功能：
  * 自动处理站点 521 JS 挑战（jsl.py），维护会话 Cookie；
  * 按身份证号查询「安全生产管理人员考核合格证书信息」列表（接口返回的姓名/企业/证书编号等为私有字体密文，自动解密）；
  * 对状态为「有效」的证书记录再取详情接口，合并出最详尽的字段（性别、职务、初次领证日期、发证日期、有效期起止等）；
  * 全局节流 + 429 限流退避重试 + 失败重试，线程安全，可由 GUI 线程池并发调用。

站点关键地址集中在下方常量中，如平台改版只需改这里。
"""

import json
import os
import random
import re
import sys
import threading
import time
from urllib.parse import quote

import requests

from .font_decoder import FontDecoder, FontUnavailableError, SiteBlockedError, parse_woff
from .jsl import solve_challenge

BASE = "https://zlaq.mohurd.gov.cn"
PAGE_PATH = "/fwmh/bjxcjgl/fwmh/pages/construction_safety/qyaqscglry/qyaqscglry"
PAGE_URL = BASE + PAGE_PATH

# 列表接口（页面 qyaqscglry.js 实际调用的地址，返回密文）
LIST_API_PATH = "/fwmh/OTMxdqcg/OTMcspriseojlk/OTMylziBkoeZtjbhzhdmaLxuyNjBs"
# 列表接口的明文别名（密文解密失败时用于兜底补全）
LIST_PLAIN_PATH = "/fwmh/rest/sgaqrest/getQyaqscglryInfo"
# 详情接口（页面 qyaqscglrydetail.js 实际调用的地址，返回密文）
DETAIL_API_PATH = "/fwmh/OTMkxsnd/OTMzrpcryrhm/OTMqrsaLgkiroftbiRfzsDrvwtz"
# 私有字体
FONT_URL = BASE + "/fwmh/zhibei/ttf/%s.woff"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 本地字体库目录：程序目录（打包后为 exe 所在目录）下的「字体缓存」文件夹。
# 下载成功的字体（{字体ID}.woff）会保存到这里；之后遇到同一字体 ID 直接解析本地文件，不再请求网络。
PKG_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(PKG_DIR)
FONT_CACHE_DIR = os.path.join(APP_DIR, "字体缓存")

# 列表接口中为密文的字段
LIST_ENC_FIELDS = ("xm", "aqsckhhgzsbh", "szqymc", "khjg", "aqscglrylx", "szqytyshxydm")
# 详情接口中为密文的字段
DETAIL_ENC_FIELDS = ("xm", "aqsckhhgzsbh", "szqymc", "khjg", "aqscglrylx", "zw", "szqytyshxydm")
# 明文别名接口里可覆盖的字段
PLAIN_FALLBACK_FIELDS = LIST_ENC_FIELDS + ("sfzjhmcz",)

TEXT_STATUS_OK = "有效"


def mask_id(s):
    """身份证号脱敏：保留前 6 后 4。"""
    s = str(s or "")
    if len(s) >= 10:
        return s[:6] + "*" * (len(s) - 10) + s[-4:]
    if len(s) >= 4:
        return s[:1] + "***" + s[-1:]
    return s


def mask_name(s):
    """姓名脱敏：只保留首字。"""
    s = str(s or "")
    if not s:
        return ""
    return s[0] + "*" * max(1, len(s) - 1)


def is_block_page(resp):
    """判断响应是否为站点防火墙拦截页（如 ATD_FORBIDDEN / ERROR: ACCESS DENIED）。"""
    try:
        head = resp.content[:4096] if resp.content else b""
    except Exception:
        return False
    return (b"ATD_FORBIDDEN" in head) or (b"ERROR: ACCESS DENIED" in head)


def make_block_error(resp):
    """把拦截页响应转成 SiteBlockedError，并尽量带上 ATD_FORBIDDEN/<IP>/<编号> 详情。"""
    detail = ""
    try:
        text = resp.content[:4096].decode("utf-8", "ignore")
        m = re.search(r"(ATD_FORBIDDEN[^<\s\"'&]*)", text)
        if m:
            detail = m.group(1)
    except Exception:
        pass
    return SiteBlockedError(
        "站点防火墙拦截（%s，HTTP %s）：当前出口 IP 访问被拒绝，已停止任务以免加重封禁；请等待解封或更换网络/IP 后再试"
        % (detail or "ACCESS DENIED", resp.status_code))


class SiteClient:
    def __init__(self, log=None, min_interval=0.6, timeout=30, max_retries=4):
        self.log = log or (lambda m: None)
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.s = requests.Session()
        try:
            adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16)
            self.s.mount("https://", adapter)
            self.s.mount("http://", adapter)
        except Exception:
            pass
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": PAGE_URL,
            "Origin": BASE,
        })
        self._auth_lock = threading.Lock()
        self._tls = threading.local()  # 每线程独立的节流计时：多线程并发时互不阻塞
        self._font_lock = threading.Lock()
        self._font_write_lock = threading.Lock()
        self._font_local_ids = set()   # 本次任务中命中本地字体库的字体 ID
        self._font_net_ids = set()     # 本次任务中联网下载并入库的字体 ID
        self._ready = False
        self.font_cache_dir = FONT_CACHE_DIR
        self.fonts = FontDecoder(self._download_font, self.log)

    # ------------------------------------------------------------------ 基础
    def _throttle(self):
        """按线程节流：同一线程两次请求之间至少间隔 min_interval 秒，
        不同线程互不等待，因此并发 N 路时吞吐约等于 N / min_interval。"""
        last = getattr(self._tls, "last_req", 0.0)
        wait = self.min_interval - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        self._tls.last_req = time.time()

    @staticmethod
    def _is_challenge(resp):
        if resp.status_code == 521:
            return True
        if resp.status_code == 200:
            head = resp.text[:3000] if resp.text else ""
            return "window.onload=setTimeout" in head
        return False

    def warmup(self):
        """访问目标页面，遇到 521 JS 挑战则求解并写入 Cookie，建立可用会话。"""
        with self._auth_lock:
            self.log("[会话] 正在访问目标页面，获取站点访问凭证…")
            r = None
            for attempt in range(1, 6):
                try:
                    if r is None:
                        r = self.s.get(PAGE_URL, timeout=self.timeout)
                    if is_block_page(r):
                        raise make_block_error(r)
                    if not self._is_challenge(r):
                        break
                    self.log("[会话] 触发站点 JS 挑战（HTTP %s，%d 字节），正在解析并求解（第 %d 次）…"
                             % (r.status_code, len(r.content), attempt))
                    cookie = solve_challenge(r.text, self.log)
                    if not cookie or "=" not in cookie:
                        raise RuntimeError("未能从挑战脚本中解出访问 Cookie")
                    name, value = cookie.split("=", 1)
                    self.s.cookies.set(name.strip(), value.strip(), domain=".mohurd.gov.cn", path="/")
                    self.log("[会话] 挑战求解成功，已写入 Cookie：%s=%s…" % (name.strip(), value.strip()[:16]))
                    self._throttle()
                    r = self.s.get(PAGE_URL, timeout=self.timeout)
                except requests.RequestException as e:
                    self.log("[会话] 访问目标页面网络异常：%s（第 %d 次）" % (e, attempt))
                    time.sleep(2 * attempt)
                    r = None
            if r is None or self._is_challenge(r) or r.status_code != 200:
                code = r.status_code if r is not None else "无响应"
                raise RuntimeError("目标页面访问失败（HTTP %s），无法建立会话" % code)
            self._ready = True
            self.log("[会话] 目标页面访问成功（HTTP 200），会话就绪")
            try:
                local_n = sum(1 for fn in os.listdir(self.font_cache_dir)
                              if fn.lower().endswith(".woff") and os.path.isfile(os.path.join(self.font_cache_dir, fn)))
            except Exception:
                local_n = 0
            self.log("[字体] 本地字体库：%s（已有 %d 个字体；命中本地字体时直接解密，不再请求网络）"
                     % (self.font_cache_dir, local_n))

    def _post(self, path, params, timeout=60):
        """带节流、重试、限流退避的 JSON POST（表单 params=JSON）。"""
        url = BASE + path
        body = "params=" + quote(json.dumps(params, ensure_ascii=False), safe="")
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        last_err = "请求失败"
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                r = self.s.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
            except requests.RequestException as e:
                last_err = "网络异常：%s" % e
                self.log("[网络] 请求异常（第 %d/%d 次）：%s" % (attempt, self.max_retries, e))
                time.sleep(1.5 * attempt)
                continue

            if is_block_page(r):
                # 站点防火墙按 IP 拦截：重试只会继续撞墙，直接抛出，由界面立即停止整个任务
                raise make_block_error(r)

            if self._is_challenge(r):
                self.log("[会话] 接口返回挑战页面，正在重新获取访问凭证…")
                try:
                    self._ready = False
                    self.warmup()
                except SiteBlockedError:
                    raise
                except Exception as e:
                    last_err = str(e)
                    self.log("[会话] 重建会话失败：%s" % e)
                continue

            if r.status_code == 429:
                last_err = "服务器限流(HTTP 429)"
                wait = 3 * attempt + random.uniform(0.2, 1.0)
                self.log("[限流] 接口返回 429（请求过于频繁），%.1f 秒后重试（第 %d/%d 次）"
                         % (wait, attempt, self.max_retries))
                time.sleep(wait)
                continue

            if r.status_code in (403, 500, 502, 503, 504):
                last_err = "HTTP %d" % r.status_code
                self.log("[重试] 接口返回 HTTP %d，%d 秒后重试（第 %d/%d 次）"
                         % (r.status_code, 2 * attempt, attempt, self.max_retries))
                time.sleep(2 * attempt)
                continue

            if r.status_code != 200:
                raise RuntimeError("接口返回异常状态 HTTP %d" % r.status_code)

            try:
                return r.json()
            except ValueError:
                last_err = "返回内容不是合法 JSON"
                self.log("[重试] 返回内容不是合法 JSON（长度 %d），重试（第 %d/%d 次）"
                         % (len(r.content), attempt, self.max_retries))
                time.sleep(1.5)
                continue
        raise RuntimeError(last_err)

    # ------------------------------------------------------------------ 字体
    def _font_cache_path(self, font_id):
        return os.path.join(self.font_cache_dir, "%s.woff" % font_id)

    def _read_local_font(self, font_id):
        """读取本地字体库中的 {font_id}.woff；不存在返回 None，存在但损坏也返回 None（转走网络重下）。"""
        path = self._font_cache_path(font_id)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "rb") as f:
                data = f.read()
            if len(data) < 44:
                raise ValueError("文件过小（%d 字节）" % len(data))
            mp = parse_woff(data)
            if not mp:
                raise ValueError("未解析到字符映射")
            return mp
        except Exception as e:
            self.log("[字体] 本地字体 %s 无法使用（%s），改为联网重新下载" % (font_id, e))
            return None

    def _save_local_font(self, font_id, data):
        """把下载成功的字体原样保存到本地字体库（先写临时文件再替换，避免半截文件）。"""
        try:
            with self._font_write_lock:
                os.makedirs(self.font_cache_dir, exist_ok=True)
                path = self._font_cache_path(font_id)
                tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
            self.log("[字体] 字体 %s 已下载并保存到本地字体库：%s" % (font_id, path))
        except Exception as e:
            self.log("[字体] 字体 %s 保存本地失败（不影响本次解密）：%s" % (font_id, e))

    def _download_font(self, font_id):
        """获取字体映射：本地字体库优先（不请求网络）；本地没有时才联网下载并落盘。

        站点返回 403/404 视为该字体在本会话内永久取不到，抛 FontUnavailableError，
        FontDecoder 会记住它，后续字段不再重复请求网络。
        """
        if not re.match(r"^\d+$", str(font_id)):
            raise ValueError("非法字体 ID：%r" % font_id)

        # 1) 本地字体库命中：直接解析本地 woff，不请求网络
        local_map = self._read_local_font(font_id)
        if local_map:
            with self._font_lock:
                self._font_local_ids.add(str(font_id))
            self.log("[字体] 使用本地字体 %s（%d 个字符映射，未请求网络）" % (font_id, len(local_map)))
            return local_map

        # 2) 本地没有：联网下载一次，成功后保存到本地字体库
        url = FONT_URL % font_id
        last_err = "字体下载失败"
        for attempt in range(1, 4):
            self._throttle()
            try:
                r = self.s.get(url, headers={"Accept": "*/*", "Referer": PAGE_URL}, timeout=self.timeout)
            except requests.RequestException as e:
                last_err = str(e)
                time.sleep(1.0 * attempt)
                continue
            if is_block_page(r):
                raise make_block_error(r)
            if self._is_challenge(r):
                try:
                    self._ready = False
                    self.warmup()
                except SiteBlockedError:
                    raise
                except Exception as e:
                    last_err = str(e)
                continue
            if r.status_code == 404:
                raise FontUnavailableError("字体 %s 不存在（HTTP 404）" % font_id)
            if r.status_code == 403:
                raise FontUnavailableError("字体 %s 被站点拒绝（HTTP 403），站点未提供该字体文件或已过期" % font_id)
            if r.status_code != 200:
                last_err = "HTTP %d" % r.status_code
                time.sleep(1.0 * attempt)
                continue
            try:
                mp = parse_woff(r.content)
            except Exception as e:
                last_err = "字体解析失败：%s" % e
                break
            if not mp:
                last_err = "字体 %s 解析结果为空" % font_id
                break
            self._save_local_font(font_id, r.content)
            with self._font_lock:
                self._font_net_ids.add(str(font_id))
            return mp
        raise RuntimeError(last_err)

    def font_usage_summary(self):
        """返回 (本地命中字体ID列表, 联网下载并入库字体ID列表, 遗漏字体{ID: 原因})。"""
        with self._font_lock:
            local_ids = sorted(self._font_local_ids)
            net_ids = sorted(self._font_net_ids)
        missing = self.fonts.unavailable_ids()
        return local_ids, net_ids, missing

    # ------------------------------------------------------------------ 解密
    def _decode_fields(self, rec, keys, prefix=""):
        """就地解密 rec 中的密文字段，返回是否所有字段都完全解密。"""
        all_full = True
        for k in keys:
            val = rec.get(k)
            if isinstance(val, str) and "otltag" in val:
                real, partial = self.fonts.decode(val)
                rec[k] = real
                if partial:
                    all_full = False
                    self.log("%s[解密] 字段 %s 存在无法映射的字符（原文保留，稍后尝试明文接口补全）" % (prefix, k))
        return all_full

    # ------------------------------------------------------------------ 业务
    def query_person(self, id_number, log_prefix=""):
        """按身份证号查询一人。

        返回 dict:
          records_total: 该身份证在平台上的记录总数（含非有效）
          valid_records: 状态为「有效」的证书记录列表（已合并详情字段、已解密）
          other_status:   非有效记录的状态统计 {状态: 数量}
          partial:        是否有字段未能完全解密
        """
        p = log_prefix
        self._throttle()
        list_params = {
            "pageIndex": "0",
            "pageSize": "50",
            "search": id_number,
            "totalSearch": "{}",
            "searchtype": "fwmh",
        }
        data = self._post(LIST_API_PATH, list_params)
        custom = (data or {}).get("custom") or {}
        rows = custom.get("custom") or []
        if not isinstance(rows, list):
            rows = []

        # 只保留身份证号匹配本条的记录（接口按 search 精确查询，返回的身份证为掩码形式）
        want_mask = id_number[:3] + "*" * max(0, len(id_number) - 5) + id_number[-2:]
        matched = [r for r in rows if str(r.get("sfzjhm", "")).strip() == want_mask]
        if rows and not matched:
            self.log("%s[提示] 返回 %d 条记录但身份证掩码与查询值不一致（掩码=%s），按接口返回处理"
                     % (p, len(rows), rows[0].get("sfzjhm", "")))
            matched = rows

        partial_any = False
        for rec in matched:
            if not self._decode_fields(rec, LIST_ENC_FIELDS, p):
                partial_any = True

        # 若解密不完整，用同一接口的明文别名兜底补全
        if partial_any and matched:
            self.log("%s[解密] 部分字符未能通过字体还原，尝试用明文接口补全…" % p)
            try:
                pd = self._post(LIST_PLAIN_PATH, list_params)
                prows = ((pd or {}).get("custom") or {}).get("custom") or []
                pmap = {str(r.get("rowguid")): r for r in prows if isinstance(r, dict)}
                filled = 0
                for rec in matched:
                    pr = pmap.get(str(rec.get("rowguid")))
                    if not pr:
                        continue
                    for k in PLAIN_FALLBACK_FIELDS:
                        v = pr.get(k)
                        if isinstance(v, str) and v and "otltag" not in v:
                            rec[k] = v
                            filled += 1
                if filled:
                    self.log("%s[解密] 明文接口补全成功（补全 %d 个字段值）" % (p, filled))
            except SiteBlockedError:
                raise
            except Exception as e:
                self.log("%s[解密] 明文接口补全失败：%s" % (p, e))

        valid_recs = [r for r in matched if str(r.get("zszt", "")).strip() == TEXT_STATUS_OK]
        other = {}
        for r in matched:
            st = str(r.get("zszt", "")).strip() or "未知"
            if st != TEXT_STATUS_OK:
                other[st] = other.get(st, 0) + 1
        other_str = "、".join("%s×%d" % (k, v) for k, v in other.items()) if other else "无"
        self.log("%s列表接口返回 %d 条记录：有效 %d 条，其他状态 %d 条（%s）"
                 % (p, len(matched), len(valid_recs), sum(other.values()), other_str))

        out_records = []
        for idx, rec in enumerate(valid_recs, 1):
            guid = str(rec.get("rowguid", ""))
            merged = dict(rec)
            try:
                detail = self._fetch_detail(guid, p)
                if detail:
                    merged.update(detail)
                    self.log("%s详情[%d/%d] 已获取：性别=%s 职务=%s 人员类型=%s 证书编号=%s 企业=%s 发证机关=%s 初次领证=%s 发证日期=%s 有效期=%s~%s"
                             % (p, idx, len(valid_recs),
                                merged.get("xb", ""), merged.get("zw", ""), merged.get("aqscglrylx", ""),
                                merged.get("aqsckhhgzsbh", ""), merged.get("szqymc", ""), merged.get("khjg", ""),
                                merged.get("issueddate", ""), merged.get("fzrq", ""),
                                merged.get("yxqksrq", ""), merged.get("yxqjsrq", "")))
                else:
                    self.log("%s[警告] 详情接口[%d/%d] 返回为空，使用列表字段输出" % (p, idx, len(valid_recs)))
            except SiteBlockedError:
                raise
            except Exception as e:
                self.log("%s[警告] 详情接口[%d/%d] 获取失败：%s，使用列表字段输出" % (p, idx, len(valid_recs), e))
            out_records.append(merged)

        return {
            "records_total": len(matched),
            "valid_records": out_records,
            "other_status": other,
            "partial": partial_any,
        }

    def _fetch_detail(self, rowguid, prefix=""):
        params = {"rowguid": rowguid, "mhwztype": "fwmh"}
        data = self._post(DETAIL_API_PATH, params)
        arr = ((data or {}).get("custom") or {}).get("qyaqscglry") or []
        if not arr:
            return {}
        rec = dict(arr[0])
        self._decode_fields(rec, DETAIL_ENC_FIELDS, prefix)
        return rec