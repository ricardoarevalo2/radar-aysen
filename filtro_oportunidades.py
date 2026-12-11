#!/usr/bin/env python3
"""
Módulo compartido de clasificación inteligente de oportunidades y validación opcional con IA
(Gemini Flash-Lite) para Compra Ágil y Licitaciones Públicas.

Principios de diseño:
  1. Las coincidencias directas de rubro ONU (OPORTUNIDAD) NUNCA se descartan por exclusiones ni IA.
  2. Los casos POSIBLE aplican:
     - Limpieza de frases administrativas/técnicas engañosas (ej. "adjuntar fotografía", "neumático radial").
     - Separación de campos: palabras fuertes buscan en título + ítems + descripción;
       palabras ambiguas ("radio", "radial", "fotografía", "difusión", "aviso") solo activan
       si aparecen en el título o en el nombre del ítem/producto.
     - Exclusión contextual por prefijos ONU y términos negativos, con válvula de seguridad
       (palabras_salvavidas) para no perder nunca oportunidades reales de medios/audiovisual.
  3. Si existe GEMINI_API_KEY (en variable de entorno o config.py) y el perfil define
     "contexto_ia", los casos POSIBLE pasan además por Gemini Flash-Lite (una sola vez por código,
     con caché en cache_ia.json) para descartar falsos positivos evidentes y generar un resumen
     de 1 línea explicando por qué aplica al giro. Si no hay clave o falla la API, sigue
     funcionando normalmente con las reglas contextuales.
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

GEMINI_MODELOS = (
    "gemini-2.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-2.0-flash",
)
_MODELO_DETECTADO = None
DIAS_CACHE_IA = 30
MAX_LLAMADAS_IA_POR_CORRIDA = 15
ZONA_DEFAULT = timezone(timedelta(hours=-3))


def preparar_perfil(p):
    """Enriquece un dict de perfil cargado desde perfiles/*.json con patrones compilados."""
    p["regiones"] = [int(r) for r in p.get("regiones", [])]
    p["rubros"] = {str(k): v for k, v in p.get("rubros", {}).items()}
    p["prefijos"] = {c[:6]: n for c, n in p["rubros"].items()}
    p["palabras"] = [w.lower() for w in p.get("palabras", [])]
    p["palabras_ambiguas"] = [w.lower() for w in p.get("palabras_ambiguas", [])]
    p["palabras_salvavidas"] = [w.lower() for w in p.get("palabras_salvavidas", [])]
    p["excluir"] = [w.lower() for w in p.get("excluir", [])]
    p["excluir_contextual"] = [w.lower() for w in p.get("excluir_contextual", [])]
    p["excluir_prefijos_onu"] = [str(x).strip() for x in p.get("excluir_prefijos_onu", []) if str(x).strip()]
    p["frases_ignorar_rx"] = [
        re.compile(rx, re.IGNORECASE) for rx in p.get("frases_ignorar", [])
    ]
    p["patrones"] = {w: re.compile(r"\b" + re.escape(w) + r"\b") for w in p["palabras"]}
    p["patrones_ambiguos"] = {w: re.compile(r"\b" + re.escape(w) + r"\b") for w in p["palabras_ambiguas"]}
    p["patrones_salvavidas"] = [re.compile(r"\b" + re.escape(w) + r"\b") for w in p["palabras_salvavidas"]]
    p["carpeta"] = p.get("carpeta", "").strip("/")
    return p


def _extraer_items(detalle):
    """Devuelve lista uniforme de dicts de productos tanto para Compra Ágil como Licitaciones."""
    items = detalle.get("productos_solicitados")
    if items is None:
        items = detalle.get("productos")
    return items or []


def _limpiar_frases(texto, frases_rx):
    if not texto or not frases_rx:
        return texto
    out = texto
    for rx in frases_rx:
        out = rx.sub(" ", out)
    return out


def clasificar_oportunidad(detalle, perfil):
    """
    Clasifica una compra o licitación para un perfil.
    Devuelve ('OPORTUNIDAD'|'POSIBLE'|None, motivos: list[str]).
    """
    items = _extraer_items(detalle)

    # 1) Calce directo por rubro ONU (6 dígitos) -> siempre OPORTUNIDAD
    rubros_hit = set()
    codigos_onu = []
    for it in items:
        if isinstance(it, dict):
            for campo in ("codigo_producto", "codigo_categoria"):
                cod = str(it.get(campo) or "").strip()
                if cod:
                    codigos_onu.append(cod)
                    if len(cod) >= 6 and cod[:6] in perfil["prefijos"]:
                        rubros_hit.add(perfil["prefijos"][cod[:6]])
        elif isinstance(it, (list, tuple)) and it:
            cod = str(it[0] or "").strip()
            if cod:
                codigos_onu.append(cod)
                if len(cod) >= 6 and cod[:6] in perfil["prefijos"]:
                    rubros_hit.add(perfil["prefijos"][cod[:6]])

    if rubros_hit:
        return "OPORTUNIDAD", sorted(rubros_hit)

    # 2) Preparar campos separados: título+nombres de ítems vs texto completo
    nombre = str(detalle.get("nombre") or "")
    descripcion = str(detalle.get("descripcion") or "")

    nombres_items = []
    descs_items = []
    for it in items:
        if isinstance(it, dict):
            nombres_items.append(str(it.get("nombre") or ""))
            if it.get("categoria"):
                nombres_items.append(str(it.get("categoria") or ""))
            descs_items.append(str(it.get("descripcion") or ""))
        elif isinstance(it, (list, tuple)):
            if len(it) > 1:
                nombres_items.append(str(it[1] or ""))
            if len(it) > 3:
                descs_items.append(str(it[3] or ""))

    titulo_e_items = " ".join([nombre] + nombres_items).lower()
    texto_completo = " ".join([nombre, descripcion] + nombres_items + descs_items).lower()

    # Exclusiones duras (siempre bloquean POSIBLE, ej. vigilancia/CCTV)
    if any(x in texto_completo for x in perfil["excluir"]):
        return None, []

    frases_rx = perfil.get("frases_ignorar_rx") or []
    titulo_e_items_limpio = _limpiar_frases(titulo_e_items, frases_rx)
    texto_completo_limpio = _limpiar_frases(texto_completo, frases_rx)

    # Válvula de seguridad: si hay señal inequívoca de medios/audiovisual, no aplican exclusiones contextuales
    salvavidas = any(rx.search(texto_completo_limpio) for rx in perfil.get("patrones_salvavidas", []))

    if not salvavidas:
        # Exclusión por palabras contextuales (ej. automotriz, catering, mobiliario, obra civil)
        if any(x in texto_completo for x in perfil.get("excluir_contextual", [])):
            return None, []

        # Exclusión por familia ONU claramente ajena (si >= 60% de los códigos presentes pertenecen a familias excluidas)
        pref_excl = perfil.get("excluir_prefijos_onu") or []
        if pref_excl and codigos_onu:
            cods_unicos = list(dict.fromkeys(codigos_onu))
            ajenos = sum(1 for c in cods_unicos if any(c.startswith(px) for px in pref_excl))
            if ajenos / len(cods_unicos) >= 0.6:
                return None, []

    # Coincidencias: palabras fuertes en texto completo limpio; ambiguas solo en título + nombres de ítems
    hits = set()
    for w, rx in perfil.get("patrones", {}).items():
        if rx.search(texto_completo_limpio):
            hits.add(w)
    for w, rx in perfil.get("patrones_ambiguos", {}).items():
        if rx.search(titulo_e_items_limpio):
            hits.add(w)

    if hits:
        return "POSIBLE", sorted(hits)
    return None, []


# ───────────── VALIDACIÓN OPCIONAL CON GEMINI FLASH-LITE ─────────────

def obtener_gemini_api_key(carpeta):
    """Obtiene GEMINI_API_KEY desde entorno o config.py (en carpeta o carpeta padre)."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    padre = os.path.dirname(carpeta)
    for ruta in (carpeta, padre):
        if ruta and ruta not in sys.path:
            sys.path.append(ruta)
    try:
        import config  # type: ignore
        return str(getattr(config, "GEMINI_API_KEY", "") or "").strip()
    except Exception:
        return ""


def cargar_cache_ia(carpeta):
    ruta = os.path.join(carpeta, "cache_ia.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def guardar_cache_ia(carpeta, cache_ia, ahora=None):
    ahora = ahora or datetime.now(ZONA_DEFAULT)
    limite = ahora - timedelta(days=DIAS_CACHE_IA)
    limpio = {}
    for k, v in cache_ia.items():
        if not isinstance(v, dict):
            continue
        visto = v.get("visto")
        if visto:
            try:
                dt = datetime.fromisoformat(str(visto))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=ZONA_DEFAULT)
                if dt < limite:
                    continue
            except ValueError:
                pass
        limpio[k] = v

    ruta = os.path.join(carpeta, "cache_ia.json")
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(limpio, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)


def _construir_prompt_ia(detalle, perfil, motivos):
    items = _extraer_items(detalle)
    lista_items = []
    for it in items[:10]:
        if isinstance(it, dict):
            cod = str(it.get("codigo_producto") or it.get("codigo_categoria") or "").strip()
            nom = str(it.get("nombre") or "").strip()
            desc = str(it.get("descripcion") or "").strip()[:140]
            lista_items.append(f"- [{cod}] {nom}" + (f": {desc}" if desc else ""))
        elif isinstance(it, (list, tuple)):
            cod = str(it[0] or "").strip() if len(it) > 0 else ""
            nom = str(it[1] or "").strip() if len(it) > 1 else ""
            lista_items.append(f"- [{cod}] {nom}")

    nombre = str(detalle.get("nombre") or "").strip()
    descripcion = str(detalle.get("descripcion") or "").strip()[:1200]
    rubros_txt = ", ".join(perfil.get("rubros", {}).values())

    return (
        "Eres un analista comercial que filtra oportunidades de Mercado Público de Chile.\n"
        f"EMPRESA: {perfil.get('nombre', '')}\n"
        f"GIRO: {perfil.get('contexto_ia', '')}\n"
        f"RUBROS INSCRITOS: {rubros_txt}\n\n"
        "OPORTUNIDAD DETECTADA POR PALABRA CLAVE (POSIBLE):\n"
        f"- Palabras activadoras: {', '.join(motivos)}\n"
        f"- Título: {nombre}\n"
        f"- Descripción: {descripcion or '(sin descripción)'}\n"
        f"- Ítems solicitados:\n" + ("\n".join(lista_items) if lista_items else "- (sin detalle de ítems)") + "\n\n"
        "INSTRUCCIONES:\n"
        "1. Decide si esta oportunidad realmente podría corresponder a un servicio o producto que la empresa ofrece.\n"
        "2. Filosofía conservadora: ante duda razonable, responde aplica=true (preferimos un falso positivo antes que perder un negocio real).\n"
        "3. Responde aplica=false SOLO si es un falso positivo evidente y claramente ajeno al giro "
        "(ej: mantención/repuestos de vehículos, neumáticos, hoteles/alojamiento, catering/alimentos, "
        "aseo, ferretería/construcción, insumos médicos, merchandising físico puro como jarros/poleras/botellas, "
        "o cuando 'foto'/'fotografía'/'radio'/'difusión' aparece solo como requisito administrativo).\n"
        "4. Escribe 'resumen' en español de máximo 105 caracteres: si aplica=true, explica en 1 línea concreta por qué sí sirve a la empresa; "
        "si aplica=false, explica brevemente por qué es falso positivo.\n"
        "Responde EXCLUSIVAMENTE un objeto JSON válido con este formato:\n"
        '{"aplica": true, "resumen": "..."}'
    )


def _descubrir_modelo_gemini(api_key):
    """Consulta /v1beta/models para elegir automáticamente el modelo flash-lite/flash disponible."""
    try:
        r = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": api_key},
            timeout=15,
        )
    except requests.RequestException as e:
        print(f"   ⚠️  No se pudo listar modelos Gemini ({e.__class__.__name__}).")
        return None
    if r.status_code != 200:
        msg = r.text[:160].replace(api_key, "***")
        print(f"   ⚠️  Error listando modelos Gemini (HTTP {r.status_code}): {msg}")
        return None
    try:
        modelos = r.json().get("models") or []
    except Exception:
        return None

    candidatos = []
    for m in modelos:
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        nombre = str(m.get("name") or "").replace("models/", "")
        low = nombre.lower()
        if "gemini" not in low or "embedding" in low or "tts" in low or "image" in low or "audio" in low:
            continue
        # Prioridad: flash-lite > flash > otros gemini
        if "flash-lite" in low:
            prio = 0
        elif "flash" in low:
            prio = 1
        else:
            prio = 2
        candidatos.append((prio, nombre))

    if not candidatos:
        print("   ⚠️  No se encontraron modelos Gemini compatibles con generateContent.")
        return None
    candidatos.sort(key=lambda x: (x[0], x[1]), reverse=False)
    # Dentro de la misma prioridad, preferir versión más nueva (orden descendente por nombre)
    mejor_prio = candidatos[0][0]
    mismos = sorted([n for p, n in candidatos if p == mejor_prio], reverse=True)
    elegido = mismos[0]
    print(f"   🤖 Modelo Gemini detectado automáticamente: {elegido}")
    return elegido


def _llamar_gemini(prompt, api_key):
    global _MODELO_DETECTADO
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 180,
            "responseMimeType": "application/json",
        },
    }

    orden = [_MODELO_DETECTADO] if _MODELO_DETECTADO else list(GEMINI_MODELOS)
    hubo_404 = False

    def intentar(modelo):
        nonlocal hubo_404
        global _MODELO_DETECTADO
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
        try:
            r = requests.post(url, headers=headers, json=body, timeout=18)
        except requests.RequestException as e:
            print(f"   ⚠️  IA no disponible ({e.__class__.__name__}); se conserva POSIBLE por reglas.")
            return "ERROR", None

        if r.status_code == 404:
            hubo_404 = True
            return "404", None
        if r.status_code != 200:
            msg = r.text[:160].replace(api_key, "***").replace("\n", " ")
            print(f"   ⚠️  IA HTTP {r.status_code} ({modelo}): {msg}")
            return "ERROR", None
        try:
            data = r.json()
            texto = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if texto.startswith("```"):
                texto = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto, flags=re.S).strip()
            parsed = json.loads(texto)
            if isinstance(parsed, dict) and "aplica" in parsed:
                _MODELO_DETECTADO = modelo
                aplica = bool(parsed["aplica"])
                resumen = str(parsed.get("resumen") or "").strip().replace("\n", " ")[:120]
                return "OK", (aplica, resumen)
        except Exception as e:
            print(f"   ⚠️  Respuesta IA inesperada ({modelo}: {e.__class__.__name__}); se conserva POSIBLE por reglas.")
            return "ERROR", None
        return "ERROR", None

    for modelo in orden:
        estado, res = intentar(modelo)
        if estado == "OK":
            return res
        if estado == "ERROR":
            return None

    # Si todos los nombres probados dieron 404, descubrir automáticamente el modelo activo
    if hubo_404:
        elegido = _descubrir_modelo_gemini(api_key)
        if elegido and elegido not in orden:
            estado, res = intentar(elegido)
            if estado == "OK":
                return res
        print("   ⚠️  Ningún modelo Gemini respondió 200; se conservan POSIBLE por reglas.")
    return None


def validar_posible_con_ia(codigo, detalle, perfil, motivos, cache_ia, api_key, presupuesto, ahora=None):
    """
    Valida un caso POSIBLE con Gemini Flash-Lite si hay api_key y perfil['contexto_ia'].
    Devuelve (conservar: bool, resumen_ia: str).
    `presupuesto` es una lista de 1 elemento [restantes] para limitar llamadas por corrida.
    """
    if not api_key or not perfil.get("contexto_ia"):
        return True, ""

    clave = f"{perfil['id']}:{codigo}"
    if clave in cache_ia:
        entry = cache_ia[clave]
        return bool(entry.get("aplica", True)), str(entry.get("resumen") or "")

    if presupuesto[0] <= 0:
        return True, ""

    presupuesto[0] -= 1
    prompt = _construir_prompt_ia(detalle, perfil, motivos)
    res = _llamar_gemini(prompt, api_key)
    if res is None:
        return True, ""

    aplica, resumen = res
    ahora = ahora or datetime.now(ZONA_DEFAULT)
    cache_ia[clave] = {
        "aplica": aplica,
        "resumen": resumen,
        "visto": ahora.isoformat(timespec="seconds"),
    }
    estado_lbl = "✓ aplica" if aplica else "✗ descartada"
    print(f"   🤖 IA [{codigo}] {estado_lbl}: {resumen}")
    return aplica, resumen
