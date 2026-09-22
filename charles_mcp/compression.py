"""Decompress HTTP bodies before content-type parsers run.

Clients such as Douyin keep `Content-Type: application/x-www-form-urlencoded`
while the body is zstd, advertised on `x-bd-content-encoding` (or only by the
zstd frame magic). Parsing that as a form turns compressed bytes into garbage.
"""

from __future__ import annotations

import gzip
import io
from collections.abc import Mapping

import brotli
import zstandard

GZIP_MAGIC = b"\x1f\x8b"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_MAX_ZSTD_OUTPUT = 16 * 1024 * 1024
ENCODING_HEADER_NAMES = (
    "content-encoding",
    "x-bd-content-encoding",
    "x-content-encoding",
)


def header_encoding(headers: Mapping[str, list[str]] | None) -> str:
    if not headers:
        return ""
    for name in ENCODING_HEADER_NAMES:
        values = headers.get(name) or headers.get(name.lower())
        if not values:
            continue
        value = (values[0] or "").strip()
        if value:
            return value
    return ""


def normalize_encoding_name(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if not raw or raw == "identity":
        return ""
    token = raw.split(",")[-1].strip()
    if "zstd" in token or token in {"zst", "ttzip"}:
        return "zstd"
    if token in {"gzip", "x-gzip"}:
        return "gzip"
    if token in {"br", "brotli"}:
        return "br"
    return token


def detect_frame_encoding(payload: bytes) -> str:
    if payload.startswith(ZSTD_MAGIC):
        return "zstd"
    if payload.startswith(GZIP_MAGIC):
        return "gzip"
    return ""


def resolve_encoding(
    *,
    declared: str | None = None,
    headers: Mapping[str, list[str]] | None = None,
    payload: bytes | None = None,
) -> str:
    encoding = normalize_encoding_name(declared) or normalize_encoding_name(
        header_encoding(headers)
    )
    if payload:
        frame = detect_frame_encoding(payload)
        if frame:
            return frame
    return encoding


def decompress_payload(
    payload: bytes, encoding: str | None = None
) -> tuple[bytes, str, str | None]:
    """Return `(bytes, applied_encoding, warning)`.

    `applied_encoding` is set only when decompression succeeded. A warning is
    returned when a codec was declared or detected but the bytes were already
    plaintext (Charles sometimes stores an inflated body and still leaves the
    encoding header).
    """
    resolved = normalize_encoding_name(encoding) or detect_frame_encoding(payload)
    if not resolved:
        return payload, "", None

    if resolved == "gzip":
        try:
            return gzip.decompress(payload), "gzip", None
        except Exception:
            return payload, "", "gzip_header_present_but_payload_not_compressed"
    if resolved == "br":
        try:
            return brotli.decompress(payload), "br", None
        except Exception:
            return payload, "", "brotli_header_present_but_payload_not_compressed"
    if resolved == "zstd":
        decompressed = _decompress_zstd(payload)
        if decompressed is not None:
            return decompressed, "zstd", None
        return payload, "", "zstd_header_present_but_payload_not_compressed"
    return payload, "", f"unhandled_content_encoding:{resolved}"


def _decompress_zstd(payload: bytes) -> bytes | None:
    dctx = zstandard.ZstdDecompressor()
    try:
        return dctx.decompress(payload)
    except Exception:
        pass
    try:
        return dctx.decompress(payload, max_output_size=_MAX_ZSTD_OUTPUT)
    except Exception:
        pass
    try:
        with dctx.stream_reader(io.BytesIO(payload)) as reader:
            return reader.read(_MAX_ZSTD_OUTPUT)
    except Exception:
        return None
