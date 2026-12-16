import base64
import inspect
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.error import URLError
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.employees import auth
from apps.employees.auth import (
    READ_ROLES,
    authorize,
    authorize_booking_state_service,
    authorize_performer,
    authorize_registration_service,
    verified_principal,
)
from jwt.algorithms import RSAAlgorithm


ISSUER = "urn:it-spectr:oms1"
AUDIENCE = "oms-api"


def _b64url(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa_key(kid: str) -> tuple[str, dict]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(public_numbers.n),
        "e": _b64url(public_numbers.e),
    }
    return private_pem, jwk


class _JwksResponse:
    def __init__(self, body: dict):
        self.status = 200
        self.body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


@override_settings(
    OMS1_JWKS_URL="http://oms1.test/.well-known/jwks.json",
    OMS1_JWKS_TIMEOUT_SECONDS=1,
)
class JwksDownloadTest(SimpleTestCase):
    def setUp(self):
        auth.reset_jwks_cache()

    def test_rsa_signing_keys_are_loaded_from_jwks(self):
        _, jwk = _rsa_key("kid-1")
        with patch("apps.employees.auth.urlopen", return_value=_JwksResponse({"keys": [jwk]})):
            keys = auth._download_jwks()
        self.assertEqual(set(keys), {"kid-1"})

    def test_jwks_without_usable_rsa_keys_is_rejected(self):
        with patch(
            "apps.employees.auth.urlopen",
            return_value=_JwksResponse({"keys": [{"kty": "oct", "kid": "symmetric"}]}),
        ):
            with self.assertRaises(ValueError):
                auth._download_jwks()


@override_settings(
    OMS1_JWKS_URL="http://oms1.test/.well-known/jwks.json",
    OMS1_JWKS_CACHE_TTL_SECONDS=300,
    OMS1_JWKS_FAILURE_BACKOFF_SECONDS=30,
    OMS1_JWKS_TIMEOUT_SECONDS=1,
    OMS1_JWT_ISSUER=ISSUER,
    OMS1_JWT_AUDIENCE=AUDIENCE,
)
class LocalJwtValidationTest(SimpleTestCase):
    def setUp(self):
        auth.reset_jwks_cache()
        self.factory = RequestFactory()

        self.private_pem, self.jwk = _rsa_key("kid-1")
        self.private_pem_2, self.jwk_2 = _rsa_key("kid-2")
        self.keys = {"kid-1": RSAAlgorithm.from_jwk(json.dumps(self.jwk))}

        self.download = patch(
            "apps.employees.auth._download_jwks",
            side_effect=lambda: dict(self.keys),
        )
        self.download_mock = self.download.start()
        self.addCleanup(self.download.stop)

    def warm_cache(self):
        auth.warm_jwks_cache()
        self.assertEqual(self.download_mock.call_count, 1)

    def claims(self, **overrides) -> dict:
        now = datetime.now(timezone.utc)
        payload = {
            "sub": "a.ivanov",
            "typ": "user",
            "uid": str(uuid4()),
            "roles": ["manager"],
            "scopes": [],
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        }
        payload.update(overrides)
        return payload

    def token(self, private_pem: str | None = None, kid: str = "kid-1", **overrides) -> str:
        return jwt.encode(
            self.claims(**overrides),
            private_pem or self.private_pem,
            algorithm="RS256",
            headers={"kid": kid},
        )

    def request(self, token: str):
        return self.factory.get("/api/v1/people/1/performer-profile", HTTP_AUTHORIZATION=f"Bearer {token}")

    def error_code(self, response) -> str:
        return json.loads(response.content)["detail"]["code"]

    def test_valid_user_token_is_accepted_without_extra_oms1_call(self):
        self.warm_cache()
        principal, error = verified_principal(self.request(self.token()))
        self.assertIsNone(error)
        self.assertEqual(principal["type"], "user")
        self.assertEqual(principal["roles"], ["manager"])
        self.assertTrue(principal["user_id"])
        self.assertEqual(self.download_mock.call_count, 1)

        principal, error = verified_principal(self.request(self.token()))
        self.assertIsNone(error)
        self.assertEqual(self.download_mock.call_count, 1)

    def test_expired_token_is_rejected(self):
        self.warm_cache()
        expired = int((datetime.now(timezone.utc) - timedelta(seconds=1)).timestamp())
        principal, error = verified_principal(self.request(self.token(exp=expired)))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)
        self.assertEqual(self.error_code(error), "invalid_token")

    def test_wrong_issuer_audience_type_and_missing_uid_are_rejected(self):
        self.warm_cache()
        cases = (
            {"iss": "urn:it-spectr:other"},
            {"aud": "other-api"},
            {"typ": "admin"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                principal, error = verified_principal(self.request(self.token(**overrides)))
                self.assertIsNone(principal)
                self.assertEqual(error.status_code, 401, overrides)
                self.assertEqual(self.error_code(error), "invalid_token")

        no_uid_claims = self.claims()
        no_uid_claims.pop("uid")
        token = jwt.encode(no_uid_claims, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = verified_principal(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)

    def test_invalid_signature_is_rejected_without_accepting_hs256(self):
        self.warm_cache()
        bad_signature = self.token(private_pem=self.private_pem_2, kid="kid-1")
        principal, error = verified_principal(self.request(bad_signature))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)

        hs256 = jwt.encode(self.claims(), "shared-secret", algorithm="HS256", headers={"kid": "kid-1"})
        principal, error = verified_principal(self.request(hs256))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)

    def test_key_rotation_refreshes_once_for_unknown_kid(self):
        self.warm_cache()
        self.keys = {
            "kid-1": RSAAlgorithm.from_jwk(json.dumps(self.jwk)),
            "kid-2": RSAAlgorithm.from_jwk(json.dumps(self.jwk_2)),
        }

        principal, error = verified_principal(self.request(self.token(self.private_pem_2, kid="kid-2")))
        self.assertIsNone(error)
        self.assertEqual(principal["type"], "user")
        self.assertEqual(self.download_mock.call_count, 2)

        principal, error = verified_principal(self.request(self.token(self.private_pem_2, kid="kid-2")))
        self.assertIsNone(error)
        self.assertEqual(self.download_mock.call_count, 2)

    @override_settings(OMS1_JWKS_CACHE_TTL_SECONDS=0, OMS1_JWKS_FAILURE_BACKOFF_SECONDS=0)
    def test_warm_cache_keeps_working_during_jwks_outage(self):
        self.warm_cache()
        self.download_mock.side_effect = URLError("OMS1 is down")

        principal, error = verified_principal(self.request(self.token()))
        self.assertIsNone(error)
        self.assertEqual(principal["type"], "user")
        self.assertEqual(self.download_mock.call_count, 2)

    def test_unknown_kid_during_jwks_outage_fails_closed(self):
        self.warm_cache()
        self.download_mock.side_effect = URLError("OMS1 is down")

        principal, error = verified_principal(self.request(self.token(self.private_pem_2, kid="kid-2")))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 503)
        self.assertEqual(self.error_code(error), "auth_keys_unavailable")

    def test_cold_cache_with_jwks_outage_returns_503(self):
        auth.reset_jwks_cache()
        self.download_mock.side_effect = URLError("OMS1 is down")

        principal, error = verified_principal(self.request(self.token()))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 503)
        self.assertEqual(self.error_code(error), "auth_keys_unavailable")

    def test_normal_request_has_no_online_oms1_verification(self):
        self.warm_cache()
        self.download_mock.reset_mock()

        with patch("apps.employees.auth.urlopen") as urlopen_mock:
            principal, error = verified_principal(self.request(self.token()))

        self.assertIsNone(error)
        self.assertIsNotNone(principal)
        urlopen_mock.assert_not_called()
        self.assertEqual(self.download_mock.call_count, 0)
        self.assertNotIn("/auth/verify", inspect.getsource(auth))

    def test_service_scope_keeps_read_access_but_cannot_mutate(self):
        self.warm_cache()
        service_claims = self.claims(typ="service", scopes=["employees"], roles=[])
        service_claims.pop("uid")
        service_token = jwt.encode(service_claims, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})

        principal, error = authorize(self.request(service_token), roles=READ_ROLES)
        self.assertIsNone(error)
        self.assertEqual(principal["type"], "service")

        _, error = authorize(self.request(service_token), administrator=True)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "administrator_required")

    def test_role_matrix_is_unchanged(self):
        self.warm_cache()
        for role in ("manager", "supervisor", "administrator"):
            with self.subTest(role=role):
                token = self.token(roles=[role])
                principal, error = authorize(self.request(token), roles=READ_ROLES)
                self.assertIsNone(error, role)

        token = self.token(roles=["manager"])
        _, error = authorize(self.request(token), administrator=True)
        self.assertEqual(error.status_code, 403)

        token = self.token(roles=["administrator"])
        principal, error = authorize(self.request(token), administrator=True)
        self.assertIsNone(error)
        self.assertEqual(principal["roles"], ["administrator"])

    def test_bearer_header_is_required(self):
        principal, error = verified_principal(self.factory.get("/api/v1/people"))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)
        self.assertEqual(self.error_code(error), "invalid_token")

    def test_service_registration_token_uses_oms2_audience_and_register_scope(self):
        self.warm_cache()
        claims = self.claims(
            typ="service",
            sub="OMS1",
            aud="OMS2",
            scopes=["employees:register"],
            roles=[],
        )
        claims.pop("uid")
        token = jwt.encode(claims, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_registration_service(self.request(token))
        self.assertIsNone(error)
        self.assertEqual(principal["type"], "service")
        self.assertEqual(principal["subject"], "OMS1")

        missing_scope = self.claims(typ="service", sub="OMS1", aud="OMS2", scopes=["employees"], roles=[])
        missing_scope.pop("uid")
        token = jwt.encode(missing_scope, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_registration_service(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "scope_required")

        user_admin_token = self.token(roles=["administrator"])
        principal, error = authorize_registration_service(self.request(user_admin_token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "scope_required")

        wrong_audience_service = self.claims(typ="service", sub="OMS1", aud="oms-api", scopes=["employees:register"], roles=[])
        wrong_audience_service.pop("uid")
        token = jwt.encode(wrong_audience_service, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_registration_service(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)
        self.assertEqual(self.error_code(error), "invalid_token")

    def test_booking_state_service_token_validation_is_local_and_strict(self):
        self.warm_cache()
        self.download_mock.reset_mock()
        claims = self.claims(
            typ="service",
            sub="OMS5",
            aud="OMS5",
            scopes=["employees:blocking:read"],
            roles=[],
        )
        claims.pop("uid")
        token = jwt.encode(claims, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        with patch("apps.employees.auth.urlopen") as urlopen_mock:
            principal, error = authorize_booking_state_service(self.request(token))
        self.assertIsNone(error)
        self.assertEqual(principal["subject"], "OMS5")
        self.assertEqual(principal["audience"], "OMS5")
        urlopen_mock.assert_not_called()
        self.assertEqual(self.download_mock.call_count, 0)

        user_token = self.token(aud="OMS5", typ="user", roles=["administrator"])
        principal, error = authorize_booking_state_service(self.request(user_token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "scope_required")

        wrong_sub = self.claims(typ="service", sub="OMS2", aud="OMS5", scopes=["employees:blocking:read"], roles=[])
        wrong_sub.pop("uid")
        token = jwt.encode(wrong_sub, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_booking_state_service(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "scope_required")

        missing_scope = self.claims(typ="service", sub="OMS5", aud="OMS5", scopes=["employees"], roles=[])
        missing_scope.pop("uid")
        token = jwt.encode(missing_scope, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_booking_state_service(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "scope_required")

        wrong_audience = self.claims(typ="service", sub="OMS5", aud="oms-api", scopes=["employees:blocking:read"], roles=[])
        wrong_audience.pop("uid")
        token = jwt.encode(wrong_audience, self.private_pem, algorithm="RS256", headers={"kid": "kid-1"})
        principal, error = authorize_booking_state_service(self.request(token))
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 401)
        self.assertEqual(self.error_code(error), "invalid_token")

    def test_performer_authorization_requires_role_and_person_id(self):
        with patch(
            "apps.employees.auth.verified_principal",
            return_value=({"type": "user", "roles": ["manager"], "person_id": "1234"}, None),
        ):
            principal, error = authorize_performer(None)
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "performer_role_required")

        with patch(
            "apps.employees.auth.verified_principal",
            return_value=({"type": "user", "roles": ["performer"]}, None),
        ):
            principal, error = authorize_performer(None)
        self.assertIsNone(principal)
        self.assertEqual(error.status_code, 403)
        self.assertEqual(self.error_code(error), "performer_account_not_linked")

        with patch(
            "apps.employees.auth.verified_principal",
            return_value=({"type": "user", "roles": ["performer"], "person_id": "1234"}, None),
        ):
            principal, error = authorize_performer(None)
        self.assertIsNone(error)
        self.assertEqual(principal["person_id"], "1234")
