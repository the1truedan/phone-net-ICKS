#!/usr/bin/env python3
"""phone-net I.C.K.S. job board: a local page that shows the GPU transcription queues and can pause, resume, start or stop them.

Stdlib only. Binds to 127.0.0.1. Every control call needs the per-run token that is printed at start and embedded in the page,
so another website cannot trigger it. Paths and hosts come from config/jobboard.toml (git-ignored); per-queue purpose notes and
any local report pages come from files that config points at, so nothing case-specific lives in this code.

    python3 stack/jobboard/jobboard.py [--config config/jobboard.toml] [--port 8797] [--dry-run]
"""
import argparse
import threading, csv, glob, html, json, os, re, secrets, shlex, shutil, statistics, subprocess, sys, time, tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import calendar, fnmatch, hashlib, signal, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from eta_offload import Meter, load_seeds   # 2026-11-27: rate / ETA / offload hints per announced job (stack/jobboard/eta_offload.py)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO = ROOT

def _lp(key, default):
    """Machine-specific paths live in config/local_paths.json (git-ignored), never in the public source."""
    try:
        with open(os.path.join(_REPO, "config", "local_paths.json")) as f:
            return json.load(f).get(key, default)
    except Exception:
        return default


DATA2 = _lp("data_root", os.path.expanduser("~/phone-net-data"))
TOKEN = secrets.token_urlsafe(18)
SAFE_LOG = re.compile(r"^(\d\d:\d\d:\d\d \w+: (ok|FAIL|SKIP_LONG \d+min)|\w{3} \w{3} +\d+ [\d:]+ \w+ \d{4} (STAGE \w+|\w+_DONE|EXTRACT_FAIL \w+))")
START_LINE = re.compile(r"^(\d\d:\d\d:\d\d) (\w+): ")


def load_toml(path):
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def load_registry(path):
    """Queue registry, tolerant of a repeated [queue.X] header (2026-10-29: a hand-added note reused a placeholder's name
    and the strict parse stopped the board from starting). The LATER entry wins; earlier copies are skipped and logged."""
    try:
        return load_toml(path).get("queue", {})
    except tomllib.TOMLDecodeError:
        lines = open(path, encoding="utf-8", errors="replace").read().split("\n")
        last, cur = {}, None
        for i, l in enumerate(lines):
            m = re.match(r"^\[([^\]]+)\]\s*$", l)
            if m:
                cur = m.group(1); last[cur] = i
        keep, cur_start, skip = [], None, False
        for i, l in enumerate(lines):
            m = re.match(r"^\[([^\]]+)\]\s*$", l)
            if m:
                skip = last[m.group(1)] != i
                if skip:
                    print(f"registry: skipped an earlier duplicate [{m.group(1)}] (line {i + 1}); the later entry is used", flush=True)
            if not skip:
                keep.append(l)
        return tomllib.loads("\n".join(keep)).get("queue", {})


class Redactor:
    """Blocks out (█) names and identifiers in everything the board serves, for screenshots and demos.
    Terms come from a local, git-ignored file (one per line; lines starting with 'cs:' are matched case-sensitively),
    plus built-in patterns for phone numbers, emails, street addresses, SSNs and long digit runs."""
    PATTERNS = [r"\b\d{3}[-.)\s]{1,2}\d{3}[-.\s]\d{4}\b", r"[\w.+-]+@[\w-]+\.[\w.]+", r"\b\d{3}-\d{2}-\d{4}\b",
                r"\b\d{3,6}\s+\d{0,3}\w*\s+(Ave|Avenue|St|Street|Rd|Road|Lot|Dr|Drive|Blvd)\b[\w .,#]*", r"\b\d{6,}\b",
                r"(?<![\w/])/(Volumes|Users|home|mnt|MCP_WIP)/[^\s<>\"']*"]   # absolute local paths

    def __init__(self, path):
        self.rx = []
        for ln in (open(path, errors="ignore").read().splitlines() if path and os.path.exists(path) else []):
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            cs = ln.startswith("cs:")
            term = ln[3:].strip() if cs else ln
            # letters/digits only as boundaries, so names inside file names (A_B_C.md) are caught too
            self.rx.append(re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", 0 if cs else re.I))
        self.rx += [re.compile(p, re.I) for p in self.PATTERNS]

    def __call__(self, text):
        # only touch text between tags so markup, styles and scripts keep working
        def fix(seg):
            for r in self.rx:
                seg = r.sub(lambda m: "█" * len(m.group(0)), seg)
            return seg
        # 2026-10-02: leave <script> blocks alone (a blocked word such as a host name must not break the page's code); the data the
        # script renders arrives through /api/status, which is redacted separately, and host badges are blocked in the page itself
        parts = re.split(r"(<script\b.*?</script>)", text, flags=re.S | re.I)
        return "".join(x if x.lower().startswith("<script") else
                       re.sub(r"(>)([^<]+)(<)|^([^<]+)$", lambda m: (m.group(1) + fix(m.group(2)) + m.group(3)) if m.group(1) else fix(m.group(4)), x, flags=re.M)
                       for x in parts)

    def json(self, obj):
        if isinstance(obj, str):
            out = obj
            for r in self.rx:
                out = r.sub(lambda m: "█" * len(m.group(0)), out)
            return out
        if isinstance(obj, list):
            return [self.json(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self.json(v) for k, v in obj.items()}
        return obj


def sh(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


def ffprobe_s(path):
    out = sh(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path], timeout=20).strip()
    try:
        return float(out)
    except ValueError:
        return None


class Board:
    def __init__(self, cfg):
        self.c = cfg
        self.c.setdefault("dry_run", False)
        self.c.setdefault("remote_cache_s", 15)
        self._remote = (0, {})
        self._speed = (0, None)
        self._dur = {}
        self.registry = {}
        self.redact = Redactor(self.c.get("redact_file")) if self.c.get("redact") else None
        self.priority = None
        self.meter = Meter()
        if os.path.exists(os.path.join(self.c["log_dir"], ".jobboard_priority.json")):
            self.release_priority("left over from a previous board run")
        if self.c.get("registry_file") and os.path.exists(self.c["registry_file"]):
            self.registry = load_registry(self.c["registry_file"])

    # ---------- queues ----------

    def batch_jobs(self):
        """batch_jobs from the config file, re-read when the file changes, so new Mac jobs show up without a restart."""
        path = self.c.get("_config_path")
        try:
            m = os.path.getmtime(path)
            if m != getattr(self, "_bj_mtime", None):
                self._bj, self._bj_mtime = load_toml(path).get("batch_jobs", []), m
            return self._bj
        except Exception:
            return self.c.get("batch_jobs", [])
    def reg(self):
        """Queue registry, re-read when the file changes (2026-10-11: a new [queue.X] note showed blank until a restart)."""
        rf = self.c.get("registry_file")
        try:
            m = os.path.getmtime(rf)
            if m != getattr(self, "_reg_mtime", None):
                self.registry, self._reg_mtime = load_registry(rf), m
        except Exception:
            pass
        return self.registry

    def qname(self, path):
        return re.sub(self.c.get("queue_name_regex", r"^$"), "", os.path.splitext(os.path.basename(path))[0])

    def queue_files(self):
        return {self.qname(q): q for q in glob.glob(self.c["queue_glob"])}

    def long_skipped(self):
        """Labels the runner's length guard sent to the excerpt route (first column of long_skip_file)."""
        p = self.c.get("long_skip_file", "")
        try:
            return {ln.split("\t", 1)[0] for ln in open(p, errors="ignore") if ln.strip()}
        except OSError:
            return set()

    def problem_labels(self):
        """2026-10-23: labels in problem_lists (first column; e.g. the runner's UNREADABLE_SOURCES.tsv, a hand-kept PROBLEM_FILES.tsv).
        They count as 'problem', not 'left', so Start / Priority do not re-run a skip forever."""
        out = set()
        for p in self.c.get("problem_lists", []):
            try: out |= {ln.split("\t", 1)[0].strip() for ln in open(p, errors="ignore") if ln.strip() and not ln.startswith("#")}
            except OSError: pass
        return out

    def rev_dir(self):
        return self.c.get("reverse_dir") or os.path.join(os.path.dirname(self.c["queue_glob"]), "from_end")

    def label_map(self):
        m = {}
        for name, q in self.queue_files().items():
            for ln in open(q, errors="ignore"):
                p = ln.rstrip("\n").split("\t")
                if len(p) >= 2:
                    m[p[0]] = (name, p[-1])
        return m

    def results(self):
        res = {}
        pats = [self.c["result_pattern"]] + self.c.get("extra_result_patterns", [])   # e.g. CHUNKS_{label}.json for chunked recordings
        for p in glob.glob(os.path.join(self.c["results_dir"], "*.json")):
            b = os.path.basename(p)
            for pat in pats:
                m = re.fullmatch(pat.replace(".", r"\.").replace("{label}", r"(\w+)"), b)
                if m:
                    res[m.group(1)] = max(res.get(m.group(1), 0), os.path.getmtime(p))
                    break
        return res

    def chunk_coverage(self, res):
        """2026-10-02: a long recording routed to chunk queues is covered when every 15-min piece is processed or confirmed silent.
        Pieces come from CSV tier lists (chunk_tier_glob: label,hash,...) and silent pieces from silent_lists (first column = piece)."""
        cov = {}
        if not self.c.get("chunk_tier_glob"):
            return cov
        silent = set()
        for f in self.c.get("silent_lists", []):
            try:
                silent |= {ln.split("\t", 1)[0] for ln in open(f, errors="ignore")}
            except OSError:
                pass
        for f in glob.glob(self.c["chunk_tier_glob"]):
            for ln in open(f, errors="ignore"):
                parts = ln.split(",")
                if len(parts) < 2 or parts[0] == "label":
                    continue
                t, d = cov.get(parts[1], (0, 0))
                cov[parts[1]] = (t + 1, d + (parts[0] in res or parts[0] in silent))
        return cov

    # ---------- coverage of every pull (v0.5.8) ----------
    AUDIO = re.compile(r"\.(m4a|mp3|ogg|wav|amr|aac|3gp|3ga|opus|flac|awb)$", re.I)
    H12 = re.compile(r"(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])")

    def manifests(self):
        """Watch list: SHA256SUMS*.txt files that each phone pull writes (pull_manifest_globs), minus pull_manifest_exclude."""
        ex = re.compile(self.c.get("pull_manifest_exclude", r"^$"))
        out = set()
        for g in self.c.get("pull_manifest_globs", []):
            out |= {p for p in glob.glob(g) if not ex.search(p)}
        return sorted(out)

    def _pull_name(self, manifest):
        base = self.c.get("pull_root", os.path.dirname(os.path.dirname(manifest)))
        rel = os.path.relpath(os.path.dirname(manifest), base).split(os.sep)
        return "/".join(rel[:2]) if rel[0] in self.c.get("pull_group_dirs", []) else rel[0]

    def _scan_manifests(self, mans):
        """sha256 -> (pull, absolute path) for every audio file in the manifests; first pull that lists a hash wins."""
        ign = re.compile(self.c.get("coverage_ignore", r"^$"), re.I)
        audio, ignored = {}, set()
        for m in mans:
            pull, d = self._pull_name(m), os.path.dirname(m)
            for ln in open(m, errors="ignore"):
                mm = re.match(r"([0-9a-f]{64})\s+\*?(.+)", ln.strip())
                if not mm or not self.AUDIO.search(mm.group(2)):
                    continue
                path = os.path.normpath(os.path.join(d, mm.group(2)))
                if ign.search(path):
                    ignored.add(mm.group(1))
                audio.setdefault(mm.group(1), (pull, path))
        return audio, ignored

    def _catalog(self):
        p = self.c.get("catalog_csv", "")
        try:
            with open(p, newline="", errors="ignore") as f:
                rows = list(csv.DictReader(f))
        except OSError:
            return {}, set()
        return ({r.get("sha256", "").lower(): r.get("result", "") for r in rows},
                {os.path.basename(r.get("source", "")).lower() for r in rows})

    def coverage(self, res, lm):
        """Every audio file in every pull, against the catalog, the results and the queues.
        The manifest scan reruns only when a manifest is added or changes (size/mtime), so the page stays fast."""
        mans = self.manifests()
        if not mans:
            return None
        sig = tuple((m, os.path.getsize(m), int(os.path.getmtime(m))) for m in mans)
        if getattr(self, "_cov_sig", None) != sig:
            self._cov_audio, self._cov_ign = self._scan_manifests(mans)
            self._cov_sig, self._cov_changed = sig, time.strftime("%m-%d %H:%M", time.localtime(max(s[2] for s in sig)))
        cat_sha, cat_names = self._catalog()
        done = set()
        for lb in res:
            done |= set(self.H12.findall(lb))
        queued = set()
        for lb in lm:
            queued |= set(self.H12.findall(lb))
        # 2026-11-02: other runners' queues and results count too (e.g. a two-model pass with its own queue CSVs and JSON dir)
        for qp in self.c.get("external_queue_csvs", []):
            try:
                queued |= {r.get("hash12", "") for r in csv.DictReader(open(qp, errors="ignore"))}
            except OSError:
                pass
        ed, suf = self.c.get("external_done_dir", ""), self.c.get("external_done_suffix", ".json")
        if ed and os.path.isdir(ed):
            done |= {f[:12] for f in os.listdir(ed) if f.endswith(suf)}
        pulls, unc, uncat = {}, [], []
        prob_h = {x for lb in self.problem_labels() for x in self.H12.findall(lb)}   # 2026-10-23: problem files count as ignored, not uncovered
        for h, (pull, path) in self._cov_audio.items():
            st = pulls.setdefault(pull, {"pull": pull, "audio": 0, "not_in_catalog": 0, "done": 0, "plain": 0, "queued": 0, "uncovered": 0, "ignored": 0})
            st["audio"] += 1
            b = os.path.basename(path).lower()
            skip = h in self._cov_ign or b.startswith(".") or h[:12] in prob_h
            if h not in cat_sha and not skip:
                st["not_in_catalog"] += 1
                uncat.append((h, path))
            if h[:12] in done:
                st["done"] += 1
            elif skip:
                st["ignored"] += 1
            elif h[:12] in queued:
                st["queued"] += 1
            elif cat_sha.get(h, "").startswith("plain"):
                st["plain"] += 1   # catalogued with an earlier plain transcript; no fine-comb pass yet
            elif b in cat_names and h not in cat_sha:
                st["ignored"] += 1   # another copy of a catalogued file (same name, different bytes: header repair or re-save)
            else:
                st["uncovered"] += 1
                unc.append((h, path))
        self._uncovered, self._uncatalogued = sorted(unc, key=lambda x: x[1]), sorted(uncat, key=lambda x: x[1])
        rows = sorted(pulls.values(), key=lambda s: (-s["uncovered"], -s["not_in_catalog"], s["pull"]))
        return {"manifests": len(mans), "changed": self._cov_changed, "pulls": rows, "audio": len(self._cov_audio),
                "uncovered": len(unc), "not_in_catalog": len(uncat), "plain": sum(r["plain"] for r in rows)}

    def queue_uncovered(self):
        """Write the uncovered recordings to a new queue file (AV_QUEUE_<prefix><MMDD>[b..].tsv). Nothing starts; press Start."""
        self.coverage(self.results(), self.label_map())
        if not self._uncovered:
            return {"error": "nothing uncovered"}
        qdir, pre = os.path.dirname(self.c["queue_glob"]), self.c.get("coverage_queue_prefix", "U")
        tag = time.strftime("%m%d")
        name = next(f"{pre}{tag}{s}" for s in [""] + list("bcdefghij") if f"{pre}{tag}{s}" not in self.queue_files())
        path = os.path.join(qdir, f"AV_QUEUE_{name}.tsv")
        lines = [f"{name.lower()}_{h[:12]}\t{p}\n" for h, p in self._uncovered if os.path.exists(p)]
        if not lines:   # 2026-10-29: these made the 0/0 queues (every uncovered file was missing on disk)
            return {"error": f"nothing to queue: all {len(self._uncovered)} uncovered recordings are missing on disk (moved, tiered or on a card that is not mounted)"}
        if self.c["dry_run"]:
            return {"dry_run": True, "would_write": path, "items": len(lines)}
        with open(path, "w") as f:
            f.writelines(lines)
        rf = self.c.get("registry_file")
        if rf and f"[queue.{name}]" not in open(rf, encoding="utf-8", errors="replace").read():   # purpose note, once per name
            with open(rf, "a") as f:
                f.write(f'\n[queue.{name}]\npurpose = "Recordings in phone pulls that no queue or result covered (coverage panel, {time.strftime('%Y-%m-%d %H:%M')})"\n'
                        f'source = "pull manifests: {len(set(self._cov_audio[h][0] for h, _ in self._uncovered))} pull(s)"\n')
            self.registry = load_registry(rf)
        return {"queue": name, "items": len(lines), "missing_on_disk": len(self._uncovered) - len(lines), "file": path}

    def auto_ingest(self):
        """2026-11-02 (Dan: "auto pulled into catalog and queued"): when a new or changed pull manifest appears, run
        auto_ingest_cmd (queues new recordings for the transcription runner) and, with auto_catalog, add uncatalogued files
        to the catalog. Runs once per manifest change; never in dry_run."""
        if self.c["dry_run"] or getattr(self, "_auto_sig", None) == getattr(self, "_cov_sig", None):
            return
        first = getattr(self, "_auto_sig", None) is None
        self._auto_sig = self._cov_sig
        if first and not self.c.get("auto_ingest_on_start", False):
            return   # board just started: only act on manifests that change from now on
        cmd = self.c.get("auto_ingest_cmd")
        if cmd:
            log = open(self.c.get("auto_ingest_log", "/dev/null"), "a")
            subprocess.Popen(cmd if isinstance(cmd, list) else shlex.split(os.path.expanduser(cmd)), stdout=log, stderr=log,
                             start_new_session=True)
        if self.c.get("auto_catalog") and self._uncatalogued:
            self.catalog_append()

    def catalog_append(self):
        """Append one row per uncatalogued audio file to catalog_csv (backup first). Only sha256/hash12/source/date fields are
        filled; existing rows are not touched."""
        self.coverage(self.results(), self.label_map())
        p = self.c.get("catalog_csv", "")
        if not self._uncatalogued or not os.path.exists(p):
            return {"error": "nothing to add" if os.path.exists(p) else "catalog_csv not found"}
        if self.c["dry_run"]:
            return {"dry_run": True, "would_add": len(self._uncatalogued)}
        shutil.copy2(p, p + time.strftime(".bak_%Y%m%d_%H%M%S"))
        with open(p, newline="", errors="ignore") as f:
            cols = next(csv.reader(f))
        with open(p, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            for h, path in self._uncatalogued:
                ok = os.path.exists(path)
                t = time.localtime(os.path.getmtime(path)) if ok else None
                w.writerow({"date": time.strftime("%Y-%m-%d", t) if t else "", "time": time.strftime("%H:%M", t) if t else "",
                            "date_confidence": "file_mtime", "reason": "added by job board coverage " + time.strftime("%Y-%m-%d"),
                            "hash12": h[:12], "sha256": h, "source": path, "source_exists": "1" if ok else "0"})
        return {"added": len(self._uncatalogued)}

    def queues(self, res):
        out = []
        cov = self.chunk_coverage(res)
        by_hash, empty = {}, set()
        for lb, t in res.items():
            h = lb.split("_", 1)[-1]
            if re.fullmatch(r"[0-9a-f]{12}", h):
                by_hash[h] = max(by_hash.get(h, 0), t)
        def covered(lb):   # all pieces of a routed long recording processed or silent
            h = lb.split("_", 1)[-1]; t, d = cov.get(h, (0, 0))
            return t > 0 and d >= t
        for name, q in sorted(self.queue_files().items()):
            rows = [ln.rstrip("\n").split("\t") for ln in open(q, errors="ignore") if ln.strip()]
            labels = [r[0] for r in rows]
            st_ = os.stat(q)
            created = getattr(st_, "st_birthtime", st_.st_mtime)
            # 2026-10-12: the same recording (same 12-hex hash) finished under another queue's label counts as done,
            # and a source with no audio (0 B, or a 44-byte WAV header only) counts as done ("empty")
            res = dict(res)
            for r in rows:
                lb = r[0]
                if lb in res:
                    continue
                h = lb.split("_", 1)[-1]
                if h in by_hash:
                    res[lb] = by_hash[h]
                elif len(r) > 1 and r[1].startswith("/") and os.path.exists(r[1]) and os.path.getsize(r[1]) <= 44:
                    res[lb] = os.path.getmtime(r[1]); empty.add(lb)
            done_t = [res[lb] for lb in labels if lb in res]
            via_chunks = [lb for lb in labels if lb not in res and covered(lb)]
            pending_pieces = sum(cov.get(lb.split("_", 1)[-1], (0, 0))[0] - cov.get(lb.split("_", 1)[-1], (0, 0))[1]
                                 for lb in labels if lb not in res and not covered(lb))
            reg = self.reg().get(name, {})
            longs = self.long_skipped(); probs = self.problem_labels()
            out.append({"queue": name, "total": len(labels), "done": len(done_t) + len(via_chunks),
                        "too_long": sum(1 for lb in labels if lb not in res and lb in longs and not covered(lb)),
                        "problem": sum(1 for lb in labels if lb not in res and lb in probs and lb not in longs and not covered(lb)),
                        "via_chunks": len(via_chunks), "pending_pieces": pending_pieces,
                        "empty": sum(1 for lb in labels if lb in empty),
                        "created": time.strftime("%m-%d %H:%M", time.localtime(created)), "created_ts": created,
                        "last_done": time.strftime("%m-%d %H:%M", time.localtime(max(done_t))) if done_t else "",
                        "last_done_ts": max(done_t) if done_t else 0,
                        "first_done": time.strftime("%m-%d %H:%M", time.localtime(min(done_t))) if done_t else "",
                        "span_s": int(max(done_t) - min(done_t)) if len(done_t) > 1 else 0,
                        "purpose": reg.get("purpose", ""), "gain": reg.get("gain", ""), "source": reg.get("source", ""),
                        "outputs": reg.get("outputs", ""),
                        "flag": reg.get(self.c.get("flag_field", "flag"), ""), "flag_party": reg.get(self.c.get("flag_party_field", "flag_party"), "")})
        return out

    # ---------- processes and hosts ----------
    def runners(self):
        rx = re.compile(self.c["runner_match"])
        qdir = os.path.dirname(self.c["queue_glob"])
        rows = []
        procs = []
        for ln in sh(["ps", "-axo", "pid=,ppid=,stat=,etime=,command="]).splitlines():
            parts = ln.strip().split(None, 4)
            if len(parts) == 5 and rx.search(parts[4]) and "jobboard" not in parts[4]:
                procs.append(parts)
        mine = {p[0] for p in procs}
        for pid, ppid, stat, et, cmd in procs:
            if ppid in mine:   # 2026-10-02: a bash subshell of a runner (its per-item pipeline), not a second runner
                continue
            if True:
                # macOS hides other processes' environment, so read the queue file the runner holds open
                held = [x[1:] for x in sh(["/usr/sbin/lsof", "-Fn", "-p", pid]).splitlines() if x.startswith("n" + qdir) and x.endswith(".tsv")]
                rows.append({"pid": int(pid), "elapsed": et, "script": os.path.basename(cmd.split()[-1]),
                             "queue": self.qname(held[0]) if held else "", "paused": stat.startswith("T"),
                             "from_end": bool(held) and os.path.dirname(held[0]) == self.rev_dir()})
        return rows

    def _rate(self, key, rx, tx):
        """Bytes/s since the previous sample of the same counter (None on the first sample)."""
        now = time.time(); prev = getattr(self, "_net", {}).get(key)
        self._net = dict(getattr(self, "_net", {}), **{key: (now, rx, tx)})
        if not prev or now - prev[0] < 1:
            return None, None
        dt = now - prev[0]
        return max(0, (rx - prev[1]) / dt), max(0, (tx - prev[2]) / dt)

    def local_host(self):
        """This computer: load, CPU %, and network rate on the busiest interface. It cuts pieces and runs the quick triage pass."""
        la = os.getloadavg(); n = os.cpu_count()
        cpu = sum(float(x) for x in sh(["ps", "-A", "-o", "%cpu="]).split() if x.replace(".", "", 1).isdigit()) / n
        best = (0, 0)
        for ln in sh(["/usr/sbin/netstat", "-ib"]).splitlines()[1:]:
            f = ln.split()
            if len(f) >= 10 and f[0].startswith("en") and "<Link#" in f[2]:
                try:
                    best = max(best, (int(f[6]), int(f[9])))
                except ValueError:
                    pass
        rxr, txr = self._rate("local", *best)
        # Apple GPU (no sudo): the graphics driver's own statistics. Quick triage (whisper.cpp, Metal) runs here, so the GPU is the busy part.
        io = sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
        gm = re.search(r'"Device Utilization %"=(\d+)', io); um = re.search(r'"In use system memory"=(\d+)', io)
        tri = [p for p in glob.glob(os.path.join(self.c["results_dir"], "TRIAGE_*.json")) if time.time() - os.path.getmtime(p) < 600]
        mf = sh(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level", "hw.memsize"]).split()   # 2026-11-17: memory for the nine-cell grid
        return {"mem_free_pct": int(mf[0]) if mf and mf[0].isdigit() else None,
                "mem_total_gb": round(int(mf[1]) / 2**30) if len(mf) > 1 and mf[1].isdigit() else None,
                "load1": round(la[0], 2), "cpus": n, "cpu_pct": round(min(100, cpu), 1), "rx_mbs": rxr and round(rxr / 1e6, 1),
                "tx_mbs": txr and round(txr / 1e6, 1), "triage_10min": len(tri),
                "gpu_pct": int(gm.group(1)) if gm else None, "gpu_mem_gb": round(int(um.group(1)) / 2**30, 1) if um else None,
                "gpu_users": self.gpu_users()}

    # Process names that use the Apple GPU (Metal); the label says what the work is. macOS has no per-process GPU % without sudo,
    # so each row shows the process CPU % as a busy hint, plus models loaded in Ollama with their GPU memory.
    GPU_PROCS = [(r"road_sage_plate_pass\.py|plate_consensus_reread\.py|plate_pass_dense\.py", "Plate reader (R.O.A.D. S.A.G.E., CoreML on the Mac GPU)"),
                 (r"ollama", "Ollama (local models: embeddings, summaries, captions)"), (r"whisper-(cli|server|stream)", "whisper.cpp quick triage"),
                 (r"ffmpeg", "ffmpeg (cutting / frames)"), (r"python.*(mlx|torch|comfy|doc_embed|embed_append|quick_triage)", "Python ML job"),
                 (r"Brave Browser Helper \(GPU\)|Google Chrome Helper \(GPU\)", "Browser GPU process (video, pages)"),
                 (r"LM Studio|llama-server|lms ", "LM Studio / llama.cpp"), (r"OBS\.app|/obs ", "OBS (screen recording / encoding)"),
                 (r"Docker Desktop Helper \(Renderer\)|Docker Desktop Helper \(GPU\)", "Docker Desktop window"),
                 (r"scrcpy", "scrcpy (phone mirror)"), (r"WindowServer", "macOS display (WindowServer)")]

    def gpu_users(self):
        rows = {}
        for ln in sh(["ps", "-Ao", "pid=,%cpu=,command="]).splitlines():
            f = ln.strip().split(None, 2)
            if len(f) < 3:
                continue
            for pat, label in self.GPU_PROCS:
                if re.search(pat, f[2]):
                    r = rows.setdefault(label, {"label": label, "cpu_pct": 0.0, "n": 0})
                    r["cpu_pct"] += float(f[1]); r["n"] += 1
                    break
        out = sorted((r for r in rows.values() if r["cpu_pct"] >= 1), key=lambda r: -r["cpu_pct"])[:5]
        for r in out: r["cpu_pct"] = round(r["cpu_pct"], 1)
        try:
            ps = json.load(urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=1)).get("models", [])
            models = [{"name": m.get("name"), "vram_gb": round(m.get("size_vram", 0) / 2**30, 1)} for m in ps]
        except Exception:
            models = []
        # 2026-11-16 (Dan: "m4rv has 100% gpu but no active job listed"): name the announced Mac jobs beside the GPU users,
        # so a busy GPU always has a job next to it (jobrun.sh notices with host mac whose pid is alive).
        try:
            jobs = [n.get("label", "") for n in self.notices() if n.get("host", "mac") == "mac" and n.get("label")]
        except Exception:
            jobs = []
        return {"procs": out, "models": models, "jobs": jobs}

    # 2026-10-23 (Dan): "I thought the GPU host was free when it was running the big-book queues." The board only asked the Mac's
    # own Ollama what was loaded, and LLM jobs started from the Mac showed the Mac badge although Ollama ran on the GPU host.
    # ollama_now() asks every Ollama host what is loaded, how busy its GPU is, and which processes have a request open,
    # and names each client from [ollama_now].labels or [recon_jobs].jobs in the (git-ignored) config. Read-only.
    OLLAMA_PORTS = (11434, 11435)

    @staticmethod
    def _failed_keys(specs):
        """2026-11-09 (Dan: finished jobs read as idle/red): ids of items that failed for good (unreadable audio).
        specs: ["<log file>:<regex with one group = item id>", ...]. Failed items are shown apart, not as work left."""
        out = set()
        for spec in ([specs] if isinstance(specs, str) else (specs or [])):
            path, _, rx = spec.partition(":")
            if not os.path.exists(path):
                continue
            with open(path, errors="ignore") as f:
                for ln in f:
                    m = re.search(rx, ln)
                    if m:
                        out.add(m.group(1))
        return out

    def progress_jobs(self):
        """2026-11-07 (Dan): [[progress_jobs]] in the config: one bar per job. done = rows of `list` whose `done` file exists;
        rows listed in `skipped` (long recordings run last) are left out of that job's total. Rate = done in the last hour."""
        t, v = getattr(self, "_pj", (0, None))
        if v is not None and time.time() - t < 60:
            return v
        def keys(path, key):
            if not path or not os.path.exists(path): return []
            with open(path, newline="") as fh:
                if path.endswith(".csv"):
                    return [r.get(key, "") for r in csv.DictReader(fh)]
                return list(dict.fromkeys(l.split("\t")[0] for l in fh if l.strip()))
        out = []
        for j in self.c.get("progress_jobs", []):
            ks = [k for k in keys(j["list"], j.get("key", "")) if k]
            skip = set(keys(j.get("skipped"), "")) if j.get("skipped") else set()
            ks = [k for k in ks if k not in skip]
            bad = {k for k in self._failed_keys(j.get("failed")) if k in ks and not os.path.exists(j["done"].replace("{key}", k))}
            ks = [k for k in ks if k not in bad]
            done = [j["done"].replace("{key}", k) for k in ks]
            have = [d for d in done if os.path.exists(d)]
            hour = sum(1 for d in have if time.time() - os.path.getmtime(d) < 3600)
            n, tot = len(have), len(ks)
            out.append({"name": j["name"], "host": j.get("host", "mac"), "count": n, "total": tot,
                        "pct": round(100 * n / tot, 1) if tot else None, "per_hour": hour,
                        "eta_s": int((tot - n) / hour * 3600) if hour and tot > n else None, "skipped": len(skip & set(keys(j["list"], j.get("key", "")))), "failed": len(bad)})
        # 2026-11-13 (Dan): a finished job (every row done) leaves the "GPU now" bars, so old 100% rows do not sit at the top.
        out = [o for o in out if not (o["total"] and o["count"] >= o["total"])]
        self._pj = (time.time(), out)
        return out

    def gpu_now(self):
        """2026-11-07 (Dan): which processes use each machine's GPU right now (GPU host and storage host: nvidia-smi compute apps;
        Mac: known Metal users, since macOS has no per-process GPU list). Cached 15 s; read-only."""
        t, v = getattr(self, "_gpunow", (0, None))
        if v is not None and time.time() - t < 15:
            return v
        q = ("nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits 2>/dev/null | "
             "while IFS=, read p m; do echo \"$m|$(ps -o args= -p $p | cut -c1-200)\"; done")
        def parse(txt):
            out = []
            for l in (txt or "").splitlines():
                if "|" in l:
                    mm, a = l.split("|", 1)
                    nice = [tuple(x) for x in self.c.get("gpu_labels", [])] + [(r"ollama", "Ollama model"), (r"llama-server", "llama-server model")]
                    lab = next((n for pat, n in nice if re.search(pat, a)), None)
                    out.append({"label": lab or (self._client_label(a.strip()) if a.strip() else "(container process)"),
                                "mem_gb": round(int(mm.strip() or 0) / 1024, 1)})
            return out
        v = {"linux": parse(sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", self.c["remote_host"], q], timeout=15)) if self.c.get("remote_host") else [],
             "unraid": parse(sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", self.c["storage_host"], q], timeout=15)) if self.c.get("storage_host") else []}
        mac = []
        for l in (sh(["ps", "-axo", "pcpu=,args="]) or "").splitlines():
            if re.search(r"ollama runner|ollama_llama_server|mlx_whisper|mlx\.|ComfyUI|comfyui|llama-server|whisper", l) and "grep" not in l:
                f = l.split(None, 1)
                if len(f) == 2:
                    mac.append({"label": self._client_label(f[1]), "cpu": float(f[0])})
        v["mac"] = mac[:4]
        self._gpunow = (time.time(), v)
        return v

    # 2026-11-29 (Dan: "handle all gpu brands", look = navy + vendor stripes): one card per GPU on every host, any vendor.
    # Ideas lifted (not code) from macmon (MIT), nvitop (Apache-2.0), homelab-monitor (MIT) and hw-smi (ideas only, custom
    # licence): one card shape, eighth-block sparklines with avg/max, heat colours, and "not readable" instead of a fake 0.
    # Linux hosts: one POSIX/BusyBox-safe ssh probe, no sudo: nvidia-smi (NVIDIA), /sys/class/drm amdgpu files (AMD),
    # i915 frequency + RC6 idle residency (Intel iGPU: busy % = 1 - idle time / wall time between two samples).
    # Mac: macmon serve on 127.0.0.1:9090 (power, temp, freq; LaunchAgent) with ioreg as the no-install fallback.
    # Config: gpu_hosts = [["ssh target", "label"], ...] (default: remote_host, storage_host, nuc_host).
    GPU_PROBE = r"""
if command -v nvidia-smi >/dev/null 2>&1; then
 o=$(nvidia-smi --query-gpu=pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit --format=csv,noheader,nounits 2>/dev/null)
 [ -z "$o" ] && o=$(nvidia-smi --query-gpu=pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>/dev/null)
 echo "$o" | sed '/^$/d; s/^/NV|/'
 nvidia-smi --query-compute-apps=gpu_bus_id,pid,used_memory --format=csv,noheader,nounits 2>/dev/null | while IFS=, read b p m; do
  echo "NP|$b|$m|$(tr '\000' ' ' < /proc/$(echo $p)/cmdline 2>/dev/null | cut -c1-160)"; done
fi
for c in /sys/class/drm/card[0-9]*; do case "$c" in *-*) continue;; esac; d=$c/device; [ -r $d/vendor ] || continue
 case $(cat $d/vendor) in
 0x1002) h=$(ls -d $d/hwmon/hwmon* 2>/dev/null | head -1)
  echo "AMD|${c##*/}|$(cat $d/device)|$(cat $d/gpu_busy_percent 2>/dev/null)|$(cat $d/mem_info_vram_used 2>/dev/null)|$(cat $d/mem_info_vram_total 2>/dev/null)|$(cat $h/temp1_input 2>/dev/null)|$(cat $h/power1_average 2>/dev/null || cat $h/power1_input 2>/dev/null)";;
 0x8086) echo "INTEL|${c##*/}|$(cat $d/device)|$(cat $c/gt_act_freq_mhz 2>/dev/null)|$(cat $c/gt_max_freq_mhz 2>/dev/null)|$(cat $c/power/rc6_residency_ms 2>/dev/null)";;
 esac; done
echo "UP|$(cut -d' ' -f1 /proc/uptime)"
for h in /sys/class/hwmon/hwmon*; do case "$(cat $h/name 2>/dev/null)" in coretemp|k10temp) echo "PKG|$(cat $h/temp1_input 2>/dev/null)"; break;; esac; done
"""
    INTEL_NAMES = {"0x3ea0": "Intel UHD 620", "0x5917": "Intel UHD 620", "0x9b41": "Intel UHD 620", "0x9bca": "Intel UHD 620", "0x3e92": "Intel UHD 630", "0x9a49": "Intel Iris Xe",
                   "0x46a6": "Intel Iris Xe", "0x4680": "Intel UHD 770"}

    @staticmethod
    def _num(x, scale=1.0):
        try:
            return round(float(x) * scale, 1)
        except (TypeError, ValueError):
            return None

    def _gpu_linux(self, target, label):
        txt = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, self.GPU_PROBE], timeout=15) or ""
        cards, procs, up, pkg = [], {}, None, None
        for ln in txt.splitlines():
            f = ln.split("|")
            if f[0] == "UP":
                up = self._num(f[1])
            elif f[0] == "PKG":
                pkg = self._num(f[1], 0.001)
            elif f[0] == "NP" and len(f) >= 4:
                procs.setdefault(f[1].strip().lower()[-12:], []).append(
                    {"label": self._client_label(f[3].strip()) if f[3].strip() else "(container process)", "mem_gb": self._num(f[2], 1 / 1024)})
        prev = getattr(self, "_gpu_rc6", {})
        for ln in txt.splitlines():
            f = ln.split("|")
            if f[0] == "NV":
                v = [x.strip() for x in f[1].split(",")]
                if len(v) < 6:
                    continue
                c = {"vendor": "nvidia", "name": v[1], "util": self._num(v[2]), "mem_used_gb": self._num(v[3], 1 / 1024),
                     "mem_total_gb": self._num(v[4], 1 / 1024), "temp_c": self._num(v[5]),
                     "power_w": self._num(v[6]) if len(v) > 6 else None, "power_max_w": self._num(v[7]) if len(v) > 7 else None,
                     "procs": procs.get(v[0].lower()[-12:], []), "id": v[0]}
                if c["power_w"] is None:
                    c["na"] = {"power": "not reported by this card"}
                cards.append(c)
            elif f[0] == "AMD" and len(f) >= 8:
                cards.append({"vendor": "amd", "name": "AMD Radeon " + f[2], "util": self._num(f[3]), "mem_used_gb": self._num(f[4], 2**-30),
                              "mem_total_gb": self._num(f[5], 2**-30), "temp_c": self._num(f[6], 0.001), "power_w": self._num(f[7], 1e-6),
                              "procs": [], "id": f[1], "na": {"procs": "per-process VRAM not read yet"}})
            elif f[0] == "INTEL" and len(f) >= 6:
                key = target + f[1]; rc6 = self._num(f[5]); util = None
                if rc6 is not None and up is not None:
                    p0 = prev.get(key)
                    if p0 and up > p0[1]:
                        util = max(0.0, min(100.0, round(100 * (1 - (rc6 - p0[0]) / ((up - p0[1]) * 1000)), 1)))
                    prev[key] = (rc6, up)
                cards.append({"vendor": "intel", "name": self.INTEL_NAMES.get(f[2], "Intel iGPU " + f[2]), "util": util,
                              "freq_mhz": self._num(f[3]), "freq_max_mhz": self._num(f[4]), "temp_c": pkg, "temp_is_pkg": True,
                              "mem_used_gb": None, "mem_total_gb": None, "power_w": None, "procs": [], "id": f[1],
                              "na": {"mem": "shared with the CPU", "power": "needs root (RAPL)", "util": "from idle time" if util is not None else "warming up (2 samples)"}})
        self._gpu_rc6 = prev
        for c in cards:
            c["host"] = label
        return cards, bool(txt.strip())

    def _gpu_mac(self):
        c = {"vendor": "apple", "host": self.c.get("mac_label", "Mac"), "id": "agx", "procs": [], "na": {}}
        c["name"] = (sh(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple GPU").strip()
        io = sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]) or ""
        um = re.search(r'"In use system memory"=(\d+)', io); gm = re.search(r'"Device Utilization %"=(\d+)', io)
        c["mem_used_gb"] = round(int(um.group(1)) / 2**30, 1) if um else None
        c["mem_total_gb"] = None; c["na"]["mem"] = "unified memory, shared with the CPU"
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/json" % int(self.c.get("macmon_port", 9090)), timeout=2) as r:
                m = json.load(r)
            c["util"] = round(100 * float(m.get("gpu_active_ratio") or 0), 1)
            c["power_w"] = self._num(m.get("gpu_power")); c["temp_c"] = self._num((m.get("temp") or {}).get("gpu_temp_avg"))
            c["freq_mhz"] = self._num(m.get("gpu_freq_mhz")); c["src"] = "macmon"
        except Exception:
            c["util"] = int(gm.group(1)) if gm else None
            c["power_w"] = c["temp_c"] = None; c["src"] = "ioreg"
            c["na"].update({"power": "needs macmon", "temp": "needs macmon"})
        try:   # gpu_users(): {"procs": [{label, cpu_pct}], "models": [{name, vram_gb}], "jobs": [label]}
            gu = self.gpu_users() or {}
            c["procs"] = ([{"label": m["name"], "mem_gb": m.get("vram_gb")} for m in gu.get("models") or []] +
                          [{"label": "%s (CPU %d%%)" % (u["label"], u.get("cpu_pct") or 0)} for u in gu.get("procs") or []])[:4]
        except Exception:
            c["procs"] = []
        return c

    def gpu_cards(self):
        """Every GPU on every host as one card shape. A background sampler (10 s) keeps 60 points of use % per card."""
        if not getattr(self, "_gpu_thread", False):
            self._gpu_thread = True
            self._gpu_hist, self._gpu_last = {}, {"cards": [], "hosts": [], "at": None}
            def loop():
                while True:
                    try:
                        hs = self.c.get("gpu_hosts") or [[h, l] for h, l in ((self.c.get("remote_host"), "GPU host"),
                                                         (self.c.get("storage_host"), "storage host"), (self.c.get("nuc_host"), "NUC")) if h]
                        res, th = {}, []
                        def one(t, l):
                            res[t] = self._gpu_linux(t, l)
                        for t, l in hs:
                            th.append(threading.Thread(target=one, args=(t, l), daemon=True)); th[-1].start()
                        for x in th:
                            x.join(20)
                        cards = [self._gpu_mac()]
                        hosts = [{"label": self.c.get("mac_label", "Mac"), "ok": True}]
                        for t, l in hs:
                            cs, ok = res.get(t, ([], False))
                            cards += cs; hosts.append({"label": l, "ok": ok, "gpus": len(cs)})
                        for c in cards:
                            k = c["host"] + "|" + str(c.get("id"))
                            h = self._gpu_hist.setdefault(k, [])
                            h.append(c.get("util")); del h[:-60]
                            c["hist"] = h[:]
                        self._gpu_last = {"cards": cards, "hosts": hosts, "at": time.strftime("%H:%M:%S")}
                    except Exception as e:
                        self._gpu_last["error"] = str(e)[:200]
                    time.sleep(10)
            threading.Thread(target=loop, daemon=True).start()
        return self._gpu_last

    def sorty_runs(self):
        """2026-11-15 (Dan: "fix the board so it names the job"): live desktop_sort.py runs on this Mac, any folder.
        SRC/DEST come from the process environment (ps eww; defaults = the script's), progress from DEST/plan.log.
        Cached 10 s. -> [{pid, mode, src, dest, n, total, elapsed_s}]"""
        t, v = getattr(self, "_sorty", (0, None))
        if v is not None and time.time() - t < 10:
            return v
        v = []
        for l in (sh(["ps", "-Ao", "pid=,etime=,args="], timeout=6) or "").splitlines():
            f = l.split(None, 2)
            m = re.search(r"desktop_sort\.py(?:\s+(plan|apply|verify|trash))?", f[2]) if len(f) == 3 else None
            if not m or "ython" not in f[2].split()[0]:
                continue
            env = sh(["ps", "eww", "-o", "command=", "-p", f[0]], timeout=4) or ""
            g = lambda k, d: (re.search(r"\s" + k + r"=(\S+)", env) or [None, d])[1]
            r = {"pid": int(f[0]), "mode": m.group(1) or "plan", "src": g("SRC", "~/Desktop"), "dest": g("DEST", DATA2 + "/_desktop_sorted_2026-11-07"),
                 "n": None, "total": None, "elapsed_s": self._etime(f[1])}
            try:
                with open(os.path.join(r["dest"], "plan.log"), "rb") as fh:
                    fh.seek(0, 2); fh.seek(max(0, fh.tell() - 2000))
                    pm = re.findall(r"planned (\d+)/(\d+)", fh.read().decode(errors="ignore"))
                if pm and r["mode"] == "plan":
                    r["n"], r["total"] = int(pm[-1][0]), int(pm[-1][1])
            except OSError:
                pass
            v.append(r)
        self._sorty = (time.time(), v)
        return v

    @staticmethod
    def _sorty_text(r):
        return f"S.O.R.T.Y. {r['mode']}: {r['src']}" + (f", {r['n']}/{r['total']}" if r["total"] else "")

    def _client_label(self, args):
        if "desktop_sort.py" in args:
            m = re.search(r"desktop_sort\.py(?:\s+(\w+))?", args); mode = (m.group(1) if m else None) or "plan"
            r = next((x for x in self.sorty_runs() if x["mode"] == mode), None)
            if r:
                return f"desktop_sort.py {mode} ({self._sorty_text(r)})"
        for pat, lab in self.c.get("ollama_now", {}).get("labels", []):
            if re.search(pat, args): return lab
        for key, lab in self.c.get("recon_jobs", {}).get("jobs", []):
            if key in args: return lab
        m = re.search(r"([\w.-]+\.(?:py|sh))\b", args)
        return m.group(1) if m else args.split()[0].rsplit("/", 1)[-1][:40]

    def _remote_ip(self):
        if not hasattr(self, "_rip"):
            hn = re.search(r"^hostname (\S+)", sh(["ssh", "-G", self.c["remote_host"]]) or "", re.M)
            self._rip = hn.group(1) if hn else ""
        return self._rip

    def _models(self, js):
        try: ps = json.loads(js or "{}").get("models", [])
        except ValueError: return None
        return [{"name": m.get("name"), "vram_gb": round(m.get("size_vram", 0) / 2**30, 1), "ctx": m.get("context_length")} for m in ps]

    @staticmethod
    def _state(models, gpu, runner_cpu, n_open):
        if models is None: return "unreachable"
        if not models: return "busy (loading)" if n_open else "idle"
        if (gpu or 0) >= 50 or (n_open and ((gpu or 0) >= 10 or (runner_cpu or 0) >= 30)): return "generating"
        return "loaded, idle"

    def mac_ollama_clients(self):
        """{pid: host_key} for Mac processes with an open TCP connection to an Ollama port (local or on the GPU host)."""
        rip, out = self._remote_ip(), {}
        for l in (sh(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:ESTABLISHED", "-Fpn"], timeout=8) or "").splitlines():
            if l.startswith("p"): pid = int(l[1:])
            elif l.startswith("n") and "->" in l:
                peer = l.split("->", 1)[1]; host, _, port = peer.rpartition(":")
                if port.isdigit() and int(port) in self.OLLAMA_PORTS:
                    out[pid] = "mac" if host in ("127.0.0.1", "[::1]", "localhost") else ("linux" if host == rip else host)
        return out

    def ollama_now(self):
        t, cached = getattr(self, "_oll", (0, None))
        if cached and time.time() - t < 10: return cached
        hosts = []
        # this Mac
        procs = {}
        for l in (sh(["ps", "-Ao", "pid=,pcpu=,etime=,args="], timeout=8) or "").splitlines():
            f = l.split(None, 3)
            if len(f) == 4 and f[0].isdigit(): procs[int(f[0])] = (float(f[1] or 0), f[2], f[3])
        runner = sum(c for c, _, a in procs.values() if re.search(r"ollama (runner|serve)|ollama_llama_server", a))
        io = sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], timeout=8)
        gm = re.search(r'"Device Utilization %"=(\d+)', io or ""); mgpu = int(gm.group(1)) if gm else None
        mm = self._models(sh(["curl", "-s", "-m", "2", "127.0.0.1:11434/api/ps"], timeout=4))
        cl = self.mac_ollama_clients()
        def etime_s(et):
            e = [int(x) for x in et.replace("-", ":").split(":") if x.isdigit()]; e = [0] * (4 - len(e)) + e
            return e[0] * 86400 + e[1] * 3600 + e[2] * 60 + e[3]
        mac_clients = [{"from": "mac", "to": h, "label": self._client_label(procs[p][2]), "elapsed_s": etime_s(procs[p][1])}
                       for p, h in cl.items() if p in procs and not re.search(r"ollama (serve|runner)|gptoss_shim", procs[p][2])
                       and not re.search(self.c.get("ollama_now", {}).get("skip_clients", r"agentsview|[Dd]ocker|\bpmb\b"), procs[p][2])]
        hosts.append({"host": "mac", "models": mm, "gpu": mgpu, "runner_cpu": round(runner, 1),
                      "clients": [c for c in mac_clients if c["to"] == "mac"]})
        # the GPU host (one ssh: loaded models, GPU, open requests and the client processes)
        cmd = ("curl -s -m 2 127.0.0.1:11434/api/ps; echo; echo ===; "
               "nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null; echo ===; "
               "ps -eo pcpu=,args= | grep -E '[o]llama (runner|serve)|[o]llama_llama_server' | awk '{s+=$1} END {print s+0}'; echo ===; "
               "ss -Htn state established '( sport = :11434 or sport = :11435 )' | awk '{print $4, $3}'; echo ===; "
               "for p in $(ss -Htnp state established '( dport = :11434 or dport = :11435 )' | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); do "
               "echo \"$(ps -o etimes= -p $p | tr -d ' ')|$(ps -o args= -p $p | cut -c1-200)\"; done")
        r = (sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", self.c["remote_host"], cmd], timeout=20) or "").split("===")
        if len(r) >= 5:
            lm_ = self._models(r[0].strip())
            g = [x.strip() for x in r[1].strip().split(",")]
            lg = int(g[0]) if len(g) == 3 and g[0].isdigit() else None
            try: lrun = float(r[2].strip() or 0)
            except ValueError: lrun = None
            rip = self._remote_ip()
            peers = [l.split() for l in r[3].strip().splitlines() if l.strip()]
            from_mac = sum(1 for pr in peers if len(pr) == 2 and not pr[0].startswith(("127.", "172.", "[::1]")) and pr[0].rsplit(":", 1)[0] != rip)
            lcl = []
            for l in r[4].strip().splitlines():
                if "|" in l:
                    el, a = l.split("|", 1)
                    if re.search(r"gptoss_shim|ollama (serve|runner)", a): continue   # the shim relays to Ollama; name the real caller
                    lcl.append({"from": "linux", "to": "linux", "label": self._client_label(a), "elapsed_s": int(el) if el.isdigit() else None})
            lcl += [c for c in mac_clients if c["to"] == "linux"]
            hosts.append({"host": "linux", "models": lm_, "gpu": lg, "gpu_mem": f"{g[1]} / {g[2]} MiB" if len(g) == 3 else None,
                          "runner_cpu": lrun, "open": len(peers), "from_mac": from_mac, "clients": lcl})
        else:
            hosts.append({"host": "linux", "models": None, "clients": [c for c in mac_clients if c["to"] == "linux"]})
        # optional extra Ollama hosts, e.g. [ollama_now] extra = [["unraid", "http://<ip>:11435"]]
        for key, url in self.c.get("ollama_now", {}).get("extra", []):
            hosts.append({"host": key, "models": self._models(sh(["curl", "-s", "-m", "2", url.rstrip("/") + "/api/ps"], timeout=4)),
                          "clients": [c for c in mac_clients if c["to"] not in ("mac", "linux")]})
        for h in hosts:
            h.setdefault("open", len(h.get("clients", [])))
            h["state"] = self._state(h.get("models"), h.get("gpu"), h.get("runner_cpu"), h.get("open") or len(h.get("clients", [])))
        order = {"generating": 0, "busy (loading)": 1, "loaded, idle": 2, "idle": 3, "unreachable": 4}
        hosts.sort(key=lambda h: order.get(h["state"], 5))
        out = {"time": time.strftime("%H:%M:%S"), "hosts": hosts}
        self._oll = (time.time(), out); return out

    def hosts(self):
        """Host badges: [icon, "name · role"]. Names come from host_labels in the config (defaults are generic)."""
        h = {"mac": ["🍎", "Mac · this computer"], "linux": ["🐧", "GPU host · Linux"], "unraid": ["🗄", "Server · Unraid"], "win": ["🪟", "PC · Windows"]}
        for k, v in self.c.get("host_labels", {}).items():
            if k in h: h[k][1] = v
        return h

    @staticmethod
    def _etime(et):
        d, _, rest = et.rpartition("-"); parts = [int(x) for x in rest.split(":")]
        while len(parts) < 3: parts.insert(0, 0)
        return (int(d) if d else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]

    def local_jobs(self, lm, by_hash):
        """Work running on this computer, read from the process list: cutting pieces, quick triage, silence checks, uploads, batch scripts.
        Progress is real where a file or log can be measured (piece bytes, batch lines) and an estimate otherwise."""
        jobs, PIECE = [], 900 * 48000 * 2   # a 15-min 48 kHz mono 16-bit piece
        for ln in sh(["ps", "-axo", "pid=,etime=,command="]).splitlines():
            f = ln.strip().split(None, 2)
            if len(f) < 3:
                continue
            pid, el, cmd = int(f[0]), self._etime(f[1]), f[2]
            m = re.search(r"quick_triage\.py (\S+)", cmd)
            if m and "python" in cmd:
                jobs.append({"label": m.group(1), "stage": "quick triage (whisper.cpp small.en)", "elapsed_s": el, "pids": [pid], "pct": min(95, int(100 * el / 12)), "est": True}); continue
            if cmd.startswith(("ffmpeg", "/opt/homebrew/bin/ffmpeg", "nice")) and "ffmpeg" in cmd:
                out = re.search(r"(\S+/(?:auto_chunks|long_chunks_[\w-]+)/([\w]+)\.wav)\s*$", cmd)
                if out and " -ss " in cmd:
                    size = os.path.getsize(out.group(1)) if os.path.exists(out.group(1)) else 0
                    jobs.append({"label": out.group(2), "stage": "cutting 15-min piece", "elapsed_s": el, "pids": [pid], "pct": min(99, int(100 * size / PIECE)), "est": False}); continue
                if "silencedetect" in cmd:
                    w = re.search(r"-i (\S+/([\w]+)\.wav)", cmd)
                    jobs.append({"label": w.group(2) if w else "?", "stage": "silence check", "elapsed_s": el, "pids": [pid], "pct": min(95, int(100 * el / 4)), "est": True}); continue
            m = re.search(r"scp .*?/([\w]+)(?:\.orig48k)?\.wav \S*:", cmd)
            if m and cmd.startswith("scp"):
                jobs.append({"label": m.group(1), "stage": "upload to GPU host", "elapsed_s": el, "pids": [pid], "pct": None, "est": True}); continue
        for name, log, total, *rest in self.batch_jobs():   # [name, log file, expected lines (0 = open-ended: copies, uploads), optional status file, optional count regex]
            # 2026-11-05 (Dan: "can the blink pull stats and other background jobs better inform status and progress"): a fresh
            # status file (written by the job, "n/total what" or free text) keeps the row up while the log is quiet, and its
            # n/total overrides the line count. A 5th field counts only log lines matching that regex (one per finished item).
            now = rest[0] if rest else ""
            fresh = bool(now) and os.path.exists(now) and time.time() - os.path.getmtime(now) < 600
            if not os.path.exists(log) or (total and not fresh and time.time() - os.path.getmtime(log) >= 3600):
                continue
            lines = [x for x in open(log, errors="ignore").read().replace("\r", "\n").splitlines() if x.strip()]
            done = any(re.search(r"DONE\b|\bdone\b \{|^done\b", x) for x in lines[-2:])   # 2026-10-12: "done 36 files" too   # 2026-10-11: X_DONE markers count (\bDONE missed TOWER_COPY_DONE)
            cnt = [x for x in lines if re.search(rest[1], x)] if len(rest) > 1 and rest[1] else lines
            nowtxt = open(now, errors="ignore").read().strip() if fresh else ""
            frac = re.match(r"(\d+)\s*/\s*(\d+)\b", nowtxt)
            if frac and int(frac.group(2)) > 0:
                total, cnt = int(frac.group(2)), [None] * int(frac.group(1))
            done = done or (total and len(cnt) >= total and not frac)
            if done or (not total and not fresh and time.time() - os.path.getmtime(log) >= 6 * 3600):
                continue
            el = int(time.time() - getattr(os.stat(log), "st_birthtime", os.path.getctime(log)))
            n = len(cnt)
            stage = f"batch: {n} of {total}" + ("" if frac else " pieces") if total else "running"
            pids = sh(["/usr/sbin/lsof", "-t", log]).split()
            if not total:   # 2026-10-12: open-ended jobs (copies) — check the processes holding the log
                stats = sh(["ps", "-o", "stat=", "-p", ",".join(pids)]).split() if pids else []
                idle = int(time.time() - os.path.getmtime(log))
                if not stats and idle >= 600:   # lsof sees nothing under launchd on this Mac, so fall back to log idle time
                    stage = f"no log updates for {idle // 60} min (paused or stopped)"
                elif any(x.startswith("T") for x in stats):
                    stage = "PAUSED (process stopped)"
            if fresh:   # the job's own "working on" line
                stage += " · now: " + (nowtxt[frac.end():].strip() if frac else nowtxt)[:120]
            elif lines:   # else the last finished piece (log line minus its time stamp)
                stage += " · last: " + re.sub(r"^\S+ ", "", lines[-1])[:120]
            left = int(el / n * (total - n)) if total and n > 1 else None
            # 2026-11-21 (Dan: "fix the board time left estimate"): a feed log that starts mid-job (Blink cloud pull,
            # 22k of 120k done when its status log began) made el/n say "3 min". Same method as the 11/16 notice-row
            # fix: rate from the timestamped "N/M" lines of the last 30 minutes, when there are two that moved.
            try:
                pts = []
                for ln in lines[-40:]:
                    m_ = re.search(r"(20\d\d-\d\d-\d\d \d\d:\d\d:\d\d).*?\b(\d{1,7})/(\d{1,7})\b", ln)
                    if m_ and 0 < int(m_.group(3)) >= int(m_.group(2)):
                        pts.append((time.mktime(time.strptime(m_.group(1), "%Y-%m-%d %H:%M:%S")), int(m_.group(2)), int(m_.group(3))))
                pts = [p for p in pts if p[2] == pts[-1][2] and time.time() - p[0] <= 1800][-8:] if pts else []
                if len(pts) >= 2 and pts[-1][0] > pts[0][0] and pts[-1][1] > pts[0][1]:
                    per_s = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])
                    left = int((pts[-1][2] - pts[-1][1]) / per_s)
            except Exception: pass
            host = self.batch_host(name, rest)
            jobs.append({"label": name, "stage": self.redact(stage) if self.redact else stage, "elapsed_s": el, "host": host,
                         "pct": int(100 * n / total) if total else None, "est": left is not None, "left_s": left,
                         "pids": pids if host == "mac" else []})
        for r in self.sorty_runs():   # 2026-11-15: a live S.O.R.T.Y. run is a job row, whatever folder it sorts
            jobs.append({"label": f"S.O.R.T.Y. sort ({r['mode']}): {r['src']} to {r['dest']}", "stage": (f"planned {r['n']} of {r['total']}" if r["total"] else "running") + " · local model on the Mac GPU",
                         "elapsed_s": r["elapsed_s"], "pids": [str(r["pid"])], "pct": int(100 * r["n"] / r["total"]) if r["total"] else None, "est": False,
                         "left_s": int(r["elapsed_s"] / r["n"] * (r["total"] - r["n"])) if r["total"] and r["n"] else None})
        for j in jobs:
            j.setdefault("host", "mac")
            j.update(self.usage_pids(j.pop("pids", []), "mj_" + j["label"])); j["limit"] = self.limit_of(j) if "cpu" in j else ""
            j["queue"] = self.queue_of(j["label"], lm, by_hash) if j["label"] not in (b[0] for b in self.batch_jobs()) else "batch"
        return jobs

    # ---------- 2026-11-05 clarity redesign: host lanes, pipelines, 15-day archive ----------
    def batch_host(self, name, rest):
        """Where a batch job does its work: 6th config field (mac / linux / unraid), else the first
        [batch_host_patterns] regex that matches the row name, else this computer."""
        if len(rest) > 2 and rest[2] in self.hosts():
            return rest[2]
        for host, rx in self.c.get("batch_host_patterns", []):
            if re.search(rx, name):
                return host
        return "mac"

    PH_KIND = {"pictures": r"\.(jpe?g|png|heic|webp|gif|dng)$", "videos": r"\.(mp4|mov|3gp|mkv|webm)$",
               "recordings": r"\.(m4a|mp3|wav|amr|aac|ogg|opus|3ga|flac)$", "tasks": r"tasks?[^/]*\.(json|csv|txt|db|ics)$"}

    def phones(self):
        """2026-11-09 (Dan): totals saved from each phone across all its pulls (texts, picture messages, calls from
        PULL_LOG 'content://X rows=N'; pictures / videos / recordings / tasks by file type in SHA256SUMS*.txt).
        Counts only. Grouped by serial in the folder name. Recomputed in the background when a pull folder changes."""
        pc = self.c.get("phones", {})
        root = pc.get("root", DATA2 + "/backups")
        dirs = [d for d in glob.glob(os.path.join(root, "_phone_*")) if os.path.isdir(d)]
        sig = (len(dirs), max([os.path.getmtime(d) for d in dirs] or [0]))
        cur = getattr(self, "_phones", (None, []))
        if cur[0] == sig or getattr(self, "_phones_busy", False):
            return cur[1]
        def work():
            groups = {}
            for d in sorted(dirs):
                b = os.path.basename(d)
                m = re.search(r"(LMV[A-Za-z0-9]+|[A-Z0-9]{10,})", b)
                if not m:
                    continue
                sums = glob.glob(os.path.join(d, "SHA256SUMS*.txt")) + glob.glob(os.path.join(d, "*", "SHA256SUMS*.txt"))
                lg = os.path.join(d, "PULL_LOG.txt")
                if not sums and not os.path.exists(lg):
                    continue
                key = m.group(1)
                name = re.sub(r"^_phone_|_?" + re.escape(key) + r".*$", "", b).replace("_", " ").strip() or key
                g = groups.setdefault(key, {"serial": key, "name": pc.get("labels", {}).get(key, name), "pulls": 0, "files": 0,
                                            "texts": 0, "mms": 0, "calls": 0, "pictures": 0, "videos": 0, "recordings": 0, "tasks": 0, "last": ""})
                g["pulls"] += 1
                dt_ = re.search(r"\d{4}-\d\d-\d\d\w*", b)
                if dt_ and dt_.group(0) > g["last"]:
                    g["last"] = dt_.group(0)
                for f in sums:
                    try:
                        for ln in open(f, errors="replace"):
                            nm = ln.rstrip("\n").split("  ", 1)[-1].lower()
                            g["files"] += 1
                            for k, rx in self.PH_KIND.items():
                                if re.search(rx, nm):
                                    g[k] += 1; break
                    except OSError:
                        pass
                if os.path.exists(lg):
                    t = open(lg, errors="replace").read()
                    for k, prov in (("texts", "sms"), ("mms", "mms"), ("calls", "call_log/calls")):
                        g[k] += sum(int(x) for x in re.findall(r"content://" + re.escape(prov) + r" rows=(\d+)", t)[-1:])
            self._phones = (sig, sorted(groups.values(), key=lambda g: -g["files"]))
            self._phones_busy = False
        self._phones_busy = True
        threading.Thread(target=work, daemon=True).start()
        return cur[1]

    def staged(self, cov):
        """2026-11-09 (Dan: "staged jobs remaining ... on job board so I can see them"): [[staged]] in the config:
        name, why (the recon reason), who (agent / Dan), and how it counts as done: done_if (a file exists),
        coverage_rx (pull folders whose recordings still need transcripts), or cmd (prints 'left=<n>' and a line)."""
        t, v = getattr(self, "_staged", (0, None))
        if v is not None and time.time() - t < 60:
            return v
        out = []
        for it in self.c.get("staged", []):
            left, now = None, it.get("now", "")
            if it.get("done_if") and glob.glob(it["done_if"]):
                left = 0
            elif it.get("coverage_rx"):
                ps_ = [x for x in (cov or {}).get("pulls", []) if re.search(it["coverage_rx"], x.get("pull", ""))]
                left = sum(x.get("uncovered", 0) + x.get("queued", 0) for x in ps_)
                now = f"{left} recording(s) without a transcript in {len(ps_)} pull(s)" if ps_ else "no matching pull yet"
            elif it.get("cmd"):
                lines = [x.strip() for x in (sh(["/bin/sh", "-c", it["cmd"]], timeout=10) or "").splitlines() if x.strip()]
                left = next((int(x[5:]) for x in lines if re.fullmatch(r"left=\d+", x)), None)
                lines = [x for x in lines if not re.fullmatch(r"left=\d+", x)]
                now = lines[-1] if lines else now
            state = "done" if left == 0 else "open"
            # 2026-11-25 (Dan: "job board should popup - needs your eye clickable link to page for review"): url = the page
            # to open (a /f/<abs path> file under the review root, or any http link); the row's name becomes the link.
            out.append({"name": it["name"], "why": it.get("why", ""), "who": it.get("who", "agent"), "state": state, "url": it.get("url", ""),
                        "left": left, "now": self.redact(now[:160]) if self.redact else now[:160]})
        out.sort(key=lambda x: x["state"] == "done")
        self._staged = (time.time(), out)
        return out

    def pape(self):
        """2026-11-09 (Dan): P.A.P.E. paper scans. Batches under [pape].root, what each scan holds (pages, OCR words),
        whether it was processed (searchable + PDF/UA + briefs), and what is running now."""
        pc = self.c.get("pape", {})
        root = pc.get("root", DATA2 + "/backups/_paper_scans")
        proc = os.path.join(root, "pape_processing")
        done = {}
        for d in glob.glob(os.path.join(proc, "*", "*_*")):
            if os.path.isdir(d) and os.path.exists(os.path.join(d, "original.pdf")):
                done[os.path.basename(d).split("_", 1)[0]] = d
        batches = []
        for d in sorted(glob.glob(os.path.join(root, "20??-??-??*")), reverse=True)[:30]:
            pdfs = [f for f in sorted(glob.glob(os.path.join(d, "*.pdf"))) if not re.search(r"\.(tagged|unrotated|raw)\.pdf$|_raw\.pdf$", f)]
            cl = os.path.join(d, "custody_log.txt")
            pages = words = 0
            if os.path.exists(cl):
                for ln in open(cl, errors="ignore"):
                    m = re.search(r"(\d+) page images, OCR (\d+) words", ln)
                    if m:
                        pages += int(m.group(1)); words += int(m.group(2))
            nproc = 0
            for f in pdfs:
                try:
                    h = hashlib.sha256(open(f, "rb").read()).hexdigest()[:12]
                except OSError:
                    continue
                nproc += h in done
            lg = os.path.join(d, "PULL_LOG.txt")
            last = open(lg, errors="ignore").read().strip().splitlines()[-1:] if os.path.exists(lg) else []
            batches.append({"folder": os.path.basename(d), "scans": len(pdfs), "processed": nproc, "pages": pages,
                            "words": words, "last": (last[0] if last else "")[:140]})
        running = [x for x in sh(["ps", "-Ao", "args="]).splitlines() if re.search(r"pape_(scan|process|batch)", x) and "grep" not in x]
        blog = os.path.join(root, "pape_batches.log")
        tail = open(blog, errors="ignore").read().splitlines()[-8:] if os.path.exists(blog) else []
        return {"batches": batches, "running": [re.sub(r"^.*?(scripts/pape_\w+\.\w+.*)$", r"\1", x)[:140] for x in running],
                "log": tail, "buttons": [{"k": k, "label": b.get("label", k), "confirm": b.get("confirm", "")} for k, b in pc.get("buttons", {}).items()],
                "scanner": pc.get("scanner_hint", "")}

    def pape_action(self, k):
        b = self.c.get("pape", {}).get("buttons", {}).get(k)
        if not b or not b.get("cmd"):
            return {"error": "no such P.A.P.E. button"}
        if self.pape()["running"]:
            return {"error": "a P.A.P.E. scan or process is already running; wait for it to finish"}
        subprocess.Popen(["/bin/sh", "-c", b["cmd"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True, "started": b.get("label", k)}

    def pape_page(self):
        P = self.pape()
        e = lambda x: html.escape(str(x or ""))
        btn = "".join(f'<button onclick="go({json.dumps(b["k"])},{e(json.dumps(b["confirm"]))})">{e(b["label"])}</button> ' for b in P["buttons"])
        rows = "".join(f'<tr><td><b>{e(b["folder"])}</b></td><td>{b["scans"]}</td><td>{b["processed"]} of {b["scans"]}</td>'
                       f'<td>{b["pages"]}</td><td>{b["words"]}</td><td class="small muted">{e(b["last"])}</td></tr>' for b in P["batches"])
        body = (f'<h1>P.A.P.E. paper scans</h1><div class="muted">Paper Accessibility, Parsing &amp; Evidence: scan, OCR, PDF/UA copy, '
                f'briefs, custody files. All local. <a href="/">Back to the board</a></div>'
                f'<section><b>Run</b><div style="margin:.5em 0">{btn}</div><div class="small muted">{e(P["scanner"])}</div>'
                f'<div class="small" style="margin-top:.4em"><b>Running now:</b> {" · ".join(map(e, P["running"])) or "nothing"}</div></section>'
                f'<section><b>Batches</b> <span class="muted small">(folders under the scan root, newest first; refresh to update)</span>'
                f'<table><tr><th>Folder</th><th>Scans</th><th>Processed</th><th>Pages</th><th>OCR words</th><th>Last step</th></tr>{rows}</table></section>'
                f'<section><b>Batch log</b><pre class="small">{e(chr(10).join(P["log"])) or "empty"}</pre></section>'
                '<script>const TOKEN="__TOKEN__";async function go(k,msg){if(msg&&!confirm(msg))return;'
                'const r=await fetch("/api/pape",{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify({k})});'
                'if(r.status===403){location.reload();return}const j=await r.json();alert(j.error?"Not started: "+j.error:"Started: "+j.started);location.reload()}'
                'setTimeout(()=>location.reload(),20000)</script>')
        page = PAGE_HEAD.replace("__TITLE__", "P.A.P.E. scans") + body + "</body></html>"
        return self.redact(page) if self.redact else page

    def temps_page(self, hours=24):
        """2026-11-19 (Dan: "chart the temps to job board so i can know how much big jobs cook my guts"): room
        temperatures from old phones (scripts/room_temp_logger.sh -> log_clog/room_temp.csv) over machine load
        (log_clog/machine_load.csv: MRGPU GPU watts/temp, Tower and Mac load, heavy jobs). Server-side SVG, no JS."""
        import csv as _csv, datetime as _dt
        e = lambda x: html.escape(str(x if x is not None else ""))
        LC = os.environ.get("LOG_CLOG", _lp("log_clog", DATA2 + "/logs"))
        now = _dt.datetime.now(); t0 = now - _dt.timedelta(hours=hours)
        def rows(fn):
            try:
                out = []
                for r in _csv.DictReader(open(os.path.join(LC, fn))):
                    try:
                        r["_t"] = _dt.datetime.strptime(r["time"], "%Y-%m-%d %H:%M:%S")
                    except (ValueError, KeyError, TypeError):
                        continue
                    if r["_t"] >= t0:
                        out.append(r)
                return out
            except OSError:
                return []
        R, M = rows("room_temp.csv"), rows("machine_load.csv")
        f = lambda v: float(v) if v not in (None, "") and re.fullmatch(r"-?[0-9.]+", str(v)) else None
        W, H, L, T = 980, 230, 46, 14
        X = lambda t: L + (t - t0).total_seconds() / (hours * 3600) * (W - L - 10)
        cols = ["#7fd4ff", "#ffb347", "#b48cff", "#7ee08a", "#ff6b8b", "#e0d76a"]
        def axis(lo, hi, unit, n=5):
            g = ""
            for i in range(n + 1):
                v = lo + (hi - lo) * i / n; y = T + (H - T - 22) * (1 - i / n)
                g += f'<line x1="{L}" x2="{W-10}" y1="{y:.1f}" y2="{y:.1f}" stroke="#ffffff14"/><text x="{L-6}" y="{y+4:.1f}" text-anchor="end" font-size="11" fill="#9aa">{v:.0f}{unit}</text>'
            for hh in range(0, hours + 1, max(1, hours // 8)):
                tt = t0 + _dt.timedelta(hours=hh); x = X(tt)
                g += f'<text x="{x:.1f}" y="{H-4}" text-anchor="middle" font-size="11" fill="#9aa">{tt:%H:%M}</text>'
            return g
        def Y(v, lo, hi):
            return T + (H - T - 22) * (1 - (v - lo) / ((hi - lo) or 1))
        # heavy-job bands (same on both charts)
        bands, cur = [], None
        for r in M:
            hj = (r.get("heavy_jobs") or "").strip()
            if hj and (not cur or cur[2] != hj):
                if cur: bands.append(cur)
                cur = [r["_t"], r["_t"], hj]
            elif hj and cur:
                cur[1] = r["_t"]
            elif not hj and cur:
                cur[1] = r["_t"]; bands.append(cur); cur = None
        if cur: cur[1] = now; bands.append(cur)
        bandsvg = "".join(f'<rect x="{X(a):.1f}" y="{T}" width="{max(2, X(b) - X(a)):.1f}" height="{H-T-22}" fill="#ff8a3d22"><title>{e(lbl)}</title></rect>' for a, b, lbl in bands)
        # chart 1: room temps (est. room C); charging readings drawn hollow (a charger warms the phone)
        rooms = list(dict.fromkeys(r["room"] for r in R if f(r.get("est_room_c")) is not None))
        F = lambda c: c * 9 / 5 + 32  # Dan 11/19: "can temps show in F please"
        vals = [F(f(r["est_room_c"])) for r in R if f(r.get("est_room_c")) is not None]
        lo, hi = (min(vals) - 2, max(vals) + 2) if vals else (60, 95)
        c1, leg1 = "", ""
        for i, rm in enumerate(rooms):
            pts = [(X(r["_t"]), Y(F(f(r["est_room_c"])), lo, hi), r.get("charging") == "yes") for r in R if r["room"] == rm and f(r.get("est_room_c")) is not None]
            col = cols[i % len(cols)]
            c1 += f'<polyline fill="none" stroke="{col}" stroke-width="2" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y, _ in pts)}"/>'
            c1 += "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{"none" if ch else col}" stroke="{col}"/>' for x, y, ch in pts)
            last = [r for r in R if r["room"] == rm][-1]
            lc = f(last.get("est_room_c"))
            reading = f"{F(lc):.0f} &deg;F" if lc is not None else "offline"
            leg1 += f'<span style="color:{col}">&#9632; {e(rm)}: <b>{reading}</b>{" (charging)" if last.get("charging") == "yes" else ""}</span> &nbsp; '
        # Blink cameras' own temperature sensors (scripts/blink_temps.py -> blink_temps.csv, already in F), dashed
        B = [r for r in rows("blink_temps.csv") if f(r.get("temp_f")) is not None]
        if B:
            bv = [f(r["temp_f"]) for r in B]
            lo, hi = min(lo, min(bv) - 2), max(hi, max(bv) + 2)
            c1 = ""  # redraw the phone lines on the widened scale
            for i, rm in enumerate(rooms):
                pts = [(X(r["_t"]), Y(F(f(r["est_room_c"])), lo, hi), r.get("charging") == "yes") for r in R if r["room"] == rm and f(r.get("est_room_c")) is not None]
                col = cols[i % len(cols)]
                c1 += f'<polyline fill="none" stroke="{col}" stroke-width="2" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y, _ in pts)}"/>'
                c1 += "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{"none" if ch else col}" stroke="{col}"/>' for x, y, ch in pts)
            for j, cam in enumerate(dict.fromkeys(r["camera"] for r in B)):
                col = cols[(len(rooms) + j) % len(cols)]
                pts = [(X(r["_t"]), Y(f(r["temp_f"]), lo, hi)) for r in B if r["camera"] == cam]
                c1 += f'<polyline fill="none" stroke="{col}" stroke-width="1.6" stroke-dasharray="5 4" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in pts)}"/>'
                leg1 += f'<span style="color:{col}">&#9476; Blink {e(cam)}: <b>{f([r for r in B if r["camera"] == cam][-1]["temp_f"]):.0f} &deg;F</b></span> &nbsp; '
        svg1 = f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Room temperatures">{axis(lo, hi, "&#176;")}{bandsvg}{c1}</svg>'
        # chart 2: machines (0-100 scale: GPU watts, GPU C, Tower/Mac/MRGPU load x10, CPU C)
        series = [("MRGPU GPU watts", "mrgpu_gpu_w", "w"), ("MRGPU GPU °F", "mrgpu_gpu_c", "f"), ("MRGPU CPU °F", "mrgpu_cpu_c", "f"),
                  ("Tower CPU °F", "tower_cpu_c", "f"), ("Tower load ×20", "tower_load1", 20), ("Mac load ×20", "mac_load1", 20)]
        conv = lambda v, sc: F(v) if sc == "f" else (v if sc == "w" else v * sc)
        c2, leg2 = "", ""
        for i, (nm, k, sc) in enumerate(series):
            pts = [(X(r["_t"]), Y(min(200, conv(f(r.get(k)), sc)), 0, 200)) for r in M if f(r.get(k)) is not None]
            if not pts: continue
            col = cols[i % len(cols)]
            c2 += f'<polyline fill="none" stroke="{col}" stroke-width="2" points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in pts)}"/>'
            lv = f([r for r in M if f(r.get(k)) is not None][-1].get(k))
            shown = f"{F(lv):.0f}" if sc == "f" else f"{lv:g}"
            leg2 += f'<span style="color:{col}">&#9632; {e(nm)}: <b>{shown}</b></span> &nbsp; '
        svg2 = f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Machine load">{axis(0, 200, "")}{bandsvg}{c2}</svg>'
        jobs = "".join(f'<li><b>{a:%H:%M}&ndash;{b:%H:%M}</b> {e(lbl)}</li>' for a, b, lbl in bands[-12:]) or "<li>none in this window</li>"
        rng = " · ".join(f'<a href="/temps?h={h}">{h} h</a>' for h in (6, 24, 72, 168))
        body = (f'<h1>Temps vs. big jobs</h1><div class="muted">Room temperatures from old phones (°F, battery minus a set offset; hollow dots = phone charging, reads warm; dashed = Blink camera sensors) '
                f'and machine load, every 5 min. Orange bands = a heavy job held a machine slot. Window: last {hours} h · {rng} · <a href="/">Back to the board</a></div>'
                f'<section><b>Rooms</b><div class="small" style="margin:.3em 0">{leg1 or "no room readings yet"}</div>{svg1}</section>'
                f'<section><b>Machines</b><div class="small" style="margin:.3em 0">{leg2 or "no machine readings yet"}</div>{svg2}</section>'
                f'<section><b>Heavy jobs in this window</b><ul class="small">{jobs}</ul></section>'
                '<script>setTimeout(()=>location.reload(),300000)</script>')
        page = PAGE_HEAD.replace("__TITLE__", "Temps") + body + "</body></html>"
        return self.redact(page) if self.redact else page

    def lane_action(self, i, k=0):
        """2026-11-09 (Dan: "button press to run to approve the plan"): run [[lane_streams]][i].action.cmd once, detached.
        Only when the lane currently offers the button (its 'when' regex matches), so a double click cannot start it twice."""
        ls = self.c.get("lane_streams", [])
        acts = (ls[i].get("actions") or ([ls[i]["action"]] if ls[i].get("action") else [])) if 0 <= i < len(ls) else []
        if not 0 <= k < len(acts) or not acts[k].get("cmd"):
            return {"error": "no such button for that lane"}
        self._lanes = (0, None)
        if not any(a["i"] == i and a["k"] == k for x in self.lanes() for a in x["actions"]):
            return {"error": "not offered right now (already started or finished)"}
        subprocess.Popen(["/bin/sh", "-c", acts[k]["cmd"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        self._lanes = (0, None)
        return {"ok": True, "started": f'{ls[i]["name"]}: {acts[k].get("label", "")}'}

    def lanes(self):
        """[[lane_streams]] probes: host, name, cmd (shell; prints lines, optional 'age=<seconds>'), states [[regex, state]],
        stale_s. The last non-age line is shown as 'now'. Cached 20 s."""
        t, v = getattr(self, "_lanes", (0, None))
        if v is not None and time.time() - t < 20:
            return v
        out = []
        pipes = {p["name"]: p for p in self.pipelines()}
        pjobs = self.progress_jobs()
        for i, st in enumerate(self.c.get("lane_streams", [])):
            txt = sh(["/bin/sh", "-c", st["cmd"]], timeout=12)
            lines = [x.strip() for x in (txt or "").splitlines() if x.strip()]
            if st.get("sorty") and self.sorty_runs():   # 2026-11-15: follow the live run, whatever folder (the config probe knows only the Desktop run)
                r = self.sorty_runs()[0]
                lines = ["age=0", {"plan": "Planning", "apply": "Moving"}.get(r["mode"], "Checking") + f": {r['src']} to {r['dest']}" + (f", {r['n']} of {r['total']} planned" if r["total"] else "")]
            age = next((int(x[4:]) for x in lines if re.fullmatch(r"age=\d+", x)), None)
            # 2026-11-09 (Dan: "idle (no update) in red ... some jobs are finished"): work left = 'left=<n>' from the probe,
            # or [pipeline name, stage numbers] (pipeline_left), or progress job name prefixes (progress_left).
            left = next((int(x[5:]) for x in lines if re.fullmatch(r"left=\d+", x)), None)
            lines = [x for x in lines if not re.fullmatch(r"(age|left)=\d+", x)]
            if left is None and st.get("pipeline_left"):
                pn, idx = st["pipeline_left"][0], st["pipeline_left"][1:]
                pl = next((p for n_, p in pipes.items() if n_.startswith(pn)), None)
                if pl and pl["total"]:
                    left = max(0, max(pl["total"] - pl["failed"] - (pl["stages"][k]["count"] or 0) for k in idx))
            if left is None and st.get("progress_left"):
                js = [j for j in pjobs if any(j["name"].startswith(x) for x in st["progress_left"])]
                if js:
                    left = sum(max(0, j["total"] - j["count"]) for j in js)
            now = lines[-1] if lines else ""
            state = "unreachable" if not lines else "running"
            for rx, name in st.get("states", []):
                if lines and re.search(rx, now):
                    state = name; break
            stale = age is not None and age > st.get("stale_s", 900)
            if state in ("paused", "unreachable"):
                pass
            elif left == 0:
                state = "done"
                if st.get("done_text"):
                    now = st["done_text"]
            elif stale and left:
                state = f"stalled ({left} left, no update for {age // 60} min)"
            elif stale:
                state = f"quiet (no update for {age // 60} min)"
            extra = [x for x in lines[:-1] if st.get("extra_rx") and re.search(st["extra_rx"], x)]
            acts = st.get("actions") or ([st["action"]] if st.get("action") else [])
            shown = [{"i": i, "k": k, "label": a.get("label", "Run"), "confirm": a.get("confirm", "")}
                     for k, a in enumerate(acts) if re.search(a.get("when", "."), now)]
            out.append({"host": st.get("host", "mac"), "name": st["name"], "state": state, "left": left, "_age": age,
                        "now": self.redact(now[:160]) if self.redact else now[:160], "extra": extra[-2:], "actions": shown})
        # 2026-11-15 (Dan: "job board shows m4rv as up, no work, but 99% gpu"): jobs that announced themselves
        # (job notices, grokcode scripts/jobrun.sh) show under their machine too, so a busy machine never reads "no work".
        for n_ in self.notices():
            out.append({"host": n_.get("host", "mac"), "name": n_.get("label", "job"), "state": ("paused (process stopped)" + (f" · {n_['_pause']['reason'][:80]} · since {time.strftime('%m/%d %H:%M', time.localtime(n_['_pause']['since']))}" if n_.get("_pause") else " · no reason recorded: scripts/jobpause.sh record")) if n_.get("_stopped") else ("running · STALE: no log line for " + str(n_["_log_age"] // 60) + " min" if n_.get("_stale") else "running"), "left": None,
                        "pct": n_["_pct"], "left_s": n_["_left_s"], "now": n_["_prog"] or n_["_last"], "extra": [f"from: {n_['origin'][:120]}"] if n_.get("origin") else [], "actions": []})
        for d_ in self.done_hour():
            mins = max(1, int((d_["ended"] - d_["started"]) / 60))
            out.append({"host": d_["host"], "name": d_["label"], "state": "done", "left": 0, "_age": int(time.time() - d_["ended"]),
                        "now": "Finished " + time.strftime("%H:%M", time.localtime(d_["ended"])) + f" after {mins} min" + (" · " + d_["last"] if d_.get("last") else ""),
                        "extra": [f"from: {d_['origin'][:120]}"] if d_.get("origin") else [], "actions": []})
        idle = [x for x in out if x["state"] == "done" and (x.get("_age") is None or x["_age"] > 3600) and not x.get("actions")]
        self._lanes_idle = [{"host": x["host"], "name": x["name"]} for x in idle]
        out = [x for x in out if x not in idle]
        self._lanes = (time.time(), out)
        return out

    def done_hour(self, window=3600):
        """Announced jobs (jobrun.sh notices) that ended in the last hour (or `window` seconds), newest first, each with its log's last line."""
        nd_ = self.c.get("recon_jobs", {}).get("notice_dir", ""); out = []
        try:
            for ln in open(os.path.join(nd_, "_finished.jsonl")).read().splitlines()[-200:]:
                d_ = json.loads(ln)
                if time.time() - d_.get("ended", 0) <= window:
                    try:
                        with open(d_["log"], "rb") as lf:
                            lf.seek(max(0, os.path.getsize(d_["log"]) - 2000)); tl = [x for x in lf.read().decode("utf-8", "replace").strip().splitlines() if x.strip()]
                        d_["last"] = (self.redact(tl[-1][:110]) if self.redact else tl[-1][:110]) if tl else ""
                    except Exception: d_["last"] = ""
                    out.append(d_)
        except Exception: pass
        return sorted(out, key=lambda x: -x["ended"])

    def jobs_truth(self, apply=False):
        """2026-11-22 (Dan: "job board know purview of paused and stale items to sanity check the stale for automated
        updates without hinderance on other jobs"; CVE-FAUX-2026-0921). One answer an agent reads BEFORE it says a job is
        running / paused / dead: every announced job with state, why, since, resume condition and whether it is ready.
        apply=True (the 120 s loop): a paused job with auto=true whose resume_when test passes is resumed, but only when
        no network hold is on and no other unpaused heavy job runs on the same host. Pause records whose job is gone are
        moved to _paused/_orphans.jsonl.
        2026-11-23 ("can job board watch for paused items and cancel and reque vs gpu holding and queue borking"): a pause
        (SIGSTOP) frees no memory and no GPU, so a paused Mac job is shown with the memory it still holds (held_mb). A job
        started with jobrun.sh --requeue-ok (safe to cancel and start again) that is paused, holds REQUEUE_HELD_MB or more
        and is not ready after REQUEUE_AFTER_S is cancelled and queued (jobpause.sh requeue); records in _requeue/ are
        started again here when their test passes, one per host per pass. No other job is ever killed here.
        The resume tests run with /usr/sbin on PATH: under launchd `sysctl` was not found, so a swap test never passed."""
        REQUEUE_HELD_MB, REQUEUE_AFTER_S = 2000, 600
        # 2026-11-25 (Dan: "if held for jobs on job board, can they be tried again after 15 min unless strictly paused for
        # safety or user reasons"): a pause record without "strict" (jobpause.sh --strict safety|user) is a hold. After
        # RETRY_HOLD_S it is tried again on every pass: resumed if its resume_when passes (or it has none), no network
        # hold is on and no other heavy job runs on that host. Strict pauses keep the old rule (auto + resume_when only).
        # Old records with no "strict" key are treated as strict, so nothing paused before this rule starts by surprise.
        RETRY_HOLD_S = 900
        env_ = dict(os.environ, PATH="/usr/sbin:/sbin:/usr/bin:/bin:/opt/homebrew/bin:" + os.environ.get("PATH", ""))
        nd_ = self.c.get("recon_jobs", {}).get("notice_dir", ""); pdir = os.path.join(nd_, "_paused") if nd_ else ""
        now = time.time(); jobs = []; notes = []
        ns = self.notices()
        live = {n_["pid"] for n_ in ns}
        try: hold = bool((self.net_hold_status() or {}).get("hold"))
        except Exception: hold = False
        busy = {}
        for n_ in ns:
            if not n_.get("_stopped") and n_.get("heavy"):
                busy.setdefault(n_.get("host", "mac"), []).append(n_.get("label", "job"))
        held = {}
        if any(n_.get("_stopped") and n_.get("host", "mac") == "mac" for n_ in ns):
            try:
                for ln in subprocess.run(["/usr/bin/top", "-l", "1", "-stats", "pid,mem"], capture_output=True, text=True, timeout=20).stdout.splitlines():
                    m_ = re.match(r"\s*(\d+)\s+(\d+(?:\.\d+)?)([KMG])", ln)
                    if m_: held[int(m_.group(1))] = float(m_.group(2)) * {"K": 1 / 1024, "M": 1, "G": 1024}[m_.group(3)]
            except Exception: pass
        for n_ in ns:
            pr = n_.get("_pause") or {}
            j = {"label": n_.get("label", "job"), "host": n_.get("host", "mac"), "pid": n_["pid"], "log": n_.get("log", ""), "key": self.job_key(n_), "requeue_ok": bool(n_.get("requeue")),
                 "log_age_s": n_.get("_log_age"), "progress": n_.get("_prog") or "", "last": n_.get("_last", "")}
            if n_.get("_stopped"):
                j.update(state="paused", reason=pr.get("reason", "no reason recorded"), since=pr.get("since"),
                         resume_when=pr.get("resume_when", ""), auto=bool(pr.get("auto")), ready=None)
                if j["since"]: j["paused_h"] = round((now - j["since"]) / 3600, 1)
                j["strict"] = pr.get("strict", "legacy") if pr else ""
                j["hold_retry"] = bool(pr) and not j["strict"] and now - (j["since"] or now) >= RETRY_HOLD_S
                if j["resume_when"]:
                    try: j["ready"] = subprocess.run(["/bin/sh", "-c", j["resume_when"]], capture_output=True, timeout=15, env=env_).returncode == 0
                    except Exception: j["ready"] = None
                elif j["hold_retry"]: j["ready"] = True
                if held and j["host"] == "mac":
                    j["held_mb"] = int(sum(held.get(int(p_), 0) for p_ in pr.get("pids", [n_["pid"]])))
                    if j["held_mb"] >= REQUEUE_HELD_MB and not j["ready"]:
                        gb = f"{j['held_mb'] / 1024:.1f} GB"
                        jp = os.path.join(os.path.dirname(n_.get("jobrun") or ""), "jobpause.sh")
                        if n_.get("requeue") and n_.get("argv") and os.path.exists(jp) and now - (j["since"] or now) >= REQUEUE_AFTER_S:
                            if apply:
                                try:
                                    subprocess.run(["bash", jp, "requeue", str(n_["pid"]), "--reason", f"board: paused and holding {gb} of memory; cancelled, starts again by itself ({j['reason'][:120]})",
                                                    "--resume-when", j["resume_when"]], capture_output=True, timeout=30, env=env_)
                                    j["state"] = "cancelled, queued to start again"; jobs.append(j); continue
                                except Exception as ex: notes.append(f"{j['label']}: cancel-and-requeue failed: {ex}")
                        else:
                            notes.append(f"{j['label']}: paused but still holds {gb} of memory (a pause frees none). " +
                                         ("It is cancelled and queued after 10 minutes." if n_.get("requeue") else "It was not started with --requeue-ok: end it by hand to get the memory back."))
                if not pr: notes.append(f"{j['label']}: paused with no reason recorded (scripts/jobpause.sh record {n_['pid']} --reason ...)")
                elif j["ready"]:
                    others = [x for x in busy.get(j["host"], []) if x != j["label"]]
                    if hold: notes.append(f"{j['label']}: ready to resume, waiting for the network hold to end")
                    elif others: notes.append(f"{j['label']}: ready to resume, waiting for {others[0]} on {j['host']}")
                    elif (j["auto"] or j["hold_retry"]) and apply:
                        try:
                            for p_ in pr.get("pids", [n_["pid"]]):
                                try: os.kill(int(p_), signal.SIGCONT)
                                except ProcessLookupError: pass    # 2026-11-23: one recorded pid had ended, so the rest stayed stopped and the record stayed
                            with open(os.path.join(pdir, "_resumed.jsonl"), "a") as f_:
                                f_.write(json.dumps({"notice_pid": n_["pid"], "label": j["label"], "resumed": now, "how": "board 15-min hold retry" if j["hold_retry"] and not j["auto"] else "board auto (resume_when passed)"}) + "\n")
                            os.remove(os.path.join(pdir, f"{n_['pid']}.json")); j["state"] = "resumed now"
                        except Exception as ex: notes.append(f"{j['label']}: auto-resume failed: {ex}")
                    else: notes.append(f"{j['label']}: ready to resume (resume_when passed); auto is off, resume by hand")
            elif n_.get("_stale"):
                j["state"] = "stale"; notes.append(f"{j['label']}: running but no log line for {n_['_log_age'] // 60} min")
            else:
                j["state"] = "running"
            jobs.append(j)
        for f_ in glob.glob(os.path.join(pdir, "*.json")) if pdir else []:
            try: pr = json.load(open(f_))
            except Exception: continue
            if pr.get("notice_pid") not in live:
                alive = []
                for p_ in pr.get("pids", []):
                    try: os.kill(int(p_), 0); alive.append(p_)
                    except OSError: pass
                if alive:
                    jobs.append({"label": pr.get("reason", "")[:60], "host": "mac", "pid": pr.get("notice_pid"), "state": "paused (no notice)", "pids": alive})
                elif apply:
                    with open(os.path.join(pdir, "_orphans.jsonl"), "a") as f2: f2.write(json.dumps(pr) + "\n")
                    os.remove(f_)
        started = set()
        _ord = self.job_order()
        def _rk(f_):
            try: k_ = self.job_key(json.load(open(f_))["notice"])
            except Exception: return (1, f_)
            return (0, _ord.index(k_)) if k_ in _ord else (1, f_)
        for f_ in sorted(glob.glob(os.path.join(nd_, "_requeue", "*.json")), key=_rk) if nd_ else []:
            try: q_ = json.load(open(f_)); n0 = q_["notice"]
            except Exception: continue
            host = n0.get("host", "mac")
            j = {"label": n0.get("label", "job"), "host": host, "pid": n0.get("pid"), "log": n0.get("log", ""), "key": self.job_key(n0), "requeue_ok": True, "state": "cancelled, queued to start again",
                 "reason": q_.get("reason", ""), "since": q_.get("since"), "resume_when": q_.get("resume_when", ""), "auto": True, "ready": True}
            if j["resume_when"]:
                try: j["ready"] = subprocess.run(["/bin/sh", "-c", j["resume_when"]], capture_output=True, timeout=15, env=env_).returncode == 0
                except Exception: j["ready"] = None
            if j["ready"]:
                if hold: notes.append(f"{j['label']}: ready to start again, waiting for the network hold to end")
                elif busy.get(host): notes.append(f"{j['label']}: ready to start again, waiting for {busy[host][0]} on {host}")
                elif host in started: notes.append(f"{j['label']}: ready to start again, next pass (one start per machine per pass)")
                elif apply:
                    try:
                        args = ["bash", n0["jobrun"], n0.get("label", "job"), "--host", host]
                        for k_ in ("log", "gain", "origin"):
                            if n0.get(k_): args += ["--" + k_, n0[k_]]
                        args += (["--heavy"] if n0.get("heavy") else []) + ["--requeue-ok", "--"] + list(n0["argv"])
                        out_ = open(n0["log"], "ab") if n0.get("log") else subprocess.DEVNULL
                        subprocess.Popen(args, cwd=n0.get("cwd") or None, stdin=subprocess.DEVNULL, stdout=out_, stderr=subprocess.STDOUT, start_new_session=True,
                                         env=dict(os.environ, PATH=n0.get("path") or env_["PATH"]))
                        with open(os.path.join(nd_, "_requeue", "_started.jsonl"), "a") as f2:
                            f2.write(json.dumps({"label": j["label"], "old_pid": n0.get("pid"), "started_again": now, "reason": j["reason"]}) + "\n")
                        os.remove(f_); started.add(host); j["state"] = "started again now"
                    except Exception as ex: notes.append(f"{j['label']}: start-again failed: {ex}")
            jobs.append(j)
        _ord = self.job_order()
        for j in jobs:
            j["rank"] = _ord.index(j["key"]) + 1 if j.get("key") in _ord else None
        jobs.sort(key=lambda j: (j["rank"] is None, j["rank"] or 0))
        # 2026-11-27: rate / done / ETA clock (log rolling window or speed-test seed), "frozen for heat" from the MRGPU job
        # guard instead of stale, and offload hints (which other machine could take part of it now). Suggestions only.
        try: self.meter.enrich(jobs)
        except Exception as ex: notes.append(f"meter: {ex}")
        for j in jobs:
            if j.get("frozen") and j["state"].startswith("frozen"):
                notes[:] = [x for x in notes if not x.startswith(j["label"] + ": running but no log line")]
        return {"at": now, "jobs": jobs, "notes": notes, "net_hold": hold}

    def job_recheck(self, pid=0):
        """2026-11-27 (Dan: "stale have refresh button"): re-read one job (or every stale job, pid=0) now: notice, pid,
        child processes, log age and last line, with no cache. A wrapped job (jobrun.sh) whose pid lives but has no child
        process left has lost its work: the page then offers Mark finished, or Re-queue for --requeue-ok jobs. Nothing is
        killed here."""
        self._lanes = (0, None); self._st = (0, None); self.meter.forget()
        kids = {}
        for r_ in (x.split() for x in sh(["ps", "-axo", "pid=,ppid="]).splitlines()):
            if len(r_) == 2: kids.setdefault(int(r_[1]), []).append(int(r_[0]))
        def desc(p_):
            out, todo = [], list(kids.get(p_, []))
            while todo:
                q_ = todo.pop(); out.append(q_); todo += kids.get(q_, [])
            return out
        live = {int(n_["pid"]): n_ for n_ in self.notices()}
        jt = self.jobs_truth(apply=False); self._jobs_truth = jt
        rows = {int(j["pid"]): j for j in jt["jobs"] if j.get("pid")}
        pids = [pid] if pid else [p_ for p_, j in rows.items() if j.get("state") == "stale"]
        res = []
        for p_ in pids:
            n_ = live.get(p_)
            if n_ is None:
                res.append({"pid": p_, "alive": False, "msg": "the process is gone; the board recorded it in _finished.jsonl and dropped the row"}); continue
            ch = desc(p_); wrapped = bool(n_.get("argv"))
            gone = wrapped and not ch
            j = rows.get(p_, {})
            age = n_.get("_log_age")
            msg = ("work process gone (jobrun.sh wrapper alive, no child left)" if gone else
                   f"alive, {len(ch)} child process(es), last log line {age // 60 if age is not None else '?'} min ago") + (f" · now: {n_.get('_last', '')[:100]}" if n_.get("_last") else "")
            res.append({"pid": p_, "alive": True, "work_gone": gone, "children": len(ch), "log_age_s": age, "state": j.get("state"), "label": n_.get("label", "job"),
                        "requeue_ok": bool(n_.get("requeue")), "msg": msg, "meter": j.get("meter"), "frozen": j.get("frozen", "")})
        return {"ok": True, "rows": res, "checked": len(res)}

    def job_finish(self, pid):
        """Mark a job finished from the page: only when its work is gone (job_recheck said so, checked again here). Writes
        the _finished.jsonl line and removes the notice. Never kills a process."""
        r = self.job_recheck(pid)["rows"]
        if not r or not r[0].get("alive"): return {"ok": True, "out": "already ended"}
        if not r[0].get("work_gone"): return {"error": "its work is still running (" + r[0]["msg"][:120] + "); not marked finished"}
        nd_ = self.c.get("recon_jobs", {}).get("notice_dir", ""); nf = os.path.join(nd_, f"{pid}.json")
        try: n_ = json.load(open(nf))
        except Exception as ex: return {"error": f"notice unreadable: {ex}"}
        with open(os.path.join(nd_, "_finished.jsonl"), "a") as ff:
            ff.write(json.dumps({"label": n_.get("label", "job"), "host": n_.get("host", "mac"), "origin": n_.get("origin", ""), "log": n_.get("log", ""),
                                 "started": n_.get("started"), "ended": time.time(), "rc": None, "how": "marked finished from the board (work process gone)"}) + "\n")
        os.remove(nf); self._jobs_truth = None; self._lanes = (0, None)
        return {"ok": True, "out": "marked finished; the jobrun.sh wrapper (no child) was left alone"}

    def reviews_served(self, list_only=False):
        """2026-11-23 (Dan: "can REVIEWS.html refresh the left side to ensure it saves - is this better a served page"):
        the Reviews page served by the board. The list is built on every load and every 20 s, so a saved sheet shows
        without a rebuild by hand. Page links use /f/<absolute path> (review_file)."""
        script = os.environ.get("REVIEW_HUB_SCRIPT") or os.path.expanduser("~/grokcode/scripts/review_hub.py")
        try:
            r_ = subprocess.run([sys.executable, script, "--served"] + (["--list"] if list_only else []), capture_output=True, text=True, timeout=90)
            return r_.stdout if r_.returncode == 0 and r_.stdout else "<p>The Reviews page did not build.</p><pre>" + html.escape(r_.stderr[-600:]) + "</pre>"
        except Exception as ex:
            return "<p>The Reviews page did not build: " + html.escape(str(ex)) + "</p>"

    def review_root(self):
        if not getattr(self, "_review_root", None):
            script = os.environ.get("REVIEW_HUB_SCRIPT") or os.path.expanduser("~/grokcode/scripts/review_hub.py")
            try: self._review_root = os.path.realpath(subprocess.run([sys.executable, script, "--root"], capture_output=True, text=True, timeout=30).stdout.strip() or "/nonexistent") + "/"
            except Exception: self._review_root = "/nonexistent/"
        return self._review_root

    def reviews_page(self):
        """2026-11-23 (Dan: "can job board wrap the ... review pages in a single page"): build the one page that lists every
        review page, fill-in sheet and red flag (REVIEW_HUB_SCRIPT, default ~/grokcode/scripts/review_hub.py) and open it in
        the browser. The pages are local files with local media, so the board opens the file; it does not serve it."""
        script = os.environ.get("REVIEW_HUB_SCRIPT") or os.path.expanduser("~/grokcode/scripts/review_hub.py")
        try:
            r_ = subprocess.run([sys.executable, script, "--open"], capture_output=True, text=True, timeout=90)
            msg = (r_.stdout.strip().splitlines() or [r_.stderr.strip()[-300:] or "no output"])[-1]; ok = r_.returncode == 0
        except Exception as ex:
            msg, ok = str(ex), False
        import html as _h
        return ('<!doctype html><meta charset="utf-8"><title>Reviews</title><body style="font:16px/1.5 -apple-system,sans-serif;max-width:60ch;margin:40px auto">'
                + ("<h2>The Reviews page is open in your browser.</h2><p>It is a new tab. The list is fresh: it counts the sheets that you saved.</p>" if ok
                   else "<h2>The Reviews page did not build.</h2>") + f'<p style="color:#555">{_h.escape(msg)}</p><p><a href="/">Back to the job board</a></p>')

    # ---------- job queue (2026-11-23, user request: "if job board shows stale or paused jobs, allow re-queue or prioritize or
    # deprioritize like tdarr"): an order every announced job keeps (by its command, so a re-queued job keeps its place),
    # and the buttons Resume / Pause / Re-queue / move. Re-queues waiting for a start go in this order; nothing here
    # resumes or restarts a job without a click. ----------
    def _order_path(self):
        nd_ = self.c.get("recon_jobs", {}).get("notice_dir", "")
        return os.path.join(nd_, "_order.json") if nd_ else ""
    def job_order(self):
        try: return json.load(open(self._order_path()))
        except Exception: return []
    @staticmethod
    def job_key(n_):
        return n_.get("match") or n_.get("cmd") or n_.get("label", "job")
    def job_act(self, pid, act, force=False):
        nd_ = self.c.get("recon_jobs", {}).get("notice_dir", "")
        n_ = next((x for x in self.notices() if int(x["pid"]) == pid), None)
        if n_ is None and act in ("up", "down", "top", "bottom"):
            try: n_ = json.load(open(os.path.join(nd_, "_requeue", f"{pid}.json")))["notice"]
            except Exception: n_ = None
        if n_ is None:
            return {"error": "that job is not on the board any more; reload"}
        key = self.job_key(n_)
        if act in ("up", "down", "top", "bottom"):
            order = [k for k in self.job_order() if k != key]
            keys = [self.job_key(x) for x in self.notices()]
            for k in keys:                                  # jobs never ordered yet go after the ordered ones
                if k not in order and k != key: order.append(k)
            cur = ([k for k in self.job_order()] + keys).index(key) if key in self.job_order() + keys else len(order)
            cur = min(cur, len(order))
            i = {"top": 0, "bottom": len(order), "up": max(0, cur - 1), "down": min(len(order), cur + 1)}[act]
            order.insert(i, key)
            tmp = self._order_path() + ".tmp"; json.dump(order, open(tmp, "w"), indent=0); os.replace(tmp, self._order_path())
            return {"ok": True, "rank": order.index(key) + 1}
        jp = os.path.join(os.path.dirname(n_.get("jobrun") or ""), "jobpause.sh")
        if not os.path.exists(jp):
            return {"error": "jobpause.sh not found next to jobrun.sh"}
        why = "from the job board " + time.strftime("%m/%d %H:%M")
        args = {"resume": ["resume", str(pid)],
                "pause": ["pause", str(pid), "--reason", "paused " + why],
                "requeue": ["requeue", str(pid), "--reason", "re-queued " + why] + (["--force"] if force else [])}.get(act)
        if not args:
            return {"error": "unknown action"}
        if act == "requeue" and not n_.get("requeue") and not force:
            return {"error": "this job was not started as safe to restart (jobrun.sh --requeue-ok); confirm the forced re-queue", "need_force": True}
        r = subprocess.run(["bash", jp] + args, capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PATH="/usr/sbin:/sbin:/usr/bin:/bin:/opt/homebrew/bin:" + os.environ.get("PATH", "")))
        self._jobs_truth = None
        return {"ok": r.returncode == 0, "out": (r.stdout + r.stderr).strip()[-300:]} if r.returncode == 0 else {"error": (r.stderr or r.stdout).strip()[-300:] or f"exit {r.returncode}"}
    def jobs_truth_loop(self):
        while True:
            try: self._jobs_truth = self.jobs_truth(apply=True)
            except Exception as ex: self._jobs_truth = {"error": str(ex)}
            time.sleep(120)

    def notices(self):
        """Live job notices: <[recon_jobs].notice_dir>/<pid>.json with a pid that is still running; a dead pid's notice is removed."""
        out = []; nd_ = self.c.get("recon_jobs", {}).get("notice_dir", "")
        # 2026-11-17: a job whose process (or a child) is stopped (network hold, manual pause) is paused, not running
        kids, pstat = {}, {}
        for r_ in (x.split() for x in sh(["ps", "-axo", "pid=,ppid=,stat="]).splitlines()):
            if len(r_) == 3:
                kids.setdefault(r_[1], []).append(r_[0]); pstat[r_[0]] = r_[2]
        def stopped(pid):
            todo, seen_ = [str(pid)], set()
            while todo:
                q_ = todo.pop()
                if q_ in seen_: continue
                seen_.add(q_)
                if pstat.get(q_, "").startswith("T"): return True
                todo += kids.get(q_, [])
            return False
        for nf in sorted(glob.glob(os.path.join(nd_, "*.json"))) if nd_ else []:
            try:
                n_ = json.load(open(nf)); os.kill(int(n_["pid"]), 0)
            except ProcessLookupError:
                # 2026-11-16 (Dan: "none in the last hour actually done? don't let finished jobs sit. 1 hour max"): keep one line
                # per finished job in <notice_dir>/_finished.jsonl; the board shows the last hour, the file is the archive.
                try:
                    with open(os.path.join(nd_, "_finished.jsonl"), "a") as ff:
                        ff.write(json.dumps({"label": n_.get("label", "job"), "host": n_.get("host", "mac"), "origin": n_.get("origin", ""),
                                             "log": n_.get("log", ""), "started": os.path.getmtime(nf), "ended": time.time()}) + "\n")
                except Exception: pass
                try: os.remove(nf)
                except OSError: pass
                continue
            except Exception:
                continue
            last = ""; tail_all = []
            try:
                if n_.get("log"):
                    with open(n_["log"], "rb") as lf:
                        lf.seek(max(0, os.path.getsize(n_["log"]) - 6000)); tail = lf.read().decode("utf-8", "replace").strip().splitlines()
                    tail_all = [x for x in tail if "MallocStackLogging" not in x]
                    last = tail_all[-1][:140] if tail_all else ""
            except Exception: pass
            n_["_last"] = self.redact(last) if self.redact else last
            # 2026-11-15 (Dan: "each job on board show rate and progress bar"): progress = the last "N/M" in the job's log;
            # rate = how fast N moved between the oldest and newest timestamped "N/M" lines in the log's tail.
            n_["_pct"] = n_["_left_s"] = None; n_["_prog"] = ""
            try:
                pts = []
                for ln in tail_all:
                    m_ = re.search(r"(20\d\d-\d\d-\d\d \d\d:\d\d:\d\d).*?\b(\d{1,7})/(\d{1,7})\b", ln)
                    if m_ and 0 < int(m_.group(3)) >= int(m_.group(2)):
                        pts.append((time.mktime(time.strptime(m_.group(1), "%Y-%m-%d %H:%M:%S")), int(m_.group(2)), int(m_.group(3))))
                # only this run's recent lines: same total as the newest line, and from the last 30 minutes
                pts = [p for p in pts if p[2] == pts[-1][2] and time.time() - p[0] <= 1800][-8:] if pts else []
                if pts:
                    t1, d1, tot = pts[-1]; n_["_pct"] = int(100 * d1 / tot); n_["_prog"] = f"{d1}/{tot}"
                    t0, d0, _ = pts[0]
                    if t1 > t0 and d1 != d0:
                        per_h = abs(d1 - d0) / (t1 - t0) * 3600
                        left = (tot - d1) if d1 >= d0 else d1          # lists walked from the end count down
                        n_["_left_s"] = int(left / per_h * 3600) if per_h else None
                        n_["_prog"] += f" · {per_h:.0f}/h" + (f" · about {n_['_left_s'] / 3600:.1f} h left" if n_["_left_s"] else "")
            except Exception: pass
            # a job whose newest line is not a count (waiting, paused, an error) says so next to its progress
            if n_["_prog"] and n_["_last"] and not re.search(r"\b\d{1,7}/\d{1,7}\b", n_["_last"]):
                n_["_prog"] += " · now: " + re.sub(r"^20\d\d-\d\d-\d\d ", "", n_["_last"])[:80]; n_["_left_s"] = None
            # 2026-11-27 (Dan: "no rate yet? ... better eta of jobs"): the job's own log format (eta_offload.Meter), with a
            # rolling 30-60 min rate or a seeded speed-test rate; it replaces the generic N/M parse above for the jobs it knows
            # (canary "40/40" is one batch, not the queue), and fills in when the generic parse found no rate
            if True:
                try:
                    mt = self.meter.measure({"log": n_.get("log", ""), "key": self.job_key(n_), "host": n_.get("host", "mac"), "label": n_.get("label", "")}, load_seeds(), {})
                except Exception: mt = None
                if mt and (mt.get("rate") is not None or mt.get("note")) and (mt.get("kind") != "generic" or n_["_left_s"] is None):
                    pr_ = (f"{mt['done']:g}/{mt['total']:g} · " if mt.get("total") and mt.get("done") is not None else "")
                    pr_ += (f"{mt['rate']:g} {mt.get('unit', '/h')}" if mt.get("rate") else "no rate") + (f" ({mt['src']})" if mt.get("src") else "")
                    if mt.get("eta_clock"): pr_ += f" · ETA {mt['eta_clock']} ({mt['eta_txt']})"
                    if mt.get("note"): pr_ += " · " + mt["note"][:110]
                    n_["_prog"] = pr_; n_["_pct"] = int(mt["pct"]) if mt.get("pct") is not None else n_["_pct"]; n_["_left_s"] = mt.get("eta_s")
            n_["_stopped"] = stopped(n_["pid"])
            # 2026-11-22 (CVE-0921): pause record (scripts/jobpause.sh) and log staleness, so "paused" carries why/since/when
            n_["_pause"] = None
            try: n_["_pause"] = json.load(open(os.path.join(nd_, "_paused", f"{n_['pid']}.json")))
            except Exception: pass
            try: n_["_log_age"] = int(time.time() - os.path.getmtime(n_["log"])) if n_.get("log") else None
            except OSError: n_["_log_age"] = None
            n_["_stale"] = bool(not n_["_stopped"] and n_["_log_age"] is not None and n_["_log_age"] > self.c.get("recon_jobs", {}).get("stale_log_s", 7200))
            out.append(n_)
        return out

    @staticmethod
    def _count(spec, hour_ago):
        """'glob:<pattern>' (files; rate from mtimes), 'lines:<file>' (non-empty lines minus header),
        'regex:<file>:<regex>' (matching lines; rate from a leading YYYY-mm-dd HH:MM:SS stamp). -> (count, per_hour or None)"""
        kind, _, arg = spec.partition(":")
        if kind == "glob":
            d, pat = os.path.split(arg)
            n = r = 0
            try:
                for e in os.scandir(d):
                    if fnmatch.fnmatch(e.name, pat):
                        n += 1
                        if e.stat().st_mtime >= hour_ago:
                            r += 1
            except OSError:
                return None, None
            return n, r
        path, rx = (arg.rsplit(":", 1) + [""])[:2] if kind == "regex" else (arg, "")
        if not os.path.exists(path):
            return None, None
        n, r, rated = 0, 0, False
        cut = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(hour_ago))
        with open(path, errors="ignore") as f:
            for i, ln in enumerate(f):
                if not ln.strip() or (kind == "lines" and i == 0) or (rx and not re.search(rx, ln)):
                    continue
                n += 1
                m = re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", ln)
                if m:
                    rated = True
                    r += m.group(0) >= cut
        return n, (r if rated else None)

    def pipelines(self):
        """[[pipeline]] name, total (count spec), stages [[label, host, count spec, 'of_total' | 'info']]. Cached 30 s."""
        t, v = getattr(self, "_pipes", (0, None))
        if v is not None and time.time() - t < 30:
            return v
        out, ha = [], time.time() - 3600
        for pl in self.c.get("pipeline", []):
            total = self._count(pl["total"], ha)[0] if pl.get("total") else None
            fk = self._failed_keys(pl.get("failed"))
            if pl.get("failed_done"):   # a later retry that produced output is not a failure
                fk = {k for k in fk if not os.path.exists(pl["failed_done"].replace("{key}", k))}
            failed = len(fk)
            stages = []
            for lab, host, spec, *kind in pl.get("stages", []):
                n, rate = self._count(spec, ha)
                of = (kind[0] if kind else "of_total") == "of_total" and total
                left = (total - n) if of and n is not None else None
                stages.append({"label": lab, "host": host, "count": n, "per_hour": rate, "of_total": bool(of),
                               "pct": round(100 * n / total, 1) if of and n is not None else None,
                               "eta_s": int(3600 * left / rate) if left and rate else None})
            main = [x for x in stages if x["of_total"]]
            complete = bool(total and main and all(x["count"] is not None and x["count"] + failed >= total for x in main))
            out.append({"name": pl["name"], "short": pl.get("short", pl["name"].split(":")[0]), "note": pl.get("note", ""),
                        "total": total, "failed": failed, "failed_note": pl.get("failed_note", "unreadable file(s), skipped"),
                        "complete": complete, "stages": stages})
        self._pipes = (time.time(), out)
        return out

    ARCH_EPOCH = 1767225600   # 2026-01-01 00:00 UTC: 15-day archive windows are counted from here so their links stay put

    def archive_days(self):
        return int(self.c.get("archive_days", 15))

    def _window(self, ts):
        w = self.archive_days() * 86400
        return self.ARCH_EPOCH + int((ts - self.ARCH_EPOCH) // w) * w

    def archive_items(self, qs=None):
        """Everything with no activity for archive_days: queues (last finished item or creation) and batch rows (log time)."""
        cut = time.time() - self.archive_days() * 86400
        busy = {r["queue"] for r in self.runners() if r.get("queue")}
        items = []
        for q in (qs if qs is not None else self.queues(self.results())):
            last = max(q.get("last_done_ts") or 0, q.get("created_ts") or 0)
            if last and last < cut and q["queue"] not in busy:
                items.append({"kind": "queue", "name": q["queue"], "last": last, "done": q["done"], "total": q["total"],
                              "created": q["created"], "last_done": q["last_done"], "purpose": q.get("purpose", ""),
                              "gain": q.get("gain", ""), "host": "linux"})
        for name, log, total, *rest in self.batch_jobs():
            st = rest[0] if rest else ""
            ts = max([os.path.getmtime(x) for x in (log, st) if x and os.path.exists(x)] or [0])
            if ts and ts < cut:
                tail = ""
                try:
                    with open(log, "rb") as f:
                        f.seek(max(0, os.path.getsize(log) - 2048)); tail = f.read().decode(errors="ignore").strip().splitlines()[-1]
                except (OSError, IndexError):
                    pass
                items.append({"kind": "batch", "name": name, "last": ts, "total": total, "last_line": tail[:200],
                              "host": self.batch_host(name, rest)})
        return items

    def archive_windows(self, items):
        w = {}
        for it in items:
            k = self._window(it["last"]); w[k] = w.get(k, 0) + 1
        span = self.archive_days() * 86400
        return [{"from": time.strftime("%Y-%m-%d", time.gmtime(k)), "to": time.strftime("%Y-%m-%d", time.gmtime(k + span - 86400)), "n": n}
                for k, n in sorted(w.items(), reverse=True)]

    def archive_page(self, frm):
        items = self.archive_items()
        wins = self.archive_windows(items)
        span = self.archive_days() * 86400
        sel = None
        if frm and re.fullmatch(r"\d{4}-\d\d-\d\d", frm):
            k = calendar.timegm(time.strptime(frm, "%Y-%m-%d"))
            sel = [it for it in items if self._window(it["last"]) == k]
        H = self.hosts()
        e = lambda x: html.escape(str(x or ""))
        hb = lambda k: f'<span class="pill small">{H.get(k, ["", k])[0]} {e(H.get(k, ["", k])[1].split(" · ")[0])}</span>'
        nav = " · ".join(f'<a href="/archive?from={w["from"]}">{w["from"]} to {w["to"]}</a> <span class="muted">({w["n"]})</span>' for w in wins) or "nothing archived yet"
        body = [f'<h1>Job Board archive</h1><div class="muted">Queues and jobs with no activity for {self.archive_days()} days, '
                f'in {self.archive_days()}-day windows (by last activity). Read-only. <a href="/">Back to the board</a></div>',
                f'<section><b>Windows</b><div style="margin-top:.4em">{nav}</div></section>']
        if sel is not None:
            sel.sort(key=lambda it: -it["last"])
            qs = [it for it in sel if it["kind"] == "queue"]; bs = [it for it in sel if it["kind"] == "batch"]
            body.append(f'<section><b>{e(frm)}</b> <span class="muted">· {len(qs)} queues · {len(bs)} jobs</span>')
            if qs:
                body.append("<table><tr><th>Queue</th><th>Done</th><th>Created</th><th>Last finished</th><th>Purpose</th></tr>" + "".join(
                    f'<tr><td><b>{e(q["name"])}</b></td><td>{q["done"]} / {q["total"]}</td><td class="muted">{e(q["created"])}</td>'
                    f'<td class="muted">{e(q["last_done"])}</td><td class="small">{e(q["purpose"])}</td></tr>' for q in qs) + "</table>")
            if bs:
                body.append("<table style='margin-top:1em'><tr><th>Job</th><th>Host</th><th>Last activity</th><th>Last log line</th></tr>" + "".join(
                    f'<tr><td>{e(b["name"])}</td><td>{hb(b["host"])}</td><td class="muted" style="white-space:nowrap">'
                    f'{time.strftime("%Y-%m-%d %H:%M", time.localtime(b["last"]))}</td><td class="small brk">{e(b["last_line"])}</td></tr>' for b in bs) + "</table>")
            body.append("</section>")
        page = PAGE_HEAD.replace("__TITLE__", "Job Board archive") + "".join(body) + "</body></html>"
        return self.redact(page) if self.redact else page

    def disks(self):
        """2026-11-09 (Dan): free space per disk from [disks] in the config, one df per host, cached 5 min."""
        t, v = getattr(self, "_disks", (0, []))
        if time.time() - t < 300:
            return v
        by = {}
        for host, label, path in self.c.get("disks", []):
            by.setdefault(host, []).append((label, path))
        out = []
        for host, rows in by.items():
            cmd = ["df", "-k", "-P"] + [p for _, p in rows]
            if host != "mac":
                h = self.c.get("remote_host") if host == "linux" else self.c.get("storage_host")
                if not h:
                    continue
                cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", h, " ".join(cmd) + " 2>/dev/null"]
            lines = (sh(cmd, timeout=15) or "").splitlines()[1:]
            for (label, path), ln in zip(rows, lines):
                f = ln.split()
                try:
                    size, used, avail = int(f[1]) * 1024, int(f[2]) * 1024, int(f[3]) * 1024
                except (IndexError, ValueError):
                    continue
                out.append({"host": host, "label": label, "path": path, "size": size, "avail": avail, "pct": round(100 * (size - avail) / max(1, size))})
        self._disks = (time.time(), out)
        return out

    def extra_hosts(self):
        """2026-11-27 (Dan: "can nuc and acer get the stats on job board"): small worker hosts beside the three-host grid.
        One ssh per host (BusyBox-safe: loadavg, nproc, meminfo, hottest thermal zone, df /), in a background thread,
        cached 60 s, so an offline host never slows the page. Config: extra_hosts = [["key", "ssh target", "label"], ...]."""
        hs = self.c.get("extra_hosts") or []   # set in config (ssh targets stay out of the public code)
        t, v = getattr(self, "_extra", (0, {}))
        if time.time() - t >= 60 and not getattr(self, "_extra_busy", False):
            self._extra_busy = True
            def work():
                out = {}
                q = ("cat /proc/loadavg; nproc; awk '/^MemTotal|^MemAvailable/{print $2}' /proc/meminfo; "
                     "echo T $(cat /sys/class/thermal/thermal_zone*/temp /sys/class/hwmon/hwmon*/temp1_input 2>/dev/null | sort -n | tail -1); "
                     "df -kP / | tail -1")
                def one(k, target, label):
                    r = (sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, q], timeout=12) or "").splitlines()
                    d = {"key": k, "label": label, "target": target, "reachable": len(r) >= 5, "at": time.strftime("%H:%M:%S")}
                    try:
                        d["load1"], d["cpus"] = float(r[0].split()[0]), int(r[1])
                        d["mem_total_mib"], d["mem_avail_mib"] = int(r[2]) // 1024, int(r[3]) // 1024
                        tv = r[4].split()[1:] if r[4].startswith("T") else []
                        d["temp_c"] = round(int(tv[0]) / 1000) if tv and tv[0].isdigit() else None
                        f = r[5].split(); d["disk_size"], d["disk_avail"] = int(f[1]) * 1024, int(f[3]) * 1024
                    except (IndexError, ValueError):
                        pass
                    out[k] = d
                th = [threading.Thread(target=one, args=tuple(h[:3]), daemon=True) for h in hs]
                [x.start() for x in th]; [x.join(20) for x in th]
                self._extra = (time.time(), out); self._extra_busy = False
            threading.Thread(target=work, daemon=True).start()
        return [v.get(h[0]) or {"key": h[0], "label": h[2], "target": h[1], "reachable": None} for h in hs]

    def storage(self):
        """Storage server link: the one 1 GbE link the GPU host and this computer share for file access. Cached like the GPU host."""
        t, v = getattr(self, "_storage", (0, {}))
        if time.time() - t < self.c["remote_cache_s"] or not self.c.get("storage_host"):
            return v
        out = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", self.c["storage_host"],
                  "cat /proc/loadavg; nproc; awk 'NR>2{gsub(\":\",\" \"); print $1, $2, $10}' /proc/net/dev; "
                  "awk '/^MemTotal|^MemAvailable/{print \"MEM\", $2}' /proc/meminfo; "
                  "nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | sed 's/^/GPU /'"], timeout=15).splitlines()
        v = {"reachable": bool(out)}
        # 2026-11-17: memory and the storage host's own GPU, for the nine-cell grid (same one ssh call)
        mem = [int(x.split()[1]) for x in out if x.startswith("MEM ") and x.split()[1].isdigit()]
        gpu = [x[4:].replace(",", " ").split() for x in out if x.startswith("GPU ")]
        out = [x for x in out if not x.startswith(("MEM ", "GPU "))]
        if len(mem) == 2:
            v["mem_total_mib"], v["mem_avail_mib"] = mem[0] // 1024, mem[1] // 1024
        if gpu and len(gpu[0]) == 3 and all(x.isdigit() for x in gpu[0]):
            v["gpu_util"], v["gpu_used_mib"], v["gpu_total_mib"] = (int(x) for x in gpu[0])
        try:
            v["load1"] = float(out[0].split()[0]); v["cpus"] = int(out[1])
            nics = [(int(b), int(c), a) for a, b, c in (x.split() for x in out[2:]) if re.match(r"(eth|bond|br)\d", a)]
            rx, tx, name = max(nics)
            v["nic"] = name; v["rx_mbs"], v["tx_mbs"] = [x and round(x / 1e6, 1) for x in self._rate("storage", rx, tx)]
        except (IndexError, ValueError):
            pass
        self._storage = (time.time(), v)
        return v

    def saturation(self, rem, loc, tw):
        """Plain-language warnings when a host is near a limit (1 GbE ~ 117 MB/s)."""
        w = []
        if rem.get("gpu_total_mib") and rem.get("gpu_used_mib", 0) > 0.9 * rem["gpu_total_mib"]:
            w.append(f"GPU memory {rem['gpu_used_mib']}/{rem['gpu_total_mib']} MiB (out-of-memory risk)")
        if rem.get("mem_total_mib") and rem.get("mem_avail_mib", 1e9) < 0.1 * rem["mem_total_mib"]:
            w.append("GPU host RAM under 10% free")
        if (rem.get("cpu_pct") or 0) > 90: w.append(f"GPU host CPU {rem['cpu_pct']}%")
        if (loc.get("cpu_pct") or 0) > 90: w.append(f"this Mac CPU {loc['cpu_pct']}%")
        for name, h in (("GPU host", rem), ("this Mac", loc), ("storage server link", tw)):
            for k in ("rx_mbs", "tx_mbs"):
                if (h.get(k) or 0) > 95: w.append(f"{name} network {h[k]} MB/s ({'in' if k == 'rx_mbs' else 'out'}) — near the 1 GbE limit")
        if tw.get("load1") and tw.get("cpus") and tw["load1"] > tw["cpus"]: w.append(f"storage server load {tw['load1']} over {tw['cpus']} threads")
        return w

    # 2026-10-15 (Dan): show who is using GPU/CPU on both hosts, recon jobs vs everything else, with hints (never kills).
    # 2026-10-16 (Dan): per-job usage, shared by the recon-job rows, the queue runners and the Mac jobs.
    def _snap(self):
        """Process tree (pid -> cpu %, RSS MB; parent -> children) and per-process network bytes (nettop, no sudo). Cached 15 s."""
        t, v = getattr(self, "_snapc", (0, None))
        if v and time.time() - t < 15: return v
        pinfo, kids = {}, {}
        for l in (sh(["ps", "-Ao", "pid=,ppid=,pcpu=,rss="], timeout=8) or "").splitlines():
            f = l.split()
            if len(f) == 4:
                try: pinfo[int(f[0])] = (float(f[2]), int(f[3]) // 1024); kids.setdefault(int(f[1]), []).append(int(f[0]))
                except ValueError: pass
        netb = {}
        for l in (sh(["nettop", "-P", "-L", "1", "-x", "-J", "bytes_in,bytes_out"], timeout=8) or "").splitlines()[1:]:
            p_ = l.split(",")
            if len(p_) >= 3 and "." in p_[0]:
                try: netb[int(p_[0].rsplit(".", 1)[1])] = (int(p_[1] or 0), int(p_[2] or 0))
                except ValueError: pass
        mfree = sh(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"]).strip()
        v = (pinfo, kids, netb, int(mfree) if mfree.isdigit() else None,
             round(min(100, sum(c for c, _ in pinfo.values()) / (os.cpu_count() or 1)), 1))
        self._snapc = (time.time(), v); return v

    def usage_pids(self, pids, key):
        """CPU / memory / network of these processes and all their children, plus this host's CPU and free memory."""
        pinfo, kids, netb, mfree, hcpu = self._snap()
        seen, st = set(), [int(p) for p in pids if str(p).isdigit()]
        while st:
            q = st.pop()
            if q in seen: continue
            seen.add(q); st.extend(kids.get(q, []))
        seen &= set(pinfo)
        if not seen: return {}
        rx = sum(netb.get(q, (0, 0))[0] for q in seen); tx = sum(netb.get(q, (0, 0))[1] for q in seen)
        rr, tr = self._rate("u_" + key, rx, tx)
        return {"cpu": round(sum(pinfo[q][0] for q in seen), 1), "mem_mb": sum(pinfo[q][1] for q in seen), "nprocs": len(seen),
                "rx_mbs": None if rr is None else round(rr / 1e6, 2), "tx_mbs": None if tr is None else round(tr / 1e6, 2),
                "host_cpu": hcpu, "host_mem_free": mfree}

    def limit_of(self, x):
        """The likely bottleneck for one job row, from its own and its host's readings."""
        NIC = float(self.c.get("nic_mbs", 110))   # 1 GbE ≈ 110 MB/s usable
        net = max(x.get("rx_mbs") or 0, x.get("tx_mbs") or 0); gpu = x.get("gpu") or 0; lim = []
        if gpu >= 85: lim.append("GPU")
        if (x.get("host_cpu") or 0) >= 85 or ((x.get("cpu") or 0) >= 95 and x.get("host") == "mac" and gpu < 50): lim.append("CPU")
        if x.get("host_mem_free") is not None and x["host_mem_free"] < 15: lim.append("memory")
        if net >= 0.7 * NIC: lim.append("network")
        if not lim and x.get("rx_mbs") is not None and (x.get("cpu") or 0) < 5 and net < 0.2 and gpu < 10:
            lim.append("waiting (disk, remote host or between items)")
        return ", ".join(lim)

    RECON = r"fine_comb|finecomb|whisper|quick_triage|embed_append|ollama|llama-server|pyannote"  # override: [recon_jobs] process_regex
    HEAVY = r"\bobs(-studio)?\b|\bsteam(webhelper|_osx)?\b|comfyui|maestro|wangp|directorsconsole|davinci|\bresolve\b|lm studio|lmstudio|blender|handbrake|\brsync\b"
    def compute(self):
        t, cached = getattr(self, "_compute", (0, None))
        if cached and time.time() - t < 20: return cached
        def cls(a):
            a2 = a.lower()
            if re.search(self.c.get("recon_jobs", {}).get("process_regex") or self.RECON, a2): return "recon"
            if re.search(self.HEAVY, a2): return "other-heavy"
            return "other"
        out = {"mac": {}, "linux": {}, "hints": []}
        io = sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], timeout=8)
        m = re.search(r'"Device Utilization %"=(\d+)', io or ""); out["mac"]["gpu_util"] = int(m.group(1)) if m else None
        try:
            ps_ = json.loads(sh(["curl", "-s", "-m", "3", "127.0.0.1:11434/api/ps"], timeout=5) or "{}").get("models", [])
            out["mac"]["ollama"] = [f"{x['name']} ({x.get('size_vram',0)/2**30:.1f} GB)" for x in ps_]
        except Exception: out["mac"]["ollama"] = []
        rows = []
        etim = {}
        pinfo, kids, pid_of = {}, {}, {}
        for l in (sh(["ps", "-Ao", "pid=,ppid=,pcpu=,rss=,etime=,args="], timeout=8) or "").splitlines():
            f = l.split(None, 5)
            if len(f) == 6:
                try:
                    pid_, ppid_ = int(f[0]), int(f[1]); f = f[2:]
                    rows.append((float(f[0]), int(f[1]) // 1024, f[3][:300]))
                    e = [int(x) for x in f[2].replace("-", ":").split(":")]; e = [0] * (4 - len(e)) + e
                    etim[f[3][:300]] = e[0] * 86400 + e[1] * 3600 + e[2] * 60 + e[3]
                    pinfo[pid_] = (float(f[0]), int(f[1]) // 1024); kids.setdefault(ppid_, []).append(pid_); pid_of.setdefault(f[3][:300], pid_)
                except ValueError: pass
        # 2026-10-16 (Dan): per-job usage to spot bottlenecks. A job = its process plus every child (ffmpeg, scp, ssh, whisper).
        # Network per process comes from nettop (no sudo, cumulative bytes), turned into a rate between samples.
        netb = {}
        for l in (sh(["nettop", "-P", "-L", "1", "-x", "-J", "bytes_in,bytes_out"], timeout=8) or "").splitlines()[1:]:
            p_ = l.split(",")
            if len(p_) >= 3 and "." in p_[0]:
                try: netb[int(p_[0].rsplit(".", 1)[1])] = (int(p_[1] or 0), int(p_[2] or 0))
                except ValueError: pass
        def tree(p0):
            out_, st = [], [p0]
            while st:
                q_ = st.pop(); out_.append(q_); st.extend(kids.get(q_, []))
            return out_
        def usage(a):
            p0 = pid_of.get(a)
            if p0 is None: return {}
            t_ = tree(p0); cpu_ = sum(pinfo.get(q_, (0, 0))[0] for q_ in t_); mem_ = sum(pinfo.get(q_, (0, 0))[1] for q_ in t_)
            rx_ = sum(netb.get(q_, (0, 0))[0] for q_ in t_); tx_ = sum(netb.get(q_, (0, 0))[1] for q_ in t_)
            rr, tr = self._rate(f"job{p0}", rx_, tx_)
            return {"cpu": round(cpu_, 1), "mem_mb": mem_, "nprocs": len(t_), "rx_mbs": None if rr is None else round(rr / 1e6, 2),
                    "tx_mbs": None if tr is None else round(tr / 1e6, 2)}
        mfree = sh(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"]).strip()
        out["mac"]["mem_free_pct"] = int(mfree) if mfree.isdigit() else None
        out["mac"]["cpu_pct"] = round(min(100, sum(c for c, _, _ in rows) / (os.cpu_count() or 1)), 1)
        rows.sort(reverse=True)
        out["mac"]["top"] = [{"cpu": c, "mem_mb": m_, "cmd": a, "kind": cls(a)} for c, m_, a in rows[:8]]
        out["mac"]["cpus"] = os.cpu_count()
        def nm(a):
            if "comfyui" in a.lower(): return "ComfyUI" + (" (Stability Matrix)" if "stabilitymatrix" in a.lower() else "")
            m_ = re.search(r"/([^/]+)\.app/", a); return (m_.group(1) if m_ else re.sub(r".*/", "", a.split(" -")[0]))[:40]
        heavy_mac = sorted({nm(a) for c, m_, a in rows if cls(a) == "other-heavy" and "systemextension" not in a.lower()
                            and (c >= 2 or re.search(r"\bobs\b|steam|resolve|davinci|comfy", a.lower()))})
        out["mac"]["heavy_apps"] = heavy_mac
        cmd = ("nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits; echo ===; "
               "nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits | while IFS=, read p m; do echo \"$m|$(ps -o args= -p $p | cut -c1-140)\"; done; echo ===; "
               "ps -eo pcpu=,rss=,args= --sort=-pcpu | head -8 | cut -c1-160; echo ===; "
               "ps -eo args= | grep -iE '\\bobs\\b|steam|comfyui|maestro|wangp|directorsconsole' | grep -v grep | awk '{print $1}' | sed 's#.*/##' | sort | uniq -c; echo ===; "
               "top -bn1 | awk '/^%Cpu/{print 100-$8}'; awk '/MemTotal|MemAvailable/{print $2}' /proc/meminfo; "
               "awk 'NR>2 && $1!~/^(lo|br-|docker|veth)/{print $2+0, $10+0}' /proc/net/dev | sort -n | tail -1")
        r = (sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", self.c["remote_host"], cmd], timeout=25) or "").split("===")
        if len(r) >= 5:
            try:
                v = r[4].split(); out["linux"]["cpu_pct"] = round(float(v[0]), 1)
                out["linux"]["mem_free_pct"] = int(100 * int(v[2]) / int(v[1]))
                rr, tr = self._rate("linuxnic", int(v[3]), int(v[4]))
                out["linux"]["rx_mbs"] = None if rr is None else round(rr / 1e6, 1); out["linux"]["tx_mbs"] = None if tr is None else round(tr / 1e6, 1)
            except (ValueError, IndexError, ZeroDivisionError): pass
        if len(r) >= 4:
            g = [x.strip() for x in r[0].strip().split(",")]
            out["linux"]["gpu_util"], out["linux"]["gpu_used"], out["linux"]["gpu_total"] = (int(g[0]), int(g[1]), int(g[2])) if len(g) == 3 else (None, None, None)
            apps = []
            for l in r[1].strip().splitlines():
                if "|" in l:
                    mm, a = l.split("|", 1); apps.append({"mem_mib": int(mm.strip() or 0), "cmd": a.strip(), "kind": cls(a)})
            out["linux"]["gpu_apps"] = apps
            tops = []
            for l in r[2].strip().splitlines():
                f = l.split(None, 2)
                if len(f) == 3:
                    try: tops.append({"cpu": float(f[0]), "mem_mb": int(f[1]) // 1024, "cmd": f[2], "kind": cls(f[2])})
                    except ValueError: pass
            out["linux"]["top"] = tops
            out["linux"]["heavy_apps"] = [l.strip() for l in r[3].strip().splitlines() if l.strip()]
            recon_on = any(a["kind"] == "recon" for a in apps)
            for a in apps:
                if a["kind"] != "recon" and a["mem_mib"] > 500:
                    out["hints"].append(f"🐧 {a['cmd'][:60]} holds {a['mem_mib']} MiB of GPU memory" + (" while recon jobs run: consider stopping it." if recon_on else "."))
            if any("steam" in h.lower() for h in out["linux"]["heavy_apps"]):
                out["hints"].append("🐧 Steam is running on MRGPU (background updates/webhelpers): quit it to free CPU, disk and network during recon.")
            if any(re.search(r"comfy|maestro|wangp|directors", h.lower()) for h in out["linux"]["heavy_apps"]):
                out["hints"].append("🐧 A video/image app (ComfyUI / Maestro / WanGP / Director's Console) is running on MRGPU: stop it before deep passes.")
        for h in heavy_mac:
            out["hints"].append(f"🍎 {h} is running on this Mac: pause it if recon jobs slow down (OBS capture, Resolve, Steam, rsync, LM Studio).")
        if (out["mac"].get("gpu_util") or 0) >= 90 and not out["mac"]["ollama"]:
            out["hints"].append("🍎 Mac GPU is busy but no Ollama model is loaded: something outside the recon jobs is using it (check Activity Monitor > GPU).")
        # 2026-10-15 (Dan): Close / Kill buttons for detected non-recon apps. Commands stay on the server, keyed by id;
        # the page only sends {id, mode}. Recon jobs are never offered. Patterns use [x]yz so pkill never matches its own shell.
        acts = {}
        R = self.c["remote_host"]; ssh = lambda c: ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", R, c]
        lh = " ".join(out["linux"].get("heavy_apps", [])).lower()
        if "steam" in lh:
            acts["linux-steam"] = {"label": "Steam on MRGPU", "host": "linux",
                "close": ssh("steam -shutdown >/dev/null 2>&1 & sleep 8; pkill -TERM -f '[d]ebian-installation'; sleep 2; echo left=$(pgrep -fc '[d]ebian-installation')"),
                "kill": ssh("pkill -KILL -f '[d]ebian-installation'; sleep 1; echo left=$(pgrep -fc '[d]ebian-installation')")}
        for key, pat, label in (("comfyui", "[C]omfyUI", "ComfyUI"), ("maestro", "[m]aestro", "Maestro"), ("wangp", "[W]an2GP|[w]angp", "WanGP"), ("directors", "[d]irectorsconsole", "Director's Console")):
            if key in lh:
                acts["linux-" + key] = {"label": label + " on MRGPU", "host": "linux",
                    "close": ssh(f"pkill -TERM -f {shlex.quote(pat)}; sleep 3; echo left=$(pgrep -fc {shlex.quote(pat)})"),
                    "kill": ssh(f"pkill -KILL -f {shlex.quote(pat)}; sleep 1; echo left=$(pgrep -fc {shlex.quote(pat)})")}
        for name in out["mac"].get("heavy_apps", []):
            if name.startswith("ComfyUI"):
                acts["mac-comfyui"] = {"label": name + " on this Mac", "host": "mac",
                    "close": ["pkill", "-TERM", "-f", "[C]omfyUI/main.py"], "kill": ["pkill", "-KILL", "-f", "[C]omfyUI/main.py"]}
            elif re.fullmatch(r"[\w .-]+", name):
                acts["mac-" + re.sub(r"\W+", "", name.lower())[:20]] = {"label": name + " on this Mac", "host": "mac",
                    "close": ["osascript", "-e", f'quit app "{name}"'], "kill": ["pkill", "-KILL", "-x", name]}
        if self.c.get("game_mode", {}).get("script"):  # 2026-11-02: 🚀 toggle state (GAME_ON / steam / runner)
            st = sh(ssh(f"{shlex.quote(self.c['game_mode']['script'])} status")) or ""
            out["game"] = {"on": "GAME_ON" in st, "steam": "steam=up" in st, "runner": "runner=up" in st,
                           "label": self.c["game_mode"].get("label", "Game mode")}
        self._actions = acts
        out["actions"] = [{"id": k, "label": v["label"], "host": v["host"]} for k, v in acts.items()]
        # 2026-10-15 (Dan): list recon jobs started outside the board so "Active jobs" is current.
        # 2026-10-15/16: recon jobs started outside the board, what each one gains, and where their queues live all come from
        # the [recon_jobs] table in the (git-ignored) board config, so no case names or paths live in the code.
        rj = self.c.get("recon_jobs", {})
        JOBS = [tuple(x) for x in rj.get("jobs", [])]
        GAIN = rj.get("gain", {})
        FDp = rj.get("evidence_root", "")
        QDIR = rj.get("queue_dir", "")
        DEEPDIR = rj.get("deep_dir", "")
        CATALOG = rj.get("catalog_csv", "")
        # 2026-10-15 (Dan): ETAs from past runs. Audio length per recording comes from the catalog; speed (wall s per audio s)
        # comes from the finished items in the same queue (deep passes) or from a small history file (other jobs).
        if not self._dur and CATALOG:
            try:
                for r_ in csv.DictReader(open(CATALOG)): self._dur[r_["hash12"]] = float(r_.get("duration_min") or 0) * 60
            except Exception: pass
        HP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eta_history.json")
        try: hist = json.load(open(HP))
        except Exception: hist = {}
        DEFAULT_RTF = {"fw_run.py": 1.6, "deep": 0.9, "tower": 0.7}
        def med(xs, d): xs = [x for x in xs if x and 0.02 < x < 20]; return statistics.median(xs) if xs else d
        def deep_progress(qname):
            try:
                hs = [re.search(r"[0-9a-f]{12}", l).group(0) for l in open(os.path.join(QDIR, f"AV_QUEUE_{qname}.tsv")) if re.search(r"[0-9a-f]{12}", l)]
                hs = list(dict.fromkeys(hs)); done = {}
                for h in hs:
                    g = glob.glob(os.path.join(DEEPDIR, f"FINECOMB_*{h}*.json"))
                    if g: done[h] = max(os.path.getmtime(x) for x in g)
                seq = sorted(done.items(), key=lambda kv: kv[1]); rt = []
                for (h0, t0), (h1, t1) in zip(seq, seq[1:]):
                    if self._dur.get(h1) and 0 < t1 - t0 < 6 * 3600: rt.append((t1 - t0) / self._dur[h1])
                rtf = med(rt[-10:] + hist.get("deep", []), DEFAULT_RTF["deep"])
                left_audio = sum(self._dur.get(h, 0) for h in hs if h not in done)
                since = time.time() - seq[-1][1] if seq else 0
                eta = max(60, int(left_audio * rtf - since)) if left_audio else (None if len(done) < len(hs) else 0)
                return len(done), len(hs), eta, rtf
            except Exception: return None, None, None, None
        ext = []
        for c_, m_, a in rows:
            for key, label in JOBS:
                if key in a and "grep" not in a and not a.startswith("bash -c"):
                    q = re.search(r"AV_QUEUE_(\w+)\.tsv|(\w+_1015\w*)", a)
                    x = {"host": "mac", "job": label, "cpu": c_, "res": "GPU" if "Apple GPU" in label else "CPU", "elapsed_s": etim.get(a),
                         "detail": (q.group(0) if q else "")[:40], "pct": None, "gain": GAIN.get(key, "")}
                    if re.match(r"(\S*/)?ssh\b", a) and self.c["remote_host"] in a.split()[:8]:
                        x["host"], x["res"] = "linux", "GPU"   # 2026-10-23: started from the Mac over ssh, but runs on the GPU host
                    qn = re.search(r"AV_QUEUE_(\w+)\.tsv", a); qname = qn.group(1) if qn else (rj.get("default_queue", "") if "_deep_run" in a else "")
                    if "deep_run" in key and qname:
                        d_, t_, eta_, rtf_ = deep_progress(qname.upper())
                        if t_:
                            argv0 = [a2.split()[0].rsplit("/", 1)[-1] + " " + a2 for _, _, a2 in rows]
                            if any(x2.startswith("ffmpeg ") and "orig48k" in x2 for x2 in argv0): stage = "1/5 extracting audio"
                            elif any(x2.startswith("scp ") and "mrgpu" in x2 for x2 in argv0): stage = "2/5 uploading to MRGPU"
                            elif any(x2.startswith("rsync ") and "mrgpu" in x2 for x2 in argv0): stage = "5/5 pulling results back"
                            elif any(x2.startswith("ssh ") and "fine_comb_deep" in x2 and "ffmpeg" not in x2.split("&&")[1][:12] for x2 in argv0 if "&&" in x2): stage = "4/5 transcribe + speakers (GPU)"
                            elif any(x2.startswith("ssh ") and "speechnorm" in x2 for x2 in argv0): stage = "3/5 leveling on MRGPU, then GPU"
                            else: stage = "between items"
                            x.update(pct=int(100 * d_ / t_), detail=f"{d_}/{t_} recordings · {stage}", res="GPU", left_s=eta_ if d_ < t_ else 0,
                                     eta_basis=f"from {qname} finished items: {rtf_:.2f} s per audio s")
                    if key == "quick_pass_":
                        sc = re.search(r"(\S+quick_pass_\w+\.sh)", a)
                        try:
                            src = open(sc.group(1)).read(); dline = re.search(r'\bD=(\S+)', src).group(1).replace("$FD", FDp).strip('"')
                            fl = re.search(r"for n in ([\d ]+); do", src)
                            if fl: files = [f"Record{n}.wav" for n in fl.group(1).split()]
                            else: files = [os.path.basename(f) for f in glob.glob(dline + "/*.m4a") + glob.glob(dline + "/*.wav")
                                           if not any(ex in f for ex in re.findall(r'\*"([^"*]+)"\*\) continue', src))]
                            st = (x["elapsed_s"] or 0); t_start = time.time() - st
                            lg = re.search(r"LOG=(\S+)", src).group(1).replace("$Q", re.search(r"\bQ=(\S+)", src).group(1)).replace("$FD", FDp)
                            dn = [l for l in open(lg) if " done " in l and any(f" done {f} " in l + " " for f in files)]
                            dn = [l for l in dn if os.path.getmtime(lg) >= t_start]
                            nd = len({l.split(" done ")[1].split(" tier=")[0] for l in dn}); nt = len(files)
                            per = st / nd if nd else None
                            x.update(pct=int(100 * nd / nt) if nt else None, detail=f"{nd}/{nt} files quick-passed", res="GPU (Apple)",
                                     left_s=int(per * (nt - nd)) if per else None, eta_basis="average time per file in this run" if per else "")
                        except Exception: pass
                    if key == "fw_run.py":
                        w = re.search(r"(\S+\.wav)", a)
                        try:
                            dur = os.path.getsize(w.group(1)) / 32000      # 16 kHz mono 16-bit
                            rtf = med(hist.get("fw_run.py", []), DEFAULT_RTF["fw_run.py"]); tot = dur * rtf; el = x["elapsed_s"] or 0
                            x.update(pct=min(99, int(100 * el / tot)), left_s=max(0, int(tot - el)), detail=f"{int(dur//60)} min audio",
                                     eta_basis=f"{len(hist.get('fw_run.py', []))} past runs, {rtf:.2f} s per audio s")
                            self._live = getattr(self, "_live", {}); self._live[a] = ("fw_run.py", dur, time.time() - el)
                        except Exception: pass
                    ext.append(x); break
        # 2026-11-15 (Dan: "is there not context when a job is started to send a job notice to the board to stop all this
        # reverse engineering?"): a job can announce itself. grokcode scripts/jobrun.sh writes <notice_dir>/<pid>.json
        # {label, host, pid, log, gain, match, started}. A live pid is one row, named by the job itself; its script is
        # never guessed at and never shown as unlabeled. A notice whose pid is gone is removed.
        NOTICED = ["jobboard.py"]          # the board itself is not a job
        for n_ in self.notices():
            if n_.get("match"): NOTICED.append(n_["match"])
            ext.append({"host": n_.get("host", "mac"), "job": n_.get("label", "job"), "cpu": None, "res": "", "elapsed_s": int(time.time() - float(n_.get("started", time.time()))),
                        "detail": " · ".join(x for x in (n_["_prog"], n_["_last"] if not n_["_prog"] else "", f"from: {n_['origin'][:90]}" if n_.get("origin") else "") if x),
                        "pct": n_["_pct"], "left_s": n_["_left_s"], "eta_basis": "rate from this job's own log" if n_["_left_s"] else "", "gain": n_.get("gain", "")})
        # 2026-11-07 (Dan): nothing running may stay invisible. Scripts using CPU that are not in [recon_jobs].jobs show as unlabeled.
        for c_, m_, a in rows:
            if c_ < 3 or "grep" in a or a.startswith(("bash -c", "/bin/zsh", "sh -c")) or any(k in a for k, _ in JOBS) or any(k in a for k in NOTICED): continue
            sm = re.search(r"([\w.-]+\.(?:py|sh))\b", a)
            if sm and re.search(r"python|bash|\bsh\b", a.split()[0]):
                ext.append({"host": "mac", "job": f"Unlabeled job: {sm.group(1)}", "cpu": c_, "res": "CPU", "elapsed_s": etim.get(a),
                            "detail": "", "pct": None, "gain": "Not in the job list. Add a label in [recon_jobs].jobs."})
        for a in out["linux"].get("gpu_apps", []):
            if "fine_comb_deep" in a["cmd"]:
                lab = re.search(r"--label (\S+)", a["cmd"]); ext.append({"host": "linux", "job": "Deep pass (diarized) on GPU", "cpu": None, "res": "GPU", "gpu": out["linux"].get("gpu_util"), "mem_mib": a["mem_mib"], "pct": None, "gain": GAIN.get("deep_gpu", ""), "detail": lab.group(1) if lab else ""})
            elif "fine_comb_resident" in a["cmd"]:
                ext.append({"host": "linux", "job": "Resident fine-comb worker (board queues)", "cpu": None, "res": "GPU", "gpu": out["linux"].get("gpu_util"), "mem_mib": a["mem_mib"], "pct": None, "gain": GAIN.get("resident", ""), "detail": f"{a['mem_mib']} MiB"})
            elif any(g in a["cmd"] and any(m in r_ for _, _, r_ in rows) for g, m in self.c.get("gpu_driven_by", [])):
                continue   # 2026-11-07 (Dan: less clutter): already listed as the Mac job that drives it; GPU use shows under Machines
            else:   # 2026-11-07: any other GPU program on the GPU host shows by its script name
                sm = re.search(r"([\w.-]+\.py)\b", a["cmd"]); nm = sm.group(1) if sm else a["cmd"].split()[0].rsplit("/", 1)[-1]
                ext.append({"host": "linux", "job": f"GPU job on MRGPU: {nm}", "cpu": None, "res": "GPU", "gpu": out["linux"].get("gpu_util"),
                            "mem_mib": a.get("mem_mib"), "pct": None, "gain": "", "detail": "", "elapsed_s": None})
        live_now = {a for _, _, a in rows}
        for a_, (k_, dur_, t0_) in list(getattr(self, "_live", {}).items()):
            if a_ not in live_now:
                hist.setdefault(k_, []).append(round((time.time() - t0_) / dur_, 3)); hist[k_] = hist[k_][-20:]; del self._live[a_]
                try: json.dump(hist, open(HP, "w"))
                except Exception: pass
        M_, L_ = out["mac"], out["linux"]
        llm_cl = self.mac_ollama_clients()   # 2026-10-23: which Mac job trees have a request open to which Ollama host
        for x in ext:
            if x["host"] == "mac":
                a_ = next((a for _, _, a in rows if x["job"] and any(k in a for k, lb in JOBS if lb == x["job"]) and "grep" not in a and not a.startswith("bash -c")), None)
                u = usage(a_) if a_ else {}
                x.update(u); x["gpu"] = M_.get("gpu_util") if "GPU" in x["res"] else None
                to = {llm_cl[p] for p in (tree(pid_of[a_]) if a_ in pid_of else []) if p in llm_cl}
                if to - {"mac"}:
                    x["llm_host"] = sorted(to - {"mac"})[0]; x["res"] = "GPU (remote LLM)"; x["gpu"] = L_.get("gpu_util")
                host_cpu, host_mem = M_.get("cpu_pct"), M_.get("mem_free_pct")
            else:
                x.update(rx_mbs=L_.get("rx_mbs"), tx_mbs=L_.get("tx_mbs"), net_scope="host"); x["cpu"] = x.get("cpu")
                if x.get("gpu") is None: x["gpu"] = L_.get("gpu_util")
                host_cpu, host_mem = L_.get("cpu_pct"), L_.get("mem_free_pct")
            x["host_cpu"], x["host_mem_free"] = host_cpu, host_mem
            x["limit"] = self.limit_of(x)
        seen_ = set(); out["recon_jobs"] = [x for x in ext if not ((x["host"], x["job"], x["detail"]) in seen_ or seen_.add((x["host"], x["job"], x["detail"])))]
        out["time"] = time.strftime("%H:%M:%S")
        self._compute = (time.time(), out); return out

    def game(self, mode):
        """2026-11-02 (Dan): 🚀 game-mode toggle. [game_mode] script = a script on the GPU host taking play|done|status
        (pause the GPU jobs + open the game launcher / close it + resume). Commands stay server-side; the page sends only the mode."""
        scr = self.c.get("game_mode", {}).get("script")
        if not scr or mode not in ("play", "done", "status"):
            return {"error": "game mode not configured or unknown mode"}
        res = self._run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", self.c["remote_host"], f"{shlex.quote(scr)} {mode}"])
        self._compute = (0, None); self._remote = (0, {})
        return {"done": f"game {mode}", "result": res}

    def proc_action(self, aid, mode):
        a = getattr(self, "_actions", {}).get(aid)
        if not a or mode not in ("close", "kill"):
            return {"error": "unknown app or mode (refresh the page)"}
        res = self._run(a[mode]); self._compute = (0, None)
        return {"done": f"{mode}: {a['label']}", "result": res}

    def remote(self):
        t, cached = self._remote
        if time.time() - t < self.c["remote_cache_s"]:
            return cached
        flag = shlex.quote(self.c["pause_flag"])
        inprog = self.c.get("remote_inprogress_glob", "")
        outd = self.c.get("remote_out_dir") or os.path.join(os.path.dirname(os.path.dirname(inprog)), "out")
        spool = self.c.get("remote_spool_dir") or "/nonexistent"
        cmd = ("nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu --format=csv,noheader,nounits; "
               f"test -e {flag} && echo PAUSED || echo RUNNING; "
               f"pgrep -fc {shlex.quote(self.c.get('remote_worker_match', 'fine_comb_visit.py'))} || true; "
               "nproc; cat /proc/loadavg; free -m | awk '/^Mem:/{print $2, $7}'; "
               "top -bn1 | awk -F',' '/Cpu\\(s\\)/{for(i=1;i<=NF;i++) if($i ~ /id/){gsub(/[^0-9.]/,\"\",$i); print 100-$i}}'; "
               "awk 'NR>2{gsub(\":\",\" \"); if($1 !~ /^(lo|docker|veth|br-)/) {r+=$2; t+=$10}} END{print \"NET\", r, t}' /proc/net/dev; "
               f"echo ---; for f in {inprog}; do [ -e \"$f\" ] && stat -c '%Y %n' \"$f\" && ffprobe -v error -show_entries format=duration -of csv=p=0 \"$f\"; done 2>/dev/null; "
               f"echo +++; ps -eo args | grep {shlex.quote('[p]ython.*' + self.c.get('remote_worker_match', 'fine_comb_visit.py'))} | grep -oE -- '--label [A-Za-z0-9_]+' | cut -d' ' -f2 | sort -u; "
               # stage of each staged item (1 leveling, 2 loading models, 3 transcribing, 4 separating speakers, 5 naming speakers),
               # judged by the worker log and cache files written after the item was staged; then recent worker run times for the estimate
               f"echo @@@; for f in {inprog}; do case \"$f\" in *.orig48k.wav) ;; *) continue;; esac; [ -e \"$f\" ] || continue; "
               f"l=$(basename \"$f\" .orig48k.wav); o={shlex.quote(outd)}; s=1; [ \"$o/$l.log\" -nt \"$f\" ] && s=2; "
               f"[ $s = 2 ] && grep -qs 'voice activity' \"$o/$l.log\" && s=3; [ \"$o/FINECOMB_$l.asr_cache.json\" -nt \"$f\" ] && s=4; "
               f"[ \"$o/FINECOMB_$l.diar_cache.json\" -nt \"$f\" ] && s=5; echo \"$l $s\"; done; "
               f"echo %%%; ls -t {shlex.quote(outd)}/*.log 2>/dev/null | head -60 | xargs -r stat -c '%W %Y %n'; "
               # resident workers (optional): jobs waiting in the spool, jobs a worker has claimed, live workers
               f"echo ^^^; ls {shlex.quote(spool)}/queue 2>/dev/null | sed -n 's/\\.job$//p' | sed 's/^/Q /'; "
               f"ls {shlex.quote(spool)}/work 2>/dev/null | sed -n 's/\\.job\\..*$//p' | sed 's/^/W /'; "
               f"now=$(date +%s); for h in {shlex.quote(spool)}/workers/*; do [ -f \"$h\" ] && set -- $(cat \"$h\") && [ $((now - $2)) -lt 60 ] && echo \"A $(basename $h)\"; done")
        out = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", self.c["remote_host"], cmd], timeout=25).splitlines()
        r = {"reachable": bool(out)}
        try:
            used, total, util, temp = [x.strip() for x in out[0].split(",")]
            r.update(gpu_used_mib=int(used), gpu_total_mib=int(total), gpu_util=int(util), gpu_temp=int(temp))
            r["paused"] = out[1].strip() == "PAUSED"
            r["workers"] = int(out[2]) if out[2].strip().isdigit() else 0
            r["cpus"] = int(out[3]); r["load1"] = float(out[4].split()[0])
            mt, ma = out[5].split(); r["mem_total_mib"], r["mem_avail_mib"] = int(mt), int(ma)
            r["cpu_pct"] = round(float(out[6]), 1) if out[6].strip() else None
            nl = next((x for x in out if x.startswith("NET ")), None)
            if nl:
                _, a, b = nl.split(); rxr, txr = self._rate("gpu_host", int(a), int(b))
                r["rx_mbs"], r["tx_mbs"] = rxr and round(rxr / 1e6, 1), txr and round(txr / 1e6, 1)
            sep = out.index("---")
            sep2 = out.index("+++") if "+++" in out else len(out)
            sep3 = out.index("@@@") if "@@@" in out else len(out)
            sep4 = out.index("%%%") if "%%%" in out else len(out)
            sep5 = out.index("^^^") if "^^^" in out else len(out)
            sp = [x.split(" ", 1) for x in out[sep5 + 1:] if " " in x]
            r["spool_queued"] = [b for a, b in sp if a == "Q"]
            r["spool_working"] = [b for a, b in sp if a == "W"]
            r["resident_workers"] = [b for a, b in sp if a == "A"]
            r["running_labels"] = [x.strip() for x in out[sep2 + 1:sep3] if x.strip()]
            r["stages"] = {a: int(b) for a, b in (x.split() for x in out[sep3 + 1:sep4] if len(x.split()) == 2)}
            r["recent_runs"] = [(int(a), int(b), os.path.basename(c)[:-4]) for a, b, c in (x.split(" ", 2) for x in out[sep4 + 1:sep5] if x.count(" ") >= 2) if int(a) > 0]
            r["running_labels"] = sorted(set(r["running_labels"]) | set(r["spool_working"]))   # resident workers have no --label
            r["workers"] = len(r["running_labels"])   # distinct items being processed, not raw process count
            cur, rest = [], out[sep + 1:sep2]
            for i in range(0, len(rest) - 1, 2):
                ts, path = rest[i].split(" ", 1)
                lab = re.sub(r"\.orig48k\.wav$|\.lev\.wav$", "", os.path.basename(path))
                if not any(c["label"] == lab for c in cur):
                    cur.append({"label": lab, "started": int(ts), "audio_s": float(rest[i + 1]) if rest[i + 1].strip() else None})
            r["current"] = cur
        except (IndexError, ValueError):
            pass
        self._remote = (time.time(), r)
        return r

    def speed(self, res, lm):
        """Median processing seconds per audio second over recent finished items (start = log line time, end = result file)."""
        t, v = self._speed
        if time.time() - t < 300:
            return v
        starts = {}
        for p in self.c.get("log_files", []):
            try:
                for ln in open(p, errors="ignore"):
                    m = START_LINE.match(ln)
                    if m:
                        starts[m.group(2)] = m.group(1)
            except OSError:
                pass
        ratios = []
        for lab, fin in sorted(res.items(), key=lambda x: -x[1])[:40]:
            if lab not in starts or lab not in lm:
                continue
            end = time.localtime(fin)
            h, mi, s = map(int, starts[lab].split(":"))
            st_ = time.mktime((end.tm_year, end.tm_mon, end.tm_mday, h, mi, s, 0, 0, -1))
            if st_ > fin:
                st_ -= 86400
            src = lm[lab][1]
            if src not in self._dur:
                self._dur[src] = ffprobe_s(src) if os.path.exists(src) else None
            d = self._dur[src]
            if d and 60 < d and 0 < fin - st_ < 6 * 3600:
                ratios.append((fin - st_) / d)
        v = statistics.median(ratios) if len(ratios) >= 3 else None
        self._speed = (time.time(), v)
        return v

    def est_model(self, rem, lm):
        """Fit run seconds = a + b * audio seconds on recent finished items (worker log birth -> last write). Cached 2 min."""
        t, v = getattr(self, "_est", (0, None))
        if time.time() - t < 120 or not rem.get("recent_runs"):
            return v
        pts = []
        for born, last, lab in rem["recent_runs"]:
            if lab in rem.get("running_labels", []):
                continue
            if re.match(r"c15_", lab):
                a = 900.0
            else:
                src = lm.get(lab, (None, None))[1]
                if not src or not os.path.exists(src):
                    continue
                if src not in self._dur:
                    self._dur[src] = ffprobe_s(src)
                a = self._dur[src]
            d = last - born
            if a and 0 < d < 4 * 3600:
                pts.append((a, d))
        runs = [last - born for born, last, lab in rem["recent_runs"] if lab not in rem.get("running_labels", []) and 0 < last - born < 4 * 3600]
        v = (statistics.median(runs), 0.0, len(runs)) if runs else None   # fallback: average run time per item, no audio length needed
        if len(pts) >= 5:
            n = len(pts); mx = sum(p[0] for p in pts) / n; my = sum(p[1] for p in pts) / n
            sxx = sum((p[0] - mx) ** 2 for p in pts)
            b = max(0.0, sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx) if sxx else 0.0
            v = (max(10.0, my - b * mx), b, n)
        self._est = (time.time(), v)
        return v

    def logs(self, n=10):
        res = {}
        for p in self.c.get("log_files", []):
            try:
                lines = open(p, errors="ignore").read().splitlines()
            except OSError:
                continue
            res[os.path.basename(p)] = [ln for ln in lines if SAFE_LOG.match(ln)][-n:]
        return res

    def queue_of(self, lab, lm, by_hash):
        """Queue name for a label; 15-min pieces (c15_<hash>_<min>) take their parent recording's queue."""
        if lab in lm:
            return lm[lab][0]
        m = re.fullmatch(r"c15_([0-9a-f]{12})_(\d{4})", lab)
        if m:
            return f"{by_hash.get(m.group(1), '?')} · piece {int(m.group(2))}–{int(m.group(2)) + 15} min"
        return "?"

    def status(self):
        res = self.results()
        lm = self.label_map()
        by_hash = {}
        for lab_, (qn_, _src) in lm.items():
            mm = re.search(r"([0-9a-f]{12})$", lab_)
            if mm:
                by_hash.setdefault(mm.group(1), qn_)
        runners = self.runners()
        chain_up = any(re.search(self.c.get("chain_match", r"^$"), r["script"]) for r in runners)
        chained = set(self.c.get("chained_queues", [])) if chain_up else set()
        qs = self.queues(res)
        if self.c.get("hide_empty_queues", True):   # 2026-10-29 (Dan): 0/0 queues are clutter; hide unless something runs on them
            run_q = {r.get("queue") for r in self.runners()} if hasattr(self, "runners") and callable(getattr(self, "runners")) else set()
            self.hidden_empty = [q["queue"] for q in qs if not q.get("total") and q["queue"] not in run_q]
            qs = [q for q in qs if q.get("total") or q["queue"] in run_q]
        busy = {r["queue"] for r in runners if r["queue"]}
        arch = self.archive_items(qs)
        aq = {a["name"] for a in arch if a["kind"] == "queue"}
        qs = [q for q in qs if q["queue"] not in aq]
        self._arch_windows = self.archive_windows(arch)
        for q in qs:
            q["in_chain"] = q["queue"] in chained
            q["todo"] = q["total"] - q["done"] - q["too_long"] - q.get("problem", 0) > 0
        # queues with work left first (running, then waiting in the chain, then idle); finished queues after, latest finished on top
        qs.sort(key=lambda q: (0, 0 if q["queue"] in busy else 1 if q["in_chain"] else 2, q["queue"]) if q["todo"]
                else (1, -q["last_done_ts"], q["queue"]))
        rem = self.remote()
        sp = self.speed(res, lm)
        now = time.time()
        cur, clear = [], []
        running = set(rem.get("running_labels", []))
        for c in rem.get("current", []):
            c["stale"] = now - c["started"] > self.c.get("stale_after_s", 8 * 3600)
            if c["label"] not in running and (c["label"] in res or c["stale"]):
                clear.append(c["label"])   # finished or abandoned; nothing is using these staging copies
                if c["label"] in res:
                    continue
            cur.append(c)
        self.cleared_note = getattr(self, "cleared_note", "")
        if clear and self.c.get("auto_clear_stale") and rem.get("running_labels") is not None:
            self.cleared_note = self.clear_staging(clear)
            cur = [c for c in cur if c["label"] not in clear]
        rem = dict(rem, current=cur)
        model = self.est_model(rem, lm)
        STG = {0: ("waiting for worker", 0, 2), 1: ("leveling audio", 0, 8), 2: ("loading models", 3, 20), 3: ("transcribing", 10, 65),
               4: ("separating speakers", 55, 92), 5: ("naming speakers", 88, 99)}
        for c in cur:
            c["queue"] = self.queue_of(c["label"], lm, by_hash)
            c["elapsed_s"] = int(now - c["started"])
            st_ = 0 if c["label"] in rem.get("spool_queued", []) else rem.get("stages", {}).get(c["label"], 1)
            c["stage"], c["stage_name"], c["lo"], c["hi"] = st_, *STG.get(st_, STG[1])
            est = None
            if model:   # fitted (fixed + per audio second), or the recent average when the fit is not ready
                est = model[0] + model[1] * (c.get("audio_s") or 0) + 5 + 0.01 * (c.get("audio_s") or 0)   # + leveling before the worker starts
            elif sp and c.get("audio_s"):
                est = c["audio_s"] * sp
            if est:
                c["est_total_s"] = int(est)
                c["pct"] = int(min(c["hi"], max(c["lo"], 100 * c["elapsed_s"] / est)))
        mac_jobs = self.local_jobs(lm, by_hash)
        for r in runners:
            r.update(self.usage_pids([r["pid"]], f"run{r['pid']}"), host="mac", gpu=rem.get("gpu_util"), gpu_rx_mbs=rem.get("rx_mbs"))
            r["limit"] = self.limit_of(dict(r, gpu=r["gpu"] if any(c.get("queue") == r["queue"] and c.get("stage", 0) >= 2 for c in cur) else None))
        recent = [{"label": lb, "queue": self.queue_of(lb, lm, by_hash), "finished": time.strftime("%m-%d %H:%M", time.localtime(t))}
                  for lb, t in sorted(res.items(), key=lambda x: -x[1])[: self.c.get("recent_n", 15)]]
        cov = self.coverage(res, lm)
        if cov:
            try:
                self.auto_ingest()
            except Exception as e:   # never let an ingest problem take the board down
                print("auto_ingest:", e, file=sys.stderr)
        return {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "dry_run": self.c["dry_run"], "gpu_now": self.gpu_now(), "progress_jobs": self.progress_jobs(), "remote": rem, "cleared": self.cleared_note,
                "local": (loc := self.local_host()), "storage": (tw := self.storage()), "extra_hosts": self.extra_hosts(), "disks": self.disks(), "saturation": self.saturation(rem, loc, tw), "speed": round(sp, 3) if sp else None,
                "est_model": {"fixed_s": round(model[0]), "per_audio_min_s": round(model[1] * 60, 1), "n": model[2]} if model else None, "queues": qs, "hidden_empty_queues": getattr(self, "hidden_empty", []), "runners": runners,
                "recent": recent, "mac_jobs": self._hold_mark(mac_jobs), "net_hold": self.net_hold_status(), "lanes": self.lanes(), "lanes_idle": getattr(self, "_lanes_idle", []), "pipelines": self.pipelines(),
                "archive": {"days": self.archive_days(), "windows": self._arch_windows}, "logs": self.logs(), "priority": self.priority,
                "reports": [r.get("name", "") for r in self.c.get("reports", [])], "report_fresh": [self.freshness(k) for k in range(len(self.c.get("reports", [])))], "coverage": cov, "flag_label": self.c.get("flag_label", "flagged"),
                "staged": self.staged(cov), "phones": self.phones(), "last_done": self.last_done(), "fave": self.fave(),
                "keepalive": {"name": self.c.get("keepalive", {}).get("name", "4-M.A.N."), "every_s": self.c.get("keepalive", {}).get("every_s", 0), "recent": [x for x in getattr(self, "_ka", []) if time.time() - x["ts"] < 1800], "assigned": self.assigned()},
                "finished": [{"label": d_.get("label", "job"), "host": d_.get("host", "mac"), "ended": d_["ended"], "mins": max(1, int((d_["ended"] - d_.get("started", d_["ended"])) / 60)),
                              "rc": d_.get("rc", 0), "last": d_.get("last", "")} for d_ in self.done_hour(86400)][:30],
                "shuffle": [{"name": x["name"], "host": x.get("host", "mac")} for x in self.c.get("shuffle_steps", [])]}

    def fave(self):
        """2026-11-17 (Dan: "soft stats at way bottom with any stand out auctions ending soon based on need"): counts and the
        compute picks that end within a day, from the favorites receiver named in [fave] url. Read-only, cached 5 min,
        3 s limit; None when not configured or no answer."""
        url = self.c.get("fave", {}).get("url")
        if not url:
            return None
        t, v = getattr(self, "_fave", (0, None))
        if time.time() - t < 300:
            return v
        v = None
        try:
            def get(path):
                with urllib.request.urlopen(url + path, timeout=3) as r_:
                    return json.loads(r_.read())
            cn = get("/api/overview").get("counts", {})
            keys = ("item_id", "url", "title", "current_price", "landed", "end_utc", "offload_score", "offload_profile", "gpu_score", "mem_score", "cpu_score", "storage_score")
            soon = [{k: x.get(k) for k in keys} for x in get("/api/items?status=active&limit=400&sort=end&pick=compute").get("items", [])
                    if 0 < (x.get("seconds_left") or 0) <= 86400]
            v = {"counts": {k: cn.get(k) for k in ("active", "ending_24h", "ending_1h", "on_site_now")}, "soon": soon[:60], "at": time.strftime("%H:%M")}
        except Exception:
            v = None
        self._fave = (time.time(), v)
        return v

    def status_cached(self):
        """2026-11-17: one status build serves every open tab for 8 s (a build takes several seconds); a button press clears it."""
        t, v = getattr(self, "_st", (0, None))
        if v is None or time.time() - t > 8:
            v = self.status(); self._st = (time.time(), v)
        return v

    def last_done(self):
        """2026-11-15 (Dan: one look, "what just finished"): newest time-stamped line from the pipeline 'regex:' stage logs
        and [onelook] done_logs = [[label, host, file, regex], ...]. Reads only the last 4 kB of each file."""
        src = [[lab, host, sp[6:].rsplit(":", 1)[0], (sp[6:].rsplit(":", 1) + [""])[1]]
               for pl in self.c.get("pipeline", []) for lab, host, sp, *_ in pl.get("stages", []) if sp.startswith("regex:")]
        src += self.c.get("onelook", {}).get("done_logs", [])
        best = None
        for lab, host, path, rx in src:
            try:
                with open(path, "rb") as f:
                    f.seek(0, 2); f.seek(max(0, f.tell() - 4000))
                    tail = f.read().decode(errors="ignore").splitlines()
            except OSError:
                continue
            for ln in reversed(tail):
                m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)", ln)
                if m and (not rx or re.search(rx, ln)):
                    if not best or m.group(1) > best["at"]:
                        line = m.group(2)[:80]
                        best = {"at": m.group(1), "what": lab.split(" (")[0], "host": host, "line": self.redact(line) if self.redact else line}
                    break
        return best

    NET_MODES = {"1h": ["hold", "1h"], "3h": ["hold", "3h"], "3am": ["hold", "3am"], "resume": ["resume"]}

    def net_hold_status(self):
        """2026-11-15 (Dan: "option button to stop network transfers ... pause those for an hour or 3 hours"): one status
        line from [net_hold] script (status). Cached 15 s, 6 s limit."""
        scr = self.c.get("net_hold", {}).get("script")
        if not scr:
            return None
        t, v = getattr(self, "_nh", (0, None))
        if v is None or time.time() - t > 15:
            line = ((sh(["bash", scr, "status"], timeout=6) or "").strip().splitlines() or [""])[-1]
            v = {"line": line or "no answer from the hold script", "hold": line.startswith("HOLD"), "running": "running" in line}
            self._nh = (time.time(), v)
        return v

    def net_hold(self, mode):
        scr = self.c.get("net_hold", {}).get("script")
        if not scr or mode not in self.NET_MODES:
            return {"error": "net_hold not configured or unknown mode"}
        res = self._run(["bash", scr] + self.NET_MODES[mode])
        self._nh = (0, None)
        return {"done": "network transfers: " + " ".join(self.NET_MODES[mode]), "result": res}

    def _hold_mark(self, jobs):
        nh = self.net_hold_status()
        if nh and nh["hold"]:
            for j in jobs:
                if any(m in j.get("label", "") for m in self.c.get("net_hold", {}).get("match", [])):
                    j["stage"] = "paused (" + nh["line"].split(" · ")[0].replace("HOLD", "hold") + ")"; j["left_s"] = None
        return jobs

    def assigned(self):
        """4-M.A.N. Assign (2026-11-18): what the idle dispatcher handed to an idle machine in the last 30 minutes, read from
        its log ([keepalive] assign_log). Lines: '<date> <time> <host> <lane> pid <pid>: <label>'."""
        p = self.c.get("keepalive", {}).get("assign_log", "")
        out = []
        try:
            for l in open(p).read().splitlines()[-40:]:
                parts = l.split(" ", 4)
                if len(parts) < 5: continue
                t = time.mktime(time.strptime(parts[0] + " " + parts[1], "%Y-%m-%d %H:%M:%S"))
                if time.time() - t < 1800:
                    out.append({"at": parts[1][:5], "host": parts[2], "lane": parts[3], "name": parts[4].split(": ", 1)[-1]})
        except Exception:
            pass
        return out

    def keepalive_loop(self):
        """4-M.A.N. (Monitor · Assign · Nudge), the board's foreman (named by Dan 2026-11-18).
        2026-11-17 (Dan: "keep alive for transcript feeder and embed watcher ... alert if stalled"): every [keepalive]
        every_s seconds, run the [[shuffle_steps]] marked keepalive = true (their keepalive_check, else check, decides).
        Starts only. What it started in the last 30 minutes is in status.keepalive and shows as a flag on the grid."""
        every = self.c.get("keepalive", {}).get("every_s", 0)
        while every and not self.c.get("dry_run"):
            time.sleep(every)
            try:
                r = self.shuffle(keepalive=True)
                for x in r.get("shuffle", []):
                    if x["did"] == "started":
                        self._ka = getattr(self, "_ka", []) + [{"host": x["host"], "name": x["step"], "ts": time.time(), "at": time.strftime("%H:%M")}]
                        print(time.strftime("%F %T"), "4-M.A.N. started:", x["step"], flush=True)
            except Exception as e:
                print("keepalive:", e, file=sys.stderr)

    def shuffle(self, keepalive=False):
        """2026-11-15 (Dan: "button to shuffle the staging to ensure more machines can parallel process jobs"): run the
        allowlisted [[shuffle_steps]] from the config. Each step: name, host, check (shell; exit 0 = this lane is idle and has
        work), cmd (start command, detached). A step whose check fails is left alone. Starts only; never stops or deletes."""
        steps = self.c.get("shuffle_steps", [])
        if keepalive:
            steps = [dict(x, check=x.get("keepalive_check", x["check"])) for x in steps if x.get("keepalive")]
        elif not steps:
            return {"error": "no shuffle_steps in the config"}
        out = []
        for st in steps:
            try:
                need = subprocess.run(["/bin/sh", "-c", st["check"]], stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode == 0
            except (subprocess.TimeoutExpired, OSError):
                out.append({"step": st["name"], "host": st.get("host", "mac"), "did": "no change: the check did not answer in 10 s"}); continue
            if not need:
                out.append({"step": st["name"], "host": st.get("host", "mac"), "did": "no change: " + st.get("skip", "it runs already, or it has no work")})
            elif self.c["dry_run"]:
                out.append({"step": st["name"], "host": st.get("host", "mac"), "did": "dry run, would start", "would_run": st["cmd"]})
            else:
                subprocess.Popen(["/bin/sh", "-c", st["cmd"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                out.append({"step": st["name"], "host": st.get("host", "mac"), "did": "started"})
        self._lanes = (0, None)
        return {"shuffle": out}

    # ---------- controls ----------
    def _run(self, argv, detach=False):
        if self.c["dry_run"]:
            return {"dry_run": True, "would_run": " ".join(shlex.quote(a) for a in argv)}
        if detach:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return {"started": True}
        return {"output": sh(argv)}

    def flags(self):
        return " ".join(shlex.quote(f) for f in [self.c["pause_flag"]] + self.c.get("extra_pause_flags", []))

    def pause(self):
        self._remote = (0, {})
        return self._run(["ssh", "-o", "BatchMode=yes", self.c["remote_host"], f"touch {self.flags()}"])

    def resume(self):
        self._remote = (0, {})
        return self._run(["ssh", "-o", "BatchMode=yes", self.c["remote_host"], f"rm -f {self.flags()}"])

    def start(self, queue):
        qs = self.queue_files()
        if queue not in qs:
            return {"error": "unknown queue"}
        q = next(x for x in self.status()["queues"] if x["queue"] == queue)
        if q["total"] - q["done"] - q["too_long"] - q.get("problem", 0) <= 0:
            return {"error": f"nothing left that can run: {q['too_long']} over the length limit (excerpt route), {q.get('problem', 0)} problem file(s) (unreadable / encrypted; see problem_lists)"}
        mine = [r for r in self.runners() if r["queue"] == queue]
        if any(r["from_end"] for r in mine):
            return {"error": "this queue already has a runner working from the end"}
        # A queue that is running, or waiting in a chain, gets a second runner that works through the list from the end.
        # Runners skip items whose result exists, so the two meet in the middle and at most one item is done twice.
        src = qs[queue]
        from_end = bool(mine) or q["in_chain"]
        if from_end:
            os.makedirs(self.rev_dir(), exist_ok=True)
            src = os.path.join(self.rev_dir(), os.path.basename(qs[queue]))
            lines = [ln for ln in open(qs[queue], errors="ignore") if ln.strip()]
            if not self.c["dry_run"]:
                with open(src, "w") as f:
                    f.writelines(ln if ln.endswith("\n") else ln + "\n" for ln in reversed(lines))
        tag = "_from_end" if from_end else ""
        log = os.path.join(self.c["log_dir"], f"jobboard_{queue}{tag}_{time.strftime('%Y%m%d_%H%M%S')}.log")
        cmd = f"Q={shlex.quote(src)} {shlex.quote(self.c['runner_script'])} >> {shlex.quote(log)} 2>&1"
        return dict(self._run(["/bin/bash", "-c", cmd], detach=True), from_end=from_end)

    def clear_staging(self, labels):
        """Remove the GPU-host staging copies (<label>.orig48k.wav / .lev.wav) of finished or abandoned items. Originals are never touched."""
        labels = [lb for lb in labels if re.fullmatch(r"[A-Za-z0-9_]+", lb)]
        stage = os.path.dirname(self.c.get("remote_inprogress_glob", ""))
        if not labels or not stage:
            return ""
        files = " ".join(shlex.quote(f"{stage}/{lb}{ext}") for lb in labels for ext in (".orig48k.wav", ".lev.wav"))
        out = self._run(["ssh", "-o", "BatchMode=yes", self.c["remote_host"], f"rm -f {files}"])
        self._remote = (0, {})
        verb = "would clear" if self.c["dry_run"] else "cleared"
        return f"{time.strftime('%H:%M')} {verb} staging for: {', '.join(labels)}"

    def stop(self, pid):
        if pid not in {r["pid"] for r in self.runners()}:
            return {"error": "not a job-board runner pid"}
        return self._run(["kill", str(pid)])

    # ---------- priority: run one queue now, hold the other runners until it ends ----------
    def _pstate(self):
        return os.path.join(self.c["log_dir"], ".jobboard_priority.json")

    def release_priority(self, note=""):
        st = getattr(self, "priority", None)
        if not st and os.path.exists(self._pstate()):
            try:
                st = json.load(open(self._pstate()))
            except ValueError:
                st = None
        if not st:
            return {"error": "no priority run"}
        live = {r["pid"] for r in self.runners()}
        for pid in st.get("held", []):
            if pid in live:
                self._run(["kill", "-CONT", str(pid)])
        self.priority = None
        try:
            os.remove(self._pstate())
        except OSError:
            pass
        return {"released": st.get("held", []), "note": note}

    def prioritize(self, queue):
        if getattr(self, "priority", None):
            return {"error": f"queue {self.priority['queue']} already has priority; end it first"}
        before = {r["pid"] for r in self.runners()}
        r = self.start(queue)
        if "error" in r or self.c["dry_run"]:
            return r
        pid = None
        for _ in range(20):   # find the new runner
            time.sleep(0.5)
            pid = next((x["pid"] for x in self.runners() if x["queue"] == queue and x["pid"] not in before and x["queue"]), None)
            if pid:
                break
        if not pid:
            return {"error": "started, but the new runner was not found; nothing was held"}
        held = [x["pid"] for x in self.runners() if x["pid"] != pid and x["queue"] and not x["paused"]]
        for h in held:
            self._run(["kill", "-STOP", str(h)])
        self.priority = {"queue": queue, "pid": pid, "held": held, "since": time.strftime("%H:%M")}
        json.dump(self.priority, open(self._pstate(), "w"))

        def watch():
            while True:
                time.sleep(5)
                if not getattr(self, "priority", None) or self.priority.get("pid") != pid:
                    return
                if pid not in {x["pid"] for x in self.runners()}:
                    self.release_priority(f"{queue} finished")
                    return
        threading.Thread(target=watch, daemon=True).start()
        return {"priority": queue, "runner": pid, "held": held}

    def hold(self, pid, on):
        """Pause (SIGSTOP) or resume (SIGCONT) one runner. The item already on the GPU finishes; the runner starts nothing new until resumed."""
        if pid not in {r["pid"] for r in self.runners()}:
            return {"error": "not a job-board runner pid"}
        return self._run(["kill", "-STOP" if on else "-CONT", str(pid)])

    def freshness(self, i):
        """2026-10-12 (Dan): stale-report LED. Config freshness_sources = {name = [glob, ...]} (non-recursive; a matched
        dir counts by its own mtime, which moves when a pull adds files). A report lists the sources it is built from
        (sources = [...] on its reports entry; [] = fixed snapshot, never stale); default freshness_default, else all.
        green = no source newer than the report file; yellow = newer data for < freshness_red_h (24) h; red = longer."""
        reps = self.c.get("reports", [])
        if not 0 <= i < len(reps) or not os.path.exists(reps[i]["path"]):
            return {"led": "grey", "note": "report file missing", "updated": None, "newer": []}
        srcs = self.c.get("freshness_sources", {})
        want = reps[i].get("sources", self.c.get("freshness_default", list(srcs)))
        rm, now = os.path.getmtime(reps[i]["path"]), time.time()
        cache = self.__dict__.setdefault("_fresh_cache", {})
        newer = []
        for n in want:
            hit = cache.get(n)
            if not hit or now - hit[0] > 60:   # re-glob each source at most once a minute
                best, what = 0.0, ""
                for g in srcs.get(n, []):
                    for q in glob.glob(os.path.expanduser(g)):
                        try:
                            m = os.path.getmtime(q)
                        except OSError:
                            continue
                        if m > best:
                            best, what = m, os.path.basename(q.rstrip("/"))
                hit = cache[n] = (now, best, what)
            if hit[1] > rm:
                newer.append({"source": n, "at": time.strftime("%m-%d %H:%M", time.localtime(hit[1])), "item": hit[2], "t": hit[1]})
        upd = time.strftime("%Y-%m-%d %H:%M", time.localtime(rm))
        if not want:
            return {"led": "grey", "note": "fixed snapshot", "updated": upd, "newer": []}
        if not newer:
            return {"led": "green", "note": "up to date with " + ", ".join(want), "updated": upd, "newer": []}
        behind_h = (now - min(x["t"] for x in newer)) / 3600
        led = "red" if behind_h >= self.c.get("freshness_red_h", 24) else "yellow"
        return {"led": led, "note": f"newer data for {behind_h:.0f} h", "updated": upd,
                "newer": [{k: v for k, v in x.items() if k != "t"} for x in sorted(newer, key=lambda x: x["t"])]}

    def report(self, i):
        reps = self.c.get("reports", [])
        if not 0 <= i < len(reps) or not os.path.exists(reps[i]["path"]):
            return None, None
        p = reps[i]["path"]
        body = open(p, errors="ignore").read()
        if p.endswith((".html", ".htm")):
            return body, "text/html; charset=utf-8"
        name = html.escape(reps[i]["name"])
        if p.endswith(".md") and shutil.which("pandoc"):
            # pandoc's default is to drop raw HTML from the Markdown; links become local hrefs
            inner = sh(["pandoc", "-f", "gfm", "-t", "html5", "--wrap=none", "--no-highlight", p], timeout=30)
        else:
            inner = f"<pre style='white-space:pre-wrap'>{html.escape(body)}</pre>"
        return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                f"<title>{name}</title><link rel='icon' href='data:image/svg+xml;base64,PHN2ZyB4bWxucz0naHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmcnIHZpZXdCb3g9JzAgMCA2NCA2NCc+PHJlY3Qgd2lkdGg9JzY0JyBoZWlnaHQ9JzY0JyByeD0nMTQnIGZpbGw9JyMwYTBkMTQnLz48dGV4dCB4PSczMicgeT0nNDgnIHRleHQtYW5jaG9yPSdtaWRkbGUnIGZvbnQtc2l6ZT0nNTQnIGZvbnQtd2VpZ2h0PSdib2xkJyBmb250LXN0eWxlPSdpdGFsaWMnIGZvbnQtZmFtaWx5PSdHZW9yZ2lhLFRpbWVzIE5ldyBSb21hbixzZXJpZicgZmlsbD0nI2YwYjQyOSc+zrw8L3RleHQ+PC9zdmc+'><style>{REPORT_CSS}</style></head><body>{self._report_layout(inner, name, p, i)}</body></html>"), "text/html; charset=utf-8"

    def _report_layout(self, inner, name, path, i=None):
        """2026-10-02 (v0.5.9): each h2 section in a card, a contents bar, callouts for quotes, numbers aligned right,
        and coloured chips for bold table words listed in report_chips ([[word, colour], ...] in the local config)."""
        inner = re.sub(r"<td>([−+\-$]?[\d.,]+(?: ?(?:h|%|min|GB|days?))?|\$[\d.,]+)</td>", r"<td class=num>\1</td>", inner)
        for word, col in self.c.get("report_chips", []):
            inner = re.sub(rf"<strong>({re.escape(word)}\b[^<]*)</strong>", rf"<span class=chip style='--c:{col}'>\1</span>", inner)
        inner = inner.replace("✅", "<span class=ok>✅</span>").replace("⚠️", "<span class=warn>⚠️</span>")
        m = re.search(r"<h1[^>]*>.*?</h1>", inner, re.S)
        head, rest = (inner[:m.end()], inner[m.end():]) if m else ("", inner)
        parts = re.split(r"(?=<h2[\s>])", rest)
        intro, secs = (parts[0], parts[1:]) if parts and not parts[0].lstrip().startswith("<h2") else ("", parts)
        toc = []
        for sec in secs:
            hm = re.match(r'<h2(?:\s+id="([^"]+)")?[^>]*>(.*?)</h2>', sec, re.S)
            if hm and hm.group(1):
                toc.append(f"<a href='#{hm.group(1)}'>{re.sub('<[^>]+>', '', hm.group(2))}</a>")
        fr = self.freshness(i) if i is not None else None
        led = ""
        if fr:
            lbl = {"green": "Up to date", "yellow": "New data since this page was built", "red": "Stale: rebuild this page", "grey": "Fixed snapshot"}[fr["led"]]
            det = " · ".join(f"{html.escape(x['source'])} {x['at']} ({html.escape(x['item'])})" for x in fr["newer"])
            led = (f"<div class='fresh {fr['led']}'><span class=led></span><b>{lbl}</b> · page built {fr['updated']}"
                   + (f" · {html.escape(fr['note'])}: {det}" if det else f" · {html.escape(fr['note'])}") + "</div>")
        meta = (f"<div class=meta>📄 {name} · {html.escape(os.path.basename(path))} · modified "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(path)))} · <span class=badge>ASD-STE100</span></div>{led}")
        return (f"<header>{meta}{head}{intro}" + (f"<nav>{''.join(toc)}</nav>" if len(toc) > 1 else "") + "</header>"
                + "".join(f"<section class=card>{x}</section>" for x in secs))


REPORT_CSS = """:root{--bg:#f6f7f9;--fg:#1d1f23;--muted:#666b73;--line:#e2e5ea;--card:#fff;--acc:#2a6fd6;--code:#eef1f5;--ok:#1e8e4e;--warn:#c27c00;--call:#fff7e0;--callb:#e0a400}
@media (prefers-color-scheme:dark){:root{--bg:#16181b;--fg:#eceef1;--muted:#a2a8b1;--line:#30343a;--card:#1f2226;--acc:#5b9bf0;--code:#2a2e33;--ok:#4cc27e;--warn:#f0b03c;--call:#2b2617;--callb:#a37a12}}
body{background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,sans-serif;max-width:1120px;margin:0 auto;padding:16px}
.fresh{display:inline-flex;align-items:center;gap:7px;margin-top:6px;font-size:12.5px;padding:3px 10px;border-radius:12px;border:1px solid var(--line);background:var(--card)}
.led{width:11px;height:11px;border-radius:50%;display:inline-block;flex:none;background:var(--c);box-shadow:0 0 6px var(--c)}
.green{--c:#1fb35a}.yellow{--c:#e6b000}.red{--c:#e03b3b}.grey{--c:#9aa0a8}.grey .led{box-shadow:none}
header{margin-bottom:14px}.meta{color:var(--muted);font-size:12.5px}.badge{background:var(--acc);color:#fff;border-radius:9px;padding:1px 8px;font-size:11px;font-weight:600}
h1{font-size:25px;margin:.4em 0 .4em;padding-bottom:6px;border-bottom:3px solid var(--acc)}
h2{font-size:18px;margin:0 0 10px;color:var(--acc)}h3{font-size:15.5px;margin-top:1.2em}
.card{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:10px;padding:14px 18px;margin:14px 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}
nav{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}nav a{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:3px 11px;font-size:13px;text-decoration:none}
nav a:hover{border-color:var(--acc)}
table{width:100%;border-collapse:collapse;margin:8px 0 6px;display:block;overflow-x:auto}td,th{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top;font-variant-numeric:tabular-nums}
th{background:var(--code);font-weight:600;font-size:13.5px}tbody tr:nth-child(even) td{background:rgba(127,127,127,.04)}tbody tr:hover td{background:rgba(42,111,214,.06)}
td.num{text-align:right;white-space:nowrap}td strong{color:var(--fg)}
code{background:var(--code);padding:1px 5px;border-radius:4px;font-size:.9em}pre{background:var(--code);padding:10px;border-radius:6px;overflow-x:auto}
blockquote{background:var(--call);border-left:4px solid var(--callb);margin:10px 0;padding:6px 14px;border-radius:6px}blockquote p{margin:.3em 0}
.chip{display:inline-block;border-radius:10px;padding:0 8px;font-weight:600;color:var(--c);border:1px solid var(--c);background:color-mix(in srgb,var(--c) 10%,transparent);white-space:nowrap}
.ok{color:var(--ok)}.warn{color:var(--warn)}a{color:var(--acc)}img{max-width:100%}.muted{color:var(--muted);font-size:12.5px}li{margin:3px 0}"""


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Job Board</title><link rel="icon" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0naHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmcnIHZpZXdCb3g9JzAgMCA2NCA2NCc+PHJlY3Qgd2lkdGg9JzY0JyBoZWlnaHQ9JzY0JyByeD0nMTQnIGZpbGw9JyMwYTBkMTQnLz48dGV4dCB4PSczMicgeT0nNDgnIHRleHQtYW5jaG9yPSdtaWRkbGUnIGZvbnQtc2l6ZT0nNTQnIGZvbnQtd2VpZ2h0PSdib2xkJyBmb250LXN0eWxlPSdpdGFsaWMnIGZvbnQtZmFtaWx5PSdHZW9yZ2lhLFRpbWVzIE5ldyBSb21hbixzZXJpZicgZmlsbD0nI2YwYjQyOSc+zrw8L3RleHQ+PC9zdmc+"><style>
/* 2026-11-19 default look = the GitHub Pages site (site/index.html :root) and the phone-pull screen: dark navy, cyan accent, gold μ */
:root{--bg:#0a0d14;--bg-panel:#121722;--bg-panel-2:#181e2c;--fg:#e7eef8;--fg-dim:#8b97ad;--fg-dimmer:#5c6880;--accent:#6ee7ff;--accent-soft:#9bdfff;--accent-mu:#f0b429;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;--sans:ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
--muted:#8b97ad;--line:#273044;--bar:#6ee7ff;--warn:#f0b429;--bad:#ff5d5d;--card:#121722;--ok:#3ddc97;--cell:#181e2c}
:root[data-theme="default"] body{background:radial-gradient(1200px 600px at 50% -12%,#10223a 0%,transparent 60%),var(--bg);background-attachment:fixed;-webkit-font-smoothing:antialiased}
:root[data-theme="default"] h1{font-family:var(--mono);font-weight:700;letter-spacing:.02em;text-shadow:0 0 8px rgba(110,231,255,.35),0 0 24px rgba(240,180,41,.12)}
:root[data-theme="default"] section,:root[data-theme="default"] details.more,:root[data-theme="default"] .lane,:root[data-theme="default"] .gl-col{border-radius:6px}
:root[data-theme="default"] section>b:first-child,:root[data-theme="default"] details.more>summary>b{font-family:var(--mono);letter-spacing:.04em;color:var(--accent-soft)}
:root[data-theme="default"] .cell .k,:root[data-theme="default"] .g9k{font-family:var(--mono);color:var(--fg-dimmer);letter-spacing:.12em}
:root[data-theme="default"] th{color:var(--fg-dim);font-weight:600}
:root[data-theme="default"] button{background:var(--bg-panel-2);border-color:var(--line);border-radius:3px}:root[data-theme="default"] button:hover{border-color:var(--accent);color:var(--accent)}
:root[data-theme="default"] .lights{background:#05070b;border:1px solid var(--line);border-radius:6px}
:root[data-theme="default"] ::selection{background:var(--accent);color:var(--bg)}
/* μ cube logo mark, copied from phone_status.py (same look as site SVGs): sways slowly, quicker while any job is running (body.moving) */
.brandmark{display:inline-flex;align-items:center;gap:10px;min-width:0}.brandmark svg{width:56px;height:56px;flex:none;overflow:visible}
.brandmark .bmw{display:flex;flex-direction:column;min-width:0}.brandmark .tag{font:italic 11.5px/1.3 var(--sans);color:var(--fg-dimmer)}.brandmark .tag b{font-style:normal;font-weight:400;color:var(--accent-mu)}
.cube{transform-box:fill-box;transform-origin:50% 60%;animation:sway 9s ease-in-out infinite}
.cube .glow{animation:glowp 3.2s ease-in-out infinite}.cube .mu{animation:mug 3.2s ease-in-out infinite}
body.moving .cube{animation-duration:3s}body.moving .cube .glow{animation-duration:1s}body.moving .cube .mu{animation-duration:1s}
@keyframes sway{0%,100%{transform:rotate(-6deg) translateY(0)}50%{transform:rotate(6deg) translateY(-4px)}}
@keyframes glowp{0%,100%{opacity:.15}50%{opacity:.6}}
@keyframes mug{0%,100%{filter:drop-shadow(0 0 2px #6ee7ff66)}50%{filter:drop-shadow(0 0 9px #6ee7ffcc)}}
@media (prefers-reduced-motion:reduce){.cube,.cube .glow,.cube .mu{animation:none}}
@media (max-width:520px){.brandmark svg{width:44px;height:44px}body{padding:12px}}
:root[data-theme="classic"]{--bg:#dddddd;--card:#eeeeee;--cell:#ffffff;--fg:#000;--muted:#333;--line:#000;--bar:#000080;--warn:#6b4e00;--bad:#aa0000;--ok:#006600}
:root[data-theme="classic"] body{font-family:Geneva,Verdana,"DejaVu Sans",sans-serif}
:root[data-theme="classic"] section,:root[data-theme="classic"] details.more,:root[data-theme="classic"] .lane{border:2px solid #000;border-radius:0;box-shadow:3px 3px 0 #000}
:root[data-theme="classic"] .cell,:root[data-theme="classic"] button,:root[data-theme="classic"] .pill{border-radius:0;border-color:#000}
:root[data-theme="terminal"]{--bg:#000;--card:#050f05;--cell:#0a1a0a;--fg:#33ff66;--muted:#22bb55;--line:#1f5f1f;--bar:#33ff66;--warn:#ffcc33;--bad:#ff5555;--ok:#33ff66}
:root[data-theme="terminal"] body{font-family:ui-monospace,Menlo,monospace}:root[data-theme="terminal"] h1::before{content:"$ ";color:var(--muted)}
:root[data-theme="terminal"] section,:root[data-theme="terminal"] .lane,:root[data-theme="terminal"] .cell,:root[data-theme="terminal"] button,:root[data-theme="terminal"] .pill,:root[data-theme="terminal"] details.more{border-radius:0}
:root[data-theme="retro"]{--bg:#3e31a2;--card:#3e31a2;--cell:#352a8c;--fg:#a5a5ff;--muted:#c8c8ff;--line:#7c70da;--bar:#ffffff;--warn:#ffff8f;--bad:#ff9f9f;--ok:#9fff9f}
:root[data-theme="retro"] body{font-family:ui-monospace,Menlo,monospace;border:16px solid #7c70da;min-height:100vh;box-sizing:border-box}
:root[data-theme="retro"] h1{text-transform:uppercase;letter-spacing:.04em}
:root[data-theme="retro"] section,:root[data-theme="retro"] .lane,:root[data-theme="retro"] .cell,:root[data-theme="retro"] button,:root[data-theme="retro"] .pill,:root[data-theme="retro"] details.more{border-radius:0}
:root[data-theme="contrast"]{--bg:#000;--card:#000;--cell:#000;--fg:#fff;--muted:#e6e6e6;--line:#fff;--bar:#ffff00;--warn:#ffff00;--bad:#ff6666;--ok:#00ff00}
:root[data-theme="contrast"] body{font-size:17px}:root[data-theme="contrast"] a{text-decoration:underline}
:root[data-density="compact"] .usebars,:root[data-density="compact"] .detail{display:none}
:root[data-theme="btop"]{--bg:#0b0e14;--card:#0b0e14;--cell:#11151c;--fg:#c5c8c6;--muted:#7a8490;--line:#3b4252;--bar:#5fafff;--warn:#e5c07b;--bad:#e06c75;--ok:#98c379}
:root[data-theme="btop"] body{font-family:ui-monospace,Menlo,monospace;max-width:none}
:root[data-theme="btop"] section,:root[data-theme="btop"] details.more,:root[data-theme="btop"] .lane,:root[data-theme="btop"] .cell,:root[data-theme="btop"] button,:root[data-theme="btop"] .pill,:root[data-theme="btop"] .lights{border-radius:0}
:root[data-theme="btop"] #btop{display:block;white-space:pre;overflow-x:auto;background:var(--bg);font-size:13px;line-height:1.25;margin:8px 0;padding:0}
:root[data-theme="btop"] #one6{display:none}:root[data-theme="btop"] h1::before{content:"jobtop ";color:var(--bar)}
:root[data-theme="amber"]{--bg:#140c00;--card:#1a1000;--cell:#201400;--fg:#ffb000;--muted:#c98a00;--line:#5c3d00;--bar:#ffcc33;--warn:#ffe08a;--bad:#ff6a3d;--ok:#ffd24d}
:root[data-theme="amber"] body{font-family:ui-monospace,Menlo,monospace;text-shadow:0 0 3px rgba(255,176,0,.45)}:root[data-theme="amber"] section,:root[data-theme="amber"] .lane,:root[data-theme="amber"] .cell,:root[data-theme="amber"] button,:root[data-theme="amber"] .pill,:root[data-theme="amber"] details.more{border-radius:0}
:root[data-theme="paper"]{--bg:#fffdf6;--card:#fffdf6;--cell:#f6f1e3;--fg:#111;--muted:#444;--line:#111;--bar:#111;--warn:#7a5200;--bad:#a40000;--ok:#0b5d1e}
:root[data-theme="paper"] body{font:16px/1.5 Georgia,"Times New Roman",serif;max-width:900px}:root[data-theme="paper"] section,:root[data-theme="paper"] .lane,:root[data-theme="paper"] details.more{border-width:0 0 1px 0;border-radius:0;padding-left:0;padding-right:0}:root[data-theme="paper"] .cell,:root[data-theme="paper"] button,:root[data-theme="paper"] .pill{border-radius:0}
.lights{display:flex;flex-wrap:wrap;gap:5px 14px;align-items:center;background:#1b1b19;color:#d8d8d0;border-radius:8px;padding:8px 12px;margin:6px 0 0;font:12px ui-monospace,Menlo,monospace}
.lt{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}.lt i{width:9px;height:9px;border-radius:50%;background:#2ecc71;box-shadow:0 0 6px #2ecc71;display:inline-block;flex:none}
.lt.a i{background:#ffb020;box-shadow:0 0 6px #ffb020}.lt.r i{background:#ff4136;box-shadow:0 0 6px #ff4136}.lt.hd{color:#8f8f86}
.lt.blink i{animation:ltb .9s steps(1) infinite}.lt.blink:nth-child(odd) i{animation-duration:.6s}@keyframes ltb{0%,60%{opacity:1}61%,100%{opacity:.2}}
@media (prefers-reduced-motion:reduce){.lt.blink i{animation:none}}
.one6{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:8px;margin-top:8px}.one6 .cell .v{white-space:normal;font-size:14px;overflow:visible}.one6 .cell .k{font-size:12px;font-weight:600}
.onebtn{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin-top:8px}button:disabled{opacity:.5;cursor:not-allowed}
#btop{display:none}#btop .g{color:var(--ok)}#btop .a{color:var(--warn)}#btop .r{color:var(--bad)}#btop .b{color:var(--bar)}#btop .m{color:var(--muted)}#btop .w{color:#fff;font-weight:bold}
header.top{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;justify-content:space-between}.theme-pick{display:flex;flex-wrap:wrap;gap:4px;align-items:center}
.lanes{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:10px;margin-top:8px}
.lane{border:1px solid var(--line);border-radius:8px;padding:10px;background:var(--card);min-width:0}.lane h3{margin:0 0 8px;font-size:15px}
.cells{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:6px}
.cell{background:var(--cell);border:1px solid var(--line);border-radius:6px;padding:6px 8px;min-width:0}.cell .k{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.03em}
.cell .v{font-size:16px;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.cell .bar{margin-top:4px}
.stream{margin-top:8px;border-top:1px solid var(--line);padding-top:6px;min-width:0}.stream .now{overflow-wrap:anywhere}
.s-working,.s-running{border-color:var(--ok);color:var(--ok)}.s-yielding,.s-paused,.s-waiting,.s-low{border-color:var(--warn);color:var(--warn)}.s-idle,.s-unreachable,.s-stalled,.s-error{border-color:var(--bad);color:var(--bad)}.s-done{border-color:var(--line);color:var(--ok)}.s-quiet{border-color:var(--line);color:var(--muted)}
details.more{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:12px 0}details.more>summary{padding:2px 0}
.sum .big{font-size:18px;font-weight:600;margin:6px 0 8px}.glance{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}.gl-col{border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--card)}.gl-col h3{margin:0 0 4px;font-size:15px}.gl-row{margin:8px 0 0}.gl-name{font-weight:600;font-size:13px;margin-bottom:2px}.sum ul{margin:4px 0 0;padding-left:18px}.sum li{margin:2px 0}.modemrow{margin:0 0 6px}.gpunow{margin:0 0 8px;padding:4px 8px;border-left:3px solid var(--ok);background:var(--cell);border-radius:4px}.modem{width:100%;max-width:300px;height:34px;display:block}
.mcase{fill:#d9d2bf;stroke:#8f876f;stroke-width:1.2}.ml{font:7px ui-monospace,Menlo,monospace;fill:#3b3628;text-anchor:middle}
.mn{font:bold 11px ui-monospace,Menlo,monospace;fill:#2b2618}.mn.dim{font-weight:normal;font-size:8px;fill:#6b6450}
.led{fill:#4a1512;stroke:#2a0b09;stroke-width:.8}.led.on{fill:#ff3b2f;filter:drop-shadow(0 0 2.5px #ff3b2f)}
.led.flick{animation:ledblink var(--d) steps(1) infinite}@keyframes ledblink{0%,55%{opacity:1}56%,100%{opacity:.18}}
@media (prefers-reduced-motion:reduce){.led.flick{animation:none}}
.pipe td{white-space:nowrap}.pipe td.lbl{white-space:normal}
body{background:var(--bg);color:var(--fg);font:14px/1.45 ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;margin:0;padding:16px;max-width:1560px}
h1{font-size:20px;margin:0 0 4px}.muted{color:var(--muted)}section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px;margin:12px 0}
table{width:100%;max-width:100%;border-collapse:collapse}td,th{text-align:left;padding:5px 6px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums;vertical-align:top;overflow-wrap:break-word;min-width:0}.ub{white-space:normal;min-width:0;max-width:100%}.ub>div>span:last-child{white-space:nowrap}.pill.clip{display:inline-block;white-space:normal;max-width:280px;vertical-align:top;border-radius:8px}.brk{word-break:break-all}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden;min-width:60px;flex:0 0 80px}.bar>i{display:block;height:100%;background:var(--bar)}
button{font:inherit;padding:4px 10px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--fg);cursor:pointer}
button:hover{border-color:var(--bar)}.pill{display:inline-block;padding:1px 8px;border-radius:10px;border:1px solid var(--line);white-space:nowrap}
.paused{color:var(--warn)}.bad{color:var(--bad)}pre{white-space:pre-wrap;margin:4px 0 10px;font-size:12px}.stats{display:flex;gap:18px;flex-wrap:wrap}
.stats div{min-width:150px}.ub{font-family:ui-monospace,Menlo,monospace;letter-spacing:-1px}.ubd{color:var(--bar)}.ubr{color:var(--line)}tr.flag td:first-child{box-shadow:inset 3px 0 0 var(--warn)}.flagpill{border-color:var(--warn);color:var(--warn)}.big{font-size:18px}details summary{cursor:pointer}.small{font-size:12px}a{color:var(--bar)}
.g9{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.g9c{background:var(--cell);border:1px solid var(--line);border-radius:6px;padding:8px 10px;min-width:0;font-size:12.5px;line-height:1.35}
.g9h{font-size:13px;margin:2px 0 6px}.g9k{font-size:10.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin:8px 0 3px;border-top:1px solid var(--line);padding-top:5px}.g9c>.g9k:first-child{border-top:0;margin-top:0;padding-top:0}
.st{display:grid;grid-template-columns:44px minmax(40px,90px) 1fr;gap:6px;align-items:center;font:11.5px ui-monospace,Menlo,monospace;white-space:nowrap}.st .k{color:var(--muted);overflow:hidden;text-overflow:ellipsis}.st .v{overflow:hidden;text-overflow:ellipsis}.st .bar{min-width:0;width:100%}
.dk .st{grid-template-columns:96px minmax(40px,90px) 1fr}
.jb.warn>i{background:var(--warn)}.jb.bad>i{background:var(--bad)}.jb.ind>i{background:repeating-linear-gradient(135deg,var(--bar) 0 4px,transparent 4px 8px);opacity:.55}
.v.warn{color:var(--warn)}.v.bad{color:var(--bad)}.ok{color:var(--ok)}
.job{margin:0 0 7px}.jn{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.jr{display:flex;gap:8px;align-items:center}.jr .bar{flex:0 0 38%;min-width:50px}.je{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}
.jw{color:var(--muted);font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lt2{width:100%;border-collapse:collapse;table-layout:fixed;font-size:12px}.lt2 th{font-size:10.5px;color:var(--muted);text-align:left;font-weight:normal;padding:0 4px 2px 0;border:0}.lt2 td{padding:1px 4px 1px 0;border:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.lt2 th:nth-child(1){width:62px}.lt2 th:nth-child(2){width:38px}.lt2 th:nth-child(3){width:66px}.lt2 .n{font-variant-numeric:tabular-nums}
.fin{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.fl{margin:1px 0}.fl.r{color:var(--bad);font-weight:600}.fl.a{color:var(--warn)}
@media (max-width:820px){.g9{grid-template-columns:minmax(0,1fr)}}
/* 2026-11-29 GPU now cards: navy panels, vendor colour stripe on the left, heat-scale bars, eighth-block sparkline */
#gpus .gcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:8px;margin-top:6px}
#gpus .gcard{background:var(--bg-panel-2,var(--cell));border:1px solid var(--line);border-left:5px solid var(--vc,#bfbfbf);border-radius:6px;padding:7px 9px;font-size:12.5px}
#gpus .gcard.nvidia{--vc:#76b900}#gpus .gcard.amd{--vc:#ed1c24}#gpus .gcard.intel{--vc:#0071c5}#gpus .gcard.apple{--vc:#c7ccd4}
#gpus .ghd{display:flex;justify-content:space-between;gap:8px;align-items:baseline}#gpus .ghd b{font-size:13px}
#gpus .grow{display:grid;grid-template-columns:38px 1fr 92px;gap:6px;align-items:center;margin-top:4px;font-family:var(--mono,monospace)}
#gpus .gbar{height:9px;background:var(--line);border-radius:5px;overflow:hidden}#gpus .gbar i{display:block;height:100%;border-radius:5px}
#gpus .gspark{font-family:var(--mono,monospace);letter-spacing:-1px;color:var(--accent,#6ee7ff)}
#gpus .gna{color:var(--fg-dimmer,#5c6880)}#gpus .gproc{color:var(--fg-dim,#8b97ad);font-size:11.5px;margin-top:4px}
#gpus .ghost{font-size:11.5px;margin-left:6px}
</style><script>(function(){var t="default",d="compact";try{t=localStorage.getItem("jb-theme")||t;d=localStorage.getItem("jb-density2")||d}catch(e){}var m=location.hash.match(/theme=(\\w+)/);if(m)t=m[1];
var r=document.documentElement;r.setAttribute("data-theme",t);r.setAttribute("data-density",d);
window.setTheme=function(v){r.setAttribute("data-theme",v);try{localStorage.setItem("jb-theme",v)}catch(e){}};
window.setDensity=function(v){r.setAttribute("data-density",v);try{localStorage.setItem("jb-density2",v)}catch(e){}}})();</script></head><body>
<header class="top"><div class="brandmark"><svg viewBox="66 52 108 108" role="img" aria-label="μ M.A.N.A.G.E.R."><defs><filter id="jbcg" x="-60%" y="-60%" width="220%" height="220%"><feGaussianBlur stdDeviation="4"/></filter>
<linearGradient id="jbgold" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffe29a"/><stop offset="1" stop-color="#f0b429"/></linearGradient></defs>
<g class="cube"><g transform="translate(120 102)">
<polygon class="glow" points="-40,-16 0,-34 40,-16 0,2" fill="none" stroke="#6ee7ff" stroke-width="8" filter="url(#jbcg)"/>
<polygon points="-40,-16 0,-34 40,-16 0,2" fill="#1b2232" stroke="#2b3346" stroke-width="1.6"/>
<polygon points="-40,-16 0,2 0,46 -40,28" fill="#0b0e14" stroke="#2b3346" stroke-width="1.6"/>
<polygon points="40,-16 0,2 0,46 40,28" fill="#10141c" stroke="#2b3346" stroke-width="1.6"/>
<path d="M-38,-15.2 L0,1.2 L38,-15.2" fill="none" stroke="#9bdfff" stroke-width=".8" opacity=".5"/>
<text class="mu" x="-20" y="26" text-anchor="middle" font-size="34" font-style="italic" font-family="Georgia,'Times New Roman',serif" fill="url(#jbgold)">μ</text>
<text x="20" y="26" text-anchor="middle" font-size="34" font-style="italic" font-family="Georgia,'Times New Roman',serif" fill="#6ee7ff" opacity=".22">μ</text>
</g></g></svg><div class="bmw"><h1>Job Board <span class="muted small" id="t"></span></h1><div class="tag"><b>μ</b> M.A.N.A.G.E.R. · prepare for the care when we cannot be there</div></div></div>
<div class="theme-pick small"><span class="muted">Look:</span> <button onclick="setTheme('default')">Default</button><button onclick="setTheme('classic')">Classic</button><button onclick="setTheme('contrast')">High contrast</button><button onclick="setTheme('retro')">Retro</button><button onclick="setTheme('terminal')">Terminal</button><button onclick="setTheme('btop')" title="Test look">btop (test)</button><button onclick="setTheme('amber')" title="Test look">Amber (test)</button><button onclick="setTheme('paper')" title="Test look">Paper (test)</button>
<span class="muted">·</span> <button onclick="setDensity(document.documentElement.getAttribute('data-density')==='compact'?'detailed':'compact')">Compact / detailed</button></div></header>
<section id="one" style="border-width:2px;margin-top:6px"><div class="g9" id="g9"><div class="muted small">Loading.</div></div><div class="g9" id="g9x" style="margin-top:8px"></div>
<div class="onebtn" id="onebtn"></div><div class="onebtn" id="nethold"></div></section>
<div id="pri"></div>
<section id="jq"><b>Job queue</b> <span class="muted small">loading…</span></section>
<section id="gpus"><b>GPU now</b> <span class="muted small">every GPU on every machine, any brand · loading…</span></section>
<details class="more" id="all" ontoggle="try{localStorage.setItem('jb-all',this.open?'1':'0')}catch(e){}"><summary><b>Detail and controls</b> <span class="muted small">Still to do, pipeline progress, job rows, lane buttons, queues.</span></summary>
<div id="phones" class="muted" style="font-size:11.5px;line-height:1.45;margin:-6px 4px 10px"></div>
<section id="staged"><b>2a. Still to do</b> <span class="muted small">Loading.</span></section>
<section id="pipes" hidden></section>
<section><b>3. Jobs running now</b> <span class="muted small">Each job shows the machine that does the work. Use "Compact / detailed" to see CPU, memory and network.</span><table id="cur"></table><div class="muted small" id="exth" style="margin-top:.5em;display:none">Jobs that announced themselves (what, which machine, where they came from), then anything else found running</div><table id="ext"></table></section>
<section><b>4. Machines</b> <span class="muted small">What each machine does now.</span><div class="lanes" id="lanes"><div class="muted small">Loading.</div></div></section>
<section><b>5. Queues</b> <span class="muted small" id="qnote">Click a row to see its purpose and expected gain.</span> <button class="small" onclick="QALL=!QALL;this.textContent=QALL?'Show last 5':'Show all';load()" id="qall">Show all</button><table id="q"></table><div id="arch" class="small" style="margin-top:.6em"></div></section></details>
<details class="more" id="more"><summary><b>6. More detail</b> <span class="muted small">Reports, Ollama, GPU gauges and pause, compute use, coverage, recently finished, runners, logs.</span></summary>
<section><div id="rep"></div></section>
<section id="oll" style="border-width:2px"><b>Ollama now</b> <span class="muted small">loading…</span></section><section id="gpu"></section><section id="comp"></section>
<section id="cov"></section>
<section><b>Recently finished</b><table id="fin"></table></section>
<section><b>Runners</b><table id="r"></table></section><section><b>Recent log lines</b><div id="l"></div></section></details>
<section id="fave" hidden></section>
<script>
let QALL=false,CALL=false;
const TOKEN="__TOKEN__",REDACT=__REDACT__;
async function post(p,b){const r=await fetch(p,{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(b||{})});if(r.status===403){alert("The board restarted since this page loaded (new security token). Reloading now: press the button again.");location.reload();return}alert(JSON.stringify(await r.json()));load();}
function esc(s){return String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function mins(s){if(s==null)return"?";const m=Math.round(s/60);return m>=60?`${Math.floor(m/60)}h ${m%60}m`:`${m}m`}
function bar(p){return `<div class="bar"><i style="width:${p||0}%"></i></div>`}
function ubar(p,w=30){p=Math.max(0,Math.min(100,p||0));const f=p/100*w,n=Math.floor(f),h=(f-n)>=.5&&n<w;return `<span class="ub"><span class="ubd">${"━".repeat(n)}${h?"╸":""}</span><span class="ubr">${"━".repeat(w-n-(h?1:0))}</span></span>`}
// 2026-10-02: host badges (runner + cutting + quick triage on the Mac; deep pass on the Linux GPU host; storage on the Unraid server)
const HOST=__HOSTS__;
function hb(k){const h=HOST[k];if(!h)return"";const n=h[1].split(" · ")[0];return REDACT?`<span class="pill small">${h[0]} ${"█".repeat(n.length)}</span>`:`<span class="pill small" title="${h[1]}">${h[0]} ${n}</span>`}
function secs(s){s=Math.max(0,Math.round(s));const m=Math.floor(s/60),h=Math.floor(m/60),d=Math.floor(h/24);return d?`${d}d ${h%24}h`:h?`${h}h ${String(m%60).padStart(2,"0")}m`:m?`${m}m ${String(s%60).padStart(2,"0")}s`:`${s}s`}   // 2026-10-11: hours, not 1121m
let CUR=[],MAC=[],GH=null,MACN=10,T0=Date.now();
function useBars(j,nc){nc=nc||10;const f1=v=>v==null?"…":(v>=10?v.toFixed(0):v.toFixed(1));
const m=(lab,val,pct,tip)=>`<div title="${esc(tip)}" style="display:flex;gap:4px;align-items:center"><span style="width:34px;flex:none">${lab}</span>${bar(Math.max(0,Math.min(100,pct||0)))}<span>${val}</span></div>`;
const cpuTxt=j.cpu==null?"?":`${j.cpu}%${j.cpu>100?` (~${(j.cpu/100).toFixed(1)} cores)`:""}`,cpuPct=j.cpu==null?(j.host_cpu||0):Math.min(100,j.cpu/nc);
const mem=j.mem_mb!=null?`${(j.mem_mb/1024).toFixed(1)} GB`:(j.mem_mib!=null?`${(j.mem_mib/1024).toFixed(1)} GB VRAM`:"?");
const net=(j.rx_mbs==null&&j.tx_mbs==null)?"…":`↓${f1(j.rx_mbs)} ↑${f1(j.tx_mbs)} MB/s`,netPct=100*Math.max(j.rx_mbs||0,j.tx_mbs||0)/110;
return `<div class="small ub usebars">${m("CPU",cpuTxt+(j.host_cpu!=null?` · host ${j.host_cpu}%`:""),cpuPct,"this job's processes incl. children · whole host after the dot")}${m("MEM",mem+(j.host_mem_free!=null?` · ${j.host_mem_free}% free`:""),j.host_mem_free!=null?100-j.host_mem_free:0,"job's memory · host free %")}${j.gpu!=null?m("GPU",j.gpu+"%"+(j.gpu_rx_mbs!=null?` · GPU host ↓${f1(j.gpu_rx_mbs)} MB/s`:""),j.gpu,"GPU host utilisation (no per-process GPU % without sudo)"):""}${m("NET",net+(j.net_scope==="host"?" (host)":""),netPct,"job's network (Mac: per process via nettop; GPU host: whole NIC) · bar = share of 1 GbE")}${j.limit?`<div style="margin-top:2px"><span class="pill" style="color:var(--warn)">⏳ likely limit: ${esc(j.limit)}</span></div>`:""}</div>`}
function drawCur(){const dt=(Date.now()-T0)/1000;document.getElementById("cur").innerHTML=CUR.length?"<tr><th>Item</th><th>Host</th><th>Queue</th><th>Audio</th><th>Stage</th><th>Progress</th></tr>"+CUR.map(c=>{
 if(c.stale)return `<tr><td>${esc(c.label)}</td><td>${hb('linux')}</td><td>${esc(c.queue)}</td><td>${mins(c.audio_s)}</td><td></td><td><span class="pill paused">stale leftover (not running)</span></td></tr>`;
 if(c.stage===0)return `<tr><td>${esc(c.label)}</td><td>${hb('linux')}</td><td>${esc(c.queue)}</td><td>${mins(c.audio_s)}</td><td><span class="pill small">in line</span></td><td style="white-space:nowrap">${ubar(0)} <span class="small muted">waiting for the resident worker · staged ${secs(c.elapsed_s+dt)} ago</span></td></tr>`;
 const el=c.elapsed_s+dt,raw=c.est_total_s?100*el/c.est_total_s:null,p=raw==null?(c.lo+c.hi)/2:Math.min(c.hi,Math.max(c.lo,raw));
 const left=c.est_total_s?c.est_total_s-el:null,eta=left==null?"estimating…":raw>c.hi?`finishing ${esc(c.stage_name)}…`:`~${secs(left)} left`;
 return `<tr><td>${esc(c.label)}</td><td>${hb('linux')}</td><td>${esc(c.queue)}</td><td>${mins(c.audio_s)}</td><td><span class="pill small">${c.stage}/5 ${esc(c.stage_name)}</span></td><td style="white-space:nowrap">${ubar(p)} <b>${Math.round(p)}%</b> <span class="small muted">${secs(el)}${c.est_total_s?` / ~${secs(c.est_total_s)}`:""} · ${eta}</span>${GH?useBars({host:"linux",cpu:null,host_cpu:GH.cpu_pct,host_mem_free:GH.mem_total_mib?Math.round(100*GH.mem_avail_mib/GH.mem_total_mib):null,gpu:GH.gpu_util,mem_mib:GH.gpu_used_mib,rx_mbs:GH.rx_mbs,tx_mbs:GH.tx_mbs,net_scope:"host",limit:(GH.gpu_util>=85?"GPU":"")}):""}</td></tr>`}).join(""):(MAC.length?"<tr><th>Item</th><th>Host</th><th>Queue</th><th>Audio</th><th>Stage</th><th>Progress</th></tr>":"<tr><td class=muted>No board-started jobs are running. Other running jobs are below.</td></tr>");
 document.getElementById("cur").innerHTML+=MAC.map(j=>{const el=j.elapsed_s+dt;return `<tr><td>${esc(j.label)}</td><td>${hb(j.host||'mac')}</td><td>${esc(j.queue)}</td><td></td><td><span class="pill small clip" title="${esc(j.stage)}">${esc(j.stage)}</span></td><td style="white-space:nowrap">${j.pct==null?'<span class="small muted">in progress</span>':ubar(j.pct)+` <b>${j.pct}%</b>`} <span class="small muted">${secs(el)}${j.left_s!=null?` · ~${secs(j.left_s)} left`:(j.est?" · estimated":"")}</span>${j.cpu!=null?useBars(j,MACN):""}</td></tr>`}).join("");}
const NETH={};
function modem(k,rx,tx,note){const now=Date.now(),h=(NETH[k]=NETH[k]||[]);if(rx!=null||tx!=null)h.push([now,rx||0,tx||0]);while(h.length&&now-h[0][0]>300000)h.shift();
const mx=i=>h.length?Math.max(...h.map(x=>x[i])):0,ok=rx!=null||tx!=null,r=rx||0,t=tx||0,n=v=>v==null?"…":(v>=10?v.toFixed(0):v.toFixed(1));
const d=v=>v<0.01?0:Math.max(0.07,Math.min(1.2,1.2/(1+v*2))).toFixed(2);
const L=[["LINK",ok,0],["RX",ok&&r>=0.01,d(r)],["TX",ok&&t>=0.01,d(t)]];
const leds=L.map(([lb,on,dur],i)=>{const x=16+i*26;return `<circle cx="${x}" cy="13" r="4.2" class="led ${on?"on":""} ${on&&dur>0?"flick":""}" style="--d:${dur}s"/><text x="${x}" y="28" class="ml">${lb}</text>`}).join("");
return `<div class="modemrow" title="${esc(note||"MB/s")}"><svg viewBox="0 0 300 34" class="modem" role="img" aria-label="Network: receive ${n(rx)} MB/s, send ${n(tx)} MB/s">
<rect x="1" y="1" width="298" height="32" rx="6" class="mcase"/>${leds}
<text x="96" y="16" class="mn">↓${n(rx)}  ↑${n(tx)} MB/s</text><text x="96" y="28" class="mn dim">5-min max ↓${n(mx(1))} ↑${n(mx(2))}</text></svg></div>`}
function cell(k,v,p,tip){return `<div class="cell" title="${esc(tip||"")}"><div class="k">${k}</div><div class="v">${v}</div>${p==null?"":bar(Math.max(0,Math.min(100,p)))}</div>`}
function gpuline(h){const G=(window.LAST_S&&LAST_S.gpu_now||{})[h]||[];return `<div class="gpunow small"><b>On GPU now:</b> ${G.length?G.map(x=>esc(x.label)+(x.mem_gb!=null?` <span class="muted">${x.mem_gb} GB</span>`:"")).join(" · "):'<span class="muted">nothing</span>'}</div>`}
function drawSum(s){const e=document.getElementById("sum");if(!e)return;
const L=s.lanes||[],W=(s.saturation||[]),G=s.gpu_now||{};
const work=L.filter(x=>/^(working|running)/.test(x.state));
const head=W.length?`<span class="paused">Check this: ${esc(W[0])}</span>`:(work.length?`Working: ${work.length} job${work.length==1?"":"s"} running`:"Nothing is running now");
const by={mac:[],linux:[],unraid:[]};
(s.pipelines||[]).forEach(p=>p.complete?by[(p.stages.find(x=>x.of_total)||{}).host||"linux"].push({name:p.short,state:`done · ${p.total-p.failed} of ${p.total}${p.failed?` · ${p.failed} unreadable`:""}`}):(p.stages||[]).filter(x=>x.of_total&&x.host in by).forEach(x=>by[x.host].push({name:x.label.split(" (")[0],count:x.count,total:p.total,pct:x.pct,eta:x.eta_s,ph:x.per_hour})));
(s.progress_jobs||[]).forEach(j=>(by[j.host]||(by[j.host]=[])).push({name:j.name,count:j.count,total:j.total,pct:j.pct,eta:j.eta_s,ph:j.per_hour,note:[j.skipped?`${j.skipped} long ones run last`:"",j.failed?`${j.failed} unreadable, skipped`:""].filter(Boolean).join(" · ")}));
L.filter(x=>!/^(working|running)/.test(x.state)).forEach(x=>(by[x.host]||(by[x.host]=[])).push({name:x.name.split(" (")[0],state:x.state}));
const row=x=>x.state?`<div class="gl-row"><div class="gl-name">${esc(x.name)}</div><span class="pill small s-${esc(x.state.split(" ")[0])}">${esc(x.state)}</span></div>`:
 `<div class="gl-row"><div class="gl-name">${esc(x.name)}</div>${bar(x.pct)}<div class="small"><b>${x.count} of ${x.total}</b>${x.pct!=null?` · ${x.pct}%`:""}${x.pct>=100?' · <span class="ok">done</span>':x.eta?` · about ${secs(x.eta)} left`:x.ph===0?' · <span class="paused">none in the last hour</span>':""}${x.note?` · <span class="muted">${esc(x.note)}</span>`:""}</div></div>`;
const col=h=>`<div class="gl-col"><h3>${hb(h)}</h3><div class="small muted">GPU now: ${(G[h]||[]).map(x=>esc(x.label)).join(" · ")||"nothing"}</div>${(by[h]||[]).map(row).join("")||'<div class="muted small">No jobs.</div>'}</div>`;
e.innerHTML=`<b>1. At a glance</b><div class="big">${head}</div><div class="glance">${["mac","linux","unraid"].map(col).join("")}</div>`}
// 2026-11-15 (Dan: "one look - what's up, what's down, what's next, what just finished, how fast, how much total"; modem lights at the top)
try{if(localStorage.getItem("jb-all")==="1")document.getElementById("all").open=true}catch(e){}
function drawOne(s){try{drawGrid()}catch(e){console.log("grid",e)}drawBtns(s);drawNet(s)}
function drawBtns(s){s=s||window.LAST_S||{};const G=window.GAME,e=document.getElementById("onebtn");if(!e)return;
const sh=s.shuffle||[];
e.innerHTML=(G===undefined?`<button disabled>Rocket League: pause jobs</button> <button disabled>Resume jobs</button> <span class="muted small">Game mode state loads.</span>`:G===null?`<button disabled>Rocket League: pause jobs</button> <button disabled>Resume jobs</button> <span class="muted small">Not available: no game_mode script in the config, or the GPU machine gives no answer.</span>`:
`<button ${G.on?"disabled":""} onclick="gameAct('play')">🚀 Rocket League: pause jobs</button> <button ${G.on?"":"disabled"} onclick="gameAct('done')">▶ Resume jobs</button> <span class="pill small ${G.on?"paused":""}">${G.on?"Game mode ON. GPU jobs are paused.":"Game mode off. GPU jobs can run."}</span>`)+
` <button ${sh.length?"":"disabled"} onclick="shuffleAct()" title="${esc(sh.map(x=>x.name).join(" | "))}">🔀 Shuffle staging</button>${sh.length?"":' <span class="muted small">No shuffle steps in the config.</span>'}`}
function drawNet(s){const e=document.getElementById("nethold"),N=(s||{}).net_hold;if(!e)return;if(!N){e.innerHTML="";return}
const b=(m,t)=>`<button onclick="netAct('${m}','${t}')">${t}</button>`;
e.innerHTML=`<b>Network transfers:</b> <span class="pill small ${N.hold?"paused":""}" style="white-space:normal">${esc(N.line)}</span> ${b("1h","Pause 1 hour")} ${b("3h","Pause 3 hours")} ${b("3am","Hold until 3 am")} ${b("resume","Resume now")}`}
function netAct(m,t){if(!confirm(t+"? This acts on the DR copy and the staged 2TB to Tower move. A pause stops them in place. Nothing is lost or deleted."))return;post("/api/net_hold",{mode:m})}
function shuffleAct(){const sh=(window.LAST_S||{}).shuffle||[];if(!confirm("Start each lane that is idle and has work? It starts jobs only. It does not stop or delete anything.\\n\\n"+sh.map(x=>"- "+x.name).join("\\n")))return;post("/api/shuffle")}
// 2026-11-17 (Dan: "too cluttered ... modem at top, three columns, nine cells, one look without scrolling; jobs generic,
// with a bar and an ETA; flags on space and saturation"): one grid, M4RV | MRGPU | Tower, three rows:
// now (modem, gauges, running jobs), left to do (with ETA) + finished, space + flags. Built from the three
// answers the page already fetches (status, compute, ollama); no extra calls.
const HK=["mac","linux","unraid"];
function g9guess(t){t=String(t||"");let pct=null,left=null,m;
if((m=t.match(/\\b(\\d{1,3})%\\s+[\\d.]+[kMG]B\\/s\\s+(\\d+):(\\d\\d):(\\d\\d)/))){pct=+m[1];left=m[2]*3600+m[3]*60+ +m[4]}
else if((m=t.match(/\\b(\\d{1,7}) of (\\d{1,7})\\b/))||((m=t.match(/\\b(\\d{1,7})\\/(\\d{1,7})\\b(?!\\/)/))&&!(+m[1]<=12&&+m[2]<=31))){if(+m[2]>0&&+m[1]<=+m[2])pct=Math.round(100*m[1]/m[2])}
else if((m=t.match(/\\b(\\d{1,3}(?:\\.\\d+)?) ?%/))&&+m[1]<=100&&!/GPU|CPU|RAM|free/i.test(t))pct=Math.round(+m[1]);
return {pct,left}}
function g9key(n){return String(n||"").toLowerCase().replace(/[^a-z0-9]+/g," ").trim().slice(0,32)}
function g9jobs(s,c){const R={},J=[],seen={};((c||{}).recon_jobs||[]).forEach(j=>{R[j.host+"|"+g9key(j.job)]=j});
const add=j=>{const k=j.host+"|"+g9key(j.name);if(seen[k])return;seen[k]=1;J.push(j)};
const PS={};(s.pipelines||[]).forEach(p=>{if(!p.complete)(p.stages||[]).filter(x=>x.of_total&&x.count<p.total-p.failed).forEach(x=>{PS[x.host+"|"+(p.total-p.failed-x.count)]=x})});
(s.lanes||[]).forEach(x=>{if(/RAM available/.test(x.now||""))return;const r=R[x.host+"|"+g9key(x.name)]||{},g=g9guess(x.now),ps=x.left?PS[x.host+"|"+x.left]:null;if(ps){ps.used=1;g.pct=g.pct??ps.pct;g.left=g.left??ps.eta_s??(ps.per_hour>0?Math.round(x.left/ps.per_hour*3600):null)}
add({host:x.host,name:x.name,state:String(x.state||"").split(/[ (]/)[0],full:x.state,now:x.now,goal:r.gain||"",left:x.left,pct:x.pct??r.pct??g.pct,left_s:x.left_s??r.left_s??g.left,basis:r.eta_basis||(ps?"last-hour rate":g.left!=null?"from the job's own last line":""),age:x._age,actions:x.actions||[],el:r.elapsed_s})});
(((s.remote||{}).current)||[]).forEach(x=>add({host:"linux",name:x.label,state:x.stale?"stalled":"working",full:x.stale?"stalled":"working",now:x.stage_name||"",pct:x.pct,left_s:x.est_total_s?Math.max(0,x.est_total_s-x.elapsed_s):null,basis:"past runs of this size",el:x.elapsed_s}));
(s.mac_jobs||[]).forEach(j=>{const p=/^paused|PAUSED|no log updates/.test(j.stage||"");add({host:j.host||"mac",name:j.label,state:p?"paused":"working",full:p?"paused":"working",now:j.stage,pct:j.pct,left_s:j.left_s,basis:"average time per item in this run",el:j.elapsed_s})});
let idle=0;((c||{}).recon_jobs||[]).forEach(j=>{if(j.cpu===0&&j.pct==null&&!j.detail){if(!seen[j.host+"|"+g9key(j.job)])idle++;return}
add({host:j.host,name:j.job,state:"running",full:"running",now:j.detail||(j.mem_mib?`${(j.mem_mib/1024).toFixed(1)} GB GPU memory`:""),goal:j.gain||"",pct:j.pct,left_s:j.left_s,basis:j.eta_basis||"",el:j.elapsed_s})});
(s.progress_jobs||[]).forEach(j=>add({host:j.host,name:j.name,state:j.pct>=100?"done":"working",full:"",now:`${j.count} of ${j.total}`+(j.per_hour?` · ${j.per_hour} per hour`:""),pct:j.pct,left_s:j.eta_s,basis:"last-hour rate",el:null}));
(s.pipelines||[]).forEach(p=>{if(p.complete)return;(p.stages||[]).filter(x=>x.of_total&&!x.used&&x.count<p.total-p.failed).forEach(x=>{const lf=p.total-p.failed-x.count;
add({host:x.host,name:(p.short||p.name)+": "+x.label.split(" (")[0].split(":")[0],state:x.per_hour>0?"working":"waiting",full:x.per_hour>0?"working":"no progress in the last hour",now:`${x.count} of ${p.total}`+(x.per_hour?` · ${x.per_hour} per hour`:""),pct:x.pct,left:lf,left_s:x.eta_s??(x.per_hour>0?Math.round(lf/x.per_hour*3600):null),basis:"last-hour rate",el:null})})});
(s.queues||[]).filter(q=>q.todo).forEach(q=>{const lf=q.total-q.done-(q.too_long||0)-(q.problem||0),run=(s.runners||[]).some(r=>r.queue==q.queue);
add({host:"linux",name:"Queue "+q.queue,state:run?"working":q.in_chain?"waiting":"idle",full:run?"working":q.in_chain?"waiting in chain":"idle, not started",now:`${q.done} of ${q.total}`,pct:Math.round(100*q.done/Math.max(1,q.total)),left:lf,left_s:null,el:null})});
J.idle=idle;return J}
function g9eta(j){if(j.left_s==null)return null;if(j.left_s>14*86400)return null;return j.left_s}
function g9clock(sec){const d=new Date(Date.now()+sec*1000),t=d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"});return sec>20*3600?d.toLocaleDateString([], {weekday:"short"})+" "+t:t}
function g9bar(p,cls){return `<div class="bar jb ${cls||""}"><i style="width:${p==null?100:Math.round(Math.max(2,Math.min(100,p)))}%"></i></div>`}
function g9stat(k,p,v,tip,w,b){const c=p==null?"":p>=(b||93)?"bad":p>=(w||80)?"warn":"";return `<div class="st" title="${esc(tip||"")}"><span class="k">${k}</span>${g9bar(p==null?0:p,c)}<span class="v ${c}">${v}</span></div>`}
function g9flags(s,c,J){const F={mac:[],linux:[],unraid:[]},g=s.remote||{},L=s.local||{},T=s.storage||{},M=(c||{}).mac||{},put=(h,lv,t)=>(F[h]||F.mac).push({lv,t});
if(!g.reachable)put("linux","r","No answer from this machine");if(!T.reachable)put("unraid","r","No answer from this machine");
(s.disks||[]).forEach(d=>{if(d.pct>=85)put(d.host,d.pct>=93?"r":"a",`${d.label} disk ${d.pct}% full, ${(d.avail/1e9).toFixed(0)} GB free`)});
const mf=L.mem_free_pct??M.mem_free_pct;if(mf!=null&&mf<25)put("mac",mf<15?"r":"a",`Memory ${mf}% free`);
if(g.reachable){if(g.gpu_total_mib&&g.gpu_used_mib>.9*g.gpu_total_mib)put("linux","a",`GPU memory ${(g.gpu_used_mib/1024).toFixed(1)} of ${(g.gpu_total_mib/1024).toFixed(0)} GB (out-of-memory risk)`);
if(g.mem_total_mib&&g.mem_avail_mib<.1*g.mem_total_mib)put("linux","r","Memory under 10% free");if(g.gpu_temp>=83)put("linux","a",`GPU ${g.gpu_temp}°C`);if((g.cpu_pct||0)>90)put("linux","a",`CPU ${g.cpu_pct}%`)}
if((L.cpu_pct||0)>90)put("mac","a",`CPU ${L.cpu_pct}%`);
if(T.mem_avail_mib!=null&&T.mem_avail_mib<8192)put("unraid",T.mem_avail_mib<4096?"r":"a",`Memory ${(T.mem_avail_mib/1024).toFixed(1)} GB available (heavy jobs wait under 8)`);
if(T.load1&&T.cpus&&T.load1>T.cpus)put("unraid","a",`Load ${T.load1} over ${T.cpus} threads`);
[["linux",g],["mac",L],["unraid",T]].forEach(([h,x])=>["rx_mbs","tx_mbs"].forEach(k=>{if((x[k]||0)>95)put(h,"a",`Network ${x[k]} MB/s ${k=="rx_mbs"?"in":"out"}, near the 1 GbE limit`)}));
J.forEach(j=>{if(/^(stalled|unreachable|error)/.test(j.state))put(j.host,"r",`${j.name.split(/[:(]/)[0].trim()}: ${j.full}`)});
(s.finished||[]).filter(x=>x.rc).slice(0,2).forEach(x=>put(x.host,"r",`${String(x.label).split(/[:(]/)[0].trim()}: ended with an error (exit ${x.rc})`));
const gp={mac:L.gpu_pct,linux:g.gpu_util,unraid:T.gpu_util};
HK.forEach(h=>{const w=J.filter(j=>j.host===h&&/^(waiting|paused|yielding|low|idle)/.test(j.state)).length,a=J.filter(j=>j.host===h&&/^(working|running)/.test(j.state)).length;
if((gp[h]||0)>=95&&a>=4)put(h,"a",`GPU full with ${a} jobs running (they share it, each goes slower)`);if(w>=4)put(h,"a",`${w} jobs wait on this machine`)});
((s.keepalive||{}).recent||[]).forEach(x=>put(x.host,"a",`${(s.keepalive||{}).name||"4-M.A.N."} restarted at ${x.at}: ${String(x.name).split(" (")[0]}`));
  ((s.keepalive||{}).assigned||[]).forEach(x=>put(x.host,"a",`${(s.keepalive||{}).name||"4-M.A.N."} assigned at ${x.at}: ${String(x.name).split(" (")[0]}`));
if(s.net_hold&&s.net_hold.hold)put("mac","a","Network transfers on hold: "+String(s.net_hold.line).split(" · ")[0].replace(/^HOLD /,""));
if(s.priority)put("linux","a","Priority queue "+s.priority.queue+" holds the other runners");
if(c&&c.game&&c.game.on)put("linux","a","Game mode on: GPU jobs paused");
((c||{}).hints||[]).forEach(t=>put(/Tower|Unraid/i.test(t)?"unraid":/MRGPU|GPU host|Linux/i.test(t)?"linux":"mac","a",t));
return F}
function g9job(j){const act=/^(working|running)/.test(j.state),eta=g9eta(j),p=j.pct,cls=/^(stalled|unreachable|error)/.test(j.state)?"bad":/^(paused|waiting|yielding|low|idle)/.test(j.state)?"warn":p==null?"ind":"";
const right=[p!=null?`<b>${p}%</b>`:"",eta!=null?`~${secs(eta)} left · ${g9clock(eta)}`:(act?(j.el?`${secs(j.el)} so far, no rate yet`:"no rate yet"):esc(j.full||j.state))].filter(Boolean).join(" · ");
const tip=[j.name,j.goal?"Goal: "+j.goal:"",j.now?"Now: "+j.now:"",eta!=null&&j.basis?"ETA basis: "+j.basis:"",j.left_s>14*86400?"No ETA shown: the rate in this run is too slow to trust.":""].filter(Boolean).join("\\n");
return `<div class="job" title="${esc(tip)}"><div class="jn">${esc(j.name)}</div><div class="jr">${g9bar(p,cls)}<span class="je">${right}</span></div>${j.now?`<div class="jw">${esc(j.now)}</div>`:""}${(j.actions||[]).map(a=>`<button class="small" onclick="laneAct(${a.i},${a.k},${esc(JSON.stringify(a.confirm||""))})">${esc(a.label)}</button>`).join(" ")}</div>`}
function g9more(a,n){return a.length>n?`<div class="jw" title="${esc(a.slice(n).map(j=>j.name).join("\\n"))}">+ ${a.length-n} more</div>`:""}
function drawGrid(){const s=window.LAST_S,e=document.getElementById("g9");if(!s||!e)return;const c=window.COMP||{},g=s.remote||{},L=s.local||{},T=s.storage||{},M=c.mac||{},X=c.linux||{};
const J=g9jobs(s,c),F=g9flags(s,c,J),up={mac:true,linux:!!g.reachable,unraid:!!T.reachable},gb=v=>(v/1024).toFixed(v>=10240?0:1);
const mf=L.mem_free_pct??M.mem_free_pct,tcpu=T.cpus?Math.min(100,Math.round(100*T.load1/T.cpus)):null;
const stats={mac:[g9stat("GPU",L.gpu_pct,`${L.gpu_pct??"?"}%`,"Apple GPU in use",101,101),g9stat("CPU",L.cpu_pct,`${L.cpu_pct??"?"}% · load ${L.load1}`,`${L.cpus} cores`,85,95),
 g9stat("RAM",mf==null?null:100-mf,mf==null?"?":`${mf}% free`+(L.mem_total_gb?` of ${L.mem_total_gb} GB`:""),"Shared by CPU and GPU on this Mac"+(L.gpu_mem_gb?`; GPU holds ${L.gpu_mem_gb} GB`:""),75,85)],
linux:g.reachable?[g9stat("GPU",g.gpu_util,`${g.gpu_util}% · ${g.gpu_temp}°C`,"",101,101),g9stat("VRAM",100*g.gpu_used_mib/g.gpu_total_mib,`${gb(g.gpu_used_mib)} of ${gb(g.gpu_total_mib)} GB`,"GPU memory",85,93),
 g9stat("CPU",g.cpu_pct,`${g.cpu_pct??"?"}% · load ${g.load1}`,`${g.cpus} threads`,85,95),g9stat("RAM",100*(g.mem_total_mib-g.mem_avail_mib)/g.mem_total_mib,`${gb(g.mem_avail_mib)} of ${gb(g.mem_total_mib)} GB free`,"",80,90)]:[],
unraid:T.reachable?[g9stat("CPU",tcpu,`load ${T.load1} of ${T.cpus}`,"Load over threads",85,100),
 T.mem_total_mib?g9stat("RAM",100*(T.mem_total_mib-T.mem_avail_mib)/T.mem_total_mib,`${gb(T.mem_avail_mib)} of ${gb(T.mem_total_mib)} GB free`,"Heavy jobs wait under 8 GB available",80,90):"",
 T.gpu_total_mib?g9stat("GPU",T.gpu_util,`${T.gpu_util}% · ${gb(T.gpu_used_mib)} of ${gb(T.gpu_total_mib)} GB`,"P2000",101,101):""]:[]};
const net={mac:[L.rx_mbs,L.tx_mbs],linux:[g.rx_mbs,g.tx_mbs],unraid:[T.rx_mbs,T.tx_mbs]};
const models=h=>{const o=(((window.OLL||{}).hosts)||[]).filter(x=>x.host===h&&x.models&&x.models.length).flatMap(x=>x.models.map(m=>`${m.name} ${m.vram_gb} GB`));return o.length?`<div class="jw" title="Models loaded in Ollama on this machine">Loaded: ${esc(o.join(", "))}</div>`:""};
const row1=h=>{const A=J.filter(j=>j.host===h&&/^(working|running)/.test(j.state)).sort((a,b)=>(b.pct!=null)-(a.pct!=null)),bad=F[h].some(x=>x.lv==="r");
const word=!up[h]?`<b class="bad">no answer</b>`:A.length?`<b class="ok">working</b> · ${A.length} job${A.length==1?"":"s"}`:`<span class="muted">up, no job runs</span>`;
return `<div class="g9c">${up[h]?modem(h,net[h][0],net[h][1],"Network, MB/s"):modem(h,null,null,"not reachable")}<div class="g9h">${hb(h)} ${word}${bad?` <b class="bad">· check flags</b>`:""}</div>${stats[h].join("")}${models(h)}
<div class="g9k">Running now</div>${A.slice(0,4).map(g9job).join("")||`<div class="jw">Nothing runs here now.</div>`}${g9more(A,4)}${h==="mac"&&J.idle?`<div class="jw">${J.idle} helper process${J.idle==1?"":"es"} idle between items</div>`:""}</div>`};
const fin=h=>{const a=[];(s.finished||[]).filter(x=>x.host===h).forEach(x=>a.push([x.ended*1000,x.label,(x.mins?`after ${secs(x.mins*60)}`:"")+(x.last?" · "+x.last:""),x.rc]));
J.filter(j=>j.host===h&&j.state==="done").forEach(j=>a.push([j.age>0?Date.now()-j.age*1000:0,j.name.split(" (")[0],j.now||""]));
(s.pipelines||[]).forEach(p=>(p.stages||[]).filter(x=>x.host===h&&x.of_total&&x.count>=p.total-p.failed).forEach(x=>a.push([0,(p.short||p.name)+": "+x.label.split(" (")[0].split(":")[0],`all ${x.count} done`])));
const ld=s.last_done;if(ld&&ld.host===h)a.push([Date.parse(ld.at.replace(" ","T")),ld.what+" (latest item)",ld.line]);
const seen={};return a.sort((x,y)=>y[0]-x[0]).filter(x=>!seen[g9key(x[1])]&&(seen[g9key(x[1])]=1))};
const when=t=>{if(!t)return"";const d=new Date(t),same=d.toDateString()===new Date().toDateString();return (same?"":d.toLocaleDateString([], {weekday:"short"})+" ")+d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"})};
const row2=h=>{const W=J.filter(j=>j.host===h&&!/^(working|running|done)/.test(j.state)).sort((a,b)=>/^(stalled|unreachable|error)/.test(b.state)-/^(stalled|unreachable|error)/.test(a.state)),A=J.filter(j=>j.host===h&&/^(working|running)/.test(j.state)&&(j.left||g9eta(j)!=null)),D=fin(h);
const tr=j=>{const e=g9eta(j),st=/^(stalled|unreachable|error)/.test(j.state)?"bad":/^(working|running)/.test(j.state)?"ok":/^quiet/.test(j.state)?"muted":"paused";
return `<tr title="${esc(j.name+"\\n"+(j.full||"")+(j.now?"\\n"+j.now:""))}"><td class="${st}">${esc(j.state)}</td><td class="n">${j.left??"–"}</td><td class="n">${e!=null?"~"+secs(e):/^(working|running)/.test(j.state)?"no rate":"–"}</td><td class="nm">${esc(j.name.split(" (")[0])}</td></tr>`};
const rows=[...W,...A];
return `<div class="g9c"><div class="g9k">Left to do</div>${rows.length?`<table class="lt2"><tr><th>State</th><th>Left</th><th>ETA</th><th>Job</th></tr>${rows.slice(0,6).map(tr).join("")}</table>${g9more(rows,6)}`:`<div class="jw">Nothing waits here.</div>`}
<div class="g9k">Finished</div>${D.slice(0,3).map(x=>`<div class="fin" title="${esc(x[1]+"\\n"+x[2])}">${x[3]?`<b class="bad">✗ exit ${x[3]}</b>`:`<span class="ok">✓</span>`} ${esc(x[1])} <span class="muted">${esc(when(x[0]))}</span></div>`).join("")||`<div class="jw">Nothing finished in the last day.</div>`}${g9more(D.map(x=>({name:x[1]})),3)}</div>`};
const row3=h=>{const D=(s.disks||[]).filter(d=>d.host===h),f=F[h];
return `<div class="g9c"><div class="g9k">Space</div><div class="dk">${D.map(d=>g9stat(esc(d.label),d.pct,`${(d.avail/1e9).toFixed(0)} GB free`,`${d.path} · ${(d.size/1e12).toFixed(2)} TB · ${d.pct}% full`,85,93)).join("")||`<div class="jw">No disk listed.</div>`}</div>
<div class="g9k">Flags</div>${f.length?f.map(x=>`<div class="fl ${x.lv}">${x.lv==="r"?"■":"▲"} ${esc(x.t)}</div>`).join(""):`<div class="fin"><span class="ok">✓</span> No flags.</div>`}</div>`};
e.innerHTML=HK.map(row1).join("")+HK.map(row2).join("")+HK.map(row3).join("");drawExtra(s,J);drawFave(s,F)}
function drawExtra(s,J){const e=document.getElementById("g9x");if(!e)return;const H=s.extra_hosts||[];if(!H.length){e.innerHTML="";return}
const gb=v=>(v/1024).toFixed(v>=10240?0:1);
e.innerHTML=H.map(h=>{const A=J.filter(j=>j.host===h.key&&/^(working|running)/.test(j.state)),W=J.filter(j=>j.host===h.key&&!/^(working|running|done)/.test(j.state));
const word=h.reachable==null?`<span class="muted">checking</span>`:!h.reachable?`<b class="bad">no answer</b> <span class="muted">(ssh ${esc(h.target)})</span>`:A.length?`<b class="ok">working</b> · ${A.length} job${A.length==1?"":"s"}`:`<span class="muted">up, no job runs</span>`;
const st=h.reachable?[g9stat("CPU",h.cpus?Math.min(100,Math.round(100*h.load1/h.cpus)):null,`load ${h.load1} of ${h.cpus}`,"Load over threads",85,100),
 h.mem_total_mib?g9stat("RAM",100*(h.mem_total_mib-h.mem_avail_mib)/h.mem_total_mib,`${gb(h.mem_avail_mib)} of ${gb(h.mem_total_mib)} GB free`,"",80,90):"",
 h.temp_c!=null?g9stat("Temp",h.temp_c,`${h.temp_c}°C`,"Hottest sensor",80,90):"",
 h.disk_size?g9stat("Disk /",Math.round(100*(h.disk_size-h.disk_avail)/h.disk_size),`${(h.disk_avail/1e9).toFixed(0)} GB free`,"Root filesystem",85,93):""].join(""):"";
return `<div class="g9c"><div class="g9h"><span class="pill small">🧰 ${esc(h.label)}</span> ${word}${h.at?` <span class="muted small">${esc(h.at)}</span>`:""}</div>${st}
<div class="g9k">Running now</div>${A.slice(0,4).map(g9job).join("")||`<div class="jw">Nothing runs here now.</div>`}${W.length?`<div class="g9k">Waiting / paused</div>`+W.slice(0,3).map(g9job).join(""):""}</div>`}).join("")}
function drawFave(s,F){const e=document.getElementById("fave");if(!e)return;const V=s.fave;if(!V){e.hidden=true;return}e.hidden=false;
const all=[].concat(...HK.map(h=>(F||{})[h]||[])).map(x=>x.t).join(" "),need=/disk|Space/i.test(all)?["storage_score","storage"]:/Memory/i.test(all)?["mem_score","memory"]:/GPU/i.test(all)?["gpu_score","GPU"]:["offload_score","compute"];
const C=V.counts||{},n=v=>v==null?"?":Number(v).toLocaleString(),now=Date.now();
const it=(V.soon||[]).map(x=>({...x,left:(Date.parse(x.end_utc)-now)/1000,sc:x[need[0]]||0})).filter(x=>x.left>0&&x.left<=86400&&(x.sc>0||x.offload_score>0)).sort((a,b)=>(b.sc-a.sc)||(b.offload_score||0)-(a.offload_score||0)||a.left-b.left).slice(0,4);
e.innerHTML=`<b>F.A.V. S.A.V.</b> <span class="muted small">${n(C.active)} active · ${n(C.ending_24h)} end in 24 hours · ${n(C.ending_1h)} end in 1 hour · ${n(C.on_site_now)} on the site list · read ${esc(V.at||"")}</span>
<div class="small" style="margin-top:4px"><b>Ending soon, by ${need[1]} need:</b> ${it.length?it.map(x=>`<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(String(x.title).slice(0,58))}</a> <span class="muted">$${Number(x.current_price||0).toFixed(2)}${x.landed?`, $${Number(x.landed).toFixed(2)} landed`:""} · ${secs(x.left)} · score ${x.sc||x.offload_score}</span>`).join(" &nbsp;|&nbsp; "):`<span class="muted">no scored compute part ends in the next 24 hours</span>`}</div>`}
function drawLanes(s){window.LAST_S=s;try{drawOne(s)}catch(err){console.log("one",err)}try{drawSum(s)}catch(err){console.log("sum",err)}try{drawStaged(s)}catch(err){console.log("staged",err)}const g=s.remote||{},L=s.local||{},T=s.storage||{},f=v=>v==null?"…":v;
const C={mac:[cell("Apple GPU",`${f(L.gpu_pct)}%`,L.gpu_pct,"Metal: mlx-whisper lane, quick triage"),cell("CPU",`${f(L.cpu_pct)}%`,L.cpu_pct),cell("Load",`${f(L.load1)} / ${f(L.cpus)}`,L.cpus?100*L.load1/L.cpus:null)],
 linux:g.reachable?[cell("GPU",`${g.gpu_util}%`,g.gpu_util),cell("VRAM",`${(g.gpu_used_mib/1024).toFixed(1)} / ${(g.gpu_total_mib/1024).toFixed(0)} GB`,100*g.gpu_used_mib/g.gpu_total_mib),cell("CPU",`${f(g.cpu_pct)}%`,g.cpu_pct),cell("RAM",`${((g.mem_total_mib-g.mem_avail_mib)/1024).toFixed(0)} / ${(g.mem_total_mib/1024).toFixed(0)} GB`,100*(g.mem_total_mib-g.mem_avail_mib)/g.mem_total_mib),cell("Temp",`${f(g.gpu_temp)}°C`,null)]:[cell("State","not reachable",null)],
 unraid:T.reachable?[cell("Load",`${f(T.load1)} / ${f(T.cpus)}`,T.cpus?100*T.load1/T.cpus:null)]:[cell("State","not reachable",null)]};
const M={mac:modem("mac",L.rx_mbs,L.tx_mbs,"This computer's network, MB/s"),linux:g.reachable?modem("linux",g.rx_mbs,g.tx_mbs,"GPU host network, MB/s"):"",unraid:T.reachable?modem("unraid",T.rx_mbs,T.tx_mbs,(T.nic||"Network")+": shared 1 GbE, MB/s"):""};
const jobs=h=>(s.mac_jobs||[]).filter(j=>(j.host||"mac")===h).map(j=>j.label.split(/[:(]/)[0].trim()),cur=(g.current||[]).length;
document.getElementById("lanes").innerHTML=["mac","linux","unraid"].map(h=>{const st=(s.lanes||[]).filter(x=>x.host===h),J=jobs(h);
 return `<div class="lane"><h3>${hb(h)} <span class="muted small">${esc((HOST[h]||["",""])[1].split(" · ").slice(1).join(" · "))}</span></h3>${M[h]}${gpuline(h)}<div class="cells">${C[h].join("")}${(s.disks||[]).filter(d=>d.host===h).map(d=>cell(esc(d.label),`${(d.avail/1e9).toFixed(0)} GB free · ${d.pct}%`,d.pct,`${d.path}: ${(d.avail/1e9).toFixed(0)} of ${(d.size/1e9).toFixed(0)} GB free`)).join("")}</div>
 ${st.map(x=>`<div class="stream"><span class="pill small s-${esc(x.state.split(" ")[0])}">${esc(x.state)}</span> <b class="small">${esc(x.name)}</b><div class="small muted now detail">${esc(x.now)}</div>${(x.extra||[]).map(e=>`<div class="small muted detail">${esc(e)}</div>`).join("")}${(x.actions||[]).map(a=>`<button class="small" onclick="laneAct(${a.i},${a.k},${esc(JSON.stringify(a.confirm))})">${esc(a.label)}</button>`).join(" ")}</div>`).join("")}
 ${J.length||(h==="linux"&&cur)?`<div class="stream small"><b>${J.length+(h==="linux"?cur:0)} job${J.length+(h==="linux"?cur:0)==1?"":"s"}:</b> ${[...J,...(h==="linux"&&cur?[`${cur} speaker-pass item${cur==1?"":"s"}`]:[])].map(esc).join(" · ")}</div>`:""}</div>`}).join("");
const P=s.pipelines||[],pe=document.getElementById("pipes");pe.hidden=!P.length;
pe.innerHTML=P.map(p=>p.complete?`<b>2. Progress: ${esc(p.name)}</b><div class="small"><span class="pill small s-done">✓ done</span> All ${p.total-p.failed} of ${p.total} through every step (${p.stages.filter(x=>x.of_total).map(x=>esc(x.label.split(" (")[0])).join(", ")}).${p.failed?` <span class="muted">${p.failed} ${esc(p.failed_note)}.</span>`:""}</div>`:`<b>2. Progress: ${esc(p.name)}</b> <span class="muted small">${p.total!=null?p.total+" in queue":""}${p.note?" · "+esc(p.note):""}</span><table class="pipe">${p.stages.map(x=>`<tr><td>${hb(x.host)}</td><td class="lbl">${esc(x.label)}</td><td><b>${x.count??"?"}</b>${x.of_total?` / ${p.total}`:""}</td><td>${x.pct!=null?ubar(x.pct,20)+` ${x.pct}%`:""}</td><td class="small">${x.per_hour!=null?`${x.per_hour} in the last hour`:""}</td><td class="small muted">${x.eta_s?`~${secs(x.eta_s)} left at this rate`:x.of_total&&x.per_hour===0?'<span class="paused">none in the last hour</span>':""}</td></tr>`).join("")}</table>`).join("<div style='height:8px'></div>");
const A=s.archive||{windows:[]};document.getElementById("qnote").textContent=`Click a row to see its purpose and expected gain. ${QALL?"All queues":"Latest 5"} of ${s.queues.length}.`;
document.getElementById("arch").innerHTML=A.windows.length?`<span class="muted">Older queues (archive):</span> `+A.windows.slice(-3).map(w=>`<a href="/archive?from=${w.from}">${w.from} to ${w.to}</a> <span class="muted">(${w.n})</span>`).join(" · "):"";{const I=s.lanes_idle||[];if(I.length)document.getElementById("arch").innerHTML+=`<div class="muted small" style="margin-top:4px">Finished over 1 hour ago, cleared from the lanes (${I.length}): ${I.map(x=>esc(x.name.split(/[:(]/)[0].trim())).join(" · ")}</div>`}}
async function laneAct(i,k,msg){if(msg&&!confirm(msg))return;post("/api/lane_action",{i,k})}
function drawStaged(s){const e=document.getElementById("staged");if(!e)return;const S=s.staged||[],open=S.filter(x=>x.state!=="done");
e.innerHTML=`<b>2a. Still to do</b> <span class="muted small">${open.length} open · ${S.length-open.length} done · <a href="/reviews">Reviews and red flags →</a> · <a href="/pape">P.A.P.E. scans →</a> · <a href="/temps">Temps vs. big jobs →</a></span><table class="small">${S.map(x=>`<tr><td><span class="pill small s-${x.state==="done"?"done":"waiting"}">${x.state==="done"?"✓ done":esc(x.who)}</span></td><td>${x.url?`<a href="${esc(x.url)}" target="_blank"><b>👀 ${esc(x.name)}</b></a>`:`<b>${esc(x.name)}</b>`}${x.now?`<div class="muted">${esc(x.now)}</div>`:""}</td><td class="muted">${esc(x.why)}</td></tr>`).join("")}</table>`;
const P=s.phones||[],f=n=>Number(n||0).toLocaleString(),ps=document.getElementById("phones");
if(ps)ps.innerHTML=P.length?`<b>Saved from phones</b> (all pulls, counts only): `+P.map(p=>`${esc(p.name)} <span title="${esc(p.serial)}">·${esc(p.serial.slice(-4))}</span>: ${f(p.pulls)} pulls, last ${esc(p.last)} · ${f(p.texts)} texts · ${f(p.mms)} picture msgs · ${f(p.calls)} calls · ${f(p.pictures)} pictures · ${f(p.videos)} videos · ${f(p.recordings)} recordings${p.tasks?` · ${f(p.tasks)} task files`:""} · ${f(p.files)} files`).join("<br>"):"Phone totals: counting…"}
async function load(){const s=await (await fetch("/api/status")).json();try{drawLanes(s)}catch(e){console.log("lanes",e)}
document.getElementById("t").textContent=s.time+(s.dry_run?"  (DRY RUN: buttons only show what they would do)":"");
document.getElementById("pri").innerHTML=s.priority?`<section style="border-color:var(--warn)"><b class="paused">⇧ Priority: ${esc(s.priority.queue)}</b> since ${esc(s.priority.since)} · runner ${s.priority.pid} · ${s.priority.held.length} other runner(s) held until it ends <button onclick="post('/api/endpriority')">End priority</button></section>`:"";
document.getElementById("rep").innerHTML=s.reports.length?`<details><summary>Reports (${s.reports.length})</summary>`+s.reports.map((n,i)=>{const f=(s.report_fresh||[])[i]||{led:"grey",note:""},c={green:"#1fb35a",yellow:"#e6b000",red:"#e03b3b",grey:"#9aa0a8"}[f.led];return `<a href="/report/${i}" target="_blank" title="${esc(f.led+': '+(f.note||'')+(f.newer&&f.newer.length?' · '+f.newer.map(x=>x.source+' '+x.at).join(', '):''))}"><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${c};box-shadow:0 0 5px ${c};margin-right:4px"></span>${esc(n)}</a>`}).join(" · ")+"</details>":"";
const g=s.remote,L=s.local;
document.getElementById("gpu").innerHTML=g.reachable?`<div class="stats">
<div><div class="muted small">${hb('linux')} GPU memory</div><div class="big">${g.gpu_used_mib} / ${g.gpu_total_mib} MiB</div>${bar(100*g.gpu_used_mib/g.gpu_total_mib)}</div>
<div><div class="muted small">GPU busy · temp</div><div class="big">${g.gpu_util}% · ${g.gpu_temp}°C</div>${bar(g.gpu_util)}</div>
<div><div class="muted small">GPU host CPU</div><div class="big">${g.cpu_pct??"?"}% · load ${g.load1} / ${g.cpus}</div>${bar(g.cpu_pct)}</div>
<div><div class="muted small">GPU host memory</div><div class="big">${((g.mem_total_mib-g.mem_avail_mib)/1024).toFixed(1)} / ${(g.mem_total_mib/1024).toFixed(0)} GiB</div>${bar(100*(g.mem_total_mib-g.mem_avail_mib)/g.mem_total_mib)}</div>
<div><div class="muted small">GPU host network</div><div class="big">${g.rx_mbs??"…"} ↓ · ${g.tx_mbs??"…"} ↑ MB/s</div>${bar(100*Math.max(g.rx_mbs||0,g.tx_mbs||0)/117)}</div>
<div><div class="muted small">${hb('mac')} cutting + quick triage</div><div class="big">GPU ${L.gpu_pct??"?"}% · CPU ${L.cpu_pct}%</div>${bar(L.gpu_pct)}${bar(L.cpu_pct)}<div class="small muted">Apple GPU (Metal) runs quick triage · GPU memory ${L.gpu_mem_gb??"?"} GB · load ${L.load1} / ${L.cpus}</div><div class="small muted">${L.rx_mbs??"…"} ↓ · ${L.tx_mbs??"…"} ↑ MB/s · ${L.triage_10min} triaged in 10 min</div>${(()=>{const u=L.gpu_users||{};const m=(u.models||[]).map(x=>`${esc(x.name)} (${x.vram_gb} GB)`).join(", ");const p=(u.procs||[]).map(x=>`${esc(x.label)} · CPU ${x.cpu_pct}%`).join("<br>");const j=(u.jobs||[]).map(x=>esc(x)).join("<br>");return (m||p||j)?`<div class="small" style="margin-top:4px"><b>Using the Mac GPU now:</b>${j?`<br><b>Jobs on the Mac:</b><br>${j}`:((L.gpu_pct||0)>=50?`<br><span style="color:#c60">No announced Mac job: the processes below explain the load</span>`:"")}${m?`<br>Models loaded: ${m}`:""}${p?`<br>${p}`:""}</div>`:`<div class="small muted">Mac GPU: no known GPU job running</div>`})()}</div>
<div><div class="muted small">${hb('unraid')} ${esc(s.storage.nic||"NIC")} (shared 1 GbE)</div><div class="big">${s.storage.reachable?`${s.storage.rx_mbs??"…"} ↓ · ${s.storage.tx_mbs??"…"} ↑ MB/s`:"not reachable"}</div>${bar(100*Math.max(s.storage.rx_mbs||0,s.storage.tx_mbs||0)/117)}<div class="small muted">load ${s.storage.load1??"?"} / ${s.storage.cpus??"?"}</div></div>
<div><div class="muted small">State</div><div class="big"><span class="pill ${g.paused?"paused":""}">${g.paused?"PAUSED":"running"}</span> ${g.workers} item${g.workers==1?"":"s"} processing${(g.resident_workers||[]).length?` · ${g.resident_workers.length} resident worker${g.resident_workers.length==1?"":"s"} (models loaded)${(g.spool_queued||[]).length?` · ${g.spool_queued.length} waiting`:""}`:""}</div>
<button onclick="post('/api/pause')">Pause all</button> <button onclick="post('/api/resume')">Resume all</button></div></div>
${(s.saturation||[]).length?`<div class="bad small"><b>Saturation:</b> ${s.saturation.map(esc).join(" · ")}</div>`:`<div class="small muted">No host near a limit (GPU memory, RAM, CPU, 1 GbE links).</div>`}${s.cleared?`<div class="small">${esc(s.cleared)}</div>`:""}<div class="muted small">Speed: ${s.speed?`${(1/s.speed).toFixed(1)}× real time (median of recent items)`:"not enough history yet"}${s.est_model?(s.est_model.per_audio_min_s?` · estimate per item: ${s.est_model.fixed_s}s fixed + ${s.est_model.per_audio_min_s}s per audio minute (fit on ${s.est_model.n} recent items)`:` · estimate per item: average ${s.est_model.fixed_s}s (last ${s.est_model.n} items)`):""}</div>`:`<b class="bad">GPU host not reachable over ssh</b>`;
CUR=(g.current||[]);MAC=(s.mac_jobs||[]);GH=g.reachable?g:null;MACN=(L||{}).cpus||10;T0=Date.now();drawCur();document.body.classList.toggle("moving",CUR.some(c=>!c.stale&&c.stage>0)||MAC.length>0);const cur=[];if(0)document.getElementById("cur").innerHTML=cur.length?"<tr><th>Item</th><th>Queue</th><th>Audio</th><th>Running</th><th>Est. progress</th></tr>"+cur.map(c=>`<tr><td>${esc(c.label)}</td><td>${esc(c.queue)}</td><td>${mins(c.audio_s)}</td><td>${mins(c.elapsed_s)}</td><td>${c.stale?'<span class="pill paused">stale leftover (not running)</span>':c.pct!=null?bar(c.pct)+`<span class="small muted">${c.pct}% of ~${mins(c.est_total_s)}</span>`:'<span class="muted small">estimating…</span>'}</td></tr>`).join(""):"<tr><td class=muted>nothing staged on the GPU right now</td></tr>";
document.getElementById("q").innerHTML="<tr><th>Queue</th><th>Done</th><th></th><th>Created</th><th>Last finished</th><th></th></tr>"+(QALL?s.queues:s.queues.slice(0,5)).map(q=>{const p=q.total?Math.round(100*q.done/q.total):0;const run=s.runners.some(r=>r.queue==q.queue);
const rs=s.runners.filter(r=>r.queue==q.queue),left=q.total-q.done-(q.too_long||0)-(q.problem||0),qn=esc(q.queue);
const ctl=r=>`<button onclick="event.stopPropagation();post('/api/${r.paused?"release":"hold"}',{pid:${r.pid}})">${r.paused?"Resume":"Pause"}</button> <button onclick="event.stopPropagation();if(confirm('Stop ${qn} runner ${r.pid}? The item already on the GPU finishes.'))post('/api/stop',{pid:${r.pid}})">Stop</button>`;
const st=rs.map(r=>`<div style="margin:2px 0"><span class="pill ${r.paused?"paused":""}">${r.paused?"paused":"running"}${r.from_end?" · from end":""}</span> ${hb('mac')}→${hb('linux')} ${ctl(r)}</div>${r.cpu!=null?useBars(r,MACN):""}`).join("");
const can=left>0&&!rs.some(r=>r.from_end),fromEnd=rs.length||q.in_chain;
const btn=can?`<button onclick="event.stopPropagation();if(confirm('${fromEnd?(rs.length?`Start a second ${qn} runner from the END of the list? (the other one works from the front)`:`Start ${qn} now? It works from the end of the list; when the chain reaches ${qn} it works from the front, and they meet in the middle.`):`Start ${qn}?`}'))post('/api/start',{queue:'${qn}'})">${rs.length?"Start from end":q.in_chain?"Start now":"Start"}</button>`:"";
const rate=q.span_s>0?`${(q.done/(q.span_s/3600)).toFixed(1)}/h`:"";
const summ=q.done?`<div class="small muted">${esc(q.first_done)} → ${esc(q.last_done)}${q.span_s?` · ${mins(q.span_s)} · ${rate}`:""}</div>`:"";
const fin=!rs.length&&q.done>=q.total?'<span class="pill">✓ complete</span>'+summ
 :!rs.length&&left<=0&&q.done<q.total?`<span class="pill">✓ complete</span><div class="small muted">${q.done} done · ${q.too_long} too long → excerpt route${q.problem?` · ${q.problem} problem file(s), not re-queued`:""}${q.pending_pieces?` (${q.pending_pieces} pieces still queued)`:""}</div>`+summ.replace('<div class="small muted">','<div class="small muted">')
 :!rs.length&&!q.in_chain&&left>0?`<span class="pill muted">idle · ${left} left</span> `:"";
const pri=(q.in_chain||!rs.length)&&left>0&&!s.priority?` <button title="Run this queue now and hold the other runners until it ends" onclick="event.stopPropagation();if(confirm('Give ${qn} priority? It starts now; every other runner pauses after its current item and resumes when ${qn} finishes.'))post('/api/priority',{queue:'${qn}'})">⇧ Priority</button>`:"";
const act=fin+st+pri+(q.in_chain&&!rs.length?'<span class="pill muted">waiting in chain</span> ':"")+btn+(q.too_long&&left>0?`<div class="small muted">${q.too_long} too long (excerpt route)${q.pending_pieces?` · ${q.pending_pieces} pieces still queued in chunk queues`:""}</div>`:"")+(q.via_chunks?`<div class="small muted">${q.via_chunks} long recording${q.via_chunks==1?"":"s"} covered by 15-min pieces (processed or silent)</div>`:"");
const head=q.todo!==s.queues[0].todo&&q===s.queues.find(x=>!x.todo)?`<tr><td colspan="6" class="muted small" style="padding-top:12px"><b>Finished</b> · latest first</td></tr>`:q===s.queues[0]&&q.todo?`<tr><td colspan="6" class="muted small"><b>To do</b></td></tr>`:"";
return head+`<tr class="${q.flag?"flag":""}" onclick="const d=this.nextElementSibling;d.hidden=!d.hidden" style="cursor:pointer"><td><b>${esc(q.queue)}</b> ${q.flag?`<span class="pill flagpill small">⚖ ${esc(s.flag_label)}${q.flag_party?" · "+esc(q.flag_party):""}</span>`:""}</td><td>${q.done} / ${q.total}</td><td>${bar(p)}</td><td class="muted">${q.created}</td><td class="muted">${q.last_done}</td><td>${act}</td></tr>
<tr hidden><td></td><td colspan="5" class="small">${q.purpose?`<b>Purpose:</b> ${esc(q.purpose)}<br>`:""}${q.source?`<b>Source:</b> ${esc(q.source)}<br>`:""}${q.gain?`<b>Expected gain:</b> ${esc(q.gain)}<br>`:""}${q.outputs?`<b>Outputs:</b> ${esc(q.outputs)}<br>`:""}${q.flag?`<b class="paused">⚖ ${esc(s.flag_label)}${q.flag_party?" ("+esc(q.flag_party)+")":""}:</b> ${esc(q.flag)}`:""}${!(q.purpose||q.gain)?'<span class="muted">no notes for this queue</span>':""}</td></tr>`}).join("");
const C=s.coverage;document.getElementById("cov").innerHTML=C?`<b>Coverage</b> <button class="small" onclick="CALL=!CALL;load()">${CALL?"Show latest 15 pulls":"Show all "+C.pulls.length+" pulls"}</button> <span class="muted small">(every audio file in every phone pull, by hash · watching ${C.manifests} pull manifests · last change ${esc(C.changed)})</span>
<div class="small" style="margin:4px 0">${C.audio} recordings · <b class="${C.uncovered?"bad":""}">${C.uncovered} not in any queue or result</b> · ${C.plain} plain transcript only · ${C.not_in_catalog} not in the catalog
${C.uncovered?` <button onclick="if(confirm('Write the ${C.uncovered} uncovered recordings to a new queue? Nothing starts until you press Start.'))post('/api/queue_uncovered')">Queue ${C.uncovered} uncovered</button>`:""}
${C.not_in_catalog?` <button onclick="if(confirm('Add ${C.not_in_catalog} rows to the catalog? A backup is made first; existing rows are not changed.'))post('/api/catalog_append')">Add ${C.not_in_catalog} to catalog</button>`:""}</div>
<table><tr><th>Pull</th><th>Audio</th><th>Done</th><th>Plain only</th><th>Queued</th><th>Not covered</th><th>Not in catalog</th><th>Ignored</th></tr>${(CALL?C.pulls:[...C.pulls].sort((a,b)=>a.pull<b.pull?1:-1).slice(0,15)).map(r=>`<tr><td>${esc(r.pull)}</td><td>${r.audio}</td><td>${r.done}</td><td class="muted">${r.plain}</td><td>${r.queued}</td><td class="${r.uncovered?"bad":""}">${r.uncovered}</td><td>${r.not_in_catalog}</td><td class="muted">${r.ignored}</td></tr>`).join("")}</table>
<div class="small muted">Ignored: temp files, app/system sounds, and other copies of catalogued files. Done = a fine-comb result or all 15-min pieces processed. Plain only = an earlier plain transcript in the catalog, no fine-comb yet.</div>`:"";
document.getElementById("fin").innerHTML="<tr><th>Item</th><th>Queue</th><th>Finished</th></tr>"+s.recent.slice(0,5).map(f=>`<tr><td>${esc(f.label)}</td><td>${esc(f.queue)}</td><td>${f.finished}</td></tr>`).join("");
document.getElementById("r").innerHTML="<tr><th>PID</th><th>Host</th><th>Script</th><th>Queue</th><th>Running for</th><th></th></tr>"+(s.runners.map(r=>`<tr><td>${r.pid}</td><td>${hb('mac')} → ${hb('linux')}</td><td>${esc(r.script)}</td><td>${esc(r.queue||"(chain)")}${r.from_end?' <span class="small muted">from end</span>':""}</td><td>${esc(r.elapsed)}</td><td>${r.paused?'<span class="pill paused">paused</span> ':""}<button onclick="post('/api/${r.paused?"release":"hold"}',{pid:${r.pid}})">${r.paused?"Resume":"Pause"}</button> <button onclick="if(confirm('Stop runner ${r.pid}? The item already on the GPU finishes; no new items start.'))post('/api/stop',{pid:${r.pid}})">Stop</button></td></tr>`).join("")||"<tr><td class=muted>none</td></tr>");
document.getElementById("l").innerHTML=Object.entries(s.logs).map(([f,L])=>`<div class="muted">${esc(f)}</div><pre>${esc(L.join("\\n"))||"(nothing yet)"}</pre>`).join("");}
try{const M=document.getElementById("more");M.open=localStorage.getItem("jb-more")==="1";M.addEventListener("toggle",()=>{try{localStorage.setItem("jb-more",M.open?"1":"0")}catch(e){}})}catch(e){}
async function jq(){try{const t=await (await fetch("/api/jobs_truth")).json();const J=t.jobs||[];
const st=j=>/paused|cancel|frozen/.test(j.state)?"paused":j.state=="stale"?"bad":"";
const nf=v=>v==null?"":(+v).toLocaleString(undefined,{maximumFractionDigits:v<10?2:0});
const met=j=>{const m=j.meter;if(!m)return '<span class="muted">–</span>';const r=m.rate==null?'<span class="muted">no rate yet</span>':m.rate==0?'<span class="muted">0 now</span>':`<b>${nf(m.rate)}</b> ${esc(m.unit||"/h")}`;
return `${m.total?`${nf(m.done)} / ${nf(m.total)} (${m.pct}%)<br>`:""}${r}${m.rtf?` · RTF ${m.rtf}`:""}${m.rtf_x?` · ${m.rtf_x}x realtime`:""}${m.eta_clock?`<br>ETA <b>${esc(m.eta_clock)}</b> <span class="muted">(${esc(m.eta_txt)})</span>`:""}${m.src?`<br><span class="muted">${esc(m.src)}</span>`:""}${m.note?`<br><span class="muted">${esc(m.note)}</span>`:""}`};
const off=j=>(j.offload||[]).length?`<div class="muted" style="margin-top:2px">Offload: ${j.offload.map(o=>`${esc(o.host)} ${esc(o.how)}${o.speed?" "+esc(o.speed):""} (${esc(o.why||"")}: <b style="color:${o.ok?"var(--ok)":"var(--warn)"}">${o.ok?"yes":o.ok===false?"no":"?"}</b>)${o.script?` <code>${esc(o.script)}</code>`:""}`).join(" · ")}</div>`:"";
const since=j=>j.since?new Date(j.since*1000).toLocaleString([], {month:"numeric",day:"numeric",hour:"numeric",minute:"2-digit"}):"";
const b=(j,a,l,t)=>`<button title="${t||""}" onclick="jqAct(${j.pid},'${a}',${JSON.stringify(j.label).replace(/"/g,"&quot;")},${j.requeue_ok?1:0})">${l}</button>`;
document.getElementById("jq").innerHTML=`<b>Job queue</b> <span class="muted small">every announced job, in priority order. Order sets which re-queued job starts first; Resume / Pause / Re-queue act on one job only.</span>
${J.some(j=>/stale|frozen/.test(j.state))?` <button onclick="jqRecheck(0)" title="Re-read every stale job now (pid, children, log, notice), no cache">Recheck all stale</button>`:""}
<table class="small" style="width:100%;margin-top:4px"><tr><th>#</th><th>Job</th><th>Host</th><th>State</th><th>Rate / ETA</th><th>Why / since</th><th>Order</th><th></th></tr>`+
J.map((j,i)=>`<tr><td>${j.rank||"–"}</td><td>${esc(j.label)}${off(j)}</td><td>${esc(j.host)}</td><td><span class="pill ${st(j)}">${esc(j.state)}</span>${j.held_mb?` <span class="muted">holds ${(j.held_mb/1024).toFixed(1)} GB</span>`:""}${j.frozen?`<div class="muted">${esc(j.frozen)}</div>`:""}${/stale|frozen/.test(j.state)?`<div><button onclick="jqRecheck(${j.pid})" title="Re-read pid, children, log and notice now">Recheck</button></div>`:""}</td>
<td style="min-width:11em">${met(j)}</td>
<td class="muted">${esc((j.reason||"").slice(0,140))}${j.since?" · since "+since(j):""}${j.ready?" · <b>ready</b>":""}</td>
<td style="white-space:nowrap">${b(j,"top","⇈","Top of the queue")}${b(j,"up","▲","Higher priority")}${b(j,"down","▼","Lower priority")}${b(j,"bottom","⇊","Bottom of the queue")}</td>
<td style="white-space:nowrap">${/paused/.test(j.state)?b(j,"resume","Resume"):""}${j.state=="running"||j.state=="stale"?b(j,"pause","Pause"):""}${/cancel/.test(j.state)?"":b(j,"requeue","Re-queue","Cancel it now (memory and GPU come back) and start it again when its turn and test come")}</td></tr>`).join("")+
`</table>${(t.notes||[]).length?`<div class="small muted">${t.notes.map(esc).join(" · ")}</div>`:""}`;}catch(e){document.getElementById("jq").innerHTML="<b>Job queue</b> <span class='bad small'>could not read /api/jobs_truth</span>"}}
async function jqPost(u,b){const r=await fetch(u,{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(b)});if(r.status===403){location.reload();return {}}return r.json()}
async function jqRecheck(pid){const t=await jqPost("/api/job_recheck",{pid});if(t.error){alert(t.error);return}
const R=t.rows||[];if(!R.length){alert("No stale jobs right now.");jq();return}
for(const r of R){if(!r.alive){alert("pid "+r.pid+": "+r.msg);continue}
if(!r.work_gone){if(pid)alert((r.label||"")+"\\n"+r.msg+(r.frozen?"\\n"+r.frozen:""));continue}
if(r.requeue_ok&&confirm((r.label||"")+"\\n"+r.msg+"\\n\\nRe-queue it? It is cancelled and starts again when its turn and test come (it skips finished items).")){const x=await jqPost("/api/job_act",{pid:r.pid,act:"requeue"});if(x.error)alert(x.error);continue}
if(confirm((r.label||"")+"\\n"+r.msg+"\\n\\nMark it finished? The notice is removed and a finished line written; no process is killed.")){const x=await jqPost("/api/job_finish",{pid:r.pid});if(x.error)alert(x.error)}}
if(!pid){const live=R.filter(r=>r.alive&&!r.work_gone).length;if(live)alert(live+" stale job(s) still have their work process running: "+R.filter(r=>r.alive&&!r.work_gone).map(r=>r.label.slice(0,50)+" ("+r.msg.slice(0,60)+")").join("\\n"))}
jq()}
async function jqAct(pid,act,label,safe){
if(act=="resume"&&!confirm("Resume: "+label+"?"))return;
if(act=="pause"&&!confirm("Pause: "+label+"? (a pause keeps its memory; Re-queue frees it)"))return;
let force=false;if(act=="requeue"){if(!confirm("Re-queue: "+label+"?\\nIt is cancelled now and starts again when its turn comes."+(safe?"":"\\n\\nThis job was NOT started as safe to restart: it may redo finished work."))) return;force=!safe;}
const r=await fetch("/api/job_act",{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify({pid,act,force})});if(r.status===403){location.reload();return}const j=await r.json();if(j.error)alert(j.error);jq();}
load();setInterval(load,15000);setInterval(drawCur,1000);jq();setInterval(jq,30000);
function gheat(p){return p==null?"var(--line)":p<34?"#3ddc97":p<67?"#f0b429":"#ff5d5d"}
function gspark(h){const b="▁▂▃▄▅▆▇█",v=(h||[]).filter(x=>x!=null);if(!v.length)return"";return v.slice(-24).map(x=>b[Math.min(7,Math.floor(x/12.5))]).join("")}
function gesc(x){return String(x==null?"":x).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
async function gpus(){try{const g=await (await fetch("/api/gpus")).json();const el=document.getElementById("gpus");if(!el)return;
const na=(c,k)=>`<span class="gna" title="${gesc((c.na||{})[k]||"not readable")}">—</span>`;
const cards=(g.cards||[]).map(c=>{const v=(c.hist||[]).filter(x=>x!=null),avg=v.length?Math.round(v.reduce((a,b)=>a+b,0)/v.length):null,mx=v.length?Math.round(Math.max(...v)):null;
const memp=c.mem_used_gb!=null&&c.mem_total_gb?100*c.mem_used_gb/c.mem_total_gb:null;
const t=c.temp_c!=null?`<span style="color:${c.temp_c>=85?"#ff5d5d":c.temp_c>=75?"#f0b429":"inherit"}">${Math.round(c.temp_c)}°C${c.temp_is_pkg?" pkg":""}</span>`:na(c,"temp");
const pw=c.power_w!=null?`${c.power_w}${c.power_max_w?"/"+Math.round(c.power_max_w):""} W`:na(c,"power");
const use=c.util!=null?`<div class="gbar"><i style="width:${c.util}%;background:${gheat(c.util)}"></i></div><span>${Math.round(c.util)}% <span class="gspark">${gspark(c.hist)}</span></span>`:`<div class="gbar"></div><span>${na(c,"util")}</span>`;
const mem=memp!=null?`<div class="gbar"><i style="width:${memp}%;background:${gheat(memp)}"></i></div><span>${c.mem_used_gb}/${c.mem_total_gb} GB</span>`
 :`<span class="gna small" style="grid-column:2/4">${c.mem_used_gb!=null?c.mem_used_gb+" GB in use · ":""}${gesc((c.na||{}).mem||"")}</span>`;
const fq=c.freq_mhz!=null?` · ${Math.round(c.freq_mhz)}${c.freq_max_mhz?"/"+Math.round(c.freq_max_mhz):""} MHz`:"";
const pr=(c.procs||[]).slice(0,4).map(p=>gesc(p.label)+(p.mem_gb!=null?" "+p.mem_gb+" GB":"")).join(" · ");
return `<div class="gcard ${gesc(c.vendor)}"><div class="ghd"><span><b>${gesc(c.name)}</b><span class="muted ghost">${gesc(c.host)}${c.src?" · "+gesc(c.src):""}</span></span><span>${t} · ${pw}</span></div>
<div class="grow"><span class="muted">use</span>${use}</div><div class="grow"><span class="muted">mem</span>${mem}</div>
<div class="gproc">${avg!=null?`avg ${avg}% · max ${mx}% (last ${v.length*10}s)`:""}${fq}${(c.na||{}).util&&c.util!=null?" · "+gesc(c.na.util):""}${pr?"<br>"+pr:""}</div></div>`}).join("");
const hs=(g.hosts||[]).map(h=>`${h.ok?"🟢":"🔴"} ${gesc(h.label)}`).join(" · ");
el.innerHTML=`<b>GPU now</b> <span class="muted small">every GPU on every machine, any brand · ${hs} · ${gesc(g.at||"warming up")} · — = not readable without sudo or not exposed (hover)</span><div class="gcards">${cards||'<div class="muted small">first sample in about 10 s</div>'}</div>`}catch(e){console.log("gpus",e)}}
gpus();setInterval(gpus,10000);
async function comp(){try{const c=await (await fetch("/api/compute")).json();
const k={"recon":"🟢 recon","other-heavy":"🟠 other (heavy)","other":"⚪ other"};
const row=(x,m)=>`<tr><td>${k[x.kind]||x.kind}</td><td>${m}</td><td class="small brk">${esc(x.cmd)}</td></tr>`;
const L=c.linux||{},M=c.mac||{};window.GAME=c.game||null;window.COMP=c;try{ext(c)}catch(e){}try{drawGrid()}catch(e){}try{drawBtns()}catch(e){}
document.getElementById("comp").innerHTML=`<b>Compute users</b> <span class="muted small">(${esc(c.time||"")} · who is using GPU/CPU on each host; hints only, nothing is stopped automatically)</span>
${c.game?`<div style="margin:.4em 0"><span class="pill">🚀 ${esc(c.game.label)}: <b>${c.game.on?"ON (jobs paused)":"off (jobs running)"}</b> · Steam ${c.game.steam?"open":"closed"} · GPU runner ${c.game.runner?"up":"stopped"} ${c.game.on?`<button onclick="gameAct('done')">I'm done: close Steam + resume jobs</button>`:`<button onclick="gameAct('play')">Play: pause jobs + open Steam</button>`}</span></div>`:""}
${(c.hints||[]).length?`<div style="margin:.4em 0;color:var(--warn)">${c.hints.map(h=>"⚠ "+esc(h)).join("<br>")}</div>`:`<div class="muted small">No outside jobs competing with recon right now.</div>`}
${(c.actions||[]).length?`<div style="margin:.4em 0">${c.actions.map(a=>`<span class="pill">${hb(a.host)} ${esc(a.label)} <button onclick="procAct('${a.id}','close','${esc(a.label)}')">Close</button> <button onclick="procAct('${a.id}','kill','${esc(a.label)}')">Kill</button></span>`).join(" ")}</div>`:""}
<table><tr><th colspan=3>${hb('linux')} GPU ${L.gpu_util??"?"}% · ${L.gpu_used??"?"} / ${L.gpu_total??"?"} MiB</th></tr>${(L.gpu_apps||[]).map(x=>row(x,x.mem_mib+" MiB")).join("")}
<tr><th colspan=3>${hb('linux')} top CPU</th></tr>${(L.top||[]).slice(0,5).map(x=>row(x,x.cpu+"%")).join("")}
<tr><th colspan=3>${hb('mac')} GPU ${M.gpu_util??"?"}% · Ollama: ${esc((M.ollama||[]).join(", ")||"none loaded")}${(()=>{const h=(((window.OLL||{}).hosts)||[]).find(x=>x.host==="mac"),c=h?(h.clients||[]).map(x=>x.label):[];return c.length?" ← "+esc(c.join("; ")):""})()}</th></tr>${(M.top||[]).slice(0,5).map(x=>row(x,x.cpu+"%")).join("")}</table>`;}catch(e){}}
function gameAct(mode){if(!confirm(mode==="play"?"Pause the GPU jobs and open Steam on the GPU host?":"Close Steam and resume the GPU jobs?"))return;post("/api/game",{mode}).then(r=>{const o=((r||{}).result||{}).output||(r||{}).error||"";if(o)alert(o);comp();});}
function procAct(id,mode,label){if(!confirm((mode==="kill"?"KILL (forced; unsaved work is lost): ":"Close: ")+label+"?"))return;post("/api/proc",{id,mode}).then(comp);}
function ext(c){try{
document.getElementById("exth").style.display=(c.recon_jobs||[]).length?"":"none";
document.getElementById("ext").innerHTML=(c.recon_jobs||[]).map(j=>{const use=useBars(j,((c.mac||{}).cpus||10));
return `<tr><td>${j.gain?`<details><summary>${esc(j.job)}</summary><div class="small muted" style="max-width:420px">🎯 ${esc(j.gain)}</div></details>`:esc(j.job)}</td><td style="white-space:nowrap">${hb(j.host)}${j.llm_host?` → ${hb(j.llm_host)} <span class="small muted">LLM</span>`:""}</td><td class="small">${esc(j.detail)}${j.elapsed_s?` · ${secs(j.elapsed_s)}`:""}</td><td>${j.pct!=null?ubar(j.pct)+` <b>${j.pct}%</b>`:'<span class="small muted">running</span>'}${j.left_s!=null?`<div class="small muted" title="${esc(j.eta_basis||"")}">~${secs(j.left_s)} left${j.eta_basis?` · ${esc(j.eta_basis)}`:""}</div>`:""}</td><td>${use}</td></tr>`}).join("")||`<tr><td class="muted small">none</td></tr>`;}catch(e){}}
// 2026-10-23 (Dan): Ollama on every host, at the top: what is loaded, whether it is generating, and which job is asking.
async function oll(){try{const o=await (await fetch("/api/ollama")).json();window.OLL=o;try{if(window.LAST_S)drawOne(LAST_S)}catch(e){}
const S={"generating":["🟢","generating","var(--ok,#1fb35a)"],"busy (loading)":["🟡","loading a model","var(--warn)"],"loaded, idle":["🟡","model loaded, idle","var(--warn)"],"idle":["⚪","no model loaded","var(--muted)"],"unreachable":["🔴","not reachable","var(--bad)"]};
const busy=o.hosts.filter(h=>h.state==="generating"||h.state==="busy (loading)");
document.getElementById("oll").innerHTML=`<b>Ollama now</b> <span class="muted small">(${esc(o.time)} · every host, busiest first · read-only)</span>
${busy.length?`<div class="big" style="margin:.3em 0">${busy.map(h=>`${hb(h.host)} <b>busy</b>`).join(" · ")}</div>`:`<div class="muted" style="margin:.3em 0">No Ollama host is generating right now.</div>`}
<table><tr><th>Host</th><th>State</th><th>Model (VRAM)</th><th>GPU</th><th>Asked by</th></tr>${o.hosts.map(h=>{const s=S[h.state]||["?",h.state,"var(--muted)"];
const mods=h.models==null?"?":h.models.length?h.models.map(m=>`${esc(m.name)} (${m.vram_gb} GB${m.ctx?`, ctx ${m.ctx}`:""})`).join("<br>"):'<span class="muted">none</span>';
const cl=(h.clients||[]).map(c=>`${hb(c.from)} ${esc(c.label)}${c.elapsed_s!=null?` <span class="muted small">${secs(c.elapsed_s)}</span>`:""}`).join("<br>")||(h.open?`<span class="muted small">${h.open} open request(s)${h.from_mac?`, ${h.from_mac} from another host`:""}</span>`:'<span class="muted small">no open requests</span>');
return `<tr><td>${hb(h.host)}</td><td style="white-space:nowrap"><span class="pill" style="border-color:${s[2]};color:${s[2]}">${s[0]} ${s[1]}</span></td><td class="small">${mods}</td><td class="small" style="white-space:nowrap">${h.gpu!=null?`${h.gpu}%`:"?"}${h.gpu_mem?`<div class="muted">${esc(h.gpu_mem)}</div>`:""}${h.runner_cpu?`<div class="muted">runner CPU ${h.runner_cpu}%</div>`:""}</td><td class="small">${cl}</td></tr>`}).join("")}</table>`;}catch(e){}}
oll();setInterval(oll,10000);
comp();setInterval(comp,20000);

</script></body></html>"""
PAGE_HEAD = PAGE[:PAGE.index("<header")].replace("<title>Job Board</title>", "<title>__TITLE__</title>")


def make_handler(board):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            if board.redact:
                body = board.redact(body) if isinstance(body, str) else board.redact.json(body)
            b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _file(self, path):
            """A local review file for the Reviews page: read only, only under the review root, only for this machine's
            browser (Host guard in do_GET). Range requests so video can seek. In .html, file:// links to the root are
            turned into /f/ links so pictures and clips load."""
            import mimetypes
            root = board.review_root(); p = os.path.realpath(urllib.parse.unquote(path))
            if not p.startswith(root) or not os.path.isfile(p):
                return self._send(404, {"error": "not found"})
            ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
            if p.endswith((".html", ".htm")):
                b = open(p, "rb").read().replace(b"file://" + root.encode(), b"/f" + root.encode())
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
            size = os.path.getsize(p); a, z = 0, size - 1
            m_ = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m_ and (m_.group(1) or m_.group(2)):
                if m_.group(1): a = int(m_.group(1)); z = min(int(m_.group(2)), size - 1) if m_.group(2) else size - 1
                else: a = max(0, size - int(m_.group(2)))
                if a > z or a >= size:
                    self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
                self.send_response(206); self.send_header("Content-Range", f"bytes {a}-{z}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype); self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", str(z - a + 1)); self.end_headers()
            try:
                with open(p, "rb") as f_:
                    f_.seek(a); left = z - a + 1
                    while left > 0:
                        chunk = f_.read(min(1 << 18, left))
                        if not chunk: break
                        self.wfile.write(chunk); left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self._send(403, {"error": "forbidden"})
            if self.path.startswith("/f/"):
                return self._file(self.path[2:].split("?")[0])
            if self.path == "/":
                return self._send(200, PAGE.replace("__TOKEN__", TOKEN).replace("__REDACT__", "true" if board.redact else "false").replace("__HOSTS__", json.dumps(board.hosts())), "text/html; charset=utf-8")
            if self.path.startswith("/archive"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                return self._send(200, board.archive_page((q.get("from") or [""])[0]), "text/html; charset=utf-8")
            if self.path == "/api/status":
                return self._send(200, board.status_cached())
            if self.path.split("?")[0] == "/reviews":
                return self._send(200, board.reviews_served("list=1" in self.path), "text/html; charset=utf-8")
            if self.path == "/reviews_file":      # the old way: write REVIEWS.html and open the file
                return self._send(200, board.reviews_page(), "text/html; charset=utf-8")
            if self.path == "/pape":
                return self._send(200, board.pape_page().replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
            if self.path.startswith("/temps"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                h = (q.get("h") or ["24"])[0]
                return self._send(200, board.temps_page(int(h) if h.isdigit() and 1 <= int(h) <= 720 else 24), "text/html; charset=utf-8")
            if self.path == "/api/jobs_truth":
                return self._send(200, board.jobs_truth(apply=False))
            if self.path == "/api/gpus":
                return self._send(200, board.gpu_cards())
            if self.path == "/api/compute":
                return self._send(200, board.compute())
            if self.path == "/api/ollama":
                return self._send(200, board.ollama_now())
            m = re.fullmatch(r"/report/(\d+)", self.path)
            if m:
                body, ctype = board.report(int(m.group(1)))
                return self._send(200, body, ctype) if body else self._send(404, {"error": "no such report"})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.headers.get("X-Token") != TOKEN or self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self._send(403, {"error": "forbidden"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = {}
            routes = {"/api/pause": lambda: board.pause(), "/api/resume": lambda: board.resume(),
                      "/api/start": lambda: board.start(str(body.get("queue", ""))),
                      "/api/stop": lambda: board.stop(int(body.get("pid", 0))),
                      "/api/priority": lambda: board.prioritize(str(body.get("queue", ""))),
                      "/api/endpriority": lambda: board.release_priority("ended from the page"),
                      "/api/hold": lambda: board.hold(int(body.get("pid", 0)), True),
                      "/api/release": lambda: board.hold(int(body.get("pid", 0)), False),
                      "/api/queue_uncovered": lambda: board.queue_uncovered(),
                      "/api/catalog_append": lambda: board.catalog_append(),
                      "/api/proc": lambda: board.proc_action(str(body.get("id", "")), str(body.get("mode", ""))),
                      "/api/game": lambda: board.game(str(body.get("mode", ""))),
                      "/api/shuffle": lambda: board.shuffle(),
                      "/api/net_hold": lambda: board.net_hold(str(body.get("mode", ""))),
                      "/api/lane_action": lambda: board.lane_action(int(body.get("i", -1)), int(body.get("k", 0))),
                      "/api/pape": lambda: board.pape_action(str(body.get("k", ""))),
                      "/api/job_act": lambda: board.job_act(int(body.get("pid", 0)), str(body.get("act", "")), bool(body.get("force"))),
                      "/api/job_recheck": lambda: board.job_recheck(int(body.get("pid", 0) or 0)),
                      "/api/job_finish": lambda: board.job_finish(int(body.get("pid", 0)))}
            if self.path not in routes:
                return self._send(404, {"error": "not found"})
            board._st = (0, None)
            self._send(200, routes[self.path]())
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(ROOT, "config", "jobboard.toml"))
    ap.add_argument("--port", type=int, default=8797)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--redact", action="store_true", help="block out names/identifiers listed in redact_file (for screenshots)")
    a = ap.parse_args()
    cfg = load_toml(a.config)
    cfg["_config_path"] = a.config
    if a.dry_run:
        cfg["dry_run"] = True
    if a.redact:
        cfg["redact"] = True
    board = Board(cfg)
    threading.Thread(target=board.keepalive_loop, daemon=True).start()
    threading.Thread(target=board.jobs_truth_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(board))
    print(f"job board: http://127.0.0.1:{a.port}/  (token {TOKEN}){'  DRY RUN' if cfg.get('dry_run') else ''}{'  REDACTED' if cfg.get('redact') else ''}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
