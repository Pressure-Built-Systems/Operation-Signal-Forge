/**
 * Identity page — reflects presentation-derived AuthZ context.
 */

export function renderIdentity(root, session) {
  if (!session) {
    root.innerHTML = `<p class="err">Not logged in</p>`;
    return;
  }

  const assurance = session.assurance || session.authMethod || "—";
  const isPresentation = String(assurance).includes("presentation");
  const creds = [];
  if (session.role) {
    creds.push({
      type: session.role,
      issuer: session.org || "—",
      status: isPresentation ? "presented" : "active (mock)",
      id: session.credentialId || "—",
    });
  }

  root.innerHTML = `
    <h1>Identity</h1>
    <p class="sub">
      Session context from server AuthZ.
      ${isPresentation
        ? "Established by credential presentation (proof ≠ permission)."
        : "Legacy mock password path — non-production assurance."}
    </p>
    <div class="panel">
      <p><strong>Name:</strong> ${session.name || "—"}</p>
      <p><strong>Email:</strong> ${session.email || "—"}</p>
      <p><strong>Subject DID:</strong> <code>${session.did || "—"}</code></p>
      <p><strong>Org:</strong> <code>${session.org || "—"}</code></p>
      <p><strong>Role / credential type:</strong> <span class="tag active">${session.role || "—"}</span></p>
      <p><strong>Assurance:</strong> <code>${assurance}</code></p>
      <p><strong>Presentation id:</strong> <code>${session.presentationId || "—"}</code></p>
      <p><strong>Credential id:</strong> <code>${session.credentialId || "—"}</code></p>
      <p><strong>Logged in at:</strong> ${session.loggedInAt || "—"}</p>
      <h3>Derived scopes (Matrix inputs)</h3>
      <p>${(session.scopes || []).map((s) => `<span class="tag">${s}</span> `).join("") || "—"}</p>
      <h3>Credentials</h3>
      <table>
        <thead><tr><th>Type</th><th>Issuer / org</th><th>Status</th><th>Id</th></tr></thead>
        <tbody>
          ${creds
            .map(
              (c) =>
                `<tr><td>${c.type}</td><td><code>${c.issuer}</code></td><td>${c.status}</td><td><code>${c.id}</code></td></tr>`
            )
            .join("")}
        </tbody>
      </table>
    </div>
  `;
}
