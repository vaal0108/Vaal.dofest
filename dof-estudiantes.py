import os
import sys
import io
import json
from html import escape as html_escape
import logging
import argparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib3
from urllib.parse import urlparse, parse_qs
import locale
import re
import time
import glob
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

try:
    import pypdf
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    locale.setlocale(locale.LC_TIME, 'es_ES.UTF-8')
except:
    try:
        locale.setlocale(locale.LC_TIME, 'es_MX.utf8')
    except:
        pass

# ==========================================
# 1. CONFIGURACIÓN Y LOGGING
# ==========================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def ahora_mexico():
    tz_name = os.environ.get("TZ", "America/Cancun")
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-5)))

def cargar_env():
    env_path = os.path.join(BASE_DIR, '.env')
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and '=' in line:
                        k, v = line.split('=', 1)
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except Exception:
            pass

cargar_env()

logger = logging.getLogger("DOF_Estudiantes")
logger.setLevel(logging.INFO)
logger.handlers = []
fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt="%Y-%m-%d %H:%M:%S")
sh  = logging.StreamHandler()
sh.setFormatter(fmt)
logger.addHandler(sh)
fh = logging.FileHandler(os.path.join(BASE_DIR, "dof-estudiantes.log"), encoding="utf-8")
fh.setFormatter(fmt)
logger.addHandler(fh)

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    ),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'es-MX,es;q=0.9',
}

_SESSION = requests.Session()
_SESSION.headers.update(HEADERS)
try:
    _RETRY = Retry(total=2, backoff_factor=1, status_forcelist=(502, 503, 504),
                   allowed_methods=("GET",), raise_on_status=False)
except TypeError:
    _RETRY = Retry(total=2, backoff_factor=1, status_forcelist=(502, 503, 504),
                   method_whitelist=("GET",), raise_on_status=False)
_SESSION.mount("http://", HTTPAdapter(max_retries=_RETRY, pool_maxsize=16))
_SESSION.mount("https://", HTTPAdapter(max_retries=_RETRY, pool_maxsize=16))

_HOSTS_SIN_VERIFICAR = ("dof.gob.mx", "segob.qroo.gob.mx")

def _http_get(url, timeout=25):
    verify = not any(h in url for h in _HOSTS_SIN_VERIFICAR)
    return _SESSION.get(url, timeout=timeout, verify=verify)

DOF_PRIMARY_BASE = "https://dof.gob.mx"
DOF_FALLBACK_BASE = "https://www.dof.gob.mx"
SECCIONES_GENERICAS = {
    "UNICA SECCION", "PRIMERA SECCION", "SEGUNDA SECCION",
    "TERCERA SECCION", "CUARTA SECCION", "QUINTA SECCION",
}

DEFAULT_FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
]
MODELOS_NO_DISPONIBLES = set()

# ==========================================
# 2. SCRAPING — DOF FEDERAL
# ==========================================
def _get_dof_html(path_query):
    """Descarga una ruta del DOF priorizando https://dof.gob.mx (SSL válido) con fallback a www.dof.gob.mx."""
    ruta = path_query.lstrip("/")
    intentos = [
        (f"{DOF_PRIMARY_BASE}/{ruta}", True, DOF_PRIMARY_BASE),
        (f"{DOF_PRIMARY_BASE}/{ruta}", True, DOF_PRIMARY_BASE),
        (f"{DOF_FALLBACK_BASE}/{ruta}", False, DOF_FALLBACK_BASE),
    ]
    ultimo_error = None
    for idx, (url, verify_ssl, base_used) in enumerate(intentos):
        try:
            r = requests.get(url, timeout=25, headers=HEADERS, verify=verify_ssl)
            r.raise_for_status()
            return r.text, base_used
        except Exception as e:
            ultimo_error = e
            if idx < len(intentos) - 1:
                time.sleep(1.5)
    raise ultimo_error


def fetch_dof_portada(fecha_objetivo=None):
    hoy = fecha_objetivo or ahora_mexico()
    url_info = []  # (path_query, edicion_label, fecha_label)

    # Hoy (si es hábil)
    hoy_str = f"{hoy.day:02d}/{hoy.month:02d}/{hoy.year}"
    if hoy.weekday() < 5:
        url_info.extend([
            (f"index_111.php?year={hoy.year}&month={hoy.month:02d}&day={hoy.day:02d}&edicion=MAT", "Matutina", hoy_str),
            (f"index_111.php?year={hoy.year}&month={hoy.month:02d}&day={hoy.day:02d}&edicion=VES", "Vespertina", hoy_str),
        ])

    # Ayer hábil (Vespertina; y Matutina si aún no existe reporte de ese día hábil)
    dias_restar = 1 if hoy.weekday() not in (0, 6) else (3 if hoy.weekday() == 0 else 2)
    ayer = hoy - timedelta(days=dias_restar)
    ayer_str = f"{ayer.day:02d}/{ayer.month:02d}/{ayer.year}"
    ayer_rep_path = os.path.join(BASE_DIR, "Resumenes_Semanales", ayer.strftime("%Y-%m"), f"Resumen_DOF_{ayer.strftime('%Y-%m-%d')}.html")
    urls_ayer_publicadas = set()
    if os.path.exists(ayer_rep_path):
        urls_ayer_publicadas = {
            _normalizar_url_alerta(a.get('url'))
            for a in _extraer_alertas_existentes(ayer_rep_path)
            if a.get('url')
        }
    else:
        url_info.append((f"index_111.php?year={ayer.year}&month={ayer.month:02d}&day={ayer.day:02d}&edicion=MAT", "Matutina", ayer_str))
    url_info.append((f"index_111.php?year={ayer.year}&month={ayer.month:02d}&day={ayer.day:02d}&edicion=VES", "Vespertina", ayer_str))

    todas_las_publicaciones = []
    consultas_exitosas = 0
    errores_red = 0

    for path_query, edicion, fecha_pub in url_info:
        logger.info(f"[DOF FEDERAL] Consultando: {DOF_PRIMARY_BASE}/{path_query}")
        try:
            html_text, base_used = _get_dof_html(path_query)
            consultas_exitosas += 1

            if "No se encontraron publicaciones" in html_text or "no se publicó" in html_text:
                logger.info(f"[DOF FEDERAL] Sin publicaciones en {edicion} ({fecha_pub})")
                continue

            items = _parsear_dof(BeautifulSoup(html_text, 'html.parser'), base_url=base_used)
            logger.info(f"[DOF FEDERAL] {len(items)} publicaciones encontradas en {edicion} ({fecha_pub})")
            if items:
                if fecha_pub == ayer_str and urls_ayer_publicadas:
                    antes = len(items)
                    items = [
                        it for it in items
                        if _normalizar_url_alerta(it.get('url')) not in urls_ayer_publicadas
                    ]
                    if len(items) < antes:
                        logger.info(
                            f"[DOF FEDERAL] Omitidas {antes - len(items)} publicaciones ya reportadas el día hábil anterior ({ayer_str})."
                        )
                for it in items:
                    it['fuente'] = 'DOF Federal'
                    it['edicion'] = edicion
                    it['fecha_edicion'] = fecha_pub
                todas_las_publicaciones.extend(items)
        except Exception as e:
            errores_red += 1
            logger.warning(f"[DOF FEDERAL] Error consultando {path_query}: {e}")

    if consultas_exitosas == 0 and errores_red > 0:
        raise RuntimeError(f"No se pudo conectar con el DOF en ninguna de las {errores_red} ediciones consultadas.")

    unicas = list({it['url']: it for it in todas_las_publicaciones}.values())
    return unicas


def _parsear_dof(soup, base_url=DOF_PRIMARY_BASE):
    items = []
    dep_actual = "General"
    base_clean = base_url.rstrip("/")

    for el in soup.find_all(["td", "a"]):
        if el.name == "td":
            classes = el.get("class") or []
            txt = " ".join(el.get_text(" ", strip=True).split())
            if not txt:
                continue
            if "subtitle_azul" in classes and txt.upper() not in SECCIONES_GENERICAS:
                dep_actual = txt
            elif "txt_blanco2" in classes and txt.upper() not in SECCIONES_GENERICAS:
                dep_actual = txt
        elif el.name == "a":
            href = el.get('href') or ''
            if "nota_detalle" not in href:
                continue
            titulo = " ".join(el.get_text(" ", strip=True).split())
            if not titulo or len(titulo) < 15:
                continue
            url = f"{base_clean}/{href.lstrip('/')}" if not href.startswith('http') else href
            dep_item = dep_actual
            if dep_item == "General":
                dep_tag = el.find_previous('td', class_='subtitle_azul') or el.find_previous('td', class_='txt_blanco2')
                if dep_tag:
                    cand = " ".join(dep_tag.get_text(" ", strip=True).split())
                    if cand and cand.upper() not in SECCIONES_GENERICAS:
                        dep_item = cand
            items.append({
                'titulo':      titulo,
                'url':         url,
                'dependencia': dep_item,
            })

    if not items:
        for a in soup.find_all("a", href=True):
            href = a.get('href', '')
            titulo = " ".join(a.get_text(" ", strip=True).split())
            if '/DOF/' in href and len(titulo) > 20:
                url = f"{base_clean}/{href.lstrip('/')}" if not href.startswith('http') else href
                items.append({'titulo': titulo, 'url': url, 'dependencia': 'General'})
    return list({it['url']: it for it in items}.values())

# ==========================================
# 2B. SCRAPING — PERIÓDICO OFICIAL QUINTANA ROO
# ==========================================
_MESES_QROO = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4,
    "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
    "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}
_POE_PDF_CACHE = {}


def _extraer_poe_key(url):
    """Normaliza una URL del POE (Publicacion.php o descargadocumento.php) a Fecha|Tipo|Numero."""
    if not url:
        return ""
    try:
        parsed = urlparse(url.strip())
        qs = {k.lower(): v[0].strip() for k, v in parse_qs(parsed.query).items() if v}
        if "fecha" in qs and "numero" in qs:
            return f"{qs.get('fecha', '')}|{qs.get('tipo', '')}|{qs.get('numero', '')}"
    except Exception:
        pass
    return url.strip()


def _cargar_poe_procesados(resumenes_dir, excluir_fecha=None):
    """Carga claves POE ya publicadas en reportes HTML previos o registradas en .poe_procesados.json."""
    claves = set()
    archivos = glob.glob(os.path.join(resumenes_dir, "*", "Resumen_DOF_*.html")) + glob.glob(
        os.path.join(resumenes_dir, "Resumen_DOF_*.html")
    )
    for arch in archivos:
        if excluir_fecha and os.path.basename(arch) == f"Resumen_DOF_{excluir_fecha}.html":
            continue
        try:
            with open(arch, "r", encoding="utf-8") as f:
                soup = BeautifulSoup(f.read(), "html.parser")
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "segob.qroo.gob.mx" in href:
                    k = _extraer_poe_key(href)
                    if k:
                        claves.add(k)
        except Exception:
            pass

    reg_path = os.path.join(resumenes_dir, ".poe_procesados.json")
    if os.path.exists(reg_path):
        try:
            with open(reg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            corte = (ahora_mexico() - timedelta(days=30)).isoformat()
            for k, ts in data.items():
                if str(ts) >= corte:
                    claves.add(k)
        except Exception:
            pass
    return claves


def _guardar_poe_procesados(resumenes_dir, poe_keys):
    """Registra claves POE evaluadas en Resumenes_Semanales/.poe_procesados.json."""
    if not poe_keys:
        return
    reg_path = os.path.join(resumenes_dir, ".poe_procesados.json")
    existing = {}
    if os.path.exists(reg_path):
        try:
            with open(reg_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    ahora = ahora_mexico()
    ts = ahora.isoformat()
    for k in poe_keys:
        if k:
            existing[k] = ts

    corte = (ahora - timedelta(days=30)).isoformat()
    existing = {k: v for k, v in existing.items() if str(v) >= corte}
    try:
        with open(reg_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"[POE Q.ROO] No se pudo guardar .poe_procesados.json: {e}")


def _leer_portada_qroo(url_portada, tipo_pub, numero):
    """Lee la portada/índice HTML completa de una edición del POE Q.Roo."""
    if not url_portada:
        return f"{tipo_pub} {numero}".strip()
    try:
        r = _http_get(url_portada, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, 'html.parser')
        texto = " ".join(soup.get_text(separator=' ', strip=True).split())[:15000]
        return texto or f"{tipo_pub} {numero}".strip()
    except Exception as e:
        logger.debug(f"[POE Q.ROO] Error leyendo portada ({numero}): {e}")
        return f"{tipo_pub} {numero}".strip()


def _coincide_tema(temas, texto):
    patron = r'\b(?:' + '|'.join(re.escape(t) for t in temas) + r')(?:s|es)?\b'
    return re.search(patron, texto, re.IGNORECASE) is not None


def _filtrar_contenido_qroo(contenido):
    """Pre-filtro temático rápido sobre el índice/portada del POE Q.Roo."""
    normas_sustantivas = [
        'decreto', 'reforma', 'acuerdo', 'reglamento', 'ley', 'bando',
        'código', 'codigo', 'constitución', 'constitucion',
    ]
    solo_avisos = [
        'edicto', 'aviso notarial', 'sucesión intestamentaria', 'sucesion intestamentaria',
    ]
    temas_relevantes = [
        'decreto', 'reforma', 'acuerdo', 'reglamento', 'ley', 'norma', 'bando',
        'código', 'codigo', 'constitución', 'constitucion', 'ambiental', 'semarnat',
        'zofemat', 'zona federal', 'inmobiliario', 'desarrollo', 'fraccionamiento',
        'urbanístico', 'urbanistico', 'laboral', 'trabajo', 'sindicato', 'lft',
        'corporativo', 'corporación', 'corporacion', 'mercantil', 'turismo',
        'hotelería', 'hoteleria', 'hospedaje', 'construcción', 'construccion',
        'edificación', 'edificacion', 'tributario', 'fiscal', 'sat', 'subsidio',
        'subsidios', 'estímulo', 'estimulo', 'estímulos', 'estimulos', 'trámite',
        'tramite', 'trámites', 'tramites', 'perito', 'traductor', 'peritaje',
        'traducción', 'traduccion', 'electoral', 'judicial', 'penal', 'civil',
        'constitucional', 'notariado', 'notarial',
    ]
    texto_bajo = (contenido or "").lower()
    if _coincide_tema(solo_avisos, texto_bajo) and not _coincide_tema(normas_sustantivas, texto_bajo):
        return False
    if _coincide_tema(temas_relevantes, texto_bajo):
        return True
    return False


def _bajar_pdf(url_pdf):
    if url_pdf not in _POE_PDF_CACHE:
        r = _http_get(url_pdf, timeout=60)
        r.raise_for_status()
        _POE_PDF_CACHE[url_pdf] = r.content
    return _POE_PDF_CACHE[url_pdf]


def _pdf_para_ia(pdf_url, config):
    """Devuelve bytes del PDF del POE si cumple límite de páginas y tamaño para envío directo a Gemini."""
    max_pag = int(config.get('ai_classifier', {}).get('poe_max_paginas_ia', 80))
    try:
        data = _bajar_pdf(pdf_url)
        n = len(pypdf.PdfReader(io.BytesIO(data)).pages) if HAS_PYPDF else None
    except Exception as e:
        logger.warning(f"[POE Q.ROO] No se pudo preparar el PDF para la IA: {e}")
        return None
    if n is not None and n > max_pag:
        logger.warning(f"[POE Q.ROO] PDF de {n} páginas excede poe_max_paginas_ia={max_pag}; se analiza solo el índice.")
        return None
    if len(data) > 18 * 1024 * 1024:
        logger.warning("[POE Q.ROO] PDF mayor a 18 MB; se analiza solo el índice.")
        return None
    return data


def _descargar_pdf_qroo(url_pdf, max_paginas=5):
    """Descarga el PDF del POE y extrae el texto disponible (hasta max_paginas), o None."""
    if not url_pdf:
        return None
    try:
        data = _bajar_pdf(url_pdf)
    except Exception as e:
        logger.debug(f"[POE Q.ROO] Error descargando PDF: {e}")
        return None

    paginas = []
    try:
        if HAS_PDFPLUMBER:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                for page in pdf.pages[:max_paginas]:
                    paginas.append(page.extract_text() or "")
        elif HAS_PYPDF:
            reader = pypdf.PdfReader(io.BytesIO(data))
            for page in reader.pages[:max_paginas]:
                paginas.append(page.extract_text() or "")
        else:
            return None
    except Exception as e:
        logger.debug(f"[POE Q.ROO] Error extrayendo texto del PDF: {e}")
        return None

    texto = "\n".join(paginas).strip()
    return texto or None


def fetch_periodico_qroo(resumenes_dir, fecha_objetivo=None, max_filas=25):
    """Extrae ediciones recientes no procesadas de http://po.segob.qroo.gob.mx/sitiopo/."""
    items = []
    url_base = "http://po.segob.qroo.gob.mx/sitiopo/"
    fecha_obj_date = fecha_objetivo.date() if hasattr(fecha_objetivo, "date") else fecha_objetivo
    excluir_fecha = fecha_obj_date.strftime("%Y-%m-%d") if fecha_obj_date else None
    ya_procesadas = _cargar_poe_procesados(resumenes_dir, excluir_fecha=excluir_fecha)

    logger.info(f"[POE Q.ROO] Accediendo a portada: {url_base}")
    try:
        r = _http_get(url_base, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, 'html.parser')
        tabla = soup.find('table')
        if not tabla:
            logger.warning("[POE Q.ROO] No se encontró tabla de periódicos recientes")
            return []

        filas = tabla.find_all('tr')[1:]
        for fila in filas[:max_filas]:
            try:
                celdas = fila.find_all('td')
                if len(celdas) < 7:
                    continue

                dia_txt = celdas[2].get_text(strip=True)
                mes_txt = celdas[3].get_text(strip=True)
                anio_txt = celdas[4].get_text(strip=True)
                tipo_pub = " ".join(celdas[5].get_text(" ", strip=True).split())
                numero = " ".join(celdas[6].get_text(" ", strip=True).split())

                link_portada = None
                link_pdf = None
                for link in fila.find_all('a', href=True):
                    href = link.get('href', '')
                    full_href = href if href.startswith('http') else url_base + href.lstrip('/')
                    if '.pdf' in href.lower() or 'descargadocumento' in href.lower():
                        link_pdf = full_href
                    elif 'portada' in href.lower() or 'publicacion' in href.lower() or link_portada is None:
                        link_portada = full_href

                if not link_portada and not link_pdf:
                    m_num = re.search(r'\d+', numero)
                    if m_num:
                        num = m_num.group()
                        link_portada = f"{url_base}portada.php?numero={num}"
                        link_pdf = f"{url_base}periodicos/{num}.pdf"

                if not (link_portada or link_pdf):
                    continue

                # Determinar fecha real de la edición
                fecha_pub_dt = None
                for cand_url in (link_pdf, link_portada):
                    if cand_url:
                        m_f = re.search(r'Fecha=(\d{4}-\d{2}-\d{2})', cand_url, re.IGNORECASE)
                        if m_f:
                            try:
                                fecha_pub_dt = datetime.strptime(m_f.group(1), "%Y-%m-%d").date()
                                break
                            except Exception:
                                pass
                if fecha_pub_dt is None:
                    try:
                        mes_num = _MESES_QROO.get(mes_txt.lower(), 0)
                        if mes_num:
                            fecha_pub_dt = datetime(int(anio_txt), mes_num, int(dia_txt)).date()
                    except Exception:
                        pass

                if fecha_obj_date and fecha_pub_dt:
                    if fecha_pub_dt > fecha_obj_date:
                        continue
                    if (fecha_obj_date - fecha_pub_dt).days > 14:
                        continue

                poe_key = _extraer_poe_key(link_pdf or link_portada)
                if poe_key in ya_procesadas:
                    logger.debug(f"[POE Q.ROO] Ya procesado, se omite: {tipo_pub} #{numero}")
                    continue

                fecha_edicion = fecha_pub_dt.strftime("%d/%m/%Y") if fecha_pub_dt else f"{dia_txt}/{mes_txt}/{anio_txt}"
                tipo_up = tipo_pub.upper()
                tipo_corto = "Ext." if "EXTRA" in tipo_up else ("Esp." if "ESP" in tipo_up else "Ord.")
                edicion_label = f"POE Q.Roo {tipo_corto} {numero}".strip()
                titulo_portada = f"POE Quintana Roo {tipo_pub.title()} #{numero} ({fecha_edicion})"

                contenido_portada = _leer_portada_qroo(link_portada, tipo_pub, numero)
                if not _filtrar_contenido_qroo(contenido_portada):
                    logger.info(f"[POE Q.ROO] Edición descartada por pre-filtro temático: {edicion_label}")
                    continue

                logger.info(f"[POE Q.ROO] Periódico candidato: {edicion_label} ({fecha_edicion})")

                items.append({
                    'titulo': titulo_portada,
                    'url': link_pdf or link_portada,
                    'portada_url': link_portada,
                    'pdf_url': link_pdf,
                    'poe_key': poe_key,
                    'dependencia': 'Gobierno del Estado de Quintana Roo',
                    'fuente': 'POE Quintana Roo',
                    'edicion': edicion_label,
                    'fecha_edicion': fecha_edicion,
                    'contenido_portada': contenido_portada,
                    'texto_pdf': None,
                    '_es_pdf': bool(link_pdf),
                })
            except Exception as e:
                logger.debug(f"[POE Q.ROO] Error procesando fila: {e}")
                continue

        logger.info(f"[POE Q.ROO] {len(items)} periódicos relevantes pendientes encontrados")
    except Exception as e:
        logger.warning(f"[POE Q.ROO] Error consultando el POE: {e}")

    return items

# ==========================================
# 2C. GUARDARRAÍLES DETERMINISTAS
# ==========================================
def _sin_acentos(texto):
    nfd = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


_QROO_RE = re.compile(
    r'\b(?:'
    r'quintana\s+roo|q\.?\s*roo|quintanarroense|ieqroo|satq|'
    r'cancun|chetumal|playa\s+del\s+carmen|solidaridad|tulum|cozumel|'
    r'isla\s+mujeres|bacalar|puerto\s+morelos|felipe\s+carrillo\s+puerto|'
    r'jose\s+maria\s+morelos|othon\s+p\.?\s+blanco|'
    r'vigesimo\s+septimo\s+circuito|27o\.?\s+circuito'
    r')\b'
)
_QROO_HOMONIMOS_RE = re.compile(r'\b(?:benito\s+juarez|lazaro\s+cardenas)\b')
_QROO_HOMONIMOS_EXCL_RE = re.compile(r'\b(?:alcaldia|ciudad\s+de\s+mexico|cdmx|michoacan|oaxaca)\b')

_NO_PROPIO_MPIO = (
    r'benito\s+juarez|solidaridad|tulum|othon|cozumel|isla\s+mujeres|'
    r'bacalar|puerto\s+morelos|felipe\s+carrillo|jose\s+maria|lazaro\s+cardenas|'
    r'que|las|los|una|uno|este|esta|cada|todo|toda|cualquier|otro|otra|'
    r'dicho|suyo|origen|domicilio|residencia|ubicacion|acuerdo|conformidad|'
    r'referencia|turno|nuevo|alta|baja|mexico|pais|procedencia'
)

_OTROS_ESTADOS_RE = re.compile(
    r'(?:'
    r'\baguascalientes\b|\bbaja\s+california(?:\s+sur)?\b|\bcampeche\b|\bchiapas\b|'
    r'\bchihuahua\b|\bcoahuila\b|\bcolima\b|\bdurango\b|\bestado\s+de\s+mexico\b|'
    r'\bedomex\b|\bguanajuato\b|(?<!vicente\s)\bguerrero\b|(?<!miguel\s)\bhidalgo\b|'
    r'\bjalisco\b|\bmichoacan\b|(?<!puerto\s)(?<!maria\s)\bmorelos\b(?!\s+y\s+pavon)|'
    r'\bnayarit\b|\bnuevo\s+leon\b|\boaxaca\b|\bpuebla\b|\bqueretaro\b|'
    r'\bsan\s+luis\s+potosi\b|\bsinaloa\b|\bsonora\b|\btabasco\b|\btamaulipas\b|'
    r'\btlaxcala\b|\bveracruz\b|\byucatan\b|\bzacatecas\b|'
    r'\bcdmx\b|\balcaldia\s+(?!correspondiente|respectiva|competente)[a-z]{3,}\b|'
    r'\b(?:de\s+la|gobierno\s+de\s+la|congreso\s+de\s+la|jefatura\s+de\s+gobierno\s+de\s+la)\s+ciudad\s+de\s+mexico\b|'
    r'\b(?:ley\s+de\s+(?:ingresos|hacienda)\s+(?:del\s+)?municipio\s+de|'
    rf'municipio\s+de\s+(?!{_NO_PROPIO_MPIO})[a-z]{{3,}})\b'
    r')'
)

_RUIDO_TITULO_RE = re.compile(
    r'(?:'
    r'\bdias?\s+inhabil(?:es)?\b|'
    r'\bdias?\s+habiles\s+e\s+inhabiles\b|'
    r'\bperiodo\s+vacacional\b|\bvacaciones\s+generales\b|'
    r'\bsuspension\s+de\s+(?:plazos|labores|terminos|actividades)\b|'
    r'\bcomision\s+de\s+receso\b|\bperiodo\s+de\s+receso\b|'
    r'\bcalendario\s+(?:anual\s+|mensual\s+)?de\s+(?:labores|sesiones|dias|ingresos|pronostico)\b|'
    r'\bcalendario\s+mensual\s+del\s+pronostico\b|'
    r'\bincorporacion\s+(?:de\s+(?:diversas\s+)?autoridades\s+)?a\s+(?:la\s+|los\s+modelos\s+de\s+)?interconexion\b|'
    r'\bimportes?\s+maximos?\b.*\b(?:rentas|arrendamiento)\b|'
    r'\bincremento\s+de\s+rentas\s+de\s+bienes\s+nacionales\b|'
    r'\basignacion\s+de\s+tiempos\s+en\s+radio\s+y\s+television\b|'
    r'\bverificacion\s+(?:aleatoria\s+)?(?:de\s+declaraciones\s+)?patrimonial(?:es)?\b|'
    r'\bcomisiones\s+y\s+secretarias\s+ejecutivas\b|\breforma\s+de\s+comisiones\s+y\s+nombramientos\b|'
    r'\bdesignacion\s+de\s+presidencias\s+y\s+consejerias\b|'
    r'\bestimulos?\s+fiscales?\b.*\b(?:gasolinas?|combustibles?|ieps\s+combustibles?|frontera)\b|'
    r'\bvolumenes\s+(?:de\s+)?captura\b|\bpelagicos\b|'
    r'\bexpropiacion\b|'
    r'\bcancelacion\s+(?:de\s+)?autorizacion\b.*\bconsul\b|'
    r'\bproy-nom\b|\brespuestas\s+a\s+(?:los\s+)?comentarios\b|'
    r'\b(?:tfja:\s*)?inicio\s+de\s+(?:operaciones|funciones|salas)\b|'
    r'\bestatuto\s+organico\s+de\s+pemex\b|'
    r'\bpadron\s+de\s+sujetos\s+obligados\b|'
    r'\btopes?\s+(?:maximos?\s+)?de\s+gastos\s+de\s+precampana\b|'
    r'\bfondo\s+para\s+el\s+mejoramiento\s+de\s+la\s+procuracion\b|'
    r'\bnumeros\s+de\s+identificacion\s+comercial\b|\b\(nico\)\b|'
    r'\bprecios\s+estimados\b.*\bvehiculos\s+usados\b|'
    r'\basignacion\s+de\s+recursos\s+paibim\b|\breasignacion\s+de\s+recursos\b|'
    r'\bnom[\s-].*semarnat.*residuos\s+mineros\b'
    r')'
)

_RUIDO_COMPLETO_RE = re.compile(
    r'\bdeclar[ae]\s+(?:el\s+dia\b|\d{1,2}\s+de\s+[a-z]+\b).*?\bcomo\s+["“]?(?:el\s+)?dia\s+(?:estatal|de\s+la|de\s+los|de\s+las)\b'
)
_NORMA_SUSTANTIVA_QROO_RE = re.compile(
    r'\b(?:codigo\s+penal|codigo\s+civil|constitucion|ley\s+organica|ley\s+del\s+notariado|ley\s+de\s+ingresos|reforma(?:n|s)?\s+(?:diversas|al|a\s+la))\b'
)


def _menciona_quintana_roo(texto):
    t = _sin_acentos(texto)
    if _QROO_RE.search(t):
        return True
    if _QROO_HOMONIMOS_RE.search(t) and not _QROO_HOMONIMOS_EXCL_RE.search(t):
        return True
    return False


def _es_de_otro_estado(titulo_oficial, titulo_corto, resumen, fuente="DOF Federal", etiqueta="", ambito_ia=""):
    if fuente == "POE Quintana Roo" or "segob.qroo.gob.mx" in (titulo_oficial or "").lower():
        return False
    if ambito_ia == "Otro Estado o Municipio":
        return True
    combinado = _sin_acentos(f"{titulo_oficial} | {titulo_corto} | {resumen}")
    if _menciona_quintana_roo(combinado):
        return False
    if etiqueta == "Reforma Federal" and not _OTROS_ESTADOS_RE.search(_sin_acentos(titulo_corto)):
        return False
    return _OTROS_ESTADOS_RE.search(combinado) is not None


def _es_ruido_administrativo(titulo_oficial, titulo_corto, resumen=""):
    solo_titulos = _sin_acentos(f"{titulo_oficial} | {titulo_corto}")
    if _RUIDO_TITULO_RE.search(solo_titulos):
        return True
    combinado = _sin_acentos(f"{titulo_oficial} | {titulo_corto} | {resumen}")
    if _RUIDO_COMPLETO_RE.search(combinado) and not _NORMA_SUSTANTIVA_QROO_RE.search(combinado):
        return True
    return False


def _validar_alerta_final(alerta, titulo_oficial=""):
    titulo_corto = alerta.get('titulo_corto', '')
    resumen = alerta.get('resumen_estudiantil', '')
    fuente = alerta.get('fuente', 'DOF Federal')
    url = alerta.get('url', '')
    if "segob.qroo.gob.mx" in url:
        fuente = "POE Quintana Roo"
    etiqueta = alerta.get('etiqueta_especial', '')
    ambito_ia = alerta.get('ambito_geografico', '')

    if _es_ruido_administrativo(titulo_oficial, titulo_corto, resumen):
        logger.info(f"[Guardarraíl] Descartada por ruido administrativo/no jurídica: {titulo_corto or titulo_oficial}")
        return False
    if _es_de_otro_estado(titulo_oficial, titulo_corto, resumen, fuente=fuente, etiqueta=etiqueta, ambito_ia=ambito_ia):
        logger.info(f"[Guardarraíl] Descartada por ámbito de otro estado/municipio fuera de Q.Roo: {titulo_corto or titulo_oficial}")
        return False
    return True

# ==========================================
# 3. PRE-FILTRO REGEX
# ==========================================
def pre_filtro_regex(publicaciones, config):
    patterns = [
        re.compile(p, re.IGNORECASE)
        for p in config.get('pre_filter', {}).get('exclude_keywords_regex', [])
    ]
    if not patterns:
        return publicaciones
    filtradas = []
    for p in publicaciones:
        texto = f"{p.get('titulo', '')} {p.get('dependencia', '')}"
        if any(pat.search(texto) for pat in patterns):
            continue
        filtradas.append(p)
    return filtradas


def obtener_gemini_client(config):
    api_key = (os.environ.get("GEMINI_API_KEY") or config.get('ai_classifier', {}).get('gemini_api_key') or "").strip()
    if not api_key:
        raise RuntimeError("No se encontró GEMINI_API_KEY en variables de entorno ni en la configuración.")
    timeout_sec = int(config.get('ai_classifier', {}).get('timeout', 90))
    timeout_ms = max(20000, min(timeout_sec * 1000, 90000))
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_ms))


def _extraer_json_limpio(resp_text):
    txt = (resp_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    return json.loads(txt.strip())


def llamar_gemini_con_reintentos(client, model_name, prompt, config=None, response_schema=None, reintentos=10, pdf_bytes=None):
    cfg_fallbacks = []
    if isinstance(config, dict):
        cfg_fallbacks = config.get('ai_classifier', {}).get('fallback_models', []) or []

    candidatos = [model_name] + list(cfg_fallbacks) + list(DEFAULT_FALLBACK_MODELS)
    modelos = []
    for m in candidatos:
        if m and m not in modelos and m not in MODELOS_NO_DISPONIBLES:
            modelos.append(m)

    if not modelos:
        raise RuntimeError("No quedan modelos de Gemini disponibles (todos devolvieron 404 NOT_FOUND).")

    gen_cfg_kwargs = {
        "temperature": 0.0,
        "response_mime_type": "application/json",
    }
    if response_schema is not None:
        gen_cfg_kwargs["response_schema"] = response_schema
    gen_cfg = types.GenerateContentConfig(**gen_cfg_kwargs)

    ultimo_error = None
    idx = 0
    intentos_transitorios = 0
    usar_pdf = bool(pdf_bytes)

    while modelos and intentos_transitorios < reintentos:
        modelo_actual = modelos[idx % len(modelos)]
        contents_actual = (
            [types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"), prompt]
            if usar_pdf else prompt
        )
        try:
            resp = client.models.generate_content(
                model=modelo_actual,
                contents=contents_actual,
                config=gen_cfg,
            )
            if not resp.text:
                raise RuntimeError(f"Respuesta vacía del modelo {modelo_actual}")
            return resp.text
        except Exception as e:
            ultimo_error = e
            err_str = str(e)
            err_upper = err_str.upper()

            if "400" in err_str and ("API_KEY_INVALID" in err_upper or "API KEY NOT VALID" in err_upper):
                logger.error(f"[IA] Clave de API inválida: {err_str[:200]}")
                raise
            if "403" in err_str and ("PERMISSION_DENIED" in err_upper or "LEAKED" in err_upper):
                logger.error(f"[IA] Permiso denegado / clave bloqueada: {err_str[:200]}")
                raise

            if usar_pdf and ("400" in err_str or "INVALID_ARGUMENT" in err_upper or "TOO LARGE" in err_upper):
                logger.warning(f"[IA] El modelo {modelo_actual} rechazó el PDF adjunto ({err_str[:100]}); reintentando solo con texto/índice.")
                usar_pdf = False
                continue

            if "404" in err_str or "NOT_FOUND" in err_upper:
                logger.warning(f"[IA] Modelo {modelo_actual} no disponible (404), descartándolo: {err_str[:120]}")
                MODELOS_NO_DISPONIBLES.add(modelo_actual)
                modelos = [m for m in modelos if m not in MODELOS_NO_DISPONIBLES]
                if not modelos:
                    break
                idx = idx % len(modelos)
                continue

            intentos_transitorios += 1
            espera = 3 * ((intentos_transitorios % 3) + 1)
            logger.warning(
                f"[IA] Intento transitorio {intentos_transitorios}/{reintentos} falló con {modelo_actual} "
                f"({err_str[:90]}...). Rotando modelo y reintentando en {espera}s..."
            )
            idx = (idx + 1) % len(modelos)
            time.sleep(espera)

    raise ultimo_error if ultimo_error is not None else RuntimeError("No se pudo obtener respuesta de Gemini.")

# ==========================================
# 4. FILTRO FASE 1 — IA SOBRE TITULOS
# ==========================================
def primer_filtro_ia(publicaciones, config, fuente_label=""):
    if not publicaciones:
        return []
    client = obtener_gemini_client(config)
    titulos = []
    for i, p in enumerate(publicaciones):
        entry = {
            "id": i,
            "titulo": p['titulo'],
            "dependencia": p.get('dependencia', ''),
            "fuente": p.get('fuente', 'DOF Federal'),
        }
        extracto = p.get('contenido_portada', '')
        if extracto:
            entry["extracto_portada"] = extracto[:12000]
        titulos.append(entry)
    label_txt = f" [{fuente_label}]" if fuente_label else ""
    logger.info(f"[Fase 1{label_txt}] Clasificando {len(titulos)} documentos...")

    prompt = f"""
Eres un jurista y profesor universitario filtrando el Diario Oficial de la Federación (DOF Federal) y el Periódico Oficial del Estado de Quintana Roo (POE Q.Roo) EXCLUSIVAMENTE para ESTUDIANTES DE DERECHO EN QUINTANA ROO.
Tu objetivo es seleccionar únicamente documentos con VERDADERO VALOR FORMATIVO O PRÁCTICO EN DERECHO (Constitucional, Amparo, Civil, Penal, Administrativo, Laboral, Fiscal, Mercantil, Electoral, Procesal o Judicial) cuyo ámbito sea FEDERAL/NACIONAL o de QUINTANA ROO Y SUS 11 MUNICIPIOS.

PASA A FASE 2 SOLO SI CUMPLE AL MENOS UNO:
1. Reformas, adiciones, derogaciones o expedición de la Constitución Política de los Estados Unidos Mexicanos, Leyes Federales, Códigos Federales o Reglamentos de leyes federales (incluyendo leyes anuales fundamentales como la Ley de Ingresos de la Federación [LIF] y el Presupuesto de Egresos de la Federación [PEF]).
2. Sentencias de fondo o jurisprudencia de la SCJN EXCLUSIVAMENTE cuando la norma impugnada sea una LEY FEDERAL/NACIONAL o una LEY/NORMA DEL ESTADO DE QUINTANA ROO O SUS MUNICIPIOS. (PROHIBIDO pasar sentencias de la SCJN donde la ley impugnada sea una Ley de Ingresos municipal o ley estatal de otro estado como Coahuila, Querétaro, Hidalgo, Guerrero, CDMX, etc., aunque el motivo sea invasión de competencia federal).
3. Acuerdos Generales del Poder Judicial Federal (SCJN, CJF/OAJ, TEPJF, IFECOM), TFJA o FGR que creen o modifiquen reglas procesales de litigio, competencia nacional o del Vigésimo Séptimo Circuito (Quintana Roo), juicio en línea o criterios de investigación penal.
4. Publicaciones normativas de QUINTANA ROO Y SUS 11 MUNICIPIOS (Benito Juárez/Cancún, Solidaridad/Playa del Carmen, Tulum, Othón P. Blanco/Chetumal, Cozumel, Isla Mujeres, Bacalar, Puerto Morelos, Felipe Carrillo Puerto, José María Morelos, Lázaro Cárdenas): en el POE Q.Roo decretos que expidan o reformen la Constitución estatal, Códigos, Leyes estatales (ej. Ley del Notariado, Ley Orgánica de la FGE, Ley de Profesiones, Ley de los Municipios), Leyes de Ingresos estatales/municipales, Acuerdos Generales procesales del Poder Judicial local o IEQROO, reglamentos municipales con efectos hacia particulares y acuerdos generales de estímulos/subsidios fiscales locales; en el DOF convenios con Quintana Roo de impacto regulatorio/jurídico real (NO simples reasignaciones presupuestarias o transferencias de subsidios como PAIBIM).
5. Disposiciones de carácter general sustantivas de reguladores nacionales (Resolución Miscelánea Fiscal, RGCE, reglas sustantivas de STPS y NOM-STPS laborales definitivas, disposiciones sustantivas de Banxico/CNBV/CONSAR/IMPI/IMSS, lineamientos electorales generales sustantivos del INE/TEPJF) y convocatorias nacionales o en Q.Roo de peritos traductores, correduría pública o notariado.

DESCARTA ESTRICTAMENTE EN FASE 1:
- TODOS los acuerdos o avisos de DÍAS INHÁBILES, calendarios anuales de labores o de sesiones, periodos vacacionales, comisiones de receso y suspensión o habilitación de plazos/labores de cualquier dependencia, tribunal, organismo o delegación (SICT, Infonavit, Salud, PROFECO, PRODECON, CNBV, SABG, SAT, etc.).
- TODA publicación, sentencia, convenio, delegación, demarcación electoral o acuerdo de competencia territorial referente a OTRO ESTADO, CIUDAD DE MÉXICO (ámbito local) O MUNICIPIOS FUERA DE QUINTANA ROO (ej. Baja California, Coahuila, Querétaro, Puebla, Tlaxcala, Oaxaca, CDMX, Nayarit, Aguascalientes, Tamaulipas, etc.).
- Organización interna y trámites burocráticos sin valor jurídico formativo: integración de comisiones internas y nombramientos, verificación patrimonial interna de servidores públicos, avisos rutinarios de incorporación a interconexión digital, avisos de simple inicio de funciones, topes de renta de inmuebles gubernamentales (INDAABIN), calendarios mensuales de pronóstico de ingresos, asignación trimestral de tiempos en radio y TV, NICO/precios estimados de vehículos, fideicomisos/fondos internos, convenios meramente presupuestarios o transferencias de recursos.
- Tipo de cambio, TIIE, UDI, INPC, asociaciones religiosas, licitaciones públicas, convocatorias de empleo, nombramientos, expropiaciones, vedas/cuotas pesqueras, estímulos a gasolinas, NOM técnicas no laborales, compendios médicos, PROY-NOM o sanciones a empresas particulares.
- En el POE Q.Roo: ediciones que SOLO contengan declaratorias de días conmemorativos ("Día Estatal de...", "Día de la Libertad Religiosa"), edictos judiciales individuales, avisos notariales de sucesiones particulares, reglas de operación de programas asistenciales escolares, calendarios de sesiones, tabuladores internos de cuotas o reglamentos interiores puramente orgánicos sin efectos hacia particulares.

Para publicaciones del POE Quintana Roo, revisa TODO el campo 'extracto_portada' (índice completo): en ediciones mixtas que incluyan varios documentos en el mismo PDF, basta con que AL MENOS UNO sea un decreto de reforma, ley, código, reglamento municipal o Acuerdo General normativo/procesal del Poder Judicial del Estado (ej. lineamientos de solicitudes a la CNBV) o del IEQROO para que ESA edición PASE a Fase 2, aunque también aparezcan tabuladores, reglamentos interiores orgánicos, edictos o avisos notariales.

Devuelve SOLO una lista JSON de números enteros con los 'id' que PASAN (ej. [0, 5, 17]). Si ninguno pasa devuelve [].

TITULOS:
{json.dumps(titulos, ensure_ascii=False)}
"""
    model_name = config.get('ai_classifier', {}).get('gemini_model', 'gemini-3.5-flash-lite')
    schema_ids = types.Schema(
        type=types.Type.ARRAY,
        items=types.Schema(type=types.Type.INTEGER),
    )
    resp_text = llamar_gemini_con_reintentos(
        client, model_name, prompt, config=config, response_schema=schema_ids
    )
    raw_ids = _extraer_json_limpio(resp_text)

    if isinstance(raw_ids, dict):
        lista_cruda = []
        for v in raw_ids.values():
            if isinstance(v, list):
                lista_cruda = v
                break
        raw_ids = lista_cruda

    if not isinstance(raw_ids, list):
        raise ValueError(f"[Fase 1] Respuesta JSON inesperada de Gemini: {resp_text[:200]}")

    ids_aprobados = set()
    for item in raw_ids:
        if isinstance(item, dict) and 'id' in item:
            try:
                ids_aprobados.add(int(item['id']))
            except Exception:
                pass
        elif isinstance(item, (int, str)):
            try:
                ids_aprobados.add(int(item))
            except Exception:
                pass

    sobrevivientes = [p for i, p in enumerate(publicaciones) if i in ids_aprobados]
    logger.info(f"[Fase 1] Pasan a Fase 2: {len(sobrevivientes)}")
    return sobrevivientes

# ==========================================
# 5. EXTRACCION
# ==========================================
def extraer_contenido_nota(url, reintentos=2, max_chars=12000):
    url_primaria = url.replace("https://www.dof.gob.mx", DOF_PRIMARY_BASE)
    url_alterna = url_primaria.replace(DOF_PRIMARY_BASE, DOF_FALLBACK_BASE)
    candidatas = [(url_primaria, True), (url_primaria, True), (url_alterna, False)]

    for intento in range(min(reintentos + 1, len(candidatas))):
        target_url, verify_ssl = candidatas[intento]
        try:
            r = requests.get(target_url, timeout=20, headers=HEADERS, verify=verify_ssl)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'html.parser')
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            cuerpo = (
                soup.find('div', id='DivDetalleNota')
                or soup.find('div', id='nota_detalle')
                or soup.find('div', class_='nota_detalle')
                or soup.find('article')
            )
            if cuerpo:
                return " ".join(cuerpo.get_text(separator=' ', strip=True).split())[:max_chars]
            body = soup.find('body') or soup
            return " ".join(body.get_text(separator=' ', strip=True).split())[:max_chars]
        except Exception as e:
            logger.warning(f"[Extracción] Intento {intento+1} falló para {target_url}: {e}")
            time.sleep(1)
    return ""

# ==========================================
# 6. ANALISIS PROFUNDO — FASE 2
# ==========================================
def analizar_profundo_uno_por_uno(sobrevivientes, config):
    if not sobrevivientes:
        return []
    logger.info(f"[Fase 2] Analizando {len(sobrevivientes)} textos en profundidad...")
    client = obtener_gemini_client(config)
    alertas = []
    errores_ia = 0

    schema_fase2 = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "titulo_corto": types.Schema(type=types.Type.STRING),
            "relevante": types.Schema(type=types.Type.BOOLEAN),
            "ambito_geografico": types.Schema(
                type=types.Type.STRING,
                enum=["Federal / Nacional", "Quintana Roo", "Otro Estado o Municipio"],
            ),
            "nivel_alerta": types.Schema(type=types.Type.STRING, enum=["Alta", "Media"]),
            "etiqueta_especial": types.Schema(
                type=types.Type.STRING,
                enum=[
                    "Reforma Federal", "SCJN", "Poder Judicial", "Quintana Roo",
                    "Peritos", "Regulatorio", "NOM", "Decreto", "General"
                ],
            ),
            "resumen_estudiantil": types.Schema(type=types.Type.STRING),
            "materias_relacionadas": types.Schema(
                type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)
            ),
            "puntos_clave": types.Schema(
                type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)
            ),
        },
        required=[
            "titulo_corto", "relevante", "ambito_geografico", "nivel_alerta",
            "etiqueta_especial", "resumen_estudiantil", "materias_relacionadas", "puntos_clave"
        ],
    )

    for idx, p in enumerate(sobrevivientes, 1):
        fuente = p.get('fuente', 'DOF Federal')
        pdf_bytes = None
        if fuente == 'POE Quintana Roo':
            portada_txt = p.get('contenido_portada', '') or ''
            pdf_txt = p.get('texto_pdf') or ''
            if p.get('pdf_url'):
                if not pdf_txt:
                    pdf_txt = _descargar_pdf_qroo(p['pdf_url'], max_paginas=5) or ''
                pdf_bytes = _pdf_para_ia(p['pdf_url'], config)
            texto = portada_txt
            if pdf_txt:
                texto = f"{portada_txt}\n\n[TEXTO EXTRAIDO DEL PDF]:\n{pdf_txt}"
            texto_prompt = texto[:24000] if texto else "(Contenido no disponible; evalúa con base en el título y la portada.)"
            if pdf_bytes:
                texto_prompt = (
                    "[El PDF completo de la edición del POE va adjunto como documento (algunas páginas pueden estar escaneadas). "
                    "Analiza los decretos, reglamentos o acuerdos jurídicamente relevantes para estudiantes de Derecho en Quintana Roo.]\n"
                    + texto_prompt
                )
        else:
            texto = extraer_contenido_nota(p['url'])
            texto_prompt = texto if texto else "(Contenido completo no disponible; evalúa con base en el título oficial y la dependencia.)"

        prompt = f"""
Evalúa esta publicación del Diario Oficial de la Federación (DOF) o del Periódico Oficial del Estado de Quintana Roo (POE Q.Roo) EXCLUSIVAMENTE para ESTUDIANTES DE DERECHO EN QUINTANA ROO.
El objetivo es seleccionar únicamente publicaciones con VERDADERO VALOR FORMATIVO O PRÁCTICO EN DERECHO cuyo ámbito sea FEDERAL/NACIONAL o de QUINTANA ROO Y SUS 11 MUNICIPIOS.

REGLAS DE ÁMBITO GEOGRÁFICO ("ambito_geografico"):
- "Federal / Nacional": leyes federales, reglamentos federales, reglas nacionales y acuerdos judiciales/regulatorios con aplicación nacional (o que incluyan al Vigésimo Séptimo Circuito / Quintana Roo).
- "Quintana Roo": publicaciones del POE Q.Roo o del DOF específicas del Estado de Quintana Roo o alguno de sus 11 municipios (Benito Juárez/Cancún, Solidaridad/Playa del Carmen, Tulum, Othón P. Blanco/Chetumal, Cozumel, Isla Mujeres, Bacalar, Puerto Morelos, Felipe Carrillo Puerto, José María Morelos, Lázaro Cárdenas).
- "Otro Estado o Municipio": cualquier sentencia (incluso de la SCJN), convenio, delegación, tribunal, juzgado auxiliar, demarcación o norma que recaiga sobre un municipio o estado distinto de Quintana Roo (incluyendo CDMX de ámbito local).
- SI "ambito_geografico" == "Otro Estado o Municipio", DEBES marcar "relevante": false SIN EXCEPCIÓN (aunque la SCJN haya analizado invasión de competencia federal).

REGLAS DE RELEVANCIA JURÍDICA — Marca "relevante": true SOLO si cumple ámbito válido Y al menos uno:
1. REFORMA O EXPEDICIÓN DE CONSTITUCIÓN, LEY O CÓDIGO FEDERAL o Reglamento de ley federal (incluyendo LIF y PEF).
2. SENTENCIA de la SCJN SOLO SI invalida/interpreta una LEY FEDERAL/NACIONAL o una LEY DE QUINTANA ROO O SUS MUNICIPIOS.
3. Acuerdo General, Lineamiento o Declaratoria del PODER JUDICIAL FEDERAL (SCJN, CJF/OAJ, TEPJF, IFECOM), TFJA o FGR que cree o modifique reglas procesales sustantivas de litigio, competencia nacional o de Q.Roo, juicio en línea o criterios de investigación penal.
4. Norma o acuerdo jurídico de QUINTANA ROO Y SUS MUNICIPIOS: en POE Q.Roo decretos del Congreso local que reformen/expidan la Constitución local, Códigos (Penal, Civil, etc.), Leyes estatales (ej. Notariado, Orgánica de FGE, Profesiones, Municipios), Leyes de Ingresos estatales/municipales, Acuerdos Generales procesales del Poder Judicial local o IEQROO, reglamentos municipales con efectos hacia particulares o acuerdos generales de beneficios/estímulos fiscales locales; en DOF convenios regulatorios con Q.Roo (NO simples transferencias de subsidios como PAIBIM).
   - Nota para ediciones del POE Q.Roo con múltiples documentos (ej. 5, 15 o 25 instrumentos en un extraordinario): basta con que contenga AL MENOS UN instrumento jurídicamente relevante —como reformas a la Constitución local, Códigos o Leyes sustantivas de Q.Roo, reglamentos municipales o un Acuerdo General normativo/procesal del Poder Judicial del Estado (ej. lineamientos de solicitudes a la CNBV)— para marcar "relevante": true. En el resumen y puntos clave describe ÚNICAMENTE los instrumentos jurídicos sustantivos o procesales relevantes, ignorando por completo días conmemorativos, tabuladores de cuotas, reglamentos orgánicos internos, edictos o avisos notariales incluidos en el mismo ejemplar.
5. PERITOS TRADUCTORES, correduría pública o auxiliares de la justicia nacionales o en Q.Roo.
6. DISPOSICIÓN DE CARÁCTER GENERAL SUSTANTIVA (Miscelánea Fiscal, RGCE, reglas laborales STPS y NOM-STPS laborales definitivas, reglas sustantivas Banxico/CNBV/CONSAR/IMPI/IMSS, lineamientos electorales generales sustantivos del INE/TEPJF) que cree o cambie derechos u obligaciones jurídicas de alcance nacional.

MARCA "relevante": false ESTRICTAMENTE SI (SIN RELEVANCIA EN DERECHO O FUERA DE Q.ROO):
- Es un calendario o acuerdo de DÍAS INHÁBILES, periodo vacacional, vacaciones, comisión de receso, calendario de sesiones o suspensión/habilitación de plazos/labores de cualquier dependencia, tribunal o delegación (SICT, Infonavit, Salud, PROFECO, PRODECON, CNBV, SABG, SAT, etc.).
- Tiene ámbito en OTRO ESTADO, CDMX (ámbito local) o MUNICIPIOS FUERA DE QUINTANA ROO (ej. Baja California, Coahuila, Querétaro, Puebla, Tlaxcala, Oaxaca, CDMX, Nayarit, Aguascalientes, Tamaulipas, etc.), incluidas sentencias de la SCJN sobre leyes estatales/municipales ajenas a Q.Roo y juzgados auxiliares centrados en normas locales de otro estado (ej. Ley de Turismo CDMX).
- Es organización interna o trámite administrativo rutinario: integración de comisiones internas y nombramientos, verificación patrimonial interna de servidores públicos, avisos de incorporación a interconexión digital, avisos de simple inicio de funciones/salas, topes de renta de inmuebles gubernamentales (INDAABIN), calendarios mensuales de pronóstico de ingresos, asignación trimestral de tiempos en radio/TV, NICO/precios estimados de vehículos, fideicomisos internos o reasignación de recursos (PAIBIM).
- Son NOM técnicas no laborales, compendios médicos, PROY-NOM, asociaciones religiosas, licitaciones, convocatorias de empleo, nombramientos, expropiaciones, vedas pesqueras, estímulos de gasolinas, tasas/UDI/INPC o sanciones particulares.
- En el POE Q.Roo la edición SOLO trata de días conmemorativos ("Día Estatal de..."), edictos judiciales individuales, avisos notariales de sucesiones, reglas operativas de programas escolares, calendarios de sesiones, tabuladores de cuotas de agencias o reglamentos internos puramente burocráticos.

NIVEL DE ALERTA:
- "Alta" SOLO para reformas constitucionales o a leyes/códigos federales o de Quintana Roo (incluyendo Código Penal, Código Civil, Constitución local, Ley del Notariado, LIF/PEF), sentencias de la SCJN sobre leyes federales o de Q.Roo, o disposiciones generales sustantivas de amplio impacto.
- "Media" para acuerdos procesales, reglamentos municipales o estímulos fiscales locales en el POE Q.Roo, convenios regulatorios con Q.Roo, NOM laborales definitivas y acuerdos regulatorios sustantivos menores.

ETIQUETA:
- "Reforma Federal" si expide o modifica la Constitución, una ley o código federal
- "SCJN" si es sentencia de Acción de Inconstitucionalidad o Controversia Constitucional (solo federal o de Q.Roo)
- "Poder Judicial" si es acuerdo procesal del Poder Judicial Federal (nacional o Q.Roo)
- "Quintana Roo" si es específico de ese estado/sus municipios o proviene del POE Quintana Roo
- "Peritos" si trata de peritos/traductores/correduría pública
- "Regulatorio" si es miscelánea fiscal, RGCE, regla general financiera/laboral sustantiva
- "NOM" si es una Norma Oficial Mexicana laboral definitiva
- "Decreto" si es un decreto presidencial sustantivo (ej. PEF)
- "General" para otros temas jurídicos sustantivos (TFJA, FGR procesal, INE lineamientos generales sustantivos)

Fuente: {fuente}
Dependencia: {p.get('dependencia', 'General')}
Publicacion: {p['titulo']}
Texto: {texto_prompt}

Devuelve JSON exacto:
{{
  "titulo_corto": "titulo conciso (si es del POE indica el número de edición, ej. POE Q.Roo Ext. 219: ...)",
  "relevante": true/false,
  "ambito_geografico": "Federal / Nacional", "Quintana Roo", o "Otro Estado o Municipio",
  "nivel_alerta": "Alta" o "Media",
  "etiqueta_especial": "Reforma Federal", "SCJN", "Poder Judicial", "Quintana Roo", "Peritos", "Regulatorio", "NOM", "Decreto", o "General",
  "resumen_estudiantil": "Max 3 lineas: de qué trata.",
  "materias_relacionadas": ["Materia 1"],
  "puntos_clave": ["punto 1"]
}}
"""
        try:
            model_name = config.get('ai_classifier', {}).get('gemini_model', 'gemini-3.5-flash-lite')
            resp_text = llamar_gemini_con_reintentos(
                client, model_name, prompt, config=config, response_schema=schema_fase2, pdf_bytes=pdf_bytes
            )
            data = _extraer_json_limpio(resp_text)
            if isinstance(data, list):
                data = data[0] if data else {}
            if data.get('relevante') is True:
                data['dependencia'] = p.get('dependencia', 'General')
                data['fuente']      = fuente
                data['url']         = p['url']
                data['edicion']     = p.get('edicion', '')
                data['fecha_edicion'] = p.get('fecha_edicion', '')
                if _validar_alerta_final(data, titulo_oficial=p.get('titulo', '')):
                    alertas.append(data)
            time.sleep(1.5)
        except Exception as e:
            errores_ia += 1
            p['_error_ia'] = True
            logger.error(f"[Fase 2] Error al procesar publicación {idx}: {e}")

    if len(alertas) == 0 and errores_ia > 0:
        raise RuntimeError(
            f"[Fase 2] Fallaron {errores_ia} de {len(sobrevivientes)} análisis en Gemini; se aborta para no guardar un reporte vacío falso."
        )

    return alertas

# ==========================================
# 7. GENERACIÓN DEL DASHBOARD Y REPORTES
# ==========================================
MESES_NOMBRES = ["", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]

def obtener_etiqueta_mes(mes_key):
    try:
        partes = mes_key.split('-')
        y, m = int(partes[0]), int(partes[1])
        return f"{MESES_NOMBRES[m]} {y}"
    except Exception:
        return mes_key

def migrar_reportes_a_carpetas_mensuales(resumenes_dir):
    """Mueve los reportes antiguos sueltos en Resumenes_Semanales/ a su carpeta mensual YYYY-MM/ y ajusta sus rutas relativas."""
    archivos_sueltos = glob.glob(os.path.join(resumenes_dir, "Resumen_DOF_*.html"))
    for arch in archivos_sueltos:
        nombre_base = os.path.basename(arch)
        fecha_str = nombre_base.replace("Resumen_DOF_", "").replace(".html", "")
        mes_key = fecha_str[:7] if len(fecha_str) >= 7 else "Otros"
        mes_dir = os.path.join(resumenes_dir, mes_key)
        os.makedirs(mes_dir, exist_ok=True)
        destino = os.path.join(mes_dir, nombre_base)

        try:
            with open(arch, 'r', encoding='utf-8') as f:
                html_content = f.read()

            # Ajustar rutas relativas para que funcionen desde la subcarpeta YYYY-MM/
            reemplazos = [
                ("url('cursor/", "url('../cursor/"),
                ('href="index.html"', 'href="../index.html"'),
                ("href='index.html'", "href='../index.html'"),
                ('src="corner_gif.gif"', 'src="../corner_gif.gif"'),
                ('src="rofa_cat.gif"', 'src="../rofa_cat.gif"'),
                ('src="jellyfish.png"', 'src="../jellyfish.png"'),
                ('src="bg_music.mp3"', 'src="../bg_music.mp3"'),
                ("src = '../blue-fish.webp'", "src = '../../blue-fish.webp'"),
            ]
            for viejo, nuevo in reemplazos:
                html_content = html_content.replace(viejo, nuevo)

            with open(destino, 'w', encoding='utf-8') as f:
                f.write(html_content)
            os.remove(arch)
            logger.info(f"Reporte migrado a carpeta mensual: {mes_key}/{nombre_base}")
        except Exception as e:
            logger.error(f"Error al migrar reporte {arch}: {e}")

JS_MEDUSA_INTERACTIVA = """        // === MEDUSA FLOTANTE INTERACTIVA (ARRASTRAR Y PICAR) ===
        (function initFloatingJellyfish() {
            const jelly = document.getElementById('floatingJellyfish');
            if (!jelly) return;

            let jx = Math.max(60, window.innerWidth * 0.18);
            let jy = Math.max(100, window.innerHeight * 0.65);
            let jvx = 0.4;
            let jvy = -0.8;
            let targetX = window.innerWidth * 0.75;
            let targetY = window.innerHeight * 0.25;
            let pulseTimer = 0;
            let pulseDuration = 135;
            let currentAngle = 0;
            let targetAngle = 0;
            let lastJellyTime = performance.now();
            let pokeBoost = 0;

            let isDragging = false;
            let activePointerId = null;
            let hasDragged = false;
            let dragStartX = 0;
            let dragStartY = 0;
            let dragOffsetX = 0;
            let dragOffsetY = 0;
            let lastDragX = 0;
            let lastDragY = 0;
            let lastDragTime = 0;
            let dragVx = 0;
            let dragVy = 0;
            let lastDragBubbleTime = 0;

            jelly.addEventListener('dragstart', function(e) {
                e.preventDefault();
            });

            function clamp(val, minVal, maxVal) {
                return Math.max(minVal, Math.min(maxVal, val));
            }

            function getBounds() {
                return {
                    maxW: Math.max(100, window.innerWidth - 70),
                    maxH: Math.max(100, window.innerHeight - 75)
                };
            }

            function pickNewTarget() {
                const pad = 70;
                const w = Math.max(300, window.innerWidth);
                const h = Math.max(300, window.innerHeight);
                targetX = pad + Math.random() * (w - pad * 2);
                targetY = pad + Math.random() * (h - pad * 2);
            }

            function spawnJellyBubble(x, y, burst) {
                if (document.hidden) return;
                const b = document.createElement('div');
                b.className = 'cursor-bubble';
                const sx = window.scrollX || window.pageXOffset || 0;
                const sy = window.scrollY || window.pageYOffset || 0;
                const spreadX = burst ? 30 : 14;
                const spreadY = burst ? 24 : 8;
                b.style.left = (x + sx + 28 + (Math.random() * spreadX - spreadX / 2)) + 'px';
                b.style.top = (y + sy + 46 + (Math.random() * spreadY - spreadY / 2)) + 'px';
                const size = Math.random() * (burst ? 8 : 6) + 4;
                b.style.width = size + 'px';
                b.style.height = size + 'px';
                document.body.appendChild(b);
                setTimeout(() => b.remove(), 800);
            }

            function pokeJellyfish(clientX, clientY) {
                const centerX = jx + 29;
                const centerY = jy + 30;
                let dx = centerX - clientX;
                let dy = centerY - clientY;
                let mag = Math.hypot(dx, dy);

                if (mag < 4) {
                    const ang = Math.random() * Math.PI * 2;
                    dx = Math.cos(ang);
                    dy = Math.sin(ang);
                } else {
                    dx /= mag;
                    dy /= mag;
                }

                // Ligero sesgo ascendente para simular impulso natural de nado
                dy -= 0.45;

                // Orientar hacia el interior si está cerca de los bordes de la ventana
                const bounds = getBounds();
                if (jx < 80) dx = Math.abs(dx) + 0.35;
                if (jx > bounds.maxW - 80) dx = -(Math.abs(dx) + 0.35);
                if (jy < 80) dy = Math.abs(dy) + 0.35;
                if (jy > bounds.maxH - 80) dy = -(Math.abs(dy) + 0.45);

                mag = Math.hypot(dx, dy) || 1;
                dx /= mag;
                dy /= mag;

                const speed = 5.8 + Math.random() * 2.0;
                jvx = dx * speed;
                jvy = dy * speed;

                pulseTimer = 0;
                pulseDuration = 85;
                pokeBoost = 1.0;
                targetAngle = clamp(jvx * 6.5, -38, 38);

                const pad = 70;
                targetX = clamp(jx + dx * 260, pad, Math.max(pad, bounds.maxW));
                targetY = clamp(jy + dy * 220, pad, Math.max(pad, bounds.maxH));

                for (let i = 0; i < 7; i++) {
                    spawnJellyBubble(jx, jy, true);
                }
            }

            jelly.addEventListener('pointerdown', function(e) {
                if (e.pointerType === 'mouse' && e.button !== 0) return;
                e.preventDefault();
                e.stopPropagation();

                isDragging = true;
                activePointerId = e.pointerId;
                hasDragged = false;
                dragStartX = e.clientX;
                dragStartY = e.clientY;
                dragOffsetX = e.clientX - jx;
                dragOffsetY = e.clientY - jy;
                lastDragX = e.clientX;
                lastDragY = e.clientY;
                lastDragTime = performance.now();
                dragVx = 0;
                dragVy = 0;
                pokeBoost = 0.55;
                jelly.classList.add('is-dragging');

                if (jelly.setPointerCapture) {
                    try {
                        jelly.setPointerCapture(e.pointerId);
                    } catch (err) {}
                }

                for (let i = 0; i < 2; i++) {
                    spawnJellyBubble(jx, jy, true);
                }
            });

            window.addEventListener('pointermove', function(e) {
                if (!isDragging || e.pointerId !== activePointerId) return;

                if (!hasDragged && Math.hypot(e.clientX - dragStartX, e.clientY - dragStartY) > 5) {
                    hasDragged = true;
                }

                const bounds = getBounds();
                jx = clamp(e.clientX - dragOffsetX, 10, bounds.maxW);
                jy = clamp(e.clientY - dragOffsetY, 10, bounds.maxH);

                const now = performance.now();
                const dtMs = Math.max(8, now - lastDragTime);
                const instVx = ((e.clientX - lastDragX) / dtMs) * 16.666;
                const instVy = ((e.clientY - lastDragY) / dtMs) * 16.666;
                dragVx = dragVx * 0.45 + instVx * 0.55;
                dragVy = dragVy * 0.45 + instVy * 0.55;

                lastDragX = e.clientX;
                lastDragY = e.clientY;
                lastDragTime = now;

                targetAngle = clamp(dragVx * 5.5, -38, 38);

                if (now - lastDragBubbleTime >= 45) {
                    lastDragBubbleTime = now;
                    spawnJellyBubble(jx, jy, false);
                }
            });

            function finishDrag(e) {
                if (!isDragging || (e.pointerId !== undefined && e.pointerId !== activePointerId)) return;

                isDragging = false;
                jelly.classList.remove('is-dragging');
                if (jelly.releasePointerCapture && activePointerId !== null) {
                    try {
                        if (jelly.hasPointerCapture && jelly.hasPointerCapture(activePointerId)) {
                            jelly.releasePointerCapture(activePointerId);
                        }
                    } catch (err) {}
                }
                activePointerId = null;

                if (!hasDragged) {
                    const cx = typeof e.clientX === 'number' ? e.clientX : (jx + 29);
                    const cy = typeof e.clientY === 'number' ? e.clientY : (jy + 30);
                    pokeJellyfish(cx, cy);
                    return;
                }

                if (performance.now() - lastDragTime > 120) {
                    dragVx *= 0.2;
                    dragVy *= 0.2;
                }

                jvx = clamp(dragVx * 0.85, -9, 9);
                jvy = clamp(dragVy * 0.85, -9, 9);
                pulseTimer = 0;
                pokeBoost = 0.45;
                targetAngle = clamp(jvx * 6.5, -38, 38);
                pickNewTarget();

                for (let i = 0; i < 3; i++) {
                    spawnJellyBubble(jx, jy, true);
                }
            }

            window.addEventListener('pointerup', finishDrag);
            window.addEventListener('pointercancel', finishDrag);

            function animateJellyfish(now) {
                let dt = (now - lastJellyTime) / 16.666;
                lastJellyTime = now;
                if (dt > 2.5 || dt <= 0 || isNaN(dt)) dt = 1.0;

                pokeBoost *= Math.pow(0.90, dt);

                if (!isDragging) {
                    pulseTimer += dt;
                    if (pulseTimer >= pulseDuration) {
                        pulseTimer = 0;
                        pulseDuration = 125 + Math.random() * 35;

                        const dist = Math.hypot(targetX - jx, targetY - jy);
                        if (dist < 140 || Math.random() < 0.25) {
                            pickNewTarget();
                        }

                        const dx = targetX - jx;
                        const dy = targetY - jy;
                        const horizDir = Math.max(-1.6, Math.min(1.6, dx * 0.009)) + (Math.random() - 0.5) * 0.5;
                        const vertThrust = dy < 0 ? -(1.9 + Math.random() * 0.55) : -(0.85 + Math.random() * 0.35);

                        jvx += horizDir;
                        jvy = vertThrust;
                        targetAngle = clamp(jvx * 14, -25, 25);

                        if (Math.random() < 0.65) {
                            spawnJellyBubble(jx, jy, false);
                        }
                    }

                    jvx *= Math.pow(0.985, dt);
                    jvy *= Math.pow(0.975, dt);
                    jvy += 0.018 * dt;
                    if (jvy > 0.75) {
                        jvy = 0.75 + (jvy - 0.75) * Math.pow(0.92, dt);
                    }

                    const waveX = Math.sin(now * 0.0022) * 0.25;
                    jx += (jvx + waveX) * dt;
                    jy += jvy * dt;

                    const bounds = getBounds();
                    if (jx < 15) { jx = 15; jvx = Math.abs(jvx) * 0.8 + 0.4; targetX = window.innerWidth * 0.7; }
                    if (jx > bounds.maxW) { jx = bounds.maxW; jvx = -Math.abs(jvx) * 0.8 - 0.4; targetX = window.innerWidth * 0.3; }
                    if (jy < 15) { jy = 15; jvy = 0.4; targetY = window.innerHeight * 0.75; }
                    if (jy > bounds.maxH) { jy = bounds.maxH; jvy = -1.6; targetY = window.innerHeight * 0.25; }
                }

                const phase = pulseTimer / pulseDuration;
                let scaleX = 1.0;
                let scaleY = 1.0;
                if (phase < 0.28) {
                    const s = Math.sin((phase / 0.28) * Math.PI);
                    scaleX = 1.0 - 0.16 * s;
                    scaleY = 1.0 + 0.18 * s;
                } else if (phase < 0.68) {
                    const s2 = Math.sin(((phase - 0.28) / 0.40) * Math.PI);
                    scaleX = 1.0 + 0.09 * s2;
                    scaleY = 1.0 - 0.08 * s2;
                } else {
                    const s3 = Math.sin(((phase - 0.68) / 0.32) * Math.PI);
                    scaleX = 1.0 - 0.02 * s3;
                    scaleY = 1.0 + 0.02 * s3;
                }

                if (!isDragging && pokeBoost > 0.01) {
                    scaleX -= 0.14 * pokeBoost;
                    scaleY += 0.16 * pokeBoost;
                }

                const wobble = isDragging ? 0 : Math.sin(now * 0.003) * 4;
                const angleSpeed = isDragging ? 0.22 : 0.08;
                currentAngle += ((targetAngle + wobble) - currentAngle) * Math.min(1, angleSpeed * dt);

                jelly.style.transform = "translate3d(" + jx.toFixed(1) + "px, " + jy.toFixed(1) + "px, 0) rotate(" + currentAngle.toFixed(1) + "deg) scale(" + scaleX.toFixed(3) + ", " + scaleY.toFixed(3) + ")";

                requestAnimationFrame(animateJellyfish);
            }

            requestAnimationFrame(animateJellyfish);
        })();"""


def actualizar_dashboard(resumenes_dir):
    migrar_reportes_a_carpetas_mensuales(resumenes_dir)

    archivos_sub = glob.glob(os.path.join(resumenes_dir, "*", "Resumen_DOF_*.html"))
    archivos_raiz = glob.glob(os.path.join(resumenes_dir, "Resumen_DOF_*.html"))
    todos_archivos = archivos_sub + archivos_raiz

    # Ordenar por fecha (extraída del nombre de archivo) de más reciente a más antiguo
    def extraer_fecha(ruta):
        nb = os.path.basename(ruta)
        return nb.replace("Resumen_DOF_", "").replace(".html", "")

    archivos_por_fecha = {}
    for ruta in todos_archivos:
        f_str = extraer_fecha(ruta)
        archivos_por_fecha[f_str] = ruta

    fechas_ordenadas = sorted(archivos_por_fecha.keys(), reverse=True)
    archivos = [archivos_por_fecha[f] for f in fechas_ordenadas]
    
    fechas_con_reporte = []
    alertas_por_fecha = {}
    reportes_dict = {}
    reportes_urls = {}
    grupos_por_mes = {}

    for idx, arch in enumerate(archivos):
        nombre_base = os.path.basename(arch)
        fecha_str = nombre_base.replace("Resumen_DOF_", "").replace(".html", "")
        rel_url = os.path.relpath(arch, resumenes_dir).replace("\\", "/")
        mes_key = fecha_str[:7] if len(fecha_str) >= 7 else "Otros"

        fechas_con_reporte.append({"date": fecha_str, "url": rel_url})
        reportes_urls[fecha_str] = rel_url
        
        # Leer el reporte para contar alertas y extraer el contenido para navegación instantánea
        try:
            with open(arch, 'r', encoding='utf-8') as f:
                contenido = f.read()
            soup_rep = BeautifulSoup(contenido, 'html.parser')
            c_area = soup_rep.find('div', class_='content-area')
            if c_area:
                for back in c_area.find_all('a', class_='back-link'):
                    back['onclick'] = "showDashboard(); return false;"
                    back['href'] = "#inicio"
                reportes_dict[fecha_str] = c_area.decode_contents()

            n_alertas = contenido.count('class="accordion"')
            if n_alertas == 0:
                n_alertas = contenido.count('<details')
                
            alertas_por_fecha[fecha_str] = {
                'url': rel_url,
                'count': n_alertas,
                '🎀': (n_alertas > 0) and ("Reforma Federal" in contenido),
                '🔋': (n_alertas > 0) and ("Quintana Roo" in contenido),
                '⏰': (n_alertas > 0) and ("SCJN" in contenido or "Poder Judicial" in contenido)
            }
        except:
            n_alertas = 0
        
        es_nuevo = idx == 0
        badge_nuevo = '<span class="badge-new">NUEVO</span>' if es_nuevo else ''
        
        card_html = f"""
        <a href="{rel_url}" class="report-card" data-date="{fecha_str}" data-month="{obtener_etiqueta_mes(mes_key).lower()} {mes_key}" onclick="showReport('{fecha_str}'); return false;">
            <div class="report-icon"><div style="background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAc0lEQVR4nGNkwA7+4xBnRBdgwaGQITMzE4U/ffp0rOpYiLQZXZ4Rm5P+n221BzOMqw9i1Y0mD9bLhNWa//+xYmK8AAerVq1CcBgYGMLCwhhIMiAMhwaiDVg1clzAxEAhYMEmeK7NgWgDUFIiiZZjZKyBAQBm6i2zNPw6pQAAAABJRU5ErkJggg=='); background-size:contain; width:24px; height:24px; image-rendering:pixelated; display:inline-block;"></div></div>
            <div class="report-info">
                <h3>Reporte Diario {badge_nuevo}</h3>
                <p class="report-date">{fecha_str}</p>
                <p class="report-count">{n_alertas} publicaciones relevantes</p>
            </div>
        </a>
        """
        if mes_key not in grupos_por_mes:
            grupos_por_mes[mes_key] = {
                'cards': [],
                'total_reportes': 0,
                'total_alertas': 0
            }
        grupos_por_mes[mes_key]['cards'].append(card_html)
        grupos_por_mes[mes_key]['total_reportes'] += 1
        grupos_por_mes[mes_key]['total_alertas'] += n_alertas

    lista_html = ""
    for m_idx, mes_key in enumerate(sorted(grupos_por_mes.keys(), reverse=True)):
        info_mes = grupos_por_mes[mes_key]
        etiqueta_mes = obtener_etiqueta_mes(mes_key)
        open_attr = "open" if m_idx == 0 else ""
        n_rep = info_mes['total_reportes']
        n_pub = info_mes['total_alertas']
        rep_label = "reporte" if n_rep == 1 else "reportes"
        pub_label = "publicación" if n_pub == 1 else "publicaciones"
        cards_joined = "\n".join(info_mes['cards'])

        lista_html += f"""
        <details class="month-group" data-month-key="{mes_key}" {open_attr}>
            <summary class="month-header">
                <div class="month-header-left">
                    <span class="month-folder-icon">📁</span>
                    <span class="month-title">{etiqueta_mes}</span>
                    <span class="month-code">({mes_key})</span>
                </div>
                <div class="month-stats">
                    <span class="month-badge">{n_rep} {rep_label}</span>
                    <span class="month-badge month-badge-pubs">{n_pub} {pub_label}</span>
                </div>
            </summary>
            <div class="month-cards">
                {cards_joined}
            </div>
        </details>
        """

    import calendar
    calendar.setfirstweekday(6)  # Sunday first
    now = ahora_mexico()
    year, month = now.year, now.month
    
    # Previous month
    if month == 1:
        prev_month, prev_year = 12, year - 1
    else:
        prev_month, prev_year = month - 1, year
    
    meses = MESES_NOMBRES
    
    def build_cal_table(cal_year, cal_month, alertas):
        month_label = f"{meses[cal_month]} {cal_year}"
        html = f'<table class="cute-calendar" style="width:100%; border-collapse:collapse; font-size:12px; font-weight:bold; color:#0055ea; font-family: Tahoma, sans-serif;">\n'
        html += f'<tr><th colspan="7" style="background:#ffb2e2; color:#fff; border-radius:5px 5px 0 0; padding:2px;">{month_label}</th></tr>\n'
        html += '<tr style="background:#f0f8ff;"><th>Do</th><th>Lu</th><th>Ma</th><th>Mi</th><th>Ju</th><th>Vi</th><th>Sa</th></tr>\n'
        cal_matrix = calendar.monthcalendar(cal_year, cal_month)
        for week in cal_matrix:
            html += '<tr>'
            for day in week:
                if day == 0:
                    html += '<td style="border:1px solid transparent;"></td>'
                else:
                    f_str = f"{cal_year}-{cal_month:02d}-{day:02d}"
                    if f_str in alertas:
                        cnt = alertas[f_str].get('count', 0)
                        target_url = alertas[f_str].get('url', f"{cal_year}-{cal_month:02d}/Resumen_DOF_{f_str}.html")
                        
                        if cnt > 0:
                            emojis = ""
                            if alertas[f_str].get('🎀'): emojis += "<div class='pixel-art icon-bow' title='Reforma Federal'></div>"
                            if alertas[f_str].get('🔋'): emojis += "<div class='pixel-art icon-battery' title='Quintana Roo'></div>"
                            if alertas[f_str].get('⏰'): emojis += "<div class='pixel-art icon-clock' title='SCJN / Poder Judicial'></div>"
                            if not emojis:
                                emojis = "<div class='pixel-art icon-star' title='Avisos relevantes'></div>"
                            
                            title_info = f"Reporte del {day} de {meses[cal_month]}: {cnt} publicaciones"
                            html += f'<td class="cal-day has-report" title="{title_info}">'
                            html += f'<a href="{target_url}" class="cal-day-link" onclick="showReport(\'{f_str}\'); return false;">'
                            html += f'<span>{day}</span>'
                            html += f'<div class="cal-emojis">{emojis}</div>'
                            html += '</a></td>'
                        else:
                            # Monitoreado pero sin avisos: NO poner figuritas
                            title_info = f"Reporte del {day} de {meses[cal_month]}: sin avisos relevantes"
                            html += f'<td class="cal-day cal-day-no-avisos" title="{title_info}">'
                            html += f'<a href="{target_url}" class="cal-day-link" onclick="showReport(\'{f_str}\'); return false;">'
                            html += f'<span>{day}</span>'
                            html += '</a></td>'
                    else:
                        html += f'<td class="cal-day cal-day-empty"><div>{day}</div></td>'
            html += '</tr>\n'
        html += '</table>'
        return html
    
    cal_html = build_cal_table(year, month, alertas_por_fecha)
    cal_html += '<div style="margin-top:8px;"></div>'
    cal_html += build_cal_table(prev_year, prev_month, alertas_por_fecha)
    
    total_reportes = len(archivos)

    # ==========================================
    # SECCIÓN SJF — JURISPRUDENCIAS Y TESIS (VIERNES)
    # ==========================================
    sjf_archivos_todos = glob.glob(os.path.join(resumenes_dir, "SJF", "*", "Resumen_SJF_*.html"))
    sjf_archivos_por_fecha = {}
    for ruta in sjf_archivos_todos:
        nb = os.path.basename(ruta)
        f_str = nb.replace("Resumen_SJF_", "").replace(".html", "")
        sjf_archivos_por_fecha[f_str] = ruta

    sjf_fechas_ordenadas = sorted(sjf_archivos_por_fecha.keys(), reverse=True)
    sjf_archivos = [sjf_archivos_por_fecha[f] for f in sjf_fechas_ordenadas]

    sjf_alertas_por_fecha = {}
    sjf_reportes_dict = {}
    sjf_reportes_urls = {}
    sjf_grupos_por_mes = {}

    for idx, arch in enumerate(sjf_archivos):
        nombre_base = os.path.basename(arch)
        fecha_str = nombre_base.replace("Resumen_SJF_", "").replace(".html", "")
        rel_url = os.path.relpath(arch, resumenes_dir).replace("\\", "/")
        mes_key = fecha_str[:7] if len(fecha_str) >= 7 else "Otros"
        sjf_reportes_urls[fecha_str] = rel_url

        n_total = 0
        n_juris = 0
        n_aisladas = 0
        n_oblig = 0
        has_scjn = False
        has_qroo = False

        try:
            with open(arch, "r", encoding="utf-8") as f:
                contenido = f.read()
            soup_rep = BeautifulSoup(contenido, "html.parser")
            data_tag = soup_rep.find("script", id="sjf-report-data")
            if data_tag and data_tag.string:
                try:
                    criterios_json = json.loads(data_tag.string)
                    if isinstance(criterios_json, list):
                        n_total = len(criterios_json)
                        n_juris = sum(1 for c in criterios_json if c.get("tipo_criterio") == "Jurisprudencia")
                        n_aisladas = n_total - n_juris
                        n_oblig = sum(1 for c in criterios_json if c.get("obligatoriedad_qroo") == "Obligatoria en Q.Roo")
                        has_scjn = any(c.get("instancia_corta") == "SCJN" for c in criterios_json)
                        has_qroo = any(
                            c.get("instancia_corta") in ("Pleno Regional Centro-Sur", "27° Circuito (Q.Roo)")
                            for c in criterios_json
                        )
                except Exception:
                    pass
                data_tag.decompose()

            c_area = soup_rep.find("div", class_="content-area")
            if c_area:
                for back in c_area.find_all("a", class_="back-link"):
                    back["onclick"] = "showSjfDashboard(); return false;"
                    back["href"] = "#sjf"
                sjf_reportes_dict[fecha_str] = c_area.decode_contents()

            if n_total == 0:
                cards_found = soup_rep.find_all("details", class_="sjf-card")
                n_total = len(cards_found)
                n_juris = sum(1 for c in cards_found if (c.get("data-tipo") or "").lower() == "jurisprudencia")
                n_aisladas = n_total - n_juris
                n_oblig = sum(1 for c in cards_found if (c.get("data-obligatoria") or "").lower() == "obligatoria en q.roo")
                has_scjn = any((c.get("data-instancia") or "").lower() == "scjn" for c in cards_found)
                has_qroo = any(
                    (c.get("data-instancia") or "").lower() in ("pleno regional centro-sur", "27° circuito (q.roo)")
                    for c in cards_found
                )
        except Exception:
            pass

        sjf_alertas_por_fecha[fecha_str] = {
            "url": rel_url,
            "count": n_total,
            "juris": n_juris,
            "aisladas": n_aisladas,
            "oblig": n_oblig,
            "scjn": has_scjn,
            "qroo": has_qroo,
        }

        es_nuevo = idx == 0
        badge_nuevo = '<span class="badge-new sjf-badge-new">NUEVO</span>' if es_nuevo else ""
        oblig_txt = f" · {n_oblig} oblig. Q.Roo" if n_oblig > 0 else ""

        sjf_card_html = f"""
        <a href="{rel_url}" class="report-card sjf-report-card" data-date="{fecha_str}" data-month="{obtener_etiqueta_mes(mes_key).lower()} {mes_key}" onclick="showSjfReport('{fecha_str}'); return false;">
            <div class="report-icon">⚖️</div>
            <div class="report-info">
                <h3>Compilación Semanal SJF {badge_nuevo}</h3>
                <p class="report-date">Viernes {fecha_str}</p>
                <p class="report-count">{n_juris} jurisprudencias · {n_aisladas} tesis aisladas{oblig_txt}</p>
            </div>
        </a>
        """
        if mes_key not in sjf_grupos_por_mes:
            sjf_grupos_por_mes[mes_key] = {
                "cards": [],
                "total_reportes": 0,
                "total_criterios": 0,
            }
        sjf_grupos_por_mes[mes_key]["cards"].append(sjf_card_html)
        sjf_grupos_por_mes[mes_key]["total_reportes"] += 1
        sjf_grupos_por_mes[mes_key]["total_criterios"] += n_total

    sjf_lista_html = ""
    for m_idx, mes_key in enumerate(sorted(sjf_grupos_por_mes.keys(), reverse=True)):
        info_mes = sjf_grupos_por_mes[mes_key]
        etiqueta_mes = obtener_etiqueta_mes(mes_key)
        open_attr = "open" if m_idx == 0 else ""
        n_rep = info_mes["total_reportes"]
        n_crit = info_mes["total_criterios"]
        rep_label = "viernes" if n_rep == 1 else "viernes"
        crit_label = "criterio" if n_crit == 1 else "criterios"
        cards_joined = "\n".join(info_mes["cards"])

        sjf_lista_html += f"""
        <details class="month-group sjf-month-group" data-month-key="{mes_key}" {open_attr}>
            <summary class="month-header sjf-month-header">
                <div class="month-header-left">
                    <span class="month-folder-icon">📚</span>
                    <span class="month-title">{etiqueta_mes}</span>
                    <span class="month-code">({mes_key})</span>
                </div>
                <div class="month-stats">
                    <span class="month-badge">{n_rep} {rep_label}</span>
                    <span class="month-badge month-badge-pubs">{n_crit} {crit_label}</span>
                </div>
            </summary>
            <div class="month-cards">
                {cards_joined}
            </div>
        </details>
        """

    def build_sjf_cal_table(cal_year, cal_month, alertas_sjf):
        month_label = f"{meses[cal_month]} {cal_year}"
        html = f'<table class="cute-calendar sjf-calendar" style="width:100%; border-collapse:collapse; font-size:12px; font-weight:bold; color:#b3006b; font-family: Tahoma, sans-serif;">\n'
        html += f'<tr><th colspan="7" style="background:#7baaff; color:#fff; border-radius:5px 5px 0 0; padding:2px;">{month_label}</th></tr>\n'
        html += '<tr style="background:#fff5fa;"><th>Do</th><th>Lu</th><th>Ma</th><th>Mi</th><th>Ju</th><th>Vi</th><th>Sa</th></tr>\n'
        cal_matrix = calendar.monthcalendar(cal_year, cal_month)
        for week in cal_matrix:
            html += '<tr>'
            for day in week:
                if day == 0:
                    html += '<td style="border:1px solid transparent;"></td>'
                else:
                    f_str = f"{cal_year}-{cal_month:02d}-{day:02d}"
                    if f_str in alertas_sjf:
                        info = alertas_sjf[f_str]
                        cnt = info.get("count", 0)
                        target_url = info.get("url", f"SJF/{cal_year}-{cal_month:02d}/Resumen_SJF_{f_str}.html")
                        if cnt > 0:
                            emojis = ""
                            if info.get("scjn"): emojis += "<div class='pixel-art icon-clock' title='SCJN'></div>"
                            if info.get("qroo"): emojis += "<div class='pixel-art icon-battery' title='Centro-Sur / 27° Cto.'></div>"
                            if info.get("aisladas", 0) > 0: emojis += "<div class='pixel-art icon-star' title='Tesis Aisladas'></div>"
                            if not emojis:
                                emojis = "<div class='pixel-art icon-star' title='Criterios SJF'></div>"
                            title_info = f"SJF {day} de {meses[cal_month]}: {info.get('juris', 0)} jurisprudencias, {info.get('aisladas', 0)} tesis"
                            html += f'<td class="cal-day has-report sjf-has-report" title="{title_info}">'
                            html += f'<a href="{target_url}" class="cal-day-link" onclick="showSjfReport(\'{f_str}\'); return false;">'
                            html += f'<span>{day}</span><div class="cal-emojis">{emojis}</div></a></td>'
                        else:
                            title_info = f"SJF {day} de {meses[cal_month]}: sin criterios aplicables"
                            html += f'<td class="cal-day cal-day-no-avisos" title="{title_info}">'
                            html += f'<a href="{target_url}" class="cal-day-link" onclick="showSjfReport(\'{f_str}\'); return false;"><span>{day}</span></a></td>'
                    else:
                        html += f'<td class="cal-day cal-day-empty"><div>{day}</div></td>'
            html += '</tr>\n'
        html += '</table>'
        return html

    sjf_cal_html = build_sjf_cal_table(year, month, sjf_alertas_por_fecha)
    sjf_cal_html += '<div style="margin-top:8px;"></div>'
    sjf_cal_html += build_sjf_cal_table(prev_year, prev_month, sjf_alertas_por_fecha)
    sjf_total_reportes = len(sjf_archivos)

    reports_data_json = json.dumps(reportes_dict, ensure_ascii=False).replace("</", "<\\/")
    reports_urls_json = json.dumps(reportes_urls, ensure_ascii=False).replace("</", "<\\/")
    sjf_reports_data_json = json.dumps(sjf_reportes_dict, ensure_ascii=False).replace("</", "<\\/")
    sjf_reports_urls_json = json.dumps(sjf_reportes_urls, ensure_ascii=False).replace("</", "<\\/")

    js_sjf_filters_block = """
        function initSjfReportFilters(rootEl) {
            const scope = rootEl || document;
            const container = scope.querySelector ? (scope.querySelector('.sjf-report-root') || scope) : document;
            const cards = Array.from(container.querySelectorAll('.sjf-card'));
            if (!cards.length) return;

            let activeTipo = 'all';
            let activeAlcance = 'all';
            const materiaSelect = container.querySelector('.sjf-filter-materia');
            const searchInput = container.querySelector('.sjf-search-input');
            const counterEl = container.querySelector('.sjf-filter-count');

            if (materiaSelect && materiaSelect.options.length <= 1) {
                const matSet = new Set();
                cards.forEach(c => {
                    (c.dataset.materias || '').split('|').forEach(m => {
                        const t = m.trim();
                        if (t) matSet.add(t);
                    });
                });
                Array.from(matSet).sort((a, b) => a.localeCompare(b, 'es')).forEach(mat => {
                    const opt = document.createElement('option');
                    opt.value = mat.toLowerCase();
                    opt.textContent = mat;
                    materiaSelect.appendChild(opt);
                });
            }

            function applyFilters() {
                const matVal = materiaSelect ? materiaSelect.value.toLowerCase().trim() : '';
                const q = searchInput ? searchInput.value.toLowerCase().trim() : '';
                let visible = 0;

                cards.forEach(card => {
                    const tipo = (card.dataset.tipo || '').toLowerCase();
                    const inst = (card.dataset.instancia || '').toLowerCase();
                    const oblig = (card.dataset.obligatoria || '').toLowerCase();
                    const mats = (card.dataset.materias || '').toLowerCase();
                    const searchBlob = (card.dataset.search || '').toLowerCase();

                    const okTipo = activeTipo === 'all' || tipo === activeTipo;
                    let okAlcance = true;
                    if (activeAlcance === 'obligatoria') {
                        okAlcance = oblig === 'obligatoria en q.roo';
                    } else if (activeAlcance === 'scjn') {
                        okAlcance = inst === 'scjn';
                    } else if (activeAlcance === 'qroo') {
                        okAlcance = inst === 'pleno regional centro-sur' || inst === '27° circuito (q.roo)';
                    } else if (activeAlcance === 'otros') {
                        okAlcance = inst.includes('otro') || inst.includes('otra');
                    }
                    const okMat = !matVal || mats.split('|').map(x => x.trim()).includes(matVal);
                    const okSearch = !q || searchBlob.includes(q);

                    const show = okTipo && okAlcance && okMat && okSearch;
                    card.style.display = show ? '' : 'none';
                    if (show) visible++;
                });

                if (counterEl) {
                    counterEl.textContent = 'Mostrando ' + visible + ' de ' + cards.length + ' criterios';
                }
            }

            container.querySelectorAll('.sjf-filter-tipo').forEach(btn => {
                btn.onclick = () => {
                    container.querySelectorAll('.sjf-filter-tipo').forEach(b => b.classList.remove('active'));
                    btn.classList.add('active');
                    activeTipo = (btn.dataset.value || 'all').toLowerCase();
                    applyFilters();
                };
            });

            container.querySelectorAll('.sjf-filter-alcance').forEach(btn => {
                btn.onclick = () => {
                    container.querySelectorAll('.sjf-filter-alcance').forEach(b => b.classList.remove('active'));
                    btn.classList.add('active');
                    activeAlcance = (btn.dataset.value || 'all').toLowerCase();
                    applyFilters();
                };
            });

            if (materiaSelect) materiaSelect.onchange = applyFilters;
            if (searchInput) searchInput.oninput = applyFilters;
            applyFilters();
        }
"""

    dashboard_html = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>DOF Monitor - Monitoreo de DOF y POE</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=VT323&display=swap');
        
        * {{ margin: 0; padding: 0; box-sizing: border-box; cursor: url('cursor/roundynormal.cur'), auto !important; }}
        
        .pixel-art {{
            display: inline-block;
            width: 16px;
            height: 16px;
            background-size: contain;
            background-repeat: no-repeat;
            image-rendering: pixelated;
            vertical-align: middle;
        }}
        .icon-star {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdElEQVR4nNWSSw6AIAxEOw2X8f6H8TglUWuQ/jCunAUE6BuGD1EuKdaJM1j22oQLmCoTpo9quuNC7VwDbUTjvhG2s4Pn7hlegEnQxkEQ1UDZJUp0nOg1EMFjZGf+5pDAlTncfwALH2PnEp8JyD/WrNW6P6kDjVkmlUQItCIAAAAASUVORK5CYII='); }}
        .icon-mail {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAYElEQVR4nOWRQQ7AIAgEd4n//zINiTbEIlgvPXQvijATEoGvw37qKU+DVc94khBfvAFHZFxsix2JzfiNxTcryQw/BJkkgkNBJFnBlha+TpLsl9qyU4D3duiz5WTO48+5ACLhJxUzj6CjAAAAAElFTkSuQmCC'); }}
        .icon-music {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAW0lEQVR4nGNkwA/+4xBnhDFYCBjA8D9zC6rO6T4ofCZCBuDTTJIBjBDNcKeT5QIoYKTUAIbBZQALifFP0ID/yHGPLdrwGfAfPdGQ4wIMgOQKjDSATfA/AfnhCABLtQ/rxeyyjAAAAABJRU5ErkJggg=='); }}
        .icon-bow {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdklEQVR4nO1SQQ6AMAgD4r+8+2DvvgyzOB2Dippd7WVJ1zI6IBoE11MBd4dOy4XQdWvMMmdFglaC4hDokzlEUHdZO/GFQ6dyZXGG0wRfNTHF8qhIZi6YXohTiO0YtMt+Iv6TBZnBKLt4tgiP7gGDmX/ZRPpBtAN6wDiJ/D2ftgAAAABJRU5ErkJggg=='); }}
        .icon-battery {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAWklEQVR4nGNgoBAw4hD/T6xaRmyajc4aYQieMz6HVT0TMZpBACqO4TIWbIqhtmEzgIEoA9A1YDMQlxdIBkwMFAIWXBL4nD24woCFJl4wwhHn2ADWpEyi+gEGAM5xGFO0y+ueAAAAAElFTkSuQmCC'); }}
        .icon-clock {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdElEQVR4nGNgoBAw4hD/T6xaRmwa28+9xlBYaSSKVQ8jsmZsGnEYBNfHhEszSCGSrXAAVfcf3QCsgBgXMRHrdFyuYGKgELDgk0QOA1yuZMGlmVhvMYGiBFtoExuVTCTpxOECBlJcgZ6QqJqUMQxCA7jUUgYAzE4nHD8rGUkAAAAASUVORK5CYII='); }}
        
        a, button, summary, input, .menu-bar span, .footer-box, .report-card, .acc-title, .back-link, .btn-win, .btn-green, .xp-button, .btn-close, .btn-min, .back-window-tab, .cute-calendar td.has-report, .cute-calendar td.cal-day-no-avisos {{
            cursor: url('cursor/roundyhand.cur'), pointer !important;
        }}

        .cursor-bubble {{
            position: absolute;
            border: 1px solid rgba(255, 255, 255, 0.9);
            background: rgba(173, 216, 230, 0.5);
            border-radius: 50%;
            pointer-events: none;
            z-index: 999999;
            box-shadow: inset 0 0 4px rgba(255,255,255,0.8);
            animation: floatBubble 0.8s ease-out forwards;
        }}
        @keyframes floatBubble {{
            0% {{ transform: translate(-50%, -50%) scale(1); opacity: 0.8; }}
            100% {{ transform: translate(-50%, -60px) scale(1.5); opacity: 0; }}
        }}
        
        body {{
            font-family: 'Tahoma', 'Verdana', sans-serif;
            min-height: 100vh;
            display: flex;
            background: url('https://i.imgur.com/U7RICZA.gif') no-repeat center center fixed;
            background-size: cover;
            color: #000;
            justify-content: center;
            align-items: center;
            padding: 20px;
        }}
        
        .corner-gif {{
            position: fixed;
            bottom: 5px;
            left: 5px;
            z-index: 1000;
            max-width: 150px;
            height: auto;
            transition: transform 0.2s ease-in-out;
        }}
        .corner-gif:hover {{
            transform: translateY(-10px);
        }}
        .corner-gif-right {{
            position: fixed;
            bottom: 5px;
            right: 5px;
            z-index: 1000;
            max-width: 150px;
            height: auto;
            transition: transform 0.2s ease-in-out;
        }}
        .corner-gif-right:hover {{
            transform: translateY(-10px);
        }}
        .floating-jellyfish {{
            position: fixed;
            top: 0;
            left: 0;
            width: 58px;
            height: auto;
            image-rendering: pixelated;
            pointer-events: auto;
            user-select: none;
            -webkit-user-select: none;
            -webkit-user-drag: none;
            touch-action: none;
            cursor: url('cursor/roundyhand.cur'), grab !important;
            z-index: 9998;
            filter: drop-shadow(0 0 8px rgba(80, 210, 255, 0.55));
            transition: filter 0.15s ease;
            will-change: transform;
            transform-origin: 50% 38%;
        }}
        .floating-jellyfish:hover {{
            filter: drop-shadow(0 0 12px rgba(120, 230, 255, 0.9));
        }}
        .floating-jellyfish.is-dragging {{
            cursor: url('cursor/roundmove.cur'), grabbing !important;
            filter: drop-shadow(0 0 15px rgba(150, 240, 255, 1));
        }}
        
        /* XP Window Frame */
        .window-frame {{
            /* zoom removed */
            width: 850px;
            max-width: 100%;
            background: #ece9d8;
            border: 2px solid #0055ea;
            border-radius: 8px 8px 0 0;
            box-shadow: 2px 2px 10px rgba(0,0,0,0.5);
            overflow: hidden;
            display: flex;
            flex-direction: column;
        }}
        
        /* Title Bar */
        .title-bar {{
            background: linear-gradient(180deg, #0058ee 0%, #3593ff 8%, #288eff 40%, #127dff 88%, #0366e8 100%);
            padding: 4px 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid #000;
        }}
        .title-bar-text {{
            color: white;
            font-family: 'VT323', monospace;
            font-size: 24px;
            text-shadow: 1px 1px #000;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .title-bar-controls {{
            display: flex;
            gap: 4px;
        }}
        .btn-win {{
            width: 24px;
            height: 24px;
            border: 1px solid #fff;
            border-radius: 4px;
            color: white;
            font-weight: bold;
            cursor: pointer;
            box-shadow: inset -1px -1px 2px rgba(0,0,0,0.5), inset 1px 1px 2px rgba(255,255,255,0.8);
            display: flex;
            align-items: center;
            justify-content: center;
            font-family: Arial;
        }}
        .btn-close {{ background: linear-gradient(180deg, #e3685e, #c33a30); border-color: #f7a8a1; }}
        .btn-min {{ background: linear-gradient(180deg, #74aef1, #367bd8); border-color: #a4cff7; }}
        
        /* Menu Bar */
        .menu-bar {{
            background: #ece9d8;
            padding: 2px 10px;
            border-bottom: 1px solid #aca899;
            font-family: 'VT323', monospace;
            font-size: 18px;
            display: flex;
            gap: 15px;
        }}
        .menu-bar span {{ cursor: pointer; padding: 2px 6px; }}
        .menu-bar span:hover {{ background: #316ac5; color: white; }}
        
        /* Address Bar Area */
        .address-bar-container {{
            background: #ece9d8;
            padding: 6px 10px;
            border-bottom: 1px solid #aca899;
            display: flex;
            align-items: center;
            gap: 10px;
            font-family: 'VT323', monospace;
            font-size: 18px;
        }}
        .address-bar {{
            flex: 1;
            background: white;
            border: 1px solid #7f9db9;
            padding: 3px 6px;
            display: flex;
            align-items: center;
            box-shadow: inset 1px 1px 2px #ccc;
        }}
        
        /* Main Content Split */
        .content-area {{
            display: flex;
            background: white;
            height: 540px;
            max-height: 80vh;
        }}
        
        /* Sidebar (Left) */
        .sidebar {{
            width: 250px;
            background: linear-gradient(180deg, #7baaff 0%, #b8d4ff 100%);
            border-right: 2px solid #5a8bdc;
            padding: 15px;
            display: flex;
            flex-direction: column;
            gap: 15px;
            align-items: center;
            overflow-y: auto;
            max-height: 100%;
            box-sizing: border-box;
            scrollbar-width: thin;
            scrollbar-color: #ffb2e2 rgba(255, 255, 255, 0.4);
        }}
        .sidebar > * {{
            flex-shrink: 0;
        }}
        .sidebar::-webkit-scrollbar {{
            width: 8px;
        }}
        .sidebar::-webkit-scrollbar-track {{
            background: rgba(255, 255, 255, 0.3);
            border-radius: 4px;
        }}
        .sidebar::-webkit-scrollbar-thumb {{
            background: #ffb2e2;
            border-radius: 4px;
            border: 1px solid #ff88d0;
        }}
        .sidebar::-webkit-scrollbar-thumb:hover {{
            background: #ff88d0;
        }}
        .sidebar-title {{
            font-family: 'VT323', monospace;
            font-size: 40px;
            color: #fffaaa;
            text-shadow: 2px 2px #ff88d0;
            text-align: center;
            line-height: 1;
        }}
        .sidebar-subtitle {{
            background: rgba(255,255,255,0.4);
            border: 2px solid white;
            border-radius: 12px;
            padding: 4px 15px;
            font-size: 14px;
            color: #0055ea;
            font-weight: bold;
        }}
        
        /* Cute Box */
        .cute-box {{
            background: #fff;
            border: 3px solid #ffb2e2;
            border-radius: 15px;
            padding: 10px;
            width: 100%;
            text-align: center;
            box-shadow: 2px 2px 0px #ff88d0;
        }}
        
        .cute-calendar td {{
            text-align: center;
            padding: 2px;
            border-radius: 4px;
        }}
        .cute-calendar td.cal-day-empty {{
            color: #555;
            border: 1px solid transparent;
        }}
        .cute-calendar td.cal-day-no-avisos {{
            color: #666;
            border: 1px solid transparent;
            transition: all 0.15s ease-in-out;
        }}
        .cute-calendar td.cal-day-no-avisos a {{
            color: #666;
            text-decoration: none;
        }}
        .cute-calendar td.cal-day-no-avisos:hover {{
            background: #eef4ff;
            border: 1px dashed #7baaff;
            border-radius: 4px;
        }}
        .cute-calendar td.has-report {{
            background: #fff5fa;
            border: 1px solid #ffb2e2;
            cursor: url('cursor/roundyhand.cur'), pointer !important;
            transition: all 0.15s ease-in-out;
        }}
        .cute-calendar td.has-report:hover {{
            background: #ffe0f0 !important;
            border-color: #ff69b4 !important;
            transform: scale(1.1);
            box-shadow: 0 2px 6px rgba(255, 105, 180, 0.4);
            z-index: 5;
            position: relative;
        }}
        .cal-day-link {{
            text-decoration: none;
            color: #0055ea;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            width: 100%;
            height: 100%;
        }}
        .cal-emojis {{
            font-size: 10px;
            line-height: 1;
            margin-top: 1px;
            display: flex;
            gap: 1px;
            justify-content: center;
        }}
        
        .cute-list {{
            width: 100%;
            display: flex;
            flex-direction: column;
            gap: 10px;
            font-size: 13px;
            color: #003399;
            font-weight: bold;
        }}
        .cute-list-item {{
            display: flex;
            align-items: center;
            gap: 10px;
        }}
        .icon-pixel {{
            width: 24px;
            height: 24px;
            background: #fff;
            border: 2px dotted #ff88d0;
            display: inline-flex;
            justify-content: center;
            align-items: center;
            font-size: 14px;
        }}
        
        /* Main Content (Right) */
        .main-content {{
            flex: 1;
            padding: 20px;
            overflow-y: auto;
            position: relative;
            scrollbar-width: thin;
            scrollbar-color: #ffb2e2 #f0f8ff;
        }}
        .main-content::-webkit-scrollbar, #reportView::-webkit-scrollbar {{
            width: 8px;
        }}
        .main-content::-webkit-scrollbar-track, #reportView::-webkit-scrollbar-track {{
            background: #f0f8ff;
            border-radius: 4px;
        }}
        .main-content::-webkit-scrollbar-thumb, #reportView::-webkit-scrollbar-thumb {{
            background: #ffb2e2;
            border-radius: 4px;
            border: 1px solid #ff88d0;
        }}
        .main-content::-webkit-scrollbar-thumb:hover, #reportView::-webkit-scrollbar-thumb:hover {{
            background: #ff88d0;
        }}
        
        .main-content::after {{
            content: "text text text text text text text text text text text text text";
            position: absolute;
            top: 60px; left: 20px; right: 20px;
            color: #999;
            font-size: 11px;
            z-index: 0;
            pointer-events: none;
            opacity: 0.3;
            word-break: break-all;
        }}
        
        .hello-header {{
            font-family: 'VT323', monospace;
            font-size: 26px;
            color: #000080;
            display: flex;
            align-items: center;
            gap: 10px;
            position: relative;
            z-index: 1;
        }}
        
        /* Buttons area */
        .button-area {{
            display: flex;
            gap: 20px;
            justify-content: center;
            margin: 30px 0;
            position: relative;
            z-index: 1;
        }}
        .xp-button {{
            background: linear-gradient(180deg, #f4f5f5 0%, #dfdfdf 100%);
            border: 1px solid #707070;
            border-radius: 3px;
            padding: 6px 20px;
            font-family: 'VT323', monospace;
            font-size: 18px;
            cursor: pointer;
            box-shadow: inset 1px 1px 1px #fff;
            color: #000;
        }}
        .xp-button:active {{
            background: #dfdfdf;
            box-shadow: inset 1px 1px 2px #888;
        }}
        .btn-green {{
            background: linear-gradient(180deg, #dcf0b2 0%, #bce070 100%);
            border-color: #8bb82d;
            color: #0055ea;
            font-family: 'VT323', monospace;
            font-size: 20px;
            font-weight: bold;
            border-radius: 20px;
            padding: 8px 30px;
            box-shadow: 2px 2px 0 #7ca429;
        }}
        
        /* Report Cards Y2K Style */
        .reports-list {{
            position: relative;
            z-index: 2;
            display: flex;
            flex-direction: column;
            gap: 12px;
        }}
        .month-group {{
            border: 2px solid #7baaff;
            border-radius: 10px;
            background: #f5f9ff;
            box-shadow: 2px 2px 0px #5a8bdc;
            overflow: hidden;
        }}
        .month-header {{
            background: linear-gradient(180deg, #ffb2e2 0%, #ff88d0 100%);
            color: #fff;
            padding: 8px 12px;
            font-family: 'VT323', monospace;
            font-size: 22px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            cursor: url('cursor/roundyhand.cur'), pointer !important;
            list-style: none;
            user-select: none;
            text-shadow: 1px 1px 0px #b3006b;
        }}
        .month-header::-webkit-details-marker {{ display: none; }}
        .month-header-left {{
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .month-code {{
            font-size: 16px;
            color: #fff5fa;
            opacity: 0.9;
        }}
        .month-stats {{
            display: flex;
            gap: 6px;
            align-items: center;
        }}
        .month-badge {{
            background: rgba(255, 255, 255, 0.9);
            color: #003399;
            font-family: 'Tahoma', sans-serif;
            font-size: 11px;
            font-weight: bold;
            padding: 2px 8px;
            border-radius: 10px;
            text-shadow: none;
            border: 1px solid #ff69b4;
        }}
        .month-badge-pubs {{
            background: #e6f2ff;
            border-color: #5a8bdc;
        }}
        .month-cards {{
            padding: 10px;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }}
        .report-card {{
            background: #fdfdfd;
            border: 2px solid #ffb2e2;
            padding: 10px;
            text-decoration: none;
            color: #000;
            display: flex;
            align-items: center;
            gap: 10px;
            box-shadow: 2px 2px 0px #ffb2e2;
            transition: all 0.1s;
        }}
        .report-card:hover {{
            background: #fff5fa;
            border-color: #ff88d0;
            box-shadow: 2px 2px 0px #ff88d0;
            transform: translate(-1px, -1px);
        }}
        .report-icon {{
            font-size: 24px;
        }}
        .report-info h3 {{
            font-size: 13px;
            color: #003399;
            margin-bottom: 2px;
        }}
        .report-info p {{
            font-size: 11px;
            color: #666;
        }}
        .badge-new {{
            background: #ff0000;
            color: white;
            font-size: 9px;
            padding: 1px 4px;
            vertical-align: middle;
            animation: blink 1s step-start 0s infinite;
        }}
        @keyframes blink {{ 50% {{ opacity: 0; }} }}
        
        /* Estilos de la Vista de Reporte (dentro del dashboard) */
        .back-link {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            margin-bottom: 20px;
            color: #0055ea;
            text-decoration: underline;
            font-family: 'VT323', monospace;
            font-size: 22px;
            cursor: pointer;
        }}
        .back-link:hover {{
            color: #ff3399;
        }}
        .page-header {{
            background: #fff;
            border: 3px solid #ffb2e2;
            border-radius: 15px;
            padding: 15px 20px;
            margin-bottom: 25px;
            text-align: center;
            box-shadow: 2px 2px 0px #ff88d0;
        }}
        .page-header h1 {{
            font-family: 'VT323', monospace;
            font-size: 34px;
            color: #003399;
            line-height: 1.1;
        }}
        .page-header .date {{
            font-size: 14px;
            color: #ff88d0;
            font-weight: bold;
            margin-top: 5px;
        }}
        .stats-row {{
            display: flex;
            justify-content: center;
            gap: 15px;
            margin-top: 15px;
            flex-wrap: wrap;
        }}
        .stat {{
            padding: 4px 15px;
            border: 2px dotted #ffb2e2;
            border-radius: 10px;
            font-size: 12px;
            font-weight: bold;
            background: #fff5fa;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }}
        .stat.alta {{ color: #ff0000; }}
        .stat.media {{ color: #0055ea; }}
        .accordion {{
            margin-bottom: 15px;
            border: 2px solid #a2e8ff;
            border-radius: 8px;
            box-shadow: 2px 2px 0px #7baaff;
            overflow: hidden;
        }}
        .accordion summary {{
            padding: 10px;
            cursor: pointer;
            list-style: none;
            outline: none;
            font-size: 14px;
        }}
        .accordion summary::-webkit-details-marker {{ display: none; }}
        .acc-header {{
            display: flex;
            align-items: flex-start;
            gap: 10px;
        }}
        .acc-title-area {{
            flex: 1;
        }}
        .pixel-circle {{
            width: 12px;
            height: 12px;
            margin-top: 4px;
            box-shadow: 
                2px 0 0 inset, -2px 0 0 inset,
                0 -2px 0 inset, 0 2px 0 inset;
            border: 2px solid #000;
            display: inline-block;
            flex-shrink: 0;
        }}
        .pixel-circle.red {{ background: #ff0000; }}
        .pixel-circle.blue {{ background: #0055ea; }}
        .acc-badge {{
            color: white;
            font-size: 10px;
            padding: 2px 6px;
            border-radius: 4px;
            font-weight: bold;
            display: inline-block;
            margin-bottom: 4px;
        }}
        .acc-title {{
            font-size: 13px;
        }}
        .acc-body {{
            padding: 15px;
            margin: 0 10px 10px 30px;
            background: white;
            border: 1px solid #ccc;
            font-size: 12px;
        }}
        .acc-meta {{
            background: #fdfdfd;
            padding: 8px;
            border: 1px dotted #ccc;
            margin-bottom: 10px;
            color: #666;
        }}
        .acc-summary {{
            margin-bottom: 10px;
            font-weight: bold;
            color: #333;
        }}
        .acc-body ul {{
            padding-left: 20px;
            color: #444;
            margin-bottom: 10px;
        }}
        .acc-body li {{
            margin-bottom: 4px;
        }}
        
        /* Footer Bar */
        .footer-bar {{
            background: linear-gradient(180deg, #5c96ff 0%, #4682ff 100%);
            padding: 10px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-top: 2px solid #fff;
            font-family: 'VT323', monospace;
            font-size: 20px;
            color: white;
        }}
        .footer-box {{
            border: 2px solid #fff;
            border-radius: 15px;
            padding: 4px 15px;
            color: white;
            font-family: 'VT323', monospace;
            font-size: 20px;
            display: flex;
            align-items: center;
            gap: 10px;
        }}
        
        .cute-face {{
            font-size: 24px;
        }}

        /* Responsive Mobile Styles */
        @media (max-width: 768px) {{
            .window-frame {{
                zoom: 1;
                width: 100% !important;
                max-width: 100% !important;
                margin-bottom: 20px !important;
                border-radius: 6px;
            }}
            .content-area {{
                flex-direction: column !important;
                height: auto !important;
                max-height: none !important;
            }}
            .sidebar {{
                width: 100% !important;
                border-right: none !important;
                border-top: 2px solid #5a8bdc !important;
                order: 2 !important;
                overflow-y: visible !important;
                max-height: none !important;
            }}
            .main-content {{
                order: 1 !important;
                padding: 12px !important;
                max-height: none !important;
            }}
            #reportView {{
                height: auto !important;
                max-height: none !important;
            }}
            .corner-gif, .corner-gif-right {{
                max-width: 65px !important;
                opacity: 0.85;
                pointer-events: none;
            }}
            .title-bar-text {{ font-size: 18px !important; }}
            .menu-bar {{ display: none !important; }}
            body {{ padding: 6px !important; }}
            .button-area {{
                margin: 15px 0 !important;
                gap: 10px !important;
            }}
            .btn-green {{
                padding: 6px 18px !important;
                font-size: 16px !important;
            }}
            #flappyModal {{
                width: 95vw !important;
                max-width: 95vw !important;
                height: 85vh !important;
            }}
            #flappyCanvas {{
                width: 100% !important;
                height: 100% !important;
            }}
        }}
        
        @media (hover: none) and (pointer: coarse) {{
            * {{ cursor: auto !important; }}
            a, button, summary, input, .menu-bar span, .footer-box, .report-card, .btn-win, .btn-green, .xp-button, .back-window-tab, .cute-calendar td.has-report, .cute-calendar td.cal-day-no-avisos {{
                cursor: pointer !important;
            }}
        }}
        
        input, textarea {{
            cursor: text !important;
        }}

        /* Contenedor de ventanas apiladas (tab trasera clickeable) */
        .window-stack {{
            position: relative;
            width: 850px;
            max-width: 100%;
            padding-top: 34px;
        }}
        .window-stack > .window-frame {{
            position: relative;
            z-index: 2;
            width: 100%;
        }}
        .back-window-tab {{
            position: absolute;
            top: 0;
            height: 46px;
            z-index: 1;
            border-radius: 8px 8px 0 0;
            padding: 5px 12px 12px 12px;
            display: flex;
            align-items: center;
            gap: 10px;
            font-family: 'VT323', monospace;
            font-size: 21px;
            color: #fff;
            box-shadow: 0 -2px 8px rgba(0, 0, 0, 0.28);
            transform: translateY(2px);
            transition: transform 0.16s ease, filter 0.16s ease;
            user-select: none;
            white-space: nowrap;
        }}
        .back-window-tab:hover {{
            transform: translateY(-3px);
            filter: brightness(1.05);
        }}
        .back-window-tab.back-tab-sjf {{
            right: 18px;
            border: 2px solid #ff69b4;
            background: linear-gradient(180deg, #ff7bc8 0%, #ffb2e2 16%, #ff8fd4 55%, #f472b6 100%);
            text-shadow: 1px 1px #b3006b;
        }}
        .back-window-tab.back-tab-dof {{
            left: 18px;
            border: 2px solid #0055ea;
            background: linear-gradient(180deg, #0058ee 0%, #3593ff 16%, #288eff 55%, #0366e8 100%);
            text-shadow: 1px 1px #000;
        }}
        .back-tab-title {{
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .back-tab-controls {{
            display: flex;
            gap: 3px;
            opacity: 0.9;
            pointer-events: none;
        }}
        .back-tab-mini-btn {{
            width: 18px;
            height: 18px;
            border: 1px solid #fff;
            border-radius: 3px;
            font-family: Arial, sans-serif;
            font-size: 10px;
            font-weight: bold;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: inset -1px -1px 2px rgba(0,0,0,0.35), inset 1px 1px 2px rgba(255,255,255,0.7);
        }}
        .back-tab-mini-btn.min-blue {{ background: linear-gradient(180deg, #74aef1, #367bd8); }}
        .back-tab-mini-btn.min-pink {{ background: linear-gradient(180deg, #ffb2e2, #ec4899); }}
        .back-tab-mini-btn.close-red {{ background: linear-gradient(180deg, #e3685e, #c33a30); }}

        /* Tema Rosa Pastel Invertido para ventana SJF */
        .window-frame.theme-sjf {{
            border-color: #ff69b4;
            box-shadow: 2px 2px 12px rgba(219, 39, 119, 0.4);
        }}
        .window-frame.theme-sjf .title-bar {{
            background: linear-gradient(180deg, #f472b6 0%, #ffb2e2 10%, #ff8fd4 45%, #f472b6 88%, #ec4899 100%);
            border-bottom-color: #b3006b;
        }}
        .window-frame.theme-sjf .sidebar {{
            background: linear-gradient(180deg, #ffb2e2 0%, #ffd6ee 100%);
            border-right-color: #ff88d0;
            scrollbar-color: #7baaff rgba(255, 255, 255, 0.4);
        }}
        .window-frame.theme-sjf .sidebar-title {{
            color: #fffaaa;
            text-shadow: 2px 2px #5a8bdc;
        }}
        .window-frame.theme-sjf .sidebar-subtitle {{
            color: #b3006b;
            background: rgba(255, 255, 255, 0.55);
        }}
        .window-frame.theme-sjf .cute-box {{
            border-color: #7baaff;
            box-shadow: 2px 2px 0px #5a8bdc;
        }}
        .window-frame.theme-sjf .cute-list {{
            color: #880e4f;
        }}
        .window-frame.theme-sjf .icon-pixel {{
            border-color: #5a8bdc;
        }}
        .window-frame.theme-sjf .footer-bar {{
            background: linear-gradient(180deg, #ff99d6 0%, #ff77c7 100%);
        }}
        .window-frame.theme-sjf .hello-header {{
            color: #b3006b;
        }}
        .window-frame.theme-sjf .back-link {{
            color: #db2777;
        }}
        .window-frame.theme-sjf .page-header {{
            background: linear-gradient(180deg, #fff5fa 0%, #f0f8ff 100%);
            border-color: #7baaff;
            box-shadow: 2px 2px 0px #5a8bdc;
        }}
        .window-frame.theme-sjf .page-header h1 {{ color: #b3006b; }}
        .window-frame.theme-sjf .page-header .date {{ color: #0055ea; }}

        .sjf-month-group {{
            border-color: #ffb2e2;
            background: #fff5fa;
            box-shadow: 2px 2px 0px #ff88d0;
        }}
        .sjf-month-header {{
            background: linear-gradient(180deg, #7baaff 0%, #5a8bdc 100%);
            text-shadow: 1px 1px 0px #003399;
        }}
        .sjf-report-card {{
            border-color: #7baaff;
            box-shadow: 2px 2px 0px #7baaff;
        }}
        .sjf-report-card:hover {{
            background: #f0f7ff;
            border-color: #5a8bdc;
            box-shadow: 2px 2px 0px #5a8bdc;
        }}
        .sjf-badge-new {{ background: #db2777; }}
        .sjf-has-report {{
            background: #f0f7ff !important;
            border: 1px solid #7baaff !important;
        }}
        .sjf-has-report:hover {{
            background: #dbeafe !important;
            border-color: #0055ea !important;
            transform: scale(1.1);
            box-shadow: 0 2px 6px rgba(0, 85, 234, 0.35);
            z-index: 5;
            position: relative;
        }}
        .sjf-quick-link {{
            display: inline-block;
            width: 100%;
            text-align: center;
            text-decoration: none;
            background: linear-gradient(180deg, #b8d4ff 0%, #7baaff 100%);
            border: 2px solid #0055ea;
            border-radius: 12px;
            padding: 6px 10px;
            font-family: 'VT323', monospace;
            font-size: 18px;
            color: #003399;
            font-weight: bold;
            box-shadow: 2px 2px 0px #5a8bdc;
        }}
        .sjf-quick-link:hover {{ filter: brightness(1.05); }}
        .sjf-empty-guide {{
            background: linear-gradient(180deg, #fff5fa 0%, #f0f8ff 100%);
            border: 2px dashed #7baaff;
            border-radius: 12px;
            padding: 18px;
            color: #880e4f;
            font-size: 13px;
            line-height: 1.5;
        }}
        .sjf-empty-guide h3 {{
            font-family: 'VT323', monospace;
            font-size: 24px;
            color: #b3006b;
            margin-bottom: 6px;
        }}
        .sjf-empty-guide ol {{ padding-left: 20px; margin: 8px 0 12px 0; }}
        .sjf-empty-guide li {{ margin-bottom: 4px; }}

        /* Estilos internos para reportes SJF cargados en #reportView */
        .sjf-filters-bar {{
            background: #fff5fa;
            border: 2px solid #7baaff;
            border-radius: 10px;
            padding: 12px;
            margin-bottom: 16px;
            display: flex;
            flex-direction: column;
            gap: 8px;
            box-shadow: 2px 2px 0px #b8d4ff;
        }}
        .sjf-filter-row {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
        .sjf-filter-btn {{
            background: #fff;
            border: 1px solid #7baaff;
            color: #003399;
            border-radius: 12px;
            padding: 3px 10px;
            font-family: 'Tahoma', sans-serif;
            font-size: 11px;
            font-weight: bold;
        }}
        .sjf-filter-btn.active {{ background: #ff69b4; color: #fff; border-color: #db2777; }}
        .sjf-filter-materia, .sjf-search-input {{
            border: 2px solid #7baaff;
            border-radius: 6px;
            padding: 4px 8px;
            font-family: 'VT323', monospace;
            font-size: 17px;
            background: #fff;
            outline: none;
        }}
        .sjf-search-input {{ flex: 1; min-width: 180px; }}
        .sjf-filter-count {{ font-size: 11px; color: #b3006b; font-weight: bold; margin-left: auto; }}
        .sjf-card {{ border-color: #ffb2e2 !important; box-shadow: 2px 2px 0px #ff88d0 !important; }}
        .pixel-circle.pink, .pixel-circle.purple {{ background: #ff69b4; }}
        .pixel-circle.cyan {{ background: #0055ea; }}
        .sjf-badge-juris {{ background: #db2777; }}
        .sjf-badge-aislada {{ background: #0055ea; }}
        .sjf-badge-obligatoria {{ background: #0f766e; }}
        .sjf-badge-orientadora {{ background: #64748b; }}
        .sjf-badge-inst {{ background: #ec4899; }}
        .sjf-badge-clave {{ background: #52525b; }}
        .sjf-badge-reg {{ background: #5a8bdc; }}
        .sjf-detail-line {{ margin-bottom: 7px; color: #334155; }}
        .sjf-rubro-box {{
            margin-top: 8px;
            padding: 8px;
            background: #f8fafc;
            border-left: 3px solid #7baaff;
            font-size: 14px;
            color: #475569;
        }}
        .stat.juris {{ color: #db2777; border-color: #ffb2e2; background: #fff5fa; }}
        .stat.aislada {{ color: #0055ea; border-color: #7baaff; background: #f0f8ff; }}
        .stat.oblig {{ color: #0f766e; background: #f0fdfa; border-color: #5eead4; }}
        .empty-sjf {{ text-align: center; padding: 28px; color: #b3006b; font-weight: bold; background: #fff5fa; border: 2px dashed #7baaff; border-radius: 10px; }}
        @media (max-width: 768px) {{
            .window-stack {{ width: 100% !important; padding-top: 32px !important; }}
            .back-window-tab {{ font-size: 17px !important; padding: 4px 10px 10px 10px !important; max-width: calc(100% - 16px); }}
            .back-window-tab.back-tab-sjf {{ right: 8px; }}
            .back-window-tab.back-tab-dof {{ left: 8px; }}
            .sjf-filter-count {{ margin-left: 0; width: 100%; }}
        }}
    </style>
</head>
<body>
    <div class="window-stack">
        <div class="back-window-tab back-tab-sjf" id="backTabSjf" role="button" tabindex="0" onclick="switchTab('sjf')" onkeydown="if(event.key==='Enter'||event.key===' ')switchTab('sjf')" title="Cambiar a Jurisprudencias y Tesis (SJF)">
            <span class="back-tab-title"><span class="pixel-art icon-star"></span> Jurisprudencias y Tesis (SJF)</span>
            <span class="back-tab-controls" aria-hidden="true">
                <span class="back-tab-mini-btn min-pink">_</span>
                <span class="back-tab-mini-btn close-red">X</span>
            </span>
        </div>
        <div class="back-window-tab back-tab-dof" id="backTabDof" role="button" tabindex="0" style="display:none;" onclick="switchTab('dof')" onkeydown="if(event.key==='Enter'||event.key===' ')switchTab('dof')" title="Regresar a Monitoreo de DOF y POE">
            <span class="back-tab-title"><span class="pixel-art icon-star"></span> Monitoreo de DOF y POE</span>
            <span class="back-tab-controls" aria-hidden="true">
                <span class="back-tab-mini-btn min-blue">_</span>
                <span class="back-tab-mini-btn close-red">X</span>
            </span>
        </div>
        <div class="window-frame" id="mainWindowFrame">
            <div class="title-bar">
                <div class="title-bar-text" id="mainTitleBarText">
                    <span class="pixel-art icon-star"></span> Monitoreo de DOF y POE
                </div>
                <div class="title-bar-controls">
                    <button class="btn-win btn-min">_</button>
                    <button class="btn-win btn-close" id="windowCloseBtn" onclick="goHomeActiveTab()">X</button>
                </div>
            </div>
            <div class="menu-bar">
                <span onclick="goHomeActiveTab()">Inicio</span>
                <span>Ajustes</span>
                <span>Ventana</span>
                <span>Ayuda</span>
            </div>
            <div class="address-bar-container">
                Dirección
                <div class="address-bar" id="addressBarText">
                    https://dof-estudiantes-BLOOMS.com
                </div>
                <button class="xp-button" onclick="goHomeActiveTab()">Ir</button>
            </div>
        
        <div class="content-area" id="dashboardView">
            <div class="sidebar">
                <div class="sidebar-title">DOF MONITOR</div>
                <div class="sidebar-subtitle">estudiantes</div>
                
                <div class="cute-box">
                    {cal_html}
                </div>
                
                <div class="cute-list">
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-bow"></div></div>
                        reformas federales
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-battery"></div></div>
                        quintana roo
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-clock"></div></div>
                        scjn & poder judicial
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-star"></div></div>
                        total: {total_reportes} reportes
                    </div>
                </div>
            </div>
            
            <div class="main-content">
                <div class="hello-header">
                    <span class="pixel-art icon-mail"></span> Analizador automático, se actualiza diario a las 2pm
                </div>
                
                <div class="button-area">
                    <button class="btn-green" onclick="document.getElementById('searchInput').focus()">Buscar</button>
                    <button class="btn-green" style="filter: hue-rotate(90deg);" onclick="location.reload()">Actualizar</button>
                </div>
                
                <input type="text" id="searchInput" placeholder="Buscar por fecha o mes (ej. Noviembre, 2026-11)..." oninput="filterReports()" style="width: 100%; margin-bottom: 15px; padding: 5px; border: 2px solid #ffb2e2; border-radius: 5px; outline:none; font-family: 'VT323', monospace; font-size: 18px;">
                
                <div class="reports-list" id="reportsList">
                    {lista_html if lista_html else '<div style="color:red; font-weight:bold; text-align:center;">¡Aún no hay reportes! >_&lt;</div>'}
                </div>
                
                <div style="text-align: center; margin-top: 30px; font-size: 11px; color: #3593ff;">
                    CARGANDO... POR FAVOR ESPERA<br>
                    creado por: Valeria Jimenez Tello
                </div>
            </div>
        </div>
        
        <div class="content-area" id="sjfDashboardView" style="display:none;">
            <div class="sidebar">
                <div class="sidebar-title">SJF MONITOR</div>
                <div class="sidebar-subtitle">viernes de tesis</div>

                <div class="cute-box">
                    {sjf_cal_html}
                </div>

                <div class="cute-list">
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-clock"></div></div>
                        scjn (pleno / salas)
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-battery"></div></div>
                        centro-sur / 27° cto.
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel"><div class="pixel-art icon-star"></div></div>
                        tesis aisladas
                    </div>
                    <div class="cute-list-item">
                        <div class="icon-pixel">⚖️</div>
                        total: {sjf_total_reportes} viernes
                    </div>
                </div>

                <a href="https://sjfsemanal.scjn.gob.mx/" target="_blank" rel="noopener noreferrer" class="sjf-quick-link">
                    Abrir SJF Semanal ↗
                </a>
            </div>

            <div class="main-content">
                <div class="hello-header">
                    ⚖️ Semanario Judicial de la Federación — Revisión de cada viernes
                </div>

                <div class="button-area">
                    <button class="btn-green" style="filter: hue-rotate(250deg);" onclick="document.getElementById('sjfSearchInput').focus()">Buscar</button>
                    <a href="https://sjfsemanal.scjn.gob.mx/" target="_blank" rel="noopener noreferrer" class="btn-green" style="filter: hue-rotate(130deg); text-decoration:none; display:inline-block;">Abrir SJF Semanal</a>
                </div>

                <input type="text" id="sjfSearchInput" placeholder="Buscar por viernes o mes (ej. Diciembre, 2026-12)..." oninput="filterSjfReports()" style="width: 100%; margin-bottom: 15px; padding: 5px; border: 2px solid #7baaff; border-radius: 5px; outline:none; font-family: 'VT323', monospace; font-size: 18px;">

                <div class="reports-list" id="sjfReportsList">
                    {sjf_lista_html if sjf_lista_html else '''
                    <div class="sjf-empty-guide">
                        <h3>¡Listo para revisar tu primer viernes de tesis! ⚖️</h3>
                        <p>Los portales de la SCJN bloquean descargas automáticas con protección anti-bots, así que este monitor procesa de forma 100% fiel la compilación oficial semanal:</p>
                        <ol>
                            <li>Descarga la compilación oficial del viernes en <a href="https://sjfsemanal.scjn.gob.mx/" target="_blank" rel="noopener noreferrer">sjfsemanal.scjn.gob.mx</a> (PDF o CSV de Datos Abiertos).</li>
                            <li>Arrástrala sobre <strong>Procesar_SJF_Viernes.bat</strong> en tu PC, o súbela a la carpeta <strong>Entradas_SJF/</strong> en GitHub para que se analice sola.</li>
                        </ol>
                        <p>Incluye automáticamente todas las <strong>Jurisprudencias</strong> y <strong>Tesis Aisladas</strong> de la <strong>SCJN</strong>, <strong>Pleno Regional Región Centro-Sur</strong>, <strong>27° Circuito (Q.Roo)</strong> y criterios nacionales relevantes.</p>
                    </div>
                    '''}
                </div>

                <div style="text-align: center; margin-top: 30px; font-size: 11px; color: #db2777;">
                    ACTUALIZACIÓN SEMANAL (VIERNES)<br>
                    creado por: Valeria Jimenez Tello
                </div>
            </div>
        </div>

        <div class="content-area" id="reportView" style="display:none; padding:20px; overflow-y:auto; flex:1; background:white; position:relative; flex-direction:column;">
        </div>
        
        <div class="footer-bar">
            <div class="footer-box" style="cursor:pointer;" onclick="toggleMusic()" id="musicBtn">
                ▶ música <span class="pixel-art icon-music"></span>
            </div>
            <div class="footer-box" style="cursor:pointer;" onclick="openFlappy()">
                Esperar publicación
            </div>
            <div class="cute-face">
                ૮ ˶ ˆ ᴥ ˆ ˶ ა
            </div>
        </div>
        </div>
    </div>

    <a href="https://bonaisdemole.neocities.org" target="_blank">
        <img src="corner_gif.gif" class="corner-gif" alt="cute corner anim">
    </a>
    <a href="https://bonaisdemole.neocities.org" target="_blank">
        <img src="rofa_cat.gif" class="corner-gif-right" alt="cute cat anim">
    </a>
    <img src="jellyfish.png" id="floatingJellyfish" class="floating-jellyfish" alt="medusa flotante" draggable="false" title="¡Arrástrame o pícame!">

    <audio id="bgMusic" src="bg_music.mp3" loop preload="auto"></audio>

    <script>
        const REPORTS_DATA = {reports_data_json};
        const REPORTS_URLS = {reports_urls_json};
        const SJF_REPORTS_DATA = {sjf_reports_data_json};
        const SJF_REPORTS_URLS = {sjf_reports_urls_json};
        let activeTab = 'dof';

        {js_sjf_filters_block}

        function setTabVisuals(tab) {{
            activeTab = tab === 'sjf' ? 'sjf' : 'dof';
            const frame = document.getElementById('mainWindowFrame');
            const backSjf = document.getElementById('backTabSjf');
            const backDof = document.getElementById('backTabDof');
            if (frame) frame.classList.toggle('theme-sjf', activeTab === 'sjf');
            if (backSjf) backSjf.style.display = activeTab === 'dof' ? 'flex' : 'none';
            if (backDof) backDof.style.display = activeTab === 'sjf' ? 'flex' : 'none';
        }}

        function switchTab(tab, updateHash = true) {{
            if (tab === 'sjf') {{
                showSjfDashboard(updateHash);
            }} else {{
                showDashboard(updateHash);
            }}
        }}

        function goHomeActiveTab() {{
            if (activeTab === 'sjf') {{
                showSjfDashboard(true);
            }} else {{
                showDashboard(true);
            }}
        }}
        
        function showReport(dateStr) {{
            const relUrl = (REPORTS_URLS && REPORTS_URLS[dateStr]) ? REPORTS_URLS[dateStr] : (dateStr.slice(0, 7) + '/Resumen_DOF_' + dateStr + '.html');
            if (!REPORTS_DATA || !REPORTS_DATA[dateStr]) {{
                window.location.href = relUrl;
                return;
            }}
            setTabVisuals('dof');
            const dash = document.getElementById('dashboardView');
            const sjfDash = document.getElementById('sjfDashboardView');
            const rep = document.getElementById('reportView');
            if (dash) dash.style.display = 'none';
            if (sjfDash) sjfDash.style.display = 'none';
            if (rep) {{
                rep.innerHTML = REPORTS_DATA[dateStr];
                rep.style.display = 'block';
                rep.scrollTop = 0;
            }}
            
            const titleEl = document.getElementById('mainTitleBarText');
            if (titleEl) titleEl.innerHTML = '<span class="pixel-art icon-star"></span> Reporte DOF — ' + dateStr;
            const addrEl = document.getElementById('addressBarText');
            if (addrEl) addrEl.innerText = 'https://dof-estudiantes-BLOOMS.com/' + relUrl;
            
            document.title = 'Reporte DOF — ' + dateStr;
            if (window.location.hash !== '#reporte-' + dateStr) {{
                history.pushState(null, '', '#reporte-' + dateStr);
            }}
        }}

        function showSjfReport(dateStr) {{
            const relUrl = (SJF_REPORTS_URLS && SJF_REPORTS_URLS[dateStr]) ? SJF_REPORTS_URLS[dateStr] : ('SJF/' + dateStr.slice(0, 7) + '/Resumen_SJF_' + dateStr + '.html');
            if (!SJF_REPORTS_DATA || !SJF_REPORTS_DATA[dateStr]) {{
                window.location.href = relUrl;
                return;
            }}
            setTabVisuals('sjf');
            const dash = document.getElementById('dashboardView');
            const sjfDash = document.getElementById('sjfDashboardView');
            const rep = document.getElementById('reportView');
            if (dash) dash.style.display = 'none';
            if (sjfDash) sjfDash.style.display = 'none';
            if (rep) {{
                rep.innerHTML = SJF_REPORTS_DATA[dateStr];
                rep.style.display = 'block';
                rep.scrollTop = 0;
                initSjfReportFilters(rep);
            }}

            const titleEl = document.getElementById('mainTitleBarText');
            if (titleEl) titleEl.innerHTML = '⚖️ SJF Jurisprudencias y Tesis — ' + dateStr;
            const addrEl = document.getElementById('addressBarText');
            if (addrEl) addrEl.innerText = 'https://sjf-estudiantes-BLOOMS.com/' + relUrl;

            document.title = 'SJF — ' + dateStr;
            if (window.location.hash !== '#sjf-' + dateStr) {{
                history.pushState(null, '', '#sjf-' + dateStr);
            }}
        }}

        function showDashboard(updateHash = true) {{
            setTabVisuals('dof');
            const rep = document.getElementById('reportView');
            const dash = document.getElementById('dashboardView');
            const sjfDash = document.getElementById('sjfDashboardView');
            if (rep) {{
                rep.style.display = 'none';
                rep.innerHTML = '';
            }}
            if (sjfDash) sjfDash.style.display = 'none';
            if (dash) dash.style.display = 'flex';
            
            const titleEl = document.getElementById('mainTitleBarText');
            if (titleEl) titleEl.innerHTML = '<span class="pixel-art icon-star"></span> Monitoreo de DOF y POE';
            const addrEl = document.getElementById('addressBarText');
            if (addrEl) addrEl.innerText = 'https://dof-estudiantes-BLOOMS.com';
            
            document.title = 'DOF Monitor - Monitoreo de DOF y POE';
            if (updateHash && window.location.hash && (window.location.hash.startsWith('#reporte-') || window.location.hash.startsWith('#sjf'))) {{
                history.pushState(null, '', window.location.pathname + window.location.search);
            }}
        }}

        function showSjfDashboard(updateHash = true) {{
            setTabVisuals('sjf');
            const rep = document.getElementById('reportView');
            const dash = document.getElementById('dashboardView');
            const sjfDash = document.getElementById('sjfDashboardView');
            if (rep) {{
                rep.style.display = 'none';
                rep.innerHTML = '';
            }}
            if (dash) dash.style.display = 'none';
            if (sjfDash) sjfDash.style.display = 'flex';

            const titleEl = document.getElementById('mainTitleBarText');
            if (titleEl) titleEl.innerHTML = '⚖️ Jurisprudencias y Tesis (SJF)';
            const addrEl = document.getElementById('addressBarText');
            if (addrEl) addrEl.innerText = 'https://sjf-estudiantes-BLOOMS.com';

            document.title = 'SJF Monitor - Jurisprudencias y Tesis';
            if (updateHash && window.location.hash !== '#sjf') {{
                history.pushState(null, '', '#sjf');
            }}
        }}

        function handleHashRoute() {{
            const h = window.location.hash || '';
            if (h.startsWith('#reporte-')) {{
                const d = h.replace('#reporte-', '');
                if (REPORTS_DATA && REPORTS_DATA[d]) {{
                    showReport(d);
                    return;
                }}
            }} else if (h.startsWith('#sjf-')) {{
                const d = h.replace('#sjf-', '');
                if (SJF_REPORTS_DATA && SJF_REPORTS_DATA[d]) {{
                    showSjfReport(d);
                    return;
                }}
            }} else if (h === '#sjf') {{
                showSjfDashboard(false);
                return;
            }}
            showDashboard(false);
        }}

        window.addEventListener('popstate', handleHashRoute);

        const audio = document.getElementById('bgMusic');
        const btn = document.getElementById('musicBtn');

        function updateMusicBtn(playing) {{
            if (!btn) return;
            btn.innerHTML = playing ? '⏸ música <span class="pixel-art icon-music"></span>' : '▶ música <span class="pixel-art icon-music"></span>';
        }}

        function playMusic() {{
            if (!audio.paused) return;
            audio.play().then(() => {{
                updateMusicBtn(true);
                localStorage.setItem('dof_bgm_playing', 'true');
            }}).catch(() => {{
                updateMusicBtn(false);
                const onFirstClick = () => {{
                    document.removeEventListener('click', onFirstClick);
                    if (localStorage.getItem('dof_bgm_playing') !== 'false') {{
                        audio.play().then(() => updateMusicBtn(true)).catch(() => {{}});
                    }}
                }};
                document.addEventListener('click', onFirstClick, {{ once: true }});
            }});
        }}

        function pauseMusic() {{
            audio.pause();
            updateMusicBtn(false);
            localStorage.setItem('dof_bgm_playing', 'false');
        }}

        function toggleMusic() {{
            if (audio.paused) {{
                playMusic();
            }} else {{
                pauseMusic();
            }}
        }}

        document.addEventListener('DOMContentLoaded', () => {{
            const shouldPlay = localStorage.getItem('dof_bgm_playing');
            if (shouldPlay !== 'false') {{
                playMusic();
            }} else {{
                updateMusicBtn(false);
            }}

            handleHashRoute();
        }});
        function filterReports() {{
            const query = document.getElementById('searchInput').value.toLowerCase().trim();
            const groups = document.querySelectorAll('#reportsList .month-group');
            if (groups.length > 0) {{
                groups.forEach((group, idx) => {{
                    const cards = group.querySelectorAll('.report-card');
                    let visibleCount = 0;
                    cards.forEach(card => {{
                        const text = (card.textContent + ' ' + (card.dataset.month || '')).toLowerCase();
                        const match = !query || text.includes(query);
                        card.style.display = match ? 'flex' : 'none';
                        if (match) visibleCount++;
                    }});
                    if (!query) {{
                        group.style.display = 'block';
                        group.open = (idx === 0);
                    }} else if (visibleCount > 0) {{
                        group.style.display = 'block';
                        group.open = true;
                    }} else {{
                        group.style.display = 'none';
                    }}
                }});
            }} else {{
                const cards = document.querySelectorAll('#reportsList .report-card');
                cards.forEach(card => {{
                    const text = card.textContent.toLowerCase();
                    card.style.display = text.includes(query) ? 'flex' : 'none';
                }});
            }}
        }}

        function filterSjfReports() {{
            const input = document.getElementById('sjfSearchInput');
            const query = input ? input.value.toLowerCase().trim() : '';
            const groups = document.querySelectorAll('#sjfReportsList .month-group');
            if (groups.length > 0) {{
                groups.forEach((group, idx) => {{
                    const cards = group.querySelectorAll('.report-card');
                    let visibleCount = 0;
                    cards.forEach(card => {{
                        const text = (card.textContent + ' ' + (card.dataset.month || '')).toLowerCase();
                        const match = !query || text.includes(query);
                        card.style.display = match ? 'flex' : 'none';
                        if (match) visibleCount++;
                    }});
                    if (!query) {{
                        group.style.display = 'block';
                        group.open = (idx === 0);
                    }} else if (visibleCount > 0) {{
                        group.style.display = 'block';
                        group.open = true;
                    }} else {{
                        group.style.display = 'none';
                    }}
                }});
            }}
        }}

        document.addEventListener('mousemove', function(e) {{
            if (Math.random() > 0.15) return;
            const bubble = document.createElement('div');
            bubble.className = 'cursor-bubble';
            bubble.style.left = e.pageX + 'px';
            bubble.style.top = e.pageY + 'px';
            const size = Math.random() * 8 + 4; 
            bubble.style.width = size + 'px';
            bubble.style.height = size + 'px';
            document.body.appendChild(bubble);
            setTimeout(() => bubble.remove(), 800);
        }});

{JS_MEDUSA_INTERACTIVA}
    
        
        // === FLAPPY FISH (MODO TRANQUILO & FRUTIGER AERO) ===
        let fishImg = new Image();
        fishImg.src = '../blue-fish.webp'; 

        let canvas, ctx;
        let gameLoop = null;
        let isGameOver = false;
        let isGameStarted = false;
        let lastTime = 0;
        let frameCount = 0;
        let score = 0;
        let bestScore = parseInt(localStorage.getItem('flappyFishBest') || '0', 10);
        let bubbles = [];
        let particles = [];

        function initBubbles() {{
            bubbles = [];
            let w = canvas ? canvas.width : 376;
            let h = canvas ? canvas.height : 446;
            for (let i = 0; i < 16; i++) {{
                bubbles.push({{
                    x: Math.random() * w,
                    y: Math.random() * h,
                    r: Math.random() * 3.5 + 1.5,
                    speed: Math.random() * 0.35 + 0.2,
                    sway: Math.random() * Math.PI * 2,
                    swaySpeed: Math.random() * 0.02 + 0.01,
                    alpha: Math.random() * 0.35 + 0.15
                }});
            }}
        }}

        function updateAndDrawBubbles(dt) {{
            for (let i = 0; i < bubbles.length; i++) {{
                let b = bubbles[i];
                b.y -= b.speed * dt;
                b.sway += b.swaySpeed * dt;
                let drawX = b.x + Math.sin(b.sway) * 5;
                if (b.y < -10) {{
                    b.y = canvas.height + 10;
                    b.x = Math.random() * canvas.width;
                }}
                ctx.beginPath();
                ctx.arc(drawX, b.y, b.r, 0, Math.PI * 2);
                ctx.fillStyle = "rgba(255, 255, 255, " + b.alpha + ")";
                ctx.fill();
                ctx.strokeStyle = "rgba(255, 255, 255, " + (b.alpha + 0.2) + ")";
                ctx.lineWidth = 1;
                ctx.stroke();
            }}
        }}

        function addSwimParticles(x, y) {{
            for (let i = 0; i < 3; i++) {{
                particles.push({{
                    x: x + (Math.random() * 4 - 2),
                    y: y + (Math.random() * 6 - 3),
                    vx: -(Math.random() * 0.7 + 0.3),
                    vy: (Math.random() - 0.5) * 0.5,
                    r: Math.random() * 2 + 1.2,
                    life: 1.0
                }});
            }}
        }}

        function updateAndDrawParticles(dt) {{
            for (let i = particles.length - 1; i >= 0; i--) {{
                let p = particles[i];
                p.x += p.vx * dt;
                p.y += p.vy * dt;
                p.life -= 0.028 * dt;
                if (p.life <= 0) {{
                    particles.splice(i, 1);
                    continue;
                }}
                ctx.beginPath();
                ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
                ctx.fillStyle = "rgba(255, 255, 255, " + (p.life * 0.5) + ")";
                ctx.fill();
            }}
        }}

        let bird = {{
            x: 55,
            y: 160,
            width: 48,
            height: 34,
            gravity: 0.16,    // Gravedad sincronizada con la nueva velocidad
            jump: 3.5,        // Salto más reactivo
            maxFall: 3.8,     // Caída máxima controlada
            maxRise: -4.0,
            velocity: 0,
            angle: 0,
            draw: function() {{
                ctx.save();
                ctx.translate(this.x + this.width / 2, this.y + this.height / 2);
                ctx.rotate(this.angle);
                if (fishImg.complete && fishImg.naturalWidth !== 0) {{
                    ctx.drawImage(fishImg, -this.width / 2, -this.height / 2, this.width, this.height);
                }} else {{
                    ctx.fillStyle = "#38bdf8";
                    ctx.beginPath();
                    ctx.ellipse(0, 0, this.width / 2, this.height / 2, 0, 0, Math.PI * 2);
                    ctx.fill();
                }}
                ctx.restore();
            }},
            update: function(dt) {{
                this.velocity += this.gravity * dt;
                if (this.velocity > this.maxFall) this.velocity = this.maxFall;
                if (this.velocity < this.maxRise) this.velocity = this.maxRise;
                this.y += this.velocity * dt;

                let targetAngle = Math.max(-0.35, Math.min(0.35, this.velocity * 0.12));
                this.angle += (targetAngle - this.angle) * (0.15 * dt);

                let floorY = canvas.height - 24;
                if (this.y + this.height >= floorY) {{
                    this.y = floorY - this.height;
                    isGameOver = true;
                }}
                if (this.y <= 0) {{
                    this.y = 0;
                    this.velocity = 0;
                }}
            }},
            flap: function() {{
                this.velocity = -this.jump;
                addSwimParticles(this.x, this.y + this.height / 2);
            }}
        }};

        let pipes = {{
            position: [],
            width: 46,
            gap: 148,         // Espacio equilibrado
            dx: 1.95,         // Velocidad aumentada en 0.4 (+0.4)
            draw: function() {{
                for (let i = 0; i < this.position.length; i++) {{
                    let p = this.position[i];
                    let topYPos = p.y;
                    let bottomYPos = p.y + this.gap;
                    let floorY = canvas.height - 24;

                    drawColumn(p.x, 0, this.width, topYPos, true);
                    drawColumn(p.x, bottomYPos, this.width, floorY - bottomYPos, false);
                }}
            }},
            update: function(dt) {{
                frameCount += dt;
                // Cada ~115 ticks (aprox 1.9 segundos) aparece un nuevo pilar
                if (frameCount >= 115) {{
                    frameCount = 0;
                    let minH = 35;
                    let maxH = canvas.height - 24 - this.gap - minH;
                    let randY = Math.random() * (maxH - minH) + minH;
                    this.position.push({{
                        x: canvas.width,
                        y: randY,
                        passed: false
                    }});
                }}

                for (let i = 0; i < this.position.length; i++) {{
                    let p = this.position[i];
                    p.x -= this.dx * dt;

                    // Margen indulgente de impacto (hitbox cómodo)
                    let hit = {{
                        x: bird.x + 8,
                        y: bird.y + 6,
                        w: bird.width - 16,
                        h: bird.height - 12
                    }};

                    if (hit.x + hit.w > p.x && hit.x < p.x + this.width) {{
                        if (hit.y < p.y || hit.y + hit.h > p.y + this.gap) {{
                            isGameOver = true;
                        }}
                    }}

                    if (!p.passed && p.x + this.width < bird.x) {{
                        p.passed = true;
                        score++;
                        if (score > bestScore) {{
                            bestScore = score;
                            localStorage.setItem('flappyFishBest', bestScore);
                        }}
                    }}

                    if (p.x + this.width < -10) {{
                        this.position.splice(i, 1);
                        i--;
                    }}
                }}
            }}
        }};

        function drawColumn(x, y, w, h, isTop) {{
            if (h <= 0) return;
            ctx.save();
            let grad = ctx.createLinearGradient(x, 0, x + w, 0);
            grad.addColorStop(0, '#58cca0');
            grad.addColorStop(0.5, '#7ef0c8');
            grad.addColorStop(1, '#3ca87e');
            ctx.fillStyle = grad;
            ctx.strokeStyle = '#227855';
            ctx.lineWidth = 2;

            ctx.fillRect(x, y, w, h);
            ctx.strokeRect(x, y, w, h);

            // Reflejo satinado vertical
            ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
            ctx.fillRect(x + 5, y, 6, h);

            // Corona/Tapa decorativa
            let capH = 14;
            let capOverhang = 4;
            let capX = x - capOverhang;
            let capW = w + (capOverhang * 2);
            let capY = isTop ? y + h - capH : y;

            if (h >= capH) {{
                let capGrad = ctx.createLinearGradient(capX, 0, capX + capW, 0);
                capGrad.addColorStop(0, '#6ee2b6');
                capGrad.addColorStop(0.5, '#9bf8d8');
                capGrad.addColorStop(1, '#4ab58b');
                ctx.fillStyle = capGrad;
                ctx.fillRect(capX, capY, capW, capH);
                ctx.strokeRect(capX, capY, capW, capH);

                ctx.fillStyle = 'rgba(255, 255, 255, 0.6)';
                ctx.fillRect(capX + 4, capY + 2, 6, capH - 4);
            }}
            ctx.restore();
        }}

        function drawEnvironment() {{
            let bgGrad = ctx.createLinearGradient(0, 0, 0, canvas.height);
            bgGrad.addColorStop(0, '#bceffa');
            bgGrad.addColorStop(0.45, '#7ed4f5');
            bgGrad.addColorStop(1, '#48a8dc');
            ctx.fillStyle = bgGrad;
            ctx.fillRect(0, 0, canvas.width, canvas.height);

            let floorH = 24;
            let floorY = canvas.height - floorH;
            let floorGrad = ctx.createLinearGradient(0, floorY, 0, canvas.height);
            floorGrad.addColorStop(0, '#e8dc9f');
            floorGrad.addColorStop(1, '#cfc17e');
            ctx.fillStyle = floorGrad;
            ctx.fillRect(0, floorY, canvas.width, floorH);
            
            ctx.strokeStyle = '#a49852';
            ctx.lineWidth = 2;
            ctx.beginPath();
            ctx.moveTo(0, floorY);
            ctx.lineTo(canvas.width, floorY);
            ctx.stroke();

            // Pequeños retoques de algas marinas en el fondo
            ctx.fillStyle = '#48b888';
            for (let gx = 18; gx < canvas.width; gx += 45) {{
                ctx.beginPath();
                ctx.ellipse(gx, floorY, 5, 4, 0, 0, Math.PI);
                ctx.fill();
            }}
        }}

        function drawScoreHUD() {{
            let hudText = "PUNTOS: " + score + "   •   RÉCORD: " + bestScore;
            ctx.save();
            ctx.font = "22px 'VT323', monospace";
            let textWidth = ctx.measureText(hudText).width;
            let boxW = textWidth + 24;
            let boxH = 28;
            let boxX = (canvas.width - boxW) / 2;
            let boxY = 12;

            ctx.fillStyle = 'rgba(0, 0, 0, 0.35)';
            ctx.strokeStyle = 'rgba(255, 255, 255, 0.85)';
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            if (ctx.roundRect) {{
                ctx.roundRect(boxX, boxY, boxW, boxH, 8);
            }} else {{
                ctx.rect(boxX, boxY, boxW, boxH);
            }}
            ctx.fill();
            ctx.stroke();

            ctx.fillStyle = '#ffffff';
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillText(hudText, canvas.width / 2, boxY + (boxH / 2) + 1);
            ctx.restore();
        }}

        function initFlappy() {{
            canvas = document.getElementById('flappyCanvas');
            ctx = canvas.getContext('2d');
            initBubbles();
        }}

        function openFlappy() {{
            document.getElementById('flappyModal').style.display = 'block';
            if (!canvas) initFlappy();
            if (!isGameStarted) {{
                drawEnvironment();
                updateAndDrawBubbles(1.0);
                bird.y = 160;
                bird.velocity = 0;
                bird.angle = 0;
                bird.draw();
                drawScoreHUD();
            }}
        }}

        function closeFlappy() {{
            document.getElementById('flappyModal').style.display = 'none';
            if (gameLoop) {{
                cancelAnimationFrame(gameLoop);
                gameLoop = null;
            }}
            isGameStarted = false;
            document.getElementById('flappyStart').style.display = 'block';
            document.getElementById('flappyGameOver').style.display = 'none';
        }}

        function startFlappy() {{
            document.getElementById('flappyStart').style.display = 'none';
            document.getElementById('flappyGameOver').style.display = 'none';

            bird.y = 160;
            bird.velocity = 0;
            bird.angle = 0;
            pipes.position = [];
            particles = [];
            score = 0;
            frameCount = 0;
            isGameOver = false;
            isGameStarted = true;
            lastTime = performance.now();

            if (gameLoop) cancelAnimationFrame(gameLoop);
            loop(performance.now());
        }}

        function handlePlayerAction() {{
            if (document.getElementById('flappyModal').style.display === 'none') return;
            if (!isGameStarted || isGameOver) {{
                startFlappy();
            }} else {{
                bird.flap();
            }}
        }}

        function loop(timestamp) {{
            if (!lastTime) lastTime = timestamp;
            let elapsed = timestamp - lastTime;
            lastTime = timestamp;

            // Normalización delta time a 60 FPS estándar (16.666ms = 1.0)
            let dt = elapsed / 16.666;
            if (dt > 2.0) dt = 1.0;
            if (dt < 0.1) dt = 1.0;

            if (isGameOver) {{
                document.getElementById('flappyGameOver').style.display = 'block';
                document.getElementById('flappyScore').innerText = "Puntos: " + score;
                let recSpan = document.getElementById('flappyBestScore');
                if (recSpan) recSpan.innerText = "Récord: " + bestScore;
                let newRecordBadge = document.getElementById('flappyNewRecord');
                if (newRecordBadge) {{
                    newRecordBadge.style.display = (score === bestScore && score > 0) ? 'block' : 'none';
                }}
                gameLoop = null;
                return;
            }}

            drawEnvironment();
            updateAndDrawBubbles(dt);
            updateAndDrawParticles(dt);

            pipes.draw();
            pipes.update(dt);

            bird.draw();
            bird.update(dt);

            drawScoreHUD();

            gameLoop = requestAnimationFrame(loop);
        }}

        document.addEventListener('keydown', function(e) {{
            if (document.getElementById('flappyModal').style.display !== 'none') {{
                if (e.code === 'Space' || e.key === ' ' || e.code === 'ArrowUp' || e.key === 'ArrowUp' || e.key === 'w' || e.key === 'W') {{
                    e.preventDefault();
                    handlePlayerAction();
                }}
            }}
        }}, {{passive: false}});

    </script>

    <!-- Flappy Bird Modal -->
    <div id="flappyModal" style="display:none; position:fixed; top:50%; left:50%; transform:translate(-50%, -50%); width: 400px; height: 500px; background:#ece9d8; border: 2px solid #0055ea; border-radius: 8px 8px 0 0; z-index: 1000; box-shadow: 2px 2px 10px rgba(0,0,0,0.5);">
        <div class="title-bar" style="cursor: move;">
            <div class="title-bar-text">Flappy Fish - Esperando publicación...</div>
            <div class="title-bar-controls">
                <button class="btn-win btn-close" onclick="closeFlappy()">X</button>
            </div>
        </div>
        <div style="padding: 10px; height: calc(100% - 30px); box-sizing: border-box;">
            <div style="border: 2px inset #fff; width: 100%; height: 100%; background: #71c5cf; position: relative; overflow: hidden;" id="gameArea">
                <canvas id="flappyCanvas" width="376" height="446" onmousedown="handlePlayerAction()" ontouchstart="handlePlayerAction(); event.preventDefault();"></canvas>
                
                <div id="flappyStart" style="position:absolute; top:50%; left:50%; transform:translate(-50%, -50%); text-align:center; font-family:'VT323', monospace; color:white; text-shadow:2px 2px 0 #000; cursor:pointer; user-select:none; background:rgba(0,0,0,0.45); padding:16px 26px; border-radius:8px; border:2px solid rgba(255,255,255,0.7); box-shadow:0 6px 20px rgba(0,0,0,0.35);" onclick="handlePlayerAction()" ontouchstart="handlePlayerAction()">
                    <div style="font-size:32px; letter-spacing:1px; margin-bottom:4px;">CLICK PARA JUGAR</div>
                    <div style="font-size:20px; color:#fffae0;">(Presiona ESPACIO o haz click)</div>
                </div>
                
                <div id="flappyGameOver" style="display:none; position:absolute; top:50%; left:50%; transform:translate(-50%, -50%); text-align:center; font-family:'VT323', monospace; color:#ff5555; text-shadow:2px 2px 0 #000; cursor:pointer; user-select:none; background:rgba(0,0,0,0.55); padding:16px 26px; border-radius:8px; border:2px solid rgba(255,255,255,0.7); box-shadow:0 8px 25px rgba(0,0,0,0.45);" onclick="handlePlayerAction()" ontouchstart="handlePlayerAction()">
                    <div style="font-size:36px; letter-spacing:1px; margin-bottom:4px;">¡PERDISTE!</div>
                    <div id="flappyNewRecord" style="display:none; font-size:24px; color:gold; text-shadow:2px 2px 0 #000; margin-bottom:4px;">★ ¡NUEVO RÉCORD! ★</div>
                    <div style="font-size:28px; color:white; margin:4px 0;" id="flappyScore">Puntos: 0</div>
                    <div style="font-size:22px; color:gold; margin-bottom:8px;" id="flappyBestScore">Récord: 0</div>
                    <div style="font-size:22px; color:#7ef0c8;">Click para reintentar</div>
                </div>
            </div>
        </div>
    </div>

</body>
</html>"""

    with open(os.path.join(resumenes_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(dashboard_html)
    
    root_redirect_html = """<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="refresh" content="0; url=Resumenes_Semanales/index.html">
    <title>DOF Estudiantes - Redirigiendo...</title>
    <script>
        window.location.replace("Resumenes_Semanales/index.html");
    </script>
</head>
<body>
    <p>Redirigiendo al <a href="Resumenes_Semanales/index.html">Dashboard del DOF para Estudiantes</a>...</p>
</body>
</html>
"""
    with open(os.path.join(BASE_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(root_redirect_html)
    logger.info("Dashboard actualizado.")

def _extraer_alertas_existentes(file_path):
    """Extrae alertas existentes de un reporte HTML previo para no perder publicaciones del mismo día."""
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
        prev_alertas = []
        for det in soup.find_all("details", class_="accordion"):
            badges = det.find_all("span", class_="acc-badge")
            etiqueta = badges[0].get_text(strip=True) if len(badges) >= 1 else "General"
            ed_full = badges[1].get_text(strip=True) if len(badges) >= 2 else ""
            ed_match = re.match(r'^(.*?)\s+(\d{2}/\d{2}/\d{4})$', ed_full)
            if ed_match:
                edicion = ed_match.group(1).strip()
                fecha_ed = ed_match.group(2).strip()
            else:
                ed_parts = ed_full.split(" ", 1) if ed_full else []
                edicion = ed_parts[0] if ed_parts else ""
                fecha_ed = ed_parts[1] if len(ed_parts) > 1 else ""

            title_el = det.find("strong", class_="acc-title")
            titulo_corto = title_el.get_text(strip=True) if title_el else ""
            dot_el = det.find("div", class_="pixel-circle")
            nivel_alerta = "Alta" if (dot_el and "red" in (dot_el.get("class") or [])) else "Media"

            dependencia = "General"
            materias = []
            meta_el = det.find("div", class_="acc-meta")
            if meta_el:
                for sp in meta_el.find_all("span"):
                    t = sp.get_text(" ", strip=True)
                    if t.startswith("Dependencia:"):
                        dependencia = t.replace("Dependencia:", "", 1).strip() or "General"
                    elif t.startswith("Materias:"):
                        raw_m = t.replace("Materias:", "", 1).strip()
                        materias = [m.strip() for m in raw_m.split(",") if m.strip()]

            sum_el = det.find("p", class_="acc-summary")
            resumen = sum_el.get_text(" ", strip=True) if sum_el else ""
            puntos = [li.get_text(" ", strip=True) for li in det.find_all("li")]
            link_el = det.find("a", href=True)
            url = link_el["href"].strip() if link_el else ""
            fuente = "POE Quintana Roo" if ("segob.qroo.gob.mx" in url or "POE" in edicion) else "DOF Federal"
            if url:
                prev_alertas.append({
                    "titulo_corto": titulo_corto,
                    "nivel_alerta": nivel_alerta,
                    "etiqueta_especial": etiqueta,
                    "edicion": edicion,
                    "fecha_edicion": fecha_ed,
                    "fuente": fuente,
                    "dependencia": dependencia,
                    "materias_relacionadas": materias,
                    "resumen_estudiantil": resumen,
                    "puntos_clave": puntos,
                    "url": url,
                })
        return prev_alertas
    except Exception as e:
        logger.warning(f"No se pudieron leer alertas previas de {file_path}: {e}")
        return []


def _normalizar_url_alerta(url):
    return (url or "").replace("https://www.dof.gob.mx", DOF_PRIMARY_BASE).replace(".gob.mx//", ".gob.mx/").strip()


def guardar_resumen_estudiante(config, alertas, fecha_corta=None, fecha_larga=None, regenerar=False, actualizar_dash=True):
    hoy_mx = ahora_mexico()
    if not fecha_larga:
        fecha_larga = f"{hoy_mx.day} de {MESES_NOMBRES[hoy_mx.month].lower()} de {hoy_mx.year}"
    if not fecha_corta:
        fecha_corta = hoy_mx.strftime('%Y-%m-%d')

    resumenes_dir = os.path.join(BASE_DIR, "Resumenes_Semanales")
    mes_key = fecha_corta[:7] if len(fecha_corta) >= 7 else hoy_mx.strftime('%Y-%m')
    mes_dir = os.path.join(resumenes_dir, mes_key)
    os.makedirs(mes_dir, exist_ok=True)
    file_path = os.path.join(mes_dir, f"Resumen_DOF_{fecha_corta}.html")

    if not regenerar and os.path.exists(file_path):
        prev_alertas = _extraer_alertas_existentes(file_path)
        if prev_alertas:
            if not alertas:
                logger.warning(
                    f"Se omitió sobrescribir {mes_key}/Resumen_DOF_{fecha_corta}.html porque ya contenía "
                    f"{len(prev_alertas)} alertas previas y la corrida actual produjo 0."
                )
                if actualizar_dash:
                    actualizar_dashboard(resumenes_dir)
                return
            urls_nuevas = {_normalizar_url_alerta(a.get('url')) for a in alertas}
            agregadas = 0
            for pa in prev_alertas:
                if _normalizar_url_alerta(pa.get('url')) not in urls_nuevas:
                    alertas.append(pa)
                    agregadas += 1
            if agregadas:
                logger.info(f"Se conservaron {agregadas} alertas previas del mismo día en {fecha_corta}.")

    # Ordenar: Prioridad Alta primero
    orden_prioridad = {"Alta": 1, "Media": 2}
    alertas.sort(key=lambda x: orden_prioridad.get(x.get('nivel_alerta', 'Media'), 3))

    n_alta = sum(1 for a in alertas if a.get('nivel_alerta') == 'Alta')
    n_media = len(alertas) - n_alta

    if not alertas:
        lista_html = '<div class="empty">No se encontraron publicaciones jurídicas relevantes en esta edición.</div>'
    else:
        lista_html = ""
        for i, a in enumerate(alertas, 1):
            materias = html_escape(", ".join(a.get('materias_relacionadas', [])))
            puntos = "".join([f"<li>{html_escape(str(p))}</li>" for p in a.get('puntos_clave', [])])

            nivel = a.get('nivel_alerta', 'Media')
            etiqueta = html_escape(str(a.get('etiqueta_especial', 'General')))
            edicion = html_escape(str(a.get('edicion', '')))
            fecha_ed = html_escape(str(a.get('fecha_edicion', '')))

            # Badge para mostrar "Vespertina 08/09/2026" directamente en el titulo
            badge_edicion = ""
            if edicion:
                badge_edicion = f'<span class="acc-badge" style="background:#555; margin-left:5px;">{edicion} {fecha_ed}</span>'

            if nivel == "Alta":
                accent = "#ff0000"
                bg = "#fff0f0"
                dot_cls = "red"
            else:
                accent = "#0055ea"
                bg = "#f0f8ff"
                dot_cls = "blue"

            titulo_corto = html_escape(str(a.get('titulo_corto', '')))
            dependencia = html_escape(str(a.get('dependencia', 'General')))
            resumen_est = html_escape(str(a.get('resumen_estudiantil', '')))
            nota_url = html_escape(str(a.get('url', '#')), quote=True)
            es_poe = ("segob.qroo.gob.mx" in nota_url) or (a.get('fuente') == 'POE Quintana Roo') or ("POE" in edicion)
            texto_boton = "Leer en el POE →" if es_poe else "Leer en el DOF →"

            lista_html += f"""
            <details class="accordion" style="background: {bg};">
              <summary>
                <div class="acc-header">
                    <div class="pixel-circle {dot_cls}"></div>
                    <div class="acc-title-area">
                        <span class="acc-badge" style="background:{accent};">{etiqueta}</span>{badge_edicion}
                        <strong class="acc-title" style="color: {accent}; display: block; margin-top: 4px;">{titulo_corto}</strong>
                    </div>
                </div>
              </summary>
              <div class="acc-body" style="border-left: 2px dashed {accent}; font-family: 'VT323', monospace; font-size: 18px;">
                <div class="acc-meta">
                    <span><strong>Dependencia:</strong> {dependencia}</span><br>
                    <span><strong>Materias:</strong> {materias}</span>
                </div>
                <p class="acc-summary">{resumen_est}</p>
                <ul>{puntos}</ul>
                <a href="{nota_url}" target="_blank" class="xp-button" style="display:inline-block; margin-top:10px; text-decoration:none; font-family:'VT323', monospace; font-size: 16px;">{texto_boton}</a>
              </div>
            </details>
            """

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Reporte DOF — {fecha_corta}</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=VT323&display=swap');
        
        * {{ margin: 0; padding: 0; box-sizing: border-box; cursor: url('../cursor/roundynormal.cur'), auto !important; }}
        
        a, button, summary, .menu-bar span, .acc-title, .back-link, .btn-win, .xp-button {{
            cursor: url('../cursor/roundyhand.cur'), pointer !important;
        }}

        .cursor-bubble {{
            position: absolute;
            border: 1px solid rgba(255, 255, 255, 0.9);
            background: rgba(173, 216, 230, 0.5);
            border-radius: 50%;
            pointer-events: none;
            z-index: 999999;
            box-shadow: inset 0 0 4px rgba(255,255,255,0.8);
            animation: floatBubble 0.8s ease-out forwards;
        }}
        @keyframes floatBubble {{
            0% {{ transform: translate(-50%, -50%) scale(1); opacity: 0.8; }}
            100% {{ transform: translate(-50%, -60px) scale(1.5); opacity: 0; }}
        }}
        
        body {{
            font-family: 'Tahoma', 'Verdana', sans-serif;
            min-height: 100vh;
            background: url('https://i.imgur.com/U7RICZA.gif') no-repeat center center fixed;
            background-size: cover;
            color: #000;
            display: flex;
            justify-content: center;
            padding: 20px;
        }}
        
        .pixel-art {{
            display: inline-block;
            width: 16px;
            height: 16px;
            background-size: contain;
            background-repeat: no-repeat;
            image-rendering: pixelated;
            vertical-align: middle;
        }}
        .icon-star {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdElEQVR4nNWSSw6AIAxEOw2X8f6H8TglUWuQ/jCunAUE6BuGD1EuKdaJM1j22oQLmCoTpo9quuNC7VwDbUTjvhG2s4Pn7hlegEnQxkEQ1UDZJUp0nOg1EMFjZGf+5pDAlTncfwALH2PnEp8JyD/WrNW6P6kDjVkmlUQItCIAAAAASUVORK5CYII='); }}
        .icon-mail {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAYElEQVR4nOWRQQ7AIAgEd4n//zINiTbEIlgvPXQvijATEoGvw37qKU+DVc94khBfvAFHZFxsix2JzfiNxTcryQw/BJkkgkNBJFnBlha+TpLsl9qyU4D3duiz5WTO48+5ACLhJxUzj6CjAAAAAElFTkSuQmCC'); }}
        .icon-music {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAW0lEQVR4nGNkwA/+4xBnhDFYCBjA8D9zC6rO6T4ofCZCBuDTTJIBjBDNcKeT5QIoYKTUAIbBZQALifFP0ID/yHGPLdrwGfAfPdGQ4wIMgOQKjDSATfA/AfnhCABLtQ/rxeyyjAAAAABJRU5ErkJggg=='); }}
        .icon-bow {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdklEQVR4nO1SQQ6AMAgD4r+8+2DvvgyzOB2Dippd7WVJ1zI6IBoE11MBd4dOy4XQdWvMMmdFglaC4hDokzlEUHdZO/GFQ6dyZXGG0wRfNTHF8qhIZi6YXohTiO0YtMt+Iv6TBZnBKLt4tgiP7gGDmX/ZRPpBtAN6wDiJ/D2ftgAAAABJRU5ErkJggg=='); }}
        .icon-battery {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAWklEQVR4nGNgoBAw4hD/T6xaRmyajc4aYQieMz6HVT0TMZpBACqO4TIWbIqhtmEzgIEoA9A1YDMQlxdIBkwMFAIWXBL4nD24woCFJl4wwhHn2ADWpEyi+gEGAM5xGFO0y+ueAAAAAElFTkSuQmCC'); }}
        .icon-clock {{ background-image: url('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAdElEQVR4nGNgoBAw4hD/T6xaRmwa28+9xlBYaSSKVQ8jsmZsGnEYBNfHhEszSCGSrXAAVfcf3QCsgBgXMRHrdFyuYGKgELDgk0QOA1yuZMGlmVhvMYGiBFtoExuVTCTpxOECBlJcgZ6QqJqUMQxCA7jUUgYAzE4nHD8rGUkAAAAASUVORK5CYII='); }}
        
        .corner-gif {{
            position: fixed;
            bottom: 5px;
            left: 5px;
            z-index: 1000;
            max-width: 150px;
            height: auto;
            transition: transform 0.2s ease-in-out;
        }}
        .corner-gif:hover {{
            transform: translateY(-10px);
        }}
        .corner-gif-right {{
            position: fixed;
            bottom: 5px;
            right: 5px;
            z-index: 1000;
            max-width: 150px;
            height: auto;
            transition: transform 0.2s ease-in-out;
        }}
        .corner-gif-right:hover {{
            transform: translateY(-10px);
        }}
        .floating-jellyfish {{
            position: fixed;
            top: 0;
            left: 0;
            width: 58px;
            height: auto;
            image-rendering: pixelated;
            pointer-events: auto;
            user-select: none;
            -webkit-user-select: none;
            -webkit-user-drag: none;
            touch-action: none;
            cursor: url('../cursor/roundyhand.cur'), grab !important;
            z-index: 9998;
            filter: drop-shadow(0 0 8px rgba(80, 210, 255, 0.55));
            transition: filter 0.15s ease;
            will-change: transform;
            transform-origin: 50% 38%;
        }}
        .floating-jellyfish:hover {{
            filter: drop-shadow(0 0 12px rgba(120, 230, 255, 0.9));
        }}
        .floating-jellyfish.is-dragging {{
            cursor: url('../cursor/roundmove.cur'), grabbing !important;
            filter: drop-shadow(0 0 15px rgba(150, 240, 255, 1));
        }}
        
        /* XP Window Frame */
        .window-frame {{
            /* zoom removed */
            width: 850px;
            max-width: 100%;
            background: #ece9d8;
            border: 2px solid #0055ea;
            border-radius: 8px 8px 0 0;
            box-shadow: 2px 2px 10px rgba(0,0,0,0.5);
            overflow: hidden;
            display: flex;
            flex-direction: column;
        }}
        
        /* Title Bar */
        .title-bar {{
            background: linear-gradient(180deg, #0058ee 0%, #3593ff 8%, #288eff 40%, #127dff 88%, #0366e8 100%);
            padding: 4px 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid #000;
        }}
        .title-bar-text {{
            color: white;
            font-family: 'VT323', monospace;
            font-size: 24px;
            text-shadow: 1px 1px #000;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .title-bar-controls {{ display: flex; gap: 4px; }}
        .btn-win {{
            width: 24px; height: 24px; border: 1px solid #fff; border-radius: 4px; color: white; font-weight: bold; cursor: pointer;
            box-shadow: inset -1px -1px 2px rgba(0,0,0,0.5), inset 1px 1px 2px rgba(255,255,255,0.8);
            display: flex; align-items: center; justify-content: center; font-family: Arial;
        }}
        .btn-close {{ background: linear-gradient(180deg, #e3685e, #c33a30); border-color: #f7a8a1; }}
        
        /* Menu Bar */
        .menu-bar {{
            background: #ece9d8; padding: 2px 10px; border-bottom: 1px solid #aca899; font-family: 'VT323', monospace; font-size: 18px; display: flex; gap: 15px;
        }}
        
        .content-area {{
            background: white;
            padding: 20px;
            flex: 1;
            position: relative;
        }}
        
        .back-link {{
            display: inline-block;
            margin-bottom: 20px;
            color: #0055ea;
            text-decoration: underline;
            font-size: 13px;
            cursor: pointer;
        }}
        
        .page-header {{
            background: #fff;
            border: 3px solid #ffb2e2;
            border-radius: 15px;
            padding: 20px;
            margin-bottom: 25px;
            text-align: center;
            box-shadow: 2px 2px 0px #ff88d0;
        }}
        .page-header h1 {{
            font-family: 'VT323', monospace;
            font-size: 36px;
            color: #003399;
        }}
        .page-header .date {{
            font-size: 14px;
            color: #ff88d0;
            font-weight: bold;
            margin-top: 5px;
        }}
        
        .stats-row {{
            display: flex;
            justify-content: center;
            gap: 15px;
            margin-top: 15px;
        }}
        .stat {{
            padding: 4px 15px;
            border: 2px dotted #ffb2e2;
            border-radius: 10px;
            font-size: 12px;
            font-weight: bold;
            background: #fff5fa;
        }}
        .stat.alta {{ color: #ff0000; }}
        .stat.media {{ color: #0055ea; }}
        
        .accordion {{
            margin-bottom: 15px;
            border: 2px solid #a2e8ff;
            border-radius: 8px;
            box-shadow: 2px 2px 0px #7baaff;
        }}
        .accordion summary {{
            padding: 10px;
            cursor: pointer;
            list-style: none;
            outline: none;
            font-size: 14px;
        }}
        .accordion summary::-webkit-details-marker {{ display: none; }}
        
        .acc-header {{ display: flex; align-items: flex-start; gap: 10px; }}
        .pixel-circle {{
            width: 12px;
            height: 12px;
            margin-top: 4px;
            box-shadow: 
                2px 0 0 inset, -2px 0 0 inset,
                0 -2px 0 inset, 0 2px 0 inset;
            border: 2px solid #000;
        }}
        .pixel-circle.red {{ background: #ff0000; }}
        .pixel-circle.blue {{ background: #0055ea; }}
        
        .acc-badge {{
            color: white; font-size: 10px; padding: 2px 6px; border-radius: 4px; font-weight: bold; display: inline-block; margin-bottom: 4px;
        }}
        .acc-title {{ font-size: 13px; }}
        
        .acc-body {{
            padding: 15px;
            margin: 0 10px 10px 30px;
            background: white;
            border: 1px solid #ccc;
            font-size: 12px;
        }}
        .acc-meta {{
            background: #fdfdfd; padding: 8px; border: 1px dotted #ccc; margin-bottom: 10px; color: #666;
        }}
        .acc-summary {{ margin-bottom: 10px; font-weight: bold; color: #333; }}
        ul {{ padding-left: 20px; color: #444; margin-bottom: 10px; }}
        li {{ margin-bottom: 4px; }}
        
        .xp-button {{
            background: linear-gradient(180deg, #f4f5f5 0%, #dfdfdf 100%);
            border: 1px solid #707070;
            border-radius: 3px;
            padding: 4px 15px;
            font-family: 'VT323', monospace;
            font-size: 16px;
            cursor: pointer;
            color: #000;
            box-shadow: inset 1px 1px 1px #fff;
        }}
        
        .footer-bar {{
            background: linear-gradient(180deg, #5c96ff 0%, #4682ff 100%);
            padding: 8px 10px;
            display: flex;
            justify-content: flex-end;
            border-top: 2px solid #fff;
            color: white;
            font-family: 'VT323', monospace;
            font-size: 20px;
        }}

        /* Responsive Mobile Styles */
        @media (max-width: 768px) {{
            .window-frame {{
                zoom: 1;
                width: 100% !important;
                max-width: 100% !important;
                margin-bottom: 20px !important;
                border-radius: 6px;
            }}
            .content-area {{
                padding: 12px !important;
            }}
            .page-header {{
                padding: 12px !important;
                margin-bottom: 15px !important;
            }}
            .page-header h1 {{
                font-size: 26px !important;
            }}
            .acc-body {{
                margin: 0 0 10px 10px !important;
                padding: 10px !important;
            }}
            .corner-gif, .corner-gif-right {{
                display: none !important;
            }}
            .title-bar-text {{ font-size: 18px !important; }}
            .menu-bar {{ display: none !important; }}
            body {{ padding: 6px !important; }}
            #flappyModal {{
                width: 95vw !important;
                max-width: 95vw !important;
                height: 85vh !important;
            }}
            #flappyCanvas {{
                width: 100% !important;
                height: 100% !important;
            }}
        }}
        
        @media (hover: none) and (pointer: coarse) {{
            * {{ cursor: auto !important; }}
            a, button, summary, input, .menu-bar span, .acc-title, .back-link, .btn-win, .xp-button {{
                cursor: pointer !important;
            }}
        }}
        
        input, textarea {{
            cursor: text !important;
        }}
    </style>
</head>
<body>
    <div class="window-frame">
        <div class="title-bar">
            <div class="title-bar-text">
                <span class="pixel-art icon-star"></span> Reporte DOF — {fecha_corta}
            </div>
            <div class="title-bar-controls">
                <button class="btn-win btn-close" onclick="window.location.href='../index.html'">X</button>
            </div>
        </div>
        <div class="menu-bar">
            <span>File</span>
            <span>Edit</span>
            <span>View</span>
        </div>
        
        <div class="content-area">
            <a href="../index.html" class="back-link"><span class="pixel-art icon-star"></span> Regresar</a>
            <div class="page-header">
                <h1>Reporte Diario</h1>
                <div class="date">{fecha_larga}</div>
                <div style="font-family: 'VT323', monospace; font-size: 16px; color: #666; text-align: center; margin-bottom: 10px;">
                    * Incluye DOF Federal (Matutina, Vespertina y Vespertina del día hábil anterior) y Periódico Oficial de Q.Roo (POE).
                </div>
                <div class="stats-row">
                    <div class="stat alta"><div class="pixel-circle red"></div> {n_alta} alta</div>
                    <div class="stat media"><div class="pixel-circle blue"></div> {n_media} media</div>
                    <div class="stat total"><div class="pixel-art icon-star"></div> {len(alertas)} total</div>
                </div>
            </div>
            
            {lista_html}
            
        </div>
        <div class="footer-bar" style="display:flex; justify-content:space-between; align-items:center;">
            <div style="cursor:pointer;" onclick="toggleMusic()" id="musicBtn">▶ música <span class="pixel-art icon-music"></span></div>
            <div>૮ ˶ ˆ ᴥ ˆ ˶ ა ¡adiós!</div>
        </div>
    </div>
    
    <a href="https://bonaisdemole.neocities.org" target="_blank">
        <img src="../corner_gif.gif" class="corner-gif" alt="cute corner anim">
    </a>
    <a href="https://bonaisdemole.neocities.org" target="_blank">
        <img src="../rofa_cat.gif" class="corner-gif-right" alt="cute cat anim">
    </a>
    <img src="../jellyfish.png" id="floatingJellyfish" class="floating-jellyfish" alt="medusa flotante" draggable="false" title="¡Arrástrame o pícame!">

    <audio id="bgMusic" src="../bg_music.mp3" loop preload="auto"></audio>
    
    <script>
        const audio = document.getElementById('bgMusic');
        const btn = document.getElementById('musicBtn');

        function updateMusicBtn(playing) {{
            if (!btn) return;
            btn.innerHTML = playing ? '⏸ música <span class="pixel-art icon-music"></span>' : '▶ música <span class="pixel-art icon-music"></span>';
        }}

        function playMusic() {{
            if (!audio.paused) return;
            audio.play().then(() => {{
                updateMusicBtn(true);
                localStorage.setItem('dof_bgm_playing', 'true');
            }}).catch(() => {{
                updateMusicBtn(false);
                const onFirstClick = () => {{
                    document.removeEventListener('click', onFirstClick);
                    if (localStorage.getItem('dof_bgm_playing') !== 'false') {{
                        audio.play().then(() => updateMusicBtn(true)).catch(() => {{}});
                    }}
                }};
                document.addEventListener('click', onFirstClick, {{ once: true }});
            }});
        }}

        function pauseMusic() {{
            audio.pause();
            updateMusicBtn(false);
            localStorage.setItem('dof_bgm_playing', 'false');
        }}

        function toggleMusic() {{
            if (audio.paused) {{
                playMusic();
            }} else {{
                pauseMusic();
            }}
        }}

        document.addEventListener('DOMContentLoaded', () => {{
            const shouldPlay = localStorage.getItem('dof_bgm_playing');
            if (shouldPlay !== 'false') {{
                playMusic();
            }} else {{
                updateMusicBtn(false);
            }}
        }});
        
        document.addEventListener('mousemove', function(e) {{
            if (Math.random() > 0.15) return;
            const bubble = document.createElement('div');
            bubble.className = 'cursor-bubble';
            bubble.style.left = e.pageX + 'px';
            bubble.style.top = e.pageY + 'px';
            const size = Math.random() * 8 + 4; 
            bubble.style.width = size + 'px';
            bubble.style.height = size + 'px';
            document.body.appendChild(bubble);
            setTimeout(() => bubble.remove(), 800);
        }});

{JS_MEDUSA_INTERACTIVA}
    
        
        let fishImg = new Image();
        fishImg.src = '../../blue-fish.webp'; 

        let canvas, ctx;
        let gameLoop;
        let isGameOver = false;
        let frames = 0;
        let score = 0;

        let bird = {{
            x: 50, y: 150, width: 51, height: 36,
            gravity: 0.20, jump: 4.0, velocity: 0,
            draw: function() {{
                ctx.drawImage(fishImg, this.x, this.y, this.width, this.height);
            }},
            update: function() {{
                this.velocity += this.gravity;
                this.y += this.velocity;
                
                if(this.y + this.height >= canvas.height) {{
                    this.y = canvas.height - this.height;
                    isGameOver = true;
                }}
                if(this.y <= 0) {{
                    this.y = 0;
                    this.velocity = 0;
                }}
            }},
            flap: function() {{
                this.velocity = -this.jump;
            }}
        }};

        let pipes = {{
            position: [],
            width: 40,
            gap: 130, 
            dx: 2,
            draw: function() {{
                for(let i=0; i<this.position.length; i++) {{
                    let p = this.position[i];
                    let topYPos = p.y;
                    let bottomYPos = p.y + this.gap;
                    
                    ctx.fillStyle = "#a8e67a";
                    ctx.strokeStyle = "#72c43a";
                    ctx.lineWidth = 4;
                    
                    ctx.fillRect(p.x, 0, this.width, topYPos);
                    ctx.strokeRect(p.x, 0, this.width, topYPos);
                    
                    ctx.fillRect(p.x, bottomYPos, this.width, canvas.height - bottomYPos);
                    ctx.strokeRect(p.x, bottomYPos, this.width, canvas.height - bottomYPos);
                }}
            }},
            update: function() {{
                if(frames % 100 == 0) {{
                    this.position.push({{
                        x: canvas.width,
                        y: Math.random() * (canvas.height - this.gap - 40) + 20
                    }});
                }}
                for(let i=0; i<this.position.length; i++) {{
                    let p = this.position[i];
                    p.x -= this.dx;
                    
                    if(p.x + this.width <= 0) {{
                        this.position.shift();
                        score++;
                        i--;
                        continue;
                    }}
                    
                    if(bird.x + bird.width > p.x && bird.x < p.x + this.width) {{
                        if(bird.y < p.y || bird.y + bird.height > p.y + this.gap) {{
                            isGameOver = true;
                        }}
                    }}
                }}
            }}
        }};

        function initFlappy() {{
            canvas = document.getElementById('flappyCanvas');
            ctx = canvas.getContext('2d');
            ctx.lineWidth = 2;
            ctx.strokeStyle = "#543847";
        }}

        function openFlappy() {{
            document.getElementById('flappyModal').style.display = 'block';
            if(!canvas) initFlappy();
        }}

        function closeFlappy() {{
            document.getElementById('flappyModal').style.display = 'none';
            if (gameLoop) cancelAnimationFrame(gameLoop);
            document.getElementById('flappyStart').style.display = 'block';
            document.getElementById('flappyGameOver').style.display = 'none';
        }}

        function startFlappy() {{
            document.getElementById('flappyStart').style.display = 'none';
            document.getElementById('flappyGameOver').style.display = 'none';
            
            bird.y = 150;
            bird.velocity = 0;
            pipes.position = [];
            score = 0;
            frames = 0;
            isGameOver = false;
            
            loop();
        }}

        function loop() {{
            if(isGameOver) {{
                document.getElementById('flappyGameOver').style.display = 'block';
                document.getElementById('flappyScore').innerText = "Score: " + score;
                return;
            }}
            
            ctx.fillStyle = "#bae4f5";
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            
            bird.draw();
            bird.update();
            
            pipes.draw();
            pipes.update();
            
            ctx.fillStyle = "white";
            ctx.font = "30px 'VT323', monospace";
            ctx.fillText(score, canvas.width/2 - 10, 40);
            ctx.strokeText(score, canvas.width/2 - 10, 40);
            
            frames++;
            gameLoop = requestAnimationFrame(loop);
        }}

        document.addEventListener('keydown', function(e) {{
            if((e.code === 'Space' || e.key === ' ') && document.getElementById('flappyModal').style.display !== 'none') {{
                e.preventDefault(); 
                if(!isGameOver && document.getElementById('flappyStart').style.display === 'none') {{
                    bird.flap();
                }} else if (document.getElementById('flappyStart').style.display !== 'none') {{
                    startFlappy();
                }} else if (isGameOver) {{
                    startFlappy();
                }}
            }}
        }}, {{passive: false}});

    </script>

    <!-- Flappy Bird Modal -->
    <div id="flappyModal" style="display:none; position:fixed; top:50%; left:50%; transform:translate(-50%, -50%); width: 400px; height: 500px; background:#ece9d8; border: 2px solid #0055ea; border-radius: 8px 8px 0 0; z-index: 1000; box-shadow: 2px 2px 10px rgba(0,0,0,0.5);">
        <div class="title-bar" style="cursor: move;">
            <div class="title-bar-text">Flappy Fish - Esperando publicación...</div>
            <div class="title-bar-controls">
                <button class="btn-win btn-close" onclick="closeFlappy()">X</button>
            </div>
        </div>
        <div style="padding: 10px; height: calc(100% - 30px); box-sizing: border-box;">
            <div style="border: 2px inset #fff; width: 100%; height: 100%; background: #71c5cf; position: relative; overflow: hidden;" id="gameArea">
                <canvas id="flappyCanvas" width="376" height="446" onmousedown="if(!isGameOver && document.getElementById('flappyStart').style.display == 'none') bird.flap();" ontouchstart="if(!isGameOver && document.getElementById('flappyStart').style.display == 'none') {{ bird.flap(); event.preventDefault(); }}"></canvas>
                
                <div id="flappyStart" style="position:absolute; top:50%; left:50%; transform:translate(-50%, -50%); text-align:center; font-family:'VT323',monospace; font-size:24px; color:white; text-shadow:2px 2px 0 #000; cursor:pointer;" onclick="startFlappy()" ontouchstart="startFlappy()">
                    CLICK PARA JUGAR<br><span style="font-size:16px;">(Presiona ESPACIO o TOCA para saltar)</span>
                </div>
                
                <div id="flappyGameOver" style="display:none; position:absolute; top:50%; left:50%; transform:translate(-50%, -50%); text-align:center; font-family:'VT323',monospace; font-size:32px; color:#ff4444; text-shadow:2px 2px 0 #000; cursor:pointer;" onclick="startFlappy()" ontouchstart="startFlappy()">
                    ¡PERDISTE!<br><span style="font-size:20px; color:white;">Click para reintentar</span><br><span style="font-size:18px; color:gold;" id="flappyScore">Score: 0</span>
                </div>
            </div>
        </div>
    </div>

</body>
</html>"""
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(html)
    logger.info(f"Resumen guardado en carpeta mensual: {mes_key}/Resumen_DOF_{fecha_corta}.html")
    if actualizar_dash:
        actualizar_dashboard(resumenes_dir)

def main():
    parser = argparse.ArgumentParser(description="Monitor DOF para Estudiantes de Derecho")
    parser.add_argument("--fecha", help="Fecha objetivo YYYY-MM-DD (por defecto: hoy hora México)")
    parser.add_argument("--regenerar", action="store_true", help="Reemplazar el reporte de esa fecha sin fusionar con el anterior")
    args = parser.parse_args()

    fecha_dt = datetime.strptime(args.fecha, "%Y-%m-%d") if args.fecha else ahora_mexico()
    fecha_corta = fecha_dt.strftime('%Y-%m-%d')
    fecha_larga = f"{fecha_dt.day} de {MESES_NOMBRES[fecha_dt.month].lower()} de {fecha_dt.year}"

    logger.info(f"=== INICIANDO MONITOREO DOF + POE (ESTUDIANTES) | Fecha objetivo: {fecha_corta} ===")
    config_path = os.path.join(BASE_DIR, 'dof-estudiantes-config.json')
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"No se encontró el archivo de configuración: {config_path}")
    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)

    resumenes_dir = os.path.join(BASE_DIR, "Resumenes_Semanales")
    os.makedirs(resumenes_dir, exist_ok=True)

    pubs_dof = fetch_dof_portada(fecha_objetivo=fecha_dt)
    pubs_qroo = fetch_periodico_qroo(resumenes_dir, fecha_objetivo=fecha_dt)

    if not pubs_dof and not pubs_qroo:
        logger.info("No se encontraron publicaciones en el DOF ni en el POE para la fecha consultada.")
        return

    pubs_dof_filtradas = pre_filtro_regex(pubs_dof, config) if pubs_dof else []
    sobrevivientes_dof = primer_filtro_ia(pubs_dof_filtradas, config, "DOF Federal") if pubs_dof_filtradas else []
    sobrevivientes_qroo = primer_filtro_ia(pubs_qroo, config, "POE Q.Roo") if pubs_qroo else []
    sobrevivientes = sobrevivientes_dof + sobrevivientes_qroo

    if not sobrevivientes:
        _guardar_poe_procesados(resumenes_dir, [p['poe_key'] for p in pubs_qroo if p.get('poe_key')])
        guardar_resumen_estudiante(config, [], fecha_corta=fecha_corta, fecha_larga=fecha_larga, regenerar=args.regenerar)
        logger.info("=== PROCESO FINALIZADO (SIN PUBLICACIONES RELEVANTES) ===")
        return

    analisis_final = analizar_profundo_uno_por_uno(sobrevivientes, config)
    poe_fallidos = {p.get('poe_key') for p in sobrevivientes if p.get('_error_ia') and p.get('poe_key')}
    poe_ok = [p['poe_key'] for p in pubs_qroo if p.get('poe_key') and p['poe_key'] not in poe_fallidos]
    if poe_ok:
        _guardar_poe_procesados(resumenes_dir, poe_ok)

    guardar_resumen_estudiante(config, analisis_final, fecha_corta=fecha_corta, fecha_larga=fecha_larga, regenerar=args.regenerar)
    logger.info("=== PROCESO FINALIZADO EXITOSAMENTE ===")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logger.exception(f"Error fatal durante el monitoreo del DOF: {e}")
        sys.exit(1)
