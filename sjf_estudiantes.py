import argparse
import csv
import glob
import hashlib
import importlib.util
import io
import json
import logging
import os
import re
import sys
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta
from html import escape as html_escape

import requests
from bs4 import BeautifulSoup
from google.genai import types

try:
    import pypdf
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False


# ==========================================
# 1. CONFIGURACIÓN, LOGGING Y HELPERS DOF
# ==========================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

logger = logging.getLogger("SJF_Estudiantes")
logger.setLevel(logging.INFO)
logger.handlers = []
_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
logger.addHandler(_sh)
_fh = logging.FileHandler(os.path.join(BASE_DIR, "sjf-estudiantes.log"), encoding="utf-8")
_fh.setFormatter(_fmt)
logger.addHandler(_fh)

_DOF_MODULE = None

_MESES_MAP = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4,
    "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
    "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}

MESES_NOMBRES = [
    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]

INSTANCIAS_OBLIGATORIAS_QROO = {
    "SCJN",
    "Pleno Regional Centro-Sur",
    "27° Circuito (Q.Roo)",
}

EXIT_SIN_ENTRADAS = 2


def _cargar_modulo_dof():
    """Carga perezosamente dof-estudiantes.py para reutilizar helpers y actualizar_dashboard."""
    global _DOF_MODULE
    if _DOF_MODULE is not None:
        return _DOF_MODULE
    dof_path = os.path.join(BASE_DIR, "dof-estudiantes.py")
    spec = importlib.util.spec_from_file_location("dof_estudiantes_mod", dof_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"No se pudo cargar {dof_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _DOF_MODULE = mod
    return mod


def _sin_acentos(texto):
    nfd = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


def _limpiar_espacios(texto):
    return " ".join((texto or "").replace("\xa0", " ").split())


def _normalizar_clave_col(nombre):
    return re.sub(r"[^a-z0-9]+", "", _sin_acentos(nombre or ""))


def _viernes_mas_reciente(fecha_dt):
    """Devuelve la fecha del viernes más reciente <= fecha_dt."""
    d = fecha_dt.date() if hasattr(fecha_dt, "date") else fecha_dt
    # weekday(): lunes=0 ... viernes=4, sábado=5, domingo=6
    dias_atras = (d.weekday() - 4) % 7
    return d - timedelta(days=dias_atras)


def _extraer_fecha_de_nombre(ruta):
    if not ruta:
        return None
    nombre = os.path.basename(ruta)
    m = re.search(r"(\d{4}-\d{2}-\d{2})", nombre)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{2})[-_](\d{2})[-_](\d{4})", nombre)
    if m2:
        dd, mm, yyyy = m2.groups()
        try:
            return datetime(int(yyyy), int(mm), int(dd)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def _extraer_fecha_publicacion_texto(texto):
    """Extrae fecha YYYY-MM-DD de la leyenda oficial 'Esta tesis se publicó el viernes DD de <mes> de YYYY'."""
    t_norm = _sin_acentos(texto or "")
    m = re.search(
        r"public[o]?\s+el\s+(?:viernes\s+)?(\d{1,2})\s+de\s+([a-z]+)\s+de\s+(\d{4})",
        t_norm,
    )
    if m:
        dia, mes_txt, anio = m.groups()
        mes_num = _MESES_MAP.get(mes_txt)
        if mes_num:
            try:
                return datetime(int(anio), mes_num, int(dia)).strftime("%Y-%m-%d")
            except ValueError:
                pass
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", t_norm)
    if m_iso:
        return m_iso.group(1)
    m_slash = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b", t_norm)
    if m_slash:
        dd, mm, yyyy = m_slash.groups()
        try:
            return datetime(int(yyyy), int(mm), int(dd)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def _es_jurisprudencia(tipo_raw, clave_tesis):
    t_norm = _sin_acentos(tipo_raw or "")
    if "jurisprudencia" in t_norm:
        return True
    if "aislada" in t_norm:
        return False
    clave = (clave_tesis or "").strip()
    if re.search(r"(?:/J\.|\bJ/)", clave, re.IGNORECASE):
        return True
    return False


def _construir_url_sjf(registro_digital):
    reg = re.sub(r"\D+", "", str(registro_digital or ""))
    if not reg:
        return "https://sjf2.scjn.gob.mx/"
    return f"https://sjf2.scjn.gob.mx/detalle/tesis/{reg}"


# ==========================================
# 2. PARSERS OFICIALES MULTI-FORMATO (PDF / CSV / ZIP / JSON)
# ==========================================
_CAMPO_RE = re.compile(
    r"^(Registro\s+digital|Instancia|[EÉ]poca|Materia\(s\)|Materia|Tesis|Fuente|Tipo|Localizaci[oó]n|Publicaci[oó]n)\s*:\s*(.*)$",
    re.IGNORECASE,
)

_SECCION_RE = re.compile(
    r"^(Hechos|Criterio\s+jur[ií]dico|Justificaci[oó]n)\s*:\s*(.*)$",
    re.IGNORECASE,
)

_PRECEDENTES_RE = re.compile(
    r"^(?:[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+(?:\s+[a-záéíóúñA-ZÁÉÍÓÚÑ]+){0,6}\s+)?(?:\d+/\d{4}|precedentes?\s*:)",
    re.IGNORECASE,
)

_LEYENDA_PUB_RE = re.compile(
    r"Esta\s+tesis\s+se\s+public[oó]\s+el\b.*$",
    re.IGNORECASE | re.DOTALL,
)


def _limpiar_rubro(texto):
    t = _limpiar_espacios(texto)
    return t.strip(" .;\t\n")


def _parsear_bloque_tesis(registro_digital, bloque, fecha_default=None):
    """Parsea un bloque individual de tesis oficial del SJF."""
    lineas_raw = [ln.strip() for ln in (bloque or "").splitlines()]
    # Quitar líneas de pie de página numéricas simples tipo "1" o "Página 2 de 10"
    lineas = []
    for ln in lineas_raw:
        if not ln:
            lineas.append("")
            continue
        if re.match(r"^(?:p[aá]gina\s+\d+(?:\s+de\s+\d+)?|\d{1,4})$", ln, re.IGNORECASE):
            continue
        lineas.append(ln)

    meta = {
        "instancia": "",
        "epoca": "",
        "materia": "",
        "clave_tesis": "",
        "fuente": "",
        "tipo": "",
    }
    campo_actual = None
    idx_cuerpo = 0

    for i, ln in enumerate(lineas):
        if not ln:
            if campo_actual and meta.get(campo_actual):
                campo_actual = None
            continue

        m_campo = _CAMPO_RE.match(ln)
        if m_campo:
            etiqueta = _sin_acentos(m_campo.group(1)).replace(" ", "")
            valor = m_campo.group(2).strip()
            if etiqueta == "registrodigital":
                campo_actual = None
                idx_cuerpo = i + 1
                continue
            elif etiqueta == "instancia":
                campo_actual = "instancia"
            elif etiqueta == "epoca":
                campo_actual = "epoca"
            elif etiqueta in ("materia(s)", "materia"):
                campo_actual = "materia"
            elif etiqueta == "tesis":
                campo_actual = "clave_tesis"
            elif etiqueta == "fuente":
                campo_actual = "fuente"
            elif etiqueta == "tipo":
                campo_actual = "tipo"
            else:
                campo_actual = None
            if campo_actual:
                meta[campo_actual] = f"{meta[campo_actual]} {valor}".strip() if meta[campo_actual] else valor
            idx_cuerpo = i + 1
            continue

        # Detectar si ya empezó el rubro o las secciones del cuerpo
        if _SECCION_RE.match(ln):
            idx_cuerpo = i
            break

        # Si veníamos acumulando un campo de metadata y la línea NO parece un rubro en mayúsculas
        if campo_actual:
            letras = [ch for ch in ln if ch.isalpha()]
            ratio_mayus = (sum(1 for ch in letras if ch.isupper()) / len(letras)) if letras else 0.0
            es_rubro_linea = len(letras) >= 12 and ratio_mayus >= 0.80 and not ln.endswith(",")
            if es_rubro_linea and any(meta[k] for k in ("tipo", "clave_tesis", "materia", "epoca")):
                idx_cuerpo = i
                break
            meta[campo_actual] = f"{meta[campo_actual]} {ln}".strip()
            idx_cuerpo = i + 1
            continue

        # Sin campo activo: cualquier texto no vacío inicia el rubro/cuerpo
        idx_cuerpo = i
        break

    cuerpo_lineas = lineas[idx_cuerpo:]
    cuerpo_texto = "\n".join(cuerpo_lineas).strip()

    # Extraer fecha de publicación y separar leyenda final
    fecha_pub = _extraer_fecha_publicacion_texto(cuerpo_texto) or fecha_default
    m_ley = _LEYENDA_PUB_RE.search(cuerpo_texto)
    precedentes_desde_leyenda = ""
    if m_ley:
        cuerpo_sin_leyenda = cuerpo_texto[: m_ley.start()].strip()
    else:
        cuerpo_sin_leyenda = cuerpo_texto

    # Separar secciones Hechos / Criterio jurídico / Justificación / Rubro
    rubro_partes = []
    hechos_partes = []
    criterio_partes = []
    justificacion_partes = []
    otros_partes = []
    precedentes_partes = []

    seccion = "rubro"
    for ln in cuerpo_sin_leyenda.splitlines():
        ln_clean = ln.strip()
        if not ln_clean:
            continue
        m_sec = _SECCION_RE.match(ln_clean)
        if m_sec:
            nombre_sec = _sin_acentos(m_sec.group(1)).replace(" ", "")
            resto = m_sec.group(2).strip()
            if nombre_sec == "hechos":
                seccion = "hechos"
                if resto:
                    hechos_partes.append(resto)
            elif nombre_sec == "criteriojuridico":
                seccion = "criterio"
                if resto:
                    criterio_partes.append(resto)
            elif nombre_sec == "justificacion":
                seccion = "justificacion"
                if resto:
                    justificacion_partes.append(resto)
            continue

        if seccion == "rubro":
            letras = [ch for ch in ln_clean if ch.isalpha()]
            ratio_mayus = (sum(1 for ch in letras if ch.isupper()) / len(letras)) if letras else 0.0
            if not rubro_partes or (len(letras) >= 3 and ratio_mayus >= 0.72) or (len(ln_clean) <= 40 and not ln_clean.endswith(".")):
                rubro_partes.append(ln_clean)
                if ln_clean.endswith(".") and len(rubro_partes) >= 1 and ratio_mayus < 0.72:
                    seccion = "otros"
            else:
                seccion = "otros"
                otros_partes.append(ln_clean)
        elif seccion == "hechos":
            hechos_partes.append(ln_clean)
        elif seccion == "criterio":
            criterio_partes.append(ln_clean)
        elif seccion == "justificacion":
            # Detectar inicio de precedentes tras una oración cerrada
            if (
                re.match(
                    r"^(?:PRIMERO|SEGUNDO|TERCERO|CUARTO|QUINTO|PRIMER|PLENO|Amparo|Contradicci[oó]n|Acci[oó]n|Controversia|Recurso|Queja|Revisi[oó]n|Impedimento|Precedentes?|Ponente|Secretari)",
                    ln_clean,
                    re.IGNORECASE,
                )
                and justificacion_partes
            ):
                if re.search(r"(?:\b\d+/\d{4}\b|precedentes?\s*:|ponente\s*:|unanimidad|mayor[ií]a)", ln_clean, re.IGNORECASE):
                    seccion = "precedentes"
                    precedentes_partes.append(ln_clean)
                    continue
            justificacion_partes.append(ln_clean)
        elif seccion == "precedentes":
            precedentes_partes.append(ln_clean)
        else:
            if re.search(r"(?:amparo\s+(?:directo|en\s+revisi[oó]n)|contradicci[oó]n\s+de|acci[oó]n\s+de\s+inconstitucionalidad|controversia\s+constitucional|precedentes?\s*:)", ln_clean, re.IGNORECASE):
                seccion = "precedentes"
                precedentes_partes.append(ln_clean)
            else:
                otros_partes.append(ln_clean)

    rubro = _limpiar_rubro(" ".join(rubro_partes))
    hechos = _limpiar_espacios(" ".join(hechos_partes))
    criterio = _limpiar_espacios(" ".join(criterio_partes))
    justificacion = _limpiar_espacios(" ".join(justificacion_partes))
    otros = _limpiar_espacios(" ".join(otros_partes))
    precedentes = _limpiar_espacios(" ".join(precedentes_partes)) or precedentes_desde_leyenda

    # Si el criterio no usaba formato Hechos/Criterio/Justificación, conservar el cuerpo en `texto`
    partes_texto = []
    if hechos:
        partes_texto.append(f"Hechos: {hechos}")
    if criterio:
        partes_texto.append(f"Criterio jurídico: {criterio}")
    if justificacion:
        partes_texto.append(f"Justificación: {justificacion}")
    if otros:
        partes_texto.append(otros)
    texto_final = "\n".join(partes_texto).strip() or _limpiar_espacios(cuerpo_sin_leyenda)

    tipo_criterio = "Jurisprudencia" if _es_jurisprudencia(meta["tipo"], meta["clave_tesis"]) else "Tesis Aislada"

    if not rubro and not texto_final:
        return None

    return {
        "registro_digital": str(registro_digital).strip(),
        "instancia": _limpiar_espacios(meta["instancia"]),
        "epoca": _limpiar_espacios(meta["epoca"]),
        "materia": _limpiar_espacios(meta["materia"]),
        "clave_tesis": _limpiar_espacios(meta["clave_tesis"]),
        "fuente": _limpiar_espacios(meta["fuente"]),
        "tipo_raw": _limpiar_espacios(meta["tipo"]),
        "tipo_criterio": tipo_criterio,
        "rubro": rubro,
        "hechos": hechos,
        "criterio_juridico": criterio,
        "justificacion": justificacion,
        "texto": texto_final,
        "precedentes": precedentes,
        "fecha_publicacion": fecha_pub or "",
        "url": _construir_url_sjf(registro_digital),
    }


def parsear_texto_sjf(texto_completo, fecha_default=None):
    """Divide una compilación semanal del SJF en registros estructurados."""
    if not texto_completo:
        return []
    texto = texto_completo.replace("\r\n", "\n").replace("\r", "\n")
    patron = re.compile(r"Registro\s+digital\s*:\s*(\d{5,8})", re.IGNORECASE)
    matches = list(patron.finditer(texto))
    if not matches:
        return []

    resultados = []
    vistos = set()
    for idx, m in enumerate(matches):
        reg = m.group(1).strip()
        inicio = m.end()
        fin = matches[idx + 1].start() if idx + 1 < len(matches) else len(texto)
        bloque = texto[inicio:fin]
        item = _parsear_bloque_tesis(reg, bloque, fecha_default=fecha_default)
        if item and item["registro_digital"] not in vistos:
            vistos.add(item["registro_digital"])
            resultados.append(item)
    return resultados


def leer_pdf_sjf(ruta_pdf):
    """Extrae texto de un PDF oficial de compilación semanal SJF y lo parsea."""
    if not os.path.exists(ruta_pdf):
        raise FileNotFoundError(f"No existe el PDF: {ruta_pdf}")
    fecha_default = _extraer_fecha_de_nombre(ruta_pdf)
    paginas = []
    if HAS_PYPDF:
        reader = pypdf.PdfReader(ruta_pdf)
        for page in reader.pages:
            paginas.append(page.extract_text() or "")
    elif HAS_PDFPLUMBER:
        with pdfplumber.open(ruta_pdf) as pdf:
            for page in pdf.pages:
                paginas.append(page.extract_text() or "")
    else:
        raise RuntimeError("Se requiere pypdf o pdfplumber para leer PDFs del SJF.")

    texto = "\n".join(paginas)
    if not texto.strip() and HAS_PDFPLUMBER:
        with pdfplumber.open(ruta_pdf) as pdf:
            texto = "\n".join((p.extract_text() or "") for p in pdf.pages)
    return parsear_texto_sjf(texto, fecha_default=fecha_default)


def _normalizar_item_tabla(row_dict, fecha_default=None):
    """Mapea un dict proveniente de CSV o JSON (Datos Abiertos SCJN) al esquema estándar."""
    norm = {_normalizar_clave_col(k): ("" if v is None else str(v).strip()) for k, v in row_dict.items()}

    def _pick(*candidatos):
        for c in candidatos:
            ck = _normalizar_clave_col(c)
            if norm.get(ck):
                return norm[ck]
        return ""

    reg = re.sub(r"\D+", "", _pick("registroDigital", "registro_digital", "Registro digital", "registro", "id", "ius"))
    if not reg:
        return None

    clave_tesis = _limpiar_espacios(_pick("tesis", "clave_tesis", "clave", "claveTesis"))
    tipo_raw = _limpiar_espacios(_pick("tipo", "tipoTesis", "tipo_tesis", "tipo_criterio", "tipoCriterio"))
    instancia = _limpiar_espacios(_pick("instancia", "organoEmisor", "organo", "tribunal"))
    epoca = _limpiar_espacios(_pick("epoca", "Epoca", "época"))
    materia = _limpiar_espacios(_pick("materia", "materias", "Materia(s)"))
    rubro = _limpiar_rubro(_pick("rubro", "titulo", "Rubro"))
    texto = _limpiar_espacios(_pick("texto", "Texto", "contenido", "cuerpo"))
    hechos = _limpiar_espacios(_pick("hechos", "Hechos"))
    criterio = _limpiar_espacios(_pick("criterio_juridico", "criterioJuridico", "criterio"))
    justificacion = _limpiar_espacios(_pick("justificacion", "Justificación"))
    precedentes = _limpiar_espacios(_pick("precedentes", "Precedentes", "ejecutoria"))
    fuente = _limpiar_espacios(_pick("fuente", "Fuente", "publicacion"))
    fecha_raw = _pick("fechaPublicacion", "fecha_publicacion", "fecha", "publicado")
    fecha_pub = _extraer_fecha_publicacion_texto(fecha_raw) or _extraer_fecha_publicacion_texto(texto) or fecha_default or ""
    url_raw = _pick("url", "link", "enlace")
    url = url_raw if url_raw.startswith("http") else _construir_url_sjf(reg)

    # Intentar extraer Hechos/Criterio/Justificación si vienen dentro de `texto`
    if texto and not (hechos or criterio or justificacion):
        m_h = re.search(r"Hechos\s*:\s*(.*?)(?=Criterio\s+jur[ií]dico\s*:|Justificaci[oó]n\s*:|$)", texto, re.IGNORECASE | re.DOTALL)
        m_c = re.search(r"Criterio\s+jur[ií]dico\s*:\s*(.*?)(?=Justificaci[oó]n\s*:|$)", texto, re.IGNORECASE | re.DOTALL)
        m_j = re.search(r"Justificaci[oó]n\s*:\s*(.*?)$", texto, re.IGNORECASE | re.DOTALL)
        if m_h:
            hechos = _limpiar_espacios(m_h.group(1))
        if m_c:
            criterio = _limpiar_espacios(m_c.group(1))
        if m_j:
            justificacion = _limpiar_espacios(m_j.group(1))

    tipo_criterio = "Jurisprudencia" if _es_jurisprudencia(tipo_raw, clave_tesis) else "Tesis Aislada"
    return {
        "registro_digital": reg,
        "instancia": instancia,
        "epoca": epoca,
        "materia": materia,
        "clave_tesis": clave_tesis,
        "fuente": fuente,
        "tipo_raw": tipo_raw,
        "tipo_criterio": tipo_criterio,
        "rubro": rubro,
        "hechos": hechos,
        "criterio_juridico": criterio,
        "justificacion": justificacion,
        "texto": texto,
        "precedentes": precedentes,
        "fecha_publicacion": fecha_pub,
        "url": url,
    }


def _parsear_csv_bytes(data_bytes, fecha_default=None):
    texto = None
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            texto = data_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if texto is None:
        return []
    reader = csv.DictReader(io.StringIO(texto))
    items = []
    vistos = set()
    for row in reader:
        it = _normalizar_item_tabla(row, fecha_default=fecha_default)
        if it and it["registro_digital"] not in vistos:
            vistos.add(it["registro_digital"])
            items.append(it)
    return items


def leer_csv_sjf(ruta_csv_o_zip):
    """Lee archivos .csv o .zip (Datos Abiertos SCJN con uno o más CSV dentro)."""
    if not os.path.exists(ruta_csv_o_zip):
        raise FileNotFoundError(f"No existe el archivo: {ruta_csv_o_zip}")
    fecha_default = _extraer_fecha_de_nombre(ruta_csv_o_zip)
    if ruta_csv_o_zip.lower().endswith(".zip"):
        items = []
        vistos = set()
        with zipfile.ZipFile(ruta_csv_o_zip, "r") as zf:
            for name in zf.namelist():
                if name.lower().endswith(".csv") and not os.path.basename(name).startswith("._"):
                    with zf.open(name) as f:
                        for it in _parsear_csv_bytes(f.read(), fecha_default=fecha_default):
                            if it["registro_digital"] not in vistos:
                                vistos.add(it["registro_digital"])
                                items.append(it)
        return items
    with open(ruta_csv_o_zip, "rb") as f:
        return _parsear_csv_bytes(f.read(), fecha_default=fecha_default)


def leer_json_sjf(ruta_json):
    """Lee un archivo JSON (lista de tesis o dict con clave tesis/items/data/records)."""
    if not os.path.exists(ruta_json):
        raise FileNotFoundError(f"No existe el archivo JSON: {ruta_json}")
    fecha_default = _extraer_fecha_de_nombre(ruta_json)
    with open(ruta_json, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    return _normalizar_json_sjf(data, fecha_default=fecha_default)


def _normalizar_json_sjf(data, fecha_default=None):
    if isinstance(data, dict):
        lista = []
        for k in ("tesis", "items", "data", "records", "resultados"):
            if isinstance(data.get(k), list):
                lista = data[k]
                break
        if not lista:
            lista = [data] if any(k in data for k in ("registroDigital", "registro_digital", "rubro")) else []
    elif isinstance(data, list):
        lista = data
    else:
        return []
    items = []
    vistos = set()
    for obj in lista:
        if not isinstance(obj, dict):
            continue
        it = _normalizar_item_tabla(obj, fecha_default=fecha_default)
        if it and it["registro_digital"] not in vistos:
            vistos.add(it["registro_digital"])
            items.append(it)
    return items


def cargar_archivo_sjf(ruta):
    ext = os.path.splitext(ruta)[1].lower()
    if ext == ".pdf":
        return leer_pdf_sjf(ruta)
    if ext in (".csv", ".zip"):
        return leer_csv_sjf(ruta)
    if ext == ".json":
        return leer_json_sjf(ruta)
    raise ValueError(f"Formato no soportado para entrada SJF: {ruta} (usa .pdf, .csv, .zip o .json)")


def cargar_feed_sjf(feed_url, fecha_default=None):
    """Descarga un feed abierto JSON/CSV opcional (sin WAF). Rechaza HTML/WAF con advertencia."""
    url = (feed_url or "").strip()
    if not url:
        return []
    try:
        r = requests.get(url, timeout=25, headers={"User-Agent": "DOF-Estudiantes-SJF/1.0"})
        r.raise_for_status()
        ct = (r.headers.get("Content-Type") or "").lower()
        body_head = (r.text or "")[:600].lower()
        if "text/html" in ct or "<html" in body_head or "_incapsula_resource" in body_head:
            logger.warning(f"[SJF Feed] La URL devolvió HTML/WAF en vez de JSON/CSV; se omite: {url}")
            return []
        if "json" in ct or (r.text or "").lstrip().startswith(("[", "{")):
            return _normalizar_json_sjf(r.json(), fecha_default=fecha_default)
        return _parsear_csv_bytes(r.content, fecha_default=fecha_default)
    except Exception as e:
        logger.warning(f"[SJF Feed] Error descargando feed opcional ({url}): {e}")
        return []


def _clave_archivo_procesado(ruta):
    st = os.stat(ruta)
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return f"{os.path.basename(ruta)}|{st.st_size}|{h.hexdigest()[:12]}"


def _cargar_registro_procesados(sjf_dir):
    path = os.path.join(sjf_dir, ".sjf_procesados.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _guardar_registro_procesados(sjf_dir, claves_dict):
    os.makedirs(sjf_dir, exist_ok=True)
    path = os.path.join(sjf_dir, ".sjf_procesados.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(claves_dict, f, indent=2, ensure_ascii=False)


def descubrir_entradas_pendientes(input_dir, sjf_dir, archivo_explicit=None, regenerar=False):
    """Encuentra archivos oficiales SJF pendientes por procesar."""
    if archivo_explicit:
        if not os.path.exists(archivo_explicit):
            raise FileNotFoundError(f"No se encontró el archivo indicado: {archivo_explicit}")
        return [archivo_explicit]

    if not os.path.isdir(input_dir):
        os.makedirs(input_dir, exist_ok=True)
        return []

    registro = {} if regenerar else _cargar_registro_procesados(sjf_dir)
    extensiones = (".pdf", ".csv", ".zip", ".json")
    candidatos = []
    for nombre in sorted(os.listdir(input_dir)):
        if nombre.startswith(".") or nombre.lower() == "readme.md":
            continue
        if os.path.splitext(nombre)[1].lower() not in extensiones:
            continue
        ruta = os.path.join(input_dir, nombre)
        if not os.path.isfile(ruta):
            continue
        clave = _clave_archivo_procesado(ruta)
        if regenerar or clave not in registro:
            candidatos.append(ruta)
    return candidatos


# ==========================================
# 3. GUARDARRAÍLES DETERMINISTAS DE COMPETENCIA Y OBLIGATORIEDAD (Q.ROO)
# ==========================================
def clasificar_competencia_sjf(tesis, config=None):
    """
    Determina instancia_corta, pasa_directo, obligatoriedad_qroo y nivel_alerta
    de forma 100% determinista para Quintana Roo (27° Circuito / Región Centro-Sur).
    """
    inst_norm = _sin_acentos(tesis.get("instancia", ""))
    clave = (tesis.get("clave_tesis", "") or "").strip()
    clave_norm = _sin_acentos(clave)
    texto_norm = _sin_acentos(
        " | ".join([
            tesis.get("instancia", ""),
            tesis.get("rubro", ""),
            tesis.get("precedentes", ""),
            tesis.get("texto", "")[:2000],
        ])
    )

    es_scjn = (
        "suprema corte" in inst_norm
        or "primera sala" in inst_norm
        or "segunda sala" in inst_norm
        or ("pleno" in inst_norm and "regional" not in inst_norm and "de circuito" not in inst_norm)
        or re.match(r"^(?:p\.?/?|1a\.?/?|2a\.?/?)(?:\s|j\.|$)", clave_norm) is not None
    )

    es_pleno_reg = (
        "pleno regional" in inst_norm
        or "plenos regionales" in inst_norm
        or re.match(r"^pr\.", clave_norm) is not None
    )

    es_centro_sur = (
        "region centro-sur" in inst_norm
        or "region centro sur" in inst_norm
        or ("pleno regional" in inst_norm and "centro-sur" in texto_norm)
        or re.search(r"(?:\.cs\.|\bcs\.|\bcs\b)", clave_norm) is not None
    )

    es_27_qroo = (
        "vigesimo septimo circuito" in texto_norm
        or "vigesimoseptimo circuito" in texto_norm
        or re.search(r"\b27o?\.?\s*circuito\b", texto_norm) is not None
        or "quintana roo" in texto_norm
        or "cancun" in texto_norm
        or "chetumal" in texto_norm
        or clave_norm.startswith("xxvii.")
    )

    if es_scjn:
        instancia_corta = "SCJN"
        pasa_directo = True
    elif es_pleno_reg and es_centro_sur:
        instancia_corta = "Pleno Regional Centro-Sur"
        pasa_directo = True
    elif es_27_qroo:
        instancia_corta = "27° Circuito (Q.Roo)"
        pasa_directo = True
    elif es_pleno_reg:
        instancia_corta = "Pleno Regional (Otra Región)"
        pasa_directo = False
    else:
        instancia_corta = "TCC (Otro Circuito)"
        pasa_directo = False

    tipo_criterio = tesis.get("tipo_criterio") or (
        "Jurisprudencia" if _es_jurisprudencia(tesis.get("tipo_raw", ""), clave) else "Tesis Aislada"
    )

    if tipo_criterio == "Jurisprudencia" and instancia_corta in INSTANCIAS_OBLIGATORIAS_QROO:
        obligatoriedad_qroo = "Obligatoria en Q.Roo"
    else:
        obligatoriedad_qroo = "Orientadora"

    if obligatoriedad_qroo == "Obligatoria en Q.Roo" or instancia_corta == "SCJN":
        nivel_alerta = "Alta"
    else:
        nivel_alerta = "Media"

    resultado = dict(tesis)
    resultado.update({
        "tipo_criterio": tipo_criterio,
        "instancia_corta": instancia_corta,
        "pasa_directo": pasa_directo,
        "obligatoriedad_qroo": obligatoriedad_qroo,
        "nivel_alerta": nivel_alerta,
    })
    return resultado


# ==========================================
# 4. PIPELINE IA EN 2 FASES (GEMINI)
# ==========================================
def filtrar_otros_circuitos_ia(candidatas, config):
    """Fase 1 IA: selecciona criterios nacionales relevantes de otros circuitos / Región Centro-Norte."""
    if not candidatas:
        return []
    dof = _cargar_modulo_dof()
    client = dof.obtener_gemini_client(config)
    model_name = config.get("ai_classifier", {}).get("gemini_model", "gemini-3.5-flash-lite")
    schema_ids = types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.INTEGER))

    aprobadas = []
    lote_tam = 40
    for inicio in range(0, len(candidatas), lote_tam):
        lote = candidatas[inicio : inicio + lote_tam]
        payload = [
            {
                "id": i,
                "registro_digital": t.get("registro_digital"),
                "tipo": t.get("tipo_criterio"),
                "instancia": t.get("instancia_corta") or t.get("instancia"),
                "materia": t.get("materia", ""),
                "rubro": t.get("rubro", "")[:400],
            }
            for i, t in enumerate(lote)
        ]
        prompt = f"""
Eres un profesor universitario de Derecho filtrando criterios del Semanario Judicial de la Federación (SJF) de México para ESTUDIANTES DE DERECHO EN QUINTANA ROO.
Estos criterios provienen de otros circuitos o de la Región Centro-Norte (no obligatorios en Q.Roo).

SELECCIONA SOLO los criterios con ALTO VALOR FORMATIVO NACIONAL en:
- Derecho Constitucional, Amparo o Derechos Humanos
- Derecho Procesal Federal, Fiscal Federal, Laboral Federal, Mercantil, Penal o Civil sobre leyes federales/nacionales (CNPP, Ley de Amparo, LFT, CFF, Código de Comercio, CNPCyF, Constitución)
- Temas doctrinales o prácticos relevantes para litigio y estudio en todo México.

DESCARTA:
- Criterios que interpreten exclusivamente leyes locales, códigos estatales o reglamentos municipales de otros estados distintos a Quintana Roo.
- Cuestiones meramente burocráticas o muy específicas sin impacto formativo general.

Devuelve SOLO una lista JSON de enteros con los 'id' seleccionados (ej. [0, 3, 7]). Si ninguno aplica devuelve [].

CRITERIOS:
{json.dumps(payload, ensure_ascii=False)}
"""
        try:
            resp_text = dof.llamar_gemini_con_reintentos(
                client, model_name, prompt, config=config, response_schema=schema_ids
            )
            raw = dof._extraer_json_limpio(resp_text)
            if isinstance(raw, dict):
                raw = next((v for v in raw.values() if isinstance(v, list)), [])
            ids_ok = set()
            for el in raw if isinstance(raw, list) else []:
                try:
                    ids_ok.add(int(el["id"] if isinstance(el, dict) and "id" in el else el))
                except Exception:
                    pass
            seleccion = [t for i, t in enumerate(lote) if i in ids_ok]
            logger.info(f"[SJF Fase 1] Lote {inicio // lote_tam + 1}: {len(seleccion)}/{len(lote)} criterios nacionales relevantes.")
            aprobadas.extend(seleccion)
        except Exception as e:
            logger.error(f"[SJF Fase 1] Error filtrando lote de otros circuitos: {e}")
            raise
    return aprobadas


def _combinar_analisis_ia(base, ia_obj):
    """Combina el análisis legible de Gemini con los metadatos deterministas verificados."""
    materias = ia_obj.get("materias") or []
    if isinstance(materias, str):
        materias = [m.strip() for m in materias.split(",") if m.strip()]
    if not materias and base.get("materia"):
        materias = [m.strip() for m in re.split(r"[,;/]", base["materia"]) if m.strip()]

    puntos = ia_obj.get("puntos_clave") or []
    if isinstance(puntos, str):
        puntos = [puntos.strip()] if puntos.strip() else []
    puntos = [str(p).strip() for p in puntos if str(p).strip()][:5]

    return {
        "registro_digital": str(base["registro_digital"]),
        "clave_tesis": base.get("clave_tesis", ""),
        "tipo_criterio": base.get("tipo_criterio", "Tesis Aislada"),
        "instancia": base.get("instancia", ""),
        "instancia_corta": base.get("instancia_corta", "TCC (Otro Circuito)"),
        "obligatoriedad_qroo": base.get("obligatoriedad_qroo", "Orientadora"),
        "nivel_alerta": base.get("nivel_alerta", "Media"),
        "epoca": base.get("epoca", ""),
        "fecha_publicacion": base.get("fecha_publicacion", ""),
        "rubro_oficial": base.get("rubro", ""),
        "url": base.get("url") or _construir_url_sjf(base["registro_digital"]),
        "titulo_claro": _limpiar_espacios(str(ia_obj.get("titulo_claro") or base.get("rubro", "")[:140])),
        "de_que_trata": _limpiar_espacios(str(ia_obj.get("de_que_trata") or "")),
        "hechos_resumen": _limpiar_espacios(str(ia_obj.get("hechos_resumen") or "")),
        "criterio_practico": _limpiar_espacios(str(ia_obj.get("criterio_practico") or "")),
        "materias": materias or ["General"],
        "puntos_clave": puntos,
    }


def _llamar_fase2_lote(dof, client, model_name, lote, config, schema_lote):
    payload = [
        {
            "registro_digital": t["registro_digital"],
            "clave_tesis": t.get("clave_tesis", ""),
            "tipo_criterio": t.get("tipo_criterio", ""),
            "instancia": t.get("instancia_corta") or t.get("instancia", ""),
            "materia_oficial": t.get("materia", ""),
            "rubro": t.get("rubro", ""),
            "hechos": (t.get("hechos") or "")[:1800],
            "criterio_juridico": (t.get("criterio_juridico") or "")[:2000],
            "justificacion": (t.get("justificacion") or "")[:2000],
            "texto": (t.get("texto") or "")[:3500],
        }
        for t in lote
    ]
    prompt = f"""
Eres un profesor de Derecho explicando criterios semanales del Semanario Judicial de la Federación (SJF) a ESTUDIANTES DE DERECHO EN QUINTANA ROO.
Para CADA criterio recibido, genera un resumen claro, riguroso y didáctico en español mexicano (sin inventar datos ni alterar el registro_digital).

CAMPOS REQUERIDOS POR CADA CRITERIO:
- registro_digital: exactamente el mismo número recibido.
- titulo_claro: 1 línea comprensible para estudiante (qué decidió el tribunal).
- de_que_trata: 2 a 3 líneas explicando el problema jurídico y la solución adoptada.
- hechos_resumen: 1 línea con el caso concreto que originó el criterio (si no hay hechos explícitos, resume el supuesto planteado).
- criterio_practico: 1 a 2 líneas sobre cómo impacta en litigio, amparo o estudio.
- materias: lista corta de materias (ej. ["Constitucional", "Amparo"]).
- puntos_clave: 2 a 4 viñetas breves y concretas.

Devuelve SOLO el arreglo JSON exacto correspondiente a todos los criterios recibidos.

CRITERIOS:
{json.dumps(payload, ensure_ascii=False)}
"""
    resp_text = dof.llamar_gemini_con_reintentos(
        client, model_name, prompt, config=config, response_schema=schema_lote
    )
    raw = dof._extraer_json_limpio(resp_text)
    if isinstance(raw, dict):
        raw = next((v for v in raw.values() if isinstance(v, list)), [raw])
    if not isinstance(raw, list):
        raise ValueError("Respuesta JSON inesperada en Fase 2 SJF.")
    por_reg = {}
    for obj in raw:
        if isinstance(obj, dict) and obj.get("registro_digital"):
            reg = re.sub(r"\D+", "", str(obj["registro_digital"]))
            if reg:
                por_reg[reg] = obj
    return por_reg


def analizar_tesis_ia(tesis_seleccionadas, config):
    """Fase 2 IA en mini-lotes (batch_size_ia=5) con fallback automático 1-a-1."""
    if not tesis_seleccionadas:
        return []
    dof = _cargar_modulo_dof()
    client = dof.obtener_gemini_client(config)
    model_name = config.get("ai_classifier", {}).get("gemini_model", "gemini-3.5-flash-lite")
    batch_size = max(1, int(config.get("sjf_monitor", {}).get("batch_size_ia", 5)))

    schema_item = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "registro_digital": types.Schema(type=types.Type.STRING),
            "titulo_claro": types.Schema(type=types.Type.STRING),
            "de_que_trata": types.Schema(type=types.Type.STRING),
            "hechos_resumen": types.Schema(type=types.Type.STRING),
            "criterio_practico": types.Schema(type=types.Type.STRING),
            "materias": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
            "puntos_clave": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
        },
        required=[
            "registro_digital", "titulo_claro", "de_que_trata",
            "hechos_resumen", "criterio_practico", "materias", "puntos_clave",
        ],
    )
    schema_lote = types.Schema(type=types.Type.ARRAY, items=schema_item)

    resultados = []
    errores = 0
    logger.info(f"[SJF Fase 2] Analizando {len(tesis_seleccionadas)} criterios en lotes de {batch_size}...")

    for inicio in range(0, len(tesis_seleccionadas), batch_size):
        lote = tesis_seleccionadas[inicio : inicio + batch_size]
        por_reg = {}
        try:
            por_reg = _llamar_fase2_lote(dof, client, model_name, lote, config, schema_lote)
        except Exception as e:
            logger.warning(f"[SJF Fase 2] Lote {inicio // batch_size + 1} falló ({e}); reintentando 1-a-1...")

        for item in lote:
            reg = str(item["registro_digital"])
            if reg in por_reg:
                resultados.append(_combinar_analisis_ia(item, por_reg[reg]))
            else:
                # Fallback 1-a-1 para registros faltantes
                try:
                    single_map = _llamar_fase2_lote(dof, client, model_name, [item], config, schema_lote)
                    if reg in single_map:
                        resultados.append(_combinar_analisis_ia(item, single_map[reg]))
                    elif single_map:
                        resultados.append(_combinar_analisis_ia(item, next(iter(single_map.values()))))
                    else:
                        raise RuntimeError(f"Gemini no devolvió análisis para registro {reg}")
                except Exception as e2:
                    errores += 1
                    logger.error(f"[SJF Fase 2] Error definitivo en registro {reg}: {e2}")
            time.sleep(0.5)

    if len(resultados) == 0 and errores > 0:
        raise RuntimeError(
            f"[SJF Fase 2] Fallaron {errores} de {len(tesis_seleccionadas)} análisis en Gemini; se aborta para no guardar reporte vacío."
        )
    return resultados


# ==========================================
# 5. GENERADOR DE REPORTE SEMANAL HTML (LAVANDA / TURQUESA)
# ==========================================
JS_FILTROS_SJF = """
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


def _extraer_criterios_existentes_sjf(file_path):
    """Lee criterios guardados previamente desde el bloque JSON embebido en el HTML."""
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
        tag = soup.find("script", id="sjf-report-data")
        if tag and tag.string:
            data = json.loads(tag.string)
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"No se pudieron leer criterios previos de {file_path}: {e}")
    return []


def _orden_criterio(item):
    es_juris = 0 if item.get("tipo_criterio") == "Jurisprudencia" else 1
    es_oblig = 0 if item.get("obligatoriedad_qroo") == "Obligatoria en Q.Roo" else 1
    prioridad_inst = {
        "SCJN": 0,
        "Pleno Regional Centro-Sur": 1,
        "27° Circuito (Q.Roo)": 2,
        "Pleno Regional (Otra Región)": 3,
        "TCC (Otro Circuito)": 4,
    }.get(item.get("instancia_corta", ""), 5)
    return (es_oblig, es_juris, prioridad_inst, str(item.get("registro_digital", "")))


def guardar_resumen_sjf(config, criterios, fecha_corta=None, fecha_larga=None, regenerar=False, actualizar_dash=True, resumenes_dir=None):
    """Genera el reporte semanal HTML de Jurisprudencias y Tesis en Resumenes_Semanales/SJF/YYYY-MM/."""
    dof = _cargar_modulo_dof()
    hoy_mx = dof.ahora_mexico()
    if not fecha_corta:
        fecha_corta = _viernes_mas_reciente(hoy_mx).strftime("%Y-%m-%d")
    if not fecha_larga:
        dt = datetime.strptime(fecha_corta, "%Y-%m-%d")
        fecha_larga = f"Viernes {dt.day} de {MESES_NOMBRES[dt.month].lower()} de {dt.year}"

    if resumenes_dir is None:
        resumenes_dir = os.path.join(BASE_DIR, "Resumenes_Semanales")
    sjf_root = os.path.join(resumenes_dir, "SJF")
    mes_key = fecha_corta[:7] if len(fecha_corta) >= 7 else hoy_mx.strftime("%Y-%m")
    mes_dir = os.path.join(sjf_root, mes_key)
    os.makedirs(mes_dir, exist_ok=True)
    file_path = os.path.join(mes_dir, f"Resumen_SJF_{fecha_corta}.html")

    criterios_final = list(criterios or [])
    if not regenerar and os.path.exists(file_path):
        previos = _extraer_criterios_existentes_sjf(file_path)
        if previos:
            if not criterios_final:
                logger.warning(f"Se omitió sobrescribir {mes_key}/Resumen_SJF_{fecha_corta}.html porque ya contenía {len(previos)} criterios.")
                if actualizar_dash:
                    dof.actualizar_dashboard(resumenes_dir)
                return file_path
            regs_nuevos = {str(c.get("registro_digital")) for c in criterios_final}
            agregados = 0
            for prev in previos:
                if str(prev.get("registro_digital")) not in regs_nuevos:
                    criterios_final.append(prev)
                    agregados += 1
            if agregados:
                logger.info(f"[SJF] Se conservaron {agregados} criterios previos del mismo viernes ({fecha_corta}).")

    criterios_final.sort(key=_orden_criterio)

    n_juris = sum(1 for c in criterios_final if c.get("tipo_criterio") == "Jurisprudencia")
    n_aisladas = len(criterios_final) - n_juris
    n_obligatorias = sum(1 for c in criterios_final if c.get("obligatoriedad_qroo") == "Obligatoria en Q.Roo")
    n_total = len(criterios_final)

    if not criterios_final:
        tarjetas_html = (
            '<div class="empty-sjf">No se encontraron jurisprudencias ni tesis aplicables '
            'en esta compilación semanal.</div>'
        )
    else:
        partes = []
        for c in criterios_final:
            reg = html_escape(str(c.get("registro_digital", "")), quote=True)
            clave = html_escape(str(c.get("clave_tesis", "")), quote=True)
            tipo = str(c.get("tipo_criterio", "Tesis Aislada"))
            inst_corta = str(c.get("instancia_corta", "TCC (Otro Circuito)"))
            oblig = str(c.get("obligatoriedad_qroo", "Orientadora"))
            es_juris = tipo == "Jurisprudencia"
            es_oblig = oblig == "Obligatoria en Q.Roo"

            badge_tipo_cls = "sjf-badge-juris" if es_juris else "sjf-badge-aislada"
            badge_tipo_txt = "JURISPRUDENCIA" if es_juris else "TESIS AISLADA"
            badge_oblig_html = (
                '<span class="acc-badge sjf-badge-obligatoria">★ Obligatoria en Q.Roo</span>'
                if es_oblig
                else '<span class="acc-badge sjf-badge-orientadora">Orientadora</span>'
            )
            accent = "#db2777" if es_juris else "#0055ea"
            bg = "#fff0f7" if es_juris else "#f0f8ff"
            dot_cls = "pink" if es_juris else "cyan"

            materias_lista = c.get("materias") or []
            if isinstance(materias_lista, str):
                materias_lista = [m.strip() for m in materias_lista.split(",") if m.strip()]
            materias_txt = html_escape(", ".join(str(m) for m in materias_lista), quote=True)
            materias_data = html_escape("|".join(str(m) for m in materias_lista), quote=True)

            titulo = html_escape(str(c.get("titulo_claro") or c.get("rubro_oficial") or ""), quote=True)
            de_que_trata = html_escape(str(c.get("de_que_trata") or ""), quote=True)
            hechos_res = html_escape(str(c.get("hechos_resumen") or ""), quote=True)
            practico = html_escape(str(c.get("criterio_practico") or ""), quote=True)
            rubro_oficial = html_escape(str(c.get("rubro_oficial") or ""), quote=True)
            inst_oficial = html_escape(str(c.get("instancia") or inst_corta), quote=True)
            epoca = html_escape(str(c.get("epoca") or ""), quote=True)
            url_segura = str(c.get("url") or _construir_url_sjf(c.get("registro_digital")))
            if not url_segura.startswith(("https://", "http://")):
                url_segura = _construir_url_sjf(c.get("registro_digital"))
            url_esc = html_escape(url_segura, quote=True)

            puntos_html = "".join(
                f"<li>{html_escape(str(p), quote=True)}</li>" for p in (c.get("puntos_clave") or [])
            )

            search_raw = " ".join([
                str(c.get("registro_digital", "")),
                str(c.get("clave_tesis", "")),
                str(c.get("titulo_claro", "")),
                str(c.get("rubro_oficial", "")),
                str(c.get("de_que_trata", "")),
                str(c.get("instancia_corta", "")),
                " ".join(str(m) for m in materias_lista),
            ])
            search_attr = html_escape(search_raw.lower(), quote=True)

            clave_html = f'<span class="acc-badge sjf-badge-clave">{clave}</span>' if clave else ""
            hechos_html = (
                f'<p class="sjf-detail-line"><strong>Caso / Hechos:</strong> {hechos_res}</p>'
                if hechos_res else ""
            )
            practico_html = (
                f'<p class="sjf-detail-line"><strong>Aplicación práctica:</strong> {practico}</p>'
                if practico else ""
            )
            puntos_block = f"<ul>{puntos_html}</ul>" if puntos_html else ""
            rubro_block = (
                f'<div class="sjf-rubro-box"><strong>Rubro oficial:</strong> {rubro_oficial}</div>'
                if rubro_oficial else ""
            )

            partes.append(f"""
            <details class="accordion sjf-card" style="background: {bg};"
                data-tipo="{html_escape(tipo.lower(), quote=True)}"
                data-instancia="{html_escape(inst_corta.lower(), quote=True)}"
                data-obligatoria="{html_escape(oblig.lower(), quote=True)}"
                data-materias="{materias_data}"
                data-search="{search_attr}">
              <summary>
                <div class="acc-header">
                    <div class="pixel-circle {dot_cls}"></div>
                    <div class="acc-title-area">
                        <span class="acc-badge {badge_tipo_cls}">{badge_tipo_txt}</span>
                        {badge_oblig_html}
                        <span class="acc-badge sjf-badge-inst">{html_escape(inst_corta, quote=True)}</span>
                        {clave_html}
                        <span class="acc-badge sjf-badge-reg">Reg. {reg}</span>
                        <strong class="acc-title" style="color: {accent}; display: block; margin-top: 4px;">{titulo}</strong>
                    </div>
                </div>
              </summary>
              <div class="acc-body" style="border-left: 2px dashed {accent}; font-family: 'VT323', monospace; font-size: 18px;">
                <div class="acc-meta">
                    <span><strong>Instancia:</strong> {inst_oficial}</span><br>
                    <span><strong>Materias:</strong> {materias_txt}</span>{f' &nbsp;|&nbsp; <span><strong>Época:</strong> {epoca}</span>' if epoca else ''}
                </div>
                <p class="acc-summary"><strong>¿De qué trata?</strong> {de_que_trata}</p>
                {hechos_html}
                {practico_html}
                {puntos_block}
                {rubro_block}
                <a href="{url_esc}" target="_blank" rel="noopener noreferrer" class="xp-button" style="display:inline-block; margin-top:10px; text-decoration:none; font-family:'VT323', monospace; font-size: 16px;">Ver ficha oficial en el SJF →</a>
              </div>
            </details>
            """)
        tarjetas_html = "\n".join(partes)

    json_embed = json.dumps(criterios_final, ensure_ascii=False).replace("</", "<\\/")

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>SJF Jurisprudencias y Tesis — {fecha_corta}</title>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=VT323&display=swap');
        * {{ margin: 0; padding: 0; box-sizing: border-box; cursor: url('../../cursor/roundynormal.cur'), auto !important; }}
        a, button, summary, select, .acc-title, .back-link, .btn-win, .xp-button {{ cursor: url('../../cursor/roundyhand.cur'), pointer !important; }}
        input {{ cursor: text !important; }}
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
        .window-frame {{
            width: 880px;
            max-width: 100%;
            background: #ece9d8;
            border: 2px solid #ff69b4;
            border-radius: 8px 8px 0 0;
            box-shadow: 2px 2px 12px rgba(219, 39, 119, 0.4);
            overflow: hidden;
            display: flex;
            flex-direction: column;
        }}
        .title-bar {{
            background: linear-gradient(180deg, #f472b6 0%, #ffb2e2 10%, #ff8fd4 45%, #f472b6 88%, #ec4899 100%);
            padding: 4px 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid #b3006b;
        }}
        .title-bar-text {{ color: #fff; font-family: 'VT323', monospace; font-size: 24px; text-shadow: 1px 1px #b3006b; }}
        .btn-win {{
            width: 24px; height: 24px; border: 1px solid #fff; border-radius: 4px; color: #fff; font-weight: bold;
            background: linear-gradient(180deg, #e3685e, #c33a30); display: flex; align-items: center; justify-content: center;
        }}
        .content-area {{ background: #fff; padding: 20px; flex: 1; position: relative; }}
        .back-link {{ display: inline-block; margin-bottom: 16px; color: #db2777; text-decoration: underline; font-family: 'VT323', monospace; font-size: 22px; }}
        .page-header {{
            background: linear-gradient(180deg, #fff5fa 0%, #f0f8ff 100%);
            border: 3px solid #7baaff;
            border-radius: 15px;
            padding: 18px 20px;
            margin-bottom: 18px;
            text-align: center;
            box-shadow: 2px 2px 0px #5a8bdc;
        }}
        .page-header h1 {{ font-family: 'VT323', monospace; font-size: 36px; color: #b3006b; }}
        .page-header .date {{ font-size: 14px; color: #0055ea; font-weight: bold; margin-top: 4px; }}
        .stats-row {{ display: flex; justify-content: center; gap: 10px; margin-top: 12px; flex-wrap: wrap; }}
        .stat {{ padding: 4px 12px; border: 2px dotted #7baaff; border-radius: 10px; font-size: 12px; font-weight: bold; background: #fff; }}
        .stat.juris {{ color: #db2777; border-color: #ffb2e2; background: #fff5fa; }}
        .stat.aislada {{ color: #0055ea; border-color: #7baaff; background: #f0f8ff; }}
        .stat.oblig {{ color: #0f766e; background: #f0fdfa; border-color: #5eead4; }}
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
        .accordion {{
            margin-bottom: 14px;
            border: 2px solid #ffb2e2;
            border-radius: 8px;
            box-shadow: 2px 2px 0px #ff88d0;
            overflow: hidden;
        }}
        .accordion summary {{ padding: 10px; list-style: none; outline: none; font-size: 14px; }}
        .accordion summary::-webkit-details-marker {{ display: none; }}
        .acc-header {{ display: flex; align-items: flex-start; gap: 10px; }}
        .acc-title-area {{ flex: 1; }}
        .pixel-circle {{
            width: 12px; height: 12px; margin-top: 4px;
            box-shadow: 2px 0 0 inset, -2px 0 0 inset, 0 -2px 0 inset, 0 2px 0 inset;
            border: 2px solid #000; display: inline-block; flex-shrink: 0;
        }}
        .pixel-circle.pink, .pixel-circle.purple {{ background: #ff69b4; }}
        .pixel-circle.cyan {{ background: #0055ea; }}
        .acc-badge {{ color: #fff; font-size: 10px; padding: 2px 6px; border-radius: 4px; font-weight: bold; display: inline-block; margin: 0 4px 4px 0; }}
        .sjf-badge-juris {{ background: #db2777; }}
        .sjf-badge-aislada {{ background: #0055ea; }}
        .sjf-badge-obligatoria {{ background: #0f766e; }}
        .sjf-badge-orientadora {{ background: #64748b; }}
        .sjf-badge-inst {{ background: #ec4899; }}
        .sjf-badge-clave {{ background: #52525b; }}
        .sjf-badge-reg {{ background: #5a8bdc; }}
        .acc-title {{ font-size: 13px; }}
        .acc-body {{ padding: 14px; margin: 0 10px 10px 30px; background: #fff; border: 1px solid #ffb2e2; font-size: 12px; }}
        .acc-meta {{ background: #fff5fa; padding: 8px; border: 1px dotted #7baaff; margin-bottom: 10px; color: #880e4f; }}
        .acc-summary {{ margin-bottom: 8px; font-weight: bold; color: #333; }}
        .sjf-detail-line {{ margin-bottom: 7px; color: #334155; }}
        .acc-body ul {{ padding-left: 20px; color: #374151; margin: 8px 0; }}
        .acc-body li {{ margin-bottom: 3px; }}
        .sjf-rubro-box {{
            margin-top: 8px;
            padding: 8px;
            background: #f8fafc;
            border-left: 3px solid #7baaff;
            font-size: 14px;
            color: #475569;
        }}
        .xp-button {{
            background: linear-gradient(180deg, #f4f5f5 0%, #dfdfdf 100%);
            border: 1px solid #707070;
            border-radius: 3px;
            padding: 4px 15px;
            font-family: 'VT323', monospace;
            font-size: 16px;
            color: #000;
            box-shadow: inset 1px 1px 1px #fff;
        }}
        .empty-sjf {{ text-align: center; padding: 28px; color: #b3006b; font-weight: bold; background: #fff5fa; border: 2px dashed #7baaff; border-radius: 10px; }}
        .footer-bar {{
            background: linear-gradient(180deg, #ff99d6 0%, #ff77c7 100%);
            padding: 8px 12px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-top: 2px solid #fff;
            color: #fff;
            font-family: 'VT323', monospace;
            font-size: 20px;
        }}
        .corner-gif {{ position: fixed; bottom: 5px; left: 5px; z-index: 1000; max-width: 140px; }}
        .corner-gif-right {{ position: fixed; bottom: 5px; right: 5px; z-index: 1000; max-width: 140px; }}
        .floating-jellyfish {{ position: fixed; top: 0; left: 0; width: 58px; image-rendering: pixelated; z-index: 9998; filter: drop-shadow(0 0 8px rgba(244, 114, 182, 0.65)); will-change: transform; }}
        @media (max-width: 768px) {{
            .window-frame {{ width: 100% !important; }}
            .content-area {{ padding: 12px !important; }}
            .acc-body {{ margin: 0 0 10px 8px !important; padding: 10px !important; }}
            .corner-gif, .corner-gif-right {{ display: none !important; }}
        }}
    </style>
</head>
<body>
    <div class="window-frame">
        <div class="title-bar">
            <div class="title-bar-text">⚖️ SJF Jurisprudencias y Tesis — {fecha_corta}</div>
            <button class="btn-win" onclick="window.location.href='../../index.html#sjf'">X</button>
        </div>
        <div class="content-area">
            <div class="sjf-report-root">
                <a href="../../index.html#sjf" class="back-link">← Regresar a Jurisprudencias y Tesis</a>
                <div class="page-header">
                    <h1>Jurisprudencias y Tesis (SJF)</h1>
                    <div class="date">{fecha_larga}</div>
                    <div style="font-family: 'VT323', monospace; font-size: 16px; color: #0055ea; margin-top: 4px;">
                        * Incluye SCJN, Pleno Regional Región Centro-Sur, 27° Circuito (Q.Roo) y criterios nacionales relevantes.
                    </div>
                    <div class="stats-row">
                        <div class="stat juris">⚖️ {n_juris} Jurisprudencias</div>
                        <div class="stat aislada">📄 {n_aisladas} Tesis Aisladas</div>
                        <div class="stat oblig">★ {n_obligatorias} Obligatorias en Q.Roo</div>
                        <div class="stat">Total: {n_total}</div>
                    </div>
                </div>

                <div class="sjf-filters-bar">
                    <div class="sjf-filter-row">
                        <strong style="font-size:11px; color:#b3006b;">Tipo:</strong>
                        <button type="button" class="sjf-filter-btn sjf-filter-tipo active" data-value="all">Todas</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-tipo" data-value="jurisprudencia">Jurisprudencias</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-tipo" data-value="tesis aislada">Tesis Aisladas</button>
                        <span class="sjf-filter-count">Mostrando {n_total} de {n_total} criterios</span>
                    </div>
                    <div class="sjf-filter-row">
                        <strong style="font-size:11px; color:#b3006b;">Alcance:</strong>
                        <button type="button" class="sjf-filter-btn sjf-filter-alcance active" data-value="all">Todas</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-alcance" data-value="obligatoria">Obligatorias Q.Roo</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-alcance" data-value="scjn">SCJN</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-alcance" data-value="qroo">Centro-Sur / 27° Cto.</button>
                        <button type="button" class="sjf-filter-btn sjf-filter-alcance" data-value="otros">Otros TCC</button>
                    </div>
                    <div class="sjf-filter-row">
                        <select class="sjf-filter-materia">
                            <option value="">Todas las materias</option>
                        </select>
                        <input type="text" class="sjf-search-input" placeholder="Buscar por palabra clave, rubro o Registro Digital...">
                    </div>
                </div>

                <div class="sjf-cards-list">
                    {tarjetas_html}
                </div>
                <script type="application/json" id="sjf-report-data">{json_embed}</script>
            </div>
        </div>
        <div class="footer-bar">
            <div style="cursor:pointer;" onclick="toggleMusic()" id="musicBtn">▶ música</div>
            <div>૮ ˶ ˆ ᴥ ˆ ˶ ა SJF Semanal</div>
        </div>
    </div>

    <img src="../../corner_gif.gif" class="corner-gif" alt="cute corner anim">
    <img src="../../rofa_cat.gif" class="corner-gif-right" alt="cute cat anim">
    <img src="../../jellyfish.png" id="floatingJellyfish" class="floating-jellyfish" alt="medusa flotante" draggable="false">
    <audio id="bgMusic" src="../../bg_music.mp3" loop preload="auto"></audio>

    <script>
        {JS_FILTROS_SJF}
        {dof.JS_MEDUSA_INTERACTIVA}
        document.addEventListener('DOMContentLoaded', () => initSjfReportFilters(document));
        const audio = document.getElementById('bgMusic');
        const btn = document.getElementById('musicBtn');
        function toggleMusic() {{
            if (!audio) return;
            if (audio.paused) {{ audio.play().then(() => {{ if (btn) btn.textContent = '⏸ música'; }}).catch(() => {{}}); }}
            else {{ audio.pause(); if (btn) btn.textContent = '▶ música'; }}
        }}
    </script>
</body>
</html>"""

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(html)
    logger.info(f"[SJF] Reporte guardado en: SJF/{mes_key}/Resumen_SJF_{fecha_corta}.html ({n_total} criterios)")

    if actualizar_dash:
        dof.actualizar_dashboard(resumenes_dir)
    return file_path


# ==========================================
# 5B. INGESTA AUTOMÁTICA — #ViernesdeTesis (API PÚBLICA BGBG)
# ==========================================
_BGBG_STOP_MARKERS = (
    "tesis publicadas",
    "suscribete",
    "consulta el",
    "comparte esta",
    "tienes dudas",
    "contacto",
    "descarga el",
)


def parsear_html_bgbg(html_content, fecha_post=None, post_url=""):
    """Extrae jurisprudencias y tesis aisladas del HTML de un post #ViernesdeTesis (bgbg.mx)."""
    if not html_content:
        return []
    soup = BeautifulSoup(html_content, "html.parser")
    fecha_pub = (fecha_post or "")[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha_pub):
        fecha_pub = ""

    elementos = soup.find_all(["h1", "h2", "h3", "h4", "p", "li"])
    reg_re = re.compile(
        r"^Registro\s+digital\s*:\s*(\d{5,8})(?:\s*[/|\-–—]\s*Tesis\s*:\s*(.+))?$",
        re.IGNORECASE,
    )

    items = []
    vistos = set()
    actual = None
    esperando_meta = False

    def _cerrar_actual():
        nonlocal actual
        if not actual:
            return
        reg = actual["registro_digital"]
        if reg not in vistos and (actual["rubro"] or actual["texto_partes"]):
            vistos.add(reg)
            texto_final = _limpiar_espacios(" ".join(actual["texto_partes"]))
            rubro_final = _limpiar_rubro(actual["rubro"]) or _limpiar_rubro(texto_final[:240])
            tipo_criterio = (
                "Jurisprudencia"
                if _es_jurisprudencia(actual["tipo_raw"], actual["clave_tesis"])
                else "Tesis Aislada"
            )
            items.append({
                "registro_digital": reg,
                "instancia": _limpiar_espacios(actual["instancia"]),
                "epoca": "Duodécima Época",
                "materia": "",
                "clave_tesis": _limpiar_espacios(actual["clave_tesis"]),
                "fuente": "BGBG #ViernesdeTesis / SJF",
                "tipo_raw": _limpiar_espacios(actual["tipo_raw"]),
                "tipo_criterio": tipo_criterio,
                "rubro": rubro_final,
                "hechos": "",
                "criterio_juridico": "",
                "justificacion": "",
                "texto": texto_final or rubro_final,
                "precedentes": post_url or "",
                "fecha_publicacion": fecha_pub,
                "url": _construir_url_sjf(reg),
                "_fuente_auto": "bgbg",
            })
        actual = None

    for el in elementos:
        txt = _limpiar_espacios(el.get_text(" ", strip=True))
        if not txt:
            continue

        m_reg = reg_re.match(txt)
        if m_reg:
            _cerrar_actual()
            actual = {
                "registro_digital": m_reg.group(1).strip(),
                "clave_tesis": (m_reg.group(2) or "").strip(),
                "tipo_raw": "",
                "instancia": "",
                "rubro": "",
                "texto_partes": [],
            }
            esperando_meta = True
            continue

        if actual is None:
            continue

        txt_norm = _sin_acentos(txt)
        if el.name in ("h2", "h3", "h4") and any(m in txt_norm for m in _BGBG_STOP_MARKERS):
            _cerrar_actual()
            esperando_meta = False
            continue
        if any(txt_norm.startswith(m) for m in _BGBG_STOP_MARKERS):
            _cerrar_actual()
            esperando_meta = False
            continue

        if esperando_meta:
            esperando_meta = False
            if re.match(r"^jurisprudencia\b", txt_norm):
                actual["tipo_raw"] = "Jurisprudencia"
                actual["instancia"] = re.sub(r"^Jurisprudencia\s*[:\-–—]?\s*", "", txt, flags=re.IGNORECASE).strip()
                continue
            if re.match(r"^(?:tesis\s+)?aislada\b", txt_norm):
                actual["tipo_raw"] = "Tesis Aislada"
                actual["instancia"] = re.sub(r"^(?:Tesis\s+)?Aislada\s*[:\-–—]?\s*", "", txt, flags=re.IGNORECASE).strip()
                continue

        if not actual["rubro"]:
            actual["rubro"] = txt
        else:
            actual["texto_partes"].append(txt)

    _cerrar_actual()
    return items


def fetch_viernes_de_tesis_bgbg(config, fecha_objetivo=None, mes_objetivo=None, dias_ventana=10, sjf_dir=None, regenerar=False):
    """Consulta la API pública de BGBG (#ViernesdeTesis) sin WAF para automatizar los viernes."""
    sjf_cfg = config.get("sjf_monitor", {})
    api_url = (sjf_cfg.get("bgbg_api_url") or "https://bgbg.mx/wp-json/wp/v2/posts").strip()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    params = {
        "search": "viernes de tesis",
        "per_page": 20,
    }
    logger.info(f"[SJF Auto] Consultando API pública BGBG: {api_url}")
    try:
        r = requests.get(api_url, params=params, headers=headers, timeout=25)
        r.raise_for_status()
        posts = r.json()
    except Exception as e:
        logger.warning(f"[SJF Auto] No se pudo consultar API pública BGBG: {e}")
        return []

    if not isinstance(posts, list):
        logger.warning("[SJF Auto] Respuesta inesperada de API BGBG (no es lista).")
        return []

    fecha_ref = None
    if fecha_objetivo:
        fecha_ref = datetime.strptime(fecha_objetivo, "%Y-%m-%d").date() if isinstance(fecha_objetivo, str) else fecha_objetivo
    hoy = _cargar_modulo_dof().ahora_mexico().date()

    resultados = []
    posts_procesados = 0
    for post in posts:
        if not isinstance(post, dict):
            continue
        titulo_html = (post.get("title") or {}).get("rendered", "")
        titulo_txt = BeautifulSoup(titulo_html, "html.parser").get_text(" ", strip=True)
        if "viernes de tesis" not in _sin_acentos(titulo_txt):
            continue

        fecha_post_str = (post.get("date") or "")[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha_post_str):
            continue
        fecha_post_dt = datetime.strptime(fecha_post_str, "%Y-%m-%d").date()

        if mes_objetivo:
            if not fecha_post_str.startswith(mes_objetivo):
                continue
        elif fecha_ref:
            if abs((fecha_post_dt - fecha_ref).days) > 3:
                continue
        else:
            if (hoy - fecha_post_dt).days > dias_ventana or fecha_post_dt > hoy + timedelta(days=1):
                continue
            if sjf_dir and not regenerar:
                rep_existente = os.path.join(sjf_dir, fecha_post_str[:7], f"Resumen_SJF_{fecha_post_str}.html")
                if os.path.exists(rep_existente):
                    logger.info(f"[SJF Auto] Viernes {fecha_post_str} ya tiene reporte; se omite.")
                    continue

        contenido_html = (post.get("content") or {}).get("rendered", "")
        post_url = post.get("link") or ""
        extraidas = parsear_html_bgbg(contenido_html, fecha_post=fecha_post_str, post_url=post_url)
        logger.info(f"[SJF Auto] {fecha_post_str} | '{titulo_txt}' -> {len(extraidas)} criterios extraídos.")
        resultados.extend(extraidas)
        posts_procesados += 1

    logger.info(f"[SJF Auto] Total posts seleccionados: {posts_procesados} | criterios: {len(resultados)}")
    return resultados


# ==========================================
# 6. ORQUESTACIÓN PRINCIPAL (CLI)
# ==========================================
def main():
    parser = argparse.ArgumentParser(description="Monitor Semanal de Jurisprudencias y Tesis (SJF)")
    parser.add_argument("--archivo", help="Ruta explícita a un PDF, CSV, ZIP o JSON oficial del SJF")
    parser.add_argument("--fecha", help="Fecha objetivo YYYY-MM-DD (por defecto: viernes más reciente)")
    parser.add_argument("--mes", help="Procesar todos los viernes de un mes YYYY-MM (ej. 2026-12)")
    parser.add_argument("--regenerar", action="store_true", help="Reemplazar el reporte de ese viernes sin fusionar")
    parser.add_argument("--solo-dashboard", action="store_true", help="Solo regenera Resumenes_Semanales/index.html")
    args = parser.parse_args()

    dof = _cargar_modulo_dof()
    resumenes_dir = os.path.join(BASE_DIR, "Resumenes_Semanales")
    os.makedirs(resumenes_dir, exist_ok=True)

    if args.solo_dashboard:
        dof.actualizar_dashboard(resumenes_dir)
        return

    config_path = os.path.join(BASE_DIR, "dof-estudiantes-config.json")
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"No se encontró configuración: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    sjf_cfg = config.get("sjf_monitor", {})
    input_dir = os.path.join(BASE_DIR, sjf_cfg.get("input_dir", "Entradas_SJF"))
    sjf_dir = os.path.join(resumenes_dir, "SJF")
    os.makedirs(input_dir, exist_ok=True)
    os.makedirs(sjf_dir, exist_ok=True)

    fecha_dt = datetime.strptime(args.fecha, "%Y-%m-%d") if args.fecha else dof.ahora_mexico()
    fecha_viernes_default = _viernes_mas_reciente(fecha_dt).strftime("%Y-%m-%d")

    objetivo_log = f"Mes {args.mes}" if args.mes else f"Fecha base: {fecha_viernes_default}"
    logger.info(f"=== INICIANDO MONITOR SJF (JURISPRUDENCIAS Y TESIS) | {objetivo_log} ===")

    entradas = [] if args.mes else descubrir_entradas_pendientes(
        input_dir, sjf_dir, archivo_explicit=args.archivo, regenerar=args.regenerar
    )

    tesis_raw = []
    archivos_ok = []
    for ruta in entradas:
        logger.info(f"[SJF] Leyendo entrada oficial: {ruta}")
        extraidas = cargar_archivo_sjf(ruta)
        logger.info(f"[SJF] {len(extraidas)} criterios extraídos de {os.path.basename(ruta)}")
        tesis_raw.extend(extraidas)
        archivos_ok.append(ruta)

    feed_url = (sjf_cfg.get("sjf_feed_url") or "").strip()
    if feed_url and not args.archivo and not args.mes:
        logger.info(f"[SJF] Consultando feed abierto configurado: {feed_url}")
        del_feed = cargar_feed_sjf(feed_url, fecha_default=fecha_viernes_default)
        logger.info(f"[SJF] {len(del_feed)} criterios obtenidos del feed abierto.")
        tesis_raw.extend(del_feed)

    if not args.archivo and sjf_cfg.get("auto_bgbg_enabled", True):
        del_bgbg = fetch_viernes_de_tesis_bgbg(
            config,
            fecha_objetivo=args.fecha if args.fecha else None,
            mes_objetivo=args.mes if args.mes else None,
            sjf_dir=sjf_dir,
            regenerar=args.regenerar,
        )
        tesis_raw.extend(del_bgbg)

    if not tesis_raw:
        logger.info(
            "[SJF] No hay criterios nuevos pendientes (ni en Entradas_SJF/ ni en API pública BGBG)."
        )
        dof.actualizar_dashboard(resumenes_dir)
        sys.exit(EXIT_SIN_ENTRADAS)

    # Deduplicar por registro digital (prioriza PDF/CSV oficial sobre resumen automático BGBG)
    unicas = {}
    for t in tesis_raw:
        reg = str(t["registro_digital"])
        if reg not in unicas:
            unicas[reg] = t
        elif unicas[reg].get("_fuente_auto") == "bgbg" and t.get("_fuente_auto") != "bgbg":
            unicas[reg] = t
    tesis_unicas = list(unicas.values())

    # Clasificación determinista
    clasificadas = [clasificar_competencia_sjf(t, config) for t in tesis_unicas]
    directas = [t for t in clasificadas if t["pasa_directo"]]
    otros = [t for t in clasificadas if not t["pasa_directo"]]
    logger.info(f"[SJF] Clasificación: {len(directas)} directas (SCJN / Centro-Sur / 27° Cto.), {len(otros)} de otros circuitos.")

    seleccionadas_otros = []
    if otros and sjf_cfg.get("incluir_otros_circuitos_relevantes", True):
        seleccionadas_otros = filtrar_otros_circuitos_ia(otros, config)

    a_analizar = directas + seleccionadas_otros
    if not a_analizar:
        logger.info("[SJF] Ningún criterio superó el filtro para esta semana.")
        analisis_final = []
    else:
        analisis_final = analizar_tesis_ia(a_analizar, config)

    # Agrupar por fecha de viernes (permite procesar un archivo con varios viernes si aplica)
    por_fecha = {}
    for item in analisis_final:
        f_item = item.get("fecha_publicacion") or fecha_viernes_default
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", f_item):
            f_item = fecha_viernes_default
        if args.fecha:
            f_item = args.fecha
        por_fecha.setdefault(f_item, []).append(item)

    if not por_fecha:
        por_fecha[fecha_viernes_default] = []

    fechas_ordenadas = sorted(por_fecha.keys())
    for idx, f_str in enumerate(fechas_ordenadas):
        guardar_resumen_sjf(
            config,
            por_fecha[f_str],
            fecha_corta=f_str,
            regenerar=args.regenerar,
            actualizar_dash=(idx == len(fechas_ordenadas) - 1),
            resumenes_dir=resumenes_dir,
        )

    # Registrar archivos procesados correctamente
    if archivos_ok and not args.archivo:
        reg = _cargar_registro_procesados(sjf_dir)
        ts = dof.ahora_mexico().isoformat()
        for ruta in archivos_ok:
            reg[_clave_archivo_procesado(ruta)] = ts
        _guardar_registro_procesados(sjf_dir, reg)

    logger.info("=== MONITOR SJF FINALIZADO EXITOSAMENTE ===")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        logger.exception(f"Error fatal durante el monitoreo del SJF: {e}")
        sys.exit(1)
