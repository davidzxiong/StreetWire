"""StreetWire 配置层：信源注册表 SSOT 读写/校验 + 只读合并 portfolio_config 的实体索引。

注意：tools/ 与 StreetWire/ 都有名为 providers 的包，因此严禁把 tools 目录加入 sys.path；
复用 tools/config_loader.py 一律通过 importlib 按文件路径加载（该文件只依赖标准库）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STREETWIRE_DIR = Path(__file__).resolve().parent
ROOT_DIR = STREETWIRE_DIR.parent
TOOLS_DIR = ROOT_DIR / "tools"
OUTPUT_DIR = STREETWIRE_DIR / "output"
SECRETS_DIR = STREETWIRE_DIR / "secrets"
BROWSER_PROFILE_DIR = SECRETS_DIR / "browser_profile"
DEFAULT_SOURCES_PATH = STREETWIRE_DIR / "rumor_sources.json"
DEFAULT_DB_PATH = OUTPUT_DIR / "intel_history.db"
PORTFOLIO_CONFIG_PATH = TOOLS_DIR / "portfolio_config.json"
RADAR_SNAPSHOT_PATH = TOOLS_DIR / "output" / "radar_snapshot.json"
RESEARCH_DB_PATH = TOOLS_DIR / "output" / "research_history.db"
INBOX_IMAGES_DIR = OUTPUT_DIR / "inbox_images"
WEB_DIR = STREETWIRE_DIR / "web"

VALID_PLATFORMS = {"x", "xueqiu", "cls", "official", "truth_social", "telegram", "wscn", "jin10", "rss", "manual"}
VALID_MODES = {"daily", "on_demand"}
BUCKET_PRIORITY = {"L2": 0, "L1": 1, "WATCHLIST": 2, "CORE": 3, "MACRO": 4, "MARKET": 5}

_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{2,64}$")
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_XQ_UID_RE = re.compile(r"^\d{4,12}$")
_OFFICIAL_HANDLES = {"ah_announcements", "fed_rss", "sec_edgar"}
_TS_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")
_TG_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
_WSCN_HANDLE_RE = re.compile(r"^[a-z0-9\-]{2,32}$")
_RSS_URL_RE = re.compile(r"^https?://\S{4,300}$")
_MANUAL_HANDLE_RE = re.compile(r"^[A-Za-z0-9_\-]{2,32}$")
_SAFE_MEDIA_PATH_RE = re.compile(r"^/media/[A-Za-z0-9_\-]+\.(png|jpg|jpeg|webp|bmp)$")


def sanitize_url(url: str | None, *, allow_media: bool = False) -> str:
    s = (url or "").strip()
    if not s or any(ord(ch) < 32 or ch.isspace() for ch in s):
        return ""
    if allow_media and _SAFE_MEDIA_PATH_RE.match(s):
        return s
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    if parts.scheme.lower() in ("http", "https") and parts.netloc:
        return s
    return ""


def _load_ddx_config_loader():
    spec = importlib.util.spec_from_file_location("ddx_config_loader", TOOLS_DIR / "config_loader.py")
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError("无法加载 tools/config_loader.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ddx_config_loader", mod)
    spec.loader.exec_module(mod)
    return mod


_ddx = _load_ddx_config_loader()
normalize_code = _ddx.normalize_code
format_symbol = _ddx.format_symbol
pure_code = _ddx.pure_code
is_etf_code = _ddx.is_etf_code
load_portfolio_config = _ddx.load_portfolio_config


# --------------------------------------------------------------------------- sources SSOT
def load_sources(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_SOURCES_PATH
    with target.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    validate_sources(cfg)
    return cfg


def validate_source(src: dict[str, Any], tiers: set[str]) -> None:
    sid = str(src.get("id", ""))
    if not _ID_RE.match(sid):
        raise ValueError(f"信源 id 非法（仅限字母数字下划线连字符，2-64 位）: {sid!r}")
    platform = src.get("platform")
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"信源 {sid} 平台非法: {platform!r}（可选 {sorted(VALID_PLATFORMS)}）")
    if src.get("tier") not in tiers:
        raise ValueError(f"信源 {sid} 等级非法: {src.get('tier')!r}（可选 {sorted(tiers)}）")
    if src.get("mode", "daily") not in VALID_MODES:
        raise ValueError(f"信源 {sid} 模式非法: {src.get('mode')!r}")
    handle = str(src.get("handle", ""))
    if platform == "x" and not _X_HANDLE_RE.match(handle):
        raise ValueError(f"信源 {sid} 的 X handle 非法（1-15 位字母数字下划线，不含 @）: {handle!r}")
    if platform == "xueqiu" and not _XQ_UID_RE.match(handle):
        raise ValueError(f"信源 {sid} 的雪球 UID 必须是 4-12 位数字: {handle!r}")
    if platform == "cls" and handle != "telegraph":
        raise ValueError(f"信源 {sid} 的财联社 handle 目前只支持 telegraph")
    if platform == "official" and handle not in _OFFICIAL_HANDLES:
        raise ValueError(f"信源 {sid} 的官方源 handle 必须是 {sorted(_OFFICIAL_HANDLES)} 之一: {handle!r}")
    if platform == "truth_social" and not _TS_HANDLE_RE.match(handle):
        raise ValueError(f"信源 {sid} 的 Truth Social handle 非法: {handle!r}")
    if platform == "telegram" and not _TG_HANDLE_RE.match(handle):
        raise ValueError(f"信源 {sid} 的 Telegram 频道名非法（不含 @，3-32 位字母数字下划线）: {handle!r}")
    if platform == "wscn" and not _WSCN_HANDLE_RE.match(handle):
        raise ValueError(f"信源 {sid} 的华尔街见闻频道非法（如 global-channel）: {handle!r}")
    if platform == "jin10" and handle != "flash":
        raise ValueError(f"信源 {sid} 的金十 handle 目前只支持 flash")
    if platform == "rss":
        if not _RSS_URL_RE.match(handle):
            raise ValueError(f"信源 {sid} 的 RSS handle 必须是 http(s) URL: {handle!r}")
        parts = urlsplit(handle)
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() not in ("http", "https") or not host or parts.username or parts.password:
            raise ValueError(f"信源 {sid} 的 RSS URL 格式非法或含凭据: {handle!r}")
        if host.startswith("169.254."):
            raise ValueError(f"信源 {sid} 的 RSS URL 禁止访问链路本地地址: {handle!r}")
    if platform == "manual" and not _MANUAL_HANDLE_RE.match(handle):
        raise ValueError(f"信源 {sid} 的 manual handle 非法: {handle!r}")
    mx = src.get("max_items_per_run", 20)
    if isinstance(mx, bool) or not isinstance(mx, int) or not (1 <= mx <= 200):
        raise ValueError(f"信源 {sid} max_items_per_run 必须是 1-200 的整数: {mx!r}")
    if not isinstance(src.get("sectors", []), list):
        raise ValueError(f"信源 {sid} sectors 必须是列表")


def validate_sources(cfg: dict[str, Any]) -> None:
    for key in ("meta", "tier_definitions", "sources"):
        if key not in cfg:
            raise ValueError(f"rumor_sources 缺少顶层字段: {key}")
    tiers = set(cfg["tier_definitions"].keys())
    seen: set[str] = set()
    for src in cfg["sources"]:
        validate_source(src, tiers)
        if src["id"] in seen:
            raise ValueError(f"信源 id 重复: {src['id']}")
        seen.add(src["id"])


def save_sources(cfg: dict[str, Any], path: str | Path | None = None) -> Path:
    """校验后原子写入：旧文件备份为 .bak -> 写 .tmp -> os.replace。"""
    validate_sources(cfg)
    target = Path(path) if path else DEFAULT_SOURCES_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copyfile(target, target.with_name(target.name + ".bak"))
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, target)
    return target


def upsert_source(cfg: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
    src = dict(src)
    tiers = set(cfg["tier_definitions"].keys())
    sid = src.get("id")
    if sid:
        for i, old in enumerate(cfg["sources"]):
            if old["id"] == sid:
                merged = dict(old)
                merged.update(src)
                validate_source(merged, tiers)
                cfg["sources"][i] = merged
                return merged
    if not src.get("id"):
        src["id"] = f"{src.get('platform', '')}_{src.get('handle', '')}"
    src.setdefault("sectors", [])
    src.setdefault("enabled", True)
    src.setdefault("mode", "daily")
    src.setdefault("max_items_per_run", 20)
    src.setdefault("note", "")
    if not src.get("name"):
        src["name"] = src["id"]
    validate_source(src, tiers)
    cfg["sources"].append(src)
    return src


def delete_source(cfg: dict[str, Any], source_id: str) -> bool:
    before = len(cfg["sources"])
    cfg["sources"] = [s for s in cfg["sources"] if s["id"] != source_id]
    return len(cfg["sources"]) < before


_PRICE_CACHE: dict[str, Any] = {"mtime": None, "db_mtime": None, "path": None, "db_path": None, "ctx": {}, "generated_at": None}


def _stat_mtime(p: Path) -> float | None:
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def load_price_context(path: str | Path | None = None,
                       research_db_path: str | Path | None = None) -> tuple[dict[str, Any], str | None]:
    """只读解析 radar_snapshot.json + research_history.db -> ({code: {price,pct,signal}}, generated_at)；按 mtime 缓存。"""
    import sqlite3

    target = Path(path) if path else RADAR_SNAPSHOT_PATH
    db_target = Path(research_db_path) if research_db_path else RESEARCH_DB_PATH
    mtime = _stat_mtime(target)
    db_mtime = _stat_mtime(db_target)
    if mtime is None and db_mtime is None:
        return {}, None
    if (_PRICE_CACHE["mtime"] == mtime and _PRICE_CACHE["db_mtime"] == db_mtime
            and _PRICE_CACHE["path"] == str(target) and _PRICE_CACHE["db_path"] == str(db_target)):
        return _PRICE_CACHE["ctx"], _PRICE_CACHE["generated_at"]

    ctx: dict[str, Any] = {}
    gen: str | None = None
    if mtime is not None:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for sec in ("equity_etf", "microstructure"):
            for row in data.get(sec) or []:
                code = row.get("code")
                if code:
                    ctx[code] = {"price": row.get("price"), "pct": row.get("pct"), "signal": row.get("signal")}
        for row in (data.get("bond_etf") or {}).get("rows") or []:
            code = row.get("code")
            if code:
                ctx.setdefault(code, {"price": row.get("price"), "pct": row.get("pct"), "signal": row.get("signal")})
        risk_locks = data.get("risk_locks") or {}
        for row in risk_locks.get("l2") or []:
            code = row.get("code")
            if code:
                ctx.setdefault(code, {"price": row.get("price"), "pct": row.get("pct"), "signal": row.get("action")})
        for row in risk_locks.get("l1_alerts") or []:
            code = row.get("code")
            if code:
                ctx.setdefault(code, {"price": row.get("price"), "pct": row.get("pct"), "signal": row.get("reason")})
        for row in (data.get("macro") or {}).get("rows") or []:
            secid = row.get("secid")
            if secid:
                try:
                    code = _norm_any_code(secid)
                except ValueError:
                    continue
                ctx.setdefault(code, {"price": row.get("price"), "pct": row.get("pct"), "signal": None})
        gen = (data.get("meta") or {}).get("generated_at")

    if db_mtime is not None:
        try:
            conn = sqlite3.connect(f"file:{db_target.resolve().as_posix()}?mode=ro", uri=True, timeout=2)
            conn.row_factory = sqlite3.Row
            try:
                latest_d = conn.execute("SELECT MAX(snap_date) FROM daily_snapshots").fetchone()[0]
                if latest_d:
                    for r in conn.execute(
                        "SELECT code, price, pct, signal, updated_at FROM daily_snapshots WHERE snap_date=?",
                        (latest_d,),
                    ):
                        ctx.setdefault(r["code"], {"price": r["price"], "pct": r["pct"], "signal": r["signal"]})
                        if gen is None and r["updated_at"]:
                            gen = str(r["updated_at"])
                latest_m = conn.execute("SELECT MAX(snap_date) FROM macro_history").fetchone()[0]
                if latest_m:
                    for r in conn.execute(
                        "SELECT secid, price, pct, updated_at FROM macro_history WHERE snap_date=?",
                        (latest_m,),
                    ):
                        try:
                            code = _norm_any_code(r["secid"])
                        except ValueError:
                            continue
                        ctx.setdefault(code, {"price": r["price"], "pct": r["pct"], "signal": None})
                        if gen is None and r["updated_at"]:
                            gen = str(r["updated_at"])
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    _PRICE_CACHE.update(mtime=mtime, db_mtime=db_mtime, path=str(target), db_path=str(db_target),
                        ctx=ctx, generated_at=gen)
    return ctx, gen


# --------------------------------------------------------------------------- entity index
@dataclass
class AliasEntry:
    code: str
    name: str
    bucket: str
    alias: str
    pattern: re.Pattern


@dataclass
class EntityIndex:
    entries: list[AliasEntry] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    buckets: dict[str, str] = field(default_factory=dict)
    sector_keywords: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


_NAME_SUFFIX_RE = re.compile(r"[-－](?:W|U|SW|WR|S|B)+$", re.IGNORECASE)
_ASCII_RE = re.compile(r"^[\x00-\x7f]+$")


def _compile_alias(alias: str) -> re.Pattern | None:
    alias = alias.strip()
    if not alias:
        return None
    if _ASCII_RE.match(alias):
        flags = 0 if (alias.isupper() and len(alias) <= 5) else (re.IGNORECASE if len(alias) >= 4 else 0)
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])", flags)
    if len(alias) < 2:
        return None
    return re.compile(re.escape(alias))


def _norm_any_code(raw: str) -> str:
    raw = str(raw).strip()
    if re.match(r"^(105|106|100|101|102|112|124|171|220)\.", raw):
        return raw.upper()
    return normalize_code(raw)


def build_entity_index(sources_cfg: dict[str, Any], portfolio_cfg: Any = "auto") -> EntityIndex:
    idx = EntityIndex(sector_keywords=dict(sources_cfg.get("sector_keywords") or {}))
    pcfg: dict[str, Any] = {}
    if portfolio_cfg == "auto":
        try:
            pcfg = load_portfolio_config()
        except Exception as exc:  # 只读依赖，失败降级
            idx.warnings.append(f"portfolio_config 读取失败，已降级为仅自定义别名: {exc}")
    elif isinstance(portfolio_cfg, dict):
        pcfg = portfolio_cfg

    members: dict[str, tuple[str, str]] = {}  # code -> (name, bucket)

    def add(code_raw: str, name: str, bucket: str) -> None:
        try:
            code = _norm_any_code(code_raw)
        except ValueError:
            return
        old = members.get(code)
        if old is None or BUCKET_PRIORITY[bucket] < BUCKET_PRIORITY[old[1]]:
            members[code] = (name or (old[0] if old else code), bucket)
        elif old and not old[0] and name:
            members[code] = (name, old[1])

    for it in pcfg.get("l2_contracts") or []:
        add(it["code"], it.get("name", ""), "L2")
    for it in pcfg.get("l1_holdings") or []:
        add(it["code"], it.get("name", ""), "L1")
    for it in pcfg.get("watchlist") or []:
        add(it["code"], it.get("name", ""), "WATCHLIST")
    for it in pcfg.get("core_universe") or []:
        add(it["code"], it.get("name", ""), "CORE")
    for etf_code, info in (pcfg.get("etf_penetration") or {}).items():
        add(etf_code, info.get("name", ""), "CORE")
        for comp in info.get("top_components") or []:
            add(comp["code"], comp.get("name", ""), "CORE")
    for it in (pcfg.get("bond_etf_matrix") or {}).get("etfs") or []:
        add(it["code"], it.get("name", ""), "CORE")
    for it in pcfg.get("global_macro_anchors") or []:
        add(it["secid"], it.get("name", ""), "MACRO")

    aliases: dict[str, set[str]] = {}

    def add_alias(code: str, alias: str) -> None:
        if alias and alias.strip():
            aliases.setdefault(code, set()).add(alias.strip())

    for code, (name, _b) in members.items():
        if name:
            add_alias(code, name)
            stripped = _NAME_SUFFIX_RE.sub("", name)
            if stripped != name:
                add_alias(code, stripped)
        if code.startswith(("sh", "sz")):
            add_alias(code, code[2:])
        elif code.startswith("hk"):
            add_alias(code, code[2:])
        elif code.startswith(("105.", "106.")):
            add_alias(code, code.split(".", 1)[1])

    for code_raw, als in (sources_cfg.get("custom_entity_aliases") or {}).items():
        try:
            code = _norm_any_code(code_raw)
        except ValueError:
            idx.warnings.append(f"自定义别名代码无法识别，已忽略: {code_raw}")
            continue
        if code not in members:
            members[code] = (als[0] if als else code, "MARKET")
        for a in als:
            add_alias(code, a)

    for code, (name, bucket) in members.items():
        idx.names[code] = name
        idx.buckets[code] = bucket
        for alias in sorted(aliases.get(code, ())):
            pat = _compile_alias(alias)
            if pat is not None:
                idx.entries.append(AliasEntry(code, name, bucket, alias, pat))
    return idx
