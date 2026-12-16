from __future__ import annotations

from datetime import timezone
import uuid

from django.db import transaction
from django.utils import timezone as django_timezone

from apps.employees.models import IntegrationOutbox, Person
from apps.employees.privacy import decrypt_value


ACCESS_TOPIC = "people.access.v1"
PERFORMER_TOPIC = "people.performer.v1"
RATING_TOPIC = "people.performer.rating.v1"
RATING_APPLIED_EVENT = "people.performer.rating_applied.v1"


def _enqueue(topic: str, person_id: int, event_type: str, payload: dict) -> IntegrationOutbox:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Person events must be enqueued inside the business transaction")

    person = Person.objects.select_for_update().get(pk=person_id)
    version_field = "access_event_version" if topic == ACCESS_TOPIC else "performer_event_version"
    version = getattr(person, version_field) + 1
    setattr(person, version_field, version)
    person.save(update_fields=(version_field,))

    occurred_at = django_timezone.now().astimezone(timezone.utc)
    aggregate_id = str(person.pk)
    envelope = {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "schema_version": 1,
        "occurred_at": occurred_at.isoformat().replace("+00:00", "Z"),
        "aggregate_type": "person",
        "aggregate_id": aggregate_id,
        "aggregate_version": version,
        "payload": payload,
    }
    return IntegrationOutbox.objects.create(
        event_id=envelope["event_id"],
        topic=topic,
        event_type=event_type,
        aggregate_type="person",
        aggregate_id=aggregate_id,
        aggregate_version=version,
        payload=envelope,
    )


def enqueue_identity_changed(person: Person, effective_at=None) -> IntegrationOutbox:
    return _enqueue(
        ACCESS_TOPIC,
        person.pk,
        "people.identity.changed",
        {
            "person_id": str(person.pk),
            "display_name": person.display_name,
            "name_version": person.name_version,
            "effective_at": (effective_at or django_timezone.now()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
    )


def _primary_contact_values(person: Person) -> tuple[str | None, str | None]:
    email = phone = None
    contacts = person.contacts.filter(
        status="active", verification_status="verified", is_primary=True
    )
    for contact in contacts:
        value = decrypt_value(contact.encrypted_value)
        if contact.contact_type == "email":
            email = value
        elif contact.contact_type == "phone":
            phone = value
    return email, phone


def performer_profile_payload(person: Person) -> dict | None:
    from apps.employees.funnel import compute_documents_status
    from apps.employees.models import PerformerProfile

    profile = PerformerProfile.objects.filter(person=person).first()
    if profile is None:
        return None
    email, phone = _primary_contact_values(person)
    return {
        "person_id": str(person.pk),
        "profile_status": profile.status,
        "engagement_type": profile.engagement_type,
        "engagement_type_validation_status": profile.engagement_type_validation_status,
        "medical_book_status": profile.medical_book_status,
        "funnel_stage": profile.funnel_stage,
        "completed_shifts_count": profile.completed_shifts_count,
        "display_name": person.display_name,
        "email": email,
        "phone": phone,
        "rating": float(profile.rating),
        "rating_updated_at": (
            profile.rating_updated_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if profile.rating_updated_at
            else None
        ),
        "booking_blocked": profile.booking_blocked,
        "block_reason": profile.block_reason,
        "documents_status": compute_documents_status(person),
    }


def _profileless_performer_payload(person: Person) -> dict:
    from apps.employees.funnel import compute_documents_status
    from apps.employees.models import PerformerProfile

    email, phone = _primary_contact_values(person)
    return {
        "person_id": str(person.pk),
        "profile_status": PerformerProfile.STATUS_INACTIVE,
        "engagement_type": None,
        "engagement_type_validation_status": PerformerProfile.VALIDATION_PENDING,
        "medical_book_status": PerformerProfile.MEDICAL_NONE,
        "funnel_stage": None,
        "completed_shifts_count": 0,
        "display_name": person.display_name,
        "email": email,
        "phone": phone,
        "rating": 4.0,
        "rating_updated_at": None,
        "booking_blocked": False,
        "block_reason": None,
        "documents_status": compute_documents_status(person),
    }


def enqueue_performer_profile_changed(
    person: Person,
    *,
    allow_missing_profile: bool = False,
) -> IntegrationOutbox | None:
    payload = performer_profile_payload(person)
    if payload is None:
        if not allow_missing_profile:
            return None
        payload = _profileless_performer_payload(person)
    return _enqueue(PERFORMER_TOPIC, person.pk, "people.performer_profile.changed", payload)


def enqueue_performer_rating_applied(rating_event) -> IntegrationOutbox | None:
    """Enqueue people.performer.rating_applied.v1 for a booked-shift rating event.

    The Kafka key is assignment_id, so IntegrationOutbox.aggregate_id stores
    assignment_id and aggregate_version is assigned monotonically per assignment.
    """
    from apps.employees.models import IntegrationOutbox

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Rating events must be enqueued inside the business transaction")
    if rating_event.assignment_id is None:
        return None

    aggregate_id = str(rating_event.assignment_id)
    last_version = (
        IntegrationOutbox.objects.filter(topic=RATING_TOPIC, aggregate_id=aggregate_id)
        .order_by("-aggregate_version")
        .values_list("aggregate_version", flat=True)
        .first()
        or 0
    )
    version = last_version + 1
    occurred_at = rating_event.occurred_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    inner_payload = {
        "event_id": str(rating_event.id),
        "source_event_id": str(rating_event.source_event_id),
        "person_id": str(rating_event.person_id),
        "assignment_id": aggregate_id,
        "shift_id": str(rating_event.shift_id) if rating_event.shift_id else None,
        "reason": rating_event.reason,
        "applied_delta": float(rating_event.applied_delta),
        "occurred_at": occurred_at,
        "aggregate_version": version,
    }
    envelope = {
        "event_id": str(uuid.uuid4()),
        "event_type": RATING_APPLIED_EVENT,
        "schema_version": 1,
        "occurred_at": occurred_at,
        "aggregate_type": "assignment",
        "aggregate_id": aggregate_id,
        "aggregate_version": version,
        "payload": inner_payload,
    }
    return IntegrationOutbox.objects.create(
        event_id=envelope["event_id"],
        topic=RATING_TOPIC,
        event_type=RATING_APPLIED_EVENT,
        aggregate_type="assignment",
        aggregate_id=aggregate_id,
        aggregate_version=version,
        payload=envelope,
    )


def enqueue_merge_events(duplicate: Person, canonical: Person, reason_code: str, merged_at) -> tuple[IntegrationOutbox, IntegrationOutbox]:
    payload = {
        "duplicate_person_id": str(duplicate.pk),
        "canonical_person_id": str(canonical.pk),
        "merged_at": merged_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "reason_code": reason_code,
    }
    access = _enqueue(ACCESS_TOPIC, duplicate.pk, "people.merged", payload)
    performer = _enqueue(PERFORMER_TOPIC, duplicate.pk, "people.merged", payload)
    return access, performer
