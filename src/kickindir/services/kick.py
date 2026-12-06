"""Kick API'si: kanal, VOD, klip ve canli yayin bilgisi, HLS listeleri."""

import calendar
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from curl_cffi import requests as cffi_requests

from kickindir.config import DATA_DIR, QUALITIES, log
from kickindir.core.i18n import t


# ---------- Kick API ----------
def kick_get(url):
    r = cffi_requests.get(url, impersonate="chrome", timeout=20)
    if r.status_code == 404:
        raise LookupError("not found")
    r.raise_for_status()
    return r.json()


# ---------- anlik olaylar (Pusher) ----------
# Kick Pusher anahtarini artik web.kick.com'daki bir API'den dagitiyor ve degistirebiliyor (2026-11: eski
# 32cbd69e... anahtari "not in this cluster" ile reddediliyor). Anahtar oradan alinir; alinamazsa bilinen son anahtar.
PUSHER_KEY = "34bf7a0ff419a2a775b9"
PUSHER_CLUSTER = "us2"
_PUSHER_TTL = 6 * 3600
_pusher = {"at": 0.0, "url": ""}
_pusher_lock = threading.Lock()


def pusher_url():
    """Kick'in Pusher websocket adresi; 6 saat onbellekli."""
    with _pusher_lock:
        if _pusher["url"] and time.time() - _pusher["at"] < _PUSHER_TTL:
            return _pusher["url"]
        key, cluster = PUSHER_KEY, PUSHER_CLUSTER
        try:
            r = cffi_requests.post("https://web.kick.com/api/v1/realtime/connection", impersonate="chrome", timeout=15,
                                   json={"client": {"id": "kick-indirici", "type": "web"},
                                         "capabilities": {"accepted_providers": [{"provider": "pusher"}]}})
            r.raise_for_status()
            for c in (r.json().get("data") or {}).get("connections") or []:
                cred = c.get("credentials") or {}
                if c.get("provider") == "pusher" and re.fullmatch(r"[a-f0-9]{20}", cred.get("app_key") or "") \
                        and re.fullmatch(r"[a-z0-9-]{1,20}", cred.get("cluster") or ""):
                    key, cluster = cred["app_key"], cred["cluster"]
                    break
        except Exception as e:  # noqa: BLE001 - bilinen anahtarla devam
            log.info("pusher anahtari alinamadi: %s", e)
        _pusher["url"] = f"wss://ws-{cluster}.pusher.com/app/{key}?protocol=7&client=js&version=8.4.0&flash=false"
        _pusher["at"] = time.time()
        return _pusher["url"]


def pusher_forget():
    """Baglanti anahtar hatasiyla reddedildiyse bir sonraki pusher_url() yeniden sorar."""
    with _pusher_lock:
        _pusher["at"] = 0.0


# ---------- VOD'lar (2026-12: Kick'in yeni VOD sistemi) ----------
# Kick VOD'lari yeni bir sisteme tasidi: kimlikler UUIDv7 (ilk 48 bit = yayinin baslangici, ms), liste
# web.kick.com/api/v1/channels/<id>/videos, oynatma adresi POST .../stream/<id>/playback. Eski /api/v1/video
# kapandi (405), eski listede "source" bos. Yayinin ham HLS'i hala stream.kick.com'da ve jetonsuz acilir: oynatma
# servisinin verdigi listenin parca adreslerinden bulunur (oynaticilar, serit, kesit eski haliyle onu kullanir).
WEB_API = "https://web.kick.com/api/v1"
_WEB_HEADERS = {"x-app-platform": "web", "referer": "https://kick.com/", "accept": "application/json"}
_PLAYBACK_BODY = {"video_player": {"player": {}}, "video_session": {}, "user_session": {"non_personalised_ads": True}}
_OLD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4")      # eski sistemin kimlikleri UUIDv4
_STORE = os.path.join(DATA_DIR, "kick_vods.json")      # {"map": {eski: yeni}, "src": {yeni: ham HLS}}
_store = None
_store_lock = threading.Lock()


def web_get(path):
    r = cffi_requests.get(WEB_API + path, headers=_WEB_HEADERS, impersonate="chrome", timeout=20)
    if r.status_code == 404:
        raise LookupError("not found")
    r.raise_for_status()
    return r.json()


def _vods():
    global _store
    with _store_lock:
        if _store is None:
            try:
                with open(_STORE, encoding="utf-8") as f:
                    _store = json.load(f)
            except (OSError, ValueError):
                _store = {}
            _store.setdefault("map", {})
            _store.setdefault("src", {})
        return _store


def _vods_save():
    with _store_lock:
        if len(_store["src"]) > 2000:       # en eskiler (ekleme sirasi) atilir
            _store["src"] = dict(list(_store["src"].items())[-1500:])
        tmp = _STORE + ".tmp"
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_store, f)
            os.replace(tmp, _STORE)
        except OSError as e:
            log.info("vod kayitlari yazilamadi: %s", e)


def _norm_time(text):
    """'2026-12-05T17:04:45Z' -> '2026-12-05 17:04:45' (eski API'nin bicimi; arayuz ve kick_time ikisini de okur)."""
    m = re.match(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)", text or "")
    return f"{m.group(1)} {m.group(2)}" if m else ""


def _id_time(vid):
    """UUIDv7'nin zamani (yayinin baslangici) ya da ''."""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(vid.replace("-", "")[:12], 16) / 1000))
    except ValueError:
        return ""


def _learn_ids(slug, items):
    """Eski kimlik -> yeni kimlik: eski liste (kick.com/api/v2) ayni yayinlari eski kimlikle hala veriyor;
    baslangic saatleri eslesir. Kayitli kesitler / kuyruk eski adreslerle de acilsin diye."""
    try:
        old = kick_get(f"https://kick.com/api/v2/channels/{slug}/videos")
    except Exception as e:  # noqa: BLE001 - eslesme olmadan da liste calisir
        log.info("eski vod listesi alinamadi (%s): %s", slug, e)
        return
    by_start = {_norm_time(x.get("start_time")): x["id"] for x in items if x.get("id")}
    store, new = _vods(), False
    for v in old if isinstance(old, list) else []:
        uid = (v.get("video") or {}).get("uuid")
        vid = by_start.get(_norm_time(v.get("start_time")))
        if uid and vid and store["map"].get(uid) != vid:
            store["map"][uid] = vid
            new = True
    if new:
        _vods_save()


def vod_id(uuid, slug=None):
    """Guncel VOD kimligi: eski kimlik eslestirilir (gerekirse kanal listelerinden), yenisi oldugu gibi."""
    if not uuid or not _OLD_ID.match(uuid):
        return uuid
    hit = _vods()["map"].get(uuid)
    if hit or not slug:
        return hit or uuid
    try:
        _learn_ids(slug, channel_videos(kick_get(f"https://kick.com/api/v2/channels/{slug}")["id"]))
    except Exception as e:  # noqa: BLE001
        log.info("eski vod eslenemedi (%s/%s): %s", slug, uuid, e)
    return _vods()["map"].get(uuid, uuid)


def current_url(url):
    """VOD adresindeki eski kimligi yenisiyle degistirir (yt-dlp yeni sistemi bilir, eskisini bulamaz)."""
    m = re.search(r"kick\.com/([A-Za-z0-9_-]+)/videos/([0-9a-f-]{36})", url or "")
    if not m:
        return url
    vid = vod_id(m.group(2), m.group(1).lower())
    return url.replace(m.group(2), vid) if vid != m.group(2) else url


def channel_videos(channel_id):
    return web_get(f"/channels/{channel_id}/videos").get("data") or []


def _playback(vid):
    r = cffi_requests.post(f"{WEB_API}/stream/{vid}/playback", impersonate="chrome", timeout=20,
                           headers={**_WEB_HEADERS, "content-type": "application/json"}, json=_PLAYBACK_BODY)
    if r.status_code == 404:
        raise LookupError("not found")
    r.raise_for_status()
    return r.json()


def _raw_master(manifest_url):
    """Oynatma servisinin listesinden yayinin ham ana listesi (stream.kick.com/.../media/hls/master.m3u8).
    Alt listenin yalnizca basi okunur (uzun yayinda alt liste MB'larca). Bulunamazsa servisin listesi."""
    master = cffi_requests.get(manifest_url, impersonate="chrome", timeout=20).text
    m = re.search(r"(https://stream\.kick\.com/\S+?/media/hls/)", master)
    if m:
        return m.group(1) + "master.m3u8"
    first = next((x.strip() for x in master.splitlines() if x.strip() and not x.startswith("#")), "")
    if first:
        r = cffi_requests.get(urllib.parse.urljoin(manifest_url, first), impersonate="chrome", timeout=20, stream=True)
        head = b""
        try:
            for chunk in r.iter_content():
                head += chunk
                m = re.search(rb"(https://stream\.kick\.com/\S+?/media/hls/)", head)
                if m:
                    return m.group(1).decode() + "master.m3u8"
                if len(head) > 64 << 10:
                    break
        finally:
            r.close()
    return manifest_url


def vod_source(vid, pb=None):
    """VOD'un ham HLS ana listesi; diskte saklanir (adres yayin boyunca degismez)."""
    store = _vods()
    if store["src"].get(vid):
        return store["src"][vid]
    pb = pb or _playback(vid)
    pu = pb.get("playback_url") or {}
    # suren yayinda servis ham klasoru dogrudan da verir (dvr / thumbnail: .../media/...)
    m = re.match(r"(https://stream\.kick\.com/\S+?/media/)", pu.get("dvr") or pu.get("thumbnail") or "")
    if m:
        src = m.group(1) + "hls/master.m3u8"
    elif pu.get("vod"):
        src = _raw_master(pu["vod"])
    else:
        return ""
    if "stream.kick.com" in src:
        store["src"][vid] = src
        _vods_save()
    return src


_VIDEO_TTL = 60
_video_cache = {}               # uuid -> (zaman, yanit)
_video_locks = {}               # uuid -> kilit: ayni anda gelen iki istek tek API cagrisi yapar
_video_guard = threading.Lock()


def _video_info(uuid, slug=None):
    """Eski /api/v1/video yanitinin bu uygulamanin kullandigi kismi: {"uuid", "source", "livestream": {...}}."""
    vid = vod_id(uuid, slug)
    pb = _playback(vid)
    sess = pb.get("video_session") or {}
    creator = sess.get("creator_id")
    if not creator:
        raise LookupError("not found")
    item = next((x for x in channel_videos(creator) if x.get("id") == vid), {})
    ch = item.get("channel") or {}
    start = _norm_time(item.get("start_time")) or _id_time(vid)
    cat = item.get("category") or {}
    return {
        "uuid": vid,
        "source": vod_source(vid, pb),
        "livestream": {
            "channel_id": int(creator),
            "start_time": start,
            "created_at": start,
            "duration": int((item.get("duration") or sess.get("video_duration") or 0) * 1000),   # eski API gibi ms
            "session_title": item.get("title") or sess.get("video_title") or "",
            "is_live": bool(item.get("is_live")),
            "thumbnail": item.get("thumbnail") or {},
            "categories": [cat] if cat.get("name") else [],
            "channel": {"id": int(creator), "slug": ch.get("slug") or slug or "",
                        "user": {"username": ch.get("username") or ""}},
        },
    }


def video_info(uuid, slug=None):
    """VOD bilgisi, 60 sn onbellekli. Editor acilisinda vod_source ve serit ayni anda sorar."""
    with _video_guard:
        lock = _video_locks.setdefault(uuid, threading.Lock())
    with lock:
        hit = _video_cache.get(uuid)
        if hit and time.monotonic() - hit[0] < _VIDEO_TTL:
            return hit[1]
        v = _video_info(uuid, slug)
        with _video_guard:
            _video_cache[uuid] = (time.monotonic(), v)
            if len(_video_cache) > 64:
                for k in [k for k, (ts, _) in _video_cache.items() if time.monotonic() - ts >= _VIDEO_TTL]:
                    del _video_cache[k]
                    _video_locks.pop(k, None)
        return v


def parse_link(text):
    """Linkten (kanal_slug, vod_uuid, klip_mi) cikarir."""
    text = text.strip()
    if re.search(r"/clips?/|[?&]clip=", text):
        return None, None, True
    m = re.search(r"kick\.com/video/([0-9a-f-]{36})", text)
    if m:
        return None, m.group(1), False
    m = re.search(r"kick\.com/([A-Za-z0-9_-]+)(?:/videos/([0-9a-f-]{36}))?", text)
    if m:
        return m.group(1).lower(), m.group(2), False
    if re.fullmatch(r"[A-Za-z0-9_-]+", text):   # sadece kanal adi yazildiysa
        return text.lower(), None, False
    return None, None, False


def kick_error(e):
    if isinstance(e, LookupError):
        return t("err.notFound")
    return t("err.kickUnreachable", e=str(e)[:120])


def vod_channel(uuid):
    return video_info(uuid)["livestream"]["channel"]["slug"]


def live_info(ch):
    """Kanal su an canliysa yayin bilgisi, degilse None. (playback_url kapaliyken de dolu gelir.)"""
    ls = ch.get("livestream")
    if not ls or not ls.get("is_live") or not ch.get("playback_url"):
        return None
    return {
        "title": ls.get("session_title") or "",
        "viewers": ls.get("viewer_count") or 0,
        "start": ls.get("start_time") or ls.get("created_at") or "",
        "thumb": (ls.get("thumbnail") or {}).get("url") or "",
        "category": ((ls.get("categories") or [{}])[0] or {}).get("name", ""),
        "source": ch.get("playback_url") or "",     # HLS: arayuzdeki canli oynatici
    }


def hls_variants(master_url):
    """Ana HLS listesindeki surumler. name: '1080p60' gibi (cozunurluk + kare hizi)."""
    master = cffi_requests.get(master_url, impersonate="chrome", timeout=20).text
    out, inf = [], None
    for line in master.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            inf = line
        elif line and not line.startswith("#") and inf is not None:
            bw = re.search(r"BANDWIDTH=(\d+)", inf)
            res = re.search(r"RESOLUTION=\d+x(\d+)", inf)
            fps = re.search(r"FRAME-RATE=([\d.]+)", inf)
            name = f"{res.group(1)}p{round(float(fps.group(1))) if fps else ''}" if res else ""
            out.append({"name": name, "bw": int(bw.group(1)) if bw else 0, "video": bool(res),
                        "url": urllib.parse.urljoin(master_url, line)})
            inf = None
    return out


def live_variant(master_url, quality):
    """Canli kayit icin secilen kalitenin medya listesi; yoksa en iyisi.
    ffmpeg'e ana liste verilirse tum surumleri birden ceker, o yuzden tek surum secilir."""
    video = [v for v in hls_variants(master_url) if v["video"]]
    if not video:
        return master_url
    match = [v for v in video if quality != QUALITIES[0] and v["name"].startswith(quality)]
    return max(match or video, key=lambda v: v["bw"])["url"]


_CHANNEL_THUMB = re.compile(r"/api/v\d+/channels/\d+/thumbnail\b")


def vod_thumb(url):
    """Kick bazi kanallarda her VOD icin ayni kanal kapagini verir (web.kick.com/api/v1/channels/<id>/thumbnail.jpeg):
    bu yayinin kendi karesi degil, o yuzden kapak yok sayilir (arayuz yedegi gosterir ve gercek kareyi ister)."""
    return "" if not url or _CHANNEL_THUMB.search(url) else url


def fetch_channel(slug):
    ch = kick_get(f"https://kick.com/api/v2/channels/{slug}")
    user = ch.get("user") or {}
    items = [v for v in channel_videos(ch["id"]) if v.get("id")]
    threading.Thread(target=_learn_ids, args=(slug, items), daemon=True).start()

    def source(v):          # kart onizlemesi / oynatici icin; diskte yoksa oynatma servisinden (paralel)
        try:
            return vod_source(v["id"])
        except Exception as e:  # noqa: BLE001 - kaynaksiz kart da acilir (editor yeniden sorar)
            log.info("vod kaynagi alinamadi (%s): %s", v["id"], e)
            return ""

    with ThreadPoolExecutor(6) as pool:
        sources = list(pool.map(source, items))
    vods = []
    for v, src in zip(items, sources):
        cat = (v.get("category") or {}).get("name", "")
        thumb = (v.get("thumbnail") or {}).get("src") or ""
        vods.append({
            "url": f"https://kick.com/{slug}/videos/{v['id']}",
            "uuid": v["id"],
            "title": v.get("title") or v["id"],
            "start": _norm_time(v.get("start_time")) or _id_time(v["id"]),
            "duration": int(v.get("duration") or 0),
            "views": v.get("viewer_count") or 0,
            # suren yayinda kanal kapagi o anki karedir; biten yayinda kanal kapagi baska yayina ait olabilir
            "thumb": thumb if v.get("is_live") else vod_thumb(thumb),
            "category": cat,
            "categories": [cat] if cat else [],
            "live": bool(v.get("is_live")),     # suren yayin da listede gelir
            "source": src,                       # HLS ana listesi: kart uzerinde onizleme / oynatici
        })
    return {
        "id": ch.get("id"),
        "slug": slug,
        "name": user.get("username") or slug,
        "avatar": user.get("profile_pic") or "",
        "followers": ch.get("followers_count") or 0,
        "verified": bool(ch.get("verified")),
        "live": live_info(ch),
    }, vods


def fetch_clips(slug, sort="date", cursor=None):
    """Kanalin kliplerinden bir sayfa (20 adet) ve sonraki sayfanin cursor'u."""
    url = f"https://kick.com/api/v2/channels/{slug}/clips"
    params = ["sort=view", "time=all"] if sort == "view" else []
    if cursor:
        params.append("cursor=" + urllib.parse.quote(cursor))
    if params:
        url += "?" + "&".join(params)
    data = kick_get(url)
    clips = []
    for c in data.get("clips") or []:
        clips.append({
            "url": f"https://kick.com/{slug}/clips/{c['id']}",
            "uuid": c["id"],
            "title": c.get("title") or c["id"],
            "start": c.get("created_at") or "",
            "duration": c.get("duration") or 0,
            "views": c.get("views") or c.get("view_count") or 0,
            "thumb": c.get("thumbnail_url") or "",
            "category": (c.get("category") or {}).get("name", ""),
            "creator": (c.get("creator") or {}).get("username", ""),
            "source": c.get("video_url") or c.get("clip_url") or "",   # HLS: onizleme / oynatici
        })
    return clips, data.get("nextCursor")


def kick_time(text):
    """Kick'in tarih metni ('2026-10-03 20:36:38', '...T20:36:38Z', '+00:00') -> epoch sn (UTC)."""
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)", text or "")
    if not m:
        raise ValueError(f"tarih anlaşılamadı: {text!r}")
    return calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))


def playlist_duration(master_url):
    """VOD suresi API'de yoksa (yayin yeni bittiyse 0 gelir) en dusuk surumun parca sureleri toplami."""
    variants = hls_variants(master_url)
    url = min(variants, key=lambda x: x["bw"] or 1 << 40)["url"] if variants else master_url
    text = cffi_requests.get(url, impersonate="chrome", timeout=20).text
    return sum(float(x[8:].split(",")[0]) for x in text.splitlines() if x.startswith("#EXTINF:"))
