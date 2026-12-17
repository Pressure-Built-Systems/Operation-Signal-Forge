"""Server-side authorization — presentation login primary, mock password legacy.

Proof validity establishes identity context only. The Authorization Matrix
(scope checks in authorize_capability) remains the sole operational authorizer.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from cryptography.hazmat.primitives.serialization import load_pem_private_key

# ---------------------------------------------------------------------------
# Paths (dev credential material — engineering fixtures only)
# ---------------------------------------------------------------------------

_API_DIR = Path(__file__).resolve().parent
_DEV_CREDENTIALS = _API_DIR / "dev_credentials"
_DEV_KEYS = _API_DIR / "dev_keys"

AUDIENCE_DAPP = "osf:dapp:auth"

# Role → fixture mapping for the engineering presenter helper only.
_DEV_ROLE_FIXTURES: dict[str, dict[str, str]] = {
    "analyst": {
        "vc": "analyst.vc.json",
        "pem": "subject_analyst.pem",
        "label": "HumanitarianAnalyst",
    },
    "commander": {
        "vc": "commander.vc.json",
        "pem": "subject_commander.pem",
        "label": "IncidentCommander",
    },
    "research": {
        "vc": "research.vc.json",
        "pem": "subject_research.pem",
        "label": "ResearchPartner",
    },
}

# ---------------------------------------------------------------------------
# Legacy mock users (password path — non-production, retained for fallback)
# ---------------------------------------------------------------------------

USERS: dict[str, dict[str, Any]] = {
    "analyst@example.org": {
        "password": "analyst",
        "name": "Alex Analyst",
        "role": "HumanitarianAnalyst",
        "scopes": [
            "detections:read",
            "detections:list",
            "capabilities:invoke",
            "capabilities:invoke:investigate",
        ],
        "did": "did:example:analyst-001",
        "org": "did:example:org-relief-alpha",
    },
    "commander@example.org": {
        "password": "commander",
        "name": "Casey Commander",
        "role": "IncidentCommander",
        "scopes": [
            "detections:read",
            "detections:list",
            "capabilities:invoke",
            "capabilities:invoke:investigate",
            "cells:status:write",
            "alerts:subscribe",
        ],
        "did": "did:example:commander-001",
        "org": "did:example:org-relief-alpha",
    },
    "research@example.org": {
        "password": "research",
        "name": "Riley Research",
        "role": "ResearchPartner",
        "scopes": ["detections:read", "detections:list"],
        "did": "did:example:research-001",
        "org": "did:example:org-partner-research",
    },
}

CAPABILITY_REQUIRED_SCOPES: dict[str, list[str]] = {
    "ping": [],
    "generate_detection_brief": ["capabilities:invoke", "detections:read"],
    "recommend_next_sensor": ["capabilities:invoke", "detections:read"],
    "investigate_anomaly": [
        "capabilities:invoke:investigate",
        "detections:read",
    ],
    "execute_sandbox_task": ["capabilities:invoke"],
}

TOKEN_TTL_SECONDS = 8 * 60 * 60
_tokens: dict[str, dict[str, Any]] = {}


@dataclass
class AuthZContext:
    subject_id: str
    org_id: str
    role: str
    scopes: list[str]
    assurance: str = "mock_password"
    expires_at: float = 0.0
    presentation_id: str = ""
    name: str = ""
    email: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def has_scopes(self, required: list[str]) -> bool:
        have = set(self.scopes)
        return all(s in have for s in required)


def _issue_token(ctx: AuthZContext) -> str:
    token = secrets.token_urlsafe(32)
    _tokens[token] = {"ctx": ctx, "expires_at": ctx.expires_at}
    return token


# ---------------------------------------------------------------------------
# Legacy password login (retained; assurance = mock_password)
# ---------------------------------------------------------------------------

def _mock_password_allowed() -> bool:
    """Legacy password path — off in production profile unless explicitly overridden."""
    from dapp_api.runtime_profile import allow_mock_password

    return allow_mock_password()


def login(
    email: str, password: str
) -> tuple[Optional[str], Optional[AuthZContext], Optional[str]]:
    """Legacy mock password login. Not production identity assurance.

    Disabled when SF_ALLOW_MOCK_PASSWORD is 0/false/off.
    """
    if not _mock_password_allowed():
        return None, None, "mock_password_disabled"
    key = (email or "").strip().lower()
    user = USERS.get(key)
    if not user or user["password"] != password:
        return None, None, "Invalid credentials"

    now = time.time()
    ctx = AuthZContext(
        subject_id=user["did"],
        org_id=user["org"],
        role=user["role"],
        scopes=list(user["scopes"]),
        assurance="mock_password",
        expires_at=now + TOKEN_TTL_SECONDS,
        presentation_id=secrets.token_hex(8),
        name=user["name"],
        email=key,
        metadata={"auth_method": "password_legacy"},
    )
    return _issue_token(ctx), ctx, None


# ---------------------------------------------------------------------------
# Presentation-based login (primary path)
# ---------------------------------------------------------------------------

def issue_login_challenge(ttl_seconds: int = 300) -> dict[str, Any]:
    """Issue a replay-resistant challenge for credential presentation."""
    from identity_runtime.presentation import issue_challenge

    return issue_challenge(audience=AUDIENCE_DAPP, ttl_seconds=ttl_seconds)


def login_with_presentation(
    credential: dict[str, Any],
    proof: dict[str, Any],
    challenge: Optional[dict[str, Any]] = None,
) -> tuple[Optional[str], Optional[AuthZContext], Optional[str]]:
    """
    Verify a presented credential + subject-binding proof, then issue a session.

    Steps (fail closed):
      1. Issuer envelope signature
      2. Credential status (not revoked)
      3. Subject possession binding against challenge/nonce
      4. Trust Registry: issuer active and type allowed
      5. Scope mapping from credential type (not from client claims)
      6. Session token + AuthZContext

    Success establishes identity context only. It does not grant operational
    permission beyond the scopes derived for the Matrix check.
    """
    from identity_runtime.credential_status import check_status
    from identity_runtime.envelope import verify_envelope
    from identity_runtime.presentation import verify_subject_binding
    from identity_runtime.scope_mapper import scopes_for_credential_type

    if not isinstance(credential, dict):
        return None, None, "credential_not_object"
    if not isinstance(proof, dict):
        return None, None, "proof_not_object"

    # 1. Issuer signature
    ok, reason = verify_envelope(credential)
    if not ok:
        return None, None, f"issuer_verification_failed:{reason}"

    # 2. Status / revocation
    cred_id = credential.get("id") or ""
    ok, reason = check_status(cred_id)
    if not ok:
        return None, None, f"credential_status_failed:{reason}"

    # Expiration (simple ISO compare; fail closed on missing/malformed)
    exp = credential.get("expirationDate") or ""
    if not exp:
        return None, None, "credential_missing_expiration"
    try:
        # Allow trailing Z
        from datetime import datetime, timezone

        exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            return None, None, "credential_expiration_not_timezone_aware"
        if datetime.now(timezone.utc) > exp_dt:
            return None, None, "credential_expired"
    except Exception:
        return None, None, "credential_expiration_unparseable"

    # 3. Subject binding (PoP + nonce consume)
    ok, reason = verify_subject_binding(
        credential=credential,
        proof=proof,
        challenge=challenge,
        require_binding=True,
    )
    if not ok:
        return None, None, f"subject_binding_failed:{reason}"

    subject = (credential.get("credentialSubject") or {})
    subject_did = subject.get("id") or subject.get("did") or ""
    if not subject_did:
        return None, None, "missing_subject_did"

    cred_type = subject.get("credentialType") or ""
    if not cred_type:
        return None, None, "missing_credential_type"

    issuer = credential.get("issuer") or ""
    if not issuer:
        return None, None, "missing_issuer"

    # 4. Trust Registry — issuer trusted for this credential type *right now*
    from identity_runtime.trust_registry import issuer_allows_type

    ok, reason = issuer_allows_type(issuer, cred_type)
    if not ok:
        return None, None, f"trust_registry_failed:{reason}"

    scopes = scopes_for_credential_type(cred_type)
    if not scopes:
        # Unknown type → no scopes (fail closed for capability use)
        scopes = []

    name = subject.get("name") or ""
    org = subject.get("org") or issuer

    now = time.time()
    presentation_id = secrets.token_hex(12)
    ctx = AuthZContext(
        subject_id=subject_did,
        org_id=org,
        role=cred_type,
        scopes=list(scopes),
        assurance="credential_presentation",
        expires_at=now + TOKEN_TTL_SECONDS,
        presentation_id=presentation_id,
        name=name,
        email="",  # not derived from password path
        metadata={
            "auth_method": "credential_presentation",
            "credential_id": cred_id,
            "issuer_did": issuer,
            "credential_type": cred_type,
        },
    )
    return _issue_token(ctx), ctx, None



def ensure_dev_subject_dids() -> None:
    """Register fixture subject DID documents in the local resolver (idempotent)."""
    from identity_runtime.did_document import create_did_document, make_verification_method
    from identity_runtime.did_key import public_key_to_did_key
    from identity_runtime.did_resolver import get_resolver, LocalDidResolver

    resolver = get_resolver()
    if not hasattr(resolver, "put"):
        return
    for _role, fixture in _DEV_ROLE_FIXTURES.items():
        pem_path = _DEV_KEYS / fixture["pem"]
        if not pem_path.is_file():
            continue
        try:
            private = load_pem_private_key(pem_path.read_bytes(), password=None)
            did = public_key_to_did_key(private.public_key())
            existing, _err = resolver.resolve(did)
            if existing:
                continue
            mb = did[len("did:key:") :]
            vm = make_verification_method(
                did=did, key_id="key-1", public_key_multibase=mb
            )
            doc = create_did_document(
                did,
                verification_methods=[vm],
                authentication=[vm["id"]],
                identity_type="Person",
            )
            resolver.put(doc)  # type: ignore[attr-defined]
        except Exception:
            continue


def build_dev_presentation(
    role: str,
    challenge: dict[str, Any],
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[str]]:
    """
    Engineering-only helper: load fixture VC + sign possession proof with
    the matching subject PEM. Simulates a holder agent when no wallet is present.

    MUST NOT be exposed in production profiles without an explicit gate.
    """
    from dapp_api.runtime_profile import allow_dev_holder

    if not allow_dev_holder():
        return None, None, "dev_holder_disabled"
    ensure_dev_subject_dids()
    from identity_runtime.presentation import create_possession_proof

    key = (role or "").strip().lower()
    fixture = _DEV_ROLE_FIXTURES.get(key)
    if not fixture:
        return None, None, f"unknown_dev_role:{role}"

    vc_path = _DEV_CREDENTIALS / fixture["vc"]
    pem_path = _DEV_KEYS / fixture["pem"]
    if not vc_path.is_file() or not pem_path.is_file():
        return None, None, "dev_fixture_missing"

    try:
        credential = json.loads(vc_path.read_text(encoding="utf-8"))
    except Exception as e:
        return None, None, f"dev_vc_load_failed:{e}"

    try:
        private = load_pem_private_key(pem_path.read_bytes(), password=None)
    except Exception as e:
        return None, None, f"dev_key_load_failed:{e}"

    subject = (credential.get("credentialSubject") or {})
    subject_did = subject.get("id") or ""
    credential_id = credential.get("id") or ""
    if not subject_did or not credential_id:
        return None, None, "dev_vc_incomplete"

    vm_id = f"{subject_did}#key-1"
    try:
        proof = create_possession_proof(
            subject_private=private,
            subject_did=subject_did,
            verification_method_id=vm_id,
            credential_id=credential_id,
            challenge=challenge,
        )
    except Exception as e:
        return None, None, f"dev_proof_failed:{e}"

    return credential, proof, None


def logout(token: str) -> None:
    _tokens.pop(token, None)


def resolve_token(
    token: Optional[str],
) -> tuple[Optional[AuthZContext], Optional[str]]:
    if not token:
        return None, "Missing authorization token"
    entry = _tokens.get(token)
    if not entry:
        return None, "Invalid or expired token"
    if time.time() > entry["expires_at"]:
        _tokens.pop(token, None)
        return None, "Token expired"
    return entry["ctx"], None


def authorize_capability(
    ctx: AuthZContext, capability: str
) -> tuple[bool, Optional[str]]:
    required = CAPABILITY_REQUIRED_SCOPES.get(capability)
    if required is None:
        return False, f"Unknown capability: {capability}"
    if not ctx.has_scopes(required):
        missing = [s for s in required if s not in ctx.scopes]
        return False, f"Insufficient scope for {capability}; missing: {missing}"
    return True, None
