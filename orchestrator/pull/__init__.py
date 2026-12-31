"""Vendors the orchestrator asks itself, through their API.

A vendor is searched one of two ways. A worker opens its search page in a browser and reads
the listings off it (``mode: scrape``, the default), or the orchestrator sends the vendor's
API a request and reads the listings out of the answer (``mode: api``). Nothing here knows any
particular vendor: the address, the sign-in, the parameters and where each field sits in the
answer all come from the vendor's setup (:mod:`orchestrator.pull.config`).

The parts, in the order a run uses them:

* :mod:`~orchestrator.pull.config`    what a setup may contain
* :mod:`~orchestrator.pull.template`  filling ``{{query}}`` and friends into the request
* :mod:`~orchestrator.pull.auth`      the key, read from the environment, and the token
* :mod:`~orchestrator.pull.client`    one request, with its retries and its failures named
* :mod:`~orchestrator.pull.read`      an answer's items turned into listings
* :mod:`~orchestrator.pull.search`    a whole search: page after page, filtered
* :mod:`~orchestrator.pull.usage`     calls made today, against the vendor's daily limit
* :mod:`~orchestrator.pull.runner`    runs waiting in the database, carried out and stored

Panel sections reach this package through :mod:`orchestrator.pull.config` (to check a setup)
and :mod:`orchestrator.pull.search` (to try one); only the scheduler starts the runner.
"""
