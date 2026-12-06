"""Write canvas.html and fixtures.json (PNG data URIs) for the bridge test.

Usage: python tests/canvas_bridge/fixtures.py OUT_DIR
"""

import base64
import io
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw


def _uri(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _page(kind: str, n: int, scale: int) -> Image.Image:
    w, h = 300 * scale, 420 * scale
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    if kind == "handwriting":
        for i in range(6):
            y = (40 + 30 * i + n * 3) * scale
            d.line([(20 * scale, y), (140 * scale, y - 12 * scale), (280 * scale, y)], "black", 2)
    elif kind == "typed":
        for i in range(8):
            d.text(
                (20 * scale, (30 + 20 * i) * scale), f"Typed PDF line {i} page {n}", fill="black"
            )
    return im


def build() -> dict:
    def doc(name, kind, pages, file_type, source, text_source, text):
        return {
            "name": name,
            "file_type": file_type,
            "render_source": source,
            "text_source": text_source,
            "pages": [
                {
                    "img": _uri(_page(kind, n, 1)),
                    "full": _uri(_page(kind, n, 2)),
                    "w": 300,
                    "h": 420,
                    "text": text.format(n=n),
                    "ocr": f"Erkannte Handschrift Seite {n}",
                }
                for n in range(1, pages + 1)
            ],
        }

    docs = [
        doc("Notizbuch", "handwriting", 10, "notebook", "strokes", "none", ""),
        doc("Tipp.pdf", "typed", 1, "pdf", "pdf", "pdf", "Getippter Text auf Seite {n}"),
        doc("Leer", "blank", 1, "notebook", "strokes", "none", ""),
    ]
    return {d["name"]: d for d in docs}


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    from remarkable_mcp.app_canvas import _CANVAS_HTML

    (out / "canvas.html").write_text(_CANVAS_HTML, encoding="utf-8")
    (out / "fixtures.json").write_text(json.dumps(build()), encoding="utf-8")
