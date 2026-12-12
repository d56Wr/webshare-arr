"""Webshare.cz bridge for the *arr stack.

Exposes two faces on one port:
  /api            Newznab indexer (search results are Webshare files, the "nzb" is a tiny pointer)
  /sabnzbd/api    SABnzbd-compatible download client that fetches the pointed-to file from Webshare
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape, quoteattr

import requests
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, Response, jsonify, request
from passlib.hash import md5_crypt

WS = "https://webshare.cz/api"
WS_USER = os.environ["WS_USER"]
WS_PASS = os.environ["WS_PASS"]
API_KEY = os.environ["API_KEY"]
PORT = int(os.environ.get("PORT", "9710"))
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "/downloads")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
MIN_MB = int(os.environ.get("MIN_MB", "150"))
MAX_GB = int(os.environ.get("MAX_GB", "40"))
TMDB_TOKEN = os.environ.get("TMDB_TOKEN", "")
WS_MIN_INTERVAL = float(os.environ.get("WS_MIN_INTERVAL", "0.25"))  # seconds between Webshare API calls
MAX_MBPS = float(os.environ.get("MAX_MBPS", "0"))  # download speed cap in MB/s, 0 = unlimited
VIDEO_EXT = {"mkv", "mp4", "avi", "m4v", "ts", "wmv", "mov", "mpg", "mpeg"}
INCOMPLETE = os.path.join(DOWNLOAD_DIR, ".incomplete")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

app = Flask(__name__)
http = requests.Session()
http.headers["User-Agent"] = "webshare-arr/1.0"


# --------------------------------------------------------------------------- Webshare client

_token = {"value": None}
_token_lock = threading.Lock()


_rate_lock = threading.Lock()
_last_call = [0.0]


FILEINFO_FILE = os.path.join(DATA_DIR, "fileinfo.json")
FILEINFO_MAX = int(os.environ.get("FILEINFO_MAX", "60"))  # file_info calls per search, the rest falls back to the name
_fileinfo = {}
_fileinfo_lock = threading.Lock()
AUDIO_LANGS = {  # stream language code -> token Radarr/Sonarr understand
    "cze": "CZ", "ces": "CZ", "cz": "CZ", "cs": "CZ", "slk": "SK", "slo": "SK", "sk": "SK",
    "eng": "ENGLISH", "en": "ENGLISH", "fre": "FRENCH", "fra": "FRENCH", "fr": "FRENCH", "ger": "GERMAN", "deu": "GERMAN",
    "de": "GERMAN", "ita": "ITALIAN", "it": "ITALIAN", "spa": "SPANISH", "es": "SPANISH", "rus": "RUSSIAN", "ru": "RUSSIAN",
    "pol": "POLISH", "pl": "POLISH", "jpn": "JAPANESE", "ja": "JAPANESE", "kor": "KOREAN", "ko": "KOREAN",
    "swe": "SWEDISH", "sv": "SWEDISH", "dan": "DANISH", "da": "DANISH", "nor": "NORWEGIAN", "no": "NORWEGIAN",
    "fin": "FINNISH", "fi": "FINNISH", "hun": "HUNGARIAN", "hu": "HUNGARIAN", "dut": "DUTCH", "nld": "DUTCH", "nl": "DUTCH",
}
AUDIO_FORMATS = [  # (stream format, release-title token, rank) - the token is what the audio custom formats match
    ("TRUEHD", "TrueHD", 9), ("MLP", "TrueHD", 9), ("DTSHDMA", "DTS-HD MA", 8), ("DTSMA", "DTS-HD MA", 8),
    ("FLAC", "FLAC", 7), ("PCM", "PCM", 7), ("LPCM", "PCM", 7), ("EAC3", "DDP", 6), ("DTS", "DTS", 5),
    ("AC3", "DD", 3), ("AAC", "AAC", 2), ("OPUS", "Opus", 1), ("MP3", "MP3", 0),
]
AUDIO_NAME_RE = re.compile(r"\b(?:true[ .-]?hd|atmos|dts(?:[-_. ]?(?:hd[-_. ]?ma|hd|ma|x|es))?|ddp|dd\+|e-?ac-?3|ac-?3|dd|flac|l?pcm|aac)(?=\b|\d|_)"
                           r"(?:[ ._]?[257][ ._]?[01]\b)?", re.I)
EDITION_RE = re.compile(r"extended|director|uncut|unrated|redux|final[ ._-]?cut|special[ ._-]?edition|prodlouzen|rozsiren|rezisersk"
                        r"|nesestrihan|ultimate|\bee\b|\bdc\b", re.I)
CZECH_CHARS_RE = re.compile(r"[áčďéěíňóřšťúůýžľĺôä]", re.I)  # a file named with Czech/Slovak diacritics and no language info is a dub


def load_fileinfo():
    try:
        with open(FILEINFO_FILE) as fh:
            _fileinfo.update(json.load(fh))
    except (OSError, ValueError):
        pass


def save_fileinfo():
    with _fileinfo_lock:
        try:
            with open(FILEINFO_FILE + ".tmp", "w") as fh:
                json.dump(_fileinfo, fh)
            os.replace(FILEINFO_FILE + ".tmp", FILEINFO_FILE)
        except OSError as e:
            print("cannot save fileinfo.json:", e, flush=True)


def file_info(ident):
    """Real video size and audio tracks (language, format, channels) as Webshare measured them; cached forever, a file never
    changes. Many names say nothing about audio: "Matrix.1999.CZ.2160p.mkv" is ENG TrueHD + CZ, "Počátek 2010.mkv" CZ only."""
    if "len" in _fileinfo.get(ident, {}):
        return _fileinfo[ident]
    try:
        xml = ws_post("file_info", ident=ident, wst=ws_token())
    except requests.RequestException as e:
        print("file_info error", ident, e, flush=True)
        return None
    video = re.search(r"<video>(.*?)</video>", xml, re.S)
    audio = re.search(r"<audio>(.*?)</audio>", xml, re.S)
    info = {
        "len": int(float(xml_field(xml, "length") or 0)),  # seconds
        "w": int(xml_field(video.group(1), "width") or 0) if video else 0,
        "h": int(xml_field(video.group(1), "height") or 0) if video else 0,
        "audio": [[(xml_field(st, "language") or "").strip().lower(), (xml_field(st, "format") or "").strip(), xml_field(st, "channels") or ""]
                  for st in re.findall(r"<stream>(.*?)</stream>", audio.group(1), re.S)] if audio else [],
    }
    with _fileinfo_lock:
        if "seen" in _fileinfo.get(ident, {}):
            info["seen"] = _fileinfo[ident]["seen"]
        _fileinfo[ident] = info
    return info


def measured_resolution(info):
    w, h = (info or {}).get("w", 0), (info or {}).get("h", 0)
    if not w:
        return None
    return "2160p" if w >= 3000 or h >= 2000 else "1080p" if w >= 1700 or h >= 1000 else "720p" if w >= 1100 or h >= 700 else "480p"


BITRATE_TIERS = {"2160p": (20, 9), "1080p": (10, 4), "720p": (5, 2)}  # (high, low) total Mbit/s for the measured resolution


def bitrate_tag(info, size, res):
    """HiBitrate / LoBitrate from file size and the length Webshare measured, so a custom format can prefer a 14 Mbit/s 1080p
    "WEBRip" over a 2 Mbit/s one, which the quality name alone cannot tell apart. Empty when length or resolution is unknown."""
    length = (info or {}).get("len", 0)
    tier = BITRATE_TIERS.get(res)
    if not length or not tier or not size:
        return ""
    mbps = size * 8 / length / 1e6
    return "HiBitrate" if mbps >= tier[0] else "LoBitrate" if mbps < tier[1] else ""


def audio_tags(name, info, original_lang=None):
    """(audio format token, language tokens) for the release title. Languages come from the audio tracks when Webshare knows
    them, else from the name. The format is the best track in the original language, so a dub cannot win the audio score."""
    tracks = (info or {}).get("audio") or []
    known = [AUDIO_LANGS.get(t[0]) for t in tracks if AUDIO_LANGS.get(t[0])]
    langs = list(dict.fromkeys(known)) if known and len(known) == len(tracks) else None
    if langs is not None:
        langs.sort(key=lambda l: l not in ("CZ", "SK"))  # "CZ ENGLISH" like lang_tag
    fmt = " ".join(dict.fromkeys(m.group(0).replace("_", " ") for m in AUDIO_NAME_RE.finditer(name or "")))
    if not fmt:  # the name knows more (Atmos, DTS-HD MA) than the measured stream format, so it wins when present
        def rank(t):
            key = re.sub(r"[^A-Z0-9]", "", t[1].upper())
            for code, token, r in AUDIO_FORMATS:
                if key.startswith(code):
                    return r, token, t
            return -1, "", t
        pool = [t for t in tracks if AUDIO_LANGS.get(t[0]) not in ("CZ", "SK")] or tracks
        best = max((rank(t) for t in pool), default=(-1, "", None))
        if best[1]:
            ch = {"8": " 7.1", "6": " 5.1", "2": " 2.0"}.get(best[2][2], "")
            fmt = best[1] + ch
    return fmt, langs


def throttle():
    """Keep the whole service under WS_MIN_INTERVAL seconds between Webshare API calls (bulk searches by Huntarr/Newtarr)."""
    with _rate_lock:
        wait = _last_call[0] + WS_MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def ws_post(endpoint, **data):
    throttle()
    r = http.post(f"{WS}/{endpoint}/", data=data, timeout=30)
    r.raise_for_status()
    return r.text


def xml_field(xml, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    return m.group(1) if m else None


def ws_login():
    salt = xml_field(ws_post("salt", username_or_email=WS_USER), "salt")
    if not salt:
        raise RuntimeError("Webshare: no salt returned")
    pw = hashlib.sha1(md5_crypt.using(salt=salt).hash(WS_PASS).encode()).hexdigest()
    xml = ws_post("login", username_or_email=WS_USER, password=pw, keep_logged_in=1)
    if xml_field(xml, "status") != "OK":
        raise RuntimeError(f"Webshare login failed: {xml_field(xml, 'message') or xml[:200]}")
    return xml_field(xml, "token")


def ws_token(force=False):
    with _token_lock:
        if force or not _token["value"]:
            _token["value"] = ws_login()
        return _token["value"]


class FileUnavailable(RuntimeError):
    """Webshare refuses to hand out a link for this file (removed, blocked, "temporarily unavailable")."""


UNAVAILABLE_FILE = os.path.join(DATA_DIR, "unavailable.json")
UNAVAILABLE_DAYS = float(os.environ.get("UNAVAILABLE_DAYS", "7"))
_unavailable = {}
_unavailable_lock = threading.Lock()


def load_unavailable():
    try:
        with open(UNAVAILABLE_FILE) as fh:
            _unavailable.update(json.load(fh))
    except (OSError, ValueError):
        pass


class BrokenFile(FileUnavailable):
    """Downloaded file is zero-filled (broken upload on Webshare) - fail it and stop offering it."""


def zero_filled(path, samples=9, block=65536):
    """Count all-zero blocks sampled evenly across the file; broken uploads are zeros from some point on."""
    size = os.path.getsize(path)
    if size < block * samples * 4:
        return False
    zero = 0
    with open(path, "rb") as fh:
        for i in range(1, samples + 1):
            fh.seek(min(size * i // (samples + 1), size - block))
            if not fh.read(block).strip(b"\0"):
                zero += 1
    return zero >= 2


def _vint(fh):
    """Read an EBML variable-length integer; returns (value, all_ones)."""
    b = fh.read(1)
    if not b:
        raise EOFError
    first, mask, n = b[0], 0x80, 1
    while n <= 8 and not first & mask:
        mask >>= 1
        n += 1
    if n > 8:
        raise ValueError("bad vint")
    val = first & (mask - 1)
    rest = fh.read(n - 1)
    if len(rest) != n - 1:
        raise EOFError
    for c in rest:
        val = (val << 8) | c
    return val, val == (1 << (7 * n)) - 1


def truncated(path):
    """True when the container declares more data than the file holds (upload cut short on Webshare).
    Walks only the top-level structure: RIFF chunks (AVI incl. OpenDML AVIX), the Matroska Segment, MP4 boxes."""
    size = os.path.getsize(path)
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:4] == b"RIFF":
                pos = 0
                while pos + 8 <= size:
                    fh.seek(pos)
                    hdr = fh.read(8)
                    if hdr[:4] != b"RIFF":
                        break  # junk after the last RIFF chunk is harmless
                    pos += 8 + int.from_bytes(hdr[4:8], "little")
                    pos += pos & 1
                return pos > size + 1
            if head[:4] == b"\x1a\x45\xdf\xa3":  # EBML -> Matroska/WebM
                fh.seek(4)
                n, _ = _vint(fh)
                fh.seek(n, 1)
                if fh.read(4) != b"\x18\x53\x80\x67":  # Segment
                    return False
                n, unknown = _vint(fh)
                return not unknown and fh.tell() + n > size
            if head[4:8] in (b"ftyp", b"styp"):  # MP4/MOV
                pos = 0
                while pos + 8 <= size:
                    fh.seek(pos)
                    hdr = fh.read(16)
                    n = int.from_bytes(hdr[:4], "big")
                    if n == 1:
                        n = int.from_bytes(hdr[8:16], "big")
                    elif n == 0:
                        return False  # box runs to EOF
                    if n < 8:
                        return False  # garbage, don't guess
                    pos += n
                return pos > size
    except (EOFError, ValueError, OSError):
        return False
    return False


def mark_unavailable(ident):
    with _unavailable_lock:
        _unavailable[ident] = time.time()
        try:
            with open(UNAVAILABLE_FILE + ".tmp", "w") as fh:
                json.dump(_unavailable, fh)
            os.replace(UNAVAILABLE_FILE + ".tmp", UNAVAILABLE_FILE)
        except OSError as e:
            print("cannot save unavailable.json:", e, flush=True)


def is_unavailable(ident):
    """Files Webshare refused recently are not offered again. Radarr's blocklist does not catch them: the failed release
    is blocklisted without publish date and size, so Radarr re-grabs the very same release in a loop (seen 1500x)."""
    ts = _unavailable.get(ident)
    return bool(ts) and time.time() - ts < UNAVAILABLE_DAYS * 86400


def ws_file_link(ident):
    for attempt in (0, 1):
        xml = ws_post("file_link", ident=ident, wst=ws_token(force=bool(attempt)), download_type="file_download")
        if xml_field(xml, "status") == "OK":
            return xml_field(xml, "link").replace("&amp;", "&")
        code = xml_field(xml, "code")
        if code != "LOGIN_FATAL_1" and attempt == 0 and "LOGIN" not in (code or ""):
            raise FileUnavailable(f"Webshare file_link: {xml_field(xml, 'message') or code}")
    raise RuntimeError("Webshare file_link failed after relogin")


_search_cache = {}


def ws_search(query, limit=100, pages=1):
    """Webshare caps a search at 100 files; `pages` > 1 walks further with offset (a long series has thousands of
    files under its title and the CZ episodes of later seasons sit well past the first 100)."""
    key = (query, pages)
    hit = _search_cache.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    out = []
    for page in range(pages):
        batch = _ws_search(query, limit, page * limit)
        out += batch
        if len(batch) < limit:
            break
    _search_cache[key] = (time.time(), out)
    if len(_search_cache) > 500:
        _search_cache.clear()
    return out


def _ws_search(query, limit=100, offset=0):
    xml = ws_post("search", what=query, category="video", limit=limit, offset=offset, sort="")
    out = []
    for block in re.findall(r"<file>(.*?)</file>", xml, re.S):
        f = {k: xml_field(block, k) for k in ("ident", "name", "type", "size", "positive_votes", "negative_votes", "password")}
        try:
            f["size"] = int(f["size"])
            f["pos"] = int(f["positive_votes"] or 0)
            f["neg"] = int(f["negative_votes"] or 0)
        except (TypeError, ValueError):
            continue
        f["name"] = unescape(f["name"] or "")
        out.append(f)
    return out


def unescape(s):
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")


# --------------------------------------------------------------------------- release naming

QUALITY_RE = re.compile(r"(2160p|4k|uhd|1080p|1080i|720p|576p|480p|blu-?ray|brrip|bdrip|web-?dl|web-?rip|hdtv|dvd-?rip|dvd|hdrip|remux|x264|x265|hevc)", re.I)
EP_RE = re.compile(r"[sS](\d{1,2})[ ._-]?[eE](\d{1,3})|(\d{1,2})x(\d{2,3})")


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def guess_quality(size):
    mb = size / 1048576
    if mb < 1500:
        return "DVDRip"
    if mb < 5000:
        return "720p WEBRip"
    if mb < 20000:
        return "1080p WEBRip"
    return "2160p WEBRip"


YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


CZ_RE = re.compile(r"\b(cz|cze|czech|cesky|ceske|cesk\w*|dabing\w*|dab|cs)\b", re.I)
SK_RE = re.compile(r"\b(sk|slovak|slovensky|slovensk\w*|svk)\b", re.I)
SUB_RE = re.compile(r"\b(tit|titulky|titulek|sub|subs|subtitles|hardsub)\b", re.I)


OTHER_LANGS = {  # token Sonarr/Radarr understand -> words in a file name
    "ENGLISH": r"(?:eng|en|english|anglicky)", "FRENCH": r"(?:fre|fra|french|francouzsky)",
    "GERMAN": r"(?:ger|deu|german|nemecky)", "ITALIAN": r"(?:ita|italian|italsky)",
    "SPANISH": r"(?:spa|spanish|spanelsky)", "RUSSIAN": r"(?:rus|russian|rusky)",
    "JAPANESE": r"(?:jpn|japanese|japonsky)",
}


def lang_tag(name):
    """Language tokens Radarr/Sonarr understand: CZ / SK when the file name claims Czech/Slovak audio (subtitles alone do not
    count), plus the original language (e.g. "CZ ENGLISH") when the name also lists it, so a multi-audio file is recognised."""
    n = fold(name).replace("_", " ").replace(".", " ")
    if SUB_RE.search(n):
        if not re.search(r"\b(dab|dabing\w*)\b", n, re.I):
            return ""
        primary, extras = ("SK" if SK_RE.search(n) and not CZ_RE.search(n) else "CZ"), []
    else:
        if SK_RE.search(n) and not CZ_RE.search(n):
            primary = "SK"
        elif CZ_RE.search(n):
            primary = "CZ"
        else:
            return ""
        extras = [lang for lang, pat in OTHER_LANGS.items() if re.search(rf"\b{pat}\b", n, re.I)]
    return " ".join([primary] + extras)


def release_title(name, size, year=None):
    base = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name).strip()
    base = re.sub(r"[\\/:*?\"<>|]", " ", base)
    base = re.sub(r"\s+", " ", base)
    if year and not YEAR_RE.search(base):
        base += f" {year}"  # Radarr cannot parse a movie release (and so cannot import it) without a year
    if not QUALITY_RE.search(base):
        base += " " + guess_quality(size)
    for part in lang_tag(name).split():
        if not re.search(rf"\b{part}\b", base, re.I):
            base += " " + part
    return base


def usable(f):
    if f["type"] and f["type"].lower() not in VIDEO_EXT:
        return False
    if f["password"] == "1":
        return False
    mb = f["size"] / 1048576
    if mb < MIN_MB or mb > MAX_GB * 1024:
        return False
    return f["neg"] <= f["pos"] + 2


MIN_SCORE = int(os.environ.get("MIN_SCORE", "55"))
TV_PAGES = int(os.environ.get("TV_PAGES", "10"))  # 100-file pages per title query in a TV search
BAD_TAGS = {"cam", "hdcam", "camrip", "hdcamrip", "ts", "hdts", "tsrip", "telesync", "tc", "hdtc", "telecine", "scr", "screener",
            "dvdscr", "kinorip", "workprint", "sample", "trailer", "teaser", "ukazka"}
NOISE = {
    "cz", "czech", "sk", "slovak", "dabing", "dab", "titulky", "tit", "eng", "en", "multi", "film", "movie", "top", "kvalita",
    "hd", "uhd", "4k", "hdr", "hdr10", "dv", "web", "dl", "webdl", "webrip", "bluray", "blu", "ray", "brrip", "bdrip", "hdtv",
    "dvdrip", "dvd", "remux", "x264", "x265", "h264", "h265", "hevc", "avc", "aac", "ac3", "dts", "ddp", "atmos", "mkv", "mp4", "avi",
    "1080p", "720p", "2160p", "480p", "576p", "internal", "extended", "remastered", "directors", "cut", "full", "fullhd",
}
CONTAINER_BONUS = {"mkv": 10, "mp4": 7, "m4v": 5, "avi": 3}


def tokens(s):
    return [t for t in re.split(r"[^a-z0-9]+", re.sub(r"['\u2019`]", "", fold(s).lower())) if t]


def score(f, q, tv=False):
    """0-100 how well a Webshare file fits the search; negative-ish results are clamped to 0."""
    qt = tokens(q)
    year_m = re.search(r"\b(19|20)\d{2}\b", q)
    year = year_m.group(0) if year_m else None
    qt = [t for t in qt if t != year]
    nt = tokens(f["name"])
    if not qt or any(t in BAD_TAGS for t in nt):
        return 0
    nset = set(nt)
    coverage = sum(t in nset for t in qt) / len(qt)
    if coverage < 0.8:
        return 0
    s = 50 * coverage
    # words that are neither in the query nor in the usual release noise suggest a different title ("Kolja 2", "Making of ...")
    extra = [t for t in nt if t not in qt and t not in NOISE and not t.isdigit() and not EP_RE.fullmatch(t)]
    s -= min(5 if tv else 25, 5 * len(extra))  # episodes always carry an episode title / release group
    # title tokens should come first in the filename, not buried after other words
    if qt[0] in nt and nt.index(qt[0]) > 2:
        s -= 10
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", fold(f["name"])))
    if tv:
        s += 10
    elif year:
        s += 20 if year in years else (-25 if years else 0)
    else:
        s += 10
    s += CONTAINER_BONUS.get((f["type"] or "").lower(), 0)
    gb = f["size"] / 1073741824
    if tv:
        s += 10 if 0.15 <= gb <= 8 else 5 if gb <= 30 else 0  # an episode is far smaller than a film
    else:
        s += 10 if 0.7 <= gb <= 15 else 5 if 0.4 <= gb <= 30 else 0
    s += min(10, f["pos"]) - min(15, 3 * f["neg"])
    return max(0, min(100, round(s)))


def find_releases(q, season=None, ep=None, titles=None, year=None, tv=False, limit=30, pages=1):
    """Search Webshare for one or more titles of the same work and score every hit against its best-matching title."""
    if titles is None:
        ym = YEAR_RE.search(q)
        year = year or (ym.group(0) if ym else None)
        titles = [re.sub(r"[\s+]+(?:19|20)\d{2}$", "", q).strip()]
    queries = []
    for t in titles:
        for v in ((f"{t} {year}" if year else None), t):
            for w in (v, fold(v) if v else None):
                if w and w not in queries:
                    queries.append(w)
    with ThreadPoolExecutor(max_workers=6) as pool:
        def run(query):
            try:
                return ws_search(query, pages=pages)
            except requests.RequestException as e:
                print("search error", query, e, flush=True)
                return []
        batches = list(pool.map(run, queries))
    seen, results = set(), []
    for files in batches:
        for f in files:
            if f["ident"] in seen or not usable(f) or is_unavailable(f["ident"]):
                continue
            if season and ep:
                m = EP_RE.search(f["name"])
                if m and (int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))) != (int(season), int(ep)):
                    continue
            seen.add(f["ident"])
            best = max(((score(f, f"{t} {year}" if year else t, tv), t) for t in titles), key=lambda x: x[0])
            f["score"], f["matched_title"] = best
            if f["score"] >= MIN_SCORE:
                results.append(f)
    results.sort(key=lambda f: (f["score"], f["size"]), reverse=True)
    print(f"search {titles!r} {year}: {len(results)} results from {len(queries)} queries, "
          f"best {[(f['score'], f['name']) for f in results[:3]]}", flush=True)
    return results[:limit]


ALIASES_FILE = os.path.join(DATA_DIR, "aliases.json")
_aliases = {"mtime": 0, "data": {}}


def aliases(kind, ident):
    """Hand-maintained extra titles, e.g. {"tv": {"74584": ["Gordon Ramsay Nocni mury kuchyne"]}, "movie": {"60672": [...]}}."""
    try:
        mt = os.path.getmtime(ALIASES_FILE)
        if mt != _aliases["mtime"]:
            with open(ALIASES_FILE) as fh:
                _aliases["data"], _aliases["mtime"] = json.load(fh), mt
    except (OSError, ValueError) as e:
        if not isinstance(e, FileNotFoundError):
            print("aliases.json unreadable:", e, flush=True)
        return []
    return [t for t in _aliases["data"].get(kind, {}).get(str(ident), []) if isinstance(t, str)]


# --------------------------------------------------------------------------- movie metadata (Radarr's public metadata server)

_meta_cache = {}
META_URL = "https://api.radarr.video/v1/movie"
TITLE_LANGS = ("cs-CZ", "sk-SK")


def movie_meta(tmdbid=None, imdbid=None):
    key = tmdbid or imdbid
    hit = _meta_cache.get(key)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    url = f"{META_URL}/{tmdbid}" if tmdbid else f"{META_URL}/imdb/{imdbid}"
    try:
        r = http.get(url, timeout=20)
        r.raise_for_status()
        meta = r.json()
        if isinstance(meta, list):
            meta = meta[0] if meta else None
    except (requests.RequestException, ValueError) as e:
        print("metadata error", url, e, flush=True)
        return hit[1] if hit else None
    _meta_cache[key] = (time.time(), meta)
    return meta


CINEMA_GRACE_DAYS = int(os.environ.get("CINEMA_GRACE_DAYS", "30"))


def not_released_yet(meta):
    """Why a film cannot exist as a real home release yet, or None. Mirrors Radarr's "Released" availability: the digital or
    physical release date, else CINEMA_GRACE_DAYS after the cinema premiere (Radarr uses 90, but good WEB rips often
    appear after ~30; camrips are dropped by BAD_TAGS and look-alikes by runtime). Radarr skips that check for searches
    started by hand or over the API (MoviesSearch), and Webshare is full of look-alikes for upcoming films ("Pán prstenů
    1.mkv" for The Hunt for Gollum, the first Hunger Games for the prequel), which without a runtime cannot be told apart."""
    now = datetime.now(timezone.utc)

    def day(k):
        v = meta.get(k)
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None
        except ValueError:
            return None
    home = [d for d in (day("DigitalRelease"), day("PhysicalRelease")) if d]
    if home:
        return None if min(home) <= now else f"home release {min(home):%Y-%m-%d}"
    cinema = day("InCinema")
    if cinema:
        return None if (now - cinema).days >= CINEMA_GRACE_DAYS else f"in cinemas {cinema:%Y-%m-%d}, no home release"
    year = int(meta.get("Year") or 0)
    return f"year {year}, no release dates" if year >= now.year else None


def meta_titles(meta):
    """Main title first, then Czech/Slovak translations, original title and alternative titles; each also without the ': subtitle'."""
    cand = [meta.get("Title"), meta.get("OriginalTitle")]
    cand += [t.get("Title") for t in meta.get("Translations", []) if t.get("Language") in TITLE_LANGS]
    cand += [a.get("Title") for a in meta.get("AlternativeTitles", [])]
    out = []
    for t in cand:
        if not t or not re.search(r"[A-Za-z\u00C0-\u024F]", t):
            continue  # skip titles in non-latin scripts, Webshare names are latin
        for v in (t, re.split(r"\s*[:\u2013\u2014]\s+", t)[0]):
            v = v.strip()
            if len(v) > 2 and fold(v).lower() not in {fold(o).lower() for o in out}:
                out.append(v)
    return out[:14]


# --------------------------------------------------------------------------- TV metadata + episode numbering

SKYHOOK = "https://skyhook.sonarr.tv/v1/tvdb/shows/en"
_tv_cache = {}
SEASON_RE = re.compile(r"\b(?:rada|serie|season|sezona|series)[ ._-]*(\d{1,2})\b|\bs(\d{1,2})\b(?![ ._-]?e\d)", re.I)
EP_EXPLICIT_RE = re.compile(r"(?:\b(?:e|ep|epizoda|episode|dil|part)[ ._-]?(\d{1,3})\b|\b(\d{1,3})[ ._-]*(?:dil|epizoda|episode)\b)", re.I)


def tmdb_tv_titles(tmdbid):
    """Czech/Slovak names of a series from TMDB (translations + alternative titles for CZ/SK). Empty when no token is set."""
    if not TMDB_TOKEN or not tmdbid:
        return []
    out = []
    hdr = {"Authorization": f"Bearer {TMDB_TOKEN}"}
    try:
        r = http.get(f"https://api.themoviedb.org/3/tv/{tmdbid}/translations", headers=hdr, timeout=20)
        r.raise_for_status()
        out += [t["data"].get("name") for t in r.json().get("translations", []) if t.get("iso_639_1") in ("cs", "sk")]
        r = http.get(f"https://api.themoviedb.org/3/tv/{tmdbid}/alternative_titles", headers=hdr, timeout=20)
        r.raise_for_status()
        out += [t.get("title") for t in r.json().get("results", []) if t.get("iso_3166_1") in ("CZ", "SK")]
    except (requests.RequestException, ValueError) as e:
        print("tmdb error", tmdbid, e, flush=True)
    return [t for t in dict.fromkeys(out) if t]


def tv_meta(tvdbid):
    hit = _tv_cache.get(tvdbid)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    try:
        r = http.get(f"{SKYHOOK}/{tvdbid}", timeout=20)
        r.raise_for_status()
        d = r.json()
        alts = [a.get("title") if isinstance(a, dict) else a for a in d.get("alternativeTitles") or []]
        meta = {"title": d["title"], "alts": [a for a in alts if a][:6], "tvdbid": str(tvdbid), "cs_sk": tmdb_tv_titles(d.get("tmdbId")),
                "episodes": {(e["seasonNumber"], e["episodeNumber"]) for e in d.get("episodes", [])},
                "runtime": int(d.get("runtime") or 0)}
    except (requests.RequestException, ValueError, KeyError) as e:
        print("tv metadata error", tvdbid, e, flush=True)
        return hit[1] if hit else None
    _tv_cache[tvdbid] = (time.time(), meta)
    return meta


def guess_episode(name, meta):
    """(season, episode) for a file name, or None. Deliberately conservative: a wrong guess imports the wrong episode.

    - SxxExx / 1x02 in the name is taken as is.
    - Otherwise exactly one candidate episode number must be present, and the season must be stated in the name
      or the show must have a single regular season. The (season, episode) must also exist in the show."""
    episodes = meta["episodes"]
    m = EP_RE.search(name)
    if m:
        se = (int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4)))
        return se if se in episodes else None
    n = fold(name).replace("_", " ").replace(".", " ")
    seasons = {sn for sn, _ in episodes if sn > 0}
    sm = SEASON_RE.search(n)
    season = int(sm.group(1) or sm.group(2)) if sm else (next(iter(seasons)) if len(seasons) == 1 else None)
    if season is None:
        return None
    n_wo = SEASON_RE.sub(" ", n)
    cands = {int(x) for g in EP_EXPLICIT_RE.findall(n_wo) for x in g if x}
    if not cands:  # loose: bare 1-3 digit numbers that are not part of quality/year tokens
        title_tokens = set(tokens(meta["title"]))
        cands = {int(t) for t in re.findall(r"(?<![\w])(\d{1,3})(?![\w])", n_wo) if t not in title_tokens}
    if len(cands) != 1:
        return None
    se = (season, cands.pop())
    return se if se in episodes else None


# --------------------------------------------------------------------------- Newznab

def need_key():
    return request.values.get("apikey") == API_KEY


def nzb_pointer(f_ident, name, size):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><head>'
        f"<meta type=\"ws-ident\">{escape(f_ident)}</meta>"
        f"<meta type=\"ws-name\">{escape(name)}</meta>"
        f"<meta type=\"ws-size\">{size}</meta></head>"
        # Radarr/Sonarr reject an NZB without a <file>; this one is only a placeholder
        f"<file poster=\"webshare\" date=\"0\" subject={quoteattr(name)}><groups><group>alt.binaries.webshare</group></groups>"
        f"<segments><segment bytes=\"{size}\" number=\"1\">{escape(f_ident)}@webshare.cz</segment></segments></file></nzb>"
    )


def err(code, desc):
    return Response(f'<?xml version="1.0"?><error code="{code}" description={quoteattr(desc)}/>', mimetype="text/xml")


CAPS = """<?xml version="1.0" encoding="UTF-8"?>
<caps><server title="Webshare"/><limits max="100" default="100"/>
<searching><search available="yes" supportedParams="q"/>
<tv-search available="yes" supportedParams="q,season,ep,tvdbid"/>
<movie-search available="yes" supportedParams="q,imdbid,tmdbid"/></searching>
<categories>
<category id="2000" name="Movies"><subcat id="2030" name="Movies/SD"/><subcat id="2040" name="Movies/HD"/><subcat id="2045" name="Movies/UHD"/></category>
<category id="5000" name="TV"><subcat id="5030" name="TV/SD"/><subcat id="5040" name="TV/HD"/><subcat id="5045" name="TV/UHD"/></category>
</categories></caps>"""


def category_for(f, is_tv):
    mb = f["size"] / 1048576
    if is_tv:
        return 5030 if mb < 1500 else 5040 if mb < 20000 else 5045
    return 2030 if mb < 1500 else 2040 if mb < 20000 else 2045


@app.route("/api")
def newznab():
    if not need_key():
        return err(100, "Incorrect user credentials")
    t = request.args.get("t", "")
    base = request.host_url.rstrip("/")
    if t == "caps":
        return Response(CAPS, mimetype="text/xml")
    if t == "get":
        ident, name = request.args.get("id", ""), request.args.get("name", "")
        return Response(nzb_pointer(ident, name, request.args.get("size", "0")), mimetype="application/x-nzb")
    if t not in ("search", "movie", "tvsearch"):
        return err(202, "No such function")
    q = (request.args.get("q") or "").replace("+", " ").strip()
    is_tv = t == "tvsearch" or request.args.get("cat", "").startswith("5")
    ym = YEAR_RE.search(q)
    year = ym.group(0) if ym else None
    tmdbid, imdbid = request.args.get("tmdbid"), request.args.get("imdbid")
    meta = None
    if not is_tv and (tmdbid or imdbid):
        meta = movie_meta(tmdbid if tmdbid and tmdbid != "0" else None, ("tt" + imdbid.lstrip("t")) if imdbid else None)
    tvmeta = None
    if is_tv and request.args.get("tvdbid") not in (None, "", "0"):
        tvmeta = tv_meta(request.args.get("tvdbid"))
    want_s, want_e = request.args.get("season"), request.args.get("ep")
    episode_of = {}
    items = []
    if tvmeta:
        found = []
        for f in find_releases(q, titles=list(dict.fromkeys([tvmeta["title"]] + tvmeta["cs_sk"] + aliases("tv", tvmeta["tvdbid"]))), tv=True, limit=2000, pages=TV_PAGES):
            se = guess_episode(f["name"], tvmeta)
            if not se or (want_s and se[0] != int(want_s)) or (want_e and se[1] != int(want_e)):
                continue
            episode_of[f["ident"]] = se
            found.append(f)
        print(f"tv {tvmeta['title']!r} (cs/sk: {tvmeta['cs_sk']}) s={want_s} e={want_e}: {len(found)} releases with a certain episode", flush=True)
    elif meta and not_released_yet(meta):
        print(f"skip {meta.get('Title')!r} ({meta.get('Year')}): not released yet - {not_released_yet(meta)}", flush=True)
        found = []
    elif meta:
        year = str(meta.get("Year") or year or "") or None
        found = find_releases(q, titles=meta_titles(meta) + aliases("movie", meta.get("TmdbId")), year=year)
    elif q:
        found = find_releases(q, request.args.get("season"), request.args.get("ep"))
    else:  # RSS-style probe (indexer test): a few generic recent-looking files
        found = [dict(f, score=0) for f in ws_search("cz 1080p") if usable(f) and not is_unavailable(f["ident"])][:20]
    if meta or tvmeta:
        dubbed_titles = {}  # folded Czech/Slovak title -> its language, for names that only give away the dub by their title
        if meta:
            orig = {fold(meta.get("Title") or "").lower(), fold(meta.get("OriginalTitle") or "").lower()}
            orig_text = f"{meta.get('Title')} {meta.get('OriginalTitle')}".lower()  # "Amélie" keeps its é without being a dub
            for tr in meta.get("Translations", []):
                if tr.get("Language") in TITLE_LANGS and tr.get("Title") and fold(tr["Title"]).lower() not in orig:
                    dubbed_titles[fold(tr["Title"]).lower()] = "SK" if tr["Language"] == "sk-SK" else "CZ"
        else:
            orig = {fold(tvmeta["title"]).lower()}
            orig_text = tvmeta["title"].lower()
            dubbed_titles = {fold(t).lower(): "CZ" for t in tvmeta["cs_sk"] if fold(t).lower() not in orig}
        fresh = sum(1 for f in found[:FILEINFO_MAX] if f["ident"] not in _fileinfo)
        infos = {f["ident"]: file_info(f["ident"]) for f in found[:FILEINFO_MAX]}
        if fresh:
            save_fileinfo()
        runtime = int((meta or {}).get("Runtime") or 0) * 60
        if runtime:
            # a title without year is ambiguous: "Pán prstenů - Společenstvo prstenu.mkv" (2001, 178 min) matched the 1978
            # "Pán prstenů" (132 min). The measured length tells them apart. Extended cuts run 25-40 % longer, so they get
            # room when the name says so or carries the right year; a bare title must be close to the runtime.
            def length_ok(f):
                length = (infos.get(f["ident"]) or {}).get("len", 0)
                if not length:
                    return True
                sure = (year and year in f["name"]) or EDITION_RE.search(fold(f["name"]))
                return runtime * 0.75 - 600 <= length <= runtime * (1.6 if sure else 1.2) + 600
            dropped = [f["name"] for f in found if not length_ok(f)]
            if dropped:
                print(f"dropped {len(dropped)} by length (runtime {runtime // 60} min): {dropped[:5]}", flush=True)
            found = [f for f in found if length_ok(f)]
        elif tvmeta and tvmeta.get("runtime"):
            # trailers and samples posted as "S04E01 ... 1080p" (Jack Ryan: 5 min files for 50 min episodes) would be
            # grabbed and then rejected by Sonarr as Sample, sitting in the queue forever. Only a lower bound: double
            # episodes and extended cuts run long.
            short = max(tvmeta["runtime"] * 60 * 0.5, 600)
            dropped = [f["name"] for f in found if 0 < (infos.get(f["ident"]) or {}).get("len", 0) < short]
            if dropped:
                print(f"dropped {len(dropped)} too short episodes (runtime {tvmeta['runtime']} min): {dropped[:5]}", flush=True)
                found = [f for f in found if f["name"] not in dropped]
    seen_added = False
    for f in found:
        title = release_title(f["name"], f["size"], None if is_tv else year)
        if meta or f["ident"] in episode_of:
            # name the release ourselves: Radarr's/Sonarr's title (translated or junk-prefixed names would not parse), the
            # resolution Webshare measured, source tags from the name, the original track's audio format and the real languages
            info = infos.get(f["ident"])
            res = measured_resolution(info)
            tags = [m.group(0) for m in QUALITY_RE.finditer(f["name"])]
            res_tags = [t for t in tags if re.fullmatch(r"2160p|4k|uhd|1080[pi]|720p|576p|480p", t, re.I)]
            src_tags = [t for t in tags if t not in res_tags]
            if not res:
                res = res_tags[0] if res_tags else guess_quality(f["size"]).split()[0]
            if not src_tags and res not in ("DVDRip",):
                src_tags = ["WEBRip"]
            fmt, langs = audio_tags(f["name"], info)
            if langs is None:
                lang = (lang_tag(f["name"]) or dubbed_titles.get(fold(f.get("matched_title") or "").lower(), "")
                        or ("CZ" if set(CZECH_CHARS_RE.findall(f["name"].lower())) - set(orig_text) else ""))
            else:
                lang = " ".join(langs)
            head = (f"{safe(tvmeta['title'])} S{episode_of[f['ident']][0]:02d}E{episode_of[f['ident']][1]:02d}"
                    if f["ident"] in episode_of else f"{safe(meta['Title'])} {year or ''}")
            title = re.sub(r"\s+", " ", " ".join([head, res, *dict.fromkeys(src_tags), fmt, lang, bitrate_tag(info, f["size"], measured_resolution(info))])).strip()
        # a stable publish date per file: Radarr/Sonarr match a usenet blocklist entry by the exact publish date of the
        # grabbed release, so with "now" a blocklisted file was offered (and grabbed) again on the next search
        with _fileinfo_lock:
            entry = _fileinfo.setdefault(f["ident"], {})
            if "seen" not in entry:
                entry["seen"] = int(time.time())
                seen_added = True
        pub = datetime.fromtimestamp(entry["seen"], timezone.utc)
        link = f"{base}/api?t=get&apikey={API_KEY}&id={f['ident']}&size={f['size']}&name={requests.utils.quote(f['name'])}"
        cat = category_for(f, is_tv)
        items.append(
            f"<item><title>{escape(title)}</title><guid isPermaLink=\"false\">ws-{f['ident']}</guid>"
            f"<link>{escape(link)}</link><pubDate>{format_datetime(pub)}</pubDate>"
            f"<enclosure url={quoteattr(link)} length=\"{f['size']}\" type=\"application/x-nzb\"/>"
            f"<newznab:attr name=\"category\" value=\"{cat}\"/>"
            f"<newznab:attr name=\"size\" value=\"{f['size']}\"/>"
            f"<newznab:attr name=\"grabs\" value=\"{f['pos']}\"/>"
            f"<description>match {f['score']}%</description></item>"
        )
    if seen_added:
        save_fileinfo()
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        f"<channel><title>Webshare</title>{''.join(items)}</channel></rss>"
    )
    return Response(body, mimetype="application/rss+xml")


# --------------------------------------------------------------------------- download manager

jobs = {}
jobs_lock = threading.RLock()
wake = threading.Event()
cancelled = set()

# Runtime controls (web UI, MQTT/Home Assistant, SABnzbd pause/resume), persisted in data/settings.json.
# Like qBittorrent: a normal speed limit, an alternative one, and a weekly schedule that switches to the alternative.
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
settings = {
    "paused": False,
    "limit": MAX_MBPS,            # MB/s, 0 = unlimited
    "alt_limit": 1.0,             # MB/s, 0 = unlimited
    "alt": False,                 # alternative limit forced on
    "schedule": {"enabled": False, "from": "08:00", "to": "23:00", "days": list(DAYS)},
}
settings_lock = threading.Lock()
settings_listeners = []  # called after every change (MQTT publishes the new state)
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def save_settings():
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(settings, fh, indent=1)
    os.replace(tmp, SETTINGS_FILE)


def load_settings():
    try:
        with open(SETTINGS_FILE) as fh:
            update_settings(json.load(fh), persist=False)
    except (OSError, ValueError):
        pass


def _mbps(v):
    v = float(v)
    if not 0 <= v <= 10000:
        raise ValueError("speed must be 0-10000 MB/s")
    return round(v, 2)


def update_settings(new, persist=True):
    """Validate and apply a partial settings dict. Raises ValueError on bad input, nothing is applied then."""
    with settings_lock:
        s = json.loads(json.dumps(settings))
        for k in ("paused", "alt"):
            if k in new:
                s[k] = bool(new[k])
        for k in ("limit", "alt_limit"):
            if k in new:
                s[k] = _mbps(new[k])
        sch = new.get("schedule") or {}
        if not isinstance(sch, dict):
            raise ValueError("schedule must be an object")
        if "enabled" in sch:
            s["schedule"]["enabled"] = bool(sch["enabled"])
        for k in ("from", "to"):
            if k in sch:
                if not HHMM_RE.match(str(sch[k])):
                    raise ValueError(f"schedule.{k} must be HH:MM")
                s["schedule"][k] = str(sch[k])
        if "days" in sch:
            days = [d for d in DAYS if d in set(sch["days"])]
            s["schedule"]["days"] = days
        settings.update(s)
        if persist:
            save_settings()
    wake.set()
    for fn in settings_listeners:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print("settings listener failed:", e, flush=True)


def schedule_active(now=None):
    """True inside the scheduled window. A window like 22:00-06:00 runs past midnight and belongs to the day it starts."""
    sch = settings["schedule"]
    if not sch["enabled"] or not sch["days"]:
        return False
    now = now or datetime.now()
    minutes = now.hour * 60 + now.minute
    a = int(sch["from"][:2]) * 60 + int(sch["from"][3:])
    b = int(sch["to"][:2]) * 60 + int(sch["to"][3:])
    today, yesterday = DAYS[now.weekday()], DAYS[(now.weekday() - 1) % 7]
    if a == b:
        return today in sch["days"]
    if a < b:
        return a <= minutes < b and today in sch["days"]
    return (minutes >= a and today in sch["days"]) or (minutes < b and yesterday in sch["days"])


def alt_active():
    return settings["alt"] or schedule_active()


def current_limit():
    return settings["alt_limit"] if alt_active() else settings["limit"]


def current_speed():
    with jobs_lock:
        return sum(j.get("speed", 0) for j in jobs.values() if j["status"] == "Downloading")


def save_state():
    with jobs_lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(jobs, fh)
        os.replace(tmp, STATE_FILE)


def load_state():
    try:
        with open(STATE_FILE) as fh:
            jobs.update(json.load(fh))
    except (OSError, ValueError):
        pass
    for j in jobs.values():
        if j["status"] == "Downloading":
            j["status"] = "Queued"


def safe(name):
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .") or "download"


def run_job(j):
    ext = os.path.splitext(j["filename"])[1] or ".mkv"
    final_dir = os.path.join(DOWNLOAD_DIR, safe(j["category"]), safe(j["name"]))
    final_path = os.path.join(final_dir, safe(j["name"]) + ext)
    part = os.path.join(INCOMPLETE, f"{j['id']}.part")
    os.makedirs(INCOMPLETE, exist_ok=True)
    have = os.path.getsize(part) if os.path.exists(part) else 0
    link = ws_file_link(j["ident"])
    headers = {"Range": f"bytes={have}-"} if have else {}
    with http.get(link, headers=headers, stream=True, timeout=(15, 60)) as r:
        if r.status_code == 416:
            have = 0
            r.close()
            os.remove(part)
            raise RuntimeError("range rejected, restarting")
        r.raise_for_status()
        if have and r.status_code != 206:
            have = 0
        total = have + int(r.headers.get("Content-Length", 0))
        with jobs_lock:
            j["size"] = total or j["size"]
        mode = "ab" if have else "wb"
        done, last_save = have, time.time()
        lim, t0, base = current_limit(), time.time(), have      # throttle window, restarts when the limit changes
        st0, sbase = time.time(), have                           # speed window, restarts every 10 s
        with open(part, mode) as fh:
            for chunk in r.iter_content(256 << 10):
                if j["id"] in cancelled:
                    return False
                if settings["paused"]:
                    j["speed"] = 0
                    return False  # back to Queued, the .part resumes with a Range request later
                fh.write(chunk)
                done += len(chunk)
                j["done"] = done
                while True:
                    if current_limit() != lim:
                        lim, t0, base = current_limit(), time.time(), done
                    ahead = (done - base) / (lim * 1048576) - (time.time() - t0) if lim else 0
                    if ahead <= 0 or settings["paused"] or j["id"] in cancelled:
                        break
                    time.sleep(min(ahead, 0.5))  # short naps so pause and limit changes apply quickly
                now = time.time()
                if now - st0 >= 2:
                    j["speed"] = (done - sbase) / (now - st0)
                    if now - st0 >= 10:
                        st0, sbase = now, done
                if now - last_save > 15:
                    save_state()
                    last_save = now
    if j["size"] and done < j["size"] * 0.999:
        raise RuntimeError(f"incomplete download {done}/{j['size']}")
    if zero_filled(part):
        os.remove(part)
        raise BrokenFile("downloaded file is zero-filled (broken on Webshare)")
    if truncated(part):
        os.remove(part)
        raise BrokenFile("downloaded file is truncated (container declares more data than the file holds)")
    os.makedirs(final_dir, exist_ok=True)
    shutil.move(part, final_path)
    j["storage"] = final_dir
    return True


def worker():
    while True:
        if settings["paused"]:
            wake.wait(10)
            wake.clear()
            continue
        with jobs_lock:
            queued = sorted((j for j in jobs.values() if j["status"] == "Queued"), key=lambda j: j["added"])
            j = queued[0] if queued else None
            if j:
                j["status"] = "Downloading"
        if not j:
            wake.wait(10)
            wake.clear()
            continue
        save_state()
        print("start", j["name"], flush=True)
        try:
            ok = run_job(j)
            with jobs_lock:
                if not ok and jobs.get(j["id"]) is j and j["id"] not in cancelled:
                    j["status"], j["speed"] = "Queued", 0
                if ok:
                    j["status"], j["completed"], j["done"], j["speed"] = "Completed", time.time(), j["size"], 0
                    print("done", j["name"], flush=True)
        except Exception as e:  # noqa: BLE001 - keep the worker alive whatever happens
            print("job failed", j["name"], e, flush=True)
            if isinstance(e, FileUnavailable):
                mark_unavailable(j["ident"])
            with jobs_lock:
                j["retries"] = j.get("retries", 0) + 1
                j["error"] = str(e)
                if j["retries"] >= 5 or isinstance(e, FileUnavailable):
                    j["status"], j["completed"] = "Failed", time.time()
                else:
                    j["status"] = "Queued"
                j["speed"] = 0
            if not isinstance(e, FileUnavailable):
                time.sleep(min(60, 5 * j["retries"]))
        cancelled.discard(j["id"])
        save_state()


def add_job(ident, filename, size, nzb_name, category):
    jid = f"ws_{ident}"
    with jobs_lock:
        if jid in jobs and jobs[jid]["status"] in ("Queued", "Downloading"):
            return jid
        cancelled.discard(jid)  # stale cancel flag from an earlier delete would abort the re-added job
        jobs[jid] = {
            "id": jid, "ident": ident, "filename": filename, "name": safe(nzb_name), "category": category or "default",
            "size": size, "done": 0, "speed": 0, "status": "Queued", "added": time.time(), "retries": 0,
        }
    save_state()
    wake.set()
    return jid


def delete_active(jid):
    with jobs_lock:
        if jid in jobs and jobs[jid]["status"] in ("Queued", "Downloading"):
            cancelled.add(jid)
            jobs.pop(jid)
            try:
                os.remove(os.path.join(INCOMPLETE, f"{jid}.part"))
            except OSError:
                pass
            return True
    return False


# --------------------------------------------------------------------------- SABnzbd emulation

def mb(n):
    return f"{n / 1048576:.2f}"


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024


def timeleft(j):
    if not j.get("speed"):
        return "0:00:00"
    s = int(max(j["size"] - j["done"], 0) / j["speed"])
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def queue_slot(i, j):
    left = max(j["size"] - j["done"], 0)
    return {
        "status": j["status"], "index": i, "nzo_id": j["id"], "filename": j["name"], "cat": j["category"],
        "mb": mb(j["size"]), "mbleft": mb(left), "size": human(j["size"]), "sizeleft": human(left),
        "percentage": str(int(100 * j["done"] / j["size"])) if j["size"] else "0",
        "timeleft": timeleft(j), "priority": "Normal", "labels": [],
    }


def history_slot(j):
    return {
        "status": j["status"], "nzo_id": j["id"], "name": j["name"], "nzb_name": j["name"] + ".nzb",
        "category": j["category"], "storage": j.get("storage", ""), "path": j.get("storage", ""),
        "bytes": j["size"], "size": human(j["size"]), "fail_message": j.get("error", "") if j["status"] == "Failed" else "",
        "completed": int(j.get("completed", 0)), "download_time": 0, "script": "None", "report": "",
    }


@app.route("/sabnzbd/api", methods=["GET", "POST"])
def sab():
    mode = request.values.get("mode", "")
    if mode == "version":
        return jsonify(version="4.3.3")
    if not need_key():
        return jsonify(status=False, error="API Key Incorrect")
    name = request.values.get("name", "")

    if mode == "get_config":
        cats = [{"name": c, "dir": c, "pp": "", "script": "Default", "priority": -100}
                for c in ("*", "radarr", "sonarr", "movies", "tv")]
        return jsonify(config={"misc": {"complete_dir": DOWNLOAD_DIR, "enable_tv_sorting": False,
                                        "enable_movie_sorting": False, "enable_date_sorting": False,
                                        "pre_check": False, "history_retention": ""},
                               "categories": cats})
    if mode == "get_cats":
        return jsonify(categories=["*", "radarr", "sonarr"])
    if mode == "fullstatus":
        return jsonify(status={"completedir": DOWNLOAD_DIR, "version": "4.3.3"})

    if mode in ("addfile", "addurl"):
        ident = fname = size = None
        if mode == "addfile":
            up = next(iter(request.files.values()), None)
            body = up.read().decode("utf-8", "replace") if up else ""
            def meta(k):
                m = re.search(rf'<meta type="ws-{k}">(.*?)</meta>', body, re.S)
                return m.group(1) if m else None
            ident, fname, size = meta("ident"), meta("name"), meta("size")
            nzb_name = request.values.get("nzbname") or (os.path.splitext(up.filename or "")[0] if up else "")
        else:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(name).query)
            ident, fname, size = (q.get(k, [None])[0] for k in ("id", "name", "size"))
            nzb_name = request.values.get("nzbname") or fname
        if not ident:
            return jsonify(status=False, error="no webshare ident in nzb")
        fname = unescape(fname or ident)
        jid = add_job(ident, fname, int(size or 0), nzb_name or fname, request.values.get("cat"))
        return jsonify(status=True, nzo_ids=[jid])

    if mode in ("pause", "resume"):
        update_settings({"paused": mode == "pause"})
        return jsonify(status=True)

    if mode == "queue":
        if name in ("pause", "resume") and not request.values.get("value"):
            update_settings({"paused": name == "pause"})
            return jsonify(status=True)
        if name == "delete":
            for jid in request.values.get("value", "").split(","):
                delete_active(jid)
            save_state()
            return jsonify(status=True)
        with jobs_lock:
            active = sorted((j for j in jobs.values() if j["status"] in ("Queued", "Downloading")), key=lambda j: j["added"])
            slots = [queue_slot(i, j) for i, j in enumerate(active)]
        paused = settings["paused"]
        return jsonify(queue={"status": "Paused" if paused else "Downloading" if slots else "Idle", "paused": paused,
                              "speedlimit_abs": str(int(current_limit() * 1048576)), "kbpersec": f"{current_speed() / 1024:.2f}",
                              "slots": slots,
                              "noofslots": len(slots), "noofslots_total": len(slots)})

    if mode == "history":
        if name == "delete":
            for jid in request.values.get("value", "").split(","):
                with jobs_lock:
                    j = jobs.pop(jid, None)
                if j and request.values.get("del_files") == "1" and j.get("storage"):
                    shutil.rmtree(j["storage"], ignore_errors=True)
            save_state()
            return jsonify(status=True)
        cat = request.values.get("category")
        with jobs_lock:
            done = sorted((j for j in jobs.values() if j["status"] in ("Completed", "Failed")),
                          key=lambda j: j.get("completed", 0), reverse=True)
            if cat and cat != "*":
                done = [j for j in done if j["category"] == cat]
            slots = [history_slot(j) for j in done]
        return jsonify(history={"slots": slots, "noofslots": len(slots)})

    return jsonify(status=True)


# --------------------------------------------------------------------------- VIP -> protocol preference in Radarr/Sonarr

ARRS = [(n, os.environ.get(f"{n.upper()}_URL", "").rstrip("/"), os.environ.get(f"{n.upper()}_KEY", "")) for n in ("radarr", "sonarr")]
VIP_CHECK_MINUTES = float(os.environ.get("VIP_CHECK_MINUTES", "60"))
PRIORITY_VIP, PRIORITY_FREE = 25, 40
vip_state = {"vip": None, "checked": 0, "until": None}


def vip_active():
    xml = ws_post("user_data", wst=ws_token())
    if xml_field(xml, "status") != "OK":
        xml = ws_post("user_data", wst=ws_token(force=True))
    vip = xml_field(xml, "vip") == "1"
    until = None
    if vip and xml_field(xml, "vip_until"):
        try:  # Webshare reports Prague local time
            from zoneinfo import ZoneInfo
            until = datetime.strptime(xml_field(xml, "vip_until"), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=ZoneInfo("Europe/Prague")).isoformat()
        except (ValueError, KeyError):
            pass
    vip_state["until"] = until
    return vip


def sync_arr_preference(vip):
    """With VIP Webshare (10 MB/s) beats public torrents; without it (~300 KB/s) torrents should win ties.
    Webshare is the only usenet-protocol client, so the delay profile's preferred protocol decides ties between them."""
    want_proto, want_prio = ("usenet", PRIORITY_VIP) if vip else ("torrent", PRIORITY_FREE)
    for name, url, key in ARRS:
        if not url or not key:
            continue
        hdr = {"X-Api-Key": key}
        try:
            for d in http.get(f"{url}/api/v3/delayprofile", headers=hdr, timeout=30).json():
                if d.get("preferredProtocol") != want_proto:
                    d["preferredProtocol"] = want_proto
                    http.put(f"{url}/api/v3/delayprofile/{d['id']}", json=d, headers=hdr, timeout=30).raise_for_status()
                    print(f"{name}: delay profile {d['id']} now prefers {want_proto}", flush=True)
            for ix in http.get(f"{url}/api/v3/indexer", headers=hdr, timeout=30).json():
                if ix.get("name") == "Webshare" and ix.get("priority") != want_prio:
                    ix["priority"] = want_prio
                    http.put(f"{url}/api/v3/indexer/{ix['id']}?forceSave=true", json=ix, headers=hdr, timeout=60).raise_for_status()
                    print(f"{name}: Webshare indexer priority {want_prio}", flush=True)
        except (requests.RequestException, ValueError) as e:
            print(f"{name}: cannot sync protocol preference: {e}", flush=True)


def vip_watcher():
    while True:
        try:
            vip = vip_active()
            if vip != vip_state["vip"]:
                print(f"Webshare VIP {'active' if vip else 'NOT active'}", flush=True)
            vip_state.update(vip=vip, checked=time.time())
            sync_arr_preference(vip)
        except Exception as e:  # noqa: BLE001 - never let the watcher die
            print("vip check failed:", e, flush=True)
        time.sleep(VIP_CHECK_MINUTES * 60)


QUEUE_CHECK_MINUTES = float(os.environ.get("QUEUE_CHECK_MINUTES", "10"))
NOT_UPGRADE = ("Not an upgrade", "Not a Custom Format upgrade", "Not a quality revision upgrade")


def clean_rejected_imports():
    """A file can be worse than its name (Webshare has no measurements for ~15 % of files, "Bdrip.1080p" turned out 576p).
    Radarr/Sonarr then keep the finished download in the queue as "import pending" forever. Remove such Webshare items
    with blocklist, which deletes the files and lets the app search for another release."""
    for name, url, key in ARRS:
        if not url or not key:
            continue
        hdr = {"X-Api-Key": key}
        try:
            recs = http.get(f"{url}/api/v3/queue", params={"pageSize": 1000}, headers=hdr, timeout=60).json()["records"]
            for q in recs:
                if not str(q.get("downloadId", "")).startswith("ws_") or q.get("trackedDownloadState") not in ("importPending", "importBlocked"):
                    continue
                msgs = [m for sm in q.get("statusMessages", []) for m in sm.get("messages", [])]
                if msgs and all(any(m.startswith(p) for p in NOT_UPGRADE) for m in msgs):
                    http.delete(f"{url}/api/v3/queue/{q['id']}", params={"removeFromClient": "true", "blocklist": "true"},
                                headers=hdr, timeout=60).raise_for_status()
                    print(f"{name}: removed + blocklisted {q['title']!r}: {msgs[0]}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{name}: queue check failed: {e}", flush=True)


def queue_watcher():
    while True:
        time.sleep(QUEUE_CHECK_MINUTES * 60)
        clean_rejected_imports()


# --------------------------------------------------------------------------- control API + web UI

UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")


UI_AUTH = os.environ.get("UI_AUTH", "true").lower() not in ("0", "false", "no", "off")  # false: web UI/control API open to anyone who can reach the port


def control_key_ok():
    return not UI_AUTH or (request.headers.get("X-Api-Key") or request.values.get("apikey")) == API_KEY


def job_view(j):
    return {k: j.get(k) for k in ("id", "name", "category", "status", "size", "done", "speed", "added", "completed", "error", "retries")}


def status():
    with jobs_lock:
        active = sorted((j for j in jobs.values() if j["status"] in ("Queued", "Downloading")),
                        key=lambda j: (j["status"] != "Downloading", j["added"]))
        done = sorted((j for j in jobs.values() if j["status"] in ("Completed", "Failed")),
                      key=lambda j: j.get("completed", 0), reverse=True)
        queue = [job_view(j) for j in active]
        history = [job_view(j) for j in done[:30]]
    return {
        **json.loads(json.dumps(settings)),
        "alt_active": alt_active(), "schedule_active": schedule_active(), "current_limit": current_limit(),
        "speed": current_speed(), "left": sum(max(q["size"] - q["done"], 0) for q in queue),
        "downloading": next((q["name"] for q in queue if q["status"] == "Downloading"), None),
        "queue": queue, "history": history, "vip": vip_state["vip"], "vip_until": vip_state["until"], "version": os.environ.get("APP_VERSION", "dev"),
    }


@app.route("/")
def ui():
    try:
        with open(UI_FILE, encoding="utf-8") as fh:
            return Response(fh.read(), mimetype="text/html")
    except OSError:
        return Response("ui.html missing", status=500)


@app.route("/control/status")
def control_status():
    if not control_key_ok():
        return jsonify(error="bad api key"), 401
    return jsonify(status())


@app.route("/control/settings", methods=["POST"])
def control_settings():
    if not control_key_ok():
        return jsonify(error="bad api key"), 401
    try:
        update_settings(request.get_json(force=True, silent=True) or {})
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(status())


@app.route("/control/job/<jid>/<action>", methods=["POST"])
def control_job(jid, action):
    if not control_key_ok():
        return jsonify(error="bad api key"), 401
    if action == "delete":
        if not delete_active(jid):
            with jobs_lock:
                jobs.pop(jid, None)  # history entry; files stay, Radarr/Sonarr own them
    elif action == "retry":
        with jobs_lock:
            j = jobs.get(jid)
            if not j or j["status"] != "Failed":
                return jsonify(error="only failed jobs can be retried"), 400
            j.update(status="Queued", retries=0, error="", done=0, added=time.time())
        with _unavailable_lock:
            _unavailable.pop(j["ident"], None)  # an explicit retry overrides the "Webshare refused it" memory
        try:
            os.remove(os.path.join(INCOMPLETE, f"{jid}.part"))
        except OSError:
            pass
        wake.set()
    else:
        return jsonify(error="unknown action"), 400
    save_state()
    return jsonify(status())


# --------------------------------------------------------------------------- MQTT -> Home Assistant (optional)

MQTT_HOST = os.environ.get("MQTT_HOST", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_PREFIX = os.environ.get("MQTT_PREFIX", "webshare-arr").strip("/")
MQTT_DISCOVERY = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant").strip("/")


def mqtt_start():
    import paho.mqtt.client as mqtt

    base, avail = MQTT_PREFIX, f"{MQTT_PREFIX}/availability"
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{MQTT_PREFIX}-{os.getpid()}")
    if os.environ.get("MQTT_USER"):
        client.username_pw_set(os.environ["MQTT_USER"], os.environ.get("MQTT_PASS", ""))
    client.will_set(avail, "offline", retain=True)
    device = {"identifiers": [MQTT_PREFIX], "name": "Webshare-arr", "manufacturer": "webshare-arr",
              "sw_version": os.environ.get("APP_VERSION", "dev"), "configuration_url": os.environ.get("PUBLIC_URL") or None}
    device = {k: v for k, v in device.items() if v}
    st = f"{base}/state"

    def ent(component, key, name, **extra):
        cfg = {"name": name, "unique_id": f"{MQTT_PREFIX}_{key}", "object_id": f"webshare_{key}", "device": device,
               "availability_topic": avail, "state_topic": st, **extra}
        if "command_topic" in extra or component in ("switch", "number", "text"):
            cfg.setdefault("command_topic", f"{base}/set/{key}")
        return f"{MQTT_DISCOVERY}/{component}/{MQTT_PREFIX}/{key}/config", cfg

    onoff = {"payload_on": "ON", "payload_off": "OFF", "state_on": "ON", "state_off": "OFF"}
    entities = [
        ent("switch", "paused", "Pauza", icon="mdi:pause-circle", value_template="{{ 'ON' if value_json.paused else 'OFF' }}", **onoff),
        ent("switch", "alt", "Alternativní limit", icon="mdi:speedometer-slow", value_template="{{ 'ON' if value_json.alt else 'OFF' }}", **onoff),
        ent("switch", "schedule", "Plánovač limitu", icon="mdi:calendar-clock", value_template="{{ 'ON' if value_json.schedule.enabled else 'OFF' }}", **onoff),
        ent("number", "limit", "Limit rychlosti", icon="mdi:speedometer", min=0, max=100, step=0.5, mode="box",
            unit_of_measurement="MB/s", value_template="{{ value_json.limit }}"),
        ent("number", "alt_limit", "Alternativní limit rychlosti", icon="mdi:speedometer-slow", min=0, max=100, step=0.1, mode="box",
            unit_of_measurement="MB/s", value_template="{{ value_json.alt_limit }}"),
        ent("text", "schedule_from", "Plánovač od", icon="mdi:clock-start", pattern="^([01][0-9]|2[0-3]):[0-5][0-9]$", min=5, max=5,
            value_template="{{ value_json.schedule['from'] }}"),
        ent("text", "schedule_to", "Plánovač do", icon="mdi:clock-end", pattern="^([01][0-9]|2[0-3]):[0-5][0-9]$", min=5, max=5,
            value_template="{{ value_json.schedule.to }}"),
        ent("sensor", "speed", "Rychlost", icon="mdi:download", unit_of_measurement="MB/s", device_class="data_rate",
            state_class="measurement", suggested_display_precision=2, value_template="{{ (value_json.speed / 1048576) | round(2) }}"),
        ent("sensor", "current_limit", "Aktuální limit", icon="mdi:speedometer", unit_of_measurement="MB/s", device_class="data_rate",
            value_template="{{ value_json.current_limit }}"),
        ent("sensor", "queue", "Fronta", icon="mdi:tray-full", unit_of_measurement="položek", state_class="measurement",
            value_template="{{ value_json.queue }}"),
        ent("sensor", "left", "Zbývá stáhnout", icon="mdi:download-outline", unit_of_measurement="GB", device_class="data_size",
            suggested_display_precision=1, value_template="{{ (value_json.left / 1073741824) | round(2) }}"),
        ent("sensor", "downloading", "Stahuje se", icon="mdi:file-download", value_template="{{ value_json.downloading or 'nic' }}"),
        ent("binary_sensor", "alt_active", "Alternativní limit aktivní", icon="mdi:turtle", payload_on="ON", payload_off="OFF",
            value_template="{{ 'ON' if value_json.alt_active else 'OFF' }}"),
        ent("sensor", "vip_until", "VIP do", icon="mdi:crown-outline", device_class="timestamp",
            value_template="{{ value_json.vip_until or None }}"),
        ent("binary_sensor", "vip", "VIP", icon="mdi:crown", payload_on="ON", payload_off="OFF",
            value_template="{{ 'ON' if value_json.vip else 'OFF' }}"),
    ]

    def payload():
        s = status()
        s["queue"], s["history"] = len(s["queue"]), None
        return json.dumps(s)

    last = {"payload": None, "t": 0}

    def publish(force=False):
        p = payload()
        if force or p != last["payload"] or time.time() - last["t"] > 300:
            client.publish(st, p, retain=True)
            last.update(payload=p, t=time.time())

    def on_connect(c, userdata, flags, rc, props=None):
        if rc != 0:
            print("mqtt connect failed:", rc, flush=True)
            return
        for topic, cfg in entities:
            c.publish(topic, json.dumps(cfg), retain=True)
        c.subscribe(f"{base}/set/#")
        c.publish(avail, "online", retain=True)
        publish(force=True)
        print("mqtt connected", flush=True)

    def on_message(c, userdata, msg):
        key, val = msg.topic.rsplit("/", 1)[-1], msg.payload.decode("utf-8", "replace").strip()
        try:
            if key in ("paused", "alt"):
                update_settings({key: val.upper() in ("ON", "1", "TRUE")})
            elif key == "schedule":
                update_settings({"schedule": {"enabled": val.upper() in ("ON", "1", "TRUE")}})
            elif key in ("limit", "alt_limit"):
                update_settings({key: val})
            elif key in ("schedule_from", "schedule_to"):
                update_settings({"schedule": {key.split("_")[1]: val}})
        except (ValueError, TypeError) as e:
            print(f"mqtt: bad value for {key}: {val!r} ({e})", flush=True)
        publish(force=True)

    client.on_connect, client.on_message = on_connect, on_message
    settings_listeners.append(lambda: publish(force=True) if client.is_connected() else None)
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()

    def ticker():
        while True:
            time.sleep(5)
            if client.is_connected():
                try:
                    publish()
                except Exception as e:  # noqa: BLE001
                    print("mqtt publish failed:", e, flush=True)

    threading.Thread(target=ticker, daemon=True).start()


@app.route("/health")
def health():
    return jsonify(ok=True, version=os.environ.get("APP_VERSION", "dev"), jobs=len(jobs), vip=vip_state["vip"])


if __name__ == "__main__":
    os.umask(0o002)  # group-writable, matches the arr containers (UMASK=002)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(INCOMPLETE, exist_ok=True)
    load_state()
    load_settings()
    load_unavailable()
    load_fileinfo()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=vip_watcher, daemon=True).start()
    threading.Thread(target=queue_watcher, daemon=True).start()
    if MQTT_HOST:
        mqtt_start()
    from waitress import serve
    serve(app, host="0.0.0.0", port=PORT, threads=8)
