# -*- coding: utf-8 -*-
"""Deumidificatore Midea della cameretta (app SmartHome): stato e comandi via cloud.

Usa midea-beautiful-air 0.10.7 con tre adattamenti al cloud della nuova app SmartHome, trovati nelle prove
del 4/12/2026 (~/clima-bridge/DESIGN-DEUMIDIFICATORE-EVA.md):
- app «MSmartHome» (NetHome Plus e Midea Air non conoscono l'account: 3102);
- device_id nostro e fisso: quello della libreria è uguale per tutti i suoi utenti → 65027;
- /v1/appliance/transparent/send con «applianceCode», «reqId» e «uid»: il server ammette solo 18 campi e
  rifiuta «applianceId» e «appVNum».
Accesso e lettura si iniettano (connetti, leggi), così i test non toccano il cloud.

Sessione riusata (5/12/2026): ogni accesso a Midea fa arrivare sul telefono la notifica «è stato effettuato
l'accesso». Dopo un accesso si può salvare lo stato della sessione (esporta_sessione) e al giro dopo ripristinarlo
(_ripristina_vero) senza rifare il login. Nella libreria 0.10.7 per la sessione «proxied» (MSmartHome) servono solo:
la risposta del login (uid, accessToken, randomData, mdata.accessToken), l'id d'accesso (_login_id) e la regione
(_country_code, _id_adapt); la chiave dei dati si ricava dall'accessToken (set_access_token). La password non serve.
Il file con la sessione sta nel repo (pubblico): solo cifrato, con chiave derivata da un segreto forte più la password Midea.
"""
import base64
import hashlib
import json
import threading
from dataclasses import asdict, dataclass

APP = "MSmartHome"
TIPO = "0xa1"
OBIETTIVO_MIN, OBIETTIVO_MAX = 35, 85
# Modo e ventola, coi valori letti sull'apparecchio. NORMALE («Smart») si ferma quando l'aria VICINO a lui è sotto
# l'obiettivo, mentre la stanza resta al 60-67%. FORTE lavora di continuo: il 24/12/2026 stanza dal 70 al 57,5% in 3 ore.
NORMALE = {"modo": 3, "ventola": 40}
FORTE = {"modo": 4, "ventola": 80}
TIMEOUT = 10
# La libreria definisce ERROR_CODE_BUCKET_FULL = 38 (midea.py) ma non lo usa: il suo «tank_full» vale solo
# con tank_level >= 100. Qui il valore è copiato, per non importare la libreria (pesante) già all'avvio del ponte.
ERRORE_TANICA_PIENA = 38
# Indirizzo europeo del cloud della nuova app. Quello della libreria, «mp-prod.appsmb.com», si risolve per regione:
# dal Mac porta a mp-eu-prod, dai server di GitHub (Stati Uniti) a mp-us-prod, che non conosce gli account europei
# e risponde 10004 «user route does not exist» (provato il 5/12). Quindi si parla sempre con l'Europa.
API_EUROPA = "https://mp-eu-prod.appsmb.com/mas/v5/app/proxy?alias="
SESSIONE_FILE = "midea_sessione.enc"
SESSIONE_VERSIONE = 1


@dataclass
class Stato:
    nome: str
    acceso: bool
    umid: int | None
    obiettivo: int | None
    modo: int | None        # 3 di solito è «Smart»
    ventola: int | None     # 40 di solito è «bassa»
    tanica: bool
    notte: bool | None      # modalità notte (sleep)

    def per_json(self):
        return asdict(self)


def device_id(email):
    return hashlib.md5(("clima-bridge:" + email).encode()).hexdigest()[:16]


def credenziali(env):
    """(email, password) dai segreti MIDEA_EMAIL e MIDEA_PASSWORD. Un segreto incollato può portarsi dietro spazi,
    a capo o maiuscole: l'email si ripulisce del tutto; dalla password si tolgono solo gli a capo finali (gli spazi
    potrebbero farne parte)."""
    return env.get("MIDEA_EMAIL", "").strip().lower(), env.get("MIDEA_PASSWORD", "").rstrip("\r\n")


def con_scadenza(funzione, secondi):
    """Esegue funzione() con un tetto di tempo complessivo. Se non finisce in tempo solleva TimeoutError
    (il thread, daemon, viene chiuso all'uscita del processo: non trattiene il job). Se la funzione solleva,
    rilancia la stessa eccezione; altrimenti restituisce il suo valore."""
    esito = {}

    def corpo():
        try:
            esito["valore"] = funzione()
        except BaseException as e:   # va riportata al chiamante, anche se è un'uscita
            esito["errore"] = e

    t = threading.Thread(target=corpo, daemon=True)
    t.start()
    t.join(secondi)
    if t.is_alive():
        raise TimeoutError(f"nessuna risposta in {secondi} s")
    if "errore" in esito:
        raise esito["errore"]
    return esito.get("valore")


def stato_da(nome, s):
    def a(attr):
        try:
            return getattr(s, attr)
        except Exception:            # non tutti i modelli hanno tutto
            return None
    return Stato(nome=nome, acceso=bool(a("running")), umid=a("current_humidity"), obiettivo=a("target_humidity"),
                 modo=a("mode"), ventola=a("fan_speed"), tanica=bool(a("tank_full")) or a("error_code") == ERRORE_TANICA_PIENA, notte=a("sleep_mode"))


def adatta_libreria():
    """Sostituisce MideaCloud.appliance_transparent_send con la versione per il nuovo cloud (una volta)."""
    import midea_beautiful.cloud as mcloud
    from midea_beautiful.exceptions import ProtocolError
    if getattr(mcloud.MideaCloud.appliance_transparent_send, "clima_bridge", False):
        return

    def invia(self, appliance_id, data):
        from secrets import token_hex
        order = self._security.aes_encrypt_string(mcloud._encode_as_csv(data))
        # con «reqId» già presente la libreria non aggiunge i campi della vecchia app (appVNum, …)
        r = self.api_request("/v1/appliance/transparent/send",
                             {"order": order, "funId": "0000", "applianceCode": appliance_id,
                              "reqId": token_hex(16), "uid": self._uid or ""})
        if not isinstance(r, dict) or "reply" not in r:
            raise ProtocolError("risposta del cloud senza «reply»")
        reply = mcloud._decode_from_csv(self._security.aes_decrypt_string(r["reply"]))
        if len(reply) < 50:
            raise ProtocolError(f"risposta troppo corta: {len(reply)} byte")
        return [reply[40:]]

    invia.clima_bridge = True
    mcloud.MideaCloud.appliance_transparent_send = invia


def _costruisci(email, password):
    """MideaCloud per l'app MSmartHome, senza nessuna richiesta di rete, con i nostri limiti e la strada europea.
    Come connect_to_cloud(appname=APP), ma senza fargli fare l'accesso: lì i limiti di tempo sono quelli
    predefiniti della libreria (3 tentativi da ~9 s per ciascuna delle 3 richieste di login) e il giro ha
    4 minuti in tutto. Qui i limiti si impostano PRIMA di qualunque richiesta (anche quelle che la libreria
    fa da sola per rifare l'accesso quando la sessione scade)."""
    import logging
    from midea_beautiful.cloud import MideaCloud
    from midea_beautiful.midea import SUPPORTED_APPS
    adatta_libreria()
    logging.getLogger("midea_beautiful").setLevel(logging.CRITICAL)   # gli errori li riassume il ponte
    app = SUPPORTED_APPS[APP]
    cloud = MideaCloud(appkey=app["appkey"], account=email, password=password, appid=app["appid"],
                       hmac_key=app.get("hmackey"), iot_key=app.get("iotkey"), api_url=API_EUROPA,
                       proxied=app.get("proxied"), sign_key=app["signkey"], pushtoken=None, device_id=device_id(email))
    cloud.max_retries, cloud.request_timeout = 2, 10      # un solo nuovo tentativo
    return cloud


def _connetti_vero(email, password):
    from midea_beautiful.exceptions import CloudAuthenticationError, CloudError
    cloud = _costruisci(email, password)
    try:
        # La rotta dell'account si chiede all'Europa; la libreria poi mette in _api_url il «masUrl» della risposta,
        # che è di nuovo mp-prod (risolto per regione): si rimette l'Europa. authenticate() salta la rotta, perché
        # il paese è già noto, e da lì in poi accesso, elenco e comandi passano tutti da API_EUROPA.
        cloud._get_region()
        cloud._api_url = API_EUROPA
        cloud.authenticate()
    except CloudError as e:
        # Il server ha risposto con un codice d'errore. La libreria riconosce come rifiuto dell'accesso solo
        # 3101/3102/3301, ma il cloud della nuova app usa anche altri codici (10004 «user route does not exist»,
        # 65027 «troppi dispositivi»). Un errore di rete NON arriva qui (sono CloudRequestError/MideaNetworkError/
        # RetryLaterError, che passano invariati). Meglio un'ora di pausa per un errore passeggero che 96 accessi
        # sbagliati al giorno e un account bloccato.
        raise CloudAuthenticationError(e.error_code, e.message, email) from e
    return cloud


def esporta_sessione(cloud):
    """Stato della sessione di un MideaCloud già autenticato, come dict serializzabile JSON (senza password)."""
    return json.loads(json.dumps({"v": SESSIONE_VERSIONE, "account": cloud._account, "login_id": cloud._login_id,
                                  "country_code": cloud._country_code, "id_adapt": cloud._id_adapt,
                                  "session": cloud._session}))


def _ripristina_vero(email, password, sessione):
    """MideaCloud con la sessione salvata, senza accesso e senza richieste di rete. ValueError se la sessione
    non è ripristinabile (struttura sbagliata, altro account, token illeggibile): il chiamante rifà il login."""
    if not isinstance(sessione, dict) or sessione.get("v") != SESSIONE_VERSIONE:
        raise ValueError("sessione Midea di formato sconosciuto")
    if sessione.get("account") != email:
        raise ValueError("sessione Midea di un altro account")
    sess = sessione.get("session")
    if not (isinstance(sess, dict) and sess.get("uid") and sess.get("accessToken") and sess.get("randomData")
            and sessione.get("login_id") and sessione.get("country_code")):
        raise ValueError("sessione Midea incompleta")
    cloud = _costruisci(email, password)
    try:
        # Gli stessi passi di _login_proxied() dopo la risposta del server
        cloud._session = json.loads(json.dumps(sess))
        cloud._uid = str(sess["uid"])
        cloud._header_access_token = (sess.get("mdata") or {}).get("accessToken", "")
        cloud._security.set_access_token(str(sess["accessToken"]), str(sess["randomData"]))
    except Exception as e:      # token non decifrabile, tipi sbagliati…
        raise ValueError(f"sessione Midea illeggibile: {type(e).__name__}") from e
    cloud._login_id = str(sessione["login_id"])
    cloud._country_code = str(sessione["country_code"])
    cloud._id_adapt = str(sessione.get("id_adapt") or "")
    return cloud


def segreto_sessione(*parti):
    """Segreto per cifrare il file della sessione: le parti (es. un segreto casuale del repo e la password Midea)
    unite da «:». None se manca anche una sola parte: senza un segreto forte il file non si usa (mai una chiave
    debole: il repo è pubblico e la password da sola si potrebbe indovinare offline)."""
    return ":".join(parti) if parti and all(parti) else None


def _chiave_sessione(segreto):
    """Chiave Fernet = sha256 del segreto: cambiato un componente (es. la password Midea), la sessione vecchia non
    si legge più (e si rifà l'accesso)."""
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(segreto.encode()).digest()))


def carica_sessione(segreto, percorso=None):
    """Sessione salvata (cifrata) o None se il segreto manca, il file manca, è illeggibile o è cifrato con un altro segreto."""
    if not segreto:
        return None
    try:
        with open(percorso or SESSIONE_FILE, "rb") as f:
            dati = json.loads(_chiave_sessione(segreto).decrypt(f.read()).decode())
        return dati if isinstance(dati, dict) else None
    except Exception:
        return None


def salva_sessione(segreto, sessione, percorso=None):
    """Scrive la sessione cifrata. Senza segreto non scrive nulla (False)."""
    if not segreto:
        return False
    with open(percorso or SESSIONE_FILE, "wb") as f:
        f.write(_chiave_sessione(segreto).encrypt(json.dumps(sessione).encode()))
    return True


def _sessione_non_valida(e):
    """Un errore che con una sessione salvata può voler dire «sessione scaduta»: risposta d'errore del server o
    risposta senza i campi attesi. NON lo sono gli errori di rete, i tempi scaduti, «riprova più tardi», le risposte
    dell'apparecchio illeggibili o l'assenza del deumidificatore: rifare il login non li risolverebbe."""
    from midea_beautiful.exceptions import CloudAuthenticationError, CloudError
    return isinstance(e, (CloudError, CloudAuthenticationError, KeyError, TypeError))


def _leggi_vero(cloud, appliance_id):
    from midea_beautiful.lan import appliance_state
    return appliance_state(cloud=cloud, use_cloud=True, appliance_id=appliance_id,
                           appliance_type=TIPO, retries=2, cloud_timeout=TIMEOUT)


class Deumidificatore:
    """sessione: sessione salvata da riusare (esporta_sessione di un accesso precedente) o None.
    Dopo l'uso: .sessione = sessione da salvare, .nuovo_accesso = True se Midea ha visto un login nuovo
    (nostro o rifatto dalla libreria su sessione scaduta), False se la sessione salvata ha funzionato,
    .sessione_valida = True se il cloud ha accettato la sessione (salvata o nuova) almeno nell'elenco apparecchi."""

    def __init__(self, email, password, connetti=_connetti_vero, leggi=_leggi_vero, sessione=None,
                 ripristina=_ripristina_vero, esporta=esporta_sessione):
        self._email, self._password = email, password
        self._connetti, self._leggi = connetti, leggi
        self._ripristina, self._esporta = ripristina, esporta
        self._sessione_in = sessione
        self._cloud = None
        self._app = None
        self.sessione = None
        self.nuovo_accesso = None
        self.sessione_valida = False     # il cloud ha risposto bene almeno una volta (elenco apparecchi)

    def _esporta_sicuro(self):
        """La sessione da salvare, o None se non si riesce a esportarla: la lettura non deve fallire per questo."""
        try:
            return self._esporta(self._cloud)
        except Exception:
            return None

    def _aggiorna(self):
        """Fotografa la sessione del cloud: la libreria può averla rifatta da sola (3004/3106) durante una chiamata."""
        s = self._esporta_sicuro()
        if s is None:
            if self.nuovo_accesso is None:
                self.nuovo_accesso = False
            return
        self.sessione = s
        self.nuovo_accesso = bool(self.nuovo_accesso) or s != self._sessione_in

    def _accesso_nuovo(self):
        self._cloud, self._app = self._connetti(self._email, self._password), None
        self.nuovo_accesso = True
        self._aggiorna()      # un accesso riuscito vale anche se poi la lettura fallisce

    def _apparecchio(self):
        if self._app is None:
            for a in self._cloud.list_appliances():
                if str(a.get("type", "")).lower() == TIPO:
                    self._app = a
                    break
            else:
                raise LookupError("nessun deumidificatore sull'account Midea")
        return self._app

    def _pronto(self):
        """Fase A: un cloud con sessione valida e il deumidificatore trovato. È la PRIMA chiamata al cloud: se con
        la sessione salvata fallisce per un errore del server (non di rete), la sessione è scaduta: UN accesso
        nuovo e si riprova. Gli errori della fase B (lettura, comando) non rifanno mai l'accesso."""
        if self._cloud is not None:
            return self._apparecchio()
        if self._sessione_in is not None:
            try:
                self._cloud = self._ripristina(self._email, self._password, self._sessione_in)
            except ValueError:
                self._cloud = None
            if self._cloud is not None:
                try:
                    a = self._apparecchio()
                except Exception as e:
                    if not _sessione_non_valida(e):
                        raise
                    self._cloud = None
                else:
                    self.sessione_valida = True
                    self._aggiorna()
                    return a
        self._accesso_nuovo()
        a = self._apparecchio()
        self.sessione_valida = True
        return a

    def _opera(self, lavoro):
        """Fase A, poi lavoro(apparecchio) (fase B). Comunque vada, si fotografa la sessione."""
        a = self._pronto()
        try:
            return lavoro(a)
        finally:
            self._aggiorna()

    @staticmethod
    def _controlla(d):
        """La libreria mette state.online = True solo quando ha processato una risposta. Altrimenti lo stato
        resta ai valori iniziali (spento, obiettivo 50, modo 0): rimandarlo all'apparecchio lo spegnerebbe."""
        from midea_beautiful.exceptions import ProtocolError
        if not getattr(d.state, "online", False):
            raise ProtocolError("stato del deumidificatore non letto (risposta del cloud non riconosciuta)")

    def stato(self):
        def lavoro(a):
            d = self._leggi(self._cloud, a["id"])
            self._controlla(d)
            return stato_da(a.get("name") or "Deumidificatore", d.state)
        return self._opera(lavoro)

    def imposta(self, *, acceso=None, obiettivo=None, modo=None, ventola=None):
        if obiettivo is not None and not OBIETTIVO_MIN <= int(obiettivo) <= OBIETTIVO_MAX:
            raise ValueError(f"obiettivo {obiettivo}% fuori da {OBIETTIVO_MIN}–{OBIETTIVO_MAX}%")

        def lavoro(a):
            d = self._leggi(self._cloud, a["id"])
            self._controlla(d)
            if acceso is not None:
                d.state.running = bool(acceso)
            if obiettivo is not None:
                d.state.target_humidity = int(obiettivo)
            if modo is not None:
                d.state.mode = int(modo)
            if ventola is not None:
                d.state.fan_speed = int(ventola)
            d.apply(self._cloud)
            return stato_da(a.get("name") or "Deumidificatore", d.state)
        return self._opera(lavoro)
