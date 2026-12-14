"""Standalone Desktop Launcher & Windows Packaging Entrypoint for BidGuard."""

from __future__ import annotations

import argparse
import io
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn


def _configure_frozen_streams() -> None:
    """Ensure stdout/stderr are valid writable streams in PyInstaller --noconsole mode."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    from backend.config import DATA_DIR, ensure_data_dirs

    log_stream: Any
    try:
        ensure_data_dirs()
        log_stream = (DATA_DIR / "bidguard.log").open("a", encoding="utf-8", buffering=1)
    except OSError:
        log_stream = io.StringIO()

    if sys.stdout is None:
        sys.stdout = log_stream
    if sys.stderr is None:
        sys.stderr = log_stream


def _configure_ssl_certs() -> None:
    """Ensure HTTPS requests have a valid bundled CA certificate file in frozen builds."""
    try:
        import certifi

        ca_path = Path(certifi.where())
        if not ca_path.is_file():
            return
        for env_key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            cur = (os.environ.get(env_key) or "").strip()
            if not cur or not Path(cur).is_file():
                os.environ[env_key] = str(ca_path)
    except Exception:
        pass


def find_available_port(host: str = "127.0.0.1", preferred: int = 8000) -> int:
    """Return an available TCP port, checking preferred then 8001..8050, or ephemeral 0."""
    candidates = [preferred, *range(8001, 8051)]
    for port in candidates:
        if port <= 0:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def is_bidguard_running(host: str, port: int) -> bool:
    """Return True if an active BidGuard server already answers /api/health on host:port."""
    try:
        resp = httpx.get(f"http://{host}:{port}/api/health", timeout=0.5)
        return resp.status_code == 200 and resp.json().get("app") == "bidguard"
    except Exception:
        return False


def _runtime_state_path() -> Path:
    from backend.config import DATA_DIR

    return DATA_DIR / "runtime.json"


def _find_running_instance_url(host: str, preferred_port: int) -> str | None:
    if is_bidguard_running(host, preferred_port):
        return f"http://{host}:{preferred_port}"
    try:
        state_path = _runtime_state_path()
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            prev_host = str(data.get("host") or host)
            prev_port = int(data.get("port") or 0)
            if prev_port > 0 and is_bidguard_running(prev_host, prev_port):
                return f"http://{prev_host}:{prev_port}"
    except Exception:
        pass
    return None


def _write_runtime_state(host: str, port: int, url: str) -> None:
    try:
        from backend.config import ensure_data_dirs

        ensure_data_dirs()
        _runtime_state_path().write_text(
            json.dumps({"pid": os.getpid(), "host": host, "port": port, "url": url}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _clear_runtime_state() -> None:
    try:
        state_path = _runtime_state_path()
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid():
                state_path.unlink(missing_ok=True)
    except Exception:
        pass


def _find_msedge_executable() -> str | None:
    if sys.platform == "darwin":
        mac_edge = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
        if os.path.isfile(mac_edge):
            return mac_edge
    candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("msedge")


def _find_chrome_executable() -> str | None:
    if sys.platform == "darwin":
        mac_chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.isfile(mac_chrome):
            return mac_chrome
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("chrome")


def _prepare_app_profile_dir(data_dir: Path) -> Path:
    """Create a dedicated Chromium app profile dir with background-mode & startup-boost disabled."""
    profile_dir = data_dir / "app_profile"
    default_dir = profile_dir / "Default"
    try:
        default_dir.mkdir(parents=True, exist_ok=True)
        prefs_path = default_dir / "Preferences"
        prefs: dict[str, Any] = {}
        if prefs_path.is_file():
            try:
                loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prefs = loaded
            except Exception:
                prefs = {}

        bg_mode = prefs.get("background_mode")
        if not isinstance(bg_mode, dict):
            bg_mode = {}
        bg_mode["enabled"] = False
        prefs["background_mode"] = bg_mode

        browser_cfg = prefs.get("browser")
        if not isinstance(browser_cfg, dict):
            browser_cfg = {}
        browser_cfg["background_mode_enabled"] = False
        prefs["browser"] = browser_cfg

        startup_boost = prefs.get("startup_boost")
        if not isinstance(startup_boost, dict):
            startup_boost = {}
        startup_boost["enabled"] = False
        prefs["startup_boost"] = startup_boost

        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return profile_dir


def _focus_existing_workbench_window(title_hint: str = "标书智检") -> bool:
    """Bring an already-open BidGuard desktop window to the foreground on Windows."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        matched_hwnd: list[int] = []

        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if title_hint in buf.value:
                matched_hwnd.append(hwnd)
                return False
            return True

        user32.EnumWindows(enum_proc_type(_callback), 0)
        if not matched_hwnd:
            return False
        hwnd = matched_hwnd[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def open_workbench_window(
    url: str,
    app_mode: bool = True,
    profile_dir: Path | None = None,
) -> subprocess.Popen[Any] | None:
    """Open BidGuard in a single chromeless Edge/Chrome --app window when available, else default browser."""
    if app_mode and sys.platform in ("win32", "darwin"):
        for browser_exe in (_find_msedge_executable(), _find_chrome_executable()):
            if browser_exe:
                cmd = [
                    browser_exe,
                    f"--app={url}",
                    "--window-size=1360,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-mode",
                    "--disable-features=msEdgeStartupBoost",
                ]
                if profile_dir is not None:
                    cmd.append(f"--user-data-dir={profile_dir}")
                try:
                    return subprocess.Popen(cmd)
                except OSError:
                    continue
    webbrowser.open(url)
    return None


def _start_uvicorn_thread(host: str, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    from backend.main import app

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="bidguard-uvicorn", daemon=True)
    thread.start()
    return server, thread


def _wait_for_health(host: str, port: int, thread: threading.Thread, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    url = f"http://{host}:{port}/api/health"
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(url, timeout=0.5)
            if resp.status_code == 200 and resp.json().get("app") == "bidguard":
                return
        except Exception:
            pass
        if not thread.is_alive():
            raise RuntimeError("Uvicorn server thread exited unexpectedly before becoming healthy")
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for BidGuard server health check on {url}")


def _verify_bundled_libraries() -> None:
    import certifi
    import docx
    import lxml.etree as etree
    import openpyxl
    import pymupdf
    from PIL import Image

    ca_bundle = Path(certifi.where())
    assert ca_bundle.is_file(), f"Missing certifi CA bundle at {ca_bundle}"

    doc = docx.Document()
    doc.add_paragraph("ok")
    wb = openpyxl.Workbook()
    _ = wb.active
    pdf_doc = pymupdf.open()
    pdf_doc.close()

    # Verify both JPEG and WebP encoders/decoders (required for preview & static HTML report export)
    img = Image.new("RGB", (16, 16), (10, 132, 255))
    jpg_buf = io.BytesIO()
    img.save(jpg_buf, format="JPEG", quality=80)
    assert jpg_buf.tell() > 100
    webp_buf = io.BytesIO()
    img.save(webp_buf, format="WEBP", quality=75)
    assert webp_buf.tell() > 40
    webp_buf.seek(0)
    with Image.open(webp_buf) as decoded:
        assert decoded.format == "WEBP"

    root = etree.Element("ok")
    assert root.tag == "ok"


def _write_selftest_result(out_path: str, payload: dict[str, Any]) -> None:
    if not out_path:
        return
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_self_test(out_path: str) -> int:
    from backend.main import APP_VERSION, signal_lifecycle_shutdown

    port = find_available_port("127.0.0.1", preferred=18765)
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:
        server, thread = _start_uvicorn_thread("127.0.0.1", port)
        _wait_for_health("127.0.0.1", port, thread, timeout_s=15.0)

        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            r_health = client.get("/api/health")
            if r_health.status_code != 200 or r_health.json().get("configured") is not False:
                raise RuntimeError(f"Fresh install must start unconfigured: {r_health.text}")

            r_root = client.get("/")
            if r_root.status_code != 200 or "标书智检" not in r_root.text:
                raise RuntimeError(f"Unexpected SPA root response: status={r_root.status_code}")

            r_closing = client.post("/api/lifecycle/closing")
            if r_closing.status_code != 200 or r_closing.json().get("ok") is not True:
                raise RuntimeError(f"Unexpected /api/lifecycle/closing response: {r_closing.status_code}")

            r_settings = client.get("/api/settings")
            if r_settings.status_code != 200:
                raise RuntimeError(f"Unexpected /api/settings status={r_settings.status_code}")
            settings_data = r_settings.json()
            setup_status = settings_data.get("setup_status") or {}
            if setup_status.get("is_configured") is not False:
                raise RuntimeError(f"Fresh settings must require initial setup: {setup_status}")

            # Verify incomplete setup submission is rejected (400)
            r_reject = client.post("/api/settings/complete", json=settings_data["settings"])
            if r_reject.status_code != 400:
                raise RuntimeError(f"Incomplete setup should return 400, got {r_reject.status_code}")

            # Verify valid API + model selection completes setup cleanly
            complete_cfg = json.loads(json.dumps(settings_data["settings"]))
            complete_cfg["providers"][0]["api_key"] = "sk-selftest-valid"
            first_pid = complete_cfg["providers"][0]["id"]
            for _rkey, route in complete_cfg["routes"].items():
                route["provider_id"] = first_pid
                if not route.get("model"):
                    route["model"] = "qwen-plus"
            r_ok = client.post("/api/settings/complete", json=complete_cfg)
            if r_ok.status_code != 200 or not r_ok.json().get("setup_status", {}).get("is_configured"):
                raise RuntimeError(f"Valid setup completion failed: {r_ok.status_code} {r_ok.text}")

            r_health_after = client.get("/api/health")
            if r_health_after.json().get("configured") is not True:
                raise RuntimeError("Health check did not reflect completed setup")

        _verify_bundled_libraries()

        payload = {
            "ok": True,
            "version": APP_VERSION,
            "port": port,
            "setup_gate_verified": True,
            "single_window_mode": True,
        }
        _write_selftest_result(out_path, payload)
        print("SELF_TEST_OK")
        return 0
    except Exception as exc:
        _write_selftest_result(out_path, {"ok": False, "error": str(exc)})
        print(f"SELF_TEST_FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        signal_lifecycle_shutdown()
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)


def _wait_for_app_exit(
    server: Any,
    thread: threading.Thread,
    browser_proc: Any,
    get_lifecycle_snapshot: Callable[[], dict[str, Any]],
    *,
    poll_interval_s: float = 0.25,
    proc_exit_grace_s: float = 1.5,
    closing_grace_s: float = 4.0,
    unexpected_disconnect_grace_s: float = 12.0,
    startup_proc_timeout_s: float = 15.0,
    startup_fallback_timeout_s: float = 60.0,
) -> None:
    """Keep the embedded local server alive only while the single desktop app window is open.

    Combines isolated browser process monitoring with the frontend SSE presence channel:
    - Page reloads (F5/Ctrl+R) reconnect well within the grace window without stopping the server.
    - Minimizing the window keeps the SSE stream open indefinitely; sleep/wake gets a generous reconnect window.
    - Closing the window drops active_clients to 0 and exits cleanly with zero background window.
    """
    launch_started = time.monotonic()
    while not getattr(server, "should_exit", False) and thread.is_alive():
        snap = get_lifecycle_snapshot()
        has_connected = bool(snap.get("has_ever_connected"))
        active_clients = int(snap.get("active_clients") or 0)
        last_disconnect = snap.get("last_disconnect_at")
        last_closing = snap.get("last_closing_beacon_at")
        proc_exited = browser_proc is not None and browser_proc.poll() is not None
        now = time.monotonic()

        if has_connected:
            if active_clients <= 0:
                since_disconnect = (now - float(last_disconnect)) if last_disconnect is not None else 0.0
                had_closing_beacon = (
                    last_closing is not None
                    and last_disconnect is not None
                    and float(last_closing) >= float(last_disconnect) - 3.0
                )
                if proc_exited and since_disconnect >= proc_exit_grace_s:
                    break
                effective_grace = closing_grace_s if had_closing_beacon else unexpected_disconnect_grace_s
                if since_disconnect >= effective_grace:
                    if browser_proc is not None and browser_proc.poll() is None:
                        try:
                            browser_proc.terminate()
                        except OSError:
                            pass
                    break
        else:
            if proc_exited and (now - launch_started) >= startup_proc_timeout_s:
                break
            if browser_proc is None and (now - launch_started) >= startup_fallback_timeout_s:
                break

        time.sleep(poll_interval_s)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BidGuard 标书智检 独立桌面启动器")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="首选监听端口（默认 8000）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开窗口")
    parser.add_argument("--headless", action="store_true", help="纯后台服务模式（不随窗口关闭退出）")
    parser.add_argument("--self-test", action="store_true", help="执行打包自检后自动退出")
    parser.add_argument("--self-test-out", default="", help="自检 JSON 结果输出路径")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    os.environ.setdefault("PYTHONUTF8", "1")
    _configure_frozen_streams()
    _configure_ssl_certs()

    args = _parse_args(argv)
    if args.self_test:
        return _run_self_test(args.self_test_out)

    from backend.config import DATA_DIR, ensure_data_dirs
    from backend.main import get_client_lifecycle_snapshot, signal_lifecycle_shutdown

    ensure_data_dirs()
    profile_dir = _prepare_app_profile_dir(DATA_DIR)

    host = args.host
    existing_url = _find_running_instance_url(host, args.port)
    if existing_url:
        if not args.no_browser:
            if not _focus_existing_workbench_window("标书智检"):
                open_workbench_window(existing_url, app_mode=True, profile_dir=profile_dir)
        return 0

    port = find_available_port(host, preferred=args.port)
    url = f"http://{host}:{port}"
    server, thread = _start_uvicorn_thread(host, port)
    browser_proc: subprocess.Popen[Any] | None = None
    try:
        _wait_for_health(host, port, thread, timeout_s=20.0)
        _write_runtime_state(host, port, url)

        if not args.no_browser:
            browser_proc = open_workbench_window(url, app_mode=True, profile_dir=profile_dir)

        if args.headless or args.no_browser:
            while not server.should_exit and thread.is_alive():
                time.sleep(0.3)
        else:
            _wait_for_app_exit(
                server=server,
                thread=thread,
                browser_proc=browser_proc,
                get_lifecycle_snapshot=get_client_lifecycle_snapshot,
            )
    except KeyboardInterrupt:
        pass
    finally:
        signal_lifecycle_shutdown()
        _clear_runtime_state()
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=5.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
