#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
快传 QuickTransfer —— 局域网内 安卓 / iPhone / Windows 互传文件
只用 Python 标准库；手机端只需浏览器（扫码打开），原文件字节直传，无压缩无损。
"""
import os, re, sys, json, time, queue, socket, struct, zlib, secrets, threading, mimetypes, shutil, webbrowser
import urllib.parse
from http import cookies
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PORT = 8765
CHUNK = 1024 * 1024
RESERVE = 200 * 1024 * 1024                    # 磁盘至少留 200MB
ZIP64_AT = int(os.environ.get("QT_ZIP64_AT") or 0xFFFFFFFF)   # 超过 4GB 用 ZIP64（环境变量只供测试调小）


def _writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f".probe-{secrets.token_hex(3)}")
        open(p, "wb").close()
        os.remove(p)
        return True
    except OSError:
        return False


# 打包成 exe 后，数据放在 exe 旁边（而不是临时解压目录）。
# exe 放在不能写入的地方（如 Program Files、只读U盘）时，改用 用户目录，保证在任何电脑上都能直接运行。
BASE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
if _writable(BASE):
    DATA = os.path.join(BASE, ".data")         # token / 设置 / 文字记录 / 来源信息
    DEFAULT_SHARE = os.path.join(BASE, "共享文件")
else:
    DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "QuickTransfer")
    DEFAULT_SHARE = os.path.join(os.path.expanduser("~"), "Downloads", "快传")
FALLBACK_SHARE = os.path.join(os.path.expanduser("~"), "Downloads", "快传")

os.makedirs(DATA, exist_ok=True)
if os.name == "nt" and os.path.basename(DATA) == ".data":
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(DATA, 0x2)   # 隐藏 .data，用户只看到 exe 和「共享文件」
    except Exception:
        pass
LOCK = threading.Lock()


def _load(name, default):
    try:
        with open(os.path.join(DATA, name), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(name, obj):
    p = os.path.join(DATA, name)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


_tok_path = os.path.join(DATA, "token.txt")
if os.path.exists(_tok_path):
    TOKEN = open(_tok_path, encoding="utf-8").read().strip()
else:
    TOKEN = secrets.token_urlsafe(6)
    open(_tok_path, "w", encoding="utf-8").write(TOKEN)

TEXTS = _load("texts.json", [])   # [{id,text,from,t}]
META = _load("meta.json", {})     # 完整路径 -> {from,t}
CONFIG = _load("config.json", {})
CRCS = _load("crc.json", {})      # 完整路径 -> [大小, 修改时间ns, crc32]，打包下载要用
LINKS = _load("links.json", {})   # 显示名 -> {path, t}：电脑上直接分享的原文件（不复制）
UPLOADS = {}                      # 上传 id -> 正在进行的分块上传
FINISHED = {}                     # 最近传完的上传 id -> 结果（防止重复）
SHARE = DEFAULT_SHARE


def _key(folder, name):
    return os.path.normcase(os.path.join(folder, name))


def clean_parts(folder):
    """删除上次没传完留下的临时文件"""
    try:
        for e in os.scandir(folder):
            if e.is_file() and e.name.startswith(".") and e.name.endswith(".part"):
                if not any(u["tmp"] == e.path for u in UPLOADS.values()):
                    os.remove(e.path)
    except OSError:
        pass


def set_share(folder, save=True):
    """切换保存位置；文件夹不存在会自动创建，并检查能否写入"""
    global SHARE
    folder = os.path.abspath(os.path.expanduser(folder.strip().strip('"')))
    os.makedirs(folder, exist_ok=True)
    probe = os.path.join(folder, f".probe-{secrets.token_hex(3)}")
    with open(probe, "wb") as f:
        f.write(b"ok")
    os.remove(probe)
    SHARE = folder
    if save:
        CONFIG["share_dir"] = folder
        _save("config.json", CONFIG)
    clean_parts(folder)
    return folder


def pick_folder(initial):
    """在电脑上弹出 Windows 自带的「浏览文件夹」窗口（直接调用系统接口，不依赖 tkinter）"""
    import ctypes
    from ctypes import wintypes
    user32, shell32, ole32 = ctypes.windll.user32, ctypes.windll.shell32, ctypes.windll.ole32
    CALLBACK = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HWND, ctypes.c_uint, wintypes.LPARAM, wintypes.LPARAM)

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [("hwndOwner", wintypes.HWND), ("pidlRoot", ctypes.c_void_p),
                    ("pszDisplayName", wintypes.LPWSTR), ("lpszTitle", wintypes.LPCWSTR),
                    ("ulFlags", ctypes.c_uint), ("lpfn", CALLBACK), ("lParam", wintypes.LPARAM),
                    ("iImage", ctypes.c_int)]

    user32.SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

    init = ctypes.create_unicode_buffer(initial or "")

    def on_event(hwnd, msg, lp, data):
        if msg == 1:   # BFFM_INITIALIZED：选中当前文件夹，并把窗口置顶到最前面
            user32.SendMessageW(hwnd, 0x467, 1, ctypes.cast(init, ctypes.c_void_p).value)
            user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x3)
            user32.SetForegroundWindow(hwnd)
        return 0

    cb = CALLBACK(on_event)
    name = ctypes.create_unicode_buffer(260)
    bi = BROWSEINFOW(None, None, ctypes.cast(name, wintypes.LPWSTR), "选择快传的文件保存位置（收到的文件会存到这里）",
                     0x1 | 0x10 | 0x40, cb, 0, 0)   # 只选文件夹 | 可输入路径 | 新样式(可新建文件夹)
    ole32.CoInitialize(None)
    try:
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return ""
        out = ctypes.create_unicode_buffer(1024)
        ok = shell32.SHGetPathFromIDListW(pidl, out)
        ole32.CoTaskMemFree(pidl)
        return out.value if ok else ""
    finally:
        ole32.CoUninitialize()


DIALOG_LOCK = threading.Lock()


# ---------------------------------------------------------------- QR 码（纯 Python，Byte 模式，纠错 M）
def _rs_mul(x, y):
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(deg):
    r = [0] * (deg - 1) + [1]
    root = 1
    for _ in range(deg):
        for j in range(deg):
            r[j] = _rs_mul(r[j], root)
            if j + 1 < deg:
                r[j] ^= r[j + 1]
        root = _rs_mul(root, 2)
    return r


def _rs_remainder(data, div):
    r = [0] * len(div)
    for b in data:
        f = b ^ r.pop(0)
        r.append(0)
        for i, c in enumerate(div):
            r[i] ^= _rs_mul(c, f)
    return r


def _raw_modules(ver):
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        r -= (25 * n - 10) * n - 55
        if ver >= 7:
            r -= 36
    return r


def qr_matrix(text):
    ECC = [0, 10, 16, 26, 18, 24, 16, 18, 22, 22]   # 每块纠错码字数 (M)
    BLK = [0, 1, 1, 1, 2, 2, 4, 4, 4, 5]            # 块数 (M)
    data = text.encode("utf-8")
    for ver in range(1, 10):
        cap = _raw_modules(ver) // 8 - ECC[ver] * BLK[ver]
        if 12 + len(data) * 8 <= cap * 8:
            break
    else:
        raise ValueError("text too long for QR")
    bits = []

    def app(v, n):
        bits.extend((v >> i) & 1 for i in reversed(range(n)))
    app(4, 4); app(len(data), 8)
    for b in data:
        app(b, 8)
    capbits = cap * 8
    app(0, min(4, capbits - len(bits)))
    app(0, (-len(bits)) % 8)
    pad = 0xEC
    while len(bits) < capbits:
        app(pad, 8); pad ^= 0xEC ^ 0x11
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    # 分块 + 纠错 + 交织
    nb, ecl = BLK[ver], ECC[ver]
    raw = _raw_modules(ver) // 8
    nshort = nb - raw % nb
    shortlen = raw // nb
    div = _rs_divisor(ecl)
    blocks, k = [], 0
    for i in range(nb):
        d = cw[k:k + shortlen - ecl + (0 if i < nshort else 1)]
        k += len(d)
        e = _rs_remainder(d, div)
        if i < nshort:
            d.append(0)
        blocks.append(d + e)
    final = []
    for i in range(len(blocks[0])):
        for j, b in enumerate(blocks):
            if i != shortlen - ecl or j >= nshort:
                final.append(b[i])

    size = ver * 4 + 17
    M = [[False] * size for _ in range(size)]
    F = [[False] * size for _ in range(size)]

    def setf(x, y, d, m=M):
        m[y][x] = d; F[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0); setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    if ver > 1:
        n = ver // 7 + 2
        step = (ver * 8 + n * 3 + 5) // (n * 4 - 4) * 2
        pos = list(reversed([size - 7 - i * step for i in range(n - 1)] + [6]))
        for i in range(n):
            for j in range(n):
                if (i, j) in ((0, 0), (0, n - 1), (n - 1, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        setf(pos[i] + dx, pos[j] + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(m, mask):
        d = (0 << 3) | mask        # M 级格式位 = 00
        r = d
        for _ in range(10):
            r = (r << 1) ^ ((r >> 9) * 0x537)
        b = ((d << 10) | r) ^ 0x5412
        g = lambda i: (b >> i) & 1 == 1
        for i in range(6):
            setf(8, i, g(i), m)
        setf(8, 7, g(6), m); setf(8, 8, g(7), m); setf(7, 8, g(8), m)
        for i in range(9, 15):
            setf(14 - i, 8, g(i), m)
        for i in range(8):
            setf(size - 1 - i, 8, g(i), m)
        for i in range(8, 15):
            setf(8, size - 15 + i, g(i), m)
        setf(8, size - 8, True, m)
    draw_format(M, 0)
    if ver >= 7:
        r = ver
        for _ in range(12):
            r = (r << 1) ^ ((r >> 11) * 0x1F25)
        b = (ver << 12) | r
        for i in range(18):
            bit = (b >> i) & 1 == 1
            a, c = size - 11 + i % 3, i // 3
            setf(a, c, bit); setf(c, a, bit)

    # 放置数据
    i = 0
    total = len(final) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                up = ((right + 1) & 2) == 0
                y = size - 1 - vert if up else vert
                if not F[y][x] and i < total:
                    M[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [
        lambda x, y: (x + y) % 2 == 0,
        lambda x, y: y % 2 == 0,
        lambda x, y: x % 3 == 0,
        lambda x, y: (x + y) % 3 == 0,
        lambda x, y: (x // 3 + y // 2) % 2 == 0,
        lambda x, y: x * y % 2 + x * y % 3 == 0,
        lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
        lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
    ]

    def penalty(m):
        p = 0
        rows = ["".join("1" if v else "0" for v in r) for r in m]
        cols = ["".join("1" if m[y][x] else "0" for y in range(size)) for x in range(size)]
        for line in rows + cols:
            for run in re.finditer(r"0{5,}|1{5,}", line):
                p += 3 + len(run.group()) - 5
            p += 40 * (len(re.findall(r"(?=00001011101)", line)) + len(re.findall(r"(?=10111010000)", line)))
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    p += 3
        dark = sum(map(sum, m)); tot = size * size
        p += ((abs(dark * 20 - tot * 10) + tot - 1) // tot - 1) * 10
        return p

    best, bestp = None, None
    for mi, fn in enumerate(masks):
        mm = [row[:] for row in M]
        for y in range(size):
            for x in range(size):
                if not F[y][x] and fn(x, y):
                    mm[y][x] = not mm[y][x]
        draw_format(mm, mi)
        p = penalty(mm)
        if bestp is None or p < bestp:
            best, bestp = mm, p
    return best


def qr_svg(text):
    m = qr_matrix(text)
    n = len(m); q = 4
    path = "".join(f"M{x + q},{y + q}h1v1h-1z" for y in range(n) for x in range(n) if m[y][x])
    s = n + 2 * q
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {s} {s}" shape-rendering="crispEdges">'
            f'<rect width="100%" height="100%" fill="#fff"/><path d="{path}" fill="#000"/></svg>')


# ---------------------------------------------------------------- 工具函数
def lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))   # 不会真的发包，只为选出默认网卡
        ips.append(s.getsockname()[0]); s.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips and not ip.startswith(("127.", "169.254.")):
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


def access_url(ip=None):
    return f"http://{ip or lan_ips()[0]}:{PORT}/?k={TOKEN}"


_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(n):
    n = urllib.parse.unquote(n or "").replace("\\", "/").split("/")[-1]
    n = _BAD.sub("_", n).strip().strip(".").strip()
    if not n:
        n = "file"
    stem = n.split(".")[0].upper()
    if stem in ("CON", "PRN", "AUX", "NUL") or re.fullmatch(r"(COM|LPT)[1-9]", stem):
        n = "_" + n
    if len(n) > 180:
        root, ext = os.path.splitext(n)
        n = root[:180 - len(ext)] + ext
    return n


def unique_name(folder, n):
    root, ext = os.path.splitext(n)
    cand, i = n, 1
    while os.path.exists(os.path.join(folder, cand)) or cand in LINKS:
        cand = f"{root} ({i}){ext}"; i += 1
    return cand


# ---------------------------------------------------------------- 电脑上直接分享原文件（不复制）
def file_path(name):
    """列表里的名字 -> 实际文件路径：先找保存文件夹，再找「原位置分享」的文件；找不到返回 None"""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = os.path.join(SHARE, name)
    if os.path.isfile(p):
        return p
    lp = LINKS.get(name, {}).get("path")
    return lp if lp and os.path.isfile(lp) else None


def add_links(paths):
    """把电脑上的文件按原位置加入分享列表（不复制，不占额外空间）；同一个文件不会重复加"""
    added = []
    with LOCK:
        have = {os.path.normcase(v["path"]): k for k, v in LINKS.items()}
        for p in paths:
            p = os.path.abspath(p)
            if not os.path.isfile(p):
                continue
            if os.path.normcase(p) in have:
                added.append(have[os.path.normcase(p)])
                continue
            name = unique_name(SHARE, os.path.basename(p))
            LINKS[name] = {"path": p, "t": time.time()}
            have[os.path.normcase(p)] = name
            added.append(name)
        _save("links.json", LINKS)
    for n in added:
        crc_later(LINKS[n]["path"])
    return added


def pick_files():
    """弹出 Windows 自带的「打开文件」窗口（可多选），返回选中文件的完整路径"""
    import ctypes
    from ctypes import wintypes
    user32, comdlg32, ole32 = ctypes.windll.user32, ctypes.windll.comdlg32, ctypes.windll.ole32

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND), ("hInstance", wintypes.HINSTANCE),
                    ("lpstrFilter", wintypes.LPCWSTR), ("lpstrCustomFilter", wintypes.LPWSTR),
                    ("nMaxCustFilter", wintypes.DWORD), ("nFilterIndex", wintypes.DWORD),
                    ("lpstrFile", wintypes.LPWSTR), ("nMaxFile", wintypes.DWORD),
                    ("lpstrFileTitle", wintypes.LPWSTR), ("nMaxFileTitle", wintypes.DWORD),
                    ("lpstrInitialDir", wintypes.LPCWSTR), ("lpstrTitle", wintypes.LPCWSTR),
                    ("Flags", wintypes.DWORD), ("nFileOffset", wintypes.WORD), ("nFileExtension", wintypes.WORD),
                    ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM), ("lpfnHook", ctypes.c_void_p),
                    ("lpTemplateName", wintypes.LPCWSTR), ("pvReserved", ctypes.c_void_p),
                    ("dwReserved", wintypes.DWORD), ("FlagsEx", wintypes.DWORD)]

    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                       wintypes.HINSTANCE, wintypes.LPVOID]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    # 一个看不见的「置顶」小窗口做主人，选择窗口就会出现在浏览器前面，不会被挡住
    cx, cy = user32.GetSystemMetrics(0) // 2, user32.GetSystemMetrics(1) // 2
    owner = user32.CreateWindowExW(0x8 | 0x80, "STATIC", "快传", 0x80000000, cx, cy, 0, 0, None, None, None, None)
    N = 1 << 16
    buf = ctypes.create_unicode_buffer(N)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.hwndOwner = owner
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = N
    ofn.lpstrTitle = "选择要发给手机的文件（可以多选；直接分享原文件，不会复制）"
    ofn.Flags = 0x200 | 0x80000 | 0x1000 | 0x800 | 0x8   # 多选 | 新样式 | 文件必须存在 | 路径必须存在 | 不改当前目录
    ole32.CoInitialize(None)
    try:
        ok = comdlg32.GetOpenFileNameW(ctypes.byref(ofn))
    finally:
        ole32.CoUninitialize()
        if owner:
            user32.DestroyWindow(owner)
    if not ok:
        return []
    parts = ctypes.wstring_at(ctypes.addressof(buf), N).split("\0")
    parts = parts[:parts.index("")] if "" in parts else parts
    if len(parts) == 1:
        return parts
    return [os.path.join(parts[0], f) for f in parts[1:]]


def clear_all():
    """用完清空：删除快传收到/发出的文件和全部文字记录。
    只删快传自己放进来的文件（有来源记录的）；「原位置分享」的只取消分享，电脑上的原文件不动；
    用户自己放进保存文件夹的其他文件也不动。"""
    files = list_files()
    n = size = 0
    with LOCK:
        for f in files:
            if f["kind"] == "recv":
                try:
                    os.remove(os.path.join(SHARE, f["name"]))
                    n += 1; size += f["size"]
                except OSError:
                    continue
                META.pop(_key(SHARE, f["name"]), None)
            elif f["kind"] == "link":
                n += 1
        LINKS.clear()
        texts = len(TEXTS)
        TEXTS.clear()
        _save("meta.json", META); _save("links.json", LINKS); _save("texts.json", TEXTS)
    return {"files": n, "bytes": size, "texts": texts}


def device_of(ua):
    ua = ua or ""
    if "iPhone" in ua: return "iPhone"
    if "iPad" in ua: return "iPad"
    if "Android" in ua: return "安卓"
    if "Windows" in ua: return "电脑"
    if "Macintosh" in ua: return "Mac"
    return "设备"


def list_files():
    out = []
    folder = SHARE
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return out
    for e in entries:
        try:
            if not e.is_file() or e.name.startswith("."):
                continue
            st = e.stat()
        except OSError:
            continue
        added = st.st_ctime if os.name == "nt" else st.st_mtime
        out.append({"name": e.name, "size": st.st_size, "t": added,
                    "from": META.get(_key(folder, e.name), {}).get("from", "电脑"),
                    "kind": "recv" if _key(folder, e.name) in META else "other"})
    names = {f["name"] for f in out}
    for n, ln in list(LINKS.items()):          # 原位置分享的文件（原文件被移走/所在U盘拔掉时暂不显示）
        if n in names:
            continue
        try:
            st = os.stat(ln["path"])
        except OSError:
            continue
        out.append({"name": n, "size": st.st_size, "t": ln["t"], "from": "电脑原文件", "kind": "link"})
    out.sort(key=lambda f: f["t"], reverse=True)
    return out


# ---------------------------------------------------------------- 打包下载（zip，不压缩，原样存储）
def file_crc(path, st=None):
    """文件的 CRC32（zip 需要）；按 大小+修改时间 缓存，同一个文件只读一遍"""
    st = st or os.stat(path)
    k, sig = os.path.normcase(os.path.abspath(path)), [st.st_size, st.st_mtime_ns]
    with LOCK:
        c = CRCS.get(k)
    if c and c[:2] == sig:
        return c[2]
    crc = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(4 * CHUNK)
            if not b:
                break
            crc = zlib.crc32(b, crc)
    with LOCK:
        CRCS[k] = sig + [crc]
        for gone in [x for x in CRCS if not os.path.exists(x)]:
            CRCS.pop(gone)
        _save("crc.json", CRCS)
    return crc


def crc_later(path):
    """收到文件后在后台先算好校验值，之后打包下载可以立刻开始"""
    def run():
        try:
            file_crc(path)
        except OSError:
            pass
    threading.Thread(target=run, daemon=True).start()


ZIP_ATTR = (0o100644 << 16) | 0x20   # 普通文件 rw-r--r-- + 存档属性；为 0 时部分解压工具（libarchive）会报错


def _dos_time(ts):
    t = time.localtime(ts)
    y = min(max(t.tm_year, 1980), 2107)
    return (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2), ((y - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday


def zip_plan(items):
    """规划一个不压缩的 zip：返回 (总字节数, 段列表)，段是 bytes 或 (文件路径, 大小)。
    事先算好总长度，浏览器能显示下载进度；单个文件或总大小超过 4GB 时自动用 ZIP64。"""
    parts, central, off = [], [], 0
    for n, p in items:
        st = os.stat(p)
        size, crc = st.st_size, file_crc(p, st)
        nb = n.encode("utf-8")
        tm, dt = _dos_time(st.st_mtime)
        big = size >= ZIP64_AT
        s32 = 0xFFFFFFFF if big else size
        lx = struct.pack("<HHQQ", 1, 16, size, size) if big else b""
        local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 45 if big else 20, 0x800, 0, tm, dt, crc,
                            s32, s32, len(nb), len(lx)) + nb + lx
        z = ([size, size] if big else []) + ([off] if off >= ZIP64_AT else [])
        cx = struct.pack("<HH", 1, 8 * len(z)) + struct.pack(f"<{len(z)}Q", *z) if z else b""
        central.append(struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 45, 45 if z else 20, 0x800, 0, tm, dt, crc,
                                   s32, s32, len(nb), len(cx), 0, 0, 0, ZIP_ATTR,
                                   0xFFFFFFFF if off >= ZIP64_AT else off) + nb + cx)
        parts += [local, (p, size)]
        off += len(local) + size
    cd = b"".join(central)
    cd_off, cd_len, cnt = off, len(cd), len(items)
    tail = cd
    if cnt >= 0xFFFF or cd_off >= ZIP64_AT or cd_len >= ZIP64_AT:
        tail += struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0, cnt, cnt, cd_len, cd_off)
        tail += struct.pack("<IIQI", 0x07064B50, 0, cd_off + cd_len, 1)
    tail += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, min(cnt, 0xFFFF), min(cnt, 0xFFFF),
                        0xFFFFFFFF if cd_len >= ZIP64_AT else cd_len,
                        0xFFFFFFFF if cd_off >= ZIP64_AT else cd_off, 0)
    parts.append(tail)
    return sum(len(x) if isinstance(x, bytes) else x[1] for x in parts), parts


def fmt_size(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QuickTransfer/1.2"
    timeout = 60    # 连接 60 秒没有任何数据就断开（断网后能尽快续传）

    def log_message(self, *a):
        pass

    # --- helpers
    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def authed(self):
        if self.is_local():
            return True
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            return False
        return "qt_k" in c and secrets.compare_digest(c["qt_k"].value, TOKEN)

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def reject(self, code, msg, ctype="text/plain; charset=utf-8"):
        # 请求体没读完就拒绝时，必须关闭连接
        self.close_connection = True
        self.send(code, msg, ctype, headers={"Connection": "close"})

    def read_json(self, limit=2 * 1024 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # --- routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path
        if path == "/":
            if q.get("k", [""])[0] == TOKEN:
                return self.send(302, "", headers={
                    "Location": "/",
                    "Set-Cookie": f"qt_k={TOKEN}; Max-Age=315360000; Path=/; SameSite=Lax; HttpOnly"})
            if not self.authed():
                return self.send(403, DENIED_HTML, "text/html; charset=utf-8")
            return self.send(200, PAGE_HTML, "text/html; charset=utf-8")
        if path == "/favicon.ico":
            return self.send(204)
        if not self.authed():
            return self.send(403, "forbidden")
        if path == "/api/state":
            return self.json({"files": list_files(), "texts": TEXTS[::-1]})
        if path == "/api/upload/status":
            uid = q.get("id", [""])[0]
            with LOCK:
                if uid in FINISHED:
                    return self.json(FINISHED[uid])
                up = UPLOADS.get(uid)
                size = os.path.getsize(up["tmp"]) if up and os.path.exists(up["tmp"]) else 0
                return self.json({"size": size, "done": False, "busy": bool(up and up["busy"])})
        if path == "/api/info" and self.is_local():
            ips = lan_ips()
            try:
                free = shutil.disk_usage(SHARE).free
            except OSError:
                free = -1
            return self.json({"url": access_url(ips[0]), "urls": [access_url(i) for i in ips],
                              "share": SHARE, "free": free, "platform": "windows"})
        if path == "/api/qr.svg" and self.is_local():
            url = q.get("u", [access_url()])[0]
            return self.send(200, qr_svg(url), "image/svg+xml")
        if path.startswith("/d/"):
            return self.download(urllib.parse.unquote(path[3:]), "inline" in q)
        self.send(404, "not found")

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if not self.authed():
            return self.reject(403, "forbidden")
        try:
            if u.path == "/api/upload":
                return self.upload(q)
            if u.path == "/api/zip":                 # 表单提交 names=[...]（JSON），返回 zip 下载
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8 * 1024 * 1024:
                    raise ValueError("too large")
                form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
                names = json.loads(form.get("names", ["[]"])[0])
                if not isinstance(names, list):
                    raise ValueError("names")
                return self.send_zip(names)
            if u.path == "/api/upload/cancel":
                uid = str(self.read_json().get("id", ""))
                with LOCK:
                    up = UPLOADS.get(uid)
                    if up:
                        up["cancelled"] = True
                        if not up["busy"]:
                            UPLOADS.pop(uid, None)
                            try:
                                os.remove(up["tmp"])
                            except OSError:
                                pass
                return self.json({"ok": True})
            if u.path == "/api/delete":
                name = self.read_json().get("name", "")
                folder = SHARE
                p = os.path.join(folder, name)
                if name and os.path.dirname(os.path.abspath(p)) == os.path.abspath(folder) and os.path.isfile(p):
                    os.remove(p)
                    with LOCK:
                        META.pop(_key(folder, name), None); _save("meta.json", META)
                elif name in LINKS:                  # 原位置分享：只从列表移除，电脑上的原文件不动
                    with LOCK:
                        LINKS.pop(name, None); _save("links.json", LINKS)
                return self.json({"ok": True})
            if u.path == "/api/clear":
                self.read_json()
                res = clear_all()
                print(f"  已清空：{res['files']} 个文件，{res['texts']} 条文字")
                return self.json({"ok": True, **res})
            if u.path == "/api/pick-files" and self.is_local():
                self.read_json()
                if not DIALOG_LOCK.acquire(blocking=False):
                    return self.json({"ok": False, "error": "选择窗口已经打开了"})
                try:
                    picked = pick_files()
                finally:
                    DIALOG_LOCK.release()
                added = add_links(picked)
                if added:
                    print(f"  → 分享 {len(added)} 个电脑上的文件（原位置，不复制）")
                return self.json({"ok": True, "added": added})
            if u.path == "/api/text":
                text = str(self.read_json().get("text", ""))
                if text.strip():
                    with LOCK:
                        TEXTS.append({"id": secrets.token_hex(4), "text": text,
                                      "from": device_of(self.headers.get("User-Agent")), "t": time.time()})
                        del TEXTS[:-200]
                        _save("texts.json", TEXTS)
                return self.json({"ok": True})
            if u.path == "/api/text/delete":
                tid = self.read_json().get("id")
                with LOCK:
                    TEXTS[:] = [t for t in TEXTS if t["id"] != tid]
                    _save("texts.json", TEXTS)
                return self.json({"ok": True})
            if u.path == "/api/open" and self.is_local():
                self.read_json()
                os.startfile(SHARE)
                return self.json({"ok": True})
            if u.path == "/api/choose-dir" and self.is_local():
                self.read_json()
                if not DIALOG_LOCK.acquire(blocking=False):
                    return self.json({"ok": False, "error": "选择窗口已经打开了"})
                try:
                    picked = pick_folder(SHARE)
                finally:
                    DIALOG_LOCK.release()
                if not picked:
                    return self.json({"ok": False, "cancelled": True})
                try:
                    folder = set_share(picked)
                except OSError as e:
                    return self.json({"ok": False, "error": f"这个文件夹不能写入：{e}"})
                print(f"  保存位置已改为: {folder}")
                return self.json({"ok": True, "share": folder})
        except (ValueError, json.JSONDecodeError):
            return self.reject(400, "bad request")
        self.reject(404, "not found")

    # --- 接收 length 字节，追加写入 path；收网络和写硬盘在两个线程里同时进行
    #     中途断开时，已经收到的字节都会写进文件，所以文件大小 = 已成功收到的字节数（可续传）
    def recv_to_file(self, path, length):
        q_ = queue.Queue(maxsize=16)
        werr = []

        def writer(f):
            while True:
                b = q_.get()
                if b is None:
                    return
                if not werr:
                    try:
                        f.write(b)
                    except Exception as e:
                        werr.append(e)

        remaining = length
        with open(path, "ab", buffering=0) as f:
            wt = threading.Thread(target=writer, args=(f,), daemon=True)
            wt.start()
            try:
                pre = self.rfile.peek(0)[:remaining] if remaining > 0 and hasattr(self.rfile, "peek") else b""
                if pre:
                    self.rfile.read(len(pre)); q_.put(bytes(pre)); remaining -= len(pre)
                sock = self.connection
                while remaining > 0 and not werr:
                    want = min(CHUNK * 4, remaining)
                    buf = bytearray(want); mv = memoryview(buf); filled = 0
                    try:
                        while filled < want:
                            n = sock.recv_into(mv[filled:])
                            if not n:
                                raise ConnectionError("client disconnected")
                            filled += n
                    finally:
                        if filled:
                            q_.put(mv[:filled])
                    remaining -= filled
            finally:
                q_.put(None)
                wt.join()
        if werr:
            raise werr[0]

    # --- 分块上传：POST /api/upload?id=&name=&offset=&total=&mt=   请求体 = 文件的一段原始字节
    def upload(self, q):
        g = lambda k, d="": q.get(k, [d])[0]
        uid = g("id")
        try:
            offset, total = int(g("offset", "0")), int(g("total", "-1"))
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            return self.reject(400, "bad request")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", uid) or offset < 0 or total < 0 or length < 0:
            return self.reject(400, "bad request")

        def conflict(size, busy=False):
            # 先把这次的请求体读完丢掉（最多一块），回复才能可靠送达客户端
            if length <= 64 * 1024 * 1024:
                try:
                    rem = length
                    while rem > 0:
                        b = self.rfile.read(min(CHUNK, rem))
                        if not b:
                            break
                        rem -= len(b)
                    return self.json({"size": size, "busy": busy}, 409)
                except OSError:
                    self.close_connection = True
                    return
            return self.reject(409, json.dumps({"size": size, "busy": busy}), "application/json")

        with LOCK:
            if uid in FINISHED:                      # 已经传完，只是上次的回复在网络里丢了
                self.close_connection = True
                return self.send(200, json.dumps(FINISHED[uid]), "application/json", {"Connection": "close"})
            up = UPLOADS.get(uid)
            if up is None:
                if offset != 0:                      # 服务重启过，只能从头传
                    return conflict(0)
                folder = SHARE
                if total > shutil.disk_usage(folder).free - RESERVE:
                    return self.reject(507, "电脑磁盘空间不足")
                up = {"dir": folder, "tmp": os.path.join(folder, f".{uid}.part"), "name": safe_name(g("name", "file")),
                      "total": total, "busy": False, "cancelled": False}
                open(up["tmp"], "wb").close()
                UPLOADS[uid] = up
            if up["busy"]:                           # 上一次断掉的连接还没超时
                return conflict(os.path.getsize(up["tmp"]), True)
            size = os.path.getsize(up["tmp"])
            if offset != size or offset + length > up["total"]:
                return conflict(size)
            up["busy"] = True

        ok = True
        try:
            self.recv_to_file(up["tmp"], length)
        except Exception:
            ok = False
        with LOCK:
            up["busy"] = False
            if up["cancelled"]:
                UPLOADS.pop(uid, None)
                try:
                    os.remove(up["tmp"])
                except OSError:
                    pass
                return self.reject(410, "cancelled")
            size = os.path.getsize(up["tmp"])
        if not ok:
            self.close_connection = True
            return

        if size < up["total"]:
            return self.json({"size": size, "done": False})

        try:
            mt = float(g("mt", "0")) / 1000
            if mt > 0:
                os.utime(up["tmp"], (mt, mt))        # 保留原文件的修改时间
        except Exception:
            pass
        who = device_of(self.headers.get("User-Agent"))
        with LOCK:
            final = unique_name(up["dir"], up["name"])
            os.rename(up["tmp"], os.path.join(up["dir"], final))
            UPLOADS.pop(uid, None)
            FINISHED[uid] = {"size": size, "done": True, "name": final}
            while len(FINISHED) > 500:
                FINISHED.pop(next(iter(FINISHED)))
            META[_key(up["dir"], final)] = {"from": who, "t": time.time()}
            _save("meta.json", META)
        crc_later(os.path.join(up["dir"], final))
        print(f"  ← 收到 {final}  ({fmt_size(size)}，来自 {who})")
        self.json({"size": size, "done": True, "name": final})

    # --- 下载：支持断点续传/视频拖动（Range）
    def download(self, name, inline):
        p = file_path(name)
        if not p:
            return self.send(404, "not found")
        size = os.path.getsize(p)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip()) if rng else None
        if m and size > 0:
            a, b = m.groups()
            if a:
                start = int(a); end = min(int(b), size - 1) if b else size - 1
            elif b:
                start = max(0, size - int(b))
            if start > end or start >= size:
                return self.send(416, "", headers={"Content-Range": f"bytes */{size}"})
            code = 206
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        ascii_name = name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
        disp = "inline" if inline else "attachment"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1 if size else 0))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("Content-Disposition",
                         f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(name)}")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD" or size == 0:
            return
        try:
            with open(p, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionError, OSError):
            self.close_connection = True

    # --- 多选打包下载
    def send_zip(self, names):
        ok, seen = [], set()
        for n in names:
            p = file_path(n) if isinstance(n, str) and n not in seen else None
            if p:
                seen.add(n); ok.append((n, p))
        if not ok:
            return self.send(404, "没有可下载的文件（可能已被删除）")
        try:
            total, parts = zip_plan(ok)
        except OSError as e:
            return self.send(500, f"打包失败：{e}")
        zname = time.strftime("快传-%Y%m%d-%H%M%S") + f"-{len(ok)}个文件.zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(total))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition", time.strftime('attachment; filename="QuickTransfer-%Y%m%d-%H%M%S.zip"; ')
                         + f"filename*=UTF-8''{urllib.parse.quote(zname)}")
        self.end_headers()
        try:
            for x in parts:
                if isinstance(x, bytes):
                    self.wfile.write(x)
                    continue
                p, rem = x
                with open(p, "rb") as f:
                    while rem > 0:
                        b = f.read(min(4 * CHUNK, rem))
                        if not b:
                            raise OSError("file shrank while zipping")
                        self.wfile.write(b)
                        rem -= len(b)
        except (ConnectionError, OSError):
            self.close_connection = True


DENIED_HTML = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>快传</title><body style="font-family:system-ui;padding:40px 24px;text-align:center;color:#333">
<h2>需要扫码进入</h2><p>请用手机扫描电脑上「快传」页面里的二维码。</p></body>"""

PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="快传">
<meta name="theme-color" content="#f4f5f7">
<title>快传</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--ink:#16181d;--sub:#6b7280;--line:#e6e8ec;--acc:#2563eb;--acc2:#e8efff;--ok:#16a34a;--bad:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#111215;--card:#1b1d22;--ink:#eceef2;--sub:#9096a1;--line:#2a2d34;--acc:#5b8cff;--acc2:#1f2a44;--ok:#3fbf6f;--bad:#f87171}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",system-ui,sans-serif}
.wrap{max-width:880px;margin:0 auto;padding:16px 14px calc(40px + env(safe-area-inset-bottom))}
header{display:flex;align-items:center;gap:10px;margin:4px 2px 14px}
header h1{font-size:20px;margin:0;font-weight:700;letter-spacing:.5px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok)}
.dot.off{background:var(--bad)}
#status{color:var(--sub);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:14px}
.card h2{font-size:14px;margin:0 0 12px;color:var(--sub);font-weight:600;display:flex;justify-content:space-between;align-items:center}
.grid{display:grid;gap:14px}
@media (min-width:760px){.grid.pc{grid-template-columns:300px 1fr}}
.pcpanel{text-align:center}
.pcpanel img{width:100%;max-width:240px;aspect-ratio:1;border-radius:10px;border:1px solid var(--line);background:#fff;display:block;margin:0 auto 10px}
.url{font:12px ui-monospace,Consolas,monospace;color:var(--sub);word-break:break-all;margin-bottom:10px;user-select:all}
.loc{text-align:left;border-top:1px solid var(--line);padding-top:12px;margin-top:4px}
.loclabel{font-size:12px;color:var(--sub);font-weight:600}
.locpath{font-size:13px;word-break:break-all;margin:2px 0}
.locfree{font-size:12px;color:var(--sub);margin-bottom:8px}
.locbtns{display:flex;gap:8px}
.tips{text-align:left;color:var(--sub);font-size:12.5px;margin:10px 0 0;padding-left:18px}
.tips li{margin:3px 0}
.drop{border:2px dashed var(--line);border-radius:12px;padding:22px 12px;text-align:center;transition:.15s}
.drop.over{border-color:var(--acc);background:var(--acc2)}
.drop p{margin:8px 0 0;color:var(--sub);font-size:13px}
button,.btn{appearance:none;border:0;border-radius:10px;padding:10px 18px;font:inherit;font-weight:600;cursor:pointer;background:var(--acc);color:#fff;text-decoration:none;display:inline-block}
.btn.big{padding:14px 30px;font-size:16px}
.btn.ghost,button.ghost{background:var(--acc2);color:var(--acc)}
button.sm,.btn.sm{padding:6px 12px;font-size:13px;border-radius:8px}
button.danger{background:transparent;color:var(--sub)}
button.danger.armed{background:var(--bad);color:#fff}
#queue:empty{display:none}
#queue{margin-top:12px}
.q{padding:8px 0;border-top:1px solid var(--line);font-size:13px}
.q .row{display:flex;justify-content:space-between;gap:8px}
.q .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.q .s{color:var(--sub);white-space:nowrap}
.bar{height:5px;background:var(--line);border-radius:3px;margin-top:6px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--acc);transition:width .2s}
.q.done .bar i{background:var(--ok)}
.q.err .bar i{background:var(--bad)}
textarea{width:100%;min-height:76px;resize:vertical;border:1px solid var(--line);border-radius:10px;padding:10px;font:inherit;background:var(--bg);color:var(--ink)}
.trow{display:flex;justify-content:flex-end;margin-top:8px}
.list{margin:0;padding:0;list-style:none}
.item{display:flex;align-items:center;gap:12px;padding:10px 0;border-top:1px solid var(--line)}
.item:first-child{border-top:0}
#files .item{padding:10px 8px;margin:0 -8px;border-radius:10px}
#files .item.sel{background:var(--acc2)}
#files .meta{cursor:pointer}
.ck{flex:none;width:22px;height:22px;margin:0;accent-color:var(--acc);cursor:pointer}
@media (max-width:520px){#files .rowdel{display:none}#files .item{gap:10px}#files .ico{width:40px;height:40px}}   /* 手机上：勾选后用底部栏删除，给文件名留出空间 */
#selbar{position:fixed;left:0;right:0;bottom:0;z-index:5;background:var(--card);border-top:1px solid var(--line);box-shadow:0 -6px 20px rgba(0,0,0,.08);padding:10px 14px calc(10px + env(safe-area-inset-bottom))}
#selbar>div{max-width:880px;margin:0 auto;display:flex;align-items:center;gap:8px}
#selInfo{flex:1;min-width:0;font-size:13px;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#selInfo b{color:var(--ink);font-size:15px}
body.selecting .wrap{padding-bottom:calc(100px + env(safe-area-inset-bottom))}
body.selecting #toast{bottom:calc(84px + env(safe-area-inset-bottom))}
.hint{margin:0 0 12px;color:var(--sub);font-size:13px}
#clearAll{border:1px solid var(--line);padding:9px 22px}
.ico{flex:none;width:44px;height:44px;border-radius:9px;background:var(--acc2);color:var(--acc);display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;overflow:hidden}
.ico img{width:100%;height:100%;object-fit:cover}
.meta{flex:1;min-width:0}
.meta .n{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:500}
.meta .s{color:var(--sub);font-size:12px}
.acts{display:flex;gap:6px;flex:none}
.txt{white-space:pre-wrap;word-break:break-word;flex:1;min-width:0;font-size:14px}
.txt .s{display:block;color:var(--sub);font-size:12px;margin-top:2px}
.empty{color:var(--sub);font-size:13px;text-align:center;padding:14px 0}
#toast{position:fixed;left:50%;bottom:calc(30px + env(safe-area-inset-bottom));transform:translateX(-50%);background:rgba(20,20,24,.9);color:#fff;padding:8px 16px;border-radius:20px;font-size:13px;opacity:0;transition:.2s;pointer-events:none}
#toast.show{opacity:1}
.hide{display:none!important}
</style>
</head>
<body>
<div class="wrap">
  <header><h1>快传</h1><span class="dot" id="dot"></span><span id="status">已连接</span></header>

  <div class="grid" id="grid">
    <div class="card pcpanel hide" id="pcpanel">
      <h2>手机扫码连接</h2>
      <img id="qr" alt="二维码">
      <div class="url" id="url"></div>
      <div id="urls" style="display:flex;flex-wrap:wrap;gap:6px;justify-content:center;margin-bottom:10px"></div>
      <div class="loc">
        <div class="loclabel">保存位置</div>
        <div class="locpath" id="share"></div>
        <div class="locfree" id="free"></div>
        <div class="locbtns"><button class="ghost sm" id="chooseDir">更改位置</button><button class="ghost sm" id="openDir">打开文件夹</button></div>
      </div>
      <ul class="tips hide" id="tipsPhone">
        <li>另一台手机（iPhone/安卓）连同一个 Wi-Fi，或者连上本机的热点（不需要流量）</li>
        <li>用相机或浏览器扫上面的码，两边就能互相发文件、发文字</li>
        <li>对方发来的文件存在本机「下载/快传」文件夹，相册里也能看到照片视频</li>
        <li>传大文件时请保持本应用在运行（通知栏可看到）</li>
      </ul>
      <ul class="tips" id="tipsPc">
        <li>手机和电脑连同一个 Wi-Fi（或电脑连手机热点）</li>
        <li>安卓/iPhone 用相机或浏览器扫码，之后可「添加到主屏幕」</li>
        <li>两台手机都扫码，就能手机↔手机互传</li>
        <li>点「选择文件」直接分享电脑上的原文件，不复制、不占空间（拖进页面或粘贴的会复制一份）</li>
        <li>用完点最下面的「用完清空」，收到的文件和文字一次删干净</li>
      </ul>
    </div>

    <div>
      <div class="card">
        <h2>发送文件</h2>
        <div class="drop" id="drop">
          <label class="btn big">选择文件<input type="file" id="pick" multiple hidden></label>
          <p id="dropHint">原文件直传，不压缩</p>
        </div>
        <div id="queue"></div>
      </div>

      <div class="card">
        <h2>发送文字</h2>
        <textarea id="text" placeholder="粘贴链接、验证码、一段话…"></textarea>
        <div class="trow"><button id="sendText">发送</button></div>
        <ul class="list" id="texts" style="margin-top:8px"></ul>
      </div>

      <div class="card">
        <h2><span>共享文件 <span id="count"></span></span><button class="ghost sm hide" id="selAll">全选</button></h2>
        <ul class="list" id="files"></ul>
      </div>

      <div class="card hide" id="clearCard">
        <h2>用完清空</h2>
        <p class="hint" id="clearHint"></p>
        <button class="danger" id="clearAll">清空</button>
      </div>
    </div>
  </div>
</div>
<div id="selbar" class="hide"><div>
  <div id="selInfo"></div>
  <button class="ghost sm" id="selNone">取消</button>
  <button class="danger sm" id="selDel">删除</button>
  <button class="sm" id="selDl">下载</button>
</div></div>
<div id="toast"></div>

<script>
const $ = s => document.querySelector(s);
const isLocal = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
const isTouch = matchMedia('(pointer:coarse)').matches;
const IMG = /\.(jpe?g|png|gif|webp|bmp|avif)$/i;
const PREVIEW = /\.(jpe?g|png|gif|webp|bmp|avif|mp4|mov|m4v|webm|mp3|m4a|wav|pdf|txt)$/i;
let platform = '';

function fmtSize(n){ const u=['B','KB','MB','GB','TB']; let i=0; while(n>=1024&&i<u.length-1){n/=1024;i++} return (i?n.toFixed(n<10?2:1):n)+' '+u[i]; }
function fmtTime(t){ const d=new Date(t*1000), now=new Date(); const p=x=>String(x).padStart(2,'0');
  const hm=p(d.getHours())+':'+p(d.getMinutes());
  return d.toDateString()===now.toDateString()? '今天 '+hm : (d.getMonth()+1)+'/'+d.getDate()+' '+hm; }
function el(tag, attrs={}, ...kids){ const e=document.createElement(tag);
  for(const [k,v] of Object.entries(attrs)){ if(k==='class') e.className=v; else if(k.startsWith('on')) e.addEventListener(k.slice(2),v); else e.setAttribute(k,v); }
  for(const k of kids) e.append(k); return e; }
let toastT; function toast(m){ const t=$('#toast'); t.textContent=m; t.classList.add('show'); clearTimeout(toastT); toastT=setTimeout(()=>t.classList.remove('show'),1800); }
function post(url, obj){ return fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(obj)}); }

// 两次点击确认删除（避免弹窗）
function armButton(btn, action){
  let t;
  btn.addEventListener('click', () => {
    const label=btn.dataset.label||btn.textContent;
    if(btn.classList.contains('armed')){ clearTimeout(t); btn.classList.remove('armed'); btn.textContent=label; action(); return; }
    btn.dataset.label=label; btn.classList.add('armed'); btn.textContent='确认';
    t=setTimeout(()=>{ btn.classList.remove('armed'); btn.textContent=label; }, 4000);
  });
}

async function copyText(t){
  try{ if(navigator.clipboard && window.isSecureContext){ await navigator.clipboard.writeText(t); return toast('已复制'); } }catch(e){}
  const ta=el('textarea',{readonly:''}); ta.value=t; ta.style.cssText='position:fixed;top:0;left:0;opacity:0';
  document.body.append(ta); ta.focus(); ta.select(); ta.setSelectionRange(0,t.length);
  let ok=false; try{ ok=document.execCommand('copy'); }catch(e){} ta.remove();
  toast(ok?'已复制':'复制失败，请长按文字手动复制');
}

// ---------- 状态轮询
let last='';
async function refresh(){
  try{
    const r=await fetch('/api/state',{cache:'no-store'});
    if(r.status===403){ location.reload(); return; }
    const s=await r.text();
    $('#dot').classList.remove('off'); $('#status').textContent='已连接';
    if(s!==last){ last=s; render(JSON.parse(s)); }
  }catch(e){ $('#dot').classList.add('off'); $('#status').textContent='连接断开，正在重试…'; }
}
function render(st){
  const fl=$('#files'); fl.replaceChildren();
  files=st.files;
  $('#count').textContent = st.files.length ? '· '+st.files.length : '';
  if(!st.files.length) fl.append(el('li',{class:'empty'},'还没有文件'));
  for(const f of st.files){
    const ck=el('input',{type:'checkbox',class:'ck','aria-label':'选择 '+f.name});
    ck.addEventListener('change',()=>{ ck.checked? sel.add(f.name) : sel.delete(f.name); selUpdate(); });
    const href='/d/'+encodeURIComponent(f.name);
    const ext=(f.name.split('.').pop()||'').slice(0,4).toUpperCase();
    const ico=el('div',{class:'ico'});
    if(IMG.test(f.name) && f.size<25*1024*1024) ico.append(el('img',{src:href+'?inline=1&v='+f.t,loading:'lazy',alt:''}));
    else ico.textContent = f.name.includes('.')? ext : 'FILE';
    const acts=el('div',{class:'acts'});
    if(PREVIEW.test(f.name)) acts.append(el('a',{class:'btn ghost sm',href:href+'?inline=1&v='+f.t,target:'_blank'},'打开'));
    if(!(isLocal && platform==='android')) acts.append(el('a',{class:'btn sm',href:href,download:f.name},'下载'));
    const del=el('button',{class:'danger sm rowdel'}, f.kind==='link' ? '移除' : '删除');   // 原位置分享：只取消分享
    armButton(del, async()=>{ await post('/api/delete',{name:f.name}); refresh(); });
    acts.append(del);
    const meta=el('div',{class:'meta',onclick:()=>{ sel.has(f.name)? sel.delete(f.name) : sel.add(f.name); selUpdate(); }},
      el('div',{class:'n',title:f.name},f.name), el('div',{class:'s'}, fmtSize(f.size)+' · '+f.from+' · '+fmtTime(f.t)));
    const li=el('li',{class:'item'}, ck, ico, meta, acts); li.dataset.n=f.name;
    fl.append(li);
  }
  selUpdate(); clearUpdate(st);
  const tl=$('#texts'); tl.replaceChildren();
  for(const t of st.texts){
    const del=el('button',{class:'danger sm'},'删除');
    armButton(del, async()=>{ await post('/api/text/delete',{id:t.id}); refresh(); });
    tl.append(el('li',{class:'item'},
      el('div',{class:'txt'}, t.text, el('span',{class:'s'}, t.from+' · '+fmtTime(t.t))),
      el('div',{class:'acts'}, el('button',{class:'ghost sm',onclick:()=>copyText(t.text)},'复制'), del)));
  }
}
setInterval(refresh, 2000);
document.addEventListener('visibilitychange', ()=>{ if(!document.hidden) refresh(); });

// ---------- 多选：全选 / 打包下载 / 批量删除
let files=[]; const sel=new Set(); let leaving=false;
function selUpdate(){
  const names=new Set(files.map(f=>f.name));
  for(const n of [...sel]) if(!names.has(n)) sel.delete(n);          // 已被删掉的文件自动取消选择
  document.querySelectorAll('#files .item').forEach(li=>{ if(!li.dataset.n) return;
    const on=sel.has(li.dataset.n); li.classList.toggle('sel',on); li.querySelector('.ck').checked=on; });
  const n=sel.size, bytes=files.reduce((a,f)=>a+(sel.has(f.name)?f.size:0),0);
  $('#selAll').classList.toggle('hide', !files.length);
  $('#selAll').textContent = n && n===files.length ? '取消全选' : '全选';
  $('#selbar').classList.toggle('hide', !n); document.body.classList.toggle('selecting', !!n);
  $('#selInfo').replaceChildren('已选 ', el('b',{},String(n)), ' 个 · '+fmtSize(bytes));
  $('#selDl').classList.toggle('hide', isLocal && platform==='android');   // 本机就是安卓：文件已经在手机上了
  $('#selDl').textContent = n>1 ? '打包下载' : '下载';
  const allLinks = n && files.every(f=>!sel.has(f.name) || f.kind==='link');
  const d=$('#selDel'); d.dataset.label = allLinks ? '移除' : '删除';
  if(!d.classList.contains('armed')) d.textContent=d.dataset.label;
}
// ---------- 用完清空
function clearUpdate(st){
  const own=st.files.filter(f=>f.kind!=='other'), bytes=own.reduce((a,f)=>a+(f.kind==='recv'?f.size:0),0);
  const n=own.length, m=st.texts.length, parts=[];
  if(n) parts.push(n+' 个文件'+(bytes?'（释放 '+fmtSize(bytes)+'）':''));
  if(m) parts.push(m+' 条文字');
  $('#clearCard').classList.toggle('hide', !n && !m);
  $('#clearHint').textContent='一次删掉快传收到和发出的 '+parts.join('、')+'。电脑上直接分享的原文件、你自己放进保存文件夹的其他文件都不会被删。';
}
armButton($('#clearAll'), async()=>{
  try{ const r=await (await post('/api/clear',{})).json();
    sel.clear(); toast('已清空：'+r.files+' 个文件、'+r.texts+' 条文字'); last=''; refresh();
  }catch(e){ toast('清空失败'); }
});
$('#selAll').onclick=()=>{ if(sel.size===files.length) sel.clear(); else files.forEach(f=>sel.add(f.name)); selUpdate(); };
$('#selNone').onclick=()=>{ sel.clear(); selUpdate(); };
armButton($('#selDel'), async()=>{
  const list=[...sel]; let done=0;
  for(const n of list){ try{ if((await post('/api/delete',{name:n})).ok) done++; }catch(e){} }
  sel.clear(); toast('已删除 '+done+' 个文件'); last=''; refresh();
});
$('#selDl').onclick=()=>{
  const list=files.filter(f=>sel.has(f.name)).map(f=>f.name);
  if(!list.length) return;
  if(list.length===1){ const a=el('a',{href:'/d/'+encodeURIComponent(list[0]),download:list[0]}); document.body.append(a); a.click(); a.remove(); return; }
  // 多个文件：服务器现场打包成一个 zip（不压缩，原样存储），iPhone 在「文件」App 里点一下就能解开
  const fm=el('form',{method:'POST',action:'/api/zip'}); const inp=el('input',{type:'hidden',name:'names'});
  inp.value=JSON.stringify(list); fm.append(inp); document.body.append(fm);
  leaving=true; setTimeout(()=>leaving=false, 3000);
  fm.submit(); fm.remove();
  toast('正在打包 '+list.length+' 个文件，马上开始下载…');
};
refresh();

// ---------- 上传
const queue=[]; let active=0; const MAX=2;
function addFiles(list){
  for(const f of list){
    const bar=el('i'); const s=el('span',{class:'s'},'等待中');
    const cancel=el('button',{class:'danger sm'},'取消');
    const row=el('div',{class:'q'}, el('div',{class:'row'}, el('span',{class:'n'},f.name), el('span',{}, s, ' ', cancel)), el('div',{class:'bar'},bar));
    $('#queue').prepend(row);
    const job={f,row,bar,s,cancel,xhr:null,dead:false,id:Date.now().toString(36)+Math.random().toString(36).slice(2,10)};
    cancel.onclick=()=>{ job.dead=true; if(job.xhr) job.xhr.abort(); row.remove(); post('/api/upload/cancel',{id:job.id}).catch(()=>{}); };
    queue.push(job);
  }
  pump();
}
function pump(){
  while(active<MAX && queue.length){
    const j=queue.shift(); if(j.dead) continue;
    active++; upload(j).finally(()=>{ active--; pump(); refresh(); });
  }
}
// 分块上传：每块 32MB，断网自动重试并从断点继续，大文件（几 GB）也不怕中途掉线
const PIECE=32*1024*1024;
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function fmtDur(s){ if(!isFinite(s)||s<0) return ''; s=Math.round(s); if(s<60) return s+'秒'; if(s<3600) return Math.floor(s/60)+'分'+(s%60)+'秒'; return Math.floor(s/3600)+'时'+Math.floor(s%3600/60)+'分'; }
function showProgress(j, sent){
  const tot=j.f.size||1, p=Math.min(sent/tot,1);
  const sec=(performance.now()-j.t0)/1000, speed=(sent-j.startAt)/Math.max(sec,.001);
  j.bar.style.width=(p*100).toFixed(1)+'%';
  j.s.textContent=(p*100).toFixed(p<.1?1:0)+'% · '+fmtSize(sent)+' / '+fmtSize(j.f.size)+' · '+fmtSize(speed)+'/s'
    +(sec>3&&speed>0? ' · 剩余 '+fmtDur((tot-sent)/speed):'');
}
function sendPiece(j, offset){
  return new Promise((resolve, reject)=>{
    const end=Math.min(offset+PIECE, j.f.size);
    const x=new XMLHttpRequest(); j.xhr=x;
    x.open('POST','/api/upload?id='+j.id+'&offset='+offset+'&total='+j.f.size+'&mt='+(j.f.lastModified||0)+'&name='+encodeURIComponent(j.f.name));
    x.upload.onprogress=e=>showProgress(j, offset+e.loaded);
    x.onload=()=>{
      let d={}; try{ d=JSON.parse(x.responseText); }catch(e){}
      if(x.status===200) resolve(d);
      else if(x.status===409 && typeof d.size==='number') resolve({size:d.size, busy:d.busy, conflict:true});
      else if(x.status===0 || x.status>=500 && x.status!==507) reject({retry:true, msg:'服务器出错 '+x.status});
      else reject({retry:false, msg:'失败 ('+x.status+') '+(x.responseText||'')});
    };
    x.onerror=()=>reject({retry:true, msg:'网络中断'});
    x.onabort=()=>reject({abort:true});
    x.send(j.f.slice(offset, end));
  });
}
async function upload(j){
  j.t0=performance.now(); j.startAt=0;
  let offset=0, fails=0, resync=false;
  while(!j.dead){
    try{
      let d;
      if(resync){   // 断线后先问服务器已经收到多少，再从那里接着传
        d=await (await fetch('/api/upload/status?id='+j.id,{cache:'no-store'})).json();
        resync=false;
        if(d.busy){ j.s.textContent='等待上次连接释放后继续…'; await sleep(2000); resync=true; continue; }
        if(!d.done){ offset=d.size; j.startAt=Math.min(j.startAt, offset); continue; }
      } else d=await sendPiece(j, offset);
      if(d.done){
        const sec=(performance.now()-j.t0)/1000;
        j.row.classList.add('done'); j.bar.style.width='100%';
        j.s.textContent='完成 · '+fmtSize(j.f.size)+' · 用时 '+fmtDur(sec)+(sec>1?' · 平均 '+fmtSize(j.f.size/sec)+'/s':''); j.cancel.remove();
        setTimeout(()=>j.row.remove(), 8000);
        return;
      }
      if(d.conflict && d.busy){ j.s.textContent='等待上次连接释放后继续…'; await sleep(2000); continue; }
      if(d.conflict){ offset=d.size; j.startAt=Math.min(j.startAt, offset); continue; }  // 从服务器实际收到的位置续传
      offset=d.size; fails=0;
    }catch(e){
      if(e.abort||j.dead) return;
      if(e.retry===false || ++fails>100){ j.row.classList.add('err'); j.s.textContent=e.msg; return; }
      j.s.textContent=(e.msg||'网络中断')+'，'+Math.min(fails,5)+' 秒后自动续传（第 '+fails+' 次）…';
      await sleep(Math.min(fails,5)*1000);
      resync=true;
    }
  }
}
window.addEventListener('beforeunload', e=>{ if((active||queue.length) && !leaving){ e.preventDefault(); e.returnValue=''; } });
$('#pick').addEventListener('change', e=>{ addFiles(e.target.files); e.target.value=''; });
$('#pick').parentElement.addEventListener('click', async e=>{
  if(!(isLocal && platform==='windows')) return;     // 电脑本机：不走浏览器上传（那样会复制一份）
  e.preventDefault();
  toast('请在弹出的窗口里选择文件（可以多选）');
  try{ const r=await (await post('/api/pick-files',{})).json();
    if(r.ok && r.added.length){ toast('已分享 '+r.added.length+' 个文件，原文件不复制'); last=''; refresh(); }
    else if(r.error) toast(r.error);
  }catch(err){ toast('打开选择窗口失败'); }
});

const drop=$('#drop');
['dragenter','dragover'].forEach(ev=>document.addEventListener(ev,e=>{ e.preventDefault(); drop.classList.add('over'); }));
['dragleave','drop'].forEach(ev=>document.addEventListener(ev,e=>{ e.preventDefault(); if(ev==='drop'||!e.relatedTarget) drop.classList.remove('over'); }));
document.addEventListener('drop', e=>{ if(e.dataTransfer.files.length) addFiles(e.dataTransfer.files); });
document.addEventListener('paste', e=>{
  if(e.target===$('#text')) return;
  const files=[...(e.clipboardData?.files||[])];
  if(files.length){ e.preventDefault(); addFiles(files); }
});
if(!isTouch) $('#dropHint').textContent='也可以把文件拖到这里，或 Ctrl+V 粘贴 · 原文件直传，不压缩';

// ---------- 文字
async function sendText(){
  const v=$('#text').value; if(!v.trim()) return;
  const r=await post('/api/text',{text:v});
  if(r.ok){ $('#text').value=''; toast('已发送'); refresh(); } else toast('发送失败');
}
$('#sendText').onclick=sendText;
$('#text').addEventListener('keydown', e=>{ if(e.key==='Enter' && (e.ctrlKey||e.metaKey)) sendText(); });

// ---------- 电脑端面板
if(isLocal){
  $('#pcpanel').classList.remove('hide'); $('#grid').classList.add('pc');
  let urlsKey='', chosen='';
  const showUrl=u=>{ chosen=u; $('#url').textContent=u; $('#qr').src='/api/qr.svg?u='+encodeURIComponent(u);
    document.querySelectorAll('#urls button').forEach(b=>b.classList.toggle('ghost', b.dataset.u!==u)); };
  const loadInfo=async()=>{ try{ const i=await (await fetch('/api/info')).json();
    const key=(i.urls||[i.url]).join('|');
    if(key!==urlsKey){ urlsKey=key; const box=$('#urls'); box.replaceChildren();
      if((i.urls||[]).length>1){ box.append(el('div',{class:'loclabel',style:'width:100%;text-align:center'},'有多个网络，扫不上就换一个：'));
        i.urls.forEach(u=>{ const b=el('button',{class:'sm ghost','data-u':u,onclick:()=>showUrl(u)}, u.split('/')[2].split(':')[0]); box.append(b); }); }
      showUrl((i.urls||[]).includes(chosen)? chosen : i.url); }
    $('#share').textContent=i.share; $('#free').textContent= i.free>=0 ? '剩余空间 '+fmtSize(i.free) : '文件夹不可用';
    if(i.platform && i.platform!==platform){
      platform=i.platform;
      const phone = platform==='android';
      $('#tipsPhone').classList.toggle('hide', !phone); $('#tipsPc').classList.toggle('hide', phone);
      $('.locbtns').classList.toggle('hide', phone);
      $('#pcpanel h2').textContent = phone ? '另一台手机扫码连接' : '手机扫码连接';
      if(!phone) $('#dropHint').textContent='点「选择文件」直接分享原文件，不占额外空间 · 拖进来或 Ctrl+V 粘贴的会复制一份到保存位置';
      last=''; refresh();
    } }catch(e){} };
  loadInfo(); setInterval(loadInfo, 10000);
  $('#openDir').onclick=()=>post('/api/open',{});
  $('#chooseDir').onclick=async()=>{
    toast('请在弹出的窗口里选择文件夹');
    try{ const r=await (await post('/api/choose-dir',{})).json();
      if(r.ok){ toast('已改为 '+r.share); last=''; loadInfo(); refresh(); }
      else if(r.error) toast(r.error);
    }catch(e){ toast('更改失败'); }
  };
}
</script>
</body>
</html>
"""


class Server(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会让第二个程序也绑定同一个端口（两个快传抢 8765，扫码进错门）；改成独占
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def running_instance(port):
    """本机这个端口上是不是已经开着一个快传（重复双击时直接打开它，而不是再开一个）"""
    import http.client
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        c.request("GET", "/api/info")
        r = c.getresponse()
        ok = r.status == 200 and (r.getheader("Server") or "").startswith("QuickTransfer/")
        r.read()
        return ok
    except Exception:
        return False


def clean_old_unpacks():
    """exe 每次运行会把自身解压到系统临时文件夹（约 13MB），正常关闭时自动删除；
    但被强制结束/断电时会留下。这里在启动时删掉以前留下的——只删带快传标记、且没有在运行的那些。"""
    me = getattr(sys, "_MEIPASS", None)
    if not me:
        return
    tmp = os.path.dirname(me)
    try:
        entries = list(os.scandir(tmp))
    except OSError:
        return
    for e in entries:
        try:
            if (not e.is_dir() or not e.name.startswith("_MEI") or os.path.normcase(e.path) == os.path.normcase(me)
                    or not os.path.isfile(os.path.join(e.path, "qt_marker.txt"))):
                continue
            # 判断是否还有快传在用它：正在运行的程序加载着 python3xx.dll，Windows 不允许删除 -> 删除失败就跳过。
            # （不能用"改名"判断：文件被占用时文件夹照样能改名。）先试主 DLL，失败则什么都不动。
            dlls = sorted((x for x in os.listdir(e.path) if x.lower().startswith("python3") and x.lower().endswith(".dll")),
                          key=len, reverse=True)
            for d in dlls:
                os.remove(os.path.join(e.path, d))
            shutil.rmtree(e.path, ignore_errors=True)
        except OSError:
            continue


def main():
    global PORT
    if running_instance(PORT) and "--dir" not in sys.argv:
        print("  快传已经在运行了，直接打开它的页面。（这个窗口 3 秒后自动关闭）")
        if "--no-browser" not in sys.argv:
            webbrowser.open(f"http://127.0.0.1:{PORT}/")
        time.sleep(3)
        return
    threading.Thread(target=clean_old_unpacks, daemon=True).start()
    # 保存位置：命令行 --dir 路径  >  上次在页面里选的  >  默认的「共享文件」
    want = None
    if "--dir" in sys.argv and sys.argv.index("--dir") + 1 < len(sys.argv):
        want = sys.argv[sys.argv.index("--dir") + 1]
    # 上次选的位置在拔掉的U盘/移动硬盘上时，自动退回默认位置（不改动设置，插回去下次照常使用）
    for cand, save in ((want, True), (CONFIG.get("share_dir"), False), (DEFAULT_SHARE, False), (FALLBACK_SHARE, False)):
        if not cand:
            continue
        try:
            set_share(cand, save)
            break
        except OSError as e:
            print(f"  无法使用文件夹 {cand}（{e.strerror or e}），换一个位置")
    else:
        raise SystemExit("找不到可以保存文件的文件夹，请把快传放到「桌面」或「下载」文件夹里再运行。")
    srv = None
    for p in range(PORT, PORT + 20):
        try:
            srv = Server(("0.0.0.0", p), Handler)
            PORT = p
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit(f"端口 {PORT}~{PORT + 19} 都被占用了，可能已经开着一个快传，请先关掉它。")
    srv.daemon_threads = True
    ips = lan_ips()
    print("=" * 56)
    print("  快传 已启动")
    print(f"  共享文件夹: {SHARE}")
    print("  手机浏览器打开（或扫电脑页面上的二维码）:")
    for ip in ips:
        print(f"    {access_url(ip)}")
    print("  关闭此窗口即停止")
    print("=" * 56)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}/")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    try:
        main()
    except (SystemExit, Exception) as e:
        # 双击 exe 运行时，出错窗口会一闪而过；停下来让用户看清原因
        if isinstance(e, SystemExit) and e.code in (None, 0):
            raise
        print("\n  快传 出错了：", e if isinstance(e, SystemExit) else repr(e))
        if getattr(sys, "frozen", False):
            try:
                input("  按回车键关闭…")
            except Exception:
                pass
        sys.exit(1)
