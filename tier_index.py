#!/usr/bin/env python3
"""
P2V (PoE2 Vault) 1.0 本地词缀 T 阶与底材百分位索引引擎（零第三方依赖）
- 直接复用 P2F 本地的 1.0 全量 17,323 条词缀库与 1,827 种底材库（随 P2F 在线更新自动同步）
- 同时兼容中文词缀（WeGame / 国服市集）与英文词缀（PoB2 / poe.ninja）
- 为每条词缀计算：
  1) 精确规范词缀族 canonical_family
  2) 该部位真实 T 阶 (T1 ~ T_max) 与总阶数
  3) 阶内 Roll 百分位 (0.0 ~ 1.0)
  4) 官方权重 (weight) 与 稀有度因子
  5) 前缀/后缀归属（精准推算空前后缀，支撑做装胚子潜力打分）
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

P2F_ROOT = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-foundry")

# 1.0 尚未单独拆分词缀表的新武器/护甲类别，回退到同构词缀池（待 P2F 库补齐原生表后自动优先用原生表）
CATEGORY_FALLBACK: dict[str, str] = {
    "双手剑": "双手锤",
    "单手剑": "单手锤",
    "单手斧": "单手锤",
    "双手斧": "双手锤",
    "爪类": "战矛",
    "匕首": "战矛",
    "塔盾": "轻盾",
    "盾牌": "轻盾",
    "头盔": "头盔(str)",
    "护甲": "护甲(str)",
    "胸甲": "护甲(str)",
    "手套": "手套(str)",
    "鞋子": "鞋子(str)",
    "红玉": "戒指",
    "翡翠": "戒指",
    "蓝玉": "戒指",
}

# 将中文/英文词缀文本映射到统一语义族 canonical_family（用于协同打分与双语对齐）
CANONICAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("skill_level_all",    re.compile(r"所有技能等级|level of all skills", re.I)),
    ("skill_level_proj",   re.compile(r"投射物技能等级|level of all projectile skills", re.I)),
    ("skill_level_spell",  re.compile(r"(所有法术|火焰法术|冰霜法术|闪电法术|混沌法术|物理法术)技能等级|level of all .*spell skills", re.I)),
    ("skill_level_melee",  re.compile(r"近战技能等级|level of all melee skills", re.I)),
    ("skill_level_minion", re.compile(r"召唤生物技能等级|召唤物技能等级|level of all minion skills", re.I)),
    ("extra_proj",         re.compile(r"额外发射.*投射物|发射\s*\d+\s*个额外投射物|fires an additional|additional projectile", re.I)),
    ("spirit",             re.compile(r"精魂|to spirit|\bspirit\b", re.I)),
    ("movement_speed",     re.compile(r"移动速度提高|increased movement speed", re.I)),
    ("armour_to_ele",      re.compile(r"护甲.*?元素伤害|of armour also applies to elemental damage", re.I)),
    ("phys_hybrid",        re.compile(r"(物理伤害提高.*命中|increased physical damage.*accuracy)", re.I)),
    ("phys_pct",           re.compile(r"(物理伤害提高|攻击伤害提高|increased physical damage|increased attack damage)", re.I)),
    ("phys_flat",          re.compile(r"(附加.*物理伤害|adds \d+ to \d+ physical damage)", re.I)),
    ("ele_flat_fire",      re.compile(r"(附加.*火焰伤害|火焰伤害提高|adds \d+ to \d+ fire damage|increased fire damage)", re.I)),
    ("ele_flat_cold",      re.compile(r"(附加.*冰霜伤害|冰霜伤害提高|adds \d+ to \d+ cold damage|increased cold damage)", re.I)),
    ("ele_flat_light",     re.compile(r"(附加.*闪电伤害|闪电伤害提高|元素伤害提高|adds \d+ to \d+ lightning damage|increased lightning damage|increased elemental damage)", re.I)),
    ("extra_ele_damage",   re.compile(r"获得等同于.*额外(火焰|冰霜|闪电|混沌|元素)伤害|gain \d+% of damage as extra", re.I)),
    ("spell_damage",       re.compile(r"法术伤害提高|increased spell damage", re.I)),
    ("attack_speed",       re.compile(r"攻击速度提高|increased attack speed", re.I)),
    ("cast_speed",         re.compile(r"施法速度提高|increased cast speed", re.I)),
    ("crit_damage",        re.compile(r"暴击伤害加成|critical damage bonus|critical strike multiplier", re.I)),
    ("crit_chance",        re.compile(r"暴击率提高|critical hit chance|critical strike chance", re.I)),
    ("es_pct",             re.compile(r"(能量护盾提高|最大能量护盾提高|护甲、闪避和能量护盾提高|increased (maximum )?energy shield|increased armour, evasion and energy shield)", re.I)),
    ("es_flat",            re.compile(r"(\+\d+.*能量护盾|to maximum energy shield)", re.I)),
    ("evasion_pct",        re.compile(r"闪避值提高|increased evasion rating", re.I)),
    ("evasion_flat",       re.compile(r"\+\d+.*闪避值|to evasion rating", re.I)),
    ("armour_pct",         re.compile(r"护甲提高|increased armour", re.I)),
    ("armour_flat",        re.compile(r"\+\d+.*护甲|to armour", re.I)),
    ("block_chance",       re.compile(r"格挡几率|block chance", re.I)),
    ("life",               re.compile(r"(生命上限|最大生命|to maximum life|increased maximum life)", re.I)),
    ("mana_regen",         re.compile(r"(魔力回复|魔力再生|mana regeneration)", re.I)),
    ("mana",               re.compile(r"(魔力上限|最大魔力|to maximum mana)", re.I)),
    ("ele_res_all",        re.compile(r"(所有元素抗性|全元素抗性|to all elemental resistances)", re.I)),
    ("chaos_res",          re.compile(r"(混沌抗性|to chaos resistance)", re.I)),
    ("ele_res_single",     re.compile(r"((火焰|冰霜|闪电)抗性|to (fire|cold|lightning) resistance)", re.I)),
    ("attr_all",           re.compile(r"(全属性|所有属性|to all attributes)", re.I)),
    ("attr_single",        re.compile(r"(\+\d+\s*(力量|敏捷|智慧)|to (strength|dexterity|intelligence))", re.I)),
    ("item_rarity",        re.compile(r"(物品稀有度|rarity of items found)", re.I)),
    ("life_recoup",        re.compile(r"(吸纳为生命|recouped as life)", re.I)),
    ("rage_gain",          re.compile(r"(获得.*怒火|gain \d+ rage)", re.I)),
    ("leech",              re.compile(r"(偷取.*生命|偷取.*魔力|leeches .* as (life|mana)|amount of life leeched)", re.I)),
    ("aoe",                re.compile(r"(效果区域|area of effect)", re.I)),
    ("proj_speed",         re.compile(r"(投射物速度|projectile speed)", re.I)),
    ("bow_damage",         re.compile(r"(弓类攻击.*伤害|damage with bow)", re.I)),
    ("minion_damage",      re.compile(r"(召唤生物.*伤害|minion.*damage)", re.I)),
    ("ally_aura",          re.compile(r"(在场.*友军|allies in your presence)", re.I)),
    ("accuracy",           re.compile(r"(命中值|accuracy rating)", re.I)),
    ("life_on_kill",       re.compile(r"(击败.*获得.*生命|击败.*获得.*魔力|recover .* life on kill|life per enemy hit|on kill)", re.I)),
    ("life_regen",         re.compile(r"(生命.*再生|生命回复|regenerate .* life per second)", re.I)),
    ("stun_threshold",     re.compile(r"(晕眩阈值|眩晕门槛|stun threshold)", re.I)),
    ("reduced_req",        re.compile(r"(属性需求降低|reduced attribute requirements)", re.I)),
    ("light_radius",       re.compile(r"(光照范围|照亮范围|light radius)", re.I)),
    ("thorns",             re.compile(r"(荆棘|thorns damage)", re.I)),
]

# 仅按数值估算 T 阶的兜底标准表（用于英文词缀或 1.0 新词缀在本地库无精确文字命中时，依然给出精准 T 阶！）
FAMILY_T1_BENCHMARKS: dict[str, tuple[float, float, str]] = {
    # canonical_family: (T1_typical_val, T_step_ratio, default_affix_type)
    "skill_level_all":    (3.0,  0.66, "前缀"),
    "skill_level_proj":   (4.0,  0.75, "后缀"),
    "skill_level_spell":  (4.0,  0.75, "前缀"),
    "skill_level_melee":  (3.0,  0.66, "后缀"),
    "skill_level_minion": (3.0,  0.66, "前缀"),
    "extra_proj":         (2.0,  0.50, "后缀"),
    "spirit":             (50.0, 0.78, "前缀"),
    "movement_speed":     (35.0, 0.84, "前缀"),
    "phys_pct":           (165.0,0.80, "前缀"),
    "phys_hybrid":        (75.0, 0.80, "前缀"),
    "phys_flat":          (40.0, 0.78, "前缀"),
    "ele_flat_fire":      (95.0, 0.78, "前缀"),
    "ele_flat_cold":      (85.0, 0.78, "前缀"),
    "ele_flat_light":     (105.0,0.78, "前缀"),
    "attack_speed":       (22.0, 0.80, "后缀"),
    "cast_speed":         (24.0, 0.80, "后缀"),
    "crit_chance":        (35.0, 0.78, "后缀"),
    "crit_damage":        (35.0, 0.78, "后缀"),
    "spell_damage":       (110.0,0.80, "前缀"),
    "extra_ele_damage":   (28.0, 0.78, "前缀"),
    "es_flat":            (100.0,0.78, "前缀"),
    "es_pct":             (105.0,0.80, "前缀"),
    "armour_flat":        (220.0,0.78, "前缀"),
    "armour_pct":         (105.0,0.80, "前缀"),
    "armour_to_ele":      (32.0, 0.80, "后缀"),
    "evasion_flat":       (220.0,0.78, "前缀"),
    "evasion_pct":        (105.0,0.80, "前缀"),
    "life":               (150.0,0.82, "前缀"),
    "mana":               (120.0,0.80, "前缀"),
    "mana_regen":         (55.0, 0.78, "后缀"),
    "ele_res_all":        (16.0, 0.80, "后缀"),
    "ele_res_single":     (42.0, 0.82, "后缀"),
    "chaos_res":          (25.0, 0.80, "后缀"),
    "attr_all":           (22.0, 0.78, "后缀"),
    "attr_single":        (32.0, 0.82, "后缀"),
    "item_rarity":        (28.0, 0.80, "前缀"),
    "life_recoup":        (14.0, 0.80, "后缀"),
    "rage_gain":          (2.0,  0.50, "后缀"),
    "leech":              (8.0,  0.75, "后缀"),
    "aoe":                (14.0, 0.80, "后缀"),
    "proj_speed":         (30.0, 0.80, "后缀"),
    "bow_damage":         (40.0, 0.80, "前缀"),
    "block_chance":       (25.0, 0.80, "前缀"),
    "accuracy":           (300.0,0.75, "后缀"),
    "life_on_kill":       (2.0,  0.75, "后缀"),
    "life_regen":         (35.0, 0.78, "后缀"),
    "stun_threshold":     (100.0,0.75, "后缀"),
    "reduced_req":        (30.0, 0.75, "后缀"),
    "light_radius":       (20.0, 0.75, "后缀"),
    "thorns":             (40.0, 0.75, "后缀"),
}

# 戒指/手套/珠宝点伤的 T1 数值远小于双手武器，按部位做合理缩放
SLOT_BENCHMARK_SCALE: dict[str, dict[str, float]] = {
    "ring":  {"phys_flat": 0.38, "ele_flat_fire": 0.30, "ele_flat_cold": 0.30, "ele_flat_light": 0.30, "life": 0.90, "attack_speed": 0.45, "cast_speed": 0.65},
    "gloves":{"phys_flat": 0.40, "ele_flat_fire": 0.32, "ele_flat_cold": 0.32, "ele_flat_light": 0.32, "attack_speed": 0.65, "life": 0.85, "skill_level_melee": 0.67},
    "amulet":{"life": 0.90, "es_pct": 0.55, "skill_level_melee": 1.0, "skill_level_spell": 0.75, "skill_level_proj": 0.75},
    "jewel": {"es_pct": 0.19, "crit_chance": 0.45, "crit_damage": 0.45, "attack_speed": 0.25, "cast_speed": 0.20, "ele_res_all": 0.65, "phys_pct": 0.10, "ele_flat_fire": 0.12, "ele_flat_light": 0.12, "ele_flat_cold": 0.12},
    "boots": {"life": 0.95, "es_flat": 0.60, "es_pct": 0.90},
    "belt":  {"life": 1.00},
}


def extract_numbers(text: str) -> list[float]:
    return [float(m.group(0)) for m in re.finditer(r"\d+(?:\.\d+)?", text or "")]


def extract_primary_value(text: str) -> float:
    nums = extract_numbers(text)
    if not nums:
        return 0.0
    if len(nums) >= 2 and re.search(r"\d+\s*(?:-|—|~|至|to)\s*\d+", text or "", re.I):
        return (nums[0] + nums[1]) / 2.0
    return nums[0]


def classify_canonical_family(mod_text: str) -> str:
    t = (mod_text or "").strip()
    for fam, pat in CANONICAL_PATTERNS:
        if pat.search(t):
            return fam
    return "other"


def _extract_range_midpoint(mod_text: str) -> tuple[float, float, float]:
    """从词缀模板如 '物理伤害提高 (155—169)%' 或 '附加 (26—39) - (44—66)' 提取 (lo, hi, mid)。"""
    # 先抽括号区间 (a—b)
    ranges = re.findall(r"\((\d+(?:\.\d+)?)\s*[—\-~]\s*(\d+(?:\.\d+)?)\)", mod_text or "")
    if ranges:
        los = [float(a) for a, _ in ranges]
        his = [float(b) for _, b in ranges]
        lo = sum(los) / len(los)
        hi = sum(his) / len(his)
        return lo, hi, (lo + hi) / 2.0
    nums = extract_numbers(mod_text)
    if not nums:
        return 0.0, 0.0, 0.0
    if len(nums) >= 2:
        v = (nums[0] + nums[1]) / 2.0
        return v, v, v
    return nums[0], nums[0], nums[0]


class Poe2TierIndex:
    """加载并索引 P2F 1.0 全量词缀 T 阶表、底材百分位表与暗金表。"""

    def __init__(self, p2f_root: Path = P2F_ROOT) -> None:
        self.p2f_root = Path(p2f_root)
        # tiers_by_cat_fam[(category, canonical_family)] -> list of tier dicts sorted T1..Tn
        self.tiers_by_cat_fam: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        # 1.0 多系统做装专用词池：精华(937) / 完美与腐化精华(407) / 深渊渎灵(560)
        self.essence_mods_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.perfect_essence_mods_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.desecrated_mods_by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.cat_avg_weight: dict[str, float] = {}
        self.bases_by_name: dict[str, dict[str, Any]] = {}
        self.base_percentiles: dict[str, float] = {}
        self.uniques_by_name: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        # 1. 加载 17,323 条词缀库
        jsonl_candidates = list(self.p2f_root.rglob("*mods*.jsonl")) or list(self.p2f_root.rglob("*.jsonl"))
        if jsonl_candidates:
            raw_by_cat_fam: dict[tuple[str, str], dict[tuple[int, str], dict[str, Any]]] = defaultdict(dict)
            weight_acc: dict[str, list[float]] = defaultdict(list)
            with jsonl_candidates[0].open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        m = json.loads(line)
                    except Exception:
                        continue
                    sk = str(m.get("source_key") or "")
                    cat = str(m.get("category") or "")
                    txt = str(m.get("text") or "")
                    if not cat or not txt:
                        continue
                    cfam = classify_canonical_family(txt)
                    lo, hi, mid = _extract_range_midpoint(txt)
                    lvl = int(m.get("level") or 0)
                    atype = str(m.get("affix_type") or "")
                    m_tags = [str(t) for t in (m.get("tags") or []) if t]

                    if sk == "essence":
                        self.essence_mods_by_cat[cat].append({
                            "name": str(m.get("name") or ""),
                            "affix_type": atype,
                            "level": lvl,
                            "text": txt,
                            "lo": lo, "hi": hi, "mid": mid,
                            "family": cfam,
                            "tags": m_tags,
                            "mod_family": m.get("mod_family") or [],
                        })
                        continue
                    if sk == "perfect_essence":
                        self.perfect_essence_mods_by_cat[cat].append({
                            "name": str(m.get("name") or ""),
                            "affix_type": atype,
                            "level": lvl,
                            "text": txt,
                            "lo": lo, "hi": hi, "mid": mid,
                            "family": cfam,
                            "tags": m_tags,
                            "mod_family": m.get("mod_family") or [],
                        })
                        continue
                    if sk == "desecrated":
                        lich = ""
                        for lt in ("amanamu", "ulaman", "kurgal"):
                            if lt in [t.lower() for t in m_tags]:
                                lich = lt
                                break
                        self.desecrated_mods_by_cat[cat].append({
                            "name": str(m.get("name") or ""),
                            "affix_type": atype,
                            "level": lvl,
                            "text": txt,
                            "lo": lo, "hi": hi, "mid": mid,
                            "family": cfam,
                            "tags": m_tags,
                            "lich": lich,
                            "weight": max(1.0, float(m.get("weight") or 100.0)),
                            "mod_family": m.get("mod_family") or [],
                        })
                        continue

                    if sk != "normal":
                        continue
                    if cfam == "other":
                        continue
                    wt = float(m.get("weight") or 1000.0)
                    if wt > 0:
                        weight_acc[cat].append(wt)
                    dedup_key = (lvl, txt)
                    if dedup_key not in raw_by_cat_fam[(cat, cfam)]:
                        raw_by_cat_fam[(cat, cfam)][dedup_key] = {
                            "level": lvl,
                            "weight": wt,
                            "affix_type": atype,
                            "text": txt,
                            "lo": lo,
                            "hi": hi,
                            "mid": mid,
                            "tags": m_tags,
                            "mod_family": m.get("mod_family") or [],
                        }
            for cat, wts in weight_acc.items():
                self.cat_avg_weight[cat] = sum(wts) / max(1, len(wts))

            for (cat, cfam), dedup_map in raw_by_cat_fam.items():
                rows = sorted(dedup_map.values(), key=lambda r: (r["mid"], r["level"]), reverse=True)
                for idx, r in enumerate(rows, 1):
                    r["tier"] = idx
                    r["max_tier"] = len(rows)
                self.tiers_by_cat_fam[(cat, cfam)] = rows

        # 2. 加载 1,827 种底材 (poe2_bases.jsonl + cn_overlay.json) 并按类别计算底材强度百分位 p_base in [0, 1]
        bases_path = self.p2f_root / "output" / "bases" / "poe2_bases.jsonl"
        if bases_path.exists():
            try:
                cn_overlay: dict[str, Any] = {}
                ov_path = self.p2f_root / "output" / "bases" / "cn_overlay.json"
                if ov_path.exists():
                    try:
                        cn_overlay = json.loads(ov_path.read_text(encoding="utf-8"))
                    except Exception:
                        cn_overlay = {}
                by_cat: dict[str, list[tuple[float, str]]] = defaultdict(list)
                with bases_path.open("r", encoding="utf-8") as bf:
                    for line in bf:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            b = json.loads(line)
                        except Exception:
                            continue
                        nm = str(b.get("name") or "").strip()
                        en = str(b.get("name_en") or "").strip()
                        slug = str(b.get("slug") or "").strip()
                        if not nm:
                            continue
                        self.bases_by_name[nm] = b
                        if en:
                            self.bases_by_name[en.lower()] = b
                        ov = cn_overlay.get(slug) if isinstance(cn_overlay, dict) else None
                        if isinstance(ov, dict) and ov.get("name"):
                            self.bases_by_name[str(ov["name"]).strip()] = b
                        cat = str(b.get("category") or b.get("item_class") or "other")
                        met = b.get("_metrics") or {}
                        power = max(
                            float(met.get("phys_dps") or 0),
                            float(met.get("armour") or 0),
                            float(met.get("evasion") or 0),
                            float(met.get("es") or 0) * 2.2,
                            float(b.get("req_level") or 0) * 1.5,
                        )
                        by_cat[cat].append((power, nm))
                for cat, pairs in by_cat.items():
                    pairs.sort(key=lambda x: x[0])
                    n = len(pairs)
                    for idx, (_, nm) in enumerate(pairs):
                        self.base_percentiles[nm] = round((idx + 1) / max(1, n), 3)
            except Exception:
                pass

        # 3. 加载 456 件 1.0 暗金 (poe2_uniques.jsonl)
        uniq_path = self.p2f_root / "output" / "uniques" / "poe2_uniques.jsonl"
        if uniq_path.exists():
            try:
                with uniq_path.open("r", encoding="utf-8") as uf:
                    for line in uf:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            u = json.loads(line)
                        except Exception:
                            continue
                        cn = str(u.get("name") or "").strip()
                        en = str(u.get("english_name") or "").strip()
                        if cn:
                            self.uniques_by_name[cn] = u
                        if en:
                            self.uniques_by_name[en.lower()] = u
            except Exception:
                pass

    def lookup_base(self, base_name: str) -> tuple[dict[str, Any] | None, float]:
        if not base_name:
            return None, 0.55
        b = self.bases_by_name.get(base_name) or self.bases_by_name.get(base_name.lower())
        if not b:
            return None, 0.55
        pct = self.base_percentiles.get(b.get("name", ""), 0.55)
        return b, pct

    def resolve_category_for_base(self, base_name: str, slot_hint: str = "") -> tuple[str, str]:
        """返回 (p2f_mod_category, slot_group)。"""
        b, _ = self.lookup_base(base_name)
        cat = str((b or {}).get("category") or "")
        hint = (slot_hint or "").lower()
        bn = (base_name or "").lower()

        # 若底材自带精确护甲子类别（如 鞋子(int) / 护甲(str)），优先映射
        if cat:
            if any(k in cat for k in ("弓", "弩", "剑", "斧", "锤", "矛", "爪", "匕", "节杖")):
                return CATEGORY_FALLBACK.get(cat, cat), "weapon_attack"
            if any(k in cat for k in ("法杖", "长杖", "权杖", "法器")):
                return cat, "weapon_caster"
            if "箭袋" in cat:
                return cat, "quiver"
            if "鞋子" in cat:
                return cat, "boots"
            if "项链" in cat or "护身符" in cat:
                return "项链", "amulet"
            if "戒指" in cat:
                return "戒指", "ring"
            if "腰带" in cat:
                return "腰带", "belt"
            if any(k in cat for k in ("红玉", "翡翠", "蓝玉", "钻石", "珠宝")):
                return "戒指", "jewel"
            if any(k in cat for k in ("头盔", "护甲", "胸甲", "手套", "盾")):
                return CATEGORY_FALLBACK.get(cat, cat), "armour"

        # 回退按英文/中文槽位提示判断
        if any(k in hint or k in bn for k in ("boot", "greave", "slipper", "鞋", "靴")):
            return "鞋子(str)", "boots"
        if any(k in hint or k in bn for k in ("glove", "mitt", "gauntlet", "手")):
            return "手套(str)", "armour"
        if any(k in hint or k in bn for k in ("helm", "crown", "hood", "头", "盔")):
            return "头盔(str)", "armour"
        if any(k in hint or k in bn for k in ("body", "cuirass", "plate", "robe", "armour", "胸", "铠", "衣", "shield", "盾")):
            return "护甲(str)", "armour"
        if any(k in hint or k in bn for k in ("amulet", "项链", "护身符")):
            return "项链", "amulet"
        if any(k in hint or k in bn for k in ("ring", "戒指", "指环")):
            return "戒指", "ring"
        if any(k in hint or k in bn for k in ("belt", "腰带", "饰带")):
            return "腰带", "belt"
        if any(k in hint or k in bn for k in ("quiver", "箭袋")):
            return "箭袋", "quiver"
        if any(k in hint or k in bn for k in ("jewel", "ruby", "sapphire", "emerald", "diamond", "红玉", "蓝玉", "翡翠", "珠宝")):
            return "戒指", "jewel"
        if any(k in hint or k in bn for k in ("wand", "staff", "sceptre", "focus", "法杖", "长杖", "权杖", "法器")):
            return "法杖", "weapon_caster"
        if any(k in hint or k in bn for k in ("weapon", "sword", "blade", "bow", "crossbow", "mace", "spear", "axe", "剑", "弓", "矛", "锤", "弩")):
            return "双手锤", "weapon_attack"
        return "护甲(str)", "armour"

    def evaluate_mod_tier(
        self,
        mod_text: str,
        mod_category: str,
        slot_group: str,
    ) -> dict[str, Any]:
        """计算单条词缀的精确 T 阶、阶内 Roll 百分位、权重与前后缀归属。"""
        cfam = classify_canonical_family(mod_text)
        val = extract_primary_value(mod_text)
        if cfam == "other":
            return {
                "text": mod_text,
                "family": "other",
                "value": val,
                "tier": 6,
                "max_tier": 6,
                "roll_pct": 0.5,
                "weight": 1000.0,
                "avg_weight": 1000.0,
                "affix_type": "",
                "source": "unmapped",
            }

        cat_lookup = CATEGORY_FALLBACK.get(mod_category, mod_category)
        tiers = self.tiers_by_cat_fam.get((cat_lookup, cfam)) or self.tiers_by_cat_fam.get((mod_category, cfam))
        avg_w = self.cat_avg_weight.get(cat_lookup, 900.0)

        if tiers and val > 0 and slot_group != "jewel":
            # 在该部位的真实官方 T 阶表里定位最匹配的阶数
            best = tiers[-1]
            for row in tiers:
                if val >= row["lo"] - 1e-6:
                    best = row
                    break
            span = max(1e-6, best["hi"] - best["lo"])
            roll_pct = 1.0 if best["hi"] <= best["lo"] else max(0.0, min(1.0, (val - best["lo"]) / span))
            return {
                "text": mod_text,
                "family": cfam,
                "value": round(val, 2),
                "tier": best["tier"],
                "max_tier": best["max_tier"],
                "roll_pct": round(roll_pct, 3),
                "weight": best["weight"],
                "avg_weight": round(avg_w, 1),
                "affix_type": best["affix_type"],
                "tags": best.get("tags") or [],
                "source": f"p2f_db:{cat_lookup}",
            }

        # 回退基准衰减表（用于珠宝、英语词缀或 1.0 新增词缀族）
        t1_val, step_ratio, def_atype = FAMILY_T1_BENCHMARKS.get(cfam, (50.0, 0.78, ""))
        slot_scale = (SLOT_BENCHMARK_SCALE.get(slot_group) or {}).get(cfam, 1.0)
        eff_t1 = max(1.0, t1_val * slot_scale)
        if val <= 0:
            est_tier, roll_pct = 2, 0.5
        elif val >= eff_t1 * 0.90:
            est_tier = 1
            roll_pct = min(1.0, max(0.0, (val - eff_t1 * 0.88) / max(1e-6, eff_t1 * 0.15)))
        else:
            ratio = max(0.05, val / eff_t1)
            est_tier = max(1, min(8, int(round(1 + math.log(ratio) / math.log(step_ratio)))))
            expected_hi = eff_t1 * (step_ratio ** (est_tier - 1))
            expected_lo = expected_hi * step_ratio
            roll_pct = max(0.0, min(1.0, (val - expected_lo) / max(1e-6, expected_hi - expected_lo)))

        return {
            "text": mod_text,
            "family": cfam,
            "value": round(val, 2),
            "tier": est_tier,
            "max_tier": 8,
            "roll_pct": round(roll_pct, 3),
            "weight": 500.0 if cfam in ("skill_level_all", "skill_level_melee", "skill_level_spell", "skill_level_proj", "spirit", "extra_proj", "chaos_res") else 900.0,
            "avg_weight": round(avg_w, 1),
            "affix_type": def_atype,
            "source": "benchmark",
        }
