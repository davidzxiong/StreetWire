"""采集适配器公共层：统一 IntelRecord / FetchResult、异常、节流与 HTTP JSON 工具。"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

TZ_CN = timezone(timedelta(hours=8))

STATUS_VALUES = {"OK", "EMPTY", "WARN", "ERROR", "TRIPPED_AUTH", "TRIPPED_RATE_LIMIT", "SKIPPED"}

SLEEP = time.sleep  # 测试中可 patch，避免真实等待

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class AuthRequired(Exception):
    """登录态失效 / 被拒绝（401、403、验证码、登录墙）。"""


class RateLimited(Exception):
    """被限流（429）。"""


def to_cn_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def from_unix(ts: float) -> str:
    return to_cn_iso(datetime.fromtimestamp(float(ts), tz=timezone.utc))


@dataclass
class IntelRecord:
    platform: str
    source_id: str
    external_id: str
    author_name: str
    published_at: str
    title: str
    raw_text: str
    url: str
    media_urls: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    native_symbols: list[tuple[str, str]] = field(default_factory=list)
    boost: float = 0

    @property
    def item_uid(self) -> str:
        return f"{self.platform}:{self.external_id}"


@dataclass
class FetchResult:
    source_id: str
    status: str
    records: list[IntelRecord] = field(default_factory=list)
    new_cursor: str | None = None
    message: str = ""
    elapsed_s: float = 0.0


def jitter_sleep(lo: float, hi: float) -> None:
    SLEEP(random.uniform(lo, hi))


def http_get_text(url: str, headers: dict[str, str] | None = None, timeout: float = 10,
                  opener: Any = None) -> str:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": DEFAULT_UA})
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    try:
        resp = open_fn(req, timeout=timeout)
        body = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RateLimited(f"HTTP 429: {url}") from exc
        if exc.code in (401, 403):
            raise AuthRequired(f"HTTP {exc.code}: {url}") from exc
        raise
    return body.decode("utf-8", errors="replace")


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 10,
                  opener: Any = None) -> Any:
    text = http_get_text(url, headers=headers, timeout=timeout, opener=opener)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"响应不是 JSON: {url}") from exc
