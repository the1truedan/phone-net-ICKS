"""Rate, ETA and offload hints for the job board (Dan 2026-11-27: "job board - no rate yet? some jobs for plates should
have an eta based on the speed test runs. i'd like to get better eta of jobs on job board. and stale have refresh button.
and check for offloading? openvino and mac gpu jobs???").

Meter.enrich(jobs) adds to each /api/jobs_truth row:
  meter   = {done, total, pct, rate, unit, rtf, eta_s, eta_clock, src, note}
            rate comes from the job's own log over the last 30-60 min (src "log, last N min"); when the log is too young it
            falls back to a seeded speed from the 11/26 speed tests (speed_seeds.json next to eta_history.json; src
            "est. from speed test").
  frozen  = "frozen for heat ..." when the MRGPU job guard (~/mrgpu_job_guard.log on MRGPU) has the job scopes frozen,
            or the NUC feeder is holding for heat. A frozen job is not called stale.
  offload = [{host, how, speed, ok, why, script}] which other machine could take part of this job right now, from the
            seed speeds and the live host state (swap, disk, temps, UPS, GPU busy). Suggestions only: nothing is started.
Host state is probed over ssh in a background thread every HOST_PROBE_S and cached; log parses are cached by file size.
"""
import glob, json, os, re, subprocess, threading, time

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
SEEDS_PATH = os.path.join(HERE, "speed_seeds.json")
DEEP = _lp("deep_dir", DATA2 + "/deep")
POOL = _lp("tower_pool", "/srv/pool")
HOST_PROBE_S = 90
TS = re.compile(r"^\s*(20\d\d[-/]\d\d[-/]\d\d \d\d:\d\d:\d\d)")

# Measured 2026-11-26 (speed tests and tonight's runs). Edit speed_seeds.json to change them; these are the defaults.
DEFAULT_SEEDS = {
    "_note": "Seed speeds from the 2026-11-26 speed tests. Used when a job's log is too young for a measured rate.",
    "yolo26_mrgpu_clips_h": 4600,        # YOLO26-L on MRGPU, Blink clips (34 frames/s)
    "yolo26_m4rv_mps_clips_h": 400,      # M4RV MPS
    "yolo26_nuc_openvino_clips_h": 340,  # NUC OpenVINO on the UHD 620 iGPU
    "canary_mrgpu_rtf": 0.024,           # 0.014-0.034 incl. prep
    "canary_m4rv_rtf": 0.028,
    "canary_avg_audio_min": 6.0,         # used only until the log has batches
    "bodycam_min_per_video_h": 40,
    "nuc_plate_s_per_clip": 7,
    "nuc_whisper_x_realtime": 0.27,
    "nuc_whisper_avg_audio_min": 4.0,
    "nuc_igpu_last_test_peak_c": 98,     # 11/26 plate test on the desk; the NUC is not cold-closeted yet
    "guards": {"m4rv_swap_gb": 5, "m4rv_disk_gb": 60, "nuc_temp_c": 80, "mrgpu_tctl_c": 88, "tower_ups_pct": 50,
               "min_mem_gb": 4},
}


def load_seeds():
    s = json.loads(json.dumps(DEFAULT_SEEDS))
    try:
        user = json.load(open(SEEDS_PATH))
        g = dict(s["guards"], **user.get("guards", {}))
        s.update(user); s["guards"] = g
    except FileNotFoundError:
        try: json.dump(DEFAULT_SEEDS, open(SEEDS_PATH, "w"), indent=1)
        except OSError: pass
    except Exception: pass
    return s


def _ts(line):
    m = TS.match(line)
    if not m: return None
    try: return time.mktime(time.strptime(m.group(1).replace("/", "-"), "%Y-%m-%d %H:%M:%S"))
    except ValueError: return None


def _tail(path, nbytes=200_000):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - nbytes))
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def _hm(s):
    if s is None: return ""
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{max(1, s // 60)} min"


def _clock(eta_s):
    if eta_s is None: return ""
    t = time.time() + eta_s
    same = time.strftime("%F") == time.strftime("%F", time.localtime(t))
    return time.strftime("%H:%M" if same else "%a %H:%M", time.localtime(t))


def _sh(cmd, timeout=25):
    try: return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception: return ""


def _ssh(host, cmd, timeout=25):
    return _sh(["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, cmd], timeout)


class Meter:
    def __init__(self):
        self._cache = {}           # key -> (stamp, value)
        self._hosts = {}           # host -> dict, from the probe thread
        self._hosts_at = 0
        self._thread = None
        self._lock = threading.Lock()

    # ---------- caches ----------
    def _cached(self, key, stamp, fn):
        c = self._cache.get(key)
        if c and c[0] == stamp: return c[1]
        v = fn(); self._cache[key] = (stamp, v); return v

    def forget(self, log=""):
        """Recheck: drop cached parses (all, or one log's) so the next read is fresh."""
        if not log: self._cache.clear(); return
        for k in [k for k in self._cache if log in str(k)]: self._cache.pop(k, None)

    def _fsig(self, path):
        try: st = os.stat(path); return (st.st_size, int(st.st_mtime))
        except OSError: return None

    def _count_lines(self, path):
        return self._cached(("lines", path), self._fsig(path), lambda: self._wc(path))

    @staticmethod
    def _wc(path):
        n = 0
        try:
            with open(path, "rb") as f:
                for blk in iter(lambda: f.read(1 << 20), b""): n += blk.count(b"\n")
        except OSError: return None
        return n

    def _glob_count(self, pattern, ttl=60):
        return self._cached(("glob", pattern), int(time.time() // ttl), lambda: len(glob.glob(pattern)))

    # ---------- host state (background) ----------
    def _ensure_probe(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._probe_loop, daemon=True); self._thread.start()

    def _probe_loop(self):
        while True:
            try: self.probe_hosts()
            except Exception: pass
            time.sleep(HOST_PROBE_S)

    def probe_hosts(self):
        h = {}
        # M4RV (this Mac)
        m = {}
        sw = re.search(r"used = ([\d.]+)M", _sh(["/usr/sbin/sysctl", "vm.swapusage"], 10))
        m["swap_gb"] = round(float(sw.group(1)) / 1024, 1) if sw else None
        df = _sh(["/bin/df", "-g", "/"], 10).splitlines()
        try: m["disk_gb"] = int(df[-1].split()[3])
        except Exception: m["disk_gb"] = None
        th = _sh(["/usr/bin/pmset", "-g", "therm"], 10)
        lim = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", th)
        m["thermal"] = "warning" if (re.search(r"(?i)(thermal|performance) warning level\s*=\s*[1-9]", th) or (lim and int(lim.group(1)) < 100)) else "ok"
        io = _sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], 10)
        g = re.search(r'"Device Utilization %"=(\d+)', io); m["gpu_pct"] = int(g.group(1)) if g else None
        h["m4rv"] = m
        # MRGPU
        out = _ssh("mrgpu", "sensors 2>/dev/null | awk '/Tctl/{print \"tctl\", $2}'; free -m | awk '/^Mem:/{print \"mem\", $7}/^Swap:/{print \"swap\", $3}';"
                            " df -BG / | awk 'NR==2{print \"disk\", $4}'; nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu /';"
                            " echo GUARD; tail -n 400 ~/mrgpu_job_guard.log 2>/dev/null")
        h["mrgpu"] = self._parse_linux(out) if out else {"reachable": False}
        # NUC
        out = _ssh("nuc", "for z in /sys/class/thermal/thermal_zone*; do [ \"$(cat $z/type)\" = x86_pkg_temp ] && echo pkg $(( $(cat $z/temp) / 1000 )); done;"
                          " free -m | awk '/^Mem:/{print \"mem\", $7}/^Swap:/{print \"swap\", $3}'; df -BG / | awk 'NR==2{print \"disk\", $4}';"
                          " docker ps --format '{{.Names}}' 2>/dev/null | grep '^nucplates' | sed 's/^/ctr /'")
        h["nuc"] = self._parse_linux(out) if out else {"reachable": False}
        # Tower
        out = _ssh("tower", "apcaccess 2>/dev/null | awk -F': *' '/LOADPCT/{print \"ups\", int($2)}'; free -m | awk '/^Mem:/{print \"mem\", $7}/^Swap:/{print \"swap\", $3}';"
                            " df -BG " + POOL + " | awk 'NR==2{print \"disk\", $4}'; nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu /';"
                            " pgrep -fc '[b]link_plate_batch.py' | sed 's/^/plates /'")
        h["tower"] = self._parse_linux(out) if out else {"reachable": False}
        with self._lock:
            self._hosts, self._hosts_at = h, time.time()
        return h

    @staticmethod
    def _parse_linux(out):
        r = {"reachable": True, "ctr": []}
        lines = out.splitlines()
        gi = lines.index("GUARD") if "GUARD" in lines else len(lines)
        for ln in lines[:gi]:
            f = ln.split(None, 1)
            if len(f) < 2: continue
            k, v = f
            try:
                if k == "tctl": r["tctl"] = float(re.sub(r"[^\d.]", "", v))
                elif k == "pkg": r["temp_c"] = int(v)
                elif k == "mem": r["mem_gb"] = round(int(v) / 1024, 1)
                elif k == "swap": r["swap_gb"] = round(int(v) / 1024, 1)
                elif k == "disk": r["disk_gb"] = int(re.sub(r"\D", "", v))
                elif k == "gpu": u, a, b = [x.strip() for x in v.split(",")]; r["gpu_pct"] = int(u); r["gpu_mem"] = f"{int(a) // 1024}/{int(b) // 1024} GB"
                elif k == "ups": r["ups"] = int(v)
                elif k == "plates": r["plates"] = int(v)
                elif k == "ctr": r["ctr"].append(v.strip())
            except (ValueError, IndexError): pass
        guard = lines[gi + 1:]
        if guard:
            r["guard"] = Meter._guard_state(guard)
        return r

    @staticmethod
    def _guard_state(lines):
        """MRGPU job guard: frozen now for heat / memory, since when, and how many freezes in the last hour."""
        heat = mem = None; n_hour = 0; now = time.time(); last_t = None
        for ln in lines:
            t = _ts(ln)
            if t is None: continue
            if "HOT Tctl" in ln:
                heat = (t, re.search(r"Tctl (\d+)C", ln).group(1) if re.search(r"Tctl (\d+)C", ln) else "?")
                if now - t <= 3600: n_hour += 1
            elif "cool Tctl" in ln: heat = None
            elif "LOW MEM" in ln:
                mem = (t, (re.search(r"LOW MEM (\d+)", ln) or [None, "?"])[1])
                if now - t <= 3600: n_hour += 1
            elif "mem ok" in ln: mem = None
            last_t = t
        return {"heat": heat, "mem": mem, "freezes_1h": n_hour, "last_t": last_t}

    def hosts(self):
        self._ensure_probe()
        with self._lock:
            return dict(self._hosts), self._hosts_at

    # ---------- per job parsers ----------
    def enrich(self, jobs):
        seeds = load_seeds()
        hosts, _ = self.hosts()
        self._last_jobs = list(jobs)
        for j in jobs:
            try:
                m = self.measure(j, seeds, hosts)
            except Exception as ex:
                m = {"note": f"meter error: {ex}"[:120]}
            if m: j["meter"] = m
            fr = self.frozen(j, hosts, m or {})
            if fr:
                j["frozen"] = fr
                if j.get("state") == "stale": j["state"] = "frozen (heat)" if "heat" in fr else "frozen (memory)"
            try:
                off = self.offload(j, seeds, hosts, m or {})
            except Exception:
                off = []
            if off: j["offload"] = off
        return jobs

    def kind(self, j):
        lg = os.path.basename(j.get("log") or ""); key = j.get("key") or ""
        if "canary_all" in key or lg.startswith("canary_all") or lg.startswith("canary_m4rv"):
            return "canary_m4rv" if (lg.startswith("canary_m4rv") or j.get("host") == "mac") else "canary"
        if lg.startswith("yolo26_full") or "yolo26_full_run" in key: return "yolo26_full"
        if lg.startswith("bodycam_yolo26") and "smoke" not in lg: return "bodycam"
        if lg.startswith("blink_plates_shard") or "blink_plates_tower_night" in key: return "blink_shard"
        if lg.startswith("nuc_plates"): return "nuc_plates"
        if lg.startswith("nuc_transcribe"): return "nuc_tx"
        if lg.startswith("gdrive") or "rclone" in key: return "rclone"
        return "generic"

    def measure(self, j, seeds, hosts):
        log = j.get("log") or ""
        if not log or not os.path.exists(log): return None
        k = self.kind(j)
        sig = self._fsig(log)
        lines = self._cached(("tail", log), sig, lambda: _tail(log))
        fn = getattr(self, "_m_" + k, self._m_generic)
        m = fn(j, lines, seeds, hosts) or {}
        if not m: return None
        m["kind"] = k
        if m.get("total") and m.get("done") is not None:
            m["done"] = min(m["done"], m["total"])
            m["pct"] = round(100 * m["done"] / m["total"], 1)
            if m.get("eta_s") is None and m.get("rate"):
                m["eta_s"] = int((m["total"] - m["done"]) / m["rate"] * 3600)
        m["eta_clock"] = _clock(m.get("eta_s"))
        m["eta_txt"] = _hm(m.get("eta_s"))
        return m

    @staticmethod
    def _window_rate(points, window=3600, min_span=900):
        """points = [(t_end, n_items, t_start)] newest last. -> (items/h, minutes covered) over the last `window` s of
        wall time, or (None, 0) if the covered span is under min_span."""
        now = time.time()
        pts = [p for p in points if now - p[0] <= window]
        if not pts: return None, 0
        span = pts[-1][0] - min(p[2] for p in pts)
        if span < min_span: return None, int(span / 60)
        return sum(p[1] for p in pts) * 3600 / span, int(span / 60)

    @staticmethod
    def _since_restart(lines):
        idx = max([i for i, ln in enumerate(lines) if "RESTART" in ln] or [0])
        return lines[idx:]

    def _m_canary(self, j, lines, seeds, hosts, lane="mrgpu"):
        total = None
        for ln in lines:
            mm = re.search(r"todo (\d+) of (\d+)", ln)
            if mm: total = int(mm.group(2))
        total = total or 9778
        done = self._glob_count(os.path.join(DEEP, "canary", "*.canary1b2.json"))
        pts, aud, tot_s, all_aud = [], 0.0, 0.0, []
        for ln in lines:
            mm = re.search(r"batch \d+: (\d+)/(\d+) done, ([\d.]+) audio min, prep (\d+)s, total (\d+)s", ln)
            t = _ts(ln)
            if mm and t:
                pts.append((t, int(mm.group(1)), t - int(mm.group(5)))); all_aud.append(float(mm.group(3)) / max(1, int(mm.group(1))))
                if time.time() - t <= 3600: aud += float(mm.group(3)); tot_s += int(mm.group(5))   # RTF over the same 60 min
        rate, mins = self._window_rate(pts, 3600, 600)
        rtf = round(tot_s / (aud * 60), 3) if aud else None
        last = next((x for x in reversed(lines) if x.strip()), "")
        note = ""
        if re.search(r"waiting", last): note = "now: " + re.sub(r"^20\S+ ", "", last)[:90]
        src = f"log, last {mins} min" if rate is not None else ("waiting (lane guard)" if note else "")
        if rate is None and not note:
            per_audio = (sum(all_aud) / len(all_aud)) if all_aud else seeds["canary_avg_audio_min"]
            r_ = seeds["canary_m4rv_rtf" if lane == "m4rv" else "canary_mrgpu_rtf"]
            rate = 3600 / (r_ * per_audio * 60) if per_audio else None; src = "est. from speed test"; rtf = rtf or r_
        if note and rate is None: rate = 0.0
        # both lanes share one queue: the ETA uses the sum of the lanes that are moving now
        other = self._other_canary_rate(lane, seeds)
        both = (rate or 0) + (other or 0)
        eta = int((total - done) / both * 3600) if both else None
        m = {"done": done, "total": total, "rate": round(rate, 1) if rate is not None else None, "unit": "recordings/h",
             "rtf": rtf, "src": src, "eta_s": eta, "note": note}
        if other: m["note"] = (m["note"] + " · " if m["note"] else "") + f"ETA counts the other lane too (+{other:.0f}/h)"
        return m

    def _other_canary_rate(self, lane, seeds):
        log = glob.glob(_lp("log_clog", DATA2 + "/logs") + "/" + ("canary_all_*.log" if lane == "m4rv" else "canary_m4rv_*.log"))
        log = max(log, key=os.path.getmtime) if log else ""
        if not log or time.time() - os.path.getmtime(log) > 1800: return 0
        lines = self._cached(("tail", log), self._fsig(log), lambda: _tail(log))
        last = next((x for x in reversed(lines) if x.strip()), "")
        if "waiting" in last: return 0
        pts = []
        for ln in lines:
            mm = re.search(r"batch \d+: (\d+)/\d+ done, [\d.]+ audio min, prep \d+s, total (\d+)s", ln); t = _ts(ln)
            if mm and t: pts.append((t, int(mm.group(1)), t - int(mm.group(2))))
        r, _ = self._window_rate(pts, 3600, 600)
        return r or 0

    def _m_canary_m4rv(self, j, lines, seeds, hosts):
        return self._m_canary(j, lines, seeds, hosts, lane="m4rv")

    def _m_yolo26_full(self, j, lines, seeds, hosts):
        d = os.path.join(DEEP, "road_sage", re.sub(r"\.log$", "", os.path.basename(j["log"])))
        done = self._count_lines(os.path.join(d, "DETECT.jsonl"))
        total = self._count_lines(os.path.join(d, "ALL.tsv")) or 121140
        pts = []
        for ln in self._since_restart(lines):
            mm = re.search(r"batch done: (\d+) clips, (\d+) frames, (\d+) s, ([\d.]+) frames/s", ln); t = _ts(ln)
            if mm and t: pts.append((t, int(mm.group(1)), t - int(mm.group(3))))
        rate, mins = self._window_rate(pts, 3600, 600)
        src = f"log, last {mins} min"
        fps = None
        if pts:
            mm = re.search(r"([\d.]+) frames/s", next(x for x in reversed(lines) if "batch done" in x)); fps = mm and float(mm.group(1))
        if rate is None:
            rate = seeds["yolo26_mrgpu_clips_h"]; src = "est. from speed test"
        m = {"done": done, "total": total, "rate": round(rate), "unit": "clips/h", "src": src, "note": f"{fps:.0f} frames/s last batch" if fps else ""}
        return m

    def _m_bodycam(self, j, lines, seeds, hosts):
        date = re.search(r"(\d{4}-\d\d-\d\d)", os.path.basename(j["log"]))
        out = os.path.join(DEEP, "road_sage", f"bodycam_yolo26_{date.group(1)}") if date else ""
        hours, clips = {}, {}
        try:
            for ln in open(os.path.join(out, "CLIPS.tsv")).read().splitlines()[1:]:
                f = ln.split("\t")
                hours[f[0]] = hours.get(f[0], 0) + float(f[2]) / 3600; clips[f[0]] = clips.get(f[0], 0) + 1
        except Exception:
            return None
        done_days = {d for d in hours if os.path.exists(os.path.join(out, "days", d, "DONE"))}
        cur = None
        for ln in self._since_restart(lines):
            mm = re.search(r" (\d{8}): (\d+) clips, ([\d.]+) h", ln)
            if mm: cur = mm.group(1)
        part = 0.0
        if cur and cur not in done_days:
            n = self._count_lines(os.path.join(out, "days", cur, "DETECT.jsonl")) or 0
            part = hours.get(cur, 0) * min(1, n / max(1, clips.get(cur, 1)))
        left_h = sum(h for d, h in hours.items() if d not in done_days) - part
        tot_h = sum(hours.values())
        # measured: day start line -> that day's "SUMMARY: k/N days done" line, minutes per video hour
        per, start = [], None
        for ln in lines:
            t = _ts(ln); mm = re.search(r" (\d{8}): (\d+) clips, ([\d.]+) h", ln)
            if mm and t: start = (t, float(mm.group(3)))
            elif ("RESTART" in ln or "STOP file" in ln): start = None
            elif ln.startswith("SUMMARY:") and start and start[1] >= 0.3:
                st = self._summary_t(lines, ln) or None
                if st: per.append(((st - start[0]) / 60) / start[1])
                start = None
        per = [p for p in per if 5 < p < 300][-3:]
        if per: mpv = sum(per) / len(per); src = f"log, last {len(per)} days measured"
        else: mpv = seeds["bodycam_min_per_video_h"]; src = "est. from speed test"
        eta = int(left_h * mpv * 60)
        return {"done": round(tot_h - left_h, 2), "total": round(tot_h, 2), "rate": round(60 / mpv, 2), "unit": "video h per h",
                "src": src, "eta_s": eta, "note": f"{len(done_days)}/{len(hours)} days done, {left_h:.1f} video h left, {mpv:.0f} min per video hour" + (f", now {cur}" if cur else "")}

    @staticmethod
    def _summary_t(lines, summary_line):
        """SUMMARY lines carry no time: use the next timestamped line after it (the next day's start line follows at once)."""
        i = lines.index(summary_line)
        for ln in lines[i + 1:i + 6]:
            t = _ts(ln)
            if t: return t
        return None

    def _m_blink_shard(self, j, lines, seeds, hosts):
        pts, done, total, last_ups, prev_t = [], None, None, None, None
        for ln in lines:
            t = _ts(ln); mm = re.search(r"shard\d+ UPS (\d+)% done (\d+) of (\d+)", ln)
            if mm and t:
                d_ = int(mm.group(2))
                if done is not None and prev_t and d_ >= done: pts.append((t, d_ - done, prev_t))
                done, total, prev_t = d_, int(mm.group(3)), t
            mu = re.search(r"UPS (\d+)%", ln)
            if mu: last_ups = int(mu.group(1))
        last = next((x for x in reversed(lines) if x.strip()), "")
        note = ""
        if "waiting" in last: note = f"waiting for Tower UPS < 50% (now {last_ups}%)" if last_ups is not None else "now: " + last[20:110]
        if done is None:
            sh_ = re.search(r"shard(\d+)", os.path.basename(j["log"]))
            done, total = self._tower_shard_counts(sh_.group(1) if sh_ else "6")
        rate, mins = self._window_rate(pts, 3600, 600)
        m = {"done": done, "total": total, "rate": round(rate) if rate else (0.0 if note else None), "unit": "clips/h",
             "src": f"log, last {mins} min" if rate else "", "note": note}
        if not rate and not note: m["note"] = "no rate yet (worker has not reported)"
        return m

    def _tower_shard_counts(self, shard):
        def get():
            E = _lp("tower_plates_dir", POOL + "/plates")
            o = _ssh("tower", f"ls {E}/shard{shard}/clips 2>/dev/null | grep -c .; sort -u {E}/shard{shard}/out/DONE.txt 2>/dev/null | grep -c .", 20).split()
            try: return int(o[1]), int(o[0])
            except Exception: return None, None
        return self._cached(("tower_shard", shard), int(time.time() // 600), get)

    def _m_nuc_plates(self, j, lines, seeds, hosts):
        pts, done, total = [], None, None
        for ln in lines:
            t = _ts(ln); mm = re.search(r"MERGED (\d+) done", ln)
            if mm and t: pts.append((t, int(mm.group(1)), t - 600))
            mm = re.search(r"plate shards done (\d+) of (\d+)", ln)
            if mm: done, total = int(mm.group(1)), int(mm.group(2))
        rate, mins = self._window_rate(pts, 3600, 900)
        src = f"log, last {mins} min"
        if rate is None: rate = 3600 / seeds["nuc_plate_s_per_clip"]; src = "est. from speed test"
        last = next((x for x in reversed(lines) if x.strip()), "")
        return {"done": done, "total": total, "rate": round(rate), "unit": "clips/h", "src": src,
                "note": ("now: " + last[20:110]) if re.search(r"C >= \d+ C|not claiming", last) else ""}

    def _m_nuc_tx(self, j, lines, seeds, hosts):
        pts, x_rt, left, done = [], None, None, 0
        claim_min = []
        for ln in lines:
            t = _ts(ln)
            mm = re.search(r"MERGED (\d+) done, \d+ released in (\d+)s \(([\d.]+)x realtime\)", ln)
            if mm and t: pts.append((t, int(mm.group(1)), t - int(mm.group(2)))); x_rt = float(mm.group(3)); done += int(mm.group(1))
            mm = re.search(r"still without turbo: (\d+)", ln)
            if mm: left = int(mm.group(1))
            mm = re.search(r"claimed (\d+) recordings, ([\d.]+) min of audio", ln)
            if mm: claim_min.append(float(mm.group(2)) / max(1, int(mm.group(1))))
        rate, mins = self._window_rate(pts, 3 * 3600, 1800)     # one batch is ~30-60 min, so a 3 h window
        src = f"log, last {mins} min"
        if rate is None:
            avg = (sum(claim_min) / len(claim_min)) if claim_min else seeds["nuc_whisper_avg_audio_min"]
            rate = 3600 * seeds["nuc_whisper_x_realtime"] / (avg * 60); src = "est. from speed test"; x_rt = x_rt or seeds["nuc_whisper_x_realtime"]
        m = {"done": None, "total": None, "rate": round(rate, 1), "unit": "recordings/h", "rtf_x": x_rt, "src": src,
             "eta_s": int(left / rate * 3600) if left and rate else None, "note": f"{left} recordings left" if left is not None else ""}
        return m

    def _m_rclone(self, j, lines, seeds, hosts):
        unit = {"KiB": 1 / 1024 ** 2, "MiB": 1 / 1024, "GiB": 1, "TiB": 1024, "B": 1 / 1024 ** 3}
        rates, last = [], None
        for ln in lines:
            mm = re.search(r"([\d.]+) (\w?i?B) / ([\d.]+) (\w?i?B), (\d+)%, ([\d.]+) (\w?i?B)/s, ETA (\S+)", ln); t = _ts(ln)
            if mm:
                last = mm
                if t and time.time() - t <= 3600: rates.append(float(mm.group(6)) * unit.get(mm.group(7), 0) * 1024)  # MiB/s
        cur = next((x for x in reversed(lines) if re.search(r"\bCOPY\b", x)), "")
        if not last: return {"note": ("now: " + cur[20:100]) if cur else ""}
        a = float(last.group(1)) * unit.get(last.group(2), 0); b = float(last.group(3)) * unit.get(last.group(4), 0)
        eta = last.group(8); es = 0
        for v, u in re.findall(r"(\d+)([hms])", eta): es += int(v) * {"h": 3600, "m": 60, "s": 1}[u]
        r = sum(rates) / len(rates) if rates else None
        return {"done": round(a, 2), "total": round(b, 2), "rate": round(r * 3600 / 1024, 2) if r else None, "unit": "GiB/h",
                "src": "rclone stats, last 60 min avg" if r else "rclone stats", "eta_s": es or None,
                "note": (f"current item; {r:.2f} MiB/s avg" if r else "current item") + (" · " + cur[20:80] if cur else "")}

    def _m_generic(self, j, lines, seeds, hosts):
        pts, done, total, prev_t = [], None, None, None
        for ln in lines:
            t = _ts(ln)
            mm = re.search(r"\bdone (\d+) of (\d+)|\b(\d+) of (\d+) done\b", ln)
            if mm and t:
                d_, T = int(mm.group(1) or mm.group(3)), int(mm.group(2) or mm.group(4))
                if done is not None and d_ > done and T == total: pts.append((t, d_ - done, prev_t))
                done, total, prev_t = d_, T, t
        if done is None: return None
        rate, mins = self._window_rate(pts, 3600, 600)
        return {"done": done, "total": total, "rate": round(rate, 1) if rate else None, "unit": "items/h", "src": f"log, last {mins} min" if rate else ""}

    # ---------- frozen / offload ----------
    def frozen(self, j, hosts, m):
        if j.get("host") == "linux":
            g = (hosts.get("mrgpu") or {}).get("guard") or {}
            if g.get("heat"):
                return f"frozen for heat by the MRGPU job guard (Tctl {g['heat'][1]} C at {time.strftime('%H:%M', time.localtime(g['heat'][0]))}; thaws at <= 82 C)"
            if g.get("mem"):
                return f"frozen for memory by the MRGPU job guard ({g['mem'][1]} GB free at {time.strftime('%H:%M', time.localtime(g['mem'][0]))}; thaws > 10 GB)"
            if g.get("freezes_1h", 0) >= 3:
                if m is not None: m["note"] = ((m.get("note") or "") + f" · heat-frozen {g['freezes_1h']}x in the last hour (slower than the rate shows)").lstrip(" ·")
        if j.get("host") == "nuc" and re.search(r"C >= \d+ C|not claiming", j.get("last") or ""):
            return "held for heat (NUC feeder waits for the package to cool)"
        return ""

    def offload(self, j, seeds, hosts, m):
        k = self.kind(j)
        if j.get("state") not in ("running", "stale", "frozen (heat)", "frozen (memory)") and "queued" not in (j.get("state") or ""): return []
        if not hosts: return [{"host": "-", "how": "host state not read yet (first probe runs within 90 s)", "ok": None}]
        g = seeds["guards"]; out = []
        M, N, T, R = (hosts.get(x) or {} for x in ("m4rv", "nuc", "tower", "mrgpu"))

        def m4rv_ok():
            why = []
            if M.get("swap_gb") is not None and M["swap_gb"] > g["m4rv_swap_gb"]: why.append(f"swap {M['swap_gb']} GB > {g['m4rv_swap_gb']} guard")
            if M.get("disk_gb") is not None and M["disk_gb"] < g["m4rv_disk_gb"]: why.append(f"internal disk {M['disk_gb']} GB < {g['m4rv_disk_gb']}")
            if M.get("thermal") == "warning": why.append("thermal warning")
            if (M.get("gpu_pct") or 0) >= 60: why.append(f"GPU {M['gpu_pct']}% busy")
            return (not why), ", ".join(why) or f"swap {M.get('swap_gb')} GB, disk {M.get('disk_gb')} GB, GPU {M.get('gpu_pct')}%"

        def nuc_ok(gpu=False):
            if not N.get("reachable"): return False, "unreachable"
            why = []
            if (N.get("temp_c") or 0) >= g["nuc_temp_c"]: why.append(f"package {N['temp_c']} C >= {g['nuc_temp_c']}")
            if gpu and seeds.get("nuc_igpu_last_test_peak_c", 0) >= 97: why.append(f"{seeds['nuc_igpu_last_test_peak_c']} C in the last iGPU test (desk, not the cold closet)")
            busy = [c for c in N.get("ctr", [])]
            if busy: why.append("busy: " + ", ".join(busy)[:60])
            if (N.get("mem_gb") or 99) < g["min_mem_gb"]: why.append(f"{N['mem_gb']} GB free RAM")
            return (not why), ", ".join(why) or f"package {N.get('temp_c')} C, {N.get('mem_gb')} GB free"

        def mrgpu_ok():
            if not R.get("reachable"): return False, "unreachable"
            why = []
            if (R.get("gpu_pct") or 0) >= 80: why.append(f"GPU {R['gpu_pct']}% busy")
            if (R.get("tctl") or 0) >= g["mrgpu_tctl_c"]: why.append(f"Tctl {R['tctl']:.0f} C")
            return (not why), ", ".join(why) or f"GPU {R.get('gpu_pct')}%, Tctl {R.get('tctl')}"

        def add(host, how, speed, okwhy, script=""):
            out.append({"host": host, "how": how, "speed": speed, "ok": okwhy[0], "why": okwhy[1], "script": script})

        if k == "yolo26_full":
            add("M4RV", "YOLO26 MPS", f"+{seeds['yolo26_m4rv_mps_clips_h']}/h", m4rv_ok(), "scripts/yolo26_full_detect.py --device mps")
            add("NUC", "YOLO26 OpenVINO iGPU", f"+{seeds['yolo26_nuc_openvino_clips_h']}/h", nuc_ok(gpu=True), "no NUC YOLO26 lane script yet (nuc_plate_feeder.sh pattern)")
        elif k in ("canary", "canary_m4rv"):
            if k == "canary":
                ok = m4rv_ok()
                add("M4RV", "Canary MPS lane", f"RTF {seeds['canary_m4rv_rtf']}", (False, "lane already announced on the board") if self._lane_on_board(j, "canary_m4rv") else ok,
                    "scripts/canary_all.py --local mps --host m4rv")
            else:
                ok = m4rv_ok()
                if not ok[0]: add("M4RV", "this lane's own guard", "", ok)
        elif k == "blink_shard":
            sp = int(3600 / seeds["nuc_plate_s_per_clip"])
            add("NUC", "plate worker (iGPU)", f"+{sp}/h", nuc_ok(), "scripts/nuc_plate_feeder.sh")
            ups = T.get("ups")
            if ups is not None: out.append({"host": "Tower", "how": "this job's UPS gate", "speed": "", "ok": ups < g["tower_ups_pct"], "why": f"UPS {ups}% (starts < {g['tower_ups_pct']}%)", "script": ""})
        elif k == "bodycam":
            add("M4RV", "YOLO26 MPS on long video", f"~{int(100 * seeds['yolo26_m4rv_mps_clips_h'] / seeds['yolo26_mrgpu_clips_h'])}% of MRGPU speed", m4rv_ok(), "no body cam M4RV lane script yet (bodycam_yolo26_run.sh DAYS=...)")
        elif k == "nuc_tx":
            add("MRGPU", "deep_all_transcribe.py (GPU)", "", mrgpu_ok(), "MRGPU skips NUC claims (deep_all/claims/<hash12>.nuc)")
            add("M4RV", "deep_all_m4rv.py", "", m4rv_ok(), "scripts/deep_all_m4rv.py")
        elif k == "nuc_plates":
            add("Tower", "blink_plates_tower_night.sh (CPU, UPS-gated)", "", ((T.get("ups") or 999) < g["tower_ups_pct"], f"UPS {T.get('ups')}%"), "scripts/blink_plates_tower_night.sh")
        return out

    def _lane_on_board(self, j, kind):
        return any(self.kind(x) == kind for x in getattr(self, "_last_jobs", []))
