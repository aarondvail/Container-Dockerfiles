// On the employer's application pages (in this tab, after Job Finder sent you here): fill in what Job Finder knows,
// attach your résumé and cover letter, ask about the rest, and never press Submit. Runs in each frame of the page,
// since some sites put their form in an embedded frame.
(async () => {
  const job = await JFX.send({type: "whoami"});
  if (!job || !job.id) return;
  const top = window.top === window;
  const jobPath = `/api/ext/job/${encodeURIComponent(job.id)}`;
  if (top && !job.has_employer_link && !/himalayas\.app/.test(location.hostname)) {
    JFX.api("POST", `${jobPath}/link`, {link: location.href});      // you clicked through Himalayas yourself
  }

  const DONE = /thank you for (applying|your application|your interest)|application (has been |was )?(submitted|received|sent|complete)|we('ve| have) received your application|your application (is|was) (submitted|on its way|in)|successfully applied|application submitted/i;
  const SKIP = /\bsearch\b|keywords?|newsletter|subscribe|captcha/i;

  // ---- the fields on this page ---------------------------------------------------------------------------
  const txt = el => (el ? (el.innerText || el.textContent || "") : "").replace(/\s+/g, " ").trim();
  function labelOf(el) {
    let t = "";
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t && el.getAttribute("aria-labelledby"))
      t = el.getAttribute("aria-labelledby").split(/\s+/).map(i => txt(document.getElementById(i))).join(" ");
    if (!t && el.getAttribute("aria-label")) t = el.getAttribute("aria-label");
    if (!t) { const l = el.closest("label"); if (l) t = txt(l); }
    if (!t) { let c = el.parentElement;
      for (let i = 0; i < 4 && c && !t; i++, c = c.parentElement) {
        const l = c.querySelector('label, legend, [class*="label"], [class*="question"]'); if (l && !l.contains(el)) t = txt(l); } }
    return (t || el.placeholder || el.name || "").slice(0, 300);
  }
  const visible = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== "hidden" && s.display !== "none"; };
  let seq = 0;
  function scan() {
    const out = [], groups = {};
    for (const el of document.querySelectorAll("input, select, textarea")) {
      const kind = el.tagName === "SELECT" ? "select" : el.tagName === "TEXTAREA" ? "textarea" : (el.type || "text").toLowerCase();
      if (["hidden", "submit", "button", "image", "reset", "password"].includes(kind) || el.disabled) continue;
      if (kind !== "file" && !visible(el)) continue;
      if (!el.dataset.jf) el.dataset.jf = "x" + (seq++);
      const label = labelOf(el);
      if (SKIP.test(label)) continue;
      const required = el.required || el.getAttribute("aria-required") === "true" || /\*\s*$/.test(label);
      if (kind === "radio") {
        const key = "r:" + (el.name || el.dataset.jf);
        const box = el.closest('fieldset, [role="radiogroup"], [role="group"]');
        const q = box ? txt(box.querySelector('legend, [class*="label"], [class*="question"]')) : "";
        if (!groups[key]) { groups[key] = {id: key, kind, label: q || label, required: false, options: [], els: [], value: ""}; out.push(groups[key]); }
        const g = groups[key]; g.options.push(label); g.els.push(el); if (el.checked) g.value = label; if (required) g.required = true;
        continue;
      }
      const opts = kind === "select" ? [...el.options].filter(o => o.value && !/^(select|choose|--|please)/i.test(o.text.trim())).map(o => o.text.trim()) : [];
      const value = kind === "select" ? (el.selectedIndex > 0 ? el.options[el.selectedIndex].text.trim() : "")
                  : kind === "checkbox" ? (el.checked ? "checked" : "") : kind === "file" ? (el.files && el.files.length ? "file" : "") : el.value;
      out.push({id: el.dataset.jf, kind, label, name: el.name || "", required, options: opts, value, el});
    }
    return out;
  }

  // ---- filling (in a way the site's own scripts notice) -------------------------------------------------------
  function setValue(el, v) {
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : el.tagName === "SELECT" ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, v);
    el.dispatchEvent(new Event("input", {bubbles: true})); el.dispatchEvent(new Event("change", {bubbles: true}));
  }
  function fill(f, v) {
    if (f.kind === "radio") { const i = f.options.indexOf(v); if (i < 0) return false; f.els[i].click(); return true; }
    if (f.kind === "select") { const o = [...f.el.options].find(o => o.text.trim() === v); if (!o) return false; setValue(f.el, o.value); return true; }
    if (f.kind === "checkbox") { if ((v === "checked") !== f.el.checked) f.el.click(); return true; }
    setValue(f.el, v); return true;
  }
  let files = null;
  async function attach(f) {
    const text = (f.label + " " + f.name).toLowerCase();
    const which = /cover/.test(text) ? "cover" : "resume";
    if (which === "resume" && !/resume|résumé|\bcv\b|curriculum|upload|attach/.test(text)) return false;
    if (!files) { const r = await JFX.api("GET", `${jobPath}/files`); files = r.ok ? r.data : {}; }
    const doc = files[which]; if (!doc) return false;
    const bytes = Uint8Array.from(atob(doc.b64), c => c.charCodeAt(0));
    const dt = new DataTransfer();
    dt.items.add(new File([bytes], doc.name, {type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}));
    f.el.files = dt.files; f.el.dispatchEvent(new Event("change", {bubbles: true}));
    return doc.name;
  }

  // ---- the panel -------------------------------------------------------------------------------------------------
  const filled = []; let waiting = [];
  function render(note) {
    const box = JFX.panel.show(`
      <p class="m">${note || `Filled <b>${filled.length}</b> field${filled.length === 1 ? "" : "s"} for <b>${JFX.esc(job.company)}</b>.`}</p>
      ${waiting.length ? `<p class="m"><b>${waiting.length}</b> need${waiting.length === 1 ? "s" : ""} you (outlined in red):</p>` : ""}
      ${waiting.map((f, i) => `<div class="q"><label>${JFX.esc(f.label || f.name || "(no label)")}</label>
        ${f.kind === "checkbox" ? `<span class="s">Tick it on the page yourself.</span>`
          : f.options.length ? `<select data-i="${i}"><option value="">Choose…</option>${f.options.map(o => `<option>${JFX.esc(o)}</option>`).join("")}</select>`
          : f.kind === "file" ? `<span class="s">Upload it on the page.</span>`
          : `<${f.kind === "textarea" ? "textarea rows=3" : "input"} data-i="${i}">${f.kind === "textarea" ? "</textarea>" : ""}`}
        ${["checkbox", "file"].includes(f.kind) ? "" : `<button class="b" data-save="${i}">Fill in and remember</button>`}</div>`).join("")}
      <p class="s">Look it over, then press the site's own Next or Submit. Job Finder never submits for you.</p>`);
    box.querySelectorAll("[data-save]").forEach(b => b.onclick = async () => {
      const i = +b.dataset.save, f = waiting[i], v = box.querySelector(`[data-i="${i}"]`).value.trim();
      if (!v) return;
      fill(f, v); f.done = true;
      await JFX.api("POST", `${jobPath}/learn`, {label: f.label, kind: f.kind, options: f.options, answer: v});
      waiting = waiting.filter(x => !x.done); render();
    });
  }

  // ---- the run: documents first, then this page, then again whenever the page changes ---------------------------
  if (top) {
    for (;;) {
      const r = await JFX.api("POST", `${jobPath}/prepare`);
      if (!r.ok || r.data.state === "ready") break;
      if (r.data.state === "error") { render(`Couldn't make your résumé: ${JFX.esc(r.data.error)}`); break; }
      render(`Getting your documents ready${r.data.step ? `: <b>${JFX.esc(r.data.step)}</b>` : ""}…`);
      await JFX.sleep(4000);
    }
  } else {
    for (let i = 0; i < 120; i++) { const r = await JFX.api("POST", `${jobPath}/prepare`); if (!r.ok || r.data.state !== "running") break; await JFX.sleep(4000); }
  }

  let busy = false, reported = false;
  const asked = new Set();      // each question is looked up once per page
  async function pass() {
    if (busy) return; busy = true;
    try {
      if (DONE.test(document.body ? document.body.innerText.slice(0, 8000) : "")) {
        if (top && !reported) {
          reported = true;
          await JFX.api("POST", `${jobPath}/applied`);
          JFX.panel.show(`<p class="m ok">Application sent ✓</p><p class="s">Marked as Applied in Job Finder.</p>`);
          JFX.send({type: "unbind"});
        }
        return;
      }
      if (JFX.humanCheck()) { if (top) render("The site is showing a check. Complete it on the page; Job Finder carries on afterwards."); return; }
      const fields = scan();
      if (!fields.length) return;
      for (const f of fields.filter(f => f.kind === "file" && !f.value && !f.tried)) {
        f.tried = true; const name = await attach(f); if (name) filled.push(`${f.label || "file"}: ${name}`);
      }
      const empty = fields.filter(f => f.kind !== "file" && !f.value && !asked.has(f.id));
      if (empty.length) {
        const r = await JFX.api("POST", `${jobPath}/match`, {fields: empty.map(f => ({id: f.id, kind: f.kind, label: f.label, options: f.options, required: f.required}))});
        const ans = (r.ok && r.data.answers) || {};
        for (const f of empty) {
          asked.add(f.id);
          if (ans[f.id] && fill(f, ans[f.id])) filled.push(`${f.label}: ${ans[f.id]}`);
        }
        const unknown = new Set((r.ok && r.data.unknown) || []);
        for (const f of empty.filter(f => unknown.has(f.id))) {
          (f.el || f.els[0]).style.outline = "2px solid #d92d20";
          if (!waiting.some(w => w.id === f.id)) waiting.push(f);
        }
      }
      waiting = waiting.filter(f => !(f.kind === "checkbox" ? f.el.checked : f.kind === "radio" ? f.els.some(e => e.checked) : (f.el && f.el.value)));
      if (fields.length) render();
    } finally { busy = false; }
  }
  await pass();
  let timer = null;   // multi-step forms change the page without loading a new one
  new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(pass, 1200); }).observe(document.documentElement, {childList: true, subtree: true});
})();
