"""PDFs that carry their own text are read directly, scans still go to OCR."""

import fitz
import pytest

from asclepius.config import AppConfig, OcrProviderEntry
from asclepius.pipeline import ocr

ROWS = [
    ("Emoglobina Glicata (HbA1c)", "31,0", "mmol/mol"),
    ("Alanina amminotransferasi (ALT)", "96", "U/L"),
    ("Proteine Totali", "71,7", "g/L"),
]


def _add_text_page(doc, rows=ROWS, render_mode=0):
    page = doc.new_page()
    for i, (name, value, unit) in enumerate(rows):
        y = 100 + i * 40
        # The value sits a point lower, as in real lab reports.
        for x, dy, text in ((50, 0, name), (300, 1, value), (400, 0, unit)):
            page.insert_text((x, y + dy), text, render_mode=render_mode)
    return page


def _add_image(page, share):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 50, 50), False)
    pix.clear_with(200)
    rect = fitz.Rect(0, 0, page.rect.width, page.rect.height * share)
    page.insert_image(rect, pixmap=pix, keep_proportion=False)


@pytest.fixture
def config():
    cfg = AppConfig()
    cfg.ocr.providers = [
        OcrProviderEntry(id="v", name="Vision", type="llm_vision", enabled=True, priority=1)
    ]
    return cfg


@pytest.fixture
def vision_calls(monkeypatch):
    calls = []

    async def fake(b64_image, config, model, provider_entry=None):
        calls.append(model)
        return "text from the vision model"

    monkeypatch.setattr(ocr, "_llm_vision_page_with_retry", fake)
    return calls


def _save(doc, tmp_path):
    path = tmp_path / "report.pdf"
    doc.save(str(path))
    doc.close()
    return str(path)


@pytest.mark.parametrize("provider_id", [None, "v"])
async def test_digital_pdf_is_read_directly(tmp_path, config, vision_calls, provider_id):
    doc = fitz.open()
    _add_image(_add_text_page(doc), 0.05)  # a logo does not make it a scan
    _add_text_page(doc)

    text, confidence, engine = await ocr.extract_text(
        _save(doc, tmp_path), config, ocr_provider_id=provider_id
    )

    assert vision_calls == []
    assert engine == ocr.PDF_TEXT_ENGINE
    assert confidence == 1.0
    row = next(line for line in text.splitlines() if "HbA1c" in line)
    assert row == "Emoglobina Glicata (HbA1c)   31,0   mmol/mol"
    # ``ocr_page_cache`` splits pages on blank lines.
    assert len(text.split("\n\n")) == 2


def _scan(doc):
    _add_image(_add_text_page(doc), 1.0)


def _hidden_text(doc):
    _add_text_page(doc, render_mode=3)


def _short_text(doc):
    _add_text_page(doc, rows=[("Pag. 1", "di", "3")])


def _image_only(doc):
    _add_image(doc.new_page(), 0.1)


@pytest.mark.parametrize("build", [_scan, _hidden_text, _short_text, _image_only])
async def test_page_without_usable_text_goes_to_ocr(tmp_path, config, vision_calls, build):
    doc = fitz.open()
    build(doc)

    text, _, engine = await ocr.extract_text(_save(doc, tmp_path), config)

    assert len(vision_calls) == 1
    assert (text, engine) == ("text from the vision model", "Vision")


async def test_mixed_pdf_sends_only_scanned_pages(tmp_path, config, vision_calls):
    doc = fitz.open()
    _add_text_page(doc)
    _scan(doc)

    text, _, engine = await ocr.extract_text(_save(doc, tmp_path), config)

    assert len(vision_calls) == 1
    assert engine == "Vision"
    first, second = text.split("\n\n")
    assert "31,0" in first
    assert second == "text from the vision model"


async def test_empty_page_does_not_force_ocr(tmp_path, config, vision_calls):
    doc = fitz.open()
    _add_text_page(doc)
    doc.new_page()

    _, _, engine = await ocr.extract_text(_save(doc, tmp_path), config)

    assert vision_calls == []
    assert engine == ocr.PDF_TEXT_ENGINE


def test_unreadable_characters():
    assert all(map(ocr._is_unreadable, "\ufffd\ue001\x01"))
    assert not any(map(ocr._is_unreadable, "µg/L è ≥\t\n"))


async def test_broken_pdf_falls_through_to_providers(tmp_path, config, vision_calls):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"not a pdf")

    assert await ocr.extract_text(str(path), config) == ("", 0.0, "none")
