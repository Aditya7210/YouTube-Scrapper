"""Unit and integration tests for YouTube Scrapper core, discovery, and targeted analyzer."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
import zlib

from googleapiclient.errors import HttpError
import httplib2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import analyze_target_creators  # noqa: E402
import api_key_store  # noqa: E402
import app_updater  # noqa: E402
import extract_channel_videos  # noqa: E402
import gui_app  # noqa: E402
import main as discovery_main  # noqa: E402
import run_state  # noqa: E402
import yt_scraper_core as core  # noqa: E402


class InMemoryKeyring:
    """Test double simulating OS credential vault without modifying host credentials."""

    def __init__(self) -> None:
        self.secrets: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.secrets[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.secrets.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.secrets:
            raise api_key_store.PasswordDeleteError("Not found")
        del self.secrets[(service, username)]


def make_http_error(status: int, reason: str, message: str) -> HttpError:
    resp = httplib2.Response({"status": str(status)})
    payload = {
        "error": {
            "code": status,
            "message": message,
            "errors": [{"reason": reason, "message": message}],
        }
    }
    return HttpError(resp, json.dumps(payload).encode("utf-8"))


class TestApiKeyAndOutputResolution(unittest.TestCase):
    def test_no_hardcoded_api_key_in_sources(self) -> None:
        root = Path(__file__).resolve().parent.parent
        for py_file in ("main.py", "analyze_target_creators.py", "yt_scraper_core.py"):
            content = (root / py_file).read_text(encoding="utf-8")
            self.assertNotIn("AIzaSy", content, f"Hardcoded Google API key found in {py_file}")

    def test_resolve_api_key_priority_and_missing_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = api_key_store.ApiKeyStore(
                store_dir=Path(tmpdir), keyring_backend=InMemoryKeyring()
            )
            store.add_or_update_profile("Saved1", "AIzaSavedKey123456", set_active=True)

            with patch.dict(os.environ, {"YOUTUBE_API_KEY": "env-key-123"}, clear=False):
                self.assertEqual(
                    core.resolve_api_key("cli-key-456", key_store=store), "cli-key-456"
                )
                self.assertEqual(
                    core.resolve_api_key(None, profile_name="Saved1", key_store=store),
                    "AIzaSavedKey123456",
                )
                self.assertEqual(
                    core.resolve_api_key(None, key_store=store), "env-key-123"
                )

            with patch.dict(os.environ, {}, clear=True):
                # Uses active saved profile automatically when env/flag omitted
                self.assertEqual(
                    core.resolve_api_key(None, key_store=store), "AIzaSavedKey123456"
                )
                # Remove profile and verify prompt fallback + empty rejection
                store.remove_profile("Saved1")
                self.assertEqual(
                    core.resolve_api_key(
                        None, prompt_fn=lambda _: "prompt-key-789", key_store=store
                    ),
                    "prompt-key-789",
                )
                with self.assertRaises(core.ConfigError):
                    core.resolve_api_key(
                        None, prompt_fn=lambda _: "   ", key_store=store
                    )

    def test_api_key_store_multiple_profiles_switch_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault = InMemoryKeyring()
            store = api_key_store.ApiKeyStore(store_dir=Path(tmpdir), keyring_backend=vault)

            p1 = store.add_or_update_profile("Marketing1", "AIzaFirstKey9999")
            p2 = store.add_or_update_profile("Backup2", "AIzaSecondKey8888", set_active=False)
            self.assertTrue(p1.is_active)
            self.assertFalse(p2.is_active)
            self.assertEqual(store.get_active_profile_name(), "Marketing1")
            self.assertEqual(store.get_api_key(), "AIzaFirstKey9999")

            # Metadata JSON never stores raw secret keys
            raw_meta = (Path(tmpdir) / api_key_store.PROFILES_FILENAME).read_text(
                encoding="utf-8"
            )
            self.assertNotIn("AIzaFirstKey9999", raw_meta)
            self.assertNotIn("AIzaSecondKey8888", raw_meta)
            self.assertIn("AIza••••9999", raw_meta)

            # Switch active profile
            store.set_active_profile("Backup2")
            self.assertEqual(store.get_api_key(), "AIzaSecondKey8888")

            # Remove active profile -> falls back to remaining profile
            new_active = store.remove_profile("Backup2")
            self.assertEqual(new_active, "Marketing1")
            self.assertEqual(len(store.list_profiles()), 1)
            self.assertIsNone(vault.get_password(api_key_store.KEYRING_SERVICE_NAME, "Backup2"))

            # Remove last profile -> None active
            self.assertIsNone(store.remove_profile("Marketing1"))
            self.assertEqual(store.list_profiles(), [])

    def test_gui_parse_user_entries_assets_and_execute_scrape(self) -> None:
        parsed = gui_app.parse_user_entries(
            "# comment\n@mkbhd, @Dave2D\n\nhttps://www.youtube.com/@LinusTechTips\n"
        )
        self.assertEqual(
            parsed, ["@mkbhd", "@Dave2D", "https://www.youtube.com/@LinusTechTips"]
        )

        self.assertTrue(gui_app.LOGO_PNG_PATH.exists(), "Missing assets/app_logo.png")
        self.assertTrue(gui_app.LOGO_ICO_PATH.exists(), "Missing assets/app_logo.ico")

        mock_yt = MagicMock()
        mock_yt.channels.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "UC1234567890123456789012",
                    "snippet": {
                        "title": "Demo Creator",
                        "country": "US",
                        "defaultLanguage": "en",
                        "customUrl": "@democreator",
                        "description": "Email: demo@example.com",
                    },
                    "statistics": {
                        "hiddenSubscriberCount": False,
                        "subscriberCount": "45000",
                        "viewCount": "500000",
                        "videoCount": "1",
                    },
                    "topicDetails": {},
                    "contentDetails": {"relatedPlaylists": {"uploads": "UU123"}},
                }
            ]
        }
        mock_yt.playlistItems.return_value.list.return_value.execute.return_value = {
            "items": [{"contentDetails": {"videoId": "vid1"}}]
        }
        mock_yt.videos.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "vid1",
                    "snippet": {
                        "publishedAt": "2026-11-10T12:00:00Z",
                        "title": "Camera Review 2026",
                        "description": "Sponsored by LensCo.",
                    },
                    "statistics": {"viewCount": "12000"},
                    "contentDetails": {"duration": "PT10M00S"},
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            core, "build", return_value=mock_yt
        ):
            csv_path, audit_path = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="gui_smoke",
                timestamp_str="20261202_094500",
                include_audit=False,
            )
            self.assertIsNone(audit_path)
            summary = gui_app.YouTubeMarketingApp._execute_scrape(
                {
                    "mode": "channels",
                    "api_key": "test-key",
                    "output_csv": csv_path,
                    "audit_path": audit_path,
                    "channels": ["@democreator"],
                    "apply_filters": False,
                    "country": "US",
                    "min_subs": 10000,
                    "max_subs": 500000,
                    "max_videos": None,
                    "niche_keywords": None,
                }
            )
            self.assertEqual(len(summary["creators"]), 1)
            self.assertTrue(csv_path.exists())
            self.assertEqual(list(Path(tmpdir).glob("*_audit.*")), [])

    def test_multi_language_normalization_and_ui_summary(self) -> None:
        self.assertEqual(discovery_main.normalize_languages(["en", "es", "en"]), ["en", "es"])
        self.assertEqual(discovery_main.normalize_languages(["any"]), [])
        self.assertEqual(discovery_main.normalize_languages([]), [])
        self.assertEqual(gui_app.format_languages_summary([]), "Any Language (All)")
        self.assertEqual(
            gui_app.format_languages_summary(["en", "es"]),
            "English (en), Spanish (es)",
        )
        self.assertEqual(
            gui_app.format_languages_summary(["en", "es", "fr", "de"]),
            "English (en), Spanish (es) +2 more",
        )

    def test_resolve_output_paths_custom_dir_user_name_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir) / "nested" / "exports"
            csv_only, audit_none = core.resolve_output_paths(
                output_dir=str(custom_dir),
                output_name="no_audit_run",
                timestamp_str="20261202_093000",
            )
            self.assertEqual(csv_only.name, "no_audit_run_20261202_093000.csv")
            self.assertIsNone(audit_none)

            csv1, audit1 = core.resolve_output_paths(
                output_dir=str(custom_dir),
                output_name="my_campaign",
                timestamp_str="20261202_093000",
                include_audit=True,
            )
            self.assertEqual(csv1.parent, custom_dir)
            self.assertEqual(csv1.name, "my_campaign_20261202_093000.csv")
            self.assertIsNotNone(audit1)
            self.assertEqual(audit1.name, "my_campaign_20261202_093000_audit.txt")

            # Create the first file and ensure second run generates a new file name
            csv1.write_text("existing", encoding="utf-8")
            csv2, audit2 = core.resolve_output_paths(
                output_dir=str(custom_dir),
                output_name="my_campaign.csv",
                timestamp_str="20261202_093000",
                include_audit=True,
            )
            self.assertNotEqual(csv1, csv2)
            self.assertEqual(csv2.name, "my_campaign_20261202_093000_1.csv")
            self.assertIsNotNone(audit2)
            self.assertEqual(audit2.name, "my_campaign_20261202_093000_1_audit.txt")

    def test_resolve_output_paths_prompts_for_dir_and_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            answers = iter([tmpdir, "", "user_named_file"])
            csv_path, _ = core.resolve_output_paths(
                output_dir=None,
                output_name=None,
                input_fn=lambda _: next(answers),
                timestamp_str="20261202_093500",
            )
            self.assertEqual(csv_path.parent, Path(tmpdir))
            self.assertEqual(csv_path.name, "user_named_file_20261202_093500.csv")

    def test_export_to_csv_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "locked.csv"
            target.write_text("already here", encoding="utf-8")
            with self.assertRaises(core.OutputWriteError):
                core.export_to_csv([], target)


class TestErrorHandling(unittest.TestCase):
    def test_fatal_api_errors_raise_explicit_message(self) -> None:
        for reason, expected_phrase in [
            ("keyInvalid", "Invalid YouTube API key"),
            ("quotaExceeded", "daily quota exceeded"),
            ("accessNotConfigured", "not enabled"),
        ]:
            req = MagicMock()
            req.execute.side_effect = make_http_error(403, reason, f"Raw {reason}")
            with self.assertRaises(core.FatalYouTubeApiError) as ctx:
                core.execute_youtube_request(req, context="unit test", max_retries=0)
            self.assertIn(expected_phrase, str(ctx.exception))

    def test_transient_error_retries_then_succeeds(self) -> None:
        req = MagicMock()
        req.execute.side_effect = [
            make_http_error(429, "rateLimitExceeded", "Too many requests"),
            {"items": [{"id": "ok"}]},
        ]
        sleeps = []
        result = core.execute_youtube_request(
            req, context="retry test", max_retries=2, sleep_fn=sleeps.append
        )
        self.assertEqual(result, {"items": [{"id": "ok"}]})
        self.assertEqual(sleeps, [1.0])

    def test_transient_error_exhausted_raises_recoverable(self) -> None:
        req = MagicMock()
        req.execute.side_effect = make_http_error(503, "backendError", "Service unavailable")
        with self.assertRaises(core.RecoverableYouTubeApiError) as ctx:
            core.execute_youtube_request(
                req, context="videos.list batch 1", max_retries=1, sleep_fn=lambda _: None
            )
        self.assertIn("videos.list batch 1", str(ctx.exception))
        self.assertIn("HTTP 503", str(ctx.exception))


class TestDataQualityAndExtraction(unittest.TestCase):
    def test_extract_contact_details_dedups_emails_and_blocks_email_domains_from_links(self) -> None:
        bio = (
            "Reach us at HVACRVIDEOS@GMAIL.COM or hvacrvideos@gmail.com or info@acservicetech.com. "
            "Visit https://www.acservicetech.com and acservicetech.com/courses "
            "Call (555) 123-4567."
        )
        contacts = core.extract_contact_details(bio, [])
        self.assertEqual(contacts["emails"], "HVACRVIDEOS@GMAIL.COM, info@acservicetech.com")
        self.assertEqual(contacts["phones"], "(555) 123-4567")
        self.assertNotIn("gmail.com", contacts["links"].lower())
        self.assertEqual(
            contacts["links"],
            "https://www.acservicetech.com, acservicetech.com/courses",
        )

    def test_extract_sponsors_avoids_lowercase_www_false_positive(self) -> None:
        descriptions = [
            "Thanks to www.example.com for checking out the channel!",
            "This video is sponsored by MrCool for sending this unit.",
            "Use code SAVE10 at HomeDepot for 10% off.",
            "Thank you to everyone watching!",
        ]
        sponsors = core.extract_sponsors_from_descriptions(descriptions)
        self.assertEqual(sponsors, "HomeDepot, MrCool")

    def test_duration_and_shorts_classification(self) -> None:
        self.assertEqual(core.parse_iso8601_duration("PT45S"), 45)
        self.assertEqual(core.parse_iso8601_duration("PT12M34S"), 754)
        self.assertEqual(core.parse_iso8601_duration("PT1H2M3S"), 3723)

        self.assertTrue(core.is_youtube_short(45, "Quick tip", ""))
        self.assertTrue(core.is_youtube_short(120, "Fix leak #shorts", ""))
        self.assertFalse(core.is_youtube_short(120, "2 minute review", "Full breakdown"))
        self.assertFalse(core.is_youtube_short(600, "Full AC install #shorts", ""))

    def test_check_is_tech_niche_avoids_bio_false_positive(self) -> None:
        fishing_snippet = {
            "title": "Creek Fishing Adventures",
            "description": "I quit my fulltime HVAC job to fish small creeks!",
        }
        fishing_topics = {
            "topicCategories": ["https://en.wikipedia.org/wiki/Lifestyle_(sociology)"]
        }
        fishing_titles = ["BFS Topwater Fishing Small Creek!", "Creek Bass Catch"]
        self.assertFalse(
            core.check_is_tech_niche(fishing_snippet, fishing_topics, fishing_titles)
        )

        hvac_snippet = {"title": "Scott Allison", "description": "Tradesman"}
        hvac_titles = ["Mini split review 2026", "Inverter heat pump test"]
        self.assertTrue(core.check_is_tech_niche(hvac_snippet, {}, hvac_titles))

    def test_csv_formula_injection_sanitization(self) -> None:
        self.assertEqual(core.sanitize_csv_cell("=CMD()"), "'=CMD()")
        self.assertEqual(core.sanitize_csv_cell("+1234"), "'+1234")
        self.assertEqual(core.sanitize_csv_cell("-SUM(A1)"), "'-SUM(A1)")
        self.assertEqual(core.sanitize_csv_cell("@taddydigest"), "'@taddydigest")
        self.assertEqual(core.sanitize_csv_cell("https://www.youtube.com/@taddydigest"), "https://www.youtube.com/@taddydigest")
        self.assertEqual(core.sanitize_csv_cell(42), 42)


class TestEndToEndMockedRuns(unittest.TestCase):
    def _build_mock_youtube(self) -> MagicMock:
        yt = MagicMock()
        yt.search.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "snippet": {
                        "channelId": "UC1234567890123456789012",
                        "title": "Best Mini Split Review",
                    }
                }
            ]
        }
        yt.channels.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "UC1234567890123456789012",
                    "snippet": {
                        "title": "HVAC Pro Reviews",
                        "country": "US",
                        "defaultLanguage": "en",
                        "customUrl": "@hvacproreviews",
                        "description": "Email: HVAC@Example.com hvac@example.com\nhttps://hvacpro.example.com",
                    },
                    "statistics": {
                        "hiddenSubscriberCount": False,
                        "subscriberCount": "50000",
                        "viewCount": "2000000",
                        "videoCount": "2",
                    },
                    "topicDetails": {},
                    "contentDetails": {"relatedPlaylists": {"uploads": "UU123"}},
                }
            ]
        }
        yt.playlistItems.return_value.list.return_value.execute.return_value = {
            "items": [
                {"contentDetails": {"videoId": "vid_long"}},
                {"contentDetails": {"videoId": "vid_short"}},
            ]
        }
        yt.videos.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "vid_long",
                    "snippet": {
                        "publishedAt": "2026-11-10T12:00:00Z",
                        "title": "Inverter Mini Split Review (240V SEER2)",
                        "description": "Sponsored by CoolBrand. 12000 BTU $999",
                    },
                    "statistics": {"viewCount": "15000"},
                    "contentDetails": {"duration": "PT15M00S"},
                },
                {
                    "id": "vid_short",
                    "snippet": {
                        "publishedAt": "2026-11-20T12:00:00Z",
                        "title": "Quick flare tip #shorts",
                        "description": "Thanks to www.example.com",
                    },
                    "statistics": {"viewCount": "500000"},
                    "contentDetails": {"duration": "PT35S"},
                },
            ]
        }
        return yt

    def test_discovery_main_exports_csv_only_by_default_and_txt_audit_when_enabled(self) -> None:
        mock_yt = self._build_mock_youtube()
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            core, "build", return_value=mock_yt
        ), patch.object(
            discovery_main, "QuotaTracker", lambda: run_state.QuotaTracker(store_dir=Path(tmpdir) / "state")
        ), patch.object(
            discovery_main, "CheckpointStore", lambda: run_state.CheckpointStore(store_dir=Path(tmpdir) / "state")
        ):
            # Default: no audit file created
            rc_default = discovery_main.main(
                [
                    "--api-key",
                    "test-key-abc",
                    "--output-dir",
                    tmpdir,
                    "--output-name",
                    "default_run",
                    "--queries",
                    "mini split review",
                    "--max-pages",
                    "1",
                ]
            )
            self.assertEqual(rc_default, 0)
            self.assertEqual(len(list(Path(tmpdir).glob("default_run_*.csv"))), 1)
            self.assertEqual(len(list(Path(tmpdir).glob("default_run_*_audit.*"))), 0)

            # Enabled: .txt audit report created
            rc = discovery_main.main(
                [
                    "--api-key",
                    "test-key-abc",
                    "--output-dir",
                    tmpdir,
                    "--output-name",
                    "discovery_run",
                    "--queries",
                    "mini split review",
                    "--max-pages",
                    "1",
                    "--audit-report",
                ]
            )
            self.assertEqual(rc, 0)
            csv_files = list(Path(tmpdir).glob("discovery_run_*.csv"))
            audit_files = list(Path(tmpdir).glob("discovery_run_*_audit.txt"))
            self.assertEqual(len(csv_files), 1)
            self.assertEqual(len(audit_files), 1)

            with open(csv_files[0], mode="r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["Schema Version"], core.SCHEMA_VERSION)
            self.assertEqual(row["Long-Form Videos Scanned"], "1")
            self.assertEqual(row["Shorts Scanned"], "1")
            self.assertEqual(row["Recent 50 Long-Form - Top 10 Average Views"], "15000")
            self.assertEqual(row["Popular Top 10 Average Views"], "257500")
            self.assertEqual(row["Sponsorship"], "CoolBrand")
            self.assertEqual(row["Contact Emails"], "HVAC@Example.com")
            self.assertEqual(row["Website / Social Links"], "https://hvacpro.example.com")
            self.assertEqual(row["Scan Status"], "Complete")

            audit_text = audit_files[0].read_text(encoding="utf-8")
            self.assertIn("RUN AUDIT REPORT", audit_text)
            self.assertIn("QUOTA CONSUMPTION", audit_text)
            self.assertNotIn("test-key-abc", audit_text)

    def test_targeted_main_exports_only_user_channels(self) -> None:
        mock_yt = self._build_mock_youtube()
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            core, "build", return_value=mock_yt
        ), patch.object(
            analyze_target_creators, "QuotaTracker", lambda: run_state.QuotaTracker(store_dir=Path(tmpdir) / "state")
        ), patch.object(
            analyze_target_creators, "CheckpointStore", lambda: run_state.CheckpointStore(store_dir=Path(tmpdir) / "state")
        ):
            rc = analyze_target_creators.main(
                [
                    "--api-key",
                    "test-key-abc",
                    "--output-dir",
                    tmpdir,
                    "--output-name",
                    "targeted_run",
                    "--channels",
                    "https://www.youtube.com/@hvacproreviews",
                ]
            )
            self.assertEqual(rc, 0)
            csv_files = list(Path(tmpdir).glob("targeted_run_*.csv"))
            self.assertEqual(len(csv_files), 1)
            # Only the 1 user-supplied handle should be looked up (no hardcoded list)
            self.assertEqual(
                mock_yt.channels.return_value.list.call_count,
                1,
            )

    def test_resolve_queries_and_channels_from_prompt_and_files(self) -> None:
        self.assertEqual(
            discovery_main.resolve_search_queries(
                None, None, input_fn=lambda _: "camera review, laptop review"
            ),
            ["camera review", "laptop review"],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            ch_file = Path(tmpdir) / "channels.txt"
            ch_file.write_text("# comment\n@mkbhd\nhttps://www.youtube.com/@LinusTechTips\n", encoding="utf-8")
            self.assertEqual(
                analyze_target_creators.resolve_channel_inputs(
                    None, None, input_fn=lambda _: str(ch_file)
                ),
                ["@mkbhd", "https://www.youtube.com/@LinusTechTips"],
            )
            self.assertEqual(
                analyze_target_creators.resolve_channel_inputs(
                    ["@custom1"], ch_file
                ),
                ["@custom1", "@mkbhd", "https://www.youtube.com/@LinusTechTips"],
            )

    def test_parse_pasted_markdown_modash_headers_and_tab_rows(self) -> None:
        raw_pasted = (
            "Youtube handle\n"
            "[@KoolinwithKrauss](https://www.youtube.com/channel/UCam5-STAaS2ddkKEYF9w8RA)\n"
            "[@HVACTechTapes](https://marketer.modash.io/inbox/personal)\n"
            "@OleYankeeFarm\n"
            "[@ВанекнаГавайях](https://www.youtube.com/channel/UCWnEXcL1VQqxSdvjJQ_BXvg)\n"
            "[@StephenCox.](https://www.youtube.com/channel/UCXkPZYO5clqp8WmKaQo-Rbw)\n"
            "@TwoCol\thttps://www.youtube.com/channel/UC1234567890123456789012\n"
        )
        entries = gui_app.parse_channel_entries(raw_pasted)
        self.assertEqual(
            entries,
            [
                "[@KoolinwithKrauss](https://www.youtube.com/channel/UCam5-STAaS2ddkKEYF9w8RA)",
                "[@HVACTechTapes](https://marketer.modash.io/inbox/personal)",
                "@OleYankeeFarm",
                "[@ВанекнаГавайях](https://www.youtube.com/channel/UCWnEXcL1VQqxSdvjJQ_BXvg)",
                "[@StephenCox.](https://www.youtube.com/channel/UCXkPZYO5clqp8WmKaQo-Rbw)",
                "https://www.youtube.com/channel/UC1234567890123456789012",
            ],
        )

        parsed = [analyze_target_creators.parse_channel_identifier(item) for item in entries]
        self.assertEqual(
            parsed,
            [
                ("id", "UCam5-STAaS2ddkKEYF9w8RA"),
                ("handle", "@HVACTechTapes"),
                ("handle", "@OleYankeeFarm"),
                ("id", "UCWnEXcL1VQqxSdvjJQ_BXvg"),
                ("id", "UCXkPZYO5clqp8WmKaQo-Rbw"),
                ("id", "UC1234567890123456789012"),
            ],
        )
        self.assertEqual(
            analyze_target_creators.parse_channel_identifier("https://marketer.modash.io/inbox/personal"),
            ("invalid", ""),
        )
        self.assertEqual(
            analyze_target_creators.parse_channel_identifier("Youtube handle"),
            ("invalid", ""),
        )

    def test_resolve_existing_directory_and_gui_collect_run_params_nonblocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_nested = Path(tmpdir) / "missing_parent" / "output"
            self.assertEqual(
                gui_app.resolve_existing_directory(str(missing_nested)),
                str(Path(tmpdir)),
            )

            # Build a lightweight app double without launching a Flet session
            app = gui_app.YouTubeMarketingApp.__new__(gui_app.YouTubeMarketingApp)
            app.active_mode = "channels"
            app.onetime_switch = MagicMock(value=True)
            app.onetime_field = MagicMock(value="AIzaTestKey123456")
            app.profile_dropdown = MagicMock(value=None)
            app.output_dir_field = MagicMock(value=tmpdir)
            app.output_name_field = MagicMock(value="")
            app.audit_report_checkbox = MagicMock(value=False)
            app.channels_field = MagicMock(
                value=(
                    "Youtube handle\n"
                    "[@KoolinwithKrauss](https://www.youtube.com/channel/UCam5-STAaS2ddkKEYF9w8RA)\n"
                    "[@HVACTechTapes](https://marketer.modash.io/inbox/personal)\n"
                )
            )
            app.ch_apply_filters = MagicMock(value=False)
            app.ch_country_field = MagicMock(value="US")
            app.ch_min_subs_field = MagicMock(value="")
            app.ch_max_subs_field = MagicMock(value="")
            app.ch_max_videos_field = MagicMock(value="")
            app.ch_niche_field = MagicMock(value="")
            app.enrich_contacts_checkbox = MagicMock(value=True)

            # Must raise ConfigError immediately without blocking on stdin even if isatty() is True
            fake_stdin = MagicMock()
            fake_stdin.isatty.return_value = True
            with patch.object(sys, "stdin", fake_stdin), patch(
                "builtins.input", side_effect=AssertionError("GUI must never prompt on stdin")
            ):
                with self.assertRaises(core.ConfigError):
                    app._collect_run_params()

            app.output_name_field.value = "hvac_audit"
            params = app._collect_run_params()
            self.assertEqual(params["mode"], "channels")
            self.assertEqual(len(params["channels"]), 2)
            self.assertFalse(params["apply_filters"])
            self.assertEqual(params["min_subs"], 0)
            self.assertEqual(params["max_subs"], 0)
            self.assertTrue(params["enrich_contacts"])

    def test_youtube_about_links_and_website_contact_enrichment(self) -> None:
        # 1. Obfuscated email extraction in text
        obfuscated = core.extract_emails_from_text(
            "Business: sponsors [at] coolhvac (dot) com and noreply@coolhvac.com"
        )
        self.assertEqual(obfuscated, ["sponsors@coolhvac.com"])

        # 2. Cloudflare data-cfemail decoding (key=0x41, 'a@b.co' -> 20 00 23 6f 22 2e)
        encoded = "41" + "".join(f"{ord(ch) ^ 0x41:02x}" for ch in "team@hvacsite.org")
        self.assertEqual(core.decode_cfemail(encoded), "team@hvacsite.org")

        # 3. ytInitialData parsing + youtube.com/redirect unwrapping
        about_html = (
            "<html><script>var ytInitialData = "
            + json.dumps(
                {
                    "header": {
                        "aboutChannelViewModel": {
                            "links": [
                                {
                                    "channelExternalLinkViewModel": {
                                        "title": {"content": "Website"},
                                        "link": {
                                            "content": "coolhvac.org",
                                            "commandRuns": [
                                                {
                                                    "onTap": {
                                                        "innertubeCommand": {
                                                            "urlEndpoint": {
                                                                "url": "https://www.youtube.com/redirect?q=https%3A%2F%2Fcoolhvac.org"
                                                            }
                                                        }
                                                    }
                                                }
                                            ],
                                        },
                                    }
                                },
                                {
                                    "channelExternalLinkViewModel": {
                                        "title": {"content": "Instagram"},
                                        "link": {
                                            "commandRuns": [
                                                {
                                                    "onTap": {
                                                        "innertubeCommand": {
                                                            "urlEndpoint": {
                                                                "url": "https://www.youtube.com/redirect?q=https%3A%2F%2Fwww.instagram.com%2Fcoolhvac"
                                                            }
                                                        }
                                                    }
                                                }
                                            ]
                                        },
                                    }
                                },
                            ]
                        }
                    }
                }
            )
            + ";</script></html>"
        )
        parsed_about_links = core.extract_youtube_about_links(about_html)
        self.assertEqual(
            parsed_about_links,
            ["https://coolhvac.org", "https://www.instagram.com/coolhvac"],
        )

        # 4. Multi-hop enrichment: /about -> creator homepage -> /contact page
        pages = {
            "https://www.youtube.com/@coolhvac/about": (200, "https://www.youtube.com/@coolhvac/about", about_html),
            "https://coolhvac.org": (
                200,
                "https://coolhvac.org/",
                '<html><body><h1>Cool HVAC</h1><a href="/contact">Contact Us</a>'
                '<script>var x="fake@example.com";</script></body></html>',
            ),
            "https://coolhvac.org/contact": (
                200,
                "https://coolhvac.org/contact",
                '<html><body><a href="mailto:bookings@coolhvac.org?subject=Sponsor">Email</a>'
                '<a href="tel:+1-555-234-5678">Call</a></body></html>',
            ),
        }

        base_contacts = core.extract_contact_details("No email in YouTube bio", [])
        enriched, rate_limited = core.enrich_contacts_from_web(
            channel_id="UC1234567890123456789012",
            custom_url="@coolhvac",
            contacts=base_contacts,
            fetch_fn=lambda url: pages.get(url),
            sleep_fn=lambda _: None,
        )
        self.assertFalse(rate_limited)
        self.assertEqual(enriched["emails"], "bookings@coolhvac.org")
        self.assertEqual(enriched["phones"], "+1-555-234-5678")
        self.assertEqual(enriched["contact_page_url"], "https://coolhvac.org/contact")
        self.assertIn("https://coolhvac.org", enriched["links"])
        self.assertEqual(enriched["contact_source"], "YouTube About + Website")

        # 5. Rate-limit detection on /about stops cleanly without raising
        _, limited = core.fetch_youtube_about_links(
            channel_id="UC1234567890123456789012",
            custom_url="@coolhvac",
            fetch_fn=lambda _: (429, "https://www.youtube.com/@coolhvac/about", ""),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(limited)


class TestQuotaTrackerAndResumableRuns(unittest.TestCase):
    def _make_channel_item(self, idx: int) -> dict:
        cid = f"UC{idx:022d}"
        return {
            "id": cid,
            "snippet": {
                "title": f"Creator {idx}",
                "country": "US",
                "defaultLanguage": "en",
                "customUrl": f"@creator{idx}",
                "description": f"Email: creator{idx}@example.com",
            },
            "statistics": {
                "hiddenSubscriberCount": False,
                "subscriberCount": str(10_000 + idx * 1000),
                "viewCount": "100000",
                "videoCount": "1",
            },
            "topicDetails": {},
            "contentDetails": {"relatedPlaylists": {"uploads": f"UU{idx:022d}"}},
        }

    def test_quota_tracker_per_key_persistence_and_pacific_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            current_day = ["2026-12-07"]
            tracker = run_state.QuotaTracker(
                store_dir=Path(tmpdir),
                general_limit=10_000,
                search_limit=100,
                date_fn=lambda: current_day[0],
            )
            snap_a = tracker.get_snapshot("AIzaKeyAlpha1111")
            self.assertEqual(snap_a.effective_general_used, 0)
            self.assertEqual(snap_a.general_remaining, 10_000)

            tracker.record_usage("AIzaKeyAlpha1111", bucket="general", units=150, flush_now=True)
            tracker.record_usage("AIzaKeyAlpha1111", bucket="search", units=3, flush_now=True)
            tracker.record_usage("AIzaKeyBeta22222", bucket="general", units=25, flush_now=True)

            # Reload from disk and verify per-key isolation
            reloaded = run_state.QuotaTracker(
                store_dir=Path(tmpdir),
                general_limit=10_000,
                search_limit=100,
                date_fn=lambda: current_day[0],
            )
            self.assertEqual(reloaded.get_snapshot("AIzaKeyAlpha1111").effective_general_used, 150)
            self.assertEqual(reloaded.get_snapshot("AIzaKeyAlpha1111").effective_search_used, 3)
            self.assertEqual(reloaded.get_snapshot("AIzaKeyBeta22222").effective_general_used, 25)

            # Exhaustion marks key full
            reloaded.mark_exhausted("AIzaKeyAlpha1111", bucket="general")
            self.assertTrue(reloaded.get_snapshot("AIzaKeyAlpha1111").general_exhausted)
            self.assertFalse(reloaded.can_consume("AIzaKeyAlpha1111", bucket="general", units=1))
            self.assertTrue(reloaded.can_consume("AIzaKeyBeta22222", bucket="general", units=1))

            # Midnight Pacific Time rollover resets daily usage
            current_day[0] = "2026-12-08"
            after_midnight = reloaded.get_snapshot("AIzaKeyAlpha1111")
            self.assertEqual(after_midnight.effective_general_used, 0)
            self.assertFalse(after_midnight.general_exhausted)
            self.assertEqual(after_midnight.effective_search_used, 0)

    def test_targeted_job_stops_at_quota_and_resumes_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            tracker = run_state.QuotaTracker(store_dir=tmp_path, general_limit=7)
            cp_store = run_state.CheckpointStore(store_dir=tmp_path)

            channels_by_handle = {f"@creator{i}": self._make_channel_item(i) for i in range(1, 6)}
            playlist_calls: list[str] = []
            handle_calls: list[str] = []

            yt = MagicMock()

            def channels_list(**kwargs):
                req = MagicMock()
                h = kwargs.get("forHandle")

                def do_exec():
                    handle_calls.append(h)
                    ch = channels_by_handle.get(h)
                    return {"items": [ch] if ch else []}

                req.execute.side_effect = do_exec
                return req

            def playlist_list(**kwargs):
                req = MagicMock()
                pid = kwargs["playlistId"]

                def do_exec():
                    playlist_calls.append(pid)
                    return {"items": [{"contentDetails": {"videoId": f"vid_{pid}"}}]}

                req.execute.side_effect = do_exec
                return req

            def videos_list(**kwargs):
                req = MagicMock()
                vid = kwargs["id"]
                req.execute.return_value = {
                    "items": [
                        {
                            "id": vid,
                            "snippet": {
                                "publishedAt": "2026-11-10T12:00:00Z",
                                "title": "Long video",
                                "description": "",
                            },
                            "statistics": {"viewCount": "5000"},
                            "contentDetails": {"duration": "PT8M00S"},
                        }
                    ]
                }
                return req

            yt.channels.return_value.list.side_effect = channels_list
            yt.playlistItems.return_value.list.side_effect = playlist_list
            yt.videos.return_value.list.side_effect = videos_list

            initial_state = analyze_target_creators.build_targeted_initial_state(
                raw_inputs=[f"@creator{i}" for i in range(1, 6)],
                output_dir=tmpdir,
                base_output_name="large_batch",
                include_audit=False,
                apply_filters=False,
                country="US",
                min_subs=0,
                max_subs=0,
                max_videos=None,
                niche_keywords=None,
                enrich_contacts=False,
            )

            # Run 1 with Key A (limit 7 units -> 5 handles resolved = 5 units,
            # Creator 1 analyzed = 2 units -> total 7 units; stops cleanly before Creator 2!)
            csv1, _ = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="large_batch",
                timestamp_str="20261207_090000",
                input_fn=lambda _: "",
            )
            with core.quota_runtime_scope(tracker, "KeyAlpha1111"):
                summary1 = analyze_target_creators.run_targeted_job(
                    youtube=yt,
                    state=initial_state,
                    output_csv=csv1,
                    checkpoint_store=cp_store,
                )

            self.assertEqual(summary1["status"], "paused_quota")
            self.assertIsNotNone(summary1["checkpoint_id"])
            self.assertEqual(len(summary1["creators"]), 1)
            self.assertEqual(summary1["remaining_count"], 4)
            self.assertTrue(csv1.exists())
            self.assertEqual(tracker.get_snapshot("KeyAlpha1111").effective_general_used, 7)

            # Run 2: Resume with Key B (limit 100 units)
            tracker_resume = run_state.QuotaTracker(store_dir=tmp_path, general_limit=100)
            loaded_state = cp_store.load(summary1["checkpoint_id"])
            csv2, _ = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="large_batch",
                timestamp_str="20261207_090500",
                input_fn=lambda _: "",
            )
            with core.quota_runtime_scope(tracker_resume, "KeyBeta22222"):
                summary2 = analyze_target_creators.run_targeted_job(
                    youtube=yt,
                    state=loaded_state,
                    output_csv=csv2,
                    checkpoint_store=cp_store,
                )

            self.assertEqual(summary2["status"], "completed")
            self.assertIsNone(summary2["checkpoint_id"])
            self.assertEqual(len(summary2["creators"]), 5)
            # Checkpoints cleaned up on completion
            self.assertEqual(cp_store.list_summaries(), [])
            # Verify each handle & playlist was only processed once across both runs!
            self.assertEqual(len(handle_calls), 5)
            self.assertEqual(len(playlist_calls), 5)

            with open(csv2, mode="r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 5)

    def test_youtube_403_quota_exceeded_marks_key_exhausted_and_pauses(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            tracker = run_state.QuotaTracker(store_dir=tmp_path, general_limit=10_000)
            cp_store = run_state.CheckpointStore(store_dir=tmp_path)

            yt = MagicMock()
            req1 = MagicMock()
            req1.execute.return_value = {"items": [self._make_channel_item(1)]}
            req2 = MagicMock()
            req2.execute.side_effect = make_http_error(403, "quotaExceeded", "Quota exceeded")
            yt.channels.return_value.list.side_effect = [req1, req2]
            yt.playlistItems.return_value.list.return_value.execute.return_value = {
                "items": [{"contentDetails": {"videoId": "vid1"}}]
            }
            yt.videos.return_value.list.return_value.execute.return_value = {
                "items": [
                    {
                        "id": "vid1",
                        "snippet": {"publishedAt": "2026-11-10T12:00:00Z", "title": "Vid", "description": ""},
                        "statistics": {"viewCount": "5000"},
                        "contentDetails": {"duration": "PT8M00S"},
                    }
                ]
            }

            state = analyze_target_creators.build_targeted_initial_state(
                raw_inputs=["@creator1", "@creator2"],
                output_dir=tmpdir,
                base_output_name="api_403_test",
                include_audit=False,
                apply_filters=False,
                country="US",
                min_subs=0,
                max_subs=0,
                max_videos=None,
                niche_keywords=None,
                enrich_contacts=False,
            )
            csv_path, _ = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="api_403_test",
                timestamp_str="20261207_091000",
                input_fn=lambda _: "",
            )
            with core.quota_runtime_scope(tracker, "ExternalUsedKey999"):
                summary = analyze_target_creators.run_targeted_job(
                    youtube=yt,
                    state=state,
                    output_csv=csv_path,
                    checkpoint_store=cp_store,
                )

            self.assertEqual(summary["status"], "paused_quota")
            snap = tracker.get_snapshot("ExternalUsedKey999")
            self.assertTrue(snap.general_exhausted)
            self.assertEqual(snap.effective_general_used, 10_000)

    def test_gui_quota_bar_renders_counts_and_colors(self) -> None:
        app = gui_app.YouTubeMarketingApp.__new__(gui_app.YouTubeMarketingApp)
        app.quota_bar = MagicMock()
        app.quota_count_text = MagicMock()
        app.quota_sub_text = MagicMock()

        app._render_quota_snapshot(
            run_state.QuotaSnapshot(
                key_fingerprint="abc123",
                pacific_date="2026-12-07",
                general_used=0,
                general_limit=10_000,
                general_exhausted=False,
                search_used=0,
                search_limit=100,
                search_exhausted=False,
            )
        )
        self.assertEqual(app.quota_bar.value, 0.0)
        self.assertEqual(app.quota_count_text.value, "0 / 10,000")

        app._render_quota_snapshot(
            run_state.QuotaSnapshot(
                key_fingerprint="abc123",
                pacific_date="2026-12-07",
                general_used=10_000,
                general_limit=10_000,
                general_exhausted=True,
                search_used=4,
                search_limit=100,
                search_exhausted=False,
            )
        )
        self.assertEqual(app.quota_bar.value, 1.0)
        self.assertEqual(app.quota_count_text.value, "10,000 / 10,000")
        self.assertEqual(app.quota_bar.color, gui_app.YT_RED)

    def test_zlib_decompression_error_retries_identity_and_never_crashes(self) -> None:
        req = MagicMock()
        req.headers = {}
        req.execute.side_effect = [
            zlib.error("Error -3 while decompressing data: incorrect header check"),
            {"items": [{"id": "UC_OK"}]},
        ]
        result = core.execute_youtube_request(
            req, context="zlib retry test", max_retries=2, sleep_fn=lambda _: None
        )
        self.assertEqual(result, {"items": [{"id": "UC_OK"}]})
        self.assertEqual(req.headers.get("accept-encoding"), "identity")

        # Exhausted retries raises RecoverableYouTubeApiError rather than uncaught zlib.error
        bad_req = MagicMock()
        bad_req.headers = {}
        bad_req.execute.side_effect = zlib.error(
            "Error -3 while decompressing data: incorrect header check"
        )
        with self.assertRaises(core.RecoverableYouTubeApiError):
            core.execute_youtube_request(
                bad_req, context="zlib exhausted", max_retries=1, sleep_fn=lambda _: None
            )

    def test_unexpected_mid_run_error_saves_partial_csv_checkpoint_and_error_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cp_store = run_state.CheckpointStore(store_dir=tmp_path)
            tracker = run_state.QuotaTracker(store_dir=tmp_path, general_limit=10_000)

            channels_by_handle = {
                "@creator1": self._make_channel_item(1),
                "@creator2": self._make_channel_item(2),
            }
            yt = MagicMock()

            def channels_list(**kwargs):
                req = MagicMock()
                h = kwargs.get("forHandle")
                req.execute.side_effect = lambda: {
                    "items": [channels_by_handle[h]] if h in channels_by_handle else []
                }
                return req

            def playlist_list(**kwargs):
                req = MagicMock()
                pid = kwargs["playlistId"]
                if pid == f"UU{2:022d}":
                    req.execute.side_effect = RuntimeError("Unexpected mid-run failure")
                else:
                    req.execute.return_value = {"items": [{"contentDetails": {"videoId": "vid1"}}]}
                return req

            yt.channels.return_value.list.side_effect = channels_list
            yt.playlistItems.return_value.list.side_effect = playlist_list
            yt.videos.return_value.list.return_value.execute.return_value = {
                "items": [
                    {
                        "id": "vid1",
                        "snippet": {"publishedAt": "2026-11-10T12:00:00Z", "title": "Vid", "description": ""},
                        "statistics": {"viewCount": "5000"},
                        "contentDetails": {"duration": "PT8M00S"},
                    }
                ]
            }

            state = analyze_target_creators.build_targeted_initial_state(
                raw_inputs=["@creator1", "@creator2"],
                output_dir=tmpdir,
                base_output_name="err_save_test",
                include_audit=False,
                apply_filters=False,
                country="US",
                min_subs=0,
                max_subs=0,
                max_videos=None,
                niche_keywords=None,
                enrich_contacts=False,
            )
            csv_path, _ = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="err_save_test",
                timestamp_str="20261207_093000",
                input_fn=lambda _: "",
            )
            with core.quota_runtime_scope(tracker, "KeyErrSave1111"):
                summary = analyze_target_creators.run_targeted_job(
                    youtube=yt,
                    state=state,
                    output_csv=csv_path,
                    checkpoint_store=cp_store,
                )

            self.assertEqual(summary["status"], "paused_error")
            self.assertEqual(len(summary["creators"]), 1)
            self.assertTrue(csv_path.exists())
            self.assertIsNotNone(summary["checkpoint_id"])
            self.assertIsNotNone(summary["error_log_path"])
            self.assertTrue(summary["error_log_path"].exists())
            err_text = summary["error_log_path"].read_text(encoding="utf-8")
            self.assertIn("Unexpected mid-run failure", err_text)

    def test_auto_cycle_saved_api_keys_completes_across_multiple_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            vault = InMemoryKeyring()
            key_store = api_key_store.ApiKeyStore(store_dir=tmp_path, keyring_backend=vault)
            key_store.add_or_update_profile("KeyOne", "AIzaCycleKeyOne1111", set_active=True)
            key_store.add_or_update_profile("KeyTwo", "AIzaCycleKeyTwo2222", set_active=False)

            tracker = run_state.QuotaTracker(store_dir=tmp_path, general_limit=7)
            cp_store = run_state.CheckpointStore(store_dir=tmp_path)

            channels_by_handle = {f"@creator{i}": self._make_channel_item(i) for i in range(1, 5)}
            yt = MagicMock()

            def channels_list(**kwargs):
                req = MagicMock()
                h = kwargs.get("forHandle")
                req.execute.side_effect = lambda: {
                    "items": [channels_by_handle[h]] if h in channels_by_handle else []
                }
                return req

            yt.channels.return_value.list.side_effect = channels_list
            yt.playlistItems.return_value.list.return_value.execute.return_value = {
                "items": [{"contentDetails": {"videoId": "vid1"}}]
            }
            yt.videos.return_value.list.return_value.execute.return_value = {
                "items": [
                    {
                        "id": "vid1",
                        "snippet": {"publishedAt": "2026-11-10T12:00:00Z", "title": "Vid", "description": ""},
                        "statistics": {"viewCount": "5000"},
                        "contentDetails": {"duration": "PT8M00S"},
                    }
                ]
            }

            csv_path, _ = core.resolve_output_paths(
                output_dir=tmpdir,
                output_name="auto_cycle",
                timestamp_str="20261207_093500",
                input_fn=lambda _: "",
            )
            switched_events: list[str] = []
            with patch.object(core, "build", return_value=yt):
                summary = gui_app.YouTubeMarketingApp._execute_scrape(
                    params={
                        "mode": "channels",
                        "api_key": "AIzaCycleKeyOne1111",
                        "output_csv": csv_path,
                        "audit_path": None,
                        "base_output_name": "auto_cycle",
                        "channels": [f"@creator{i}" for i in range(1, 5)],
                        "apply_filters": False,
                        "country": "US",
                        "min_subs": 0,
                        "max_subs": 0,
                        "max_videos": None,
                        "niche_keywords": None,
                        "enrich_contacts": False,
                    },
                    quota_tracker=tracker,
                    checkpoint_store=cp_store,
                    key_store=key_store,
                    auto_cycle_keys=True,
                    on_key_switched=lambda label, _k, _s: switched_events.append(label),
                )

            self.assertEqual(summary["status"], "completed")
            self.assertEqual(len(summary["creators"]), 4)
            self.assertEqual(switched_events, ["KeyTwo"])
            self.assertEqual(summary["cycled_profiles"], ["KeyTwo"])
            self.assertEqual(cp_store.list_summaries(), [])
            self.assertTrue(tracker.get_snapshot("AIzaCycleKeyOne1111").general_exhausted)
            self.assertLessEqual(tracker.get_snapshot("AIzaCycleKeyTwo2222").effective_general_used, 7)


class TestAppUpdater(unittest.TestCase):
    def test_version_comparison(self) -> None:
        self.assertTrue(app_updater.is_newer_version("v2.2.0", "2.1.0"))
        self.assertTrue(app_updater.is_newer_version("2.10.0", "2.2.0"))
        self.assertTrue(app_updater.is_newer_version("2.2.0", "2.2.0-beta.1"))
        self.assertFalse(app_updater.is_newer_version("v2.1.0", "2.1.0"))
        self.assertFalse(app_updater.is_newer_version("2.0.9", "2.1.0"))

    def test_check_for_github_update_available_and_skip(self) -> None:
        release_payload = {
            "tag_name": "v2.2.0",
            "name": "YouTube Creator Finder v2.2.0",
            "body": "- Optional update improvements",
            "html_url": "https://github.com/Aditya7210/YouTube-Scrapper/releases/tag/v2.2.0",
            "assets": [
                {
                    "name": "YouTubeCreatorFinder.exe",
                    "browser_download_url": "https://example.com/YouTubeCreatorFinder.exe",
                    "size": 12345678,
                },
                {
                    "name": "YouTubeCreatorFinder.exe.sha256",
                    "browser_download_url": "https://example.com/YouTubeCreatorFinder.exe.sha256",
                    "size": 90,
                },
            ],
        }
        raw = json.dumps(release_payload).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmpdir:
            prefs = app_updater.UpdaterPrefsStore(state_dir=Path(tmpdir))
            res = app_updater.check_for_github_update(
                current_version="2.1.0",
                prefs_store=prefs,
                http_get_bytes=lambda _url, _to: (200, raw),
            )
            self.assertEqual(res.status, "update_available")
            self.assertEqual(res.latest_version, "2.2.0")
            self.assertEqual(res.download_url, "https://example.com/YouTubeCreatorFinder.exe")
            self.assertEqual(
                res.checksum_url,
                "https://example.com/YouTubeCreatorFinder.exe.sha256",
            )

            prefs.set_skipped_version("2.2.0")
            skipped = app_updater.check_for_github_update(
                current_version="2.1.0",
                prefs_store=prefs,
                http_get_bytes=lambda _url, _to: (200, raw),
            )
            self.assertEqual(skipped.status, "skipped")

            manual = app_updater.check_for_github_update(
                current_version="2.1.0",
                ignore_skipped=True,
                prefs_store=prefs,
                http_get_bytes=lambda _url, _to: (200, raw),
            )
            self.assertEqual(manual.status, "update_available")

    def test_check_for_github_update_404_and_network_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs = app_updater.UpdaterPrefsStore(state_dir=Path(tmpdir))
            no_rel = app_updater.check_for_github_update(
                current_version="2.1.0",
                prefs_store=prefs,
                http_get_bytes=lambda _url, _to: (404, b'{"message":"Not Found"}'),
            )
            self.assertEqual(no_rel.status, "up_to_date")
            self.assertIn("No GitHub Releases", no_rel.release_notes)

            def failing_fetch(_url: str, _to: float):
                raise app_updater.UpdateError("offline")

            err = app_updater.check_for_github_update(
                current_version="2.1.0",
                prefs_store=prefs,
                http_get_bytes=failing_fetch,
            )
            self.assertEqual(err.status, "error")
            self.assertIn("offline", err.error_message)

    def test_download_and_verify_update_sha256_and_pe_header(self) -> None:
        valid_exe = b"MZ" + b"\x00" * 128
        expected_sha = hashlib.sha256(valid_exe).hexdigest()
        sha_text = f"{expected_sha}  YouTubeCreatorFinder.exe\n".encode("utf-8")

        def stream_bytes(payload: bytes):
            def _stream(_url: str, target: Path, progress_cb) -> None:
                target.write_bytes(payload)
                if progress_cb:
                    progress_cb(len(payload), len(payload))

            return _stream

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "YouTubeCreatorFinder.update_new.exe"
            out = app_updater.download_and_verify_update(
                download_url="https://example.com/YouTubeCreatorFinder.exe",
                dest_path=dest,
                checksum_url="https://example.com/YouTubeCreatorFinder.exe.sha256",
                stream_download_fn=stream_bytes(valid_exe),
                http_get_bytes=lambda _url, _to: (200, sha_text),
            )
            self.assertTrue(out.exists())
            self.assertEqual(out.read_bytes(), valid_exe)

            bad_dest = Path(tmpdir) / "BadHash.exe"
            with self.assertRaises(app_updater.UpdateError):
                app_updater.download_and_verify_update(
                    download_url="https://example.com/YouTubeCreatorFinder.exe",
                    dest_path=bad_dest,
                    expected_sha256="0" * 64,
                    stream_download_fn=stream_bytes(valid_exe),
                )
            self.assertFalse(bad_dest.exists())

            not_pe_dest = Path(tmpdir) / "NotExe.exe"
            with self.assertRaises(app_updater.UpdateError):
                app_updater.download_and_verify_update(
                    download_url="https://example.com/bad",
                    dest_path=not_pe_dest,
                    stream_download_fn=stream_bytes(b"<html>not an exe</html>" + b" " * 64),
                )
            self.assertFalse(not_pe_dest.exists())

    def test_build_windows_self_replace_script(self) -> None:
        script = app_updater.build_windows_self_replace_script(
            current_exe=Path(r"C:\Apps\YouTubeCreatorFinder.exe"),
            new_exe=Path(r"C:\Temp\YouTubeCreatorFinder.update_new.exe"),
            pid=4321,
        )
        self.assertIn("$targetPid = 4321", script)
        self.assertIn("Move-Item -LiteralPath $newExe -Destination $currentExe -Force -ErrorAction Stop", script)
        self.assertIn("Start-Process -FilePath $currentExe", script)


class TestExtractChannelVideos(unittest.TestCase):
    def test_extract_videos_for_multiple_channels_paginated_and_sorted(self) -> None:
        mock_youtube = MagicMock()

        def channels_list_side_effect(**kwargs):
            req = MagicMock()
            handle = kwargs.get("forHandle")
            if handle == "@VansWorld":
                req.execute.return_value = {
                    "items": [
                        {
                            "id": "UC_VANS",
                            "snippet": {"title": "Van's World", "customUrl": "@VansWorld"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU_VANS"}},
                        }
                    ]
                }
            elif handle == "@theresatrickforthat":
                req.execute.return_value = {
                    "items": [
                        {
                            "id": "UC_TRICK",
                            "snippet": {"title": "There's a Trick for That", "customUrl": "@theresatrickforthat"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU_TRICK"}},
                        }
                    ]
                }
            else:
                req.execute.return_value = {"items": []}
            return req

        def playlist_list_side_effect(**kwargs):
            req = MagicMock()
            pl = kwargs.get("playlistId")
            tok = kwargs.get("pageToken")
            if pl == "UU_VANS" and tok is None:
                req.execute.return_value = {
                    "items": [{"contentDetails": {"videoId": "v_van_1"}}],
                    "nextPageToken": "p2",
                }
            elif pl == "UU_VANS" and tok == "p2":
                req.execute.return_value = {
                    "items": [{"contentDetails": {"videoId": "v_van_2"}}],
                }
            else:
                req.execute.return_value = {
                    "items": [{"contentDetails": {"videoId": "v_trick_1"}}],
                }
            return req

        def videos_list_side_effect(**kwargs):
            req = MagicMock()
            ids = kwargs.get("id", "").split(",")
            items = []
            for vid_id in ids:
                if vid_id == "v_van_1":
                    items.append(
                        {
                            "id": "v_van_1",
                            "snippet": {"title": "Low View Vid", "description": "", "publishedAt": "2024-01-01T00:00:00Z"},
                            "statistics": {"viewCount": "500", "likeCount": "20", "commentCount": "2"},
                            "contentDetails": {"duration": "PT5M30S"},
                        }
                    )
                elif vid_id == "v_van_2":
                    items.append(
                        {
                            "id": "v_van_2",
                            "snippet": {"title": "=Viral Van Vid", "description": "#shorts", "publishedAt": "2025-02-01T00:00:00Z"},
                            "statistics": {"viewCount": "150000", "likeCount": "3000"},
                            "contentDetails": {"duration": "PT45S"},
                        }
                    )
                elif vid_id == "v_trick_1":
                    items.append(
                        {
                            "id": "v_trick_1",
                            "snippet": {"title": "HVAC Trick", "description": "", "publishedAt": "2025-03-01T00:00:00Z"},
                            "statistics": {"viewCount": "42000", "likeCount": "900", "commentCount": "44"},
                            "contentDetails": {"duration": "PT12M10S"},
                        }
                    )
            req.execute.return_value = {"items": items}
            return req

        mock_youtube.channels.return_value.list.side_effect = channels_list_side_effect
        mock_youtube.playlistItems.return_value.list.side_effect = playlist_list_side_effect
        mock_youtube.videos.return_value.list.side_effect = videos_list_side_effect

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            tracker = run_state.QuotaTracker(store_dir=tmp_path / "state")
            result = extract_channel_videos.extract_videos_for_channels(
                raw_channels=[
                    "https://www.youtube.com/@VansWorld/",
                    "https://www.youtube.com/@theresatrickforthat/",
                ],
                api_key="AIzaTestVideoExtractorKey123",
                output_dir=tmp_path / "out",
                base_output_name="both_channels",
                per_channel_csv=False,
                quota_tracker=tracker,
                auto_cycle_keys=False,
                youtube_client_factory=lambda _key: mock_youtube,
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["total_videos"], 3)
            self.assertEqual(result["per_channel_csvs"], [])
            self.assertTrue(result["output_csv"].exists())

            with open(result["output_csv"], "r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(
                    reader.fieldnames,
                    [
                        "Channel Name",
                        "Video Title",
                        "Video URL",
                        "Published Date",
                        "Views",
                        "Likes",
                        "Comments",
                        "Duration",
                    ],
                )
                rows = list(reader)

            self.assertEqual(len(rows), 3)
            # Trick comes alphabetically before Van's World; within Van's World highest views comes first
            self.assertEqual(rows[0]["Channel Name"], "There's a Trick for That")
            self.assertEqual(rows[0]["Video URL"], "https://www.youtube.com/watch?v=v_trick_1")
            self.assertEqual(rows[0]["Duration"], "12:10")
            self.assertEqual(rows[1]["Video URL"], "https://www.youtube.com/watch?v=v_van_2")
            self.assertEqual(rows[1]["Views"], "150000")
            self.assertEqual(rows[1]["Video Title"], "'=Viral Van Vid")
            self.assertEqual(rows[1]["Comments"], "N/A")
            self.assertEqual(rows[1]["Duration"], "0:45")
            self.assertEqual(rows[2]["Video URL"], "https://www.youtube.com/watch?v=v_van_1")
            self.assertEqual(rows[2]["Duration"], "5:30")

    def test_gui_videos_mode_collect_params_and_execute_scrape(self) -> None:
        mock_youtube = MagicMock()

        def channels_list_side_effect(**kwargs):
            req = MagicMock()
            if kwargs.get("forHandle") == "@VansWorld":
                req.execute.return_value = {
                    "items": [
                        {
                            "id": "UC_VANS",
                            "snippet": {"title": "Van's World", "customUrl": "@VansWorld"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU_VANS"}},
                        }
                    ]
                }
            else:
                req.execute.return_value = {"items": []}
            return req

        pl_req = MagicMock()
        pl_req.execute.return_value = {
            "items": [{"contentDetails": {"videoId": "vid_99"}}]
        }
        vid_req = MagicMock()
        vid_req.execute.return_value = {
            "items": [
                {
                    "id": "vid_99",
                    "snippet": {
                        "title": "Sample Video",
                        "description": "",
                        "publishedAt": "2026-01-01T12:00:00Z",
                    },
                    "statistics": {"viewCount": "9876", "likeCount": "123", "commentCount": "14"},
                    "contentDetails": {"duration": "PT1H02M05S"},
                }
            ]
        }
        mock_youtube.channels.return_value.list.side_effect = channels_list_side_effect
        mock_youtube.playlistItems.return_value.list.return_value = pl_req
        mock_youtube.videos.return_value.list.return_value = vid_req

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            app = gui_app.YouTubeMarketingApp.__new__(gui_app.YouTubeMarketingApp)
            app.active_mode = "videos"
            app.onetime_switch = MagicMock(value=True)
            app.onetime_field = MagicMock(value="AIzaGuiVideoKey1234")
            app.profile_dropdown = MagicMock(value=None)
            app.output_dir_field = MagicMock(value=str(tmp_path))
            app.output_name_field = MagicMock(value="gui_channel_videos")
            app.audit_report_checkbox = MagicMock(value=False)
            app.videos_channels_field = MagicMock(value="https://www.youtube.com/@VansWorld/")
            app.videos_sort_dropdown = MagicMock(value="views")
            app.videos_max_videos_field = MagicMock(value="")

            params = app._collect_run_params()
            self.assertEqual(params["mode"], "videos")
            self.assertEqual(params["channels"], ["https://www.youtube.com/@VansWorld/"])
            self.assertEqual(params["sort_by"], "views")
            self.assertIsNone(params["max_videos"])

            tracker = run_state.QuotaTracker(store_dir=tmp_path / "state")
            cp_store = run_state.CheckpointStore(store_dir=tmp_path / "state")
            with patch.object(gui_app, "build_youtube_client", return_value=mock_youtube):
                summary = gui_app.YouTubeMarketingApp._execute_scrape(
                    params=params,
                    quota_tracker=tracker,
                    checkpoint_store=cp_store,
                )

            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["mode"], "videos")
            self.assertEqual(len(summary["creators"]), 1)
            self.assertEqual(summary["creators"][0]["Duration"], "1:02:05")
            self.assertTrue(summary["csv_path"].exists())

            with open(summary["csv_path"], "r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(
                    reader.fieldnames,
                    [
                        "Channel Name",
                        "Video Title",
                        "Video URL",
                        "Published Date",
                        "Views",
                        "Likes",
                        "Comments",
                        "Duration",
                    ],
                )
                csv_rows = list(reader)
            self.assertEqual(len(csv_rows), 1)
            self.assertEqual(csv_rows[0]["Views"], "9876")
            self.assertEqual(csv_rows[0]["Duration"], "1:02:05")


if __name__ == "__main__":
    unittest.main()
