"""Offline OCR for image-based PDF pages; evidence always needs visual review."""

import hashlib
import threading
from collections import OrderedDict

_engine = None
_lock = threading.Lock()
_cache = OrderedDict()
_cache_bytes = 0
_cache_lock = threading.Lock()


def engine():
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR

        _engine = RapidOCR()
    return _engine


def _recognize(raw, number):
    import pypdfium2 as pdfium

    with _lock:
        document = pdfium.PdfDocument(raw)
        try:
            page = document[number - 1]
            scale = min(3, 2400 / max(page.get_width(), page.get_height()))
            bitmap = page.render(scale=scale)
            try:
                result = engine()(bitmap.to_pil())
            finally:
                bitmap.close()
                page.close()
        finally:
            document.close()
    if result.boxes is None:
        return ()
    return tuple(
        (tuple(tuple(float(v) for v in point) for point in box), text, float(score))
        for box, text, score in zip(result.boxes, result.txts, result.scores)
    )


def ocr_page(raw, number, url, *, content_hash=None):
    from clearprice.extraction.html import extract_text

    global _cache_bytes
    key = (content_hash or hashlib.sha256(raw).hexdigest(), number)
    with _cache_lock:
        blocks = _cache.get(key)
        if blocks is not None:
            _cache.move_to_end(key)
    if blocks is None:
        blocks = _recognize(raw, number)
        size = len(repr(blocks).encode("utf-8"))
        if size <= 8 * 1024 * 1024:
            with _cache_lock:
                if key not in _cache:
                    while _cache and (_cache_bytes + size > 8 * 1024 * 1024 or len(_cache) >= 128):
                        _, old = _cache.popitem(last=False)
                        _cache_bytes -= len(repr(old).encode("utf-8"))
                    _cache[key] = blocks
                    _cache_bytes += size
    if not blocks:
        return [], 0
    blocks = sorted(
        blocks, key=lambda item: (min(p[1] for p in item[0]), min(p[0] for p in item[0]))
    )
    lines = []
    for box, text, score in blocks:
        y = sum(p[1] for p in box) / 4
        height = max(p[1] for p in box) - min(p[1] for p in box)
        target = next(
            (line for line in reversed(lines[-3:]) if abs(line["y"] - y) < max(8, height * 0.45)),
            None,
        )
        if target is None:
            target = {"y": y, "parts": []}
            lines.append(target)
        target["parts"].append((min(p[0] for p in box), text, float(score)))
    context = " ".join(text for _, text, _ in blocks)[:1000]
    rows = []
    characters = 0
    for line in lines:
        parts = sorted(line["parts"])
        text = " ".join(p[1] for p in parts)
        characters += len(text)
        for row in extract_text(text, url, "pdf OCR", page=number, context=context):
            row["ocr_confidence"] = min(p[2] for p in parts)
            row["extraction_issues"].append(
                "OCR reading: verify the amount and exam against the PDF page"
            )
            row["confidence"] = "needs review"
            rows.append(row)
    return rows, characters
