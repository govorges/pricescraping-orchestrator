"""Review by Claude: a decision for each thing that needs a look.

The panel's attention list (``orchestrator.panel.attention``) says what needs a look and which
actions settle each item. This package lets a reviewer go through that list:

- ``evidence``  what the reviewer is shown about one item: the facts behind it
- ``claude``    the reviewer built in: one question to Claude per item, one decision back
- ``decisions`` recording a decision, carrying it out when that is allowed, and what stands
- ``passes``    going through everything open, in the background, with progress

There are two ways in and both end in ``decisions.record``: the built-in reviewer (a button, a
timer, ``python -m orchestrator --review``), and ``/api/review`` for a Claude that runs
somewhere else, such as Claude Code. Nothing here settles an item by itself: every decision
is carried out through ``attention.act``, the same door the panel's own buttons use.
"""
