"""Discover YouTube creators from user-supplied search keywords and export analytics."""

from __future__ import annotations

import argparse
import html
import logging
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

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

logger = logging.getLogger("youtube_scraper.discovery")

DEFAULT_MAX_PAGES_PER_QUERY = 2
MAX_RESULTS_PER_PAGE = 50
DEFAULT_MIN_SUBSCRIBERS = 10_000
DEFAULT_MAX_SUBSCRIBERS = 500_000
DEFAULT_TARGET_COUNTRY = "US"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover and analyze YouTube creators for any user-provided keywords."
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
        "--queries",
        nargs="+",
        default=None,
        help="Search keywords/queries to discover candidate channels on YouTube.",
    )
    parser.add_argument(
        "--queries-file",
        type=Path,
        default=None,
        help="Optional text file containing search queries (one per line).",
    )
    parser.add_argument(
        "--niche-keywords",
        nargs="+",
        default=None,
        help="Optional keywords used to flag 'Is Tech Niche' (defaults to general tech/review keywords).",
    )
    parser.add_argument(
        "--languages",
        "--language",
        dest="languages",
        nargs="+",
        default=["en"],
        help="One or more relevanceLanguage codes for YouTube search (default: en; pass 'any' or '' for all languages).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES_PER_QUERY,
        help="Maximum search result pages per query (default: 2).",
    )
    parser.add_argument(
        "--min-subs",
        type=int,
        default=DEFAULT_MIN_SUBSCRIBERS,
        help="Minimum subscriber count filter (default: 10000).",
    )
    parser.add_argument(
        "--max-subs",
        type=int,
        default=DEFAULT_MAX_SUBSCRIBERS,
        help="Maximum subscriber count filter (default: 500000).",
    )
    parser.add_argument(
        "--country",
        default=DEFAULT_TARGET_COUNTRY,
        help="Target channel country code filter (default: US; pass '' to skip country filter).",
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
        help="Resume a previously paused discovery job by checkpoint ID or JSON file path.",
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


def resolve_search_queries(
    cli_queries: Optional[List[str]],
    queries_file: Optional[Path],
    input_fn: Callable[[str], str] = input,
) -> List[str]:
    """
    Collect search queries from CLI flags, a queries file, or interactive prompt.
    Never locks the user to hardcoded topic queries.
    """
    queries: List[str] = []
    if cli_queries:
        queries.extend(q.strip() for q in cli_queries if q.strip())

    if queries_file is not None:
        if not queries_file.exists():
            raise ConfigError(f"Queries file does not exist: '{queries_file}'")
        try:
            with open(queries_file, mode="r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        queries.append(stripped)
        except OSError as exc:
            raise ConfigError(f"Failed reading queries file '{queries_file}': {exc}") from exc

    if not queries:
        is_tty = sys.stdin is not None and sys.stdin.isatty()
        if input_fn is not input or is_tty:
            raw = ""
            while not raw:
                raw = input_fn(
                    "Enter YouTube search keywords (comma-separated, e.g. tech review, camera gear): "
                ).strip()
                if not raw:
                    print("At least one search keyword is required.")
            queries = [part.strip() for part in raw.split(",") if part.strip()]
        else:
            raise ConfigError(
                "No search keywords provided. Pass `--queries \"keyword 1\" \"keyword 2\"`, "
                "`--queries-file <PATH>`, or run interactively to enter keywords."
            )

    if not queries:
        raise ConfigError("No valid search keywords provided.")
    return queries


def normalize_languages(languages: Optional[Sequence[str]]) -> List[str]:
    """Normalize CLI/UI language inputs into deduplicated ISO codes (empty list = any language)."""
    if not languages:
        return []
    cleaned: List[str] = []
    for lang in languages:
        val = (lang or "").strip()
        if not val or val.lower() in {"any", "all", "none"}:
            return []
        if val not in cleaned:
            cleaned.append(val)
    return cleaned


def discover_candidate_channels(
    youtube: Any,
    queries: List[str],
    target_country: str,
    relevance_languages: Optional[Sequence[str]],
    max_pages: int,
    audit: RunAudit,
) -> Tuple[Dict[str, str], int]:
    """Step 1: Search YouTube videos across queries/languages and collect unique channel IDs."""
    channel_sample_videos: Dict[str, str] = {}
    search_calls = 0
    lang_slots: List[Optional[str]] = list(normalize_languages(relevance_languages)) or [None]

    for query in queries:
        for lang in lang_slots:
            next_page_token = None
            lang_label = lang if lang else "any"
            for page in range(1, max_pages + 1):
                logger.info(
                    "[Search] Query: '%s' | Lang: %s | Page %d/%d...",
                    query,
                    lang_label,
                    page,
                    max_pages,
                )
                search_kwargs: Dict[str, Any] = {
                    "part": "snippet",
                    "q": query,
                    "type": "video",
                    "maxResults": MAX_RESULTS_PER_PAGE,
                    "pageToken": next_page_token,
                }
                if target_country:
                    search_kwargs["regionCode"] = target_country
                if lang:
                    search_kwargs["relevanceLanguage"] = lang

                try:
                    response = execute_youtube_request(
                        youtube.search().list(**search_kwargs),
                        context=f"search.list query='{query}' lang='{lang_label}' page={page}",
                        quota_bucket="search",
                    )
                    search_calls += 1
                except RecoverableYouTubeApiError as err:
                    logger.error(
                        "Search failed for '%s' (lang=%s, page %d): %s",
                        query,
                        lang_label,
                        page,
                        err,
                    )
                    audit.record_error(
                        "search", f"{query} (lang={lang_label}, page {page})", str(err)
                    )
                    break

                for item in response.get("items", []):
                    snippet = item.get("snippet", {})
                    channel_id = snippet.get("channelId")
                    video_title = html.unescape(snippet.get("title", ""))
                    if channel_id and channel_id not in channel_sample_videos:
                        channel_sample_videos[channel_id] = video_title

                next_page_token = response.get("nextPageToken")
                if not next_page_token:
                    break

    return channel_sample_videos, search_calls


def fetch_and_filter_channels(
    youtube: Any,
    channel_sample_videos: Dict[str, str],
    target_country: str,
    min_subscribers: int,
    max_subscribers: int,
    max_videos_per_channel: Optional[int],
    audit: RunAudit,
    niche_keywords: Optional[Set[str]] = None,
    enrich_contacts: bool = False,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Step 2: Filter matching creators and enrich with full analytics."""
    unique_channel_ids = list(channel_sample_videos.keys())
    batches = chunk_list(unique_channel_ids, batch_size=50)
    matched_creators: List[Dict[str, Any]] = []
    unit_calls = 0
    allow_youtube_about = True

    for batch_idx, batch in enumerate(batches, start=1):
        logger.info(
            "[Channels] Fetching batch %d/%d (%d channels)...",
            batch_idx,
            len(batches),
            len(batch),
        )
        try:
            response = execute_youtube_request(
                youtube.channels().list(
                    part="snippet,statistics,topicDetails,contentDetails",
                    id=",".join(batch),
                    maxResults=50,
                ),
                context=f"channels.list batch {batch_idx}/{len(batches)}",
            )
            unit_calls += 1
        except RecoverableYouTubeApiError as err:
            logger.error("Channels batch %d/%d failed: %s", batch_idx, len(batches), err)
            audit.record_error("channels_batch", f"batch_{batch_idx}", str(err))
            continue

        for channel in response.get("items", []):
            channel_id = channel.get("id", "")
            snippet = channel.get("snippet", {})
            statistics_obj = channel.get("statistics", {})
            content_details = channel.get("contentDetails", {})

            channel_name = html.unescape(snippet.get("title", "")).strip()
            country = snippet.get("country", "")
            hidden_subs = statistics_obj.get("hiddenSubscriberCount", True)

            try:
                subscribers = int(statistics_obj.get("subscriberCount", 0))
            except (ValueError, TypeError):
                subscribers = 0

            if target_country and country != target_country:
                audit.skipped_channels.append(
                    {
                        "channel_id": channel_id,
                        "channel_name": channel_name,
                        "reason": f"Country '{country or 'N/A'}' != '{target_country}'",
                    }
                )
                continue

            if hidden_subs:
                audit.skipped_channels.append(
                    {
                        "channel_id": channel_id,
                        "channel_name": channel_name,
                        "reason": "Hidden subscriber count",
                    }
                )
                continue

            if not (min_subscribers <= subscribers <= max_subscribers):
                audit.skipped_channels.append(
                    {
                        "channel_id": channel_id,
                        "channel_name": channel_name,
                        "reason": f"Subscribers {subscribers} outside [{min_subscribers}, {max_subscribers}]",
                    }
                )
                continue

            total_videos = int(statistics_obj.get("videoCount", 0))
            raw_description = html.unescape(snippet.get("description", ""))
            logger.info(
                "  -> Analyzing %d videos + contacts for: %s...",
                total_videos,
                channel_name,
            )

            uploads_playlist_id = (
                content_details.get("relatedPlaylists", {}).get("uploads", "")
            )
            analytics, enrich_calls = get_channel_full_analytics(
                youtube=youtube,
                uploads_playlist_id=uploads_playlist_id,
                channel_name=channel_name,
                channel_description=raw_description,
                max_videos=max_videos_per_channel,
                channel_id=channel_id,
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

            matched_creators.append(
                build_creator_row(
                    channel=channel,
                    analytics=analytics,
                    analyzed_at_utc=audit.started_at_utc,
                    reference_video_title=channel_sample_videos.get(channel_id, ""),
                    niche_keywords=niche_keywords,
                )
            )

    matched_creators.sort(
        key=lambda c: c["Subscribers"] if isinstance(c["Subscribers"], int) else -1,
        reverse=True,
    )
    return matched_creators, unit_calls


def build_discovery_initial_state(
    queries: List[str],
    languages: Sequence[str],
    country: str,
    max_pages: int,
    output_dir: str,
    base_output_name: str,
    include_audit: bool,
    min_subs: int,
    max_subs: int,
    max_videos: Optional[int],
    niche_keywords: Optional[Set[str]],
    enrich_contacts: bool,
) -> Dict[str, Any]:
    """Create an initial checkpoint state dictionary for a keyword discovery job."""
    norm_langs = normalize_languages(languages)
    return {
        "job_id": generate_job_id("keywords"),
        "mode": "keywords",
        "label": base_output_name,
        "status": "running",
        "stop_reason": "",
        "output_dir": str(output_dir),
        "base_output_name": base_output_name,
        "include_audit": bool(include_audit),
        "last_csv_path": "",
        "config": {
            "queries": list(queries),
            "languages": norm_langs,
            "country": country,
            "max_pages": int(max_pages),
            "min_subs": int(min_subs),
            "max_subs": int(max_subs),
            "max_videos": max_videos,
            "niche_keywords": sorted(niche_keywords) if niche_keywords else None,
            "enrich_contacts": bool(enrich_contacts),
        },
        "completed_query_langs": [],
        "query_lang_progress": {},
        "channel_sample_videos": {},
        "fetched_channel_ids": [],
        "pending_channels": [],
        "completed_channel_ids": [],
        "analyzed_creators": [],
        "skipped_channels": [],
        "errors": [],
        "search_calls": 0,
        "general_unit_calls": 0,
        "completed_count": 0,
        "remaining_count": 0,
    }


def _process_discovered_channel(
    youtube: Any,
    channel: Dict[str, Any],
    cfg: Dict[str, Any],
    channel_sample_videos: Dict[str, str],
    audit: RunAudit,
    allow_youtube_about: bool,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
) -> Tuple[Optional[Dict[str, Any]], bool, int]:
    """Filter or analyze one discovered channel resource."""
    channel_id = channel.get("id", "")
    snippet = channel.get("snippet", {})
    statistics_obj = channel.get("statistics", {})
    content_details = channel.get("contentDetails", {})

    channel_name = html.unescape(snippet.get("title", "")).strip()
    country = snippet.get("country", "")
    hidden_subs = statistics_obj.get("hiddenSubscriberCount", True)

    try:
        subscribers = int(statistics_obj.get("subscriberCount", 0))
    except (ValueError, TypeError):
        subscribers = 0

    target_country = str(cfg.get("country") or "")
    min_subs = int(cfg.get("min_subs") or 0)
    max_subs = int(cfg.get("max_subs") or 0)

    if target_country and country != target_country:
        audit.skipped_channels.append(
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "reason": f"Country '{country or 'N/A'}' != '{target_country}'",
            }
        )
        return None, False, 0

    if hidden_subs:
        audit.skipped_channels.append(
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "reason": "Hidden subscriber count",
            }
        )
        return None, False, 0

    if not (min_subs <= subscribers <= max_subs):
        audit.skipped_channels.append(
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "reason": f"Subscribers {subscribers} outside [{min_subs}, {max_subs}]",
            }
        )
        return None, False, 0

    total_videos = int(statistics_obj.get("videoCount", 0))
    raw_description = html.unescape(snippet.get("description", ""))
    logger.info("  -> Analyzing %d videos + contacts for: %s...", total_videos, channel_name)

    uploads_playlist_id = content_details.get("relatedPlaylists", {}).get("uploads", "")
    niche_list = cfg.get("niche_keywords")
    niche_set = {str(k).lower() for k in niche_list} if niche_list else None

    analytics, enrich_calls = get_channel_full_analytics(
        youtube=youtube,
        uploads_playlist_id=uploads_playlist_id,
        channel_name=channel_name,
        channel_description=raw_description,
        max_videos=cfg.get("max_videos"),
        channel_id=channel_id,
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
        reference_video_title=channel_sample_videos.get(channel_id, ""),
        niche_keywords=niche_set,
    )
    return row, bool(analytics.get("about_rate_limited")), enrich_calls


def run_discovery_job(
    youtube: Any,
    state: Dict[str, Any],
    output_csv: Path,
    audit_path: Optional[Path] = None,
    checkpoint_store: Optional[CheckpointStore] = None,
    web_fetch_fn: Optional[Callable[[str], Optional[Tuple[int, str, str]]]] = None,
    script_name: str = "main.py",
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, Any]:
    """
    Execute or resume a keyword discovery job with incremental checkpointing.
    Stops immediately on quota exhaustion or user pause and preserves all progress.
    """
    cfg = state["config"]
    queries: List[str] = list(cfg.get("queries", []))
    lang_slots: List[Optional[str]] = list(cfg.get("languages", [])) or [None]
    target_country = str(cfg.get("country") or "")
    max_pages = int(cfg.get("max_pages") or DEFAULT_MAX_PAGES_PER_QUERY)

    completed_query_langs: Set[str] = set(state.get("completed_query_langs", []))
    query_lang_progress: Dict[str, Dict[str, Any]] = dict(state.get("query_lang_progress", {}))
    channel_sample_videos: Dict[str, str] = dict(state.get("channel_sample_videos", {}))
    fetched_ids: Set[str] = set(state.get("fetched_channel_ids", []))
    pending_channels: List[Dict[str, Any]] = list(state.get("pending_channels", []))
    completed_ids: Set[str] = set(state.get("completed_channel_ids", []))
    analyzed_creators: List[Dict[str, Any]] = list(state.get("analyzed_creators", []))

    audit = RunAudit(script_name=script_name)
    audit.skipped_channels = list(state.get("skipped_channels", []))
    audit.errors = list(state.get("errors", []))
    audit.search_calls = int(state.get("search_calls", 0))
    audit.general_unit_calls = int(state.get("general_unit_calls", 0))

    queued_channel_ids: Set[str] = {ch["id"] for ch in pending_channels if ch.get("id")}
    allow_youtube_about = True
    since_last_save = 0

    def _estimate_remaining() -> int:
        pending_search_slots = sum(
            1
            for q in queries
            for lang in lang_slots
            if f"{q}||{lang or 'any'}" not in completed_query_langs
        )
        unfetched_candidates = sum(
            1 for cid in channel_sample_videos if cid not in fetched_ids
        )
        return len(pending_channels) + unfetched_candidates + pending_search_slots

    def sync_state(save_disk: bool = False) -> None:
        state["completed_query_langs"] = sorted(completed_query_langs)
        state["query_lang_progress"] = query_lang_progress
        state["channel_sample_videos"] = channel_sample_videos
        state["fetched_channel_ids"] = sorted(fetched_ids)
        state["pending_channels"] = pending_channels
        state["completed_channel_ids"] = sorted(completed_ids)
        state["analyzed_creators"] = analyzed_creators
        state["skipped_channels"] = audit.skipped_channels
        state["errors"] = audit.errors
        state["search_calls"] = audit.search_calls
        state["general_unit_calls"] = audit.general_unit_calls
        state["completed_count"] = len(completed_ids)
        state["remaining_count"] = _estimate_remaining()
        if save_disk and checkpoint_store is not None:
            checkpoint_store.save(state)

    config_snapshot = {
        "mode": "keywords",
        "job_id": state["job_id"],
        "queries": queries,
        "country": target_country,
        "languages": cfg.get("languages", []),
        "max_pages": max_pages,
        "min_subscribers": cfg.get("min_subs"),
        "max_subscribers": cfg.get("max_subs"),
        "max_videos_per_channel": cfg.get("max_videos"),
        "niche_keywords": cfg.get("niche_keywords"),
        "enrich_contacts": cfg.get("enrich_contacts", False),
        "api_key_provided": True,
    }

    try:
        # Step 1: Search queries/pages not yet completed
        for query in queries:
            for lang in lang_slots:
                lang_label = lang if lang else "any"
                slot_key = f"{query}||{lang_label}"
                if slot_key in completed_query_langs:
                    continue

                slot_state = query_lang_progress.get(slot_key, {})
                start_page = int(slot_state.get("next_page", 1))
                next_page_token = slot_state.get("token")

                for page in range(start_page, max_pages + 1):
                    check_not_stopped()
                    logger.info(
                        "[Search] Query: '%s' | Lang: %s | Page %d/%d...",
                        query,
                        lang_label,
                        page,
                        max_pages,
                    )
                    search_kwargs: Dict[str, Any] = {
                        "part": "snippet",
                        "q": query,
                        "type": "video",
                        "maxResults": MAX_RESULTS_PER_PAGE,
                        "pageToken": next_page_token,
                    }
                    if target_country:
                        search_kwargs["regionCode"] = target_country
                    if lang:
                        search_kwargs["relevanceLanguage"] = lang

                    try:
                        response = execute_youtube_request(
                            youtube.search().list(**search_kwargs),
                            context=f"search.list query='{query}' lang='{lang_label}' page={page}",
                            quota_bucket="search",
                        )
                        audit.search_calls += 1
                    except RecoverableYouTubeApiError as err:
                        logger.error(
                            "Search failed for '%s' (lang=%s, page %d): %s",
                            query,
                            lang_label,
                            page,
                            err,
                        )
                        audit.record_error(
                            "search", f"{query} (lang={lang_label}, page {page})", str(err)
                        )
                        completed_query_langs.add(slot_key)
                        sync_state(save_disk=True)
                        break

                    for item in response.get("items", []):
                        snippet = item.get("snippet", {})
                        cid = snippet.get("channelId")
                        video_title = html.unescape(snippet.get("title", ""))
                        if cid and cid not in channel_sample_videos:
                            channel_sample_videos[cid] = video_title

                    next_page_token = response.get("nextPageToken")
                    query_lang_progress[slot_key] = {
                        "next_page": page + 1,
                        "token": next_page_token,
                    }
                    if not next_page_token or page == max_pages:
                        completed_query_langs.add(slot_key)
                    sync_state(save_disk=True)
                    if not next_page_token:
                        break

        # Step 2: Fetch unfetched candidate channel metadata in batches of 50
        unfetched_ids = [cid for cid in channel_sample_videos if cid not in fetched_ids]
        batches = chunk_list(unfetched_ids, batch_size=50)
        for batch_idx, batch in enumerate(batches, start=1):
            check_not_stopped()
            logger.info(
                "[Channels] Fetching batch %d/%d (%d channels)...",
                batch_idx,
                len(batches),
                len(batch),
            )
            try:
                response = execute_youtube_request(
                    youtube.channels().list(
                        part="snippet,statistics,topicDetails,contentDetails",
                        id=",".join(batch),
                        maxResults=50,
                    ),
                    context=f"channels.list batch {batch_idx}/{len(batches)}",
                )
                audit.general_unit_calls += 1
                for ch in response.get("items", []):
                    cid = ch.get("id", "")
                    if cid and cid not in completed_ids and cid not in queued_channel_ids:
                        pending_channels.append(ch)
                        queued_channel_ids.add(cid)
                fetched_ids.update(batch)
                sync_state(save_disk=True)
            except RecoverableYouTubeApiError as err:
                logger.error("Channels batch %d/%d failed: %s", batch_idx, len(batches), err)
                audit.record_error("channels_batch", f"batch_{batch_idx}", str(err))
                fetched_ids.update(batch)
                sync_state(save_disk=True)

        # Step 3: Filter and enrich each pending channel
        while pending_channels:
            check_not_stopped()
            ch = pending_channels[0]
            cid = ch.get("id", "")
            if cid in completed_ids:
                pending_channels.pop(0)
                continue

            row, rate_limited, units = _process_discovered_channel(
                youtube=youtube,
                channel=ch,
                cfg=cfg,
                channel_sample_videos=channel_sample_videos,
                audit=audit,
                allow_youtube_about=allow_youtube_about,
                web_fetch_fn=web_fetch_fn,
            )
            if rate_limited:
                allow_youtube_about = False
            audit.general_unit_calls += units
            pending_channels.pop(0)
            if cid:
                completed_ids.add(cid)
            if row is not None:
                analyzed_creators.append(row)

            since_last_save += 1
            if on_progress is not None:
                on_progress(len(completed_ids), _estimate_remaining())
            if since_last_save >= 5:
                sync_state(save_disk=True)
                since_last_save = 0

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
        logger.exception("Discovery extraction paused due to error: %s", err)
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
            if state.get("mode") != "keywords":
                raise ConfigError(
                    f"Checkpoint '{args.resume}' is for mode '{state.get('mode')}', not keywords."
                )
            output_dir = args.output_dir or state.get("output_dir")
            output_name = args.output_name or state.get("base_output_name")
            include_audit = bool(args.audit_report or state.get("include_audit", False))
        else:
            queries = resolve_search_queries(args.queries, args.queries_file)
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
            state = build_discovery_initial_state(
                queries=queries,
                languages=args.languages,
                country=args.country,
                max_pages=args.max_pages,
                output_dir=str(output_csv.parent),
                base_output_name=output_name or output_csv.stem,
                include_audit=include_audit,
                min_subs=args.min_subs,
                max_subs=args.max_subs,
                max_videos=args.max_videos,
                niche_keywords=niche_keywords,
                enrich_contacts=args.enrich_contacts,
            )

        def _run_once(key_val: str, job_state: Dict[str, Any], csv_p: Path, aud_p: Optional[Path]) -> Dict[str, Any]:
            yt = build_youtube_client(key_val)
            with quota_runtime_scope(quota_tracker, key_val):
                return run_discovery_job(
                    youtube=yt,
                    state=job_state,
                    output_csv=csv_p,
                    audit_path=aud_p,
                    checkpoint_store=checkpoint_store,
                    script_name="main.py",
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

        search_calls = int(summary["search_calls"])
        general_unit_calls = int(summary["unit_calls"])
        total_api_requests = search_calls + general_unit_calls
        legacy_equivalent_units = (search_calls * 100) + general_unit_calls

        print("\n" + "=" * 65)
        print("YOUTUBE CREATOR DISCOVERY & ENRICHMENT SUMMARY")
        print("=" * 65)
        print(f"Run status                    : {summary['status']}")
        print(f"Channels completed            : {summary['completed_count']}")
        print(f"Remaining queued              : {summary['remaining_count']}")
        print(f"Matching creators exported    : {len(summary['creators'])}")
        print(f"Skipped channels              : {summary['skipped_count']}")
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
                f"Resume command                : python main.py --resume {summary['checkpoint_id']}"
            )
        print("-" * 65)
        print("Quota Consumption (This Job):")
        print(f"  * search.list calls         : {search_calls} / 100 daily search bucket")
        print(f"  * General endpoint units    : {general_unit_calls} / 10,000 daily pool")
        print(
            f"  * Combined API units        : {total_api_requests} units "
            f"(or {legacy_equivalent_units} under legacy 100-unit search billing)"
        )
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
