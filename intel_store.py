"""StreetWire 独立 SQLite 存储层（tools/output 之外的 StreetWire/output/intel_history.db，WAL + FTS5 trigram）。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from intel_cleaner import compute_importance, detect_language, hamming, simhash_from_hex
from intel_config import BUCKET_PRIORITY, DEFAULT_DB_PATH, sanitize_url

TZ_CN = timezone(timedelta(hours=8))
VERIFY_STATUSES = {"unverified", "confirmed", "refuted", "noise"}


def now_cn_iso() -> str:
    return datetime.now(TZ_CN).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def hours_ago_iso(hours: float) -> str:
    return (datetime.now(TZ_CN) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+08:00")


@contextmanager
def get_connection(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    target = Path(db_path) if db_path else DEFAULT_DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            yield conn
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS intel_sources (
    source_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    handle TEXT,
    name TEXT,
    tier TEXT,
    sectors_json TEXT,
    enabled INTEGER DEFAULT 1,
    mode TEXT DEFAULT 'daily',
    last_cursor TEXT,
    last_fetched_at TEXT,
    consecutive_failures INTEGER DEFAULT 0,
    circuit_state TEXT DEFAULT 'OK',
    last_error TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS intel_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_uid TEXT NOT NULL UNIQUE,
    source_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    source_tier TEXT,
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    raw_text TEXT,
    clean_text TEXT NOT NULL DEFAULT '',
    url TEXT,
    media_urls_json TEXT,
    metrics_json TEXT,
    content_hash TEXT,
    simhash TEXT,
    dup_of_id INTEGER,
    cluster_size INTEGER DEFAULT 1,
    cluster_source_count INTEGER DEFAULT 1,
    matched_symbols_json TEXT,
    matched_sectors_json TEXT,
    tier_weight REAL DEFAULT 0,
    boost REAL DEFAULT 0,
    best_bucket TEXT,
    has_sector INTEGER DEFAULT 0,
    importance_score REAL DEFAULT 0,
    is_read INTEGER DEFAULT 0,
    is_starred INTEGER DEFAULT 0,
    verify_status TEXT DEFAULT 'unverified',
    user_note TEXT,
    evidence_url TEXT,
    llm_status TEXT DEFAULT 'pending',
    llm_summary TEXT,
    llm_event_key TEXT,
    llm_polarity TEXT,
    llm_payload_json TEXT,
    lang TEXT,
    title_zh TEXT,
    translated_text TEXT,
    translated_pairs_json TEXT,
    translation_engine TEXT
);

CREATE INDEX IF NOT EXISTS idx_items_pub ON intel_items(published_at);
CREATE INDEX IF NOT EXISTS idx_items_source ON intel_items(source_id);
CREATE INDEX IF NOT EXISTS idx_items_dup ON intel_items(dup_of_id);
CREATE INDEX IF NOT EXISTS idx_items_hash ON intel_items(content_hash);
CREATE INDEX IF NOT EXISTS idx_items_score ON intel_items(importance_score);

CREATE TABLE IF NOT EXISTS intel_item_symbols (
    item_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    portfolio_bucket TEXT,
    match_keyword TEXT,
    PRIMARY KEY (item_id, code),
    FOREIGN KEY (item_id) REFERENCES intel_items(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sym_code ON intel_item_symbols(code);

CREATE TABLE IF NOT EXISTS intel_fetch_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT,
    target_platform TEXT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,
    summary_json TEXT
);

CREATE TABLE IF NOT EXISTS intel_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    source_id TEXT,
    status TEXT NOT NULL,
    evidence_url TEXT,
    note TEXT,
    created_at TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS intel_items_fts USING fts5(
    title, clean_text, author_name,
    content='intel_items', content_rowid='id', tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS intel_items_ai AFTER INSERT ON intel_items BEGIN
    INSERT INTO intel_items_fts(rowid, title, clean_text, author_name)
    VALUES (new.id, new.title, new.clean_text, new.author_name);
END;
CREATE TRIGGER IF NOT EXISTS intel_items_ad AFTER DELETE ON intel_items BEGIN
    INSERT INTO intel_items_fts(intel_items_fts, rowid, title, clean_text, author_name)
    VALUES ('delete', old.id, old.title, old.clean_text, old.author_name);
END;
CREATE TRIGGER IF NOT EXISTS intel_items_au AFTER UPDATE OF title, clean_text, author_name ON intel_items BEGIN
    INSERT INTO intel_items_fts(intel_items_fts, rowid, title, clean_text, author_name)
    VALUES ('delete', old.id, old.title, old.clean_text, old.author_name);
    INSERT INTO intel_items_fts(rowid, title, clean_text, author_name)
    VALUES (new.id, new.title, new.clean_text, new.author_name);
END;
"""


def backfill_languages(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, title, clean_text FROM intel_items WHERE lang IS NULL OR lang=''"
    ).fetchall()
    for r in rows:
        body = ((r["title"] or "") + "\n" + (r["clean_text"] or "")).strip()
        conn.execute("UPDATE intel_items SET lang=? WHERE id=?", (detect_language(body), r["id"]))
    return len(rows)


def init_db(db_path: str | Path | None = None) -> Path:
    target = Path(db_path) if db_path else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(intel_items)")}
        for col in ("evidence_url", "lang", "title_zh", "translated_text",
                    "translated_pairs_json", "translation_engine"):
            if col not in cols:
                conn.execute(f"ALTER TABLE intel_items ADD COLUMN {col} TEXT")
        backfill_languages(conn)
    return target


# --------------------------------------------------------------------------- sources runtime state
def sync_sources(conn: sqlite3.Connection, cfg: dict[str, Any]) -> None:
    now = now_cn_iso()
    ids = []
    for s in cfg["sources"]:
        ids.append(s["id"])
        conn.execute(
            """INSERT INTO intel_sources(source_id, platform, handle, name, tier, sectors_json, enabled, mode, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_id) DO UPDATE SET platform=excluded.platform, handle=excluded.handle,
                 name=excluded.name, tier=excluded.tier, sectors_json=excluded.sectors_json,
                 enabled=excluded.enabled, mode=excluded.mode, updated_at=excluded.updated_at""",
            (s["id"], s["platform"], s["handle"], s.get("name", s["id"]), s["tier"],
             json.dumps(s.get("sectors", []), ensure_ascii=False), 1 if s.get("enabled", True) else 0,
             s.get("mode", "daily"), now),
        )
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM intel_sources WHERE source_id NOT IN ({marks})", ids)
    else:
        conn.execute("DELETE FROM intel_sources")


def get_source_states(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {r["source_id"]: dict(r) for r in conn.execute("SELECT * FROM intel_sources")}


def update_source_state(conn: sqlite3.Connection, source_id: str, status: str,
                        cursor: str | None, message: str | None) -> None:
    if status == "SKIPPED":
        return
    now = now_cn_iso()
    if status in ("OK", "EMPTY"):
        conn.execute(
            """UPDATE intel_sources SET circuit_state='OK', consecutive_failures=0, last_error=NULL,
               last_cursor=COALESCE(?, last_cursor), last_fetched_at=?, updated_at=? WHERE source_id=?""",
            (cursor, now, now, source_id))
    elif status in ("WARN", "ERROR"):
        conn.execute(
            """UPDATE intel_sources SET circuit_state='WARN', consecutive_failures=consecutive_failures+1,
               last_error=?, last_fetched_at=?, updated_at=? WHERE source_id=?""",
            (message, now, now, source_id))
    elif status.startswith("TRIPPED_"):
        conn.execute(
            """UPDATE intel_sources SET circuit_state=?, consecutive_failures=consecutive_failures+1,
               last_error=?, last_fetched_at=?, updated_at=? WHERE source_id=?""",
            (status, message, now, now, source_id))


def reset_circuit(conn: sqlite3.Connection, source_id: str | None = None, platform: str | None = None) -> int:
    sql = "UPDATE intel_sources SET circuit_state='OK', consecutive_failures=0, last_error=NULL, updated_at=?"
    args: list[Any] = [now_cn_iso()]
    conds = []
    if source_id:
        conds.append("source_id=?")
        args.append(source_id)
    if platform:
        conds.append("platform=?")
        args.append(platform)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return conn.execute(sql, args).rowcount


# --------------------------------------------------------------------------- runs
def start_run(conn: sqlite3.Connection, trigger: str, target_platform: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO intel_fetch_runs(trigger, target_platform, started_at, status) VALUES (?,?,?,?)",
        (trigger, target_platform or "all", now_cn_iso(), "RUNNING"))
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, summary: dict[str, Any]) -> None:
    conn.execute("UPDATE intel_fetch_runs SET finished_at=?, status=?, summary_json=? WHERE run_id=?",
                 (now_cn_iso(), status, json.dumps(summary, ensure_ascii=False), run_id))


def latest_runs(conn: sqlite3.Connection, n: int = 10) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM intel_fetch_runs ORDER BY run_id DESC LIMIT ?", (n,)):
        d = dict(r)
        try:
            d["summary"] = json.loads(d.pop("summary_json") or "{}")
        except ValueError:
            d["summary"] = {}
        out.append(d)
    return out


# --------------------------------------------------------------------------- items
_ITEM_COLS = [
    "item_uid", "source_id", "platform", "author_name", "source_tier", "published_at", "fetched_at",
    "title", "raw_text", "clean_text", "url", "media_urls_json", "metrics_json", "content_hash", "simhash",
    "dup_of_id", "matched_symbols_json", "matched_sectors_json", "tier_weight", "boost", "best_bucket",
    "has_sector", "importance_score", "llm_status", "lang",
]


def insert_item(conn: sqlite3.Connection, item: dict[str, Any]) -> int | None:
    vals = [item.get(c) for c in _ITEM_COLS]
    cols = ",".join(_ITEM_COLS)
    marks = ",".join("?" * len(_ITEM_COLS))
    cur = conn.execute(f"INSERT OR IGNORE INTO intel_items({cols}) VALUES ({marks})", vals)
    if cur.rowcount == 0:
        return None
    return int(cur.lastrowid)


def insert_symbols(conn: sqlite3.Connection, item_id: int, symbols: list[dict[str, Any]]) -> None:
    for s in symbols:
        conn.execute(
            "INSERT OR IGNORE INTO intel_item_symbols(item_id, code, name, portfolio_bucket, match_keyword) VALUES (?,?,?,?,?)",
            (item_id, s["code"], s.get("name"), s.get("bucket"), s.get("keyword")))


def _root_of(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    return int(row["dup_of_id"]) if row["dup_of_id"] else int(row["id"])


def find_by_hash(conn: sqlite3.Connection, chash: str, since_iso: str | None = None) -> int | None:
    sql = "SELECT id, dup_of_id FROM intel_items WHERE content_hash=?"
    args: list[Any] = [chash]
    if since_iso:
        sql += " AND fetched_at>=?"
        args.append(since_iso)
    sql += " ORDER BY id ASC LIMIT 1"
    row = conn.execute(sql, args).fetchone()
    return _root_of(conn, row) if row else None


def _parse_iso_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def find_near_dup(conn: sqlite3.Connection, simhash_int: int, since_iso: str, max_distance: int, *,
                  source_id: str | None = None, platform: str | None = None,
                  published_at: str | None = None, window_hours: float = 48.0,
                  symbol_codes: set[str] | None = None) -> int | None:
    if platform == "official":
        return None
    sql = """SELECT id, simhash, published_at, matched_symbols_json FROM intel_items
             WHERE dup_of_id IS NULL AND simhash IS NOT NULL AND platform != 'official' AND fetched_at>=?"""
    args: list[Any] = [since_iso]
    if source_id:
        sql += " AND source_id!=?"
        args.append(source_id)
    sql += " ORDER BY id DESC LIMIT 5000"
    rows = conn.execute(sql, args).fetchall()
    pub_dt = _parse_iso_dt(published_at)
    best: tuple[int, int] | None = None
    for r in rows:
        try:
            d = hamming(simhash_int, simhash_from_hex(r["simhash"]))
        except ValueError:
            continue
        if d > max_distance:
            continue
        if pub_dt is not None:
            cand_dt = _parse_iso_dt(r["published_at"])
            if cand_dt is not None and abs((pub_dt - cand_dt).total_seconds()) > window_hours * 3600:
                continue
        if symbol_codes:
            try:
                cand_syms = {s.get("code") for s in json.loads(r["matched_symbols_json"] or "[]") if s.get("code")}
            except ValueError:
                cand_syms = set()
            if cand_syms and symbol_codes.isdisjoint(cand_syms):
                continue
        if best is None or d < best[0]:
            best = (d, int(r["id"]))
    return best[1] if best else None


def update_cluster(conn: sqlite3.Connection, master_id: int) -> None:
    members = conn.execute(
        """SELECT id, source_id, tier_weight, boost, matched_symbols_json, matched_sectors_json
           FROM intel_items WHERE id=? OR dup_of_id=? ORDER BY id ASC""",
        (master_id, master_id)).fetchall()
    if not members:
        return
    n_sources = len({m["source_id"] for m in members})
    tier_w = max((m["tier_weight"] or 0) for m in members)
    boost = max((m["boost"] or 0) for m in members)

    merged_syms: dict[str, dict[str, Any]] = {}
    merged_secs: list[str] = []
    seen_secs: set[str] = set()
    for m in members:
        try:
            syms = json.loads(m["matched_symbols_json"] or "[]")
        except ValueError:
            syms = []
        for s in syms:
            code = s.get("code")
            if not code:
                continue
            old = merged_syms.get(code)
            if old is None or BUCKET_PRIORITY.get(s.get("bucket"), 9) < BUCKET_PRIORITY.get(old.get("bucket"), 9):
                merged_syms[code] = s
        try:
            secs = json.loads(m["matched_sectors_json"] or "[]")
        except ValueError:
            secs = []
        for sec in secs:
            if sec and sec not in seen_secs:
                seen_secs.add(sec)
                merged_secs.append(sec)

    sym_list = sorted(merged_syms.values(), key=lambda s: (BUCKET_PRIORITY.get(s.get("bucket"), 9), s["code"]))
    insert_symbols(conn, master_id, sym_list)
    best_bucket = min((s.get("bucket") for s in sym_list if s.get("bucket")),
                      key=lambda b: BUCKET_PRIORITY.get(b, 9), default=None)
    has_sector = bool(merged_secs)
    score = compute_importance(tier_w, best_bucket, has_sector, n_sources, boost)
    conn.execute(
        """UPDATE intel_items
           SET cluster_size=?, cluster_source_count=?, matched_symbols_json=?, matched_sectors_json=?,
               best_bucket=?, has_sector=?, importance_score=?
           WHERE id=?""",
        (len(members), n_sources, json.dumps(sym_list, ensure_ascii=False),
         json.dumps(merged_secs, ensure_ascii=False), best_bucket, 1 if has_sector else 0, score, master_id))


def _row_to_item(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    for k_json, k_out in (("matched_symbols_json", "symbols"), ("matched_sectors_json", "sectors"),
                          ("media_urls_json", "media_urls"), ("metrics_json", "metrics"),
                          ("llm_payload_json", "llm_payload"), ("translated_pairs_json", "translated_pairs")):
        raw = d.pop(k_json, None)
        default = {} if k_out == "metrics" else (None if k_out in ("llm_payload", "translated_pairs") else [])
        try:
            d[k_out] = json.loads(raw) if raw else default
        except ValueError:
            d[k_out] = default
    return d


def get_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM intel_items WHERE id=?", (item_id,)).fetchone()
    return _row_to_item(r) if r else None


_BUCKET_GROUPS = {"holdings": ("L1", "L2"), "watch": ("WATCHLIST", "CORE"), "macro": ("MACRO",)}


def query_items(conn: sqlite3.Connection, *, tiers: list[str] | None = None, platforms: list[str] | None = None,
                bucket: str = "all", symbol: str | None = None, sector: str | None = None,
                since_hours: float | None = None, q: str | None = None, only_unread: bool = False,
                only_starred: bool = False, collapse_dups: bool = True, sort: str = "time",
                event_key: str | None = None, polarity: str | None = None,
                limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    where: list[str] = []
    args: list[Any] = []
    if tiers:
        where.append(f"i.source_tier IN ({','.join('?' * len(tiers))})")
        args += tiers
    if platforms:
        where.append(f"i.platform IN ({','.join('?' * len(platforms))})")
        args += platforms
    if bucket in _BUCKET_GROUPS:
        bs = _BUCKET_GROUPS[bucket]
        where.append(f"i.id IN (SELECT item_id FROM intel_item_symbols WHERE portfolio_bucket IN ({','.join('?' * len(bs))}))")
        args += list(bs)
    if symbol:
        where.append("i.id IN (SELECT item_id FROM intel_item_symbols WHERE code=?)")
        args.append(symbol)
    if sector:
        where.append("i.matched_sectors_json LIKE ?")
        args.append(f'%"{sector}"%'.replace("\\", ""))
    if event_key:
        where.append("i.llm_event_key=?")
        args.append(event_key)
    if polarity:
        where.append("i.llm_polarity=?")
        args.append(polarity)
    if since_hours:
        where.append("i.published_at>=?")
        args.append(hours_ago_iso(since_hours))
    if q:
        q = q.strip()
        if len(q) >= 3:
            where.append("i.id IN (SELECT rowid FROM intel_items_fts WHERE intel_items_fts MATCH ?)")
            args.append('"' + q.replace('"', '""') + '"')
        elif q:
            like = f"%{q}%"
            where.append("(i.title LIKE ? OR i.clean_text LIKE ? OR i.author_name LIKE ?)")
            args += [like, like, like]
    if only_unread:
        where.append("i.is_read=0")
    if only_starred:
        where.append("i.is_starred=1")
    if collapse_dups:
        where.append("i.dup_of_id IS NULL")
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    order = ("i.importance_score DESC, i.published_at DESC, i.id DESC" if sort == "score"
             else "i.published_at DESC, i.id DESC")
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    total = conn.execute(f"SELECT COUNT(*) FROM intel_items i{wsql}", args).fetchone()[0]
    rows = conn.execute(
        f"SELECT i.* FROM intel_items i{wsql} ORDER BY {order} LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    return [_row_to_item(r) for r in rows], int(total)


def get_duplicates(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM intel_items WHERE dup_of_id=? ORDER BY published_at ASC", (item_id,)).fetchall()
    return [_row_to_item(r) for r in rows]


def update_item_flags(conn: sqlite3.Connection, item_id: int, *, is_read: bool | None = None,
                      is_starred: bool | None = None, verify_status: str | None = None,
                      user_note: str | None = None, evidence_url: str | None = None) -> bool:
    row = conn.execute("SELECT id, source_id FROM intel_items WHERE id=?", (item_id,)).fetchone()
    if not row:
        return False
    if verify_status is not None and verify_status not in VERIFY_STATUSES:
        raise ValueError(f"verify_status 非法: {verify_status}")
    sets, args = [], []
    if is_read is not None:
        sets.append("is_read=?")
        args.append(1 if is_read else 0)
    if is_starred is not None:
        sets.append("is_starred=?")
        args.append(1 if is_starred else 0)
    if verify_status is not None:
        sets.append("verify_status=?")
        args.append(verify_status)
    if user_note is not None:
        sets.append("user_note=?")
        args.append(user_note[:2000])
    if evidence_url is not None:
        clean_ev_url = sanitize_url(evidence_url)[:1000]
        sets.append("evidence_url=?")
        args.append(clean_ev_url)
    else:
        clean_ev_url = None
    if sets:
        conn.execute(f"UPDATE intel_items SET {', '.join(sets)} WHERE id=?", args + [item_id])
    if verify_status and verify_status != "unverified":
        conn.execute(
            "INSERT INTO intel_verifications(item_id, source_id, status, evidence_url, note, created_at) VALUES (?,?,?,?,?,?)",
            (item_id, row["source_id"], verify_status, clean_ev_url, user_note, now_cn_iso()))
    return True


def query_pending_enrichment(conn: sqlite3.Connection, *, min_score: float = 40.0,
                             limit: int = 20, include_rule: bool = False) -> list[dict[str, Any]]:
    statuses = ("pending", "rule_done") if include_rule else ("pending",)
    marks = ",".join("?" * len(statuses))
    rows = conn.execute(
        f"""SELECT * FROM intel_items
            WHERE dup_of_id IS NULL AND importance_score>=? AND llm_status IN ({marks})
            ORDER BY importance_score DESC, published_at DESC LIMIT ?""",
        [min_score, *statuses, max(1, min(int(limit), 100))],
    ).fetchall()
    return [_row_to_item(r) for r in rows]


def update_llm_result(conn: sqlite3.Connection, item_id: int, *, status: str,
                      summary: str | None, event_key: str | None, polarity: str | None,
                      payload: dict[str, Any] | None,
                      title_zh: str | None = None,
                      translated_text: str | None = None,
                      translation_engine: str | None = None) -> None:
    conn.execute(
        """UPDATE intel_items SET llm_status=?, llm_summary=?, llm_event_key=?,
           llm_polarity=?, llm_payload_json=?,
           title_zh=COALESCE(?, title_zh),
           translated_text=CASE WHEN translated_pairs_json IS NULL AND ? IS NOT NULL THEN ? ELSE translated_text END,
           translation_engine=CASE WHEN translated_pairs_json IS NULL AND ? IS NOT NULL THEN ? ELSE translation_engine END
           WHERE id=?""",
        (status, summary, event_key, polarity,
         json.dumps(payload, ensure_ascii=False) if payload is not None else None,
         title_zh or None,
         translated_text or None, translated_text or None,
         translation_engine or None, translation_engine or None,
         item_id),
    )


def update_translation(conn: sqlite3.Connection, item_id: int, *,
                       title_zh: str | None = None,
                       translated_text: str | None = None,
                       pairs: list[dict[str, Any]] | None = None,
                       engine: str | None = None) -> bool:
    row = conn.execute("SELECT id FROM intel_items WHERE id=?", (item_id,)).fetchone()
    if not row:
        return False
    sets, args = [], []
    if title_zh is not None:
        sets.append("title_zh=?")
        args.append(title_zh)
    if translated_text is not None:
        sets.append("translated_text=?")
        args.append(translated_text)
    if pairs is not None:
        sets.append("translated_pairs_json=?")
        args.append(json.dumps(pairs, ensure_ascii=False))
    if engine is not None:
        sets.append("translation_engine=?")
        args.append(engine)
    if sets:
        conn.execute(f"UPDATE intel_items SET {', '.join(sets)} WHERE id=?", args + [item_id])
    return True


def query_pending_translation(conn: sqlite3.Connection, *, min_score: float = 0.0,
                              limit: int = 20, include_translated: bool = False) -> list[dict[str, Any]]:
    cond = "" if include_translated else "AND (translated_text IS NULL OR translated_text='')"
    rows = conn.execute(
        f"""SELECT * FROM intel_items
            WHERE dup_of_id IS NULL AND lang='en' AND importance_score>=? {cond}
            ORDER BY importance_score DESC, published_at DESC LIMIT ?""",
        [min_score, max(1, min(int(limit), 100))],
    ).fetchall()
    return [_row_to_item(r) for r in rows]


def query_pending_triage(conn: sqlite3.Connection, *, since_hours: float | None = 24.0,
                         min_score: float = 0.0, short_threshold: int = 280,
                         limit: int = 80) -> dict[str, list[dict[str, Any]]]:
    lim = max(1, min(int(limit), 200))
    thr = max(1, int(short_threshold))
    base_args: list[Any] = [float(min_score)]
    time_cond = ""
    if since_hours is not None:
        time_cond = "AND published_at>=?"
        base_args.append(hours_ago_iso(float(since_hours)))
    order = "ORDER BY importance_score DESC, published_at DESC LIMIT ?"

    short_rows = conn.execute(
        f"""SELECT * FROM intel_items
            WHERE dup_of_id IS NULL AND lang='en' AND importance_score>=? {time_cond}
              AND length(clean_text) < ? AND (translated_text IS NULL OR translated_text='')
            {order}""",
        [*base_args, thr, lim],
    ).fetchall()
    long_sum_rows = conn.execute(
        f"""SELECT * FROM intel_items
            WHERE dup_of_id IS NULL AND lang='en' AND importance_score>=? {time_cond}
              AND length(clean_text) >= ? AND llm_status != 'done'
            {order}""",
        [*base_args, thr, lim],
    ).fetchall()
    holdings_rows = conn.execute(
        f"""SELECT * FROM intel_items
            WHERE dup_of_id IS NULL AND lang='en' AND importance_score>=? {time_cond}
              AND length(clean_text) >= ? AND best_bucket IN ('L1','L2')
              AND (translated_pairs_json IS NULL OR translated_pairs_json='')
            {order}""",
        [*base_args, thr, lim],
    ).fetchall()
    return {
        "short_pending": [_row_to_item(r) for r in short_rows],
        "long_summary_pending": [_row_to_item(r) for r in long_sum_rows],
        "holdings_full_pending": [_row_to_item(r) for r in holdings_rows],
    }


# --------------------------------------------------------------------------- stats
def source_stats(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    week = hours_ago_iso(24 * 7)
    for r in conn.execute("SELECT source_id, COUNT(*) AS n FROM intel_items GROUP BY source_id"):
        out.setdefault(r["source_id"], {})["total"] = r["n"]
    for r in conn.execute("SELECT source_id, COUNT(*) AS n FROM intel_items WHERE published_at>=? GROUP BY source_id", (week,)):
        out.setdefault(r["source_id"], {})["last7d"] = r["n"]
    for r in conn.execute(
        "SELECT source_id, verify_status, COUNT(*) AS n FROM intel_items "
        "WHERE verify_status IN ('confirmed','refuted','noise') GROUP BY source_id, verify_status"
    ):
        out.setdefault(r["source_id"], {})[r["verify_status"]] = r["n"]
    for v in out.values():
        for k in ("total", "last7d", "confirmed", "refuted", "noise"):
            v.setdefault(k, 0)
    return out


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    day = hours_ago_iso(24)
    total = conn.execute("SELECT COUNT(*) FROM intel_items").fetchone()[0]
    masters = conn.execute("SELECT COUNT(*) FROM intel_items WHERE dup_of_id IS NULL").fetchone()[0]
    unread = conn.execute("SELECT COUNT(*) FROM intel_items WHERE dup_of_id IS NULL AND is_read=0").fetchone()[0]
    last24 = conn.execute("SELECT COUNT(*) FROM intel_items WHERE dup_of_id IS NULL AND published_at>=?", (day,)).fetchone()[0]
    holdings24 = conn.execute(
        """SELECT COUNT(*) FROM intel_items WHERE dup_of_id IS NULL AND published_at>=? AND id IN
           (SELECT item_id FROM intel_item_symbols WHERE portfolio_bucket IN ('L1','L2'))""", (day,)).fetchone()[0]
    by_platform = {r["platform"]: r["n"] for r in conn.execute(
        "SELECT platform, COUNT(*) AS n FROM intel_items WHERE dup_of_id IS NULL GROUP BY platform")}
    return {"total_items": total, "master_items": masters, "unread": unread, "last24h": last24,
            "holdings_last24h": holdings24, "by_platform": by_platform}
