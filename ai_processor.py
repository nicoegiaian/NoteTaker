"""
ai_processor.py — Claude API (reemplaza Gemini)
Genera notas estructuradas de reuniones en formato JSON.
"""

import os
import re
import json
import time
import logging
import requests
import urllib3
from pathlib import Path
from datetime import datetime, timedelta
from config import PROYECTOS, PROYECTO_DESCONOCIDO, MODELO_MINUTA, MAX_TOKENS_MINUTA

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
log = logging.getLogger(__name__)

CLAUDE_URL = "https://api.anthropic.com/v1/messages"

# Códigos HTTP transitorios que ameritan reintento
_RETRY_CODES = {429, 529}


def detectar_proyecto(nombre_archivo: str) -> str:
    nombre_lower = nombre_archivo.lower()
    for clave, proyecto in PROYECTOS.items():
        if clave.lower() in nombre_lower:
            log.info(f"   Proyecto detectado: {proyecto}")
            return proyecto
    log.warning(f"   No se detecto proyecto en '{nombre_archivo}' -> '{PROYECTO_DESCONOCIDO}'")
    return PROYECTO_DESCONOCIDO


_DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

# Nombre de dia fijo por indice: no dependemos del locale del sistema, que en
# Windows suele estar en ingles y devolveria "Monday".
def _con_dia_semana(fecha: datetime) -> str:
    return f"{_DIAS_SEMANA[fecha.weekday()]} {fecha.strftime('%d/%m/%Y')}"


def _calendario_referencia(hoy: datetime, dias: int = 14) -> str:
    """
    Tabla de los proximos dias ya resueltos (dia de semana + fecha).

    Los LLM fallan al hacer aritmetica de calendario: dandole solo la fecha de
    hoy, para resolver "el lunes que viene" tienen que deducir que dia cae hoy
    y contar — y se equivocan (ej: emparejar "lunes" con un miercoles). Con la
    tabla resuelta solo tienen que copiar.
    """
    return " · ".join(
        f"{_DIAS_SEMANA[(hoy + timedelta(days=i)).weekday()]} {(hoy + timedelta(days=i)).strftime('%d/%m')}"
        for i in range(1, dias + 1)
    )


def _leer_prompt_notas() -> str:
    """Lee el prompt de clasificación y generación de notas desde el archivo externo."""
    from config import PROMPTS_FOLDER
    ruta = PROMPTS_FOLDER / "prompt_notas_reunion.txt"
    try:
        return ruta.read_text(encoding="utf-8")
    except Exception as e:
        raise ValueError(f"No se pudo leer el prompt de notas ({ruta}): {e}")


from glosario import leer_glosario, normalizar


def _llamar_claude_con_retry(
    url: str,
    headers: dict,
    payload: dict,
    max_intentos: int = 4,
    backoff_base: float = 5.0,
) -> requests.Response:
    """
    POST a Claude API con reintentos exponenciales para errores transitorios.

    Esperas entre reintentos: 5s → 10s → 20s (backoff x2).
    Errores no transitorios (4xx/5xx reales) fallan de inmediato sin reintentar.

    Args:
        url: Endpoint de la API.
        headers: Headers HTTP del request.
        payload: Body JSON del request.
        max_intentos: Número máximo de intentos (default 4 = hasta 3 reintentos).
        backoff_base: Segundos base para el backoff exponencial (default 5s).

    Returns:
        requests.Response con status 200.

    Raises:
        ValueError: Si se agotan los intentos o el error no es reintentable.
    """
    for intento in range(1, max_intentos + 1):
        # (conexion, lectura): una minuta larga con un modelo que razona puede
        # tardar varios minutos en volver; 120s cortaba reuniones largas.
        respuesta = requests.post(url, headers=headers, json=payload, verify=False, timeout=(15, 600))

        if respuesta.status_code == 200:
            return respuesta

        if respuesta.status_code in _RETRY_CODES and intento < max_intentos:
            espera = backoff_base * (2 ** (intento - 1))
            log.warning(
                f"   Claude API sobrecargada (HTTP {respuesta.status_code}), "
                f"reintento {intento}/{max_intentos - 1} en {espera:.0f}s..."
            )
            time.sleep(espera)
            continue

        # Error no reintentable o intentos agotados
        raise ValueError(f"Error de Claude API: {respuesta.status_code} — {respuesta.text[:300]}")

    raise ValueError("Se agotaron los reintentos a Claude API")


# ─── VALIDACION DEL ESQUELETO ────────────────────────────────────────────────
#
# El modelo desborda el esqueleto de forma sistematica: en las 21 minutas del
# schema nuevo entrego en promedio 4.5 secciones mas de las que el prompt pide,
# y las que inventa ("Brechas", "Riesgos", "Temas pospuestos") son siempre otra
# vista de la tabla de acciones — de ahi que la minuta repita. El prompt ya lo
# prohibe; esto lo hace cumplir.

_TIPOS_VALIDOS = {"operativa", "decision", "transferencia", "debate", "kickoff"}

# Secciones permitidas por tipo, ademas de los bloques de tema (id "tema*").
_SECCIONES_POR_TIPO = {
    "operativa":     {"acuerdos", "observaciones"},
    "transferencia": {"conceptos_clave", "acuerdos", "recursos", "observaciones"},
    "kickoff":       {"alcance", "acuerdos", "hitos", "observaciones"},
    "decision":      {"opciones", "acuerdos", "observaciones"},
    "debate":        {"posiciones", "acuerdos", "observaciones"},
}

# El modelo suele usar como id el titulo que le pedimos para la seccion (en
# transferencia "Definiciones tomadas", en kickoff "Acuerdos de trabajo"…).
# Es la misma seccion: la normalizamos en vez de descartarla.
_ALIAS_IDS = {
    "definiciones_tomadas":      "acuerdos",
    "definiciones":              "acuerdos",
    "acuerdos_trabajo":          "acuerdos",
    "acuerdos_de_trabajo":       "acuerdos",
    "puntos_acuerdo":            "acuerdos",
    "puntos_de_acuerdo":         "acuerdos",
    "estado_decision":           "acuerdos",
    "estado_de_la_decision":     "acuerdos",
    "observaciones_adicionales": "observaciones",
    "recursos_mencionados":      "recursos",
    "conceptos":                 "conceptos_clave",
    "hitos_clave":               "hitos",
    "opciones_evaluadas":        "opciones",
}

_TOPE_ITEMS = {
    "acuerdos": 5, "observaciones": 3, "conceptos_clave": 6,
    "recursos": 6, "hitos": 5, "opciones": 4, "posiciones": 5,
}
_TOPE_ITEMS_DEFAULT  = 6
_TOPE_PALABRAS_TEXTO = 110
_MAX_SECCIONES       = 8

# Cuantos bloques narrativos de tema admite cada tipo. Solo "operativa" y
# "kickoff" los tienen sueltos; en el resto el unico bloque narrativo es el
# propio del tipo (tema_central, tema_debate), asi que el presupuesto es 1.
_MAX_TEMAS_POR_TIPO = {
    "operativa": 5, "kickoff": 4,
    "transferencia": 1, "decision": 1, "debate": 1,
}


def _validar_secciones(notas: dict) -> dict:
    """Recorta las notas al esqueleto del tipo y loguea todo lo que descarta."""
    tipo = notas.get("tipo_reunion", "operativa")
    if tipo not in _TIPOS_VALIDOS:
        log.warning(f"   Tipo de reunion no valido ('{tipo}') -> 'operativa'")
        tipo = "operativa"
        notas["tipo_reunion"] = tipo

    # El schema viejo traia "resumen"; ahora la primera capa es "objetivo".
    if not notas.get("objetivo") and notas.get("resumen"):
        notas["objetivo"] = notas["resumen"]

    permitidas  = _SECCIONES_POR_TIPO[tipo]
    max_temas   = _MAX_TEMAS_POR_TIPO[tipo]
    validas     = []
    temas       = 0
    descartadas = []

    for sec in notas.get("secciones", []):
        sec_id = str(sec.get("id", "")).strip().lower()
        sec_id = _ALIAS_IDS.get(sec_id, sec_id)
        sec["id"] = sec_id          # _partir_secciones ordena por id
        titulo = sec.get("titulo") or sec_id or "?"

        # Bloque de tema: "tema_1", "tema_central", "tema_debate"…
        es_tema = sec_id.startswith("tema")
        # Una seccion inventada pero narrativa es un bloque de tema con otro
        # nombre: la aceptamos como tal en vez de perder el contenido.
        if not es_tema and sec_id not in permitidas and sec.get("tipo") == "texto":
            es_tema = True

        if es_tema:
            temas += 1
            if temas > max_temas:
                descartadas.append(
                    f"'{titulo}' (el tipo '{tipo}' admite {max_temas} bloque/s de tema)"
                )
                continue
        elif sec_id not in permitidas:
            descartadas.append(f"'{titulo}' (no existe en el tipo '{tipo}')")
            continue

        contenido = sec.get("contenido")
        if isinstance(contenido, list):
            tope = _TOPE_ITEMS.get(sec_id, _TOPE_ITEMS_DEFAULT)
            if len(contenido) > tope:
                log.warning(f"   Seccion '{titulo}': {len(contenido)} items -> recortada a {tope}")
                sec["contenido"] = contenido[:tope]
        elif isinstance(contenido, str):
            # Recortar prosa la dejaria mutilada: solo avisamos. Un bloque que se
            # pasa de largo suele ser uno que se comio los acuerdos o las acciones.
            palabras = len(contenido.split())
            if palabras > _TOPE_PALABRAS_TEXTO:
                log.warning(f"   Seccion '{titulo}': {palabras} palabras (se esperaban ~80)")

        validas.append(sec)

    if len(validas) > _MAX_SECCIONES:
        for sec in validas[_MAX_SECCIONES:]:
            descartadas.append(f"'{sec.get('titulo', '?')}' (mas de {_MAX_SECCIONES} secciones)")
        validas = validas[:_MAX_SECCIONES]

    for motivo in descartadas:
        log.warning(f"   Seccion descartada: {motivo}")

    notas["secciones"] = validas
    return notas


def generar_notas(transcript: str, nombre_archivo: str, tipo_forzado: str = None) -> dict:
    proyecto = detectar_proyecto(nombre_archivo)
    api_key  = os.getenv("ANTHROPIC_API_KEY")

    if not api_key:
        raise ValueError("No se encontro ANTHROPIC_API_KEY en el archivo .env")

    MAX_CHARS = 180_000
    if len(transcript) > MAX_CHARS:
        log.warning(f"   Transcript muy largo, truncando a {MAX_CHARS} chars...")
        transcript = transcript[:MAX_CHARS] + "\n\n[... truncado ...]"

    prompt_template = _leer_prompt_notas()

    # Si el usuario forzó un tipo, se lo indicamos a Claude y saltamos la clasificación
    if tipo_forzado:
        tipo_override = f"TIPO DE REUNIÓN DEFINIDO POR EL USUARIO: {tipo_forzado}. No clasifiques, usá este tipo directamente."
        instruccion_tipo = f"El tipo ya fue definido: {tipo_forzado}. Pasá directamente al Paso 2."
        log.info(f"   Tipo de reunión forzado: {tipo_forzado}")
    else:
        tipo_override = ""
        instruccion_tipo = "Analizá el transcript y elegí el tipo que mejor represente el espíritu de la reunión."

    glosario = leer_glosario(proyecto)
    hoy      = datetime.now()
    prompt = prompt_template.replace("{{NOMBRE_ARCHIVO}}", nombre_archivo)
    prompt = prompt.replace("{{FECHA_HOY}}", _con_dia_semana(hoy))
    prompt = prompt.replace("{{CALENDARIO}}", _calendario_referencia(hoy))
    prompt = prompt.replace("{{PROYECTO}}", proyecto)
    prompt = prompt.replace("{{TRANSCRIPT}}", transcript)
    prompt = prompt.replace("{{TIPO_OVERRIDE}}", tipo_override)
    prompt = prompt.replace("{{INSTRUCCION_TIPO}}", instruccion_tipo)
    prompt = prompt.replace("{{GLOSARIO}}", glosario or "Sin glosario definido para este proyecto.")

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    # Modelo y tope de respuesta salen de configuracion.toml, que explica por que
    # son los que son. 4096 se quedaba corto: una reunion larga con muchos
    # accionables cortaba la respuesta y la ultima seccion salia mutilada.
    payload = {
        "model": MODELO_MINUTA,
        "max_tokens": MAX_TOKENS_MINUTA,
        "messages": [
            {"role": "user", "content": prompt}
        ],
    }

    respuesta = _llamar_claude_con_retry(CLAUDE_URL, headers=headers, payload=payload)

    respuesta_json = respuesta.json()

    uso = respuesta_json.get("usage", {})
    log.info(f"   Tokens usados - entrada: {uso.get('input_tokens', '?')}, "
             f"salida: {uso.get('output_tokens', '?')}")

    # Un corte por max_tokens deja el JSON incompleto; json_repair lo cierra igual
    # y la minuta sale con la ultima seccion mutilada sin que nadie se entere.
    if respuesta_json.get("stop_reason") == "max_tokens":
        log.warning(
            f"   ATENCION: la respuesta se corto por max_tokens ({payload['max_tokens']}). "
            f"La minuta puede tener la ultima seccion incompleta."
        )

    # El primer bloque no siempre es el texto: los modelos que razonan antes de
    # responder (Sonnet, Opus) devuelven primero un bloque "thinking". Buscamos
    # el primero de tipo "text" en vez de asumir la posicion 0.
    texto = next(
        (b["text"] for b in respuesta_json.get("content", [])
         if b.get("type") == "text" and b.get("text")),
        None,
    )
    if texto is None:
        raise ValueError(f"Respuesta inesperada de Claude: {respuesta_json}")
    texto = texto.strip()

    # Limpiar backticks por si acaso
    texto = re.sub(r'^```(?:json)?\n?', '', texto)
    texto = re.sub(r'\n?```$', '', texto)

    # Normalizar nombres propios mal transcritos según el glosario del proyecto.
    texto = normalizar(texto, proyecto)

    try:
        return _validar_secciones(json.loads(texto))
    except json.JSONDecodeError:
        try:
            from json_repair import repair_json
            texto_reparado = repair_json(texto)
            resultado = json.loads(texto_reparado)
            log.warning("   JSON reparado automaticamente")
            return _validar_secciones(resultado)
        except Exception as e:
            log.error(f"Error parseando JSON: {e}")
            log.error(f"Respuesta (primeros 500 chars): {texto[:500]}")
            raise ValueError(f"Claude no devolvio un JSON valido: {e}")
