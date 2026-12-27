"""Market data for callers that supply their own asynchronous network requests."""

from .download._massive import Massive
from .download._request import Refusal, Request

__all__ = ["Refusal", "Request", "provider"]


def provider(name: str, *, request: Request) -> Massive:
    """Create a provider. The caller handles authentication, pacing, retries and storage."""
    if name != "massive" or not callable(request):
        raise Refusal("invalid_request")
    return Massive(request)
