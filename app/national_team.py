"""国家队/大资金宽基ETF放量异动监控线程。

盯盘主循环（__main__._run_monitoring_loop）在交易时段常驻运行时，本线程按固定节奏
（默认 300s）拉取国家队常用宽基 ETF 及其跟踪指数的 5 分钟 K 线，识别「放量急拉 +
跟踪指数不跟随（背离）」的干预指纹，命中后经 Server酱 推送到微信。

判读口径（重要，勿越权）：
  分时 K 线只能坐实「有大资金在低位集中买 ETF」这个行为指纹，证明不了买家身份。
  国家队走一级市场申购 ETF 时，钱直接砸在 ETF 上而非成分股，故 ETF 分钟 K 爆量、
  而同期跟踪指数分钟 K 不爆量，是最具区分度的信号——但险资/公募/量化同样可能造成。
  硬证据 = 盘后 ETF 份额净申购（data/etf_share.duckdb）。本线程只做「疑似」判定，
  并把每次命中落 state/national_team_events.jsonl，供盘后 confirm_share_events()
  与份额增量交叉验证（confirm 入口见 tools/sync_etf_share.py confirm）。
"""
from __future__ import annotations

import json
import logging
import os
import statistics
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from .technical import fetch_historical_kline
from .http_client import serverchan_client

log = logging.getLogger(__name__)

# 国家队常用宽基 ETF + 跟踪指数：(etf, etf_market, etf_name, idx, idx_market, idx_name)
TARGETS = [
    ("510300", "SH", "沪深300ETF", "000300", "SH", "沪深300"),
    ("510050", "SH", "上证50ETF", "000016", "SH", "上证50"),
    ("510500", "SH", "中证500ETF", "000905", "SH", "中证500"),
    ("512100", "SH", "中证1000ETF", "000852", "SH", "中证1000"),
    ("159915", "SZ", "创业板ETF", "399006", "SZ", "创业板指"),
    ("588000", "SH", "科创50ETF", "000688", "SH", "科创50"),
]

# ---- 检测阈值 ----
SURGE_VOL_RATIO = 4.0      # ETF bar 量比阈值（相对前6根5min中位数）
IDX_SURGE_VOL_RATIO = 2.0  # 指数同 bar 量比低于此值 = 指数未放量（背离成立）
UP_BAR_MIN_RET = 0.0       # 急拉 bar 须上涨（%）
POSITION_MAX_CUMRET = 0.5  # 触发时 ETF 当日累计涨幅上限（%），排除追高/高位放量
ALERT_COOLDOWN = 1800      # 同一 ETF 告警冷却（秒）

# ---- 盘后对账 ----
CONFIRM_MIN_DELTA = 5e7    # 净申赎绝对值的噪声下限（0.5 亿份），低于此判「无实质申赎」

# Server酱 标题硬上限（超了接口返回非 0 code，推送失败）
TITLE_MAX = 32


def _vol_ratio(bars: list, i: int, window: int = 6) -> Optional[float]:
    """第 i 根 bar 的成交量 / 前 window 根中位数（量比）。不足或无数据返回 None。"""
    if i < 1:
        return None
    start = max(0, i - window)
    prev = [b.volume for b in bars[start:i] if b.volume]
    if len(prev) < 2:
        return None
    med = statistics.median(prev)
    if not med or med <= 0:
        return None
    vol = bars[i].volume or 0
    if vol <= 0:
        return None
    return vol / med


def detect_surge(etf_bars: list, idx_bars: list, today: str) -> Optional[dict]:
    """从今日 5 分钟 K 线识别「放量急拉 + 指数背离」的干预指纹。

    返回命中的信号 dict（含量比/单bar涨幅/累计涨幅/指数同期量比等），未命中返回 None。
    只考察最近 3 根 bar（约 15 分钟窗口），避免启动时对历史旧 bar 误报。
    """
    etf = [b for b in etf_bars if (b.date or "").startswith(today)]
    idx = [b for b in idx_bars if (b.date or "").startswith(today)]
    if len(etf) < 7 or len(idx) < 7:
        return None

    idx_pos = {b.date: i for i, b in enumerate(idx)}
    open_p = etf[0].open or etf[0].close
    if not open_p or open_p <= 0:
        return None

    for i in range(len(etf) - 1, len(etf) - 4, -1):
        if i < 1:
            break
        bar = etf[i]
        vr = _vol_ratio(etf, i)
        if vr is None or vr < SURGE_VOL_RATIO:
            continue
        prev_close = etf[i - 1].close
        if not prev_close:
            continue
        bar_ret = (bar.close - prev_close) / prev_close * 100
        if bar_ret <= UP_BAR_MIN_RET:
            continue
        cum_ret = (bar.close - open_p) / open_p * 100
        if cum_ret > POSITION_MAX_CUMRET:
            continue

        j = idx_pos.get(bar.date)
        if j is None or j < 1:
            continue
        ivr = _vol_ratio(idx, j)
        # 指数同期跟着放量 → 是普涨，不是「只砸 ETF」的国家队独买
        if ivr is None or ivr >= IDX_SURGE_VOL_RATIO:
            continue
        idx_prev_close = idx[j - 1].close
        ibar_ret = (
            (idx[j].close - idx_prev_close) / idx_prev_close * 100
            if idx_prev_close else 0.0
        )

        return {
            "ts": bar.date[11:16],
            "vol_ratio": vr,
            "bar_ret": bar_ret,
            "cum_ret": cum_ret,
            "close": bar.close,
            "idx_vol_ratio": ivr,
            "idx_bar_ret": ibar_ret,
        }
    return None


# ---------------------------------------------------------------- 推送

def _serverchan_send(title: str, content: str) -> bool:
    """Server酱 推送（标题硬截断 32 字，正文 markdown）。无 key / 失败返回 False。"""
    sendkey = os.environ.get("SCT_SENDKEY")
    if not sendkey:
        log.debug("未配置 SCT_SENDKEY，跳过推送")
        return False
    title = title[:TITLE_MAX]
    try:
        # serverchan_client 已配置 base_url，此处必须用相对路径，否则会拼成
        # https://sctapi.ftqq.comhttps://... 导致 DNS 解析失败
        url = f"/{sendkey}.send"
        resp = serverchan_client.post(url, data={"title": title, "desp": content})
        ok = bool(resp and resp.status_code == 200 and resp.json().get("code") == 0)
        if not ok:
            log.warning("推送失败（可能超字数/额度）")
        return ok
    except Exception as e:
        log.error(f"推送异常: {e}")
        return False


# ---------------------------------------------------------------- 盘后对账

def _fmt_yi(shares: float) -> str:
    return f"{shares / 1e8:+.2f}亿份"


def _load_events(days: int) -> list[dict]:
    """读 state/national_team_events.jsonl 中最近 days 自然日的事件（升序）。"""
    state_dir = Path(__file__).resolve().parent.parent / "state"
    path = state_dir / "national_team_events.jsonl"
    if not path.exists():
        return []
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                fired = (ev.get("fired_at") or "")[:10]
                if fired and fired >= cutoff:
                    out.append(ev)
    except Exception as e:
        log.warning(f"读国家队事件日志失败: {e}")
    return out


def _find_delta(etf_share_local, code: str, event_date: str):
    """返回该 ETF 在 event_date（YYYYMMDD）当日的 (delta, prev_shares)；无该日数据返回 (None, None)。"""
    ns = etf_share_local.net_subscribe(code, days=15)
    if not ns:
        return None, None
    for stat_date, _prev, _shares, delta in ns:
        if stat_date == event_date and delta is not None:
            return delta, _prev
    return None, None


def confirm_share_events(days: int = 3, push: bool = False) -> str:
    """盘后对账：把分时爆量事件与当日份额净申赎交叉，判定「一级市场申购」假说是否成立。

    返回 Markdown 报告；push=True 时同步推到微信。沪市份额约 17:30 后公布（可当晚确认），
    深市（159915）T+1，当日事件若数据未发布会标注「待确认」，次日再跑即能对上。
    """
    from . import etf_share_local

    events = _load_events(days)
    if not events:
        msg = "ℹ️ 近几日无国家队分时异动事件，无需对账。"
        if push:
            _serverchan_send("🧾国家队ETF份额对账", msg)
        return msg

    # 按 (code, 事件日期) 去重，保留量比最强的一条指纹
    groups: dict[tuple[str, str], dict] = {}
    for ev in events:
        code = ev.get("code", "")
        fired_date = (ev.get("fired_at") or "")[:10]
        key = (code, fired_date)
        cur = groups.get(key)
        if cur is None or ev.get("vol_ratio", 0) > cur.get("vol_ratio", 0):
            groups[key] = ev

    lines = ["# 🧾 国家队ETF异动 · 盘后份额对账", ""]
    for (code, fired_date), ev in sorted(groups.items()):
        name = ev.get("name", code)
        idx_name = ev.get("idx_name", "")
        ts = ev.get("ts", "")
        vol_ratio = ev.get("vol_ratio")
        vr_str = f"{vol_ratio:.0f}x" if isinstance(vol_ratio, (int, float)) else "?"

        event_date = fired_date.replace("-", "")
        delta, prev = _find_delta(etf_share_local, code, event_date)

        lines.append(f"### {name}({code})  {fired_date} {ts}")
        lines.append(f"- 分时指纹：量比 {vr_str}（{idx_name}同期未放量）")
        if delta is None:
            lines.append("- 份额对账：⏳ 数据未发布（沪市约17:30后 / 深市T+1）")
        elif delta > CONFIRM_MIN_DELTA:
            lines.append(f"- 份额对账：✅ 净申购 **{_fmt_yi(delta)}**（确认一级市场买入）")
        elif delta < -CONFIRM_MIN_DELTA:
            lines.append(f"- 份额对账：❌ 净赎回 **{_fmt_yi(delta)}**（证伪：份额反而减少）")
        else:
            lines.append(f"- 份额对账：➖ 无实质申赎（{_fmt_yi(delta)}，二级市场交易为主）")
        lines.append("")

    lines.append("> 口径：净申赎 = 当日份额 − 上日份额；>0 净申购、<0 净赎回。")
    report = "\n".join(lines)

    if push:
        _serverchan_send("🧾国家队ETF份额对账", report)
    return report


# ---------------------------------------------------------------- 线程

class NationalTeamMonitorThread(threading.Thread):
    """国家队宽基 ETF 放量异动监控线程（daemon，随盯盘主循环启停）。"""

    def __init__(self, interval: int = 300, enable_push: bool = True, sessions=None):
        """
        Args:
            interval: 扫描间隔（秒），默认 300（对齐 5 分钟 bar）。
            enable_push: 是否启用微信推送（Server酱）。
            sessions: 交易时段配置（用于收盘后停止扫描）。
        """
        super().__init__(daemon=True, name="NationalTeamMonitor")
        self._interval = max(60, int(interval))
        self._enable_push = enable_push
        self._sessions = sessions
        self._running = False
        self._stop_event = threading.Event()
        self._last_alert_ts: dict[str, float] = {}

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        log.info(f"国家队监控线程启动，扫描间隔: {self._interval}秒")
        self._running = True
        super().start()

    def stop(self) -> None:
        log.info("国家队监控线程停止中...")
        self._running = False
        self._stop_event.set()
        self.join(timeout=self._interval + 5)

    def run(self) -> None:
        while self._running:
            try:
                self._scan()
            except Exception as e:
                log.error(f"国家队监控扫描失败: {e}")
            self._stop_event.wait(self._interval)
        log.info("国家队监控线程已停止")

    def _scan(self) -> None:
        if self._sessions:
            from .helpers import is_trading_time
            in_trading, _reason = is_trading_time(datetime.now(), self._sessions)
            if not in_trading:
                return

        today = datetime.now().strftime("%Y-%m-%d")
        fired: list[dict] = []
        for etf_code, etf_mkt, etf_name, idx_code, idx_mkt, idx_name in TARGETS:
            # 冷却：同一 ETF 30 分钟内不重复告警
            last = self._last_alert_ts.get(etf_code, 0.0)
            if time.time() - last < ALERT_COOLDOWN:
                continue

            etf_bars = self._fetch(etf_code, etf_mkt)
            idx_bars = self._fetch(idx_code, idx_mkt)
            if not etf_bars or not idx_bars:
                continue

            sig = detect_surge(etf_bars, idx_bars, today)
            if not sig:
                continue

            sig.update({
                "code": etf_code,
                "name": etf_name,
                "idx_code": idx_code,
                "idx_name": idx_name,
            })
            fired.append(sig)
            self._last_alert_ts[etf_code] = time.time()

        if fired:
            self._log_events(fired)
            if self._enable_push:
                self._push(fired)

    def _fetch(self, code: str, market: str):
        """拉取 5 分钟 K 线（命中 min5_local 缓存则零远端请求），逐只 0.3s 限速。"""
        try:
            time.sleep(0.3)
            return fetch_historical_kline(code, market, days=2, scale=5)
        except Exception as e:
            log.warning(f"国家队监控 K线获取失败 {code}: {e}")
            return None

    def _log_events(self, signals: list[dict]) -> None:
        """把命中事件追加到 state/national_team_events.jsonl（供盘后份额交叉验证），
        并同步写入盘中信号日志 state/intraday_alerts.jsonl（category=宽基放量）。"""
        try:
            state_dir = Path(__file__).resolve().parent.parent / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            path = state_dir / "national_team_events.jsonl"
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8") as f:
                for s in signals:
                    f.write(json.dumps({**s, "fired_at": stamp}, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warning(f"写国家队事件日志失败: {e}")
        self._record_journal(signals)

    def _record_journal(self, signals: list[dict]) -> None:
        """同步写盘中信号日志（供 intraday-alerts skill 回查，微信推送额度用光时也不丢）。"""
        try:
            from . import alert_journal
        except Exception as e:
            log.warning(f"加载盘中信号日志模块失败: {e}")
            return
        for s in signals:
            try:
                alert_journal.record(
                    s.get("code", ""),
                    s.get("name", ""),
                    "宽基放量",
                    "bull",
                    (
                        f"宽基ETF放量 {s['vol_ratio']:.0f}x 单bar {s['bar_ret']:+.2f}% "
                        f"累计 {s['cum_ret']:+.2f}%；{s['idx_name']}同期量比 "
                        f"{s['idx_vol_ratio']:.1f}x（指数未放量→ETF独买）"
                    ),
                    price=s.get("close"),
                    change_pct=s.get("cum_ret"),
                    extra={
                        "bar_ts": s.get("ts"),
                        "vol_ratio": round(s.get("vol_ratio", 0), 2),
                        "bar_ret": round(s.get("bar_ret", 0), 3),
                        "cum_ret": round(s.get("cum_ret", 0), 3),
                        "idx_code": s.get("idx_code"),
                        "idx_name": s.get("idx_name"),
                        "idx_vol_ratio": round(s.get("idx_vol_ratio", 0), 2),
                        "idx_bar_ret": round(s.get("idx_bar_ret", 0), 3),
                    },
                    # 线程自身已有 30 分钟/只冷却，这里不再节流（同一轮多只 ETF 互不冲突）
                    dedup_sec=0,
                )
            except Exception as e:
                log.warning(f"写宽基放量到盘中信号日志失败 {s.get('code', '')}: {e}")

    def _push(self, signals: list[dict]) -> None:
        """推送到微信（Server酱）。标题硬截断到 32 字，正文用 markdown。"""
        now_str = datetime.now().strftime("%m-%d %H:%M")
        if len(signals) == 1:
            title = f"🚨宽基ETF放量 {signals[0]['name']}"
        else:
            title = f"🚨宽基ETF放量 {len(signals)}只"

        lines = ["# 🚨 宽基ETF放量异动（疑似大资金/国家队扫货）\n", f"扫描 {now_str}\n"]
        for s in signals:
            lines.append(
                f"- **{s['name']}({s['code']})** {s['ts']} 量比{s['vol_ratio']:.0f}x "
                f"单bar {s['bar_ret']:+.2f}% 累计 {s['cum_ret']:+.2f}%"
            )
            lines.append(
                f"  > {s['idx_name']}同期量比 {s['idx_vol_ratio']:.1f}x（无放量）→ ETF背离指数"
            )
        lines.append("")
        lines.append("> 分时只能确认「大资金买ETF」，硬证据=盘后份额净申购。")
        content = "\n".join(lines)

        if _serverchan_send(title, content):
            log.info(f"国家队监控推送成功: {len(signals)}只ETF")
