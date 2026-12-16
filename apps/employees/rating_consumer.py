from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import signal
import time
from uuid import NAMESPACE_URL, UUID, uuid5

from confluent_kafka import Consumer, KafkaError, TopicPartition
from django.conf import settings
from django.db import IntegrityError, transaction

from apps.employees.metrics import record_rating_inbox
from apps.employees.models import (
    PerformerRatingEvent,
    Person,
    RatingEventInbox,
)
from apps.employees.rating import enqueue_recalc_queue
from apps.employees.services import MergeConflict, resolve_canonical_person

logger = logging.getLogger(__name__)

TOPIC = "operations.shift.v1"
GROUP_ID = "oms2.rating"

EVENT_COMPLETED = "operations.shift.completed"
EVENT_ASSIGNMENT_CANCELLED = "operations.shift.assignment_cancelled"
EVENT_ABSENCE_PENDING_REVIEW = "operations.shift.absence_pending_review"
EVENT_NO_SHOW = "operations.shift.no_show"
EVENT_OUTCOME_CORRECTED = "operations.shift.outcome_corrected"
SUPPORTED_EVENTS = {
    EVENT_COMPLETED,
    EVENT_ASSIGNMENT_CANCELLED,
    EVENT_ABSENCE_PENDING_REVIEW,
    EVENT_NO_SHOW,
    EVENT_OUTCOME_CORRECTED,
}
RATING_EFFECTS = {
    PerformerRatingEvent.TARGET_COMPLETED,
    PerformerRatingEvent.TARGET_NO_SHOW,
    PerformerRatingEvent.TARGET_NONE,
}
OUTCOME_CORRECTED_REQUIRED = (
    "previous_rating_effect",
    "rating_effect",
    "revision",
    "close_reason",
    "failure_reason",
    "previous_close_reason",
    "previous_failure_reason",
)
RETRY_DELAY_SECONDS = 0.5
_STOP_REQUESTED = False


def _uuid(value) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


def _decimal_id(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _occurred_at(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _deterministic_invalid_uuid(value) -> UUID:
    if isinstance(value, dict):
        basis = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    else:
        basis = str(value)
    return uuid5(NAMESPACE_URL, f"oms2-rating-invalid:{basis}")


def _log_invalid(event_type: str, event_id, person_id, error_code: str) -> None:
    logger.error(
        "rating_alert_inbox_invalid",
        extra={
            "alert": "rating_inbox_invalid_events",
            "event_id": str(event_id) if event_id else None,
            "event_type": event_type or "unknown",
            "person_id": person_id,
            "reason": None,
            "result": "invalid",
            "error_code": error_code,
        },
    )


def _resolve_person(person_id: int | None) -> Person | None:
    if person_id is None:
        return None
    person = Person.objects.filter(pk=person_id).first()
    if person is None:
        return None
    try:
        return resolve_canonical_person(person)
    except MergeConflict:
        return person


def _has_prior_effect(assignment_id: UUID, previous_effect: str, *, exclude_source_event_id: UUID) -> bool:
    if previous_effect == PerformerRatingEvent.TARGET_NONE:
        # previous=none is only a primary accrual when the assignment has no
        # prior applied/pending rating movement at all; otherwise it must be
        # treated as a correction so the existing contribution is rolled back.
        if PerformerRatingEvent.objects.filter(assignment_id=assignment_id).exclude(
            reason=PerformerRatingEvent.REASON_MANUAL_UNBLOCK
        ).exists():
            return True
        return (
            RatingEventInbox.objects.filter(
                assignment_id=assignment_id,
                status=RatingEventInbox.STATUS_RECEIVED,
                applied_at__isnull=True,
                reason__in=(
                    PerformerRatingEvent.REASON_COMPLETED,
                    PerformerRatingEvent.REASON_NO_SHOW,
                    PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT,
                ),
            )
            .exclude(source_event_id=exclude_source_event_id)
            .exists()
        )
    if PerformerRatingEvent.objects.filter(
        assignment_id=assignment_id,
        reason=previous_effect,
    ).exists():
        return True
    if PerformerRatingEvent.objects.filter(
        assignment_id=assignment_id,
        reason=PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT,
        target_reason=previous_effect,
    ).exists():
        return True
    pending = (
        RatingEventInbox.objects.filter(
            assignment_id=assignment_id,
            status=RatingEventInbox.STATUS_RECEIVED,
            applied_at__isnull=True,
        )
        .exclude(source_event_id=exclude_source_event_id)
        .only("reason", "payload")
    )
    for item in pending:
        if item.reason == previous_effect:
            return True
        if item.reason == PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT and isinstance(item.payload, dict):
            nested = item.payload.get("payload")
            if isinstance(nested, dict) and nested.get("rating_effect") == previous_effect:
                return True
    return False


def _record_inbox(
    *,
    event_id: UUID,
    source_event_id: UUID,
    event: dict,
    event_type: str,
    person_id: int | None,
    reason: str | None,
    assignment_id: UUID | None,
    shift_id: UUID | None,
    occurred_at: datetime | None,
    status: str,
    last_error: str | None = None,
) -> RatingEventInbox:
    return RatingEventInbox.objects.create(
        event_id=event_id,
        source_event_id=source_event_id,
        person_id=person_id,
        event_type=(event_type or "")[:100],
        reason=reason,
        assignment_id=assignment_id,
        shift_id=shift_id,
        occurred_at=occurred_at,
        payload=event,
        status=status,
        attempts=1 if status in (RatingEventInbox.STATUS_INVALID, RatingEventInbox.STATUS_FAILED) else 0,
        last_error=last_error,
    )


def _process_event_transaction(
    event: dict,
    *,
    raw_event_id: UUID | None,
    event_id: UUID,
    event_type: str,
    payload: dict,
    occurred_at: datetime | None,
    raw_person_id: int | None,
    assignment_id: UUID | None,
    shift_id: UUID | None,
) -> str:
    if RatingEventInbox.objects.filter(
        event_id=event_id,
    ).exists() or RatingEventInbox.objects.filter(source_event_id=event_id).exists():
        return "duplicate"

    # Envelope contract: object, schema_version=1, UUID event_id, occurred_at.
    if (
        not isinstance(event, dict)
        or event.get("schema_version") != 1
        or isinstance(event.get("schema_version"), bool)
        or not isinstance(event.get("schema_version"), int)
        or raw_event_id is None
        or not event_type
        or not isinstance(event.get("payload"), dict)
        or occurred_at is None
    ):
        _log_invalid(event_type, event_id, raw_person_id, "envelope")
        person = _resolve_person(raw_person_id)
        _record_inbox(
            event_id=event_id,
            source_event_id=event_id,
            event=event,
            event_type=event_type,
            person_id=person.pk if person else raw_person_id,
            reason=None,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=occurred_at,
            status=RatingEventInbox.STATUS_INVALID,
            last_error="envelope_contract_error",
        )
        return RatingEventInbox.STATUS_INVALID

    if event_type not in SUPPORTED_EVENTS:
        person = _resolve_person(raw_person_id)
        _record_inbox(
            event_id=event_id,
            source_event_id=event_id,
            event=event,
            event_type=event_type,
            person_id=person.pk if person else raw_person_id,
            reason=None,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=occurred_at,
            status=RatingEventInbox.STATUS_IGNORED,
        )
        return RatingEventInbox.STATUS_IGNORED

    if raw_person_id is None or assignment_id is None or shift_id is None:
        _log_invalid(event_type, event_id, raw_person_id, "payload_contract_error")
        person = _resolve_person(raw_person_id)
        _record_inbox(
            event_id=event_id,
            source_event_id=event_id,
            event=event,
            event_type=event_type,
            person_id=person.pk if person else raw_person_id,
            reason=None,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=occurred_at,
            status=RatingEventInbox.STATUS_INVALID,
            last_error="payload_contract_error",
        )
        return RatingEventInbox.STATUS_INVALID

    # Only read Person (without FOR UPDATE): the recalculation locks the queue
    # row first and then the person/profile, so an extra person lock here would
    # reverse the lock order and allow a deadlock.
    person = Person.objects.filter(pk=raw_person_id).first()
    if person is None:
        _log_invalid(event_type, event_id, raw_person_id, "person_not_found")
        _record_inbox(
            event_id=event_id,
            source_event_id=event_id,
            event=event,
            event_type=event_type,
            person_id=raw_person_id,
            reason=None,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=occurred_at,
            status=RatingEventInbox.STATUS_INVALID,
            last_error="person_not_found",
        )
        return RatingEventInbox.STATUS_INVALID

    person = resolve_canonical_person(person)
    reason = None
    queue_needed = False
    status = RatingEventInbox.STATUS_IGNORED
    last_error = None

    if event_type == EVENT_COMPLETED:
        reason = PerformerRatingEvent.REASON_COMPLETED
        queue_needed = True
        status = RatingEventInbox.STATUS_RECEIVED
    elif event_type == EVENT_ASSIGNMENT_CANCELLED:
        if payload.get("cancelled_by") == "performer" and payload.get("late_cancellation") is True:
            reason = PerformerRatingEvent.REASON_LATE_CANCEL
            queue_needed = True
            status = RatingEventInbox.STATUS_RECEIVED
    elif event_type == EVENT_ABSENCE_PENDING_REVIEW:
        status = RatingEventInbox.STATUS_IGNORED
    elif event_type == EVENT_NO_SHOW:
        reason = PerformerRatingEvent.REASON_NO_SHOW
        queue_needed = True
        status = RatingEventInbox.STATUS_RECEIVED
    elif event_type == EVENT_OUTCOME_CORRECTED:
        missing = [field for field in OUTCOME_CORRECTED_REQUIRED if field not in payload]
        previous_effect = payload.get("previous_rating_effect")
        new_effect = payload.get("rating_effect")
        revision = payload.get("revision")
        contract_error = None
        if missing:
            contract_error = "outcome_corrected_missing_fields"
        elif previous_effect not in RATING_EFFECTS or new_effect not in RATING_EFFECTS:
            contract_error = "outcome_corrected_invalid_rating_effect"
        elif isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            contract_error = "outcome_corrected_invalid_revision"
        if contract_error:
            _log_invalid(event_type, event_id, raw_person_id, contract_error)
            _record_inbox(
                event_id=event_id,
                source_event_id=event_id,
                event=event,
                event_type=event_type,
                person_id=person.pk,
                reason=None,
                assignment_id=assignment_id,
                shift_id=shift_id,
                occurred_at=occurred_at,
                status=RatingEventInbox.STATUS_INVALID,
                last_error=contract_error,
            )
            return RatingEventInbox.STATUS_INVALID
        duplicate_revision = any(
            isinstance(item.payload, dict)
            and isinstance(item.payload.get("payload"), dict)
            and item.payload["payload"].get("revision") == revision
            for item in RatingEventInbox.objects.filter(
                event_type=EVENT_OUTCOME_CORRECTED,
                assignment_id=assignment_id,
            )
            .exclude(status__in=(RatingEventInbox.STATUS_INVALID, RatingEventInbox.STATUS_FAILED))
            .only("payload")
        )
        if duplicate_revision:
            return "duplicate"
        if previous_effect == new_effect:
            status = RatingEventInbox.STATUS_IGNORED
        else:
            has_prior = _has_prior_effect(
                assignment_id,
                previous_effect,
                exclude_source_event_id=event_id,
            )
            if not has_prior:
                if new_effect == PerformerRatingEvent.TARGET_NONE:
                    status = RatingEventInbox.STATUS_IGNORED
                else:
                    reason = new_effect
                    queue_needed = True
                    status = RatingEventInbox.STATUS_RECEIVED
            else:
                reason = PerformerRatingEvent.REASON_MANUAL_ADJUSTMENT
                queue_needed = True
                status = RatingEventInbox.STATUS_RECEIVED

    _record_inbox(
        event_id=event_id,
        source_event_id=event_id,
        event=event,
        event_type=event_type,
        person_id=person.pk,
        reason=reason,
        assignment_id=assignment_id,
        shift_id=shift_id,
        occurred_at=occurred_at,
        status=status,
        last_error=last_error,
    )
    if queue_needed:
        enqueue_recalc_queue(person.pk, occurred_at)
        result = RatingEventInbox.STATUS_RECEIVED
    elif status == RatingEventInbox.STATUS_IGNORED:
        result = RatingEventInbox.STATUS_IGNORED
    else:
        result = status
    logger.info(
        "rating_event_processed",
        extra={
            "event_id": str(event_id),
            "event_type": event_type,
            "person_id": person.pk,
            "reason": reason,
            "result": result,
        },
    )
    return result


def process_event(event: dict) -> str:
    """Accept one operations.shift.v1 envelope into inbox and recalc queue.

    Rating and booking_blocked are never changed here.
    """
    raw_event_id = _uuid(event.get("event_id"))
    event_id = raw_event_id or _deterministic_invalid_uuid(event)
    event_type = event.get("event_type") if isinstance(event.get("event_type"), str) else ""
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    occurred_at = _occurred_at(event.get("occurred_at"))
    raw_person_id = _decimal_id(payload.get("person_id"))
    assignment_id = _uuid(payload.get("assignment_id"))
    shift_id = _uuid(payload.get("shift_id"))
    try:
        with transaction.atomic():
            result = _process_event_transaction(
                event,
                raw_event_id=raw_event_id,
                event_id=event_id,
                event_type=event_type,
                payload=payload,
                occurred_at=occurred_at,
                raw_person_id=raw_person_id,
                assignment_id=assignment_id,
                shift_id=shift_id,
            )
    except IntegrityError:
        if RatingEventInbox.objects.filter(event_id=event_id).exists() or RatingEventInbox.objects.filter(
            source_event_id=event_id
        ).exists():
            return _record_result(event_type, "duplicate")
        raise
    return _record_result(event_type, result)


def _record_result(event_type: str, result: str) -> str:
    record_rating_inbox(event_type or "unknown", result)
    return result


def _record_invalid_raw(raw_text: str, error_code: str) -> str:
    event_id = _deterministic_invalid_uuid(raw_text)
    try:
        with transaction.atomic():
            if RatingEventInbox.objects.filter(event_id=event_id).exists():
                result = "duplicate"
            else:
                RatingEventInbox.objects.create(
                    event_id=event_id,
                    source_event_id=event_id,
                    person_id=None,
                    event_type="",
                    reason=None,
                    occurred_at=None,
                    payload={"raw": raw_text},
                    status=RatingEventInbox.STATUS_INVALID,
                    attempts=1,
                    last_error=error_code,
                )
                result = "invalid"
    except IntegrityError:
        return _record_result("unknown", "duplicate")
    if result == "duplicate":
        return _record_result("unknown", "duplicate")
    logger.error(
        "rating_alert_inbox_invalid",
        extra={
            "alert": "rating_inbox_invalid_events",
            "event_id": str(event_id),
            "event_type": "unknown",
            "reason": None,
            "result": "invalid",
            "error_code": error_code,
        },
    )
    return _record_result("unknown", "invalid")


def handle_raw_message(raw: bytes | str) -> str:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        event = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        return _record_invalid_raw(text, "invalid_json")
    if not isinstance(event, dict):
        return _record_invalid_raw(json.dumps(event, ensure_ascii=False, default=str), "envelope_not_object")
    return process_event(event)


class FailedEventNotPersisted(Exception):
    """The DLQ/failed inbox row could not be written; the offset must not be committed."""


def _record_failed_raw(raw: bytes | str, last_error: str, attempts: int) -> bool:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        event = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        event = {"raw": text}
    if isinstance(event, dict):
        parsed_id = _uuid(event.get("event_id"))
        event_id = parsed_id or _deterministic_invalid_uuid(text)
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        person_id = _decimal_id(payload.get("person_id"))
        assignment_id = _uuid(payload.get("assignment_id"))
        shift_id = _uuid(payload.get("shift_id"))
        event_type = event.get("event_type") if isinstance(event.get("event_type"), str) else ""
        occurred_at = _occurred_at(event.get("occurred_at"))
    else:
        event_id = _deterministic_invalid_uuid(text)
        event = {"raw": text}
        payload = {}
        person_id = assignment_id = shift_id = None
        event_type = ""
        occurred_at = None
    persisted = False
    try:
        with transaction.atomic():
            existing = RatingEventInbox.objects.select_for_update().filter(
                event_id=event_id
            ).first() or RatingEventInbox.objects.select_for_update().filter(source_event_id=event_id).first()
            if existing is not None:
                if existing.status == RatingEventInbox.STATUS_RECEIVED:
                    existing.status = RatingEventInbox.STATUS_FAILED
                existing.attempts = max(existing.attempts, attempts)
                existing.last_error = last_error[:2000]
                existing.save(update_fields=("status", "attempts", "last_error"))
            else:
                RatingEventInbox.objects.create(
                    event_id=event_id,
                    source_event_id=event_id,
                    person_id=person_id,
                    event_type=event_type[:100],
                    reason=None,
                    assignment_id=assignment_id,
                    shift_id=shift_id,
                    occurred_at=occurred_at,
                    payload=event,
                    status=RatingEventInbox.STATUS_FAILED,
                    attempts=attempts,
                    last_error=last_error[:2000],
                )
        persisted = True
    except Exception:
        logger.exception("rating_failed_event_record_error", extra={"event_id": str(event_id), "result": "failed"})
    logger.error(
        "rating_alert_inbox_failed",
        extra={
            "alert": "rating_inbox_failed_events",
            "event_id": str(event_id),
            "event_type": event_type or "unknown",
            "person_id": person_id,
            "result": "failed",
            "persisted": persisted,
        },
    )
    if persisted:
        record_rating_inbox(event_type or "unknown", "failed")
    return persisted


def _process_message_with_retries(raw: bytes | str) -> str:
    max_attempts = max(1, int(settings.RATING_INBOX_MAX_ATTEMPTS))
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return handle_raw_message(raw)
        except Exception as exc:  # database/transient processing error
            last_error = exc
            logger.warning(
                "rating_consumer_retry",
                extra={"attempt": attempt, "max_attempts": max_attempts, "error_code": type(exc).__name__, "result": "retry"},
            )
            if attempt < max_attempts:
                time.sleep(RETRY_DELAY_SECONDS)
    error_text = f"{type(last_error).__name__}: {last_error}"
    if not _record_failed_raw(raw, error_text, max_attempts):
        raise FailedEventNotPersisted(error_text)
    return "failed"


def request_stop(*args, **kwargs) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def run_consumer(*, once: bool = False, poll_interval: float = 1.0) -> int:
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    previous_handler = None
    try:
        previous_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, request_stop)
    except (ValueError, OSError):
        previous_handler = None

    consumer = Consumer(
        {
            "bootstrap.servers": settings.KAFKA_BOOTSTRAP_SERVERS,
            "group.id": GROUP_ID,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    consumer.subscribe([TOPIC])
    logger.info("Started OMS2 rating consumer for %s (group %s)", TOPIC, GROUP_ID)
    processed = 0
    started_at = time.monotonic()
    idle_since = None
    try:
        while not _STOP_REQUESTED:
            message = consumer.poll(max(0.1, poll_interval))
            if message is None:
                if once:
                    now = time.monotonic()
                    if consumer.assignment():
                        if idle_since is None:
                            idle_since = now
                        elif now - idle_since >= max(1.0, poll_interval):
                            return processed
                    elif now - started_at >= 10.0:
                        return processed
                continue
            idle_since = None
            if message.error():
                if message.error().code() != KafkaError._PARTITION_EOF:
                    logger.error("Kafka rating consumer error: %s", message.error())
                continue
            try:
                result = _process_message_with_retries(message.value())
            except FailedEventNotPersisted:
                logger.error(
                    "rating_alert_dlq_persist_failed",
                    extra={
                        "alert": "rating_inbox_failed_events",
                        "partition": message.partition(),
                        "offset": message.offset(),
                        "result": "failed_not_persisted",
                    },
                )
                consumer.seek(TopicPartition(message.topic(), message.partition(), message.offset()))
                time.sleep(RETRY_DELAY_SECONDS)
                continue
            try:
                consumer.commit(message=message, asynchronous=False)
                processed += 1
                logger.info(
                    "rating_consumer_message_committed",
                    extra={
                        "partition": message.partition(),
                        "offset": message.offset(),
                        "result": result,
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to commit rating consumer result",
                    extra={"partition": message.partition(), "offset": message.offset()},
                )
                consumer.seek(TopicPartition(message.topic(), message.partition(), message.offset()))
                time.sleep(RETRY_DELAY_SECONDS)
                continue
            if once:
                # Keep draining messages already available in the broker.
                continue
    finally:
        consumer.close()
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGTERM, previous_handler)
            except (ValueError, OSError):
                pass
    return processed
