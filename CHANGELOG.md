# Cambios del motor

Desde la 1.6.0. Las versiones anteriores están en las releases del repositorio (una por versión).

## 1.6.0

`pdf_a_word.py` (PDF a Word), para los escaneos con OCR (fotos de móvil con su capa de texto):

- **Segundo intento** cuando la conversión rechaza por `layout` u `ocr_text`. Lo que la conversión
  entrega sin él no cambia.
  - Las páginas que pdf2docx ve a dos columnas (bloques con una franja vacía en medio, firmas
    lado a lado) se pasan a una sola columna, con la columna izquierda entera antes que la
    derecha, en lugar de rechazar el documento entero por una página. Se rechaza solo si más de la
    mitad de las páginas están a dos columnas de verdad (al menos la mitad de su alto).
  - El texto anómalo del OCR (una banda vertical al margen, como el código seguro de verificación
    de una sede judicial, que una capa de OCR escribe en horizontal con un cuerpo enorme
    comprimido) se escribe en horizontal debajo del texto de su página.
  - Si aun así falta texto del OCR, un `.docx` de texto simple: todo el texto, en párrafos y con un
    salto de página por página, sin la maquetación.
  - Informe: `rescued`, `layout_pages`, `columns_pages`, `odd_text_pages`, `simple` y
    `exact_words`, `exact_words_missing`, `exact_spans`, `exact_spans_missing`.
- **Comprobación de texto completo con el texto exacto**, también en la conversión normal: además
  de la extracción de MuPDF, que junta los glifos iguales que caen en el mismo sitio (en una línea
  comprimida, «0000-AAAA» se leía «0-A»), los fragmentos de texto tal como se dibujan
  (`get_texttrace`).
- **El número de página que pasa a ser un campo de Word no cuenta como texto perdido**: un escaneo
  de más de 10 páginas con el número al pie se rechazaba con `ocr_text` sin haber perdido nada.
- **Rechazo previo por columnas**, antes de pdf2docx (`layout`, con `columns_pages`), si más de la
  mitad de las páginas tienen texto a dos columnas en al menos la mitad de su alto: con algunas
  capas de OCR, pdf2docx tardaba minutos en un boletín a dos columnas antes de rechazarlo.
