# -*- coding: utf-8 -*-
"""河南政务服务网 证照获取客户端 —— 登录模块（实测迭代中）

本文件只负责三件事（其余都在 hnzwfw_web.py）：
    1) 账号密码登录前的滑块验证码：gen_captcha 取图 → solve_gap 本地算缺口 → check_captcha 提交；
    2) 账号密码 RSA 加密（公钥在 pubkey.txt）并提交 login；
    3) establish_space(s, lg)：用登录返回的票据走 reviceTicket 换票，把业务会话 cookie 写进 s。
★ 登录成功 ≠ 已过人脸核验：本文件不包含扫码/人脸相关接口，
  「业务接口回 201 后要本人扫码做人脸核验」的流程在 hnzwfw_web.py 的 do_face() 里。
"""
import base64, json, time, random, re, datetime, os, sys
import requests, urllib3, cv2, numpy as np
from Crypto.PublicKey import RSA
from Crypto.Cipher import PKCS1_v1_5
urllib3.disable_warnings()

BASE = 'https://login.hnzwfw.gov.cn'


def _res_dir():
    """资源目录：源码运行是文件所在目录，PyInstaller 单文件运行时是解包目录"""
    if getattr(sys, '_MEIPASS', None):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


PUBKEY = open(os.path.join(_res_dir(), 'pubkey.txt')).read().strip()
BACKURL = 'https://www.hnzwfw.gov.cn/hnzwfw/auth/reviceTicket?targetUrl=aHR0cHM6Ly93d3cuaG56d2Z3Lmdvdi5jbi8='

def rsa_enc(text):
    key = RSA.import_key(base64.b64decode(PUBKEY))
    c = PKCS1_v1_5.new(key)
    return base64.b64encode(c.encrypt(text.encode())).decode()

def new_session():
    s = requests.Session(); s.verify = False
    s.headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36',
                      'Referer': BASE + '/login/index', 'Origin': BASE})
    return s

def gen_captcha(s):
    r = s.get(BASE + '/tacs-uc/captcha/gen?type=RANDOM', timeout=25)
    j = r.json()
    return j['id'], j['captcha']

def solve_gap(cap):
    bg = cv2.imdecode(np.frombuffer(base64.b64decode(cap['backgroundImage'].split(',', 1)[1]), np.uint8), cv2.IMREAD_COLOR)
    tpl = cv2.imdecode(np.frombuffer(base64.b64decode(cap['templateImage'].split(',', 1)[1]), np.uint8), cv2.IMREAD_UNCHANGED)
    alpha = tpl[:, :, 3]
    ys, xs = np.where(alpha > 128)
    x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
    piece_mask = (alpha[y0:y1+1, x0:x1+1] > 128).astype(np.uint8) * 255
    bg_gray = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
    bg_edge = cv2.Canny(bg_gray, 100, 200)
    piece_edge = cv2.Canny(piece_mask, 100, 200)
    res = cv2.matchTemplate(bg_edge, piece_edge, cv2.TM_CCOEFF_NORMED)
    _, mx, _, loc = cv2.minMaxLoc(res)
    gap_x = loc[0]
    return gap_x, mx, bg.shape, (x0, y0)

def build_track(dist):
    """模拟人手拖动：加速-减速-微过冲-回稳"""
    track = []
    t = 0
    track.append({'x': 0, 'y': 0, 't': t, 'type': 'down'})
    duration = random.randint(600, 950)
    n = random.randint(28, 40)
    overshoot = dist + random.randint(4, 9)
    for i in range(1, n + 1):
        p = i / n
        # ease-out cubic 到 overshoot，最后回落到 dist
        if p < 0.8:
            x = overshoot * (1 - (1 - p / 0.8) ** 3)
        else:
            q = (p - 0.8) / 0.2
            x = overshoot + (dist - overshoot) * q
        t += random.randint(12, 30)
        track.append({'x': round(x, 1), 'y': round(random.uniform(-2, 2), 1), 't': t, 'type': 'move'})
    track.append({'x': dist, 'y': 0, 't': t + random.randint(20, 60), 'type': 'up'})
    return track, t

def check_captcha(s, cid, cap, dist):
    track, dur = build_track(dist)
    total = track[-1]['t']          # 与最后一个事件对齐，避免时间轴自相矛盾
    now = datetime.datetime.now()
    start = now - datetime.timedelta(milliseconds=total)
    payload = {
        'id': cid,
        'data': {
            'bgImageWidth': cap['backgroundImageWidth'],
            'bgImageHeight': cap['backgroundImageHeight'],
            'sliderImageWidth': cap['templateImageWidth'],
            'sliderImageHeight': cap['templateImageHeight'],
            'startSlidingTime': start.isoformat(timespec='milliseconds'),
            'endSlidingTime': now.isoformat(timespec='milliseconds'),
            'trackList': track,
        },
    }
    r = s.post(BASE + '/tacs-uc/captcha/check', json=payload, timeout=25,
               headers={'Content-Type': 'application/json;charset=UTF-8'})
    return r.json()

def login(s, account, password, code, cid, kind='personal'):
    """kind=personal 个人登录；kind=corp 企业（法人）登录"""
    enc_no, enc_pwd = rsa_enc(account), rsa_enc(password)
    if kind == 'corp':
        data = {'loginNo': enc_no, 'loginPwd': enc_pwd,
                'validateCode': code, 'captchaId': cid, 'backUrl': BACKURL}
        r = s.post(BASE + '/tacs-uc/corp/login/corporate', data=data, timeout=25)
    else:
        data = {'loginNo': enc_no, 'loginPwd': enc_pwd,
                'code': code, 'captchaId': cid, 'backUrl': BACKURL}
        r = s.post(BASE + '/tacs-uc/naturalMan/loginNo', data=data, timeout=25)
    return r.json()

def login_with_retry(s, account, password, tries=6, verbose=False, kind='personal'):
    """自动过滑块+登录，失败重试。返回 (login_json, session)"""
    last = None
    for i in range(tries):
        try:
            cid, cap = gen_captcha(s)
            gap, sc, sh, off = solve_gap(cap)
            max_gap = int(cap['backgroundImageWidth']) - int(cap['templateImageWidth'])
            dist = gap - int(off[0])
            if not (0 <= gap <= max_gap) or not (5 <= dist <= max_gap):
                # 匹配跑到边界外，必然是假解，直接换一张图重来
                if verbose:
                    print(f'  try{i} gap={gap} dist={dist} score={sc:.2f} OUT_OF_RANGE')
                last = {'err': 'out_of_range'}
                continue
            ck = check_captcha(s, cid, cap, dist)
            if verbose:
                print(f'  try{i} gap={gap} dist={dist} score={sc:.2f} check={ck.get("code")}')
            if str(ck.get('code')) != '200':
                last = ck; continue
            code = (ck.get('data') or {}).get('id', '')
            lg = login(s, account, password, code, cid, kind=kind)
            if str(lg.get('code')) == '90000':
                return lg, s
            last = lg
        except Exception as e:
            last = {'err': str(e)}
    return last, s


def establish_space(s, lg):
    """跟随 ticket 建立 henanspace 会话（个人登录 data 是字符串，企业登录是含 skipUrl 的对象）
    微信扫码登录只返回裸 ticket（hex），需要自己拼 reviceTicket 换会话。
    这里只要 cookie，不下载中间页面的 HTML：stream=True + 读完关掉，省掉几十 KB 传输。"""
    d = lg.get('data')
    if isinstance(d, dict):
        url = d.get('skipUrl') or d.get('url') or ''
    else:
        url = d
    url = '' if url is None else str(url)
    if url and not url.startswith('http') and re.match(r'^[0-9a-fA-F]{16,128}$', url):
        url = ('https://www.hnzwfw.gov.cn/hnzwfw/auth/reviceTicket'
               '?targetUrl=aHR0cHM6Ly93d3cuaG56d2Z3Lmdvdi5jbi8=&ticket=%s&code=90000' % url)
    if not url or not url.startswith('http'):
        return None
    r = s.get(url, timeout=(5, 20), allow_redirects=True, stream=True)
    try:
        r.close()
    except Exception:
        pass
    s.headers.update({'Client-Type': 'PC', 'Content-Type': 'application/json;charset=UTF-8'})
    return r


if __name__ == '__main__':
    # 登录模块，单独运行仅做自检；账号密码请走 hnzwfw_web.py 界面输入
    print('这是登录模块（滑块识别 + RSA + 换票）。')
    print('正常使用请运行 hnzwfw_web.py，在页面里输入身份证号和密码。')
