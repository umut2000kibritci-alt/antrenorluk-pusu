# -*- coding: utf-8 -*-
"""
PUSU SİSTEMİ v4 — TVGFBF duyuru takip botu

Duyuruları dakikada bir okur, yeni çıkanı hemen bildirir. Bir çalışma ~5 saat nöbet tutar;
cron-job.org'un 30 dk'da bir başlattığı sıradaki çalışma kuyrukta bekler ve nöbeti devralır.

Kaynak: sitenin herkese açık JSON API'si (robots.txt izin veriyor).
Site isteği reddederse (bot koruması) kimlik gizlenmez, koruma aşılmaya çalışılmaz: 10 dk ara
verilir, üst üste 3 deneme başarısızsa çalışma biter ve sıra olağan bir sonrakine geçer.

Kullanım:
  python pusu.py              → nöbet tut (bildirim gönderir, durum.json'u günceller)
  python pusu.py --tek-tur    → bir kez kontrol et ve çık
  python pusu.py --listele    → sadece oku ve listele (kayıt/bildirim yok)
Ortam değişkenleri: NTFY_KANAL (zorunlu, GitHub Secret), BILDIRIM_ONEKI (test için, ör. "TEST")
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# ══════════════════════════════ AYARLAR ══════════════════════════════
NTFY_KANAL = (os.environ.get("NTFY_KANAL") or "").replace("\ufeff", "").strip()
BILDIRIM_ONEKI = (os.environ.get("BILDIRIM_ONEKI") or "").strip()
SITE = "https://tvgfbf.gov.tr"
SAYFA = f"{SITE}/duyurular"
KIMLIK = "PusuDuyuruTakip/4.1 (kisisel duyuru takibi)"

# ad: (API yolu, sitedeki detay sayfası kökü, hafızadaki kimlik öneki)
KAYNAKLAR = {
    "duyurular": ("/api/duyurular?page=1&per_page=30", "/duyurular/", "duyuru"),
    "etkinlikler": ("/api/etkinlikler?per_page=100", "/etkinlikler/", "etkinlik"),
    "seminerler": ("/api/seminerler?per_page=100", "/seminerler/", "seminer"),
}
ZORUNLU = "duyurular"
ONEMLI_KELIMELER = ["kurs", "kademe", "antrenor", "seminer", "vize", "on kayit"]

TUR_SN = 60                 # duyurular bu aralıkla okunur
YAN_KAYNAK_SN = 5 * 60      # etkinlikler ve seminerler
KISA_LISTE = 10             # nöbet sürerken sadece en yeni 10 duyuru istenir (siteye az yük)
ARA_SN = 10 * 60            # site reddederse / üst üste okunamazsa verilen ara
ARA_HAKKI = 3               # bu kadar ara sonunda hâlâ okunamıyorsa çalışma biter
NOBET_SN = 5 * 3600 + 20 * 60  # GitHub'ın 6 saat sınırının altında
KAYIT_SN = 3600             # yeni bir şey yoksa sayaçlar saatte bir repoya yazılır
ALARM_SAAT = 2              # bu kadar saat hiç okunamazsa "kör" alarmı (kısa retler bildirilmez)
HATIRLATMA_SAAT = 12        # kör kalmaya devam ederse hatırlatma aralığı
BAYAT_GUN = 30              # en yeni duyuru bundan eskiyse okuma başarılı sayılmaz
BAYAT_HATIRLATMA_SAAT = 72  # site gerçekten sessizse de her gün rahatsız etmesin
ESKI_GUN = 10               # bundan eski tarihli kayıt "yeni" sayılmaz (yeniden yayınlanan eski kayıt)
TOPLU_ESIK = 6              # aynı anda bundan fazla yeni kayıt = tek özet bildirim
GUNLUK_RAPOR_SAATI = 9
DURUM_SURUMU = 4

DURUM_DOSYASI = Path("durum.json")
DEBUG = Path("debug")
TR = ZoneInfo("Europe/Istanbul")
RET_IPUCLARI = ("access denied", "bot-protection", "one moment", "just a moment", "captcha",
                "checking your browser", "attention required", "security check")
AYLAR = ["", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
         "Eylül", "Ekim", "Kasım", "Aralık"]


# ══════════════════════════════ YARDIMCILAR ══════════════════════════════
def simdi():
    return datetime.now(TR)


def log(mesaj):
    print(f"[{simdi():%H:%M:%S}] {mesaj}", flush=True)


def ascii_katla(metin):
    metin = (metin or "").replace("İ", "i").replace("I", "ı").lower()
    return metin.translate(str.maketrans("ıöüşçğâîû", "iouscgaiu"))


def onemli_mi(metin):
    katli = ascii_katla(metin)
    return any(k in katli for k in ONEMLI_KELIMELER)


def tarih_coz(metin):
    """'2026-11-06 21:34:00' / '2026-11-06' / ISO → İstanbul saatli datetime, olmazsa None."""
    try:
        t = datetime.fromisoformat(str(metin))
    except ValueError:
        return None
    return t.astimezone(TR) if t.tzinfo else t.replace(tzinfo=TR)


def tarih_yazi(t, saat=False):
    """Sitedeki biçim: '6 Kasım 2026'."""
    if not t:
        return "tarih yok"
    return f"{t.day} {AYLAR[t.month]} {t.year}" + (f" {t:%H:%M}" if saat else "")


def sure_yazi(sure):
    dk = int(sure.total_seconds() // 60)
    if dk >= 1440:
        return f"{dk // 1440} gün {dk % 1440 // 60} sa"
    return f"{dk // 60} sa {dk % 60} dk" if dk >= 60 else f"{dk} dk"


def satir(v, uzunluk=110):
    return f"{tarih_yazi(tarih_coz(v.get('tarih')))} · {v['baslik'][:uzunluk]}"


def en_yeniler(kayitlar, n):
    return sorted(kayitlar, key=lambda v: v.get("tarih") or "", reverse=True)[:n]


# ══════════════════════════════ BİLDİRİM ══════════════════════════════
def bildirim(mesaj, baslik, oncelik=4, etiketler=("loudspeaker",), link=SAYFA):
    """ntfy'ye gönderir. Gittiyse True; gitmediyse False (çağıran 'gönderildi' saymaz)."""
    baslik = f"{BILDIRIM_ONEKI} {baslik}".strip()
    veri = {"topic": NTFY_KANAL, "title": baslik, "message": mesaj, "priority": oncelik,
            "tags": list(etiketler), "click": link,
            "actions": [{"action": "view", "label": "Aç", "url": link}]}
    for deneme in range(3):
        if deneme:
            time.sleep(5 * deneme)
        try:
            r = requests.post("https://ntfy.sh/", json=veri, timeout=20)
            if r.status_code < 300:
                log(f"Bildirim gitti: {baslik}")
                return True
            log(f"ntfy {r.status_code}: {r.text[:120]}")
        except requests.RequestException as e:
            log(f"ntfy hatası: {type(e).__name__}")
    log(f"BİLDİRİM GÖNDERİLEMEDİ: {baslik}")
    return False


# ══════════════════════════════ DURUM (hafıza) ══════════════════════════════
def durum_yukle():
    d = {"surum": DURUM_SURUMU, "gorulen": {}, "kaynaklar": {}, "son_okuma": None,
         "okumalar": {}, "alarm": None, "son_rapor": None}
    if not DURUM_DOSYASI.exists():
        return d
    # Bozuk dosyada bilerek hata verip dururuz: sessizce sıfırlamak yeni duyuruları yutardı.
    eski = json.loads(DURUM_DOSYASI.read_text(encoding="utf-8"))
    if eski.get("surum") == DURUM_SURUMU:
        d.update(eski)
        if not isinstance(d["okumalar"], dict):  # 4.0'da liste idi
            d["okumalar"] = {}
        return d
    if eski.get("surum") != 3:
        raise SystemExit(f"durum.json sürümü tanınmıyor: {eski.get('surum')}")
    d.update(gorulen=eski["gorulen"], son_okuma=eski.get("son_okuma"), son_rapor=eski.get("son_rapor"))
    for ad, k in eski.get("kaynaklar", {}).items():
        d["kaynaklar"][ad] = {"baz_alindi": bool(k.get("baz_alindi")), "son_basari": k.get("son_basari")}
    log(f"durum.json v3 → v4: {len(d['gorulen'])} görülmüş kayıt korundu")
    return d


def durum_yaz(durum):
    gecici = DURUM_DOSYASI.with_suffix(".tmp")
    gecici.write_text(json.dumps(durum, ensure_ascii=False, indent=1), encoding="utf-8")
    gecici.replace(DURUM_DOSYASI)  # yarım yazılmış dosya kalmasın


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)


def repoya_kaydet():
    """durum.json'u hemen push'lar; çalışma aniden kapansa bile bildirimler tekrarlanmaz."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return True
    dal = os.environ.get("GITHUB_REF_NAME", "main")
    try:
        git("add", str(DURUM_DOSYASI))
        if git("diff", "--staged", "--quiet").returncode:
            git("commit", "-q", "-m", "Pusu durumu güncellendi")
        for _ in range(3):
            p = git("push", "-q", "origin", f"HEAD:{dal}")
            if p.returncode == 0:
                return True
            git("pull", "-q", "--rebase", "origin", dal)
        log(f"Hafıza repoya yazılamadı, sonraki turda denenecek: {p.stderr.strip()[-150:]}")
    except subprocess.TimeoutExpired:
        log("Hafıza repoya yazılamadı (git zaman aşımı), sonraki turda denenecek")
    return False


# ══════════════════════════════ OKUMA ══════════════════════════════
class OkumaHatasi(Exception):
    def __init__(self, sebep, govde="", ret=False):
        super().__init__(sebep)
        self.govde, self.ret = govde, ret  # ret: site isteği bilerek reddetti


def api_getir(yol):
    try:
        r = requests.get(SITE + yol, timeout=30,
                         headers={"User-Agent": KIMLIK, "Accept": "application/json"})
    except requests.RequestException as e:
        raise OkumaHatasi(f"siteye bağlanılamadı ({type(e).__name__})")
    r.encoding = "utf-8"
    if any(k in r.text[:3000].lower() for k in RET_IPUCLARI) and "json" not in r.headers.get("content-type", "") \
            or r.status_code in (401, 403, 406, 415, 429):
        raise OkumaHatasi(f"site isteği reddetti (bot koruması, HTTP {r.status_code})", r.text, ret=True)
    if r.status_code != 200:
        raise OkumaHatasi(f"HTTP {r.status_code}", r.text)
    try:
        veri = r.json()
    except ValueError:
        raise OkumaHatasi("yanıt JSON değil", r.text)
    if not isinstance(veri, dict) or not isinstance(veri.get("data"), list):
        ret = any(k in r.text[:3000].lower() for k in RET_IPUCLARI)
        raise OkumaHatasi("site isteği reddetti (bot koruması)" if ret else "beklenmeyen JSON yapısı", r.text, ret)
    return veri["data"]


def kaynak_oku(ad, adet=None):
    """{kimlik: kayıt} döner. Geçici bağlantı hatasında bir kez daha dener; rette denemez."""
    yol, kok, onek = KAYNAKLAR[ad]
    if adet:
        yol = re.sub(r"per_page=\d+", f"per_page={adet}", yol)
    try:
        veri = api_getir(yol)
    except OkumaHatasi as e:
        if e.ret:
            raise
        log(f"{ad}: {e}, 20 sn sonra bir kez daha denenecek")
        time.sleep(20)
        veri = api_getir(yol)
    ogeler = {}
    for x in veri:
        if x.get("status") not in (None, "aktif") or not x.get("id") or not x.get("title"):
            continue
        t = tarih_coz(x.get("published_date") or x.get("created_at"))
        ogeler[f"{onek}:{x['id']}"] = {
            "baslik": " ".join(str(x["title"]).split())[:250],
            "tarih": t.strftime("%Y-%m-%d %H:%M") if t else None,
            "link": f"{SITE}{kok}{x.get('slug') or ''}".rstrip("/"),
            "kategori": x.get("category") or "",
        }
    if ad == ZORUNLU and not ogeler:
        raise OkumaHatasi("API yanıt verdi ama 0 duyuru döndü", json.dumps(veri)[:2000])
    return ogeler


def debug_kaydet(ad, govde):
    if govde:
        DEBUG.mkdir(exist_ok=True)
        (DEBUG / f"{ad}_{simdi():%m%d_%H%M%S}.txt").write_text(govde[:200_000], encoding="utf-8")


# ══════════════════════════════ ANA MANTIK ══════════════════════════════
class Pusu:
    def __init__(self):
        self.durum = durum_yukle()
        self.hatalar = {}       # şu an okunamayan kaynak → sebep
        self.ardisik_hata = 0   # duyurular üst üste kaç kez okunamadı
        self.reddedildi = False
        self.ilk_tur = True
        self.son_yan = -1e9

    def k(self, ad):
        return self.durum["kaynaklar"].setdefault(ad, {"baz_alindi": False, "son_basari": None})

    # ── yeni kayıtlar ──
    def isle(self, ad, ogeler):
        gorulen, k, z = self.durum["gorulen"], self.k(ad), simdi()

        def goruldu(kimlik, v):
            gorulen[kimlik] = {**v, "ilk": z.isoformat(timespec="seconds")}

        for kimlik, v in ogeler.items():  # başlık/tarih düzeltmeleri sessizce güncellenir
            if kimlik in gorulen:
                gorulen[kimlik].update(v)
        yeniler = {kimlik: v for kimlik, v in ogeler.items() if kimlik not in gorulen}

        if not k["baz_alindi"]:
            for kimlik, v in yeniler.items():
                goruldu(kimlik, v)
            k["baz_alindi"] = True
            log(f"{ad}: {len(yeniler)} kayıt baz alındı (ilk tanışma)")
            if ad == ZORUNLU:
                bildirim("Hafıza boştu; sitedeki mevcut duyurular 'görüldü' sayıldı. En yeniler:\n" +
                         "\n".join(satir(v) for v in en_yeniler(ogeler.values(), 3)),
                         "Pusu sıfırdan başladı", 3, ["information_source"])
            return

        # Bot uzun süre okuyamadıysa o arada çıkanlar "eski" diye yutulmasın
        sinir = z - timedelta(days=ESKI_GUN)
        son = tarih_coz(k.get("son_basari"))
        if son:
            sinir = min(sinir, son - timedelta(days=1))
        taze = {}
        for kimlik, v in yeniler.items():
            t = tarih_coz(v["tarih"])
            if t and t < sinir:
                goruldu(kimlik, v)
                log(f"{ad}: eski tarihli kayıt sessizce eklendi: {satir(v, 80)}")
            else:
                taze[kimlik] = v

        # Kayıt ancak bildirimi gittiyse "görüldü" sayılır; gitmediyse sonraki çalışmada tekrar denenir
        if len(taze) > TOPLU_ESIK:
            onemli = any(onemli_mi(v["baslik"]) for v in taze.values())
            fazla = f"\n… ve {len(taze) - 10} kayıt daha" if len(taze) > 10 else ""
            if bildirim("\n".join(f"• {satir(v, 90)}" for v in en_yeniler(taze.values(), 10)) + fazla,
                        f"{len(taze)} yeni kayıt" + (" (kurs/antrenörlük var!)" if onemli else ""),
                        5 if onemli else 4, ["rotating_light"] if onemli else ["loudspeaker"]):
                for kimlik, v in taze.items():
                    goruldu(kimlik, v)
            return
        for kimlik, v in sorted(taze.items(), key=lambda kv: kv[1].get("tarih") or ""):
            onemli = onemli_mi(v["baslik"])
            log(f"YENİ ({ad}): {satir(v)} → {v['link']}")
            if bildirim(f"{v['baslik']}\n\nYayın: {tarih_yazi(tarih_coz(v['tarih']), saat=True)}\n{v['link']}",
                        "YENİ KURS / ANTRENÖRLÜK DUYURUSU!" if onemli else "Yeni TVGFBF duyurusu",
                        5 if onemli else 4,
                        ["rotating_light", "muscle"] if onemli else ["loudspeaker"], v["link"]):
                goruldu(kimlik, v)

    # ── körlük alarmı: tüm kaynaklar için TEK mesaj, sadece uzun kesintide ──
    def alarm_kontrol(self):
        z, alarm = simdi(), self.durum.get("alarm")
        uzun = {}
        for ad, sebep in self.hatalar.items():
            k = self.k(ad)
            bas = tarih_coz(k.get("son_basari")) or tarih_coz(k.setdefault("ilk_hata", z.isoformat(timespec="seconds")))
            if z - bas >= timedelta(hours=ALARM_SAAT):
                uzun[ad] = f"• {ad}: {sebep}\n  son başarılı okuma: {tarih_yazi(bas, saat=True)}"
        if uzun:
            if alarm:
                bayat = all("bayat" in self.hatalar[ad] for ad in uzun)
                bekle = timedelta(hours=BAYAT_HATIRLATMA_SAAT if bayat else HATIRLATMA_SAAT)
                if z - tarih_coz(alarm["son_bildirim"]) < bekle:
                    return
            if bildirim("Uzun süredir okunamıyor:\n" + "\n".join(uzun.values()) +
                        "\n\nYeni duyuruları kaçırmamak için siteye kendin göz at (dokun, açılır).",
                        "PUSU hâlâ kör" if alarm else "PUSU KÖR KALDI", 3 if alarm else 4, ["warning"]):
                self.durum["alarm"] = {"baslangic": alarm["baslangic"] if alarm else z.isoformat(timespec="seconds"),
                                       "son_bildirim": z.isoformat(timespec="seconds")}
        elif alarm and not self.hatalar:
            if bildirim("Site yeniden okunuyor, nöbete devam.", "PUSU tekrar görüyor", 3, ["white_check_mark"]):
                self.durum["alarm"] = None

    # ── 09:00 mesajı ──
    def gunluk_rapor(self):
        z, bugun = simdi(), simdi().date().isoformat()
        if z.hour < GUNLUK_RAPOR_SAATI or self.durum.get("son_rapor") == bugun:
            return
        so = self.durum.get("son_okuma") or {}
        son = tarih_coz(so.get("zaman"))
        ok = sum(a for a, _ in self.durum["okumalar"].values())
        hata = sum(b for _, b in self.durum["okumalar"].values())
        liste = "\n".join(f"{i}) {satir(v)}" for i, v in enumerate(so.get("en_yeni") or [], 1)) or "(hiç okunamadı)"
        kaynak = "\n".join(f"❌ {ad}: {self.hatalar[ad]}" if ad in self.hatalar else f"✅ {ad}" for ad in KAYNAKLAR)
        sorun = bool(self.durum.get("alarm"))
        if bildirim(f"Sitede gördüğüm en yeni 3 duyuru:\n{liste}\n\n"
                    f"Son başarılı okuma: {tarih_yazi(son, saat=True) + f' ({sure_yazi(z - son)} önce)' if son else 'YOK'}\n"
                    f"Son 24 saat: {ok} başarılı / {hata} başarısız okuma\n{kaynak}\n"
                    f"Takipteki kayıt: {len(self.durum['gorulen'])}\n\n"
                    "Dokun → duyurular sayfası açılır, en üstteki 3 duyuruyla karşılaştır.",
                    "Günlük kontrol" + (" ⚠️" if sorun else ""), 4 if sorun else 2, ["eyes"]):
            self.durum["son_rapor"] = bugun

    # ── tek tur ──
    def oku(self, ad):
        """Kaynağı okur ve işler; başarılıysa True."""
        # İlk turda ve her aksaklıktan sonra uzun liste: arada çıkanların hiçbiri atlanmasın
        kisa = ad == ZORUNLU and not self.ilk_tur and not self.ardisik_hata
        try:
            ogeler = kaynak_oku(ad, KISA_LISTE if kisa else None)
        except OkumaHatasi as e:
            log(f"{ad}: OKUNAMADI - {e}")
            if ad not in self.hatalar:
                debug_kaydet(ad, e.govde)
            self.hatalar[ad] = str(e)
            self.reddedildi |= e.ret
            return False
        self.isle(ad, ogeler)
        en_yeni = en_yeniler(ogeler.values(), 3)
        if self.ilk_tur:
            log(f"{ad}: {len(ogeler)} kayıt okundu. En yeniler:")
            for v in en_yeni:
                log(f"   • {satir(v, 80)}")
        if ad == ZORUNLU:
            t = tarih_coz(en_yeni[0]["tarih"])
            if not t or simdi() - t > timedelta(days=BAYAT_GUN):
                self.hatalar[ad] = f"en yeni duyuru {tarih_yazi(t)} tarihli, veri bayat olabilir"
                return True  # site yanıt veriyor; ara vermeye gerek yok ama alarm sayacı işler
            self.durum["son_okuma"] = {"zaman": simdi().isoformat(timespec="seconds"), "en_yeni": en_yeni}
        self.k(ad)["son_basari"] = simdi().isoformat(timespec="seconds")
        self.k(ad).pop("ilk_hata", None)
        self.hatalar.pop(ad, None)
        return True

    def tur(self):
        self.reddedildi = False
        if self.oku(ZORUNLU):
            self.ardisik_hata = 0
            if time.monotonic() - self.son_yan >= YAN_KAYNAK_SN:
                self.son_yan = time.monotonic()
                for ad in KAYNAKLAR:
                    if ad != ZORUNLU:
                        time.sleep(2)
                        self.oku(ad)
            self.ilk_tur = False
        else:  # site bizi almıyor: diğer kaynaklarla kapıyı zorlamayız
            self.ardisik_hata += 1
            for ad in KAYNAKLAR:
                self.hatalar.setdefault(ad, self.hatalar[ZORUNLU])

        z = simdi()
        sinir = f"{z - timedelta(hours=24):%Y-%m-%dT%H}"
        self.durum["okumalar"] = {s: v for s, v in self.durum["okumalar"].items() if s > sinir}
        self.durum["okumalar"].setdefault(f"{z:%Y-%m-%dT%H}", [0, 0])[ZORUNLU in self.hatalar] += 1
        self.alarm_kontrol()
        self.gunluk_rapor()

    def onemli_durum(self):
        """Kaybolursa bildirim tekrarına yol açacak alanlar: değişince hemen repoya yazılır."""
        d = self.durum
        return json.dumps([sorted(d["gorulen"]), d["alarm"], d["son_rapor"]])

    # ── nöbet ──
    def calis(self, tek_tur=False):
        baslangic, son_kayit, ara = time.monotonic(), time.monotonic(), 0
        kayitli = self.onemli_durum()
        tur_no = 0
        while True:
            t0 = time.monotonic()
            tur_no += 1
            self.tur()
            durum_yaz(self.durum)
            if self.onemli_durum() != kayitli or time.monotonic() - son_kayit >= KAYIT_SN:
                yeni = self.onemli_durum()
                if repoya_kaydet():
                    kayitli, son_kayit = yeni, time.monotonic()
            if tur_no % 15 == 1:
                log(f"Tur {tur_no}: {'okunamıyor' if ZORUNLU in self.hatalar else 'nöbet sürüyor'}")
            if tek_tur or time.monotonic() - baslangic >= NOBET_SN:
                log("Nöbet bitti, sıradaki çalışma devralacak")
                return
            if self.reddedildi or self.ardisik_hata >= 3:
                ara += 1
                if ara >= ARA_HAKKI:
                    log(f"Site {ara} denemede de almadı, bu çalışma bitiyor")
                    return
                log(f"{ARA_SN // 60} dk ara veriliyor")
                time.sleep(ARA_SN)
            else:
                if not self.ardisik_hata:
                    ara = 0
                time.sleep(max(5, TUR_SN - (time.monotonic() - t0)))


def listele():
    for i, ad in enumerate(KAYNAKLAR):
        if i:
            time.sleep(2)
        ogeler = kaynak_oku(ad)
        print(f"\n=== {ad}: {len(ogeler)} kayıt ===")
        for v in en_yeniler(ogeler.values(), 30):
            print(f"  {'[ÖNEMLİ] ' if onemli_mi(v['baslik']) else ''}{satir(v)}\n      {v['link']}")


def main():
    for akis in (sys.stdout, sys.stderr):  # Windows konsolunda Türkçe karakter hatası olmasın
        akis.reconfigure(encoding="utf-8", errors="replace")
    if "--listele" in sys.argv:
        return listele()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", NTFY_KANAL):
        raise SystemExit("HATA: NTFY_KANAL tanımlı değil ya da geçersiz (sadece harf, rakam, - ve _). "
                         "GitHub → Settings → Secrets and variables → Actions → NTFY_KANAL")
    p = Pusu()
    try:
        p.calis(tek_tur="--tek-tur" in sys.argv)
    except KeyboardInterrupt:
        log("Durduruldu")
    finally:
        durum_yaz(p.durum)  # beklenmedik hatada bile gönderilmiş bildirimler tekrarlanmasın


if __name__ == "__main__":
    main()
