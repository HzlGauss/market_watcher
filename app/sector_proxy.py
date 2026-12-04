"""持仓 → 行业代理 ETF 映射（供日内顶部雷达做「行业级传导」）。

为什么需要代理 ETF：
- 同花顺行业指数只有日线（`interval=1d`，明确不支持分钟线）；
- 东财板块分钟源被 IP 封锁；
- 因此行业级 5 分钟顶部只能用「代表 ETF」的 5 分钟 K 线代理。

映射优先级（`sector_for`）：
1. `data/sector_proxy_map.json` → `code_sector`（用户手工覆盖，最高优先级）
2. `state/industry_cache.json`（东财 f100 行业名，缓存里有的代码）
3. ETF 名称关键词推断
4. 都匹配不到 → None（只走大盘层传导，不做行业层）

`data/sector_proxy_map.json` 示例（该目录已被 .gitignore 忽略，属本机个人配置）：

    {
      "code_sector": {
        "300661": "半导体",
        "600584": "半导体",
        "601899": "有色"
      },
      "sector_etf": {
        "半导体": ["512480", "SH", "半导体ETF"]
      }
    }
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[1]
_DATA_MAP = _ROOT / "data" / "sector_proxy_map.json"
_STATE_MAP = _ROOT / "state" / "sector_proxy_map.json"
_INDUSTRY_CACHE = _ROOT / "state" / "industry_cache.json"

# 行业/主题 → 代表 ETF（代码, 市场, 名称）。选流动性好、5min 数据稳定的主流 ETF。
SECTOR_ETFS: dict[str, tuple[str, str, str]] = {
    "半导体": ("512480", "SH", "半导体ETF"),
    "科创": ("588090", "SH", "科创50ETF"),
    "创业板": ("159949", "SZ", "创业板50"),
    "游戏": ("159869", "SZ", "游戏ETF"),
    "机器人": ("159530", "SZ", "机器人ETF"),
    "医药": ("512010", "SH", "医药ETF"),
    "证券": ("512880", "SH", "证券ETF"),
    "有色": ("512400", "SH", "有色金属ETF"),
    "家电": ("159996", "SZ", "家电ETF"),
    "化工": ("159870", "SZ", "化工ETF"),
    "军工": ("512660", "SH", "军工ETF"),
    "新能源": ("515790", "SH", "光伏ETF"),
    "银行": ("512800", "SH", "银行ETF"),
    "红利": ("512890", "SH", "红利低波ETF"),
    "通信": ("515880", "SH", "通信ETF"),
    "计算机": ("159998", "SZ", "计算机ETF"),
    "人工智能": ("159819", "SZ", "人工智能ETF"),
    "消费电子": ("159732", "SZ", "消费电子ETF"),
    "汽车": ("516110", "SH", "汽车ETF"),
    "白酒": ("512690", "SH", "酒ETF"),
    "养殖": ("159865", "SZ", "养殖ETF"),
    "黄金": ("518880", "SH", "黄金ETF"),
    "煤炭": ("515220", "SH", "煤炭ETF"),
    "钢铁": ("515210", "SH", "钢铁ETF"),
}

# ETF 名称关键词 → 行业键（顺序敏感：先具体后宽泛）
_ETF_NAME_RULES: list[tuple[tuple[str, ...], str]] = [
    (("半导体", "芯片", "集成电路"), "半导体"),
    # 医药放在科创之前：科创创新药 → 医药，而不是科创
    (("创新药", "医药", "医疗", "生物"), "医药"),
    (("科创芯片", "科创50", "科创"), "科创"),
    (("创业板",), "创业板"),
    (("游戏", "传媒"), "游戏"),
    (("机器人",), "机器人"),
    (("证券", "券商"), "证券"),
    (("有色", "稀土", "黄金股"), "有色"),
    (("家电",), "家电"),
    (("化工",), "化工"),
    (("军工", "国防"), "军工"),
    (("光伏", "新能源", "锂电"), "新能源"),
    (("银行",), "银行"),
    (("红利",), "红利"),
    (("通信", "5G"), "通信"),
    (("计算机", "软件", "信创"), "计算机"),
    (("人工智能", "AI"), "人工智能"),
    (("消费电子", "消电"), "消费电子"),
    (("汽车", "智能车"), "汽车"),
    (("白酒", "酒"), "白酒"),
    (("养殖", "农业", "农牧"), "养殖"),
    (("黄金",), "黄金"),
    (("煤炭",), "煤炭"),
    (("钢铁",), "钢铁"),
]

# 东财 f100 行业名 → 行业键
_INDUSTRY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("半导体", "元件", "光学光电子", "电子化学品"), "半导体"),
    (("通信设备", "通信服务", "通信"), "通信"),
    (("计算机设备", "软件开发", "IT服务", "计算机应用"), "计算机"),
    (("有色", "小金属", "贵金属", "工业金属", "能源金属"), "有色"),
    (("家电", "白色家电", "黑色家电", "厨卫电器"), "家电"),
    (("证券",), "证券"),
    (("化学制药", "生物制品", "医疗服务", "医疗器械", "中药", "医药商业"), "医药"),
    (("化学制品", "化学原料", "化学纤维", "塑料", "橡胶", "化工"), "化工"),
    (("国防军工", "航空装备", "航天装备", "地面兵装"), "军工"),
    (("光伏设备", "电池", "风电设备"), "新能源"),
    (("银行",), "银行"),
    (("汽车整车", "汽车零部件", "乘用车"), "汽车"),
    (("白酒", "酿酒", "食品饮料"), "白酒"),
    (("养殖业", "农牧饲渔", "农业"), "养殖"),
    (("游戏", "传媒", "广告营销", "影视院线"), "游戏"),
    (("机器人", "自动化设备"), "机器人"),
]


def _load_json(path: Path) -> dict:
    try:
        if not path.exists():
            return {}
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_OVERRIDE_CACHE_STATE: dict = {"sig": None, "val": ({}, {})}
_INDUSTRY_CACHE_STATE: dict = {"sig": None, "val": {}}


def _sig(paths: tuple[Path, ...]) -> tuple:
    return tuple((str(p), p.stat().st_mtime if p.exists() else 0.0) for p in paths)


def _overrides() -> tuple[dict[str, str], dict[str, list]]:
    """读取本机覆盖配置（data 优先，state 兜底），按文件 mtime 缓存。"""
    sig = _sig((_STATE_MAP, _DATA_MAP))
    if _OVERRIDE_CACHE_STATE["sig"] == sig:
        return _OVERRIDE_CACHE_STATE["val"]

    code_sector: dict[str, str] = {}
    sector_etf: dict[str, list] = {}
    for path in (_STATE_MAP, _DATA_MAP):  # data 后读，覆盖 state
        data = _load_json(path)
        cs = data.get("code_sector")
        if isinstance(cs, dict):
            code_sector.update({str(k): str(v) for k, v in cs.items() if v})
        se = data.get("sector_etf")
        if isinstance(se, dict):
            for k, v in se.items():
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    sector_etf[str(k)] = list(v)
    _OVERRIDE_CACHE_STATE["sig"] = sig
    _OVERRIDE_CACHE_STATE["val"] = (code_sector, sector_etf)
    return code_sector, sector_etf


def _industry_cache() -> dict[str, str]:
    sig = _sig((_INDUSTRY_CACHE,))
    if _INDUSTRY_CACHE_STATE["sig"] == sig:
        return _INDUSTRY_CACHE_STATE["val"]
    data = _load_json(_INDUSTRY_CACHE)
    val = {str(k): str(v) for k, v in data.items()
           if not str(k).startswith("_") and v}
    _INDUSTRY_CACHE_STATE["sig"] = sig
    _INDUSTRY_CACHE_STATE["val"] = val
    return val


def _match_rules(text: str, rules: list[tuple[tuple[str, ...], str]]) -> Optional[str]:
    text = str(text or "")
    if not text:
        return None
    for keys, sector in rules:
        if any(k in text for k in keys):
            return sector
    return None


def etf_name_sector(name: str) -> Optional[str]:
    """ETF 名称 → 行业键（如 半导体ETF → 半导体）。"""
    return _match_rules(name, _ETF_NAME_RULES)


def industry_sector(industry: str) -> Optional[str]:
    """东财 f100 行业名 → 行业键（如 半导体 → 半导体）。"""
    return _match_rules(industry, _INDUSTRY_RULES)


def sector_for(code: str, name: str = "") -> Optional[str]:
    """持仓 → 行业键；匹配不到返回 None。"""
    code = str(code or "")
    overrides, _ = _overrides()
    if code in overrides:
        return overrides[code]

    industry = _industry_cache().get(code)
    if industry:
        sector = industry_sector(industry)
        if sector:
            return sector

    return etf_name_sector(name)


def proxy_etf(sector: str) -> Optional[tuple[str, str, str]]:
    """行业键 → 代表 ETF (code, market, name)。支持本机覆盖。"""
    if not sector:
        return None
    _, sector_etf = _overrides()
    if sector in sector_etf:
        v = sector_etf[sector]
        code = str(v[0]).strip()
        market = str(v[1]).strip().upper() if len(v) > 1 else "SH"
        name = str(v[2]) if len(v) > 2 else f"{sector}ETF"
        return code, market, name
    return SECTOR_ETFS.get(sector)
