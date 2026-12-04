# -*- coding: utf-8 -*-
"""Deumidificatore Midea della cameretta (app SmartHome): stato e comandi via cloud.

Usa midea-beautiful-air 0.10.7 con tre adattamenti al cloud della nuova app SmartHome, trovati nelle prove
del 4/12/2026 (~/clima-bridge/DESIGN-DEUMIDIFICATORE-EVA.md):
- app «MSmartHome» (NetHome Plus e Midea Air non conoscono l'account: 3102);
- device_id nostro e fisso: quello della libreria è uguale per tutti i suoi utenti → 65027;
- /v1/appliance/transparent/send con «applianceCode», «reqId» e «uid»: il server ammette solo 18 campi e
  rifiuta «applianceId» e «appVNum».
Accesso e lettura si iniettano (connetti, leggi), così i test non toccano il cloud.
"""
import hashlib
from dataclasses import asdict, dataclass

APP = "MSmartHome"
TIPO = "0xa1"
OBIETTIVO_MIN, OBIETTIVO_MAX = 35, 85
TIMEOUT = 10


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


def stato_da(nome, s):
    def a(attr):
        try:
            return getattr(s, attr)
        except Exception:            # non tutti i modelli hanno tutto
            return None
    return Stato(nome=nome, acceso=bool(a("running")), umid=a("current_humidity"), obiettivo=a("target_humidity"),
                 modo=a("mode"), ventola=a("fan_speed"), tanica=bool(a("tank_full")), notte=a("sleep_mode"))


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


def _connetti_vero(email, password):
    import logging
    from midea_beautiful import connect_to_cloud
    adatta_libreria()
    logging.getLogger("midea_beautiful").setLevel(logging.CRITICAL)   # gli errori li riassume il ponte
    cloud = connect_to_cloud(account=email, password=password, appname=APP, device_id=device_id(email))
    cloud.max_retries, cloud.request_timeout = 2, 10      # un solo nuovo tentativo: il giro ha 4 minuti in tutto
    return cloud


def _leggi_vero(cloud, appliance_id):
    from midea_beautiful.lan import appliance_state
    return appliance_state(cloud=cloud, use_cloud=True, appliance_id=appliance_id,
                           appliance_type=TIPO, retries=2, cloud_timeout=TIMEOUT)


class Deumidificatore:
    def __init__(self, email, password, connetti=_connetti_vero, leggi=_leggi_vero):
        self._email, self._password = email, password
        self._connetti, self._leggi = connetti, leggi
        self._cloud = None
        self._app = None

    def _apparecchio(self):
        if self._cloud is None:
            self._cloud = self._connetti(self._email, self._password)
        if self._app is None:
            for a in self._cloud.list_appliances():
                if str(a.get("type", "")).lower() == TIPO:
                    self._app = a
                    break
            else:
                raise LookupError("nessun deumidificatore sull'account Midea")
        return self._app

    def stato(self):
        a = self._apparecchio()
        return stato_da(a.get("name") or "Deumidificatore", self._leggi(self._cloud, a["id"]).state)

    def imposta(self, *, acceso=None, obiettivo=None):
        if obiettivo is not None and not OBIETTIVO_MIN <= int(obiettivo) <= OBIETTIVO_MAX:
            raise ValueError(f"obiettivo {obiettivo}% fuori da {OBIETTIVO_MIN}–{OBIETTIVO_MAX}%")
        a = self._apparecchio()
        d = self._leggi(self._cloud, a["id"])
        if acceso is not None:
            d.state.running = bool(acceso)
        if obiettivo is not None:
            d.state.target_humidity = int(obiettivo)
        d.apply(self._cloud)
        return stato_da(a.get("name") or "Deumidificatore", d.state)
