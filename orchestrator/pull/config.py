"""What the setup of an API vendor may contain.

A vendor's setup is one JSON object (``Vendor.config``). ``mode`` says how it is searched;
with ``"api"`` the ``api`` block below is what counts, and the scraping keys (``url``,
``selectors``, ...) may stay beside it, unused, so the vendor can be switched back.

Secrets are never part of a setup. It names the environment variables that hold them, and
only names starting with ``VENDOR_`` are accepted: a setup must not be able to send the
panel's own secrets to an address of its choosing.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from orchestrator.pull import template
from orchestrator.schemas import SelectorType, VendorConfig

SECRET_PREFIX = "VENDOR_"
MODES = ("scrape", "api")
# the scraping half of a setup, and the API half: what switching modes keeps of the other
SCRAPE_KEYS = ("url", "selectors", "preload", "challenge_markers", "no_results_markers")
API_KEYS = ("api",)


def _secret_name(name: str) -> str:
    name = name.strip()
    if name and not (name.startswith(SECRET_PREFIX) and name.replace("_", "").isalnum() and name.isupper()):
        raise ValueError(
            f"{name!r} cannot be used: a variable that holds a vendor's key must be named "
            f"{SECRET_PREFIX}SOMETHING, in capitals"
        )
    return name


def _https(url: str, what: str) -> str:
    url = url.strip()
    if not url.startswith("https://"):
        raise ValueError(f"{what} must start with https://")
    return url


class ApiAuth(BaseModel):
    """How requests are signed. ``client_credentials`` trades an ID and a secret for a token
    that is sent as ``Authorization: Bearer``; ``header`` sends a fixed key in a header."""

    kind: Literal["none", "client_credentials", "header"] = "none"
    token_url: str = ""
    scope: str = ""
    client_id_env: str = ""
    client_secret_env: str = ""
    header: str = ""
    prefix: str = ""
    key_env: str = ""

    _names = field_validator("client_id_env", "client_secret_env", "key_env")(_secret_name)

    @model_validator(mode="after")
    def _complete(self) -> ApiAuth:
        if self.kind == "client_credentials":
            if not (self.client_id_env and self.client_secret_env):
                raise ValueError("signing in with an ID and a secret needs the names of both variables")
            self.token_url = _https(self.token_url, "the token address")
        elif self.kind == "header" and not (self.header.strip() and self.key_env):
            raise ValueError("a fixed key needs the header's name and the name of the variable holding the key")
        return self

    def env_names(self) -> list[str]:
        if self.kind == "client_credentials":
            return [self.client_id_env, self.client_secret_env]
        return [self.key_env] if self.kind == "header" else []


class ApiRequest(BaseModel):
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    # a list is sent as one value, joined with commas; see orchestrator.pull.template
    params: dict[str, str | list[str]] = Field(default_factory=dict)
    page_size: int = Field(default=50, ge=1)
    # calls one run may make, unless its schedule's "pages" option says otherwise
    max_calls: int = Field(default=1, ge=1)
    max_offset: int | None = Field(default=None, ge=0)

    @field_validator("url")
    @classmethod
    def _address(cls, url: str) -> str:
        return _https(url, "the search address")

    @model_validator(mode="after")
    def _known_placeholders(self) -> ApiRequest:
        texts = [self.url, *self.headers.values()]
        for value in self.params.values():
            texts.extend(value if isinstance(value, list) else [value])
        unknown = sorted({n for text in texts for n in template.names_in(text)} - set(template.NAMES))
        if unknown:
            raise ValueError(
                f"unknown placeholder {{{{{unknown[0]}}}}}; the ones that exist are "
                + ", ".join(f"{{{{{n}}}}}" for n in template.NAMES)
            )
        return self

    @property
    def pages(self) -> bool:
        """Whether asking again brings the next listings: only if the request says where to start."""
        used = {n for value in self.params.values()
                for text in (value if isinstance(value, list) else [value]) for n in template.names_in(text)}
        return bool(used & {"offset", "page"}) or bool(set(template.names_in(self.url)) & {"offset", "page"})


class ApiField(BaseModel):
    """One field of a listing: where it sits in an item of the answer, and how it is read.
    ``path`` walks into the item with dots: names for keys, numbers for places in a list.
    ``map`` turns the API's words into ours; of a list, the first word the map knows wins."""

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    type: SelectorType = "text"
    required: bool = False
    ignore_filter: bool = False
    map: dict[str, str] = Field(default_factory=dict)


class ApiResponse(BaseModel):
    items: str = Field(min_length=1)
    total: str | None = None
    fields: list[ApiField]

    @model_validator(mode="after")
    def _usable(self) -> ApiResponse:
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("two fields have the same name")
        if not any(f.type == "price" for f in self.fields):
            raise ValueError("one field must be read as the price")
        return self


class ApiLimits(BaseModel):
    per_day: int | None = Field(default=None, ge=1)
    # the day the limit counts in; the API's own day, if it says
    timezone: str = "UTC"
    min_gap_ms: int = Field(default=0, ge=0)


class ApiConfig(BaseModel):
    auth: ApiAuth = Field(default_factory=ApiAuth)
    request: ApiRequest
    response: ApiResponse
    limits: ApiLimits = Field(default_factory=ApiLimits)


class ApiVendorConfig(BaseModel):
    identifier: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    mode: Literal["api"]
    api: ApiConfig
    strip_phrases: list[str] = Field(default_factory=list)


def mode_of(config: dict | None) -> str:
    """How a vendor with this setup is searched. A setup that does not say is a scraping one."""
    mode = (config or {}).get("mode")
    return mode if mode in MODES else "scrape"


def parse(identifier: str, config: dict | None) -> ApiVendorConfig:
    return ApiVendorConfig.model_validate({"identifier": identifier, **(config or {})})


def check(identifier: str, config: dict) -> None:
    """Raise ValueError unless ``config`` is a usable setup for the way it says it is searched."""
    mode = config.get("mode", "scrape")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    if mode == "api":
        parse(identifier, config)
        return
    scrape = VendorConfig.model_validate({"identifier": identifier, **config})
    if not scrape.url.start.strip():
        raise ValueError("the search address is missing")
    if not str(scrape.selectors.get("listings") or "").strip():
        raise ValueError("the selector for one listing is missing")
