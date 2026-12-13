"""StreetWire 确定性清洗层：文本规范化、两级去重指纹、实体/板块匹配、可解释重要度。零 LLM、零第三方依赖。"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from intel_config import BUCKET_PRIORITY, EntityIndex

_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_BREAK_RE = re.compile(r"<\s*/?\s*(?:p|h[1-6]|blockquote|section|article)\b[^>]*>", re.IGNORECASE)
_BR_RE = re.compile(r"<\s*br\s*/?>|<\s*/?\s*(?:div|li)\b[^>]*>", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)】]+")
_TRACK_PARAMS = {"s", "t", "ref_src", "ref_url", "fbclid", "gclid", "spm", "from", "src"}
_CLS_PREFIX_RE = re.compile(r"(?:财联社|金十数据|华尔街见闻)\d{1,2}月\d{1,2}日[电讯][，,]?")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")


def _strip_url_tracking(m: re.Match) -> str:
    url = m.group(0)
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                if not (k.lower().startswith("utm_") or k.lower() in _TRACK_PARAMS)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
    except ValueError:
        return url


def normalize_text(raw: str | None) -> str:
    """展示用文本：解 HTML 实体、保留段落换行、去标签与 URL 追踪参数、合并空白。不做 NFKC。"""
    if not raw:
        return ""
    text = html.unescape(str(raw))
    text = _BLOCK_BREAK_RE.sub("\n\n", text)
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _URL_RE.sub(_strip_url_tracking, text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip()


def dedup_key(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = _CLS_PREFIX_RE.sub("", t)
    return "".join(ch for ch in t if not (ch.isspace() or unicodedata.category(ch).startswith(("P", "S"))))


def content_hash(text: str) -> str:
    return hashlib.sha256(dedup_key(text).encode("utf-8")).hexdigest()


def simhash64(text: str) -> int | None:
    if len(dedup_key(text)) < 20:
        return None
    norm = _CLS_PREFIX_RE.sub("", unicodedata.normalize("NFKC", text or "").lower())
    feats: list[str] = []
    cjk_run = ""
    for ch in norm:
        if _CJK_RE.match(ch):
            cjk_run += ch
        else:
            if len(cjk_run) >= 2:
                feats.extend(cjk_run[i:i + 2] for i in range(len(cjk_run) - 1))
            cjk_run = ""
    if len(cjk_run) >= 2:
        feats.extend(cjk_run[i:i + 2] for i in range(len(cjk_run) - 1))
    feats.extend(_ASCII_WORD_RE.findall(norm))
    if not feats:
        return None
    acc = [0] * 64
    for f in feats:
        h = int.from_bytes(hashlib.md5(f.encode("utf-8")).digest()[:8], "big")
        for b in range(64):
            acc[b] += 1 if (h >> b) & 1 else -1
    out = 0
    for b in range(64):
        if acc[b] > 0:
            out |= 1 << b
    return out


def simhash_hex(v: int) -> str:
    return f"{v:016x}"


def simhash_from_hex(s: str) -> int:
    return int(s, 16)


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


@dataclass
class SymbolHit:
    code: str
    name: str
    bucket: str
    keyword: str


def match_entities(text: str, index: EntityIndex,
                   native_symbols: list[tuple[str, str]] | None = None) -> list[SymbolHit]:
    hits: dict[str, SymbolHit] = {}
    for code, name in native_symbols or []:
        bucket = index.buckets.get(code, "MARKET")
        disp = index.names.get(code) or name or code
        hits.setdefault(code, SymbolHit(code, disp, bucket, "原生标的"))
    for ent in index.entries:
        if ent.code in hits:
            continue
        if ent.pattern.search(text):
            hits[ent.code] = SymbolHit(ent.code, ent.name, ent.bucket, ent.alias)
    return sorted(hits.values(), key=lambda h: (BUCKET_PRIORITY.get(h.bucket, 9), h.code))


def match_sectors(text: str, index: EntityIndex) -> list[str]:
    found: list[str] = []
    low = text.lower()
    for sector, kws in index.sector_keywords.items():
        for kw in kws:
            if not kw:
                continue
            if kw.isascii():
                if re.search(r"(?<![A-Za-z0-9])" + re.escape(kw.lower()) + r"(?![A-Za-z0-9])", low):
                    found.append(sector)
                    break
            elif kw in text:
                found.append(sector)
                break
    return found


def _portfolio_weight(best_bucket: str | None, has_sector: bool) -> int:
    if best_bucket in ("L1", "L2"):
        return 100
    if best_bucket in ("WATCHLIST", "CORE"):
        return 75
    if best_bucket == "MACRO":
        return 60
    if has_sector:
        return 40
    if best_bucket == "MARKET":
        return 30
    return 15


def _corroboration_weight(source_count: int) -> int:
    if source_count >= 3:
        return 100
    if source_count == 2:
        return 65
    return 20


def compute_importance(tier_weight: float, best_bucket: str | None, has_sector: bool,
                       source_count: int, boost: float) -> float:
    p = _portfolio_weight(best_bucket, has_sector)
    c = _corroboration_weight(source_count)
    return round(0.45 * tier_weight + 0.35 * p + 0.15 * c + 0.05 * boost, 1)


def best_bucket_of(hits: list[SymbolHit]) -> str | None:
    if not hits:
        return None
    return min((h.bucket for h in hits), key=lambda b: BUCKET_PRIORITY.get(b, 9))


_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+")


def detect_language(text: str | None) -> str:
    """启发式语种识别：返回 'zh' / 'en' / 'other'。"""
    stripped = _URL_RE.sub("", text or "").strip()
    if not stripped:
        return "other"
    cjk_n = len(_CJK_RE.findall(stripped))
    latin_n = len(_LATIN_LETTER_RE.findall(stripped))
    total = cjk_n + latin_n
    if total == 0:
        return "other"
    if (cjk_n >= 10 and (cjk_n / total) >= 0.10) or (cjk_n > 0 and (cjk_n / total) >= 0.15):
        return "zh"
    if latin_n >= 6 or (latin_n > cjk_n and latin_n >= 3):
        return "en"
    return "other"


def _pack_long_line(line: str, max_chunk_chars: int) -> list[str]:
    if len(line) <= max_chunk_chars:
        return [line]
    sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(line) if s.strip()]
    if len(sents) <= 1:
        return [line[i:i + max_chunk_chars].strip()
                for i in range(0, len(line), max_chunk_chars) if line[i:i + max_chunk_chars].strip()]
    chunks: list[str] = []
    cur = ""
    for sent in sents:
        if len(sent) > max_chunk_chars:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.extend(_pack_long_line(sent, max_chunk_chars))
        elif not cur:
            cur = sent
        elif len(cur) + 1 + len(sent) <= max_chunk_chars:
            cur = f"{cur} {sent}"
        else:
            chunks.append(cur)
            cur = sent
    if cur:
        chunks.append(cur)
    return chunks


def split_paragraphs(text: str | None, max_chunk_chars: int = 900) -> list[str]:
    """按空行切分段落，超长段落按单换行与句界拆分，供逐段对齐翻译。"""
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r"\n\s*\n", str(text).strip()) if b.strip()]
    out: list[str] = []
    for blk in blocks:
        if len(blk) <= max_chunk_chars:
            out.append(blk)
            continue
        for ln in (s.strip() for s in blk.split("\n") if s.strip()):
            out.extend(_pack_long_line(ln, max_chunk_chars))
    return out
