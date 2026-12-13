"""StreetWire（路边社）统一 CLI：login / fetch / status / export / reset / serve。"""

from __future__ import annotations

import argparse
import json
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path

STREETWIRE_DIR = Path(__file__).resolve().parent
if str(STREETWIRE_DIR) not in sys.path:
    sys.path.insert(0, str(STREETWIRE_DIR))

import intel_config as config  # noqa: E402
import intel_store as store  # noqa: E402
from providers import intel_browser  # noqa: E402


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def cmd_fetch(args) -> int:
    import intel_pipeline

    headless = True if args.headless else (False if args.headed else None)
    summary = intel_pipeline.run_fetch(platform=args.platform, source_id=args.source,
                                       include_on_demand=args.all_modes, force=args.force, headless=headless)
    print(f"run_id={summary['run_id']} 状态={summary['status']} 耗时={summary['elapsed_s']}s")
    print(f"{'信源':<24}{'状态':<20}{'拉取':>5}{'新增':>5}{'折叠':>5}{'已有':>5}  说明")
    for r in summary["sources"]:
        print(f"{r['source_id']:<24}{r['status']:<20}{r['fetched']:>5}{r['new']:>5}{r['dup_folded']:>5}{r['existing']:>5}  {r['message']}")
    t = summary["totals"]
    print(f"合计: 拉取 {t['fetched']} / 新增 {t['new']} / 折叠 {t['dup_folded']} / 已有 {t['existing']}")
    return 0


def cmd_status(_args) -> int:
    import intel_llm

    cfg = config.load_sources()
    llm_cfg = intel_llm.load_llm_config(cfg)
    store.init_db()
    with store.get_connection() as conn:
        store.sync_sources(conn, cfg)
        states = store.get_source_states(conn)
        sstats = store.source_stats(conn)
        st = store.stats(conn)
    print(f"DB: {config.DEFAULT_DB_PATH}  条目 {st['total_items']}（主条目 {st['master_items']}，未读 {st['unread']}）")
    print(f"playwright: {'可用' if intel_browser.playwright_available() else '未安装'} | 浏览器: {cfg['meta'].get('browser_channel')}")
    chain = " -> ".join(
        f"{p['name']}({'已配Key' if p['has_api_key'] else '未配Key'})"
        for p in (llm_cfg.get("providers") or [])
    ) or "未配置"
    print(f"LLM 链路: {chain}")
    _ctx, gen = config.load_price_context()
    print(f"Price-In 快照时间: {gen or '无'}")
    print(f"{'信源':<24}{'等级':<5}{'启用':<5}{'模式':<10}{'熔断':<20}{'条数':>6}  最后拉取 / 错误")
    for s in cfg["sources"]:
        r = states.get(s["id"], {})
        n = sstats.get(s["id"], {}).get("total", 0)
        print(f"{s['id']:<24}{s['tier']:<5}{'Y' if s.get('enabled', True) else 'N':<5}{s.get('mode', 'daily'):<10}"
              f"{r.get('circuit_state') or 'OK':<20}{n:>6}  {r.get('last_fetched_at') or '-'} {r.get('last_error') or ''}")
    return 0


def render_brief(rows: list[dict], runs: list[dict], hours: float, price_ctx: dict, snap_time: str | None,
                 cfg: dict, states: dict) -> str:
    L: list[str] = []
    L.append(f"# StreetWire 路边社简报（近 {hours:g} 小时）")
    L.append(f"\n生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | Price-In 快照：{snap_time or '无'}\n")
    L.append("## Source Audit Trail")
    for s in cfg["sources"]:
        if not s.get("enabled", True):
            continue
        r = states.get(s["id"], {})
        L.append(f"- {s['id']}（{s['tier']}）：{r.get('circuit_state') or 'OK'}，最后拉取 {r.get('last_fetched_at') or '-'}"
                 + (f"，{r['last_error']}" if r.get("last_error") else ""))

    def fmt(it: dict) -> str:
        sy = []
        for x in it["symbols"]:
            pc = price_ctx.get(x["code"])
            extra = f" {pc['pct']:+.2f}%" if pc and pc.get("pct") is not None else ""
            sy.append(f"{x['display']}[{x['bucket']}]{extra}")
        text = " ".join((it.get("translated_text") or it["clean_text"]).split())
        title = (it.get("title_zh") or it.get("title") or "").strip()
        if title and title not in text[: len(title) + 4]:
            text = f"【{title}】{text}"
        if it.get("llm_summary"):
            pol = f"[{it['llm_polarity']}] " if it.get("llm_polarity") else ""
            zh_prefix = f"【{it['title_zh']}】" if it.get("title_zh") and it["title_zh"] not in it["llm_summary"] else ""
            text = f"{pol}{zh_prefix}{it['llm_summary']}"
        text = text[:200]
        t = it["published_at"][5:16].replace("T", " ")
        return (f"- [{it['source_tier']}][{it['platform']} {it['author_name']}] {t} | {it['importance_score']} | "
                f"🔗{it['cluster_source_count']}源 | 标的: {'、'.join(sy) or '-'} | {text} | {it['url']}")

    def has(it, buckets):
        return any(x["bucket"] in buckets for x in it["symbols"])

    used: set[int] = set()
    sections = [("🎯 持仓直击（L1/L2）", lambda i: has(i, ("L1", "L2"))),
                ("📌 观察池 / 核心赛道", lambda i: has(i, ("WATCHLIST", "CORE"))),
                ("🌍 宏观先导", lambda i: has(i, ("MACRO",))),
                ("🏷️ 核心赛道快讯（命中七大赛道）", lambda i: bool(i.get("sectors"))),
                ("其他高分（score≥60）", lambda i: i["importance_score"] >= 60)]
    for title, pred in sections:
        sel = [i for i in rows if i["id"] not in used and pred(i)]
        L.append(f"\n## {title}（{len(sel)}）")
        for i in sel:
            used.add(i["id"])
            L.append(fmt(i))
    L.append("\n---\n> 未证实信息仅供查证，不作为开仓依据。T2/T3 信源只触发“查证 / 风险预警”。")
    return "\n".join(L) + "\n"


def export_brief(hours: float, tiers: list[str], min_score: float = 0, db_path=None, sources_path=None,
                 output_dir: str | Path | None = None):
    cfg = config.load_sources(sources_path)
    store.init_db(db_path)
    price_ctx, snap_time = config.load_price_context()
    with store.get_connection(db_path) as conn:
        store.sync_sources(conn, cfg)
        rows, _ = store.query_items(conn, tiers=tiers, since_hours=hours, collapse_dups=True, sort="score", limit=200)
        rows = [r for r in rows if r["importance_score"] >= min_score]
        runs = store.latest_runs(conn, 5)
        states = store.get_source_states(conn)
    md = render_brief(rows, runs, hours, price_ctx, snap_time, cfg, states)
    target_dir = Path(output_dir) if output_dir else config.OUTPUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    out = target_dir / "rumor_brief.md"
    out.write_text(md, encoding="utf-8")
    snap = [{k: r.get(k) for k in ("id", "source_id", "platform", "source_tier", "published_at", "lang",
                                   "title", "title_zh", "clean_text", "translated_text", "translation_engine",
                                   "llm_summary", "llm_polarity", "url",
                                   "importance_score", "cluster_source_count", "symbols", "sectors")} for r in rows]
    (target_dir / "rumor_snapshot.json").write_text(
        json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "hours": hours, "items": snap},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return len(rows), out


def cmd_export(args) -> int:
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    n, out = export_brief(args.hours, tiers, args.min_score)
    print(f"已导出 {n} 条 -> {out}")
    return 0

def cmd_login(args) -> int:
    def on_success() -> None:
        store.init_db()
        with store.get_connection() as conn:
            store.sync_sources(conn, config.load_sources())
            store.reset_circuit(conn, platform=args.platform)

    cfg = config.load_sources()
    if not intel_browser.playwright_available():
        print("未安装 playwright：python -m pip install playwright")
        return 3
    profile = config.STREETWIRE_DIR / cfg["meta"].get("browser_profile_dir", "secrets/browser_profile")
    return intel_browser.run_login(args.platform, profile, timeout_s=args.timeout, on_success=on_success,
                                   channel=cfg["meta"].get("browser_channel", "chrome"), mode=args.mode)


def cmd_reset(args) -> int:
    store.init_db()
    with store.get_connection() as conn:
        store.sync_sources(conn, config.load_sources())
        n = store.reset_circuit(conn, source_id=args.source, platform=args.platform)
    print(f"已重置 {n} 个信源的熔断状态")
    return 0


def cmd_serve(args) -> int:
    import intel_web

    server = intel_web.make_server(args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"StreetWire 看板已启动：{url}（Ctrl+C 退出）")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("已退出")
    finally:
        server.server_close()
    return 0


def cmd_enrich(args) -> int:
    import intel_llm

    res = intel_llm.run_enrichment(
        mode=args.mode, limit=args.limit, min_score=args.min_score, include_rule=args.include_rule,
    )
    print(f"加工完成: status={res['status']} mode={res['mode']} processed={res['processed']} errors={res['errors']}")
    if res.get("message"):
        print(res["message"])
    if res.get("last_error"):
        print("最近错误:", res["last_error"])
    return 0 if res["status"] in ("OK", "PARTIAL") else 1


def cmd_triage(args) -> int:
    import intel_translator

    res = intel_translator.run_triage(
        since_hours=args.hours,
        limit=args.limit,
        min_score=args.min_score,
        pretranslate_holdings=not args.no_holdings_full,
    )
    print(
        f"分级预加工完成: status={res['status']} short={res['short_done']} "
        f"long_summary={res['long_summary_done']} holdings_full={res['holdings_full_done']} "
        f"errors={res['errors']}"
    )
    if res.get("message"):
        print(res["message"])
    if res.get("last_error"):
        print("最近错误:", res["last_error"])
    return 0 if res["status"] in ("OK", "STOPPED") else 1


def cmd_translate(args) -> int:
    import intel_translator

    if args.item_id is not None:
        res = intel_translator.translate_item_by_id(
            args.item_id, force=args.force, also_enrich=not args.no_enrich,
        )
        print(f"单条翻译: id={args.item_id} status={res['status']} cached={res.get('cached', False)} engine={res.get('engine') or '-'}")
        if res.get("message"):
            print(res["message"])
        return 0 if res["status"] == "OK" else 1

    res = intel_translator.run_translation(
        limit=args.limit, min_score=args.min_score, force=args.force, also_enrich=not args.no_enrich,
    )
    print(f"批量翻译: status={res['status']} processed={res['processed']} errors={res['errors']}")
    if res.get("message"):
        print(res["message"])
    if res.get("last_error"):
        print("最近错误:", res["last_error"])
    return 0 if res["status"] in ("OK", "PARTIAL") else 1


def cmd_leaderboard(args) -> int:
    import intel_analytics

    cfg = config.load_sources()
    store.init_db()
    with store.get_connection() as conn:
        store.sync_sources(conn, cfg)
        rows = intel_analytics.compute_leaderboard(conn, cfg)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print(f"{'信源':<24}{'平台':<13}{'Tier':<5}{'总/7d':<10}{'证实/伪/噪':<11}{'命中率':<8}{'共振/首发':<10}{'建议'}")
    for r in rows:
        hit = f"{r['hit_rate']:.0%}" if r["hit_rate"] is not None else "-"
        cnt = f"{r['total']}/{r['last7d']}"
        ver = f"{r['confirmed']}/{r['refuted']}/{r['noise']}"
        cor = f"{r['corroborated_count']}/{r['first_mover_count']}"
        print(f"{r['source_id']:<24}{r['platform']:<13}{r['tier']:<5}{cnt:<10}{ver:<11}{hit:<8}{cor:<10}{r['recommendation']}")
    return 0


def cmd_inbox(args) -> int:
    import hashlib
    import intel_pipeline
    from providers import intel_ocr
    from providers.intel_base import IntelRecord

    parts: list[str] = []
    if args.text:
        parts.append(args.text.strip())
    media_urls: list[str] = []
    if args.image:
        img_path = Path(args.image)
        if not img_path.exists():
            print(f"图片不存在: {img_path}")
            return 2
        img_bytes = img_path.read_bytes()
        res = intel_ocr.ocr_image_bytes(img_bytes, suffix=img_path.suffix)
        ext = img_path.suffix.lower() if img_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp") else ".png"
        config.INBOX_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"inbox_{int(time.time())}_{hashlib.sha1(img_bytes).hexdigest()[:8]}{ext}"
        (config.INBOX_IMAGES_DIR / fname).write_bytes(img_bytes)
        media_urls.append(f"/media/{fname}")
        if res.get("text"):
            parts.append(res["text"])
        print(f"OCR({res['engine']}): {res['text'][:120]}")
    body = "\n".join(p for p in parts if p).strip()
    if not body:
        print("请提供 --text 或 --image")
        return 2

    cfg = config.load_sources()
    idx = config.build_entity_index(cfg)
    tier_w = float((cfg["tier_definitions"].get(args.tier) or {}).get("weight", 25))
    ext_id = hashlib.sha1(f"{time.time_ns()}:{body}".encode("utf-8")).hexdigest()[:16]
    rec = IntelRecord(
        platform="manual", source_id="manual_wechat_inbox", external_id=ext_id,
        author_name=args.author or "微信小作文", published_at=store.now_cn_iso(),
        title=args.title or "", raw_text=body, url=args.url or "", media_urls=media_urls,
    )
    src_cfg = next((s for s in cfg["sources"] if s["id"] == "manual_wechat_inbox"),
                   {"id": "manual_wechat_inbox", "platform": "manual", "tier": args.tier})
    src_cfg = {**src_cfg, "tier": args.tier}
    store.init_db()
    with store.get_connection() as conn:
        store.sync_sources(conn, cfg)
        counts = intel_pipeline.ingest_records(conn, [rec], src_cfg, tier_w, idx, cfg["meta"])
        conn.commit()
    print(f"人工投喂已入库: {counts}")
    return 0


def cmd_schedule(args) -> int:
    import run_scheduled

    action = "install" if args.install else ("uninstall" if args.uninstall else ("dry-run" if args.dry_run else "show"))
    rows = run_scheduled.manage_schtasks(action)
    for r in rows:
        if "cmd" in r:
            print(f"[{r['name']}] ({r['days']} {r['time']})\n  {r['cmd']}")
        else:
            print(f"[{r['name']}] rc={r['returncode']} {r['stdout'] or r['stderr']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="streetwire", description="StreetWire 路边社")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="拉取信源")
    f.add_argument("--platform", choices=sorted(config.VALID_PLATFORMS))
    f.add_argument("--source")
    f.add_argument("--all-modes", action="store_true", help="包含 on_demand 信源")
    f.add_argument("--force", action="store_true", help="忽略熔断状态强制拉取")
    g = f.add_mutually_exclusive_group()
    g.add_argument("--headless", action="store_true")
    g.add_argument("--headed", action="store_true")
    f.set_defaults(fn=cmd_fetch)
    sub.add_parser("status", help="信源健康度").set_defaults(fn=cmd_status)
    e = sub.add_parser("export", help="导出 Markdown 简报")
    e.add_argument("--hours", type=float, default=24)
    e.add_argument("--tiers", default="T0,T1,T2,T3")
    e.add_argument("--min-score", type=float, default=0)
    e.set_defaults(fn=cmd_export)
    lg = sub.add_parser("login", help="人工登录（弹出隔离 Chrome）")
    lg.add_argument("--platform", choices=["x", "xueqiu"], required=True)
    lg.add_argument("--timeout", type=int, default=300)
    lg.add_argument("--mode", choices=["native", "playwright"], default="native",
                    help="native=无自动化标记的本机原生 Chrome（推荐）；playwright=Playwright 托管窗口")
    lg.set_defaults(fn=cmd_login)
    r = sub.add_parser("reset", help="重置熔断")
    r.add_argument("--source")
    r.add_argument("--platform", choices=sorted(config.VALID_PLATFORMS))
    r.set_defaults(fn=cmd_reset)
    s = sub.add_parser("serve", help="启动本地看板")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=cmd_serve)
    en = sub.add_parser("enrich", help="二期结构化加工（LLM / 规则兜底）")
    en.add_argument("--mode", choices=["auto", "llm", "rule"], default="auto")
    en.add_argument("--limit", type=int, default=20)
    en.add_argument("--min-score", type=float, default=40.0)
    en.add_argument("--include-rule", action="store_true")
    en.set_defaults(fn=cmd_enrich)
    tr = sub.add_parser("translate", help="四期英文情报双语翻译与摘要")
    tr.add_argument("--item-id", type=int, default=None, help="指定单条条目 ID")
    tr.add_argument("--limit", type=int, default=10)
    tr.add_argument("--min-score", type=float, default=45.0)
    tr.add_argument("--force", action="store_true")
    tr.add_argument("--no-enrich", action="store_true", help="仅翻译，不同步生成 LLM 摘要")
    tr.set_defaults(fn=cmd_translate)
    tg = sub.add_parser("triage", help="五期三级预加工（短快讯合批翻译+长文要点+持仓精读预译）")
    tg.add_argument("--hours", type=float, default=24.0)
    tg.add_argument("--limit", type=int, default=80)
    tg.add_argument("--min-score", type=float, default=0.0)
    tg.add_argument("--no-holdings-full", action="store_true", help="跳过 L1/L2 持仓长文全文预译")
    tg.set_defaults(fn=cmd_triage)
    lb = sub.add_parser("leaderboard", help="三期信源胜率排行榜")
    lb.add_argument("--json", action="store_true")
    lb.set_defaults(fn=cmd_leaderboard)
    ib = sub.add_parser("inbox", help="微信/人工小作文投喂（支持文字与本地截图 OCR）")
    ib.add_argument("--text", default="")
    ib.add_argument("--image", default="")
    ib.add_argument("--author", default="微信小作文")
    ib.add_argument("--title", default="")
    ib.add_argument("--tier", default="T3", choices=["T0", "T1", "T2", "T3"])
    ib.add_argument("--url", default="")
    ib.set_defaults(fn=cmd_inbox)
    sc = sub.add_parser("schedule", help="查看或注册 08:30 / 14:15 定时刷流任务")
    mg = sc.add_mutually_exclusive_group()
    mg.add_argument("--show", action="store_true")
    mg.add_argument("--dry-run", action="store_true")
    mg.add_argument("--install", action="store_true")
    mg.add_argument("--uninstall", action="store_true")
    sc.set_defaults(fn=cmd_schedule)
    return p


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_console()
    args = build_parser().parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
