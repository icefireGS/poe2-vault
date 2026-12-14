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


_CHAR_REFRESH_LOCK = None
_CHAR_REFRESH_RUNNING = False


def _trigger_bg_wegame_refresh() -> None:
    global _CHAR_REFRESH_RUNNING
    import sys, threading
    if _CHAR_REFRESH_RUNNING:
        return
    _CHAR_REFRESH_RUNNING = True

    def _job() -> None:
        global _CHAR_REFRESH_RUNNING
        try:
            if str(P2F_ROOT) not in sys.path:
                sys.path.insert(0, str(P2F_ROOT))
            import p2f_wegame_importer as _wgi
            _wgi.load_saved_my_character(db=None, refresh=True)
        except Exception:
            pass
        finally:
            _CHAR_REFRESH_RUNNING = False

    threading.Thread(target=_job, daemon=True).start()


def load_my_cn_character(auto_refresh_ttl_sec: int = 300) -> dict[str, Any] | None:
    if not MY_CN_CHAR_PATH.exists():
        return None
    try:
        import time as _t
        if auto_refresh_ttl_sec > 0 and (_t.time() - MY_CN_CHAR_PATH.stat().st_mtime) >= auto_refresh_ttl_sec:
            _trigger_bg_wegame_refresh()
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

    reason_txt = banner or (
        f"与当前角色 [{my_class}] 穿戴的 [{worn_name}] ({round(worn_score, 1)}分) 差值 {score_delta:+.1f} 分"
        + ("（流派不匹配，建议卖货）" if arch_mismatch else "")
    )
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
        "reason": reason_txt,
    }


class CraftEVEngine:
    """离线做装期望收益与亏损风险评估引擎（双模式 × 双风险层）。"""

    def __init__(self, scoring_engine: ItemScoringEngine | None = None) -> None:
        self.scorer = scoring_engine or ItemScoringEngine()
        self._extra_mats: dict[str, float] = {}
        self._atlas: dict[str, Any] = {}
        self._load_v3_atlas()

    def _load_v3_atlas(self) -> None:
        ops_p = VAULT_ROOT / "crafting_operators_1_0.json"
        if ops_p.exists():
            try:
                ops = json.loads(ops_p.read_text(encoding="utf-8"))
                self._extra_mats = {k: float(v) for k, v in (ops.get("default_extra_material_prices_ex") or {}).items()}
            except Exception:
                pass
        atlas_p = VAULT_ROOT / "season_craft_atlas_1_0.json"
        if atlas_p.exists():
            try:
                self._atlas = json.loads(atlas_p.read_text(encoding="utf-8"))
            except Exception:
                pass

    def _mat_cost(self, name: str, default: float = 1.0) -> float:
        mats = self.scorer.intel.get("crafting_materials_ex") or {}
        if name in mats:
            return float(mats[name])
        if name in self._extra_mats:
            return float(self._extra_mats[name])
        return float(default)

    def _candidate_pool(
        self,
        mod_category: str,
        ilvl: int,
        existing_families: set[str],
        affix_filter: str = "",  # "前缀" | "后缀" | ""
        min_tier_level_floor: int = 0,
        slot_group: str = "armour",
        required_any_tags: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """从 P2F 1.0 本地 17,323 词缀权重池中抽取该装备当前合法的候选新词缀分布（支持同质化标签过滤）。"""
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
                    if required_any_tags:
                        r_tags = set(r.get("tags") or [])
                        if not (r_tags & required_any_tags):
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
                        "tags": r.get("tags") or [],
                        "sample_text": self._materialize_mid_text(r["text"], r["mid"]),
                        "template": r["text"],
                    })
            if out:
                break
        return out

    def _resolve_special_mods(self, store: dict[str, list[dict[str, Any]]], mod_cat: str, slot_group: str) -> list[dict[str, Any]]:
        fallback_by_group = {
            "boots": "鞋子(str)", "armour": "护甲(str)", "weapon_attack": "双手锤",
            "weapon_caster": "法杖", "amulet": "项链", "ring": "戒指", "belt": "腰带",
            "quiver": "箭袋", "jewel": "戒指",
        }
        for c in (mod_cat, fallback_by_group.get(slot_group, "")):
            if c and store.get(c):
                return store[c]
        return []

    @staticmethod
    def _bone_label_for_slot(slot_group: str) -> str:
        if slot_group in ("amulet", "ring", "belt"):
            return "锁骨"
        if slot_group in ("weapon_attack", "weapon_caster", "quiver"):
            return "颚骨"
        if slot_group == "jewel":
            return "头骨"
        return "肋骨"

    def _simulate_order_stat_step(
        self,
        item: dict[str, Any],
        base_v0: float,
        step_id: str,
        step_name: str,
        materials_desc: str,
        cost_ex: float,
        pool: list[dict[str, Any]],
        k_choices: int = 3,
        risk_tier: str = "low",
        mode: str = "profit",
        self_gap_fams: set[str] | None = None,
        system_tag: str = "深渊",
    ) -> dict[str, Any] | None:
        """
        深渊亵渎（3选1 / 叠加回响预兆6选1）精确顺序统计量闭式积分：
        P(max_{1..k} V = v_i) = F_i^k - F_{i-1}^k，零蒙特卡洛误差，毫秒级完成！
        """
        total_w = sum(float(c.get("weight") or 1.0) for c in pool)
        if total_w <= 0:
            return None

        base_mods = list(item.get("mods") or [])
        scored_outcomes: list[tuple[float, float, float, str]] = []  # (prob, new_v, new_s, label)
        # 按文本去重聚合权重
        dedup: dict[str, dict[str, Any]] = {}
        for c in pool:
            st = self._materialize_mid_text(c["text"], float(c.get("mid") or 0))
            if st not in dedup:
                dedup[st] = {"text": st, "weight": float(c.get("weight") or 1.0), "family": c.get("family", "other"), "lich": c.get("lich", "")}
            else:
                dedup[st]["weight"] += float(c.get("weight") or 1.0)

        for d in dedup.values():
            p = d["weight"] / total_w
            trial = dict(item)
            trial["mods"] = base_mods + ["[渎灵]" + d["text"]]
            sc = self.scorer.score_item(trial)
            ns = float(sc["score"])
            nv = max(base_v0, score_to_estimated_ex(ns, self.scorer.intel))
            if mode == "self" and self_gap_fams and d["family"] in self_gap_fams:
                nv = nv * 1.25 + 8.0
            lich_s = f"/{d['lich']}" if d["lich"] else ""
            scored_outcomes.append((p, nv, ns, f"[渎灵{lich_s}] {d['text']}"))

        # 按价值升序排列计算精确顺序统计量分布
        scored_outcomes.sort(key=lambda x: x[1])
        cdf_prev = 0.0
        exp_val = 0.0
        p_profit = 0.0
        p_loss = 0.0
        downside_risk = 0.0
        final_dist: list[tuple[float, float, float, str]] = []
        for p, nv, ns, lbl in scored_outcomes:
            cdf_cur = min(1.0, cdf_prev + p)
            pk = (cdf_cur ** k_choices) - (cdf_prev ** k_choices)
            cdf_prev = cdf_cur
            if pk <= 1e-9:
                continue
            exp_val += pk * nv
            if nv - base_v0 - cost_ex > 0.5:
                p_profit += pk
            else:
                p_loss += pk
                downside_risk += pk * max(0.0, base_v0 + cost_ex - nv)
            final_dist.append((pk, nv, ns, f"{lbl} (选出率{pk*100:.1f}%)"))

        ev_ex = round(exp_val - base_v0 - cost_ex, 1)
        mat_roi = round(ev_ex / max(0.25, cost_ex), 3)
        invested = max(1.0, base_v0 + cost_ex)
        final_dist.sort(key=lambda x: x[1], reverse=True)
        cum_p, top10_acc = 0.0, 0.0
        for pk, nv, _, _ in final_dist:
            take = min(pk, max(0.0, 0.10 - cum_p))
            if take > 0:
                top10_acc += take * nv
                cum_p += take
            if cum_p >= 0.10:
                break
        top10_val = round(top10_acc / max(1e-6, cum_p), 1) if cum_p > 0 else round(base_v0, 1)
        highlights = [f"{lbl} → 估约 {int(round(v))}E" for _, v, _, lbl in final_dist[:3] if v > base_v0 + cost_ex + 2.0]
        return {
            "step_id": step_id,
            "step_name": f"[{system_tag}] {step_name}",
            "system": system_tag,
            "risk_tier": risk_tier,
            "materials": materials_desc,
            "currency": materials_desc,
            "cost_ex": round(cost_ex, 2),
            "ev_ex": ev_ex,
            "roi": mat_roi,
            "p_profit": round(p_profit, 3),
            "p_upgrade": round(p_profit, 3),
            "p_loss": round(p_loss, 3),
            "p_brick": 0.0,
            "downside_risk_ex": round(downside_risk, 2),
            "drawdown_ratio": round(downside_risk / invested, 3),
            "worst_case_ex": round(max(0.0, base_v0 - cost_ex), 1),
            "top10_value_ex": top10_val,
            "craft_ratio": round(ev_ex / (downside_risk + 0.5), 2),
            "hit_highlights": highlights,
            "reason": f"{k_choices}选1精确期望 +{ev_ex}E；若出歪可用「光明预兆+剥离石」100%安全剥离渎灵词缀重来，不伤原有好词！" + (f" 顶级目标：{highlights[0]}" if highlights else ""),
            "stop_rule": f"显现命中顶阶渎灵词缀即可收手；若不满意可用「光明预兆 + 剥离石」无损回退。",
        }

    def _simulate_magic_essence_steps(
        self,
        item: dict[str, Any],
        base_v0: float,
        mod_cat: str,
        slot_group: str,
        ilvl: int,
        existing_fams: set[str],
        mode: str = "profit",
        self_gap_fams: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """蓝装→黄装 精华必出核心词缀（100% 确定性词缀，0 毁胚风险！）。"""
        ess_list = self._resolve_special_mods(self.scorer.tier_index.essence_mods_by_cat, mod_cat, slot_group)
        if not ess_list:
            return []
        base_mods = list(item.get("mods") or [])
        best_by_name: dict[str, dict[str, Any]] = {}
        for em in ess_list:
            if int(em.get("level") or 0) > max(ilvl, 80):
                continue
            fam = str(em.get("family") or "other")
            if fam in existing_fams and fam != "ele_res_single":
                continue
            ename = str(em.get("name") or "")
            if not ename or "次级" in ename:
                continue
            st = self._materialize_mid_text(em["text"], float(em.get("mid") or 0))
            trial = dict(item)
            trial["rarity"] = "Rare"
            trial["mods"] = base_mods + [st]
            sc = self.scorer.score_item(trial)
            nv = max(base_v0, score_to_estimated_ex(float(sc["score"]), self.scorer.intel))
            if mode == "self" and self_gap_fams and fam in self_gap_fams:
                nv = nv * 1.25 + 8.0
            cost = self._mat_cost("高阶精华", 10.0) if ("强效" in ename or "高阶" in ename) else self._mat_cost("普通精华", 2.5)
            ev_ex = round(nv - base_v0 - cost, 1)
            if ev_ex <= 1.0:
                continue
            prev = best_by_name.get(ename)
            if prev is None or ev_ex > prev["ev_ex"]:
                best_by_name[ename] = {
                    "step_id": f"essence_{ename}",
                    "step_name": f"[精髓] {ename} 蓝升黄（100%必出：{st}）",
                    "system": "精髓",
                    "risk_tier": "low",
                    "materials": f"{ename} ×1",
                    "currency": f"{ename} ×1",
                    "cost_ex": round(cost, 2),
                    "ev_ex": ev_ex,
                    "roi": round(ev_ex / max(0.25, cost), 3),
                    "p_profit": 1.0,
                    "p_upgrade": 1.0,
                    "p_loss": 0.0,
                    "p_brick": 0.0,
                    "downside_risk_ex": 0.0,
                    "drawdown_ratio": 0.0,
                    "worst_case_ex": round(nv - cost, 1),
                    "top10_value_ex": round(nv, 1),
                    "craft_ratio": round(ev_ex / 0.5, 2),
                    "hit_highlights": [f"100% 必出 [{st}] → 估约 {int(round(nv))}E"],
                    "reason": f"比盲点富豪更稳！100% 确定写入 [{st}]，零随机失手风险，升级后还可再接深渊骨/崇高补满。",
                    "stop_rule": "精华必出目标词缀后，视空槽情况接入深渊渎灵骨或同质化崇高预兆。",
                }
        ranked = sorted(best_by_name.values(), key=lambda x: x["ev_ex"], reverse=True)
        return ranked[:2]

    def _simulate_crystallisation_essence(
        self,
        item: dict[str, Any],
        scored: dict[str, Any],
        base_v0: float,
        mod_cat: str,
        slot_group: str,
        ilvl: int,
        existing_fams: set[str],
        mode: str = "profit",
        self_gap_fams: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """黄装：左/右旋结晶预兆 + 完美精华（只移除前/后缀之一，100% 必写指定顶阶精华词缀！）。"""
        perf_list = self._resolve_special_mods(self.scorer.tier_index.perfect_essence_mods_by_cat, mod_cat, slot_group)
        if not perf_list:
            return []
        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        side_mods: dict[str, list[dict[str, Any]]] = {"前缀": [], "后缀": []}
        for m in mods_ev:
            raw_t = str(m.get("text") or "")
            if raw_t.startswith(("[符文]", "[基底]", "[附魔]", "[分裂]")):
                continue
            ev_t = self.scorer.tier_index.evaluate_mod_tier(re.sub(r"^\[[^\]]+\]\s*", "", raw_t), mod_cat, slot_group)
            at = ev_t.get("affix_type")
            if at in side_mods:
                side_mods[at].append({"text": raw_t, "u_score": float(m.get("u_score") or 0.0), "family": m.get("family", "")})

        out: list[dict[str, Any]] = []
        base_mods = list(item.get("mods") or [])
        for side, omen_name in (("前缀", "左旋结晶预兆"), ("后缀", "右旋结晶预兆")):
            smods = side_mods[side]
            if not smods:
                continue
            # 该侧必须至少有一条低价值废词才值得用结晶预兆定向狙击
            bad_cnt = sum(1 for x in smods if x["u_score"] < 0.65)
            if bad_cnt == 0:
                continue
            # 筛选能写到合适槽位的最强完美精华（排除深渊印记标记）
            best_cand = None
            omen_cost = self._mat_cost(omen_name, 35.0)
            ess_cost = self._mat_cost("完美精华", 38.0)
            total_cost = omen_cost + ess_cost
            for pm in perf_list:
                ename = str(pm.get("name") or "")
                if not ename or "深渊精华" in ename:
                    continue
                if int(pm.get("level") or 0) > max(ilvl, 82):
                    continue
                fam = str(pm.get("family") or "other")
                if fam in existing_fams and fam != "ele_res_single":
                    continue
                st = self._materialize_mid_text(pm["text"], float(pm.get("mid") or 0))
                # 均匀遍历该侧被移除的每条词缀
                exp_v = 0.0
                p_profit = 0.0
                p_brick = 0.0
                downside = 0.0
                worst_v = base_v0
                best_v = 0.0
                prob_each = 1.0 / len(smods)
                for rem in smods:
                    tmods = [x for x in base_mods if x != rem["text"]] + [st]
                    trial = dict(item)
                    trial["mods"] = tmods
                    sc = self.scorer.score_item(trial)
                    nv = score_to_estimated_ex(float(sc["score"]), self.scorer.intel)
                    if mode == "self" and self_gap_fams and fam in self_gap_fams:
                        nv = nv * 1.25 + 8.0
                    exp_v += prob_each * nv
                    if nv - base_v0 - total_cost > 0.5:
                        p_profit += prob_each
                    else:
                        downside += prob_each * max(0.0, base_v0 + total_cost - nv)
                    if rem["u_score"] >= 0.95 and nv < base_v0 * 0.78:
                        p_brick += prob_each
                    worst_v = min(worst_v, nv)
                    best_v = max(best_v, nv)
                ev_ex = round(exp_v - base_v0 - total_cost, 1)
                if best_cand is None or ev_ex > best_cand["ev_ex"]:
                    invested = max(1.0, base_v0 + total_cost)
                    best_cand = {
                        "step_id": f"cryst_{side}_{ename}",
                        "step_name": f"[精髓×预兆] {omen_name} + {ename}（只剥{side}，100%写入：{st}）",
                        "system": "精髓×预兆",
                        "risk_tier": "low" if p_brick == 0.0 else "high",
                        "materials": f"{omen_name} ×1 + {ename} ×1",
                        "currency": f"{omen_name} ×1 + {ename} ×1",
                        "cost_ex": round(total_cost, 2),
                        "ev_ex": ev_ex,
                        "roi": round(ev_ex / max(1.0, total_cost if p_brick == 0 else invested), 3),
                        "p_profit": round(p_profit, 3),
                        "p_upgrade": round(p_profit, 3),
                        "p_loss": round(1.0 - p_profit, 3),
                        "p_brick": round(p_brick, 3),
                        "downside_risk_ex": round(downside, 2),
                        "drawdown_ratio": round(downside / invested, 3),
                        "worst_case_ex": round(max(0.0, worst_v - total_cost), 1),
                        "top10_value_ex": round(best_v, 1),
                        "craft_ratio": round(ev_ex / (downside + 1.0), 2),
                        "hit_highlights": [f"只动{side}({len(smods)}条中{bad_cnt}条废词)，100%写入 [{st}] → 最高估约 {int(round(best_v))}E"],
                        "reason": f"利用{omen_name}锁定只移除{side}，精准替换废词并必出顶阶精华词缀 [{st}]（误伤好词概率 {int(round(p_brick*100))}%）。",
                        "stop_rule": "若只剩 1 条废词在该侧则 100% 无损狙击；若同侧有核心 T1 请评估回撤风险。",
                    }
            if best_cand and best_cand["ev_ex"] > 2.0:
                out.append(best_cand)
        return out

    def _evaluate_normal_white_base(
        self,
        item: dict[str, Any],
        scored: dict[str, Any],
        base_v0: float,
        mod_cat: str,
        slot_group: str,
        ilvl: int,
        mode: str = "profit",
        self_gap_fams: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """白底材（Normal）多路径起手 EV：普通/高级/完美蜕变石、点金/左右旋炼金预兆、高价暗金机会石/机遇预兆！"""
        low_c: list[dict[str, Any]] = []
        high_c: list[dict[str, Any]] = []
        bt = str(item.get("base_type") or item.get("name") or "")
        prem_bases = self.scorer.intel.get("premium_bases") or {}
        chance_targets = self.scorer.intel.get("chance_unique_targets") or {}
        is_worthy = (ilvl >= 78) or (bt in prem_bases) or (bt in chance_targets)
        if not is_worthy:
            return low_c, high_c

        # 1. 普通蜕变石（极低成本 0.05E 试水）
        p_tr = self._candidate_pool(mod_cat, ilvl, set(), slot_group=slot_group)
        s_tr = self._simulate_additive_step(
            item, base_v0, "transmute_normal", "[白底起手] 蜕变石起手（极低成本试水出 T1 核心词）", "蜕变石 ×1",
            self._mat_cost("蜕变石", 0.05), p_tr, new_rarity="Magic",
            risk_tier="low", mode=mode, self_gap_fams=self_gap_fams,
        )
        if s_tr:
            low_c.append(s_tr)

        # 2. 高级蜕变石（最低词缀等级 44，过滤垃圾低阶）
        p_gtr = self._candidate_pool(mod_cat, ilvl, set(), min_tier_level_floor=44, slot_group=slot_group)
        s_gtr = self._simulate_additive_step(
            item, base_v0, "greater_transmute", "[白底起手] 高级蜕变石（词缀等级≥44，高效筛 T1/T2 蓝胚）", "高级蜕变石 ×1",
            self._mat_cost("高级蜕变石", 1.2), p_gtr or p_tr, new_rarity="Magic",
            risk_tier="low", mode=mode, self_gap_fams=self_gap_fams,
        )
        if s_gtr:
            low_c.append(s_gtr)

        # 3. 完美蜕变石（最低词缀等级 70！ilvl 81/82 T0 底材狙击 T1 核心词最强起手）
        if ilvl >= 78:
            p_ptr = self._candidate_pool(mod_cat, ilvl, set(), min_tier_level_floor=70, slot_group=slot_group)
            s_ptr = self._simulate_additive_step(
                item, base_v0, "perfect_transmute", "[白底起手] 完美蜕变石（词缀等级≥70，直狙 T1 核心蓝底→再接精华）", "完美蜕变石 ×1",
                self._mat_cost("完美蜕变石", 6.0), p_ptr or p_gtr or p_tr, new_rarity="Magic",
                risk_tier="high", mode=mode, self_gap_fams=self_gap_fams,
            )
            if s_ptr:
                high_c.append(s_ptr)

        # 4. 传奇白底机会石 / 机遇预兆 + 机会石（如重革腰带→猎首、星芒护身符、君威长剑）
        ct = chance_targets.get(bt)
        if isinstance(ct, dict):
            u_name = str(ct.get("unique_name") or "目标传奇")
            u_val = float(ct.get("est_value_ex") or 400.0)
            p_hit = float(ct.get("hit_prob") or 0.01)
            c_orb = self._mat_cost("机会石", 12.0)
            c_omen = self._mat_cost("机遇预兆", 18.0)
            # 裸点机会石（失败摧毁底材）
            ev_raw = round(p_hit * u_val - base_v0 - c_orb, 1)
            invested = max(1.0, base_v0 + c_orb)
            high_c.append({
                "step_id": "chance_orb_raw",
                "step_name": f"[白底搏暗金] 机会石直点（目标：{u_name}，估约 {int(u_val)}E）",
                "system": "白底起手",
                "risk_tier": "high",
                "materials": "机会石 ×1",
                "currency": "机会石 ×1",
                "cost_ex": round(c_orb, 2),
                "ev_ex": ev_raw,
                "roi": round(ev_raw / invested, 3),
                "p_profit": round(p_hit, 4),
                "p_upgrade": round(p_hit, 4),
                "p_loss": round(1.0 - p_hit, 4),
                "p_brick": round(1.0 - p_hit, 4),
                "downside_risk_ex": round((1.0 - p_hit) * invested, 2),
                "drawdown_ratio": round(1.0 - p_hit, 3),
                "worst_case_ex": 0.0,
                "top10_value_ex": round(u_val, 1),
                "craft_ratio": round(ev_raw / (invested + 1.0), 2),
                "hit_highlights": [f"命中 [{u_name}] (约 {p_hit*100:.2f}%) → 估约 {int(u_val)}E"],
                "reason": f"未命中将摧毁白底材；若该白底材本身昂贵（>{int(c_omen)}E），建议叠加「机遇预兆」防毁胚！",
                "stop_rule": "单发博弈工艺，请控制单次投入预算。",
            })
            # 若白底本身价值高于机遇预兆，追加「机遇预兆 + 机会石」防摧毁方案
            if base_v0 >= c_omen * 0.8:
                ev_safe = round(p_hit * u_val + (1.0 - p_hit) * base_v0 - base_v0 - (c_orb + c_omen), 1)
                high_c.append({
                    "step_id": "chance_orb_omen",
                    "step_name": f"[白底×预兆] 机遇预兆 + 机会石（防摧毁底材，博 {u_name}）",
                    "system": "白底×预兆",
                    "risk_tier": "high",
                    "materials": "机遇预兆 ×1 + 机会石 ×1",
                    "currency": "机遇预兆 ×1 + 机会石 ×1",
                    "cost_ex": round(c_orb + c_omen, 2),
                    "ev_ex": ev_safe,
                    "roi": round(ev_safe / max(1.0, c_orb + c_omen), 3),
                    "p_profit": round(p_hit, 4),
                    "p_upgrade": round(p_hit, 4),
                    "p_loss": round(1.0 - p_hit, 4),
                    "p_brick": 0.0,
                    "downside_risk_ex": round((1.0 - p_hit) * (c_orb + c_omen), 2),
                    "drawdown_ratio": round((c_orb + c_omen) / max(1.0, base_v0 + c_orb + c_omen), 3),
                    "worst_case_ex": round(max(0.0, base_v0 - c_orb - c_omen), 1),
                    "top10_value_ex": round(u_val, 1),
                    "craft_ratio": round(ev_safe / max(1.0, c_orb + c_omen), 2),
                    "hit_highlights": [f"失败保留高价白底材，命中 [{u_name}] → 估约 {int(u_val)}E"],
                    "reason": "机遇预兆保证未命中时不摧毁昂贵白底，把最大回撤锁定在材料费内。",
                    "stop_rule": "仅当白底市价高于机遇预兆价格时使用。",
                })
        return low_c, high_c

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
            "currency": materials_desc,
            "cost_ex": round(cost_ex, 2),
            "ev_ex": ev_ex,
            "roi": mat_roi,
            "p_profit": round(p_profit, 3),
            "p_upgrade": round(p_profit, 3),
            "p_loss": round(p_loss, 3),
            "p_brick": 0.0,
            "downside_risk_ex": round(downside_risk, 2),
            "drawdown_ratio": dd_ratio,
            "worst_case_ex": round(max(0.0, min_val - cost_ex), 1),
            "top10_value_ex": top10_val,
            "craft_ratio": craft_ratio,
            "hit_highlights": highlights,
            "reason": ("核心命中目标：" + "；".join(highlights[:2])) if highlights else "低成本扩词，最大亏损仅封顶于单次材料费。",
            "stop_rule": f"出上方任一 T1/T2 协同词缀后，估价突破 {int(round(max(base_v0 * 1.6, base_v0 + cost_ex + 25)))}E 可评估停手出售。",
        }

    def _simulate_post_corrupt_endgame(self, item: dict[str, Any], scored: dict[str, Any], base_v0: float, slot_group: str) -> list[dict[str, Any]]:
        """1.0 已腐化装备并非终点：四大献祭宝珠（删1显式换顶级腐化阶） + 建筑师宝珠（50/50双瓦冲镜子价）！"""
        out: list[dict[str, Any]] = []
        base_score = float(scored.get("score") or 0.0)
        if base_v0 < 80.0 or base_score < 62.0:
            return out

        sac_map = {
            "weapon_attack": ("约马克之献祭宝珠", 68.0),
            "weapon_caster": ("约马克之献祭宝珠", 68.0),
            "quiver": ("约马克之献祭宝珠", 68.0),
            "amulet": ("卡马萨之献祭宝珠", 75.0),
            "ring": ("卡马萨之献祭宝珠", 75.0),
            "belt": ("卡马萨之献祭宝珠", 75.0),
            "jewel": ("尤格尔之献祭宝珠", 48.0),
        }
        sac_name, sac_def = sac_map.get(slot_group, ("科佩克之献祭宝珠", 55.0))
        c_sac = self._mat_cost(sac_name, sac_def)

        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        exp_mods = [m for m in mods_ev if not str(m.get("text", "")).startswith(("[符文]", "[基底]", "[附魔]", "[分裂]"))]
        dead_cnt = sum(1 for m in exp_mods if float(m.get("u_score") or 0.0) < 0.65)
        total_exp = max(1, len(exp_mods))
        # 若删掉的是废词 -> 顶级腐化附魔暴涨 2.5x；若删掉核心 T1 -> 贬值至 45%
        p_win = max(0.18, min(0.65, (dead_cnt / total_exp) * 0.85 + 0.15))
        p_brick = 1.0 - p_win
        v_win = base_v0 * (2.6 if base_score >= 78 else 2.1)
        v_lose = base_v0 * 0.45
        ev_sac = round(p_win * v_win + p_brick * v_lose - base_v0 - c_sac, 1)
        inv = max(1.0, base_v0 + c_sac)
        dd = p_brick * max(0.0, base_v0 + c_sac - v_lose)
        out.append({
            "step_id": "orb_of_sacrifice",
            "step_name": f"[瓦尔二段] {sac_name}（以随机删1显式词为代价，大幅升阶腐化附魔）",
            "system": "瓦尔二段",
            "risk_tier": "high",
            "materials": f"{sac_name} ×1",
            "currency": f"{sac_name} ×1",
            "cost_ex": round(c_sac, 2),
            "ev_ex": ev_sac,
            "roi": round(ev_sac / inv, 3),
            "p_profit": round(p_win, 3),
            "p_upgrade": round(p_win, 3),
            "p_loss": round(p_brick, 3),
            "p_brick": round(p_brick, 3),
            "downside_risk_ex": round(dd, 2),
            "drawdown_ratio": round(dd / inv, 3),
            "worst_case_ex": round(v_lose, 1),
            "top10_value_ex": round(v_win, 1),
            "craft_ratio": round(ev_sac / (dd + 1.0), 2),
            "hit_highlights": [f"命中删废词({dead_cnt}/{total_exp})+顶阶腐化附魔({int(p_win*100)}%) → 估约 {int(round(v_win))}E"],
            "reason": f"1.0 红女王宝库专属工艺：当前显式词中有 {dead_cnt} 条废词，删废词升阶附魔期望净利 {ev_sac:+.1f}E（⚠️ 误删核心词概率 {int(p_brick*100)}%）。",
            "stop_rule": "仅对非自用唯一主装、且已有优质腐化基底但含 1~2 条废显式词的装备操作。",
        })

        # 建筑师宝珠（50/50 二次双瓦：50% 加第二条强力腐化附魔翻 2.7x，50% 直接摧毁！）
        c_arch = self._mat_cost("建筑师宝珠", 110.0)
        v_arch_win = base_v0 * (2.8 if base_score >= 82 else 2.3)
        ev_arch = round(0.50 * v_arch_win - base_v0 - c_arch, 1)
        inv_a = max(1.0, base_v0 + c_arch)
        out.append({
            "step_id": "architect_double_corrupt",
            "step_name": "[瓦尔二段] 建筑师宝珠（50% 追加第二条腐化附魔翻倍 / 50% 彻底摧毁！）",
            "system": "瓦尔二段",
            "risk_tier": "high",
            "materials": "建筑师宝珠 ×1",
            "currency": "建筑师宝珠 ×1",
            "cost_ex": round(c_arch, 2),
            "ev_ex": ev_arch,
            "roi": round(ev_arch / inv_a, 3),
            "p_profit": 0.50,
            "p_upgrade": 0.50,
            "p_loss": 0.50,
            "p_brick": 0.50,
            "downside_risk_ex": round(0.50 * inv_a, 2),
            "drawdown_ratio": 0.50,
            "worst_case_ex": 0.0,
            "top10_value_ex": round(v_arch_win, 1),
            "craft_ratio": round(ev_arch / (0.50 * inv_a + 1.0), 2),
            "hit_highlights": [f"50% 成功追加双腐化附魔 → 估约 {int(round(v_arch_win))}E（50% 装备直接消失）"],
            "reason": "极高方差大资本终局冲顶工具；仅建议本金充足(25D+)且目标双瓦溢价极高时搏顶。",
            "stop_rule": "绝不对自用主装使用；建议先确保有备胎装。",
        })
        return out

    def _simulate_forgemark_and_catalyst_and_finish(
        self,
        item: dict[str, Any],
        scored: dict[str, Any],
        base_v0: float,
        mod_cat: str,
        slot_group: str,
        open_p: int,
        open_s: int,
        has_fractured: bool,
        has_rune: bool,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """补充 1.0 三大关键系统算子：锻印/血印锁核 + 裂隙催化×催化崇高预兆 + 满孔符文/灵核/迷雾涂油收尾套利。"""
        low_add: list[dict[str, Any]] = []
        high_add: list[dict[str, Any]] = []
        base_score = float(scored.get("score") or 0.0)
        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        exp_mods = [m for m in mods_ev if not str(m.get("text", "")).startswith(("[符文]", "[基底]", "[附魔]", "[分裂]"))]
        t1_cnt = sum(1 for m in exp_mods if str(m.get("tier") or "").startswith("T1/"))
        dead_cnt = sum(1 for m in exp_mods if float(m.get("u_score") or 0.0) < 0.6)

        # A. 锻印重铸 / 破溃宝珠锁核（1.0 核心机制：未分裂且有 T1+废词的 4~5 词半成品）
        if not has_fractured and t1_cnt >= 1 and dead_cnt >= 1 and 3 <= len(exp_mods) <= 5 and base_v0 >= 40.0:
            fg_map = {
                "weapon_attack": ("赤红之铁", 24.0), "weapon_caster": ("赤红之铁", 24.0), "quiver": ("赤红之铁", 24.0),
                "amulet": ("赤红之金", 32.0), "ring": ("赤红之金", 32.0),
            }
            fg_name, fg_def = fg_map.get(slot_group, ("猩红之皮", 22.0))
            c_fg = self._mat_cost(fg_name, fg_def)
            # 锻印替换废词并在重铸台转化为随机永久分裂词（约 35% 命中核心分裂词升值 2.1x，其余保底 1.05x）
            p_hit = 0.35
            v_hit = base_v0 * 2.15
            ev_fg = round(p_hit * v_hit + (1.0 - p_hit) * (base_v0 * 0.96) - base_v0 - c_fg, 1)
            if ev_fg > 8.0:
                inv = max(1.0, base_v0 + c_fg)
                dd = (1.0 - p_hit) * (c_fg + base_v0 * 0.04)
                high_add.append({
                    "step_id": "forgemark_reforge",
                    "step_name": f"[锻印锁核] {fg_name} 替换废词 → 重铸台生成永久分裂锁词",
                    "system": "锻印",
                    "risk_tier": "high",
                    "materials": f"{fg_name} ×1",
                    "currency": f"{fg_name} ×1",
                    "cost_ex": round(c_fg, 2),
                    "ev_ex": ev_fg,
                    "roi": round(ev_fg / inv, 3),
                    "p_profit": p_hit,
                    "p_upgrade": p_hit,
                    "p_loss": round(1.0 - p_hit, 3),
                    "p_brick": 0.08,
                    "downside_risk_ex": round(dd, 2),
                    "drawdown_ratio": round(dd / inv, 3),
                    "worst_case_ex": round(max(0.0, base_v0 * 0.92 - c_fg), 1),
                    "top10_value_ex": round(v_hit, 1),
                    "craft_ratio": round(ev_fg / (dd + 1.0), 2),
                    "hit_highlights": [f"用{fg_name}把废词转为永久分裂词（每件限1次），锁核后可零风险洗另一侧 → 估约 {int(round(v_hit))}E"],
                    "reason": "1.0 瓦尔克拉斯征服者核心锁词工艺：每件装备仅能锻印重铸 1 次，建议对高物等 T0 胚子使用。",
                    "stop_rule": "出优质分裂词后立刻转入结晶预兆+合金或深渊安全循环封顶。",
                })

        # B. 裂隙催化剂 × 催化崇高预兆（饰品专属跨系统红利：先打满 20% 催化剂再点催化崇高！）
        if slot_group in ("amulet", "ring", "belt") and (open_p + open_s) > 0 and base_v0 >= 35.0:
            c_cat = self._mat_cost("裂隙催化剂套装(20%)", 8.0) + self._mat_cost("催化崇高预兆", 26.0) + self._mat_cost("崇高石", 1.0)
            tag_info = ((self._atlas.get("tag_concentration_by_cat") or {}).get(mod_cat) or {})
            top_lifts = tag_info.get("top_tag_lifts") or {}
            best_tag, lift = next(iter(top_lifts.items()), ("生命/元素", 2.4))
            # 利用离线赛季分析器算出的真实 Tag 浓缩倍率估算增幅
            p_up = min(0.68, 0.22 * min(3.2, float(lift)))
            v_up = base_v0 * (1.75 if base_score >= 68 else 1.55) + 45.0
            ev_cat = round(p_up * v_up + (1.0 - p_up) * base_v0 - base_v0 - c_cat, 1)
            if ev_cat > 6.0:
                dd = (1.0 - p_up) * c_cat
                low_add.append({
                    "step_id": "breach_catalyst_exalt",
                    "step_name": f"[裂隙×预兆] 20% 裂隙催化剂 + 催化崇高预兆（浓缩 [{best_tag}] 权重 {lift}x）",
                    "system": "裂隙×预兆",
                    "risk_tier": "low",
                    "materials": "对应裂隙催化剂 20% + 催化崇高预兆 ×1 + 崇高石 ×1",
                    "currency": "裂隙催化剂 20% + 催化崇高预兆 + 崇高石",
                    "cost_ex": round(c_cat, 2),
                    "ev_ex": ev_cat,
                    "roi": round(ev_cat / max(1.0, c_cat), 3),
                    "p_profit": round(p_up, 3),
                    "p_upgrade": round(p_up, 3),
                    "p_loss": round(1.0 - p_up, 3),
                    "p_brick": 0.0,
                    "downside_risk_ex": round(dd, 2),
                    "drawdown_ratio": round(dd / max(1.0, base_v0 + c_cat), 3),
                    "worst_case_ex": round(max(0.0, base_v0 - c_cat), 1),
                    "top10_value_ex": round(v_up, 1),
                    "craft_ratio": round(ev_cat / (dd + 0.5), 2),
                    "hit_highlights": [f"打满 20% 催化剂激活催化崇高预兆，[{best_tag}] 命中权重放大 {lift} 倍 → 估约 {int(round(v_up))}E"],
                    "reason": "饰品 0 毁胚跨系统联动：催化剂既直接放大已有词缀数值，又给催化崇高预兆提供权重加权！",
                    "stop_rule": "命中 T1/T2 目标词缀即可直接收尾上架。",
                })

        # C. 满孔符文 / 灵核 / 迷雾涂油 确定性收尾套利（0 毁胚）
        if (open_p + open_s) <= 1 and base_score >= 62.0 and not has_rune:
            is_amu = (slot_group == "amulet")
            c_fin = self._mat_cost("迷雾涂油(核心大点)", 14.0) if is_amu else self._mat_cost("满孔+顶配符文/灵核", 12.0)
            fin_gain = round(base_v0 * (0.14 if is_amu else 0.12), 1)
            ev_fin = round(fin_gain - c_fin, 1)
            if ev_fin > 6.0:
                lbl = "迷雾液化情感涂油核心大点 + 20% 催化剂" if is_amu else "工匠石打满孔 + 插入主流顶配符文/瓦尔灵核"
                low_add.append({
                    "step_id": "deterministic_finish",
                    "step_name": f"[零风险收尾] {lbl}（提升成品卖相与溢价）",
                    "system": "收尾套利",
                    "risk_tier": "low",
                    "materials": "迷雾液化情感 ×3" if is_amu else "工匠石 + 顶配符文/灵核",
                    "currency": "迷雾涂油" if is_amu else "工匠石+符文/灵核",
                    "cost_ex": round(c_fin, 2),
                    "ev_ex": ev_fin,
                    "roi": round(ev_fin / max(1.0, c_fin), 3),
                    "p_profit": 1.0,
                    "p_upgrade": 1.0,
                    "p_loss": 0.0,
                    "p_brick": 0.0,
                    "downside_risk_ex": 0.0,
                    "drawdown_ratio": 0.0,
                    "worst_case_ex": round(base_v0 + ev_fin, 1),
                    "top10_value_ex": round(base_v0 + fin_gain, 1),
                    "craft_ratio": round(ev_fin / 0.5, 2),
                    "hit_highlights": [f"100% 确定性增值约 +{int(round(fin_gain))}E，且大幅加快国服异步市集出货速度"],
                    "reason": "腐化前必须完成的零毁胚收尾步骤，让裸成品立刻升级为可直接穿戴的“开箱即用”高价成品。",
                    "stop_rule": "收尾完成后直接按推荐价挂商店页，或再评估是否高风险瓦尔冲顶。",
                })

        return low_add, high_add

    @staticmethod
    def _build_multi_step_roadmap(
        rarity: str,
        slot_group: str,
        open_p: int,
        open_s: int,
        has_desecrated: bool,
        best_step: dict[str, Any] | None,
        base_v0: float,
        is_high_risk: bool = False,
    ) -> list[dict[str, Any]]:
        """生成 2~3 步多阶段工艺路线树（供 8766 做装工作台展开 & F7 预告下一步）。"""
        if not best_step:
            return []
        steps: list[dict[str, Any]] = [{
            "step_no": 1,
            "phase": "当前立刻执行",
            "action": best_step["step_name"],
            "materials": best_step.get("materials") or best_step.get("currency") or "",
            "cost_ex": best_step.get("cost_ex", 0),
            "ev_ex": best_step.get("ev_ex", 0),
            "rule": best_step.get("stop_rule") or "执行后按 Ctrl+C → F7 自动重算下一步",
        }]
        sid = str(best_step.get("step_id") or "")
        rl = rarity.lower()

        if rl == "normal":
            if "chance" not in sid:
                steps.append({
                    "step_no": 2, "phase": "蓝胚扩词",
                    "action": "若出核心 T1 词缀 → 上增幅石 / 完美增幅石补第 2 词",
                    "materials": "增幅石 / 完美增幅石 ×1", "cost_ex": 0.1, "ev_ex": 0,
                    "rule": "没出 T1/T2 核心词直接止损换下一个白底",
                })
                steps.append({
                    "step_no": 3, "phase": "蓝升黄成型",
                    "action": "用对应强效精华 100% 写入第 3 条核心词缀（或同质化加冕预兆+富豪）",
                    "materials": "强效精华 ×1", "cost_ex": 10.0, "ev_ex": 0,
                    "rule": "成型 3 词高分黄胚后，按 F7 转入深渊骨/合金精加工",
                })
        elif rl == "magic":
            if "aug" in sid:
                steps.append({
                    "step_no": 2, "phase": "蓝升黄锁定",
                    "action": "用强效精华（100% 必出目标词）升级为 3 词高分黄胚",
                    "materials": "对应强效精华 ×1", "cost_ex": 10.0, "ev_ex": 0,
                    "rule": "若增幅出废词，评估残值决定低价出或直接强效精华止损",
                })
            steps.append({
                "step_no": len(steps) + 1, "phase": "黄装核心补槽",
                "action": "接入深渊骨(3选1/回响6选1)或裂隙催化+催化崇高预兆补满核心槽",
                "materials": "遗存/远古骨 或 催化崇高预兆", "cost_ex": 25.0, "ev_ex": 0,
                "rule": "渎灵词歪了可用「光明预兆+剥离石」0 毁胚回退重抽",
            })
        elif rl == "rare":
            if "abyss" in sid or "light" in sid:
                steps.append({
                    "step_no": 2, "phase": "可逆保底分支",
                    "action": "若渎灵词歪 → 用「光明预兆 + 剥离石」0 毁胚只剥渎灵重抽；若命中 → 进第 3 步",
                    "materials": "光明预兆 + 剥离石（仅歪时用）", "cost_ex": 50.0, "ev_ex": 0,
                    "rule": "底子价值 ≥ 150E 时循环重抽期望为正",
                })
            elif (open_p + open_s) >= 2 and not has_desecrated:
                steps.append({
                    "step_no": 2, "phase": "高阶补槽",
                    "action": "补齐剩余空槽：优先深渊骨(3选1/回响6选1) 或 左右旋结晶预兆+维金合金替换废词",
                    "materials": "深渊骨 / 结晶预兆+合金", "cost_ex": 35.0, "ev_ex": 0,
                    "rule": "每步后按 F7 刷新，出高分即评估止盈",
                })
            if not is_high_risk and sid != "deterministic_finish":
                steps.append({
                    "step_no": len(steps) + 1, "phase": "零风险收尾出货",
                    "action": "打满品质/满孔 + 插顶配符文/瓦尔灵核" + (" + 迷雾涂油" if slot_group == "amulet" else "") + " → 挂国服商店页变现",
                    "materials": "工匠石 + 符文/灵核", "cost_ex": 12.0, "ev_ex": 0,
                    "rule": "稳健层到此见好就收，不赌不可逆腐化",
                })
            elif is_high_risk and "vaal" not in sid:
                steps.append({
                    "step_no": len(steps) + 1, "phase": "终局冲顶（可选）",
                    "action": "满孔满品质收尾后，视余量评估瓦尔宝珠（极品可用辛格拉发辫预览或二段献祭/双瓦）",
                    "materials": "瓦尔宝珠 / 献祭宝珠", "cost_ex": 68.0, "ev_ex": 0,
                    "rule": "仅对非自用主装操作，严格控制单次本金比例",
                })
        return steps[:3]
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

        # 1.0 已腐化装备并非终点：可走四大献祭宝珠（升阶腐化附魔）与建筑师宝珠（50/50双瓦）高风险二段冲顶！
        sg_init = str(scored.get("slot_group") or "armour")
        if corrupted:
            pc_opts = self._simulate_post_corrupt_endgame(item, scored, v0, sg_init) if not (mode == "self" and is_currently_worn) else []
            pc_opts.sort(key=lambda x: x["ev_ex"], reverse=True)
            best_pc = pc_opts[0] if pc_opts else None
            pc_pass = bool(best_pc and best_pc["ev_ex"] >= 15.0)
            return {
                "ok": True,
                "mode": mode,
                "scored": scored,
                "current_score": scored.get("score", 0.0),
                "current_grade": scored.get("grade", "D"),
                "affix_slots": {"prefix": 3, "suffix": 3, "prefixes": 3, "suffixes": 3, "max_prefix": 3, "max_suffix": 3, "open_prefix": 0, "open_suffix": 0},
                "current_value_ex": round(v0, 1),
                "is_craft_candidate": False,
                "craft_badge": "🔥可二段献祭" if pc_pass else "",
                "self_upgrade": self_info,
                "pivot_to_sell_alert": "",
                "craft_vs_buy_alert": "",
                "craft_vs_buy": {"recommend_craft": True, "note": ""},
                "low_risk_tier": {"available": False, "options": [], "roadmap": [], "advice": "装备已腐化，无低风险常规工艺（建议直接按成品挂商店页）。"},
                "high_risk_tier": (
                    {
                        "available": True, "best": best_pc, "options": pc_opts, "roadmap": self._build_multi_step_roadmap("corrupted", sg_init, 0, 0, False, best_pc, v0, True),
                        "stop_loss": best_pc.get("stop_rule", ""),
                        "advice": f"可选 1.0 腐化二段冲顶【{best_pc['step_name']}】（成本 {best_pc['cost_ex']}E，期望净利 +{best_pc['ev_ex']}E，⚠️ 毁胚率 {int(best_pc['p_brick']*100)}%）。",
                    }
                    if pc_pass and best_pc else
                    {"available": False, "best": best_pc, "options": pc_opts, "roadmap": [], "advice": "已腐化装备当前二段献祭/双瓦期望不划算，建议直接出售成品。"}
                ),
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

        # 计算前后缀占用、已有官方 tags（供同质化预兆过滤）与是否已有深渊渎灵词缀
        mod_cat = str(scored.get("mod_category") or "护甲(str)")
        sg = str(scored.get("slot_group") or "armour")
        ilvl = int(item.get("ilvl") or 80)
        mods_ev = (scored.get("breakdown") or {}).get("mod_evaluations") or []
        existing_fams: set[str] = set()
        existing_tags: set[str] = set()
        has_desecrated = False
        has_fractured = False
        has_rune = False
        desecrated_mod_texts: list[str] = []
        prefix_cnt = 0
        suffix_cnt = 0
        for m in mods_ev:
            raw_t = str(m.get("text") or "")
            if raw_t.startswith("[符文]"):
                has_rune = True
                continue
            if raw_t.startswith(("[基底]", "[附魔]")):
                continue
            if raw_t.startswith("[分裂]"):
                has_fractured = True
            if raw_t.startswith("[渎灵]"):
                has_desecrated = True
                desecrated_mod_texts.append(raw_t)
            existing_fams.add(str(m.get("family") or ""))
            ev_t = self.scorer.tier_index.evaluate_mod_tier(
                re.sub(r"^\[[^\]]+\]\s*", "", raw_t), mod_cat, sg
            )
            for tg in (ev_t.get("tags") or []):
                if tg:
                    existing_tags.add(str(tg))
            if ev_t.get("affix_type") == "前缀":
                prefix_cnt += 1
            elif ev_t.get("affix_type") == "后缀":
                suffix_cnt += 1
            else:
                if prefix_cnt <= suffix_cnt:
                    prefix_cnt += 1
                else:
                    suffix_cnt += 1

        max_p = 1 if rarity.lower() == "magic" else (2 if sg == "jewel" else 3)
        max_s = 1 if rarity.lower() == "magic" else (2 if sg == "jewel" else 3)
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

        # === 枚举全套 1.0 多系统工艺方案（白蓝底材 × 精髓 × 预兆 × 深渊）并离线精确积分 ===
        if rarity.lower() == "normal":
            nl, nh = self._evaluate_normal_white_base(item, scored, v0, mod_cat, sg, ilvl, mode=mode, self_gap_fams=self_gap_fams)
            low_candidates.extend(nl)
            high_candidates.extend(nh)

        elif rarity.lower() == "magic":
            if open_p + open_s > 0:
                af = "前缀" if open_p > 0 else "后缀"
                p_aug = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, slot_group=sg)
                s_aug = self._simulate_additive_step(
                    item, v0, "aug_magic", f"[蓝底扩词] 增幅石补第2词缀（空{af}）", "增幅石 ×1",
                    self._mat_cost("增幅石", 0.08), p_aug, new_rarity="Magic",
                    risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_aug:
                    low_candidates.append(s_aug)
                # 高级/完美增幅石（最低词缀等级 44 / 70，对 T1 单词神胚狙击第二条 T1）
                if base_score >= 45 or ilvl >= 80:
                    p_paug = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, min_tier_level_floor=70, slot_group=sg)
                    s_paug = self._simulate_additive_step(
                        item, v0, "perfect_aug", f"[蓝底扩词] 完美增幅石补{af}（词缀等级≥70，直狙双 T1 蓝胚）", "完美增幅石 ×1",
                        self._mat_cost("完美增幅石", 8.0), p_paug or p_aug, new_rarity="Magic",
                        risk_tier="low" if v0 >= 60 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_paug:
                        (low_candidates if s_paug["risk_tier"] == "low" else high_candidates).append(s_paug)

            # 1) 精华蓝升黄（100% 定向出指定核心词，通常远胜盲点富豪！）
            ess_steps = self._simulate_magic_essence_steps(item, v0, mod_cat, sg, ilvl, existing_fams, mode=mode, self_gap_fams=self_gap_fams)
            low_candidates.extend(ess_steps)

            # 2) 普通富豪石（0 毁胚风险）
            p_reg = self._candidate_pool(mod_cat, ilvl, existing_fams, slot_group=sg)
            s_reg = self._simulate_additive_step(
                item, v0, "regal_upgrade", "[蓝升黄] 富豪石升级为稀有（零毁胚稳步扩词）", "富豪石 ×1",
                self._mat_cost("富豪石", 0.35), p_reg, new_rarity="Rare",
                risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
            )
            if s_reg:
                low_candidates.append(s_reg)

            # 3) 同质化加冕预兆 + 富豪石（只出与现有词缀同 Tag 类型词缀，大幅提升同流派协同命中率！）
            if existing_tags:
                p_hreg = self._candidate_pool(mod_cat, ilvl, existing_fams, slot_group=sg, required_any_tags=existing_tags)
                if p_hreg and len(p_hreg) < len(p_reg):
                    s_hreg = self._simulate_additive_step(
                        item, v0, "homog_regal", f"[预兆组合] 同质化加冕预兆 + 富豪石（锁定同标签：{','.join(list(existing_tags)[:3])}）",
                        "同质化加冕预兆 ×1 + 富豪石 ×1",
                        self._mat_cost("同质化加冕预兆", 28.0) + self._mat_cost("富豪石", 0.35), p_hreg, new_rarity="Rare",
                        risk_tier="low" if v0 >= 120 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_hreg:
                        (low_candidates if s_hreg["risk_tier"] == "low" else high_candidates).append(s_hreg)

            # 4) 高级/完美富豪石（高保底冲顶）
            p_greg = self._candidate_pool(mod_cat, ilvl, existing_fams, min_tier_level_floor=50, slot_group=sg)
            s_greg = self._simulate_additive_step(
                item, v0, "greater_regal", "[蓝升黄] 高级/完美富豪石升级（过滤低阶冲顶）", "高级富豪石 ×1",
                self._mat_cost("高级富豪石", 3.5), p_greg or p_reg, new_rarity="Rare",
                risk_tier="high", mode=mode, self_gap_fams=self_gap_fams
            )
            if s_greg:
                high_candidates.append(s_greg)

        elif rarity.lower() == "rare":
            if open_p + open_s > 0:
                af = "前缀" if (open_p > 0 and open_s == 0) else ("后缀" if (open_s > 0 and open_p == 0) else "")
                p_ex = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, slot_group=sg)

                # 1. 普通崇高石补空位（极低成本 1E，零毁胚）
                s_ex = self._simulate_additive_step(
                    item, v0, "exalt_slam", f"[基础通货] 崇高石补空位（当前空{open_p}前{open_s}后）", "崇高石 ×1",
                    self._mat_cost("崇高石", 1.0), p_ex, risk_tier="low", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_ex:
                    low_candidates.append(s_ex)

                # 2. 深渊亵渎系统（遗存/远古骨 3选1 + 深渊回响预兆 6选1 + 左/右旋死灵预兆 + 三巫妖预兆）
                if not has_desecrated:
                    des_raw = self._resolve_special_mods(self.scorer.tier_index.desecrated_mods_by_cat, mod_cat, sg)
                    des_pool = [
                        d for d in des_raw
                        if int(d.get("level") or 0) <= max(ilvl, 82)
                        and (not af or d.get("affix_type") == af)
                        and (str(d.get("family") or "other") not in existing_fams or d.get("family") == "ele_res_single")
                    ]
                    bone_lbl = self._bone_label_for_slot(sg)
                    if des_pool:
                        # 2a. 遗存骨 3 选 1（极高性价比、0 毁胚，不满意还能用光明预兆无损剥离！）
                        s_bone = self._simulate_order_stat_step(
                            item, v0, "abyss_preserved_bone",
                            f"遗存{bone_lbl}亵渎（3选1，性价比远超盲点崇高）", f"遗存{bone_lbl} ×1",
                            self._mat_cost("遗存渎灵骨", 5.0), des_pool, k_choices=3,
                            risk_tier="low", mode=mode, self_gap_fams=self_gap_fams, system_tag="深渊"
                        )
                        if s_bone:
                            low_candidates.append(s_bone)

                        # 2b. 远古骨 + 深渊回响预兆（6 选 1 + 词缀等级≥40，顶配追梦必看！）
                        anc_pool = [d for d in des_pool if int(d.get("level") or 0) >= 40] or des_pool
                        s_echo = self._simulate_order_stat_step(
                            item, v0, "abyss_ancient_echo",
                            f"远古{bone_lbl} + 深渊回响预兆（6选1高阶保底，可配光明预兆循环重做）",
                            f"远古{bone_lbl} ×1 + 深渊回响预兆 ×1",
                            self._mat_cost("远古渎灵骨", 28.0) + self._mat_cost("深渊回响预兆", 22.0),
                            anc_pool, k_choices=6,
                            risk_tier="low" if v0 >= 180 else "high", mode=mode, self_gap_fams=self_gap_fams, system_tag="深渊×预兆"
                        )
                        if s_echo:
                            (low_candidates if s_echo["risk_tier"] == "low" else high_candidates).append(s_echo)

                        # 2c. 武器/珠宝额外支持三巫妖阵营定向预兆（黑血/领主/至高预兆）
                        if sg in ("weapon_attack", "weapon_caster", "jewel"):
                            lich_names = {"kurgal": "黑血预兆(古加尔)", "amanamu": "领主预兆(阿曼娜姆)", "ulaman": "至高预兆(乌拉曼)"}
                            best_lich = None
                            for lk, l_omen in lich_names.items():
                                lpool = [d for d in anc_pool if d.get("lich") == lk]
                                if not lpool:
                                    continue
                                s_l = self._simulate_order_stat_step(
                                    item, v0, f"abyss_lich_{lk}",
                                    f"{l_omen} + 遗存{bone_lbl}（定向锁定巫妖专属词池3选1）",
                                    f"{l_omen} ×1 + 遗存{bone_lbl} ×1",
                                    self._mat_cost("巫妖定向预兆(黑血/领主/至高)", 30.0) + self._mat_cost("遗存渎灵骨", 5.0),
                                    lpool, k_choices=3, risk_tier="high", mode=mode, self_gap_fams=self_gap_fams, system_tag="深渊×巫妖预兆"
                                )
                                if s_l and (best_lich is None or s_l["ev_ex"] > best_lich["ev_ex"]):
                                    best_lich = s_l
                            if best_lich:
                                high_candidates.append(best_lich)

                # 3. 同质化崇高预兆 + 崇高石（利用已有官方标签收窄词池！）
                if existing_tags:
                    p_hex = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, slot_group=sg, required_any_tags=existing_tags)
                    if p_hex and len(p_hex) < len(p_ex):
                        s_hex = self._simulate_additive_step(
                            item, v0, "homog_exalt", f"[预兆组合] 同质化崇高预兆 + 崇高石（仅抽同标签：{','.join(list(existing_tags)[:3])}）",
                            "同质化崇高预兆 ×1 + 崇高石 ×1",
                            self._mat_cost("同质化崇高预兆", 42.0) + self._mat_cost("崇高石", 1.0), p_hex,
                            risk_tier="low" if v0 >= 160 else "high", mode=mode, self_gap_fams=self_gap_fams
                        )
                        if s_hex:
                            (low_candidates if s_hex["risk_tier"] == "low" else high_candidates).append(s_hex)

                # 4. 左旋/右旋崇高预兆（定向补前缀或后缀）
                if open_p > 0 and open_s > 0:
                    p_pre = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter="前缀", slot_group=sg)
                    s_pre = self._simulate_additive_step(
                        item, v0, "omen_exalt_prefix", "[预兆定向] 左旋崇高预兆 + 崇高石（只补前缀）", "左旋崇高预兆 ×1 + 崇高石 ×1",
                        self._mat_cost("左旋崇高预兆", 18.0) + self._mat_cost("崇高石", 1.0), p_pre,
                        risk_tier="low" if v0 >= 80 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_pre:
                        (low_candidates if s_pre["risk_tier"] == "low" else high_candidates).append(s_pre)

                    p_suf = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter="后缀", slot_group=sg)
                    s_suf = self._simulate_additive_step(
                        item, v0, "omen_exalt_suffix", "[预兆定向] 右旋崇高预兆 + 崇高石（只补后缀）", "右旋崇高预兆 ×1 + 崇高石 ×1",
                        self._mat_cost("右旋崇高预兆", 18.0) + self._mat_cost("崇高石", 1.0), p_suf,
                        risk_tier="low" if v0 >= 80 else "high", mode=mode, self_gap_fams=self_gap_fams
                    )
                    if s_suf:
                        (low_candidates if s_suf["risk_tier"] == "low" else high_candidates).append(s_suf)

                # 5. 高级/完美崇高石（过滤低阶冲顶 T1/T2）
                p_gex = self._candidate_pool(mod_cat, ilvl, existing_fams, affix_filter=af, min_tier_level_floor=50, slot_group=sg)
                s_gex = self._simulate_additive_step(
                    item, v0, "greater_exalt", "[进阶通货] 高级/完美崇高石补位（高保底 T 阶冲顶）", "高级崇高石 ×1",
                    self._mat_cost("高级崇高石", 12.0), p_gex or p_ex,
                    risk_tier="high", mode=mode, self_gap_fams=self_gap_fams
                )
                if s_gex:
                    high_candidates.append(s_gex)

            # 6. 若已有渎灵词缀且洗歪 -> 光明预兆 + 剥离石（100% 只剥渎灵词缀，零毁胚安全重做循环！）
            if has_desecrated and desecrated_mod_texts and base_score >= 55:
                c_light = self._mat_cost("光明预兆", 35.0) + self._mat_cost("剥离石", 15.0)
                low_des = [m for m in mods_ev if str(m.get("text") or "") in desecrated_mod_texts and float(m.get("u_score") or 0) < 0.7]
                if low_des:
                    low_candidates.append({
                        "step_id": "omen_of_light_reset",
                        "step_name": f"[深渊安全循环] 光明预兆 + 剥离石（100%只剥渎灵废词 [{low_des[0].get('text')}]，零毁胚重做）",
                        "system": "深渊×预兆",
                        "risk_tier": "low",
                        "materials": "光明预兆 ×1 + 剥离石 ×1",
                        "currency": "光明预兆 ×1 + 剥离石 ×1",
                        "cost_ex": round(c_light, 2),
                        "ev_ex": round(max(12.0, v0 * 0.25 - c_light), 1),
                        "roi": round(max(0.2, (v0 * 0.25 - c_light) / max(1.0, c_light)), 3),
                        "p_profit": 0.75,
                        "p_upgrade": 0.75,
                        "p_loss": 0.25,
                        "p_brick": 0.0,
                        "downside_risk_ex": round(c_light * 0.25, 2),
                        "drawdown_ratio": round(c_light / max(1.0, v0 + c_light), 3),
                        "worst_case_ex": round(max(0.0, v0 - c_light), 1),
                        "top10_value_ex": round(v0 * 1.8, 1),
                        "craft_ratio": 1.2,
                        "hit_highlights": ["100% 只移除渎灵词缀，绝不伤其他核心 T1，随后重新上骨头+回响冲顶！"],
                        "reason": "当前渎灵词缀拖后腿；用光明预兆+剥离石无损清空渎灵槽，再上远古骨+深渊回响重抽 6 选 1。",
                        "stop_rule": "仅对底子本身价值 > 150E 的高配半成品使用此安全循环。",
                    })

            # 7. 左/右旋结晶预兆 + 完美精华（只剥前/后缀之一并必写顶阶精华词！）
            if not (mode == "self" and is_currently_worn):
                cryst_steps = self._simulate_crystallisation_essence(item, scored, v0, mod_cat, sg, ilvl, existing_fams, mode=mode, self_gap_fams=self_gap_fams)
                for cs in cryst_steps:
                    (low_candidates if cs["risk_tier"] == "low" else high_candidates).append(cs)

            # 8. 消减预兆洗废词（仅当不处于穿戴防毁保护时）
            if not (mode == "self" and is_currently_worn):
                s_whit = self._simulate_whittling_gamble(item, scored, v0, mod_cat, ilvl, existing_fams)
                if s_whit:
                    high_candidates.append(s_whit)

            # 9. 1.0 锻印锁核 + 裂隙催化×催化崇高预兆 + 满孔符文/灵核/迷雾涂油收尾套利
            l_extra, h_extra = self._simulate_forgemark_and_catalyst_and_finish(
                item, scored, v0, mod_cat, sg, open_p, open_s, has_fractured=has_fractured, has_rune=has_rune
            )
            low_candidates.extend(l_extra)
            if not (mode == "self" and is_currently_worn):
                high_candidates.extend(h_extra)

            # 10. 满词成品瓦尔冲顶（仅高风险层，且非当前唯一穿戴主装）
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

        roadmap_low = self._build_multi_step_roadmap(rarity, sg, open_p, open_s, has_desecrated, best_low if low_pass else None, v0, is_high_risk=False)
        roadmap_high = self._build_multi_step_roadmap(rarity, sg, open_p, open_s, has_desecrated, best_high if high_pass else None, v0, is_high_risk=True)

        low_tier_out = (
            {
                "available": True,
                "best": best_low,
                "options": low_candidates[:4],
                "alternatives": low_candidates[1:4],
                "roadmap": roadmap_low,
                "stop_loss": best_low.get("stop_rule", ""),
                "advice": f"推荐【{best_low['step_name']}】（成本 {best_low['cost_ex']}E，期望净利 +{best_low['ev_ex']}E，最大亏损封顶 {best_low['cost_ex']}E，0 毁胚风险）。",
            }
            if low_pass and best_low else
            {
                "available": False,
                "best": best_low,
                "options": low_candidates[:3],
                "alternatives": low_candidates[1:3],
                "roadmap": [],
                "stop_loss": best_low.get("stop_rule", "") if best_low else "",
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
                "options": high_candidates[:4],
                "alternatives": high_candidates[1:4],
                "roadmap": roadmap_high,
                "stop_loss": best_high.get("stop_rule", ""),
                "advice": (
                    f"可选冲顶【{best_high['step_name']}】（成本 {best_high['cost_ex']}E，期望净利 +{best_high['ev_ex']}E，"
                    f"前10%冲顶可值 {int(round(best_high['top10_value_ex']))}E；⚠️ 毁胚率 {int(round(best_high['p_brick']*100))}%，最坏残值 {best_high['worst_case_ex']}E）。"
                ),
            }
            if high_pass and best_high else
            {
                "available": False,
                "best": best_high,
                "options": high_candidates[:3],
                "alternatives": high_candidates[1:3],
                "roadmap": [],
                "stop_loss": best_high.get("stop_rule", "") if best_high else "",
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
            "current_score": scored.get("score", 0.0),
            "current_grade": scored.get("grade", "D"),
            "affix_slots": {
                "prefix": prefix_cnt, "suffix": suffix_cnt,
                "prefixes": prefix_cnt, "suffixes": suffix_cnt,
                "max_prefix": max_p, "max_suffix": max_s,
                "open_prefix": open_p, "open_suffix": open_s,
            },
            "current_value_ex": round(v0, 1),
            "is_craft_candidate": is_craft_candidate,
            "craft_badge": craft_badge,
            "self_upgrade": self_info,
            "pivot_to_sell_alert": pivot_to_sell_alert,
            "craft_vs_buy_alert": craft_vs_buy_alert,
            "craft_vs_buy": {"recommend_craft": (not bool(craft_vs_buy_alert)), "note": craft_vs_buy_alert},
            "low_risk_tier": low_tier_out,
            "high_risk_tier": high_tier_out,
        }
