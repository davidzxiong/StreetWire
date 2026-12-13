"""T0 官方公告与监管直连适配器：A/H 交易所公告、美联储 RSS、SEC EDGAR（NVDA/AVGO/LITE/COHR）。"""

from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import intel_config as config
from providers import intel_rss
from providers.intel_base import (DEFAULT_UA, AuthRequired, FetchResult, IntelRecord, RateLimited,
                                  http_get_json, http_get_text, to_cn_iso)

FED_RSS_URL = "https://www.federalreserve.gov/feeds/press_all.xml"
EM_ANN_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
EM_HEADERS = {"User-Agent": DEFAULT_UA, "Referer": "https://data.eastmoney.com/"}
SEC_HEADERS = {"User-Agent": "DDXResearch StreetWire/1.0 (local-research@ddxresearch.local)",
               "Accept-Encoding": "identity"}

DEFAULT_SEC_WATCH: dict[str, tuple[str, str]] = {
    "105.NVDA": ("英伟达", "0001045810"),
    "105.AVGO": ("博通", "0001730168"),
    "105.LITE": ("Lumentum", "0001633978"),
    "106.COHR": ("Coherent", "0000820318"),
}

_AH_MAJOR_KWS = ("业绩预告", "业绩快报", "回购", "增持", "减持", "立案", "中标", "重大合同", "分红", "停牌", "收购", "定增")
_FED_MAJOR_KWS = ("fomc", "federal reserve issues", "monetary policy", "interest rate", "minutes of the federal")
_SEC_FORMS = {"8-K", "10-Q", "10-K", "6-K"}


def _collect_ah_targets(portfolio_cfg: Any = "auto") -> list[tuple[str, str]]:
    pcfg = config.load_portfolio_config() if portfolio_cfg == "auto" else (portfolio_cfg or {})
    seen: set[str] = set()
    targets: list[tuple[str, str]] = []
    for sec in ("l2_contracts", "watchlist", "l1_holdings"):
        for item in pcfg.get(sec) or []:
            try:
                norm = config.normalize_code(item["code"])
            except ValueError:
                continue
            if norm in seen or not norm.startswith(("sh", "sz", "hk")):
                continue
            if config.is_etf_code(norm):
                continue
            seen.add(norm)
            targets.append((norm, item.get("name") or norm))
    return targets


def _fetch_single_ah(norm: str, name: str, cutoff_date: str, opener: Any) -> list[IntelRecord]:
    if norm.startswith(("sh", "sz")):
        ann_type = "A"
        stock_param = config.pure_code(norm)
        detail_fmt = lambda art: f"https://data.eastmoney.com/notices/detail/{stock_param}/{art}.html"
    else:
        ann_type = "H"
        stock_param = norm[2:].zfill(5)
        detail_fmt = lambda art: f"https://data.eastmoney.com/notices/hdetail/{art}.html"
    url = f"{EM_ANN_URL}?sr=-1&page_size=5&page_index=1&ann_type={ann_type}&client_source=web&stock_list={stock_param}"
    payload = http_get_json(url, EM_HEADERS, timeout=8, opener=opener)
    items = (payload.get("data") or {}).get("list") or []
    out: list[IntelRecord] = []
    for it in items:
        ndate = str(it.get("notice_date") or "").strip()[:10]
        if len(ndate) != 10 or ndate < cutoff_date:
            continue
        art = str(it.get("art_code") or "").strip()
        title = str(it.get("title") or "").strip()
        if not art or not title:
            continue
        boost = 60.0 if any(k in title for k in _AH_MAJOR_KWS) else 0.0
        pub_iso = f"{ndate}T08:00:00+08:00"
        out.append(IntelRecord(
            platform="official",
            source_id="official_ah_announcements",
            external_id=f"em_{norm}_{art}",
            author_name="交易所公告",
            published_at=pub_iso,
            title=title,
            raw_text=f"【{config.format_symbol(name, norm)} 官方公告】{title}（公告日期：{ndate}）",
            url=detail_fmt(art),
            native_symbols=[(norm, name)],
            metrics={"notice_date": ndate, "ann_type": ann_type, "art_code": art},
            boost=boost,
        ))
    return out


def _fetch_ah(source_cfg: dict[str, Any], cursor: str | None, lookback_hours: float,
              opener: Any, portfolio_cfg: Any) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    max_items = int(source_cfg.get("max_items_per_run", 60))
    days = max(7, math.ceil(lookback_hours / 24))
    cutoff_date = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=days)).strftime("%Y-%m-%d")
    targets = _collect_ah_targets(portfolio_cfg)
    if not targets:
        return FetchResult(sid, "EMPTY", [], cursor, "无非 ETF A/H 持仓标的", time.time() - t0)

    records: list[IntelRecord] = []
    errors = 0
    try:
        if opener is not None:
            for norm, name in targets:
                try:
                    records.extend(_fetch_single_ah(norm, name, cutoff_date, opener))
                except (AuthRequired, RateLimited):
                    raise
                except Exception:
                    errors += 1
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_fetch_single_ah, norm, name, cutoff_date, None) for norm, name in targets]
                for fut in as_completed(futs):
                    try:
                        records.extend(fut.result())
                    except (AuthRequired, RateLimited):
                        raise
                    except Exception:
                        errors += 1
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)

    for r in records:
        r.source_id = sid
    if cursor:
        records = [r for r in records if r.metrics["notice_date"] >= cursor]
    records.sort(key=lambda r: (r.metrics["notice_date"], r.boost, r.external_id), reverse=True)
    records = records[:max_items]
    new_cursor = max((r.metrics["notice_date"] for r in records), default=cursor)
    if not records and errors == len(targets):
        return FetchResult(sid, "ERROR", message="东财 A/H 公告接口全部请求失败", elapsed_s=time.time() - t0)
    status = "OK" if records else "EMPTY"
    return FetchResult(sid, status, records, new_cursor, f"{len(records)} 条公告", time.time() - t0)


def _fetch_fed(source_cfg: dict[str, Any], cursor: str | None, opener: Any) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    max_items = int(source_cfg.get("max_items_per_run", 20))
    try:
        xml_text = http_get_text(FED_RSS_URL, headers={"User-Agent": DEFAULT_UA}, timeout=12, opener=opener)
        recs = intel_rss.parse_rss_xml(
            xml_text, platform="official", source_id=sid, author_name="美联储 Fed", max_items=max_items,
        )
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"Fed RSS 拉取失败: {exc}", elapsed_s=time.time() - t0)

    for r in recs:
        low = (r.title + " " + r.raw_text).lower()
        if any(k in low for k in _FED_MAJOR_KWS):
            r.boost = 80.0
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
    return FetchResult(sid, "OK" if recs else "EMPTY", recs, new_cursor, f"{len(recs)} 条", time.time() - t0)


def _fetch_sec(source_cfg: dict[str, Any], cursor: str | None, lookback_hours: float, opener: Any) -> FetchResult:
    t0 = time.time()
    sid = source_cfg["id"]
    max_items = int(source_cfg.get("max_items_per_run", 20))
    watch = source_cfg.get("sec_watch") or DEFAULT_SEC_WATCH
    days = max(14, math.ceil(lookback_hours / 24))
    cutoff_date = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=days)).strftime("%Y-%m-%d")
    records: list[IntelRecord] = []
    try:
        for secid, pair in watch.items():
            name, cik = pair[0], str(pair[1]).zfill(10)
            url = f"https://data.sec.gov/submissions/CIK{cik}.json"
            data = http_get_json(url, SEC_HEADERS, timeout=12, opener=opener)
            recent = (data.get("filings") or {}).get("recent") or {}
            forms = recent.get("form") or []
            dates = recent.get("filingDate") or []
            accs = recent.get("accessionNumber") or []
            docs = recent.get("primaryDocument") or []
            descs = recent.get("primaryDocDescription") or []
            for i in range(min(40, len(forms))):
                form = str(forms[i] or "")
                fdate = str(dates[i] if i < len(dates) else "")
                if form not in _SEC_FORMS or len(fdate) != 10 or fdate < cutoff_date:
                    continue
                acc = str(accs[i] if i < len(accs) else "")
                doc = str(docs[i] if i < len(docs) else "")
                desc = str(descs[i] if i < len(descs) else form)
                if not acc:
                    continue
                acc_nodash = acc.replace("-", "")
                doc_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{doc}" if doc else \
                          f"https://www.sec.gov/edgar/browse/?CIK={cik}"
                sym_disp = config.format_symbol(name, secid)
                records.append(IntelRecord(
                    platform="official",
                    source_id=sid,
                    external_id=f"sec_{acc_nodash}",
                    author_name="SEC EDGAR",
                    published_at=f"{fdate}T08:00:00+08:00",
                    title=f"{sym_disp} {form} 申报",
                    raw_text=f"【SEC {form}】{sym_disp} 提交 {desc or form} 官方申报文件（申报日期：{fdate}）",
                    url=doc_url,
                    native_symbols=[(secid, name)],
                    metrics={"form": form, "filingDate": fdate, "cik": cik},
                    boost=80.0,
                ))
    except AuthRequired as exc:
        return FetchResult(sid, "TRIPPED_AUTH", message=str(exc), elapsed_s=time.time() - t0)
    except RateLimited as exc:
        return FetchResult(sid, "TRIPPED_RATE_LIMIT", message=str(exc), elapsed_s=time.time() - t0)
    except (ValueError, OSError) as exc:
        return FetchResult(sid, "ERROR", message=f"SEC EDGAR 拉取失败: {exc}", elapsed_s=time.time() - t0)

    if cursor:
        records = [r for r in records if r.metrics["filingDate"] >= cursor]
    records.sort(key=lambda r: (r.metrics["filingDate"], r.external_id), reverse=True)
    records = records[:max_items]
    new_cursor = max((r.metrics["filingDate"] for r in records), default=cursor)
    return FetchResult(sid, "OK" if records else "EMPTY", records, new_cursor, f"{len(records)} 条", time.time() - t0)


def fetch_official(source_cfg: dict[str, Any], cursor: str | None, *, lookback_hours: float = 24,
                   opener: Any = None, portfolio_cfg: Any = "auto") -> FetchResult:
    handle = source_cfg.get("handle", "")
    if handle == "ah_announcements":
        return _fetch_ah(source_cfg, cursor, lookback_hours, opener, portfolio_cfg)
    if handle == "fed_rss":
        return _fetch_fed(source_cfg, cursor, opener)
    if handle == "sec_edgar":
        return _fetch_sec(source_cfg, cursor, lookback_hours, opener)
    return FetchResult(source_cfg["id"], "ERROR", message=f"未知官方源 handle: {handle}")
