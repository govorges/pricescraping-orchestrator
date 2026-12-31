"""A whole search of an API vendor: call after call until there is enough, read and filtered."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import httpx

from orchestrator.listing_filter import QueryFilter
from orchestrator.pull import client, template
from orchestrator.pull.auth import Tokens
from orchestrator.pull.config import ApiVendorConfig
from orchestrator.pull.errors import AnswerChanged, PullError
from orchestrator.pull.read import Read, get_path, read_items
from orchestrator.schemas import DroppedListingIn, ListingResultIn, QueryObject

# one set of tokens for the process: the runner and "Try it" share what they have signed in for
TOKENS = Tokens()


@dataclass
class Outcome:
    found: int = 0
    listings: list[ListingResultIn] = field(default_factory=list)
    dropped: list[DroppedListingIn] = field(default_factory=list)
    calls: int = 0
    total: int | None = None  # how many the API says match, if it says
    error: PullError | None = None  # what stopped the search early, if anything did
    first_item: object = None  # the first item exactly as the API sent it, for "Try it"


def _values(query: QueryObject, page_size: int, call: int) -> dict[str, object]:
    return {
        "query": query.Content,
        # a floor of nothing is no floor: {{price_min|0}} or {{price_min|}} decide what is sent
        "price_min": template.number(query.MinimumValue) if query.MinimumValue else None,
        "price_max": template.number(query.MaximumValue),
        "page_size": page_size,
        "offset": call * page_size,
        "page": call + 1,
    }


def _items(answer: object, vendor: ApiVendorConfig) -> tuple[list, int | None]:
    response = vendor.api.response
    total = get_path(answer, response.total) if response.total else None
    total = int(total) if isinstance(total, int | float) or (isinstance(total, str) and total.isdigit()) else None
    items = get_path(answer, response.items)
    if isinstance(items, list):
        return items, total
    if items is None and total == 0:
        return [], 0  # "nothing matches", said the way eBay says it: a total and no list
    raise AnswerChanged(
        f"The answer has no list at {response.items!r}"
        + (f"; it has {', '.join(sorted(map(str, answer)))[:200]}" if isinstance(answer, dict) and answer else "")
    )


def run(
    vendor: ApiVendorConfig,
    query: QueryObject,
    http: httpx.Client,
    *,
    max_calls: int | None = None,
    max_listings: int | None = None,
    filtered: bool = True,
    tokens: Tokens | None = None,
    environ: Mapping[str, str] | None = None,
    before_call: Callable[[], None] = lambda: None,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    """Search ``vendor`` for ``query``. Never raises for a failure of the API: what stopped
    the search is in ``Outcome.error``, beside whatever was read before it."""
    request = vendor.api.request
    calls_allowed = max_calls or request.max_calls
    if not request.pages:
        calls_allowed = 1  # asking again would only bring the same listings
    out = Outcome()
    read = Read()
    query_filter = QueryFilter(query) if filtered else None
    gap = vendor.api.limits.min_gap_ms / 1000

    def counted() -> None:
        before_call()
        out.calls += 1

    for call in range(calls_allowed):
        offset = call * request.page_size
        if request.max_offset is not None and offset > request.max_offset:
            break
        if call and gap:
            sleep(gap)
        try:
            answer = client.ask(
                http, vendor.api, _values(query, request.page_size, call), tokens or TOKENS,
                environ=environ, before_call=counted, sleep=sleep,
            )
            items, total = _items(answer, vendor)
        except PullError as exc:
            out.error = exc
            break
        if call == 0:
            out.total, out.first_item = total, (items[0] if items else None)
        read_items(items, vendor.api.response.fields, query_filter=query_filter,
                   strip_phrases=vendor.strip_phrases, into=read, limit=max_listings)
        if (
            len(items) < request.page_size
            or (total is not None and offset + len(items) >= total)
            or (max_listings is not None and read.found >= max_listings)
        ):
            break
    out.found, out.listings, out.dropped = read.found, read.listings, read.dropped
    return out
