//! LAN-specific values (addresses, device serials) are NOT in the source. They are set at build time in
//! `desktop/src-tauri/.cargo/config.toml` under `[env]` (git-ignored; see `.cargo/config.example.toml`),
//! so the public repo never carries the owner's network layout. Tests use documentation addresses (192.0.2.x).

fn list(v: Option<&'static str>) -> Vec<&'static str> {
  v.unwrap_or("").split(',').map(|s| s.trim()).filter(|s| !s.is_empty()).collect()
}

/// Pi-hole DNS servers pushed to phones (Private DNS / Wi-Fi DNS fields). Empty = not configured.
pub(crate) fn dns1() -> &'static str { if cfg!(test) { "192.0.2.2" } else { option_env!("PHONENET_DNS1").unwrap_or("") } }
pub(crate) fn dns2() -> &'static str { if cfg!(test) { "192.0.2.3" } else { option_env!("PHONENET_DNS2").unwrap_or("") } }

/// The TV that is the Mac's main screen: listed read-only, never installed on, never sent input. Serials and/or IPs.
pub(crate) fn mac_screen_ids() -> Vec<&'static str> {
  if cfg!(test) { vec!["TV-SERIAL-TEST", "192.0.2.59"] } else { list(option_env!("PHONENET_MAC_SCREEN")) }
}

/// Dash cams: serials and/or IPs.
pub(crate) fn dashcam_ids() -> Vec<&'static str> {
  if cfg!(test) { vec!["DASHCAM-TEST-1", "DASHCAM-TEST-2", "192.0.2.241", "192.0.2.86"] } else { list(option_env!("PHONENET_DASHCAMS")) }
}
