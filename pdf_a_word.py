# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Blanca Molina Rojas (PDFcadabra)
"""PDF a Word (desde el motor 1.4.0): pdf2docx 0.5.13 + un posprocesado propio (posproceso.py:
una sola sección, cabecera y pie reales, párrafos que fluyen, sangrías, notas al pie reales,
tabuladores, listas y fuentes de los PDF de Google Docs), ajustado con un banco de escritos
sintéticos.

    python3 pdf_a_word.py ENTRADA SALIDA INFORME [--max-paginas=N] [--sin-listas-word]

Listas de Word (por defecto, decisión del 2026-11-07): las viñetas y los números de lista
del PDF pasan a listas de Word (numPr), que se renumeran al editar; una lista que no se puede
convertir entera se queda con las etiquetas escritas. Con --sin-listas-word, todas se quedan como
texto con un tabulador.

Escribe SALIDA (.docx) e INFORME (JSON, solo recuentos: nunca texto del documento):
  {"pages", "ocr", "header", "first_page_header", "footer", "page_fields", "notes_pdf",
   "notes", "fake_tables", "lists", "list_items", "lists_not_converted"}
  ("lists" y "list_items": listas de Word y sus elementos; "lists_not_converted": listas que se
  quedan con las etiquetas escritas; los tres a 0 con --sin-listas-word)
o, si no convierte (sin escribir SALIDA), {"refused": CÓDIGO, "reason": MOTIVO, ...}:
  PDF_TOO_LARGE    "pages" (más de --max-paginas: con "pages" y "max_pages") o "memory" (pasa
                   de la memoria de un trabajo; con "max_memory").
  PDF_NO_TEXT      "scanned": ninguna página tiene texto (ni visible ni de un OCR): escaneo.
  PDF_UNSUPPORTED  "form" (campos de formulario que no son de firma), "rotated" (páginas o texto girados), "images"
                   (pdf2docx necesitaría OpenCV: dibujos vectoriales o imágenes giradas) o
                   "layout" (más de la mitad de las páginas a dos columnas, con "columns_pages", o
                   sin posprocesado posible ni texto del OCR para el texto simple).

Segundo intento (desde la 1.6.0, convert_rescue): si la conversión rechaza por «layout» u
«ocr_text», se intenta otra vez uniendo a una columna las páginas que pdf2docx ve a dos columnas,
reescribiendo en horizontal el texto anómalo del OCR (una banda vertical al margen) y, si aun así
falta texto de un OCR, con un .docx de texto simple. Su informe añade "rescued": true,
"layout_pages" (páginas, desde 1, pasadas a una columna: el orden de lectura puede cambiar),
"columns_pages", "odd_text_pages" (páginas con texto anómalo reescrito), "simple" (texto simple) y
"exact_words", "exact_words_missing", "exact_spans", "exact_spans_missing" (comprobación con el
texto exacto). Lo que la conversión normal entrega no pasa por aquí.
Códigos de salida: 0 (convertido o rechazado: lo dice el informe), 1 error inesperado,
2 argumentos, 3 contraseña de apertura (pdf_check.EXIT_ENCRYPTED).

Texto de un OCR: pdf2docx descarta el texto invisible (modo 3), que es como lo deja cualquier OCR
encima de la imagen escaneada, y entregaría solo la imagen. Si el PDF no tiene texto visible pero
sí invisible en alguna página, se convierte una copia (SALIDA.ocr.pdf, que se borra siempre) en la
que esas páginas pierden sus imágenes y su texto pasa a visible: queda el texto, sin el escaneo, sin firmas ni sellos («ocr»: true en el informe).
Todo el texto de esas páginas tiene que estar en el .docx (missing_text y, desde la 1.6.0, con el
texto exacto, trace_missing; el número de página que pasa a ser un campo no cuenta como perdido).

Datos: no escribe nada fuera de SALIDA, INFORME y esa copia, ni manda nada a la red. stdout no se
usa; en stderr solo van mensajes fijos (el tipo de la excepción, nunca su texto ni el del PDF):
durante la conversión, los descriptores 1 y 2 van a /dev/null, porque pdf2docx registra líneas
del documento («Ignore Line "…" due to overlap») y MuPDF avisos con nombres de fuentes.

Memoria: RLIMIT_AS del proceso = MEMORY_SHARE × memoria del contenedor ÷ MOTOR_MAX_JOBS (el
reparto de redact.py para el aviso previo de imágenes compartidas). Si se agota, PDF_TOO_LARGE
"memory" en vez de que el núcleo mate al contenedor. Un solo hilo de OpenBLAS (si no, numpy
reserva memoria virtual por núcleo y el límite se gasta en nada).
"""
import os

# Antes de importar numpy (lo importa pdf2docx).
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_var] = "1"

import contextlib  # noqa: E402
import ctypes  # noqa: E402
import gc  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import resource  # noqa: E402
import sys  # noqa: E402
import zipfile  # noqa: E402

AQUI = os.path.dirname(os.path.abspath(__file__))
# El sustituto vacío de OpenCV, antes que cualquier cv2 instalado.
sys.path.insert(0, os.path.join(AQUI, "sin_opencv"))

import pymupdf  # noqa: E402

import pdf_check  # noqa: E402

EXIT_ENCRYPTED = pdf_check.EXIT_ENCRYPTED
DEFAULT_MAX_PAGES = 300
# Igual que redact.SHARED_MEMORY_SHARE / container_memory / max_jobs (copiado para no cargar
# redact.py, Pillow y los detectores en cada conversión).
MEMORY_SHARE = 0.7
MAX_JOBS_ENV = "MOTOR_MAX_JOBS"
# Margen para dar por agotada la memoria (ver is_out_of_memory).
MEMORY_NEAR = 32 * 2 ** 20
CGROUP_MEMORY_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
# Una página cuenta como girada si su /Rotate no es 0 o si más de este tanto por uno de su texto
# visible no va en horizontal (pdf2docx y el posprocesado lo trocean: «Doc Doc Doc»).
ROTATED_TEXT_SHARE = 0.10
# Una página con texto visible e invisible es un escaneo con OCR si una imagen tapa al menos este
# tanto por uno de ella.
SCAN_IMAGE_SHARE = 0.5
# Del texto del OCR no puede faltar nada en el .docx (ver missing_text): ni una palabra ni una
# línea. Medido con 26 escritos sintéticos escaneados con Tesseract 5.3.4: en los 15 que se
# convierten no falta nada.
# Fuente que sustituye a la del OCR en el .docx (GlyphLessFont de Tesseract no tiene glifos).
OCR_FONTS = (b"GlyphLessFont",)
OCR_FONT_SUBSTITUTE = b"Times New Roman"


OCR_TEXT_FIELDS = ("ocr_words", "ocr_words_missing", "ocr_lines", "ocr_lines_missing")


class Refused(Exception):
    def __init__(self, code, reason, **extra):
        super().__init__(code)
        self.report = {"refused": code, "reason": reason, **extra}


# --- Memoria -------------------------------------------------------------------------------

def container_memory():
    try:
        physical = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, ValueError, OSError):
        physical = None
    for path in CGROUP_MEMORY_FILES:
        try:
            with open(path, encoding="ascii") as f:
                value = f.read().strip()
        except (OSError, UnicodeDecodeError):
            continue
        if value.isdigit() and (physical is None or int(value) < physical):
            return int(value)
        break
    return physical


def max_jobs():
    try:
        return max(1, int(os.environ.get(MAX_JOBS_ENV, "1")))
    except ValueError:
        return 1


def max_memory():
    memory = container_memory()
    return None if memory is None else int(MEMORY_SHARE * memory / max_jobs())


def limit_memory(limit):
    """Pone el límite blando de RLIMIT_AS y devuelve una función que lo deja como estaba (para
    poder escribir el informe tras agotarlo: el límite duro no se toca)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if limit is not None:
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    return lambda: resource.setrlimit(resource.RLIMIT_AS, (soft, hard))


def virtual_peak():
    """Pico de memoria virtual del proceso (VmPeak), en bytes; None si no se sabe."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmPeak:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def is_out_of_memory(exc, limit):
    """MemoryError de Python o numpy, un malloc fallido de MuPDF (FzErrorSystem «malloc…») o
    cualquier otra excepción con el pico de memoria virtual a menos de un MEMORY_NEAR del límite
    (sin memoria, Python o una extensión de C a veces lanzan otra cosa, p. ej. SystemError)."""
    peak = virtual_peak()
    if limit is not None and peak is not None and peak >= limit - MEMORY_NEAR:
        return True
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, MemoryError):
            return True
        if re.search(r"\b(malloc|calloc|realloc)\b.*\bfailed\b", str(exc)):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def release_memory():
    gc.collect()
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


# --- Comprobaciones previas ----------------------------------------------------------------

def text_profile(page):
    """(caracteres visibles, de ellos no horizontales, caracteres invisibles) de la página."""
    visible = rotated = invisible = 0
    for span in page.get_texttrace():
        n = sum(1 for c in span["chars"] if chr(c[0]).strip())
        if not n or span["type"] == 7:  # 7: texto de recorte, no se ve
            continue
        if span["type"] == 3 or span.get("opacity", 1) == 0:
            invisible += n
            continue
        visible += n
        dx, dy = span["dir"]
        if abs(dy) > 0.01 or dx < 0:
            rotated += n
    return visible, rotated, invisible


def image_share(page):
    """Parte de la página (0-1) que tapa su imagen más grande."""
    area = abs(page.rect)
    best = 0.0
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        if area and not box.is_empty:
            best = max(best, abs(box) / area)
    return best


PDF_REFS = re.compile(r"(\d+)\s+\d+\s+R")


def _ref_array(doc, xref, key):
    """Los números de objeto de un array de referencias (`key` de `xref`): [] si no está, None si
    no es un array solo de referencias."""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "null":
        return []
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    elif kind != "array":
        return None
    value = value.strip()
    if not (value.startswith("[") and value.endswith("]")) or PDF_REFS.sub("", value[1:-1]).strip():
        return None
    return [int(n) for n in PDF_REFS.findall(value)]


def _field_type(doc, xref):
    """/FT del campo o de la anotación `xref`, heredado de sus padres si no lo lleva (o None)."""
    seen = set()
    while xref not in seen:
        seen.add(xref)
        kind, value = doc.xref_get_key(xref, "FT")
        if kind == "name":
            return value
        kind, value = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            return None
        xref = int(value.split()[0])
    return None


def only_signature_fields(doc):
    """True si todos los campos del formulario son de firma (/FT /Sig, firmados o vacíos): el PDF
    es un escrito firmado y no un formulario. En la duda (XFA, estructura que no se entiende, o un
    widget de otro tipo en alguna página aunque no esté en /Fields), False: se trata como formulario."""
    try:
        catalog = doc.pdf_catalog()
        if doc.xref_get_key(catalog, "AcroForm/XFA")[0] != "null":
            return False
        pending = _ref_array(doc, catalog, "AcroForm/Fields")
        if pending is None:
            return False
        seen = set()
        while pending:
            xref = pending.pop()
            if xref in seen:
                continue
            seen.add(xref)
            kids = _ref_array(doc, xref, "Kids")
            if kids is None:
                return False
            if kids:
                pending.extend(kids)
            elif _field_type(doc, xref) != "/Sig":
                return False
        for page in doc:
            for xref, kind, _ in page.annot_xrefs():
                if kind == pymupdf.PDF_ANNOT_WIDGET and _field_type(doc, xref) != "/Sig":
                    return False
    except Exception:  # noqa: BLE001 - un PDF dañado no se da por firmado
        return False
    return True


def signature_rects(doc):
    """{índice de página: [(x0, y0, x1, y1), ...]}: recuadros (coordenadas de la página, como las
    del texto) de los widgets de firma con apariencia. El posprocesado no cuenta como cuerpo lo que
    cae dentro al decidir si una página sola es toda cabecera o pie."""
    rects = {}
    for page in doc:
        for xref, kind, _ in page.annot_xrefs():
            if kind != pymupdf.PDF_ANNOT_WIDGET or _field_type(doc, xref) != "/Sig":
                continue
            try:
                r = page.load_widget(xref).rect
            except Exception:  # noqa: BLE001 - sin recuadro, la firma no se descuenta
                continue
            if not r.is_empty:
                rects.setdefault(page.number, []).append(tuple(r))
    return rects


def check(doc, max_pages):
    """Rechazos antes de convertir. Devuelve las páginas escaneadas con OCR (las que se convierten
    desde la copia del OCR): las que tienen texto invisible y ninguno visible, y las que tienen los
    dos sobre un escaneo (una imagen que tapa al menos SCAN_IMAGE_SHARE de la página, p. ej. el
    sello visible de una sede electrónica sobre el escaneo). Da igual que las demás páginas tengan
    texto: un PDF mixto se convierte entero. Texto invisible sin escaneo debajo en una página con
    texto visible: PDF_MIXED_SCAN (no se sabe qué es ni si saldría entero)."""
    if doc.page_count > max_pages:
        raise Refused("PDF_TOO_LARGE", "pages", pages=doc.page_count, max_pages=max_pages)
    if doc.is_form_pdf and not only_signature_fields(doc):
        raise Refused("PDF_UNSUPPORTED", "form")
    total_visible = 0
    ocr_pages = set()
    hidden = False
    for page in doc:
        visible, rotated, invisible = text_profile(page)
        if page.rotation % 360 or (visible and rotated > ROTATED_TEXT_SHARE * visible):
            raise Refused("PDF_UNSUPPORTED", "rotated")
        total_visible += visible
        if invisible:
            if not visible or image_share(page) >= SCAN_IMAGE_SHARE:
                ocr_pages.add(page.number)
            else:
                hidden = True
    if hidden:
        raise Refused("PDF_MIXED_SCAN", "hidden_text")
    if not total_visible and not ocr_pages:
        raise Refused("PDF_NO_TEXT", "scanned")
    return ocr_pages


# --- Texto completo ------------------------------------------------------------------------

def _norm(text):
    return re.sub(r"[\W_]+", "", text).casefold()


def docx_text(path):
    """Texto de un .docx (cuerpo, cabeceras, pies y notas), sin espacios ni signos, en minúsculas."""
    parts = []
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if re.fullmatch(r"word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml", name):
                xml = z.read(name).decode("utf-8", "replace")
                parts.extend(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", xml))
    return _norm("".join(parts).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))


def page_number_word(word, page, total):
    """True si `word` (normalizada) es el número de la página `page` (desde 0) o el total: con campos
    de número de página en el .docx (el posprocesado los pone en el pie o la cabecera), esa cifra ya
    no está escrita en el .docx (el campo guarda «1»). Antes de la 1.6.0 contaba como perdida: un
    escaneo de 40 páginas con «- 11 -» al pie se rechazaba sin haber perdido nada."""
    return word.isdigit() and word in (str(page + 1), str(total))


def _missing_words(words, found, page_fields, total):
    """Cuántas de `words` ({palabra: páginas}) faltan en `found`."""
    return sum(1 for w, ps in words.items() if w not in found
               and not (page_fields and all(page_number_word(w, n, total) for n in ps)))


def missing_text(pdf_path, pages, docx_path, page_fields=False):
    """Lo que falta en el .docx del texto de esas páginas del PDF: (palabras distintas, cuántas
    faltan, líneas, cuántas faltan). Se compara sin espacios ni signos (pdf2docx y el posprocesado
    parten y unen fragmentos de otra forma); las palabras de una sola letra o cifra no cuentan. Cada
    línea (de 4 letras o más) tiene que estar entera y seguida en el texto del .docx, sin las
    cifras (el número de página pasa a ser un campo): así tampoco se pierde una línea hecha solo de
    palabras que salen en otra parte. Con page_fields (el .docx tiene campos de número de página),
    el número de cada página no cuenta como perdido (page_number_word)."""
    found = docx_text(docx_path)
    found_letters = re.sub(r"\d", "", found)
    words, lines = {}, []
    with pymupdf.open(pdf_path) as doc:
        total = doc.page_count
        for n in pages:
            for w in doc[n].get_text("words"):
                k = _norm(w[4])
                if len(k) >= 2:
                    words.setdefault(k, set()).add(n)
            for block in doc[n].get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    k = re.sub(r"\d", "", _norm("".join(span["text"] for span in line["spans"])))
                    if len(k) >= 4:
                        lines.append(k)
    return (len(words), _missing_words(words, found, page_fields, total),
            len(lines), sum(1 for k in lines if k not in found_letters))


# --- Texto de un OCR -----------------------------------------------------------------------

TR_INVISIBLE = re.compile(rb"(?<![\w.])3(\s+)Tr\b")


def ocr_copy(src, ocr_pages, path, flatten_widgets=False, fix_odd=False):
    """Copia del PDF en `path` en la que las páginas con OCR no tienen imágenes y su texto es
    visible (modo 0). Así pdf2docx lo lee; el resto de cada página no cambia. Con flatten_widgets,
    además, la apariencia de los campos de firma pasa al contenido de la página: pdf2docx no lee los
    widgets y el texto visible de una firma se perdería. Con fix_odd (segundo intento), el
    texto anómalo del OCR se reescribe en horizontal (ver fix_odd_ocr_text); devuelve las páginas
    en que lo ha hecho."""
    doc = pymupdf.open(src)
    if flatten_widgets:
        doc.bake(annots=False, widgets=True)
    odd = {}
    if fix_odd:
        for n in sorted(ocr_pages):
            found = odd_ocr_lines(doc[n])
            if found:
                odd[n] = found
    for n in sorted(ocr_pages):
        page = doc[n]
        page.add_redact_annot(page.rect)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                              text=pymupdf.PDF_REDACT_TEXT_NONE)
        page.clean_contents()
        for xref in page.get_contents():
            stream = doc.xref_stream(xref)
            doc.update_stream(xref, TR_INVISIBLE.sub(rb"0\1Tr", stream))
    fixed = [n for n, found in odd.items() if fix_odd_ocr_text(doc[n], found)]
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return fixed


def replace_ocr_fonts(path):
    """En el .docx, la fuente sin glifos del OCR por una normal."""
    tmp = path + ".fuentes"
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename.endswith(".xml"):
                for font in OCR_FONTS:
                    data = data.replace(font, OCR_FONT_SUBSTITUTE)
            zout.writestr(item, data)
    os.replace(tmp, path)

# --- Escaneos: segundo intento (desde la 1.6.0) ------------------------------------------------
# Solo cuando la conversión normal rechaza por «layout» u «ocr_text» (convert_with_rescue): lo que
# la conversión normal entrega no pasa por aquí.
#
# A) Columnas. pdf2docx abre una sección (con su sectPr: «continuous» y, entre las dos columnas,
# «nextColumn») por cada franja de una página que ve a dos columnas, y el posprocesado necesita una
# sección por página. Aquí esas secciones se unen a la de su página (merge_page_sections): el texto
# de la columna izquierda queda antes que el de la derecha, en una sola columna. Se rechaza solo si
# más de COLUMNS_DOC_SHARE de las páginas son «a columnas de verdad»: las que tienen a dos columnas
# al menos COLUMNS_PAGE_SHARE de su alto, según parse_section de pdf2docx (record_columns) o según
# la geometría de las líneas (geometric_columns_share): la mayor de las dos. Medido con escritos
# sintéticos escaneados: a una columna, como mucho 0,30; a dos columnas de verdad, como poco 0,685.
# La geometría también decide antes de convertir, en los dos intentos (refuse_columns): con la capa
# de OCR del PDF de Tesseract, pdf2docx tarda minutos en un boletín a dos columnas.
COLUMNS_PAGE_SHARE = 0.5
COLUMNS_DOC_SHARE = 0.5
# B) Texto anómalo del OCR. Una banda vertical al margen (el código seguro de verificación de una
# sede judicial) la reconoce Tesseract palabra a palabra, cada una como una «línea» de caja alta y
# estrecha; la capa de la web la escribe en horizontal con un cuerpo enorme comprimido con Tz (482
# pt de alto y menos de 1 de ancho) y pdf2docx la descarta. Una línea del OCR es anómala si su alto
# pasa de ODD_LINE_HEIGHT veces la mediana de la página, si sale de la página en más de la mitad o
# si no va en horizontal (la capa del PDF de Tesseract la escribe girada). Su texto se quita de la
# copia y se escribe en horizontal, con el cuerpo de la página, debajo de la última línea.
ODD_LINE_HEIGHT = 3.0
ODD_MIN_FONT = 4.0
# C) Red de seguridad para escaneos: si aun así falta texto del OCR o el posprocesado no puede, un
# .docx de «texto simple» (simple_docx): el texto exacto en párrafos, en el orden del OCR, con un
# salto de página por página. Se comprueba con el texto exacto (trace_missing): todo o nada.


@contextlib.contextmanager
def record_columns():
    """{página: [(columnas, alto), ...]} de las secciones que da parse_section de pdf2docx."""
    from pdf2docx.page.RawPage import RawPage

    seen = {}
    original = RawPage.parse_section

    def parse_section(self, **settings):
        sections = original(self, **settings)
        number = getattr(self.page_engine, "number", len(seen))
        seen[number] = [(s.num_cols, max(0.0, s.bbox[3] - s.bbox[1])) for s in (sections or [])]
        return sections

    RawPage.parse_section = parse_section
    try:
        yield seen
    finally:
        RawPage.parse_section = original


def columns_share(sections):
    """Parte del alto de las secciones de la página que va a dos columnas (0-1)."""
    total = sum(h for _, h in sections)
    return sum(h for c, h in sections if c > 1) / total if total else 0.0


def geometric_columns_share(page):
    """Parte (0-1) del alto ocupado por texto de la página en que hay líneas a los dos lados del
    centro del texto sin que ninguna lo cruce: las filas «a dos columnas» vistas sin pdf2docx (con la
    capa del PDF de Tesseract, pdf2docx ve las columnas de un boletín solo a trozos)."""
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            if abs(line["dir"][1]) <= 0.01 and "".join(s["text"] for s in line["spans"]).strip():
                lines.append(pymupdf.Rect(line["bbox"]) & page.rect)
    lines = [r for r in lines if not r.is_empty]
    if not lines:
        return 0.0
    cx = (min(r.x0 for r in lines) + max(r.x1 for r in lines)) / 2
    left = [r for r in lines if r.x1 < cx]
    right = [r for r in lines if r.x0 > cx]
    cross = [r for r in lines if r.x0 <= cx <= r.x1]

    def union(intervals):
        total, end = 0.0, None
        for a, b in sorted(intervals):
            if end is None or a > end:
                total += b - a
                end = b
            elif b > end:
                total += b - end
                end = b
        return total

    paired = [(r.y0, r.y1) for r in left + right
              if any(min(r.y1, o.y1) - max(r.y0, o.y0) > 0.5 * min(r.height, o.height)
                     for o in (right if r in left else left))
              and not any(min(r.y1, c.y1) - max(r.y0, c.y0) > 0.5 * min(r.height, c.height) for c in cross)]
    whole = union((r.y0, r.y1) for r in lines)
    return union(paired) / whole if whole else 0.0


WNS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def merge_page_sections(path):
    """Une en una sola sección, a una columna, las secciones que pdf2docx abre dentro de una página
    («continuous» o «nextColumn»). Devuelve las páginas (desde 0) que tenían más de una; si no hay
    ninguna, no toca el archivo."""
    from copy import deepcopy

    from docx import Document

    doc = Document(path)
    body = doc.element.body
    ends = []
    for el in body:
        if el.tag == WNS + "p":
            sect = el.find(f"{WNS}pPr/{WNS}sectPr")
            if sect is not None:
                ends.append((sect, el))
    ends.append((body.find(WNS + "sectPr"), None))

    def kind(sect):
        t = sect.find(WNS + "type")
        return "nextPage" if t is None else t.get(WNS + "val")

    pages = []
    for i, (sect, _) in enumerate(ends):
        if pages and kind(sect) in ("continuous", "nextColumn"):
            pages[-1].append(i)
        else:
            pages.append([i])
    merged = [n for n, idx in enumerate(pages) if len(idx) > 1]
    if not merged:
        return []
    for n in merged:
        idx = pages[n]
        first = deepcopy(ends[idx[0]][0])
        for c in first.findall(WNS + "cols"):
            first.remove(c)
        for i in idx[:-1]:
            sect, p = ends[i]
            sect.getparent().remove(sect)
            # El párrafo vacío que python-docx añade para llevar la ruptura de sección.
            if p is not None and not p.findall(f".//{WNS}t") and not p.findall(f".//{WNS}drawing"):
                p.getparent().remove(p)
        last = ends[idx[-1]][0]
        last.getparent().replace(last, first)
    doc.save(path)
    return merged


def trace_text(page):
    """[(caja, texto)] de los fragmentos de texto de la página tal como se dibujan (get_texttrace),
    en el orden del contenido. Es el texto exacto: la extracción normal de MuPDF (dict, words) junta
    los glifos iguales que caen en el mismo sitio, y en una línea comprimida con Tz «0000-AAAA» sale
    «0-A»."""
    out = []
    for span in page.get_texttrace():
        if span["type"] == 7:
            continue
        text = "".join(chr(c[0]) for c in span["chars"])
        if text.strip():
            out.append((pymupdf.Rect(span["bbox"]), text))
    return out


def odd_ocr_lines(page):
    """Líneas de texto anómalas de una página del OCR: (cajas recortadas a la página, texto exacto
    de los fragmentos que tocan, en el orden del contenido), o None."""
    import statistics

    lines = []
    for block in page.get_text("dict", clip=pymupdf.INFINITE_RECT())["blocks"]:
        for line in block.get("lines", []):
            if "".join(s["text"] for s in line["spans"]).strip():
                lines.append((pymupdf.Rect(line["bbox"]), line["dir"]))
    heights = [r.height for r, d in lines if abs(d[1]) <= 0.01 and d[0] > 0]
    median = statistics.median(heights) if heights else 0
    odd = []
    for r, d in lines:
        inside = r & page.rect
        out = r.is_empty or inside.is_empty or abs(inside) < 0.5 * abs(r)
        if abs(d[1]) > 0.01 or d[0] < 0 or (median and r.height > ODD_LINE_HEIGHT * median) or out:
            odd.append((r, inside))
    if not odd:
        return None
    text = " ".join(t.strip() for box, t in trace_text(page) if any(box.intersects(r) for r, _ in odd))
    return [inside for _, inside in odd], text


def fix_odd_ocr_text(page, odd):
    """Quita de la página (ya visible, en la copia) el texto de las líneas anómalas y lo escribe en
    horizontal debajo de la última línea normal, con su cuerpo (o menor, hasta ODD_MIN_FONT, si no
    cabe). Si no cabe o la caja de una anómala toca una normal (borrarla se llevaría texto bueno),
    no toca nada y devuelve False (la red de seguridad decide)."""
    import statistics

    odd_boxes, text = odd
    odd_boxes = [o for o in odd_boxes if not o.is_empty]
    normal = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            r = pymupdf.Rect(line["bbox"])
            if any(abs(r & o) >= 0.5 * abs(r) for o in odd_boxes) or not (r & page.rect):
                continue
            normal.append(r)
    if not text or not normal or any(o.intersects(n) for o in odd_boxes for n in normal):
        return False
    x0 = min(r.x0 for r in normal)
    x1 = max(r.x1 for r in normal)
    y0 = max(r.y1 for r in normal) + 2
    size = statistics.median([h.height for h in normal]) * 0.75
    box = pymupdf.Rect(x0, y0, x1, page.rect.y1 - 1)
    while size >= ODD_MIN_FONT and pymupdf.get_text_length(text, "helv", size) / max(box.width, 1) * size * 1.3 > box.height:
        size *= 0.85
    if size < ODD_MIN_FONT or box.is_empty:
        return False
    for o in odd_boxes:
        page.add_redact_annot(o)
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                          graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                          text=pymupdf.PDF_REDACT_TEXT_REMOVE)
    return page.insert_textbox(box, text, fontsize=size, fontname="helv") >= 0


def trace_missing(pdf_path, pages, docx_path, page_fields=False, span_pages=None):
    """Como missing_text, con el texto exacto (trace_text): (palabras distintas, cuántas faltan,
    fragmentos, cuántos faltan). Cada fragmento (en la capa de la web, una línea del OCR) de 4 letras
    o más tiene que estar seguido en el .docx, sin las cifras; solo en `span_pages` (por defecto,
    todas): en una página pasada a una columna, una línea que cruzaba las dos ya no sale seguida."""
    found = docx_text(docx_path)
    found_letters = re.sub(r"\d", "", found)
    words, spans = {}, []
    span_pages = set(pages if span_pages is None else span_pages)
    with pymupdf.open(pdf_path) as doc:
        total = doc.page_count
        for n in pages:
            for _, text in trace_text(doc[n]):
                for k in (_norm(w) for w in text.split()):
                    if len(k) >= 2:
                        words.setdefault(k, set()).add(n)
                k = re.sub(r"\d", "", _norm(text))
                if n in span_pages and len(k) >= 4:
                    spans.append(k)
    return (len(words), _missing_words(words, found, page_fields, total),
            len(spans), sum(1 for k in spans if k not in found_letters))


def simple_paragraphs(page):
    """Párrafos de texto simple de una página, con el texto exacto (trace_text) en el orden del
    contenido (el de lectura del OCR). Los fragmentos a la altura del anterior siguen su línea. Una
    línea nueva empieza párrafo si deja un hueco de más de SIMPLE_GAP veces el alto mediano, si
    empieza sangrada o si la anterior acaba antes del margen derecho (más de SIMPLE_INDENT altos), o
    si es anómala (más de ODD_LINE_HEIGHT altos: va sola)."""
    import statistics

    spans = trace_text(page)
    if not spans:
        return []
    median = statistics.median(b.height for b, _ in spans) or 1
    lines = []  # [caja, [textos], anómala]
    for box, text in spans:
        odd = box.height > ODD_LINE_HEIGHT * median
        if (lines and not odd and not lines[-1][2] and box.x0 >= lines[-1][0].x1 - median
                and abs((box.y0 + box.y1) - (lines[-1][0].y0 + lines[-1][0].y1)) / 2 < median / 2):
            lines[-1][0] |= box
            lines[-1][1].append(text.strip())
        else:
            lines.append([pymupdf.Rect(box), [text.strip()], odd])
    normal = [b for b, _, odd in lines if not odd]
    left = min((b.x0 for b in normal), default=0)
    right = max((b.x1 for b in normal), default=0)
    paragraphs, current, last = [], [], None
    for box, texts, odd in lines:
        if current and (odd or last[2] or box.y0 - last[0].y1 > SIMPLE_GAP * median
                        or box.x0 - left > SIMPLE_INDENT * median
                        or right - last[0].x1 > SIMPLE_INDENT * median):
            paragraphs.append(" ".join(current))
            current = []
        current.append(" ".join(texts))
        last = (box, texts, odd)
    if current:
        paragraphs.append(" ".join(current))
    return [p for p in paragraphs if p]


SIMPLE_INDENT = 1.5
SIMPLE_GAP = 0.8


def simple_docx(pdf_path, output_path):
    """.docx de texto simple desde `pdf_path` (la copia de trabajo, con el texto del OCR visible):
    los párrafos de simple_paragraphs y un salto de página antes de cada página."""
    from docx import Document
    from docx.enum.text import WD_BREAK
    from docx.shared import Pt

    out = Document()
    style = out.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(11)
    with pymupdf.open(pdf_path) as doc:
        for page in doc:
            if page.number:
                out.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
            for text in simple_paragraphs(page):
                out.add_paragraph(text)
    out.save(output_path)


def refuse_columns(source, pages):
    """Rechazo previo, antes de pdf2docx (con un boletín escaneado tarda minutos): si más de
    COLUMNS_DOC_SHARE de las páginas tienen texto a dos columnas en al menos COLUMNS_PAGE_SHARE de
    su alto según la geometría, PDF_UNSUPPORTED «layout» (con `columns_pages`). Devuelve las medidas
    por página."""
    with pymupdf.open(source) as d:
        geometric = {page.number: geometric_columns_share(page) for page in d}
    columns = sum(1 for v in geometric.values() if v >= COLUMNS_PAGE_SHARE)
    if columns > COLUMNS_DOC_SHARE * pages:
        raise Refused("PDF_UNSUPPORTED", "layout", columns_pages=columns)
    return geometric


# --- Conversión ----------------------------------------------------------------------------

@contextlib.contextmanager
def silenced():
    """stdout y stderr (también los de C: MuPDF) a /dev/null mientras dura el bloque."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
        os.dup2(null, 2)
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (null, *saved):
            os.close(fd)


def convert(input_path, output_path, max_pages, lists=True):
    import logging
    logging.disable(logging.CRITICAL)
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)

    doc = pymupdf.open(input_path)
    if pdf_check.needs_password(doc):
        return None
    pages = doc.page_count
    ocr_pages = check(doc, max_pages)
    signature_fields = bool(doc.is_form_pdf)  # tras check, solo pueden ser campos de firma
    signatures = signature_rects(doc) if signature_fields else {}
    doc.close()

    from cv2 import OpenCVNoDisponible
    from pdf2docx import Converter

    import posproceso

    raw = output_path + ".pdf2docx.docx"
    ocr_pdf = output_path + ".ocr.pdf"
    source = input_path
    try:
        if ocr_pages or signature_fields:
            ocr_copy(input_path, ocr_pages, ocr_pdf, flatten_widgets=signature_fields)
            source = ocr_pdf
        refuse_columns(source, pages)
        try:
            converter = Converter(source)
            try:
                # raw_exceptions: un fallo en una página para la conversión (por defecto pdf2docx la
                # saltaba y entregaba el .docx sin ella).
                converter.convert(raw, raw_exceptions=True)
            finally:
                converter.close()
            del converter
        except OpenCVNoDisponible:
            raise Refused("PDF_UNSUPPORTED", "images")
        # pdf2docx guarda todas las páginas analizadas hasta escribir: se suelta antes del
        # posprocesado (40 págs.: pico de 186 MB en vez de 248).
        release_memory()
        try:
            inf = posproceso.posprocesar(source, raw, output_path, listas=lists, firmas=signatures)
        except Exception as e:  # noqa: BLE001 - red de seguridad: lo inesperado no es un 500
            # Sin memoria o sin disco sigue siendo un fallo del servicio, no del PDF. Al informe va
            # solo el tipo de la excepción: nunca su texto, que puede llevar texto del documento.
            if isinstance(e, OSError) or is_out_of_memory(e, max_memory()):
                raise
            with contextlib.suppress(FileNotFoundError):
                os.unlink(output_path)
            raise Refused("PDF_UNSUPPORTED", "layout", error_type=type(e).__name__) from None
        if inf.get("error"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(output_path)
            raise Refused("PDF_UNSUPPORTED", "layout")
        ocr_text = (0, 0, 0, 0)
        if ocr_pages:
            replace_ocr_fonts(output_path)
            # El texto del OCR tiene que haber llegado entero al .docx (pdf2docx descarta en
            # silencio, p. ej., las líneas que se solapan): si falta algo, no se entrega (y lo
            # intenta convert_rescue). Lo que recibe pdf2docx (la copia) y, desde la 1.6.0, el
            # texto exacto del original (trace_missing).
            # Del texto exacto, las palabras: sus fragmentos no (una línea de Tesseract que cruza
            # las celdas de una tabla no sale seguida en el .docx, sin que falte nada).
            fields = bool(inf.get("campos_pagina"))
            ocr_text = missing_text(ocr_pdf, sorted(ocr_pages), output_path, page_fields=fields)
            exact = trace_missing(input_path, sorted(ocr_pages), output_path, page_fields=fields, span_pages=[])
            if ocr_text[1] or ocr_text[3] or exact[1]:
                os.unlink(output_path)
                mixed = len(ocr_pages) < pages
                raise Refused("PDF_MIXED_SCAN" if mixed else "PDF_UNSUPPORTED", "ocr_text",
                              **dict(zip(OCR_TEXT_FIELDS, ocr_text)))
    finally:
        for f in (raw, ocr_pdf, output_path + ".fuentes"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f)

    notes = inf.get("notas") or {}
    word_lists = inf.get("listas_word") or {}
    return {
        "pages": pages,
        "ocr": bool(ocr_pages),
        "ocr_pages": len(ocr_pages),
        **dict(zip(OCR_TEXT_FIELDS, ocr_text)),
        "header": bool(inf.get("cabecera")),
        "first_page_header": bool(inf.get("cabecera_primera")),
        "footer": bool(inf.get("pie")),
        "page_fields": int(inf.get("campos_pagina") or 0),
        "notes_pdf": int(notes.get("pdf") or 0),
        "notes": int(notes.get("convertidas") or 0),
        "fake_tables": len(inf.get("tablas_falsas") or []),
        "lists": int(word_lists.get("listas") or 0),
        "list_items": int(word_lists.get("elementos") or 0),
        "lists_not_converted": len(word_lists.get("sin_convertir") or []),
    }


def convert_rescue(input_path, output_path, max_pages, lists=True):
    """Segundo intento (ver «Escaneos», A, B y C) cuando convert rechaza
    por «layout» u «ocr_text». Mismas comprobaciones previas; el texto se comprueba contra el PDF
    de entrada en las páginas del OCR y en las que se han unido a una columna."""
    import logging
    logging.disable(logging.CRITICAL)
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)

    doc = pymupdf.open(input_path)
    if pdf_check.needs_password(doc):
        return None
    pages = doc.page_count
    ocr_pages = check(doc, max_pages)
    signature_fields = bool(doc.is_form_pdf)
    signatures = signature_rects(doc) if signature_fields else {}
    doc.close()

    from cv2 import OpenCVNoDisponible
    from pdf2docx import Converter

    import posproceso

    raw = output_path + ".pdf2docx.docx"
    ocr_pdf = output_path + ".ocr.pdf"
    source = input_path
    try:
        fixed = []
        if ocr_pages or signature_fields:
            fixed = ocr_copy(input_path, ocr_pages, ocr_pdf, flatten_widgets=signature_fields, fix_odd=True)
            source = ocr_pdf
        geometric = refuse_columns(source, pages)
        try:
            with record_columns() as columns:
                converter = Converter(source)
                try:
                    converter.convert(raw, raw_exceptions=True)
                finally:
                    converter.close()
                del converter
        except OpenCVNoDisponible:
            raise Refused("PDF_UNSUPPORTED", "images")
        release_memory()
        multi = sorted(n for n, secs in columns.items() if any(c > 1 for c, _ in secs))
        share = {n: max(columns_share(columns[n]), geometric[n]) for n in multi}
        true_columns = [n for n in multi if share[n] >= COLUMNS_PAGE_SHARE]
        if len(true_columns) > COLUMNS_DOC_SHARE * pages:
            raise Refused("PDF_UNSUPPORTED", "layout", columns_pages=len(true_columns))
        merged = merge_page_sections(raw) if multi else []
        failed = False
        try:
            inf = posproceso.posprocesar(source, raw, output_path, listas=lists, firmas=signatures)
            failed = bool(inf.get("error"))
        except Exception as e:  # noqa: BLE001
            if isinstance(e, OSError) or is_out_of_memory(e, max_memory()):
                raise
            failed = True
        checked = sorted(set(ocr_pages) | set(merged))
        text, exact = (0, 0, 0, 0), (0, 0, 0, 0)
        if not failed:
            if ocr_pages:
                replace_ocr_fonts(output_path)
            if checked:
                # Lo que pdf2docx ha recibido (la copia: palabras y líneas) y las palabras exactas
                # del original (sus fragmentos no: una línea de Tesseract que cruza las celdas de una
                # tabla o las dos columnas de una página unida no sale seguida).
                fields = bool(inf.get("campos_pagina"))
                text = missing_text(source, checked, output_path, page_fields=fields)
                exact = trace_missing(input_path, checked, output_path, page_fields=fields, span_pages=[])
        simple = False
        if failed or text[1] or text[3] or exact[1] or exact[3]:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(output_path)
            if not ocr_pages:
                raise Refused("PDF_UNSUPPORTED", "layout")
            # C) Texto simple, de todo el documento; se comprueba página a página.
            simple_docx(source, output_path)
            simple, inf = True, {}
            checked = list(range(pages))
            exact = trace_missing(input_path, checked, output_path)
            text = (exact[0], exact[1], exact[2], exact[3])
            if exact[1] or exact[3]:
                os.unlink(output_path)
                mixed = len(ocr_pages) < pages
                raise Refused("PDF_MIXED_SCAN" if mixed else "PDF_UNSUPPORTED", "ocr_text",
                              **dict(zip(OCR_TEXT_FIELDS, text)))
    finally:
        for f in (raw, ocr_pdf, output_path + ".fuentes"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f)

    notes = inf.get("notas") or {}
    word_lists = inf.get("listas_word") or {}
    return {
        "pages": pages,
        "ocr": bool(ocr_pages),
        "ocr_pages": len(ocr_pages),
        **dict(zip(OCR_TEXT_FIELDS, text)),
        "header": bool(inf.get("cabecera")),
        "first_page_header": bool(inf.get("cabecera_primera")),
        "footer": bool(inf.get("pie")),
        "page_fields": int(inf.get("campos_pagina") or 0),
        "notes_pdf": int(notes.get("pdf") or 0),
        "notes": int(notes.get("convertidas") or 0),
        "fake_tables": len(inf.get("tablas_falsas") or []),
        "lists": int(word_lists.get("listas") or 0),
        "list_items": int(word_lists.get("elementos") or 0),
        "lists_not_converted": len(word_lists.get("sin_convertir") or []),
        # Del segundo intento (páginas desde 1):
        "rescued": True,
        "exact_words": exact[0],
        "exact_words_missing": exact[1],
        "exact_spans": exact[2],
        "exact_spans_missing": exact[3],
        "layout_pages": [n + 1 for n in merged],
        "columns_pages": len(true_columns),
        "odd_text_pages": [n + 1 for n in fixed],
        "simple": simple,
    }


RESCUABLE = {("PDF_UNSUPPORTED", "layout"), ("PDF_UNSUPPORTED", "ocr_text"), ("PDF_MIXED_SCAN", "ocr_text")}


def convert_with_rescue(input_path, output_path, max_pages, lists=True):
    """convert y, si rechaza por «layout» u «ocr_text» (salvo el rechazo previo por columnas, que
    convert_rescue repetiría), convert_rescue. Lo que convert entrega no pasa por convert_rescue."""
    try:
        return convert(input_path, output_path, max_pages, lists)
    except Refused as r:
        key = (r.report.get("refused"), r.report.get("reason"))
        if key not in RESCUABLE or "columns_pages" in r.report:
            raise
        release_memory()
        return convert_rescue(input_path, output_path, max_pages, lists)


def write_report(path, report):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f)


NO_LISTS = "--sin-listas-word"


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--max-paginas=") and a != NO_LISTS]
    opts = [a for a in argv[1:] if a.startswith("--max-paginas=")]
    lists = NO_LISTS not in argv[1:]
    try:
        max_pages = int(opts[-1].split("=", 1)[1]) if opts else DEFAULT_MAX_PAGES
    except ValueError:
        max_pages = 0
    if len(args) != 3 or max_pages < 1 or any(a.startswith("--") for a in args):
        print("Uso: python3 pdf_a_word.py <entrada.pdf> <salida.docx> <informe.json> [--max-paginas=N]"
              " [--sin-listas-word]", file=sys.stderr)
        return 2
    input_path, output_path, report_path = args
    limit = max_memory()
    unlimit = limit_memory(limit)
    try:
        with silenced():
            report = convert_with_rescue(input_path, output_path, max_pages, lists)
    except Refused as r:
        report = r.report
    except BaseException as e:  # noqa: BLE001 - nunca un traceback: puede llevar texto del PDF
        # Lo primero, sin el límite: si se ha agotado, ni leer /proc ni escribir el informe cabría.
        unlimit()
        out_of_memory = is_out_of_memory(e, limit)
        name = type(e).__name__
        del e
        release_memory()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(output_path)
        if not out_of_memory:
            print(f"PDF a Word: error inesperado ({name})", file=sys.stderr)
            return 1
        report = {"refused": "PDF_TOO_LARGE", "reason": "memory", "max_memory": limit}
    unlimit()
    if report is None:
        print("PDF con contraseña de apertura", file=sys.stderr)
        return EXIT_ENCRYPTED
    if report.get("refused"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(output_path)
    write_report(report_path, report)
    return 0


def excepthook(kind, value, tb):
    """Cualquier excepción que llegue arriba: un mensaje fijo, sin traceback ni texto."""
    print(f"PDF a Word: error inesperado ({kind.__name__})", file=sys.stderr)


if __name__ == "__main__":
    sys.excepthook = excepthook
    sys.exit(main(sys.argv))
