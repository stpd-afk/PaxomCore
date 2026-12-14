(() => {
  "use strict";
  const button = document.querySelector("#desktop-update");
  const status = document.querySelector("#desktop-update-status");
  if (!button || !status || !window.chrome?.webview || button.dataset.bound) return;
  function label(available = false) {
    button.title = button.textContent;
    button.setAttribute("aria-label", button.title);
    button.dataset.available = String(available);
  }
  label();
  button.hidden = false;
  button.dataset.bound = "true";
  button.disabled = true;
  let action = "check";
  window.chrome.webview.addEventListener("message", ({data}) => {
    if (!data || data.type !== "desktop-update") return;
    action = data.version ? "install" : "check";
    button.textContent = data.version ? "Обновить до " + data.version : "Проверить обновления";
    label(Boolean(data.version));
    button.disabled = data.busy;
    status.textContent = data.message;
  });
  button.addEventListener("click", () => {
    if (button.disabled) return;
    window.chrome.webview.postMessage("paxom:" + action);
  });
  window.chrome.webview.postMessage("paxom:ready");
})();
