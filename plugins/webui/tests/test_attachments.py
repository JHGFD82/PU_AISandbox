"""Tests for plugins/webui/src/attachments.py — turning an uploaded document into chat-ready text.

Registered the same way conversation.py/app.py are (see plugin.py and
conftest.py), so this module is imported here via sys.modules under its
flat name rather than a normal dotted import.
"""

from __future__ import annotations

import json
import sys

import pytest

attachments = sys.modules["_pu_webui_attachments"]


def _write(tmp_path, name: str, content: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


class TestUnsupportedAndMissingFiles:
    def test_unsupported_extension_raises(self, tmp_path):
        path = _write(tmp_path, "notes.exe", b"whatever")
        with pytest.raises(attachments.AttachmentError, match="isn't a supported file type"):
            attachments.extract_text(path, "notes.exe")

    def test_image_extension_is_not_supported(self, tmp_path):
        # Images are handled elsewhere (OCR/vision), not as text attachments.
        path = _write(tmp_path, "photo.png", b"\x89PNG\r\n\x1a\n")
        with pytest.raises(attachments.AttachmentError, match="isn't a supported file type"):
            attachments.extract_text(path, "photo.png")

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(attachments.AttachmentError, match="Couldn't read"):
            attachments.extract_text(str(tmp_path / "missing.txt"), "missing.txt")


class TestTxt:
    def test_extracts_plain_text(self, tmp_path):
        path = _write(tmp_path, "notes.txt", b"Hello from a text file.\n\nSecond paragraph.")
        doc = attachments.extract_text(path, "notes.txt")
        assert "Hello from a text file." in doc.text
        assert "Second paragraph." in doc.text
        assert doc.filename == "notes.txt"
        assert doc.char_count == len(doc.text)

    def test_empty_file_raises(self, tmp_path):
        path = _write(tmp_path, "empty.txt", b"")
        with pytest.raises(attachments.AttachmentError, match="No readable text"):
            attachments.extract_text(path, "empty.txt")


class TestMarkdown:
    def test_extracts_markdown(self, tmp_path):
        path = _write(tmp_path, "readme.md", b"# Title\n\nSome *markdown* content.")
        doc = attachments.extract_text(path, "readme.md")
        assert "Title" in doc.text
        assert "markdown" in doc.text


class TestJson:
    def test_extracts_json(self, tmp_path):
        path = _write(tmp_path, "data.json", json.dumps({"a": 1, "b": "text"}).encode())
        doc = attachments.extract_text(path, "data.json")
        assert "a" in doc.text and "1" in doc.text

    def test_invalid_json_raises(self, tmp_path):
        path = _write(tmp_path, "bad.json", b"{not valid json")
        with pytest.raises(attachments.AttachmentError, match="Couldn't read"):
            attachments.extract_text(path, "bad.json")


class TestDocx:
    def test_extracts_docx_paragraphs(self, tmp_path):
        from docx import Document

        doc_obj = Document()
        doc_obj.add_paragraph("First paragraph of the attached memo.")
        doc_obj.add_paragraph("Second paragraph with more detail.")
        path = tmp_path / "memo.docx"
        doc_obj.save(str(path))

        doc = attachments.extract_text(str(path), "memo.docx")
        assert "First paragraph of the attached memo." in doc.text
        assert "Second paragraph with more detail." in doc.text

    def test_corrupted_docx_raises(self, tmp_path):
        path = _write(tmp_path, "broken.docx", b"not a real docx file")
        with pytest.raises(attachments.AttachmentError, match="Couldn't read"):
            attachments.extract_text(path, "broken.docx")


class TestExcel:
    def test_extracts_excel_rows(self, tmp_path):
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append(["Name", "Score"])
        ws.append(["Ada", 95])
        path = tmp_path / "grades.xlsx"
        wb.save(str(path))

        doc = attachments.extract_text(str(path), "grades.xlsx")
        assert "Ada" in doc.text
        assert "Score" in doc.text


class TestPdf:
    def test_extracts_pdf_text(self, tmp_path):
        from reportlab.pdfgen import canvas

        path = tmp_path / "paper.pdf"
        c = canvas.Canvas(str(path))
        c.drawString(72, 700, "Hello PDF world, this is a test attachment.")
        c.save()

        doc = attachments.extract_text(str(path), "paper.pdf")
        assert "Hello PDF world" in doc.text


class TestSizeLimits:
    def test_upload_over_byte_cap_is_rejected_before_parsing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 10)
        path = _write(tmp_path, "big.txt", b"x" * 100)
        with pytest.raises(attachments.AttachmentError, match="too large to attach"):
            attachments.extract_text(str(path), "big.txt")

    def test_extracted_text_over_char_cap_is_rejected_not_truncated(self, tmp_path, monkeypatch):
        monkeypatch.setattr(attachments, "MAX_ATTACHMENT_CHARS", 20)
        path = _write(tmp_path, "long.txt", b"This piece of text is definitely longer than twenty characters.")
        with pytest.raises(attachments.AttachmentError, match="too long to attach"):
            attachments.extract_text(str(path), "long.txt")

    def test_supported_extensions_excludes_images(self):
        assert ".png" not in attachments.SUPPORTED_EXTENSIONS
        assert ".pdf" in attachments.SUPPORTED_EXTENSIONS
        assert ".docx" in attachments.SUPPORTED_EXTENSIONS


class TestExtractedDocument:
    def test_char_count_matches_text_length(self, tmp_path):
        path = _write(tmp_path, "notes.txt", b"exactly this many characters")
        doc = attachments.extract_text(path, "notes.txt")
        assert doc.char_count == len(doc.text)
        assert isinstance(doc, attachments.ExtractedDocument)


def _picture(width: int, height: int, fmt: str = "png", alpha: bool = False) -> bytes:
    """A plain grey picture of the given size, as the bytes of a file."""
    import fitz

    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), 1 if alpha else 0)
    pix.clear_with(180)
    return pix.tobytes(fmt)


class TestPictures:
    def test_pictures_are_told_from_documents_by_name(self):
        assert attachments.is_image("Scan 3.JPG")
        assert attachments.is_image("page.tiff")
        assert not attachments.is_image("notes.txt")
        assert not attachments.is_image("no-extension")

    def test_a_small_png_is_kept_exactly_as_it_was(self):
        data = _picture(40, 30)
        picture = attachments.prepare_image(data, "small.png")
        assert picture.data == data
        assert picture.extension == ".png"
        assert (picture.width, picture.height) == (40, 30)

    def test_a_large_picture_is_made_smaller(self):
        picture = attachments.prepare_image(_picture(5000, 3000, "jpg"), "photo.jpg")
        assert max(picture.width, picture.height) <= attachments.MAX_IMAGE_SIDE
        assert len(picture.data) <= attachments.MAX_IMAGE_BYTES

    def test_a_photograph_made_smaller_stays_a_jpeg(self):
        """As a PNG a camera's photograph is several times the size, and it is
        sent again with every later message."""
        picture = attachments.prepare_image(_picture(5000, 3000, "jpg"), "_DSC4175.jpg")
        assert picture.extension == ".jpg"
        assert picture.data.startswith(b"\xff\xd8")

    def test_a_format_services_refuse_is_converted(self, tmp_path):
        """A scanner's TIFF is common, and would be turned down as it is."""
        import subprocess

        png = tmp_path / "page.png"
        png.write_bytes(_picture(60, 40))
        tiff = tmp_path / "page.tiff"
        made = subprocess.run(["sips", "-s", "format", "tiff", str(png), "--out", str(tiff)],
                              capture_output=True)
        if made.returncode != 0 or not tiff.exists():
            pytest.skip("no way to make a TIFF on this computer")
        picture = attachments.prepare_image(tiff.read_bytes(), "page.tiff")
        assert picture.extension == ".png"
        assert picture.data.startswith(b"\x89PNG")

    def test_something_that_is_not_a_picture_is_refused(self):
        with pytest.raises(attachments.AttachmentError, match="as a picture"):
            attachments.prepare_image(b"definitely not an image", "fake.png")

    def test_a_webp_is_passed_on_unopened(self):
        """PyMuPDF can't open WebP, but every service that reads images accepts it."""
        data = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
        picture = attachments.prepare_image(data, "photo.webp")
        assert picture.data == data and picture.extension == ".webp"

    def test_a_document_name_is_not_prepared_as_a_picture(self):
        with pytest.raises(attachments.AttachmentError, match="isn't a supported file type"):
            attachments.prepare_image(_picture(10, 10), "notes.txt")

    def test_a_kept_picture_is_written_out_as_a_data_url(self, tmp_path):
        path = tmp_path / "small.png"
        path.write_bytes(_picture(4, 4))
        url = attachments.image_data_url(path)
        assert url.startswith("data:image/png;base64,iVBOR")
