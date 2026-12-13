"""StreetWire Phase 4 双语精读翻译引擎：严格段落对齐 + 买方术语词表 + 缓存持久化。"""

from __future__ import annotations

import json
import urllib.error
from typing import Any, Callable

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


def _batch_indexed_paragraphs(paragraphs: list[str], max_batch_chars: int = 2600,
                              max_batch_count: int = 8) -> list[list[dict[str, Any]]]:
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


def translate_item_llm(item: dict[str, Any], llm_cfg: dict[str, Any], *,
                       failed_providers: set[str] | None = None,
                       opener: Any = None) -> dict[str, Any]:
    if not llm_cfg.get("has_api_key") and not llm_cfg.get("api_key"):
        raise RuntimeError("未配置 LLM API Key")

    title = (item.get("title") or "").strip()
    clean_text = (item.get("clean_text") or "").strip()
    paragraphs = cleaner.split_paragraphs(clean_text, max_chunk_chars=900)
    if not paragraphs and not title:
        raise ValueError("标题与正文均为空，无法翻译")

    batches = _batch_indexed_paragraphs(paragraphs) if paragraphs else [[]]
    zh_by_idx: dict[int, str] = {}
    title_zh = ""
    last_used: dict[str, Any] = {}

    for b_idx, batch in enumerate(batches):
        need_title = (b_idx == 0 and bool(title))
        title_line = f"原标题：{title}\n" if need_title else ""
        title_schema = '"title_zh":"简洁准确的简体中文标题",' if need_title else ""
        payload_json = json.dumps(batch, ensure_ascii=False)
        prompt = (
            "你是服务机构投研团队的双语财经翻译引擎。请将输入段落忠实、自然、专业地翻译为简体中文。\n"
            f"{_GLOSSARY_NOTE}\n"
            "输出要求：仅输出严格 JSON 对象，不要包含 Markdown 代码块之外的任何解释文字。\n"
            "translations 数组中的每个元素必须与输入段落的编号 i 一一对应，禁止合并或拆分段落。\n"
            f"{title_line}"
            f"待翻译段落 JSON 数组：{payload_json}\n\n"
            f'请严格按以下结构输出 JSON：{{{title_schema}"translations":[{{"i":0,"zh":"对应第0段中文译文"}}]}}'
        )
        content, used = intel_llm.call_chat_completion(
            [
                {"role": "system", "content": "Output valid JSON only. Preserve paragraph index i strictly."},
                {"role": "user", "content": prompt},
            ],
            llm_cfg,
            temperature=0.1,
            timeout=50.0,
            failed_providers=failed_providers,
            opener=opener,
        )
        last_used = used
        parsed = intel_llm._extract_json_block(content)
        if need_title:
            title_zh = str(parsed.get("title_zh") or "").strip()[:160]
        raw_trans = parsed.get("translations")
        if isinstance(raw_trans, list):
            for pos, entry in enumerate(raw_trans):
                if isinstance(entry, dict):
                    try:
                        idx_val = int(entry.get("i", batch[pos]["i"] if pos < len(batch) else -1))
                    except (TypeError, ValueError):
                        idx_val = batch[pos]["i"] if pos < len(batch) else -1
                    zh_txt = str(entry.get("zh") or "").strip()
                    if idx_val >= 0 and zh_txt:
                        zh_by_idx[idx_val] = zh_txt
                elif isinstance(entry, str) and pos < len(batch):
                    zh_by_idx[batch[pos]["i"]] = entry.strip()

    pairs = [
        {"i": idx, "en": p, "zh": zh_by_idx.get(idx, "")}
        for idx, p in enumerate(paragraphs)
    ]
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
                try:
                    eres = intel_llm.enrich_item_llm(item, llm_cfg, opener=opener)
                    store.update_llm_result(
                        conn, item["id"], status=eres["status"], summary=eres["summary"],
                        event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                        title_zh=eres.get("title_zh"),
                    )
                    item = store.get_item(conn, item["id"]) or item
                except Exception:
                    pass
            return {"status": "OK", "cached": True, "item": item, "engine": item.get("translation_engine")}

        if not llm_cfg.get("has_api_key"):
            return {
                "status": "NO_API_KEY",
                "message": "未配置 Gemini / DeepSeek API Key，请配置后重试，或点击「浏览器本地翻译」。",
                "item": item,
            }

        failed_providers: set[str] = set()
        res = translate_item_llm(item, llm_cfg, failed_providers=failed_providers, opener=opener)
        store.update_translation(
            conn, item["id"],
            title_zh=res["title_zh"],
            translated_text=res["translated_text"],
            pairs=res["pairs"],
            engine=res["engine"],
        )

        if also_enrich and item.get("llm_status") != "done":
            try:
                refreshed = store.get_item(conn, item["id"]) or item
                eres = intel_llm.enrich_item_llm(refreshed, llm_cfg, failed_providers=failed_providers, opener=opener)
                store.update_llm_result(
                    conn, item["id"], status=eres["status"], summary=eres["summary"],
                    event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                    title_zh=res["title_zh"] or eres.get("title_zh"),
                )
            except Exception:
                pass

        updated = store.get_item(conn, item["id"])
        return {
            "status": "OK",
            "cached": False,
            "engine": res["engine"],
            "failed_providers": sorted(failed_providers),
            "item": updated,
        }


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
                store.update_translation(
                    conn, it["id"],
                    title_zh=res["title_zh"],
                    translated_text=res["translated_text"],
                    pairs=res["pairs"],
                    engine=res["engine"],
                )
                if also_enrich and it.get("llm_status") != "done":
                    try:
                        eres = intel_llm.enrich_item_llm(it, llm_cfg, failed_providers=failed_providers, opener=opener)
                        store.update_llm_result(
                            conn, it["id"], status=eres["status"], summary=eres["summary"],
                            event_key=eres["event_key"], polarity=eres["polarity"], payload=eres["payload"],
                            title_zh=res["title_zh"] or eres.get("title_zh"),
                        )
                    except Exception:
                        pass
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
