"""当日资金流主源路由 —— 粘性主源 + 滞回降级（sticky failover with hysteresis）。

背景：东财 fflow 是 IP 级封禁，且封禁窗口里是「按请求随机失败」；新浪实时五档 /
腾讯分笔重算属于替代口径（3 秒快照法，数值与东财 L2 逐笔差异很大）。如果在多个来源
之间每次请求各自兜底、来回切换，主力净流入数值会无端跳变，还会污染复盘/回测。

设计（一天认一个主源，不频繁切换）：
  - 实时快照主源链：eastmoney → sina_rt
  - 分钟序列回补主源链：eastmoney → tencent_tick
  - 东财「今日不可用」判定 = 连续失败达到阈值（默认 3 次），成功一次即清零 ——
    避免随机断连把主源误判为被封；一旦判定降级，**当日不回切**（偶发解封也忽略），
    次日首次访问时自动重置重新选举。
  - 状态持久化到 `state/flow_primary_source.json`，跨线程/跨进程/重启一致；
    已结束的交易日摘要归档到 `history`，供事后按「当日主源」读取落库序列。

口径提醒：降级到新浪实时/腾讯分笔后，主力净流入的含义已经变了（3 秒快照 vs L2 逐笔），
调用方需用 `source_label` 标注并在告警/复盘里意识到不可与东财历史数值横比。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from app.utils import log

_ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = _ROOT / "state" / "flow_primary_source.json"
FAIL_THRESHOLD = 3
_HISTORY_KEEP = 30

EASTMONEY = "eastmoney"
SINA_RT = "sina_rt"
TENCENT_TICK = "tencent_tick"


class FlowSourceRouter:
    """当日资金流主源状态机（线程安全、可持久化）。"""

    def __init__(self, state_path=None, fail_threshold: int = FAIL_THRESHOLD,
                 today_fn=None):
        self._path = Path(state_path) if state_path else STATE_PATH
        self._fail_threshold = max(1, int(fail_threshold))
        self._today_fn = today_fn or (lambda: date.today())
        self._lock = threading.RLock()
        self._state: Optional[dict] = None
        self._disk_sig = None  # 最近一次读/写盘的文件签名（多进程收敛用）

    # ---- 基础 ----

    def _today_str(self) -> str:
        return self._today_fn().strftime("%Y-%m-%d")

    def _new_state(self, today: str, history: Optional[dict] = None) -> dict:
        return {
            "date": today,
            "eastmoney_demoted": False,
            "eastmoney_fail_streak": 0,
            "since": datetime.now().strftime("%H:%M:%S"),
            "demoted_at": None,
            "rt_primary": EASTMONEY,
            "series_primary": EASTMONEY,
            "preflight_done": False,
            "preflight_ok": None,
            "preflight_at": None,
            "preflight_detail": None,
            "log": [],
            "history": dict(history or {}),
        }

    def _archive(self, st: dict, history: dict) -> None:
        """把旧交易日摘要归档进 history（不保留其逐条 log）。"""
        d = st.get("date")
        if not d:
            return
        history[d] = {
            "eastmoney_demoted": bool(st.get("eastmoney_demoted")),
            "rt_primary": st.get("rt_primary") or EASTMONEY,
            "series_primary": st.get("series_primary") or EASTMONEY,
            "demoted_at": st.get("demoted_at"),
            "preflight_ok": st.get("preflight_ok"),
        }
        # 只保留最近 N 天
        if len(history) > _HISTORY_KEEP:
            for k in sorted(history)[:-_HISTORY_KEEP]:
                history.pop(k, None)

    def _read_disk(self) -> Optional[dict]:
        try:
            if not self._path.exists():
                return None
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _disk_signature(self):
        """状态文件签名 (mtime_ns, size)；文件不存在返回 None。"""
        try:
            s = self._path.stat()
            return (s.st_mtime_ns, s.st_size)
        except Exception:
            return None

    def _write_disk(self, st: dict) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
            self._disk_sig = self._disk_signature()
        except Exception as e:
            log.debug(f"资金流主源状态落盘失败: {e}")

    def _merge_disk_state(self, disk: dict, today: str, history: dict) -> dict:
        merged = self._new_state(today, history)
        merged.update({k: v for k, v in disk.items() if k != "history"})
        merged["history"] = history
        return merged

    def _ensure(self) -> dict:
        """取今日状态（必要时加载/跨日重置/同步其它进程的落盘变化）。调用方需持锁。

        多进程（盯盘主进程 + skill / 回补脚本）共用同一个状态文件：内存状态若与磁盘
        签名不一致，重新读盘合并，保证「另一个进程已降级」能被当前进程立刻看到。
        """
        today = self._today_str()
        sig = self._disk_signature()
        if self._state is not None and self._state.get("date") == today:
            if sig is not None and sig != self._disk_sig:
                disk = self._read_disk()
                if disk and disk.get("date") == today:
                    history = (disk.get("history")
                               if isinstance(disk.get("history"), dict)
                               else dict(self._state.get("history") or {}))
                    self._state = self._merge_disk_state(disk, today, history)
                elif disk and disk.get("date") and disk.get("date") != today:
                    history = dict(self._state.get("history") or {})
                    self._archive(self._state, history)
                    self._state = self._new_state(today, history)
                    self._write_disk(self._state)
                    return self._state
                self._disk_sig = sig
            return self._state

        disk = self._read_disk()
        history: dict = {}
        if disk and isinstance(disk.get("history"), dict):
            history = dict(disk["history"])
        if disk and disk.get("date"):
            if disk["date"] != today:
                self._archive(disk, history)
                self._state = self._new_state(today, history)
                self._write_disk(self._state)
                return self._state
            # 同日：补齐缺失字段后复用
            self._state = self._merge_disk_state(disk, today, history)
            self._disk_sig = sig
            return self._state

        self._state = self._new_state(today, history)
        self._disk_sig = sig
        return self._state

    # ---- 查询 ----

    def state(self) -> dict:
        """今日状态快照（copy）。"""
        with self._lock:
            return json.loads(json.dumps(self._ensure(), ensure_ascii=False))

    def is_eastmoney_demoted(self, day=None) -> bool:
        """某天东财 fflow 是否已被判「当日不可用」（默认今日）。"""
        with self._lock:
            if day is None or (hasattr(day, "strftime") and day.strftime("%Y-%m-%d") == self._today_str()):
                return bool(self._ensure().get("eastmoney_demoted"))
            d = day.strftime("%Y-%m-%d") if hasattr(day, "strftime") else str(day)
            hist = self._ensure().get("history") or {}
            h = hist.get(d)
            return bool(h.get("eastmoney_demoted")) if h else False

    def rt_primary(self) -> str:
        """今日实时快照主源：eastmoney / sina_rt。"""
        with self._lock:
            return self._ensure().get("rt_primary") or EASTMONEY

    def series_primary(self) -> str:
        """今日分钟序列回补主源：eastmoney / tencent_tick。"""
        with self._lock:
            return self._ensure().get("series_primary") or EASTMONEY

    def preferred_series_source(self, day=None) -> Optional[str]:
        """当日已降级时返回分钟序列替代主源（tencent_tick）；未降级/无记录返回 None。"""
        with self._lock:
            st = self._ensure()
            if day is None:
                d = self._today_str()
            else:
                d = day.strftime("%Y-%m-%d") if hasattr(day, "strftime") else str(day)
            if d == self._today_str():
                return TENCENT_TICK if st.get("eastmoney_demoted") else None
            h = (st.get("history") or {}).get(d)
            if h and h.get("eastmoney_demoted"):
                return h.get("series_primary") or TENCENT_TICK
            return None

    def history_for(self, day) -> Optional[dict]:
        """已归档交易日的摘要（东财是否降级、当时主源）；无记录返回 None。"""
        d = day.strftime("%Y-%m-%d") if hasattr(day, "strftime") else str(day)
        with self._lock:
            return ((self._ensure().get("history") or {}).get(d) or None)

    # ---- 状态迁移 ----

    def preflight_done(self) -> bool:
        """今日开盘后 pre-flight 探测是否已有结论（已降级也算已完成）。"""
        with self._lock:
            st = self._ensure()
            return bool(st.get("preflight_done")) or bool(st.get("eastmoney_demoted"))

    def _demote_locked(self, st: dict, reason: str) -> bool:
        """（持锁）把东财判为当日不可用并落盘。若已降级返回 False。"""
        if st.get("eastmoney_demoted"):
            return False
        st["eastmoney_demoted"] = True
        st["rt_primary"] = SINA_RT
        st["series_primary"] = TENCENT_TICK
        st["demoted_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        st.setdefault("log", []).append({
            "ts": st["demoted_at"],
            "from": EASTMONEY,
            "to_rt": SINA_RT,
            "to_series": TENCENT_TICK,
            "reason": reason,
        })
        self._write_disk(st)
        return True

    def demote_eastmoney(self, reason: str = "人工/探测判定不可用") -> bool:
        """立即降级（当日不回切）。返回是否「刚刚降级」。"""
        with self._lock:
            st = self._ensure()
            return self._demote_locked(st, reason)

    def mark_preflight(self, ok: bool, detail: str = "") -> bool:
        """记录开盘后 pre-flight 探测结论；失败则立即降级。返回是否「刚刚降级」。

        与 `record_eastmoney_failure` 的 3 连败滞回不同：pre-flight 是固定参照标的
        开盘后多抽（覆盖 push2/push2delay）后的结论，失败即视为今日东财不可用。
        """
        with self._lock:
            st = self._ensure()
            st["preflight_done"] = True
            st["preflight_ok"] = bool(ok)
            st["preflight_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            st["preflight_detail"] = detail or None
            if ok:
                if not st.get("eastmoney_demoted"):
                    st["eastmoney_fail_streak"] = 0
                self._write_disk(st)
                return False
            if st.get("eastmoney_demoted"):
                self._write_disk(st)
                return False
            return self._demote_locked(st, detail or "pre-flight 探测失败")

    def record_eastmoney_success(self) -> None:
        """东财 fflow 本次成功：清零失败计数（已降级则忽略，当日不回切）。"""
        with self._lock:
            st = self._ensure()
            if st.get("eastmoney_demoted"):
                return
            if st.get("eastmoney_fail_streak"):
                st["eastmoney_fail_streak"] = 0
                self._write_disk(st)

    def record_eastmoney_failure(self) -> bool:
        """东财 fflow 本次失败：累计连续失败，达到阈值则当日降级。返回是否「刚刚降级」。"""
        with self._lock:
            st = self._ensure()
            if st.get("eastmoney_demoted"):
                return False
            st["eastmoney_fail_streak"] = int(st.get("eastmoney_fail_streak") or 0) + 1
            if st["eastmoney_fail_streak"] >= self._fail_threshold:
                return self._demote_locked(
                    st, f"连续 {st['eastmoney_fail_streak']} 次失败")
            self._write_disk(st)
            return False


_router: Optional[FlowSourceRouter] = None
_router_lock = threading.Lock()


def get_flow_router() -> FlowSourceRouter:
    """全局单例（读 state/flow_primary_source.json）。"""
    global _router
    if _router is None:
        with _router_lock:
            if _router is None:
                _router = FlowSourceRouter()
    return _router
