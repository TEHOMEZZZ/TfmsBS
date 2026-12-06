# -*- coding: utf-8 -*-
"""账务口径的唯一出处。

这个系统里「什么算销售、什么算应收、红字冲销怎么抵」如果散落在 server.py
和 reports.py 各写一份，很容易改了一处忘了另一处，最后页面之间的数字对不上。
所有跨模块共用的口径 SQL 都集中在这里，改口径只改这一个文件。

口径约定
--------
结算方式只有五种：
  现金  当场收清，不进应收
  挂账  一分没收到，全额进应收
  部分  收了一部分，差额进应收
  收款  单独登记的收款单（本次单款=0，本次来款>0）
  冲销  红字单（本次单款/本次来款为负数），用备注前缀指回原单

应收口径 = 挂账 + 部分 + 收款 + 冲销（现金及其红冲都不参与）。
销售口径 = 全部有效销售明细（含红字负数），收款单不算。
"""

GUEST = "散客"

# 现金单的红字冲销不进「累计销售 / 累计收款」：
# 现金本来就没计入应收，冲销若按负数计入，累计数会凭空少一笔。
CASH_VOID = ("not exists (select 1 from 销售单 o where o.结算方式='现金'"
             " and {p}备注='红字冲销 '||o.单据号)")

# 已整单冲销的原单：打印 / 统计「有效单据」时要连同它的红字单一起排除
NOT_VOIDED = ("not exists (select 1 from 销售单 v where v.结算方式='冲销'"
              " and v.备注='红字冲销 '||{p}单据号)")

# 打印稿口径：只列有效销售（收款不算、已冲销的原单与红字单都不出现）
EFFECTIVE_SALE = ("ifnull(结算方式,'') not in ('收款','冲销') "
                  "and ifnull(结算方式,'') in ('现金','挂账','部分','') "
                  "and " + NOT_VOIDED.format(p="销售单."))

# 报表销售口径：收款单不算，红字明细的负数自动与原单抵消
SALE_WHERE = ("substr(a.日期,1,10) between ? and ? "
              "and ifnull(a.结算方式,'')<>'收款'")

# 批次加权进货成本：期内入库总金额 ÷ 总数量（只取正数入库行）
COST_SQL = ("(select 批次号, sum(金额)/nullif(sum(数量),0) as 成本 "
            " from 入库登记 where ifnull(数量,0)>0 group by 批次号)")

# 客户账款汇总：每个客户的累计销售 / 累计收款 / 应收余额 / 账龄基础数据
#
# 以「客户信息」为驱动表：只录了期初欠款、还没开过单的客户也必须出现在账款页，
# 否则这笔老账在列表里查不到、也没法催，但首页应收合计又把它算进去，两边对不上。
SQL_DEBT = f"""select * from (
  select c.客户名称,
         ifnull(c.联系人,'') as 联系人,
         ifnull(c.电话,'') as 电话,
         -- 应收单据数：只算挂账 / 部分 / 收款，现金单另计
         count(case when ifnull(s.结算方式,'') in ('挂账','部分','收款') then 1 end) as 单据数,
         count(case when ifnull(s.结算方式,'')='现金' then 1 end) as 现金笔数,
         -- 销售发生额（应收口径）：挂账 + 部分 + 红字负数（现金红冲除外）
         round(ifnull(sum(case when ifnull(s.结算方式,'') in ('挂账','部分') then s.本次单款
                               when ifnull(s.结算方式,'')='冲销' and ifnull(s.本次单款,0)<0
                                    and {CASH_VOID.format(p='s.')}
                               then s.本次单款 else 0 end),0),2) as 累计销售,
         -- 已收款（应收口径）：部分单当场收 + 收款单 + 撤销收款的负数
         round(ifnull(sum(case when ifnull(s.结算方式,'') in ('部分','收款') then s.本次来款
                               when ifnull(s.结算方式,'')='冲销' and ifnull(s.本次来款,0)<0
                                    and {CASH_VOID.format(p='s.')}
                               then s.本次来款 else 0 end),0),2) as 累计收款,
         -- 现金当场结清的部分，单独一列，不参与应收
         round(ifnull(sum(case when ifnull(s.结算方式,'')='现金'
                                and not exists(select 1 from 销售单 v where v.结算方式='冲销'
                                               and v.备注='红字冲销 '||s.单据号)
                               then s.本次单款 else 0 end),0),2) as 现金销售,
         round(ifnull(c.期初欠款,0),2) as 期初欠款,
         round(ifnull(c.期初欠款,0) +
               ifnull(sum(ifnull(s.本次单款,0)-ifnull(s.本次来款,0)),0),2) as 应收余额,
         max(s.日期) as 最后交易,
         (select 单据号 from 销售单 t where t.客户名称=c.客户名称
          order by t.ID desc limit 1) as 最后单号
  from 客户信息 c left join 销售单 s on s.客户名称=c.客户名称
  where c.客户名称 is not null and c.客户名称<>'' and c.客户名称<>'{GUEST}'
  group by c.客户名称
) where 1=1"""
