# -*- coding: utf-8 -*-
"""翻倍股启动前筛选（本地 DuckDB + 风险警示闸门）。

按回测验证过的三层闸门筛「翻倍股启动前」候选：
  ① 技术闸门(抬翻倍率)  微盘<20亿 + 距1年高点回撤>40% + 上市2-5年(可选关)
  ② 基本面闸门(压暴雷)  净利为正且同比加速 或 净利转正
  ③ 合成甜点 = ①∩②

风险警示闸门（2026-12-17 新增，防 *ST/欺诈发行类漏网）：
  a) 名称用腾讯实时快照刷新（本地库 dim_symbol 名称会滞后，688130 改 *ST晶华 后仍显示旧名）
  b) 同花顺公告(近365天，all + 重大事项 eq-f1002 双扫)+分时新闻(20条) 关键词核验：
     命中 硬风险(立案/处罚/退市/欺诈发行…) 剔除并标 ⛔，
     命中 软风险(警示函/问询函/诉讼/会计差错…) 标 ⚠️
  c) 「转正」类强制标「转正核扣非」
  网络不可用/无 HITHINK_FINANCE_API_KEY 时自动降级为本地旧名并打警告；--no-verify 可显式跳过。

结论来源见 memory/doubling-stock-prelaunch-signals.md。本地核心读 data/market.duckdb。
用法：py .claude/skills/doubling-stock/scan_doubling.py [数量] [--no-age] [--include-st] [--no-verify]
"""
import argparse
import re
import sys
import urllib.request
from pathlib import Path

import duckdb

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 定位项目根目录（skills/doubling-stock 上三级），供风险核验复用 app.hithink / .env
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 硬风险：命中即从 Tier A 剔除、Tier B 标 ⛔
_RISK_HARD = (
    "退市风险警示", "退市警示", "强制退市", "终止上市", "暂停上市", "重大违法",
    "欺诈发行", "财务造假", "立案", "行政处罚", "事先告知书", "涉嫌犯罪", "移送公安",
    "被实施风险警示", "其他风险警示",
)
# 软风险：标 ⚠️ 提示人工复核
_RISK_SOFT = (
    "警示函", "监管措施", "监管工作函", "问询函", "关注函", "会计差错",
    "保留意见", "无法表示意见", "否定意见", "诉讼", "仲裁", "冻结",
    "失信", "被执行人", "违规",
)


def _tx_prefix(ticker: str) -> str:
    """6 位代码 → 腾讯行情前缀（sh/sz/bj）。"""
    if ticker.startswith(("92", "43", "83", "87")):
        return "bj"
    if ticker.startswith(("60", "68")):
        return "sh"
    return "sz"


def refresh_names(tickers) -> dict:
    """腾讯实时快照批量取最新简称（每批 60 只），防本地库名称滞后。失败返回 {}。"""
    out: dict = {}
    tickers = sorted(set(tickers))
    for i in range(0, len(tickers), 60):
        batch = tickers[i:i + 60]
        q = ",".join(f"{_tx_prefix(t)}{t}" for t in batch)
        try:
            req = urllib.request.Request(
                f"https://qt.gtimg.cn/q={q}",
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                text = resp.read().decode("gbk", errors="replace")
            for m in re.finditer(r'v_\w+="([^"]*)"', text):
                parts = m.group(1).split("~")
                if len(parts) > 2 and parts[2] and parts[1]:
                    out[parts[2]] = parts[1].strip()
        except Exception:
            continue
    return out


def _hits(text: str, kws) -> list:
    return [k for k in kws if k in text]


def _mentions(line: str, ticker: str, name: str) -> bool:
    """新闻标题是否指向该标的（防「全市场立案」类泛文章误伤）。"""
    base = name.replace("*", "").replace("ST", "").strip()
    if ticker in line or (name and name in line) or (base and base in line):
        return True
    return False


def check_risk(cand_tickers: list, name_map: dict):
    """同花顺公告(近365天)+分时新闻(20条) 风险关键词核验。

    返回 {ticker: {"n": 抓取条数, "hard": [..], "soft": [..], "samples": [..]}}；
    接口整体不可用（无 key / 全失败）返回 None。
    """
    try:
        from app.utils import load_env
        load_env(_ROOT)
        from app import hithink
    except Exception:
        return None
    if not hithink._api_key():
        return None

    res: dict = {}
    fetched_any = False
    for t in cand_tickers:
        name = name_map.get(t, "")
        if "退" in name:  # 退市整理期简称（如「萃华退」），接口已无此代码，直接判硬风险
            res[t] = {"n": 0, "hard": ["退市整理(简称含退)"], "soft": [], "samples": [f"[名称] 实时简称={name}"]}
            continue
        lines: list = []  # (text, is_notice)
        try:
            notice_map: dict = {}
            # all 防漏 + 重大事项(eq-f1002) 单独扫：琐碎公告可能把历史风险公告挤出前 20 条窗口
            for classify in ("all", "eq-f1002"):
                for it in hithink.fetch_news_notice_list(
                        t, limit=20, classify=classify, max_pages=1, since_days=365):
                    key = str(it.get("seq") or it.get("title") or "")
                    notice_map.setdefault(key, it)
            fetched_any = fetched_any or bool(notice_map)
            for it in notice_map.values():
                lines.append((f"[公告] {str(it.get('date', ''))[:10]} {str(it.get('title', '')).strip()}", True))
        except Exception:
            pass
        try:
            news = hithink.fetch_news_stock_timeline(t, size=20)
            fetched_any = fetched_any or bool(news)
            for it in news:
                lines.append((f"[新闻] {str(it.get('title', '')).strip()}", False))
        except Exception:
            pass
        hard, soft = set(), set()
        samples: list = []
        for text, is_notice in lines:
            # 公告逐条权威；新闻需标题点名该标的，避免泛市场文章误伤
            if not is_notice and not _mentions(text, t, name):
                continue
            h = _hits(text, _RISK_HARD)
            s = _hits(text, _RISK_SOFT)
            if h or s:
                hard.update(h)
                soft.update(s)
                if len(samples) < 3:
                    samples.append(text[:110])
        res[t] = {"n": len(lines), "hard": sorted(hard), "soft": sorted(soft), "samples": samples}
    return res if fetched_any else None


def build_tables(con: duckdb.DuckDBPyConnection) -> None:
    # 1) 市值(亿) = 最新股东权益合计 × 最新 PB(MRQ)
    con.execute(
        """
        CREATE TEMP TABLE cap AS
        SELECT vb.thscode, vb.holder_equity_total * vd.pb_mrq / 1e8 AS cap_yi
        FROM (SELECT thscode, holder_equity_total FROM fin_balance
              QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY period_end DESC) = 1) vb
        JOIN (SELECT thscode, pb_mrq FROM valuation_daily
              QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY trade_date DESC) = 1) vd
          USING (thscode)
        WHERE vb.holder_equity_total > 0 AND vd.pb_mrq > 0
        """
    )
    # 2) 回撤(距 260 日高点) + 首根K线日(上市代理) + 交易日数
    con.execute(
        """
        CREATE TEMP TABLE dd AS
        WITH hist AS (SELECT thscode, min(date) first_date, max(date) last_date, count(*) ndays
                      FROM v_daily_qfq WHERE close > 0 GROUP BY thscode),
        last AS (SELECT thscode, close cq FROM v_daily_qfq WHERE close > 0
                 QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY date DESC) = 1)
        SELECT l.thscode, l.cq, h.first_date, h.ndays,
               l.cq / (SELECT max(close) FROM v_daily_qfq WHERE thscode = l.thscode
                       AND date > h.last_date - INTERVAL 260 DAY AND close > 0) - 1 AS dd
        FROM last l JOIN hist h USING (thscode)
        """
    )
    # 3) 净利同比 + 加速：动态取每只票最新报告期，同比 = 去年同期，加速 = 同比高于上一报告期
    con.execute(
        """
        CREATE TEMP TABLE rep AS
        SELECT thscode, fiscal_year, fiscal_period, period_end, parent_holder_net_profit np
        FROM fin_income WHERE parent_holder_net_profit IS NOT NULL
        """
    )
    con.execute(
        """
        CREATE TEMP TABLE fin AS
        WITH cur AS (SELECT thscode, fiscal_year, fiscal_period, np FROM rep
                     QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY period_end DESC) = 1),
        yoy AS (SELECT c.thscode, c.np, p.np np_ly, c.np / nullif(p.np, 0) - 1 yoy
                FROM cur c LEFT JOIN rep p
                  ON p.thscode = c.thscode AND p.fiscal_year = c.fiscal_year - 1
                 AND p.fiscal_period = c.fiscal_period),
        prev AS (SELECT thscode, fiscal_year, fiscal_period, np FROM rep
                 QUALIFY row_number() OVER (PARTITION BY thscode ORDER BY period_end DESC) = 2),
        yoy_prev AS (SELECT pr.thscode, pr.np / nullif(pr2.np, 0) - 1 yoy_prev
                     FROM prev pr LEFT JOIN rep pr2
                       ON pr2.thscode = pr.thscode AND pr2.fiscal_year = pr.fiscal_year - 1
                      AND pr2.fiscal_period = pr.fiscal_period)
        SELECT y.thscode, y.np, y.np_ly, y.yoy, v.yoy_prev
        FROM yoy y LEFT JOIN yoy_prev v USING (thscode)
        """
    )
    # 4) 合并 + 分类 + ST 标记
    con.execute(
        """
        CREATE TEMP TABLE cand AS
        SELECT d.thscode, d.ticker, d.name, c.cap_yi, p.cq, p.dd, p.first_date, p.ndays,
               f.np, f.np_ly, f.yoy, f.yoy_prev,
               CASE
                 WHEN f.np IS NULL OR f.np_ly IS NULL THEN '无数据'
                 WHEN f.np <= 0 THEN '亏损'
                 WHEN f.np_ly < 0 THEN '转正'
                 WHEN f.yoy <= 0 THEN '负增长'
                 WHEN f.yoy_prev IS NOT NULL AND f.yoy > f.yoy_prev THEN '加速'
                 ELSE '正增长'
               END AS kind,
               CASE WHEN d.name LIKE '%ST%' THEN 'ST' ELSE '' END AS st
        FROM dim_symbol d
        JOIN cap c ON c.thscode = d.thscode
        JOIN dd p ON p.thscode = d.thscode
        LEFT JOIN fin f ON f.thscode = d.thscode
        WHERE d.asset_type = 'a-share'
        """
    )


def fmt_yoy(kind: str, yoy: float) -> str:
    if kind == "转正":
        return "转正"
    if kind in ("无数据", "亏损"):
        return "—"
    return f"{yoy*100:.1f}" if yoy is not None else "—"


def _risk_tag(tk, risk):
    """返回 (⛔/⚠️/空, 详情)。"""
    if not risk:
        return "", ""
    r = risk.get(tk)
    if not r:
        return "", ""
    if r["hard"]:
        return "⛔", "硬风险:" + ",".join(r["hard"])
    if r["soft"]:
        return "⚠️", "软风险:" + ",".join(r["soft"])
    return "", ""


def show(con, title, where, limit, risk, name_map, verify, exclude_st=False):
    rows = con.execute(
        f"""SELECT ticker, name, st, round(cap_yi,1), round(dd*100,1), kind, yoy,
                   strftime(first_date,'%Y-%m-%d') FROM cand
            WHERE {where} ORDER BY cap_yi"""
    ).fetchall()
    n_all = len(rows)
    n_hard = 0
    kept = []
    for tk, nm, st, cap, dd, kind, yoy, fd in rows:
        nm = name_map.get(tk) or nm
        if "ST" in nm.upper():
            st = "ST"
        if verify and risk and risk.get(tk, {}).get("hard"):
            n_hard += 1
            continue  # 硬风险剔除
        if "退" in nm:
            n_hard += 1
            continue  # 退市整理期简称（离线兜底，未核验也剔除）
        if exclude_st and st == "ST":
            continue  # 刷新后名称为 ST 也剔除（覆盖本地库旧名漏网）
        kept.append((tk, nm, st, cap, dd, kind, yoy, fd))
    rows = kept[:limit]
    extra = f"，风险核验剔除 {n_hard} 只" if n_hard else ""
    print(f"\n### {title}  （共 {n_all} 只{extra}，列前 {min(len(rows), n_all - n_hard)}）")
    if not rows:
        print("  （无候选）")
        return
    print(f"{'代码':<8}{'名称':<10}{'ST':<3}{'市值亿':>7}{'回撤%':>8}{'状态':<6}{'净利同比%':>9}{'上市日':>11}  风险/标注")
    for tk, nm, st, cap, dd, kind, yoy, fd in rows:
        yoy_s = fmt_yoy(kind, yoy)
        tags = []
        if kind == "转正":
            tags.append("转正核扣非")
        if kind == "加速" and yoy is not None and yoy > 3.0:
            tags.append("低基")
        rtag, rdetail = _risk_tag(tk, risk)
        if rtag:
            tags.append(f"{rtag}{rdetail}")
        print(f"{tk:<8}{nm:<10}{st:<3}{cap:>7.1f}{dd:>8.1f}{kind:<6}{yoy_s:>9}{fd:>11}  {' '.join(tags)}")


def main():
    ap = argparse.ArgumentParser(description="翻倍股启动前筛选（本地 DuckDB + 风险警示闸门）")
    ap.add_argument("limit", nargs="?", type=int, default=50, help="输出数量（默认 50）")
    ap.add_argument("--no-age", action="store_true", help="去掉「上市2-5年」门槛（Tier B，会混入 ST 老壳股）")
    ap.add_argument("--include-st", action="store_true", help="Tier A 也纳入 ST（默认剔除）")
    ap.add_argument("--no-verify", action="store_true", help="跳过联网风险核验（仅凭本地旧名+旧财务，漏网风险自负）")
    args = ap.parse_args()

    con = duckdb.connect("data/market.duckdb", read_only=True)
    build_tables(con)

    gate_fund = "kind IN ('加速','转正')"
    gate_tech = "cap_yi < 20 AND dd < -0.4 AND ndays >= 200"
    # 上市 2-5 年：按当日滚动窗口（原硬编码日期会随日历漂出窗口）
    gate_age = "first_date BETWEEN CURRENT_DATE - INTERVAL 5 YEAR AND CURRENT_DATE - INTERVAL 2 YEAR"

    if args.include_st:
        tier_a_where = f"{gate_tech} AND {gate_age} AND {gate_fund}"
    else:
        tier_a_where = f"{gate_tech} AND {gate_age} AND {gate_fund} AND st = ''"

    # 候选池（两档并集）→ 刷新实时名称 + 联网风险核验
    cands = con.execute(
        f"""SELECT DISTINCT ticker, name FROM cand
            WHERE ({tier_a_where}) OR ({gate_tech} AND {gate_fund}) ORDER BY ticker"""
    ).fetchall()
    tickers = [r[0] for r in cands]
    name_map = dict(cands)
    # 名称总是尽量刷新（便宜且关键：本地库名称滞后会漏 ST/退市）
    live = refresh_names(tickers)
    if live:
        name_map.update({t: live[t] for t in tickers if t in live})
    else:
        print("[警告] 腾讯实时快照不可达，名称沿用本地库旧名（可能漏 ST/退市）")
    if not args.no_verify:
        risk = check_risk(tickers, name_map)
        verify = risk is not None
        if not verify:
            print("[警告] 风险核验未执行（无 HITHINK_FINANCE_API_KEY 或接口不可达），仅靠刷新名称/本地旧财务，存在漏网风险")
    else:
        risk, verify = None, False
        print("[提示] 已跳过公告/新闻风险核验（--no-verify），仅用过刷新名称判 ST/退市")

    show(con, "Tier A 微盘<20亿+超跌>40%+上市2-5年+盈利加速/转正", tier_a_where, args.limit, risk, name_map,
         verify, exclude_st=not args.include_st)
    show(con, "Tier B 微盘<20亿+超跌>40%+盈利加速/转正（不限上市年，≥1年历史）",
         f"{gate_tech} AND {gate_fund}", args.limit, risk, name_map, verify)

    if verify:
        print("\n=== 风险核验（同花顺公告近365天 + 分时新闻20条，按标题关键词） ===")
        hit = [(t, risk[t]) for t in tickers if risk.get(t, {}).get("hard") or risk.get(t, {}).get("soft")]
        if not hit:
            print("  候选池无命中")
        for t, r in hit:
            nm = name_map.get(t, "")
            lvl = "⛔硬风险" if r["hard"] else "⚠️软风险"
            kw = ",".join(r["hard"] or r["soft"])
            print(f"  {lvl} {t} {nm}: {kw}")
            for s in r["samples"]:
                print(f"      - {s}")

    print("\n=== 微盘<20亿+超跌>40% 的净利状态分布（≥1年历史） ===")
    for r in con.execute(
        f"""SELECT kind, count(*) FROM cand WHERE {gate_tech} GROUP BY 1 ORDER BY 2 DESC"""
    ).fetchall():
        print(f"  {r[0]:<8}{r[1]}")
    print("\n=== 其中 ST（在 加速/转正 里） ===")
    st_names = [
        (tk, name_map.get(tk, nm)) for tk, nm in con.execute(
            f"SELECT ticker, name FROM cand WHERE {gate_tech} AND {gate_fund}"
        ).fetchall()
        if "ST" in name_map.get(tk, nm).upper()
    ]
    print("  ", len(st_names))
    print("\n[提示] 低基 = 净利同比>300%，是去年基数近零的百分比放大，非真成长。ST 集中出现在 Tier B（老壳股保壳转正），「上市2-5年」门槛会自动剔光。「转正核扣非」= 转正可能靠补助/资产处置，须查扣非与经营现金流。名单为初筛，下手前逐只核质地。")


if __name__ == "__main__":
    main()
