"""Secure multi-profile YouTube API key storage backed by the OS credential store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

KEYRING_SERVICE_NAME = "YouTubeCreatorFinderAPI"
DEFAULT_STORE_DIR = Path.home() / ".youtube_creator_finder"
PROFILES_FILENAME = "api_profiles.json"


class ApiKeyStoreError(Exception):
    """Raised when saving, reading, or removing API key profiles fails."""


@dataclass(frozen=True)
class ApiKeyProfile:
    """Non-secret metadata for a stored API key profile."""

    name: str
    masked_key: str
    is_active: bool
    created_at_utc: str
    updated_at_utc: str

    def display_label(self) -> str:
        active_tag = " [Active]" if self.is_active else ""
        return f"{self.name} ({self.masked_key}){active_tag}"


def mask_api_key(api_key: str) -> str:
    """Return a non-sensitive masked preview of an API key (never exposing the full secret)."""
    cleaned = api_key.strip()
    if len(cleaned) <= 8:
        return "••••"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


class ApiKeyStore:
    """
    Manage multiple named YouTube API key profiles.

    Secrets are stored in the OS credential vault (Windows Credential Manager,
    macOS Keychain, or Linux Secret Service) via `keyring`. Only profile names,
    masked previews, and the active profile pointer are written to JSON metadata.
    """

    def __init__(
        self,
        store_dir: Optional[Path] = None,
        keyring_backend: Any = keyring,
        service_name: str = KEYRING_SERVICE_NAME,
    ) -> None:
        self.store_dir = Path(store_dir) if store_dir is not None else DEFAULT_STORE_DIR
        self.metadata_path = self.store_dir / PROFILES_FILENAME
        self.keyring = keyring_backend
        self.service_name = service_name

    def _load_metadata(self) -> Dict[str, Any]:
        if not self.metadata_path.exists():
            return {"active_profile": None, "profiles": {}}
        try:
            data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"active_profile": None, "profiles": {}}
            profiles = data.get("profiles")
            if not isinstance(profiles, dict):
                profiles = {}
            return {
                "active_profile": data.get("active_profile"),
                "profiles": profiles,
            }
        except (OSError, ValueError) as exc:
            raise ApiKeyStoreError(
                f"Failed to read API profile metadata '{self.metadata_path}': {exc}"
            ) from exc

    def _save_metadata(self, data: Dict[str, Any]) -> None:
        try:
            self.store_dir.mkdir(parents=True, exist_ok=True)
            self.metadata_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            raise ApiKeyStoreError(
                f"Failed to save API profile metadata '{self.metadata_path}': {exc}"
            ) from exc

    def list_profiles(self) -> List[ApiKeyProfile]:
        """Return all saved profiles (metadata only, sorted with active profile first)."""
        data = self._load_metadata()
        active_name = data.get("active_profile")
        profiles_dict: Dict[str, Dict[str, Any]] = data.get("profiles", {})
        result: List[ApiKeyProfile] = []
        for name, info in profiles_dict.items():
            result.append(
                ApiKeyProfile(
                    name=name,
                    masked_key=str(info.get("masked_key", "••••")),
                    is_active=(name == active_name),
                    created_at_utc=str(info.get("created_at_utc", "")),
                    updated_at_utc=str(info.get("updated_at_utc", "")),
                )
            )
        result.sort(key=lambda p: (not p.is_active, p.name.lower()))
        return result

    def get_active_profile_name(self) -> Optional[str]:
        """Return the name of the currently active profile, if any."""
        data = self._load_metadata()
        active = data.get("active_profile")
        if active and active in data.get("profiles", {}):
            return str(active)
        return None

    def add_or_update_profile(
        self, name: str, api_key: str, set_active: bool = True
    ) -> ApiKeyProfile:
        """Store or update a named API key securely in the OS credential vault."""
        clean_name = name.strip()
        clean_key = api_key.strip()
        if not clean_name:
            raise ApiKeyStoreError("Profile name cannot be empty.")
        if not clean_key or clean_key == "YOUR_YOUTUBE_DATA_API_V3_KEY_HERE":
            raise ApiKeyStoreError("API key cannot be empty or a placeholder value.")

        try:
            self.keyring.set_password(self.service_name, clean_name, clean_key)
        except KeyringError as exc:
            raise ApiKeyStoreError(
                f"Could not store API key in OS credential vault: {exc}"
            ) from exc

        data = self._load_metadata()
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        existing = data["profiles"].get(clean_name, {})
        created_at = existing.get("created_at_utc", now_utc)
        masked = mask_api_key(clean_key)

        data["profiles"][clean_name] = {
            "masked_key": masked,
            "created_at_utc": created_at,
            "updated_at_utc": now_utc,
        }
        if set_active or not data.get("active_profile"):
            data["active_profile"] = clean_name

        self._save_metadata(data)
        return ApiKeyProfile(
            name=clean_name,
            masked_key=masked,
            is_active=(data["active_profile"] == clean_name),
            created_at_utc=created_at,
            updated_at_utc=now_utc,
        )

    def set_active_profile(self, name: str) -> None:
        """Set an existing saved profile as the default active profile."""
        clean_name = name.strip()
        data = self._load_metadata()
        if clean_name not in data["profiles"]:
            raise ApiKeyStoreError(f"API profile '{clean_name}' does not exist.")
        data["active_profile"] = clean_name
        self._save_metadata(data)

    def get_api_key(self, name: Optional[str] = None) -> str:
        """Retrieve the secret API key for `name` (or the active profile) from the OS vault."""
        data = self._load_metadata()
        target_name = (name or "").strip() or data.get("active_profile")
        if not target_name or target_name not in data["profiles"]:
            raise ApiKeyStoreError(
                "No saved API key profile found. Add an API key profile first."
            )

        try:
            secret = self.keyring.get_password(self.service_name, target_name)
        except KeyringError as exc:
            raise ApiKeyStoreError(
                f"Failed to read API key for profile '{target_name}' from OS vault: {exc}"
            ) from exc

        if not secret:
            raise ApiKeyStoreError(
                f"API key for profile '{target_name}' is missing from the OS credential vault. "
                "Please re-add or remove this profile."
            )
        return secret.strip()

    def remove_profile(self, name: str) -> Optional[str]:
        """
        Delete a saved API key from both the OS credential vault and profile metadata.
        Returns the new active profile name (if any profiles remain).
        """
        clean_name = name.strip()
        data = self._load_metadata()
        if clean_name not in data["profiles"]:
            raise ApiKeyStoreError(f"API profile '{clean_name}' does not exist.")

        try:
            self.keyring.delete_password(self.service_name, clean_name)
        except PasswordDeleteError:
            pass
        except KeyringError as exc:
            raise ApiKeyStoreError(
                f"Failed to remove API key for '{clean_name}' from OS vault: {exc}"
            ) from exc

        del data["profiles"][clean_name]
        if data.get("active_profile") == clean_name:
            remaining = sorted(data["profiles"].keys(), key=str.lower)
            data["active_profile"] = remaining[0] if remaining else None

        self._save_metadata(data)
        return data.get("active_profile")
