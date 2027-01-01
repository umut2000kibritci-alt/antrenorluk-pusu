# -*- coding: utf-8 -*-
"""
PUSU SİSTEMİ v5 — 2. kademe kurs duyurusu takip botları

İki bot, tek motor:
  fitness → TVGFBF duyuruları (JSON API), sadece 2. kademe antrenörlük ilanları
  pilates → TCF faaliyet listesi (HTML tablo), sadece Pilates 2. kademe kursları

Her bot kaynağını dakikada bir okur, yeni ilanı hemen bildirir. Bir çalışma ~5 saat nöbet tutar;
cron-job.org'un 30 dk'da bir başlattığı sıradaki çalışma kuyrukta bekler ve nöbeti devralır.

Bildirimler:
  İlan   → botun kendi kanalı
  Sorun  → her iki bot için de NTFY_KANAL; sadece ilgilenmeye değer olanlar (bkz. SORUN_ESIK)
  Bekçi  → ntfy'ye 8 saat sonrası için "bot durdu" mesajı bırakılır ve bot çalıştıkça ertelenir;
           bot tamamen durursa erteleyen kalmaz, mesaj kendiliğinden gelir

Site isteği reddederse (bot koruması) kimlik gizlenmez, koruma aşılmaya çalışılmaz: 10 dk ara
verilir, üst üste 3 deneme başarısızsa çalışma biter ve sıra olağan bir sonrakine geçer.

Kullanım:
  python pusu.py fitness|pilates              → nöbet tut
  python pusu.py fitness|pilates --tek-tur    → bir kez kontrol et ve çık
  python pusu.py fitness|pilates --listele    → sadece oku ve listele (kayıt/bildirim yok)
Ortam değişkenleri (GitHub Secret): NTFY_KANAL, NTFY_KANAL_PILATES; test için BILDIRIM_ONEKI
"""

import html
import json
import os
import re
import subprocess
import sys
import time
import traceback
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# ══════════════════════════════ AYARLAR ══════════════════════════════
KIMLIK = "PusuDuyuruTakip/5.1 (kisisel duyuru takibi)"
TUR_SN = 60                 # kaynak bu aralıkla okunur
ARA_SN = 10 * 60            # site reddederse / üst üste okunamazsa verilen ara
ARA_HAKKI = 3               # bu kadar ara sonunda hâlâ okunamıyorsa çalışma biter
NOBET_SN = 5 * 3600 + 20 * 60  # GitHub'ın 6 saat sınırının altında
KAYIT_SN = 3600             # yeni bir şey yoksa sayaçlar saatte bir repoya yazılır

# Sorun bu süre boyunca kesintisiz sürerse bildirilir. (Aralık 2026'da görülen kısa retler ~26 dk.)
SORUN_ESIK = {"okuma": timedelta(hours=3), "bildirim": timedelta(hours=1), "hafıza": timedelta(hours=3),
              "bayat": timedelta(0), "sessizlik": timedelta(0)}
YAVAS_SORUNLAR = {"bayat", "sessizlik"}   # acil değil, seyrek hatırlatılır
HATIRLATMA = timedelta(hours=24)
YAVAS_HATIRLATMA = timedelta(days=14)
SORUN_SAATLERI = (8, 23)    # sorun mesajı gece gönderilmez, sabahı bekler (ilanlar her saat gider)
SESSIZLIK_GUN = 75          # bu kadar gün hiç ilan çıkmazsa filtre/site değişmiş olabilir (geçmişte en çok 60)
BAYAT_GUN = 30              # fitness: en yeni duyuru bundan eskiyse liste donmuş olabilir
BEKCI_SAAT = 8              # bot bu kadar saat hiç çalışmazsa "durmuş" mesajı gelir
BEKCI_YENILE_SN = 30 * 60
ESKI_GUN = 10               # fitness: bundan eski tarihli kayıt "yeni" sayılmaz
TEKRAR_GUN = 3              # aynı ilan silinip yeniden yayınlanırsa bu süre içinde tekrar bildirilmez
DURUM_SURUMU = 5

DEBUG = Path("debug")
TR = ZoneInfo("Europe/Istanbul")
RET_KODLARI = (401, 403, 406, 415, 429)
RET_IPUCLARI = ("access denied", "bot-protection", "one moment", "just a moment", "captcha",
                "checking your browser", "attention required", "security check")
AYLAR = ["", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
         "Eylül", "Ekim", "Kasım", "Aralık"]


# ══════════════════════════════ YARDIMCILAR ══════════════════════════════
def simdi():
    return datetime.now(TR)


def damga(t=None):
    return (t or simdi()).isoformat(timespec="seconds")


def log(mesaj):
    print(f"[{simdi():%H:%M:%S}] {mesaj}", flush=True)


def kanal(ad):
    return (os.environ.get(ad) or "").replace("\ufeff", "").strip()


def katla(metin):
    """Türkçe harf, büyük/küçük ve aksan farklarını siler: 'İSTANBUL' → 'istanbul'."""
    ayrik = unicodedata.normalize("NFKD", str(metin or ""))
    return " ".join("".join(c for c in ayrik if not unicodedata.combining(c)).replace("ı", "i").lower().split())


def duz_metin(kaynak):
    return " ".join(html.unescape(re.sub(r"(?s)<!--.*?-->|<[^>]+>", " ", str(kaynak or ""))).split())


def tarih_coz(metin):
    """'2026-11-06 21:34:00' / '2026-11-06' / ISO / '21.12.2026' → İstanbul saatli datetime, olmazsa None."""
    metin = str(metin or "").strip()
    try:
        if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", metin):
            t = datetime.strptime(metin, "%d.%m.%Y")
        else:
            t = datetime.fromisoformat(metin)
    except ValueError:
        return None
    return t.astimezone(TR) if t.tzinfo else t.replace(tzinfo=TR)


def tarih_yazi(t, saat=False):
    if not t:
        return "tarih yok"
    return f"{t.day} {AYLAR[t.month]} {t.year}" + (f" {t:%H:%M}" if saat else "")


_SAYI = r"(?:(?<!\d)[1-5](?!\d)(?:\s*'?\s*(?:inci|nci|uncu|ncu))?|(?<![a-z])(?:iii|ii|iv|i|v|birinci|ikinci|ucuncu|dorduncu|besinci)(?![a-z]))"
_BAG = r"(?:/|,|-|–|—|&|\+|(?<![a-z])(?:ve|ile|veya)(?![a-z]))"
_KADEME = r"(?:kademe|kd(?![a-z]))"
_ZINCIR = re.compile(rf"((?:{_SAYI}\s*(?:\.\s*{_BAG}?|{_BAG})\s*)*{_SAYI})\s*\.?\s*{_KADEME}")
_DEGER = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
          "birinci": 1, "ikinci": 2, "ucuncu": 3, "dorduncu": 4, "besinci": 5}


def kademeler(metin):
    """'BALIKESİR 1./2. KADEME …' → {1, 2};  'ANKARA 1. KADEME (1.GRUP/2. GRUP)' → {1};  yoksa boş küme."""
    k = katla(metin).replace("’", "'")
    if re.search(r"(?<![a-z])tum kademe", k):
        return {1, 2, 3, 4, 5}
    bulunan = set()
    for zincir in _ZINCIR.findall(k):
        n = [int(p[0]) if p[0].isdigit() else _DEGER[p] for p in re.findall(_SAYI, zincir)]
        bulunan.update(n)
        if re.fullmatch(r"\d\s*\.?\s*[-–—]\s*\d", zincir):  # '1-3. kademe' aralıktır
            bulunan.update(range(n[0], n[1] + 1))
    if not bulunan:
        bulunan = {int(x) for x in re.findall(rf"{_KADEME}\s*[:\-]?\s*([1-5])(?!\d)(?!\s*\.?\s*grup)", k)}
    return bulunan


AY_KATLI = [katla(a) for a in AYLAR[1:]]
_TARIH = re.compile(r"(?<!\d)(\d{1,2})\s*(?:[./]\s*(\d{1,2})\s*[./]|(" + "|".join(AY_KATLI) + r"))\s*(20\d\d)")


def tarihler(katli_metin):
    """Metindeki geçerli tarihler, sırayla: '19/10/2026', '19.10.2026', '19 ekim 2026' → '19.10.2026'."""
    adaylar = [f"{int(g):02d}.{int(ay or AY_KATLI.index(ad) + 1):02d}.{yil}"
               for g, ay, ad, yil in _TARIH.findall(katli_metin)]
    return [a for a in adaylar if tarih_coz(a)]


# ══════════════════════════════ BİLDİRİM ══════════════════════════════
def ntfy(veri, deneme_sayisi=3):
    """ntfy'ye gönderir. Gittiyse True; gitmediyse False (çağıran 'gönderildi' saymaz)."""
    for deneme in range(deneme_sayisi):
        if deneme:
            time.sleep(5 * deneme)
        try:
            r = requests.post("https://ntfy.sh/", json=veri, timeout=20)
            if r.status_code < 300:
                return True
            log(f"ntfy {r.status_code}: {r.text[:120]}")
        except requests.RequestException as e:
            log(f"ntfy hatası: {type(e).__name__}")
    return False


def bildirim(hedef, baslik, mesaj, link, oncelik=4, etiketler=("warning",), eylemler=()):
    baslik = f"{(os.environ.get('BILDIRIM_ONEKI') or '').strip()} {baslik}".strip()
    dugmeler = [{"action": "view", "label": ad, "url": url} for ad, url in eylemler if url][:3]
    tamam = ntfy({"topic": hedef, "title": baslik, "message": mesaj, "priority": oncelik,
                  "tags": list(etiketler), "click": link, "actions": dugmeler})
    log(f"Bildirim gitti: {baslik}" if tamam else f"BİLDİRİM GÖNDERİLEMEDİ: {baslik}")
    return tamam


# ══════════════════════════════ OKUMA ══════════════════════════════
class OkumaHatasi(Exception):
    def __init__(self, sebep, govde="", ret=False):
        super().__init__(sebep)
        self.govde, self.ret = govde, ret  # ret: site isteği bilerek reddetti


def getir(url, tur, form=None):
    """tur: 'json' ya da 'html'; form verilirse sayfanın arama formu gönderilir.
    Beklenen türde 200 yanıtı değilse OkumaHatasi."""
    kabul = {"json": "application/json", "html": "text/html"}[tur]
    try:
        r = requests.request("POST" if form else "GET", url, data=form, timeout=30,
                             headers={"User-Agent": KIMLIK, "Accept": kabul})
    except requests.RequestException as e:
        raise OkumaHatasi(f"siteye bağlanılamadı ({type(e).__name__})")
    r.encoding = "utf-8"
    ipucu = any(k in r.text[:3000].lower() for k in RET_IPUCLARI)
    if r.status_code in RET_KODLARI or (ipucu and (tur == "json" or r.status_code != 200)):
        raise OkumaHatasi(f"site isteği reddetti (bot koruması, HTTP {r.status_code})", r.text, ret=True)
    if r.status_code != 200:
        raise OkumaHatasi(f"HTTP {r.status_code}", r.text)
    return r.text


class Fitness:
    ad, durum, kanal = "Fitness", "durum.json", "NTFY_KANAL"
    site = "https://tvgfbf.gov.tr"
    sayfa = f"{site}/duyurular"
    baslangic_sessiz = True

    @staticmethod
    def uygun(baslik, kategori="", icerik=""):
        """Sadece 2. kademe fitness/vücut geliştirme ilanı (bilek güreşi hariç)."""
        b, k = katla(baslik), katla(kategori)
        if re.search(r"bilek\s*gures", b + " " + k) and not ("fitness" in b or "vucut" in b):
            return False
        if kademeler(b):
            return 2 in kademeler(b)
        # Başlıkta kademe numarası yoksa ilanın metnine bakılır
        return ("kademe" in b or ("antren" in b and "kurs" in b)) and 2 in kademeler(duz_metin(icerik))

    @classmethod
    def oku(cls, kisa):
        """(uygun ilanlar {kimlik: ilan}, toplam kayıt, en yeni kaydın tarihi)"""
        govde = getir(f"{cls.site}/api/duyurular?page=1&per_page={10 if kisa else 30}", "json")
        try:
            veri = json.loads(govde)["data"]
            assert isinstance(veri, list)
        except (ValueError, KeyError, TypeError, AssertionError):
            ret = any(k in govde[:3000].lower() for k in RET_IPUCLARI)
            raise OkumaHatasi("site isteği reddetti (bot koruması)" if ret else "beklenmeyen yanıt yapısı", govde, ret)
        ilanlar, tarihler = {}, []
        for x in veri:
            if x.get("status") not in (None, "aktif") or not x.get("id") or not x.get("title"):
                continue
            t = tarih_coz(x.get("published_date")) or tarih_coz(x.get("created_at"))
            tarihler.append(t)
            baslik = duz_metin(x["title"])[:250]
            if not cls.uygun(baslik, x.get("category"), x.get("content")):
                continue
            son, bulten = cls.ayrinti(x.get("content"))
            ilanlar[f"duyuru:{x['id']}"] = {
                "baslik": baslik, "tarih": t.strftime("%Y-%m-%d %H:%M") if t else None,
                "link": f"{cls.sayfa}/{x.get('slug') or ''}".rstrip("/"),
                "son_basvuru": son, "bulten": bulten}
        if not tarihler:
            raise OkumaHatasi("site yanıt verdi ama 0 duyuru döndü", govde)
        return ilanlar, len(tarihler), max((t for t in tarihler if t), default=None)

    @staticmethod
    def ayrinti(icerik):
        """İlan metnindeki 2. kademe satırından son başvuru tarihi ve bülten linki (bulunamazsa None)."""
        bulten = next((html.unescape(url) for url, yazi in
                       re.findall(r'(?s)<a\s[^>]*?href="(https?://[^"]+)"[^>]*>(.*?)</a>', str(icerik or ""))
                       if 2 in kademeler(duz_metin(yazi))), None)
        # '… 21 EYLÜL 2026 ÖN KAYIT TARİHLİ BURSA 2. KADEME KURS BÜLTENİNE ULAŞMAK İÇİN TIKLAYINIZ':
        # 2. kademe ifadesinden önceki son tarih (aralıksa bitişi)
        metin = katla(duz_metin(icerik))
        for parca in metin.split("tiklayiniz"):
            m = next((m for m in _ZINCIR.finditer(parca) if 2 in kademeler(m[0])), None)
            if m and re.search("basvuru|kayit", parca):
                gunler = tarihler(parca[:m.start()])
                if gunler:
                    return gunler[-1], bulten
        gunler = {g for p in re.findall(r"son (?:basvuru|kayit).{0,40}", metin) for g in tarihler(p)[:1]}
        return (gunler.pop() if len(gunler) == 1 else None), bulten

    @staticmethod
    def eski_mi(v, son_basari):
        # Bot uzun süre okuyamadıysa o arada çıkanlar "eski" diye yutulmasın
        sinir = simdi() - timedelta(days=ESKI_GUN)
        if son_basari:
            sinir = min(sinir, son_basari - timedelta(days=1))
        t = tarih_coz(v["tarih"])
        return bool(t and t < sinir)

    @staticmethod
    def ayni_mi(a, b):
        """Silinip yeniden yayınlanan ilan: başlık aynı, son başvuru tarihi çelişmiyor."""
        x, y = a.get("son_basvuru"), b.get("son_basvuru")
        return katla(a["baslik"]) == katla(b["baslik"]) and (not x or not y or x == y)

    @staticmethod
    def zenginlestir(v):
        return v

    @staticmethod
    def ozet(v):
        son = tarih_coz(v.get("son_basvuru"))
        return v["baslik"] + (f"\nSon başvuru: {tarih_yazi(son)}" if son else "")

    @classmethod
    def haber(cls, v):
        return ("YENİ 2. KADEME KURS İLANI (Fitness)",
                f"{cls.ozet(v)}\nYayın: {tarih_yazi(tarih_coz(v['tarih']), saat=True)}\n\nDokun, ilan açılsın.",
                [("İlanı aç", v["link"]), ("2. kademe bülteni", v.get("bulten"))])


class Pilates:
    ad, durum, kanal = "Pilates", "durum_pilates.json", "NTFY_KANAL_PILATES"
    site = "https://www.tcf.gov.tr"
    sayfa = f"{site}/faaliyetler/"
    baslangic_sessiz = False   # ilk açılışta başvurusu süren kurs varsa o da bildirilsin
    SUTUNLAR = ["yil", "kategori", "baslik", "brans", "yer", "tarih"]

    @staticmethod
    def uygun(kategori, baslik, brans):
        """Sadece Pilates 2. kademe kursu (bütünleme = sınav tekrarı, hariç)."""
        b = katla(baslik)
        return ("pilates" in katla(brans) + " " + b and "kurs" in katla(kategori) + " " + b
                and 2 in kademeler(b) and "butunleme" not in b)

    ONCEKI_YIL_SN = 5 * 60
    onceki_yil = None  # (okuma anı, ilanlar, toplam)

    @classmethod
    def oku(cls, kisa):
        """Sayfa sadece içinde bulunulan yılda YAYINLANAN faaliyetleri listeler: 1 Ocak'ta boşalır, önceki
        yılın kayıtları ayrı listede kalır. Yıl başında ikisi de okunur; boş liste ancak o zaman normaldir."""
        z = simdi()
        ilanlar, toplam = cls.liste(getir(cls.sayfa, "html"))
        if z.month <= 2:
            if not kisa or not cls.onceki_yil or time.monotonic() - cls.onceki_yil[0] >= cls.ONCEKI_YIL_SN:
                time.sleep(1)
                try:
                    form = {"yilsec": str(z.year - 1), "kategorisec": "", "branssec": ""}
                    onceki = cls.liste(getir(cls.sayfa, "html", form))
                    if not onceki[1]:
                        raise OkumaHatasi("önceki yılın kurs listesi de boş")
                    cls.onceki_yil = (time.monotonic(), *onceki)
                except OkumaHatasi as e:
                    if not toplam:  # bu yılın boş listesinin normal olduğu doğrulanamadı
                        raise
                    log(f"Önceki yılın listesi okunamadı ({e}), bu yılınkiyle devam")
            if cls.onceki_yil and (toplam or z.month == 1):
                return {**cls.onceki_yil[1], **ilanlar}, toplam + cls.onceki_yil[2], None
        if not toplam:
            raise OkumaHatasi("site yanıt verdi ama kurs listesi boş")
        return ilanlar, toplam, None

    @classmethod
    def liste(cls, govde):
        """Faaliyet tablosundan (uygun ilanlar, toplam satır); tablo yoksa ya da yapısı bozuksa OkumaHatasi."""
        bozuk = "sayfa yapısı değişmiş, kurs tablosu okunamıyor"
        for tablo in re.findall(r"(?s)<table.*?</table>", govde):
            if [katla(duz_metin(h)) for h in re.findall(r"(?s)<th[ >].*?</th>", tablo)][:6] == cls.SUTUNLAR:
                break
        else:
            ret = any(k in govde[:3000].lower() for k in RET_IPUCLARI)
            raise OkumaHatasi("site isteği reddetti (bot koruması)" if ret else bozuk, govde, ret)
        ilanlar, toplam, bozuk_satir = {}, 0, 0
        for satir in re.findall(r"(?s)<tr[ >].*?</tr>", tablo):
            hucre = [duz_metin(h) for h in re.findall(r"(?s)<td[ >].*?</td>", satir)]
            if not hucre:
                continue  # başlık satırı
            toplam += 1
            if len(hucre) != 7:
                bozuk_satir += 1  # tek tük bozuk satır botu kör etmesin
                continue
            if cls.uygun(hucre[1], hucre[2], hucre[3]):
                link = re.search(r'href="(https?://[^"]+/faaliyetler/([^"/]+)/?)"', satir)
                gun = re.search(r"(\d\d\.\d\d\.\d{4})\s*[-–]\s*(\d\d\.\d\d\.\d{4})", hucre[5])
                kimlik = link[2] if link else katla(f"{hucre[2]} {hucre[4]} {hucre[5]}")
                ilanlar[f"kurs:{kimlik}"] = {
                    "baslik": hucre[2], "sehir": hucre[4], "tarih": gun and gun[1], "bitis": gun and gun[2],
                    "link": html.unescape(link[1]) if link else cls.sayfa}
        if bozuk_satir * 10 > toplam:
            raise OkumaHatasi(bozuk, govde)
        return ilanlar, toplam

    @staticmethod
    def eski_mi(v, son_basari):
        t = tarih_coz(v["tarih"])
        return bool(t and t.date() < simdi().date())

    @staticmethod
    def ayni_mi(a, b):
        return False  # her kursun kendi sayfası var; aynı şehirde ikinci grup ayrı kontenjandır

    @classmethod
    def zenginlestir(cls, v):
        """Kursun sayfasından son kayıt tarihi ve bülten; alınamazsa bildirim onlarsız gider."""
        try:
            time.sleep(1)
            sayfa = getir(v["link"], "html")
        except OkumaHatasi as e:
            log(f"Kurs ayrıntısı alınamadı ({e}), bildirim ayrıntısız gidecek")
            return v
        m = re.search(r"(?s)Son Kay\w*t Tarihi\s*(?:<[^>]+>\s*)*(\d{1,2}\.\d{1,2}\.\d{4})", sayfa)
        b = re.search(r'(?s)data-src="(https?://[^"]+)"[^>]*>\s*<p>\s*Kurs B', sayfa)
        return {**v, "son_basvuru": m and m[1], "bulten": b and html.unescape(b[1])}

    @staticmethod
    def ozet(v):
        bas, bit, son = tarih_coz(v["tarih"]), tarih_coz(v["bitis"]), tarih_coz(v.get("son_basvuru"))
        satirlar = [f"Şehir: {v['sehir'] or 'yazılmamış'}",
                    f"Kurs: {tarih_yazi(bas)}" + (f" – {tarih_yazi(bit)}" if bit and bit != bas else "")]
        if son:
            satirlar.append(f"Son başvuru: {tarih_yazi(son)}")
        if bas and bas.date() < simdi().date():
            satirlar.append("(Sitedeki tarih geçmiş görünüyor, sayfadan kontrol et.)")
        return "\n".join(satirlar)

    @classmethod
    def haber(cls, v):
        return (f"Yeni Pilates 2. Kademe kursu: {v['sehir']}",
                f"{cls.ozet(v)}\n\nBaşvuru: e-Devlet > Spor Bilgi Sistemi > Spor Elemanı > Kurs Başvuru\n"
                "Kontenjan başvuru sırasına göre doluyor, erken başvur.",
                [("Kursu aç", v["link"]), ("Kurs bülteni", v.get("bulten"))])


BOTLAR = {"fitness": Fitness, "pilates": Pilates}


# ══════════════════════════════ DURUM (hafıza) ══════════════════════════════
def durum_yukle(bot):
    d = {"surum": DURUM_SURUMU, "gorulen": {}, "baz_alindi": False, "son_basari": None,
         "son_ilan": damga(), "okumalar": {}, "sorunlar": {}, "alarm": None}
    dosya = Path(bot.durum)
    if not dosya.exists():
        return d
    # Bozuk dosyada bilerek hata verip dururuz: sessizce sıfırlamak yeni ilanları yutardı.
    eski = json.loads(dosya.read_text(encoding="utf-8"))
    if eski.get("surum") == DURUM_SURUMU:
        d.update(eski)
        return d
    if eski.get("surum") != 4 or bot is not Fitness:
        raise SystemExit(f"{bot.durum} sürümü tanınmıyor: {eski.get('surum')}")
    k = eski["kaynaklar"]["duyurular"]
    d.update(baz_alindi=k["baz_alindi"], son_basari=k["son_basari"], okumalar=eski["okumalar"],
             gorulen={kimlik: v for kimlik, v in eski["gorulen"].items()
                      if kimlik.startswith("duyuru:") and bot.uygun(v["baslik"], v.get("kategori"))})
    log(f"Hafıza v4 → v5: {len(eski['gorulen'])} kayıttan {len(d['gorulen'])} tanesi 2. kademe, onlar korundu")
    return d


def durum_yaz(bot, durum):
    gecici = Path(bot.durum).with_suffix(".tmp")
    gecici.write_text(json.dumps(durum, ensure_ascii=False, indent=1), encoding="utf-8")
    gecici.replace(bot.durum)  # yarım yazılmış dosya kalmasın


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60)


def repoya_kaydet(bot):
    """Botun hafızasını hemen push'lar; çalışma aniden kapansa bile bildirimler tekrarlanmaz.
    Her denemede uzak dalın ucuna geçilip SADECE kendi dosyası eklenir: diğer botla çakışamaz."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return True
    dal = os.environ.get("GITHUB_REF_NAME", "main")
    p = None
    try:
        for deneme in range(4):
            if deneme:
                time.sleep(2 * deneme)
            for komut in (("fetch", "-q", "--depth=1", "origin", dal), ("reset", "-q", "FETCH_HEAD"),
                          ("add", bot.durum)):
                p = git(*komut)
                if p.returncode:
                    break
            else:
                if git("diff", "--staged", "--quiet").returncode == 0:
                    return True  # uzakta zaten aynısı var
                p = git("commit", "-q", "-m", f"Pusu durumu güncellendi ({bot.ad})")
                if p.returncode == 0:
                    p = git("push", "-q", "origin", f"HEAD:{dal}")
                    if p.returncode == 0:
                        return True
        log(f"Hafıza repoya yazılamadı, sonraki turda denenecek: {p.stderr.strip()[-150:]}")
    except subprocess.TimeoutExpired:
        log("Hafıza repoya yazılamadı (git zaman aşımı), sonraki turda denenecek")
    return False


# ══════════════════════════════ ANA MANTIK ══════════════════════════════
class Pusu:
    def __init__(self, bot):
        self.bot = bot
        self.durum = durum_yukle(bot)
        self.ardisik_hata = 0
        self.reddedildi = False
        self.ilk_tur = True
        self.son_bekci = None
        self.ayrinti = {}  # bildirimi gidemeyen ilanın sayfası her turda yeniden istenmesin

    # ── yeni ilanlar ──
    def isle(self, ilanlar):
        d, bot = self.durum, self.bot
        gorulen, ilk_tanisma = d["gorulen"], not d["baz_alindi"]
        son_basari = tarih_coz(d["son_basari"])

        def goruldu(kimlik, v):
            gorulen[kimlik] = {**v, "ilk": damga()}

        yeniler = []
        for kimlik, v in ilanlar.items():
            if kimlik in gorulen:
                gorulen[kimlik].update(v)  # başlık/tarih düzeltmeleri sessizce güncellenir
            else:
                yeniler.append((kimlik, v))
        eskiler = [kimlik for kimlik, v in yeniler if bot.eski_mi(v, son_basari)]
        # Pilates: tarihi geçmiş 1-2 yeni kayıt büyük ihtimalle yıl yazım hatasıdır, yutulmaz
        eskileri_yut = ilk_tanisma or bot is Fitness or len(eskiler) > 2
        taze = []
        for kimlik, v in yeniler:
            if (ilk_tanisma and bot.baslangic_sessiz) or (kimlik in eskiler and eskileri_yut):
                goruldu(kimlik, v)
                continue
            sinir = simdi() - timedelta(days=TEKRAR_GUN)
            if any(bot.ayni_mi(v, e) and tarih_coz(e.get("ilk")) and tarih_coz(e["ilk"]) >= sinir
                   for e in list(gorulen.values()) + [{**t, "ilk": damga()} for _, t in taze]):
                log(f"Yeniden yayınlanmış ilan, tekrar bildirilmedi: {v['baslik']}")
                goruldu(kimlik, v)
                continue
            taze.append((kimlik, v))
        if ilk_tanisma:
            d["baz_alindi"] = True
            log(f"İlk tanışma: {len(gorulen)} mevcut kayıt sessizce görüldü sayıldı")
        if not taze:
            d["sorunlar"].pop("bildirim", None)
            return

        # İlan ancak bildirimi gittiyse "görüldü" sayılır; gitmediyse sonraki turda tekrar denenir
        taze = taze[:15]
        for kimlik, v in taze:
            if kimlik not in self.ayrinti:
                self.ayrinti[kimlik] = bot.zenginlestir(v)
                log(f"YENİ İLAN: {v['baslik']} · {v.get('sehir') or v['tarih']} → {v['link']}")
        taze = [(kimlik, self.ayrinti[kimlik]) for kimlik, _ in taze]
        if len(taze) == 1:
            baslik, mesaj, eylemler = bot.haber(taze[0][1])
            link = taze[0][1]["link"]
        else:  # aynı anda çıkanlar tek mesajda
            baslik, link, eylemler = f"{len(taze)} yeni 2. Kademe kursu ({bot.ad})", bot.sayfa, [("Listeyi aç", bot.sayfa)]
            mesaj = "\n\n".join(f"{i}) {bot.ozet(v)}\n{v['link']}" for i, (_, v) in enumerate(taze, 1))
            if len(mesaj.encode()) > 3800:  # ntfy sınırı 4096 bayt
                mesaj = "\n\n".join(f"{i}) {bot.ozet(v)}" for i, (_, v) in enumerate(taze, 1))
        if bildirim(kanal(bot.kanal), baslik, mesaj, link, 5, ["rotating_light"], eylemler):
            for kimlik, v in taze:
                goruldu(kimlik, v)
            d["son_ilan"] = damga()
            d["sorunlar"].pop("bildirim", None)
        else:
            self.sorun("bildirim", "yeni kurs ilanı var ama bildirimi telefona gönderilemiyor")

    # ── sorunlar: sadece uzun süren ve ilgilenmeye değer olanlar, hepsi tek mesajda ──
    def sorun(self, ad, sebep):
        self.durum["sorunlar"].setdefault(ad, {"bas": damga()})["sebep"] = sebep

    def sorun_kontrol(self):
        z, d = simdi(), self.durum
        sorunlar, alarm = d["sorunlar"], d["alarm"]
        uzun = {ad: s for ad, s in sorunlar.items() if z - tarih_coz(s["bas"]) >= SORUN_ESIK[ad]}
        if uzun:
            if not SORUN_SAATLERI[0] <= z.hour < SORUN_SAATLERI[1]:
                return
            if alarm and set(uzun) <= set(alarm["adlar"]):
                bekle = YAVAS_HATIRLATMA if set(uzun) <= YAVAS_SORUNLAR else HATIRLATMA
                if z - tarih_coz(alarm["son_bildirim"]) < bekle:
                    return
            liste = "\n".join(f"• {s['sebep']}\n  ({tarih_yazi(tarih_coz(s['bas']), saat=True)} tarihinden beri)"
                              for s in uzun.values())
            if bildirim(kanal("NTFY_KANAL"), f"{self.bot.ad} botunda sorun var",
                        f"{liste}\n\nBu sürede yeni ilan kaçabilir: dokunup siteye kendin göz at. "
                        "Yarın da düzelmediyse bu mesajı Claude'a göster.", self.bot.sayfa, 4, ["warning"],
                        [("Siteyi aç", self.bot.sayfa)]):
                d["alarm"] = {"adlar": sorted(uzun), "son_bildirim": damga(z)}
        elif alarm and not set(alarm["adlar"]) & set(sorunlar):
            if bildirim(kanal("NTFY_KANAL"), f"{self.bot.ad} botu düzeldi", "Sorun kendiliğinden geçti, takip sürüyor.",
                        self.bot.sayfa, 2, ["white_check_mark"]):  # 2 = sessiz bildirim
                d["alarm"] = None

    def bekci_kur(self):
        """'Bot durdu' mesajını 8 saat ileri atar. Sadece tamamlanan turdan sonra çağrılır."""
        if not os.environ.get("GITHUB_ACTIONS"):
            return
        if self.son_bekci is not None and time.monotonic() - self.son_bekci < BEKCI_YENILE_SN:
            return
        t = simdi() + timedelta(hours=BEKCI_SAAT)
        if t.hour < SORUN_SAATLERI[0]:
            t = t.replace(hour=SORUN_SAATLERI[0], minute=5)
        elif t.hour >= SORUN_SAATLERI[1]:
            t = (t + timedelta(days=1)).replace(hour=SORUN_SAATLERI[0], minute=5)
        link = f"https://github.com/{os.environ.get('GITHUB_REPOSITORY', '')}/actions"
        if ntfy({"topic": kanal("NTFY_KANAL"), "title": f"{self.bot.ad} botu durmuş",
                 "message": f"{BEKCI_SAAT} saatten uzun süredir hiç çalışmadı, yeni ilanlar bildirilmiyor.\n\n"
                            "Bu mesajı Claude'a göster. O zamana kadar siteye kendin göz at.",
                 "priority": 4, "tags": ["warning"], "click": link,
                 "actions": [{"action": "view", "label": "Siteyi aç", "url": self.bot.sayfa}],
                 "delay": str(int(t.timestamp())), "sequence_id": f"pusu-bekci-{self.bot.ad.lower()}"}, 1):
            if self.son_bekci is None:
                log(f"Bekçi kuruldu: bot durursa {tarih_yazi(t, saat=True)} civarı haber verir")
            self.son_bekci = time.monotonic()

    # ── tek tur ──
    def oku(self):
        # İlk turda ve her aksaklıktan sonra uzun liste: arada çıkanların hiçbiri atlanmasın
        kisa = not self.ilk_tur and not self.ardisik_hata
        for deneme in (1, 2):
            try:
                return self.bot.oku(kisa)
            except OkumaHatasi as e:
                if e.ret or deneme == 2:
                    raise
                log(f"{e}, 20 sn sonra bir kez daha denenecek")
                time.sleep(20)
            except Exception as e:  # sitenin beklenmedik verisi botu çökertmesin
                traceback.print_exc()
                raise OkumaHatasi(f"beklenmeyen veri ({type(e).__name__})")

    def tur(self):
        self.reddedildi = False
        d, z = self.durum, simdi()
        try:
            ilanlar, toplam, en_yeni = self.oku()
        except OkumaHatasi as e:
            log(f"OKUNAMADI - {e}")
            if "okuma" not in d["sorunlar"] and e.govde:
                DEBUG.mkdir(exist_ok=True)
                (DEBUG / f"{self.bot.ad}_{z:%m%d_%H%M%S}.txt").write_text(e.govde[:200_000], encoding="utf-8")
            self.sorun("okuma", f"site okunamıyor: {e}")
            self.reddedildi = e.ret
            self.ardisik_hata += 1
        else:
            if self.ilk_tur:
                log(f"{toplam} kayıt okundu, {len(ilanlar)} tanesi 2. kademe. En yenileri:")
                for v in list(ilanlar.values())[:3]:
                    log(f"   • {v['baslik']} · {v.get('sehir', '')} {v['tarih']}")
            self.isle(ilanlar)
            self.ilk_tur, self.ardisik_hata = False, 0
            d["son_basari"] = damga()
            d["sorunlar"].pop("okuma", None)
            if en_yeni and z - en_yeni > timedelta(days=BAYAT_GUN):
                self.sorun("bayat", f"sitedeki en yeni duyuru {tarih_yazi(en_yeni)} tarihli, liste güncellenmiyor olabilir")
            else:
                d["sorunlar"].pop("bayat", None)
            if z - tarih_coz(d["son_ilan"]) > timedelta(days=SESSIZLIK_GUN):
                self.sorun("sessizlik", f"{SESSIZLIK_GUN} gündür hiç 2. kademe ilanı görmedim; "
                                        "site ilanları başka biçimde yayınlıyor olabilir")
            else:
                d["sorunlar"].pop("sessizlik", None)

        sinir = f"{z - timedelta(hours=24):%Y-%m-%dT%H}"
        d["okumalar"] = {s: v for s, v in d["okumalar"].items() if s > sinir}
        d["okumalar"].setdefault(f"{z:%Y-%m-%dT%H}", [0, 0])["okuma" in d["sorunlar"]] += 1
        self.sorun_kontrol()

    def onemli_durum(self):
        """Kaybolursa bildirim tekrarına yol açacak alanlar: değişince hemen repoya yazılır."""
        return json.dumps([sorted(self.durum["gorulen"]), self.durum["alarm"]])

    # ── nöbet ──
    def calis(self, tek_tur=False):
        baslangic, son_kayit, ara = time.monotonic(), time.monotonic(), 0
        kayitli, tur_no = self.onemli_durum(), 0
        while True:
            t0 = time.monotonic()
            tur_no += 1
            self.tur()
            durum_yaz(self.bot, self.durum)
            if self.onemli_durum() != kayitli or time.monotonic() - son_kayit >= KAYIT_SN:
                yeni = self.onemli_durum()
                if repoya_kaydet(self.bot):
                    kayitli, son_kayit = yeni, time.monotonic()
                    self.durum["sorunlar"].pop("hafıza", None)
                else:
                    self.sorun("hafıza", "bot hafızasını kaydedemiyor, aynı ilan tekrar tekrar bildirilebilir")
            self.bekci_kur()
            if tur_no % 15 == 1:
                log(f"Tur {tur_no}: {'okunamıyor' if self.ardisik_hata else 'nöbet sürüyor'}")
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


def main():
    for akis in (sys.stdout, sys.stderr):  # Windows konsolunda Türkçe karakter hatası olmasın
        akis.reconfigure(encoding="utf-8", errors="replace")
    secim = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(secim) != 1 or secim[0] not in BOTLAR:
        raise SystemExit("Kullanım: python pusu.py fitness|pilates [--tek-tur | --listele]")
    bot = BOTLAR[secim[0]]
    if "--listele" in sys.argv:
        ilanlar, toplam, _ = bot.oku(kisa=False)
        print(f"{bot.ad}: {toplam} kayıt okundu, {len(ilanlar)} tanesi 2. kademe")
        for v in ilanlar.values():
            print("-", bot.ozet(v).replace("\n", " · "), v["link"])
        return
    for ad in {"NTFY_KANAL", bot.kanal}:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", kanal(ad)):
            raise SystemExit(f"HATA: {ad} tanımlı değil ya da geçersiz (sadece harf, rakam, - ve _). "
                             "GitHub → Settings → Secrets and variables → Actions")
    p = Pusu(bot)
    try:
        p.calis(tek_tur="--tek-tur" in sys.argv)
    finally:
        durum_yaz(bot, p.durum)  # beklenmedik hatada bile gönderilmiş bildirimler tekrarlanmasın


if __name__ == "__main__":
    main()
