from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections
from django.http import JsonResponse
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.employees.events import RATING_APPLIED_EVENT, RATING_TOPIC
from apps.employees.models import (
    IntegrationOutbox,
    PerformerProfile,
    PerformerRatingEvent,
    Person,
    RatingEventInbox,
    RatingRecalcQueue,
)
from apps.employees.metrics import gauge_value
from apps.employees.rating import check_rating_alerts, recalculate_performer_ratings, refresh_rating_metrics
from apps.employees.rating_consumer import process_event
from apps.employees.tests import ApiTestCase


def _iso(value):
    if isinstance(value, str):
        return value
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class RatingTestBase(ApiTestCase):
    def envelope(self, event_type: str, person_id: int, assignment_id=None, shift_id=None, occurred_at=None, **payload_overrides):
        payload = {
            "person_id": str(person_id),
            "assignment_id": str(assignment_id or uuid4()),
            "shift_id": str(shift_id or uuid4()),
            "performer_id": str(uuid4()),
            "engagement_type": "gph",
        }
        payload.update(payload_overrides)
        return {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "schema_version": 1,
            "occurred_at": _iso(occurred_at or timezone.now()),
            "producer": "oms5",
            "aggregate_type": "shift",
            "aggregate_id": payload["shift_id"],
            "payload": payload,
        }

    def completed(self, person_id: int, **overrides):
        base = {"completed_at": _iso(timezone.now())}
        base.update(overrides)
        return self.envelope("operations.shift.completed", person_id, **base)

    def late_cancel(self, person_id: int, **overrides):
        base = {
            "cancelled_by": "performer",
            "late_cancellation": True,
            "reason_code": "performer_request",
            "cancellation_deadline_hours": 24,
            "cancelled_at": _iso(timezone.now()),
            "shift_starts_at": _iso(timezone.now() + timedelta(hours=2)),
        }
        base.update(overrides)
        return self.envelope("operations.shift.assignment_cancelled", person_id, **base)

    def no_show(self, person_id: int, **overrides):
        base = {"deadline_at": _iso(timezone.now()), "revision": 1}
        base.update(overrides)
        return self.envelope("operations.shift.no_show", person_id, **base)

    def outcome_corrected(
        self,
        person_id: int,
        assignment_id,
        shift_id=None,
        *,
        previous_effect,
        rating_effect,
        revision=1,
        **overrides,
    ):
        base = {
            "shift_id": str(shift_id or uuid4()),
            "close_reason": "paid" if rating_effect == "completed" else "failed",
            "failure_reason": None if rating_effect in ("completed", "none") else "absence",
            "previous_close_reason": "paid",
            "previous_failure_reason": None,
            "previous_rating_effect": previous_effect,
            "rating_effect": rating_effect,
            "revision": revision,
        }
        base.update(overrides)
        return self.envelope(
            "operations.shift.outcome_corrected",
            person_id,
            assignment_id=assignment_id,
            **base,
        )

    def make_performer(self, engagement_type="gph", rating="4.00"):
        person_id = self.create_person("Тестов", "Исполнитель")
        response = self.create_profile(person_id, engagement_type)
        profile_response = self.put_json(
            f"/api/v1/people/{person_id}/performer-profile",
            {"profile_status": "active", "engagement_type": engagement_type},
        )
        self.assertEqual(profile_response.status_code, 200, profile_response.content)
        if rating != "4.00":
            PerformerProfile.objects.filter(person_id=person_id).update(rating=Decimal(rating))
        return person_id

    def run_recalc(self, **kwargs):
        return recalculate_performer_ratings(**kwargs)


class RatingConsumerTest(RatingTestBase):
    def test_completed_is_queued_without_changing_rating_until_recalc(self):
        person_id = self.make_performer()
        profile_before = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile_before.rating, Decimal("4.00"))

        event = self.completed(person_id)
        self.assertEqual(process_event(event), "received")
        inbox = RatingEventInbox.objects.get(event_id=event["event_id"])
        self.assertEqual(inbox.source_event_id, inbox.event_id)
        self.assertEqual(inbox.status, "received")
        self.assertEqual(inbox.reason, "completed")
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=person_id).exists())
        profile_before.refresh_from_db()
        self.assertEqual(profile_before.rating, Decimal("4.00"))
        self.assertFalse(profile_before.booking_blocked)

        self.assertEqual(process_event(event), "duplicate")
        self.assertEqual(RatingEventInbox.objects.count(), 1)
        self.assertEqual(RatingRecalcQueue.objects.count(), 1)

        summary = self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        self.assertEqual(summary["status"], "success")
        self.assertEqual(summary["persons"], 1)
        self.assertEqual(summary["events"], 1)
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("4.20"))
        self.assertIsNotNone(profile.rating_updated_at)
        inbox.refresh_from_db()
        self.assertEqual(inbox.status, "processed")
        self.assertIsNotNone(inbox.applied_at)
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=person_id).exists())
        rating_event = PerformerRatingEvent.objects.get(source_event_id=inbox.source_event_id)
        self.assertEqual(rating_event.reason, "completed")
        self.assertEqual(rating_event.nominal_delta, Decimal("0.20"))
        self.assertEqual(rating_event.applied_delta, Decimal("0.20"))
        self.assertEqual(rating_event.rating_before, Decimal("4.00"))
        self.assertEqual(rating_event.rating_after, Decimal("4.20"))
        self.assertEqual(rating_event.assignment_id, inbox.assignment_id)

        rating_outbox = list(IntegrationOutbox.objects.filter(topic=RATING_TOPIC))
        self.assertEqual(len(rating_outbox), 1)
        envelope = rating_outbox[0].payload
        self.assertEqual(envelope["event_type"], RATING_APPLIED_EVENT)
        self.assertEqual(envelope["aggregate_id"], str(inbox.assignment_id))
        inner = envelope["payload"]
        self.assertEqual(inner["event_id"], str(rating_event.id))
        self.assertEqual(inner["source_event_id"], str(inbox.source_event_id))
        self.assertEqual(inner["person_id"], str(person_id))
        self.assertEqual(inner["assignment_id"], str(inbox.assignment_id))
        self.assertEqual(inner["shift_id"], str(inbox.shift_id))
        self.assertEqual(inner["reason"], "completed")
        self.assertEqual(inner["applied_delta"], 0.2)
        self.assertEqual(inner["aggregate_version"], 1)
        self.assertEqual(inner["occurred_at"], _iso(inbox.occurred_at))

        profile_events = list(
            IntegrationOutbox.objects.filter(
                topic="people.performer.v1",
                event_type="people.performer_profile.changed",
                aggregate_id=str(person_id),
            )
        )
        matching = [item for item in profile_events if item.payload["payload"]["rating"] == 4.2]
        self.assertTrue(matching)
        event_payload = matching[-1].payload["payload"]
        self.assertEqual(event_payload["rating"], 4.2)
        self.assertIn("booking_blocked", event_payload)
        self.assertIn("block_reason", event_payload)
        self.assertIn("rating_updated_at", event_payload)
        self.assertIn("documents_status", event_payload)

        # Repeat of the command must not apply or publish again.
        self.assertEqual(self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))["persons"], 0)
        self.assertEqual(PerformerRatingEvent.objects.filter(person_id=person_id).count(), 1)
        self.assertEqual(IntegrationOutbox.objects.filter(topic=RATING_TOPIC).count(), 1)

    def test_client_timesheet_missing_is_completed_and_ignored_events_do_not_queue(self):
        completed_person = self.make_performer("self_employed")
        missing = self.completed(
            completed_person,
            failure_reason="client_timesheet_missing",
            completion_basis="client_timesheet_missing",
            close_reason="failed",
        )
        self.assertEqual(process_event(missing), "received")
        inbox = RatingEventInbox.objects.get(event_id=missing["event_id"])
        self.assertEqual(inbox.reason, "completed")
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=completed_person).exists())

        ignored_person = self.make_performer()
        timely = self.late_cancel(ignored_person, late_cancellation=False)
        operator = self.late_cancel(ignored_person, cancelled_by="operator", late_cancellation=True)
        absent = self.envelope(
            "operations.shift.absence_pending_review",
            ignored_person,
            deadline_at=_iso(timezone.now()),
            occurred_at=_iso(timezone.now()),
        )
        for event in (timely, operator, absent):
            self.assertEqual(process_event(event), "ignored")
            row = RatingEventInbox.objects.get(event_id=event["event_id"])
            self.assertEqual(row.status, "ignored")
            self.assertIsNone(row.reason)
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=ignored_person).exists())
        self.assertEqual(RatingEventInbox.objects.filter(person_id=ignored_person, status="ignored").count(), 3)
        # deadline_at is preserved in the stored payload.
        absent_row = RatingEventInbox.objects.get(event_id=absent["event_id"])
        self.assertIn("deadline_at", absent_row.payload["payload"])

    def test_invalid_json_raw_and_unknown_event_are_recorded(self):
        from apps.employees.rating_consumer import handle_raw_message

        self.assertEqual(handle_raw_message(b"{not-json"), "invalid")
        raw_row = RatingEventInbox.objects.get(status="invalid")
        self.assertEqual(raw_row.payload, {"raw": "{not-json"})
        self.assertEqual(raw_row.last_error, "invalid_json")
        self.assertEqual(handle_raw_message(b"{not-json"), "duplicate")
        self.assertEqual(RatingEventInbox.objects.filter(status="invalid").count(), 1)

        person_id = self.make_performer()
        unknown = self.envelope("operations.shift.unknown_event", person_id)
        self.assertEqual(process_event(unknown), "ignored")
        row = RatingEventInbox.objects.get(event_id=unknown["event_id"])
        self.assertEqual(row.status, "ignored")
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=person_id).exists())

    def test_invalid_and_contract_errors_are_recorded_without_breaking_consumer(self):
        person_id = self.make_performer()
        bad_schema = self.completed(person_id)
        bad_schema["schema_version"] = 2
        self.assertEqual(process_event(bad_schema), "invalid")
        self.assertEqual(RatingEventInbox.objects.get(event_id=bad_schema["event_id"]).status, "invalid")

        missing_person = self.envelope("operations.shift.completed", person_id, occurred_at=_iso(timezone.now()))
        missing_person["payload"].pop("person_id")
        self.assertEqual(process_event(missing_person), "invalid")
        self.assertEqual(RatingEventInbox.objects.get(event_id=missing_person["event_id"]).status, "invalid")

        assignment_id = uuid4()
        missing_fields = self.outcome_corrected(
            person_id,
            assignment_id,
            previous_effect="completed",
            rating_effect="none",
        )
        missing_fields["payload"].pop("rating_effect")
        self.assertEqual(process_event(missing_fields), "invalid")
        self.assertEqual(RatingEventInbox.objects.get(event_id=missing_fields["event_id"]).status, "invalid")
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=person_id).exists())

    @override_settings(RATING_INBOX_MAX_ATTEMPTS=2)
    def test_consumer_retries_then_records_failed_event(self):
        from apps.employees.rating_consumer import _process_message_with_retries

        raw = json.dumps(
            {
                "event_id": str(uuid4()),
                "event_type": "operations.shift.completed",
                "schema_version": 1,
                "occurred_at": _iso(timezone.now()),
                "payload": {
                    "person_id": "1",
                    "assignment_id": str(uuid4()),
                    "shift_id": str(uuid4()),
                },
            }
        )
        with patch(
            "apps.employees.rating_consumer.handle_raw_message",
            side_effect=RuntimeError("database unavailable"),
        ) as handler, patch("apps.employees.rating_consumer.time.sleep"):
            result = _process_message_with_retries(raw)
        self.assertEqual(result, "failed")
        self.assertEqual(handler.call_count, 2)
        inbox = RatingEventInbox.objects.get(event_type="operations.shift.completed", status="failed")
        self.assertEqual(inbox.attempts, 2)
        self.assertIn("RuntimeError", inbox.last_error)

    @override_settings(RATING_INBOX_MAX_ATTEMPTS=2)
    def test_failed_event_not_persisted_raises_for_offset_retry(self):
        from apps.employees.rating_consumer import FailedEventNotPersisted, _process_message_with_retries

        with patch(
            "apps.employees.rating_consumer.handle_raw_message",
            side_effect=RuntimeError("database unavailable"),
        ), patch("apps.employees.rating_consumer.time.sleep"), patch(
            "apps.employees.rating_consumer._record_failed_raw",
            return_value=False,
        ):
            with self.assertRaises(FailedEventNotPersisted):
                _process_message_with_retries(b'{"event_id": "not-a-uuid"}')

    def test_merged_person_event_is_redirected_to_canonical_person(self):
        canonical_id = self.make_performer()
        duplicate_id = self.make_performer()
        merged = self.post_json(
            f"/api/v1/people/{duplicate_id}/merge",
            {"canonical_person_id": str(canonical_id), "reason_code": "manual_review"},
        )
        self.assertEqual(merged.status_code, 200, merged.content)
        event = self.completed(duplicate_id)
        self.assertEqual(process_event(event), "received")
        inbox = RatingEventInbox.objects.get(event_id=event["event_id"])
        self.assertEqual(inbox.person_id, canonical_id)
        self.assertEqual(inbox.source_event_id, inbox.event_id)
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=canonical_id).exists())
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=duplicate_id).exists())
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        canonical = PerformerProfile.objects.get(person_id=canonical_id)
        duplicate = PerformerProfile.objects.get(person_id=duplicate_id)
        self.assertEqual(canonical.rating, Decimal("4.20"))
        self.assertEqual(duplicate.rating, Decimal("4.00"))
        self.assertEqual(
            PerformerRatingEvent.objects.get(source_event_id=inbox.source_event_id).person_id,
            canonical_id,
        )

    def test_no_show_queues_penalty_and_keeps_deadline_payload(self):
        person_id = self.make_performer("gph")
        event = self.no_show(person_id)
        self.assertEqual(process_event(event), "received")
        row = RatingEventInbox.objects.get(event_id=event["event_id"])
        self.assertEqual(row.reason, "no_show")
        self.assertIn("deadline_at", row.payload["payload"])
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("2.00"))
        rating_event = PerformerRatingEvent.objects.get(source_event_id=row.source_event_id)
        self.assertEqual(rating_event.nominal_delta, Decimal("-2.00"))
        self.assertEqual(rating_event.applied_delta, Decimal("-2.00"))


class RatingRulesTest(RatingTestBase):
    def test_late_cancel_clips_to_zero_blocks_and_later_rise_does_not_unblock(self):
        person_id = self.make_performer(rating="0.20")
        assignment_id = uuid4()
        shift_id = uuid4()
        t1 = timezone.now() - timedelta(minutes=2)
        t2 = timezone.now() - timedelta(minutes=1)
        cancel = self.late_cancel(person_id, assignment_id=assignment_id, shift_id=shift_id, occurred_at=_iso(t1))
        completed = self.completed(
            person_id,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=_iso(t2),
            completed_at=_iso(t2),
        )
        self.assertEqual(process_event(cancel), "received")
        self.assertEqual(process_event(completed), "received")
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))

        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("0.20"))
        self.assertTrue(profile.booking_blocked)
        self.assertEqual(profile.block_reason, "rating_zero")
        self.assertIsNotNone(profile.blocked_at)
        events = list(
            PerformerRatingEvent.objects.filter(person_id=person_id).order_by("occurred_at", "created_at")
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].reason, "late_cancel")
        self.assertEqual(events[0].applied_delta, Decimal("-0.20"))
        self.assertEqual(events[0].rating_after, Decimal("0.00"))
        self.assertEqual(events[1].reason, "completed")
        self.assertEqual(events[1].applied_delta, Decimal("0.20"))
        self.assertEqual(events[1].rating_after, Decimal("0.20"))

    def test_no_show_clips_to_zero(self):
        person_id = self.make_performer(rating="0.50")
        process_event(self.no_show(person_id))
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("0.00"))
        self.assertTrue(profile.booking_blocked)
        self.assertEqual(profile.block_reason, "rating_zero")
        event = PerformerRatingEvent.objects.get(person_id=person_id)
        self.assertEqual(event.nominal_delta, Decimal("-2.00"))
        self.assertEqual(event.applied_delta, Decimal("-0.50"))
        self.assertEqual(event.rating_before, Decimal("0.50"))
        self.assertEqual(event.rating_after, Decimal("0.00"))

    def test_manual_adjustment_uses_clipped_applied_delta_not_nominal(self):
        person_id = self.make_performer(rating="0.50")
        assignment_id = uuid4()
        shift_id = uuid4()
        t0 = timezone.now() - timedelta(minutes=2)
        no_show = self.no_show(
            person_id,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=_iso(t0),
        )
        process_event(no_show)
        correction = self.outcome_corrected(
            person_id,
            assignment_id,
            shift_id=shift_id,
            previous_effect="no_show",
            rating_effect="completed",
            revision=1,
            occurred_at=_iso(t0 + timedelta(minutes=1)),
        )
        process_event(correction)
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("0.70"))
        self.assertTrue(profile.booking_blocked)
        events = list(PerformerRatingEvent.objects.filter(person_id=person_id).order_by("created_at"))
        self.assertEqual([event.reason for event in events], ["no_show", "manual_adjustment"])
        self.assertEqual(events[0].applied_delta, Decimal("-0.50"))
        self.assertEqual(events[1].target_reason, "completed")
        self.assertEqual(events[1].rating_before, Decimal("0.00"))
        self.assertEqual(events[1].rating_after, Decimal("0.70"))
        self.assertEqual(events[1].applied_delta, Decimal("0.70"))
        self.assertEqual(events[1].nominal_delta, Decimal("2.20"))

    def test_completed_clips_at_five_and_no_show_formula(self):
        capped_person = self.make_performer(rating="4.90")
        event = self.completed(capped_person)
        process_event(event)
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=capped_person)
        self.assertEqual(profile.rating, Decimal("5.00"))
        capped_event = PerformerRatingEvent.objects.get(person_id=capped_person)
        self.assertEqual(capped_event.nominal_delta, Decimal("0.20"))
        self.assertEqual(capped_event.applied_delta, Decimal("0.10"))

        no_show_person = self.make_performer("self_employed")
        process_event(self.no_show(no_show_person))
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=no_show_person)
        self.assertEqual(profile.rating, Decimal("2.00"))
        self.assertFalse(profile.booking_blocked)

        at_cap_person = self.make_performer(rating="5.00")
        process_event(self.completed(at_cap_person))
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=at_cap_person)
        self.assertEqual(profile.rating, Decimal("5.00"))
        event_row = PerformerRatingEvent.objects.get(person_id=at_cap_person)
        self.assertEqual(event_row.applied_delta, Decimal("0.00"))

    def test_outcome_correction_paid_to_none_then_no_show_then_paid(self):
        person_id = self.make_performer()
        assignment_id = uuid4()
        shift_id = uuid4()
        t0 = timezone.now() - timedelta(minutes=5)
        original = self.completed(
            person_id,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=_iso(t0),
            completed_at=_iso(t0),
        )
        self.assertEqual(process_event(original), "received")
        correction_to_none = self.outcome_corrected(
            person_id,
            assignment_id,
            shift_id=shift_id,
            previous_effect="completed",
            rating_effect="none",
            revision=1,
            occurred_at=_iso(t0 + timedelta(minutes=1)),
        )
        self.assertEqual(process_event(correction_to_none), "received")
        correction_row = RatingEventInbox.objects.get(event_id=correction_to_none["event_id"])
        self.assertEqual(correction_row.reason, "manual_adjustment")
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))

        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("4.00"))
        events = list(PerformerRatingEvent.objects.filter(person_id=person_id).order_by("occurred_at", "created_at"))
        self.assertEqual([event.reason for event in events], ["completed", "manual_adjustment"])
        self.assertEqual(events[0].applied_delta, Decimal("0.20"))
        self.assertEqual(events[1].target_reason, "none")
        self.assertEqual(events[1].applied_delta, Decimal("-0.20"))
        self.assertEqual(events[1].rating_before, Decimal("4.20"))
        self.assertEqual(events[1].rating_after, Decimal("4.00"))
        self.assertEqual(events[1].correction_of_event_id, events[0].id)
        self.assertEqual(sum(event.applied_delta for event in events), Decimal("0.00"))

        # Repeated revision or source event does not create a second correction.
        repeated_revision = self.outcome_corrected(
            person_id,
            assignment_id,
            shift_id=shift_id,
            previous_effect="completed",
            rating_effect="none",
            revision=1,
            occurred_at=_iso(t0 + timedelta(minutes=2)),
        )
        self.assertEqual(process_event(repeated_revision), "duplicate")
        self.assertEqual(process_event(correction_to_none), "duplicate")
        self.assertEqual(RatingEventInbox.objects.filter(event_type="operations.shift.outcome_corrected").count(), 1)

        confirmed_no_show = self.no_show(
            person_id,
            assignment_id=assignment_id,
            shift_id=shift_id,
            occurred_at=_iso(t0 + timedelta(minutes=3)),
        )
        self.assertEqual(process_event(confirmed_no_show), "received")
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile.refresh_from_db()
        self.assertEqual(profile.rating, Decimal("2.00"))

        correction_to_paid = self.outcome_corrected(
            person_id,
            assignment_id,
            shift_id=shift_id,
            previous_effect="no_show",
            rating_effect="completed",
            revision=2,
            occurred_at=_iso(t0 + timedelta(minutes=4)),
        )
        self.assertEqual(process_event(correction_to_paid), "received")
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile.refresh_from_db()
        self.assertEqual(profile.rating, Decimal("4.20"))
        paid_correction = PerformerRatingEvent.objects.get(
            source_event_id=correction_to_paid["event_id"]
        )
        self.assertEqual(paid_correction.reason, "manual_adjustment")
        self.assertEqual(paid_correction.target_reason, "completed")
        self.assertEqual(paid_correction.applied_delta, Decimal("2.20"))
        assignment_events = PerformerRatingEvent.objects.filter(assignment_id=assignment_id)
        self.assertEqual(sum(event.applied_delta for event in assignment_events), Decimal("0.20"))

    def test_primary_correction_without_prior_accrual(self):
        person_id = self.make_performer()
        no_effect = self.outcome_corrected(
            person_id,
            uuid4(),
            previous_effect="none",
            rating_effect="none",
            revision=1,
        )
        self.assertEqual(process_event(no_effect), "ignored")
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=person_id).exists())

        completed_primary = self.outcome_corrected(
            person_id,
            uuid4(),
            previous_effect="none",
            rating_effect="completed",
            revision=2,
        )
        self.assertEqual(process_event(completed_primary), "received")
        row = RatingEventInbox.objects.get(event_id=completed_primary["event_id"])
        self.assertEqual(row.reason, "completed")
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=person_id).exists())

    def test_cutoff_excludes_later_events_and_keeps_queue_for_next_run(self):
        person_id = self.make_performer()
        early = self.completed(person_id)
        process_event(early)
        cutoff = timezone.now()
        late = self.completed(person_id)
        process_event(late)
        late_row = RatingEventInbox.objects.get(event_id=late["event_id"])
        RatingEventInbox.objects.filter(pk=late_row.pk).update(received_at=cutoff + timedelta(minutes=5))

        future_only_person = self.make_performer()
        future_event = self.completed(future_only_person)
        process_event(future_event)
        future_row = RatingEventInbox.objects.get(event_id=future_event["event_id"])
        RatingEventInbox.objects.filter(pk=future_row.pk).update(received_at=cutoff + timedelta(minutes=5))

        summary = self.run_recalc(cutoff_at=cutoff)
        self.assertEqual(summary["persons"], 1)
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("4.20"))
        late_row.refresh_from_db()
        self.assertEqual(late_row.status, "received")
        self.assertIsNone(late_row.applied_at)
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=person_id).exists())
        future_profile = PerformerProfile.objects.get(person_id=future_only_person)
        self.assertEqual(future_profile.rating, Decimal("4.00"))
        self.assertIsNone(future_profile.rating_updated_at)
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=future_only_person).exists())
        self.assertFalse(
            PerformerRatingEvent.objects.filter(person_id=future_only_person).exists()
        )

        summary = self.run_recalc(cutoff_at=cutoff + timedelta(minutes=10))
        self.assertEqual(summary["persons"], 2)
        profile.refresh_from_db()
        future_profile.refresh_from_db()
        self.assertEqual(profile.rating, Decimal("4.40"))
        self.assertEqual(future_profile.rating, Decimal("4.20"))
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=person_id).exists())
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=future_only_person).exists())

    def test_failed_person_is_skipped_and_retry_is_idempotent(self):
        failing_person_id = self.create_person("Без", "Профиля")
        process_event(self.completed(failing_person_id))
        healthy_person_id = self.make_performer()
        process_event(self.completed(healthy_person_id))

        summary = self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        self.assertEqual(summary["failed_persons"], 1)
        self.assertEqual(summary["persons"], 1)
        healthy = PerformerProfile.objects.get(person_id=healthy_person_id)
        self.assertEqual(healthy.rating, Decimal("4.20"))
        failed_queue = RatingRecalcQueue.objects.get(person_id=failing_person_id)
        self.assertGreater(failed_queue.attempts, 0)
        self.assertIn("performer_profile_not_found", failed_queue.last_error)
        self.assertEqual(RatingEventInbox.objects.get(person_id=failing_person_id).status, "received")

        self.create_profile(failing_person_id, "gph")
        summary = self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        self.assertEqual(summary["persons"], 1)
        self.assertEqual(summary["failed_persons"], 0)
        failing = PerformerProfile.objects.get(person_id=failing_person_id)
        self.assertEqual(failing.rating, Decimal("4.20"))
        self.assertEqual(PerformerRatingEvent.objects.filter(person_id=failing_person_id).count(), 1)
        self.assertEqual(PerformerRatingEvent.objects.filter(person_id=healthy_person_id).count(), 1)
        self.assertFalse(RatingRecalcQueue.objects.filter(person_id=failing_person_id).exists())

    def test_rating_applied_aggregate_version_grows_per_assignment(self):
        person_id = self.make_performer()
        assignment_id = uuid4()
        shift_id = uuid4()
        t0 = timezone.now() - timedelta(minutes=3)
        process_event(
            self.completed(
                person_id,
                assignment_id=assignment_id,
                shift_id=shift_id,
                occurred_at=_iso(t0),
            )
        )
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        process_event(
            self.outcome_corrected(
                person_id,
                assignment_id,
                shift_id=shift_id,
                previous_effect="completed",
                rating_effect="none",
                revision=1,
                occurred_at=_iso(t0 + timedelta(minutes=1)),
            )
        )
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        rows = list(
            IntegrationOutbox.objects.filter(
                topic=RATING_TOPIC,
                aggregate_id=str(assignment_id),
            ).order_by("aggregate_version")
        )
        self.assertEqual([row.aggregate_version for row in rows], [1, 2])
        self.assertEqual(
            [row.payload["payload"]["aggregate_version"] for row in rows],
            [1, 2],
        )
        self.assertEqual(
            [row.payload["payload"]["reason"] for row in rows],
            ["completed", "manual_adjustment"],
        )

    def test_recalc_stops_between_persons_when_stop_requested(self):
        first_id = self.make_performer()
        second_id = self.make_performer()
        t0 = timezone.now() - timedelta(minutes=2)
        t1 = timezone.now() - timedelta(minutes=1)
        process_event(self.completed(first_id, occurred_at=_iso(t0)))
        process_event(self.completed(second_id, occurred_at=_iso(t1)))
        calls = {"count": 0}

        def stop_requested():
            calls["count"] += 1
            return calls["count"] >= 3

        summary = self.run_recalc(
            cutoff_at=timezone.now() + timedelta(seconds=1),
            stop_requested=stop_requested,
        )
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["persons"], 1)
        first = PerformerProfile.objects.get(person_id=first_id)
        second = PerformerProfile.objects.get(person_id=second_id)
        self.assertEqual(first.rating, Decimal("4.20"))
        self.assertEqual(second.rating, Decimal("4.00"))
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=second_id).exists())
        self.assertEqual(RatingEventInbox.objects.get(person_id=second_id).status, "received")

    def test_oldest_unprocessed_alert_and_gauge(self):
        person_id = self.make_performer()
        event = self.completed(person_id)
        process_event(event)
        inbox = RatingEventInbox.objects.get(event_id=event["event_id"])
        old_received = timezone.now() - timedelta(hours=27)
        RatingEventInbox.objects.filter(pk=inbox.pk).update(received_at=old_received)
        now = timezone.now()
        alerts = check_rating_alerts(now=now)
        self.assertIn("rating_unprocessed_oldest_age_gt_26h", alerts)
        refresh_rating_metrics(now=now)
        self.assertGreater(gauge_value("oms2_rating_unprocessed_oldest_age_seconds"), 26 * 3600)
        self.assertEqual(gauge_value("oms2_rating_queue_size"), 1)

    def test_profile_without_events_is_not_selected(self):
        person_id = self.make_performer(rating="4.00")
        outbox_before = IntegrationOutbox.objects.count()
        summary = self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        self.assertEqual(summary["persons"], 0)
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("4.00"))
        self.assertIsNone(profile.rating_updated_at)
        self.assertEqual(IntegrationOutbox.objects.count(), outbox_before)
        self.assertFalse(IntegrationOutbox.objects.filter(topic=RATING_TOPIC).exists())


class RatingUnblockAndBookingStateApiTest(RatingTestBase):
    def test_manual_unblock_is_pending_idempotent_and_applies_on_recalc(self):
        person_id = self.make_performer()
        PerformerProfile.objects.filter(person_id=person_id).update(
            rating=Decimal("0.00"),
            booking_blocked=True,
            block_reason="rating_zero",
            blocked_at=timezone.now(),
        )
        payload = {"target_rating": 4.0, "reason": "проверка оператором"}
        response = self.post_json(f"/api/v1/people/{person_id}/performer-rating/unblock", payload)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(
            response.json(),
            {"person_id": str(person_id), "target_rating": 4.0, "status": "pending"},
        )
        self.assertEqual(RatingEventInbox.objects.filter(person_id=person_id, event_type="manual_unblock").count(), 1)
        inbox = RatingEventInbox.objects.get(person_id=person_id, event_type="manual_unblock")
        self.assertEqual(inbox.source_event_id, inbox.event_id)
        self.assertEqual(inbox.reason, "manual_unblock")
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=person_id).exists())
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("0.00"))
        self.assertTrue(profile.booking_blocked)

        repeated = self.post_json(f"/api/v1/people/{person_id}/performer-rating/unblock", payload)
        self.assertEqual(repeated.status_code, 202, repeated.content)
        self.assertEqual(RatingEventInbox.objects.filter(person_id=person_id, event_type="manual_unblock").count(), 1)

        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile.refresh_from_db()
        self.assertEqual(profile.rating, Decimal("4.00"))
        self.assertFalse(profile.booking_blocked)
        self.assertIsNone(profile.block_reason)
        self.assertIsNone(profile.blocked_at)
        self.assertIsNotNone(profile.blocked_by_user_id)
        rating_event = PerformerRatingEvent.objects.get(source_event_id=inbox.event_id)
        self.assertEqual(rating_event.reason, "manual_unblock")
        self.assertEqual(rating_event.rating_after, Decimal("4.00"))
        self.assertFalse(IntegrationOutbox.objects.filter(topic=RATING_TOPIC).exists())
        profile_events = IntegrationOutbox.objects.filter(
            topic="people.performer.v1",
            event_type="people.performer_profile.changed",
            aggregate_id=str(person_id),
        )
        self.assertTrue(
            any(
                item.payload["payload"]["rating"] == 4.0
                and item.payload["payload"]["rating_updated_at"] is not None
                and item.payload["payload"]["booking_blocked"] is False
                for item in profile_events
            )
        )

        second = self.post_json(
            f"/api/v1/people/{person_id}/performer-rating/unblock",
            {"target_rating": 2.00, "reason": "повторная проверка"},
        )
        self.assertEqual(second.status_code, 202, second.content)
        self.assertEqual(RatingEventInbox.objects.filter(person_id=person_id, event_type="manual_unblock").count(), 2)
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile.refresh_from_db()
        self.assertEqual(profile.rating, Decimal("2.00"))

    def test_unblock_with_different_body_before_recalc_replaces_pending_slot(self):
        person_id = self.make_performer()
        PerformerProfile.objects.filter(person_id=person_id).update(
            rating=Decimal("0.00"),
            booking_blocked=True,
            block_reason="rating_zero",
            blocked_at=timezone.now(),
        )
        first = self.post_json(
            f"/api/v1/people/{person_id}/performer-rating/unblock",
            {"target_rating": 4.0, "reason": "первый запрос"},
        )
        self.assertEqual(first.status_code, 202, first.content)
        second = self.post_json(
            f"/api/v1/people/{person_id}/performer-rating/unblock",
            {"target_rating": 2.0, "reason": "второй запрос"},
        )
        self.assertEqual(second.status_code, 202, second.content)
        pending = list(RatingEventInbox.objects.filter(person_id=person_id, event_type="manual_unblock"))
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].payload["target_rating"], "2.00")
        self.assertEqual(pending[0].payload["reason"], "второй запрос")
        self.run_recalc(cutoff_at=timezone.now() + timedelta(seconds=1))
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.rating, Decimal("2.00"))
        self.assertFalse(profile.booking_blocked)

    def test_unblock_validation_errors_and_roles(self):
        person_id = self.make_performer()
        for target in (3.0, 0.0, 5.0, "bad", True, None):
            response = self.post_json(
                f"/api/v1/people/{person_id}/performer-rating/unblock",
                {"target_rating": target, "reason": "test"},
            )
            self.assertEqual(response.status_code, 422, response.content)
            self.assertEqual(response.json()["detail"]["code"], "invalid_target_rating")
        empty_reason = self.post_json(
            f"/api/v1/people/{person_id}/performer-rating/unblock",
            {"target_rating": 4.0, "reason": "   "},
        )
        self.assertEqual(empty_reason.status_code, 422)
        self.assertEqual(empty_reason.json()["detail"]["code"], "validation_error")

        missing_profile = self.post_json(
            "/api/v1/people/999999/performer-rating/unblock",
            {"target_rating": 4.0, "reason": "test"},
        )
        self.assertEqual(missing_profile.status_code, 404)
        self.assertEqual(missing_profile.json()["detail"]["code"], "performer_profile_not_found")

        person_without_profile = self.create_person("Без", "Профиля")
        missing = self.post_json(
            f"/api/v1/people/{person_without_profile}/performer-rating/unblock",
            {"target_rating": 4.0, "reason": "test"},
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["detail"]["code"], "performer_profile_not_found")

        forbidden_response = JsonResponse(
            {"detail": {"code": "administrator_required", "message": "Administrator role is required"}},
            status=403,
        )
        with self.settings():
            from unittest.mock import patch

            with patch("apps.employees.api.authorize", return_value=(None, forbidden_response)):
                response = self.post_json(
                    f"/api/v1/people/{person_id}/performer-rating/unblock",
                    {"target_rating": 4.0, "reason": "test"},
                )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "administrator_required")

    def test_internal_booking_state_response_and_not_found_errors(self):
        from unittest.mock import patch

        person_id = self.make_performer()
        now = timezone.now()
        PerformerProfile.objects.filter(person_id=person_id).update(
            rating=Decimal("3.80"),
            booking_blocked=True,
            block_reason="rating_zero",
            rating_updated_at=now,
        )
        principal = {
            "type": "service",
            "subject": "OMS5",
            "audience": "OMS5",
            "scopes": ["employees:blocking:read"],
            "roles": [],
            "user_id": None,
        }
        with patch("apps.employees.api.authorize_booking_state_service", return_value=(principal, None)):
            response = self.get_json(f"/api/v1/internal/people/{person_id}/booking-state")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {
                "person_id": str(person_id),
                "rating": 3.8,
                "booking_blocked": True,
                "block_reason": "rating_zero",
                "rating_updated_at": _iso(now),
            },
        )
        with patch("apps.employees.api.authorize_booking_state_service", return_value=(principal, None)):
            missing_person = self.get_json("/api/v1/internal/people/999999/booking-state")
            self.assertEqual(missing_person.status_code, 404)
            self.assertEqual(missing_person.json()["detail"]["code"], "person_not_found")
            no_profile_person = self.create_person("Без", "Профиля")
            missing_profile = self.get_json(f"/api/v1/internal/people/{no_profile_person}/booking-state")
            self.assertEqual(missing_profile.status_code, 404)
            self.assertEqual(missing_profile.json()["detail"]["code"], "performer_profile_not_found")


class OperationsConsumerFailureTest(ApiTestCase):
    @override_settings(OPERATIONS_CONSUMER_MAX_ATTEMPTS=2)
    def test_operations_consumer_retries_then_records_failed_event(self):
        from apps.employees.models import OperationsEventInbox
        from apps.employees.operations_consumer import _process_message_with_retries

        event_id = str(uuid4())
        raw = json.dumps(
            {
                "event_id": event_id,
                "event_type": "operations.shift.assigned",
                "schema_version": 1,
                "occurred_at": _iso(timezone.now()),
                "payload": {
                    "person_id": "1",
                    "assignment_id": str(uuid4()),
                    "shift_id": str(uuid4()),
                },
            }
        )
        with patch(
            "apps.employees.operations_consumer.handle_raw_message",
            side_effect=RuntimeError("database unavailable"),
        ) as handler, patch("apps.employees.operations_consumer.time.sleep"):
            result = _process_message_with_retries(raw)
        self.assertEqual(result, "failed")
        self.assertEqual(handler.call_count, 2)
        row = OperationsEventInbox.objects.get(event_id=event_id)
        self.assertEqual(row.outcome, "failed")
        self.assertEqual(row.payload["_attempts"], 2)
        self.assertIn("RuntimeError", row.payload["_last_error"])


class RatingAdvisoryLockTest(TransactionTestCase):
    def test_second_instance_skips_when_lock_is_busy(self):
        person = Person.objects.create(surname="Тестов", firstname="Блокировка", gender="M")
        PerformerProfile.objects.create(
            person=person,
            status="active",
            engagement_type="gph",
            engagement_type_selected_at=timezone.now(),
            funnel_stage="PERFORMER_PROFILE",
            funnel_stage_changed_at=timezone.now(),
        )
        event = {
            "event_id": str(uuid4()),
            "event_type": "operations.shift.completed",
            "schema_version": 1,
            "occurred_at": _iso(timezone.now()),
            "payload": {
                "person_id": str(person.pk),
                "assignment_id": str(uuid4()),
                "shift_id": str(uuid4()),
                "completed_at": _iso(timezone.now()),
            },
        }

        process_event(event)

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [2026120703])
            self.assertTrue(cursor.fetchone()[0])
        result_holder = {}

        def run_second_instance():
            from django.db import close_old_connections

            close_old_connections()
            try:
                result_holder["summary"] = recalculate_performer_ratings(
                    cutoff_at=timezone.now() + timedelta(seconds=1)
                )
            finally:
                connections.close_all()

        thread = threading.Thread(target=run_second_instance)
        try:
            thread.start()
            thread.join(timeout=30)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [2026120703])
        self.assertFalse(thread.is_alive())
        self.assertEqual(result_holder["summary"]["status"], "skipped")
        profile = PerformerProfile.objects.get(person=person)
        self.assertEqual(profile.rating, Decimal("4.00"))
        self.assertTrue(RatingRecalcQueue.objects.filter(person_id=person.pk).exists())


class RatingSettingsValidationTest(SimpleTestCase):
    def test_zero_or_negative_rating_settings_prevent_startup(self):
        env = os.environ.copy()
        for name in (
            "RATING_RECALC_BATCH_SIZE",
            "RATING_INBOX_MAX_ATTEMPTS",
            "RATING_RECALC_LOCK_KEY",
            "OPERATIONS_CONSUMER_MAX_ATTEMPTS",
        ):
            invalid_env = env.copy()
            invalid_env[name] = "0"
            result = subprocess.run(
                [sys.executable, "manage.py", "check"],
                cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                env=invalid_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(result.returncode, 0, name)
            self.assertIn(name, result.stderr + result.stdout)
