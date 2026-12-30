"""A reviewer's decision about one thing that needs a look: recording it, carrying it out when
that is allowed, and telling which decisions still stand.

A decision names one of the item's own actions, or ``leave`` when it is for a person. It is
carried out through ``attention.act`` and nowhere else. Whether the reviewer may carry it out
itself is decided here, by the settings, never by the reviewer.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from orchestrator.models import ReviewDecision
from orchestrator.settings import Settings
from orchestrator.timeutil import as_utc, iso_utc

LEAVE = "leave"
CONFIDENCE = ("high", "medium", "low")
# actions that cannot be undone are never carried out without a person, whatever the settings say
NEVER_ALONE = frozenset({"discard"})
# a decision in one of these states still says something about an item that is open
STANDING = ("suggested", "left", "failed", "declined")
PHRASE_MAX = 60


class Invalid(ValueError):
    """The decision can't be recorded as given; the message says why."""


@dataclass
class Verdict:
    action: str  # one of the item's action names, or LEAVE
    confidence: str
    finding: str
    reasoning: str
    next_step: str = ""
    phrase: str = ""


# ---- what is open, and what has been decided about it -------------------------------------


def open_items(db: Session, settings: Settings, queue_stats: dict | None = None) -> list:
    """Everything that needs a look, the way a reviewer goes through it: as the panel lists
    it, except that runs that failed for good come one by one."""
    from orchestrator.panel import attention

    items = []
    for item in attention.collect(db, settings, queue_stats):
        if item.key == "dead":
            items.extend(attention.dead_items(db, settings))
        else:
            items.append(item)
    return items


def find(db: Session, settings: Settings, key: str, queue_stats: dict | None = None):
    return next((i for i in open_items(db, settings, queue_stats) if i.key == key), None)


def digest(item) -> str:
    """Changes when the item turns into a different question: other actions on offer, or a
    different headline. Counts in the headline ("failed its last 4 runs") don't count."""
    words = re.sub(r"\d+\+?", "#", item.title)
    acts = ",".join(sorted(a.name for a in item.acts))
    return hashlib.sha1(f"{item.key}|{acts}|{words}".encode()).hexdigest()


def standing(db: Session, items: list) -> dict[str, ReviewDecision]:
    """For each open item, the decision that still applies to it, if there is one."""
    keys = [i.key for i in items]
    if not keys:
        return {}
    digests = {i.key: digest(i) for i in items}
    out: dict[str, ReviewDecision] = {}
    for d in db.scalars(
        select(ReviewDecision).where(ReviewDecision.item_key.in_(keys), ReviewDecision.status.in_(STANDING))
        .order_by(ReviewDecision.created_at.desc(), ReviewDecision.id.desc())
    ):
        if d.item_key not in out and d.item_digest == digests[d.item_key]:
            out[d.item_key] = d
    return out


def to_review(db: Session, settings: Settings, items: list) -> list:
    """The open items a reviewer has not decided yet. A suggestion or a refusal by a person
    stands until the item changes; "for a person" and failed attempts are looked at again
    after ``review_recheck_hours``."""
    have = standing(db, items)
    stale = datetime.now(timezone.utc) - timedelta(hours=settings.review_recheck_hours)
    out = []
    for item in items:
        d = have.get(item.key)
        if d is None or (d.status in ("left", "failed") and as_utc(d.created_at) < stale):
            out.append(item)
    return out


# ---- the rules ----------------------------------------------------------------------------


def alone(settings: Settings) -> set[str]:
    """Action names the reviewer may carry out without a person."""
    if settings.review_mode != "apply":
        return set()
    return {a.strip() for a in settings.review_apply_actions.split(",") if a.strip()} - NEVER_ALONE


def options(settings: Settings, item) -> list[dict]:
    """The choices a reviewer has for ``item``, as it is told about them."""
    free = alone(settings)
    out = [
        {"name": a.name, "label": a.label, "needs_phrase": bool(a.ask), "can_be_undone": a.name not in NEVER_ALONE,
         "carried_out_without_a_person_when_confidence_is_high": a.name in free}
        for a in item.acts
    ]
    out.append({"name": LEAVE, "label": "Leave it for a person", "needs_phrase": False, "can_be_undone": True,
                "carried_out_without_a_person_when_confidence_is_high": False})
    return out


def check(item, verdict: Verdict):
    """The item's action the verdict names (``None`` for LEAVE). Raises ``Invalid``."""
    if verdict.confidence not in CONFIDENCE:
        raise Invalid(f"confidence must be one of {', '.join(CONFIDENCE)}")
    if not (verdict.finding or "").strip() or not (verdict.reasoning or "").strip():
        raise Invalid("a finding and the reasoning behind it are required")
    if verdict.action == LEAVE:
        return None
    act = next((a for a in item.acts if a.name == verdict.action), None)
    if act is None:
        names = ", ".join([a.name for a in item.acts] + [LEAVE])
        raise Invalid(f"{verdict.action!r} is not something this item offers; choose one of: {names}")
    if act.ask:
        phrase = (verdict.phrase or "").strip()
        if not phrase or len(phrase) > PHRASE_MAX or "\n" in phrase:
            raise Invalid(f"{act.name} needs a phrase of 1 to {PHRASE_MAX} characters on one line")
    return act


# ---- recording and carrying out -----------------------------------------------------------


def _carry_out(db: Session, settings: Settings, d: ReviewDecision, by: str) -> bool:
    from orchestrator.panel import attention

    try:
        with db.begin_nested():
            d.outcome = attention.act(db, settings, d.item_key, d.verdict, phrase=d.phrase)
    except ValueError as exc:
        d.status, d.outcome = "failed", str(exc)
        return False
    d.status, d.settled_by, d.settled_at = "applied", by, datetime.now(timezone.utc)
    return True


def record(db: Session, settings: Settings, item, verdict: Verdict, *, reviewer: str, source: str,
           run_id: str | None = None, suggest_only: bool = False) -> ReviewDecision:
    """Store the decision; carry it out if the settings let this reviewer do so. Earlier
    decisions about the same item stop standing. The caller commits."""
    act = check(item, verdict)
    for old in db.scalars(select(ReviewDecision).where(
            ReviewDecision.item_key == item.key, ReviewDecision.status.in_(STANDING))):
        old.status = "superseded"
    d = ReviewDecision(
        run_id=run_id, item_key=item.key, item_digest=digest(item), item_kind=item.kind, item_level=item.level,
        item_title=item.title, item_detail=item.detail, product_id=item.product_id, vendor_id=item.vendor_id,
        job_id=item.job_id, verdict=verdict.action, action_label=act.label if act else "Left for a person",
        phrase=(verdict.phrase or "").strip() if act and act.ask else "", confidence=verdict.confidence,
        finding=verdict.finding.strip(), reasoning=verdict.reasoning.strip(), next_step=(verdict.next_step or "").strip(),
        reviewer=reviewer[:64], source=source, status="left" if act is None else "suggested",
    )
    db.add(d)
    db.flush()
    if act is not None and not suggest_only and act.name in alone(settings) and verdict.confidence == "high":
        _carry_out(db, settings, d, "reviewer")
    return d


def unreviewed(db: Session, item, why: str, *, reviewer: str, source: str, run_id: str | None = None) -> ReviewDecision:
    """Note that the reviewer could not judge this item, so it is not asked again right away."""
    d = ReviewDecision(
        run_id=run_id, item_key=item.key, item_digest=digest(item), item_kind=item.kind, item_level=item.level,
        item_title=item.title, item_detail=item.detail, product_id=item.product_id, vendor_id=item.vendor_id,
        job_id=item.job_id, verdict=LEAVE, action_label="Not reviewed", confidence="low", finding="Not reviewed",
        reasoning=why, reviewer=reviewer[:64], source=source, status="left",
    )
    db.add(d)
    return d


def accept(db: Session, settings: Settings, d: ReviewDecision) -> str:
    """A person agrees with a suggestion: carry it out. Returns what happened; raises
    ``Invalid`` when it no longer can be. The caller commits."""
    if d.status != "suggested":
        raise Invalid("that suggestion has already been dealt with")
    if find(db, settings, d.item_key) is None:
        d.status = "superseded"
        raise Invalid("that item is no longer open, so there is nothing left to do")
    if not _carry_out(db, settings, d, "person"):
        outcome, d.status = d.outcome, "suggested"
        raise Invalid(outcome)
    return d.outcome


def decline(db: Session, d: ReviewDecision) -> None:
    """A person disagrees: the suggestion goes, and the item is not suggested on again until
    it changes."""
    if d.status in ("suggested", "left", "failed"):
        d.status, d.settled_by, d.settled_at = "declined", "person", datetime.now(timezone.utc)


def as_dict(d: ReviewDecision) -> dict:
    return {
        "id": d.id, "item": d.item_key, "title": d.item_title, "decision": d.verdict, "label": d.action_label,
        "phrase": d.phrase or None, "confidence": d.confidence, "finding": d.finding, "reasoning": d.reasoning,
        "next_step": d.next_step or None, "reviewer": d.reviewer, "status": d.status, "outcome": d.outcome or None,
        "decided_at": iso_utc(d.created_at), "settled_at": iso_utc(d.settled_at), "settled_by": d.settled_by or None,
    }
