"""国内快讯互补适配器：华尔街见闻（WSCN）7x24 快讯 + 金十数据（Jin10）快讯。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from intel_cleaner import normalize_text
from intel_config import normalize_code
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited,
                                  from_unix, http_get_json, to_cn_iso)

TZ_CN = timezone(timedelta(hours=8))
WSCN_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
WSCN_HEADERS = {"User-Agent": DEFAULT_UA, "Referer": "https://wallstreetcn.com/live/global"}

JIN10_URL = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
JIN10_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Referer": "https://www.jin10.com/",
    "x-app-id": "bVBF4FyRTn5NJF5n",
    "x-version": "1.0.0",
}


def _wscn_symbols(raw_syms: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not isinstance(raw_syms, list):
        return out
    for s in raw_syms:
        if not isinstance(s, dict):
            continue
        key = str(s.get("key") or s.get("symbol") or "").strip()
        name = str(s.get("name") or "").strip()
        if not key:
            continue
        try:
            code = normalize_code(key.split(".")[0] if key.endswith((".SS", ".SZ")) else key)
            out.append((code, name or code))
        except ValueError:
            continue
    return out


def fetch_wscn(source_cfg: dict[str, Any], cursor: str | None, *, opener: Any = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    channel = source_cfg.get("handle") or "global-channel"
    limit = min(50, max(1, int(source_cfg.get("max_items_per_run", 30))))
    url = f"{WSCN_URL}?channel={channel}&client=pc&limit={limit}"
    try:
        payload = http_get_json(url, WSCN_HEADERS, timeout=10, opener=opener)
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"华尔街见闻拉取失败: {exc}", elapsed_s=time.time() - t0)

    items = ((payload or {}).get("data") or {}).get("items")
    if not isinstance(items, list):
        return FetchResult(sid, "ERROR", message="华尔街见闻响应缺少 data.items", elapsed_s=time.time() - t0)

    cur_val = int(cursor) if cursor and str(cursor).isdigit() else None
    use_ts_cur = cur_val is not None and cur_val >= 1_000_000_000
    records: list[IntelRecord] = []
    max_id = cur_val if (cur_val is not None and not use_ts_cur) else 0
    for it in items:
        if not isinstance(it, dict) or it.get("id") is None:
            continue
        jid = int(it["id"])
        ts = int(it.get("display_time") or 0)
        if use_ts_cur and ts <= cur_val:
            continue
        if cur_val is not None and not use_ts_cur and jid <= cur_val:
            continue
        max_id = max(max_id, jid)
        title = normalize_text(it.get("title") or "")
        body = normalize_text(it.get("content_text") or it.get("content") or "")
        if not body and not title:
            continue
        if title and body and not body.startswith(f"【{title}】"):
            raw_text = f"【{title}】{body}"
        else:
            raw_text = body or title
        score = int(it.get("score") or 0)
        boost = 100.0 if score >= 3 else (60.0 if score >= 2 else 0.0)
        imgs = [str(u) for u in (it.get("images") or []) if isinstance(u, str) and u.startswith("http")]
        records.append(IntelRecord(
            platform="wscn",
            source_id=sid,
            external_id=str(jid),
            author_name=source_cfg.get("name") or "华尔街见闻",
            published_at=from_unix(ts) if ts else from_unix(time.time()),
            title=title,
            raw_text=raw_text,
            url=str(it.get("uri") or f"https://wallstreetcn.com/live/global/{jid}"),
            media_urls=imgs,
            metrics={"score": score, "comment_count": it.get("comment_count")},
            native_symbols=_wscn_symbols(it.get("symbols")),
            boost=boost,
        ))
    new_cursor = str(max_id) if max_id else cursor
    return FetchResult(sid, "OK" if records else "EMPTY", records, new_cursor, f"{len(records)} 条", time.time() - t0)


def fetch_jin10(source_cfg: dict[str, Any], cursor: str | None, *, opener: Any = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    max_items = int(source_cfg.get("max_items_per_run", 30))
    try:
        payload = http_get_json(JIN10_URL, JIN10_HEADERS, timeout=10, opener=opener)
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"金十数据拉取失败: {exc}", elapsed_s=time.time() - t0)

    items = (payload or {}).get("data")
    if not isinstance(items, list):
        return FetchResult(sid, "ERROR", message="金十数据响应缺少 data 列表", elapsed_s=time.time() - t0)

    records: list[IntelRecord] = []
    max_id = cursor or ""
    for it in items:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        jid = str(it["id"])
        if cursor and jid <= str(cursor):
            continue
        data = it.get("data") or {}
        if data.get("lock"):  # 跳过 VIP 锁定内容
            continue
        content = normalize_text(data.get("content") or "")
        title = normalize_text(data.get("title") or "")
        if not content and not title:
            continue
        if len(records) >= max_items:
            break
        if jid > max_id:
            max_id = jid
        t_str = str(it.get("time") or "").strip()
        try:
            pub = to_cn_iso(datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_CN))
        except ValueError:
            pub = to_cn_iso(datetime.now(TZ_CN))
        pic = data.get("pic")
        media = [str(pic)] if isinstance(pic, str) and pic.startswith("http") else []
        imp = int(it.get("important") or 0)
        records.append(IntelRecord(
            platform="jin10",
            source_id=sid,
            external_id=jid,
            author_name=source_cfg.get("name") or "金十数据",
            published_at=pub,
            title=title,
            raw_text=content or title,
            url=str(data.get("source_link") or f"https://flash.jin10.com/detail/{jid}"),
            media_urls=media,
            metrics={"important": imp, "type": it.get("type")},
            boost=80.0 if imp else 0.0,
        ))
    new_cursor = max_id or cursor
    return FetchResult(sid, "OK" if records else "EMPTY", records, new_cursor, f"{len(records)} 条", time.time() - t0)
