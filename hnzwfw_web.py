# -*- coding: utf-8 -*-
"""河南证照获取 · 本地网页版（只取「真实查看/下载地址」，不落盘文件）

启动后打开浏览器页面：输入身份证号 + 密码 -> 需要时扫码 -> 输出每张证照的地址清单

==================== 一眼看懂：文件分工 ====================
    hnzwfw_gui.py        桌面版 Tkinter 界面，只调本文件的函数并读 S，没有自己的业务逻辑
    hnzwfw_web.py        业务主体（本文件）：登录、滑块、扫码/人脸核验、会话克隆、并发取地址
    hnzwfw_client.py     最底层 HTTP：滑块验证码（gen_captcha / solve_gap / check_captcha）、
                         账号密码 RSA 加密、登录接口 login，以及「用登录票据换业务会话」的换票
    hnzwfw_cert_tool.py  业务网接口的薄封装：T.W=站点前缀，T.fetch_list=证照列表等
                         （其中的 face_flow() 是早期命令行版，改人脸逻辑以本文件 do_face 为准）

==================== 主流程 task() 五步 ====================
    ① do_login()         账号+密码登录（或 do_scan_login / do_wx_login 扫码登）
    ② establish_space 换票  登录票据 → 业务系统会话（www.hnzwfw.gov.cn/auth/reviceTicket）
    ③ T.fetch_list()       POST {W}/web/certificate/list 拿证照列表
    ④ fetch_links()        逐本取「真实地址」POST {W}/web/certificate/file {certificateId}
    ⑤ write_files()        结果写进 S 并落盘
    注意：任何一步返回 code=201 都代表「业务接口要求先做人脸核验」，由 task() 统一分流到 do_face()，
          核验通过后重跑同一步（会话已被服务端标记为强认证）。

==================== ★ 扫码 / 人脸核验代码索引（重点看这里） ====================
    本项目全流程一共会出现三种「扫一下」的场景，前两种是登录，第三种才是人脸核验：

    ① do_face()            【人脸核验】证照接口返回 201 时调用 —— 本文档关键函数
                           GET {W}/web/login/getQrCode 取码（返回的 qrCode 是一串内容，不是图片！）
                           → 本地 qrcode 库画成 PNG → 界面弹窗显示
                           → 每 2.5s GET {W}/web/login/checkQrCode，data.code=='0' 即通过
                           → 另起线程每 18 秒重新 getQrCode 刷新码（码有时效）
    ② do_wx_login()        个人微信扫码登录：拉起 Edge（CDP 9223），点「微信登录」，
                           从页面抓官方二维码原图（connect/qrcode），只盯着地址栏变化判断扫没扫，
                           扫完后把浏览器 cookie 取回。不要轮询 getQrCode 去判断扫码状态！
    ③ do_license_login()   电子营业执照扫码登录：同样走浏览器页面 + 抓页面上的码 + cookie 回传。
    ④ _probe_fast()        快速探活：用 getQrCode/checkQrCode 的返回码区分 会话有效/未登录/待核验
                           （0=已登录，403=未登录，201=需要人脸核验）
    ⑤ gui _poll() → _show_qr()  界面每 150ms 读 S，发现 need_face=True 就弹窗显示 S['qr_png']

    ★ 登录成功 ≠ 已过人脸：账号密码/微信/电照登录只说明会话有效，一旦业务接口回 201，
      必须本人手机扫码做人脸核验，服务端签发强认证凭证后接口才放行。

==================== 硬约束（改代码别踩） ====================
    · 人脸核验必须本人手机微信扫、本人在手机上完成；代码里没有任何绕过逻辑。
    · 不要拿 getQrCode 高频轮询（会触发限流/风控）；刷新间隔 18 秒是测出来的安全值。
    · 码的时效由服务端控制，过期就重新取，不要缓存复用旧码。
    · 等待超时 300s；用户点取消（CANCEL Event）要尽快退出循环并复位 need_face=False。
"""
import os, sys, json, time, io, re, csv, html, base64, shutil, threading, webbrowser, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote
import requests
import qrcode

import hnzwfw_client as H
import hnzwfw_cert_tool as T

# 运行目录：源码运行是文件所在目录；PyInstaller 单文件运行时是 exe 所在目录
# （不能用 __file__，单文件模式那指向临时解包目录，退出即删，params.json 和 logs 会丢）
if getattr(sys, 'frozen', False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('PORT') or 8765)
# 服务器 / 容器里跑时监听 0.0.0.0，本机桌面版仍是 127.0.0.1
BIND = os.environ.get('BIND') or '127.0.0.1'

# 全局状态字典 S：业务线程写、界面线程（_poll 每 150ms）读，读写都要在 LOCK 内或整体拷贝。
# 按用途分成三组看：
S = {
    # —— 界面/流程 ——
    'running': False, 'done': False, 'ok': False, 'msg': '',
    'status': '就绪', 'logs': [], 'prog': 0, 'total': 0,   # 进度条: prog / total
    # —— 二维码（界面据此弹窗）——
    'qr_ver': 0,        # 二维码版本号，每换一张 +1；界面靠它判断要不要重绘
    'qr_png': b'',      # 当前二维码 PNG 字节（人脸核验码由 do_face 用 qrcode 库画）
    'need_face': False, # True=现在要用户扫码（微信/电照登录、人脸核验都会置位），False=收起弹窗
    'qr_tip': '',       # 弹窗上的提示文字，用来区分「登录码」还是「人脸核验码」
    # —— 业务数据 ——
    'out': '',          # 输出目录
    'links': [],        # 取到的「真实查看/下载地址」清单
    'sess': None,       # requests.Session：已登录/已换票的业务会话（内含 cookie），201 后需人脸
    'cids': [],         # 证照列表里的 certificateId
    'rows': [],         # 列表原始行（展示用）
}
LOCK = threading.Lock()
CANCEL = threading.Event()
TRACE_FP = None


def trace(kind, data):
    """把每一步的原始返回写进 jsonl，供事后分析"""
    if TRACE_FP is None:
        return
    try:
        rec = {'ts': datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3], 'kind': kind, 'data': data}
        with LOCK:
            TRACE_FP.write(json.dumps(rec, ensure_ascii=False) + '\n')
            TRACE_FP.flush()
    except Exception:
        pass


def log(msg):
    with LOCK:
        S['logs'].append('[%s.%03d] %s' % (
            time.strftime('%H:%M:%S'), int((time.time() % 1) * 1000), msg))


def dbg(msg):
    """细节日志：带 · 前缀，方便和主流程区分；出问题时贴日志就能定位"""
    log('· ' + msg)


def setdef(**kw):
    with LOCK:
        S.update(kw)


def desk_out():
    # 服务器上（无桌面）用 OUT_DIR 指定，默认 /data/证照地址清单
    env = os.environ.get('OUT_DIR')
    if env:
        return env
    d = os.path.join(os.path.expanduser('~'), 'Desktop')
    if not os.path.isdir(d):
        d = os.path.expanduser('~')
    return os.path.join(d, '证照地址清单')


def params_file():
    return os.path.join(HERE, 'params.json')


def load_params():
    """取地址参数（线程/超时/重试）：界面上点「参数」保存的值，存在程序目录 params.json"""
    p = {'workers': 0, 'timeout': 18, 'retries': 3}
    try:
        with open(params_file(), 'r', encoding='utf-8') as f:
            j = json.load(f)
        for k in list(p):
            if k in j:
                p[k] = int(j[k])
    except Exception:
        pass
    p['workers'] = max(0, min(32, p['workers']))
    p['timeout'] = max(5, min(120, p['timeout']))
    p['retries'] = max(1, min(6, p['retries']))
    return p


def save_params(p):
    try:
        with open(params_file(), 'w', encoding='utf-8') as f:
            json.dump(p, f, ensure_ascii=False, indent=1)
        return True
    except Exception as e:
        log('保存参数失败：%s' % type(e).__name__)
        return False


def do_login(s, acc, pwd, kind='personal'):
    """账号 + 密码登录（个人 personal / 企业 corp），最多试 6 轮。

    每轮四步，全在 hnzwfw_client 里实现：
        1) H.gen_captcha(s)          取滑块验证码图（背景图 + 拼图块）
        2) H.solve_gap(cap)          本地识别缺口位置 gap / 匹配度 sc
        3) H.check_captcha(s, ...)   把滑动距离提交给服务端校验，code=200 才算过
        4) H.login(s, acc, pwd, ...) 用校验票据 + RSA 加密后的密码登录
    返回 (lg, s)：lg 是登录接口原始返回，调用方据其 code 判断成败。
    注意：这里登录成功只代表「会话有效」，不代表已过人脸核验（见 do_face）。
    """
    last = {}
    for i in range(6):
        if CANCEL.is_set():
            return last, s
        try:
            cid, cap = H.gen_captcha(s)
        except Exception:
            log('取验证码失败，重试')
            time.sleep(1)
            continue
        gap, sc, shp, off = H.solve_gap(cap)
        max_gap = int(cap['backgroundImageWidth']) - int(cap['templateImageWidth'])
        dist = gap - int(off[0])
        okr = (0 <= gap <= max_gap) and (5 <= dist <= max_gap)
        log('滑块 第%d次：缺口=%d 距离=%d 匹配度=%.2f%s' % (i + 1, gap, dist, sc, '' if okr else '（越界换图）'))
        if not okr:
            continue
        ck = H.check_captcha(s, cid, cap, dist)
        trace('captcha_check', {'try': i + 1, 'gap': gap, 'dist': dist, 'score': round(float(sc), 3), 'raw': ck})
        if str(ck.get('code')) != '200':
            log('  校验未通过 code=%s，重试' % ck.get('code'))
            last = ck
            continue
        lg = H.login(s, acc, pwd, (ck.get('data') or {}).get('id', ''), cid, kind=kind)
        trace('loginNo', lg)
        log('  验证码通过，提交登录 -> code=%s' % lg.get('code'))
        return lg, s
    return last, s


def do_face(s):
    """【核心】人脸核验流程 —— 业务接口返回 code=201 时唯一入口。

    什么时候进这里：
        task() 里调 fetch_list / fetch_links 时，服务端回 201，说明当前会话「登录了但还没过人脸」，
        必须由账号本人用手机微信扫人脸核验码、在手机上完成刷脸，服务端把会话标记为强认证后
        才能继续取证照。任何账号密码/重置登录态/换 session 都绕不过这一步。

    这里做的三件事（都是正常接口调用，没有任何绕过）：
        1) GET {W}/web/login/getQrCode  → 拿到 data.qrCode（是一串内容，不是图片）；
           render(qr) 用 qrcode 库按内容画成 PNG，写进 S['qr_png'] 并 qr_ver+1，界面弹窗显示。
        2) 另开后台线程 refr()：每 18 秒重新 getQrCode 并重画（码有有效期，过期作废；
           18 秒是避免频繁调用被限流的安全间隔）。
        3) 主循环每 2.5 秒 GET {W}/web/login/checkQrCode，读 data.code：
             '0' = 用户已在手机上通过人脸核验 → passed=True 退出
             其他 = 还没通过/还在等 → 继续轮询（每 ~15 秒打一条等待日志）
           三个退出条件：通过 / 超过 300 秒超时 / 用户点取消（CANCEL Event 被 set）。
        finally 里一定要 stop.set() 停刷新线程，并把 S['need_face'] 复位为 False，界面才会收起二维码窗。

    返回 True=核验通过，False=超时/取消/取不到码。调用方拿到 True 后重跑刚才返回 201 的那一步。
    """
    log('证照接口要求人脸核验（code=201），正在获取人脸核验二维码…')
    setdef(need_face=True, status='等待人脸核验',
           qr_tip='请用手机扫描下方二维码完成人脸核验（这不是微信登录码，是本人人脸核验码），通过后会自动继续')

    def render(qr):
        # 把 getQrCode 返回的 qrCode 内容画成二维码图片，写进共享状态 S；
        # qr_ver+1 通知界面（gui._poll 发现版本变化就调 _show_qr 重绘弹窗）
        content = qr if isinstance(qr, str) else json.dumps(qr, separators=(',', ':'), ensure_ascii=False)
        obj = qrcode.QRCode(box_size=8, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
        obj.add_data(content)
        obj.make(fit=True)
        buf = io.BytesIO()
        obj.make_image(fill_color='black', back_color='white').save(buf, 'PNG')
        with LOCK:
            S['qr_png'] = buf.getvalue()
            S['qr_ver'] = S.get('qr_ver', 0) + 1

    # 先同步取一次：拿不到码就立刻退出，不在这里傻等 300 秒
    # （典型拿不到码 = 会话本身已失效/不是本人登录的会话）
    try:
        jj = s.get(T.W + '/web/login/getQrCode', timeout=20).json()
        trace('getQrCode', jj)
    except Exception as e:
        log('取人脸核验码失败（%s），本次中止' % type(e).__name__)
        setdef(need_face=False)
        return False
    qr = (jj.get('data') or {}).get('qrCode')
    if not qr:
        log('服务端没有返回人脸核验二维码（getQrCode code=%s，无 qrCode 字段）' % jj.get('code'))
        log('这个会话本身不能用，请点「清除登录状态」后重新扫码登录')
        setdef(need_face=False, status='人脸核验无法进行',
               msg='会话无效，服务端未返回人脸核验码，请清除登录状态后重新扫码')
        return False
    try:
        render(qr)
    except Exception as e:
        log('人脸核验码渲染失败（%s），本次中止' % type(e).__name__)
        setdef(need_face=False)
        return False
    log('人脸核验码已生成，请用手机微信扫下方二维码并在手机上完成人脸识别')

    # —— 后台刷新线程：每 18 秒换一张新的人脸核验码 ——
    # 注意这是为了「码过期用户扫不出来」，不是去绕核验；调用间隔固定 18 秒，别改小
    stop = threading.Event()
    got = {'n': 0}

    def refr():
        while not stop.is_set():
            try:
                jj2 = s.get(T.W + '/web/login/getQrCode', timeout=20).json()
                trace('getQrCode', jj2)
                q2 = (jj2.get('data') or {}).get('qrCode')
                if q2:
                    render(q2)
                    if got['n'] == 0:
                        got['n'] = 1
                    else:
                        dbg('  人脸核验码已刷新（每 18 秒换一次，扫最新的即可）')
            except Exception as e:
                dbg('  刷新人脸核验码失败 %s' % type(e).__name__)
            stop.wait(18)

    threading.Thread(target=refr, daemon=True).start()
    # —— 主循环：每 2.5 秒问一次服务端「这个人脸核验过了没」——
    # checkQrCode 返回 data.code：'0'=已通过（唯一通过条件），其余=等待中
    # 300 秒还没通过就判超时；CANCEL 被界面「取消」按钮 set 过就立刻退出
    t0 = time.time()
    passed = False
    last_note = 0
    try:
        while time.time() - t0 < 300:
            if CANCEL.is_set():
                break
            time.sleep(2.5)
            try:
                cj = s.get(T.W + '/web/login/checkQrCode', timeout=15).json()
                code = str((cj.get('data') or {}).get('code'))
                trace('checkQrCode', {'code': code, 'raw': cj})
            except Exception as e:
                dbg('  人脸核验状态查询异常 %s' % type(e).__name__)
                continue
            if code == '0':
                passed = True
                log('人脸核验通过（用时 %.0fs）' % (time.time() - t0))
                break
            if time.time() - t0 - last_note >= 15:
                last_note = time.time() - t0
                dbg('  等待人脸核验 %.0fs checkQrCode=%s' % (time.time() - t0, code))
    finally:
        # 无论通过/超时/取消/异常，都必须停刷新线程并收起界面的二维码弹窗
        stop.set()
        setdef(need_face=False)
    if not passed:
        log('人脸核验未完成（等待 %.0fs 超时或已取消）' % (time.time() - t0))
    return passed


def make_qr_png(content):
    obj = qrcode.QRCode(box_size=8, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    obj.add_data(content)
    obj.make(fit=True)
    buf = io.BytesIO()
    obj.make_image(fill_color='black', back_color='white').save(buf, 'PNG')
    return buf.getvalue()


def find_url(obj):
    """在任意嵌套结构里找第一个 http 链接"""
    if isinstance(obj, str):
        return obj if obj.startswith('http') else None
    if isinstance(obj, dict):
        for k in ('url', 'skipUrl', 'data', 'ticket', 'backUrl'):
            if k in obj:
                u = find_url(obj[k])
                if u:
                    return u
        for v in obj.values():
            u = find_url(v)
            if u:
                return u
    if isinstance(obj, list):
        for v in obj:
            u = find_url(v)
            if u:
                return u
    return None


WX_CB = 'https://login.hnzwfw.gov.cn/tacs-uc/thirdAccount/wechatCallBack'


def _find_edge():
    """找浏览器内核：Windows 用 msedge.exe，Linux（容器）用 chromium/chrome。
    只有微信扫码、电子营业执照扫码两条路要用浏览器，找不到也不影响账号密码登录。"""
    if os.name != 'nt':
        for name in ('chromium', 'chromium-browser', 'google-chrome',
                     'google-chrome-stable', 'chrome', 'headless_shell'):
            w = shutil.which(name)
            if w:
                return w
        for p in ('/usr/bin/chromium', '/usr/bin/chromium-browser',
                  '/usr/bin/google-chrome', '/opt/google/chrome/chrome',
                  '/usr/lib/chromium/chromium', '/usr/lib/chromium-browser/chromium'):
            if os.path.exists(p):
                return p
        return shutil.which('msedge') or ''
    cands = [r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
             r'C:\Program Files\Microsoft\Edge\Application\msedge.exe']
    la = os.environ.get('LOCALAPPDATA')
    if la:
        cands.append(os.path.join(la, 'Microsoft', 'Edge', 'Application', 'msedge.exe'))
    for p in cands:
        if os.path.exists(p):
            return p
    try:
        import winreg
        sub = r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe'
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, sub) as k:
                    v = winreg.QueryValue(k, None)
                    if v and os.path.exists(v):
                        return v
            except Exception:
                pass
    except Exception:
        pass
    w = shutil.which('msedge') or shutil.which('msedge.exe')
    return w or ''


EDGE_EXE = _find_edge()
# 容器里以 root 跑、/dev/shm 默认 64MB，chromium 必须加这几个参数才不会崩
CHROMIUM_FLAGS = ([] if os.name == 'nt' else
                  ['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage'])
# 无头模式下用正常的浏览器 UA，避免被当成爬虫
UA_STR = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
          '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0')
CDP_PORT = 9223
# True = 无头模式，整个登录流程在后台完成，不弹窗口、不抢焦点
HEADLESS = True


def _cdp_open(port):
    import websocket
    tabs = requests.get('http://127.0.0.1:%d/json' % port, timeout=10).json()
    pg = [t for t in tabs if t.get('type') == 'page'
          and not (t.get('url') or '').startswith(
              ('edge://', 'chrome-extension://', 'devtools://', 'about:'))]
    if not pg:
        pg = [t for t in tabs if t.get('type') == 'page']
    hit = [t for t in pg if 'hnzwfw' in (t.get('url') or '') or 'weixin' in (t.get('url') or '')]
    t = (hit or pg)[0]
    ws = websocket.create_connection(t['webSocketDebuggerUrl'], timeout=40)
    box = {'n': 0}

    def call(method, params=None):
        box['n'] += 1
        ws.send(json.dumps({'id': box['n'], 'method': method, 'params': params or {}}))
        while True:
            m = json.loads(ws.recv())
            if m.get('id') == box['n']:
                return m
    return ws, call


def _free_port(port):
    """清掉上次没退干净、还占着调试端口的 Edge（只动监听该端口的进程，
    不会影响用户自己开的浏览器）。返回清掉的个数。
    清理失败一律返回 0，绝不阻断登录。"""
    import subprocess
    out = ''
    try:
        p = subprocess.run(['netstat', '-ano'], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                           timeout=10)
        raw = p.stdout
        if isinstance(raw, bytes):
            out = raw.decode('utf-8', 'ignore')
        elif raw:
            out = raw
    except Exception:
        return 0
    if not out:
        return 0
    pids = set()
    for line in out.splitlines():
        if (':%d ' % port) in line and 'LISTENING' in line.upper():
            parts = line.split()
            if parts and parts[-1].isdigit():
                pids.add(parts[-1])
    n = 0
    for pid in pids:
        if int(pid) > 4:
            try:
                subprocess.run(['taskkill', '/F', '/T', '/PID', pid],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, timeout=10)
                n += 1
            except Exception:
                pass
    return n


# 微信登录：点「微信」入口后页面会整页跳到 open.weixin.qq.com 渲染官方二维码
WX_ENTRY_JS = """
(function(){
  var els=document.querySelectorAll('a,button,div,span,li');
  for(var i=0;i<els.length;i++){var e=els[i];
    var t1=(e.innerText||'').trim();
    var t2=(e.textContent||'').replace(/\\s+/g,'');
    if(t1!=='微信' && t2!=='微信') continue;
    if(e.offsetParent===null) continue;
    var n=e;
    for(var k=0;k<4&&n;k++){
      if(n.tagName==='A'||n.tagName==='BUTTON'||n.getAttribute('onclick')){
        n.click(); return 'ok:'+n.tagName;}
      n=n.parentElement;}
    e.click(); return 'self:'+e.tagName;}
  return '';
})()
"""

WX_QR_JS = """
(function(){
  var im=document.querySelectorAll('img');
  for(var i=0;i<im.length;i++){var s=im[i].src||'';
    if(s.indexOf('connect/qrcode')>=0) return s;}
  if(document.querySelector('canvas')) return 'CANVAS';
  return '';
})()
"""


def do_wx_login(_s=None, _retry=False):
    """个人「微信扫码」登录（注意：这是登录，不是人脸核验；人脸核验在 do_face）。

    思路：不自己拼接口，而是用 Edge（远程调试端口 CDP_PORT=9223）把官方页面打开，
    人怎么点就怎么点，最后把浏览器里真实建立的 hnzwfw cookie 整体搬给 requests.Session。
    六个阶段：
        0) 拉起 Edge（或 Linux chromium）：--remote-debugging-port + 独立 profile，
           微信对无头 UA 有检测，需要时用正常 UA 的 headless，取不到码会切可见窗口重试；
        1) 会话预检：先看地址栏是否已在业务页，再拿 cookie 试一次 T.fetch_list，
           只有 code=0 才直接接管；否则清 cookie 重来（避免拿一个过期 cookie 当成功）；
           这一步绝不调 getQrCode；
        2) 等登录页上的「微信」入口出现，用 CDP 合成点击；
        3) 从页面 DOM 抓官方二维码原图地址（特征 connect/qrcode），下载 PNG 校验后
           通过 S['qr_png']/S['need_face'] 交给界面弹窗（不是本文件画的码）；
        4) 等用户扫码：轮询只看浏览器地址栏跳转（跳到 open.weixin.qq.com 说明到了扫码页，
           再跳回 www.hnzwfw.gov.cn 业务页即扫码完成）。全程一个业务请求都不发；
        5) 扫码完成后 _take_cookies() 把浏览器 cookie 搬进 requests.Session 返回；
           profile 里旧会话失效时 finally 删掉整个 profile，防止下次又误接管。
    返回 ({'code': 90000}, session) 表示成功。
    """
    global HEADLESS
    import subprocess, shutil, websocket
    # ==== 阶段 0：启动带远程调试端口（CDP）的浏览器，用独立 profile 隔离旧 cookie ====
    back = ('https://www.hnzwfw.gov.cn/userspace/space-hnzwfw-gov/main/'
            'woDeZhengZhao/personal/myCertificate/licenseMaterial')
    if not os.path.exists(EDGE_EXE):
        log('没有可用的浏览器内核（Windows 找 Edge，Linux 找 chromium），无法进行微信扫码登录')
        return None
    t_all = time.time()
    prof = os.path.join(os.environ.get('TEMP', '.'), 'hnzw_edge_prof')
    args = [EDGE_EXE, '--remote-debugging-port=%d' % CDP_PORT,
            '--user-data-dir=' + prof, '--no-first-run',
            '--no-default-browser-check', '--disable-sync',
            '--disable-extensions', '--disable-default-apps',
            '--disable-backgrounding-occluded-windows',
            '--disable-renderer-backgrounding',
            '--disable-background-timer-throttling',
            '--disable-features=CalculateNativeWinOcclusion'] + CHROMIUM_FLAGS
    if HEADLESS:
        # 微信对无头 UA 有检测，换成正常浏览器的 UA
        args += ['--headless=new', '--disable-gpu',
                 '--user-agent=' + UA_STR]
    else:
        args += ['--new-window']
    args.append(back)
    k = _free_port(CDP_PORT)
    if k:
        dbg('  清掉上次残留的浏览器进程 %d 个' % k)
    try:
        proc = subprocess.Popen(args)
        BROWSERS.append(proc)
    except Exception as e:
        log('启动浏览器失败：%s' % type(e).__name__)
        return None
    log('正在后台点微信登录…' if HEADLESS else '已打开浏览器，正在点微信登录…')

    ws = None
    try:
        for i in range(40):
            time.sleep(0.1 if i < 10 else 0.35)
            try:
                ws, call = _cdp_open(CDP_PORT)
                break
            except Exception:
                continue
        if not ws:
            log('浏览器调试端口没起来')
            return None
        call('Page.enable')
        call('Runtime.enable')
        call('Network.enable')
        _front(call, proc.pid)
        dbg('  浏览器就绪 %.2fs' % (time.time() - t_all))

        # 已有会话就直接接管：只看地址栏有没有被踢回登录页，零请求。
        # 不在这里调 getQrCode 探针——那是人脸核验取码接口，调用会影响登录态。
        u0, t_pre = '', time.time()
        while time.time() - t_pre < 2.0:
            u0 = _url(call)
            if 'login.hnzwfw.gov.cn' in u0:
                break
            time.sleep(0.15)
        dbg('  会话预检 %.2fs → %s' % (time.time() - t_pre, (u0 or '空白')[:70]))
        stale = False
        if 'hnzwfw.gov.cn' in u0 and 'login.hnzwfw' not in u0:
            # 地址栏停在业务页不等于会话还能用：profile 里的旧 cookie 常常已过期。
            # 这里用一次真实的列表请求验证，只有 code=0 才值得接管，否则清掉重扫。
            s2, ck = _take_cookies(call)
            s2.headers.update(T.api_headers())
            t_v = time.time()
            try:
                jj = T.fetch_list(s2)
                c_v = str(jj.get('code'))
            except Exception as e:
                c_v = 'ERR(%s)' % type(e).__name__
            dbg('  会话验证 fetch_list → code=%s（%.1fs）' % (c_v, time.time() - t_v))
            if c_v == '0':
                log('浏览器里已有有效会话，直接接管（无需扫码）')
                return {'code': 90000, 'data': None}, s2
            stale = True
            log('浏览器里残留的会话已失效（code=%s），清掉后重新扫码' % c_v)
            try:
                call('Network.clearBrowserCookies')
                dbg('  已清空浏览器 cookie')
            except Exception as e:
                dbg('  清 cookie 失败 %s' % type(e).__name__)
            try:
                call('Page.navigate', {'url': back})
                dbg('  已重新打开证照页，等它跳到登录页')
            except Exception as e:
                dbg('  重新导航失败 %s' % type(e).__name__)
            time.sleep(0.5)

        # 等「微信」入口出现即点：页面要经历 userspace → login 两次跳转 + Vue 渲染
        # ==== 阶段 2：等登录页「微信」入口出现并点击（WX_ENTRY_JS 在页面里找入口） ====
        t_w = time.time()
        hit = ''
        while time.time() - t_w < 15:
            hit = _eval(call, WX_ENTRY_JS)
            if hit:
                break
            time.sleep(0.12)
        dbg('  点「微信」→ %s（等入口 %.2fs，总 %.2fs）' % (
            hit or '没找到', time.time() - t_w, time.time() - t_all))
        if not hit:
            log('登录页上没找到「微信」入口')

        # ==== 阶段 3：抓官方二维码原图（页面里的 connect/qrcode 地址）并发给界面显示 ====
        # 点完立刻轮询二维码，出码就走，不再固定等 5 秒
        t_q = time.time()
        src = ''
        while time.time() - t_q < 12:
            src = _eval(call, WX_QR_JS)
            if src:
                break
            time.sleep(0.12)
        if src:
            dbg('  二维码已出现 +%.2fs（总 %.2fs）url=%s' % (
                time.time() - t_q, time.time() - t_all, _url(call)[:60]))
        else:
            dbg('  等了 %.0fs 没看到二维码，url=%s' % (time.time() - t_q, _url(call)[:80]))

        png = b''
        if 'connect/qrcode' in src:
            for k in range(3):
                try:
                    png = requests.get(src, timeout=15, verify=False).content
                except Exception as e:
                    dbg('  下载二维码失败 %s（第 %d 次）' % (type(e).__name__, k + 1))
                    png = b''
                if _png_ok(png):
                    break
                time.sleep(0.25)
            dbg('  二维码图 %d 字节，%s' % (
                len(png), '校验通过' if _png_ok(png) else '校验未通过'))
        if not _png_ok(png):
            import base64 as _b64
            try:
                png = _b64.b64decode(call('Page.captureScreenshot', {'format': 'png'})['result']['data'])
                dbg('  改用页面截图兜底：%d 字节' % len(png))
            except Exception as e:
                dbg('  截图兜底失败 %s' % type(e).__name__)
                png = b''
        if len(png) < 1000:
            if HEADLESS and not _retry:
                log('后台模式没取到微信二维码，改用可见窗口重试一次…')
                try:
                    ws.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                time.sleep(1)
                HEADLESS = False
                try:
                    return do_wx_login(_s, _retry=True)
                finally:
                    HEADLESS = True
            log('没能取到微信二维码')
            return None
        with LOCK:
            # 登录二维码也走「need_face」这条显示通道：gui 的 _poll 看到就弹窗（只是文案不同）
            S['qr_png'] = png
            S['qr_ver'] += 1
            S['need_face'] = True
            S['qr_tip'] = '微信扫码登录：微信「扫一扫」扫下方二维码，手机上点“确认登录”'
        log('请用微信「扫一扫」扫下方二维码（出码耗时 %.1fs）' % (time.time() - t_all))

        # ==== 阶段 4：等扫码完成 —— 只看浏览器地址栏跳转，一个请求都不发。 ====
        # 这里不能用 getQrCode 当探针——它就是人脸核验的取码接口，反复轮询会把账号推进“待人脸”状态。
        # 正常轨迹：login 页 → 点微信 → open.weixin.qq.com（跳出去）→ 手机上确认 → 跳回 www.hnzwfw.gov.cn 业务页
        ck, ok, seen_out, went_back = [], False, False, False
        t0 = time.time()
        last_note = 0
        while time.time() - t0 < 300:
            if CANCEL.is_set():
                break
            time.sleep(0.4)
            try:
                cur = _url(call)
            except Exception:
                try:
                    ws, call = _cdp_open(CDP_PORT)
                    call('Network.enable')
                except Exception:
                    continue
                continue
            if 'open.weixin.qq.com' in cur:
                seen_out = True
                if not S.get('_wx_tip'):
                    S['_wx_tip'] = 1
                    dbg('  已到微信扫码页，请用手机确认')
            elif seen_out and 'hnzwfw.gov.cn' in cur and 'login.hnzwfw' not in cur:
                went_back = True
                dbg('  已跳回业务页（扫码完成）+%.1fs url=%s' % (time.time() - t0, cur[:70]))
                break
            elif seen_out and 'login.hnzwfw.gov.cn' in cur and not S.get('_wx_scan'):
                S['_wx_scan'] = 1
                log('  微信已确认，正在换票…')
            if time.time() - last_note >= 10:
                last_note = time.time()
                dbg('  等待扫码 %.0fs url=%s' % (time.time() - t0, cur[:60]))
        if not went_back:
            log('浏览器里没有建立登录会话')
            return None
        # ==== 阶段 5：扫码完成，把浏览器里的 hnzwfw cookie 整体接管到 requests.Session ====
        s2, ck = _take_cookies(call)
        trace('wx_browser', {'ok': True, 'cookies': [(c['name'], c['domain']) for c in ck
                                                     if 'hnzwfw.gov.cn' in c['domain']]})
        stale = False
        log('微信登录成功（浏览器会话已接管，全程 %.1fs）' % (time.time() - t_all))
        return {'code': 90000, 'data': None}, s2
    finally:
        # 不管成功失败都收起二维码弹窗、关 CDP 连接、停浏览器进程
        setdef(need_face=False)
        try:
            if ws:
                ws.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        if stale:
            # 失效 cookie 留在 profile 里，下次启动还会被“接管”一次，必须清掉
            time.sleep(0.8)
            shutil.rmtree(prof, ignore_errors=True)
            if not os.path.isdir(prof):
                log('已清掉失效的浏览器登录痕迹，下次会走全新扫码')


LIC_PORT = 9224
LIC_BACK = ('https://www.hnzwfw.gov.cn/userspace/space-hnzwfw-gov/main/'
            'woDeZhengZhao/personal/myCertificate/licenseMaterial')


def _edge_front(pid=None):
    """把 Edge 窗口从最小化/被遮挡状态拉回前台（Win32）。
    窗口不在前台时页面会被判为 hidden：合成鼠标事件命中失败、框架也不重绘，
    表现就是"点击返回成功但页面纹丝不动"。"""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
    except Exception:
        return False

    all_hits, own = [], []

    def scan(hwnd, lp):
        try:
            if not u.IsWindowVisible(hwnd):
                return True
            b = ctypes.create_unicode_buffer(300)
            u.GetClassNameW(hwnd, b, 300)
            if b.value != 'Chrome_WidgetWin_1':
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            tb = ctypes.create_unicode_buffer(n + 2)
            u.GetWindowTextW(hwnd, tb, n + 2)
            title = tb.value
            pv = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pv))
            score = 0
            for w in ('登录', '认证', '政务', 'hnzwfw', '河南'):
                if w in title:
                    score += 2
            if u.IsIconic(hwnd):
                score += 1
            all_hits.append((score, hwnd))
            if pid and pv.value == pid:
                own.append(hwnd)
        except Exception:
            pass
        return True

    try:
        cb = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HWND, wintypes.LPARAM)(scan)
        u.EnumWindows(cb, 0)
    except Exception:
        return False
    if own:
        hwnd = own[0]
    elif all_hits:
        hwnd = sorted(all_hits)[-1][1]
    else:
        return False
    try:
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)          # SW_RESTORE
        u.ShowWindow(hwnd, 5)              # SW_SHOW
        fg = u.GetForegroundWindow()
        a = u.GetWindowThreadProcessId(fg, None)
        b2 = k.GetCurrentThreadId()
        if a and a != b2:
            u.AttachThreadInput(a, b2, True)
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
            u.AttachThreadInput(a, b2, False)
        else:
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _front(call, pid=None):
    """激活页面。无头模式下没有窗口，只做 CDP 侧的激活，绝不碰用户桌面上的任何窗口"""
    try:
        call('Page.bringToFront')
    except Exception:
        pass
    try:
        call('Emulation.setFocusEmulationEnabled', {'enabled': True})
    except Exception:
        pass
    try:
        call('Page.setWebLifecycleState', {'state': 'active'})
    except Exception:
        pass
    if not HEADLESS:
        _edge_front(pid)
        time.sleep(0.35)
    else:
        time.sleep(0.12)


_CLICK_FIND = (r"var best=null,bl=1e9;"
               "document.querySelectorAll('a,div,span,button,li,p,label,em,i,b,td').forEach(function(e){"
               r"var t=(e.textContent||'').replace(/\s+/g,'');"
               "if(t!==%r) return;"
               "var r=e.getBoundingClientRect();"
               "if(r.width<2||r.height<2) return;"
               "if(t.length<bl){bl=t.length;best=e;}});"
               "if(!best) return '';"
               "var node=best,target=best;"
               "for(var k=0;k<4&&node;k++){"
               "var c=String(node.className||'');"
               "if(c.indexOf('cursor-pointer')>=0){target=node;break;}"
               "node=node.parentElement;}"
               "try{target.scrollIntoView({block:'center',behavior:'instant'});}"
               "catch(err){try{target.scrollIntoView();}catch(e2){}}")


def _js_at(text, tail):
    """定位文字入口（向上 4 层找 cursor-pointer 卡片）后执行 tail 片段"""
    return ("(function(){" + _CLICK_FIND + tail + "})()") % text


def _eval(call, js):
    try:
        return call('Runtime.evaluate', {'expression': js, 'returnByValue': True
                                         })['result']['result'].get('value') or ''
    except Exception:
        return ''


def _click_text(call, text, wait=0, pid=None, mode='native'):
    """点页面上的文字入口。mode='native' 走 DOM 原生 click——不经过坐标命中，
    窗口在后台/最小化也能生效；mode='xy' 走真实鼠标，作为兜底。
    只发一次点击：「电子营业执照」是开关式入口，点两次会关掉。"""
    t0 = time.time()
    while True:
        if _eval(call, _js_at(text, "return target?'1':''")):
            break
        if time.time() - t0 >= wait:
            dbg('  没找到「%s」这个入口（等了 %ds）' % (text, wait))
            return False
        time.sleep(0.4)

    info = _eval(call, _js_at(text, "if(!target) return '';"
                                    "var q=target.getBoundingClientRect();"
                                    "return target.tagName+'.'+String(target.className||'').split(' ')[0]"
                                    "+'  '+Math.round(q.x)+','+Math.round(q.y)+'  '+"
                                    "Math.round(q.width)+'x'+Math.round(q.height)"))
    dbg('  定位「%s」→ %s（%.1fs）' % (text, info or '取不到', time.time() - t0))

    _front(call, pid)
    if mode != 'xy':
        if _eval(call, _js_at(text, "if(!target) return '';target.click();return '1';")):
            dbg('  已发 DOM click')
            return True
        dbg('  DOM click 没发出去，改坐标点击')
    v = _eval(call, _js_at(text, "if(!target) return '';"
                               "var q=target.getBoundingClientRect();"
                               "return JSON.stringify([Math.round(q.x+q.width/2),"
                               "Math.round(q.y+q.height/2)]);"))
    if not v:
        dbg('  取点击坐标失败')
        return False
    try:
        x, y = json.loads(v)
        call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})
        time.sleep(0.05)
        call('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y,
                                          'button': 'left', 'clickCount': 1, 'buttons': 1})
        time.sleep(0.05)
        call('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y,
                                          'button': 'left', 'clickCount': 1, 'buttons': 0})
        dbg('  已发鼠标点击 %d,%d' % (x, y))
    except Exception as e:
        dbg('  鼠标点击异常 %s: %s' % (type(e).__name__, str(e)[:80]))
        return False
    return True


def _corp_tab(call):
    """是否已切到「法人登录」：法人 tab 才有 CA登录 / 经办人申请"""
    return _has_text(call, 'CA登录') or _has_text(call, '经办人申请')


def _wait_corp(call, sec):
    t0 = time.time()
    while time.time() - t0 < sec:
        if _corp_tab(call):
            return True
        time.sleep(0.4)
    return False


def _qr_box(call):
    """找页面上的二维码元素，返回文档坐标 [x, y, w, h]"""
    js = ("(function(){"
          "var best=null,area=0;"
          "document.querySelectorAll('img,canvas').forEach(function(e){"
          "var s=e.src||'';"
          "var isqr=(s.indexOf('data:image')===0)||e.tagName==='CANVAS';"
          "if(!isqr) return;"
          "var r=e.getBoundingClientRect();"
          "if(r.width<70||r.height<70) return;"
          "var a=r.width*r.height;"
          "if(a>area){area=a;best=e;}});"
          "if(!best) return '';"
          "var r=best.getBoundingClientRect();"
          "var sx=window.scrollX||0, sy=window.scrollY||0;"
          "return JSON.stringify([Math.round(r.x+sx),Math.round(r.y+sy),"
          "Math.round(r.width),Math.round(r.height)]);})()")
    try:
        return call('Runtime.evaluate', {'expression': js,
                                         'returnByValue': True})['result']['result'].get('value') or ''
    except Exception:
        return ''


def _png_ok(png):
    """截图内容校验：有足够的黑白对比且暗像素占比合理，纯色/黑屏/空白一律判不合格"""
    if not png or len(png) < 800:
        return False
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(png)).convert('L')
        data = im.tobytes()
        if not data:
            return False
        mn, mx = min(data), max(data)
        dark = sum(1 for v in data if v < 100) / float(len(data))
        return (mx - mn) > 120 and 0.05 < dark < 0.80
    except Exception:
        return len(png) > 8000


_QR_JS = ("(function(){var best=null,area=0;"
          "document.querySelectorAll('img').forEach(function(e){"
          "var s=e.src||'';"
          "if(s.indexOf('data:image')!==0) return;"
          "var r=e.getBoundingClientRect();"
          "if(r.width<120||r.height<120) return;"
          "var st=getComputedStyle(e);"
          "if(st.visibility==='hidden'||st.display==='none'||e.offsetParent===null) return;"
          "var a=r.width*r.height;"
          "if(a>area){area=a;best=e;}});"
          "return best?best.src:'';})()")


def _qr_src(call):
    """页面上可见的、≥120px 的官方二维码原图（data:image 的 src），没有返回 ''"""
    return _eval(call, _QR_JS)


def _panel_open(call):
    """扫码面板是否已打开：看有没有可见二维码，或有没有提示文字"""
    return bool(_qr_src(call)) or _has_text(call, '电子营业执照APP')


def _grab_qr(call, wait=15, upscale=True):
    """取页面上的官方二维码原图（img 的 data:image base64）：不裁切、不重采样，
    保证码完整。只认可见且 ≥120px 的那张，避免把 40×40 小图标当成二维码。
    原图偏小时用最近邻放大两倍，边缘保持锐利，不影响扫描。"""
    t0 = time.time()
    src = ''
    while time.time() - t0 < wait:
        src = _qr_src(call)
        if src:
            break
        time.sleep(0.5)
    if not src:
        _front(call)
        time.sleep(0.6)
        src = _qr_src(call)
    if not src:
        dbg('  页面上没找到可见的二维码图（≥120px，等了 %.0fs）' % (time.time() - t0))
        return b''
    try:
        png = base64.b64decode(src.split(',', 1)[1])
    except Exception as e:
        dbg('  二维码 base64 解码失败 %s' % type(e).__name__)
        return b''
    if len(png) < 500:
        dbg('  二维码数据太小（%d 字节）' % len(png))
        return b''
    dbg('  取到官方原图：src %d 字符 → PNG %d 字节' % (len(src), len(png)))
    if not upscale:
        return png
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(png))
        if im.width < 320:
            w0, h0 = im.width, im.height
            im = im.convert('RGB').resize((im.width * 2, im.height * 2), Image.NEAREST)
            buf = io.BytesIO()
            im.save(buf, 'PNG')
            dbg('  原图 %dx%d，已放大到 %dx%d' % (w0, h0, im.width, im.height))
            return buf.getvalue()
        dbg('  原图 %dx%d，未缩放' % (im.width, im.height))
    except Exception:
        pass
    return png


def _has_text(call, text):
    try:
        v = call('Runtime.evaluate',
                 {'expression': 'document.body?document.body.innerText.indexOf(%r)>=0:false' % text,
                  'returnByValue': True})['result']['result'].get('value')
        return bool(v)
    except Exception:
        return False


def dump(call, title='页面快照'):
    """把当前页面关键状态打印成几行，出错时贴日志就能定位"""
    log('── %s ──' % title)
    try:
        log('   url  : ' + (_url(call) or '取不到')[:110])
    except Exception:
        log('   url  : 取不到')
    try:
        log('   状态 : ' + (_eval(call, 'document.readyState+" / "+document.visibilityState'
                                 '+" / focus="+document.hasFocus()'
                                 '+" / 视口"+innerWidth+"x"+innerHeight'
                                 '+" / 滚动"+Math.round(scrollY)') or '取不到'))
    except Exception:
        log('   状态 : 取不到')
    try:
        log('   图片 : ' + (_eval(
            call,
            "(function(){var a=[];document.querySelectorAll('img').forEach(function(e){"
            "var r=e.getBoundingClientRect();"
            "a.push(String(e.src||'').slice(0,18)+' '+Math.round(r.width)+'x'+Math.round(r.height));});"
            "return document.querySelectorAll('img').length+' 张 >> '+a.slice(0,6).join(' ; ');})()"
        ) or '取不到')[:320])
    except Exception:
        log('   图片 : 取不到')
    try:
        log('   正文 : ' + (_eval(
            call,
            r"document.body?document.body.innerText.replace(/\s+/g,' ').slice(0,200):''"
        ) or '空')[:220])
    except Exception:
        log('   正文 : 取不到')


def _wait_text(call, text, sec):
    """等页面出现某段文字，返回是否出现"""
    t0 = time.time()
    while time.time() - t0 < sec:
        if _has_text(call, text):
            return True
        time.sleep(0.4)
    return False


CHK_LIST = """
(async function(){
  try{const r=await fetch('/henanspace/web/certificate/list',{method:'POST',credentials:'include',
    headers:{'Content-Type':'application/json;charset=UTF-8','Client-Type':'PC','FaceReVerification':'1'},
    body:JSON.stringify({pageNum:1,pageSize:5})});
    const j=await r.json(); return String(j.code);}catch(e){return 'ERR';}
})()
"""


def _probe_list(call):
    """用浏览器当前 cookie 直接问证照接口，返回 (code, cookies)，与页面在哪个域无关"""
    try:
        ck = call('Network.getAllCookies')['result']['cookies']
    except Exception:
        return '', []
    s2 = H.new_session()
    for c in ck:
        if 'hnzwfw.gov.cn' in c['domain']:
            s2.cookies.set(c['name'], c['value'], domain=c['domain'])
    s2.headers.update(T.api_headers())
    try:
        j = T.fetch_list(s2)
        return str(j.get('code')), ck
    except Exception:
        return 'ERR', ck


def _url(call):
    try:
        return call('Runtime.evaluate', {'expression': 'location.href',
                                         'returnByValue': True})['result']['result'].get('value') or ''
    except Exception:
        return ''


def _wait_ready(call, sec):
    """等页面加载完"""
    t0 = time.time()
    while time.time() - t0 < sec:
        try:
            v = call('Runtime.evaluate', {'expression': 'document.readyState',
                                          'returnByValue': True})['result']['result'].get('value')
            if v == 'complete':
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def _wait_stable(call, sec=8):
    """等页面渲染稳定：连续三次取到相同的文字长度，说明框架挂载完成、事件已绑定"""
    t0 = time.time()
    last, same = -1, 0
    while time.time() - t0 < sec:
        try:
            n = call('Runtime.evaluate',
                     {'expression': 'document.body?document.body.innerText.length:0',
                      'returnByValue': True})['result']['result'].get('value') or 0
        except Exception:
            n = -1
        if n == last and n > 50:
            same += 1
            if same >= 3:
                return True
        else:
            same = 0
        last = n
        time.sleep(0.4)
    return False


def _probe_fast(call, quiet=True):
    """轻量登录态探针（约 0.1 秒）：拿浏览器 cookie 问一次 getQrCode，只看返回 code：
          '0'   → 已登录、会话有效
          '403' → 未登录（没 cookie 或已过期）
          '201' → 登录了，但还需要人脸核验（接下来业务接口也会回 201，走 do_face）
          'ERR' → 网络/解析异常
    证照列表接口本身要 8 秒多，不适合拿来轮询，所以用这个当探针。
    注意：只适合在刚点完登录、还没进业务前少量调用；登录之后别拿它高频轮询。"""
    t0 = time.time()
    try:
        ck = call('Network.getAllCookies')['result']['cookies']
    except Exception as e:
        if not quiet:
            dbg('  探针取 cookie 失败 %s' % type(e).__name__)
        return '', []
    s2 = H.new_session()
    for c in ck:
        if 'hnzwfw.gov.cn' in c['domain']:
            s2.cookies.set(c['name'], c['value'], domain=c['domain'])
    s2.headers.update(T.api_headers())
    try:
        j = s2.get(T.W + '/web/login/getQrCode', timeout=15).json()
        if not quiet:
            dbg('  探针 getQrCode → code=%s，hzwfw cookie %d 个，%dms' % (
                j.get('code'),
                len([c for c in ck if 'hnzwfw.gov.cn' in c['domain']]),
                (time.time() - t0) * 1000))
        return str(j.get('code')), ck
    except Exception as e:
        if not quiet:
            dbg('  探针异常 %s: %s' % (type(e).__name__, str(e)[:80]))
        return 'ERR', ck


def _wait_code(call, sec):
    """等登录态就绪：用轻量探针，0.8 秒看一次"""
    t, c, ck = time.time(), '', []
    while time.time() - t < sec:
        if CANCEL.is_set():
            break
        c, ck = _probe_fast(call)
        if str(c) in ('0', '201'):
            break
        time.sleep(0.8)
    return c, ck


def _take_cookies(call):
    """把浏览器里所有 hnzwfw.gov.cn 域的 cookie 复制到一个新的 requests.Session。
    微信/电照扫码登录成功后，就是靠这一步把「浏览器里的登录态」变成「代码里的登录态」。"""
    ck = call('Network.getAllCookies')['result']['cookies']
    s2 = H.new_session()
    for c in ck:
        if 'hnzwfw.gov.cn' in c['domain']:
            s2.cookies.set(c['name'], c['value'], domain=c['domain'])
    return s2, ck


def _lic_cache_file():
    return os.path.join(os.environ.get('TEMP', '.'), 'hnzw_lic_cache.json')


def _read_lic_cache():
    """缓存内容：{'cookies': [...], 'list': [...], 'ts': 时间}"""
    for fn in (_lic_cache_file(),
               os.path.join(os.environ.get('TEMP', '.'), 'hnzw_lic_cookies.json')):
        try:
            d = json.load(open(fn, encoding='utf-8'))
        except Exception:
            continue
        if isinstance(d, list):
            return {'cookies': d, 'list': [], 'ts': 0}
        if isinstance(d, dict):
            return d
    return {}


def _save_lic_cookies(ck, lst=None):
    """存 cookie（顺带存清单），下次直接用，省掉开浏览器和重复拉列表"""
    try:
        data = _read_lic_cache()
        data['ts'] = int(time.time())
        data['cookies'] = [{'n': c['name'], 'v': c['value'], 'd': c['domain'],
                            'p': c.get('path') or '/', 'e': c.get('expires', -1)}
                           for c in ck if 'hnzwfw.gov.cn' in c['domain']]
        if lst is not None:
            data['list'] = lst
        with open(_lic_cache_file(), 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


def _save_lic_list(lst):
    """只更新清单部分"""
    try:
        data = _read_lic_cache()
        if not data.get('cookies'):
            return
        data['list'] = lst
        with open(_lic_cache_file(), 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


def _as_rows(lst):
    """接口原始条目 → 表格行（地址留空，等取）"""
    return [{'序号': i, '证照类型': c.get('certificateType', ''),
             '证照编号': c.get('certificateNumber', ''),
             '发证机关': c.get('issueDept', ''), '发证日期': c.get('issueDate', ''),
             '地址': ''} for i, c in enumerate(lst, 1)]


def _load_lic_session():
    """用上次电子营业执照登录缓存的 cookie 直接问列表：code=0 才复用，省掉开浏览器。
    只认 code=0：code=201（需人脸）/403（过期）都当没有缓存，重新扫码登录。"""
    data = _read_lic_cache()
    items = data.get('cookies') or []
    if not items:
        return None
    s = H.new_session()
    now = time.time()
    for it in items:
        e = it.get('e', -1)
        if isinstance(e, (int, float)) and e > 0 and e < now:
            return None
        try:
            s.cookies.set(it['n'], it['v'], domain=it['d'], path=it.get('p') or '/')
        except Exception:
            return None
    s.headers.update(T.api_headers())
    try:
        j = T.fetch_list(s)
    except Exception:
        return None
    trace('lic_cache', {'code': j.get('code'), 'n': len(j.get('data') or [])})
    if str(j.get('code')) == '0':
        return s, j
    return None


def do_license_login(_s=None, _retry=False):
    """电子营业执照扫码登录（登录方式之一，不是人脸核验；人脸在 do_face）。

    阶段 0：先看上次缓存：TEMP/hnzw_lic_cache.json 里的 cookie 试 T.fetch_list，code=0 直接复用，
            并把上次缓存的清单先铺到界面上；
    阶段 1：没有可用缓存就拉起无头/可见 Edge（调试端口 LIC_PORT=9224，profile=hnzw_edge_lic），
            打开 login.hnzwfw.gov.cn/login/index，等页面 readyState=complete + 渲染稳定；
    阶段 2：若浏览器里已有企业会话（看 _probe_fast 返回 0/201 或地址栏已在 corp/userspace），
            直接接管 cookie 返回，不再扫码；
    阶段 3：点「法人登录」（原生鼠标/坐标点击交替重试最多 4 次）切到法人页；
    阶段 4：点「电子营业执照」展开扫码面板（开关式，点前先判断面板是否已开；最多 3 次）；
    阶段 5：_grab_qr() 取页面上的官方二维码原图（img 的 data:image base64，不裁不重采样），
            写 S['qr_png'] / need_face=True 交给界面弹窗；无头模式取不到码会切可见窗口重试一次；
    阶段 6：等扫码：页面跳到 corpBaseInfo 或 _probe_fast 返回 0/201 即算登录成功，
            跳回证照页建立会话后复制 cookie 存缓存、返回 ({code:90000}, session)。
    同样全程不调 getQrCode 判断扫码状态；只有「检测到已登录后」才用它探活。
    """
    global HEADLESS
    t_start = time.time()
    # ==== 阶段 0：读本地缓存，有效就直接复用 ====
    prev = (_read_lic_cache().get('list') or [])
    lim0 = S.get('limit') or 0
    if prev and lim0 and 0 < lim0 < len(prev):
        prev = prev[:lim0]
    if prev:
        n0 = len(prev)
        setdef(links=_as_rows(prev), status='校验登录状态中', total=n0, prog=0)
        log('已先列出上次的清单（%d 条），同时校验登录状态…' % n0)
    cached = _load_lic_session()
    if cached:
        s_c, j_c = cached
        log('上次的电子营业执照会话还有效，直接复用（%.1f 秒，未启动浏览器）'
            % (time.time() - t_start))
        return {'code': 90000, 'data': None, '_list': j_c}, s_c
    # ==== 阶段 1：拉起带调试端口（CDP）的浏览器打开登录页 ====
    log('本地没有可用会话，正在后台打开登录页…' if HEADLESS else '本地没有可用会话，启动浏览器…')
    import subprocess
    prof = os.path.join(os.environ.get('TEMP', '.'), 'hnzw_edge_lic')
    if not os.path.exists(EDGE_EXE):
        log('没有可用的浏览器内核（Windows 找 Edge，Linux 找 chromium），无法进行电子营业执照登录')
        return None
    args = [EDGE_EXE, '--remote-debugging-port=%d' % LIC_PORT,
            '--user-data-dir=' + prof, '--no-first-run',
            '--no-default-browser-check',
            '--disable-sync', '--disable-background-networking',
            '--disable-component-update', '--disable-default-apps',
            '--no-service-autorun', '--password-store=basic',
            '--disable-backgrounding-occluded-windows',
            '--disable-renderer-backgrounding',
            '--disable-background-timer-throttling',
            '--disable-features=CalculateNativeWinOcclusion',
            '--window-size=1200,900'] + CHROMIUM_FLAGS
    if HEADLESS:
        args += ['--headless=new', '--disable-gpu']
    else:
        args += ['--new-window']
    args.append('https://login.hnzwfw.gov.cn/login/index')
    dbg('启动参数 headless=%s port=%d profile=%s' % (HEADLESS, LIC_PORT, prof))
    try:
        proc = subprocess.Popen(args)
        BROWSERS.append(proc)
        dbg('浏览器进程已起 pid=%d' % proc.pid)
    except Exception as e:
        log('启动浏览器失败：%s: %s' % (type(e).__name__, str(e)[:120]))
        return None
    log('登录页已就绪，正在点「法人登录」…' if HEADLESS else '已打开浏览器，正在进入电子营业执照登录…')
    ws = None
    try:
        t_c = time.time()
        for _ in range(20):
            time.sleep(1)
            try:
                ws, call = _cdp_open(LIC_PORT)
                break
            except Exception:
                continue
        if not ws:
            log('浏览器调试端口没起来（%d 秒内没连上 port=%d）' % (20, LIC_PORT))
            return None
        dbg('CDP 已连上，用时 %.1fs' % (time.time() - t_c))
        call('Page.enable')
        call('Runtime.enable')
        call('Network.enable')
        t_r = time.time()
        while time.time() - t_r < 10:
            try:
                rs = call('Runtime.evaluate', {'expression': 'document.readyState',
                                               'returnByValue': True})['result']['result'].get('value')
                if rs == 'complete':
                    break
            except Exception:
                pass
            time.sleep(0.3)
        dbg('页面 readyState=complete，用时 %.1fs' % (time.time() - t_r))

        # 万一浏览器停在同步提示页，先切回登录页
        try:
            cur = call('Runtime.evaluate', {'expression': 'location.href',
                                            'returnByValue': True})['result']['result'].get('value') or ''
            if 'login.hnzwfw' not in cur:
                call('Page.navigate', {'url': 'https://login.hnzwfw.gov.cn/login/index'})
                t_n = time.time()
                while time.time() - t_n < 10:
                    time.sleep(0.3)
                    try:
                        rs = call('Runtime.evaluate', {'expression': 'document.readyState',
                                                       'returnByValue': True})['result']['result'].get('value')
                        if rs == 'complete':
                            break
                    except Exception:
                        pass
        except Exception:
            pass

        # 无头模式下没有窗口，只需让页面自身处于激活状态，再等框架挂载完成
        _front(call, proc.pid)
        t_s = time.time()
        st = _wait_stable(call, 10)
        dbg('渲染稳定=%s，用时 %.1fs，正文 %s 字' % (
            st, time.time() - t_s,
            _eval(call, 'document.body?document.body.innerText.length:0')))
        _front(call, proc.pid)
        dump(call, '登录页状态')

        # ==== 阶段 2：浏览器里若已有企业会话（probe 0/201 或地址栏已在 corp/userspace），直接接管 ====
        # 浏览器里若已有企业会话，直接接管（看接口码，也看页面是否已在企业/证照页）
        try:
            cur1 = _url(call)
            c0, _ck0 = _probe_fast(call, quiet=False)
            landed = ('corp/' in cur1 and 'corpBaseInfo' in cur1) or ('userspace' in cur1)
            trace('lic_precheck', {'url': cur1[:120], 'code': str(c0),
                                   'cookies': [(c['name'], c['domain']) for c in _ck0 if 'hnzwfw' in c['domain']]})
            if landed and str(c0) in ('', 'ERR', '403'):
                # login 域已登录但 www 域没会话 —— 跳进证照页让 SSO 换一次
                log('  企业登录已完成，正在进入证照页建立会话…')
                call('Page.navigate', {'url': LIC_BACK})
                c0, _ck0 = _wait_code(call, 12)
                trace('lic_after_nav', {'code': str(c0),
                                        'cookies': [(c['name'], c['domain']) for c in _ck0 if 'hnzwfw' in c['domain']]})
            if str(c0) in ('0', '201') or (landed and str(c0) not in ('', 'ERR', '403')):
                log('浏览器里已有企业会话，直接接管（无需扫码）')
                s2 = H.new_session()
                for c in _ck0:
                    if 'hnzwfw.gov.cn' in c['domain']:
                        s2.cookies.set(c['name'], c['value'], domain=c['domain'])
                _save_lic_cookies(_ck0)
                lg = {'code': 90000, 'data': None}
                try:
                    jj = T.fetch_list(s2)
                    if str(jj.get('code')) == '0':
                        lg['_list'] = jj
                except Exception:
                    pass
                log('电子营业执照登录成功（沿用浏览器会话）')
                return lg, s2
        except Exception:
            pass

        # ==== 阶段 3：点「法人登录」切到法人登录页（最多 4 次，原生鼠标/坐标点击交替） ====
        switched, ok1 = False, False
        for i in range(4):
            m = 'native' if i % 2 == 0 else 'xy'
            dbg('点「法人登录」第 %d 次，方式=%s' % (i + 1, m))
            ok1 = _click_text(call, '法人登录', wait=12, pid=proc.pid, mode=m)
            if _wait_corp(call, 3):
                switched = True
                dbg('  已切到法人登录（CA登录=%s）' % _has_text(call, 'CA登录'))
                break
            dbg('  页面没切换：CA登录=%s 电子营业执照=%s' % (
                _has_text(call, 'CA登录'), _has_text(call, '电子营业执照')))
            log('  第%d次点「法人登录」页面没切换，重试' % (i + 1))
            _front(call, proc.pid)
            time.sleep(0.5)

        # ==== 阶段 4：「电子营业执照」是开关式入口：先看面板在不在，别把它点关了 ====
        # 「电子营业执照」是开关式入口：每次点之前先看面板在不在，别把它点关了
        ok2 = False
        if switched:
            for i in range(3):
                if _panel_open(call):
                    ok2 = True
                    dbg('  扫码面板已打开（可见二维码=%s）' % bool(_qr_src(call)))
                    break
                # 实测 DOM click 对这张卡片无效，第一次就直接用真实鼠标
                m = 'xy' if i % 2 == 0 else 'native'
                dbg('点「电子营业执照」第 %d 次，方式=%s' % (i + 1, m))
                _click_text(call, '电子营业执照', wait=8, pid=proc.pid, mode=m)
                if _wait_text(call, '电子营业执照APP', 6) or _qr_src(call):
                    ok2 = True
                    dbg('  扫码面板已出现')
                    break
                dbg('  没出扫码面板：提示文字=%s 可见二维码=%s' % (
                    _has_text(call, '电子营业执照APP'), bool(_qr_src(call))))
                log('  第%d次点「电子营业执照」没出扫码面板，重试' % (i + 1))
                _front(call, proc.pid)
                time.sleep(0.8)

        if not switched:
            diag = ''
            try:
                diag = call('Runtime.evaluate',
                            {'expression': 'innerWidth+"x"+innerHeight+" focus="+document.hasFocus()'
                                           '+".vis"+document.visibilityState+" url="+location.href.slice(0,60)',
                             'returnByValue': True})['result']['result'].get('value') or ''
            except Exception:
                pass
            log('  （诊断：%s）' % (diag or '取不到'))
        trace('lic_click', {'法人登录': ok1, '切换成功': switched, '电子营业执照': ok2})
        log('  点法人登录：%s，切到法人登录：%s，点电子营业执照：%s' % (ok1, switched, ok2))

        # ==== 阶段 5：取官方二维码原图并交给界面显示 ====
        # 点完电照卡片，页面会出现「电子营业执照APP」提示 + 一张二维码图；
        # 这里用 _grab_qr() 取 img 的 data:image base64 原图（不裁不重采样），不是屏幕截图
        ready = False
        t_q = time.time()
        while time.time() - t_q < 15:
            if CANCEL.is_set():
                break
            if _panel_open(call):
                ready = True
                break
            time.sleep(0.5)
        if ready:
            _front(call, proc.pid)
            time.sleep(0.6)
        png = b''
        for _k in range(2):
            t_g = time.time()
            png = _grab_qr(call)
            dbg('取二维码：%d 字节，校验=%s，用时 %.1fs' % (
                len(png), _png_ok(png), time.time() - t_g))
            if png:
                break
            time.sleep(1.0)
        if not png:
            info = ''
            try:
                info = call('Runtime.evaluate',
                            {'expression': r'location.href+" | 图"+document.querySelectorAll("img").length+" | "+(document.body?document.body.innerText.replace(/\s+/g," ").slice(0,80):"")',
                             'returnByValue': True})['result']['result'].get('value') or ''
            except Exception:
                pass
            dump(call, '取码失败时的页面')
            if HEADLESS and not _retry:
                # 后台模式取不到码，退一次可见窗口重跑（用户能看到页面，便于排查）
                log('后台模式没取到二维码，改用可见窗口重试一次…')
                try:
                    ws.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                time.sleep(2)
                HEADLESS = False
                try:
                    return do_license_login(_s, _retry=True)
                finally:
                    HEADLESS = True
            log('没能取到电子营业执照二维码（%s）' % (info[:150] or '未知'))
            return None
        with LOCK:
            S['qr_png'] = png
            S['qr_ver'] += 1
            S['need_face'] = True
            S['qr_tip'] = '电子营业执照：用「电子营业执照」APP 或微信/支付宝小程序扫下方二维码'
        log('请用电子营业执照小程序扫码')

        # ==== 阶段 6：等扫码完成（看地址栏跳转 corpBaseInfo 或轻量探针 0/201） ====
        # 完成后：跳到证照页建立会话 → 缓存 cookie → 接管会话返回
        ok, ck, jumped = False, [], False
        t0 = time.time()
        t_log = 0.0
        while time.time() - t0 < 300:
            if CANCEL.is_set():
                break
            cur2 = _url(call)
            # 扫码完成的标志：登录页跳到了企业信息页
            if ('corpBaseInfo' in cur2 or ('/corp/' in cur2 and '/login/' not in cur2)) and not jumped:
                jumped = True
                log('  检测到页面已跳转（%.0fs），正在进入证照页建立会话…' % (time.time() - t0))
                dbg('  跳转后 url=%s' % cur2[:100])
                call('Page.navigate', {'url': LIC_BACK})
                _wait_ready(call, 8)
                for _k in range(12):
                    if CANCEL.is_set():
                        break
                    c1, ck = _probe_fast(call)
                    if str(c1) in ('0', '201'):
                        ok = True
                        break
                    time.sleep(0.8)
                if ok:
                    break
                dbg('  证照页探针仍未通过，继续等')
                continue
            # 页面没跳（部分流程不跳页面），用轻量探针兜底
            try:
                c1, ck = _probe_fast(call)
            except Exception:
                try:
                    ws, call = _cdp_open(LIC_PORT)
                    call('Network.enable')
                except Exception:
                    continue
                continue
            if str(c1) in ('0', '201'):
                ok = True
                dbg('  接口探针已通过（code=%s）' % c1)
                break
            # 每 10 秒报一次状态，方便看卡在哪
            if time.time() - t0 - t_log >= 10:
                t_log = time.time() - t0
                dbg('  等待扫码 %.0fs  接口=%s  url=%s' % (t_log, c1, cur2[:70]))
            time.sleep(1.5)

        trace('lic_result', {'ok': ok, 'cookies': [(c['name'], c['domain']) for c in ck if 'hnzwfw.gov.cn' in c['domain']]})
        if not ok:
            dump(call, '扫码失败的页面')
            log('电子营业执照登录没有完成（等了 %.0f 秒）' % (time.time() - t0))
            return None
        _save_lic_cookies(ck)
        s2, _ = _take_cookies(call)
        log('电子营业执照登录成功（浏览器会话已接管，本次用时 %.1f 秒）'
            % (time.time() - t_start))
        return {'code': 90000, 'data': None}, s2
    finally:
        setdef(need_face=False)
        try:
            if ws:
                ws.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass


def do_scan_login(s, kind):
    """kind='wx' 个人微信扫码；'license' 电子营业执照扫码（都走浏览器）"""
    if kind == 'wx':
        return do_wx_login(s)
    return do_license_login(s)



def clone_session(s):
    """给每个工作线程一份独立会话（同一套 cookie），避免 requests.Session 跨线程争用"""
    t = requests.Session()
    t.verify = False
    t.headers.update(dict(s.headers))
    for c in s.cookies:
        t.cookies.set_cookie(requests.cookies.create_cookie(
            name=c.name, value=c.value, domain=c.domain, path=c.path))
    # 连接池放宽，够 16 线程复用，免得连接被回收后重新握手
    try:
        ad = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=24,
                                           max_retries=0)
        t.mount('https://', ad)
        t.mount('http://', ad)
    except Exception:
        pass
    return t


WORKERS = 8
BROWSERS = []   # 本程序启动过的浏览器，清除登录状态时一并关掉


def _warm(ts):
    """预热一条连接：只做一次 HEAD，把 TCP/TLS 握手提前做掉。
    以前 GET /henanspace/：那是授权后的整页 HTML，实测单条要 8 秒左右，
    4 个线程还要串行 join，白等 8 秒；HEAD 首页只要 50~100ms，握手效果一样。"""
    for _ in range(2):
        try:
            r = ts.head('https://www.hnzwfw.gov.cn/', timeout=(3, 6))
            r.close()
            return True
        except Exception:
            try:
                ts.get(T.W + '/henanspace/', timeout=(3, 6), stream=True).close()
                return True
            except Exception:
                time.sleep(0.15)
    return False


def warm_pool(s, n):
    """并行复制 + 预热 n 条会话，返回 (池, 线程列表)。
    池里是 None 的槽位表示预热失败，取地址时会补一条没预热的会话。"""
    pool = [None] * max(1, n)

    def one(k):
        try:
            ts = clone_session(s)
            _warm(ts)
            pool[k] = ts
        except Exception:
            pool[k] = None

    ths = [threading.Thread(target=one, args=(k,), daemon=True) for k in range(len(pool))]
    for t in ths:
        t.start()
    return pool, ths


def fetch_links(s, lst, workers=None, tmo=18, retries=3, pool=None, pool_threads=None):
    """并发取地址。服务端每个证照固定要 8-12 秒，所以能压的只有并发批次：
    线程数跟条数走（界面可覆盖，最多 32），超时和重试次数也由界面给。
    pool/pool_threads：登录后就和拉列表并行起来的预热会话，省掉取地址前的 8 秒空等。

    接口：POST {W}/web/certificate/file，body {'certificateId': ...}，data 是 http 地址即为成功。
    注意：若这里遇到 code=201（会话没通过人脸核验），不会自动重试出结果——正常流程里
    201 在 task() 调 fetch_list 时就已分流进 do_face()；过了人脸后旧会话作废，必须重建。
    """
    n = len(lst)
    if n == 0:
        return []
    if not workers:
        workers = max(4, min(16, n))
    workers = max(1, min(workers, n))
    rows = [None] * len(lst)
    cursor = {'i': 0}
    fin = {'n': 0}
    lk = threading.Lock()

    def worker(ts):
        while True:
            with lk:
                if CANCEL.is_set() or cursor['i'] >= len(lst):
                    return
                i = cursor['i']
                cursor['i'] += 1
            c = lst[i]
            url = ''
            t_one = time.time()
            for attempt in range(1, retries + 1):
                if CANCEL.is_set():
                    break
                # 连接 5 秒、读取 tmo 秒（默认 18）：正常单条服务端 11-12 秒，留 1.5 倍余量。
                # 重试时把读取阈值再收紧 3 秒，卡住的请求不必二次陪满。
                to = (5, tmo) if attempt == 1 else (5, max(6, tmo - 3))
                try:
                    d = ts.post(T.W + '/web/certificate/file',
                                json={'certificateId': c['certificateID']}, timeout=to).json()
                    v = d.get('data')
                    trace('cert_file', {'idx': i + 1, 'try': attempt, 'code': d.get('code'),
                                        'message': d.get('message'), 'has_url': bool(v)})
                    if isinstance(v, str) and v.startswith('http'):
                        url = v
                        break
                    log('  #%d 第%d次未成功 code=%s %s（%.1fs）'
                        % (i + 1, attempt, d.get('code'), str(d.get('message'))[:26],
                           time.time() - t_one))
                except Exception as e:
                    log('  #%d 第%d次请求异常 %s（%.1fs，阈值 %d/%d 秒）'
                        % (i + 1, attempt, type(e).__name__, time.time() - t_one, to[0], to[1]))
                if attempt < retries:
                    time.sleep(0.8 * attempt)
            with lk:
                rows[i] = {'序号': i + 1, '证照类型': c.get('certificateType', ''),
                           '证照编号': c.get('certificateNumber', ''),
                           '发证机关': c.get('issueDept', ''), '发证日期': c.get('issueDate', ''),
                           '地址': url}
                fin['n'] += 1
                n2 = fin['n']
            log('%02d/%d %s %s（%.1fs）' % (
                i + 1, len(lst), c.get('certificateNumber'),
                '地址已取' if url else '未取到', time.time() - t_one))
            setdef(prog=n2, links=[r for r in rows if r])

    sess = []
    if pool:
        # 预热是和列表请求并行跑起来的，这里基本已经完成，最多等它收个尾
        t_j = time.time()
        for th in (pool_threads or []):
            th.join(timeout=6)
        sess = [p for p in pool[:workers] if p is not None]
        if time.time() - t_j > 0.3:
            dbg('等预热会话收尾 %.2fs' % (time.time() - t_j))
    while len(sess) < workers:
        sess.append(clone_session(s))
    if not pool:
        # 没人提前预热（例如刚过完人脸核验，旧会话作废了）：这里并行补一次，HEAD 很快
        tw = [threading.Thread(target=_warm, args=(ts,), daemon=True) for ts in sess]
        for t in tw:
            t.start()
        for t in tw:
            t.join(timeout=6)
    dbg('取地址会话就绪：%d 条（预热复用 %d 条）' % (len(sess), sum(1 for p in (pool or []) if p is not None)))
    ths = [threading.Thread(target=worker, args=(sess[k],), daemon=True) for k in range(len(sess))]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    out = [r for r in rows if r]
    miss = [r for r in out if not r['地址']]
    if miss:
        log('  ⚠ 仍有 %d 条未取到：序号 %s'
            % (len(miss), '、'.join(str(r['序号']) for r in miss)))
    setdef(links=out)
    return out


def write_files(rows, out):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, '证照地址清单.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['序号', '证照类型', '证照编号', '发证机关', '发证日期', '地址'])
        w.writeheader()
        w.writerows(rows)
    trs = []
    for r in rows:
        u = html.escape(r['地址'])
        trs.append('<tr><td class="n">%d</td><td>%s</td><td class="mono">%s</td><td>%s</td><td class="mono">%s</td><td>%s</td></tr>'
                   % (r['序号'], html.escape(r['证照类型']), html.escape(r['证照编号']),
                      html.escape(r['发证机关']), html.escape(r['发证日期']),
                      ('<a href="%s" target="_blank" rel="noreferrer">打开查看</a><button onclick="cp(this)" data-u="%s">复制</button>' % (u, u))
                      if r['地址'] else '—'))
    ok = sum(1 for r in rows if r['地址'])
    page = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>证照地址清单</title>
<style>body{font-family:"Microsoft YaHei UI",system-ui;background:#f4f6f9;margin:0;padding:24px;color:#1f2a35}
h1{font-size:20px;margin:0 0 6px}.sub{color:#6c7a89;font-size:13px;margin-bottom:14px}
table{border-collapse:collapse;width:100%%;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 2px 8px rgba(20,40,70,.07)}
th,td{padding:9px 10px;font-size:13px;border-bottom:1px solid #edf1f6;text-align:left;vertical-align:top}
th{background:#eef3f9;color:#41505f;white-space:nowrap}td.n{color:#95a2b0}td.mono{font-family:Consolas,monospace;font-size:12px}
a{color:#1a73e8;text-decoration:none;font-weight:600}button{border:1px solid #cfdae7;background:#fff;color:#3c4b5a;border-radius:6px;padding:2px 8px;font-size:12px;cursor:pointer;margin-left:6px}
</style></head><body><h1>证照地址清单</h1>
<div class="sub">共 %d 条，取到地址 %d 条 · 生成于 %s</div>
<table><thead><tr><th>#</th><th>证照类型</th><th>证照编号</th><th>发证机关</th><th>发证日期</th><th>地址</th></tr></thead><tbody>%s</tbody></table>
<script>function cp(b){navigator.clipboard.writeText(b.dataset.u).then(()=>{const t=b.textContent;b.textContent='已复制';setTimeout(()=>b.textContent=t,1200);});}</script>
</body></html>""" % (len(rows), ok, time.strftime('%Y-%m-%d %H:%M'), ''.join(trs))
    open(os.path.join(out, '证照地址清单.html'), 'w', encoding='utf-8').write(page)
    return os.path.join(out, '证照地址清单.html')


def _diag(s, lst):
    """DIAG=1 时，任务结束后在后台量一下各接口的真实耗时，只写 trace，不影响结果。
    用来定 pageSize 和取址接口的默认值（服务端 8~16 秒的固定开销到底花在哪）。"""
    if os.environ.get('DIAG') != '1':
        return

    def work():
        try:
            for ps in (10, 50, 500):
                t0 = time.time()
                try:
                    r = s.post(T.W + '/web/certificate/list',
                               json={'pageNum': 1, 'pageSize': ps}, timeout=60).json()
                    res = {'pageSize': ps, 's': round(time.time() - t0, 2),
                           'code': r.get('code'), 'n': len(r.get('data') or [])}
                except Exception as e:
                    res = {'pageSize': ps, 's': round(time.time() - t0, 2),
                           'err': type(e).__name__}
                trace('diag_list', res)
                dbg('测速 列表 pageSize=%s → %s' % (ps, res))
                time.sleep(1)
            if lst:
                cid = lst[0]['certificateID']
                for path in ('/web/certificate/file', '/web/certificate/info',
                             '/web/certificate/endorsement/download'):
                    t0 = time.time()
                    try:
                        jj = s.post(T.W + path, json={'certificateId': cid}, timeout=60).json()
                        v = jj.get('data')
                        res = {'path': path, 's': round(time.time() - t0, 2),
                               'code': jj.get('code'),
                               'has_url': isinstance(v, str) and v.startswith('http')}
                    except Exception as e:
                        res = {'path': path, 's': round(time.time() - t0, 2),
                               'err': type(e).__name__}
                    trace('diag_cert', res)
                    dbg('测速 取址 %s → %s' % (path, res))
                    time.sleep(1)
        except Exception as e:
            dbg('测速异常 %s' % type(e).__name__)

    threading.Thread(target=work, daemon=True).start()


def task(acc, pwd, out, limit=0, mode='personal', workers=0, tmo=18, retries=3):
    """一次完整任务：登录 → 换票 → 拉列表 → 并发取地址 → 写结果。

    ★ code=201 分流点（见本函数中段）：
        拉列表返回 code=201 ⇒ 会话还需要人脸核验 ⇒ 调 do_face(s) 弹二维码等本人扫码；
        do_face 返回 True 后，换票写进会话的新 cookie 会让之前预热的会话失效（pool 置 None），
        所以用同一个 s 重新 T.fetch_list(s) 再走后续流程；返回 False 则直接结束并提示「人脸核验未完成」。
    以上都只是按正常接口流程走，代码里没有跳过/伪造核验的逻辑。
    """
    t_all = time.time()
    pool, pool_ths = None, None
    try:
        setdef(status='正在登录…', out=out, links=[], kind=mode, limit=limit)
        trace('round_start', {'account': (acc[:6] + '****') if acc else '', 'mode': mode,
                             'limit': limit, 'out': out})
        names = {'personal': '个人登录', 'corp': '企业登录',
                 'wx': '微信扫码登录', 'license': '电子营业执照登录'}
        log('开始：%s%s' % (names.get(mode, '个人登录'),
                          ('，账号 %s****' % acc[:6]) if acc else ''))
        dbg('运行环境 后台=%s 浏览器=%s 临时目录=%s' % (
            HEADLESS, (os.path.basename(EDGE_EXE) + ' ' + EDGE_EXE) if os.path.exists(EDGE_EXE) else '缺失',
            os.environ.get('TEMP', '')))
        s = H.new_session()
        if mode not in ('wx', 'license'):
            s.get(H.BASE + '/login/index', timeout=25)
        if mode in ('wx', 'license'):
            res = do_scan_login(s, mode)
            if CANCEL.is_set():
                setdef(running=False, done=True, ok=False, msg='已取消')
                return
            if not res:
                setdef(running=False, done=True, ok=False, msg='扫码登录未完成')
                return
            lg, s = res
        else:
            lg, s = do_login(s, acc, pwd, kind=('corp' if mode == 'corp' else 'personal'))
        if CANCEL.is_set():
            setdef(running=False, done=True, ok=False, msg='已取消')
            return
        if str(lg.get('code')) != '90000':
            log('登录失败：' + json.dumps(lg, ensure_ascii=False)[:200])
            setdef(running=False, done=True, ok=False, msg='登录失败（账号或密码不正确）')
            return
        log('登录成功，正在建立会话…')
        t_es = time.time()
        H.establish_space(s, lg)
        dbg('  换票（reviceTicket 重定向链）%.2fs' % (time.time() - t_es))
        s.headers.update(T.api_headers())

        # 预热会话和拉列表并行起来：列表接口要 8~16 秒，这段时间正好把
        # 取地址用的 TCP/TLS 连接全部握好，等列表回来就能直接开打，不再空等。
        pool, pool_ths = warm_pool(s, 8)

        j = lg.get('_list') if isinstance(lg, dict) else None
        if j is not None:
            log('沿用登录阶段已取回的证照列表（%d 条），省一次请求' % len(j.get('data') or []))
        else:
            t_li = time.time()
            j = T.fetch_list(s)
            dbg('  列表接口 %.2fs（服务端固定 8~16 秒，与 pageSize 无关，压不动）'
                % (time.time() - t_li))
            trace('list#1', {'code': j.get('code'), 'message': j.get('message'), 'n': len(j.get('data') or [])})
            log('证照接口 code=%s' % j.get('code'))
        # ★ 关键分流：201 = 登录了但必须过人脸核验。这里也是整个流程唯一调用 do_face 的地方
        if str(j.get('code')) == '201':
            dbg('  服务端返回 201：该会话需要过人脸核验才给证照数据')
            if not do_face(s):
                setdef(running=False, done=True, ok=False, msg='人脸核验未完成')
                return
            # 人脸核验会往会话里写新 cookie，之前预热的会话已过期，重建
            pool, pool_ths = None, None
            j = T.fetch_list(s)
            trace('list#2', {'code': j.get('code'), 'message': j.get('message'), 'n': len(j.get('data') or [])})
            log('扫码后证照接口 code=%s' % j.get('code'))
        if str(j.get('code')) != '0':
            log('拉取失败：' + json.dumps(j, ensure_ascii=False)[:200])
            setdef(running=False, done=True, ok=False, msg='无法获取证照列表')
            return

        alllst = j.get('data') or []
        if mode == 'license' and alllst:
            _save_lic_list(alllst)
        lst = alllst
        if limit and limit > 0 and limit < len(alllst):
            lst = alllst[:limit]
            log('按设置只取前 %d 条（账号下共 %d 条）' % (limit, len(alllst)))
        wk = workers if workers and workers > 0 else max(4, min(16, len(lst)))
        wk = max(1, min(wk, len(lst))) if lst else 1
        log('共 %d 张证照，%d 线程并发取地址（单次超时 %d 秒，最多重试 %d 次）'
            % (len(lst), wk, tmo, retries))
        dbg('线程来自界面设置：%s；单张预期 12 秒，本批约 %.0f 轮 → 预计 %.0f 秒'
            % ('自动' if not workers else str(workers), -(-len(lst) // wk),
               12 * (-(-len(lst) // wk))))
        setdef(status='取地址中', total=len(lst), prog=0)
        # 把这个已换票的会话存进 S：后续「补全未取到地址」(fetch_all_rest) 直接复用它
        S['sess'] = s
        S['all'] = alllst
        S['cids'] = [c['certificateID'] for c in lst]
        t_fl = time.time()
        rows = fetch_links(s, lst, wk, tmo, retries, pool=pool, pool_threads=pool_ths)
        dbg('取地址阶段 %.2fs（含预热等待）' % (time.time() - t_fl))
        S['rows'] = rows
        ok = 0
        if rows:
            ok = sum(1 for r in rows if r['地址'])
        log('全部完成：%d 本，取到地址 %d 条，总耗时 %.1fs' % (len(rows), ok, time.time() - t_all))
        setdef(running=False, done=True, ok=True, status='完成', links=rows,
               msg='共 %d 条，取到地址 %d 条' % (len(rows), ok))
        _diag(s, lst)
    except Exception as e:
        import traceback as _tb
        tb = _tb.format_exc().strip().splitlines()
        log('异常：%s: %s' % (type(e).__name__, e))
        for ln in tb[-4:]:
            dbg('  ' + ln.strip()[:160])
        setdef(running=False, done=True, ok=False, msg='运行异常：%s' % type(e).__name__)


def clear_login_state():
    """清掉本地所有登录痕迹：会话、cookie 缓存、浏览器 profile，方便从零测试"""
    try:
        CANCEL.set()
    except Exception:
        pass
    time.sleep(0.3)
    for pr in list(BROWSERS):
        try:
            pr.terminate()
        except Exception:
            pass
    BROWSERS.clear()
    time.sleep(1.2)
    removed = []
    for fn in (_lic_cache_file(),
               os.path.join(os.environ.get('TEMP', '.'), 'hnzw_lic_cookies.json')):
        try:
            if os.path.exists(fn):
                os.remove(fn)
                removed.append(os.path.basename(fn))
        except Exception:
            pass
    for name in ('hnzw_edge_lic', 'hnzw_edge_prof'):
        d = os.path.join(os.environ.get('TEMP', '.'), name)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
            if not os.path.isdir(d):
                removed.append(name)
    with LOCK:
        S.update(sess=None, all=[], cids=[], rows=[], links=[], qr_png=b'',
                 need_face=False, qr_tip='', running=False, done=False, ok=False,
                 status='已清除登录状态', prog=0, total=0,
                 msg='登录状态已清除，可以重新登录测试', logs=[])
        S['qr_ver'] = S.get('qr_ver', 0) + 1
    log('已清除登录状态' + ('（%s）' % '、'.join(removed) if removed else ''))


def fetch_all_rest():
    """忽略条数限制：把账号下没取到地址的证照补全"""
    s = S.get('sess')
    allc = S.get('all') or []
    if not s or not allc:
        log('没有可用的登录会话，请先登录一次再点「全部获取」')
        setdef(msg='需要先登录')
        return
    byno = {}
    for r in (S.get('links') or []):
        try:
            byno[int(r.get('序号'))] = r
        except Exception:
            pass
    need = []
    for i, c in enumerate(allc, 1):
        if not (byno.get(i) or {}).get('地址'):
            need.append((i, c))
    if not need:
        log('全部 %d 条地址都已在表里，无需补取' % len(allc))
        setdef(msg='全部已取到', done=True, running=False)
        return
    CANCEL.clear()
    setdef(running=True, done=False, ok=True, status='补充取地址中',
           total=len(need), prog=0, need_face=False)
    log('补取 %d 条未取到的证照（忽略条数限制，账号下共 %d 条）' % (len(need), len(allc)))
    got = fetch_links(s, [c for _, c in need], S.get('workers') or 0,
                      S.get('tmo', 18), S.get('retries', 3))
    for (no, _c), r in zip(need, got):
        r['序号'] = no
        byno[no] = r
    merged = [byno[k] for k in sorted(byno)]
    S['links'] = merged
    ok = sum(1 for r in merged if r.get('地址'))
    if ok < len(merged):
        log('⚠ 仍有 %d 条没取到。人脸核验有实效，可能需要重新登录后再试'
            % (len(merged) - ok))
    setdef(running=False, done=True, ok=True, status='完成', links=merged,
           msg='共 %d 条，取到地址 %d 条' % (len(merged), ok))


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>河南证照地址获取</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:"Microsoft YaHei UI","Segoe UI",system-ui;background:#eef2f7;color:#1e2a35}
.wrap{max-width:1560px;margin:20px auto;padding:0 16px}
.main{display:flex;gap:14px;align-items:flex-start}
.col-left{flex:1;min-width:0}
.logcard{width:420px;flex:0 0 420px;position:sticky;top:16px}
.loghd{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;font-weight:600;font-size:14px}
@media(max-width:1200px){.main{display:block}.logcard{width:auto;flex:none;position:static}}
.card{background:#fff;border-radius:12px;box-shadow:0 2px 10px rgba(20,40,70,.08);padding:18px 20px;margin-bottom:14px}
h1{font-size:19px;margin:0 0 4px}
.sub{color:#7b8896;font-size:12.5px;margin-bottom:14px}
.row{display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap}
label{width:76px;text-align:right;color:#516070;font-size:13.5px;flex:0 0 76px}
input{flex:1;min-width:200px;padding:9px 11px;border:1px solid #cfd9e4;border-radius:8px;font-size:14px;outline:none}
input:focus{border-color:#1a73e8;box-shadow:0 0 0 3px rgba(26,115,232,.12)}
button{border:0;border-radius:8px;padding:9px 18px;font-size:14px;cursor:pointer;font-family:inherit}
.primary{background:#1a73e8;color:#fff;font-weight:600}.primary:disabled{background:#a9c4e8;cursor:not-allowed}
.ghost{background:#eef2f7;color:#3c4b5a}.ghost:hover{background:#e3eaf3}
.bar{height:8px;background:#e6ecf4;border-radius:6px;overflow:hidden;margin-top:6px}
.bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,#1a73e8,#4c9bfd);transition:width .3s}
#stat{font-size:13px;color:#516070}
#log{background:#0f1419;color:#c8d2dc;border-radius:10px;padding:12px;height:calc(100vh - 150px);min-height:420px;overflow:auto;font:12.5px/1.65 Consolas,Menlo,monospace;white-space:pre-wrap}
#log .ok{color:#5fe08a}#log .err{color:#ff7b72}
#face{display:none;text-align:center;border-top:1px dashed #dbe3ec;margin-top:12px;padding-top:12px}
#face img{width:290px;height:290px;background:#fff;border-radius:10px;border:1px solid #e3eaf3;padding:6px}
#face .tip{font-size:13px;color:#516070;margin-bottom:8px}
.pill{display:inline-block;padding:2px 9px;border-radius:20px;font-size:12px;background:#eaf1fb;color:#1a73e8}
table{width:100%;border-collapse:collapse}
th,td{padding:8px 9px;font-size:12.5px;border-bottom:1px solid #edf1f6;text-align:left;vertical-align:top}
th{background:#f2f6fb;color:#41505f;white-space:nowrap}
td.mono{font-family:Consolas,monospace;font-size:11.5px;color:#5b6b7a}
a{color:#1a73e8;text-decoration:none;font-weight:600}a:hover{text-decoration:underline}
.mini{border:1px solid #cfdae7;background:#fff;color:#3c4b5a;border-radius:6px;padding:2px 8px;font-size:12px;margin-left:6px}
label.inl{width:auto;flex:0 0 auto;text-align:left;display:flex;align-items:center;gap:6px;color:#3c4b5a}
label.inl input[type=checkbox],label.inl input[type=radio]{flex:0 0 auto;width:16px;height:16px;min-width:0;margin:0;padding:0}
input.num{width:88px;flex:0 0 88px;text-align:center}
input.num3{width:62px;flex:0 0 62px;min-width:0;text-align:center;padding:7px 6px}
.mask{display:none;position:fixed;inset:0;background:rgba(12,22,38,.42);z-index:60;align-items:center;justify-content:center}
.mask.on{display:flex}
.dlg{background:#fff;border-radius:14px;padding:20px 22px;width:480px;max-width:92vw;box-shadow:0 16px 48px rgba(10,25,50,.28)}
.dlghd{font-weight:600;font-size:16px;margin-bottom:4px}
.dlgsub{color:#7b8896;font-size:12.5px;margin-bottom:14px}
.dlgrow{display:flex;align-items:center;gap:10px;margin-bottom:11px}
.dlgrow label{width:52px;flex:0 0 52px;text-align:right;color:#516070;font-size:13.5px}
.dlgrow input{width:92px;flex:0 0 92px;min-width:0;text-align:center;padding:8px 8px}
.dlgrow .hint2{flex:1;line-height:1.4}
.dlgft{display:flex;justify-content:flex-end;gap:10px;margin-top:16px}
.hint2{font-size:12.5px;color:#7b8896}
.kindwrap{display:flex;gap:56px;align-items:flex-start;flex-wrap:wrap;flex:1;min-width:0}
.kindcol{display:flex;flex-direction:column;gap:11px;min-width:140px}
.kindcol .inl{margin:0}
</style></head><body>
<div class="wrap">
  <div class="main">
    <div class="col-left">
  <div class="card">
    <h1>河南证照地址获取</h1>
    <div class="sub">输入身份证号和密码 → 需要时用「豫事办」扫码 → 输出每张证照的真实地址，自己点开或复制走</div>
    <div class="row" style="align-items:flex-start"><label style="padding-top:6px">登录方式</label>
      <div class="kindwrap">
        <div class="kindcol">
          <label class="inl"><input type="radio" name="kind" value="personal" checked onchange="modechg()"> 个人登录</label>
          <label class="inl"><input type="radio" name="kind" value="wx" onchange="modechg()"> 个人微信扫码</label>
        </div>
        <div class="kindcol">
          <label class="inl"><input type="radio" name="kind" value="corp" onchange="modechg()"> 企业登录</label>
          <label class="inl"><input type="radio" name="kind" value="license" onchange="modechg()"> 电子营业执照</label>
        </div>
      </div>
    </div>
    <div class="row" id="rowacc"><label>账号</label><input id="acc" placeholder="18 位身份证号" autocomplete="off"></div>
    <div class="row" id="rowpwd"><label>密码</label><input id="pwd" type="password" placeholder="登录密码">
      <button class="ghost" onclick="tp()">显示</button></div>
    <div class="row"><label>数量</label>
      <label class="inl"><input type="checkbox" id="limOn" checked> 只获取前</label>
      <input id="limNum" type="number" value="5" min="1" max="500" class="num">
      <span class="hint2">条证照（不勾选则全部获取）</span></div>
    <div class="row"><label>参数</label>
      <button id="cfgbtn" class="ghost" onclick="openCfg()">⚙ 取地址参数</button>
      <span class="hint2" id="cfgsum">线程 自动 · 超时 18 秒 · 重试 3 次</span></div>
    <div class="row" style="margin-bottom:0">
      <label></label>
      <button id="btn" class="primary" onclick="start()">获取地址</button>
      <button id="allbtn" class="ghost" onclick="fetchAllRest()">全部获取</button>
      <button id="cbtn" class="ghost" onclick="cancel()" disabled>取消</button>
      <button id="clrbtn" class="ghost" onclick="clearLogin()">清除登录状态</button>
      <span id="stat">就绪</span>
      <button class="mini" style="margin-left:auto" onclick="copyAll()">复制全部地址</button>
    </div>
    <div class="bar"><i id="pb"></i></div>
    <div id="face">
      <div class="tip"><span class="pill" id="qpill">二维码</span> <span id="qtip">请用手机扫码</span></div>
      <img id="qri" src=""><div style="font-size:12px;color:#8b98a6;margin-top:6px">本页显示的即为登录/核验二维码，扫当前这张</div>
    </div>
  </div>

  <div id="cfgm" class="mask">
    <div class="dlg">
      <div class="dlghd">取地址参数</div>
      <div class="dlgsub">改完点「保存为默认」，下次打开还是这套值</div>
      <div class="dlgrow"><label>线程</label><input id="wkNum" type="number" value="0" min="0" max="32">
        <span class="hint2">0 = 按条数自动（4~16），最多 32</span></div>
      <div class="dlgrow"><label>超时</label><input id="toNum" type="number" value="18" min="5" max="120">
        <span class="hint2">秒，单次请求读取上限（建议 15~25）</span></div>
      <div class="dlgrow"><label>重试</label><input id="rtNum" type="number" value="3" min="1" max="6">
        <span class="hint2">次，首次失败后最多再试几次</span></div>
      <div class="dlgft">
        <button class="ghost" onclick="closeCfg()">关闭</button>
        <button class="primary" onclick="saveCfg()">保存为默认</button>
      </div>
    </div>
  </div>

      <div class="card" id="rescard" style="display:none">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <b style="font-size:15px">证照地址</b><span id="rcount" class="sub" style="margin:0"></span>
        </div>
        <table><thead><tr><th>#</th><th>证照类型</th><th>证照编号</th><th>发证日期</th><th>地址</th></tr></thead>
        <tbody id="rows"></tbody></table>
      </div>
    </div>
    <div class="card logcard">
  <div class="loghd"><span>运行日志</span><button class="mini" onclick="copyLog(this)">复制日志</button></div>
  <div id="log">等待开始…</div>
</div>
  </div>
</div>
<script>
let since=0,qv=-1,all=[],lastLen=0,lastKey='';
let CFG={workers:0,timeout:18,retries:3};
function cfgSum(){
  document.getElementById('cfgsum').textContent='线程 '+(CFG.workers>0?CFG.workers:'自动')
    +' · 超时 '+CFG.timeout+' 秒 · 重试 '+CFG.retries+' 次';
}
function fillCfg(){
  document.getElementById('wkNum').value=CFG.workers;
  document.getElementById('toNum').value=CFG.timeout;
  document.getElementById('rtNum').value=CFG.retries;
  cfgSum();
}
async function loadCfg(){
  try{
    const r=await fetch('/api/params');const j=await r.json();
    if(j&&j.ok&&j.params){CFG=j.params;}
  }catch(e){}
  fillCfg();
}
function openCfg(){fillCfg();document.getElementById('cfgm').classList.add('on');}
function closeCfg(){document.getElementById('cfgm').classList.remove('on');}
async function saveCfg(){
  const w=parseInt(document.getElementById('wkNum').value,10);
  const t=parseInt(document.getElementById('toNum').value,10);
  const r=parseInt(document.getElementById('rtNum').value,10);
  if(isNaN(w)||w<0||w>32){alert('线程请填 0~32（0 = 自动）');return;}
  if(isNaN(t)||t<5||t>120){alert('超时请填 5~120 秒');return;}
  if(isNaN(r)||r<1||r>6){alert('重试请填 1~6 次');return;}
  const resp=await fetch('/api/params',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({workers:w,timeout:t,retries:r})});
  const j=await resp.json();
  if(!j.ok){alert(j.msg||'保存失败');return;}
  CFG={workers:w,timeout:t,retries:r};
  cfgSum();closeCfg();
}
function tp(){const p=document.getElementById('pwd');p.type=p.type==='password'?'text':'password';}
function modechg(){
  const m=document.querySelector('input[name=kind]:checked').value;
  const corp=(m==='corp');
  const scan=(m==='wx'||m==='license');
  document.getElementById('rowacc').style.display=scan?'none':'';
  document.getElementById('rowpwd').style.display=scan?'none':'';
  document.getElementById('acc').placeholder=corp?'企业账号（登录名）':'18 位身份证号';
}
async function openOut(){await fetch('/api/openout');}
async function cancel(){await fetch('/api/cancel',{method:'POST'});}
async function copyLog(btn){
  const lines=Array.from(document.querySelectorAll('#log div')).map(function(d){return d.textContent;});
  const txt=lines.join('\n')||document.getElementById('log').textContent||'';
  const old=btn?btn.textContent:'复制日志';
  try{
    await navigator.clipboard.writeText(txt);
  }catch(e){
    const ta=document.createElement('textarea');
    ta.value=txt;ta.style.position='fixed';ta.style.left='-9999px';
    document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}catch(e2){}
    ta.remove();
  }
  if(btn){btn.textContent='已复制 '+lines.length+' 行';setTimeout(function(){btn.textContent=old;},1600);}
}
async function clearLogin(){
  if(!confirm('清除本地登录状态？缓存和浏览器会话都会清掉，下次需要重新登录/扫码。'))return;
  const b=document.getElementById('clrbtn');
  b.disabled=true;b.textContent='清除中…';
  try{
    await fetch('/api/logout',{method:'POST'});
    since=0;qv=-1;all=[];lastKey='';lastLen=0;
    document.getElementById('log').innerHTML='';
    document.getElementById('rows').innerHTML='';
    document.getElementById('pb').style.width='0%';
    document.getElementById('face').style.display='none';
    document.getElementById('btn').disabled=false;
    document.getElementById('cbtn').disabled=true;
    document.getElementById('stat').textContent='已清除登录状态';
    const d=document.createElement('div');d.className='ok';
    d.textContent='登录状态已清除，可以重新登录测试';
    document.getElementById('log').appendChild(d);
  }catch(e){alert('清除失败：'+e.message);}
  finally{b.disabled=false;b.textContent='清除登录状态';}
}
async function fetchAllRest(){
  const r=await fetch('/api/all',{method:'POST'});
  const j=await r.json();
  if(!j.ok){alert(j.msg||'无法补取');return;}
  document.getElementById('allbtn').disabled=true;
  setTimeout(function(){document.getElementById('allbtn').disabled=false;},1500);
  poll();
}
async function copyAll(){
  const u=all.filter(x=>x.u).map(x=>x.num+'  '+x.u).join('\n');
  if(!u){alert('还没有地址');return;}
  await navigator.clipboard.writeText(u);alert('已复制 '+all.filter(x=>x.u).length+' 条地址');
}
async function start(){
  const acc=document.getElementById('acc').value.trim();
  const pwd=document.getElementById('pwd').value;
  const mode=document.querySelector('input[name=kind]:checked').value;
  const limOn=document.getElementById('limOn').checked;
  const limNum=parseInt(document.getElementById('limNum').value,10);
  if((mode==='personal'||mode==='corp')&&(!acc||!pwd)){alert('请填写账号和密码');return;}
  if(limOn&&(!limNum||limNum<1)){alert('请填写要获取的条数（正整数）');return;}
  document.getElementById('btn').disabled=true;document.getElementById('cbtn').disabled=false;
  document.getElementById('log').innerHTML='';document.getElementById('rescard').style.display='none';
  since=0;qv=-1;all=[];lastLen=0;
  const r=await fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({account:acc,password:pwd,mode:mode,limit:(limOn?limNum:0),
      workers:CFG.workers,timeout:CFG.timeout,retries:CFG.retries})});
  const j=await r.json();
  if(!j.ok){alert(j.msg||'启动失败');document.getElementById('btn').disabled=false;return;}
  poll();
}
function renderTable(links){
  const tb=document.getElementById('rows');
  all=[];
  document.getElementById('rcount').textContent='共 '+links.length+' 条';
  document.getElementById('rescard').style.display='block';
  tb.innerHTML='';
  links.forEach(function(r){
    const tr=document.createElement('tr');
    const cells=[r.序号,r.证照类型,r.证照编号,r.发证日期];
    cells.forEach(function(c,i){const td=document.createElement('td');if(i===2)td.className='mono';td.textContent=c;tr.appendChild(td);});
    const td=document.createElement('td');
    if(r.地址){
      const a=document.createElement('a');a.href=r.地址;a.target='_blank';a.rel='noreferrer';a.textContent='打开查看';
      const b=document.createElement('button');b.className='mini';b.textContent='下载';
      b.onclick=function(){dl(r.序号,b);};
      td.appendChild(a);td.appendChild(b);
      all.push({num:r.证照编号,u:r.地址});
    }else{td.textContent='未取到';}
    tr.appendChild(td);tb.appendChild(tr);
  });
}
async function dl(n,btn){
  const old=btn?btn.textContent:'下载';
  if(btn){btn.disabled=true;btn.textContent='下载中…';}
  try{
    const r=await fetch('/api/dl?i='+n);
    if(!r.ok){
      let m='下载失败';
      try{const j=await r.json();m=j.msg||m;}catch(e){}
      alert(m);return;
    }
    const blob=await r.blob();
    let fn='cert_'+n;
    try{fn=decodeURIComponent(r.headers.get('X-Filename')||fn);}catch(e){}
    const a=document.createElement('a');
    a.href=URL.createObjectURL(blob);a.download=fn;
    document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(a.href),5000);
  }catch(e){alert('下载异常：'+e.message);}
  finally{if(btn){btn.disabled=false;btn.textContent=old;}}
}
async function poll(){
  try{
    const r=await fetch('/api/state?since='+since+'&t='+Date.now());
    const j=await r.json();
    const box=document.getElementById('log');
    if(j.logs&&j.logs.length){
      for(const line of j.logs){
        const d=document.createElement('div');
        if(line.includes('通过')||line.includes('成功')||line.includes('已取'))d.className='ok';
        if(line.includes('失败')||line.includes('异常')||line.includes('未通过'))d.className='err';
        d.textContent=line;box.appendChild(d);
      }
      since=j.since;box.scrollTop=box.scrollHeight;
    }
    document.getElementById('stat').textContent=j.status+(j.total?('  '+j.prog+'/'+j.total):'');
    document.getElementById('pb').style.width=(j.total?Math.round(j.prog/j.total*100):0)+'%';
    document.getElementById('face').style.display=j.need_face?'block':'none';
    if(j.need_face&&j.qr_tip){document.getElementById('qtip').textContent=j.qr_tip;}
    if(j.need_face&&j.qr_ver!==qv){qv=j.qr_ver;document.getElementById('qri').src='/api/qr?v='+qv;}
    if(j.links){
      const key=j.links.map(function(x){return (x.地址||'')+'#'+x.序号;}).join('|');
      if(key!==lastKey){lastKey=key;renderTable(j.links);}
    }
    if(j.done){
      document.getElementById('btn').disabled=false;document.getElementById('cbtn').disabled=true;
      document.getElementById('face').style.display='none';
      if(j.msg){const d=document.createElement('div');d.className=j.ok?'ok':'err';d.textContent=j.msg;box.appendChild(d);box.scrollTop=box.scrollHeight;}
      return;
    }
  }catch(e){}
  setTimeout(poll,900);
}
(async()=>{
  const r=await fetch('/api/state?since=0');const j=await r.json();
  since=j.since;
  modechg();
  await loadCfg();
})();
</script></body></html>"""


class Hd(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == '/':
            b = PAGE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == '/api/state':
            since = int((qs.get('since') or ['0'])[0] or 0)
            with LOCK:
                logs = S['logs'][since:]
                data = {'running': S['running'], 'done': S['done'], 'ok': S['ok'], 'msg': S['msg'],
                        'status': S['status'], 'prog': S['prog'], 'total': S['total'],
                        'qr_ver': S['qr_ver'], 'need_face': S['need_face'], 'qr_tip': S.get('qr_tip', ''),
                        'out': S['out'] or desk_out(), 'links': S['links'],
                        'logs': logs, 'since': since + len(logs)}
            self._json(data)
        elif u.path == '/api/qr':
            with LOCK:
                b = S['qr_png']
            if not b:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == '/api/openout':
            d = S.get('out') or desk_out()
            if os.path.isdir(d) and hasattr(os, 'startfile'):
                os.startfile(d)
            self._json({'ok': True, 'dir': d})
        elif u.path == '/api/params':
            self._json({'ok': True, 'params': load_params()})
        elif u.path == '/api/dl':
            self._download(qs)
        else:
            self._json({'ok': False, 'msg': 'not found'}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else b'{}'
        if u.path == '/api/start':
            try:
                d = json.loads(body.decode('utf-8'))
            except Exception:
                self._json({'ok': False, 'msg': '参数错误'})
                return
            if S['running']:
                self._json({'ok': False, 'msg': '已有任务在跑'})
                return
            acc = (d.get('account') or '').strip()
            pwd = d.get('password') or ''
            out = (d.get('out') or '').strip() or desk_out()
            mode = str(d.get('mode') or d.get('kind') or 'personal').lower()
            if mode not in ('personal', 'corp', 'wx', 'license'):
                mode = 'personal'
            try:
                limit = int(d.get('limit') or 0)
            except Exception:
                limit = 0

            def _num(key, dflt, lo, hi):
                try:
                    v = int(d.get(key))
                except Exception:
                    v = dflt
                return max(lo, min(hi, v))

            dft = load_params()
            workers = _num('workers', dft['workers'], 0, 32)
            tmo = _num('timeout', dft['timeout'], 5, 120)
            retries = _num('retries', dft['retries'], 1, 6)
            if mode in ('personal', 'corp') and (not acc or not pwd):
                self._json({'ok': False, 'msg': '请填写账号和密码'})
                return
            with LOCK:
                S.update(running=True, done=False, ok=False, msg='', logs=[], prog=0, total=0,
                         qr_ver=0, qr_png=b'', need_face=False, status='启动中', out=out, links=[],
                         sess=None, cids=[], rows=[], qr_tip='',
                         workers=workers, tmo=tmo, retries=retries)
            CANCEL.clear()
            threading.Thread(target=task, args=(acc, pwd, out, limit, mode,
                                                workers, tmo, retries), daemon=True).start()
            self._json({'ok': True})
        elif u.path == '/api/logout':
            threading.Thread(target=clear_login_state, daemon=True).start()
            self._json({'ok': True})
        elif u.path == '/api/params':
            try:
                d = json.loads(body.decode('utf-8'))
            except Exception:
                self._json({'ok': False, 'msg': '参数错误'})
                return

            def _g(key, dflt, lo, hi):
                try:
                    v = int(d.get(key))
                except Exception:
                    v = dflt
                return max(lo, min(hi, v))

            cur = load_params()
            p = {'workers': _g('workers', cur['workers'], 0, 32),
                 'timeout': _g('timeout', cur['timeout'], 5, 120),
                 'retries': _g('retries', cur['retries'], 1, 6)}
            if save_params(p):
                self._json({'ok': True, 'params': p})
            else:
                self._json({'ok': False, 'msg': '写不进 params.json（程序目录可能只读）'})
        elif u.path == '/api/all':
            if S.get('running'):
                self._json({'ok': False, 'msg': '当前任务还没结束'})
                return
            if not S.get('sess') or not S.get('all'):
                self._json({'ok': False, 'msg': '请先登录获取一次，再补取'})
                return
            threading.Thread(target=fetch_all_rest, daemon=True).start()
            self._json({'ok': True})
        elif u.path == '/api/cancel':
            CANCEL.set()
            self._json({'ok': True})
        else:
            self._json({'ok': False, 'msg': 'not found'}, 404)

    def _download(self, qs):
        """把证照文件取回来直接以附件形式给浏览器下载"""
        try:
            idx = int((qs.get('i') or ['0'])[0]) - 1
        except Exception:
            idx = -1
        sess, cids, rows = S.get('sess'), S.get('cids') or [], S.get('rows') or []
        if not sess or idx < 0 or idx >= len(cids):
            self._json({'ok': False, 'msg': '没有可下载的记录，请先获取一次'}, 400)
            return
        cid = cids[idx]
        row = rows[idx] if idx < len(rows) else {}
        raw, err = None, ''
        for attempt in range(3):
            try:
                j = sess.post(T.W + '/web/certificate/base64File',
                              json={'certificateId': cid}, timeout=90).json()
                arr = j.get('data') or []
                if arr and arr[0].get('base64'):
                    raw = base64.b64decode(arr[0]['base64'])
                    break
                err = '%s %s' % (j.get('code'), str(j.get('message'))[:30])
            except Exception as e:
                err = type(e).__name__
            time.sleep(1.5)
        if not raw:
            msg = '下载失败：' + (err or '无内容')
            if '201' in err or '人脸' in err:
                msg = '下载失败：人脸核验已过期，请重新扫码后再下载'
            self._json({'ok': False, 'msg': msg}, 502)
            return
        ext = '.ofd' if raw[:2] == b'PK' else ('.pdf' if raw[:4] == b'%PDF' else '.bin')
        safe = re.sub(r'[\\/:*?"<>|（）()]', '_', str(row.get('证照编号') or 'cert'))
        fn = '%02d_%s%s' % (idx + 1, safe[:40], ext)
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Content-Disposition',
                             "attachment; filename=\"cert%s\"; filename*=UTF-8''%s" % (ext, quote(fn)))
            self.send_header('X-Filename', quote(fn))
            self.end_headers()
            self.wfile.write(raw)
        except Exception:
            pass


def find_running():
    """已有实例就直接复用，避免双击多次开出好几个空服务"""
    import urllib.request
    for p in range(8765, 8777):
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/api/state?since=0' % p, timeout=0.6) as r:
                if r.status != 200:
                    continue
                d = json.loads(r.read().decode('utf-8'))
                if isinstance(d, dict) and 'status' in d and 'links' in d:
                    return p
        except Exception:
            continue
    return None


def main():
    global PORT, TRACE_FP
    runp = find_running()
    if runp:
        url = 'http://127.0.0.1:%d/' % runp
        print('程序已经在运行，正在打开页面：%s' % url)
        webbrowser.open(url)
        time.sleep(1.5)
        return
    logdir = os.path.join(HERE, 'logs')
    try:
        os.makedirs(logdir, exist_ok=True)
        TRACE_FP = open(os.path.join(logdir, 'trace_%s.jsonl' % time.strftime('%Y%m%d_%H%M%S')),
                        'w', encoding='utf-8')
        trace('boot', {'port_try': PORT, 'here': HERE})
    except Exception as e:
        TRACE_FP = None
        print('记录文件创建失败：%s' % e)
    for p in range(PORT, PORT + 12):
        try:
            srv = ThreadingHTTPServer((BIND, p), Hd)
            PORT = p
            break
        except OSError:
            continue
    else:
        print('没有可用端口')
        time.sleep(3)
        sys.exit(1)
    url = 'http://127.0.0.1:%d/' % PORT
    print('=' * 56)
    print(' 河南证照地址获取 · 已启动')
    print(' 页面地址: %s' % url)
    if TRACE_FP:
        print(' 分析记录: %s' % TRACE_FP.name)
    print(' 浏览器没自动打开的话，手动访问上面这个地址')
    print(' 关闭本窗口即退出')
    print('=' * 56)
    # 只有本机监听时才自动开浏览器；容器/服务器上没必要也开不了
    if BIND in ('127.0.0.1', 'localhost') and os.environ.get('NO_BROWSER') != '1':
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        except Exception:
            pass


if __name__ == '__main__':
    main()
