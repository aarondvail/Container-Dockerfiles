// On a Himalayas job page opened from Job Finder: read the employer's application link, save it, go there.
(async () => {
  if (window.top !== window) return;
  const job = await JFX.send({type: "whoami"});
  if (!job || !job.id) return;
  if (job.has_employer_link) { location.href = job.url; return; }        // already known: straight to the employer

  const SOCIAL = /(^|\.)(twitter|x|facebook|instagram|youtube|tiktok|glassdoor|crunchbase)\.com$|linkedin\.com$|(^|\.)himalayas\.app$|google\.com$|apple\.com$/i;
  const UPSELL_HOST = /stripe\.com|paddle\.com|lemonsqueezy|checkout|billing|chromewebstore|apps\.apple\.com|play\.google\.com|calendly\.com|intercom/i;
  const UPSELL_TEXT = /upgrade|premium|\bpro\b|subscribe|free trial|try (it|now|free)|\bplans?\b|\bai\b|copilot|auto.?apply|get started|pricing|unlock/i;
  const EMPLOYER = /company('s)? (site|website|career)|employer|apply (on|at|via)|external/i;

  function employerLink() {
    const links = [...document.querySelectorAll("a[href]")].map(a => {
      let host = ""; try { host = new URL(a.href).hostname; } catch (e) {}
      return {href: a.href, host, text: (a.innerText || a.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim(),
              dialog: !!a.closest('[role="dialog"], dialog, [class*="modal" i]')};
    }).filter(l => l.host && /^https?:/.test(l.href) && !SOCIAL.test(l.host) && !UPSELL_HOST.test(l.href)
                   && (!UPSELL_TEXT.test(l.text) || EMPLOYER.test(l.text)));
    const pick = links.find(l => EMPLOYER.test(l.text)) || links.find(l => l.dialog && /apply/i.test(l.text))
              || links.find(l => /apply|application/i.test(l.text)) || links.find(l => l.dialog);
    return pick && pick.href;
  }
  function applyButton() {   // Himalayas' own "Apply now" (opens its pop-up with the employer's link)
    return [...document.querySelectorAll("button, a")].find(b => /^\s*apply( now)?\s*$/i.test(b.innerText || "")
      && !UPSELL_TEXT.test(b.innerText || "") && (!b.href || /himalayas\.app/.test(b.href)));
  }

  JFX.panel.show(`<p class="m">Finding <b>${JFX.esc(job.company)}</b>'s application link…</p>`);
  let clicked = false;
  for (let i = 0; i < 120; i++) {
    if (/himalayas\.app\/(signup|login)/.test(location.href)) {
      JFX.panel.show(`<p class="m">Sign in to Himalayas in this tab. Job Finder carries on once you're back on the job.</p>`);
      return;
    }
    if (JFX.humanCheck()) {
      JFX.panel.show(`<p class="m">Himalayas is showing a check. <b>Complete it on this page</b>; Job Finder carries on afterwards.</p>`);
      await JFX.sleep(1500); i = Math.min(i, 5); continue;           // wait for you, however long it takes
    }
    const link = employerLink();
    if (link) {
      JFX.panel.show(`<p class="m">Found it. Going to ${JFX.esc(new URL(link).hostname)}…</p>`);
      await JFX.api("POST", `/api/ext/job/${encodeURIComponent(job.id)}/link`, {link});
      location.href = link;
      return;
    }
    if (!clicked && i >= 3) { const b = applyButton(); if (b) { b.click(); clicked = true; } }
    await JFX.sleep(1000);
  }
  JFX.panel.show(`<p class="m">Couldn't find the employer's link on this page. <b>Click Himalayas' Apply button</b>:
    Job Finder follows you to the employer's site and carries on there.</p>`);
})();
