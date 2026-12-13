"""StreetWire 本地看板后端：仅监听 127.0.0.1 的 ThreadingHTTPServer + REST API。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import intel_analytics as analytics
import intel_config as config
import intel_llm
import intel_store as store
import intel_translator
from providers import intel_browser, intel_ocr

MAX_BODY = 512 * 1024
MAX_OCR_BODY = 10 * 1024 * 1024
_MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+\.(png|jpg|jpeg|webp|bmp)$")
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


class FetchManager:
    """后台拉取任务的互斥管理（同一时刻只允许一个任务，防止并发撞风控）。"""

    def __init__(self, db_path: Any, sources_path: Any, portfolio_cfg: Any, secrets_dir: Any = None):
        self.lock = threading.Lock()
        self.db_path, self.sources_path, self.portfolio_cfg = db_path, sources_path, portfolio_cfg
        self.secrets_dir = secrets_dir
        self.login_manager: LoginManager | None = None
        self.triage_manager: TriageManager | None = None
        self.state: dict[str, Any] = {"running": False, "trigger": None, "target": None, "started_at": None,
                                      "current_source": None, "done": 0, "total": 0, "last_summary": None,
                                      "error": None, "auto_login_platform": None}

    def is_running(self) -> bool:
        with self.lock:
            return bool(self.state["running"])

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.state)

    def start(self, platform: str | None, source_id: str | None, auto_login: bool = False) -> bool:
        if self.login_manager and self.login_manager.is_running():
            return False
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=True, trigger="web_manual", target=source_id or platform or "all",
                              started_at=store.now_cn_iso(), current_source=None, done=0, total=0,
                              error=None, auto_login_platform=None)
        threading.Thread(target=self._run, args=(platform, source_id, auto_login), daemon=True).start()
        return True

    def _progress(self, ev: dict[str, Any]) -> None:
        with self.lock:
            self.state["current_source"] = ev.get("source_id")
            self.state["done"] = ev.get("done", self.state["done"])
            self.state["total"] = ev.get("total", self.state["total"])

    def _detect_tripped_auth_platform(self, summary: dict[str, Any] | None) -> str | None:
        rows = (summary or {}).get("sources") or []
        for r in rows:
            if r.get("status") == "TRIPPED_AUTH" and r.get("platform") in ("x", "xueqiu"):
                return str(r["platform"])
        skipped = [r for r in rows if r.get("status") == "SKIPPED" and r.get("platform") in ("x", "xueqiu")]
        if skipped:
            with store.get_connection(self.db_path) as conn:
                states = store.get_source_states(conn)
            for r in skipped:
                if states.get(r.get("source_id"), {}).get("circuit_state") == "TRIPPED_AUTH":
                    return str(r["platform"])
        return None

    def _run(self, platform: str | None, source_id: str | None, auto_login: bool = False) -> None:
        import intel_pipeline

        summary, err, auto_plat = None, None, None
        try:
            summary = intel_pipeline.run_fetch(platform=platform, source_id=source_id, trigger="web_manual",
                                               progress=self._progress, db_path=self.db_path,
                                               sources_path=self.sources_path, portfolio_cfg=self.portfolio_cfg)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"

        if err is None and auto_login and self.login_manager:
            tripped_plat = self._detect_tripped_auth_platform(summary)
            if tripped_plat and intel_browser.playwright_available():
                if self.login_manager.start(tripped_plat, trigger="auto_on_trip",
                                            auto_refetch=True, check_fetch=False):
                    auto_plat = tripped_plat

        if err is None and (summary or {}).get("totals", {}).get("new", 0) > 0 and self.triage_manager:
            try:
                cfg = config.load_sources(self.sources_path)
                llm_cfg = intel_llm.load_llm_config(cfg, secrets_dir=self.secrets_dir)
                if llm_cfg.get("auto_triage_on_fetch", True) and llm_cfg.get("has_api_key"):
                    self.triage_manager.start(trigger="auto_after_fetch")
            except Exception:
                pass

        with self.lock:
            self.state.update(running=False, current_source=None, last_summary=summary,
                              error=err, auto_login_platform=auto_plat)


class LoginManager:
    """后台原生 Chrome 登录任务管理（与 FetchManager 互斥，避免共用 browser_profile 锁冲突）。"""

    def __init__(self, db_path: Any, sources_path: Any):
        self.lock = threading.Lock()
        self.db_path, self.sources_path = db_path, sources_path
        self.fetch_manager: FetchManager | None = None
        self.state: dict[str, Any] = {"running": False, "platform": None, "trigger": None, "status": "IDLE",
                                      "message": "", "started_at": None, "finished_at": None, "auto_refetch": False}

    def is_running(self) -> bool:
        with self.lock:
            return bool(self.state["running"])

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.state)

    def start(self, platform: str, *, trigger: str = "web_manual", timeout_s: int = 300,
              auto_refetch: bool = False, check_fetch: bool = True) -> bool:
        if check_fetch and self.fetch_manager and self.fetch_manager.is_running():
            return False
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=True, platform=platform, trigger=trigger, status="WAITING_USER",
                              message=f"已弹出原生 Chrome 登录 {platform}，请在浏览器完成登录后直接关闭窗口",
                              started_at=store.now_cn_iso(), finished_at=None, auto_refetch=auto_refetch)
        threading.Thread(target=self._run, args=(platform, timeout_s, auto_refetch), daemon=True).start()
        return True

    def _run(self, platform: str, timeout_s: int, auto_refetch: bool) -> None:
        cfg = config.load_sources(self.sources_path)
        profile = config.STREETWIRE_DIR / cfg["meta"].get("browser_profile_dir", "secrets/browser_profile")
        channel = cfg["meta"].get("browser_channel", "chrome")

        def on_success() -> None:
            with store.get_connection(self.db_path) as conn:
                store.sync_sources(conn, config.load_sources(self.sources_path))
                store.reset_circuit(conn, platform=platform)

        rc = 1
        status, msg = "NO_COOKIE", "窗口已关闭，未检测到有效登录 cookie"
        try:
            rc = intel_browser.run_login(platform, profile, timeout_s=timeout_s, on_success=on_success,
                                         channel=channel, mode="native", interactive=False)
            if rc == 0:
                status, msg = "SUCCESS", f"{platform} 登录成功，会话已持久化并重置熔断"
            elif rc == 2:
                status, msg = "TIMEOUT", f"{platform} 等待登录窗口关闭超时（{timeout_s}s）"
        except Exception as exc:
            status, msg = "ERROR", f"{type(exc).__name__}: {exc}"

        with self.lock:
            self.state.update(running=False, status=status, message=msg, finished_at=store.now_cn_iso())

        if rc == 0 and auto_refetch and self.fetch_manager:
            self.fetch_manager.start(platform, None, auto_login=False)


class EnrichManager:
    """后台结构化加工任务互斥管理。"""

    def __init__(self, db_path: Any, sources_path: Any, secrets_dir: Any):
        self.lock = threading.Lock()
        self.db_path, self.sources_path, self.secrets_dir = db_path, sources_path, secrets_dir
        self.state: dict[str, Any] = {"running": False, "mode": None, "done": 0, "total": 0,
                                      "last_result": None, "error": None}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.state)

    def start(self, mode: str, limit: int, min_score: float, include_rule: bool) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=True, mode=mode, done=0, total=0, error=None)
        threading.Thread(target=self._run, args=(mode, limit, min_score, include_rule), daemon=True).start()
        return True

    def _progress(self, ev: dict[str, Any]) -> None:
        with self.lock:
            self.state["done"] = ev.get("done", self.state["done"])
            self.state["total"] = ev.get("total", self.state["total"])

    def _run(self, mode: str, limit: int, min_score: float, include_rule: bool) -> None:
        res, err = None, None
        try:
            res = intel_llm.run_enrichment(
                mode=mode, limit=limit, min_score=min_score, include_rule=include_rule,
                db_path=self.db_path, sources_path=self.sources_path,
                secrets_dir=self.secrets_dir, progress=self._progress,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        with self.lock:
            self.state.update(running=False, last_result=res, error=err)


class TriageManager:
    """后台三级预加工队列（短快讯合批 + 长文要点 + 持仓精读预译），手动精读时自动让路。"""

    def __init__(self, db_path: Any, sources_path: Any, secrets_dir: Any):
        self.lock = threading.Lock()
        self.db_path, self.sources_path, self.secrets_dir = db_path, sources_path, secrets_dir
        self._manual_count = 0
        self._stop_event = threading.Event()
        self.state: dict[str, Any] = {
            "running": False, "trigger": None, "stage": None, "done": 0, "total": 0,
            "last_ids": [], "last_result": None, "error": None,
        }

    def manual_enter(self) -> None:
        with self.lock:
            self._manual_count += 1

    def manual_exit(self) -> None:
        with self.lock:
            self._manual_count = max(0, self._manual_count - 1)

    def is_manual_busy(self) -> bool:
        with self.lock:
            return self._manual_count > 0

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {**self.state, "paused": self._manual_count > 0}

    def stop(self) -> bool:
        self._stop_event.set()
        return True

    def start(self, *, trigger: str = "web_manual", since_hours: float | None = None,
              limit: int = 80, min_score: float = 0.0,
              pretranslate_holdings: bool | None = None) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self._stop_event.clear()
            self.state.update(
                running=True, trigger=trigger, stage="queued", done=0, total=0,
                last_ids=[], error=None,
            )
        threading.Thread(
            target=self._run,
            args=(since_hours, limit, min_score, pretranslate_holdings),
            daemon=True,
        ).start()
        return True

    def _progress(self, ev: dict[str, Any]) -> None:
        with self.lock:
            self.state["stage"] = ev.get("stage", self.state["stage"])
            self.state["done"] = ev.get("done", self.state["done"])
            self.state["total"] = ev.get("total", self.state["total"])
            if ev.get("last_ids"):
                self.state["last_ids"] = list(ev["last_ids"])

    def _run(self, since_hours: float | None, limit: int, min_score: float,
             pretranslate_holdings: bool | None) -> None:
        res, err = None, None
        try:
            res = intel_translator.run_triage(
                since_hours=since_hours, limit=limit, min_score=min_score,
                pretranslate_holdings=pretranslate_holdings,
                db_path=self.db_path, sources_path=self.sources_path,
                secrets_dir=self.secrets_dir, progress=self._progress,
                should_pause=self.is_manual_busy, should_stop=self._stop_event.is_set,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        with self.lock:
            self.state.update(running=False, stage=None, last_result=res, error=err)


class ApiError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _truthy(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.lower() in ("1", "true", "yes", "on")


def _decode_image_b64(raw_b64: str, filename: str) -> tuple[bytes, str]:
    s = (raw_b64 or "").strip()
    ext = Path(filename or "").suffix.lower()
    if s.startswith("data:"):
        head, _, s = s.partition(",")
        if "jpeg" in head or "jpg" in head:
            ext = ".jpg"
        elif "webp" in head:
            ext = ".webp"
        elif "bmp" in head:
            ext = ".bmp"
        else:
            ext = ".png"
    try:
        data = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(400, "图片 base64 解码失败") from exc
    if not data:
        raise ApiError(400, "图片内容为空")
    if data.startswith(b"\x89PNG"):
        ext = ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        ext = ".jpg"
    elif data.startswith(b"BM"):
        ext = ".bmp"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    if ext not in _MIME_BY_EXT:
        raise ApiError(400, "不支持的图片格式（仅限 PNG/JPG/WEBP/BMP）")
    return data, ext


def make_server(port: int = 8765, db_path: Any = None, sources_path: Any = None,
                portfolio_cfg: Any = "auto", output_dir: Any = None,
                secrets_dir: Any = None, inbox_images_dir: Any = None) -> ThreadingHTTPServer:
    store.init_db(db_path)
    fm = FetchManager(db_path, sources_path, portfolio_cfg, secrets_dir=secrets_dir)
    lm = LoginManager(db_path, sources_path)
    em = EnrichManager(db_path, sources_path, secrets_dir)
    tm = TriageManager(db_path, sources_path, secrets_dir)
    fm.login_manager = lm
    fm.triage_manager = tm
    lm.fetch_manager = fm
    html_path = config.WEB_DIR / "intel_dashboard.html"
    img_dir = Path(inbox_images_dir) if inbox_images_dir else config.INBOX_IMAGES_DIR

    class Handler(BaseHTTPRequestHandler):
        server_version = "StreetWire/2.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # 静默
            pass

        def _send(self, status: int, payload: Any, ctype: str = "application/json; charset=utf-8") -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            p = self.server.server_address[1]
            return self.headers.get("Host", "") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def _body(self, max_bytes: int = MAX_BODY) -> dict[str, Any]:
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                raise ApiError(415, "Content-Type 必须是 application/json")
            n = int(self.headers.get("Content-Length") or 0)
            if n > max_bytes:
                raise ApiError(413, "请求体过大")
            raw = self.rfile.read(n) if n else b"{}"
            try:
                d = json.loads(raw.decode("utf-8") or "{}")
            except ValueError as exc:
                raise ApiError(400, "JSON 解析失败") from exc
            if not isinstance(d, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            return d

        def _dispatch(self, method: str) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "Host 不被允许"})
            u = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if method == "GET" and u.path in ("/", "/index.html"):
                    return self._send(200, html_path.read_bytes(), "text/html; charset=utf-8")
                if method == "GET" and u.path.startswith("/media/"):
                    return self._serve_media(u.path[len("/media/"):])
                m_sse = re.fullmatch(r"/api/items/(\d+)/translate-stream", u.path) if method == "GET" else None
                if m_sse:
                    return self._serve_translate_stream(int(m_sse.group(1)), qs)
                if not u.path.startswith("/api/"):
                    raise ApiError(404, "not found")
                limit_bytes = MAX_OCR_BODY if u.path == "/api/inbox/ocr" else MAX_BODY
                body = self._body(limit_bytes) if method in ("POST", "PATCH", "PUT") else {}
                out = self._route(method, u.path, qs, body)
                self._send(200, out)
            except ApiError as exc:
                self._send(exc.status, {"error": exc.msg})
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            except Exception as exc:  # pragma: no cover
                self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _serve_media(self, fname: str) -> None:
            if not _MEDIA_NAME_RE.match(fname):
                raise ApiError(404, "文件不存在")
            target = (img_dir / fname).resolve()
            if target.parent != img_dir.resolve() or not target.is_file():
                raise ApiError(404, "文件不存在")
            ctype = _MIME_BY_EXT.get(target.suffix.lower(), "application/octet-stream")
            self._send(200, target.read_bytes(), ctype)

        def _serve_translate_stream(self, item_id: int, qs: dict[str, str]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()

            def emit(ev_name: str, payload: dict[str, Any]) -> None:
                frame = f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

            tm.manual_enter()
            try:
                force = _truthy(qs.get("force"), False)
                also_enrich = _truthy(qs.get("also_enrich"), True)
                for ev_name, payload in intel_translator.stream_translate_item_by_id(
                    item_id, force=force, also_enrich=also_enrich,
                    db_path=db_path, sources_path=sources_path, secrets_dir=secrets_dir,
                ):
                    if isinstance(payload, dict) and payload.get("item"):
                        self._attach_price_ctx([payload["item"]])
                    emit(ev_name, payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                try:
                    emit("error", {"error": f"{type(exc).__name__}: {exc}"})
                except OSError:
                    pass
            finally:
                tm.manual_exit()

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

        # ---- 路由
        def _route(self, method: str, path: str, qs: dict[str, str], body: dict[str, Any]) -> Any:
            if method == "GET" and path == "/api/config":
                cfg = config.load_sources(sources_path)
                _ctx, gen = config.load_price_context()
                llm_san = intel_llm.sanitize_llm_config(intel_llm.load_llm_config(cfg, secrets_dir=secrets_dir))
                return {
                    "tier_definitions": cfg["tier_definitions"],
                    "sectors": list(cfg.get("sector_keywords", {}).keys()),
                    "todo_backlog": cfg.get("todo_backlog", []),
                    "snapshot_generated_at": gen,
                    "platforms": sorted(config.VALID_PLATFORMS),
                    "llm": llm_san,
                    "ocr": intel_ocr.ocr_available(),
                }
            if method == "GET" and path == "/api/items":
                return self._items(qs)
            m = re.fullmatch(r"/api/items/(\d+)/duplicates", path)
            if method == "GET" and m:
                with store.get_connection(db_path) as conn:
                    return {"items": store.get_duplicates(conn, int(m.group(1)))}
            m = re.fullmatch(r"/api/items/(\d+)/translate", path)
            if method == "POST" and m:
                res = intel_translator.translate_item_by_id(
                    int(m.group(1)),
                    force=bool(body.get("force", False)),
                    also_enrich=bool(body.get("also_enrich", True)),
                    db_path=db_path,
                    sources_path=sources_path,
                    secrets_dir=secrets_dir,
                )
                if res.get("status") == "NOT_FOUND":
                    raise ApiError(404, res.get("message") or "条目不存在")
                if res.get("item"):
                    self._attach_price_ctx([res["item"]])
                return {"ok": res.get("status") == "OK", **res}
            m = re.fullmatch(r"/api/items/(\d+)/translation", path)
            if method == "PUT" and m:
                item_id = int(m.group(1))
                title_zh = str(body["title_zh"]).strip()[:160] if body.get("title_zh") is not None else None
                trans_text = str(body["translated_text"]).strip() if body.get("translated_text") is not None else None
                raw_pairs = body.get("pairs")
                pairs: list[dict[str, Any]] | None = None
                if isinstance(raw_pairs, list):
                    pairs = []
                    for idx, entry in enumerate(raw_pairs):
                        if not isinstance(entry, dict):
                            continue
                        pairs.append({
                            "i": int(entry.get("i", idx)),
                            "en": str(entry.get("en") or ""),
                            "zh": str(entry.get("zh") or ""),
                        })
                    if trans_text is None and pairs:
                        trans_text = "\n\n".join(p["zh"] or p["en"] for p in pairs)
                engine = str(body.get("engine") or "chrome_local")[:64]
                with store.get_connection(db_path) as conn:
                    if not store.update_translation(
                        conn, item_id,
                        title_zh=title_zh,
                        translated_text=trans_text,
                        pairs=pairs,
                        engine=engine,
                    ):
                        raise ApiError(404, "条目不存在")
                    item = store.get_item(conn, item_id)
                self._attach_price_ctx([item])
                return {"ok": True, "item": item}
            m = re.fullmatch(r"/api/items/(\d+)", path)
            if method == "GET" and m:
                with store.get_connection(db_path) as conn:
                    item = store.get_item(conn, int(m.group(1)))
                if not item:
                    raise ApiError(404, "条目不存在")
                self._attach_price_ctx([item])
                return {"item": item}
            if method == "PATCH" and m:
                allowed = {k: body[k] for k in ("is_read", "is_starred", "verify_status", "user_note", "evidence_url") if k in body}
                with store.get_connection(db_path) as conn:
                    if not store.update_item_flags(conn, int(m.group(1)), **allowed):
                        raise ApiError(404, "条目不存在")
                    item = store.get_item(conn, int(m.group(1)))
                self._attach_price_ctx([item])
                return {"ok": True, "item": item}
            if path == "/api/sources" and method == "GET":
                return self._sources()
            if path == "/api/sources" and method == "POST":
                cfg = config.load_sources(sources_path)
                sid = body.get("id") or f"{body.get('platform', '')}_{body.get('handle', '')}"
                if any(s["id"] == sid for s in cfg["sources"]):
                    raise ApiError(400, f"信源已存在: {sid}")
                body["id"] = sid
                src = config.upsert_source(cfg, body)
                return self._save(cfg, src)
            m = re.fullmatch(r"/api/sources/([A-Za-z0-9_\-]+)", path)
            if m and method == "PATCH":
                cfg = config.load_sources(sources_path)
                if not any(s["id"] == m.group(1) for s in cfg["sources"]):
                    raise ApiError(404, "信源不存在")
                body["id"] = m.group(1)
                return self._save(cfg, config.upsert_source(cfg, body))
            if m and method == "DELETE":
                cfg = config.load_sources(sources_path)
                if not config.delete_source(cfg, m.group(1)):
                    raise ApiError(404, "信源不存在")
                return self._save(cfg, None)
            m = re.fullmatch(r"/api/sources/([A-Za-z0-9_\-]+)/reset-circuit", path)
            if m and method == "POST":
                with store.get_connection(db_path) as conn:
                    return {"ok": True, "reset": store.reset_circuit(conn, source_id=m.group(1))}
            m = re.fullmatch(r"/api/sources/([A-Za-z0-9_\-]+)/apply-recommendation", path)
            if m and method == "POST":
                cfg = config.load_sources(sources_path)
                with store.get_connection(db_path) as conn:
                    store.sync_sources(conn, cfg)
                    board = analytics.compute_leaderboard(conn, cfg)
                row = next((r for r in board if r["source_id"] == m.group(1)), None)
                if not row:
                    raise ApiError(404, "信源不存在")
                rec = body.get("recommendation") or row["recommendation"]
                updated = analytics.apply_recommendation(cfg, m.group(1), rec)
                return self._save(cfg, updated)
            m = re.fullmatch(r"/api/backlog/(\d+)", path)
            if m and method == "PATCH":
                idx = int(m.group(1))
                cfg = config.load_sources(sources_path)
                bl = cfg.get("todo_backlog") or []
                if not (0 <= idx < len(bl)):
                    raise ApiError(404, "待办项不存在")
                if "done" in body:
                    bl[idx]["done"] = bool(body["done"])
                if "user_note" in body:
                    bl[idx]["user_note"] = str(body["user_note"])[:500]
                config.save_sources(cfg, sources_path)
                return {"ok": True, "item": bl[idx], "todo_backlog": bl}
            if path == "/api/inbox/ocr" and method == "POST":
                data, ext = _decode_image_b64(str(body.get("image_base64") or ""), str(body.get("filename") or ""))
                img_dir.mkdir(parents=True, exist_ok=True)
                fname = f"inbox_{int(time.time())}_{hashlib.sha1(data).hexdigest()[:8]}{ext}"
                (img_dir / fname).write_bytes(data)
                ocr_res = intel_ocr.ocr_image_bytes(data, suffix=ext)
                return {"ok": True, "text": ocr_res["text"], "engine": ocr_res["engine"], "media_url": f"/media/{fname}"}
            if path == "/api/inbox" and method == "POST":
                return self._ingest_inbox(body)
            if path == "/api/enrich" and method == "POST":
                mode = str(body.get("mode") or "auto")
                if mode not in ("auto", "llm", "rule"):
                    raise ApiError(400, f"非法加工模式: {mode}")
                limit = int(body.get("limit") or 20)
                min_score = float(body.get("min_score") if body.get("min_score") is not None else 40.0)
                include_rule = bool(body.get("include_rule", False))
                if not em.start(mode, limit, min_score, include_rule):
                    raise ApiError(409, "已有加工任务在运行")
                return {"ok": True, "started": True}
            if path == "/api/enrich/status" and method == "GET":
                return {"state": em.snapshot()}
            if path == "/api/triage" and method == "POST":
                since_h = float(body["since_hours"]) if body.get("since_hours") is not None else None
                limit = int(body.get("limit") or 80)
                min_score = float(body.get("min_score") if body.get("min_score") is not None else 0.0)
                pre_hold = bool(body["pretranslate_holdings"]) if "pretranslate_holdings" in body else None
                if not tm.start(trigger="web_manual", since_hours=since_h, limit=limit,
                                min_score=min_score, pretranslate_holdings=pre_hold):
                    raise ApiError(409, "已有后台预译任务在运行")
                return {"ok": True, "started": True}
            if path == "/api/triage/stop" and method == "POST":
                tm.stop()
                return {"ok": True, "stopping": True}
            if path == "/api/triage/status" and method == "GET":
                return {"state": tm.snapshot()}
            if path == "/api/leaderboard" and method == "GET":
                cfg = config.load_sources(sources_path)
                with store.get_connection(db_path) as conn:
                    store.sync_sources(conn, cfg)
                    return {"rows": analytics.compute_leaderboard(conn, cfg)}
            if path == "/api/fetch" and method == "POST":
                platform, sid = body.get("platform"), body.get("source_id")
                if platform in (None, "", "all"):
                    platform = None
                elif platform not in config.VALID_PLATFORMS:
                    raise ApiError(400, "platform 非法")
                if sid:
                    cfg = config.load_sources(sources_path)
                    if not any(s["id"] == sid for s in cfg["sources"]):
                        raise ApiError(404, f"未知信源: {sid}")
                if lm.is_running():
                    raise ApiError(409, "正在等待 Chrome 登录，请先完成并关闭登录窗口")
                auto_login = bool(body.get("auto_login", False))
                if not fm.start(platform, sid or None, auto_login=auto_login):
                    raise ApiError(409, "已有拉取任务在运行")
                return {"ok": True, "started": True}
            if path == "/api/fetch/status" and method == "GET":
                with store.get_connection(db_path) as conn:
                    return {"state": fm.snapshot(), "runs": store.latest_runs(conn, 5)}
            if path == "/api/login" and method == "POST":
                platform = body.get("platform")
                if platform not in ("x", "xueqiu"):
                    raise ApiError(400, "login 仅支持 x 或 xueqiu")
                if not intel_browser.playwright_available():
                    raise ApiError(400, "未安装 playwright，无法验证 Chrome 登录会话")
                if fm.is_running() or lm.is_running():
                    raise ApiError(409, "已有拉取或登录任务在运行")
                timeout_s = max(30, min(900, int(body.get("timeout_s") or 300)))
                auto_refetch = bool(body.get("auto_refetch", True))
                if not lm.start(platform, trigger="web_manual", timeout_s=timeout_s, auto_refetch=auto_refetch):
                    raise ApiError(409, "已有拉取或登录任务在运行")
                return {"ok": True, "started": True, "state": lm.snapshot()}
            if path == "/api/login/status" and method == "GET":
                return {"state": lm.snapshot()}
            if path == "/api/stats" and method == "GET":
                return self._stats()
            if path == "/api/export" and method == "POST":
                import streetwire

                n, out = streetwire.export_brief(float(body.get("hours", 24)),
                                                 [t for t in str(body.get("tiers", "T0,T1,T2,T3")).split(",") if t],
                                                 0, db_path=db_path, sources_path=sources_path, output_dir=output_dir)
                return {"ok": True, "count": n, "path": str(out)}
            raise ApiError(404, "not found")

        def _ingest_inbox(self, body: dict[str, Any]) -> dict[str, Any]:
            import intel_pipeline
            from providers.intel_base import IntelRecord

            text = str(body.get("text") or "").strip()
            title = str(body.get("title") or "").strip()
            if not text and not title:
                raise ApiError(400, "请填写小作文正文或标题")
            tier = str(body.get("tier") or "T3")
            cfg = config.load_sources(sources_path)
            if tier not in cfg["tier_definitions"]:
                raise ApiError(400, f"tier 非法: {tier}")
            idx = config.build_entity_index(cfg, portfolio_cfg)
            tier_w = float((cfg["tier_definitions"].get(tier) or {}).get("weight", 25))
            media = [u for u in (config.sanitize_url(str(x), allow_media=True) for x in (body.get("media_urls") or [])) if u]
            safe_url = config.sanitize_url(str(body.get("url") or ""))
            ext_id = hashlib.sha1(f"{time.time_ns()}:{title}:{text}".encode("utf-8")).hexdigest()[:16]
            rec = IntelRecord(
                platform="manual",
                source_id="manual_wechat_inbox",
                external_id=ext_id,
                author_name=str(body.get("author") or "微信小作文"),
                published_at=store.now_cn_iso(),
                title=title,
                raw_text=text or title,
                url=safe_url,
                media_urls=media,
            )
            src_cfg = next((s for s in cfg["sources"] if s["id"] == "manual_wechat_inbox"),
                           {"id": "manual_wechat_inbox", "platform": "manual", "tier": tier})
            src_cfg = {**src_cfg, "tier": tier}
            with store.get_connection(db_path) as conn:
                store.sync_sources(conn, cfg)
                counts = intel_pipeline.ingest_records(conn, [rec], src_cfg, tier_w, idx, cfg["meta"])
                row = conn.execute("SELECT id FROM intel_items WHERE item_uid=?", (rec.item_uid,)).fetchone()
                item = store.get_item(conn, int(row["id"])) if row else None
            self._attach_price_ctx([item])
            return {"ok": True, "counts": counts, "item": item}

        def _save(self, cfg: dict[str, Any], src: dict[str, Any] | None) -> dict[str, Any]:
            config.save_sources(cfg, sources_path)
            with store.get_connection(db_path) as conn:
                store.sync_sources(conn, cfg)
            return {"ok": True, "source": src}

        def _attach_price_ctx(self, items: list[dict[str, Any] | None]) -> str | None:
            ctx, gen = config.load_price_context()
            for it in items:
                if not it:
                    continue
                for s in it.get("symbols") or []:
                    s["price_ctx"] = ctx.get(s["code"])
            return gen

        def _items(self, qs: dict[str, str]) -> dict[str, Any]:
            split = lambda k: [x for x in (qs.get(k) or "").split(",") if x] or None  # noqa: E731
            with store.get_connection(db_path) as conn:
                rows, total = store.query_items(
                    conn, tiers=split("tiers"), platforms=split("platforms"), bucket=qs.get("bucket", "all"),
                    symbol=qs.get("symbol"), sector=qs.get("sector"),
                    since_hours=float(qs["since_hours"]) if qs.get("since_hours") else None, q=qs.get("q"),
                    only_unread=_truthy(qs.get("only_unread")), only_starred=_truthy(qs.get("only_starred")),
                    collapse_dups=_truthy(qs.get("collapse_dups"), True), sort=qs.get("sort", "time"),
                    event_key=qs.get("event_key") or None, polarity=qs.get("polarity") or None,
                    limit=int(qs.get("limit", 50)), offset=int(qs.get("offset", 0)))
            gen = self._attach_price_ctx(rows)
            return {"items": rows, "total": total, "snapshot_generated_at": gen}

        def _sources(self) -> dict[str, Any]:
            cfg = config.load_sources(sources_path)
            with store.get_connection(db_path) as conn:
                store.sync_sources(conn, cfg)
                states = store.get_source_states(conn)
                st = store.source_stats(conn)
            out = []
            for s in cfg["sources"]:
                r = states.get(s["id"], {})
                out.append({**s, "circuit_state": r.get("circuit_state") or "OK", "last_fetched_at": r.get("last_fetched_at"),
                            "last_error": r.get("last_error"), "consecutive_failures": r.get("consecutive_failures", 0),
                            "stats": st.get(s["id"], {"total": 0, "last7d": 0, "confirmed": 0, "refuted": 0, "noise": 0})})
            return {"sources": out}

        def _stats(self) -> dict[str, Any]:
            cfg = config.load_sources(sources_path)
            with store.get_connection(db_path) as conn:
                store.sync_sources(conn, cfg)
                base = store.stats(conn)
                states = store.get_source_states(conn)
            platforms: dict[str, dict[str, Any]] = {}
            for s in cfg["sources"]:
                if not s.get("enabled", True) or s["platform"] == "manual":
                    continue
                r = states.get(s["id"], {})
                p = platforms.setdefault(s["platform"], {"circuit_state": "OK", "last_fetched_at": None, "last_error": None})
                cs = r.get("circuit_state") or "OK"
                if cs != "OK" and p["circuit_state"] in ("OK", "WARN"):
                    p["circuit_state"], p["last_error"] = cs, r.get("last_error")
                lf = r.get("last_fetched_at")
                if lf and (p["last_fetched_at"] is None or lf > p["last_fetched_at"]):
                    p["last_fetched_at"] = lf
            _ctx, gen = config.load_price_context()
            return {**base, "platforms": platforms, "snapshot_generated_at": gen}

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    return srv
