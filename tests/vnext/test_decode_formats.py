import base64
import gzip

import brotli
import pytest
import zstandard
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from charles_mcp.reverse.config import VNextConfig
from charles_mcp.reverse.models import CaptureSourceFormat, CaptureSourceKind
from charles_mcp.reverse.services import DecodeService, IngestService
from charles_mcp.reverse.storage import SQLiteStore


def _xml_headers(headers: list[tuple[str, str]]) -> str:
    return "".join(
        f"<header><name>{name}</name><value>{value}</value></header>" for name, value in headers
    )


def _make_single_transaction_xml(
    *,
    content_type: str,
    body_text: str,
    body_encoding: str = "plain",
    content_encoding: str | None = None,
    extra_headers: list[tuple[str, str]] | None = None,
    side: str = "response",
    method: str = "GET",
    path: str = "/payload",
) -> str:
    headers = [("Content-Type", content_type)]
    if content_encoding:
        headers.append(("Content-Encoding", content_encoding))
    headers.extend(extra_headers or [])
    header_xml = _xml_headers(headers)
    if side == "request":
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<charles-session>
  <transaction method="{method}" protocolVersion="HTTP/1.1" protocol="https" host="api.example.com" port="443" actualPort="443" path="{path}" query="" remoteAddress="1.1.1.1" clientAddress="127.0.0.1" startTime="2026-04-13T12:00:00Z" startTimeMillis="1713000000000" responseTime="2026-04-13T12:00:01Z" responseTimeMillis="1713000001000" endTime="2026-04-13T12:00:01Z" endTimeMillis="1713000001000">
    <request headers="true" body="true">
      <headers>
        <first-line>{method} {path} HTTP/1.1</first-line>
        {header_xml}
      </headers>
      <body encoding="{body_encoding}">{body_text}</body>
    </request>
    <response status="200" headers="true" body="false">
      <headers><first-line>HTTP/1.1 200 OK</first-line></headers>
    </response>
  </transaction>
</charles-session>
"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<charles-session>
  <transaction method="{method}" protocolVersion="HTTP/1.1" protocol="https" host="api.example.com" port="443" actualPort="443" path="{path}" query="" remoteAddress="1.1.1.1" clientAddress="127.0.0.1" startTime="2026-04-13T12:00:00Z" startTimeMillis="1713000000000" responseTime="2026-04-13T12:00:01Z" responseTimeMillis="1713000001000" endTime="2026-04-13T12:00:01Z" endTimeMillis="1713000001000">
    <request headers="true" body="false">
      <headers><first-line>{method} {path} HTTP/1.1</first-line></headers>
    </request>
    <response status="200" headers="true" body="true" mime-type="{content_type}">
      <headers>
        <first-line>HTTP/1.1 200 OK</first-line>
        {header_xml}
      </headers>
      <body encoding="{body_encoding}">{body_text}</body>
    </response>
  </transaction>
</charles-session>
"""


@pytest.mark.parametrize(
    ("encoding", "payload"),
    [
        ("gzip", gzip.compress(b"hello gzip")),
        ("br", brotli.compress(b"hello brotli")),
        ("zstd", zstandard.ZstdCompressor().compress(b"hello zstd")),
    ],
)
def test_decode_service_handles_compressed_text_formats(tmp_path, encoding, payload):
    xml_path = tmp_path / f"{encoding}.xml"
    xml_path.write_text(
        _make_single_transaction_xml(
            content_type="text/plain",
            body_text=base64.b64encode(payload).decode("ascii"),
            body_encoding="base64",
            content_encoding=encoding,
        ),
        encoding="utf-8",
    )

    config = VNextConfig(state_root=tmp_path / "state")
    store = SQLiteStore(config.database_path)
    ingest_service = IngestService(config, store)
    decode_service = DecodeService(store)

    imported = ingest_service.import_session(
        path=str(xml_path),
        source_format=CaptureSourceFormat.XML,
        source_kind=CaptureSourceKind.HISTORY_IMPORT,
    )
    entry = store.list_entries(capture_id=imported["capture_id"], limit=1)[0]
    artifact = decode_service.decode_entry_body(entry_id=entry.entry_id, side="response")

    assert artifact["artifact_type"] == "plain_text"
    assert artifact["preview_text"].startswith("hello ")


@pytest.mark.parametrize("encoding", ["gzip", "br", "zstd"])
def test_decode_service_tolerates_already_decoded_payload_with_encoding_header(tmp_path, encoding):
    xml_path = tmp_path / f"{encoding}-already-decoded.xml"
    xml_path.write_text(
        _make_single_transaction_xml(
            content_type="text/plain",
            body_text=f"already decoded {encoding}",
            body_encoding="plain",
            content_encoding=encoding,
        ),
        encoding="utf-8",
    )

    config = VNextConfig(state_root=tmp_path / "state")
    store = SQLiteStore(config.database_path)
    ingest_service = IngestService(config, store)
    decode_service = DecodeService(store)

    imported = ingest_service.import_session(
        path=str(xml_path),
        source_format=CaptureSourceFormat.XML,
        source_kind=CaptureSourceKind.HISTORY_IMPORT,
    )
    entry = store.list_entries(capture_id=imported["capture_id"], limit=1)[0]
    artifact = decode_service.decode_entry_body(entry_id=entry.entry_id, side="response")

    assert artifact["artifact_type"] == "plain_text"
    assert artifact["preview_text"] == f"already decoded {encoding}"
    assert artifact["warnings"]


def test_decode_service_handles_protobuf_with_descriptor(tmp_path):
    descriptor_path = tmp_path / "login.desc"
    file_set = descriptor_pb2.FileDescriptorSet()
    file_proto = file_set.file.add()
    file_proto.name = "login.proto"
    file_proto.package = "reverse"
    message_proto = file_proto.message_type.add()
    message_proto.name = "LoginReply"
    field_proto = message_proto.field.add()
    field_proto.name = "token"
    field_proto.number = 1
    field_proto.label = descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL
    field_proto.type = descriptor_pb2.FieldDescriptorProto.TYPE_STRING
    descriptor_path.write_bytes(file_set.SerializeToString())

    pool = descriptor_pool.DescriptorPool()
    for item in file_set.file:
        pool.Add(item)
    descriptor = pool.FindMessageTypeByName("reverse.LoginReply")
    message_cls = message_factory.GetMessageClass(descriptor)
    message = message_cls(token="abc")
    payload = message.SerializeToString()

    xml_path = tmp_path / "proto.xml"
    xml_path.write_text(
        _make_single_transaction_xml(
            content_type="application/x-protobuf",
            body_text=base64.b64encode(payload).decode("ascii"),
            body_encoding="base64",
        ),
        encoding="utf-8",
    )

    config = VNextConfig(state_root=tmp_path / "state")
    store = SQLiteStore(config.database_path)
    ingest_service = IngestService(config, store)
    decode_service = DecodeService(store)

    imported = ingest_service.import_session(
        path=str(xml_path),
        source_format=CaptureSourceFormat.XML,
        source_kind=CaptureSourceKind.HISTORY_IMPORT,
    )
    entry = store.list_entries(capture_id=imported["capture_id"], limit=1)[0]
    artifact = decode_service.decode_entry_body(
        entry_id=entry.entry_id,
        side="response",
        descriptor_path=str(descriptor_path),
        message_type="reverse.LoginReply",
    )

    assert artifact["artifact_type"] == "protobuf"
    assert artifact["structured_json"]["token"] == "abc"


def test_decode_service_downgrades_invalid_json_payload_to_plain_text(tmp_path):
    xml_path = tmp_path / "invalid-json.xml"
    xml_path.write_text(
        _make_single_transaction_xml(
            content_type="application/json",
            body_text='{"broken": ',
            body_encoding="plain",
        ),
        encoding="utf-8",
    )

    config = VNextConfig(state_root=tmp_path / "state")
    store = SQLiteStore(config.database_path)
    ingest_service = IngestService(config, store)
    decode_service = DecodeService(store)

    imported = ingest_service.import_session(
        path=str(xml_path),
        source_format=CaptureSourceFormat.XML,
        source_kind=CaptureSourceKind.HISTORY_IMPORT,
    )
    entry = store.list_entries(capture_id=imported["capture_id"], limit=1)[0]
    artifact = decode_service.decode_entry_body(entry_id=entry.entry_id, side="response")

    assert artifact["artifact_type"] == "plain_text"
    assert artifact["preview_text"] == '{"broken": '
    assert "json_decode_failed" in artifact["warnings"]


def _ingest_and_decode(tmp_path, xml_text: str, *, side: str):
    xml_path = tmp_path / "session.xml"
    xml_path.write_text(xml_text, encoding="utf-8")
    config = VNextConfig(state_root=tmp_path / "state")
    store = SQLiteStore(config.database_path)
    ingest_service = IngestService(config, store)
    imported = ingest_service.import_session(
        path=str(xml_path),
        source_format=CaptureSourceFormat.XML,
        source_kind=CaptureSourceKind.HISTORY_IMPORT,
    )
    entry = store.list_entries(capture_id=imported["capture_id"], limit=1)[0]
    return DecodeService(store).decode_entry_body(entry_id=entry.entry_id, side=side)


def _zstd_form_bytes(plaintext: bytes, *, write_content_size: bool) -> bytes:
    return zstandard.ZstdCompressor(write_content_size=write_content_size).compress(plaintext)


@pytest.mark.parametrize("write_content_size", [True, False])
def test_decode_service_inflates_zstd_form_before_parsing(tmp_path, write_content_size):
    plaintext = b"aweme_id=123&type=1"
    payload = _zstd_form_bytes(plaintext, write_content_size=write_content_size)
    artifact = _ingest_and_decode(
        tmp_path,
        _make_single_transaction_xml(
            content_type="application/x-www-form-urlencoded",
            body_text=base64.b64encode(payload).decode("ascii"),
            body_encoding="base64",
            extra_headers=[("x-bd-content-encoding", "zstd")],
            side="request",
            method="POST",
            path="/aweme/v1/commit/item/digg/",
        ),
        side="request",
    )

    assert artifact["artifact_type"] == "form"
    assert artifact["structured_json"] == {"aweme_id": ["123"], "type": ["1"]}
    assert "aweme_id=123" in artifact["preview_text"]
    assert artifact["metadata"]["content_encoding"] == "zstd"
    assert "compressed_payload_not_decoded" not in artifact.get("warnings", [])


def test_decode_service_detects_zstd_form_from_frame_magic_without_encoding_header(tmp_path):
    payload = _zstd_form_bytes(b"item_id=9&channel=test", write_content_size=False)
    artifact = _ingest_and_decode(
        tmp_path,
        _make_single_transaction_xml(
            content_type="application/x-www-form-urlencoded",
            body_text=base64.b64encode(payload).decode("ascii"),
            body_encoding="base64",
            side="request",
            method="POST",
        ),
        side="request",
    )

    assert artifact["artifact_type"] == "form"
    assert artifact["structured_json"]["item_id"] == ["9"]
    assert artifact["structured_json"]["channel"] == ["test"]
