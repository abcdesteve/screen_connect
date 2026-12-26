"""Moonlight Host Manager (Sunshine / Apollo integration on Windows).

Manages a local Sunshine or Apollo host (either system-installed or portable
under `tools/sunshine/`), synchronizes encoder / bitrate / FPS / target monitor
(`output_name`) configuration, handles PIN pairing via Sunshine's HTTPS API,
and provides connection details to the Android `moonlight-common-c` client.
"""
from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import httpx

from config import Settings

log = logging.getLogger("screenconnect.streaming.moonlight")

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
PORTABLE_DIR = TOOLS_DIR / "sunshine"

_INSTALL_CANDIDATES = (
    PORTABLE_DIR / "sunshine.exe",
    TOOLS_DIR / "apollo" / "sunshine.exe",
    Path(r"C:\Program Files\Apollo\sunshine.exe"),
    Path(r"C:\Program Files\Sunshine\sunshine.exe"),
    Path(r"C:\Program Files (x86)\Sunshine\sunshine.exe"),
)


class MoonlightHostManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._managed_by_us = False
        self._current_output_name: str = ""

    # ---- detection & installation -------------------------------------------
    def find_host_binary(self) -> Path | None:
        if self._settings.moonlight_host_path:
            p = Path(self._settings.moonlight_host_path)
            if p.exists():
                return p
        for cand in _INSTALL_CANDIDATES:
            if cand.exists():
                return cand
        for exe in ("sunshine", "apollo"):
            found = shutil.which(exe)
            if found:
                return Path(found)
        return None

    def is_host_listening(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self._settings.moonlight_http_port), timeout=0.4):
                return True
        except OSError:
            return False

    def detect_status(self) -> dict:
        exe = self.find_host_binary()
        return {
            "installed": exe is not None,
            "path": str(exe) if exe else "",
            "running": self.is_host_listening(),
            "http_port": self._settings.moonlight_http_port,
            "https_port": self._settings.moonlight_https_port,
            "web_port": self._settings.moonlight_web_port,
        }

    def download_portable_sunshine(self, on_progress=None) -> Path:
        """Download and unpack Sunshine portable into `tools/sunshine/`."""
        PORTABLE_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = TOOLS_DIR / "sunshine-portable.zip"
        urls = [
            "https://github.com/SunshineStream/Sunshine/releases/latest/download/sunshine-windows-portable.zip",
            "https://github.com/LizardByte/Sunshine/releases/latest/download/sunshine-windows-portable.zip",
        ]
        last_err: Exception | None = None
        for url in urls:
            try:
                if on_progress:
                    on_progress(f"正在下载 Sunshine 便携版…")
                req = urllib.request.Request(url, headers={"User-Agent": "ScreenConnect"})
                with urllib.request.urlopen(req, timeout=60) as resp, open(zip_path, "wb") as out:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if on_progress and total:
                            on_progress(f"下载 Sunshine: {done * 100 // total}%")
                break
            except Exception as exc:
                last_err = exc
        else:
            raise RuntimeError(f"下载 Sunshine 失败: {last_err}")

        if on_progress:
            on_progress("正在解压 Sunshine…")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(PORTABLE_DIR)
        finally:
            zip_path.unlink(missing_ok=True)

        # Locate sunshine.exe inside unpacked folder (may be nested one level)
        for p in PORTABLE_DIR.rglob("sunshine.exe"):
            self._settings.moonlight_host_path = str(p)
            self._settings.save()
            log.info("Portable Sunshine ready at %s", p)
            return p
        raise RuntimeError("解压完成但未找到 sunshine.exe")

    # ---- lifecycle & configuration ------------------------------------------
    def ensure_running(self, output_name: str = "", w: int = 1920, h: int = 1080) -> dict:
        """Ensure Sunshine/Apollo is running and configured for `output_name`.

        Returns connection parameters for Android `moonlight-common-c` client.
        """
        with self._lock:
            exe = self.find_host_binary()
            if exe is None and not self.is_host_listening():
                raise RuntimeError(
                    "未检测到 Sunshine / Apollo 服务端。请在「设置 → Moonlight」点击一键下载便携版，"
                    "或切换到「RDP」协议（内置免安装）。"
                )

            conf_dir = (exe.parent / "config") if exe else PORTABLE_DIR / "config"
            conf_file = conf_dir / "sunshine.conf"
            if exe is not None and not self.is_host_listening():
                self._write_conf(conf_file, output_name)
                self._spawn_sunshine(exe, conf_file)
                self._wait_ready(timeout=6.0)
            elif output_name and output_name != self._current_output_name:
                # Try live config update via Sunshine Web API
                self._api_update_config(output_name)

            self._current_output_name = output_name
            return self.stream_info(w, h)

    def submit_pin(self, pin: str, client_name: str = "ScreenConnect-Android") -> bool:
        """Complete Moonlight PIN pairing via Sunshine Web API (`/api/pin`)."""
        url = f"https://127.0.0.1:{self._settings.moonlight_web_port}/api/pin"
        try:
            with httpx.Client(verify=False, timeout=5.0) as client:
                r = client.post(
                    url,
                    json={"pin": pin, "name": client_name},
                    auth=(self._settings.moonlight_username, self._settings.moonlight_password),
                )
                ok = r.status_code == 200 and r.json().get("status") in (True, "true")
                log.info("Sunshine PIN pairing (%s) -> %s", pin, ok)
                return ok
        except Exception as exc:
            log.warning("Sunshine PIN pairing API failed: %s", exc)
            return False

    def stream_info(self, w: int, h: int) -> dict:
        return {
            "protocol": "moonlight",
            "httpPort": self._settings.moonlight_http_port,
            "httpsPort": self._settings.moonlight_https_port,
            "webPort": self._settings.moonlight_web_port,
            "appName": self._settings.moonlight_app_name or "Desktop",
            "w": w,
            "h": h,
            "fps": self._settings.fps,
            "bitrateKbps": self._settings.bitrate_kbps,
            "codec": self._settings.codec,
            "outputName": self._current_output_name,
        }

    def stop(self) -> None:
        with self._lock:
            if self._managed_by_us and self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
                self._managed_by_us = False
                log.info("Managed Sunshine process stopped")

    # ---- internals ----------------------------------------------------------
    def _write_conf(self, conf_file: Path, output_name: str) -> None:
        conf_file.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, str] = {}
        if conf_file.exists():
            for line in conf_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    existing[k.strip()] = v.strip()

        existing["sunshine_name"] = "ScreenConnect-PC"
        existing["port"] = str(self._settings.moonlight_http_port)
        existing["min_threads"] = "2"
        existing["hevc_mode"] = "2" if self._settings.codec == "hevc" else "1"
        existing["av1_mode"] = "2" if self._settings.codec == "av1" else "0"
        existing["capture"] = "ddx"
        if output_name:
            existing["output_name"] = output_name

        lines = [f"{k} = {v}" for k, v in sorted(existing.items())]
        conf_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _spawn_sunshine(self, exe: Path, conf_file: Path) -> None:
        """Seed default WebUI credentials and launch Sunshine in the background."""
        log.info("Launching Sunshine host: %s %s", exe, conf_file)
        try:
            subprocess.run(
                [str(exe), "--creds", self._settings.moonlight_username,
                 self._settings.moonlight_password],
                cwd=str(exe.parent),
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("Sunshine --creds bootstrap skipped: %s", exc)
        self._proc = subprocess.Popen(
            [str(exe), str(conf_file)],
            cwd=str(exe.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._managed_by_us = True
        threading.Thread(
            target=self._drain_logs, args=(self._proc,),
            daemon=True, name="sunshine-log",
        ).start()

    @staticmethod
    def _drain_logs(proc: subprocess.Popen) -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            s = line.strip()
            if s:
                log.debug("[sunshine] %s", s)

    def _wait_ready(self, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_host_listening():
                return
            time.sleep(0.2)
        log.warning("Sunshine HTTP port %d not listening after %.1fs",
                    self._settings.moonlight_http_port, timeout)

    def _api_update_config(self, output_name: str) -> None:
        url = f"https://127.0.0.1:{self._settings.moonlight_web_port}/api/config"
        try:
            with httpx.Client(verify=False, timeout=3.0) as client:
                client.post(
                    url,
                    json={"output_name": output_name},
                    auth=(self._settings.moonlight_username, self._settings.moonlight_password),
                )
        except Exception as exc:
            log.debug("Sunshine API config update skipped: %s", exc)
