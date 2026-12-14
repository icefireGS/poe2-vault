#!/usr/bin/env python3
"""
P2V (PoE2 Vault · 瓦尔克拉斯鉴宝阁) 本地 HTTP Workbench 服务（端口 8766，纯 Python 标准库）
- 支撑 Web 工作台 (vault_ui.html) 与 WPF 游戏内悬浮窗 (GameOverlay.ps1: F6/F7/F8/F12) 实时联动
- 支持 3 商店页流式鉴宝、F6 剪贴板单件瞬鉴、F7 做装交接/双模式双层实时刷新、3 天按需保鲜、多专家 Agent 对话与动态过滤器生成
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import threading
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from config_loader import VAULT_ROOT, load_config, public_config_view, save_config
from craft_engine import CraftEVEngine, MY_CN_CHAR_PATH as P2F_CHAR_PATH
from profit_ledger import ProfitLedgerManager
from scoring_engine import INTEL_PATH, ItemScoringEngine
from season_analyzer import ATLAS_PATH, run_season_analysis
from trade_engine import CALIB_LOG_PATH, REPORTS_DIR, VaultMarketManager, parse_clipboard_item_text
from vault_agent import VaultMultiExpertAgent, generate_vault_loot_filter

UI_HTML_PATH = VAULT_ROOT / "vault_ui.html"


class VaultAppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.config = load_config()
        self.scorer = ItemScoringEngine()
        self.crafter = CraftEVEngine(self.scorer)
        self.market = VaultMarketManager(self.config, self.scorer, self.crafter)
        self.profit_ledger = ProfitLedgerManager(self.market)
        self.agent = VaultMultiExpertAgent(self.config, self.market)

        self.latest_single: dict[str, Any] | None = None
        self.craft_session: dict[str, Any] = {
            "active_item": None,
            "mode": str((self.config.get("pricing") or {}).get("default_craft_mode") or "profit"),
            "profit_eval": None,
            "self_eval": None,
            "freshness_note": "",
            "history": [],
            "updated_at": "",
        }
        self.scan_state: dict[str, Any] = {
            "running": False,
            "is_demo": False,
            "status_text": "待机（按 F8 或点击开始扫描 鉴宝1/2/3）",
            "init": None,
            "results": [],
            "summary": None,
            "done": False,
            "error": "",
            "updated_at": "",
        }
        # 启动时尝试加载上次扫仓报告
        latest_rep = REPORTS_DIR / "latest_scan.json"
        if latest_rep.exists():
            try:
                old = json.loads(latest_rep.read_text(encoding="utf-8"))
                if old.get("results"):
                    self.scan_state["results"] = old["results"]
                    self.scan_state["summary"] = old.get("summary")
                    self.scan_state["init"] = {
                        "grid_size": old.get("grid_size", 12),
                        "league": old.get("league", ""),
                        "stash_name": old.get("stash_name", ""),
                        "stash_tabs": old.get("stash_tabs", []),
                        "div_rate": old.get("div_rate", 120),
                        "total_items": len(old["results"]),
                    }
                    self.scan_state["done"] = True
                    self.scan_state["status_text"] = f"已加载上次扫描（{len(old['results'])} 件，{old.get('generated', '')}）"
            except Exception:
                pass

    def reload_config(self, new_patch: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            merged = json.loads(json.dumps(self.config))
            # 保护未改动的密钥不被前端空字符串覆盖
            if isinstance(new_patch.get("llm"), dict):
                if not str(new_patch["llm"].get("api_key") or "").strip():
                    new_patch["llm"].pop("api_key", None)
                new_patch["llm"].pop("api_key_masked", None)
                new_patch["llm"].pop("has_api_key", None)
            if isinstance(new_patch.get("poe_cn"), dict):
                if not str(new_patch["poe_cn"].get("cookie") or "").strip():
                    new_patch["poe_cn"].pop("cookie", None)
                new_patch["poe_cn"].pop("cookie_masked", None)
                new_patch["poe_cn"].pop("has_cookie", None)

            def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
                out = dict(a)
                for k, v in b.items():
                    if isinstance(v, dict) and isinstance(out.get(k), dict):
                        out[k] = _merge(out[k], v)
                    else:
                        out[k] = v
                return out

            self.config = save_config(_merge(merged, new_patch))
            self.market.config = self.config
            self.market.trade.config = self.config
            self.agent.config = self.config
            return public_config_view(self.config)

    def craft_handoff(self, item: dict[str, Any], mode: str | None = None, check_freshness: bool = True) -> dict[str, Any]:
        scored = self.scorer.score_item(item)
        sg = str(scored.get("slot_group") or "armour")
        fresh_note = ""
        if check_freshness:
            stale = self.market.check_stale_categories([sg, "crafting_materials", "currency_rates"])
            if stale:
                ref = self.market.refresh_categories(stale, force=False)
                fresh_note = ref.get("message") or ref.get("error") or ""

        profit_ev = self.crafter.evaluate(item, mode="profit")
        self_ev = self.crafter.evaluate(item, mode="self")
        use_mode = mode if mode in ("profit", "self") else self.craft_session.get("mode", "profit")
        now_s = dt.datetime.now().strftime("%H:%M:%S")

        with self.lock:
            prev_item = self.craft_session.get("active_item")
            same_base = bool(prev_item and prev_item.get("base_type") == item.get("base_type") and prev_item.get("ilvl") == item.get("ilvl"))
            if not same_base:
                self.craft_session["history"] = []
            step_no = len(self.craft_session["history"]) + 1
            self.craft_session["history"].append({
                "step": step_no,
                "ts": now_s,
                "name": item.get("display_name") or item.get("name"),
                "score": scored.get("score"),
                "grade": scored.get("grade"),
                "mods_count": len(item.get("mods") or []),
                "mods": item.get("mods") or [],
            })
            self.craft_session["history"] = self.craft_session["history"][-20:]
            self.craft_session["active_item"] = item
            self.craft_session["mode"] = use_mode
            self.craft_session["profit_eval"] = profit_ev
            self.craft_session["self_eval"] = self_ev
            self.craft_session["freshness_note"] = fresh_note
            self.craft_session["updated_at"] = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            # 自动在实战做装账本建单/更新步骤（含自爆底材机会成本分账）
            try:
                active_ord = self.profit_ledger.upsert_order_from_f7(item, profit_ev)
                self.craft_session["ledger_order_id"] = active_ord.get("order_id", "")
            except Exception:
                pass
            return json.loads(json.dumps(self.craft_session))

    def start_stash_scan(self, demo: bool = False) -> dict[str, Any]:
        with self.lock:
            if self.scan_state["running"]:
                return {"ok": True, "already_running": True, "message": "扫仓任务正在进行中..."}
            self.scan_state = {
                "running": True,
                "is_demo": demo,
                "status_text": "正在启动 3 商店页流式鉴宝..." if not demo else "正在运行 3 商店页演示扫仓...",
                "init": None,
                "results": [],
                "summary": None,
                "done": False,
                "error": "",
                "updated_at": dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }

        def _worker() -> None:
            def _on_event(ev: str, data: dict[str, Any]) -> None:
                with self.lock:
                    self.scan_state["updated_at"] = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
                    if ev == "status":
                        self.scan_state["status_text"] = str(data.get("message") or "")
                    elif ev == "init":
                        self.scan_state["init"] = data
                        self.scan_state["status_text"] = f"已拉取 {data.get('total_items', 0)} 件装备（{data.get('stash_name', '')}），正在流式评估..."
                    elif ev == "item":
                        self.scan_state["results"].append(data)
                        tot = (self.scan_state.get("init") or {}).get("total_items") or len(self.scan_state["results"])
                        self.scan_state["status_text"] = f"流式鉴宝进度：{len(self.scan_state['results'])} / {tot} 件..."
                    elif ev == "done":
                        self.scan_state["summary"] = data.get("summary")
                        self.scan_state["done"] = True
                        self.scan_state["running"] = False
                        self.scan_state["status_text"] = f"鉴宝完成：共 {len(self.scan_state['results'])} 件（可做装 {data['summary']['craft']} 件 / 建议自用 {data['summary']['self_upgrade']} 件）"

            try:
                self.market.scan_my_merchant_tabs(demo=demo, on_event=_on_event)
            except Exception as e:
                with self.lock:
                    self.scan_state["running"] = False
                    self.scan_state["done"] = True
                    self.scan_state["error"] = str(e)
                    self.scan_state["status_text"] = f"扫仓失败：{e}"

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "started": True, "demo": demo}


APP = VaultAppState()


class VaultHTTPHandler(BaseHTTPRequestHandler):
    server_version = "PoE2Vault/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # 静音标准访问日志，避免刷屏；错误走 stderr
        pass

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html: str, status: int = 200) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        clen = int(self.headers.get("Content-Length") or 0)
        if clen <= 0:
            return {}
        raw = self.rfile.read(clen).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path in ("/", "/index.html"):
                if UI_HTML_PATH.exists():
                    self._send_html(UI_HTML_PATH.read_text(encoding="utf-8"))
                else:
                    self._send_html("<h1>PoE2 Vault UI not found</h1>", 404)
                return

            if path in ("/favicon.ico", "/assets/p2v-icon.ico", "/assets/p2v-icon.png"):
                fp = VAULT_ROOT / "assets" / ("p2v-icon.png" if path.endswith(".png") else "p2v-icon.ico")
                if fp.exists():
                    raw = fp.read_bytes()
                    ctype = "image/png" if path.endswith(".png") else "image/x-icon"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_error(404)
                return

            if path == "/api/ping":
                char_info = None
                if P2F_CHAR_PATH.exists():
                    try:
                        c_raw = json.loads(P2F_CHAR_PATH.read_text(encoding="utf-8"))
                        ri = c_raw.get("role_info") or {}
                        char_info = {"name": ri.get("role_name") or ri.get("name") or "IcefireJDZ", "level": ri.get("level") or "", "class": ri.get("class_name") or ri.get("ascendancy") or ""}
                    except Exception:
                        pass
                self._send_json({
                    "ok": True,
                    "service": "PoE2 Vault (P2V)",
                    "version": "1.0",
                    "league": (APP.config.get("poe_cn") or {}).get("league"),
                    "p2f_url": (APP.config.get("server") or {}).get("p2f_url", "http://127.0.0.1:8765"),
                    "character": char_info,
                    "tier_tables": len(APP.scorer.tier_index.tiers_by_cat_fam),
                    "bases_count": len(APP.scorer.tier_index.bases_by_name),
                })
                return

            if path == "/api/config":
                self._send_json({"ok": True, "config": public_config_view(APP.config)})
                return

            if path == "/api/scan_status":
                with APP.lock:
                    self._send_json({"ok": True, **APP.scan_state})
                return

            if path == "/api/latest_single":
                with APP.lock:
                    self._send_json({"ok": True, "result": APP.latest_single})
                return

            if path == "/api/craft_state":
                with APP.lock:
                    self._send_json({"ok": True, **APP.craft_session})
                return

            if path == "/api/intel":
                self._send_json({
                    "ok": True,
                    "intel": APP.scorer.intel,
                    "freshness": APP.market.get_freshness_status(),
                })
                return

            if path == "/api/season_atlas":
                if ATLAS_PATH.exists():
                    atlas = json.loads(ATLAS_PATH.read_text(encoding="utf-8"))
                else:
                    atlas = run_season_analysis(APP.scorer)
                self._send_json({"ok": True, "atlas": atlas})
                return

            if path == "/api/profit_ledger":
                self._send_json(APP.profit_ledger.get_dashboard_summary())
                return

            if path == "/api/ledger":
                rows = []
                if CALIB_LOG_PATH.exists():
                    for ln in CALIB_LOG_PATH.read_text(encoding="utf-8").splitlines()[-100:]:
                        if ln.strip():
                            try:
                                rows.append(json.loads(ln))
                            except Exception:
                                pass
                rows.reverse()
                self._send_json({"ok": True, "count": len(rows), "entries": rows})
                return

            self._send_json({"ok": False, "error": f"Unknown endpoint: {path}"}, 404)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._send_json({"ok": False, "error": str(e)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()

            if path == "/api/config":
                view = APP.reload_config(body)
                self._send_json({"ok": True, "config": view, "message": "配置已保存并即时生效。"})
                return

            if path == "/api/appraise_clipboard":
                item = body.get("item")
                if not item:
                    raw = str(body.get("clipboard_text") or body.get("text") or "")
                    item = parse_clipboard_item_text(raw)
                if not item:
                    self._send_json({"ok": False, "error": "剪贴板中没有检测到有效的 PoE2 装备文本（请先在游戏内将鼠标悬停在装备上按 Ctrl+C，再按 F6）。"}, 400)
                    return
                live_price = bool(body.get("live_price", True))
                check_fresh = bool(body.get("check_freshness", True))
                res = APP.market.appraise_single_item(item, live_price=live_price, check_freshness=check_fresh)
                with APP.lock:
                    APP.latest_single = res
                self._send_json(res)
                return

            if path in ("/api/craft_handoff", "/api/craft_evaluate"):
                item = body.get("item")
                if not item:
                    raw = str(body.get("clipboard_text") or body.get("text") or "")
                    item = parse_clipboard_item_text(raw)
                if not item:
                    self._send_json({"ok": False, "error": "未收到有效装备数据（请先 Ctrl+C 复制装备再按 F7，或在鉴宝页点击「送入做装台」）。"}, 400)
                    return
                mode = body.get("mode")
                check_fresh = bool(body.get("check_freshness", True))
                state = APP.craft_handoff(item, mode=mode, check_freshness=check_fresh)
                self._send_json({"ok": True, **state})
                return

            if path == "/api/craft_mode":
                mode = str(body.get("mode") or "profit")
                if mode not in ("profit", "self"):
                    mode = "profit"
                with APP.lock:
                    APP.craft_session["mode"] = mode
                    state = json.loads(json.dumps(APP.craft_session))
                self._send_json({"ok": True, **state})
                return

            if path == "/api/craft_reset":
                with APP.lock:
                    APP.craft_session["history"] = []
                    APP.craft_session["active_item"] = None
                    APP.craft_session["profit_eval"] = None
                    APP.craft_session["self_eval"] = None
                self._send_json({"ok": True})
                return

            if path == "/api/scan_stash":
                demo = bool(body.get("demo", False))
                res = APP.start_stash_scan(demo=demo)
                self._send_json(res)
                return

            if path == "/api/intel/refresh":
                cats = body.get("categories") or list((APP.scorer.intel.get("freshness_map") or {}).keys())
                force = bool(body.get("force", False))
                res = APP.market.refresh_categories(list(cats), force=force)
                res["freshness"] = APP.market.get_freshness_status()
                self._send_json(res)
                return

            if path == "/api/season_atlas/recompute":
                refresh_mats = bool(body.get("refresh_materials", False))
                ref_msg = ""
                if refresh_mats:
                    r = APP.market.refresh_categories(["currency_rates", "crafting_materials"], force=True)
                    ref_msg = r.get("message") or r.get("error") or ""
                atlas = run_season_analysis(APP.scorer)
                APP.crafter._load_v3_atlas()
                self._send_json({"ok": True, "atlas": atlas, "refresh_note": ref_msg, "message": "已按当前行情与材料价重新测算 1.0 赛季利润总榜并同步至 CraftGraph v3！"})
                return

            if path == "/api/profit_ledger/sync_history":
                if body.get("demo_entries"):
                    res = APP.profit_ledger.ingest_history_entries(list(body["demo_entries"]))
                else:
                    res = APP.profit_ledger.sync_cn_trade_history()
                if res.get("ok"):
                    run_season_analysis(APP.scorer)
                res["dashboard"] = APP.profit_ledger.get_dashboard_summary()
                self._send_json(res)
                return

            if path == "/api/profit_ledger/add_material":
                res = APP.profit_ledger.add_material_cost(
                    order_id=str(body.get("order_id") or ""),
                    material=str(body.get("material") or "崇高石"),
                    qty=float(body.get("qty") or 1.0),
                    custom_unit_ex=body.get("custom_unit_ex"),
                )
                res["dashboard"] = APP.profit_ledger.get_dashboard_summary()
                self._send_json(res)
                return

            if path == "/api/profit_ledger/update_base":
                res = APP.profit_ledger.update_order_base(
                    order_id=str(body.get("order_id") or ""),
                    base_source=str(body.get("base_source") or "dropped"),
                    base_cost_ex=float(body.get("base_cost_ex") or 0.0),
                    subsystem=body.get("subsystem"),
                )
                res["dashboard"] = APP.profit_ledger.get_dashboard_summary()
                self._send_json(res)
                return

            if path == "/api/profit_ledger/restore_transfer":
                res = APP.profit_ledger.restore_filtered_transfer(str(body.get("trade_id") or ""))
                res["dashboard"] = APP.profit_ledger.get_dashboard_summary()
                self._send_json(res)
                return

            if path == "/api/profit_ledger/settle":
                res = APP.profit_ledger.settle_order_manual(
                    order_id=str(body.get("order_id") or ""),
                    status=str(body.get("status") or "sold"),
                    sold_amount=float(body.get("sold_amount") or 0.0),
                    sold_currency=str(body.get("sold_currency") or "exalted"),
                )
                if res.get("ok"):
                    run_season_analysis(APP.scorer)
                res["dashboard"] = APP.profit_ledger.get_dashboard_summary()
                self._send_json(res)
                return

            if path == "/api/intel/save":
                # 支持局部更新 economy / crafting_materials_ex / slot_archetypes 热度
                if isinstance(body.get("economy"), dict):
                    APP.scorer.intel.setdefault("economy", {}).update(body["economy"])
                if isinstance(body.get("crafting_materials_ex"), dict):
                    APP.scorer.intel.setdefault("crafting_materials_ex", {}).update(body["crafting_materials_ex"])
                if isinstance(body.get("archetype_heats"), dict):
                    heats = body["archetype_heats"]
                    for arr in (APP.scorer.intel.get("slot_archetypes") or {}).values():
                        for a in arr:
                            if a.get("id") in heats:
                                a["heat"] = round(max(0.8, min(1.6, float(heats[a["id"]]))), 3)
                APP.market._save_intel()
                self._send_json({"ok": True, "message": "行情打分库权重与汇率已保存并实时生效。"})
                return

            if path == "/api/ledger/calibrate":
                res = APP.market.calibrate_from_ledger()
                self._send_json(res)
                return

            if path == "/api/filter/generate":
                if body.get("strictness") or body.get("keep_ilvl_bases"):
                    patch = {"filter": {}}
                    if body.get("strictness"):
                        patch["filter"]["strictness"] = body["strictness"]
                    if body.get("keep_ilvl_bases"):
                        patch["filter"]["keep_ilvl_bases"] = int(body["keep_ilvl_bases"])
                    APP.reload_config(patch)
                res = generate_vault_loot_filter(APP.scorer.intel, APP.config)
                self._send_json(res)
                return

            if path == "/api/test_trade":
                try:
                    data = APP.market.trade.request_json("GET", f"{APP.market.trade.base_url}/api/trade2/data/leagues", use_auth=False)
                    leagues = [x.get("id") for x in (data.get("result") or []) if x.get("id")]
                    has_ck = bool(APP.market.trade.cookie and "在这里填入" not in APP.market.trade.cookie)
                    auth_ok: bool | None = None
                    auth_detail = "未填 Cookie（当前为离线估价模式；可用浏览器扩展 1 键同步 Cookie）"
                    if has_ck:
                        league_esc = urllib.parse.quote(APP.market.trade.league)
                        try:
                            hist = APP.market.trade.request_json(
                                "GET",
                                f"{APP.market.trade.base_url}/api/trade2/history/poe2/{league_esc}",
                                use_auth=True,
                                retries=1,
                            )
                            if isinstance(hist, dict) and "result" in hist:
                                auth_ok = True
                                auth_detail = f"登录态实测有效（已解锁 P2F 实时查价、3 页实仓扫仓、3 天行情刷新与自动成交记账，近期历史记录 {len(hist.get('result') or [])} 条）"
                            else:
                                auth_ok = True
                                auth_detail = "登录态有效（已解锁实时查价与实仓扫仓）"
                        except Exception as ae:
                            ae_s = str(ae)
                            if "401" in ae_s or "403" in ae_s or "鉴权失败" in ae_s:
                                auth_ok = False
                                auth_detail = "Cookie 已失效或未登录（HTTP 401/403），请在浏览器重新登录国服市集后再点插件「一键同步 Cookie」"
                            else:
                                auth_ok = None
                                auth_detail = f"Cookie 已保存，但登录校验返回提示：{ae_s[:120]}"
                    self._send_json({
                        "ok": True,
                        "leagues": leagues[:10],
                        "current_league": APP.market.trade.league,
                        "has_cookie": has_ck,
                        "auth_ok": auth_ok,
                        "message": f"国服市集直连成功（{len(leagues)} 个赛季）| {auth_detail}",
                    })
                except Exception as e:
                    self._send_json({"ok": False, "error": str(e)})
                return

            if path == "/api/chat":
                msg = str(body.get("message") or "").strip()
                if not msg:
                    self._send_json({"ok": False, "error": "消息不能为空"}, 400)
                    return
                mode = str(body.get("mode") or "auto")
                ctx_item = body.get("context_item")
                if not ctx_item and body.get("attach_craft_item"):
                    with APP.lock:
                        ctx_item = {
                            "active_item": APP.craft_session.get("active_item"),
                            "mode": APP.craft_session.get("mode"),
                            "profit_eval": APP.craft_session.get("profit_eval"),
                            "self_eval": APP.craft_session.get("self_eval"),
                        }
                history = body.get("history") or []
                res = APP.agent.chat(msg, mode=mode, context_item=ctx_item, history=history)
                self._send_json(res)
                return

            self._send_json({"ok": False, "error": f"Unknown endpoint: {path}"}, 404)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._send_json({"ok": False, "error": str(e)}, 500)


def main() -> None:
    parser = argparse.ArgumentParser(description="PoE2 Vault (P2V) Local Agent Workbench Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), VaultHTTPHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[PoE2 Vault] Running at {url} | League: {(APP.config.get('poe_cn') or {}).get('league')}", flush=True)
    if not args.no_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
