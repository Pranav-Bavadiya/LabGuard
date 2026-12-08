"""Part 16 — secure ZIP extraction tests: valid extraction, path traversal
(Zip Slip), zip bombs, corrupted/empty archives, nested archives, encrypted
entries, and duplicate filenames."""

import io
import os
import zipfile

import pytest

from app.zipsubmission.zip_extractor import (
    ExtractionStatus,
    ZipValidationError,
    extract_zip_submission,
    looks_like_zip,
)


def make_zip(entries: dict[str, bytes], *, arcname_is_raw: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_looks_like_zip_detects_by_magic_bytes_not_filename():
    zip_bytes = make_zip({"a.txt": b"hello"})
    assert looks_like_zip(zip_bytes) is True
    assert looks_like_zip(b"not a zip at all") is False
    assert looks_like_zip(b"") is False


def test_valid_extraction_returns_every_safe_file():
    content = make_zip({"main.py": b"print('hi')", "notes.txt": b"notes here"})
    result = extract_zip_submission(content, "submission.zip")

    assert result.has_any_usable_file
    names = sorted(f.relative_path for f in result.files)
    assert names == ["main.py", "notes.txt"]
    for f in result.files:
        assert f.status == ExtractionStatus.OK
        assert f.size_bytes == len(f.content)


def test_path_traversal_zip_slip_is_rejected_per_entry():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../etc/passwd", b"malicious")
        zf.writestr("safe.txt", b"ok")
    result = extract_zip_submission(buf.getvalue(), "evil.zip")

    assert [f.relative_path for f in result.files] == ["safe.txt"]
    skipped_statuses = {status for _, status in result.skipped}
    assert ExtractionStatus.SKIPPED_UNSAFE_PATH in skipped_statuses


def test_absolute_path_entry_is_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("/etc/passwd", b"malicious")
    result = extract_zip_submission(buf.getvalue(), "evil2.zip")

    assert result.files == []
    assert any(s == ExtractionStatus.SKIPPED_UNSAFE_PATH for _, s in result.skipped)


def test_zip_bomb_single_entry_compression_ratio_rejected():
    # Highly compressible payload: one repeated byte, large enough that its
    # compression ratio exceeds the default limit.
    huge_uncompressed = b"A" * (5 * 1024 * 1024)
    content = make_zip({"bomb.txt": huge_uncompressed})
    result = extract_zip_submission(content, "bomb.zip", max_compression_ratio=2.0)

    assert result.files == []
    assert any(
        s == ExtractionStatus.SKIPPED_SUSPICIOUS_COMPRESSION_RATIO for _, s in result.skipped
    )


def test_zip_bomb_total_uncompressed_size_raises():
    content = make_zip({"a.txt": b"B" * 1000})
    with pytest.raises(ZipValidationError):
        extract_zip_submission(content, "big.zip", max_uncompressed_total_bytes=10)


def test_excessive_file_count_raises():
    content = make_zip({f"f{i}.txt": b"x" for i in range(10)})
    with pytest.raises(ZipValidationError):
        extract_zip_submission(content, "many.zip", max_files=5)


def test_single_oversized_file_is_skipped_not_fatal():
    content = make_zip({"big.bin": b"Z" * 2000, "small.txt": b"ok"})
    result = extract_zip_submission(content, "mix.zip", max_single_file_bytes=100)

    assert [f.relative_path for f in result.files] == ["small.txt"]
    assert any(s == ExtractionStatus.SKIPPED_TOO_LARGE for _, s in result.skipped)


def test_corrupted_archive_raises_validation_error():
    garbage = b"PK\x03\x04" + b"not actually a valid zip stream" * 5
    with pytest.raises(ZipValidationError):
        extract_zip_submission(garbage, "corrupt.zip")


def test_non_zip_content_raises_validation_error():
    with pytest.raises(ZipValidationError):
        extract_zip_submission(b"plain text file content", "fake.zip")


def test_empty_archive_has_no_usable_files_but_does_not_raise():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w"):
        pass
    result = extract_zip_submission(buf.getvalue(), "empty.zip")

    assert result.files == []
    assert result.has_any_usable_file is False


def test_nested_zip_is_skipped_not_recursed_into():
    inner = make_zip({"inner.txt": b"inner content"})
    outer = make_zip({"nested.zip": inner, "outer.txt": b"outer content"})
    result = extract_zip_submission(outer, "outer.zip")

    assert [f.relative_path for f in result.files] == ["outer.txt"]
    assert any(s == ExtractionStatus.SKIPPED_NESTED_ARCHIVE for _, s in result.skipped)


def test_encrypted_entry_is_skipped_with_warning():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.setpassword(b"secret")
        zf.writestr("plain.txt", b"not encrypted")
    # zipfile's writestr doesn't actually encrypt without extra tooling, so
    # instead we simulate an encrypted entry by monkeypatching ZipFile.read
    # to raise RuntimeError, matching the exact failure mode zipfile raises
    # for a real AES/ZipCrypto-protected entry.
    import app.zipsubmission.zip_extractor as mod

    real_zipfile_cls = zipfile.ZipFile

    class _FakeZipFile(real_zipfile_cls):
        def read(self, name, pwd=None):  # noqa: D102
            raise RuntimeError("Bad password for file 'plain.txt'")

    original_zipfile = zipfile.ZipFile
    zipfile.ZipFile = _FakeZipFile
    try:
        result = mod.extract_zip_submission(buf.getvalue(), "encrypted.zip")
    finally:
        zipfile.ZipFile = original_zipfile

    assert result.files == []
    assert any(s == ExtractionStatus.FAILED_TO_READ for _, s in result.skipped)
    assert any("encrypted" in w.lower() for w in result.warnings)


def test_duplicate_entry_names_keep_first_flag_rest():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("dup.txt", b"first")
        zf.writestr("dup.txt", b"second")
    result = extract_zip_submission(buf.getvalue(), "dupes.zip")

    assert len(result.files) == 1
    assert result.files[0].content == b"first"
    assert any(s == ExtractionStatus.SKIPPED_DUPLICATE_ENTRY for _, s in result.skipped)


def test_directory_entries_are_skipped_silently():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("folder/", b"")
        zf.writestr("folder/file.txt", b"content")
    result = extract_zip_submission(buf.getvalue(), "withdirs.zip")

    assert [f.relative_path for f in result.files] == ["folder/file.txt"]
    assert any(s == ExtractionStatus.SKIPPED_DIRECTORY for _, s in result.skipped)
