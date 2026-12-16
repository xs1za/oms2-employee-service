from __future__ import annotations

import json
import logging
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import jwt
from django.conf import settings
from django.http import HttpRequest, JsonResponse
from jwt.algorithms import RSAAlgorithm

logger = logging.getLogger(__name__)


class AuthKeysUnavailable(Exception):
    """OMS1 JWKS cannot be loaded and no matching cached key exists."""


_CACHE_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_JWKS_KEYS: dict[str, object] = {}
_JWKS_FETCHED_AT = 0.0
_JWKS_LAST_ATTEMPT_AT = 0.0


def _cache_ttl() -> int:
    return max(0, int(getattr(settings, "OMS1_JWKS_CACHE_TTL_SECONDS", 300)))


def _failure_backoff() -> int:
    return max(0, int(getattr(settings, "OMS1_JWKS_FAILURE_BACKOFF_SECONDS", 30)))


def _timeout() -> int:
    return max(1, int(getattr(settings, "OMS1_JWKS_TIMEOUT_SECONDS", 3)))


def _download_jwks() -> dict[str, object]:
    """Fetch OMS1 JWKS and turn RSA public JWKs into verification keys."""
    request = Request(
        settings.OMS1_JWKS_URL,
        headers={"Accept": "application/json"},
        method="GET",
    )
    with urlopen(request, timeout=_timeout()) as response:
        if getattr(response, "status", 200) != 200:
            raise ValueError(f"JWKS endpoint returned status {response.status}")
        document = json.loads(response.read().decode("utf-8"))

    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("JWKS response must contain a keys array")

    keys: dict[str, object] = {}
    for jwk in document["keys"]:
        if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
            continue
        if jwk.get("use") not in (None, "sig"):
            continue
        if jwk.get("alg") not in (None, "RS256"):
            continue
        kid = jwk.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        try:
            keys[kid] = RSAAlgorithm.from_jwk(json.dumps(jwk))
        except (ValueError, TypeError, jwt.InvalidKeyError):
            logger.warning("Skipping malformed JWK with kid %s", kid)
            continue

    if not keys:
        raise ValueError("JWKS response has no usable RSA signing keys")
    return keys


def _refresh_keys(*, force: bool = False, allow_stale: bool = True) -> dict[str, object]:
    """Return cached keys, refreshing them by TTL or on demand.

    A failed refresh keeps a previously loaded key set usable. A cold cache or a
    forced refresh for an unknown kid fails closed with AuthKeysUnavailable.
    """
    global _JWKS_KEYS, _JWKS_FETCHED_AT, _JWKS_LAST_ATTEMPT_AT

    with _CACHE_LOCK:
        cached = dict(_JWKS_KEYS)
        now = time.monotonic()
        fresh = bool(cached) and now - _JWKS_FETCHED_AT < _cache_ttl()
        backing_off = bool(cached) and now - _JWKS_LAST_ATTEMPT_AT < min(_cache_ttl(), _failure_backoff())

    if not force and (fresh or backing_off):
        return cached

    with _REFRESH_LOCK:
        with _CACHE_LOCK:
            cached = dict(_JWKS_KEYS)
            now = time.monotonic()
            if not force:
                if cached and now - _JWKS_FETCHED_AT < _cache_ttl():
                    return cached
                if cached and now - _JWKS_LAST_ATTEMPT_AT < min(_cache_ttl(), _failure_backoff()):
                    return cached
            _JWKS_LAST_ATTEMPT_AT = now

        try:
            keys = _download_jwks()
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            logger.warning("OMS1 JWKS refresh failed: %s", exc.__class__.__name__)
            if allow_stale and cached:
                return cached
            raise AuthKeysUnavailable from exc

        with _CACHE_LOCK:
            _JWKS_KEYS = keys
            _JWKS_FETCHED_AT = time.monotonic()
        return dict(keys)


def _signing_key(kid: str) -> object:
    keys = _refresh_keys()
    if kid in keys:
        return keys[kid]

    # Unknown kid can mean key rotation: refresh the set exactly once.
    keys = _refresh_keys(force=True, allow_stale=False)
    if kid in keys:
        return keys[kid]
    raise jwt.InvalidTokenError("Unknown signing key")


def reset_jwks_cache() -> None:
    global _JWKS_KEYS, _JWKS_FETCHED_AT, _JWKS_LAST_ATTEMPT_AT
    with _CACHE_LOCK:
        _JWKS_KEYS = {}
        _JWKS_FETCHED_AT = 0.0
        _JWKS_LAST_ATTEMPT_AT = 0.0


def warm_jwks_cache() -> None:
    """Populate the JWKS cache at process start; failures are fail-closed later."""
    try:
        _refresh_keys(force=True)
    except AuthKeysUnavailable:
        logger.warning("OMS1 JWKS is unavailable at startup; protected requests fail closed until refresh")


def _invalid_token(message: str) -> JsonResponse:
    return JsonResponse({"detail": {"code": "invalid_token", "message": message}}, status=401)


def _principal_from_claims(claims: dict) -> dict:
    token_type = claims.get("typ")
    if token_type not in ("user", "service"):
        raise jwt.InvalidTokenError("Unsupported token type")

    roles = claims.get("roles") or []
    scopes = claims.get("scopes") or []
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise jwt.InvalidTokenError("roles must be an array of strings")
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise jwt.InvalidTokenError("scopes must be an array of strings")

    user_id = None
    if token_type == "user":
        user_id = claims.get("uid")
        if isinstance(user_id, bool) or not isinstance(user_id, (str, int)) or not str(user_id).strip():
            raise jwt.InvalidTokenError("uid is required for a user token")

    principal = {
        "active": True,
        "subject": claims.get("sub"),
        "type": token_type,
        "audience": claims.get("aud"),
        "scopes": scopes,
        "roles": roles,
        "user_id": user_id,
        "auth_version": claims.get("auth_version", 1),
    }
    if "person_id" in claims:
        principal["person_id"] = str(claims["person_id"]) if claims["person_id"] is not None else None
    if "organization_id" in claims:
        principal["organization_id"] = claims["organization_id"]
    if "display_name" in claims:
        principal["display_name"] = claims["display_name"]
    return principal


def verified_principal(
    request: HttpRequest,
    *,
    audience: str | list[str] | tuple[str, ...] | None = None,
) -> tuple[dict | None, JsonResponse | None]:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return None, _invalid_token("Bearer token is required")

    token = authorization[len("Bearer "):].strip()
    if not token:
        return None, _invalid_token("Bearer token is required")

    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        return None, _invalid_token("Token is invalid")

    if header.get("alg") != "RS256":
        return None, _invalid_token("Token is invalid")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        return None, _invalid_token("Token is invalid")

    try:
        key = _signing_key(kid)
    except AuthKeysUnavailable:
        return None, JsonResponse(
            {"detail": {"code": "auth_keys_unavailable", "message": "Authorization keys are unavailable"}},
            status=503,
        )

    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=audience if audience is not None else settings.OMS1_JWT_AUDIENCE,
            issuer=settings.OMS1_JWT_ISSUER,
            options={"require": ["exp", "iss", "aud", "typ"]},
        )
        principal = _principal_from_claims(claims)
    except jwt.InvalidTokenError:
        return None, _invalid_token("Token is invalid")

    return principal, None


READ_ROLES = {"manager", "supervisor", "administrator"}


def authorize(
    request: HttpRequest,
    *,
    administrator: bool = False,
    scope: str = "employees",
    roles: set[str] | None = None,
) -> tuple[dict | None, JsonResponse | None]:
    principal, error = verified_principal(request)
    if error:
        return None, error

    scopes = set(principal.get("scopes") or [])
    user_roles = set(principal.get("roles") or [])
    is_user = principal.get("type") == "user"
    is_service = principal.get("type") == "service"

    if administrator:
        if not is_user or "administrator" not in user_roles:
            return None, JsonResponse({"detail": {"code": "administrator_required", "message": "Administrator role is required"}}, status=403)
        return principal, None

    if roles is not None:
        if is_user and user_roles.intersection(roles):
            return principal, None
        if is_service and scope in scopes:
            return principal, None
        return None, JsonResponse(
            {"detail": {"code": "role_required", "message": f"Required one of roles: {', '.join(sorted(roles))}"}},
            status=403,
        )

    if not ((is_user and "administrator" in user_roles) or (is_service and scope in scopes)):
        return None, JsonResponse({"detail": {"code": "scope_required", "message": f"Required scope: {scope}"}}, status=403)
    return principal, None


def _forbidden(code: str, message: str) -> JsonResponse:
    return JsonResponse({"detail": {"code": code, "message": message}}, status=403)


def authorize_performer(request: HttpRequest) -> tuple[dict | None, JsonResponse | None]:
    """Authorize performer self-service calls with a user JWT (aud=oms-api)."""
    principal, error = verified_principal(request)
    if error:
        return None, error
    roles = set(principal.get("roles") or [])
    if principal.get("type") != "user" or "performer" not in roles:
        return None, _forbidden("performer_role_required", "Performer role is required")
    person_id = principal.get("person_id")
    if person_id is None or not re.fullmatch(r"[1-9][0-9]*", str(person_id)):
        return None, _forbidden("performer_account_not_linked", "Performer account is not linked to a person")
    principal["person_id"] = str(person_id)
    return principal, None


def _audience_includes(value, expected: str) -> bool:
    if isinstance(value, str):
        return value == expected
    if isinstance(value, (list, tuple, set)):
        return expected in value
    return False


def authorize_booking_state_service(request: HttpRequest) -> tuple[dict | None, JsonResponse | None]:
    """Authorize OMS5 service token (typ=service, sub=OMS5, aud=OMS5, scope employees:blocking:read)."""
    audience = getattr(settings, "OMS5_SERVICE_JWT_AUDIENCE", "OMS5")
    principal, error = verified_principal(request, audience=audience)
    if error:
        return None, error
    if principal.get("type") != "service" or principal.get("subject") != "OMS5":
        return None, _forbidden("scope_required", "Required service OMS5 with scope employees:blocking:read")
    if not _audience_includes(principal.get("audience"), audience):
        return None, _invalid_token("Token audience is invalid for this endpoint")
    scopes = set(principal.get("scopes") or [])
    if "employees:blocking:read" not in scopes:
        return None, _forbidden("scope_required", "Required scope: employees:blocking:read")
    return principal, None


def authorize_registration_service(request: HttpRequest) -> tuple[dict | None, JsonResponse | None]:
    """Authorize OMS1 service registration with aud=OMS2 and employees:register."""
    service_audience = getattr(settings, "OMS2_SERVICE_JWT_AUDIENCE", "OMS2")
    principal, error = verified_principal(
        request,
        audience=[settings.OMS1_JWT_AUDIENCE, service_audience],
    )
    if error:
        return None, error
    if principal.get("type") != "service" or principal.get("subject") != "OMS1":
        return None, _forbidden("scope_required", "Required scope: employees:register")
    if not _audience_includes(principal.get("audience"), service_audience):
        return None, _invalid_token("Token audience is invalid for this endpoint")
    scopes = set(principal.get("scopes") or [])
    if "employees:register" not in scopes:
        return None, _forbidden("scope_required", "Required scope: employees:register")
    return principal, None
