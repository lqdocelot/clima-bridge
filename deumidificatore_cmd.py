#!/usr/bin/env python3
"""Comando al deumidificatore della cameretta (workflow deumidificatore.yml, lanciato dal bot).
Uso: python deumidificatore_cmd.py acceso | spento | obiettivo N"""
import os
import sys

import deumidificatore


def main(argv, env=os.environ):
    email, password = env.get("MIDEA_EMAIL", ""), env.get("MIDEA_PASSWORD", "")
    if not (email and password):
        print("mancano MIDEA_EMAIL / MIDEA_PASSWORD")
        return 2
    if argv[:1] == ["acceso"]:
        k = {"acceso": True}
    elif argv[:1] == ["spento"]:
        k = {"acceso": False}
    elif argv[:1] == ["obiettivo"] and len(argv) == 2 and argv[1].isdigit():
        k = {"obiettivo": int(argv[1])}
    else:
        print("uso: acceso | spento | obiettivo N")
        return 2
    st = deumidificatore.Deumidificatore(email, password).imposta(**k)
    print(f"fatto: {'acceso' if st.acceso else 'spento'}, obiettivo {st.obiettivo}%, umidità {st.umid}%")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
