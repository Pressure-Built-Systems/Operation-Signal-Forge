# Real-holder gap analysis vs live `POST /auth/present` contract

| Field | Value |
|-------|--------|
| **Date** | 2026-12-16 |
| **Baseline commit** | `689a0e9219031647d4aca4c91adfaea4758c4e5e` (runbook); present suite/smoke at `2ca0fc5` |
| **Server contract** | `dapp_api.authz.login_with_presentation` + `identity_runtime.presentation.verify_subject_binding` |
| **Engineering holder** | `dapp/js/holder.js` (fixture PEM + WebCrypto) |
| **Spec inputs** | Format-Neutral Wallet/Holder Integration Eng Spec Rev 0.4; AAR-002 Rev 0.1 |
| **Purpose** | State what a **non-fixture** holder must supply *today*, and the smallest gaps to a real holder — **without** selecting OpenID4VP / new credential formats |

---

## 1. Live wire contract (Observed)

### 1.1 Challenge

`POST /auth/challenge` body (optional):

```json
{ "ttl_seconds": 300 }
```

Response:

```json
{
  "challenge": {
    "nonce": "<url-safe random>",
    "audience": "osf:dapp:auth",
    "issuedAt": "<ISO8601 Z>",
    "expiresAt": "<ISO8601 Z>"
  }
}
```

### 1.2 Present

`POST /auth/present` body:

```json
{
  "credential": { /* signed interim envelope VC */ },
  "proof": { /* Ed25519SubjectBinding2026 */ },
  "challenge": { /* same object returned by /auth/challenge */ }
}
```

Success:

```json
{
  "token": "<opaque>",
  "authz": { /* AuthZContext */ },
  "auth_method": "credential_presentation"
}
```

Failure: HTTP 401 + `{ "error": "<machine-readable reason>" }`.

### 1.3 Credential object (interim)

Must satisfy `verify_envelope` + status + expiry checks:

| Field | Requirement |
|-------|-------------|
| `id` | Present; used as `credentialId` in binding payload |
| `issuer` | `did:key:…` (public key recoverable from DID) |
| `proof.signature` | Ed25519 over canonical JSON of envelope **excluding** `proof` (`sort_keys`, compact separators) |
| `proof.type` | Interim `SfEd25519Envelope2026-interim` (server does not hard-require the string if sig verifies) |
| `expirationDate` | Required, timezone-aware ISO; not expired |
| `credentialSubject.id` (or `.did`) | Subject DID |
| `credentialSubject.credentialType` | Used for Trust Registry + scope mapping |

### 1.4 Proof object (subject binding)

Must match `create_possession_proof` / `verify_subject_binding`:

| Field | Requirement |
|-------|-------------|
| `type` | `Ed25519SubjectBinding2026` (informational; verify uses sig + fields) |
| `verificationMethod` | Authentication-capable VM on resolved subject DID doc (fixture pattern: `{subjectDid}#key-1`) |
| `nonce` | Equals challenge.nonce |
| `audience` | Equals challenge.audience (`osf:dapp:auth`) |
| `created` | ISO timestamp (not part of signed payload) |
| `signature` | base64url (no pad) Ed25519 over **canonical binding bytes** |

**Canonical binding payload** (exact byte identity required):

```json
{"audience":"<aud>","credentialId":"<id>","nonce":"<nonce>","subject":"<subjectDid>"}
```

Python equivalent: `json.dumps(..., sort_keys=True, separators=(",", ":"))`.

### 1.5 Server verification order (fail-closed)

1. Issuer envelope signature  
2. Credential status (unknown allowed unless `SF_STRICT_CREDENTIAL_STATUS`)  
3. `expirationDate`  
4. Subject binding (resolve DID → auth VM → verify sig)  
5. **Then** atomic nonce consume  
6. Trust Registry: issuer active + type allowed  
7. Scopes from `scopes_for_credential_type` only  
8. Session + `assurance=credential_presentation`  

Presentation proves **identity context only**. Matrix remains sole operational authorizer.

---

## 2. What the engineering browser holder does today

| Step | Implementation |
|------|----------------|
| Credential source | Static `dapp/fixtures/{role}/credential.json` |
| Key source | Static `dapp/fixtures/{role}/holder.pem` (PKCS8) |
| Sign | WebCrypto SubtleCrypto Ed25519 |
| DID docs | Pre-seeded / `ensure_dev_subject_dids()` on API startup |
| Issuer | Shared dev issuer already active on Trust Registry |
| Status | Fixture IDs often **unlisted** → allowed under default permissive status |

This is a **real cryptographic present** against the production verify path, but **not** a real wallet: keys and VCs are repo fixtures.

---

## 3. What a non-fixture holder must supply *today*

A holder (extension, native app, or future wallet adapter **emitting this interim shape**) must:

1. **Obtain** a server challenge for audience `osf:dapp:auth` (or pass a challenge object whose nonce exists in the server NonceStore for that audience).  
2. **Possess** an interim signed credential whose:
   - issuer signature verifies as `did:key`  
   - subject DID is controlled by the holder  
   - `credentialType` is allowed for that issuer on the Trust Registry  
   - status is active (or unknown if not strict)  
   - `expirationDate` is in the future  
3. **Resolve locally** (holder side) which verification method id the server will accept — today that means the subject DID document in the server’s resolver lists that VM under `authentication` and status `active`.  
4. **Sign** the exact canonical binding payload with the subject’s Ed25519 key.  
5. **POST** `{ credential, proof, challenge }` and treat any non-2xx as failure; on failure after possible PoP success, **request a new challenge** (nonce not restored).  
6. **Store** only the server-issued token/session; never trust client-asserted scopes.

No OpenID4VP request object, no `vp_token`, no SD-JWT, no mdoc — those are **not** accepted by the current handler.

---

## 4. Gap matrix (fixture holder → real holder)

| Area | Today (engineering) | Real holder need | Gap class |
|------|---------------------|------------------|-----------|
| Credential acquisition | Repo fixture JSON | Issuer-issued VC to holder storage | **Product / ops** — out of band or issuer UX |
| Key custody | PEM in static files | Non-exportable holder key (platform / wallet) | **Holder implementation** |
| DID document publication | Local `did_store` files | Server must resolve subject DID + auth VM | **Infrastructure** — resolver population or `did:key`-only derive path |
| Proof format | `Ed25519SubjectBinding2026` + canonical JSON | Same, **or** server adapter from wallet-native PoP | **Contract** — keep interim **or** Owner-approved adapter |
| Challenge transport | DApp `fetch` to `/auth/challenge` | Same, or deep-link/custom scheme carrying challenge | **UX / integration** |
| Status evidence | File status DB; unknown often allowed | Production policy for registration + optional strict mode | **Policy / ops** |
| Trust Registry | Dev issuer pre-approved | Real issuers proposed/approved for types | **Governance** |
| Scope authority | Server mapper only | Unchanged — holder must not send scopes | **None** (already correct) |
| Session durability | In-memory API tokens | Shared/durable session store if multi-instance | **Deployment** (not holder-specific) |
| Browser UX | Fixture role dropdown | Credential picker / wallet invoke | **UI** |
| Standards protocols | None | OpenID4VP / DC API / etc. | **Explicitly deferred** — not required for interim real holder |

---

## 5. Smallest useful real-holder milestones (recommended order)

### M1 — “Bring your own interim VC” (no protocol change)

**Goal:** Same `{credential, proof, challenge}` contract; credential and key are **not** from `dapp/fixtures/`.

Acceptance ideas:

- Holder software (even a minimal CLI or page) loads operator-provided VC JSON + key material from a secure local path or OS keystore.  
- Still signs `Ed25519SubjectBinding2026` over the canonical payload.  
- Subject DID document available to server resolver (seed script or registration API — Owner policy).  
- Issuer on Trust Registry for that `credentialType`.  
- Credential id registered active if strict status is on.  
- Existing `test_auth_present_integration.py` remains green; add one test that uses non-fixture paths via temp files.

**Does not require:** OpenID4VP, format change, Matrix changes.

### M2 — Remove PEM-from-static-web exposure

**Goal:** Engineering demo no longer serves `holder.pem` as a static file.

- Fixture path gated harder, or replaced by M1 local-only key access.  
- Production profile already hides fixture UI; keep that invariant.

### M3 — Protocol adapter (Owner-gated)

**Goal:** Accept a wallet-native presentation and **map** to the existing verify pipeline (or a thin adapter into `login_with_presentation` inputs).

- Only after Owner selects profile (e.g. format-neutral adapter boundaries in Eng Spec Rev 0.4).  
- Must preserve: server challenge/nonce, fail-closed verify order, server-side scopes, Matrix authority.

---

## 6. Non-gaps (do not “fix”)

- Replacing Matrix with presentation success  
- Accepting scopes from the holder  
- Skipping Trust Registry because the wallet is “trusted”  
- Restoring consumed nonces on later pipeline failure  
- Treating this analysis as authorization to implement OpenID4VP  

---

## 7. Suggested immediate decision points for Project Owner

1. **Is M1 in scope next?** (interim VC + real key custody, same wire format)  
2. **Subject DID resolution policy:** continue file-backed `did_store`, or allow pure `did:key` auth VM derivation without stored docs for the interim path?  
3. **Strict credential status in engineering/prod:** when to require pre-registration of credential ids?  
4. **Defer standards wallet protocols** until M1 is proven in a non-fixture environment?

---

## 8. Summary

The live server already implements a complete, fail-closed presentation pipeline. The browser fixture holder proves the **wire and crypto contract** end-to-end.  

The real-holder gap is **not** “missing `/auth/present` logic.” It is:

1. **Credential and key provenance** outside repo fixtures  
2. **Subject DID resolvability** on the server for non-fixture subjects  
3. **Issuer/status/registry operations** for non-dev issuers  
4. **UI/protocol** to invoke a holder that is not a role dropdown  

Smallest advance: **M1 — bring-your-own interim VC/key** against the unchanged present contract; keep OpenID4VP and format replacement Owner-gated and later.
