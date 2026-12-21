"""Stage 3.3 file validation, upload reception and local storage (no database)."""

import hashlib
import io
import os
import time
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from starlette.requests import ClientDisconnect

from app.core.exceptions import InvalidInputError
from app.integrations.storage.base import (
    ObjectExistsError,
    ObjectNotFoundError,
    StorageError,
    generate_object_key,
    validate_object_key,
)
from app.integrations.storage.local import LocalFileStorage
from app.modules.knowledge import file_validation
from app.modules.knowledge.file_validation import (
    FileFormat,
    FileInspector,
    FileRejectedError,
    expected_format,
)
from app.modules.knowledge.uploads import (
    ChecksumMismatchError,
    UploadIncompleteError,
    UploadTooLargeError,
    parse_checksum,
    purge_stale_temp_files,
    receive_upload,
    sanitize_filename,
)
from tests import kms_files

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def inspect(data: bytes, filename: str, tmp_path: Path, *, chunk: int = 7) -> FileInspector:
    """Feed ``data`` in small chunks (to exercise chunk boundaries) and run the final checks."""
    inspector = FileInspector(expected=expected_format(filename))
    for start in range(0, len(data), chunk):
        inspector.feed(data[start : start + chunk])
    path = tmp_path / "upload.bin"
    path.write_bytes(data)
    inspector.finish(path, len(data))
    return inspector


def rejected(data: bytes, filename: str, tmp_path: Path) -> str:
    with pytest.raises(FileRejectedError) as info:
        inspect(data, filename, tmp_path)
    assert info.value.details[0]["field"] == "file"
    return info.value.reason


# --- Format detection ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (kms_files.pdf(), "guide.pdf"),
        (kms_files.pdf(), "GUIDE.PDF"),
        (kms_files.docx(), "notes.docx"),
        (kms_files.txt(), "notes.txt"),
        ("\ufeffcafé \u2013 ✓ 日本\r\n\ttab\f".encode(), "unicode.txt"),  # UTF-8 with BOM
        (b"hi", "short.txt"),  # shorter than the signature window
        (kms_files.pdf() + b"\n" * 10, "trailing-newlines.pdf"),
    ],
)
def test_valid_files_are_accepted(data: bytes, filename: str, tmp_path: Path) -> None:
    inspect(data, filename, tmp_path)


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 64 * 1024])
def test_multibyte_text_split_across_chunks(chunk: int, tmp_path: Path) -> None:
    inspect("ééé日本語✓".encode() * 20, "x.txt", tmp_path, chunk=chunk)


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (kms_files.EXECUTABLE, "invoice.pdf"),  # MIME spoofing: executable renamed
        (kms_files.EXECUTABLE, "notes.txt"),
        (kms_files.ELF, "notes.txt"),
        (kms_files.pdf(), "notes.txt"),  # real PDF with a text extension
        (kms_files.pdf(), "notes.docx"),
        (kms_files.docx(), "notes.pdf"),
        (kms_files.txt(), "notes.pdf"),
        (b"%PDF", "short.pdf"),  # too short to carry the signature
        (b"PK\x03\x04" + b"\x00" * 40, "notes.txt"),
    ],
)
def test_content_must_match_the_extension(data: bytes, filename: str, tmp_path: Path) -> None:
    assert rejected(data, filename, tmp_path) in {"type_mismatch", "invalid_text"}


@pytest.mark.parametrize(
    "data",
    [
        b"hello\x00world",  # NUL byte
        b"bell\x07",
        b"escape\x1b[31m",
        "latin-1 caf\xe9".encode("latin-1"),  # not UTF-8
        "utf-16".encode("utf-16"),
        b"\xc3",  # truncated multibyte sequence at end of file
        b"\xed\xa0\x80surrogate",  # encoded surrogate, invalid in UTF-8
    ],
)
def test_text_must_be_clean_utf8(data: bytes, tmp_path: Path) -> None:
    assert rejected(data, "notes.txt", tmp_path) == "invalid_text"


def test_empty_file_is_rejected(tmp_path: Path) -> None:
    assert rejected(b"", "empty.pdf", tmp_path) == "empty"
    assert rejected(b"", "empty.txt", tmp_path) == "empty"


def test_truncated_pdf_is_rejected(tmp_path: Path) -> None:
    whole = kms_files.pdf()
    assert rejected(whole[: len(whole) // 2], "cut.pdf", tmp_path) == "truncated"
    assert rejected(whole.replace(b"%%EOF", b"%%EOX"), "noeof.pdf", tmp_path) == "truncated"
    # %%EOF far before the end (more than 1 KiB of trailing data) is treated as truncated/appended data.
    assert rejected(whole + b"x" * 2048, "appended.pdf", tmp_path) == "truncated"


def test_pdf_active_content_is_reported_not_executed(tmp_path: Path) -> None:
    data = kms_files.pdf(b"<< /OpenAction << /S /JavaScript /JS (app.alert(1)) >> /Launch >>")
    inspector = inspect(data, "active.pdf", tmp_path, chunk=3)  # markers split across chunks
    assert {
        "pdf_active_content:JavaScript",
        "pdf_active_content:Launch",
        "pdf_active_content:OpenAction",
    } <= set(inspector.warnings)
    assert inspect(kms_files.pdf(), "plain.pdf", tmp_path).warnings == set()


def test_truncated_docx_is_rejected(tmp_path: Path) -> None:
    whole = kms_files.docx()
    assert rejected(whole[: len(whole) - 30], "cut.docx", tmp_path) == "truncated"
    assert rejected(whole[:60], "cut.docx", tmp_path) == "truncated"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (kms_files.docx(parts={"word/vbaProject.bin": b"macro"}), "macro"),
        (kms_files.docx(content_types=kms_files.MACRO_CONTENT_TYPES), "macro"),
        (kms_files.docx(parts={"../evil.sh": b"x"}), "unsafe_archive"),
        (kms_files.docx(parts={"/abs/path": b"x"}), "unsafe_archive"),
        (kms_files.docx(parts={"C:evil": b"x"}), "unsafe_archive"),
        (kms_files.docx(content_types=b"<Types/>"), "type_mismatch"),
    ],
)
def test_unsafe_or_fake_docx_is_rejected(data: bytes, reason: str, tmp_path: Path) -> None:
    assert rejected(data, "file.docx", tmp_path) == reason


def test_zip_without_word_parts_is_not_docx(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "plain zip")
    assert rejected(buffer.getvalue(), "fake.docx", tmp_path) == "type_mismatch"


def test_zip_bomb_is_rejected_without_decompressing(tmp_path: Path) -> None:
    bomb = kms_files.docx(parts={"word/media/bomb.bin": b"\x00" * (4 * 1024 * 1024)})  # ratio ~1000:1
    assert rejected(bomb, "bomb.docx", tmp_path) == "archive_limits"


def test_docx_member_and_size_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_validation, "DOCX_MAX_MEMBERS", 3)
    many = kms_files.docx(parts={f"word/p{i}.xml": b"x" for i in range(5)})
    assert rejected(many, "many.docx", tmp_path) == "archive_limits"
    monkeypatch.setattr(file_validation, "DOCX_MAX_MEMBERS", 2000)
    monkeypatch.setattr(file_validation, "DOCX_MAX_UNCOMPRESSED", 100)
    assert rejected(kms_files.docx(), "big.docx", tmp_path) == "archive_limits"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("report.pdf", FileFormat.PDF),
        ("Report.Final.PDF", FileFormat.PDF),
        ("invoice.exe.pdf", FileFormat.PDF),  # last extension decides; content must still be a PDF
        ("notes.docx", FileFormat.DOCX),
        ("a.txt", FileFormat.TXT),
    ],
)
def test_expected_format_from_extension(filename: str, expected: FileFormat) -> None:
    assert expected_format(filename) is expected


@pytest.mark.parametrize(
    "filename",
    ["report.pdf.exe", "macro.docm", "script.js", "page.html", "archive.zip", "noextension", "x.doc"],
)
def test_unsupported_extensions_are_rejected(filename: str) -> None:
    with pytest.raises(FileRejectedError) as info:
        expected_format(filename)
    assert info.value.reason == "unsupported_type"


# --- File names ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("guide.pdf", "guide.pdf"),
        ("../../etc/passwd.txt", "passwd.txt"),
        ("..\\..\\windows\\system32\\evil.pdf", "evil.pdf"),
        ("C:\\Users\\sarah\\Desktop\\notes.docx", "notes.docx"),
        ("%2e%2e%2f%2e%2e%2fsecret.pdf", "secret.pdf"),  # percent-encoded traversal
        ("caf%C3%A9 notes.txt", "café notes.txt"),  # percent-encoded UTF-8
        ("<script>alert(1)</script>.txt", "script_.txt"),  # last segment after '/', unsafe chars replaced
        ('a"b|c?d*e.pdf', "a_b_c_d_e.pdf"),
        ("tab\tand\nnewline.txt", "tab_and_newline.txt"),
        ("   spaced   out   .pdf  ", "spaced out .pdf"),
        ("CON.txt", "_CON.txt"),
        ("nul.pdf", "_nul.pdf"),
        (".hidden.txt", "hidden.txt"),
        ("e\u0301te\u0301.txt", "\u00e9t\u00e9.txt"),  # NFC
    ],
)
def test_filenames_are_sanitized(raw: str, expected: str) -> None:
    assert sanitize_filename(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "...", "/", "../", "%ff%fe.pdf", "___"])
def test_unusable_filenames_are_rejected(raw: str | None) -> None:
    with pytest.raises(InvalidInputError):
        sanitize_filename(raw)


def test_long_filenames_keep_their_extension() -> None:
    name = sanitize_filename("a" * 400 + ".docx")
    assert len(name) == 255 and name.endswith(".docx")


def test_checksum_parsing() -> None:
    assert parse_checksum(None) is None
    assert parse_checksum("A" * 64) == "a" * 64
    for bad in ["", "abc", "g" * 64, "a" * 65]:
        with pytest.raises(InvalidInputError):
            parse_checksum(bad)


# --- Streaming reception -------------------------------------------------------------------------


async def chunks(data: bytes, size: int = 1000, *, fail_after: int | None = None) -> AsyncIterator[bytes]:
    for index, start in enumerate(range(0, len(data), size)):
        if fail_after is not None and index >= fail_after:
            raise ClientDisconnect()
        yield data[start : start + size]


def temp_files(directory: Path) -> list[str]:
    return sorted(os.listdir(directory))


async def test_successful_upload_is_hashed_and_sized(tmp_path: Path) -> None:
    data = kms_files.pdf(b"x" * 5000)
    received = await receive_upload(
        chunks(data), filename="guide.pdf", max_bytes=10_000, declared_length=len(data), temp_dir=tmp_path
    )
    assert received.sha256 == hashlib.sha256(data).hexdigest()
    assert received.size == len(data) and received.path.read_bytes() == data
    assert received.mime_type == "application/pdf" and received.extension == "pdf"
    received.discard()
    assert temp_files(tmp_path) == []


async def test_upload_with_matching_checksum(tmp_path: Path) -> None:
    data = kms_files.txt()
    received = await receive_upload(
        chunks(data),
        filename="a.txt",
        max_bytes=10_000,
        declared_length=None,
        expected_sha256=hashlib.sha256(data).hexdigest(),
        temp_dir=tmp_path,
    )
    received.discard()


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"declared_length": 50_000}, UploadTooLargeError),  # declared too large: refused before reading
        ({"declared_length": None, "max_bytes": 2000}, UploadTooLargeError),  # streamed past the limit
        ({"declared_length": 99}, UploadIncompleteError),  # fewer bytes than announced
        ({"declared_length": None, "expected_sha256": "0" * 64}, ChecksumMismatchError),
        ({"declared_length": None, "filename": "bad.exe"}, FileRejectedError),
        ({"declared_length": None, "filename": "bad.txt"}, FileRejectedError),  # PDF bytes named .txt
    ],
)
async def test_failed_uploads_leave_no_temp_file(
    tmp_path: Path, kwargs: dict[str, object], error: type
) -> None:
    data = kms_files.pdf(b"y" * 3000)
    arguments: dict[str, object] = {"filename": "guide.pdf", "max_bytes": 10_000} | kwargs
    with pytest.raises(error):
        await receive_upload(chunks(data), temp_dir=tmp_path, **arguments)  # type: ignore[arg-type]
    assert temp_files(tmp_path) == []


async def test_interrupted_upload_is_cleaned_up(tmp_path: Path) -> None:
    data = kms_files.pdf(b"z" * 8000)
    with pytest.raises(UploadIncompleteError):
        await receive_upload(
            chunks(data, fail_after=3),
            filename="guide.pdf",
            max_bytes=100_000,
            declared_length=None,
            temp_dir=tmp_path,
        )
    assert temp_files(tmp_path) == []


async def test_cancelled_upload_is_cleaned_up(tmp_path: Path) -> None:
    import asyncio

    async def slow() -> AsyncIterator[bytes]:
        yield b"%PDF-1.7\n"
        await asyncio.sleep(10)
        yield b"never"

    task = asyncio.create_task(
        receive_upload(slow(), filename="guide.pdf", max_bytes=1000, declared_length=None, temp_dir=tmp_path)
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert temp_files(tmp_path) == []


def test_stale_temp_files_are_purged(tmp_path: Path) -> None:
    old = tmp_path / "upload-old.bin"
    new = tmp_path / "upload-new.bin"
    other = tmp_path / "keep-me.bin"
    for path in (old, new, other):
        path.write_bytes(b"x")
    past = time.time() - 3 * 24 * 3600
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    assert purge_stale_temp_files(tmp_path) == 1
    assert temp_files(tmp_path) == ["keep-me.bin", "upload-new.bin"]


# --- Local storage -------------------------------------------------------------------------------


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(tmp_path / "root")


async def test_storage_round_trip(storage: LocalFileStorage, tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"content" * 10_000)
    key = generate_object_key("documents", __import__("uuid").uuid4(), "pdf")

    info = await storage.put_object(key, source, content_type="application/pdf")

    assert info.size == 70_000 and await storage.object_exists(key)
    assert (await storage.get_metadata(key)).size == 70_000  # type: ignore[union-attr]
    assert b"".join([c async for c in storage.get_object(key, chunk_size=4096)]) == b"content" * 10_000
    assert not [p for p in (tmp_path / "root").rglob("*.part")]  # no partial files left
    await storage.delete_object(key)
    await storage.delete_object(key)  # idempotent
    assert not await storage.object_exists(key) and await storage.get_metadata(key) is None


async def test_storage_never_overwrites(storage: LocalFileStorage, tmp_path: Path) -> None:
    source = tmp_path / "a.bin"
    source.write_bytes(b"first")
    await storage.put_object("documents/x/a.pdf", source, content_type="application/pdf")
    source.write_bytes(b"second")
    with pytest.raises(ObjectExistsError):
        await storage.put_object("documents/x/a.pdf", source, content_type="application/pdf")
    assert b"".join([c async for c in storage.get_object("documents/x/a.pdf")]) == b"first"


async def test_missing_objects(storage: LocalFileStorage, tmp_path: Path) -> None:
    with pytest.raises(ObjectNotFoundError):
        _ = [c async for c in storage.get_object("documents/none/missing.pdf")]
    with pytest.raises(StorageError):
        await storage.put_object("documents/x/b.pdf", tmp_path / "does-not-exist", content_type="x/y")
    assert not [p for p in (tmp_path / "root").rglob("*.part")]


@pytest.mark.parametrize(
    "key",
    [
        "../escape.pdf",
        "documents/../../escape.pdf",
        "/etc/passwd",
        "C:/windows/x.pdf",
        "documents\\x.pdf",
        "Documents/X.pdf",  # uppercase is never generated
        "documents//x.pdf",
        "documents/./x.pdf",
        "documents/x/",
        "",
        "s3://bucket/x",
        "documents/\x00x.pdf",
        "a" * 600,
    ],
)
async def test_unsafe_keys_are_refused(storage: LocalFileStorage, key: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_object_key(key)
    source = tmp_path / "s.bin"
    source.write_bytes(b"x")
    with pytest.raises(StorageError):
        await storage.put_object(key, source, content_type="text/plain")
    with pytest.raises(StorageError):
        await storage.object_exists(key)
    assert not (tmp_path / "escape.pdf").exists()


def test_generated_keys_contain_no_user_input() -> None:
    import uuid

    owner = uuid.uuid4()
    key = generate_object_key("documents", owner, "pdf")
    prefix, owner_part, name = key.split("/")
    assert (prefix, owner_part) == ("documents", str(owner))
    assert name.endswith(".pdf") and len(name) == 36
    assert generate_object_key("documents", owner, "pdf") != key
    for bad in [("documents", "../x"), ("../documents", "pdf"), ("documents", "PDF"), ("documents", "")]:
        with pytest.raises(ValueError):
            generate_object_key(bad[0], owner, bad[1])
