//! "Set up LAN DNS": put DNS Changer (frostnerd) on a phone or TV box and open it, plus a live screen (scrcpy), so
//! the owner types the two Pi-hole addresses and presses START himself. The app never changes DNS, never presses
//! START and never deletes anything on a device. Read-only status per device: installed, running (its VPN shows in
//! `dumpsys connectivity`), free space, and (optional) whether Tower's Pi-hole saw the device in the last 10 minutes.
//!
//! The APK is a third-party file, so it lives in app data (~/phone-net-ICKS/apks/dnschanger.apk), never in the repo.
//! Its SHA-256 sits next to it (dnschanger.apk.sha256) and is checked before every install.
use crate::phones::{self, Dev};
use crate::pull;
use serde::Serialize;
use std::collections::HashMap;
use std::fs;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const PKG: &str = "com.frostnerd.dnschanger";
const ACTIVITY: &str = "com.frostnerd.dnschanger/.activities.MainActivity";
/// The copy pulled from the owner's S26 (Play-installed, v1.16.5.11).
const KNOWN_SHA: &str = "48efb5be5fdc2620455cff6a87ffced32c397b05b9ada203a8db7ec98ca8b906";
/// Stop below this much free space on /data.
const MIN_FREE_MB: u64 = 50;

#[derive(Serialize, Clone)]
pub struct DnsDev {
  /// adb id (USB serial or ip:port)
  id: String,
  serial_tail: String,
  name: String,
  model: String,
  /// "tv" or "phone"
  kind: String,
  link: String,
  ip: Option<String>,
  dashcam: bool,
  /// The Mac's main screen: listed, never acted on.
  read_only: bool,
  answered: bool,
  installed: bool,
  running: bool,
  free_mb: Option<u64>,
  /// Android's own storage level: NORMAL, LOW, FULL (empty when it did not say)
  storage_level: String,
}

#[derive(Serialize)]
pub struct Apk {
  present: bool,
  path: String,
  sha256: Option<String>,
  ok: bool,
  note: String,
}

#[derive(Serialize)]
pub struct Setup {
  ok: bool,
  /// What happened, in order, plain words.
  steps: Vec<String>,
}

fn apk_dir() -> PathBuf {
  PathBuf::from(std::env::var("HOME").unwrap_or_default()).join("phone-net-ICKS").join("apks")
}
fn apk_path() -> PathBuf { apk_dir().join("dnschanger.apk") }
fn sha_path() -> PathBuf { apk_dir().join("dnschanger.apk.sha256") }

/// Run a command with a time limit and return its stdout (None on timeout or failure to start).
pub(crate) fn out_for(mut cmd: Command, secs: u64) -> Option<(bool, String)> {
  let mut ch = cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().ok()?;
  let mut so = ch.stdout.take()?;
  let mut se = ch.stderr.take()?;
  let r1 = std::thread::spawn(move || { let mut s = String::new(); let _ = so.read_to_string(&mut s); s });
  let r2 = std::thread::spawn(move || { let mut s = String::new(); let _ = se.read_to_string(&mut s); s });
  let t0 = Instant::now();
  let ok = loop {
    match ch.try_wait() {
      Ok(Some(st)) => break st.success(),
      Ok(None) if t0.elapsed() < Duration::from_secs(secs) => std::thread::sleep(Duration::from_millis(100)),
      _ => { let _ = ch.kill(); let _ = ch.wait(); return None; }
    }
  };
  let mut s = r1.join().unwrap_or_default();
  s.push_str(&r2.join().unwrap_or_default());
  Some((ok, s))
}

pub(crate) fn adb(id: &str, args: &[&str], secs: u64) -> Option<(bool, String)> {
  let mut c = Command::new(pull::adb());
  c.arg("-s").arg(id).args(args);
  out_for(c, secs)
}

fn tail(s: &str) -> String {
  s.chars().rev().take(4).collect::<String>().chars().rev().collect()
}

pub(crate) fn friendly(model: &str, tv: bool) -> String {
  let m = model.trim();
  match m {
    "AFTR" => "Fire TV Cube".into(),
    x if x.starts_with("AFT") => format!("Fire TV ({x})"),
    x if x.starts_with("SM S94") => format!("Galaxy S26 ({x})"),
    x if x.to_lowercase().starts_with("moto") => x.replacen("moto", "Moto", 1),
    "" if tv => "TV box".into(),
    "" => "Phone".into(),
    x => x.to_string(),
  }
}

/// Free KB from `df -k /data` (last line, "Available" column).
pub(crate) fn parse_df(txt: &str) -> Option<u64> {
  txt.lines().filter(|l| l.starts_with('/')).last()?.split_whitespace().nth(3)?.parse().ok()
}

fn probe(d: &Dev, dash: bool) -> DnsDev {
  // One shell call per device, read-only, with markers so one slow part does not hide the others.
  let script = format!(
    "echo @DF; df -k /data 2>/dev/null; echo @LVL; dumpsys devicestoragemonitor 2>/dev/null | grep -m1 'level='; \
     echo @PKG; pm path {PKG} 2>/dev/null; echo @VPN; if [ \"$(ps -A 2>/dev/null | grep -c '[f]rostnerd')\" -gt 0 ] && [ \"$(dumpsys connectivity 2>/dev/null | grep -cE 'NetworkAgentInfo.*VPN|Transports: VPN')\" -gt 0 ]; then echo 1; else echo 0; fi; \
     echo @IP; ip -4 addr 2>/dev/null | grep 'inet ' | grep -v 127.0.0.1 | head -1; echo @END");
  let got = adb(&d.id, &["shell", &script], 12);
  let txt = got.map(|g| g.1).unwrap_or_default();
  let part = |tag: &str| -> String {
    txt.split_once(&format!("@{tag}")).map(|(_, r)| r.split_once('@').map(|x| x.0).unwrap_or(r).trim().to_string()).unwrap_or_default()
  };
  let answered = txt.contains("@END");
  let ip = if d.wifi { d.id.split(':').next().map(str::to_string) } else {
    part("IP").split_whitespace().nth(1).and_then(|a| a.split('/').next()).map(str::to_string)
  };
  DnsDev {
    id: d.id.clone(),
    serial_tail: tail(&d.serial),
    name: friendly(&d.model, d.tv),
    model: d.model.clone(),
    kind: if d.tv { "tv".into() } else { "phone".into() },
    link: if d.wifi { "Wi-Fi".into() } else { "USB".into() },
    ip,
    dashcam: dash,
    read_only: mac_screen(&d.id, &d.serial),
    answered,
    installed: part("PKG").contains("package:"),
    running: part("VPN").lines().next().and_then(|n| n.trim().parse::<u64>().ok()).unwrap_or(0) > 0,
    free_mb: parse_df(&part("DF")).map(|kb| kb / 1024),
    storage_level: part("LVL").split("level=").nth(1).and_then(|r| r.split_whitespace().next()).unwrap_or("").to_string(),
  }
}

/// The TV that is the Mac's main screen (ids in crate::lan). The app never installs on it, never sends it input and never
/// opens it in a live view; it is listed read-only.
pub(crate) fn mac_screen(id: &str, serial: &str) -> bool {
  crate::lan::mac_screen_ids().iter().any(|x| serial == *x || id.split(':').next() == Some(*x))
}

pub(crate) fn is_dashcam(id: &str, serial: &str) -> bool {
  crate::lan::dashcam_ids().iter().any(|x| serial == *x || id.split(':').next() == Some(*x))
}

/// Every phone and TV box on adb (one row per device: USB first when it is on both), probed in parallel.
pub fn status() -> Vec<DnsDev> {
  let mut devs = phones::all_devices();
  devs.sort_by(|a, b| a.wifi.cmp(&b.wifi));
  let mut seen = std::collections::HashSet::new();
  devs.retain(|d| seen.insert(d.serial.clone()));
  let hs: Vec<_> = devs.into_iter().map(|d| std::thread::spawn(move || {
    let dash = crate::lan::dashcam_ids().iter().any(|x| d.serial == *x || d.id.split(':').next() == Some(*x));
    probe(&d, dash)
  })).collect();
  let mut v: Vec<DnsDev> = hs.into_iter().filter_map(|h| h.join().ok()).collect();
  v.sort_by(|a, b| a.kind.cmp(&b.kind).then(a.name.cmp(&b.name)));
  v
}

fn sha256(p: &PathBuf) -> Option<String> {
  let mut c = Command::new("/usr/bin/shasum");
  c.args(["-a", "256"]).arg(p);
  let (ok, s) = out_for(c, 30)?;
  if !ok { return None; }
  s.split_whitespace().next().map(str::to_string)
}

fn recorded_sha() -> Option<String> {
  fs::read_to_string(sha_path()).ok()?.split_whitespace().next().map(|s| s.to_lowercase())
}

pub fn apk() -> Apk {
  let p = apk_path();
  if !p.exists() {
    return Apk { present: false, path: p.display().to_string(), sha256: None, ok: false,
      note: "The DNS Changer install file is not on this computer yet.".into() };
  }
  let got = sha256(&p);
  let want = recorded_sha().unwrap_or_else(|| KNOWN_SHA.to_string());
  let ok = got.as_deref() == Some(want.as_str());
  Apk { present: true, path: p.display().to_string(), sha256: got, ok,
    note: if ok { "Install file checked: its fingerprint matches.".into() }
          else { "The install file's fingerprint does not match the one on record. It will not be installed.".into() } }
}

/// Copy DNS Changer's install file from a device that already has it (pm path, then adb pull), and record its SHA-256.
pub fn pull_apk(id: &str) -> Result<String, String> {
  let (_, out) = adb(id, &["shell", "pm", "path", PKG], 10).ok_or("The device did not answer.")?;
  let paths: Vec<&str> = out.lines().filter_map(|l| l.trim().strip_prefix("package:")).collect();
  let src = match paths.as_slice() {
    [] => return Err("DNS Changer is not installed on that device.".into()),
    [one] => *one,
    _ => return Err("On that device DNS Changer is split into several files, so it cannot be copied as one.".into()),
  };
  fs::create_dir_all(apk_dir()).map_err(|e| e.to_string())?;
  let part = apk_dir().join("dnschanger.apk.part");
  let (ok, msg) = {
    let mut c = Command::new(pull::adb());
    c.arg("-s").arg(id).args(["pull", src]).arg(&part);
    out_for(c, 120).ok_or("Copying took longer than 2 minutes.")?
  };
  if !ok { let _ = fs::remove_file(&part); return Err(format!("Copy failed: {}", msg.trim())); }
  let sha = sha256(&part).ok_or("Could not read the copied file's fingerprint.")?;
  let ver = adb(id, &["shell", &format!("dumpsys package {PKG} | grep -m1 versionName")], 10)
    .map(|g| g.1.trim().replace("versionName=", "")).unwrap_or_default();
  fs::rename(&part, apk_path()).map_err(|e| e.to_string())?;
  let mut f = fs::File::create(sha_path()).map_err(|e| e.to_string())?;
  writeln!(f, "{sha}  dnschanger.apk").map_err(|e| e.to_string())?;
  let _ = fs::write(apk_dir().join("dnschanger.apk.txt"), format!("{PKG} {ver}\nfrom adb device {id} ({src})\nsha256 {sha}\n"));
  Ok(format!("Copied DNS Changer {ver} from that device. Fingerprint {}… recorded.", &sha[..16]))
}

/// The space check: under 50 MB always stops; Android's own LOW/FULL level stops an install (not when it is already
/// installed, since then nothing is written). Nothing is ever deleted to make room.
fn space_stop(name: &str, free: u64, level: &str, installed: bool) -> Option<String> {
  if free < MIN_FREE_MB {
    return Some(format!("Stopped: {name} has only {free} MB free. It needs at least {MIN_FREE_MB} MB. Nothing was installed and nothing was deleted. Free some space on it first."));
  }
  if !installed && matches!(level, "LOW" | "FULL") {
    return Some(format!("Stopped: {name} has {free} MB free and Android itself says its storage is {}. Installing now could fail or crowd out recording. Nothing was installed and nothing was deleted. Free some space on it first.", level.to_lowercase()));
  }
  None
}

/// Free space check, install if missing (hash checked first), open DNS Changer, open the live screen.
pub fn setup(id: &str, mac_ok: bool) -> Result<Setup, String> {
  let devs = phones::all_devices();
  let d = devs.iter().find(|d| d.id == id).ok_or("That device is no longer connected.")?;
  if mac_screen(&d.id, &d.serial) && !mac_ok { return Err("This TV is the Mac's main screen. Confirm first: the app asks before it touches it.".into()); }
  let dash = crate::lan::dashcam_ids().iter().any(|x| d.serial == *x || d.id.split(':').next() == Some(*x));
  let s = probe(d, dash);
  if !s.answered { return Err("The device did not answer within 12 seconds. Check that it is awake.".into()); }
  let name = s.name.clone();
  let mut steps = vec![];
  let free = s.free_mb.unwrap_or(0);
  if let Some(stop) = space_stop(&name, free, &s.storage_level, s.installed) {
    return Ok(Setup { ok: false, steps: vec![stop] });
  }
  steps.push(format!("Free space: {free} MB."));
  if !s.installed {
    let a = apk();
    if !a.present { return Err("NO_APK".into()); }
    if !a.ok { return Err(a.note); }
    // Show the screen first: a TV may ask "Install anyway?" (Play Protect) and the install waits for that answer.
    let _ = phones::live_view_id(id, &format!("DNS setup · {name}"));
    steps.push("Opened the live screen. If it asks about Play Protect, choose Install anyway.".into());
    let r = adb(id, &["install", "-r", &a.path], 150);
    match r {
      None => return Ok(Setup { ok: false, steps: { steps.push(
        "The install did not finish in 2.5 minutes. Look at the live screen for a question, answer it, then press Set up LAN DNS again.".into()); steps } }),
      Some((ok, out)) if !ok || !out.contains("Success") => return Ok(Setup { ok: false, steps: { steps.push(
        format!("The install did not work: {}", out.lines().last().unwrap_or("").trim())); steps } }),
      _ => steps.push("Installed DNS Changer.".into()),
    }
  } else {
    steps.push("DNS Changer is already installed.".into());
  }
  let started = adb(id, &["shell", "am", "start", "-n", ACTIVITY], 15);
  match started {
    Some((true, o)) if !o.contains("Error") => steps.push("Opened DNS Changer on the device.".into()),
    Some((_, o)) => steps.push(format!("Could not open DNS Changer: {}", o.lines().last().unwrap_or("").trim())),
    None => steps.push("Opening DNS Changer took too long.".into()),
  }
  if s.installed {
    phones::live_view_id(id, &format!("DNS setup · {name}"))?;
    steps.push("Opened the live screen.".into());
  }
  if s.running { steps.push("It is already running. Check the two addresses on the screen.".into()); }
  Ok(Setup { ok: true, steps })
}

/// Read-only: which client IPs Tower's Pi-hole answered in the last 10 minutes (query count per IP).
pub fn pihole_seen() -> Result<HashMap<String, u64>, String> { pihole_seen_within(600) }

pub(crate) fn pihole_seen_within(secs: u64) -> Result<HashMap<String, u64>, String> {
  let sql = format!("SELECT client, COUNT(*) FROM queries WHERE timestamp > strftime('%s','now')-{secs} GROUP BY client;\n");
  let mut c = Command::new("/usr/bin/ssh");
  c.args(["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "tower",
          "docker exec -i pihole pihole-FTL sqlite3 /etc/pihole/pihole-FTL.db"]);
  let mut ch = c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().map_err(|e| e.to_string())?;
  let mut se = ch.stderr.take().ok_or("no stderr")?;
  let er = std::thread::spawn(move || { let mut s = String::new(); let _ = se.read_to_string(&mut s); s });
  ch.stdin.take().ok_or("no stdin")?.write_all(sql.as_bytes()).map_err(|e| e.to_string())?;
  let mut so = ch.stdout.take().ok_or("no stdout")?;
  let r = std::thread::spawn(move || { let mut s = String::new(); let _ = so.read_to_string(&mut s); s });
  let t0 = Instant::now();
  loop {
    match ch.try_wait() {
      Ok(Some(st)) if st.success() => break,
      Ok(Some(_)) => {
        let why = er.join().unwrap_or_default();
        return Err(format!("Tower's Pi-hole did not answer ({}).", why.lines().last().unwrap_or("no reason given").trim()));
      }
      Ok(None) if t0.elapsed() < Duration::from_secs(15) => std::thread::sleep(Duration::from_millis(100)),
      _ => { let _ = ch.kill(); let _ = ch.wait(); return Err("Tower's Pi-hole took longer than 15 seconds.".into()); }
    }
  }
  let txt = r.join().unwrap_or_default();
  Ok(txt.lines().filter_map(|l| { let (a, b) = l.split_once('|')?; Some((a.trim().to_string(), b.trim().parse().ok()?)) }).collect())
}

pub fn live(id: &str, title: &str, mac_ok: bool) -> Result<(), String> {
  let devs = phones::all_devices();
  let d = devs.iter().find(|d| d.id == id).ok_or("That device is no longer connected.")?;
  if mac_screen(&d.id, &d.serial) && !mac_ok { return Err("This TV is the Mac's main screen. Confirm first: the app asks before it touches it.".into()); }
  phones::live_view_id(id, title)
}

#[cfg(test)]
mod tests {
  use super::*;
  #[test]
  fn df_last_line() {
    let t = "Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/dm-71 111851488 111182672    131948 100% /storage/emulated/0/Android/obb\n";
    assert_eq!(parse_df(t), Some(131948));
  }
  /// Read-only check against the devices on adb right now: `cargo test live_status -- --ignored --nocapture`.
  #[test]
  #[ignore]
  fn live_status() {
    for d in status() { println!("{}", serde_json::to_string(&d).unwrap()); }
    println!("apk: {}", serde_json::to_string(&apk()).unwrap());
    println!("pihole: {:?}", pihole_seen());
  }
  #[test]
  fn space_check() {
    // The rear dash Moto as it was at 09:50 on 11/26: 128 MB free, Android level LOW, not installed.
    assert!(space_stop("Moto", 128, "LOW", false).unwrap().starts_with("Stopped"));
    assert!(space_stop("Moto", 12, "FULL", true).unwrap().contains("only 12 MB"));
    assert!(space_stop("Moto", 128, "LOW", true).is_none());
    assert!(space_stop("S26", 88622, "NORMAL", false).is_none());
  }
  #[test]
  fn mac_screen_is_guarded() {
    assert!(mac_screen("192.0.2.59:5555", "x"));
    assert!(mac_screen("ABC", "TV-SERIAL-TEST"));
    assert!(!mac_screen("192.0.2.191:5555", "PHONE-TEST"));
  }
  #[test]
  fn names() {
    assert_eq!(friendly("AFTR", true), "Fire TV Cube");
    assert_eq!(friendly("moto g power (2026)", false), "Moto g power (2026)");
  }
}
