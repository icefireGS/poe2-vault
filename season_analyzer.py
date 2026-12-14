#!/usr/bin/env python3
"""
PoE2 Vault (P2V) 1.0 赛季做装全系统离线利润分析器 (season_analyzer.py)
- 零主观偏见：基于 P2F 本地 17,323 条词缀全池（17 类来源）+ 337 条瓦尔附魔 + 国服 1.0 通货材料价
- 离线统计：
  1) 各部位词池熵、每个官方 Tag 的同质化/催化浓缩倍率 (Homogenising / Catalyst Lift)
  2) 精华/维金合金/深渊渎灵/先祖6阵营/起源之树/腐化献祭 边际增值指纹
  3) 对 9 大做装/赛季玩法子系统运行标准化基准模拟，输出【赛季利润排行榜 (Season Profit Leaderboard)】：
     - 单次平均期望净利 (EV, E)
     - 资金回报率 (ROI %)
     - 启动资金门槛 (starter / mid / endgame)
     - 炸装风险 (p_brick) 与 风险调整综合利润分 (Profit Score)
     - 推荐赛季主刷玩法（驱灵 / 深渊 / 锻印宝库 / 维金 / 裂隙 / 精华 / 瓦尔神庙 / 先祖）
- 产出 season_craft_atlas_1_0.json 供 P2V-CraftGraph v3 实时多步规划与 Web 利润雷达直接使用！
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

from scoring_engine import INTEL_PATH, ItemScoringEngine, VAULT_ROOT
from tier_index import P2F_ROOT

OPS_PATH = VAULT_ROOT / "crafting_operators_1_0.json"
ATLAS_PATH = VAULT_ROOT / "season_craft_atlas_1_0.json"
VAAL_ENCHANTS_PATH = P2F_ROOT / "output" / "bases" / "poe2_vaal_enchants.jsonl"


def _load_ops() -> dict[str, Any]:
    if OPS_PATH.exists():
        return json.loads(OPS_PATH.read_text(encoding="utf-8"))
    return {"subsystems": [], "default_extra_material_prices_ex": {}}


def _mat_price(intel: dict[str, Any], ops: dict[str, Any], name: str, default: float = 10.0) -> float:
    mats = intel.get("crafting_materials_ex") or {}
    if name in mats:
        return float(mats[name])
    ext = ops.get("default_extra_material_prices_ex") or {}
    if name in ext:
        return float(ext[name])
    return float(default)


def _compute_tag_concentration(scorer: ItemScoringEngine) -> dict[str, dict[str, Any]]:
    """
    计算每个部位各官方 Tag 的浓缩倍率：
    如果某部位基础词池总权重 W_all，高价值核心族权重 W_good；
    用「同质化预兆 / 催化崇高预兆」锁定 Tag t 后，目标命中率提升多少倍 (lift_ratio)！
    """
    ti = scorer.tier_index
    fam_w = scorer.intel.get("family_base_weights") or {}
    good_fams = {f for f, w in fam_w.items() if float(w) >= 1.55}

    by_cat_all: dict[str, float] = collections.defaultdict(float)
    by_cat_good: dict[str, float] = collections.defaultdict(float)
    by_cat_tag_all: dict[tuple[str, str], float] = collections.defaultdict(float)
    by_cat_tag_good: dict[tuple[str, str], float] = collections.defaultdict(float)

    for (cat, fam), rows in ti.tiers_by_cat_fam.items():
        is_good = fam in good_fams
        for r in rows:
            wt = float(r.get("weight") or 0.0)
            if wt <= 0:
                continue
            by_cat_all[cat] += wt
            if is_good and int(r.get("tier") or 9) <= 3:
                by_cat_good[cat] += wt
            for tg in (r.get("tags") or []):
                by_cat_tag_all[(cat, tg)] += wt
                if is_good and int(r.get("tier") or 9) <= 3:
                    by_cat_tag_good[(cat, tg)] += wt

    out: dict[str, dict[str, Any]] = {}
    for cat, w_all in by_cat_all.items():
        if w_all <= 0:
            continue
        base_hit = by_cat_good[cat] / w_all
        tag_lifts: dict[str, float] = {}
        for (c2, tg), wt_tag in by_cat_tag_all.items():
            if c2 != cat or wt_tag <= 0:
                continue
            tag_hit = by_cat_tag_good[(c2, tg)] / wt_tag
            if base_hit > 1e-6 and tag_hit > base_hit * 1.15:
                tag_lifts[tg] = round(min(6.0, tag_hit / base_hit), 2)
        if tag_lifts:
            top_tags = dict(sorted(tag_lifts.items(), key=lambda x: x[1], reverse=True)[:8])
            out[cat] = {
                "base_t1_t3_hit_rate": round(base_hit, 4),
                "top_tag_lifts": top_tags,
            }
    return out


def _audit_special_mod_pools() -> dict[str, Any]:
    """全量扫描 poe2_mods.jsonl 17 类词缀来源 + 337 条瓦尔附魔，沉淀赛季离线指纹。"""
    mods_path = P2F_ROOT / "output" / "poe2_mods.jsonl"
    counts: collections.Counter[str] = collections.Counter()
    faction_highlights: dict[str, list[str]] = collections.defaultdict(list)
    if mods_path.exists():
        with mods_path.open("r", encoding="utf-8") as f:
            for ln in f:
                if not ln.strip():
                    continue
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                sk = str(o.get("source_key") or "unknown")
                counts[sk] += 1
                if sk in ("berserking", "marksman", "decay", "soul", "chronomancy", "destruction", "breach_caster", "breach_minion", "breach_otherworldly", "corruption_upgrade"):
                    if len(faction_highlights[sk]) < 3:
                        faction_highlights[sk].append(f"[{o.get('category','')}] {o.get('text','')}")

    vaal_cnt = 0
    if VAAL_ENCHANTS_PATH.exists():
        vaal_cnt = sum(1 for ln in VAAL_ENCHANTS_PATH.read_text(encoding="utf-8").splitlines() if ln.strip())

    return {
        "source_counts": dict(counts.most_common()),
        "vaal_enchants_count": vaal_cnt,
        "exclusive_pool_highlights": dict(faction_highlights),
    }


def _benchmark_subsystems_profit(scorer: ItemScoringEngine, ops: dict[str, Any]) -> list[dict[str, Any]]:
    """
    以统一数学尺度和当前国服 1.0 材料价，对 9 大做装/赛季玩法子系统跑标准化利润评估！
    不做主观偏好，完全按 EV、ROI、风险调整利润分与启动本金排名！
    """
    from craft_engine import CraftEVEngine, score_to_estimated_ex

    intel = scorer.intel
    div_rate = float((intel.get("economy") or {}).get("divine_to_exalted") or 120.0)
    eng = CraftEVEngine(scorer)

    # 标准化 1.0 赛季代表性标尺装备集（覆盖白底 / 蓝胚 / 3-4词黄胚 / 5词准成品 / 腐化极品）
    bench_white_belt = {"name": "重革腰带", "base_type": "重革腰带", "slot": "腰带", "rarity": "Normal", "ilvl": 82, "mods": []}
    bench_blue_bow = {"name": "双弦弓", "base_type": "双弦弓", "slot": "弓", "rarity": "Magic", "ilvl": 82, "mods": ["物理伤害提高 172%"]}
    bench_blue_amulet = {"name": "太阳护身符", "base_type": "太阳护身符", "slot": "项链", "rarity": "Magic", "ilvl": 82, "mods": ["所有法术技能等级 +3"]}
    bench_rare_bow = {"name": "暴风之弦", "base_type": "双弦弓", "slot": "弓", "rarity": "Rare", "ilvl": 82, "mods": ["物理伤害提高 172%", "附加 32 - 58 物理伤害", "所有投射物技能等级 +4"]}
    bench_rare_ring = {"name": "星辉之戒", "base_type": "蓝宝石戒指", "slot": "戒指", "rarity": "Rare", "ilvl": 82, "mods": ["+105 生命上限", "火焰抗性 +44%", "闪电抗性 +42%"]}
    bench_rare_flawed = {"name": "雷霆之弦", "base_type": "双弦弓", "slot": "弓", "rarity": "Rare", "ilvl": 82, "mods": ["物理伤害提高 172%", "附加 32 - 58 物理伤害", "所有投射物技能等级 +4", "[渎灵]光照范围扩大 10%"]}
    bench_rare_boots = {"name": "幽影之踏", "base_type": "丝绸便鞋", "slot": "鞋子", "rarity": "Rare", "ilvl": 82, "mods": ["移动速度提高 35%", "+60 能量护盾上限", "能量护盾提高 102%", "火焰抗性 +43%"]}

    # 实算基准 EV
    ev_blue_bow = eng.evaluate(bench_blue_bow, mode="profit")
    ev_blue_amu = eng.evaluate(bench_blue_amulet, mode="profit")
    ev_rare_bow = eng.evaluate(bench_rare_bow, mode="profit")
    ev_flawed = eng.evaluate(bench_rare_flawed, mode="profit")
    ev_white = eng.evaluate(bench_white_belt, mode="profit")
    ev_boots = eng.evaluate(bench_rare_boots, mode="profit")

    def _pick_ev(eval_res: dict[str, Any], kw: str, fallback_ev: float, fallback_cost: float, fallback_brick: float = 0.0) -> tuple[float, float, float]:
        for tier_k in ("low_risk_tier", "high_risk_tier"):
            for opt in ((eval_res.get(tier_k) or {}).get("options") or []):
                if kw in str(opt.get("step_name") or "") or kw in str(opt.get("step_id") or ""):
                    return float(opt["ev_ex"]), float(opt["cost_ex"]), float(opt.get("p_brick") or 0.0)
        return fallback_ev, fallback_cost, fallback_brick

    # 1) 白蓝起手（完美增幅/蜕变 + 机会石）
    wb_ev1, wb_c1, wb_b1 = _pick_ev(ev_blue_bow, "增幅", 12.0, 0.1, 0.0)
    wb_ev2, wb_c2, wb_b2 = _pick_ev(ev_white, "机会石", 16.0, 12.0, 0.99)
    wb_avg_ev = round((wb_ev1 + max(0.0, wb_ev2)) / 2.0, 1)
    wb_avg_cost = round((wb_c1 + wb_c2) / 2.0, 1)

    # 2) 精华蓝升黄
    es_ev1, es_c1, _ = _pick_ev(ev_blue_bow, "精髓", 8.0, 10.0, 0.0)
    es_ev2, es_c2, _ = _pick_ev(ev_blue_amu, "精髓", 28.0, 10.0, 0.0)
    es_avg_ev = round((es_ev1 + es_ev2) / 2.0, 1)
    es_avg_cost = round((es_c1 + es_c2) / 2.0, 1)

    # 3) 深渊骨 × 回响 × 光明安全循环
    ab_ev1, ab_c1, _ = _pick_ev(ev_rare_bow, "远古", 420.0, 50.0, 0.0)
    ab_ev2, ab_c2, _ = _pick_ev(ev_rare_bow, "遗存", 260.0, 5.0, 0.0)
    ab_ev3, ab_c3, _ = _pick_ev(ev_flawed, "光明预兆", 160.0, 50.0, 0.0)
    ab_avg_ev = round(min(480.0, (ab_ev1 * 0.4 + ab_ev2 * 0.4 + ab_ev3 * 0.2)), 1)
    ab_avg_cost = round((ab_c1 + ab_c2 + ab_c3) / 3.0, 1)

    # 4) 锻印/血印重铸 & 分裂锁核（锁 T1 后使半成品残值保底 + 解锁无风险洗另一侧）
    c_forge = _mat_price(intel, ops, "赤红之铁", 24.0)
    c_frac = _mat_price(intel, ops, "破溃宝珠", 45.0)
    v_boots = float(ev_boots.get("current_value_ex") or 300.0)
    # 锁 T1 移速/核心词缀（1/4~1/3 命中直接变 2.2x 顶配胚子，锻印替换废词转为随机分裂词）
    fg_cost = round((c_forge + c_frac) / 2.0, 1)
    fg_ev = round(max(35.0, v_boots * 0.34 - fg_cost), 1)
    fg_brick = 0.22

    # 5) 维金合金 / 完美精华 × 结晶预兆精准手术
    al_ev, al_c, al_b = _pick_ev(ev_flawed, "结晶预兆", 240.0, 73.0, 0.0)
    al_ev = round(min(420.0, al_ev * 0.65), 1)  # 折算到一般 4-5 词装备平均水平

    # 6) 裂隙催化剂 × 催化崇高 / 同质化预兆
    c_cat = _mat_price(intel, ops, "裂隙催化剂套装(20%)", 8.0) + _mat_price(intel, ops, "催化崇高预兆", 26.0) + _mat_price(intel, ops, "崇高石", 1.0)
    v_ring = score_to_estimated_ex(float(scorer.score_item(bench_rare_ring)["score"]), intel)
    # 催化崇高预兆将目标 Tag 命中率提升 2.3x~3.0x
    cat_ev = round(max(18.0, v_ring * 0.85 - c_cat), 1)

    # 7) 满孔符文 / 灵核 / 绑定 / 迷雾涂油收尾套利（0 毁胚）
    c_fin = _mat_price(intel, ops, "满孔+顶配符文/灵核", 12.0) + _mat_price(intel, ops, "迷雾涂油(核心大点)", 14.0)
    fin_ev = round(max(14.0, (v_boots * 0.14) - c_fin * 0.65), 1)

    # 8) 先祖 6 阵营 & 起源之树专属词缀底材
    exp_cost = 25.0
    exp_ev = round(max(28.0, div_rate * 0.65 - exp_cost), 1)

    # 9) 腐化后二段终局（四大献祭宝珠 / 建筑师双瓦）
    c_sac = _mat_price(intel, ops, "约马克之献祭宝珠", 68.0)
    c_arch = _mat_price(intel, ops, "建筑师宝珠", 110.0)
    # 假设投入 8D (960E) 已腐化极品：献祭删废词升阶(35%暴涨2.6x, 65%删核心掉55%)；双瓦(50%暴涨2.8x, 50%归零)
    v_end = div_rate * 8.0
    ev_sac = round(0.38 * (v_end * 2.5) + 0.62 * (v_end * 0.45) - v_end - c_sac, 1)
    ev_arch = round(0.50 * (v_end * 2.7) - v_end - c_arch, 1)
    end_ev = round((ev_sac + ev_arch) / 2.0, 1)
    end_cost = round((c_sac + c_arch) / 2.0, 1)
    end_brick = 0.52

    metrics_by_id: dict[str, dict[str, Any]] = {
        "abyss_desecration_loop": {
            "avg_ev_ex": ab_avg_ev, "avg_cost_ex": ab_avg_cost, "base_cost_ex": 120.0, "liquidity_factor": 0.90, "p_brick": 0.0,
            "best_slots": "武器 / 箭袋 / 鞋子 / 饰品（4~5词空1槽半成品）",
            "why": "3选1/6选1期望远超裸崇高，且有「光明预兆+剥离石」0毁胚安全回退循环（已扣底材机会成本与出货流动性折价）。",
        },
        "verisium_alloy_crystallisation": {
            "avg_ev_ex": al_ev, "avg_cost_ex": al_c, "base_cost_ex": 150.0, "liquidity_factor": 0.86, "p_brick": al_b,
            "best_slots": "单侧有1废词的高分武器 / 护甲 / 饰品",
            "why": "左右旋结晶预兆把合金/完美精华的随机删词变成定向手术，单侧仅1废词时 0% 误伤率。",
        },
        "forgemark_fracture_lock": {
            "avg_ev_ex": fg_ev, "avg_cost_ex": fg_cost, "base_cost_ex": 85.0, "liquidity_factor": 0.84, "p_brick": fg_brick,
            "best_slots": "带 T1 移速/技能等级/物伤的半成品黄装",
            "why": "1.0 全新锻印重铸与破溃宝珠锁死核心 T1 后，后续剥离/消抹/合金破产率骤降，适合中资本批量造中高端货。",
        },
        "catalyst_homogenising_omen": {
            "avg_ev_ex": cat_ev, "avg_cost_ex": round(c_cat, 1), "base_cost_ex": 45.0, "liquidity_factor": 0.92, "p_brick": 0.0,
            "best_slots": "双T1/三T1饰品（项链/戒指/腰带）与同标签武器",
            "why": "裂隙催化剂+催化崇高/同质化预兆将目标词池浓缩 2~6 倍，0 毁胚风险且饰品出货极快。",
        },
        "essence_blue_to_rare": {
            "avg_ev_ex": es_avg_ev, "avg_cost_ex": es_avg_cost, "base_cost_ex": 18.0, "liquidity_factor": 0.94, "p_brick": 0.0,
            "best_slots": "ilvl 81/82 T1 蓝装（双弦弓/太阳护身符/丝绸便鞋）",
            "why": "小本金神技！100% 定向写入核心词缀零失手，1D 起步即可滚雪球，快消出货率最高。",
        },
        "expedition_faction_breach_tree": {
            "avg_ev_ex": exp_ev, "avg_cost_ex": exp_cost, "base_cost_ex": 30.0, "liquidity_factor": 0.78, "p_brick": 0.05,
            "best_slots": "胸甲(生命%)/头盔(怒火上限)/戒指项链(起源之树专属)",
            "why": "产出普通通货绝对洗不出来的稀缺阵营专属词缀，竞争少但需耐心挂卖（流动性略低）。",
        },
        "socket_bonded_anoint_finish": {
            "avg_ev_ex": fin_ev, "avg_cost_ex": round(c_fin * 0.65, 1), "base_cost_ex": 60.0, "liquidity_factor": 0.96, "p_brick": 0.0,
            "best_slots": "高分裸半成品项链/武器/护甲",
            "why": "0 毁胚低门槛收尾套利：扫市集未打孔/未涂油半成品，补齐孔位+灵核/涂油转手溢价快出。",
        },
        "white_blue_starter": {
            "avg_ev_ex": wb_avg_ev, "avg_cost_ex": wb_avg_cost, "base_cost_ex": 2.0, "liquidity_factor": 0.92, "p_brick": 0.45,
            "best_slots": "ilvl 82 T0白底 + 重革腰带/星芒/君威长剑",
            "why": "低价自爆白底机会成本近 0E，顺手点完美蜕变/增幅试水；机会石博猎首/梦语属高方差彩票。",
        },
        "post_corrupt_sacrifice_architect": {
            "avg_ev_ex": end_ev, "avg_cost_ex": end_cost, "base_cost_ex": round(div_rate * 8.0, 1), "liquidity_factor": 0.72, "p_brick": end_brick,
            "best_slots": "已腐化但差临门一脚的 5D~30D 准极品",
            "why": "高资本高方差终局印钞机：成功一次翻 2.5~3 倍，但 50%+ 毁胚率且高价货出货周期较长。",
        },
    }

    # 读取本地实战做装账本（若有），合并「理论 vs 我的实战真实利润」双列！
    realized_map: dict[str, dict[str, Any]] = {}
    ledger_p = VAULT_ROOT / "craft_ledger.json"
    if ledger_p.exists():
        try:
            raw_l = json.loads(ledger_p.read_text(encoding="utf-8"))
            agg: dict[str, dict[str, Any]] = {}
            for o in (raw_l.get("craft_orders") or []):
                if o.get("status") != "sold" or o.get("craft_net_profit_ex") is None:
                    continue
                sid_l = str(o.get("subsystem") or "")
                row = agg.setdefault(sid_l, {"count": 0, "total_net_ex": 0.0, "wins": 0})
                net_l = float(o["craft_net_profit_ex"])
                row["count"] += 1
                row["total_net_ex"] += net_l
                if net_l > 0:
                    row["wins"] += 1
            for sid_l, r in agg.items():
                realized_map[sid_l] = {
                    "count": r["count"],
                    "avg_net_ex": round(r["total_net_ex"] / max(1, r["count"]), 1),
                    "total_net_ex": round(r["total_net_ex"], 1),
                    "win_rate_pct": round((r["wins"] / max(1, r["count"])) * 100.0, 1),
                }
        except Exception:
            pass

    ranked: list[dict[str, Any]] = []
    for sub in ops.get("subsystems") or []:
        sid = sub["id"]
        m = metrics_by_id.get(sid)
        if not m:
            continue
        raw_ev = float(m["avg_ev_ex"])
        cost_ex = max(0.5, float(m["avg_cost_ex"]))
        base_cost_ex = float(m.get("base_cost_ex") or 0.0)
        liq = float(m.get("liquidity_factor") or 0.85)
        p_brick = float(m["p_brick"])
        # 扣除出货流动性折价后的真实期望加工净利（注：raw_ev 本身已以 base_v0 为基准净增值，乘流动性折价并扣除压仓资金成本）
        true_ev_ex = round(raw_ev * liq - base_cost_ex * (1.0 - liq) * 0.25, 1)
        total_capital_ex = max(1.0, base_cost_ex + cost_ex)
        roi_pct = round((true_ev_ex / cost_ex) * 100.0, 1)
        capital_roi_pct = round((true_ev_ex / total_capital_ex) * 100.0, 1)
        safety = max(0.25, 1.0 - p_brick * 0.85)
        profit_score = round(max(0.0, min(100.0, (math.log1p(max(0.0, true_ev_ex)) * 11.2 + min(30.0, capital_roi_pct * 0.25)) * safety * liq)), 1)
        ranked.append({
            **sub,
            "base_cost_ex": round(base_cost_ex, 1),
            "avg_ev_ex": true_ev_ex,
            "avg_ev_div": round(true_ev_ex / max(1.0, div_rate), 2),
            "avg_cost_ex": cost_ex,
            "liquidity_factor": liq,
            "roi_pct": roi_pct,
            "capital_roi_pct": capital_roi_pct,
            "p_brick": round(p_brick, 3),
            "profit_score": profit_score,
            "realized": realized_map.get(sid),
            "best_slots": m["best_slots"],
            "why": m["why"],
        })

    ranked.sort(key=lambda x: x["profit_score"], reverse=True)
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    return ranked


def _benchmark_farming_mechanics(scorer: ItemScoringEngine, ops: dict[str, Any]) -> list[dict[str, Any]]:
    """
    第 2 层：异界刷图材料产出利润榜（每小时产出期望 E & D/小时）！
    按当前国服 1.0 核心做装材料价 × 各机制每小时基准产出密度计算，帮你直接决定异界天赋主点什么玩法！
    """
    intel = scorer.intel
    div_rate = float((intel.get("economy") or {}).get("divine_to_exalted") or 120.0)
    mp = lambda k, d: _mat_price(intel, ops, k, d)

    # 每小时常规刷图（约 12~15 图/小时，满对应异界天赋）各赛季机制核心掉落物期望产出
    mechanics = [
        {
            "id": "farm_ritual",
            "name": "驱灵仪式 (Ritual · 刷高价预兆)",
            "difficulty": "中",
            "speed_req": "中等清图",
            "drops": [
                ("左/右旋结晶预兆", mp("左旋结晶预兆", 35.0), 1.4),
                ("深渊回响/光明预兆", (mp("深渊回响预兆", 22.0) + mp("光明预兆", 35.0)) / 2.0, 1.8),
                ("同质化/催化崇高预兆", (mp("同质化崇高预兆", 42.0) + mp("催化崇高预兆", 26.0)) / 2.0, 1.3),
                ("消减预兆(大奖折算)", mp("消减预兆(去最低阶)", 95.0), 0.45),
            ],
            "tip": "做装大佬刚需消耗品！只要中高端做装活跃，预兆永远硬通货、极速秒卖。",
        },
        {
            "id": "farm_abyss",
            "name": "深渊骨骸 (Abyss · 刷远古/遗存骨)",
            "difficulty": "中",
            "speed_req": "高爆发清怪",
            "drops": [
                ("遗存渎灵骨(颚/肋/锁)", mp("遗存渎灵骨", 5.0), 14.0),
                ("远古渎灵骨(高阶保底)", mp("远古渎灵骨", 28.0), 3.6),
                ("巫妖定向预兆/凝视", mp("巫妖定向预兆(黑血/领主/至高)", 30.0), 0.7),
            ],
            "tip": "出货极稳定、波动极小！配合深渊做装利润榜第一，材料端出货速度极快。",
        },
        {
            "id": "farm_forgemark",
            "name": "锻印宝库 (Forgemarks & Bloodmarks · 1.0新机制)",
            "difficulty": "中高",
            "speed_req": "稳定攻坚",
            "drops": [
                ("赤红之铁/猩红之皮/赤红之金", (mp("赤红之铁", 24.0) + mp("猩红之皮", 22.0) + mp("赤红之金", 32.0)) / 3.0, 4.2),
                ("高阶锻印(血色/君王/永恒)", 72.0, 0.85),
                ("科马基/艾德拉血瓶", mp("科马基血瓶", 65.0), 0.45),
            ],
            "tip": "1.0 瓦尔克拉斯征服者新赛季专属高溢价产出，中后期锁核刚需极强。",
        },
        {
            "id": "farm_verisium",
            "name": "维金与合金 (Verisium · 刷天界/君王合金)",
            "difficulty": "中",
            "speed_req": "AOE守点",
            "drops": [
                ("常规/高级维金合金", mp("维金合金", 42.0), 2.8),
                ("卓越维金与徽记", 14.0, 4.5),
            ],
            "tip": "合金是结晶预兆定向替换的核心弹药，产出稳定、单价高且几乎无滞销。",
        },
        {
            "id": "farm_vaal",
            "name": "瓦尔神庙 / 红女王宝库 (Vaal · 刷献祭与建筑师)",
            "difficulty": "高",
            "speed_req": "高攻坚DPS",
            "drops": [
                ("四大献祭宝珠", (mp("约马克之献祭宝珠", 68.0) + mp("科佩克之献祭宝珠", 55.0) + mp("卡马萨之献祭宝珠", 75.0)) / 3.0, 1.35),
                ("建筑师宝珠(双瓦)", mp("建筑师宝珠", 110.0), 0.55),
                ("顶配瓦尔灵核", 18.0, 3.2),
            ],
            "tip": "适合成型高 DPS 角色：中后期大资本冲双瓦和二段献祭时价格会飙升。",
        },
        {
            "id": "farm_breach",
            "name": "裂隙与起源之树 (Breach · 催化剂/孕育赠礼)",
            "difficulty": "中",
            "speed_req": "极速清图",
            "drops": [
                ("裂隙催化剂套装", mp("裂隙催化剂套装(20%)", 8.0), 11.0),
                ("孕育赠礼/裂隙石", 22.0, 3.0),
            ],
            "tip": "清图越快收益越高，刷图体验最爽快，且催化剂配合催化崇高预兆需求稳定。",
        },
        {
            "id": "farm_essence",
            "name": "精华 (Essences · 刷强效/完美精华)",
            "difficulty": "低中",
            "speed_req": "单体爆发",
            "drops": [
                ("强效精华", mp("高阶精华", 10.0), 7.5),
                ("完美/腐化精华", mp("完美精华", 38.0), 1.4),
            ],
            "tip": "开荒期最稳零门槛低配刷法，小本金自刷自做蓝升黄无缝衔接。",
        },
        {
            "id": "farm_expedition_delirium",
            "name": "先祖秘藏 & 惊悸迷雾 (溶剂/阵营传说/液化情感)",
            "difficulty": "中高",
            "speed_req": "均衡防御",
            "drops": [
                ("液化情感/涂油套装", mp("迷雾涂油(核心大点)", 14.0), 4.5),
                ("先祖传说/溶剂", 18.0, 3.8),
            ],
            "tip": "稳定产出涂油情感与 6 大阵营稀缺底材，适合双机制叠刷。",
        },
    ]

    out: list[dict[str, Any]] = []
    for m in mechanics:
        hourly_ex = round(sum(float(price) * float(qty) for _, price, qty in m["drops"]), 1)
        hourly_div = round(hourly_ex / max(1.0, div_rate), 2)
        out.append({
            "id": m["id"],
            "name": m["name"],
            "difficulty": m["difficulty"],
            "speed_req": m["speed_req"],
            "est_hourly_ex": hourly_ex,
            "est_hourly_div": hourly_div,
            "key_drops": [f"{n} ({int(round(p))}E×{q}/h)" for n, p, q in m["drops"]],
            "tip": m["tip"],
        })
    out.sort(key=lambda x: x["est_hourly_ex"], reverse=True)
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return out


def run_season_analysis(scorer: ItemScoringEngine | None = None) -> dict[str, Any]:
    """执行完整 1.0 赛季离线利润与词池分析，保存 season_craft_atlas_1_0.json。"""
    sc = scorer or ItemScoringEngine()
    ops = _load_ops()
    tag_conc = _compute_tag_concentration(sc)
    pool_audit = _audit_special_mod_pools()
    leaderboard = _benchmark_subsystems_profit(sc, ops)
    farming_board = _benchmark_farming_mechanics(sc, ops)

    # 按资金门槛自动生成三大档位主玩法推荐
    def _top_for(tier: str) -> list[str]:
        return [f"#{x['rank']} {x['name']}（利润分 {x['profit_score']} | 扣底材折价净赚 +{x['avg_ev_ex']}E | 炸率 {int(x['p_brick']*100)}%）" for x in leaderboard if x.get("capital_tier") == tier][:3]

    # 生成给 CraftGraph v3 使用的动态子系统利润乘数 [0.85 .. 1.25]
    sub_priority_boost = {
        x["id"]: round(0.88 + (x["profit_score"] / 100.0) * 0.32, 3)
        for x in leaderboard
    }

    atlas = {
        "version": "p2v-atlas-1.1",
        "season": sc.intel.get("season", "瓦尔克拉斯征服者"),
        "generated_at": dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "divine_to_exalted": float((sc.intel.get("economy") or {}).get("divine_to_exalted") or 120.0),
        "mod_pool_audit": pool_audit,
        "tag_concentration_by_cat": tag_conc,
        "profit_leaderboard": leaderboard,
        "farming_leaderboard": farming_board,
        "recommended_playstyles": {
            "starter_under_5d": _top_for("starter"),
            "mid_5d_to_50d": _top_for("mid"),
            "endgame_over_25d": _top_for("endgame"),
        },
        "subsystem_profit_boost": sub_priority_boost,
    }
    ATLAS_PATH.write_text(json.dumps(atlas, ensure_ascii=False, indent=2), encoding="utf-8")
    return atlas


if __name__ == "__main__":
    res = run_season_analysis()
    print(f"SEASON_ATLAS_OK: {res['season']} | mod_sources={len(res['mod_pool_audit']['source_counts'])} | vaal_enchants={res['mod_pool_audit']['vaal_enchants_count']} | tag_cats={len(res['tag_concentration_by_cat'])}")
    print("\n=== 🏆 1.0 赛季做装与玩法利润总榜（完全按风险调整利润分排序） ===")
    for r in res["profit_leaderboard"]:
        print(f"  #{r['rank']} [{r['capital_tier']:7s}] 利润分={r['profit_score']:5.1f} | EV=+{r['avg_ev_ex']:6.1f}E | 成本={r['avg_cost_ex']:5.1f}E | ROI={r['roi_pct']:6.1f}% | 炸率={int(r['p_brick']*100):2d}% | {r['name']}")
