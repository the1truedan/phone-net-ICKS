#!/usr/bin/env python3
"""D.A.T.E.U.P. -- is every Android phone and streamer up to date, locked down, and carrying the right apps?
(phone-net-I.C.K.S. module, Dan 2026-11-27.)

READ-ONLY by default: getprop, /sys, pm, dumpsys, cmd and content reads over adb (USB or wireless).
Nothing is installed, enabled, opened or changed unless you pass --ensure-apps.

    python3 dateup.py                      # every adb device in state "device"; table on stdout
    python3 dateup.py -s <ip:port>
    python3 dateup.py --json               # full record per device on stdout
    python3 dateup.py --out DIR            # where <serial>.json + DATEUP.md go (default below)
    python3 dateup.py --ensure-apps        # install missing WiGLE / Gyroflow / OpenCamera Sensors from APK_DIR
                                           # (phones only, Android >= the app's minimum; never streamers)

Per device it answers:
  OS:      Android version, security patch + its age, build date, vendor patch, last-listed Android for the model
  Update:  "BEHIND" when the patch is > 90 days old or the model's last-listed Android is newer. Vendor OTA servers
           are not queried; to check now: Settings > Software update on the device.
  Lock:    bootloader locked?  OEM-unlock toggle allowed (no = carrier/vendor locked)?  verified boot, carrier code
  Root:    su binary, Magisk/KernelSU/APatch packages, custom ROM props (LineageOS, GrapheneOS, /e/, crDroid, Calyx)
  Apps:    WiGLE, Gyroflow, Open Camera / OpenCamera Sensors, Termux, phone-net-ICKS: present + versionCode
  Radios:  NFC, UWB, Wi-Fi Aware/RTT, BLE, telephony, GPS, gyro, barometer, compass, full sensor list
  Power:   battery design/full mAh, health %, cycles, charger watts right now; model fast/wireless charge (sheet)
  SIM:     SIM state, operator, network type, in service; phone number + IMEI when adb shell may read them
  Wi-Fi:   current SSID + RSSI, saved SSIDs
  Active:  screen awake/asleep, uptime, default network
  A/V:     display modes (max resolution x refresh), HDR types, decoders (AV1, HEVC, VP9, Dolby Vision, AC-3,
           E-AC-3, AC-4, DTS, TrueHD), audio passthrough encodings

Model facts adb cannot read (fast-charge watts, wireless charging, last listed Android, custom-firmware status)
come from model_sheet.tsv next to this file.

Output holds IMEIs, phone numbers and SSIDs: it goes to the private inventory folder, never into git.
"""
from __future__ import annotations
import argparse, datetime as dt, json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))

def _lp(key, default):
    """Machine-specific paths live in config/local_paths.json (git-ignored), never in the public source."""
    try:
        with open(os.path.join(_REPO, "config", "local_paths.json")) as f:
            return json.load(f).get(key, default)
    except Exception:
        return default


DATA2 = _lp("data_root", os.path.expanduser("~/phone-net-data"))
OUT = _lp("phone_inventory", DATA2 + "/phone_inventory")
APK_DIR = os.environ.get("DATEUP_APK_DIR", _lp("apk_dir", DATA2 + "/apks"))
SHEET = os.path.join(HERE, "model_sheet.tsv")
TODAY = dt.date.today()

# app key -> (package regex, apk sub-folder under APK_DIR or None, min sdk)
APPS = {
    "wigle": (r"^net\.wigle\.wigleandroid$", "wigle", 23),
    "gyroflow": (r"gyroflow", "gyroflow", 26),
    "opencamera_sensors": (r"opencamera.*sensor|sensor.*opencamera|opencamera_extended|com\.opencamera\.sensors", "opencamera_sensors", 24),
    "opencamera": (r"^net\.sourceforge\.opencamera$", None, 0),
    "termux": (r"^com\.termux$", None, 0),
    "icks": (r"icks|phonenet", None, 0),
}
GYRO_APPS = {"gyroflow", "opencamera_sensors"}     # installed only where android.hardware.sensor.gyroscope exists (Dan 11/27)
ROOT_PKGS =r"^(com\.topjohnwu\.magisk|io\.github\.huskydg\.magisk|me\.weishu\.kernelsu|me\.bmax\.apatch|eu\.chainfire\.supersu)$"
ROM_PROPS = ["ro.lineage.version", "ro.cm.version", "ro.grapheneos.version", "ro.crdroid.build.version",
             "ro.modversion", "ro.eos.version", "ro.calyxos.version", "ro.evolution.version"]
PROPS = ["ro.product.manufacturer", "ro.product.model", "ro.product.device", "ro.serialno", "ro.build.version.release",
         "ro.build.version.sdk", "ro.build.version.security_patch", "ro.vendor.build.security_patch", "ro.build.date.utc",
         "ro.build.display.id", "ro.build.fingerprint", "ro.build.type", "ro.build.tags", "ro.debuggable",
         "ro.boot.flash.locked", "ro.boot.verifiedbootstate", "ro.boot.vbmeta.device_state", "ro.oem_unlock_supported",
         "sys.oem_unlock_allowed", "ro.boot.warranty_bit", "ro.csc.sales_code", "ro.boot.sales_code", "ro.carrier",
         "ro.boot.carrier", "gsm.sim.state", "gsm.sim.operator.alpha", "gsm.operator.alpha", "gsm.network.type",
         "ro.product.characteristics", "ro.build.characteristics"] + ROM_PROPS
SEP = "@@DU@@"


def adb(serial, cmd, timeout=40):
    try:
        r = subprocess.run(["adb", "-s", serial, "shell", cmd], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.stdout.replace("\r", "")
    except subprocess.TimeoutExpired:
        return ""


def devices():
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    return [l.split()[0] for l in out.splitlines()[1:] if len(l.split()) >= 2 and l.split()[1] == "device"]


def probe_script():
    s = [f"echo {SEP}props"] + [f'echo "{p}=$(getprop {p})"' for p in PROPS]
    s += [f"echo {SEP}pkgs", "pm list packages --show-versioncode 2>/dev/null",
          f"echo {SEP}feat", "pm list features",
          f"echo {SEP}su", "which su 2>/dev/null; ls /system/xbin/su /sbin/su 2>/dev/null",
          f"echo {SEP}sensors", "dumpsys sensorservice 2>/dev/null | grep -E '^0x[0-9a-f]+\\)' | head -80",
          f"echo {SEP}battery", "dumpsys battery 2>/dev/null | head -40",
          f"echo {SEP}bsys", "cd /sys/class/power_supply/battery 2>/dev/null && for f in charge_full_design charge_full "
          "cycle_count batt_capacity_max fg_fullcapnom; do [ -r $f ] && echo \"$f=$(cat $f)\"; done",
          f"echo {SEP}power", "dumpsys power 2>/dev/null | grep -m1 -E 'mWakefulness='",
          f"echo {SEP}uptime", "cat /proc/uptime",
          f"echo {SEP}wifi", "cmd wifi status 2>/dev/null | head -12",
          f"echo {SEP}saved", "cmd wifi list-networks 2>/dev/null",
          f"echo {SEP}conn", "dumpsys connectivity 2>/dev/null | grep -m3 -oE 'Active default network: [0-9]+|NetworkAgentInfo\\{[^ ]* *network\\{[0-9]+\\} [^ ]* *(WIFI|CELLULAR|ETHERNET)|Transports: (WIFI|CELLULAR|ETHERNET)'",
          f"echo {SEP}tel", "dumpsys telephony.registry 2>/dev/null | grep -m2 -oE 'mVoiceRegState=[0-9]+\\([A-Z_]+\\)|mDataRegState=[0-9]+\\([A-Z_]+\\)'",
          f"echo {SEP}subs", "content query --uri content://telephony/siminfo --projection number:display_name:carrier_name 2>&1 | head -6",
          f"echo {SEP}imei", "service call iphonesubinfo 1 s16 com.android.shell 2>&1 | head -8",
          f"echo {SEP}line1", "service call iphonesubinfo 15 s16 com.android.shell 2>&1 | head -8",
          f"echo {SEP}display", "dumpsys display 2>/dev/null | grep -m40 -oE 'width=[0-9]+, height=[0-9]+, fps=[0-9.]+|mSupportedHdrTypes=\\[[^]]*\\]|supportedHdrTypes=\\[[^]]*\\]'",
          f"echo {SEP}audio", "dumpsys media.audio_policy 2>/dev/null | grep -oE 'ENCODING_[A-Z0-9_]+|AUDIO_FORMAT_[A-Z0-9_]+' | sort -u | head -40",
          f"echo {SEP}codecs", "cat /vendor/etc/media_codecs*.xml /system/etc/media_codecs*.xml /odm/etc/media_codecs*.xml "
          "2>/dev/null | grep -oE 'type=\"(video|audio)/[^\"]+\"' | sort -u",
          f"echo {SEP}end"]
    return "; ".join(s)


def sections(raw):
    out, cur = {}, None
    for line in raw.splitlines():
        if line.startswith(SEP):
            cur = line[len(SEP):].strip(); out[cur] = []
        elif cur:
            out[cur].append(line)
    return out


def parcel_str(lines):
    """Decode the UTF-16 string out of a `service call` Parcel reply; None when the call was refused."""
    txt = "\n".join(lines)
    if "Parcel(" not in txt or "Exception" in txt or "fffffffc" in txt:
        return None
    s = "".join(re.findall(r"'([^']*)'", txt)).replace(".", "").strip()
    return s or None


def load_sheet():
    rows = {}
    if os.path.exists(SHEET):
        with open(SHEET) as f:
            lines = [l for l in f if l.strip() and not l.startswith("#")]
        head = lines[0].rstrip("\n").split("\t")
        for line in lines[1:]:
            v = dict(zip(head, line.rstrip("\n").split("\t")))
            rows[v["model"].lower()] = v
    return rows


def probe(serial, sheet):
    s = sections(adb(serial, probe_script(), timeout=90))
    p = {}
    for l in s.get("props", []):
        k, _, v = l.partition("=")
        p[k] = v.strip()
    if not p.get("ro.product.model"):
        return {"serial": serial, "error": "no reply (locked, unauthorized or dropped)"}
    feats = {l.split(":", 1)[1].split("=")[0] for l in s.get("feat", []) if l.startswith("feature:")}
    pkgs = {}
    for l in s.get("pkgs", []):
        m = re.match(r"package:(\S+)(?:\s+versionCode:(\d+))?", l)
        if m:
            pkgs[m.group(1)] = m.group(2)
    model = p["ro.product.model"]
    sh = sheet.get(model.lower(), {})
    sdk = int(p.get("ro.build.version.sdk") or 0)
    ch = (p.get("ro.build.characteristics", "") + p.get("ro.product.characteristics", "")).lower()
    kind = "streamer" if ("tv" in ch or "android.software.leanback" in feats) else "phone"
    r = {"serial": serial, "hw_serial": p.get("ro.serialno") or None, "read_at": dt.datetime.now().isoformat(timespec="seconds"),
         "kind": kind, "maker": p.get("ro.product.manufacturer"), "model": model, "device": p.get("ro.product.device"),
         "name": sh.get("name") or f'{p.get("ro.product.manufacturer")} {model}'}

    # OS + update
    patch = p.get("ro.build.version.security_patch", "")
    try:
        age = (TODAY - dt.date.fromisoformat(patch)).days
    except ValueError:
        age = None
    bd, last, rel = p.get("ro.build.date.utc", ""), sh.get("last_android", ""), p.get("ro.build.version.release", "")
    behind = []
    if age is not None and age > 90:
        behind.append(f"patch {age} d old")
    try:
        if last and float(last) > float(rel.split(".")[0]):
            behind.append(f"model lists Android {last}")
    except ValueError:
        pass
    r["os"] = {"android": rel, "sdk": sdk, "security_patch": patch, "patch_age_days": age,
               "vendor_patch": p.get("ro.vendor.build.security_patch") or None, "build": p.get("ro.build.display.id"),
               "build_date": dt.datetime.fromtimestamp(int(bd), dt.timezone.utc).date().isoformat() if bd.isdigit() else None,
               "fingerprint": p.get("ro.build.fingerprint"), "type": f'{p.get("ro.build.type")}/{p.get("ro.build.tags")}',
               "last_listed_android": last or None, "support_note": sh.get("support_note") or None,
               "status": ("BEHIND: " + "; ".join(behind)) if behind else ("current" if age is not None else "unknown")}

    # lock / vendor
    r["lock"] = {"bootloader": {"1": "locked", "0": "UNLOCKED"}.get(p.get("ro.boot.flash.locked"),
                                                                  p.get("ro.boot.vbmeta.device_state") or "unknown"),
                 "verified_boot": p.get("ro.boot.verifiedbootstate") or None,
                 "oem_unlock_supported": p.get("ro.oem_unlock_supported") or None,
                 "oem_unlock_toggle_allowed": {"1": "yes", "0": "no"}.get(p.get("sys.oem_unlock_allowed"), "not exposed"),
                 "knox_warranty_bit": p.get("ro.boot.warranty_bit") or None,
                 "carrier_code": p.get("ro.csc.sales_code") or p.get("ro.boot.sales_code") or p.get("ro.carrier")
                 or p.get("ro.boot.carrier") or None,
                 "custom_fw_note": sh.get("custom_fw") or None}

    # root / custom ROM
    su = [l for l in s.get("su", []) if l.strip()]
    rom = {k: p[k] for k in ROM_PROPS if p.get(k)}
    rootapps = sorted(k for k in pkgs if re.match(ROOT_PKGS, k))
    r["root"] = {"su": su or None, "root_apps": rootapps or None, "custom_rom": rom or None,
                 "debuggable": p.get("ro.debuggable") == "1",
                 "verdict": "ROOTED/CUSTOM" if (su or rom or rootapps) else "stock"}

    # apps
    apps = {}
    for key, (rx, _, _) in APPS.items():
        hit = sorted(k for k in pkgs if re.search(rx, k, re.I))
        apps[key] = {"pkg": hit[0], "versionCode": pkgs[hit[0]]} if hit else None
    r["apps"] = apps

    # radios / sensors
    sens = []
    for l in s.get("sensors", []):
        m = re.match(r"0x[0-9a-f]+\)\s*(.+?)\s*\|", l)
        if m:
            sens.append(m.group(1))
    f = lambda x: x in feats
    r["radios"] = {"nfc": f("android.hardware.nfc"), "uwb": f("android.hardware.uwb"),
                   "wifi_aware": f("android.hardware.wifi.aware"), "wifi_rtt": f("android.hardware.wifi.rtt"),
                   "ble": f("android.hardware.bluetooth_le"), "telephony": f("android.hardware.telephony"),
                   "gps": f("android.hardware.location.gps"), "ethernet": f("android.hardware.ethernet"),
                   "gyroscope": f("android.hardware.sensor.gyroscope"), "barometer": f("android.hardware.sensor.barometer"),
                   "compass": f("android.hardware.sensor.compass"), "sensor_count": len(sens), "sensors": sens[:60]}

    # power
    b = {}
    for l in s.get("battery", []):
        k, sep, v = l.strip().partition(":")
        if sep:
            b[k.strip()] = v.strip()
    for l in s.get("bsys", []):
        k, sep, v = l.strip().partition("=")
        if sep:
            b[k] = v.strip()
    def mah(k):
        v = b.get(k, "")
        if not v.isdigit():
            return None
        v = int(v)
        return round(v / 1000) if v > 100000 else v
    design, full = mah("charge_full_design"), mah("charge_full")
    try:
        watts = round(int(b.get("Max charging current", 0)) * int(b.get("Max charging voltage", 0)) / 1e12, 1)
    except ValueError:
        watts = None
    health = round(100 * full / design) if design and full else None
    if health is None and b.get("batt_capacity_max", "").isdigit():
        health = int(b["batt_capacity_max"]) // 10              # Samsung: 1000 = 100 %
    r["power"] = {"level_pct": b.get("level"),
                  "temp_c": int(b["temperature"]) / 10 if b.get("temperature", "").isdigit() else None,
                  "plugged": "AC" if b.get("AC powered") == "true" else "USB" if b.get("USB powered") == "true" else
                  "wireless" if b.get("Wireless powered") == "true" else "no",
                  "charger_watts_now": watts or None,
                  "design_mah": design or (int(sh["battery_mah"]) if sh.get("battery_mah", "").isdigit() else None),
                  "full_mah": full, "health_pct": health, "cycles": b.get("cycle_count") or b.get("Charge counter") and None,
                  "model_fast_charge_w": sh.get("fast_charge_w") or None, "model_wireless": sh.get("wireless_charge") or None}

    # SIM / identity
    subs = [l for l in s.get("subs", []) if l.startswith("Row")]
    numbers = sorted({m for l in subs for m in re.findall(r"number=([+\d]{7,})", l)})
    line1, imei = parcel_str(s.get("line1", [])), parcel_str(s.get("imei", []))
    tel = " ".join(s.get("tel", []))
    tele = r["radios"]["telephony"]
    r["sim"] = {"state": p.get("gsm.sim.state") or None,
                "operator": p.get("gsm.sim.operator.alpha") or p.get("gsm.operator.alpha") or None,
                "network_type": p.get("gsm.network.type") or None,
                "in_service": ("IN_SERVICE" in tel) if tel else None,
                "phone_number": numbers or ([line1] if line1 and line1.lstrip("+").isdigit() else None)
                or ("not readable by adb shell" if tele else None),
                "imei": imei if imei and imei.isdigit() else ("not readable by adb shell (dial *#06#)" if tele else None)}

    # Wi-Fi + activity
    ws = "\n".join(s.get("wifi", []))
    m = re.search(r'SSID: "([^"]+)"', ws) or re.search(r"SSID: ([^,\s]+)", ws)
    rs = re.search(r"RSSI: ?(-?\d+)", ws)
    saved = []
    for l in s.get("saved", [])[1:]:
        cols = re.split(r"\s{2,}", l.strip())
        if len(cols) >= 2:
            saved.append(cols[1])
    conn = " ".join(s.get("conn", []))
    up = (s.get("uptime") or ["0"])[0].split()[0]
    r["net"] = {"ssid": m.group(1) if m else None, "rssi": int(rs.group(1)) if rs else None, "saved_ssids": saved or None,
                "saved_count": len(saved),
                "default_net": next((t for t in ("WIFI", "ETHERNET", "CELLULAR") if t in conn), None)}
    r["active"] = {"screen": (re.search(r"mWakefulness=(\w+)", " ".join(s.get("power", []))) or [None, None])[1],
                   "uptime_h": round(float(up) / 3600, 1) if re.fullmatch(r"[\d.]+", up) else None}

    # A/V
    disp = " ".join(s.get("display", []))
    modes = re.findall(r"width=(\d+), height=(\d+), fps=([\d.]+)", disp)
    best = max(modes, key=lambda x: (int(x[0]) * int(x[1]), float(x[2])), default=None)
    hdr_ids = set(re.findall(r"\d+", " ".join(re.findall(r"[sS]upportedHdrTypes=\[[^\]]*\]", disp))))
    hdr_names = {"1": "Dolby Vision", "2": "HDR10", "3": "HLG", "4": "HDR10+"}
    codecs = [l.split('"')[1] for l in s.get("codecs", []) if '"' in l]
    want = {"AV1": "av01", "HEVC": "hevc", "VP9": "vp9", "Dolby Vision": "dolby-vision", "AC-3": "ac3",
            "E-AC-3": "eac3", "AC-4": "ac4", "DTS": "dts", "TrueHD": "true-hd", "Opus": "opus", "FLAC": "flac"}
    aud = " ".join(s.get("audio", [])).upper()
    pt = sorted({x for x, rx in [("AC-3", r"_AC3\b"), ("E-AC-3", r"_E_?AC3\b"), ("E-AC-3 JOC/Atmos", r"E_?AC3_JOC"),
                                  ("AC-4", r"_AC4"), ("DTS", r"_DTS\b"), ("DTS-HD", r"_DTS_HD"),
                                  ("TrueHD", r"DOLBY_TRUEHD"), ("MAT/Atmos", r"DOLBY_MAT")] if re.search(rx, aud)})
    r["av"] = {"max_mode": f"{best[0]}x{best[1]} @ {float(best[2]):.0f} Hz" if best else None,
               "modes": sorted({f"{a}x{b}@{float(c):.0f}" for a, b, c in modes}) or None,
               "hdr": sorted(hdr_names[i] for i in hdr_ids if i in hdr_names) or None,
               "decoders": [k for k, v in want.items() if any(v in c.lower() for c in codecs)] or None,
               "audio_formats": pt or None}
    return r


def ensure_apps(serial, r):
    if r.get("kind") != "phone":
        return []
    done = []
    for key, (_, folder, minsdk) in APPS.items():
        if not folder or r["apps"].get(key):
            continue
        if key in GYRO_APPS and not r["radios"]["gyroscope"]:
            done.append(f"{key}: skipped, no gyroscope on this phone")
            continue
        if r["os"]["sdk"] < minsdk:
            done.append(f"{key}: skipped, needs SDK {minsdk} (has {r['os']['sdk']})")
            continue
        d = os.path.join(APK_DIR, folder)
        apks = sorted(os.path.join(d, x) for x in os.listdir(d) if x.endswith(".apk")) if os.path.isdir(d) else []
        if not apks:
            done.append(f"{key}: no APK in {d}")
            continue
        cmd = ["adb", "-s", serial, "install-multiple" if len(apks) > 1 else "install", "-r"] + apks
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            tail = (res.stdout + res.stderr).strip().splitlines()
        except subprocess.TimeoutExpired:
            tail = ["timeout (Play Protect prompt on the phone?)"]
        done.append(f"{key}: {tail[-1] if tail else 'no output'}")
    return done


def yn(v):
    return "yes" if v is True else "no" if v is False else (v or "-")


def table(rs):
    h = ["Device", "Serial", "Android / patch", "Update", "Bootloader / OEM unlock", "Carrier", "Root",
         "WiGLE", "Gyroflow", "OC Sensors", "NFC", "Battery", "SIM / number", "SSID", "Screen", "Max A/V"]
    L = ["| " + " | ".join(h) + " |", "|" + "---|" * len(h)]
    for r in rs:
        if "error" in r:
            L.append(f"| ? | {r['serial']} | {r['error']} |" + " - |" * (len(h) - 3))
            continue
        o, k, pw, sim, a = r["os"], r["lock"], r["power"], r["sim"], r["av"]
        app = lambda x: "yes" if r["apps"].get(x) else ("n/a" if r["kind"] == "streamer" else "MISSING")
        bat = (f'{pw["health_pct"]}% of {pw["design_mah"]} mAh' if pw["health_pct"] and pw["design_mah"]
               else f'{pw["design_mah"]} mAh' if pw["design_mah"] else "-")
        av = a["max_mode"] or "-"
        if r["kind"] == "streamer":
            av += (f' · HDR {"/".join(a["hdr"] or ["none"])} · {"/".join(a["decoders"] or [])}'
                   f' · audio {"/".join(a["audio_formats"] or ["PCM"])}')
        num = sim["phone_number"] if isinstance(sim["phone_number"], str) else ",".join(sim["phone_number"] or [])
        L.append("| " + " | ".join(str(x) for x in [
            r["name"], r["hw_serial"] or r["serial"], f'{o["android"]} / {o["security_patch"]}', o["status"],
            f'{k["bootloader"]} / {k["oem_unlock_toggle_allowed"]}', k["carrier_code"] or "-", r["root"]["verdict"],
            app("wigle"), app("gyroflow"), app("opencamera_sensors"), yn(r["radios"]["nfc"]), bat,
            f'{sim["state"] or "-"} {sim["operator"] or ""} {num or ""}'.strip(), r["net"]["ssid"] or "-",
            r["active"]["screen"] or "-", av]) + " |")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="D.A.T.E.U.P.: Android phone + streamer update/lock/app inventory over adb")
    ap.add_argument("-s", "--serial", action="append")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=os.path.join(OUT, f"DATEUP_{TODAY}"))
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--ensure-apps", action="store_true")
    a = ap.parse_args()
    sheet = load_sheet()
    serials = a.serial or devices()
    if not serials:
        sys.exit("no adb devices in state 'device' (USB: unlock + Allow; Wi-Fi: Wireless debugging on, then adb connect)")
    rs, seen = [], set()
    for s in serials:
        r = probe(s, sheet)
        if r.get("hw_serial") and r["hw_serial"] in seen:
            continue                                     # same phone on USB and Wi-Fi: keep the first
        seen.add(r.get("hw_serial"))
        if a.ensure_apps and "error" not in r:
            log = ensure_apps(s, r)
            if log:
                r = {**probe(s, sheet), "ensure_apps": log}
        rs.append(r)
    md = (f"# D.A.T.E.U.P. {dt.datetime.now():%F %H:%M}\n\nRead over adb; vendor OTA servers not queried. "
          f"Holds IMEI / numbers / SSIDs: keep off git.\n\n" + table(rs) + "\n")
    for r in rs:
        if r.get("ensure_apps"):
            md += f"\n- {r['name']}: " + "; ".join(r["ensure_apps"])
    if not a.no_write:
        os.makedirs(a.out, exist_ok=True)
        for r in rs:
            with open(os.path.join(a.out, f'{(r.get("hw_serial") or r["serial"]).replace(":", "_")}.json'), "w") as fh:
                json.dump(r, fh, indent=1)
        with open(os.path.join(a.out, "DATEUP.md"), "w") as fh:
            fh.write(md + "\n")
    print(json.dumps(rs, indent=1) if a.json else md)
    if not a.no_write:
        print(f"written: {a.out}/", file=sys.stderr)


if __name__ == "__main__":
    main()
