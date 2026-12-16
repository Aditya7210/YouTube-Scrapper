"""Per-API-key daily quota tracking (Pacific Time) and resumable run checkpointing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import hashlib
import json
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_STATE_DIR = Path.home() / ".youtube_creator_finder"
QUOTA_FILENAME = "quota_usage.json"
CHECKPOINTS_DIRNAME = "checkpoints"

DEFAULT_GENERAL_DAILY_LIMIT = 10_000
DEFAULT_SEARCH_DAILY_LIMIT = 100


class _FallbackPacificTz(tzinfo):
    """US Pacific (America/Los_Angeles) DST fallback when system tzdata is unavailable."""

    @staticmethod
    def _nth_sunday(year: int, month: int, n: int) -> datetime:
        first_day = datetime(year, month, 1)
        offset = (6 - first_day.weekday()) % 7
        return first_day + timedelta(days=offset + (n - 1) * 7, hours=2)

    def dst(self, dt: Optional[datetime]) -> timedelta:
        if dt is None:
            return timedelta(0)
        start = self._nth_sunday(dt.year, 3, 2)
        end = self._nth_sunday(dt.year, 11, 1)
        naive = dt.replace(tzinfo=None)
        if start <= naive < end:
            return timedelta(hours=1)
        return timedelta(0)

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=-8) + self.dst(dt)

    def tzname(self, dt: Optional[datetime]) -> str:
        return "PDT" if self.dst(dt) else "PST"


def _load_pacific_tz() -> tzinfo:
    try:
        return ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        return _FallbackPacificTz()


PACIFIC_TZ: tzinfo = _load_pacific_tz()


def current_pacific_date() -> str:
    """Return the current YYYY-MM-DD date in America/Los_Angeles (YouTube quota reset timezone)."""
    return datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")


def fingerprint_api_key(api_key: str) -> str:
    """Return a non-reversible SHA-256 prefix identifying an API key without storing the secret."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class QuotaSnapshot:
    """Point-in-time daily quota usage for a single YouTube Data API v3 key."""

    key_fingerprint: str
    pacific_date: str
    general_used: int
    general_limit: int
    general_exhausted: bool
    search_used: int
    search_limit: int
    search_exhausted: bool

    @property
    def general_remaining(self) -> int:
        if self.general_exhausted:
            return 0
        return max(0, self.general_limit - self.general_used)

    @property
    def search_remaining(self) -> int:
        if self.search_exhausted:
            return 0
        return max(0, self.search_limit - self.search_used)

    @property
    def effective_general_used(self) -> int:
        if self.general_exhausted:
            return self.general_limit
        return min(self.general_limit, self.general_used)

    @property
    def effective_search_used(self) -> int:
        if self.search_exhausted:
            return self.search_limit
        return min(self.search_limit, self.search_used)


class QuotaTracker:
    """
    Thread-safe, persistent daily quota tracker keyed per API key fingerprint.
    Automatically resets counters when the Pacific Time date rolls over at midnight PT.
    """

    def __init__(
        self,
        store_dir: Optional[Path] = None,
        general_limit: int = DEFAULT_GENERAL_DAILY_LIMIT,
        search_limit: int = DEFAULT_SEARCH_DAILY_LIMIT,
        date_fn: Any = current_pacific_date,
    ) -> None:
        self.store_dir = Path(store_dir) if store_dir is not None else DEFAULT_STATE_DIR
        self.quota_path = self.store_dir / QUOTA_FILENAME
        self.general_limit = general_limit
        self.search_limit = search_limit
        self._date_fn = date_fn
        self._lock = threading.Lock()
        self._dirty_ops = 0
        self._data: Dict[str, Any] = self._load_from_disk()

    def _load_from_disk(self) -> Dict[str, Any]:
        try:
            if not self.quota_path.exists():
                return {"keys": {}}
            loaded = json.loads(self.quota_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("keys"), dict):
                return loaded
        except OSError:
            pass
        except ValueError:
            pass
        return {"keys": {}}

    def _save_to_disk(self) -> None:
        try:
            self.store_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.quota_path.with_suffix(".tmp")
            tmp_path.write_text(
                json.dumps(self._data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp_path.replace(self.quota_path)
        except OSError:
            pass
        self._dirty_ops = 0

    def _ensure_today_record(self, fp: str) -> Dict[str, Any]:
        today_pt = self._date_fn()
        keys_map: Dict[str, Any] = self._data.setdefault("keys", {})
        rec = keys_map.get(fp)
        if not isinstance(rec, dict) or rec.get("pacific_date") != today_pt:
            rec = {
                "pacific_date": today_pt,
                "general_used": 0,
                "general_exhausted": False,
                "search_used": 0,
                "search_exhausted": False,
                "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            keys_map[fp] = rec
        return rec

    def _to_snapshot(self, fp: str, rec: Dict[str, Any]) -> QuotaSnapshot:
        return QuotaSnapshot(
            key_fingerprint=fp,
            pacific_date=str(rec.get("pacific_date", self._date_fn())),
            general_used=int(rec.get("general_used", 0)),
            general_limit=self.general_limit,
            general_exhausted=bool(rec.get("general_exhausted", False)),
            search_used=int(rec.get("search_used", 0)),
            search_limit=self.search_limit,
            search_exhausted=bool(rec.get("search_exhausted", False)),
        )

    def get_snapshot(self, api_key: str) -> QuotaSnapshot:
        fp = fingerprint_api_key(api_key)
        if not fp:
            return QuotaSnapshot(
                key_fingerprint="",
                pacific_date=self._date_fn(),
                general_used=0,
                general_limit=self.general_limit,
                general_exhausted=False,
                search_used=0,
                search_limit=self.search_limit,
                search_exhausted=False,
            )
        with self._lock:
            rec = self._ensure_today_record(fp)
            return self._to_snapshot(fp, rec)

    def can_consume(
        self, api_key: str, bucket: str = "general", units: int = 1
    ) -> bool:
        snap = self.get_snapshot(api_key)
        if bucket == "search":
            return not snap.search_exhausted and (snap.search_used + units) <= snap.search_limit
        return not snap.general_exhausted and (snap.general_used + units) <= snap.general_limit

    def record_usage(
        self, api_key: str, bucket: str = "general", units: int = 1, flush_now: bool = False
    ) -> QuotaSnapshot:
        fp = fingerprint_api_key(api_key)
        if not fp:
            return self.get_snapshot(api_key)
        with self._lock:
            rec = self._ensure_today_record(fp)
            if bucket == "search":
                rec["search_used"] = int(rec.get("search_used", 0)) + units
                if rec["search_used"] >= self.search_limit:
                    rec["search_exhausted"] = True
            else:
                rec["general_used"] = int(rec.get("general_used", 0)) + units
                if rec["general_used"] >= self.general_limit:
                    rec["general_exhausted"] = True
            rec["updated_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._dirty_ops += 1
            if flush_now or self._dirty_ops >= 5 or rec["general_exhausted"] or rec["search_exhausted"]:
                self._save_to_disk()
            return self._to_snapshot(fp, rec)

    def mark_exhausted(self, api_key: str, bucket: str = "general") -> QuotaSnapshot:
        fp = fingerprint_api_key(api_key)
        if not fp:
            return self.get_snapshot(api_key)
        with self._lock:
            rec = self._ensure_today_record(fp)
            if bucket == "search":
                rec["search_used"] = max(int(rec.get("search_used", 0)), self.search_limit)
                rec["search_exhausted"] = True
            else:
                rec["general_used"] = max(int(rec.get("general_used", 0)), self.general_limit)
                rec["general_exhausted"] = True
            rec["updated_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._save_to_disk()
            return self._to_snapshot(fp, rec)

    def reset_key(self, api_key: str) -> QuotaSnapshot:
        fp = fingerprint_api_key(api_key)
        if not fp:
            return self.get_snapshot(api_key)
        with self._lock:
            today_pt = self._date_fn()
            self._data.setdefault("keys", {})[fp] = {
                "pacific_date": today_pt,
                "general_used": 0,
                "general_exhausted": False,
                "search_used": 0,
                "search_exhausted": False,
                "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._save_to_disk()
            return self._to_snapshot(fp, self._data["keys"][fp])

    def flush(self) -> None:
        with self._lock:
            if self._dirty_ops > 0:
                self._save_to_disk()


@dataclass(frozen=True)
class CheckpointSummary:
    """Lightweight metadata for listing paused/resumable runs in the UI and CLI."""

    job_id: str
    mode: str
    label: str
    status: str
    stop_reason: str
    completed_count: int
    remaining_count: int
    updated_at_utc: str
    last_csv_path: str

    def display_label(self) -> str:
        return (
            f"{self.label} [{self.mode}] — {self.completed_count} done, "
            f"{self.remaining_count} remaining ({self.status})"
        )


class CheckpointStore:
    """Persist and load resumable extraction checkpoints on disk."""

    def __init__(self, store_dir: Optional[Path] = None) -> None:
        base = Path(store_dir) if store_dir is not None else DEFAULT_STATE_DIR
        self.checkpoints_dir = base / CHECKPOINTS_DIRNAME

    def _path_for(self, job_id: str) -> Path:
        safe_id = "".join(ch for ch in job_id if ch.isalnum() or ch in {"_", "-"})
        if not safe_id:
            raise ValueError(f"Invalid checkpoint job_id: {job_id!r}")
        return self.checkpoints_dir / f"{safe_id}.json"

    def save(self, state: Dict[str, Any]) -> Path:
        job_id = str(state["job_id"])
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        state["updated_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        target = self._path_for(job_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return target

    def load(self, job_id_or_path: str) -> Dict[str, Any]:
        candidate = Path(job_id_or_path)
        target = candidate if candidate.is_file() else self._path_for(job_id_or_path)
        return json.loads(target.read_text(encoding="utf-8"))

    def delete(self, job_id: str) -> None:
        target = self._path_for(job_id)
        if target.exists():
            target.unlink()

    def list_summaries(self) -> List[CheckpointSummary]:
        try:
            if not self.checkpoints_dir.exists():
                return []
            paths = list(self.checkpoints_dir.glob("*.json"))
        except OSError:
            return []
        summaries: List[CheckpointSummary] = []
        for path in paths:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or "job_id" not in data:
                    continue
                summaries.append(
                    CheckpointSummary(
                        job_id=str(data["job_id"]),
                        mode=str(data.get("mode", "channels")),
                        label=str(data.get("label", data["job_id"])),
                        status=str(data.get("status", "paused")),
                        stop_reason=str(data.get("stop_reason", "")),
                        completed_count=int(data.get("completed_count", 0)),
                        remaining_count=int(data.get("remaining_count", 0)),
                        updated_at_utc=str(data.get("updated_at_utc", "")),
                        last_csv_path=str(data.get("last_csv_path", "")),
                    )
                )
            except (OSError, ValueError, KeyError):
                continue
        summaries.sort(key=lambda s: s.updated_at_utc, reverse=True)
        return summaries
