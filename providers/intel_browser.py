"""Chrome 持久化会话（Playwright, channel="chrome"）与人工登录流程。

合规边界：不使用 stealth 插件、不修改 navigator.webdriver、不伪造 UA、不自动填写账号密码、
不处理验证码；登录由用户在有头窗口中人工完成。
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable


def playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


class BrowserSession:
    """整个会话必须在创建它的同一线程内使用。"""

    def __init__(self, profile_dir: str | Path, channel: str = "chrome", headless: bool = False,
                 minimized: bool = False):
        self.profile_dir = Path(profile_dir)
        self.channel = channel
        self.headless = headless
        self.minimized = minimized
        self._pw = None
        self.context = None

    def __enter__(self) -> "BrowserSession":
        from playwright.sync_api import sync_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        try:
            args = ["--start-minimized"] if (not self.headless and self.minimized) else []
            self.context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir), channel=self.channel, headless=self.headless,
                viewport={"width": 1280, "height": 900}, locale="zh-CN", args=args)
        except Exception as exc:
            self.close()
            msg = str(exc).lower()
            if any(k in msg for k in ("user data directory", "already in use", "singleton", "profile")):
                raise RuntimeError("隔离 Chrome Profile 正被占用（是否有 login/fetch 进程未退出？）") from exc
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def new_page(self):
        return self.context.new_page()

    def cookies(self, url: str) -> list[dict[str, Any]]:
        return self.context.cookies(url)

    def close(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self.context = None
        self._pw = None


_LOGIN_URLS = {"x": "https://x.com/login", "xueqiu": "https://xueqiu.com/"}


def find_chrome_executable() -> str | None:
    for cmd in ("chrome", "google-chrome"):
        hit = shutil.which(cmd)
        if hit:
            return hit
    candidates = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _logged_in(platform: str, ctx: Any) -> bool:
    if platform == "x":
        return any(c.get("name") == "auth_token" and c.get("value") for c in ctx.cookies("https://x.com"))
    return any(c.get("name") == "xq_is_login" and c.get("value") == "1" for c in ctx.cookies("https://xueqiu.com"))


def _verify_persisted_login(platform: str, profile_dir: Path, channel: str = "chrome") -> bool:
    with BrowserSession(profile_dir, channel=channel, headless=True) as sess:
        return _logged_in(platform, sess.context)


def _profile_is_locked(profile_dir: Path) -> bool:
    """检测 Chrome user-data-dir 隔离目录是否仍被活跃进程持有文件锁。"""
    lockfile = profile_dir / "lockfile"
    if lockfile.exists():
        try:
            with open(lockfile, "r+b"):
                pass
        except PermissionError:
            return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
    singleton = profile_dir / "SingletonLock"
    return singleton.is_symlink() or singleton.exists()


def _wait_lock_release(profile_dir: Path, deadline: float, poll_s: float = 1.0) -> bool:
    """在 deadline 前轮询等待隔离目录锁释放，释放返回 True，超时返回 False。"""
    while time.time() < deadline:
        if not _profile_is_locked(profile_dir):
            return True
        time.sleep(min(poll_s, max(0.05, deadline - time.time())))
    return not _profile_is_locked(profile_dir)


def _run_login_native(platform: str, profile_dir: Path, chrome_exe: str, timeout_s: int = 300,
                      on_success: Callable[[], None] | None = None, channel: str = "chrome",
                      interactive: bool = True) -> int:
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        chrome_exe,
        f"--user-data-dir={profile_dir.resolve()}",
        "--no-first-run",
        "--no-default-browser-check",
        _LOGIN_URLS[platform],
    ]
    t0 = time.time()
    proc = subprocess.Popen(cmd)
    print(f"已使用本机原生 Chrome 打开隔离窗口（与个人浏览器隔离）：{_LOGIN_URLS[platform]}")
    print(f"请在窗口中用【专用小号】手动登录 {platform}，确认看到首页时间线后【直接关闭该 Chrome 窗口】（最长 {timeout_s}s）。")
    deadline = t0 + timeout_s
    handed_off = False
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            if time.time() - t0 < 2.0:
                handed_off = True
            break
        time.sleep(1.5)
    else:
        print("等待登录窗口关闭超时。")
        return 2

    if handed_off:
        if interactive:
            print("检测到该隔离目录已有 Chrome 窗口在运行，请在完成登录并完全关闭所有该隔离窗口后按回车继续校验...")
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                return 1
        else:
            if not _wait_lock_release(profile_dir, deadline):
                print("等待已有隔离 Chrome 窗口关闭超时。")
                return 2

    if not interactive:
        _wait_lock_release(profile_dir, min(deadline, time.time() + 10.0), poll_s=0.5)
    time.sleep(1.0)
    try:
        ok = _verify_persisted_login(platform, profile_dir, channel=channel)
    except RuntimeError:
        if interactive:
            print("隔离 Chrome 仍在后台收尾，请确认窗口已完全关闭后按回车重试校验...")
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                return 1
        else:
            if not _wait_lock_release(profile_dir, min(deadline, time.time() + 10.0), poll_s=0.5):
                return 2
            time.sleep(2.0)
        try:
            ok = _verify_persisted_login(platform, profile_dir, channel=channel)
        except RuntimeError:
            return 1

    if ok:
        print("✅ 检测到登录 cookie，会话已持久化。")
        if on_success:
            on_success()
        return 0
    print("窗口已关闭，未检测到登录 cookie，会话已保存。")
    return 1


def run_login(platform: str, profile_dir: str | Path, timeout_s: int = 300,
              on_success: Callable[[], None] | None = None, channel: str = "chrome",
              mode: str = "native", interactive: bool = True) -> int:
    """打开隔离 Chrome 人工登录并持久化会话。返回 0 成功 / 1 窗口关闭未登录 / 2 超时。"""
    if platform not in _LOGIN_URLS:
        raise ValueError(f"login 仅支持 {sorted(_LOGIN_URLS)}")
    pdir = Path(profile_dir)
    if mode == "native" and channel == "chrome":
        chrome_exe = find_chrome_executable()
        if chrome_exe:
            return _run_login_native(platform, pdir, chrome_exe, timeout_s=timeout_s,
                                     on_success=on_success, channel=channel, interactive=interactive)

    with BrowserSession(pdir, channel=channel, headless=False) as sess:
        page = sess.context.pages[0] if sess.context.pages else sess.new_page()
        page.goto(_LOGIN_URLS[platform], wait_until="domcontentloaded")
        print(f"请在弹出的 Chrome 窗口中用【专用小号】手动登录 {platform}（最长 {timeout_s}s）。脚本不会接触账号密码。")
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                if _logged_in(platform, sess.context):
                    print("✅ 检测到登录 cookie，会话已持久化。")
                    if on_success:
                        on_success()
                    time.sleep(2)
                    return 0
                if not sess.context.pages:
                    print("窗口已关闭，未检测到登录 cookie，会话已保存。")
                    return 1
            except Exception:
                print("窗口已关闭，未检测到登录 cookie，会话已保存。")
                return 1
            time.sleep(2)
        print("等待登录超时。")
        return 2
