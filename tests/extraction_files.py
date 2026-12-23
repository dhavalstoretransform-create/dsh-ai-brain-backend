"""Deterministic sample inputs for the Stage 3.5 extraction tests (valid and malicious).

PDFs are assembled by hand (exact cross-reference table), DOCX files with python-docx or by
rewriting the ZIP package. Nothing here touches the network or the filesystem outside tmp_path.
"""

import hashlib
import io
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import docx
import pypdf

from app.modules.extraction import sandbox
from app.modules.extraction.runner import SandboxLimits
from app.modules.extraction.types import ExtractionContext, ExtractionFailed, ExtractionLimits, InputFormat

# --- PDF -----------------------------------------------------------------------------------------

_IMAGE_1PX = b"\xff\x00\x00"  # one RGB pixel


def _escape(text: str) -> bytes:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")


def build_pdf(
    pages: list[str | None],
    *,
    image_pages: frozenset[int] = frozenset(),
    title: str | None = None,
    author: str | None = None,
) -> bytes:
    """One page per entry: ``str`` lines are drawn as text (``\\n`` = new line), ``None`` = blank.

    ``image_pages`` (0-based) also draw an image XObject on that page (a "scanned" page).
    """
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog = add(b"")  # placeholder, filled below
    pages_obj = add(b"")
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    image = add(
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceRGB "
        b"/BitsPerComponent 8 /Length 3 >>\nstream\n" + _IMAGE_1PX + b"\nendstream"
    )
    kids: list[int] = []
    for index, text in enumerate(pages):
        ops = b""
        if index in image_pages:
            ops += b"q 500 0 0 700 50 50 cm /Im1 Do Q\n"
        if text:
            ops += b"BT /F1 12 Tf 14 TL 72 720 Td\n"
            for line in text.split("\n"):
                ops += b"(" + _escape(line) + b") Tj T*\n"
            ops += b"ET\n"
        content = add(b"<< /Length %d >>\nstream\n" % len(ops) + ops + b"endstream")
        resources = b"<< /Font << /F1 %d 0 R >>" % font
        if index in image_pages:
            resources += b" /XObject << /Im1 %d 0 R >>" % image
        resources += b" >>"
        kids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources %s /Contents %d 0 R >>"
                % (pages_obj, resources, content)
            )
        )
    objects[catalog - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages_obj
    objects[pages_obj - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids),
        len(kids),
    )
    info_parts = b""
    if title:
        info_parts += b"/Title (" + _escape(title) + b") "
    if author:
        info_parts += b"/Author (" + _escape(author) + b") "
    info = add(b"<< " + info_parts + b">>")

    out = io.BytesIO()
    out.write(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, catalog, info, xref)
    )
    return out.getvalue()


def encrypt_pdf(data: bytes, *, user_password: str, owner_password: str = "owner-pw") -> bytes:  # noqa: S107 - test fixture
    writer = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(data)))
    writer.encrypt(user_password=user_password, owner_password=owner_password, algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --- DOCX ----------------------------------------------------------------------------------------


def build_docx() -> bytes:
    document = docx.Document()
    document.core_properties.title = "Coaching Guide"
    document.core_properties.author = "Test Author"
    document.add_heading("Coaching Guide", level=0)  # style "Title"
    document.add_paragraph("An introduction paragraph about coaching.")
    document.add_heading("Section One", level=1)
    document.add_paragraph("First bullet", style="List Bullet")
    document.add_paragraph("Second bullet", style="List Bullet")
    document.add_heading("Deep Section", level=3)
    document.add_paragraph("A wise saying.", style="Quote")
    table = document.add_table(rows=2, cols=2)
    for r, row in enumerate([("Name", "Value"), ("Alpha", "1")]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    document.add_paragraph("Closing paragraph.")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def rewrite_zip(
    data: bytes,
    *,
    replace: dict[str, bytes] | None = None,
    add: dict[str, bytes] | None = None,
    drop: frozenset[str] = frozenset(),
) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            if info.filename in drop:
                continue
            body = (replace or {}).get(info.filename, source.read(info))
            target.writestr(info.filename, body)
        for name, body in (add or {}).items():
            target.writestr(name, body)
    return out.getvalue()


def docx_with_doctype() -> bytes:
    base = build_docx()
    original = zipfile.ZipFile(io.BytesIO(base)).read("word/document.xml")
    evil = original.replace(
        b"?>",
        b'?><!DOCTYPE w:document [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>',
        1,
    )
    return rewrite_zip(base, replace={"word/document.xml": evil})


def docx_billion_laughs() -> bytes:
    base = build_docx()
    original = zipfile.ZipFile(io.BytesIO(base)).read("word/document.xml")
    entities = b'<!ENTITY lol "lol">' + b"".join(
        b'<!ENTITY lol%d "%s">' % (i, (b"&lol%d;" % (i - 1) if i > 1 else b"&lol;") * 10) for i in range(1, 9)
    )
    evil = original.replace(b"?>", b"?><!DOCTYPE lolz [" + entities + b"]>", 1)
    return rewrite_zip(base, replace={"word/document.xml": evil})


def docx_zip_bomb() -> bytes:
    return rewrite_zip(build_docx(), add={"word/media/bomb.bin": b"\x00" * (8 * 1024 * 1024)})


# --- Common --------------------------------------------------------------------------------------


def context(
    data: bytes,
    fmt: InputFormat,
    *,
    content_type: str | None = None,
    source_url: str | None = None,
    headers: dict[str, str] | None = None,
    limits: ExtractionLimits | None = None,
) -> ExtractionContext:
    return ExtractionContext(
        format=fmt,
        input_sha256=hashlib.sha256(data).hexdigest(),
        input_size=len(data),
        content_type=content_type,
        source_url=source_url,
        http_headers=headers or {},
        limits=limits or ExtractionLimits(),
    )


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


async def inprocess(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
    """The sandbox logic without the child process (fast; the runner has its own tests)."""
    outcome = sandbox.run_request(
        {
            "input_path": str(path),
            "context": {
                "format": context.format.value,
                "input_sha256": context.input_sha256,
                "input_size": context.input_size,
                "content_type": context.content_type,
                "source_url": context.source_url,
                "http_headers": context.http_headers,
            },
            "limits": asdict(context.limits),
        }
    )
    if not outcome["ok"]:
        error = outcome["error"]
        raise ExtractionFailed(error["code"], error["message"], retryable=bool(error.get("retryable")))
    return outcome
