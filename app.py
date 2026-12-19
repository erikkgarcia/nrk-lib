#!/usr/bin/env python3
"""nrk-lib: web UI for downloading NRK TV series and films into a media library
(Jellyfin, Plex, Emby, ...), with "follow" for new episodes.

Downloads are done by yt-dlp. Each library folder keeps a download archive
(.nrk-downloaded.txt), so nothing is fetched twice.

Standard library only (plus the yt-dlp and ffmpeg programs in the image).
All settings are environment variables; see README.md.
"""
import base64
import datetime as dt
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def env(name, default=""):
    return os.environ.get(name, default).strip()


CONFIG_DIR = env("CONFIG_DIR", "/config")
STATE_FILE = os.path.join(CONFIG_DIR, "state.json")
PORT = int(env("PORT", "8097"))
JELLYFIN_URL = env("JELLYFIN_URL", "http://jellyfin:8096").rstrip("/")
JELLYFIN_KEY = env("JELLYFIN_API_KEY")
FOLLOW_HOUR = int(env("FOLLOW_CHECK_HOUR", "7"))
# Phone alerts (optional): NTFY_URL = full topic URL, e.g. https://ntfy.sh/my-secret-topic
NTFY_URL = env("NTFY_URL")
NTFY_TOKEN = env("NTFY_TOKEN")
NTFY_CONF = env("NTFY_CONF")  # alternative: a file with NTFY_URL=... and NTFY_TOPIC=... lines
PUBLIC_URL = env("PUBLIC_URL")  # address shown in alerts, e.g. http://192.168.1.10:8097
PASSWORD = env("PASSWORD")  # optional; asks for it in the browser (any user name)
HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = env("NRKLIB_VERSION", "dev")


def ytdlp_version():
    try:
        with open("/etc/yt-dlp-version") as f:
            return f.read().strip()
    except OSError:
        return "?"


YTDLP_VERSION = ytdlp_version()

# Library folders inside the container. A library is only offered when its folder
# exists (is mounted), so nothing is ever written into the container itself.
# "jellyfin" = the same folder as Jellyfin sees it (only used to ask Jellyfin to scan).
_LIB_DEFAULTS = (
    ("kids", "KIDS_SHOWS", "/kids-shows", "Kids – TV shows", "series"),
    ("shows", "SHOWS", "/shows", "TV shows", "series"),
    ("kids-movies", "KIDS_MOVIES", "/kids-movies", "Kids – Movies", "program"),
    ("movies", "MOVIES", "/movies", "Movies", "program"),
)
LIBRARIES = {}
for _key, _env, _path, _name, _kind in _LIB_DEFAULTS:
    _p = env(_env + "_DIR", _path).rstrip("/") or _path
    LIBRARIES[_key] = {"name": env(_env + "_NAME", _name), "path": _p,
                       "jellyfin": env(_env + "_JELLYFIN_PATH", _p).rstrip("/"), "kind": _kind}
LIBRARIES = {k: v for k, v in LIBRARIES.items() if os.path.isdir(v["path"])}
QUALITIES = {
    "best": "",
    "1080p": "[height<=1080]",
    "720p": "[height<=720]",
    "540p": "[height<=540]",
}
AVAILABLE = {"available", "expires"}  # NRK availability.status values that can be downloaded
ARCHIVE_NAME = ".nrk-downloaded.txt"
TMP_NAME = ".nrk-lib-tmp"  # hidden, so media servers ignore half-finished files
ICONS = {"/icon.svg": ("icon.svg", "image/svg+xml"),
         "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
         "/favicon.ico": ("apple-touch-icon.png", "image/png")}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,120}$")
PRF_RE = re.compile(r"^[A-Za-z0-9]{6,40}$")
SEASON_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")
UA = "nrk-lib (home media server)"

lock = threading.RLock()
wake = threading.Event()
state = {"jobs": [], "follows": {}, "last_follow_check": None}
current = {"job": None, "proc": None}
_cache = {}


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg):
    print(f"{now()} {msg}", flush=True)


# ---------------------------------------------------------------- state
def load_state():
    global state
    try:
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    except FileNotFoundError:
        pass
    for j in state["jobs"]:  # jobs interrupted by a restart start again
        if j["status"] == "running":
            j["status"] = "queued"
            j["log"].append(f"{now()} Restarted after the service was restarted")


def save_state():
    with lock:
        done = [j for j in state["jobs"] if j["status"] not in ("queued", "running")]
        if len(done) > 60:
            drop = {j["id"] for j in done[:-60]}
            state["jobs"] = [j for j in state["jobs"] if j["id"] not in drop]
        data = json.dumps(state, ensure_ascii=False, indent=1)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- NRK
def http_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def nrk(path, cache_s=300):
    url = "https://psapi.nrk.no" + path
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < cache_s:
        return hit[1]
    data = http_json(url)
    _cache[url] = (time.time(), data)
    if len(_cache) > 200:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
            _cache.pop(k, None)
    return data


def parse_link(text):
    """('series', slug) / ('program', id) for a tv.nrk.no link, else None."""
    text = (text or "").strip()
    m = re.search(r"tv\.nrk\.no/program/([A-Za-z0-9]+)", text)
    if m and PRF_RE.match(m.group(1)):
        return ("program", m.group(1).upper())
    m = re.search(r"tv\.nrk\.no/serie/([a-z0-9-]+)", text)
    if m and SLUG_RE.match(m.group(1)):
        return ("series", m.group(1))
    return None


def slug_from_input(text):
    text = (text or "").strip()
    m = re.search(r"tv\.nrk\.no/serie/([a-z0-9-]+)", text)
    if m:
        return m.group(1)
    return text if SLUG_RE.match(text) else None


def best_image(images, want=960):
    images = [i for i in (images or []) if i.get("url")]
    if not images:
        return None
    images.sort(key=lambda i: abs(i.get("width", 0) - want))
    return images[0]["url"]


def search(q):
    data = nrk("/search?" + urllib.parse.urlencode({"q": q, "maxResultsPerPage": 30}), cache_s=120)
    out, seen = [], set()
    for h in data.get("hits", []):
        hit = h.get("hit", {})
        url = hit.get("url", "")
        if h.get("type") in ("serie", "series") and url.startswith("serie/"):
            kind, key = "series", url.split("/")[1]
        elif h.get("type") == "program" and url.startswith("program/"):
            kind, key = "program", url.split("/")[1]
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        imgs = [{"url": i.get("imageUrl"), "width": i.get("pixelWidth", 0)}
                for i in (hit.get("image") or {}).get("webImages", [])]
        out.append({"kind": kind, "slug": key, "title": hit.get("title"), "description": hit.get("description"),
                    "image": best_image(imgs, 300)})
    return out


def read_archive(lib):
    try:
        with open(os.path.join(LIBRARIES[lib]["path"], ARCHIVE_NAME)) as f:
            return {line.split()[1] for line in f if line.startswith("nrk ") and len(line.split()) > 1}
    except FileNotFoundError:
        return set()


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name or "").strip().rstrip(".")
    return re.sub(r"\s+", " ", name) or "Ukjent"


def show_folder(lib, title):
    """Existing folder for this show (any letter case), else the clean NRK title."""
    want = safe_name(title)
    try:
        for d in os.listdir(LIBRARIES[lib]["path"]):
            if d.lower() == want.lower() and os.path.isdir(os.path.join(LIBRARIES[lib]["path"], d)):
                return d
    except FileNotFoundError:
        pass
    return want


def season_episodes(slug, season):
    eps = (season.get("_embedded") or {}).get("episodes")
    if eps is None:
        href = season["_links"]["self"]["href"]
        d = nrk(href)
        emb = d.get("_embedded") or {}
        eps = emb.get("episodes") or emb.get("instalments") or []
    if isinstance(eps, dict):
        eps = (eps.get("_embedded") or {}).get("episodes", [])
    return eps


def series_info(slug, lib):
    d = nrk(f"/tv/catalog/series/{slug}")
    stype = d.get("seriesType") or next((k for k in ("sequential", "standard", "news") if k in d), "?")
    meta = d.get("sequential") or d.get("standard") or d.get("news") or {}
    title = (meta.get("titles") or {}).get("title") or slug
    seasons_raw = (d.get("_embedded") or {}).get("seasons", [])
    archive = read_archive(lib)
    in_lib = [k for k in LIBRARIES if LIBRARIES[k]["kind"] == "series" and os.path.isdir(os.path.join(LIBRARIES[k]["path"], show_folder(k, title)))]
    poster = None
    seasons = []
    supported = stype == "sequential"
    for s in seasons_raw:
        sid = s["_links"]["self"]["href"].rstrip("/").split("/")[-1]
        poster = poster or best_image(s.get("posterImage"))
        if not supported:
            seasons.append({"id": sid, "title": (s.get("titles") or {}).get("title")})
            continue
        eps = season_episodes(slug, s)
        avail = [e for e in eps if (e.get("availability") or {}).get("status") in AVAILABLE]
        coming = [e for e in eps if (e.get("availability") or {}).get("status") == "coming"]
        have = [e for e in eps if e.get("prfId") in archive]
        todo = [e["prfId"] for e in avail if e.get("prfId") not in archive]
        seasons.append({
            "id": sid, "title": (s.get("titles") or {}).get("title"), "number": s.get("sequenceNumber"),
            "total": len(eps), "available": len(avail), "coming": len(coming),
            "downloaded": len(have), "todo": todo,
            "episodes": [{"prf": e.get("prfId"), "title": (e.get("titles") or {}).get("title"),
                          "status": (e.get("availability") or {}).get("status"),
                          "label": (e.get("availability") or {}).get("label"),
                          "downloaded": e.get("prfId") in archive} for e in eps],
        })
    return {
        "slug": slug, "title": title, "description": (meta.get("titles") or {}).get("subtitle"),
        "type": stype, "supported": supported, "library": lib, "in_libraries": in_lib,
        "folder": show_folder(lib, title), "poster": poster or best_image(meta.get("image")),
        "seasons": seasons, "following": state["follows"].get(slug),
    }


def movie_name(title, year):
    """Film folder/file name like Radarr's: 'Title - Subtitle (2025)'."""
    name = safe_name(re.sub(r"\s*:\s*", " - ", title or ""))
    return f"{name} ({year})" if year else name


def program_data(prf):
    return nrk(f"/tv/catalog/programs/{prf}")


def default_program_library(d):
    cat = (((d.get("moreInformation") or {}).get("category")) or {}).get("id")
    want = "kids-movies" if cat == "barn" else "movies"
    return want if want in LIBRARIES else first_library("program")


def first_library(kind):
    return next((k for k, v in LIBRARIES.items() if v["kind"] == kind), None)


def program_info(prf, lib=None):
    d = program_data(prf)
    lib = lib or default_program_library(d)
    if lib is None:
        raise ValueError("No movie library is set up (see README: MOVIES_DIR / KIDS_MOVIES_DIR).")
    pi = d.get("programInformation") or {}
    mi = d.get("moreInformation") or {}
    title = (pi.get("titles") or {}).get("title") or prf
    year = mi.get("productionYear")
    avail = pi.get("availability") or {}
    usage = mi.get("usageRights") or {}
    return {
        "kind": "program", "id": prf, "title": title, "year": year,
        "description": (pi.get("titles") or {}).get("subtitle"),
        "original_title": mi.get("originalTitle"),
        "duration": (mi.get("duration") or {}).get("displayValue"),
        "rating": ((((mi.get("legalAge") or {}).get("body") or {}).get("rating")) or {}).get("displayValue"),
        "category": ((mi.get("category") or {}).get("displayValue")),
        "available": avail.get("status") in AVAILABLE, "status": avail.get("status"),
        "label": avail.get("label"),
        "available_to": ((usage.get("to") or {}).get("displayValue")),
        "library": lib, "default_library": default_program_library(d),
        "in_libraries": [k for k, v in LIBRARIES.items() if v["kind"] == "program" and prf in read_archive(k)],
        "folder": movie_name(title, year),
        "poster": best_image(d.get("posterImage")) or best_image(pi.get("image")),
    }


def enqueue_program(prf, lib, quality):
    info = program_info(prf, lib)
    if not info["available"]:
        raise ValueError(f"Not available on NRK right now ({info['label'] or info['status']}).")
    if prf in read_archive(lib):
        return None, info
    with lock:
        if any(j["status"] in ("queued", "running") and j.get("kind") == "program" and j["slug"] == prf
               and j["library"] == lib for j in state["jobs"]):
            return None, info
    job = new_job(prf, lib, quality, [{"prf": prf, "season": None, "status": "queued"}],
                  "manual", info["title"], info["folder"], kind="program")
    return job, info


# ---------------------------------------------------------------- jobs
def new_job(slug, lib, quality, items, source, title, folder, kind="series"):
    job = {"id": uuid.uuid4().hex[:10], "slug": slug, "kind": kind, "title": title, "folder": folder,
           "library": lib, "quality": quality, "source": source, "items": items,
           "status": "queued", "created": now(), "started": None, "finished": None,
           "index": 0, "ok": 0, "failed": 0, "progress": "", "log": []}
    with lock:
        state["jobs"].append(job)
    save_state()
    wake.set()
    return job


def enqueue(slug, lib, quality, season_ids=None, source="manual"):
    info = series_info(slug, lib)
    if not info["supported"]:
        raise ValueError("This kind of NRK series (news/date-based) is not supported yet.")
    with lock:
        queued = {(j["slug"], j["library"], it["prf"]) for j in state["jobs"]
                  if j["status"] in ("queued", "running") for it in j["items"]}
    items = []
    for s in info["seasons"]:
        if season_ids is not None and s["id"] not in season_ids:
            continue
        for prf in s["todo"]:
            if (slug, lib, prf) not in queued:
                items.append({"prf": prf, "season": s["id"], "status": "queued"})
    if not items:
        return None, info
    return new_job(slug, lib, quality, items, source, info["title"], info["folder"]), info


def job_log(job, line):
    with lock:
        job["log"].append(line)
        if len(job["log"]) > 400:
            del job["log"][:100]


def ytdlp_cmd(job, item):
    lib = LIBRARIES[job["library"]]
    q = QUALITIES.get(job["quality"], "")
    fmt = f"bv*{q}+ba[format_id!*=ynstolk]/bv*{q}+ba/b{q}/b"
    folder = job["folder"].replace("%", "%%")
    if job.get("kind") == "program":
        return [
            "yt-dlp", "--newline", "--no-colors", "--ignore-config",
            "--concurrent-fragments", "4", "-f", fmt,
            "--download-archive", os.path.join(lib["path"], ARCHIVE_NAME),
            "-P", lib["path"], "-P", "temp:" + os.path.join(lib["path"], TMP_NAME),
            "-o", f"{folder}/{folder}.%(ext)s",
            "--no-overwrites", "--continue",
            "--write-subs", "--sub-langs", "nb-ttv", "--embed-subs", "--embed-thumbnail",
            "--parse-metadata", "description:%(meta_comment)s", "--embed-metadata",
            "--progress-template", "download:[PROG] %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            f"https://tv.nrk.no/program/{item['prf']}",
        ]
    out = (f"{folder}/Season %(season_number)02d/"
           f"{folder} - S%(season_number)02dE%(episode_number)03d - %(episode)s.%(ext)s")
    url = f"https://tv.nrk.no/serie/{job['slug']}/sesong/{item['season']}/episode/{item['prf']}"
    return [
        "yt-dlp", "--newline", "--no-colors", "--ignore-config",
        "--concurrent-fragments", "4", "-f", fmt,
        "--download-archive", os.path.join(lib["path"], ARCHIVE_NAME),
        "-P", lib["path"], "-P", "temp:" + os.path.join(lib["path"], TMP_NAME), "-o", out,
        "--no-overwrites", "--continue",
        "--write-subs", "--sub-langs", "nb-ttv", "--embed-subs",
        "--write-thumbnail", "--convert-thumbnails", "jpg", "--embed-thumbnail",
        # same tags the old fix-metadata.sh made: title "39. Blekksprut", episode_id "Blekksprut"
        "--parse-metadata", "episode:%(meta_title)s",
        "--replace-in-metadata", "episode", r"^\d+\.\s*", "",
        "--parse-metadata", "episode:%(meta_episode_id)s",
        "--embed-metadata",
        "--progress-template", "download:[PROG] %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        url,
    ]


def run_item(job, item):
    cmd = ytdlp_cmd(job, item)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    with lock:
        current["proc"] = proc
    already = False
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("[PROG]"):
            pct, speed, eta = (line[6:].strip().split("|") + ["", "", ""])[:3]
            job["progress"] = f"{pct.strip()} · {speed.strip()} · {eta.strip()} left"
            continue
        if "has already been recorded in the archive" in line:
            already = True
        if line:
            job_log(job, line)
    rc = proc.wait()
    with lock:
        current["proc"] = None
    return rc, already


def xml_esc(t):
    return (str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def write_nfo(job):
    """movie.nfo with NRK's Norwegian title/year/plot, locked so Jellyfin won't replace it by a wrong match."""
    base = os.path.join(LIBRARIES[job["library"]]["path"], job["folder"])
    dest = os.path.join(base, "movie.nfo")
    if not os.path.isdir(base) or os.path.exists(dest):
        return
    try:
        i = program_info(job["slug"], job["library"])
        mins = re.match(r"(\d+)", i.get("duration") or "")
        nfo = ("<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<movie>\n"
               f"  <title>{xml_esc(i['title'])}</title>\n"
               f"  <originaltitle>{xml_esc(i.get('original_title') or i['title'])}</originaltitle>\n"
               + (f"  <year>{i['year']}</year>\n" if i.get("year") else "")
               + f"  <plot>{xml_esc(i.get('description'))}</plot>\n"
               + (f"  <runtime>{mins.group(1)}</runtime>\n" if mins else "")
               + (f"  <mpaa>{xml_esc(i['rating'])}</mpaa>\n" if i.get("rating") else "")
               + (f"  <genre>{xml_esc(i['category'])}</genre>\n" if i.get("category") else "")
               + f"  <studio>NRK</studio>\n  <uniqueid type=\"nrk\">{xml_esc(job['slug'])}</uniqueid>\n"
               "  <lockdata>true</lockdata>\n</movie>\n")
        with open(dest, "w") as f:
            f.write(nfo)
        job_log(job, "Saved movie.nfo")
    except Exception as e:
        job_log(job, f"movie.nfo: {e}")


def fetch_artwork(job):
    """poster.jpg / background (backdrop) for the show or film folder, only if missing."""
    base = os.path.join(LIBRARIES[job["library"]]["path"], job["folder"])
    if not os.path.isdir(base):
        return
    try:
        if job.get("kind") == "program":
            d = program_data(job["slug"])
            pics = (("poster.jpg", d.get("posterImage") or (d.get("programInformation") or {}).get("image"), 960),
                    ("backdrop.jpg", d.get("backdropImage") or (d.get("programInformation") or {}).get("image"), 1920))
        else:
            d = nrk(f"/tv/catalog/series/{job['slug']}")
            s0 = ((d.get("_embedded") or {}).get("seasons") or [{}])[0]
            pics = (("poster.jpg", s0.get("posterImage"), 960), ("background.jpg", s0.get("backdropImage"), 1920))
        for name, imgs, want in pics:
            dest = os.path.join(base, name)
            url = best_image(imgs, want)
            if url and url.startswith("https://") and not os.path.exists(dest):
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=30) as r, open(dest + ".tmp", "wb") as f:
                    f.write(r.read())
                os.replace(dest + ".tmp", dest)
                job_log(job, f"Saved {name}")
    except Exception as e:  # artwork is a nice-to-have
        job_log(job, f"Artwork: {e}")


def tell_jellyfin(job):
    if not JELLYFIN_KEY:
        return
    path = LIBRARIES[job["library"]]["jellyfin"] + "/" + job["folder"]
    body = json.dumps({"Updates": [{"Path": path, "UpdateType": "Created"}]}).encode()
    req = urllib.request.Request(JELLYFIN_URL + "/Library/Media/Updated", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f'MediaBrowser Token="{JELLYFIN_KEY}"'})
    try:
        urllib.request.urlopen(req, timeout=15).close()
        job_log(job, "Told Jellyfin to scan the show folder")
    except Exception as e:
        job_log(job, f"Jellyfin scan request failed: {e}")


def ntfy_target():
    """(topic URL, token) from NTFY_URL/NTFY_TOKEN, else from the NTFY_CONF file, else (None, None)."""
    if NTFY_URL:
        return NTFY_URL, NTFY_TOKEN
    if NTFY_CONF:
        conf = {}
        with open(NTFY_CONF) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    conf[k] = v.strip().strip('"')
        if conf.get("NTFY_URL") and conf.get("NTFY_TOPIC"):
            return conf["NTFY_URL"].rstrip("/") + "/" + conf["NTFY_TOPIC"], conf.get("NTFY_TOKEN", "")
    return None, None


def notify(title, msg):
    try:
        url, token = ntfy_target()
        if not url:
            return
        headers = {"Title": title.encode("utf-8").decode("latin-1", "replace"), "Tags": "tv"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=msg.encode(), method="POST", headers=headers)
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as e:
        log(f"ntfy failed: {e}")


def clean_tmp(job):
    """Remove half-finished files of this show (after cancel/failure), unless another job still uses them."""
    with lock:
        busy = any(j is not job and j["status"] in ("queued", "running") and j["library"] == job["library"]
                   and j["folder"] == job["folder"] for j in state["jobs"])
    if busy:
        return
    tmp = os.path.join(LIBRARIES[job["library"]]["path"], TMP_NAME)
    shutil.rmtree(os.path.join(tmp, job["folder"]), ignore_errors=True)
    try:
        os.rmdir(tmp)  # only if empty
    except OSError:
        pass


def run_job(job):
    job["status"] = "running"
    job["started"] = job["started"] or now()
    job_log(job, f"{now()} Start: {len(job['items'])} episode(s) → {LIBRARIES[job['library']]['name']}/{job['folder']}")
    save_state()
    os.makedirs(os.path.join(LIBRARIES[job["library"]]["path"], TMP_NAME), exist_ok=True)
    for i, item in enumerate(job["items"]):
        if job["status"] == "cancelled":
            break
        if item["status"] in ("done", "skipped"):
            continue
        job["index"] = i + 1
        job["progress"] = "starting…"
        item["status"] = "running"
        rc, already = run_item(job, item)
        if job["status"] == "cancelled":
            item["status"] = "cancelled"
            break
        item["status"] = "done" if rc == 0 else "failed"
        if rc == 0:
            job["ok"] += 1
        else:
            job["failed"] += 1
            job_log(job, f"!! {item['prf']} failed (exit {rc})")
        save_state()
    job["progress"] = ""
    if job["status"] != "cancelled":
        job["status"] = "done" if job["failed"] == 0 else ("failed" if job["ok"] == 0 else "partial")
    job["finished"] = now()
    if job["ok"]:
        fetch_artwork(job)
        if job.get("kind") == "program":
            write_nfo(job)
        tell_jellyfin(job)
    clean_tmp(job)
    job_log(job, f"{now()} Finished: {job['ok']} ok, {job['failed']} failed")
    save_state()
    if job["source"] == "follow" and (job["ok"] or job["failed"]):
        msg = f"{job['ok']} new episode(s) of {job['title']} downloaded"
        if job["failed"]:
            msg += f", {job['failed']} failed" + (f" (see {PUBLIC_URL})" if PUBLIC_URL else "")
        notify("nrk-lib", msg)


def worker():
    while True:
        job = None
        with lock:
            for j in state["jobs"]:
                if j["status"] == "queued":
                    job = j
                    break
            current["job"] = job
        if job is None:
            wake.wait(30)
            wake.clear()
            continue
        try:
            run_job(job)
        except Exception:
            job["status"] = "failed"
            job["finished"] = now()
            job_log(job, traceback.format_exc())
            save_state()
        with lock:
            current["job"] = None


def check_follows(only=None):
    found = 0
    for slug, f in list(state["follows"].items()):
        if only and slug != only:
            continue
        try:
            job, _ = enqueue(slug, f["library"], f.get("quality", "best"), None, source="follow")
            n = len(job["items"]) if job else 0
            f["last_check"], f["last_result"] = now(), f"{n} new episode(s) queued" if n else "nothing new"
            found += n
        except Exception as e:
            f["last_check"], f["last_result"] = now(), f"error: {e}"
    if not only:
        state["last_follow_check"] = now()
    save_state()
    return found


def scheduler():
    while True:
        time.sleep(60)
        t = dt.datetime.now()
        last = state.get("last_follow_check")
        last_day = last[:10] if last else None
        if t.hour >= FOLLOW_HOUR and last_day != t.date().isoformat() and state["follows"]:
            log("Daily check of followed shows")
            check_follows()


# ---------------------------------------------------------------- web
def public_job(j, full_log=False):
    out = {k: v for k, v in j.items() if k not in ("log", "items")}
    out["total"] = len(j["items"])
    out["log"] = j["log"] if full_log else j["log"][-12:]
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "nrk-lib"
    sys_version = ""
    timeout = 60  # drop connections that stall

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json", cache="no-store"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if "html" in ctype:
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > 100_000:
            raise ValueError("bad request size")
        return json.loads(self.rfile.read(n) or b"{}")

    def authorized(self):
        """True if no PASSWORD is set, or the browser sent the right one (HTTP Basic, any user name)."""
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:], validate=True).decode("utf-8").split(":", 1)[1]
            except Exception:
                given = ""
            if hmac.compare_digest(given.encode(), PASSWORD.encode()):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="nrk-lib", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def same_origin(self):
        """Block other web sites from making the browser send commands here (CSRF):
        commands must be JSON, and come from this page itself."""
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return False
        origin = self.headers.get("Origin")
        if origin:
            return urllib.parse.urlparse(origin).netloc.lower() == (self.headers.get("Host") or "").lower()
        return True

    def lib_param(self, value, kind="series"):
        if value not in LIBRARIES or LIBRARIES[value]["kind"] != kind:
            raise ValueError("unknown library")
        return value

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/api/health":
            return self.send(200, {"ok": True})
        if u.path in ICONS:  # icons are public, so the browser can show them before the password
            name, ctype = ICONS[u.path]
            with open(os.path.join(HERE, name), "rb") as f:
                return self.send(200, f.read(), ctype, "public, max-age=86400")
        if not self.authorized():
            return
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html")
            if u.path == "/api/search":
                q = (qs.get("q") or [""])[0].strip()
                if "nrk.no" in q or q.startswith("http"):
                    link = parse_link(q)
                    if not link:
                        raise ValueError("Couldn't read that link. Use a tv.nrk.no/serie/… or tv.nrk.no/program/… link.")
                    return self.send(200, {"link": {"kind": link[0], "slug": link[1]}, "results": []})
                return self.send(200, {"results": search(q) if q else []})
            m = re.match(r"^/api/program/([A-Za-z0-9]+)$", u.path)
            if m and PRF_RE.match(m.group(1)):
                lib = (qs.get("library") or [""])[0] or None
                if lib is not None and (lib not in LIBRARIES or LIBRARIES[lib]["kind"] != "program"):
                    raise ValueError("unknown library")
                return self.send(200, program_info(m.group(1).upper(), lib))
            m = re.match(r"^/api/series/([a-z0-9-]+)$", u.path)
            if m and SLUG_RE.match(m.group(1)):
                lib = self.lib_param((qs.get("library") or [""])[0] or default_library(m.group(1)), "series")
                return self.send(200, series_info(m.group(1), lib))
            m = re.match(r"^/api/jobs/([0-9a-f]+)/log$", u.path)
            if m:
                with lock:
                    j = next((j for j in state["jobs"] if j["id"] == m.group(1)), None)
                return self.send(200, public_job(j, True)) if j else self.send(404, {"error": "no such job"})
            if u.path == "/api/status":
                with lock:
                    jobs = [public_job(j) for j in reversed(state["jobs"])]
                    follows = dict(state["follows"])
                return self.send(200, {
                    "jobs": jobs, "follows": follows, "follow_hour": FOLLOW_HOUR,
                    "last_follow_check": state.get("last_follow_check"),
                    "libraries": {k: v["name"] for k, v in LIBRARIES.items()},
                    "library_kinds": {k: v["kind"] for k, v in LIBRARIES.items()},
                    "qualities": list(QUALITIES), "jellyfin": bool(JELLYFIN_KEY),
                    "version": VERSION, "ytdlp": YTDLP_VERSION})
            return self.send(404, {"error": "not found"})
        except urllib.error.HTTPError as e:
            return self.send(502 if e.code != 404 else 404,
                             {"error": "NRK: show not found" if e.code == 404 else f"NRK error {e.code}"})
        except Exception as e:
            return self.send(400, {"error": str(e)})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self.authorized():
            return
        if not self.same_origin():
            return self.send(403, {"error": "request blocked (must come from the nrk-lib page itself)"})
        try:
            b = self.body()
            if u.path == "/api/download" and b.get("program"):
                prf = str(b.get("program")).upper()
                if not PRF_RE.match(prf):
                    raise ValueError("bad program id")
                lib = self.lib_param(b.get("library"), "program")
                quality = b.get("quality") if b.get("quality") in QUALITIES else "best"
                job, _ = enqueue_program(prf, lib, quality)
                return self.send(200, {"job": public_job(job) if job else None,
                                       "message": None if job else "Already downloaded (or already in the queue)."})
            if u.path == "/api/download":
                slug = b.get("slug", "")
                if not SLUG_RE.match(slug):
                    raise ValueError("bad show id")
                lib = self.lib_param(b.get("library"))
                quality = b.get("quality") if b.get("quality") in QUALITIES else "best"
                seasons = b.get("seasons")
                if seasons is not None:
                    seasons = [s for s in seasons if isinstance(s, str) and SEASON_RE.match(s)]
                job, _ = enqueue(slug, lib, quality, seasons)
                if b.get("follow"):
                    follow(slug, lib, quality)
                return self.send(200, {"job": public_job(job) if job else None,
                                       "message": None if job else "Nothing new to download."})
            if u.path == "/api/follow":
                slug = b.get("slug", "")
                if not SLUG_RE.match(slug):
                    raise ValueError("bad show id")
                if b.get("follow", True):
                    quality = b.get("quality") if b.get("quality") in QUALITIES else "best"
                    follow(slug, self.lib_param(b.get("library")), quality)
                else:
                    with lock:
                        state["follows"].pop(slug, None)
                    save_state()
                return self.send(200, {"ok": True})
            if u.path == "/api/follows/check":
                slug = b.get("slug")
                return self.send(200, {"queued": check_follows(slug if slug and SLUG_RE.match(slug) else None)})
            m = re.match(r"^/api/jobs/([0-9a-f]+)/cancel$", u.path)
            if m:
                with lock:
                    j = next((j for j in state["jobs"] if j["id"] == m.group(1)), None)
                    if not j or j["status"] not in ("queued", "running"):
                        return self.send(404, {"error": "job is not active"})
                    was_running = j["status"] == "running"
                    j["status"] = "cancelled"
                    j["finished"] = now()
                    if was_running and current["proc"]:
                        current["proc"].terminate()
                save_state()
                return self.send(200, {"ok": True})
            if u.path == "/api/jobs/clear":
                with lock:
                    state["jobs"] = [j for j in state["jobs"] if j["status"] in ("queued", "running")]
                save_state()
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        except urllib.error.HTTPError as e:
            return self.send(502, {"error": f"NRK error {e.code}"})
        except Exception as e:
            return self.send(400, {"error": str(e)})


def default_library(slug):
    f = state["follows"].get(slug)
    if f:
        return f["library"]
    try:
        d = nrk(f"/tv/catalog/series/{slug}")
        meta = d.get("sequential") or d.get("standard") or d.get("news") or {}
        title = (meta.get("titles") or {}).get("title") or slug
        for k in LIBRARIES:
            if LIBRARIES[k]["kind"] == "series" and os.path.isdir(os.path.join(LIBRARIES[k]["path"], show_folder(k, title))):
                return k
    except Exception:
        pass
    lib = first_library("series")
    if lib is None:
        raise ValueError("No TV-show library is set up (see README: SHOWS_DIR / KIDS_SHOWS_DIR).")
    return lib


def follow(slug, lib, quality):
    info = series_info(slug, lib)
    with lock:
        state["follows"][slug] = {"title": info["title"], "library": lib, "quality": quality,
                                  "added": now(), "last_check": None, "last_result": None}
    save_state()


if __name__ == "__main__":
    os.makedirs(CONFIG_DIR, exist_ok=True)
    load_state()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    if not LIBRARIES:
        log("WARNING: no library folder found. Mount at least one of /shows, /kids-shows, /movies, /kids-movies "
            "(or set SHOWS_DIR etc.); see README.md")
    log(f"nrk-lib {VERSION} (yt-dlp {YTDLP_VERSION}) listening on :{PORT}; libraries: "
        + (", ".join(f"{v['name']} = {v['path']}" for v in LIBRARIES.values()) or "none")
        + f"; password {'ON' if PASSWORD else 'off'}; Jellyfin {'on' if JELLYFIN_KEY else 'off'}; "
        + f"alerts {'on' if (NTFY_URL or NTFY_CONF) else 'off'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
