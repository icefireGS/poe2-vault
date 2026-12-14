#!/usr/bin/env python3
"""
P2V (PoE2 Vault · 瓦尔克拉斯鉴宝阁) 核心数学打分机 (P2V-Score v1)
公式设计：
  1) 单条词缀有效质量 u(m_i) = w_meta(f_i) * exp(-alpha * (t_i - 1)) * (0.85 + 0.15 * roll_i) * clip(1 + beta * ln(avg_w / w_i))
  2) 流派协同得分 E_a(x) = sum(theta_{a,f} * u_i) + sum_{i<j, both in core_a}(gamma_a * sqrt(u_i * u_j))
  3) 最佳流派与赛季热度 S_affix(x) = max_a( H_a * gate_a(x) * E_a(x) )
  4) 底材百分位与物等乘数 K_base(b, L) = (0.62 + 0.43 * p_base) * premium(b) * phi(L)
  5) 做装潜力加分 C_craft(x)：保护极品蓝装 T1 胚子、分裂 T1、高物等空词缀底子；腐化件 C_craft=0
  6) 饱和归一化总分 S(x) = 100 * (1 - exp(-S_raw / tau)) ∈ [0, 100] -> S+ / S / A / B / C / D
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from tier_index import Poe2TierIndex, P2F_ROOT

VAULT_ROOT = Path(__file__).resolve().parent
INTEL_PATH = VAULT_ROOT / "market_intelligence.json"


def _ilvl_multiplier(ilvl: int, slot_group: str) -> float:
    if slot_group == "jewel":
        return 1.0  # 珠宝在 PoE2 不受高物等门槛限制
    if ilvl <= 0:
        return 0.95
    if ilvl >= 82:
        return 1.12
    if ilvl >= 78:
        return 1.04
    if ilvl >= 70:
        return 0.96
    if ilvl >= 55:
        return 0.86
    return 0.72


class ItemScoringEngine:
    """PoE2 Vault 量化行情打分引擎（零第三方依赖、完全可解释、支持行情热更新）。"""

    def __init__(
        self,
        intel_path: Path = INTEL_PATH,
        tier_index: Poe2TierIndex | None = None,
    ) -> None:
        self.intel_path = Path(intel_path)
        self.intel: dict[str, Any] = json.loads(self.intel_path.read_text(encoding="utf-8"))
        self.tier_index = tier_index or Poe2TierIndex(P2F_ROOT)

    def reload_intelligence(self) -> None:
        self.intel = json.loads(self.intel_path.read_text(encoding="utf-8"))

    def _grade_for_score(self, score: float) -> dict[str, Any]:
        for g in self.intel.get("grade_thresholds") or []:
            if score >= float(g.get("min_score", 0)):
                return g
        return {"grade": "D", "label": "低价值垃圾", "action": "直接拆解 / 卖店", "color": "#8E96A8"}

    def _score_unique(self, item: dict[str, Any]) -> dict[str, Any]:
        name = str(item.get("name") or item.get("display_name") or "").strip()
        base = str(item.get("base_type") or "").strip()
        # 去掉括号英文或中文副名尝试查 P2F 1.0 暗金库
        clean_name = re.sub(r"\s*\([^)]*\)\s*", "", name).strip()
        u_hit = (
            self.tier_index.uniques_by_name.get(name)
            or self.tier_index.uniques_by_name.get(clean_name)
            or self.tier_index.uniques_by_name.get(name.lower())
        )
        # 暗金按词缀稀有关键词 + 赛季热点给出基础行情分（Step 2 接入国服市集直查精确价格）
        mods_text = " ".join(
            [str(m) for m in (item.get("mods") or [])]
            + [str(m) for m in ((u_hit or {}).get("explicit_mods") or [])]
        )
        score = 52.0
        reasons = ["暗金装备：建议走国服市集按暗金名称直查实时底价"]
        if any(k in mods_text for k in ("获得技能", "狂怒球", "精魂", "所有技能", "稀有怪物", "每秒", "无视", "额外", "偷取")):
            score += 18.0
            reasons.append("含核心机制/构筑绑定词缀（高流通潜力）")
        if any(k in name for k in ("欧罗的贡品", "猎首", "星团", "无尽", "献祭", "Oro's Sacrifice", "Headhunter")):
            score = max(score, 86.0)
            reasons.append("1.0 热门核心暗金")
        if item.get("corrupted"):
            score += 2.0
            reasons.append("已腐化（需核对瓦尔附魔/孔数）")

        score = round(min(99.0, max(15.0, score)), 1)
        g = self._grade_for_score(score)
        return {
            "ok": True,
            "item_name": name or base,
            "base_type": base,
            "rarity": "Unique",
            "score": score,
            "grade": g["grade"],
            "grade_label": g["label"],
            "action": g["action"],
            "best_archetype": "暗金直查",
            "matched_unique_db": bool(u_hit),
            "search_core_mods": [],
            "breakdown": {
                "notes": reasons,
                "unique_db_mods": ((u_hit or {}).get("explicit_mods") or [])[:6],
            },
        }

    def score_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """
        对单件装备执行全维度数学打分。
        item 字典支持字段：
          - name / display_name: 装备名
          - base_type: 底材名（如 锯刃长剑 / 丝绸便鞋 / 太阳护身符 / 红玉）
          - slot: 槽位提示（如 主手武器 / Boots / Ring 1 / Jewel）
          - rarity: Normal / Magic / Rare / Unique
          - ilvl: 物等 (int)
          - corrupted: bool
          - mods: list[str]（可含 [符文] / [分裂] / [基底] / [工艺] 前缀标记）
          - props: list[str]（可选：物理伤害、护甲、能量护盾、每秒攻击次数等面板）
        """
        rarity = str(item.get("rarity") or "Rare").strip()
        if rarity.lower() == "unique":
            return self._score_unique(item)

        name = str(item.get("name") or item.get("display_name") or item.get("base_type") or "未命名装备").strip()
        base_type = str(item.get("base_type") or "").strip()
        slot_hint = str(item.get("slot") or item.get("category") or "").strip()
        ilvl = int(item.get("ilvl") or 0)
        corrupted = bool(item.get("corrupted", False))
        raw_mods = [str(m).strip() for m in (item.get("mods") or []) if str(m).strip()]

        mp = self.intel["model_params"]
        alpha = float(mp["tier_decay_alpha"])
        roll_floor = float(mp["roll_floor"])
        roll_span = float(mp["roll_span"])
        rarity_beta = float(mp["rarity_beta"])
        r_min = float(mp["rarity_clip_min"])
        r_max = float(mp["rarity_clip_max"])
        tau = float(mp["score_saturation_tau"])
        fam_weights: dict[str, float] = self.intel.get("family_base_weights") or {}

        mod_cat, slot_group = self.tier_index.resolve_category_for_base(base_type, slot_hint)
        base_obj, base_pct = self.tier_index.lookup_base(base_type)

        # 1. 逐条评估词缀精确 T 阶、Roll 百分位、权重稀有度与有效质量 u(m_i)
        evaluated_mods: list[dict[str, Any]] = []
        prefix_cnt = 0
        suffix_cnt = 0
        fractured_t1 = 0
        fractured_t2 = 0
        t1_valuable_cnt = 0

        for raw_m in raw_mods:
            is_rune = raw_m.startswith(("[符文]", "[附魔]", "Rune:"))
            is_implicit = raw_m.startswith("[基底]")
            is_fractured = raw_m.startswith("[分裂]")
            is_crafted = raw_m.startswith("[工艺]")
            clean_m = re.sub(r"^\[[^\]]+\]\s*", "", raw_m).strip()
            if not clean_m or raw_m.startswith("Rune:"):
                continue

            ev = self.tier_index.evaluate_mod_tier(clean_m, mod_cat, slot_group)
            cfam = ev["family"]
            w_meta = float(fam_weights.get(cfam, 0.25 if cfam == "other" else 0.75))
            q_tier = math.exp(-alpha * max(0, int(ev["tier"]) - 1))
            q_roll = roll_floor + roll_span * float(ev["roll_pct"])
            wt = max(10.0, float(ev["weight"]))
            avg_w = max(50.0, float(ev["avg_weight"]))
            r_rare = max(r_min, min(r_max, 1.0 + rarity_beta * math.log(avg_w / wt)))

            # 符文可随时替换，对底子自身价值折算 0.35；基底词缀保留 0.65 权重
            src_mult = 0.35 if is_rune else (0.65 if is_implicit else 1.0)
            u_val = w_meta * q_tier * q_roll * r_rare * src_mult

            if not is_rune and not is_implicit:
                if ev["affix_type"] == "前缀":
                    prefix_cnt += 1
                elif ev["affix_type"] == "后缀":
                    suffix_cnt += 1
                if w_meta >= 1.35 and ev["tier"] == 1:
                    t1_valuable_cnt += 1
                if is_fractured and w_meta >= 1.25:
                    if ev["tier"] == 1:
                        fractured_t1 += 1
                    elif ev["tier"] == 2:
                        fractured_t2 += 1

            ev.update({
                "raw_text": raw_m,
                "is_rune": is_rune,
                "is_implicit": is_implicit,
                "is_fractured": is_fractured,
                "is_crafted": is_crafted,
                "w_meta": round(w_meta, 2),
                "q_tier": round(q_tier, 3),
                "q_roll": round(q_roll, 3),
                "r_rare": round(r_rare, 3),
                "u_score": round(u_val, 3),
            })
            evaluated_mods.append(ev)

        # 2. 流派协同矩阵打分 E_a(x) = 线性项 + 两两协同二次项 sqrt(u_i * u_j)
        archetypes = (self.intel.get("slot_archetypes") or {}).get(slot_group) or []
        best_arch_score = 0.0
        best_arch_name = "通用散件"
        best_arch_detail: dict[str, Any] = {}
        best_synergy_pairs: list[str] = []
        best_core_map: dict[str, float] = {}

        # 仅非符文词缀参与主协同计算（符文只给线性小加成，避免把插了好符文的白板误当神装）
        core_mods = [m for m in evaluated_mods if not m["is_rune"]]
        rune_linear_bonus = sum(m["u_score"] for m in evaluated_mods if m["is_rune"]) * 0.40

        if not archetypes:
            best_arch_score = sum(m["u_score"] for m in core_mods) + rune_linear_bonus
        else:
            for arch in archetypes:
                core_map: dict[str, float] = arch.get("core") or {}
                heat = float(arch.get("heat", 1.0))
                gamma = float(arch.get("synergy_gamma", mp["default_synergy_gamma"]))

                # 线性项
                matched_for_syn: list[dict[str, Any]] = []
                lin_sum = 0.0
                for m in core_mods:
                    f = m["family"]
                    theta = float(core_map.get(f, 0.12))  # 跨流派无关词缀仅保留 12% 边际分
                    lin_sum += theta * m["u_score"]
                    if f in core_map and m["u_score"] >= 0.35:
                        matched_for_syn.append({"m": m, "theta": theta})

                # 二次协同项（同族不重复自乘，但不同元素抗性/不同核心词缀两两强协同！）
                syn_sum = 0.0
                syn_pairs: list[tuple[float, str]] = []
                for i in range(len(matched_for_syn)):
                    for j in range(i + 1, len(matched_for_syn)):
                        mi = matched_for_syn[i]["m"]
                        mj = matched_for_syn[j]["m"]
                        # 相同且非抗性词缀避免重复计算
                        if mi["family"] == mj["family"] and mi["family"] != "ele_res_single":
                            continue
                        pair_boost = gamma * math.sqrt(mi["u_score"] * mj["u_score"])
                        syn_sum += pair_boost
                        syn_pairs.append((pair_boost, f"{mi['family']}(T{mi['tier']})×{mj['family']}(T{mj['tier']}) +{pair_boost:.2f}"))

                # 部位硬门槛（如鞋子无移速大幅打折）
                gate_mult = 1.0
                gate_note = ""
                gate = arch.get("required_gate")
                if isinstance(gate, dict):
                    req_fam = gate.get("family")
                    has_req = any(m["family"] == req_fam and m["tier"] <= 5 for m in core_mods)
                    if not has_req:
                        gate_mult = float(gate.get("missing_multiplier", 0.50))
                        gate_note = f"缺失部位硬核词缀 [{req_fam}] (×{gate_mult})"

                total_a = heat * gate_mult * (lin_sum + syn_sum + rune_linear_bonus)
                if total_a > best_arch_score:
                    best_arch_score = total_a
                    best_arch_name = str(arch.get("name") or arch.get("id"))
                    best_core_map = core_map
                    syn_pairs.sort(key=lambda x: x[0], reverse=True)
                    best_synergy_pairs = [s for _, s in syn_pairs[:5]]
                    best_arch_detail = {
                        "archetype_id": arch.get("id"),
                        "heat": heat,
                        "linear_sum": round(lin_sum, 3),
                        "synergy_sum": round(syn_sum, 3),
                        "gate_mult": gate_mult,
                        "gate_note": gate_note,
                    }

        # 3. 底材与物等乘数 K_base(b, L)
        prem_map: dict[str, float] = self.intel.get("premium_bases") or {}
        prem_mult = float(prem_map.get(base_type, 1.0))
        ilvl_mult = _ilvl_multiplier(ilvl, slot_group)
        base_rank_factor = 0.62 + 0.43 * base_pct
        k_base = base_rank_factor * prem_mult * ilvl_mult

        # 按最佳流派重新核对“同流派有效 T1 数”，防止跨流派冲突词缀（如弓上的法术伤 T1）骗取双 T1 做装加分！
        matched_t1_cnt = sum(
            1 for m in core_mods
            if (not m["is_implicit"])
            and m["tier"] == 1
            and m["w_meta"] >= 1.35
            and (not best_core_map or m["family"] in best_core_map)
        )

        # 4. 做装潜力加分 C_craft(x)（保护蓝装 T1 胚子、分裂 T1、高物等白底子）
        c_craft = 0.0
        craft_notes: list[str] = []
        if corrupted:
            c_craft = 0.0
            craft_notes.append("已腐化：无法继续做装")
        else:
            open_p = max(0, 3 - prefix_cnt)
            open_s = max(0, 3 - suffix_cnt)
            if fractured_t1 > 0:
                b = float(mp["fractured_t1_bonus"]) * fractured_t1
                c_craft += b
                craft_notes.append(f"分裂顶级 T1 锁词底子 (+{b:.2f})")
            elif fractured_t2 > 0:
                b = float(mp["fractured_t2_bonus"]) * fractured_t2
                c_craft += b
                craft_notes.append(f"分裂 T2 锁词底子 (+{b:.2f})")

            if rarity.lower() == "magic" and matched_t1_cnt >= 1:
                b = float(mp["magic_t1_craft_bonus"]) * min(2, matched_t1_cnt)
                c_craft += b
                craft_notes.append(f"蓝装做装胚子（含 {matched_t1_cnt} 条流派核心 T1，可直接富豪/精髓/崇高加工 +{b:.2f}）")
            elif rarity.lower() == "normal" and (ilvl >= 82 or prem_mult > 1.05):
                b = float(mp["white_high_ilvl_bonus"]) * prem_mult * (1.2 if ilvl >= 82 else 0.7)
                c_craft += b
                craft_notes.append(f"高物等/热门白装底材（机会石/做装胚子 +{b:.2f}）")
            elif rarity.lower() == "rare" and matched_t1_cnt >= 2 and (open_p >= 1 or open_s >= 1) and ilvl >= 78:
                b = 0.55 * min(2, open_p + open_s)
                c_craft += b
                craft_notes.append(f"双 T1+ 同流派高物等黄装且留有空词缀（空前{open_p}/空后{open_s}，可继续加工 +{b:.2f}）")

        # 5. 综合原始分 -> 饱和映射到 [0, 100]
        corrupt_fin = float(mp["corrupted_finished_penalty"]) if corrupted else 1.0
        s_raw = (k_base * best_arch_score * corrupt_fin) + c_craft
        # 蓝/白装如果纯靠做装潜力，保证至少能进入合理分数区间而不被压成 0
        final_score = round(100.0 * (1.0 - math.exp(-max(0.0, s_raw) / tau)), 1)
        grade_info = self._grade_for_score(final_score)

        # 6. 自动挑选最适合送去国服市集查价的 Top 3~4 同流派核心词缀（彻底剔除跨流派废词！）
        top_mods = sorted(
            [
                m for m in core_mods
                if m["u_score"] >= 0.45 and (not best_core_map or m["family"] in best_core_map)
            ],
            key=lambda x: x["u_score"] * float(best_core_map.get(x["family"], 1.0)),
            reverse=True,
        )
        search_core_mods = [
            f"{m['text']} (T{m['tier']}, Roll {int(m['roll_pct']*100)}%)"
            for m in top_mods[:4]
        ]

        return {
            "ok": True,
            "item_name": name,
            "base_type": base_type,
            "slot_group": slot_group,
            "mod_category": mod_cat,
            "rarity": rarity,
            "ilvl": ilvl,
            "score": final_score,
            "grade": grade_info["grade"],
            "grade_label": grade_info["label"],
            "action": grade_info["action"],
            "best_archetype": best_arch_name,
            "search_core_mods": search_core_mods,
            "breakdown": {
                "s_raw": round(s_raw, 3),
                "affix_archetype_score": round(best_arch_score, 3),
                "archetype_detail": best_arch_detail,
                "synergy_pairs": best_synergy_pairs,
                "base_multiplier": {
                    "k_base": round(k_base, 3),
                    "base_percentile": base_pct,
                    "premium_base_mult": prem_mult,
                    "ilvl_mult": ilvl_mult,
                    "base_matched_in_db": base_obj is not None,
                },
                "craft_potential": {
                    "c_craft": round(c_craft, 3),
                    "notes": craft_notes,
                },
                "mod_evaluations": [
                    {
                        "text": m["raw_text"],
                        "family": m["family"],
                        "tier": f"T{m['tier']}/{m['max_tier']}",
                        "roll_pct": f"{int(m['roll_pct']*100)}%",
                        "weight": m["weight"],
                        "u_score": m["u_score"],
                    }
                    for m in evaluated_mods
                ],
            },
        }
