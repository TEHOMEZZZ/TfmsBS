@echo off
chcp 936 >nul
title Tfms BS 调试启动（关闭本窗口即停止服务）
cd /d "%~dp0"
echo ============================================
echo   Tfms BS 调试模式：日志直接打印在本窗口
echo   正常使用请双击 启动BS.vbs（无窗口 + 托盘）
echo ============================================
echo.
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未找到 python，请安装 Python 3 并勾选 Add to PATH
  pause
  exit /b 1
)
python "%~dp0tray.pyw"
echo.
echo 服务已退出，按任意键关闭窗口。
pause >nul
