"""Demostrador EUIPO — Denegaciones absolutas (art. 7 EUTMR).

Backend FastAPI que sirve el frontend de static/ y expone:
  GET  /api/estado               modelos cargados y modo de cada uno
  GET  /api/candidatos           10 marcas de test (semilla fija; ?aleatorio=1: otras 10 del grupo de 100)
  POST /api/clasificar           modelo discriminativo: ¿denegación absoluta?
  POST /api/explicar             modelo generativo: tipo y explicación
  POST /api/detener/{id}         detiene la explicación en curso con ese peticion_id
  POST /api/lote                 sube un .jsonl y lo evalúa contra absolute_refusal
  POST /api/lote/ejemplo         lote de ejemplo muestreado de test.jsonl
  GET  /api/lote/{id}            progreso y resultados
  POST /api/lote/{id}/detener    detiene el lote; quedan los resultados de lo ya clasificado
  GET  /api/lote/{id}/csv        predicciones de todo el lote

Los dos modelos se consumen por HTTP desde el gateway LiteLLM (misma API key para ambos):
  POST {base}/v1/classify          clasificador
  POST {base}/v1/chat/completions  generador

Uso (ver README.md): definir LITELLM_API_KEY en .env (o escribirla en la interfaz) y
  python app.py --test test.jsonl --predicciones predictions.jsonl
"""
import argparse
import csv
import hashlib
import io
import json
import os
import random
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

AQUI = Path(__file__).resolve().parent
try:
    from dotenv import load_dotenv
    load_dotenv(AQUI / ".env")
except ImportError:  # sin python-dotenv, solo variables de entorno reales
    pass

BASE_URL_DEF = "https://litellm.tools.gplsi.es"
MODELO_CLASIFICADOR_DEF = "Aitana-euipo-absolute-refusals-2.0"
MODELO_GENERADOR_DEF = "EUIPO_Aitana_2B_S_Instruct_absolute_refusals_v1"

# Prompts del modelo generativo, tal cual en la tarjeta de entrenamiento.
SYSTEM_PROMPT = (
    "You are an expert European Union Intellectual Property Office (EUIPO) trademark examiner. "
    "Your task is to analyze trademark applications that have been refused registration on "
    "absolute grounds under Article 7 of the EUTMR. \n\n"
    "You will be provided with the trademark's \"Name\" and the requested \"Goods and Services\". \n\n"
    "You must evaluate the relationship between the mark and the goods/services to output:\n"
    "1. The exact absolute ground for refusal (e.g., Descriptive, Lack of distinctiveness, Customary, "
    "Deceptive, Geographical indication, Contrary to public policy/morality, etc.).\n"
    "2. A clear, objective, and legal summary explaining why the mark falls under this refusal type.\n\n"
    "Do not include any introductory or concluding remarks. Strictly follow the output format."
)
USER_TMPL = (
    "Analyze the following refused trademark application:\n\n"
    "[TRADEMARK NAME]\n{name}\n\n[GOODS AND SERVICES]\n{goods}"
)


# Prompts del generativo nuevo (flujo «solo generativo»): una sola llamada que devuelve un JSON
# con absolute_refusal, refusal_type y summary_explanation. Idénticos a los del entrenamiento.
SYSTEM_PROMPT_JSON = (
    "You are an expert European Union Intellectual Property Office (EUIPO) trademark examiner. "
    "Your task is to analyze trademark applications and determine whether they must be refused "
    "registration on absolute grounds under Article 7 of the EUTMR. \n\n"
    "You will be provided with the trademark's \"Name\" and the requested \"Goods and Services\". \n\n"
    "You must evaluate the relationship between the mark and the goods/services to output:\n"
    "1. Whether the application is refused on absolute grounds (true or false).\n"
    "2. If refused, the exact absolute ground for refusal (e.g., Descriptive, Lack of distinctiveness, "
    "Customary, Deceptive, Geographical indication, Contrary to public policy/morality, etc.).\n"
    "3. If refused, a clear, objective, and legal summary explaining why the mark falls under this "
    "refusal type.\n\n"
    "Do not include any introductory or concluding remarks. Strictly follow the output format: a JSON "
    "object with the fields \"absolute_refusal\", \"refusal_type\" and \"summary_explanation\". "
    "If the application is not refused, \"refusal_type\" and \"summary_explanation\" must be null."
)
USER_TMPL_JSON = (
    "Analyze the following trademark application:\n\n"
    "[TRADEMARK NAME]\n{name}\n\n[GOODS AND SERVICES]\n{goods}"
)


# --------------------------------------------------------------------------
# Configuración de modelos (config_modelos.json)
# --------------------------------------------------------------------------

def cargar_config_modelos(ruta, modelo_clasificador, modelo_generador):
    """Lee config_modelos.json. Sin fichero, devuelve la configuración mínima con los modelos por defecto.

    Para añadir un modelo nuevo basta con añadir una línea a su lista y reiniciar la web.
    """
    defecto = {
        "discriminativos": [{"id": "v2.0", "nombre": modelo_clasificador, "modelo": modelo_clasificador}],
        "generativo_clasico": {"nombre": modelo_generador, "modelo": modelo_generador},
        "generativos_json": [],
    }
    if not ruta or not Path(ruta).is_file():
        return defecto
    try:
        cfg = json.loads(Path(ruta).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"[error] No se puede leer {ruta}: {e}")

    def lista(clave, obligatorias):
        items = cfg.get(clave, defecto[clave])
        if not isinstance(items, list):
            raise SystemExit(f"[error] {ruta}: «{clave}» debe ser una lista")
        ids = set()
        for it in items:
            falta = [k for k in obligatorias if k not in it]
            if falta:
                raise SystemExit(f"[error] {ruta}: en «{clave}» falta {falta} en {it}")
            if it["id"] in ids:
                raise SystemExit(f"[error] {ruta}: id repetido «{it['id']}» en «{clave}»")
            ids.add(it["id"])
            it.setdefault("nombre", it["modelo"])
        return items

    clasico = cfg.get("generativo_clasico") or defecto["generativo_clasico"]
    if "modelo" not in clasico:
        raise SystemExit(f"[error] {ruta}: «generativo_clasico» necesita «modelo»")
    clasico.setdefault("nombre", clasico["modelo"])
    disc = lista("discriminativos", ("id", "modelo"))
    if not disc:
        raise SystemExit(f"[error] {ruta}: «discriminativos» no puede estar vacía")
    for d in disc:
        d["lowercase"] = bool(d.get("lowercase", False))
        d.setdefault("formato_bienes", "numerado")
        if d["formato_bienes"] not in FORMATOS_BIENES_DISC:
            raise SystemExit(f"[error] {ruta}: «formato_bienes» de «{d['id']}» debe ser uno de "
                             f"{list(FORMATOS_BIENES_DISC)}")
    gen_json = lista("generativos_json", ("id", "modelo"))
    for g in gen_json:
        g["lowercase"] = bool(g.get("lowercase", False))
        g["include_class_number"] = bool(g.get("include_class_number", True))
    return {"discriminativos": disc, "generativo_clasico": clasico, "generativos_json": gen_json}


def bienes_json(gs, include_class_number=True, lowercase=False):
    """Bienes y servicios para el generativo nuevo: «29. términos; 30. términos» (o sin números)."""
    partes = []
    for g in gs:
        terms = str(g.get("terms", "")).strip()
        if not terms:
            continue
        num = str(g.get("classNumber", "")).strip()
        partes.append(f"{num}. {terms}" if include_class_number and num else terms)
    texto = "; ".join(partes)
    return texto.lower() if lowercase else texto


def prompt_json(name, gs, cfg_modelo):
    nombre = name.lower() if cfg_modelo["lowercase"] else name
    return USER_TMPL_JSON.format(
        name=nombre, goods=bienes_json(gs, cfg_modelo["include_class_number"], cfg_modelo["lowercase"]))


def parsear_json_salida(crudo):
    """Extrae el JSON de la salida del modelo. Devuelve (dict | None, error | None)."""
    texto = (crudo or "").strip()
    texto = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto)
    recorte = texto[texto.find("{"):texto.rfind("}") + 1] if "{" in texto else ""
    for candidato in (texto, recorte):
        try:
            d = json.loads(candidato)
        except ValueError:
            continue
        if isinstance(d, dict) and "absolute_refusal" in d:
            return {"absolute_refusal": a_bool(d["absolute_refusal"]),
                    "refusal_type": d.get("refusal_type"),
                    "summary_explanation": d.get("summary_explanation")}, None
    return None, "La salida del modelo no es un JSON válido con «absolute_refusal»"


# --------------------------------------------------------------------------
# Formatos de entrada
# --------------------------------------------------------------------------

_CLASE = re.compile(r"(?:^|(?<=\s))([1-9]|[1-3][0-9]|4[0-5])\.\s+")
# Al principio de línea también vale el número sin punto: "32 Beer", "32) Beer", "Clase 32: Beer"
_CLASE_INICIO = re.compile(r"^(?:(?:clase|class|cl\.)\s*)?([1-9]|[1-3][0-9]|4[0-5])\s*[.):\-–]?\s+", re.I)


def texto_a_gs(texto):
    """'28. Juegos; ...\\n35. Publicidad' -> [{'classNumber': 28, 'terms': '...'}, ...].

    Cada línea que empieza por un número de clase de Niza (1-45), con o sin punto
    detrás, abre un elemento; dentro de una línea, '9. a 41. b' también se separa.
    Las líneas sin número se añaden a la clase anterior (o quedan con classNumber '').
    """
    gs = []
    for linea in texto.splitlines():
        linea = linea.strip()
        if not linea:
            continue
        m0 = _CLASE_INICIO.match(linea)
        if m0:
            gs.append({"classNumber": int(m0.group(1)), "terms": ""})
            linea = linea[m0.end():]
        marcas = list(_CLASE.finditer(linea))
        previo = linea[: marcas[0].start()] if marcas else linea
        if previo.strip():
            if gs:
                gs[-1]["terms"] = (gs[-1]["terms"] + " " + previo.strip()).strip()
            else:
                gs.append({"classNumber": "", "terms": previo.strip()})
        for i, m in enumerate(marcas):
            fin = marcas[i + 1].start() if i + 1 < len(marcas) else len(linea)
            gs.append({"classNumber": int(m.group(1)), "terms": linea[m.end():fin].strip()})
    return [g for g in gs if g["terms"]]


def gs_a_texto(gs):
    return "\n".join(
        f"{g.get('classNumber', '')}. {str(g.get('terms', '')).strip()}".lstrip(". ") for g in gs
    )


def bienes_servicios_texto(gs):
    """Bienes y servicios en una línea: "28. términos 35. términos"."""
    partes = []
    for g in gs:
        terms = str(g.get("terms", "")).strip()
        if terms:
            partes.append(f"{g.get('classNumber', '')}. {terms}")
    return " ".join(partes)


FORMATOS_BIENES_DISC = ("numerado", "json", "terminos")


def sin_punto_final(terms):
    """Quita el punto (o puntos) del final de los términos: así se entrenó el discriminativo JSON."""
    return str(terms).strip().rstrip(".").rstrip()


def normalizar_caja_json(texto):
    """Caja en formato JSON: quita el punto final de cada clase. Si no es un JSON válido, la deja tal cual."""
    try:
        d = json.loads(texto)
    except ValueError:
        return texto
    if not isinstance(d, dict):
        return texto
    return json.dumps({str(k): sin_punto_final(v) for k, v in d.items()}, ensure_ascii=False)


def texto_bienes(gs, formato="numerado"):
    """text_pair del discriminativo a partir de goods_and_services, según formato_bienes:
      numerado: "28. términos 35. términos" (formato original)
      json:     '{"28": "términos", "35": "términos"}' (json.dumps, ensure_ascii=False)
    Es el texto que se muestra en la caja (con los puntos finales); el punto final de cada clase
    se quita al procesar (normalizar_caja_json), no aquí.
      terminos: "términos; términos"
    """
    if formato == "numerado":
        return bienes_servicios_texto(gs)
    pares = [(str(g.get("classNumber", "")), str(g.get("terms", "")).strip()) for g in gs]
    if formato == "json":
        return json.dumps({num: terms for num, terms in pares}, ensure_ascii=False)
    return "; ".join(terms for _, terms in pares)


def preparar_entrada(name, texto_b, cfg_disc=None):
    """(text, text_pair) del discriminativo; con lowercase=true ambos van en minúsculas."""
    if (cfg_disc or {}).get("lowercase", False):
        return (name.lower(), texto_b.lower())
    return (name, texto_b)


def entrada_discriminativo(name, gs, cfg_disc=None):
    """Discriminativo desde goods_and_services (lotes y pruebas): (text = nombre, text_pair = bienes).

    cfg_disc (entrada de «discriminativos» en config_modelos.json) decide formato_bienes y lowercase.
    """
    cfg_disc = cfg_disc or {}
    formato = cfg_disc.get("formato_bienes", "numerado")
    texto_b = texto_bienes(gs, formato)
    if formato == "json":
        texto_b = normalizar_caja_json(texto_b)
    return preparar_entrada(name, texto_b, cfg_disc)


def caja_a_gs(texto):
    """Bienes escritos en la caja de texto -> goods_and_services (para los generativos).

    Acepta el JSON del discriminativo ('{"28": "términos", ...}') o el texto numerado de siempre.
    """
    t = (texto or "").strip()
    if t.startswith("{"):
        try:
            d = json.loads(t)
        except ValueError:
            d = None
        if isinstance(d, dict):
            return [{"classNumber": int(k) if str(k).strip().isdigit() else str(k).strip(),
                     "terms": str(v).strip()} for k, v in d.items() if str(v).strip()]
    return texto_a_gs(t)


def texto_entrada(entrada):
    """Representación legible de la entrada para la interfaz."""
    return f"{entrada[0]}  ⟂  {entrada[1]}"


def prompt_generativo(name, gs):
    # Igual que en predictions.jsonl: repr de cada dict unido por "; "
    return USER_TMPL.format(name=name, goods="; ".join(str(g) for g in gs))


_SALIDA = re.compile(r"\[REFUSAL TYPE\]\s*(.*?)\s*\[SUMMARY EXPLANATION\]\s*(.*)", re.S)


def parsear_salida(texto):
    m = _SALIDA.search(texto or "")
    if not m:
        return "", (texto or "").strip()
    return m.group(1).strip(), m.group(2).strip()


def a_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in {"true", "1", "yes", "si", "sí"}


# --------------------------------------------------------------------------
# Modelos
# --------------------------------------------------------------------------

class ClienteLiteLLM:
    """Cliente HTTP del gateway LiteLLM. Una sola API key sirve para los dos modelos.

    Prioridad de la clave: variable de entorno / .env (LITELLM_API_KEY) > la escrita en la interfaz.
    La clave de la interfaz solo vive en memoria del proceso.
    """

    def __init__(self, base_url, clave_env=None):
        self.base_url = base_url.rstrip("/")
        self.clave_env = (clave_env or "").strip() or None
        self.clave_ui = None

    @property
    def clave(self):
        return self.clave_env or self.clave_ui

    @property
    def origen(self):
        return "env" if self.clave_env else ("interfaz" if self.clave_ui else None)

    def post(self, ruta, cuerpo, timeout=180, clave=None):
        clave = clave or self.clave
        if not clave:
            raise HTTPException(401, "Falta la API key de los modelos (LITELLM_API_KEY o campo de la interfaz)")
        try:
            r = httpx.post(self.base_url + ruta, json=cuerpo, timeout=timeout,
                           headers={"Authorization": f"Bearer {clave}"})
        except httpx.HTTPError as e:
            raise HTTPException(502, f"No se pudo contactar con {self.base_url}: {type(e).__name__}")
        if r.status_code in (401, 403):
            raise HTTPException(401, "API key inválida o sin permiso para este modelo")
        if r.status_code >= 400:
            codigo = r.status_code if r.status_code < 500 else 502
            raise HTTPException(codigo, f"El servidor de modelos respondió {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            raise HTTPException(502, "Respuesta no JSON del servidor de modelos")


_POSITIVOS = {"true", "1", "label_1", "yes", "refusal", "positive", "absolute_refusal"}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _prob_positiva(item):
    """Probabilidad de la clase positiva a partir de un resultado de /v1/classify.

    El formato exacto depende del servidor, así que se aceptan las variantes habituales:
    número, [p0, p1], {"label", "score"}, [{"label", "score"}, ...] o {"true": p, "false": q}.
    """
    if _num(item):
        return float(item)
    if isinstance(item, dict):
        if "label" in item and any(k in item for k in ("score", "probability", "prob")):
            p = float(next(item[k] for k in ("score", "probability", "prob") if k in item))
            return p if str(item["label"]).strip().lower() in _POSITIVOS else 1.0 - p
        for k in ("probs", "probabilities", "scores", "probability", "prob", "score"):
            if k in item:
                return _prob_positiva(item[k])
        for k, v in item.items():
            if str(k).strip().lower() in _POSITIVOS and _num(v):
                return float(v)
    if isinstance(item, list) and item:
        if all(_num(v) for v in item):
            return float(item[1] if len(item) > 1 else item[0])
        if all(isinstance(v, dict) for v in item):
            for d in item:
                if str(d.get("label", "")).strip().lower() in _POSITIVOS:
                    return _prob_positiva(d)
            if len(item) == 1:
                return _prob_positiva(item[0])
    raise ValueError(f"formato de respuesta de /v1/classify no reconocido: {json.dumps(item)[:200]}")


class ClasificadorRemoto:
    modo = "remoto"

    def __init__(self, cliente, modelo):
        self.cliente = cliente
        self.nombre = modelo
        self.modelo = modelo

    @staticmethod
    def _items(resp, n):
        items = resp
        if isinstance(resp, dict):
            items = next((resp[k] for k in ("data", "results", "predictions", "outputs", "output")
                          if k in resp), None)
            if items is None and n == 1:
                items = [resp]  # una sola entrada: el servidor puede devolver el resultado sin lista
        if not isinstance(items, list) or len(items) != n:
            raise HTTPException(502, "Respuesta inesperada de /v1/classify: " + json.dumps(resp)[:200])
        try:
            return [_prob_positiva(it) for it in items]
        except (ValueError, TypeError) as e:
            raise HTTPException(502, str(e))

    def _una(self, par):
        resp = self.cliente.post("/v1/classify", {"model": self.modelo,
                                                  "inputs": {"text": par[0], "text_pair": par[1]}})
        return self._items(resp, 1)[0]

    def predecir(self, entradas, lote=32):
        """entradas: lista de (nombre, bienes_y_servicios) -> probabilidad de denegación de cada una.

        Un lote se envía como lista de pares {"text", "text_pair"}. (Con {"text": [...], "text_pair": [...]}
        el servidor solo devuelve el primer resultado.)
        """
        probs = []
        for i in range(0, len(entradas), lote):
            trozo = entradas[i:i + lote]
            if len(trozo) == 1:
                probs.append(self._una(trozo[0]))
                continue
            resp = self.cliente.post("/v1/classify", {"model": self.modelo, "inputs": [
                {"text": e[0], "text_pair": e[1]} for e in trozo]})
            probs.extend(self._items(resp, len(trozo)))
        return probs


class ClasificadorSimulado:
    """Solo para probar la interfaz sin el modelo: usa la etiqueta de test.jsonl si la marca está."""
    modo = "simulado"
    nombre = "simulado (sin modelo)"

    def __init__(self, etiquetas):
        self.etiquetas = etiquetas

    def predecir(self, textos, lote=32):
        out = []
        for par in textos:
            nombre = par[0].strip().lower()
            h = int(hashlib.md5("|".join(par).encode()).hexdigest()[:6], 16) / 0xFFFFFF
            if nombre in self.etiquetas:
                out.append(0.9 + 0.09 * h if self.etiquetas[nombre] else 0.01 + 0.05 * h)
            else:
                out.append(0.02 + 0.1 * h)
        return out


class GeneradorRemoto:
    def __init__(self, cliente, modelo, max_new_tokens=320):
        self.cliente = cliente
        self.nombre = modelo
        self.modelo = modelo
        self.max_new_tokens = max_new_tokens

    def _peticion(self, usuario, sistema=None, max_tokens=None, modelo=None):
        sistema = sistema or SYSTEM_PROMPT

        def cuerpo(msgs):
            return {"model": modelo or self.modelo, "messages": msgs, "temperature": 0,
                    "max_tokens": max_tokens or self.max_new_tokens}
        try:
            resp = self.cliente.post("/v1/chat/completions", cuerpo(
                [{"role": "system", "content": sistema}, {"role": "user", "content": usuario}]))
        except HTTPException as e:
            if e.status_code != 400:
                raise
            # plantillas sin rol system: se funde en el mensaje de usuario
            resp = self.cliente.post("/v1/chat/completions", cuerpo(
                [{"role": "user", "content": sistema + "\n\n" + usuario}]))
        try:
            return (resp["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            raise HTTPException(502, "Respuesta inesperada de /v1/chat/completions: " + json.dumps(resp)[:200])

    def generar(self, usuario, detener=None, sistema=None, max_tokens=None, modelo=None):
        """detener: threading.Event opcional; si se activa se descarta la respuesta y devuelve None.

        sistema / max_tokens / modelo permiten usar el mismo cliente con otro modelo y otro prompt.
        """
        res = {}

        def trabajo():
            try:
                res["ok"] = self._peticion(usuario, sistema, max_tokens, modelo)
            except Exception as e:  # noqa: BLE001 — se relanza en el hilo que espera
                res["error"] = e

        hilo = threading.Thread(target=trabajo, daemon=True)
        hilo.start()
        while hilo.is_alive():
            hilo.join(0.2)
            if detener and detener.is_set():
                return None
        if "error" in res:
            raise res["error"]
        return res["ok"]


# --------------------------------------------------------------------------
# Datos de test: candidatos y lote de ejemplo
# --------------------------------------------------------------------------

class DatosTest:
    def __init__(self, ruta):
        self.ruta = Path(ruta) if ruta else None
        self.pos, self.neg, self.etiquetas, self.por_id = [], [], {}, {}
        if not self.ruta:
            return
        t0 = time.time()
        with open(self.ruta, "rb") as f:
            while True:
                off = f.tell()
                linea = f.readline()
                if not linea:
                    break
                if not linea.strip():
                    continue
                r = json.loads(linea)
                ref = a_bool(r.get("absolute_refusal"))
                (self.pos if ref else self.neg).append(off)
                self.por_id[str(r.get("id", ""))] = off
                self.etiquetas[str(r.get("name", "")).strip().lower()] = ref
        print(f"[datos] {self.ruta.name}: {len(self.pos)} denegadas, {len(self.neg)} no denegadas "
              f"({time.time() - t0:.0f} s)")

    def leer(self, offsets):
        filas = []
        with open(self.ruta, "rb") as f:
            for off in offsets:
                f.seek(off)
                filas.append(json.loads(f.readline()))
        return filas

    def muestra(self, n, semilla, muestreo):
        if not self.ruta:
            return []
        rng = random.Random(semilla)
        if muestreo == "aleatorio":
            offs = rng.sample(self.pos + self.neg, n)
        else:  # estratificado: mitad denegadas, mitad no
            npos = min(len(self.pos), n // 2)
            offs = rng.sample(self.pos, npos) + rng.sample(self.neg, n - npos)
            rng.shuffle(offs)
        return self.leer(offs)

    def por_ids(self, ids):
        """Filas con esos id, en ese orden (los que no estén en test se ignoran)."""
        return self.leer([self.por_id[i] for i in map(str, ids) if i in self.por_id])

    def lote_ejemplo(self, n, n_pos, semilla):
        rng = random.Random(semilla)
        offs = rng.sample(self.pos, min(n_pos, len(self.pos))) + rng.sample(self.neg, n - n_pos)
        rng.shuffle(offs)
        return self.leer(offs)


# --------------------------------------------------------------------------
# Aplicación
# --------------------------------------------------------------------------

class ClaveApi(BaseModel):
    clave: str


class Peticion(BaseModel):
    name: str
    goods: str = ""
    candidato_id: str | None = None
    peticion_id: str | None = None  # para poder detener la explicación con /api/detener/{id}
    discriminativo: str | None = None  # id en config_modelos.json (flujo clásico); por defecto, el primero
    modelo: str | None = None  # id del generativo JSON (flujo «solo generativo»)


def crear_app(args):
    datos = DatosTest(args.test)
    def a_candidato(r):
        gs = r.get("goods_and_services") or []
        # Texto de la caja en cada formato del discriminativo: lo que se escribe es lo que recibe el modelo
        return {"id": str(r.get("id", "")), "name": r.get("name", ""),
                "goods_textos": {f: texto_bienes(gs, f) for f in FORMATOS_BIENES_DISC},
                "goods_and_services": gs, "absolute_refusal": a_bool(r.get("absolute_refusal"))}

    # Los 10 de siempre (semilla fija) y un grupo de hasta 100 del que sale el botón «aleatorio»
    candidatos = [a_candidato(r) for r in datos.muestra(args.n_candidatos, args.semilla, args.muestreo)]
    grupo = {c["id"]: c for c in candidatos}
    for r in datos.muestra(max(0, args.grupo_candidatos - len(candidatos)), args.semilla + 1, args.muestreo):
        c = a_candidato(r)
        grupo.setdefault(c["id"], c)
    por_id = grupo
    # Lote de ejemplo fijo (ejemplos.json): ids de test.jsonl elegidos a mano; si no, se muestrea
    lote_fijo = []
    if args.ejemplos and datos.ruta:
        lote_fijo = json.loads(Path(args.ejemplos).read_text(encoding="utf-8")).get("lote", [])
        print(f"[datos] lote de ejemplo fijo: {len(lote_fijo)} marcas de {Path(args.ejemplos).name}")

    cliente = ClienteLiteLLM(args.base_url, os.environ.get("LITELLM_API_KEY"))
    cfg = cargar_config_modelos(args.config_modelos, args.modelo_clasificador, args.modelo_generador)
    print(f"[config] discriminativos: {[d['id'] for d in cfg['discriminativos']]} | "
          f"generativos JSON: {[g['id'] for g in cfg['generativos_json']]}")
    remotos = {d["id"]: ClasificadorRemoto(cliente, d["modelo"]) for d in cfg["discriminativos"]}
    for d in cfg["discriminativos"]:
        remotos[d["id"]].nombre = d["nombre"]
    simulado = ClasificadorSimulado(datos.etiquetas)
    generador = GeneradorRemoto(cliente, cfg["generativo_clasico"]["modelo"], args.max_new_tokens)
    generador.nombre = cfg["generativo_clasico"]["nombre"]
    gen_json = {g["id"]: g for g in cfg["generativos_json"]}
    if not cliente.clave:
        print("[aviso] Sin LITELLM_API_KEY: la interfaz pedirá la clave; mientras tanto el "
              "discriminativo está SIMULADO.")

    cfg_disc = {d["id"]: d for d in cfg["discriminativos"]}

    def clasificador_actual(did=None):
        if not cliente.clave:
            return simulado
        if did and did not in remotos:
            raise HTTPException(400, f"Discriminativo desconocido: {did}")
        return remotos[did or cfg["discriminativos"][0]["id"]]

    def entrada_disc(name, gs, did=None):
        return entrada_discriminativo(name, gs, cfg_disc.get(did or cfg["discriminativos"][0]["id"]))

    def entrada_disc_caja(name, goods, did=None):
        """Análisis de una marca: el texto de la caja va como text_pair (se aplica lowercase y, en formato
        json, se quita el punto final de cada clase)."""
        d = cfg_disc.get(did or cfg["discriminativos"][0]["id"]) or {}
        texto_b = goods.strip()
        if d.get("formato_bienes") == "json":
            texto_b = normalizar_caja_json(texto_b)
        return preparar_entrada(name, texto_b, d)

    precalculadas = {}
    if args.predicciones:
        with open(args.predicciones, encoding="utf-8") as f:
            for linea in f:
                if linea.strip():
                    r = json.loads(linea)
                    precalculadas[r["input"]] = r["output"]
        print(f"[datos] {len(precalculadas)} explicaciones precalculadas")

    def resolver_gs(p):
        c = por_id.get(p.candidato_id or "")
        if c and c["name"] == p.name and p.goods.strip() in {t.strip() for t in c["goods_textos"].values()}:
            return c["goods_and_services"]  # sin pérdidas: mismo formato que el dataset
        return caja_a_gs(p.goods)

    app = FastAPI(title="Demostrador EUIPO")
    trabajos = {}

    @app.get("/api/estado")
    def estado():
        clf = clasificador_actual()
        if cliente.clave and not args.usar_precalculadas:
            gen_modo = "remoto"
        elif precalculadas:
            gen_modo = "precalculado" + (" + remoto" if cliente.clave else "")
        else:
            gen_modo = "no disponible"
        return {
            "clasificador": {"modo": clf.modo, "nombre": clf.nombre},
            "generador": {"modo": gen_modo, "nombre": generador.nombre if cliente.clave else
                          ("predictions.jsonl" if precalculadas else "")},
            "clave": {"origen": cliente.origen},
            "modelos": {
                "discriminativos": [{"id": d["id"], "nombre": d["nombre"], "lowercase": d["lowercase"],
                                     "formato_bienes": d["formato_bienes"]} for d in cfg["discriminativos"]],
                "generativos_json": [{"id": g["id"], "nombre": g["nombre"],
                                      "lowercase": g["lowercase"],
                                      "include_class_number": g["include_class_number"]}
                                     for g in cfg["generativos_json"]],
            },
            "umbral": args.umbral, "semilla": args.semilla, "muestreo": args.muestreo,
            "lote_ejemplo": bool(datos.ruta),
        }

    @app.post("/api/clave")
    def guardar_clave(c: ClaveApi):
        if cliente.clave_env:
            raise HTTPException(409, "La API key está definida en el servidor (.env) y tiene prioridad")
        clave = c.clave.strip()
        if not clave:
            raise HTTPException(400, "Introduce la API key")
        # Comprueba la clave con una llamada mínima antes de guardarla (solo en memoria)
        cliente.post("/v1/classify", {"model": cfg["discriminativos"][0]["modelo"],
                                      "inputs": {"text": "test", "text_pair": "test"}},
                     timeout=60, clave=clave)
        cliente.clave_ui = clave
        return {"origen": cliente.origen}

    @app.get("/api/candidatos")
    def get_candidatos(aleatorio: bool = False):
        elegidos = candidatos
        if aleatorio:
            todos = list(grupo.values())
            den = [c for c in todos if c["absolute_refusal"]]
            acep = [c for c in todos if not c["absolute_refusal"]]
            n_den = min(len(den), args.n_candidatos // 2) if args.muestreo == "estratificado" else 0
            if n_den:
                elegidos = random.sample(den, n_den) + random.sample(acep, min(len(acep), args.n_candidatos - n_den))
                random.shuffle(elegidos)
            else:
                elegidos = random.sample(todos, min(len(todos), args.n_candidatos))
        return [{k: c[k] for k in ("id", "name", "goods_textos", "absolute_refusal")} for c in elegidos]

    @app.post("/api/clasificar")
    def clasificar(p: Peticion):
        if not p.name.strip():
            raise HTTPException(400, "Falta el nombre de la marca")
        clf = clasificador_actual(p.discriminativo)
        entrada = entrada_disc_caja(p.name.strip(), p.goods, p.discriminativo)
        prob = clf.predecir([entrada])[0]
        return {"entrada": texto_entrada(entrada), "entrada_par": {"text": entrada[0], "text_pair": entrada[1]},
                "probabilidad": prob, "denegacion": prob >= args.umbral,
                "umbral": args.umbral, "modo": clf.modo, "modelo": clf.nombre}

    detenciones = {}  # peticion_id -> threading.Event

    @app.post("/api/detener/{pid}")
    def detener(pid: str):
        detenciones.setdefault(pid, threading.Event()).set()
        return {"detenido": pid}

    @app.post("/api/explicar")
    def explicar(p: Peticion):
        if not p.name.strip():
            raise HTTPException(400, "Falta el nombre de la marca")
        prompt = prompt_generativo(p.name.strip(), resolver_gs(p))
        t0 = time.time()
        if prompt in precalculadas and (args.usar_precalculadas or not cliente.clave):
            crudo, fuente = precalculadas[prompt], "precalculada"
        elif cliente.clave:
            ev = detenciones.setdefault(p.peticion_id, threading.Event()) if p.peticion_id else None
            try:
                crudo, fuente = generador.generar(prompt, ev), "modelo"
            finally:
                detenciones.pop(p.peticion_id, None)
            if crudo is None:
                raise HTTPException(409, "Explicación detenida")
        else:
            raise HTTPException(401, "Falta la API key para el modelo generativo y esta marca "
                                     "no está en predictions.jsonl.")
        tipo, texto = parsear_salida(crudo)
        return {"tipo": tipo, "explicacion": texto, "crudo": crudo, "fuente": fuente,
                "prompt": prompt, "segundos": round(time.time() - t0, 2)}

    @app.post("/api/analizar-json")
    def analizar_json(p: Peticion):
        """Flujo «solo generativo»: una llamada al modelo generativo nuevo, que devuelve un JSON."""
        if not p.name.strip():
            raise HTTPException(400, "Falta el nombre de la marca")
        if not gen_json:
            raise HTTPException(404, "No hay generativos JSON configurados en config_modelos.json")
        mid = p.modelo or cfg["generativos_json"][0]["id"]
        if mid not in gen_json:
            raise HTTPException(400, f"Modelo desconocido: {mid}")
        if not cliente.clave:
            raise HTTPException(401, "Falta la API key: este flujo solo funciona con el modelo remoto")
        m = gen_json[mid]
        prompt = prompt_json(p.name.strip(), resolver_gs(p), m)
        ev = detenciones.setdefault(p.peticion_id, threading.Event()) if p.peticion_id else None
        t0 = time.time()
        try:
            crudo = generador.generar(prompt, ev, sistema=SYSTEM_PROMPT_JSON,
                                      max_tokens=int(m.get("max_tokens", 512)), modelo=m["modelo"])
        finally:
            detenciones.pop(p.peticion_id, None)
        if crudo is None:
            raise HTTPException(409, "Análisis detenido")
        salida, error = parsear_json_salida(crudo)
        return {"salida": salida, "error_formato": error, "crudo": crudo, "prompt": prompt,
                "modelo": {"id": mid, "nombre": m["nombre"], "modelo": m["modelo"],
                           "lowercase": m["lowercase"], "include_class_number": m["include_class_number"]},
                "segundos": round(time.time() - t0, 2)}

    # ---------------- lotes ----------------

    def evaluar(tid, filas_iter, total, did=None):
        t = trabajos[tid]
        try:
            buf, filas = [], []

            def vaciar():
                probs = clasificador_actual(did).predecir([b[1] for b in buf], args.lote)
                for (fila, _), p in zip(buf, probs):
                    fila["prob"] = p
                    fila["pred"] = p >= args.umbral
                    filas.append(fila)
                t["hechas"] = len(filas)
                buf.clear()

            for r in filas_iter:
                if t.get("detener"):
                    break
                if "absolute_refusal" not in r or not r.get("name"):
                    t["descartadas"] += 1
                    continue
                gs = r.get("goods_and_services") or []
                if isinstance(gs, str):
                    gs = texto_a_gs(gs)
                fila = {"id": str(r.get("id") or ""), "name": str(r["name"]),
                        "real": a_bool(r["absolute_refusal"])}
                buf.append((fila, entrada_disc(fila["name"], gs, did)))
                if len(buf) >= args.lote:
                    vaciar()
            if buf and not t.get("detener"):
                vaciar()
            tp = sum(f["real"] and f["pred"] for f in filas)
            fn = sum(f["real"] and not f["pred"] for f in filas)
            fp = sum(not f["real"] and f["pred"] for f in filas)
            tn = len(filas) - tp - fn - fp
            prec = tp / (tp + fp) if tp + fp else 0.0
            rec = tp / (tp + fn) if tp + fn else 0.0
            fallos = sorted((f for f in filas if f["real"] != f["pred"]),
                            key=lambda f: abs(f["prob"] - args.umbral))
            t.update({
                "estado": "hecho", "filas": filas, "detenido": bool(t.get("detener")),
                "resultado": {
                    "total": len(filas), "aciertos": tp + tn, "fallos": fp + fn,
                    "tp": tp, "fn": fn, "fp": fp, "tn": tn,
                    "accuracy": (tp + tn) / len(filas) if filas else 0.0,
                    "precision": prec, "recall": rec,
                    "f1": 2 * prec * rec / (prec + rec) if prec + rec else 0.0,
                    "fallos_lista": fallos[:500], "fallos_truncados": len(fallos) > 500,
                },
            })
        except Exception as e:  # noqa: BLE001 — se muestra en la interfaz
            t.update({"estado": "error", "error": f"{type(e).__name__}: {e}"})

    def lanzar(nombre, filas_iter, total, tid=None, did=None):
        clasificador_actual(did)  # valida el id antes de arrancar el hilo
        tid = tid or uuid.uuid4().hex[:12]
        trabajos[tid] = {"estado": "en curso", "archivo": nombre, "total": total, "hechas": 0,
                         "descartadas": 0, "inicio": time.time()}
        threading.Thread(target=evaluar, args=(tid, filas_iter, total, did), daemon=True).start()
        return {"id": tid}

    @app.post("/api/lote")
    def subir_lote(archivo: UploadFile = File(...), discriminativo: str | None = None):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        with tmp:
            while trozo := archivo.file.read(1 << 20):
                tmp.write(trozo)
        with open(tmp.name, "rb") as f:
            total = sum(1 for linea in f if linea.strip())

        tid = uuid.uuid4().hex[:12]

        def filas():
            try:
                with open(tmp.name, encoding="utf-8") as f:
                    for linea in f:
                        if linea.strip():
                            try:
                                yield json.loads(linea)
                            except json.JSONDecodeError:
                                trabajos[tid]["descartadas"] += 1
            finally:
                Path(tmp.name).unlink(missing_ok=True)

        return lanzar(archivo.filename or "lote.jsonl", filas(), total, tid, discriminativo)

    @app.post("/api/lote/ejemplo")
    def lote_ejemplo(discriminativo: str | None = None):
        if not datos.ruta:
            raise HTTPException(400, "Arranca con --test para usar el lote de ejemplo")
        if lote_fijo:
            filas = datos.por_ids(lote_fijo)
        else:
            filas = datos.lote_ejemplo(args.ejemplo_n, args.ejemplo_pos, args.semilla)
        return lanzar(f"ejemplo de {datos.ruta.name} ({len(filas)} marcas)", iter(filas), len(filas),
                      did=discriminativo)

    @app.post("/api/lote/{tid}/detener")
    def detener_lote(tid: str):
        t = trabajos.get(tid)
        if not t:
            raise HTTPException(404, "Lote no encontrado")
        t["detener"] = True
        return {"detenido": tid}

    @app.get("/api/lote/{tid}")
    def ver_lote(tid: str):
        t = trabajos.get(tid)
        if not t:
            raise HTTPException(404, "Lote no encontrado")
        return {k: v for k, v in t.items() if k != "filas"}

    @app.get("/api/lote/{tid}/csv")
    def csv_lote(tid: str):
        t = trabajos.get(tid)
        if not t or t["estado"] != "hecho":
            raise HTTPException(404, "Lote no terminado")
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["id", "name", "absolute_refusal", "prediccion", "probabilidad", "acierto"])
        for f in t["filas"]:
            w.writerow([f["id"], f["name"], f["real"], f["pred"], f"{f['prob']:.4f}", f["real"] == f["pred"]])
        return StreamingResponse(iter([out.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=resultados_lote.csv"})

    app.mount("/", StaticFiles(directory=AQUI / "static", html=True), name="static")
    return app


def main():
    ap = argparse.ArgumentParser(description="Demostrador EUIPO (caso de uso 1)")
    ap.add_argument("--test", help="test.jsonl del dataset (candidatos y lote de ejemplo)")
    ap.add_argument("--predicciones", help="predictions.jsonl con salidas del generativo")
    ap.add_argument("--base-url", default=os.environ.get("LITELLM_BASE_URL", BASE_URL_DEF),
                    help="gateway LiteLLM (también LITELLM_BASE_URL)")
    ap.add_argument("--config-modelos",
                    default=os.environ.get("MODELOS_CONFIG", str(AQUI / "config_modelos.json")),
                    help="JSON con los modelos disponibles (también MODELOS_CONFIG)")
    ap.add_argument("--modelo-clasificador",
                    default=os.environ.get("CLASIFICADOR_MODEL", MODELO_CLASIFICADOR_DEF))
    ap.add_argument("--modelo-generador",
                    default=os.environ.get("GENERADOR_MODEL", MODELO_GENERADOR_DEF))
    ap.add_argument("--usar-precalculadas", action="store_true",
                    help="si la marca está en predictions.jsonl, usar esa salida aunque haya API key")
    ap.add_argument("--umbral", type=float, default=0.5)
    ap.add_argument("--max-new-tokens", type=int, default=320)
    ap.add_argument("--lote", type=int, default=32, help="tamaño de lote del discriminativo")
    ap.add_argument("--semilla", type=int, default=42)
    ap.add_argument("--n-candidatos", type=int, default=10)
    ap.add_argument("--grupo-candidatos", type=int, default=100,
                    help="marcas de test entre las que elige el botón aleatorio")
    ap.add_argument("--muestreo", choices=["estratificado", "aleatorio"], default="estratificado")
    ap.add_argument("--ejemplo-n", type=int, default=200)
    ap.add_argument("--ejemplo-pos", type=int, default=30)
    ap.add_argument("--ejemplos", help="ejemplos.json con los id del lote de ejemplo (por defecto app/ejemplos.json)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    # Rutas por defecto: datos en la carpeta de arriba (demoEUIPO)
    por_defecto = {
        "test": AQUI.parent / "test.jsonl",
        "predicciones": AQUI.parent / "predictions.jsonl",
        "ejemplos": AQUI / "ejemplos.json",
    }
    for opcion, ruta in por_defecto.items():
        if getattr(args, opcion) is None and ruta.is_file():
            setattr(args, opcion, str(ruta))
            print(f"[config] --{opcion} {ruta}")
    uvicorn.run(crear_app(args), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
