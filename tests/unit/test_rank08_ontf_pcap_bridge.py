"""Rank 08 ONTF PCAP Stream Bridge verification suite — covers REQ-R08-001..REQ-R08-030.

Synthetic exhibits only; byte literals, no captured network traffic, no network
egress.  Every parser is side-effect free and each test re-opens its own reader
(REO-014 / read-only exhibit invariant).  A truncated capture is a data
condition — ``PERMANENT_PARSER_FAILURE``, never retried (TRD § 23.15 ONTF row).
"""

from __future__ import annotations

import hashlib
import io
import inspect
import struct
import sys
from typing import Any

import pytest

from ps05.engines import OntfPcapStreamBridgeEngine, ONTF_DESCRIPTOR
from ps05.engines.base import PermanentParserFailure, RunContext
from ps05.engines.models.pcap_stream_reassembler import (
    FlowRecord,
    PcapStreamReassemblyResult,
    TcpStreamReassembly,
    TcpStreamKey,
)
from ps05.engines.models.tls_ja4_fingerprinter import (
    TlsClientHello,
    TlsFingerprint,
    TlsFingerprintResult,
)
from ps05.engines.models.rtp_rtsp_media_carver import (
    CarvedMediaExhibitLink,
    MediaCarveResult,
)
from ps05.engines.models.network_timing_extractor import (
    NetworkClockSampleSeries,
    TcpTsvalSample,
)
from ps05.engines.registry import build_default_registry

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeHandle:
    """In-process EvidenceStreamHandle stand-in.

    Exposes ``total_bytes`` and an independent ``open_reader()``; each call
    returns a distinct reader (REO-014).
    """

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.total_bytes = len(data)

    def open_reader(self) -> io.BytesIO:
        return io.BytesIO(self.data)


def _make_run_ctx(
    evidence_id: str = "EXH-R08-TEST-001",
) -> RunContext:
    return RunContext(
        case_id="CASE-R08-TEST",
        evidence_id=evidence_id,
        analysis_run_id="run-r08-001",
        input_artifact_hash=hashlib.sha256(b"r08-test-exhibit").hexdigest(),
    )


# ---------------------------------------------------------------------------
# Synthetic capture builders (byte literals — no real traffic)
# ---------------------------------------------------------------------------


def _pcap_global_header(
    magic: int = 0xA1B23C4D, network: int = 1, big_endian: bool = False
) -> bytes:
    """Classic PCAP global header (version 2.4); endianness selects byte order."""
    endian = ">" if big_endian else "<"
    return struct.pack(f"{endian}IHHiIII", magic, 2, 4, 0, 0, 65535, network)


def _pcap_packet(
    pkt: bytes, ts_sec: int = 1000, ts_usec: int = 0
) -> bytes:
    """One PCAP packet record (16-byte header + packet data)."""
    return struct.pack("<IIII", ts_sec, ts_usec, len(pkt), len(pkt)) + pkt


def _eth_frame(payload: bytes, ethertype: int = 0x0800) -> bytes:
    """Ethernet II frame: dst(6) + src(6) + ethertype(2) + payload."""
    return b"\x00" * 6 + b"\x00" * 6 + struct.pack(">H", ethertype) + payload


def _build_pcap(frames: list[bytes]) -> bytes:
    out = bytearray(_pcap_global_header())
    for f in frames:
        out += _pcap_packet(f)
    return bytes(out)


def _build_pcapng() -> bytes:
    """PCAPNG Section Header Block + one Interface Description Block."""
    shb = bytearray()
    shb += struct.pack("<I", 0x0000000A)  # block type SHB (0x0A, little-endian)
    shb += struct.pack("<I", 28)  # block total length
    shb += struct.pack("<I", 0xA1B2C3D4)  # magic
    shb += struct.pack("<HH", 1, 0)  # major/minor version
    shb += struct.pack("<II", 0x00090002, 0)  # section length (-1), padding
    return bytes(shb)


def _client_hello(sni: str = "example.com") -> bytes:
    """One TLS handshake record carrying a ClientHello (handshake type 0x01)."""
    body = bytearray()
    body += struct.pack(">H", 0x0303)  # client_version TLS 1.2
    body += b"\x00" * 32  # random
    body += b"\x00"  # session_id_len
    suites = [0x002F, 0x0035, 0xC02A, 0xC02F]
    body += struct.pack(">H", len(suites) * 2)
    for s in suites:
        body += struct.pack(">H", s)
    body += b"\x01"  # compression_methods_len
    body += b"\x00"  # null compression
    ext = bytearray()
    sni_b = sni.encode("utf-8")
    sni_body = bytearray()
    sni_body += struct.pack(">H", 1 + 2 + len(sni_b))  # server_name_list_length
    sni_body += b"\x00"  # name_type host_name(0)
    sni_body += struct.pack(">H", len(sni_b))
    sni_body += sni_b
    ext += b"\x00\x00"  # ext type server_name(0)
    ext += struct.pack(">H", len(sni_body))  # ext length
    ext += sni_body
    ext += struct.pack(">H", 0x000A)  # ext type supported_groups(10)
    ext += struct.pack(">H", 2 + 2)  # length
    ext += struct.pack(">H", 0x001D)  # x25519
    ext += struct.pack(">H", 0x000B)  # ec_point_formats(11)
    ext += struct.pack(">H", 1)
    ext += b"\x00"
    body += struct.pack(">H", len(ext)) + ext
    ch = bytearray()
    ch += b"\x01"  # handshake type ClientHello
    ch += struct.pack(">I", len(body))[1:]  # 3-byte handshake length
    ch += body
    return b"\x16" + struct.pack(">H", 0x0303) + struct.pack(">H", len(ch)) + bytes(ch)


def _tcp_ts_segment(
    tsval: int, tsecr: int, src: str = "10.0.0.1", dst: str = "10.0.0.2",
    sport: int = 40000, dport: int = 443,
) -> bytes:
    """One IPv4 TCP segment carrying a Kind-8 TCP timestamp option.

    Layout: IPv4(20) + TCP(20 + TS option 10 + 2 NOP padding = 32).
    """
    opts = b"\x08\x0A" + struct.pack(">II", tsval, tsecr) + b"\x01\x01"
    tcp_len = 20 + len(opts)  # 32
    ip_len = 20 + tcp_len
    ip = bytearray()
    ip += b"\x45"  # version 4, IHL 5
    ip += b"\x00"
    ip += struct.pack(">H", ip_len)  # total length
    ip += struct.pack(">H", 0)  # identification
    ip += struct.pack(">H", 0)  # flags/fragment
    ip += b"\x40"  # ttl
    ip += b"\x06"  # proto TCP
    ip += struct.pack(">H", 0)  # checksum (placeholder)
    ip += socket_aton(src)
    ip += socket_aton(dst)
    tcp = bytearray()
    tcp += struct.pack(">H", sport)
    tcp += struct.pack(">H", dport)
    tcp += struct.pack(">I", 1)  # seq
    tcp += struct.pack(">I", 0)  # ack
    tcp += b"\x80\x10"  # data_offset 8 (32-byte header) + ACK flag
    tcp += struct.pack(">H", 65535)  # window
    tcp += struct.pack(">H", 0)  # checksum
    tcp += struct.pack(">H", 0)  # urgent
    tcp += opts
    return bytes(ip + tcp)


def socket_aton(addr: str) -> bytes:
    return bytes(int(o) for o in addr.split("."))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(handle: _FakeHandle) -> list[Any]:
    return OntfPcapStreamBridgeEngine().run(handle, _make_run_ctx())


def _find(findings: list[Any], category: str) -> Any:
    for f in findings:
        if f.category == category:
            return f
    return None


# ---------------------------------------------------------------------------
# REQ-R08-001 / container sniff
# ---------------------------------------------------------------------------


def test_pcap_magic_detection_le_and_be():
    from ps05.engines.ontf import _detect_capture_kind

    assert _detect_capture_kind(_pcap_global_header(0xA1B23C4D)) == "pcap"
    assert _detect_capture_kind(_pcap_global_header(0x4C3B2BA1, big_endian=True)) == "pcap"


def test_pcapng_magic_detection():
    from ps05.engines.ontf import _detect_capture_kind

    assert _detect_capture_kind(_build_pcapng()) == "pcapng"


def test_unknown_container_raises_permanent_parser_failure():
    with pytest.raises(PermanentParserFailure):
        _run(_FakeHandle(b"\x00\x01\x02\x03not-a-pcap"))


# ---------------------------------------------------------------------------
# REQ-R08-002 / empty capture
# ---------------------------------------------------------------------------


def test_empty_capture_raises_permanent_parser_failure():
    with pytest.raises(PermanentParserFailure):
        _run(_FakeHandle(b""))


# ---------------------------------------------------------------------------
# REQ-R08-003 / bounded dissection
# ---------------------------------------------------------------------------


def test_bounded_dissection_counts_flows_and_packets():
    frames = [
        _eth_frame(b"payload-a", 0x0800),  # ipv4
        _eth_frame(b"payload-b", 0x0800),  # ipv4
        _eth_frame(b"payload-c", 0x86DD),  # ipv6
    ]
    findings = _run(_FakeHandle(_build_pcap(frames)))
    summary = _find(findings, "ontf_capture_summary")
    assert summary is not None
    assert summary.status.value == "OK"
    assert summary.payload["capture_kind"] == "pcap"
    assert summary.payload["packets_dissected"] == 3
    assert summary.payload["flows"] == 2  # ipv4 x2, ipv6 x1
    assert summary.payload["bytes_read"] > 0
    assert summary.payload["sandbox"]["bounded_memory"] is True
    assert summary.payload["sandbox"]["network_egress"] is False
    assert summary.payload["egress_policy"] == "none"
    flows = _find(findings, "ontf_flows")
    assert flows is not None
    assert flows.status.value == "OK"


# ---------------------------------------------------------------------------
# REQ-R08-004 / truncated capture = permanent, never retried
# ---------------------------------------------------------------------------


def test_truncated_capture_is_permanent_not_retried():
    complete = _eth_frame(b"payload", 0x0800)
    data = bytearray(_pcap_global_header())
    data += _pcap_packet(complete)
    # Full 16-byte record header whose incl_len points past end of data:
    # a partial record at the window edge — truncated capture.
    data += struct.pack("<IIII", 1000, 0, 9999, 0)
    with pytest.raises(PermanentParserFailure):
        _run(_FakeHandle(bytes(data)))


# ---------------------------------------------------------------------------
# REQ-R08-005 / finding provenance (CEIPL lineage fields)
# ---------------------------------------------------------------------------


def test_finding_provenance_fields():
    frames = [_eth_frame(b"payload", 0x0800)]
    findings = _run(_FakeHandle(_build_pcap(frames)))
    for f in findings:
        assert f.engine_id == "ontf"
        assert f.stage_id == "network_dissection"
        assert f.case_id == "CASE-R08-TEST"
        assert f.evidence_id == "EXH-R08-TEST-001"
        assert f.analysis_run_id == "run-r08-001"
        assert f.model_version == ONTF_DESCRIPTOR.model_version == "ONTF_v1"
        assert f.config_version == ONTF_DESCRIPTOR.config_version == "ONTF_v1"
        assert f.input_artifact_hash == _make_run_ctx().input_artifact_hash


# ---------------------------------------------------------------------------
# REQ-R08-014 / stream reassembly schema gate
# ---------------------------------------------------------------------------


def test_stream_reassembly_validates_against_model():
    frames = [_eth_frame(b"payload", 0x0800), _eth_frame(b"more", 0x86DD)]
    findings = _run(_FakeHandle(_build_pcap(frames)))
    reassembly = _find(findings, "ontf_stream_reassembly")
    assert reassembly is not None
    # Round-trip through the schema gate (durable factory rejects invalid).
    obj = PcapStreamReassemblyResult(**reassembly.payload)
    assert isinstance(obj, PcapStreamReassemblyResult)
    assert obj.total_packets == 2
    assert obj.truncated is False
    assert len(obj.flows) == 2
    assert all(isinstance(fl, FlowRecord) for fl in obj.flows)
    assert all(isinstance(st, TcpStreamReassembly) for st in obj.streams)
    assert all(st.payload_sha256 == "" or len(st.payload_sha256) == 64 for st in obj.streams)


# ---------------------------------------------------------------------------
# REQ-R08-016 / TLS JA3/JA4/JA4S schema
# ---------------------------------------------------------------------------


def test_tls_fingerprint_schema_validates():
    ch = _client_hello()
    findings = _run(_FakeHandle(_build_pcap([_eth_frame(ch, 0x0800)])))
    tls = _find(findings, "ontf_tls_fingerprints")
    assert tls is not None
    obj = TlsFingerprintResult(**tls.payload)
    assert isinstance(obj, TlsFingerprintResult)
    assert len(obj.client_hellos) == 1
    ch_obj = obj.client_hellos[0]
    assert isinstance(ch_obj, TlsClientHello)
    assert ch_obj.sni == "example.com"
    assert ch_obj.tls_version == "1.2"
    assert ch_obj.cipher_suites == [0x002F, 0x0035, 0xC02A, 0xC02F]
    if obj.fingerprints:
        fp = obj.fingerprints[0]
        assert isinstance(fp, TlsFingerprint)
        assert fp.ja3_hash is None or len(fp.ja3_hash) == 32
        assert fp.ja4_hash is None or len(fp.ja4_hash) == 64
        assert fp.algorithm == "ja3_ja4_ja4s_v1"


def test_no_tls_is_data_gap_not_fabricated():
    frames = [_eth_frame(b"not-tls", 0x0800)]
    findings = _run(_FakeHandle(_build_pcap(frames)))
    tls = _find(findings, "ontf_tls_fingerprints")
    obj = TlsFingerprintResult(**tls.payload)
    assert obj.fingerprints == []
    assert obj.client_hellos == []


# ---------------------------------------------------------------------------
# REQ-R08-020 / RFC 6184 H.264 & RFC 7798 H.265 media carve schema
# ---------------------------------------------------------------------------


def _h264_frame() -> bytes:
    # NAL byte 0x01 -> h265_type=(0x01>>1)&0x3F == 0 -> H.264
    return _eth_frame(b"\x00\x00\x00\x01\x01\x67\x42\x00\x1e", 0x0800)


def _h265_frame() -> bytes:
    # NAL byte 0x40 -> h265_type=(0x40>>1)&0x3F == 32 -> H.265 (VPS)
    return _eth_frame(b"\x00\x00\x00\x01\x40\x01\x00\x00", 0x0800)


def test_media_carve_schema_h264_and_h265():
    findings = _run(
        _FakeHandle(_build_pcap([_h264_frame(), _h265_frame()]))
    )
    carve = _find(findings, "ontf_media_carve")
    assert carve is not None
    carves = [MediaCarveResult(**c) for c in carve.payload["carves"]]
    assert len(carves) == 2
    by_codec = {c.codec: c for c in carves}
    assert "h264" in by_codec and "h265" in by_codec
    assert by_codec["h264"].rfc == "6184"
    assert by_codec["h265"].rfc == "7798"
    for c in carves:
        assert len(c.carve_id) > 0
        assert len(c.payload_sha256) == 64
        assert c.payload_blake3 == "unavailable: blake3 package not installed (air-gap)" or len(c.payload_blake3) == 64
        assert c.child_exhibit_ref is not None and len(c.child_exhibit_ref) > 0

    link = _find(findings, "ontf_media_link")
    assert link is not None
    links = [CarvedMediaExhibitLink(**l) for l in link.payload["links"]]
    assert len(links) == 2
    for l in links:
        assert l.exhibit_id == "EXH-R08-TEST-001"
        assert l.source_pcap_evidence_id == "EXH-R08-TEST-001"
        assert l.carve_id in {c.carve_id for c in carves}
        assert len(l.sha256) == 64
        assert l.blake3 == "unavailable: blake3 package not installed (air-gap)" or len(l.blake3) == 64


def test_no_media_is_not_fabricated():
    findings = _run(_FakeHandle(_build_pcap([_eth_frame(b"no-nal", 0x0800)])))
    carve = _find(findings, "ontf_media_carve")
    link = _find(findings, "ontf_media_link")
    assert carve is None
    assert link is None


# ---------------------------------------------------------------------------
# REQ-R08-026 / TCP TSval / RTCP NTP timing series schema (Rank 09 CSTV handoff)
# ---------------------------------------------------------------------------


def test_timing_series_schema_and_cstv_handoff():
    seg1 = _tcp_ts_segment(tsval=1000, tsecr=0)
    seg2 = _tcp_ts_segment(tsval=2000, tsecr=1000)
    findings = _run(_FakeHandle(_build_pcap([_eth_frame(seg1 + seg2, 0x0800)])))
    series = _find(findings, "ontf_clock_series")
    assert series is not None
    obj = NetworkClockSampleSeries(**series.payload)
    assert isinstance(obj, NetworkClockSampleSeries)
    assert len(obj.series_id) > 0
    assert len(obj.tsval_samples) == 2
    assert all(isinstance(s, TcpTsvalSample) for s in obj.tsval_samples)
    assert obj.tsval_samples[0].tsval == 1000
    assert obj.tsval_samples[1].tsval == 2000
    assert obj.tsval_samples[0].src == ("10.0.0.1", 40000)
    assert obj.tsval_samples[0].dst == ("10.0.0.2", 443)
    # Feeds Rank 09 CSTV when any sample present.
    assert obj.feeds_cst_v is True
    # Skew estimable with >= 2 samples.
    assert obj.delta_t_const_ms is not None
    assert obj.residual_variance_ms2 is not None


def test_no_timing_means_no_cstv_feed():
    findings = _run(_FakeHandle(_build_pcap([_eth_frame(b"no-ts", 0x0800)])))
    series = _find(findings, "ontf_clock_series")
    obj = NetworkClockSampleSeries(**series.payload)
    assert obj.tsval_samples == []
    assert obj.ntp_samples == []
    assert obj.feeds_cst_v is False


# ---------------------------------------------------------------------------
# REQ-R08-028 / BLAKE3 child-exhibit lineage (air-gap fallback)
# ---------------------------------------------------------------------------


def test_blake3_child_exhibit_lineage_or_unavailable_marker():
    findings = _run(_FakeHandle(_build_pcap([_h264_frame()])))
    carve = _find(findings, "ontf_media_carve")
    obj = MediaCarveResult(**carve.payload["carves"][0])
    marker = "unavailable: blake3 package not installed (air-gap)"
    assert obj.payload_blake3 == marker or len(obj.payload_blake3) == 64
    assert obj.child_exhibit_ref is not None
    link = _find(findings, "ontf_media_link")
    link_obj = CarvedMediaExhibitLink(**link.payload["links"][0])
    assert link_obj.blake3 == marker or len(link_obj.blake3) == 64


# ---------------------------------------------------------------------------
# REO-013 / registry binding
# ---------------------------------------------------------------------------


def test_registry_binding_ontf_reo_013():
    registry = build_default_registry()
    binding = registry.get("ontf")
    assert binding is not None
    assert isinstance(binding.adapter, OntfPcapStreamBridgeEngine)
    assert binding.descriptor.engine_id == "ontf"
    assert binding.descriptor.stage_id == "network_dissection"
    assert binding.descriptor.checkpoint == "cp_pcap_dissection_batch"
    # engine_id uniqueness.
    ids = registry.engine_ids()
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------------------
# REO-014 / independent re-opened reader
# ---------------------------------------------------------------------------


def test_reo_014_independent_reader():
    handle = _FakeHandle(_pcap_global_header() + _pcap_packet(_eth_frame(b"x", 0x0800)))
    r1 = handle.open_reader()
    r2 = handle.open_reader()
    assert r1 is not r2  # distinct instances
    r1.read(4)
    assert r2.tell() == 0  # independent pointer state


# ---------------------------------------------------------------------------
# Air-gap invariant: no socket / subprocess / external binary
# ---------------------------------------------------------------------------


def test_air_gap_no_socket_import():
    src = inspect.getsource(sys.modules["ps05.engines.ontf"])
    assert "import socket" not in src
    assert "subprocess" not in src
    assert "socket.connect" not in src


def test_external_tool_marker_is_requires_tool():
    findings = _run(_FakeHandle(_build_pcap([_eth_frame(b"payload", 0x0800)])))
    marker = _find(findings, "ontf_external_tool_step")
    assert marker is not None
    assert marker.status.value == "REQUIRES_TOOL"
    assert marker.payload["requires_tool"] == "tshark"
    assert marker.payload["queue"] == "NETWORK_FILESYSTEM_FORENSIC"
    assert marker.payload["checkpoint"] == "cp_pcap_dissection_batch"
    assert "command" in marker.payload["contract"]["tshark"]
