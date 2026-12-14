// Job Finder for Chrome: remembers which tab is applying for which job, and talks to your Job Finder server.
importScripts("config.js");

const KEY = "jobTabs";
async function tabs() { return (await chrome.storage.session.get(KEY))[KEY] || {}; }
async function setTab(id, jobId) { const t = await tabs(); if (jobId) t[id] = jobId; else delete t[id]; await chrome.storage.session.set({[KEY]: t}); }

async function api(method, path, body) {
  const r = await fetch(JF.server + path, {
    method, headers: {"X-Api-Key": JF.key, "Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body)});
  let data = null; try { data = await r.json(); } catch (e) {}
  return {ok: r.ok, status: r.status, data};
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    const tabId = sender.tab && sender.tab.id;
    if (msg.type === "bind") { await setTab(tabId, msg.jobId); reply({ok: true}); return; }
    if (msg.type === "unbind") { await setTab(tabId, null); reply({ok: true}); return; }
    if (msg.type === "whoami") {
      const jobId = (await tabs())[tabId];
      if (!jobId) { reply(null); return; }
      const r = await api("GET", `/api/ext/job/${encodeURIComponent(jobId)}`);
      reply(r.ok ? r.data : {id: jobId, error: r.status});
      return;
    }
    if (msg.type === "api") { reply(await api(msg.method || "GET", msg.path, msg.body)); return; }
    if (msg.type === "status") {
      const r = await api("GET", "/api/ext/ping");
      reply({server: JF.server, ok: r.ok, user: r.data && r.data.user, tabs: Object.keys(await tabs()).length});
      return;
    }
    reply(null);
  })();
  return true;   // answer asynchronously
});

// Himalayas' Apply button opens the employer's site in a new tab: that tab carries on with the same job.
chrome.tabs.onCreated.addListener(async tab => {
  if (!tab.openerTabId) return;
  const jobId = (await tabs())[tab.openerTabId];
  if (jobId) await setTab(tab.id, jobId);
});
chrome.tabs.onRemoved.addListener(id => setTab(id, null));
