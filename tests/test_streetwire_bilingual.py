"""StreetWire 四期双语翻译、Gemini/DeepSeek 容灾切换与阅读抽屉接口离线测试。"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

STREETWIRE_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = STREETWIRE_DIR.parent
if str(STREETWIRE_DIR) not in sys.path:
    sys.path.insert(0, str(STREETWIRE_DIR))

import intel_cleaner as cleaner  # noqa: E402
import intel_config as config  # noqa: E402
import intel_llm  # noqa: E402
import intel_pipeline as pipeline  # noqa: E402
import intel_store as store  # noqa: E402
import intel_translator  # noqa: E402
import intel_web  # noqa: E402
import streetwire  # noqa: E402
from providers.intel_base import IntelRecord  # noqa: E402


class _FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, _n=None):
        return self._raw


class _FakeOpener:
    def __init__(self, fn):
        self.fn = fn

    def open(self, req, timeout: float = 10):
        res = self.fn(req.full_url, json.loads(req.data.decode("utf-8")), req.headers)
        if isinstance(res, Exception):
            raise res
        return _FakeResp(res)


class TestStreetWireBilingual(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cleaner_headings_language_and_split_paragraphs(self) -> None:
        raw = "<h3>The 2027 Datacenter Inflection Point</h3><p>Yes, CoWoS demand accelerates.</p><p>Second paragraph.</p>"
        norm = cleaner.normalize_text(raw)
        self.assertIn("Point\n\nYes, CoWoS", norm)
        self.assertNotIn("PointYes", norm)
        self.assertEqual(cleaner.detect_language(norm), "en")
        self.assertEqual(cleaner.detect_language("传英伟达 H20 订单超预期放量，光模块受益"), "zh")
        self.assertEqual(cleaner.detect_language("123456 !!! https://example.com/a"), "other")

        long_line = "First sentence ends cleanly. " * 25 + "Second part continues. " * 20
        paras = cleaner.split_paragraphs(norm + "\n\n" + long_line, max_chunk_chars=260)
        self.assertGreaterEqual(len(paras), 5)
        self.assertTrue(all(len(p) <= 260 for p in paras))

    def test_gemini_429_failover_to_deepseek_and_key_sanitization(self) -> None:
        sec_dir = self.tmp_path / "secrets"
        sec_dir.mkdir(parents=True, exist_ok=True)
        (sec_dir / "llm.json").write_text(json.dumps({
            "gemini_api_key": "gem-secret-123",
            "deepseek_api_key": "ds-secret-456",
        }), encoding="utf-8")

        scfg = config.load_sources()
        llm_cfg = intel_llm.load_llm_config(scfg, secrets_dir=sec_dir)
        self.assertTrue(llm_cfg["has_api_key"])
        self.assertEqual([p["name"] for p in llm_cfg["active_providers"]], ["gemini_free", "deepseek"])

        sanitized = intel_llm.sanitize_llm_config(llm_cfg)
        self.assertTrue(sanitized["has_api_key"])
        self.assertTrue(sanitized["providers"][0]["has_api_key"])
        dumped = json.dumps(sanitized, ensure_ascii=False)
        self.assertNotIn("gem-secret-123", dumped)
        self.assertNotIn("ds-secret-456", dumped)

        db = self.tmp_path / "failover.db"
        store.init_db(db)
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        now_iso = store.now_cn_iso()
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            pipeline.ingest_records(conn, [
                IntelRecord(
                    platform="truth_social", source_id="truth_trump", external_id="t1",
                    author_name="Donald Trump", published_at=now_iso,
                    title="", raw_text="Tariffs on imported chips could rise 25% next month.",
                    url="https://truthsocial.com/@realDonaldTrump/posts/1", boost=40,
                ),
                IntelRecord(
                    platform="truth_social", source_id="truth_trump", external_id="t2",
                    author_name="Donald Trump", published_at=now_iso,
                    title="", raw_text="Domestic fab subsidies remain on schedule.",
                    url="https://truthsocial.com/@realDonaldTrump/posts/2", boost=40,
                ),
            ], {"tier": "T1"}, 80.0, idx, scfg["meta"])

        calls: list[str] = []

        def fake_api(url: str, _body: dict, _headers: dict):
            calls.append(url)
            if "generativelanguage.googleapis.com" in url:
                raise urllib.error.HTTPError(url, 429, "Quota exceeded", {}, io.BytesIO(b"rate limit"))
            return {
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "title_zh": "特朗普拟下月上调芯片关税至25%",
                            "summary": "拟于下月对进口芯片加征25%关税。",
                            "summary_bullets": ["涉及进口芯片关税上调至25%", "时间窗指向下月"],
                            "event_key": "2026-12-13:chip-tariff",
                            "polarity": "bearish",
                            "verification_criteria": "核对白宫行政令原文",
                            "falsification_criteria": "若官方声明豁免半导体类目",
                            "confidence": "medium",
                            "translated_text": "下个月进口芯片关税可能上调25%。",
                        }, ensure_ascii=False)
                    }
                }]
            }

        res = intel_llm.run_enrichment(
            mode="llm", db_path=db, secrets_dir=sec_dir, opener=_FakeOpener(fake_api),
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["processed"], 2)
        self.assertEqual(res["failed_providers"], ["gemini_free"])
        # 第1条触发 Gemini 429 后切换 DeepSeek；第2条直接跳过 Gemini 走 DeepSeek，总计 3 次调用
        self.assertEqual(sum("generativelanguage.googleapis.com" in u for u in calls), 1)
        self.assertEqual(sum("api.deepseek.com" in u for u in calls), 2)

        with store.get_connection(db) as conn:
            items, _ = store.query_items(conn, collapse_dups=True)
        self.assertTrue(all(it["lang"] == "en" for it in items))
        self.assertTrue(all(it["translated_text"] == "下个月进口芯片关税可能上调25%。" for it in items))
        self.assertTrue(all(len(it["llm_payload"]["summary_bullets"]) >= 1 for it in items))

        rule_out = intel_llm.enrich_item_rule(items[0])
        self.assertTrue(rule_out["payload"]["summary_bullets"])

    def test_paragraph_translation_cache_and_legacy_db_migration(self) -> None:
        db = self.tmp_path / "legacy.db"
        # 创建无四期列（lang/title_zh/...）的旧表
        conn = sqlite3.connect(db)
        conn.executescript("""
        CREATE TABLE intel_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_uid TEXT UNIQUE NOT NULL,
            source_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            author_name TEXT,
            source_tier TEXT NOT NULL,
            published_at TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            title TEXT,
            raw_text TEXT,
            clean_text TEXT NOT NULL,
            url TEXT,
            media_urls_json TEXT,
            metrics_json TEXT,
            content_hash TEXT NOT NULL,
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
            llm_payload_json TEXT
        );
        CREATE TABLE intel_item_symbols (
            item_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            portfolio_bucket TEXT
        );
        """)
        now_iso = store.now_cn_iso()
        conn.execute(
            """INSERT INTO intel_items(item_uid, source_id, platform, author_name, source_tier,
               published_at, fetched_at, title, raw_text, clean_text, url, content_hash, importance_score)
               VALUES ('rss:1', 'rss_semianalysis', 'rss', 'SemiAnalysis', 'T1', ?, ?,
               'CoWoS Packaging Bottleneck', 'r',
               'First paragraph on TSMC CoWoS capacity expansion.\n\nSecond paragraph on HBM4 memory yield.',
               'https://newsletter.semianalysis.com/p/1', 'h1', 78.0)""",
            (now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        # 旧库兼容 daily_radar（独立隔离进程，无四期列时不崩溃）
        def run_radar_digest():
            code = (
                "import json, sys; sys.path.insert(0, r'tools'); "
                "import daily_radar as dr; "
                f"print(json.dumps(dr.load_streetwire_digest(db_path=r'{db}', hours=48, limit=5), ensure_ascii=False))"
            )
            p = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(ROOT_DIR), capture_output=True, text=True, check=True, encoding="utf-8",
            )
            return json.loads(p.stdout)

        digest_old = run_radar_digest()
        self.assertIsNotNone(digest_old)
        self.assertEqual(len(digest_old["items"]), 1)

        # 迁移 + 自动语种回填
        store.init_db(db)
        with store.get_connection(db) as c2:
            it = store.get_item(c2, 1)
            self.assertEqual(it["lang"], "en")

        sec_dir = self.tmp_path / "sec2"
        sec_dir.mkdir()
        with mock.patch.dict("os.environ", {}, clear=True):
            no_key = intel_translator.translate_item_by_id(1, db_path=db, secrets_dir=sec_dir)
        self.assertEqual(no_key["status"], "NO_API_KEY")

        (sec_dir / "llm.json").write_text(json.dumps({"gemini_api_key": "k-gem"}), encoding="utf-8")

        def fake_trans(url: str, body: dict, _headers: dict):
            user_msg = body["messages"][1]["content"]
            if "translations" in user_msg:
                return {"choices": [{"message": {"content": json.dumps({
                    "title_zh": "CoWoS 封装产能瓶颈解析",
                    "translations": [
                        {"i": 0, "zh": "第一段：台积电 CoWoS 产能扩张分析。"},
                        {"i": 1, "zh": "第二段：HBM4 存储良率进展。"},
                    ],
                }, ensure_ascii=False)}}]}
            return {"choices": [{"message": {"content": json.dumps({
                "title_zh": "CoWoS 封装产能瓶颈解析",
                "summary": "分析台积电 CoWoS 扩产与 HBM4 良率趋势。",
                "summary_bullets": ["CoWoS 扩产节奏加快", "HBM4 良率决定 2027 放量"],
                "event_key": "2026-12-13:cowos",
                "polarity": "bullish",
                "verification_criteria": "核对台积电季度法说会资本开支",
                "falsification_criteria": "若封装扩产递延",
                "confidence": "high",
            }, ensure_ascii=False)}}]}

        res1 = intel_translator.translate_item_by_id(
            1, also_enrich=True, db_path=db, secrets_dir=sec_dir, opener=_FakeOpener(fake_trans),
        )
        self.assertEqual(res1["status"], "OK")
        self.assertFalse(res1["cached"])
        self.assertEqual(len(res1["item"]["translated_pairs"]), 2)
        self.assertEqual(res1["item"]["title_zh"], "CoWoS 封装产能瓶颈解析")

        # 缓存命中不重复调用 LLM
        res2 = intel_translator.translate_item_by_id(
            1, db_path=db, secrets_dir=sec_dir, opener=_FakeOpener(lambda *_a: AssertionError("should hit cache")),
        )
        self.assertTrue(res2["cached"])

        # export_brief 与 daily_radar 优先使用中文摘要/标题
        out_dir = self.tmp_path / "out"
        streetwire.export_brief(48, ["T0", "T1", "T2", "T3"], 0, db_path=db, output_dir=out_dir)
        brief = (out_dir / "rumor_brief.md").read_text(encoding="utf-8")
        self.assertIn("CoWoS 封装产能瓶颈解析", brief)

        digest_new = run_radar_digest()
        self.assertIn("CoWoS 封装产能瓶颈解析", digest_new["items"][0]["summary"])

    def test_web_reader_and_local_translation_put(self) -> None:
        db = self.tmp_path / "web.db"
        sec_dir = self.tmp_path / "websec"
        sec_dir.mkdir()
        store.init_db(db)
        scfg = config.load_sources()
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            pipeline.ingest_records(conn, [
                IntelRecord(
                    platform="rss", source_id="rss_semianalysis", external_id="web1",
                    author_name="SemiAnalysis", published_at=store.now_cn_iso(),
                    title="Optical Interconnect", raw_text="Para one.\n\nPara two.",
                    url="https://newsletter.semianalysis.com/p/web1", boost=50,
                ),
            ], {"tier": "T1"}, 80.0, idx, scfg["meta"])

        srv = intel_web.make_server(port=0, db_path=db, secrets_dir=sec_dir)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        port = srv.server_address[1]
        try:
            def req(method: str, path: str, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Host": f"127.0.0.1:{port}"}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers)
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            cfg_res = req("GET", "/api/config")
            self.assertIn("has_api_key", cfg_res["llm"])
            self.assertIsInstance(cfg_res["llm"]["has_api_key"], bool)
            self.assertNotIn("api_key", cfg_res["llm"])
            for prov in cfg_res["llm"].get("providers") or []:
                self.assertIn("has_api_key", prov)
                self.assertNotIn("api_key", prov)

            item_res = req("GET", "/api/items/1")
            self.assertEqual(item_res["item"]["lang"], "en")

            put_res = req("PUT", "/api/items/1/translation", {
                "title_zh": "光互连专题",
                "pairs": [
                    {"i": 0, "en": "Para one.", "zh": "第一段中文。"},
                    {"i": 1, "en": "Para two.", "zh": "第二段中文。"},
                ],
                "engine": "chrome_local",
            })
            self.assertTrue(put_res["ok"])
            self.assertEqual(put_res["item"]["translation_engine"], "chrome_local")
            self.assertEqual(len(put_res["item"]["translated_pairs"]), 2)

            # 无 Key 时 /translate 优雅返回 NO_API_KEY
            with mock.patch.dict("os.environ", {}, clear=True):
                # 先清空已写翻译以测试未配置 Key 分支
                put_force = req("POST", "/api/items/1/translate", {"force": True})
            self.assertEqual(put_force["status"], "NO_API_KEY")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
