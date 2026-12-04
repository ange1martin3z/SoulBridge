import os, re, sys, time, json, signal, shutil, logging, argparse, threading, unicodedata
import urllib.request, urllib.parse, urllib.error
from collections import Counter
from datetime import datetime, timezone, timedelta

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("soulbridge")

DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "600"))
RADARR_URL = os.getenv("RADARR_URL", "http://radarr:7878").rstrip("/")
RADARR_KEY = os.getenv("RADARR_API_KEY", "")
SONARR_URL = os.getenv("SONARR_URL", "http://sonarr:8989").rstrip("/")
SONARR_KEY = os.getenv("SONARR_API_KEY", "")
SLSKD_URL  = os.getenv("SLSKD_URL", "http://slskd:5030").rstrip("/")
SLSKD_KEY  = os.getenv("SLSKD_API_KEY", "")
SLSKD_PREFIX = os.getenv("SLSKD_DOWNLOAD_PREFIX", "/downloads").replace("\\", "/").rstrip("/")
ARR_PREFIX   = os.getenv("ARR_DOWNLOAD_PREFIX", "/downloads/slskd").replace("\\", "/").rstrip("/")
MIN_MOVIE_BYTES   = int(os.getenv("MIN_MOVIE_MB", "350")) * 1024 * 1024
MAX_MOVIE_BYTES   = int(os.getenv("MAX_MOVIE_MB", "6000")) * 1024 * 1024
MIN_EPISODE_BYTES = int(os.getenv("MIN_EPISODE_MB", "80")) * 1024 * 1024
MAX_EPISODE_BYTES = int(os.getenv("MAX_EPISODE_MB", "3000")) * 1024 * 1024
MAX_ITEMS = int(os.getenv("MAX_ITEMS_PER_CYCLE", "5"))
IMPORT_MODE = os.getenv("IMPORT_MODE", "Copy")
MAX_QUEUE_HOURS = float(os.getenv("MAX_QUEUE_HOURS", "8"))
MAX_QUEUE_LEN = int(os.getenv("MAX_QUEUE_LEN", "15"))
ALLOWLIST_IDS = {x.strip() for x in os.getenv("ALLOWLIST_IDS", "").split(",") if x.strip()}
TAG_OPT_IN = os.getenv("TAG_OPT_IN", "soulseek").strip().lower()
_DEFAULT_DATA_DIR = "/data" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
DATA_DIR = os.getenv("DATA_DIR", _DEFAULT_DATA_DIR)
STATE_FILE = os.getenv("STATE_FILE") or os.path.join(DATA_DIR, "state.dryrun.json" if DRY_RUN else "state.json")
HEARTBEAT_FILE = os.getenv("HEARTBEAT_FILE") or os.path.join(DATA_DIR, "heartbeat")
PAUSE_FILE = os.getenv("PAUSE_FILE") or os.path.join(DATA_DIR, "PAUSE")
DISKSPACE_PREFIXES = tuple(p.strip() for p in os.getenv("DISKSPACE_PREFIXES", "").split(",") if p.strip())
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "30"))
POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "2"))
SEARCH_MIN_INTERVAL_SEC = float(os.getenv("SEARCH_MIN_INTERVAL_SEC", "5"))
SEARCHES_PER_HOUR = int(os.getenv("SEARCHES_PER_HOUR", "20"))
MAX_ACTIVE_DOWNLOADS = int(os.getenv("MAX_ACTIVE_DOWNLOADS", "2"))
MIN_FREE_GB = float(os.getenv("MIN_FREE_GB", "200"))

_last_search_time = 0.0
_search_timestamps = []
_consecutive_empty_searches = 0

VIDEO_EXTS = (".mkv", ".mp4", ".avi")
BAD_WORDS = (
    "sample", "trailer", "cam", "hdcam", "telesync", "telecine", "teaser",
    "preview", "screener", "dvdscr", "workprint", "hdts", "ts",
    "cd1", "cd2", "part1", "part2",
    "extras", "extra", "featurette", "featurettes", "storyboards",
    "interview", "interviews", "bonus", "deleted"
)
EXTRA_BAD_WORDS = tuple(w.strip().lower() for w in os.getenv("EXTRA_BAD_WORDS", "").split(",") if w.strip())
BACKOFF_SECONDS = [3600, 21600, 86400, 604800]
STOP_EVENT = threading.Event()

def _handle_sig(signum, frame):
    log.info("Received signal %s, shutting down cleanly...", signum)
    STOP_EVENT.set()

signal.signal(signal.SIGTERM, _handle_sig)
signal.signal(signal.SIGINT, _handle_sig)

class HttpStatusError(RuntimeError):
    def __init__(self, code, method, url, body):
        super().__init__(f"HTTP {code} on {method} {url}: {body[:400]}")
        self.code = code

class TransientError(RuntimeError):
    pass

class DefinitiveError(RuntimeError):
    pass

class SearchRateLimitError(TransientError):
    pass

def now_utc():
    return datetime.now(timezone.utc)

def now_iso():
    return now_utc().isoformat()

def parse_iso(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def to_int(x, default=0):
    if x is None or isinstance(x, bool):
        return default
    try:
        return int(x)
    except (TypeError, ValueError):
        return default

def is_paused():
    return bool(PAUSE_FILE and os.path.exists(PAUSE_FILE))

def can_search_now():
    global _search_timestamps
    if SEARCHES_PER_HOUR <= 0:
        return True
    cutoff = time.time() - 3600.0
    _search_timestamps = [t for t in _search_timestamps if t > cutoff]
    return len(_search_timestamps) < SEARCHES_PER_HOUR

def req_json(url, key, data=None, method=None, timeout=None):
    t = HTTP_TIMEOUT if timeout is None else timeout
    headers = {"X-API-Key": key, "Content-Type": "application/json"}
    body = json.dumps(data).encode() if data is not None else None
    m = method or ("POST" if body else "GET")
    req = urllib.request.Request(url, data=body, headers=headers, method=m)
    try:
        with urllib.request.urlopen(req, timeout=t) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="ignore")
        raise HttpStatusError(e.code, m, url, err_body)

def check_data_writable():
    data_dir = os.path.dirname(STATE_FILE) or "/data"
    try:
        test_f = os.path.join(data_dir, ".write_test")
        with open(test_f, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(test_f)
        return True
    except Exception as e:
        log.error("Data directory %s is not writable: %s", data_dir, e)
        return False

def write_heartbeat():
    try:
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception as e:
        log.warning("Failed writing heartbeat: %s", e)

def load_state(read_only=False):
    if not os.path.exists(STATE_FILE):
        return {"items": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "items" not in data and isinstance(data.get("queued"), dict):
            log.warning("Migrating legacy state.json schema (queued -> items)")
            return {"items": {}, "legacy_queued_count": len(data["queued"])}
        if not isinstance(data, dict) or "items" not in data or not isinstance(data["items"], dict):
            raise ValueError("Invalid state.json schema")
        return data
    except Exception as e:
        if not read_only:
            ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
            corrupt_path = f"{STATE_FILE}.corrupt-{ts}"
            shutil.copy2(STATE_FILE, corrupt_path)
            log.error("Corrupt state file backed up to %s (%s). Aborting cycle.", corrupt_path, e)
        raise

def save_state(state):
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, STATE_FILE)

def preflight(read_only=False):
    errors = []
    for var_name, val in [("RADARR_API_KEY", RADARR_KEY), ("SONARR_API_KEY", SONARR_KEY), ("SLSKD_API_KEY", SLSKD_KEY)]:
        if not val:
            errors.append(f"Missing required env var: {var_name}")
    for aid in ALLOWLIST_IDS:
        if not re.match(r"^(movie|episode|series):\d+$|^season:\d+:\d+$", aid):
            errors.append(f"Invalid ALLOWLIST_IDS entry '{aid}': must be 'movie:<id>', 'episode:<id>', 'season:<sid>:<snum>', or 'series:<sid>'")
    if not read_only and not check_data_writable():
        errors.append(f"Directory {os.path.dirname(STATE_FILE) or '/data'} not writable")
    for name, url, key in [("Radarr", RADARR_URL, RADARR_KEY), ("Sonarr", SONARR_URL, SONARR_KEY)]:
        try:
            req_json(f"{url}/api/v3/system/status", key)
            fs = req_json(f"{url}/api/v3/filesystem?path={urllib.parse.quote(ARR_PREFIX)}", key)
            if fs is None:
                errors.append(f"{name} filesystem check empty for {ARR_PREFIX}")
        except Exception as e:
            errors.append(f"{name} preflight failed: {e}")
    try:
        req_json(f"{SLSKD_URL}/api/v0/application", SLSKD_KEY)
    except Exception as e:
        errors.append(f"slskd preflight failed: {e}")
    if errors:
        for err in errors:
            log.error("[PREFLIGHT FAIL] %s", err)
        raise RuntimeError(f"Preflight failed ({len(errors)} error(s))")
    log.info("[PREFLIGHT OK] Radarr, Sonarr, slskd verified (TAG_OPT_IN=%r, ALLOWLIST=%s)",
             TAG_OPT_IN or "NONE", sorted(ALLOWLIST_IDS) if ALLOWLIST_IDS else "NONE")

def slskd_is_connected():
    try:
        srv = req_json(f"{SLSKD_URL}/api/v0/server", SLSKD_KEY) or {}
        st = str(srv.get("state", ""))
        return "Connected" in st and "LoggedIn" in st
    except Exception as e:
        log.warning("Could not check slskd server state: %s", e)
        return False

def has_enough_diskspace(size_bytes):
    try:
        disks = req_json(f"{RADARR_URL}/api/v3/diskspace", RADARR_KEY) or []
        if not disks:
            log.warning("[DISKSPACE] Radarr returned empty diskspace list; blocking download (fail-closed)")
            return False
        prefixes = DISKSPACE_PREFIXES or ("/data", "/slskd", "/volume1", "/movies", "/tv", "/media", "/downloads")
        relevant = [
            d for d in disks
            if (d.get("path") or "").startswith(prefixes) or re.match(r"^[A-Za-z]:[\\/]", d.get("path") or "")
        ]
        if not relevant:
            log.warning("[DISKSPACE] No applicable disk (%s) in %s; blocking download (fail-closed)",
                        ", ".join(prefixes), [d.get("path") for d in disks])
            return False
        target = relevant[0]
        free = to_int(target.get("freeSpace"), 0)
        min_free_bytes = int(MIN_FREE_GB * 1024 * 1024 * 1024)
        needed = max(int(size_bytes * 1.5), min_free_bytes + size_bytes)
        if free < needed:
            log.warning("[DISKSPACE] Insufficient free space on %s: %.1f GB free < %.1f GB required (MIN_FREE_GB=%.0f)",
                        target.get("path"), free / (1024 ** 3), needed / (1024 ** 3), MIN_FREE_GB)
            return False
        return True
    except Exception as e:
        log.warning("[DISKSPACE] Failed to query diskspace (%s); blocking download (fail-closed)", e)
        return False

def normalize_words(text):
    norm = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    cleaned = re.sub(r'[._\[\]()\{\}/\\·:,\'\"!? -]+', " ", stripped.lower())
    return [w for w in cleaned.split() if w]

def target_rel_path(full_path):
    parts = (full_path or "").replace("\\", "/").split("/")
    if len(parts) >= 2:
        return parts[-2] + " " + parts[-1]
    return parts[-1] if parts else ""

def build_title_variants(item):
    titles = []
    for k in ("title", "originalTitle"):
        v = item.get(k)
        if v and v not in titles:
            titles.append(v)
    for alt in item.get("alternateTitles") or []:
        t = alt.get("title") if isinstance(alt, dict) else None
        if t and t not in titles:
            titles.append(t)
    return titles[:3]

def episode_match(text_norm, season, episode):
    s2, e2 = f"{season:02d}", f"{episode:02d}"
    pat1 = r"\bs" + s2 + r"e" + e2 + r"(?!\d)"
    pat2 = r"\b" + str(season) + r"x" + e2 + r"(?!\d)"
    pat_multi = r"\bs" + s2 + r"e\d{2}(?:[\s-]+e?\d{2})*[\s-]*e?" + e2 + r"(?!\d)"
    return bool(re.search(pat1, text_norm) or re.search(pat2, text_norm) or re.search(pat_multi, text_norm))

LANG_TOKENS = {
    "japanese": {"ja", "jpn", "jap", "japanese"},
    "korean": {"ko", "kor", "korean"},
    "french": {"fr", "fre", "fra", "french", "vf", "vostfr"},
    "spanish": {"es", "spa", "esp", "spanish", "lat", "latino", "castellano"},
    "german": {"de", "ger", "deu", "german"},
    "italian": {"it", "ita", "italian"},
    "chinese": {"zh", "chi", "zho", "chinese", "mandarin", "cantonese"},
    "portuguese": {"pt", "por", "portuguese"},
    "russian": {"ru", "rus", "russian"},
    "hindi": {"hi", "hin", "hindi"},
    "english": {"en", "eng", "english"},
}

def audio_preference_score(word_set, joined, orig_lang=None):
    orig = (orig_lang or "").strip().lower()
    orig_toks = LANG_TOKENS.get(orig, {orig} if orig else set())
    eng_toks = LANG_TOKENS["english"]
    if (word_set & {"dual", "multi", "multiaudio", "bilingual"}
            or re.search(r"\b[2-9]audio\b", joined)
            or (orig and orig != "english" and (word_set & orig_toks) and (word_set & eng_toks))):
        return 3
    if orig and orig != "english" and (word_set & orig_toks) and not (word_set & {"dub", "dubbed"}):
        return 2
    if orig and orig != "english" and ((word_set & {"dub", "dubbed"}) or (word_set & eng_toks)):
        return 0
    return 1

def evaluate_candidates(responses, min_bytes, title_variants, year=None, season=None, episode=None, bad_set=None, limit=5, max_bytes=None, orig_lang=None):
    bad_set = bad_set or set()
    if max_bytes is None:
        max_bytes = MAX_MOVIE_BYTES
    variant_pairs = [(t, normalize_words(t)) for t in title_variants if normalize_words(t)]
    title_all_words = {w for _, vt in variant_pairs for w in vt}
    all_bad_words = tuple(BAD_WORDS) + tuple(EXTRA_BAD_WORDS)
    active_bad_words = [w for w in all_bad_words if w not in title_all_words]
    candidates = []
    explanations = []
    seen = set()

    for peer in responses or []:
        user = peer.get("username") or ""
        if not user:
            continue
        free = bool(peer.get("hasFreeUploadSlot", False))
        qlen = to_int(peer.get("queueLength"), 999)
        speed = to_int(peer.get("uploadSpeed"), 0)
        locked_files = peer.get("lockedFiles") or []
        locked_names = {(lf.get("filename") or "") for lf in locked_files if isinstance(lf, dict)}
        all_files = [(f, False) for f in (peer.get("files") or [])] + [(lf, True) for lf in locked_files if isinstance(lf, dict)]

        for f, from_locked in all_files:
            fname = f.get("filename") or ""
            low = fname.lower()
            if not low.endswith(VIDEO_EXTS):
                continue
            size = to_int(f.get("size"), 0)
            norm_path = fname.replace("\\", "/")
            key = f"{user}:{fname}"

            def _reject(reason):
                explanations.append({
                    "accepted": False,
                    "username": user,
                    "path": norm_path,
                    "size_mb": round(size / (1024 * 1024), 1),
                    "free": free,
                    "queue": qlen,
                    "reason": reason,
                })

            if from_locked or f.get("isLocked") or f.get("locked") or fname in locked_names:
                _reject("locked")
                continue
            if not free:
                _reject("no free upload slot")
                continue
            if qlen > MAX_QUEUE_LEN:
                _reject(f"queue too long ({qlen} > {MAX_QUEUE_LEN})")
                continue
            if size < min_bytes or size > max_bytes:
                _reject(f"size out of range ({round(size / (1024 * 1024), 1)} MB)")
                continue
            if key in bad_set:
                _reject("previously failed (bad_candidates)")
                continue
            if key in seen:
                _reject("duplicate")
                continue

            words = normalize_words(norm_path)
            word_set = set(words)
            joined = " ".join(words)

            bad_hit = next((bw for bw in active_bad_words if bw in word_set), None)
            if bad_hit:
                _reject(f"bad word '{bad_hit}'")
                continue

            matched_variant = next((orig_t for orig_t, vt in variant_pairs if all(w in word_set for w in vt)), None)
            if not matched_variant:
                _reject("title mismatch in full path")
                continue

            matched_year = None
            if year is not None:
                valid_years = (str(year), str(year - 1), str(year + 1))
                matched_year = next((y for y in valid_years if y in word_set), None)
                if not matched_year:
                    _reject(f"year {year} mismatch in full path")
                    continue

            if season is not None and episode is not None:
                if not episode_match(joined, season, episode):
                    _reject(f"episode S{season:02d}E{episode:02d} mismatch in full path")
                    continue

            seen.add(key)
            a_score = audio_preference_score(word_set, joined, orig_lang)
            q_score = 2 if "1080p" in word_set else (1 if "720p" in word_set else 0)
            score = (1 if free else 0, a_score, q_score, -qlen, speed)
            cand = {
                "username": user,
                "filename": fname,
                "size": size,
                "size_mb": round(size / (1024 * 1024), 1),
                "free": free,
                "queue": qlen,
                "speed_mbps": round(speed / (1024 * 1024), 2),
                "audio_score": a_score,
            }
            candidates.append((score, cand))
            explanations.append({
                "accepted": True,
                "username": user,
                "path": norm_path,
                "size_mb": cand["size_mb"],
                "free": free,
                "queue": qlen,
                "speed_mbps": cand["speed_mbps"],
                "matched_variant": matched_variant,
                "matched_year": matched_year, "audio_score": a_score,
            })

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [c[1] for c in candidates[:limit]], explanations

def pick_candidates(responses, min_bytes, title_variants, year=None, season=None, episode=None, bad_set=None, limit=5, max_bytes=None, orig_lang=None):
    cands, _ = evaluate_candidates(
        responses, min_bytes, title_variants,
        year=year, season=season, episode=episode, bad_set=bad_set, limit=limit, max_bytes=max_bytes, orig_lang=orig_lang,
    )
    return cands

def evaluate_season_packs(responses, min_bytes, title_variants, season, episodes, bad_set=None, limit=5, max_bytes=None, orig_lang=None):
    bad_set = bad_set or set()
    if max_bytes is None:
        max_bytes = MAX_EPISODE_BYTES
    variant_pairs = [(t, normalize_words(t)) for t in title_variants if normalize_words(t)]
    title_all_words = {w for _, vt in variant_pairs for w in vt}
    all_bad_words = tuple(BAD_WORDS) + tuple(EXTRA_BAD_WORDS)
    active_bad_words = [w for w in all_bad_words if w not in title_all_words]
    ep_num_to_id = {to_int(e.get("episodeNumber"), 0): e["id"] for e in (episodes or []) if to_int(e.get("episodeNumber"), 0) > 0}
    min_matched = min(len(ep_num_to_id), 2)
    if min_matched < 2:
        return [], []

    candidates = []
    explanations = []
    seen_folders = set()

    for peer in responses or []:
        user = peer.get("username") or ""
        if not user:
            continue
        free = bool(peer.get("hasFreeUploadSlot", False))
        qlen = to_int(peer.get("queueLength"), 999)
        speed = to_int(peer.get("uploadSpeed"), 0)
        locked_files = peer.get("lockedFiles") or []
        locked_names = {(lf.get("filename") or "") for lf in locked_files if isinstance(lf, dict)}
        all_files = [(f, False) for f in (peer.get("files") or [])] + [(lf, True) for lf in locked_files if isinstance(lf, dict)]

        folders = {}
        for f, is_locked in all_files:
            raw_fn = f.get("filename") or ""
            norm = raw_fn.replace("\\", "/")
            low = norm.lower()
            if not low.endswith(VIDEO_EXTS):
                continue
            sz = to_int(f.get("size"), 0)
            sz_mb = round(sz / 1024 / 1024, 1)
            if is_locked or raw_fn in locked_names:
                explanations.append({"username": user, "path": norm, "size_mb": sz_mb, "free": free, "queue": qlen, "speed_mbps": round(speed / 1024 / 1024, 2), "accepted": False, "reason": "locked"})
                continue
            if not free:
                explanations.append({"username": user, "path": norm, "size_mb": sz_mb, "free": free, "queue": qlen, "speed_mbps": round(speed / 1024 / 1024, 2), "accepted": False, "reason": "no free upload slot"})
                continue
            if qlen > MAX_QUEUE_LEN:
                explanations.append({"username": user, "path": norm, "size_mb": sz_mb, "free": free, "queue": qlen, "speed_mbps": round(speed / 1024 / 1024, 2), "accepted": False, "reason": f"queue too long ({qlen} > {MAX_QUEUE_LEN})"})
                continue
            if sz < min_bytes or sz > max_bytes:
                explanations.append({"username": user, "path": norm, "size_mb": sz_mb, "free": free, "queue": qlen, "speed_mbps": round(speed / 1024 / 1024, 2), "accepted": False, "reason": f"size out of range ({sz_mb} MB)"})
                continue
            words = normalize_words(norm)
            word_set = set(words)
            joined = " ".join(words)
            bad_hit = next((w for w in active_bad_words if w in word_set), None)
            if bad_hit:
                explanations.append({"username": user, "path": norm, "size_mb": sz_mb, "free": free, "queue": qlen, "speed_mbps": round(speed / 1024 / 1024, 2), "accepted": False, "reason": f"bad word '{bad_hit}'"})
                continue
            matched_variant = None
            for vt_orig, vt_words in variant_pairs:
                if len(vt_words) == 1:
                    if vt_words[0] in word_set:
                        matched_variant = vt_orig
                        break
                else:
                    if (" " + " ".join(vt_words) + " ") in (" " + joined + " "):
                        matched_variant = vt_orig
                        break
            if not matched_variant:
                continue
            matched_enums = [enum for enum in ep_num_to_id if episode_match(joined, season, enum)]
            if not matched_enums:
                continue
            parent_dir = norm.rsplit("/", 1)[0] if "/" in norm else ""
            res_score = 3 if "1080p" in word_set else (2 if "720p" in word_set else (1 if "2160p" in word_set or "4k" in word_set else 0))
            a_score = audio_preference_score(word_set, joined, orig_lang)
            folders.setdefault(parent_dir, []).append({
                "filename": raw_fn,
                "norm": norm,
                "size": sz,
                "size_mb": sz_mb,
                "matched_enums": matched_enums,
                "episode_ids": [ep_num_to_id[en] for en in matched_enums],
                "audio_score": a_score,
                "res_score": res_score,
            })

        for parent_dir, flist in folders.items():
            tkey = f"{user}:{parent_dir}"
            if tkey in bad_set or tkey in seen_folders:
                continue
            best_by_ep = {}
            for fo in flist:
                for en in fo["matched_enums"]:
                    prev = best_by_ep.get(en)
                    rank_fo = (fo["audio_score"], fo["res_score"], -fo["size"])
                    if prev is None or rank_fo > (prev["audio_score"], prev["res_score"], -prev["size"]):
                        best_by_ep[en] = fo
            if len(best_by_ep) < min_matched:
                continue
            seen_folders.add(tkey)
            unique_files = []
            seen_fn = set()
            for en in sorted(best_by_ep):
                fo = best_by_ep[en]
                if fo["filename"] not in seen_fn:
                    seen_fn.add(fo["filename"])
                    unique_files.append(fo)
            total_sz = sum(fo["size"] for fo in unique_files)
            avg_audio = round(sum(fo["audio_score"] for fo in unique_files) / len(unique_files), 2)
            avg_res = round(sum(fo["res_score"] for fo in unique_files) / len(unique_files), 2)
            explanations.append({
                "username": user,
                "path": parent_dir,
                "size_mb": round(total_sz / 1024 / 1024, 1),
                "free": free,
                "queue": qlen,
                "speed_mbps": round(speed / 1024 / 1024, 2),
                "accepted": True,
                "matched_variant": f"S{season:02d} ({len(best_by_ep)} eps)",
                "matched_year": "",
            })
            candidates.append({
                "username": user,
                "filename": unique_files[0]["filename"],
                "folder": parent_dir,
                "size": total_sz,
                "size_mb": round(total_sz / 1024 / 1024, 1),
                "files": [{"filename": fo["filename"], "size": fo["size"], "episode_ids": fo["episode_ids"]} for fo in unique_files],
                "matched_episodes": sorted(best_by_ep.keys()),
                "matched_count": len(best_by_ep),
                "free": free,
                "queue": qlen,
                "speed": speed,
                "speed_mbps": round(speed / 1024 / 1024, 2),
                "audio_score": avg_audio,
                "res_score": avg_res,
            })

    candidates.sort(key=lambda c: (-c["matched_count"], -c["audio_score"], -c["res_score"], c["queue"], -c["speed"], c["size"]))
    return candidates[:limit], explanations

def slskd_search(query, timeout_ms=15000, max_wait=60, read_only=False):
    global _last_search_time, _consecutive_empty_searches
    if not can_search_now():
        raise SearchRateLimitError(f"Reached SEARCHES_PER_HOUR={SEARCHES_PER_HOUR}")
    now = time.time()
    wait = SEARCH_MIN_INTERVAL_SEC - (now - _last_search_time)
    if wait > 0 and not STOP_EVENT.is_set():
        time.sleep(min(wait, max_wait))
    res = req_json(f"{SLSKD_URL}/api/v0/searches", SLSKD_KEY, {"searchText": query, "searchTimeout": timeout_ms})
    sid = res["id"]
    now_ts = time.time()
    _last_search_time = now_ts
    _search_timestamps.append(now_ts)
    is_complete = False
    try:
        elapsed = 0
        while elapsed < max_wait and not STOP_EVENT.is_set():
            time.sleep(POLL_INTERVAL_SEC)
            elapsed += POLL_INTERVAL_SEC
            info = req_json(f"{SLSKD_URL}/api/v0/searches/{sid}", SLSKD_KEY) or {}
            if info.get("isComplete") or str(info.get("state", "")).startswith("Completed"):
                is_complete = True
                break
        responses = req_json(f"{SLSKD_URL}/api/v0/searches/{sid}/responses", SLSKD_KEY) or []
        if not responses and not is_complete:
            raise TransientError(f"slskd search '{query}' did not complete within {max_wait}s")
        if responses:
            _consecutive_empty_searches = 0
        else:
            _consecutive_empty_searches += 1
        return responses
    finally:
        if not read_only:
            write_heartbeat()
        if is_complete:
            try:
                req_json(f"{SLSKD_URL}/api/v0/searches/{sid}", SLSKD_KEY, method="DELETE")
            except Exception:
                pass

def fetch_tag_id(base_url, key, label):
    if not label:
        return None
    tags = req_json(f"{base_url}/api/v3/tag", key) or []
    for t in tags:
        if (t.get("label") or "").strip().lower() == label:
            return t.get("id")
    return None

def is_allowlisted(item_key, raw_id, extra_keys=None):
    if not ALLOWLIST_IDS:
        return True
    if item_key in ALLOWLIST_IDS or str(raw_id) in ALLOWLIST_IDS:
        return True
    return any(k in ALLOWLIST_IDS for k in (extra_keys or ()))

def is_item_opted_in(item_key, raw_id, item_tags, required_tag_id, extra_keys=None):
    # Closed default: if neither TAG_OPT_IN nor ALLOWLIST_IDS is configured, act on nothing.
    if not TAG_OPT_IN and not ALLOWLIST_IDS:
        return False
    if ALLOWLIST_IDS and not is_allowlisted(item_key, raw_id, extra_keys=extra_keys):
        return False
    if TAG_OPT_IN:
        if required_tag_id is None or required_tag_id not in (item_tags or []):
            return False
    return True

def index_slskd_transfers(transfers):
    by_key = {}
    for u in transfers or []:
        uname = u.get("username", "")
        for d in u.get("directories") or []:
            dpath = d.get("directory", "")
            for f in d.get("files") or []:
                by_key[f"{uname}:{f.get('filename', '')}"] = (dpath, f)
    return by_key

def find_existing_user_transfer(user, filename):
    try:
        u_transfers = req_json(f"{SLSKD_URL}/api/v0/transfers/downloads/{urllib.parse.quote(user)}", SLSKD_KEY) or {}
        dirs = u_transfers.get("directories") if isinstance(u_transfers, dict) else []
        for d in dirs or []:
            for f in d.get("files") or []:
                if f.get("filename") == filename:
                    return f
    except Exception:
        pass
    return None

def _cand_bad_key(cand):
    user = cand.get("username") or ""
    if cand.get("files") and cand.get("folder"):
        return f"{user}:{cand['folder']}"
    return f"{user}:{cand.get('filename', '')}"

def enqueue_candidate(item_key, entry, cand, state):
    user = cand["username"]
    entry["status"] = "enqueuing"
    entry["pending"] = {**cand, "enqueued_at": now_iso()}
    save_state(state)
    pack_files = cand.get("files")
    payload = [{"filename": f["filename"], "size": f["size"]} for f in pack_files] if pack_files else [{"filename": cand["filename"], "size": cand["size"]}]
    bad_key = _cand_bad_key(cand)
    try:
        resp = req_json(f"{SLSKD_URL}/api/v0/transfers/downloads/{urllib.parse.quote(user)}", SLSKD_KEY, payload) or {}
    except HttpStatusError as e:
        if 400 <= e.code < 500:
            log.warning("[%s] Definitive 4xx enqueue rejection for %s:%s -> %s", item_key, user, cand["filename"], e)
            entry.setdefault("bad_candidates", []).append(bad_key)
            entry.pop("pending", None)
            entry["status"] = "searching"
            return "definitive"
        log.warning("[%s] Transient %s on enqueue for %s:%s, checking existing transfers", item_key, e.code, user, cand["filename"])
        existing = find_existing_user_transfer(user, cand["filename"])
        if existing:
            entry["status"] = "queued"
            entry["slskd_transfer_id"] = existing.get("id")
            entry["chosen"] = entry.pop("pending")
            log.info("[%s] Adopted existing transfer after transient error", item_key)
            return "ok"
        entry.pop("pending", None)
        entry["status"] = "searching"
        return "transient"
    except Exception as e:
        log.warning("[%s] Transient error on enqueue for %s:%s (%s), checking existing transfers", item_key, user, cand["filename"], e)
        existing = find_existing_user_transfer(user, cand["filename"])
        if existing:
            entry["status"] = "queued"
            entry["slskd_transfer_id"] = existing.get("id")
            entry["chosen"] = entry.pop("pending")
            log.info("[%s] Adopted existing transfer after timeout/network error", item_key)
            return "ok"
        entry.pop("pending", None)
        entry["status"] = "searching"
        return "transient"
    enqueued = resp.get("enqueued") or []
    failed = resp.get("failed") or []
    if (not pack_files and failed) or not enqueued:
        log.warning("[%s] Enqueue rejected for %s:%s -> failed=%s", item_key, user, cand["filename"], failed)
        entry.pop("pending", None)
        entry.setdefault("bad_candidates", []).append(bad_key)
        entry["status"] = "searching"
        return "definitive"
    tids = [x.get("id") for x in enqueued if isinstance(x, dict) and x.get("id")]
    entry["status"] = "queued"
    entry["slskd_transfer_id"] = tids[0] if tids else None
    entry["slskd_transfer_ids"] = tids
    entry["chosen"] = entry.pop("pending")
    return "ok"

def to_arr_folder(slskd_dir):
    norm = (slskd_dir or "").replace("\\", "/").rstrip("/")
    if norm.startswith(SLSKD_PREFIX + "/"):
        result = ARR_PREFIX + norm[len(SLSKD_PREFIX):]
    else:
        result = f"{ARR_PREFIX}/{norm.split('/')[-1]}"
    if not hasattr(to_arr_folder, "_logged_dirs"):
        to_arr_folder._logged_dirs = set()
    if norm not in to_arr_folder._logged_dirs:
        to_arr_folder._logged_dirs.add(norm)
        log.info("[PATH] slskd directory='%s' -> arr folder='%s'", norm, result)
    return result

def poll_command(base_url, key, cmd_id, max_wait=60):
    elapsed = 0
    while elapsed < max_wait and not STOP_EVENT.is_set():
        c = req_json(f"{base_url}/api/v3/command/{cmd_id}", key) or {}
        st = (c.get("status") or "").lower()
        if st in ("completed", "failed", "aborted"):
            return st
        time.sleep(POLL_INTERVAL_SEC)
        elapsed += POLL_INTERVAL_SEC
    return "timeout"

def cancel_slskd_transfer(chosen, tid):
    if not chosen or not tid or DRY_RUN:
        return
    try:
        req_json(f"{SLSKD_URL}/api/v0/transfers/downloads/{urllib.parse.quote(chosen['username'])}/{tid}", SLSKD_KEY, method="DELETE")
    except Exception:
        pass

def _build_manual_import_file(items, filename, expected_sz, is_movie, raw_id, series_id, episode_ids=None):
    chosen_base = (filename or "").replace("\\", "/").split("/")[-1].lower()
    matched = [i for i in items if (i.get("name") or "").lower() == chosen_base or (i.get("path") or "").lower().endswith("/" + chosen_base)]
    if not matched:
        raise DefinitiveError(f"ManualImport found no matching file for {chosen_base}")
    fitem = matched[0]
    actual_sz = to_int(fitem.get("size"), 0)
    if expected_sz > 0 and actual_sz > 0 and abs(actual_sz - expected_sz) > max(1024 * 1024, int(expected_sz * 0.01)):
        raise DefinitiveError(f"Size mismatch for {chosen_base}: expected={expected_sz}, actual={actual_sz}")
    if fitem.get("rejections"):
        raise DefinitiveError(f"ManualImport rejected {chosen_base}: {fitem['rejections']}")
    fp = {
        "path": fitem["path"],
        "folderName": fitem.get("folderName", ""),
        "quality": fitem["quality"],
        "languages": fitem.get("languages") or [],
        "indexerFlags": fitem.get("indexerFlags", 0),
        "releaseGroup": fitem.get("releaseGroup", ""),
        "downloadId": fitem.get("downloadId", ""),
    }
    if is_movie:
        fp["movieId"] = raw_id
    else:
        fp["seriesId"] = series_id
        fp["episodeIds"] = episode_ids if episode_ids is not None else [raw_id]
    return fp

def trigger_manual_import(item_key, entry, slskd_dir):
    arr_folder = to_arr_folder(slskd_dir)
    is_movie = item_key.startswith("movie:")
    is_season = item_key.startswith("season:")
    raw_id = 0 if is_season else int(item_key.split(":", 1)[1])
    base_url = RADARR_URL if is_movie else SONARR_URL
    akey = RADARR_KEY if is_movie else SONARR_KEY
    q = f"{base_url}/api/v3/manualimport?folder={urllib.parse.quote(arr_folder)}&filterExistingFiles=false"
    items = req_json(q, akey) or []
    if is_season:
        target_files = entry.get("succeeded_files") or (entry.get("chosen") or {}).get("files") or []
        file_payloads = []
        for sf in target_files:
            try:
                fp = _build_manual_import_file(
                    items, sf["filename"], to_int(sf.get("size"), 0),
                    False, 0, entry["series_id"], episode_ids=sf.get("episode_ids") or [],
                )
                file_payloads.append(fp)
            except DefinitiveError as e:
                log.warning("[%s] Skipping pack file during ManualImport: %s", item_key, e)
        if not file_payloads:
            raise DefinitiveError(f"ManualImport found no valid episode files in {arr_folder}")
    else:
        file_payloads = [_build_manual_import_file(
            items, entry["chosen"]["filename"], to_int(entry["chosen"].get("size"), 0),
            is_movie, raw_id, entry.get("series_id"),
        )]
    cmd = req_json(f"{base_url}/api/v3/command", akey, {
        "name": "ManualImport",
        "files": file_payloads,
        "importMode": IMPORT_MODE
    })
    cmd_id = cmd["id"]
    entry["status"] = "importing"
    entry["radarr_command_id"] = cmd_id
    return cmd_id

def verify_imported(item_key, entry):
    is_movie = item_key.startswith("movie:")
    is_season = item_key.startswith("season:")
    base_url = RADARR_URL if is_movie else SONARR_URL
    akey = RADARR_KEY if is_movie else SONARR_KEY
    st = poll_command(base_url, akey, entry["radarr_command_id"])
    if st != "completed":
        raise DefinitiveError(f"ManualImport command {entry['radarr_command_id']} ended with status={st}")
    if is_season:
        eps = req_json(f"{SONARR_URL}/api/v3/episode?seriesId={entry['series_id']}", SONARR_KEY) or []
        ep_has = {e.get("id"): bool(e.get("hasFile")) for e in eps}
        target_files = entry.get("succeeded_files") or (entry.get("chosen") or {}).get("files") or []
        expected_ids = [eid for sf in target_files for eid in (sf.get("episode_ids") or [])]
        done = sum(1 for eid in expected_ids if ep_has.get(eid))
        if expected_ids and done == 0:
            raise DefinitiveError(f"Command completed but 0/{len(expected_ids)} episodes haveFile=True for {item_key}")
        entry["status"] = "imported"
        log.info("[%s] Verified season pack imported (%d/%d episodes hasFile=True)", item_key, done, len(expected_ids))
        return
    raw_id = int(item_key.split(":", 1)[1])
    ep = f"{base_url}/api/v3/movie/{raw_id}" if is_movie else f"{base_url}/api/v3/episode/{raw_id}"
    obj = req_json(ep, akey) or {}
    if not obj.get("hasFile"):
        raise DefinitiveError(f"Command completed but hasFile=False for {item_key}")
    entry["status"] = "imported"
    log.info("[%s] Verified imported (hasFile=True)", item_key)

def check_arr_item_status(item_key, entry=None):
    if item_key.startswith("season:"):
        sid = (entry or {}).get("series_id") or int(item_key.split(":")[1])
        ep_ids = [eid for sf in ((entry or {}).get("chosen") or {}).get("files") or [] for eid in (sf.get("episode_ids") or [])]
        try:
            eps = req_json(f"{SONARR_URL}/api/v3/episode?seriesId={sid}", SONARR_KEY) or []
            if not eps:
                return "missing"
            ep_has = {e.get("id"): bool(e.get("hasFile")) for e in eps}
            if ep_ids and all(ep_has.get(eid) for eid in ep_ids):
                return "has_file"
            return "missing"
        except HttpStatusError as e:
            if e.code == 404:
                return "deleted"
            return "unknown"
        except Exception:
            return "unknown"
    is_movie = item_key.startswith("movie:")
    raw_id = int(item_key.split(":", 1)[1])
    base_url = RADARR_URL if is_movie else SONARR_URL
    akey = RADARR_KEY if is_movie else SONARR_KEY
    ep = f"{base_url}/api/v3/movie/{raw_id}" if is_movie else f"{base_url}/api/v3/episode/{raw_id}"
    try:
        obj = req_json(ep, akey) or {}
        return "has_file" if obj.get("hasFile") else "missing"
    except HttpStatusError as e:
        if e.code == 404:
            return "deleted"
        return "unknown"
    except Exception:
        return "unknown"

def check_imports(state):
    transfers = req_json(f"{SLSKD_URL}/api/v0/transfers/downloads", SLSKD_KEY) or []
    tmap = index_slskd_transfers(transfers)
    changed = False
    for item_key, entry in list(state["items"].items()):
        if entry.get("status") not in ("enqueuing", "queued", "downloading", "importing"):
            continue
        try:
            chosen = entry.get("chosen") or {}
            tkey = f"{chosen.get('username')}:{chosen.get('filename')}"
            if entry.get("status") == "enqueuing":
                pending = entry.get("pending") or {}
                pending_user = pending.get("username") or chosen.get("username", "")
                pending_filename = pending.get("filename") or chosen.get("filename", "")
                existing = find_existing_user_transfer(pending_user, pending_filename)
                if existing:
                    entry["status"] = "queued"
                    entry["slskd_transfer_id"] = existing.get("id")
                    if "pending" in entry:
                        entry["chosen"] = entry.pop("pending")
                    log.info("[%s] Resolved 'enqueuing' -> queued after restart", item_key)
                else:
                    entry.pop("pending", None)
                    entry["status"] = "searching"
                    log.info("[%s] Resolved 'enqueuing' -> searching (not found in slskd)", item_key)
                changed = True
                continue
            pack_files = chosen.get("files") if item_key.startswith("season:") else None
            match = tmap.get(tkey)
            if pack_files and not match:
                for pf in pack_files:
                    m2 = tmap.get(f"{chosen.get('username')}:{pf['filename']}")
                    if m2:
                        match = m2
                        break
            tid = (match[1].get("id") if match else None) or entry.get("slskd_transfer_id")
            arr_st = check_arr_item_status(item_key, entry)

            if arr_st == "deleted":
                log.warning("[%s] Item deleted in *arr; cancelling transfer and cleaning state", item_key)
                for xtid in (entry.get("slskd_transfer_ids") or ([tid] if tid else [])):
                    cancel_slskd_transfer(chosen, xtid)
                del state["items"][item_key]
                changed = True
                continue
            if arr_st == "has_file" and entry.get("status") in ("queued", "downloading"):
                log.info("[%s] Already hasFile=True externally; cancelling transfer and marking imported", item_key)
                for xtid in (entry.get("slskd_transfer_ids") or ([tid] if tid else [])):
                    cancel_slskd_transfer(chosen, xtid)
                entry["status"] = "imported"
                changed = True
                continue
            if not match:
                missing_count = entry.get("missing_transfer_cycles", 0) + 1
                entry["missing_transfer_cycles"] = missing_count
                changed = True
                if missing_count >= 3:
                    current_status = entry.get("status")
                    if current_status == "importing":
                        cmd_id = entry.get("radarr_command_id")
                        cmd_failed_err = None
                        if cmd_id:
                            is_movie = item_key.startswith("movie:")
                            raw_id = 0 if item_key.startswith("season:") else int(item_key.split(":", 1)[1])
                            base_url = RADARR_URL if is_movie else SONARR_URL
                            akey = RADARR_KEY if is_movie else SONARR_KEY
                            try:
                                st = poll_command(base_url, akey, cmd_id)
                                if st == "completed":
                                    if item_key.startswith("season:"):
                                        eps = req_json(f"{SONARR_URL}/api/v3/episode?seriesId={entry['series_id']}", SONARR_KEY) or []
                                        ep_has = {e.get("id"): bool(e.get("hasFile")) for e in eps}
                                        eids = [eid for sf in (entry.get("succeeded_files") or (entry.get("chosen") or {}).get("files") or []) for eid in (sf.get("episode_ids") or [])]
                                        if eids and any(ep_has.get(eid) for eid in eids):
                                            entry["status"] = "imported"
                                            log.info("[%s] Season import verified via command %s", item_key, cmd_id)
                                        else:
                                            cmd_failed_err = f"Command {cmd_id} completed but 0 episodes haveFile=True"
                                    else:
                                        ep = f"{base_url}/api/v3/movie/{raw_id}" if is_movie else f"{base_url}/api/v3/episode/{raw_id}"
                                        obj = req_json(ep, akey) or {}
                                        if obj.get("hasFile"):
                                            entry["status"] = "imported"
                                            log.info("[%s] Import verified via command %s (hasFile=True)", item_key, cmd_id)
                                        else:
                                            log.warning("[%s] Command %s completed but hasFile=False", item_key, cmd_id)
                                            cmd_failed_err = f"Command {cmd_id} completed but hasFile=False"
                                elif st in ("pending", "running"):
                                    log.info("[%s] Command %s still active (%s), waiting", item_key, cmd_id, st)
                                else:
                                    log.warning("[%s] Command %s ended with status=%s", item_key, cmd_id, st)
                                    cmd_failed_err = f"Command {cmd_id} ended with status={st}"
                            except Exception as e:
                                log.warning("[%s] Error checking command %s: %s", item_key, cmd_id, e)
                        entry["missing_transfer_cycles"] = 0
                        if cmd_failed_err:
                            raise DefinitiveError(cmd_failed_err)
                    elif current_status in ("queued", "downloading"):
                        log.warning("[%s] Transfer not seen for %d cycles, returning to searching", item_key, missing_count)
                        entry["status"] = "searching"
                        entry["missing_transfer_cycles"] = 0
                        changed = True
                    else:
                        entry["missing_transfer_cycles"] = 0
                continue
            else:
                entry["missing_transfer_cycles"] = 0
            if pack_files:
                u_name = chosen.get("username")
                p_matches = [(pf, tmap.get(f"{u_name}:{pf['filename']}")) for pf in pack_files]
                p_states = [(pf, m[0], (m[1].get("state") or ""), m[1].get("id")) for pf, m in p_matches if m]
                if any("InProgress" in st for _, _, st, _ in p_states) and entry["status"] != "downloading":
                    entry["status"] = "downloading"
                    changed = True
                if any(st == "Queued, Remotely" for _, _, st, _ in p_states):
                    enq_dt = parse_iso(chosen.get("enqueued_at"))
                    if enq_dt and (now_utc() - enq_dt) > timedelta(hours=MAX_QUEUE_HOURS):
                        log.warning("[%s] Pack queued > %.1fh, cancelling %s", item_key, MAX_QUEUE_HOURS, _cand_bad_key(chosen))
                        for _, _, _, xtid in p_states:
                            cancel_slskd_transfer(chosen, xtid)
                        entry.setdefault("bad_candidates", []).append(_cand_bad_key(chosen))
                        try_next_or_fail(item_key, entry, state)
                        changed = True
                    continue
                if any(not st.startswith("Completed") for _, _, st, _ in p_states):
                    continue
                succeeded = [pf for pf, _, st, _ in p_states if st == "Completed, Succeeded"]
                if not succeeded:
                    log.warning("[%s] Season pack failed for %s", item_key, _cand_bad_key(chosen))
                    entry.setdefault("bad_candidates", []).append(_cand_bad_key(chosen))
                    try_next_or_fail(item_key, entry, state)
                    changed = True
                    continue
                first_dpath = next(dp for pf, dp, st, _ in p_states if st == "Completed, Succeeded")
                if DRY_RUN:
                    log.info("[DRY_RUN] Would ManualImport %s (%d files) from %s", item_key, len(succeeded), to_arr_folder(first_dpath))
                    continue
                if entry["status"] in ("queued", "downloading"):
                    entry["succeeded_files"] = succeeded
                    trigger_manual_import(item_key, entry, first_dpath)
                    changed = True
                if entry["status"] == "importing":
                    verify_imported(item_key, entry)
                    changed = True
                continue
            dpath, fobj = match
            fstate = fobj.get("state") or ""
            if fstate == "Completed, Succeeded":
                if DRY_RUN:
                    log.info("[DRY_RUN] Would ManualImport %s from %s", item_key, to_arr_folder(dpath))
                    continue
                if entry["status"] in ("queued", "downloading"):
                    trigger_manual_import(item_key, entry, dpath)
                    changed = True
                if entry["status"] == "importing":
                    verify_imported(item_key, entry)
                    changed = True
            elif fstate == "Queued, Remotely":
                enq_dt = parse_iso(chosen.get("enqueued_at"))
                if enq_dt and (now_utc() - enq_dt) > timedelta(hours=MAX_QUEUE_HOURS):
                    log.warning("[%s] Queued > %.1fh, cancelling %s", item_key, MAX_QUEUE_HOURS, tkey)
                    cancel_slskd_transfer(chosen, tid)
                    entry.setdefault("bad_candidates", []).append(tkey)
                    try_next_or_fail(item_key, entry, state)
                    changed = True
            elif fstate.startswith("Completed") or any(x in fstate for x in ("Errored", "Cancelled", "TimedOut", "Rejected", "Aborted")):
                log.warning("[%s] Transfer failed (%s) for %s", item_key, fstate, tkey)
                entry.setdefault("bad_candidates", []).append(tkey)
                try_next_or_fail(item_key, entry, state)
                changed = True
            elif "InProgress" in fstate and entry["status"] != "downloading":
                entry["status"] = "downloading"
                changed = True
        except (urllib.error.URLError, TimeoutError, HttpStatusError) as e:
            is_transient = False
            is_config_error = False
            if isinstance(e, HttpStatusError):
                if 400 <= e.code < 600:
                    is_transient = True
                if 400 <= e.code < 500 and e.code not in (408, 429):
                    is_config_error = True
            elif isinstance(e, (urllib.error.URLError, TimeoutError)):
                is_transient = True
            if is_transient:
                if is_config_error:
                    log.warning("[%s] Config error (HTTP %s) during check_imports: %s (will retry next cycle, candidate preserved)", item_key, e.code, e)
                else:
                    log.warning("[%s] Transient error during check_imports: %s (will retry next cycle)", item_key, e)
            else:
                log.exception("[%s] Definitive error during check_imports", item_key)
                chosen = entry.get("chosen") or {}
                if chosen:
                    entry.setdefault("bad_candidates", []).append(f"{chosen.get('username')}:{chosen.get('filename')}")
                try_next_or_fail(item_key, entry, state)
                changed = True
        except DefinitiveError as e:
            log.warning("[%s] Definitive error during check_imports: %s", item_key, e)
            chosen = entry.get("chosen") or {}
            if chosen:
                entry.setdefault("bad_candidates", []).append(_cand_bad_key(chosen))
            try_next_or_fail(item_key, entry, state)
            changed = True
        except Exception:
            log.exception("[%s] Unexpected error during check_imports (treating as transient)", item_key)
    if changed:
        save_state(state)

def try_next_or_fail(item_key, entry, state):
    bad = set(entry.get("bad_candidates") or [])
    remaining = [c for c in (entry.get("candidates") or []) if _cand_bad_key(c) not in bad]
    entry["candidates"] = remaining
    if remaining and not DRY_RUN:
        for cand in list(remaining):
            res = enqueue_candidate(item_key, entry, cand, state)
            if res == "ok":
                return
            if res == "transient":
                entry["status"] = "searching"
                return
    attempts = to_int(entry.get("attempts"), 0) + 1
    entry["attempts"] = attempts
    entry["status"] = "failed"
    delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
    entry["next_try"] = (now_utc() + timedelta(seconds=delay)).isoformat()

def set_no_match(entry):
    attempts = to_int(entry.get("attempts"), 0) + 1
    entry["attempts"] = attempts
    entry["status"] = "no_match"
    delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
    entry["next_try"] = (now_utc() + timedelta(seconds=delay)).isoformat()

def fetch_all_missing(base_url, key, extra=""):
    records, page = [], 1
    while True:
        data = req_json(f"{base_url}/api/v3/wanted/missing?page={page}&pageSize=100{extra}", key) or {}
        batch = data.get("records") or []
        records.extend(batch)
        if len(records) >= to_int(data.get("totalRecords"), 0) or not batch:
            break
        page += 1
    return records

def _get_skip_reason(item_key, entry, arr_queue_ids, active_slskd_keys):
    if entry:
        st = entry.get("status")
        if st in ("enqueuing", "queued", "downloading", "importing", "imported"):
            return f"status={st}"
        nt = parse_iso(entry.get("next_try"))
        if nt and now_utc() < nt:
            return f"backoff until {nt.isoformat()}"
        chosen = entry.get("chosen") or {}
        if f"{chosen.get('username')}:{chosen.get('filename')}" in active_slskd_keys:
            return "active transfer in slskd"
    if item_key in arr_queue_ids:
        return "in Radarr/Sonarr queue"
    return None

def run_explain():
    if is_paused():
        log.info("[PAUSED] %s exists; skipping --explain", PAUSE_FILE)
        return
    state = load_state(read_only=True)
    log.info("--- Explain mode started (READ-ONLY, TAG_OPT_IN=%r, ALLOWLIST=%s, SEARCHES_PER_HOUR=%d) ---",
             TAG_OPT_IN or "NONE", sorted(ALLOWLIST_IDS) if ALLOWLIST_IDS else "NONE", SEARCHES_PER_HOUR)
    if not TAG_OPT_IN and not ALLOWLIST_IDS:
        log.info("[EXPLAIN] Closed default: TAG_OPT_IN and ALLOWLIST_IDS are both empty; nothing to do.")
        return
    if not slskd_is_connected():
        log.warning("[EXPLAIN] slskd is not connected/logged in to Soulseek; skipping searches")
        return

    active_count = sum(1 for v in state["items"].values() if v.get("status") in ("enqueuing", "queued", "downloading"))
    if active_count >= MAX_ACTIVE_DOWNLOADS:
        log.info("[EXPLAIN] Active downloads (%d) >= MAX_ACTIVE_DOWNLOADS (%d); would skip searches", active_count, MAX_ACTIVE_DOWNLOADS)
        return

    radarr_tag_id = fetch_tag_id(RADARR_URL, RADARR_KEY, TAG_OPT_IN)
    sonarr_tag_id = fetch_tag_id(SONARR_URL, SONARR_KEY, TAG_OPT_IN)
    radarr_q = {f"movie:{q.get('movieId')}" for q in ((req_json(f"{RADARR_URL}/api/v3/queue?pageSize=200", RADARR_KEY) or {}).get("records") or []) if q.get("movieId")}
    sonarr_q = {f"episode:{q.get('episodeId')}" for q in ((req_json(f"{SONARR_URL}/api/v3/queue?pageSize=200", SONARR_KEY) or {}).get("records") or []) if q.get("episodeId")}
    active_slskd = set(index_slskd_transfers(req_json(f"{SLSKD_URL}/api/v0/transfers/downloads", SLSKD_KEY) or []).keys())

    movies = fetch_all_missing(RADARR_URL, RADARR_KEY)
    eligible_movies = []
    for m in movies:
        key = f"movie:{m['id']}"
        if not is_item_opted_in(key, m["id"], m.get("tags"), radarr_tag_id):
            continue
        skip_reason = _get_skip_reason(key, state["items"].get(key), radarr_q, active_slskd)
        if skip_reason:
            log.info("[EXPLAIN SKIP] %s -> %s", key, skip_reason)
            continue
        last_s = (state["items"].get(key) or {}).get("last_searched") or ""
        eligible_movies.append((last_s, m))
    eligible_movies.sort(key=lambda x: x[0])
    log.info("[EXPLAIN RADARR] total_missing=%d | eligible=%d | inspecting=%d", len(movies), len(eligible_movies), min(len(eligible_movies), MAX_ITEMS))
    reject_counts = Counter()

    for _, m in eligible_movies[:MAX_ITEMS]:
        if STOP_EVENT.is_set() or is_paused():
            break
        key = f"movie:{m['id']}"
        variants = build_title_variants(m)
        year = to_int(m.get("year"), 0) or None
        bad_set = set((state["items"].get(key) or {}).get("bad_candidates") or [])
        log.info("[EXPLAIN ITEM] %s | year=%s | variants=%s", key, year, variants)
        try:
            for vt in variants:
                q = f"{vt} {year}".strip() if year else vt
                res = slskd_search(q, read_only=True)
                orig_lang = ((m.get("originalLanguage") or {}).get("name") or "").lower()
                cands, expl = evaluate_candidates(res, MIN_MOVIE_BYTES, [vt], year=year, bad_set=bad_set, max_bytes=MAX_MOVIE_BYTES, orig_lang=orig_lang)
                log.info("[EXPLAIN SEARCH] %s query='%s' -> peers=%d, video_results=%d, accepted=%d",
                         key, q, len(res), len(expl), len(cands))
                for ex in expl:
                    if ex["accepted"]:
                        log.info("  [ACCEPT] user=%s size=%.1fMB slot=%s q=%s speed=%.2fMB/s | matched_title='%s' matched_year='%s' | path='%s'",
                                 ex["username"], ex["size_mb"], ex["free"], ex["queue"], ex["speed_mbps"],
                                 ex["matched_variant"], ex["matched_year"], ex["path"])
                    else:
                        reject_counts[ex["reason"]] += 1
                        log.info("  [REJECT] user=%s size=%.1fMB slot=%s q=%s | reason=%s | path='%s'",
                                 ex["username"], ex["size_mb"], ex["free"], ex["queue"], ex["reason"], ex["path"])
                for idx, c in enumerate(cands[:5], 1):
                    log.info("[EXPLAIN PICK #%d] user=%s size=%.1fMB q=%s speed=%.2fMB/s path=%s",
                             idx, c["username"], c["size_mb"], c["queue"], c["speed_mbps"], c["filename"].replace("\\", "/"))
                if cands:
                    break
        except SearchRateLimitError as e:
            log.warning("[EXPLAIN RATE LIMIT] %s", e)
            break

    eps = fetch_all_missing(SONARR_URL, SONARR_KEY, "&includeSeries=true")
    eligible_eps = []
    for e in eps:
        key = f"episode:{e['id']}"
        snum_e = to_int(e.get("seasonNumber"), 0)
        if snum_e == 0:
            continue
        sid_e = e.get("seriesId")
        series_tags = (e.get("series") or {}).get("tags")
        if not is_item_opted_in(key, e["id"], series_tags, sonarr_tag_id, extra_keys=(f"season:{sid_e}:{snum_e}", f"series:{sid_e}")):
            continue
        skip_reason = _get_skip_reason(key, state["items"].get(key), sonarr_q, active_slskd)
        if skip_reason:
            log.info("[EXPLAIN SKIP] %s -> %s", key, skip_reason)
            continue
        last_s = (state["items"].get(key) or {}).get("last_searched") or ""
        eligible_eps.append((last_s, e))
    eligible_eps.sort(key=lambda x: x[0])
    ex_seasons = {}
    for _, e in eligible_eps:
        ex_seasons.setdefault((e.get("seriesId"), to_int(e.get("seasonNumber"), 0)), []).append(e)
    log.info("[EXPLAIN SONARR] total_missing=%d | eligible=%d | seasons=%d | inspecting=%d", len(eps), len(eligible_eps), len(ex_seasons), min(len(eligible_eps), MAX_ITEMS))

    for (sid_e, snum_e), grp_eps in list(ex_seasons.items())[:MAX_ITEMS]:
        if len(grp_eps) < 2 or STOP_EVENT.is_set() or is_paused():
            continue
        skey = f"season:{sid_e}:{snum_e}"
        series = grp_eps[0].get("series") or {}
        variants = build_title_variants(series)
        bad_set = set((state["items"].get(skey) or {}).get("bad_candidates") or [])
        log.info("[EXPLAIN SEASON] %s | S%02d (%d missing eps) | variants=%s", skey, snum_e, len(grp_eps), variants)
        try:
            for vt in variants:
                found = False
                for q in (f"{vt} S{snum_e:02d}", f"{vt} Season {snum_e}"):
                    res = slskd_search(q, read_only=True)
                    orig_lang = ((series.get("originalLanguage") or {}).get("name") or "").lower()
                    cands, expl = evaluate_season_packs(res, MIN_EPISODE_BYTES, [vt], snum_e, grp_eps, bad_set=bad_set, max_bytes=MAX_EPISODE_BYTES, orig_lang=orig_lang)
                    log.info("[EXPLAIN SEARCH] %s query='%s' -> peers=%d, pack_results=%d, accepted=%d",
                             skey, q, len(res), len(expl), len(cands))
                    for idx, c in enumerate(cands[:5], 1):
                        log.info("[EXPLAIN SEASON PICK #%d] user=%s eps=%d size=%.1fMB q=%s speed=%.2fMB/s folder=%s",
                                 idx, c["username"], c["matched_count"], c["size_mb"], c["queue"], c["speed_mbps"], c["folder"])
                    if cands:
                        found = True
                        break
                if found:
                    break
        except SearchRateLimitError as err:
            log.warning("[EXPLAIN RATE LIMIT] %s", err)
            break

    for _, e in eligible_eps[:MAX_ITEMS]:
        if STOP_EVENT.is_set() or is_paused():
            break
        key = f"episode:{e['id']}"
        series = e.get("series") or {}
        variants = build_title_variants(series)
        snum, enum = to_int(e.get("seasonNumber"), 0), to_int(e.get("episodeNumber"), 0)
        bad_set = set((state["items"].get(key) or {}).get("bad_candidates") or [])
        log.info("[EXPLAIN ITEM] %s | S%02dE%02d | variants=%s", key, snum, enum, variants)
        try:
            for vt in variants:
                found = False
                for q in (f"{vt} S{snum:02d}E{enum:02d}", f"{vt} {snum}x{enum:02d}"):
                    res = slskd_search(q, read_only=True)
                    orig_lang = ((series.get("originalLanguage") or {}).get("name") or "").lower()
                    cands, expl = evaluate_candidates(res, MIN_EPISODE_BYTES, [vt], season=snum, episode=enum, bad_set=bad_set, max_bytes=MAX_EPISODE_BYTES, orig_lang=orig_lang)
                    log.info("[EXPLAIN SEARCH] %s query='%s' -> peers=%d, video_results=%d, accepted=%d",
                             key, q, len(res), len(expl), len(cands))
                    for ex in expl:
                        if ex["accepted"]:
                            log.info("  [ACCEPT] user=%s size=%.1fMB slot=%s q=%s speed=%.2fMB/s | matched_title='%s' | path='%s'",
                                     ex["username"], ex["size_mb"], ex["free"], ex["queue"], ex["speed_mbps"],
                                     ex["matched_variant"], ex["path"])
                        else:
                            reject_counts[ex["reason"]] += 1
                            log.info("  [REJECT] user=%s size=%.1fMB slot=%s q=%s | reason=%s | path='%s'",
                                     ex["username"], ex["size_mb"], ex["free"], ex["queue"], ex["reason"], ex["path"])
                    for idx, c in enumerate(cands[:5], 1):
                        log.info("[EXPLAIN PICK #%d] user=%s size=%.1fMB q=%s speed=%.2fMB/s path=%s",
                                 idx, c["username"], c["size_mb"], c["queue"], c["speed_mbps"], c["filename"].replace("\\", "/"))
                    if cands:
                        found = True
                        break
                if found:
                    break
        except SearchRateLimitError as e:
            log.warning("[EXPLAIN RATE LIMIT] %s", e)
            break

    log.info("[EXPLAIN SUMMARY] total_rejected=%d | reasons=%s", sum(reject_counts.values()), dict(reject_counts))

def run_cycle():
    if is_paused():
        log.info("[PAUSED] %s exists; skipping cycle", PAUSE_FILE)
        return
    if not check_data_writable():
        log.error("Skipping cycle because data directory is not writable")
        return
    write_heartbeat()
    state = load_state()
    log.info("--- Cycle started (DRY_RUN=%s, TAG_OPT_IN=%r, ALLOWLIST=%s) ---",
             DRY_RUN, TAG_OPT_IN or "NONE", sorted(ALLOWLIST_IDS) if ALLOWLIST_IDS else "NONE")
    try:
        check_imports(state)
    except Exception:
        log.exception("Unhandled error in check_imports")
    if not TAG_OPT_IN and not ALLOWLIST_IDS:
        log.info("[IDLE] Closed default: TAG_OPT_IN and ALLOWLIST_IDS are both empty; skipping searches")
        return
    if not DRY_RUN and not slskd_is_connected():
        log.warning("slskd is not connected/logged in to Soulseek; skipping searches")
        return
    active_count = sum(1 for v in state["items"].values() if v.get("status") in ("enqueuing", "queued", "downloading"))
    if not DRY_RUN and active_count >= MAX_ACTIVE_DOWNLOADS:
        log.info("[LIMIT] active_count=%d >= MAX_ACTIVE_DOWNLOADS=%d; skipping searches", active_count, MAX_ACTIVE_DOWNLOADS)
        return

    radarr_tag_id = fetch_tag_id(RADARR_URL, RADARR_KEY, TAG_OPT_IN)
    sonarr_tag_id = fetch_tag_id(SONARR_URL, SONARR_KEY, TAG_OPT_IN)
    radarr_q = {f"movie:{q.get('movieId')}" for q in ((req_json(f"{RADARR_URL}/api/v3/queue?pageSize=200", RADARR_KEY) or {}).get("records") or []) if q.get("movieId")}
    sonarr_q = {f"episode:{q.get('episodeId')}" for q in ((req_json(f"{SONARR_URL}/api/v3/queue?pageSize=200", SONARR_KEY) or {}).get("records") or []) if q.get("episodeId")}
    active_slskd = set(index_slskd_transfers(req_json(f"{SLSKD_URL}/api/v0/transfers/downloads", SLSKD_KEY) or []).keys())

    movies = fetch_all_missing(RADARR_URL, RADARR_KEY)
    eligible_movies = []
    for m in movies:
        key = f"movie:{m['id']}"
        if not is_item_opted_in(key, m["id"], m.get("tags"), radarr_tag_id):
            log.debug("[SKIP] %s not opted-in (tag/allowlist)", key)
            continue
        skip_reason = _get_skip_reason(key, state["items"].get(key), radarr_q, active_slskd)
        if skip_reason:
            log.info("[SKIP] %s -> %s", key, skip_reason)
            continue
        last_s = (state["items"].get(key) or {}).get("last_searched") or ""
        eligible_movies.append((last_s, m))
    eligible_movies.sort(key=lambda x: x[0])
    log.info("[RADARR] total_missing=%d | eligible=%d | processing=%d", len(movies), len(eligible_movies), min(len(eligible_movies), MAX_ITEMS))

    rate_limited = False
    for _, m in eligible_movies[:MAX_ITEMS]:
        if STOP_EVENT.is_set() or is_paused() or (not DRY_RUN and active_count >= MAX_ACTIVE_DOWNLOADS):
            break
        key = f"movie:{m['id']}"
        entry = state["items"].setdefault(key, {"status": "searching", "attempts": 0, "bad_candidates": []})
        try:
            entry["status"] = "searching"
            entry["last_searched"] = now_iso()
            variants = build_title_variants(m)
            year = to_int(m.get("year"), 0) or None
            bad_set = set(entry.get("bad_candidates") or [])
            cands = []
            for vt in variants:
                q = f"{vt} {year}".strip() if year else vt
                res = slskd_search(q)
                orig_lang = ((m.get("originalLanguage") or {}).get("name") or "").lower()
                cands = pick_candidates(res, MIN_MOVIE_BYTES, [vt], year=year, bad_set=bad_set, max_bytes=MAX_MOVIE_BYTES, orig_lang=orig_lang)
                if cands:
                    break
            entry["candidates"] = cands
            if cands:
                best = cands[0]
                log.info("[MATCH MOVIE] %s '%s' -> %s (%s MB, user=%s, slot=%s, q=%s, %s MB/s)", key, variants[0], best["filename"], best["size_mb"], best["username"], best["free"], best["queue"], best["speed_mbps"])
                if not DRY_RUN:
                    for c in cands:
                        if not has_enough_diskspace(c["size"]):
                            continue
                        res = enqueue_candidate(key, entry, c, state)
                        if res == "ok":
                            active_count += 1
                            break
                        if res == "transient":
                            entry["status"] = "searching"
                            break
                    else:
                        set_no_match(entry)
                else:
                    set_no_match(entry)
                    entry["status"] = "dry_run_match"
            elif _consecutive_empty_searches >= 3:
                log.warning("[%s] %d consecutive empty slskd searches; possible zombie session, skipping backoff", key, _consecutive_empty_searches)
                entry["status"] = "searching"
            else:
                log.info("[NO MATCH MOVIE] %s '%s'", key, variants[0])
                set_no_match(entry)
            save_state(state)
            write_heartbeat()
        except SearchRateLimitError as e:
            log.warning("[%s] %s; stopping searches for this cycle", key, e)
            rate_limited = True
            break
        except Exception:
            log.exception("[%s] Error processing movie", key)
            write_heartbeat()

    if rate_limited or is_paused():
        return

    eps = fetch_all_missing(SONARR_URL, SONARR_KEY, "&includeSeries=true")
    eligible_eps = []
    season_groups = {}
    for e in eps:
        key = f"episode:{e['id']}"
        snum_e = to_int(e.get("seasonNumber"), 0)
        if snum_e == 0:
            continue
        sid_e = e.get("seriesId")
        series_tags = (e.get("series") or {}).get("tags")
        if not is_item_opted_in(key, e["id"], series_tags, sonarr_tag_id, extra_keys=(f"season:{sid_e}:{snum_e}", f"series:{sid_e}")):
            log.debug("[SKIP] %s not opted-in (tag/allowlist)", key)
            continue
        skey = f"season:{sid_e}:{snum_e}"
        s_entry = state["items"].get(skey)
        if s_entry and s_entry.get("status") in ("enqueuing", "queued", "downloading", "importing"):
            log.info("[SKIP] %s -> active season pack %s (%s)", key, skey, s_entry.get("status"))
            continue
        skip_reason = _get_skip_reason(key, state["items"].get(key), sonarr_q, active_slskd)
        if skip_reason:
            log.info("[SKIP] %s -> %s", key, skip_reason)
            continue
        last_s = (state["items"].get(key) or {}).get("last_searched") or ""
        eligible_eps.append((last_s, e))
        season_groups.setdefault((sid_e, snum_e), []).append(e)
    eligible_eps.sort(key=lambda x: x[0])
    log.info("[SONARR] total_missing=%d | eligible=%d | seasons=%d | processing=%d", len(eps), len(eligible_eps), len(season_groups), min(len(eligible_eps), MAX_ITEMS))

    handled_seasons = set()
    processed_items = 0
    for (sid_e, snum_e), grp_eps in sorted(season_groups.items(), key=lambda kv: (state["items"].get(f"season:{kv[0][0]}:{kv[0][1]}") or {}).get("last_searched") or ""):
        if processed_items >= MAX_ITEMS or STOP_EVENT.is_set() or is_paused() or (not DRY_RUN and active_count >= MAX_ACTIVE_DOWNLOADS):
            break
        if len(grp_eps) < 2:
            continue
        skey = f"season:{sid_e}:{snum_e}"
        s_skip = _get_skip_reason(skey, state["items"].get(skey), sonarr_q, active_slskd)
        if s_skip:
            continue
        processed_items += 1
        s_entry = state["items"].setdefault(skey, {"status": "searching", "attempts": 0, "bad_candidates": [], "series_id": sid_e, "season": snum_e})
        s_entry["series_id"] = sid_e
        s_entry["season"] = snum_e
        try:
            s_entry["status"] = "searching"
            s_entry["last_searched"] = now_iso()
            series = grp_eps[0].get("series") or {}
            variants = build_title_variants(series)
            bad_set = set(s_entry.get("bad_candidates") or [])
            cands = []
            for vt in variants:
                for q in (f"{vt} S{snum_e:02d}", f"{vt} Season {snum_e}"):
                    res = slskd_search(q)
                    orig_lang = ((series.get("originalLanguage") or {}).get("name") or "").lower()
                    cands, _ = evaluate_season_packs(res, MIN_EPISODE_BYTES, [vt], snum_e, grp_eps, bad_set=bad_set, max_bytes=MAX_EPISODE_BYTES, orig_lang=orig_lang)
                    if cands:
                        break
                if cands:
                    break
            s_entry["candidates"] = cands
            if cands:
                best = cands[0]
                log.info("[MATCH SEASON] %s '%s S%02d' -> %s (%d eps, %s MB, user=%s, q=%s, %s MB/s)",
                         skey, variants[0], snum_e, best["folder"], best["matched_count"], best["size_mb"], best["username"], best["queue"], best["speed_mbps"])
                if not DRY_RUN:
                    for c in cands:
                        if not has_enough_diskspace(c["size"]):
                            continue
                        res = enqueue_candidate(skey, s_entry, c, state)
                        if res == "ok":
                            active_count += 1
                            handled_seasons.add((sid_e, snum_e))
                            break
                        if res == "transient":
                            s_entry["status"] = "searching"
                            handled_seasons.add((sid_e, snum_e))
                            break
                    else:
                        set_no_match(s_entry)
                else:
                    set_no_match(s_entry)
                    s_entry["status"] = "dry_run_match"
                    handled_seasons.add((sid_e, snum_e))
            elif _consecutive_empty_searches >= 3:
                log.warning("[%s] %d consecutive empty slskd searches; possible zombie session, skipping backoff", skey, _consecutive_empty_searches)
                s_entry["status"] = "searching"
            else:
                log.info("[NO MATCH SEASON] %s '%s S%02d' -> falling back to episodes", skey, variants[0] if variants else "", snum_e)
                set_no_match(s_entry)
            save_state(state)
            write_heartbeat()
        except SearchRateLimitError as err:
            log.warning("[%s] %s; stopping searches for this cycle", skey, err)
            rate_limited = True
            break
        except Exception:
            log.exception("[%s] Error processing season", skey)
            write_heartbeat()

    if rate_limited or is_paused():
        return

    for _, e in eligible_eps:
        if processed_items >= MAX_ITEMS:
            break
        if (e.get("seriesId"), to_int(e.get("seasonNumber"), 0)) in handled_seasons:
            continue
        processed_items += 1
        if STOP_EVENT.is_set() or is_paused() or (not DRY_RUN and active_count >= MAX_ACTIVE_DOWNLOADS):
            break
        key = f"episode:{e['id']}"
        entry = state["items"].setdefault(key, {"status": "searching", "attempts": 0, "bad_candidates": [], "series_id": e.get("seriesId")})
        entry["series_id"] = e.get("seriesId")
        try:
            entry["status"] = "searching"
            entry["last_searched"] = now_iso()
            series = e.get("series") or {}
            variants = build_title_variants(series)
            snum, enum = to_int(e.get("seasonNumber"), 0), to_int(e.get("episodeNumber"), 0)
            bad_set = set(entry.get("bad_candidates") or [])
            cands = []
            for vt in variants:
                for q in (f"{vt} S{snum:02d}E{enum:02d}", f"{vt} {snum}x{enum:02d}"):
                    res = slskd_search(q)
                    orig_lang = ((series.get("originalLanguage") or {}).get("name") or "").lower()
                    cands = pick_candidates(res, MIN_EPISODE_BYTES, [vt], season=snum, episode=enum, bad_set=bad_set, max_bytes=MAX_EPISODE_BYTES, orig_lang=orig_lang)
                    if cands:
                        break
                if cands:
                    break
            entry["candidates"] = cands
            if cands:
                best = cands[0]
                log.info("[MATCH EP] %s '%s S%02dE%02d' -> %s (%s MB, user=%s, slot=%s, q=%s, %s MB/s)", key, variants[0], snum, enum, best["filename"], best["size_mb"], best["username"], best["free"], best["queue"], best["speed_mbps"])
                if not DRY_RUN:
                    for c in cands:
                        if not has_enough_diskspace(c["size"]):
                            continue
                        res = enqueue_candidate(key, entry, c, state)
                        if res == "ok":
                            active_count += 1
                            break
                        if res == "transient":
                            entry["status"] = "searching"
                            break
                    else:
                        set_no_match(entry)
                else:
                    set_no_match(entry)
                    entry["status"] = "dry_run_match"
            elif _consecutive_empty_searches >= 3:
                log.warning("[%s] %d consecutive empty slskd searches; possible zombie session, skipping backoff", key, _consecutive_empty_searches)
                entry["status"] = "searching"
            else:
                log.info("[NO MATCH EP] %s '%s S%02dE%02d'", key, variants[0] if variants else "", snum, enum)
                set_no_match(entry)
            save_state(state)
            write_heartbeat()
        except SearchRateLimitError as err:
            log.warning("[%s] %s; stopping searches for this cycle", key, err)
            break
        except Exception:
            log.exception("[%s] Error processing episode", key)
            write_heartbeat()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--explain", action="store_true", help="Read-only search/match diagnostics without enqueueing or writing state")
    args = parser.parse_args()
    preflight(read_only=args.explain)
    if args.explain:
        run_explain()
        sys.exit(0)
    log.info("SoulBridge started (DRY_RUN=%s, POLL_SECONDS=%s, IMPORT_MODE=%s)", DRY_RUN, POLL_SECONDS, IMPORT_MODE)
    if args.once:
        run_cycle()
        sys.exit(0)
    while not STOP_EVENT.is_set():
        try:
            run_cycle()
        except Exception:
            log.exception("Cycle aborted")
        STOP_EVENT.wait(POLL_SECONDS)
