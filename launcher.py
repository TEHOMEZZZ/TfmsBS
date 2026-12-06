# -*- coding: utf-8 -*-
"""BS.exe 的唯一入口（PyInstaller 打包入口）。

双击 BS.exe            -> 起托盘 + 自动打开浏览器界面
BS.exe --server        -> 只跑后台 HTTP 服务（由托盘在内部拉起，用户不需要碰）
BS.exe --server --no-browser  -> 同上，且不打开浏览器（调试用）

为什么服务进程也复用同一个 exe：分发目录里只出现一个可执行文件，
用户不会面对「这个 exe 是干嘛的、那个又是什么」的困惑。
"""
import os
import sys


def _app_base():
    """打包后 __file__ 指向 exe 内部的资源路径，必须用 exe 所在目录。
    这样 web/、data/、assets/ 都落在用户能看见、能修改、能备份的地方。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = _app_base()
if BASE not in sys.path:
    sys.path.insert(0, BASE)


def main():
    argv = sys.argv[1:]

    if "--server" in argv:
        import server
        return server.main(open_browser=False)

    import tray
    return tray.main()


if __name__ == "__main__":
    sys.exit(main())
