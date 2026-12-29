# -*- coding: utf-8 -*-
"""
河南政务服务网 · 个人证照批量获取工具（功能重建版 · 源码供测试，未打包 exe）

【本文件现在的身份】业务网接口的薄封装，被 hnzwfw_web.py / hnzwfw_gui.py import（import ... as T）：
    T.W             站点前缀 https://www.hnzwfw.gov.cn/henanspace
    T.api_headers() 业务接口公共请求头（含 Client-Type / FaceReVerification 等）
    T.fetch_list(s) 拉证照列表；返回 code=201 表示该会话需要先做人脸核验
本文件里的 face_flow() 是早期命令行版的人脸流程，已经过时；
要改扫码/人脸逻辑，以 hnzwfw_web.py 的 do_face() 为准（界面/主流程都走那边）。

旧说明：流程：自动登录(滑块+RSA) -> 换票建立空间会话 -> 人脸验证(豫事办扫码,本人) -> 趁人脸时效批量下载证照+预览图+清单

用法：
  python hnzwfw_cert_tool.py                 # 一条龙：登录->(如需)扫码->下载全部到 桌面\我的证照
  python hnzwfw_cert_tool.py --list-only     # 只拉列表不下载
  python hnzwfw_cert_tool.py --out D:\证照    # 指定输出目录
  python hnzwfw_cert_tool.py --face-timeout 240
账号密码：config.json（首次自动生成，请自行修改）。
依赖：pip install requests pycryptodome opencv-python-headless numpy pillow qrcode
注意：人脸强认证为服务器侧短时效，扫码通过后请尽快完成下载；过期重扫即可。
"""
import os, sys, json, time, base64, re, glob, zipfile, argparse, pickle
import requests
import hnzwfw_client as H

HERE = (os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, 'frozen', False)
        else os.path.dirname(os.path.abspath(__file__)))
CFG = os.path.join(HERE, 'config.json')
COOKIES = os.path.join(HERE, 'cookies.pkl')
W = 'https://www.hnzwfw.gov.cn/henanspace'
CERT_PAGE = 'https://www.hnzwfw.gov.cn/userspace/space-hnzwfw-gov/main/woDeZhengZhao/personal/myCertificate/licenseMaterial'
H.BACKURL = 'https://www.hnzwfw.gov.cn/henanspace/web/login/receiveTicket?targetUrl=' + CERT_PAGE


def load_cfg():
    if not os.path.exists(CFG):
        json.dump({'account': '', 'password': ''}, open(CFG, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        print('已生成 config.json，请填写账号密码后重跑'); sys.exit(1)
    c = json.load(open(CFG, encoding='utf-8'))
    if not c.get('account') or not c.get('password'):
        print('请在 config.json 填写账号密码'); sys.exit(1)
    return c


def save_cookies(s):
    pickle.dump(s.cookies, open(COOKIES, 'wb'))


def api_headers():
    return {'Client-Type': 'PC', 'FaceReVerification': '1',
            'Content-Type': 'application/json;charset=UTF-8',
            'Origin': 'https://www.hnzwfw.gov.cn', 'Referer': CERT_PAGE,
            'Accept': 'application/json, text/plain, */*'}


def do_login():
    cfg = load_cfg()
    s = H.new_session()
    s.get(H.BASE + '/login/index', timeout=25)
    lg, s = H.login_with_retry(s, cfg['account'], cfg['password'], verbose=True)
    if str(lg.get('code')) != '90000':
        print('登录失败:', lg); sys.exit(1)
    H.establish_space(s, lg)
    s.headers.update(api_headers())
    save_cookies(s)
    print('[OK] 登录+换票成功')
    return s


def fetch_list(s):
    r = s.post(W + '/web/certificate/list', json={'pageNum': 1, 'pageSize': 500}, timeout=40)
    return r.json()


def face_flow(s, timeout):
    r = s.get(W + '/web/login/getQrCode', timeout=30)
    j = r.json()
    qr = (j.get('data') or {}).get('qrCode')
    if not qr:
        print('取人脸二维码失败:', j); return False
    import qrcode
    content = qr if isinstance(qr, str) else json.dumps(qr, ensure_ascii=False)
    p = os.path.join(HERE, 'face_qr.png')
    qrcode.make(content).save(p)
    print('\n==== 请用【豫事办APP / 豫事办微信小程序】扫码完成人脸 ====')
    print('二维码文件:', p)
    t0 = time.time()
    while time.time() - t0 < timeout:
        cj = s.get(W + '/web/login/checkQrCode', timeout=30).json()
        inner = cj.get('data') or {}
        code = str(inner.get('code'))
        if code == '0':
            print('[OK] 人脸通过'); return True
        print('  等待扫码... data.code=', code, str(inner.get('msg') or '')[:24])
        time.sleep(4)
    print('人脸超时'); return False


def download_all(s, lst, out):
    os.makedirs(out, exist_ok=True)
    pre = os.path.join(out, '预览'); os.makedirs(pre, exist_ok=True)
    manifest = []
    for i, c in enumerate(lst):
        cid = c['certificateID']
        safe = re.sub(r'[\\/:*?"<>|（）()]', '_', c['certificateNumber'])
        exist = glob.glob(os.path.join(out, f"{i+1:02d}_{safe}_*.ofd")) or glob.glob(os.path.join(out, f"{i+1:02d}_{safe}_*.pdf"))
        if exist and os.path.getsize(exist[0]) > 0:
            raw = open(exist[0], 'rb').read(); fn = os.path.basename(exist[0])
        else:
            j = None
            for a in range(4):
                try:
                    j = s.post(W + '/web/certificate/base64File', json={'certificateId': cid}, timeout=90).json(); break
                except Exception as e:
                    print(f'  {i+1} retry{a} {type(e).__name__}'); time.sleep(2)
            data = (j or {}).get('data') or []
            if not data or not data[0].get('base64'):
                print(f'{i+1} {c["certificateNumber"]} 下载失败'); continue
            raw = base64.b64decode(data[0]['base64'])
            ext = '.ofd' if raw[:2] == b'PK' else ('.pdf' if raw[:4] == b'%PDF' else '.bin')
            fn = f"{i+1:02d}_{safe}_{c['certificateType'][:12]}{ext}"
            open(os.path.join(out, fn), 'wb').write(raw)
        # 预览图
        if raw[:2] == b'PK':
            try:
                z = zipfile.ZipFile(__import__('io').BytesIO(raw))
                imgs = [n for n in z.namelist() if re.search(r'Res/.*\.(jpg|jpeg|png)$', n, re.I)]
                if imgs:
                    big = max(imgs, key=lambda n: z.getinfo(n).file_size)
                    open(os.path.join(pre, os.path.splitext(fn)[0] + os.path.splitext(big)[1]), 'wb').write(z.read(big))
            except Exception:
                pass
        manifest.append({'序号': i+1, '证照类型': c['certificateType'], '证照编号': c['certificateNumber'],
                         '发证机关': c['issueDept'], '发证日期': c['issueDate'], '文件': fn, '字节': len(raw)})
        print(f'{i+1:02d} {c["certificateNumber"]} {len(raw)}B OK')
    json.dump(manifest, open(os.path.join(out, '证照清单.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    return manifest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.path.join(os.path.expanduser('~'), 'Desktop', '我的证照'))
    ap.add_argument('--list-only', action='store_true')
    ap.add_argument('--face-timeout', type=int, default=180)
    args = ap.parse_args()
    s = do_login()
    lj = fetch_list(s)
    if str(lj.get('code')) == '201':
        if not face_flow(s, args.face_timeout):
            sys.exit(2)
        lj = fetch_list(s)
    if str(lj.get('code')) != '0':
        print('列表失败:', lj); sys.exit(3)
    lst = lj.get('data') or []
    print(f'[OK] 证照共 {len(lst)} 张')
    json.dump(lj, open(os.path.join(HERE, 'cert_list_full.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    if args.list_only:
        for c in lst:
            print(' -', c['certificateType'], c['certificateNumber'], c['issueDate'])
        return
    m = download_all(s, lst, args.out)
    print(f'\n完成：{len(m)}/{len(lst)} 张 -> {args.out}')
    print('预览图:', os.path.join(args.out, '预览'), ' 清单:', os.path.join(args.out, '证照清单.json'))


if __name__ == '__main__':
    main()
