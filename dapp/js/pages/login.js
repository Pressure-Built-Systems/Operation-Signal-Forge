/**
 * Login page — presentation primary; engineering surfaces gated by /auth/config.
 *
 * Paths:
 *  - Fixture local holder / server fixture sign (allow_dev_holder)
 *  - M1 BYO: operator-selected local VC JSON + PKCS8 PEM (browser-local key)
 *  - Legacy mock password (allow_mock_password)
 */

import {
  login,
  loginWithLocalHolder,
  loginWithDevRole,
  loginWithPresentation,
  requestChallenge,
  fetchAuthConfig,
} from "../mock-auth.js";

export async function renderLogin(root) {
  root.innerHTML = `<div class="login-wrap panel"><p class="muted">Loading auth config…</p></div>`;

  const cfgRes = await fetchAuthConfig();
  const cfg = cfgRes.config || {};
  const allowDev = !!cfg.allow_dev_holder;
  const allowPw = !!cfg.allow_mock_password;
  const profile = cfg.profile || "unknown";

  root.innerHTML = `
    <div class="login-wrap panel">
      <h1>Sign in</h1>
      <p class="sub">
        Present a verifiable credential. Issuer must be active on the Trust
        Registry for the credential type. Proof ≠ authorization — Matrix remains
        the sole operational authorizer.
      </p>
      <p class="muted" style="font-size:0.8rem">
        Runtime profile: <code>${profile}</code>
        · mock password: <code>${allowPw}</code>
        · dev holder: <code>${allowDev}</code>
      </p>

      <section class="login-section">
        <h2 style="font-size:1rem;margin:0 0 0.5rem">Credential presentation</h2>
        ${
          allowDev
            ? `<p class="muted" style="font-size:0.8rem;margin:0 0 0.75rem">
          Engineering: browser signs a fixture VC (WebCrypto), then
          <code>/auth/present</code> verifies. Fixture PEMs under
          <code>dapp/fixtures/</code> are not a production wallet.
        </p>
        <label for="role">Role fixture</label>
        <select id="role">
          <option value="analyst">HumanitarianAnalyst (analyst)</option>
          <option value="commander">IncidentCommander (commander)</option>
          <option value="research">ResearchPartner (research)</option>
        </select>
        <button class="btn block" type="button" id="btn-present" style="margin-top:0.75rem">
          Present credential (local holder)
        </button>
        <button class="btn block ghost" type="button" id="btn-present-server" style="margin-top:0.5rem">
          Fallback: server fixture sign (dev)
        </button>

        <hr style="margin:1.25rem 0;border:none;border-top:1px solid #333" />
        <h2 style="font-size:1rem;margin:0 0 0.5rem">Bring your own interim VC (M1)</h2>
        <p class="muted" style="font-size:0.8rem;margin:0 0 0.75rem">
          Select a local credential JSON and matching PKCS8 holder key.
          The private key is used only in this browser for WebCrypto signing and is
          <strong>not</strong> uploaded. Subject DID must already be resolvable on the
          server (<code>did_store</code>); issuer must be Trust Registry–active for the
          credential type. Not a production wallet.
        </p>
        <label for="byo-credential">Credential JSON</label>
        <input id="byo-credential" type="file" accept=".json,application/json,text/plain" />
        <label for="byo-key" style="margin-top:0.5rem;display:block">Holder PKCS8 PEM</label>
        <input id="byo-key" type="file" accept=".pem,.key,text/plain,*/*" />
        <button class="btn block" type="button" id="btn-byo-present" style="margin-top:0.75rem">
          Present local VC + key
        </button>`
            : `<p class="muted" style="font-size:0.8rem;margin:0 0 0.75rem">
          Production profile: fixture/dev holder paths are disabled.
          Submit a wallet-built presentation to <code>/auth/present</code>
          (challenge → credential + proof).
        </p>
        <p class="err" style="font-size:0.85rem">
          No production wallet adapter is wired in this build yet.
          Switch to <code>SF_RUNTIME_PROFILE=engineering</code> for local demo,
          or integrate a holder that posts to <code>/auth/present</code>.
        </p>`
        }
      </section>

      ${
        allowPw
          ? `<hr style="margin:1.25rem 0;border:none;border-top:1px solid #333" />
      <details class="login-legacy">
        <summary class="muted" style="cursor:pointer;font-size:0.85rem">
          Legacy password login (mock_password)
        </summary>
        <form id="login-form" style="margin-top:0.75rem">
          <label for="email">Email</label>
          <input id="email" type="email" value="analyst@example.org" autocomplete="username" />
          <label for="password">Password</label>
          <input id="password" type="password" value="analyst" autocomplete="current-password" />
          <button class="btn block ghost" type="submit">Log in with password</button>
        </form>
      </details>`
          : `<p class="muted" style="font-size:0.8rem;margin-top:1rem">
        Mock password login is disabled in this profile.
      </p>`
      }

      <p id="login-error" class="err" hidden></p>
      <p id="login-status" class="muted" style="font-size:0.8rem;margin-top:0.75rem" hidden></p>
    </div>
  `;

  const err = root.querySelector("#login-error");
  const status = root.querySelector("#login-status");

  function showError(msg) {
    err.hidden = false;
    err.textContent = msg || "Login failed";
    status.hidden = true;
  }

  function showStatus(msg) {
    status.hidden = false;
    status.textContent = msg;
    err.hidden = true;
  }

  const btnPresent = root.querySelector("#btn-present");
  if (btnPresent) {
    btnPresent.addEventListener("click", async () => {
      const role = root.querySelector("#role").value;
      showStatus("Challenge + local holder sign…");
      const result = await loginWithLocalHolder(role);
      if (!result.ok) {
        showError(result.error || "Presentation failed");
        return;
      }
      location.hash = "#/dashboard";
    });
  }

  const btnServer = root.querySelector("#btn-present-server");
  if (btnServer) {
    btnServer.addEventListener("click", async () => {
      const role = root.querySelector("#role").value;
      showStatus("Challenge + server fixture sign (dev)…");
      const result = await loginWithDevRole(role);
      if (!result.ok) {
        showError(result.error || "Presentation failed");
        return;
      }
      location.hash = "#/dashboard";
    });
  }

  const btnByo = root.querySelector("#btn-byo-present");
  if (btnByo) {
    btnByo.addEventListener("click", async () => {
      const credInput = root.querySelector("#byo-credential");
      const keyInput = root.querySelector("#byo-key");
      const credFile = credInput && credInput.files && credInput.files[0];
      const keyFile = keyInput && keyInput.files && keyInput.files[0];
      if (!credFile) {
        showError("Select a local credential JSON file");
        return;
      }
      if (!keyFile) {
        showError("Select a local holder PKCS8 PEM file");
        return;
      }
      showStatus("Challenge + local BYO sign…");
      try {
        const ch = await requestChallenge();
        if (!ch.ok) {
          showError(ch.error || "Challenge failed");
          return;
        }
        const holder = await import("../holder.js");
        const built = await holder.buildPresentationFromFiles({
          credentialFile: credFile,
          keyFile,
          challenge: ch.challenge,
        });
        // Key material is not passed to the network — only credential + proof + challenge.
        const result = await loginWithPresentation(
          built.credential,
          built.proof,
          ch.challenge
        );
        if (!result.ok) {
          showError(result.error || "Presentation rejected");
          return;
        }
        location.hash = "#/dashboard";
      } catch (e) {
        showError(e && e.message ? e.message : String(e));
      }
    });
  }

  const form = root.querySelector("#login-form");
  if (form) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const email = root.querySelector("#email").value;
      const password = root.querySelector("#password").value;
      showStatus("Signing in (legacy)…");
      const result = await login(email, password);
      if (!result.ok) {
        showError(result.error || "Login failed");
        return;
      }
      location.hash = "#/dashboard";
    });
  }
}
