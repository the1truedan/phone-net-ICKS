//! Devices page: an inventory of every phone and TV box on adb (model, OS version, IP, free space, user apps, DNS
//! Changer state) and "Back up config": settings, app list, home-screen app, screensaver and the user apps' install
//! files, saved per device with a timestamp under ~/phone-net-ICKS-backups/<device>/<time>/.
//! Read-only on every device: the only thing it does is read and copy files off. App data cannot be copied without
//! root, so it is not.
use crate::dns;
use crate::phones::{self, Dev};
use serde::Serialize;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;

/// Skip install files bigger than this.
const MAX_APK: u64 = 200 * 1024 * 1024;

#[derive(Serialize, Clone)]
pub struct App {
  pkg: String,
  version_code: String,
}

#[derive(Serialize)]
pub struct InvDev {
  id: String,
  serial_tail: String,
  name: String,
  maker: String,
  model: String,
  kind: String,
  os: String,
  link: String,
  ip: Option<String>,
  free_mb: Option<u64>,
  dns_installed: bool,
  dns_running: bool,
  gyro: u64,   // gyroscope sensors the device reports (dumpsys sensorservice); 0 = none (TV boxes)
  read_only: bool,
  answered: bool,
  /// Thumbnail: key, switch, picture time (unix seconds, 0 = none).
  thumb_key: String,
  thumb_on: bool,
  shot: u64,
  dashcam: bool,
  apps: Vec<App>,
  launcher: String,
  last_backup: Option<String>,
}

fn backups_root() -> PathBuf {
  PathBuf::from(std::env::var("HOME").unwrap_or_default()).join("phone-net-ICKS-backups")
}

fn safe(s: &str) -> String {
  let t: String = s.chars().map(|c| if c.is_ascii_alphanumeric() || c == '-' { c } else { '_' }).collect();
  t.split('_').filter(|x| !x.is_empty()).collect::<Vec<_>>().join("_")
}

fn tail(s: &str) -> String {
  s.chars().rev().take(4).collect::<String>().chars().rev().collect()
}

fn folder_name(d: &Dev) -> String {
  format!("{}_{}", safe(&dns::friendly(&d.model, d.tv)), tail(&d.serial))
}

/// Pull one marked section out of a shell answer ("@TAG" ... next "@").
fn part(txt: &str, tag: &str) -> String {
  txt.split_once(&format!("@{tag}\n")).map(|(_, r)| r.split_once("\n@").map(|x| x.0).unwrap_or(r).trim().to_string()).unwrap_or_default()
}

fn parse_apps(txt: &str) -> Vec<App> {
  let mut v: Vec<App> = txt.lines().filter_map(|l| {
    let r = l.trim().strip_prefix("package:")?;
    let mut it = r.split_whitespace();
    let pkg = it.next()?.to_string();
    let version_code = it.find_map(|w| w.strip_prefix("versionCode:")).unwrap_or("").to_string();
    Some(App { pkg, version_code })
  }).collect();
  v.sort_by(|a, b| a.pkg.cmp(&b.pkg));
  v
}

fn probe(d: &Dev) -> InvDev {
  let script = "echo @MAKER; getprop ro.product.manufacturer; echo @REL; getprop ro.build.version.release; \
    echo @FIRE; getprop ro.build.mktg.fireos; echo @DF; df -k /data 2>/dev/null; \
    echo @APPS; pm list packages -3 --show-versioncode 2>/dev/null; \
    echo @HOME; cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME 2>/dev/null | tail -1; \
    echo @VPN; if [ \"$(ps -A 2>/dev/null | grep -c '[f]rostnerd')\" -gt 0 ] && [ \"$(dumpsys connectivity 2>/dev/null | grep -cE 'NetworkAgentInfo.*VPN|Transports: VPN')\" -gt 0 ]; then echo 1; else echo 0; fi; \
    echo @GYRO; dumpsys sensorservice 2>/dev/null | grep -ciE 'type: android.sensor.gyroscope'; \
    echo @IP; ip -4 addr 2>/dev/null | grep 'inet ' | grep -v 127.0.0.1 | head -1; echo @END";
  let txt = dns::adb(&d.id, &["shell", script], 15).map(|g| g.1).unwrap_or_default();
  let apps = parse_apps(&part(&txt, "APPS"));
  let fire = part(&txt, "FIRE");
  let rel = part(&txt, "REL");
  let ip = if d.wifi { d.id.split(':').next().map(str::to_string) } else {
    part(&txt, "IP").split_whitespace().nth(1).and_then(|a| a.split('/').next()).map(str::to_string)
  };
  let last = fs::read_dir(backups_root().join(folder_name(d))).ok().and_then(|rd| {
    rd.filter_map(|e| e.ok()).filter(|e| e.path().join("SHA256SUMS").exists())
      .map(|e| e.file_name().to_string_lossy().to_string()).max()
  });
  InvDev {
    id: d.id.clone(),
    serial_tail: tail(&d.serial),
    name: dns::friendly(&d.model, d.tv),
    maker: part(&txt, "MAKER"),
    model: d.model.clone(),
    kind: if d.tv { "tv".into() } else { "phone".into() },
    os: if !fire.is_empty() { fire } else if !rel.is_empty() { format!("Android {rel}") } else { String::new() },
    link: if d.wifi { "Wi-Fi".into() } else { "USB".into() },
    ip,
    free_mb: dns::parse_df(&part(&txt, "DF")).map(|kb| kb / 1024),
    dns_installed: apps.iter().any(|a| a.pkg == dns::PKG),
    dns_running: part(&txt, "VPN").trim().parse::<u64>().unwrap_or(0) > 0,
    gyro: part(&txt, "GYRO").trim().parse::<u64>().unwrap_or(0),
    read_only: dns::mac_screen(&d.id, &d.serial),
    answered: txt.contains("@END"),
    thumb_key: crate::thumbs::key(&d.serial),
    thumb_on: crate::thumbs::enabled(d),
    shot: crate::thumbs::meta(&crate::thumbs::key(&d.serial)).map(|m| m.shot).unwrap_or(0),
    dashcam: dns::is_dashcam(&d.id, &d.serial),
    apps,
    launcher: part(&txt, "HOME"),
    last_backup: last,
  }
}

pub fn inventory() -> Vec<InvDev> {
  let mut devs = phones::all_devices();
  devs.sort_by(|a, b| a.wifi.cmp(&b.wifi));
  let mut seen = std::collections::HashSet::new();
  devs.retain(|d| seen.insert(d.serial.clone()));
  let hs: Vec<_> = devs.into_iter().map(|d| std::thread::spawn(move || probe(&d))).collect();
  let mut v: Vec<InvDev> = hs.into_iter().filter_map(|h| h.join().ok()).collect();
  v.sort_by(|a, b| a.kind.cmp(&b.kind).then(a.name.cmp(&b.name)));
  v
}

/// Backup progress per adb id, read by the page while a backup runs.
static PROGRESS: Mutex<Option<HashMap<String, String>>> = Mutex::new(None);
fn say(id: &str, msg: String) {
  PROGRESS.lock().unwrap().get_or_insert_with(HashMap::new).insert(id.to_string(), msg);
}
pub fn progress(id: &str) -> String {
  PROGRESS.lock().unwrap().as_ref().and_then(|m| m.get(id).cloned()).unwrap_or_default()
}

fn now_stamp() -> String {
  let o = Command::new("/bin/date").arg("+%Y-%m-%d_%H%M%S").output().ok();
  o.map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string()).unwrap_or_else(|| "backup".into())
}

fn save_shell(id: &str, dir: &Path, file: &str, cmd: &str) -> Result<(), String> {
  let (_, out) = dns::adb(id, &["shell", cmd], 30).ok_or(format!("{file}: the device did not answer"))?;
  fs::write(dir.join(file), out).map_err(|e| e.to_string())
}

#[derive(Serialize)]
pub struct Backup {
  folder: String,
  apks_saved: u64,
  apks_skipped: Vec<String>,
  failed: Vec<String>,
}

/// Save settings, package list, home-screen app, screensaver settings and the user apps' install files.
pub fn backup(id: &str, mac_ok: bool) -> Result<Backup, String> {
  let devs = phones::all_devices();
  let d = devs.iter().find(|d| d.id == id).ok_or("That device is no longer connected.")?;
  if dns::mac_screen(&d.id, &d.serial) && !mac_ok { return Err("This TV is the Mac's main screen. Confirm first: the app asks before it touches it.".into()); }
  let dir = backups_root().join(folder_name(d)).join(now_stamp());
  fs::create_dir_all(dir.join("apks")).map_err(|e| e.to_string())?;
  let mut failed = vec![];
  say(id, "Saving settings…".into());
  for (file, cmd) in [
    ("device.txt", "getprop ro.product.manufacturer; getprop ro.product.model; getprop ro.serialno; getprop ro.build.version.release; getprop ro.build.version.sdk; getprop ro.build.mktg.fireos; getprop ro.build.display.id"),
    ("settings_global.txt", "settings list global"),
    ("settings_secure.txt", "settings list secure"),
    ("settings_system.txt", "settings list system"),
    ("packages_user.txt", "pm list packages -3 --show-versioncode"),
    ("packages_all.txt", "pm list packages --show-versioncode"),
    ("packages_disabled.txt", "pm list packages -d"),
    ("launcher.txt", "cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME"),
    ("screensaver.txt", "settings list secure | grep -E '^(screensaver|doze)'; settings list system | grep -E '^(screen_off_timeout|screen_brightness)'; settings list global | grep -E '^(stay_on_while_plugged_in)'"),
  ] {
    if let Err(e) = save_shell(id, &dir, file, cmd) { failed.push(e); }
  }
  let apps = parse_apps(&fs::read_to_string(dir.join("packages_user.txt")).unwrap_or_default());
  let (mut saved, mut skipped) = (0u64, vec![]);
  for (i, a) in apps.iter().enumerate() {
    say(id, format!("Copying app {} of {}: {}", i + 1, apps.len(), a.pkg));
    // pm path, asked twice: a TV box that dozes off mid-backup answers empty once.
    let ask = || dns::adb(id, &["shell", "pm", "path", &a.pkg], 15).map(|g| g.1).unwrap_or_default()
      .lines().filter_map(|l| l.trim().strip_prefix("package:").map(str::to_string)).collect::<Vec<String>>();
    let mut files = ask();
    if files.is_empty() { std::thread::sleep(std::time::Duration::from_secs(3)); files = ask(); }
    if files.is_empty() { failed.push(format!("{}: no install file listed", a.pkg)); continue; }
    let sizes = dns::adb(id, &["shell", &format!("stat -c %s {}", files.join(" "))], 15).map(|g| g.1).unwrap_or_default();
    let total: u64 = sizes.lines().filter_map(|l| l.trim().parse::<u64>().ok()).sum();
    if total > MAX_APK {
      skipped.push(format!("{} ({} MB)", a.pkg, total / 1024 / 1024));
      continue;
    }
    let target = dir.join("apks").join(&a.pkg);
    let _ = fs::create_dir_all(&target);
    let mut ok = true;
    for f in &files {
      let name = Path::new(f).file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_else(|| "base.apk".into());
      let mut c = Command::new(crate::pull::adb());
      c.arg("-s").arg(id).arg("pull").arg(f).arg(target.join(&name));
      if !matches!(dns::out_for(c, 300), Some((true, _))) { ok = false; }
    }
    if ok { saved += 1; } else { failed.push(format!("{}: copy failed", a.pkg)); }
  }
  say(id, "Writing fingerprints…".into());
  let mut c = Command::new("/bin/sh");
  c.arg("-c").arg("find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 /usr/bin/shasum -a 256 > SHA256SUMS").current_dir(&dir);
  if !matches!(dns::out_for(c, 300), Some((true, _))) { failed.push("SHA256SUMS could not be written".into()); }
  let _ = fs::write(dir.join("README.txt"), format!(
    "phone-net-ICKS config backup of {} ({}), adb {}\nSettings, app lists, home-screen app, screensaver settings and the user apps' install files.\n\
     App data (logins, saved progress) is NOT here: Android does not allow copying it without root.\nApps over 200 MB skipped: {}\nProblems: {}\n",
    dns::friendly(&d.model, d.tv), d.model, id,
    if skipped.is_empty() { "none".into() } else { skipped.join(", ") },
    if failed.is_empty() { "none".into() } else { failed.join("; ") }));
  say(id, String::new());
  Ok(Backup { folder: dir.display().to_string(), apks_saved: saved, apks_skipped: skipped, failed })
}

#[cfg(test)]
mod tests {
  use super::*;
  #[test]
  fn apps_and_parts() {
    let t = "@APPS\npackage:b.app versionCode:7\npackage:a.app versionCode:113\n@HOME\nx/.Main\n@END";
    let a = parse_apps(&part(t, "APPS"));
    assert_eq!((a[0].pkg.as_str(), a[0].version_code.as_str(), a.len()), ("a.app", "113", 2));
    assert_eq!(part(t, "HOME"), "x/.Main");
    assert_eq!(safe("Fire TV (AFTR)"), "Fire_TV_AFTR");
  }
  /// Read-only: `cargo test live_inventory -- --ignored --nocapture`.
  #[test]
  #[ignore]
  fn live_inventory() {
    for d in inventory() {
      println!("{} | {} | {} | {} | {:?} | {:?} MB | dns {} {} | ro {} | {} apps | home {}", d.name, d.kind, d.maker, d.os, d.ip, d.free_mb,
        d.dns_installed, d.dns_running, d.read_only, d.apps.len(), d.launcher);
      println!("   {}", d.apps.iter().map(|a| a.pkg.as_str()).collect::<Vec<_>>().join(", "));
    }
  }
}
