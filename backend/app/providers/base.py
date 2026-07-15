class ProviderError(RuntimeError):
    """A provider did not produce authoritative data."""


class ProviderDisabledError(ProviderError):
    """The provider is disabled or has no usable account configuration."""
