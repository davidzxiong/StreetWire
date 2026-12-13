"""Truth Social 适配器：Mastodon v1 API 主通道 + trumpstruth.org RSS 降级兜底。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from intel_cleaner import normalize_text
from providers import intel_rss
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited,
                                  http_get_json, to_cn_iso)

KNOWN_ACCOUNTS = {"realDonaldTrump": "107780257626128497"}
DEFAULT_FALLBACK_RSS = {"realDonaldTrump": "https://trumpstruth.org/feed"}
TS_HEADERS = {"User-Agent": DEFAULT_UA, "Accept": "application/json, */*"}


def _boost(favs: Any) -> float:
    try:
        n = int(favs or 0)
    except (TypeError, ValueError):
        return 0.0
    return 100.0 if n >= 20000 else 60.0 if n >= 5000 else 30.0 if n >= 1000 else 0.0


def parse_truth_statuses(statuses: Any, source_cfg: dict[str, Any],
                         cursor: str | None) -> tuple[list[IntelRecord], str | None]:
    if not isinstance(statuses, list):
        raise ValueError("Truth Social 返回格式非列表")
    sid = source_cfg["id"]
    handle = source_cfg["handle"]
    max_items = int(source_cfg.get("max_items_per_run", 20))
    rows = [s for s in statuses if isinstance(s, dict) and s.get("id")]
    if cursor and str(cursor).isdigit():
        rows = [s for s in rows if int(s["id"]) > int(cursor)]
    rows.sort(key=lambda s: int(s["id"]), reverse=True)
    rows = rows[:max_items]

    records: list[IntelRecord] = []
    for s in rows:
        reblog = s.get("reblog") if isinstance(s.get("reblog"), dict) else None
        target = reblog or s
        text = normalize_text(target.get("content") or "")
        if reblog:
            acct = ((reblog.get("account") or {}).get("acct") or "").strip()
            text = f"RT @{acct}: {text}" if acct else f"RT: {text}"
        if not text:
            continue
        created_raw = str(s.get("created_at") or "").replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(created_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            pub = to_cn_iso(dt)
        except ValueError:
            pub = to_cn_iso(datetime.now(timezone.utc))
        acc = s.get("account") or {}
        dname = acc.get("display_name") or source_cfg.get("name") or handle
        media = [m.get("url") or m.get("preview_url") for m in (target.get("media_attachments") or [])
                 if isinstance(m, dict) and (m.get("url") or m.get("preview_url"))]
        records.append(IntelRecord(
            platform="truth_social",
            source_id=sid,
            external_id=str(s["id"]),
            author_name=f"{dname} (@{handle})",
            published_at=pub,
            title="",
            raw_text=text,
            url=str(s.get("url") or f"https://truthsocial.com/@{handle}/posts/{s['id']}"),
            media_urls=[str(u) for u in media],
            metrics={
                "favourites_count": s.get("favourites_count"),
                "reblogs_count": s.get("reblogs_count"),
                "replies_count": s.get("replies_count"),
            },
            boost=_boost(s.get("favourites_count")),
        ))
    new_cursor = str(max(int(s["id"]) for s in rows)) if rows else cursor
    return records, new_cursor


def fetch_truth_social(source_cfg: dict[str, Any], cursor: str | None, *, opener: Any = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    handle = source_cfg["handle"]
    limit = min(40, max(1, int(source_cfg.get("max_items_per_run", 20))))
    try:
        acct_id = source_cfg.get("account_id") or KNOWN_ACCOUNTS.get(handle)
        if not acct_id:
            acc = http_get_json(f"https://truthsocial.com/api/v1/accounts/lookup?acct={handle}",
                                TS_HEADERS, timeout=10, opener=opener)
            acct_id = str((acc or {}).get("id") or "")
            if not acct_id:
                raise ValueError(f"Truth Social 未找到账号: {handle}")
        url = f"https://truthsocial.com/api/v1/accounts/{acct_id}/statuses?limit={limit}&exclude_replies=true"
        statuses = http_get_json(url, TS_HEADERS, timeout=10, opener=opener)
        recs, nc = parse_truth_statuses(statuses, source_cfg, cursor)
        return FetchResult(sid, "OK" if recs else "EMPTY", recs, nc, f"{len(recs)} 条", time.time() - t0)
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        fb = source_cfg.get("fallback_rss") or DEFAULT_FALLBACK_RSS.get(handle)
        if fb:
            rss_cursor = cursor if (cursor and not str(cursor).isdigit()) else None
            fr = intel_rss.fetch_rss(source_cfg, rss_cursor, opener=opener,
                                     platform_override="truth_social", url_override=fb)
            if fr.status in ("OK", "EMPTY"):
                fr.message = f"{fr.message}（RSS 兜底）"
                return fr
        return FetchResult(sid, "ERROR", message=f"Truth Social 拉取失败: {exc}", elapsed_s=time.time() - t0)
