"""
Psikoloji Gerçekleri - Otomatik YouTube Shorts
----------------------------------------------
Her çalıştığında 1 adet Türkçe Short üretir ve Google Drive'daki
"Shorts_Kuyruk" klasörüne koyar. Zapier oradan YouTube'a yükler.

ÖNCE GÖRÜNTÜ, SONRA SENARYO:
 1) Gemini bir psikoloji konusu ve görüntü arama kelimeleri seçer
 2) Pixabay'den 12-16 aday video bulunur
 3) Gemini aday videoların karelerine BAKARAK senaryoyu sahne sahne yazar
    ve her cümle için o cümleye uyan videoyu kendisi seçer
 4) edge-tts Türkçe seslendirme + kelime kelime altyazı
 5) Her cümle seslendirilirken Gemini'nin seçtiği video gösterilir
 6) Google Drive'a yükleme, gecmis.json güncelleme

Gerekli GitHub Secrets:
  GEMINI_API_KEY, PIXABAY_API_KEY,
  GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN
İsteğe bağlı: GEMINI_MODEL, TTS_VOICE, DRIVE_KLASOR, YUKLEME_YOK=1 (test)
"""

import asyncio
import base64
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

# MOD=short (varsayilan, dikey Shorts) veya MOD=uzun (yatay, 6-8 dk haftalik video)
MOD = (os.environ.get("MOD") or "short").strip().lower()
UZUN = MOD == "uzun"
if UZUN:
    GENISLIK, YUKSEKLIK = 1280, 720   # 720p: Zapier'in 3 dk yukleme sinirina sigsin
    MAKS_SURE = 9 * 60.0
    STILLER = {
        "Ana": "DejaVu Sans,46,&H00FFFFFF,&H0000D7FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,1,2,40,40,38,1",
        "Kanca": "DejaVu Sans,62,&H0000E1FF,&H0000E1FF,&H00000000,&HC8000000,-1,0,0,0,100,100,0,0,3,12,0,8,40,40,40,1",
        "Cagri": "DejaVu Sans,34,&H00FFFFFF,&H00FFFFFF,&H001A1AE6,&H00000000,-1,0,0,0,100,100,0,0,3,10,0,9,30,30,30,1",
    }
else:
    GENISLIK, YUKSEKLIK = 1080, 1920
    MAKS_SURE = 58.0
    STILLER = {
        "Ana": "DejaVu Sans,82,&H00FFFFFF,&H0000D7FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,3,2,60,60,560,1",
        "Kanca": "DejaVu Sans,104,&H0000E1FF,&H0000E1FF,&H00000000,&HC8000000,-1,0,0,0,100,100,0,0,3,22,0,8,70,70,330,1",
        "Cagri": "DejaVu Sans,62,&H00FFFFFF,&H00FFFFFF,&H001A1AE6,&H00000000,-1,0,0,0,100,100,0,0,3,18,0,8,70,70,340,1",
    }

# Psikoloji alt konuları (sırayla dönülür, her biri farklı izleyici merakına hitap eder)
KONULAR = [
    "beden dili ve insanların farkında olmadan verdiği sinyaller",
    "ilişkiler ve çekim psikolojisi",
    "beynin bizi kandırdığı anlar (bilişsel yanılgılar)",
    "sosyal psikoloji: kalabalık içinde insanlar neden farklı davranır",
    "alışkanlıklar ve irade",
    "hafıza ve unutma",
    "uyku, rüyalar ve beyin",
    "duygular: öfke, kıskançlık, utanç neden oluşur",
    "karar verme ve ikna psikolojisi",
    "özgüven ve sosyal kaygı",
    "kişilik ipuçları: küçük davranışlar ne anlatır",
    "manipülasyonu fark etmek ve kendini korumak",
]

ICERIK_TIPLERI = [
    "şaşırtıcı bir psikolojik gerçek",
    "'bunu yapan biri...' kalıbıyla davranış ipucu",
    "herkesin yaptığı ama farkında olmadığı şey",
    "3 işaret (en güçlüsü sonda)",
    "izleyiciye kendini test ettiren soru",
    "bir deneyin şaşırtıcı sonucu",
]

YASAK_ETIKETLER = [
    "ai generated", "ai", "artificial intelligence", "3d", "render", "rendering",
    "cgi", "animation", "animated", "cartoon", "illustration", "motion graphics",
    "graphic", "logo", "icon", "text", "infographic", "vector", "clipart",
    "progress bar", "loading", "timer", "green screen", "chroma key",
    "blood", "weapon", "gun", "nude", "lingerie", "bikini",
]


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
Style: Ana,{STILLER['Ana']}
Style: Kanca,{STILLER['Kanca']}
Style: Cagri,{STILLER['Cagri']}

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
             + ("{\\fs40}ABONE OL\\N{\\fs26}BEĞEN • YORUM YAP" if UZUN else
                "{\\fs80}ABONE OL\\N{\\fs54}BEĞEN • YORUM YAP"))
    araliklar = []
    if UZUN:  # uzun videoda girisin sonunda ve en sonda
        araliklar = [(20.0, 25.0), (max(30.0, toplam_sure - 6.0), toplam_sure)]
    else:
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


def _indir(url, yol):
    with requests.get(url, stream=True, timeout=120) as rr:
        rr.raise_for_status()
        with open(yol, "wb") as f:
            for c in rr.iter_content(1 << 20):
                f.write(c)


def _anahtar(ad):
    a = os.environ.get(ad, "").strip().strip('"').strip("'")
    if a.lower().startswith("key="):
        a = a[4:]
    return a.strip()


def _kelime_var(metin, kelime):
    return re.search(r"\b" + re.escape(kelime) + r"s?\b", metin) is not None


def ffmpeg(*args):
    komut = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    sonuc = subprocess.run(komut, capture_output=True, text=True)
    if sonuc.returncode != 0:
        raise RuntimeError("ffmpeg hatası:\n" + sonuc.stderr[-2000:])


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


def guvenli_baslik(b):
    b = re.sub(r"[\r\n\t<>]", " ", b).strip()
    return b[:95]

# ---------------------------------------------------------------- GEMINI
def gemini_json(parcalar, zorunlu, etiket="Gemini"):
    """Gemini'ye istek atar, JSON döndürür. Meşgulse modeller arasında
    dolaşarak 20 dakikaya kadar tekrar dener."""
    anahtar = _anahtar("GEMINI_API_KEY")
    modeller = _gemini_modelleri(anahtar)
    govde = {"contents": [{"parts": parcalar}],
             "generationConfig": {"responseMimeType": "application/json",
                                  "temperature": 0.9}}
    son_hata, tur = None, 0
    bitis = time.time() + 20 * 60
    while time.time() < bitis:
        for model in modeller:
            url = ("https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent")
            try:
                r = requests.post(url, params={"key": anahtar}, json=govde, timeout=180)
                if r.status_code in (400, 404) and "not found" in r.text.lower():
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    raise RuntimeError(f"{r.status_code}: {r.text[:160]}")
                r.raise_for_status()
                metin = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                veri = json.loads(metin)
                for k in zorunlu:
                    if not veri.get(k):
                        raise ValueError(f"JSON alanı eksik: {k}")
                log(f"{etiket}: {model} tamam")
                return veri
            except Exception as e:  # noqa
                son_hata = e
                log(f"{etiket} hatası ({model}): {str(e)[:200]}")
                time.sleep(5)
        tur += 1
        bekle = min(240, 30 * (2 ** (tur - 1)))
        if time.time() + bekle >= bitis:
            break
        log(f"Tüm modeller meşgul, {bekle} sn sonra tekrar (tur {tur})")
        time.sleep(bekle)
    raise SystemExit(f"{etiket} başarısız: {son_hata}")


def konu_sec(gecmis):
    sayac = gecmis.get("sayac", 0)
    konu = KONULAR[sayac % len(KONULAR)]
    tip = ICERIK_TIPLERI[(sayac * 5 + sayac // len(KONULAR)) % len(ICERIK_TIPLERI)]
    eski = "\n".join("- " + b for b in gecmis.get("basliklar", [])[-80:]) or "(yok)"
    istem = f"""Türkçe bir YouTube Shorts kanalı için PSİKOLOJİ GERÇEKLERİ videosu planlıyorsun.
Alan: {konu}
Anlatım kalıbı: {tip}

Daha önce yapılan başlıklar (aynı fikri TEKRARLAMA):
{eski}

Bilimsel olarak genel kabul görmüş, iyi bilinen bir psikolojik olgu seç (ör. bilinen bir
deney, yaygın bir bilişsel yanılgı, iyi belgelenmiş bir davranış örüntüsü). Uydurma
istatistik, burç/numeroloji, sözde bilim, teşhis koyma, ilaç/tedavi önerisi YOK.

Sonra bu fikri anlatırken ekranda gösterilebilecek, stok video sitesinde BOL bulunan
6 adet İngilizce arama ifadesi yaz (1-3 kelime, gerçek insan görüntüleri):
örn. "woman thinking", "couple talking", "man walking city", "crowd street",
"person phone night", "friends laughing", "sad woman window".

Sadece şu JSON'u döndür:
{{"fikir": "videonun anlatacağı psikolojik gerçek, 1-2 cümle Türkçe",
  "search_terms": ["...", "...", "...", "...", "...", "..."]}}"""
    veri = gemini_json([{"text": istem}], ["fikir", "search_terms"], "Konu seçimi")
    log(f"Fikir: {veri['fikir']}")
    return veri, konu, tip


# ---------------------------------------------------------------- PIXABAY ADAYLARI
def pixabay_adaylar(terimler, gecmis, hedef=16, terim_basi=3):
    anahtar = _anahtar("PIXABAY_API_KEY")
    kullanilan = set(gecmis.get("klipler", []))
    adaylar, gorulen = [], set()
    for terim in terimler[:12]:
        try:
            r = requests.get("https://pixabay.com/api/videos/",
                             params={"key": anahtar, "q": terim[:100], "per_page": 30,
                                     "safesearch": "true"}, timeout=60)
            if r.status_code != 200:
                log(f"Pixabay cevabı {r.status_code}: {r.text[:200]}")
                continue
            sonuc = r.json().get("hits", [])
        except Exception as e:  # noqa
            log(f"Pixabay hatası '{terim}': {e}")
            continue
        random.shuffle(sonuc)
        alinan = 0
        for v in sonuc:
            kimlik = f"pb_{v['id']}"
            if kimlik in gorulen or v.get("duration", 0) < 4:
                continue
            etiket = v.get("tags", "").lower()
            if any(_kelime_var(etiket, y) for y in YASAK_ETIKETLER):
                continue
            dosya = v["videos"].get("medium") or {}
            kucuk = (dosya.get("thumbnail")
                     or (v["videos"].get("small") or {}).get("thumbnail")
                     or (f"https://i.vimeocdn.com/video/{v['picture_id']}_640x360.jpg"
                         if v.get("picture_id") else None))
            if not dosya.get("url"):
                continue
            if max(dosya.get("width", 0), dosya.get("height", 0)) < 1280:
                continue
            gorulen.add(kimlik)
            adaylar.append({"kimlik": kimlik, "url": dosya["url"], "kucuk": kucuk,
                            "etiket": etiket, "terim": terim,
                            "dikey": dosya.get("height", 0) >= dosya.get("width", 1),
                            "eski": kimlik in kullanilan})
            alinan += 1
            if alinan >= terim_basi:
                break
        log(f"Pixabay '{terim}': {len(sonuc)} sonuç, {alinan} aday")
    # yeni (kullanilmamis) ve dikey olanlar once
    adaylar.sort(key=lambda a: (a["eski"], a["dikey"] if UZUN else not a["dikey"]))
    return adaylar[:hedef]


def _kucuk_resim(url):
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        if len(r.content) > 400_000:
            return None
        tur = "image/png" if url.lower().endswith(".png") else "image/jpeg"
        return {"inline_data": {"mime_type": tur,
                                "data": base64.b64encode(r.content).decode()}}
    except Exception as e:  # noqa
        log(f"Küçük resim alınamadı: {e}")
        return None


# ---------------------------------------------------------------- SENARYO (GÖRÜNTÜYE BAKARAK)
def senaryo_yaz(plan, konu, tip, adaylar):
    parcalar = [{"text": f"""Sen milyonlarca izlenen Türkçe PSİKOLOJİ GERÇEKLERİ Shorts videoları yazan bir senaristsin.

Videonun fikri: {plan['fikir']}
Alan: {konu}
Anlatım kalıbı: {tip}

Aşağıda numaralı stok video kareleri var. Senaryoyu SAHNE SAHNE yaz ve her sahne için
o cümleyi EN İYİ gösteren karenin numarasını seç. Görüntüde ne varsa cümle ona uygun olsun:
görüntüde yalnız bir kadın varsa "bir çift" deme; kalabalık yoksa "kalabalık" deme.
Uygun kare yoksa cümleyi eldeki görüntülere uyacak şekilde değiştir.
Art arda iki sahnede aynı kareyi kullanma.

KANCA: 1. sahne EN FAZLA 8 kelime; şaşırtıcı bir gerçek, izleyiciye doğrudan bir soru ya da
"Biri bunu yapıyorsa..." gibi merak boşluğu. "Merhaba", "Bugün", "Bu videoda" YASAK.

AKIŞ: Toplam 70-90 kelime, 7-10 sahne, her sahne tek kısa cümle (en fazla 12 kelime).
Kancadan sonra merak aç, cevabı sona sakla. Son sahne izleyiciye yoruma yazacağı kısa
bir soru sorsun. "Abone ol", "beğen" deme.

DOĞRULUK: Sadece genel kabul görmüş bilgiler. Kesin olmayan rakamı "araştırmalara göre
çoğu insan" gibi ölçülü ifade et. Teşhis koyma, tedavi önerme, kimseyi damgalama.
Emoji yok. Kısaltmaları açık yaz.

Sadece şu JSON'u döndür:
{{"hook_text": "ilk 3 saniyede ekranda büyük yazacak 2-5 kelime",
  "title": "en fazla 55 karakter, merak uyandıran ama dürüst başlık, sonunda #shorts",
  "description": "2 cümle Türkçe açıklama + alt satırda 5-8 hashtag",
  "tags": ["8-12 Türkçe etiket"],
  "scenes": [{{"text": "sahne cümlesi", "clip": 0}}, ...]}}

KARELER:"""}]
    gecerli = []
    for a in adaylar:
        resim = _kucuk_resim(a["kucuk"]) if a.get("kucuk") else None
        if resim:
            parcalar.append({"text": f"Kare {len(gecerli)}:"})
            parcalar.append(resim)
        else:  # resim yoksa videoyu etiketleriyle tarif et
            parcalar.append({"text": f"Kare {len(gecerli)}: (resim yok) videonun "
                                     f"etiketleri: {a['etiket'][:120]}"})
        gecerli.append(a)
    if len(gecerli) < 4:
        raise SystemExit("Yeterli aday görüntü yok")
    log(f"Gemini'ye {len(gecerli)} kare gönderiliyor")
    veri = gemini_json(parcalar, ["title", "description", "tags", "scenes"], "Senaryo")
    sahneler = []
    for s in veri["scenes"]:
        metin = str(s.get("text", "")).strip()
        try:
            no = int(s.get("clip", 0))
        except (TypeError, ValueError):
            no = 0
        if metin:
            sahneler.append({"text": metin, "aday": gecerli[no % len(gecerli)]})
    if len(sahneler) < 3:
        raise SystemExit("Senaryo sahneleri eksik")
    veri["sahneler"] = sahneler
    veri["narration"] = " ".join(s["text"] for s in sahneler)
    veri.setdefault("hook_text", "")
    log(f"Senaryo: {veri['title']} [{len(sahneler)} sahne, "
        f"{len(veri['narration'].split())} kelime]")
    for i, s in enumerate(sahneler):
        log(f"  {i + 1}. [{s['aday']['kimlik']} | {s['aday']['terim']}] {s['text']}")
    return veri


# ---------------------------------------------------------------- ZAMANLAMA
def sahneleri_zamanla(sahneler, kelimeler, toplam):
    """Her sahnenin ekranda kalacağı süreyi seslendirmedeki kelime zamanlarından bulur."""
    sayilar = [len(s["text"].split()) for s in sahneler]
    baslangiclar, idx = [], 0
    if kelimeler and abs(len(kelimeler) - sum(sayilar)) <= max(3, sum(sayilar) // 10):
        for n in sayilar:
            j = min(idx, len(kelimeler) - 1)
            baslangiclar.append(kelimeler[j]["bas"])
            idx += n
    else:  # kelime zamanı uyuşmazsa kelime sayısına orantılı böl
        t = 0.0
        for n in sayilar:
            baslangiclar.append(t)
            t += toplam * n / max(1, sum(sayilar))
    baslangiclar[0] = 0.0
    sureler = []
    for i, b in enumerate(baslangiclar):
        son = baslangiclar[i + 1] if i + 1 < len(baslangiclar) else toplam
        sureler.append(max(0.6, son - b))
    fark = toplam - sum(sureler)
    sureler[-1] = max(0.6, sureler[-1] + fark)
    return sureler


# ---------------------------------------------------------------- KURGU
def video_kur(sahneler, sureler, ses_yolu, ass_yolu, cikti_yolu, klasor):
    toplam = sum(sureler)
    indirilen = {}
    for s in sahneler:
        k = s["aday"]["kimlik"]
        if k not in indirilen:
            yol = os.path.join(klasor, f"{k}.mp4")
            _indir(s["aday"]["url"], yol)
            indirilen[k] = (yol, max(0.5, sure_olc(yol)))

    # Uzun sahneler ayni klibin iki farkli anina bolunur (tempo icin)
    parcalar = []
    for i, (s, d) in enumerate(zip(sahneler, sureler)):
        yol, ksure = indirilen[s["aday"]["kimlik"]]
        if d > (6.5 if UZUN else 3.4):
            parcalar += [(yol, ksure, d / 2, i, 0), (yol, ksure, d / 2, i, 1)]
        else:
            parcalar.append((yol, ksure, d, i, 0))

    hazir = []
    for n, (yol, ksure, d, sahne_no, alt) in enumerate(parcalar):
        bos = max(0.0, ksure - d)
        oran = (0.25 + 0.45 * alt + 0.13 * sahne_no) % 1.0
        bas = bos * oran
        kare = max(1, int(d * 30))
        if n == 0:
            z = f"1.0+0.18*on/{kare}"
        elif n % 2:
            z = f"1.0+0.07*on/{kare}"
        else:
            z = f"1.07-0.07*on/{kare}"
        if UZUN:  # uzun videoda hizli islem: sade olcekleme
            filtre = (f"scale={GENISLIK}:{YUKSEKLIK}:force_original_aspect_ratio=increase,"
                      f"crop={GENISLIK}:{YUKSEKLIK},fps=30,setsar=1,format=yuv420p")
        else:
            filtre = (f"scale={int(GENISLIK * 1.5)}:{int(YUKSEKLIK * 1.5)}"
                      f":force_original_aspect_ratio=increase,"
                      f"crop={int(GENISLIK * 1.5)}:{int(YUKSEKLIK * 1.5)},fps=30,"
                      f"zoompan=z='{z}':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                      f":s={GENISLIK}x{YUKSEKLIK}:fps=30,setsar=1,format=yuv420p")
        giris = ["-ss", f"{bas:.2f}", "-i", yol]
        if ksure < d:
            giris = ["-stream_loop", "-1", "-i", yol]
        hedef = os.path.join(klasor, f"parca_{n:02d}.mp4")
        ffmpeg(*giris, "-t", f"{d:.3f}", "-vf", filtre, "-an",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", hedef)
        hazir.append(hedef)
    log(f"Kurgu: {len(sahneler)} sahne, {len(hazir)} kesme, {len(indirilen)} farklı video")

    liste = os.path.join(klasor, "liste.txt")
    with open(liste, "w") as f:
        for h in hazir:
            f.write(f"file '{h}'\n")
    birlesik = os.path.join(klasor, "birlesik.mp4")
    ffmpeg("-f", "concat", "-safe", "0", "-i", liste, "-c", "copy", birlesik)

    ass_kacisli = ass_yolu.replace("\\", "/").replace(":", "\\:")
    font_opt = f":fontsdir={FONT_KLASOR}" if os.path.isdir(FONT_KLASOR) else ""
    vf = f"[0:v]subtitles='{ass_kacisli}'{font_opt}[v]"
    muzikler = glob.glob(os.path.join(MUZIK_KLASOR, "*.mp3"))
    if muzikler:
        muzik = random.choice(muzikler)
        log(f"Müzik: {os.path.basename(muzik)}")
        filtre = (vf + ";[1:a]aresample=44100,apad[s];"
                  "[2:a]aresample=44100,volume=0.12,"
                  f"afade=t=out:st={max(0, toplam - 1.5):.2f}:d=1.5[m];"
                  "[s][m]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[a]")
        girisler = ["-i", birlesik, "-i", ses_yolu, "-stream_loop", "-1", "-i", muzik]
    else:
        filtre = vf + ";[1:a]aresample=44100,apad[a]"
        girisler = ["-i", birlesik, "-i", ses_yolu]
    ffmpeg(*girisler, "-filter_complex", filtre, "-map", "[v]", "-map", "[a]",
           "-t", f"{toplam:.3f}", "-c:v", "libx264", "-preset", "veryfast",
           *(["-crf", "27", "-maxrate", "1500k", "-bufsize", "3000k"] if UZUN else
             ["-crf", "23", "-maxrate", "6M", "-bufsize", "12M"]),
           "-c:a", "aac", "-b:a", "128k" if UZUN else "160k", "-ar", "44100",
           "-movflags", "+faststart", cikti_yolu)
    log(f"Video hazır: {os.path.getsize(cikti_yolu) / 1e6:.1f} MB, "
        f"{sure_olc(cikti_yolu):.1f} sn")


# ---------------------------------------------------------------- UZUN VİDEO
UZUN_KALIPLAR = [
    "7 psikolojik gerçek (her bölüm bir gerçek, en çarpıcısı sonda)",
    "insanları okumanın 7 yolu",
    "beynin bizi kandırdığı 7 durum",
    "hayatını değiştirebilecek 7 psikoloji deneyi",
    "farkında olmadan yaptığımız 7 şey ve nedenleri",
    "manipülasyonun 7 işareti ve kendini koruma",
]


def konu_sec_uzun(gecmis):
    sayac = gecmis.get("uzun_sayac", 0)
    kalip = UZUN_KALIPLAR[sayac % len(UZUN_KALIPLAR)]
    eski = "\n".join("- " + b for b in gecmis.get("basliklar", [])[-80:]) or "(yok)"
    istem = f"""Türkçe "Kara Kutu" YouTube kanalı için 6-8 dakikalık YATAY bir psikoloji videosu planla.
Kalıp: {kalip}
Daha önceki başlıklar (TEKRARLAMA):
{eski}

Bilimsel olarak genel kabul görmüş olgular seç; uydurma istatistik, sözde bilim, teşhis,
tedavi önerisi yok. Ardından anlatılacakları gösterebilecek, stok video sitesinde BOL bulunan
10 adet İngilizce arama ifadesi yaz (1-3 kelime, gerçek insan ve şehir görüntüleri).

Sadece şu JSON'u döndür:
{{"tema": "videonun ana fikri, 1 cümle",
  "bolumler": ["7 bölümün kısa Türkçe başlığı", "..."],
  "search_terms": ["...", "...", "...", "...", "...", "...", "...", "...", "...", "..."]}}"""
    veri = gemini_json([{"text": istem}], ["tema", "bolumler", "search_terms"], "Uzun konu")
    log(f"Uzun tema: {veri['tema']} | {len(veri['bolumler'])} bölüm")
    return veri, kalip


def senaryo_yaz_uzun(plan, kalip, adaylar):
    bolumler = "\n".join(f"{i + 1}. {b}" for i, b in enumerate(plan["bolumler"]))
    parcalar = [{"text": f"""Sen Türkçe "Kara Kutu" kanalı için izleyiciyi sonuna kadar tutan psikoloji videoları yazan bir senaristsin.

Tema: {plan['tema']}
Kalıp: {kalip}
Bölümler:
{bolumler}

YAPI (toplam 850-1050 kelime, yaklaşık 6-8 dakika):
- GİRİŞ (ilk 20 saniye, 3-4 sahne): Çarpıcı bir soru veya gerçekle başla, videonun sonunda
  neyi öğreneceklerini vaat et ("Son maddeyi duyunca..."). "Merhaba", "Bugün" ile başlama.
- Her BÖLÜM: kısa başlık + 5-9 sahne. Olguyu anlat, gündelik hayattan bir örnek ver, bir
  deney ya da araştırmayı ölçülü dille aktar, izleyiciye pratik bir çıkarım bırak.
  Bölümler arasında merakı canlı tut ("Ama sıradaki daha da şaşırtıcı.").
- KAPANIŞ (2-3 sahne): Kısa özet, izleyiciye yoruma yazacağı bir soru.
- Her sahne tek cümle, en fazla 18 kelime.

GÖRÜNTÜ: Aşağıda numaralı stok video kareleri var. Her sahne için o cümleyi EN İYİ gösteren
karenin numarasını seç; cümle görüntüyle çelişmesin (görüntüde tek kişi varsa "bir çift"
deme). Aynı kareyi art arda iki sahnede kullanma; bütün kareleri dengeli dağıt.

DOĞRULUK: Genel kabul görmüş bilgiler; kesin olmayan rakamlarda ölçülü ifade. Teşhis,
tedavi, damgalama yok. Emoji yok.

Sadece şu JSON'u döndür:
{{"hook_text": "ilk 3 saniyede ekranda yazacak 2-5 kelime",
  "title": "en fazla 70 karakter, merak uyandıran ama dürüst Türkçe başlık",
  "description": "3-4 cümlelik Türkçe açıklama",
  "tags": ["10-15 Türkçe etiket"],
  "chapters": [{{"title": "Giriş", "scenes": [{{"text": "...", "clip": 0}}]}},
               {{"title": "1. bölüm başlığı", "scenes": [...]}}, ...,
               {{"title": "Kapanış", "scenes": [...]}}]}}

KARELER:"""}]
    gecerli = []
    for a in adaylar:
        resim = _kucuk_resim(a["kucuk"]) if a.get("kucuk") else None
        if resim:
            parcalar.append({"text": f"Kare {len(gecerli)}:"})
            parcalar.append(resim)
        else:
            parcalar.append({"text": f"Kare {len(gecerli)}: (resim yok) videonun "
                                     f"etiketleri: {a['etiket'][:120]}"})
        gecerli.append(a)
    if len(gecerli) < 8:
        raise SystemExit("Uzun video için yeterli aday görüntü yok")
    log(f"Gemini'ye {len(gecerli)} kare gönderiliyor (uzun)")
    veri = gemini_json(parcalar, ["title", "description", "tags", "chapters"], "Uzun senaryo")
    sahneler, bolum_basi = [], []
    for b in veri["chapters"]:
        ilk = True
        for sc in b.get("scenes", []):
            metin = str(sc.get("text", "")).strip()
            if not metin:
                continue
            try:
                no = int(sc.get("clip", 0))
            except (TypeError, ValueError):
                no = 0
            if ilk:
                bolum_basi.append((len(sahneler), str(b.get("title", "")).strip() or "Bölüm"))
                ilk = False
            sahneler.append({"text": metin, "aday": gecerli[no % len(gecerli)]})
    if len(sahneler) < 20:
        raise SystemExit(f"Uzun senaryo çok kısa ({len(sahneler)} sahne)")
    veri["sahneler"] = sahneler
    veri["bolum_basi"] = bolum_basi
    veri["narration"] = " ".join(x["text"] for x in sahneler)
    veri.setdefault("hook_text", "")
    log(f"Uzun senaryo: {veri['title']} [{len(sahneler)} sahne, "
        f"{len(veri['narration'].split())} kelime, {len(bolum_basi)} bölüm]")
    return veri


def bolum_zamanlari(bolum_basi, sureler):
    """YouTube bölümleri: 0:00 ile başlar, en az 3 bölüm, her biri en az 10 sn."""
    satirlar, son_t = [], -99.0
    baslangic = [sum(sureler[:i]) for i in range(len(sureler))]
    for idx, ad in bolum_basi:
        t = 0.0 if not satirlar else baslangic[idx]
        if satirlar and t - son_t < 10:
            continue
        satirlar.append(f"{int(t // 60)}:{int(t % 60):02d} {ad}")
        son_t = t
    return satirlar if len(satirlar) >= 3 else []


# ---------------------------------------------------------------- ANA AKIŞ
def main():
    os.makedirs(CIKTI, exist_ok=True)
    gecmis = gecmis_oku()
    zaman = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M")
    calisma = os.path.join(CIKTI, zaman)
    os.makedirs(calisma, exist_ok=True)

    if UZUN:
        plan, kalip = konu_sec_uzun(gecmis)
        adaylar = pixabay_adaylar(plan["search_terms"], gecmis, hedef=40, terim_basi=5)
        veri = senaryo_yaz_uzun(plan, kalip, adaylar)
        konu = plan["tema"]
    else:
        plan, konu, tip = konu_sec(gecmis)
        adaylar = pixabay_adaylar(plan["search_terms"], gecmis)
        veri = senaryo_yaz(plan, konu, tip, adaylar)

    baslik = guvenli_baslik(veri["title"])
    if not UZUN and "#shorts" not in baslik.lower() and len(baslik) < 85:
        baslik += " #shorts"
    etiketler = " ".join("#" + re.sub(r"\s+", "", t) for t in veri["tags"][:8])
    not_metni = ("\n\nBu video bilgilendirme amaçlıdır, psikolojik tanı veya tedavi "
                 "yerine geçmez. Metin ve seslendirme yapay zekâ ile hazırlanmıştır. "
                 "Görüntüler: Pixabay.")

    ses = os.path.join(calisma, "ses.mp3")
    kelimeler = seslendir(veri["narration"], ses)
    toplam = min(sure_olc(ses), MAKS_SURE - 0.5) + 0.5
    sureler = sahneleri_zamanla(veri["sahneler"], kelimeler, toplam)
    bolumler = bolum_zamanlari(veri.get("bolum_basi", []), sureler) if UZUN else []
    aciklama = (veri["description"].strip()
                + ("\n\nBölümler:\n" + "\n".join(bolumler) if bolumler else "")
                + "\n\n" + etiketler + not_metni)[:4900]

    ass = os.path.join(calisma, "altyazi.ass")
    altyazi_yaz(kelimeler, veri["narration"], toplam, ass, veri.get("hook_text", ""))
    video = os.path.join(calisma, "video.mp4")
    video_kur(veri["sahneler"], sureler, ses, ass, video, calisma)

    with open(os.path.join(calisma, "bilgi.json"), "w", encoding="utf-8") as f:
        json.dump({"baslik": baslik, "aciklama": aciklama, "konu": konu, "mod": MOD,
                   "sahneler": [{"text": s["text"], "video": s["aday"]["kimlik"]}
                                for s in veri["sahneler"]]},
                  f, ensure_ascii=False, indent=1)

    if os.environ.get("YUKLEME_YOK") != "1":
        drive_yukle(video, baslik, aciklama)

    for s in veri["sahneler"]:
        if s["aday"]["kimlik"] not in gecmis.setdefault("klipler", []):
            gecmis["klipler"].append(s["aday"]["kimlik"])
    gecmis.setdefault("basliklar", []).append(baslik)
    sayac_adi = "uzun_sayac" if UZUN else "sayac"
    gecmis[sayac_adi] = gecmis.get(sayac_adi, 0) + 1
    gecmis_yaz(gecmis)
    log("BİTTİ")


if __name__ == "__main__":
    main()
