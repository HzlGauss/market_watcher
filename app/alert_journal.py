"""盘中信号日志：把容易被滚动刷屏冲掉的提醒落到本地，供事后查询/复盘。

记录到 ``state/intraday_alerts.jsonl``（append-only，按天累积）：

- 资金流转向（主力净流入符号翻转）
- 峰谷折返（自日内高点回落 / 低点回流）
- 量价背离（拉升出货 / 打压吸筹）
- 加减仓（日K周期阶段信号，盯盘线程与 scan_position 共用）
- 分时资金形态（1 分钟资金流路径形态）
- 宽基放量（国家队/大资金宽基 ETF 放量异动，NationalTeamMonitorThread 写入）

同一 (代码, 类别, 方向) 在 dedup_sec 内只记一次，避免同一信号每轮扫描刷屏。
查询走 ``.claude/skills/intraday-alerts/query_intraday_alerts.py``。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.utils import log

_STATE_DIR = Path(__file__).resolve().parent.parent / "state"
_JOURNAL = _STATE_DIR / "intraday_alerts.jsonl"

_lock = threading.Lock()
# (code, category, direction) -> 最近一次 event_ts，用于节流
_recent: dict[tuple[str, str, str], float] = {}
_recent_date = ""

_DEFAULT_DEDUP_SEC = 300.0


def _date_of(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _load_recent(date: str) -> None:
    """加载当日已落库事件的最近时间戳，供跨进程（如 scan_position）节流。"""
    global _recent, _recent_date
    _recent = {}
    _recent_date = date
    if not _JOURNAL.exists():
        return
    try:
        with open(_JOURNAL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("date") != date:
                    continue
                key = (rec.get("code", ""), rec.get("category", ""), rec.get("direction", ""))
                ts = rec.get("event_ts")
                if isinstance(ts, (int, float)):
                    _recent[key] = max(_recent.get(key, 0.0), float(ts))
    except Exception as e:
        log.debug(f"读取盘中信号日志失败: {e}")


def record(
    code: str,
    name: str,
    category: str,
    direction: str,
    message: str,
    *,
    price: Optional[float] = None,
    change_pct: Optional[float] = None,
    main_net: Optional[float] = None,
    main_pct: Optional[float] = None,
    amount: Optional[float] = None,
    extra: Optional[dict] = None,
    dedup_sec: float = _DEFAULT_DEDUP_SEC,
) -> bool:
    """记录一条盘中信号。被节流跳过时返回 False。

    Args:
        category: 资金流转向 / 峰谷折返 / 量价背离 / 加减仓 / 分时资金形态 / 宽基放量
        direction: bull（偏多/加仓） / bear（偏空/减仓）
        extra: 类别相关的附加字段（如加减仓的挂单区间、阶段、置信度）
    """
    now = time.time()
    date = _date_of(now)
    key = (code, category, direction)
    global _recent_date
    with _lock:
        if _recent_date != date:
            _load_recent(date)
        if dedup_sec > 0 and now - _recent.get(key, 0.0) < dedup_sec:
            return False
        _recent[key] = now

        rec = {
            "event_ts": round(now, 3),
            "date": date,
            "time": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "code": code,
            "name": name,
            "category": category,
            "direction": direction,
            "message": message,
        }
        if price is not None:
            rec["price"] = round(price, 4)
        if change_pct is not None:
            rec["change_pct"] = round(change_pct, 3)
        if main_net is not None:
            rec["main_net"] = round(main_net, 2)
        if main_pct is not None:
            rec["main_pct"] = round(main_pct, 3)
        if amount is not None:
            rec["amount"] = round(amount, 2)
        if extra:
            rec["extra"] = extra

        try:
            _STATE_DIR.mkdir(parents=True, exist_ok=True)
            with open(_JOURNAL, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warning(f"写盘中信号日志失败: {e}")
            return False
    return True


def _norm_time(t: object) -> str:
    """'9:35' / '09:35:12' → '09:35:00' / '09:35:12'，便于字符串比较。"""
    try:
        parts = [int(x) for x in str(t).split(":")]
    except (TypeError, ValueError):
        return "99:99:99"
    while len(parts) < 3:
        parts.append(0)
    return f"{parts[0]:02d}:{parts[1]:02d}:{parts[2]:02d}"


def load_day(
    date_str: str,
    *,
    codes: Optional[set[str]] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> list[dict]:
    """读某日盘中信号日志，按时间升序返回。

    Args:
        codes: 只保留这些代码（如复盘的重点持仓）；None 表示不过滤。
        since / until: 'HH:MM[:SS]' 时间窗（含边界），用于午间看上午、收盘看全天。
    """
    if not _JOURNAL.exists():
        return []
    lo = _norm_time(since) if since else ""
    hi = _norm_time(until) if until else "99:99:99"
    out = []
    try:
        with open(_JOURNAL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("date") != date_str:
                    continue
                if codes is not None and rec.get("code") not in codes:
                    continue
                t = _norm_time(rec.get("time", ""))
                if t < lo or t > hi:
                    continue
                rec["_time"] = t
                out.append(rec)
    except Exception as e:
        log.debug(f"读取盘中信号日志失败: {e}")
        return []
    out.sort(key=lambda r: r.get("event_ts") or 0)
    return out


def record_alerts(alerts, quote_map: dict) -> int:
    """把 analyzer 产出的高优先级资金流事件落库（转向/峰谷折返/量价背离）。

    Alert.journal_events 由 app/analyzer.py 填充，形如
    ``{"category": "资金流转向", "direction": "bull", "message": "..."}``。
    返回实际写入条数。
    """
    written = 0
    for a in alerts or []:
        events = getattr(a, "journal_events", None) or []
        if not events:
            continue
        q = quote_map.get(a.code)
        main_net = getattr(q, "main_net_inflow", None) if q else None
        amount = getattr(q, "amount", None) if q else None
        main_pct = (main_net / amount * 100) if (main_net is not None and amount) else None
        for ev in events:
            ok = record(
                a.code,
                a.name,
                ev.get("category", "资金流异动"),
                ev.get("direction", ""),
                ev.get("message", ""),
                price=getattr(q, "price", None) if q else None,
                change_pct=getattr(q, "change_pct", None) if q else None,
                main_net=main_net,
                main_pct=main_pct,
                amount=amount,
                dedup_sec=_DEFAULT_DEDUP_SEC,
            )
            written += 1 if ok else 0
    return written


def record_flow_path_alerts(codes, quote_map: Optional[dict] = None,
                            dedup_sec: float = 1800.0) -> int:
    """分时资金形态提醒（冲高派发 / 翻正回流 / 尾盘回流未翻正）→ 日志。

    用本地 1 分钟资金流序列计算路径特征（app.flow_shape），仅在出现明确形态时落库；
    category = "分时资金形态"，direction 按 偏空→bear / 偏多→bull / 中性→neutral。
    同一 (代码, 类别, 方向) 在 dedup_sec 内只记一次。返回实际写入条数。
    """
    try:
        from app import flow_shape as FS
    except Exception:
        return 0
    written = 0
    for item in codes or []:
        if isinstance(item, (tuple, list)):
            code = str(item[0] or "").strip()
            name = str(item[1] or "").strip() if len(item) > 1 else ""
        else:
            code, name = str(item or "").strip(), ""
        if not code:
            continue
        try:
            series = FS.read_series(code)
            if not series:
                continue
            shape = FS.compute_shape(series, session=FS.guess_session(series[-1]["ts"]))
            sig = FS.classify_shape_signal(shape, shape.get("last_main"))
            if not sig:
                continue
            direction_text, reason = sig
            direction = {"偏空": "bear", "偏多": "bull"}.get(direction_text, "neutral")
            q = (quote_map or {}).get(code)
            q_name = name or (getattr(q, "name", "") if q is not None else "")
            ok = record(
                code, q_name, "分时资金形态", direction, reason,
                price=getattr(q, "price", None) if q is not None else None,
                change_pct=getattr(q, "change_pct", None) if q is not None else None,
                main_net=shape.get("last_main"),
                extra={
                    "peak_giveback": shape.get("peak_giveback"),
                    "trough_recovery": shape.get("trough_recovery"),
                    "tail_delta": shape.get("tail_delta"),
                    "last30_delta": shape.get("last30_delta"),
                    "turns": shape.get("turns"),
                },
                dedup_sec=dedup_sec,
            )
            written += 1 if ok else 0
        except Exception:
            continue
    return written


def record_position_signals(signals, dedup_sec: float = 1800.0) -> int:
    """把加减仓信号（PositionSignal）落库。返回实际写入条数。

    direction 映射：add→bull / reduce→bear / hold→hold（继续持有·暂缓卖出）/
    defer_add→defer_add（暂缓加仓）；后两者不是方向性买卖信号，不进统一回测的方向胜率。
    """
    written = 0
    _DIR = {
        "add": "bull",
        "reduce": "bear",
        "hold": "hold",
        "defer_add": "defer_add",
    }
    _SIDE = {
        "add": "加仓",
        "reduce": "减仓",
        "hold": "暂缓卖出",
        "defer_add": "暂缓加仓",
    }
    for s in signals or []:
        action = getattr(s, "action", "") or "reduce"
        direction = _DIR.get(action, "bear")
        side = _SIDE.get(action, "减仓")
        kl_state = getattr(s, "key_level_state", "") or ""
        kl_label = getattr(s, "key_level_label", "") or ""
        parts = [f"{getattr(s, 'action_label', side)}  阶段[{getattr(s, 'stage', '')}]",
                 f"现价 {float(getattr(s, 'price', 0) or 0):.2f}",
                 f"置信{getattr(s, 'confidence_label', '')}({getattr(s, 'confidence', '')}%)"]
        if kl_label:
            parts.append(f"关键位[{kl_label}]")
        low = getattr(s, "suggested_low", 0) or 0
        high = getattr(s, "suggested_high", 0) or 0
        sugg = getattr(s, "suggested_price", 0) or 0
        if action in ("add", "reduce"):
            if high > low > 0:
                parts.append(f"建议{side}挂单区间 {low:.2f}~{high:.2f}")
            elif sugg > 0:
                parts.append(f"建议{side}挂单价 {sugg:.2f}")
        reasons = getattr(s, "reasons", None) or []
        if reasons:
            parts.append("；".join(str(r) for r in reasons[:3]))
        ok = record(
            s.code,
            s.name,
            "加减仓",
            direction,
            "  ".join(parts),
            price=getattr(s, "price", None),
            extra={
                "action": action,
                "stage": getattr(s, "stage", ""),
                "confidence": getattr(s, "confidence", None),
                "suggested_price": sugg,
                "suggested_low": low,
                "suggested_high": high,
                "regime": getattr(s, "regime", ""),
                "key_level_state": kl_state,
                "key_level_label": kl_label,
                "key_level_level": getattr(s, "key_level_level", None),
                "key_level_stance": getattr(s, "key_level_stance", ""),
                "key_level_override": getattr(s, "key_level_override", False),
            },
            dedup_sec=dedup_sec,
        )
        written += 1 if ok else 0
    return written
