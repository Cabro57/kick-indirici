"""Indirme is parcaciklari: video, kesit, canli kayit, sohbet."""

import copy
import json
import glob
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import yt_dlp
from yt_dlp.utils import DownloadCancelled

from kickindir.services.chat import chat_entry, fetch_range, write_chat
from kickindir.services.chat_video import render_video
from kickindir.config import LIVE_CHAT_LAG, LIVE_RETRY_FOR, LIVE_RETRY_QUICK, log
from kickindir.core.engine import out_template
from kickindir.core.i18n import t
from kickindir.services.kick import (current_url, kick_get, kick_time, live_info, live_variant, parse_link, playlist_duration,
                                     video_info, vod_thumb)
from kickindir.core.util import UserError, fill_name, fmt_hms, trim_playlist


class WorkerMixin:
    """Indirme is parcaciklari: video, kesit, canli kayit, sohbet."""

    def _download(self, d):
        os.makedirs(self._folder, exist_ok=True)
        if d.sections:
            self._download_merged(d)
            return
        q = self._quality
        anchor = None
        cut = None   # kesitte: (ilk parcadan kesit basina saniye, kesit uzunlugu)

        def hook(info):
            if d.cancel:
                raise DownloadCancelled()
            if info["status"] == "downloading":
                d.status = "downloading"
                d.speed = info.get("speed") or 0.0
                if info.get("fragment_count"):
                    d.pct = 100 * (info.get("fragment_index") or 0) / info["fragment_count"]
                # yt-dlp'nin tahmini ilk parcalarda cok sapar (3 GB'lik video 40 GB gorunur);
                # parcalarin %3'u inene kadar bit hizi x sureden hesaplanan boyutu goster
                est = info.get("total_bytes") or info.get("total_bytes_estimate")
                if est and (info.get("total_bytes") or d.pct >= 3 or not anchor):
                    d.size = est
                elif anchor:
                    d.size = anchor
                if not info.get("fragment_count") and d.size:
                    d.pct = 100 * (info.get("downloaded_bytes") or 0) / d.size
                # kalan sureyi de ayni boyuttan hesapla, yoksa ETA da ilk saniyelerde sacmalar
                d.eta = d.size * (1 - d.pct / 100) / d.speed if d.size and d.speed else info.get("eta")
            elif info["status"] == "finished":
                d.speed = 0.0
                d.pct = 100.0
                d.status = "merging"

        opts = {
            "format": "best" if q == "best" else f"{q}/best",
            "outtmpl": os.path.join(self._folder, out_template(self._prefs["nameTemplate"], d.section)),
            "concurrent_fragment_downloads": self._frag_threads(),
            "retries": 10,
            "fragment_retries": 20,
            "skip_unavailable_fragments": False,   # alinamayan parca atlanmasin: eksik video "bitti" gorunmesin
            "windowsfilenames": True,
            "progress_hooks": [hook],
            "quiet": True,
            "noprogress": True,
            "no_warnings": True,
        }
        if self._ffmpeg:
            opts["ffmpeg_location"] = self._ffmpeg
        if d.section and self._ffmpeg:
            opts["fixup"] = "never"     # TS -> MP4 duzeltmesini _cut ayni gecisde yapar (bir tam yazma eksik)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(current_url(d.url), download=False)
                if d.title == d.url:
                    d.title = info.get("title") or d.url
                if not d.thumb:
                    d.thumb = vod_thumb(info.get("thumbnail"))
                d.filename = ydl.prepare_filename(info)
                duration = info.get("duration")
                if d.section:
                    if os.path.exists(d.filename):     # onceden inip kesilmis; tekrar kesme
                        d.size = os.path.getsize(d.filename)
                        d.status, d.pct, d.eta = "done", 100.0, 0
                        return
                    cut = self._prepare_section(ydl, info, d.section)
                    duration = cut[1]
                if info.get("tbr") and duration:
                    anchor = int(info["tbr"] * 125 * duration)   # kbit/s -> bayt
                d.exact = bool(info.get("filesize"))
                part = d.filename + ".part"
                # son adimda (yt-dlp duzeltmesi ya da kesme) dosya gecici bir kopyaya yazilir: iki kat yer
                self._check_space(d, 2 * (info.get("filesize") or anchor or 0)
                                  - (os.path.getsize(part) if os.path.exists(part) else 0))
                if d.cancel:
                    raise DownloadCancelled()
                ydl.process_info(info)
            if cut and self._ffmpeg:
                d.status = "merging"
                self._push(force=True)
                self._cut(d.filename, *cut)
                d.size = os.path.getsize(d.filename)
            d.status, d.pct, d.eta = "done", 100.0, 0
        except Exception as e:  # noqa: BLE001 - hatayi kullaniciya goster
            if d.cancel or isinstance(e, DownloadCancelled):
                d.status = "stopped"
            else:
                d.status = "error"
                d.error = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?", "", str(e))[:200]
                d.friendly = isinstance(e, UserError)
        finally:
            d.speed = 0.0
            if d.status == "done":
                self._remember(d)
            elif d.status == "stopped" and d.discard:
                self._discard_partial(d)
                self._downloads.pop(d.id, None)
            self._push(force=True)

    def _download_merged(self, d):
        """Birden fazla kesit tek videoda: her kesitin parcalari ayni cok thread'li motorla
        gecici bir klasore iner ve kirpilir, sonra ffmpeg concat ile yeniden kodlamadan
        arka arkaya eklenir. Bitmis kesitler isaretlenir; durdurup devam edince bastan inmez."""
        q = self._quality
        total = sum(b - a for a, b in d.sections) or 1
        prog = {"base": 0.0, "share": 0.0}   # bitmis kesitlerin suresi, sureninki
        anchor = None
        work = self._work_dir(d)

        def hook(info):
            if d.cancel:
                raise DownloadCancelled()
            if info["status"] == "downloading":
                d.status = "downloading"
                d.speed = info.get("speed") or 0.0
                frac = 0.0
                if info.get("fragment_count"):
                    frac = (info.get("fragment_index") or 0) / info["fragment_count"]
                elif info.get("total_bytes"):
                    frac = (info.get("downloaded_bytes") or 0) / info["total_bytes"]
                d.pct = min(99.0, 100 * (prog["base"] + frac * prog["share"]) / total)
                if anchor:
                    d.size = anchor
                d.eta = d.size * (1 - d.pct / 100) / d.speed if d.size and d.speed else None

        opts = {
            "format": "best" if q == "best" else f"{q}/best",
            "concurrent_fragment_downloads": self._frag_threads(),
            "retries": 10,
            "fragment_retries": 20,
            "skip_unavailable_fragments": False,   # alinamayan parca atlanmasin: eksik video "bitti" gorunmesin
            "windowsfilenames": True,
            "progress_hooks": [hook],
            "quiet": True,
            "noprogress": True,
            "no_warnings": True,
        }
        if self._ffmpeg:
            opts["ffmpeg_location"] = self._ffmpeg
            opts["fixup"] = "never"     # her parca _cut'ta MP4'e duzeltilir
        try:
            if not self._ffmpeg:
                raise UserError(t("err.mergeNeedsFfmpeg"))
            name = out_template(self._prefs["nameTemplate"], d.section, len(d.sections))
            with yt_dlp.YoutubeDL({**opts, "outtmpl": os.path.join(self._folder, name)}) as ydl:
                info = ydl.extract_info(current_url(d.url), download=False)
                if d.title == d.url:
                    d.title = info.get("title") or d.url
                if not d.thumb:
                    d.thumb = vod_thumb(info.get("thumbnail"))
                d.filename = ydl.prepare_filename(info)
            if os.path.exists(d.filename):          # onceden birlestirilmis
                d.size = os.path.getsize(d.filename)
                d.status, d.pct, d.eta = "done", 100.0, 0
                return
            if info.get("tbr"):
                anchor = int(info["tbr"] * 125 * total)   # kbit/s -> bayt
                d.size = anchor
                # parcalar + birlestirilmis kopya ayni anda diskte durur: iki kat yer
                have = sum(e.stat().st_size for e in os.scandir(work) if e.is_file()) if os.path.isdir(work) else 0
                self._check_space(d, 2 * anchor - have)
            os.makedirs(work, exist_ok=True)
            parts = []
            for i, sec in enumerate(d.sections):
                prog["share"] = sec[1] - sec[0]
                ext = os.path.splitext(d.filename)[1]
                ready = os.path.join(work, f"{i:03d}.hazir{ext}")
                if not os.path.exists(ready):
                    if d.cancel:
                        raise DownloadCancelled()
                    with yt_dlp.YoutubeDL({**opts, "outtmpl": os.path.join(work, f"{i:03d}.%(ext)s")}) as ydl:
                        part_info = copy.deepcopy(info)
                        part = ydl.prepare_filename(part_info)
                        cut = self._prepare_section(ydl, part_info, sec)
                        d.status = "downloading"
                        ydl.process_info(part_info)
                    d.status = "merging"
                    self._push(force=True)
                    self._cut(part, *cut)
                    os.replace(part, ready)
                parts.append(ready)
                prog["base"] += prog["share"]
            d.status, d.speed, d.eta = "merging", 0.0, None
            d.pct = 100.0
            self._push(force=True)
            listing = os.path.join(work, "liste.txt")
            with open(listing, "w", encoding="utf-8") as f:
                for part in parts:
                    f.write("file '" + part.replace("\\", "/").replace("'", "'\\''") + "'\n")
            tmp = d.filename + ".birlesik" + os.path.splitext(d.filename)[1]
            cmd = [self._ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing,
                   "-map", "0", "-c", "copy", "-movflags", "+faststart", tmp]
            r = subprocess.run(cmd, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
            if r.returncode != 0 or not os.path.exists(tmp):
                raise UserError(t("err.mergeFailed", e=(r.stderr or "").strip()[-160:]))
            os.replace(tmp, d.filename)
            shutil.rmtree(work, ignore_errors=True)
            d.size = os.path.getsize(d.filename)
            d.status, d.pct, d.eta = "done", 100.0, 0
        except Exception as e:  # noqa: BLE001 - hatayi kullaniciya goster
            if d.cancel or isinstance(e, DownloadCancelled):
                d.status = "stopped"
            else:
                d.status = "error"
                d.error = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?", "", str(e))[:200]
                d.friendly = isinstance(e, UserError)
        finally:
            d.speed = 0.0
            if d.status == "done":
                self._remember(d)
            elif d.status == "stopped" and d.discard:
                self._discard_partial(d, work)
                self._downloads.pop(d.id, None)
            self._push(force=True)

    def _work_dir(self, d):
        return os.path.join(self._folder, ".kesitler-" + hashlib.md5(d.key.encode()).hexdigest()[:10])

    @staticmethod
    def _discard_partial(d, work=None):
        """Iptal edilen indirmenin diskte biraktigi yarim dosyalari siler (.part, parca dosyalari,
        .ytdl, kesit/birlestirme gecicileri, kesit klasoru). Bitmis dosyaya dokunmaz."""
        if work:
            shutil.rmtree(work, ignore_errors=True)
        if not d.filename:
            return
        base = glob.escape(d.filename)
        for pat in (base + ".part*", base + ".ytdl", base + ".kesit*", base + ".birlesik*"):
            for f in glob.glob(pat):
                try:
                    os.remove(f)
                except OSError:
                    pass

    @staticmethod
    def _prepare_section(ydl, info, section):
        """Secilen formatin parca listesini kesite gore daraltir; yt-dlp yalnizca o parcalari
        her zamanki gibi cok thread'le indirir. Parca sinirlarindan tasan kisim sonra kesilir."""
        if not str(info.get("protocol", "")).startswith("m3u8"):
            raise UserError(t("err.noCutSupport"))
        start, end = section
        playlist = ydl.urlopen(info["url"]).read().decode("utf-8", "ignore")
        info["hls_media_playlist_data"], offset = trim_playlist(playlist, start, end)
        info.pop("filesize", None)
        info.pop("filesize_approx", None)
        # yayin hala suruyorsa yt-dlp ffmpeg'le canli kayda gecer; daraltilmis liste ise bitmis bir liste
        info["is_live"], info["live_status"] = False, "was_live"
        return offset, end - start

    def _cut(self, path, offset, length):
        tmp = path + ".kesit" + os.path.splitext(path)[1]
        cmd = [self._ffmpeg, "-y", "-v", "error", "-ss", f"{offset:.3f}", "-i", path, "-t", f"{length:.3f}",
               "-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0 or not os.path.exists(tmp):
            raise UserError(t("err.trimFailed", e=(r.stderr or "").strip()[-160:]))
        os.replace(tmp, path)

    def _record_live(self, d):
        """Beta: canli yayini su andan itibaren .ts olarak kaydeder (cokme/kapanmada bile okunur).
        Durdurulunca ya da yayin bitince mp4'e cevrilir. Durdurmak hata degil: kayit 'done' olur."""
        errlog = tempfile.TemporaryFile()
        try:
            if not self._ffmpeg:
                raise UserError(t("err.liveNeedsFfmpeg"))
            slug = parse_link(d.url)[0]
            ch = kick_get(f"https://kick.com/api/v2/channels/{slug}")
            live = live_info(ch)
            if not live:
                raise UserError(t("herr.notLive"))
            src = live_variant(ch["playback_url"], self._quality)
            if d.title == d.url:
                d.title = live["title"] or slug
            d.thumb = d.thumb or live["thumb"]
            os.makedirs(self._folder, exist_ok=True)
            name = fill_name(self._prefs["nameTemplate"], slug, d.title, time.strftime("%Y-%m-%d"),
                             t("file.live", when=time.strftime("%Y-%m-%d %H.%M")))
            base = os.path.join(self._folder, name)
            ts, d.filename = base + ".ts", base + ".mp4"
            d.status, d.started = "recording", time.time()
            self._push(force=True)
            # ffmpeg kendiliginden cikarsa (yayin bitti ya da baglanti / liste koptu) kanal hala canliysa
            # yeni parcayla surer; sonda parcalar tek dosyada birlesir
            parts, done_bytes, quick = [], 0, 0
            while True:
                part = ts if not parts else f"{base}.{len(parts) + 1}.ts"
                began = time.monotonic()
                d.proc = subprocess.Popen(
                    [self._ffmpeg, "-v", "error", "-y", "-i", src, "-map", "0", "-c", "copy", "-f", "mpegts", part],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errlog,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                last, tick = 0, time.monotonic()
                while d.proc.poll() is None:
                    if d.cancel:
                        self._stop_proc(d.proc)
                        break
                    time.sleep(1)
                    size = os.path.getsize(part) if os.path.exists(part) else 0
                    now = time.monotonic()
                    d.speed, d.size, last, tick = (size - last) / (now - tick), done_bytes + size, size, now
                size = os.path.getsize(part) if os.path.exists(part) else 0
                if size:
                    parts.append(part)
                    done_bytes += size
                elif os.path.exists(part):
                    os.remove(part)
                if d.cancel:
                    break
                # hic veri yazmadan hemen cikti: liste bitmis ya da bozuk; ust uste olursa birak
                quick = quick + 1 if not size and time.monotonic() - began < LIVE_RETRY_QUICK else 0
                if quick >= 3:
                    break
                d.speed = 0.0
                src = self._live_back(slug, d)
                if not src:
                    break
                log.info("canli kayit koptu, surduruluyor: %s (parca %d)", slug, len(parts) + 1)
            d.ended = time.time()
            if not parts:
                if d.cancel:
                    raise DownloadCancelled()
                errlog.seek(0)
                raise UserError(t("err.recFailed", e=errlog.read().decode("utf-8", "ignore").strip()[-160:]))
            remux = self._prefs["liveRemux"]
            if len(parts) == 1 and not remux:      # .ts olarak kalsin
                d.filename = ts
                d.size = os.path.getsize(ts)
                d.status, d.pct, d.eta = "done", 100.0, 0
                return
            d.status, d.speed = "merging", 0.0
            self._push(force=True)
            d.filename = self._join_live(parts, d.filename if remux else ts, remux)
            d.size = os.path.getsize(d.filename)
            d.status, d.pct, d.eta = "done", 100.0, 0
        except Exception as e:  # noqa: BLE001 - hatayi kullaniciya goster
            if d.cancel or isinstance(e, DownloadCancelled):
                d.status = "stopped"
            else:
                d.status = "error"
                d.error = str(e)[:200]
                d.friendly = isinstance(e, UserError)
        finally:
            if d.proc and d.proc.poll() is None:
                d.proc.kill()
            d.proc = None
            d.speed = 0.0
            errlog.close()
            if d.status == "done":
                self._remember(d)
            self._push(force=True)

    def _live_back(self, slug, d):
        """Kayit kesildi: kanal LIVE_RETRY_FOR sn icinde (yeniden) canliysa secili kalitenin listesi, degilse None.
        Kullanici durdurursa hemen None."""
        end, wait = time.monotonic() + LIVE_RETRY_FOR, 5        # ilk bakis 5 sn sonra, sonra 10 sn'de bir
        while time.monotonic() < end:
            for _ in range(wait):
                if d.cancel:
                    return None
                time.sleep(1)
            wait = 10
            try:
                ch = kick_get(f"https://kick.com/api/v2/channels/{slug}")
                if live_info(ch):
                    return live_variant(ch["playback_url"], self._quality)
            except Exception as e:  # noqa: BLE001 - ag: bir sonraki bakista tekrar
                log.info("canli kayit, kanal kontrolu: %s", e)
        return None

    def _join_live(self, parts, out, remux):
        """Kaydin parcalari tek dosyada (yeniden kodlamadan). remux: .mp4, degilse .ts. Basarida parcalar silinir
        ve cikti doner; olmazsa parcalar kalir ve ilki doner (hepsi ayri ayri oynar)."""
        listing = out + ".liste.txt"
        with open(listing, "w", encoding="utf-8") as f:
            for p in parts:
                f.write("file '" + p.replace("\\", "/").replace("'", "'\\''") + "'\n")
        fmt = ["-movflags", "+faststart"] if remux else ["-f", "mpegts"]
        tmp = out + ".birlesik" + os.path.splitext(out)[1]      # cikti ilk parcayla ayni ad olabilir (.ts)
        r = subprocess.run([self._ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing,
                            "-map", "0", "-c", "copy", *fmt, tmp],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        os.remove(listing)
        if r.returncode != 0 or not os.path.exists(tmp):
            log.info("canli kayit birlestirilemedi: %s", r.stderr.decode("utf-8", "ignore")[-300:])
            if os.path.exists(tmp):
                os.remove(tmp)
            return parts[0]
        for p in parts:
            os.remove(p)
        os.replace(tmp, out)
        return out

    def _download_chat(self, d):
        """Sohbeti indirir: tam VOD, kesit(ler), klip ya da biten canli kayit. Kick'in sohbet gecmisi API'si
        araligi parca parca paralel verir (services.chat.fetch_range). Dosyalar videoyla ayni adla, ayarlardaki
        bicimlerde yazilir; zamanlar videonun basina gore (birlesik kesitte her parca kendi yerinde)."""
        try:
            d.status = "preparing"
            self._push(force=True)
            formats = d.formats or self._prefs["chatFormats"]
            if "video" in formats and not self._ffmpeg:
                raise UserError(t("err.chatVideoNoFfmpeg"))
            if d.video_msgs is not None or d.video_src:         # yalnizca sohbet videosu: mesajlar hazir
                self._render_chat_only(d)
                return
            vid = ""
            if d.chat_range:                                    # biten canli kayit
                slug = parse_link(d.url)[0] or "kick"
                channel_id = kick_get(f"https://kick.com/api/v2/channels/{slug}")["id"]
                a, b = d.chat_range
                while time.time() < b + LIVE_CHAT_LAG:          # API canliyi geriden verir: son mesajlar gelsin
                    if d.cancel:
                        raise DownloadCancelled()
                    time.sleep(1)
                ranges, when = [(a, b, 0.0)], a
            elif "/clips/" in d.url or "clip=" in d.url:      # klip: yayindaki ani klip bilgisinde
                m = re.search(r"(clip_[A-Za-z0-9]+)", d.url)
                if not m:
                    raise UserError(t("err.chatClipNoTime"))
                c = kick_get(f"https://kick.com/api/v2/clips/{m.group(1)}").get("clip") or {}
                try:
                    a = kick_time(c.get("started_at"))
                except ValueError:
                    a = 0
                if a < 946684800 or not c.get("channel_id"):  # bazi kliplerde bos (0001-01-01)
                    raise UserError(t("err.chatClipNoTime"))
                channel_id, vid = c["channel_id"], m.group(1)[5:17]
                slug = (c.get("channel") or {}).get("slug") or parse_link(d.url)[0] or "kick"
                if d.title == d.url:
                    d.title = c.get("title") or vid
                ranges, when = [(a, a + (c.get("duration") or 60), 0.0)], a
            else:                                               # VOD: tamami ya da kesit(ler)
                m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", d.url)
                if not m:
                    raise UserError(t("err.chatVodOnly"))
                v = video_info(m.group(1), parse_link(d.url)[0])
                ls = v.get("livestream") or {}
                channel_id, vid = ls["channel_id"], m.group(1)[:12]
                slug = (ls.get("channel") or {}).get("slug") or parse_link(d.url)[0] or "kick"
                if d.title == d.url:
                    d.title = ls.get("session_title") or m.group(1)
                when = kick_time(ls.get("start_time") or ls.get("created_at"))
                if ls.get("is_live"):                           # suren yayin: sohbeti API'nin verdigi yere kadar
                    duration = max(0, time.time() - when - LIVE_CHAT_LAG)
                else:
                    duration = d.duration or round((ls.get("duration") or 0) / 1000) or playlist_duration(v["source"])
                spans = d.sections or ([d.section] if d.section else [(0, duration)])
                ranges, off = [], 0.0
                for sa, sb in spans:
                    ranges.append((when + sa, when + min(sb, duration or sb), off))
                    off += sb - sa
            base = d.chat_base or self._chat_base(d, slug, when, vid)
            d.filename = base + ".ass"
            d.status = "downloading"
            self._push(force=True)
            messages, t0 = [], time.monotonic()
            for i, (a, b, off) in enumerate(ranges):
                def progress(done, total, i=i):
                    frac = (i + done / total) / len(ranges)
                    d.pct = 100 * frac
                    d.eta = (time.monotonic() - t0) / frac * (1 - frac) if frac else None
                for msg in fetch_range(channel_id, a, b, cancelled=lambda: d.cancel, progress=progress):
                    try:
                        e = chat_entry(msg, a)
                    except ValueError:
                        continue
                    e["t"] = round(e["t"] + off, 1)
                    messages.append(e)
            d.status = "merging"
            self._push(force=True)
            os.makedirs(os.path.dirname(base) or ".", exist_ok=True)
            files = write_chat(base, messages, {"url": d.url, "channel": slug, "title": d.title,
                                                "ranges": [[a, b] for a, b, _ in ranges]}, formats)
            if "video" in formats:
                files.append(self._render_chat(d, base, messages, sum(b - a for a, b, _ in ranges)))
            d.filename = files[0]
            d.size = sum(os.path.getsize(f) for f in files)
            d.status, d.pct, d.eta = "done", 100.0, 0
            log.info("sohbet indi: %s, %d mesaj, %s", d.url, len(messages), ", ".join(os.path.basename(f) for f in files))
        except Exception as e:  # noqa: BLE001 - hatayi kullaniciya goster
            if d.cancel or isinstance(e, (DownloadCancelled, InterruptedError)):
                d.status = "stopped"
            else:
                d.status = "error"
                d.error = str(e)[:200]
                d.friendly = isinstance(e, UserError)
        finally:
            d.speed, d.rendering = 0.0, False
            if d.status == "done":
                self._remember(d)
                video = os.path.splitext(d.filename)[0].removesuffix(".chat") + ".chat" + self._video_ext()
                if video != d.filename and os.path.isfile(video) and "video" in (d.formats or self._prefs["chatFormats"]):
                    self._remember(d, video)                    # sohbet videosu Indirilenler'de ayrica oynatilir
            self._push(force=True)

    def _video_ext(self):
        return ".webm" if self._prefs["chatVideo"]["bg"] == "transparent" else ".mp4"

    def _render_chat(self, d, base, messages, duration):
        """Sohbet videosunu base + .chat.mp4 / .chat.webm olarak yazar; ilerleme d.pct'de."""
        d.status, d.rendering, d.pct, d.eta = "merging", True, 0.0, None
        self._push(force=True)
        out = base + ".chat" + self._video_ext()
        t0 = time.monotonic()

        def progress(frac):
            d.pct = 100 * frac
            d.eta = (time.monotonic() - t0) / frac * (1 - frac) if frac > 0.02 else None

        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        try:
            render_video(messages, duration, {**self._prefs["chatVideo"], "clock": d.video_clock}, out, self._ffmpeg,
                         progress, cancelled=lambda: d.cancel)
        except BaseException:
            if os.path.isfile(out):
                os.remove(out)                                  # yarim video kalmasin
            raise
        log.info("sohbet videosu: %s, %d mesaj, %.0f sn", os.path.basename(out), len(messages), time.monotonic() - t0)
        return out

    def _render_chat_only(self, d):
        """Hazir mesajlardan (paneldeki secim ya da .chat.json) yalnizca sohbet videosu."""
        if d.video_msgs is not None:
            messages, duration = d.video_msgs, d.video_len
        else:
            with open(d.video_src, encoding="utf-8") as fh:
                data = json.load(fh)
            messages = sorted((m for m in data.get("messages") or [] if isinstance(m, dict) and "t" in m), key=lambda m: m["t"])
            duration = sum(b - a for a, b in data.get("ranges") or []) or (messages[-1]["t"] + 5 if messages else 0)
        if not messages:
            raise UserError(t("err.chatVideoEmpty"))
        base = d.chat_base
        d.filename = self._render_chat(d, base, messages, duration)
        d.size = os.path.getsize(d.filename)
        d.status, d.pct, d.eta = "done", 100.0, 0

    def _chat_base(self, d, slug, when, vid):
        """Sohbet dosyalarinin yolu (uzantisiz): ayni video / kesit daha once indiyse onun adi,
        yoksa dosya adi sablonundan (kesitte sona saat araligi)."""
        span = [list(x) for x in d.sections] if d.sections else None
        one = list(d.section) if d.section and not d.sections else None
        with self._lock:
            video = next((e["file"] for e in reversed(self._history)
                          if e.get("url") == d.url and not e.get("chat") and e.get("sections") == span
                          and e.get("section") == one and os.path.isfile(e["file"])), None)
        if video:
            return os.path.splitext(video)[0]
        name = fill_name(self._prefs["nameTemplate"], slug, d.title, time.strftime("%Y-%m-%d", time.gmtime(when)), vid)
        if d.section:
            count = len(d.sections) if d.sections else 1
            name += (" " + t("file.cuts", n=count) if count > 1 else "") + f" {fmt_hms(d.section[0])}-{fmt_hms(d.section[1])}"
        return os.path.join(self._folder, name)

    @staticmethod
    def _stop_proc(proc):
        """ffmpeg'e 'q' yollar: dosyayi duzgun kapatip cikar. 10 sn'de cikmazsa oldurulur."""
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
            proc.wait(10)
        except Exception:  # noqa: BLE001
            proc.kill()
