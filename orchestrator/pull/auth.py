"""A vendor's key, read from the environment, and the token it buys.

The key is only ever in the process's environment and in the request that uses it. Tokens
live in memory: a restart asks for a new one. Neither is logged, stored or put in an error.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Mapping

import httpx

from orchestrator.pull.config import SECRET_PREFIX, ApiAuth
from orchestrator.pull.errors import KeyMissing, SignInFailed

# a token is dropped this long before the API says it ends, so a request never carries one
# that runs out on the way
_EARLY_S = 60
_DEFAULT_LIFE_S = 3600


def secret(name: str, environ: Mapping[str, str] | None = None) -> str:
    """The value of a vendor's variable. Refuses any name outside ``VENDOR_``, whatever the
    setup says, and says which variable is missing without saying anything else."""
    if not name.startswith(SECRET_PREFIX):
        raise KeyMissing(f"{name or 'an unnamed variable'} is not a vendor's variable; its name must start with {SECRET_PREFIX}")
    value = (os.environ if environ is None else environ).get(name, "").strip()
    if not value:
        raise KeyMissing(f"The variable {name} is not set")
    return value


def missing(auth: ApiAuth, environ: Mapping[str, str] | None = None) -> list[str]:
    """Names this sign-in needs that have no value."""
    env = os.environ if environ is None else environ
    return [n for n in auth.env_names() if not env.get(n, "").strip()]


class Tokens:
    """Tokens by sign-in, kept until shortly before they end."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._held: dict[tuple[str, str, str], tuple[str, float]] = {}

    @staticmethod
    def _key(auth: ApiAuth) -> tuple[str, str, str]:
        return (auth.token_url, auth.client_id_env, auth.scope)

    def forget(self, auth: ApiAuth) -> None:
        with self._lock:
            self._held.pop(self._key(auth), None)

    def get(self, auth: ApiAuth, http: httpx.Client, environ: Mapping[str, str] | None = None) -> str:
        with self._lock:
            held = self._held.get(self._key(auth))
            if held and held[1] > self._clock():
                return held[0]
            token, life = _ask(auth, http, environ)
            self._held[self._key(auth)] = (token, self._clock() + max(life - _EARLY_S, 0))
            return token


def _ask(auth: ApiAuth, http: httpx.Client, environ: Mapping[str, str] | None) -> tuple[str, float]:
    client_id, client_secret = secret(auth.client_id_env, environ), secret(auth.client_secret_env, environ)
    data = {"grant_type": "client_credentials"}
    if auth.scope:
        data["scope"] = auth.scope
    try:
        answer = http.post(auth.token_url, data=data, auth=(client_id, client_secret))
    except httpx.HTTPError as exc:
        raise SignInFailed(f"The token address could not be reached: {type(exc).__name__}") from None
    if answer.status_code != 200:
        # the body of a refused sign-in names the reason ("invalid_client") and never the key
        raise SignInFailed(f"Signing in was refused ({answer.status_code}): {_reason(answer)}")
    try:
        body = answer.json()
        token = body["access_token"]
    except (ValueError, KeyError, TypeError):
        raise SignInFailed("The token address answered without a token") from None
    try:
        life = float(body.get("expires_in") or _DEFAULT_LIFE_S)
    except (TypeError, ValueError):
        life = _DEFAULT_LIFE_S
    return str(token), life


def _reason(answer: httpx.Response) -> str:
    try:
        body = answer.json()
    except ValueError:
        return "no reason given"
    if isinstance(body, dict):
        return str(body.get("error_description") or body.get("error") or "no reason given")[:200]
    return "no reason given"


def headers(auth: ApiAuth, tokens: Tokens, http: httpx.Client, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The headers that sign a request."""
    if auth.kind == "client_credentials":
        return {"Authorization": f"Bearer {tokens.get(auth, http, environ)}"}
    if auth.kind == "header":
        return {auth.header.strip(): f"{auth.prefix}{secret(auth.key_env, environ)}"}
    return {}
