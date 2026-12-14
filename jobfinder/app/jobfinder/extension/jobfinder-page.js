// On your Job Finder pages: lets them know the extension is installed, and hands a job to this tab (/go/<job>).
document.documentElement.dataset.jfExtension = "1";
const go = document.querySelector("[data-jf-go]");
if (go) {
  chrome.runtime.sendMessage({type: "bind", jobId: go.dataset.jfGo}, () => location.replace(go.dataset.target));
}
