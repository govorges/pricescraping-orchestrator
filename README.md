# pricescraping-orchestrator

The **Orchestrator + Panel** tier of the retail price-scraping platform. It is the
counterpart to [`pricescraping-worker`](../pricescraping-worker): it schedules
scrape jobs onto the queue, provisions and scales worker nodes, ingests the
results workers post back, stores the daily price time-series, and serves a
dashboard to watch the whole thing.

```
┌───────────────────────────── orchestrator (this repo) ─────────────────────────────┐
│  Flask app          Scheduler (APScheduler)         Provisioner                     │
│  ├─ dashboard UI    ├─ cron → build_job → XADD      ├─ LocalProvider  (Docker SDK)  │
│  ├─ CRUD API        └─ reconcile: nodes / runs /    ├─ PortainerProvider (REST)    │
│  └─ ingest API         autoscale                    └─ SaladProvider  (REST API)    │
└───────┬───────────────────────┬───────────────────────────────┬────────────────────┘
        │ XADD scrape.jobs      │ provision / scale             │ POST results
        ▼                       ▼                               ▲
┌───────────────┐      ┌──────────────────┐          ┌──────────┴───────────┐
│ Redis Stream  │────▶ │ Worker (N nodes) │ ───────▶ │ /api/v1/ingest/...   │
│  scrape.jobs  │      │  Playwright      │          │ → PriceObservation   │
└───────────────┘      └──────────────────┘          │   + Listing + Job    │
                                                     └──────────────────────┘
```

**In scope here:** result ingest + persistence, vendor / query-object / schedule
management, the cron scheduler, node provisioning (local Docker, Portainer,
SaladCloud), queue-driven autoscaling, price alerts, and the dashboard.

**Out of scope (other repos):** the browser automation and selector engine
(`pricescraping-worker`), the auth server issuing worker tokens, proxy support.

---

## Quickstart (local, full loop, no browser)

```bash
python -m venv .venv && . .venv/Scripts/activate      # or .venv/bin/activate
pip install -e ".[dev]"

# 1. a Redis for the job queue
docker run -d --rm -p 6379:6379 --name pso-redis redis:7-alpine

# 2. schema + example vendors / query objects / a schedule
alembic upgrade head
python scripts/seed_db.py

# 3. the orchestrator (Flask + in-process scheduler)
python -m orchestrator --scheduler          # http://localhost:8000

# 4. a fake worker: consumes scrape.jobs, POSTs a synthetic result back
python scripts/mock_worker.py
```

Open <http://localhost:8000>, go to **Schedules**, hit **Run now** — the job shows
up on the dashboard as `queued`, then flips to `ok` once `mock_worker` posts its
result, and the price chart on the dashboard fills in.

Fastest possible start (no Alembic):

```bash
python -m orchestrator --create-all --scheduler
```

### Full stack with a real worker

`docker compose up -d --build` brings up `redis`, the `orchestrator` (migrations +
seed + scheduler), and one `worker` built from `../pricescraping-worker`. The
orchestrator can start/scale more workers itself via the mounted Docker socket
(`PROVIDER=local`).

### The published image

Every release is published for amd64 and arm64 as
`ghcr.io/govorges/pricescraping-orchestrator:<version>`, for example `:0.3.0` (and `:0.3`, which
follows the newest `0.3.x`). `:main`, `:latest` and `:sha-<commit>` follow the main branch. Where
you deploy it, name a version, so that what runs only changes when you change it.

```bash
docker run -d -p 8000:8000 -v orchestrator-data:/data --env-file .env \
  -e DATABASE_URL=sqlite:////data/orchestrator.db \
  ghcr.io/govorges/pricescraping-orchestrator:0.4.0 \
  sh -c "alembic upgrade head && python -m orchestrator --scheduler"
```

To release: set the new version in `orchestrator/version.py`, merge that to `main`, then tag that
commit `v<version>` (`git tag v0.3.0 && git push origin v0.3.0`, or "Draft a new release" on
GitHub). `.github/workflows/image.yml` builds both architectures, runs the migrations and asks for
a page of each section in each, and only then publishes. A tag that disagrees with `version.py`
is refused.

### Tests & lint

```bash
pytest          # offline: fakeredis + SQLite, no Docker / no network
ruff check .
```

---

## Contracts (shared with `pricescraping-worker`)

### Outbound — job message  (orchestrator → queue → worker)

`XADD` to the Redis stream `JOB_STREAM` (default `scrape.jobs`), one field
`payload` holding the job JSON. The scheduler resolves a `Vendor` + `QueryObject`
row into **embedded snapshots** so the worker stays stateless. Shape is exactly
[`tests/fixtures/job.example.json`](tests/fixtures/job.example.json) (a copy of the
worker repo's `config/job.example.json`; `tests/test_contract.py` guards against
drift). Built by [`orchestrator/jobs.py`](orchestrator/jobs.py).

### Inbound — result  (worker → orchestrator)

```
POST /api/v1/ingest/scrape-results
Authorization: Bearer {INGEST_TOKEN}       # must equal the worker's ORCHESTRATOR_TOKEN
Idempotency-Key: {job_id}
```

Body is the worker's `ScrapeResult.to_payload()`, including the listings it dropped and why. Response `202 {"accepted": true}`.
The handler ([`orchestrator/api/ingest.py`](orchestrator/api/ingest.py)) upserts
one `PriceObservation` keyed by `job_id`, replaces the job's `Listing` rows, and
updates the `Job` row — idempotent on replay. `401` without a valid token, `422`
on a missing/invalid field.

---

## Data model  ([`orchestrator/models.py`](orchestrator/models.py))

| table | purpose |
|---|---|
| `vendor` | panel-managed vendor setup (`config` JSON): frogscraper blocks for its search page, an `api` block for its API, `mode` says which is used |
| `category` | scoped extra-exclude phrases + price guard rails shared by a group of query objects |
| `query_object` | panel-managed Include/Exclude filter spec, optionally tagged with a `category` |
| `schedule` | `vendor` × `query_object` × cron × options |
| `job` | one run: `queued` → `running` → `ok`/`partial`/`error`/`dead`/`canceled`. `source` is `worker` (went through the queue) or `api` (the orchestrator asked the vendor's API) |
| `api_usage` | calls made to a vendor's API per day, in the time zone its limit is counted in |
| `price_observation` | daily price bucket |
| `listing` | per-job listing detail, tagged `listing_type` (`auction`/`buy_now`/`unknown`) and linked to its `tracked_listing` |
| `tracked_listing` | one real-world item, identified across scrapes by its canonicalised URL |
| `listing_price_point` | one price-over-time sample for a `tracked_listing` (one per job that reported it) |
| `node` | a provisioned unit of worker capacity (local containers or a Salad container group) |

`DATABASE_URL` drives everything: `sqlite:///./_local/orchestrator.db` locally,
`postgresql+psycopg://…` in production (`pip install ".[postgres]"`; the image has it). Migrations live in
[`migrations/`](migrations/) (`alembic upgrade head`).

---

## Categories  ([`orchestrator/models.py`](orchestrator/models.py):`Category`)

The scoped analogue of frogscraper's single global filtered-phrases list. A
`Category` (panel: **Categories**) holds extra `Exclude` phrases plus optional
`minimum_value_floor` / `maximum_value_ceiling`. Every `QueryObject` tagged with
that category gets them merged in at job-build time
(`QueryObject.effective_exclude()` / `.effective_band()`, used by
`QueryObject.snapshot()`): the category's phrases are OR'd onto the query's own
`Exclude`, and its floor/ceiling can only **narrow** the query's own band, never
widen it. The merge happens before the job payload is built, so the worker sees
one plain, already-merged `Exclude` list — no worker-side changes needed.

## Auction vs. Buy-It-Now  ([`orchestrator/classify.py`](orchestrator/classify.py))

`classify_listing_type(title, extra)` is a vendor-agnostic heuristic: it scans a
listing's title plus every `extra` field (e.g. the `subtitle` selector in the
example eBay config, which carries text like `"3 bids"` or `"Buy It Now"`) for
generic marketplace phrasing, and returns `"auction"` / `"buy_now"` /
`"unknown"`. No worker or vendor-config change is required to benefit from it —
any vendor whose selectors already surface descriptive listing text gets
classified for free. A vendor can instead be explicit by mapping a selector to
`listing_format` / `sale_type` / `auction_type` with a literal value, which
always wins over the heuristic. Applied at ingest time; the result is stored per
listing (`listing.listing_type`) and shown/filterable on the Listings and
Tracked-listings pages.

## Listing tracking  ([`orchestrator/urlnorm.py`](orchestrator/urlnorm.py), `orchestrator/api/ingest.py`)

Every incoming listing's link is canonicalised — query string and fragment
stripped, scheme/host lower-cased, trailing slash dropped
(`canonical_url()`) — because marketplace URLs carry session/tracking params
(`?epid=…&hash=…&_trksid=…`) that change on every visit even though the item is
the same. Ingest looks up a `TrackedListing` by `(vendor_id, canonical_url)`,
creating it on first sight and updating `last_price` / `last_seen_at` /
`listing_type` on every later sighting, plus one `ListingPricePoint` per job
that reported it (deduped so an ingest replay never double-counts). A listing
with no link is stored on its job as usual but isn't tracked over time.
**Tracked listings** page (`/tracked`) lists every tracked item with its
first→last price and % change; each links to a detail page
(`/tracked/<id>`) with a uPlot price-over-time chart and full observation
history.

---

## Alerts  ([`orchestrator/alerts.py`](orchestrator/alerts.py))

Set `ALERT_WEBHOOK_URL` to a Slack, Discord or Mattermost webhook, or your own endpoint, to hear about:

* a **target price** being met. Set one on a product's Settings tab; you are told once when a
  buy-it-now listing comes down to it or first appears at or below it. Auctions, and prices the
  outlier rule finds implausible, don't count;
* any other new anomaly of at least `ALERT_MIN_SEVERITY` that is waiting for review;
* runs that failed for good.

## Review by Claude  ([`orchestrator/review/`](orchestrator/review/))

Everything the panel lists under "Needs a look" (anomalies, a vendor that keeps failing, runs
that failed for good, products that keep no listings, workers that are down) can be gone
through by Claude, which records a decision for each item: one of the item's own actions, or
"leave it for a person" with what that person should do. Each decision is shown under its item
and in the log at `/review`.

Claude is shown the facts behind an item (earlier runs, the run's listings, the errors) and can
only answer with one of that item's actions. It has no tools. What happens to its answer is
decided by the settings:

| `REVIEW_MODE` | What happens |
|---|---|
| `suggest` (default) | Every decision waits under its item for your "Do it" or "No". Nothing changes on its own. |
| `apply` | Decisions Claude marks as high confidence are carried out, for the actions in `REVIEW_APPLY_ACTIONS`. The rest wait for you. `discard` (deleting a failed run) is never carried out on its own. |
| `off` | Nothing is reviewed. |

There are two ways in, and both follow those rules:

1. **Built in.** Set `ANTHROPIC_API_KEY`. Claude then reviews every `REVIEW_INTERVAL_MIN`
   minutes when something new is open, when you press "Review them now", and from
   `python -m orchestrator --review`. One request per item, to `REVIEW_MODEL` (default
   `claude-opus-5-6`, which needs 30-day data retention on the API account). A request the
   model declines is retried on its stand-in model by the API (`fallbacks: "default"`).
2. **From outside.** A Claude that runs somewhere else, such as Claude Code, reads
   `GET /api/v1/review`, opens each item's `url` for the facts and choices, and posts
   `{decision, confidence, finding, reasoning, next_step, phrase}` to its `decide` url. No API
   key is needed here for this. Set `REVIEW_TOKEN` and send it as
   `Authorization: Bearer ...`; the token opens the review API and nothing else. The reply to
   `GET /api/v1/review` carries the instructions, so "review what needs a look at
   http://<panel>/api/v1/review" is enough of a prompt.

Listing titles and error text reach Claude as they were scraped. It is told they are evidence,
and the worst a misleading title can do is steer it to one of the item's own actions, which is
why the default mode waits for a person.

## Access  ([`orchestrator/security.py`](orchestrator/security.py))

The panel can start containers and delete data, so set `PANEL_PASSWORD` unless the port is only
reachable by you. It protects everything except `/healthz` and the ingest endpoint, which has its own
token (`INGEST_TOKEN`; change the default). It is HTTP Basic auth, so put TLS in front of it on an
untrusted network. Form posts from other websites are refused either way.

---

## Scheduler  ([`orchestrator/scheduler.py`](orchestrator/scheduler.py))

Started in-process with `--scheduler` (**run exactly one** such process).

* **cron tick** — one APScheduler `CronTrigger` per enabled `Schedule`; on fire it
  calls `enqueue_for_schedule` → `build_job` → `XADD` → insert a `queued` `Job`.
  "Run now" in the panel calls the same function.
  A tick is skipped while that product's previous run at the vendor is still open, or the
  vendor is disabled, so an outage never leaves a backlog of stale scrapes.
* **reconcile loop** — every `RECONCILE_INTERVAL_S`:
  * runs: `running` once a worker holds the message; `dead` when a worker gave up on it (with the
    reason) or when the message vanished from Redis without a result (`LostMessage`);
  * nodes: refresh `node` rows from the provisioner;
  * autoscale, when `AUTOSCALE_ENABLED`: want `ceil(open jobs / AUTOSCALE_PER_REPLICA_TARGET)`
    replicas within `[AUTOSCALE_MIN_REPLICAS, AUTOSCALE_MAX_REPLICAS]`, spread evenly over all
    nodes. Local and Portainer nodes keep at least one replica, since the containers are the only
    record of the node.
* **retention** — with `RETENTION_DAYS` set, old runs are deleted nightly. Tracked listings and
  their price history are kept.

* **API runs** — every `API_POLL_INTERVAL_S`, runs waiting at a vendor that is asked through
  its API are carried out, one after another; see below.

Schedule CRUD re-syncs the live scheduler automatically.

---

## API vendors  ([`orchestrator/pull/`](orchestrator/pull/))

A vendor is searched in one of two ways, chosen on its page under **How it is searched**:

* **Read its search page** — a worker opens the page in a browser. The job goes through the queue.
* **Ask its API** — the orchestrator sends the request itself. No worker and no queue take
  part: the run is a `job` row with `source = api`, picked up by the scheduler process and
  stored through the same code as a worker's result, so prices, tracked listings, anomalies
  and alerts behave the same.

Both setups are kept on the vendor; `mode` in its `config` says which one is used. Nothing in
the code knows a particular shop: an API vendor is described by its `api` block, which the
form on the vendor's page writes field by field and which can also be pasted as JSON.
[`config/ebay_api.example.json`](config/ebay_api.example.json) is the block for eBay's Browse API.

| part | what it says |
|---|---|
| `auth` | `kind`: `none`, `client_credentials` (an ID and a secret are traded for a token at `token_url`, which is reused until shortly before it ends) or `header` (a key sent as it is). The key itself is never stored: the setup gives the **name** of an environment variable, and the name must start with `VENDOR_` |
| `request` | `url` (must be `https://`), `headers`, `params`, `page_size`, `max_calls` per run, `max_offset` |
| `response` | `items`: the path to the list of listings; `total`: the path to the count; `fields`: for each field a `path` inside a listing, a `type` (`text`, `link`, `image`, `price`, `additive_price`), and optionally `required`, `ignore_filter` and a `map` of the API's words to others |
| `limits` | `per_day`, the `timezone` the API counts its day in, `min_gap_ms` between calls |

A parameter or header value can carry `{{query}}`, `{{price_min}}`, `{{price_max}}`,
`{{page_size}}`, `{{offset}}` and `{{page}}`. A value whose placeholder has nothing to put in
is left out whole, so a product without an upper price sends no price filter; `{{price_min|0}}`
gives a fallback instead. A parameter given as a list is sent joined with commas.

**Keys.** Set the variables the setup names in the orchestrator's environment and restart it,
for eBay `VENDOR_EBAY_CLIENT_ID` and `VENDOR_EBAY_CLIENT_SECRET`. The vendor's page shows
whether each is set, never its value.

**Trying it.** "Ask once" on the vendor's page makes one call with what is on the form, saved
or not, and shows the first listings as the setup reads them next to the first one as the API
sent it. It counts as a call.

**Limits.** Every call is counted per day. When the count reaches `per_day`, or the API answers
429, the vendor's schedules are skipped until the day turns over; Today says so. A schedule's
"pages" option is the number of calls one run may make.

**When it goes wrong** a run ends with one of `ApiKeyMissing`, `ApiSignInFailed`, `ApiRefused`
(401/403 on the search), `ApiLimitReached`, `ApiAnswerChanged` (the list is not where the setup
says) or `ApiError`. A timeout or a 5xx is tried twice more first.

---

## Node provisioning  ([`orchestrator/provisioning/`](orchestrator/provisioning/))

`Provisioner` interface (`create_node` / `list_nodes` / `scale` / `delete_node`), selected by `PROVIDER`:

* **`local`** — `LocalProvider`, Docker SDK. Runs `WORKER_IMAGE` containers
  labelled `orchestrator.node_id=<id>`; scaling a node = making that many
  containers exist. Needs a reachable Docker daemon; falls back to the default
  bridge network if `WORKER_NETWORK` doesn't exist.
* **`portainer`** — `PortainerProvider`. Worker containers on the Docker hosts a Portainer server
  manages, e.g. a rack of SOQuartz modules, with one API key instead of a Docker socket per host.
  Set `PORTAINER_URL` and `PORTAINER_API_KEY`; the token should belong to a non-admin user who can
  only reach the machines meant for workers. A node lives on one machine: pick it when
  provisioning, or let the least busy one be used. `WORKER_IMAGE` must be on that machine or
  pullable by it, and `WORKER_ENV_REDIS_URL` / `WORKER_ENV_ORCHESTRATOR_BASE_URL` must be
  addresses it can reach. One machine being offline doesn't affect the others.
  To use the published worker image, set `WORKER_IMAGE=ghcr.io/govorges/pricescraping-worker:<version>`.
  It is private, so add a login in Portainer under **Registries → Add registry → Custom registry**: URL
  `ghcr.io`, your GitHub user name, and a personal access token (classic) with only `read:packages`. If the
  API key belongs to a non-admin user, also give that user access to the registry on each environment.
* **`salad`** — `SaladProvider`, SaladCloud REST API
  (`https://api.salad.com/api/public`, `Salad-Api-Key` header). A node is a
  container group under `SALAD_ORG` / `SALAD_PROJECT`; `scale` PATCHes `replicas`.
  Request/response mapping is isolated in `_spec_to_body` / `_to_nodeinfo`.

Every provisioned worker inherits `Settings.worker_base_env()` — `REDIS_URL`,
`ORCHESTRATOR_BASE_URL`, `ORCHESTRATOR_TOKEN`, stream names — so it joins the same
`workers` consumer group and reports back here.

---

## HTTP surface

**Dashboard (HTML, HTMX-polled):** `/` · `/products` · `/products/<id>` (Overview)
· `/products/<id>/listings` · `/products/<id>/settings` · `/tracked` · `/tracked/<id>` ·
`/cost-per-frame` · `/anomalies` · `/anomalies/rules` · `/vendors` · `/categories` · `/schedules` · `/runs` (`?status=dead` shows
the dead-letter stream) · `/runs/<id>` · `/nodes` · `/database`. The old `/queries`,
`/queries/<id>/listings`, `/insights`, `/insights/<id>`, `/jobs` and `/jobs/<id>` pages
permanently redirect to their new equivalents.

**Anomalies:** every ingested run is checked for outlier listings, sudden or steady
median moves, listing price cuts and broken-looking runs (`orchestrator/anomalies.py`),
each vendor compared only with its own history. Rules are tuned on `/anomalies/rules`.
Runs from before the checks existed can be checked once with
`python scripts/backfill_anomalies.py` (after `alembic upgrade head`).

Keyboard: `Ctrl K` jumps to any product, vendor or page; `/` focuses the page's filter; on Anomalies,
`J` / `K` move through the list and `E` dismisses. Fonts are bundled: Ubuntu (Ubuntu Font Licence) and
JetBrains Mono (SIL Open Font License).

**JSON API (`/api/v1`):**

| method + path | |
|---|---|
| `POST /ingest/scrape-results` | worker result sink |
| `GET/POST /vendors`, `GET/PATCH/DELETE /vendors/<id>` | vendor CRUD |
| `GET/POST /categories`, `GET/PATCH/DELETE /categories/<id>` | category CRUD |
| `GET/POST /query-objects`, `GET/PATCH/DELETE /query-objects/<id>` | query-object CRUD (`category_id`, `effective_exclude`, `effective_*_value`) |
| `GET/POST /schedules`, `GET/PATCH/DELETE /schedules/<id>`, `POST /schedules/<id>/run` | schedule CRUD + trigger |
| `GET /jobs`, `GET /jobs/<id>`, `GET /observations` | job history + price series |
| `POST /jobs/<id>/cancel`, `POST /jobs/<id>/rerun`, `POST /queue/purge` | pull job(s) off the stream, or run one again |
| `GET /listings`, `POST /listings/<id>/hide`\|`/unhide`, `DELETE /listings/<id>` | per-job listing curation |
| `GET /tracked-listings`, `GET /tracked-listings/<id>` | tracked-listing list + price history |
| `GET /nodes`, `POST /nodes`, `POST /nodes/<id>/scale`, `DELETE /nodes/<id>` | node lifecycle |
| `GET /stats`, `GET /cron/preview` | dashboard summary + cron helper |
| `GET/DELETE /deadletter`, `POST /deadletter/<id>/retry` | see, clear or retry runs a worker gave up on |

`GET /metrics` serves Prometheus metrics: queue, runs by status, time since each vendor last
returned data, node replicas, open anomalies.

---

## Configuration (env / `.env`)

See [`.env.example`](.env.example). Key ones:

| var | default | note |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./_local/orchestrator.db` | SQLite local, PostgreSQL in production |
| `REDIS_URL` / `JOB_STREAM` / `CONSUMER_GROUP` | `redis://localhost:6379/0` / `scrape.jobs` / `workers` | must match the worker |
| `DEADLETTER_STREAM` | `scrape.jobs.deadletter` | swept by the reconcile loop |
| `INGEST_TOKEN` / `INGEST_PATH` | `dev-token` / `/api/v1/ingest/scrape-results` | must match the worker's `ORCHESTRATOR_TOKEN` / `INGEST_PATH` |
| `SCHEDULER_ENABLED` / `RECONCILE_INTERVAL_S` | `true` / `30` | scheduler + reconcile cadence |
| `AUTOSCALE_ENABLED` … `AUTOSCALE_MAX_REPLICAS` | `false` / `10` / `0` / `10` | queue-driven autoscale |
| `RETENTION_DAYS` | `0` | delete runs older than this nightly; `0` keeps them |
| `PROVIDER` | `local` | `local` \| `portainer` \| `salad` |
| `PORTAINER_URL` / `PORTAINER_API_KEY` / `PORTAINER_ENVIRONMENTS` / `PORTAINER_VERIFY_TLS` | — / — / all / `true` | Portainer provider |
| `ALERT_WEBHOOK_URL` / `ALERT_MIN_SEVERITY` / `PUBLIC_URL` | — / `high` / — | see Alerts |
| `VENDOR_…` | — | keys of vendors asked through their API, under the names their setup gives; see API vendors |
| `API_POLL_INTERVAL_S` / `API_TIMEOUT_S` | `3` / `15` | how often waiting API runs are picked up / seconds one request may take |
| `REVIEW_MODE` / `REVIEW_MODEL` / `REVIEW_EFFORT` | `suggest` / `claude-opus-5-6` / `medium` | see Review by Claude |
| `REVIEW_APPLY_ACTIONS` | `dismiss,confirm,hide_listing,exclude_run,include_run,rerun,retry` | what Claude may carry out itself in `apply` mode |
| `REVIEW_INTERVAL_MIN` / `REVIEW_MAX_ITEMS` / `REVIEW_RECHECK_HOURS` | `30` / `25` / `24` | how often, how many per pass, and when an item left for a person is looked at again |
| `REVIEW_TOKEN` / `ANTHROPIC_API_KEY` | — / — | bearer token for the review API / key for the built-in reviewer |
| `PANEL_USERNAME` / `PANEL_PASSWORD` | `admin` / — | see Access |
| `WORKER_IMAGE` / `WORKER_NETWORK` | `pricescraping-worker:latest` / `pricescraping_default` | local provider |
| `WORKER_ENV_REDIS_URL` / `WORKER_ENV_ORCHESTRATOR_BASE_URL` | — | base env handed to every worker node |
| `SALAD_BASE_URL` / `SALAD_API_KEY` / `SALAD_ORG` / `SALAD_PROJECT` / `SALAD_CONTAINER_GROUP_PREFIX` | — | SaladCloud provider |
| `HOST` / `PORT` / `LOG_LEVEL` | `0.0.0.0` / `8000` / `INFO` | |

---

## Layout

```
orchestrator/
  __init__.py        app factory        settings.py  db.py  logging.py
  schemas.py         worker wire contract (Job / ScrapeResultIn)
  queue.py           XADD + stream/DLQ observability + delete_message / purge_queue
  runs.py            start / cancel / rerun / retry a run, reconcile runs with the queue
  alerts.py          webhook alerts       security.py  panel password + same-origin check
  jobs.py            build_job(): Vendor + QueryObject -> job payload snapshot
  scheduler.py       APScheduler cron ticks + reconcile / autoscale loop
  autoscale.py       desired_replicas(), spread() (pure)
  classify.py        classify_listing_type(): auction / buy_now / unknown (pure)
  urlnorm.py         canonical_url(): strip session/tracking query args (pure)
  timeutil.py        as_utc() / iso_utc(): stamp UTC back on SQLite-naive datetimes
  pull/              vendors asked through their API: config · template · auth · client · read · search · usage · runner
  listing_filter.py  the worker's include/exclude/price-band filter, for listings the orchestrator reads itself
  provisioning/      base (interface) · local (Docker SDK) · portainer · salad (REST) · sync (node rows)
  api/               ingest · vendors · categories · queries · schedules · jobs ·
                     listings · tracked · nodes · stats · metrics
  ui/                views.py + Jinja templates + vendored htmx / uPlot
migrations/          Alembic
config/              seed.example.json · ebay_api.example.json (an API vendor's setup)
scripts/             seed_db.py · mock_worker.py
tests/               offline unit + contract tests
```
