/**
 * Client session helper — authentication is performed by dapp_api.
 *
 * Primary path: credential presentation (challenge → present).
 * Legacy path: email/password (mock_password assurance).
 * No local privilege grant. Matrix remains sole operational authorizer.
 */

const SESSION_KEY = "sf_dapp_session";
const API_BASE = localStorage.getItem("sf_dapp_api") || "http://127.0.0.1:8787";

function storeSessionFromAuthz(data) {
  const authz = data.authz || {};
  const session = {
    email: authz.email || "",
    name: authz.name || "",
    role: authz.role || "",
    scopes: authz.scopes || [],
    did: authz.subject_id || "",
    org: authz.org_id || "",
    token: data.token,
    authz,
    assurance: authz.assurance || data.auth_method || "",
    authMethod: data.auth_method || authz.assurance || "",
    credentialId: (authz.metadata && authz.metadata.credential_id) || "",
    presentationId: authz.presentation_id || "",
    source: "server",
    loggedInAt: new Date().toISOString(),
  };
  localStorage.setItem(SESSION_KEY, JSON.stringify(session));
  return session;
}

/**
 * Legacy password login. assurance = mock_password.
 */
export async function login(email, password) {
  let res;
  try {
    res = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
  } catch {
    return {
      ok: false,
      error: "Auth API unreachable. Start: python dapp_api/app.py",
    };
  }

  let data = {};
  try {
    data = await res.json();
  } catch {
    return { ok: false, error: "Invalid response from auth API" };
  }

  if (!res.ok || !data.token) {
    return { ok: false, error: data.error || "Login failed" };
  }

  const session = storeSessionFromAuthz(data);
  return { ok: true, session };
}

/**
 * Request a presentation challenge from the API.
 */
export async function fetchAuthConfig() {
  try {
    const res = await fetch(`${API_BASE}/auth/config`, { method: "GET" });
    if (!res.ok) {
      return {
        ok: false,
        config: {
          profile: "unknown",
          allow_mock_password: true,
          allow_dev_holder: true,
        },
      };
    }
    const config = await res.json();
    return { ok: true, config };
  } catch {
    return {
      ok: false,
      config: {
        profile: "unknown",
        allow_mock_password: true,
        allow_dev_holder: true,
      },
      error: "Auth API unreachable for /auth/config",
    };
  }
}

export async function requestChallenge() {
  let res;
  try {
    res = await fetch(`${API_BASE}/auth/challenge`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ttl_seconds: 300 }),
    });
  } catch {
    return {
      ok: false,
      error: "Auth API unreachable. Start: python dapp_api/app.py",
    };
  }
  let data = {};
  try {
    data = await res.json();
  } catch {
    return { ok: false, error: "Invalid challenge response" };
  }
  if (!res.ok || !data.challenge) {
    return { ok: false, error: data.error || "Challenge failed" };
  }
  return { ok: true, challenge: data.challenge };
}

/**
 * Present a verified credential + subject-binding proof.
 */
export async function loginWithPresentation(credential, proof, challenge) {
  let res;
  try {
    res = await fetch(`${API_BASE}/auth/present`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ credential, proof, challenge }),
    });
  } catch {
    return {
      ok: false,
      error: "Auth API unreachable. Start: python dapp_api/app.py",
    };
  }
  let data = {};
  try {
    data = await res.json();
  } catch {
    return { ok: false, error: "Invalid presentation response" };
  }
  if (!res.ok || !data.token) {
    return { ok: false, error: data.error || "Presentation rejected" };
  }
  const session = storeSessionFromAuthz(data);
  return { ok: true, session };
}

/**
 * Engineering helper: server signs a fixture presentation for a demo role.
 * Not a wallet. Labels response as engineering_only.
 */
export async function buildDevPresentation(role, challenge) {
  let res;
  try {
    res = await fetch(`${API_BASE}/auth/dev/build-presentation`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role, challenge }),
    });
  } catch {
    return {
      ok: false,
      error: "Auth API unreachable. Start: python dapp_api/app.py",
    };
  }
  let data = {};
  try {
    data = await res.json();
  } catch {
    return { ok: false, error: "Invalid dev presentation response" };
  }
  if (!res.ok || !data.credential || !data.proof) {
    return { ok: false, error: data.error || "Dev presentation failed" };
  }
  return {
    ok: true,
    credential: data.credential,
    proof: data.proof,
    engineeringOnly: !!data.engineering_only,
  };
}

/**
 * Browser holder path: load fixture + WebCrypto sign + /auth/present.
 */
export async function loginWithLocalHolder(role) {
  const ch = await requestChallenge();
  if (!ch.ok) return ch;
  let built;
  try {
    const mod = await import("./holder.js");
    built = await mod.buildLocalPresentation(role, ch.challenge);
  } catch (e) {
    return {
      ok: false,
      error: e && e.message ? e.message : String(e),
    };
  }
  return loginWithPresentation(built.credential, built.proof, ch.challenge);
}

/**
 * Fallback: server fixture sign + present.
 */
export async function loginWithDevRole(role) {
  const ch = await requestChallenge();
  if (!ch.ok) return ch;
  const built = await buildDevPresentation(role, ch.challenge);
  if (!built.ok) return built;
  return loginWithPresentation(built.credential, built.proof, ch.challenge);
}

/**
 * Clear the browser session immediately, then best-effort notify the API.
 * Session storage is removed synchronously so route() never races a still-logged-in state.
 */
export async function logout() {
  const s = getSession();
  const token = s?.token || null;
  // Synchronous clear first — UI must leave authenticated state immediately.
  localStorage.removeItem(SESSION_KEY);
  if (!token) return;
  try {
    await fetch(`${API_BASE}/auth/logout`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    });
  } catch {
    /* ignore network errors on logout */
  }
}

export function getSession() {
  try {
    const raw = localStorage.getItem(SESSION_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function isLoggedIn() {
  return !!getSession()?.token;
}

/** Required by api.js */
export function getAccessToken() {
  return getSession()?.token || null;
}

export function authHeaders() {
  const s = getSession();
  if (!s?.token) return {};
  return { Authorization: `Bearer ${s.token}` };
}
