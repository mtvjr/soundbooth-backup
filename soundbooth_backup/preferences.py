"""Desktop preferences and OS credentials, separate from managed audio backups."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile

from .filesystem import replace_file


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

    def load(self) -> tuple[dict, str, str]:
        settings, token, warning = {}, "", ""
        try:
            value = json.loads((self.directory / "settings.json").read_text(encoding="utf-8"))
            if isinstance(value, dict):
                settings = value
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            warning = "Saved settings could not be read; using defaults."
        try:
            token = self.credentials.load()
            self._last_token = token
        except Exception:
            warning += " Session could not be restored from the OS credential store."
        return settings, token, warning.strip()

    def save(self, root: str, widths: list[int], token: str | None, windows: dict | None = None) -> str:
        warning = ""
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, name = tempfile.mkstemp(dir=self.directory, prefix=".settings-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(
                        {"download_root": root, "column_widths": widths, "window_geometry": windows or {}},
                        stream,
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                replace_file(name, self.directory / "settings.json")
            finally:
                Path(name).unlink(missing_ok=True)
        except OSError:
            warning = "Settings could not be saved."
        if token is not None and token != self._last_token:
            try:
                self.credentials.save(token)
                self._last_token = token
            except Exception:
                warning += (
                    " Session could not be saved to the OS credential store; it remains in memory only."
                )
        return warning.strip()


class PreferencesSession:
    """Serialize background settings/keychain I/O; Qt reads only completed futures."""

    def __init__(self, store: PreferencesStore):
        self.store = store
        self.executor = ThreadPoolExecutor(1, thread_name_prefix="desktop-preferences")
        self.restore: Future[tuple[dict, str, str]] | None = self.executor.submit(store.load)
        self.pending: tuple[str, list[int], str | None, dict | None] | None = None
        self.active: Future[str] | None = None

    def schedule(self, root, widths, token, windows=None):
        self.pending = (root, widths, token, windows)

    def poll(self) -> str:
        warning = ""
        if self.active is not None and self.active.done():
            warning = self.active.result()
            self.active = None
        if self.pending is not None and self.active is None:
            self.active = self.executor.submit(self.store.save, *self.pending)
            self.pending = None
        return warning

    def close(self):
        # There is at most one active write plus the latest pending edit.
        if self.pending is not None:
            self.active = self.executor.submit(self.store.save, *self.pending)
            self.pending = None
        self.executor.shutdown(wait=True)
        self.restore = None
