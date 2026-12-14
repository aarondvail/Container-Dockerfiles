// Shared by the Himalayas and application-page scripts.
const JFX = {};

JFX.send = msg => new Promise(res => chrome.runtime.sendMessage(msg, res));
JFX.api = (method, path, body) => JFX.send({type: "api", method, path, body});
JFX.sleep = ms => new Promise(r => setTimeout(r, ms));

// A small panel in the page corner (in its own shadow root, so the site's styles can't touch it).
JFX.panel = (() => {
  let host, box;
  function ensure() {
    if (box) return box;
    host = document.createElement("div");
    host.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;";
    const root = host.attachShadow({mode: "open"});
    root.innerHTML = `<style>
      .p{font:13px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;color:#1d2430;background:#fff;border:1px solid #d0d7e2;
         border-top:4px solid #f5b800;border-radius:12px;box-shadow:0 10px 30px rgba(16,24,40,.18);width:340px;max-height:70vh;
         overflow:auto;padding:12px 14px}
      .h{display:flex;justify-content:space-between;align-items:center;font-weight:700;margin-bottom:6px}
      .x{border:0;background:none;font-size:16px;cursor:pointer;color:#667085}
      .m{margin:0 0 8px} .q{border-top:1px solid #eef1f6;padding:8px 0} .q label{display:block;font-weight:600;margin-bottom:4px}
      input,select,textarea{width:100%;box-sizing:border-box;font:inherit;padding:5px 7px;border:1px solid #d0d7e2;border-radius:6px}
      button.b{margin-top:6px;font:inherit;font-weight:600;border:1px solid #1f56c9;background:#1f56c9;color:#fff;border-radius:6px;padding:5px 10px;cursor:pointer}
      .s{font-size:12px;color:#667085} .ok{color:#106b34;font-weight:700}
    </style><div class="p"><div class="h"><span>Job Finder</span><button class="x" title="Hide">×</button></div><div class="c"></div></div>`;
    root.querySelector(".x").onclick = () => host.remove();
    box = root.querySelector(".c");
    (document.body || document.documentElement).appendChild(host);
    return box;
  }
  return {
    show(html) { ensure().innerHTML = html; return box; },
    el() { return ensure(); },
  };
})();

JFX.esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

// A human check on the page (Cloudflare and the like): you do it; Job Finder waits.
JFX.humanCheck = () => /just a moment|verify you are (a )?human/i.test(document.title + " " + (document.body ? document.body.innerText.slice(0, 2000) : ""))
  || [...document.querySelectorAll("iframe")].some(f => /challenges\.cloudflare\.com|turnstile|hcaptcha|recaptcha\/api2\/anchor(?!.*size=invisible)/i.test(f.src || ""));
