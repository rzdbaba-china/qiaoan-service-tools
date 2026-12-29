# -*- coding: utf-8 -*-
"""加速乐（Jiasule）JS 挑战求解。

站点在触发 WAF 时会返回 521 页面，页面内嵌一段混淆脚本：
  1) 定义整数数组 oo；
  2) 依次做「取反 + 循环移位 + 加减常数」「差分」「加常数 + 循环移位」等变换；
  3) 逐位与参数 UM 异或拼出字符串 po（真正的 JS，用于 document.cookie 写入 https_ydclearance 凭证）。

本模块用正则提取每一步的参数并在 Python 内按相同顺序复现，不执行任何 JS；
若遇到未知脚本变体，则自动回退用本机 node 在沙箱中执行该脚本（无 node 时抛出异常）。
"""

import re
import shutil
import subprocess
import sys

# 步骤 A：取反 + 循环移位 + 加减常数
_RE_A = re.compile(
    r"qo\s*=\s*(\d+)\s*;\s*do\s*\{\s*"
    r"oo\[qo\]\s*=\s*\(\s*-oo\[qo\]\s*\)\s*&\s*0xff\s*;\s*"
    r"oo\[qo\]\s*=\s*\(\s*\(\s*\(\s*\(oo\[qo\]\s*>>\s*(\d+)\)\s*\|\s*"
    r"\(\(\s*oo\[qo\]\s*<<\s*(\d+)\)\s*&\s*0xff\s*\)\s*\)\s*([+-])\s*(\d+)\s*\)\s*&\s*0xff\s*;?\s*"
    r"\}\s*while\s*\(\s*--qo\s*>=\s*(\d+)\s*\)"
)

# 步骤 B：差分
_RE_B = re.compile(
    r"qo\s*=\s*(\d+)\s*;\s*do\s*\{\s*"
    r"oo\[qo\]\s*=\s*\(\s*oo\[qo\]\s*-\s*oo\[qo\s*-\s*1\]\s*\)\s*&\s*0xff\s*;?\s*"
    r"\}\s*while\s*\(\s*--\s*qo\s*>=\s*(\d+)\s*\)"
)

# 步骤 C：加常数 + 循环移位
_RE_C = re.compile(
    r"qo\s*=\s*(\d+)\s*;\s*for\s*\(\s*;\s*;\s*\)\s*\{\s*"
    r"if\s*\(\s*qo\s*>\s*(\d+)\s*\)\s*break\s*;\s*"
    r"oo\[qo\]\s*=\s*\(\s*\(\(\s*\(\s*\(\s*\(\s*\(oo\[qo\]\s*\+\s*(\d+)\)\s*&\s*0xff\)\s*\+\s*(\d+)\)\s*&\s*0xff\)\s*<<\s*(\d+)\)\s*&\s*0xff\)\s*\|\s*"
    r"\(\(\s*\(\s*\(\(\s*\(oo\[qo\]\s*\+\s*(\d+)\)\s*&\s*0xff\)\s*\+\s*(\d+)\)\s*&\s*0xff\)\s*>>\s*(\d+)\)\s*;\s*"
    r"qo\+\+\s*;\s*\}"
)

# 步骤 D：拼接 po 时的取模跳过条件  if (qo % K)
_RE_SKIP = re.compile(r"if\s*\(\s*qo\s*%\s*(\d+)\s*\)")


def _apply_transforms(oo, code):
    ops = []
    for m in _RE_A.finditer(code):
        ops.append((m.start(), "A", m))
    for m in _RE_B.finditer(code):
        ops.append((m.start(), "B", m))
    for m in _RE_C.finditer(code):
        ops.append((m.start(), "C", m))
    if not ops:
        return False
    ops.sort(key=lambda x: x[0])
    n = len(oo)
    for _, kind, m in ops:
        g = m.groups()
        if kind == "A":
            q0, r, l, sign, c, lo = (
                int(g[0]), int(g[1]), int(g[2]), g[3], int(g[4]), int(g[5]),
            )
            for q in range(min(q0, n - 1), lo - 1, -1):
                v = (-oo[q]) & 0xFF
                v = ((v >> r) | ((v << l) & 0xFF)) & 0xFF
                v = (v - c) & 0xFF if sign == "-" else (v + c) & 0xFF
                oo[q] = v
        elif kind == "B":
            q0, lo = int(g[0]), int(g[1])
            for q in range(min(q0, n - 1), lo - 1, -1):
                oo[q] = (oo[q] - oo[q - 1]) & 0xFF
        else:
            q0, end, a, b, l, a2, b2, r = (int(x) for x in g)
            for q in range(q0, min(end, n - 1) + 1):
                v = (((oo[q] + a) & 0xFF) + b) & 0xFF
                oo[q] = ((v << l) & 0xFF) | (v >> r)
    return True


def _solve_by_parse(html, log):
    m_um = re.search(r"setTimeout\s*\(\s*[\"']\s*\w+\s*\(\s*(\d+)\s*\)\s*[\"']", html)
    m_arr = re.search(r"oo\s*=\s*\[([^\]]*)\]", html)
    if not (m_um and m_arr):
        return None
    um = int(m_um.group(1))
    toks = re.findall(r"0[xX][0-9a-fA-F]+|\d+", m_arr.group(1))
    if len(toks) < 10:
        return None
    oo = [int(t, 16) if t.lower().startswith("0x") else int(t) for t in toks]
    code = html[m_arr.end():]
    if not _apply_transforms(oo, code):
        return None
    m_skip = _RE_SKIP.search(code)
    k_skip = int(m_skip.group(1)) if m_skip else 0
    chars = []
    for q in range(1, len(oo) - 1):
        if k_skip and q % k_skip == 0:
            continue
        chars.append(chr((oo[q] ^ um) & 0xFF))
    po = "".join(chars)
    if not po or "cookie" not in po:
        # 解释出的 po 不像结果脚本：视为未知变体
        return None
    log("[会话] JS 挑战本地解析完成（UM=%d，数组 %d 项，还原脚本 %d 字符）" % (um, len(oo), len(po)))
    m_ck = re.search(r"cookie\s*=\s*[\"']([^\"']+)[\"']", po)
    raw = m_ck.group(1) if m_ck else None
    if not raw:
        m_ck2 = re.search(r"([A-Za-z0-9_]+)=([0-9a-fA-F\-]{16,})", po)
        raw = m_ck2.group(0) if m_ck2 else None
    if not raw:
        return None
    return raw.split(";")[0].strip()


_NODE_SCRIPT = r"""
const vm = require('vm');
const html = require('fs').readFileSync(0, 'utf8');
const m = html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
if (!m) { process.exit(2); }
let cookie = null, ctx;
const sandbox = {
  document: {
    set cookie(v) { cookie = String(v); },
    get cookie() { return cookie || ''; },
    location: { reload() {} }
  },
  location: { reload() {}, href: '', replace() {} },
  navigator: { userAgent: 'Mozilla/5.0' },
  setTimeout: (f) => { if (typeof f === 'function') f(); else vm.runInContext(f, ctx); },
  console: console
};
sandbox.window = sandbox;
ctx = vm.createContext(sandbox);
vm.runInContext(m[1], ctx, { timeout: 8000 });
if (!cookie) process.exit(3);
process.stdout.write(String(cookie).split(';')[0].trim());
"""


def _solve_by_node(html):
    node = shutil.which("node")
    if not node:
        return None
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(
            [node, "-e", _NODE_SCRIPT],
            input=html.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            **kw
        )
    except Exception:
        return None
    out = (p.stdout or b"").decode("utf-8", "ignore").strip()
    return out or None


def solve_challenge(html, log=None):
    """输入 521 页面 HTML，返回形如 "https_ydclearance=xxxx" 的 Cookie 字符串；失败返回 None。"""
    if log is None:
        log = lambda m: None
    try:
        c = _solve_by_parse(html, log)
        if c:
            return c
        log("[会话] 挑战脚本属于未知格式，尝试调用本机 Node 执行…")
    except Exception as e:
        log("[会话] 本地解析挑战脚本出错：%s，尝试调用本机 Node 执行…" % e)
    c = _solve_by_node(html)
    if c:
        log("[会话] Node 执行挑战脚本成功")
    return c