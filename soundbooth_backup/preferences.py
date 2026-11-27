"""Desktop preferences and OS credentials, separate from managed audio backups."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import sys
import json


@dataclass(frozen=True)
class PreferenceWarnings:
    """Field-specific warnings; credentials=None means credential I/O was not attempted."""

    settings: str = ""
    credentials: str | None = None

    @property
    def message(self) -> str:
        return " ".join(value for value in (self.settings, self.credentials) if value)

    def __bool__(self) -> bool:
        return bool(self.settings or self.credentials)


def default_download_root(downloads: str | Path | None = None) -> Path:
    directory = Path(downloads) if downloads else Path.home() / "Downloads"
    return directory / "Soundbooth Theater"


class SystemCredentials:
    """Use only the platform's native backend; never a plaintext fallback."""

    service = "Soundbooth Backup"
    account = "session-token"

    def _backend(self):
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring as Keyring
        else:
            from keyring.backends.SecretService import Keyring
        backend = Keyring()
        if backend.priority <= 0:
            raise RuntimeError("OS credential store unavailable")
        return backend

    def load(self) -> str:
        return self._backend().get_password(self.service, self.account) or ""

    def save(self, value: str):
        backend = self._backend()
        if value:
            backend.set_password(self.service, self.account, value)
        elif backend.get_password(self.service, self.account) is not None:
            backend.delete_password(self.service, self.account)


class PreferencesStore:
    def __init__(self, directory: Path, credentials=None):
        self.directory = directory
        self.credentials = credentials if credentials is not None else SystemCredentials()
        self._last_token: str | None = None

    def _settings(self):
        # Preferences belong to the optional GUI; CLI imports do not require Qt.
        from PySide6.QtCore import QSettings

        return QSettings(str(self.directory / "settings.ini"), QSettings.Format.IniFormat)

    def _load_settings(self) -> dict:
        from PySide6.QtCore import QSettings

        settings = self._settings()
        settings.sync()
        if settings.status() != QSettings.Status.NoError:
            raise OSError("Saved settings could not be read")
        if not settings.allKeys():
            return {}
        return {
            "download_root": settings.value("download_root", "", type=str),
            "splitter_sizes": [int(size) for size in settings.value("splitter_sizes", [], type=list)],
            "column_widths": [int(width) for width in settings.value("column_widths", [], type=list)],
            "window_geometry": settings.value("window_geometry", {}),
            "include_cover_art": settings.value("include_cover_art", True, type=bool),
            "group_expansion": json.loads(settings.value("group_expansion", "[]", type=str)),
        }

    def load(self) -> tuple[dict, str, PreferenceWarnings]:
        settings, token = {}, ""
        settings_warning = credential_warning = ""
        try:
            settings = self._load_settings()
        except (OSError, ValueError, TypeError):
            settings_warning = "Saved settings could not be read; using defaults."
        try:
            token = self.credentials.load()
            self._last_token = token
        except Exception:
            credential_warning = "Session could not be restored from the OS credential store."
        return settings, token, PreferenceWarnings(settings_warning, credential_warning)

    def save(
        self,
        root: str,
        widths: list[int],
        token: str | None,
        windows: dict | None = None,
        include_cover: bool = True,
        group_expansion: list | None = None,
        splitter_sizes: list[int] | None = None,
        *,
        clear_token: bool = False,
    ) -> PreferenceWarnings:
        from PySide6.QtCore import QSettings

        settings_warning = ""
        credential_warning = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            settings = self._settings()
            settings.setValue("download_root", root)
            settings.setValue("column_widths", widths)
            settings.setValue("splitter_sizes", splitter_sizes or [])
            settings.setValue("window_geometry", windows or {})
            settings.setValue("include_cover_art", include_cover)
            settings.setValue("group_expansion", json.dumps(group_expansion or [], ensure_ascii=False))
            settings.sync()
            if settings.status() != QSettings.Status.NoError:
                settings_warning = "Settings could not be saved."
        except OSError:
            settings_warning = "Settings could not be saved."
        if token is not None and token != self._last_token and (token or clear_token):
            try:
                self.credentials.save(token)
                self._last_token = token
                credential_warning = ""
            except Exception:
                credential_warning = (
                    "Session could not be saved to the OS credential store; it remains in memory only."
                )
        return PreferenceWarnings(settings_warning, credential_warning)


class PreferencesSession:
    """Serialize background settings/keychain I/O; Qt reads only completed futures."""

    def __init__(self, store: PreferencesStore):
        self.store = store
        self.executor = ThreadPoolExecutor(1, thread_name_prefix="desktop-preferences")
        self.restore: Future[tuple[dict, str, PreferenceWarnings]] | None = self.executor.submit(store.load)
        self.pending: (
            tuple[str, list[int], str | None, dict | None, bool, list | None, list[int] | None] | None
        ) = None
        self.active: Future[PreferenceWarnings] | None = None

    def schedule(
        self, root, widths, token, windows=None, include_cover=True, group_expansion=None, splitter_sizes=None
    ):
        self.pending = (root, widths, token, windows, include_cover, group_expansion, splitter_sizes)

    def poll(self) -> PreferenceWarnings | None:
        warning = None
        if self.active is not None and self.active.done():
            warning = self.active.result()
            self.active = None
        if self.pending is not None and self.active is None:
            self.active = self.executor.submit(
                self.store.save, *self.pending, clear_token=self.pending[2] == ""
            )
            self.pending = None
        return warning

    def close(self):
        # There is at most one active write plus the latest pending edit.
        if self.pending is not None:
            self.active = self.executor.submit(
                self.store.save, *self.pending, clear_token=self.pending[2] == ""
            )
            self.pending = None
        self.executor.shutdown(wait=True)
        self.restore = None
