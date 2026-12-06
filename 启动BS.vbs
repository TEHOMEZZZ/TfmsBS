' Tfms BS 启动器：双击即启动后台服务，只在右下角留一个托盘图标，不弹黑窗口。
' 停止服务：右键托盘图标 -> 退出（停止服务）
' 注意：本文件必须保存为 ANSI(GBK) 编码 + CRLF 换行，否则脚本宿主报语法错误。
Option Explicit

Dim fso, sh, base, exe, ok

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = base

If Not fso.FileExists(base & "\tray.pyw") Then
  MsgBox "找不到 tray.pyw，请确认本文件放在 bs 目录里。", 16, "Tfms BS"
  WScript.Quit 1
End If

ok = False
On Error Resume Next

exe = "pythonw " & Chr(34) & base & "\tray.pyw" & Chr(34)
sh.Run exe, 0, False
If Err.Number = 0 Then
  ok = True
Else
  Err.Clear
  exe = "python " & Chr(34) & base & "\tray.pyw" & Chr(34)
  sh.Run exe, 0, False
  If Err.Number = 0 Then ok = True
End If

On Error GoTo 0

If Not ok Then
  MsgBox "启动失败：没有找到 pythonw / python。" & vbCrLf & _
         "请先安装 Python 3，安装时勾选 Add Python to PATH，然后重试。", 16, "Tfms BS"
  WScript.Quit 1
End If
