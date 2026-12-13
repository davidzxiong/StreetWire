"""X (Twitter) 适配器：Chrome 持久化登录态 + UserTweets GraphQL 响应拦截（DOM 兜底）。

硬规则：先做 auth_token cookie 预检，未登录则不访问任何页面；串行抓取；
遇到登录墙/验证/401/403/429 立即熔断，绝不重试或绕过。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from providers.intel_base import FetchResult, IntelRecord, jitter_sleep, to_cn_iso

LOGIN_HINT = "X 未登录：请运行 python StreetWire/streetwire.py login --platform x"
_TS_FMT = "%a %b %d %H:%M:%S %z %Y"


def _unwrap(r: Any) -> dict[str, Any] | None:
    if not isinstance(r, dict):
        return None
    if r.get("__typename") == "TweetWithVisibilityResults" or ("tweet" in r and "legacy" not in r):
        r = r.get("tweet")
        if not isinstance(r, dict):
            return None
    return r


def _tweet_text(node: dict[str, Any]) -> str:
    nt = (((node.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}).get("text")
    return nt or (node.get("legacy") or {}).get("full_text") or ""


def _user_of(node: dict[str, Any]) -> tuple[str, str]:
    res = (((node.get("core") or {}).get("user_results") or {}).get("result")) or {}
    leg = res.get("legacy") or {}
    core = res.get("core") or {}
    return (leg.get("screen_name") or core.get("screen_name") or "",
            leg.get("name") or core.get("name") or "")


def _media_of(node: dict[str, Any]) -> list[str]:
    leg = node.get("legacy") or {}
    media = ((leg.get("extended_entities") or {}).get("media")) or ((leg.get("entities") or {}).get("media")) or []
    return [m["media_url_https"] for m in media if isinstance(m, dict) and m.get("media_url_https")]


def _build_tweet(node: dict[str, Any]) -> dict[str, Any] | None:
    leg = node.get("legacy") or {}
    tid = node.get("rest_id") or leg.get("id_str")
    if not tid:
        return None
    screen, name = _user_of(node)
    try:
        created = datetime.strptime(leg.get("created_at", ""), _TS_FMT)
    except ValueError:
        return None
    text = _tweet_text(node)
    d: dict[str, Any] = {
        "id": str(tid), "screen_name": screen, "name": name, "created_at": created, "text": text,
        "media": _media_of(node), "is_retweet": False, "rt_author": "", "quoted": None,
        "metrics": {k: leg.get(k) for k in ("favorite_count", "retweet_count", "reply_count", "quote_count")},
    }
    rt = _unwrap(((leg.get("retweeted_status_result") or {}).get("result")))
    if rt and (rt.get("legacy") or {}).get("full_text") is not None:
        d["is_retweet"] = True
        d["rt_author"] = _user_of(rt)[0]
        d["text"] = _tweet_text(rt)
        d["media"] = _media_of(rt) or d["media"]
    qt = _unwrap(((node.get("quoted_status_result") or {}).get("result")))
    if qt and (qt.get("legacy") or {}).get("full_text") is not None:
        d["quoted"] = {"author": _user_of(qt)[0], "text": _tweet_text(qt)}
    return d


def extract_tweets_from_graphql(payload: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            node = o
            if node.get("__typename") == "TweetWithVisibilityResults" or ("tweet" in node and "legacy" not in node):
                inner = _unwrap(node)
                if inner is not None and isinstance(inner.get("legacy"), dict):
                    node = inner
            leg = node.get("legacy")
            if isinstance(leg, dict) and "full_text" in leg:
                t = _build_tweet(node)
                if t and t["id"] not in seen:
                    seen.add(t["id"])
                    found.append(t)
                return  # 不再向推文子节点递归（避免把引用/转推原文当成独立推文）
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(payload)
    return found


def _boost(likes: Any) -> float:
    try:
        n = int(likes or 0)
    except (TypeError, ValueError):
        return 0
    return 100 if n >= 20000 else 60 if n >= 5000 else 30 if n >= 1000 else 0


def tweets_to_records(tweets: list[dict[str, Any]], source_cfg: dict[str, Any],
                      cursor: str | None) -> tuple[list[IntelRecord], str | None]:
    handle = source_cfg["handle"]
    sid = source_cfg["id"]
    mine = [t for t in tweets if (t.get("screen_name") or "").lower() == handle.lower()]
    if cursor and str(cursor).isdigit():
        mine = [t for t in mine if int(t["id"]) > int(cursor)]
    mine.sort(key=lambda t: int(t["id"]), reverse=True)
    mine = mine[: int(source_cfg.get("max_items_per_run", 20))]
    records: list[IntelRecord] = []
    for t in mine:
        text = t["text"]
        if t.get("is_retweet"):
            text = f"RT @{t['rt_author']}: {text}"
        if t.get("quoted"):
            text += f"\n\n[引用 @{t['quoted']['author']}] {t['quoted']['text']}"
        records.append(IntelRecord(
            platform="x", source_id=sid, external_id=t["id"], author_name=f"{t.get('name') or handle} (@{handle})",
            published_at=to_cn_iso(t["created_at"]), title="", raw_text=text,
            url=f"https://x.com/{handle}/status/{t['id']}", media_urls=t.get("media", []),
            metrics=t.get("metrics", {}), native_symbols=[], boost=_boost((t.get("metrics") or {}).get("favorite_count"))))
    new_cursor = str(max(int(t["id"]) for t in mine)) if mine else cursor
    return records, new_cursor


def parse_dom_articles(items: list[dict[str, Any]], handle: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in items:
        href = it.get("href") or ""
        if "/status/" not in href:
            continue
        parts = href.strip("/").split("/")
        try:
            screen, tid = parts[0], parts[parts.index("status") + 1]
        except (ValueError, IndexError):
            continue
        if not tid.isdigit():
            continue
        try:
            created = datetime.fromisoformat((it.get("datetime") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        out.append({"id": tid, "screen_name": screen, "name": screen, "created_at": created,
                    "text": it.get("text") or "", "media": [], "is_retweet": False, "rt_author": "",
                    "quoted": None, "metrics": {}})
    return out


def _login_wall(url: str) -> bool:
    return any(k in url for k in ("/i/flow/login", "/i/jf/onboarding", "mode=login", "/login", "/account/access"))


def fetch_x_sources(sources: list[dict[str, Any]], states: dict[str, dict[str, Any]], session: Any,
                    jitter: tuple[float, float] = (4, 9), progress: Any = None,
                    on_result: Any = None) -> list[FetchResult]:
    results: list[FetchResult] = []
    if not sources:
        return results
    # 预检：没有 auth_token 就不访问任何页面
    has_auth = any(c.get("name") == "auth_token" and c.get("value") for c in session.cookies("https://x.com"))
    if not has_auth:
        out = [FetchResult(s["id"], "TRIPPED_AUTH", message=LOGIN_HINT) for s in sources]
        if on_result:
            for src, fr in zip(sources, out):
                on_result(src, fr)
        return out
    tripped: FetchResult | None = None
    for i, src in enumerate(sources):
        sid = src["id"]
        if tripped is not None:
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
            if "/i/api/graphql/" not in resp.url and "UserTweets" not in resp.url:
                return
            if resp.status in (401, 403):
                _f["auth"] = True
            elif resp.status == 429:
                _f["rate"] = True
            elif "UserTweets" in resp.url and resp.status == 200:
                try:
                    _c.append(resp.json())
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            page.goto(f"https://x.com/{src['handle']}", wait_until="domcontentloaded", timeout=30000)

            def wait(max_s: float) -> None:
                end = time.time() + max_s
                while time.time() < end and not captured and not flags["auth"] and not flags["rate"] \
                        and not _login_wall(page.url):
                    page.wait_for_timeout(500)

            wait(8)
            fr: FetchResult | None = None
            if flags["rate"]:
                fr = FetchResult(sid, "TRIPPED_RATE_LIMIT", message="X 返回 429，限流，请冷却后再试")
            elif flags["auth"] or _login_wall(page.url):
                fr = FetchResult(sid, "TRIPPED_AUTH", message="X 登录态失效或触发验证：请重新 login")
            else:
                if not captured:
                    page.mouse.wheel(0, 2500)
                    wait(3)
                tweets: list[dict[str, Any]] = []
                for payload in captured:
                    tweets += extract_tweets_from_graphql(payload)
                if not tweets:
                    items = page.eval_on_selector_all(
                        'article[data-testid="tweet"]',
                        """els => els.map(e => ({
                            href: (e.querySelector('a[href*="/status/"]') || {}).getAttribute ? e.querySelector('a[href*="/status/"]').getAttribute('href') : '',
                            datetime: (e.querySelector('time') || {}).getAttribute ? e.querySelector('time').getAttribute('datetime') : '',
                            text: (e.querySelector('div[data-testid="tweetText"]') || {}).innerText || ''
                        }))""")
                    tweets = parse_dom_articles(items, src["handle"])
                if not tweets:
                    fr = FetchResult(sid, "WARN", message="未捕获推文（页面结构可能变更）")
                else:
                    recs, nc = tweets_to_records(tweets, src, cursor)
                    fr = FetchResult(sid, "OK" if recs else "EMPTY", recs, nc, f"{len(recs)} 条")
        except Exception as exc:
            fr = FetchResult(sid, "ERROR", message=f"X 拉取异常: {exc}")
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
            tripped = fr
        elif i < len(sources) - 1:
            jitter_sleep(*jitter)
    return results
