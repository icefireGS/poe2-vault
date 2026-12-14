#!/usr/bin/env python3
"""
P2V (PoE2 Vault) 配置加载与安全持久化模块
- 首次启动自动从旧版 poe2-cn-appraiser/config.json 与 P2F/.env 继承 DeepSeek API、国服账号、3 商店页与 Cookie
- config.json 已列入 .gitignore，永不提交到 Git 仓库
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

VAULT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = VAULT_ROOT / "config.json"
LEGACY_CONFIG_PATH = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-cn-appraiser\config.json")
P2F_ENV_PATH = Path(r"C:\Users\11969\.gemini\antigravity\scratch\poe2-foundry\.env")


def _read_p2f_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not P2F_ENV_PATH.exists():
        return out
    try:
        for ln in P2F_ENV_PATH.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return out


def default_config() -> dict[str, Any]:
    return {
        "server": {
            "host": "127.0.0.1",
            "port": 8766,
            "p2f_url": "http://127.0.0.1:8765",
        },
        "poe_cn": {
            "base_url": "https://poe.game.qq.com",
            "league": "瓦尔克拉斯征服者",
            "account_name": "冰焰GS#3093",
            "stash_name": "鉴宝1,鉴宝2,鉴宝3",
            "stash_grid_size": 12,
            "use_sentinel_price_filter": True,
            "sentinel_price_currency": "divine",
            "sentinel_price_amount": 9999,
            "cookie": "",
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
        "llm": {
            "enabled": True,
            "api_url": "https://api.deepseek.com/chat/completions",
            "api_key": "",
            "model": "deepseek-chat",
            "max_tokens": 2048,
            "temperature": 0.25,
        },
        "pricing": {
            "min_delay_ms": 1100,
            "vendor_threshold_exalted": 5,
            "freshness_ttl_hours": 72,
            "default_craft_mode": "profit",
        },
        "hotkeys": {
            "single_appraise": "F6",
            "craft_handoff": "F7",
            "full_scan": "F8",
            "toggle_overlay": "F9",
            "calibrate": "F10",
            "restore": "F11",
            "next_tab": "F12",
        },
        "filter": {
            "strictness": "semi-strict",
            "keep_ilvl_bases": 81,
            "output_path": str(Path.home() / "Documents" / "My Games" / "Path of Exile 2" / "poe2_vault_auto.filter"),
        },
    }


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    res = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(res.get(k), dict):
            res[k] = _deep_merge(res[k], v)
        else:
            res[k] = v
    return res


def load_config() -> dict[str, Any]:
    cfg = default_config()
    if CONFIG_PATH.exists():
        try:
            user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            return _deep_merge(cfg, user_cfg)
        except Exception:
            return cfg

    # 首次初始化：自动继承旧版鉴宝配置与 P2F API 配置
    if LEGACY_CONFIG_PATH.exists():
        try:
            leg = json.loads(LEGACY_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            lp = leg.get("poe_cn") or {}
            for k in ("base_url", "league", "account_name", "stash_name", "stash_grid_size", "use_sentinel_price_filter", "sentinel_price_currency", "sentinel_price_amount", "cookie", "user_agent"):
                if lp.get(k) not in (None, ""):
                    cfg["poe_cn"][k] = lp[k]
            ll = leg.get("deepseek") or {}
            if ll.get("api_key") and "在这里填入" not in str(ll.get("api_key")):
                cfg["llm"]["api_key"] = str(ll["api_key"]).strip()
            if ll.get("api_url"):
                cfg["llm"]["api_url"] = str(ll["api_url"]).strip()
            if ll.get("model"):
                cfg["llm"]["model"] = str(ll["model"]).strip()
            lpr = leg.get("pricing") or {}
            if lpr.get("vendor_threshold_exalted") is not None:
                cfg["pricing"]["vendor_threshold_exalted"] = lpr["vendor_threshold_exalted"]
        except Exception:
            pass

    if not cfg["llm"]["api_key"]:
        env_d = _read_p2f_env()
        k = env_d.get("OPENAI_API_KEY") or env_d.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or ""
        if k:
            cfg["llm"]["api_key"] = k
        u = env_d.get("OPENAI_BASE_URL") or ""
        if u and "api.deepseek.com" not in u:
            cfg["llm"]["api_url"] = u.rstrip("/") + ("/chat/completions" if not u.rstrip("/").endswith("/chat/completions") else "")
        m = env_d.get("OPENAI_MODEL") or ""
        if m:
            cfg["llm"]["model"] = m

    save_config(cfg)
    return cfg


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    merged = _deep_merge(default_config(), cfg)
    CONFIG_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    # 若写入了有效的国服市集 Cookie，顺带同步一份到旧版鉴宝器配置，保证 P2V / P2F / 悬浮窗三端共享
    ck = str((merged.get("poe_cn") or {}).get("cookie") or "").strip()
    if ck and "在这里填入" not in ck and LEGACY_CONFIG_PATH.exists():
        try:
            leg = json.loads(LEGACY_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(leg, dict):
                leg.setdefault("poe_cn", {})["cookie"] = ck
                LEGACY_CONFIG_PATH.write_text(json.dumps(leg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return merged


def mask_secret(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "..." + s[-4:]


def public_config_view(cfg: dict[str, Any]) -> dict[str, Any]:
    """返回给前端的安全视图（不回传明文 Key/Cookie，保留已配置标记）。"""
    view = json.loads(json.dumps(cfg))
    key = str((cfg.get("llm") or {}).get("api_key") or "")
    ck = str((cfg.get("poe_cn") or {}).get("cookie") or "")
    view["llm"]["api_key_masked"] = mask_secret(key)
    view["llm"]["has_api_key"] = bool(key and "在这里填入" not in key)
    view["llm"]["api_key"] = ""
    view["poe_cn"]["cookie_masked"] = mask_secret(ck)
    view["poe_cn"]["has_cookie"] = bool(ck and "在这里填入" not in ck)
    view["poe_cn"]["cookie"] = ""
    return view
