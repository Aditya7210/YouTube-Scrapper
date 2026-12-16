"""Extract all uploaded videos and metrics for target YouTube channels via the Data API."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
import html
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from analyze_target_creators import (
    resolve_channel_inputs,
    resolve_target_channels,
)
from api_key_store import ApiKeyStore, ApiKeyStoreError
from run_state import CheckpointStore, QuotaTracker
from yt_scraper_core import (
    OutputWriteError,
    QuotaExhaustedError,
    RecoverableYouTubeApiError,
    RunAudit,
    ScraperError,
    StopRequestedError,
    build_youtube_client,
    chunk_list,
    configure_logging,
    execute_youtube_request,
    finalize_resumable_job,
    fingerprint_api_key,
    generate_job_id,
    is_youtube_short,
    parse_iso8601_duration,
    quota_runtime_scope,
    resolve_api_key,
    resolve_output_paths,
    sanitize_csv_cell,
    sanitize_filename_stem,
)

logger = logging.getLogger("youtube_scraper")

DEFAULT_OUTPUT_DIR = Path.cwd() / "output"

VIDEO_CSV_FIELDNAMES: List[str] = [
    "Channel Name",
    "Video Title",
    "Video URL",
    "Published Date",
    "Views",
    "Likes",
    "Comments",
    "Duration",
]


def format_duration_mmss(total_seconds: int) -> str:
    """Format duration in seconds into ``MM:SS`` or ``H:MM:SS``."""
    secs = max(0, int(total_seconds))
    hours, rem = divmod(secs, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _parse_optional_int(raw_val: Any) -> Any:
    if raw_val is None or raw_val == "":
        return "N/A"
    try:
        return int(raw_val)
    except (ValueError, TypeError):
        return "N/A"


def fetch_channel_videos_list(
    youtube: Any,
    channel: Dict[str, Any],
    max_videos: Optional[int] = None,
    audit: Optional[RunAudit] = None,
) -> Tuple[List[Dict[str, Any]], int, str]:
    """
    Fetch every video (or up to *max_videos*) from a resolved channel's uploads playlist,
    returning `(video_rows, api_units_used, status)`.
    """
    channel_id = channel.get("id", "")
    snippet = channel.get("snippet", {})
    channel_name = html.unescape(snippet.get("title", "")).strip() or channel_id
    custom_url = snippet.get("customUrl", "").strip()
    if custom_url and not custom_url.startswith("@"):
        custom_url = f"@{custom_url}"
    uploads_playlist_id = (
        channel.get("contentDetails", {})
        .get("relatedPlaylists", {})
        .get("uploads", "")
    )

    unit_calls = 0
    video_ids: List[str] = []
    next_page_token: Optional[str] = None
    scan_errors: List[str] = []

    if not uploads_playlist_id:
        msg = f"Missing uploads playlist ID for channel '{channel_name}' ({channel_id})."
        scan_errors.append(msg)
        if audit is not None:
            audit.record_error("playlist_lookup", channel_name, msg)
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
                if audit is not None:
                    audit.record_error("playlistItems.list", channel_name, str(err))
                break

            for item in pl_response.get("items", []):
                vid_id = item.get("contentDetails", {}).get("videoId")
                if vid_id:
                    video_ids.append(vid_id)

            next_page_token = pl_response.get("nextPageToken")
            if not next_page_token:
                break

    rows: List[Dict[str, Any]] = []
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
            if audit is not None:
                audit.record_error("videos.list", channel_name, str(err))
            continue

        for vid in vid_response.get("items", []):
            vid_id = vid.get("id", "")
            stats = vid.get("statistics", {})
            snip = vid.get("snippet", {})
            content = vid.get("contentDetails", {})

            try:
                views = int(stats.get("viewCount", 0))
            except (ValueError, TypeError):
                views = 0

            title = html.unescape(snip.get("title", "")).strip()
            description = html.unescape(snip.get("description", ""))
            duration_seconds = parse_iso8601_duration(content.get("duration", ""))
            short_flag = is_youtube_short(duration_seconds, title, description)

            rows.append(
                {
                    "Channel Name": channel_name,
                    "Video Title": title,
                    "Video URL": f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "",
                    "Published Date": snip.get("publishedAt", ""),
                    "Views": views,
                    "Likes": _parse_optional_int(stats.get("likeCount")),
                    "Comments": _parse_optional_int(stats.get("commentCount")),
                    "Duration": format_duration_mmss(duration_seconds),
                    "Channel ID": channel_id,
                    "Channel Handle": custom_url or "N/A",
                    "Is Short": "Yes" if short_flag else "No",
                }
            )

    if not rows and scan_errors:
        status = "Failed"
    elif scan_errors or failed_batches > 0:
        status = "Partial"
    else:
        status = "Complete"

    return rows, unit_calls, status


def export_videos_to_csv(rows: List[Dict[str, Any]], filepath: Path) -> None:
    """Write per-video rows to a brand-new CSV file (never overwriting existing files)."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    sanitized_rows = [
        {key: sanitize_csv_cell(row.get(key, "")) for key in VIDEO_CSV_FIELDNAMES}
        for row in rows
    ]
    try:
        with open(filepath, mode="x", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=VIDEO_CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(sanitized_rows)
    except FileExistsError as exc:
        raise OutputWriteError(
            f"Refusing to overwrite existing output file '{filepath}'."
        ) from exc
    except OSError as exc:
        raise OutputWriteError(
            f"Failed to write video CSV output to '{filepath}': {exc}"
        ) from exc


def sort_video_rows(rows: List[Dict[str, Any]], sort_by: str = "views") -> List[Dict[str, Any]]:
    """Sort extracted video rows by channel + descending views or chronological publish date."""
    if sort_by == "date":
        return sorted(
            rows,
            key=lambda r: (str(r.get("Channel Name", "")).lower(), str(r.get("Published Date", ""))),
            reverse=False,
        )
    return sorted(
        rows,
        key=lambda r: (
            str(r.get("Channel Name", "")).lower(),
            -int(r.get("Views", 0)),
            str(r.get("Published Date", "")),
        ),
    )


def build_video_extract_initial_state(
    raw_inputs: List[str],
    output_dir: str,
    base_output_name: str,
    include_audit: bool = False,
    sort_by: str = "views",
    max_videos: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a resumable checkpoint state for a channel video extraction run."""
    deduped_inputs: List[str] = []
    seen_lower: Set[str] = set()
    for item in raw_inputs:
        key = item.strip().lower()
        if key and key not in seen_lower:
            seen_lower.add(key)
            deduped_inputs.append(item.strip())

    return {
        "job_id": generate_job_id("videos"),
        "mode": "videos",
        "label": base_output_name,
        "status": "running",
        "stop_reason": "",
        "output_dir": str(output_dir),
        "base_output_name": base_output_name,
        "include_audit": bool(include_audit),
        "last_csv_path": "",
        "config": {
            "sort_by": sort_by if sort_by in ("views", "date") else "views",
            "max_videos": max_videos,
        },
        "total_inputs": len(deduped_inputs),
        "pending_inputs": deduped_inputs,
        "pending_channels": [],
        "completed_channel_ids": [],
        "analyzed_creators": [],
        "channel_summaries": [],
        "unresolved_inputs": [],
        "skipped_channels": [],
        "errors": [],
        "general_unit_calls": 0,
        "completed_count": 0,
        "remaining_count": len(deduped_inputs),
    }


def run_extract_videos_job(
    youtube: Any,
    state: Dict[str, Any],
    output_csv: Path,
    audit_path: Optional[Path] = None,
    checkpoint_store: Optional[CheckpointStore] = None,
    script_name: str = "extract_channel_videos.py",
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, Any]:
    """Execute or resume a channel video extraction job with quota/cancel/error safety."""
    cfg = state.get("config", {})
    sort_by = str(cfg.get("sort_by", "views"))
    max_videos = cfg.get("max_videos")

    audit = RunAudit(script_name=script_name)
    audit.general_unit_calls = int(state.get("general_unit_calls", 0))
    audit.unresolved_inputs = list(state.get("unresolved_inputs", []))
    audit.skipped_channels = list(state.get("skipped_channels", []))
    audit.errors = list(state.get("errors", []))

    completed_ids: Set[str] = set(state.get("completed_channel_ids", []))
    pending_inputs: List[str] = list(state.get("pending_inputs", []))
    pending_channels: List[Dict[str, Any]] = list(state.get("pending_channels", []))
    video_rows: List[Dict[str, Any]] = list(state.get("analyzed_creators", []))
    channel_summaries: List[Dict[str, Any]] = list(state.get("channel_summaries", []))

    config_snapshot = {
        "mode": "extract_channel_videos",
        "sort_by": sort_by,
        "max_videos_per_channel": max_videos or "All",
        "total_channel_inputs": state.get("total_inputs", 0),
    }

    def _sync_state() -> None:
        state["pending_inputs"] = pending_inputs
        state["pending_channels"] = pending_channels
        state["completed_channel_ids"] = list(completed_ids)
        state["analyzed_creators"] = video_rows
        state["channel_summaries"] = channel_summaries
        state["unresolved_inputs"] = audit.unresolved_inputs
        state["skipped_channels"] = audit.skipped_channels
        state["errors"] = audit.errors
        state["general_unit_calls"] = audit.general_unit_calls
        state["completed_count"] = len(completed_ids)
        state["remaining_count"] = len(pending_channels) + len(pending_inputs)

    paused_reason: Optional[str] = None
    paused_status = "paused_quota"
    unexpected_exc: Optional[BaseException] = None

    try:
        if pending_inputs:
            resolved, resolve_units = resolve_target_channels(youtube, pending_inputs, audit)
            audit.general_unit_calls += resolve_units
            existing_pending_ids = {c.get("id") for c in pending_channels}
            for ch in resolved:
                ch_id = ch.get("id", "")
                if ch_id and ch_id not in completed_ids and ch_id not in existing_pending_ids:
                    pending_channels.append(ch)
                    existing_pending_ids.add(ch_id)
            pending_inputs.clear()
            _sync_state()
            if checkpoint_store is not None:
                checkpoint_store.save(state)

        total_targets = len(completed_ids) + len(pending_channels)
        while pending_channels:
            ch = pending_channels[0]
            ch_id = ch.get("id", "")
            if ch_id in completed_ids:
                pending_channels.pop(0)
                continue

            ch_title = html.unescape(ch.get("snippet", {}).get("title", "")).strip() or ch_id
            logger.info("Fetching all uploaded videos for: %s (%s)...", ch_title, ch_id)
            rows, ch_units, scan_status = fetch_channel_videos_list(
                youtube=youtube,
                channel=ch,
                max_videos=max_videos,
                audit=audit,
            )
            audit.general_unit_calls += ch_units
            sorted_ch_rows = sort_video_rows(rows, sort_by=sort_by)
            video_rows.extend(sorted_ch_rows)

            total_views = sum(int(r.get("Views", 0)) for r in sorted_ch_rows)
            long_count = sum(1 for r in sorted_ch_rows if r.get("Is Short") == "No")
            shorts_count = len(sorted_ch_rows) - long_count
            top_video = max(sorted_ch_rows, key=lambda r: int(r.get("Views", 0)), default=None)
            channel_summaries.append(
                {
                    "channel_id": ch_id,
                    "channel_name": ch_title,
                    "channel_handle": ch.get("snippet", {}).get("customUrl", ""),
                    "videos_extracted": len(sorted_ch_rows),
                    "long_form_videos": long_count,
                    "shorts_videos": shorts_count,
                    "total_views": total_views,
                    "top_video_title": top_video["Video Title"] if top_video else "",
                    "top_video_views": top_video["Views"] if top_video else 0,
                    "scan_status": scan_status,
                    "units_used": ch_units,
                }
            )

            completed_ids.add(ch_id)
            pending_channels.pop(0)
            _sync_state()
            if checkpoint_store is not None:
                checkpoint_store.save(state)
            if on_progress is not None:
                on_progress(len(completed_ids), max(total_targets, len(completed_ids)))

    except QuotaExhaustedError as q_err:
        paused_reason = str(q_err)
        paused_status = "paused_quota"
        logger.warning("Quota reached — saving extracted videos and checkpoint: %s", q_err)
    except StopRequestedError as s_err:
        paused_reason = str(s_err)
        paused_status = "paused_user"
        logger.info("Run stopped by user — saving extracted videos and checkpoint.")
    except ScraperError as err:
        paused_reason = str(err)
        paused_status = "paused_error"
        unexpected_exc = err
        audit.record_error("fatal_scraper_error", "extract_channel_videos", str(err))
        logger.error("Stopping cleanly after scraper error (progress saved): %s", err)
    except Exception as exc:
        paused_reason = f"Unexpected error: {exc}"
        paused_status = "paused_error"
        unexpected_exc = exc
        audit.record_error("unexpected_error", "extract_channel_videos", str(exc))
        logger.exception("Unexpected error during video extraction (saving partial results)")

    _sync_state()
    summary = finalize_resumable_job(
        state=state,
        audit=audit,
        config_snapshot=config_snapshot,
        output_csv=output_csv,
        audit_path=audit_path,
        checkpoint_store=checkpoint_store,
        paused_reason=paused_reason,
        paused_status=paused_status,
        error_exc=unexpected_exc,
        csv_exporter=export_videos_to_csv,
        sort_rows_fn=lambda rows: sort_video_rows(rows, sort_by=sort_by),
    )
    summary["mode"] = "videos"
    summary["channel_summaries"] = channel_summaries
    return summary


def extract_videos_for_channels(
    raw_channels: List[str],
    api_key: str,
    output_dir: Path,
    base_output_name: str,
    sort_by: str = "views",
    max_videos_per_channel: Optional[int] = None,
    per_channel_csv: bool = False,
    quota_tracker: Optional[QuotaTracker] = None,
    key_store: Optional[ApiKeyStore] = None,
    auto_cycle_keys: bool = True,
    youtube_client_factory: Callable[[str], Any] = build_youtube_client,
) -> Dict[str, Any]:
    """Resolve channels and export every video + view count via the YouTube Data API."""
    from yt_scraper_core import run_with_auto_key_cycling

    output_csv, _ = resolve_output_paths(
        output_dir=str(output_dir),
        output_name=base_output_name,
        include_audit=False,
    )
    state = build_video_extract_initial_state(
        raw_inputs=raw_channels,
        output_dir=str(output_dir),
        base_output_name=base_output_name,
        include_audit=False,
        sort_by=sort_by,
        max_videos=max_videos_per_channel,
    )

    def _run_once(
        key_val: str,
        job_state: Dict[str, Any],
        csv_p: Path,
        aud_p: Optional[Path],
    ) -> Dict[str, Any]:
        youtube = youtube_client_factory(key_val)
        with quota_runtime_scope(quota_tracker, key_val):
            return run_extract_videos_job(
                youtube=youtube,
                state=job_state,
                output_csv=csv_p,
                audit_path=aud_p,
                checkpoint_store=None,
                script_name="extract_channel_videos.py",
            )

    summary = run_with_auto_key_cycling(
        state=state,
        run_once_fn=_run_once,
        initial_api_key=api_key,
        output_dir=output_dir,
        base_output_name=base_output_name,
        include_audit=False,
        quota_tracker=quota_tracker,
        key_store=key_store,
        auto_cycle_keys=auto_cycle_keys,
        initial_output_csv=output_csv,
        initial_audit_path=None,
    )

    final_rows: List[Dict[str, Any]] = summary.get("creators", [])
    channel_summaries: List[Dict[str, Any]] = summary.get("channel_summaries", [])
    exported_csv = summary.get("csv_path") or output_csv

    per_channel_files: List[Path] = []
    if per_channel_csv and len(channel_summaries) > 1:
        for ch_sum in channel_summaries:
            ch_id = ch_sum["channel_id"]
            ch_rows = [r for r in final_rows if r.get("Channel ID") == ch_id]
            ch_slug = sanitize_filename_stem(ch_sum["channel_name"] or ch_id)
            ch_csv, _ = resolve_output_paths(
                output_dir=str(output_dir),
                output_name=f"{ch_slug}_videos",
                include_audit=False,
            )
            export_videos_to_csv(ch_rows, ch_csv)
            per_channel_files.append(ch_csv)

    return {
        "status": summary["status"],
        "output_csv": exported_csv,
        "per_channel_csvs": per_channel_files,
        "channel_summaries": channel_summaries,
        "unresolved_inputs": state.get("unresolved_inputs", []),
        "videos": final_rows,
        "total_videos": len(final_rows),
        "total_units": summary.get("unit_calls", 0),
    }


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract all uploaded videos, metrics, and duration for YouTube channels via the Data API."
    )
    parser.add_argument(
        "--channels",
        nargs="+",
        default=None,
        help="YouTube handles, URLs, or UC... channel IDs.",
    )
    parser.add_argument("--input-file", default=None, help="Optional text/CSV file of channel inputs.")
    parser.add_argument("--api-key", default=None, help="YouTube Data API v3 key.")
    parser.add_argument("--api-profile", default=None, help="Saved API key profile name.")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="Directory for CSV output.")
    parser.add_argument(
        "--output-name",
        default=f"channel_videos_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
        help="Base output CSV filename (without .csv).",
    )
    parser.add_argument(
        "--sort",
        choices=["views", "date"],
        default="views",
        help="Sort order within each channel: views (descending, default) or date (chronological).",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=None,
        help="Optional cap on videos per channel (default: fetch ALL uploaded videos).",
    )
    parser.add_argument(
        "--per-channel",
        action="store_true",
        help="Also write one separate CSV per channel in addition to the combined CSV.",
    )
    parser.add_argument(
        "--auto-cycle-keys",
        action="store_true",
        help="Automatically cycle to the next saved API profile if quota runs out.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    args = _parse_args(argv)
    try:
        key_store = ApiKeyStore()
        quota_tracker = QuotaTracker()
        input_path = Path(args.input_file).expanduser() if args.input_file else None
        raw_channels = resolve_channel_inputs(args.channels, input_path)
        api_key = resolve_api_key(
            cli_api_key=args.api_key,
            profile_name=args.api_profile,
            key_store=key_store,
        )
        result = extract_videos_for_channels(
            raw_channels=raw_channels,
            api_key=api_key,
            output_dir=Path(args.output_dir).expanduser(),
            base_output_name=args.output_name,
            sort_by=args.sort,
            max_videos_per_channel=args.max_videos,
            per_channel_csv=args.per_channel,
            quota_tracker=quota_tracker,
            key_store=key_store,
            auto_cycle_keys=args.auto_cycle_keys,
        )
    except ScraperError as exc:
        print(f"ERROR: {exc}")
        return 1

    print("\n" + "=" * 72)
    print("CHANNEL VIDEO & VIEW COUNT EXTRACTION SUMMARY")
    print("=" * 72)
    print(f"Status             : {result['status']}")
    print(f"Combined CSV       : {result['output_csv']}")
    for ch_path in result["per_channel_csvs"]:
        print(f"Channel CSV        : {ch_path}")
    print(f"Total Videos Saved : {result['total_videos']:,}")
    print(f"API Quota Used     : {result['total_units']:,} general units")
    if result["unresolved_inputs"]:
        print(f"Unresolved Inputs  : {result['unresolved_inputs']}")
    print("-" * 72)
    for summary in result["channel_summaries"]:
        print(
            f"  {summary['channel_name']} ({summary['channel_handle'] or summary['channel_id']}): "
            f"{summary['videos_extracted']:,} videos "
            f"({summary['long_form_videos']:,} long-form, {summary['shorts_videos']:,} shorts), "
            f"{summary['total_views']:,} total views | Status: {summary['scan_status']}"
        )
        if summary["top_video_title"]:
            print(
                f"    Top video: {summary['top_video_title']} "
                f"({summary['top_video_views']:,} views)"
            )
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
