# Copyright 2026 Operation Signal Forge contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Integration tests for POST /auth/present composition path.

Covers login_with_presentation end-to-end (issuer verify, status, expiry,
subject binding + nonce consume, trust registry, scope mapping, session)
and production-profile / strict-status gates.

Does not implement wallet adapters or change production auth behavior.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from identity_runtime.credential_status import register_active, revoke
from identity_runtime.did_document import (
    create_did_document,
    make_verification_method,
)
from identity_runtime.did_key import generate_keypair, public_key_to_did_key
from identity_runtime.did_resolver import LocalDidResolver, set_resolver
from identity_runtime.envelope import sign_envelope
from identity_runtime.holder_keys import establish_identity
from identity_runtime.nonce_store import FileNonceStore, set_nonce_store
from identity_runtime.presentation import create_possession_proof

from dapp_api.authz import (
    AUDIENCE_DAPP,
    build_dev_presentation,
    issue_login_challenge,
    login as mock_login,
    login_with_presentation,
)
from dapp_api.runtime_profile import (
    allow_dev_holder,
    allow_mock_password,
    get_profile_name,
    public_auth_config,
)


class AuthPresentIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)

        self.did_store = base / "did_store"
        self.did_store.mkdir()
        self.resolver = LocalDidResolver(self.did_store)

        import identity_runtime.trust_registry as tr
        import identity_runtime.credential_status as cs
        import identity_runtime.did_resolver as dr
        import identity_runtime.presentation_audit as pa

        self._tr = tr
        self._cs = cs
        self._dr = dr
        self._pa = pa

        self._saved = {
            "tr_default": tr.DEFAULT_PATH,
            "tr_audit": tr.AUDIT_PATH,
            "tr_admins": tr.ADMINS_PATH,
            "cs_default": cs.DEFAULT_PATH,
            "resolver": dr.get_resolver(),
            "pa_path": getattr(pa, "DEFAULT_PATH", None),
        }

        tr.DEFAULT_PATH = base / "trust_registry.json"
        tr.AUDIT_PATH = base / "trust_registry_audit.jsonl"
        tr.ADMINS_PATH = base / "trust_governance_admins.json"
        tr.DEFAULT_PATH.write_text("[]", encoding="utf-8")
        tr.ADMINS_PATH.write_text(
            '{"admins":[{"id":"gov-admin"}]}', encoding="utf-8"
        )

        cs.DEFAULT_PATH = base / "credential_status.json"
        cs.DEFAULT_PATH.write_text('{"credentials":{}}', encoding="utf-8")

        if self._saved["pa_path"] is not None:
            pa.DEFAULT_PATH = base / "presentation_audit.jsonl"

        set_resolver(self.resolver)
        set_nonce_store(FileNonceStore(base / "nonce_store.json"))

        # Isolate env flags that affect profile/status behavior.
        self._env_keys = (
            "SF_RUNTIME_PROFILE",
            "SF_ALLOW_MOCK_PASSWORD",
            "SF_ALLOW_DEV_HOLDER",
            "SF_STRICT_CREDENTIAL_STATUS",
        )
        self._env_saved = {k: os.environ.get(k) for k in self._env_keys}
        for k in self._env_keys:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        self._tr.DEFAULT_PATH = self._saved["tr_default"]
        self._tr.AUDIT_PATH = self._saved["tr_audit"]
        self._tr.ADMINS_PATH = self._saved["tr_admins"]
        self._cs.DEFAULT_PATH = self._saved["cs_default"]
        set_resolver(self._saved["resolver"])
        if self._saved["pa_path"] is not None:
            self._pa.DEFAULT_PATH = self._saved["pa_path"]
        # Restore a file store so other tests are not left on a deleted path.
        set_nonce_store(FileNonceStore())
        for k, v in self._env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _approve_issuer(self, issuer_did: str, types: list[str]) -> None:
        from identity_runtime.trust_registry import approve_issuer, propose_issuer

        propose_issuer(
            issuer_did=issuer_did,
            display_name="Test Issuer",
            requested_credential_types=types,
            actor="gov-admin",
        )
        approve_issuer(
            issuer_did=issuer_did,
            actor="gov-admin",
            allowed_credential_types=types,
        )

    def _issue_signed_credential(
        self,
        *,
        subject_did: str,
        issuer_priv: Any,
        issuer_did: str,
        credential_type: str = "HumanitarianAnalyst",
        name: str = "Test Analyst",
        expires: Optional[datetime] = None,
        credential_id: Optional[str] = None,
        register: bool = True,
    ) -> dict[str, Any]:
        cid = credential_id or f"urn:uuid:test-{os.urandom(8).hex()}"
        if expires is None:
            expires = datetime.now(timezone.utc) + timedelta(days=30)
        exp_s = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "id": cid,
            "type": "SignalForgeCredential",
            "issuanceDate": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "expirationDate": exp_s,
            "credentialSubject": {
                "id": subject_did,
                "credentialType": credential_type,
                "name": name,
                "org": issuer_did,
                "credentialId": cid,
            },
        }
        env = sign_envelope(payload, issuer_priv, issuer_did)
        if register:
            register_active(
                cid,
                issuer_did=issuer_did,
                subject_id=subject_did,
                credential_type=credential_type,
            )
        return env

    def _make_valid_presentation(
        self,
        *,
        credential_type: str = "HumanitarianAnalyst",
        expires: Optional[datetime] = None,
        register: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
        """Return (credential, proof, challenge, subject_did)."""
        doc, sub_priv, mid = establish_identity(resolver=self.resolver)
        issuer_priv, issuer_did = generate_keypair()
        self._approve_issuer(
            issuer_did,
            [
                "HumanitarianAnalyst",
                "IncidentCommander",
                "ResearchPartner",
                "SensorOperator",
            ],
        )
        cred = self._issue_signed_credential(
            subject_did=doc["id"],
            issuer_priv=issuer_priv,
            issuer_did=issuer_did,
            credential_type=credential_type,
            expires=expires,
            register=register,
        )
        ch = issue_login_challenge(ttl_seconds=120)
        proof = create_possession_proof(
            subject_private=sub_priv,
            subject_did=doc["id"],
            verification_method_id=mid,
            credential_id=cred["id"],
            challenge=ch,
        )
        return cred, proof, ch, doc["id"]

    # ------------------------------------------------------------------
    # Success path
    # ------------------------------------------------------------------

    def test_present_success_issues_session(self) -> None:
        cred, proof, ch, subject_did = self._make_valid_presentation()
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(err, err)
        self.assertIsNotNone(token)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.subject_id, subject_did)
        self.assertEqual(ctx.role, "HumanitarianAnalyst")
        self.assertEqual(ctx.assurance, "credential_presentation")
        self.assertIn("detections:read", ctx.scopes)
        self.assertIn("capabilities:invoke", ctx.scopes)
        self.assertTrue(ctx.presentation_id)
        self.assertEqual(
            ctx.metadata.get("auth_method"), "credential_presentation"
        )

    def test_http_handler_present_success(self) -> None:
        """Exercise Handler._handle_present without binding a real socket."""
        from dapp_api.app import Handler

        cred, proof, ch, _subject = self._make_valid_presentation(
            credential_type="IncidentCommander"
        )
        body = {"credential": cred, "proof": proof, "challenge": ch}

        captured: dict[str, Any] = {}

        class _H(Handler):
            def __init__(self) -> None:  # type: ignore[no-untyped-def]
                # Bypass BaseHTTPRequestHandler network setup.
                pass

            def _json(self, code, obj):  # type: ignore[no-untyped-def]
                captured["code"] = code
                captured["body"] = obj

        h = _H()
        h._handle_present(body)
        self.assertEqual(captured.get("code"), 200)
        body_out = captured.get("body") or {}
        self.assertIn("token", body_out)
        self.assertEqual(body_out.get("auth_method"), "credential_presentation")
        self.assertEqual(
            (body_out.get("authz") or {}).get("role"), "IncidentCommander"
        )

    # ------------------------------------------------------------------
    # Critical negatives
    # ------------------------------------------------------------------

    def test_replay_rejected(self) -> None:
        cred, proof, ch, _ = self._make_valid_presentation()
        token1, ctx1, err1 = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(err1, err1)
        self.assertIsNotNone(token1)
        token2, ctx2, err2 = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(token2)
        self.assertIsNone(ctx2)
        self.assertIsNotNone(err2)
        assert err2 is not None
        self.assertIn("replay_detected", err2)

    def test_tampered_proof_signature_rejected(self) -> None:
        cred, proof, ch, _ = self._make_valid_presentation()
        bad_proof = copy.deepcopy(proof)
        sig = bad_proof.get("signature") or ""
        # Force a cryptographically distinct payload (single-char base64url
        # flips can be insufficient when padding/alphabet edge cases align).
        if len(sig) >= 8:
            bad_proof["signature"] = ("A" * 8) + sig[8:]
        else:
            bad_proof["signature"] = "AAAAAAAAAAA"
        self.assertNotEqual(bad_proof.get("signature"), sig)
        token, ctx, err = login_with_presentation(
            credential=cred, proof=bad_proof, challenge=ch
        )
        self.assertIsNone(token)
        self.assertIsNone(ctx)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("subject_binding_failed", err)
        self.assertIn("invalid_subject_binding_signature", err)

    def test_expired_credential_rejected(self) -> None:
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        cred, proof, ch, _ = self._make_valid_presentation(expires=past)
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(token)
        self.assertIsNone(ctx)
        self.assertEqual(err, "credential_expired")

    def test_revoked_credential_rejected(self) -> None:
        cred, proof, ch, _ = self._make_valid_presentation()
        ok, reason = revoke(cred["id"], reason="test_revoke")
        self.assertTrue(ok, reason)
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(token)
        self.assertIsNone(ctx)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("credential_status_failed", err)
        self.assertIn("credential_revoked", err)

    def test_trust_registry_type_mismatch_rejected(self) -> None:
        doc, sub_priv, mid = establish_identity(resolver=self.resolver)
        issuer_priv, issuer_did = generate_keypair()
        # Issuer only approved for ResearchPartner — present HumanitarianAnalyst.
        self._approve_issuer(issuer_did, ["ResearchPartner"])
        cred = self._issue_signed_credential(
            subject_did=doc["id"],
            issuer_priv=issuer_priv,
            issuer_did=issuer_did,
            credential_type="HumanitarianAnalyst",
        )
        ch = issue_login_challenge(ttl_seconds=120)
        proof = create_possession_proof(
            subject_private=sub_priv,
            subject_did=doc["id"],
            verification_method_id=mid,
            credential_id=cred["id"],
            challenge=ch,
        )
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(token)
        self.assertIsNone(ctx)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("trust_registry_failed", err)
        self.assertIn("issuer_type_not_allowed", err)

    def test_unknown_credential_strict_status_rejected(self) -> None:
        os.environ["SF_STRICT_CREDENTIAL_STATUS"] = "1"
        cred, proof, ch, _ = self._make_valid_presentation(register=False)
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(token)
        self.assertIsNone(ctx)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("credential_status_failed", err)
        self.assertIn("credential_status_unknown", err)

    def test_unknown_credential_permissive_default_allows(self) -> None:
        # Default: unknown IDs are allowed (unknown_not_listed).
        os.environ.pop("SF_STRICT_CREDENTIAL_STATUS", None)
        cred, proof, ch, subject_did = self._make_valid_presentation(
            register=False
        )
        token, ctx, err = login_with_presentation(
            credential=cred, proof=proof, challenge=ch
        )
        self.assertIsNone(err, err)
        self.assertIsNotNone(token)
        assert ctx is not None
        self.assertEqual(ctx.subject_id, subject_did)

    # ------------------------------------------------------------------
    # Production profile restrictions
    # ------------------------------------------------------------------

    def test_production_profile_disables_mock_and_dev_holder(self) -> None:
        os.environ["SF_RUNTIME_PROFILE"] = "production"
        self.assertEqual(get_profile_name(), "production")
        self.assertFalse(allow_mock_password())
        self.assertFalse(allow_dev_holder())
        cfg = public_auth_config()
        self.assertEqual(cfg["profile"], "production")
        self.assertFalse(cfg["allow_mock_password"])
        self.assertFalse(cfg["allow_dev_holder"])
        self.assertTrue(cfg["presentation_required"])

        token, ctx, err = mock_login("analyst@example.org", "analyst")
        self.assertIsNone(token)
        self.assertEqual(err, "mock_password_disabled")

        ch = issue_login_challenge(ttl_seconds=60)
        _c, _p, derr = build_dev_presentation("analyst", ch)
        self.assertEqual(derr, "dev_holder_disabled")

    def test_engineering_profile_allows_mock_by_default(self) -> None:
        os.environ.pop("SF_RUNTIME_PROFILE", None)
        self.assertEqual(get_profile_name(), "engineering")
        self.assertTrue(allow_mock_password())
        self.assertTrue(allow_dev_holder())


if __name__ == "__main__":
    unittest.main()
