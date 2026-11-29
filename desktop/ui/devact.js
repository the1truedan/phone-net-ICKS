// Shared by the LAN DNS and Devices pages: sections (Phones, Streamers, Read-only Mac screen) and the Restart flow.
window.DevAct = (() => {
  const T = window.__TAURI__, call = (c, a) => T.core.invoke(c, a);
  const SECTIONS = [
    ["Phones", d => !d.read_only && d.kind !== "tv"],
    ["Streamers", d => !d.read_only && d.kind === "tv"],
    ["Mac screen (asks first)", d => d.read_only],
  ];
  // Render devices into titled sections; card(d) returns the HTML for one device.
  function sections(devs, card) {
    return SECTIONS.map(([title, pick]) => {
      const list = devs.filter(pick);
      return list.length ? `<h2 class="sec-h">${title} <span class="sec-n">${list.length}</span></h2>` + list.map(card).join("") : "";
    }).join("");
  }
  // In-page yes/no box (the app's web view does not show window.confirm reliably).
  function ask(text, yes) {
    return new Promise(res => {
      const dl = document.createElement("dialog");
      dl.className = "ask";
      dl.innerHTML = `<p></p><div class="ask-b"><button data-v="0">Cancel</button><button data-v="1" class="yes"></button></div>`;
      dl.querySelector("p").textContent = text;
      dl.querySelector(".yes").textContent = yes;
      dl.addEventListener("click", ev => { const b = ev.target.closest("button[data-v]"); if (!b) return; dl.close(); dl.remove(); res(b.dataset.v === "1"); });
      dl.addEventListener("cancel", () => { dl.remove(); res(false); });
      document.body.appendChild(dl); dl.showModal();
    });
  }
  const st = document.createElement("style");
  st.textContent = `dialog.ask[open] { display: block; } dialog.ask { width: min(30rem, 90vw); max-width: 30rem; border: 1px solid var(--line); border-radius: 14px; background: var(--panel); color: var(--fg); padding: 1.2rem 1.3rem; }
    dialog.ask p { white-space: pre-wrap; margin: 0 0 1rem; } .ask-b { display: flex; gap: .6rem; justify-content: flex-end; }
    .ask-b button { font: inherit; padding: .45rem 1rem; border-radius: 999px; border: 1px solid var(--line); background: transparent; color: var(--fg); cursor: pointer; }
    .ask-b button.yes { background: var(--warn); border-color: var(--warn); color: #1a1200; font-weight: 600; }`;
  document.head.appendChild(st);
  // Confirm, check the dash-cam recording guard, restart, then wait (up to 3 minutes) for it to come back on adb.
  // The TCL at .59 is the Mac's main screen: every action on it asks first. Returns extra args, or null when cancelled.
  async function macOk(d) {
    if (!d || !d.read_only) return {};
    return (await ask(`${d.name} is the Mac's main screen (the TV). What you do here shows on the Mac's display; a restart blanks it for a few minutes and a live view sends your clicks to it.`, "Yes, go on")) ? { mac_ok: true } : null;
  }
  async function restart(id, setMsg, extra = {}) {
    setMsg({ text: "Checking before restart…" });
    let c;
    try { c = await call("act_restart_check", { id, ...extra }); } catch (e) { setMsg({ bad: true, text: String(e) }); return; }
    if (c.recording) { setMsg({ bad: true, text: `Not restarted: ${c.why} Try again when it stops recording.` }); return; }
    let warn = `Restart ${c.name}?\n\n`;
    if (c.wifi && c.kind !== "tv") warn += "It is connected over Wi-Fi. Many phones lose Wi-Fi adb after a restart and need the USB cable, or Wireless debugging turned on again, before the app can reach them.\n\n";
    if (c.wifi && c.kind === "tv") warn += "TV boxes usually come back on Wi-Fi adb by themselves.\n\n";
    if (c.dashcam) warn += "This is a dash cam. It is not recording right now, but it will not record until it has started again and its camera app is open.\n\n";
    warn += "The app will try to reconnect for up to 3 minutes.";
    if (!(await ask(warn, `Restart ${c.name}`))) { setMsg(null); return; }
    setMsg({ text: "Restarting… waiting up to 3 minutes for it to come back." });
    try {
      const r = await call("act_restart", { id, ...extra });
      setMsg({ bad: !r.back, text: r.back ? `Back on adb after ${r.seconds} seconds.` : r.note });
    } catch (e) { setMsg({ bad: true, text: String(e) }); }
  }
  return { sections, restart, ask, macOk };
})();
