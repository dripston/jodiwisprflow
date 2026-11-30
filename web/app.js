// Jodi dashboard: vanilla JS, no build step. Talks to /api/* on the same origin.
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const LANG = { kn: { name: "Kannada", bcp: "kn-IN" }, hi: { name: "Hindi", bcp: "hi-IN" }, en: { name: "English", bcp: "en-IN" } };
const EXAMPLES = {
  en: ["No fever, no bleeding. Baby is feeding well.", "The pad got soaked in one hour and I feel dizzy",
       "I have fever and the baby is feeding less", "Baby is not drinking milk at all", "It's normal, she's fine, nothing serious"],
  hi: ["Bukhar nahi hai, baby achhe se doodh pee raha hai", "Bahut khoon aa raha hai, ek ghante mein pad bhar gaya",
       "Baccha doodh nahi pee raha", "Sar mein bahut dard hai aur dhundhla dikh raha hai", "Sab normal hai, kuch nahi hua"],
  kn: ["Jwara illa, magu chennagi haalu kudiyuttide", "Tumba rakta hogtide, pad ondu ganteyalli thumbitu",
       "Magu haalu kudiyuttilla", "Tale novu jaasti, kannu manju aagide", "Ellaa normal, enu illa"],
};
const STEPS = ["open", "notified", "acknowledged", "reached", "closed"];
const SOURCE_LABEL = {
  mother_reported: "Mother said", family_reported: "Family said", asha_measured: "ASHA measured",
  doctor_verified: "Doctor verified", document_extracted: "From discharge card", system: "System",
};

let selected = null;
let lastDetail = null;
let busy = false;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : res.statusText);
  return data;
}

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.remove("show"), 3500);
}

function when(isoText) {
  if (!isoText) return "";
  const d = new Date(isoText);
  const mins = Math.round((Date.now() - d) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  if (mins < 60 * 24) return `${Math.round(mins / 60)} h ago`;
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

/* ---------- status chips ---------- */
async function loadStatus() {
  const s = await api("/api/status");
  const chip = (on, onText, offText, title = "") =>
    `<span class="chip ${on ? "on" : "off"}" title="${esc(title)}">${esc(on ? onText : offText)}</span>`;
  $("#chips").innerHTML = [
    chip(s.llm_key_set, "Extraction: Sarvam-105B", "SARVAM_API_KEY not set · offline lexicon", "Facts are pulled from what the caller said"),
    chip(s.calls_ready, "Phone calls: Sarvam voice agent", "Voice key not set · calls are logged, not dialled", "Missing: " + s.calls_missing.join(", ")),
    chip(s.voice_tools_secret_set, "Voice tools on", "TOOL_SHARED_SECRET not set · voice tools off"),
  ].join("");
}

/* ---------- priority list ---------- */
async function loadList() {
  const mothers = await api("/api/mothers");
  if (!selected && mothers.length) selected = mothers[0].id;
  $("#mothers").innerHTML = mothers.map((m) => {
    const t = m.open_ticket;
    const tag = t ? `<span class="pill ${t.level}">${t.level} · ${t.state}</span>` : `<span class="pill grey">day ${m.day}</span>`;
    return `<li data-id="${m.id}" class="${m.id === selected ? "active" : ""}">
      <span class="dot ${m.level}"></span>
      <div><div class="name">${esc(m.name)}${m.high_risk ? " <span class='muted'>· high risk</span>" : ""}</div>
        <div class="sub">Day ${m.day} · ${esc(LANG[m.language]?.name || m.language)} · ${esc(m.delivery_type.replace("_", "-"))}${t ? " · " + esc(t.reason_text) : ""}</div></div>
      ${tag}</li>`;
  }).join("");
  const ashas = await api("/api/ashas");
  $("#ashaName").textContent = ashas.length ? `ASHA ${ashas[0].name}` : "";
}

$("#mothers").addEventListener("click", (e) => {
  const li = e.target.closest("li");
  if (!li) return;
  selected = li.dataset.id;
  document.querySelectorAll("#mothers li").forEach((x) => x.classList.toggle("active", x === li));
  renderShell();
  loadDetail();
});

/* ---------- detail ---------- */
function renderShell() {
  $("#detail").innerHTML = `
    <div class="card" id="hero"></div>
    <div id="ticket"></div>
    <div class="card talk" id="talk"></div>
    <div class="card" id="timeline"></div>`;
  renderTalk();
}

async function loadDetail() {
  if (!selected) return;
  if (!$("#hero")) renderShell();
  const d = await api(`/api/mothers/${selected}`);
  lastDetail = d;
  renderHero(d);
  renderTicket(d);
  renderTimeline(d);
  const lang = $("#talkLang");
  if (lang && !lang.dataset.touched) lang.value = d.language;
}

function renderHero(d) {
  const fam = (d.family || []).map((f) => `${esc(f.name)} (${esc(f.relation)})`).join(", ") || "none";
  const lastCall = d.calls?.[0];
  $("#hero").innerHTML = `
    <div class="hero">
      <div>
        <h2>${esc(d.name)}</h2>
        <div class="facts">Day ${d.day} after a ${esc(d.delivery_type.replace("_", "-"))} delivery · ${esc(LANG[d.language]?.name || d.language)} ·
          ${esc(d.phone)} · family: ${fam}${d.birth_weight_grams ? ` · baby ${d.birth_weight_grams} g` : ""}
          ${(d.complications || []).length ? " · " + d.complications.map((c) => esc(c.replaceAll("_", " "))).join(", ") : ""}</div>
      </div>
      <div class="actions">
        <button id="btnCallMother">📞 Call her now</button>
        <button class="ghost" id="btnCallFamily">Call family</button>
      </div>
    </div>
    <div class="pair">
      <div class="status ${d.status}"><div class="who">Mother</div><div class="lvl">${d.status}</div></div>
      <div class="status ${d.baby_status}"><div class="who">Baby</div><div class="lvl">${d.baby_status}</div></div>
    </div>
    <div class="next">Next call: <b>${esc(d.next_call.when)}</b> · ${esc(d.next_call.why)}
      ${lastCall ? ` · last outbound call: ${esc(lastCall.purpose)} → ${esc(lastCall.status)}${lastCall.note ? " (" + esc(lastCall.note) + ")" : ""}` : ""}</div>
    <div class="summary"><span class="muted">What Jodi tells a doctor or family member who asks:</span><br>${esc(d.summary)}</div>`;
  $("#btnCallMother").onclick = () => placeCall("mother");
  $("#btnCallFamily").onclick = () => placeCall("family");
}

async function placeCall(to) {
  try {
    const r = await api(`/api/mothers/${selected}/call`, { method: "POST", body: { purpose: "checkin", to } });
    toast(r.placed ? `Calling ${to} now (call ${r.call_id})` : `Not dialled: ${r.reason}`);
    loadDetail();
  } catch (e) { toast(e.message); }
}

function renderTicket(d) {
  const box = $("#ticket");
  const t = (d.tickets || []).find((x) => x.state !== "closed");
  if (!t) { box.innerHTML = ""; return; }
  const at = STEPS.indexOf(t.state);
  const steps = STEPS.map((s, i) => `<div class="step ${i <= at ? "done" : ""}">${s}</div>`).join("");
  const hist = (t.history || []).slice(-5).reverse()
    .map((h) => `<div>${esc(when(h.at))} · <b>${esc(h.state)}</b> by ${esc(h.by)}${h.note ? ": " + esc(h.note) : ""}</div>`).join("");
  box.innerHTML = `
    <div class="card ticket ${t.level}">
      <div class="card-head"><h3>Open alert</h3><span class="pill ${t.level}">${t.level}</span></div>
      <div class="reason">${esc(t.reason_text)}</div>
      ${t.dismissed_by_family ? `<div class="warn">Family said "it's normal". Jodi does not lower the alert; it keeps escalating until someone reaches her.</div>` : ""}
      <div class="steps">${steps}</div>
      <div class="buttons">
        <button class="ghost" data-act="ack" ${["open", "notified"].includes(t.state) ? "" : "disabled"}>Acknowledge</button>
        <button class="ghost" data-act="reached" ${["notified", "acknowledged", "open"].includes(t.state) ? "" : "disabled"}>ASHA reached her</button>
        <button data-act="close" ${t.state === "reached" ? "" : "disabled"} title="Needs a follow-up check that is not red">Close</button>
      </div>
      <div class="history">${hist}</div>
    </div>`;
  box.querySelectorAll("[data-act]").forEach((b) => (b.onclick = async () => {
    try {
      await api(`/api/tickets/${t.id}/${b.dataset.act}`, { method: "POST", body: { by: "asha", note: "" } });
      refresh();
    } catch (e) { toast(e.message); }
  }));
}

function renderTimeline(d) {
  const chain = d.chain.valid
    ? `<span class="chain ok" title="Each entry carries the SHA-256 of the one before it">🔒 Record intact · ${d.chain.entries} entries</span>`
    : `<span class="chain bad">Record tampered at ${esc(d.chain.broken_at)}</span>`;
  const rows = (d.entries || []).map((e) => `
    <li><span class="when">${esc(when(e.created_at))}</span>
      <span><b>${e.subject === "baby" ? "👶 " : ""}${esc(e.value)}</b>${e.quote ? ` <span class="muted">“${esc(e.quote)}”</span>` : ""}</span>
      <span class="src ${esc(e.source)}">${esc(SOURCE_LABEL[e.source] || e.source)}</span></li>`).join("");
  $("#timeline").innerHTML = `<div class="card-head"><h3>Her record</h3>${chain}</div><ul class="timeline">${rows || "<li class='muted'>Nothing yet.</li>"}</ul>`;
}

/* ---------- talk to Jodi ---------- */
function renderTalk() {
  const lang = lastDetail?.language || "kn";
  $("#talk").innerHTML = `
    <div class="card-head"><h3>Talk to Jodi</h3><span class="muted">Same pipeline as a phone call: words → facts → rules → fixed script</span></div>
    <textarea id="talkText" placeholder="Type or dictate what the mother or family says…"></textarea>
    <div class="examples" id="examples"></div>
    <div class="row">
      <select id="talkSpeaker"><option value="mother">Mother speaking</option><option value="family">Family speaking</option><option value="asha">ASHA speaking</option></select>
      <select id="talkLang">${Object.entries(LANG).map(([k, v]) => `<option value="${k}" ${k === lang ? "selected" : ""}>${v.name}</option>`).join("")}</select>
      <button class="ghost mic" id="btnMic">🎙️ Speak</button>
      <button id="btnSend">Check in</button>
    </div>
    <div class="result" id="talkResult"></div>`;
  $("#talkLang").onchange = (e) => { e.target.dataset.touched = "1"; renderExamples(); };
  $("#btnSend").onclick = sendCheckin;
  $("#btnMic").onclick = dictate;
  renderExamples();
}

function renderExamples() {
  const lang = $("#talkLang").value;
  $("#examples").innerHTML = EXAMPLES[lang].map((x) => `<button type="button">${esc(x)}</button>`).join("");
  $("#examples").querySelectorAll("button").forEach((b) => (b.onclick = () => { $("#talkText").value = b.textContent; }));
}

let recognizer = null;
function dictate() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { toast("This browser has no speech recognition. Try Chrome, or type instead."); return; }
  if (recognizer) { recognizer.stop(); return; }
  recognizer = new SR();
  recognizer.lang = LANG[$("#talkLang").value].bcp;
  recognizer.interimResults = true;
  const btn = $("#btnMic");
  btn.classList.add("live");
  btn.textContent = "■ Stop";
  recognizer.onresult = (e) => { $("#talkText").value = Array.from(e.results).map((r) => r[0].transcript).join(" "); };
  recognizer.onend = () => { recognizer = null; btn.classList.remove("live"); btn.textContent = "🎙️ Speak"; };
  recognizer.onerror = (e) => toast("Mic: " + e.error);
  recognizer.start();
}

function speak(text, lang) {
  if (!window.speechSynthesis || !text) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text);
  u.lang = LANG[lang]?.bcp || "en-IN";
  const v = speechSynthesis.getVoices().find((x) => x.lang === u.lang);
  if (v) u.voice = v;
  speechSynthesis.speak(u);
}

async function sendCheckin() {
  const text = $("#talkText").value.trim();
  if (!text || busy) return;
  busy = true;
  $("#btnSend").disabled = true;
  const language = $("#talkLang").value;
  try {
    const r = await api(`/api/mothers/${selected}/checkin`, {
      method: "POST", body: { transcript: text, speaker: $("#talkSpeaker").value, language },
    });
    renderResult(r, language);
    speak(r.say_verbatim || r.reply, language);
    refresh();
  } catch (e) { toast(e.message); }
  busy = false;
  $("#btnSend").disabled = false;
}

function renderResult(r, language) {
  const facts = r.facts.map((f) => `<span class="fact ${f.subject} ${f.present ? "" : "neg"}" title="${esc(f.quote)}">${f.subject === "baby" ? "👶 " : ""}${esc(f.text)}</span>`).join("")
    || "<span class='muted'>No symptoms heard.</span>";
  const rules = r.rules.map((x) => `<div><span class="pill ${x.level}">${x.level}</span> <code>${esc(x.rule_id)}</code> ${esc(x.reason)}</div>`).join("")
    || "<div class='muted'>No danger rule fired.</div>";
  const scripted = r.say_verbatim
    ? `<div class="reply red"><span class="label">Fixed safety script ${esc(r.script_id)} · read word for word, never generated</span>${esc(r.say_verbatim)}</div>` : "";
  const reply = r.reply && r.reply !== r.say_verbatim ? `<div class="reply"><span class="label">Jodi says</span>${esc(r.reply)}</div>` : "";
  const extra = [
    r.transfer_to ? `Call is handed to the family decision-maker at ${esc(r.transfer_to)}.` : "",
    r.facility ? `Nearest right facility: <b>${esc(r.facility.name)}</b> (${r.facility.distance_km.toFixed(1)} km).` : "",
    r.dismissal ? "Dismissal heard (“it's normal”). The alert stays open." : "",
  ].filter(Boolean).map((x) => `<div class="muted">${x}</div>`).join("");
  $("#talkResult").innerHTML = `
    <div class="card-head"><span>Result: <span class="pill ${r.level}">${r.level}</span>
      mother <span class="pill ${r.mother_level}">${r.mother_level}</span> baby <span class="pill ${r.baby_level}">${r.baby_level}</span></span>
      <span class="muted">extraction: ${esc(r.engine)}</span></div>
    <div class="factlist">${facts}</div>
    <div class="rules">${rules}</div>
    ${scripted}${reply}${extra}
    <div><button class="ghost" id="btnReplay">🔊 Hear it again</button></div>`;
  $("#btnReplay").onclick = () => speak(r.say_verbatim || r.reply, language);
}

/* ---------- register + demo controls ---------- */
$("#btnRegister").onclick = () => { $("#regErr").textContent = ""; $("#formRegister").reset(); $("#dlgRegister").showModal(); };
$("#formRegister").addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "ok") return;
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target));
  const body = {
    name: f.name, phone: f.phone, language: f.language, delivery_type: f.delivery_type,
    delivery_date: f.delivery_date || null, birth_weight_grams: f.birth_weight_grams ? Number(f.birth_weight_grams) : null,
    complications: f.high_bp ? ["high_bp_in_pregnancy"] : [], call_now: !!f.call_now,
    family: f.fam_name && f.fam_phone ? [{ name: f.fam_name, phone: f.fam_phone }] : [],
  };
  try {
    const r = await api("/api/mothers", { method: "POST", body });
    $("#dlgRegister").close();
    selected = r.mother.id;
    toast(r.call ? (r.call.placed ? "Registered. Jodi is calling her now." : `Registered. Call not dialled: ${r.call.reason}`) : "Registered.");
    renderShell();
    refresh();
  } catch (err) { $("#regErr").textContent = err.message; }
});

$("#btnForward").onclick = async () => {
  const r = await api("/api/demo/fast-forward?minutes=61", { method: "POST" });
  toast(r.escalated ? `${r.escalated} unacknowledged alert(s) escalated` : "Nothing was due to escalate");
  refresh();
};
$("#btnReset").onclick = async () => {
  if (!confirm("Reset all demo data?")) return;
  await api("/api/demo/reset", { method: "POST" });
  selected = null;
  $("#talkResult") && ($("#talkResult").innerHTML = "");
  toast("Demo data reset");
  await refresh();
  renderShell();
  loadDetail();
};

async function refresh() {
  try {
    await loadList();
    await loadDetail();
  } catch (e) { console.error(e); }
}

loadStatus().catch(console.error);
refresh();
setInterval(() => { if (!busy && !document.querySelector("dialog[open]")) refresh(); }, 5000);
