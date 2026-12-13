"""雪球适配器：标准库快路径（访客 cookie + user_timeline）+ Chrome 响应拦截兜底。

不解析、不求解任何反爬挑战页（如 acw_sc__v2）；遇验证码/滑块直接熔断，交由人工处理。
"""

from __future__ import annotations

import http.cookiejar
import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

from intel_config import SECRETS_DIR
from intel_cleaner import normalize_text
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited, from_unix,
                                  http_get_json, jitter_sleep)

XQ_STOCK_RE = re.compile(r"\$([^$()]{1,30})\(((?:SH|SZ)\d{6}|\d{5})\)\$")
_CAPTCHA_TEXTS = ("滑动验证", "访问验证", "请完成验证")
LOGIN_HINT = "雪球触发人机验证，请运行 python StreetWire/streetwire.py login --platform xueqiu 人工处理"


def _native_symbols(raw_html: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name, code in XQ_STOCK_RE.findall(raw_html or ""):
        if code.startswith(("SH", "SZ")):
            norm = code[:2].lower() + code[2:]
        else:
            norm = "hk" + code
        out.append((norm, name))
    return out


def _boost(likes: Any) -> float:
    try:
        n = int(likes or 0)
    except (TypeError, ValueError):
        return 0
    return 60 if n >= 500 else 30 if n >= 100 else 0


def parse_xueqiu_statuses(payload: Any, source_cfg: dict[str, Any], cursor: str | None) -> tuple[list[IntelRecord], str | None]:
    if isinstance(payload, dict) and payload.get("error_code"):
        if str(payload["error_code"]) == "400016":
            raise AuthRequired("雪球需要登录（error_code 400016）")
        raise ValueError(f"雪球接口错误: {payload.get('error_code')} {payload.get('error_description', '')}")
    statuses = (payload or {}).get("statuses") if isinstance(payload, dict) else None
    if not isinstance(statuses, list):
        raise ValueError("雪球响应缺少 statuses")
    sid = source_cfg["id"]
    rows = [s for s in statuses if isinstance(s, dict) and s.get("id") is not None]
    if cursor and str(cursor).isdigit():
        rows = [s for s in rows if int(s["id"]) > int(cursor)]
    rows.sort(key=lambda s: int(s["id"]), reverse=True)
    rows = rows[: int(source_cfg.get("max_items_per_run", 20))]
    records: list[IntelRecord] = []
    for s in rows:
        raw_html = s.get("text") or s.get("description") or ""
        syms = _native_symbols(raw_html)
        body = normalize_text(raw_html)
        rt = s.get("retweeted_status")
        if isinstance(rt, dict):
            rt_html = rt.get("text") or rt.get("description") or ""
            syms += _native_symbols(rt_html)
            body += f"\n\n[转发 @{(rt.get('user') or {}).get('screen_name', '')}] {normalize_text(rt_html)}"
        user = s.get("user") or {}
        url = "https://xueqiu.com" + s["target"] if s.get("target") else f"https://xueqiu.com/{s.get('user_id', '')}/{s['id']}"
        created = s.get("created_at")
        published = from_unix(int(created) / 1000) if created else from_unix(time.time())
        records.append(IntelRecord(
            platform="xueqiu", source_id=sid, external_id=str(s["id"]),
            author_name=user.get("screen_name") or source_cfg.get("name", sid), published_at=published,
            title=(s.get("title") or "").strip(), raw_text=body, url=url, media_urls=[],
            metrics={"like_count": s.get("like_count"), "reply_count": s.get("reply_count"),
                     "retweet_count": s.get("retweet_count")},
            native_symbols=list(dict.fromkeys(syms)), boost=_boost(s.get("like_count"))))
    new_cursor = str(max(int(s["id"]) for s in rows)) if rows else cursor
    return records, new_cursor


def _load_manual_cookies() -> dict[str, str]:
    p = Path(SECRETS_DIR) / "cookies.json"
    try:
        return dict(json.loads(p.read_text(encoding="utf-8")).get("xueqiu") or {})
    except (OSError, ValueError, AttributeError):
        return {}


def fetch_xueqiu_fast(source_cfg: dict[str, Any], cursor: str | None, opener: Any = None) -> FetchResult | None:
    """快路径；返回 None 表示需要浏览器降级。"""
    t0 = time.time()
    sid = source_cfg["id"]
    if opener is None:
        jar = http.cookiejar.CookieJar()
        for k, v in _load_manual_cookies().items():
            jar.set_cookie(http.cookiejar.Cookie(
                0, k, v, None, False, "xueqiu.com", True, True, "/", True, False, None, False, None, None, {}))
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            opener.open(urllib.request.Request("https://xueqiu.com/", headers={"User-Agent": DEFAULT_UA}), timeout=10).read(1024)
        except Exception:
            return None
    url = f"https://xueqiu.com/v4/statuses/user_timeline.json?user_id={source_cfg['handle']}&page=1&type=0"
    headers = {"User-Agent": DEFAULT_UA, "Referer": f"https://xueqiu.com/u/{source_cfg['handle']}",
               "X-Requested-With": "XMLHttpRequest"}
    try:
        payload = http_get_json(url, headers, opener=opener)
        recs, nc = parse_xueqiu_statuses(payload, source_cfg, cursor)
    except (AuthRequired, RateLimited, ValueError, OSError):
        return None
    return FetchResult(sid, "OK" if recs else "EMPTY", recs, nc, f"{len(recs)} 条（快路径）", time.time() - t0)


def fetch_xueqiu_browser(sources: list[dict[str, Any]], states: dict[str, dict[str, Any]], session: Any,
                         jitter: tuple[float, float] = (2, 4), progress: Any = None,
                         on_result: Any = None) -> list[FetchResult]:
    results: list[FetchResult] = []
    tripped = False
    for i, src in enumerate(sources):
        sid = src["id"]
        if tripped:
            fr = FetchResult(sid, "SKIPPED", message="同平台已熔断")
            results.append(fr)
            if on_result:
                on_result(src, fr)
            continue
        if progress:
            progress({"event": "start", "source_id": sid})
        t0 = time.time()
        cursor = (states.get(sid) or {}).get("last_cursor")
        page = session.new_page()
        captured: list[Any] = []
        flags = {"auth": False, "rate": False}

        def on_response(resp: Any, _c=captured, _f=flags) -> None:
            if "user_timeline.json" not in resp.url:
                return
            if resp.status in (401, 403):
                _f["auth"] = True
            elif resp.status == 429:
                _f["rate"] = True
            elif resp.status == 200:
                try:
                    _c.append(resp.json())
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            page.goto(f"https://xueqiu.com/u/{src['handle']}", wait_until="domcontentloaded", timeout=30000)
            end = time.time() + 10
            while time.time() < end and not captured and not flags["auth"] and not flags["rate"] \
                    and "captcha" not in page.url:
                page.wait_for_timeout(500)
            body_text = ""
            try:
                body_text = page.inner_text("body", timeout=2000)
            except Exception:
                pass
            if flags["rate"]:
                fr = FetchResult(sid, "TRIPPED_RATE_LIMIT", message="雪球返回 429，限流，请冷却后再试")
            elif flags["auth"] or "captcha" in page.url or any(t in body_text for t in _CAPTCHA_TEXTS):
                fr = FetchResult(sid, "TRIPPED_AUTH", message=LOGIN_HINT)
            elif not captured:
                fr = FetchResult(sid, "WARN", message="未捕获 user_timeline 响应（可能需要登录或页面变更）")
            else:
                recs, nc = parse_xueqiu_statuses(captured[0], src, cursor)
                fr = FetchResult(sid, "OK" if recs else "EMPTY", recs, nc, f"{len(recs)} 条（浏览器）")
        except AuthRequired as exc:
            fr = FetchResult(sid, "TRIPPED_AUTH", message=str(exc))
        except Exception as exc:
            fr = FetchResult(sid, "ERROR", message=f"雪球浏览器拉取异常: {exc}")
        finally:
            try:
                page.close()
            except Exception:
                pass
        fr.elapsed_s = time.time() - t0
        results.append(fr)
        if on_result:
            on_result(src, fr)
        if fr.status.startswith("TRIPPED_"):
            tripped = True
        elif i < len(sources) - 1:
            jitter_sleep(*jitter)
    return results
