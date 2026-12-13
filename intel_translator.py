"""StreetWire Phase 4/5 双语精读翻译与分级预加工引擎：紧凑标记流式协议 + 多批并发 + 缓存。"""

from __future__ import annotations

import concurrent.futures
import json
import queue
import re
import threading
import time
import urllib.error
from typing import Any, Callable, Iterator

import intel_cleaner as cleaner
import intel_config as config
import intel_llm
import intel_store as store

_GLOSSARY_NOTE = (
    "常用专业术语规范（供参考，按语境准确译出）："
    "CoWoS / Co-packaged Optics (CPO 共封装光学) / HBM / Wafer (晶圆) / Tape-out (流片) / "
    "CapEx (资本开支) / Guidance (业绩指引) / Yield (良率) / Gross Margin (毛利率) / "
    "Beat & Raise (超预期并上调指引) / Miss (不及预期) / FOMC / Dot Plot (点阵图) / Tariff (关税)。"
    "必须保留所有数字、日期、百分比、货币单位和公司/股票代码，禁止漏译、意淫或自行添加结论。"
)
_MARKER_RE = re.compile(r"<<<\s*(TITLE|\d+)\s*>>>", re.IGNORECASE)


def _batch_indexed_paragraphs(paragraphs: list[str], max_batch_chars: int = 5200,
                              max_batch_count: int = 20) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for idx, p in enumerate(paragraphs):
        plen = len(p)
        if cur and (cur_chars + plen > max_batch_chars or len(cur) >= max_batch_count):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append({"i": idx, "en": p})
        cur_chars += plen
    if cur:
        batches.append(cur)
    return batches


def _parse_delimited_translation(text: str, batch_indices: list[int],
                                 expect_title: bool = False) -> tuple[str, dict[int, str]]:
    """同时兼容紧凑 <<<TITLE>>> / <<<0>>> 标记协议与旧版 JSON 输出，支持流式半截文本解析。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:[a-zA-Z]+)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()

    zh_by_idx: dict[int, str] = {}
    title_zh = ""

    if s.startswith("{") or '"translations"' in s[:300]:
        try:
            parsed = intel_llm._extract_json_block(s)
            if expect_title:
                title_zh = str(parsed.get("title_zh") or "").strip()[:160]
            raw_trans = parsed.get("translations")
            if isinstance(raw_trans, list):
                for pos, entry in enumerate(raw_trans):
                    if isinstance(entry, dict):
                        try:
                            idx_val = int(entry.get("i", batch_indices[pos] if pos < len(batch_indices) else -1))
                        except (TypeError, ValueError):
                            idx_val = batch_indices[pos] if pos < len(batch_indices) else -1
                        zh_txt = str(entry.get("zh") or "").strip()
                        if idx_val >= 0 and zh_txt:
                            zh_by_idx[idx_val] = zh_txt
                    elif isinstance(entry, str) and pos < len(batch_indices):
                        zh_by_idx[batch_indices[pos]] = entry.strip()
            return title_zh, zh_by_idx
        except ValueError:
            pass

    matches = list(_MARKER_RE.finditer(s))
    allowed = set(batch_indices)
    for pos, m in enumerate(matches):
        tag = m.group(1).upper()
        start = m.end()
        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(s)
        val = re.sub(r"<<<[^>]*$", "", s[start:end]).strip()
        if not val:
            continue
        if tag == "TITLE":
            if expect_title:
                title_zh = val.splitlines()[0].strip()[:160]
        else:
            try:
                idx_val = int(tag)
            except ValueError:
                continue
            if not allowed or idx_val in allowed:
                zh_by_idx[idx_val] = val

    return title_zh, zh_by_idx


def _build_delimited_prompt(title: str, batch: list[dict[str, Any]], need_title: bool) -> list[dict[str, str]]:
    input_blocks = "\n\n".join(f"<<<{b['i']}>>>\n{b['en']}" for b in batch)
    title_block = f"原标题：{title}\n" if need_title else ""
    title_example = "<<<TITLE>>>\n简体中文标题\n" if need_title else ""
    first_idx = batch[0]["i"] if batch else 0
    prompt = (
        "你是服务机构投研团队的双语财经翻译引擎。请将输入段落忠实、自然、专业地翻译为简体中文。\n"
        f"{_GLOSSARY_NOTE}\n"
        "输出格式要求：严格按 <<<编号>>> 标记逐段输出译文（不要输出 JSON，不要解释文字），"
        "保持与输入完全一致的段落编号，禁止合并或拆分段落。\n"
        f"{title_block}"
        f"示例格式：\n{title_example}<<<{first_idx}>>>\n第{first_idx}段简体中文译文\n\n"
        f"待翻译内容：\n{input_blocks}"
    )
    return [
        {"role": "system", "content": "Follow the <<<INDEX>>> marker format strictly without extra commentary."},
        {"role": "user", "content": prompt},
    ]


def _make_pairs(paragraphs: list[str], zh_by_idx: dict[int, str]) -> list[dict[str, Any]]:
    return [{"i": idx, "en": p, "zh": zh_by_idx.get(idx, "")} for idx, p in enumerate(paragraphs)]


def translate_item_llm(item: dict[str, Any], llm_cfg: dict[str, Any], *,
                       failed_providers: set[str] | None = None,
                       opener: Any = None,
                       on_partial: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    if not llm_cfg.get("has_api_key") and not llm_cfg.get("api_key"):
        raise RuntimeError("未配置 LLM API Key")

    title = (item.get("title") or "").strip()
    clean_text = (item.get("clean_text") or "").strip()
    paragraphs = cleaner.split_paragraphs(clean_text, max_chunk_chars=900)
    if not paragraphs and not title:
        raise ValueError("标题与正文均为空，无法翻译")

    batches = _batch_indexed_paragraphs(paragraphs) if paragraphs else [[]]
    zh_by_idx: dict[int, str] = {}
    state_lock = threading.Lock()
    state: dict[str, Any] = {"title_zh": "", "last_used": {}, "last_emit_ts": 0.0, "last_done": -1}

    def emit_progress(force: bool = False) -> None:
        if not on_partial:
            return
        now = time.monotonic()
        with state_lock:
            done_n = sum(1 for idx in range(len(paragraphs)) if zh_by_idx.get(idx))
            if not force and done_n == state["last_done"] and (now - state["last_emit_ts"]) < 0.22:
                return
            state["last_done"] = done_n
            state["last_emit_ts"] = now
            snap_title = state["title_zh"] or None
            snap_pairs = _make_pairs(paragraphs, dict(zh_by_idx))
        on_partial({
            "title_zh": snap_title,
            "pairs": snap_pairs,
            "done_count": done_n,
            "total_count": len(paragraphs),
        })

    def run_batch(b_idx: int, batch: list[dict[str, Any]], use_stream: bool) -> dict[str, Any]:
        need_title = (b_idx == 0 and bool(title))
        batch_indices = [b["i"] for b in batch]
        msgs = _build_delimited_prompt(title, batch, need_title)
        acc: list[str] = []

        def on_delta(delta: str) -> None:
            acc.append(delta)
            t_zh, partial_map = _parse_delimited_translation("".join(acc), batch_indices, expect_title=need_title)
            with state_lock:
                if need_title and t_zh:
                    state["title_zh"] = t_zh
                zh_by_idx.update(partial_map)
            emit_progress(force=False)

        if use_stream:
            content, used = intel_llm.stream_chat_completion(
                msgs, llm_cfg, temperature=0.1, timeout=60.0,
                failed_providers=failed_providers, opener=opener, on_delta=on_delta,
            )
        else:
            content, used = intel_llm.call_chat_completion(
                msgs, llm_cfg, temperature=0.1, timeout=55.0,
                failed_providers=failed_providers, opener=opener,
            )

        t_zh, final_map = _parse_delimited_translation(content, batch_indices, expect_title=need_title)
        with state_lock:
            if need_title and t_zh:
                state["title_zh"] = t_zh
            zh_by_idx.update(final_map)
            state["last_used"] = used
        emit_progress(force=True)
        return used

    if len(batches) == 1:
        run_batch(0, batches[0], use_stream=(on_partial is not None))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(batches))) as pool:
            futs = [
                pool.submit(run_batch, b_idx, batch, (b_idx == 0 and on_partial is not None))
                for b_idx, batch in enumerate(batches)
            ]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

    pairs = _make_pairs(paragraphs, zh_by_idx)
    title_zh = state["title_zh"]
    last_used = state["last_used"]
    translated_text = "\n\n".join(p["zh"] or p["en"] for p in pairs) if pairs else title_zh
    engine = f"{last_used.get('name', llm_cfg.get('provider', 'llm'))}:{last_used.get('model', llm_cfg.get('model', ''))}".strip(":")
    return {
        "title_zh": title_zh or None,
        "translated_text": translated_text,
        "pairs": pairs,
        "engine": engine,
        "provider": last_used.get("name"),
        "model": last_used.get("model"),
    }


def _enrich_parallel(item: dict[str, Any], llm_cfg: dict[str, Any], *,
                     failed_providers: set[str] | None = None,
                     opener: Any = None) -> dict[str, Any] | None:
    try:
        return intel_llm.enrich_item_llm(item, llm_cfg, failed_providers=failed_providers, opener=opener)
    except Exception:
        return None


def translate_item_by_id(item_id: int, *, force: bool = False, also_enrich: bool = False,
                         db_path: Any = None, sources_path: Any = None,
                         secrets_dir: Any = None, opener: Any = None) -> dict[str, Any]:
    cfg = config.load_sources(sources_path)
    llm_cfg = intel_llm.load_llm_config(cfg, secrets_dir=secrets_dir)
    store.init_db(db_path)

    with store.get_connection(db_path) as conn:
        item = store.get_item(conn, int(item_id))
    if not item:
        return {"status": "NOT_FOUND", "message": f"未找到 id={item_id}"}

    has_pairs = isinstance(item.get("translated_pairs"), list) and len(item["translated_pairs"]) > 0
    has_short_trans = bool((item.get("translated_text") or "").strip()) and len(item.get("clean_text") or "") < int(llm_cfg.get("short_text_threshold") or 280)
    if not force and (has_pairs or has_short_trans):
        if also_enrich and item.get("llm_status") != "done" and llm_cfg.get("has_api_key"):
            eres = _enrich_parallel(item, llm_cfg, opener=opener)
            if eres:
                with store.get_connection(db_path) as conn:
                    store.update_llm_result(
                        conn, item["id"], status=eres["status"], summary=eres["summary"],
                        event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                        title_zh=eres.get("title_zh"),
                    )
                    item = store.get_item(conn, item["id"]) or item
        return {"status": "OK", "cached": True, "item": item, "engine": item.get("translation_engine")}

    if not llm_cfg.get("has_api_key"):
        return {
            "status": "NO_API_KEY",
            "message": "未配置 Gemini / DeepSeek API Key，请配置后重试，或点击「浏览器本地翻译」。",
            "item": item,
        }

    failed_providers: set[str] = set()
    need_enrich = bool(also_enrich and item.get("llm_status") != "done")
    eres: dict[str, Any] | None = None
    if need_enrich:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_trans = pool.submit(translate_item_llm, item, llm_cfg, failed_providers=failed_providers, opener=opener)
            f_enrich = pool.submit(_enrich_parallel, item, llm_cfg, failed_providers=failed_providers, opener=opener)
            res = f_trans.result()
            eres = f_enrich.result()
    else:
        res = translate_item_llm(item, llm_cfg, failed_providers=failed_providers, opener=opener)

    with store.get_connection(db_path) as conn:
        store.update_translation(
            conn, item["id"],
            title_zh=res["title_zh"],
            translated_text=res["translated_text"],
            pairs=res["pairs"],
            engine=res["engine"],
        )
        if eres:
            store.update_llm_result(
                conn, item["id"], status=eres["status"], summary=eres["summary"],
                event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                title_zh=res["title_zh"] or eres.get("title_zh"),
            )
        updated = store.get_item(conn, item["id"])

    return {
        "status": "OK",
        "cached": False,
        "engine": res["engine"],
        "failed_providers": sorted(failed_providers),
        "item": updated,
    }


def stream_translate_item_by_id(item_id: int, *, force: bool = False, also_enrich: bool = True,
                                db_path: Any = None, sources_path: Any = None,
                                secrets_dir: Any = None, opener: Any = None) -> Iterator[tuple[str, dict[str, Any]]]:
    """SSE 生成器：流式推送逐段翻译、并发要点摘要并落库缓存。"""
    cfg = config.load_sources(sources_path)
    llm_cfg = intel_llm.load_llm_config(cfg, secrets_dir=secrets_dir)
    store.init_db(db_path)

    with store.get_connection(db_path) as conn:
        item = store.get_item(conn, int(item_id))
    if not item:
        yield ("error", {"error": f"未找到 id={item_id}"})
        return

    has_pairs = isinstance(item.get("translated_pairs"), list) and len(item["translated_pairs"]) > 0
    has_short_trans = bool((item.get("translated_text") or "").strip()) and len(item.get("clean_text") or "") < int(llm_cfg.get("short_text_threshold") or 280)
    if not force and (has_pairs or has_short_trans):
        if also_enrich and item.get("llm_status") != "done" and llm_cfg.get("has_api_key"):
            eres = _enrich_parallel(item, llm_cfg, opener=opener)
            if eres:
                with store.get_connection(db_path) as conn:
                    store.update_llm_result(
                        conn, item["id"], status=eres["status"], summary=eres["summary"],
                        event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                        title_zh=eres.get("title_zh"),
                    )
                    item = store.get_item(conn, item["id"]) or item
        yield ("done", {"ok": True, "cached": True, "item": item, "engine": item.get("translation_engine")})
        return

    if not llm_cfg.get("has_api_key"):
        yield ("no_api_key", {
            "status": "NO_API_KEY",
            "message": "未配置 Gemini / DeepSeek API Key，请配置后重试，或点击「浏览器本地翻译」。",
            "item": item,
        })
        return

    yield ("status", {"message": "⚡ 正在连接 LLM（Gemini 优先 → DeepSeek 兜底）并发流式翻译..."})

    ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()
    failed_providers: set[str] = set()
    need_enrich = bool(also_enrich and item.get("llm_status") != "done")

    def trans_worker() -> None:
        try:
            res = translate_item_llm(
                item, llm_cfg, failed_providers=failed_providers, opener=opener,
                on_partial=lambda p: ev_q.put(("partial", p)),
            )
            ev_q.put(("_trans_done", res))
        except Exception as exc:
            ev_q.put(("_trans_err", exc))

    def enrich_worker() -> None:
        eres = _enrich_parallel(item, llm_cfg, failed_providers=failed_providers, opener=opener)
        ev_q.put(("_enrich_done", eres))

    t_trans = threading.Thread(target=trans_worker, daemon=True)
    t_trans.start()
    t_enrich = None
    if need_enrich:
        t_enrich = threading.Thread(target=enrich_worker, daemon=True)
        t_enrich.start()

    pending_workers = 1 + (1 if need_enrich else 0)
    trans_res: dict[str, Any] | None = None
    trans_err: Exception | None = None

    while pending_workers > 0:
        kind, payload = ev_q.get()
        if kind == "partial":
            yield ("partial", payload)
        elif kind == "_enrich_done":
            pending_workers -= 1
            if payload:
                with store.get_connection(db_path) as conn:
                    store.update_llm_result(
                        conn, item["id"], status=payload["status"], summary=payload["summary"],
                        event_key=payload["event_key"], polarity=payload["polarity"], payload=payload["payload"],
                        title_zh=payload.get("title_zh"),
                    )
                    refreshed = store.get_item(conn, item["id"])
                if refreshed:
                    yield ("summary", {"item": refreshed})
        elif kind == "_trans_done":
            pending_workers -= 1
            trans_res = payload
            with store.get_connection(db_path) as conn:
                store.update_translation(
                    conn, item["id"],
                    title_zh=trans_res["title_zh"],
                    translated_text=trans_res["translated_text"],
                    pairs=trans_res["pairs"],
                    engine=trans_res["engine"],
                )
        elif kind == "_trans_err":
            pending_workers -= 1
            trans_err = payload

    t_trans.join(timeout=1.0)
    if t_enrich:
        t_enrich.join(timeout=1.0)

    if trans_err is not None or trans_res is None:
        msg = f"{type(trans_err).__name__}: {trans_err}" if trans_err else "翻译失败"
        yield ("error", {"error": msg})
        return

    with store.get_connection(db_path) as conn:
        updated = store.get_item(conn, item["id"])

    yield ("done", {
        "ok": True,
        "cached": False,
        "engine": trans_res["engine"],
        "failed_providers": sorted(failed_providers),
        "item": updated,
    })


def run_translation(*, limit: int = 10, min_score: float | None = None, force: bool = False,
                    also_enrich: bool = False, db_path: Any = None, sources_path: Any = None,
                    secrets_dir: Any = None, opener: Any = None,
                    progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    cfg = config.load_sources(sources_path)
    llm_cfg = intel_llm.load_llm_config(cfg, secrets_dir=secrets_dir)
    if not llm_cfg.get("has_api_key"):
        return {
            "status": "NO_API_KEY",
            "processed": 0,
            "errors": 0,
            "message": "未检测到 Gemini / DeepSeek API Key，请设置 GEMINI_API_KEY / DEEPSEEK_API_KEY 或创建 StreetWire/secrets/llm.json",
        }
    mscore = float(min_score if min_score is not None else llm_cfg.get("auto_translate_min_score", 45.0))
    notify = progress or (lambda _e: None)
    store.init_db(db_path)

    processed = 0
    errors = 0
    last_err = ""
    failed_providers: set[str] = set()
    with store.get_connection(db_path) as conn:
        items = store.query_pending_translation(conn, min_score=mscore, limit=limit, include_translated=force)
    total = len(items)
    for idx, it in enumerate(items, start=1):
        notify({"done": idx - 1, "total": total, "item_id": it["id"]})
        try:
            res = translate_item_llm(it, llm_cfg, failed_providers=failed_providers, opener=opener)
            with store.get_connection(db_path) as conn:
                store.update_translation(
                    conn, it["id"],
                    title_zh=res["title_zh"],
                    translated_text=res["translated_text"],
                    pairs=res["pairs"],
                    engine=res["engine"],
                )
                if also_enrich and it.get("llm_status") != "done":
                    eres = _enrich_parallel(it, llm_cfg, failed_providers=failed_providers, opener=opener)
                    if eres:
                        store.update_llm_result(
                            conn, it["id"], status=eres["status"], summary=eres["summary"],
                            event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                            title_zh=res["title_zh"] or eres.get("title_zh"),
                        )
            processed += 1
        except urllib.error.HTTPError as exc:
            errors += 1
            last_err = f"HTTP {exc.code}: {exc.reason}"
            if exc.code in (401, 403, 429):
                break
        except Exception as exc:
            errors += 1
            last_err = f"{type(exc).__name__}: {exc}"
            if failed_providers and len(failed_providers) >= len(llm_cfg.get("active_providers") or []):
                break

    return {
        "status": "OK" if processed > 0 or errors == 0 else "ERROR",
        "processed": processed,
        "errors": errors,
        "failed_providers": sorted(failed_providers),
        "last_error": last_err,
    }


def run_triage(*, since_hours: float | None = None, limit: int = 80, min_score: float = 0.0,
               short_batch_size: int | None = None, pretranslate_holdings: bool | None = None,
               db_path: Any = None, sources_path: Any = None, secrets_dir: Any = None,
               opener: Any = None, progress: Callable[[dict[str, Any]], None] | None = None,
               should_pause: Callable[[], bool] | None = None,
               should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    """三层后台预加工：短快讯合批直译 + 长文中文要点摘要 + L1/L2 持仓长文全文预译。"""
    cfg = config.load_sources(sources_path)
    llm_cfg = intel_llm.load_llm_config(cfg, secrets_dir=secrets_dir)
    if not llm_cfg.get("has_api_key"):
        return {
            "status": "NO_API_KEY",
            "short_done": 0,
            "long_summary_done": 0,
            "holdings_full_done": 0,
            "processed": 0,
            "errors": 0,
            "message": "未配置 Gemini / DeepSeek API Key，跳过后台预加工。",
        }

    hours = float(since_hours if since_hours is not None else llm_cfg.get("triage_lookback_hours", 24.0))
    batch_n = max(1, int(short_batch_size if short_batch_size is not None else llm_cfg.get("short_batch_size", 12)))
    short_thr = int(llm_cfg.get("short_text_threshold", 280))
    do_holdings = bool(pretranslate_holdings if pretranslate_holdings is not None else llm_cfg.get("pretranslate_holdings_long", True))
    notify = progress or (lambda _e: None)

    store.init_db(db_path)
    with store.get_connection(db_path) as conn:
        pending = store.query_pending_triage(
            conn, since_hours=hours, min_score=min_score, short_threshold=short_thr, limit=limit,
        )

    short_list = pending["short_pending"]
    long_list = pending["long_summary_pending"]
    hold_list = pending["holdings_full_pending"] if do_holdings else []
    total = len(short_list) + len(long_list) + len(hold_list)

    short_done = 0
    long_done = 0
    hold_done = 0
    errors = 0
    last_err = ""
    failed_providers: set[str] = set()
    active_count = len(llm_cfg.get("active_providers") or [])

    def wait_if_paused() -> bool:
        while should_pause and should_pause():
            if should_stop and should_stop():
                return True
            time.sleep(0.2)
        return bool(should_stop and should_stop())

    def providers_exhausted() -> bool:
        return active_count > 0 and len(failed_providers) >= active_count

    def done_total() -> int:
        return short_done + long_done + hold_done

    # Stage 1: 短快讯打包直译
    for i in range(0, len(short_list), batch_n):
        if wait_if_paused() or providers_exhausted():
            break
        chunk = short_list[i:i + batch_n]
        notify({"done": done_total(), "total": total, "stage": "short"})
        try:
            by_id, used = intel_llm.triage_short_batch_llm(
                chunk, llm_cfg, failed_providers=failed_providers, opener=opener,
            )
            engine = f"{used.get('name', 'llm')}:{used.get('model', '')}".strip(":")
            item_map = {int(x["id"]): x for x in chunk}
            updated_ids: list[int] = []
            with store.get_connection(db_path) as conn:
                for iid, entry in by_id.items():
                    orig = item_map.get(iid)
                    if not orig:
                        continue
                    trans_txt = entry.get("translated_text") or ""
                    title_zh = entry.get("title_zh")
                    if trans_txt or title_zh:
                        store.update_translation(
                            conn, iid, title_zh=title_zh, translated_text=trans_txt or None, engine=engine,
                        )
                    summary_txt = entry.get("summary") or trans_txt[:120]
                    if summary_txt and orig.get("llm_status") != "done":
                        store.update_llm_result(
                            conn, iid, status="done", summary=summary_txt,
                            event_key=entry.get("event_key") or None,
                            polarity=entry.get("polarity") or "neutral",
                            payload={
                                "mode": "llm_batch",
                                "provider": used.get("name"),
                                "model": used.get("model"),
                                "summary_bullets": [summary_txt],
                            },
                            title_zh=title_zh,
                        )
                    updated_ids.append(iid)
            short_done += len(updated_ids)
            notify({"done": done_total(), "total": total, "stage": "short", "last_ids": updated_ids})
        except Exception as exc:
            errors += 1
            last_err = f"{type(exc).__name__}: {exc}"
        if opener is None and i + batch_n < len(short_list):
            time.sleep(0.3)

    # Stage 2: 英文长文中文标题 + 3条买方要点
    for it in long_list:
        if wait_if_paused() or providers_exhausted():
            break
        notify({"done": done_total(), "total": total, "stage": "long_summary", "item_id": it["id"]})
        try:
            eres = intel_llm.enrich_item_llm(
                it, llm_cfg, failed_providers=failed_providers, opener=opener,
            )
            with store.get_connection(db_path) as conn:
                store.update_llm_result(
                    conn, it["id"], status=eres["status"], summary=eres["summary"],
                    event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                    title_zh=eres.get("title_zh"),
                )
            long_done += 1
            notify({"done": done_total(), "total": total, "stage": "long_summary", "last_ids": [it["id"]]})
        except Exception as exc:
            errors += 1
            last_err = f"{type(exc).__name__}: {exc}"
        if opener is None:
            time.sleep(0.3)

    # Stage 3: L1/L2 持仓高相关英文长文全文预译
    for it in hold_list:
        if wait_if_paused() or providers_exhausted():
            break
        notify({"done": done_total(), "total": total, "stage": "holdings_full", "item_id": it["id"]})
        try:
            res = translate_item_llm(it, llm_cfg, failed_providers=failed_providers, opener=opener)
            with store.get_connection(db_path) as conn:
                store.update_translation(
                    conn, it["id"], title_zh=res["title_zh"],
                    translated_text=res["translated_text"], pairs=res["pairs"], engine=res["engine"],
                )
            hold_done += 1
            notify({"done": done_total(), "total": total, "stage": "holdings_full", "last_ids": [it["id"]]})
        except Exception as exc:
            errors += 1
            last_err = f"{type(exc).__name__}: {exc}"
        if opener is None:
            time.sleep(0.3)

    processed = short_done + long_done + hold_done
    stopped = bool(should_stop and should_stop())
    return {
        "status": "STOPPED" if stopped else ("OK" if processed > 0 or errors == 0 else "ERROR"),
        "short_done": short_done,
        "long_summary_done": long_done,
        "holdings_full_done": hold_done,
        "processed": processed,
        "total": total,
        "errors": errors,
        "failed_providers": sorted(failed_providers),
        "last_error": last_err,
    }
