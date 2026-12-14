chrome.runtime.sendMessage({type: "status"}, s => {
  const el = document.getElementById("st");
  if (!s) { el.textContent = "Not running."; return; }
  el.innerHTML = s.ok ? `<span class="ok">Connected</span> to <code>${s.server}</code> as <b>${s.user}</b>.`
                      : `<span class="bad">Can't reach</span> <code>${s.server}</code>. Is Job Finder up, and the API key still valid (Account)?`;
});
