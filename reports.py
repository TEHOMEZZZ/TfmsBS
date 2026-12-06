# -*- coding: utf-8 -*-
"""
布料销售管理 —— 报表聚合模块

所有函数都只做只读查询，接收一个 sqlite3 连接，返回可直接 JSON 序列化的 dict。
拆成独立模块是为了不让 server.py 继续膨胀；PyInstaller 会随 server.py 的 import 自动打进 exe。
不依赖任何第三方库，Excel 用标准库 zipfile + XML 直接生成。
"""
import datetime
import io
import math
import re
import zipfile

import sql_common


# ---------------------------------------------------------------- 小工具

def txt(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return str(v)


def num(v):
    try:
        x = float(v)
        return 0.0 if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return 0.0


def r2(v):
    return round(num(v), 2)


def parse_day(s, default=None):
    s = txt(s).strip()[:10]
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d")
    except Exception:
        return default


def month_bounds(month):
    """'2026-11' -> (start, next_month_start, 显示的月份列表)"""
    try:
        y, m = (int(x) for x in txt(month).split("-")[:2])
        d = datetime.date(y, m, 1)
    except Exception:
        d = datetime.date.today().replace(day=1)
    nxt = (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return d.isoformat(), nxt.isoformat(), d.strftime("%Y-%m")


def rate(profit, amount):
    return round(profit / amount * 100, 1) if abs(amount) > 0.005 else None


def pct(now, prev):
    now, prev = num(now), num(prev)
    if abs(prev) < 0.005:
        return None
    return round((now - prev) / abs(prev) * 100, 1)


COST_SQL = sql_common.COST_SQL
SALE_WHERE = sql_common.SALE_WHERE

EFFECTIVE_SALE = sql_common.EFFECTIVE_SALE


def _range(start, end):
    today = datetime.date.today()
    d1 = parse_day(end, datetime.datetime.combine(today, datetime.time())) .date()
    d0 = parse_day(start, d1.replace(day=1))
    d0 = d0.date() if isinstance(d0, datetime.datetime) else d0
    if d0 > d1:
        d0, d1 = d1, d0
    return d0.isoformat(), d1.isoformat()


# ---------------------------------------------------------------- 1. 欠款报表

def debt_report(c, sql_debt, keyword="", only_owed=False):
    """谁欠我多少钱 + 账龄分布。sql_debt 由 server.py 传入，口径与「客户账款」完全一致。"""
    kw = txt(keyword).strip().lower()
    rows = []
    for x in c.execute(sql_debt):
        d = dict(x)
        bal = r2(d.get("应收余额"))
        d["应收余额"] = bal
        d["累计销售"] = r2(d.get("累计销售"))
        d["累计收款"] = r2(d.get("累计收款"))
        d["期初欠款"] = r2(d.get("期初欠款"))
        d["现金销售"] = r2(d.get("现金销售"))
        last = txt(d.get("最后交易"))[:10]
        d["最后交易"] = last or "—"
        d["最后单号"] = txt(d.get("最后单号")) or "—"
        # 账龄：以最后一笔交易日期算，余额<=0 的归为「已结清」
        if bal <= 0.005:
            d["账龄"], d["账龄天数"] = "已结清", 0
        elif not last:
            d["账龄"], d["账龄天数"] = "90天以上", 9999
        else:
            dt = parse_day(last)
            days = max(0, (datetime.date.today() - dt.date()).days) if dt else 9999
            d["账龄天数"] = days
            d["账龄"] = ("30天内" if days <= 30 else "31-60天" if days <= 60
                         else "61-90天" if days <= 90 else "90天以上")
        if kw and kw not in txt(d.get("客户名称")).lower() and kw not in txt(d.get("联系人")).lower():
            continue
        if only_owed and bal <= 0.005:
            continue
        rows.append(d)
    rows.sort(key=lambda x: (-x["应收余额"], txt(x.get("客户名称"))))
    total = {
        "客户数": len(rows),
        "欠款客户": sum(1 for x in rows if x["应收余额"] > 0.005),
        "期初欠款": r2(sum(x["期初欠款"] for x in rows)),
        "累计销售": r2(sum(x["累计销售"] for x in rows)),
        "累计收款": r2(sum(x["累计收款"] for x in rows)),
        "应收余额": r2(sum(x["应收余额"] for x in rows)),
    }
    buckets = [("30天内", 30), ("31-60天", 60), ("61-90天", 90), ("90天以上", None)]
    aging = []
    for label, _ in buckets:
        part = [x for x in rows if x["账龄"] == label and x["应收余额"] > 0.005]
        aging.append({"label": label, "count": len(part),
                      "amount": r2(sum(x["应收余额"] for x in part))})
    return {"rows": rows, "total": total, "aging": aging}


# ---------------------------------------------------------------- 2. 销量报表

SALES_GROUPS = {
    "product": ("s.产品名称", "产品"),
    "color": ("ifnull(nullif(trim(s.颜色),''),'未分色')", "颜色"),
    "batch": ("ifnull(nullif(trim(s.批次号),''),'无批次')", "批次"),
    "customer": ("ifnull(nullif(trim(a.客户名称),''),'散客')", "客户"),
    "staff": ("ifnull(nullif(trim(a.经手人),''),'未指定')", "经手人"),
    "day": ("substr(a.日期,1,10)", "日期"),
    "month": ("substr(a.日期,1,7)", "月份"),
}


def sales_report(c, start="", end="", group="product"):
    """哪个品最好销：按产品/颜色/批次/客户/经手人/日期聚合销量与毛利。"""
    start, end = _range(start, end)
    expr, label = SALES_GROUPS.get(group, SALES_GROUPS["product"])
    sql = (
        "select " + expr + " as name, "
        " ifnull(sum(s.数量),0) qty, ifnull(sum(s.金额),0) amt, "
        " ifnull(sum(case when cb.成本 is not null then s.金额 - s.数量*cb.成本 else 0 end),0) profit, "
        " sum(case when cb.成本 is null then 1 else 0 end) nocost, "
        " count(distinct s.单据号) tickets "
        "from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
        "left join " + COST_SQL + " cb on cb.批次号=s.批次号 "
        "where " + SALE_WHERE + " group by 1 order by amt desc"
    )
    rows = []
    for x in c.execute(sql, (start, end)):
        amt, profit = num(x["amt"]), num(x["profit"])
        rows.append({
            "name": txt(x["name"]) or "（未命名）",
            "qty": r2(x["qty"]), "amount": r2(amt), "profit": r2(profit),
            "rate": rate(profit, amt), "tickets": int(x["tickets"] or 0),
            "nocost": int(x["nocost"] or 0),
        })
    total_amt = r2(sum(x["amount"] for x in rows))
    for x in rows:
        x["share"] = round(x["amount"] / total_amt * 100, 1) if abs(total_amt) > 0.005 else 0
    qty_rank = sorted(rows, key=lambda x: (-x["qty"], -x["amount"]))[:10]
    for i, x in enumerate(qty_rank, 1):
        x["qty_rank"] = i
    total = {
        "qty": r2(sum(x["qty"] for x in rows)),
        "amount": total_amt,
        "profit": r2(sum(x["profit"] for x in rows)),
        "nocost": sum(x["nocost"] for x in rows),
        "groups": len(rows),
    }
    total["rate"] = rate(total["profit"], total["amount"])
    return {"rows": rows, "qty_rank": qty_rank, "total": total,
            "range": {"start": start, "end": end}, "group": group, "group_label": label}


# ---------------------------------------------------------------- 3. 进货报表

BUY_GROUPS = {
    "product": ("i.产品名称", "产品"),
    "supplier": ("ifnull(nullif(trim(i.供应商),''),'未填供应商')", "供应商"),
    "batch": ("ifnull(nullif(trim(i.批次号),''),'无批次')", "批次"),
    "staff": ("ifnull(nullif(trim(i.经手人),''),'未指定')", "经手人"),
    "day": ("substr(i.日期,1,10)", "日期"),
    "month": ("substr(i.日期,1,7)", "月份"),
}


def purchase_report(c, start="", end="", group="product"):
    """进货报表：这段时间进了多少货、花了多少钱、均价多少。"""
    start, end = _range(start, end)
    expr, label = BUY_GROUPS.get(group, BUY_GROUPS["product"])
    rows = []
    for x in c.execute(
            "select " + expr + " as name, ifnull(sum(i.数量),0) qty, "
            " ifnull(sum(i.金额),0) amt, count(distinct i.单据号) bills, "
            " count(distinct i.批次号) batches, count(*) lines "
            "from 入库登记 i where substr(i.日期,1,10) between ? and ? "
            "group by 1 order by amt desc", (start, end)):
        qty, amt = num(x["qty"]), num(x["amt"])
        rows.append({
            "name": txt(x["name"]) or "（未填）", "qty": r2(qty), "amount": r2(amt),
            "price": round(amt / qty, 2) if abs(qty) > 0.005 else 0,
            "bills": int(x["bills"] or 0), "batches": int(x["batches"] or 0),
            "lines": int(x["lines"] or 0),
        })
    total_amt = r2(sum(x["amount"] for x in rows))
    total_qty = r2(sum(x["qty"] for x in rows))
    for x in rows:
        x["share"] = round(x["amount"] / total_amt * 100, 1) if abs(total_amt) > 0.005 else 0
    docs = [dict(x) for x in c.execute(
        "select 单据号, substr(日期,1,10) 日期, 供应商, 品种数, 批次数, 合计数量, 合计金额, 经手人 "
        "from 入库单 where substr(日期,1,10) between ? and ? "
        "order by 日期 desc, ID desc limit 30", (start, end))]
    return {"rows": rows, "docs": docs,
            "total": {"qty": total_qty, "amount": total_amt,
                      "price": round(total_amt / total_qty, 2) if abs(total_qty) > 0.005 else 0,
                      "bills": sum(x["bills"] for x in rows),
                      "batches": sum(x["batches"] for x in rows)},
            "range": {"start": start, "end": end}, "group": group, "group_label": label}


# ---------------------------------------------------------------- 4. 收发存台账

def stock_ledger(c, month="", keyword="", batch=""):
    """按批次算某月期初 / 入库 / 出库 / 结存，数量与占用成本。"""
    mstart, mnext, month = month_bounds(month)
    kw = txt(keyword).strip().lower()
    bt = txt(batch).strip()
    events = c.execute(
        "select 批次号, 产品名称, 颜色, 单位, "
        " sum(case when kind='in' and d<? then qty else 0 end) in_before, "
        " sum(case when kind='in' and d>=? and d<? then qty else 0 end) in_qty, "
        " sum(case when kind='out' and d<? then qty else 0 end) out_before, "
        " sum(case when kind='out' and d>=? and d<? then qty else 0 end) out_qty "
        "from ("
        " select 批次号, 产品名称, 颜色, 单位, substr(日期,1,10) d, 'in' kind, ifnull(数量,0) qty from 入库登记"
        " union all"
        " select 批次号, 产品名称, 颜色, 单位, substr(日期,1,10) d, 'out' kind, -ifnull(数量,0) qty from 出库登记"
        ") group by 批次号, 产品名称, 颜色, 单位",
        (mstart, mstart, mnext, mstart, mstart, mnext))
    costs = {}
    for x in c.execute(
            "select 批次号, sum(金额)/nullif(sum(数量),0) v from 入库登记 "
            "where ifnull(数量,0)>0 group by 批次号"):
        costs[txt(x[0])] = num(x[1])
    in_amt = {}
    for x in c.execute(
            "select 批次号, ifnull(sum(金额),0) v from 入库登记 "
            "where substr(日期,1,10) between ? and ? group by 批次号", (mstart, mnext)):
        in_amt[txt(x[0])] = num(x[1])

    rows = []
    for x in events:
        name, b = txt(x["产品名称"]), txt(x["批次号"])
        if kw and kw not in name.lower() and kw not in b.lower():
            continue
        if bt and bt != b:
            continue
        opening = num(x["in_before"]) + num(x["out_before"])
        qin, qout = num(x["in_qty"]), num(x["out_qty"])      # qout 已是负数
        closing = opening + qin + qout
        if max(abs(opening), abs(qin), abs(qout), abs(closing)) < 0.005:
            continue
        cost = costs.get(b, 0.0)
        rows.append({
            "batch": b or "—", "name": name or "（未命名）", "color": txt(x["颜色"]),
            "unit": txt(x["单位"]) or "匹",
            "open_qty": r2(opening), "open_amt": r2(opening * cost),
            "in_qty": r2(qin), "in_amt": r2(in_amt.get(b, 0.0)),
            "out_qty": r2(-qout), "out_amt": r2(-qout * cost),
            "close_qty": r2(closing), "close_amt": r2(closing * cost),
            "price": round(cost, 2),
        })
    rows.sort(key=lambda x: (x["name"], x["batch"]))
    total = {
        "open_qty": r2(sum(x["open_qty"] for x in rows)),
        "open_amt": r2(sum(x["open_amt"] for x in rows)),
        "in_qty": r2(sum(x["in_qty"] for x in rows)),
        "in_amt": r2(sum(x["in_amt"] for x in rows)),
        "out_qty": r2(sum(x["out_qty"] for x in rows)),
        "out_amt": r2(sum(x["out_amt"] for x in rows)),
        "close_qty": r2(sum(x["close_qty"] for x in rows)),
        "close_amt": r2(sum(x["close_amt"] for x in rows)),
    }
    months = [txt(x[0]) for x in c.execute(
        "select distinct substr(日期,1,7) from ("
        " select 日期 from 入库登记 union all select 日期 from 出库登记) "
        "where substr(日期,1,7) is not null and substr(日期,1,7)<>'' "
        "order by 1 desc")]
    if month not in months:
        months.insert(0, month)
    return {"rows": rows, "total": total, "month": month, "months": months}


# ---------------------------------------------------------------- 5. 多条件明细

def detail_report(c, start="", end="", customer="", product="", color="",
                  batch="", staff="", keyword="", limit=3000):
    """穿透式销售明细：任意维度交叉筛选，每行带单据号可反查原单。"""
    start, end = _range(start, end)
    where = [SALE_WHERE]
    args = [start, end]
    for col, val in (("a.客户名称", customer), ("s.产品名称", product),
                     ("s.颜色", color), ("s.批次号", batch), ("a.经手人", staff)):
        val = txt(val).strip()
        if val:
            where.append("ifnull(%s,'') like ?" % col)
            args.append("%" + val + "%")
    kw = txt(keyword).strip()
    if kw:
        where.append("(ifnull(a.单据号,'') like ? or ifnull(a.客户名称,'') like ? "
                     "or ifnull(s.产品名称,'') like ? or ifnull(s.批次号,'') like ?)")
        args.extend(["%" + kw + "%"] * 4)
    try:
        limit = min(max(int(limit), 1), 50000)
    except (TypeError, ValueError):
        limit = 3000
    sql = (
        "select substr(a.日期,1,10) 日期, a.单据号, ifnull(a.客户名称,'散客') 客户名称, "
        " ifnull(a.经手人,'') 经手人, ifnull(a.结算方式,'') 结算方式, "
        " s.产品名称, ifnull(s.颜色,'') 颜色, ifnull(s.批次号,'') 批次号, "
        " ifnull(s.数量,0) 数量, ifnull(s.单价,0) 单价, ifnull(s.金额,0) 金额, "
        " s.冲销源ID "
        "from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
        "where " + " and ".join(where) +
        " order by a.日期 desc, a.ID desc, s.ID limit ?")
    rows = []
    for x in c.execute(sql, tuple(args) + (limit + 1,)):
        d = dict(x)
        d["金额"] = r2(d["金额"])
        d["数量"] = r2(d["数量"])
        d["单价"] = r2(d["单价"])
        d["冲销"] = "是" if d.get("冲销源ID") or d.get("结算方式") == "冲销" else ""
        rows.append(d)
    return {"rows": rows[:limit], "truncated": len(rows) > limit,
            "total": {"qty": r2(sum(x["数量"] for x in rows[:limit])),
                      "amount": r2(sum(x["金额"] for x in rows[:limit])),
                      "lines": min(len(rows), limit)},
            "range": {"start": start, "end": end}}


# ---------------------------------------------------------------- 6. 打印日报 / 月报

def print_report(c, kind="day", day="", settings=None):
    """A4 日报 / 月报的打印数据，公司抬头取自设置。"""
    today = datetime.date.today().isoformat()
    day = txt(day).strip() or today
    if kind == "month":
        start, nxt, label = month_bounds(day[:7])
        end = (parse_day(nxt).date() - datetime.timedelta(days=1)).isoformat()
        title = label + " 月度经营报表"
    else:
        start = end = parse_day(day).date().isoformat() if parse_day(day) else today
        title = start + " 日报"
    # 打印稿只列「有效销售」：收款单不算销售；已整单冲销的原单和它的红字单
    # 都不出现（净额为 0），否则纸上会看到一笔已经被冲掉的单，或者一正一负两行。
    orders = [dict(x) for x in c.execute(
        "select 单据号, substr(日期,1,12) 日期, 客户名称, 合计重量, 本次单款, 本次来款, "
        " 结算方式, 经手人, 备注 from 销售单 "
        "where substr(日期,1,10) between ? and ? and " + EFFECTIVE_SALE +
        " order by 日期 desc, ID desc", (start, end))]
    prods = [dict(x) for x in c.execute(
        "select s.产品名称, ifnull(sum(s.数量),0) 数量, ifnull(sum(s.金额),0) 金额 "
        "from 销售明细 s join 销售单 a on a.单据号=s.单据号 "
        "where " + SALE_WHERE + " group by 1 order by 金额 desc", (start, end))]
    pays = [dict(x) for x in c.execute(
        "select ifnull(结算方式,'挂账') 方式, count(*) 单数, "
        " ifnull(sum(本次单款),0) 金额, ifnull(sum(本次来款),0) 实收 "
        "from 销售单 where substr(日期,1,10) between ? and ? and " + EFFECTIVE_SALE +
        " group by 1", (start, end))]
    daily = []
    if kind == "month":
        for x in c.execute(
                "select substr(日期,1,10) 日期, ifnull(sum(本次单款),0) 金额, count(*) 单数 "
                "from 销售单 where substr(日期,1,10) between ? and ? and " + EFFECTIVE_SALE +
                " group by 1 order by 1", (start, end)):
            daily.append(dict(x))
    st = settings or {}
    return {
        "title": title, "range": {"start": start, "end": end}, "kind": kind,
        "company": txt(st.get("company")).strip() or "布料销售管理",
        "printed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "orders": orders, "products": prods, "pays": pays, "daily": daily,
        "total": {
            "amount": r2(sum(num(o["本次单款"]) for o in orders)),
            "received": r2(sum(num(o["本次来款"]) for o in orders)),
            "qty": r2(sum(num(p["数量"]) for p in prods)),
            "orders": len(orders),
        },
    }


# ---------------------------------------------------------------- Excel 生成

def _xml_escape(v):
    s = txt(v)
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&apos;"))


def _col_name(n):
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, value, style):
    if isinstance(value, bool) or value is None:
        value = "" if value is None else ("是" if value else "否")
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, style, value)
    s = txt(value)
    if s.startswith("="):
        s = "'" + s
    return ('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
            % (ref, style, _xml_escape(s)))


_STYLES = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="3"><numFmt numFmtId="164" formatCode="#,##0.00"/><numFmt numFmtId="165" formatCode="#,##0.##"/><numFmt numFmtId="166" formatCode="0.0&quot;%&quot;"/></numFmts>
<fonts count="4">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="15"/><color rgb="FF1F2937"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
<font><sz val="10"/><color rgb="FF8A94A6"/><name val="Calibri"/></font>
</fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF2F6BFF"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFE6EAF1"/></left><right style="thin"><color rgb="FFE6EAF1"/></right><top style="thin"><color rgb="FFE6EAF1"/></top><bottom style="thin"><color rgb="FFE6EAF1"/></bottom><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="8">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>
<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="166" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''


def _sheet_xml(sheet):
    """sheet = {name,title,note,headers,rows,widths,types}"""
    headers = sheet.get("headers") or []
    rows = sheet.get("rows") or []
    types = sheet.get("types") or []
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="3" topLeftCell="A4" '
           'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>']
    ncol = max(1, len(headers), max((len(r) for r in rows), default=0))
    widths = []
    for i in range(ncol):
        w = 12
        if i < len(headers):
            w = max(w, min(30, len(txt(headers[i])) * 2 + 4))
        for r in rows[:200]:
            if i < len(r):
                w = max(w, min(34, len(txt(r[i])) * 1.6 + 4))
        widths.append('<col min="%d" max="%d" width="%.1f" customWidth="1"/>' % (i + 1, i + 1, w))
    out.append("<cols>" + "".join(widths) + "</cols>")
    out.append("<sheetData>")
    title = sheet.get("title") or sheet.get("name") or "报表"
    out.append('<row r="1" ht="24" customHeight="1">' +
               _cell("A1", title, 1) + "</row>")
    note = sheet.get("note") or ""
    if note:
        out.append('<row r="2" ht="18" customHeight="1">' +
                   _cell("A2", note, 2) + "</row>")
    head_row = 3
    if headers:
        cells = []
        for i, h in enumerate(headers, 1):
            cells.append(_cell(_col_name(i) + str(head_row), h, 3))
        out.append('<row r="%d" ht="22" customHeight="1">%s</row>' % (head_row, "".join(cells)))
    start_data = head_row + 1
    for ri, row in enumerate(rows, start_data):
        cells = []
        for ci, val in enumerate(row, 1):
            t = types[ci - 1] if ci - 1 < len(types) else ""
            if isinstance(val, bool) or isinstance(val, str):
                st = 4
            elif t == "money":
                st = 5
            elif t == "qty":
                st = 6
            elif t == "pct":
                st = 7
            elif isinstance(val, (int, float)):
                st = 5
            else:
                st = 4
            cells.append(_cell(_col_name(ci) + str(ri), val, st))
        out.append('<row r="%d">%s</row>' % (ri, "".join(cells)))
    out.append("</sheetData>")
    if headers and rows:
        last = _col_name(len(headers)) + str(start_data + len(rows) - 1)
        out.append('<autoFilter ref="A%d:%s"/>' % (head_row, last))
    out.append("</worksheet>")
    return "".join(out)


def build_xlsx(sheets):
    """把多张报表写成一个 xlsx，返回 bytes。sheets 为 [{name,title,note,headers,rows,types}]。"""
    sheets = [s for s in sheets if s]
    if not sheets:
        sheets = [{"name": "空报表", "headers": ["提示"], "rows": [["没有数据"]]}]
    ns_ct = "http://schemas.openxmlformats.org/package/2006/content-types"
    ns_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    ns_wb = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ct = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
          '<Types xmlns="%s">' % ns_ct,
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
          '<Default Extension="xml" ContentType="application/xml"/>',
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
          '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>']
    for i in range(len(sheets)):
        ct.append('<Override PartName="/xl/worksheets/sheet%d.xml" '
                  'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % (i + 1))
    ct.append("</Types>")

    root_rel = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="%s"><Relationship Id="rId1" '
                'Type="%s/officeDocument" Target="xl/workbook.xml"/></Relationships>'
                % (ns_rel, ns_r))

    used, names = set(), []
    for i, s in enumerate(sheets):
        name = re.sub(r"[\[\]:*?/\\]", "_", txt(s.get("name")) or ("报表%d" % (i + 1)))[:31]
        base, k = name, 2
        while name in used:
            suffix = "_%d" % k
            name = base[:31 - len(suffix)] + suffix
            k += 1
        used.add(name)
        names.append(name)
    wb = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
          '<workbook xmlns="%s" xmlns:r="%s"><sheets>' % (ns_wb, ns_r)]
    for i, name in enumerate(names):
        wb.append('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' %
                  (_xml_escape(name), i + 1, i + 1))
    wb.append("</sheets></workbook>")

    wbr = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
           '<Relationships xmlns="%s">' % ns_rel]
    for i in range(len(sheets)):
        wbr.append('<Relationship Id="rId%d" Type="%s/worksheet" Target="worksheets/sheet%d.xml"/>'
                   % (i + 1, ns_r, i + 1))
    wbr.append('<Relationship Id="rId%d" Type="%s/styles" Target="styles.xml"/>'
               % (len(sheets) + 1, ns_r))
    wbr.append("</Relationships>")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "".join(ct))
        z.writestr("_rels/.rels", root_rel)
        z.writestr("xl/workbook.xml", "".join(wb))
        z.writestr("xl/_rels/workbook.xml.rels", "".join(wbr))
        z.writestr("xl/styles.xml", _STYLES)
        for i, s in enumerate(sheets):
            z.writestr("xl/worksheets/sheet%d.xml" % (i + 1), _sheet_xml(s))
    return buf.getvalue()


# ---------------------------------------------------------------- 一键导出所需的多表

def export_sheets(c, sql_debt, st, biz, params):
    """组装整本 Excel：经营汇总 / 欠款 / 销量 / 进货 / 收发存 / 销售明细 / 打印单。"""
    p = params or {}
    start, end = _range(p.get("start", ""), p.get("end", ""))
    month = p.get("month") or datetime.date.today().strftime("%Y-%m")
    note_all = "数据取自本地数据库；红字冲销已自动冲减，毛利按批次进货均价估算"
    sheets = []

    k = biz.get("kpi", {}) if isinstance(biz, dict) else {}
    rng = biz.get("range", {}) if isinstance(biz, dict) else {}
    sheets.append({
        "name": "经营汇总", "title": "经营汇总",
        "note": "%s ~ %s · %s" % (rng.get("start", start), rng.get("end", end), note_all),
        "headers": ["指标", "本期", "上期", "环比%"],
        "types": ["", "money", "money", "pct"],
        "rows": [
            ["销售净额", k.get("amount", 0), k.get("amount_prev", 0), k.get("amount_dod")],
            ["销售数量", k.get("qty", 0), k.get("qty_prev", 0), k.get("qty_dod")],
            ["销售单数", k.get("orders", 0), k.get("orders_prev", 0), k.get("orders_dod")],
            ["客单价", k.get("avg", 0), "", ""],
            ["净回款", k.get("received", 0), k.get("received_prev", 0), k.get("received_dod")],
            ["销售成本(估)", k.get("cost", 0), "", ""],
            ["毛利(估)", k.get("profit", 0), "", ""],
            ["毛利率%", k.get("rate"), "", ""],
        ],
    })
    if isinstance(biz, dict):
        sheets.append({
            "name": "趋势", "title": "销售趋势",
            "note": "按日或按月，与页面口径一致",
            "headers": ["日期", "销售额", "数量", "单数"],
            "types": ["", "money", "qty", "qty"],
            "rows": [[t.get("key"), t.get("amount"), t.get("qty"), t.get("orders")]
                     for t in biz.get("trend", [])],
        })

    debt = debt_report(c, sql_debt, p.get("keyword", ""), p.get("only_owed") in (True, "1", "true"))
    sheets.append({
        "name": "欠款报表", "title": "欠款报表（谁欠我多少钱）",
        "note": "应收余额含期初欠款；账龄按最后一笔交易日期计算",
        "headers": ["客户", "联系人", "电话", "期初欠款", "累计销售", "累计收款",
                    "应收余额", "账龄", "账龄天数", "最后交易", "最后单号"],
        "types": ["", "", "", "money", "money", "money", "money", "", "qty", "", ""],
        "rows": [[r.get("客户名称"), r.get("联系人"), r.get("电话"), r.get("期初欠款"),
                  r.get("累计销售"), r.get("累计收款"), r.get("应收余额"),
                  r.get("账龄"), r.get("账龄天数"), r.get("最后交易"), r.get("最后单号")]
                 for r in debt["rows"]],
    })
    sheets.append({
        "name": "欠款账龄", "title": "应收账龄分布",
        "headers": ["账龄", "客户数", "金额"],
        "types": ["", "qty", "money"],
        "rows": [[x["label"], x["count"], x["amount"]] for x in debt["aging"]],
    })

    sales = sales_report(c, start, end, p.get("sales_group") or "product")
    sheets.append({
        "name": "销量报表", "title": "销量报表（最好销的产品）",
        "note": "%s ~ %s · 按%s汇总 · %s" % (start, end, sales["group_label"], note_all),
        "headers": [sales["group_label"], "数量", "销售额", "毛利(估)", "毛利率%", "占比%", "单数"],
        "types": ["", "qty", "money", "money", "pct", "pct", "qty"],
        "rows": [[r["name"], r["qty"], r["amount"], r["profit"], r["rate"], r["share"], r["tickets"]]
                 for r in sales["rows"]],
    })

    buy = purchase_report(c, start, end, p.get("buy_group") or "product")
    sheets.append({
        "name": "进货报表", "title": "进货报表",
        "note": "%s ~ %s · 按%s汇总" % (start, end, buy["group_label"]),
        "headers": [buy["group_label"], "数量", "金额", "均价", "占比%", "单据数", "批次数"],
        "types": ["", "qty", "money", "money", "pct", "qty", "qty"],
        "rows": [[r["name"], r["qty"], r["amount"], r["price"], r["share"],
                  r["bills"], r["batches"]] for r in buy["rows"]],
    })

    led = stock_ledger(c, month, p.get("keyword", ""), p.get("batch", ""))
    sheets.append({
        "name": "收发存账", "title": month + " 收发存台账",
        "note": "出库金额按批次加权进货成本估算；结存 = 期初 + 入库 − 出库",
        "headers": ["批次号", "产品名称", "颜色", "单位", "期初数量", "期初金额",
                    "入库数量", "入库金额", "出库数量", "出库金额", "结存数量", "结存金额", "成本价"],
        "types": ["", "", "", "", "qty", "money", "qty", "money", "qty", "money", "qty", "money", "money"],
        "rows": [[r["batch"], r["name"], r["color"], r["unit"], r["open_qty"], r["open_amt"],
                  r["in_qty"], r["in_amt"], r["out_qty"], r["out_amt"], r["close_qty"],
                  r["close_amt"], r["price"]] for r in led["rows"]],
    })

    det = detail_report(c, start, end, p.get("customer", ""), p.get("product", ""),
                        p.get("color", ""), p.get("batch", ""), p.get("staff", ""),
                        p.get("keyword", ""), 50000)
    sheets.append({
        "name": "销售明细", "title": "销售明细（可穿透单据）",
        "note": "%s ~ %s · 共 %d 行" % (start, end, det["total"]["lines"]),
        "headers": ["日期", "单据号", "客户", "经手人", "产品", "颜色", "批次号",
                    "数量", "单价", "金额", "结算方式", "冲销"],
        "types": ["", "", "", "", "", "", "", "qty", "money", "money", "", ""],
        "rows": [[r["日期"], r["单据号"], r["客户名称"], r["经手人"], r["产品名称"],
                  r["颜色"], r["批次号"], r["数量"], r["单价"], r["金额"],
                  r["结算方式"], r["冲销"]] for r in det["rows"]],
    })

    pr = print_report(c, p.get("print_kind") or "month", p.get("print_day") or month, st)
    sheets.append({
        "name": "打印单", "title": pr["title"],
        "note": pr["company"] + " · 打印时间 " + pr["printed_at"],
        "headers": ["单据号", "日期", "客户", "金额", "实收", "结算方式", "经手人"],
        "types": ["", "", "", "money", "money", "", ""],
        "rows": [[o.get("单据号"), o.get("日期"), o.get("客户名称"), o.get("本次单款"),
                  o.get("本次来款"), o.get("结算方式"), o.get("经手人")]
                 for o in pr["orders"]],
    })
    return sheets
