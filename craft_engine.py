#!/usr/bin/env python3
"""
P2V (PoE2 Vault) 离线做装期望收益与亏损风险模型 (P2V-CraftEV v1)
- 100% 离线毫秒级计算（零 LLM Token、零额外市集请求）
- 直接基于 P2F 本地 1.0 全量 17,323 条词缀官方权重池 (weight) 与 3 天内保鲜的材料价格
- 核心能力：
  1) 鉴宝分流判定：自动判断装备是否属于「🔨 可做装（正期望 + 低亏损风险）」
  2) 双模式做装引擎：💰 卖货做装 (profit) vs ⚔️ 自用提升做装 (self)
  3) 双层建议输出：🛡️ 低风险稳收益层（零毁胚/封顶回撤） + 🔥 高风险高收益层（正期望冲顶/负期望自动劝退）
  4) 自用专属护栏：穿戴防毁保护 + 自做 vs 直买比价 (Craft-vs-Buy) + 「做歪转卖」提醒 (Pivot-to-Sell)
  5) 联动 P2F「我的国服当前角色」自动识别仓库中「✨ 建议自用」防误卖装备
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from scoring_engine import ItemScoringEngine, VAULT_ROOT
from tier_index import P2F_ROOT

MY_CN_CHAR_PATH = P2F_ROOT / "my_cn_character.json"

# 国服槽位名 -> 统一槽位组映射（用于对比身上旧装备）
WEGAME_SLOT_TO_GROUP = {
    "主手武器": "weapon_attack",
    "武器套II主手": "weapon_attack",
    "副手": "armour",
    "武器套II副手": "armour",
    "头盔": "armour",
    "胸甲": "armour",
    "手套": "armour",
    "鞋子": "boots",
    "项链": "amulet",
    "左戒": "ring",
    "右戒": "ring",
    "腰带": "belt",
}


def score_to_estimated_ex(score: float, intel: dict[str, Any]) -> float:
    """将 P2V-Score [0..100] 经行情校准曲线映射为估算崇高石 (E) 价值，随实时 D:E 汇率自动缩放。"""
    anchors = intel.get("score_to_price_anchors_ex") or [
        [0, 0.0], [35, 3.0], [50, 15.0], [65, 50.0], [80, 210.0], [92, 900.0], [100, 4000.0]
    ]
    div_rate = float((intel.get("economy") or {}).get("divine_to_exalted") or 120.0)
    scale = max(0.3, div_rate / 120.0)

    s = max(0.0, min(100.0, float(score)))
    for i in range(len(anchors) - 1):
        s0, v0 = float(anchors[i][0]), float(anchors[i][1])
        s1, v1 = float(anchors[i + 1][0]), float(anchors[i + 1][1])
        if s0 <= s <= s1:
            t = (s - s0) / max(1e-6, s1 - s0)
            # 对数插值更符合 PoE 指数价格梯度
            if v0 > 0 and v1 > 0:
                val = math.exp(math.log(v0) * (1.0 - t) + math.log(v1) * t)
            else:
                val = v0 + (v1 - v0) * t
            return round(val * scale, 1)
    return round(float(anchors[-1][1]) * scale, 1)


def load_my_cn_character() -> dict[str, Any] | None:
    if not MY_CN_CHAR_PATH.exists():
        return None
    try:
        data = json.loads(MY_CN_CHAR_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("ok") else None
    except Exception:
        return None


def _parse_cn_res_gaps(my_char: dict[str, Any]) -> dict[str, float]:
    """解析国服当前角色四抗缺口（<75% 元素抗 / <40% 混沌抗）。"""
    gaps: dict[str, float] = {}
    st = my_char.get("stats") or {}
    res_str = str(st.get("抗性(火/冰/电/混)") or "")
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", res_str)]
    if len(nums) >= 4:
        if nums[0] < 75:
            gaps["fire"] = round(75 - nums[0], 1)
        if nums[1] < 75:
            gaps["cold"] = round(75 - nums[1], 1)
        if nums[2] < 75:
            gaps["lightning"] = round(75 - nums[2], 1)
        if nums[3] < 40:
            gaps["chaos"] = round(40 - nums[3], 1)
    return gaps


def _match_worn_slot_item(my_char: dict[str, Any], slot_group: str, slot_hint: str = "") -> dict[str, Any] | None:
    eq = my_char.get("equipped_items") or []
    hint = (slot_hint or "").lower()
    # 先精确匹配细部位（头/胸/手/鞋/武器/盾/戒/链/腰）
    sub_matchers = [
        (("helm", "头", "盔"), ("头盔",)),
        (("body", "chest", "armour", "胸", "铠", "衣"), ("胸甲",)),
        (("glove", "手"), ("手套",)),
        (("boot", "鞋", "靴"), ("鞋子",)),
        (("amulet", "项链", "护身符"), ("项链",)),
        (("belt", "腰带"), ("腰带",)),
        (("ring", "戒"), ("左戒", "右戒")),
        (("shield", "盾", "offhand"), ("副手", "武器套II副手")),
        (("weapon", "sword", "bow", "mace", "剑", "弓", "武器"), ("主手武器",)),
    ]
    target_slots: tuple[str, ...] = ()
    for kws, slots in sub_matchers:
        if any(k in hint for k in kws):
            target_slots = slots
            break

    candidates = []
    for it in eq:
        if not isinstance(it, dict):
            continue
        sl = str(it.get("slot") or "")
        if target_slots:
            if sl in target_slots:
                candidates.append(it)
        elif WEGAME_SLOT_TO_GROUP.get(sl) == slot_group:
            candidates.append(it)
    return candidates[0] if candidates else None


def detect_self_upgrade(
    item: dict[str, Any],
    scored: dict[str, Any],
    scoring_engine: ItemScoringEngine,
) -> dict[str, Any]:
    """联动 P2F 我的国服当前角色，判断该装备是否属于「✨ 建议自用强提升（别卖！）」。"""
    my_char = load_my_cn_character()
    if not my_char:
        return {"enabled": False, "is_self_upgrade": False, "note": "尚未在 P2F 绑定国服角色"}

    ov = my_char.get("overview") or {}
    my_class = str(ov.get("class") or "")
    slot_group = str(scored.get("slot_group") or "")
    slot_hint = str(item.get("slot") or item.get("base_type") or "")

    # 简单职业流派匹配（如骑士/决斗者偏向近战/护甲/生命/火物攻击，不把纯法杖/纯召唤当自用）
    is_melee_char = any(k in my_class for k in ("骑士", "决斗者", "万兵", "战士", "泰坦", "Knight", "Duelist", "Master at Arms", "Warrior"))
    bn_low = (str(item.get("base_type") or "") + " " + slot_hint).lower()
    if is_melee_char and (slot_group in ("weapon_caster", "quiver") or any(k in bn_low for k in ("弓", "弩", "bow", "crossbow"))):
        return {
            "enabled": True,
            "is_self_upgrade": False,
            "arch_mismatch": True,
            "char_name": ov.get("name", ""),
            "note": f"与当前角色 [{my_class}] 武器体系不匹配，适合直接卖货",
        }

    worn = _match_worn_slot_item(my_char, slot_group, slot_hint)
    worn_score = 0.0
    worn_name = "空槽位"
    if worn:
        worn_name = str(worn.get("name") or "")
        # 提取括号内底材名
        m_bt = re.search(r"\(([^)]+)\)", worn_name)
        worn_bt = m_bt.group(1).strip() if m_bt else worn_name
        worn_scored = scoring_engine.score_item({
            "name": worn_name,
            "base_type": worn_bt,
            "slot": worn.get("slot", ""),
            "rarity": worn.get("rarity", "Rare"),
            "ilvl": int(worn.get("ilvl") or ov.get("level") or 50),
            "mods": worn.get("mods") or [],
        })
        worn_score = float(worn_scored.get("score") or 0.0)

    new_score = float(scored.get("score") or 0.0)
    score_delta = round(new_score - worn_score, 1)

    # 检测是否补齐当前角色抗性短板
    gaps = _parse_cn_res_gaps(my_char)
    mods_joined = " ".join(str(m) for m in (item.get("mods") or [])).lower()
    gap_fixes: list[str] = []
    if "cold" in gaps and re.search(r"冰霜抗性|全元素抗性|所有元素抗性|cold resistance|all elemental resistances", mods_joined):
        gap_fixes.append(f"补足冰抗短板(当前差{gaps['cold']}%)")
    if "fire" in gaps and re.search(r"火焰抗性|全元素抗性|所有元素抗性|fire resistance|all elemental resistances", mods_joined):
        gap_fixes.append(f"补足火抗短板(当前差{gaps['fire']}%)")
    if "lightning" in gaps and re.search(r"闪电抗性|全元素抗性|所有元素抗性|lightning resistance|all elemental resistances", mods_joined):
        gap_fixes.append(f"补足电抗短板(当前差{gaps['lightning']}%)")
    if "chaos" in gaps and re.search(r"混沌抗性|chaos resistance", mods_joined):
        gap_fixes.append(f"补足混沌抗(当前差{gaps['chaos']}%)")

    policy = scoring_engine.intel.get("craft_risk_policy") or {}
    min_delta = float(policy.get("self_upgrade_score_delta_alert", 12.0))

    # 非法系/非纯盾护甲职业：若装备最佳流派是纯法系/纯盾/召唤，或为法术技能项链，则不标自用（并触发做歪转卖！）
    best_arch = str(scored.get("best_archetype") or "")
    has_spell_only = any(k in mods_joined for k in ("法术技能等级", "spell skills", "法术伤害", "施法速度")) and not any(k in mods_joined for k in ("近战技能等级", "melee skills", "攻击速度", "物理伤害"))
    arch_mismatch = is_melee_char and (
        any(k in best_arch for k in ("法系", "大法师", "召唤", "护盾法暴", "纯盾", "高护盾"))
        or has_spell_only
    )
    is_upgrade = (not arch_mismatch) and (
        (score_delta >= min_delta and new_score >= 38.0)
        or (score_delta >= 6.0 and len(gap_fixes) >= 2 and new_score >= 35.0)
    )

    banner = ""
    if is_upgrade:
        extra = ("，" + "、".join(gap_fixes[:2])) if gap_fixes else ""
        banner = f"✨ 建议自用：比当前 [{worn_name}] 高 +{score_delta} 分{extra}（别误卖！）"

    return {
        "enabled": True,
        "char_name": ov.get("name", ""),
        "char_class": my_class,
        "char_level": ov.get("level", 0),
        "is_self_upgrade": is_upgrade,
        "arch_mismatch": arch_mismatch,
        "worn_item_name": worn_name,
        "worn_score": round(worn_score, 1),
        "score_delta": score_delta,
        "res_gaps": gaps,
        "gap_fixes": gap_fixes,
        "banner": banner,
    }


class CraftEVEngine:
    """离线做装期望收益与亏损风险评估引擎（双模式 × 双风险层）。"""

    def __init__(self, scoring_engine: ItemScoringEngine | None = None) -> None:
        self.scorer = scoring_engine or ItemScoringEngine()

    def _mat_cost(self, name: str, default: float = 1.0) -> float:
        mats = self.scorer.intel.get("crafting_materials_ex") or {}
        return float(mats.get(name, default))

    def _candidate_pool(
        self,
        mod_category: str,
        ilvl: int,
        existing_families: set[str],
        affix_filter: str = "",  # "前缀" | "后缀" | ""
        min_tier_level_floor: int = 0,
        slot_group: str = "armour",
    ) -> list[dict[str, Any]]:
        """从 P2F 1.0 本地 17,323 词缀权重池中抽取该装备当前合法的候选新词缀分布。"""
        eff_ilvl = ilvl if ilvl > 0 else 80
        fallback_by_group = {
            "boots": "鞋子(str)", "armour": "护甲(str)", "weapon_attack": "双手锤",
            "weapon_caster": "法杖", "amulet": "项链", "ring": "戒指", "belt": "腰带",
            "quiver": "箭袋", "jewel": "戒指",
        }
        cats_to_try = [mod_category]
        fb = fallback_by_group.get(slot_group)
        if fb and fb not in cats_to_try:
            cats_to_try.append(fb)

        out: list[dict[str, Any]] = []
        for target_cat in cats_to_try:
            for (cat, cfam), rows in self.scorer.tier_index.tiers_by_cat_fam.items():
                if cat != target_cat:
                    continue
                if cfam in existing_families and cfam != "ele_res_single":
                    continue
                for r in rows:
                    if affix_filter and r.get("affix_type") != affix_filter:
                        continue
                    lvl = int(r.get("level") or 0)
                    if lvl > eff_ilvl:
                        continue
                    if min_tier_level_floor > 0 and lvl < min_tier_level_floor and r.get("tier", 9) > 4:
                        continue
                    wt = float(r.get("weight") or 0.0)
                    if wt <= 0:
                        continue
                    out.append({
                        "family": cfam,
                        "tier": r["tier"],
                        "level": lvl,
                        "weight": wt,
                        "affix_type": r.get("affix_type", ""),
                        "sample_text": self._materialize_mid_text(r["text"], r["mid"]),
                        "template": r["text"],
                    })
            if out:
                break
        return out

    @staticmethod
    def _materialize_mid_text(template: str, mid: float) -> str:
        """把模板 '物理伤害提高 (155—169)%' 转为具体中值文本 '物理伤害提高 162%' 供打分机精确评分。"""
        def _rep(m: re.Match[str]) -> str:
            a, b = float(m.group(1)), float(m.group(2))
            v = (a + b) / 2.0
            return str(int(round(v))) if abs(v - round(v)) < 0.05 else f"{v:.1f}"
        return re.sub(r"\((\d+(?:\.\d+)?)\s*[—\-~]\s*(\d+(?:\.\d+)?)\)", _rep, template)

    def _simulate_additive_step(
        self,
        item: dict[str, Any],
        base_v0: float,
        step_id: str,
        step_name: str,
        materials_desc: str,
        cost_ex: float,
        pool: list[dict[str, Any]],
        new_rarity: str | None = None,
        risk_tier: str = "low",
        mode: str = "profit",
        self_gap_fams: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """离线精确积分计算单步加法工艺（富豪/崇高/预兆定向/高级崇高）的 EV、盈利概率与下行风险。"""
        total_w = sum(c["weight"] for c in pool)
        if total_w <= 0:
            return None

        # 为了毫秒级响应，按 (family, tier) 聚合权重后逐一调用精确打分机
        grouped: dict[tuple[str, int], dict[str, Any]] = {}
        for c in pool:
            k = (c["family"], int(c["tier"]))
            if k not in grouped:
                grouped[k] = dict(c)
            else:
                grouped[k]["weight"] += c["weight"]

        base_mods = list(item.get("mods") or [])
        outcomes: list[tuple[float, float, float, str]] = []  # (prob, new_v, new_score, label)
        exp_val = 0.0
        p_profit = 0.0
        p_loss = 0.0
        downside_risk = 0.0
        min_val = base_v0

        for g in grouped.values():
            prob = g["weight"] / total_w
            trial = dict(item)
            if new_rarity:
                trial["rarity"] = new_rarity
            trial["mods"] = base_mods + [g["sample_text"]]
            sc = self.scorer.score_item(trial)
            new_s = float(sc["score"])
            new_v = max(base_v0, score_to_estimated_ex(new_s, self.scorer.intel))
            # 自用模式下，命中当前角色刚需缺口词缀（如负冰抗/生命）给予额外效用加成
            if mode == "self" and self_gap_fams and g["family"] in self_gap_fams and g["tier"] <= 3:
                new_v = new_v * 1.25 + 8.0

            exp_val += prob * new_v
            net = new_v - base_v0 - cost_ex
            if net > 0.5:
                p_profit += prob
            else:
                p_loss += prob
                downside_risk += prob * max(0.0, base_v0 + cost_ex - new_v)
            if new_v < min_val:
                min_val = new_v
            outcomes.append((prob, new_v, new_s, f"{g['sample_text']} (T{g['tier']}, 概率{prob*100:.1f}%)"))

        # 零毁胚纯加法工艺只拿材料费 cost_ex 承担风险（底子本金 v0 不会损失），因此用材料回报率 ev / cost_ex 评估！
        ev_ex = round(exp_val - base_v0 - cost_ex, 1)
        mat_roi = round(ev_ex / max(0.25, cost_ex), 3)
        invested = max(1.0, base_v0 + cost_ex)
        dd_ratio = round(downside_risk / invested, 3)
        craft_ratio = round(ev_ex / (downside_risk + 0.5), 2)

        # 计算尾部前 10% 冲顶均价
        outcomes.sort(key=lambda x: x[1], reverse=True)
        cum_p = 0.0
        top10_acc = 0.0
        for p, v, _, _ in outcomes:
            take = min(p, max(0.0, 0.10 - cum_p))
            if take > 0:
                top10_acc += take * v
                cum_p += take
            if cum_p >= 0.10:
                break
        top10_val = round(top10_acc / max(1e-6, cum_p), 1) if cum_p > 0 else round(base_v0, 1)

        highlights = [
            f"{lbl} → 估约 {int(round(v))}E"
            for _, v, _, lbl in outcomes[:3]
            if v > base_v0 + cost_ex + 3.0
        ]

        return {
            "step_id": step_id,
            "step_name": step_name,
            "risk_tier": risk_tier,
            "materials": materials_desc,
            "cost_ex": round(cost_ex, 2),
            "ev_ex": ev_ex,
            "roi": mat_roi,
            "p_profit": round(p_profit, 3),
            "p_loss": round(p_loss, 3),
            "p_brick": 0.0,
            "downside_risk_ex": round(downside_risk, 2),
            "drawdown_ratio": dd_ratio,
            "worst_case_ex": round(max(0.0, min_val - cost_ex), 1),
            "top10_value_ex": top10_val,
            "craft_ratio": craft_ratio,
            "hit_highlights": highlights,
            "stop_rule": f"出上方任一 T1/T2 协同词缀后，估价突破 {int(round(max(base_v0 * 1.6, base_v0 + cost_ex + 25)))}E 可评估停手出售。",
        }

    def _simulate_vaal_gamble(self, base_v0: float, base_score: float) -> dict[str, Any]:
        """满配成品瓦尔宝珠腐化冲顶模型（高风险层）：22% 顶附魔/额外孔翻倍，25% 毁胚贬值 70%，53% 不变/微变。"""
        cost_ex = self._mat_cost("瓦尔宝珠", 1.5)
        p_jackpot, mult_jackpot = 0.22, (2.4 if base_score >= 75 else 1.85)
        p_brick, mult_brick = 0.25, 0.30
        p_neutral = 1.0 - p_jackpot - p_brick

        v_jackpot = base_v0 * mult_jackpot
        v_brick = base_v0 * mult_brick
        v_neutral = base_v0 * 0.96

        exp_val = p_jackpot * v_jackpot + p_brick * v_brick + p_neutral * v_neutral
        ev_ex = round(exp_val - base_v0 - cost_ex, 1)
        invested = max(1.0, base_v0 + cost_ex)
        downside_risk = p_brick * max(0.0, base_v0 + cost_ex - v_brick) + p_neutral * max(0.0, base_v0 + cost_ex - v_neutral)
        return {
            "step_id": "vaal_corrupt",
            "step_name": "瓦尔宝珠腐化冲顶（博额外孔 / 顶级瓦尔附魔）",
            "risk_tier": "high",
            "materials": "瓦尔宝珠 ×1",
            "cost_ex": round(cost_ex, 2),
            "ev_ex": ev_ex,
            "roi": round(ev_ex / invested, 3),
            "p_profit": p_jackpot,
            "p_loss": round(p_brick + p_neutral, 3),
            "p_brick": p_brick,
            "downside_risk_ex": round(downside_risk, 2),
            "drawdown_ratio": round(downside_risk / invested, 3),
            "worst_case_ex": round(v_brick, 1),
            "top10_value_ex": round(v_jackpot, 1),
            "craft_ratio": round(ev_ex / (downside_risk + 1.0), 2),
            "hit_highlights": [f"命中额外符文孔/顶级瓦尔附魔(约22%) → 估约 {int(round(v_jackpot))}E"],
            "stop_rule": "瓦尔为终局最后一手，腐化后无法再改词缀；建议仅对非唯一自用主装操作。",
        }

    def _simulate_whittling_gamble(
        self,
        item: dict[str, Any],
        scored: dict[str, Any],
        base_v0: float,
        mod_cat: str,
        ilvl: int,
        existing_fams: set[str],
    ) -> dict[str, Any] | None:
        """消减预兆 + 混沌石（定向洗掉最低阶废词再重抽一条新词，高成本高冲顶）。"""
        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        non_imp = [m for m in mods_ev if not str(m.get("text", "")).startswith(("[符文]", "[基底]", "[附魔]", "[分裂]"))]
        if len(non_imp) < 4:
            return None
        # 找 u_score 最低的一条废词（必须明显拉胯且装备本身已具多条好词）
        non_imp_sorted = sorted(non_imp, key=lambda x: float(x.get("u_score", 0)))
        worst = non_imp_sorted[0]
        good_cnt = sum(1 for m in non_imp if float(m.get("u_score", 0)) >= 1.0)
        if good_cnt < 2 or float(worst.get("u_score", 0)) > 0.55:
            return None

        cost_ex = self._mat_cost("消减预兆(去最低阶)", 95.0) + self._mat_cost("混沌石", 2.0)
        trimmed_mods = [m for m in (item.get("mods") or []) if m != worst.get("text")]
        trimmed_item = dict(item)
        trimmed_item["mods"] = trimmed_mods
        pool = self._candidate_pool(mod_cat, ilvl, existing_fams - {worst.get("family", "")})
        res = self._simulate_additive_step(
            trimmed_item,
            base_v0,
            step_id="omen_whittling",
            step_name=f"消减预兆 + 混沌石（定向洗掉废词 [{worst.get('text')}]）",
            materials_desc="消减预兆 ×1 + 混沌石 ×1",
            cost_ex=cost_ex,
            pool=pool,
            risk_tier="high",
        )
        if res:
            res["p_brick"] = 0.08  # 极小概率最低阶判定偏移或洗出更差无用词
        return res

    def evaluate(
        self,
        item: dict[str, Any],
        mode: str = "profit",
        market_value_ex: float | None = None,
        market_buy_target_ex: float | None = None,
        is_currently_worn: bool = False,
    ) -> dict[str, Any]:
        """
        对单件装备输出完整离线做装评估：
          - mode: "profit" (💰 卖货做装) | "self" (⚔️ 自用提升做装)
          - 返回：当前状态 + 🛡️ 低风险稳收益建议层 + 🔥 高风险高收益建议层 + 鉴宝分流标记 + 自用/转卖提醒
        """
        scored = self.scorer.score_item(item)
        rarity = str(item.get("rarity") or "Rare").strip()
        corrupted = bool(item.get("corrupted", False))
        base_score = float(scored.get("score") or 0.0)
        v0 = float(market_value_ex) if (market_value_ex is not None and market_value_ex > 0) else score_to_estimated_ex(base_score, self.scorer.intel)

        self_info = detect_self_upgrade(item, scored, self.scorer)

        # 暗金/已腐化不可常规做装（暗金仅提示瓦尔风险）
        if corrupted:
            return {
                "ok": True,
                "mode": mode,
                "scored": scored,
                "current_value_ex": round(v0, 1),
                "is_craft_candidate": False,
                "craft_badge": "",
                "self_upgrade": self_info,
                "low_risk_tier": {"available": False, "advice": "装备已腐化，无法继续加工。"},
                "high_risk_tier": {"available": False, "advice": "装备已腐化，无高风险工艺可用。"},
            }
        if rarity.lower() == "unique":
            vaal = self._simulate_vaal_gamble(v0, base_score) if v0 >= 20 else None
            hr_ok = bool(vaal and vaal["ev_ex"] > 0)
            return {
                "ok": True,
                "mode": mode,
                "scored": scored,
                "current_value_ex": round(v0, 1),
                "is_craft_candidate": False,
                "craft_badge": "",
                "self_upgrade": self_info,
                "low_risk_tier": {"available": False, "advice": "暗金装备无低风险洗词工艺，建议打满品质/符文孔后直接上架。"},
                "high_risk_tier": (
                    {"available": True, "best": vaal, "advice": "仅推荐有多余件或高利润空间时用瓦尔冲额外孔/瓦尔附魔。"}
                    if hr_ok else
                    {"available": False, "best": vaal, "advice": "⚠️ 当前暗金瓦尔期望不划算，建议直接出售成品。"}
                ),
            }

        # 计算前后缀占用与合法候选池
        mod_cat = str(scored.get("mod_category") or "护甲(str)")
        ilvl = int(item.get("ilvl") or 80)
        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        existing_fams: set[str] = set()
        prefix_cnt = 0
        suffix_cnt = 0
        for m in mods_ev:
            raw_t = str(m.get("text") or "")
            if raw_t.startswith(("[符文]", "[基底]", "[附魔]")):
                continue
            existing_fams.add(str(m.get("family") or ""))
            # 借 tier_index 判定前后缀
            ev_t = self.scorer.tier_index.evaluate_mod_tier(
                re.sub(r"^\[[^\]]+\]\s*", "", raw_t), mod_cat, str(scored.get("slot_group") or "armour")
            )
            if ev_t.get("affix_type") == "前缀":
                prefix_cnt += 1
            elif ev_t.get("affix_type") == "后缀":
                suffix_cnt += 1
            else:
                if prefix_cnt <= suffix_cnt:
                    prefix_cnt += 1
                else:
                    suffix_cnt += 1

        max_p = 1 if rarity.lower() == "magic" else (2 if scored.get("slot_group") == "jewel" else 3)
        max_s = 1 if rarity.lower() == "magic" else (2 if scored.get("slot_group") == "jewel" else 3)
        open_p = max(0, max_p - prefix_cnt)
        open_s = max(0, max_s - suffix_cnt)

        # 自用模式刚需词缀族（用于加权模拟）
        self_gap_fams: set[str] = set()
        if mode == "self" and self_info.get("enabled"):
            gaps = self_info.get("res_gaps") or {}
            if any(k in gaps for k in ("fire", "cold", "lightning")):
                self_gap_fams.update({"ele_res_single", "ele_res_all"})
            if "chaos" in gaps:
                self_gap_fams.add("chaos_res")
            self_gap_fams.update({"life", "armour_to_ele", "movement_speed", "attack_speed", "skill_level_melee"})

        low_candidates: list[dict[str, Any]] = []
        high_candidates: list[dict[str, Any]] = []

        # === 枚举合法工艺方案并离线精确积分 ===
        sg = str(scored.get("slot_group") or "armour")
        if rarity.lower() == "magic":
            if open_p + open_s > 0:
                af = "前缀" if open_p > 0 else "后缀"
                p_aug = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, slot_group=sg)
                s_aug = self._simulate_additive_step(
                    item, v0, "aug_magic", f"增幅石补第2词缀（空{af}）", "增幅石 ×1",
                    self._mat_cost("增幅石", 0.08), p_aug, new_rarity="Magic",
                    risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_aug:
                    low_candidates.append(s_aug)

            # 富豪升级（蓝 -> 黄，0 毁胚风险！）
            p_reg = self._candidate_pool(mod_cat, ilvl, existing_fams, slot_group=sg)
            s_reg = self._simulate_additive_step(
                item, v0, "regal_upgrade", "富豪石升级为稀有（零毁胚稳步扩词）", "富豪石 ×1",
                self._mat_cost("富豪石", 0.35), p_reg, new_rarity="Rare",
                risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
            )
            if s_reg:
                low_candidates.append(s_reg)

            # 高级富豪石（更高阶保底，中高成本冲顶）
            p_greg = self._candidate_pool(mod_cat, ilvl, existing_fams, min_tier_level_floor=55, slot_group=sg)
            s_greg = self._simulate_additive_step(
                item, v0, "greater_regal", "高级富豪石升级（过滤低阶词缀冲双 T1/T2）", "高级富豪石 ×1",
                self._mat_cost("高级富豪石", 3.5), p_greg or p_reg, new_rarity="Rare",
                risk_tier="high", mode=mode, self_gap_fams=self_gap_fams
            )
            if s_greg:
                high_candidates.append(s_greg)

        elif rarity.lower() == "rare":
            if open_p + open_s > 0:
                # 1. 普通崇高石补空位（极低成本 1E，零毁胚！）
                af = "前缀" if (open_p > 0 and open_s == 0) else ("后缀" if (open_s > 0 and open_p == 0) else "")
                p_ex = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, slot_group=sg)
                s_ex = self._simulate_additive_step(
                    item, v0, "exalt_slam", f"崇高石补空位（当前空{open_p}前{open_s}后）", "崇高石 ×1",
                    self._mat_cost("崇高石", 1.0), p_ex, risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_ex:
                    low_candidates.append(s_ex)

                # 2. 左旋/右旋崇高预兆（定向补前缀或后缀）
                if open_p > 0 and open_s > 0:
                    p_pre = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter="前缀", slot_group=sg)
                    s_pre = self._simulate_additive_step(
                        item, v0, "omen_exalt_prefix", "左旋崇高预兆 + 崇高石（定向补前缀）", "左旋崇高预兆 ×1 + 崇高石 ×1",
                        self._mat_cost("左旋崇高预兆", 18.0) + self._mat_cost("崇高石", 1.0), p_pre,
                        risk_tier="low" if v0 >= 80 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_pre:
                        (low_candidates if s_pre["risk_tier"] == "low" else high_candidates).append(s_pre)

                    p_suf = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter="后缀", slot_group=sg)
                    s_suf = self._simulate_additive_step(
                        item, v0, "omen_exalt_suffix", "右旋崇高预兆 + 崇高石（定向补后缀）", "右旋崇高预兆 ×1 + 崇高石 ×1",
                        self._mat_cost("右旋崇高预兆", 18.0) + self._mat_cost("崇高石", 1.0), p_suf,
                        risk_tier="low" if v0 >= 80 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_suf:
                        (low_candidates if s_suf["risk_tier"] == "low" else high_candidates).append(s_suf)

                # 3. 高级崇高石（过滤低阶词缀，冲顶 T1/T2）
                p_gex = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, min_tier_level_floor=60, slot_group=sg)
                s_gex = self._simulate_additive_step(
                    item, v0, "greater_exalt", "高级崇高石补位（高保底 T 阶冲顶）", "高级崇高石 ×1",
                    self._mat_cost("高级崇高石", 12.0), p_gex or p_ex,
                    risk_tier="high", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_gex:
                    high_candidates.append(s_gex)

            # 4. 消减预兆洗废词（仅当不处于穿戴防毁保护时）
            if not (mode == "self" and is_currently_worn):
                s_whit = self._simulate_whittling_gamble(item, scored, v0, mod_cat, ilvl, existing_fams)
                if s_whit:
                    high_candidates.append(s_whit)

            # 5. 满词成品瓦尔冲顶（仅高风险层，且非当前唯一穿戴主装）
            if open_p == 0 and open_s == 0 and base_score >= 62 and not (mode == "self" and is_currently_worn):
                high_candidates.append(self._simulate_vaal_gamble(v0, base_score))

        # === 按风控红线筛选 🛡️ 低风险层 与 🔥 高风险层 ===
        pol = self.scorer.intel.get("craft_risk_policy") or {}
        low_min_ev = float(pol.get("low_risk_min_ev_ex", 6.0))
        low_min_roi = float(pol.get("low_risk_min_roi", 0.18))
        low_max_dd = float(pol.get("low_risk_max_drawdown_ratio", 0.25))
        high_min_ev = float(pol.get("high_risk_min_ev_ex", 12.0))
        high_min_mult = float(pol.get("high_risk_min_top10_mult", 2.2))

        low_candidates.sort(key=lambda x: (x["ev_ex"], x["craft_ratio"]), reverse=True)
        high_candidates.sort(key=lambda x: (x["ev_ex"], x["top10_value_ex"]), reverse=True)

        best_low = low_candidates[0] if low_candidates else None
        low_pass = bool(
            best_low
            and best_low["ev_ex"] >= low_min_ev
            and best_low["roi"] >= low_min_roi
            and best_low["drawdown_ratio"] <= low_max_dd
            and best_low["p_brick"] == 0.0
        )

        best_high = high_candidates[0] if high_candidates else None
        high_pass = bool(
            best_high
            and best_high["ev_ex"] >= high_min_ev
            and (
                best_high["top10_value_ex"] >= max(1.0, (v0 + best_high["cost_ex"]) * high_min_mult)
                or best_high["top10_value_ex"] >= v0 + max(120.0, best_high["cost_ex"] * 8.0)
            )
        )

        # === 自用模式专属护栏：做歪转卖 (Pivot-to-Sell) & 自做 vs 直买比价 ===
        pivot_to_sell_alert = ""
        craft_vs_buy_alert = ""
        if mode == "self":
            if self_info.get("arch_mismatch") and base_score >= 60.0 and v0 >= 30.0:
                pivot_to_sell_alert = (
                    f"💡 【做歪转卖提醒】当前装备已成其他流派高价值货（{scored['best_archetype']}，估约 {int(round(v0))}E），"
                    f"继续按自用洗会亏掉价值！强烈建议切回【卖货】上架变现，拿通货去市集直买更适合你的装备。"
                )
            if market_buy_target_ex is not None and market_buy_target_ex > 0 and best_low:
                est_craft_total = v0 + best_low["cost_ex"] * (1.0 / max(0.15, best_low["p_profit"]))
                if est_craft_total > market_buy_target_ex * 1.15:
                    craft_vs_buy_alert = (
                        f"⚠️ 【自做 vs 直买劝退】继续自做期望总投入约 {int(round(est_craft_total))}E，"
                        f"高于国服市集直买同级成品 ({int(round(market_buy_target_ex))}E)，建议直接市集买现成更省钱！"
                    )

        # 鉴宝分流标记（仅当低风险稳健层达标，或 S+ 极品胚子高风险达标时标为 🔨 可做装）
        is_craft_candidate = low_pass or (high_pass and base_score >= 68.0)
        craft_badge = ""
        if low_pass and best_low:
            craft_badge = f"🔨 可做装 (+{int(round(best_low['ev_ex']))}E 稳)"
        elif high_pass and best_high and base_score >= 68.0:
            craft_badge = f"🔨 可冲顶 (+{int(round(best_high['ev_ex']))}E 博)"

        low_tier_out = (
            {
                "available": True,
                "best": best_low,
                "alternatives": low_candidates[1:3],
                "advice": f"推荐【{best_low['step_name']}】（成本 {best_low['cost_ex']}E，期望净利 +{best_low['ev_ex']}E，最大亏损封顶 {best_low['cost_ex']}E，0 毁胚风险）。",
            }
            if low_pass and best_low else
            {
                "available": False,
                "best": best_low,
                "advice": (
                    f"当前无达标低风险稳收益工艺（最优试算 {best_low['step_name']} 期望净利 {best_low['ev_ex']}E，低于门槛），建议直接按成品上架或止损。"
                    if best_low else "当前无空词缀或低风险加法工艺可用，建议直接按成品定价出售。"
                ),
            }
        )

        high_tier_out = (
            {
                "available": True,
                "best": best_high,
                "alternatives": high_candidates[1:3],
                "advice": (
                    f"可选冲顶【{best_high['step_name']}】（成本 {best_high['cost_ex']}E，期望净利 +{best_high['ev_ex']}E，"
                    f"前10%冲顶可值 {int(round(best_high['top10_value_ex']))}E；⚠️ 毁胚率 {int(round(best_high['p_brick']*100))}%，最坏残值 {best_high['worst_case_ex']}E）。"
                ),
            }
            if high_pass and best_high else
            {
                "available": False,
                "best": best_high,
                "advice": (
                    f"⚠️ 当前不建议搏高风险工艺（{best_high['step_name']} 期望净利 {best_high['ev_ex']}E / 冲顶倍数不足，属亏钱盲赌），请走稳健层或见好就收！"
                    if best_high else "当前无正期望高风险冲顶方案，建议见好就收直接出售。"
                ),
            }
        )

        return {
            "ok": True,
            "mode": mode,
            "scored": scored,
            "affix_slots": {"prefix": prefix_cnt, "suffix": suffix_cnt, "open_prefix": open_p, "open_suffix": open_s},
            "current_value_ex": round(v0, 1),
            "is_craft_candidate": is_craft_candidate,
            "craft_badge": craft_badge,
            "self_upgrade": self_info,
            "pivot_to_sell_alert": pivot_to_sell_alert,
            "craft_vs_buy_alert": craft_vs_buy_alert,
            "low_risk_tier": low_tier_out,
            "high_risk_tier": high_tier_out,
        }
