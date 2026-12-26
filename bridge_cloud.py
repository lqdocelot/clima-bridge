#!/usr/bin/env python3
"""
PONTE CLOUD con controllo dolce + presenza + notifiche Telegram.
- Tiene la temperatura reale (Aqara) verso ~25°C regolando il setpoint (no strappi, inverter modula).
- Cap Δ interno-esterno (anti shock termico). Umidità letta/loggata.
- PRESENZA: se 'away' (casa vuota) -> spegne (efficienza). Se 'home' -> modalità gentile (ventola quiet).
- NOTIFICHE: avvisa su Telegram quando fa qualcosa o in caso di errore.
Cloud puro: gira da ovunque (es. GitHub Actions). Credenziali e config da variabili d'ambiente.

DRY_RUN=true (default) -> non comanda nulla, stampa/avvisa soltanto.
"""
import base64
import csv
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
import deumidificatore

TZ_ROME = ZoneInfo("Europe/Rome")  # ora locale italiana, esplicita (il runner GitHub è UTC)


def now_it():
    return datetime.now(TZ_ROME)


def parse_hhmm(s):
    """'08:30' → 8.5 (ora decimale); None se vuoto o non valido (funzione disattivata)."""
    try:
        h, m = (int(x) for x in s.split(":"))
    except ValueError:
        return None
    return h + m / 60 if 0 <= h < 24 and 0 <= m < 60 else None


def in_window(h, start, end):
    """True se l'ora decimale h è in [start..end), con wrap a mezzanotte (es. 22→8)."""
    return (start <= h or h < end) if start > end else (start <= h < end)

DRY_RUN = os.environ.get("DRY_RUN", "true").lower() != "false"

# ---- Comfort v2 (tarabili da env/Variables) ----
COMFORT_TARGET = float(os.environ.get("TARGET", "25.0"))   # comfort dolce, sempre
DEADZONE = 0.3
STEP = 0.5
SETPOINT_MIN, SETPOINT_MAX = 20.0, 29.0
# ---- Stagione: d'inverno il Comfort SCALDA (heat) verso TARGET_WINTER invece di raffrescare ----
# SEASON: 'auto' (da media esterna del giorno, con isteresi) | 'inverno' | 'estate' (forzata).
# In auto: media ≤ HEAT_BELOW → inverno, ≥ COOL_ABOVE → estate, in mezzo resta la stagione del
# giro prima (autostate['_season']). Senza meteo né memoria: calendario 15/10–15/04 = inverno.
SEASON = os.environ.get("SEASON", "auto").lower()
TARGET_WINTER = float(os.environ.get("TARGET_WINTER", "24"))   # d'inverno: caldo FISSO a questo valore sul clima
HEAT_BELOW = float(os.environ.get("HEAT_BELOW", "14"))
COOL_ABOVE = float(os.environ.get("COOL_ABOVE", "18"))
HEAT_SP_MIN, HEAT_SP_MAX = 17.0, 25.0
# Regia d'inverno della cameretta (4/12/2026): termostato col sensore della stanza, a qualunque ora.
# Caldo sotto il minimo, spento sopra il massimo; in mezzo resta com'è (isteresi). I termosifoni sono
# centralizzati (6-21 circa) e non si comandano: il clima copre la notte e la mattina.
def parse_termostato_eva(valore, predefinito=(19.5, 20.5)):
    """«min-max» (es. «19.5-20.5», anche con la virgola) → (min, max). Un valore malformato o con minimo >= massimo
    non deve mai far fallire l'import del ponte: avviso e valori predefiniti."""
    try:
        minimo, massimo = (float(x.replace(",", ".")) for x in str(valore).split("-"))
        if minimo >= massimo:
            raise ValueError("minimo >= massimo")
        return minimo, massimo
    except ValueError as e:
        print(f"⚠️ TERMOSTATO_EVA={valore!r} non valido ({e}): uso {predefinito[0]:g}-{predefinito[1]:g}")
        return predefinito


def parse_setpoint(valore, predefinito=22.0, limiti=(16.0, 30.0), nome="TERMOSTATO_SP"):
    """Setpoint del clima quando il termostato accende (es. «24», «24,5»), arrotondato al mezzo grado. Serve alle
    prove notturne con la ventola silenziosa (5/12): si cambia dalla variabile TERMOSTATO_SP senza toccare il codice.
    Un valore malformato o fuori dai limiti non fa mai fallire l'import: avviso e valore predefinito."""
    try:
        sp = round(float(str(valore).replace(",", ".")) * 2) / 2
        if not limiti[0] <= sp <= limiti[1]:
            raise ValueError(f"fuori da {limiti[0]:g}–{limiti[1]:g}")
        return sp
    except ValueError as e:
        print(f"⚠️ {nome}={valore!r} non valido ({e}): uso {predefinito:g}")
        return predefinito


def parse_alette(valore, predefinito=5, limiti=(1, 6)):
    """Posizione delle alette su-giù della cameretta quando il termostato accende il caldo (8/12/2026, Alessandro:
    «devono spingere in basso anziché in alto»): 1 = tutte in alto, 6 = tutte in basso (il clima ne ha 6).
    Si cambia dalla variabile ALETTE_EVA. Un valore malformato o fuori dai limiti non fa mai fallire l'import."""
    try:
        n = int(str(valore).strip())
        if not limiti[0] <= n <= limiti[1]:
            raise ValueError(f"fuori da {limiti[0]}–{limiti[1]}")
        return n
    except ValueError as e:
        print(f"⚠️ ALETTE_EVA={valore!r} non valido ({e}): uso {predefinito}")
        return predefinito


EVA_MIN, EVA_MAX = parse_termostato_eva(os.environ.get("TERMOSTATO_EVA") or "19.5-20.5")
TERMOSTATO_SP = parse_setpoint(os.environ.get("TERMOSTATO_SP") or "22")
ALETTE_EVA = parse_alette(os.environ.get("ALETTE_EVA") or "5")
# Sera con la porta chiusa (15/12/2026): la stanza piccola e chiusa col caldo a TERMOSTATO_SP saliva da 19,4 a 21,4
# in un quarto d'ora, fra un giro e l'altro. Dalle 21 all'1 il termostato scalda a TERMOSTATO_SP_SERA; all'1 torna a
# TERMOSTATO_SP, anche col caldo già acceso (il giro corregge il setpoint come sempre). Vuota = TERMOSTATO_SP sempre.
SERA_DA, SERA_A = 21.0, 1.0
_sp_sera = (os.environ.get("TERMOSTATO_SP_SERA") or "").strip()
TERMOSTATO_SP_SERA = (parse_setpoint(_sp_sera, predefinito=TERMOSTATO_SP, nome="TERMOSTATO_SP_SERA")
                      if _sp_sera else None)


def setpoint_eva(adesso):
    """Setpoint del termostato della cameretta a quest'ora: TERMOSTATO_SP_SERA fra le 21 e l'1 (se impostato),
    altrimenti TERMOSTATO_SP."""
    ora = adesso.hour + adesso.minute / 60
    if TERMOSTATO_SP_SERA is not None and (ora >= SERA_DA or ora < SERA_A):
        return TERMOSTATO_SP_SERA
    return TERMOSTATO_SP


# Soccorso notturno della cameretta (20/12/2026, regola di Alessandro): dalle 21 alle 8, se il clima è in manuale e
# non scalda (per esempio spento a mano) e la stanza scende sotto SOCCORSO_EVA (o sotto il minimo del termostato, se è
# più basso), il ponte la rimette in automatico e accende il caldo piano, con le alette in alto (SOCCORSO_ALETTE);
# poi decide il termostato come sempre (spento sopra il massimo). Una volta per notte: se dopo lo si rispegne a mano,
# quella notte resta spento. Prima un manuale di notte lasciava la stanza senza ponte fino al mattino.
SOCCORSO_EVA = 18.0
SOCCORSO_DA, SOCCORSO_A = 21.0, 8.0
SOCCORSO_ALETTE = 1


def soglia_soccorso_eva():
    """Temperatura sotto la quale scatta il soccorso notturno: SOCCORSO_EVA, o il minimo del termostato se è più basso."""
    return min(SOCCORSO_EVA, EVA_MIN)


# Spegnimento del mattino (24/11): a quest'ora ogni stanza in CALDO si spegne, anche se accesa a mano.
# Una volta al giorno per stanza, al primo giro utile entro MORNING_OFF_SPAN ore. 'no' = disattivato.
MORNING_OFF = parse_hhmm(os.environ.get("MORNING_OFF", "08:30"))
MORNING_OFF_SPAN = 1.5
# Ritorno serale in automatico della cameretta (7/12/2026, «la notte deve essere sempre attivo»): d'inverno,
# a quest'ora la stanza col termostato torna in automatico come con ▶️ Auto, se durante il giorno era rimasta
# in manuale (timer del clima, telecomando, bot). Una volta a sera, al primo giro utile entro AUTO_SERA_SPAN ore.
# 'no' = disattivato.
AUTO_SERA = parse_hhmm(os.environ.get("AUTO_SERA", "21:00"))
AUTO_SERA_SPAN = 1.5
MAX_DELTA = float(os.environ.get("MAX_DELTA", "6.0"))      # cap Δ interno-esterno (anti shock termico)
MAINTENANCE_MAX = float(os.environ.get("MAINTENANCE_MAX", "28.0"))  # via di casa: raffresca solo sopra questa
# Umidità. Di GIORNO (DAY_FROM→DAY_TO) la soglia è più severa e ha la precedenza: appena si
# superano RH_DAY_MAX si passa in dry anche se la stanza è ancora tiepida. Di notte vale la
# soglia alta e conservativa (RH_DRY_ON, solo a temperatura già a posto). Isteresi: RH_DRY_OFF.
RH_DAY_MAX = float(os.environ.get("RH_DAY_MAX", "55"))  # % max di giorno → dry subito
RH_DRY_ON = float(os.environ.get("RH_DRY_ON", "62"))    # % di notte (con temp vicina al target)
RH_DRY_OFF = float(os.environ.get("RH_DRY_OFF", "50"))  # % sotto cui si esce dal dry
DAY_FROM = float(os.environ.get("DAY_FROM", "8"))
DAY_TO = float(os.environ.get("DAY_TO", "22"))
HOT_GUARD = 2.0   # in dry, se la stanza supera target+HOT_GUARD si torna a raffrescare
AUTOSTATE_FILE = "autostate.json"  # memoria di cosa ha impostato l'automatismo + flag override manuale (nel repo)
EMERGENCY_FILE = "emergency.json"  # lockout 24h: {"mode":"off"/"safe"/"none","until":<epoch>}
SAFE_TARGET = float(os.environ.get("SAFE_TARGET", "26"))  # setpoint cool gentile in "modalità sicura"
LAT, LON = 45.0703, 7.6869  # Torino (regolabile)

# ---- FGLair ----
SIGNIN_URL = "https://user-field-eu.aylanetworks.com/users/sign_in.json"
BASE = "https://ads-field-eu.aylanetworks.com/apiv1/"
PROPS_URL = BASE + "dsns/{dsn}/properties.json"
SET_URL = BASE + "properties/{key}/datapoints.json"
APP_ID, APP_SECRET = "FGLair-eu-id", "FGLair-eu-gpFbVBRoiJ8E3QWJ-QRULLL3j3U"
MODE = {0: "off", 2: "auto", 3: "cool", 4: "dry", 5: "fan_only", 6: "heat"}
OFF = 0
COOL = 3
DRY = 4
FAN_ONLY = 5
HEAT = 6
FAN_QUIET = 0

RES_TEMP, RES_HUM = "0.1.85", "0.2.85"
AQARA_MAX_AGE = 2 * 3600   # s: lettura di un sensore più vecchia = sensore fermo (pila scarica, fuori portata)
# ---- Registro delle temperature (4/12/2026, progetto del 31/05): una riga a ogni giro in data/log-AAAA-MM.csv
# con stanze, esterno, stagione e stato dei climi letto all'inizio del giro. Niente presenza: il repo è pubblico.
REGISTRO_DIR = "data"
REGISTRO_STANZE = [("lumi.158d008afda8d2", "soggiorno"), ("lumi.158d0008974abd", "eva"),
                   ("lumi.158d008afda91f", "camera"), ("lumi.158d0008ab1164", "bagno")]
REGISTRO_CLIMI = [("AC000W002919142", "soggiorno"), ("AC000W002919128", "eva")]
REGISTRO_COLONNE = (["ora_utc", "ora_it", "stagione", "target", "emergenza", "esterno", "esterno_media_oggi", "fonte_sensori"]
                    + [f"{k}_{x}" for _, k in REGISTRO_STANZE for x in ("t", "h")]
                    + [f"clima_{k}_{x}" for _, k in REGISTRO_CLIMI for x in ("modo", "setpoint", "ventola", "interna", "manuale")]
                    + ["deum_acceso", "deum_umid", "deum_obiettivo", "deum_modo", "deum_ventola", "deum_tanica", "deum_notte"]
                    + ["termostato_min", "termostato_max", "termostato_sp"])   # impostazioni delle prove notturne (5/12)
STATO_CLIMI = {}   # dsn -> stato letto in control_room, per il registro


def _num(v, cifre=1):
    return "" if v is None else f"{float(v):.{cifre}f}"


def riga_registro(adesso, *, stagione, target, emergenza, esterno, esterno_media, fonte, readings, stati, autostate, deum=None):
    """La riga del registro come dizionario colonna → testo (vuoto dove il dato manca)."""
    r = {"ora_utc": adesso.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "ora_it": adesso.strftime("%Y-%m-%d %H:%M"),
         "stagione": stagione, "target": _num(target), "emergenza": emergenza, "esterno": _num(esterno),
         "esterno_media_oggi": _num(esterno_media), "fonte_sensori": fonte,
         "termostato_min": _num(EVA_MIN), "termostato_max": _num(EVA_MAX), "termostato_sp": _num(setpoint_eva(adesso))}
    for sid, k in REGISTRO_STANZE:
        v = readings.get(sid) or {}
        r[f"{k}_t"], r[f"{k}_h"] = _num(v.get("temp")), _num(v.get("hum"))
    for dsn, k in REGISTRO_CLIMI:
        st = stati.get(dsn)
        if st:
            r.update({f"clima_{k}_modo": st["modo"], f"clima_{k}_setpoint": _num(st["setpoint"]),
                      f"clima_{k}_ventola": "" if st["ventola"] is None else str(st["ventola"]),
                      f"clima_{k}_interna": _num(st["interna"]),
                      f"clima_{k}_manuale": "1" if autostate.get(dsn, {}).get("manual") else "0"})
    if deum is not None:
        r.update({"deum_acceso": "1" if deum.acceso else "0", "deum_umid": "" if deum.umid is None else str(deum.umid),
                  "deum_obiettivo": "" if deum.obiettivo is None else str(deum.obiettivo),
                  "deum_modo": "" if deum.modo is None else str(deum.modo),
                  "deum_ventola": "" if deum.ventola is None else str(deum.ventola),
                  "deum_tanica": "1" if deum.tanica else "0",
                  "deum_notte": "" if deum.notte is None else ("1" if deum.notte else "0")})
    return r


def scrivi_registro(adesso, riga, cartella=REGISTRO_DIR):
    """Aggiunge la riga al file del mese; l'intestazione solo quando il file nasce. Se il file ha
    un'intestazione vecchia (colonne aggiunte dopo), lo riscrive con quella nuova: le righe vecchie
    restano, con le colonne nuove vuote. La migrazione avviene solo se le colonne vecchie sono tutte tra
    quelle nuove; un file con un'intestazione estranea (altro separatore, altro formato) non si tocca:
    il registro non è essenziale, un file altrui sì."""
    percorso = os.path.join(cartella, f"log-{adesso:%Y-%m}.csv")
    os.makedirs(cartella, exist_ok=True)
    nuovo = True
    if os.path.exists(percorso):
        with open(percorso, newline="", encoding="utf-8") as f:
            righe = list(csv.reader(f))
        nuovo = not righe   # file vuoto: ci vuole l'intestazione
        if righe and righe[0] != REGISTRO_COLONNE:
            if not set(righe[0]) <= set(REGISTRO_COLONNE):
                print(f"⚠️ registro: {percorso} ha un'intestazione che non riconosco ({righe[0][:3]}…), non lo tocco")
                return
            vecchie = [dict(zip(righe[0], r)) for r in righe[1:]]
            fd, tmp = tempfile.mkstemp(dir=cartella, prefix=".log-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(REGISTRO_COLONNE)
                    w.writerows([[v.get(c, "") for c in REGISTRO_COLONNE] for v in vecchie])
                os.chmod(tmp, os.stat(percorso).st_mode & 0o777)   # mkstemp crea 0600
                os.replace(tmp, percorso)
            except BaseException:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
    with open(percorso, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuovo:
            w.writerow(REGISTRO_COLONNE)
        w.writerow([riga.get(c, "") for c in REGISTRO_COLONNE])


# nomi leggibili dei sensori Aqara (per il bot Telegram)
SENSOR_NAMES = {
    "lumi.158d008afda8d2": "🛋️ Soggiorno",
    "lumi.158d0008974abd": "🧸 Cameretta EVA",
    "lumi.158d008afda91f": "🛏️ Camera",
    "lumi.158d0008ab1164": "🚿 Bagno",
}
# CAMERETTA di Eva: l'automatismo non la raffresca MAI (né cool né ventola) — si accende solo
# se la forzi a mano. Unica eccezione: nella fascia dry_window controlla l'UMIDITÀ (dry, che non
# raffredda) tenendola sotto RH_DAY_MAX. Il soggiorno invece ha il comfort normale h24.
ROOMS = [
    {"name": "SOGGIORNO", "dsn": "AC000W002919142", "sensor": "lumi.158d008afda8d2"},
    {"name": "CAMERA",    "dsn": "AC000W002919128", "sensor": "lumi.158d0008974abd",
     "always_off": True, "dry_window": (11, 21), "termostato": True},
]

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
# Deumidificatore Midea della cameretta (4/12/2026): credenziali dell'app SmartHome nei segreti GitHub.
# Senza credenziali il ponte non lo legge (nessun errore, nessun avviso).
MIDEA_EMAIL, MIDEA_PASSWORD = deumidificatore.credenziali(os.environ)
DEUM_SESSIONE_GIRI_KO = 3   # giri di fila senza una risposta valida con la sessione salvata, poi la si ignora una volta
DEUM_PAUSA_ACCESSO = 3600   # secondi di pausa della lettura dopo un rifiuto dell'accesso Midea
# Tetto di tempo (secondi) per l'intera lettura del deumidificatore (accesso + elenco + stato): il job dura 4 minuti
# e il resto del giro (climi, registro, commit) non deve aspettare un cloud lento. Scaduto = «non risponde».
DEUM_SCADENZA = 60


MIDEA_SESSIONE_FILE = deumidificatore.SESSIONE_FILE   # "midea_sessione.enc": sessione Midea CIFRATA (il repo è pubblico)

# Deumidificatore della cameretta, regole di Alessandro (8/12, 14/12 e 20/12/2026):
# - di NOTTE, dalle 21 alle 8, è sempre spento: se è acceso, anche a mano (app, bot, tasto), il ponte lo spegne a ogni
#   giro (spegni_deumidificatore_notte). Nella stanza dei bimbi fa rumore; la notte 12→13/12 era rimasto acceso.
# - di GIORNO, fino alle 20:30: se la cameretta supera DEUM_SOGLIA_AVVIO ed è spento, il ponte lo accende UNA volta al
#   giorno (avvia_deumidificatore); se poi qualcuno lo spegne a mano, resta spento fino al giorno dopo. L'accensione
#   automatica parte dalle 8 nei feriali e dalle 11:30 il sabato, la domenica, nei festivi (dal 20/12) e nei giorni di
#   vacanza del calendario scolastico (VACANZE_SCUOLA, dal 24/12). Dalle 8 in poi,
#   se è già acceso (anche a mano) il giorno è segnato e il ponte non lo tocca più. Dopo le 20:30 non parte più: alle 21
#   andrebbe rispento dopo pochi minuti.
# - l'accensione automatica parte sempre in modo FORTE (dal 24/12); se poi qualcuno cambia modo o ventola, restano i suoi.
# - di giorno, se la cameretta scende sotto DEUM_SOGLIA_SECCO, il ponte lo spegne UNA volta al giorno (dal 24/12,
#   spegni_deumidificatore_secco) e fino al giorno dopo non lo riaccende; chi lo riaccende a mano viene rispettato.
#   Conta solo il sensore della stanza: quello dell'apparecchio misura l'aria appena asciugata (35-45%).
# (Dall'8 al 14/12: partenza alle 9, alle 10 nel weekend e nei festivi, fino alle 18; la sera lo spegneva chi andava a dormire.
#  Dal 14 al 19/12: dalle 8 tutti i giorni.)
# - CONTINUO, a tempo (dal 26/12): finché non arriva DEUM_CONTINUO_FINO (variabile del repo, «AAAA-MM-GGTHH:MM» in ora
#   locale; vuota = mai) valgono le stesse soglie giorno e notte, senza orari (deumidificatore_continuo). Poi da sole
#   tornano le regole qui sopra.
DEUM_NOTTE_DA, DEUM_NOTTE_A = 21, 8
DEUM_AVVIO_FERIALE, DEUM_AVVIO_FESTIVO = 8.0, 11.5   # ora (locale) da cui parte l'accensione automatica
DEUM_AVVIO_FINE = 20.5        # 20:30: ultima ora utile per accenderlo
DEUM_SOGLIA_AVVIO = 60        # % di umidità della cameretta oltre la quale lo si accende
DEUM_SOGLIA_SECCO = 50        # % di umidità della cameretta sotto la quale lo si spegne


def _data_ora(testo):
    """«AAAA-MM-GGTHH:MM» in ora locale → datetime. Vuoto o illeggibile → None (valgono le regole normali)."""
    try:
        return datetime.fromisoformat(testo.strip()).replace(tzinfo=TZ_ROME) if testo.strip() else None
    except ValueError:
        print(f"⚠️ DEUM_CONTINUO_FINO non valida ({testo!r}): la ignoro")
        return None


DEUM_CONTINUO_FINO = _data_ora(os.environ.get("DEUM_CONTINUO_FINO", ""))


# Festivi a data fissa: nazionali più San Giovanni (24/6), festa di Torino. Pasquetta si calcola.
FESTIVI_FISSI = {(1, 1), (1, 6), (4, 25), (5, 1), (6, 2), (6, 24), (8, 15), (11, 1), (12, 8), (12, 25), (12, 26)}

# Vacanze del calendario scolastico regionale 2026/27 (Piemonte, DGR 13-2541 dell'11/5/2026), estremi compresi.
# Da aggiornare ogni anno: nei periodi non elencati i feriali restano dalle 8.
VACANZE_SCUOLA = [((2026, 12, 23), (2027, 1, 6)), ((2027, 2, 6), (2027, 2, 10)), ((2027, 3, 25), (2027, 3, 30))]


def _pasqua(anno):
    """Domenica di Pasqua (calendario gregoriano, algoritmo di Meeus/Jones/Butcher)."""
    a, b, c = anno % 19, anno // 100, anno % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mese = (h + l - 7 * m + 114) // 31
    giorno = (h + l - 7 * m + 114) % 31 + 1
    return datetime(anno, mese, giorno).date()


def giorno_festivo(giorno):
    """True nei festivi (nazionali, Pasquetta e San Giovanni). Sabato e domenica li guarda ora_avvio_deum."""
    if (giorno.month, giorno.day) in FESTIVI_FISSI:
        return True
    return giorno.toordinal() == _pasqua(giorno.year).toordinal() + 1   # Pasquetta


def vacanza_scuola(giorno):
    """True nei giorni di VACANZE_SCUOLA (estremi compresi)."""
    g = (giorno.year, giorno.month, giorno.day)
    return any(da <= g <= a for da, a in VACANZE_SCUOLA)


def ora_avvio_deum(giorno):
    """Ora (locale) da cui il ponte può accendere il deumidificatore: 8 nei feriali, 11:30 sabato, domenica, festivi e
    vacanze scolastiche."""
    libero = giorno.weekday() >= 5 or giorno_festivo(giorno) or vacanza_scuola(giorno)
    return DEUM_AVVIO_FESTIVO if libero else DEUM_AVVIO_FERIALE


def notte_deum(adesso):
    """True dalle 21:00 alle 7:59 (ora locale): il deumidificatore deve restare spento."""
    h = adesso.hour + adesso.minute / 60
    return h >= DEUM_NOTTE_DA or h < DEUM_NOTTE_A


def spegni_deumidificatore_notte(deum, st, autostate, adesso):
    """Di notte lo spegne se è acceso; ritorna lo stato aggiornato (o st così com'è). Un comando fallito si riprova al
    giro dopo; autostate['_deum_notte_ko'] = sera (AAAA-MM-GG) in cui comincia la notte del fallimento, per avvisare
    una volta sola. Non solleva mai."""
    if not notte_deum(adesso):
        autostate.pop("_deum_notte_ko", None)
        return st
    if not st.acceso:
        return st
    sera = (adesso - timedelta(hours=DEUM_NOTTE_A)).date().isoformat()
    if DRY_RUN:
        print("   [PROVA] spegnerei il deumidificatore: è notte (21–8)")
        return st
    try:
        nuovo = deumidificatore.con_scadenza(lambda: deum.imposta(acceso=False), DEUM_SCADENZA)
    except Exception as e:
        print(f"⚠️ deumidificatore non spento: {type(e).__name__}: {e}")
        if autostate.get("_deum_notte_ko") != sera:
            notify(f"⚠️ Deumidificatore della cameretta acceso di notte: non sono riuscito a spegnerlo ({type(e).__name__}). "
                   "Riprovo fra un quarto d'ora.")
        autostate["_deum_notte_ko"] = sera
        return st
    autostate.pop("_deum_notte_ko", None)
    notify("🌙 Deumidificatore della cameretta spento: dalle 21 alle 8 resta spento.")
    return nuovo


def spegni_deumidificatore_secco(deum, st, umid_stanza, autostate, adesso):
    """Di giorno lo spegne se la cameretta è scesa sotto DEUM_SOGLIA_SECCO; ritorna lo stato aggiornato (o st così com'è).
    autostate['_deum_secco'] = giorno in cui è già stato fermato: chi poi lo riaccende a mano viene rispettato. Segna
    anche '_deum_avvio', così quel giorno non riparte da solo. '_deum_secco_ko' = giorno di un comando fallito, per
    avvisare una volta sola. Senza il sensore della stanza non fa niente. Non solleva mai."""
    oggi = adesso.date().isoformat()
    if (notte_deum(adesso) or not st.acceso or umid_stanza is None or umid_stanza >= DEUM_SOGLIA_SECCO
            or autostate.get("_deum_secco") == oggi):
        return st
    umid = f"{umid_stanza:.1f}".replace(".", ",")
    if DRY_RUN:
        print(f"   [PROVA] spegnerei il deumidificatore: cameretta al {umid}%")
        return st
    try:
        nuovo = deumidificatore.con_scadenza(lambda: deum.imposta(acceso=False), DEUM_SCADENZA)
    except Exception as e:
        print(f"⚠️ deumidificatore non spento: {type(e).__name__}: {e}")
        if autostate.get("_deum_secco_ko") != oggi:
            notify(f"⚠️ Cameretta al {umid}%: non sono riuscito a spegnere il deumidificatore ({type(e).__name__}). "
                   "Riprovo fra un quarto d'ora.")
        autostate["_deum_secco_ko"] = oggi
        return st
    autostate["_deum_secco"] = autostate["_deum_avvio"] = oggi
    autostate.pop("_deum_secco_ko", None)
    notify(f"✅ Deumidificatore della cameretta spento: l'aria è già asciutta ({umid}%). Per oggi non riparte da solo.")
    return nuovo


def avvia_deumidificatore(deum, st, umid_stanza, autostate, adesso):
    """Accende il deumidificatore se è ora e se serve; ritorna lo stato aggiornato (o st così com'è).
    autostate['_deum_avvio'] = giorno (AAAA-MM-GG) in cui è già stato acceso (dal ponte o a mano): quel giorno non
    lo si tocca più. '_deum_avvio_ko' = giorno di un comando fallito, per avvisare una volta sola. Non solleva mai."""
    oggi = adesso.date().isoformat()
    h = adesso.hour + adesso.minute / 60
    if not DEUM_NOTTE_A <= h < DEUM_AVVIO_FINE or autostate.get("_deum_avvio") == oggi:
        return st
    if st.acceso:          # già acceso (a mano o da prima): per oggi va bene così
        autostate["_deum_avvio"] = oggi
        autostate.pop("_deum_avvio_ko", None)
        return st
    if h < ora_avvio_deum(adesso.date()):   # sabato, domenica, festivi e vacanze: l'accensione automatica aspetta le 11:30
        return st
    if st.tanica:          # con la tanica piena non deumidifica: l'avviso della tanica è già partito
        return st
    umid, fonte = (umid_stanza, "cameretta") if umid_stanza is not None else (st.umid, "deumidificatore")
    if umid is None or umid <= DEUM_SOGLIA_AVVIO:
        return st
    if DRY_RUN:
        print(f"   [PROVA] accenderei il deumidificatore: umidità {fonte} {umid:.0f}%")
        return st
    try:
        nuovo = deumidificatore.con_scadenza(lambda: deum.imposta(acceso=True, **deumidificatore.FORTE), DEUM_SCADENZA)
    except Exception as e:
        print(f"⚠️ deumidificatore non acceso: {type(e).__name__}: {e}")
        if autostate.get("_deum_avvio_ko") != oggi:
            notify(f"⚠️ Deumidificatore della cameretta: non sono riuscito ad accenderlo ({type(e).__name__}). "
                   "Riprovo fra un quarto d'ora.")
        autostate["_deum_avvio_ko"] = oggi
        return st
    autostate["_deum_avvio"] = oggi
    autostate.pop("_deum_avvio_ko", None)
    notify(f"💧 Deumidificatore della cameretta acceso alla massima potenza: umidità {umid:.0f}%"
           + ("" if fonte == "cameretta" else " (letta dal deumidificatore)") + ".")
    return nuovo


def deumidificatore_continuo(deum, st, umid_stanza, autostate, adesso):
    """Regola a tempo, al posto delle altre fino a DEUM_CONTINUO_FINO: giorno e notte si accende in modo FORTE sopra
    DEUM_SOGLIA_AVVIO e si spegne sotto DEUM_SOGLIA_SECCO o con la tanica piena; con la tanica vuotata può ripartire.
    Chi lo spegne a mano viene rispettato fino alle 8 del mattino dopo; chi lo riaccende sotto la soglia, anche.
    autostate: '_deum_continuo' = era acceso alla fine del giro prima; '_deum_fermo' = giornata (dalle 8 alle 8) in cui
    è stato spento a mano; '_deum_secco' = giornata dello spegnimento ad aria asciutta; '_deum_continuo_ko' = giornata
    di un comando fallito, per avvisare una volta sola. Ritorna lo stato aggiornato. Non solleva mai."""
    giornata = (adesso - timedelta(hours=DEUM_NOTTE_A)).date().isoformat()
    if st.acceso:
        autostate.pop("_deum_fermo", None)
    elif autostate.get("_deum_continuo") and not st.tanica:
        autostate["_deum_fermo"] = giornata
    autostate["_deum_continuo"] = st.acceso
    umid = umid_stanza if umid_stanza is not None else st.umid
    testo = None if umid is None else f"{umid:.1f}".replace(".", ",")
    asciutto = umid_stanza is not None and umid_stanza < DEUM_SOGLIA_SECCO and autostate.get("_deum_secco") != giornata
    if st.acceso and (st.tanica or asciutto):
        accendi = False
    elif (not st.acceso and not st.tanica and umid is not None and umid > DEUM_SOGLIA_AVVIO
          and autostate.get("_deum_fermo") != giornata):
        accendi = True
    else:
        return st
    if DRY_RUN:
        print(f"   [PROVA] deumidificatore continuo: lo {'accenderei' if accendi else 'spegnerei'}")
        return st
    comando = {"acceso": True, **deumidificatore.FORTE} if accendi else {"acceso": False}
    try:
        nuovo = deumidificatore.con_scadenza(lambda: deum.imposta(**comando), DEUM_SCADENZA)
    except Exception as e:
        print(f"⚠️ deumidificatore non {'acceso' if accendi else 'spento'}: {type(e).__name__}: {e}")
        if autostate.get("_deum_continuo_ko") != giornata:
            notify(f"⚠️ Deumidificatore della cameretta: non sono riuscito ad {'accenderlo' if accendi else 'arrestarlo'} "
                   f"({type(e).__name__}). Riprovo fra un quarto d'ora.")
        autostate["_deum_continuo_ko"] = giornata
        return st
    autostate.pop("_deum_continuo_ko", None)
    autostate["_deum_continuo"] = accendi
    if accendi:
        autostate.pop("_deum_secco", None)
        notify(f"💧 Deumidificatore della cameretta acceso alla massima potenza: umidità {testo}%.")
    elif st.tanica:
        print("   tanica piena: spento")          # l'avviso della tanica è già partito in leggi_deumidificatore
    else:
        autostate["_deum_secco"] = giornata
        notify(f"✅ Deumidificatore della cameretta spento: l'aria è già asciutta ({testo}%).")
    return nuovo


def _segreto_midea():
    """Segreto del file di sessione: segreto casuale del repo (AQARA_APP_KEY) + password Midea. Senza AQARA_APP_KEY
    è None: niente file di sessione, né lettura né scrittura, si fa il login come prima (mai una chiave debole)."""
    return deumidificatore.segreto_sessione(AQARA_APP_KEY, MIDEA_PASSWORD)


def _salva_sessione_midea(deum, caricata):
    """Salva la sessione solo se è cambiata (niente commit inutili) e mai in DRY_RUN. Non solleva mai."""
    try:
        nuova = deum.sessione
        if nuova and nuova != caricata and deum.nuovo_accesso and not DRY_RUN:
            deumidificatore.salva_sessione(_segreto_midea(), nuova, MIDEA_SESSIONE_FILE)
    except Exception as e:
        print("   ⚠️ salvataggio sessione Midea fallito:", e)


def leggi_deumidificatore(autostate, umid_stanza=None):
    """Stato del deumidificatore (deumidificatore.Stato) o None. Avvisi Telegram una volta sola:
    cloud che non risponde e che torna, tanica piena, password rifiutata. Dopo un rifiuto della password
    si riprova dopo DEUM_PAUSA_ACCESSO (un'ora): 96 accessi sbagliati al giorno farebbero bloccare l'account,
    e una pausa più lunga lascerebbe la notte senza deumidificatore (5/12, richiesta di Alessandro).
    La pausa vale solo per questa lettura: termostato, climi e comandi del bot non si fermano.
    Dopo la lettura, di notte lo spegnimento (spegni_deumidificatore_notte), di giorno lo spegnimento con l'aria già
    asciutta (spegni_deumidificatore_secco) e l'accensione
    (avvia_deumidificatore) con umid_stanza, l'umidità della cameretta dal suo sensore (None se manca: si usa quella
    letta dal deumidificatore).
    Un errore qui non ferma mai il giro."""
    if not (MIDEA_EMAIL and MIDEA_PASSWORD):
        return None
    ko = autostate.get("_deum_accesso_ko")
    if ko and time.time() - float(ko) < DEUM_PAUSA_ACCESSO:
        return None
    # Sessione Midea riusata (5/12): un accesso nuovo a ogni giro fa suonare sul telefono la notifica «è stato
    # effettuato l'accesso» ogni 15 minuti. La sessione sta nel repo, cifrata con la password Midea.
    sessione = deumidificatore.carica_sessione(_segreto_midea(), MIDEA_SESSIONE_FILE)
    if sessione is not None and int(autostate.get("_deum_sessione_ko", 0)) >= DEUM_SESSIONE_GIRI_KO:
        # La sessione salvata non ha mai avuto una risposta valida da DEUM_SESSIONE_GIRI_KO giri: se il cloud segnala
        # la scadenza in un modo che non riconosciamo (sembrerebbe un errore di rete), non si resterebbe bloccati.
        # Per questo giro la si ignora: un accesso nuovo (e un'unica notifica sul telefono).
        print("   Midea: sessione salvata ignorata (nessuna risposta valida negli ultimi giri)")
        sessione = None
        autostate["_deum_sessione_ko"] = 0
    deum = deumidificatore.Deumidificatore(MIDEA_EMAIL, MIDEA_PASSWORD, sessione=sessione)
    try:
        st = deumidificatore.con_scadenza(deum.stato, DEUM_SCADENZA)
    except Exception as e:
        _salva_sessione_midea(deum, sessione)   # un accesso riuscito vale anche se poi la lettura fallisce
        if deum.nuovo_accesso:
            print("   Midea: nuovo accesso a Midea")
        if sessione is not None and not deum.sessione_valida:
            autostate["_deum_sessione_ko"] = int(autostate.get("_deum_sessione_ko", 0)) + 1
        else:
            autostate.pop("_deum_sessione_ko", None)
        print(f"⚠️ deumidificatore non letto: {type(e).__name__}: {e}")
        if type(e).__name__ == "CloudAuthenticationError":
            if not ko:
                notify(f"⚠️ Deumidificatore: Midea rifiuta l'accesso ({e}). "
                       "Controlla email e password nei segreti MIDEA_*; riprovo fra un'ora.")
            autostate["_deum_accesso_ko"] = time.time()
            return None
        n = int(autostate.get("_deum_errori", 0)) + 1
        autostate["_deum_errori"] = n
        if n == 2:   # solo dopo due giri falliti di fila: un intoppo passeggero non merita un messaggio
            notify("⚠️ Deumidificatore: il cloud Midea non risponde. Il resto del ponte continua.")
        return None
    _salva_sessione_midea(deum, sessione)
    autostate.pop("_deum_sessione_ko", None)
    print("   Midea: nuovo accesso a Midea" if deum.nuovo_accesso else "   Midea: sessione Midea riusata")
    autostate.pop("_deum_accesso_ko", None)
    if int(autostate.get("_deum_errori", 0)) >= 2:
        notify("✅ Deumidificatore di nuovo raggiungibile.")
    autostate["_deum_errori"] = 0
    if st.tanica and not autostate.get("_deum_tanica"):
        notify("💧 Deumidificatore della cameretta: la tanica è piena, va svuotata.")
    autostate["_deum_tanica"] = bool(st.tanica)
    print(f"Deumidificatore: {'acceso' if st.acceso else 'spento'}, umidità {st.umid}%, obiettivo {st.obiettivo}%, "
          f"modo {st.modo}, ventola {st.ventola}{', TANICA PIENA' if st.tanica else ''}")
    adesso = now_it()
    if DEUM_CONTINUO_FINO and adesso < DEUM_CONTINUO_FINO:
        print(f"   regola continua fino al {DEUM_CONTINUO_FINO:%d/%m %H:%M}")
        return deumidificatore_continuo(deum, st, umid_stanza, autostate, adesso)
    for k in ("_deum_continuo", "_deum_fermo", "_deum_continuo_ko"):
        autostate.pop(k, None)
    st = spegni_deumidificatore_notte(deum, st, autostate, adesso)
    st = spegni_deumidificatore_secco(deum, st, umid_stanza, autostate, adesso)
    return avvia_deumidificatore(deum, st, umid_stanza, autostate, adesso)
PRESENCE_URL = os.environ.get("PRESENCE_URL", "")
# Interruttore presenza: se 'false' il ponte ignora presence.json e assume sempre "casa"
# (nessuno spegnimento per 'tutti fuori'). Disattivata finché non c'è un aggiornatore
# automatico affidabile (automazione WiFi sui telefoni). Riattivare con repo Variable.
PRESENCE_ENABLED = os.environ.get("PRESENCE_ENABLED", "true").lower() != "false"
# Interruttore sensori Aqara: il cloud Aqara è inaccessibile dal 14/06 (app dell'SDK revocata).
# Con 'false' il ponte non tenta nemmeno la lettura (niente attese/hang) e usa direttamente
# la temperatura interna dei climi. Riattivare quando la connessione Aqara sarà ripristinata.
AQARA_ENABLED = os.environ.get("AQARA_ENABLED", "true").lower() != "false"
# Credenziali Open API v3 (progetto approvato sul developer console, regione Europa).
AQARA_EP = "https://open-ger.aqara.com/v3.0/open/api"
AQARA_APP_ID = os.environ.get("AQARA_APP_ID", "")
AQARA_KEY_ID = os.environ.get("AQARA_KEY_ID", "")
AQARA_APP_KEY = os.environ.get("AQARA_APP_KEY", "")
AQARA_REFRESH_TOKEN = os.environ.get("AQARA_REFRESH_TOKEN", "")  # solo bootstrap iniziale
AQARA_TOKEN_FILE = "aqara_token.enc"  # token persistito CIFRATO (il repo è pubblico)
# I sensori si leggono SOLO dal cloud Aqara: tutto il controllo gira online, nessun computer di casa
# nella catena. (Fino al 6/12/2026 c'era anche la lettura via Matter pubblicata dal Mac: tolta perché
# quando il Mac si fermava il ponte usava per 45 minuti una temperatura vecchia.)


def notify(text):
    print("TG>", text)
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": text}, timeout=10)
        except Exception as e:
            print("  (notifica fallita:", e, ")")


def round_half(x):
    return round(x * 2) / 2


def timeout_session(timeout=20):
    """Session con timeout FORZATO: l'SDK Aqara fa le sue POST senza timeout, quindi se il
    cloud non risponde la chiamata resta appesa all'infinito e blocca l'intero giro
    (visto 06/08: run da 900-1400s, job in coda cancellati a raffica)."""
    class _S(requests.Session):
        def request(self, *a, **kw):
            kw.setdefault("timeout", timeout)
            return super().request(*a, **kw)
    return _S()


_RETRY_SLEEP = 8  # secondi tra i tentativi di rete (azzerato nei test)


# Errori di rete TRANSITORI da ritentare: timeout, connessione, e risposta vuota/non-JSON
# (il cloud Ayla/Aqara ogni tanto risponde HTML/vuoto → .json() solleva JSONDecodeError).
# NON si ritenta su RuntimeError (credenziali/login rifiutato): FGLair blocca dopo 5 tentativi.
TRANSIENT = (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
             requests.exceptions.JSONDecodeError)


def with_retry(fn, tries=3, what=""):
    """Riprova fn solo sugli errori transitori (vedi TRANSIENT). Visto: read timeout sul
    login (10/06) e risposta non-JSON dal login FGLair (20/06 07:30)."""
    for i in range(tries):
        try:
            return fn()
        except TRANSIENT as e:
            if i == tries - 1:
                raise
            print(f"   rete instabile ({what}): {type(e).__name__} — riprovo tra {_RETRY_SLEEP}s [{i + 1}/{tries - 1}]")
            time.sleep(_RETRY_SLEEP)


def read_presence():
    """Ritorna (anyone_home: bool, kids_mode: bool).
    presence.json = {"user":"home/away","jess":"home/away"}.
    anyone = qualcuno in casa; kids = Jessica a casa (≈ bimbi presenti) → modalità soft.
    Default casa+normale se non configurato; 'fuori' (sicuro) se errore."""
    if not PRESENCE_URL:
        return True, False
    try:
        txt = requests.get(PRESENCE_URL, timeout=10).text.strip()
        d = json.loads(txt)
        user = str(d.get("user", "away")).lower() == "home"
        jess = str(d.get("jess", "away")).lower() == "home"
        return (user or jess), jess
    except Exception:
        # fallback formato vecchio "home"/"away"
        try:
            t = txt.lower()
            if "home" in t or "casa" in t:
                return True, True  # ambiguo → prudente: casa + soft (coi bimbi)
        except Exception:
            pass
        return False, False  # tutti fuori (sicuro)


def outdoor_temp():
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast",
                         params={"latitude": LAT, "longitude": LON, "current": "temperature_2m"}, timeout=10)
        return float(r.json()["current"]["temperature_2m"])
    except Exception:
        return None


def outdoor_mean_today():
    """Temperatura esterna MEDIA di oggi (ora IT): decide la stagione senza farla oscillare tra
    giorno e notte (a novembre fuori ci sono 10-12° di escursione). None se il meteo non risponde."""
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast",
                         params={"latitude": LAT, "longitude": LON, "daily": "temperature_2m_mean",
                                 "timezone": "Europe/Rome", "forecast_days": 1}, timeout=10)
        return float(r.json()["daily"]["temperature_2m_mean"][0])
    except Exception:
        return None


def pick_season(prev, mean, today):
    """'inverno' / 'estate'. SEASON forzata vince; poi soglie sulla media del giorno; nella banda
    d'isteresi (o senza meteo) resta la stagione precedente; senza memoria vale il calendario
    del riscaldamento (zona E: 15/10–15/04)."""
    if SEASON in ("inverno", "estate"):
        return SEASON
    if mean is not None and mean <= HEAT_BELOW:
        return "inverno"
    if mean is not None and mean >= COOL_ABOVE:
        return "estate"
    if prev in ("inverno", "estate"):
        return prev
    md = (today.month, today.day)
    return "inverno" if md >= (10, 15) or md <= (4, 15) else "estate"


class AqaraNotConfigured(RuntimeError):
    """Credenziali Aqara assenti: è una configurazione mancante (o una scelta), NON un guasto —
    quindi niente notifica d'allarme, si passa semplicemente alla sorgente successiva."""


def _token_key():
    """Chiave di cifratura derivata dall'app key (che sta nei Secrets): nessun segreto in più
    da gestire, e il file nel repo pubblico resta illeggibile."""
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(AQARA_APP_KEY.encode()).digest()))


def load_aqara_token():
    """Token salvato (cifrato) nel repo. {} se assente, illeggibile o cifrato con altra chiave."""
    try:
        return json.loads(_token_key().decrypt(open(AQARA_TOKEN_FILE, "rb").read()).decode())
    except Exception:
        return {}


def save_aqara_token(tok):
    """Persiste il token cifrato: ogni refresh invalida il precedente, quindi il nuovo
    DEVE essere salvato (imparato a spese nostre il 07/08)."""
    try:
        open(AQARA_TOKEN_FILE, "wb").write(_token_key().encrypt(json.dumps(tok).encode()))
    except Exception as e:
        print("   ⚠️ salvataggio token Aqara fallito:", e)


def _aqara_headers(token=""):
    """Firma Aqara Open API v3: MD5 di [Accesstoken=..&]Appid=..&Keyid=..&Nonce=..&Time=..+AppKey,
    tutto minuscolo."""
    now = str(int(time.time() * 1000))
    raw = ((f"Accesstoken={token}&" if token else "")
           + f"Appid={AQARA_APP_ID}&Keyid={AQARA_KEY_ID}&Nonce={now}&Time={now}{AQARA_APP_KEY}")
    h = {"Appid": AQARA_APP_ID, "Keyid": AQARA_KEY_ID, "Nonce": now, "Time": now,
         "Sign": hashlib.md5(raw.lower().encode()).hexdigest(),
         "Lang": "en", "Content-Type": "application/json"}
    if token:
        h["Accesstoken"] = token
    return h


def _aqara_call(intent, data, token=""):
    r = requests.post(AQARA_EP, headers=_aqara_headers(token),
                      data=json.dumps({"intent": intent, "data": data}), timeout=20).json()
    if r.get("code") != 0:
        raise RuntimeError(f"Aqara {intent}: {r.get('code')} {r.get('message')}")
    return r.get("result")


def aqara_readings():
    """Legge i sensori dal cloud Aqara con l'Open API v3 firmata (progetto approvato).
    Il refresh token è riutilizzabile, quindi non serve persistere nulla: a ogni giro
    si ottiene un access token fresco. Niente SDK (l'app della libreria è stata revocata)."""
    if not (AQARA_APP_ID and AQARA_KEY_ID and AQARA_APP_KEY):
        raise AqaraNotConfigured("credenziali Aqara non configurate")
    saved = load_aqara_token()
    tok = saved.get("accessToken")
    # rinnova solo quando serve (l'access token dura ~30 giorni): ogni refresh invalida il
    # precedente, quindi il nuovo va SEMPRE persistito.
    if not tok or time.time() > float(saved.get("expiresAt", 0)) - 86400:
        rt = saved.get("refreshToken") or AQARA_REFRESH_TOKEN
        if not rt:
            raise RuntimeError("Aqara: nessun refresh token disponibile")
        res = _aqara_call("config.auth.refreshToken", {"refreshToken": rt}) or {}
        tok = res.get("accessToken")
        if not tok:
            raise RuntimeError("Aqara: refresh token rifiutato")
        save_aqara_token({"accessToken": tok, "refreshToken": res.get("refreshToken") or rt,
                          "expiresAt": time.time() + float(res.get("expiresIn") or 2592000)})
        print("   (token Aqara rinnovato e salvato)")
    res = _aqara_call("query.resource.value",
                      {"resources": [{"subjectId": did, "resourceIds": [RES_TEMP, RES_HUM]}
                                     for did in SENSOR_NAMES]}, token=tok) or []
    vals, vecchi = {}, set()
    for item in res:
        vals.setdefault(item["subjectId"], {})[item["resourceId"]] = item.get("value")
        ts = item.get("timeStamp")
        if ts and time.time() - float(ts) / 1000 > AQARA_MAX_AGE:
            vecchi.add(item["subjectId"])
    out = {}
    for did, v in vals.items():
        if did in vecchi:
            # Aqara ridà l'ultimo valore anche di un sensore scarico da mesi: non va usato
            print(f"   (sensore {did[-6:]}: ultima lettura Aqara troppo vecchia → ignorato)")
            continue
        t, h = v.get(RES_TEMP), v.get(RES_HUM)
        if t is not None:
            out[did] = {"temp": int(t) / 100, "hum": (int(h) / 100 if h is not None else None)}
    return out


def fg_login():
    body = json.dumps({"user": {"email": os.environ["FGLAIR_EMAIL"], "password": os.environ["FGLAIR_PASSWORD"],
                                "application": {"app_id": APP_ID, "app_secret": APP_SECRET}}})
    tok = requests.post(SIGNIN_URL, headers={"Content-Type": "application/json"}, data=body, timeout=25).json().get("access_token")
    if not tok:
        raise RuntimeError("Login FGLair fallito")
    return {"Content-Type": "application/json", "Authorization": "auth_token " + tok}


def fg_props(H, dsn):
    # auto-ritenta sui blip transitori del cloud Ayla (read timeout, risposta non-JSON)
    def _go():
        data = requests.get(PROPS_URL.format(dsn=dsn), headers=H, timeout=20).json()
        return {p["property"]["name"]: {"key": p["property"]["key"], "value": p["property"]["value"]}
                for p in data if isinstance(p, dict) and "property" in p}
    return with_retry(_go, what=f"props {dsn[-4:]}")


def fg_set(H, key, value):
    def _go():
        return requests.post(SET_URL.format(key=key), headers=H,
                             data=json.dumps({"datapoint": {"value": str(value)}}), timeout=20).status_code
    return with_retry(_go, what="set")


def load_emergency():
    """Legge emergency.json (file locale nel repo checked-out). {} se assente/illeggibile."""
    try:
        return json.load(open(EMERGENCY_FILE))
    except Exception:
        return {}


def emergency_mode(d=None):
    """Ritorna 'off' / 'safe' se c'è un'emergenza ANCORA attiva (now < until), altrimenti None.
    Fail-safe: qualsiasi errore/scadenza → None (funzionamento normale)."""
    if d is None:
        d = load_emergency()
    try:
        if d.get("mode") in ("off", "safe") and now_it().timestamp() < float(d.get("until", 0)):
            return d["mode"]
    except Exception:
        pass
    return None


def load_autostate():
    try:
        return json.load(open(AUTOSTATE_FILE))
    except Exception:
        return {}


def save_autostate(d):
    json.dump(d, open(AUTOSTATE_FILE, "w"))


def control_room(room, readings, H, autostate, actions, emerg, away, target, heat=False):
    """Gestisce UNA stanza, isolata. Gerarchia: EMERGENZA > OVERRIDE MANUALE (sticky, fino a
    ▶️ Comfort) > NOTTE cameretta (solo ventola) > VIA di casa (mantenimento) > COMFORT dolce+dry.
    heat=True (inverno): il COMFORT scalda verso target invece di raffrescare, senza dry.
    Ritorna True se l'EMERGENZA ha dovuto rimettere a posto una mossa manuale."""
    dsn = room["dsn"]
    p = fg_props(H, dsn)
    cur_mode = p["operation_mode"]["value"]
    cur_sp_raw = p["adjust_temperature"]["value"]
    cur_sp = cur_sp_raw / 10
    _int = p.get("display_temperature", {}).get("value")
    STATO_CLIMI[dsn] = {"modo": MODE.get(cur_mode, str(cur_mode)), "setpoint": cur_sp,
                        "ventola": p.get("fan_speed", {}).get("value"), "interna": (_int - 5000) / 100 if _int else None}
    r = readings.get(room["sensor"])
    if r:
        temp = r["temp"]; hum = r.get("hum"); src = "Aqara"
    else:
        # FALLBACK: Aqara giù → temperatura interna del clima (display_temperature); niente umidità.
        dt = p.get("display_temperature", {}).get("value")
        temp = (dt - 5000) / 100 if dt else None
        hum = None; src = "clima"
        if temp is None:
            print(f"[{room['name']}] nessuna temperatura (Aqara giù + display assente), salto.")
            return False
    print(f"\n[{room['name']}] reale={temp:.1f}°C ({src}) | clima: {MODE.get(cur_mode)} @ {cur_sp:.1f}°C")
    st = autostate.get(dsn, {})

    def remember(mode, sp_raw, manual=False):
        autostate[dsn] = {"mode": mode, "sp": sp_raw, "manual": manual}

    # 1) EMERGENZA (off/safe) — vince su tutto. Ritorna True se ha annullato una mossa manuale.
    if emerg == "off":
        reverted = cur_mode != OFF
        if reverted:
            print("   🆘 emergenza: spengo")
            if not DRY_RUN: fg_set(H, p["operation_mode"]["key"], OFF)
        # il manuale resta manuale: alla scadenza l'automatico non deve accendere da solo (visto 23/11 21:30)
        remember(OFF, cur_sp_raw, manual=bool(st.get("manual")))
        return reverted
    if emerg == "safe":
        if room.get("always_off"):   # la cameretta non si accende nemmeno in modalità sicura
            reverted = cur_mode != OFF
            if reverted:
                print("   🆘 sicura: cameretta resta spenta")
                if not DRY_RUN: fg_set(H, p["operation_mode"]["key"], OFF)
            remember(OFF, cur_sp_raw)
            return reverted
        sp_raw = int(SAFE_TARGET * 10); changed = []
        if cur_mode != COOL:
            if not DRY_RUN: fg_set(H, p["operation_mode"]["key"], COOL)
            changed.append("cool")
        if cur_sp_raw != sp_raw:
            if not DRY_RUN: fg_set(H, p["adjust_temperature"]["key"], sp_raw)
            changed.append(f"{SAFE_TARGET:g}°")
        if p.get("fan_speed", {}).get("value") != FAN_QUIET:
            if not DRY_RUN: fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
            changed.append("quiet")
        if p.get("af_vertical_swing", {}).get("value"):
            if not DRY_RUN: fg_set(H, p["af_vertical_swing"]["key"], 0)
            changed.append("alette su")
        if "af_vertical_direction" in p and p["af_vertical_direction"]["value"] != 1:
            if not DRY_RUN: fg_set(H, p["af_vertical_direction"]["key"], 1)
        if changed:
            print(f"   🆘 modalità sicura → {', '.join(changed)}")
        remember(COOL, sp_raw)
        return bool(changed)

    # 1b) SPEGNIMENTO DEL MATTINO — vince anche sul manuale: serve proprio a chi accende e si dimentica.
    #     Poi la stanza resta spenta come se l'avesse spenta lui (manuale), altrimenti l'automatico
    #     invernale la riaccenderebbe al giro dopo. Segnato anche se era già spenta: chi accende dopo
    #     le 8:30 non viene toccato. La voce inizia con "_", così ▶️ Auto (comfort_reset) la conserva.
    adesso = now_it()
    ora = adesso.hour + adesso.minute / 60
    fatti = autostate.setdefault("_spento_mattina", {})
    oggi = adesso.date().isoformat()
    if (MORNING_OFF is not None and MORNING_OFF <= ora < MORNING_OFF + MORNING_OFF_SPAN
            and fatti.get(dsn) != oggi):
        if cur_mode == HEAT and ((st.get("manual") is False and st.get("mode") == cur_mode
                                  and st.get("sp") == cur_sp_raw)
                                 or (heat and room.get("termostato") and not st)):
            # in automatico (stato uguale a quello che il ponte ha impostato): decide la regia (4/12).
            # Anche la cameretta d'inverno senza memoria: il termostato la azzera quando il cloud rifiuta un comando.
            print("   🌅 8:30: stanza in automatico, la lascio alla regia")
            fatti[dsn] = oggi
        elif cur_mode == HEAT:
            codice = 200 if DRY_RUN else fg_set(H, p["operation_mode"]["key"], OFF)
            if not 200 <= codice < 300:
                raise RuntimeError(f"spegnimento del mattino rifiutato ({codice})")   # riprova al giro dopo
            print("   🌅 spegnimento del mattino")
            fatti[dsn] = oggi
            remember(OFF, cur_sp_raw, manual=True)
            actions.append(f"{room['name']}: caldo spento (spegnimento delle {int(MORNING_OFF)}:{round(MORNING_OFF % 1 * 60):02d})")
            return False
        fatti[dsn] = oggi

    # 1c) RITORNO SERALE IN AUTOMATICO — d'inverno, nella stanza col termostato. Un manuale rimasto dal giorno
    #     si azzera come fa ▶️ Auto (comfort_reset): via la memoria, e il termostato decide già in questo giro.
    #     Una volta a sera, segnato anche se era già in automatico: un cambio a mano fatto dopo resta rispettato.
    #     L'emergenza è gestita sopra e vince. La sera si conta dall'ora di inizio (vale anche oltre mezzanotte).
    if heat and room.get("termostato") and AUTO_SERA is not None:
        sere = autostate.setdefault("_auto_sera", {})
        sera = (adesso - timedelta(hours=AUTO_SERA)).date().isoformat()
        if in_window(ora, AUTO_SERA, (AUTO_SERA + AUTO_SERA_SPAN) % 24) and sere.get(dsn) != sera:
            sere[dsn] = sera
            if st.get("manual"):
                autostate.pop(dsn, None)
                st = {}
                print("   🌙 sera: torna in automatico per la notte")
                actions.append(f"{room['name']}: torna in automatico per la notte "
                               f"({int(AUTO_SERA)}:{round(AUTO_SERA % 1 * 60):02d})")

    # 1d) SOCCORSO NOTTURNO DELLA CAMERETTA (20/12/2026): di notte, in manuale senza caldo e con la stanza sotto la
    #     soglia, torna in automatico come con ▶️ Auto e il termostato qui sotto accende il caldo con le alette in alto.
    #     Una volta per notte (la notte si conta dalla sera); un manuale nato in questo stesso giro aspetta il giro dopo.
    alette_accensione = ALETTE_EVA
    if (heat and room.get("termostato") and st.get("manual") and src == "Aqara" and cur_mode != HEAT
            and in_window(ora, SOCCORSO_DA, SOCCORSO_A) and temp < soglia_soccorso_eva()):
        notte = (adesso - timedelta(hours=SOCCORSO_A)).date().isoformat()
        if autostate.get("_soccorso_eva") != notte:
            autostate["_soccorso_eva"] = notte
            autostate.pop(dsn, None)
            st = {}
            alette_accensione = SOCCORSO_ALETTE
            gradi = f"{temp:.1f}".replace(".", ",")
            massimo = f"{EVA_MAX:g}".replace(".", ",")
            print(f"   🆘 soccorso notturno: stanza {gradi}° in manuale senza caldo → torna in automatico, alette in alto")
            actions.append(f"{room['name']}: {gradi}° col clima spento a mano → riaccendo il caldo piano, alette in alto, "
                           f"fino a {massimo}° (una volta per notte: se lo rispegni, stanotte resta spento)")

    # 2) OVERRIDE MANUALE STICKY — resta finché non si preme ▶️ Comfort (comfort.yml azzera il flag).
    if st.get("manual"):
        print("   ✋ override manuale attivo (▶️ Auto per riprendere) → non intervengo")
        return False
    # rilevo un cambio a mano (telecomando o bot): stato ≠ ultimo impostato dall'automatismo.
    # In dry il clima riporta un setpoint suo → lì confronto solo il modo.
    if st.get("mode") is not None and (cur_mode != st["mode"]
                                       or (st["mode"] != DRY and cur_sp_raw != st["sp"])):
        remember(cur_mode, cur_sp_raw, manual=True)
        print("   ✋ cambio manuale → resta finché non premi ▶️ Auto")
        actions.append(f"{room['name']}: override manuale (resta fino a ▶️ Auto)")
        return False

    # 3) CAMERETTA: d'estate mai raffrescata dall'automatismo. Nella fascia dry_window controlla solo
    #    l'umidità (dry, che non raffredda); fuori fascia e ad aria asciutta resta spenta.
    #    D'inverno invece si scalda come le altre stanze: per tenerla spenta si usa ⛔ Spegni (sticky).
    if room.get("always_off") and not heat:
        win = room.get("dry_window")
        h = now_it().hour + now_it().minute / 60
        if win and hum is not None and in_window(h, win[0], win[1]) and hum >= RH_DAY_MAX:
            if cur_mode != DRY:
                print(f"   💧 cameretta: umidità {hum:.0f}% → dry (non raffredda)")
                if not DRY_RUN:
                    fg_set(H, p["operation_mode"]["key"], DRY)
                    fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
                actions.append(f"{room['name']}: umidità {hum:.0f}% → dry")
            remember(DRY, cur_sp_raw)
            return False
        # in dry con umidità ancora nella zona d'isteresi (tra RH_DRY_OFF e RH_DAY_MAX): lascia finire
        if (cur_mode == DRY and st.get("mode") == DRY and win and hum is not None
                and in_window(h, win[0], win[1]) and hum > RH_DRY_OFF):
            print(f"   💧 cameretta: dry in corso (umidità {hum:.0f}%)")
            remember(DRY, cur_sp_raw)
            return False
        if cur_mode != OFF:
            print("   🛏️ cameretta → spenta (l'automatismo non la accende mai)")
            if not DRY_RUN: fg_set(H, p["operation_mode"]["key"], OFF)
            actions.append(f"{room['name']}: spenta")
        remember(OFF, cur_sp_raw)
        return False

    # 4) VIA DI CASA → mantenimento: raffresca solo se troppo caldo, altrimenti spento (dormiente finché PRESENCE_ENABLED=false)
    if away:
        sp_raw = int(round_half(MAINTENANCE_MAX) * 10)
        if temp > MAINTENANCE_MAX:
            if cur_mode != COOL or cur_sp_raw != sp_raw:
                print(f"   🛰️ via: mantenimento → cool {MAINTENANCE_MAX:g}°")
                if not DRY_RUN:
                    fg_set(H, p["operation_mode"]["key"], COOL)
                    fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
                    fg_set(H, p["adjust_temperature"]["key"], sp_raw)
                actions.append(f"{room['name']}: via → mantenimento {MAINTENANCE_MAX:g}°")
            remember(COOL, sp_raw)
        else:
            if cur_mode != OFF:
                print("   🛰️ via: in banda → spengo")
                if not DRY_RUN: fg_set(H, p["operation_mode"]["key"], OFF)
                actions.append(f"{room['name']}: via → spento")
            remember(OFF, cur_sp_raw)
        return False

    # 5) COMFORT dolce verso target + umidità (dry quando l'umidità è disponibile)
    error = temp - target
    if heat:
        if room.get("termostato"):
            # REGIA D'INVERNO DELLA CAMERETTA: niente avvisi Telegram per le accensioni (sarebbero 2-4 a notte),
            # solo log e registro; gli unici avvisi sono i due del sensore (manca / è tornato). Il manuale e
            # l'emergenza sono già stati gestiti sopra.
            sp_eva = setpoint_eva(adesso)   # 26 di notte, quello della sera dalle 21 all'1 (porta chiusa, 15/12)
            sp_raw = int(round(sp_eva * 10))
            prova = "[PROVA] " if DRY_RUN else ""

            def fg(chiave, valore):
                """Comando al clima: codice HTTP (200 in prova, senza chiamare il cloud). Un'eccezione a metà
                sequenza azzera la memoria come un rifiuto, così il giro dopo non vede un «comando a mano»."""
                if DRY_RUN:
                    return 200
                try:
                    return fg_set(H, p[chiave]["key"], valore)
                except Exception:
                    autostate.pop(dsn, None)
                    raise

            def rifiutato(codice, cosa):
                """True se il cloud ha rifiutato il comando (stesso criterio dell'8:30). Allora si azzera la memoria
                della stanza come fa ▶️ Auto (comfort_reset): il giro dopo rivaluta da zero, senza scambiare lo stato
                a metà per un comando a mano."""
                if 200 <= codice < 300:
                    return False
                print(f"   ⚠️ termostato: {cosa} rifiutato dal cloud ({codice}): azzero la memoria della stanza, riprovo al giro dopo")
                autostate.pop(dsn, None)
                return True

            def accendi_caldo():
                """Caldo a sp_eva (setpoint_eva) con ventola minima e alette verso il basso (ALETTE_EVA, dall'8/12/2026: in alto
                l'aria calda restava al soffitto e il getto scendeva sul letto davanti). False se modo o setpoint
                sono stati rifiutati. Le alette si mettono solo all'accensione: un ritocco col telecomando resta.
                Nel soccorso notturno (1d) le alette vanno in alto (SOCCORSO_ALETTE) qualunque sia ALETTE_EVA."""
                if rifiutato(fg("operation_mode", HEAT), "accensione del caldo"):
                    return False
                fg("fan_speed", FAN_QUIET)
                if rifiutato(fg("adjust_temperature", sp_raw), "setpoint"):
                    return False
                if "af_vertical_swing" in p:
                    fg("af_vertical_swing", 0)
                if "af_vertical_direction" in p:
                    fg("af_vertical_direction", alette_accensione)
                return True

            if src == "clima":
                # Senza il sensore della stanza la temperatura viene dal display del clima, che nei dati di produzione
                # è congelato (20,0 in 50 letture su 55 mentre la stanza andava da 17,9 a 19,7): il termostato non
                # può usarla. Si lascia il caldo fisso a 22 e decide il termostato del clima, finché il sensore non torna.
                if not autostate.get("_eva_senza_sensore"):
                    autostate["_eva_senza_sensore"] = True
                    notify(f"{prova}🧸 Cameretta: il sensore della stanza non risponde. Il clima tiene il caldo a "
                           f"{sp_eva:g}° col suo termostato finché il sensore non torna.")
                print(f"   termostato: senza sensore della stanza → caldo fisso a {sp_eva:g}°")
                if cur_mode != HEAT:
                    if not accendi_caldo():
                        return False
                elif cur_sp_raw != sp_raw:
                    if rifiutato(fg("adjust_temperature", sp_raw), "setpoint"):
                        return False
                remember(HEAT, sp_raw)
                return False
            if autostate.pop("_eva_senza_sensore", None):
                notify(f"{prova}✅ Cameretta: sensore di nuovo attivo, riprende il termostato "
                       f"{f'{EVA_MIN:g}'.replace('.', ',')}–{f'{EVA_MAX:g}'.replace('.', ',')}°.")
            if temp < EVA_MIN and cur_mode != HEAT:
                print(f"   termostato: stanza {temp:.1f}° < {EVA_MIN:g} → caldo {sp_eva:g}°")
                if not accendi_caldo():
                    return False
                remember(HEAT, sp_raw)
                return False
            if temp > EVA_MAX and cur_mode != OFF:
                print(f"   termostato: stanza {temp:.1f}° > {EVA_MAX:g} → spengo")
                if rifiutato(fg("operation_mode", OFF), "spegnimento"):
                    return False
                remember(OFF, cur_sp_raw)
                return False
            # in fascia: resta acceso o spento com'è, ma solo in caldo a 22 o spento
            if cur_mode not in (HEAT, OFF):
                print(f"   termostato: in fascia con {MODE.get(cur_mode)} → spengo")
                if rifiutato(fg("operation_mode", OFF), "spegnimento"):
                    return False
                remember(OFF, cur_sp_raw)
                return False
            if cur_mode == HEAT and cur_sp_raw != sp_raw:
                print(f"   termostato: setpoint {cur_sp_raw / 10:.1f} → {sp_eva:g}")
                if rifiutato(fg("adjust_temperature", sp_raw), "setpoint"):
                    return False
            print(f"   termostato: stanza {temp:.1f}° (fascia {EVA_MIN:g}–{EVA_MAX:g}), clima {MODE.get(cur_mode)}")
            remember(cur_mode, sp_raw if cur_mode == HEAT else cur_sp_raw)
            return False
        # INVERNO (7/11, richiesta di Alessandro): caldo FISSO a TARGET_WINTER sul clima, che regola
        # col suo sensore; il ponte non insegue la stanza. Ventola minima e alette tutte in alto si
        # mettono solo all'accensione: un ritocco a mano di ventola/alette resta (non è override).
        sp_raw = int(min(HEAT_SP_MAX, max(HEAT_SP_MIN, round_half(target))) * 10)
        if cur_mode != HEAT:
            print(f"   avvio caldo {sp_raw / 10:.1f}°C")
            if not DRY_RUN:
                fg_set(H, p["operation_mode"]["key"], HEAT)
                fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
                fg_set(H, p["adjust_temperature"]["key"], sp_raw)
                if "af_vertical_swing" in p:
                    fg_set(H, p["af_vertical_swing"]["key"], 0)
                if "af_vertical_direction" in p:
                    fg_set(H, p["af_vertical_direction"]["key"], 1)   # 1 = alette tutte in alto
            actions.append(f"{room['name']}: acceso caldo {sp_raw / 10:.1f}°C")
        elif cur_sp_raw != sp_raw:
            print(f"   caldo: setpoint {cur_sp_raw / 10:.1f} → {sp_raw / 10:.1f}°C")
            if not DRY_RUN:
                fg_set(H, p["adjust_temperature"]["key"], sp_raw)
        else:
            print(f"   caldo a {sp_raw / 10:.1f}°C (stanza {temp:.1f}°C)")
        remember(HEAT, sp_raw)
        return False
    is_day = in_window(now_it().hour + now_it().minute / 60, DAY_FROM, DAY_TO)
    if cur_mode == DRY and st.get("mode") == DRY:
        # esce dal dry se l'aria è asciutta, o se la stanza si scalda troppo (guardia)
        if (hum is not None and hum <= RH_DRY_OFF) or error >= (HOT_GUARD if is_day else 1.0):
            new_sp = min(SETPOINT_MAX, max(SETPOINT_MIN, round_half(target)))
            why = "umidità ok" if (hum is not None and hum <= RH_DRY_OFF) else "temperatura risalita"
            print(f"   💧→❄️ {why} → torno cool {new_sp:.1f}°C")
            if not DRY_RUN:
                fg_set(H, p["operation_mode"]["key"], COOL)
                fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
                fg_set(H, p["adjust_temperature"]["key"], int(new_sp * 10))
                actions.append(f"{room['name']}: {why} → cool {new_sp:.1f}°C")
            remember(COOL, int(new_sp * 10))
        else:
            print("   💧 dry attivo" + (f" (umidità {hum:.0f}%)" if hum is not None else ""))
            remember(DRY, cur_sp_raw)
        return False
    # di giorno l'umidità ha la precedenza (dry appena sopra RH_DAY_MAX, anche se tiepido);
    # di notte serve sia aria molto umida sia temperatura già a posto.
    if cur_mode == COOL and hum is not None and (
            (is_day and hum >= RH_DAY_MAX and error < HOT_GUARD)
            or (not is_day and hum >= RH_DRY_ON and error <= 0.5)):
        print(f"   ❄️→💧 umidità {hum:.0f}% → dry")
        if not DRY_RUN:
            fg_set(H, p["operation_mode"]["key"], DRY)
            fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
            actions.append(f"{room['name']}: umidità {hum:.0f}% → dry")
        remember(DRY, cur_sp_raw)
        return False
    if cur_mode != COOL:
        new_sp = min(SETPOINT_MAX, max(SETPOINT_MIN, round_half(target)))
        print(f"   avvio cool {new_sp:.1f}°C")
        if not DRY_RUN:
            fg_set(H, p["operation_mode"]["key"], COOL)
            fg_set(H, p["fan_speed"]["key"], FAN_QUIET)
            fg_set(H, p["adjust_temperature"]["key"], int(new_sp * 10))
            actions.append(f"{room['name']}: acceso cool {new_sp:.1f}°C")
        remember(COOL, int(new_sp * 10))
    elif abs(error) <= DEADZONE:
        print(f"   stabile a {temp:.1f}°C")
        remember(COOL, cur_sp_raw)
    else:
        new_sp = min(SETPOINT_MAX, max(SETPOINT_MIN, round_half(cur_sp + (-STEP if error > 0 else STEP))))
        print(f"   {temp:.1f} vs {target:.1f} → setpoint {new_sp:.1f}°C")
        if not DRY_RUN and int(new_sp * 10) != cur_sp_raw:
            fg_set(H, p["adjust_temperature"]["key"], int(new_sp * 10))
        remember(COOL, int(new_sp * 10))
    return False


def main():
    actions = []
    print(f"== Ponte CLOUD @ {now_it():%H:%M} IT (DRY_RUN={DRY_RUN}) ==")
    try:
        anyone = read_presence()[0] if PRESENCE_ENABLED else True
        away = PRESENCE_ENABLED and not anyone   # 'via di casa' → mantenimento (dormiente finché presenza OFF)
        out = outdoor_temp()
        autostate = load_autostate()
        prev_season = autostate.get("_season")
        mean = outdoor_mean_today() if SEASON == "auto" else None
        season = pick_season(prev_season, mean, now_it().date())
        heat = season == "inverno"
        if heat:
            target = TARGET_WINTER   # niente cap anti-shock: scaldare a 21 con 0° fuori è normale
        else:
            target = COMFORT_TARGET if out is None else max(COMFORT_TARGET, out - MAX_DELTA)
        stato = ("presenza OFF (comfort sempre)" if not PRESENCE_ENABLED
                 else ("VIA → mantenimento" if away else "a casa → comfort"))
        print(f"Presenza: {stato} | esterno: {out}°C (media oggi {mean}) | stagione: {season} "
              f"({SEASON}) | target comfort: {target:.1f}°C")

        em = load_emergency()
        emerg = emergency_mode(em)
        if emerg:
            until = datetime.fromtimestamp(float(em.get("until", 0)), TZ_ROME).strftime("%d/%m %H:%M")
            print(f"🆘 EMERGENZA ATTIVA: {emerg} (fino a {until}) — bypass dell'automatismo normale")

        # Sensori: solo il cloud Aqara (tutto online). Se non risponde, ripiego d'emergenza sul clima, con avviso.
        STATO_CLIMI.clear()
        readings = {}
        aqara_skipped = True
        if not AQARA_ENABLED:
            aqara_ok = False
            print("Aqara disattivato → temperatura interna dei climi")
        else:
            aqara_skipped = False   # tentiamo davvero il cloud: un fallimento va notificato
            try:
                readings = with_retry(aqara_readings, what="lettura Aqara")
                aqara_ok = True
                print("Aqara:", {k[-6:]: f"{v['temp']:.1f}°C/{v['hum']:.0f}%" if v['hum'] else f"{v['temp']:.1f}°C" for k, v in readings.items()})
            except AqaraNotConfigured:
                readings = {}; aqara_ok = False; aqara_skipped = True   # nessun allarme
                print("Aqara non configurato (mancano i secrets) → temperatura interna dei climi")
            except Exception as e:
                readings = {}; aqara_ok = False
                print(f"⚠️ Aqara non raggiungibile ({e}) → fallback temperatura interna clima")

        # pubblica temperature/umidità per il bot Telegram (sensors.json nel repo)
        try:
            rooms_out = []
            for did, name in SENSOR_NAMES.items():
                v = readings.get(did)
                if v:
                    rooms_out.append({"name": name, "t": round(v["temp"], 1),
                                      "h": (round(v["hum"]) if v["hum"] is not None else None)})
            json.dump({"updated": now_it().strftime("%H:%M"), "rooms": rooms_out, "season": season,
                       "target": round(target, 1),   # target del Comfort: lo mostra la pagina Clima della bacheca
                       "emergency": {"mode": emerg or "none", "until": em.get("until", 0)}}, open("sensors.json", "w"))
        except Exception as e:
            print("sensors.json err:", e)

        H = with_retry(fg_login, what="login FGLair")

        # Notifica il cambio di stagione (non al primo avvio, quando non c'è memoria da confrontare)
        if prev_season in ("inverno", "estate") and season != prev_season:
            notify(f"🔥 Inverno: Auto ora scalda a {target:g}°" if heat
                   else f"❄️ Estate: Auto torna a raffrescare a {target:g}°")
        autostate["_season"] = season

        # Notifica quando un'emergenza è APPENA scaduta (transizione attiva → spenta)
        if autostate.get("_emergency") in ("off", "safe") and emerg is None:
            if any(autostate.get(r["dsn"], {}).get("manual") for r in ROOMS):
                notify("✅ Emergenza terminata. Le stanze in manuale restano come sono: ▶️ Auto per l'automatico.")
            else:
                notify("✅ Emergenza terminata: l'automatismo del clima è ripreso normalmente.")
        autostate["_emergency"] = emerg or "none"

        # Notifica una sola volta l'ingresso/uscita dalla modalità degradata (Aqara giù → sensore interno clima).
        # Se Aqara è disattivato di proposito non c'è nulla da notificare.
        if aqara_skipped:
            pass
        elif not aqara_ok and not autostate.get("_aqara_down"):
            notify("⚠️ Sensori Aqara non raggiungibili: uso la temperatura interna dei condizionatori "
                   "(niente umidità/dry, niente monitoraggio Camera/Bagno) finché non tornano.")
        elif aqara_ok and autostate.get("_aqara_down"):
            notify("✅ Sensori Aqara di nuovo raggiungibili.")
        autostate["_aqara_down"] = (not aqara_ok)
        emergency_reverted = False  # True se l'emergenza ha dovuto rimettere a posto una mossa manuale

        # Stanze gestite in ISOLAMENTO: un errore (es. blip cloud Ayla su un dsn)
        # non blocca l'altra stanza — si salta solo quella per questo giro.
        room_errors = []
        for room in ROOMS:
            try:
                if control_room(room, readings, H, autostate, actions, emerg, away, target, heat=heat):
                    emergency_reverted = True
            except Exception as e:
                print(f"   ⚠️ [{room['name']}] errore stanza: {e}")
                room_errors.append(f"{room['name']}: {e}")

        try:   # un'eccezione qui non deve saltare save_autostate e il commit del giro (la cameretta risulterebbe «manuale»)
            sens_eva = next(r["sensor"] for r in ROOMS if r["name"] == "CAMERA")
            deum = leggi_deumidificatore(autostate, umid_stanza=(readings.get(sens_eva) or {}).get("hum"))
        except Exception as e:
            print(f"⚠️ deumidificatore: errore imprevisto: {type(e).__name__}: {e}")
            deum = None
        try:   # sensors.json è già scritto (prima del login FGLair): aggiungo lo stato del deumidificatore
            with open("sensors.json") as f:
                pub = json.load(f)
            pub["deumidificatore"] = deum.per_json() if deum else None
            with open("sensors.json", "w") as f:
                json.dump(pub, f)
        except Exception as e:
            print("sensors.json (deumidificatore) err:", e)

        if not DRY_RUN:
            save_autostate(autostate)

        # registro delle temperature: mai bloccare il giro per un errore qui
        try:
            scrivi_registro(now_it(), riga_registro(
                now_it(), stagione=season, target=target, emergenza=emerg or "none", esterno=out, esterno_media=mean,
                fonte="aqara" if readings else "nessuno",
                readings=readings, stati=STATO_CLIMI, autostate=autostate, deum=deum))
        except Exception as e:
            print("registro err:", e)

        if emergency_reverted:
            until = datetime.fromtimestamp(float(em.get("until", 0)), TZ_ROME).strftime("%d/%m alle %H:%M")
            label = "Tutto spento" if emerg == "off" else "Modalità sicura"
            notify(("[PROVA] " if DRY_RUN else "") +
                   f"🆘 Emergenza «{label}» attiva fino al {until}: ho riportato i climi allo stato di emergenza.\n"
                   f"Finché è attiva i climi restano così; si toglie con ▶️ Auto di tutta la casa.")
        elif actions:
            notify("🌡️ " + ("[PROVA] " if DRY_RUN else "") + " | ".join(actions))
        if room_errors:
            notify("⚠️ Ponte clima: errore su " + " | ".join(room_errors) +
                   " — le altre stanze sono state gestite; riprovo al prossimo giro.")
        print("\nFine ciclo.")
    except Exception as e:
        notify(f"⚠️ Ponte clima ERRORE: {e}")
        raise


if __name__ == "__main__":
    main()
