# -*- coding: utf-8 -*-
"""住建部平台私有字体解密（运行时解析 woff 字体，无第三方依赖）。

原理（与站点脚本 jsonfont.js / 用户脚本 v2.1.0 一致）：
  1) 平台返回的文字是“加密码点”，形如  #<零宽字符前缀>otltag<密文>；
  2) 零宽字符前缀按 ZERO_WIDTH_CHARS 的顺序映射成 0-9，拼出字体 ID（如 6336335937）；
  3) 字体文件位于 /fwmh/zhibei/ttf/{字体ID}.woff；
  4) 解析字体的 cmap（码点 -> 字形ID）与 post（字形ID -> 字形名，格式 uniXXXX / 标准英文名），
     即可得到 “加密码点 -> 真实汉字/字母/数字” 的映射；
  5) 用映射逐字还原密文；ASCII、空白、全角括号原样保留。

若个别字符无法映射（partial=True），调用方可回退到站点的明文接口补全。
"""

import re
import struct
import threading
import zlib

# 站点 jsonfont.js 中的零宽字符顺序（下标即数字 0-9）
ZERO_WIDTH_CHARS = [
    "\u200B", "\u200C", "\u200D", "\u2060", "\uFEFF",
    "\u202A", "\u180E", "\u202C", "\u202D", "\u2063",
]
ZW_DIGIT = {c: str(i) for i, c in enumerate(ZERO_WIDTH_CHARS)}

# 需要清理的零宽/格式控制字符
ZW_STRIP_RE = re.compile(
    "[\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2061\u2062\u2063\u2064\ufeff\u180e]"
)

# #<前缀>otltag
TAG_RE = re.compile(r"#([^#]*?)otltag")

# TrueType post 标准字形名（索引 < 258 时使用，与 fontTools standardGlyphOrder 前 98 项一致）
STD_NAMES = [
    ".notdef", ".null", "nonmarkingreturn", "space", "exclam", "quotedbl",
    "numbersign", "dollar", "percent", "ampersand", "quotesingle", "parenleft",
    "parenright", "asterisk", "plus", "comma", "hyphen", "period", "slash",
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "colon", "semicolon", "less", "equal", "greater", "question", "at",
    "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O",
    "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z", "bracketleft",
    "backslash", "bracketright", "asciicircum", "underscore", "grave",
    "a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l", "m", "n", "o",
    "p", "q", "r", "s", "t", "u", "v", "w", "x", "y", "z", "braceleft", "bar",
    "braceright", "asciitilde",
]

DIGIT_MAP = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
PUNCT_MAP = {
    "parenleft": "（", "parenright": "）", "bracketleft": "（", "bracketright": "）",
    "backslash": "\\", "slash": "/", "colon": ":", "semicolon": ";", "hyphen": "-",
    "period": ".", "comma": ",", "at": "@", "numbersign": "#", "percent": "%",
    "ampersand": "&", "asterisk": "*", "plus": "+", "equal": "=", "question": "?",
    "exclam": "!", "quotedbl": '"', "quotesingle": "'", "underscore": "_",
    "asciicircum": "^", "grave": "`", "braceleft": "{", "braceright": "}",
    "bar": "|", "asciitilde": "~", "less": "<", "greater": ">",
}


def _decode_glyph_name(name):
    """把 post 表字形名还原成字符；无法识别返回 None。"""
    if name is None:
        return None
    if name.startswith("uni") and len(name) >= 7:
        try:
            return chr(int(name[3:7], 16))
        except ValueError:
            return None
    if name in DIGIT_MAP:
        return DIGIT_MAP[name]
    if name in PUNCT_MAP:
        return PUNCT_MAP[name]
    if len(name) == 1 and 0x20 <= ord(name) <= 0x7E:
        return name
    return None


def _read_tables(data):
    """解析 WOFF 表目录，返回 {tag: 解压后的表字节}。"""
    if len(data) < 44 or data[:4] not in (b"wOFF", b"wOF2"):
        raise ValueError("不是有效的 WOFF 字体文件")
    if data[:4] == b"wOF2":
        raise ValueError("暂不支持 WOFF2 字体")
    num_tables = struct.unpack(">H", data[12:14])[0]
    tables = {}
    for i in range(num_tables):
        o = 44 + i * 20
        if o + 20 > len(data):
            break
        tag = data[o:o + 4].decode("latin1")
        off, comp_len, orig_len, _ck = struct.unpack(">IIII", data[o + 4:o + 20])
        if off + comp_len > len(data):
            continue
        raw = data[off:off + comp_len]
        if comp_len < orig_len:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                try:
                    raw = zlib.decompress(raw, -15)
                except zlib.error:
                    continue
        tables[tag] = raw
    return tables


def _parse_cmap(cmap):
    """解析 cmap 表，返回 {码点: 字形ID}。"""
    gid = {}
    if len(cmap) < 4:
        return gid
    n = struct.unpack(">H", cmap[2:4])[0]
    sub_off = None
    for i in range(n):
        ro = 4 + i * 8
        if ro + 8 > len(cmap):
            break
        pid, _eid, off = struct.unpack(">HHI", cmap[ro:ro + 8])
        if pid == 3:  # Windows Unicode
            sub_off = off
            break
    if sub_off is None and n:
        sub_off = struct.unpack(">I", cmap[8:12])[0]
    if sub_off is None or sub_off + 2 > len(cmap):
        return gid
    fmt = struct.unpack(">H", cmap[sub_off:sub_off + 2])[0]
    if fmt == 4:
        seg_x2 = struct.unpack(">H", cmap[sub_off + 6:sub_off + 8])[0]
        seg = seg_x2 // 2
        end_o = sub_off + 14
        start_o = end_o + seg_x2 + 2
        delta_o = start_o + seg_x2
        ro_o = delta_o + seg_x2
        for s in range(seg):
            try:
                end = struct.unpack(">H", cmap[end_o + s * 2:end_o + s * 2 + 2])[0]
                start = struct.unpack(">H", cmap[start_o + s * 2:start_o + s * 2 + 2])[0]
                delta = struct.unpack(">h", cmap[delta_o + s * 2:delta_o + s * 2 + 2])[0]
                ro = struct.unpack(">H", cmap[ro_o + s * 2:ro_o + s * 2 + 2])[0]
            except struct.error:
                break
            if start == 0xFFFF and end == 0xFFFF:
                continue
            for cp in range(start, end + 1):
                if ro == 0:
                    g = (cp + delta) & 0xFFFF
                else:
                    addr = ro_o + s * 2 + ro + 2 * (cp - start)
                    if addr + 2 > len(cmap):
                        continue
                    g = (struct.unpack(">H", cmap[addr:addr + 2])[0] + delta) & 0xFFFF
                if g:
                    gid[cp] = g
    elif fmt == 12:
        ng = struct.unpack(">I", cmap[sub_off + 12:sub_off + 16])[0]
        for g in range(ng):
            go = sub_off + 16 + g * 12
            if go + 12 > len(cmap):
                break
            gs, ge, gidx = struct.unpack(">III", cmap[go:go + 12])
            for cp in range(gs, ge + 1):
                gid[cp] = gidx + (cp - gs)
    return gid


def _parse_post(post):
    """解析 post 表（格式 2.0），返回字形名列表；格式 3.0 返回空列表。"""
    if len(post) < 34:
        return []
    pfmt = struct.unpack(">H", post[:2])[0]
    if pfmt != 2:
        return []
    num_g = struct.unpack(">H", post[32:34])[0]
    if 34 + num_g * 2 > len(post):
        return []
    idx = struct.unpack(">%dH" % num_g, post[34:34 + num_g * 2])
    names = []
    pos = 34 + num_g * 2
    for ix in idx:
        if ix < 258:
            names.append(STD_NAMES[ix] if ix < len(STD_NAMES) else None)
        else:
            if pos >= len(post):
                names.append(None)
                continue
            ln = post[pos]
            names.append(post[pos + 1:pos + 1 + ln].decode("latin1", "ignore"))
            pos += 1 + ln
    return names


def parse_woff(data):
    """输入 woff 字节，返回 {加密码点: 真实字符} 映射。"""
    tables = _read_tables(data)
    if "cmap" not in tables or "post" not in tables:
        raise ValueError("字体缺少 cmap/post 表")
    gid = _parse_cmap(tables["cmap"])
    names = _parse_post(tables["post"])
    mapping = {}
    for cp, g in gid.items():
        if 0 <= g < len(names):
            real = _decode_glyph_name(names[g])
            if real is not None:
                mapping[cp] = real
    return mapping


def _is_plain_safe(cp):
    return (
        cp in (0x20, 0x09, 0x0A, 0x0D, 0x3000, 0xFF08, 0xFF09)
        or 0x21 <= cp <= 0x7E
    )


class FontUnavailableError(RuntimeError):
    """字体在本会话内确认无法获取（如站点返回 403/404），无需再次请求网络。"""


class SiteBlockedError(RuntimeError):
    """站点防火墙拦截页（如 ATD_FORBIDDEN）：必须立即停止任务，不能再重试。"""


class FontDecoder:
    """字体映射缓存 + 密文解密器。"""

    def __init__(self, loader, log=None):
        """loader: callable(font_id) -> {cp: char}，负责下载并解析字体。"""
        self._loader = loader
        self._log = log or (lambda m: None)
        self._cache = {}
        self._unavailable = {}   # 本会话内永久取不到的字体：font_id -> 原因
        self._fail_logged = set()  # 失败日志只打一次，避免同一字体反复刷屏
        self._lock = threading.Lock()

    def get_map(self, font_id):
        with self._lock:
            if font_id in self._cache:
                return self._cache[font_id]
            if font_id in self._unavailable:
                raise FontUnavailableError(self._unavailable[font_id])
        try:
            mp = self._loader(font_id)
        except FontUnavailableError as e:
            with self._lock:
                self._unavailable[font_id] = str(e)
            raise
        with self._lock:
            self._cache[font_id] = mp
        self._log("[字体] 已加载私有字体 %s：成功解析 %d 个字符映射" % (font_id, len(mp)))
        return mp

    def decode(self, value):
        """解密一段可能带 #...otltag 前缀的文本，返回 (明文, partial)。"""
        if not isinstance(value, str) or "otltag" not in value:
            return value, False
        matches = list(TAG_RE.finditer(value))
        if not matches:
            return ZW_STRIP_RE.sub("", value), False
        out = []
        partial = False
        pos = 0
        for i, m in enumerate(matches):
            if m.start() > pos:
                out.append(value[pos:m.start()])
            body_end = matches[i + 1].start() if i + 1 < len(matches) else len(value)
            body = ZW_STRIP_RE.sub("", value[m.end():body_end])
            prefix = m.group(1)
            pos = body_end
            font_id = "".join(ZW_DIGIT[c] for c in prefix if c in ZW_DIGIT)
            if not font_id:
                out.append(body)
                continue
            try:
                mp = self.get_map(font_id)
            except SiteBlockedError:
                # 防火墙拦截不能当作普通字体失败吞掉，必须向上抛出让任务立即停止
                raise
            except Exception as e:  # 字体取不到（本地无缓存且联网失败）：保留原文并标记未完全解密
                with self._lock:
                    first = font_id not in self._fail_logged
                    self._fail_logged.add(font_id)
                if first:
                    self._log("[字体] 字体 %s 加载失败：%s（该字体本次会话不再重复请求，相关字段保留原文）" % (font_id, e))
                out.append(body)
                partial = True
                continue
            if not mp:
                out.append(body)
                partial = True
                continue
            for ch in body:
                cp = ord(ch)
                if cp in mp:
                    out.append(mp[cp])
                elif _is_plain_safe(cp):
                    out.append(ch)
                else:
                    out.append(ch)
                    partial = True
        return "".join(out), partial

    def unavailable_ids(self):
        """返回本次会话中已确认取不到的字体 {font_id: 原因}（用于遗漏字体汇总）。"""
        with self._lock:
            return dict(self._unavailable)


def build_font_id_from_value(value):
    """辅助函数：从密文开头提取字体 ID（测试/日志用）。"""
    if not isinstance(value, str):
        return None
    m = TAG_RE.search(value)
    if not m:
        return None
    fid = "".join(ZW_DIGIT[c] for c in m.group(1) if c in ZW_DIGIT)
    return fid or None