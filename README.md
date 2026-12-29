# Pusu Sistemi

2. kademe kurs ilanlarını dakikada bir kontrol edip ntfy ile telefona bildirir.

| Bot | Kaynak | Bildirdiği | Kanal (GitHub Secret) |
|---|---|---|---|
| `fitness` | tvgfbf.gov.tr duyuruları | Fitness/vücut geliştirme 2. kademe ilanları | `NTFY_KANAL` |
| `pilates` | tcf.gov.tr faaliyetleri | Pilates 2. kademe kursları | `NTFY_KANAL_PILATES` |

İki botun sorun mesajları da `NTFY_KANAL`'a gider: site 3 saatten uzun okunamazsa, bildirim ya da hafıza
kaydı çalışmıyorsa, 75 gün hiç ilan çıkmazsa veya bot 8 saatten uzun hiç çalışmazsa.

Actions listesindeki "cancelled" satırları normaldir: nöbet sürerken sırada bekleyen çalışmanın yerine yenisi geçer.

Deneme: `python pusu.py fitness --listele`
