"""Sabitler, dosya yollari ve uygulama klasorleri."""

import logging
import os
import shutil
import sys


VERSION = "1.3.3"


POSTHOG_HOST = "https://eu.i.posthog.com"     # anonim kullanim verisi (izinle): PostHog AB
POSTHOG_KEY = "phc_mkJ4ar97cCMK3qbYDR6J6bJ3zmsnEqQRT3FqfS5WwjJR"   # proje anahtari: yalnizca olay gonderir, gizli degil
UPDATE_REPO = "Cabro57/kick-indirici"         # surumler bu GitHub deposunun release'lerinden okunur


QUALITIES = ["best", "1080p60", "720p60", "480p", "360p", "160p"]   # "best" arayuzde cevrilir


# Dosya adi sablonu: kullanici {channel} {title} {date} {id} yazar, yt-dlp sablonuna cevrilir.
# Eski Turkce adlar ({kanal} {baslik} {tarih}) kayitli sablonlarda kalir ve ayni isi gorur.
NAME_DEFAULT = "{channel} - {title} [{id}]"


NAME_TOKENS = {"channel": "%(channel,uploader|kick)s", "title": "%(title).90B",
               "date": "%(upload_date>%Y-%m-%d|)s", "id": "%(id).12s"}


NAME_ALIASES = {"kanal": "channel", "baslik": "title", "tarih": "date"}


def norm_name(template):
    """Sablondaki eski Turkce adlari Ingilizce karsiliklarina cevirir."""
    for old, new in NAME_ALIASES.items():
        template = template.replace("{" + old + "}", "{" + new + "}")
    return template


CPU = os.cpu_count() or 4


FRAG_THREADS = 8                             # her video icin parca thread sayisi; olcum: hat 4 baglantida doluyor (PERF.md)


MAX_PARALLEL = max(2, min(6, CPU // 2))      # otomatik ayarin cikabilecegi ust sinir


ACTIVE_NET = ("preparing", "downloading")


ACTIVE_ALL = ACTIVE_NET + ("merging", "recording")


FRAG_THREADS_MAX = 64


DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "KickIndirici")


SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")


LOG_PATH = os.path.join(DATA_DIR, "log.txt")


HISTORY_PATH = os.path.join(DATA_DIR, "history.json")


HISTORY_MAX = 1000


QUEUE_PATH = os.path.join(DATA_DIR, "queue.json")   # bitmemis indirmeler: sonraki acilista geri gelir


DISK_RESERVE = 512 * 1024 * 1024             # indirme sonrasi diskte kalmasi gereken en az bos alan


CHAT_FORMATS = ("ass", "txt", "json", "html", "video")   # sohbet dosya bicimleri; hangileri yazilacagi ayarlardan


LIVE_CHAT_LAG = 30                           # sohbet API'si canliyi bu kadar sn geriden verir
LIVE_RETRY_FOR = 180                         # canli kayit koparsa kanal bu kadar sn icinde geri gelirse kayit surer
LIVE_RETRY_QUICK = 20                        # ffmpeg veri yazmadan bu kadar sn icinde cikarsa 'hemen cikti' sayilir


WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"


# bozuk kurulumda bootstrapper "zaten kurulu" sanabiliyor; bagimsiz kurucunun oldugu sayfa
WEBVIEW2_PAGE = "https://developer.microsoft.com/microsoft-edge/webview2/#download"


log = logging.getLogger("kick")

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # kaynaktan calisirken web/ ve assets/ burada


def app_dir():
    return os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else PROJECT_DIR


def resource_dir():
    return getattr(sys, "_MEIPASS", PROJECT_DIR)


def find_ffmpeg():
    local = os.path.join(app_dir(), "ffmpeg.exe")
    if os.path.exists(local):
        return local
    return shutil.which("ffmpeg")


AFTER_DONE = ("none", "sleep", "shutdown")   # kuyruk bitince: hicbir sey / uyku / bilgisayari kapat


LIVE_POLL = 60                               # favorilerin canli durumunu kontrol araligi (sn); anlik olaylar gelmezse yedek
LIVE_FAST = 8                                # yayin basladi olayindan sonra API yayini gosterene dek kontrol araligi (sn)
LIVE_FAST_FOR = 90                           # bu kisa aralik olaydan sonra bu kadar surer (sn)


TOAST_APP_ID = "Cabro57.KickIndirici"


INSTANCE_PID = os.path.join(DATA_DIR, "instance.pid")
