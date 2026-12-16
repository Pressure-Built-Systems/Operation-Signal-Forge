# DApp presentation auth — engineering runbook

**Branch tip (reference):** `2ca0fc5` — *test+fix(dapp): present integration suite and browser holder smoke path*  
**Scope:** Fixture browser-local WebCrypto holder → `POST /auth/challenge` → `POST /auth/present` → session → logout.  
**Not in scope:** Production wallet, OpenID4VP, or mock-password as the primary path.

---

## Prerequisites

- Python 3 with project deps (`cryptography`, etc.)
- Repo root: `signal-forge/`
- Browser with WebCrypto **Ed25519** support (Chromium/Firefox current builds)
- Use **http://127.0.0.1:8080** (or localhost) so SubtleCrypto is available

---

## Start

### Option A — Windows launcher

```powershell
cd ~/signal-forge   # or your clone path
.\start-dapp.bat
```

### Option B — two terminals

**Terminal 1 — API (port 8787)**

```powershell
cd ~/signal-forge
python dapp_api/app.py
```

Expect:

```text
DApp API (presentation auth + AuthZ) http://127.0.0.1:8787
runtime profile: engineering  mock_password=True  dev_holder=True
```

**Terminal 2 — static frontend (port 8080)**

```powershell
cd ~/signal-forge/dapp
python -m http.server 8080
```

Open: **http://127.0.0.1:8080/**  
Hard-refresh after JS/CSS changes: **Ctrl+F5**

---

## Sign in (local holder)

1. You should land on **Sign in** when there is no session.
2. Confirm UI shows roughly:
   - Runtime profile: `engineering`
   - mock password: `true`
   - dev holder: `true`
3. Role fixture: **HumanitarianAnalyst (analyst)** (or commander / research).
4. Click **Present credential (local holder)**.
5. Expect: dashboard, top bar with name / role / scopes.

**What the browser did**

1. `POST http://127.0.0.1:8787/auth/challenge`
2. Load `fixtures/{role}/credential.json` + `holder.pem`
3. WebCrypto Ed25519 sign of canonical binding payload
4. `POST http://127.0.0.1:8787/auth/present` with `{ credential, proof, challenge }`
5. Store session in `localStorage` key `sf_dapp_session`

**Fallback (engineering only):** **Fallback: server fixture sign (dev)** — same roles; server signs instead of WebCrypto.

---

## Log out

1. Click **Log out** in the top bar.
2. Expect: **Sign in** again; top bar hidden.
3. Session key `sf_dapp_session` must be gone (DevTools → Application → Local Storage).

---

## Optional checks

| Check | How | Expected |
|-------|-----|----------|
| Other roles | Present as commander, then research | Matching role/scopes on dashboard |
| Replay | Capture one present body and POST it twice to `/auth/present` | Second → `401` / `replay_detected` |
| Server tests | `python -m pytest identity_runtime/tests/test_auth_present_integration.py -v` | 11 passed |
| Clear stuck session | Console: `localStorage.removeItem('sf_dapp_session'); location.reload();` | Sign in |

---

## Common failures

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| No Sign in on first load | Leftover `sf_dapp_session` | Log out, or remove key + reload |
| Log out appears to do nothing | Stale JS cache | Ctrl+F5; ensure latest `app.js` / `mock-auth.js` |
| WebCrypto / Ed25519 import error | Not localhost/HTTPS, or old browser | Use `127.0.0.1`; update browser |
| Auth API unreachable | API not running | Start `python dapp_api/app.py` |
| `subject_did_unresolved` / DID errors | Empty DID store, API not restarted | Restart API (startup seeds fixture DIDs when `allow_dev_holder`) |
| `dev_holder_disabled` | Production profile | Unset `SF_RUNTIME_PROFILE` or set `engineering` |
| CORS / wrong host | API base overridden | Check `localStorage.sf_dapp_api`; default is `http://127.0.0.1:8787` |
| Presentation rejected (status/trust) | Revoked/unknown strict status, registry | Engineering default allows unknown status IDs; check API error string |

---

## Production profile note

With `SF_RUNTIME_PROFILE=production`:

- Mock password and fixture/dev holder UI paths are **off**
- Primary path remains challenge → present, but **no production wallet is wired** in this build
- Use engineering profile for local holder demos

---

## Related paths

| Path | Role |
|------|------|
| `dapp/js/holder.js` | Browser WebCrypto possession proof |
| `dapp/js/mock-auth.js` | Challenge / present / session / logout |
| `dapp/js/pages/login.js` | Sign in UI |
| `dapp/js/app.js` | Routing, logout, auth gate |
| `dapp_api/app.py` | HTTP API + startup DID seed |
| `dapp_api/authz.py` | `login_with_presentation` |
| `identity_runtime/tests/test_auth_present_integration.py` | Server composition tests |
