# -*- coding: utf-8 -*-
"""河南证照地址获取 · 桌面版（Tkinter 原生窗口，无浏览器、无本地服务）

业务逻辑全部复用 hnzwfw_web.py（登录、滑块、扫码、并发取地址、人脸核验），
这里只做界面：读内存里的状态 S，不再走 HTTP。

两条数据通道，别搞混：
    界面 → 业务：按钮回调直接调用 W.task() / W.fetch_all_rest() / W.clear_login_state()，
                 在子线程里跑，主线程只负责画窗口（Tk 不是线程安全的）。
    业务 → 界面：_poll() 每 150ms 读一次 W.S（加锁拷贝），把日志、进度、表格、二维码同步过来。

二维码（登录码 / 人脸核验码）也走这条通道，整个文件里只有三处相关：
    _poll()   发现 S['need_face']=True 且 S['qr_ver'] 变了 → 调 _show_qr()
    _show_qr()弹一个 Toplevel，把 S['qr_png'] 按 290px 宽显示，提示文字用 S['qr_tip']
    _cancel_qr()/业务结束（need_face=False）→ 关窗
注意：弹窗只是把服务端/页面给的码显示出来，扫和核验都在用户手机上完成。
"""
import os, sys, io, re, time, json, base64, threading

# 打包成无控制台程序后 sys.stdout 是 None，任何 print 都会炸，先兜住
if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w')

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# 高分屏下声明 DPI 感知，否则 Windows 会把窗口整体拉伸，字发虚、控件错位
try:
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

import hnzwfw_web as W

APP = '河南证照地址获取'
MODES = [('personal', '个人登录'), ('corp', '企业登录'),
         ('wx', '个人微信扫码'), ('license', '电子营业执照')]
FONT = ('Microsoft YaHei UI', 9)

# 账号记忆：明文存在程序目录 accounts.json 里不合适，做一次字节异或再 base64，
# 挡不住有心的，但不会被顺手看见
_AK = b'hnzw-2026'


def _enc(s):
    if not s:
        return ''
    b = s.encode('utf-8')
    return base64.b64encode(bytes(c ^ _AK[i % len(_AK)] for i, c in enumerate(b))).decode()


def _dec(s):
    if not s:
        return ''
    try:
        b = base64.b64decode(s.encode())
        return bytes(c ^ _AK[i % len(_AK)] for i, c in enumerate(b)).decode('utf-8')
    except Exception:
        return ''


def acct_file():
    return os.path.join(W.HERE, 'accounts.json')


def load_accts():
    try:
        with open(acct_file(), 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_accts(d):
    try:
        with open(acct_file(), 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        return True
    except Exception as e:
        W.dbg('账号记忆保存失败：%s' % e)
        return False


class App:
    def __init__(self, root):
        self.root = root
        root.title(APP)
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        w = min(1240, max(880, sw - 120))
        h = min(880, max(620, sh - 140))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        root.geometry('%dx%d+%d+%d' % (w, h, x, y))
        root.minsize(880, 600)
        try:
            root.iconbitmap(default='')
        except Exception:
            pass

        self.log_i = 0
        self.links_key = None
        self.qr_ver = -1
        self.qrtop = None
        self.ptop = None
        self.qr_photo = None
        self.dlg_busy = set()
        self.dl_cancel = False
        self.dl_state = {'running': False, 'done': 0, 'total': 0,
                         'finished': False, 'ok': 0, 'fail': 0, 'dir': ''}

        self.mode = tk.StringVar(value='personal')
        self.acc = tk.StringVar()
        self.pwd = tk.StringVar()
        self.lim_on = tk.BooleanVar(value=True)
        self.lim_num = tk.StringVar(value='5')
        self.remember = tk.BooleanVar(value=True)
        self.stat = tk.StringVar(value='就绪')
        self.pstat = tk.StringVar(value='')

        self._build()
        self._refresh_params()
        self._fill_account()
        self._poll()

    # ---------- 界面 ----------
    def _build(self):
        st = ttk.Style()
        try:
            st.theme_use('vista')
        except Exception:
            pass
        try:
            st.configure('Treeview', rowheight=23)
        except Exception:
            pass

        pad = {'padx': 8, 'pady': 4}
        top = ttk.LabelFrame(self.root, text=' 登录与获取 ')
        top.pack(fill='x', padx=12, pady=(12, 6))

        # 登录方式：两列
        row0 = ttk.Frame(top)
        row0.pack(fill='x', pady=(8, 2))
        ttk.Label(row0, text='登录方式', width=9, anchor='e').pack(side='left', padx=(6, 10))
        col1 = ttk.Frame(row0)
        col1.pack(side='left')
        col2 = ttk.Frame(row0)
        col2.pack(side='left', padx=(110, 0))
        for i, (val, name) in enumerate(MODES):
            box = col1 if i < 2 else col2
            ttk.Radiobutton(box, text=name, value=val, variable=self.mode,
                            command=self._modechg).pack(anchor='w', pady=2)

        # 账号密码
        self.row_acc = ttk.Frame(top)
        self.row_acc.pack(fill='x', **pad)
        ttk.Label(self.row_acc, text='账号', width=9, anchor='e').pack(side='left', padx=(6, 10))
        self.acc_entry = ttk.Entry(self.row_acc, textvariable=self.acc, width=34)
        self.acc_entry.pack(side='left')

        self.row_pwd = ttk.Frame(top)
        self.row_pwd.pack(fill='x', **pad)
        ttk.Label(self.row_pwd, text='密码', width=9, anchor='e').pack(side='left', padx=(6, 10))
        self.pwd_entry = ttk.Entry(self.row_pwd, textvariable=self.pwd, width=34, show='●')
        self.pwd_entry.pack(side='left')
        self.show_pwd = ttk.Checkbutton(self.row_pwd, text='显示密码', command=self._tp)
        self.show_pwd.pack(side='left', padx=8)
        self.rem_chk = ttk.Checkbutton(self.row_pwd, text='记住账号密码', variable=self.remember,
                                       command=self._on_remember)
        self.rem_chk.pack(side='left', padx=(2, 0))
        ttk.Label(self.row_pwd, text='（存到程序目录 accounts.json，本机用）',
                  foreground='#888').pack(side='left', padx=6)

        # 数量
        row2 = ttk.Frame(top)
        row2.pack(fill='x', **pad)
        ttk.Label(row2, text='数量', width=9, anchor='e').pack(side='left', padx=(6, 10))
        ttk.Checkbutton(row2, text='只取前', variable=self.lim_on).pack(side='left')
        ttk.Spinbox(row2, from_=1, to=500, width=6, textvariable=self.lim_num).pack(side='left', padx=6)
        ttk.Label(row2, text='条证照（不勾选则全部获取）').pack(side='left')

        # 按钮
        row3 = ttk.Frame(top)
        row3.pack(fill='x', padx=8, pady=(6, 10))
        ttk.Label(row3, text='', width=9).pack(side='left', padx=(6, 10))
        self.btn = ttk.Button(row3, text='获取地址', command=self.start, width=14)
        self.btn.pack(side='left')
        self.allbtn = ttk.Button(row3, text='全部获取', command=self.fetch_all, width=12)
        self.allbtn.pack(side='left', padx=6)
        self.cbtn = ttk.Button(row3, text='取消', command=self.cancel, width=8, state='disabled')
        self.cbtn.pack(side='left')
        ttk.Button(row3, text='清除登录状态', command=self.clear_login, width=14).pack(side='left', padx=6)
        ttk.Button(row3, text='⚙ 取地址参数', command=self.open_params, width=14).pack(side='left')

        # 进度
        row4 = ttk.Frame(top)
        row4.pack(fill='x', padx=8, pady=(0, 10))
        ttk.Label(row4, text='', width=9).pack(side='left', padx=(6, 10))
        self.pb = ttk.Progressbar(row4, mode='determinate', maximum=1, length=420)
        self.pb.pack(side='left')
        ttk.Label(row4, textvariable=self.stat, foreground='#1a5fb4').pack(side='left', padx=10)
        ttk.Label(row4, textvariable=self.pstat, foreground='#666').pack(side='right')

        # 中部：日志 + 结果（底部条先占位，否则窗口不够高时会被挤没）
        foot = ttk.Frame(self.root)
        foot.pack(side='bottom', fill='x', padx=12, pady=(0, 10))
        ttk.Button(foot, text='复制全部地址', command=self.copy_all, width=14).pack(side='left')
        ttk.Button(foot, text='一键下载全部证照', command=self.download_all, width=18).pack(side='left', padx=6)
        ttk.Button(foot, text='打开输出目录', command=self.open_out, width=14).pack(side='left')
        ttk.Label(foot, text='双击打开 · 右键复制或下载单张',
                  foreground='#777').pack(side='left', padx=12)

        mid = ttk.Panedwindow(self.root, orient='horizontal')
        mid.pack(fill='both', expand=True, padx=12, pady=(0, 6))

        lf = ttk.LabelFrame(mid, text=' 运行日志 ')
        self.logbox = tk.Text(lf, wrap='word', font=('Consolas', 9), width=56, bg='#0f1419',
                              fg='#c8d2dc', insertbackground='#c8d2dc', relief='flat')
        lsb = ttk.Scrollbar(lf, orient='vertical', command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=lsb.set)
        lsb.pack(side='right', fill='y')
        self.logbox.pack(side='left', fill='both', expand=True)
        self.logbox.configure(state='disabled')
        mid.add(lf, weight=2)

        rf = ttk.LabelFrame(mid, text=' 证照地址 ')
        cols = ('no', 'type', 'num', 'date', 'url')
        self.tree = ttk.Treeview(rf, columns=cols, show='headings', height=14)
        for c, t, w, anchor in (('no', '#', 40, 'center'), ('type', '证照类型', 118, 'w'),
                                ('num', '证照编号', 150, 'w'), ('date', '发证日期', 86, 'center'),
                                ('url', '地址', 220, 'w')):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == 'url'))
        ysb = ttk.Scrollbar(rf, orient='vertical', command=self.tree.yview)
        xsb = ttk.Scrollbar(rf, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        ysb.pack(side='right', fill='y')
        xsb.pack(side='bottom', fill='x')
        self.tree.pack(side='left', fill='both', expand=True)
        self.tree.bind('<Double-1>', self._open_row)
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label='打开地址', command=lambda: self._row_action('open'))
        self.menu.add_command(label='复制地址', command=lambda: self._row_action('copy'))
        self.menu.add_separator()
        self.menu.add_command(label='下载证照文件', command=lambda: self._row_action('dl'))
        self.tree.bind('<Button-3>', self._popup)
        mid.add(rf, weight=3)

        self._modechg()

    def _tp(self):
        self.pwd_entry.configure(show='' if self.pwd_entry.cget('show') else '●')

    def _modechg(self):
        m = self.mode.get()
        scan = m in ('wx', 'license')
        for w in (self.acc_entry, self.pwd_entry):
            w.configure(state='disabled' if scan else 'normal')
        self.show_pwd.configure(state='disabled' if scan else 'normal')
        self.acc_entry.configure(foreground='#999' if scan else '#000')
        self._fill_account()
        if not scan:
            self.acc_entry.focus_set()

    def _fill_account(self):
        """切换登录方式时，把记着的这个账号填回去"""
        m = self.mode.get()
        if m not in ('personal', 'corp'):
            return
        if not self.remember.get():
            return
        rec = load_accts().get(m) or {}
        self.acc.set(rec.get('acc') or '')
        self.pwd.set(_dec(rec.get('pwd') or ''))

    def _on_remember(self):
        if self.remember.get():
            self._remember_now()
        else:
            d = load_accts()
            d.pop(self.mode.get(), None)
            save_accts(d)

    def _remember_now(self):
        m = self.mode.get()
        if m not in ('personal', 'corp') or not self.remember.get():
            return
        a, p = self.acc.get().strip(), self.pwd.get()
        if not a:
            return
        d = load_accts()
        if d.get(m) == {'acc': a, 'pwd': _enc(p)}:
            return
        d[m] = {'acc': a, 'pwd': _enc(p)}
        if save_accts(d):
            W.dbg('已记住 %s账号：%s' % ('个人' if m == 'personal' else '企业', a))

    # ---------- 参数 ----------
    def _refresh_params(self):
        p = W.load_params()
        self.pstat.set('线程 %s · 超时 %d 秒 · 重试 %d 次'
                       % (p['workers'] if p['workers'] > 0 else '自动', p['timeout'], p['retries']))

    def open_params(self):
        if self.ptop and self.ptop.winfo_exists():
            self.ptop.lift()
            return
        p = W.load_params()
        top = tk.Toplevel(self.root)
        top.title('取地址参数')
        top.transient(self.root)
        top.resizable(False, False)
        top.grab_set()
        self.ptop = top

        frm = ttk.Frame(top, padding=16)
        frm.pack(fill='both', expand=True)
        ttk.Label(frm, text='改完点「保存为默认」，下次打开还是这套值',
                  foreground='#777').grid(row=0, column=0, columnspan=3, sticky='w', pady=(0, 12))

        vw = tk.StringVar(value=str(p['workers']))
        vt = tk.StringVar(value=str(p['timeout']))
        vr = tk.StringVar(value=str(p['retries']))
        rows = [('线程', vw, 0, 32, '0 = 按条数自动（4~16），最多 32'),
                ('超时', vt, 5, 120, '秒，单次请求读取上限（建议 15~25）'),
                ('重试', vr, 1, 6, '次，首次失败后最多再试几次')]
        for i, (name, var, lo, hi, tip) in enumerate(rows, start=1):
            ttk.Label(frm, text=name, width=6, anchor='e').grid(row=i, column=0, pady=6)
            ttk.Spinbox(frm, from_=lo, to=hi, width=8, textvariable=var).grid(row=i, column=1, padx=8, pady=6)
            ttk.Label(frm, text=tip, foreground='#777').grid(row=i, column=2, sticky='w')

        def save():
            try:
                w, t, r = int(vw.get()), int(vt.get()), int(vr.get())
            except Exception:
                messagebox.showwarning('参数不对', '三个格子都要填数字', parent=top)
                return
            if not (0 <= w <= 32):
                messagebox.showwarning('参数不对', '线程要 0~32（0 = 自动）', parent=top)
                return
            if not (5 <= t <= 120):
                messagebox.showwarning('参数不对', '超时要 5~120 秒', parent=top)
                return
            if not (1 <= r <= 6):
                messagebox.showwarning('参数不对', '重试要 1~6 次', parent=top)
                return
            if W.save_params({'workers': w, 'timeout': t, 'retries': r}):
                self._refresh_params()
                top.destroy()
                self.ptop = None
            else:
                messagebox.showerror('保存失败', '写不进 params.json，程序目录可能不可写', parent=top)

        bt = ttk.Frame(frm)
        bt.grid(row=4, column=0, columnspan=3, sticky='e', pady=(14, 0))
        ttk.Button(bt, text='关闭', command=lambda: (top.destroy(), setattr(self, 'ptop', None))).pack(side='right', padx=6)
        ttk.Button(bt, text='保存为默认', command=save).pack(side='right')

        top.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - top.winfo_width()) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - top.winfo_height()) // 3
        top.geometry('+%d+%d' % (max(0, x), max(0, y)))

    # ---------- 动作 ----------
    def start(self):
        if W.S.get('running'):
            messagebox.showinfo('稍等', '当前任务还没结束')
            return
        m = self.mode.get()
        a, p = self.acc.get().strip(), self.pwd.get()
        if m in ('personal', 'corp') and (not a or not p):
            messagebox.showwarning('缺信息', '请填写账号和密码')
            return
        limit = 0
        if self.lim_on.get():
            try:
                limit = int(self.lim_num.get())
            except Exception:
                limit = 0
            if limit < 1:
                messagebox.showwarning('缺信息', '请填写要获取的条数（正整数）')
                return
        p_ = W.load_params()
        self._remember_now()
        self.log_i = 0
        self.links_key = None
        self.qr_ver = -1
        self._clear_log()
        self._clear_tree()
        self.btn.configure(state='disabled')
        self.cbtn.configure(state='normal')
        self.pb.configure(maximum=1, value=0)
        threading.Thread(target=W.task, daemon=True,
                         args=(a, p, W.desk_out(), limit, m,
                               p_['workers'], p_['timeout'], p_['retries'])).start()

    def fetch_all(self):
        if W.S.get('running'):
            messagebox.showinfo('稍等', '当前任务还没结束')
            return
        if not W.S.get('sess') or not W.S.get('all'):
            messagebox.showinfo('还没登录', '请先获取一次，再补取')
            return
        self.btn.configure(state='disabled')
        self.cbtn.configure(state='normal')
        threading.Thread(target=W.fetch_all_rest, daemon=True).start()

    def cancel(self):
        if self.dl_state['running']:
            self.dl_cancel = True
            self.cbtn.configure(state='disabled')
            W.log('已请求停止下载，等手上这几张下完就停')
            return
        W.CANCEL.set()
        self.cbtn.configure(state='disabled')

    def clear_login(self):
        if W.S.get('running'):
            if not messagebox.askyesno('确认', '任务还在跑，要中断并清除登录状态吗？'):
                return
        if not messagebox.askyesno('确认', '会清掉会话、cookie 和浏览器缓存，下次要重新登录。继续？'):
            return
        self.log_i = 0
        self._clear_log()
        self.btn.configure(state='disabled')
        threading.Thread(target=self._clear_worker, daemon=True).start()

    def _clear_worker(self):
        try:
            W.clear_login_state()
        finally:
            self.root.after(0, lambda: self.btn.configure(state='normal'))

    def copy_all(self):
        rows = W.S.get('links') or []
        txt = '\n'.join('%s  %s' % (r.get('证照编号', ''), r.get('地址', ''))
                        for r in rows if r.get('地址'))
        if not txt:
            messagebox.showinfo('没有地址', '还没有取到地址')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)
        messagebox.showinfo('已复制', '已复制 %d 条地址到剪贴板' % len([r for r in rows if r.get('地址')]))

    # ---------- 批量下载 ----------
    def download_all(self):
        """把这次取到的证照文件全部下一遍，统一存到一个目录"""
        if self.dl_state['running']:
            messagebox.showinfo('稍等', '正在下载，等它跑完')
            return
        if W.S.get('running'):
            messagebox.showinfo('稍等', '取地址还没结束，等它跑完再下载')
            return
        sess, cids = W.S.get('sess'), W.S.get('cids') or []
        if not sess or not cids:
            messagebox.showinfo('还没有证照', '先「获取地址」一次；登录态还在时才能下载证照文件')
            return
        base = os.path.join(os.path.expanduser('~'), 'Desktop', '证照文件')
        try:
            os.makedirs(base, exist_ok=True)
        except Exception:
            base = W.S.get('out') or W.desk_out()
        d = filedialog.askdirectory(title='选保存目录（共 %d 张）' % len(cids), initialdir=base)
        if not d:
            return
        d = os.path.normpath(d)
        self.dl_cancel = False
        self.dl_state.update(running=True, done=0, total=len(cids),
                             finished=False, ok=0, fail=0, dir=d)
        W.log('开始批量下载 %d 张证照 → %s' % (len(cids), d))
        self.btn.configure(state='disabled')
        self.allbtn.configure(state='disabled')
        self.cbtn.configure(text='停止下载', state='normal')
        threading.Thread(target=self._dl_all_worker, args=(d, list(cids)), daemon=True).start()

    def _dl_one(self, idx, outdir):
        if self.dl_cancel:
            return idx, None, '已停止'
        raw, fn, err = self._get_file(idx + 1)
        if not raw:
            return idx, None, err or '无内容'
        p = os.path.join(outdir, fn)
        stem, ext = os.path.splitext(p)
        k = 2
        while os.path.exists(p):
            p = '%s_%d%s' % (stem, k, ext)
            k += 1
        try:
            with open(p, 'wb') as f:
                f.write(raw)
        except Exception as e:
            return idx, None, '写文件失败 %s' % e
        return idx, p, ''

    def _dl_all_worker(self, outdir, cids):
        import concurrent.futures as cf
        total = len(cids)
        ok, fail, fails = 0, 0, []
        try:
            with cf.ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(self._dl_one, i, outdir) for i in range(total)]
                for fu in cf.as_completed(futs):
                    if self.dl_cancel:
                        for f in futs:
                            f.cancel()
                    i, path, err = fu.result()
                    self.dl_state['done'] += 1
                    done = self.dl_state['done']
                    if path:
                        ok += 1
                        W.dbg('下载 %d/%d %s（%.0f KB）' % (done, total, os.path.basename(path),
                                                          os.path.getsize(path) / 1024.0))
                    else:
                        fail += 1
                        fails.append((i, err))
                        W.dbg('下载失败 %d/%d #%d：%s' % (done, total, i + 1, err))
        except Exception as e:
            W.log('批量下载中断：%s %s' % (type(e).__name__, e))
        self.dl_state.update(running=False, finished=True, ok=ok, fail=fail)
        W.log('批量下载结束：成功 %d 张，失败 %d 张%s'
              % (ok, fail, '（已手动停止）' if self.dl_cancel else ''))
        if fails:
            W.dbg('失败清单：' + '；'.join('#%d %s' % (i + 1, e) for i, e in fails[:10]))

    def open_out(self):
        d = W.S.get('out') or W.desk_out()
        try:
            os.startfile(d)
        except Exception as e:
            messagebox.showerror('打不开', '%s\n%s' % (d, e))

    # ---------- 表格 ----------
    def _clear_tree(self):
        for i in self.tree.get_children():
            self.tree.delete(i)

    def _fill_tree(self, rows):
        self._clear_tree()
        for r in rows:
            url = r.get('地址') or ''
            self.tree.insert('', 'end', values=(
                r.get('序号', ''), r.get('证照类型', ''), r.get('证照编号', ''),
                r.get('发证日期', ''), url or '未取到'))

    def _cur_row(self):
        sel = self.tree.selection()
        if not sel:
            return None
        v = self.tree.item(sel[0], 'values')
        if not v:
            return None
        return int(v[0])

    def _popup(self, ev):
        iid = self.tree.identify_row(ev.y)
        if iid:
            self.tree.selection_set(iid)
            self.menu.tk_popup(ev.x_root, ev.y_root)

    def _open_row(self, ev=None):
        self._row_action('open')

    def _row_action(self, what):
        no = self._cur_row()
        if not no:
            return
        rows = W.S.get('links') or []
        row = next((r for r in rows if int(r.get('序号', -1)) == no), None)
        if not row:
            return
        url = row.get('地址') or ''
        if what == 'open':
            if not url:
                messagebox.showinfo('没有地址', '这张没取到地址')
                return
            import webbrowser
            webbrowser.open(url)
        elif what == 'copy':
            if not url:
                messagebox.showinfo('没有地址', '这张没取到地址')
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
        elif what == 'dl':
            if no in self.dlg_busy:
                return
            self.dlg_busy.add(no)
            threading.Thread(target=self._dl_worker, args=(no,), daemon=True).start()

    def _dl_worker(self, no):
        raw, fn, err = self._get_file(no)
        self.root.after(0, lambda: self._dl_done(no, raw, fn, err))

    def _dl_done(self, no, raw, fn, err):
        self.dlg_busy.discard(no)
        if not raw:
            messagebox.showerror('下载失败', err or '没有取到内容')
            return
        outdir = W.S.get('out') or W.desk_out()
        path = filedialog.asksaveasfilename(
            title='保存证照文件', initialdir=outdir, initialfile=fn,
            defaultextension=os.path.splitext(fn)[1])
        if not path:
            return
        try:
            with open(path, 'wb') as f:
                f.write(raw)
            if messagebox.askyesno('已保存', '已保存到：\n%s\n\n要打开它吗？' % path):
                os.startfile(path)
        except Exception as e:
            messagebox.showerror('保存失败', str(e))

    def _get_file(self, no):
        import hnzwfw_cert_tool as T
        sess = W.S.get('sess')
        cids = W.S.get('cids') or []
        rows = W.S.get('rows') or []
        idx = no - 1
        if not sess or idx < 0 or idx >= len(cids):
            return None, '', '没有可下载的记录，请先获取一次'
        cid = cids[idx]
        row = rows[idx] if idx < len(rows) else {}
        raw, err = None, ''
        for _ in range(3):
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
            time.sleep(1.2)
        if not raw:
            if '201' in err or '人脸' in err:
                return None, '', '人脸核验已过期，请重新扫码登录后再下载'
            return None, '', '下载失败：' + (err or '无内容')
        ext = '.ofd' if raw[:2] == b'PK' else ('.pdf' if raw[:4] == b'%PDF' else '.bin')
        safe = re.sub(r'[\\/:*?"<>|（）()]', '_', str(row.get('证照编号') or 'cert'))
        return raw, '%02d_%s%s' % (idx + 1, safe[:40], ext), ''

    # ---------- 日志 / 二维码 ----------
    def _clear_log(self):
        self.logbox.configure(state='normal')
        self.logbox.delete('1.0', 'end')
        self.logbox.configure(state='disabled')

    def _append_log(self, lines):
        if not lines:
            return
        self.logbox.configure(state='normal')
        self.logbox.insert('end', '\n'.join(lines) + '\n')
        # 只留最后 4000 行，避免长时间跑越来越卡
        n = int(self.logbox.index('end-1c').split('.')[0])
        if n > 4000:
            self.logbox.delete('1.0', '%d.0' % (n - 4000))
        self.logbox.see('end')
        self.logbox.configure(state='disabled')

    def _poll(self):
        try:
            with W.LOCK:
                logs = list(W.S['logs'])
                st = dict(status=W.S['status'], prog=W.S['prog'], total=W.S['total'],
                          running=W.S['running'], done=W.S['done'], ok=W.S['ok'],
                          msg=W.S['msg'], links=list(W.S['links']),
                          need_face=W.S['need_face'], qr_ver=W.S['qr_ver'],
                          qr_png=W.S['qr_png'], qr_tip=W.S.get('qr_tip', ''))
        except Exception:
            self.root.after(200, self._poll)
            return

        if len(logs) < self.log_i:
            self.log_i = 0
            self._clear_log()
        if len(logs) > self.log_i:
            self._append_log(logs[self.log_i:])
            self.log_i = len(logs)

        if self.dl_state['running']:
            tot = max(1, self.dl_state['total'])
            self.pb.configure(maximum=tot, value=self.dl_state['done'])
            self.stat.set('下载证照 %d/%d' % (self.dl_state['done'], tot))
            self.cbtn.configure(state='normal')
        elif self.dl_state['finished']:
            self.dl_state['finished'] = False
            self.cbtn.configure(text='取消', state='disabled')
            self.btn.configure(state='normal')
            self.allbtn.configure(state='normal')
            ok, fail, dd = self.dl_state['ok'], self.dl_state['fail'], self.dl_state['dir']
            if fail:
                messagebox.showwarning('下载完成', '成功 %d 张，失败 %d 张\n\n文件在：\n%s\n\n失败原因看左边日志' % (ok, fail, dd))
            elif messagebox.askyesno('下载完成', '全部 %d 张已保存到：\n%s\n\n要打开这个文件夹吗？' % (ok, dd)):
                try:
                    os.startfile(dd)
                except Exception:
                    pass
        else:
            self.stat.set(st['status'] + (('（%s）' % st['msg']) if st['msg'] and st['done'] else ''))
            tot = max(1, st['total'] or 1)
            self.pb.configure(maximum=tot, value=min(st['prog'], tot))
            if st['running']:
                self.btn.configure(state='disabled')
                self.cbtn.configure(state='normal')
            else:
                self.btn.configure(state='normal')
                self.cbtn.configure(state='disabled')

        key = (len(st['links']), sum(1 for r in st['links'] if r.get('地址')))
        if key != self.links_key and st['links']:
            self.links_key = key
            self._fill_tree(st['links'])

        # —— 扫码窗开关：只看业务侧的两个字段 ——
        # need_face=True 表示「现在需要用户扫一下」（微信登录 / 电照登录 / 人脸核验都会置位）；
        # qr_ver 是版本号，人脸码每 18 秒换一张，只有版本变了才重绘，避免每 150ms 重画。
        if st['need_face'] and st['qr_png'] and st['qr_ver'] != self.qr_ver:
            self.qr_ver = st['qr_ver']
            self._show_qr(st['qr_png'], st['qr_tip'])
        # 业务侧把 need_face 复位（通过/超时/取消）就关窗，界面不用自己判断结果
        if not st['need_face'] and self.qrtop is not None:
            self._close_qr()

        self.root.after(150, self._poll)

    def _show_qr(self, png, tip):
        """显示二维码弹窗。登录码和人脸核验码共用这一个窗口，靠 tip 文字区分。

        png 是业务侧画好的 PNG 字节：
            · 人脸核验码 —— do_face() 里用 qrcode 库按接口返回内容生成；
            · 微信/电照登录码 —— 从浏览器页面抓的官方原图。
        这里只负责缩放显示：固定 290px 宽，用 NEAREST 缩放，保证二维码边缘
        不被插值糊掉（糊了手机扫不出来）。窗体只创建一次，后续换码只更新
        image 和提示文字，避免窗口反复闪。
        """
        from PIL import Image, ImageTk
        if not (self.qrtop and self.qrtop.winfo_exists()):
            top = tk.Toplevel(self.root)
            top.title('扫码')
            top.transient(self.root)
            top.resizable(False, False)
            top.protocol('WM_DELETE_WINDOW', self._cancel_qr)
            self.qr_img_label = tk.Label(top, bg='white')
            self.qr_img_label.pack(padx=14, pady=(14, 8))
            self.qr_tip_label = tk.Label(top, text='', wraplength=300, justify='center',
                                         font=FONT, foreground='#444')
            self.qr_tip_label.pack(padx=14)
            ttk.Button(top, text='取消扫码', command=self._cancel_qr).pack(pady=(10, 14))
            self.qrtop = top
        try:
            im = Image.open(io.BytesIO(png)).convert('RGB')
            w = 290
            im = im.resize((w, max(1, int(im.height * w / im.width))), Image.NEAREST)
            self.qr_photo = ImageTk.PhotoImage(im)
            self.qr_img_label.configure(image=self.qr_photo)
        except Exception:
            return
        self.qr_tip_label.configure(text=tip or '请用手机扫码')
        self.qrtop.deiconify()
        self.qrtop.lift()
        self.qrtop.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - self.qrtop.winfo_width()) // 2
        y = self.root.winfo_y() + 40
        self.qrtop.geometry('+%d+%d' % (max(0, x), max(0, y)))

    def _close_qr(self):
        if self.qrtop is not None:
            try:
                self.qrtop.destroy()
            except Exception:
                pass
        self.qrtop = None

    def _cancel_qr(self):
        """用户点「取消」：只置全局取消标志并关窗。

        W.CANCEL 是 Event，业务线程在扫码等待/轮询循环里会检查它，看到就退出循环、
        复位 need_face 并回滚状态；这里不去动 W.S['sess'] 等会话数据，避免和业务线程
        抢状态。要彻底清登录态得走 clear_login_state()。
        """
        W.CANCEL.set()
        self._close_qr()


def _fatal(msg):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(msg), APP, 0x10)
    except Exception:
        pass


def main():
    try:
        root = tk.Tk()
    except Exception as e:
        _fatal('界面初始化失败：\n%s' % e)
        return
    try:
        App(root)
    except Exception as e:
        _fatal('程序启动出错：\n%s' % e)
        return
    root.mainloop()


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--shot':
        # 自检：起窗口、截图、退出（打包后自查布局用）
        root = tk.Tk()
        App(root)
        out = sys.argv[2]

        def snap():
            try:
                import ctypes
                from ctypes import wintypes
                from PIL import Image
                root.lift()
                root.attributes('-topmost', True)
                root.update()
                time.sleep(0.5)
                root.update()
                u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
                hwnd = u32.GetAncestor(root.winfo_id(), 2)
                r = wintypes.RECT()
                u32.GetWindowRect(hwnd, ctypes.byref(r))
                w, h = r.right - r.left, r.bottom - r.top
                hdc = u32.GetWindowDC(hwnd)
                mdc = g32.CreateCompatibleDC(hdc)
                bmp = g32.CreateCompatibleBitmap(hdc, w, h)
                g32.SelectObject(mdc, bmp)
                u32.PrintWindow(hwnd, mdc, 2)

                class BIH(ctypes.Structure):
                    _fields_ = [('biSize', wintypes.DWORD), ('biWidth', wintypes.LONG),
                                ('biHeight', wintypes.LONG), ('biPlanes', wintypes.WORD),
                                ('biBitCount', wintypes.WORD), ('biCompression', wintypes.DWORD),
                                ('biSizeImage', wintypes.DWORD), ('biXPelsPerMeter', wintypes.LONG),
                                ('biYPelsPerMeter', wintypes.LONG), ('biClrUsed', wintypes.DWORD),
                                ('biClrImportant', wintypes.DWORD)]
                bi = BIH()
                bi.biSize = ctypes.sizeof(BIH)
                bi.biWidth, bi.biHeight = w, -h
                bi.biPlanes, bi.biBitCount, bi.biCompression = 1, 32, 0
                buf = ctypes.create_string_buffer(w * h * 4)
                g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
                Image.frombuffer('RGBA', (w, h), buf, 'raw', 'BGRA', 0, 1).convert('RGB').save(out)
                g32.DeleteObject(bmp)
                g32.DeleteDC(mdc)
                u32.ReleaseDC(hwnd, hdc)
                print('saved', out, w, h)
            except Exception as e:
                print('snap failed', type(e).__name__, e)
            root.destroy()

        root.after(1800, snap)
        root.mainloop()
    else:
        main()
