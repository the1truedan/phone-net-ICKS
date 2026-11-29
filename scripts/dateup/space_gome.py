#!/usr/bin/env python3
"""PHONE HOME, SPACE GOME -- the D.A.T.E.U.P. fleet report with emoji (Dan 2026-11-27).

Reads every connected adb device (READ-ONLY: dumpsys diskstats, pm list, df) plus D.A.T.E.U.P.'s probe, and the
model sheet for what adb can't see (cameras, largest SD card, USB expansion). Phones that are not connected get a
"last seen" row from the newest older inventory, so nobody silently drops off the report.

    python3 space_gome.py                 # -> <phone_inventory>/DATEUP_<date>/PHONE_HOME_SPACE_GOME.md
    python3 space_gome.py --out FILE.md

Bloat = installed package that UAD-ng lists as "Recommended" to remove (its safest tier); "Advanced" is shown as
maybe. UAD list: ~/GitHub/universal-android-debloater-next-generation/resources/assets/uad_lists.json.
Nothing is removed or disabled by this script.
"""
from __future__ import annotations
import argparse, datetime as dt, glob, json, os, re, subprocess, sys
_REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))

def _lp(key, default):
    """Machine-specific paths live in config/local_paths.json (git-ignored), never in the public source."""
    try:
        with open(os.path.join(_REPO, "config", "local_paths.json")) as f:
            return json.load(f).get(key, default)
    except Exception:
        return default


DATA2 = _lp("data_root", os.path.expanduser("~/phone-net-data"))
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dateup  # noqa: E402

UAD_PATH = os.path.expanduser("~/GitHub/universal-android-debloater-next-generation/resources/assets/uad_lists.json")
INV = _lp("phone_inventory", DATA2 + "/phone_inventory")
TODAY = dt.date.today()
# known fleet: hw serial -> fallback label, for "last seen" rows (no IPs, no owners)
KNOWN = _lp("fleet_labels", {})   # hw serial -> label; private, in config/local_paths.json


def sh(serial, cmd, timeout=90):
    try:
        return subprocess.run(["adb", "-s", serial, "shell", cmd], capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL).stdout.replace("\r", "")
    except subprocess.TimeoutExpired:
        return ""


def jlist(txt, key):
    m = re.search(re.escape(key) + r": (\[.*?\])", txt)
    try:
        return json.loads(m.group(1)) if m else []
    except json.JSONDecodeError:
        return []


def storage(serial):
    out = sh(serial, "df -k 2>/dev/null; echo @@; sm list-volumes all 2>/dev/null")
    df, vols = out.split("@@")[0], out.split("@@")[-1]
    res, seen = [], set()
    for l in df.splitlines():
        c = l.split()
        if len(c) < 6 or not c[1].isdigit():
            continue
        mnt = c[5]
        internal = mnt in ("/data", "/storage/emulated")
        if internal or re.match(r"/storage/[0-9A-F]{4}-[0-9A-F]{4}$", mnt) or mnt.startswith("/mnt/media_rw/"):
            kind = "internal" if internal else "SD"
            if (kind, c[1]) in seen or (kind == "internal" and any(x["kind"] == "internal" for x in res)):
                continue
            seen.add((kind, c[1]))
            res.append({"kind": kind, "mount": mnt, "size_gb": int(c[1]) / 1048576, "used_gb": int(c[2]) / 1048576,
                        "free_gb": int(c[3]) / 1048576})
    if re.search(r"public:(8|25[0-9]),", vols) and not re.search(r"public:179,", vols):
        for r in res:                                   # public:8 = USB disk, public:179 = SD card
            if r["kind"] == "SD":
                r["kind"] = "USB"
    return res


def apps(serial):
    t = sh(serial, "dumpsys diskstats; echo @@U; pm list packages -3; echo @@D; pm list packages -d; echo @@A; pm list packages")
    names, a, d, c = (jlist(t, k) for k in ("Package Names", "App Sizes", "App Data Sizes", "Cache Sizes"))
    sizes = {n: {"app": a[i] if i < len(a) else 0, "data": d[i] if i < len(d) else 0, "cache": c[i] if i < len(c) else 0}
             for i, n in enumerate(names)}

    def part(tag, nxt):
        if tag not in t:
            return set()
        seg = t.split(tag)[1].split(nxt)[0] if nxt else t.split(tag)[1]
        return {l[8:].strip() for l in seg.splitlines() if l.startswith("package:")}
    return {"sizes": sizes, "user": part("@@U", "@@D"), "disabled": part("@@D", "@@A"), "all": part("@@A", None)}


def gb(b):
    return f"{b / 1e9:.1f} GB" if b >= 1e9 else f"{b / 1e6:.0f} MB"


def bar(used, size, n=10):
    if not size:
        return ""
    f = round(n * used / size)
    return ("🟥" if used / size > .9 else "🟨" if used / size > .75 else "🟩") * f + "⬜" * (n - f)


GENERIC = {"android", "app", "apps", "mobile", "client", "browser", "phone", "gms", "orca", "katana", "main", "free"}


def label(pkg):
    p = [x for x in pkg.split(".") if x not in ("com", "org", "net", "app", "io", "tv")]
    while len(p) > 1 and (p[-1] in GENERIC or len(p[-1]) <= 3):
        p = p[:-1]
    nick = {"orca": "messenger", "katana": "facebook", "securesms": "signal", "thoughtcrime": "signal"}
    last = pkg.split(".")[-1]
    return nick.get(last, p[-1] if p else last)


def last_seen(serial):
    """Newest older read of a device that isn't connected now."""
    best = None
    files = glob.glob(f"{INV}/debloat_audit/*/devices_inventory_*.json") + \
        glob.glob(os.path.expanduser("~/grokcode/data/catalog/phone_specs/*.json")) + glob.glob(f"{INV}/DATEUP_*/*.json")
    for f in files:
        try:
            d = json.load(open(f))
        except Exception:
            continue
        items = d if isinstance(d, list) else d.get("devices", [d]) if isinstance(d, dict) else []
        for x in items:
            if not isinstance(x, dict) or serial not in (x.get("serial"), x.get("hw_serial")):
                continue
            m = re.search(r"20\d\d-\d\d-\d\d", f)
            when = (x.get("read_at") or (m.group(0) if m else ""))[:10]
            andr = x.get("android") if not isinstance(x.get("android"), dict) else x["android"].get("release")
            andr = andr or (x.get("os") or {}).get("android")
            if when and (not best or when > best["when"]):
                best = {"when": when, "android": andr}
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=f"{INV}/DATEUP_{TODAY}/PHONE_HOME_SPACE_GOME.md")
    a = ap.parse_args()
    uad = json.load(open(UAD_PATH)) if os.path.exists(UAD_PATH) else {}
    sheet = dateup.load_sheet()

    def one(s):
        r = dateup.probe(s, sheet)
        if "error" in r:
            return r
        r["storage"], r["pk"] = storage(s), apps(s)
        return r
    with ThreadPoolExecutor(6) as ex:
        live = [r for r in ex.map(one, dateup.devices()) if "error" not in r]
    byhw, rs = set(), []
    for r in live:
        if r["hw_serial"] not in byhw:
            byhw.add(r["hw_serial"]); rs.append(r)
    rs.sort(key=lambda r: (r["kind"] != "phone", r["name"]))
    phones = [r for r in rs if r["kind"] == "phone"]

    L = ["# 📱🏠 PHONE HOME, SPACE GOME 🚀🪐", "",
         f"_D.A.T.E.U.P. fleet report · {dt.datetime.now():%a %b %-d %Y, %-I:%M %p} · "
         f"{len(phones)} phones + {len(rs) - len(phones)} streamers on adb now · read-only_", "",
         "🔎 ✅ yes · ❌ no · ⚠️ needs a look · 💤 not on adb now · 🟩🟨🟥 space used · `[ADB]` read from the device now · "
         "`[MODEL]` maker / GSMArena figure", ""]

    L += ["## 🛰️ Fleet at a glance", "",
          "| | Device | Android · patch | Update | 🔐 Lock / root | 🔋 Battery | 📶 Wi-Fi | 💾 Free space |",
          "|---|---|---|---|---|---|---|---|"]
    for r in rs:
        o, k, pw = r["os"], r["lock"], r["power"]
        upd = "✅ current" if o["status"] == "current" else f'⚠️ {o["status"].replace("BEHIND: ", "")}'
        lock = f'{ {"locked": "🔒", "UNLOCKED": "🔓"}.get(k["bootloader"], "❔")} {k["bootloader"]} · ' + \
               ("stock" if r["root"]["verdict"] == "stock" else "🧪 " + r["root"]["verdict"])
        bat = (f'{pw["level_pct"]}%' + (f' · health {pw["health_pct"]}%' if pw["health_pct"] else "")) if r["kind"] == "phone" else "🔌 mains"
        space = " · ".join(f'{v["kind"]} {v["free_gb"]:.0f} of {v["size_gb"]:.0f} GB' for v in r["storage"])
        L.append(f'| {"📱" if r["kind"] == "phone" else "📺"} | **{r["name"]}** `{r["hw_serial"]}` | {o["android"]} · '
                 f'{o["security_patch"]} | {upd} | {lock} | {bat} | {"✅" if r["net"]["ssid"] else "❌"} | {space or "-"} |')
    for s in [s for s in KNOWN if s not in byhw]:
        ls = last_seen(s)
        seen = f'last read {ls["when"]}' + (f' · Android {ls["android"]}' if ls.get("android") else "") if ls else "no read on file"
        L.append(f"| 💤 | {KNOWN[s]} `{s}` | {seen} | ⏸️ not on adb | - | - | - | - |")
    L.append("")

    L += ["## 💾🪐 SPACE GOME: storage and SD cards", "",
          "| Device | Volume | Used | Free | Size | Fill | Largest card `[MODEL]` | Expansion `[MODEL]` |",
          "|---|---|---|---|---|---|---|---|"]
    for r in rs:
        sm = sheet.get(r["model"].lower(), {})
        mx = sm.get("max_sd_gb", "")
        mx = ("🚫 no slot" if r["kind"] == "phone" else "-") if mx in ("none", "") else \
             (f"{int(mx) // 1024} TB" if mx.isdigit() and int(mx) >= 1024 else f"{mx} GB")
        for i, v in enumerate(r["storage"]):
            emo = {"internal": "🧠", "SD": "💳", "USB": "🔌"}[v["kind"]]
            L.append(f'| {r["name"] if i == 0 else ""} | {emo} {v["kind"]} | {v["used_gb"]:.1f} GB | **{v["free_gb"]:.1f} GB** | '
                     f'{v["size_gb"]:.0f} GB | {bar(v["used_gb"], v["size_gb"])} {100 * v["used_gb"] / v["size_gb"]:.0f}% | '
                     f'{mx if i == 0 else ""} | {sm.get("expansion", "") if i == 0 else ""} |')
        if not any(v["kind"] != "internal" for v in r["storage"]) and r["kind"] == "phone" and mx != "🚫 no slot":
            L.append("| | 💳 SD | _slot empty_ | | | | | |")
    L.append("")

    L += ["## 📸🛠️ Capabilities", "",
          "| Device | 📸 Cameras `[MODEL]` | 🌀 Gyro | 📡 NFC · UWB | 🧭 Sensors | ⚡ Charging `[MODEL]` | 🎬 Max picture `[ADB]` | 🔊 Sound formats `[ADB]` |",
          "|---|---|---|---|---|---|---|---|"]
    for r in rs:
        sm, rad, av, pw = sheet.get(r["model"].lower(), {}), r["radios"], r["av"], r["power"]
        chg = " · ".join(x for x in [f'{pw["model_fast_charge_w"]} W wired' if pw["model_fast_charge_w"] else "",
                                      f'wireless {pw["model_wireless"]}' if pw["model_wireless"] else ""] if x) or "-"
        pic = (av["max_mode"] or "-") + (f' · {"/".join(av["hdr"])}' if av["hdr"] else "")
        if r["kind"] == "streamer" and av["decoders"]:
            pic += " · " + "/".join(d for d in av["decoders"] if d in ("AV1", "HEVC", "VP9", "Dolby Vision"))
        extra = ", ".join(x for x, on in (("baro", rad["barometer"]), ("compass", rad["compass"])) if on)
        L.append(f'| {r["name"]} | {sm.get("cameras") or "-"} | {"✅" if rad["gyroscope"] else "❌"} | '
                 f'{"✅" if rad["nfc"] else "❌"} · {"✅" if rad["uwb"] else "❌"} | {rad["sensor_count"]}'
                 f'{" (" + extra + ")" if extra else ""} | {chg} | {pic} | {"/".join(av["audio_formats"] or []) or "PCM"} |')
    L.append("")

    want = [("wigle", "📶 WiGLE"), ("gyroflow", "🌀 Gyroflow"), ("opencamera_sensors", "📸 OC Sensors"), ("termux", "⌨️ Termux")]
    L += ["## 🛡️ Errand + safety apps", "", "| Phone | " + " | ".join(w[1] for w in want) + " |", "|---|" + "---|" * len(want)]
    for r in phones:
        cells = ["✅" if r["apps"].get(k) else ("➖ no gyro" if k in dateup.GYRO_APPS and not r["radios"]["gyroscope"] else "❌")
                 for k, _ in want]
        L.append(f'| {r["name"]} | ' + " | ".join(cells) + " |")
    L.append("")

    L += ["## 📦 Apps", "",
          "Sizes from `dumpsys diskstats` (Android's own storage scan, refreshed about once a day). "
          "🗑️ bloat = UAD-ng \"Recommended\" (safe to remove) · 🤔 = \"Advanced\" (probably fine to remove). Nothing was removed.", "",
          "| Device | Installed | Yours | Disabled | 🗑️ Bloat | 🤔 Maybe | Bloat size (app+data+cache) |", "|---|---|---|---|---|---|---|"]
    for r in rs:
        pk = r["pk"]
        on = pk["all"] - pk["disabled"]
        bl = [p for p in on if uad.get(p, {}).get("removal") == "Recommended"]
        mb = [p for p in on if uad.get(p, {}).get("removal") == "Advanced"]
        r["_bloat"] = sorted(bl, key=lambda p: -sum(pk["sizes"].get(p, {}).values()))
        L.append(f'| {r["name"]} | {len(pk["all"])} | {len(pk["user"])} | {len(pk["disabled"])} | {len(bl)} | {len(mb)} | '
                 f'{gb(sum(sum(pk["sizes"].get(p, {}).values()) for p in bl))} |')
    L.append("")

    allu = {}
    for r in phones:
        for p in r["pk"]["user"]:
            allu.setdefault(p, []).append(r)
    tot = lambda p: sum(sum(x["pk"]["sizes"].get(p, {}).values()) for x in allu[p])
    top = sorted(allu, key=lambda p: (-len(allu[p]), -tot(p)))[:40]
    L += ["### 🏆 Top apps on the phones (your installs · app + data + cache on each phone)", "",
          "| App | Package | " + " | ".join(r["name"] for r in phones) + " |", "|---|---|" + "---|" * len(phones)]
    for p in top:
        cells = []
        for r in phones:
            z = r["pk"]["sizes"].get(p)
            if p not in r["pk"]["user"]:
                cells.append("·")
            elif z:
                cells.append(f'✅ {gb(z["app"] + z["data"] + z["cache"])}' + (f' (🧹 {gb(z["cache"])} cache)' if z["cache"] > 50e6 else ""))
            else:
                cells.append("✅")
        L.append(f"| {label(p)} | `{p}` | " + " | ".join(cells) + " |")
    L.append("")

    L += ["### 🐘 Biggest app data + cache per device", ""]
    for r in rs:
        sz = r["pk"]["sizes"]
        big = [p for p in sorted(sz, key=lambda p: -(sz[p]["data"] + sz[p]["cache"]))[:8] if sz[p]["data"] + sz[p]["cache"] > 0]
        L.append(f'- **{r["name"]}:** ' + (" · ".join(
            f'{label(p)} {gb(sz[p]["data"])}' + (f' + 🧹 {gb(sz[p]["cache"])}' if sz[p]["cache"] > 20e6 else "") for p in big)
            or "_no size scan on this device_"))
        if r["_bloat"]:
            L.append("  - 🗑️ biggest bloat: " + ", ".join(f'`{p}`' + (f' {gb(sum(sz[p].values()))}' if p in sz else "")
                                                       for p in r["_bloat"][:8]))
    L += ["", "---", "Made by `phone-net-I.C.K.S./scripts/dateup/space_gome.py` (read-only). Cameras, largest card and "
          "expansion come from `model_sheet.tsv` (maker / GSMArena figures: check before buying)."]
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    open(a.out, "w").write("\n".join(L) + "\n")
    print(a.out)


if __name__ == "__main__":
    main()
