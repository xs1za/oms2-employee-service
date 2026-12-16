from pathlib import Path

import yaml
from django.test import SimpleTestCase


OPENAPI_PATH = Path(__file__).resolve().parent.parent / "api" / "openapi.yaml"

EXPECTED_OPERATIONS = {
    "oms2CreatePerson",
    "oms2UpsertPerformerProfile",
    "oms2GetPerformerProfile",
    "oms2VerifyEngagementType",
    "oms2CreatePerformerWorkPeriod",
    "oms2TerminatePerformerWorkPeriod",
    "oms2CreatePersonAddress",
    "oms2ListPersonAddresses",
    "oms2SetPrimaryPersonAddress",
    "oms2CreatePersonDocument",
    "oms2VerifyPersonDocument",
    "oms2ReplacePersonDocument",
    "oms2CreatePersonIdentifier",
    "oms2VerifyPersonIdentifier",
    "oms2ChangeLegalName",
    "oms2MergePeople",
    "oms2GetMePerformerProfile",
    "oms2CreateMeDocument",
    "oms2UpsertMeIdentifier",
    "oms2UpdateMeEngagementType",
    "oms2VerifyPersonContact",
    "oms2UnblockPerformerRating",
    "oms2GetPerformerBookingStateInternal",
}

VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}


class PeopleOpenApiTest(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.document = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
        cls.operations = {}
        for path, item in cls.document["paths"].items():
            for method, operation in item.items():
                if method in VERBS:
                    cls.operations[(path, method)] = operation

    def test_parses_as_openapi_31(self):
        self.assertEqual(self.document["openapi"], "3.1.0")
        self.assertIn("info", self.document)
        self.assertNotIn("servers", self.document)

    def test_public_people_paths_are_owned_by_oms2(self):
        expected_paths = {
            "/v1/people",
            "/v1/people/{personId}/performer-profile",
            "/v1/people/{personId}/performer-profile/engagement-type/verify",
            "/v1/people/{personId}/work-periods",
            "/v1/work-periods/{workPeriodId}/terminate",
            "/v1/people/{personId}/addresses",
            "/v1/people/{personId}/addresses/{addressId}/set-primary",
            "/v1/people/{personId}/documents",
            "/v1/people/{personId}/documents/{documentId}/verify",
            "/v1/people/{personId}/documents/{documentId}/replace",
            "/v1/people/{personId}/identifiers",
            "/v1/people/{personId}/identifiers/{identifierId}/verify",
            "/v1/people/{personId}/legal-name-changes",
            "/v1/people/{duplicatePersonId}/merge",
            "/v1/me/performer-profile",
            "/v1/me/documents",
            "/v1/me/identifiers/{identifierType}",
            "/v1/me/performer-profile/engagement-type",
            "/v1/people/{personId}/contacts/{contactId}/verify",
            "/v1/people/{personId}/performer-rating/unblock",
            "/api/v1/internal/people/{personId}/booking-state",
        }
        self.assertEqual(set(self.document["paths"]), expected_paths)

        for (path, method), operation in self.operations.items():
            with self.subTest(path=path, method=method):
                self.assertEqual(operation["x-oms-owner"], "OMS2")
                expected_plane = "internal" if path.startswith("/api/v1/internal/") else "public"
                self.assertEqual(operation["x-oms-plane"], expected_plane)
                expected_family = "performer_self_service" if path.startswith("/v1/me") else "people"
                self.assertEqual(operation["x-oms-api-family"], expected_family)
                if expected_plane == "public":
                    self.assertTrue(path.startswith("/v1/"))
                self.assertTrue(operation["operationId"].startswith("oms2"))
                self.assertEqual(len(operation["tags"]), 1)
                self.assertIn(operation["tags"][0], {"People", "Addresses", "Documents", "Identifiers"})

    def test_operation_ids_cover_registry_and_are_unique(self):
        operation_ids = [operation["operationId"] for operation in self.operations.values()]
        self.assertEqual(len(operation_ids), len(set(operation_ids)))
        self.assertEqual(set(operation_ids), EXPECTED_OPERATIONS)

    def test_performer_profile_stays_a_people_resource(self):
        profile = self.document["paths"]["/v1/people/{personId}/performer-profile"]
        for method in ("get", "put"):
            self.assertEqual(profile[method]["x-oms-owner"], "OMS2")
            self.assertEqual(profile[method]["x-oms-api-family"], "people")
            self.assertIn("People", profile[method]["tags"])

    def test_references_are_local_and_resolve(self):
        components = self.document["components"]

        def walk(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key == "$ref":
                        self.assertTrue(child.startswith("#/components/"), child)
                        section, name = child.removeprefix("#/components/").split("/", 1)
                        self.assertIn(name, components[section], child)
                    else:
                        walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(self.document)

    def test_internal_registration_path_is_not_published(self):
        serialized = OPENAPI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("/api/v1/people/registration", serialized)
        self.assertNotIn("/v1/people/registration", serialized)

    def test_self_service_operations_require_performer_jwt(self):
        for path in (
            "/v1/me/performer-profile",
            "/v1/me/documents",
            "/v1/me/identifiers/{identifierType}",
            "/v1/me/performer-profile/engagement-type",
        ):
            for operation in self.document["paths"][path].values():
                self.assertEqual(operation["security"], [{"bearerAuth": []}])
                self.assertEqual(operation["x-required-roles"], ["performer"])

        contact_verify = self.document["paths"]["/v1/people/{personId}/contacts/{contactId}/verify"]["post"]
        self.assertEqual(contact_verify["x-required-roles"], ["administrator"])

    def test_legacy_employees_api_and_personnel_number_are_absent(self):
        serialized = OPENAPI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("/api/employees", serialized)
        self.assertNotIn("personnel_number", serialized)
        self.assertNotIn("/api/v1/people", serialized)
        self.assertNotIn("/api/v1/me", serialized)
        self.assertNotIn("/oms2", serialized)
        self.assertNotIn("/v1/performers", serialized)

    def test_rating_admin_and_internal_service_operations(self):
        unblock = self.document["paths"]["/v1/people/{personId}/performer-rating/unblock"]["post"]
        self.assertEqual(unblock["x-required-roles"], ["administrator"])
        internal = self.document["paths"]["/api/v1/internal/people/{personId}/booking-state"]["get"]
        self.assertEqual(internal["x-oms-plane"], "internal")
        self.assertEqual(internal["x-required-service-scopes"], ["employees:blocking:read"])
        self.assertEqual(internal["security"], [{"bearerAuth": []}])
