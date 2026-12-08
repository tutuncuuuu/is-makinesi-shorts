"""
Is Makineleri Shorts Otomasyonu
-------------------------------
Her calistiginda 1 adet Turkce YouTube Shorts uretir ve Google Drive'daki
"Shorts_Kuyruk" klasorune koyar. Zapier bu klasoru izleyip videoyu YouTube'a yukler.

Adimlar:
 1) Gemini (ucretsiz katman) -> senaryo, baslik, aciklama, etiketler, arama kelimeleri
 2) edge-tts -> Turkce seslendirme + kelime zamanlari
 3) Kelime zamanlarindan ASS altyazi
 4) Pixabay (veya Pexels) API -> stok video klipleri
 5) FFmpeg -> 1080x1920 birlestirme + muzik + altyazi
 6) Google Drive'a yukleme (baslik = dosya adi, aciklama = dosya aciklamasi)
 7) gecmis.json guncellenir (tekrarlari onlemek icin)

Gerekli ortam degiskenleri (GitHub Secrets):
  GEMINI_API_KEY, PIXABAY_API_KEY (veya PEXELS_API_KEY),
  GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN
Istege bagli:
  GEMINI_MODEL (varsayilan: gemini-flash-latest), TTS_VOICE, DRIVE_KLASOR
  YUKLEME_YOK=1  -> Drive'a yuklemez, sadece cikti/ klasorune yazar (test icin)
"""

import asyncio
import datetime as dt
import glob
import json
import os
import random
import re
import subprocess
import sys
import time

import requests

KOK = os.path.dirname(os.path.abspath(__file__))
CIKTI = os.path.join(KOK, "cikti")
GECMIS = os.path.join(KOK, "gecmis.json")
MUZIK_KLASOR = os.path.join(KOK, "muzik")
FONT_KLASOR = os.path.join(KOK, "fontlar")

GENISLIK, YUKSEKLIK = 1080, 1920
MAKS_SURE = 58.0  # saniye

# Kanal cekirdegi (is makineleri) + izlenme potansiyeli yuksek komsu konular.
# Her konunun stok videoda karsiligi olan arama kelimeleri var.
KATEGORILER = [
    ("dev makineler ve rekorlar (dünyanın en büyük kamyonu, vinci, ekskavatörü)",
     "mining truck, giant excavator, crane, heavy machinery"),
    ("forklift ve depo dünyası", "forklift, warehouse forklift, pallet"),
    ("vinçler ve imkânsız görünen kaldırmalar", "crane, tower crane, construction crane"),
    ("mega inşaat projeleri (gökdelen, köprü, tünel)",
     "skyscraper construction, bridge construction, construction crane, tunnel"),
    ("madencilik devleri ve taş ocakları", "mining truck, quarry, excavator, dump truck"),
    ("ekskavatör ve operatör ustalığı", "excavator, digger, construction machine"),
    ("limanlar ve dev konteyner operasyonları",
     "container terminal, port crane, container ship, gantry crane"),
    ("manlift, telehandler ve yüksekte çalışma", "boom lift, scissor lift, construction machine"),
    ("iş makinesi karşılaştırmaları ve 'hangisi kazanır'",
     "bulldozer, excavator, crane, heavy machinery"),
    ("az bilinen mühendislik sırları", "heavy machinery, construction machine, hydraulic"),
    ("iş güvenliği: 1 saniyelik hata", "construction site, forklift, crane"),
    ("bu makine ne kadar? fiyatlar, yakıt ve maaşlar", "heavy equipment, excavator, mining truck"),
]

ICERIK_TIPLERI = [
    "şok edici rakam (ilk cümlede büyük bir sayı)",
    "'bunu bilmiyorsan...' tarzı merak boşluğu",
    "ilk 3'ü (geri sayım, en iyisi sonda)",
    "hangisi kazanır? (iki makine kapışması, sonuç sonda)",
    "herkesin yanlış bildiği şey",
    "nasıl mümkün? (imkânsız görünen bir işin sırrı)",
    "tahmin et: izleyiciye soru sor, cevabı sonda ver",
    "1 dakikada bir mesleğin/makinenin gizli dünyası",
]


def _kategori_sec(sayac):
    return KATEGORILER[sayac % len(KATEGORILER)]

def log(*a):
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}]", *a, flush=True)


def gecmis_oku():
    if os.path.exists(GECMIS):
        with open(GECMIS, encoding="utf-8") as f:
            return json.load(f)
    return {"basliklar": [], "klipler": [], "sayac": 0}


def gecmis_yaz(g):
    g["basliklar"] = g["basliklar"][-200:]
    g["klipler"] = g["klipler"][-600:]
    with open(GECMIS, "w", encoding="utf-8") as f:
        json.dump(g, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- 1) GEMINI
def _gemini_modelleri(anahtar):
    """Tercih edilenler once; sonra hesapta acik olan diger metin modelleri."""
    tercih = [os.environ.get("GEMINI_MODEL") or "", "gemini-flash-latest",
              "gemini-flash-lite-latest"]
    bulunan = []
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"key": anahtar, "pageSize": 200}, timeout=30)
        if r.ok:
            for m in r.json().get("models", []):
                ad = m.get("name", "").replace("models/", "")
                yontem = m.get("supportedGenerationMethods", [])
                if "generateContent" not in yontem:
                    continue
                if not re.search(r"flash|gemini-\d", ad):
                    continue
                if re.search(r"image|tts|audio|live|embed|vision|thinking-exp|robotics|"
                             r"computer|native", ad):
                    continue
                bulunan.append(ad)
    except Exception as e:  # noqa
        log(f"Model listesi alınamadı: {e}")
    # flash olanlar once, 'pro' en sona (ucretsiz kotasi dusuk)
    bulunan.sort(key=lambda a: (0 if "flash" in a and "lite" not in a else
                                1 if "lite" in a else 2, a))
    sonuc = []
    for m in tercih + bulunan:
        if m and m not in sonuc:
            sonuc.append(m)
    return sonuc[:8]


def senaryo_uret(gecmis):
    anahtar = _anahtar("GEMINI_API_KEY")
    sayac = gecmis.get("sayac", 0)
    kategori, onerilen_terimler = _kategori_sec(sayac)
    tip = ICERIK_TIPLERI[(sayac * 5 + sayac // len(KATEGORILER)) % len(ICERIK_TIPLERI)]
    eski = "\n".join("- " + b for b in gecmis["basliklar"][-60:]) or "(yok)"

    istem = f"""Sen milyonlarca izlenme alan Türkçe YouTube Shorts videoları yazan bir senaristsin.
Kanal: iş makineleri, ağır sanayi, dev projeler ve mühendislik. Hedef: izleyiciyi ilk 3
saniyede ekrana kilitlemek ve videoyu sonuna kadar (tercihen tekrar tekrar) izletmek.

Bu videonun konusu: {kategori}
Anlatım kalıbı: {tip}

Daha önce yapılan başlıklar (TEKRARLAMA, tamamen farklı bir açı ve bilgi bul):
{eski}

KANCA (en önemli kısım, 0-3 saniye):
- İlk cümle EN FAZLA 8 kelime. Şunlardan biri olsun: şok edici bir sayı, imkânsız görünen
  bir iddia, doğrudan izleyiciye meydan okuyan bir soru ya da yarım bırakılan bir merak.
- ASLA "Merhaba", "Bugün", "Bu videoda", "Biliyor muydunuz" ile başlama. Selam verme,
  kendini tanıtma. Doğrudan en çarpıcı bilgiyle gir.
- İyi kanca örnekleri: "Bu kamyonun tek lastiği bir ev fiyatında." /
  "Bu vinç devrilseydi koca bir mahalle yok olurdu." / "Operatörlerin yüzde doksanı bunu yanlış yapıyor."

AKIŞ (tutma süresi için):
- Seslendirme Türkçe, 70-90 kelime (yaklaşık 30-35 saniye). Kısa, vurucu cümleler;
  her cümle en fazla 12 kelime. Gereksiz giriş ve dolgu kelimesi yok.
- Kancadan hemen sonra bir merak boşluğu aç ("Ama asıl ilginç olan..." gibi) ve cevabı
  en sona sakla. Ortada 2-3 hızlı, somut, şaşırtıcı bilgi ver.
- Son cümle merakı kapatsın ve izleyiciye yoruma yazacağı kısa bir soru sorsun.
  "Abone ol", "beğen" deme.

DOĞRULUK:
- Sadece genel kabul görmüş bilgiler. Kesin bilmediğin sayılarda "yaklaşık",
  "bazı modellerde" de. Uydurma rekor, uydurma olay, uydurma marka bilgisi yok.
- İş güvenliğine aykırı tavsiye yok; kaza anlatırken ders çıkar, kimseyi suçlama.
- Emoji yok. Kısaltmaları açık yaz ("kilogram", "metre").

GÖRÜNTÜ ARAMA:
- search_terms: stok video sitesinde aranacak 4 adet İNGİLİZCE ifade, her biri 1-2 kelime.
  Bu konu için önerilenler: {onerilen_terimler}. Anlattığın şeye en çok benzeyen,
  stok sitelerde bol bulunan gerçek makine ve şantiye görüntülerini seç. İlk terim, kancada
  anlatılan şeyi en iyi gösteren terim olsun.

Sadece şu JSON'u döndür:
{{
 "hook_text": "ilk 3 saniyede ekranda büyük yazacak 2-5 kelimelik çarpıcı metin (kancanın özü)",
 "title": "en fazla 55 karakter, merak uyandıran ama yalan söylemeyen Türkçe başlık, sonunda #shorts",
 "description": "2 cümlelik Türkçe açıklama + alt satırda 5-8 ilgili hashtag",
 "tags": ["8-12 adet Türkçe etiket"],
 "narration": "seslendirilecek metnin tamamı",
 "search_terms": ["...", "...", "...", "..."]
}}"""

    modeller = _gemini_modelleri(anahtar)
    log(f"Denenecek Gemini modelleri: {', '.join(modeller)}")
    govde = {
        "contents": [{"parts": [{"text": istem}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "temperature": 0.9},
    }
    son_hata = None
    bitis = time.time() + 20 * 60  # en fazla 20 dakika dene
    tur = 0
    while time.time() < bitis:
        for model in modeller:
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent")
            try:
                r = requests.post(url, params={"key": anahtar}, json=govde, timeout=120)
                if r.status_code in (404, 400) and "not found" in r.text.lower():
                    log(f"Model yok, atlanıyor: {model}")
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    raise RuntimeError(f"{r.status_code}: {r.text[:160]}")
                r.raise_for_status()
                metin = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                veri = json.loads(metin)
                for k in ("title", "description", "tags", "narration", "search_terms"):
                    if not veri.get(k):
                        raise ValueError(f"JSON alanı eksik: {k}")
                veri.setdefault("hook_text", "")
                kelime = len(veri["narration"].split())
                log(f"Gemini ({model}) tamam: {veri['title']} [{kelime} kelime]")
                return veri, kategori
            except Exception as e:  # noqa
                son_hata = e
                log(f"Gemini hatası ({model}): {str(e)[:200]}")
                time.sleep(5)
        tur += 1
        bekle = min(240, 30 * (2 ** (tur - 1)))  # 30, 60, 120, 240, 240...
        if time.time() + bekle >= bitis:
            break
        log(f"Tüm modeller meşgul, {bekle} sn sonra tekrar denenecek (tur {tur})")
        time.sleep(bekle)
    raise SystemExit(f"Senaryo üretilemedi: {son_hata}")


# ---------------------------------------------------------------- 2) SES
async def _tts(metin, ses, mp3_yolu):
    import edge_tts
    try:
        com = edge_tts.Communicate(metin, ses, rate="+12%", boundary="WordBoundary")
    except TypeError:  # eski surumlerde boundary parametresi yok
        com = edge_tts.Communicate(metin, ses, rate="+12%")
    kelimeler = []
    with open(mp3_yolu, "wb") as f:
        async for parca in com.stream():
            if parca["type"] == "audio":
                f.write(parca["data"])
            elif parca["type"] == "WordBoundary":
                bas = parca["offset"] / 1e7
                kelimeler.append({"t": parca["text"], "bas": bas,
                                  "son": bas + parca["duration"] / 1e7})
    return kelimeler


def seslendir(metin, mp3_yolu):
    ses = os.environ.get("TTS_VOICE") or "tr-TR-AhmetNeural"
    for deneme in range(3):
        try:
            kelimeler = asyncio.run(_tts(metin, ses, mp3_yolu))
            if os.path.getsize(mp3_yolu) > 1000:
                log(f"Seslendirme tamam ({ses}), {len(kelimeler)} kelime zamanı")
                return kelimeler
        except Exception as e:  # noqa
            log(f"TTS hatası (deneme {deneme + 1}): {e}")
            time.sleep(10)
    raise SystemExit("Seslendirme üretilemedi")


def sure_olc(yol):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", yol], capture_output=True, text=True)
    return float(out.stdout.strip())


# ---------------------------------------------------------------- 3) ALTYAZI
def _ass_zaman(s):
    s = max(0.0, s)
    h = int(s // 3600); m = int(s % 3600 // 60); sn = s % 60
    return f"{h}:{m:02d}:{sn:05.2f}"


def _temizle(t):
    return t.replace("{", "").replace("}", "").replace("\\", "")


def altyazi_yaz(kelimeler, metin, toplam_sure, ass_yolu, kanca=""):
    # Kelime zamani gelmediyse metni sureye esit bolerek tahmini zaman uret
    if not kelimeler:
        parcalar = metin.split()
        adim = toplam_sure / max(1, len(parcalar))
        kelimeler = [{"t": w, "bas": i * adim, "son": (i + 1) * adim}
                     for i, w in enumerate(parcalar)]

    gruplar, grup = [], []
    for k in kelimeler:
        grup.append(k)
        nokta = re.search(r"[.!?,;:]$", k["t"])
        if len(grup) >= 3 or nokta:
            gruplar.append(grup); grup = []
    if grup:
        gruplar.append(grup)

    basliklar = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {GENISLIK}
PlayResY: {YUKSEKLIK}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Ana,DejaVu Sans,82,&H00FFFFFF,&H0000D7FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,3,2,60,60,560,1
Style: Kanca,DejaVu Sans,104,&H0000E1FF,&H0000E1FF,&H00000000,&HC8000000,-1,0,0,0,100,100,0,0,3,22,0,8,70,70,330,1
Style: Cagri,DejaVu Sans,62,&H00FFFFFF,&H00FFFFFF,&H001A1AE6,&H00000000,-1,0,0,0,100,100,0,0,3,18,0,8,70,70,340,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    satirlar = []
    kanca = _tr_upper(_temizle(kanca or "")).strip()
    if kanca:
        # Ilk 3 saniye: ekranin ustunde buyuk, "carparak" gelen kanca yazisi
        satirlar.append(
            f"Dialogue: 1,{_ass_zaman(0)},{_ass_zaman(min(3.0, toplam_sure))},Kanca,,0,0,0,,"
            "{\\fscx130\\fscy130\\t(0,180,\\fscx100\\fscy100)\\fad(0,200)}" + kanca)
    # Etkilesim cagrisi: kancadan hemen sonra kisa bir kez, videonun sonunda bir kez
    cagri = ("{\\fscx60\\fscy60\\t(0,200,\\fscx100\\fscy100)\\fad(0,250)}"
             "{\\fs80}ABONE OL\\N{\\fs54}BEĞEN • YORUM YAP")
    araliklar = []
    if toplam_sure > 12:
        araliklar.append((3.0, 5.5))
    if toplam_sure > 8:
        araliklar.append((max(6.0, toplam_sure - 3.0), toplam_sure))
    for c_bas, c_son in araliklar:
        satirlar.append(f"Dialogue: 2,{_ass_zaman(c_bas)},{_ass_zaman(c_son)},Cagri,,0,0,0,,"
                        + cagri)
    for i, g in enumerate(gruplar):
        bas = g[0]["bas"]
        son = gruplar[i + 1][0]["bas"] if i + 1 < len(gruplar) else g[-1]["son"] + 0.3
        son = min(son, toplam_sure)
        # O an soylenen kelime sari, digerleri beyaz (karaoke etkisi)
        for j, k in enumerate(g):
            k_bas = k["bas"]
            k_son = g[j + 1]["bas"] if j + 1 < len(g) else son
            parca = []
            for m, w in enumerate(g):
                kelime = _tr_upper(_temizle(w["t"]))
                if m == j:
                    parca.append("{\\c&H0000D7FF&}" + kelime + "{\\c&H00FFFFFF&}")
                else:
                    parca.append(kelime)
            satirlar.append(
                f"Dialogue: 0,{_ass_zaman(k_bas)},{_ass_zaman(k_son)},Ana,,0,0,0,,"
                + " ".join(parca))
    with open(ass_yolu, "w", encoding="utf-8") as f:
        f.write(basliklar + "\n".join(satirlar) + "\n")


def _tr_upper(s):
    return s.replace("i", "İ").replace("ı", "I").upper()


# ---------------------------------------------------------------- 4) STOK VIDEO
YEDEK_TERIMLER = ["forklift", "crane", "excavator", "construction machine",
                  "heavy machinery", "warehouse forklift", "bulldozer",
                  "construction crane", "backhoe", "heavy equipment"]


def _indir(url, yol):
    with requests.get(url, stream=True, timeout=120) as rr:
        rr.raise_for_status()
        with open(yol, "wb") as f:
            for c in rr.iter_content(1 << 20):
                f.write(c)


def klipleri_indir(terimler, gecmis, adet, klasor):
    if os.environ.get("PIXABAY_API_KEY"):
        return pixabay_indir(terimler, gecmis, adet, klasor)
    return pexels_indir(terimler, gecmis, adet, klasor)


def _anahtar(ad):
    a = os.environ.get(ad, "").strip().strip('"').strip("'")
    if a.lower().startswith("key="):
        a = a[4:]
    return a.strip()


# Tek basina bir is makinesini kesin gosteren etiketler
GUCLU_ETIKETLER = [
    "forklift", "fork lift", "forklift truck", "crane", "tower crane",
    "mobile crane", "excavator", "digger", "bulldozer", "backhoe",
    "backhoe loader", "wheel loader", "front loader", "telehandler",
    "boom lift", "scissor lift", "aerial work platform", "cherry picker",
    "construction machine", "construction machinery", "construction equipment",
    "heavy equipment", "heavy machinery", "earthmover", "dump truck",
    "road roller", "grader", "skid steer", "reach truck",
    "mining truck", "haul truck", "container terminal", "port crane",
    "gantry crane", "container ship", "container port", "skyscraper",
    "tunnel boring", "concrete mixer", "concrete pump", "drilling rig",
    "quarry", "bridge construction",
]
# Destekleyici ama tek basina yetmeyen etiketler
ZAYIF_ETIKETLER = [
    "construction", "construction site", "building site", "warehouse",
    "pallet", "hydraulic", "earthworks", "loader", "lifting", "mining",
    "port", "industrial", "industry", "heavy",
]
YASAK_ETIKETLER = [
    "bird", "birds", "animal", "heron", "origami", "paper", "toy", "lego",
    "cartoon", "animation", "animated", "game", "ai generated", "ai",
    "artificial intelligence", "3d", "render", "rendering", "cgi",
    "illustration", "futuristic", "robot", "space", "moon", "lunar", "mars",
    "planet", "sci-fi", "science fiction", "progress bar", "loading",
    "loading bar", "timer", "bar", "abstract", "background", "graphic",
    "motion graphics", "icon", "logo", "text", "infographic", "hologram",
    "fantasy", "drawing", "model", "miniature",
]
ANA_MAKINELER = ["forklift", "crane", "excavator", "bulldozer", "backhoe",
                 "telehandler", "boom lift", "scissor lift", "digger",
                 "wheel loader", "cherry picker", "mining truck", "dump truck",
                 "container", "skyscraper", "tunnel", "quarry", "bridge"]


def _kelime_var(metin, kelime):
    return re.search(r"\b" + re.escape(kelime) + r"s?\b", metin) is not None


def _ilgili_mi(etiketler, terim):
    """3: aranan makinenin kendisi, 2: baska bir is makinesi,
    1: sadece santiye/depo ortami, 0: alakasiz."""
    e = etiketler.lower()
    t = terim.lower()
    if any(_kelime_var(e, y) for y in YASAK_ETIKETLER):
        return 0
    for k in ANA_MAKINELER:
        if _kelime_var(t, k) and _kelime_var(e, k):
            return 3
    if any(_kelime_var(e, k) for k in GUCLU_ETIKETLER):
        return 2
    zayif = sum(_kelime_var(e, k) for k in ZAYIF_ETIKETLER)
    return 1 if zayif >= 2 else 0


def pixabay_indir(terimler, gecmis, adet, klasor):
    anahtar = _anahtar("PIXABAY_API_KEY")
    log(f"Pixabay anahtarı: {len(anahtar)} karakter, "
        f"tire {'var' if '-' in anahtar else 'YOK'}")
    kullanilan = set(gecmis.get("klipler", []))
    adaylar = []  # (puan, kullanildi_mi, terim_sirasi, video, terim)
    gorulen = set()
    for sira, terim in enumerate(list(terimler) + YEDEK_TERIMLER):
        try:
            r = requests.get("https://pixabay.com/api/videos/",
                             params={"key": anahtar, "q": terim[:100],
                                     "per_page": 50, "safesearch": "true"},
                             timeout=60)
            if r.status_code != 200:
                log(f"Pixabay cevabı {r.status_code}: {r.text[:200]}")
                continue
            videolar = r.json().get("hits", [])
        except Exception as e:  # noqa
            log(f"Pixabay arama hatası '{terim}': {e}")
            continue
        uygun = 0
        for v in videolar:
            if v["id"] in gorulen or v.get("duration", 0) < 4:
                continue
            dosya = v["videos"].get("medium") or {}
            if not dosya.get("url") or max(dosya.get("width", 0),
                                           dosya.get("height", 0)) < 1280:
                continue
            puan = _ilgili_mi(v.get("tags", ""), terim)
            if puan == 0:
                continue  # alakasiz video: alma
            gorulen.add(v["id"])
            adaylar.append((puan, f"pb_{v['id']}" in kullanilan, sira, v, terim))
            uygun += 1
        log(f"Pixabay '{terim}': {len(videolar)} sonuç, {uygun} ilgili")

    # Once ilgili + kullanilmamis + senaryonun kendi terimleri; dikey olanlar one
    adaylar.sort(key=lambda a: (-a[0], a[1], a[2],
                                0 if a[3]["videos"]["medium"]["height"]
                                >= a[3]["videos"]["medium"]["width"] else 1))
    guclu = [a for a in adaylar if a[0] >= 2]
    if len(guclu) >= 3:
        adaylar = guclu
        adet = min(adet, max(3, len(guclu)))
    else:
        log(f"Uyarı: sadece {len(guclu)} güçlü klip bulundu, ortam klipleri de kullanılacak")
    secilen = []
    terim_sayac = {}
    alinan = set()
    sirali = [(a, True) for a in adaylar] + [(a, False) for a in adaylar]
    for (puan, kullanildi, sira, v, terim), sinirli in sirali:
        if len(secilen) >= adet:
            break
        if v["id"] in alinan:
            continue
        if sinirli and terim_sayac.get(terim, 0) >= 3:
            continue
        alinan.add(v["id"])
        yol = os.path.join(klasor, f"klip_{len(secilen)}.mp4")
        try:
            _indir(v["videos"]["medium"]["url"], yol)
        except Exception as e:  # noqa
            log(f"İndirme hatası: {e}")
            continue
        secilen.append(yol)
        terim_sayac[terim] = terim_sayac.get(terim, 0) + 1
        gecmis.setdefault("klipler", []).append(f"pb_{v['id']}")
        log(f"Klip: '{terim}' -> pixabay {v['id']} (puan {puan}"
            f"{', tekrar' if kullanildi else ''}) etiketler: {v.get('tags', '')[:80]}")
    if len(secilen) < 2:
        raise SystemExit("Yeterli ilgili stok video bulunamadı")
    return secilen


def pexels_indir(terimler, gecmis, adet, klasor):
    anahtar = os.environ["PEXELS_API_KEY"]
    kullanilan = set(gecmis.get("klipler", []))
    secilen = []
    for terim in list(terimler) + YEDEK_TERIMLER:
        if len(secilen) >= adet:
            break
        try:
            r = requests.get("https://api.pexels.com/videos/search",
                             headers={"Authorization": anahtar},
                             params={"query": terim, "orientation": "portrait",
                                     "per_page": 20, "size": "medium"},
                             timeout=60)
            r.raise_for_status()
            videolar = r.json().get("videos", [])
        except Exception as e:  # noqa
            log(f"Pexels arama hatası '{terim}': {e}")
            continue
        random.shuffle(videolar)
        alinan_bu_terim = 0
        for v in videolar:
            if len(secilen) >= adet or alinan_bu_terim >= 2:
                break
            if v["id"] in kullanilan or v.get("duration", 0) < 4:
                continue
            dosyalar = [d for d in v.get("video_files", [])
                        if d.get("file_type") == "video/mp4" and d.get("height")
                        and d["height"] >= d.get("width", 0) and d["height"] >= 1280]
            if not dosyalar:
                continue
            d = min(dosyalar, key=lambda x: x["height"])  # gereksiz buyuk indirme yapma
            yol = os.path.join(klasor, f"klip_{len(secilen)}.mp4")
            try:
                with requests.get(d["link"], stream=True, timeout=120) as rr:
                    rr.raise_for_status()
                    with open(yol, "wb") as f:
                        for c in rr.iter_content(1 << 20):
                            f.write(c)
            except Exception as e:  # noqa
                log(f"İndirme hatası: {e}")
                continue
            secilen.append(yol)
            kullanilan.add(v["id"])
            gecmis.setdefault("klipler", []).append(v["id"])
            alinan_bu_terim += 1
            log(f"Klip: '{terim}' -> pexels {v['id']}")
    if len(secilen) < 2:
        raise SystemExit("Yeterli stok video bulunamadı")
    return secilen


# ---------------------------------------------------------------- 5) FFMPEG
def ffmpeg(*args):
    komut = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    sonuc = subprocess.run(komut, capture_output=True, text=True)
    if sonuc.returncode != 0:
        raise RuntimeError("ffmpeg hatası:\n" + sonuc.stderr[-2000:])


def video_birlestir(klipler, ses_yolu, ass_yolu, cikti_yolu, klasor):
    ses_suresi = min(sure_olc(ses_yolu), MAKS_SURE - 0.5)
    toplam = ses_suresi + 0.5

    # Hizli kurgu: ilk kesme 1.8 sn (kanca), sonra 2.2-3.0 sn'de bir goruntu degisir.
    # Az klip varsa ayni klibin farkli anlari kullanilir.
    kaynak_sureler = [max(0.5, sure_olc(k)) for k in klipler]
    sureler = [1.8]
    while sum(sureler) < toplam:
        sureler.append(random.choice([2.2, 2.5, 2.8, 3.0]))
    sureler[-1] -= sum(sureler) - toplam
    if sureler[-1] < 0.8 and len(sureler) > 1:
        sureler[-2] += sureler.pop()

    hazir = []
    for i, parca_sure in enumerate(sureler):
        n = i % len(klipler)
        k, kaynak_sure = klipler[n], kaynak_sureler[n]
        tur = i // len(klipler)
        bos = max(0.0, kaynak_sure - parca_sure)
        oran = 0.4 if i == 0 else (tur * 0.37 + 0.1) % 1.0  # ilk kesme: aksiyonun ortasi
        baslangic = bos * oran if bos > 0 else 0.0
        hedef = os.path.join(klasor, f"parca_{i}.mp4")
        kare = max(1, int(parca_sure * 30))
        if i == 0:      # kanca: hizli ice dogru itme
            z = f"1.0+0.20*on/{kare}"
        elif i % 2:     # yavas ice itme
            z = f"1.0+0.08*on/{kare}"
        else:           # yavas disa cekme
            z = f"1.08-0.08*on/{kare}"
        filtre = (f"scale={int(GENISLIK * 1.5)}:{int(YUKSEKLIK * 1.5)}"
                  f":force_original_aspect_ratio=increase,"
                  f"crop={int(GENISLIK * 1.5)}:{int(YUKSEKLIK * 1.5)},fps=30,"
                  f"zoompan=z='{z}':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                  f":s={GENISLIK}x{YUKSEKLIK}:fps=30,setsar=1,format=yuv420p")
        giris = ["-ss", f"{baslangic:.2f}", "-i", k]
        if kaynak_sure < parca_sure:  # kisa klibi dongule
            giris = ["-stream_loop", "-1", "-i", k]
        ffmpeg(*giris, "-t", f"{parca_sure:.3f}", "-vf", filtre, "-an",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", hedef)
        hazir.append(hedef)
    log(f"Kurgu: {len(hazir)} kesme, {len(klipler)} farklı klip")

    liste = os.path.join(klasor, "liste.txt")
    with open(liste, "w") as f:
        for h in hazir:
            f.write(f"file '{h}'\n")
    birlesik = os.path.join(klasor, "birlesik.mp4")
    ffmpeg("-f", "concat", "-safe", "0", "-i", liste, "-c", "copy", birlesik)

    ass_kacisli = ass_yolu.replace("\\", "/").replace(":", "\\:")
    font_opt = f":fontsdir={FONT_KLASOR}" if os.path.isdir(FONT_KLASOR) else ""
    vf = f"[0:v]subtitles='{ass_kacisli}'{font_opt}[v]"

    # Acilis efekti: ilk karede derin bir "darbe" + hava sesi (dikkat ceker)
    efekt = os.path.join(klasor, "efekt.wav")
    ffmpeg("-f", "lavfi", "-i",
           "aevalsrc='0.9*sin(2*PI*(38+140*exp(-22*t))*t)*exp(-5*t)"
           "+0.35*(random(0)*2-1)*exp(-9*t)':s=44100:d=0.9",
           "-af", "lowpass=f=7000", efekt)

    muzikler = glob.glob(os.path.join(MUZIK_KLASOR, "*.mp3"))
    if muzikler:
        muzik = random.choice(muzikler)
        log(f"Müzik: {os.path.basename(muzik)}")
        muzik_giris = ["-stream_loop", "-1", "-i", muzik]
        muzik_ses = 0.13
    else:
        # Muzik yoksa telifsiz, kodla uretilen enerjik bir ritim (128 BPM)
        muzik = os.path.join(klasor, "ritim.wav")
        b_ = 60 / 128
        ifade = (f"0.9*sin(2*PI*(45+90*exp(-35*mod(t,{b_})))*t)*exp(-9*mod(t,{b_}))"
                 f"+0.10*(random(0)*2-1)*exp(-45*mod(t+{b_ / 2},{b_}))"
                 f"+0.22*sin(2*PI*55*t)*(0.5+0.5*sin(2*PI*t/({b_}*4)))")
        ffmpeg("-f", "lavfi", "-i", f"aevalsrc='{ifade}':s=44100:d={toplam + 1:.2f}",
               "-af", "lowpass=f=9000", muzik)
        log("muzik/ klasöründe mp3 yok, kodla üretilen ritim kullanıldı")
        muzik_giris = ["-i", muzik]
        muzik_ses = 0.22

    filtre = (vf + ";[1:a]aresample=44100,volume=1.0,apad[s];"
              f"[2:a]aresample=44100,volume={muzik_ses},"
              f"afade=t=out:st={max(0, toplam - 1.5):.2f}:d=1.5[m];"
              "[3:a]aresample=44100,volume=0.8[e];"
              "[s][m][e]amix=inputs=3:duration=longest:dropout_transition=0:normalize=0,"
              "alimiter=limit=0.95[a]")
    ffmpeg("-i", birlesik, "-i", ses_yolu, *muzik_giris, "-i", efekt,
           "-filter_complex", filtre, "-map", "[v]", "-map", "[a]",
           "-t", f"{toplam:.3f}", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "23", "-maxrate", "6M", "-bufsize", "12M",
           "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
           "-movflags", "+faststart", cikti_yolu)
    log(f"Video hazır: {cikti_yolu} ({os.path.getsize(cikti_yolu) / 1e6:.1f} MB, "
        f"{sure_olc(cikti_yolu):.1f} sn)")


# ---------------------------------------------------------------- 6) DRIVE
def drive_token():
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GDRIVE_CLIENT_ID"],
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"],
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"],
        "grant_type": "refresh_token"}, timeout=60)
    if r.status_code != 200:
        raise SystemExit(f"Drive token alınamadı: {r.text}")
    return r.json()["access_token"]


def drive_klasor(token, ad):
    h = {"Authorization": f"Bearer {token}"}
    q = (f"name='{ad}' and mimeType='application/vnd.google-apps.folder' "
         "and trashed=false")
    r = requests.get("https://www.googleapis.com/drive/v3/files", headers=h,
                     params={"q": q, "fields": "files(id,name)"}, timeout=60)
    r.raise_for_status()
    if r.json()["files"]:
        return r.json()["files"][0]["id"]
    r = requests.post("https://www.googleapis.com/drive/v3/files", headers=h,
                      json={"name": ad, "mimeType": "application/vnd.google-apps.folder"},
                      timeout=60)
    r.raise_for_status()
    log(f"Drive klasörü oluşturuldu: {ad}")
    return r.json()["id"]


def drive_yukle(video_yolu, baslik, aciklama):
    token = drive_token()
    klasor = drive_klasor(token, os.environ.get("DRIVE_KLASOR") or "Shorts_Kuyruk")
    h = {"Authorization": f"Bearer {token}"}
    meta = {"name": baslik, "parents": [klasor], "description": aciklama,
            "mimeType": "video/mp4"}
    r = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
        headers={**h, "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4"},
        data=json.dumps(meta), timeout=60)
    r.raise_for_status()
    oturum = r.headers["Location"]
    with open(video_yolu, "rb") as f:
        r = requests.put(oturum, headers={"Content-Type": "video/mp4"}, data=f,
                         timeout=600)
    r.raise_for_status()
    log(f"Drive'a yüklendi: {r.json().get('id')}")
    drive_temizle(token, klasor)


def drive_temizle(token, klasor, gun=5):
    """Zapier'in zaten yukledigi eski videolari silip Drive'i bos tutar."""
    h = {"Authorization": f"Bearer {token}"}
    sinir = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=gun)).strftime("%Y-%m-%dT%H:%M:%S")
    q = f"'{klasor}' in parents and createdTime < '{sinir}' and trashed=false"
    r = requests.get("https://www.googleapis.com/drive/v3/files", headers=h,
                     params={"q": q, "fields": "files(id,name)"}, timeout=60)
    if r.ok:
        for f in r.json().get("files", []):
            requests.delete(f"https://www.googleapis.com/drive/v3/files/{f['id']}",
                            headers=h, timeout=60)
            log(f"Eski dosya silindi: {f['name']}")


# ---------------------------------------------------------------- ANA AKIS
def guvenli_baslik(b):
    b = re.sub(r"[\r\n\t<>]", " ", b).strip()
    return b[:95]


def main():
    os.makedirs(CIKTI, exist_ok=True)
    gecmis = gecmis_oku()
    zaman = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M")
    calisma = os.path.join(CIKTI, zaman)
    os.makedirs(calisma, exist_ok=True)

    veri, kategori = senaryo_uret(gecmis)
    baslik = guvenli_baslik(veri["title"])
    if "#shorts" not in baslik.lower() and len(baslik) < 85:
        baslik += " #shorts"
    etiketler = " ".join("#" + re.sub(r"\s+", "", t) for t in veri["tags"][:8])
    aciklama = (veri["description"].strip() + "\n\n" + etiketler +
                "\n\nSeslendirme ve metin yapay zekâ ile hazırlanmıştır. "
                "Görüntüler: " + ("Pixabay" if os.environ.get("PIXABAY_API_KEY") else "Pexels") + ". Makine kullanımında daima üretici kılavuzuna "
                "ve yetkili eğitime uyun.")[:4900]

    ses = os.path.join(calisma, "ses.mp3")
    kelimeler = seslendir(veri["narration"], ses)
    sure = min(sure_olc(ses), MAKS_SURE - 0.5)
    adet = 8

    ass = os.path.join(calisma, "altyazi.ass")
    altyazi_yaz(kelimeler, veri["narration"], sure + 0.5, ass, veri.get("hook_text", ""))

    klipler = klipleri_indir(veri["search_terms"], gecmis, adet, calisma)
    video = os.path.join(calisma, "video.mp4")
    video_birlestir(klipler, ses, ass, video, calisma)

    with open(os.path.join(calisma, "bilgi.json"), "w", encoding="utf-8") as f:
        json.dump({"baslik": baslik, "aciklama": aciklama, "kategori": kategori,
                   **veri}, f, ensure_ascii=False, indent=1)

    if os.environ.get("YUKLEME_YOK") != "1":
        drive_yukle(video, baslik, aciklama)

    gecmis["basliklar"].append(baslik)
    gecmis["sayac"] = gecmis.get("sayac", 0) + 1
    gecmis_yaz(gecmis)
    log("BİTTİ")


if __name__ == "__main__":
    main()
