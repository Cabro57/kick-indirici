"""Surum icin manifest.json uretir; uygulama-ici guncelleyici bunu okur (bkz. src/kickindir/services/updater.py).

    python tools/make_manifest.py --version 1.0.1 --base-url https://github.com/.../releases/download/v1.0.1 \
        --installer KickIndirici-Setup-1.0.1.exe --out dist/manifest.json \
        KickIndirici.exe=dist/KickIndirici.exe ffmpeg.exe=dist/ffmpeg.exe LICENSE-ffmpeg.txt=installer/LICENSE-ffmpeg.txt

Her dosya "uygulamadaki-yol=diskteki-kaynak" olarak verilir; release'e uygulamadaki adin son parcasiyla yuklenir.
Yeni bir dosya eklemek ya da birini kaldirmak icin yalnizca bu komut satiri degisir (--remove eski.dll).

--notice release/notice.json: zorunlu guncelleme. {"min_version": "1.3.3", "reason": {"en": "...", "tr": "..."}}
min_version'dan eski surumler guncellemeyi zorunlu olarak gosterir (nedeniyle). Dosya depoda kaldikca sonraki
surumlerin manifestine de girer; boylece birkac surum atlayan kullanici da uyarilir.
"""

import argparse
import hashlib
import json
import os
import posixpath


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--base-url", required=True, help="release dosyalarinin indirildigi adres")
    ap.add_argument("--installer", help="dosya guncellemesi yapilamazsa calisacak kurucunun release'teki adi")
    ap.add_argument("--remove", action="append", default=[], help="artik kullanilmayan dosya (uygulamadaki yol)")
    ap.add_argument("--notice", help="zorunlu guncelleme bildirimi (json); yoksa atlanir")
    ap.add_argument("--out", required=True)
    ap.add_argument("files", nargs="+", help="uygulamadaki-yol=diskteki-kaynak")
    a = ap.parse_args()
    base = a.base_url.rstrip("/")
    files = []
    for spec in a.files:
        rel, src = spec.split("=", 1)
        files.append({"path": rel, "size": os.path.getsize(src), "sha256": sha256(src),
                      "urls": [f"{base}/{posixpath.basename(rel)}"]})
    manifest = {"schema": 1, "version": a.version, "files": files, "remove": a.remove}
    if a.installer:
        manifest["installer"] = f"{base}/{a.installer}"
    if a.notice and os.path.isfile(a.notice):
        with open(a.notice, encoding="utf-8") as f:
            notice = json.load(f)
        if not notice.get("min_version") or not isinstance(notice.get("reason"), dict) or not notice["reason"].get("en"):
            raise SystemExit("notice: min_version ve reason.en gerekli")
        manifest["required"] = {"min": notice["min_version"], "reason": notice["reason"]}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(json.dumps(manifest, indent=2))     # konsol (CI: cp1252) Turkce yazamaz; dosya UTF-8


if __name__ == "__main__":
    main()
