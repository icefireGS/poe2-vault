#!/usr/bin/env python3
"""
P2V (PoE2 Vault) 多专家 Agent 调度中心 + 行情驱动动态过滤器生成器（零第三方依赖）
- 4 位专家：
  1) appraiser (鉴宝专家): 综合 P2V 数学打分 + 国服异步市集查价 + 四态决策，输出精准定价与挂价话术
  2) crafter   (1.0 做装工艺师): 结合 P2F 1.0 预兆/精华/通货知识库 + CraftEV 离线期望 + 卖货/自用双模式 + 低/高风险双层给出每步实操指令
  3) market    (行情打分库分析师): 分析 3 天保鲜度、实战校准账本，并可直接通过工具响应自然语言指令微调流派热度/汇率/权重
  4) filter    (过滤器策略师): 将 market_intelligence.json 直接编译为 PoE2 1.0 .filter 文件（保留高物等白蓝优质底子），并提供通俗中文规则概览
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from craft_engine import CraftEVEngine, MY_CN_CHAR_PATH as P2F_CHAR_PATH
from scoring_engine import INTEL_PATH, ItemScoringEngine, VAULT_ROOT
from trade_engine import VaultMarketManager, parse_clipboard_item_text

P2F_CRAFTING_JSONL = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-foundry\output\crafting\poe2_crafting.jsonl")


def load_crafting_kb_summary(limit: int = 35) -> str:
    """从 P2F 1.0 本地 crafting 数据库加载精简中文做装材料/预兆说明。"""
    if not P2F_CRAFTING_JSONL.exists():
        return "（本地未找到 poe2_crafting.jsonl，使用内置 1.0 预兆与通货常识）"
    lines: list[str] = []
    try:
        with P2F_CRAFTING_JSONL.open("r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                obj = json.loads(ln)
                nm = obj.get("name_zh") or obj.get("name") or ""
                eff = obj.get("effect_zh") or obj.get("effect") or obj.get("description") or ""
                if nm and eff:
                    lines.append(f"- {nm}: {str(eff)[:90]}")
                if len(lines) >= limit:
                    break
    except Exception:
        return ""
    return "\n".join(lines)


def generate_vault_loot_filter(intel: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """
    将行情库 (market_intelligence.json) 直接编译为国服 PoE2 1.0 过滤器 (.filter)，
    绝不无脑屏蔽白蓝装：自动保护高物等优质底子、T0 通货、预兆、高等级未切割宝石与高热度底材！
    """
    fcfg = config.get("filter") or {}
    strictness = str(fcfg.get("strictness") or "semi-strict")
    keep_ilvl = int(fcfg.get("keep_ilvl_bases") or 81)
    out_path = Path(str(fcfg.get("output_path") or (Path.home() / "Documents" / "My Games" / "Path of Exile 2" / "poe2_vault_auto.filter")))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    pb = intel.get("premium_bases") or {}
    t0_bases = pb.get("tier0_ilvl82_bases") or ["双弦弓", "丝绸便鞋", "太阳护身符", "金丝手套", "君威长剑"]
    t1_bases = pb.get("tier1_ilvl81_bases") or ["蓝宝石戒指", "紫晶戒指", "重革腰带", "法术法杖", "铁胫甲"]
    eco = intel.get("economy") or {}
    div_rate = eco.get("divine_to_exalted", 120)
    now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    def _quote_list(arr: list[str]) -> str:
        return " ".join(f'"{x}"' for x in arr if x)

    # 规则列表（同时供前端友好 UI 展示）
    rules_summary = [
        {"id": "currency_t0", "name": "T0 顶级通货与镜子（神圣石/崇高石/剥离石/镜子）", "action": "红白高亮 + 光柱 + 顶配音效", "enabled": True},
        {"id": "omens_essences", "name": "1.0 做装预兆与高等级精华（Omen / 强效精华）", "action": "金紫高亮 + 橙色光柱", "enabled": True},
        {"id": "t0_white_blue", "name": f"T0 级高物等白蓝做装底子 (ilvl>={keep_ilvl}, {len(t0_bases)} 种)", "action": "绝不隐藏！青金边框 + 蓝光柱（供 F6/F7 做装）", "enabled": True},
        {"id": "t1_bases", "name": f"T1 级热门底材 (ilvl>={max(78, keep_ilvl-1)}, {len(t1_bases)} 种)", "action": "亮绿边框提示捡取", "enabled": True},
        {"id": "uniques_jewels", "name": "全暗金装备 / 珠宝 / 20级技能宝石 / 顶级换界石", "action": "橙/青高亮 + 光柱", "enabled": True},
        {"id": "rare_filter", "name": f"普通稀有装过滤策略 ({strictness})", "action": "strict 模式隐藏低物等杂牌黄装；semi-strict 保留高物等饰品/鞋/武器", "enabled": True},
    ]

    lines = [
        f"# ==========================================================",
        f"# PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 行情驱动自动过滤器",
        f"# 生成时间: {now_s} | 严格度: {strictness} | 基准汇率: 1D = {div_rate}E",
        f"# 说明: 由 market_intelligence.json 自动编译，保护高价值白蓝底子！",
        f"# ==========================================================",
        "",
        "# [1] T0 顶级通货",
        "Show",
        '    Class == "Stackable Currency" "Currency"',
        '    BaseType "神圣石" "卡兰德的魔镜" "剥离石" "机会石" "完美工匠石" "强效工匠石" "Divine Orb" "Mirror of Kalandra" "Orb of Annulment"',
        "    SetFontSize 45",
        "    SetTextColor 255 0 0 255",
        "    SetBorderColor 255 0 0 255",
        "    SetBackgroundColor 255 255 255 255",
        "    PlayAlertSound 6 300",
        "    PlayEffect Red",
        "    MinimapIcon 0 Red Star",
        "",
        "# [2] 核心做装通货 (崇高/混沌/瓦尔/富豪/预兆/精华)",
        "Show",
        '    BaseType "崇高石" "混沌石" "瓦尔宝珠" "富豪石" "预兆" "精华" "Exalted Orb" "Chaos Orb" "Vaal Orb" "Regal Orb" "Omen" "Essence"',
        "    SetFontSize 40",
        "    SetTextColor 255 215 110 255",
        "    SetBorderColor 255 180 60 255",
        "    SetBackgroundColor 42 26 12 245",
        "    PlayAlertSound 2 260",
        "    PlayEffect Yellow",
        "    MinimapIcon 1 Yellow Circle",
        "",
        f"# [3] T0 高物等白蓝/黄做装底子 (绝不无脑隐藏！ilvl >= {keep_ilvl})",
        "Show",
        f"    ItemLevel >= {keep_ilvl}",
        f"    BaseType {_quote_list(t0_bases)}",
        "    SetFontSize 40",
        "    SetTextColor 120 245 255 255",
        "    SetBorderColor 70 215 245 255",
        "    SetBackgroundColor 12 36 48 245",
        "    PlayAlertSound 3 240",
        "    PlayEffect Cyan",
        "    MinimapIcon 1 Cyan Diamond",
        "",
        f"# [4] T1 热门流派底材 (ilvl >= {max(78, keep_ilvl - 1)})",
        "Show",
        f"    ItemLevel >= {max(78, keep_ilvl - 1)}",
        f"    BaseType {_quote_list(t1_bases)}",
        "    SetFontSize 36",
        "    SetTextColor 150 255 180 255",
        "    SetBorderColor 80 210 120 255",
        "    SetBackgroundColor 16 36 24 235",
        "    PlayEffect Green",
        "",
        "# [5] 传奇装备 & 珠宝",
        "Show",
        "    Rarity Unique",
        "    SetFontSize 42",
        "    SetTextColor 255 145 50 255",
        "    SetBorderColor 255 145 50 255",
        "    SetBackgroundColor 48 22 8 245",
        "    PlayAlertSound 3 260",
        "    PlayEffect Brown",
        "    MinimapIcon 1 Brown Star",
        "",
        "Show",
        '    Class == "Jewels" "珠宝"',
        "    SetFontSize 38",
        "    SetTextColor 130 230 255 255",
        "    SetBorderColor 130 230 255 255",
        "    SetBackgroundColor 14 34 46 240",
        "    PlayEffect Blue",
        "",
        "# [6] 高物等稀有首饰 / 鞋子 / 武器",
        "Show",
        "    Rarity Rare",
        "    ItemLevel >= 78",
        '    Class == "Amulets" "Rings" "Boots" "Bows" "Wands" "Quivers" "Two Hand Swords" "One Hand Swords" "护身符" "戒指" "鞋子" "弓" "法杖" "箭袋" "双手剑" "单手剑"',
        "    SetFontSize 36",
        "    SetTextColor 255 230 120 255",
        "    SetBorderColor 210 175 75 255",
        "    SetBackgroundColor 30 26 16 235",
        "",
    ]

    if strictness == "strict":
        lines.extend([
            "# [7] Strict 模式：隐藏低物等普通/魔法装（T0/T1 高物等白蓝底子已在上方保护）",
            "Hide",
            "    Rarity Normal Magic",
            "    ItemLevel < 81",
            "    SetFontSize 24",
            "",
        ])
    else:
        lines.extend([
            "# [7] Semi-Strict 模式：弱化显示低物等普通/魔法装，不彻底丢失",
            "Show",
            "    Rarity Normal Magic",
            "    SetFontSize 26",
            "    SetBackgroundColor 10 10 12 160",
            "",
        ])

    content = "\n".join(lines)
    out_path.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "path": str(out_path),
        "strictness": strictness,
        "keep_ilvl_bases": keep_ilvl,
        "rules": rules_summary,
        "preview": content[:2200],
    }


class VaultMultiExpertAgent:
    """P2V 多专家工具驱动 Agent（纯标准库实现，直接调用本地引擎与 DeepSeek/OpenAI API）。"""

    EXPERT_PROMPTS = {
        "appraiser": (
            "你是 PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 的【首席鉴宝师】。"
            "你专精 PoE2 1.0 国服异步市集估值。回答必须以本地工具返回的 P2V-Score 数学拆解、T 阶、市集样本和 CraftEV 为硬依据，"
            "绝不凭空编造词缀数值或价格。请用简洁分点给出：① 综合评级与核心卖点；② 推荐挂价与理由（区分流通价与孤品溢价）；"
            "③ 是否值得留给做装系统（🔨）或给当前国服角色自用（✨）。"
        ),
        "crafter": (
            "你是 PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 的【1.0 做装工艺大师】。"
            "凡是分析装备做装，必须先调用 `evaluate_craft` 工具拿到离线权重池期望（EV）与前后缀空槽，再结合 PoE2 1.0 做装机制（崇高/富豪/剥离/混沌/预兆/精华）给出可执行方案。"
            "回答必须严格分层：\n"
            "1) 明确当前目标模式（💰卖货做装 或 ⚔️自用提升做装）；\n"
            "2) 🛡️ 低风险稳收益方案（步步操作+材料成本+止损线）；\n"
            "3) 🔥 高风险高收益搏顶方案（含破产概率警示，若工具提示负期望则果断劝阻）；\n"
            "4) 若自用做歪但市集高价，务必给出「转卖止盈买成品」建议。"
        ),
        "market": (
            "你是 PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 的【行情库与打分模型专家】。"
            "你负责管理 `market_intelligence.json`（3 天按需保鲜、流派热度 H_a、汇率、做装材料价、实战校准账本）。"
            "当用户想查看行情状态、刷新过期类目、或用自然语言要求调高/调低某流派热度或汇率时，务必调用对应工具真实落地修改并回报变更结果。"
        ),
        "filter": (
            "你是 PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 的【掉落过滤器策略师】。"
            "你懂 PoE2 1.0 过滤器语法，且坚持绝不无脑隐藏高物等优质白蓝做装底子。"
            "当用户希望生成或调整过滤器时，调用 `generate_loot_filter` 工具并用通俗中文总结规则，不甩晦涩源码。"
        ),
    }

    def __init__(self, config: dict[str, Any], market_mgr: VaultMarketManager) -> None:
        self.config = config
        self.market = market_mgr
        self.scorer: ItemScoringEngine = market_mgr.scorer
        self.crafter: CraftEVEngine = market_mgr.crafter
        self._craft_kb_text = load_crafting_kb_summary()

    def _route_expert(self, query: str, requested_mode: str = "auto") -> str:
        if requested_mode in self.EXPERT_PROMPTS:
            return requested_mode
        q = query.lower()
        if any(k in q for k in ("过滤", "filter", "白蓝底", "捡取", "掉落")):
            return "filter"
        if any(k in q for k in ("做装", "预兆", "崇高", "剥离", "富豪", "精华", "止损", "怎么点", "下一步", "自用做", "卖货做")):
            return "crafter"
        if any(k in q for k in ("行情", "热度", "权重", "汇率", "校准", "保鲜", "刷新", "账本")):
            return "market"
        return "appraiser"

    def _tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "score_and_price_item",
                    "description": "对剪贴板装备文本执行 P2V 数学打分（T 阶/流派协同/底材）并结合国服行情与 CraftEV 给出四态估值。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "clipboard_text": {"type": "string", "description": "游戏内 Ctrl+C 复制的完整装备文本"},
                            "live_price": {"type": "boolean", "description": "是否联机查国服市集，默认 true"},
                        },
                        "required": ["clipboard_text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "evaluate_craft",
                    "description": "计算装备的离线做装数学期望（EV），输出低风险稳收益与高风险高收益双层建议，支持卖货(profit)和自用(self)双模式。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "clipboard_text": {"type": "string", "description": "装备剪贴板文本"},
                            "mode": {"type": "string", "enum": ["profit", "self"], "description": "profit=卖货做装，self=自用提升做装"},
                        },
                        "required": ["clipboard_text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_market_freshness",
                    "description": "查看行情库各部位与通货的 3 天保鲜状态及当前神圣石汇率、热门流派热度。",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "refresh_market_intel",
                    "description": "按需刷新指定部位或全部超过 3 天的国服市集行情与做装材料价。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "categories": {"type": "array", "items": {"type": "string"}, "description": "如 ['currency_rates','crafting_materials','boots','weapon_attack']"},
                            "force": {"type": "boolean", "description": "是否强制无视 3 天缓存立即刷新"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "update_market_weight",
                    "description": "修改行情打分库中的流派热度 H_a、神圣石汇率或做装材料价格并立即保存。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "archetype_id": {"type": "string", "description": "可选：流派 ID（如 bow_phys_crit / boots_ms_es）"},
                            "heat": {"type": "number", "description": "可选：新的流派热度 (0.85~1.50)"},
                            "divine_to_exalted": {"type": "number", "description": "可选：新的神圣石兑崇高石汇率"},
                            "material_name": {"type": "string", "description": "可选：做装材料中文名（如 剥离石）"},
                            "material_price_ex": {"type": "number", "description": "可选：该材料新单价（崇高石）"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_my_cn_character",
                    "description": "读取用户在 P2F 绑定的国服角色（IcefireJDZ）当前穿戴装备与技能快照，用于自用提升做装对比。",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "generate_loot_filter",
                    "description": "根据当前行情打分库生成/更新国服 PoE2 1.0 自动过滤器文件（保护高物等优质白蓝底子）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "strictness": {"type": "string", "enum": ["semi-strict", "strict"]},
                            "keep_ilvl_bases": {"type": "integer", "description": "保留白蓝底子的最低物等，默认 81"},
                        },
                    },
                },
            },
        ]

    def _exec_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "score_and_price_item":
            it = parse_clipboard_item_text(str(args.get("clipboard_text") or ""))
            if not it:
                return {"ok": False, "error": "无法解析装备剪贴板文本，请确认包含完整游戏内 Ctrl+C 文本。"}
            return self.market.appraise_single_item(it, live_price=bool(args.get("live_price", True)), check_freshness=True)

        if name == "evaluate_craft":
            it = parse_clipboard_item_text(str(args.get("clipboard_text") or ""))
            if not it:
                return {"ok": False, "error": "无法解析装备剪贴板文本。"}
            mode = str(args.get("mode") or "profit")
            return self.crafter.evaluate(it, mode=mode)

        if name == "get_market_freshness":
            fr = self.market.get_freshness_status()
            archs = []
            for sg, arr in (self.scorer.intel.get("slot_archetypes") or {}).items():
                for a in arr:
                    archs.append({"slot": sg, "id": a.get("id"), "name": a.get("name"), "heat": a.get("heat")})
            return {"ok": True, "economy": self.scorer.intel.get("economy"), "freshness": fr, "archetypes": archs[:20]}

        if name == "refresh_market_intel":
            cats = args.get("categories") or list((self.scorer.intel.get("freshness_map") or {}).keys())
            return self.market.refresh_categories(list(cats), force=bool(args.get("force", False)))

        if name == "update_market_weight":
            changes = []
            if args.get("divine_to_exalted"):
                val = float(args["divine_to_exalted"])
                self.scorer.intel.setdefault("economy", {})["divine_to_exalted"] = val
                changes.append(f"神圣石汇率={val}E")
            if args.get("material_name") and args.get("material_price_ex") is not None:
                mn, mp = str(args["material_name"]), float(args["material_price_ex"])
                self.scorer.intel.setdefault("crafting_materials_ex", {})[mn] = mp
                changes.append(f"{mn}={mp}E")
            if args.get("archetype_id") and args.get("heat") is not None:
                aid, h = str(args["archetype_id"]), round(max(0.8, min(1.6, float(args["heat"]))), 3)
                for arr in (self.scorer.intel.get("slot_archetypes") or {}).values():
                    for a in arr:
                        if a.get("id") == aid:
                            a["heat"] = h
                            changes.append(f"{aid} 热度={h}")
            if changes:
                self.market._save_intel()
                return {"ok": True, "changes": changes}
            return {"ok": False, "error": "未匹配到可修改的参数。"}

        if name == "get_my_cn_character":
            if not P2F_CHAR_PATH.exists():
                return {"ok": False, "error": "未在 P2F 目录找到已绑定的国服角色快照（请先在 P2F 同步 WeGame 链接）。"}
            raw = json.loads(P2F_CHAR_PATH.read_text(encoding="utf-8"))
            eq = [
                {"slot": e.get("slot") or e.get("slot_name"), "name": e.get("name"), "base": e.get("base_type"), "rarity": e.get("rarity"), "mods": (e.get("mods") or [])[:5]}
                for e in (raw.get("equipments") or [])
            ]
            return {"ok": True, "role": raw.get("role_info"), "key_data": raw.get("key_data"), "equipments": eq}

        if name == "generate_loot_filter":
            if args.get("strictness"):
                self.config.setdefault("filter", {})["strictness"] = args["strictness"]
            if args.get("keep_ilvl_bases"):
                self.config.setdefault("filter", {})["keep_ilvl_bases"] = int(args["keep_ilvl_bases"])
            return generate_vault_loot_filter(self.scorer.intel, self.config)

        return {"ok": False, "error": f"未知工具: {name}"}

    def _call_llm(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        lcfg = self.config.get("llm") or {}
        api_key = str(lcfg.get("api_key") or "").strip()
        if not api_key or "在这里填入" in api_key:
            raise RuntimeError("尚未配置 DeepSeek / LLM API Key（请在设置页填写）。")
        api_url = str(lcfg.get("api_url") or "https://api.deepseek.com/chat/completions").strip()
        model = str(lcfg.get("model") or "deepseek-chat").strip()
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": float(lcfg.get("temperature") or 0.25),
            "max_tokens": int(lcfg.get("max_tokens") or 2048),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        req = urllib.request.Request(
            api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        # DeepSeek 国内直连，非 DeepSeek 跟随系统代理
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if "deepseek.com" in api_url else urllib.request.build_opener()
        with opener.open(req, timeout=65) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def chat(
        self,
        message: str,
        mode: str = "auto",
        context_item: dict[str, Any] | None = None,
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        expert = self._route_expert(message, mode)
        sys_prompt = self.EXPERT_PROMPTS[expert]
        if expert == "crafter" and self._craft_kb_text:
            sys_prompt += "\n\n【PoE2 1.0 做装材料与预兆速查】\n" + self._craft_kb_text
        if context_item:
            sys_prompt += "\n\n【当前工作台选中装备上下文】\n" + json.dumps(context_item, ensure_ascii=False)[:2500]

        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        for h in (history or [])[-8:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                messages.append({"role": h["role"], "content": str(h["content"])[:2000]})
        messages.append({"role": "user", "content": message})

        tool_trace: list[dict[str, Any]] = []
        tools = self._tool_schemas()

        try:
            for _ in range(4):
                resp = self._call_llm(messages, tools=tools)
                msg = ((resp.get("choices") or [{}])[0]).get("message") or {}
                tcalls = msg.get("tool_calls") or []
                if not tcalls:
                    return {
                        "ok": True,
                        "expert": expert,
                        "reply": str(msg.get("content") or "").strip(),
                        "tool_trace": tool_trace,
                    }
                messages.append(msg)
                for tc in tcalls:
                    fn = (tc.get("function") or {}).get("name") or ""
                    raw_a = (tc.get("function") or {}).get("arguments") or "{}"
                    try:
                        parsed_a = json.loads(raw_a) if isinstance(raw_a, str) else raw_a
                    except Exception:
                        parsed_a = {}
                    res = self._exec_tool(fn, parsed_a)
                    tool_trace.append({"tool": fn, "args": parsed_a, "ok": res.get("ok", True)})
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id") or fn,
                        "content": json.dumps(res, ensure_ascii=False)[:4000],
                    })
            return {"ok": True, "expert": expert, "reply": "已完成工具分析，请查看上方工具执行结果。", "tool_trace": tool_trace}
        except Exception as e:
            # 离线优雅降级：若文本包含装备剪贴板，依然给出纯数学分析结果！
            parsed = parse_clipboard_item_text(message)
            if parsed:
                app = self.market.appraise_single_item(parsed, live_price=False, check_freshness=False)
                cr = self.crafter.evaluate(parsed, mode="profit", market_value_ex=app["estimated_ex"])
                fallback = (
                    f"⚠️ LLM 接口暂不可用（{e}），已自动切换 **P2V 纯本地数学引擎** 分析：\n\n"
                    f"- **装备**：{parsed['display_name']} (ilvl {parsed['ilvl']})\n"
                    f"- **P2V 评分**：{app['score']} 分 ({app['grade_label']}) | 匹配流派：{app['best_archetype']}\n"
                    f"- **估值建议**：{app['action']}（离线模型约 {app['estimated_ex']}E）\n"
                    f"- **🛡️ 低风险做装**：{(cr.get('low_risk_tier') or {}).get('advice', '无')}\n"
                    f"- **🔥 高风险搏顶**：{(cr.get('high_risk_tier') or {}).get('advice', '无')}"
                )
                return {"ok": True, "expert": expert, "reply": fallback, "tool_trace": tool_trace, "offline_fallback": True}
            return {"ok": False, "expert": expert, "error": str(e), "tool_trace": tool_trace}
