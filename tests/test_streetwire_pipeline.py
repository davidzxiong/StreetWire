"""StreetWire（路边社）全离线单元测试套件。

全部测试在 TemporaryDirectory + Mock 下执行，绝不发起公网请求、绝不写入
StreetWire/rumor_sources.json 或 StreetWire/output/，且测试前将
providers.intel_base.SLEEP 替换为无操作以避免随机等待。
"""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

STREETWIRE_DIR = Path(__file__).resolve().parents[1]
if str(STREETWIRE_DIR) not in sys.path:
    sys.path.insert(0, str(STREETWIRE_DIR))

import intel_cleaner as cleaner  # noqa: E402
import intel_config as config  # noqa: E402
import intel_pipeline as pipeline  # noqa: E402
import intel_store as store  # noqa: E402
import intel_web  # noqa: E402
import streetwire  # noqa: E402
from providers import intel_base, intel_browser, intel_cls, intel_x, intel_xueqiu  # noqa: E402
from providers.intel_base import FetchResult, IntelRecord  # noqa: E402


def _sample_sources_cfg() -> dict:
    return {
        "meta": {
            "version": "p3.0",
            "browser_channel": "chrome",
            "browser_profile_dir": "secrets/browser_profile",
            "browser_headless": True,
            "default_lookback_hours": 24,
            "simhash_max_distance": 6,
            "simhash_window_hours": 48,
            "rate_limit_cooldown_minutes": 60,
        },
        "tier_definitions": {
            "T0": {"label": "官方/法定公告", "weight": 100, "color": "#22c55e"},
            "T1": {"label": "高胜率一手", "weight": 80, "color": "#3b82f6"},
            "T2": {"label": "专业快讯", "weight": 55, "color": "#f59e0b"},
            "T3": {"label": "路边社", "weight": 25, "color": "#ef4444"},
        },
        "sources": [
            {
                "id": "cls_telegraph",
                "platform": "cls",
                "handle": "telegraph",
                "name": "财联社电报",
                "tier": "T2",
                "sectors": ["全市场"],
                "enabled": True,
                "mode": "daily",
                "max_items_per_run": 80,
                "note": "",
            },
            {
                "id": "x_realDonaldTrump",
                "platform": "x",
                "handle": "realDonaldTrump",
                "name": "Donald J. Trump",
                "tier": "T1",
                "sectors": ["宏观/地缘"],
                "enabled": True,
                "mode": "daily",
                "max_items_per_run": 20,
                "note": "",
            },
            {
                "id": "xq_123456",
                "platform": "xueqiu",
                "handle": "123456",
                "name": "雪球测试源",
                "tier": "T3",
                "sectors": ["光模块/海外算力"],
                "enabled": True,
                "mode": "daily",
                "max_items_per_run": 20,
                "note": "",
            },
        ],
        "custom_entity_aliases": {
            "sz300308": ["中际旭创", "旭创", "CPO龙头"],
            "hk01810": ["小米集团-W", "小米", "SU7"],
            "105.NVDA": ["英伟达", "Nvidia", "NVDA", "Blackwell"],
            "105.LITE": ["Lumentum", "LITE"],
        },
        "sector_keywords": {
            "光模块/海外算力": ["光模块", "CPO", "800G", "1.6T", "GB200", "Lumentum"],
            "国产半导体": ["光刻机", "出口管制", "先进制程", "HBM"],
            "债市/宏观": ["央行", "降准", "FOMC", "tariff"],
        },
        "todo_backlog": [
            {"name": "Truth Social", "platform": "truth_social", "priority": "P1", "note": "test"}
        ],
    }


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, _n: int | None = None) -> bytes:
        return self._payload


class _FakeOpener:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []

    def open(self, req, timeout: float = 10):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.calls.append(url)
        res = self.handler(url)
        if isinstance(res, Exception):
            raise res
        if isinstance(res, (dict, list)):
            return _FakeResponse(json.dumps(res, ensure_ascii=False).encode("utf-8"))
        if isinstance(res, str):
            return _FakeResponse(res.encode("utf-8"))
        return _FakeResponse(res)


class _FakeClock:
    def __init__(self, start: float = 1_797_000_000.0):
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakePage:
    def __init__(self, *, url: str = "https://x.com/test", body_text: str = "",
                 responses: list[tuple[str, int, Any]] | None = None,
                 dom_items: list[dict[str, Any]] | None = None,
                 goto_exc: Exception | None = None,
                 clock: _FakeClock | None = None):
        self.url = url
        self._body_text = body_text
        self._responses = list(responses or [])
        self._dom_items = list(dom_items or [])
        self._goto_exc = goto_exc
        self._clock = clock
        self._handlers: dict[str, list] = {}
        self.closed = False
        self.mouse = mock.Mock()

    def on(self, event: str, fn) -> None:
        self._handlers.setdefault(event, []).append(fn)

    def goto(self, url: str, **_kwargs) -> None:
        if self._goto_exc:
            raise self._goto_exc
        if self.url.startswith("https://x.com/test") and "x.com/" in url:
            self.url = url
        elif self.url.startswith("https://xueqiu.com/test") and "xueqiu.com/" in url:
            self.url = url
        for r_url, status, data in self._responses:
            resp = mock.Mock()
            resp.url = r_url
            resp.status = status
            if isinstance(data, Exception):
                resp.json.side_effect = data
            else:
                resp.json.return_value = data
            for fn in self._handlers.get("response", []):
                fn(resp)

    def wait_for_timeout(self, ms: int) -> None:
        if self._clock is not None:
            self._clock.advance(max(1.0, ms / 1000.0))

    def eval_on_selector_all(self, _sel: str, _expr: str):
        return self._dom_items

    def inner_text(self, _sel: str, timeout: int = 2000) -> str:
        return self._body_text

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, cookies_map: dict[str, list[dict[str, str]]], pages: list[_FakePage]):
        self._cookies_map = cookies_map
        self._pages = list(pages)
        self.opened_pages = 0

    def cookies(self, url: str):
        return self._cookies_map.get(url, [])

    def new_page(self) -> _FakePage:
        self.opened_pages += 1
        return self._pages.pop(0)


class TestStreetWirePipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_sleep = intel_base.SLEEP
        intel_base.SLEEP = lambda _s: None
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        intel_base.SLEEP = self._orig_sleep
        self.tmp.cleanup()

    # ------------------------------------------------------------------ 1. config & SSOT
    def test_sources_validation_upsert_atomic_save_and_delete(self) -> None:
        cfg = config.load_sources()
        self.assertGreaterEqual(len(cfg["sources"]), 5)

        # 非法信源校验
        tiers = set(cfg["tier_definitions"].keys())
        for bad in (
            {"id": "x", "platform": "x", "handle": "abc", "tier": "T1"},  # id 太短
            {"id": "bad_plat", "platform": "wechat", "handle": "abc", "tier": "T1"},
            {"id": "bad_tier", "platform": "x", "handle": "abc", "tier": "T9"},
            {"id": "bad_x", "platform": "x", "handle": "@bad", "tier": "T1"},
            {"id": "bad_xq", "platform": "xueqiu", "handle": "abc", "tier": "T2"},
            {"id": "bad_cls", "platform": "cls", "handle": "other", "tier": "T2"},
            {"id": "bad_max", "platform": "x", "handle": "abc", "tier": "T1", "max_items_per_run": 0},
        ):
            with self.assertRaises(ValueError):
                config.validate_source(bad, tiers)

        # 新增 + 局部 PATCH（不能抹掉原字段或因缺字段报错）+ 原子写盘含 .bak
        scfg = _sample_sources_cfg()
        added = config.upsert_source(scfg, {"platform": "x", "handle": "DeItaone", "tier": "T2", "note": "macro"})
        self.assertEqual(added["id"], "x_DeItaone")
        self.assertEqual(added["name"], "x_DeItaone")
        self.assertTrue(added["enabled"])

        patched = config.upsert_source(scfg, {"id": "x_DeItaone", "enabled": False, "tier": "T1"})
        self.assertFalse(patched["enabled"])
        self.assertEqual(patched["tier"], "T1")
        self.assertEqual(patched["handle"], "DeItaone")
        self.assertEqual(patched["note"], "macro")

        src_file = self.tmp_path / "rumor_sources.json"
        config.save_sources(scfg, src_file)
        scfg2 = copy.deepcopy(scfg)
        self.assertTrue(config.delete_source(scfg2, "x_DeItaone"))
        self.assertFalse(config.delete_source(scfg2, "nonexistent"))
        config.save_sources(scfg2, src_file)
        self.assertTrue(src_file.with_name("rumor_sources.json.bak").exists())
        reloaded = config.load_sources(src_file)
        self.assertFalse(any(s["id"] == "x_DeItaone" for s in reloaded["sources"]))

    def test_entity_index_merge_and_price_context(self) -> None:
        scfg = config.load_sources()
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        self.assertEqual(idx.warnings, [])
        # L2 优先级高于 CORE（中际旭创同在 l2_contracts 和 core_universe）
        self.assertEqual(idx.buckets["sz300308"], "L2")
        self.assertEqual(idx.buckets["hk01810"], "L1")
        self.assertEqual(idx.buckets["sh688111"], "WATCHLIST")
        self.assertEqual(idx.buckets["sh511260"], "CORE")  # 来自 bond_etf_matrix
        self.assertEqual(idx.buckets["105.NVDA"], "MACRO")

        # LITE 大小写敏感，不能误匹配英文单词 "lite"
        hits_lower = cleaner.match_entities("The lite version of the app launches today", idx)
        self.assertFalse(any(h.code == "105.LITE" for h in hits_lower))
        hits_upper = cleaner.match_entities("LITE and Nvidia Blackwell optical demand surge", idx)
        codes = {h.code for h in hits_upper}
        self.assertIn("105.LITE", codes)
        self.assertIn("105.NVDA", codes)

        # load_price_context 应覆盖 equity_etf / microstructure / bond_etf / risk_locks.l1_alerts / macro.rows
        ctx, gen = config.load_price_context()
        self.assertIsNotNone(gen)
        self.assertIn("sz300308", ctx)
        self.assertIn("sh511260", ctx)
        self.assertIn("hk01810", ctx)
        self.assertIn("105.NVDA", ctx)

    # ------------------------------------------------------------------ 2. cleaner
    def test_cleaner_normalize_simhash_entities_and_importance(self) -> None:
        raw = "Hello &amp; world<br><p>Check https://x.com/user/status/1?s=20&utm_source=abc&keep=1</p>"
        norm = cleaner.normalize_text(raw)
        self.assertIn("Hello & world", norm)
        self.assertIn("keep=1", norm)
        self.assertNotIn("utm_source", norm)
        self.assertNotIn("s=20", norm)

        # 财联社带标题前缀去重键应一致
        a = "【某公司订单传闻】财联社12月12日电，中际旭创800G光模块海外订单放量，全年指引保持不变。"
        b = "【某公司订单传闻】中际旭创 800G 光模块海外订单放量，全年指引保持不变！"
        self.assertEqual(cleaner.content_hash(a), cleaner.content_hash(b))

        # 中文近似 SimHash
        zh1 = "据供应链最新调研消息，中际旭创明年1.6T光模块已锁定北美大客户主要份额并正式进入批量量产阶段，明年一季度出货量将逐月爬坡。"
        zh2 = "【行业传闻】财联社12月12日电，据供应链最新调研消息，中际旭创明年1.6T光模块已经锁定北美大客户主要份额并正式进入批量量产阶段，明年一季度出货量将逐月爬坡。"
        zh_other = "央行今日开展5000亿元MLF操作，中标利率维持不变，银行间市场流动性整体充裕。"
        s1, s2, s3 = cleaner.simhash64(zh1), cleaner.simhash64(zh2), cleaner.simhash64(zh_other)
        self.assertIsNotNone(s1)
        self.assertLessEqual(cleaner.hamming(s1, s2), 6)
        self.assertGreater(cleaner.hamming(s1, s3), 10)

        # 英文近似 SimHash（确保空格分词后多特征生效）
        en1 = "President Trump announces new 25 percent tariff on imported semiconductor manufacturing equipment starting next Monday morning across all US ports."
        en2 = "BREAKING: President Trump announces new 25 percent tariff on imported semiconductor manufacturing equipment starting next Monday morning across all US ports!"
        en_other = "Federal Reserve minutes show officials remain divided on the timing of future balance sheet runoff."
        es1, es2, es3 = cleaner.simhash64(en1), cleaner.simhash64(en2), cleaner.simhash64(en_other)
        self.assertIsNotNone(es1)
        self.assertLessEqual(cleaner.hamming(es1, es2), 6)
        self.assertGreater(cleaner.hamming(es1, es3), 10)
        self.assertIsNone(cleaner.simhash64("太短了"))

        # 实体渲染必须满足 名称（纯代码）
        idx = config.build_entity_index(_sample_sources_cfg(), portfolio_cfg="auto")
        hits = cleaner.match_entities("中际旭创800G光模块与小米SU7联动，Nvidia下单", idx,
                                      native_symbols=[("sz300502", "新易盛")])
        formatted = [config.format_symbol(h.name, h.code) for h in hits]
        self.assertIn("中际旭创（300308）", formatted)
        self.assertIn("小米集团-W（01810.HK）", formatted)
        self.assertIn("新易盛（300502）", formatted)
        self.assertIn("英伟达（105.NVDA）", formatted)
        self.assertIn("光模块/海外算力", cleaner.match_sectors("800G CPO 光模块放量", idx))

        # 权重公式精确检验：0.45*80 + 0.35*100 + 0.15*65 + 0.05*60 = 36 + 35 + 9.75 + 3 = 83.75 -> 83.8
        self.assertEqual(cleaner.compute_importance(80, "L2", True, 2, 60), 83.8)

    # ------------------------------------------------------------------ 3. store & pipeline
    def test_store_idempotency_simhash_cluster_fts5_and_verifications(self) -> None:
        db = self.tmp_path / "intel.db"
        store.init_db(db)
        scfg = _sample_sources_cfg()
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        tier_w = {k: float(v["weight"]) for k, v in scfg["tier_definitions"].items()}
        now_iso = store.now_cn_iso()

        with store.get_connection(db) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            store.sync_sources(conn, scfg)

            # 第 1 条主记录（T3 雪球）
            r1 = IntelRecord(
                platform="xueqiu", source_id="xq_123456", external_id="9001", author_name="大V",
                published_at=now_iso, title="",
                raw_text="据供应链最新调研消息，中际旭创明年1.6T光模块已锁定北美大客户主要份额并正式进入批量量产阶段，明年一季度出货量将逐月爬坡。",
                url="https://xueqiu.com/123456/9001",
            )
            c1 = pipeline.ingest_records(conn, [r1], scfg["sources"][2], tier_w["T3"], idx, scfg["meta"])
            self.assertEqual(c1, {"new": 1, "dup_folded": 0, "existing": 0})

            # 幂等重复拉取同一 item_uid
            c_dup_uid = pipeline.ingest_records(conn, [r1], scfg["sources"][2], tier_w["T3"], idx, scfg["meta"])
            self.assertEqual(c_dup_uid, {"new": 0, "dup_folded": 0, "existing": 1})

            # 跨源近似文本（T2 财联社）应折叠至主记录，并抬升主记录重要度分
            r2 = IntelRecord(
                platform="cls", source_id="cls_telegraph", external_id="2560001", author_name="财联社电报",
                published_at=now_iso, title="供应链传闻",
                raw_text="【供应链传闻】财联社12月12日电，据供应链最新调研消息，中际旭创明年1.6T光模块已经锁定北美大客户主要份额并正式进入批量量产阶段，明年一季度出货量将逐月爬坡。",
                url="https://www.cls.cn/detail/2560001", boost=60,
            )
            c2 = pipeline.ingest_records(conn, [r2], scfg["sources"][0], tier_w["T2"], idx, scfg["meta"])
            self.assertEqual(c2, {"new": 0, "dup_folded": 1, "existing": 0})

            rows, total = store.query_items(conn, collapse_dups=True)
            self.assertEqual(total, 1)
            master = rows[0]
            self.assertEqual(master["cluster_size"], 2)
            self.assertEqual(master["cluster_source_count"], 2)
            # 最高 tier_weight=55(T2), best_bucket=L2(100), 2源(65), boost=60 -> 0.45*55+35+9.75+3 = 72.5
            self.assertEqual(master["importance_score"], 72.5)

            dups = store.get_duplicates(conn, master["id"])
            self.assertEqual(len(dups), 1)
            self.assertEqual(dups[0]["source_id"], "cls_telegraph")

            # FTS5 (>=3字) 与 LIKE (2字) + 持仓过滤
            _, n_fts = store.query_items(conn, q="光模块", bucket="holdings")
            self.assertEqual(n_fts, 1)
            _, n_like = store.query_items(conn, q="旭创", bucket="holdings")
            self.assertEqual(n_like, 1)
            _, n_miss = store.query_items(conn, q="光模块", bucket="macro")
            self.assertEqual(n_miss, 0)

            # 事后审计打标：同一条目从 confirmed 改判 refuted 后，source_stats 不重复累计 confirmed
            store.update_item_flags(conn, master["id"], is_starred=True, verify_status="confirmed", user_note="已核对")
            store.update_item_flags(conn, master["id"], verify_status="refuted", user_note="已证伪")
            st = store.source_stats(conn)
            self.assertEqual(st["xq_123456"]["confirmed"], 0)
            self.assertEqual(st["xq_123456"]["refuted"], 1)
            ver_rows = conn.execute("SELECT COUNT(*) FROM intel_verifications WHERE item_id=?", (master["id"],)).fetchone()[0]
            self.assertEqual(ver_rows, 2)

            # 删除信源配置后 sync_sources 应保留历史 intel_items
            scfg_del = copy.deepcopy(scfg)
            config.delete_source(scfg_del, "xq_123456")
            store.sync_sources(conn, scfg_del)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM intel_items").fetchone()[0], 2)

    def test_pipeline_circuit_skip_and_reset(self) -> None:
        db = self.tmp_path / "pipe.db"
        src_path = self.tmp_path / "sources.json"
        scfg = _sample_sources_cfg()
        scfg["sources"] = [scfg["sources"][0]]  # 仅保留 cls
        config.save_sources(scfg, src_path)

        with mock.patch.object(intel_cls, "fetch_cls", return_value=FetchResult("cls_telegraph", "TRIPPED_AUTH", message="403")):
            s1 = pipeline.run_fetch(platform="cls", db_path=db, sources_path=src_path, portfolio_cfg={})
        self.assertEqual(s1["status"], "PARTIAL")

        # 熔断期间不触发真实抓取，直接 SKIPPED
        with mock.patch.object(intel_cls, "fetch_cls", side_effect=AssertionError("should skip")) as m_cls:
            s2 = pipeline.run_fetch(platform="cls", db_path=db, sources_path=src_path, portfolio_cfg={})
        self.assertEqual(s2["sources"][0]["status"], "SKIPPED")
        m_cls.assert_not_called()

        # reset_circuit 后恢复
        with store.get_connection(db) as conn:
            self.assertEqual(store.reset_circuit(conn, source_id="cls_telegraph"), 1)
        with mock.patch.object(intel_cls, "fetch_cls", return_value=FetchResult("cls_telegraph", "EMPTY", message="0 条")):
            s3 = pipeline.run_fetch(platform="cls", db_path=db, sources_path=src_path, portfolio_cfg={})
        self.assertEqual(s3["sources"][0]["status"], "EMPTY")

    # ------------------------------------------------------------------ 4. providers offline mocks
    def test_cls_adapter_sign_cursor_cache_fallback_and_trip(self) -> None:
        s1 = intel_cls.cls_sign({"b": 2, "a": 1})
        s2 = intel_cls.cls_sign({"a": 1, "b": 2})
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 32)

        now_ts = int(time.time())
        sample_item = {
            "id": 1002, "ctime": now_ts - 60, "level": "A", "title": "加红快讯",
            "content": "中际旭创突破", "stock_list": [{"StockID": "sz300308", "name": "中际旭创"}],
            "subjects": [{"subject_name": "AI算力"}],
        }
        ad_item = {"id": 1001, "ctime": now_ts - 30, "is_ad": 1, "content": "广告"}
        self.assertIsNone(intel_cls.parse_cls_item(ad_item, "cls_telegraph"))
        rec = intel_cls.parse_cls_item(sample_item, "cls_telegraph")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.boost, 100)
        self.assertEqual(rec.native_symbols, [("sz300308", "中际旭创")])

        # roll 失败降级 cache 且只抓一次不进入第 2 页抛错
        def cache_handler(url: str):
            if "get_roll_list" in url:
                raise urllib.error.URLError("roll down")
            return {"errno": 0, "data": {"roll_data": [sample_item, ad_item]}}

        fr_cache = intel_cls.fetch_cls(
            {"id": "cls_telegraph", "max_items_per_run": 60}, None, opener=_FakeOpener(cache_handler)
        )
        self.assertEqual(fr_cache.status, "OK")
        self.assertEqual(len(fr_cache.records), 1)

        # 429 限流熔断
        def rl_handler(url: str):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))

        fr_rl = intel_cls.fetch_cls({"id": "cls_telegraph"}, None, opener=_FakeOpener(rl_handler))
        self.assertEqual(fr_rl.status, "TRIPPED_RATE_LIMIT")

    def test_x_adapter_graphql_dom_auth_precheck_and_trip(self) -> None:
        # 1. 无 auth_token 预检：不打开任何页面
        no_auth_sess = _FakeSession({"https://x.com": []}, [])
        src_list = _sample_sources_cfg()["sources"][1:2] + [
            {"id": "x_second", "platform": "x", "handle": "Second", "tier": "T2", "max_items_per_run": 10}
        ]
        res_no_auth = intel_x.fetch_x_sources(src_list, {}, no_auth_sess)
        self.assertEqual([r.status for r in res_no_auth], ["TRIPPED_AUTH", "TRIPPED_AUTH"])
        self.assertEqual(no_auth_sess.opened_pages, 0)

        # 2. GraphQL 解析：含 TweetWithVisibilityResults、note_tweet 长文、转发、引用（不重复拆出被引用推文）
        gql_payload = {
            "data": {
                "user": {
                    "result": {
                        "timeline_v2": {
                            "timeline": {
                                "instructions": [{
                                    "entries": [
                                        {
                                            "content": {
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "__typename": "TweetWithVisibilityResults",
                                                            "tweet": {
                                                                "rest_id": "2000",
                                                                "core": {"user_results": {"result": {"legacy": {"screen_name": "realDonaldTrump", "name": "Donald J. Trump"}}}},
                                                                "note_tweet": {"note_tweet_results": {"result": {"text": "Long tariff announcement on China chips"}}},
                                                                "legacy": {"created_at": "Sat Dec 12 10:00:00 +0000 2026", "full_text": "Short", "favorite_count": 25000},
                                                                "quoted_status_result": {
                                                                    "result": {
                                                                        "rest_id": "1999",
                                                                        "core": {"user_results": {"result": {"legacy": {"screen_name": "OtherUser", "name": "Other"}}}},
                                                                        "legacy": {"created_at": "Sat Dec 12 09:00:00 +0000 2026", "full_text": "Quoted text"},
                                                                    }
                                                                },
                                                            },
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {
                                            "content": {
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "rest_id": "1998",
                                                            "core": {"user_results": {"result": {"legacy": {"screen_name": "realDonaldTrump", "name": "Donald J. Trump"}}}},
                                                            "legacy": {
                                                                "created_at": "Sat Dec 12 08:00:00 +0000 2026",
                                                                "full_text": "RT @FirstSquawk: old",
                                                                "retweeted_status_result": {
                                                                    "result": {
                                                                        "rest_id": "1997",
                                                                        "core": {"user_results": {"result": {"legacy": {"screen_name": "FirstSquawk", "name": "FS"}}}},
                                                                        "legacy": {"created_at": "Sat Dec 12 07:59:00 +0000 2026", "full_text": "Fed holds rates"},
                                                                    }
                                                                },
                                                            },
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                    ]
                                }]
                            }
                        }
                    }
                }
            }
        }
        tweets = intel_x.extract_tweets_from_graphql(gql_payload)
        self.assertEqual([t["id"] for t in tweets], ["2000", "1998"])
        recs, new_cur = intel_x.tweets_to_records(tweets, src_list[0], cursor="1998")
        self.assertEqual(len(recs), 1)
        self.assertEqual(new_cur, "2000")
        self.assertEqual(recs[0].boost, 100)
        self.assertIn("Long tariff announcement", recs[0].raw_text)
        self.assertIn("[引用 @OtherUser]", recs[0].raw_text)

        # 3. 429 熔断跳过同平台后续信源
        p429 = _FakePage(responses=[("https://x.com/i/api/graphql/abc/UserTweets", 429, {})])
        sess_429 = _FakeSession({"https://x.com": [{"name": "auth_token", "value": "tok"}]}, [p429])
        res_429 = intel_x.fetch_x_sources(src_list, {}, sess_429)
        self.assertEqual([r.status for r in res_429], ["TRIPPED_RATE_LIMIT", "SKIPPED"])
        self.assertTrue(p429.closed)

        # 4. DOM 兜底（使用虚拟时钟，避免真实等待 11s）
        clk = _FakeClock()
        dom_p = _FakePage(
            dom_items=[{
                "href": "/realDonaldTrump/status/3001",
                "datetime": "2026-12-12T11:00:00Z",
                "text": "DOM fallback tweet",
            }],
            clock=clk,
        )
        sess_dom = _FakeSession({"https://x.com": [{"name": "auth_token", "value": "tok"}]}, [dom_p])
        with mock.patch.object(intel_x.time, "time", side_effect=clk.time):
            res_dom = intel_x.fetch_x_sources([src_list[0]], {}, sess_dom)
        self.assertEqual([r.status for r in res_dom], ["OK"])
        self.assertEqual(res_dom[0].records[0].external_id, "3001")
        self.assertTrue(intel_x._login_wall("https://x.com/i/jf/onboarding/web?mode=login"))

    def test_native_chrome_login_flow(self) -> None:
        prof = self.tmp_path / "browser_profile"
        seen_cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self) -> None:
                self.polls = 0

            def poll(self):
                self.polls += 1
                return None if self.polls < 2 else 0

        def fake_popen(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            return _FakeProc()

        clk = _FakeClock()

        def fake_sleep(s: float) -> None:
            clk.advance(max(3.0, s))

        called = []
        with mock.patch.object(intel_browser, "find_chrome_executable", return_value=r"C:\Chrome\chrome.exe"), \
             mock.patch.object(intel_browser.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(intel_browser.time, "time", side_effect=clk.time), \
             mock.patch.object(intel_browser.time, "sleep", side_effect=fake_sleep), \
             mock.patch.object(intel_browser, "_verify_persisted_login", return_value=True):
            rc = intel_browser.run_login("x", prof, timeout_s=30, on_success=lambda: called.append(True), mode="native")
        self.assertEqual(rc, 0)
        self.assertEqual(called, [True])
        self.assertEqual(seen_cmds[0][0], r"C:\Chrome\chrome.exe")
        self.assertIn(f"--user-data-dir={prof.resolve()}", seen_cmds[0])
        self.assertFalse(any("enable-automation" in arg for arg in seen_cmds[0]))

        with mock.patch.object(intel_browser, "find_chrome_executable", return_value=r"C:\Chrome\chrome.exe"), \
             mock.patch.object(intel_browser.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(intel_browser.time, "time", side_effect=clk.time), \
             mock.patch.object(intel_browser.time, "sleep", side_effect=fake_sleep), \
             mock.patch.object(intel_browser, "_verify_persisted_login", return_value=False):
            rc_fail = intel_browser.run_login("x", prof, timeout_s=30, mode="native")
        self.assertEqual(rc_fail, 1)

    def test_xueqiu_adapter_parse_fast_fallback_and_captcha_trip(self) -> None:
        xq_src = _sample_sources_cfg()["sources"][2]
        payload = {
            "statuses": [
                {
                    "id": 5002,
                    "created_at": 1797040000000,
                    "title": "光模块调研",
                    "text": "<p>看好 $中际旭创(SZ300308)$ 与 $小米集团-W(01810)$</p>",
                    "like_count": 520,
                    "user": {"screen_name": "产业老哥"},
                    "target": "/123456/5002",
                    "retweeted_status": {
                        "text": "原帖提到 $新易盛(SZ300502)$ 订单",
                        "user": {"screen_name": "原作者"},
                    },
                },
                {"id": 5001, "created_at": 1797030000000, "text": "旧帖"},
            ]
        }
        recs, nc = intel_xueqiu.parse_xueqiu_statuses(payload, xq_src, cursor="5001")
        self.assertEqual(len(recs), 1)
        self.assertEqual(nc, "5002")
        self.assertEqual(recs[0].boost, 60)
        self.assertEqual(set(recs[0].native_symbols),
                         {("sz300308", "中际旭创"), ("hk01810", "小米集团-W"), ("sz300502", "新易盛")})
        self.assertIn("[转发 @原作者]", recs[0].raw_text)

        # error_code 400016 -> fast 返回 None 触发浏览器降级
        op_400016 = _FakeOpener(lambda _u: {"error_code": "400016", "error_description": "login"})
        self.assertIsNone(intel_xueqiu.fetch_xueqiu_fast(xq_src, None, opener=op_400016))

        # 浏览器遇验证码页熔断并跳过后续雪球信源（使用虚拟时钟，避免真实等待 10s）
        clk = _FakeClock()
        p_cap = _FakePage(url="https://xueqiu.com/u/123456", body_text="请完成滑动验证后继续", clock=clk)
        sess_cap = _FakeSession({}, [p_cap])
        xq_list = [xq_src, {**xq_src, "id": "xq_789012", "handle": "789012"}]
        with mock.patch.object(intel_xueqiu.time, "time", side_effect=clk.time):
            res_cap = intel_xueqiu.fetch_xueqiu_browser(xq_list, {}, sess_cap)
        self.assertEqual([r.status for r in res_cap], ["TRIPPED_AUTH", "SKIPPED"])

    # ------------------------------------------------------------------ 5. Web API & export
    def test_web_api_and_export(self) -> None:
        db = self.tmp_path / "web.db"
        src_path = self.tmp_path / "rumor_sources.json"
        out_dir = self.tmp_path / "out"
        scfg = _sample_sources_cfg()
        config.save_sources(scfg, src_path)

        # 预置 2 条记录
        store.init_db(db)
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        now_iso = store.now_cn_iso()
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            pipeline.ingest_records(conn, [
                IntelRecord(
                    platform="cls", source_id="cls_telegraph", external_id="8801", author_name="财联社电报",
                    published_at=now_iso, title="旭创快讯",
                    raw_text="【旭创快讯】中际旭创800G光模块放量", url="https://www.cls.cn/detail/8801",
                ),
            ], scfg["sources"][0], 55.0, idx, scfg["meta"])

        srv = intel_web.make_server(port=0, db_path=db, sources_path=src_path, portfolio_cfg="auto", output_dir=out_dir)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(method: str, path: str, body: dict | None = None, headers: dict | None = None):
                hdrs = dict(headers or {})
                data = None
                if body is not None:
                    data = json.dumps(body).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8")
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.read().decode("utf-8")

            # Host 白名单与 Content-Type 校验
            st_host, _ = req("GET", "/api/stats", headers={"Host": "evil.com:8765"})
            self.assertEqual(st_host, 403)
            r_raw = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/sources", data=b"{}",
                headers={"Content-Type": "text/plain"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                urllib.request.urlopen(r_raw, timeout=5)
            self.assertEqual(ctx_err.exception.code, 415)

            # GET 页面与列表
            st_html, html_txt = req("GET", "/")
            self.assertEqual(st_html, 200)
            self.assertIn("StreetWire", html_txt)

            _, items_raw = req("GET", "/api/items?bucket=holdings")
            items = json.loads(items_raw)["items"]
            self.assertEqual(len(items), 1)
            item_id = items[0]["id"]
            self.assertIsNotNone(items[0]["symbols"][0]["price_ctx"])

            # PATCH item 应保留 price_ctx
            st_patch, patch_raw = req("PATCH", f"/api/items/{item_id}", {"is_starred": True, "verify_status": "confirmed"})
            self.assertEqual(st_patch, 200)
            patched_item = json.loads(patch_raw)["item"]
            self.assertTrue(patched_item["is_starred"])
            self.assertEqual(patched_item["verify_status"], "confirmed")
            self.assertIsNotNone(patched_item["symbols"][0]["price_ctx"])

            # 信源增删改写回 SSOT
            st_post, _ = req("POST", "/api/sources", {"platform": "x", "handle": "DeItaone", "name": "DeItaone", "tier": "T2"})
            self.assertEqual(st_post, 200)
            st_sp, _ = req("PATCH", "/api/sources/x_DeItaone", {"enabled": False, "tier": "T1"})
            self.assertEqual(st_sp, 200)
            reloaded = config.load_sources(src_path)
            de = next(s for s in reloaded["sources"] if s["id"] == "x_DeItaone")
            self.assertFalse(de["enabled"])
            self.assertEqual(de["tier"], "T1")

            st_del, _ = req("DELETE", "/api/sources/x_DeItaone")
            self.assertEqual(st_del, 200)
            st_rst, _ = req("POST", "/api/sources/cls_telegraph/reset-circuit", {})
            self.assertEqual(st_rst, 200)

            # 未知 source_id 返回 404；并发拉取返回 409
            st_unk, _ = req("POST", "/api/fetch", {"source_id": "no_such_src"})
            self.assertEqual(st_unk, 404)

            gate = threading.Event()

            def slow_fetch(**_kwargs):
                gate.wait(timeout=3)
                return {"run_id": 99, "status": "OK", "sources": [], "totals": {"fetched": 0, "new": 0, "dup_folded": 0, "existing": 0}, "elapsed_s": 0.1}

            with mock.patch.object(pipeline, "run_fetch", side_effect=slow_fetch):
                st_f1, _ = req("POST", "/api/fetch", {"platform": "cls"})
                st_f2, _ = req("POST", "/api/fetch", {"platform": "cls"})
                gate.set()
                self.assertEqual(st_f1, 200)
                self.assertEqual(st_f2, 409)
                for _ in range(30):
                    _, fs = req("GET", "/api/fetch/status")
                    if not json.loads(fs)["state"]["running"]:
                        break
                    time.sleep(0.05)

            # POST /api/export 写入指定 temp output_dir
            st_exp, exp_raw = req("POST", "/api/export", {"hours": 24})
            self.assertEqual(st_exp, 200)
            exp_data = json.loads(exp_raw)
            self.assertEqual(exp_data["count"], 1)
            brief_text = (out_dir / "rumor_brief.md").read_text(encoding="utf-8")
            self.assertIn("中际旭创（300308）", brief_text)
            self.assertTrue((out_dir / "rumor_snapshot.json").exists())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
