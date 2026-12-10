"""Turns a file attached to a chat message into something the chat model can read.

Two kinds of file are accepted, and they reach the model differently:

- **Documents** (PDF, Word, text, spreadsheets, JSON, Markdown). The AI
  gateway this project talks to (PortKey) has no native file-upload support,
  so a professor can't just hand the model a PDF the way they might in a
  consumer chat product. This module reuses the same document readers the
  ``translate``/``transcribe`` commands rely on (``src/processors/``) to pull
  the text out on our side first, and that text is sent as ordinary chat
  content — the model never sees the original file, only the words inside it.
  This works with every model.
- **Images** (photographs, scans, screenshots). There is no text to pull out
  of a picture, so the picture itself is sent, the same way the
  ``transcribe`` command sends a scanned page. Only a model that can read
  images (``supports_vision`` in the model catalog) can be given one. Images
  are tidied up first — formats not every service accepts are converted and
  very large ones are made smaller (see ``prepare_image()``).

Kept as a plain module (not a ``SandboxProcessor``-registered service) because
none of this costs AI-gateway tokens or needs a professor's API key — it's
pure local file handling, the same as any of the CLI's own document
processors.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from pathlib import Path

from src.processors.constants import IMAGE_EXTENSIONS
from src.processors.docx_processor import DocxProcessor
from src.processors.excel_processor import ExcelProcessor
from src.processors.json_processor import JsonProcessor
from src.processors.markdown_processor import MarkdownProcessor
from src.processors.pdf_processor import PDFProcessor
from src.processors.txt_processor import TxtProcessor
from src.runtime.file_types import _EXT_TYPES

# Extraction pages are rejoined into one block regardless of size, so this
# just needs to be comfortably larger than MAX_ATTACHMENT_CHARS to avoid the
# page splitter fragmenting a document unnecessarily on the way there.
_PAGE_SPLIT_TARGET = 1_000_000

# Rejected up front, before any parsing is attempted, so a huge file doesn't
# tie up the request just to fail later — 20 MB comfortably covers a long
# scanned-text PDF or a large spreadsheet while staying well short of
# anything that would take noticeable time to read into memory.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

# Applied after extraction, since a small file can still expand into a lot
# of text (e.g. a JSON file's indented rendering). ~120,000 characters is
# roughly 30,000 tokens at a conservative 4-characters-per-token estimate —
# generous for a reference document, but small enough that one attachment
# can't quietly dominate a professor's monthly budget once it's resent with
# every later turn (see ChatService's docstring on why the whole
# conversation, attachments included, is resent on every turn).
MAX_ATTACHMENT_CHARS = 120_000

# Extensions this module can read text out of. An image isn't "text to
# extract", so images are kept out of this list and have one of their own.
SUPPORTED_EXTENSIONS: tuple[str, ...] = tuple(
    ext for ext, (file_type, _label) in _EXT_TYPES.items() if file_type != "image"
)

# Extensions accepted as images — the same ones the CLI recognises as scans.
SUPPORTED_IMAGE_EXTENSIONS: tuple[str, ...] = IMAGE_EXTENSIONS

# Image formats every vision-capable service accepts, sent unchanged when they
# are small enough. BMP and TIFF are not among them (a scanner's TIFF is
# common, and would be refused), so those are always converted to PNG.
_SENT_AS_THEY_ARE: dict[str, str] = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}

# The longest side, in pixels, an image is sent at. Services shrink anything
# bigger themselves and charge for the pixels either way, so a 6000-pixel phone
# photograph would cost several times what the model actually looks at. 2,048
# is the most the larger services use, so nothing they would see is lost.
MAX_IMAGE_SIDE = 2048

# The largest image file sent. Anthropic's models refuse an image over 5 MB
# once it has been converted to text for sending (which makes it a third
# larger), so this stays comfortably under that.
MAX_IMAGE_BYTES = 3_500_000


class AttachmentError(Exception):
    """Raised when an uploaded file can't be turned into a chat attachment.

    Always carries a message written to be shown directly to the professor
    who uploaded the file, not just logged — e.g. "that file type isn't
    supported" or "that document is too long to attach."
    """


@dataclass
class ExtractedDocument:
    """The text pulled out of one uploaded document, ready to attach to a chat turn.

    Args:
        filename: The original filename, used to label the attachment in
                  the conversation.
        text: The document's extracted text content.
        char_count: ``len(text)`` — kept as its own field so the UI can show
                    a size hint without recomputing it.
    """

    filename: str
    text: str
    char_count: int


def extract_text(file_path: str, filename: str) -> ExtractedDocument:
    """Read an uploaded document from disk and return its text content.

    Args:
        file_path: Where the uploaded file was saved (typically a temporary
                   path) — this is what actually gets opened and read.
        filename: The original filename the professor uploaded it as. Only
                  its extension is used (to pick the right reader); the rest
                  is carried through purely as a label.

    Returns:
        The document's extracted text, ready to send to the chat model.

    Raises:
        AttachmentError: If the file's extension isn't one this module can
                         read, the file is larger than ``MAX_UPLOAD_BYTES``,
                         the extracted text is longer than
                         ``MAX_ATTACHMENT_CHARS``, the file couldn't be
                         parsed (corrupted, password-protected, etc.), or no
                         readable text was found at all.
    """
    _, ext = os.path.splitext(filename.lower())
    if ext not in SUPPORTED_EXTENSIONS:
        raise _unsupported(filename)

    try:
        size = os.path.getsize(file_path)
    except OSError as e:
        raise AttachmentError(f"Couldn't read '{filename}': {e}") from e
    if size > MAX_UPLOAD_BYTES:
        raise AttachmentError(
            f"'{filename}' is too large to attach "
            f"({size / (1024 * 1024):.1f} MB, limit is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)."
        )

    file_type = _EXT_TYPES[ext][0]
    try:
        pages = _extract_pages(file_type, file_path)
    except AttachmentError:
        raise
    except Exception as e:
        raise AttachmentError(f"Couldn't read '{filename}': {e}") from e

    text = "\n\n".join(page for page in pages if page).strip()
    if not text:
        raise AttachmentError(f"No readable text was found in '{filename}'.")

    if len(text) > MAX_ATTACHMENT_CHARS:
        raise AttachmentError(
            f"'{filename}' is too long to attach ({len(text):,} characters, limit is "
            f"{MAX_ATTACHMENT_CHARS:,}). Try attaching a shorter excerpt, or use this "
            "package's `translate`/`transcribe` commands, which are built for full-length documents."
        )

    return ExtractedDocument(filename=filename, text=text, char_count=len(text))


def _extract_pages(file_type: str, file_path: str) -> list[str]:
    """Dispatch to the right processor for *file_type* and return its text pages."""
    if file_type == "pdf":
        processor = PDFProcessor()
        with open(file_path, "rb") as f:
            return [processor.process_page(page) for page in processor.process_pdf(f)]
    if file_type == "docx":
        with open(file_path, "rb") as f:
            return DocxProcessor.process_docx_with_pages(f, _PAGE_SPLIT_TARGET)
    if file_type == "txt":
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            return TxtProcessor.process_txt_with_pages(f, _PAGE_SPLIT_TARGET)
    if file_type == "excel":
        return ExcelProcessor.process_excel_with_pages(file_path, _PAGE_SPLIT_TARGET)
    if file_type == "json":
        return JsonProcessor.process_json_with_pages(file_path, _PAGE_SPLIT_TARGET)
    if file_type == "markdown":
        return MarkdownProcessor.process_markdown_with_pages(file_path, _PAGE_SPLIT_TARGET)
    # SUPPORTED_EXTENSIONS is derived from _EXT_TYPES minus 'image', so every
    # file_type reaching here should already be one of the branches above —
    # this only fires if a new extension is added to _EXT_TYPES without a
    # matching reader here.
    raise AttachmentError(f"No reader configured for file type '{file_type}'.")


def _unsupported(filename: str) -> AttachmentError:
    """The error for a file that is neither a document nor an image this module accepts."""
    documents = ", ".join(sorted(SUPPORTED_EXTENSIONS))
    images = ", ".join(sorted(SUPPORTED_IMAGE_EXTENSIONS))
    return AttachmentError(
        f"'{filename}' isn't a supported file type for attachments. "
        f"Documents: {documents}. Images, for models that can read them: {images}."
    )


def is_image(filename: str) -> bool:
    """Return ``True`` if *filename* names a picture rather than a document.

    Decided by the extension alone, the same way documents are told apart.
    Whether the file really is a picture is checked later, by
    ``prepare_image()``.
    """
    return os.path.splitext(filename.lower())[1] in SUPPORTED_IMAGE_EXTENSIONS


@dataclass
class PreparedImage:
    """An attached picture, ready to be kept with its conversation and shown to a model.

    Args:
        filename: The name the professor uploaded it under, used to label it.
        data: The picture itself, as it will be saved and sent.
        extension: The file extension ``data`` should be saved with —
                   ``'.png'`` for a converted TIFF, for example, even though
                   ``filename`` still ends in ``.tiff``.
        width: Its width in pixels, as it will be sent.
        height: Its height in pixels, as it will be sent.
    """

    filename: str
    data: bytes
    extension: str
    width: int
    height: int


def prepare_image(data: bytes, filename: str) -> PreparedImage:
    """Check that an uploaded file is a picture, and make it fit to send to a model.

    A picture that is already in a format every service accepts and is small
    enough is kept exactly as it was. Otherwise it is converted — BMP and TIFF
    to PNG, which every service accepts — and halved in size until its longest
    side is at most ``MAX_IMAGE_SIDE`` pixels and the file is at most
    ``MAX_IMAGE_BYTES``. A JPEG photograph that has to be made smaller stays
    a JPEG. Anything else is saved as a PNG, or as a JPEG (the format a camera
    uses) if it is still too large as a PNG, unless it has transparent parts,
    which a JPEG cannot hold.

    Args:
        data: The uploaded file.
        filename: The name it was uploaded under. Its extension says what
                  kind of picture it should be.

    Returns:
        The picture as it should be kept and sent.

    Raises:
        AttachmentError: If the extension isn't an image one, the upload is
                         over ``MAX_UPLOAD_BYTES``, or the file can't be read
                         as a picture (it is damaged, or not really the kind
                         of file its name says).
    """
    import fitz  # PyMuPDF; imported here because only pictures need it

    ext = os.path.splitext(filename.lower())[1]
    if ext not in SUPPORTED_IMAGE_EXTENSIONS:
        raise _unsupported(filename)
    if len(data) > MAX_UPLOAD_BYTES:
        raise AttachmentError(
            f"'{filename}' is too large to attach "
            f"({len(data) / (1024 * 1024):.1f} MB, limit is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)."
        )

    try:
        pix = fitz.Pixmap(data)
    except Exception as e:
        # PyMuPDF cannot open WebP. A WebP picture is passed on unopened when
        # its first bytes say it is one and it is small enough to send, since
        # every service that reads images accepts the format.
        if ext == ".webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            if len(data) <= MAX_IMAGE_BYTES:
                return PreparedImage(filename, data, ".webp", 0, 0)
            raise AttachmentError(
                f"'{filename}' is too large to send as a WebP picture "
                f"({len(data) / (1024 * 1024):.1f} MB). Save it as a PNG or JPEG and attach that."
            ) from e
        raise AttachmentError(f"Couldn't read '{filename}' as a picture.") from e

    if (ext in _SENT_AS_THEY_ARE and max(pix.width, pix.height) <= MAX_IMAGE_SIDE
            and len(data) <= MAX_IMAGE_BYTES):
        return PreparedImage(filename, data, ext, pix.width, pix.height)

    # Colours a PNG or JPEG can hold: grey or red-green-blue. A print-shop
    # scan in CMYK is turned into the second.
    if pix.colorspace is None or pix.colorspace.n not in (1, 3):
        pix = fitz.Pixmap(fitz.csRGB, pix)
    while max(pix.width, pix.height) > MAX_IMAGE_SIDE:
        pix.shrink(1)  # halves both sides
    # A photograph that came as a JPEG stays one: as a PNG it is several times
    # the size for nothing a model would see, and every later message in the
    # conversation sends it again.
    photograph = ext in (".jpg", ".jpeg") and not pix.alpha
    while True:
        if photograph:
            out, out_ext = pix.tobytes("jpg", jpg_quality=85), ".jpg"
        else:
            out, out_ext = pix.tobytes("png"), ".png"
            if len(out) > MAX_IMAGE_BYTES and not pix.alpha:
                out, out_ext = pix.tobytes("jpg", jpg_quality=85), ".jpg"
        if len(out) <= MAX_IMAGE_BYTES or min(pix.width, pix.height) < 64:
            return PreparedImage(filename, out, out_ext, pix.width, pix.height)
        pix.shrink(1)


def image_data_url(path: Path) -> str:
    """Return a kept picture written out as text, the way a model is sent one.

    Services take a picture inside the request itself, as a "data URL": its
    kind followed by its contents in base64 (a way of writing any file as
    plain letters and digits), e.g. ``data:image/png;base64,iVBOR...``.

    Args:
        path: The picture, as kept in its conversation's folder.

    Returns:
        The data URL.

    Raises:
        OSError: If the file can't be read.
    """
    media_type = _SENT_AS_THEY_ARE.get(path.suffix.lower(), "image/png")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{media_type};base64,{encoded}"
