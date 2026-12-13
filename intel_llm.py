"""StreetWire Phase 2/4 结构化加工层：多 Provider（Gemini Free 优先 -> DeepSeek 兜底）+ 零 Token 规则兜底。"""

from __future__ import annotations

import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import intel_cleaner as cleaner
import intel_config as config
import intel_store as store

_ENV_CANDIDATES = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "STREETWIRE_LLM_API_KEY",
    "OPENAI_API_KEY",
    "MOONSHOT_API_KEY",
)
_LEGACY_ENVS = ("STREETWIRE_LLM_API_KEY", "OPENAI_API_KEY", "MOONSHOT_API_KEY")
_PREFIX_RE = re.compile(r"^(?:【[^】]{1,40}】)?(?:(?:财联社|金十数据|华尔街见闻)\d{1,2}月\d{1,2}日[电讯][，,]?)?")
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？.!?;；])\s*")

_BULL_WORDS = ("上调", "超预期", "中标", "大单", "回购", "增持", "放量", "降息", "降准", "突破", "获批",
               "surge", "beat", "upgrade", "rate cut", "approval", "record high", "rally")
_BEAR_WORDS = ("下调", "不及预期", "减持", "立案", "处罚", "制裁", "关税", "实体清单", "暴跌", "亏损", "推迟",
               "tariff", "sanction", "downgrade", "miss", "lawsuit", "delay", "rate hike", "cut guidance")


def _read_secrets_llm(secrets_dir: str | Path | None = None) -> dict[str, Any]:
    sec_dir = Path(secrets_dir) if secrets_dir else config.SECRETS_DIR
    sec_file = sec_dir / "llm.json"
    if not sec_file.exists():
        return {}
    try:
        data = json.loads(sec_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _resolve_provider_key(entry: dict[str, Any], file_cfg: dict[str, Any]) -> tuple[str, str]:
    direct = str(entry.get("api_key") or "").strip()
    if direct:
        return direct, "secrets/llm.json"
    name_low = str(entry.get("name") or "").lower()
    if "gemini" in name_low:
        val = str(file_cfg.get("gemini_api_key") or "").strip()
        if val:
            return val, "secrets/llm.json:gemini_api_key"
        for ename in (entry.get("api_key_env") or "GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            ev = (os.environ.get(str(ename)) or "").strip()
            if ev:
                return ev, f"env:{ename}"
        return "", ""
    if "deepseek" in name_low:
        val = str(file_cfg.get("deepseek_api_key") or "").strip()
        if val:
            return val, "secrets/llm.json:deepseek_api_key"
        for ename in (entry.get("api_key_env") or "DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"):
            ev = (os.environ.get(str(ename)) or "").strip()
            if ev:
                return ev, f"env:{ename}"
        return "", ""
    env_name = str(entry.get("api_key_env") or "STREETWIRE_LLM_API_KEY")
    ev = (os.environ.get(env_name) or "").strip()
    if ev:
        return ev, f"env:{env_name}"
    return "", ""


def load_llm_config(sources_cfg: dict[str, Any] | None = None,
                    secrets_dir: str | Path | None = None) -> dict[str, Any]:
    meta_cfg = dict(((sources_cfg or {}).get("meta") or {}).get("llm_enrichment") or {})
    file_cfg = _read_secrets_llm(secrets_dir)

    raw_providers = file_cfg.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        raw_providers = meta_cfg.get("providers")

    providers: list[dict[str, Any]] = []
    if isinstance(raw_providers, list) and raw_providers:
        for idx, p in enumerate(raw_providers):
            if not isinstance(p, dict):
                continue
            entry = {
                "name": str(p.get("name") or f"provider_{idx + 1}"),
                "provider": str(p.get("provider") or "openai_compatible"),
                "base_url": str(p.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
                "model": str(p.get("model") or "gpt-4o-mini"),
                "api_key_env": str(p.get("api_key_env") or "STREETWIRE_LLM_API_KEY"),
            }
            key, key_src = _resolve_provider_key(entry, file_cfg)
            entry["api_key"] = key
            entry["has_api_key"] = bool(key)
            entry["key_source"] = key_src
            providers.append(entry)
    else:
        single = {
            "name": str(file_cfg.get("name") or file_cfg.get("provider") or meta_cfg.get("provider") or "openai_compatible"),
            "provider": str(file_cfg.get("provider") or meta_cfg.get("provider") or "openai_compatible"),
            "base_url": str(file_cfg.get("base_url") or meta_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
            "model": str(file_cfg.get("model") or meta_cfg.get("model") or "gpt-4o-mini"),
            "api_key_env": str(file_cfg.get("api_key_env") or meta_cfg.get("api_key_env") or "STREETWIRE_LLM_API_KEY"),
        }
        key = str(file_cfg.get("api_key") or "").strip()
        key_src = "secrets/llm.json" if key else ""
        if not key:
            env_names = [single["api_key_env"], *[e for e in _ENV_CANDIDATES if e != single["api_key_env"]]]
            for ename in env_names:
                val = (os.environ.get(ename) or "").strip()
                if val:
                    key = val
                    key_src = f"env:{ename}"
                    break
        single["api_key"] = key
        single["has_api_key"] = bool(key)
        single["key_source"] = key_src
        providers.append(single)

    # 兼容旧单 Provider 配置（例如仅设 STREETWIRE_LLM_API_KEY / OPENAI_API_KEY / llm.json:api_key）
    legacy_key = str(file_cfg.get("api_key") or "").strip()
    legacy_src = "secrets/llm.json:api_key" if legacy_key else ""
    if not legacy_key:
        for ename in _LEGACY_ENVS:
            ev = (os.environ.get(ename) or "").strip()
            if ev:
                legacy_key = ev
                legacy_src = f"env:{ename}"
                break
    if legacy_key and not any(p["has_api_key"] for p in providers):
        providers.append({
            "name": str(file_cfg.get("provider") or "openai_compatible"),
            "provider": str(file_cfg.get("provider") or "openai_compatible"),
            "base_url": str(file_cfg.get("base_url") or meta_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
            "model": str(file_cfg.get("model") or meta_cfg.get("model") or "gpt-4o-mini"),
            "api_key_env": str(file_cfg.get("api_key_env") or "STREETWIRE_LLM_API_KEY"),
            "api_key": legacy_key,
            "has_api_key": True,
            "key_source": legacy_src,
        })

    active_providers = [p for p in providers if p.get("has_api_key")]
    primary = active_providers[0] if active_providers else (providers[0] if providers else {
        "name": "none", "provider": "openai_compatible", "base_url": "", "model": "",
        "api_key_env": "GEMINI_API_KEY", "api_key": "", "has_api_key": False, "key_source": "",
    })

    return {
        "enabled": bool(meta_cfg.get("enabled", True)),
        "provider": primary["name"],
        "base_url": primary["base_url"],
        "model": primary["model"],
        "api_key_env": primary["api_key_env"],
        "min_importance_score": float(meta_cfg.get("min_importance_score", 40.0)),
        "batch_size": int(meta_cfg.get("batch_size", 20)),
        "auto_translate_min_score": float(meta_cfg.get("auto_translate_min_score", 45.0)),
        "short_text_threshold": int(meta_cfg.get("short_text_threshold", 280)),
        "auto_triage_on_fetch": bool(meta_cfg.get("auto_triage_on_fetch", True)),
        "short_batch_size": max(1, min(int(meta_cfg.get("short_batch_size", 12)), 20)),
        "triage_lookback_hours": float(meta_cfg.get("triage_lookback_hours", 24.0)),
        "pretranslate_holdings_long": bool(meta_cfg.get("pretranslate_holdings_long", True)),
        "api_key": primary["api_key"],
        "has_api_key": bool(active_providers),
        "key_source": primary["key_source"],
        "providers": providers,
        "active_providers": active_providers,
    }


def sanitize_llm_config(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: sanitize_llm_config(v)
            for k, v in obj.items()
            if k != "api_key" and not (k.endswith("_api_key") and k != "has_api_key")
        }
    if isinstance(obj, list):
        return [sanitize_llm_config(x) for x in obj]
    return obj


def _extract_http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            parsed = parsed[0]
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return " ".join(str(err["message"]).split())
            if parsed.get("message"):
                return " ".join(str(parsed["message"]).split())
    except ValueError:
        pass
    return " ".join(raw.split())[:200]


def _resolve_candidates(llm_cfg: dict[str, Any],
                        failed_providers: set[str] | None = None) -> list[dict[str, Any]]:
    raw_cands = llm_cfg.get("active_providers")
    if isinstance(raw_cands, list):
        candidates = [p for p in raw_cands if p.get("api_key")]
    elif llm_cfg.get("api_key"):
        candidates = [{
            "name": str(llm_cfg.get("provider") or "openai_compatible"),
            "base_url": str(llm_cfg.get("base_url") or "").rstrip("/"),
            "model": str(llm_cfg.get("model") or ""),
            "api_key": str(llm_cfg.get("api_key") or ""),
        }]
    else:
        candidates = []
    if failed_providers:
        candidates = [p for p in candidates if p.get("name") not in failed_providers]
    if not candidates:
        raise RuntimeError("没有可用的 LLM Provider（均未配置 Key 或本批已触发限流/鉴权熔断）")
    return candidates


def _should_retry_http_error(exc: urllib.error.HTTPError, prov_name: str,
                             failed_providers: set[str] | None) -> bool:
    detail = _extract_http_error_detail(exc)
    if detail:
        exc.msg = f"{exc.msg} ({detail[:200]})"
    if exc.code in (401, 403, 404, 429) and failed_providers is not None:
        failed_providers.add(str(prov_name))
    return exc.code in (400, 401, 403, 404, 429) or exc.code >= 500


def call_chat_completion(messages: list[dict[str, str]], llm_cfg: dict[str, Any], *,
                         temperature: float = 0.1, timeout: float = 45.0,
                         failed_providers: set[str] | None = None,
                         opener: Any = None) -> tuple[str, dict[str, Any]]:
    """依次尝试已配置 Provider（如 Gemini Free -> DeepSeek），限流/鉴权/404/5xx 自动切换兜底。"""
    candidates = _resolve_candidates(llm_cfg, failed_providers)
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    last_exc: Exception | None = None

    for prov in candidates:
        base_url = str(prov.get("base_url") or "").rstrip("/")
        model = str(prov.get("model") or "")
        api_key = str(prov.get("api_key") or "")
        if not base_url or not model or not api_key:
            continue
        body = json.dumps({
            "model": model,
            "temperature": temperature,
            "messages": messages,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        try:
            with open_fn(req, timeout=timeout) as resp:
                raw_resp = json.loads(resp.read().decode("utf-8", errors="replace"))
            content = (((raw_resp.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
            if not content.strip():
                raise ValueError(f"{prov['name']} 返回空响应")
            return content, {"name": prov["name"], "model": model, "base_url": base_url}
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if _should_retry_http_error(exc, str(prov["name"]), failed_providers):
                continue
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError) as exc:
            last_exc = exc
            continue

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("LLM 调用失败")


def stream_chat_completion(messages: list[dict[str, str]], llm_cfg: dict[str, Any], *,
                           temperature: float = 0.1, timeout: float = 60.0,
                           failed_providers: set[str] | None = None,
                           opener: Any = None,
                           on_delta: Callable[[str], None] | None = None) -> tuple[str, dict[str, Any]]:
    """OpenAI 兼容 SSE 流式调用（严格使用 readline() 避免 Python urllib 缓冲阻塞）。"""
    candidates = _resolve_candidates(llm_cfg, failed_providers)
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    last_exc: Exception | None = None

    for prov in candidates:
        base_url = str(prov.get("base_url") or "").rstrip("/")
        model = str(prov.get("model") or "")
        api_key = str(prov.get("api_key") or "")
        if not base_url or not model or not api_key:
            continue
        body = json.dumps({
            "model": model,
            "temperature": temperature,
            "stream": True,
            "messages": messages,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        chunks: list[str] = []
        raw_fallback: list[str] = []
        saw_sse = False
        try:
            with open_fn(req, timeout=timeout) as resp:
                while True:
                    raw_line = resp.readline() if hasattr(resp, "readline") else b""
                    if not raw_line:
                        if not raw_fallback and not chunks and not saw_sse and not hasattr(resp, "readline"):
                            raw_fallback.append(resp.read().decode("utf-8", errors="replace"))
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        saw_sse = True
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            obj = json.loads(payload)
                        except ValueError:
                            continue
                        choice = (obj.get("choices") or [{}])[0]
                        delta = ((choice.get("delta") or {}).get("content")) or ((choice.get("message") or {}).get("content")) or ""
                        if delta:
                            chunks.append(delta)
                            if on_delta:
                                on_delta(delta)
                    elif not saw_sse:
                        raw_fallback.append(line)

            if not chunks and raw_fallback:
                try:
                    full_obj = json.loads("".join(raw_fallback))
                    content = (((full_obj.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
                    if content:
                        chunks.append(content)
                        if on_delta:
                            on_delta(content)
                except ValueError:
                    pass

            full_text = "".join(chunks)
            if not full_text.strip():
                raise ValueError(f"{prov['name']} 流式返回为空")
            return full_text, {"name": prov["name"], "model": model, "base_url": base_url}
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if not chunks and _should_retry_http_error(exc, str(prov["name"]), failed_providers):
                continue
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError) as exc:
            last_exc = exc
            if not chunks:
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("LLM 流式调用失败")


def _infer_polarity(text: str) -> str:
    low = (text or "").lower()
    bull = sum(1 for w in _BULL_WORDS if w in low)
    bear = sum(1 for w in _BEAR_WORDS if w in low)
    if bull > 0 and bear > 0:
        return "mixed"
    if bull > bear:
        return "bullish"
    if bear > bull:
        return "bearish"
    return "neutral"


def _extract_rule_bullets(text: str, title: str = "", limit: int = 3) -> list[str]:
    bullets: list[str] = []
    paras = cleaner.split_paragraphs(text, max_chunk_chars=360)
    for p in paras:
        sents = [s.strip() for s in _SENT_SPLIT_RE.split(p) if len(s.strip()) >= 12]
        cand = sents[0] if sents else p
        cand = " ".join(cand.split())
        if len(cand) > 130:
            cand = cand[:127] + "..."
        if cand and cand != title and cand not in bullets:
            bullets.append(cand)
        if len(bullets) >= limit:
            break
    if not bullets and title:
        bullets.append(title[:130])
    return bullets


def enrich_item_rule(item: dict[str, Any]) -> dict[str, Any]:
    """零 Token 确定性结构化摘要、事件聚类键与可证伪检查标准。"""
    clean = " ".join((item.get("clean_text") or "").split())
    stripped = _PREFIX_RE.sub("", clean).strip() or clean
    title = (item.get("title") or "").strip()
    summary_base = f"【{title}】{stripped}" if (title and title not in stripped[: len(title) + 4]) else stripped
    summary = summary_base[:117] + "..." if len(summary_base) > 120 else summary_base

    date_part = str(item.get("published_at") or "")[:10] or "unknown"
    syms = item.get("symbols") or []
    secs = item.get("sectors") or []
    if syms:
        key_part = syms[0].get("code") or syms[0].get("name") or "market"
    elif secs:
        key_part = secs[0]
    else:
        key_part = "macro"
    event_key = f"{date_part}:{key_part}"
    polarity = _infer_polarity(f"{title} {clean}")
    bullets = _extract_rule_bullets(item.get("clean_text") or "", title=title)

    sym_labels = "、".join(s.get("display") or s.get("name") or s.get("code") for s in syms[:3])
    if sym_labels:
        ver_crit = f"核对 {sym_labels} 官方公告/交易所互动或主流券商供应链纪要是否出现交叉印证；对照当前盘面涨跌幅是否已提前 Price-In。"
        fal_crit = "若公司发布澄清公告、主要客户/机构公开否认或对应标的放量跌破关键均线支撑，则本传闻证伪。"
    elif secs:
        sec_str = "、".join(secs[:2])
        ver_crit = f"核对 {sec_str} 核心龙头及上游报价/监管官网是否在 24–72 小时内给出官方口径。"
        fal_crit = "若权威部委/官方媒体辟谣或行业高频数据反向走弱，则按噪音处理。"
    else:
        ver_crit = "核对权威媒体后续追踪及宏观指标日历落地值。"
        fal_crit = "若单一信源无二源交叉印证且 24h 内无后续进展，归为市场噪音。"

    return {
        "status": "rule_done",
        "summary": summary,
        "event_key": event_key,
        "polarity": polarity,
        "payload": {
            "mode": "rule",
            "summary_bullets": bullets,
            "verification_criteria": ver_crit,
            "falsification_criteria": fal_crit,
            "confidence": "low" if item.get("source_tier") == "T3" else "medium",
        },
    }


def _extract_json_block(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.IGNORECASE | re.DOTALL).strip()
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        s = s[start : end + 1]
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("LLM 返回非 JSON 对象")
    return data


def enrich_item_llm(item: dict[str, Any], llm_cfg: dict[str, Any], *,
                    failed_providers: set[str] | None = None,
                    opener: Any = None) -> dict[str, Any]:
    if not llm_cfg.get("has_api_key") and not llm_cfg.get("api_key"):
        raise RuntimeError("未配置 LLM API Key")
    syms = ", ".join((s.get("display") or s.get("name") or s.get("code")) for s in (item.get("symbols") or [])) or "无"
    secs = ", ".join(item.get("sectors") or []) or "无"
    title = (item.get("title") or "").strip()
    clean_text = (item.get("clean_text") or "").strip()
    lang = item.get("lang") or cleaner.detect_language((title + "\n" + clean_text).strip())
    short_thr = int(llm_cfg.get("short_text_threshold") or 280)
    is_short_non_zh = (lang != "zh" and 0 < len(clean_text) < short_thr)

    extra_schema = (
        ',"translated_text":"忠实完整的简体中文直译（保留所有数值/时间/实体名称）"'
        if is_short_non_zh else ""
    )
    prompt = (
        "你是冷静客观的买方投研情报加工助手。请将下面这条市场快讯/文章提炼为严格 JSON（不要输出 JSON 以外的文字）。\n"
        "规范：\n"
        "1. 提及任何股票/ETF/指数必须保留“名称（纯代码）”格式；严禁夸张情绪词汇；\n"
        "2. 保留核心数据点、百分比、时间窗口与因果条件；\n"
        "3. 若原文为英文，title_zh 给出简洁准确的中文标题；若原文已是中文，title_zh 可留空。\n"
        f"语种：{lang} | 信源等级：{item.get('source_tier')} | 平台：{item.get('platform')} | 作者：{item.get('author_name')} | 时间：{item.get('published_at')}\n"
        f"已识别标的：{syms} | 赛道：{secs}\n"
        f"标题：{title}\n"
        f"正文：{clean_text[:2400]}\n\n"
        '请输出如下键的 JSON：{"title_zh":"中文标题(中文原文可空)","summary":"<=100字去水分客观摘要",'
        '"summary_bullets":["要点1(<=45字)","要点2(<=45字)","要点3(<=45字)"],'
        '"event_key":"YYYY-MM-DD:主题英文或简短标识","polarity":"bullish|bearish|neutral|mixed",'
        '"verification_criteria":"可验证标准","falsification_criteria":"可证伪标准",'
        f'"confidence":"high|medium|low"{extra_schema}}}'
    )
    content, used = call_chat_completion(
        [
            {"role": "system", "content": "Output valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        llm_cfg,
        temperature=0.1,
        timeout=35.0,
        failed_providers=failed_providers,
        opener=opener,
    )
    parsed = _extract_json_block(content)
    pol = str(parsed.get("polarity") or "neutral").lower()
    if pol not in ("bullish", "bearish", "neutral", "mixed"):
        pol = "neutral"
    summary = str(parsed.get("summary") or "")[:200]
    raw_bullets = parsed.get("summary_bullets")
    bullets = [str(b).strip()[:120] for b in raw_bullets if str(b).strip()][:3] if isinstance(raw_bullets, list) else []
    if not bullets and summary:
        bullets = [summary]
    title_zh = str(parsed.get("title_zh") or "").strip()[:160] or None
    translated_text = str(parsed.get("translated_text") or "").strip()[:1200] or None if is_short_non_zh else None
    engine_label = f"{used['name']}:{used['model']}"

    return {
        "status": "done",
        "summary": summary,
        "event_key": str(parsed.get("event_key") or "")[:80],
        "polarity": pol,
        "title_zh": title_zh,
        "translated_text": translated_text,
        "translation_engine": engine_label if (translated_text or title_zh) else None,
        "payload": {
            "mode": "llm",
            "provider": used["name"],
            "model": used["model"],
            "summary_bullets": bullets,
            "verification_criteria": str(parsed.get("verification_criteria") or ""),
            "falsification_criteria": str(parsed.get("falsification_criteria") or ""),
            "confidence": str(parsed.get("confidence") or "medium"),
        },
    }


def run_enrichment(*, mode: str = "auto", limit: int | None = None, min_score: float | None = None,
                   include_rule: bool = False, db_path: Any = None, sources_path: Any = None,
                   secrets_dir: Any = None, opener: Any = None,
                   progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    if mode not in ("auto", "llm", "rule"):
        raise ValueError(f"非法加工模式: {mode}")
    cfg = config.load_sources(sources_path)
    llm_cfg = load_llm_config(cfg, secrets_dir=secrets_dir)
    if mode == "llm" and not llm_cfg["has_api_key"]:
        return {
            "status": "NO_API_KEY",
            "mode": "llm",
            "processed": 0,
            "errors": 0,
            "message": "未检测到 LLM API Key：请设置 GEMINI_API_KEY / DEEPSEEK_API_KEY，或创建 StreetWire/secrets/llm.json",
        }
    actual_mode = "llm" if (mode == "llm" or (mode == "auto" and llm_cfg["has_api_key"])) else "rule"
    lim = int(limit if limit is not None else llm_cfg["batch_size"])
    mscore = float(min_score if min_score is not None else llm_cfg["min_importance_score"])
    notify = progress or (lambda _e: None)

    store.init_db(db_path)
    processed = 0
    errors = 0
    last_err = ""
    failed_providers: set[str] = set()
    with store.get_connection(db_path) as conn:
        items = store.query_pending_enrichment(
            conn, min_score=mscore, limit=lim, include_rule=(include_rule or actual_mode == "llm"),
        )
        total = len(items)
        for idx, it in enumerate(items, start=1):
            notify({"done": idx - 1, "total": total, "item_id": it["id"], "mode": actual_mode})
            try:
                res = (enrich_item_llm(it, llm_cfg, failed_providers=failed_providers, opener=opener)
                       if actual_mode == "llm" else enrich_item_rule(it))
                store.update_llm_result(
                    conn, it["id"], status=res["status"], summary=res["summary"],
                    event_key=res["event_key"], polarity=res["polarity"], payload=res["payload"],
                    title_zh=res.get("title_zh"),
                    translated_text=res.get("translated_text"),
                    translation_engine=res.get("translation_engine"),
                )
                processed += 1
            except urllib.error.HTTPError as exc:
                errors += 1
                last_err = f"HTTP {exc.code}: {exc.reason}"
                if exc.code in (401, 403, 429):
                    break
            except ValueError as exc:
                errors += 1
                last_err = f"{type(exc).__name__}: {exc}"
                store.update_llm_result(
                    conn, it["id"], status="error", summary=None,
                    event_key=None, polarity=None, payload={"error": last_err},
                )
            except (urllib.error.URLError, RuntimeError, TimeoutError, socket.timeout, OSError) as exc:
                errors += 1
                last_err = f"{type(exc).__name__}: {exc}"
                if failed_providers and len(failed_providers) >= len(llm_cfg.get("active_providers") or []):
                    break

    return {
        "status": "OK" if processed > 0 or errors == 0 else "ERROR",
        "mode": actual_mode,
        "provider": llm_cfg["provider"],
        "processed": processed,
        "errors": errors,
        "failed_providers": sorted(failed_providers),
        "last_error": last_err,
    }


def triage_short_batch_llm(items: list[dict[str, Any]], llm_cfg: dict[str, Any], *,
                           failed_providers: set[str] | None = None,
                           opener: Any = None) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """把多条短英文快讯打包为 1 次 LLM 请求，批量产出中文直译、客观摘要与极性。"""
    if not items:
        return {}, {}
    packed = []
    for it in items:
        syms = ", ".join(
            (s.get("display") or s.get("name") or s.get("code"))
            for s in (it.get("symbols") or [])
        ) or "无"
        packed.append({
            "id": int(it["id"]),
            "source": str(it.get("author_name") or it.get("platform") or ""),
            "symbols": syms,
            "title": str(it.get("title") or "")[:160],
            "text": str(it.get("clean_text") or "")[:450],
        })

    prompt = (
        "你是冷静客观的买方投研情报批量分流器。请把下面多条英文市场短讯逐条翻译并提炼为严格 JSON（不要 Markdown 之外文字）。\n"
        "规范：\n"
        "1. 每条输出必须严格保留对应的数字 id，不要遗漏或合并条目；\n"
        "2. translated_text 忠实完整直译原文，保留所有数字、百分比、日期与标的（若已匹配股票/ETF请保持“名称（纯代码）”格式）；\n"
        "3. summary 控制在 60 字以内客观提炼；无独立标题时 title_zh 可留空。\n"
        f"待处理快讯数组：{json.dumps(packed, ensure_ascii=False)}\n\n"
        '请输出如下键的 JSON：{"items":[{"id":123,"title_zh":"","translated_text":"完整简体中文直译",'
        '"summary":"<=60字客观中文要点","polarity":"bullish|bearish|neutral|mixed","event_key":"YYYY-MM-DD:topic"}]}'
    )
    content, used = call_chat_completion(
        [
            {"role": "system", "content": "Output valid JSON only. Keep every input item id exact."},
            {"role": "user", "content": prompt},
        ],
        llm_cfg,
        temperature=0.1,
        timeout=45.0,
        failed_providers=failed_providers,
        opener=opener,
    )
    parsed = _extract_json_block(content)
    raw_items = parsed.get("items")
    by_id: dict[int, dict[str, Any]] = {}
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            try:
                iid = int(entry.get("id"))
            except (TypeError, ValueError):
                continue
            pol = str(entry.get("polarity") or "neutral").lower()
            if pol not in ("bullish", "bearish", "neutral", "mixed"):
                pol = "neutral"
            by_id[iid] = {
                "title_zh": str(entry.get("title_zh") or "").strip()[:160] or None,
                "translated_text": str(entry.get("translated_text") or "").strip()[:1200],
                "summary": str(entry.get("summary") or "").strip()[:200],
                "polarity": pol,
                "event_key": str(entry.get("event_key") or "").strip()[:80],
            }
    return by_id, used
