"""StreetWire Phase 2 结构化加工层：OpenAI 兼容 LLM 批处理 + 零 Token 确定性规则兜底。"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import intel_config as config
import intel_store as store

_ENV_CANDIDATES = ("STREETWIRE_LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "MOONSHOT_API_KEY")
_PREFIX_RE = re.compile(r"^(?:【[^】]{1,40}】)?(?:(?:财联社|金十数据|华尔街见闻)\d{1,2}月\d{1,2}日[电讯][，,]?)?")

_BULL_WORDS = ("上调", "超预期", "中标", "大单", "回购", "增持", "放量", "降息", "降准", "突破", "获批",
               "surge", "beat", "upgrade", "rate cut", "approval", "record high", "rally")
_BEAR_WORDS = ("下调", "不及预期", "减持", "立案", "处罚", "制裁", "关税", "实体清单", "暴跌", "亏损", "推迟",
               "tariff", "sanction", "downgrade", "miss", "lawsuit", "delay", "rate hike", "cut guidance")


def load_llm_config(sources_cfg: dict[str, Any] | None = None,
                    secrets_dir: str | Path | None = None) -> dict[str, Any]:
    meta_cfg = dict(((sources_cfg or {}).get("meta") or {}).get("llm_enrichment") or {})
    sec_dir = Path(secrets_dir) if secrets_dir else config.SECRETS_DIR
    sec_file = sec_dir / "llm.json"
    file_cfg: dict[str, Any] = {}
    if sec_file.exists():
        try:
            file_cfg = json.loads(sec_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            file_cfg = {}

    merged = {
        "enabled": bool(meta_cfg.get("enabled", False)),
        "provider": file_cfg.get("provider") or meta_cfg.get("provider") or "openai_compatible",
        "base_url": str(file_cfg.get("base_url") or meta_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/"),
        "model": str(file_cfg.get("model") or meta_cfg.get("model") or "gpt-4o-mini"),
        "api_key_env": str(file_cfg.get("api_key_env") or meta_cfg.get("api_key_env") or "STREETWIRE_LLM_API_KEY"),
        "min_importance_score": float(meta_cfg.get("min_importance_score", 40.0)),
        "batch_size": int(meta_cfg.get("batch_size", 20)),
    }
    api_key = str(file_cfg.get("api_key") or "").strip()
    key_source = "secrets/llm.json" if api_key else ""
    if not api_key:
        env_names = [merged["api_key_env"], *[e for e in _ENV_CANDIDATES if e != merged["api_key_env"]]]
        for ename in env_names:
            val = (os.environ.get(ename) or "").strip()
            if val:
                api_key = val
                key_source = f"env:{ename}"
                break
    merged["api_key"] = api_key
    merged["has_api_key"] = bool(api_key)
    merged["key_source"] = key_source
    return merged


def sanitize_llm_config(llm_cfg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in llm_cfg.items() if k != "api_key"}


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

    sym_labels = "、".join(s.get("display") or s.get("name") or s.get("code") for s in syms[:3])
    if sym_labels:
        ver_crit = f"核对 {sym_labels} 官方公告/交易所互动或主流券商供应链纪要是否出现交叉印证；对照当前盘面涨跌幅是否已提前 Price-In。"
        fal_crit = f"若公司发布澄清公告、主要客户/机构公开否认或对应标的放量跌破关键均线支撑，则本传闻证伪。"
    elif secs:
        sec_str = "、".join(secs[:2])
        ver_crit = f"核对 {sec_str} 核心龙头及上游报价/监管官网是否在 24–72 小时内给出官方口径。"
        fal_crit = f"若权威部委/官方媒体辟谣或行业高频数据反向走弱，则按噪音处理。"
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


def enrich_item_llm(item: dict[str, Any], llm_cfg: dict[str, Any], *, opener: Any = None) -> dict[str, Any]:
    api_key = llm_cfg.get("api_key") or ""
    if not api_key:
        raise RuntimeError("未配置 LLM API Key")
    syms = ", ".join((s.get("display") or s.get("name") or s.get("code")) for s in (item.get("symbols") or [])) or "无"
    secs = ", ".join(item.get("sectors") or []) or "无"
    prompt = (
        "你是冷静客观的买方投研情报加工助手。请将下面这条市场快讯/传闻提炼为严格 JSON（不要 Markdown 代码块之外的多余文字）。\n"
        "规范：提及任何股票/ETF/指数必须保留“名称（纯代码）”格式；严禁夸张情绪词汇；给出可客观验证和证伪的标准。\n"
        f"信源等级：{item.get('source_tier')} | 平台：{item.get('platform')} | 作者：{item.get('author_name')} | 时间：{item.get('published_at')}\n"
        f"已识别标的：{syms} | 赛道：{secs}\n"
        f"标题：{item.get('title') or ''}\n"
        f"正文：{(item.get('clean_text') or '')[:1500]}\n\n"
        '请输出如下键的 JSON：{"summary":"<=100字去水分客观摘要","event_key":"YYYY-MM-DD:主题英文或简短标识",'
        '"polarity":"bullish|bearish|neutral|mixed","verification_criteria":"可验证标准",'
        '"falsification_criteria":"可证伪标准","confidence":"high|medium|low"}'
    )
    body = json.dumps({
        "model": llm_cfg["model"],
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": "Output valid JSON only."},
            {"role": "user", "content": prompt},
        ],
    }, ensure_ascii=False).encode("utf-8")
    url = f"{llm_cfg['base_url']}/chat/completions"
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=25) as resp:
        raw_resp = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = (((raw_resp.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
    parsed = _extract_json_block(content)
    pol = str(parsed.get("polarity") or "neutral").lower()
    if pol not in ("bullish", "bearish", "neutral", "mixed"):
        pol = "neutral"
    return {
        "status": "done",
        "summary": str(parsed.get("summary") or "")[:200],
        "event_key": str(parsed.get("event_key") or "")[:80],
        "polarity": pol,
        "payload": {
            "mode": "llm",
            "model": llm_cfg["model"],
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
            "message": f"未检测到 LLM API Key：请设置环境变量 {llm_cfg['api_key_env']} 或创建 StreetWire/secrets/llm.json",
        }
    actual_mode = "llm" if (mode == "llm" or (mode == "auto" and llm_cfg["has_api_key"])) else "rule"
    lim = int(limit if limit is not None else llm_cfg["batch_size"])
    mscore = float(min_score if min_score is not None else llm_cfg["min_importance_score"])
    notify = progress or (lambda _e: None)

    store.init_db(db_path)
    processed = 0
    errors = 0
    last_err = ""
    with store.get_connection(db_path) as conn:
        items = store.query_pending_enrichment(
            conn, min_score=mscore, limit=lim, include_rule=(include_rule or actual_mode == "llm"),
        )
        total = len(items)
        for idx, it in enumerate(items, start=1):
            notify({"done": idx - 1, "total": total, "item_id": it["id"], "mode": actual_mode})
            try:
                res = enrich_item_llm(it, llm_cfg, opener=opener) if actual_mode == "llm" else enrich_item_rule(it)
                store.update_llm_result(
                    conn, it["id"], status=res["status"], summary=res["summary"],
                    event_key=res["event_key"], polarity=res["polarity"], payload=res["payload"],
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
            except (urllib.error.URLError, RuntimeError, OSError) as exc:
                errors += 1
                last_err = f"{type(exc).__name__}: {exc}"
        conn.commit()
    notify({"done": total, "total": total, "item_id": None, "mode": actual_mode})
    return {
        "status": "PARTIAL" if errors else "OK",
        "mode": actual_mode,
        "processed": processed,
        "total_candidates": total,
        "errors": errors,
        "last_error": last_err,
    }
