"""StreetWire 采集总控：选源 → 熔断判断 → 各平台采集 → 清洗/去重/实体匹配 → 入库 → 审计汇总。"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, Callable

import intel_cleaner as cleaner
import intel_config as config
import intel_store as store
from providers import (intel_browser, intel_cls, intel_flash, intel_official,
                       intel_rss, intel_telegram, intel_truth_social, intel_x, intel_xueqiu)
from providers.intel_base import FetchResult, IntelRecord, jitter_sleep

PW_MISSING_MSG = "未安装 playwright：python -m pip install playwright"


def _record_to_item(rec: IntelRecord, *, text: str, title: str, lang: str, tier: str, tier_weight: float,
                    hits: list, sectors: list[str], chash: str, shash: int | None, now_iso: str) -> dict[str, Any]:
    best = cleaner.best_bucket_of(hits)
    syms = [{"code": h.code, "name": h.name, "bucket": h.bucket, "keyword": h.keyword,
             "display": config.format_symbol(h.name, h.code)} for h in hits]
    return {
        "item_uid": rec.item_uid, "source_id": rec.source_id, "platform": rec.platform,
        "author_name": rec.author_name or "", "source_tier": tier, "published_at": rec.published_at,
        "fetched_at": now_iso, "title": title, "raw_text": rec.raw_text, "clean_text": text, "url": rec.url,
        "media_urls_json": json.dumps(rec.media_urls, ensure_ascii=False),
        "metrics_json": json.dumps(rec.metrics, ensure_ascii=False, default=str),
        "content_hash": chash, "simhash": cleaner.simhash_hex(shash) if shash is not None else None,
        "dup_of_id": None, "matched_symbols_json": json.dumps(syms, ensure_ascii=False),
        "matched_sectors_json": json.dumps(sectors, ensure_ascii=False), "tier_weight": tier_weight,
        "boost": rec.boost, "best_bucket": best, "has_sector": 1 if sectors else 0,
        "importance_score": cleaner.compute_importance(tier_weight, best, bool(sectors), 1, rec.boost),
        "llm_status": "pending", "lang": lang, "_syms": syms,
    }


def ingest_records(conn, records: list[IntelRecord], source_cfg: dict[str, Any], tier_weight: float,
                   index: config.EntityIndex, meta: dict[str, Any]) -> dict[str, int]:
    window_h = float(meta.get("simhash_window_hours", 48))
    max_dist = int(meta.get("simhash_max_distance", 6))
    since = store.hours_ago_iso(window_h)
    now_iso = store.now_cn_iso()
    counts = {"new": 0, "dup_folded": 0, "existing": 0}
    for rec in records:
        if conn.execute("SELECT 1 FROM intel_items WHERE item_uid=?", (rec.item_uid,)).fetchone():
            counts["existing"] += 1
            continue
        text = cleaner.normalize_text(rec.raw_text)
        title = cleaner.normalize_text(rec.title)
        if not text and not title:
            continue
        if title and (text.startswith(f"【{title}】") or title in text[: len(title) + 4]):
            body = text
        else:
            body = (title + "\n" + text) if title else text
        chash = cleaner.content_hash(body)
        shash = cleaner.simhash64(body)
        lang = cleaner.detect_language(body)
        hits = cleaner.match_entities(body, index, rec.native_symbols)
        sectors = cleaner.match_sectors(body, index)
        item = _record_to_item(rec, text=text, title=title, lang=lang, tier=source_cfg["tier"], tier_weight=tier_weight,
                               hits=hits, sectors=sectors, chash=chash, shash=shash, now_iso=now_iso)
        syms = item.pop("_syms")
        master = store.find_by_hash(conn, chash, since)
        if master is None and shash is not None:
            master = store.find_near_dup(
                conn, shash, since, max_dist,
                source_id=rec.source_id, platform=rec.platform,
                published_at=rec.published_at, window_hours=window_h,
                symbol_codes={h.code for h in hits},
            )
        item["dup_of_id"] = master
        new_id = store.insert_item(conn, item)
        if new_id is None:
            counts["existing"] += 1
            continue
        store.insert_symbols(conn, new_id, syms)
        if master is not None:
            store.update_cluster(conn, master)
            counts["dup_folded"] += 1
        else:
            counts["new"] += 1
    return counts


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def run_fetch(*, platform: str | None = None, source_id: str | None = None, include_on_demand: bool = False,
              force: bool = False, trigger: str = "cli", headless: bool | None = None,
              progress: Callable[[dict[str, Any]], None] | None = None, db_path: Any = None,
              sources_path: Any = None, portfolio_cfg: Any = "auto") -> dict[str, Any]:
    cfg = config.load_sources(sources_path)
    meta = cfg.get("meta", {})
    tier_w = {k: float(v.get("weight", 0)) for k, v in cfg["tier_definitions"].items()}
    index = config.build_entity_index(cfg, portfolio_cfg)
    cooldown_min = float(meta.get("rate_limit_cooldown_minutes", 60))
    lookback = float(meta.get("default_lookback_hours", 24))
    if headless is None:
        headless = bool(meta.get("browser_headless", True))
    notify = progress or (lambda _e: None)

    store.init_db(db_path)
    sources_by_id = {s["id"]: s for s in cfg["sources"]}
    results: list[dict[str, Any]] = []
    t_run = time.time()

    with store.get_connection(db_path) as conn:
        store.sync_sources(conn, cfg)
        states = store.get_source_states(conn)
        run_id = store.start_run(conn, trigger, platform or ("source:" + source_id if source_id else "all"))
        conn.commit()

        # ---- 选源
        if source_id:
            chosen = [sources_by_id[source_id]] if source_id in sources_by_id else []
            if not chosen:
                raise ValueError(f"未知信源: {source_id}")
        else:
            chosen = [s for s in cfg["sources"] if s.get("enabled", True)
                      and (include_on_demand or s.get("mode", "daily") == "daily")]
        if platform:
            chosen = [s for s in chosen if s["platform"] == platform]
        total = len(chosen)
        done = 0

        def finish(src: dict[str, Any], fr: FetchResult) -> None:
            nonlocal done
            counts = {"new": 0, "dup_folded": 0, "existing": 0}
            if fr.records:
                counts = ingest_records(conn, fr.records, src, tier_w.get(src["tier"], 0), index, meta)
            store.update_source_state(conn, src["id"], fr.status, fr.new_cursor, fr.message)
            conn.commit()
            done += 1
            row = {"source_id": src["id"], "platform": src["platform"], "status": fr.status,
                   "fetched": len(fr.records), **counts, "elapsed_s": round(fr.elapsed_s, 2), "message": fr.message}
            results.append(row)
            notify({"event": "done", "source_id": src["id"], "done": done, "total": total, "status": fr.status})

        # ---- 熔断/停用跳过
        runnable: list[dict[str, Any]] = []
        for src in chosen:
            st = states.get(src["id"]) or {}
            if not src.get("enabled", True):
                finish(src, FetchResult(src["id"], "SKIPPED", message="信源已停用"))
                continue
            if not force and st.get("circuit_state") == "TRIPPED_AUTH":
                finish(src, FetchResult(src["id"], "SKIPPED", message="熔断中，需 login 或 reset"))
                continue
            if not force and st.get("circuit_state") == "TRIPPED_RATE_LIMIT":
                last = _parse_iso(st.get("last_fetched_at"))
                if last and (datetime.now(last.tzinfo) - last).total_seconds() < cooldown_min * 60:
                    finish(src, FetchResult(src["id"], "SKIPPED", message=f"限流冷却中（{cooldown_min:.0f} 分钟）"))
                    continue
            runnable.append(src)

        def safe(fn: Callable[[], FetchResult], src: dict[str, Any]) -> FetchResult:
            try:
                return fn()
            except Exception as exc:
                return FetchResult(src["id"], "ERROR", message=f"{type(exc).__name__}: {exc}")

        # ---- 财联社 & 全部标准库直连信源（官方公告/Fed/SEC、Truth Social、WSCN、Jin10、Telegram、RSS）
        http_dispatch = {
            "cls": lambda s, c: intel_cls.fetch_cls(s, c, lookback_hours=lookback),
            "official": lambda s, c: intel_official.fetch_official(s, c, lookback_hours=lookback, portfolio_cfg=portfolio_cfg),
            "truth_social": lambda s, c: intel_truth_social.fetch_truth_social(s, c),
            "telegram": lambda s, c: intel_telegram.fetch_telegram(s, c),
            "wscn": lambda s, c: intel_flash.fetch_wscn(s, c),
            "jin10": lambda s, c: intel_flash.fetch_jin10(s, c),
            "rss": lambda s, c: intel_rss.fetch_rss(s, c),
        }
        for src in [s for s in runnable if s["platform"] in http_dispatch]:
            notify({"event": "start", "source_id": src["id"], "done": done, "total": total})
            cur = (states.get(src["id"]) or {}).get("last_cursor")
            fn = http_dispatch[src["platform"]]
            finish(src, safe(lambda f=fn, s=src, c=cur: f(s, c), src))

        for src in [s for s in runnable if s["platform"] == "manual"]:
            finish(src, FetchResult(src["id"], "SKIPPED", message="人工投喂收件箱不参与自动拉取"))

        # ---- 雪球快路径
        need_browser_xq: list[dict[str, Any]] = []
        xq_runnable = [s for s in runnable if s["platform"] == "xueqiu"]
        for xi, src in enumerate(xq_runnable):
            if xi > 0:
                jitter_sleep(2, 4)
            notify({"event": "start", "source_id": src["id"], "done": done, "total": total})
            cur = (states.get(src["id"]) or {}).get("last_cursor")
            try:
                fr = intel_xueqiu.fetch_xueqiu_fast(src, cur)
            except Exception as exc:
                fr = FetchResult(src["id"], "ERROR", message=f"{type(exc).__name__}: {exc}")
            if fr is None:
                need_browser_xq.append(src)
            else:
                finish(src, fr)

        # ---- 需要浏览器的源
        x_sources = [s for s in runnable if s["platform"] == "x"]
        browser_targets = x_sources + need_browser_xq
        if browser_targets:
            if not intel_browser.playwright_available():
                for src in browser_targets:
                    finish(src, FetchResult(src["id"], "SKIPPED", message=PW_MISSING_MSG))
            else:
                try:
                    profile = config.STREETWIRE_DIR / meta.get("browser_profile_dir", "secrets/browser_profile")

                    def browser_prog(ev: dict[str, Any]) -> None:
                        notify({"event": ev.get("event", "start"), "source_id": ev.get("source_id"),
                                "done": done, "total": total})

                    with intel_browser.BrowserSession(profile, channel=meta.get("browser_channel", "chrome"),
                                                      headless=headless, minimized=(not headless)) as sess:
                        if x_sources:
                            intel_x.fetch_x_sources(x_sources, states, sess, progress=browser_prog, on_result=finish)
                        if need_browser_xq:
                            intel_xueqiu.fetch_xueqiu_browser(need_browser_xq, states, sess,
                                                              progress=browser_prog, on_result=finish)
                except Exception as exc:
                    handled = {r["source_id"] for r in results}
                    for src in browser_targets:
                        if src["id"] not in handled:
                            finish(src, FetchResult(src["id"], "ERROR", message=f"浏览器会话失败: {exc}"))

        bad = [r for r in results if r["status"] in ("ERROR", "WARN") or r["status"].startswith("TRIPPED_")]
        status = "PARTIAL" if bad else "OK"
        totals = {k: sum(r[k] for r in results) for k in ("fetched", "new", "dup_folded", "existing")}
        summary = {"run_id": run_id, "status": status, "sources": results, "totals": totals,
                   "elapsed_s": round(time.time() - t_run, 2)}
        store.finish_run(conn, run_id, status, summary)
        conn.commit()
    return summary
