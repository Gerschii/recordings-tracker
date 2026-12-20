// POST /api/feedback  {text, page}  ->  a new row in the "Feedback" tab of the Drive list sheet.
// The site sits behind Cloudflare Access, so only signed-in people reach this. Secrets (set by the
// deploy workflow): GDRIVE_SA_KEY (robot service-account JSON) and DRIVE_FOLDER_ID.
const LIST_NAMES = ["PDFs still needed.csv", "PDFs still needed"];
const TAB = "Feedback";

const b64url = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const b64urlStr = s => b64url(new TextEncoder().encode(s));

async function token(sa) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iss: sa.client_email, scope: "https://www.googleapis.com/auth/drive", aud: "https://oauth2.googleapis.com/token", iat: now, exp: now + 3600 };
  const unsigned = b64urlStr(JSON.stringify({ alg: "RS256", typ: "JWT" })) + "." + b64urlStr(JSON.stringify(claims));
  const pem = sa.private_key.replace(/-----[^-]+-----/g, "").replace(/\s+/g, "");
  const der = Uint8Array.from(atob(pem), c => c.charCodeAt(0));
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(unsigned));
  const r = await fetch("https://oauth2.googleapis.com/token", { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer&assertion=" + unsigned + "." + b64url(sig) });
  if (!r.ok) throw new Error("token " + r.status);
  return (await r.json()).access_token;
}

export async function onRequestPost({ request, env }) {
  try {
    const { text, page } = await request.json();
    const msg = String(text || "").trim().slice(0, 4000);
    if (!msg) return new Response(JSON.stringify({ ok: false, error: "empty" }), { status: 400 });
    const auth = { Authorization: "Bearer " + await token(JSON.parse(env.GDRIVE_SA_KEY)) };
    const q = encodeURIComponent(`'${env.DRIVE_FOLDER_ID}' in parents and trashed=false and mimeType='application/vnd.google-apps.spreadsheet'`);
    const files = (await (await fetch(`https://www.googleapis.com/drive/v3/files?q=${q}&fields=files(id,name)&supportsAllDrives=true&includeItemsFromAllDrives=true`, { headers: auth })).json()).files || [];
    const sheet = files.find(f => LIST_NAMES.includes(f.name));
    if (!sheet) throw new Error("list sheet not found");
    const base = `https://sheets.googleapis.com/v4/spreadsheets/${sheet.id}`;
    const meta = await (await fetch(`${base}?fields=sheets.properties.title`, { headers: auth })).json();
    if (!(meta.sheets || []).some(s => s.properties.title === TAB)) {
      await fetch(`${base}:batchUpdate`, { method: "POST", headers: { ...auth, "Content-Type": "application/json" },
        body: JSON.stringify({ requests: [{ addSheet: { properties: { title: TAB } } }] }) });
      await fetch(`${base}/values/${TAB}!A1?valueInputOption=RAW`, { method: "PUT", headers: { ...auth, "Content-Type": "application/json" },
        body: JSON.stringify({ values: [["submitted (UTC)", "feedback", "page / view", "status", "Claude's reply"]] }) });
    }
    const row = [new Date().toISOString().replace("T", " ").slice(0, 16), msg, String(page || "").slice(0, 300), "new", ""];
    const r = await fetch(`${base}/values/${TAB}!A1:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS`, {
      method: "POST", headers: { ...auth, "Content-Type": "application/json" }, body: JSON.stringify({ values: [row] }) });
    if (!r.ok) throw new Error("append " + r.status);
    return new Response(JSON.stringify({ ok: true }), { headers: { "Content-Type": "application/json" } });
  } catch (e) {
    return new Response(JSON.stringify({ ok: false, error: String(e.message || e) }), { status: 500, headers: { "Content-Type": "application/json" } });
  }
}
