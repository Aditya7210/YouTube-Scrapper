"""Optional GitHub Releases auto-updater for standalone builds."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from run_state import DEFAULT_STATE_DIR
from version import (
    APP_NAME,
    APP_VERSION,
    CHECKSUM_ASSET_NAME,
    EXE_ASSET_NAME,
    GITHUB_OWNER,
    GITHUB_REPO,
)

try:
    import httpx
except ImportError:  # pragma: no cover - optional if running minimal CLI
    httpx = None  # type: ignore[assignment]


USER_AGENT = f"{APP_NAME}/{APP_VERSION}"
DEFAULT_REQUEST_TIMEOUT_SEC = 8.0


class UpdateError(Exception):
    """Raised when downloading or applying an application update fails."""


@dataclass
class UpdateCheckResult:
    """Result of checking GitHub Releases for a newer version."""

    status: str  # "update_available", "up_to_date", "skipped", "error"
    current_version: str
    latest_version: str = ""
    release_name: str = ""
    release_notes: str = ""
    release_url: str = ""
    download_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    checksum_url: str = ""
    error_message: str = ""

    @property
    def has_update(self) -> bool:
        return self.status == "update_available"


def normalize_version_string(version_str: str) -> str:
    """Strip whitespace and leading 'v'/'V' prefixes from a version string."""
    cleaned = (version_str or "").strip()
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:].strip()
    return cleaned


def parse_version(version_str: str) -> Tuple[Tuple[int, ...], int, str]:
    """Parse a version tag into a comparable tuple: (numeric_parts, is_final, prerelease).

    Stable releases get is_final=1 so ``2.2.0`` sorts above ``2.2.0-beta.1``.
    """
    cleaned = normalize_version_string(version_str)
    if not cleaned:
        return ((0,), 0, "")

    core_part, _, pre_part = cleaned.partition("-")
    core_part = core_part.split("+", 1)[0]
    nums = []
    for segment in core_part.split("."):
        match = re.match(r"^(\d+)", segment.strip())
        if match:
            nums.append(int(match.group(1)))
    if not nums:
        nums = [0]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    is_final = 0 if pre_part else 1
    return (tuple(nums), is_final, pre_part.lower())


def is_newer_version(latest_version: str, current_version: str) -> bool:
    """Return True if *latest_version* is strictly newer than *current_version*."""
    latest_nums, latest_final, latest_pre = parse_version(latest_version)
    curr_nums, curr_final, curr_pre = parse_version(current_version)

    max_len = max(len(latest_nums), len(curr_nums))
    padded_latest = latest_nums + (0,) * (max_len - len(latest_nums))
    padded_curr = curr_nums + (0,) * (max_len - len(curr_nums))
    if padded_latest != padded_curr:
        return padded_latest > padded_curr
    if latest_final != curr_final:
        return latest_final > curr_final
    return latest_pre > curr_pre


class UpdaterPrefsStore:
    """Persists optional update preferences (such as a skipped version) safely."""

    def __init__(self, state_dir: Optional[Path] = None) -> None:
        self.state_dir = state_dir or DEFAULT_STATE_DIR
        self.prefs_path = self.state_dir / "updater_prefs.json"

    def _read_data(self) -> Dict[str, Any]:
        try:
            if self.prefs_path.exists():
                raw = json.loads(self.prefs_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _write_data(self, payload: Dict[str, Any]) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.prefs_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_path.replace(self.prefs_path)
        except OSError:
            pass

    def get_skipped_version(self) -> str:
        return normalize_version_string(str(self._read_data().get("skipped_version", "")))

    def set_skipped_version(self, version: str) -> None:
        data = self._read_data()
        data["skipped_version"] = normalize_version_string(version)
        self._write_data(data)

    def clear_skipped_version(self) -> None:
        data = self._read_data()
        if "skipped_version" in data:
            data.pop("skipped_version", None)
            self._write_data(data)


def _default_http_get_bytes(url: str, timeout: float = DEFAULT_REQUEST_TIMEOUT_SEC) -> Tuple[int, bytes]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    if httpx is not None:
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
                resp = client.get(url)
                return resp.status_code, resp.content
        except Exception as exc:
            raise UpdateError(f"Network error contacting GitHub: {exc}") from exc

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()
    except Exception as exc:
        raise UpdateError(f"Network error contacting GitHub: {exc}") from exc


def _select_release_assets(assets: Any, exe_asset_name: str, checksum_asset_name: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not isinstance(assets, list):
        return None, None
    exe_asset: Optional[Dict[str, Any]] = None
    fallback_exe: Optional[Dict[str, Any]] = None
    checksum_asset: Optional[Dict[str, Any]] = None

    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        lower = name.lower()
        if name == exe_asset_name:
            exe_asset = item
        elif lower.endswith(".exe") and fallback_exe is None:
            fallback_exe = item
        elif name == checksum_asset_name or (lower.endswith(".sha256") and checksum_asset is None):
            checksum_asset = item

    return (exe_asset or fallback_exe), checksum_asset


def check_for_github_update(
    current_version: str = APP_VERSION,
    owner: str = GITHUB_OWNER,
    repo: str = GITHUB_REPO,
    exe_asset_name: str = EXE_ASSET_NAME,
    checksum_asset_name: str = CHECKSUM_ASSET_NAME,
    ignore_skipped: bool = False,
    prefs_store: Optional[UpdaterPrefsStore] = None,
    http_get_bytes: Optional[Callable[[str, float], Tuple[int, bytes]]] = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_SEC,
) -> UpdateCheckResult:
    """Query GitHub Releases for a newer release without raising on network errors."""
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    repo_releases_url = f"https://github.com/{owner}/{repo}/releases"
    fetcher = http_get_bytes or _default_http_get_bytes

    try:
        status_code, raw_bytes = fetcher(api_url, timeout)
    except UpdateError as exc:
        return UpdateCheckResult(
            status="error",
            current_version=normalize_version_string(current_version),
            release_url=repo_releases_url,
            error_message=str(exc),
        )
    except Exception as exc:
        return UpdateCheckResult(
            status="error",
            current_version=normalize_version_string(current_version),
            release_url=repo_releases_url,
            error_message=str(exc),
        )

    if status_code == 404:
        return UpdateCheckResult(
            status="up_to_date",
            current_version=normalize_version_string(current_version),
            latest_version=normalize_version_string(current_version),
            release_notes="No GitHub Releases published yet.",
            release_url=repo_releases_url,
        )

    if status_code >= 400:
        return UpdateCheckResult(
            status="error",
            current_version=normalize_version_string(current_version),
            release_url=repo_releases_url,
            error_message=f"GitHub API returned HTTP {status_code}.",
        )

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return UpdateCheckResult(
            status="error",
            current_version=normalize_version_string(current_version),
            release_url=repo_releases_url,
            error_message=f"Invalid GitHub release metadata: {exc}",
        )

    tag_name = normalize_version_string(str(payload.get("tag_name") or payload.get("name") or ""))
    if not tag_name:
        return UpdateCheckResult(
            status="up_to_date",
            current_version=normalize_version_string(current_version),
            release_url=str(payload.get("html_url") or repo_releases_url),
        )

    release_url = str(payload.get("html_url") or repo_releases_url)
    release_name = str(payload.get("name") or f"v{tag_name}")
    release_notes = str(payload.get("body") or "").strip()

    if not is_newer_version(tag_name, current_version):
        return UpdateCheckResult(
            status="up_to_date",
            current_version=normalize_version_string(current_version),
            latest_version=tag_name,
            release_name=release_name,
            release_notes=release_notes,
            release_url=release_url,
        )

    store = prefs_store or UpdaterPrefsStore()
    if not ignore_skipped and store.get_skipped_version() == tag_name:
        return UpdateCheckResult(
            status="skipped",
            current_version=normalize_version_string(current_version),
            latest_version=tag_name,
            release_name=release_name,
            release_notes=release_notes,
            release_url=release_url,
        )

    exe_asset, checksum_asset = _select_release_assets(
        payload.get("assets"),
        exe_asset_name=exe_asset_name,
        checksum_asset_name=checksum_asset_name,
    )
    if not exe_asset or not exe_asset.get("browser_download_url"):
        return UpdateCheckResult(
            status="error",
            current_version=normalize_version_string(current_version),
            latest_version=tag_name,
            release_name=release_name,
            release_notes=release_notes,
            release_url=release_url,
            error_message=f"Release v{tag_name} does not attach {exe_asset_name} yet.",
        )

    return UpdateCheckResult(
        status="update_available",
        current_version=normalize_version_string(current_version),
        latest_version=tag_name,
        release_name=release_name,
        release_notes=release_notes,
        release_url=release_url,
        download_url=str(exe_asset.get("browser_download_url", "")),
        asset_name=str(exe_asset.get("name", exe_asset_name)),
        asset_size=int(exe_asset.get("size") or 0),
        checksum_url=str(checksum_asset.get("browser_download_url", "")) if checksum_asset else "",
    )


def parse_sha256_text(text: str, asset_name: str = "") -> Optional[str]:
    """Extract a 64-char SHA-256 hex digest from checksum file contents."""
    target_lower = asset_name.lower().strip()
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in lines:
        match = re.match(r"^([0-9a-fA-F]{64})(?:\s+\*?(.+))?$", line)
        if not match:
            continue
        digest = match.group(1).lower()
        filename = (match.group(2) or "").strip().lower()
        if not target_lower or not filename or Path(filename).name == Path(target_lower).name:
            return digest
    return None


def _default_stream_download(
    url: str,
    temp_file: Path,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    timeout: float = 120.0,
) -> None:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/octet-stream"}
    downloaded = 0

    if httpx is not None:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise UpdateError(f"Download failed with HTTP {resp.status_code}.")
                total = int(resp.headers.get("content-length") or 0)
                with open(temp_file, "wb") as handle:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            progress_cb(downloaded, total)
        return

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        with open(temp_file, "wb") as handle:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                handle.write(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    progress_cb(downloaded, total)


def download_and_verify_update(
    download_url: str,
    dest_path: Path,
    expected_sha256: Optional[str] = None,
    checksum_url: Optional[str] = None,
    asset_name: str = EXE_ASSET_NAME,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    stream_download_fn: Optional[Callable[[str, Path, Optional[Callable[[int, int], None]]], None]] = None,
    http_get_bytes: Optional[Callable[[str, float], Tuple[int, bytes]]] = None,
) -> Path:
    """Download the new executable, verify PE header and optional SHA-256, and place at *dest_path*."""
    if not download_url:
        raise UpdateError("Missing update download URL.")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    if part_path.exists():
        part_path.unlink()

    downloader = stream_download_fn or (lambda u, p, cb: _default_stream_download(u, p, progress_cb=cb))
    try:
        downloader(download_url, part_path, progress_cb)
    except UpdateError:
        part_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        raise UpdateError(f"Failed to download update: {exc}") from exc

    if not part_path.exists() or part_path.stat().st_size < 64:
        part_path.unlink(missing_ok=True)
        raise UpdateError("Downloaded update file is empty or incomplete.")

    with open(part_path, "rb") as handle:
        magic = handle.read(2)
    if magic != b"MZ":
        part_path.unlink(missing_ok=True)
        raise UpdateError("Downloaded file is not a valid Windows executable (.exe).")

    resolved_sha = (expected_sha256 or "").strip().lower() or None
    if not resolved_sha and checksum_url:
        fetcher = http_get_bytes or _default_http_get_bytes
        status_code, raw_bytes = fetcher(checksum_url, DEFAULT_REQUEST_TIMEOUT_SEC)
        if status_code < 400:
            resolved_sha = parse_sha256_text(raw_bytes.decode("utf-8", errors="ignore"), asset_name=asset_name)

    if resolved_sha:
        digest = hashlib.sha256()
        with open(part_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        actual_sha = digest.hexdigest().lower()
        if actual_sha != resolved_sha:
            part_path.unlink(missing_ok=True)
            raise UpdateError(
                f"SHA-256 verification failed (expected {resolved_sha[:12]}..., got {actual_sha[:12]}...)."
            )

    part_path.replace(dest_path)
    return dest_path


def is_frozen_executable() -> bool:
    """Return True when running from a packaged PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def get_current_executable_path() -> Optional[Path]:
    """Return the running .exe path when frozen, otherwise None."""
    if not is_frozen_executable():
        return None
    return Path(sys.executable).resolve()


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_windows_self_replace_script(current_exe: Path, new_exe: Path, pid: int) -> str:
    """Build a PowerShell script that waits for PID exit, replaces the exe, relaunches, and cleans up."""
    return "\n".join(
        [
            f"$targetPid = {int(pid)}",
            f"$currentExe = {_ps_quote(str(current_exe))}",
            f"$newExe = {_ps_quote(str(new_exe))}",
            "for ($i = 0; $i -lt 80; $i++) {",
            "  $pidAlive = Get-Process -Id $targetPid -ErrorAction SilentlyContinue",
            "  $pathAlive = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $currentExe }",
            "  if (-not $pidAlive -and -not $pathAlive) { break }",
            "  Start-Sleep -Milliseconds 250",
            "}",
            "$replaced = $false",
            "for ($attempt = 0; $attempt -lt 40; $attempt++) {",
            "  try {",
            "    Move-Item -LiteralPath $newExe -Destination $currentExe -Force -ErrorAction Stop",
            "    $replaced = $true",
            "    break",
            "  } catch {",
            "    Start-Sleep -Milliseconds 300",
            "  }",
            "}",
            "if ($replaced -and (Test-Path -LiteralPath $currentExe)) {",
            "  Start-Process -FilePath $currentExe | Out-Null",
            "}",
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
            "",
        ]
    )


def launch_windows_self_replace_and_restart(
    current_exe: Path,
    new_exe: Path,
    pid: Optional[int] = None,
) -> Path:
    """Spawn a detached PowerShell helper to replace *current_exe* with *new_exe* and relaunch."""
    target_pid = int(pid if pid is not None else os.getpid())
    script_text = build_windows_self_replace_script(current_exe=current_exe, new_exe=new_exe, pid=target_pid)
    fd, raw_path = tempfile.mkstemp(prefix="ytcf_update_", suffix=".ps1")
    os.close(fd)
    script_path = Path(raw_path)
    script_path.write_text(script_text, encoding="utf-8")

    creationflags = 0
    if sys.platform.startswith("win"):
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )

    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ],
        close_fds=True,
        creationflags=creationflags,
    )
    return script_path
