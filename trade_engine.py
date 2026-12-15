#!/usr/bin/env python3
"""
P2V (PoE2 Vault) 国服 1.0 异步市集核价引擎 + 剪贴板解析 + 3 天按需懒更新行情学习器（零第三方依赖）
- 国服市集客户端（poe.game.qq.com/api/trade2）：直连不走海外代理，遵守 X-Rate-Limit 动态控频与 429 退避
- 剪贴板单件解析器（parse_clipboard_item_text）：同时解析游戏内 Ctrl+C 复制的中文与英文装备（支撑 F6 单项鉴宝 & F7 做装同步）
- 3 天按需保鲜门控（ensure_fresh_intelligence）：仅刷新本次待处理装备实际涉及且超过 72h 的部位行情 + 通货/做装材料价
- 分层抽样 + T 阶前置安检 + 挂单消失率（隐式成交追踪）：1D~15D 流通层 + 15D~200D 顶配层（拦截装逼噪音单）
- 3 轮自适应宽严查价 + 1.0 异步一口价去噪（砍底 10%、砍顶 20%、普通取 P30 / S 级取 P50）
- 3 商店页（鉴宝1/鉴宝2/鉴宝3，9999D 哨兵价）流式扫仓 + 实战账本（calibration_log.jsonl）
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from craft_engine import CraftEVEngine, score_to_estimated_ex
from scoring_engine import INTEL_PATH, ItemScoringEngine, VAULT_ROOT

CACHE_DIR = VAULT_ROOT / "cache"
APPRAISER_CACHE_DIR = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-cn-appraiser\cache")
CALIB_LOG_PATH = VAULT_ROOT / "calibration_log.jsonl"
TURNOVER_PATH = VAULT_ROOT / "turnover_snapshots.json"
REPORTS_DIR = VAULT_ROOT / "reports"


def _now_iso() -> str:
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _hours_since(iso_str: str) -> float:
    if not iso_str:
        return 9999.0
    try:
        t = dt.datetime.fromisoformat(iso_str.replace("Z", ""))
        return max(0.0, (dt.datetime.now() - t).total_seconds() / 3600.0)
    except Exception:
        return 9999.0


def normalize_stat_template(text: str) -> str:
    if not text:
        return ""
    t = text.strip()
    t = re.sub(r"\s*[\(（][^\)）]+[\)）]\s*$", "", t)
    t = re.sub(r"[\+\-]?\d+(?:\.\d+)?", "#", t)
    t = re.sub(r"#\s*(?:至|到|-|~|—)\s*#", "#-#", t)
    t = t.replace("+#", "#").replace("-#", "#")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def parse_clipboard_item_text(raw_text: str) -> dict[str, Any] | None:
    """将游戏内 Ctrl+C 复制的 PoE2 中文/英文装备文本解析为统一结构化字典。"""
    txt = (raw_text or "").replace("\r\n", "\n").strip()
    if not txt or ("稀 有 度" not in txt and "稀有度" not in txt and "Rarity:" not in txt and "物品类别" not in txt and "Item Class:" not in txt):
        return None

    sections = [s.strip() for s in re.split(r"-{6,}", txt) if s.strip()]
    if not sections:
        return None

    rarity = "Rare"
    item_class = ""
    name = ""
    base_type = ""
    ilvl = 0
    corrupted = False
    props: list[str] = []
    mods: list[str] = []

    rarity_map = {
        "普通": "Normal", "魔法": "Magic", "稀有": "Rare", "传奇": "Unique", "通货": "Currency", "宝石": "Gem",
        "normal": "Normal", "magic": "Magic", "rare": "Rare", "unique": "Unique", "currency": "Currency", "gem": "Gem",
    }

    # 第 1 段：头部（物品类别、稀有度、名称、底材）
    header_lines = [ln.strip() for ln in sections[0].splitlines() if ln.strip()]
    name_lines: list[str] = []
    for ln in header_lines:
        if ln.startswith(("物品类别:", "物品类别：", "Item Class:")):
            item_class = re.split(r"[:：]", ln, 1)[1].strip()
        elif ln.startswith(("稀有度:", "稀有度：", "稀 有 度:", "稀 有 度：", "Rarity:")):
            r_raw = re.split(r"[:：]", ln, 1)[1].strip()
            rarity = rarity_map.get(r_raw, rarity_map.get(r_raw.lower(), r_raw))
        else:
            name_lines.append(ln)

    if rarity in ("Rare", "Unique") and len(name_lines) >= 2:
        name = name_lines[0]
        base_type = name_lines[1]
    elif name_lines:
        name = name_lines[0]
        base_type = name_lines[0]

    # 后续段落：属性面板、需求、物等、基底词缀、显式词缀、腐化状态
    prop_kw = ("物理伤害", "元素伤害", "火焰伤害", "冰霜伤害", "闪电伤害", "混沌伤害", "暴击率", "每秒攻击", "护甲", "闪避", "能量护盾", "格挡", "精魂", "品质",
               "Physical Damage", "Elemental Damage", "Critical", "Attacks per Second", "Armour", "Evasion", "Energy Shield", "Spirit", "Quality")
    skip_section_kw = ("需求", "Requirements", "点击右键", "Right click", "插槽", "Sockets", "物品等级", "Item Level", "按住", "无法交易")

    for sec in sections[1:]:
        s_lines = [ln.strip() for ln in sec.splitlines() if ln.strip()]
        if not s_lines:
            continue
        joined = " ".join(s_lines)
        if any(ln in ("已腐化", "Corrupted") for ln in s_lines):
            corrupted = True
            continue
        m_ilvl = re.search(r"(?:物品等级|Item Level)\s*[:：]\s*(\d+)", joined)
        if m_ilvl:
            ilvl = int(m_ilvl.group(1))
            continue
        if any(s_lines[0].startswith(k) for k in ("需求", "Requirements", "点击右键", "Right click", "插槽", "Sockets", "堆叠数量", "Stack Size")):
            continue
        # 若整段以面板词开头，归入 props
        if any(s_lines[0].startswith(k) for k in prop_kw) and not re.search(r"(提高|增加|附加|\+\d+)", s_lines[0]):
            props.extend(s_lines)
            continue
        # 词缀段：保留 (implicit)/(rune)/(fractured)/(desecrated)/(enchant) 来源标记
        for ln in s_lines:
            if ln.startswith(("需求", "Requirements", "物品等级", "Item Level", "插槽", "Sockets")):
                continue
            if ln in ("已腐化", "Corrupted", "未鉴定", "Unidentified"):
                if ln in ("已腐化", "Corrupted"):
                    corrupted = True
                continue
            tag = ""
            if "(implicit)" in ln or "(基底)" in ln or "（基底）" in ln:
                tag = "[基底]"
            elif "(rune)" in ln or "(符文)" in ln or "（符文）" in ln or "(enchant)" in ln or "(附魔)" in ln:
                tag = "[符文]"
            elif "(fractured)" in ln or "(分裂)" in ln or "（分裂）" in ln:
                tag = "[分裂]"
            elif "(desecrated)" in ln or "(渎灵)" in ln or "（渎灵）" in ln:
                tag = "[渎灵]"
            elif "(crafted)" in ln or "(工艺)" in ln or "（工艺）" in ln:
                tag = "[工艺]"
            clean = re.sub(r"\s*[\(（](?:implicit|rune|enchant|fractured|desecrated|crafted|基底|符文|附魔|分裂|渎灵|工艺)[\)）]\s*", "", ln, flags=re.I).strip()
            if clean and not any(clean.startswith(k) for k in skip_section_kw):
                mods.append(f"{tag}{clean}")

    display_name = f"{name} ({base_type})" if name and base_type and name != base_type else (name or base_type)
    return {
        "name": name,
        "display_name": display_name,
        "base_type": base_type,
        "slot": item_class or base_type,
        "rarity": rarity,
        "ilvl": ilvl,
        "corrupted": corrupted,
        "props": props,
        "mods": mods,
        "source": "clipboard",
    }


class CNTrade2Client:
    """国服 1.0 异步市集 HTTP 客户端（零第三方依赖 + 控频令牌桶 + 缓存复用）。"""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.last_req_ts = 0.0
        self.req_count = 0
        self._stat_norm_map: dict[str, str] | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def base_url(self) -> str:
        return str((self.config.get("poe_cn") or {}).get("base_url") or "https://poe.game.qq.com").rstrip("/")

    @property
    def league(self) -> str:
        return str((self.config.get("poe_cn") or {}).get("league") or "瓦尔克拉斯征服者")

    @property
    def cookie(self) -> str:
        c = str((self.config.get("poe_cn") or {}).get("cookie") or "").strip()
        return "" if ("在这里填入" in c) else c

    @property
    def min_delay_sec(self) -> float:
        ms = int((self.config.get("pricing") or {}).get("min_delay_ms") or 1100)
        return max(0.6, ms / 1000.0)

    def _wait_slot(self) -> None:
        elapsed = time.time() - self.last_req_ts
        if elapsed < self.min_delay_sec:
            time.sleep(self.min_delay_sec - elapsed)

    def _apply_rate_headers(self, headers: Any) -> None:
        max_wait = 0
        for lim_k, st_k in (("X-Rate-Limit-Ip", "X-Rate-Limit-Ip-State"), ("X-Rate-Limit-Account", "X-Rate-Limit-Account-State")):
            lim = headers.get(lim_k)
            st = headers.get(st_k)
            if not lim or not st:
                continue
            for l_part, s_part in zip(lim.split(","), st.split(",")):
                lp, sp = l_part.split(":"), s_part.split(":")
                if len(lp) < 3 or len(sp) < 3:
                    continue
                max_hits, period, cur_hits, ban = int(lp[0]), int(lp[1]), int(sp[0]), int(sp[2])
                if ban > 0:
                    max_wait = max(max_wait, ban + 1)
                elif (max_hits - cur_hits) <= 1:
                    max_wait = max(max_wait, min(10, max(2, math.ceil(period / max(1, max_hits)) + 1)))
        if max_wait > 0:
            time.sleep(max_wait)

    def request_json(self, method: str, url: str, body: dict[str, Any] | None = None, use_auth: bool = True, retries: int = 3) -> dict[str, Any]:
        headers = {
            "User-Agent": str((self.config.get("poe_cn") or {}).get("user_agent") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.base_url}/trade2/search/poe2",
        }
        if use_auth and self.cookie:
            headers["Cookie"] = self.cookie
        data_bytes = None
        if method.upper() == "POST" and body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        for attempt in range(1, retries + 1):
            self._wait_slot()
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
            self.last_req_ts = time.time()
            self.req_count += 1
            try:
                with self._opener.open(req, timeout=22) as resp:
                    final_url = resp.geturl() or ""
                    raw = resp.read().decode("utf-8", errors="replace")
                    if "503.shtml" in final_url or raw.lstrip().startswith("<"):
                        raise RuntimeError("国服市集维护中或返回了网页(503/HTML)，请确认 Cookie 与网络状态。")
                    self._apply_rate_headers(resp.headers)
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries:
                    ra = int(e.headers.get("Retry-After") or 8) + 1
                    time.sleep(min(20, ra))
                    continue
                err_txt = ""
                try:
                    err_txt = e.read().decode("utf-8", errors="replace")[:250]
                except Exception:
                    pass
                if e.code in (401, 403):
                    raise RuntimeError(f"国服市集鉴权失败 (HTTP {e.code})，请更新 Cookie。{err_txt}")
                if attempt >= retries:
                    raise RuntimeError(f"国服市集请求失败 (HTTP {e.code}): {err_txt}")
                time.sleep(2)
            except Exception as e:
                if attempt >= retries:
                    raise RuntimeError(f"网络请求失败: {e}")
                time.sleep(2)
        raise RuntimeError("请求重试次数耗尽")

    def ensure_stat_map(self) -> dict[str, str]:
        """加载国服官方中文词缀模板 -> stat_id 映射（优先复用本地缓存）。"""
        if self._stat_norm_map is not None:
            return self._stat_norm_map
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        local_stats = CACHE_DIR / "stats.json"
        if not local_stats.exists() and (APPRAISER_CACHE_DIR / "stats.json").exists():
            local_stats.write_bytes((APPRAISER_CACHE_DIR / "stats.json").read_bytes())
        if not local_stats.exists() or _hours_since(dt.datetime.fromtimestamp(local_stats.stat().st_mtime).isoformat()) > 168:
            try:
                data = self.request_json("GET", f"{self.base_url}/api/trade2/data/stats", use_auth=False)
                local_stats.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        smap: dict[str, str] = {}
        if local_stats.exists():
            try:
                raw = json.loads(local_stats.read_text(encoding="utf-8"))
                for grp in raw.get("result") or []:
                    gid = str(grp.get("id") or "")
                    for ent in grp.get("entries") or []:
                        sid = str(ent.get("id") or "")
                        norm = normalize_stat_template(str(ent.get("text") or ""))
                        if norm and (norm not in smap or gid == "explicit"):
                            smap[norm] = sid
            except Exception:
                pass
        self._stat_norm_map = smap
        return smap

    def search_and_fetch(self, payload: dict[str, Any], fetch_limit: int = 20) -> dict[str, Any]:
        league_esc = urllib.parse.quote(self.league)
        s_url = f"{self.base_url}/api/trade2/search/poe2/{league_esc}"
        s_resp = self.request_json("POST", s_url, body=payload, use_auth=True)
        qid = str(s_resp.get("id") or "")
        total = int(s_resp.get("total") or 0)
        ids = list(s_resp.get("result") or [])[:fetch_limit]
        listings = self.fetch_by_ids(ids, query_id=qid) if ids else []
        return {
            "query_id": qid,
            "total": total,
            "listings": listings,
            "web_url": f"{self.base_url}/trade2/search/poe2/{league_esc}/{qid}" if qid else "",
        }

    def fetch_by_ids(self, item_ids: list[str], query_id: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(0, len(item_ids), 10):
            chunk = item_ids[i : i + 10]
            q_part = f"?query={query_id}&realm=poe2" if query_id else "?realm=poe2"
            f_url = f"{self.base_url}/api/trade2/fetch/{','.join(chunk)}{q_part}"
            try:
                resp = self.request_json("GET", f_url, use_auth=True)
                for row in resp.get("result") or []:
                    if isinstance(row, dict):
                        out.append(row)
            except Exception:
                continue
        return out


class VaultMarketManager:
    """
    P2V 核心业务编排：
      1) 3 天按需懒更新（只刷新本次涉及且超过 72h 的部位行情 + 通货/做装材料价）
      2) 分层抽样（1D~15D 流通层 + 15D~200D 顶配T阶安检层）+ 挂单消失率隐式成交追踪
      3) 3 轮自适应国服异步市集查价 + 实战校准账本
      4) 3 商店页（鉴宝1/鉴宝2/鉴宝3）流式鉴宝与单件瞬鉴
    """

    def __init__(
        self,
        config: dict[str, Any],
        scorer: ItemScoringEngine | None = None,
        crafter: CraftEVEngine | None = None,
    ) -> None:
        self.config = config
        self.scorer = scorer or ItemScoringEngine()
        self.crafter = crafter or CraftEVEngine(self.scorer)
        self.trade = CNTrade2Client(config)

    def get_freshness_status(self) -> dict[str, Any]:
        ttl = float(self.scorer.intel.get("freshness_ttl_hours") or 72.0)
        fmap = self.scorer.intel.get("freshness_map") or {}
        out: dict[str, Any] = {}
        for k, ts in fmap.items():
            hrs = round(_hours_since(str(ts)), 1)
            eff_ttl = 0.5 if k == "currency_rates" else ttl
            out[k] = {
                "updated_at": ts,
                "age_hours": hrs,
                "stale": hrs >= eff_ttl,
            }
        return {"ttl_hours": ttl, "currency_ttl_hours": 0.5, "categories": out}

    def check_stale_categories(self, required_keys: list[str]) -> list[str]:
        ttl = float(self.scorer.intel.get("freshness_ttl_hours") or 72.0)
        fmap = self.scorer.intel.get("freshness_map") or {}
        stale = []
        for k in dict.fromkeys(required_keys):
            eff_ttl = 0.5 if k == "currency_rates" else ttl
            if _hours_since(str(fmap.get(k) or "")) >= eff_ttl:
                stale.append(k)
        return stale

    def _save_intel(self) -> None:
        self.scorer.intel["updated_at"] = dt.datetime.now().strftime("%Y-%m-%d")
        INTEL_PATH.write_text(json.dumps(self.scorer.intel, ensure_ascii=False, indent=2), encoding="utf-8")

    def refresh_categories(
        self,
        categories: list[str],
        force: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """
        按需保鲜引擎：
        - 通货汇率与 565+ 种 1.0 做装材料（currency_rates / crafting_materials）：优先通过 poecurrency.top 国服实时盘口 0.3s 极速同步（30 分钟保鲜，免 Cookie）；
        - 装备部位行情：3 天按需保鲜，仅对过期（或 force=True）的部位执行轻量分层抽样 + 挂单消失率复查！
        """
        targets = list(dict.fromkeys(categories)) if force else self.check_stale_categories(categories)
        if not targets:
            return {"ok": True, "refreshed": [], "message": "所涉行情均在保鲜期内，无需拉取市集。"}

        refreshed: list[str] = []
        notes: list[str] = []
        fmap = self.scorer.intel.setdefault("freshness_map", {})

        # A. 刷新通货汇率与 565+ 种 1.0 做装材料（优先 poecurrency.top 国服实时盘口，免 Cookie、零限速）
        if "currency_rates" in targets or "crafting_materials" in targets:
            if on_progress:
                on_progress("正在同步国服实时通货汇率与 1.0 做装材料盘口 (poecurrency.top)...")
            synced_via_board = False
            try:
                import currency_rates as _cr
                sync_res = _cr.sync_cn_currency_rates(
                    intel_dict=self.scorer.intel,
                    max_age_sec=1800,
                    force=True,
                    save=True,
                )
                if sync_res.get("ok"):
                    synced_via_board = True
                    eco_now = sync_res.get("economy") or {}
                    notes.append(
                        f"国服盘口(poecurrency.top): 1D={eco_now.get('divine_to_exalted')}E, "
                        f"1C={eco_now.get('chaos_to_exalted')}E, 已更新 {eco_now.get('item_count', 0)} 项材料"
                    )
                    if "currency_rates" in targets:
                        refreshed.append("currency_rates")
                    if "crafting_materials" in targets:
                        refreshed.append("crafting_materials")
            except Exception as e:
                notes.append(f"poecurrency.top 同步异常，尝试兜底: {e}")

            if not synced_via_board and self.trade.cookie:
                anchors = [
                    ("神圣石", "divine_to_exalted", 10, 5000),
                    ("混沌石", "chaos_to_exalted", 1, 100),
                    ("剥离石", "annul_to_exalted", 2, 300),
                    ("瓦尔宝珠", "vaal_to_exalted", 1, 50),
                ]
                eco = self.scorer.intel.setdefault("economy", {})
                mats = self.scorer.intel.setdefault("crafting_materials_ex", {})
                for cname, eco_key, min_e, max_e in anchors:
                    try:
                        p = {
                            "query": {
                                "status": {"option": "any"},
                                "type": cname,
                                "filters": {"trade_filters": {"disabled": False, "filters": {"collapse": {"option": "true"}, "price": {"option": "exalted", "min": min_e}}}},
                            },
                            "sort": {"price": "asc"},
                        }
                        r = self.trade.search_and_fetch(p, fetch_limit=10)
                        vals = [
                            float(row["listing"]["price"]["amount"])
                            for row in r["listings"]
                            if row.get("listing", {}).get("price", {}).get("currency") == "exalted"
                            and min_e <= float(row["listing"]["price"]["amount"]) <= max_e
                        ]
                        if len(vals) >= 3:
                            vals.sort()
                            med = round(vals[len(vals) // 2], 2)
                            eco[eco_key] = med
                            if cname in mats:
                                mats[cname] = med
                            notes.append(f"{cname}={med}E")
                    except Exception:
                        continue
                now_s = _now_iso()
                if "currency_rates" in targets:
                    fmap["currency_rates"] = now_s
                    refreshed.append("currency_rates")
                if "crafting_materials" in targets:
                    fmap["crafting_materials"] = now_s
                    refreshed.append("crafting_materials")

        equip_targets = [t for t in targets if t not in ("currency_rates", "crafting_materials")]
        if equip_targets and not self.trade.cookie:
            if refreshed:
                self._save_intel()
                return {
                    "ok": True,
                    "refreshed": refreshed,
                    "stale": equip_targets,
                    "notes": notes,
                    "message": f"已完成实时汇率/材料同步（{', '.join(refreshed)}）；装备部位行情需配置国服市集 Cookie。",
                }
            return {"ok": False, "refreshed": [], "stale": targets, "error": "尚未配置国服市集 Cookie，无法在线刷新装备部位行情（当前使用本地行情缓存继续工作）。"}

        # B. 装备部位双层分层抽样（1D~15D 流通层 + 15D~200D 顶配 T 阶安检层）+ 隐式成交消失率复查
        slot_to_trade_cat = {
            "weapon_attack": "weapon", "weapon_caster": "weapon", "boots": "armour.boots",
            "armour": "armour", "amulet": "accessory.amulet", "ring": "accessory.ring",
            "belt": "accessory.belt", "quiver": "armour.quiver", "jewel": "jewel",
        }
        snap_store: dict[str, Any] = {}
        if TURNOVER_PATH.exists():
            try:
                snap_store = json.loads(TURNOVER_PATH.read_text(encoding="utf-8"))
            except Exception:
                snap_store = {}

        for cat in targets:
            if cat not in slot_to_trade_cat:
                continue
            if on_progress:
                on_progress(f"正在按双层分层抽样刷新 [{cat}] 行情与隐式成交消失率...")
            t_cat = slot_to_trade_cat[cat]

            # B1. 先复查上轮快照 ID 的消失率（隐式成交追踪：仅需 1~2 次 fetch！）
            prev_snaps = snap_store.get(cat) or []
            turnover_by_arch: dict[str, list[int]] = {}
            if prev_snaps:
                prev_ids = [s["id"] for s in prev_snaps[:20] if s.get("id")]
                if prev_ids:
                    alive_rows = self.trade.fetch_by_ids(prev_ids)
                    alive_ids = {str(r.get("id") or "") for r in alive_rows}
                    for s in prev_snaps[:20]:
                        arch_id = s.get("arch_id") or ""
                        if not arch_id:
                            continue
                        gone = 1 if s["id"] not in alive_ids else 0
                        turnover_by_arch.setdefault(arch_id, []).append(gone)

            # B2. 本轮双层抽样（主流层 1D~15D <=3天 + 顶配追梦层 15D~200D 经 T 阶安检）
            new_snaps: list[dict[str, Any]] = []
            for tier_name, p_min, p_max, idx_opt, lim, require_t_gate in (
                ("liquid_1_15d", 1, 15, "3days", 10, False),
                ("chase_15_200d", 15, 200, "1week", 10, True),
            ):
                try:
                    payload = {
                        "query": {
                            "status": {"option": "any"},
                            "filters": {
                                "type_filters": {"disabled": False, "filters": {"category": {"option": t_cat}, "rarity": {"option": "rare"}}},
                                "trade_filters": {"disabled": False, "filters": {"indexed": {"option": idx_opt}, "price": {"option": "divine", "min": p_min, "max": p_max}}},
                            },
                        },
                        "sort": {"indexed": "desc"},
                    }
                    r = self.trade.search_and_fetch(payload, fetch_limit=lim)
                    for row in r["listings"]:
                        it = self._listing_to_item(row)
                        sc = self.scorer.score_item(it)
                        # 防 RMT/通货转账单污染安检：全层拦截低分无T1垃圾装挂高价的线下交易单！
                        t1_cnt = sum(1 for m in (sc.get("breakdown", {}).get("mod_evaluations") or []) if str(m.get("tier", "")).startswith("T1/"))
                        if require_t_gate:
                            if float(sc.get("score") or 0) < 62.0 and t1_cnt < 2:
                                continue
                        else:
                            if float(sc.get("score") or 0) < 40.0 and t1_cnt == 0:
                                continue
                        arch_id = (sc.get("breakdown", {}).get("archetype_detail") or {}).get("archetype_id") or ""
                        new_snaps.append({
                            "id": str(row.get("id") or ""),
                            "tier": tier_name,
                            "arch_id": arch_id,
                            "score": sc.get("score"),
                            "ts": _now_iso(),
                        })
                except Exception:
                    continue

            # B3. 根据消失率温和校准该部位各流派热度 H_a（步长受控，防止剧烈震荡）
            if turnover_by_arch:
                archs = (self.scorer.intel.get("slot_archetypes") or {}).get(cat) or []
                for arch in archs:
                    aid = arch.get("id")
                    if aid in turnover_by_arch and len(turnover_by_arch[aid]) >= 2:
                        rate = sum(turnover_by_arch[aid]) / len(turnover_by_arch[aid])
                        # 消失率 > 55% 说明供不应求上调热度，< 20% 说明滞销下调热度
                        delta = (rate - 0.40) * 0.12
                        old_h = float(arch.get("heat", 1.15))
                        new_h = round(max(0.85, min(1.45, old_h + delta)), 3)
                        arch["heat"] = new_h
                        notes.append(f"{aid}: 消失率{int(rate*100)}% -> H={new_h}")

            if new_snaps:
                snap_store[cat] = new_snaps[:25]
            fmap[cat] = _now_iso()
            refreshed.append(cat)

        try:
            TURNOVER_PATH.write_text(json.dumps(snap_store, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        self._save_intel()
        return {
            "ok": True,
            "refreshed": refreshed,
            "notes": notes,
            "message": f"已完成 {len(refreshed)} 个过期行情类目的保鲜刷新（{', '.join(refreshed)}）。",
        }

    @staticmethod
    def _listing_to_item(row: dict[str, Any]) -> dict[str, Any]:
        it = row.get("item") or {}
        st = (row.get("listing") or {}).get("stash") or {}
        mods: list[str] = []
        for k, tag in (("fracturedMods", "[分裂]"), ("explicitMods", ""), ("desecratedMods", "[渎灵]"), ("implicitMods", "[基底]"), ("enchantMods", "[符文]"), ("runeMods", "[符文]")):
            for m in it.get(k) or []:
                mods.append(f"{tag}{m}")
        nm = str(it.get("name") or "").strip()
        bt = str(it.get("baseType") or it.get("typeLine") or "").strip()
        rar = str(it.get("rarity") or "Rare")
        ft = it.get("frameType")
        if ft == 0: rar = "Normal"
        elif ft == 1: rar = "Magic"
        elif ft == 2: rar = "Rare"
        elif ft == 3: rar = "Unique"
        elif ft == 5: rar = "Currency"
        return {
            "item_id": str(row.get("id") or ""),
            "stash_name": str(st.get("name") or ""),
            "x": int(st.get("x") or 0),
            "y": int(st.get("y") or 0),
            "w": max(1, int(it.get("w") or 1)),
            "h": max(1, int(it.get("h") or 1)),
            "name": nm,
            "base_type": bt,
            "display_name": f"{nm} {bt}".strip() if nm and bt and nm != bt else (nm or bt),
            "slot": bt,
            "rarity": rar,
            "ilvl": int(it.get("ilvl") or 0),
            "corrupted": bool(it.get("corrupted", False)),
            "stack_size": int(it.get("stackSize") or 1),
            "icon": str(it.get("icon") or ""),
            "mods": mods,
        }

    def _price_ex_from_listings(self, listings: list[dict[str, Any]], is_high_tier: bool = False) -> dict[str, Any]:
        eco = self.scorer.intel.get("economy") or {}
        try:
            import currency_rates as _cr
            rates = _cr.build_trade_currency_map(eco)
        except Exception:
            rates = {
                "exalted": 1.0,
                "divine": float(eco.get("divine_to_exalted") or 120.0),
                "chaos": float(eco.get("chaos_to_exalted") or 2.0),
                "vaal": float(eco.get("vaal_to_exalted") or 1.5),
                "annul": float(eco.get("annul_to_exalted") or 15.0),
            }
        samples: list[tuple[float, str]] = []
        for row in listings:
            p = (row.get("listing") or {}).get("price") or {}
            amt = float(p.get("amount") or 0)
            cur = str(p.get("currency") or "")
            ex_v = amt * rates.get(cur, 0.0)
            if ex_v > 0:
                samples.append((ex_v, f"{amt:g} {cur}"))
        if not samples:
            return {"estimated_ex": 0.0, "sample_count": 0, "sample_texts": [], "confidence": "low"}
        samples.sort(key=lambda x: x[0])
        n = len(samples)
        trimmed = samples
        if n >= 5:
            lo = int(math.floor(n * 0.10))
            hi = int(math.floor(n * 0.20))
            trimmed = samples[lo : max(lo + 1, n - hi)]
        pct = 0.50 if is_high_tier else 0.30
        idx = min(len(trimmed) - 1, max(0, int(math.floor((len(trimmed) - 1) * pct))))
        return {
            "estimated_ex": round(trimmed[idx][0], 1),
            "sample_count": n,
            "sample_texts": [lbl for _, lbl in samples[:5]],
            "confidence": "high" if n >= 8 else ("medium" if n >= 4 else "low"),
        }

    def price_item_live(self, item: dict[str, Any], scored: dict[str, Any]) -> dict[str, Any]:
        """3 轮自适应国服异步市集查价（若未配置 Cookie 则自动使用 P2V-Score 离线校准估价）。"""
        rarity = str(item.get("rarity") or "Rare")
        score = float(scored.get("score") or 0.0)
        offline_ex = score_to_estimated_ex(score, self.scorer.intel)

        if rarity == "Currency":
            mats = self.scorer.intel.get("crafting_materials_ex") or {}
            eco = self.scorer.intel.get("economy") or {}
            bt = str(item.get("base_type") or item.get("name") or "")
            unit = float(mats.get(bt) or (eco.get("divine_to_exalted", 120.0) if "神圣" in bt else (1.0 if "崇高" in bt else 0.5)))
            stk = max(1, int(item.get("stack_size") or 1))
            return {"live": False, "estimated_ex": round(unit * stk, 1), "unit_ex": unit, "sample_count": 0, "sample_texts": [f"单价 {unit}E × {stk}"], "confidence": "high", "reason": "通货汇率直算"}

        if score < 32.0 and rarity not in ("Unique", "Normal"):
            return {"live": False, "estimated_ex": offline_ex, "sample_count": 0, "sample_texts": [], "confidence": "high", "reason": "L0 数学打分低于 32 分，直接淘汰省流"}

        if not self.trade.cookie:
            return {"live": False, "estimated_ex": offline_ex, "sample_count": 0, "sample_texts": [], "confidence": "offline", "reason": "未填国服 Cookie，当前为 P2V 离线行情曲线估价"}

        try:
            # 暗金直查
            if rarity.lower() == "unique":
                q: dict[str, Any] = {"status": {"option": "any"}, "filters": {"trade_filters": {"disabled": False, "filters": {"collapse": {"option": "true"}, "price": {"option": "exalted_divine", "min": 1}}}}}
                if item.get("name"):
                    q["name"] = re.sub(r"\s*\([^)]*\)\s*", "", str(item["name"])).strip()
                if item.get("base_type"):
                    q["type"] = str(item["base_type"])
                r = self.trade.search_and_fetch({"query": q, "sort": {"price": "asc"}}, fetch_limit=15)
                pr = self._price_ex_from_listings(r["listings"], is_high_tier=(score >= 76))
                return {"live": True, **pr, "market_total": r["total"], "trade_url": r["web_url"], "reason": f"暗金直查命中 {r['total']} 条"}

            # 稀有/魔法：用打分机提炼的同流派核心词缀做 2~3 轮自适应查价
            smap = self.trade.ensure_stat_map()
            mods_ev = sorted(
                [m for m in (scored.get("breakdown", {}).get("mod_evaluations") or []) if float(m.get("u_score", 0)) >= 0.45 and not str(m.get("text", "")).startswith(("[符文]", "[基底]"))],
                key=lambda x: float(x.get("u_score", 0)),
                reverse=True,
            )
            matched_filters: list[tuple[str, float]] = []
            for m in mods_ev[:4]:
                clean_t = re.sub(r"^\[[^\]]+\]\s*", "", str(m.get("text") or ""))
                sid = smap.get(normalize_stat_template(clean_t))
                nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", clean_t)]
                val = (nums[0] + nums[1]) / 2.0 if len(nums) >= 2 and re.search(r"\d+\s*[-—~至]\s*\d+", clean_t) else (nums[0] if nums else 0.0)
                if sid:
                    matched_filters.append((sid, val))

            if not matched_filters:
                return {"live": False, "estimated_ex": offline_ex, "sample_count": 0, "sample_texts": [], "confidence": "offline", "reason": "词缀模板未匹配到国服 stat_id，采用 P2V 数学模型估价"}

            slot_to_cat = {"weapon_attack": "weapon", "weapon_caster": "weapon", "boots": "armour.boots", "armour": "armour", "amulet": "accessory.amulet", "ring": "accessory.ring", "belt": "accessory.belt", "quiver": "armour.quiver", "jewel": "jewel"}
            t_cat = slot_to_cat.get(str(scored.get("slot_group") or ""), "")

            last_res: dict[str, Any] | None = None
            for rnd, take_n, mult in ((1, min(4, len(matched_filters)), 0.88), (2, min(2, len(matched_filters)), 0.78)):
                st_filts = [{"id": sid, "value": {"min": round(v * mult, 1)}} if v > 0 else {"id": sid} for sid, v in matched_filters[:take_n]]
                tf: dict[str, Any] = {"rarity": {"option": "nonunique"}}
                if t_cat:
                    tf["category"] = {"option": t_cat}
                payload = {
                    "query": {
                        "status": {"option": "any"},
                        "stats": [{"type": "and", "filters": st_filts}],
                        "filters": {
                            "type_filters": {"disabled": False, "filters": tf},
                            "trade_filters": {"disabled": False, "filters": {"collapse": {"option": "true"}, "indexed": {"option": "2weeks"}, "price": {"option": "exalted_divine", "min": 1}}},
                        },
                    },
                    "sort": {"price": "asc"},
                }
                r = self.trade.search_and_fetch(payload, fetch_limit=15)
                last_res = r
                if r["total"] >= 3:
                    pr = self._price_ex_from_listings(r["listings"], is_high_tier=(score >= 76))
                    return {"live": True, **pr, "market_total": r["total"], "trade_url": r["web_url"], "reason": f"第{rnd}轮自适应命中 {r['total']} 条"}

            # 孤品稀缺保护（0~2 样本但高分 S/S+）
            if score >= 78.0:
                est = round(max(offline_ex, 120.0) * 1.4, 1)
                return {"live": True, "estimated_ex": est, "sample_count": 0, "sample_texts": ["市集孤品稀缺"], "confidence": "low", "trade_url": (last_res or {}).get("web_url", ""), "reason": "高分孤品(市集同款<3条)，建议按孤品溢价高价试挂"}
            return {"live": False, "estimated_ex": offline_ex, "sample_count": 0, "sample_texts": [], "confidence": "low", "reason": "市集样本过少，采用 P2V 数学模型估价"}
        except Exception as e:
            return {"live": False, "estimated_ex": offline_ex, "sample_count": 0, "sample_texts": [], "confidence": "offline", "reason": f"市集查询跳过({e})，回退 P2V 离线估价"}

    def appraise_single_item(
        self,
        item: dict[str, Any],
        live_price: bool = True,
        check_freshness: bool = True,
    ) -> dict[str, Any]:
        """单项完整鉴宝（四态分流：拆解 / 直接上架 / 🔨 可做装 / ✨ 自用提升），并记入实战校准账本。"""
        scored = self.scorer.score_item(item)
        sg = str(scored.get("slot_group") or "armour")

        freshness_note = ""
        if check_freshness:
            stale = self.check_stale_categories([sg, "currency_rates"])
            if stale:
                ref = self.refresh_categories(stale, force=False)
                freshness_note = ref.get("message") or ref.get("error") or ""

        if str(item.get("rarity") or "") == "Currency":
            market = self.price_item_live(item, scored)
        elif live_price:
            market = self.price_item_live(item, scored)
        else:
            market = {
                "live": False,
                "estimated_ex": score_to_estimated_ex(float(scored.get("score") or 0), self.scorer.intel),
                "sample_count": 0,
                "sample_texts": [],
                "confidence": "offline",
                "reason": "离线快速打分模式",
            }
        est_ex = float(market.get("estimated_ex") or 0.0)
        craft_eval = self.crafter.evaluate(item, mode="profit", market_value_ex=est_ex)
        div_rate = float((self.scorer.intel.get("economy") or {}).get("divine_to_exalted") or 120.0)
        vendor_th = float((self.config.get("pricing") or {}).get("vendor_threshold_exalted") or 5.0)

        # 四态最终决策
        self_up = craft_eval.get("self_upgrade") or {}
        if est_ex < vendor_th and not craft_eval.get("is_craft_candidate") and not self_up.get("is_self_upgrade"):
            verdict = "junk"
            action = "拆 / 卖店"
            short_badge = "拆"
            tier_class = "junk"
        elif craft_eval.get("is_craft_candidate"):
            verdict = "craft"
            low_b = (craft_eval.get("low_risk_tier") or {}).get("best") or (craft_eval.get("high_risk_tier") or {}).get("best")
            ev_s = f"+{int(round(low_b['ev_ex']))}E" if low_b else ""
            action = f"可做装增值 (现估 {est_ex:g}E，期望 {ev_s})"
            short_badge = f"🔨{ev_s}" if ev_s else "🔨做"
            tier_class = "high" if float(scored.get("score") or 0) >= 70 else "mid"
        else:
            verdict = "sell"
            if est_ex >= div_rate * 0.9:
                dv = round(est_ex / div_rate, 1)
                action = f"挂 {dv:g} D"
                short_badge = f"{dv:g}D"
                tier_class = "jackpot" if dv >= 5 else "high"
            else:
                ex_r = max(5, int(round(est_ex / 5.0) * 5)) if est_ex >= 10 else max(1, int(round(est_ex)))
                action = f"挂 {ex_r} E"
                short_badge = f"{ex_r}E"
                tier_class = "mid" if ex_r >= 40 else "low"

        if self_up.get("is_self_upgrade"):
            short_badge = "✨" + short_badge

        result = {
            "ok": True,
            "item": item,
            # 扁平坐标与基础字段（与 WPF 悬浮窗 GameOverlay.ps1 100% 兼容）
            "item_id": item.get("item_id", ""),
            "stash_name": item.get("stash_name", ""),
            "x": int(item.get("x") or 0),
            "y": int(item.get("y") or 0),
            "w": max(1, int(item.get("w") or 1)),
            "h": max(1, int(item.get("h") or 1)),
            "name": item.get("display_name") or item.get("name") or "",
            "base_type": item.get("base_type") or "",
            "rarity": item.get("rarity") or "Rare",
            "ilvl": int(item.get("ilvl") or 0),
            "mods": item.get("mods") or [],
            "score": scored.get("score"),
            "grade": scored.get("grade"),
            "grade_label": scored.get("grade_label"),
            "best_archetype": scored.get("best_archetype"),
            "search_core_mods": scored.get("search_core_mods"),
            "verdict": verdict,
            "action": action,
            "short_badge": short_badge,
            "tier_class": tier_class,
            "tag": scored.get("grade_label"),
            "estimated_ex": round(est_ex, 1),
            "unit_ex": market.get("unit_ex"),
            "value_div": round(est_ex / max(1.0, div_rate), 2),
            "confidence": market.get("confidence", "offline"),
            "sample_count": market.get("sample_count", 0),
            "sample_texts": market.get("sample_texts") or [],
            "trade_url": market.get("trade_url", ""),
            "reason": market.get("reason", ""),
            "is_craft_candidate": bool(craft_eval.get("is_craft_candidate")),
            "craft_badge": craft_eval.get("craft_badge", ""),
            "craft_summary": {
                "affix_slots": craft_eval.get("affix_slots"),
                "low_risk": (craft_eval.get("low_risk_tier") or {}).get("advice", ""),
                "high_risk": (craft_eval.get("high_risk_tier") or {}).get("advice", ""),
            },
            "self_upgrade": self_up,
            "breakdown": scored.get("breakdown"),
            "freshness_note": freshness_note,
            "ts": _now_iso(),
        }

        # 写入实战校准账本（供后续回归自校准）
        if market.get("live") and market.get("sample_count", 0) >= 3 and est_ex > 0:
            try:
                log_entry = {
                    "ts": result["ts"],
                    "name": item.get("display_name") or item.get("name"),
                    "slot_group": sg,
                    "arch_id": (scored.get("breakdown", {}).get("archetype_detail") or {}).get("archetype_id"),
                    "score": scored.get("score"),
                    "offline_ex": score_to_estimated_ex(float(scored.get("score") or 0), self.scorer.intel),
                    "live_ex": est_ex,
                    "samples": market.get("sample_count"),
                }
                with CALIB_LOG_PATH.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
            except Exception:
                pass

        return result

    def scan_my_merchant_tabs(
        self,
        demo: bool = False,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """扫描 3 个 12×12 商店页（鉴宝1,鉴宝2,鉴宝3），支持开工前 3 天按需保鲜与流式渲染回调。"""
        poe_cfg = self.config.get("poe_cn") or {}
        tab_spec = str(poe_cfg.get("stash_name") or "鉴宝1,鉴宝2,鉴宝3")
        target_tabs = [t.strip() for t in re.split(r"[,，;；\|]+", tab_spec) if t.strip()]

        items: list[dict[str, Any]] = []
        if demo:
            items = [
                {"item_id": "d1", "stash_name": "鉴宝1", "x": 0, "y": 0, "w": 2, "h": 4, "name": "暴风之弦", "base_type": "双弦弓", "display_name": "暴风之弦 双弦弓", "slot": "Weapon", "rarity": "Rare", "ilvl": 82, "mods": ["物理伤害提高 172%", "附加 32 - 58 物理伤害", "所有投射物技能等级 +4"]},
                {"item_id": "d2", "stash_name": "鉴宝1", "x": 2, "y": 0, "w": 2, "h": 2, "name": "幽影之踏", "base_type": "丝绸便鞋", "display_name": "幽影之踏 丝绸便鞋", "slot": "Boots", "rarity": "Rare", "ilvl": 82, "mods": ["移动速度提高 35%", "+58 能量护盾上限", "能量护盾提高 102%", "火焰抗性 +43%", "混沌抗性 +25%"]},
                {"item_id": "d3", "stash_name": "鉴宝1", "x": 4, "y": 0, "w": 1, "h": 1, "name": "星辰蓝链", "base_type": "太阳护身符", "display_name": "星辰蓝链 太阳护身符", "slot": "Amulet", "rarity": "Magic", "ilvl": 82, "mods": ["所有法术技能等级 +3", "+48 精魂"]},
                {"item_id": "d4", "stash_name": "鉴宝1", "x": 5, "y": 0, "w": 1, "h": 1, "name": "破旧之戒", "base_type": "红玉戒指", "display_name": "破旧之戒 红玉戒指", "slot": "Ring", "rarity": "Rare", "ilvl": 72, "mods": ["+14 生命上限", "火焰抗性 +11%", "光照范围扩大 10%"]},
                {"item_id": "d5", "stash_name": "鉴宝2", "x": 0, "y": 0, "w": 2, "h": 2, "name": "冰抗甲鞋", "base_type": "铁胫甲", "display_name": "冰抗甲鞋 铁胫甲", "slot": "Boots", "rarity": "Rare", "ilvl": 78, "mods": ["移动速度提高 30%", "+115 生命上限", "冰霜抗性 +38%", "护甲提高 82%"]},
                {"item_id": "d6", "stash_name": "鉴宝2", "x": 2, "y": 0, "w": 2, "h": 4, "name": "欧罗的贡品", "base_type": "君威长剑", "display_name": "欧罗的贡品 君威长剑", "slot": "Weapon", "rarity": "Unique", "ilvl": 82, "mods": ["获得技能: 等级 13 地狱步伐", "附加 250 - 343 基础火焰伤害", "献祭之焰达到上限时，每 1 秒获得 1 个狂怒球"]},
                {"item_id": "d7", "stash_name": "鉴宝3", "x": 0, "y": 0, "w": 1, "h": 1, "name": "剥离石", "base_type": "剥离石", "display_name": "剥离石", "slot": "Currency", "rarity": "Currency", "ilvl": 0, "stack_size": 3, "mods": []},
            ]
        else:
            acc = str(poe_cfg.get("account_name") or "").strip()
            if not acc or "在这里填入" in acc:
                raise RuntimeError("请先在设置中填写国服卖家账号名（如 冰焰GS#3093）与市集 Cookie。")
            tf: dict[str, Any] = {"account": {"input": acc}, "collapse": {"option": None}}
            if poe_cfg.get("use_sentinel_price_filter", True):
                amt = int(poe_cfg.get("sentinel_price_amount") or 9999)
                cur = str(poe_cfg.get("sentinel_price_currency") or "divine")
                tf["price"] = {"option": cur, "min": amt, "max": amt}
            res = self.trade.search_and_fetch({"query": {"status": {"option": "any"}, "filters": {"trade_filters": {"disabled": False, "filters": tf}}}, "sort": {"indexed": "desc"}}, fetch_limit=200)
            for row in res["listings"]:
                it = self._listing_to_item(row)
                sn = it.get("stash_name") or ""
                if not target_tabs or sn in target_tabs or (len(target_tabs) == 1 and sn.startswith(target_tabs[0])):
                    items.append(it)

        # 开工前 3 天按需保鲜：仅检查本批实际涉及的部位！
        touched_cats = ["currency_rates", "crafting_materials"]
        for it in items:
            _, sg = self.scorer.tier_index.resolve_category_for_base(str(it.get("base_type") or ""), str(it.get("slot") or ""))
            if sg not in touched_cats:
                touched_cats.append(sg)
        if not demo:
            stale = self.check_stale_categories(touched_cats)
            if stale:
                if on_event:
                    on_event("status", {"message": f"检测到 {len(stale)} 个部位行情已超 3 天，先自动保鲜刷新..."})
                self.refresh_categories(stale, force=False)

        tabs_present = [t for t in target_tabs if any(it.get("stash_name") == t for it in items)]
        for it in items:
            if it.get("stash_name") and it["stash_name"] not in tabs_present:
                tabs_present.append(it["stash_name"])

        grid_size = int(poe_cfg.get("stash_grid_size") or 12)
        div_rate = float((self.scorer.intel.get("economy") or {}).get("divine_to_exalted") or 120.0)
        if on_event:
            on_event("init", {"grid_size": grid_size, "league": self.trade.league, "stash_name": tab_spec, "stash_tabs": tabs_present, "div_rate": div_rate, "total_items": len(items)})

        # 先做 L0 毫秒级预打分，将垃圾和通货排在最前面优先 0 秒秒出水印！
        pre_scored = [(it, self.scorer.score_item(it)) for it in items]
        pre_scored.sort(key=lambda pair: 0 if (pair[1]["score"] < 32 and pair[0]["rarity"] != "Unique") else (1 if pair[0]["rarity"] == "Currency" else 2))

        results: list[dict[str, Any]] = []
        for it, _ in pre_scored:
            r = self.appraise_single_item(it, live_price=(not demo), check_freshness=False)
            results.append(r)
            if on_event:
                on_event("item", r)

        total_ex = round(sum(float(r["estimated_ex"]) for r in results), 1)
        summary = {
            "total_items": len(results),
            "total_ex": total_ex,
            "total_div": round(total_ex / max(1.0, div_rate), 2),
            "junk": sum(1 for r in results if r["verdict"] == "junk"),
            "craft": sum(1 for r in results if r["verdict"] == "craft"),
            "sell": sum(1 for r in results if r["verdict"] == "sell"),
            "self_upgrade": sum(1 for r in results if (r.get("self_upgrade") or {}).get("is_self_upgrade")),
            "low": sum(1 for r in results if r["tier_class"] == "low"),
            "mid": sum(1 for r in results if r["tier_class"] == "mid"),
            "high": sum(1 for r in results if r["tier_class"] == "high"),
            "jackpot": sum(1 for r in results if r["tier_class"] == "jackpot"),
        }
        payload = {
            "ok": True,
            "is_demo": demo,
            "generated": _now_iso(),
            "league": self.trade.league,
            "stash_name": tab_spec,
            "stash_tabs": tabs_present,
            "grid_size": grid_size,
            "div_rate": div_rate,
            "summary": summary,
            "ai_usage": {"calls": 0, "cost_cny": 0.0},
            "results": results,
        }
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        (REPORTS_DIR / "latest_scan.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # 同步一份到旧 appraiser reports 目录，让现有 GameOverlay.ps1 也能无缝读取！
        legacy_latest = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-cn-appraiser\reports\latest_scan.json")
        if legacy_latest.parent.exists():
            try:
                legacy_latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        if on_event:
            on_event("done", payload)
        return payload

    def calibrate_from_ledger(self) -> dict[str, Any]:
        """从实战校准账本 (calibration_log.jsonl) 统计预测分与实查价的偏差并微调流派热度。"""
        if not CALIB_LOG_PATH.exists():
            return {"ok": False, "error": "尚无实战查价账本记录（使用国服市集查价后会自动累积）。"}
        rows = []
        for ln in CALIB_LOG_PATH.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    pass
        if len(rows) < 5:
            return {"ok": True, "count": len(rows), "message": f"当前已累计 {len(rows)} 条实战记录（满 5 条以上可自动回归微调权重）。"}
        by_arch: dict[str, list[float]] = {}
        for r in rows[-200:]:
            aid = r.get("arch_id")
            off = float(r.get("offline_ex") or 0)
            live = float(r.get("live_ex") or 0)
            if aid and off > 1 and live > 1:
                lr = math.log(live / off)
                # 离群值硬截断：剔除超出 [-1.6, +1.6]（约 5 倍偏差）的极端异常单，彻底防止 RMT/标错价污染回归！
                if -1.6 <= lr <= 1.6:
                    by_arch.setdefault(aid, []).append(lr)
        adjustments = []
        for sg_archs in (self.scorer.intel.get("slot_archetypes") or {}).values():
            for arch in sg_archs:
                aid = arch.get("id")
                if aid in by_arch and len(by_arch[aid]) >= 3:
                    mean_log = sum(by_arch[aid]) / len(by_arch[aid])
                    old_h = float(arch.get("heat", 1.15))
                    new_h = round(max(0.85, min(1.45, old_h + max(-0.08, min(0.08, mean_log * 0.15)))), 3)
                    arch["heat"] = new_h
                    adjustments.append(f"{aid}: {old_h} -> {new_h} (n={len(by_arch[aid])})")
        if adjustments:
            self._save_intel()
        return {"ok": True, "count": len(rows), "adjustments": adjustments, "message": f"已基于 {len(rows)} 条实战记录完成校准，调整 {len(adjustments)} 个流派热度。"}
