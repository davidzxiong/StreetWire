"""StreetWire 二期（高价值信源、本地 OCR、LLM 加工、定时调度、日报联动）与三期（胜率排行）全离线测试。"""

from __future__ import annotations

import base64
import copy
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

STREETWIRE_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = STREETWIRE_DIR.parent
if str(STREETWIRE_DIR) not in sys.path:
    sys.path.insert(0, str(STREETWIRE_DIR))

import intel_analytics as analytics  # noqa: E402
import intel_config as config  # noqa: E402
import intel_llm  # noqa: E402
import intel_pipeline as pipeline  # noqa: E402
import intel_store as store  # noqa: E402
import intel_web  # noqa: E402
import run_scheduled  # noqa: E402
from providers import (intel_base, intel_browser, intel_cls, intel_flash, intel_ocr,  # noqa: E402
                       intel_official, intel_rss, intel_telegram, intel_truth_social)
from providers.intel_base import IntelRecord  # noqa: E402


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, _n: int | None = None) -> bytes:
        return self._payload


class _FakeOpener:
    def __init__(self, fn):
        self.fn = fn

    def open(self, req, timeout: float = 10):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        res = self.fn(url, req)
        if isinstance(res, Exception):
            raise res
        if isinstance(res, (dict, list)):
            return _FakeResp(json.dumps(res, ensure_ascii=False).encode("utf-8"))
        if isinstance(res, str):
            return _FakeResp(res.encode("utf-8"))
        return _FakeResp(res)


def _today_cn_str() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


class TestStreetWireP2P3(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_sleep = intel_base.SLEEP
        intel_base.SLEEP = lambda _s: None
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        intel_base.SLEEP = self._orig_sleep
        self.tmp.cleanup()

    # ------------------------------------------------------------------ 1. T0 official
    def test_official_ah_fed_and_sec(self) -> None:
        today = _today_cn_str()
        pcfg = {
            "l2_contracts": [{"code": "sz300308", "name": "中际旭创"}, {"code": "sz159316", "name": "港股通创新药ETF易方达"}],
            "watchlist": [{"code": "hk01810", "name": "小米集团-W"}],
            "l1_holdings": [],
        }

        def ah_fn(url, _req):
            if "stock_list=300308" in url:
                return {"data": {"list": [{"notice_date": f"{today} 00:00:00", "title": "2026年度业绩预告", "art_code": "AN100"}]}}
            return {"data": {"list": []}}

        fr_ah = intel_official.fetch_official(
            {"id": "official_ah_announcements", "platform": "official", "handle": "ah_announcements", "max_items_per_run": 20},
            None, opener=_FakeOpener(ah_fn), portfolio_cfg=pcfg,
        )
        self.assertEqual(fr_ah.status, "OK")
        self.assertEqual(len(fr_ah.records), 1)  # ETF sz159316 已被自动过滤
        self.assertEqual(fr_ah.records[0].boost, 60.0)
        self.assertEqual(fr_ah.records[0].native_symbols, [("sz300308", "中际旭创")])

        # Fed RSS（含 UTF-8 BOM）
        fed_xml = (
            '\ufeff<?xml version="1.0" encoding="utf-8" ?>'
            '<rss version="2.0"><channel><title>Federal Reserve</title>'
            '<item><title>Federal Reserve issues FOMC statement</title>'
            '<link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261210a.htm</link>'
            '<pubDate>Wed, 10 Dec 2026 19:00:00 GMT</pubDate>'
            '<description>FOMC decides to cut target range.</description></item></channel></rss>'
        )
        fr_fed = intel_official.fetch_official(
            {"id": "official_fed_rss", "platform": "official", "handle": "fed_rss", "max_items_per_run": 10},
            None, opener=_FakeOpener(lambda _u, _r: fed_xml),
        )
        self.assertEqual(fr_fed.status, "OK")
        self.assertEqual(fr_fed.records[0].boost, 80.0)

        # SEC EDGAR 8-K + 同日多申报游标不漏抓
        sec_json = {
            "filings": {
                "recent": {
                    "form": ["8-K", "4"],
                    "filingDate": [today, today],
                    "accessionNumber": ["0001045810-26-000100", "0001045810-26-000101"],
                    "primaryDocument": ["nvda8k.htm", "form4.xml"],
                    "primaryDocDescription": ["8-K", "4"],
                }
            }
        }
        fr_sec = intel_official.fetch_official(
            {"id": "official_sec_edgar", "platform": "official", "handle": "sec_edgar",
             "sec_watch": {"105.NVDA": ["英伟达", "0001045810"]}, "max_items_per_run": 10},
            None, opener=_FakeOpener(lambda _u, _r: sec_json),
        )
        self.assertEqual(fr_sec.status, "OK")
        self.assertEqual(len(fr_sec.records), 1)
        self.assertIn("英伟达（105.NVDA）", fr_sec.records[0].raw_text)
        self.assertEqual(fr_sec.records[0].native_symbols, [("105.NVDA", "英伟达")])

        # 当 cursor == today 时仍应抓取到同日新增的 AVGO 8-K
        fr_sec_same_day = intel_official.fetch_official(
            {"id": "official_sec_edgar", "platform": "official", "handle": "sec_edgar",
             "sec_watch": {"105.AVGO": ["博通", "0001730168"]}, "max_items_per_run": 10},
            today, opener=_FakeOpener(lambda _u, _r: sec_json),
        )
        self.assertEqual(fr_sec_same_day.status, "OK")
        self.assertEqual(fr_sec_same_day.records[0].native_symbols, [("105.AVGO", "博通")])

    # ------------------------------------------------------------------ 2. Truth Social / TG / WSCN / Jin10 / RSS
    def test_truth_social_telegram_rss_and_cross_source_flash(self) -> None:
        # Truth Social API + 失败自动回退 RSS
        ts_statuses = [{
            "id": "1150001", "created_at": "2026-12-12T18:00:00Z",
            "content": "<p>Huge tariff announcement coming Monday!</p>",
            "url": "https://truthsocial.com/@realDonaldTrump/posts/1150001",
            "favourites_count": 25000, "reblogs_count": 3000, "replies_count": 800,
            "account": {"display_name": "Donald J. Trump"}, "media_attachments": [],
        }]
        fr_ts = intel_truth_social.fetch_truth_social(
            {"id": "ts_realDonaldTrump", "platform": "truth_social", "handle": "realDonaldTrump"},
            None, opener=_FakeOpener(lambda _u, _r: ts_statuses),
        )
        self.assertEqual(fr_ts.status, "OK")
        self.assertEqual(fr_ts.records[0].boost, 100.0)

        rss_fb = '<rss version="2.0"><channel><title>TT</title><item><title>Fallback Post</title><link>https://trumpstruth.org/1</link><pubDate>Sat, 12 Dec 2026 18:00:00 GMT</pubDate></item></channel></rss>'
        fr_fb = intel_truth_social.fetch_truth_social(
            {"id": "ts_realDonaldTrump", "platform": "truth_social", "handle": "realDonaldTrump", "fallback_rss": "https://trumpstruth.org/feed"},
            None, opener=_FakeOpener(lambda u, _r: OSError("down") if "truthsocial.com" in u else rss_fb),
        )
        self.assertEqual(fr_fb.status, "OK")
        self.assertEqual(fr_fb.records[0].platform, "truth_social")

        # Telegram nested HTML + 自闭合 <br/> 不截断正文与时间
        tg_html = (
            '<div class="tgme_widget_message" data-post="FinancialJuice/100">'
            '<div class="tgme_widget_message_forwarded_from"><span class="tgme_widget_message_forwarded_from_name">Desk</span></div>'
            '<div class="tgme_widget_message_text">Fed officials <b>signal</b> pause<br/>on rate cuts<br/>across 2027</div>'
            '<div class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.t.me/a.jpg\')"></div>'
            '<span class="tgme_widget_message_views">1.2K</span>'
            '<time datetime="2026-12-12T16:00:00+00:00"></time></div>'
        )
        fr_tg = intel_telegram.fetch_telegram(
            {"id": "tg_financialjuice", "platform": "telegram", "handle": "FinancialJuice"},
            "99", opener=_FakeOpener(lambda _u, _r: tg_html),
        )
        self.assertEqual(fr_tg.status, "OK")
        self.assertEqual(fr_tg.new_cursor, "100")
        self.assertIn("[转发自 Desk]", fr_tg.records[0].raw_text)
        self.assertIn("across 2027", fr_tg.records[0].raw_text)
        self.assertEqual(fr_tg.records[0].published_at, "2026-12-13T00:00:00+08:00")
        self.assertEqual(fr_tg.records[0].media_urls, ["https://cdn.t.me/a.jpg"])

        # RSS 内联标签 + 同秒双条目 {ts}|{id} 游标不漏抓
        rss_inline = (
            '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Feed</title>'
            '<item><guid>g1</guid><title>Nvidia <b>Blackwell</b> update</title>'
            '<link>https://example.com/1</link><pubDate>Sat, 12 Dec 2026 16:00:00 GMT</pubDate>'
            '<description>First</description></item></channel></rss>'
        )
        fr_r1 = intel_rss.fetch_rss(
            {"id": "rss_test", "platform": "rss", "handle": "https://example.com/feed"},
            None, opener=_FakeOpener(lambda _u, _r: rss_inline),
        )
        self.assertEqual(fr_r1.records[0].title, "Nvidia Blackwell update")
        rss_same_sec = (
            '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Feed</title>'
            '<item><guid>g1</guid><title>Nvidia <b>Blackwell</b> update</title><link>https://example.com/1</link><pubDate>Sat, 12 Dec 2026 16:00:00 GMT</pubDate></item>'
            '<item><guid>g2</guid><title>Second same second item</title><link>https://example.com/2</link><pubDate>Sat, 12 Dec 2026 16:00:00 GMT</pubDate></item>'
            '</channel></rss>'
        )
        fr_r2 = intel_rss.fetch_rss(
            {"id": "rss_test", "platform": "rss", "handle": "https://example.com/feed"},
            fr_r1.new_cursor, opener=_FakeOpener(lambda _u, _r: rss_same_sec),
        )
        self.assertEqual(len(fr_r2.records), 1)
        self.assertEqual(fr_r2.records[0].raw_text, "Second same second item")

        # Atom RSS (如 WeWe-RSS)
        atom = (
            '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
            '<title>WeWe-RSS</title><entry><id>w1</id><title>行业调研</title>'
            '<link href="https://mp.weixin.qq.com/s/abc"/><updated>2026-12-12T10:00:00+08:00</updated>'
            '<content type="html">&lt;p&gt;中际旭创800G出货顺利&lt;/p&gt;</content></entry></feed>'
        )
        fr_atom = intel_rss.fetch_rss(
            {"id": "rss_wewe", "platform": "rss", "handle": "http://127.0.0.1:4000/feeds/all.atom"},
            None, opener=_FakeOpener(lambda _u, _r: atom),
        )
        self.assertEqual(fr_atom.status, "OK")
        self.assertEqual(fr_atom.records[0].url, "https://mp.weixin.qq.com/s/abc")

        # 财联社 + 华尔街见闻 + 金十数据跨源同闻共振折叠（cluster_source_count == 3）
        now_ts = int(time.time())
        shared_body = "据供应链最新调研消息，中际旭创明年1.6T光模块已锁定北美大客户主要份额并进入量产阶段。"
        cls_rec = intel_cls.parse_cls_item({
            "id": 301, "ctime": now_ts, "level": "B", "title": "光模块动态",
            "content": f"【光模块动态】财联社12月13日电，{shared_body}",
        }, "cls_telegraph")
        fr_wscn = intel_flash.fetch_wscn(
            {"id": "wscn_global", "platform": "wscn", "handle": "global-channel"}, None,
            opener=_FakeOpener(lambda _u, _r: {"data": {"items": [{
                "id": 401, "display_time": now_ts, "title": "光模块动态",
                "content_text": f"华尔街见闻12月13日讯，{shared_body}", "score": 2, "symbols": [{"key": "300308.SZ", "name": "中际旭创"}],
            }]}}),
        )
        fr_jin10 = intel_flash.fetch_jin10(
            {"id": "jin10_flash", "platform": "jin10", "handle": "flash"}, None,
            opener=_FakeOpener(lambda _u, _r: {"data": [
                {"id": "20261213001", "time": "2026-12-13 00:25:00", "important": 0, "data": {"lock": "vip", "content": "locked"}},
                {"id": "20261213002", "time": "2026-12-13 00:26:00", "important": 1, "data": {"content": f"金十数据12月13日讯，{shared_body}"}},
            ]}),
        )
        self.assertEqual(len(fr_jin10.records), 1)  # VIP 锁定项已跳过
        self.assertEqual(fr_jin10.records[0].boost, 80.0)

        db = self.tmp_path / "cross.db"
        store.init_db(db)
        scfg = config.load_sources()
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            pipeline.ingest_records(conn, [cls_rec], {"tier": "T2"}, 55.0, idx, scfg["meta"])
            pipeline.ingest_records(conn, fr_wscn.records, {"tier": "T2"}, 55.0, idx, scfg["meta"])
            pipeline.ingest_records(conn, fr_jin10.records, {"tier": "T2"}, 55.0, idx, scfg["meta"])
            rows, total = store.query_items(conn, collapse_dups=True)
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["cluster_size"], 3)
        self.assertEqual(rows[0]["cluster_source_count"], 3)

    def test_simhash_isolation_symbol_merge_and_url_ssrf_safety(self) -> None:
        # 1. URL XSS 与 SSRF 校验
        self.assertEqual(config.sanitize_url("javascript:alert(1)"), "")
        self.assertEqual(config.sanitize_url("/media/shot_1.png", allow_media=True), "/media/shot_1.png")
        self.assertEqual(config.sanitize_url("/media/../x.png", allow_media=True), "")
        with self.assertRaises(ValueError):
            config.validate_source(
                {"id": "rss_ssrf", "platform": "rss", "handle": "http://169.254.169.254/latest", "tier": "T2"},
                {"T0", "T1", "T2", "T3"},
            )

        # 2. 不同标的（小米 vs 地平线）同模板、同源、official 均不误折叠；跨源折叠时子条目标的合并到主条目
        db = self.tmp_path / "iso.db"
        store.init_db(db)
        scfg = config.load_sources()
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        now_iso = store.now_cn_iso()
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            # official 不同标的同模板公告不得模糊折叠
            o1 = IntelRecord(platform="official", source_id="official_ah_announcements", external_id="a1",
                             author_name="交易所公告", published_at=now_iso, title="翌日披露报表",
                             raw_text="【小米集团-W（01810.HK） 官方公告】翌日披露报表（公告日期：2026-12-12）",
                             url="https://data.eastmoney.com/1", native_symbols=[("hk01810", "小米集团-W")])
            o2 = IntelRecord(platform="official", source_id="official_ah_announcements", external_id="a2",
                             author_name="交易所公告", published_at=now_iso, title="翌日披露报表",
                             raw_text="【地平线机器人-W（09660.HK） 官方公告】翌日披露报表（公告日期：2026-12-12）",
                             url="https://data.eastmoney.com/2", native_symbols=[("hk09660", "地平线机器人-W")])
            c_off = pipeline.ingest_records(conn, [o1, o2], {"tier": "T0"}, 100.0, idx, scfg["meta"])
            self.assertEqual(c_off, {"new": 2, "dup_folded": 0, "existing": 0})

            # 跨源折叠：主条目未含 native_symbols，子条目含 native_symbols（中际旭创 sz300308），折叠后主条目可被 bucket=holdings 命中
            m1 = IntelRecord(platform="jin10", source_id="jin10_flash", external_id="j1",
                             author_name="金十", published_at=now_iso, title="",
                             raw_text="据供应链最新调研消息，北美大客户明年1.6T光模块主力供应商份额已锁定并进入量产阶段。",
                             url="https://flash.jin10.com/detail/1")
            m2 = IntelRecord(platform="wscn", source_id="wscn_global", external_id="w1",
                             author_name="见闻", published_at=now_iso, title="",
                             raw_text="华尔街见闻12月13日讯，据供应链最新调研消息，北美大客户明年1.6T光模块主力供应商份额已锁定并进入量产阶段。",
                             url="https://wallstreetcn.com/1", native_symbols=[("sz300308", "中际旭创")])
            c1 = pipeline.ingest_records(conn, [m1], {"tier": "T2"}, 55.0, idx, scfg["meta"])
            c2 = pipeline.ingest_records(conn, [m2], {"tier": "T2"}, 55.0, idx, scfg["meta"])
            self.assertEqual(c1["new"], 1)
            self.assertEqual(c2["dup_folded"], 1)
            h_rows, h_tot = store.query_items(conn, bucket="holdings", collapse_dups=True)
            self.assertEqual(h_tot, 3)  # o1(小米L1) + o2(地平线L1) + m1(合并m2的中际旭创L2)
            m_row = next(r for r in h_rows if r["item_uid"] == "jin10:j1")
            self.assertEqual(m_row["best_bucket"], "L2")
            self.assertEqual(m_row["symbols"][0]["code"], "sz300308")

    # ------------------------------------------------------------------ 3. OCR & LLM
    def test_ocr_and_llm_enrichment(self) -> None:
        cleaned = intel_ocr.clean_ocr_cjk_spacing("中 际 旭 创 300308 Nvidia Blackwell 订 单")
        self.assertEqual(cleaned, "中际旭创 300308 Nvidia Blackwell 订单")

        with mock.patch.object(intel_ocr.shutil, "which", side_effect=lambda cmd: "/usr/bin/powershell" if cmd == "powershell" else None), \
             mock.patch.object(intel_ocr, "_run_winrt", return_value="中 际 旭 创 800G 爆 单"):
            res = intel_ocr.ocr_image_bytes(b"\x89PNG\r\n\x1a\nfake", ".png")
        self.assertEqual(res["engine"], "winrt")
        self.assertEqual(res["text"], "中际旭创 800G 爆单")

        # LLM rule + mock OpenAI API
        db = self.tmp_path / "llm.db"
        src_path = self.tmp_path / "sources.json"
        scfg = copy.deepcopy(config.load_sources())
        config.save_sources(scfg, src_path)
        store.init_db(db)
        idx = config.build_entity_index(scfg, portfolio_cfg="auto")
        now_iso = store.now_cn_iso()
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            pipeline.ingest_records(conn, [IntelRecord(
                platform="cls", source_id="cls_telegraph", external_id="7701", author_name="财联社",
                published_at=now_iso, title="订单上调", raw_text="中际旭创1.6T光模块海外订单上调超预期",
                url="https://www.cls.cn/detail/7701", boost=60,
            )], {"tier": "T2"}, 55.0, idx, scfg["meta"])

        # 无 Key 时 rule 模式可用，llm 模式报 NO_API_KEY
        with mock.patch.dict("os.environ", {}, clear=True):
            r_no_key = intel_llm.run_enrichment(mode="llm", db_path=db, sources_path=src_path, secrets_dir=self.tmp_path / "sec")
            self.assertEqual(r_no_key["status"], "NO_API_KEY")
            r_rule = intel_llm.run_enrichment(mode="auto", db_path=db, sources_path=src_path, secrets_dir=self.tmp_path / "sec")
            self.assertEqual(r_rule["mode"], "rule")
            self.assertEqual(r_rule["processed"], 1)

        # 有 Key 时 LLM 模式落库
        fake_llm_resp = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "中际旭创（300308）1.6T 光模块海外订单预期上修。",
                        "event_key": "2026-12-13:sz300308-orders",
                        "polarity": "bullish",
                        "verification_criteria": "核对中际旭创（300308）后续季度指引及北美云厂商 CapEx",
                        "falsification_criteria": "若管理层辟谣或毛利率环比回落",
                        "confidence": "medium",
                    }, ensure_ascii=False)
                }
            }]
        }
        with mock.patch.dict("os.environ", {"STREETWIRE_LLM_API_KEY": "sk-test"}, clear=False):
            r_llm = intel_llm.run_enrichment(
                mode="llm", include_rule=True, db_path=db, sources_path=src_path,
                secrets_dir=self.tmp_path / "sec", opener=_FakeOpener(lambda _u, _r: fake_llm_resp),
            )
        self.assertEqual(r_llm["status"], "OK")
        self.assertEqual(r_llm["processed"], 1)
        with store.get_connection(db) as conn:
            items, _ = store.query_items(conn, event_key="2026-12-13:sz300308-orders", polarity="bullish")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["llm_status"], "done")

    # ------------------------------------------------------------------ 4. 三期排行榜
    def test_leaderboard_and_apply_recommendation(self) -> None:
        db = self.tmp_path / "lb.db"
        store.init_db(db)
        scfg = {
            "meta": {"version": "p3.0"},
            "tier_definitions": {"T0": {"weight": 100}, "T1": {"weight": 80}, "T2": {"weight": 55}, "T3": {"weight": 25}},
            "sources": [
                {"id": "src_star", "platform": "xueqiu", "handle": "100001", "name": "高胜率源", "tier": "T3", "mode": "daily", "enabled": True},
                {"id": "src_bad", "platform": "x", "handle": "badkol", "name": "低胜率源", "tier": "T1", "mode": "daily", "enabled": True},
                {"id": "src_noise", "platform": "x", "handle": "noisekol", "name": "高噪音源", "tier": "T2", "mode": "daily", "enabled": True},
            ],
        }
        now_iso = store.now_cn_iso()
        with store.get_connection(db) as conn:
            store.sync_sources(conn, scfg)
            # src_star: 5 confirmed, 1 refuted -> hit 83.3% -> PROMOTE (T3 -> T2)
            for i in range(6):
                iid = store.insert_item(conn, {
                    "item_uid": f"xueqiu:star_{i}", "source_id": "src_star", "platform": "xueqiu",
                    "author_name": "Star", "source_tier": "T3", "published_at": now_iso, "fetched_at": now_iso,
                    "title": "", "raw_text": f"s{i}", "clean_text": f"s{i}", "url": "", "importance_score": 50,
                })
                store.update_item_flags(conn, iid, verify_status=("confirmed" if i < 5 else "refuted"))
            # src_bad: 1 confirmed, 4 refuted -> hit 20% -> DEMOTE (T1 -> T2)
            for i in range(5):
                iid = store.insert_item(conn, {
                    "item_uid": f"x:bad_{i}", "source_id": "src_bad", "platform": "x",
                    "author_name": "Bad", "source_tier": "T1", "published_at": now_iso, "fetched_at": now_iso,
                    "title": "", "raw_text": f"b{i}", "clean_text": f"b{i}", "url": "", "importance_score": 50,
                })
                store.update_item_flags(conn, iid, verify_status=("confirmed" if i == 0 else "refuted"))
            # src_noise: 8 noise -> MUTE
            for i in range(8):
                iid = store.insert_item(conn, {
                    "item_uid": f"x:noise_{i}", "source_id": "src_noise", "platform": "x",
                    "author_name": "Noise", "source_tier": "T2", "published_at": now_iso, "fetched_at": now_iso,
                    "title": "", "raw_text": f"n{i}", "clean_text": f"n{i}", "url": "", "importance_score": 30,
                })
                store.update_item_flags(conn, iid, verify_status="noise")

            board = analytics.compute_leaderboard(conn, scfg)
        by_id = {r["source_id"]: r for r in board}
        self.assertEqual(by_id["src_star"]["recommendation"], "PROMOTE")
        self.assertEqual(by_id["src_bad"]["recommendation"], "DEMOTE")
        self.assertEqual(by_id["src_noise"]["recommendation"], "MUTE")

        analytics.apply_recommendation(scfg, "src_star", "PROMOTE")
        analytics.apply_recommendation(scfg, "src_noise", "MUTE")
        self.assertEqual(next(s for s in scfg["sources"] if s["id"] == "src_star")["tier"], "T2")
        self.assertEqual(next(s for s in scfg["sources"] if s["id"] == "src_noise")["mode"], "on_demand")

    # ------------------------------------------------------------------ 5. Web P2/P3 + 安全 + 调度 + 日报联动
    def test_web_inbox_ocr_media_backlog_schedule_and_daily_radar(self) -> None:
        db = self.tmp_path / "sw.db"
        src_path = self.tmp_path / "rumor_sources.json"
        img_dir = self.tmp_path / "imgs"
        scfg = copy.deepcopy(config.load_sources())
        config.save_sources(scfg, src_path)

        srv = intel_web.make_server(
            port=0, db_path=db, sources_path=src_path, portfolio_cfg="auto",
            output_dir=self.tmp_path / "out", secrets_dir=self.tmp_path / "sec", inbox_images_dir=img_dir,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def req(method: str, path: str, body: dict | None = None):
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                data = json.dumps(body).encode("utf-8") if body is not None else None
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, resp.read()
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.read()

            # /api/inbox/ocr + /media/<file> + 路径穿越拦截
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
            b64 = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
            with mock.patch.object(intel_ocr, "ocr_image_bytes", return_value={"ok": True, "text": "中际旭创 800G 小作文", "engine": "winrt"}):
                st_o, raw_o = req("POST", "/api/inbox/ocr", {"filename": "shot.png", "image_base64": b64})
            self.assertEqual(st_o, 200)
            ocr_j = json.loads(raw_o.decode("utf-8"))
            self.assertEqual(ocr_j["text"], "中际旭创 800G 小作文")

            st_m, raw_m = req("GET", ocr_j["media_url"])
            self.assertEqual(st_m, 200)
            self.assertEqual(raw_m, png_bytes)

            st_bad, _ = req("GET", "/media/../../rumor_sources.json")
            self.assertEqual(st_bad, 404)

            # /api/inbox 投喂入库并触发持仓匹配
            st_in, raw_in = req("POST", "/api/inbox", {
                "title": "微信群传闻", "text": ocr_j["text"], "tier": "T3", "media_urls": [ocr_j["media_url"]],
            })
            self.assertEqual(st_in, 200)
            in_j = json.loads(raw_in.decode("utf-8"))
            self.assertEqual(in_j["counts"]["new"], 1)
            self.assertEqual(in_j["item"]["symbols"][0]["code"], "sz300308")

            # /api/backlog/0 持久化
            st_bl, raw_bl = req("PATCH", "/api/backlog/0", {"done": False, "user_note": "复核中"})
            self.assertEqual(st_bl, 200)
            self.assertEqual(json.loads(raw_bl.decode("utf-8"))["item"]["user_note"], "复核中")

            # /api/enrich 非法 mode 校验返回 400
            st_bad_en, _ = req("POST", "/api/enrich", {"mode": "bad_mode"})
            self.assertEqual(st_bad_en, 400)

            # /api/leaderboard
            st_lb, raw_lb = req("GET", "/api/leaderboard")
            self.assertEqual(st_lb, 200)
            self.assertGreater(len(json.loads(raw_lb.decode("utf-8"))["rows"]), 5)
        finally:
            srv.shutdown()
            srv.server_close()

        # Price-In DB 回退（radar_snapshot.json 缺失时从只读 research_history.db 读取）
        rdb = self.tmp_path / "rh.db"
        rconn = sqlite3.connect(str(rdb))
        rconn.execute("CREATE TABLE daily_snapshots (snap_date TEXT, code TEXT, price REAL, pct REAL, signal TEXT, updated_at TEXT)")
        rconn.execute("CREATE TABLE macro_history (snap_date TEXT, secid TEXT, price REAL, pct REAL, updated_at TEXT)")
        rconn.execute("INSERT INTO daily_snapshots VALUES ('2026-12-12','hk01810',24.5,-1.2,'⚪','2026-12-12 15:00:00')")
        rconn.execute("INSERT INTO macro_history VALUES ('2026-12-12','105.NVDA',180.0,2.5,'2026-12-12 15:00:00')")
        rconn.commit()
        rconn.close()
        pctx, pgen = config.load_price_context(path=self.tmp_path / "missing.json", research_db_path=rdb)
        self.assertIn("hk01810", pctx)
        self.assertIn("105.NVDA", pctx)
        self.assertEqual(pgen, "2026-12-12 15:00:00")

        # 定时任务规格
        specs = run_scheduled.manage_schtasks("dry-run")
        self.assertEqual([s["time"] for s in specs], ["08:30", "14:15"])

        # tools/daily_radar.py 只读联动（独立子进程运行，与真实隔离环境一致）
        import subprocess

        script = (
            "import json, sys; sys.path.insert(0, r'tools'); "
            "import daily_radar as dr; "
            f"d = dr.load_streetwire_digest(db_path=r'{db}', hours=24, limit=5); "
            "assert d is not None and d['holdings_24h'] == 1 and len(d['items']) == 1; "
            "md = dr.render_markdown_report({'meta':{'generated_at':'2026-12-13','config_version':'p1.0','kimi_status':'ok'},"
            "'audit':{'mode_label':'test','alerts':[],'cross_checks':[]},"
            "'risk_locks':{'l2':[],'l1_alerts':[]},'equity_etf':[],"
            "'bond_etf':{'summary':{'usdcny':'-','curve_regime':'-','repos':[],'futures':[],'relative_value':'-'},'rows':[]},"
            "'microstructure':[],'fundamentals':[],'streetwire':d}); "
            "assert '9. 路边社近 24 小时高优舆情摘要' in md and '中际旭创（300308）' in md; "
            "print('RADAR_LINK_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=str(ROOT_DIR),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("RADAR_LINK_OK", proc.stdout)

    def test_native_login_noninteractive_lockfile(self) -> None:
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = 0  # 模拟 hand-off 秒退
        called = []

        with mock.patch.object(intel_browser, "find_chrome_executable", return_value=r"C:\Chrome\chrome.exe"), \
             mock.patch("subprocess.Popen", return_value=fake_proc), \
             mock.patch.object(intel_browser, "_profile_is_locked", side_effect=[True, False, False]) as lock_m, \
             mock.patch.object(intel_browser, "_verify_persisted_login", return_value=True), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch("builtins.input", side_effect=AssertionError("interactive=False 不应调用 input()")):
            rc = intel_browser.run_login("x", self.tmp_path / "prof", timeout_s=30,
                                         on_success=lambda: called.append(True), mode="native", interactive=False)

        self.assertEqual(rc, 0)
        self.assertEqual(called, [True])
        self.assertGreaterEqual(lock_m.call_count, 2)

    def test_web_login_and_auto_login_on_trip(self) -> None:
        import intel_pipeline

        db = self.tmp_path / "sw_login.db"
        src_path = self.tmp_path / "rumor_sources.json"
        scfg = copy.deepcopy(config.load_sources())
        config.save_sources(scfg, src_path)

        srv = intel_web.make_server(
            port=0, db_path=db, sources_path=src_path, portfolio_cfg="auto",
            output_dir=self.tmp_path / "out", secrets_dir=self.tmp_path / "sec",
            inbox_images_dir=self.tmp_path / "imgs",
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def req(method: str, path: str, body: dict | None = None):
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                data = json.dumps(body).encode("utf-8") if body is not None else None
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            st_bad, _ = req("POST", "/api/login", {"platform": "cls"})
            self.assertEqual(st_bad, 400)

            gate = threading.Event()
            done_login = threading.Event()

            def blocking_login(*_a, **kw):
                gate.wait(timeout=3)
                if kw.get("on_success"):
                    kw["on_success"]()
                done_login.set()
                return 0

            with mock.patch.object(intel_browser, "playwright_available", return_value=True), \
                 mock.patch.object(intel_browser, "run_login", side_effect=blocking_login):
                st_ok, j_ok = req("POST", "/api/login", {"platform": "x", "auto_refetch": False})
                self.assertEqual(st_ok, 200)
                self.assertTrue(j_ok["started"])
                st_409_l, _ = req("POST", "/api/login", {"platform": "xueqiu"})
                st_409_f, _ = req("POST", "/api/fetch", {"platform": "x"})
                self.assertEqual(st_409_l, 409)
                self.assertEqual(st_409_f, 409)
                gate.set()
                self.assertTrue(done_login.wait(timeout=3))
                for _ in range(30):
                    st_ls, j_ls = req("GET", "/api/login/status")
                    self.assertEqual(st_ls, 200)
                    if not j_ls["state"]["running"]:
                        break
                    time.sleep(0.05)
                self.assertEqual(j_ls["state"]["status"], "SUCCESS")

            # auto_login=True 在 TRIPPED_AUTH 后自动弹登录并自动重拉一次
            fetch_calls: list[dict] = []
            login_calls: list[dict] = []
            refetched = threading.Event()

            def fake_run_fetch(**kw):
                fetch_calls.append(kw)
                if len(fetch_calls) == 1:
                    return {
                        "run_id": 1, "status": "TRIPPED", "elapsed_s": 0.1,
                        "sources": [{"source_id": "x_a", "platform": "x", "status": "TRIPPED_AUTH",
                                     "fetched": 0, "new": 0, "dup_folded": 0, "existing": 0, "elapsed_s": 0.1, "message": "登录墙"}],
                        "totals": {"fetched": 0, "new": 0, "dup_folded": 0, "existing": 0},
                    }
                refetched.set()
                return {
                    "run_id": 2, "status": "OK", "elapsed_s": 0.1,
                    "sources": [{"source_id": "x_a", "platform": "x", "status": "OK",
                                 "fetched": 2, "new": 2, "dup_folded": 0, "existing": 0, "elapsed_s": 0.1, "message": "ok"}],
                    "totals": {"fetched": 2, "new": 2, "dup_folded": 0, "existing": 0},
                }

            def fake_auto_login(plat, *_a, **kw):
                login_calls.append({"platform": plat, **kw})
                if kw.get("on_success"):
                    kw["on_success"]()
                return 0

            with mock.patch.object(intel_browser, "playwright_available", return_value=True), \
                 mock.patch.object(intel_pipeline, "run_fetch", side_effect=fake_run_fetch), \
                 mock.patch.object(intel_browser, "run_login", side_effect=fake_auto_login):
                st_af, _ = req("POST", "/api/fetch", {"platform": "x", "auto_login": True})
                self.assertEqual(st_af, 200)
                self.assertTrue(refetched.wait(timeout=4), "登录成功后应自动重拉一次")
                for _ in range(30):
                    _, j_fs = req("GET", "/api/fetch/status")
                    _, j_ls = req("GET", "/api/login/status")
                    if not j_fs["state"]["running"] and not j_ls["state"]["running"]:
                        break
                    time.sleep(0.05)

            self.assertEqual(len(login_calls), 1)
            self.assertEqual(login_calls[0]["platform"], "x")
            self.assertFalse(login_calls[0]["interactive"])
            self.assertEqual(len(fetch_calls), 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
