mod ask;
mod scan;
mod check;
mod pull;
mod phones;
mod dns;
mod inv;
mod act;
mod thumbs;
mod lan;

/// "Check my computer" screen: read-only tool and phone detection.
#[tauri::command]
fn check_computer() -> Vec<check::CheckRow> {
  check::run_checks()
}

/// Read-only phone checks (installed apps, readable text counts).
#[tauri::command]
async fn check_phone() -> Result<Vec<check::CheckRow>, String> {
  tauri::async_runtime::spawn_blocking(check::phone_checks).await.map_err(|e| e.to_string())
}

/// Optional speaker-names setup checks (Python, pyannote, Hugging Face token presence).
#[tauri::command]
async fn check_speakers(python: Option<String>) -> Result<Vec<check::CheckRow>, String> {
  tauri::async_runtime::spawn_blocking(move || check::speaker_checks(python)).await.map_err(|e| e.to_string())
}

/// On click only: ask Hugging Face whether the saved token works and the speaker model's terms are accepted.
#[tauri::command]
async fn check_hf(python: Option<String>) -> Result<Vec<check::CheckRow>, String> {
  tauri::async_runtime::spawn_blocking(move || check::hf_access(python)).await.map_err(|e| e.to_string())
}

/// Phones ready over USB (serial shown to the page only as its last 4 characters).
#[tauri::command]
async fn list_phones() -> Result<Vec<scan::Device>, String> {
  tauri::async_runtime::spawn_blocking(scan::devices).await.map_err(|e| e.to_string())
}

/// Read-only, metadata-only scan of one phone; saves dates/counts/sizes to ~/phone-net-ICKS/scans.
#[tauri::command]
async fn scan_phone(serial: String) -> Result<scan::Scan, String> {
  tauri::async_runtime::spawn_blocking(move || scan::scan(&serial)).await.map_err(|e| e.to_string())?
}

/// Open an https link in the normal browser.
#[tauri::command]
fn open_external(url: String) -> Result<(), String> {
  check::open_external(&url)
}

/// Local Ollama models for the chat page.
#[tauri::command]
async fn ollama_models() -> Result<Vec<String>, String> {
  tauri::async_runtime::spawn_blocking(ask::models).await.map_err(|e| e.to_string())?
}

/// "Ask my records": search the folder, then ask the local model with the matching lines.
#[tauri::command]
async fn ask_records(folder: String, model: String, question: String) -> Result<ask::Answer, String> {
  tauri::async_runtime::spawn_blocking(move || ask::ask(&folder, &model, &question))
    .await
    .map_err(|e| e.to_string())?
}

/// The owner's pull workflows (from ~/phone-net-ICKS/pulls.json): connected?, last pull, running?
#[tauri::command]
async fn pull_jobs() -> Result<Vec<pull::PullJob>, String> {
  tauri::async_runtime::spawn_blocking(pull::jobs).await.map_err(|e| e.to_string())?
}

/// Start one pull: the owner's own script, continuing from the last pull's time.
#[tauri::command]
async fn pull_start(id: String) -> Result<String, String> {
  tauri::async_runtime::spawn_blocking(move || pull::start(&id)).await.map_err(|e| e.to_string())?
}

/// Progress of a pull folder, read from its PULL_LOG.txt.
#[tauri::command]
async fn pull_progress(folder: String) -> Result<pull::Progress, String> {
  tauri::async_runtime::spawn_blocking(move || pull::progress(&folder)).await.map_err(|e| e.to_string())?
}

/// The bundle's own version (tauri.conf.json), so the page never shows a stale hardcoded one.
#[tauri::command]
fn app_version(app: tauri::AppHandle) -> String {
  app.package_info().version.to_string()
}

/// Main screen: one card per phone (pull list + any connected phone), read from each PULL_LOG.txt.
#[tauri::command]
async fn phone_cards() -> Result<Vec<phones::Card>, String> {
  tauri::async_runtime::spawn_blocking(phones::cards).await.map_err(|e| e.to_string())?
}

/// A small screenshot of one phone. Refused while the app window is hidden or minimized, and for dash phones
/// unless the owner clicked (`asked`).
#[tauri::command]
async fn phone_screenshot(window: tauri::WebviewWindow, serial: String, asked: bool) -> Result<String, String> {
  if !window.is_visible().unwrap_or(true) || window.is_minimized().unwrap_or(false) {
    return Err("window hidden".into());
  }
  tauri::async_runtime::spawn_blocking(move || phones::screenshot(&serial, asked)).await.map_err(|e| e.to_string())?
}

/// Open scrcpy (live view) for one phone in its own window.
#[tauri::command]
async fn phone_live_view(serial: String, title: String) -> Result<(), String> {
  tauri::async_runtime::spawn_blocking(move || phones::live_view(&serial, &title)).await.map_err(|e| e.to_string())?
}

/// LAN DNS page: every phone and TV box on adb with DNS Changer installed / running / free space.
#[tauri::command]
async fn dns_status() -> Result<Vec<dns::DnsDev>, String> {
  tauri::async_runtime::spawn_blocking(dns::status).await.map_err(|e| e.to_string())
}

/// The DNS Changer install file in app data, and whether its SHA-256 matches the record.
#[tauri::command]
async fn dns_apk() -> Result<dns::Apk, String> {
  tauri::async_runtime::spawn_blocking(dns::apk).await.map_err(|e| e.to_string())
}

/// Copy the DNS Changer install file from a device that has it.
#[tauri::command]
async fn dns_pull_apk(id: String) -> Result<String, String> {
  tauri::async_runtime::spawn_blocking(move || dns::pull_apk(&id)).await.map_err(|e| e.to_string())?
}

/// Set up LAN DNS on one device: space check, install if missing, open DNS Changer and the live screen.
#[tauri::command]
async fn dns_setup(id: String, mac_ok: Option<bool>) -> Result<dns::Setup, String> {
  tauri::async_runtime::spawn_blocking(move || dns::setup(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Read-only: client IPs Tower's Pi-hole answered in the last 10 minutes.
#[tauri::command]
async fn dns_pihole_seen() -> Result<std::collections::HashMap<String, u64>, String> {
  tauri::async_runtime::spawn_blocking(dns::pihole_seen).await.map_err(|e| e.to_string())?
}

/// Live screen (scrcpy) for any adb device, phones and TV boxes.
#[tauri::command]
async fn device_live_view(id: String, title: String, mac_ok: Option<bool>) -> Result<(), String> {
  tauri::async_runtime::spawn_blocking(move || dns::live(&id, &title, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Devices page: every phone and TV box with OS, IP, free space, user apps and DNS Changer state.
#[tauri::command]
async fn inv_list() -> Result<Vec<inv::InvDev>, String> {
  tauri::async_runtime::spawn_blocking(inv::inventory).await.map_err(|e| e.to_string())
}

/// Back up one device's config (settings, app list, home app, screensaver, app install files). Read-only on the device.
#[tauri::command]
async fn inv_backup(id: String, mac_ok: Option<bool>) -> Result<inv::Backup, String> {
  tauri::async_runtime::spawn_blocking(move || inv::backup(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// What a running backup is doing right now (empty when idle).
#[tauri::command]
fn inv_backup_progress(id: String) -> String {
  inv::progress(&id)
}

/// One click: fill DNS Changer with the two Pi-holes and start it (never on the Mac's screen TV).
#[tauri::command]
async fn act_start_dns(id: String, mac_ok: Option<bool>) -> Result<act::Outcome, String> {
  tauri::async_runtime::spawn_blocking(move || act::start_dns(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Before a restart: kind, Wi-Fi or cable, and whether a dash phone is recording.
#[tauri::command]
async fn act_restart_check(id: String, mac_ok: Option<bool>) -> Result<act::RestartCheck, String> {
  tauri::async_runtime::spawn_blocking(move || act::restart_check(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Restart (adb reboot) and wait up to 3 minutes for the device to come back on adb.
#[tauri::command]
async fn act_restart(id: String, mac_ok: Option<bool>) -> Result<act::Restarted, String> {
  tauri::async_runtime::spawn_blocking(move || act::restart(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Free every app's cache on one device (no app data). Free space before and after.
#[tauri::command]
async fn act_clean_caches(id: String, mac_ok: Option<bool>) -> Result<act::Cleaned, String> {
  tauri::async_runtime::spawn_blocking(move || act::clean_caches(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Open the device's voice assistant on screen.
#[tauri::command]
async fn act_assistant(id: String, mac_ok: Option<bool>) -> Result<String, String> {
  tauri::async_runtime::spawn_blocking(move || act::assistant(&id, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// Send a typed question to the device as a search.
#[tauri::command]
async fn act_ask_text(id: String, q: String, mac_ok: Option<bool>) -> Result<String, String> {
  tauri::async_runtime::spawn_blocking(move || act::ask_text(&id, &q, mac_ok.unwrap_or(false))).await.map_err(|e| e.to_string())?
}

/// A device's last-known-screen picture (data: URL), from ~/phone-net-ICKS/thumbs.
#[tauri::command]
async fn thumb_data(key: String) -> Result<String, String> {
  tauri::async_runtime::spawn_blocking(move || thumbs::data(&key)).await.map_err(|e| e.to_string())?
}

/// Every device seen before (for greyed-out cards of devices not on adb now).
#[tauri::command]
fn thumbs_known() -> Vec<thumbs::Meta> {
  thumbs::all_meta()
}

/// Turn a device's automatic screenshots on or off.
#[tauri::command]
fn thumb_switch(key: String, on: bool) -> Result<(), String> {
  thumbs::set_enabled(&key, on)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
  tauri::Builder::default()
    .runtime(tauri_runtime_wry::Wry::default())
    .setup(|app| {
      // plug-in auto-pull (only does anything when ~/phone-net-ICKS/pulls.json lists the phone)
      std::thread::spawn(pull::watch);
      // last-known-screen pictures for the Devices page (local only)
      std::thread::spawn(thumbs::watch);
      if cfg!(debug_assertions) {
        app.handle().plugin(
          tauri_plugin_log::Builder::default()
            .level(log::LevelFilter::Info)
            .build(),
        )?;
      }
      Ok(())
    })
    .invoke_handler(tauri::generate_handler![check_computer, check_phone, check_speakers, check_hf, list_phones, scan_phone, open_external, ollama_models, ask_records, pull_jobs, pull_start, pull_progress, app_version, phone_cards, phone_screenshot, phone_live_view, dns_status, dns_apk, dns_pull_apk, dns_setup, dns_pihole_seen, device_live_view, inv_list, inv_backup, inv_backup_progress, act_start_dns, act_restart_check, act_restart, act_clean_caches, act_assistant, act_ask_text, thumb_data, thumbs_known, thumb_switch])
    .run(tauri::generate_context!())
    .expect("error while building tauri application");
}
