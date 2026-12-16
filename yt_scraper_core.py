"""Shared core utilities, YouTube API resilience, analytics, and safe CSV export."""

from __future__ import annotations

import contextlib
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import html
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import statistics
import sys
import threading
import time
import traceback
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse
import urllib.error
import urllib.request
import zlib

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import httplib2

from api_key_store import ApiKeyStore, ApiKeyStoreError
from run_state import DEFAULT_STATE_DIR, QuotaSnapshot, QuotaTracker, fingerprint_api_key

SCHEMA_VERSION = "2.0"

logger = logging.getLogger("youtube_scraper")

TECH_NICHE_KEYWORDS = {
    "tech",
    "review",
    "reviews",
    "hvac",
    "air conditioning",
    "mini split",
    "split ac",
    "heat pump",
    "furnace",
    "appliance",
    "gadget",
}

EMAIL_PATTERN = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
    re.IGNORECASE,
)
PHONE_PATTERN = re.compile(
    r"(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}"
)
URL_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?[a-zA-Z0-9\-]+(?:\.[a-zA-Z0-9\-]+)*\.[a-zA-Z]{2,}(?:/[^\s,)\]]*)?",
    re.IGNORECASE,
)

# Trigger phrases are case-insensitive; captured brand names must start uppercase
# to prevent false positives like "www" or lowercase words.
SPONSOR_PATTERNS = [
    re.compile(
        r"(?i:sponsored by|brought to you by|in partnership with|partnered with|thanks to|thank you to)\s+"
        r"([A-Z][A-Za-z0-9&.\- ]{1,30}?)"
        r"(?=[.,!\n\r|•\-]|(?i:\s+for sponsoring|\s+for sending|\s+for supporting)|$)"
    ),
    re.compile(
        r"(?i:use code|promo code|discount code)\s+['\"]?[A-Za-z0-9]{3,15}['\"]?\s+(?i:at|on|for)\s+"
        r"([A-Z][A-Za-z0-9&.\- ]{1,25}?)(?=[.,!\n\r|•\-]|(?i:\s+for\s+|\s+to\s+)|$)"
    ),
]

SPONSOR_STOPWORDS = {
    "you",
    "everyone",
    "watching",
    "our",
    "the",
    "this",
    "my",
    "subscribers",
    "patreon",
    "youtube",
    "amazon",
    "check",
    "click",
    "link",
    "all",
    "www",
    "http",
    "https",
    "com",
    "net",
    "org",
    "us",
    "god",
}

ISO_DURATION_PATTERN = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

FATAL_API_REASONS = {
    "keyInvalid",
    "keyExpired",
    "accessNotConfigured",
    "quotaExceeded",
    "dailyLimitExceeded",
    "dailyLimitExceededUnreg",
    "ipRefererBlocked",
    "API_KEY_INVALID",
}
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
SHORTS_STRICT_MAX_SECONDS = 60
SHORTS_TAGGED_MAX_SECONDS = 180


class ScraperError(Exception):
    """Base exception for all scraper configuration, I/O, and API errors."""


class ConfigError(ScraperError):
    """Raised when required user configuration (API key, output path, inputs) is invalid."""


class OutputWriteError(ScraperError):
    """Raised when an output file or directory cannot be created safely."""


class FatalYouTubeApiError(ScraperError):
    """Raised on non-recoverable YouTube API errors (bad key, quota exceeded, disabled API)."""


class QuotaExhaustedError(FatalYouTubeApiError):
    """Raised when the active API key's daily quota is exhausted."""

    def __init__(self, message: str, bucket: str = "general") -> None:
        super().__init__(message)
        self.bucket = bucket


class StopRequestedError(ScraperError):
    """Raised when the user requests to pause/stop a running extraction cleanly."""


class RecoverableYouTubeApiError(ScraperError):
    """Raised when an individual channel/playlist/video request fails after retries."""


@dataclass
class QuotaRuntime:
    """Thread-scoped runtime state for per-call quota tracking and cooperative cancellation."""

    tracker: Optional[QuotaTracker] = None
    api_key: str = ""
    on_update: Optional[Callable[[QuotaSnapshot], None]] = None
    cancel_event: Optional[threading.Event] = None


_ACTIVE_QUOTA_RUNTIME = threading.local()


def get_active_quota_runtime() -> Optional[QuotaRuntime]:
    return getattr(_ACTIVE_QUOTA_RUNTIME, "current", None)


@contextlib.contextmanager
def quota_runtime_scope(
    tracker: Optional[QuotaTracker],
    api_key: str,
    on_update: Optional[Callable[[QuotaSnapshot], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Iterator[QuotaRuntime]:
    """Bind a QuotaRuntime to the current worker thread for automatic per-call tracking."""
    prev = getattr(_ACTIVE_QUOTA_RUNTIME, "current", None)
    runtime = QuotaRuntime(
        tracker=tracker,
        api_key=api_key,
        on_update=on_update,
        cancel_event=cancel_event,
    )
    _ACTIVE_QUOTA_RUNTIME.current = runtime
    try:
        yield runtime
    finally:
        _ACTIVE_QUOTA_RUNTIME.current = prev
        if tracker is not None:
            tracker.flush()


def check_not_stopped() -> None:
    """Raise StopRequestedError if the active runtime's cancel event is set."""
    runtime = get_active_quota_runtime()
    if runtime is not None and runtime.cancel_event is not None and runtime.cancel_event.is_set():
        raise StopRequestedError("Extraction paused by user; progress saved.")


@dataclass
class RunAudit:
    """Tracks run metadata, resolved/unresolved inputs, skipped items, and errors."""

    script_name: str
    started_at_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    output_csv: str = ""
    audit_file: str = ""
    search_calls: int = 0
    general_unit_calls: int = 0
    unresolved_inputs: List[Dict[str, str]] = field(default_factory=list)
    skipped_channels: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[Dict[str, Any]] = field(default_factory=list)

    def record_error(self, stage: str, target: str, message: str) -> None:
        self.errors.append(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "stage": stage,
                "target": target,
                "message": message,
            }
        )


CSV_FIELDNAMES = [
    "Schema Version",
    "Analyzed At (UTC)",
    "Channel Name",
    "Handle / Custom URL",
    "Channel URL",
    "US Creator",
    "Country",
    "Subscribers",
    "Total Views",
    "Video Count (Channel API)",
    "Videos Scanned",
    "Long-Form Videos Scanned",
    "Shorts Scanned",
    "Scan Status",
    "Scan Error Details",
    "Avg Upload Frequency (All)",
    "Avg Upload Frequency (Long-Form)",
    "Recent 50 - Top 10 Average Views",
    "Recent 50 - Highest Views (Top 10)",
    "Recent 50 - Lowest Views (Top 10)",
    "Recent 50 Long-Form - Top 10 Average Views",
    "Popular Top 10 Average Views",
    "Popular - Highest Views (Top 10)",
    "Popular - Lowest Views (Top 10)",
    "Popular Long-Form - Top 10 Average Views",
    "Sponsorship",
    "Contact Emails",
    "Contact Phones",
    "Website / Social Links",
    "Contact Page URL",
    "Contact Source",
    "Main Audience Region",
    "Is Tech Niche",
    "Reference Video Title",
    "Channel Description",
]


def configure_logging(verbose: bool = False) -> None:
    """Configure console logging with clear level prefixes and timestamps."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        force=True,
    )


def resolve_api_key(
    cli_api_key: Optional[str] = None,
    profile_name: Optional[str] = None,
    prompt_fn: Optional[Callable[[str], str]] = None,
    key_store: Optional[ApiKeyStore] = None,
) -> str:
    """
    Resolve the YouTube Data API v3 key from:
      1. `--api-key` CLI flag
      2. `--api-profile` saved profile in OS credential vault
      3. `YOUTUBE_API_KEY` environment variable
      4. Active saved profile in OS credential vault
      5. Interactive prompt
    Never uses a hardcoded default key.
    """
    store = key_store if key_store is not None else ApiKeyStore()
    candidate = (cli_api_key or "").strip()
    source = "--api-key flag"

    if not candidate and profile_name:
        try:
            candidate = store.get_api_key(profile_name)
            source = f"saved API profile '{profile_name}'"
        except ApiKeyStoreError as exc:
            raise ConfigError(str(exc)) from exc

    if not candidate:
        candidate = os.getenv("YOUTUBE_API_KEY", "").strip()
        source = "YOUTUBE_API_KEY environment variable"

    if not candidate:
        try:
            active_name = store.get_active_profile_name()
            if active_name:
                candidate = store.get_api_key(active_name)
                source = f"active saved API profile '{active_name}'"
        except ApiKeyStoreError as exc:
            raise ConfigError(str(exc)) from exc

    if not candidate:
        if prompt_fn is not None:
            candidate = prompt_fn("Enter your YouTube Data API v3 key: ").strip()
            source = "interactive prompt"
        elif sys.stdin is not None and sys.stdin.isatty():
            candidate = getpass.getpass("Enter your YouTube Data API v3 key: ").strip()
            source = "interactive prompt"
        else:
            raise ConfigError(
                "No YouTube Data API v3 key provided. Supply it via `--api-key <KEY>`, "
                "`--api-profile <NAME>`, set `YOUTUBE_API_KEY`, save a profile in the UI, "
                "or run interactively to enter it."
            )

    if not candidate or candidate == "YOUR_YOUTUBE_DATA_API_V3_KEY_HERE":
        raise ConfigError(
            f"The API key received from {source} is empty or a placeholder value."
        )

    return candidate


def sanitize_filename_stem(raw_name: str) -> str:
    """Normalize a user-provided filename into a safe filesystem stem (without .csv)."""
    stripped = raw_name.strip()
    if stripped.lower().endswith(".csv"):
        stripped = stripped[:-4].strip()

    cleaned = INVALID_FILENAME_CHARS.sub("_", stripped).strip(" .")
    if not cleaned:
        raise ConfigError(
            "Invalid output filename. Please provide a non-empty name using valid characters."
        )
    return cleaned


def resolve_output_paths(
    output_dir: Optional[str] = None,
    output_name: Optional[str] = None,
    input_fn: Callable[[str], str] = input,
    timestamp_str: Optional[str] = None,
    include_audit: bool = False,
) -> Tuple[Path, Optional[Path]]:
    """
    Resolve a custom destination directory and a mandatory user-supplied file name.
    Always creates a unique timestamped path and never overwrites an existing file.
    Returns (csv_path, audit_txt_path_or_none).
    """
    is_tty = sys.stdin is not None and sys.stdin.isatty()

    # 1. Resolve destination directory
    dir_str = (output_dir or "").strip()
    if not dir_str:
        if input_fn is not input or is_tty:
            dir_str = input_fn(
                "Enter destination folder path for output files (e.g. C:\\Reports or ./output): "
            ).strip()
        if not dir_str:
            raise ConfigError(
                "No output destination folder provided. Pass `--output-dir <PATH>` "
                "or enter a destination folder when prompted."
            )

    dest_dir = Path(dir_str).expanduser()
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OutputWriteError(
            f"Cannot access or create output directory '{dest_dir}': {exc}"
        ) from exc

    if not dest_dir.is_dir():
        raise OutputWriteError(
            f"Output destination '{dest_dir}' exists and is not a directory."
        )

    # 2. Resolve mandatory user-supplied file name
    raw_name = (output_name or "").strip()
    if not raw_name:
        if input_fn is not input or is_tty:
            while not raw_name:
                raw_name = input_fn(
                    "Enter a name for this run's new output file (e.g. us_hvac_run1): "
                ).strip()
                if not raw_name:
                    print("File name is required. Please enter a valid file name.")
        else:
            raise ConfigError(
                "No output file name provided. Pass `--output-name <NAME>` or run interactively "
                "to name the output file."
            )

    stem = sanitize_filename_stem(raw_name)
    stamp = timestamp_str or datetime.now().strftime("%Y%m%d_%H%M%S")

    candidate_csv = dest_dir / f"{stem}_{stamp}.csv"
    candidate_audit = (
        dest_dir / f"{stem}_{stamp}_audit.txt" if include_audit else None
    )
    counter = 1
    while candidate_csv.exists() or (
        candidate_audit is not None and candidate_audit.exists()
    ):
        candidate_csv = dest_dir / f"{stem}_{stamp}_{counter}.csv"
        candidate_audit = (
            dest_dir / f"{stem}_{stamp}_{counter}_audit.txt"
            if include_audit
            else None
        )
        counter += 1

    return candidate_csv, candidate_audit


def parse_http_error(err: HttpError) -> Tuple[int, str, str]:
    """Extract (http_status, youtube_reason, human_message) from a googleapiclient HttpError."""
    status = getattr(getattr(err, "resp", None), "status", 0) or 0
    reason = "unknownError"
    message = str(err)

    raw_content = getattr(err, "content", b"")
    if isinstance(raw_content, bytes):
        text = raw_content.decode("utf-8", errors="replace")
    else:
        text = str(raw_content)

    try:
        payload = json.loads(text)
        err_obj = payload.get("error", {})
        if isinstance(err_obj, dict):
            message = err_obj.get("message", message)
            errors_list = err_obj.get("errors", [])
            if errors_list and isinstance(errors_list, list):
                reason = errors_list[0].get("reason", reason)
            details = err_obj.get("details", [])
            for detail in details:
                if isinstance(detail, dict) and detail.get("reason") in FATAL_API_REASONS:
                    reason = detail["reason"]
                    break
    except (ValueError, TypeError, AttributeError):
        pass

    return status, reason, message


def describe_fatal_api_error(status: int, reason: str, message: str, context: str) -> str:
    """Return an explicit, actionable explanation for fatal YouTube API errors."""
    if reason in {"keyInvalid", "API_KEY_INVALID"} or "API key not valid" in message:
        return (
            f"Invalid YouTube API key during {context} (HTTP {status}, reason={reason}). "
            f"Verify your key in Google Cloud Console and re-run with a valid key. Details: {message}"
        )
    if reason in {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}:
        return (
            f"YouTube API daily quota exceeded during {context} (HTTP {status}, reason={reason}). "
            f"Wait until quota resets (midnight Pacific Time) or use a project with higher quota. Details: {message}"
        )
    if reason == "accessNotConfigured":
        return (
            f"YouTube Data API v3 is not enabled for the API key's Google Cloud project "
            f"(HTTP {status}, reason={reason}). Enable 'YouTube Data API v3' and retry. Details: {message}"
        )
    if reason == "ipRefererBlocked":
        return (
            f"API key restriction blocked this request during {context} "
            f"(HTTP {status}, reason={reason}). Check IP/referrer restrictions in Google Cloud Console. Details: {message}"
        )
    return f"Fatal YouTube API error during {context} (HTTP {status}, reason={reason}): {message}"


QUOTA_EXCEEDED_REASONS = {
    "quotaExceeded",
    "dailyLimitExceeded",
    "dailyLimitExceededUnreg",
}


def execute_youtube_request(
    request: Any,
    context: str,
    max_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
    quota_bucket: str = "general",
    quota_units: int = 1,
) -> Dict[str, Any]:
    """
    Execute a YouTube API request with explicit error classification, exponential
    backoff retries for transient failures (HTTP 429 / 5xx), and exact per-call
    quota enforcement/tracking when a QuotaRuntime is active.
    """
    runtime = get_active_quota_runtime()

    for attempt in range(max_retries + 1):
        if runtime is not None and runtime.cancel_event is not None and runtime.cancel_event.is_set():
            raise StopRequestedError("Extraction paused by user; progress saved.")

        if (
            runtime is not None
            and runtime.tracker is not None
            and runtime.api_key
            and not runtime.tracker.can_consume(
                runtime.api_key, bucket=quota_bucket, units=quota_units
            )
        ):
            snap = runtime.tracker.get_snapshot(runtime.api_key)
            if runtime.on_update is not None:
                runtime.on_update(snap)
            if quota_bucket == "search":
                raise QuotaExhaustedError(
                    f"Daily search.list bucket reached ({snap.effective_search_used}/{snap.search_limit}) "
                    f"before {context}. Progress saved so you can resume with another API key or after midnight PT.",
                    bucket="search",
                )
            raise QuotaExhaustedError(
                f"Daily API quota limit reached ({snap.effective_general_used:,}/{snap.general_limit:,}) "
                f"before {context}. Progress saved so you can resume with another API key or after midnight PT.",
                bucket="general",
            )

        try:
            response = request.execute()
            if runtime is not None and runtime.tracker is not None and runtime.api_key:
                snap = runtime.tracker.record_usage(
                    runtime.api_key, bucket=quota_bucket, units=quota_units
                )
                if runtime.on_update is not None:
                    runtime.on_update(snap)
            return response
        except HttpError as err:
            status, reason, message = parse_http_error(err)

            if reason in QUOTA_EXCEEDED_REASONS:
                if runtime is not None and runtime.tracker is not None and runtime.api_key:
                    snap = runtime.tracker.mark_exhausted(
                        runtime.api_key, bucket=quota_bucket
                    )
                    if runtime.on_update is not None:
                        runtime.on_update(snap)
                raise QuotaExhaustedError(
                    describe_fatal_api_error(status, reason, message, context),
                    bucket=quota_bucket,
                ) from err

            if reason in FATAL_API_REASONS or "API key not valid" in message:
                raise FatalYouTubeApiError(
                    describe_fatal_api_error(status, reason, message, context)
                ) from err

            if runtime is not None and runtime.tracker is not None and runtime.api_key:
                snap = runtime.tracker.record_usage(
                    runtime.api_key, bucket=quota_bucket, units=quota_units
                )
                if runtime.on_update is not None:
                    runtime.on_update(snap)

            if status in TRANSIENT_HTTP_STATUSES and attempt < max_retries:
                delay = float(2**attempt)
                logger.warning(
                    "Transient YouTube API error during %s (HTTP %s, reason=%s). "
                    "Retrying in %.1fs (%d/%d)...",
                    context,
                    status,
                    reason,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep_fn(delay)
                continue

            raise RecoverableYouTubeApiError(
                f"YouTube API request failed during {context} "
                f"(HTTP {status}, reason={reason}): {message}"
            ) from err
        except (OSError, zlib.error, httplib2.HttpLib2Error, TimeoutError, ValueError) as err:
            if isinstance(err, zlib.error):
                # Disable compressed responses on retry when a proxy/server returns malformed gzip/deflate
                req_headers = getattr(request, "headers", None)
                if isinstance(req_headers, dict):
                    req_headers["accept-encoding"] = "identity"
            if attempt < max_retries:
                delay = float(2**attempt)
                logger.warning(
                    "Transport/decompression error during %s (%s). Retrying in %.1fs (%d/%d)...",
                    context,
                    err,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep_fn(delay)
                continue
            raise RecoverableYouTubeApiError(
                f"Transport/decompression error during {context} after {max_retries + 1} attempts: {err}"
            ) from err

    raise RecoverableYouTubeApiError(f"Unknown failure executing {context}")


class _IdentityHttp(httplib2.Http):
    """httplib2.Http subclass forcing uncompressed responses when gzip/deflate fails."""

    def request(self, uri, method="GET", body=None, headers=None, redirections=5, connection_type=None):
        merged = dict(headers or {})
        merged["accept-encoding"] = "identity"
        return super().request(
            uri,
            method=method,
            body=body,
            headers=merged,
            redirections=redirections,
            connection_type=connection_type,
        )


def build_youtube_client(api_key: str) -> Any:
    """Create a YouTube Data API v3 client with explicit error messaging and decompression fallback."""
    try:
        return build("youtube", "v3", developerKey=api_key, cache_discovery=False)
    except zlib.error:
        logger.warning(
            "Decompression error initializing YouTube client; retrying with uncompressed HTTP..."
        )
        try:
            return build(
                "youtube",
                "v3",
                developerKey=api_key,
                cache_discovery=False,
                http=_IdentityHttp(timeout=30),
            )
        except Exception as exc:
            raise ScraperError(
                f"Failed to initialize YouTube Data API v3 client: {exc}"
            ) from exc
    except Exception as exc:
        raise ScraperError(
            f"Failed to initialize YouTube Data API v3 client: {exc}"
        ) from exc


def chunk_list(items: Sequence[str], batch_size: int = 50) -> List[List[str]]:
    """Split a sequence into chunks of at most `batch_size` items."""
    return [list(items[i : i + batch_size]) for i in range(0, len(items), batch_size)]


def parse_iso8601_duration(duration_str: str) -> Optional[int]:
    """Parse an ISO-8601 duration string (e.g. 'PT12M34S') into total seconds."""
    if not duration_str:
        return None
    match = ISO_DURATION_PATTERN.match(duration_str.strip())
    if not match:
        return None
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def is_youtube_short(
    duration_seconds: Optional[int], title: str, description: str
) -> bool:
    """
    Classify whether a video is likely a YouTube Short using video duration
    and `#shorts` metadata cues.
    """
    if duration_seconds is None:
        return False
    if duration_seconds <= SHORTS_STRICT_MAX_SECONDS:
        return True
    combined = f"{title} {description}".lower()
    if duration_seconds <= SHORTS_TAGGED_MAX_SECONDS and "#short" in combined:
        return True
    return False


def check_is_tech_niche(
    snippet: Dict[str, Any],
    topic_details: Dict[str, Any],
    recent_video_titles: Optional[List[str]] = None,
    niche_keywords: Optional[Set[str]] = None,
) -> bool:
    """
    Determine whether a channel fits the target/tech niche using YouTube topic
    categories, channel title, and recent video titles (avoiding false positives
    from one-off mentions inside channel bios).
    """
    keywords = niche_keywords if niche_keywords is not None else TECH_NICHE_KEYWORDS

    for category_url in topic_details.get("topicCategories", []):
        cat_lower = category_url.lower()
        if "technology" in cat_lower or "consumer_electronics" in cat_lower:
            return True

    title_lower = snippet.get("title", "").lower()
    if any(keyword in title_lower for keyword in keywords):
        return True

    if recent_video_titles:
        matching_titles = sum(
            1
            for vid_title in recent_video_titles[:20]
            if any(keyword in vid_title.lower() for keyword in keywords)
        )
        if matching_titles >= 2:
            return True

    return False


OBFUSCATED_EMAIL_PATTERN = re.compile(
    r"\b([a-zA-Z0-9._%+\-]+)\s*[\[\(\{]\s*at\s*[\]\)\}]\s*"
    r"([a-zA-Z0-9.\-]+(?:\s*[\[\(\{]?\s*(?:dot|\.)\s*[\]\)\}]?\s*[a-zA-Z0-9\-]+)+)\b",
    re.IGNORECASE,
)
_EMAIL_ASSET_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".css",
    ".js",
    ".woff",
    ".woff2",
)
_IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "yourdomain.com",
    "email.com",
    "sentry.io",
    "wixpress.com",
    "squarespace.com",
    "wordpress.com",
    "linktr.ee",
    "beacons.ai",
    "stan.store",
    "youtube.com",
    "google.com",
}
_IGNORED_EMAIL_LOCAL_PREFIXES = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "privacy",
    "legal",
    "dmca",
    "abuse",
)
_YOUTUBE_INTERNAL_HOSTS = {
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "google.com",
    "gstatic.com",
    "ggpht.com",
    "ytimg.com",
    "w3.org",
    "schema.org",
    "doubleclick.net",
    "googletagmanager.com",
}
_BIOLINK_HOSTS = {
    "linktr.ee",
    "beacons.ai",
    "stan.store",
    "bio.link",
    "linkin.bio",
    "lnk.bio",
    "solo.to",
    "taplink.cc",
    "campsite.bio",
    "carrd.co",
    "bento.me",
    "hoo.be",
    "komi.io",
    "znap.link",
    "msha.ke",
}
_NON_CRAWL_HOSTS = _YOUTUBE_INTERNAL_HOSTS | {
    "instagram.com",
    "facebook.com",
    "fb.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "reddit.com",
    "twitch.tv",
    "discord.gg",
    "discord.com",
    "patreon.com",
    "amazon.com",
    "amzn.to",
    "ebay.com",
    "homedepot.com",
    "lowes.com",
    "walmart.com",
    "apps.apple.com",
    "play.google.com",
    "open.spotify.com",
    "spotify.com",
    "github.com",
    "wikipedia.org",
    "paypal.me",
    "venmo.com",
    "cash.app",
    "gofundme.com",
    "buymeacoffee.com",
    "ko-fi.com",
    "bit.ly",
    "tinyurl.com",
}
_CONTACT_LINK_HINTS = (
    "contact",
    "about",
    "sponsor",
    "collaborat",
    "business",
    "inquir",
    "media",
    "work-with",
    "partner",
    "reach",
)
_WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _normalize_url_key(url: str) -> str:
    """Return a canonical host+path key for URL deduplication."""
    prefixed = url if url.lower().startswith(("http://", "https://")) else f"https://{url}"
    parsed = urlparse(prefixed)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/").lower()
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{host}{path}{query}"


def _extract_host(url: str) -> str:
    prefixed = url if url.lower().startswith(("http://", "https://")) else f"https://{url}"
    host = (urlparse(prefixed).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches_set(host: str, domains: Set[str]) -> bool:
    return host in domains or any(host.endswith(f".{d}") for d in domains)


def _is_valid_contact_email(
    email: str, ignore_placeholder_domains: bool = False
) -> bool:
    cleaned = email.strip(".,;:()[]<>\"'").lower()
    if not cleaned or "@" not in cleaned:
        return False
    if cleaned.endswith(_EMAIL_ASSET_EXTENSIONS):
        return False
    local, domain = cleaned.rsplit("@", 1)
    if not local or "." not in domain:
        return False
    if any(local.startswith(prefix) for prefix in _IGNORED_EMAIL_LOCAL_PREFIXES):
        return False
    if ignore_placeholder_domains and _host_matches_set(domain, _IGNORED_EMAIL_DOMAINS):
        return False
    return bool(EMAIL_PATTERN.fullmatch(cleaned))


def extract_emails_from_text(
    text: str, ignore_placeholder_domains: bool = False
) -> List[str]:
    """Extract standard and bracket-obfuscated emails from plain text."""
    found: List[str] = []
    seen_lower: Set[str] = set()

    for email in EMAIL_PATTERN.findall(text):
        cleaned = email.strip(".,;:()[]<>\"'")
        lower = cleaned.lower()
        if (
            _is_valid_contact_email(
                cleaned, ignore_placeholder_domains=ignore_placeholder_domains
            )
            and lower not in seen_lower
        ):
            seen_lower.add(lower)
            found.append(cleaned)

    for local, domain_raw in OBFUSCATED_EMAIL_PATTERN.findall(text):
        domain_clean = re.sub(
            r"\s*[\[\(\{]?\s*dot\s*[\]\)\}]?\s*", ".", domain_raw, flags=re.IGNORECASE
        )
        domain_clean = re.sub(r"\s+", "", domain_clean).strip(".,;:()[]")
        candidate = f"{local.strip()}@{domain_clean}"
        lower = candidate.lower()
        if (
            _is_valid_contact_email(
                candidate, ignore_placeholder_domains=ignore_placeholder_domains
            )
            and lower not in seen_lower
        ):
            seen_lower.add(lower)
            found.append(candidate)

    return found


def decode_cfemail(hex_str: str) -> Optional[str]:
    """Decode Cloudflare's `data-cfemail` hex-encoded email attribute."""
    cleaned = (hex_str or "").strip()
    if len(cleaned) < 4 or len(cleaned) % 2 != 0:
        return None
    try:
        key = int(cleaned[:2], 16)
        decoded = "".join(
            chr(int(cleaned[i : i + 2], 16) ^ key)
            for i in range(2, len(cleaned), 2)
        )
    except ValueError:
        return None
    return decoded if _is_valid_contact_email(decoded) else None


def _unwrap_youtube_redirect(raw_url: str) -> str:
    cleaned = html.unescape(raw_url.strip())
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif cleaned.startswith("/redirect?"):
        cleaned = "https://www.youtube.com" + cleaned
    parsed = urlparse(cleaned)
    host = _extract_host(cleaned)
    if host in {"youtube.com", "m.youtube.com"} and parsed.path == "/redirect":
        q_vals = parse_qs(parsed.query).get("q", [])
        if q_vals:
            return unquote(q_vals[0]).strip()
    return cleaned


def _collect_yt_about_urls(node: Any, collected: List[str]) -> None:
    if isinstance(node, dict):
        url_endpoint = node.get("urlEndpoint")
        if isinstance(url_endpoint, dict) and isinstance(url_endpoint.get("url"), str):
            collected.append(url_endpoint["url"])

        ext_vm = node.get("channelExternalLinkViewModel")
        if isinstance(ext_vm, dict):
            link_obj = ext_vm.get("link")
            if isinstance(link_obj, dict):
                if isinstance(link_obj.get("content"), str):
                    collected.append(link_obj["content"])
                _collect_yt_about_urls(link_obj, collected)

        for key in ("primaryLinks", "secondaryLinks", "headerLinks", "links"):
            if key in node:
                _collect_yt_about_urls(node[key], collected)

        for key, val in node.items():
            if key not in {"urlEndpoint", "channelExternalLinkViewModel", "primaryLinks", "secondaryLinks", "headerLinks", "links"}:
                if isinstance(val, (dict, list)):
                    _collect_yt_about_urls(val, collected)
    elif isinstance(node, list):
        for item in node:
            _collect_yt_about_urls(item, collected)


def extract_youtube_about_links(html_text: str) -> List[str]:
    """
    Parse public external links from a YouTube channel's `/about` HTML via `ytInitialData`
    with a fallback scan for `youtube.com/redirect?q=...` URLs.
    """
    raw_candidates: List[str] = []

    for marker in ("var ytInitialData =", 'window["ytInitialData"] =', "ytInitialData ="):
        idx = html_text.find(marker)
        if idx == -1:
            continue
        brace_idx = html_text.find("{", idx)
        if brace_idx == -1:
            continue
        try:
            initial_data, _ = json.JSONDecoder().raw_decode(html_text[brace_idx:])
            _collect_yt_about_urls(initial_data, raw_candidates)
            break
        except ValueError:
            continue

    normalized_html = (
        html_text.replace("\\u0026", "&").replace("\\/", "/").replace('\\"', '"')
    )
    for match in re.findall(
        r'(?:https?:)?//(?:www\.)?youtube\.com/redirect\?[^\s"\'<>\\]+|/redirect\?[^\s"\'<>\\]+',
        normalized_html,
    ):
        raw_candidates.append(match)

    links_by_key: Dict[str, str] = {}
    for candidate in raw_candidates:
        unwrapped = _unwrap_youtube_redirect(candidate)
        if not unwrapped or unwrapped.startswith(("/", "#", "mailto:", "javascript:")):
            continue
        if not unwrapped.lower().startswith(("http://", "https://")):
            if "." not in unwrapped or " " in unwrapped:
                continue
            unwrapped = f"https://{unwrapped}"
        parsed = urlparse(unwrapped)
        if parsed.scheme not in {"http", "https"}:
            continue
        host = _extract_host(unwrapped)
        if not host or _host_matches_set(host, _YOUTUBE_INTERNAL_HOSTS):
            continue
        key = _normalize_url_key(unwrapped)
        if key not in links_by_key:
            links_by_key[key] = unwrapped

    return list(links_by_key.values())


class _WebsiteHTMLParser(HTMLParser):
    """Lightweight HTML parser to extract links, mailto/tel URIs, and visible text."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.text_parts: List[str] = []
        self.mailto_emails: List[str] = []
        self.tel_phones: List[str] = []
        self.cfemails: List[str] = []
        self.anchors: List[Tuple[str, str]] = []
        self._active_href: Optional[str] = None
        self._active_anchor_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        lower_tag = tag.lower()
        if lower_tag in {"script", "style", "noscript"}:
            self._skip_depth += 1
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if "data-cfemail" in attr_map:
            self.cfemails.append(attr_map["data-cfemail"])

        if lower_tag == "a" and "href" in attr_map:
            href = attr_map["href"].strip()
            lower_href = href.lower()
            if lower_href.startswith("mailto:"):
                raw_addr = unquote(href[7:].split("?", 1)[0]).strip()
                if raw_addr:
                    self.mailto_emails.append(raw_addr)
            elif lower_href.startswith("tel:"):
                raw_tel = unquote(href[4:]).strip()
                if raw_tel:
                    self.tel_phones.append(raw_tel)
            elif href and not href.startswith(("#", "javascript:")):
                self._active_href = href
                self._active_anchor_text = []

    def handle_endtag(self, tag: str) -> None:
        lower_tag = tag.lower()
        if lower_tag in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if lower_tag == "a" and self._active_href is not None:
            self.anchors.append((self._active_href, " ".join(self._active_anchor_text).strip()))
            self._active_href = None
            self._active_anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        stripped = data.strip()
        if stripped:
            self.text_parts.append(stripped)
            if self._active_href is not None:
                self._active_anchor_text.append(stripped)


def extract_contacts_from_html(html_text: str, base_url: str) -> Dict[str, Any]:
    """Extract emails, phones, outbound links, and candidate contact-page URLs from HTML."""
    parser = _WebsiteHTMLParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass

    emails_by_lower: Dict[str, str] = {}
    for candidate in (
        parser.mailto_emails
        + [e for cf in parser.cfemails if (e := decode_cfemail(cf))]
        + extract_emails_from_text(
            " ".join(parser.text_parts), ignore_placeholder_domains=True
        )
    ):
        cleaned = candidate.strip(".,;:()[]<>\"'")
        lower = cleaned.lower()
        if (
            _is_valid_contact_email(cleaned, ignore_placeholder_domains=True)
            and lower not in emails_by_lower
        ):
            emails_by_lower[lower] = cleaned

    phones: Set[str] = set()
    for raw_tel in parser.tel_phones:
        digits = re.sub(r"\D", "", raw_tel)
        if 7 <= len(digits) <= 15:
            phones.add(raw_tel)
    for phone in PHONE_PATTERN.findall(" ".join(parser.text_parts)):
        phones.add(phone.strip())

    base_host = _extract_host(base_url)
    contact_pages: List[str] = []
    outbound_websites: List[str] = []
    seen_contact_keys: Set[str] = set()
    seen_outbound_keys: Set[str] = set()

    for href, anchor_text in parser.anchors:
        resolved = urljoin(base_url, href)
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"}:
            continue
        link_host = _extract_host(resolved)
        if not link_host:
            continue
        norm_key = _normalize_url_key(resolved)
        hint_haystack = f"{parsed.path} {anchor_text}".lower()

        if link_host == base_host and any(hint in hint_haystack for hint in _CONTACT_LINK_HINTS):
            if norm_key not in seen_contact_keys and norm_key != _normalize_url_key(base_url):
                seen_contact_keys.add(norm_key)
                contact_pages.append(resolved)
        elif link_host != base_host and not _host_matches_set(link_host, _NON_CRAWL_HOSTS):
            if norm_key not in seen_outbound_keys:
                seen_outbound_keys.add(norm_key)
                outbound_websites.append(resolved)

    contact_pages.sort(key=lambda u: (0 if "contact" in u.lower() else 1, len(u)))
    return {
        "emails": sorted(emails_by_lower.values(), key=str.lower),
        "phones": sorted(phones),
        "contact_pages": contact_pages[:3],
        "outbound_websites": outbound_websites[:3],
    }


def _default_web_fetch(
    url: str,
    timeout: float = 8.0,
    cookies: Optional[Dict[str, str]] = None,
) -> Optional[Tuple[int, str, str]]:
    """Fetch a public HTML page safely. Returns (status_code, final_url, html_text) or None."""
    headers = {
        "User-Agent": _WEB_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

    try:
        import httpx

        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
            resp = client.get(url)
            content_type = resp.headers.get("content-type", "").lower()
            if content_type and "html" not in content_type and "text/plain" not in content_type:
                return None
            return resp.status_code, str(resp.url), resp.text[:524_288]
    except ImportError:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if content_type and "html" not in content_type and "text/plain" not in content_type:
                    return None
                raw_bytes = resp.read(524_288)
                return resp.getcode() or 200, resp.geturl(), raw_bytes.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, url, ""
        except Exception:
            return None
    except Exception:
        return None


def fetch_youtube_about_links(
    channel_id: str,
    custom_url: str = "",
    fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[List[str], bool]:
    """
    Fetch public external links from a YouTube channel's `/about` page (`ytInitialData`).
    Returns `(links, rate_limited)`. Never bypasses CAPTCHAs or sign-in gates.
    """
    target_urls: List[str] = []
    clean_custom = custom_url.strip().lstrip("/")
    if clean_custom:
        target_urls.append(f"https://www.youtube.com/{clean_custom}/about")
    if channel_id:
        target_urls.append(f"https://www.youtube.com/channel/{channel_id}/about")
    if not target_urls:
        return [], False

    yt_cookies = {
        "SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
        "CONSENT": "YES+cb.20210328-17-p0.en+FX+667",
    }
    fetcher = fetch_fn or (lambda u: _default_web_fetch(u, timeout=8.0, cookies=yt_cookies))

    for idx, url in enumerate(target_urls):
        if idx > 0:
            sleep_fn(0.25)
        result = fetcher(url)
        if result is None:
            continue
        status_code, _final_url, body = result
        if status_code in {403, 429}:
            logger.warning(
                "YouTube /about enrichment paused (HTTP %s on %s); skipping further /about requests.",
                status_code,
                url,
            )
            return [], True
        if status_code == 200 and body:
            links = extract_youtube_about_links(body)
            if links:
                return links, False
    return [], False


def _rank_crawl_candidates(urls: Sequence[str]) -> List[str]:
    """Prioritize creator domains and bio-link pages; exclude social/marketplace platforms."""
    ranked: List[Tuple[int, str]] = []
    seen: Set[str] = set()
    for raw in urls:
        cleaned = raw.strip()
        if not cleaned:
            continue
        prefixed = (
            cleaned
            if cleaned.lower().startswith(("http://", "https://"))
            else f"https://{cleaned}"
        )
        host = _extract_host(prefixed)
        if not host or _host_matches_set(host, _NON_CRAWL_HOSTS):
            continue
        key = _normalize_url_key(prefixed)
        if key in seen:
            continue
        seen.add(key)
        priority = 1 if _host_matches_set(host, _BIOLINK_HOSTS) else 0
        ranked.append((priority, prefixed))

    ranked.sort(key=lambda item: item[0])
    return [item[1] for item in ranked]


def enrich_contacts_from_web(
    channel_id: str,
    custom_url: str,
    contacts: Dict[str, str],
    fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
    allow_youtube_about: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[Dict[str, str], bool]:
    """
    Enrich creator contacts using public YouTube `/about` links (`ytInitialData`)
    and polite homepage + `/contact` page crawling on linked creator websites.
    """
    existing_emails = (
        []
        if contacts.get("emails") in {"", "Not listed in bio/descriptions"}
        else [e.strip() for e in contacts["emails"].split(",") if e.strip()]
    )
    existing_phones = (
        []
        if contacts.get("phones") in {"", "N/A"}
        else [p.strip() for p in contacts["phones"].split(",") if p.strip()]
    )
    existing_links = (
        []
        if contacts.get("links") in {"", "N/A"}
        else [u.strip() for u in contacts["links"].split(",") if u.strip()]
    )

    emails_by_lower: Dict[str, str] = {e.lower(): e for e in existing_emails}
    phones_set: Set[str] = set(existing_phones)
    links_by_key: Dict[str, str] = {_normalize_url_key(u): u for u in existing_links}
    sources: Set[str] = set()
    if existing_emails:
        sources.add("YouTube Bio/Videos")

    about_links: List[str] = []
    rate_limited = False
    if allow_youtube_about:
        about_links, rate_limited = fetch_youtube_about_links(
            channel_id=channel_id,
            custom_url=custom_url,
            fetch_fn=fetch_fn,
            sleep_fn=sleep_fn,
        )
        for url in about_links:
            key = _normalize_url_key(url)
            if key not in links_by_key:
                links_by_key[key] = url
        sleep_fn(0.35)

    fetcher = fetch_fn or (lambda u: _default_web_fetch(u, timeout=7.0))
    crawl_queue = _rank_crawl_candidates(about_links + existing_links)[:2]
    visited_keys: Set[str] = set()
    contact_page_url = contacts.get("contact_page_url", "") or "N/A"
    found_website_email = False

    for site_url in crawl_queue:
        site_key = _normalize_url_key(site_url)
        if site_key in visited_keys:
            continue
        visited_keys.add(site_key)

        res = fetcher(site_url)
        if res is None:
            continue
        status_code, final_url, html_text = res
        if status_code >= 400 or not html_text:
            continue

        extracted = extract_contacts_from_html(html_text, final_url)
        for email in extracted["emails"]:
            if email.lower() not in emails_by_lower:
                emails_by_lower[email.lower()] = email
                found_website_email = True
        phones_set.update(extracted["phones"])

        if contact_page_url == "N/A" and extracted["contact_pages"]:
            contact_page_url = extracted["contact_pages"][0]

        # If a bio-link page (e.g. Linktree) points to a personal domain, queue it if needed
        if (
            _host_matches_set(_extract_host(final_url), _BIOLINK_HOSTS)
            and not extracted["emails"]
            and extracted["outbound_websites"]
        ):
            extra_site = extracted["outbound_websites"][0]
            if _normalize_url_key(extra_site) not in visited_keys:
                crawl_queue.append(extra_site)

        # Follow up to 1 contact/about page on the creator's site if landing page had no email
        if not extracted["emails"] and extracted["contact_pages"]:
            sub_url = extracted["contact_pages"][0]
            sub_key = _normalize_url_key(sub_url)
            if sub_key not in visited_keys:
                visited_keys.add(sub_key)
                sub_res = fetcher(sub_url)
                if sub_res is not None and sub_res[0] < 400 and sub_res[2]:
                    sub_extracted = extract_contacts_from_html(sub_res[2], sub_res[1])
                    for email in sub_extracted["emails"]:
                        if email.lower() not in emails_by_lower:
                            emails_by_lower[email.lower()] = email
                            found_website_email = True
                    phones_set.update(sub_extracted["phones"])

    if found_website_email:
        sources.add(
            "YouTube About + Website"
            if about_links and not existing_links
            else "Creator Website"
        )
    elif about_links:
        sources.add("YouTube About Links")

    sorted_emails = sorted(emails_by_lower.values(), key=str.lower)
    sorted_links = sorted(links_by_key.values(), key=lambda u: _normalize_url_key(u))[:8]
    return (
        {
            "emails": ", ".join(sorted_emails)
            if sorted_emails
            else "Not listed in bio/descriptions",
            "phones": ", ".join(sorted(phones_set)) if phones_set else "N/A",
            "links": ", ".join(sorted_links) if sorted_links else "N/A",
            "contact_page_url": contact_page_url,
            "contact_source": ", ".join(sorted(sources)) if sources else "None",
        },
        rate_limited,
    )


def extract_contact_details(
    channel_description: str,
    recent_video_descriptions: List[str],
    extra_video_descriptions: Optional[List[str]] = None,
) -> Dict[str, str]:
    """
    Extract deduplicated business emails (including `[at]` obfuscated formats),
    phone numbers, and website/social links from channel and video descriptions.
    """
    emails_by_lower: Dict[str, str] = {}
    phones: Set[str] = set()
    links_by_key: Dict[str, str] = {}

    combined_video_descs: List[str] = list(recent_video_descriptions[:15])
    if extra_video_descriptions:
        seen_descs = set(combined_video_descs)
        for desc in extra_video_descriptions[:10]:
            if desc and desc not in seen_descs:
                seen_descs.add(desc)
                combined_video_descs.append(desc)

    texts_to_scan = [channel_description] + combined_video_descs

    for idx, text in enumerate(texts_to_scan):
        if not text:
            continue

        for email in extract_emails_from_text(text):
            lower_email = email.lower()
            if lower_email not in emails_by_lower:
                emails_by_lower[lower_email] = email

        if idx <= 5:
            for phone in PHONE_PATTERN.findall(text):
                phones.add(phone.strip())

        if idx == 0:
            # Remove email addresses before matching URLs so email domains aren't captured
            text_without_emails = EMAIL_PATTERN.sub(" ", text)
            for url in URL_PATTERN.findall(text_without_emails):
                cleaned_url = url.strip(".,;:()[]")
                if "@" in cleaned_url or cleaned_url.lower().endswith(_EMAIL_ASSET_EXTENSIONS):
                    continue
                norm_key = _normalize_url_key(cleaned_url)
                existing = links_by_key.get(norm_key)
                # Prefer URLs with an explicit https:// scheme over bare domains
                if existing is None or (
                    cleaned_url.lower().startswith(("http://", "https://"))
                    and not existing.lower().startswith(("http://", "https://"))
                ):
                    links_by_key[norm_key] = cleaned_url

    sorted_emails = sorted(emails_by_lower.values(), key=str.lower)
    sorted_links = sorted(links_by_key.values(), key=lambda u: _normalize_url_key(u))[:8]

    return {
        "emails": ", ".join(sorted_emails)
        if sorted_emails
        else "Not listed in bio/descriptions",
        "phones": ", ".join(sorted(phones)) if phones else "N/A",
        "links": ", ".join(sorted_links) if sorted_links else "N/A",
        "contact_page_url": "N/A",
        "contact_source": "YouTube Bio/Videos" if sorted_emails else "None",
    }


def calculate_upload_frequency(published_dates_iso: List[str]) -> str:
    """Calculate average upload frequency from upload timestamps."""
    timestamps: List[datetime] = []
    for raw_ts in published_dates_iso:
        if not raw_ts:
            continue
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            timestamps.append(dt)
        except ValueError:
            continue

    if len(timestamps) < 2:
        return "Insufficient video history"

    timestamps.sort(reverse=True)
    total_days = (timestamps[0] - timestamps[-1]).total_seconds() / 86400.0

    if total_days <= 0:
        return "Multiple uploads same day"

    intervals = len(timestamps) - 1
    avg_days_between = total_days / intervals
    videos_per_week = 7.0 / avg_days_between

    if videos_per_week >= 1.0:
        return f"{videos_per_week:.1f} videos/week (every {avg_days_between:.1f} days)"
    videos_per_month = 30.44 / avg_days_between
    return f"{videos_per_month:.1f} videos/month (every {avg_days_between:.1f} days)"


def compute_top10_stats(videos: List[Dict[str, Any]]) -> Dict[str, int]:
    """Sort video dicts by viewCount descending and return Top 10 avg, max, min."""
    if not videos:
        return {"avg": 0, "max": 0, "min": 0}

    sorted_vids = sorted(videos, key=lambda v: v["views"], reverse=True)
    top_10_views = [v["views"] for v in sorted_vids[:10]]
    return {
        "avg": round(statistics.mean(top_10_views)),
        "max": max(top_10_views),
        "min": min(top_10_views),
    }


def extract_sponsors_from_descriptions(descriptions: List[str]) -> str:
    """Extract likely brand sponsors mentioned across video descriptions."""
    found_by_lower: Dict[str, str] = {}

    for desc in descriptions:
        if not desc:
            continue
        for pattern in SPONSOR_PATTERNS:
            for match in pattern.findall(desc):
                candidate = re.sub(r"\s+", " ", match).strip(" .,:;-|•()[]")
                words = candidate.split()
                lower_cand = candidate.lower()
                if (
                    2 <= len(candidate) <= 30
                    and len(words) <= 4
                    and lower_cand not in SPONSOR_STOPWORDS
                    and not lower_cand.startswith(("http", "www."))
                    and not any(w.lower() in {"www", "http", "https"} for w in words)
                ):
                    if lower_cand not in found_by_lower:
                        found_by_lower[lower_cand] = candidate

    if not found_by_lower:
        return "None detected in scanned descriptions"
    return ", ".join(sorted(found_by_lower.values(), key=str.lower)[:12])


def infer_main_audience_region(
    snippet: Dict[str, Any], video_texts: List[str]
) -> str:
    """Infer primary audience region from public channel and video metadata."""
    country = snippet.get("country", "")
    default_lang = (
        snippet.get("defaultLanguage")
        or snippet.get("defaultAudioLanguage")
        or ""
    ).lower()

    combined = " ".join(video_texts).lower()
    us_signals = sum(
        1
        for marker in [
            "115v",
            "230v",
            "240v",
            "seer2",
            "btu",
            "home depot",
            "lowe's",
            "usd",
            "$",
        ]
        if marker in combined
    )

    if country == "US" and (default_lang.startswith("en") or not default_lang):
        if us_signals >= 2:
            return "United States (High Confidence - US Channel + US Units/Pricing Signals)"
        return "United States (Inferred - US Channel / English)"
    if country == "US":
        return f"United States ({default_lang.upper()} audience)"
    return f"{country or 'Global / Unspecified'} (Inferred)"


def get_channel_full_analytics(
    youtube: Any,
    uploads_playlist_id: str,
    channel_name: str,
    channel_description: str,
    max_videos: Optional[int] = None,
    channel_id: str = "",
    custom_url: str = "",
    enrich_contacts: bool = False,
    allow_youtube_about: bool = True,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Fetch the creator's uploads catalog via playlistItems.list + videos.list
    and compute separated All/Long-Form benchmarks, cadence, sponsors, and contacts.
    Propagates FatalYouTubeApiError; records non-fatal batch/playlist errors clearly.
    """
    video_ids: List[str] = []
    next_page_token = None
    unit_calls = 0
    scan_errors: List[str] = []

    if not uploads_playlist_id:
        scan_errors.append("Missing uploads playlist ID on channel resource.")
    else:
        while max_videos is None or len(video_ids) < max_videos:
            page_size = 50 if max_videos is None else min(50, max_videos - len(video_ids))
            try:
                pl_response = execute_youtube_request(
                    youtube.playlistItems().list(
                        part="contentDetails",
                        playlistId=uploads_playlist_id,
                        maxResults=page_size,
                        pageToken=next_page_token,
                    ),
                    context=f"playlistItems.list for '{channel_name}' ({uploads_playlist_id})",
                )
                unit_calls += 1
            except RecoverableYouTubeApiError as err:
                logger.error("Playlist fetch error for '%s': %s", channel_name, err)
                scan_errors.append(str(err))
                break

            for item in pl_response.get("items", []):
                vid_id = item.get("contentDetails", {}).get("videoId")
                if vid_id:
                    video_ids.append(vid_id)

            next_page_token = pl_response.get("nextPageToken")
            if not next_page_token:
                break

    video_records: List[Dict[str, Any]] = []
    failed_batches = 0
    batches = chunk_list(video_ids, batch_size=50)
    for batch_idx, vid_batch in enumerate(batches, start=1):
        try:
            vid_response = execute_youtube_request(
                youtube.videos().list(
                    part="snippet,statistics,contentDetails",
                    id=",".join(vid_batch),
                    maxResults=50,
                ),
                context=f"videos.list batch {batch_idx}/{len(batches)} for '{channel_name}'",
            )
            unit_calls += 1
        except RecoverableYouTubeApiError as err:
            failed_batches += 1
            logger.error(
                "Video batch %d/%d failed for '%s': %s",
                batch_idx,
                len(batches),
                channel_name,
                err,
            )
            scan_errors.append(str(err))
            continue

        for vid in vid_response.get("items", []):
            stats = vid.get("statistics", {})
            snip = vid.get("snippet", {})
            content = vid.get("contentDetails", {})
            try:
                views = int(stats.get("viewCount", 0))
            except (ValueError, TypeError):
                views = 0

            title = html.unescape(snip.get("title", ""))
            description = html.unescape(snip.get("description", ""))
            duration_seconds = parse_iso8601_duration(content.get("duration", ""))
            short_flag = is_youtube_short(duration_seconds, title, description)

            video_records.append(
                {
                    "views": views,
                    "published_at": snip.get("publishedAt", ""),
                    "title": title,
                    "description": description,
                    "is_short": short_flag,
                }
            )

    video_records.sort(key=lambda v: v["published_at"], reverse=True)

    long_form_records = [v for v in video_records if not v["is_short"]]
    shorts_count = len(video_records) - len(long_form_records)

    recent_50 = video_records[:50]
    recent_50_long_form = long_form_records[:50]

    recent_50_top10 = compute_top10_stats(recent_50)
    recent_50_long_form_top10 = compute_top10_stats(recent_50_long_form)

    upload_frequency_all = calculate_upload_frequency(
        [v["published_at"] for v in recent_50]
    )
    upload_frequency_long_form = calculate_upload_frequency(
        [v["published_at"] for v in recent_50_long_form]
    )

    all_time_top10 = compute_top10_stats(video_records)
    all_time_long_form_top10 = compute_top10_stats(long_form_records)

    popular_sorted = sorted(video_records, key=lambda v: v["views"], reverse=True)
    top_10_popular_vids = popular_sorted[:10]

    recent_20_descriptions = [v["description"] for v in video_records[:20]]
    top_10_descriptions = [v["description"] for v in top_10_popular_vids]

    contacts = extract_contact_details(
        channel_description,
        recent_20_descriptions,
        extra_video_descriptions=top_10_descriptions,
    )
    about_rate_limited = False
    if enrich_contacts:
        check_not_stopped()
        contacts, about_rate_limited = enrich_contacts_from_web(
            channel_id=channel_id,
            custom_url=custom_url,
            contacts=contacts,
            fetch_fn=web_fetch_fn,
            allow_youtube_about=allow_youtube_about,
        )
    sponsorships = extract_sponsors_from_descriptions(
        recent_20_descriptions + top_10_descriptions
    )

    sample_texts_for_region = [
        f"{v['title']} {v['description'][:300]}" for v in top_10_popular_vids
    ]

    if not video_records and scan_errors:
        scan_status = "Failed"
    elif scan_errors or failed_batches > 0:
        scan_status = "Partial"
    else:
        scan_status = "Complete"

    return (
        {
            "videos_scanned": len(video_records),
            "long_form_videos_scanned": len(long_form_records),
            "shorts_scanned": shorts_count,
            "scan_status": scan_status,
            "scan_error_details": "; ".join(scan_errors) if scan_errors else "None",
            "upload_frequency_all": upload_frequency_all,
            "upload_frequency_long_form": upload_frequency_long_form,
            "recent_50_avg": recent_50_top10["avg"],
            "recent_50_max": recent_50_top10["max"],
            "recent_50_min": recent_50_top10["min"],
            "recent_50_long_form_avg": recent_50_long_form_top10["avg"],
            "popular_avg": all_time_top10["avg"],
            "popular_max": all_time_top10["max"],
            "popular_min": all_time_top10["min"],
            "popular_long_form_avg": all_time_long_form_top10["avg"],
            "sponsorships": sponsorships,
            "contact_emails": contacts["emails"],
            "contact_phones": contacts["phones"],
            "contact_links": contacts["links"],
            "contact_page_url": contacts.get("contact_page_url", "N/A"),
            "contact_source": contacts.get("contact_source", "None"),
            "about_rate_limited": about_rate_limited,
            "video_texts": sample_texts_for_region,
            "recent_video_titles": [v["title"] for v in video_records[:20]],
            "top_video_title": top_10_popular_vids[0]["title"]
            if top_10_popular_vids
            else "",
        },
        unit_calls,
    )


def build_creator_row(
    channel: Dict[str, Any],
    analytics: Dict[str, Any],
    analyzed_at_utc: str,
    reference_video_title: Optional[str] = None,
    niche_keywords: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Build a standardized CSV row dictionary from a channel resource and analytics."""
    channel_id = channel.get("id", "")
    snippet = channel.get("snippet", {})
    statistics_obj = channel.get("statistics", {})
    topic_details = channel.get("topicDetails", {})

    channel_name = html.unescape(snippet.get("title", "")).strip()
    country = snippet.get("country", "")
    hidden_subs = statistics_obj.get("hiddenSubscriberCount", False)
    try:
        subscribers: Any = (
            "Hidden" if hidden_subs else int(statistics_obj.get("subscriberCount", 0))
        )
    except (ValueError, TypeError):
        subscribers = "Unknown"

    try:
        total_views = int(statistics_obj.get("viewCount", 0))
    except (ValueError, TypeError):
        total_views = 0

    try:
        total_videos = int(statistics_obj.get("videoCount", 0))
    except (ValueError, TypeError):
        total_videos = 0

    raw_description = html.unescape(snippet.get("description", ""))
    clean_description = raw_description.replace("\r\n", " ").replace("\n", " ").strip()
    custom_url = snippet.get("customUrl", "").strip()
    channel_url = (
        f"https://www.youtube.com/{custom_url}"
        if custom_url
        else f"https://www.youtube.com/channel/{channel_id}"
    )

    is_tech_niche = check_is_tech_niche(
        snippet,
        topic_details,
        analytics.get("recent_video_titles", []),
        niche_keywords=niche_keywords,
    )
    audience_region = infer_main_audience_region(snippet, analytics["video_texts"])

    return {
        "Schema Version": SCHEMA_VERSION,
        "Analyzed At (UTC)": analyzed_at_utc,
        "Channel Name": channel_name,
        "Handle / Custom URL": custom_url if custom_url else "N/A",
        "Channel URL": channel_url,
        "US Creator": "Yes" if country == "US" else ("No" if country else "Unknown"),
        "Country": country if country else "N/A",
        "Subscribers": subscribers,
        "Total Views": total_views,
        "Video Count (Channel API)": total_videos,
        "Videos Scanned": analytics["videos_scanned"],
        "Long-Form Videos Scanned": analytics["long_form_videos_scanned"],
        "Shorts Scanned": analytics["shorts_scanned"],
        "Scan Status": analytics["scan_status"],
        "Scan Error Details": analytics["scan_error_details"],
        "Avg Upload Frequency (All)": analytics["upload_frequency_all"],
        "Avg Upload Frequency (Long-Form)": analytics["upload_frequency_long_form"],
        "Recent 50 - Top 10 Average Views": analytics["recent_50_avg"],
        "Recent 50 - Highest Views (Top 10)": analytics["recent_50_max"],
        "Recent 50 - Lowest Views (Top 10)": analytics["recent_50_min"],
        "Recent 50 Long-Form - Top 10 Average Views": analytics["recent_50_long_form_avg"],
        "Popular Top 10 Average Views": analytics["popular_avg"],
        "Popular - Highest Views (Top 10)": analytics["popular_max"],
        "Popular - Lowest Views (Top 10)": analytics["popular_min"],
        "Popular Long-Form - Top 10 Average Views": analytics["popular_long_form_avg"],
        "Sponsorship": analytics["sponsorships"],
        "Contact Emails": analytics["contact_emails"],
        "Contact Phones": analytics["contact_phones"],
        "Website / Social Links": analytics["contact_links"],
        "Contact Page URL": analytics.get("contact_page_url", "N/A"),
        "Contact Source": analytics.get("contact_source", "None"),
        "Main Audience Region": audience_region,
        "Is Tech Niche": is_tech_niche,
        "Reference Video Title": reference_video_title
        if reference_video_title is not None
        else analytics["top_video_title"],
        "Channel Description": clean_description,
    }


def sanitize_csv_cell(value: Any) -> Any:
    """
    Neutralize spreadsheet formula-injection payloads by prefixing untrusted text
    values starting with `=`, `+`, `-`, `@`, `\t`, or `\r` with a single quote.
    """
    if not isinstance(value, str) or not value:
        return value
    if value.startswith(CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def export_to_csv(creators: List[Dict[str, Any]], filepath: Path) -> None:
    """Write creator rows to a brand-new CSV file (never overwriting existing files)."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    sanitized_rows = [
        {key: sanitize_csv_cell(row.get(key, "")) for key in CSV_FIELDNAMES}
        for row in creators
    ]

    try:
        with open(filepath, mode="x", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(sanitized_rows)
    except FileExistsError as exc:
        raise OutputWriteError(
            f"Refusing to overwrite existing output file '{filepath}'."
        ) from exc
    except OSError as exc:
        raise OutputWriteError(
            f"Failed to write CSV output to '{filepath}': {exc}"
        ) from exc


def export_audit_report(
    audit: RunAudit, config_snapshot: Dict[str, Any], filepath: Path
) -> None:
    """Write a companion plain-text (.txt) audit report with run metadata, errors, and skipped items."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    finished_at_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    total_requests = audit.search_calls + audit.general_unit_calls

    lines: List[str] = [
        "=" * 70,
        "YOUTUBE CREATOR SCRAPER - RUN AUDIT REPORT",
        "=" * 70,
        f"Schema Version   : {SCHEMA_VERSION}",
        f"Script           : {audit.script_name}",
        f"Started (UTC)    : {audit.started_at_utc}",
        f"Finished (UTC)   : {finished_at_utc}",
        f"Output CSV       : {audit.output_csv}",
        "",
        "-" * 70,
        "CONFIGURATION",
        "-" * 70,
    ]
    for key, val in config_snapshot.items():
        lines.append(f"  {key}: {val}")

    lines.extend(
        [
            "",
            "-" * 70,
            "QUOTA CONSUMPTION",
            "-" * 70,
            f"  search.list calls      : {audit.search_calls}",
            f"  General endpoint units : {audit.general_unit_calls}",
            f"  Total API requests     : {total_requests}",
            "",
            "-" * 70,
            "SUMMARY",
            "-" * 70,
            f"  Unresolved inputs : {len(audit.unresolved_inputs)}",
            f"  Skipped channels  : {len(audit.skipped_channels)}",
            f"  Errors recorded   : {len(audit.errors)}",
            "",
            "-" * 70,
            "UNRESOLVED INPUTS",
            "-" * 70,
        ]
    )
    if audit.unresolved_inputs:
        for idx, item in enumerate(audit.unresolved_inputs, start=1):
            lines.append(f"  {idx}. {item.get('input', '')} -> {item.get('reason', '')}")
    else:
        lines.append("  None")

    lines.extend(["", "-" * 70, "SKIPPED CHANNELS", "-" * 70])
    if audit.skipped_channels:
        for idx, item in enumerate(audit.skipped_channels, start=1):
            lines.append(
                f"  {idx}. {item.get('channel_name', '')} ({item.get('channel_id', '')}) "
                f"-> {item.get('reason', '')}"
            )
    else:
        lines.append("  None")

    lines.extend(["", "-" * 70, "ERRORS RECORDED", "-" * 70])
    if audit.errors:
        for idx, item in enumerate(audit.errors, start=1):
            lines.append(
                f"  {idx}. [{item.get('timestamp_utc', '')}] stage={item.get('stage', '')} "
                f"target={item.get('target', '')} -> {item.get('message', '')}"
            )
    else:
        lines.append("  None")

    lines.append("=" * 70)
    report_text = "\n".join(lines) + "\n"

    try:
        with open(filepath, mode="x", encoding="utf-8") as f:
            f.write(report_text)
    except FileExistsError as exc:
        raise OutputWriteError(
            f"Refusing to overwrite existing audit file '{filepath}'."
        ) from exc
    except OSError as exc:
        raise OutputWriteError(
            f"Failed to write audit report to '{filepath}': {exc}"
        ) from exc


def generate_job_id(mode: str) -> str:
    """Create a unique, filesystem-safe identifier for a resumable extraction job."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    clean_mode = "channels" if mode == "channels" else "keywords"
    return f"{clean_mode}_{stamp}"


def configure_persistent_file_logging(log_dir: Optional[Path] = None) -> Optional[Path]:
    """
    Attach a StreamHandler (when stderr exists) and a persistent daily log file
    to the `youtube_scraper` logger so terminal output and log files stay in sync.
    """
    root_logger = logging.getLogger("youtube_scraper")
    root_logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")

    if (
        sys.stderr is not None
        and not logging.getLogger().handlers
        and not any(type(h) is logging.StreamHandler for h in root_logger.handlers)
    ):
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(fmt)
        root_logger.addHandler(stream_handler)

    target_dir = Path(log_dir) if log_dir is not None else (DEFAULT_STATE_DIR / "logs")
    stamp = datetime.now().strftime("%Y%m%d")
    log_path = target_dir / f"youtube_scraper_{stamp}.log"
    for candidate_dir in (target_dir, Path.cwd() / "logs"):
        try:
            candidate_dir.mkdir(parents=True, exist_ok=True)
            log_path = candidate_dir / f"youtube_scraper_{stamp}.log"
            existing = [
                h
                for h in root_logger.handlers
                if isinstance(h, logging.FileHandler)
                and getattr(h, "baseFilename", "") == str(log_path.resolve())
            ]
            if not existing:
                fh = logging.FileHandler(log_path, encoding="utf-8")
                fh.setFormatter(
                    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
                )
                root_logger.addHandler(fh)
            return log_path
        except OSError:
            continue
    return None


def write_error_log(
    output_dir: Optional[Path],
    base_name: str,
    summary: str,
    exc: Optional[BaseException] = None,
    extra_details: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """
    Persist a human-readable error log file (never overwriting existing files).
    Tries `output_dir` first, then falls back to `~/.youtube_creator_finder/logs`.
    """
    safe_stem = INVALID_FILENAME_CHARS.sub("_", (base_name or "error_run").strip()).strip(" .") or "error_run"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    lines: List[str] = [
        "=" * 70,
        "YOUTUBE CREATOR SCRAPER - ERROR REPORT",
        "=" * 70,
        f"Timestamp (UTC) : {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"Summary         : {summary}",
        "",
    ]
    if extra_details:
        lines.append("-" * 70)
        lines.append("CONTEXT")
        lines.append("-" * 70)
        for k, v in extra_details.items():
            lines.append(f"  {k}: {v}")
        lines.append("")

    if exc is not None:
        lines.append("-" * 70)
        lines.append("EXCEPTION TRACEBACK")
        lines.append("-" * 70)
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        lines.append(tb.rstrip())
        lines.append("")

    content = "\n".join(lines) + "\n"
    candidate_dirs = []
    if output_dir is not None:
        candidate_dirs.append(Path(output_dir))
    candidate_dirs.append(DEFAULT_STATE_DIR / "logs")
    candidate_dirs.append(Path.cwd() / "logs")

    for directory in candidate_dirs:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            candidate = directory / f"{safe_stem}_{stamp}_error.log"
            counter = 1
            while candidate.exists():
                candidate = directory / f"{safe_stem}_{stamp}_{counter}_error.log"
                counter += 1
            candidate.write_text(content, encoding="utf-8")
            return candidate
        except OSError:
            continue
    return None


def finalize_resumable_job(
    state: Dict[str, Any],
    audit: RunAudit,
    config_snapshot: Dict[str, Any],
    output_csv: Path,
    audit_path: Optional[Path],
    checkpoint_store: Optional[Any],
    paused_reason: Optional[str] = None,
    paused_status: str = "paused_quota",
    error_exc: Optional[BaseException] = None,
    csv_exporter: Callable[[List[Dict[str, Any]], Path], None] = export_to_csv,
    sort_rows_fn: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    Export accumulated creators to CSV (never overwriting), persist or remove the
    checkpoint based on completion status, write an error log when errors occur,
    and return a standardized run summary.
    """
    creators: List[Dict[str, Any]] = list(state.get("analyzed_creators", []))
    if sort_rows_fn is not None:
        creators = sort_rows_fn(creators)
    else:
        creators.sort(
            key=lambda c: c["Subscribers"] if isinstance(c["Subscribers"], int) else -1,
            reverse=True,
        )
    state["analyzed_creators"] = creators

    exported_csv: Optional[Path] = None
    exported_audit: Optional[Path] = None
    if creators or paused_reason is None:
        audit.output_csv = str(output_csv.resolve())
        audit.audit_file = str(audit_path.resolve()) if audit_path is not None else ""
        csv_exporter(creators, output_csv)
        exported_csv = output_csv
        if audit_path is not None:
            export_audit_report(audit, config_snapshot, audit_path)
            exported_audit = audit_path
        state["last_csv_path"] = str(output_csv.resolve())

    error_log_path: Optional[Path] = None
    if paused_status == "paused_error" or error_exc is not None or audit.errors:
        error_log_path = write_error_log(
            output_dir=output_csv.parent,
            base_name=state.get("base_output_name") or output_csv.stem,
            summary=paused_reason or f"Run completed with {len(audit.errors)} error(s).",
            exc=error_exc,
            extra_details={
                "job_id": state.get("job_id", ""),
                "mode": state.get("mode", ""),
                "status": paused_status if paused_reason is not None else "completed",
                "completed_count": state.get("completed_count", len(creators)),
                "remaining_count": state.get("remaining_count", 0),
                "creators_exported": len(creators),
                "partial_csv_path": str(exported_csv) if exported_csv else state.get("last_csv_path", ""),
                "recorded_errors": len(audit.errors),
            },
        )

    if paused_reason is not None:
        state["status"] = paused_status
        state["stop_reason"] = paused_reason
        if checkpoint_store is not None:
            checkpoint_store.save(state)
        checkpoint_id: Optional[str] = str(state["job_id"])
    else:
        state["status"] = "completed"
        state["stop_reason"] = ""
        if checkpoint_store is not None:
            checkpoint_store.delete(str(state["job_id"]))
        checkpoint_id = None

    return {
        "status": state["status"],
        "stop_reason": state.get("stop_reason", ""),
        "checkpoint_id": checkpoint_id,
        "csv_path": exported_csv,
        "last_csv_path": state.get("last_csv_path", ""),
        "audit_path": exported_audit,
        "error_log_path": error_log_path,
        "creators": creators,
        "skipped_count": len(audit.skipped_channels),
        "unresolved_count": len(audit.unresolved_inputs),
        "unresolved_samples": audit.unresolved_inputs[:3],
        "error_count": len(audit.errors),
        "search_calls": audit.search_calls,
        "unit_calls": audit.general_unit_calls,
        "completed_count": int(state.get("completed_count", len(creators))),
        "remaining_count": int(state.get("remaining_count", 0)),
    }


def run_with_auto_key_cycling(
    state: Dict[str, Any],
    run_once_fn: Callable[[str, Dict[str, Any], Path, Optional[Path]], Dict[str, Any]],
    initial_api_key: str,
    output_dir: Path,
    base_output_name: str,
    include_audit: bool,
    quota_tracker: Optional[QuotaTracker] = None,
    key_store: Optional[ApiKeyStore] = None,
    auto_cycle_keys: bool = False,
    initial_output_csv: Optional[Path] = None,
    initial_audit_path: Optional[Path] = None,
    on_key_switched: Optional[Callable[[str, str, QuotaSnapshot], None]] = None,
) -> Dict[str, Any]:
    """
    Execute a resumable job, optionally cycling through saved API key profiles
    whenever the active key hits its daily quota limit.
    """
    candidates: List[Tuple[str, str]] = [("Active Key", initial_api_key)]
    seen_fps: Set[str] = {fingerprint_api_key(initial_api_key)}

    if auto_cycle_keys and key_store is not None:
        try:
            for profile in key_store.list_profiles():
                try:
                    k = key_store.get_api_key(profile.name)
                except ApiKeyStoreError:
                    continue
                fp = fingerprint_api_key(k)
                if fp and fp not in seen_fps:
                    seen_fps.add(fp)
                    candidates.append((profile.name, k))
        except ApiKeyStoreError:
            pass

    def _key_has_quota(key_val: str) -> bool:
        if quota_tracker is None:
            return True
        if state.get("mode") == "keywords":
            snap = quota_tracker.get_snapshot(key_val)
            # Need search bucket if search slots remain; always need general bucket
            cfg_queries = state.get("config", {}).get("queries", [])
            cfg_langs = state.get("config", {}).get("languages") or [None]
            completed_slots = set(state.get("completed_query_langs", []))
            search_left = any(
                f"{q}||{lang or 'any'}" not in completed_slots
                for q in cfg_queries
                for lang in cfg_langs
            )
            if search_left and not quota_tracker.can_consume(key_val, bucket="search", units=1):
                return False
        return quota_tracker.can_consume(key_val, bucket="general", units=1)

    tried_fps: Set[str] = set()
    cycled_profiles: List[str] = []
    pass_idx = 0

    current_label, current_key = candidates[0]
    if auto_cycle_keys and not _key_has_quota(current_key):
        for cand_label, cand_key in candidates[1:]:
            if _key_has_quota(cand_key):
                tried_fps.add(fingerprint_api_key(current_key))
                current_label, current_key = cand_label, cand_key
                cycled_profiles.append(cand_label)
                logger.warning(
                    "Selected API key is out of quota; auto-switching to saved profile '%s'.",
                    cand_label,
                )
                if key_store is not None and cand_label != "Active Key":
                    try:
                        key_store.set_active_profile(cand_label)
                    except ApiKeyStoreError:
                        pass
                if on_key_switched is not None and quota_tracker is not None:
                    on_key_switched(cand_label, cand_key, quota_tracker.get_snapshot(cand_key))
                break

    while True:
        pass_idx += 1
        tried_fps.add(fingerprint_api_key(current_key))

        if (
            pass_idx == 1
            and initial_output_csv is not None
            and not initial_output_csv.exists()
        ):
            csv_path = initial_output_csv
            audit_path = initial_audit_path
        else:
            csv_path, audit_path = resolve_output_paths(
                output_dir=str(output_dir),
                output_name=base_output_name,
                input_fn=lambda _: "",
                include_audit=include_audit,
            )

        summary = run_once_fn(current_key, state, csv_path, audit_path)
        if summary.get("status") != "paused_quota" or not auto_cycle_keys:
            summary["cycled_profiles"] = cycled_profiles
            summary["last_api_key"] = current_key
            return summary

        next_candidate: Optional[Tuple[str, str]] = None
        for cand_label, cand_key in candidates:
            fp = fingerprint_api_key(cand_key)
            if fp in tried_fps:
                continue
            if _key_has_quota(cand_key):
                next_candidate = (cand_label, cand_key)
                break

        if next_candidate is None:
            summary["cycled_profiles"] = cycled_profiles
            summary["last_api_key"] = current_key
            return summary

        next_label, next_key = next_candidate
        cycled_profiles.append(next_label)
        logger.warning(
            "Quota reached on '%s' — cycling automatically to '%s' and continuing from checkpoint...",
            current_label,
            next_label,
        )
        if key_store is not None and next_label != "Active Key":
            try:
                key_store.set_active_profile(next_label)
            except ApiKeyStoreError:
                pass
        if on_key_switched is not None and quota_tracker is not None:
            on_key_switched(next_label, next_key, quota_tracker.get_snapshot(next_key))
        current_label, current_key = next_label, next_key
