"""StreetWire 三期分析层：信源真实胜率（Hit Rate）排行榜、首发抢跑统计与自动升降级建议。"""

from __future__ import annotations

import sqlite3
from typing import Any

import intel_config as config
import intel_store as store

_PROMOTE_MAP = {"T3": "T2", "T2": "T1"}
_DEMOTE_MAP = {"T1": "T2", "T2": "T3"}


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den > 0 else None


def _recommend(src: dict[str, Any], *, decided: int, noise: int,
               hit_rate: float | None, noise_rate: float | None) -> tuple[str, str]:
    tier = src.get("tier", "T3")
    if decided + noise < 5:
        return "INSUFFICIENT_DATA", f"已核验样本不足 5 条（当前 {decided + noise} 条），继续积累人工打标"
    if noise_rate is not None and decided + noise >= 8 and (noise_rate >= 0.50 or (decided >= 5 and (hit_rate or 0) <= 0.20)):
        return "MUTE", f"高噪/低胜率（噪音率 {noise_rate:.0%}，命中率 {hit_rate:.0%}），建议切为 on_demand 或停用" if hit_rate is not None \
            else f"噪音率过高（{noise_rate:.0%}），建议切为 on_demand 或停用"
    if tier in _PROMOTE_MAP and decided >= 5 and hit_rate is not None and hit_rate >= 0.70 and (noise_rate or 0) <= 0.20:
        return "PROMOTE", f"命中率 {hit_rate:.0%}（{decided} 条已裁决），建议由 {tier} 晋升至 {_PROMOTE_MAP[tier]}"
    if tier in _DEMOTE_MAP and decided >= 5 and hit_rate is not None and hit_rate <= 0.35:
        return "DEMOTE", f"命中率偏低（{hit_rate:.0%}），建议由 {tier} 降级至 {_DEMOTE_MAP[tier]}"
    return "KEEP", "表现稳定，维持当前分级"


def compute_leaderboard(conn: sqlite3.Connection, sources_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    w7 = store.hours_ago_iso(24 * 7)
    w30 = store.hours_ago_iso(24 * 30)

    agg: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        """SELECT i.source_id,
                  COUNT(*) AS total,
                  SUM(CASE WHEN i.published_at>=? THEN 1 ELSE 0 END) AS last7d,
                  SUM(CASE WHEN i.published_at>=? THEN 1 ELSE 0 END) AS last30d,
                  SUM(CASE WHEN i.verify_status='confirmed' THEN 1 ELSE 0 END) AS confirmed,
                  SUM(CASE WHEN i.verify_status='refuted' THEN 1 ELSE 0 END) AS refuted,
                  SUM(CASE WHEN i.verify_status='noise' THEN 1 ELSE 0 END) AS noise,
                  SUM(CASE WHEN i.verify_status='unverified' THEN 1 ELSE 0 END) AS unverified,
                  AVG(i.importance_score) AS avg_score,
                  SUM(CASE WHEN i.dup_of_id IS NULL AND i.cluster_source_count>=2 THEN 1 ELSE 0 END) AS first_mover_count,
                  SUM(CASE WHEN (i.dup_of_id IS NULL AND i.cluster_source_count>=2)
                             OR COALESCE(m.cluster_source_count, 1)>=2 THEN 1 ELSE 0 END) AS corroborated_count
           FROM intel_items i
           LEFT JOIN intel_items m ON i.dup_of_id = m.id
           GROUP BY i.source_id""",
        (w7, w30),
    ):
        agg[r["source_id"]] = dict(r)

    tier_w = {k: float(v.get("weight", 0)) for k, v in (sources_cfg.get("tier_definitions") or {}).items()}
    rows: list[dict[str, Any]] = []
    for src in sources_cfg.get("sources") or []:
        sid = src["id"]
        st = agg.get(sid) or {}
        total = int(st.get("total") or 0)
        confirmed = int(st.get("confirmed") or 0)
        refuted = int(st.get("refuted") or 0)
        noise = int(st.get("noise") or 0)
        decided = confirmed + refuted
        hit_rate = _rate(confirmed, decided)
        noise_rate = _rate(noise, decided + noise)
        rec, reason = _recommend(src, decided=decided, noise=noise, hit_rate=hit_rate, noise_rate=noise_rate)
        first_movers = int(st.get("first_mover_count") or 0)
        corroborated = int(st.get("corroborated_count") or 0)
        quality_score = round(
            (hit_rate * 60.0 if hit_rate is not None else tier_w.get(src["tier"], 25) * 0.4)
            + min(20.0, first_movers * 2.0)
            + (1.0 - (noise_rate or 0.0)) * 20.0,
            1,
        )
        rows.append({
            "source_id": sid,
            "name": src.get("name") or sid,
            "platform": src["platform"],
            "handle": src["handle"],
            "tier": src["tier"],
            "mode": src.get("mode", "daily"),
            "enabled": bool(src.get("enabled", True)),
            "total": total,
            "last7d": int(st.get("last7d") or 0),
            "last30d": int(st.get("last30d") or 0),
            "confirmed": confirmed,
            "refuted": refuted,
            "noise": noise,
            "unverified": int(st.get("unverified") or 0),
            "decided": decided,
            "hit_rate": hit_rate,
            "noise_rate": noise_rate,
            "corroborated_count": corroborated,
            "first_mover_count": first_movers,
            "avg_importance": round(float(st.get("avg_score") or 0.0), 1),
            "quality_score": quality_score,
            "recommendation": rec,
            "recommendation_reason": reason,
        })

    order_map = {"PROMOTE": 0, "KEEP": 1, "INSUFFICIENT_DATA": 2, "DEMOTE": 3, "MUTE": 4}
    rows.sort(key=lambda r: (
        r["hit_rate"] is None,
        -(r["hit_rate"] or 0.0),
        order_map.get(r["recommendation"], 9),
        -r["first_mover_count"],
        -r["total"],
    ))
    return rows


def apply_recommendation(cfg: dict[str, Any], source_id: str, recommendation: str) -> dict[str, Any]:
    src = next((s for s in cfg.get("sources") or [] if s["id"] == source_id), None)
    if src is None:
        raise ValueError(f"未知信源: {source_id}")
    patch: dict[str, Any] = {"id": source_id}
    if recommendation == "PROMOTE":
        nxt = _PROMOTE_MAP.get(src["tier"])
        if not nxt:
            raise ValueError(f"信源 {source_id} 当前已为 {src['tier']}，无法继续自动晋升")
        patch["tier"] = nxt
    elif recommendation == "DEMOTE":
        nxt = _DEMOTE_MAP.get(src["tier"])
        if not nxt:
            raise ValueError(f"信源 {source_id} 当前已为 {src['tier']}，无法继续自动降级")
        patch["tier"] = nxt
    elif recommendation == "MUTE":
        patch["mode"] = "on_demand"
    else:
        raise ValueError(f"评级 {recommendation} 无需变更配置")
    return config.upsert_source(cfg, patch)
