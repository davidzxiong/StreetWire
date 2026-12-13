"""通用 RSS 2.0 / Atom 适配器（零第三方依赖；复用于 Fed、TruthSocial 兜底、产业媒体与 WeWe-RSS）。"""

from __future__ import annotations

import email.utils
import hashlib
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

from intel_cleaner import normalize_text
from intel_config import sanitize_url
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited,
                                  http_get_text, to_cn_iso)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(el: ET.Element, *names: str) -> str:
    for name in names:
        want = name.lower()
        for ch in el:
            if _local(ch.tag) == want:
                inner = "".join(ch.itertext()).strip()
                if inner:
                    return inner
    return ""


def _parse_dt(raw: str) -> tuple[str, bool]:
    s = (raw or "").strip()
    if not s:
        return to_cn_iso(datetime.now(timezone.utc)), False
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return to_cn_iso(dt), True
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return to_cn_iso(dt), True
    except ValueError:
        return to_cn_iso(datetime.now(timezone.utc)), False


def _atom_link(entry: ET.Element) -> str:
    for ch in entry:
        if _local(ch.tag) == "link":
            href = (ch.attrib.get("href") or "").strip()
            rel = (ch.attrib.get("rel") or "alternate").lower()
            if href and rel in ("alternate", ""):
                return href
            if href:
                return href
    return _child_text(entry, "link")


def _media_enclosures(item: ET.Element) -> list[str]:
    urls: list[str] = []
    for ch in item:
        loc = _local(ch.tag)
        if loc in ("enclosure", "content", "thumbnail"):
            url = (ch.attrib.get("url") or "").strip()
            mtype = (ch.attrib.get("type") or "").lower()
            if url.startswith(("http://", "https://")) and (not mtype or mtype.startswith("image/")):
                urls.append(url)
    return list(dict.fromkeys(urls))


def parse_rss_xml(xml_text: str, *, platform: str = "rss", source_id: str = "", author_name: str = "",
                  max_items: int = 20, default_boost: float = 0) -> list[IntelRecord]:
    cleaned = (xml_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("RSS 响应为空")
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise ValueError(f"RSS XML 解析失败: {exc}") from exc

    rtag = _local(root.tag)
    if rtag == "rss":
        ch = next((c for c in root if _local(c.tag) == "channel"), root)
        feed_title = _child_text(ch, "title")
        nodes = [c for c in ch if _local(c.tag) == "item"]
    elif rtag == "feed":
        feed_title = _child_text(root, "title")
        nodes = [c for c in root if _local(c.tag) == "entry"]
    else:
        feed_title = _child_text(root, "title")
        nodes = [el for el in root.iter() if _local(el.tag) in ("item", "entry")]

    records: list[IntelRecord] = []
    for node in nodes:
        title = normalize_text(_child_text(node, "title"))
        raw_link = _atom_link(node) if _local(node.tag) == "entry" else _child_text(node, "link")
        link = sanitize_url(raw_link)
        guid = _child_text(node, "guid", "id") or link or title
        body_raw = _child_text(node, "encoded", "content", "description", "summary")
        body = normalize_text(body_raw) or title
        if len(body) > 4000:
            body = body[:4000] + "..."
        if not body and not title:
            continue
        pub, date_valid = _parse_dt(_child_text(node, "pubDate", "published", "updated", "date"))
        item_author = normalize_text(_child_text(node, "creator", "author")) or author_name or feed_title or source_id
        ext_id = hashlib.sha1(guid.encode("utf-8")).hexdigest()[:16]
        records.append(IntelRecord(
            platform=platform,
            source_id=source_id,
            external_id=ext_id,
            author_name=item_author,
            published_at=pub,
            title=title if title != body else "",
            raw_text=body,
            url=link,
            media_urls=_media_enclosures(node),
            metrics={"feed": feed_title, "date_valid": date_valid},
            boost=default_boost,
        ))
    records.sort(key=lambda r: r.published_at, reverse=True)
    return records[: max(1, int(max_items))]


def fetch_rss(source_cfg: dict[str, Any], cursor: str | None, *, opener: Any = None,
              platform_override: str | None = None, url_override: str | None = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    url = url_override or source_cfg["handle"]
    plat = platform_override or source_cfg.get("platform", "rss")
    max_items = int(source_cfg.get("max_items_per_run", 20))
    headers = {"User-Agent": DEFAULT_UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
    try:
        xml_text = http_get_text(url, headers=headers, timeout=12, opener=opener)
        recs = parse_rss_xml(
            xml_text, platform=plat, source_id=sid,
            author_name=source_cfg.get("name", ""), max_items=max_items,
        )
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"RSS 拉取失败: {exc}", elapsed_s=time.time() - t0)

    if cursor:
        cur_ts, _, cur_ids_str = cursor.partition("|")
        cur_ids = set(cur_ids_str.split(",")) if cur_ids_str else set()
        recs = [
            r for r in recs
            if r.published_at > cur_ts or (r.published_at == cur_ts and cur_ids and r.external_id not in cur_ids)
        ]

    valid_recs = [r for r in recs if r.metrics.get("date_valid")]
    if valid_recs:
        max_ts = max(r.published_at for r in valid_recs)
        cur_ts_old, _, cur_ids_old_str = (cursor or "").partition("|")
        ids_at_max = {r.external_id for r in valid_recs if r.published_at == max_ts}
        if max_ts == cur_ts_old and cur_ids_old_str:
            ids_at_max |= set(cur_ids_old_str.split(","))
        new_cursor = f"{max_ts}|{','.join(sorted(ids_at_max))}"
    else:
        new_cursor = cursor
    status = "OK" if recs else "EMPTY"
    return FetchResult(sid, status, recs, new_cursor, f"{len(recs)} 条", time.time() - t0)
