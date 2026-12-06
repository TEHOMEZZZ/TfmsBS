[README.md](https://github.com/user-attachments/files/35931277/README.md)
<div align="center">

# TfmsBS

**布料销售管理系统 · 网页版**

轻量、离线、零依赖的布料销售 / 库存 / 账款一体化管理方案。
数据全部保存在本机，不联网、不上传，双击即用。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.x-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)]()
[![Version](https://img.shields.io/badge/Version-12.5.1-green.svg)]()
[![Tests](https://img.shields.io/badge/Tests-180%20passed-brightgreen.svg)]()

[中文](README.md) · [English](README.en.md)

</div>

---

## 为什么用它

面向布料销售行业的小微商户与个人，把开单、入库、库存、欠款、报表集中到一套本地系统里。

- **装上就能用** — 双击 `启动程序.exe`，浏览器自动打开，无需安装 Python 或数据库
- **数据在自己手里** — 单个 `.dbl` 文件，放在 `data/` 目录，备份就是复制一个文件
- **零第三方依赖** — 后端只用 Python 标准库，前端原生 JS/CSS，不联网、不上传
- **账算得清楚** — 红字冲销、批次成本、客户欠款链、账龄分析口径统一，报表之间数字对得上

---

## 界面预览

![TfmsBS 主界面](assets/preview.svg)

---

## 功能

| 模块 | 能做什么 |
|---|---|
| **销售开单** | 新增 / 修改 / 红字冲销，支持挂账与现金结清，产品放大镜选货与拼音首字母搜索 |
| **入库管理** | 批次入库，数量 / 单价 / 金额三者双向联动，加权平均成本自动计算 |
| **库存台账** | 收发存月报，期初 + 入库 − 出库 = 结存，滞销批次一眼可见 |
| **客户账款** | 应收余额、账龄分段（30 / 31–60 / 61–90 / 90+ 天），对账单可穿透到原始单据 |
| **报表中心** | 经营 / 欠款 / 销量 / 进货 / 收发存 / 明细六类报表，一键导出 9 工作表 Excel |
| **报表打印** | A4 日报月报，公司抬头、汇总、明细与签字栏，跨页自动重复表头 |
| **账户权限** | 多账户、角色区分、修改密码、登录锁定，密码 PBKDF2 加盐存储 |

---

## 快速开始

### 方式一：独立程序（推荐）

下载 Release 里的压缩包，解压后双击 **`启动程序.exe`**：

1. 右下角出现蓝色「布」托盘图标，无黑窗口
2. 浏览器自动打开 <http://127.0.0.1:8077>
3. 用默认管理员登录，并**立即修改密码**

| 账号 | 密码 | 角色 |
|---|---|---|
| `admin` | `123456` | 管理员 |

> 再次双击 exe 只会打开界面，不会启动第二个服务。右键托盘图标可重启服务或退出。

### 方式二：源码运行

需要本机安装 Python 3，双击 **`启动BS.vbs`**，效果与 exe 相同。

---

## 一点说明

**入库金额怎么填** — 数量、单价、金额三者联动，填任意两个自动算第三个。保存时以总价为准，单价按 `总价 ÷ 数量` 倒推，避免批次成本漂移。

**找不到产品** — 产品输入框右侧的放大镜打开选货窗口，支持名称 / 拼音搜索；窗口底部可直接新增产品，保存后自动回填到当前单据。

**口径统一** — 所有账务计算集中在 `sql_common.py`，改口径只改这一处；改金额会整段重算该客户欠款链，避免页面之间数字打架。

---

## 技术栈

Python 3 标准库（HTTP 服务、SQLite、加密）+ 原生 HTML / CSS / JavaScript。
无框架、无 npm 依赖、无数据库服务。用 PyInstaller 打包成 Windows 独立程序。

## 项目结构

```
TfmsBS/
├─ 启动程序.exe          独立启动器（推荐入口）
├─ _internal/            exe 运行时，不可删除
├─ 启动BS.vbs            源码模式启动器
├─ server.py             后端 HTTP 服务
├─ sql_common.py         账务口径唯一出处
├─ reports.py            报表聚合与 Excel 生成
├─ tray.py / tray.pyw    系统托盘
├─ web/                  前端页面
├─ data/Tfms.dbl         数据库（唯一数据源）
├─ tools/                自测、体检、打包脚本
└─ licenses/             第三方许可证原文
```

## 开发与测试

```bash
python tools/selftest_flow.py
python tools/selftest_inbound.py
python tools/selftest_settle.py
python tools/selftest_guard.py
python tools/audit_data.py
```

共 180 项自测，全部通过。维护时注意：账务口径只改 `sql_common.py`；改金额要成对处理；加接口先做校验。

更完整的维护说明见 [README.en.md](README.en.md)。

---

## 许可证

本项目采用 [MIT License](LICENSE)。

打包的第三方运行时（Python、SQLite、OpenSSL、libffi、bzip2/lzma、MSVC 运行库、PyInstaller 引导程序）均为宽松许可证或附带再分发例外，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。不含任何商业平台的专有代码、字体或图片。
