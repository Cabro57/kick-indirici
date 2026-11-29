"""Favori yayincilar: canli durumu, yeni VOD sayaci, otomatik indirme."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from kickindir.config import LIVE_FAST, LIVE_FAST_FOR, LIVE_POLL, log
from kickindir.core.i18n import t
from kickindir.services.kick import (fetch_channel, kick_error, kick_get, live_info, parse_link, pusher_forget,
                                     pusher_url, vod_channel)
from kickindir.services.notify import toast


class FavoritesMixin:
    """Favori yayincilar: canli durumu, yeni VOD sayaci, otomatik indirme."""

    def favorites(self):
        with self._fav_lock:
            return [dict(f) for f in self._favorites]

    def favorite_add(self, text):
        """Kanal adi, kanal linki ya da VOD linkiyle favori ekler."""
        slug, uuid, is_clip = parse_link(text or "")
        if is_clip or (not slug and not uuid):
            return {"ok": False, "error": t("err.badChannel")}
        try:
            channel, vods = fetch_channel(slug or vod_channel(uuid))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": kick_error(e)}
        fav = {"slug": channel["slug"], "name": channel["name"], "avatar": channel["avatar"],
               "seen": max((v["start"] for v in vods), default="")}
        with self._fav_lock:
            if not any(f["slug"] == fav["slug"] for f in self._favorites):
                self._favorites.append(fav)
        self._save()
        return {"ok": True, "favorite": fav, "favorites": self.favorites()}

    def favorite_set(self, slug, data):
        """Favorinin otomatik islerini acar/kapatir: autoDownload (yeni VOD gelince indir),
        autoRecord (canliya gecince kaydet). autoDownload acilinca o ana kadarki VOD'lar
        indirilmez; yalnizca bundan sonra gelenler."""
        data = data or {}
        with self._fav_lock:
            fav = next((f for f in self._favorites if f["slug"] == slug), None)
        if fav is None:
            return {"ok": False, "error": t("err.favNotFound")}
        auto_seen = None
        if data.get("autoDownload") is True and not fav.get("autoDownload"):
            try:
                _, vods = fetch_channel(slug)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": kick_error(e)}
            auto_seen = max((v["start"] for v in vods), default="")
        with self._fav_lock:
            for key in ("autoDownload", "autoRecord"):
                if isinstance(data.get(key), bool):
                    fav[key] = data[key]
            if auto_seen is not None:
                fav["autoSeen"] = auto_seen
        self._save()
        if fav.get("autoRecord") or fav.get("autoDownload"):
            self._live_wake.set()       # bir sonraki turu beklemeden kontrol et
        return {"ok": True, "favorites": self.favorites()}

    def favorite_remove(self, slug):
        with self._fav_lock:
            self._favorites = [f for f in self._favorites if f["slug"] != slug]
        self._save()
        return self.favorites()

    def favorites_refresh(self):
        """Her favori icin: canli mi (live), son bakistan beri kac yeni VOD var (newVods),
        en yeni VOD (latest). Kick'e ulasilamayan kanal {"ok": False} doner."""
        def check(f):
            try:
                channel, vods = fetch_channel(f["slug"])
            except Exception as e:  # noqa: BLE001 - bir kanal hatasi digerlerini durdurmaz
                log.info("favori %s alinamadi: %s", f["slug"], e)
                return f["slug"], {"ok": False, "error": kick_error(e)}
            seen = f.get("seen") or ""
            return f["slug"], {
                "ok": True, "name": channel["name"], "avatar": channel["avatar"], "live": channel["live"],
                "newVods": sum(1 for v in vods if seen and v["start"] > seen),
                "latest": max(vods, key=lambda v: v["start"]) if vods else None,
            }

        favs = self.favorites()
        if not favs:
            return {}
        with ThreadPoolExecutor(max_workers=min(6, len(favs))) as pool:
            status = dict(pool.map(check, favs))
        with self._fav_lock:      # yayinci adini ya da resmini degistirdiyse sakla
            for f in self._favorites:
                st = status.get(f["slug"])
                if st and st["ok"]:
                    f["name"], f["avatar"] = st["name"], st["avatar"]
        self._save()
        return status

    def live_status(self, slug):
        """Kanal su an canliysa yayin bilgisi. Kayit icin enqueue([{"url": kanal linki, "live": True}])."""
        try:
            ch = kick_get(f"https://kick.com/api/v2/channels/{slug}")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": kick_error(e)}
        return {"ok": True, "live": live_info(ch)}

    def _mark_seen(self, slug, vods):
        """Favori kanal acildiysa son bakisi gunceller ve oncekini dondurur; favori degilse None."""
        latest = max((v["start"] for v in vods), default="")
        with self._fav_lock:
            fav = next((f for f in self._favorites if f["slug"] == slug), None)
            if fav is None:
                return None
            before = fav.get("seen") or ""
            fav["seen"] = max(before, latest)
        if fav["seen"] != before:
            self._save()
        return before

    def _watch_live(self):
        """Favorilerin canli durumunu LIVE_POLL saniyede bir kontrol eder. Canliya gecen olursa
        bildirim (notifyLive) ve sync'te liveFavorites. Ilk tur yalnizca durumu ogrenir.

        Otomatik isler (favori basina, favorite_set ile acilir):
        - autoRecord: canli yayin kaydi baslatilir. Yayin basina bir kez: kullanici kaydi durdurursa
          ayni yayin icin yeniden baslamaz. Program acildiginda yayin suruyorsa da baslar.
        - autoDownload: autoSeen'den yeni ve bitmis VOD'lar kuyruga girer (program kapaliyken
          gelenler de). Suren yayinin VOD'u yayin bitince alinir."""
        first = True
        self._fav_ids = {}              # kanal adi -> kanal no (anlik olay aboneligi icin)
        self._live_fast_until = 0.0     # olay geldiyse bu ana dek kisa aralikla kontrol
        threading.Thread(target=self._live_events, name="live-events", daemon=True).start()
        while not self._closing:
            favs = self.favorites()
            if favs:
                def check(f):
                    try:
                        if f.get("autoDownload"):
                            channel, vods = fetch_channel(f["slug"])
                            self._fav_ids[f["slug"]] = channel["id"]
                            return f, channel["live"], vods
                        ch = kick_get(f"https://kick.com/api/v2/channels/{f['slug']}")
                        self._fav_ids[f["slug"]] = ch.get("id")
                        return f, live_info(ch), None
                    except Exception as e:  # noqa: BLE001 - bir kanal hatasi digerlerini durdurmaz
                        log.info("canli kontrolu %s: %s", f["slug"], e)
                        return f, False, None     # bilinmiyor: eski durum kalsin
                with ThreadPoolExecutor(max_workers=min(6, len(favs))) as pool:
                    results = list(pool.map(check, favs))
                now = set(self._live_favs)
                for f, live, vods in results:
                    if live is False:
                        continue
                    if live and f["slug"] not in now:
                        now.add(f["slug"])
                        if not first and self._prefs["notifyLive"]:
                            toast(t("live.isLive", name=f["name"]), live["title"] or f["name"])
                    elif not live:
                        now.discard(f["slug"])
                    if live and f.get("autoRecord") and self._auto_started.get(f["slug"]) != live["start"]:
                        self._auto_started[f["slug"]] = live["start"]
                        log.info("otomatik kayit: %s", f["slug"])
                        self.enqueue([{"url": f"https://kick.com/{f['slug']}", "live": True,
                                       "title": live["title"] or f["name"], "thumb": live["thumb"]}])
                    if vods is not None:
                        self._auto_download(f, vods)
                now &= {f["slug"] for f in favs}
                if now != self._live_favs:
                    self._live_favs = now
                    self._push(force=True)
                first = False
            # olaydan hemen sonra API yayini birkac saniye gec gosterebilir: o arada kisa aralikla bakilir
            self._live_wake.wait(LIVE_FAST if time.time() < self._live_fast_until else LIVE_POLL)
            self._live_wake.clear()

    def _live_events(self):
        """Favori kanallarin Kick anlik olaylarini dinler (Pusher, channel.<kanal no>): yayin basladi / bitti
        olayi gelince canli kontrolu beklemeden yapilir. Bildirim, kayit vb. yine _watch_live'dadir; bu yalnizca
        onu erken uyandirir. Baglanti yoksa _watch_live LIVE_POLL araligiyla calismaya devam eder.
        Favori listesi degisirse abonelik bir sonraki mesajda (en gec Pusher'in 120 sn'lik ping'inde) yenilenir."""
        from curl_cffi import requests as cffi_requests
        fails = 0
        while not self._closing:
            slugs = {f["slug"] for f in self.favorites()}
            ids = {i for s, i in list(self._fav_ids.items()) if i and s in slugs}
            if not ids:
                time.sleep(5)
                continue
            ws = None
            try:
                ws = cffi_requests.Session(impersonate="chrome").ws_connect(pusher_url())
                for i in ids:
                    ws.send(json.dumps({"event": "pusher:subscribe", "data": {"auth": "", "channel": f"channel.{i}"}}).encode())
                while not self._closing:
                    msg = json.loads(ws.recv()[0])
                    ev = msg.get("event") or ""
                    if ev == "pusher:ping":
                        ws.send(b'{"event":"pusher:pong","data":{}}')
                    elif ev == "pusher:error":
                        pusher_forget()
                        raise ConnectionError(str(msg.get("data")))
                    elif ev.endswith(("StreamerIsLive", "StopStreamBroadcast")):
                        log.info("anlik olay: %s %s", ev.rsplit("\\", 1)[-1], msg.get("channel"))
                        self._live_fast_until = time.time() + LIVE_FAST_FOR
                        self._live_wake.set()
                    elif ev == "pusher_internal:subscription_succeeded":
                        fails = 0
                    slugs = {f["slug"] for f in self.favorites()}
                    if {i for s, i in list(self._fav_ids.items()) if i and s in slugs} != ids:
                        break       # favoriler degisti: yeniden abone ol
            except Exception as e:  # noqa: BLE001 - baglanti koptu: artan bekleme ile yeniden
                if not self._closing:
                    fails += 1
                    log.info("anlik olay baglantisi koptu: %s", e)
                    time.sleep(min(300, 5 * 2 ** min(fails, 6)))
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:  # noqa: BLE001
                        pass

    def _auto_download(self, f, vods):
        """autoDownload acik favorinin yeni VOD'larini kuyruga ekler ve autoSeen'i ilerletir."""
        seen = f.get("autoSeen") or ""
        new = [v for v in vods if v["start"] > seen]
        live_starts = [v["start"] for v in new if v["live"]]
        # suren yayindan once biten VOD'lar alinir; autoSeen suren yayini gecmesin ki bitince o da alinsin
        ready = [v for v in new if not v["live"] and (not live_starts or v["start"] < min(live_starts))]
        if not ready:
            return
        log.info("otomatik indirme: %s, %d VOD", f["slug"], len(ready))
        self.enqueue([{"url": v["url"], "title": v["title"], "thumb": v["thumb"]} for v in ready])
        with self._fav_lock:
            for fav in self._favorites:
                if fav["slug"] == f["slug"]:
                    fav["autoSeen"] = max(v["start"] for v in ready)
        self._save()
        toast(t("toast.autoDlTitle", name=f["name"]),
              ready[0]["title"] if len(ready) == 1 else t("toast.autoDlQueued", n=len(ready)))
