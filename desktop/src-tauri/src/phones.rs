//! Main screen: one card per phone. Reads the same PULL_LOG.txt lines the phone's own status page reads
//! ("new files k/t", "bytes a/b", "phase1 done · SAFE TO UNPLUG" / "· NOT COMPLETE"), so the card never says
//! "safe" before the pull script does. Also: a small screenshot of the phone (on request, light), and scrcpy as
//! its own window for a live view.
use crate::pull;
use serde::Serialize;
use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime};

/// R.O.A.D. S.A.G.E. dash phones (serials and Wi-Fi addresses). They are dash cams: never screenshot them by
/// themselves; only when the owner clicks.

#[derive(Serialize)]
pub struct Card {
  key: String,
  title: String,
  model: Option<String>,
  serial: String,
  serial_tail: String,
  connected: bool,
  /// "USB", "Wi-Fi" or "" (not connected)
  link: String,
  dashcam: bool,
  listed: bool,
  /// copying | safe | retry | waiting | stopped | offline | new
  state: String,
  files_done: u64,
  files_total: u64,
  bytes_done: u64,
  bytes_total: u64,
  /// Last finished backup: "YYYY-MM-DD HH:MM", files copied, bytes copied.
  last_when: Option<String>,
  last_files: Option<u64>,
  last_bytes: Option<u64>,
  last_complete: bool,
  backups: u64,
  age_hours: Option<f64>,
}

pub(crate) struct Dev {
  pub(crate) id: String,
  pub(crate) serial: String,
  pub(crate) model: String,
  pub(crate) wifi: bool,
  /// TV box / streaming stick (ro.build.characteristics has "tv").
  pub(crate) tv: bool,
}

/// transport id -> (real serial, is a TV box). getprop is asked once per transport, so polling stays light.
static IDS: Mutex<Option<HashMap<String, (String, bool)>>> = Mutex::new(None);

fn getprop(id: &str, prop: &str) -> String {
  Command::new(pull::adb())
    .args(["-s", id, "shell", "getprop", prop])
    .output()
    .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
    .unwrap_or_default()
}

/// Owner-editable overrides for devices the automatic check gets wrong: ~/phone-net-ICKS/device_kinds.json,
/// {"<serial or IP>": "phone" | "streamer"}. Automatic: ro.build.characteristics has "tv", the leanback feature, or a
/// Fire TV model (AFTx).
pub(crate) fn kinds_path() -> std::path::PathBuf {
  std::path::PathBuf::from(std::env::var("HOME").unwrap_or_default()).join("phone-net-ICKS").join("device_kinds.json")
}
fn kinds_map() -> HashMap<String, String> {
  fs::read_to_string(kinds_path()).ok().and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default()
}

/// Phones only (the backup cards and the Scan list leave TV boxes out).
pub(crate) fn devices() -> Vec<Dev> {
  all_devices().into_iter().filter(|d| !d.tv).collect()
}

/// Every adb device that is ready: phones and TV boxes.
pub(crate) fn all_devices() -> Vec<Dev> {
  let out = Command::new(pull::adb()).args(["devices", "-l"]).output()
    .map(|o| String::from_utf8_lossy(&o.stdout).to_string()).unwrap_or_default();
  let kinds = kinds_map();
  let mut ids = IDS.lock().unwrap();
  let cache = ids.get_or_insert_with(HashMap::new);
  let mut v = vec![];
  for l in out.lines().skip(1).filter(|l| l.contains(" device ")) {
    let Some(id) = l.split_whitespace().next().map(str::to_string) else { continue };
    let model = l.split_whitespace().find_map(|w| w.strip_prefix("model:")).unwrap_or("phone").replace('_', " ")
      .split_whitespace().collect::<Vec<_>>().join(" ");
    let wifi = id.contains(':');
    // A Wi-Fi link's real serial comes from getprop. A failed ask (locked phone, link just coming up) is NOT
    // cached, or the phone would stay listed twice (USB card + a stray "192.168.x.x:5555" card) until restart.
    let (serial, tv) = match cache.get(&id) {
      Some(hit) => hit.clone(),
      None => {
        let s = if wifi { getprop(&id, "ro.serialno") } else { id.clone() };
        let tv = getprop(&id, "ro.build.characteristics").contains("tv")
          || model.to_uppercase().starts_with("AFT")
          || Command::new(pull::adb()).args(["-s", &id, "shell", "pm", "list", "features"]).output()
               .map(|o| String::from_utf8_lossy(&o.stdout).contains("android.software.leanback")).unwrap_or(false);
        let got = (if s.is_empty() { id.clone() } else { s.clone() }, tv);
        if !s.is_empty() { cache.insert(id.clone(), got.clone()); }
        got
      }
    };
    let tv = match kinds.get(&serial).or_else(|| kinds.get(id.split(':').next().unwrap_or(""))).map(String::as_str) {
      Some("phone") => false,
      Some("streamer") | Some("tv") => true,
      _ => tv,
    };
    v.push(Dev { id, serial, model, wifi, tv });
  }
  v
}

fn tail(s: &str) -> String {
  s.chars().rev().take(4).collect::<String>().chars().rev().collect()
}

fn is_dashcam(serial: &str, ids: &[&Dev]) -> bool {
  let cams = crate::lan::dashcam_ids();
  cams.contains(&serial) || ids.iter().any(|d| cams.iter().any(|x| d.id.split(':').next() == Some(*x)))
}

#[derive(Default)]
struct Log {
  files: (u64, u64),
  bytes: (u64, u64),
  done: bool,
  safe: bool,
  copied: Option<u64>,
}

fn pair(l: &str, tag: &str) -> Option<(u64, u64)> {
  let (_, r) = l.split_once(tag)?;
  let (a, b) = r.trim().split_once('/')?;
  Some((a.trim().parse().ok()?, b.split_whitespace().next()?.parse().ok()?))
}

fn read_log(folder: &Path) -> Option<Log> {
  let txt = fs::read_to_string(folder.join("PULL_LOG.txt")).ok()?;
  let mut g = Log::default();
  for l in txt.lines() {
    if let Some(p) = pair(l, " new files ") { g.files = p; }
    if let Some(p) = pair(l, " bytes ") { g.bytes = p; }
    if l.contains("phase1 done") {
      g.done = true;
      g.safe = l.contains("SAFE TO UNPLUG");
      g.copied = l.split_once(" new files of ").and_then(|(a, _)| a.split_whitespace().last()?.parse().ok());
    }
  }
  Some(g)
}

fn mtime_age(p: &Path) -> Option<f64> {
  let t = fs::metadata(p).ok()?.modified().ok()?;
  Some(SystemTime::now().duration_since(t).ok()?.as_secs_f64())
}

pub fn cards() -> Result<Vec<Card>, String> {
  let devs = devices();
  let list = pull::load().unwrap_or_default();
  let mut out = vec![];
  for c in &list {
    let mine: Vec<&Dev> = devs.iter().filter(|d| d.serial == c.serial).collect();
    let connected = !mine.is_empty();
    let fs_ = pull::folders(&c.dest_prefix);
    let finished: Vec<_> = fs_.iter().filter(|f| f.join("custody_log.txt").exists()).collect();
    let last = finished.last().copied();
    let run = fs_.last().filter(|f| pull::running(f));
    let lg = last.and_then(|f| read_log(f));
    let mut card = Card {
      key: c.id.clone(),
      title: c.name.split(" · ").next().unwrap_or(&c.name).trim().to_string(),
      model: mine.first().map(|d| d.model.clone()),
      serial: c.serial.clone(),
      serial_tail: tail(&c.serial),
      connected,
      link: if mine.iter().any(|d| !d.wifi) { "USB".into() } else if connected { "Wi-Fi".into() } else { String::new() },
      dashcam: is_dashcam(&c.serial, &mine),
      listed: true,
      state: String::new(),
      files_done: 0, files_total: 0, bytes_done: 0, bytes_total: 0,
      last_when: last.and_then(|f| pull::since_of(f)),
      last_files: lg.as_ref().map(|g| g.copied.unwrap_or(g.files.0)),
      last_bytes: lg.as_ref().map(|g| g.bytes.0),
      last_complete: lg.as_ref().map(|g| g.safe).unwrap_or(false),
      backups: finished.len() as u64,
      age_hours: last.and_then(|f| pull::age_hours(f)),
    };
    card.state = if let Some(r) = run {
      let g = read_log(r).unwrap_or_default();
      (card.files_done, card.files_total, card.bytes_done, card.bytes_total) = (g.files.0, g.files.1, g.bytes.0, g.bytes.1);
      let fresh = mtime_age(&r.join("PULL_LOG.txt")).map(|s| s < 180.0).unwrap_or(false);
      if connected || fresh { "copying" } else { "stopped" }
    } else if lg.as_ref().map(|g| g.done && !g.safe).unwrap_or(false) {
      if let Some(g) = &lg { (card.files_done, card.files_total, card.bytes_done, card.bytes_total) = (g.files.0, g.files.1, g.bytes.0, g.bytes.1); }
      "retry"
    } else if connected && card.age_hours.map(|h| h < 3.0).unwrap_or(false) {
      if let Some(g) = &lg { (card.files_done, card.files_total, card.bytes_done, card.bytes_total) = (g.files.1, g.files.1, g.bytes.1, g.bytes.1); }
      "safe"
    } else if connected {
      "waiting"
    } else {
      "offline"
    }.into();
    out.push(card);
  }
  // Phones that are connected but not in the pull list yet.
  let mut extra: Vec<&Dev> = devs.iter().filter(|d| !list.iter().any(|c| c.serial == d.serial)).collect();
  extra.sort_by(|a, b| a.wifi.cmp(&b.wifi));
  let mut seen = std::collections::HashSet::new();
  for d in extra {
    if !seen.insert(d.serial.clone()) { continue; }
    let mine: Vec<&Dev> = devs.iter().filter(|x| x.serial == d.serial).collect();
    out.push(Card {
      key: d.serial.clone(), title: d.model.clone(), model: Some(d.model.clone()), serial: d.serial.clone(),
      serial_tail: tail(&d.serial), connected: true, link: if d.wifi { "Wi-Fi".into() } else { "USB".into() },
      dashcam: is_dashcam(&d.serial, &mine), listed: false, state: "new".into(),
      files_done: 0, files_total: 0, bytes_done: 0, bytes_total: 0,
      last_when: None, last_files: None, last_bytes: None, last_complete: false, backups: 0, age_hours: None,
    });
  }
  Ok(out)
}

/// The adb id to talk to a phone: USB first, then Wi-Fi.
fn transport(serial: &str) -> Result<(String, bool), String> {
  let devs = all_devices();
  let mine: Vec<&Dev> = devs.iter().filter(|d| d.serial == serial).collect();
  let d = mine.iter().find(|d| !d.wifi).or(mine.first()).ok_or("This phone is not connected.")?;
  Ok((d.id.clone(), is_dashcam(serial, &mine)))
}

pub(crate) fn b64(data: &[u8]) -> String {
  const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  let mut s = String::with_capacity(data.len() * 4 / 3 + 4);
  for ch in data.chunks(3) {
    let n = (ch[0] as u32) << 16 | (*ch.get(1).unwrap_or(&0) as u32) << 8 | *ch.get(2).unwrap_or(&0) as u32;
    for i in 0..4 {
      if i <= ch.len() { s.push(A[(n >> (18 - 6 * i) & 63) as usize] as char) } else { s.push('=') }
    }
  }
  s
}

/// Run a command with a time limit; true when it finished in time with exit 0.
pub(crate) fn run_for(mut cmd: Command, secs: u64) -> bool {
  let Ok(mut ch) = cmd.stdin(Stdio::null()).stderr(Stdio::null()).spawn() else { return false };
  let t0 = Instant::now();
  loop {
    match ch.try_wait() {
      Ok(Some(st)) => return st.success(),
      Ok(None) if t0.elapsed() < Duration::from_secs(secs) => std::thread::sleep(Duration::from_millis(100)),
      _ => { let _ = ch.kill(); let _ = ch.wait(); return false; }
    }
  }
}

/// One small JPEG of the phone's screen as a data: URL. Dash phones only when `asked` (the owner clicked).
pub fn screenshot(serial: &str, asked: bool) -> Result<String, String> {
  let (id, dash) = transport(serial)?;
  if dash && !asked {
    return Err("dash cam: click to see its screen".into());
  }
  let dir = std::env::temp_dir();
  let png = dir.join(format!("icks_screen_{}.png", tail(serial)));
  let jpg = dir.join(format!("icks_screen_{}.jpg", tail(serial)));
  let f = fs::File::create(&png).map_err(|e| e.to_string())?;
  let mut cmd = Command::new(pull::adb());
  cmd.args(["-s", &id, "exec-out", "screencap", "-p"]).stdout(f);
  if !run_for(cmd, 8) {
    return Err("The phone did not answer.".into());
  }
  let mut s = Command::new("/usr/bin/sips");
  s.args(["-Z", "640", "-s", "format", "jpeg", "-s", "formatOptions", "70"]).arg(&png).arg("--out").arg(&jpg).stdout(Stdio::null());
  if !run_for(s, 8) {
    return Err("Could not shrink the screenshot.".into());
  }
  let data = fs::read(&jpg).map_err(|e| e.to_string())?;
  let _ = fs::remove_file(&png);
  let _ = fs::remove_file(&jpg);
  Ok(format!("data:image/jpeg;base64,{}", b64(&data)))
}

/// scrcpy in its own window (a live view the app window cannot embed).
pub fn live_view(serial: &str, title: &str) -> Result<(), String> {
  let (id, _) = transport(serial)?;
  live_view_id(&id, title)
}

/// scrcpy for one adb id (phone or TV box).
pub(crate) fn live_view_id(id: &str, title: &str) -> Result<(), String> {
  let bin = ["/opt/homebrew/bin/scrcpy", "/usr/local/bin/scrcpy"].into_iter().find(|p| Path::new(p).exists())
    .ok_or("scrcpy is not installed (brew install scrcpy).")?;
  let child = Command::new(bin)
    .args(["-s", id, "--no-audio", "--max-size=1280", "--window-title", title])
    .env("ADB", pull::adb())
    .env("PATH", format!("/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:{}", std::env::var("PATH").unwrap_or_default()))
    .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
    .spawn().map_err(|e| e.to_string())?;
  // When this window closes, the thumbnail watcher takes one fresh picture of the device.
  crate::thumbs::watch_live(id, child);
  Ok(())
}

#[cfg(test)]
mod tests {
  use super::*;
  #[test]
  fn base64_matches() {
    assert_eq!(b64(b"Man"), "TWFu");
    assert_eq!(b64(b"Ma"), "TWE=");
    assert_eq!(b64(b"M"), "TQ==");
  }
  #[test]
  fn reads_done_lines() {
    let d = std::env::temp_dir().join("pnick_phones_test");
    let _ = fs::create_dir_all(&d);
    fs::write(d.join("PULL_LOG.txt"), "t new files 17/40\nt bytes 1100/1300\nt phase1 done · NOT COMPLETE, KEEP PLUGGED IN: 2 file(s) failed, 38 new files of 40 changed since x\n").unwrap();
    let g = read_log(&d).unwrap();
    assert_eq!((g.files, g.bytes, g.done, g.safe, g.copied), ((17, 40), (1100, 1300), true, false, Some(38)));
  }
}
