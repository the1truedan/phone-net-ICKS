// Open outside (https) links in the normal browser instead of inside the app window.
document.addEventListener("click", ev => {
  const a = ev.target.closest && ev.target.closest("a[href^='https://']");
  const T = window.__TAURI__;
  if (!a || !T || !T.core) return;
  ev.preventDefault();
  T.core.invoke("open_external", { url: a.href }).catch(() => {});
});
// Show the bundle's real version wherever a page has <span class="app-version">.
(function () {
  const T = window.__TAURI__;
  if (!T || !T.core) return;
  T.core.invoke("app_version").then(v => document.querySelectorAll(".app-version").forEach(e => e.textContent = "v" + v)).catch(() => {});
})();
