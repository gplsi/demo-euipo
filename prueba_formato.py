"""Prueba de robustez del discriminativo frente al formato de los bienes y servicios.

Toma marcas de test.jsonl (denegadas y aceptadas) y las clasifica tres veces:
  orig: tal cual están en el dataset
  sin:  quitando el punto final de los términos de cada clase
  con:  añadiendo un punto final a los términos de cada clase
Un modelo que se fija en el contenido debería dar casi lo mismo en las tres.

El discriminativo y el formato de su entrada (lowercase, formato_bienes) se toman de
config_modelos.json, igual que en la web; --formato-bienes y --lowercase/--no-lowercase los sustituyen.

Uso:
  LITELLM_API_KEY=... python prueba_formato.py --test ../test.jsonl --n 150
  LITELLM_API_KEY=... python prueba_formato.py --disc v2.0 --formato-bienes terminos
"""
import argparse
import json
import os
import random

from app import (AQUI, BASE_URL_DEF, FORMATOS_BIENES_DISC, MODELO_CLASIFICADOR_DEF, MODELO_GENERADOR_DEF,
                 ClasificadorRemoto, ClienteLiteLLM, a_bool, cargar_config_modelos, entrada_discriminativo)


def variante(gs, modo):
    out = []
    for g in gs:
        t = str(g.get("terms", "")).strip()
        if modo == "sin":
            t = t.rstrip(".").rstrip()
        elif modo == "con" and t and not t.endswith("."):
            t += "."
        out.append({"classNumber": g.get("classNumber", ""), "terms": t})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("LITELLM_BASE_URL", BASE_URL_DEF))
    ap.add_argument("--config-modelos",
                    default=os.environ.get("MODELOS_CONFIG", str(AQUI / "config_modelos.json")))
    ap.add_argument("--disc", help="id del discriminativo en config_modelos.json (por defecto, el primero)")
    ap.add_argument("--modelo", help="nombre del modelo en el gateway (por defecto, el de --disc)")
    ap.add_argument("--formato-bienes", choices=FORMATOS_BIENES_DISC, help="sustituye al de la config")
    ap.add_argument("--lowercase", action=argparse.BooleanOptionalAction, default=None,
                    help="sustituye al de la config")
    ap.add_argument("--test", default="../test.jsonl")
    ap.add_argument("--n", type=int, default=150, help="marcas por clase")
    ap.add_argument("--semilla", type=int, default=1)
    args = ap.parse_args()

    cfg = cargar_config_modelos(args.config_modelos,
                                os.environ.get("CLASIFICADOR_MODEL", MODELO_CLASIFICADOR_DEF),
                                MODELO_GENERADOR_DEF)
    discs = {d["id"]: d for d in cfg["discriminativos"]}
    if args.disc and args.disc not in discs:
        raise SystemExit(f"[error] --disc {args.disc} no está en {args.config_modelos}: {list(discs)}")
    disc = dict(discs[args.disc or cfg["discriminativos"][0]["id"]])
    if args.modelo:
        disc["modelo"] = args.modelo
    if args.formato_bienes:
        disc["formato_bienes"] = args.formato_bienes
    if args.lowercase is not None:
        disc["lowercase"] = args.lowercase
    print(f"modelo: {disc['modelo']} | formato_bienes: {disc['formato_bienes']} | lowercase: {disc['lowercase']}")

    den, acep = [], []
    with open(args.test, encoding="utf-8") as f:
        for linea in f:
            if linea.strip():
                r = json.loads(linea)
                (den if a_bool(r["absolute_refusal"]) else acep).append(r)
    rng = random.Random(args.semilla)
    grupos = {"denegadas": rng.sample(den, args.n), "aceptadas": rng.sample(acep, args.n)}

    c = ClasificadorRemoto(ClienteLiteLLM(args.base_url, os.environ.get("LITELLM_API_KEY")), disc["modelo"])
    print(f"{'grupo':<10} {'formato':<6} % predicho denegación")
    for nombre, filas in grupos.items():
        for modo in ("orig", "sin", "con"):
            textos = [entrada_discriminativo(r["name"], variante(r.get("goods_and_services") or [], modo), disc)
                      for r in filas]
            probs = c.predecir(textos, lote=16)
            pct = 100 * sum(p >= 0.5 for p in probs) / len(probs)
            print(f"{nombre:<10} {modo:<6} {pct:5.1f}")


if __name__ == "__main__":
    main()
