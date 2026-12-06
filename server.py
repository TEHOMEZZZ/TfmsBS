# -*- coding: utf-8 -*-
"""
Tfms BS 版服务端 —— 零第三方依赖，读写 bs/data/Tfms.dbl（BS 独立数据库副本）。
启动：双击「启动BS.bat」，或 python server.py；浏览器访问 http://127.0.0.1:8077
"""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import reports
import sql_common
import secrets
import sqlite3
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# BASE 指向 bs 目录自身（server.py 所在目录），与根目录的 CS 程序完全隔离。
# 打包成 exe 后 __file__ 指向 exe 内部的临时资源路径，必须改用 exe 所在目录，
# 这样 web/、data/、backups/ 才能落在用户看得见、改得动的地方。
def _app_base():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = _app_base()
DB = os.path.join(BASE, "data", "Tfms.dbl")
WEB = os.path.join(BASE, "web")
BACKUP_DIR = os.path.join(BASE, "backups")
RUNTIME = os.path.join(BASE, ".runtime")
PORT = 8077

# 登录会话：内存保存 token -> 账户信息，进程重启即失效（重新登录即可）
SESSIONS = {}
SESSION_DAYS = 7
COOKIE_NAME = "tfms_token"
LOGIN_FAILS = {}          # (ip, 用户名) -> [失败时间戳...]
LOGIN_WINDOW = 300        # 5 分钟内
LOGIN_MAX_FAIL = 8

SQL_DEBT = sql_common.SQL_DEBT

# node -> (显示名, 表名或SQL, 只读)
NODES = {
    4: ("产品档案", "产品信息", False),
    5: ("客户档案", "客户信息", False),
    6: ("往来单位", "单位信息", False),
    7: ("销售开单", "销售单", False),
    8: ("客户账款", SQL_DEBT, True),
    11: ("入库登记", "入库单", False),
    12: ("出库登记", "出库登记", False),
    13: ("库存总览", "库存明细", True),
}

# 列表页只显示业务关心的列，避免把库表所有字段都摊开
GRID_COLS = {
    4: ["产品名称", "单位", "备注"],
    5: ["客户名称", "联系人", "电话", "期初欠款", "地址", "备注"],
    6: ["单位名称", "联系人", "电话", "地址", "销售单台头"],
    7: ["单据号", "日期", "客户名称", "联系人", "电话", "经手人", "结算方式",
        "合计重量", "本次单款", "本次来款", "总欠款", "状态", "备注"],
    8: ["客户名称", "联系人", "电话", "期初欠款", "单据数", "累计销售", "累计收款",
        "应收余额", "现金销售", "现金笔数", "最后交易"],
    11: ["单据号", "日期", "供应商", "品种数", "批次数", "合计数量",
         "合计金额", "经手人", "备注"],
    12: ["单据号", "日期", "批次号", "产品名称", "颜色", "单位",
         "数量", "单价", "金额", "客户名称", "销售单号", "经手人"],
    13: ["批次号", "产品名称", "颜色", "单位", "入库数量", "出库数量",
         "结存数量", "更新日期"],
}

ORDER_BY = {
    4: "order by 序号 is null, 序号, ID",
    5: "order by 序号 is null, 序号, ID",
    6: "order by ID",
    7: "order by 日期 desc, ID desc",
    11: "order by 日期 desc, ID desc",
    12: "order by 日期 desc, ID desc",
    13: "order by 产品名称, 批次号, ID",
    8: "order by 应收余额 desc, 客户名称",
}

NUM_COLS = {"数量", "单价", "金额", "匹数", "销售价", "合计重量", "合计匹数",
            "上单欠款", "本次单款", "本次来款", "总欠款", "入库数量", "出库数量",
            "结存数量", "序号", "客户号", "单据数", "累计销售", "累计收款", "应收余额",
            "品种数", "批次数", "合计数量", "合计金额"}


def conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("pragma busy_timeout=10000")
    return c


def quote(name):
    return "[" + str(name).replace("]", "]]") + "]"


def fields_of(c, table):
    return [r[1] for r in c.execute("pragma table_info(%s)" % quote(table))]


def base_table(node):
    src = NODES[node][1]
    if src.lstrip().lower().startswith("select"):
        m = re.search(r"\bfrom\s+([\u4e00-\u9fa5A-Za-z_][\w\u4e00-\u9fa5]*)", src, re.I)
        return m.group(1) if m else None
    return src


def settings_of(c):
    try:
        return dict(c.execute("select key,value from web_settings").fetchall())
    except Exception:
        return {}


# ---------------------------------------------------------------- 查询

def _int_param(params, key, default):
    """查询参数转 int：非法值退回默认，不要让 /api/data 直接 500。"""
    try:
        return int(params.get(key, [default])[0])
    except (TypeError, ValueError):
        return default


def fetch_rows(node, params, cap=500):
    """分页查询。

    cap 是单次最多返回多少行（默认 500，防止前端一次拉爆内存）。
    导出 CSV 时传 cap=None 表示不设上限，否则超过 500 行会被悄悄截断。
    """
    c = conn()
    try:
        if node not in NODES:
            raise ValueError("模块 %s 不存在，请从左侧菜单重新进入" % node)
        label, src, readonly = NODES[node]
        args = []
        custom = src.lstrip().lower().startswith("select")
        sql = src if custom else "select * from " + quote(src) + " where 1=1"

        keyword = txt(params.get("keyword", [""])[0])
        start = params.get("start", [""])[0]
        end = params.get("end", [""])[0]
        customer = txt(params.get("customer", [""])[0])

        if node == 7:
            # 销售开单页只列销售单；收款/冲销属于回款，去客户账款看
            sql += " and ifnull(结算方式,'') not in ('收款','冲销')"
            if start:
                sql += " and 日期 >= ?"
                args.append(start)
            if end:
                sql += " and 日期 <= ?"
                args.append(end + " 23:59:59")
            if customer:
                sql += " and 客户名称 like ?"
                args.append("%" + customer + "%")
        if keyword and node == 7:
            # 销售单：表头字段 + 明细里的产品/颜色/批次都能搜到
            heads = ("单据号", "客户名称", "联系人", "电话", "经手人", "备注")
            sql += (" and (" + " or ".join("%s like ?" % quote(x) for x in heads) +
                    " or 单据号 in (select 单据号 from 销售明细 where 产品名称 like ? "
                    "or 批次号 like ? or 颜色 like ?))")
            args += ["%" + keyword + "%"] * (len(heads) + 3)
        if keyword and node == 11:
            # 入库单：表头字段 + 明细里的产品/颜色/批次都能搜到
            heads = ("单据号", "供应商", "经手人", "备注")
            sql += (" and (" + " or ".join("%s like ?" % quote(x) for x in heads) +
                    " or 单据号 in (select 单据号 from 入库登记 where 产品名称 like ? "
                    "or 批次号 like ? or 颜色 like ?))")
            args += ["%" + keyword + "%"] * (len(heads) + 3)
        if keyword and node not in (7, 8, 11):
            table = base_table(node)
            cols = [x for x in (fields_of(c, table) if table else []) if x != "ID"]
            if cols:
                sql += " and (" + " or ".join("%s like ?" % quote(x) for x in cols) + ")"
                args += ["%" + keyword + "%"] * len(cols)

        order = ORDER_BY.get(node, "order by ID desc")
        page = max(1, _int_param(params, "pageIndex", 1))
        size = max(1, _int_param(params, "pageSize", 50))
        if cap:
            size = min(cap, size)
        total = c.execute("select count(*) from (" + sql + ")", args).fetchone()[0]
        rows = [dict(r) for r in c.execute(
            sql + " " + order + " limit ? offset ?",
            args + [size, (page - 1) * size])]
        if node == 7:
            for r in rows:
                r["状态"] = sale_status(c, r["单据号"])
        return {"label": label, "readonly": readonly, "total": total,
                "pageIndex": page, "pageSize": size, "rows": rows}
    finally:
        c.close()


def meta_of(node):
    c = conn()
    try:
        if node not in NODES:
            raise ValueError("模块 %s 不存在，请从左侧菜单重新进入" % node)
        table = base_table(node)
        hidden = {"产品类别", "序号", "操作者"}
        if node == 4:
            hidden.add("销售价")
        fields = []
        if table:
            info = {r[1]: r for r in c.execute("pragma table_info(%s)" % quote(table))}
            for name, r in info.items():
                if name in hidden:
                    continue
                typ = (r[2] or "").upper()
                if name == "ID":
                    editor = "hidden"
                elif "DATE" in typ or "TIME" in typ:
                    editor = "date"
                elif any(k in typ for k in ("FLOAT", "DOUBLE", "NUMERIC", "MONEY", "REAL", "INT", "BIT")):
                    editor = "number"
                elif name == "备注":
                    editor = "textarea"
                else:
                    editor = "text"
                fields.append({"name": name, "editor": editor, "editable": name != "ID"})
        return {"label": NODES[node][0], "readonly": NODES[node][2],
                "columns": GRID_COLS.get(node, [f["name"] for f in fields if f["editor"] != "hidden"]),
                "fields": fields}
    finally:
        c.close()


def fetch_details(danhao):
    c = conn()
    try:
        has_void = has_detail_column(c)
        sql = ("select ID,产品名称,颜色,单位,数量,单价,金额,匹数,批次号"
               + (",ifnull(冲销源ID,0) as 冲销源ID" if has_void else ",0 as 冲销源ID") +
               " from 销售明细 where 单据号=? order by ID")
        raw = [dict(r) for r in c.execute(sql, (danhao,))]
        head = c.execute("select 单据号,日期,客户名称,经手人,备注,上单欠款,本次单款,"
                         "本次来款,总欠款," + pay_expr() + " as 结算方式 "
                         "from 销售单 where 单据号=? limit 1", (danhao,)).fetchone()
        h = dict(head) if head else {}
        if h:
            h["冲销单号"] = sale_void_of(c, danhao)

        # 红字行挂到被冲销的原始明细行下面，前端渲染成子行
        rows, kids, ids = [], {}, set()
        for r in raw:
            if r["冲销源ID"]:
                kids.setdefault(int(r["冲销源ID"]), []).append(r)
            else:
                rows.append(r)
                ids.add(r["ID"])
        for r in rows:
            r["children"] = kids.get(r["ID"], [])
            r["已冲销"] = bool(r["children"])
        # 找不到父行的红字行单独展示，别让它消失
        for pid, lst in kids.items():
            if pid not in ids:
                for r in lst:
                    r["children"] = []
                    r["已冲销"] = False
                    rows.append(r)
        return {"rows": rows, "total": len(raw), "head": h or None}
    finally:
        c.close()


def fetch_batches(product=""):
    c = conn()
    try:
        # 进货价取该批次（同产品同颜色）入库单价的加权平均，供开单时只读参考
        sql = ("select s.批次号,s.产品名称,s.颜色,s.单位,s.结存数量,"
               "ifnull((select round(sum(r.金额)/nullif(sum(r.数量),0),2) "
               "from 入库登记 r where r.批次号=s.批次号 and r.产品名称=s.产品名称 "
               "and ifnull(r.颜色,'')=ifnull(s.颜色,'')),0) as 进货价 "
               "from 库存明细 s where s.结存数量>0")
        args = []
        if product:
            sql += " and s.产品名称=?"
            args.append(product)
        sql += " order by s.产品名称, s.批次号, s.ID"
        return {"rows": [dict(r) for r in c.execute(sql, args)]}
    finally:
        c.close()


def batch_sales_of(c, batches):
    """批次 → 销售流水（含红字退货行），用于从「已售空」反查卖给了谁。"""
    out = {}
    names = [b for b in batches if b]
    if not names:
        return out
    has_void = has_detail_column(c)
    marks = ",".join("?" * len(names))
    sql = ("select d.批次号, d.单据号, ifnull(s.日期,'') as 日期,"
           " ifnull(s.客户名称,'') as 客户名称, d.数量, d.单价, d.金额,"
           " ifnull(s.结算方式,'') as 结算方式,"
           + ("ifnull(d.冲销源ID,0)" if has_void else "0") + " as 冲销源ID,"
           " (select count(*) from 销售单 t where t.结算方式='冲销'"
           "   and t.备注='红字冲销 '||d.单据号) as 已冲销"
           " from 销售明细 d left join 销售单 s on s.单据号=d.单据号"
           " where d.批次号 in (%s) order by ifnull(s.日期,''), d.ID" % marks)
    for r in c.execute(sql, names):
        out.setdefault(r["批次号"], []).append(dict(r))
    return out


def stock_groups(scope="live"):
    """库存按产品归并：一个产品一条，带批次数与批次明细（双击卡片看小窗）。

    scope:
      live（默认）只统计还有结存的批次——卖完的属于正常结果，不进在库视图；
      sold 只看结存 <= 0 的批次，并附上每个批次的销售流水，用来反查卖给了谁；
      all 全都要。
    结存按批次汇总后再合并，所以「产品合计」与批次明细始终一致；
    进货价取该批次同产品同颜色入库单价的加权平均，仅供成本参考。
    """
    cond = {"sold": "s.结存数量<=0", "all": "1=1"}.get(scope, "s.结存数量>0")
    c = conn()
    try:
        rows = [dict(r) for r in c.execute(
            "select s.批次号, s.产品名称, s.颜色, s.单位, s.入库数量, s.出库数量,"
            " s.结存数量, s.更新日期,"
            " ifnull((select round(sum(r.金额)/nullif(sum(r.数量),0),2) from 入库登记 r"
            "   where r.批次号=s.批次号 and r.产品名称=s.产品名称"
            "   and ifnull(r.颜色,'')=ifnull(s.颜色,'')),0) as 进货价"
            " from 库存明细 s where " + cond +
            " order by s.产品名称, s.结存数量, s.批次号")]
        sales = batch_sales_of(c, [r["批次号"] for r in rows]) if scope == "sold" else {}
    finally:
        c.close()

    groups, order = {}, []
    for r in rows:
        name = r["产品名称"] or "未命名产品"
        g = groups.get(name)
        if not g:
            g = {"产品名称": name, "单位": r["单位"] or "", "批次数": 0,
                 "颜色": [], "结存合计": 0.0, "入库合计": 0.0, "出库合计": 0.0,
                 "最低结存": None, "最后更新": "", "最后售出": "", "销售笔数": 0,
                 "批次": []}
            groups[name] = g
            order.append(name)
        g["批次数"] += 1
        g["结存合计"] = round(g["结存合计"] + float(r["结存数量"] or 0), 2)
        g["入库合计"] = round(g["入库合计"] + float(r["入库数量"] or 0), 2)
        g["出库合计"] = round(g["出库合计"] + float(r["出库数量"] or 0), 2)
        bal = float(r["结存数量"] or 0)
        if g["最低结存"] is None or bal < g["最低结存"]:
            g["最低结存"] = bal
        col = (r["颜色"] or "").strip()
        if col and col not in g["颜色"]:
            g["颜色"].append(col)
        if (r["更新日期"] or "") > g["最后更新"]:
            g["最后更新"] = r["更新日期"] or ""
        lines = sales.get(r["批次号"], [])
        docs = []
        for s in lines:
            if s["单据号"] not in docs:
                docs.append(s["单据号"])
            if (s["日期"] or "") > g["最后售出"]:
                g["最后售出"] = s["日期"] or ""
        g["销售笔数"] += len(docs)
        g["批次"].append({
            "批次号": r["批次号"], "颜色": r["颜色"], "单位": r["单位"],
            "入库数量": r["入库数量"], "出库数量": r["出库数量"],
            "结存数量": r["结存数量"], "进货价": r["进货价"], "更新日期": r["更新日期"],
            "销售笔数": len(docs), "销售": lines,
        })

    out = [groups[n] for n in order]
    if scope == "sold":
        # 最近卖完的排前面
        out.sort(key=lambda g: (g["最后售出"] or "", g["产品名称"]), reverse=True)
    else:
        # 缺货的排前面，同库存按产品名
        out.sort(key=lambda g: (g["结存合计"], g["产品名称"]))
    return {"rows": out, "scope": scope}


def ensure_customer(c, name, contact=None, phone=None):
    """客户名不在档案里就自动建档。

    开单/收款处的客户名是手输的，输错一个字过去会凭空多出一行「没有档案、
    也没有联系方式」的欠款客户，账越记越乱。这里统一补档：名字存在的直接返回，
    不存在就按开单时填的联系人/电话建档（期初欠款 0）。
    返回 True 表示这次新建了档案。
    """
    name = txt(name)
    if not name or name == GUEST:
        return False
    if c.execute("select 1 from 客户信息 where 客户名称=? limit 1", (name,)).fetchone():
        return False
    seq = c.execute("select ifnull(max(序号),0)+1 from 客户信息").fetchone()[0]
    c.execute("insert into 客户信息 (客户名称,联系人,电话,地址,备注,序号,期初欠款) "
              "values (?,?,?,'','开单自动建档',?,0)",
              (name, txt(contact), txt(phone), seq))
    return True


def opening_of(c, customer):
    """客户建账时的期初欠款（老账转入），默认 0。"""
    try:
        r = c.execute("select ifnull(期初欠款,0) from 客户信息 where 客户名称=? limit 1",
                      (customer,)).fetchone()
    except sqlite3.OperationalError:
        return 0.0
    return round(float(r[0] or 0), 2) if r else 0.0


def ar_balance(c, customer, until_id=None):
    """应收余额 = 期初欠款 + Σ(本次单款 − 本次来款)。

    用发生额累计而不是取最后一行的「总欠款」，这样补录旧单、改日期、
    红字冲销都不会让余额错位。
    """
    sql = ("select ifnull(sum(ifnull(本次单款,0)-ifnull(本次来款,0)),0) "
           "from 销售单 where 客户名称=?")
    args = [customer]
    if until_id is not None:
        sql += " and ID<=?"
        args.append(int(until_id))
    r = c.execute(sql, args).fetchone()
    return round(opening_of(c, customer) + float(r[0] or 0), 2)


def ar_balance_at(c, customer, date, row_id):
    """某笔单据「之前」的余额（含期初）：按业务日期，同日按录入顺序。"""
    d = str(date or "")
    r = c.execute(
        "select ifnull(sum(ifnull(本次单款,0)-ifnull(本次来款,0)),0) from 销售单 "
        "where 客户名称=? and (ifnull(日期,'')<? or (ifnull(日期,'')=? and ID<?))",
        (customer, d, d, int(row_id))).fetchone()
    return round(opening_of(c, customer) + float(r[0] or 0), 2)


def latest_debt_total(c):
    """全部客户应收合计（含期初欠款，预收客户不计入）。"""
    r = c.execute(
        "select ifnull(sum(case when bal>0.005 then bal else 0 end),0) from ("
        " select ifnull(k.期初欠款,0) + ifnull((select sum(ifnull(s.本次单款,0)"
        " - ifnull(s.本次来款,0)) from 销售单 s where s.客户名称=k.客户名称),0) as bal"
        " from 客户信息 k)").fetchone()
    return round(float(r[0] or 0), 2)


def pay_expr(p=""):
    """结算方式：老数据没有该字段时按收款情况推断。"""
    return ("case when ifnull(%s结算方式,'')='' then (case when "
            "ifnull(%s本次来款,0)>=ifnull(%s本次单款,0)-0.005 then '现金' else '挂账' end) "
            "else %s结算方式 end" % (p, p, p, p))


def debts(keyword="", only_owed=False):
    """客户账款：每个客户的累计销售 / 累计收款 / 应收余额。"""
    c = conn()
    try:
        rows = [dict(r) for r in c.execute(SQL_DEBT + " " + ORDER_BY[8])]
        month = datetime.now().strftime("%Y-%m")
        # 本月收款按净额（含撤销收款的负数）；现金当场结清的单不算「回款」，与累计收款口径一致
        m_rcv = c.execute("select ifnull(sum(本次来款),0) from 销售单 where 日期 like ? "
                          "and (ifnull(结算方式,'') in ('部分','收款') "
                          "     or (结算方式='冲销' and ifnull(本次来款,0)<0))",
                          (month + "%",)).fetchone()[0]
        m_new = c.execute("select ifnull(sum(max(0,ifnull(本次单款,0)"
                          "-ifnull(本次来款,0))),0) from 销售单 where 日期 like ? "
                          "and ifnull(结算方式,'')<>'冲销'",
                          (month + "%",)).fetchone()[0]
        owed_rows = [r for r in rows if float(r["应收余额"] or 0) > 0.005]
        owed = round(sum(float(r["应收余额"] or 0) for r in owed_rows), 2)
        kw = txt(keyword)
        if kw:
            rows = [r for r in rows if kw in "".join(
                str(r.get(k) or "") for k in ("客户名称", "联系人", "电话", "最后单号"))]
        if only_owed:
            rows = [r for r in rows if float(r["应收余额"] or 0) > 0.005]
        return {
            "rows": rows,
            "kpi": [
                {"label": "有欠款客户", "value": str(len(owed_rows)),
                 "cls": "warn" if owed_rows else ""},
                {"label": "应收账款合计", "value": fmt_money(owed),
                 "cls": "warn" if owed else ""},
                {"label": "本月新增赊账", "value": fmt_money(m_new)},
                {"label": "本月收款", "value": fmt_money(m_rcv), "cls": "ok"},
            ],
        }
    finally:
        c.close()


def ledger(customer, start="", end=""):
    """某客户的全部往来流水（销售 / 收款 / 冲销），按业务日期滚动余额。

    会计口径（单边往来账）：
      借方 = 销售发生额（本次单款）
      贷方 = 收款（本次来款，冲销为负数）
      余额 = 期初欠款 + Σ借 − Σ贷；余额为负表示客户预存（预收账款）
    """
    c = conn()
    try:
        sql = ("select s.ID, s.单据号, s.日期, ifnull(s.经手人,'') as 经手人, "
               "ifnull(s.备注,'') as 备注, "
               "round(ifnull(s.本次单款,0),2) as 金额, "
               "round(ifnull(s.本次来款,0),2) as 收款, "
               "0 as 余额, "
               + pay_expr("s.") + " as 结算方式, "
               "(select count(*) from 销售明细 d where d.单据号=s.单据号) as 明细数, "
               "(select ifnull(count(distinct 产品名称),0) from 销售明细 d "
               " where d.单据号=s.单据号) as 品种数, "
               "(select ifnull(sum(数量),0) from 销售明细 d where d.单据号=s.单据号) as 数量, "
               "(select count(*) from 销售单 t where t.结算方式='冲销' "
               " and t.备注='撤销收款 '||s.单据号) as 已撤销 "
               "from 销售单 s where s.客户名称=? order by s.日期, s.ID")
        rows = [dict(r) for r in c.execute(sql, (customer,))]
        op = opening_of(c, customer)
        bal = op
        for r in rows:
            bal = round(bal + float(r["金额"] or 0) - float(r["收款"] or 0), 2)
            r["余额"] = bal
        cus = c.execute("select 联系人,电话 from 客户信息 where 客户名称=? limit 1",
                        (customer,)).fetchone()

        # 红字单挂到原单下面当子行（原单标记已冲销），账页不出现无主的冲销行
        bys = {r["单据号"]: r for r in rows}
        for r in rows:
            r["子单"] = (r["结算方式"] or "") == "冲销"
            r["children"] = []
            r["已冲销"] = False
            r["冲销对象"] = void_target(r["结算方式"], r["备注"])
        attached = set()
        for r in rows:
            if not r["子单"]:
                continue
            p = bys.get(r["冲销对象"])
            if p is not None and p is not r:
                p["children"].append(r)
                p["已冲销"] = True
                attached.add(r["ID"])
        tops = [r for r in rows if r["ID"] not in attached]

        # 现金当场结清的单不构成应收往来：金额与实收相等、余额不变。
        # 账页默认只显示「挂账 / 部分 / 收款」，现金单单独一栏，互不混淆。
        def _is_cash(r):
            m = r["结算方式"] or ""
            return (m == "现金"
                    and abs(float(r["金额"] or 0) - float(r["收款"] or 0)) < 0.005)

        ar_tops = [r for r in tops if not _is_cash(r)]
        cash_tops = [r for r in tops if _is_cash(r)]

        # 期间筛选：余额始终按全量流水滚动，期初取区间开始前那笔的余额
        start = txt(start)
        end = txt(end)

        def in_range(d):
            d = d or ""
            return ((not start or d >= start) and (not end or d <= end))

        opening_bal = op
        for r in rows:
            if start and (r["日期"] or "") < start:
                opening_bal = float(r["余额"])
            else:
                break
        show_tops = [r for r in ar_tops if in_range(r["日期"])]
        show_cash = [r for r in cash_tops if in_range(r["日期"])]
        for r in show_tops + show_cash:
            r["children"] = [x for x in r["children"] if in_range(x["日期"])]
        # 最新记录在最上面；子行紧跟原单，期初结转由前端放在末尾
        show = list(reversed(show_tops))
        cash_show = list(reversed(show_cash))
        flat = [x for r in show_tops for x in [r] + list(r["children"])]
        in_range_rows = [r for r in rows if in_range(r["日期"])]

        def _sum_cash(lst):
            """现金发生额（含整单冲销的负数子行），部分冲销已反映在表头金额里。"""
            return round(sum(float(x["金额"] or 0) for r in lst
                             for x in ([r] + list(r["children"]))), 2)

        cash_all = _sum_cash(cash_tops)
        cash_in = _sum_cash(show_cash)

        def _in_ar(r):
            """这笔是否属于应收往来（现金单及其红字冲销都不算）。"""
            m = r["结算方式"] or ""
            if m == "现金":
                return False
            if m == "冲销":
                p = bys.get(r.get("冲销对象") or "")
                return not (p is not None and (p["结算方式"] or "") == "现金")
            return True

        ar_rows = [r for r in rows if _in_ar(r)]
        sales_all = round(sum(float(r["金额"] or 0) for r in ar_rows), 2)
        paid_all = round(sum(float(r["收款"] or 0) for r in ar_rows), 2)
        return {
            "customer": customer,
            "联系人": cus[0] if cus else "",
            "电话": cus[1] if cus else "",
            "rows": show,
            "cash": cash_show,
            "start": start,
            "end": end,
            "summary": {
                "期初欠款": round(op, 2),
                "期初余额": round(opening_bal, 2),
                "本期销售": round(sum(float(r["金额"] or 0) for r in flat), 2),
                "本期收款": round(sum(float(r["收款"] or 0) for r in flat), 2),
                "本期新增应收": round(sum(float(r["金额"] or 0) - float(r["收款"] or 0)
                                      for r in flat), 2),
                "本期现金": cash_in,
                "现金合计": cash_all,
                "现金笔数": len(cash_show),
                "现金全部笔数": len(cash_tops),
                "期末余额": round(float(in_range_rows[-1]["余额"]) if in_range_rows
                                  else opening_bal, 2),
                "累计销售": sales_all,
                "累计收款": paid_all,
                "应收余额": round(bal, 2),
                "单据数": len(show_tops),
                "全部笔数": len(tops),
            },
        }
    finally:
        c.close()


def reverse_receipt(data):
    """撤销一笔收款：红字冲销，不删除原单，保留审计痕迹。"""
    danhao = txt(data.get("单据号"))
    if not danhao:
        raise ValueError("请指定要撤销的收款单")
    c = conn()
    try:
        c.execute("BEGIN")
        head = c.execute("select * from 销售单 where 单据号=?", (danhao,)).fetchone()
        if not head:
            raise ValueError("单据 %s 不存在" % danhao)
        if (head["结算方式"] or "") != "收款":
            raise ValueError("只有收款单可以撤销")
        memo = "撤销收款 " + danhao
        if c.execute("select 1 from 销售单 where 结算方式='冲销' and 备注=?",
                     (memo,)).fetchone():
            raise ValueError("这笔收款已经撤销过了")
        amount = round(float(head["本次来款"] or 0), 2)
        if amount <= 0:
            raise ValueError("这笔收款金额为 0，无可撤销")
        customer = head["客户名称"]
        date = norm_day(data.get("日期"))
        prev = ar_balance_at(c, customer, date, 1 << 62)
        code = next_code(c, "销售单", "SK", width=4)
        c.execute("""insert into 销售单
            (单据号,日期,客户名称,联系人,电话,经手人,合计重量,合计匹数,
             上单欠款,本次单款,本次来款,总欠款,备注,操作者,序号,结算方式)
            values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (code, date, customer, head["联系人"], head["电话"],
             data.get("经手人") or "", 0, 0, prev, 0, -amount, round(prev + amount, 2),
             memo, data.get("经手人") or "",
             c.execute("select ifnull(max(序号),0)+1 from 销售单").fetchone()[0],
             "冲销"))
        new_id = c.execute("select ID from 销售单 where 单据号=?", (code,)).fetchone()[0]
        recalc_customer_from(c, customer, date, new_id)
        c.commit()
        return {"success": True, "单据号": code, "余额": ar_balance(c, customer)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def customer_debt(name):
    c = conn()
    try:
        return {"debt": ar_balance(c, name), "期初欠款": opening_of(c, name)}
    finally:
        c.close()


# ---------------------------------------------------------------- 红字冲销

VOID_SALE_MEMO = "红字冲销 "
VOID_RECEIPT_MEMO = "撤销收款 "
GUEST = sql_common.GUEST


def void_target(method, memo):
    """冲销单指向的原单号；不是冲销单返回空串。"""
    if (method or "") != "冲销":
        return ""
    memo = memo or ""
    for pre in (VOID_RECEIPT_MEMO, VOID_SALE_MEMO):
        if memo.startswith(pre):
            return memo[len(pre):].strip()
    return ""


def sale_void_of(c, danhao):
    """这张单的整单冲销单号（销售红冲 / 撤销收款都算，没有则空串）。"""
    d = danhao or ""
    r = c.execute("select 单据号 from 销售单 where 结算方式='冲销' "
                  "and (备注=? or 备注=?) limit 1",
                  (VOID_SALE_MEMO + d, VOID_RECEIPT_MEMO + d)).fetchone()
    return r[0] if r else ""


def has_detail_column(c):
    return "冲销源ID" in [x[1] for x in c.execute("pragma table_info(销售明细)")]


def sale_status(c, danhao):
    """销售单冲销状态：已冲销 / 部分冲销 / 空。"""
    if not danhao:
        return ""
    if sale_void_of(c, danhao):
        return "已冲销"
    if not has_detail_column(c):
        return ""
    red = c.execute("select count(*) from 销售明细 where 单据号=? "
                    "and ifnull(冲销源ID,0)<>0", (danhao,)).fetchone()[0]
    if not red:
        return ""
    pos = c.execute("select count(*) from 销售明细 where 单据号=? and 数量>0",
                    (danhao,)).fetchone()[0]
    return "已冲销" if red >= pos else "部分冲销"


def reverse_sale(data):
    """整单红字冲销：生成一张负数销售单，原单和原明细全部保留。

    冲销单再反向冲一次库存（生成红字出库），所以库存、应收都回到开单前。
    """
    danhao = txt(data.get("单据号"))
    if not danhao:
        raise ValueError("请指定要冲销的销售单")
    c = conn()
    try:
        c.execute("BEGIN")
        head = c.execute("select * from 销售单 where 单据号=?", (danhao,)).fetchone()
        if not head:
            raise ValueError("单据 %s 不存在" % danhao)
        method = head["结算方式"] or ""
        if method == "收款":
            raise ValueError("收款单请到「客户账款」用撤销功能冲销")
        if method == "冲销":
            raise ValueError("红字冲销单不能再冲销")
        if sale_void_of(c, danhao):
            raise ValueError("单据 %s 已经整单冲销过了" % danhao)
        if has_detail_column(c) and c.execute(
                "select 1 from 销售明细 where 单据号=? and ifnull(冲销源ID,0)<>0 limit 1",
                (danhao,)).fetchone():
            raise ValueError("这张单已有红字明细，不能整单冲销；请把余下明细逐行冲销")

        details = c.execute("select * from 销售明细 where 单据号=? order by ID",
                            (danhao,)).fetchall()
        if not details:
            raise ValueError("这张单没有产品明细，无法冲销")
        pos = [d for d in details if float(d["数量"] or 0) > 0]
        if not pos:
            raise ValueError("这张单没有可冲销的正数明细")

        customer = head["客户名称"] or "散客"
        date = norm_day(data.get("日期") or head["日期"])
        operator = data.get("经手人") or head["经手人"] or ""
        memo = VOID_SALE_MEMO + danhao
        code = next_code(c, "销售单", "CX", width=4)
        prev = ar_balance_at(c, customer, date, 1 << 62)
        amt = round(sum(float(d["金额"] or 0) for d in pos), 2)
        paid = round(float(head["本次来款"] or 0), 2)
        c.execute("""insert into 销售单
            (单据号,日期,客户名称,联系人,电话,经手人,合计重量,合计匹数,
             上单欠款,本次单款,本次来款,总欠款,备注,操作者,序号,结算方式)
            values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (code, date, customer, head["联系人"], head["电话"], operator,
             -round(sum(float(d["数量"] or 0) for d in pos), 3),
             -round(sum(float(d["匹数"] or 0) for d in pos), 3),
             prev, -amt, -paid, round(prev - amt + paid, 2),
             memo, operator,
             c.execute("select ifnull(max(序号),0)+1 from 销售单").fetchone()[0],
             "冲销"))
        for d in pos:
            qty = float(d["数量"] or 0)
            c.execute("""insert into 销售明细
                (单据号,产品名称,颜色,单位,数量,单价,金额,匹数,批次号,冲销源ID)
                values (?,?,?,?,?,?,?,?,?,?)""",
                (code, d["产品名称"], d["颜色"], d["单位"], -qty,
                 float(d["单价"] or 0), -round(float(d["金额"] or 0), 2),
                 -float(d["匹数"] or 0), d["批次号"], d["ID"]))
        new_id = c.execute("select ID from 销售单 where 单据号=?", (code,)).fetchone()[0]
        recalc_customer_from(c, customer, date, new_id)
        c.commit()
        return {"success": True, "单据号": code, "冲销金额": amt,
                "退回现金": paid, "余额": ar_balance(c, customer),
                "原单号": danhao}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def reverse_detail(row_id):
    """单行红字冲销：在同一张单里补一条负数明细，回补库存，原行保留。"""
    c = conn()
    try:
        c.execute("BEGIN")
        if not has_detail_column(c):
            raise ValueError("数据库缺少「冲销源ID」字段，请重启程序完成升级")
        d = c.execute("select * from 销售明细 where ID=?", (row_id,)).fetchone()
        if not d:
            raise ValueError("明细不存在")
        head = c.execute("select * from 销售单 where 单据号=? limit 1",
                         (d["单据号"],)).fetchone()
        if not head:
            raise ValueError("明细所属单据不存在")
        if (head["结算方式"] or "") in ("收款", "冲销"):
            raise ValueError("红字单 / 收款单的明细不能冲销")
        if d["冲销源ID"]:
            raise ValueError("这是红字行，不能再冲销")
        if c.execute("select 1 from 销售明细 where 冲销源ID=? limit 1", (row_id,)).fetchone():
            raise ValueError("这行明细已经冲销过了")
        qty = float(d["数量"] or 0)
        if qty <= 0:
            raise ValueError("这行明细数量不是正数，无需冲销")
        if sale_void_of(c, d["单据号"]):
            raise ValueError("这张单已经整单冲销，不需要再冲销单行")

        c.execute("""insert into 销售明细
            (单据号,产品名称,颜色,单位,数量,单价,金额,匹数,批次号,冲销源ID)
            values (?,?,?,?,?,?,?,?,?,?)""",
            (d["单据号"], d["产品名称"], d["颜色"], d["单位"], -qty,
             float(d["单价"] or 0), -round(float(d["金额"] or 0), 2),
             -float(d["匹数"] or 0), d["批次号"], d["ID"]))
        customer = head["客户名称"] or ""
        if customer:
            recalc_customer_from(c, customer, head["日期"], head["ID"])
        else:
            recalc_sale(c, d["单据号"])
        c.commit()
        return {"success": True, "单据号": d["单据号"],
                "冲销金额": round(float(d["金额"] or 0), 2),
                "余额": ar_balance(c, customer) if customer else 0}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()



def fmt_num(v):
    """数量格式化：整数不带小数，小数最多 3 位，带千分位。"""
    v = float(v or 0)
    if abs(v - round(v)) < 1e-9:
        return "{:,}".format(int(round(v)))
    return "{:,.3f}".format(v).rstrip("0").rstrip(".")


def fmt_money(v):
    return "¥{:,.2f}".format(float(v or 0))


def txt(v):
    """把前端传来的值安全地转成去空白的字符串。

    前端偶尔会把整个对象当字段值传上来（例如按钮回调误把事件对象当参数），
    直接 .strip() 会抛英文 AttributeError；这里统一挡掉并给中文提示。
    """
    if v is None:
        return ""
    if isinstance(v, (dict, list, tuple, set)):
        raise ValueError("提交的数据格式不正确（有字段被传成了对象），请刷新页面后重试")
    return str(v).strip()


def norm_day(value, field="日期"):
    """业务日期统一成 YYYY-MM-DD：空值落到今天，格式不对直接拒绝。

    以前这里不校验，前端传个空串或错格式也能入库，之后按日期排序、
    取期初余额都会错位，账页上还会出现 '2026-13-45' 这种假日期。
    """
    s = txt(value)
    if not s:
        return datetime.now().strftime("%Y-%m-%d")
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        raise ValueError("%s格式应为 YYYY-MM-DD，收到「%s」" % (field, s))
    y, mo, d = (int(x) for x in m.groups())
    try:
        datetime(y, mo, d)          # 拒绝 2026-13-45 这类「格式对但日期不存在」
    except ValueError:
        raise ValueError("%s不是有效日期：%s" % (field, s))
    return "%04d-%02d-%02d" % (y, mo, d)


def stats_of(node):
    c = conn()
    try:
        st = settings_of(c)
        low = float(st.get("low_stock") or 0)
        today = datetime.now().strftime("%Y-%m-%d")
        month = datetime.now().strftime("%Y-%m")
        if node == 13:
            kinds = c.execute("select count(distinct 产品名称) from 库存明细 where 结存数量>0").fetchone()[0]
            batches = c.execute("select count(*) from 库存明细 where 结存数量>0").fetchone()[0]
            total = c.execute("select ifnull(sum(结存数量),0) from 库存明细").fetchone()[0]
            # 低库存只算「还有货但快卖完」的批次；结存 0 是卖完了，不算预警
            warn = c.execute("select count(*) from 库存明细 "
                             "where 结存数量>0 and 结存数量<=?", (low,)).fetchone()[0]
            return [
                {"label": "在库品种", "value": str(kinds), "cls": "ok"},
                {"label": "在库批次", "value": str(batches)},
                {"label": "库存总量", "value": fmt_num(total)},
                {"label": "低库存批次", "value": str(warn), "cls": "warn" if warn else ""},
            ]
        if node == 11:
            cnt = c.execute("select count(*) from 入库单").fetchone()[0]
            total = c.execute("select ifnull(sum(数量),0) from 入库登记").fetchone()[0]
            kinds = c.execute("select count(distinct 产品名称) from 入库登记").fetchone()[0]
            batches = c.execute("select count(distinct 批次号) from 入库登记").fetchone()[0]
            return [
                {"label": "入库单数", "value": str(cnt)},
                {"label": "入库总量", "value": fmt_num(total), "cls": "ok"},
                {"label": "涉及品种", "value": str(kinds)},
                {"label": "批次数", "value": str(batches)},
            ]
        if node == 12:
            cnt = c.execute("select count(*) from 出库登记").fetchone()[0]
            total = c.execute("select ifnull(sum(数量),0) from 出库登记").fetchone()[0]
            auto = c.execute("select count(*) from 出库登记 where 自动出库=1").fetchone()[0]
            return [
                {"label": "出库单数", "value": str(cnt)},
                {"label": "出库总量", "value": fmt_num(total), "cls": "ok"},
                {"label": "销售自动出库", "value": str(auto)},
                {"label": "手工出库", "value": str(cnt - auto)},
            ]
        if node == 7:
            cnt = c.execute("select count(*) from 销售单 "
                            "where ifnull(结算方式,'') not in ('收款','冲销') "
                            "and not exists (select 1 from 销售单 t where t.结算方式='冲销' "
                            " and t.备注='红字冲销 '||销售单.单据号)").fetchone()[0]
            t_amt = c.execute("select ifnull(sum(本次单款),0) from 销售单 where 日期 like ?",
                              (today + "%",)).fetchone()[0]
            m_amt = c.execute("select ifnull(sum(本次单款),0) from 销售单 where 日期 like ?",
                              (month + "%",)).fetchone()[0]
            debt = latest_debt_total(c)
            return [
                {"label": "销售单数", "value": str(cnt)},
                {"label": "今日销售额", "value": fmt_money(t_amt), "cls": "ok"},
                {"label": "本月销售额", "value": fmt_money(m_amt)},
                {"label": "应收账款", "value": fmt_money(debt), "cls": "warn" if debt else ""},
            ]
        if node == 4:
            cnt = c.execute("select count(*) from 产品信息").fetchone()[0]
            batches = c.execute(
                "select count(*) from 库存明细 where 结存数量>0").fetchone()[0]
            colors = c.execute(
                "select count(distinct 颜色) from 库存明细 where 结存数量>0").fetchone()[0]
            return [
                {"label": "产品品种", "value": str(cnt), "cls": "ok"},
                {"label": "在库批次", "value": str(batches)},
                {"label": "在库颜色", "value": str(colors)},
                {"label": "默认单位", "value": st.get("default_unit") or "匹"},
            ]
        return None
    finally:
        c.close()


def dashboard():
    c = conn()
    try:
        st = settings_of(c)
        low = float(st.get("low_stock") or 0)
        today = datetime.now().strftime("%Y-%m-%d")
        month = datetime.now().strftime("%Y-%m")
        today_amt = c.execute("select ifnull(sum(本次单款),0) from 销售单 where 日期 like ?",
                              (today + "%",)).fetchone()[0]
        # 与销售开单页的「销售单数」同一口径：收款/冲销不算，已整单冲销的原单也不算
        today_cnt = c.execute("select count(*) from 销售单 where 日期 like ? "
                              "and ifnull(结算方式,'') not in ('收款','冲销') "
                              "and not exists (select 1 from 销售单 t where t.结算方式='冲销' "
                              " and t.备注='红字冲销 '||销售单.单据号)",
                              (today + "%",)).fetchone()[0]
        month_amt = c.execute("select ifnull(sum(本次单款),0) from 销售单 where 日期 like ?",
                              (month + "%",)).fetchone()[0]
        in_today = c.execute("select ifnull(sum(数量),0) from 入库登记 where 日期 like ?",
                             (today + "%",)).fetchone()[0]
        stock_total = c.execute("select ifnull(sum(结存数量),0) from 库存明细").fetchone()[0]
        debt = latest_debt_total(c)
        # 预警只看还有结存的批次：结存 0 = 这个批次已经卖完，不再提示缺货
        low_rows = [dict(r) for r in c.execute(
            "select 产品名称,颜色,批次号,结存数量 from 库存明细 "
            "where 结存数量>0 and 结存数量<=? order by 结存数量, 产品名称 limit 8", (low,))]
        # 首页最近销售：已整单冲销的不再露头（否则冲掉的单还挂在首页上）
        recent = [dict(r) for r in c.execute(
            "select 单据号,日期,客户名称,合计重量,本次单款,总欠款 from 销售单 "
            "where ifnull(结算方式,'') not in ('收款','冲销') "
            "and not exists (select 1 from 销售单 t where t.结算方式='冲销' "
            " and t.备注='红字冲销 '||销售单.单据号) "
            "order by 日期 desc, ID desc limit 6")]

        trend = []
        for i in range(6, -1, -1):
            d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
            amt = c.execute("select ifnull(sum(本次单款),0) from 销售单 where 日期 like ?",
                            (d + "%",)).fetchone()[0]
            trend.append({"day": d[5:], "amount": float(amt)})
        return {
            "kpi": {"today_amount": float(today_amt), "today_orders": today_cnt,
                    "month_amount": float(month_amt), "in_today": float(in_today),
                    "stock_total": float(stock_total), "debt": float(debt),
                    "low_count": c.execute(
                        "select count(*) from 库存明细 "
                        "where 结存数量>0 and 结存数量<=?", (low,)).fetchone()[0]},
            "recent": recent, "low": low_rows, "trend": trend,
            "settings": st,
        }
    finally:
        c.close()


# ---------------------------------------------------------------- 经营报表

# 批次加权进货成本：同一批次多次入库时按金额/数量加权，取不到成本记为 None
COST_SUB = ("(select 批次号, sum(金额)/nullif(sum(数量),0) as 成本 "
            " from 入库登记 where ifnull(数量,0)>0 group by 批次号)")

# 真实销售单（排除收款单与红字冲销单）——用于数单据张数
SALE_HEAD_FILTER = ("ifnull(结算方式,'') in ('现金','挂账','部分') "
                    "and not exists (select 1 from 销售单 t where t.结算方式='冲销' "
                    " and t.备注='红字冲销 '||销售单.单据号)")


def _parse_day(s, default):
    s = txt(s).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except Exception:
        return default


def _pct(now, prev):
    """环比：基期为 0 时返回 None（前端显示「—」而不是假的 100%）。"""
    now, prev = float(now or 0), float(prev or 0)
    if abs(prev) < 0.005:
        return None
    return round((now - prev) / abs(prev) * 100.0, 1)


def _sale_amount(c, start, end):
    """销售净额：明细金额合计。红字明细是负数，与原单自动抵消。"""
    return float(c.execute(
        "select ifnull(sum(s.金额),0) from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
        "where substr(a.日期,1,10) between ? and ? and ifnull(a.结算方式,'')<>'收款'",
        (start, end)).fetchone()[0] or 0)


def report_of(start="", end="", gran=""):
    c = conn()
    try:
        today = datetime.now()
        d1 = _parse_day(end, today)
        d0 = _parse_day(start, d1.replace(day=1))
        if d0 > d1:
            d0, d1 = d1, d0
        start, end = d0.strftime("%Y-%m-%d"), d1.strftime("%Y-%m-%d")
        days = (d1 - d0).days + 1

        # 上期 = 紧邻的等长区间，用于环比
        p1 = d0 - timedelta(days=1)
        p0 = p1 - timedelta(days=days - 1)
        p_start, p_end = p0.strftime("%Y-%m-%d"), p1.strftime("%Y-%m-%d")

        # ---- 一次取出区间内的销售明细，所有维度都从这一份数据聚合，口径不会打架
        rows = c.execute(
            "select substr(a.日期,1,10) as d, a.单据号, a.客户名称, a.经手人, "
            "       s.产品名称, s.数量, s.金额, cb.成本 "
            "from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
            "left join " + COST_SUB + " cb on cb.批次号=s.批次号 "
            "where substr(a.日期,1,10) between ? and ? "
            "and ifnull(a.结算方式,'')<>'收款' limit 200000",
            (start, end)).fetchall()

        amount = qty = cost = profit = 0.0
        no_cost = 0
        prod, cust, staff, day_map = {}, {}, {}, {}
        tickets = set()
        for r in rows:
            amt = float(r["金额"] or 0)
            q = float(r["数量"] or 0)
            unit_cost = r["成本"]
            amount += amt
            qty += q
            if unit_cost is None:
                no_cost += 1
            else:
                cst = q * float(unit_cost)
                cost += cst
                profit += amt - cst
            tickets.add(r["单据号"])

            p = prod.setdefault(r["产品名称"] or "（未命名产品）",
                                {"qty": 0.0, "amount": 0.0, "profit": 0.0,
                                 "no_cost": 0, "tickets": set()})
            p["qty"] += q
            p["amount"] += amt
            p["tickets"].add(r["单据号"])
            if unit_cost is None:
                p["no_cost"] += 1
            else:
                p["profit"] += amt - q * float(unit_cost)

            cu = cust.setdefault(r["客户名称"] or "散客",
                                 {"qty": 0.0, "amount": 0.0, "tickets": set()})
            cu["qty"] += q
            cu["amount"] += amt
            cu["tickets"].add(r["单据号"])

            st = staff.setdefault(r["经手人"] or "未指定",
                                  {"qty": 0.0, "amount": 0.0, "tickets": set()})
            st["qty"] += q
            st["amount"] += amt
            st["tickets"].add(r["单据号"])

            dm = day_map.setdefault(r["d"], {"amount": 0.0, "qty": 0.0, "tickets": set()})
            dm["amount"] += amt
            dm["qty"] += q
            dm["tickets"].add(r["单据号"])

        # ---- 订单数、回款走表头（明细为空的手工单也算一张单）
        def orders_between(s, e):
            return int(c.execute(
                "select count(*) from 销售单 where substr(日期,1,10) between ? and ? and "
                + SALE_HEAD_FILTER, (s, e)).fetchone()[0] or 0)

        def received_between(s, e):
            # 净回款：现金/部分/收款为正，撤销收款与红字退钱为负
            return float(c.execute(
                "select ifnull(sum(本次来款),0) from 销售单 "
                "where substr(日期,1,10) between ? and ?", (s, e)).fetchone()[0] or 0)

        orders = orders_between(start, end)
        received = received_between(start, end)
        p_amount = _sale_amount(c, p_start, p_end)
        p_orders = orders_between(p_start, p_end)
        p_received = received_between(p_start, p_end)
        p_qty = float(c.execute(
            "select ifnull(sum(s.数量),0) from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
            "where substr(a.日期,1,10) between ? and ? and ifnull(a.结算方式,'')<>'收款'",
            (p_start, p_end)).fetchone()[0] or 0)

        # ---- 趋势：跨度大自动按月，否则按日；缺的区间补 0，图才不断档
        if gran not in ("day", "month"):
            gran = "month" if days > 92 else "day"
        trend = []
        if gran == "day":
            cur, last = d0, d1
            while cur <= last:
                k = cur.strftime("%Y-%m-%d")
                v = day_map.get(k, {"amount": 0.0, "qty": 0.0, "tickets": set()})
                trend.append({"key": k, "label": k[5:], "amount": round(v["amount"], 2),
                              "qty": round(v["qty"], 2), "orders": len(v["tickets"])})
                cur += timedelta(days=1)
        else:
            months, cur = [], d0.replace(day=1)
            while cur <= d1:
                months.append(cur.strftime("%Y-%m"))
                cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
            for k in months:
                v = {"amount": 0.0, "qty": 0.0, "tickets": set()}
                for dk, dv in day_map.items():
                    if dk[:7] == k:
                        v["amount"] += dv["amount"]
                        v["qty"] += dv["qty"]
                        v["tickets"] |= dv["tickets"]
                trend.append({"key": k, "label": k[2:], "amount": round(v["amount"], 2),
                              "qty": round(v["qty"], 2), "orders": len(v["tickets"])})

        # ---- 排行
        def top(dic, n=12):
            out = []
            for name, v in dic.items():
                amt = round(v["amount"], 2)
                item = {"name": name, "amount": amt, "qty": round(v["qty"], 2),
                        "orders": len(v["tickets"]),
                        "share": round(amt / amount * 100, 1) if abs(amount) > 0.005 else 0}
                if "profit" in v:
                    item["profit"] = round(v["profit"], 2)
                    item["rate"] = (round(v["profit"] / amt * 100, 1)
                                    if abs(amt) > 0.005 and not v["no_cost"] else None)
                out.append(item)
            out.sort(key=lambda x: -x["amount"])
            return out[:n]

        products = top(prod, 12)
        customers = top(cust, 12)
        staffs = top(staff, 10)

        # 客户排行带上当前应收余额（这是「此刻」的余额，不受报表区间限制）
        debt_of = {}
        try:
            for r in c.execute(SQL_DEBT):
                debt_of[r["客户名称"]] = float(r["应收余额"] or 0)
        except Exception:
            pass
        for cu in customers:
            cu["debt"] = round(debt_of.get(cu["name"], 0), 2)

        # ---- 结算方式结构（现金 / 挂账 / 部分 / 红字冲销）
        pay = []
        for r in c.execute(
                "select ifnull(结算方式,'挂账') m, count(*) n, "
                " ifnull(sum(本次单款),0) amt, ifnull(sum(本次来款),0) paid "
                "from 销售单 where substr(日期,1,10) between ? and ? "
                "and ifnull(结算方式,'')<>'收款' group by 1 order by amt desc",
                (start, end)):
            pay.append({"method": r["m"], "orders": int(r["n"]),
                        "amount": round(float(r["amt"] or 0), 2),
                        "paid": round(float(r["paid"] or 0), 2)})

        # ---- 库存快照（此刻，不是区间）
        kinds, batches, inv_qty = c.execute(
            "select count(distinct 产品名称), count(*), ifnull(sum(结存数量),0) "
            "from 库存明细 where 结存数量>0").fetchone()
        inv_cost = float(c.execute(
            "select ifnull(sum(k.结存数量*cb.成本),0) from 库存明细 k "
            "left join " + COST_SUB + " cb on cb.批次号=k.批次号 "
            "where k.结存数量>0", ).fetchone()[0] or 0)

        st = settings_of(c)
        slow_days = int(st.get("slow_days") or 60)
        slow = []
        for r in c.execute(
                "select k.批次号, k.产品名称, k.颜色, k.结存数量, k.更新日期, cb.成本, "
                " (select max(substr(o.日期,1,10)) from 出库登记 o "
                "  where o.批次号=k.批次号) last_out "
                "from 库存明细 k left join " + COST_SUB + " cb on cb.批次号=k.批次号 "
                "where k.结存数量>0"):
            ref = r["last_out"] or (str(r["更新日期"] or "")[:10]) or ""
            try:
                idle = (today - datetime.strptime(ref, "%Y-%m-%d")).days
            except Exception:
                idle = 0
            if idle >= slow_days:
                slow.append({"batch": r["批次号"], "name": r["产品名称"],
                             "color": r["颜色"], "qty": float(r["结存数量"] or 0),
                             "cost": round(float(r["结存数量"] or 0) * float(r["成本"] or 0), 2),
                             "days": idle, "last_out": ref or "从未出库"})
        slow.sort(key=lambda x: -x["days"])

        debt_total = latest_debt_total(c)
        top_debt = sorted([{"name": k, "debt": round(v, 2)}
                           for k, v in debt_of.items() if v > 0.005],
                          key=lambda x: -x["debt"])[:8]

        return {
            "range": {"start": start, "end": end, "days": days, "gran": gran},
            "prev": {"start": p_start, "end": p_end},
            "kpi": {
                "amount": round(amount, 2), "qty": round(qty, 2), "orders": orders,
                "avg": round(amount / orders, 2) if orders else 0,
                "received": round(received, 2), "debt": round(debt_total, 2),
                "cost": round(cost, 2), "profit": round(profit, 2),
                "rate": round(profit / amount * 100, 1) if abs(amount) > 0.005 else None,
                "no_cost": no_cost,
                "amount_prev": round(p_amount, 2), "qty_prev": round(p_qty, 2),
                "orders_prev": p_orders, "received_prev": round(p_received, 2),
                "amount_dod": _pct(amount, p_amount), "qty_dod": _pct(qty, p_qty),
                "orders_dod": _pct(orders, p_orders),
                "received_dod": _pct(received, p_received),
            },
            "trend": trend, "products": products, "customers": customers,
            "staff": staffs, "pay": pay,
            "stock": {"qty": round(float(inv_qty or 0), 2),
                      "kinds": int(kinds or 0), "batches": int(batches or 0),
                      "cost": round(inv_cost, 2), "slow_days": slow_days,
                      "slow": slow[:8], "slow_count": len(slow)},
            "debt_top": top_debt,
        }
    finally:
        c.close()


def lookup_options():
    c = conn()
    try:
        customers = [r[0] for r in c.execute(
            "select 客户名称 from 客户信息 where 客户名称 is not null and 客户名称<>'' "
            "order by 序号 is null, 序号, ID")]
        products = []
        for r in c.execute("select 产品名称,单位 from 产品信息 order by 序号 is null, 序号, ID"):
            py = pinyin_of(r[0])
            products.append({"name": r[0], "unit": r[1] or "匹",
                             "py": py, "pyLow": py.lower()})
        colors = [r[0] for r in c.execute(
            "select distinct 颜色 from (select 颜色 from 库存明细 union "
            "select 颜色 from 入库登记 union select 颜色 from 销售明细) "
            "where 颜色 is not null and 颜色<>'' order by 颜色")]
        suppliers = [r[0] for r in c.execute(
            "select 单位名称 from 单位信息 where 单位名称 is not null")]
        return {"customers": customers, "products": products,
                "batches": fetch_batches()["rows"], "colors": colors,
                "suppliers": suppliers, "settings": settings_of(c)}
    finally:
        c.close()


# ---------------------------------------------------------------- 拼音

_PY_BOUND = [0xB0A1, 0xB0C5, 0xB2C1, 0xB4EE, 0xB6EA, 0xB7A2, 0xB8C1, 0xB9FE,
             0xBBF7, 0xBFA6, 0xC0AC, 0xC2E8, 0xC4C3, 0xC5B6, 0xC5BE, 0xC6DA,
             0xC8BB, 0xC8F6, 0xCBFA, 0xCDDA, 0xCEF4, 0xD1B9, 0xD4D1]
_PY_LETTERS = "ABCDEFGHJKLMNOPQRSTWXYZ"


def py_initial(ch):
    try:
        b = ch.encode("gb2312")
        code = (b[0] << 8) + b[1]
    except Exception:
        return ""
    for i, bound in enumerate(_PY_BOUND):
        if code < bound:
            return _PY_LETTERS[i - 1] if i > 0 else "A"
    return "Z"


def pinyin_of(text):
    out = []
    for ch in str(text or ""):
        if "\u4e00" <= ch <= "\u9fff":
            out.append(py_initial(ch))
        elif ch.isalnum():
            out.append(ch.upper())
    return "".join(out)


# ---------------------------------------------------------------- 库存工具

def stock_rows(c, batch, product=None, color=None, unit=None):
    sql = "select * from 库存明细 where 批次号=?"
    args = [batch]
    for k, v in (("产品名称", product), ("颜色", color), ("单位", unit)):
        if v:
            sql += " and %s=?" % quote(k)
            args.append(v)
    return [dict(r) for r in c.execute(sql, args)]


def pick_batch(c, payload):
    """根据批次号补全产品/颜色/单位，并校验一致性。返回 (库存行, 可用数量)。"""
    batch = txt(payload.get("批次号"))
    if not batch:
        raise ValueError("出库必须指定批次号，否则无法扣减库存")
    rows = stock_rows(c, batch, payload.get("产品名称"),
                      payload.get("颜色"), payload.get("单位"))
    if not rows:
        all_rows = stock_rows(c, batch)
        if not all_rows:
            raise ValueError("批次「%s」不存在，请先入库" % batch)
        raise ValueError("批次「%s」的产品/颜色/单位不匹配，请重新选择" % batch)
    r = rows[0]
    for k in ("产品名称", "颜色", "单位"):
        if not payload.get(k):
            payload[k] = r[k]
    return r, float(r["结存数量"] or 0)


def check_stock(c, payload, old=None):
    r, available = pick_batch(c, payload)
    qty = float(payload.get("数量") or 0)
    if qty <= 0:
        raise ValueError("数量必须大于 0")
    if old:
        same = all((old.get(k) or "") == (payload.get(k) or "")
                   for k in ("批次号", "产品名称", "颜色", "单位"))
        if same:
            available += float(old.get("数量") or 0)
    if qty > available + 1e-9:
        raise ValueError("批次「%s」当前结存 %g，不能出库 %g" %
                         (payload["批次号"], available, qty))
    return r


# ---------------------------------------------------------------- 写入

def next_code(c, table, prefix, width=3):
    """生成单据号：前缀 + 年月日 + 流水号。"""
    head = prefix + datetime.now().strftime("%Y%m%d")
    row = c.execute("select max(单据号) from %s where 单据号 like ?" % quote(table),
                    (head + "%",)).fetchone()[0]
    seq = 1
    if row and str(row).startswith(head):
        tail = str(row)[len(head):]
        if tail.isdigit():
            seq = int(tail) + 1
    return head + str(seq).zfill(width)


def write_detail(data, row_id=None):
    c = conn()
    try:
        valid = fields_of(c, "销售明细")
        # 冲销源ID 是红字行的审计标记，只能由冲销接口写入，不接受前端提交
        payload = {k: v for k, v in data.items()
                   if k in valid and k not in ("ID", "冲销源ID")}
        if not payload.get("单据号"):
            raise ValueError("单据号不能为空")
        bh = c.execute("select 结算方式,客户名称,日期,ID,ifnull(本次单款,0) as 本次单款,"
                       "ifnull(本次来款,0) as 本次来款 from 销售单 where 单据号=? limit 1",
                       (payload["单据号"],)).fetchone()
        if not bh:
            # 没有抬头就写明细会生成孤儿行：库存被扣、却查不到对应销售单
            raise ValueError("单据「%s」不存在，不能写入明细；请重新打开这张销售单"
                             % payload["单据号"])
        if (bh["结算方式"] or "") in ("收款", "冲销"):
            raise ValueError("红字冲销单 / 收款单不能手工加明细")
        if sale_void_of(c, payload["单据号"]):
            raise ValueError("这张单已经整单冲销，不能再改明细")
        # 已结清（现金当场收齐）的单不允许再加明细：加了货但钱没跟着收，
        # 会把一笔已结账的单变成欠款。要加货请先把结算方式改成挂账/部分。
        if row_id is None:
            amt0 = float(bh["本次单款"] or 0)
            paid0 = float(bh["本次来款"] or 0)
            if amt0 > 0.005 and paid0 >= amt0 - 0.005:
                raise ValueError("这张单已经结清（%s，实收 %s），不能再新增明细；"
                                 "如需继续加货，请先点「结算方式」改成挂账或部分" %
                                 (bh["结算方式"] or settle_method(amt0, paid0),
                                  fmt_money(paid0)))
        if payload.get("数量") in (None, ""):
            raise ValueError("数量不能为空")
        payload["数量"] = float(payload["数量"])
        if payload["数量"] <= 0:
            raise ValueError("数量必须大于 0")

        price = float(payload.get("单价") or 0)
        if price < -1e-9:
            raise ValueError("单价不能为负数")
        if not payload.get("批次号"):
            raise ValueError("销售明细必须选择批次，不能超出库存")
        r, available = pick_batch(c, payload)
        payload["批次号"] = r["批次号"]
        if row_id:
            old = c.execute("select * from 销售明细 where ID=?", (row_id,)).fetchone()
            if old is None:
                raise ValueError("要修改的明细不存在（可能已被冲销或删除），请刷新后重试")
            # 明细不能跨单据搬运：改单只能在同一张单里改
            if old["单据号"] != payload["单据号"]:
                raise ValueError("明细 %s 属于单据 %s，不能改挂到 %s"
                                 % (row_id, old["单据号"], payload["单据号"]))
            if old["批次号"] == payload["批次号"]:
                available += float(old["数量"] or 0)
            if old is not None and "冲销源ID" in old.keys() and old["冲销源ID"]:
                raise ValueError("这是红字冲销行，不能修改")
            if old is not None and has_detail_column(c) and c.execute(
                    "select 1 from 销售明细 where 冲销源ID=? limit 1", (row_id,)).fetchone():
                raise ValueError("这行明细已冲销，不能再修改")
        if payload["数量"] > available + 1e-9:
            raise ValueError("批次「%s」当前结存 %g，不能销售 %g" %
                             (payload["批次号"], available, payload["数量"]))
        payload["金额"] = round(payload["数量"] * price, 2)

        cols = list(payload.keys())
        if row_id is None:
            c.execute("insert into 销售明细 (%s) values (%s)" % (
                ",".join(quote(x) for x in cols), ",".join("?" for _ in cols)),
                [payload[x] for x in cols])
        else:
            c.execute("update 销售明细 set %s where ID=?" % (
                ",".join("%s=?" % quote(x) for x in cols)),
                [payload[x] for x in cols] + [row_id])
        recalc_sale(c, payload["单据号"])
        # 改了本单金额，后面每一笔的「上期/累计欠款」都会变，
        # 必须从本单起把该客户的欠款链整段重算，否则列表上留着旧数字
        recalc_customer_from(c, bh["客户名称"], bh["日期"], bh["ID"])
        c.commit()
        return {"success": True}
    finally:
        c.close()


def delete_detail(row_id):
    c = conn()
    try:
        r = c.execute("select 单据号 from 销售明细 where ID=?", (row_id,)).fetchone()
        if not r:
            raise ValueError("明细不存在")
        # 整单已红字冲销：原单与原明细是审计凭证，删了红字单就指向了不存在的单
        if sale_void_of(c, r[0]):
            raise ValueError("这张单已整单冲销，原单和明细必须保留")
        if has_detail_column(c):
            red = c.execute("select ifnull(冲销源ID,0) from 销售明细 where ID=?",
                            (row_id,)).fetchone()
            if red and red[0]:
                raise ValueError("红字冲销行不能删除；如需恢复请重新开单")
            if c.execute("select 1 from 销售明细 where 冲销源ID=? limit 1",
                         (row_id,)).fetchone():
                raise ValueError("这行明细已被红字冲销，原单必须保留")
        head = c.execute("select 客户名称,日期,ID from 销售单 where 单据号=? limit 1",
                         (r[0],)).fetchone()
        c.execute("delete from 销售明细 where ID=?", (row_id,))
        recalc_sale(c, r[0])
        if head and head["客户名称"]:
            recalc_customer_from(c, head["客户名称"], head["日期"], head["ID"])
        c.commit()
        return {"success": True}
    finally:
        c.close()


def settle_method(amount, paid):
    """按「本单金额 / 实收金额」推导结算方式。

    现金 = 本单当场收清（实收 ≥ 本单金额），不进应收；
    挂账 = 一分没收到，全额进应收；
    部分 = 收了一部分，剩下计入应收。
    """
    amount = float(amount or 0)
    paid = float(paid or 0)
    if paid <= 0.005:
        return "挂账"
    if paid >= amount - 0.005:
        return "现金"
    return "部分"


def recalc_sale(c, danhao):
    """按明细重算销售单合计，并按业务日期重算上期欠款/累计欠款。

    结算方式也跟着金额/实收一起同步：改明细数量后「现金」的单可能变成
    「部分」，这里一并纠正，避免出现「写着现金、其实还欠着钱」。
    收款单（收款）和红字单（冲销）不参与推导。
    """
    if not danhao:
        return
    head = c.execute("select ID,客户名称,日期,本次来款,ifnull(结算方式,'') as 结算方式 "
                     "from 销售单 where 单据号=? order by ID limit 1", (danhao,)).fetchone()
    if not head:
        return
    s = c.execute("select ifnull(sum(数量),0), ifnull(sum(匹数),0), "
                  "ifnull(sum(金额),0) from 销售明细 where 单据号=?", (danhao,)).fetchone()
    prev = ar_balance_at(c, head["客户名称"], head["日期"], head["ID"])
    paid = float(head["本次来款"] or 0)
    amount = float(s[2] or 0)
    total = round(prev + amount - paid, 2)
    sets = "合计重量=?, 合计匹数=?, 本次单款=?, 上单欠款=?, 总欠款=?"
    args = [float(s[0]), float(s[1]), amount, prev, total]
    if head["结算方式"] in ("", "现金", "挂账", "部分"):
        sets += ", 结算方式=?"
        args.append(settle_method(amount, paid))
    args.append(danhao)
    c.execute("update 销售单 set " + sets + " where 单据号=?", args)


def recalc_customer_from(c, customer, start_date=None, start_id=0):
    """把该客户从某笔（含）起的欠款链按业务日期顺序重算。

    补录旧单、改日期、收款冲销都会影响后面每一笔的上期欠款，所以按
    (日期, ID) 顺序整段重算，保证单据上的「累计欠款」和台账余额一致。
    """
    sql = "select 单据号 from 销售单 where 客户名称=?"
    args = [customer]
    if start_date is not None:
        sql += " and (ifnull(日期,'')>? or (ifnull(日期,'')=? and ID>=?))"
        args += [str(start_date or ""), str(start_date or ""), int(start_id)]
    sql += " order by 日期, ID"
    for r in c.execute(sql, args).fetchall():
        recalc_sale(c, r[0])


def update_settle(data):
    """调整一张销售单的结算方式（现金 / 挂账 / 部分）。

    只改「本次来款 + 结算方式」，不改明细和库存；改完按 (日期, ID) 把该客户
    后面的欠款链整段重算，保证单据上的累计欠款与台账一致。
    收款单、红字单、已整单冲销的单不能调。
    """
    danhao = txt(data.get("单据号"))
    if not danhao:
        raise ValueError("单据号不能为空")
    c = conn()
    try:
        head = c.execute("select ID,客户名称,日期,ifnull(本次单款,0) as 本次单款,"
                         "ifnull(本次来款,0) as 本次来款,ifnull(上单欠款,0) as 上单欠款,"
                         "ifnull(结算方式,'') as 结算方式 from 销售单 where 单据号=? "
                         "order by ID limit 1", (danhao,)).fetchone()
        if not head:
            raise ValueError("单据 %s 不存在" % danhao)
        if head["结算方式"] in ("收款", "冲销"):
            raise ValueError("收款单 / 红字冲销单不能调整结算方式")
        if (head["客户名称"] or "") in ("", GUEST):
            # 散客单开单时被强制收清；允许改成挂账会凭空造出一笔无主欠款
            raise ValueError("散客单必须当场现金结清，不能调整结算方式；"
                             "要挂账请先建客户档案再重新开单")
        if sale_void_of(c, danhao):
            raise ValueError("这张单已经整单冲销，不能再调整结算方式")

        amount = float(head["本次单款"] or 0)
        # 上期欠款按流水实时算，不读库里的旧字段：补录/改单后旧字段可能还没重算
        prev = ar_balance_at(c, head["客户名称"], head["日期"], head["ID"])
        # 允许实收超过本单金额去抵上期欠款，但最多把欠款抵到 0
        limit = round(amount + max(0.0, prev), 2)
        paid = data.get("实收金额")
        if paid in (None, ""):
            paid = data.get("本次来款")
        paid = round(float(paid or 0), 2)
        if paid < -0.005:
            raise ValueError("实收金额不能为负数")
        if paid > limit + 0.005:
            raise ValueError("实收 %s 超过可收 %s（本单 %s + 上期欠款 %s）" % (
                fmt_money(paid), fmt_money(limit), fmt_money(amount), fmt_money(prev)))

        method = settle_method(amount, paid)
        c.execute("BEGIN")
        c.execute("update 销售单 set 本次来款=?, 总欠款=?, 结算方式=? where 单据号=?",
                  (paid, round(prev + amount - paid, 2), method, danhao))
        recalc_customer_from(c, head["客户名称"], head["日期"], head["ID"])
        row = c.execute("select 上单欠款,总欠款 from 销售单 where 单据号=?",
                        (danhao,)).fetchone()
        c.commit()
        return {"success": True, "单据号": danhao, "结算方式": method, "实收": paid,
                "上期欠款": round(float(row[0] or 0), 2),
                "累计欠款": round(float(row[1] or 0), 2),
                "应收余额": ar_balance(c, head["客户名称"])}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def checkout(data):
    """一次性结账：建销售单 + 多条明细，触发器自动出库扣库存。"""
    items = data.get("items") or []
    if not items:
        raise ValueError("请至少添加一个产品")
    customer = txt(data.get("客户名称"))
    # 「散客」和「没填客户」是同一种业务：不建应收、必须现金结清。
    # 以前只判空串，客户名手输「散客」时会被当成正常客户，挂账后这笔
    # 欠款既不在客户账款里（SQL_DEBT 排除散客），也没有任何人能追，等于凭空蒸发。
    guest = (not customer) or customer == GUEST
    if guest:
        if txt(data.get("结算方式")) not in ("", "现金"):
            raise ValueError("散客只能现金结清，不能挂账；要挂账请先建客户档案")
        customer = GUEST
    date = norm_day(data.get("日期"))
    operator = data.get("经手人") or ""
    paid = data.get("实收金额")
    if paid in (None, ""):
        paid = data.get("本次来款") or 0
    paid = round(float(paid or 0), 2)

    c = conn()
    try:
        c.execute("BEGIN")
        # 先校验所有明细的库存，避免部分成功
        used = {}
        for it in items:
            name = txt(it.get("产品名称"))
            qty = float(it.get("数量") or 0)
            if qty <= 0:
                raise ValueError("「%s」数量必须大于 0" % name)
            price = float(it.get("单价") or 0)
            if price < -1e-9:
                raise ValueError("「%s」单价不能为负数" % name)
            batch = txt(it.get("批次号"))
            if not batch:
                raise ValueError("「%s」没有选择批次；销售必须按批次出库，不能超出库存" % name)
            r, available = pick_batch(c, it)
            key = (r["批次号"], r["产品名称"], r["颜色"], r["单位"])
            available -= used.get(key, 0)
            if qty > available + 1e-9:
                raise ValueError("批次「%s」结存 %g，本次销售 %g 已超出" %
                                 (r["批次号"], available, qty))
            used[key] = used.get(key, 0) + qty

        danhao = next_code(c, "销售单", "", width=4)
        total_qty = sum(float(i.get("数量") or 0) for i in items)
        total_pi = sum(float(i.get("匹数") or 0) for i in items)
        # 金额以服务端计算为准，避免前端传值不一致
        total_amt = round(sum(float(i.get("数量") or 0) * float(i.get("单价") or 0)
                              for i in items), 2)

        cus = c.execute("select 联系人,电话 from 客户信息 where 客户名称=? limit 1",
                        (customer,)).fetchone()
        # 手输的客户名第一次出现时自动建档，否则客户账款里会多出一行查不到联系人的「幽灵客户」
        ensure_customer(c, customer, data.get("联系人"), data.get("电话"))
        if cus is None:
            cus = c.execute("select 联系人,电话 from 客户信息 where 客户名称=? limit 1",
                            (customer,)).fetchone()
        contact = cus[0] if cus else ""
        phone = cus[1] if cus else ""
        # 上期欠款 = 这张单日期之前的余额（补录旧单不会用错余额）
        prev = ar_balance_at(c, customer, date, 1 << 62)

        if guest and paid < total_amt - 0.005:
            raise ValueError("散客现金结账必须全额收款 " + fmt_money(total_amt))

        # 结算方式：现金 / 挂账 / 部分（前端两个按钮，实收可改）
        limit = round(total_amt + max(0.0, prev), 2)
        if paid < -0.005:
            raise ValueError("实收金额不能为负数")
        if paid > limit + 0.005:
            raise ValueError("实收 %s 超过应收 %s（本次 %s + 上期欠款 %s）" % (
                fmt_money(paid), fmt_money(limit), fmt_money(total_amt), fmt_money(prev)))
        if paid >= total_amt - 0.005:
            method = "现金"
        elif paid <= 0.005:
            method = "挂账"
        else:
            method = "部分"

        c.execute("""insert into 销售单
            (单据号,日期,客户名称,联系人,电话,经手人,合计重量,合计匹数,
             上单欠款,本次单款,本次来款,总欠款,备注,操作者,序号,结算方式)
            values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (danhao, date, customer, contact, phone, operator, total_qty, total_pi,
             prev, total_amt, paid, round(prev + total_amt - paid, 2),
             data.get("备注") or "", operator,
             (c.execute("select ifnull(max(序号),0)+1 from 销售单").fetchone()[0]),
             method))

        for i in items:
            name = i.get("产品名称")
            if not name:
                raise ValueError("明细缺少产品名称")
            qty = float(i.get("数量") or 0)
            price = float(i.get("单价") or 0)
            amt = round(qty * price, 2)
            c.execute("""insert into 销售明细
                (单据号,产品名称,颜色,单位,数量,单价,金额,匹数,批次号)
                values (?,?,?,?,?,?,?,?,?)""",
                (danhao, name, i.get("颜色") or "", i.get("单位") or "匹",
                 qty, price, amt, float(i.get("匹数") or 0),
                 i.get("批次号") or None))

        # 插入后按业务日期把这张单及其后面各笔的欠款链整段重算
        new_id = c.execute("select ID from 销售单 where 单据号=?", (danhao,)).fetchone()[0]
        recalc_customer_from(c, customer, date, new_id)
        row = c.execute("select 上单欠款,总欠款 from 销售单 where 单据号=?",
                        (danhao,)).fetchone()
        c.commit()
        return {"success": True, "单据号": danhao, "合计金额": total_amt,
                "结算方式": method, "实收": paid,
                "上期欠款": round(float(row[0] or 0), 2),
                "累计欠款": ar_balance(c, customer), "条数": len(items)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def add_receipt(data):
    """登记一笔收款（不涉及库存），冲减客户应收余额。"""
    customer = txt(data.get("客户名称"))
    # 散客不建应收，收款单挂到「散客」名下也不会出现在客户账款里，直接拒绝
    if not customer or customer == GUEST:
        raise ValueError("散客不参与应收，无需登记收款；请选择具体客户")
    amount = round(float(data.get("金额") or 0), 2)
    if amount <= 0:
        raise ValueError("收款金额必须大于 0")
    date = norm_day(data.get("日期"))
    operator = data.get("经手人") or ""
    c = conn()
    try:
        c.execute("BEGIN")
        prev = ar_balance_at(c, customer, date, 1 << 62)
        advance = bool(data.get("allow_advance"))
        if prev <= 0.005 and not advance:
            raise ValueError("「%s」当前没有应收账款，无需收款" % customer)
        if amount > prev + 0.005 and not advance:
            raise ValueError("收款 %s 超过应收余额 %s；如果是客户预付，请在弹窗里勾选「记为预收」"
                             % (fmt_money(amount), fmt_money(prev)))
        cus = c.execute("select 联系人,电话 from 客户信息 where 客户名称=? limit 1",
                        (customer,)).fetchone()
        ensure_customer(c, customer)
        if cus is None:
            cus = c.execute("select 联系人,电话 from 客户信息 where 客户名称=? limit 1",
                            (customer,)).fetchone()
        code = next_code(c, "销售单", "SK", width=4)
        c.execute("""insert into 销售单
            (单据号,日期,客户名称,联系人,电话,经手人,合计重量,合计匹数,
             上单欠款,本次单款,本次来款,总欠款,备注,操作者,序号,结算方式)
            values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (code, date, customer, cus[0] if cus else "", cus[1] if cus else "",
             operator, 0, 0, prev, 0, amount, round(prev - amount, 2),
             (data.get("备注") or ("预收货款" if amount > prev + 0.005 else "收款")), operator,
             c.execute("select ifnull(max(序号),0)+1 from 销售单").fetchone()[0],
             "收款"))
        new_id = c.execute("select ID from 销售单 where 单据号=?", (code,)).fetchone()[0]
        recalc_customer_from(c, customer, date, new_id)
        c.commit()
        return {"success": True, "单据号": code, "余额": ar_balance(c, customer),
                "本笔余额": round(prev - amount, 2)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()



# ---------------------------------------------------------------- 入库单（一张单多条明细）

def auto_batch(name, color, date):
    """批次号默认规则：产品拼音 + 颜色 + 月日，例如 SJRA01256-120-1126。"""
    py = pinyin_of(name) or str(name or "")
    d = str(date or "")[5:7] + str(date or "")[8:10]
    seg = [x for x in (py, str(color or "").strip(), d) if x]
    return "-".join(seg)[:30]


def inbound_doc(danhao):
    c = conn()
    try:
        head = c.execute("select * from 入库单 where 单据号=? limit 1", (danhao,)).fetchone()
        rows = [dict(r) for r in c.execute(
            "select ID,产品名称,颜色,单位,批次号,数量,单价,金额 from 入库登记 "
            "where 单据号=? order by ID", (danhao,))]
        return {"head": dict(head) if head else None, "rows": rows}
    finally:
        c.close()


def _neg_stock(c):
    """取一条负结存，用于拒绝把库存改负的操作。"""
    return c.execute("select 批次号,产品名称,颜色,结存数量 from 库存明细 "
                     "where 结存数量 < -0.000001 limit 1").fetchone()


def save_inbound(data):
    """保存入库单：一张单里可以有多条 产品/颜色/批次，按单据号整体覆盖。"""
    items = data.get("items") or []
    if not items:
        raise ValueError("请至少添加一条入库明细")
    date = norm_day(data.get("日期"))
    supplier = txt(data.get("供应商"))
    operator = txt(data.get("经手人"))
    note = txt(data.get("备注"))
    danhao = txt(data.get("单据号"))

    c = conn()
    try:
        c.execute("BEGIN")
        st = settings_of(c)
        default_unit = st.get("default_unit") or "匹"
        clean = []
        for it in items:
            name = txt(it.get("产品名称"))
            if not name:
                raise ValueError("有一条明细没有选择产品")
            if not c.execute("select 1 from 产品信息 where 产品名称=?", (name,)).fetchone():
                raise ValueError("产品「%s」不在产品档案中，请先到「产品档案」新增" % name)
            qty = float(it.get("数量") or 0)
            price = float(it.get("单价") or 0)
            amount = float(it.get("金额") or 0)
            # 只填了总价和单价时也能反算数量（前端一般会先算好，这里做兜底）
            if qty <= 0 and amount > 0 and price > 0:
                qty = round(amount / price, 3)
            if qty <= 0:
                raise ValueError("「%s」的入库数量必须大于 0" % name)
            # 前端允许「先填总价再反算单价」：有金额时以总价为准，单价倒推保留 6 位，
            # 金额原样落库，保证批次加权成本不会因四舍五入漂移。
            if amount > 0:
                price = round(amount / qty, 6)
                amt = round(amount, 2)
            else:
                amt = round(qty * price, 2)
            color = txt(it.get("颜色"))
            unit = txt(it.get("单位")) or default_unit
            batch = txt(it.get("批次号")) or auto_batch(name, color, date)
            clean.append((batch, name, color, unit, qty, price, amt))

        is_edit = bool(danhao) and c.execute(
            "select 1 from 入库单 where 单据号=?", (danhao,)).fetchone() is not None
        if danhao and not is_edit:
            raise ValueError("入库单「%s」不存在，无法保存；请关闭窗口重新新增" % danhao)
        if not danhao:
            danhao = next_code(c, "入库单", "RK", width=3)

        if is_edit:
            c.execute("delete from 入库登记 where 单据号=?", (danhao,))
            c.execute("update 入库单 set 日期=?,供应商=?,经手人=?,备注=? where 单据号=?",
                      (date, supplier, operator, note, danhao))
        else:
            seq = c.execute("select ifnull(max(序号),0)+1 from 入库单").fetchone()[0]
            c.execute("""insert into 入库单
                (单据号,日期,供应商,经手人,备注,品种数,批次数,合计数量,合计金额,操作者,序号)
                values(?,?,?,?,?,0,0,0,0,?,?)""",
                (danhao, date, supplier, operator, note, operator, seq))

        for batch, name, color, unit, qty, price, amt in clean:
            c.execute("""insert into 入库登记
                (单据号,日期,批次号,产品名称,颜色,单位,数量,单价,金额,供应商,经手人,备注)
                values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (danhao, date, batch, name, color, unit, qty, price, amt,
                 supplier, operator, note))

        neg = _neg_stock(c)
        if neg:
            raise ValueError("「%s / %s」批次结存会变成 %g：已出库数量超过入库数量，请先处理出库记录"
                             % (neg[1], neg[0], neg[3]))

        s = c.execute("select count(distinct 产品名称), count(distinct 批次号), "
                      "ifnull(sum(数量),0), ifnull(sum(金额),0) from 入库登记 where 单据号=?",
                      (danhao,)).fetchone()
        c.execute("update 入库单 set 品种数=?,批次数=?,合计数量=?,合计金额=? where 单据号=?",
                  (s[0], s[1], float(s[2]), float(s[3]), danhao))
        c.commit()
        return {"success": True, "单据号": danhao, "条数": len(clean),
                "合计数量": float(s[2]), "合计金额": round(float(s[3]), 2)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def write_row(node, data, row_id=None):
    table = base_table(node)
    if not table or NODES[node][2]:
        raise ValueError("该模块为只读视图")
    if node == 7 and row_id is None:
        raise ValueError("销售单请通过「开单收银」创建，保证明细与库存一致")
    if node == 11:
        raise ValueError("入库单请在「入库」对话框里整单保存，一张单可以有多条明细")

    c = conn()
    try:
        valid = fields_of(c, table)
        payload = {k: v for k, v in data.items() if k in valid and k != "ID"}

        if node in (11, 12):
            if not payload.get("批次号"):
                raise ValueError("批次号不能为空")
            if payload.get("数量") in (None, ""):
                raise ValueError("数量不能为空")
            payload["数量"] = float(payload["数量"])
            payload["单价"] = float(payload.get("单价") or 0)
            payload["金额"] = round(payload["数量"] * payload["单价"], 2)
            if not payload.get("日期"):
                payload["日期"] = datetime.now().strftime("%Y-%m-%d")
            if node == 12:
                old = None
                if row_id:
                    old = c.execute("select * from 出库登记 where ID=?", (row_id,)).fetchone()
                    if old is not None and old["自动出库"]:
                        # 自动出库跟着销售明细走，单独改数量会让库存与销售单对不上
                        raise ValueError("这条是销售单「%s」自动生成的出库记录，不能直接修改；"
                                         "请到销售开单里改对应明细"
                                         % (old["销售单号"] or ""))
                    old = dict(old) if old else None
                r = check_stock(c, payload, old)
                if r:
                    payload["产品名称"] = r["产品名称"]
                    payload["颜色"] = r["颜色"]
                    payload["单位"] = r["单位"]
            else:
                if not payload.get("产品名称"):
                    raise ValueError("请选择产品")
                if not c.execute("select 1 from 产品信息 where 产品名称=?",
                                 (payload["产品名称"],)).fetchone():
                    raise ValueError("产品「%s」不在产品档案中，请先到「产品档案」新增"
                                     % payload["产品名称"])
                if payload.get("数量") <= 0:
                    raise ValueError("入库数量必须大于 0")
            if row_id is None and not payload.get("单据号"):
                payload["单据号"] = next_code(c, table, "RK" if node == 11 else "CK")

        # 档案类：名称就是业务主键（库存、单据、报表全按名称关联），必须唯一；
        # 「散客」是系统保留名，不能建成客户档案，否则它的账会被应收口径排除。
        name_key = {"产品信息": "产品名称", "客户信息": "客户名称", "单位信息": "单位名称"}
        if table in name_key and name_key[table] in payload:
            key = name_key[table]
            new_name = txt(payload[key])
            if not new_name:
                raise ValueError("%s不能为空" % key)
            if table == "客户信息" and new_name == GUEST:
                raise ValueError("「散客」是系统保留名，不能作为客户档案名称")
            dup = c.execute(
                "select 1 from %s where %s=? and ID<>?" % (quote(table), quote(key)),
                (new_name, row_id or 0)).fetchone()
            if dup:
                raise ValueError("「%s」已存在，不能重名；两个同名档案会让库存/欠款被重复统计"
                                 % new_name)
            payload[key] = new_name

        if node == 7 and row_id is not None:
            allowed = {"客户名称", "日期", "经手人", "备注", "联系人", "电话"}
            payload = {k: v for k, v in payload.items() if k in allowed}
            bm = c.execute("select 结算方式 from 销售单 where ID=?", (row_id,)).fetchone()
            if bm and (bm[0] or "") in ("收款", "冲销"):
                raise ValueError("红字冲销单 / 收款单不能修改表头")
            # 改成手输的客户名时补客户档案，避免出现「没有档案的欠款客户」
            if payload.get("客户名称"):
                payload["客户名称"] = txt(payload["客户名称"])
                if payload["客户名称"] == GUEST:
                    # 改挂散客前先确认这张单已经收清，否则欠款会跟着散客一起消失
                    h = c.execute("select ifnull(本次单款,0) as amt, ifnull(本次来款,0) as paid "
                                  "from 销售单 where ID=?", (row_id,)).fetchone()
                    if h and float(h["paid"] or 0) < float(h["amt"] or 0) - 0.005:
                        raise ValueError("这张单还有未收金额，不能改挂到「散客」；"
                                         "散客不参与应收，欠款会查不到")
                ensure_customer(c, payload["客户名称"], payload.get("联系人"),
                                payload.get("电话"))
            else:
                payload.pop("客户名称", None)
            if "日期" in payload:
                payload["日期"] = norm_day(payload["日期"])

        cols = list(payload.keys())
        if not cols:
            raise ValueError("没有可保存的字段")

        old_cus = None
        if node == 7 and row_id is not None:
            r = c.execute("select 客户名称 from 销售单 where ID=?", (row_id,)).fetchone()
            old_cus = r[0] if r else None

        if row_id is None:
            c.execute("insert into %s (%s) values (%s)" % (
                quote(table), ",".join(quote(x) for x in cols),
                ",".join("?" for _ in cols)), [payload[x] for x in cols])
        else:
            old_name = None
            if table == "产品信息" and "产品名称" in payload:
                r = c.execute("select 产品名称 from 产品信息 where ID=?", (row_id,)).fetchone()
                old_name = r[0] if r else None
            old_cus_name = None
            if table == "客户信息":
                r = c.execute("select 客户名称 from 客户信息 where ID=?", (row_id,)).fetchone()
                old_cus_name = r[0] if r else None
            old_unit_name = None
            if table == "单位信息":
                r = c.execute("select 单位名称 from 单位信息 where ID=?", (row_id,)).fetchone()
                old_unit_name = r[0] if r else None
            c.execute("update %s set %s where ID=?" % (
                quote(table), ",".join("%s=?" % quote(x) for x in cols)),
                [payload[x] for x in cols] + [row_id])
            if old_name is not None and old_name != payload["产品名称"]:
                sync_product_name(c, old_name, payload["产品名称"])
            if old_cus_name and payload.get("客户名称") and old_cus_name != payload["客户名称"]:
                sync_customer_name(c, old_cus_name, payload["客户名称"])
            if old_unit_name and payload.get("单位名称") and old_unit_name != payload["单位名称"]:
                sync_supplier_name(c, old_unit_name, payload["单位名称"])

        if node == 7:
            dh_row = c.execute("select 客户名称,单据号,日期,ifnull(经手人,'') as 经手人 "
                               "from 销售单 where ID=?", (row_id,)).fetchone()
            if dh_row:
                recalc_customer_from(c, dh_row[0], dh_row[2], row_id)
                # 换了客户：原客户的整条欠款链都要重算
                if old_cus and old_cus != dh_row[0]:
                    recalc_customer_from(c, old_cus)
                # 自动出库是销售明细的影子记录，抬头改了就跟着改，否则出库流水会对不上
                c.execute("update 出库登记 set 日期=?, 客户名称=?, 经手人=? "
                          "where 销售单号=? and ifnull(自动出库,0)=1",
                          (dh_row[2], dh_row[0], dh_row[3], dh_row[1]))

        if node == 5 and row_id is not None:
            # 期初欠款 / 客户改名都会改变整条欠款链：逐单重算上期与累计欠款
            r = c.execute("select 客户名称 from 客户信息 where ID=?", (row_id,)).fetchone()
            if r:
                recalc_customer_from(c, r[0])
        c.commit()
        return {"success": True}
    finally:
        c.close()


def delete_row(node, row_id):
    table = base_table(node)
    if not table or NODES[node][2]:
        raise ValueError("该模块为只读视图")
    c = conn()
    try:
        c.execute("BEGIN")
        if node == 4:
            name = c.execute("select 产品名称 from 产品信息 where ID=?", (row_id,)).fetchone()
            if name:
                name = name[0]
                used = c.execute("select ifnull(sum(结存数量),0) from 库存明细 where 产品名称=?",
                                 (name,)).fetchone()[0]
                if used:
                    raise ValueError("「%s」还有库存 %g，不能删除" % (name, used))
                refs = sum(c.execute("select count(*) from %s where 产品名称=?" % quote(t),
                                     (name,)).fetchone()[0]
                           for t in ("入库登记", "出库登记", "销售明细"))
                if refs:
                    raise ValueError("「%s」已被 %d 条单据引用，不能删除" % (name, refs))
        elif node == 5:
            cus = c.execute("select 客户名称,ifnull(期初欠款,0) as 期初欠款 "
                            "from 客户信息 where ID=?", (row_id,)).fetchone()
            if cus:
                n = c.execute("select count(*) from 销售单 where 客户名称=?",
                              (cus["客户名称"],)).fetchone()[0]
                if n:
                    raise ValueError("「%s」有 %d 张销售单，不能删除" % (cus["客户名称"], n))
                # 没有单据但有期初欠款：删档案等于把这笔应收直接抹掉
                if abs(float(cus["期初欠款"] or 0)) > 0.005:
                    raise ValueError("「%s」还有期初欠款 %s，删除会让这笔应收消失；"
                                     "请先把期初欠款改为 0 再删" %
                                     (cus["客户名称"], fmt_money(cus["期初欠款"])))
        elif node == 6:
            name = c.execute("select 单位名称 from 单位信息 where ID=?", (row_id,)).fetchone()
            if name:
                n = c.execute("select count(*) from 入库登记 where 供应商=?", (name[0],)).fetchone()[0]
                if n:
                    raise ValueError("「%s」有 %d 张入库单，不能删除" % (name[0], n))
        elif node == 11:
            rec = c.execute("select 单据号 from 入库单 where ID=?", (row_id,)).fetchone()
            if rec:
                dh = rec[0]
                c.execute("delete from 入库登记 where 单据号=?", (dh,))
                neg = _neg_stock(c)
                if neg:
                    c.rollback()
                    raise ValueError("「%s / %s」批次已经出库，删除这张入库单会让结存变负，"
                                     "请先处理出库记录" % (neg[1], neg[0]))
                c.execute("delete from 入库单 where ID=?", (row_id,))
                c.commit()
                return {"success": True}
        elif node == 7:
            rec = c.execute("select ID,单据号,客户名称,日期,结算方式 from 销售单 where ID=?",
                            (row_id,)).fetchone()
            if rec:
                method = rec["结算方式"] or ""
                if method in ("收款", "冲销"):
                    raise ValueError("收款单 / 红字冲销单不能删除；"
                                     "收款请到「客户账款」用「冲销」撤销，红字单本身就是冲销凭证")
                # 销售单一律不做物理删除：红冲才能同时回退库存、应收并留下审计痕迹
                raise ValueError("销售单不能删除，请用「冲销」生成红字单；"
                                 "原单与明细都会保留，库存和应收会自动回退")
        elif node == 12:
            rec = c.execute("select 自动出库,销售单号 from 出库登记 where ID=?",
                            (row_id,)).fetchone()
            if rec and rec["自动出库"]:
                # 自动出库是销售明细的影子记录，删了库存会凭空多出来
                raise ValueError("这条是销售单「%s」自动生成的出库记录，不能单独删除；"
                                 "要退货请在销售开单里对明细做红字冲销"
                                 % (rec["销售单号"] or ""))

        c.execute("delete from %s where ID=?" % quote(table), (row_id,))
        c.commit()
        return {"success": True}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def sync_product_name(c, old_name, new_name):
    """产品改名后同步各表的产品名快照，不触发库存数量重算。"""
    triggers = {}
    for name, sql in c.execute(
            "select name,sql from sqlite_master where type='trigger' and "
            "(name like '库存_%' or name like '销售出库_%')").fetchall():
        triggers[name] = sql
    for name in triggers:
        c.execute("drop trigger if exists " + quote(name))
    for t in ("库存明细", "入库登记", "出库登记", "销售明细"):
        c.execute("update %s set 产品名称=? where 产品名称=?" % quote(t),
                  (new_name, old_name))
    for sql in triggers.values():
        c.execute(sql)


def sync_customer_name(c, old_name, new_name):
    """客户改名后同步历史单据上的客户名。

    不做这一步的话：客户档案叫新名、销售单还是旧名，客户账款按旧名分组，
    同一个客户会裂成两行（旧名有单据、新名 0 单）。
    """
    if not old_name or not new_name or old_name == new_name:
        return
    for t in ("销售单", "出库登记"):
        c.execute("update %s set 客户名称=? where 客户名称=?" % quote(t),
                  (new_name, old_name))


def sync_supplier_name(c, old_name, new_name):
    """供应商改名后同步入库单与入库明细上的供应商快照。

    供应商是按名称关联的，只改档案不改单据，进货报表按供应商汇总时
    同一个供应商会裂成「旧名」和「新名」两行。
    """
    if not old_name or not new_name or old_name == new_name:
        return
    for t in ("入库单", "入库登记"):
        c.execute("update %s set 供应商=? where 供应商=?" % quote(t),
                  (new_name, old_name))


# ---------------------------------------------------------------- 系统

def system_info():
    c = conn()
    try:
        # SysOptions / Users 是原 CS 系统带的表，全新空库可能没有：缺了就按空值展示，
        # 不要让「系统信息」整页 500
        try:
            s = c.execute("select SysName,Net,NoDesign,CurUser from SysOptions").fetchone()
        except sqlite3.OperationalError:
            s = None
        counts = {
            "产品": c.execute("select count(*) from 产品信息").fetchone()[0],
            "客户": c.execute("select count(*) from 客户信息").fetchone()[0],
            "销售单": c.execute("select count(*) from 销售单").fetchone()[0],
            "入库单": c.execute("select count(*) from 入库单").fetchone()[0],
            "出库": c.execute("select count(*) from 出库登记").fetchone()[0],
            "库存批次": c.execute("select count(*) from 库存明细").fetchone()[0],
        }
        try:
            users = [u[0] for u in c.execute("select UserName from Users").fetchall()]
        except sqlite3.OperationalError:
            users = []
        try:
            acc_n = c.execute("select count(*) from 账户").fetchone()[0]
        except sqlite3.OperationalError:
            acc_n = 0
        return {
            "运行模式": "本地单机版（SQLite）",
            "数据库文件": os.path.basename(DB),
            "数据库大小": "%.1f MB" % (os.path.getsize(DB) / 1048576.0),
            "网络配置": (s[1] if s else "") or "未启用",
            "设计器": "已开启" if (s and s[2] == 0) else "关闭",
            "登录账户": "%d 个" % acc_n,
            "原系统操作员": "、".join(users) or "（无）",
            "数据统计": counts,
            "设置": settings_of(c),
        }
    finally:
        c.close()


def save_settings(data):
    c = conn()
    try:
        allowed = {"sys_name", "low_stock", "default_unit", "default_operator", "company"}
        for k, v in data.items():
            if k in allowed:
                c.execute("insert or replace into web_settings(key,value) values(?,?)",
                          (k, str(v)))
        c.commit()
        return {"success": True}
    finally:
        c.close()


def backup_db():
    """用 SQLite 在线备份接口复制，而不是直接 copy 文件。

    直接 copy 时如果正好有写事务在跑，备份出来可能是半个事务（文件损坏）；
    Connection.backup() 会拿一致性快照，备份期间也能继续开单。
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = "Tfms_%s.dbl" % stamp
    dst = os.path.join(BACKUP_DIR, name)
    n = 2
    while os.path.exists(dst):          # 同一秒内点两次备份也不要互相覆盖
        name = "Tfms_%s_%d.dbl" % (stamp, n)
        dst = os.path.join(BACKUP_DIR, name)
        n += 1
    src = conn()
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return {"success": True, "file": name, "path": os.path.join("backups", name)}


# ---------------------------------------------------------------- 运行时（供托盘程序控制）

SERVER = None


def runtime_path():
    return os.path.join(RUNTIME, "server.json")


def _read_runtime():
    try:
        with open(runtime_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_runtime(info):
    try:
        os.makedirs(RUNTIME, exist_ok=True)
        with open(runtime_path(), "w", encoding="utf-8") as f:
            json.dump(info, f)
    except OSError:
        pass


def _clear_runtime():
    try:
        os.remove(runtime_path())
    except OSError:
        pass


def _stop_later():
    """让响应先发出去，再停服务。"""
    time.sleep(0.4)
    if SERVER is not None:
        threading.Thread(target=SERVER.shutdown, daemon=True).start()


# ---------------------------------------------------------------- 账户与登录

ROLE_NAME = {"admin": "管理员", "staff": "普通用户"}


def hash_pwd(pwd, salt=None):
    """PBKDF2-HMAC-SHA256，120000 轮；存成 pbkdf2$轮数$盐$哈希，便于日后升级强度。"""
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt.encode("utf-8"), 120000)
    return "pbkdf2$120000$%s$%s" % (salt, dk.hex())


def verify_pwd(pwd, stored):
    try:
        algo, rounds, salt, hexdig = (stored or "").split("$")
        if algo != "pbkdf2" or not salt or not hexdig:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"),
                                 salt.encode("utf-8"), int(rounds))
        return hmac.compare_digest(dk.hex(), hexdig)
    except (ValueError, TypeError):
        return False


def ensure_accounts(c):
    """建账户表与会话表；空表时种一个初始管理员 admin / 123456。"""
    c.execute("""create table if not exists 账户 (
        ID integer primary key autoincrement,
        用户名 text not null unique,
        密码 text not null,
        显示名 text,
        角色 text default 'staff',
        状态 text default '启用',
        创建时间 text,
        最后登录 text,
        登录次数 integer default 0)""")
    # 会话落库：服务重启后「记住我」仍然有效，不必重新登录
    c.execute("""create table if not exists 会话 (
        token text primary key,
        账户ID integer not null,
        过期 real not null,
        创建时间 text)""")
    if not c.execute("select 1 from 账户 limit 1").fetchone():
        c.execute("""insert into 账户 (用户名,密码,显示名,角色,状态,创建时间)
                     values (?,?,?,?,?,?)""",
                  ("admin", hash_pwd("123456"), "管理员", "admin", "启用",
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S")))


def account_public(row):
    """返回给前端的账户视图，绝不带密码哈希。"""
    return {"ID": row["ID"], "用户名": row["用户名"],
            "显示名": row["显示名"] or row["用户名"],
            "角色": row["角色"], "角色名": ROLE_NAME.get(row["角色"], row["角色"]),
            "状态": row["状态"] or "启用",
            "创建时间": row["创建时间"] or "",
            "最后登录": row["最后登录"] or "—",
            "登录次数": row["登录次数"] or 0,
            "初始密码": verify_pwd("123456", row["密码"])}


def cookie_token(handler):
    raw = handler.headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE_NAME:
            return unquote(v)
    return ""


def auth_user(handler):
    """取当前登录用户；先看内存，再回落数据库（服务重启后仍有效）。"""
    tok = cookie_token(handler)
    if not tok:
        return None
    s = SESSIONS.get(tok)
    if s and s["exp"] >= time.time():
        return {"token": tok, "ID": s["ID"], "用户名": s["用户名"],
                "显示名": s["显示名"], "角色": s["角色"]}
    if s:
        SESSIONS.pop(tok, None)
    c = conn()
    try:
        row = c.execute("""select s.账户ID, s.过期, a.用户名, a.显示名, a.角色, a.状态
                           from 会话 s join 账户 a on a.ID = s.账户ID
                           where s.token=?""", (tok,)).fetchone()
        if not row:
            return None
        if (row["过期"] or 0) < time.time() or (row["状态"] or "启用") != "启用":
            c.execute("delete from 会话 where token=?", (tok,))
            c.commit()
            return None
        s = {"ID": row["账户ID"], "用户名": row["用户名"],
             "显示名": row["显示名"] or row["用户名"], "角色": row["角色"],
             "exp": row["过期"]}
        SESSIONS[tok] = s
        return {"token": tok, "ID": s["ID"], "用户名": s["用户名"],
                "显示名": s["显示名"], "角色": s["角色"]}
    finally:
        c.close()


def login_blocked(ip, user):
    now = time.time()
    arr = [t for t in LOGIN_FAILS.get((ip, user), []) if now - t < LOGIN_WINDOW]
    LOGIN_FAILS[(ip, user)] = arr
    return len(arr) >= LOGIN_MAX_FAIL


def drop_session(token):
    SESSIONS.pop(token, None)
    c = conn()
    try:
        c.execute("delete from 会话 where token=?", (token,))
        c.commit()
    except sqlite3.Error:
        pass
    finally:
        c.close()


def drop_sessions_of(account_id, except_token=None):
    for t in [k for k, v in SESSIONS.items() if v["ID"] == account_id and k != except_token]:
        SESSIONS.pop(t, None)
    c = conn()
    try:
        if except_token:
            c.execute("delete from 会话 where 账户ID=? and token<>?", (account_id, except_token))
        else:
            c.execute("delete from 会话 where 账户ID=?", (account_id,))
        c.commit()
    except sqlite3.Error:
        pass
    finally:
        c.close()


def do_login(data, ip):
    user = txt(data.get("username")).strip()
    pwd = str(data.get("password") or "")
    if not user or not pwd:
        raise ValueError("请输入用户名和密码")
    if login_blocked(ip, user):
        raise ValueError("密码错误次数过多，请 5 分钟后再试")
    c = conn()
    try:
        row = c.execute("select * from 账户 where 用户名=?", (user,)).fetchone()
        if not row or not verify_pwd(pwd, row["密码"]):
            LOGIN_FAILS.setdefault((ip, user), []).append(time.time())
            left = LOGIN_MAX_FAIL - len(LOGIN_FAILS[(ip, user)])
            raise ValueError("用户名或密码不正确" + ("，还可以试 %d 次" % left if left > 0 else ""))
        if (row["状态"] or "启用") != "启用":
            raise ValueError("该账户已被停用，请联系管理员")
        LOGIN_FAILS.pop((ip, user), None)
        tok = secrets.token_urlsafe(32)
        keep = bool(data.get("remember"))
        life = SESSION_DAYS * 86400 if keep else 12 * 3600
        SESSIONS[tok] = {"ID": row["ID"], "用户名": row["用户名"],
                         "显示名": row["显示名"] or row["用户名"],
                         "角色": row["角色"], "exp": time.time() + life,
                         "keep": keep}
        c.execute("update 账户 set 最后登录=?, 登录次数=ifnull(登录次数,0)+1 where ID=?",
                  (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row["ID"]))
        now = time.time()
        c.execute("delete from 会话 where 过期 < ?", (now,))
        c.execute("""insert or replace into 会话 (token,账户ID,过期,创建时间)
                     values (?,?,?,?)""",
                  (tok, row["ID"], now + life,
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
        return {"success": True, "token": tok, "keep": keep,
                "user": account_public(row)}
    finally:
        c.close()


def change_password(me, data):
    old = str(data.get("old") or "")
    new = str(data.get("new") or "")
    if len(new) < 6:
        raise ValueError("新密码至少 6 位")
    if new == old:
        raise ValueError("新密码不能和原密码相同")
    c = conn()
    try:
        row = c.execute("select * from 账户 where ID=?", (me["ID"],)).fetchone()
        if not row:
            raise ValueError("账户不存在")
        if not verify_pwd(old, row["密码"]):
            raise ValueError("原密码不正确")
        c.execute("update 账户 set 密码=? where ID=?", (hash_pwd(new), me["ID"]))
        c.commit()
        # 改密后清掉本人其它会话，只保留当前这条
        drop_sessions_of(me["ID"], me["token"])
        return {"success": True}
    finally:
        c.close()


def list_accounts():
    c = conn()
    try:
        rows = c.execute("select * from 账户 order by ID").fetchall()
        return [account_public(r) for r in rows]
    finally:
        c.close()


def _check_login_name(name):
    if not (2 <= len(name) <= 20):
        raise ValueError("用户名需 2-20 个字符")
    if re.search(r"[\s'\"\\/]", name):
        raise ValueError("用户名不能包含空格或引号斜杠")


def create_account(data):
    name = txt(data.get("username") or data.get("用户名")).strip()
    pwd = str(data.get("password") or "")
    display = txt(data.get("display") or data.get("显示名")).strip()
    role_raw = data.get("role") or data.get("角色")
    _check_login_name(name)
    if len(pwd) < 6:
        raise ValueError("密码至少 6 位")
    role = "admin" if role_raw == "admin" else "staff"
    c = conn()
    try:
        if c.execute("select 1 from 账户 where 用户名=?", (name,)).fetchone():
            raise ValueError("用户名「%s」已存在" % name)
        c.execute("""insert into 账户 (用户名,密码,显示名,角色,状态,创建时间)
                     values (?,?,?,?,'启用',?)""",
                  (name, hash_pwd(pwd), display or name, role,
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
        return {"success": True, "ID": c.execute("select last_insert_rowid()").fetchone()[0]}
    finally:
        c.close()


def update_account(aid, data, me):
    c = conn()
    try:
        row = c.execute("select * from 账户 where ID=?", (aid,)).fetchone()
        if not row:
            raise ValueError("账户不存在")
        sets, vals = [], []
        if "显示名" in data:
            sets.append("显示名=?")
            vals.append(txt(data.get("显示名")).strip() or row["用户名"])
        if "角色" in data:
            role = "admin" if data.get("角色") == "admin" else "staff"
            if row["角色"] == "admin" and role != "admin":
                n = c.execute("select count(*) from 账户 where 角色='admin' and 状态='启用'").fetchone()[0]
                if n <= 1:
                    raise ValueError("至少要保留一个启用状态的管理员")
                if aid == me["ID"]:
                    raise ValueError("不能取消自己的管理员权限")
            sets.append("角色=?")
            vals.append(role)
        if "状态" in data:
            st = "停用" if str(data.get("状态")) == "停用" else "启用"
            if st == "停用":
                if aid == me["ID"]:
                    raise ValueError("不能停用当前登录的账户")
                n = c.execute("select count(*) from 账户 where 角色='admin' and 状态='启用'").fetchone()[0]
                if row["角色"] == "admin" and n <= 1:
                    raise ValueError("至少要保留一个启用状态的管理员")
            sets.append("状态=?")
            vals.append(st)
        pwd = str(data.get("password") or "")
        if pwd:
            if len(pwd) < 6:
                raise ValueError("密码至少 6 位")
            sets.append("密码=?")
            vals.append(hash_pwd(pwd))
        if not sets:
            raise ValueError("没有需要修改的内容")
        vals.append(aid)
        c.execute("update 账户 set %s where ID=?" % ", ".join(sets), vals)
        c.commit()
        if pwd or data.get("状态") == "停用":
            drop_sessions_of(aid)
        return {"success": True}
    finally:
        c.close()


def delete_account(aid, me):
    if aid == me["ID"]:
        raise ValueError("不能删除当前登录的账户")
    c = conn()
    try:
        row = c.execute("select * from 账户 where ID=?", (aid,)).fetchone()
        if not row:
            raise ValueError("账户不存在")
        if row["角色"] == "admin":
            # 不能只看「还有几个管理员」：剩下的管理员可能是停用状态，
            # 删掉唯一启用的那个就没人能登录管理了。
            left = c.execute("select count(*) from 账户 where 角色='admin' and 状态='启用' "
                             "and ID<>?", (aid,)).fetchone()[0]
            if left <= 0:
                raise ValueError("至少要保留一个启用状态的管理员账户")
        c.execute("delete from 账户 where ID=?", (aid,))
        c.commit()
        drop_sessions_of(aid)
        return {"success": True}
    finally:
        c.close()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_file(self, path, mime):
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def client_ip(self):
        return self.client_address[0] if self.client_address else "-"

    def need_auth(self):
        """未登录时回 401，并带 code=AUTH 让前端跳登录页。"""
        me = auth_user(self)
        if not me:
            self.send_json({"error": "登录已失效，请重新登录", "code": "AUTH"}, 401)
        return me

    def need_admin(self):
        me = auth_user(self)
        if not me:
            self.send_json({"error": "登录已失效，请重新登录", "code": "AUTH"}, 401)
            return None
        if me["角色"] != "admin":
            self.send_json({"error": "只有管理员可以管理账户", "code": "FORBIDDEN"}, 403)
            return None
        return me

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET,POST,PUT,DELETE,OPTIONS")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        try:
            # ---- 静态资源与登录页：未登录也能拿
            if path in ("/", "/index.html"):
                if not auth_user(self):
                    return self.redirect("/login.html")
                return self.send_file(os.path.join(WEB, "index.html"),
                                      "text/html; charset=utf-8")
            if path == "/login.html":
                if auth_user(self):
                    return self.redirect("/")
                return self.send_file(os.path.join(WEB, "login.html"),
                                      "text/html; charset=utf-8")
            if path == "/app.js":
                return self.send_file(os.path.join(WEB, "app.js"),
                                      "application/javascript; charset=utf-8")
            if path == "/style.css":
                return self.send_file(os.path.join(WEB, "style.css"),
                                      "text/css; charset=utf-8")
            if path == "/favicon.ico":
                ico = os.path.join(BASE, "assets", "tfms.ico")
                if os.path.exists(ico):
                    return self.send_file(ico, "image/x-icon")
                return self.send_json({"error": "Not Found"}, 404)

            # ---- 以下全部需要登录
            me = self.need_auth()
            if not me:
                return None
            if path == "/api/me":
                return self.send_json({"user": me})
            if path == "/api/accounts":
                if me["角色"] != "admin":
                    return self.send_json({"error": "只有管理员可以管理账户"}, 403)
                return self.send_json({"rows": list_accounts()})
            if path == "/api/menu":
                def item(nid, name, icon, kind, ro=None):
                    if ro is None:
                        ro = NODES[nid][2] if nid in NODES else False
                    return {"id": nid, "name": name, "icon": icon, "kind": kind,
                            "py": pinyin_of(name), "readonly": ro}
                menu = [
                    {"id": "g0", "name": "概览", "children": [
                        item(901, "今日概览", "home", "dashboard", False)]},
                    {"id": "g1", "name": "销售", "children": [
                        item(7, "销售开单", "cart", "sales"),
                        item(8, "客户账款", "wallet", "debt", False)]},
                    {"id": "g15", "name": "报表中心", "children": [
                        item(910, "经营报表", "chart", "report", False),
                        item(920, "欠款报表", "wallet", "debtrep", False),
                        item(921, "销量报表", "chart", "salesrep", False),
                        item(922, "进货报表", "in", "buyrep", False),
                        item(923, "收发存账", "box", "ledgerrep", False),
                        item(924, "明细查询", "list", "detailrep", False),
                        item(925, "报表打印", "print", "printrep", False)]},
                    {"id": "g2", "name": "库存", "children": [
                        item(13, "库存总览", "box", "stock"),
                        item(11, "入库登记", "in", "list"),
                        item(12, "出库登记", "out", "list")]},
                    {"id": "g3", "name": "资料", "children": [
                        item(4, "产品档案", "tag", "list"),
                        item(5, "客户档案", "user", "list"),
                        item(6, "往来单位", "shop", "list")]},
                    {"id": "g4", "name": "系统", "children": [
                        item(900, "参数设置", "gear", "settings", False)]},
                ]
                return self.send_json({"title": "布料销售管理", "menu": menu})
            m = re.match(r"^/api/meta/(\d+)$", path)
            if m:
                return self.send_json(meta_of(int(m.group(1))))
            m = re.match(r"^/api/data/(\d+)$", path)
            if m:
                return self.send_json(fetch_rows(int(m.group(1)), q))
            m = re.match(r"^/api/details/(.+)$", path)
            if m:
                return self.send_json(fetch_details(unquote(m.group(1))))
            if path == "/api/batches":
                return self.send_json(fetch_batches(q.get("product", [""])[0]))
            if path == "/api/options":
                return self.send_json(lookup_options())
            m = re.match(r"^/api/stats/(\d+)$", path)
            if m:
                return self.send_json({"cards": stats_of(int(m.group(1))) or []})
            if path == "/api/dashboard":
                return self.send_json(dashboard())
            if path == "/api/report":
                return self.send_json(report_of(
                    q.get("start", [""])[0], q.get("end", [""])[0],
                    q.get("gran", [""])[0]))
            # ---- 报表中心：六类专题报表 + 整本 Excel 导出
            rp = {k: v[0] for k, v in q.items()}
            if path == "/api/reports/debt":
                c = conn()
                try:
                    return self.send_json(reports.debt_report(
                        c, SQL_DEBT, rp.get("keyword", ""),
                        rp.get("only_owed") in ("1", "true", "True")))
                finally:
                    c.close()
            if path == "/api/reports/sales":
                c = conn()
                try:
                    return self.send_json(reports.sales_report(
                        c, rp.get("start", ""), rp.get("end", ""), rp.get("group", "product")))
                finally:
                    c.close()
            if path == "/api/reports/purchase":
                c = conn()
                try:
                    return self.send_json(reports.purchase_report(
                        c, rp.get("start", ""), rp.get("end", ""), rp.get("group", "product")))
                finally:
                    c.close()
            if path == "/api/reports/stock-ledger":
                c = conn()
                try:
                    return self.send_json(reports.stock_ledger(
                        c, rp.get("month", ""), rp.get("keyword", ""), rp.get("batch", "")))
                finally:
                    c.close()
            if path == "/api/reports/detail":
                c = conn()
                try:
                    return self.send_json(reports.detail_report(
                        c, rp.get("start", ""), rp.get("end", ""), rp.get("customer", ""),
                        rp.get("product", ""), rp.get("color", ""), rp.get("batch", ""),
                        rp.get("staff", ""), rp.get("keyword", ""), rp.get("limit", "3000")))
                finally:
                    c.close()
            if path == "/api/reports/print":
                c = conn()
                try:
                    return self.send_json(reports.print_report(
                        c, rp.get("print_kind", rp.get("kind", "day")),
                        rp.get("print_day", rp.get("day", "")), settings_of(c)))
                finally:
                    c.close()
            if path == "/api/reports/export":
                c = conn()
                try:
                    biz = report_of(rp.get("start", ""), rp.get("end", ""), rp.get("gran", ""))
                    sheets = reports.export_sheets(c, SQL_DEBT, settings_of(c), biz, rp)
                    body = reports.build_xlsx(sheets)
                finally:
                    c.close()
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition",
                                 'attachment; filename="reports_%s.xlsx"'
                                 % datetime.now().strftime("%Y%m%d_%H%M%S"))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if path == "/api/stock-groups":
                return self.send_json(stock_groups(q.get("scope", ["live"])[0]))
            if path == "/api/debts":
                return self.send_json(debts(
                    q.get("keyword", [""])[0],
                    q.get("owed", ["0"])[0] in ("1", "true")))
            if path == "/api/ledger":
                return self.send_json(ledger(q.get("customer", [""])[0],
                                             q.get("start", [""])[0],
                                             q.get("end", [""])[0]))
            if path == "/api/inbound":
                return self.send_json(inbound_doc(q.get("danhao", [""])[0]))
            if path == "/api/customer-debt":
                return self.send_json(customer_debt(q.get("customer", [""])[0]))
            if path == "/api/system-info":
                return self.send_json(system_info())
            if path == "/api/backup":
                return self.send_json(backup_db())
            m = re.match(r"^/api/export/(\d+)$", path)
            if m:
                node = int(m.group(1))
                # 导出必须全量：cap=None 关掉 500 行上限，否则大表只导出前 500 行
                res = fetch_rows(node, dict(q, pageIndex=["1"], pageSize=["100000"]), cap=None)
                cols = GRID_COLS.get(node) or (list(res["rows"][0].keys()) if res["rows"] else [])
                out = io.StringIO()
                w = csv.writer(out)
                w.writerow(cols)
                for r in res["rows"]:
                    w.writerow([r.get(k, "") if r.get(k) is not None else "" for k in cols])
                body = ("\ufeff" + out.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition",
                                 "attachment; filename=tfms_%s.csv" % node)
                self.end_headers()
                return self.wfile.write(body)
            return self.send_json({"error": "Not Found"}, 404)
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        # ---- 登录 / 登出：不需要已有会话
        if u.path == "/api/login":
            try:
                res = do_login(self.body_json(), self.client_ip())
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            except Exception as e:
                return self.send_json({"error": "登录失败：%s" % e}, 500)
            cookie = "%s=%s; Path=/; HttpOnly; SameSite=Lax" % (COOKIE_NAME, res["token"])
            if res["keep"]:
                cookie += "; Max-Age=%d" % (SESSION_DAYS * 86400)
            return self.send_json({"success": True, "user": res["user"]}, 200, cookie)
        if u.path == "/api/logout":
            tok = cookie_token(self)
            if tok:
                drop_session(tok)
            return self.send_json({"success": True}, 200,
                                  "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % COOKIE_NAME)
        if u.path == "/api/shutdown":
            key = self.headers.get("X-Tray-Key") or ""
            runtime = _read_runtime()
            if not runtime or not key or key != runtime.get("key"):
                return self.send_json({"error": "无权重启服务"}, 403)
            self.send_json({"success": True})
            threading.Thread(target=_stop_later, daemon=True).start()
            return None

        me = self.need_auth()
        if not me:
            return None

        if u.path == "/api/password":
            try:
                return self.send_json(change_password(me, self.body_json()))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/accounts":
            if me["角色"] != "admin":
                return self.send_json({"error": "只有管理员可以管理账户"}, 403)
            try:
                return self.send_json(create_account(self.body_json()))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/settings":
            try:
                return self.send_json(save_settings(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/checkout":
            try:
                return self.send_json(checkout(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/inbound":
            try:
                return self.send_json(save_inbound(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/receipt":
            try:
                return self.send_json(add_receipt(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/receipt-reverse":
            try:
                return self.send_json(reverse_receipt(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/sale-reverse":
            try:
                return self.send_json(reverse_sale(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/sale-settle":
            try:
                return self.send_json(update_settle(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/detail-reverse":
            try:
                return self.send_json(reverse_detail(int(self.body_json().get("ID") or 0)))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path == "/api/details":
            try:
                return self.send_json(write_detail(self.body_json()))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/api/data/(\d+)$", u.path)
        if not m:
            return self.send_json({"error": "Not Found"}, 404)
        try:
            return self.send_json(write_row(int(m.group(1)), self.body_json()))
        except Exception as e:
            return self.send_json({"error": str(e)}, 400)

    def do_PUT(self):
        u = urlparse(self.path)
        me = self.need_auth()
        if not me:
            return None
        m = re.match(r"^/api/accounts/(\d+)$", u.path)
        if m:
            if me["角色"] != "admin":
                return self.send_json({"error": "只有管理员可以管理账户"}, 403)
            try:
                return self.send_json(update_account(int(m.group(1)), self.body_json(), me))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/api/details/(\d+)$", u.path)
        if m:
            try:
                return self.send_json(write_detail(self.body_json(), int(m.group(1))))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/api/data/(\d+)/(\d+)$", u.path)
        if not m:
            return self.send_json({"error": "Not Found"}, 404)
        try:
            return self.send_json(write_row(int(m.group(1)),
                                            self.body_json(), int(m.group(2))))
        except Exception as e:
            return self.send_json({"error": str(e)}, 400)

    def do_DELETE(self):
        u = urlparse(self.path)
        me = self.need_auth()
        if not me:
            return None
        m = re.match(r"^/api/accounts/(\d+)$", u.path)
        if m:
            if me["角色"] != "admin":
                return self.send_json({"error": "只有管理员可以管理账户"}, 403)
            try:
                return self.send_json(delete_account(int(m.group(1)), me))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/api/details/(\d+)$", u.path)
        if m:
            try:
                return self.send_json(delete_detail(int(m.group(1))))
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/api/data/(\d+)/(\d+)$", u.path)
        if not m:
            return self.send_json({"error": "Not Found"}, 404)
        try:
            return self.send_json(delete_row(int(m.group(1)), int(m.group(2))))
        except Exception as e:
            return self.send_json({"error": str(e)}, 400)


def ensure_schema():
    c = conn()
    try:
        c.execute("""create table if not exists 入库单 (
            ID INTEGER PRIMARY KEY AUTOINCREMENT,
            单据号 NVARCHAR(20), 日期 DATE, 供应商 NVARCHAR(50), 经手人 NVARCHAR(20),
            备注 NVARCHAR(200), 品种数 INTEGER DEFAULT 0, 批次数 INTEGER DEFAULT 0,
            合计数量 float DEFAULT 0, 合计金额 float DEFAULT 0,
            操作者 NVARCHAR(20), 序号 INTEGER)""")
        c.execute("create unique index if not exists idx_入库单_单据号 on 入库单(单据号)")
        # 常用查询索引：单据号/客户/批次是账页与报表最频繁的过滤条件，
        # 数据量上来后没有索引会全表扫。全部 if not exists，老库自动补齐。
        for sql in (
            "create index if not exists idx_销售单_客户 on 销售单(客户名称, 日期)",
            "create index if not exists idx_销售单_日期 on 销售单(日期)",
            "create index if not exists idx_销售明细_单据 on 销售明细(单据号)",
            "create index if not exists idx_销售明细_批次 on 销售明细(批次号)",
            "create index if not exists idx_入库登记_批次 on 入库登记(批次号)",
            "create index if not exists idx_入库登记_单据 on 入库登记(单据号)",
            "create index if not exists idx_出库登记_批次 on 出库登记(批次号)",
            "create index if not exists idx_出库登记_单据 on 出库登记(单据号)",
        ):
            try:
                c.execute(sql)
            except sqlite3.OperationalError:
                pass
        # 单据号唯一：防止并发/重试时生成两张同号单。
        # 老库如果已有重复号，建索引会失败——跳过并记日志，不阻塞启动。
        try:
            c.execute("create unique index if not exists idx_销售单_单据号 on 销售单(单据号)")
        except sqlite3.IntegrityError:
            log("警告：销售单存在重复单据号，已跳过唯一索引；建议先跑 tools/audit_data.py")
        # 老库补字段：客户期初欠款（建账时转入的历史应收）
        try:
            cols = [r[1] for r in c.execute("pragma table_info(客户信息)")]
            if cols and "期初欠款" not in cols:
                c.execute("alter table 客户信息 add column 期初欠款 float default 0")
        except sqlite3.OperationalError:
            pass
        # 老库补字段：红字明细指向被冲销的原始明细行（审计链）
        try:
            cols = [r[1] for r in c.execute("pragma table_info(销售明细)")]
            if cols and "冲销源ID" not in cols:
                c.execute("alter table 销售明细 add column 冲销源ID integer")
        except sqlite3.OperationalError:
            pass
        ensure_accounts(c)
        c.commit()
    finally:
        c.close()


def port_in_use(port):
    import socket
    s = socket.socket()
    s.settimeout(0.6)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def log(msg):
    """pythonw 下没有控制台，print 会炸，这里兜住。"""
    try:
        print(msg)
        sys.stdout.flush()
    except Exception:
        pass


def main(open_browser=True):
    global SERVER
    ensure_schema()

    url = "http://127.0.0.1:%d/" % PORT
    if port_in_use(PORT):
        log("Tfms BS 已在运行：%s" % url)
        if open_browser:
            webbrowser.open(url)
        return 0

    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    SERVER = srv
    _write_runtime({"pid": os.getpid(), "port": PORT,
                    "key": secrets.token_hex(16),
                    "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    log("Tfms BS 已启动：%s" % url)
    log("数据文件：%s" % DB)
    if open_browser:
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _clear_runtime()
    return 0


if __name__ == "__main__":
    sys.exit(main(open_browser="--no-browser" not in sys.argv))
