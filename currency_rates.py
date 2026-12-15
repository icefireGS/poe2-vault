#!/usr/bin/env python3
"""
P2V / P2F 共享国服 1.0 实时通货汇率与做装材料行情同步器（零第三方依赖）
- 数据源：poecurrency.top（POE 通货经济数据库 · 定时采集国服游戏内阿瓦/浮士德通货交易所真实买一/卖一盘口）
- 覆盖：21 大类 565+ 种 1.0 通货、预兆、深渊通货、征服者通货、合金通货、灵核、符文、精华、血脉辅助宝石
- 缓存策略：默认 30 分钟（1800 秒）自动保鲜，落盘至 market_intelligence.json 供 P2V 鉴宝/做装与 P2F 采购专家共享
- 高可用兜底：若远程超时或不可达，静默回退至上一次成功落盘的本地缓存，不阻塞主流程
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

P2V_ROOT = Path(__file__).resolve().parent
INTEL_PATH = P2V_ROOT / "market_intelligence.json"
POECURRENCY_API_URL = "https://poecurrency.top/api/summary?version=2"

_SYNC_LOCK = threading.Lock()

# 中文通货名 -> economy 字段名映射
_CORE_ECONOMY_MAP: list[tuple[str, str]] = [
    ("神圣石", "divine_to_exalted"),
    ("混沌石", "chaos_to_exalted"),
    ("剥离石", "annul_to_exalted"),
    ("瓦尔宝珠", "vaal_to_exalted"),
    ("富豪石", "regal_to_exalted"),
    ("机会石", "chance_to_exalted"),
    ("点金石", "alchemy_to_exalted"),
    ("高级崇高石", "greater_exalted_to_exalted"),
    ("完美崇高石", "perfect_exalted_to_exalted"),
    ("破溃宝珠", "fracturing_to_exalted"),
]

# P2V 内部别名兼容（如做装知识库用的简称）
_MATERIAL_ALIASES: dict[str, str] = {
    "遗存颚骨": "遗存渎灵骨",
    "远古颚骨": "远古渎灵骨",
    "赤红之铁": "赤红之铁",
    "猩红之皮": "猩红之皮",
    "赤红之金": "赤红之金",
}


def _now_iso() -> str:
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _seconds_since(iso_str: str) -> float:
    if not iso_str:
        return 1e9
    try:
        s = str(iso_str).strip()
        if len(s) == 10:
            t = dt.datetime.strptime(s, "%Y-%m-%d")
        elif " " in s and "T" not in s:
            t = dt.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        else:
            t = dt.datetime.fromisoformat(s.replace("Z", ""))
        return max(0.0, (dt.datetime.now() - t).total_seconds())
    except Exception:
        return 1e9


def _pick_item_raw_price(item: dict[str, Any]) -> float:
    """从买一 / 卖一 / 12h 均价提取最稳健的参考价（优先买卖一中位价，防单边异常）。"""
    b1 = float(item.get("latest_buy1") or 0)
    s1 = float(item.get("latest_sell1") or 0)
    if b1 > 0 and s1 > 0:
        # 若买卖价差在合理范围内取中位，若卖一明显异常（<买一 30%）取买一与 12h 均价
        if s1 >= b1 * 0.35:
            return (b1 + s1) / 2.0
        return b1
    if b1 > 0:
        return b1
    if s1 > 0:
        return s1
    avg12 = float(item.get("buy_avg_12h") or item.get("buy_avg") or 0)
    return avg12 if avg12 > 0 else 0.0


def fetch_poecurrency_summary(timeout: float = 8.0) -> list[dict[str, Any]]:
    """直连拉取 poecurrency.top 国服 PoE2 1.0 全量盘口 JSON（直连失败时回退系统代理）。"""
    headers = {
        "User-Agent": "P2F-P2V-Tools/1.0 (CN PoE2 Local Workbench)",
        "Accept": "application/json",
    }
    last_err: Exception | None = None
    for opener in (
        urllib.request.build_opener(urllib.request.ProxyHandler({})),
        urllib.request.build_opener(),
    ):
        try:
            req = urllib.request.Request(POECURRENCY_API_URL, headers=headers, method="GET")
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return data
        except Exception as e:
            last_err = e
    raise RuntimeError(f"拉取 poecurrency.top 失败: {last_err}")


def parse_summary_to_rates(
    categories: list[dict[str, Any]],
    prev_economy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, float], dict[str, Any]]:
    """
    将 poecurrency.top 21 类盘口解析为：
      1) economy（以崇高石 E 为基准的实时汇率表）
      2) materials_ex（全部 565+ 种通货与 1.0 做装材料的崇高石折算价）
      3) meta（盘口更新时间、条目数、买卖一明细）
    """
    flat: dict[str, dict[str, Any]] = {}
    for cat in categories:
        cat_label = str(cat.get("category_label") or "")
        for it in cat.get("items") or []:
            if not isinstance(it, dict):
                continue
            nm = str(it.get("item_name") or "").strip()
            if not nm:
                continue
            row = dict(it)
            row["_category"] = cat_label
            flat[nm] = row

    eco: dict[str, Any] = dict(prev_economy or {})
    eco.setdefault("divine_to_exalted", 120.0)
    eco.setdefault("chaos_to_exalted", 2.0)
    eco.setdefault("annul_to_exalted", 15.0)
    eco.setdefault("regal_to_exalted", 0.35)
    eco.setdefault("vaal_to_exalted", 1.5)
    eco.setdefault("trade_mode", "async_instant_buyout")

    # 1. 先确定神圣石 (D -> E) 与混沌石 (C -> E) 基准汇率
    div_item = flat.get("神圣石") or {}
    div_raw = _pick_item_raw_price(div_item)
    if div_raw >= 10.0 and str(div_item.get("currency_unit") or "e").lower() == "e":
        div_rate = round(div_raw, 2)
        eco["divine_to_exalted"] = div_rate
        if float(div_item.get("latest_buy1") or 0) > 0:
            eco["divine_buy1_ex"] = round(float(div_item["latest_buy1"]), 2)
        if float(div_item.get("latest_sell1") or 0) > 0:
            eco["divine_sell1_ex"] = round(float(div_item["latest_sell1"]), 2)
    else:
        div_rate = float(eco.get("divine_to_exalted") or 120.0)

    chaos_item = flat.get("混沌石") or {}
    chaos_raw = _pick_item_raw_price(chaos_item)
    if chaos_raw > 0:
        c_unit = str(chaos_item.get("currency_unit") or "e").lower()
        chaos_rate = round(chaos_raw * (div_rate if c_unit == "d" else 1.0), 2)
        if 0.1 <= chaos_rate <= div_rate:
            eco["chaos_to_exalted"] = chaos_rate
    else:
        chaos_rate = float(eco.get("chaos_to_exalted") or 2.0)

    def _to_ex(it: dict[str, Any]) -> float:
        raw = _pick_item_raw_price(it)
        if raw <= 0:
            return 0.0
        unit = str(it.get("currency_unit") or "e").lower()
        if unit == "d":
            return round(raw * div_rate, 2)
        if unit == "c":
            return round(raw * chaos_rate, 2)
        return round(raw, 2)

    # 2. 更新核心基础通货汇率
    for cname, ekey in _CORE_ECONOMY_MAP:
        it = flat.get(cname)
        if not it:
            continue
        val_ex = _to_ex(it)
        if val_ex > 0:
            eco[ekey] = val_ex

    # 3. 同步全部 21 类 565+ 种材料与通货折算价（E）
    materials_ex: dict[str, float] = {"崇高石": 1.0}
    latest_dts: list[str] = []
    for nm, it in flat.items():
        dt_s = str(it.get("latest_datetime") or "").strip()
        if dt_s:
            latest_dts.append(dt_s)
        val_ex = _to_ex(it)
        if val_ex > 0:
            materials_ex[nm] = val_ex
            alias = _MATERIAL_ALIASES.get(nm)
            if alias:
                materials_ex[alias] = val_ex

    board_dt = str(div_item.get("latest_datetime") or (max(latest_dts) if latest_dts else ""))
    now_s = _now_iso()
    eco["source"] = "poecurrency.top"
    eco["board_datetime"] = board_dt
    eco["synced_at"] = now_s
    eco["item_count"] = len(materials_ex)

    meta = {
        "source": "poecurrency.top",
        "board_datetime": board_dt,
        "synced_at": now_s,
        "categories": len(categories),
        "items_priced": len(materials_ex),
        "divine_to_exalted": eco["divine_to_exalted"],
        "chaos_to_exalted": eco["chaos_to_exalted"],
        "annul_to_exalted": eco["annul_to_exalted"],
        "vaal_to_exalted": eco["vaal_to_exalted"],
    }
    return eco, materials_ex, meta


def load_intel_file() -> dict[str, Any]:
    if INTEL_PATH.exists():
        try:
            return json.loads(INTEL_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"economy": {"divine_to_exalted": 120.0, "chaos_to_exalted": 2.0, "annul_to_exalted": 15.0, "vaal_to_exalted": 1.5, "regal_to_exalted": 0.35}}


def sync_cn_currency_rates(
    intel_dict: dict[str, Any] | None = None,
    max_age_sec: int = 1800,
    force: bool = False,
    save: bool = True,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """
    检查国服实时通货汇率新鲜度；若超过 max_age_sec（默认 30 分钟）或 force=True，
    从 poecurrency.top 极速同步（~0.3s）并落盘到 market_intelligence.json。
    """
    with _SYNC_LOCK:
        intel = intel_dict if isinstance(intel_dict, dict) else load_intel_file()
        eco = intel.setdefault("economy", {})
        fmap = intel.setdefault("freshness_map", {})

        last_ts = str(eco.get("synced_at") or fmap.get("currency_rates") or "")
        age_sec = _seconds_since(last_ts)
        if not force and eco.get("source") == "poecurrency.top" and age_sec < max_age_sec:
            return {
                "ok": True,
                "refreshed": False,
                "cached": True,
                "age_sec": round(age_sec, 1),
                "economy": dict(eco),
            }

        try:
            cats = fetch_poecurrency_summary(timeout=timeout)
            new_eco, new_mats, meta = parse_summary_to_rates(cats, prev_economy=eco)
            eco.clear()
            eco.update(new_eco)

            mats = intel.setdefault("crafting_materials_ex", {})
            mats.update(new_mats)

            now_s = new_eco["synced_at"]
            fmap["currency_rates"] = now_s
            fmap["crafting_materials"] = now_s
            intel["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d")

            if save:
                tmp = INTEL_PATH.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(intel, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(INTEL_PATH)

            return {
                "ok": True,
                "refreshed": True,
                "cached": False,
                "economy": dict(eco),
                "meta": meta,
            }
        except Exception as e:
            return {
                "ok": False,
                "refreshed": False,
                "cached": True,
                "error": str(e),
                "economy": dict(eco),
            }


def build_trade_currency_map(economy: dict[str, Any] | None) -> dict[str, float]:
    """将 economy 字典转为 Trade2 listing.price.currency -> 崇高石(E) 换算表。"""
    eco = economy or {}
    div_r = float(eco.get("divine_to_exalted") or 120.0)
    return {
        "exalted": 1.0,
        "divine": div_r,
        "chaos": float(eco.get("chaos_to_exalted") or 2.0),
        "vaal": float(eco.get("vaal_to_exalted") or 1.5),
        "annul": float(eco.get("annul_to_exalted") or 15.0),
        "regal": float(eco.get("regal_to_exalted") or 0.35),
        "chance": float(eco.get("chance_to_exalted") or 5.0),
        "alch": float(eco.get("alchemy_to_exalted") or 0.5),
        "alchemy": float(eco.get("alchemy_to_exalted") or 0.5),
        "mirror": div_r * 800.0,
    }


def format_rate_badge(economy: dict[str, Any] | None) -> str:
    """生成用于报告抬头的简洁实时汇率标注。"""
    eco = economy or {}
    d = float(eco.get("divine_to_exalted") or 120.0)
    c = float(eco.get("chaos_to_exalted") or 2.0)
    a = float(eco.get("annul_to_exalted") or 15.0)
    v = float(eco.get("vaal_to_exalted") or 1.5)
    src = str(eco.get("source") or "本地缓存")
    bdt = str(eco.get("board_datetime") or eco.get("synced_at") or "")
    bdt_short = bdt[5:16] if len(bdt) >= 16 else bdt
    tail = f" · 盘口 {bdt_short} · {src}" if bdt_short else f" · {src}"
    return f"`1D = {d:g}E` / `1C = {c:g}E` / `1剥离 = {a:g}E` / `1瓦尔 = {v:g}E`{tail}"


if __name__ == "__main__":
    res = sync_cn_currency_rates(force=True, save=True)
    print(json.dumps({k: v for k, v in res.items() if k != "economy"}, ensure_ascii=False, indent=2))
    print("BADGE:", format_rate_badge(res.get("economy")))
