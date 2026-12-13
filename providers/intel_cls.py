"""财联社电报适配器（标准库 urllib；sign = md5(sha1(sorted query)))。"""

from __future__ import annotations

import hashlib
import math
import time
import urllib.parse
from typing import Any

from intel_config import normalize_code
from providers import intel_base
from providers.intel_base import (AuthRequired, FetchResult, IntelRecord, RateLimited, from_unix,
                                  http_get_json, jitter_sleep)

ROLL_URL = "https://www.cls.cn/v1/roll/get_roll_list"
CACHE_URL = "https://www.cls.cn/api/cache"
CLS_HEADERS = {"User-Agent": intel_base.DEFAULT_UA, "Referer": "https://www.cls.cn/telegraph",
               "Accept": "application/json, text/plain, */*"}
_LEVEL_BOOST = {"A": 100, "B": 60}
_CODE_KEYS = ("StockID", "stock_id", "secu_code", "code", "symbol")
_NAME_KEYS = ("name", "secu_name", "StockName", "stock_name")


def cls_sign(params: dict[str, Any]) -> str:
    query = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.md5(hashlib.sha1(query.encode("utf-8")).hexdigest().encode("utf-8")).hexdigest()


def build_roll_params(last_time: int, rn: int = 20) -> dict[str, str]:
    p = {"app": "CailianpressWeb", "category": "", "last_time": str(int(last_time)), "os": "web",
         "refresh_type": "1", "rn": str(rn), "sv": "8.4.6"}
    p["sign"] = cls_sign(p)
    return p


def build_cache_params() -> dict[str, str]:
    p = {"app": "CailianpressWeb", "name": "telegraph", "os": "web", "sv": "8.4.6"}
    p["sign"] = cls_sign(p)
    return p


def _parse_stock_list(raw: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not isinstance(raw, list):
        return out
    for el in raw:
        if not isinstance(el, dict):
            continue
        code_raw = next((el[k] for k in _CODE_KEYS if el.get(k)), None)
        if not code_raw:
            continue
        try:
            code = normalize_code(str(code_raw))
        except ValueError:
            continue
        name = next((str(el[k]) for k in _NAME_KEYS if el.get(k)), "")
        out.append((code, name))
    return out


def parse_cls_item(raw: dict[str, Any], source_id: str) -> IntelRecord | None:
    if raw.get("is_ad"):
        return None
    text = (raw.get("content") or raw.get("brief") or "").strip()
    if not text or raw.get("id") is None or not raw.get("ctime"):
        return None
    subjects = [s.get("subject_name") for s in (raw.get("subjects") or []) if isinstance(s, dict) and s.get("subject_name")]
    media: list[str] = []
    for key in ("imgs", "images", "img"):
        v = raw.get(key)
        if isinstance(v, str) and v:
            media.append(v)
        elif isinstance(v, list):
            media += [x for x in v if isinstance(x, str) and x]
    level = raw.get("level") or ""
    return IntelRecord(
        platform="cls", source_id=source_id, external_id=str(raw["id"]), author_name="财联社电报",
        published_at=from_unix(raw["ctime"]), title=(raw.get("title") or "").strip(), raw_text=text,
        url=f"https://www.cls.cn/detail/{raw['id']}", media_urls=media,
        metrics={"level": level, "reading_num": raw.get("reading_num"), "comment_num": raw.get("comment_num"),
                 "share_num": raw.get("share_num"), "subjects": subjects},
        native_symbols=_parse_stock_list(raw.get("stock_list")), boost=_LEVEL_BOOST.get(level, 0))


def _fetch_page(last_time: int, opener: Any) -> list[dict[str, Any]]:
    url = ROLL_URL + "?" + urllib.parse.urlencode(build_roll_params(last_time))
    d = http_get_json(url, CLS_HEADERS, opener=opener)
    if not isinstance(d, dict) or d.get("errno") not in (0, None) or not isinstance(d.get("data"), dict):
        raise ValueError(f"财联社 roll 接口异常: errno={d.get('errno') if isinstance(d, dict) else '?'}")
    return d["data"].get("roll_data") or []


def _fetch_cache(opener: Any) -> list[dict[str, Any]]:
    url = CACHE_URL + "?" + urllib.parse.urlencode(build_cache_params())
    d = http_get_json(url, CLS_HEADERS, opener=opener)
    if not isinstance(d, dict) or not isinstance(d.get("data"), dict):
        raise ValueError("财联社 cache 接口异常")
    return d["data"].get("roll_data") or []


def fetch_cls(source_cfg: dict[str, Any], cursor: str | None, *, lookback_hours: float = 24,
              opener: Any = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    max_items = int(source_cfg.get("max_items_per_run", 80))
    pages = min(5, math.ceil(max_items / 20))
    only_red = bool(source_cfg.get("only_red_or_important"))
    cur_ts = int(cursor) if cursor and str(cursor).isdigit() else None
    floor_ts = None if cur_ts else int(time.time() - lookback_hours * 3600)
    records: list[IntelRecord] = []
    max_ctime = cur_ts or 0
    last_time = int(time.time())
    used_cache = False
    try:
        for page in range(pages):
            try:
                batch = _fetch_page(last_time, opener)
            except (ValueError, OSError) as exc:
                if page > 0:
                    raise
                batch = _fetch_cache(opener)  # 备用端点只抓一次
                if not batch:
                    raise ValueError(f"roll 与 cache 端点均无数据（{exc}）")
                used_cache = True
            if not batch:
                break
            stop = False
            non_top_ctimes: list[int] = []
            for raw in batch:
                ct = int(raw.get("ctime") or 0)
                is_top = bool(raw.get("is_top"))
                if not is_top and ct:
                    non_top_ctimes.append(ct)
                if (cur_ts and ct <= cur_ts) or (floor_ts and ct < floor_ts):
                    if not is_top:
                        stop = True
                    continue
                if len(records) >= max_items:
                    stop = True
                    break
                max_ctime = max(max_ctime, ct)
                if only_red and raw.get("level") not in ("A", "B"):
                    continue
                rec = parse_cls_item(raw, sid)
                if rec:
                    records.append(rec)
            if stop or used_cache:
                break
            next_last = min(non_top_ctimes) if non_top_ctimes else min(int(r.get("ctime") or last_time) for r in batch)
            if next_last >= last_time:
                break
            last_time = next_last
            if page + 1 < pages:
                jitter_sleep(1.0, 2.0)
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"财联社拉取失败: {exc}", elapsed_s=time.time() - t0)
    new_cursor = str(max_ctime) if max_ctime else cursor
    status = "OK" if records else "EMPTY"
    return FetchResult(sid, status, records, new_cursor, f"{len(records)} 条", time.time() - t0)
