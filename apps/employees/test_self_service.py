import json
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.db import IntegrityError, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from apps.employees.models import (
    ApiIdempotencyRecord,
    IntegrationOutbox,
    PerformerEngagementTypeChange,
    PerformerProfile,
    Person,
    PersonContact,
    PersonDocument,
    PersonIdentifier,
    PersonNameHistory,
)
from apps.employees.privacy import decrypt_value, encrypt_value, lookup_hmac
from apps.employees.tests import ApiTestCase, INN, SNILS


REGISTRATION = {
    "surname": "Петров",
    "firstname": "Иван",
    "patronymic": None,
    "gender": "M",
    "phone": "+79991234567",
    "email": "ivan@example.com",
}


class SelfServiceApiTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.performer_person_id = None
        self.performer_auth = patch("apps.employees.api.authorize_performer", side_effect=self._authorize_performer)
        self.performer_auth.start()
        self.addCleanup(self.performer_auth.stop)
        self.registration_auth = patch(
            "apps.employees.api.authorize_registration_service",
            return_value=(
                {
                    "type": "service",
                    "subject": "OMS1",
                    "scopes": ["employees:register"],
                    "roles": [],
                    "user_id": None,
                },
                None,
            ),
        )
        self.registration_auth.start()
        self.addCleanup(self.registration_auth.stop)

    def _authorize_performer(self, request):
        if self.performer_person_id is None:
            return None, self._error(403, "performer_role_required", "Performer role is required")
        return (
            {
                "type": "user",
                "subject": "performer",
                "roles": ["performer"],
                "scopes": [],
                "user_id": "00000000-0000-0000-0000-000000000001",
                "person_id": str(self.performer_person_id),
            },
            None,
        )

    @staticmethod
    def _error(status, code, message):
        from django.http import JsonResponse

        return JsonResponse({"detail": {"code": code, "message": message}}, status=status)

    def register(self, payload=None, key: str | None = None):
        response = self.post_json(
            "/api/v1/people/registration",
            payload or REGISTRATION,
            idempotency_key=key,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.performer_person_id = int(response.json()["person_id"])
        return response

    def profile_payload(self, body: dict):
        return body["performer"]


class RegistrationApiTest(SelfServiceApiTestCase):
    def test_registration_creates_person_verified_phone_pending_email_profile_and_events(self):
        response = self.register(key="11111111-1111-1111-1111-111111111111")
        body = response.json()
        self.assertRegex(body["person_id"], r"^[0-9]+$")
        self.assertEqual(
            self.profile_payload(body),
            {
                "status": "pending_verification",
                "funnel_stage": "PERFORMER_DOCS_PENDING",
                "rating": 4.0,
                "missing_documents": ["passport"],
            },
        )

        person = Person.objects.get(pk=int(body["person_id"]))
        self.assertEqual(person.identity_status, "provisional")
        self.assertEqual(person.name_version, 1)
        history = PersonNameHistory.objects.get(person=person)
        self.assertEqual(history.change_reason, "initial")
        self.assertEqual(history.version, 1)

        phone = PersonContact.objects.get(person=person, contact_type="phone")
        self.assertEqual(phone.verification_status, "verified")
        self.assertIsNotNone(phone.verified_at)
        self.assertTrue(phone.is_primary)
        self.assertTrue(phone.encrypted_value != "+79991234567")
        self.assertEqual(decrypt_value(phone.encrypted_value), "+79991234567")

        email = PersonContact.objects.get(person=person, contact_type="email")
        self.assertEqual(email.verification_status, "pending")
        self.assertIsNone(email.verified_at)
        self.assertTrue(email.is_primary)
        self.assertEqual(decrypt_value(email.encrypted_value), "ivan@example.com")

        profile = PerformerProfile.objects.get(person=person)
        self.assertEqual(profile.status, "active")
        self.assertIsNone(profile.engagement_type)
        self.assertEqual(profile.engagement_type_validation_status, "pending")
        self.assertEqual(profile.medical_book_status, "none")
        self.assertEqual(profile.funnel_stage, "PERFORMER_DOCS_PENDING")
        self.assertEqual(profile.rating, Decimal("4.00"))
        self.assertFalse(profile.booking_blocked)

        identity_event = IntegrationOutbox.objects.get(topic="people.access.v1", aggregate_id=str(person.pk))
        self.assertEqual(identity_event.event_type, "people.identity.changed")
        profile_event = IntegrationOutbox.objects.get(topic="people.performer.v1", aggregate_id=str(person.pk))
        self.assertEqual(profile_event.event_type, "people.performer_profile.changed")
        payload = profile_event.payload["payload"]
        self.assertEqual(payload["rating"], 4.0)
        self.assertIsNone(payload["rating_updated_at"])
        self.assertFalse(payload["booking_blocked"])
        self.assertIsNone(payload["block_reason"])
        self.assertEqual(payload["documents_status"], "none")
        self.assertIsNone(payload["email"])
        self.assertEqual(payload["phone"], "+79991234567")
        self.assertEqual(payload["display_name"], "Иван Петров")
        self.assertEqual(profile_event.aggregate_version, 1)

    def test_registration_is_idempotent_and_conflicts_on_reused_key_with_other_body(self):
        key = "22222222-2222-2222-2222-222222222222"
        first = self.register(key=key)
        second = self.post_json("/api/v1/people/registration", REGISTRATION, idempotency_key=key)
        self.assertEqual(second.status_code, 201, second.content)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(IntegrationOutbox.objects.count(), 2)

        conflict = self.post_json(
            "/api/v1/people/registration",
            {**REGISTRATION, "firstname": "Пётр"},
            idempotency_key=key,
        )
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(conflict.json()["detail"]["code"], "idempotency_key_reuse")
        self.assertEqual(Person.objects.count(), 1)

    def test_registration_validates_body_and_contacts_without_side_effects(self):
        missing_key = self.client.post(
            "/api/v1/people/registration",
            data=json.dumps(REGISTRATION),
            content_type="application/json",
        )
        self.assertEqual(missing_key.status_code, 422, missing_key.content)
        self.assertEqual(missing_key.json()["detail"]["code"], "validation_error")

        invalid_phone = self.post_json(
            "/api/v1/people/registration",
            {**REGISTRATION, "phone": "123"},
        )
        self.assertEqual(invalid_phone.status_code, 422, invalid_phone.content)
        self.assertEqual(invalid_phone.json()["detail"]["code"], "invalid_contact")

        invalid_email = self.post_json(
            "/api/v1/people/registration",
            {**REGISTRATION, "email": "not-an-email"},
        )
        self.assertEqual(invalid_email.status_code, 422, invalid_email.content)
        self.assertEqual(invalid_email.json()["detail"]["code"], "invalid_contact")

        missing_name = self.post_json(
            "/api/v1/people/registration",
            {"firstname": "Иван", "gender": "M", "phone": "+79991234567", "email": "ivan@example.com"},
        )
        self.assertEqual(missing_name.status_code, 422, missing_name.content)
        self.assertEqual(missing_name.json()["detail"]["code"], "validation_error")
        self.assertEqual(Person.objects.count(), 0)
        self.assertEqual(PerformerProfile.objects.count(), 0)
        self.assertEqual(IntegrationOutbox.objects.count(), 0)

    def test_registration_without_email_still_creates_profile(self):
        response = self.post_json(
            "/api/v1/people/registration",
            {**REGISTRATION, "email": None},
        )
        self.assertEqual(response.status_code, 201, response.content)
        person = Person.objects.get(pk=int(response.json()["person_id"]))
        self.assertFalse(PersonContact.objects.filter(person=person, contact_type="email").exists())

    def test_registration_rejects_duplicate_verified_phone(self):
        first = self.post_json("/api/v1/people/registration", REGISTRATION)
        self.assertEqual(first.status_code, 201, first.content)
        second = self.post_json(
            "/api/v1/people/registration",
            {**REGISTRATION, "surname": "Другой", "email": "other@example.com"},
        )
        self.assertEqual(second.status_code, 422, second.content)
        self.assertEqual(second.json()["detail"]["code"], "invalid_contact")
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(IntegrationOutbox.objects.count(), 2)

    def test_phone_unique_conflict_is_mapped_to_invalid_contact(self):
        with patch(
            "apps.employees.api.PersonContact.objects.create",
            side_effect=IntegrityError("duplicate phone"),
        ):
            response = self.post_json("/api/v1/people/registration", REGISTRATION)
        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["detail"]["code"], "invalid_contact")
        self.assertEqual(Person.objects.count(), 0)
        self.assertEqual(PerformerProfile.objects.count(), 0)
        self.assertEqual(IntegrationOutbox.objects.count(), 0)

    def test_malformed_json_returns_validation_error(self):
        response = self.client.post(
            "/api/v1/people/registration",
            data="{not-json",
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=str(uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["detail"]["code"], "validation_error")

    def test_metrics_endpoint_exposes_counters_without_personal_data(self):
        self.register()
        response = self.get_json("/metrics")
        self.assertEqual(response.status_code, 200, response.content)
        content = response.content.decode("utf-8")
        self.assertIn("oms2_performer_registration_total", content)
        self.assertIn("oms2_performer_self_service_request_total", content)
        self.assertNotIn("79001234567", content)
        self.assertNotIn("ivan@example.com", content)


class SelfServiceProfileApiTest(SelfServiceApiTestCase):
    def test_get_own_profile_returns_contract_fields_and_eligibility(self):
        response = self.register()
        person_id = response.json()["person_id"]
        profile = self.get_json("/api/v1/me/performer-profile")
        self.assertEqual(profile.status_code, 200, profile.content)
        body = profile.json()
        self.assertEqual(body["person_id"], person_id)
        self.assertEqual(body["display_name"], "Иван Петров")
        self.assertEqual(body["phone"], "+79991234567")
        self.assertEqual(body["email"], "ivan@example.com")
        self.assertIsNone(body["engagement_type"])
        self.assertEqual(body["engagement_type_validation_status"], "pending")
        self.assertEqual(body["medical_book_status"], "none")
        self.assertEqual(body["funnel_stage"], "PERFORMER_DOCS_PENDING")
        self.assertEqual(body["rating"], 4.0)
        self.assertEqual(body["rating_max"], 5.0)
        self.assertFalse(body["booking_blocked"])
        self.assertIsNone(body["block_reason"])
        self.assertEqual(body["missing_documents"], ["passport"])
        self.assertEqual(body["documents"], [])
        self.assertEqual(body["identifiers"], [])
        self.assertFalse(body["booking_eligibility"]["can_book"])
        self.assertEqual(
            body["booking_eligibility"]["reasons"],
            ["profile_incomplete", "documents_pending", "engagement_type_not_verified"],
        )
        self.assertIsNotNone(body["updated_at"])

    def test_missing_profile_returns_not_found(self):
        person_id = self.create_person("Без", "Профиля")
        self.performer_person_id = person_id
        response = self.get_json("/api/v1/me/performer-profile")
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["detail"]["code"], "performer_profile_not_found")

    def test_engagement_type_change_history_event_and_idempotent_repeat(self):
        person_id = int(self.register().json()["person_id"])
        initial_events = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        response = self.put_json(
            "/api/v1/me/performer-profile/engagement-type",
            {"engagement_type": "self_employed"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {"engagement_type": "self_employed", "engagement_type_validation_status": "pending"},
        )
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.engagement_type, "self_employed")
        self.assertEqual(profile.engagement_type_validation_status, "pending")
        history = PerformerEngagementTypeChange.objects.get(person_id=person_id)
        self.assertEqual(history.change_source, "profile_update")
        self.assertIsNone(history.previous_engagement_type)
        self.assertEqual(history.new_engagement_type, "self_employed")
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), initial_events + 1)
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["engagement_type"], "self_employed")

        repeated = self.put_json(
            "/api/v1/me/performer-profile/engagement-type",
            {"engagement_type": "self_employed"},
        )
        self.assertEqual(repeated.status_code, 200, repeated.content)
        self.assertEqual(repeated.json(), response.json())
        self.assertEqual(PerformerEngagementTypeChange.objects.filter(person_id=person_id).count(), 1)
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), initial_events + 1)
        self.assertEqual(
            IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").aggregate_version,
            latest.aggregate_version,
        )

        verified = self.verify_engagement(person_id, "verified")
        self.assertEqual(verified.status_code, 200, verified.content)
        changed = self.put_json(
            "/api/v1/me/performer-profile/engagement-type",
            {"engagement_type": "gph"},
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        profile.refresh_from_db()
        self.assertEqual(profile.engagement_type, "gph")
        self.assertEqual(profile.engagement_type_validation_status, "pending")
        self.assertIsNone(profile.engagement_type_validated_at)
        self.assertIsNone(profile.engagement_type_validated_by_user_id)
        self.assertIsNone(profile.engagement_type_rejection_reason)
        self.assertEqual(PerformerEngagementTypeChange.objects.filter(person_id=person_id).count(), 2)

    def test_engagement_type_validation_error(self):
        self.register()
        response = self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "invalid"})
        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["detail"]["code"], "invalid_engagement_type")
        missing = self.put_json("/api/v1/me/performer-profile/engagement-type", {})
        self.assertEqual(missing.status_code, 422, missing.content)
        self.assertEqual(missing.json()["detail"]["code"], "validation_error")
        wrong_type = self.put_json(
            "/api/v1/me/performer-profile/engagement-type",
            {"engagement_type": 123},
        )
        self.assertEqual(wrong_type.status_code, 422, wrong_type.content)
        self.assertEqual(wrong_type.json()["detail"]["code"], "validation_error")


class SelfServiceDocumentsApiTest(SelfServiceApiTestCase):
    PASSPORT = {
        "document_type": "passport",
        "passport_kind": "national",
        "issuing_country_code": "RU",
        "document_number": "4510123456",
        "issued_at": "2021-01-01",
        "valid_from": "2021-01-01",
        "valid_to": "2031-01-01",
        "is_primary": True,
    }

    def test_add_passport_returns_metadata_without_number_and_enqueues_profile_event(self):
        person_id = int(self.register().json()["person_id"])
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        response = self.post_json("/api/v1/me/documents", self.PASSPORT)
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "document_id",
                "document_type",
                "passport_kind",
                "issuing_country_code",
                "verification_status",
                "status",
                "issued_at",
                "valid_from",
                "valid_to",
                "is_primary",
            },
        )
        self.assertEqual(body["document_type"], "passport")
        self.assertEqual(body["status"], "pending_verification")
        self.assertEqual(body["verification_status"], "pending")
        self.assertTrue(body["is_primary"])
        self.assertNotIn("4510123456", response.content.decode("utf-8"))

        document = PersonDocument.objects.get(pk=int(body["document_id"]))
        self.assertEqual(document.person_id, person_id)
        self.assertNotIn("4510123456", document.encrypted_number)
        self.assertEqual(decrypt_value(document.encrypted_number), "4510123456")
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        payload = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").payload["payload"]
        self.assertEqual(payload["documents_status"], "pending")

        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertEqual(profile["missing_documents"], [])
        self.assertEqual(len(profile["documents"]), 1)
        self.assertNotIn("4510123456", json.dumps(profile))

    def test_document_validation_errors(self):
        self.register()
        invalid_country = self.post_json("/api/v1/me/documents", {**self.PASSPORT, "issuing_country_code": "RUS"})
        self.assertEqual(invalid_country.status_code, 422, invalid_country.content)
        self.assertEqual(invalid_country.json()["detail"]["code"], "invalid_document")
        missing_valid_from = self.post_json("/api/v1/me/documents", {**self.PASSPORT, "valid_from": None})
        self.assertEqual(missing_valid_from.status_code, 422, missing_valid_from.content)
        self.assertEqual(missing_valid_from.json()["detail"]["code"], "invalid_document")
        reversed_dates = self.post_json(
            "/api/v1/me/documents",
            {**self.PASSPORT, "valid_to": "2020-12-31"},
        )
        self.assertEqual(reversed_dates.status_code, 422, reversed_dates.content)
        invalid_kind = self.post_json("/api/v1/me/documents", {**self.PASSPORT, "passport_kind": None})
        self.assertEqual(invalid_kind.status_code, 422, invalid_kind.content)
        self.assertEqual(PersonDocument.objects.count(), 0)

    def test_document_ignores_foreign_person_id_from_body(self):
        person_id = int(self.register().json()["person_id"])
        other_id = self.create_person("Другой", "Человек")
        response = self.post_json("/api/v1/me/documents", {**self.PASSPORT, "person_id": str(other_id)})
        self.assertEqual(response.status_code, 201, response.content)
        document = PersonDocument.objects.get(pk=int(response.json()["document_id"]))
        self.assertEqual(document.person_id, person_id)
        self.assertFalse(PersonDocument.objects.filter(person_id=other_id).exists())


class SelfServiceIdentifiersApiTest(SelfServiceApiTestCase):
    def test_upsert_inn_replaces_active_identifier_and_enqueues_event(self):
        person_id = int(self.register().json()["person_id"])
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        first = self.client.put(
            "/api/v1/me/identifiers/inn",
            data=json.dumps({"identifier_value": INN}),
            content_type="application/json",
        )
        self.assertEqual(first.status_code, 200, first.content)
        body = first.json()
        self.assertEqual(
            set(body),
            {"identifier_id", "identifier_type", "country_code", "verification_status", "status"},
        )
        self.assertEqual(body["identifier_type"], "inn")
        self.assertEqual(body["country_code"], "RU")
        self.assertEqual(body["verification_status"], "pending")
        self.assertEqual(body["status"], "active")
        identifier = PersonIdentifier.objects.get(pk=int(body["identifier_id"]))
        self.assertEqual(identifier.person_id, person_id)
        self.assertNotIn(INN, identifier.encrypted_value)
        self.assertEqual(decrypt_value(identifier.encrypted_value), INN)
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        payload = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").payload["payload"]
        self.assertEqual(payload["documents_status"], "pending")

        second = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN, "country_code": "RU"})
        self.assertEqual(second.status_code, 200, second.content)
        identifier.refresh_from_db()
        self.assertEqual(identifier.status, "revoked")
        self.assertIsNotNone(identifier.revoked_at)
        active = PersonIdentifier.objects.filter(person_id=person_id, identifier_type="inn", status="active")
        self.assertEqual(active.count(), 1)
        self.assertEqual(active.get().pk, int(second.json()["identifier_id"]))
        self.assertEqual(active.get().verification_status, "pending")

        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertEqual(len(profile["identifiers"]), 2)
        self.assertNotIn(INN, json.dumps(profile))
        self.assertEqual(
            set(profile["identifiers"][0]),
            {"identifier_id", "identifier_type", "country_code", "verification_status", "status"},
        )

    def test_upsert_snils_and_validation_errors(self):
        self.register()
        snils = self.put_json("/api/v1/me/identifiers/snils", {"identifier_value": SNILS, "country_code": "RU"})
        self.assertEqual(snils.status_code, 200, snils.content)
        self.assertEqual(snils.json()["identifier_type"], "snils")

        bad_type = self.put_json("/api/v1/me/identifiers/passport", {"identifier_value": SNILS})
        self.assertEqual(bad_type.status_code, 422, bad_type.content)
        self.assertEqual(bad_type.json()["detail"]["code"], "invalid_identifier")
        bad_country = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN, "country_code": "BY"})
        self.assertEqual(bad_country.status_code, 422, bad_country.content)
        self.assertEqual(bad_country.json()["detail"]["code"], "invalid_identifier")
        bad_value = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": "500100732250"})
        self.assertEqual(bad_value.status_code, 422, bad_value.content)
        self.assertEqual(bad_value.json()["detail"]["code"], "invalid_identifier")

    def test_identifier_requires_existing_profile(self):
        person_id = self.create_person("Без", "Профиля")
        self.performer_person_id = person_id
        response = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN})
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["detail"]["code"], "performer_profile_not_found")


class VerifyEmailContactApiTest(SelfServiceApiTestCase):
    def email_contact(self, person_id: int) -> PersonContact:
        return PersonContact.objects.get(person_id=person_id, contact_type="email")

    def test_verify_email_exposes_email_in_event_and_is_idempotent(self):
        person_id = int(self.register().json()["person_id"])
        contact = self.email_contact(person_id)
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        response = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "verified", "reason": "Документ подтверждён"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["contact_id"], str(contact.pk))
        self.assertEqual(body["verification_status"], "verified")
        self.assertIsNotNone(body["verified_at"])
        contact.refresh_from_db()
        self.assertEqual(contact.verification_status, "verified")
        self.assertIsNotNone(contact.verified_at)
        self.assertEqual(contact.verification_reason, "Документ подтверждён")
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["email"], "ivan@example.com")
        version = latest.aggregate_version

        repeated = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "verified", "reason": "Повтор"},
        )
        self.assertEqual(repeated.status_code, 200, repeated.content)
        self.assertEqual(repeated.json()["verification_status"], "verified")
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        self.assertEqual(
            IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").aggregate_version,
            version,
        )

        conflict = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "rejected", "reason": "Передумал"},
        )
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(conflict.json()["detail"]["code"], "contact_already_decided")

    def test_rejected_email_is_not_published_in_event(self):
        person_id = int(self.register().json()["person_id"])
        contact = self.email_contact(person_id)
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        response = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "rejected", "reason": "Не подтверждён"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["verification_status"], "rejected")
        self.assertIsNone(body["verified_at"])
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertIsNone(latest.payload["payload"]["email"])

        repeated = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "rejected", "reason": "Повтор"},
        )
        self.assertEqual(repeated.status_code, 200, repeated.content)
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)

    def test_verify_email_without_profile_still_enqueues_event(self):
        created = self.post_json(
            "/api/v1/people",
            {
                "surname": "Без",
                "firstname": "Профиля",
                "patronymic": None,
                "gender": "M",
                "contacts": [
                    {"type": "email", "value": "no.profile@example.com", "is_primary": True},
                ],
            },
        )
        self.assertEqual(created.status_code, 201, created.content)
        person_id = int(created.json()["person_id"])
        self.assertFalse(PerformerProfile.objects.filter(person_id=person_id).exists())
        contact = self.email_contact(person_id)
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        response = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{contact.pk}/verify",
            {"decision": "verified", "reason": "Подтверждён"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["email"], "no.profile@example.com")
        self.assertEqual(latest.payload["payload"]["profile_status"], "inactive")

    def test_verify_contact_requires_email_belonging_to_person(self):
        person_id = int(self.register().json()["person_id"])
        other_id = self.create_person("Другой", "Человек")
        phone = PersonContact.objects.get(person_id=person_id, contact_type="phone")
        wrong_type = self.post_json(
            f"/api/v1/people/{person_id}/contacts/{phone.pk}/verify",
            {"decision": "verified", "reason": "Не email"},
        )
        self.assertEqual(wrong_type.status_code, 404, wrong_type.content)
        self.assertEqual(wrong_type.json()["detail"]["code"], "contact_not_found")

        email = self.email_contact(person_id)
        wrong_person = self.post_json(
            f"/api/v1/people/{other_id}/contacts/{email.pk}/verify",
            {"decision": "verified", "reason": "Чужая персона"},
        )
        self.assertEqual(wrong_person.status_code, 404, wrong_person.content)
        self.assertEqual(wrong_person.json()["detail"]["code"], "contact_not_found")


class BookingEligibilityTest(SelfServiceApiTestCase):
    PASSPORT = SelfServiceDocumentsApiTest.PASSPORT

    def test_verified_documents_and_engagement_make_profile_bookable(self):
        person_id = int(self.register().json()["person_id"])
        self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "self_employed"})
        self.post_json("/api/v1/me/documents", self.PASSPORT)
        self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN})
        self.put_json("/api/v1/me/identifiers/snils", {"identifier_value": SNILS})

        pending = self.get_json("/api/v1/me/performer-profile").json()
        self.assertEqual(
            pending["booking_eligibility"]["reasons"],
            ["documents_pending", "engagement_type_not_verified"],
        )
        self.assertFalse(pending["booking_eligibility"]["can_book"])

        document = PersonDocument.objects.get(person_id=person_id)
        passport_response = self.post_json(
            f"/api/v1/people/{person_id}/documents/{document.pk}/verify",
            {"decision": "verified", "reason": "Проверен"},
        )
        self.assertEqual(passport_response.status_code, 200, passport_response.content)
        for identifier_type in ("inn", "snils"):
            identifier = PersonIdentifier.objects.filter(
                person_id=person_id, identifier_type=identifier_type, status="active"
            ).get()
            verified = self.post_json(
                f"/api/v1/people/{person_id}/identifiers/{identifier.pk}/verify",
                {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
            )
            self.assertEqual(verified.status_code, 200, verified.content)
        verified_engagement = self.verify_engagement(person_id, "verified")
        self.assertEqual(verified_engagement.status_code, 200, verified_engagement.content)

        ready = self.get_json("/api/v1/me/performer-profile").json()
        self.assertTrue(ready["booking_eligibility"]["can_book"])
        self.assertEqual(ready["booking_eligibility"]["reasons"], [])
        self.assertEqual(
            IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").payload["payload"]["documents_status"],
            "verified",
        )

        profile = PerformerProfile.objects.get(person_id=person_id)
        profile.booking_blocked = True
        profile.block_reason = "rating_zero"
        profile.blocked_at = timezone.now()
        profile.save(update_fields=("booking_blocked", "block_reason", "blocked_at"))
        blocked = self.get_json("/api/v1/me/performer-profile").json()
        self.assertFalse(blocked["booking_eligibility"]["can_book"])
        self.assertEqual(blocked["booking_eligibility"]["reasons"], ["rating_blocked"])
        self.assertTrue(blocked["booking_blocked"])
        self.assertEqual(blocked["block_reason"], "rating_zero")

    def test_replaced_pending_identifier_does_not_keep_documents_pending(self):
        person_id = int(self.register().json()["person_id"])
        self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "gph"})
        self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN})
        replaced = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN})
        active_inn_id = int(replaced.json()["identifier_id"])
        passport = self.post_json("/api/v1/me/documents", self.PASSPORT)
        self.assertEqual(passport.status_code, 201, passport.content)
        self.put_json("/api/v1/me/identifiers/snils", {"identifier_value": SNILS})

        document_id = int(passport.json()["document_id"])
        self.post_json(
            f"/api/v1/people/{person_id}/documents/{document_id}/verify",
            {"decision": "verified", "reason": "Проверен"},
        )
        verified_inn = self.post_json(
            f"/api/v1/people/{person_id}/identifiers/{active_inn_id}/verify",
            {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
        )
        self.assertEqual(verified_inn.status_code, 200, verified_inn.content)
        snils_id = PersonIdentifier.objects.get(
            person_id=person_id, identifier_type="snils", status="active"
        ).pk
        verified_snils = self.post_json(
            f"/api/v1/people/{person_id}/identifiers/{snils_id}/verify",
            {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
        )
        self.assertEqual(verified_snils.status_code, 200, verified_snils.content)
        verified_engagement = self.verify_engagement(person_id, "verified")
        self.assertEqual(verified_engagement.status_code, 200, verified_engagement.content)

        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertTrue(profile["booking_eligibility"]["can_book"], profile["booking_eligibility"])
        self.assertEqual(profile["booking_eligibility"]["reasons"], [])
        self.assertEqual(
            IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").payload["payload"]["documents_status"],
            "verified",
        )

    def make_bookable_profile(self) -> int:
        person_id = int(self.register().json()["person_id"])
        self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "self_employed"})
        passport = self.post_json("/api/v1/me/documents", self.PASSPORT)
        self.assertEqual(passport.status_code, 201, passport.content)
        self.post_json(
            f"/api/v1/people/{person_id}/documents/{passport.json()['document_id']}/verify",
            {"decision": "verified", "reason": "Проверен"},
        )
        for identifier_type, value in (("inn", INN), ("snils", SNILS)):
            added = self.put_json(
                f"/api/v1/me/identifiers/{identifier_type}",
                {"identifier_value": value},
            )
            self.assertEqual(added.status_code, 200, added.content)
            identifier_id = added.json()["identifier_id"]
            verified = self.post_json(
                f"/api/v1/people/{person_id}/identifiers/{identifier_id}/verify",
                {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
            )
            self.assertEqual(verified.status_code, 200, verified.content)
        engagement = self.verify_engagement(person_id, "verified")
        self.assertEqual(engagement.status_code, 200, engagement.content)
        return person_id

    def test_pending_name_change_certificate_does_not_block_eligibility(self):
        person_id = self.make_bookable_profile()
        certificate = self.post_json(
            "/api/v1/me/documents",
            {
                "document_type": "name_change_certificate",
                "passport_kind": None,
                "issuing_country_code": "RU",
                "document_number": "CERT-123456",
                "issued_at": "2024-01-01",
                "valid_from": None,
                "valid_to": None,
                "is_primary": False,
            },
        )
        self.assertEqual(certificate.status_code, 201, certificate.content)
        self.assertEqual(certificate.json()["status"], "pending_verification")
        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertTrue(profile["booking_eligibility"]["can_book"], profile["booking_eligibility"])
        self.assertEqual(profile["booking_eligibility"]["reasons"], [])
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["documents_status"], "verified")

    def test_non_primary_verified_passport_is_not_treated_as_ready(self):
        person_id = int(self.register().json()["person_id"])
        self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "gph"})
        passport = self.post_json(
            "/api/v1/me/documents",
            {**self.PASSPORT, "is_primary": False},
        )
        self.assertEqual(passport.status_code, 201, passport.content)
        document_id = passport.json()["document_id"]
        self.post_json(
            f"/api/v1/people/{person_id}/documents/{document_id}/verify",
            {"decision": "verified", "reason": "Проверен"},
        )
        for identifier_type, value in (("inn", INN), ("snils", SNILS)):
            added = self.put_json(
                f"/api/v1/me/identifiers/{identifier_type}",
                {"identifier_value": value},
            )
            identifier_id = added.json()["identifier_id"]
            self.post_json(
                f"/api/v1/people/{person_id}/identifiers/{identifier_id}/verify",
                {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
            )
        self.verify_engagement(person_id, "verified")
        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertFalse(profile["booking_eligibility"]["can_book"])
        self.assertIn("documents_pending", profile["booking_eligibility"]["reasons"])
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["documents_status"], "pending")

    def test_rejected_identifier_keeps_status_and_reason_consistent(self):
        person_id = int(self.register().json()["person_id"])
        passport = self.post_json("/api/v1/me/documents", self.PASSPORT)
        self.post_json(
            f"/api/v1/people/{person_id}/documents/{passport.json()['document_id']}/verify",
            {"decision": "verified", "reason": "Проверен"},
        )
        inn = self.put_json("/api/v1/me/identifiers/inn", {"identifier_value": INN})
        snils = self.put_json("/api/v1/me/identifiers/snils", {"identifier_value": SNILS})
        rejected = self.post_json(
            f"/api/v1/people/{person_id}/identifiers/{inn.json()['identifier_id']}/verify",
            {"decision": "rejected", "verification_method": "manual_document", "reason": "Неверный"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.content)
        verified_snils = self.post_json(
            f"/api/v1/people/{person_id}/identifiers/{snils.json()['identifier_id']}/verify",
            {"decision": "verified", "verification_method": "manual_document", "reason": "Проверен"},
        )
        self.assertEqual(verified_snils.status_code, 200, verified_snils.content)
        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertIn("documents_pending", profile["booking_eligibility"]["reasons"])
        self.assertIn("documents_rejected", profile["booking_eligibility"]["reasons"])
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["documents_status"], "rejected")

    def test_rejected_document_produces_documents_rejected_reason(self):
        person_id = int(self.register().json()["person_id"])
        self.put_json("/api/v1/me/performer-profile/engagement-type", {"engagement_type": "gph"})
        response = self.post_json("/api/v1/me/documents", self.PASSPORT)
        document_id = int(response.json()["document_id"])
        rejected = self.post_json(
            f"/api/v1/people/{person_id}/documents/{document_id}/verify",
            {"decision": "rejected", "reason": "Нечитаем"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.content)
        profile = self.get_json("/api/v1/me/performer-profile").json()
        self.assertIn("documents_rejected", profile["booking_eligibility"]["reasons"])
        self.assertEqual(
            IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id").payload["payload"]["documents_status"],
            "rejected",
        )


class AdminDocumentVerifyEventTest(ApiTestCase):
    def test_document_status_change_enqueues_event_without_stage_change(self):
        person_id = self.create_person()
        self.create_profile(person_id, "gph")
        PerformerProfile.objects.filter(person_id=person_id).update(
            first_booked_at=timezone.now(),
            funnel_stage=PerformerProfile.STAGE_BOOKED_SHIFT,
            funnel_stage_changed_at=timezone.now(),
        )
        document = self.create_document(person_id)
        self.assertEqual(document.status_code, 201, document.content)
        document_id = int(document.json()["document_id"])
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["documents_status"], "pending")
        events_before = IntegrationOutbox.objects.filter(topic="people.performer.v1").count()
        rejected = self.verify_document(person_id, document_id, "rejected")
        self.assertEqual(rejected.status_code, 200, rejected.content)
        self.assertEqual(IntegrationOutbox.objects.filter(topic="people.performer.v1").count(), events_before + 1)
        latest = IntegrationOutbox.objects.filter(topic="people.performer.v1").latest("id")
        self.assertEqual(latest.payload["payload"]["documents_status"], "rejected")
        profile = PerformerProfile.objects.get(person_id=person_id)
        self.assertEqual(profile.funnel_stage, PerformerProfile.STAGE_BOOKED_SHIFT)


class MergeProfileEngagementTest(SelfServiceApiTestCase):
    def test_merge_preserves_duplicate_engagement_type_when_canonical_missing(self):
        canonical_id = int(self.register().json()["person_id"])
        duplicate_id = int(
            self.register(
                {
                    **REGISTRATION,
                    "phone": "+79991234568",
                    "email": "duplicate@example.com",
                }
            ).json()["person_id"]
        )
        self.performer_person_id = duplicate_id
        chosen = self.put_json(
            "/api/v1/me/performer-profile/engagement-type",
            {"engagement_type": "self_employed"},
        )
        self.assertEqual(chosen.status_code, 200, chosen.content)
        verified = self.verify_engagement(duplicate_id, "verified")
        self.assertEqual(verified.status_code, 200, verified.content)
        merged = self.post_json(
            f"/api/v1/people/{duplicate_id}/merge",
            {"canonical_person_id": str(canonical_id), "reason_code": "manual_review"},
        )
        self.assertEqual(merged.status_code, 200, merged.content)
        canonical_profile = PerformerProfile.objects.get(person_id=canonical_id)
        self.assertEqual(canonical_profile.engagement_type, "self_employed")
        self.assertEqual(canonical_profile.engagement_type_validation_status, "verified")
        self.assertIsNotNone(canonical_profile.engagement_type_validated_at)
        change = PerformerEngagementTypeChange.objects.get(person_id=canonical_id, change_source="merge")
        self.assertIsNone(change.previous_engagement_type)
        self.assertEqual(change.new_engagement_type, "self_employed")
        self.assertEqual(change.new_validation_status, "verified")


class RatingConstraintTest(ApiTestCase):
    def test_rating_check_constraint_enforces_zero_to_five(self):
        person_id = self.create_person()
        self.create_profile(person_id, "gph")
        for invalid in (Decimal("-0.01"), Decimal("5.01")):
            with self.subTest(rating=invalid):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        PerformerProfile.objects.filter(person_id=person_id).update(rating=invalid)
        with transaction.atomic():
            PerformerProfile.objects.filter(person_id=person_id).update(rating=Decimal("0.00"))
            PerformerProfile.objects.filter(person_id=person_id).update(rating=Decimal("5.00"))


@override_settings(
    PERSON_DATA_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
    PERSON_IDENTIFIER_HMAC_KEY="unit-test-hmac-key-not-for-production",
)
class RegistrationConcurrencyTest(TransactionTestCase):
    def setUp(self):
        self.service_auth = patch(
            "apps.employees.api.authorize_registration_service",
            return_value=(
                {
                    "type": "service",
                    "subject": "OMS1",
                    "scopes": ["employees:register"],
                    "roles": [],
                    "user_id": None,
                },
                None,
            ),
        )
        self.service_auth.start()
        self.addCleanup(self.service_auth.stop)

    def test_parallel_requests_with_same_key_and_body_create_one_person(self):
        key = str(uuid4())
        barrier = threading.Barrier(2)

        def worker():
            connections.close_all()
            client = Client()
            try:
                barrier.wait(timeout=10)
                response = client.post(
                    "/api/v1/people/registration",
                    data=json.dumps(REGISTRATION),
                    content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY=key,
                )
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual([status for status, _ in results], [201, 201], results)
        self.assertEqual(results[0][1]["person_id"], results[1][1]["person_id"], results)
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(PerformerProfile.objects.count(), 1)
        self.assertEqual(IntegrationOutbox.objects.count(), 2)
        self.assertEqual(
            ApiIdempotencyRecord.objects.filter(key=key, scope="people:registration").count(),
            1,
        )
