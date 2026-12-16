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
from django.utils import timezone as django_timezone

from apps.employees.funnel import recompute_funnel_stage, refresh_shift_statistics
from apps.employees.models import (
    OperationsEventInbox,
    PerformerProfile,
    PerformerShiftFact,
    Person,
)
from apps.employees.services import resolve_canonical_person

logger = logging.getLogger(__name__)

TOPIC = "operations.performer.v1"
GROUP_ID = "oms2.operations.performer"
EVENT_ASSIGNED = "operations.shift.assigned"
EVENT_COMPLETED = "operations.shift.completed"
SUPPORTED_EVENTS = {EVENT_ASSIGNED, EVENT_COMPLETED}
VALID_ENGAGEMENT_TYPES = {
    PerformerProfile.ENGAGEMENT_GPH,
    PerformerProfile.ENGAGEMENT_SELF_EMPLOYED,
}
RETRY_DELAY_SECONDS = 5.0


def _log_invalid(event: dict, error_code: str) -> None:
    logger.warning(
        "operations_event_invalid",
        extra={
            "event_id": event.get("event_id"),
            "event_type": event.get("event_type"),
            "error_code": error_code,
        },
    )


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


def _record_inbox(event: dict, outcome: str, assignment_id: UUID | None, person_id: int | None) -> OperationsEventInbox:
    return OperationsEventInbox.objects.create(
        event_id=UUID(event["event_id"]),
        event_type=str(event.get("event_type") or "")[:80],
        person_id=person_id,
        assignment_id=assignment_id,
        outcome=outcome,
        payload=event,
        processed_at=django_timezone.now(),
    )


def process_event(event: dict) -> str:
    """Apply one operations.performer.v1 envelope.

    Returns the processing outcome. A database error is raised so that the
    consumer can retry the message without committing its offset.
    """
    event_id = _uuid(event.get("event_id"))
    if event_id is None:
        _log_invalid(event, "event_id")
        return OperationsEventInbox.OUTCOME_INVALID

    event_type = event.get("event_type")
    payload = event.get("payload")
    occurred_at = _occurred_at(event.get("occurred_at"))

    person_id = _decimal_id(payload.get("person_id")) if isinstance(payload, dict) else None
    assignment_id = _uuid(payload.get("assignment_id")) if isinstance(payload, dict) else None

    with transaction.atomic():
        if OperationsEventInbox.objects.select_for_update().filter(event_id=event_id).exists():
            return OperationsEventInbox.OUTCOME_DUPLICATE

        if not isinstance(event_type, str) or not isinstance(payload, dict) or occurred_at is None:
            _log_invalid(event, "envelope")
            _record_inbox(event, OperationsEventInbox.OUTCOME_INVALID, assignment_id, person_id)
            return OperationsEventInbox.OUTCOME_INVALID

        shift_id = _uuid(payload.get("shift_id"))
        performer_id = _uuid(payload.get("performer_id"))
        engagement_type = payload.get("engagement_type")
        if (
            person_id is None
            or assignment_id is None
            or shift_id is None
            or performer_id is None
            or engagement_type not in VALID_ENGAGEMENT_TYPES
        ):
            _log_invalid(event, "payload")
            _record_inbox(event, OperationsEventInbox.OUTCOME_INVALID, assignment_id, person_id)
            return OperationsEventInbox.OUTCOME_INVALID

        if event_type not in SUPPORTED_EVENTS:
            _record_inbox(event, OperationsEventInbox.OUTCOME_IGNORED, assignment_id, person_id)
            return OperationsEventInbox.OUTCOME_IGNORED

        person = Person.objects.select_for_update().filter(pk=person_id).first()
        if person is None:
            logger.info(
                "operations_event_person_not_found",
                extra={"event_id": str(event_id), "event_type": event_type},
            )
            _record_inbox(event, OperationsEventInbox.OUTCOME_PERSON_NOT_FOUND, assignment_id, person_id)
            return OperationsEventInbox.OUTCOME_PERSON_NOT_FOUND

        person = resolve_canonical_person(person)
        fact_type = (
            PerformerShiftFact.FACT_ASSIGNED
            if event_type == EVENT_ASSIGNED
            else PerformerShiftFact.FACT_COMPLETED
        )

        if not PerformerShiftFact.objects.filter(assignment_id=assignment_id, fact_type=fact_type).exists():
            PerformerShiftFact.objects.create(
                event_id=event_id,
                person=person,
                performer_id=performer_id,
                shift_id=shift_id,
                assignment_id=assignment_id,
                fact_type=fact_type,
                engagement_type=engagement_type,
                occurred_at=occurred_at,
            )

        profile = PerformerProfile.objects.select_for_update().filter(person=person).first()
        if profile is not None:
            refresh_shift_statistics(person, profile)
            recompute_funnel_stage(person.pk, enqueue=True)

        try:
            _record_inbox(event, OperationsEventInbox.OUTCOME_APPLIED, assignment_id, person_id)
        except IntegrityError:
            # A concurrent consumer inserted the same event_id first.
            return OperationsEventInbox.OUTCOME_DUPLICATE

    return OperationsEventInbox.OUTCOME_APPLIED


def handle_raw_message(raw: bytes | str) -> str:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        event = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("operations_event_invalid", extra={"error_code": "invalid_json"})
        return OperationsEventInbox.OUTCOME_INVALID
    if not isinstance(event, dict):
        logger.warning("operations_event_invalid", extra={"error_code": "envelope_not_object"})
        return OperationsEventInbox.OUTCOME_INVALID
    return process_event(event)


class FailedEventNotPersisted(Exception):
    """The failed inbox row could not be written; the offset must not be committed."""


def _deterministic_failed_uuid(value: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"oms2-operations-failed:{value}")


def _record_failed_raw(raw: bytes | str, last_error: str, attempts: int) -> bool:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        event = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        event = {"raw": text}
    if not isinstance(event, dict):
        event = {"raw": text}
    parsed_id = _uuid(event.get("event_id"))
    event_id = parsed_id or _deterministic_failed_uuid(text)
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    person_id = _decimal_id(payload.get("person_id"))
    assignment_id = _uuid(payload.get("assignment_id"))
    event_type = event.get("event_type") if isinstance(event.get("event_type"), str) else ""
    persisted = False
    try:
        with transaction.atomic():
            existing = OperationsEventInbox.objects.select_for_update().filter(event_id=event_id).first()
            if existing is not None:
                if existing.outcome != OperationsEventInbox.OUTCOME_APPLIED:
                    existing.outcome = OperationsEventInbox.OUTCOME_FAILED
                    existing.payload = {**existing.payload, "_last_error": last_error[:2000], "_attempts": attempts} if isinstance(existing.payload, dict) else {"raw": existing.payload, "_last_error": last_error[:2000]}
                    existing.person_id = existing.person_id or person_id
                    existing.assignment_id = existing.assignment_id or assignment_id
                    existing.save(update_fields=("outcome", "payload", "person_id", "assignment_id"))
            else:
                OperationsEventInbox.objects.create(
                    event_id=event_id,
                    event_type=event_type[:80],
                    person_id=person_id,
                    assignment_id=assignment_id,
                    outcome=OperationsEventInbox.OUTCOME_FAILED,
                    payload={**event, "_last_error": last_error[:2000], "_attempts": attempts},
                    processed_at=django_timezone.now(),
                )
        persisted = True
    except Exception:
        logger.exception(
            "operations_failed_event_record_error",
            extra={"event_id": str(event_id), "result": "failed"},
        )
    logger.error(
        "operations_alert_inbox_failed",
        extra={
            "alert": "operations_inbox_failed_events",
            "event_id": str(event_id),
            "event_type": event_type or "unknown",
            "person_id": person_id,
            "result": "failed",
            "persisted": persisted,
        },
    )
    return persisted


def _process_message_with_retries(raw: bytes | str) -> str:
    max_attempts = max(1, int(settings.OPERATIONS_CONSUMER_MAX_ATTEMPTS))
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return handle_raw_message(raw)
        except Exception as exc:
            last_error = exc
            logger.warning(
                "operations_consumer_retry",
                extra={
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "error_code": type(exc).__name__,
                    "result": "retry",
                },
            )
            if attempt < max_attempts:
                time.sleep(RETRY_DELAY_SECONDS)
    error_text = f"{type(last_error).__name__}: {last_error}"
    if not _record_failed_raw(raw, error_text, max_attempts):
        raise FailedEventNotPersisted(error_text)
    return OperationsEventInbox.OUTCOME_FAILED


def run_consumer(*, once: bool = False, poll_interval: float = 1.0) -> int:
    stop = {"requested": False}

    def _handle_term(signum, frame):
        stop["requested"] = True

    previous_handler = None
    try:
        previous_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_term)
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
    logger.info("Started OMS2 operations performer consumer for %s", TOPIC)
    processed = 0
    try:
        while not stop["requested"]:
            message = consumer.poll(max(0.1, poll_interval))
            if message is None:
                if once:
                    return processed
                continue
            if message.error():
                if message.error().code() != KafkaError._PARTITION_EOF:
                    logger.error("Kafka operations consumer error: %s", message.error())
                    time.sleep(max(0.1, poll_interval))
                continue
            try:
                _process_message_with_retries(message.value())
            except FailedEventNotPersisted:
                logger.error(
                    "operations_alert_dlq_persist_failed",
                    extra={
                        "alert": "operations_inbox_failed_events",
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
            except Exception:
                logger.exception(
                    "Failed to commit operations performer offset",
                    extra={"partition": message.partition(), "offset": message.offset()},
                )
                consumer.seek(TopicPartition(message.topic(), message.partition(), message.offset()))
                time.sleep(RETRY_DELAY_SECONDS)
                continue
            processed += 1
    finally:
        consumer.close()
        if previous_handler is not None:
            try:
                signal.signal(signal.SIGTERM, previous_handler)
            except (ValueError, OSError):
                pass
    return processed
