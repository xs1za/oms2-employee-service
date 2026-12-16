from __future__ import annotations

from datetime import timezone as dt_timezone
from decimal import Decimal
import logging
import signal

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from apps.employees.events import enqueue_performer_profile_changed, enqueue_performer_rating_applied
from apps.employees.metrics import (
    record_rating_recalc_events,
    record_rating_recalc_persons,
    record_rating_recalc_run,
    set_rating_gauge,
)
from apps.employees.models import (
    PerformerProfile,
    PerformerRatingEvent,
    Person,
    RatingEventInbox,
    RatingRecalcQueue,
)

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
FIVE = Decimal("5.00")
HUNDREDTH = Decimal("0.01")

COMPLETED_DELTA = Decimal("0.20")
LATE_CANCEL_DELTA = Decimal("-1.00")
NO_SHOW_DELTA = Decimal("-2.00")

TARGET_DELTAS = {
    PerformerRatingEvent.TARGET_COMPLETED: COMPLETED_DELTA,
    PerformerRatingEvent.TARGET_NO_SHOW: NO_SHOW_DELTA,
    PerformerRatingEvent.TARGET_NONE: ZERO,
}
VALID_UNBLOCK_RATINGS = {Decimal("4.00"), Decimal("2.00")}
OLDEST_UNPROCESSED_ALERT_SECONDS = 26 * 60 * 60


class RatingRecalcError(Exception):
    pass


def _money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(HUNDREDTH)


def _clamp(value: Decimal) -> Decimal:
    return _money(min(FIVE, max(ZERO, value)))


def enqueue_recalc_queue(person_id: int, event_at, now=None) -> RatingRecalcQueue:
    """Create or update the single per-person recalculation slot."""
    now = now or timezone.now()
    event_at = event_at.astimezone(dt_timezone.utc) if event_at.tzinfo else event_at
    queue = RatingRecalcQueue.objects.select_for_update().filter(person_id=person_id).first()
    if queue is not None:
        if event_at < queue.first_event_at:
            queue.first_event_at = event_at
        if event_at > queue.last_event_at:
            queue.last_event_at = event_at
        queue.updated_at = now
        queue.save(update_fields=("first_event_at", "last_event_at", "updated_at"))
        return queue
    try:
        with transaction.atomic():
            return RatingRecalcQueue.objects.create(
                person_id=person_id,
                first_event_at=event_at,
                last_event_at=event_at,
                updated_at=now,
            )
    except IntegrityError:
        queue = RatingRecalcQueue.objects.select_for_update().get(person_id=person_id)
        if event_at < queue.first_event_at:
            queue.first_event_at = event_at
        if event_at > queue.last_event_at:
            queue.last_event_at = event_at
        queue.updated_at = now
        queue.save(update_fields=("first_event_at", "last_event_at", "updated_at"))
        return queue


def _inbox_business_payload(inbox: RatingEventInbox) -> dict:
    raw = inbox.payload if isinstance(inbox.payload, dict) else {}
    nested = raw.get("payload")
    if isinstance(nested, dict):
        return nested
    return raw


def _apply_manual_adjustment(profile: PerformerProfile, inbox: RatingEventInbox, before: Decimal):
    payload = _inbox_business_payload(inbox)
    target = payload.get("rating_effect")
    previous = payload.get("previous_rating_effect")
    if target not in TARGET_DELTAS:
        raise RatingRecalcError("manual_adjustment_invalid_target")
    if previous not in TARGET_DELTAS:
        raise RatingRecalcError("manual_adjustment_invalid_previous_effect")

    prior_events = list(
        PerformerRatingEvent.objects.select_for_update()
        .filter(person_id=profile.person_id, assignment_id=inbox.assignment_id)
        .exclude(reason=PerformerRatingEvent.REASON_MANUAL_UNBLOCK)
        .order_by("applied_at", "created_at")
    )
    # Roll back the actual applied_delta values (never the nominal deltas) that
    # this assignment contributed, then apply the corrected target effect with
    # clipping against 0.00 and 5.00. Summing applied deltas keeps chained
    # corrections (paid -> none -> paid) net and prevents double accrual.
    current_contribution = sum((event.applied_delta for event in prior_events), ZERO)
    base_rating = _clamp(before - current_contribution)
    new_contribution = _clamp(base_rating + TARGET_DELTAS[target]) - base_rating
    after = _clamp(base_rating + new_contribution)
    applied_delta = _money(after - before)
    nominal_delta = _money(TARGET_DELTAS[target] - TARGET_DELTAS[previous])
    correction_of_event_id = prior_events[-1].id if prior_events else None
    return {
        "reason": PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT,
        "target_reason": target,
        "nominal_delta": nominal_delta,
        "applied_delta": applied_delta,
        "rating_after": after,
        "correction_of_event_id": correction_of_event_id,
        "clear_block": False,
    }


def _apply_inbox_event(profile: PerformerProfile, inbox: RatingEventInbox, now):
    reason = inbox.reason
    before = _money(profile.rating)

    if reason == PerformerRatingEvent.REASON_COMPLETED:
        applied_delta = _clamp(before + COMPLETED_DELTA) - before
        return {
            "reason": reason,
            "target_reason": None,
            "nominal_delta": COMPLETED_DELTA,
            "applied_delta": _money(applied_delta),
            "rating_after": _clamp(before + COMPLETED_DELTA),
            "correction_of_event_id": None,
            "clear_block": False,
        }
    if reason == PerformerRatingEvent.REASON_LATE_CANCEL:
        after = _clamp(before + LATE_CANCEL_DELTA)
        return {
            "reason": reason,
            "target_reason": None,
            "nominal_delta": LATE_CANCEL_DELTA,
            "applied_delta": _money(after - before),
            "rating_after": after,
            "correction_of_event_id": None,
            "clear_block": False,
        }
    if reason == PerformerRatingEvent.REASON_NO_SHOW:
        after = _clamp(before + NO_SHOW_DELTA)
        return {
            "reason": reason,
            "target_reason": None,
            "nominal_delta": NO_SHOW_DELTA,
            "applied_delta": _money(after - before),
            "rating_after": after,
            "correction_of_event_id": None,
            "clear_block": False,
        }
    if reason == PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT:
        return _apply_manual_adjustment(profile, inbox, before)
    if reason == PerformerRatingEvent.REASON_MANUAL_UNBLOCK:
        payload = _inbox_business_payload(inbox)
        try:
            target = Decimal(str(payload.get("target_rating")))
        except Exception as exc:
            raise RatingRecalcError("manual_unblock_invalid_target") from exc
        if target not in VALID_UNBLOCK_RATINGS:
            raise RatingRecalcError("manual_unblock_invalid_target")
        target = _money(target)
        return {
            "reason": reason,
            "target_reason": None,
            "nominal_delta": _money(target - before),
            "applied_delta": _money(target - before),
            "rating_after": target,
            "correction_of_event_id": None,
            "clear_block": True,
        }
    raise RatingRecalcError(f"unsupported_rating_reason:{reason}")


def _apply_inbox_events_for_person(person_id: int, cutoff_at, now):
    queue = (
        RatingRecalcQueue.objects.select_for_update(skip_locked=True)
        .filter(person_id=person_id)
        .first()
    )
    if queue is None:
        return None
    try:
        person = Person.objects.select_for_update().get(pk=person_id)
    except Person.DoesNotExist as exc:
        raise RatingRecalcError("person_not_found") from exc
    profile = PerformerProfile.objects.select_for_update().filter(person_id=person_id).first()
    if profile is None:
        raise RatingRecalcError("performer_profile_not_found")

    inbox_events = list(
        RatingEventInbox.objects.select_for_update()
        .filter(
            person_id=person_id,
            status=RatingEventInbox.STATUS_RECEIVED,
            applied_at__isnull=True,
            received_at__lte=cutoff_at,
        )
        .order_by("occurred_at", "inbox_id")
    )

    applied_reasons: list[str] = []
    if inbox_events:
        profile_changed = False
        for inbox in inbox_events:
            existing = PerformerRatingEvent.objects.filter(source_event_id=inbox.source_event_id).first()
            if existing is not None:
                inbox.status = RatingEventInbox.STATUS_PROCESSED
                inbox.applied_at = now
                inbox.last_error = None
                inbox.save(update_fields=("status", "applied_at", "last_error"))
                continue

            calculation = _apply_inbox_event(profile, inbox, now)
            rating_before = _money(profile.rating)
            rating_after = calculation["rating_after"]

            if calculation["clear_block"]:
                profile.booking_blocked = False
                profile.block_reason = None
                profile.blocked_at = None
                payload = _inbox_business_payload(inbox)
                profile.blocked_by_user_id = payload.get("requested_by_user_id")
            elif rating_after <= ZERO and not profile.booking_blocked:
                profile.booking_blocked = True
                profile.block_reason = "rating_zero"
                profile.blocked_at = now
                profile.blocked_by_user_id = None

            profile.rating = rating_after
            profile.rating_updated_at = now
            profile.save(
                update_fields=(
                    "rating",
                    "rating_updated_at",
                    "booking_blocked",
                    "block_reason",
                    "blocked_at",
                    "blocked_by_user_id",
                    "updated_at",
                )
            )
            profile_changed = True

            rating_event = PerformerRatingEvent.objects.create(
                person_id=person_id,
                source_event_id=inbox.source_event_id,
                reason=calculation["reason"],
                target_reason=calculation["target_reason"],
                nominal_delta=_money(calculation["nominal_delta"]),
                applied_delta=_money(calculation["applied_delta"]),
                rating_before=rating_before,
                rating_after=rating_after,
                assignment_id=inbox.assignment_id,
                shift_id=inbox.shift_id,
                occurred_at=inbox.occurred_at,
                applied_at=now,
                correction_of_event_id=calculation["correction_of_event_id"],
            )
            inbox.status = RatingEventInbox.STATUS_PROCESSED
            inbox.applied_at = now
            inbox.last_error = None
            inbox.save(update_fields=("status", "applied_at", "last_error"))
            logger.info(
                "rating_event_applied",
                extra={
                    "event_id": str(inbox.source_event_id),
                    "person_id": person_id,
                    "reason": rating_event.reason,
                    "result": "applied",
                },
            )

            if rating_event.reason != PerformerRatingEvent.REASON_MANUAL_UNBLOCK:
                enqueue_performer_rating_applied(rating_event)
            applied_reasons.append(rating_event.reason)

        if profile_changed:
            enqueue_performer_profile_changed(person)

    remaining = RatingEventInbox.objects.filter(
        person_id=person_id,
        status=RatingEventInbox.STATUS_RECEIVED,
        applied_at__isnull=True,
    ).exists()
    if remaining:
        queue.attempts = 0
        queue.last_error = None
        queue.updated_at = now
        queue.save(update_fields=("attempts", "last_error", "updated_at"))
    else:
        queue.delete()
    return applied_reasons


def _eligible_queue_queryset(cutoff_at):
    unprocessed = RatingEventInbox.objects.filter(
        person_id=OuterRef("person_id"),
        status=RatingEventInbox.STATUS_RECEIVED,
        applied_at__isnull=True,
        received_at__lte=cutoff_at,
    )
    return RatingRecalcQueue.objects.filter(Exists(unprocessed))


def refresh_rating_metrics(now=None) -> None:
    now = now or timezone.now()
    queue_size = RatingRecalcQueue.objects.count()
    failed_persons = RatingRecalcQueue.objects.filter(attempts__gt=0).count()
    oldest = (
        RatingEventInbox.objects.filter(status=RatingEventInbox.STATUS_RECEIVED, applied_at__isnull=True)
        .order_by("received_at")
        .values_list("received_at", flat=True)
        .first()
    )
    age = max(0.0, (now - oldest).total_seconds()) if oldest else 0.0
    set_rating_gauge("oms2_rating_queue_size", queue_size)
    set_rating_gauge("oms2_rating_recalc_failed_persons", failed_persons)
    set_rating_gauge("oms2_rating_unprocessed_oldest_age_seconds", round(age, 3))


def check_rating_alerts(now=None) -> list[str]:
    now = now or timezone.now()
    alerts: list[str] = []
    oldest = (
        RatingEventInbox.objects.filter(status=RatingEventInbox.STATUS_RECEIVED, applied_at__isnull=True)
        .order_by("received_at")
        .values_list("received_at", flat=True)
        .first()
    )
    if oldest is not None and (now - oldest).total_seconds() > OLDEST_UNPROCESSED_ALERT_SECONDS:
        alerts.append("rating_unprocessed_oldest_age_gt_26h")
        logger.error(
            "rating_alert_unprocessed_oldest_age",
            extra={"alert": "rating_unprocessed_oldest_age_gt_26h", "age_seconds": int((now - oldest).total_seconds())},
        )
    failed_persons = list(
        RatingRecalcQueue.objects.filter(attempts__gt=0).values_list("person_id", flat=True)[:100]
    )
    if failed_persons:
        alerts.append("rating_recalc_failed_persons")
        logger.error(
            "rating_alert_recalc_failed_persons",
            extra={"alert": "rating_recalc_failed_persons", "count": len(failed_persons)},
        )
    failed_events = RatingEventInbox.objects.filter(status=RatingEventInbox.STATUS_FAILED).count()
    if failed_events:
        alerts.append("rating_inbox_failed_events")
        logger.error(
            "rating_alert_inbox_failed_events",
            extra={"alert": "rating_inbox_failed_events", "count": failed_events},
        )
    return alerts


def recalculate_performer_ratings(
    *,
    cutoff_at=None,
    stop_requested=None,
    batch_size: int | None = None,
    lock_key: int | None = None,
) -> dict:
    batch_size = int(batch_size or settings.RATING_RECALC_BATCH_SIZE)
    lock_key = int(lock_key if lock_key is not None else settings.RATING_RECALC_LOCK_KEY)
    stop_requested = stop_requested or (lambda: False)
    cutoff_at = cutoff_at or timezone.now()
    summary = {
        "status": "success",
        "cutoff_at": cutoff_at.isoformat(),
        "persons": 0,
        "events": 0,
        "failed_persons": 0,
        "stopped": False,
    }

    connection.ensure_connection()
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_key])
        row = cursor.fetchone()
    if not row or not row[0]:
        summary["status"] = "skipped"
        record_rating_recalc_run("skipped")
        logger.info("rating_recalc_skipped_lock_busy", extra={"lock_key": lock_key})
        return summary

    handled_ids: set[int] = set()
    try:
        while not stop_requested():
            candidate_ids = list(
                _eligible_queue_queryset(cutoff_at)
                .exclude(person_id__in=handled_ids)
                .order_by("first_event_at", "person_id")
                .values_list("person_id", flat=True)[:batch_size]
            )
            if not candidate_ids:
                break
            for person_id in candidate_ids:
                if stop_requested():
                    summary["stopped"] = True
                    break
                handled_ids.add(person_id)
                now = timezone.now()
                try:
                    with transaction.atomic():
                        reasons = _apply_inbox_events_for_person(person_id, cutoff_at, now)
                except Exception as exc:  # one failed person must not stop the run
                    summary["failed_persons"] += 1
                    logger.exception(
                        "rating_recalc_person_failed",
                        extra={"person_id": person_id, "error_code": type(exc).__name__},
                    )
                    try:
                        RatingRecalcQueue.objects.filter(person_id=person_id).update(
                            attempts=F("attempts") + 1,
                            last_error=f"{type(exc).__name__}: {exc}"[:1000],
                            updated_at=timezone.now(),
                        )
                    except Exception:
                        logger.exception("rating_recalc_failure_mark_failed", extra={"person_id": person_id})
                    continue

                if reasons is None:
                    continue
                summary["persons"] += 1
                summary["events"] += len(reasons)
                record_rating_recalc_persons()
                for reason in reasons:
                    record_rating_recalc_events(reason)
                logger.info(
                    "rating_recalc_person_applied",
                    extra={"person_id": person_id, "reason_count": len(reasons), "result": "applied"},
                )
            if stop_requested():
                summary["stopped"] = True
                break
    except Exception:
        record_rating_recalc_run("failed")
        logger.exception("rating_recalc_run_failed", extra={"result": "failed"})
        try:
            refresh_rating_metrics()
            check_rating_alerts()
        except Exception:
            logger.exception("rating_recalc_metrics_refresh_failed")
        raise
    else:
        record_rating_recalc_run("success")
        logger.info(
            "rating_recalc_run_finished",
            extra={
                "result": "success",
                "persons": summary["persons"],
                "events": summary["events"],
                "failed_persons": summary["failed_persons"],
                "stopped": summary["stopped"],
            },
        )
        try:
            refresh_rating_metrics()
            check_rating_alerts()
        except Exception:
            logger.exception("rating_recalc_metrics_refresh_failed")
        return summary
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_key])
        except Exception:
            logger.exception("rating_recalc_advisory_unlock_failed", extra={"lock_key": lock_key})


def run_recalculate_command(*, cutoff_at=None) -> dict:
    """Run daily recalculation with graceful SIGTERM handling."""
    stop = {"requested": False}

    def _handle_term(signum, frame):
        stop["requested"] = True

    previous_handler = None
    try:
        previous_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_term)
    except (ValueError, OSError):
        previous_handler = None
    try:
        summary = recalculate_performer_ratings(
            cutoff_at=cutoff_at,
            stop_requested=lambda: stop["requested"],
        )
    finally:
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGTERM, previous_handler)
            except (ValueError, OSError):
                pass
    return summary
