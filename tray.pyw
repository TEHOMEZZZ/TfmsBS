# -*- coding: utf-8 -*-
"""源码模式入口：双击本文件（或 启动BS.vbs）即用 pythonw 无窗口运行托盘。

本文件只有几行，真正实现在 tray.py —— 拆开是为了让打包工具能把它当普通模块导入，
打包产物里只需要一个 BS.exe，不需要再附带 .pyw 这种脚本文件。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tray   # noqa: E402  实现在 tray.py

if __name__ == "__main__":
    sys.exit(tray.main())
