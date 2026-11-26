"""Application failures with scheduler-relevant scope; messages never need URLs."""

from pydantic import ValidationError


def describe_error(error: BaseException) -> str:
    """One-line user text; Pydantic's default rendering is a multi-line schema dump."""
    if not isinstance(error, ValidationError):
        return str(error)
    return "; ".join(
        f"Invalid {'.'.join(map(str, detail['loc'])) or 'value'}: {detail['msg']}"
        for detail in error.errors(include_url=False)
    )


class BackupError(Exception):
    """A reportable failure, safe to show to the user."""


class AuthenticationRequired(BackupError):
    pass


class PersistentNetworkFailure(BackupError):
    pass


class UnavailableContent(BackupError):
    pass


class ExpiredLocation(UnavailableContent):
    """A transient source location was denied and may be refreshed once retried."""


class ProviderSchemaChanged(BackupError):
    pass


class SourceChanged(BackupError):
    pass


class InvalidMedia(BackupError):
    pass


class IntegrityFailure(BackupError):
    pass


class StorageFailure(BackupError):
    pass


class BlockedCapacity(BackupError):
    pass


class Cancelled(BackupError):
    pass


class OwnershipError(BackupError):
    pass
