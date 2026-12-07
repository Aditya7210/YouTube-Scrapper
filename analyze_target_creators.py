"""Analyze any user-provided list of YouTube channels directly without using search quota."""

from __future__ import annotations

import argparse
import html
import logging
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse

from api_key_store import ApiKeyStore
from run_state import CheckpointStore, QuotaTracker
from yt_scraper_core import (
    ConfigError,
    QuotaExhaustedError,
    RecoverableYouTubeApiError,
    RunAudit,
    ScraperError,
    StopRequestedError,
    build_creator_row,
    build_youtube_client,
    check_not_stopped,
    chunk_list,
    configure_logging,
    configure_persistent_file_logging,
    execute_youtube_request,
    export_audit_report,
    export_to_csv,
    finalize_resumable_job,
    generate_job_id,
    get_channel_full_analytics,
    quota_runtime_scope,
    resolve_api_key,
    resolve_output_paths,
    run_with_auto_key_cycling,
)

logger = logging.getLogger("youtube_scraper.targeted")

DEFAULT_MIN_SUBSCRIBERS = 10_000
DEFAULT_MAX_SUBSCRIBERS = 500_000
DEFAULT_TARGET_COUNTRY = "US"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Analyze user-provided YouTube channels by handle, URL, or channel ID."
    )
    parser.add_argument(
        "--api-key",
        help="YouTube Data API v3 key (or set YOUTUBE_API_KEY, or enter when prompted).",
    )
    parser.add_argument(
        "--api-profile",
        help="Name of a saved API key profile stored in the OS credential vault.",
    )
    parser.add_argument(
        "--output-dir",
        help="Destination folder for the generated CSV (and optional audit report).",
    )
    parser.add_argument(
        "--output-name",
        help="Name for this run's new output file (timestamp is added automatically).",
    )
    parser.add_argument(
        "--audit-report",
        action="store_true",
        help="Generate an optional companion _audit.txt report alongside the CSV.",
    )
    parser.add_argument(
        "--channels",
        nargs="+",
        default=None,
        help="One or more channel @handles, full URLs, or UC... channel IDs to scrape.",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Optional text file with channel handles/URLs/IDs (one per line).",
    )
    parser.add_argument(
        "--niche-keywords",
        nargs="+",
        default=None,
        help="Optional keywords used to flag 'Is Tech Niche'.",
    )
    parser.add_argument(
        "--apply-filters",
        action="store_true",
        help="Filter out channels that don't match --country / --min-subs / --max-subs.",
    )
    parser.add_argument(
        "--min-subs",
        type=int,
        default=DEFAULT_MIN_SUBSCRIBERS,
        help="Minimum subscriber count when --apply-filters is enabled (default: 10000).",
    )
    parser.add_argument(
        "--max-subs",
        type=int,
        default=DEFAULT_MAX_SUBSCRIBERS,
        help="Maximum subscriber count when --apply-filters is enabled (default: 500000).",
    )
    parser.add_argument(
        "--country",
        default=DEFAULT_TARGET_COUNTRY,
        help="Target country code when --apply-filters is enabled (default: US).",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=None,
        help="Optional cap on videos scanned per channel (default: scan all).",
    )
    parser.add_argument(
        "--enrich-contacts",
        action="store_true",
        help="Fetch public YouTube /about links and crawl creator websites for contact emails.",
    )
    parser.add_argument(
        "--resume",
        default=None,
        help="Resume a previously paused job by checkpoint ID or JSON file path.",
    )
    parser.add_argument(
        "--auto-cycle-keys",
        action="store_true",
        help="Automatically switch to the next saved API key profile if quota runs out.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


_MARKDOWN_LINK_RE = re.compile(r"^\[([^\]]+)\]\(([^)]+)\)$")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}
_NON_CHANNEL_PATHS = {
    "watch",
    "shorts",
    "playlist",
    "results",
    "feed",
    "hashtag",
    "channel",
    "user",
    "c",
    "live",
    "clip",
    "post",
}
_IGNORED_HEADER_VALUES = {
    "youtube handle",
    "youtube handles",
    "youtube channel",
    "youtube channels",
    "youtube url",
    "youtube urls",
    "channel handle",
    "channel handles",
    "channel url",
    "channel urls",
    "channel id",
    "channel ids",
    "handle",
    "handles",
    "channel",
    "channels",
    "url",
    "urls",
}


def _is_youtube_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.lower().rstrip(".")
    return host in _YOUTUBE_HOSTS or any(
        host.endswith(f".{domain}") for domain in _YOUTUBE_HOSTS
    )


def parse_channel_identifier(raw_input: str) -> Tuple[str, str]:
    """
    Parse a user-supplied channel handle, URL, Markdown link, or ID into a lookup type
    and clean value.
    Returns: (lookup_type, value) where lookup_type is 'id', 'handle', 'username', or 'invalid'.
    """
    cleaned = unquote(raw_input.strip())
    if not cleaned:
        return ("invalid", "")

    if cleaned.startswith("<") and cleaned.endswith(">") and len(cleaned) > 2:
        cleaned = cleaned[1:-1].strip()

    md_match = _MARKDOWN_LINK_RE.match(cleaned)
    if md_match:
        label, url = md_match.group(1).strip(), md_match.group(2).strip()
        url_kind, url_val = parse_channel_identifier(url)
        if url_kind != "invalid":
            return (url_kind, url_val)
        return parse_channel_identifier(label)

    looks_like_url = cleaned.startswith(
        ("http://", "https://", "www.", "youtube.com", "m.youtube.com", "music.youtube.com")
    ) or "://" in cleaned
    if looks_like_url:
        if "://" not in cleaned:
            cleaned = "https://" + cleaned
        parsed = urlparse(cleaned)
        if not _is_youtube_host(parsed.hostname):
            return ("invalid", "")

        path_parts = [unquote(p) for p in parsed.path.split("/") if p]
        if not path_parts:
            return ("invalid", "")

        first = path_parts[0]
        if first.startswith("@"):
            if len(first) <= 1 or any(c.isspace() for c in first):
                return ("invalid", "")
            return ("handle", first)
        if first == "channel" and len(path_parts) >= 2:
            ch_id = path_parts[1]
            if not ch_id or any(c.isspace() for c in ch_id):
                return ("invalid", "")
            return ("id", ch_id)
        if first == "user" and len(path_parts) >= 2:
            username = path_parts[1]
            return ("username", username) if username else ("invalid", "")
        if first == "c" and len(path_parts) >= 2:
            custom_name = path_parts[1]
            return ("handle", f"@{custom_name}") if custom_name else ("invalid", "")
        if first.lower() in _NON_CHANNEL_PATHS:
            return ("invalid", "")
        return ("handle", f"@{first}")

    if _CHANNEL_ID_RE.match(cleaned):
        return ("id", cleaned)

    if any(c.isspace() for c in cleaned):
        return ("invalid", "")

    if not cleaned.startswith("@") and cleaned.lower() in _IGNORED_HEADER_VALUES:
        return ("invalid", "")

    handle = cleaned if cleaned.startswith("@") else f"@{cleaned}"
    if len(handle) <= 1 or any(ch in handle for ch in "[]()/?\\"):
        return ("invalid", "")
    return ("handle", handle)


def _looks_like_explicit_token(token: str) -> bool:
    return (
        token.startswith(("@", "http://", "https://", "www.", "youtube.com", "m.youtube.com", "["))
        or bool(_CHANNEL_ID_RE.match(token))
    )


def _pick_best_row_entry(cells: List[str]) -> Optional[str]:
    """Select the strongest YouTube identifier from a tab-separated spreadsheet row."""
    best_id: Optional[str] = None
    best_other: Optional[str] = None
    for cell in cells:
        kind, _ = parse_channel_identifier(cell)
        if kind == "id":
            best_id = cell
            break
        if kind in {"handle", "username"} and best_other is None:
            best_other = cell
    if best_id is not None:
        return best_id
    if best_other is not None:
        return best_other
    for cell in cells:
        if cell.lower() not in _IGNORED_HEADER_VALUES:
            return cell
    return None


def extract_channel_entries(raw_text: str) -> List[str]:
    """
    Extract channel handles, URLs, Markdown links, and UC... IDs from pasted text or files.
    Ignores blank lines, `#` comments, and common table headers; handles spreadsheet tabs.
    """
    entries: List[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.lower() in _IGNORED_HEADER_VALUES:
            continue

        if "\t" in stripped:
            cells = [c.strip() for c in stripped.split("\t") if c.strip()]
            if not cells:
                continue
            if all(c.lower() in _IGNORED_HEADER_VALUES for c in cells):
                continue
            chosen = _pick_best_row_entry(cells)
            if chosen:
                entries.append(chosen)
            continue

        for part in stripped.split(","):
            item = part.strip()
            if not item or item.lower() in _IGNORED_HEADER_VALUES:
                continue
            if " " in item and not _MARKDOWN_LINK_RE.match(item):
                tokens = [tok.strip() for tok in item.split() if tok.strip()]
                if tokens and all(
                    _looks_like_explicit_token(tok)
                    and parse_channel_identifier(tok)[0] != "invalid"
                    for tok in tokens
                ):
                    entries.extend(tokens)
                    continue
            entries.append(item)
    return entries


def _read_channel_file(filepath: Path) -> List[str]:
    if not filepath.exists():
        raise ConfigError(f"Configured input file does not exist: '{filepath}'")
    try:
        content = filepath.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed reading input file '{filepath}': {exc}") from exc
    return extract_channel_entries(content)


def resolve_channel_inputs(
    cli_channels: Optional[List[str]],
    input_file: Optional[Path],
    input_fn: Callable[[str], str] = input,
) -> List[str]:
    """
    Collect target channels strictly from user-provided `--channels`, `--input-file`,
    or an interactive prompt. No hardcoded channel list is forced into output.
    """
    combined: List[str] = []
    if cli_channels:
        combined.extend(c.strip() for c in cli_channels if c.strip())

    if input_file is not None:
        combined.extend(_read_channel_file(input_file))

    if not combined:
        is_tty = sys.stdin is not None and sys.stdin.isatty()
        if input_fn is not input or is_tty:
            raw = ""
            while not raw:
                raw = input_fn(
                    "Enter YouTube channel handles/URLs/IDs (comma-separated) or path to a .txt file: "
                ).strip()
                if not raw:
                    print("At least one channel handle, URL, ID, or file path is required.")

            maybe_path = Path(raw).expanduser()
            if maybe_path.is_file():
                combined.extend(_read_channel_file(maybe_path))
            else:
                combined.extend(part.strip() for part in raw.split(",") if part.strip())
        else:
            raise ConfigError(
                "No target channels provided. Pass `--channels @handle1 @handle2`, "
                "`--input-file <PATH>`, or run interactively to enter channels."
            )

    if not combined:
        raise ConfigError("No valid target channels found in the provided input.")
    return combined


def resolve_target_channels(
    youtube: Any, raw_inputs: List[str], audit: RunAudit
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Resolve handles, URLs, and IDs into YouTube channel resources via channels.list.
    Propagates FatalYouTubeApiError; records unresolved/failed items in `audit`.
    """
    unit_calls = 0
    direct_ids: List[str] = []
    handles: List[str] = []
    usernames: List[str] = []

    for item in raw_inputs:
        kind, val = parse_channel_identifier(item)
        if kind == "invalid":
            logger.warning("Invalid channel identifier skipped: '%s'", item)
            audit.unresolved_inputs.append(
                {"input": item, "reason": "Could not parse valid handle, URL, or channel ID"}
            )
        elif kind == "id" and val not in direct_ids:
            direct_ids.append(val)
        elif kind == "handle" and val.lower() not in {h.lower() for h in handles}:
            handles.append(val)
        elif kind == "username" and val.lower() not in {u.lower() for u in usernames}:
            usernames.append(val)

    resolved_channels_by_id: Dict[str, Dict[str, Any]] = {}

    for batch_idx, id_batch in enumerate(chunk_list(direct_ids, batch_size=50), start=1):
        try:
            resp = execute_youtube_request(
                youtube.channels().list(
                    part="snippet,statistics,topicDetails,contentDetails",
                    id=",".join(id_batch),
                    maxResults=50,
                ),
                context=f"channels.list ID batch {batch_idx}",
            )
            unit_calls += 1
            returned_ids = set()
            for ch in resp.get("items", []):
                resolved_channels_by_id[ch["id"]] = ch
                returned_ids.add(ch["id"])
            for requested_id in id_batch:
                if requested_id not in returned_ids:
                    audit.unresolved_inputs.append(
                        {"input": requested_id, "reason": "Channel ID not found on YouTube"}
                    )
        except RecoverableYouTubeApiError as err:
            logger.error("Failed resolving ID batch %d: %s", batch_idx, err)
            audit.record_error("resolve_id_batch", ",".join(id_batch), str(err))

    for handle in handles:
        logger.info("[Resolve] Looking up handle: %s...", handle)
        try:
            resp = execute_youtube_request(
                youtube.channels().list(
                    part="snippet,statistics,topicDetails,contentDetails",
                    forHandle=handle,
                ),
                context=f"channels.list forHandle='{handle}'",
            )
            unit_calls += 1
            items = resp.get("items", [])
            if items:
                ch = items[0]
                resolved_channels_by_id[ch["id"]] = ch
            else:
                logger.warning("No channel found for handle '%s'.", handle)
                audit.unresolved_inputs.append(
                    {"input": handle, "reason": "Handle returned 0 channels from YouTube API"}
                )
        except RecoverableYouTubeApiError as err:
            logger.error("Failed resolving handle '%s': %s", handle, err)
            audit.record_error("resolve_handle", handle, str(err))
            audit.unresolved_inputs.append({"input": handle, "reason": str(err)})

    for username in usernames:
        logger.info("[Resolve] Looking up legacy username: %s...", username)
        try:
            resp = execute_youtube_request(
                youtube.channels().list(
                    part="snippet,statistics,topicDetails,contentDetails",
                    forUsername=username,
                ),
                context=f"channels.list forUsername='{username}'",
            )
            unit_calls += 1
            items = resp.get("items", [])
            if items:
                ch = items[0]
                resolved_channels_by_id[ch["id"]] = ch
            else:
                logger.warning("No channel found for username '%s'.", username)
                audit.unresolved_inputs.append(
                    {"input": username, "reason": "Legacy username returned 0 channels"}
                )
        except RecoverableYouTubeApiError as err:
            logger.error("Failed resolving username '%s': %s", username, err)
            audit.record_error("resolve_username", username, str(err))
            audit.unresolved_inputs.append({"input": username, "reason": str(err)})

    return list(resolved_channels_by_id.values()), unit_calls


def analyze_channels(
    youtube: Any,
    channels: List[Dict[str, Any]],
    apply_filters: bool,
    target_country: str,
    min_subscribers: int,
    max_subscribers: int,
    max_videos_per_channel: Optional[int],
    audit: RunAudit,
    niche_keywords: Optional[Set[str]] = None,
    enrich_contacts: bool = False,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Process resolved channel resources and build enriched creator rows."""
    analyzed_creators: List[Dict[str, Any]] = []
    unit_calls = 0
    allow_youtube_about = True

    for channel in channels:
        snippet = channel.get("snippet", {})
        statistics_obj = channel.get("statistics", {})
        content_details = channel.get("contentDetails", {})

        channel_name = html.unescape(snippet.get("title", "")).strip()
        country = snippet.get("country", "")
        hidden_subs = statistics_obj.get("hiddenSubscriberCount", False)

        try:
            subscribers = int(statistics_obj.get("subscriberCount", 0))
        except (ValueError, TypeError):
            subscribers = 0

        if apply_filters:
            if (
                (target_country and country != target_country)
                or hidden_subs
                or not (min_subscribers <= subscribers <= max_subscribers)
            ):
                reason = (
                    f"Country={country or 'N/A'}, HiddenSubs={hidden_subs}, Subs={subscribers}"
                )
                logger.info("Skipping %s (%s) due to filter.", channel_name, reason)
                audit.skipped_channels.append(
                    {
                        "channel_id": channel.get("id", ""),
                        "channel_name": channel_name,
                        "reason": reason,
                    }
                )
                continue

        total_videos = int(statistics_obj.get("videoCount", 0))
        raw_description = html.unescape(snippet.get("description", ""))

        logger.info("  -> Analyzing %d videos + contacts: %s...", total_videos, channel_name)

        uploads_playlist_id = (
            content_details.get("relatedPlaylists", {}).get("uploads", "")
        )
        analytics, enrich_calls = get_channel_full_analytics(
            youtube=youtube,
            uploads_playlist_id=uploads_playlist_id,
            channel_name=channel_name,
            channel_description=raw_description,
            max_videos=max_videos_per_channel,
            channel_id=channel.get("id", ""),
            custom_url=snippet.get("customUrl", ""),
            enrich_contacts=enrich_contacts,
            allow_youtube_about=allow_youtube_about,
            web_fetch_fn=web_fetch_fn,
        )
        if analytics.get("about_rate_limited"):
            allow_youtube_about = False
        unit_calls += enrich_calls

        if analytics["scan_status"] != "Complete":
            audit.record_error(
                "channel_analytics",
                channel_name,
                analytics["scan_error_details"],
            )

        analyzed_creators.append(
            build_creator_row(
                channel=channel,
                analytics=analytics,
                analyzed_at_utc=audit.started_at_utc,
                niche_keywords=niche_keywords,
            )
        )

    analyzed_creators.sort(
        key=lambda c: c["Subscribers"] if isinstance(c["Subscribers"], int) else -1,
        reverse=True,
    )
    return analyzed_creators, unit_calls


def build_targeted_initial_state(
    raw_inputs: List[str],
    output_dir: str,
    base_output_name: str,
    include_audit: bool,
    apply_filters: bool,
    country: str,
    min_subs: int,
    max_subs: int,
    max_videos: Optional[int],
    niche_keywords: Optional[Set[str]],
    enrich_contacts: bool,
) -> Dict[str, Any]:
    """Create an initial checkpoint state dictionary for a targeted channel audit job."""
    deduped_inputs: List[str] = []
    seen_lower: Set[str] = set()
    for item in raw_inputs:
        key = item.strip().lower()
        if key and key not in seen_lower:
            seen_lower.add(key)
            deduped_inputs.append(item.strip())

    return {
        "job_id": generate_job_id("channels"),
        "mode": "channels",
        "label": base_output_name,
        "status": "running",
        "stop_reason": "",
        "output_dir": str(output_dir),
        "base_output_name": base_output_name,
        "include_audit": bool(include_audit),
        "last_csv_path": "",
        "config": {
            "apply_filters": bool(apply_filters),
            "country": country,
            "min_subs": min_subs,
            "max_subs": max_subs,
            "max_videos": max_videos,
            "niche_keywords": sorted(niche_keywords) if niche_keywords else None,
            "enrich_contacts": bool(enrich_contacts),
        },
        "total_inputs": len(deduped_inputs),
        "pending_inputs": deduped_inputs,
        "pending_channels": [],
        "completed_channel_ids": [],
        "analyzed_creators": [],
        "unresolved_inputs": [],
        "skipped_channels": [],
        "errors": [],
        "general_unit_calls": 0,
        "completed_count": 0,
        "remaining_count": len(deduped_inputs),
    }


def _evaluate_and_enrich_channel(
    youtube: Any,
    channel: Dict[str, Any],
    cfg: Dict[str, Any],
    audit: RunAudit,
    allow_youtube_about: bool,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
) -> Tuple[Optional[Dict[str, Any]], bool, int]:
    """Filter or analyze one resolved channel resource. Returns (row_or_none, about_limited, units)."""
    snippet = channel.get("snippet", {})
    statistics_obj = channel.get("statistics", {})
    content_details = channel.get("contentDetails", {})

    channel_name = html.unescape(snippet.get("title", "")).strip()
    country = snippet.get("country", "")
    hidden_subs = statistics_obj.get("hiddenSubscriberCount", False)
    try:
        subscribers = int(statistics_obj.get("subscriberCount", 0))
    except (ValueError, TypeError):
        subscribers = 0

    if cfg.get("apply_filters"):
        target_country = str(cfg.get("country") or "")
        min_subs = int(cfg.get("min_subs") or 0)
        max_subs = int(cfg.get("max_subs") or 0)
        if (
            (target_country and country != target_country)
            or hidden_subs
            or not (min_subs <= subscribers <= max_subs)
        ):
            reason = (
                f"Country={country or 'N/A'}, HiddenSubs={hidden_subs}, Subs={subscribers}"
            )
            logger.info("Skipping %s (%s) due to filter.", channel_name, reason)
            audit.skipped_channels.append(
                {
                    "channel_id": channel.get("id", ""),
                    "channel_name": channel_name,
                    "reason": reason,
                }
            )
            return None, False, 0

    total_videos = int(statistics_obj.get("videoCount", 0))
    raw_description = html.unescape(snippet.get("description", ""))
    logger.info("  -> Analyzing %d videos + contacts: %s...", total_videos, channel_name)

    uploads_playlist_id = content_details.get("relatedPlaylists", {}).get("uploads", "")
    niche_list = cfg.get("niche_keywords")
    niche_set = {str(k).lower() for k in niche_list} if niche_list else None

    analytics, enrich_calls = get_channel_full_analytics(
        youtube=youtube,
        uploads_playlist_id=uploads_playlist_id,
        channel_name=channel_name,
        channel_description=raw_description,
        max_videos=cfg.get("max_videos"),
        channel_id=channel.get("id", ""),
        custom_url=snippet.get("customUrl", ""),
        enrich_contacts=bool(cfg.get("enrich_contacts", False)),
        allow_youtube_about=allow_youtube_about,
        web_fetch_fn=web_fetch_fn,
    )
    if analytics["scan_status"] != "Complete":
        audit.record_error(
            "channel_analytics",
            channel_name,
            analytics["scan_error_details"],
        )

    row = build_creator_row(
        channel=channel,
        analytics=analytics,
        analyzed_at_utc=audit.started_at_utc,
        niche_keywords=niche_set,
    )
    return row, bool(analytics.get("about_rate_limited")), enrich_calls


def run_targeted_job(
    youtube: Any,
    state: Dict[str, Any],
    output_csv: Path,
    audit_path: Optional[Path] = None,
    checkpoint_store: Optional[CheckpointStore] = None,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
    script_name: str = "analyze_target_creators.py",
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, Any]:
    """
    Execute or resume a targeted channel audit in chunks with incremental checkpointing.
    Stops immediately on quota exhaustion or user pause and preserves all progress.
    """
    cfg = state["config"]
    pending_inputs: List[str] = list(state.get("pending_inputs", []))
    pending_channels: List[Dict[str, Any]] = list(state.get("pending_channels", []))
    completed_ids: Set[str] = set(state.get("completed_channel_ids", []))
    analyzed_creators: List[Dict[str, Any]] = list(state.get("analyzed_creators", []))

    audit = RunAudit(script_name=script_name)
    audit.unresolved_inputs = list(state.get("unresolved_inputs", []))
    audit.skipped_channels = list(state.get("skipped_channels", []))
    audit.errors = list(state.get("errors", []))
    audit.general_unit_calls = int(state.get("general_unit_calls", 0))

    queued_channel_ids: Set[str] = {ch["id"] for ch in pending_channels if ch.get("id")}
    allow_youtube_about = True
    since_last_save = 0

    def sync_state(save_disk: bool = False) -> None:
        state["pending_inputs"] = pending_inputs
        state["pending_channels"] = pending_channels
        state["completed_channel_ids"] = sorted(completed_ids)
        state["analyzed_creators"] = analyzed_creators
        state["unresolved_inputs"] = audit.unresolved_inputs
        state["skipped_channels"] = audit.skipped_channels
        state["errors"] = audit.errors
        state["general_unit_calls"] = audit.general_unit_calls
        state["completed_count"] = len(completed_ids)
        state["remaining_count"] = len(pending_channels) + len(pending_inputs)
        if save_disk and checkpoint_store is not None:
            checkpoint_store.save(state)

    def _remove_pending_input(raw_item: str) -> None:
        if raw_item in pending_inputs:
            pending_inputs.remove(raw_item)

    def _analyze_pending_channels() -> None:
        nonlocal allow_youtube_about, since_last_save
        while pending_channels:
            check_not_stopped()
            ch = pending_channels[0]
            ch_id = ch.get("id", "")
            if ch_id in completed_ids:
                pending_channels.pop(0)
                continue

            row, rate_limited, units = _evaluate_and_enrich_channel(
                youtube=youtube,
                channel=ch,
                cfg=cfg,
                audit=audit,
                allow_youtube_about=allow_youtube_about,
                web_fetch_fn=web_fetch_fn,
            )
            if rate_limited:
                allow_youtube_about = False
            audit.general_unit_calls += units
            pending_channels.pop(0)
            if ch_id:
                completed_ids.add(ch_id)
            if row is not None:
                analyzed_creators.append(row)

            since_last_save += 1
            if on_progress is not None:
                on_progress(len(completed_ids), len(pending_channels) + len(pending_inputs))
            if since_last_save >= 5:
                sync_state(save_disk=True)
                since_last_save = 0

    config_snapshot = {
        "mode": "channels",
        "job_id": state["job_id"],
        "total_inputs": state.get("total_inputs", len(pending_inputs)),
        "apply_filters": cfg.get("apply_filters", False),
        "country": cfg.get("country", ""),
        "min_subscribers": cfg.get("min_subs"),
        "max_subscribers": cfg.get("max_subs"),
        "max_videos_per_channel": cfg.get("max_videos"),
        "niche_keywords": cfg.get("niche_keywords"),
        "enrich_contacts": cfg.get("enrich_contacts", False),
        "api_key_provided": True,
    }

    try:
        while pending_channels or pending_inputs:
            if pending_channels:
                _analyze_pending_channels()

            if not pending_inputs:
                break

            chunk_raw = list(pending_inputs[:50])
            id_pairs: List[Tuple[str, str]] = []
            handle_pairs: List[Tuple[str, str]] = []
            username_pairs: List[Tuple[str, str]] = []

            for raw_item in chunk_raw:
                kind, val = parse_channel_identifier(raw_item)
                if kind == "invalid":
                    logger.warning("Invalid channel identifier skipped: '%s'", raw_item)
                    audit.unresolved_inputs.append(
                        {"input": raw_item, "reason": "Could not parse valid handle, URL, or channel ID"}
                    )
                    _remove_pending_input(raw_item)
                elif kind == "id":
                    id_pairs.append((raw_item, val))
                elif kind == "handle":
                    handle_pairs.append((raw_item, val))
                elif kind == "username":
                    username_pairs.append((raw_item, val))

            if id_pairs:
                check_not_stopped()
                ids_list = [val for _, val in id_pairs]
                try:
                    resp = execute_youtube_request(
                        youtube.channels().list(
                            part="snippet,statistics,topicDetails,contentDetails",
                            id=",".join(ids_list),
                            maxResults=50,
                        ),
                        context=f"channels.list ID batch ({len(ids_list)} IDs)",
                    )
                    audit.general_unit_calls += 1
                    returned_ids: Set[str] = set()
                    for ch in resp.get("items", []):
                        cid = ch.get("id", "")
                        returned_ids.add(cid)
                        if cid and cid not in completed_ids and cid not in queued_channel_ids:
                            pending_channels.append(ch)
                            queued_channel_ids.add(cid)
                    for raw_item, req_id in id_pairs:
                        if req_id not in returned_ids:
                            audit.unresolved_inputs.append(
                                {"input": req_id, "reason": "Channel ID not found on YouTube"}
                            )
                        _remove_pending_input(raw_item)
                except RecoverableYouTubeApiError as err:
                    logger.error("Failed resolving ID batch: %s", err)
                    audit.record_error("resolve_id_batch", ",".join(ids_list), str(err))
                    for raw_item, _ in id_pairs:
                        _remove_pending_input(raw_item)
                sync_state(save_disk=True)

            for idx, (raw_item, handle) in enumerate(handle_pairs, start=1):
                check_not_stopped()
                logger.info("[Resolve] Looking up handle: %s...", handle)
                try:
                    resp = execute_youtube_request(
                        youtube.channels().list(
                            part="snippet,statistics,topicDetails,contentDetails",
                            forHandle=handle,
                        ),
                        context=f"channels.list forHandle='{handle}'",
                    )
                    audit.general_unit_calls += 1
                    items = resp.get("items", [])
                    if items:
                        ch = items[0]
                        cid = ch.get("id", "")
                        if cid and cid not in completed_ids and cid not in queued_channel_ids:
                            pending_channels.append(ch)
                            queued_channel_ids.add(cid)
                    else:
                        logger.warning("No channel found for handle '%s'.", handle)
                        audit.unresolved_inputs.append(
                            {"input": handle, "reason": "Handle returned 0 channels from YouTube API"}
                        )
                except RecoverableYouTubeApiError as err:
                    logger.error("Failed resolving handle '%s': %s", handle, err)
                    audit.record_error("resolve_handle", handle, str(err))
                    audit.unresolved_inputs.append({"input": handle, "reason": str(err)})
                _remove_pending_input(raw_item)
                if idx % 10 == 0:
                    sync_state(save_disk=True)

            for raw_item, username in username_pairs:
                check_not_stopped()
                logger.info("[Resolve] Looking up legacy username: %s...", username)
                try:
                    resp = execute_youtube_request(
                        youtube.channels().list(
                            part="snippet,statistics,topicDetails,contentDetails",
                            forUsername=username,
                        ),
                        context=f"channels.list forUsername='{username}'",
                    )
                    audit.general_unit_calls += 1
                    items = resp.get("items", [])
                    if items:
                        ch = items[0]
                        cid = ch.get("id", "")
                        if cid and cid not in completed_ids and cid not in queued_channel_ids:
                            pending_channels.append(ch)
                            queued_channel_ids.add(cid)
                    else:
                        logger.warning("No channel found for username '%s'.", username)
                        audit.unresolved_inputs.append(
                            {"input": username, "reason": "Legacy username returned 0 channels"}
                        )
                except RecoverableYouTubeApiError as err:
                    logger.error("Failed resolving username '%s': %s", username, err)
                    audit.record_error("resolve_username", username, str(err))
                    audit.unresolved_inputs.append({"input": username, "reason": str(err)})
                _remove_pending_input(raw_item)

            sync_state(save_disk=True)
            if pending_channels:
                _analyze_pending_channels()

        sync_state(save_disk=False)
        return finalize_resumable_job(
            state=state,
            audit=audit,
            config_snapshot=config_snapshot,
            output_csv=output_csv,
            audit_path=audit_path,
            checkpoint_store=checkpoint_store,
            paused_reason=None,
        )
    except (QuotaExhaustedError, StopRequestedError) as stop_exc:
        sync_state(save_disk=False)
        paused_status = (
            "paused_quota" if isinstance(stop_exc, QuotaExhaustedError) else "paused_user"
        )
        return finalize_resumable_job(
            state=state,
            audit=audit,
            config_snapshot=config_snapshot,
            output_csv=output_csv,
            audit_path=audit_path,
            checkpoint_store=checkpoint_store,
            paused_reason=str(stop_exc),
            paused_status=paused_status,
        )
    except Exception as err:
        logger.exception("Targeted extraction paused due to error: %s", err)
        audit.record_error("fatal_abort", state.get("job_id", ""), str(err))
        sync_state(save_disk=False)
        return finalize_resumable_job(
            state=state,
            audit=audit,
            config_snapshot=config_snapshot,
            output_csv=output_csv,
            audit_path=audit_path,
            checkpoint_store=checkpoint_store,
            paused_reason=str(err),
            paused_status="paused_error",
            error_exc=err,
        )


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    configure_logging(verbose=args.verbose)
    configure_persistent_file_logging()

    checkpoint_store = CheckpointStore()
    quota_tracker = QuotaTracker()
    key_store = ApiKeyStore()

    try:
        api_key = resolve_api_key(
            args.api_key, profile_name=args.api_profile, key_store=key_store
        )

        if args.resume:
            state = checkpoint_store.load(args.resume)
            if state.get("mode") != "channels":
                raise ConfigError(
                    f"Checkpoint '{args.resume}' is for mode '{state.get('mode')}', not channels."
                )
            output_dir = args.output_dir or state.get("output_dir")
            output_name = args.output_name or state.get("base_output_name")
            include_audit = bool(args.audit_report or state.get("include_audit", False))
        else:
            inputs = resolve_channel_inputs(args.channels, args.input_file)
            niche_keywords = (
                {kw.strip().lower() for kw in args.niche_keywords if kw.strip()}
                if args.niche_keywords
                else None
            )
            output_dir = args.output_dir
            output_name = args.output_name
            include_audit = bool(args.audit_report)

        output_csv, audit_path = resolve_output_paths(
            output_dir=output_dir,
            output_name=output_name,
            include_audit=include_audit,
        )

        if not args.resume:
            state = build_targeted_initial_state(
                raw_inputs=inputs,
                output_dir=str(output_csv.parent),
                base_output_name=output_name or output_csv.stem,
                include_audit=include_audit,
                apply_filters=args.apply_filters,
                country=args.country,
                min_subs=args.min_subs,
                max_subs=args.max_subs,
                max_videos=args.max_videos,
                niche_keywords=niche_keywords,
                enrich_contacts=args.enrich_contacts,
            )

        def _run_once(key_val: str, job_state: Dict[str, Any], csv_p: Path, aud_p: Optional[Path]) -> Dict[str, Any]:
            yt = build_youtube_client(key_val)
            with quota_runtime_scope(quota_tracker, key_val):
                return run_targeted_job(
                    youtube=yt,
                    state=job_state,
                    output_csv=csv_p,
                    audit_path=aud_p,
                    checkpoint_store=checkpoint_store,
                    script_name="analyze_target_creators.py",
                )

        summary = run_with_auto_key_cycling(
            state=state,
            run_once_fn=_run_once,
            initial_api_key=api_key,
            output_dir=output_csv.parent,
            base_output_name=state.get("base_output_name") or output_csv.stem,
            include_audit=include_audit,
            quota_tracker=quota_tracker,
            key_store=key_store,
            auto_cycle_keys=bool(args.auto_cycle_keys),
            initial_output_csv=output_csv,
            initial_audit_path=audit_path,
        )

        print("\n" + "=" * 65)
        print("YOUTUBE TARGET CREATOR DEEP ANALYSIS SUMMARY")
        print("=" * 65)
        print(f"Run status                    : {summary['status']}")
        print(f"Channels completed            : {summary['completed_count']}")
        print(f"Remaining queued              : {summary['remaining_count']}")
        print(f"Unresolved inputs             : {summary['unresolved_count']}")
        print(f"Skipped by filters            : {summary['skipped_count']}")
        print(f"Creators exported to CSV      : {len(summary['creators'])}")
        print(f"Errors recorded               : {summary['error_count']}")
        if summary["csv_path"] is not None:
            print(f"Output CSV saved to           : {summary['csv_path'].resolve()}")
        if summary["audit_path"] is not None:
            print(f"Audit report saved to         : {summary['audit_path'].resolve()}")
        if summary.get("error_log_path") is not None:
            print(f"Error log saved to            : {summary['error_log_path'].resolve()}")
        if summary["checkpoint_id"]:
            print(f"Checkpoint saved              : {summary['checkpoint_id']}")
            print(
                f"Resume command                : python analyze_target_creators.py --resume {summary['checkpoint_id']}"
            )
        print("-" * 65)
        print("Quota Consumption (This Job):")
        print("  * search.list calls         : 0 (0 search quota used!)")
        print(f"  * General endpoint units    : {summary['unit_calls']} / 10,000 daily pool")
        last_key = summary.get("last_api_key") or api_key
        snap = quota_tracker.get_snapshot(last_key)
        print(
            f"  * API key daily total       : {snap.effective_general_used:,} / {snap.general_limit:,}"
        )
        print("=" * 65)
        return 0 if summary["status"] != "paused_error" else 1
    except ScraperError as err:
        logger.error("Execution aborted: %s", err)
        return 1
    except KeyboardInterrupt:
        logger.error("Execution cancelled by user.")
        return 130
    except Exception as err:
        logger.exception("Unexpected failure: %s", err)
        return 1


if __name__ == "__main__":
    sys.exit(main())
