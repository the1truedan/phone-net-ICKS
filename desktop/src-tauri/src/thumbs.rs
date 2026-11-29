//! Last-known-screen pictures for the Devices page. Local only: ~/phone-net-ICKS/thumbs/ (never synced or uploaded).
//! A gentle background watcher takes one small screenshot per device every 4 minutes, only while the device is awake
//! and its switch is on, and one more when a live view (scrcpy) window closes.
//! Never: the Mac's screen TV (.59, it shows the Mac's desktop), dash cams and the S26 unless the owner turns them on.
use crate::{dns, phones};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const EVERY: u64 = 240;
/// Off by default: the owner's main phone (S26) shows private things.
const S26_MODEL: &str = "SM S948U";

pub(crate) fn dir() -> PathBuf {
  PathBuf::from(std::env::var("HOME").unwrap_or_default()).join("phone-net-ICKS").join("thumbs")
}

pub(crate) fn key(serial: &str) -> String {
  serial.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '_' }).collect()
}

#[derive(Serialize, Deserialize, Clone, Default)]
pub struct Meta {
  pub key: String,
  pub id: String,
  pub name: String,
  pub kind: String,
  pub serial_tail: String,
  /// unix seconds of the picture
  pub shot: u64,
  /// unix seconds the device was last seen on adb
  pub seen: u64,
}

fn now() -> u64 { SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0) }

fn switches() -> HashMap<String, bool> {
  fs::read_to_string(dir().join("switches.json")).ok().and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default()
}

/// Is the screenshot switch on for this device? Default: on, except the S26, dash cams and the Mac's screen TV.
pub fn enabled(d: &phones::Dev) -> bool {
  if dns::mac_screen(&d.id, &d.serial) { return false; }
  if let Some(v) = switches().get(&key(&d.serial)) { return *v; }
  !(d.model == S26_MODEL || dns::is_dashcam(&d.id, &d.serial))
}

pub fn set_enabled(serial_key: &str, on: bool) -> Result<(), String> {
  let mut m = switches();
  m.insert(serial_key.to_string(), on);
  fs::create_dir_all(dir()).map_err(|e| e.to_string())?;
  fs::write(dir().join("switches.json"), serde_json::to_string_pretty(&m).unwrap_or_default()).map_err(|e| e.to_string())
}

pub fn meta(k: &str) -> Option<Meta> {
  fs::read_to_string(dir().join(format!("{k}.json"))).ok().and_then(|t| serde_json::from_str(&t).ok())
}

fn save_meta(m: &Meta) {
  let _ = fs::create_dir_all(dir());
  let _ = fs::write(dir().join(format!("{}.json", m.key)), serde_json::to_string(m).unwrap_or_default());
}

/// Every device that ever had a picture or was seen (for the greyed-out "last seen" cards).
pub fn all_meta() -> Vec<Meta> {
  let Ok(rd) = fs::read_dir(dir()) else { return vec![] };
  rd.filter_map(|e| e.ok()).filter(|e| e.path().extension().map(|x| x == "json").unwrap_or(false))
    .filter(|e| e.file_name() != "switches.json")
    .filter_map(|e| fs::read_to_string(e.path()).ok().and_then(|t| serde_json::from_str::<Meta>(&t).ok())).collect()
}

/// The picture as a data: URL.
pub fn data(k: &str) -> Result<String, String> {
  let b = fs::read(dir().join(format!("{}.jpg", key(k)))).map_err(|_| "no picture yet".to_string())?;
  Ok(format!("data:image/jpeg;base64,{}", phones::b64(&b)))
}

fn awake(id: &str) -> bool {
  dns::adb(id, &["shell", "dumpsys power | grep -m1 mWakefulness="], 10).map(|g| g.1.contains("Awake")).unwrap_or(false)
}

/// Record that a device is on adb now (name, kind, last seen), without a picture.
pub fn note_seen(d: &phones::Dev) {
  let k = key(&d.serial);
  let mut m = meta(&k).unwrap_or_default();
  m.key = k; m.id = d.id.clone(); m.name = dns::friendly(&d.model, d.tv);
  m.kind = if d.tv { "tv".into() } else { "phone".into() };
  m.serial_tail = d.serial.chars().rev().take(4).collect::<String>().chars().rev().collect();
  m.seen = now();
  save_meta(&m);
}

/// One small picture of the screen. Refuses when the switch is off or the device is asleep.
pub fn capture(d: &phones::Dev) -> Result<(), String> {
  if !enabled(d) { return Err("screenshots are off for this device".into()); }
  if !awake(&d.id) { return Err("asleep".into()); }
  let k = key(&d.serial);
  fs::create_dir_all(dir()).map_err(|e| e.to_string())?;
  let png = std::env::temp_dir().join(format!("icks_thumb_{k}.png"));
  let f = fs::File::create(&png).map_err(|e| e.to_string())?;
  let mut c = Command::new(crate::pull::adb());
  c.args(["-s", &d.id, "exec-out", "screencap", "-p"]).stdout(f);
  if !phones::run_for(c, 10) { let _ = fs::remove_file(&png); return Err("no answer".into()); }
  let jpg = dir().join(format!("{k}.jpg"));
  let mut s = Command::new("/usr/bin/sips");
  s.args(["-Z", "480", "-s", "format", "jpeg", "-s", "formatOptions", "65"]).arg(&png).arg("--out").arg(&jpg).stdout(Stdio::null());
  let ok = phones::run_for(s, 10);
  let _ = fs::remove_file(&png);
  if !ok { return Err("could not shrink".into()); }
  note_seen(d);
  let mut m = meta(&k).unwrap_or_default();
  m.shot = now();
  save_meta(&m);
  Ok(())
}

static LIVE: Mutex<Vec<(String, Child)>> = Mutex::new(vec![]);

/// Remember a scrcpy window; when it closes, take one picture.
pub fn watch_live(id: &str, child: Child) {
  LIVE.lock().unwrap().push((id.to_string(), child));
}

/// Background loop: closed live views every 5 s, the 4-minute pictures every minute.
pub fn watch() {
  let mut last_round = Instant::now() - Duration::from_secs(3600);
  loop {
    let closed: Vec<String> = {
      let mut v = LIVE.lock().unwrap();
      let mut out = vec![];
      v.retain_mut(|(id, ch)| match ch.try_wait() { Ok(Some(_)) | Err(_) => { out.push(id.clone()); false } _ => true });
      out
    };
    if !closed.is_empty() {
      let devs = phones::all_devices();
      for id in closed {
        if let Some(d) = devs.iter().find(|d| d.id == id) { let _ = capture(d); }
      }
    }
    if last_round.elapsed() >= Duration::from_secs(60) {
      last_round = Instant::now();
      let mut devs = phones::all_devices();
      devs.sort_by(|a, b| a.wifi.cmp(&b.wifi));
      let mut seen = std::collections::HashSet::new();
      devs.retain(|d| seen.insert(d.serial.clone()));
      for d in &devs {
        note_seen(d);
        let due = meta(&key(&d.serial)).map(|m| now().saturating_sub(m.shot) >= EVERY).unwrap_or(true);
        if due { let _ = capture(d); }
      }
    }
    std::thread::sleep(Duration::from_secs(5));
  }
}

#[cfg(test)]
mod tests {
  use super::*;
  fn dev(id: &str, serial: &str, model: &str) -> phones::Dev { phones::Dev { id: id.into(), serial: serial.into(), model: model.into(), wifi: true, tv: false } }
  #[test]
  fn defaults() {
    assert!(!enabled(&dev("192.0.2.59:5555", "TV-SERIAL-TEST", "Smart TV")));
    assert!(!enabled(&dev("192.0.2.52:5555", "XYZ", "SM S948U")));
    assert!(!enabled(&dev("192.0.2.86:5555", "DASHCAM-TEST-2", "moto g power 2026")));
  }
}
