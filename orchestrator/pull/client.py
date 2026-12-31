"""One request to a vendor's API: signed, retried where that helps, its failures named."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

import httpx

from orchestrator.pull import auth as signing
from orchestrator.pull import template
from orchestrator.pull.config import ApiConfig
from orchestrator.pull.errors import LimitReached, PullError, Refused

# tries after the first, for a timeout or an answer that says the vendor's side failed
RETRIES = 2
_BACKOFF_S = (0.5, 1.5)
_BODY_SHOWN = 300


def _why(answer: httpx.Response) -> str:
    """The start of an error answer, on one line. An API's error text says what was wrong
    with the request; it does not repeat the token back."""
    text = " ".join(answer.text.split())
    return text[:_BODY_SHOWN] + ("…" if len(text) > _BODY_SHOWN else "")


def ask(
    http: httpx.Client,
    config: ApiConfig,
    values: Mapping[str, object],
    tokens: signing.Tokens,
    *,
    environ: Mapping[str, str] | None = None,
    before_call: Callable[[], None] = lambda: None,
    sleep: Callable[[float], None] = time.sleep,
) -> object:
    """Send the search request filled with ``values`` and return the decoded answer.

    ``before_call`` runs before every request that reaches the vendor, retries included: it
    is where calls are counted, and it may raise :class:`LimitReached` to stop one.
    """
    request = config.request
    url = template.fill(request.url, values) or request.url
    params = template.build_params(request.params, values)
    own = {k: v for k, v in ((name, template.fill(text, values)) for name, text in request.headers.items()) if v}
    signed_again = False
    failures = 0
    while True:
        headers = {**own, **signing.headers(config.auth, tokens, http, environ)}
        before_call()
        try:
            answer = http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            failures += 1
            if failures > RETRIES:
                raise PullError(f"The API could not be reached after {failures} tries: {type(exc).__name__}") from None
            sleep(_BACKOFF_S[min(failures, len(_BACKOFF_S)) - 1])
            continue
        code = answer.status_code
        if code == 200:
            try:
                return answer.json()
            except ValueError:
                raise PullError("The API answered with something that is not JSON") from None
        if code == 401 and config.auth.kind == "client_credentials" and not signed_again:
            # a token can be withdrawn before its time; one fresh one is worth a try
            tokens.forget(config.auth)
            signed_again = True
            continue
        if code in (401, 403):
            raise Refused(f"The API refused the request ({code}): {_why(answer)}")
        if code == 429:
            raise LimitReached(f"The API says its limit is reached (429): {_why(answer)}")
        if code >= 500:
            failures += 1
            if failures > RETRIES:
                raise PullError(f"The API failed {failures} times, last with {code}: {_why(answer)}")
            sleep(_BACKOFF_S[min(failures, len(_BACKOFF_S)) - 1])
            continue
        raise PullError(f"The API did not accept the request ({code}): {_why(answer)}")
