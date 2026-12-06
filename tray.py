# -*- coding: utf-8 -*-
"""
Tfms BS 托盘常驻程序 —— 只用 Python 标准库（ctypes 调 Win32 API），不装任何第三方包。

本文件是托盘的全部实现，会被打包进 BS.exe；tray.pyw 只是源码模式下的三行入口。

作用：
  1. 后台拉起服务进程（源码模式 = server.py；打包后 = BS.exe --server）
  2. 在屏幕右下角通知区域显示图标，右键菜单可以打开界面 / 重启服务 / 打开目录 / 退出
  3. 关闭浏览器不影响后台服务；要停服务就右键「退出」

启动方式：双击 BS.exe（打包版）或「启动BS.vbs」（源码版）
调试方式：python tray.py   （会在当前控制台输出日志）
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import subprocess
import sys
import time
import traceback


def _app_base():
    """打包后 __file__ 在 exe 内部，必须用 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = _app_base()
SERVER_PY = os.path.join(BASE, "server.py")
ICON = os.path.join(BASE, "assets", "tfms.ico")
RUNTIME = os.path.join(BASE, ".runtime")
PORT = 8077
URL = "http://127.0.0.1:%d/" % PORT
MUTEX = "TfmsBSTray_single_instance"

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---- Win32 常量
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAY = WM_APP + 1

NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x01, 0x02, 0x04, 0x10
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x0010, 0x0040
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x0002, 0x0100, 0x0080
MF_STRING, MF_SEPARATOR, MF_GRAYED = 0x0000, 0x0800, 0x0001
CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183

CMD_OPEN, CMD_RESTART, CMD_DATA, CMD_BACKUP, CMD_ABOUT, CMD_QUIT = 1001, 1002, 1003, 1004, 1005, 1006

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
    ]


class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
    ]


# 声明函数原型，避免 64 位下指针被截断（不声明会按 int 传参，句柄高位丢失）
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_longlong
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
user32.RegisterClassW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wt.HWND, wt.HANDLE, wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.CreatePopupMenu.restype = wt.HANDLE
user32.AppendMenuW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.AppendMenuW.restype = wt.BOOL
user32.TrackPopupMenu.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wt.HWND, wt.LPVOID]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.DestroyMenu.argtypes = [wt.HANDLE]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT,
                              ctypes.c_int, ctypes.c_int, wt.UINT]
user32.LoadImageW.restype = wt.HANDLE
user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wt.HANDLE
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.SetLastError.argtypes = [wt.DWORD]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.GetModuleHandleW.restype = wt.HINSTANCE
user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
user32.MessageBoxW.restype = ctypes.c_int
shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATA)]


def log(msg):
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(RUNTIME, exist_ok=True)
        with open(os.path.join(RUNTIME, "tray.log"), "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- 服务控制

def server_up():
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", PORT)) == 0
    finally:
        s.close()


def read_meta():
    try:
        with open(os.path.join(RUNTIME, "server.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def pythonw():
    exe = sys.executable or "python.exe"
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def server_cmd():
    """启动后台服务的命令行。打包后同一个 exe 加 --server 即为服务进程，
    这样分发目录里只需要一个 BS.exe，不会出现第二个看不懂的可执行文件。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--server"]
    return [pythonw(), SERVER_PY, "--no-browser"]


def start_server():
    if server_up():
        return True
    if not getattr(sys, "frozen", False) and not os.path.exists(SERVER_PY):
        log("找不到 server.py：%s" % SERVER_PY)
        return False
    try:
        subprocess.Popen(
            server_cmd(),
            cwd=BASE, creationflags=CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if sys.stdout is None else None,
            stderr=subprocess.DEVNULL if sys.stdout is None else None,
        )
    except OSError as e:
        log("启动服务失败：%s" % e)
        return False
    for _ in range(40):
        if server_up():
            log("服务已启动")
            return True
        time.sleep(0.25)
    log("服务启动超时")
    return False


def stop_server():
    """优先优雅关闭（走 /api/shutdown），失败再杀进程。"""
    meta = read_meta()
    if server_up() and meta.get("key"):
        try:
            import urllib.request
            # 一律直连本机，绕开系统代理（否则 127.0.0.1 可能被代理吞掉）
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/shutdown" % PORT, data=b"{}",
                headers={"Content-Type": "application/json", "X-Tray-Key": meta["key"]},
                method="POST")
            opener.open(req, timeout=3).read()
            for _ in range(24):
                if not server_up():
                    return True
                time.sleep(0.1)
        except Exception as e:
            log("优雅关闭失败：%s" % e)
    pid = meta.get("pid")
    if pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           creationflags=CREATE_NO_WINDOW,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    return not server_up()


def open_ui():
    os.startfile(URL)


def open_folder(path):
    try:
        os.startfile(path)
    except OSError as e:
        log("打开目录失败：%s" % e)


# ---------------------------------------------------------------- 托盘

class Tray(object):
    def __init__(self):
        self.hwnd = None
        self.hicon = None
        self.nid = None
        self._wndproc = WNDPROC(self._on_message)   # 必须存引用，否则回调被回收
        self.class_name = "TfmsTrayWnd"

    def create_window(self):
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASS()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = 0
        wc.hCursor = 0
        wc.hbrBackground = 0
        wc.lpszMenuName = None
        wc.lpszClassName = self.class_name
        user32.RegisterClassW(ctypes.byref(wc))
        # 普通顶层窗口但不显示：这样 SetForegroundWindow 才有效，右键菜单点外面会自动消失
        self.hwnd = user32.CreateWindowExW(
            0, self.class_name, "TfmsTray", 0, 0, 0, 0, 0,
            None, None, hinst, None)
        if not self.hwnd:
            raise OSError("创建窗口失败：%d" % ctypes.get_last_error())

    def load_icon(self):
        if os.path.exists(ICON):
            h = user32.LoadImageW(None, ICON, IMAGE_ICON, 0, 0,
                                  LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if h:
                self.hicon = h
                return
        self.hicon = user32.LoadIconW(None, ctypes.c_void_p(32512))   # IDI_APPLICATION

    def add_icon(self):
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.hicon
        nid.szTip = "布料销售管理 BS\n双击打开界面，右键更多操作"
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        if not ok:
            log("托盘图标注册失败，错误码 %d" % ctypes.get_last_error())
        else:
            log("托盘图标已注册")
        self.nid = nid

    def set_tip(self, text):
        if not self.nid:
            return
        self.nid.szTip = text[:127]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self.nid))

    def balloon(self, title, text):
        if not self.nid:
            return
        nid = self.nid
        nid.uFlags = NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        nid.dwInfoFlags = 0x01   # NIIF_INFO
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP

    def show_menu(self):
        menu = user32.CreatePopupMenu()
        up = server_up()
        user32.AppendMenuW(menu, MF_STRING, CMD_OPEN, "打开界面")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, CMD_RESTART,
                           "重启后台服务" if up else "启动后台服务")
        user32.AppendMenuW(menu, MF_STRING, CMD_DATA, "打开数据目录")
        user32.AppendMenuW(menu, MF_STRING, CMD_BACKUP, "打开备份目录")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, CMD_ABOUT, "服务状态：%s" % ("运行中" if up else "已停止"))
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, CMD_QUIT, "退出（停止服务）")

        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        # 必须先把窗口拉到前台，否则菜单点外面不消失
        user32.SetForegroundWindow(self.hwnd)
        cmd = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                                    pt.x, pt.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, 0, 0, 0)
        user32.DestroyMenu(menu)
        if cmd:
            self.handle(cmd)

    def handle(self, cmd):
        if cmd == CMD_OPEN:
            if not server_up():
                start_server()
            open_ui()
        elif cmd == CMD_RESTART:
            if server_up():
                stop_server()
            if start_server():
                self.set_tip("布料销售管理 BS\n服务运行中")
                self.balloon("后台服务已重启", URL)
            else:
                self.balloon("启动失败", "请查看 .runtime/tray.log")
        elif cmd == CMD_DATA:
            open_folder(os.path.join(BASE, "data"))
        elif cmd == CMD_BACKUP:
            p = os.path.join(BASE, "backups")
            os.makedirs(p, exist_ok=True)
            open_folder(p)
        elif cmd == CMD_QUIT:
            self.quit()

    def quit(self):
        log("准备退出")
        self.set_tip("正在停止服务…")
        stop_server()
        if self.nid:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self.nid))
            self.nid = None
        user32.DestroyWindow(self.hwnd)

    def _on_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                evt = lparam & 0xFFFF
                if evt == WM_LBUTTONDBLCLK:
                    self.handle(CMD_OPEN)
                elif evt == WM_RBUTTONUP:
                    self.show_menu()
                return 0
            if msg == WM_COMMAND:
                self.handle(wparam & 0xFFFF)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            log(traceback.format_exc())
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self, open_browser=False):
        self.create_window()
        self.load_icon()
        self.add_icon()
        log("托盘已就绪")
        if open_browser:
            self.balloon("布料销售管理 BS 已启动",
                         "界面已在浏览器打开；关闭浏览器不影响后台，右键图标可退出。")
            open_ui()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        log("消息循环结束")


def fatal_box(text):
    """没有控制台时（pythonw 启动）也能让用户看到错误。"""
    try:
        user32.MessageBoxW(None, text, "Tfms BS 启动失败", 0x10)
    except Exception:
        pass


def main():
    os.makedirs(RUNTIME, exist_ok=True)
    log("==== 托盘启动 ====")

    # 单实例：已经有托盘在跑就直接打开界面后退出（避免出现两个图标）
    # 必须在调用前清零 last error，否则可能读到别的 API 留下的脏值
    kernel32.SetLastError(0)
    hmutex = kernel32.CreateMutexW(None, False, MUTEX)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        log("已有实例在运行，打开界面后退出")
        if not server_up():
            for _ in range(20):          # 等首实例把服务拉起来
                time.sleep(0.1)
                if server_up():
                    break
        open_ui()
        return 0

    ok = start_server()
    if not ok:
        log("服务未能启动，仍保持托盘以便手动重试")

    tray = Tray()
    try:
        tray.run(open_browser=ok)
    except Exception:
        detail = traceback.format_exc()
        log(detail)
        fatal_box("托盘启动失败：\n\n" + detail[-600:] +
                  "\n\n日志：.runtime\\tray.log")
        return 1
    finally:
        if hmutex:
            kernel32.CloseHandle(hmutex)
    return 0


if __name__ == "__main__":
    sys.exit(main())
