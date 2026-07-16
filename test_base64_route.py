"""
End-to-end test of convertpdf2tiff_base64 against the DEPLOYED contract:
  request : JSON { "fileContent": "<base64>", "filename": "x.pdf" }
  response: JSON { "success": true, "fileContent": "<base64 tiff>", "filename", "pages" }
Runs without the Functions runtime by building real HttpRequest objects.
"""
import base64, json, io
import azure.functions as func
from PIL import Image, ImageSequence
import function_app

handler = getattr(function_app, "convertpdf2tiff_base64")
if hasattr(handler, "_func"):
    handler = handler._func

with open("samples/ISE Invoice- 4093171  PO- 2100032.PDF", "rb") as f:
    pdf = f.read()
b64 = base64.b64encode(pdf).decode("ascii")                       # correct single-encode
b64_double = base64.b64encode(b64.encode()).decode("ascii")       # the production bug

def req(obj):
    body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj).encode()
    return func.HttpRequest(method="POST", url="/api/convertpdf2tiff_base64",
                            headers={"Content-Type": "application/json"}, body=body)

def summarize(resp):
    ct = resp.mimetype
    try:
        data = json.loads(resp.get_body())
    except Exception:
        return f"HTTP {resp.status_code} ({ct}) non-JSON: {resp.get_body()[:80]!r}"
    if resp.status_code == 200 and data.get("success"):
        tiff = base64.b64decode(data["fileContent"])
        im = Image.open(io.BytesIO(tiff))
        frames = sum(1 for _ in ImageSequence.Iterator(im))
        return (f"HTTP 200 success | pages={data['pages']} filename={data['filename']} "
                f"| TIFF {frames} frame(s) {im.size} {len(tiff)}B")
    return f"HTTP {resp.status_code} | {json.dumps(data)[:130]}"

cases = [
    ("correct: fileContent = single base64",      req({"fileContent": b64, "filename": "ISE Invoice.PDF"})),
    ("PRODUCTION BUG: double-encoded fileContent", req({"fileContent": b64_double, "filename": "ISE Invoice.PDF"})),
    ("data-uri prefixed",                          req({"fileContent": "data:application/pdf;base64," + b64})),
    ("whitespace/newlines in base64",             req({"fileContent": b64[:80] + "\n " + b64[80:]})),
    ("contentBytes alias",                         req({"contentBytes": b64})),
    ("missing fileContent -> 400",                 req({"filename": "x.pdf"})),
    ("not JSON -> 400",                            req(b"this is not json")),
    ("garbage base64 -> 400",                      req({"fileContent": "hello world not a pdf"})),
]

for label, r in cases:
    try:
        print(f"[{label}]\n   {summarize(handler(r))}")
    except Exception as e:
        print(f"[{label}]\n   EXCEPTION {type(e).__name__}: {e}")
