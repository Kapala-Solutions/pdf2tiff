import azure.functions as func
import logging
import io
import json
import base64
import binascii
import fitz  # PyMuPDF
from PIL import Image

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


def _looks_like_pdf(data: bytes) -> bool:
    """A valid PDF has the %PDF- marker within the first 1KB (per the PDF spec)."""
    return b"%PDF" in data[:1024]


def _decode_base64_pdf(payload) -> bytes:
    """Turn whatever the caller sent into real PDF bytes.

    Tolerates the malformed inputs that cause PyMuPDF's 'Failed to open stream':
      - raw PDF text passed through (starts with %PDF)
      - data-uri prefixes  (data:application/pdf;base64,....)
      - surrounding quotes / whitespace / newlines
      - the common Power Automate mistake of base64-encoding the file TWICE
        (contentBytes is already base64; wrapping it in base64() double-encodes it)
    """
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "ignore")
    s = payload.strip().strip('"').strip("'")

    # Already raw PDF content? Use it directly.
    if s.lstrip().startswith("%PDF"):
        return s.encode("latin-1", "ignore")

    # Strip a data-uri prefix if present.
    if s.lower().startswith("data:") and "base64," in s:
        s = s.split("base64,", 1)[1]

    s = "".join(s.split())  # drop internal whitespace/newlines
    if not s:
        raise ValueError("Empty base64 payload.")

    raw = base64.b64decode(s, validate=False)

    # If the decoded bytes are STILL base64 text (double-encoded), decode once more.
    if not _looks_like_pdf(raw):
        try:
            raw2 = base64.b64decode(raw, validate=False)
            if _looks_like_pdf(raw2):
                raw = raw2
        except (binascii.Error, ValueError):
            pass

    if not _looks_like_pdf(raw):
        raise ValueError(
            "Decoded payload is not a PDF (no %PDF header found). Verify 'fileContent' "
            "is base64 of the PDF itself (e.g. the attachment's contentBytes) and is not double-encoded."
        )
    return raw


def _render_pdf_to_tiff(pdf_bytes: bytes):
    """Render every page of a PDF to a single (multi-page) TIFF at 300 DPI.

    Returns (tiff_bytes, page_count).
    """
    pdf_document = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if pdf_document.page_count == 0:
            raise ValueError("PDF contains no pages.")
        images = []
        for page_num in range(pdf_document.page_count):
            page = pdf_document[page_num]
            # Render page to an image (pixmap) at 300 DPI for good quality
            pix = page.get_pixmap(matrix=fitz.Matrix(300 / 72, 300 / 72))
            images.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
    finally:
        pdf_document.close()

    tiff_io = io.BytesIO()
    if len(images) > 1:
        images[0].save(
            tiff_io,
            format="TIFF",
            save_all=True,
            append_images=images[1:],
            compression="tiff_deflate",
        )
    else:
        images[0].save(tiff_io, format="TIFF", compression="tiff_deflate")
    tiff_io.seek(0)
    return tiff_io.getvalue(), len(images)


@app.route(route="convertpdf2tiff")
def convertpdf2tiff(req: func.HttpRequest) -> func.HttpResponse:
    """Convert an uploaded PDF (multipart/form-data, field 'file') to a binary TIFF."""
    logging.info('PDF to TIFF conversion function triggered.')

    try:
        pdf_file = req.files.get('file')
        if not pdf_file:
            return func.HttpResponse(
                "Please upload a PDF file using 'file' parameter in multipart/form-data.",
                status_code=400,
            )

        pdf_bytes = pdf_file.read()
        tiff_bytes, pages = _render_pdf_to_tiff(pdf_bytes)
        logging.info(f'Successfully converted PDF with {pages} page(s) to TIFF.')

        return func.HttpResponse(
            body=tiff_bytes,
            mimetype='image/tiff',
            status_code=200,
            headers={'Content-Disposition': 'attachment; filename="converted.tiff"'},
        )

    except Exception as e:
        logging.error(f'Error converting PDF to TIFF: {str(e)}')
        return func.HttpResponse(
            f"Error converting PDF to TIFF: {str(e)}",
            status_code=500,
        )


@app.route(route="convertpdf2tiff_base64")
def convertpdf2tiff_base64(req: func.HttpRequest) -> func.HttpResponse:
    """Convert a base64-encoded PDF (JSON: 'fileContent') to a base64 TIFF (JSON).

    This is the endpoint the Power Automate flow calls. Same request/response
    contract as before, but the base64 decoding is now resilient to double
    encoding, data-uri prefixes, quotes and whitespace — the inputs that were
    causing 'Failed to open stream' 500s.
    """
    logging.info('PDF to TIFF conversion (base64) function triggered.')

    try:
        try:
            req_body = req.get_json()
        except ValueError:
            return func.HttpResponse(
                json.dumps({"error": "Request body must be valid JSON with a 'fileContent' field."}),
                mimetype='application/json',
                status_code=400,
            )

        if not isinstance(req_body, dict):
            return func.HttpResponse(
                json.dumps({"error": "Request body must be a JSON object with a 'fileContent' field."}),
                mimetype='application/json',
                status_code=400,
            )

        # Primary field is 'fileContent'; accept a few common aliases too.
        pdf_base64 = (
            req_body.get('fileContent')
            or req_body.get('$content')
            or req_body.get('contentBytes')
            or req_body.get('file')
            or req_body.get('base64')
        )
        filename = req_body.get('filename', 'converted.pdf')

        if not pdf_base64:
            return func.HttpResponse(
                json.dumps({"error": "Please provide 'fileContent' as a base64-encoded string in the JSON body."}),
                mimetype='application/json',
                status_code=400,
            )

        pdf_bytes = _decode_base64_pdf(pdf_base64)
        tiff_bytes, pages = _render_pdf_to_tiff(pdf_bytes)
        tiff_base64 = base64.b64encode(tiff_bytes).decode('utf-8')

        logging.info(f'Successfully converted PDF with {pages} page(s) to TIFF.')

        # Swap the extension for .tiff (handles .pdf/.PDF or any/other extension).
        base = filename.rsplit('.', 1)[0] if '.' in filename else filename
        tiff_filename = base + '.tiff'

        return func.HttpResponse(
            json.dumps({
                "success": True,
                "fileContent": tiff_base64,
                "filename": tiff_filename,
                "pages": pages,
            }),
            mimetype='application/json',
            status_code=200,
        )

    except ValueError as ve:
        # Bad input (empty payload, not a PDF, etc.) -> 400 with an actionable message.
        logging.error(f'Invalid request content: {str(ve)}')
        return func.HttpResponse(
            json.dumps({"error": str(ve)}),
            mimetype='application/json',
            status_code=400,
        )
    except Exception as e:
        logging.error(f'Error converting PDF to TIFF: {str(e)}')
        return func.HttpResponse(
            json.dumps({"error": f"Error converting PDF to TIFF: {str(e)}"}),
            mimetype='application/json',
            status_code=500,
        )
