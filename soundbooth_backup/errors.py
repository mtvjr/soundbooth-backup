"""Application failures with scheduler-relevant scope; messages never need URLs."""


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
