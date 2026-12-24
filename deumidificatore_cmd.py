#!/usr/bin/env python3
"""Comando al deumidificatore della cameretta (workflow deumidificatore.yml, lanciato dal bot).
Uso: python deumidificatore_cmd.py acceso | spento | obiettivo N | forte | normale
forte e normale cambiano solo modo e ventola: se è spento resta spento."""
import os
import sys

import deumidificatore


def main(argv, env=os.environ):
    email, password = deumidificatore.credenziali(env)
    if not (email and password):
        print("mancano MIDEA_EMAIL / MIDEA_PASSWORD")
        return 2
    if argv[:1] == ["acceso"]:
        k = {"acceso": True}
    elif argv[:1] == ["spento"]:
        k = {"acceso": False}
    elif argv[:1] == ["obiettivo"] and len(argv) == 2 and argv[1].isdigit():
        k = {"obiettivo": int(argv[1])}
    elif argv[:1] == ["forte"]:
        k = dict(deumidificatore.FORTE)
    elif argv[:1] == ["normale"]:
        k = dict(deumidificatore.NORMALE)
    else:
        print("uso: acceso | spento | obiettivo N | forte | normale")
        return 2
    # Sessione Midea salvata dal ponte (cifrata nel repo): niente accesso nuovo, quindi niente notifica sul telefono.
    # Sola lettura: questo workflow non fa commit. Se la sessione non vale, un solo accesso nuovo e si riprova.
    sessione = deumidificatore.carica_sessione(deumidificatore.segreto_sessione(env.get("AQARA_APP_KEY", ""), password))
    st = deumidificatore.Deumidificatore(email, password, sessione=sessione).imposta(**k)
    print(f"fatto: {'acceso' if st.acceso else 'spento'}, obiettivo {st.obiettivo}%, umidità {st.umid}%, modo {st.modo}, ventola {st.ventola}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
