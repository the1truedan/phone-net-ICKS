//! Device actions behind a click: "Start DNS" (fill DNS Changer with the two Pi-holes and start it) and "Restart"
//! (adb reboot, then wait up to 3 minutes for the device to come back on adb). Never on the Mac's main screen (.59).
//! Fields are found by resource-id in a `uiautomator dump`, never by fixed coordinates.
use crate::dns;
use crate::phones::{self, Dev};
use serde::Serialize;
use std::time::{Duration, Instant};

const APP: &str = "com.frostnerd.dnschanger";

fn sh(id: &str, cmd: &str, secs: u64) -> String {
  dns::adb(id, &["shell", cmd], secs).map(|g| g.1).unwrap_or_default()
}
fn sleep(ms: u64) { std::thread::sleep(Duration::from_millis(ms)); }

fn find_dev(id: &str, mac_ok: bool) -> Result<Dev, String> {
  let d = phones::all_devices().into_iter().find(|d| d.id == id).ok_or("That device is no longer connected.")?;
  if dns::mac_screen(&d.id, &d.serial) && !mac_ok { return Err("This TV is the Mac's main screen. Confirm first: the app asks before it touches it.".into()); }
  Ok(d)
}

#[derive(Debug, Clone)]
struct Node { rid: String, text: String, pkg: String, checkable: bool, checked: bool, b: (i32, i32, i32, i32) }
impl Node { fn center(&self) -> (i32, i32) { ((self.b.0 + self.b.2) / 2, (self.b.1 + self.b.3) / 2) } }

fn attr(tag: &str, name: &str) -> String {
  let k = format!(" {name}=\"");
  tag.split_once(&k).and_then(|(_, r)| r.split_once('"')).map(|(v, _)| v.replace("&amp;", "&").replace("&#10;", " ")).unwrap_or_default()
}

fn parse_ui(xml: &str) -> Vec<Node> {
  xml.split("<node ").skip(1).filter_map(|t| {
    let t = format!(" {}", t.split('>').next()?);
    let nums: Vec<i32> = attr(&t, "bounds").split(|c: char| !c.is_ascii_digit() && c != '-').filter(|x| !x.is_empty())
      .filter_map(|x| x.parse().ok()).collect();
    if nums.len() != 4 { return None; }
    Some(Node { rid: attr(&t, "resource-id"), text: attr(&t, "text"), pkg: attr(&t, "package"),
      checkable: attr(&t, "checkable") == "true", checked: attr(&t, "checked") == "true", b: (nums[0], nums[1], nums[2], nums[3]) })
  }).collect()
}

fn dump(id: &str) -> Vec<Node> {
  let x = sh(id, "uiautomator dump /sdcard/icks_ui.xml >/dev/null 2>&1; cat /sdcard/icks_ui.xml; rm -f /sdcard/icks_ui.xml", 25);
  parse_ui(&x)
}

fn tap(id: &str, n: &Node) { let (x, y) = n.center(); sh(id, &format!("input tap {x} {y}"), 8); }

fn vpn_on(id: &str) -> bool {
  sh(id, "if [ \"$(ps -A 2>/dev/null | grep -c '[f]rostnerd')\" -gt 0 ] && [ \"$(dumpsys connectivity 2>/dev/null | grep -cE 'NetworkAgentInfo.*VPN|Transports: VPN')\" -gt 0 ]; then echo 1; else echo 0; fi", 12).trim().parse::<u64>().unwrap_or(0) > 0
}

fn clear_and_type(id: &str, val: &str, dpad: bool) {
  let dels = vec!["67"; 30].join(" ");
  let pre = if dpad { "input keyevent KEYCODE_DPAD_CENTER; " } else { "" };
  sh(id, &format!("{pre}input keyevent KEYCODE_MOVE_END; input keyevent {dels}; input text {val}"), 20);
  sleep(700);
}

/// Clear a field and type a value; true when the dump shows the new value.
fn set_field(id: &str, rid: &str, val: &str, steps: &mut Vec<String>) -> bool {
  let full = format!("{APP}:id/{rid}");
  for attempt in 0..2 {
    let ui = dump(id);
    let Some(n) = ui.iter().find(|n| n.rid == full) else {
      if attempt == 0 { sh(id, "input keyevent KEYCODE_BACK", 5); sleep(800); continue; } // the keyboard may hide it
      steps.push(format!("Could not find the {rid} field on the screen."));
      return false;
    };
    if n.text.trim() == val { steps.push(format!("{rid} was already {val}.")); return true; }
    tap(id, n);
    sleep(500);
    clear_and_type(id, val, false);
    if dump(id).iter().any(|n| n.rid == full && n.text.trim() == val) { steps.push(format!("Set {rid} to {val}.")); return true; }
    // D-pad fallback (TV boxes where the tap did not focus the field).
    clear_and_type(id, val, true);
    if dump(id).iter().any(|n| n.rid == full && n.text.trim() == val) { steps.push(format!("Set {rid} to {val} (remote keys).")); return true; }
  }
  steps.push(format!("Could not type into {rid}."));
  false
}

#[derive(Serialize)]
pub struct Outcome { ok: bool, steps: Vec<String>, live_opened: bool }

fn fail(id: &str, name: &str, mut steps: Vec<String>, what: &str) -> Outcome {
  steps.push(format!("Stopped at: {what}. Opened the live screen so you can finish by hand."));
  let live_opened = phones::live_view_id(id, &format!("Start DNS · {name}")).is_ok();
  Outcome { ok: false, steps, live_opened }
}

/// One click: grant the VPN consent ahead of time, fill DNS 1/2, press START, confirm the VPN is up and (when Tower
/// can be reached) that its Pi-hole saw a lookup from the device.
pub fn start_dns(id: &str, mac_ok: bool) -> Result<Outcome, String> {
  let d = find_dev(id, mac_ok)?;
  let name = dns::friendly(&d.model, d.tv);
  let mut steps = vec![];
  if !sh(id, &format!("pm path {APP}"), 10).contains("package:") {
    return Ok(Outcome { ok: false, steps: vec!["DNS Changer is not installed yet. Use Set up LAN DNS first.".into()], live_opened: false });
  }
  if vpn_on(id) {
    return Ok(Outcome { ok: true, steps: vec!["Already running. Nothing changed.".into()], live_opened: false });
  }
  sh(id, &format!("appops set {APP} ACTIVATE_VPN allow"), 8);
  if sh(id, &format!("appops get {APP} ACTIVATE_VPN"), 8).contains("allow") { steps.push("VPN permission granted ahead of time.".into()); }
  else { steps.push("Could not grant the VPN permission ahead of time; Android may ask.".into()); }
  sh(id, "input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard", 8);
  sleep(800);
  sh(id, &format!("am start -n {APP}/.activities.MainActivity"), 12);
  sleep(2000);
  if !dump(id).iter().any(|n| n.pkg == APP) {
    return Ok(fail(id, &name, steps, "DNS Changer did not come to the front (is the screen locked with a PIN?)"));
  }
  steps.push("Opened DNS Changer.".into());
  if crate::lan::dns1().is_empty() { return Ok(fail(id, &name, steps, "DNS addresses (set PHONENET_DNS1/2 in desktop/src-tauri/.cargo/config.toml)")); }
  if !set_field(id, "dns1", crate::lan::dns1(), &mut steps) { return Ok(fail(id, &name, steps, "the DNS 1 field")); }
  if !set_field(id, "dns2", crate::lan::dns2(), &mut steps) { return Ok(fail(id, &name, steps, "the DNS 2 field")); }
  let want = format!("{APP}:id/startStopButton");
  let mut ui = dump(id);
  if !ui.iter().any(|n| n.rid == want) { sh(id, "input keyevent KEYCODE_BACK", 5); sleep(800); ui = dump(id); }
  let Some(btn) = ui.iter().find(|n| n.rid == want) else { return Ok(fail(id, &name, steps, "finding the START button")); };
  if btn.text.trim().eq_ignore_ascii_case("start") { tap(id, btn); steps.push("Pressed START.".into()); }
  else { steps.push(format!("The button says \"{}\", so it was not pressed.", btn.text)); }
  sleep(2500);
  let ui = dump(id);
  if ui.iter().any(|n| n.pkg.contains("vpndialogs")) {
    for c in ui.iter().filter(|n| n.pkg.contains("vpndialogs") && n.checkable && !n.checked) { tap(id, c); sleep(300); }
    match ui.iter().find(|n| n.pkg.contains("vpndialogs") && ["ok", "allow", "always allow"].contains(&n.text.trim().to_lowercase().as_str())) {
      Some(ok) => { tap(id, ok); steps.push("Answered Android's VPN request with OK.".into()); }
      None => return Ok(fail(id, &name, steps, "Android's VPN request (no OK button found)")),
    }
  }
  let t0 = Instant::now();
  while !vpn_on(id) && t0.elapsed() < Duration::from_secs(12) { sleep(1500); }
  if !vpn_on(id) { return Ok(fail(id, &name, steps, "checking that the VPN is on")); }
  steps.push("Running: Android shows DNS Changer's VPN.".into());
  let ip = if d.wifi { d.id.split(':').next().map(str::to_string) } else {
    sh(id, "ip -4 addr | grep 'inet ' | grep -v 127.0.0.1 | head -1", 8).split_whitespace().nth(1).and_then(|a| a.split('/').next()).map(str::to_string)
  };
  sh(id, "ping -c1 -W3 example.com >/dev/null 2>&1", 10);
  sleep(1500);
  match (ip, dns::pihole_seen_within(120)) {
    (Some(ip), Ok(m)) if m.contains_key(&ip) => steps.push(format!("Tower's Pi-hole saw {ip} in the last 2 minutes.")),
    (Some(ip), Ok(_)) => steps.push(format!("Tower's Pi-hole has not seen {ip} yet (it may be using the NUC Pi-hole).")),
    (_, Err(e)) => steps.push(format!("Pi-hole check skipped: {e}")),
    (None, _) => steps.push("Pi-hole check skipped: no IP address found.".into()),
  }
  steps.push("Still to do by hand: in DNS Changer's settings, turn on start at boot.".into());
  Ok(Outcome { ok: true, steps, live_opened: false })
}

#[derive(Serialize)]
pub struct Cleaned { before_mb: Option<u64>, after_mb: Option<u64> }

fn free_mb(id: &str) -> Option<u64> { dns::parse_df(&sh(id, "df -k /data", 10)).map(|k| k / 1024) }

/// Free every app's cache (`pm trim-caches`). Caches only: no app data, no files. Never `pm clear`.
pub fn clean_caches(id: &str, mac_ok: bool) -> Result<Cleaned, String> {
  find_dev(id, mac_ok)?;
  let before_mb = free_mb(id);
  let out = sh(id, "pm trim-caches 999G", 120);
  if out.to_lowercase().contains("error") || out.to_lowercase().contains("exception") {
    return Err(format!("The device refused: {}", out.lines().next().unwrap_or("").trim()));
  }
  sleep(1500);
  Ok(Cleaned { before_mb, after_mb: free_mb(id) })
}

fn top(id: &str) -> String {
  sh(id, "dumpsys activity activities | grep -m1 -E 'topResumedActivity|mResumedActivity|ResumedActivity'", 12)
    .split_whitespace().find(|w| w.contains('/')).unwrap_or("").to_string()
}

/// Open the device's voice assistant on screen (Alexa on Fire TV, Google Assistant/Gemini on Google TV and phones).
/// Tries VOICE_ASSIST (231), ASSIST (219), the VOICE_COMMAND intent, then the ASSIST intent; reports which one changed the screen.
pub fn assistant(id: &str, mac_ok: bool) -> Result<String, String> {
  find_dev(id, mac_ok)?;
  sh(id, "input keyevent KEYCODE_WAKEUP", 6);
  let before = top(id);
  for (what, cmd) in [("the voice-assist key", "input keyevent 231"), ("the assist key", "input keyevent 219"),
                      ("the voice-command screen", "am start -a android.intent.action.VOICE_COMMAND"),
                      ("the assist screen", "am start -a android.intent.action.ASSIST")] {
    sh(id, cmd, 10);
    sleep(1800);
    let after = top(id);
    let focus = sh(id, "dumpsys window | grep -m1 mCurrentFocus", 8).to_lowercase();
    if after != before || ["voice", "assist", "alexa", "katniss", "gemini", "googlequicksearchbox"].iter().any(|k| focus.contains(k)) {
      return Ok(format!("Opened with {what}. Talking to it still needs the remote's or the phone's microphone."));
    }
  }
  Err("None of the four ways (voice-assist key, assist key, voice-command and assist screens) opened an assistant on this device. Use the remote's mic button.".into())
}

/// Send a typed question as a web search (works where the device has an app that takes one).
pub fn ask_text(id: &str, q: &str, mac_ok: bool) -> Result<String, String> {
  find_dev(id, mac_ok)?;
  let clean: String = q.chars().filter(|c| c.is_alphanumeric() || " .,?!-".contains(*c)).collect();
  let clean = clean.trim();
  if clean.is_empty() { return Err("Type a question first.".into()); }
  let out = sh(id, &format!("am start -a android.intent.action.WEB_SEARCH -e query \"{clean}\""), 12);
  if out.contains("Error") || out.contains("unable to resolve") { return Err("This device has no app that takes typed searches.".into()); }
  Ok(format!("Sent \"{clean}\"."))
}

#[derive(Serialize)]
pub struct RestartCheck { name: String, kind: String, wifi: bool, dashcam: bool, recording: bool, why: String }

/// Before a restart: is a dash phone recording? (a file under DCIM changed in the last minute, the newest video in
/// DCIM/Camera still growing, or a camera app in front)
pub fn restart_check(id: &str, mac_ok: bool) -> Result<RestartCheck, String> {
  let d = find_dev(id, mac_ok)?;
  let dash = dns::is_dashcam(&d.id, &d.serial);
  let (mut recording, mut why) = (false, String::new());
  if dash {
    let top = sh(id, "dumpsys activity activities | grep -m1 -E 'topResumedActivity|ResumedActivity'", 12);
    let low = top.to_lowercase();
    if ["camera", "dashcam", "recorder"].iter().any(|k| low.contains(k)) {
      recording = true;
      why = format!("A camera app is in front ({}).", top.split_whitespace().find(|w| w.contains('/')).unwrap_or("").trim());
    }
    let recent = sh(id, "find /sdcard/DCIM -type f -mmin -1 2>/dev/null | head -3", 15);
    if !recent.trim().is_empty() { recording = true; why = format!("A video is still being written: {}", recent.lines().next().unwrap_or("").trim()); }
    let size = || sh(id, "f=$(ls -t /sdcard/DCIM/Camera/* 2>/dev/null | head -1); [ -n \"$f\" ] && stat -c %s \"$f\"", 8);
    let a = size();
    sleep(3000);
    if !a.trim().is_empty() && a.trim() != size().trim() { recording = true; why = "The newest video in DCIM/Camera is still growing.".into(); }
  }
  Ok(RestartCheck { name: dns::friendly(&d.model, d.tv), kind: if d.tv { "tv".into() } else { "phone".into() }, wifi: d.wifi, dashcam: dash, recording, why })
}

#[derive(Serialize)]
pub struct Restarted { back: bool, seconds: u64, note: String }

/// adb reboot, then try to reconnect for up to 3 minutes. Refused while a dash phone records.
pub fn restart(id: &str, mac_ok: bool) -> Result<Restarted, String> {
  let c = restart_check(id, mac_ok)?;
  if c.recording { return Err(format!("Not restarted: {}", c.why)); }
  dns::adb(id, &["reboot"], 20);
  let t0 = Instant::now();
  sleep(20000);
  while t0.elapsed() < Duration::from_secs(180) {
    if c.wifi {
      let mut k = std::process::Command::new(crate::pull::adb());
      k.args(["connect", id]);
      dns::out_for(k, 10);
    }
    if sh(id, "getprop sys.boot_completed", 8).trim() == "1" {
      return Ok(Restarted { back: true, seconds: t0.elapsed().as_secs(), note: "Back on adb.".into() });
    }
    sleep(5000);
  }
  Ok(Restarted { back: false, seconds: t0.elapsed().as_secs(), note: if c.wifi {
    "Not back on adb after 3 minutes. Phones often drop Wi-Fi adb after a restart: plug in the USB cable, or turn Wireless debugging on again.".into()
  } else { "Not back on adb after 3 minutes. Check that it finished starting.".into() } })
}

#[cfg(test)]
mod tests {
  use super::*;
  #[test]
  fn parses_nodes() {
    let x = r#"<hierarchy><node index="0" text="1.1.1.1" resource-id="com.frostnerd.dnschanger:id/dns1" class="android.widget.EditText" package="com.frostnerd.dnschanger" checkable="false" checked="false" bounds="[10,20][110,60]" /></hierarchy>"#;
    let n = parse_ui(x);
    assert_eq!((n[0].rid.as_str(), n[0].text.as_str(), n[0].pkg.as_str(), n[0].center()), ("com.frostnerd.dnschanger:id/dns1", "1.1.1.1", APP, (60, 40)));
  }
}
