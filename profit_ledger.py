#!/usr/bin/env python3
"""
PoE2 Vault (P2V) 全自动成交记账与 F7 做装工单账本模块 (profit_ledger.py)
- 零读内存、纯官方接口：通过国服 1.0 官方异步交易历史 API (`GET /api/trade2/history/poe2/{league}`) 拉取真实已成交订单
- 自爆底材机会成本分账：
  * 低价/难卖自爆底材 (< 5E)：机会成本自动记 0E
  * 高价值自爆底材 (>= 10E)：自动按公允裸卖价记为机会成本，同时汇报「纯做装加工净利」与「实际落袋总收入」
  * 市集买入底材：按实际买入价计入成本
- 自动核销闭环：
  * 真实成交单自动按装备名称/基底/词缀匹配在制 F7 工单并结算纯做装净利
  * 非做装品自动归入「刷图打宝直接变现」账本，并自动写入 calibration_log.jsonl 反哺打分模型！
- 无 Cookie 时保留 1 秒手动确认售出/撤单兜底
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from craft_engine import score_to_estimated_ex
from scoring_engine import VAULT_ROOT
from trade_engine import CALIB_LOG_PATH, VaultMarketManager

LEDGER_PATH = VAULT_ROOT / "craft_ledger.json"


def _now_iso() -> str:
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _today_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def _infer_subsystem(craft_eval: dict[str, Any] | None, rarity: str) -> str:
    if not craft_eval:
        return "white_blue_starter" if rarity.lower() in ("normal", "magic") else "abyss_desecration_loop"
    best = (craft_eval.get("low_risk_tier") or {}).get("best") or (craft_eval.get("high_risk_tier") or {}).get("best") or {}
    sid = str(best.get("step_id") or "")
    if "abyss" in sid or "light" in sid:
        return "abyss_desecration_loop"
    if "cryst" in sid:
        return "verisium_alloy_crystallisation"
    if "essence" in sid:
        return "essence_blue_to_rare"
    if "forgemark" in sid:
        return "forgemark_fracture_lock"
    if "catalyst" in sid or "homog" in sid:
        return "catalyst_homogenising_omen"
    if "finish" in sid:
        return "socket_bonded_anoint_finish"
    if "sacrifice" in sid or "architect" in sid or "vaal" in sid:
        return "post_corrupt_sacrifice_architect"
    return "white_blue_starter"


class ProfitLedgerManager:
    """管理 F7 做装工单、官方异步成交自动核销、刷图直卖收益与各玩法实战利润汇总。"""

    def __init__(self, market_mgr: VaultMarketManager) -> None:
        self.market = market_mgr
        self.data: dict[str, Any] = self._load()

    def _default_store(self) -> dict[str, Any]:
        return {
            "version": "p2v-ledger-1.1",
            "synced_trade_ids": [],
            "last_history_sync": "",
            "craft_orders": [],
            "direct_sales": [],
            "filtered_transfers": [],
        }

    def _load(self) -> dict[str, Any]:
        if LEDGER_PATH.exists():
            try:
                raw = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base = self._default_store()
                    base.update(raw)
                    return base
            except Exception:
                pass
        return self._default_store()

    def _save(self) -> None:
        LEDGER_PATH.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _div_rate(self) -> float:
        return float((self.market.scorer.intel.get("economy") or {}).get("divine_to_exalted") or 120.0)

    def _price_to_ex(self, amount: float, currency: str) -> float:
        eco = self.market.scorer.intel.get("economy") or {}
        rates = {
            "exalted": 1.0,
            "divine": float(eco.get("divine_to_exalted") or 120.0),
            "chaos": float(eco.get("chaos_to_exalted") or 2.0),
            "vaal": float(eco.get("vaal_to_exalted") or 1.5),
            "annul": float(eco.get("annul_to_exalted") or 15.0),
        }
        return round(float(amount) * rates.get(str(currency or "").lower(), 0.0), 1)

    def _recalc_order(self, o: dict[str, Any]) -> None:
        mat_sum = round(sum(float(m.get("cost_ex") or 0.0) for m in (o.get("materials_used") or [])), 2)
        o["total_material_cost_ex"] = mat_sum
        base_cost = float(o.get("base_opportunity_cost_ex") or 0.0)
        if o.get("status") == "sold" and o.get("sold_price_ex") is not None:
            sp = float(o["sold_price_ex"])
            o["craft_net_profit_ex"] = round(sp - base_cost - mat_sum, 1)
            o["total_cash_gain_ex"] = round(sp - mat_sum, 1) if o.get("base_source") == "dropped" else o["craft_net_profit_ex"]
        else:
            o["craft_net_profit_ex"] = None
            o["total_cash_gain_ex"] = None

    def upsert_order_from_f7(self, item: dict[str, Any], profit_eval: dict[str, Any] | None = None) -> dict[str, Any]:
        """每次按 F7 送入做装/刷新状态时，自动建账或更新当前在制做装工单（含自爆底材机会成本分账）。"""
        bt = str(item.get("base_type") or item.get("name") or "")
        ilvl = int(item.get("ilvl") or 0)
        dname = str(item.get("display_name") or item.get("name") or bt)
        cur_val = float((profit_eval or {}).get("current_value_ex") or 0.0)
        rarity = str(item.get("rarity") or "Rare")
        sg = str(((profit_eval or {}).get("scored") or {}).get("slot_group") or "armour")

        # 查找最近一条同底材+同物等的活跃在制工单
        existing = None
        for o in self.data["craft_orders"]:
            if o.get("status") in ("active", "listed") and o.get("base_type") == bt and int(o.get("ilvl") or 0) == ilvl:
                existing = o
                break

        now_s = _now_iso()
        if existing:
            existing["item_name"] = dname
            existing["latest_mods"] = list(item.get("mods") or [])
            existing["latest_est_ex"] = round(cur_val, 1)
            existing["steps_count"] = int(existing.get("steps_count") or 1) + 1
            existing["updated_at"] = now_s
            self._recalc_order(existing)
            self._save()
            return existing

        # 新建工单：默认按自爆底材智能估算机会成本（<5E 视为免费试水料=0E；>=5E 按公允裸卖价 0.85 折记机会成本）
        opp_cost = 0.0 if cur_val < 5.0 else round(cur_val * 0.85, 1)
        order = {
            "order_id": "ord_" + uuid.uuid4().hex[:8],
            "created_at": now_s,
            "updated_at": now_s,
            "status": "active",
            "item_name": dname,
            "base_type": bt,
            "slot_group": sg,
            "ilvl": ilvl,
            "subsystem": _infer_subsystem(profit_eval, rarity),
            "base_source": "dropped",
            "base_raw_est_ex": round(cur_val, 1),
            "base_opportunity_cost_ex": opp_cost,
            "materials_used": [],
            "total_material_cost_ex": 0.0,
            "latest_mods": list(item.get("mods") or []),
            "latest_est_ex": round(cur_val, 1),
            "steps_count": 1,
            "sold_price_ex": None,
            "sold_price_display": "",
            "sold_at": "",
            "sold_trade_id": "",
            "craft_net_profit_ex": None,
            "total_cash_gain_ex": None,
        }
        self.data["craft_orders"].insert(0, order)
        self.data["craft_orders"] = self.data["craft_orders"][:200]
        self._save()
        return order

    def add_material_cost(self, order_id: str, material: str, qty: float = 1.0, custom_unit_ex: float | None = None) -> dict[str, Any]:
        for o in self.data["craft_orders"]:
            if o.get("order_id") == order_id:
                unit = float(custom_unit_ex) if (custom_unit_ex is not None and custom_unit_ex >= 0) else self.market.crafter._mat_cost(material, 1.0)
                cost = round(unit * max(0.1, float(qty)), 2)
                o.setdefault("materials_used", []).append({
                    "ts": _now_iso(),
                    "material": material,
                    "qty": qty,
                    "unit_ex": round(unit, 2),
                    "cost_ex": cost,
                })
                o["updated_at"] = _now_iso()
                self._recalc_order(o)
                self._save()
                return {"ok": True, "order": o}
        return {"ok": False, "error": "未找到对应做装工单"}

    def update_order_base(self, order_id: str, base_source: str, base_cost_ex: float, subsystem: str | None = None) -> dict[str, Any]:
        for o in self.data["craft_orders"]:
            if o.get("order_id") == order_id:
                o["base_source"] = "bought" if base_source == "bought" else "dropped"
                o["base_opportunity_cost_ex"] = round(max(0.0, float(base_cost_ex)), 1)
                if subsystem:
                    o["subsystem"] = subsystem
                o["updated_at"] = _now_iso()
                self._recalc_order(o)
                self._save()
                return {"ok": True, "order": o}
        return {"ok": False, "error": "未找到对应做装工单"}

    def settle_order_manual(self, order_id: str, status: str, sold_amount: float = 0.0, sold_currency: str = "exalted") -> dict[str, Any]:
        for o in self.data["craft_orders"]:
            if o.get("order_id") == order_id:
                o["status"] = status
                o["updated_at"] = _now_iso()
                if status == "sold":
                    ex_v = self._price_to_ex(sold_amount, sold_currency)
                    o["sold_price_ex"] = ex_v
                    o["sold_price_display"] = f"{sold_amount:g} {'D' if sold_currency == 'divine' else 'E'}"
                    o["sold_at"] = _now_iso()
                self._recalc_order(o)
                self._save()
                return {"ok": True, "order": o}
        return {"ok": False, "error": "未找到对应做装工单"}

    def _match_open_order(self, item_name: str, base_type: str, mods: list[str]) -> dict[str, Any] | None:
        mod_set = set(mods or [])
        best_o = None
        best_score = 0
        for o in self.data["craft_orders"]:
            if o.get("status") not in ("active", "listed"):
                continue
            sc = 0
            if base_type and o.get("base_type") == base_type:
                sc += 2
            if item_name and item_name in str(o.get("item_name") or ""):
                sc += 3
            overlap = len(mod_set & set(o.get("latest_mods") or []))
            sc += overlap * 2
            if sc > best_score and sc >= 3:
                best_score = sc
                best_o = o
        return best_o

    def _check_rmt_or_transfer(
        self,
        it: dict[str, Any],
        mods: list[str],
        sold_ex: float,
        div_rate: float,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """
        非正常成交 / 线下通货转账防火墙：
        返回 (is_filtered, reason, scored_dict_or_none)。
        绝不误杀暗金、通货、高分装备(>=68分)或含 >=2 条 T1/T2 有效词缀的装备。
        """
        rar = str(it.get("rarity") or "").lower()
        ft = it.get("frameType")
        if ft == 3 or rar == "unique" or ft == 5 or rar == "currency":
            return False, "", None

        nm = str(it.get("name") or "").strip()
        bt = str(it.get("baseType") or it.get("typeLine") or it.get("base_type") or "").strip()
        ilvl = int(it.get("ilvl") or 0)
        is_normal = (ft == 0 or rar == "normal")
        prem_bases = self.market.scorer.intel.get("premium_bases") or {}

        # 规则 C：普通低物等白装（非 T0 高物等底材）却以 >= 0.5D 成交 -> 必为通货转账
        if is_normal and sold_ex >= max(30.0, div_rate * 0.5) and not (ilvl >= 81 and bt in prem_bases):
            return True, f"普通白装({bt or nm}, ilvl {ilvl})以 {sold_ex:g}E 成交，疑似通货转账/线下单", None

        sc = self.market.scorer.score_item({
            "name": nm or bt,
            "base_type": bt or nm,
            "slot": bt or nm,
            "rarity": "Magic" if (ft == 1 or rar == "magic") else ("Normal" if is_normal else "Rare"),
            "ilvl": ilvl or 75,
            "mods": mods,
        })
        score = float(sc.get("score") or 0.0)
        off_ex = score_to_estimated_ex(score, self.market.scorer.intel)
        mods_ev = (sc.get("breakdown") or {}).get("mod_evaluations") or []
        t12_cnt = sum(1 for m in mods_ev if str(m.get("tier") or "").startswith(("T1/", "T2/")) and float(m.get("u_score") or 0) >= 0.75)

        # 豁免真正的高价值装备
        if score >= 68.0 or t12_cnt >= 2:
            return False, "", sc

        # 规则 A：明显垃圾装 (< 35 分且非高物等顶级底材) 却以 >= 0.5D 成交
        if score < 35.0 and sold_ex >= max(30.0, div_rate * 0.5) and not (ilvl >= 82 and bt in prem_bases):
            return True, f"P2V 仅 {score} 分(D/C级垃圾)却以 {sold_ex:g}E 成交，判定为通货转账/线下单（已隔离防污染）", sc

        # 规则 B：极端离群倍率（成交价 >= 1.5D 且超出离线估价 >= 8 倍，且无双 T1/T2）
        if sold_ex >= max(150.0, div_rate * 1.5) and (sold_ex / max(5.0, off_ex)) >= 8.0:
            return True, f"P2V {score} 分(估约 {off_ex:g}E)却以 {sold_ex:g}E 成交({sold_ex/max(5.0,off_ex):.1f}倍离群)，疑似通货转账（已隔离）", sc

        return False, "", sc

    def restore_filtered_transfer(self, trade_id: str) -> dict[str, Any]:
        """若某件冷门特殊装被防火墙误隔离，支持用户 1 键恢复为正常打宝成交并计入利润。"""
        flist = self.data.get("filtered_transfers") or []
        for idx, rec in enumerate(flist):
            if rec.get("trade_id") == trade_id:
                item = flist.pop(idx)
                item.pop("filter_reason", None)
                self.data.setdefault("direct_sales", []).insert(0, item)
                self._save()
                return {"ok": True, "message": f"已将 [{item.get('item_name')}] 恢复为正常打宝成交记录。"}
        return {"ok": False, "error": "未找到该隔离记录"}

    def ingest_history_entries(self, raw_entries: list[dict[str, Any]]) -> dict[str, Any]:
        """
        将官方异步交易历史条目入账（自动去重 + 通货转账防火墙隔离 + 匹配 F7 工单核销 + 非做装品记打宝直卖 + 反哺校准账本）。
        """
        seen = set(self.data.get("synced_trade_ids") or [])
        matched_orders = []
        new_direct = []
        new_filtered = []
        div_rate = self._div_rate()

        for row in raw_entries:
            tid = str(row.get("id") or row.get("item_id") or "")
            if not tid:
                tid = f"h_{row.get('time', '')}_{(row.get('item') or {}).get('name', '')}_{(row.get('price') or {}).get('amount', '')}"
            if tid in seen:
                continue

            it = row.get("item") or {}
            pr = row.get("price") or ((row.get("listing") or {}).get("price") or {})
            amt = float(pr.get("amount") or 0.0)
            cur = str(pr.get("currency") or "exalted")
            sold_ex = self._price_to_ex(amt, cur)
            if sold_ex <= 0:
                continue

            nm = str(it.get("name") or "").strip()
            bt = str(it.get("baseType") or it.get("typeLine") or it.get("base_type") or "").strip()
            dname = f"{nm} ({bt})" if nm and bt and nm != bt else (nm or bt or "未知物品")
            mods: list[str] = []
            for k in ("fracturedMods", "explicitMods", "desecratedMods", "implicitMods", "mods"):
                for m in (it.get(k) or []):
                    mods.append(str(m))
            sold_ts = str(row.get("time") or _now_iso())
            disp_p = f"{amt:g} {'D' if cur == 'divine' else ('E' if cur == 'exalted' else cur)}"

            seen.add(tid)

            # 0. 通货转账 / 线下交易防火墙（绝不让垃圾装挂高价污染行情库或虚增利润！）
            is_rmt, rmt_reason, pre_sc = self._check_rmt_or_transfer(it, mods, sold_ex, div_rate)
            if is_rmt:
                f_rec = {
                    "trade_id": tid,
                    "ts": sold_ts,
                    "item_name": dname,
                    "base_type": bt,
                    "sold_ex": sold_ex,
                    "sold_div": round(sold_ex / max(1.0, div_rate), 2),
                    "price_display": disp_p,
                    "filter_reason": rmt_reason,
                }
                self.data.setdefault("filtered_transfers", []).insert(0, f_rec)
                self.data["filtered_transfers"] = self.data["filtered_transfers"][:100]
                new_filtered.append(f_rec)
                continue

            # 1. 尝试匹配在制 F7 做装工单
            order = self._match_open_order(nm or dname, bt, mods)
            if order:
                order["status"] = "sold"
                order["sold_price_ex"] = sold_ex
                order["sold_price_display"] = disp_p
                order["sold_at"] = sold_ts
                order["sold_trade_id"] = tid
                order["updated_at"] = _now_iso()
                self._recalc_order(order)
                matched_orders.append({
                    "order_id": order["order_id"],
                    "item_name": order["item_name"],
                    "sold_price_display": disp_p,
                    "craft_net_profit_ex": order["craft_net_profit_ex"],
                    "total_cash_gain_ex": order["total_cash_gain_ex"],
                })
            else:
                # 2. 未命中做装工单 -> 归入「打宝直接变现收入」
                rec = {
                    "trade_id": tid,
                    "ts": sold_ts,
                    "item_name": dname,
                    "base_type": bt,
                    "sold_ex": sold_ex,
                    "sold_div": round(sold_ex / max(1.0, div_rate), 2),
                    "price_display": disp_p,
                }
                self.data["direct_sales"].insert(0, rec)
                self.data["direct_sales"] = self.data["direct_sales"][:300]
                new_direct.append(rec)

            # 3. 通过防火墙的真实成交单才反哺 calibration_log.jsonl（黄金级真实成交样本！）
            if mods:
                try:
                    sc = pre_sc or self.market.scorer.score_item({
                        "name": nm or dname,
                        "base_type": bt or nm,
                        "slot": bt or nm,
                        "rarity": str(it.get("rarity") or "Rare"),
                        "ilvl": int(it.get("ilvl") or 80),
                        "mods": mods,
                    })
                    log_entry = {
                        "ts": sold_ts,
                        "source": "real_async_sale",
                        "name": dname,
                        "slot_group": sc.get("slot_group"),
                        "arch_id": (sc.get("breakdown", {}).get("archetype_detail") or {}).get("archetype_id"),
                        "score": sc.get("score"),
                        "offline_ex": score_to_estimated_ex(float(sc.get("score") or 0), self.market.scorer.intel),
                        "live_ex": sold_ex,
                        "samples": 99,
                    }
                    with CALIB_LOG_PATH.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                except Exception:
                    pass

        self.data["synced_trade_ids"] = list(seen)[-1000:]
        self.data["last_history_sync"] = _now_iso()
        self._save()
        filt_note = f"，拦截隔离 {len(new_filtered)} 笔疑似通货转账单（未污染行情与利润）" if new_filtered else ""
        return {
            "ok": True,
            "matched_craft_orders": matched_orders,
            "new_direct_sales": new_direct,
            "filtered_transfers": new_filtered,
            "message": f"成交同步完成：自动核销 {len(matched_orders)} 笔做装工单，新增 {len(new_direct)} 笔打宝直卖{filt_note}！",
        }

    def sync_cn_trade_history(self) -> dict[str, Any]:
        """调用国服 1.0 官方异步交易历史 API (`GET /api/trade2/history/poe2/{league}`) 全自动拉取已售出记录。"""
        if not self.market.trade.cookie:
            return {
                "ok": False,
                "error": "尚未填写国服市集 Cookie，无法拉取官网异步成交历史（请先在设置页填入 Cookie，或点击工单右侧手动 1 键核销）。",
            }
        league_esc = urllib.parse.quote(self.market.trade.league)
        base = self.market.trade.base_url
        last_err = ""
        for path in (f"/api/trade2/history/poe2/{league_esc}", f"/api/trade2/history/{league_esc}"):
            try:
                resp = self.market.trade.request_json("GET", base + path, use_auth=True, retries=2)
                entries = resp.get("result") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
                if isinstance(entries, list):
                    return self.ingest_history_entries(entries)
            except Exception as e:
                last_err = str(e)
        return {"ok": False, "error": f"拉取国服官网成交历史失败：{last_err}"}

    def get_realized_stats_by_subsystem(self) -> dict[str, dict[str, Any]]:
        """按做装子系统聚合真实已实现净利润（供「赛季利润雷达」做理论 vs 实战双列对比！）。"""
        agg: dict[str, dict[str, Any]] = {}
        for o in self.data.get("craft_orders") or []:
            if o.get("status") != "sold" or o.get("craft_net_profit_ex") is None:
                continue
            sid = str(o.get("subsystem") or "other")
            row = agg.setdefault(sid, {"count": 0, "total_net_ex": 0.0, "total_cost_ex": 0.0, "wins": 0})
            net = float(o["craft_net_profit_ex"])
            cost = float(o.get("base_opportunity_cost_ex") or 0.0) + float(o.get("total_material_cost_ex") or 0.0)
            row["count"] += 1
            row["total_net_ex"] += net
            row["total_cost_ex"] += max(1.0, cost)
            if net > 0:
                row["wins"] += 1
        out: dict[str, dict[str, Any]] = {}
        for sid, r in agg.items():
            cnt = max(1, r["count"])
            out[sid] = {
                "count": r["count"],
                "avg_net_ex": round(r["total_net_ex"] / cnt, 1),
                "total_net_ex": round(r["total_net_ex"], 1),
                "realized_roi_pct": round((r["total_net_ex"] / max(1.0, r["total_cost_ex"])) * 100.0, 1),
                "win_rate_pct": round((r["wins"] / cnt) * 100.0, 1),
            }
        return out

    def get_dashboard_summary(self) -> dict[str, Any]:
        div_rate = self._div_rate()
        today = _today_str()
        orders = self.data.get("craft_orders") or []
        direct = self.data.get("direct_sales") or []

        sold_orders = [o for o in orders if o.get("status") == "sold"]
        active_orders = [o for o in orders if o.get("status") in ("active", "listed")]

        craft_net_total = round(sum(float(o.get("craft_net_profit_ex") or 0.0) for o in sold_orders), 1)
        craft_cash_total = round(sum(float(o.get("total_cash_gain_ex") or 0.0) for o in sold_orders), 1)
        direct_total = round(sum(float(d.get("sold_ex") or 0.0) for d in direct), 1)
        today_cash = round(
            sum(float(o.get("total_cash_gain_ex") or 0.0) for o in sold_orders if str(o.get("sold_at") or "").startswith(today))
            + sum(float(d.get("sold_ex") or 0.0) for d in direct if str(d.get("ts") or "").startswith(today)),
            1,
        )

        return {
            "ok": True,
            "div_rate": div_rate,
            "last_history_sync": self.data.get("last_history_sync") or "",
            "summary": {
                "active_craft_count": len(active_orders),
                "sold_craft_count": len(sold_orders),
                "direct_sales_count": len(direct),
                "craft_net_profit_ex": craft_net_total,
                "craft_net_profit_div": round(craft_net_total / max(1.0, div_rate), 2),
                "direct_sales_ex": direct_total,
                "direct_sales_div": round(direct_total / max(1.0, div_rate), 2),
                "grand_cash_gain_ex": round(craft_cash_total + direct_total, 1),
                "grand_cash_gain_div": round((craft_cash_total + direct_total) / max(1.0, div_rate), 2),
                "today_cash_ex": today_cash,
                "today_cash_div": round(today_cash / max(1.0, div_rate), 2),
            },
            "realized_by_subsystem": self.get_realized_stats_by_subsystem(),
            "active_orders": active_orders[:30],
            "sold_orders": sold_orders[:30],
            "direct_sales": direct[:40],
            "filtered_transfers": (self.data.get("filtered_transfers") or [])[:30],
        }
