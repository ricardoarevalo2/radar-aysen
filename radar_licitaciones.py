#!/usr/bin/env python3
"""
RADAR LICITACIONES PÚBLICAS — módulo aislado con caché persistente (API v1)

Consulta las licitaciones activas en api.mercadopublico.cl/servicios/v1/publico/licitaciones.json,
filtra las que pertenecen a la Región de Aysén (o mencionan sus comunas) y genera un archivo
`licitaciones.json` por cada perfil activo en perfiles/.

Mantiene un caché persistente en `cache_licitaciones.json` con:
  - detalles de licitaciones de Aysén (activas y recientes para historial),
  - códigos ya revisados y descartados de otras regiones,
  - prefijos de unidades aprendidos (Aysén y otras regiones),
de modo que las corridas siguientes solo consulten licitaciones nuevas (secuencialmente,
respetando los límites de la API v1) y terminen en pocos segundos.

Uso local:    python3 radar_licitaciones.py             (genera reportes/<carpeta>/licitaciones.json)
En GitHub:    RADAR_MODO=web python3 radar_licitaciones.py (genera docs/<carpeta>/licitaciones.json)
Opciones:     --refrescar-organismos   fuerza re-escaneo de BuscarComprador/CodigoOrganismo
"""

import json
import os
import re
import sys
import time
import unicodedata
import warnings
from datetime import datetime, timedelta, timezone

warnings.filterwarnings("ignore", message=".*urllib3 v2 only supports OpenSSL.*")
import requests  # noqa: E402

CARPETA = os.path.dirname(os.path.abspath(__file__))
PADRE = os.path.dirname(CARPETA)
for ruta_sys in (CARPETA, PADRE):
    if ruta_sys not in sys.path:
        sys.path.insert(0, ruta_sys)

from filtro_oportunidades import (  # noqa: E402
    MAX_LLAMADAS_IA_POR_CORRIDA,
    cargar_cache_ia,
    clasificar_oportunidad,
    guardar_cache_ia,
    obtener_gemini_api_key,
    preparar_perfil,
    validar_posible_con_ia,
)

# Ticket igual que radar_compra_agil.py: variable de entorno o config.py local
TICKET = os.environ.get("COMPRA_AGIL_TICKET", "").strip()
if not TICKET:
    try:
        from config import TICKET  # noqa: F401
    except ImportError:
        sys.exit('❌ Falta el ticket: crea config.py con TICKET = "..." o define COMPRA_AGIL_TICKET.')

MODO_WEB = os.environ.get("RADAR_MODO") == "web"

# ───────────── CONFIGURACIÓN ─────────────
URL_LICITACIONES = "https://api.mercadopublico.cl/servicios/v1/publico/licitaciones.json"
URL_COMPRADORES = "https://api.mercadopublico.cl/servicios/v1/Publico/Empresas/BuscarComprador"
CARPETA_PERFILES = os.path.join(CARPETA, "perfiles")
CACHE_PATH = os.path.join(CARPETA, "cache_licitaciones.json")
SALIDA = os.path.join(CARPETA, "docs" if MODO_WEB else "reportes")

ZONA = timezone(timedelta(hours=-3))
try:
    from zoneinfo import ZoneInfo
    ZONA_MP = ZoneInfo("America/Santiago")
except Exception:
    ZONA_MP = ZONA

PAUSA_DETALLE = 1.6          # pausa secuencial entre detalles (API v1 rechaza concurrencia con 429)
PAUSA_ORGANISMO = 1.6        # pausa secuencial al refrescar organismos de Aysén
HORAS_NUEVA = 24             # ventana para marcar una licitación como NUEVA
DIAS_HISTORIAL = 7           # días que se conservan licitaciones cerradas en historial/caché
HORAS_REFRESCO_ORGS = 24     # frecuencia de re-escaneo de BuscarComprador + CodigoOrganismo
MAX_DETALLES_POR_CORRIDA = 260  # resguardo para nunca quedar colgado en una corrida
GUARDAR_CADA = 15            # persiste el caché cada N detalles nuevos
# ─────────────────────────────────────────

SESION = requests.Session()


def normalizar(texto):
    """Pasa a minúsculas y quita tildes para comparaciones geográficas."""
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", str(texto))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


COMUNAS_AYSEN_EXACTAS = {
    "coyhaique",
    "coihaique",
    "aysen",
    "puerto aysen",
    "cisnes",
    "puerto cisnes",
    "guaitecas",
    "las guaitecas",
    "melinka",
    "lago verde",
    "chile chico",
    "rio ibanez",
    "cochrane",
    "tortel",
    "caleta tortel",
}

TERMINOS_AYSEN_TEXTO = [
    "aysen",
    "coyhaique",
    "coihaique",
    "puerto aysen",
    "puerto chacabuco",
    "puerto cisnes",
    "comuna de cisnes",
    "municipalidad de cisnes",
    "guaitecas",
    "melinka",
    "lago verde",
    "chile chico",
    "rio ibanez",
    "puerto ibanez",
    "puerto tranquilo",
    "puerto guadal",
    "puerto aguirre",
    "manihuales",
    "puyuhuapi",
    "villa o'higgins",
    "villa ohiggins",
    "municipalidad de o'higgins",
    "municipalidad de o higgins",
    "comuna de o'higgins",
    "comuna de o higgins",
    "caleta tortel",
    "tortel",
    "xi region",
    "region de aysen",
    "carlos ibanez del campo",
]

PATRONES_AYSEN_TEXTO = [
    re.compile(r"\b" + re.escape(t) + r"\b") for t in TERMINOS_AYSEN_TEXTO
]
PATRON_COCHRANE_VALIDO = re.compile(
    r"(?<!lord\s)(?<!almirante\s)(?<!calle\s)(?<!av\.\s)(?<!avenida\s)\bcochrane\b"
)
PATRON_CISNES_VALIDO = re.compile(
    r"(?<!los\s)(?<!lago\s)(?<!pasaje\s)(?<!calle\s)\bcisnes\b"
)

OTRAS_REGIONES_TITULO = [
    "arica", "parinacota", "tarapaca", "iquique", "antofagasta", "calama",
    "atacama", "copiapo", "coquimbo", "la serena", "ovalle", "valparaiso",
    "vina del mar", "quilpue", "quillota", "san antonio", "metropolitana",
    "santiago", "maipu", "puente alto", "las condes", "providencia", "nunoa",
    "la florida", "san bernardo", "rancagua", "maule", "talca", "curico",
    "linares", "nuble", "chillan", "biobio", "bio bio", "bio-bio", "concepcion",
    "talcahuano", "los angeles", "araucania", "temuco", "villarrica", "angol",
    "los rios", "valdivia", "los lagos", "puerto montt", "osorno", "castro",
    "chiloe", "ancud", "magallanes", "punta arenas", "puerto natales",
]
PATRON_OTRAS_REGIONES = re.compile(
    r"\b(" + "|".join(re.escape(x) for x in OTRAS_REGIONES_TITULO) + r")\b"
)


def llamar_api(url, params, intentos=5, timeout=60):
    """GET secuencial a la API v1 de Mercado Público con reintentos ante 429 o 5xx."""
    params_con_ticket = dict(params or {})
    params_con_ticket["ticket"] = TICKET

    for intento in range(1, intentos + 1):
        try:
            r = SESION.get(url, params=params_con_ticket, timeout=timeout)
        except requests.RequestException as e:
            msg = str(e).replace(TICKET, "***")
            print(f"   ⚠️  Error de conexión ({e.__class__.__name__}), reintento {intento}/{intentos}... {msg[:80]}")
            time.sleep(3 * intento)
            continue

        if r.status_code == 200:
            try:
                data = r.json()
            except ValueError:
                print(f"   ⚠️  Respuesta no JSON, reintento {intento}/{intentos}...")
                time.sleep(3 * intento)
                continue
            if isinstance(data, dict) and "Codigo" in data and "Listado" not in data and "listaEmpresas" not in data:
                codigo_err = data.get("Codigo")
                mensaje_err = data.get("Mensaje", "")
                if codigo_err == 10500 or "peticiones" in str(mensaje_err).lower():
                    espera = min(5 * intento, 15)
                    time.sleep(espera)
                    continue
                return None
            return data

        if r.status_code == 401:
            sys.exit("❌ La API rechazó el ticket (401).")

        if r.status_code == 429:
            try:
                espera_raw = int(r.headers.get("Retry-After", 8))
            except (ValueError, TypeError):
                espera_raw = 8
            espera = min(max(espera_raw, 6), 20)
            print(f"   ⏳ API saturada (429). Esperando {espera} s...")
            time.sleep(espera)
            continue

        if r.status_code in (500, 502, 503, 504):
            espera = min(4 * intento, 20)
            print(f"   ⏳ API lenta ({r.status_code}), reintento {intento}/{intentos} en {espera} s...")
            time.sleep(espera)
            continue

        texto_err = r.text[:160].replace(TICKET, "***")
        print(f"   ❌ HTTP {r.status_code}: {texto_err}")
        return None
    return None


def a_local(iso):
    """Interpreta fechas de Mercado Público en zona horaria de Chile continental."""
    if not iso:
        return None
    try:
        s = str(iso).strip()
        d = datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
        return d.replace(tzinfo=ZONA_MP)
    except ValueError:
        return None


def iso_a_dt(iso_str):
    if not iso_str:
        return None
    try:
        d = datetime.fromisoformat(str(iso_str))
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZONA_MP)
        return d
    except (ValueError, TypeError):
        return None


def cargar_perfiles():
    """Carga perfiles activos igual que radar_compra_agil.py."""
    perfiles = []
    for nombre in sorted(os.listdir(CARPETA_PERFILES)):
        if not nombre.endswith(".json"):
            continue
        with open(os.path.join(CARPETA_PERFILES, nombre), encoding="utf-8") as f:
            p = json.load(f)
        if p.get("activo", True) is False:
            continue
        p["id"] = nombre[:-5]
        preparar_perfil(p)
        perfiles.append(p)
    if not perfiles:
        sys.exit("❌ No hay perfiles activos en perfiles/.")
    return perfiles


def cargar_cache():
    vacio = {
        "version": 1,
        "actualizado": None,
        "orgs_actualizado": None,
        "prefijos_aysen_orgs": [],
        "aysen": {},
        "descartadas": {},
        "prefijos_otra_region": {},
    }
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return vacio
        for k, v in vacio.items():
            data.setdefault(k, v)
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return vacio


def guardar_cache(cache):
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CACHE_PATH)


def cargar_prefijos_compra_agil():
    """Lee (sin modificar) cache_compras.json para reutilizar prefijos de unidades de Aysén."""
    prefijos = set()
    for ruta in (
        os.path.join(CARPETA, "cache_compras.json"),
        os.path.join(PADRE, "cache_compras.json"),
    ):
        if not os.path.exists(ruta):
            continue
        try:
            with open(ruta, encoding="utf-8") as f:
                cache_ca = json.load(f)
            for cod, det in cache_ca.items():
                reg = det.get("_region") if isinstance(det, dict) else None
                if reg in (11, None):
                    pref = cod.split("-")[0]
                    if pref.isdigit():
                        prefijos.add(pref)
        except (OSError, json.JSONDecodeError):
            continue
    return prefijos


def menciona_aysen(texto, estricto=False):
    norm = normalizar(texto)
    if not norm:
        return False
    for rx in PATRONES_AYSEN_TEXTO:
        if rx.search(norm):
            return True
    if not estricto:
        if PATRON_COCHRANE_VALIDO.search(norm):
            return True
        if PATRON_CISNES_VALIDO.search(norm):
            return True
    return False


def evaluar_aysen(lic):
    """Determina si una licitación pertenece a Aysén o menciona sus comunas."""
    comp = lic.get("Comprador") or {}
    region = normalizar(comp.get("RegionUnidad"))
    comuna = normalizar(comp.get("ComunaUnidad")).strip()
    unidad = comp.get("NombreUnidad") or ""
    organismo = comp.get("NombreOrganismo") or ""

    if "aysen" in region:
        return True, f"Región comprador: {(comp.get('RegionUnidad') or '').strip()}"

    if comuna in COMUNAS_AYSEN_EXACTAS:
        return True, f"Comuna comprador: {(comp.get('ComunaUnidad') or '').strip()}"

    if comuna in ("o'higgins", "ohiggins", "o higgins", "villa o'higgins") and "libertador" not in region and "o'higgins" not in region:
        return True, f"Comuna comprador: {(comp.get('ComunaUnidad') or '').strip()}"

    texto_geo = " ".join([
        lic.get("Nombre") or "",
        lic.get("Descripcion") or "",
        unidad,
        organismo,
        lic.get("DireccionEntrega") or "",
        lic.get("DireccionVisita") or "",
    ])
    if menciona_aysen(texto_geo, estricto=True):
        reg_lbl = (comp.get("RegionUnidad") or "sin región").strip()
        return True, f"Menciona Aysén/comuna (comprador: {reg_lbl})"

    return False, ""


def normalizar_detalle_aysen(lic, motivo_geo, ahora, visto_previo=None):
    """Extrae un diccionario compacto y normalizado para guardar en cache_licitaciones.json."""
    comp = lic.get("Comprador") or {}
    fechas = lic.get("Fechas") or {}
    items = ((lic.get("Items") or {}).get("Listado")) or []

    pub_dt = a_local(fechas.get("FechaPublicacion"))
    cierre_dt = a_local(lic.get("FechaCierre") or fechas.get("FechaCierre"))

    monto_raw = lic.get("MontoEstimado")
    try:
        monto = float(monto_raw) if monto_raw not in (None, "") and float(monto_raw) > 0 else None
    except (TypeError, ValueError):
        monto = None

    moneda = (lic.get("Moneda") or "CLP").strip() or "CLP"
    codigo = lic.get("CodigoExterno") or ""

    productos = []
    for it in items:
        cod_prod = str(it.get("CodigoProducto") or "").strip()
        cod_cat = str(it.get("CodigoCategoria") or "").strip()
        productos.append({
            "codigo_producto": cod_prod,
            "codigo_categoria": cod_cat,
            "nombre": (it.get("NombreProducto") or "").strip(),
            "categoria": (it.get("Categoria") or "").strip(),
            "descripcion": (it.get("Descripcion") or "").strip(),
            "cantidad": it.get("Cantidad"),
        })

    return {
        "codigo": codigo,
        "tipo_licitacion": (lic.get("Tipo") or "").strip(),
        "nombre": (lic.get("Nombre") or "").strip(),
        "descripcion": (lic.get("Descripcion") or "").strip(),
        "organismo": (comp.get("NombreOrganismo") or "").strip(),
        "unidad": (comp.get("NombreUnidad") or "").strip(),
        "comuna": (comp.get("ComunaUnidad") or "").strip(),
        "region": (comp.get("RegionUnidad") or "").strip(),
        "motivo_geo": motivo_geo,
        "monto": monto,
        "moneda": moneda,
        "estado": (lic.get("Estado") or "Publicada").strip(),
        "codigo_estado": lic.get("CodigoEstado"),
        "publicacion": pub_dt.strftime("%d-%m %H:%M") if pub_dt else "",
        "publicacion_iso": pub_dt.isoformat() if pub_dt else "",
        "cierre": cierre_dt.strftime("%d-%m %H:%M") if cierre_dt else "",
        "cierre_iso": cierre_dt.isoformat() if cierre_dt else "",
        "productos": productos,
        "link": f"https://www.mercadopublico.cl/Procurement/Modules/RFB/DetailsAcquisition.aspx?idlicitacion={codigo}",
        "visto": visto_previo or ahora.isoformat(timespec="seconds"),
        "ultima_activa_iso": ahora.isoformat(timespec="seconds"),
        "removida_iso": None,
    }


def clasificar_cache(det, perfil):
    """Aplica el mismo filtro contextual inteligente que radar_compra_agil.py."""
    return clasificar_oportunidad(det, perfil)


def coincide_titulo_algun_perfil(nombre, perfiles):
    texto = (nombre or "").lower()
    norm = normalizar(texto)
    if PATRON_OTRAS_REGIONES.search(norm) and not menciona_aysen(norm, estricto=False):
        return False
    for perfil in perfiles:
        if any(x in texto for x in perfil["excluir"]):
            continue
        if any(rx.search(texto) for rx in perfil["patrones"].values()):
            return True
        if any(rx.search(texto) for rx in perfil.get("patrones_ambiguos", {}).values()):
            return True
    return False


def refrescar_organismos_aysen():
    """
    Consulta BuscarComprador + CodigoOrganismo para organismos de Aysén.
    Devuelve (codigos_activos: set, prefijos_unidades: set, n_orgs: int).
    """
    data = llamar_api(URL_COMPRADORES, {}, intentos=3, timeout=45)
    if not data:
        return set(), set(), 0
    empresas = data.get("listaEmpresas") or []
    organismos_aysen = []
    for emp in empresas:
        nombre = emp.get("NombreEmpresa") or ""
        cod = emp.get("CodigoEmpresa")
        if not cod:
            continue
        if menciona_aysen(nombre, estricto=False):
            norm = normalizar(nombre)
            if "o'higgins" in norm and "aysen" not in norm and "villa o'higgins" not in norm:
                continue
            organismos_aysen.append((cod, nombre))

    codigos = set()
    prefijos = set()
    for cod_org, _ in organismos_aysen:
        resp = llamar_api(
            URL_LICITACIONES,
            {"estado": "activas", "CodigoOrganismo": cod_org},
            intentos=3,
            timeout=45,
        )
        if resp and resp.get("Listado"):
            for item in resp["Listado"]:
                ce = item.get("CodigoExterno")
                if ce:
                    codigos.add(ce)
                    pref = ce.split("-")[0]
                    if pref.isdigit():
                        prefijos.add(pref)
        time.sleep(PAUSA_ORGANISMO)

    return codigos, prefijos, len(organismos_aysen)


def generar_salida_perfil(perfil, cache, codigos_activos_chile, total_aysen, ahora, cache_ia=None, gemini_key="", presupuesto_ia=None):
    """Genera licitaciones.json normalizado para un perfil activo."""
    cache_ia = cache_ia if cache_ia is not None else {}
    presupuesto_ia = presupuesto_ia if presupuesto_ia is not None else [0]
    filas = []
    historial = []

    solo_aysen = 11 in perfil["regiones"]
    if solo_aysen:
        for cod, det in cache["aysen"].items():
            tipo, motivos = clasificar_cache(det, perfil)
            if not tipo:
                continue

            es_activa = cod in codigos_activos_chile and not det.get("removida_iso")
            motivo_ia = ""
            if es_activa and tipo == "POSIBLE" and gemini_key:
                conservar, motivo_ia = validar_posible_con_ia(
                    cod, det, perfil, motivos, cache_ia, gemini_key, presupuesto_ia, ahora
                )
                if not conservar:
                    continue

            visto_dt = iso_a_dt(det.get("visto"))
            nueva = bool(visto_dt and (ahora - visto_dt) < timedelta(hours=HORAS_NUEVA))

            unidad_comuna = det.get("unidad") or ""
            comuna = det.get("comuna") or ""
            if comuna and normalizar(comuna) not in normalizar(unidad_comuna):
                unidad_comuna = f"{unidad_comuna} · {comuna}".strip(" ·")

            fila = {
                "mecanismo": "licitacion",
                "tipo": tipo,
                "motivos": motivos,
                "motivo_ia": motivo_ia,
                "nueva": nueva,
                "codigo": cod,
                "tipo_licitacion": det.get("tipo_licitacion") or "",
                "nombre": det.get("nombre") or "",
                "organismo": det.get("organismo") or "",
                "unidad": unidad_comuna,
                "comuna": comuna,
                "region": det.get("region") or "",
                "motivo_geo": det.get("motivo_geo") or "",
                "monto": det.get("monto"),
                "moneda": det.get("moneda") or "CLP",
                "publicacion": det.get("publicacion") or "",
                "publicacion_iso": det.get("publicacion_iso") or "",
                "cierre": det.get("cierre") or "",
                "cierre_iso": det.get("cierre_iso") or "",
                "estado": det.get("estado") or "Publicada",
                "descripcion": det.get("descripcion") or "",
                "productos": [
                    [
                        str(p.get("codigo_producto") or p.get("codigo_categoria") or ""),
                        p.get("nombre") or p.get("categoria") or "",
                        p.get("cantidad"),
                        (p.get("descripcion") or "").strip(),
                    ]
                    for p in det.get("productos") or []
                ],
                "sin_detalle": False,
                "link": det.get("link") or f"https://www.mercadopublico.cl/Procurement/Modules/RFB/DetailsAcquisition.aspx?idlicitacion={cod}",
            }

            if cod in codigos_activos_chile and not det.get("removida_iso"):
                filas.append(fila)
            elif det.get("removida_iso"):
                historial.append({
                    "mecanismo": "licitacion",
                    "tipo_licitacion": fila["tipo_licitacion"],
                    "codigo": cod,
                    "nombre": fila["nombre"],
                    "organismo": fila["organismo"],
                    "monto": fila["monto"],
                    "moneda": fila["moneda"],
                    "cierre_iso": fila["cierre_iso"],
                    "tipo": tipo,
                    "motivos": motivos,
                    "link": fila["link"],
                    "primera_vista_iso": det.get("visto"),
                    "removida_iso": det.get("removida_iso"),
                    "estado_api": (det.get("estado") or "cerrada").lower(),
                    "adj_nombre": None,
                    "adj_monto": None,
                    "adj_iso": None,
                })

    filas.sort(key=lambda f: f["cierre_iso"] or "9999")
    historial.sort(key=lambda h: h.get("cierre_iso") or "", reverse=True)

    datos = {
        "actualizado": ahora.isoformat(),
        "empresa": perfil.get("nombre", ""),
        "total_chile": len(codigos_activos_chile),
        "total_aysen": total_aysen,
        "filas": filas,
        "historial": historial,
    }

    destino = os.path.join(SALIDA, perfil["carpeta"]) if perfil["carpeta"] else SALIDA
    os.makedirs(destino, exist_ok=True)
    ruta_json = os.path.join(destino, "licitaciones.json")
    with open(ruta_json, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)

    ops = sum(1 for r in filas if r["tipo"] == "OPORTUNIDAD")
    pos = sum(1 for r in filas if r["tipo"] == "POSIBLE")
    print(f"   🏢 {perfil.get('nombre', perfil['id'])}: ✅ {ops} por rubro · 🔎 {pos} posibles → {ruta_json}")
    return len(filas)


def main():
    inicio = time.time()
    ahora = datetime.now(ZONA_MP)
    perfiles = cargar_perfiles()
    cache = cargar_cache()

    print(f"📡 RADAR LICITACIONES — {len(perfiles)} empresa(s) · modo {'web' if MODO_WEB else 'local'}")
    print("1) Consultando licitaciones activas en Mercado Público (API v1)...")
    data_activas = llamar_api(URL_LICITACIONES, {"estado": "activas"}, intentos=5, timeout=60)
    if not data_activas or "Listado" not in data_activas:
        print("⚠️  La API v1 de licitaciones no respondió; se conservan los licitaciones.json previos.")
        return

    listado = data_activas.get("Listado") or []
    por_codigo = {x["CodigoExterno"]: x for x in listado if x.get("CodigoExterno")}
    codigos_activos_chile = set(por_codigo.keys())
    print(f"   ✓ {len(por_codigo)} licitaciones activas en Chile")

    # 2) Refrescar organismos de Aysén solo si corresponde (primera vez, cada 24h o --refrescar-organismos)
    forzar_orgs = "--refrescar-organismos" in sys.argv
    ultimo_orgs = iso_a_dt(cache.get("orgs_actualizado"))
    necesita_orgs = (
        forzar_orgs
        or not ultimo_orgs
        or (ahora - ultimo_orgs) >= timedelta(hours=HORAS_REFRESCO_ORGS)
        or not cache.get("prefijos_aysen_orgs")
    )

    cods_org_aysen = set()
    if necesita_orgs:
        print("2) Actualizando organismos compradores de Aysén (ciclo 24h)...")
        cods_org_aysen, prefijos_orgs, n_orgs = refrescar_organismos_aysen()
        cods_org_aysen &= codigos_activos_chile
        if n_orgs > 0:
            prefijos_previos = set(cache.get("prefijos_aysen_orgs") or [])
            cache["prefijos_aysen_orgs"] = sorted(prefijos_previos | prefijos_orgs)
            cache["orgs_actualizado"] = ahora.isoformat(timespec="seconds")
            guardar_cache(cache)
            print(f"   ✓ {n_orgs} organismos revisados · {len(cods_org_aysen)} activas · {len(cache['prefijos_aysen_orgs'])} prefijos aprendidos")
    else:
        print("2) Usando prefijos de organismos de Aysén cacheados (<24h).")

    # 3) Identificar candidatas a partir de señales geográficas + títulos de perfiles
    prefijos_aysen = (
        set(cache.get("prefijos_aysen_orgs") or [])
        | cargar_prefijos_compra_agil()
        | {
            cod.split("-")[0]
            for cod, det in cache["aysen"].items()
            if cod.split("-")[0].isdigit()
            and (
                (det.get("motivo_geo") or "").startswith("Región comprador")
                or (det.get("motivo_geo") or "").startswith("Comuna comprador")
            )
        }
    )

    cods_prefijo = {ce for ce in por_codigo if ce.split("-")[0] in prefijos_aysen}
    cods_titulo_aysen = {
        ce for ce, item in por_codigo.items()
        if menciona_aysen(item.get("Nombre") or "", estricto=False)
    }
    cods_titulo_perfil = {
        ce for ce, item in por_codigo.items()
        if coincide_titulo_algun_perfil(item.get("Nombre") or "", perfiles)
    }

    cods_aysen_directas = cods_org_aysen | cods_prefijo | cods_titulo_aysen
    cods_solo_perfil = cods_titulo_perfil - cods_aysen_directas

    # Filtrar lo que ya está en caché (tanto Aysén como descartadas de otras regiones)
    prefijos_otra_region = cache.get("prefijos_otra_region") or {}
    ya_conocidas = set(cache["aysen"].keys()) | set(cache["descartadas"].keys())

    nuevas_directas = sorted(cods_aysen_directas - ya_conocidas)
    nuevas_solo_perfil = [
        cod for cod in sorted(cods_solo_perfil - ya_conocidas)
        if cod.split("-")[0] not in prefijos_otra_region
    ]
    pendientes = (nuevas_directas + nuevas_solo_perfil)[:MAX_DETALLES_POR_CORRIDA]

    print(
        f"3) Candidatas: {len(cods_aysen_directas)} directas Aysén + {len(cods_solo_perfil)} por título · "
        f"ya en caché: {len((cods_aysen_directas | cods_solo_perfil) & ya_conocidas)} · "
        f"nuevas por consultar: {len(pendientes)}"
    )

    # 4) Descargar detalles secuencialmente solo para las licitaciones nuevas
    if pendientes:
        ok_n, fallidas_n, omitidas_n = 0, 0, 0
        for idx, cod in enumerate(pendientes, 1):
            pref = cod.split("-")[0]
            if cod in cods_solo_perfil and pref in prefijos_otra_region:
                omitidas_n += 1
                continue

            resp = llamar_api(URL_LICITACIONES, {"codigo": cod}, intentos=4, timeout=45)
            time.sleep(PAUSA_DETALLE)

            if resp and resp.get("Listado"):
                lic = resp["Listado"][0]
                ok_n += 1
                es_aysen, motivo_geo = evaluar_aysen(lic)
                if es_aysen:
                    cache["aysen"][cod] = normalizar_detalle_aysen(lic, motivo_geo, ahora)
                    # Si un prefijo que creíamos de otra región apareció en Aysén (comprador), sacarlo
                    if "Región comprador" in motivo_geo or "Comuna comprador" in motivo_geo:
                        prefijos_otra_region.pop(pref, None)
                else:
                    reg = ((lic.get("Comprador") or {}).get("RegionUnidad") or "").strip()
                    cache["descartadas"][cod] = {
                        "region": reg,
                        "prefijo": pref,
                        "visto": ahora.isoformat(timespec="seconds"),
                    }
                    if reg and "aysen" not in normalizar(reg) and pref.isdigit():
                        prefijos_otra_region[pref] = reg
            else:
                fallidas_n += 1

            if idx % GUARDAR_CADA == 0 or idx == len(pendientes):
                cache["prefijos_otra_region"] = prefijos_otra_region
                cache["actualizado"] = ahora.isoformat(timespec="seconds")
                guardar_cache(cache)
                print(f"   Progreso: {idx}/{len(pendientes)} (ok: {ok_n}, omitidas: {omitidas_n}, fallidas: {fallidas_n})", flush=True)

    # 5) Actualizar fechas de cierre / estado de actividad y limpiar caché antiguo
    limite_hist = ahora - timedelta(days=DIAS_HISTORIAL)

    for cod in list(cache["aysen"].keys()):
        det = cache["aysen"][cod]
        if cod in por_codigo:
            # Sigue activa en el listado de hoy: refrescar fecha de cierre si cambió
            cierre_list = a_local(por_codigo[cod].get("FechaCierre"))
            if cierre_list:
                det["cierre"] = cierre_list.strftime("%d-%m %H:%M")
                det["cierre_iso"] = cierre_list.isoformat()
            det["ultima_activa_iso"] = ahora.isoformat(timespec="seconds")
            det["removida_iso"] = None
        else:
            if not det.get("removida_iso"):
                det["removida_iso"] = ahora.isoformat(timespec="seconds")
                if (det.get("estado") or "").lower() == "publicada":
                    det["estado"] = "Cerrada"
            ref = iso_a_dt(det.get("removida_iso") or det.get("cierre_iso") or det.get("visto"))
            if ref and ref < limite_hist:
                del cache["aysen"][cod]

    # Limpiar descartadas que ya no están activas en Chile para que el caché no crezca indefinidamente
    for cod in list(cache["descartadas"].keys()):
        if cod not in codigos_activos_chile:
            del cache["descartadas"][cod]

    cache["prefijos_otra_region"] = prefijos_otra_region
    cache["actualizado"] = ahora.isoformat(timespec="seconds")
    guardar_cache(cache)

    activas_aysen = [cod for cod, det in cache["aysen"].items() if cod in codigos_activos_chile and not det.get("removida_iso")]
    gemini_key = obtener_gemini_api_key(CARPETA)
    cache_ia = cargar_cache_ia(CARPETA) if gemini_key else {}
    presupuesto_ia = [MAX_LLAMADAS_IA_POR_CORRIDA]
    print(f"4) Generando licitaciones.json ({len(activas_aysen)} licitaciones activas en Aysén)...")
    for perfil in perfiles:
        generar_salida_perfil(
            perfil,
            cache,
            codigos_activos_chile,
            len(activas_aysen),
            ahora,
            cache_ia=cache_ia,
            gemini_key=gemini_key,
            presupuesto_ia=presupuesto_ia,
        )
    if gemini_key:
        guardar_cache_ia(CARPETA, cache_ia, ahora)

    seg = round(time.time() - inicio, 1)
    print(f"✅ Radar licitaciones completado en {seg} s (caché: {len(cache['aysen'])} Aysén, {len(cache['descartadas'])} descartadas).")


if __name__ == "__main__":
    main()
