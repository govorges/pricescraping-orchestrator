"""Why asking an API can fail. ``type`` is what a run records as its error type; the panel
turns each into words in :mod:`orchestrator.panel.runview`."""

from __future__ import annotations


class PullError(Exception):
    type = "ApiError"


class KeyMissing(PullError):
    """A variable the sign-in names has no value."""

    type = "ApiKeyMissing"


class SignInFailed(PullError):
    """The vendor did not accept the key."""

    type = "ApiSignInFailed"


class Refused(PullError):
    """Signed in, and still not allowed to search."""

    type = "ApiRefused"


class LimitReached(PullError):
    """The day's calls are used up: by our own count, or because the vendor says so."""

    type = "ApiLimitReached"


class AnswerChanged(PullError):
    """The answer does not have listings where the setup says they are."""

    type = "ApiAnswerChanged"


# every type above, for code that tells an API failure from a worker's
TYPES = tuple(c.type for c in (PullError, KeyMissing, SignInFailed, Refused, LimitReached, AnswerChanged))
