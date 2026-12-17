"""DApp API with server-side AuthZ. Capability Layer gets AuthZContext only.

Auth paths:
  POST /auth/challenge          — issue presentation challenge
  POST /auth/present            — verify VC + subject binding → session
  POST /auth/dev/build-presentation — engineering holder helper (fixture sign)
  POST /auth/login              — legacy mock password (non-production)
  POST /auth/logout
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from capability_layer import CapabilityLayer
from capability_layer.adapters import InMemoryDetectionReader
from dapp_api.runtime_profile import allow_dev_holder, public_auth_config
from dapp_api.authz import (
    authorize_capability,
    build_dev_presentation,
    issue_login_challenge,
    login as auth_login,
    login_with_presentation,
    logout as auth_logout,
    resolve_token,
)

SAMPLE = {
    "cell_id": "10.4806_-66.9036",
    "site_id": "caracas-site-7",
    "lat": 10.4806,
    "lon": -66.9036,
    "radar_score": 0.72,
    "thermal_score": 0.55,
    "acoustic_score": 0.4,
    "starlink_score": 0.63,
    "celltower_score": 0.0,
    "fused_probability": 0.81,
    "status": "unassigned",
}

_layer = CapabilityLayer(detections=InMemoryDetectionReader([SAMPLE]))

CAPABILITY_ROUTES = {
    "/capabilities/generate_detection_brief": "generate_detection_brief",
    "/capabilities/recommend_next_sensor": "recommend_next_sensor",
    "/capabilities/investigate_anomaly": "investigate_anomaly",
}


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, Authorization"
        )

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/auth/config":
            return self._json(200, public_auth_config())
        return self._json(404, {"error": "not found"})

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_json()
        if path == "/auth/challenge":
            return self._handle_challenge(body)
        if path == "/auth/present":
            return self._handle_present(body)
        if path == "/auth/dev/build-presentation":
            return self._handle_dev_build_presentation(body)
        if path == "/auth/login":
            return self._handle_login(body)
        if path == "/auth/logout":
            return self._handle_logout()
        cap = CAPABILITY_ROUTES.get(path)
        if cap:
            return self._handle_capability(cap, body)
        return self._json(404, {"error": "not found"})

    def _handle_challenge(self, body):
        try:
            ttl = int(body.get("ttl_seconds") or 300)
        except (TypeError, ValueError):
            ttl = 300
        ttl = max(30, min(ttl, 600))
        try:
            challenge = issue_login_challenge(ttl_seconds=ttl)
        except Exception as e:
            return self._json(500, {"error": f"challenge_failed:{type(e).__name__}"})
        return self._json(200, {"challenge": challenge})

    def _handle_present(self, body):
        credential = body.get("credential")
        proof = body.get("proof")
        challenge = body.get("challenge")
        token, ctx, err = login_with_presentation(
            credential=credential if isinstance(credential, dict) else {},
            proof=proof if isinstance(proof, dict) else {},
            challenge=challenge if isinstance(challenge, dict) else None,
        )
        if err:
            return self._json(401, {"error": err})
        return self._json(
            200,
            {
                "token": token,
                "authz": ctx.to_dict(),
                "auth_method": "credential_presentation",
            },
        )

    def _handle_dev_build_presentation(self, body):
        """Engineering fixture signer — not a production wallet."""
        if not allow_dev_holder():
            return self._json(403, {"error": "dev_holder_disabled"})
        role = body.get("role") or ""
        challenge = body.get("challenge")
        if not isinstance(challenge, dict):
            return self._json(400, {"error": "challenge_required"})
        credential, proof, err = build_dev_presentation(role, challenge)
        if err:
            return self._json(400, {"error": err})
        return self._json(
            200,
            {
                "credential": credential,
                "proof": proof,
                "engineering_only": True,
                "note": "Signed with dev subject PEM; not a wallet presentation.",
            },
        )

    def _handle_login(self, body):
        token, ctx, err = auth_login(
            body.get("email", ""), body.get("password", "")
        )
        if err:
            return self._json(401, {"error": err})
        return self._json(
            200,
            {
                "token": token,
                "authz": ctx.to_dict(),
                "auth_method": "password_legacy",
            },
        )

    def _handle_logout(self):
        token = self._bearer_token()
        if token:
            auth_logout(token)
        return self._json(200, {"ok": True})

    def _handle_capability(self, capability, body):
        ctx, err = resolve_token(self._bearer_token())
        if err:
            return self._json(401, {"error": err})
        allowed, reason = authorize_capability(ctx, capability)
        if not allowed:
            return self._json(
                403,
                {
                    "error": reason,
                    "capability": capability,
                    "role": ctx.role,
                    "scopes": ctx.scopes,
                },
            )
        cell_id = body.get("cell_id") or SAMPLE["cell_id"]
        params = {
            "cell_id": cell_id,
            "authz": {
                "subject_id": ctx.subject_id,
                "org_id": ctx.org_id,
                "role": ctx.role,
                "scopes": ctx.scopes,
                "assurance": ctx.assurance,
                "presentation_id": ctx.presentation_id,
            },
        }
        result = _layer.request_capability(capability, params)
        payload = result.to_dict()
        payload["authz_receipt"] = {
            "subject_id": ctx.subject_id,
            "role": ctx.role,
            "capability": capability,
            "decision": "allow",
            "assurance": ctx.assurance,
        }
        return self._json(200, payload)

    def _bearer_token(self):
        hdr = self.headers.get("Authorization") or ""
        if hdr.lower().startswith("bearer "):
            return hdr[7:].strip()
        return None

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    def _json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))


def main():
    host, port = "127.0.0.1", 8787
    from dapp_api.runtime_profile import get_profile_name, public_auth_config
    from dapp_api.authz import ensure_dev_subject_dids

    cfg = public_auth_config()
    # Engineering browser-local holder resolves subject DIDs during /auth/present.
    # Seed fixture subject DID documents when the dev holder path is enabled so
    # the WebCrypto client path does not depend on a prior /auth/dev/* call.
    if cfg.get("allow_dev_holder"):
        try:
            ensure_dev_subject_dids()
        except Exception as e:
            print("warn: ensure_dev_subject_dids failed: %s" % e)

    print("DApp API (presentation auth + AuthZ) http://%s:%s" % (host, port))
    print("runtime profile: %s  mock_password=%s  dev_holder=%s" % (
        cfg["profile"], cfg["allow_mock_password"], cfg["allow_dev_holder"]))
    HTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
