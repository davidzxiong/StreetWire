"""Telegram 公开频道适配器：免登录抓取 https://t.me/s/<channel>（标准库 HTMLParser）。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

from intel_cleaner import normalize_text
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited,
                                  http_get_text, to_cn_iso)

_BG_URL_RE = re.compile(r"background-image\s*:\s*url\(['\"]?(https?://[^'\")\s]+)['\"]?\)")
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class _TelegramParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.messages: list[dict[str, Any]] = []
        self._msg_depth = 0
        self._cur: dict[str, Any] | None = None
        self._cap_mode: str | None = None
        self._cap_depth = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = dict(attrs)
        cls = amap.get("class") or ""
        cls_tokens = set(cls.split())

        if self._cur is None:
            if "tgme_widget_message" in cls_tokens and amap.get("data-post"):
                self._cur = {
                    "data_post": amap["data-post"],
                    "datetime": "",
                    "text": "",
                    "forwarded_from": "",
                    "views": "",
                    "media": [],
                }
                self._msg_depth = 1
            return

        if tag not in _VOID_TAGS:
            self._msg_depth += 1

        if tag == "time" and amap.get("datetime") and not self._cur["datetime"]:
            self._cur["datetime"] = amap["datetime"]
        style = amap.get("style") or ""
        if "tgme_widget_message_photo_wrap" in cls_tokens and style:
            m = _BG_URL_RE.search(style)
            if m:
                self._cur["media"].append(m.group(1))

        if self._cap_mode is not None:
            if tag == "br":
                self._buf.append("\n")
            elif tag not in _VOID_TAGS:
                self._cap_depth += 1
        elif "tgme_widget_message_text" in cls_tokens:
            self._cap_mode = "text"
            self._cap_depth = 1
            self._buf = []
        elif "tgme_widget_message_forwarded_from_name" in cls_tokens:
            self._cap_mode = "fwd"
            self._cap_depth = 1
            self._buf = []
        elif "tgme_widget_message_views" in cls_tokens:
            self._cap_mode = "views"
            self._cap_depth = 1
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._cap_mode is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._cur is None or tag in _VOID_TAGS:
            return
        if self._cap_mode is not None:
            self._cap_depth -= 1
            if self._cap_depth <= 0:
                val = "".join(self._buf)
                if self._cap_mode == "text":
                    self._cur["text"] = (self._cur["text"] + "\n" + val).strip() if self._cur["text"] else val
                elif self._cap_mode == "fwd":
                    self._cur["forwarded_from"] = val.strip()
                elif self._cap_mode == "views":
                    self._cur["views"] = val.strip()
                self._cap_mode = None
                self._buf = []
        self._msg_depth -= 1
        if self._msg_depth <= 0:
            self.messages.append(self._cur)
            self._cur = None
            self._msg_depth = 0


def parse_telegram_html(html_text: str, channel: str) -> list[dict[str, Any]]:
    parser = _TelegramParser()
    parser.feed(html_text or "")
    parser.close()
    out: list[dict[str, Any]] = []
    for m in parser.messages:
        post = m["data_post"]
        parts = post.split("/", 1)
        msg_id = parts[1] if len(parts) == 2 else post
        if not msg_id.isdigit():
            continue
        out.append({**m, "channel": parts[0] if len(parts) == 2 else channel, "msg_id": msg_id})
    return out


def fetch_telegram(source_cfg: dict[str, Any], cursor: str | None, *, opener: Any = None) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    channel = source_cfg["handle"]
    max_items = int(source_cfg.get("max_items_per_run", 25))
    url = f"https://t.me/s/{channel}"
    try:
        html_text = http_get_text(url, headers={"User-Agent": DEFAULT_UA}, timeout=12, opener=opener)
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except OSError as exc:
        return FetchResult(sid, "ERROR", message=f"Telegram 拉取失败: {exc}", elapsed_s=time.time() - t0)

    msgs = parse_telegram_html(html_text, channel)
    if not msgs:
        return FetchResult(sid, "WARN", message="未解析到 Telegram 公开频道消息（频道可能不存在或未开启网页预览）",
                           elapsed_s=time.time() - t0)

    if cursor and str(cursor).isdigit():
        msgs = [m for m in msgs if int(m["msg_id"]) > int(cursor)]
    msgs.sort(key=lambda m: int(m["msg_id"]), reverse=True)
    msgs = msgs[:max_items]

    records: list[IntelRecord] = []
    for m in msgs:
        text = normalize_text(m["text"])
        if not text:
            continue
        if m.get("forwarded_from"):
            text = f"[转发自 {m['forwarded_from']}] {text}"
        dt_raw = (m.get("datetime") or "").replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(dt_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            pub = to_cn_iso(dt)
        except ValueError:
            pub = to_cn_iso(datetime.now(timezone.utc))
        records.append(IntelRecord(
            platform="telegram",
            source_id=sid,
            external_id=f"{m['channel']}_{m['msg_id']}",
            author_name=source_cfg.get("name") or channel,
            published_at=pub,
            title="",
            raw_text=text,
            url=f"https://t.me/{m['channel']}/{m['msg_id']}",
            media_urls=list(dict.fromkeys(m.get("media") or [])),
            metrics={"views": m.get("views")},
            boost=0.0,
        ))
    new_cursor = str(max(int(m["msg_id"]) for m in msgs)) if msgs else cursor
    return FetchResult(sid, "OK" if records else "EMPTY", records, new_cursor, f"{len(records)} 条", time.time() - t0)
