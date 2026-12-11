# -*- coding: utf-8 -*-
"""翻倍股候选「综合排序」：在 scan_doubling 三层闸门的基础上，给 Tier A ∪ Tier B
（剔除 ST）的候选补 5 个维度并打分，输出一张综合排名表。

打分维度（合计 100）：
  1. 市值档       28  回测翻倍率严格随市值递减（<8亿 6.5x，8-12亿 ~3x，12-20亿 ~2x）
  2. 回撤深度     14  越深越好，但 >70% 视为可能有真雷，回撤惩罚
  3. 上市年限     10  2-5 年最佳（次新解禁 / 老壳两头的扣分）
  4. 盈利质量     20  加速 > 转正；同比幅度分档；>300% 低基打折
  5. 现金流质量   10  经营活动现金净额是否覆盖净利润（压「非经常损益/应收转正」）
  6. 技术状态     18  是否止跌企稳 + 站上 MA20/MA60 + 近 20 日动量 + 缩量

纯本地读 data/market.duckdb，零网络。
用法：py .claude/skills/doubling-stock/rank_doubling.py [输出数量]
"""
import importlib.util
import sys
from datetime import date
from pathlib import Path

import duckdb

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("scan_doubling", _HERE / "scan_doubling.py")
_scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_scan)

DB = _HERE.parents[2] / "data" / "market.duckdb"


def add_tech(con):
    con.execute(
        """
        CREATE TEMP TABLE tech AS
        WITH win AS (
          SELECT thscode, date, close, volume,
                 row_number() OVER (PARTITION BY thscode ORDER BY date DESC) rn
          FROM v_daily_qfq WHERE close > 0
        ),
        agg AS (
          SELECT thscode,
                 max(CASE WHEN rn = 1 THEN close END) AS px,
                 avg(CASE WHEN rn <= 20 THEN close END) ma20,
                 avg(CASE WHEN rn <= 60 THEN close END) ma60,
                 min(CASE WHEN rn <= 20 THEN close END) min20,
                 min(CASE WHEN rn <= 60 THEN close END) min60,
                 max(CASE WHEN rn <= 60 THEN close END) max60,
                 max(CASE WHEN rn = 21 THEN close END) c20,
                 avg(CASE WHEN rn <= 20 THEN volume END) v20,
                 avg(CASE WHEN rn <= 120 THEN volume END) v120
          FROM win GROUP BY thscode
        )
        SELECT thscode, px, ma20, ma60, min20, min60, max60,
               px / nullif(c20, 0) - 1 AS ret20,
               v20 / nullif(v120, 0) AS shrink
        FROM agg
        """
    )


def add_cash(con):
    con.execute(
        """
        CREATE TEMP TABLE cash AS
        SELECT thscode, act_cash_flow_net cfo
        FROM fin_cashflow
        QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY period_end DESC) = 1
        """
    )


def score_cap(cap):
    if cap < 8:
        return 28.0
    if cap < 10:
        return 26.0
    if cap < 12:
        return 23.0
    if cap < 15:
        return 19.0
    if cap < 17.5:
        return 15.0
    return 11.0


def score_dd(dd):
    d = -dd * 100  # 正数
    if d > 85:
        return 4.0
    if d > 70:
        return 9.0
    if d > 60:
        return 14.0
    if d > 50:
        return 12.0
    if d > 45:
        return 10.0
    return 7.0


def score_age(first_date, last_date):
    yrs = (last_date - first_date).days / 365.25
    if 2.0 <= yrs <= 5.0:
        return 10.0, yrs
    if 1.5 <= yrs < 2.0:
        return 6.0, yrs
    if 1.0 <= yrs < 1.5:
        return 4.0, yrs
    if 5.0 < yrs <= 8.0:
        return 6.0, yrs
    return 3.0, yrs


def score_fund(kind, yoy):
    low_base = yoy is not None and abs(yoy) > 3.0
    if kind == "转正":
        return 13.0, low_base
    if yoy is None:
        return 5.0, low_base
    if low_base:
        return 9.0, True  # 方向对但幅度不可信
    pct = yoy * 100
    if pct >= 50:
        base = 20.0
    elif pct >= 20:
        base = 17.0
    elif pct >= 5:
        base = 13.0
    else:
        base = 9.0  # 0-5% 微增长，谈不上「加速」
    return base, False


def score_cash(cfo, np_):
    if cfo is None:
        return 5.0, "无数据"
    if cfo <= 0:
        return 0.0, "为负"
    if np_ and np_ > 0:
        return (10.0, "覆盖净利") if cfo >= np_ else (6.0, "正但<净利")
    return (7.0, "为正")


def score_tech(close, ma20, ma60, ret20, min20, min60, shrink):
    s = 0.0
    notes = []
    # 企稳 / 趋势（9）
    if close > ma20 and ma20 > ma60:
        s += 9
        notes.append("多头排列")
    elif close > ma20:
        s += 6.5
        notes.append("站上MA20")
    elif min20 > min60:
        s += 4.5
        notes.append("未创新低")
    else:
        s += 1.0
        notes.append("仍在创新低")
    # 动量（5）
    if ret20 is not None:
        if ret20 > 0.15:
            s += 5
            notes.append(f"20日+{ret20*100:.0f}%")
        elif ret20 > 0.05:
            s += 3.5
            notes.append(f"20日+{ret20*100:.0f}%")
        elif ret20 > 0:
            s += 2.0
        else:
            notes.append(f"20日{ret20*100:.0f}%")
    # 缩量筑底（4）：缩量且未走强，说明抛压衰竭
    if shrink is not None:
        if shrink < 0.7:
            s += 4 if close <= ma20 else 2
            notes.append(f"缩量{shrink:.2f}")
        elif shrink < 0.9:
            s += 2.0 if close <= ma20 else 1.0
            notes.append(f"缩量{shrink:.2f}")
        elif shrink > 1.5 and ret20 and ret20 > 0:
            s += 2.0
            notes.append("放量上攻")
    return min(s, 18.0), "·".join(notes)


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    con = duckdb.connect(str(DB), read_only=True)
    _scan.build_tables(con)
    add_tech(con)
    add_cash(con)
    last_date = con.execute("SELECT max(date) FROM v_daily_qfq").fetchone()[0]

    rows = con.execute(
        """
        SELECT c.ticker, c.name, c.cap_yi, c.dd, c.first_date, c.np, c.yoy, c.kind,
               t.px, t.ma20, t.ma60, t.ret20, t.min20, t.min60, t.max60, t.shrink,
               ca.cfo
        FROM cand c
        LEFT JOIN tech t USING (thscode)
        LEFT JOIN cash ca USING (thscode)
        WHERE c.cap_yi < 20 AND c.dd < -0.40 AND c.ndays >= 200
          AND c.kind IN ('加速','转正') AND coalesce(c.st,'') = ''
        """
    ).fetchall()

    out = []
    for (tk, nm, cap, dd, fd, np_, yoy, kind, close, ma20, ma60,
         ret20, min20, min60, max60, shrink, cfo) in rows:
        s_cap = score_cap(cap)
        s_dd = score_dd(dd)
        s_age, yrs = score_age(fd, last_date)
        s_fd, low_base = score_fund(kind, yoy)
        s_cash, cash_note = score_cash(cfo, np_)
        s_tech, tech_note = score_tech(close, ma20, ma60, ret20, min20, min60, shrink)
        total = s_cap + s_dd + s_age + s_fd + s_cash + s_tech
        # 次新（<1.5 年）额外扣 3：解禁抛压
        if yrs < 1.5:
            total -= 3
        # 未站上 MA20 且创 20 日新低：左侧接刀，扣 3
        if close is not None and ma20 is not None and close <= ma20 and min20 is not None and min20 <= min60:
            total -= 3
        out.append(dict(tk=tk, nm=nm, cap=cap, dd=dd, yrs=yrs, kind=kind, yoy=yoy,
                        low_base=low_base, np=np_, s=(s_cap, s_dd, s_age, s_fd, s_cash, s_tech),
                        total=total, tech=tech_note, cash=cash_note,
                        close=close, ma20=ma20, ma60=ma60, ret20=ret20,
                        shrink=shrink, cfo=cfo))

    out.sort(key=lambda r: -r["total"])
    print(f"### 翻倍股候选综合排序（{last_date}，Tier A∪B 去 ST，共 {len(out)} 只）")
    print("维度分：市值28/回撤14/年限10/盈利20/现金10/技术18；次新-3、左侧接刀-3\n")
    hdr = (f"{'#':<3}{'代码':<8}{'名称':<10}{'总分':>6}{'市值':>6}{'回撤%':>7}"
           f"{'年限':>5}{'状态':<5}{'同比%':>8}{'今价':>7}{'MA20':>7}"
           f"{'技术':<22}{'现金':<10}{'分项(市值/回撤/年限/盈利/现金/技术)'}")
    print(hdr)
    for i, r in enumerate(out[:limit], 1):
        yoy_s = "转正" if r["kind"] == "转正" else (
            f"{r['yoy']*100:.0f}" + ("低基" if r["low_base"] else ""))
        sc = "/".join(f"{x:.0f}" for x in r["s"])
        print(f"{i:<3}{r['tk']:<8}{r['nm']:<10}{r['total']:>6.0f}{r['cap']:>6.1f}"
              f"{r['dd']*100:>7.1f}{r['yrs']:>5.1f}{r['kind']:<5}{yoy_s:>8}"
              f"{(r['close'] or 0):>7.2f}{(r['ma20'] or 0):>7.2f}"
              f"{r['tech']:<22}{r['cash']:<10}{sc}")
    con.close()


if __name__ == "__main__":
    main()
