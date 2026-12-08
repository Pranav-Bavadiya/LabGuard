"""Secure ZIP submission extraction utility (Part 3 of the ZIP-submission spec).

Kept entirely separate from the text/code plagiarism pipelines: this module's
only job is "is this a ZIP, and if so, what files are safely inside it" --
nothing here knows about plagiarism detection.

One ZIP == one parent student submission (Part 2 / Part 18 rule 6-7). This
module never invents new submission identities; callers are responsible for
attaching every ``ExtractedFile`` it returns to the single submission/document
id the ZIP itself belongs to.
"""

from __future__ import annotations

import logging
import os
import posixpath
import zipfile
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)

# ZIP local-file-header magic bytes. Checked on the actual bytes rather than
# trusting the filename extension (Part 3 "do not rely exclusively on the
# filename extension").
_ZIP_MAGIC_PREFIXES = (
    b"PK\x03\x04",  # ordinary / split
    b"PK\x05\x06",  # empty archive
    b"PK\x07\x08",  # spanned archive
)

# -- Safety limits (all overridable per call; these are conservative
#    defaults suitable for ~100-student, lab-report-scale assignments). --
DEFAULT_MAX_FILES = 500
DEFAULT_MAX_UNCOMPRESSED_TOTAL_BYTES = 200 * 1024 * 1024  # 200 MB
DEFAULT_MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024  # 25 MB
# A compression ratio above this (uncompressed / compressed) on any single
# entry is treated as a probable zip bomb and rejected.
DEFAULT_MAX_COMPRESSION_RATIO = 100.0
# Nested-ZIP support policy (Part 3 "according to a clearly defined support
# policy"): nested archives are explicitly NOT extracted. The inner .zip is
# surfaced as an ordinary unsupported-for-extraction entry instead of being
# recursively unpacked, which would reopen every one of the same ZIP-bomb /
# zip-slip risks one level deeper with no added spec requirement to justify it.


class ExtractionStatus(str, Enum):
    OK = "ok"
    SKIPPED_DIRECTORY = "skipped_directory"
    SKIPPED_NESTED_ARCHIVE = "skipped_nested_archive"
    SKIPPED_UNSAFE_PATH = "skipped_unsafe_path"
    SKIPPED_TOO_LARGE = "skipped_too_large"
    SKIPPED_SUSPICIOUS_COMPRESSION_RATIO = "skipped_suspicious_compression_ratio"
    SKIPPED_DUPLICATE_ENTRY = "skipped_duplicate_entry"
    FAILED_TO_READ = "failed_to_read"


class ZipValidationError(ValueError):
    """Raised for a ZIP that cannot be processed at all (corrupted,
    encrypted, a zip bomb by total size, too many entries, ...). This is
    distinct from a single bad *entry* inside an otherwise-valid archive,
    which is reported per-file via ``ExtractionStatus`` instead (Part 15:
    "a failure in one extracted file must not unnecessarily stop processing
    of the remaining files")."""


@dataclass
class ExtractedFile:
    """One file safely extracted from a submission ZIP, with the metadata
    required to trace it back to its parent submission (Part 3's required
    "extraction metadata", scoped to what this utility can know on its own --
    the caller fills in assignment/student/parent-submission identifiers)."""

    original_zip_filename: str
    relative_path: str  # the normalized, safe archive-internal path
    filename: str  # basename only
    extension: str  # lowercase, including the leading dot ("" if none)
    size_bytes: int  # uncompressed size
    content: bytes
    status: ExtractionStatus = ExtractionStatus.OK
    mime_type: str | None = None


@dataclass
class ZipExtractionResult:
    zip_filename: str
    files: list[ExtractedFile] = field(default_factory=list)
    skipped: list[tuple[str, ExtractionStatus]] = field(default_factory=list)
    total_uncompressed_bytes: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def has_any_usable_file(self) -> bool:
        return any(f.status == ExtractionStatus.OK for f in self.files)


def looks_like_zip(content: bytes) -> bool:
    """Detect a ZIP by magic bytes, not filename (Part 3)."""
    if not content:
        return False
    return content[:4] in _ZIP_MAGIC_PREFIXES or content.startswith(b"PK")


def _is_safe_relative_path(raw_name: str) -> str | None:
    """Normalize an archive entry's path and reject anything that could
    escape the extraction target (Zip Slip) or carry an absolute path.

    Returns the normalized, safe relative path, or ``None`` if the entry
    must be rejected.
    """
    if not raw_name or raw_name.strip("/") == "":
        return None

    # Reject absolute paths (POSIX or Windows-style) outright.
    if raw_name.startswith("/") or raw_name.startswith("\\"):
        return None
    if len(raw_name) >= 2 and raw_name[1] == ":":  # "C:\..."
        return None

    # Normalize using posixpath (zip entries are always "/"-separated per
    # the ZIP spec) and reject any path that escapes above the root.
    normalized = posixpath.normpath(raw_name.replace("\\", "/"))
    if normalized in (".", ""):
        return None
    if normalized.startswith("../") or normalized == ".." or "/../" in f"/{normalized}/":
        return None
    if normalized.startswith("/"):
        return None

    return normalized


def extract_zip_submission(
    zip_content: bytes,
    zip_filename: str,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_uncompressed_total_bytes: int = DEFAULT_MAX_UNCOMPRESSED_TOTAL_BYTES,
    max_single_file_bytes: int = DEFAULT_MAX_SINGLE_FILE_BYTES,
    max_compression_ratio: float = DEFAULT_MAX_COMPRESSION_RATIO,
) -> ZipExtractionResult:
    """Securely extract every safe file from one submission ZIP into memory.

    Raises ``ZipValidationError`` for archive-level problems (corrupted,
    encrypted, too many entries, too large in total). Per-entry problems
    (an unsafe path, a nested archive, a single oversized entry, a
    duplicate name) are recorded in ``result.skipped`` instead of aborting
    the whole archive, per Part 15.
    """
    logger.debug("Extracting ZIP | filename=%r size_bytes=%d", zip_filename, len(zip_content or b""))
    if not looks_like_zip(zip_content):
        logger.warning("Not a ZIP (bad magic bytes) | filename=%r", zip_filename)
        raise ZipValidationError(f"{zip_filename!r} is not a valid ZIP archive")

    try:
        zf = zipfile.ZipFile(__import__("io").BytesIO(zip_content))
        infolist = zf.infolist()
    except zipfile.BadZipFile as exc:
        logger.warning("Corrupted ZIP | filename=%r error=%s", zip_filename, exc)
        raise ZipValidationError(f"Corrupted ZIP archive: {exc}") from exc
    except Exception as exc:  # defensive: any other read failure
        logger.exception("Unable to read ZIP | filename=%r", zip_filename)
        raise ZipValidationError(f"Unable to read ZIP archive: {exc}") from exc

    logger.debug("ZIP opened | filename=%r entries=%d", zip_filename, len(infolist))
    if len(infolist) > max_files:
        logger.warning("ZIP has too many entries | filename=%r entries=%d limit=%d", zip_filename, len(infolist), max_files)
        raise ZipValidationError(
            f"Archive contains {len(infolist)} entries, exceeding the limit of {max_files}"
        )

    result = ZipExtractionResult(zip_filename=zip_filename)
    seen_paths: set[str] = set()
    running_total = 0

    for info in infolist:
        raw_name = info.filename

        # Directories are not files; skip silently (not an error).
        if raw_name.endswith("/") or info.is_dir():
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_DIRECTORY))
            continue

        safe_path = _is_safe_relative_path(raw_name)
        if safe_path is None:
            logger.warning("Rejected unsafe ZIP entry path: %r in %s", raw_name, zip_filename)
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_UNSAFE_PATH))
            continue

        if safe_path in seen_paths:
            # Duplicate archive entries (Part 3): keep the first, flag the rest.
            logger.debug("Skipping duplicate ZIP entry %r in %s", raw_name, zip_filename)
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_DUPLICATE_ENTRY))
            continue
        seen_paths.add(safe_path)

        extension = os.path.splitext(safe_path)[1].lower()
        if extension == ".zip":
            # Nested ZIP support policy: explicitly not extracted (see
            # module docstring). Surfaced as a skipped entry so the caller
            # can report it, never silently dropped.
            logger.info("Skipping nested archive %r in %s", raw_name, zip_filename)
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_NESTED_ARCHIVE))
            continue

        uncompressed_size = info.file_size
        compressed_size = max(info.compress_size, 1)

        if uncompressed_size > max_single_file_bytes:
            logger.warning(
                "Skipping oversized ZIP entry %r in %s (%d bytes > limit %d)",
                raw_name, zip_filename, uncompressed_size, max_single_file_bytes,
            )
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_TOO_LARGE))
            continue

        # Zip-bomb guard: an absurd compression ratio on a single entry.
        ratio = uncompressed_size / compressed_size
        if uncompressed_size > 0 and ratio > max_compression_ratio:
            logger.warning(
                "Rejected ZIP entry %r in %s: compression ratio %.1f exceeds limit %.1f",
                raw_name, zip_filename, ratio, max_compression_ratio,
            )
            result.skipped.append((raw_name, ExtractionStatus.SKIPPED_SUSPICIOUS_COMPRESSION_RATIO))
            continue

        if running_total + uncompressed_size > max_uncompressed_total_bytes:
            logger.error(
                "ZIP total uncompressed size exceeds limit (possible zip bomb) | filename=%r running=%d next=%d limit=%d",
                zip_filename, running_total, uncompressed_size, max_uncompressed_total_bytes,
            )
            raise ZipValidationError(
                f"Archive's total uncompressed size exceeds the limit of "
                f"{max_uncompressed_total_bytes} bytes (likely a zip bomb)"
            )

        try:
            # Encrypted entries raise RuntimeError on read() in zipfile.
            data = zf.read(info)
        except RuntimeError as exc:
            # Encrypted archive entry.
            logger.warning("Encrypted ZIP entry skipped: %r in %s", raw_name, zip_filename)
            result.skipped.append((raw_name, ExtractionStatus.FAILED_TO_READ))
            result.warnings.append(f"Entry {raw_name!r} appears encrypted: {exc}")
            continue
        except Exception as exc:
            logger.warning("Failed to read ZIP entry %r in %s: %s", raw_name, zip_filename, exc)
            result.skipped.append((raw_name, ExtractionStatus.FAILED_TO_READ))
            continue

        running_total += len(data)
        filename = posixpath.basename(safe_path)
        result.files.append(
            ExtractedFile(
                original_zip_filename=zip_filename,
                relative_path=safe_path,
                filename=filename,
                extension=extension,
                size_bytes=len(data),
                content=data,
                status=ExtractionStatus.OK,
            )
        )

    result.total_uncompressed_bytes = running_total

    if not result.files and not result.skipped:
        result.warnings.append("Archive contains no entries")
        logger.warning("ZIP contains no entries | filename=%r", zip_filename)

    logger.info(
        "ZIP extracted | filename=%r extracted=%d skipped=%d total_bytes=%d warnings=%d",
        zip_filename, len(result.files), len(result.skipped), running_total, len(result.warnings),
    )
    if result.skipped:
        logger.debug("ZIP skipped entries | %s", [(n, st.value) for n, st in result.skipped])

    return result


__all__ = [
    "ExtractedFile",
    "ExtractionStatus",
    "ZipExtractionResult",
    "ZipValidationError",
    "looks_like_zip",
    "extract_zip_submission",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_UNCOMPRESSED_TOTAL_BYTES",
    "DEFAULT_MAX_SINGLE_FILE_BYTES",
    "DEFAULT_MAX_COMPRESSION_RATIO",
]
