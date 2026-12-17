/**
 * Browser-side holder agent.
 *
 * Builds an Ed25519 subject-binding proof matching identity_runtime.presentation
 * create_possession_proof / _canonical_binding_payload.
 *
 * Paths:
 *  - Fixture roles under dapp/fixtures/ (engineering only; DEV PEMs).
 *  - Operator-selected local VC JSON + PKCS8 PEM (M1 BYO interim VC).
 *    Private key is read in-memory only; never uploaded or persisted by this module.
 *
 * Not a production wallet adapter (no OpenID4VP / external wallet protocol).
 */

function pemToArrayBuffer(pem) {
  const b64 = pem
    .replace(/-----BEGIN [^-]+-----/g, "")
    .replace(/-----END [^-]+-----/g, "")
    .replace(/\s+/g, "");
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes.buffer;
}

function b64uEncode(bytes) {
  let s = "";
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  for (let i = 0; i < arr.length; i++) s += String.fromCharCode(arr[i]);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

/** Must match Python json.dumps(..., sort_keys=True, separators=(",", ":")) */
export function canonicalBindingPayload({
  subjectDid,
  credentialId,
  nonce,
  audience,
}) {
  const body = {
    audience: audience,
    credentialId: credentialId,
    nonce: nonce,
    subject: subjectDid,
  };
  // Match Python: sort_keys=True, separators=(",", ":")
  const ordered = {};
  for (const k of Object.keys(body).sort()) ordered[k] = body[k];
  const json = JSON.stringify(ordered);
  return new TextEncoder().encode(json);
}

async function signEd25519Pem(pemText, messageBytes) {
  if (!globalThis.crypto?.subtle) {
    throw new Error("WebCrypto SubtleCrypto unavailable (use HTTPS or localhost)");
  }
  const pkcs8 = pemToArrayBuffer(pemText);
  let key;
  try {
    key = await crypto.subtle.importKey(
      "pkcs8",
      pkcs8,
      { name: "Ed25519" },
      false,
      ["sign"]
    );
  } catch (e) {
    throw new Error(
      "Ed25519 key import failed — browser must support WebCrypto Ed25519: " +
        (e && e.message ? e.message : e)
    );
  }
  const sig = await crypto.subtle.sign("Ed25519", key, messageBytes);
  return new Uint8Array(sig);
}

/**
 * Create possession proof for a credential + server challenge.
 */
export async function createPossessionProof({
  credential,
  challenge,
  holderPem,
}) {
  const subject =
    (credential.credentialSubject &&
      (credential.credentialSubject.id || credential.credentialSubject.did)) ||
    "";
  const credentialId = credential.id || "";
  if (!subject || !credentialId) {
    throw new Error("credential missing subject id or credential id");
  }
  if (!challenge?.nonce || !challenge?.audience) {
    throw new Error("challenge incomplete");
  }

  const msg = canonicalBindingPayload({
    subjectDid: subject,
    credentialId,
    nonce: challenge.nonce,
    audience: challenge.audience,
  });
  const sig = await signEd25519Pem(holderPem, msg);
  return {
    type: "Ed25519SubjectBinding2026",
    verificationMethod: `${subject}#key-1`,
    nonce: challenge.nonce,
    audience: challenge.audience,
    created: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    signature: b64uEncode(sig),
  };
}

/**
 * Load engineering fixture VC + holder PEM for a role.
 * Paths are relative to the dapp static root.
 */
export async function loadFixtureHolder(role) {
  const key = String(role || "").trim().toLowerCase();
  if (!["analyst", "commander", "research"].includes(key)) {
    throw new Error(`unknown fixture role: ${role}`);
  }
  const base = `fixtures/${key}`;
  const [credRes, pemRes] = await Promise.all([
    fetch(`${base}/credential.json`),
    fetch(`${base}/holder.pem`),
  ]);
  if (!credRes.ok) throw new Error(`fixture credential missing: ${base}`);
  if (!pemRes.ok) throw new Error(`fixture holder key missing: ${base}`);
  const credential = await credRes.json();
  const holderPem = await pemRes.text();
  return { credential, holderPem, engineeringOnly: true };
}

/**
 * Full local holder flow: fixture + challenge → { credential, proof }.
 */
export async function buildLocalPresentation(role, challenge) {
  const { credential, holderPem, engineeringOnly } = await loadFixtureHolder(role);
  const proof = await createPossessionProof({
    credential,
    challenge,
    holderPem,
  });
  return { credential, proof, engineeringOnly };
}

/**
 * Parse interim credential JSON text (operator-supplied file contents).
 */
export function parseCredentialJson(text) {
  let credential;
  try {
    credential = JSON.parse(String(text || ""));
  } catch (e) {
    throw new Error(
      "credential_json_invalid: " + (e && e.message ? e.message : e)
    );
  }
  if (!credential || typeof credential !== "object" || Array.isArray(credential)) {
    throw new Error("credential_not_object");
  }
  if (!credential.id) {
    throw new Error("credential_missing_id");
  }
  const subject =
    (credential.credentialSubject &&
      (credential.credentialSubject.id || credential.credentialSubject.did)) ||
    "";
  if (!subject) {
    throw new Error("credential_missing_subject");
  }
  return credential;
}

/**
 * Normalize operator-supplied PKCS8 PEM text.
 * Does not persist or transmit the key.
 */
export function normalizeHolderPem(pemText) {
  const pem = String(pemText || "").trim();
  if (!pem.includes("BEGIN") || !pem.includes("PRIVATE KEY")) {
    throw new Error(
      "holder_key_not_pkcs8_pem: expected -----BEGIN PRIVATE KEY----- block"
    );
  }
  return pem;
}

/**
 * Read a browser File as text (local only).
 */
export async function readLocalTextFile(file) {
  if (!file || typeof file.text !== "function") {
    throw new Error("local_file_required");
  }
  return file.text();
}

/**
 * Build presentation from operator-supplied credential object + PEM + challenge.
 * Private key is used only for in-browser WebCrypto sign.
 */
export async function buildPresentationFromMaterial({
  credential,
  holderPem,
  challenge,
}) {
  if (!credential || typeof credential !== "object") {
    throw new Error("credential_not_object");
  }
  const pem = normalizeHolderPem(holderPem);
  const proof = await createPossessionProof({
    credential,
    challenge,
    holderPem: pem,
  });
  return {
    credential,
    proof,
    engineeringOnly: false,
    byo: true,
  };
}

/**
 * Convenience: File objects → presentation material (still browser-local).
 */
export async function buildPresentationFromFiles({
  credentialFile,
  keyFile,
  challenge,
}) {
  const credText = await readLocalTextFile(credentialFile);
  const keyText = await readLocalTextFile(keyFile);
  const credential = parseCredentialJson(credText);
  return buildPresentationFromMaterial({
    credential,
    holderPem: keyText,
    challenge,
  });
}
