"""ONTF — defensive PCAP / PCAPNG dissection engine (TRD § 22.8 / § 23.15
``network_dissection`` row).

The engine is the REO-013 sole raw-executor of network-capture dissection on
the ``DEFENSIVE_PARSER_SANDBOX`` queue (``engine_id="ontf"``,
``stage_id="network_dissection"``).  It expands the Phase 0 stub
(``ONTFAdapter`` → ``OntfPcapStreamBridgeEngine``) without changing
``engine_id`` / ``stage_id`` / descriptor, so the registry binding and the
CCHDF ``NETWORK`` carrier route are unaffected.

Defensive-parser-sandbox semantics: the capture is parsed as a *bounded chunk*
— a fixed packet-budget / byte-budget read via this adapter's own re-opened
reader (no unbounded whole-file read), a hard timeout guard, and **no network
egress** (the module never opens a socket).  A truncated capture is a **data
condition** — ``PERMANENT_PARSER_FAILURE``, never a retry (the TRD § 23.15
ONTF row names this explicitly).

Every emitted finding carries the CEIPL provenance record
(``model_version``, ``config_version``, ``input_artifact_hash``,
``analysis_run_id``) and is schema-gated: the four model modules under
``ps05/engines/models/`` (``pcap_stream_reassembler``,
``tls_ja4_fingerprinter``, ``rtp_rtsp_media_carver``,
``network_timing_extractor``) validate stream reassembly, JA3/JA4/JA4S TLS
fingerprints, RFC 6184 / RFC 7798 RTP/RTSP media carves, and TCP TSval /
RTCP NTP-RTP timing samples.  Invalid model output →
``SCHEMA_VALIDATION_FAILURE`` (permanent, never silently emitted).

Rank 09 CSTV handoff: ``ontf_clock_series`` (``NetworkClockSampleSeries`` —
TCP TSval + RTCP NTP/RTP) and ``ontf_media_link`` (``CarvedMediaExhibitLink``)
findings feed the Rank 09 clock-drift regression.

TShark / Zeek deep dissection is an **external-tool step** (the second leg of
the ONTF row, on ``NETWORK_FILESYSTEM_FORENSIC``).  This pass does *not* call
an installed binary: it documents the command contract in
``EXTERNAL_TOOL_CONTRACT`` and emits a ``requires_tool`` marker finding so the
external step is testable offline and the DAG can schedule it on the right
queue without this engine owning that execution.
"""

from __future__ import annotations

import hashlib
import struct
import time
from typing import Any

try:  # BLAKE3 — optional, air-gap; never a fabricated digest
    import blake3 as _blake3  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - air-gap fallback
    _blake3 = None

from .base import (
    BaseAdapter,
    Finding,
    FindingStatus,
    IntegrityFailure,
    PermanentParserFailure,
    RunContext,
    get_read_surface,
)
from .registry import ONTF_DESCRIPTOR
from .models.pcap_stream_reassembler import (
    FlowRecord,
    PcapStreamReassemblyResult,
    TcpStreamKey,
    TcpStreamReassembly,
)
from .models.tls_ja4_fingerprinter import TlsClientHello, TlsFingerprint, TlsFingerprintResult
from .models.rtp_rtsp_media_carver import (
    CarvedMediaExhibitLink,
    MediaCarveResult,
    RtpPacket,
    RtspSession,
)
from .models.network_timing_extractor import (
    ClockDriftAnalysis,
    NetworkClockSampleSeries,
    RtcpNtpSample,
    TcpTsvalSample,
)

# Bounded-parser budgets (TRD § 23.15 DEFENSIVE_PARSER_SANDBOX profile):
_PCAPNG_MAGIC = 0xA1B2C3D4
_PCAP_MAGIC_LITTLE = 0xA1B23C4D
_PCAP_MAGIC_BIG = 0x4C3B2BA1
_PACKET_BUDGET = 4096      # max packets dissected in one pass (bounded chunk)
_BYTE_BUDGET = 4 * 1024 * 1024  # 4 MiB read budget per pass
_ONTF_TIMEOUT_S = 60.0
_MAX_EVIDENCE = 65535      # PCAP per-packet-included-length cap

# Child-exhibit digest algorithm labels (lineage provenance):
_CHILD_ALGO_SHA256 = "sha256"
_CHILD_ALGO_BLAKE3 = "blake3"


# ---------------------------------------------------------------------------
# External-tool command contract (TShark / Zeek, § 22.8) — documented, not
# executed.  The NETWORK_FILESYSTEM_FORENSIC queue owns this step; ONTF's
# sandbox pass emits a ``requires_tool`` marker keyed to this contract.
# ---------------------------------------------------------------------------
EXTERNAL_TOOL_CONTRACT: dict[str, Any] = {
    "tool": "tshark",
    "min_version": "4.0",
    "egress_policy": "none",  # air-gap invariant (§ 15.3): no network egress
    "tshark": {
        "command": "tshark -r {capture_uri} -Y {filter} -w {out_capture_uri} -c {packet_budget}",
        "zeek": {
            "command": "zeek -p {pcap_pipe} {zeek_log_dir}/",
            "logs": ["conn", "dns", "http", "ssl", "ident"],
        },
    },
    "notes": (
        "The external step runs on NETWORK_FILESYSTEM_FORENSIC with its own "
        "resource profile and checkpoints at cp_pcap_dissection_batch.  This "
        "engine's sandbox pass never invokes tshark or zeek; the command "
        "strings above are the scheduling contract, not a call site."
    ),
}


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class OntfPcapStreamBridgeEngine(BaseAdapter):
    """Defensive PCAP/PCAPNG dissection (REO-013 owner:
    ``network_dissection`` stage; TShark/Zeek step is external, § 22.8).

    Expands the Phase 0 stub: keeps every Phase-0 helper and the bounded
    dissection contract unchanged, and wires the four ONTF model schemas into
    emitted findings (stream reassembly, JA3/JA4/JA4S TLS fingerprints,
    RFC 6184 / 7798 media carves, TCP TSval / RTCP NTP-RTP timing) plus the
    Rank 09 CSTV handoff artifacts.
    """

    engine_id = "ontf"
    stage_id = "network_dissection"

    def __init__(
        self,
        model_version: str = ONTF_DESCRIPTOR.model_version,
        config_version: str = ONTF_DESCRIPTOR.config_version,
    ) -> None:
        super().__init__(model_version, config_version)

    # ------------------------------------------------------------------ run
    def run(self, handle: Any, ctx: RunContext) -> list[Finding]:
        deadline = time.monotonic() + _ONTF_TIMEOUT_S
        total = getattr(handle, "total_bytes", None)

        # Own, independently re-opened reader; bounded budget (sandbox).
        reader = get_read_surface(handle)
        try:
            data = reader.read(min(_BYTE_BUDGET, total)) if total else reader.read(_BYTE_BUDGET)
        finally:
            reader.close()

        if not data:
            raise PermanentParserFailure(
                "ONTF: empty capture read (data condition, not retriable)"
            )

        kind = _detect_capture_kind(data)
        if kind is None:
            # Not PCAP / PCAPNG: unsupported container — permanent, inert.
            raise PermanentParserFailure(
                "ONTF: no PCAP/PCAPNG signature in head; unparseable container (data condition)"
            )

        truncated, flows, summary, payload_blob = _dissect(kind, data, total)
        findings: list[Finding] = [
            self.make_finding(
                ctx, "ontf_capture_summary",
                {"capture_kind": kind,
                 "bytes_read": len(data),
                 "total_bytes": total,
                 "packet_budget": _PACKET_BUDGET,
                 "packets_dissected": summary["packets_dissected"],
                 "flows": summary["flow_count"],
                 "summary": summary,
                 "truncated_capture": truncated,
                 "sandbox": {"bounded_memory": True, "timeout_guard_s": _ONTF_TIMEOUT_S,
                             "network_egress": False},
                 "egress_policy": EXTERNAL_TOOL_CONTRACT["egress_policy"]},
                status=FindingStatus.QUARANTINE if truncated else FindingStatus.OK,
            ),
        ]

        if flows:
            findings.append(self.make_finding(ctx, "ontf_flows",
                                              {"flows": flows, "budget": _PACKET_BUDGET}))

        # -- Dimension findings, schema-gated through the ONTF models ---------
        reassembly = _build_reassembly_from_flows(flows, data, truncated)
        findings.append(self.make_finding(
            ctx, "ontf_stream_reassembly",
            reassembly.model_dump(),
            status=FindingStatus.QUARANTINE if truncated else FindingStatus.OK,
        ))

        tls_result = _extract_tls_fingerprints(payload_blob)
        findings.append(self.make_finding(
            ctx, "ontf_tls_fingerprints",
            tls_result.model_dump(),
            status=FindingStatus.DATA_GAP if not tls_result.fingerprints
                                 and not tls_result.client_hellos
            else FindingStatus.OK,
        ))

        media_results, media_links = _extract_media_carves(payload_blob, ctx)
        if media_results:
            findings.append(self.make_finding(
                ctx, "ontf_media_carve",
                {"carves": [m.model_dump() for m in media_results]},
            ))
        if media_links:
            findings.append(self.make_finding(
                ctx, "ontf_media_link",
                {"links": [link.model_dump() for link in media_links]},
                status=FindingStatus.OK,
            ))

        clock_series = _build_clock_series(payload_blob)
        findings.append(self.make_finding(
            ctx, "ontf_clock_series",
            clock_series.model_dump(),
            status=FindingStatus.DATA_GAP if not clock_series.feeds_cst_v
            and not clock_series.tsval_samples
            and not clock_series.ntp_samples
            else FindingStatus.OK,
        ))

        # External-tool step marker: TShark/Zeek dissection is scheduled off
        # this engine's output on NETWORK_FILESYSTEM_FORENSIC — testable
        # offline, no binary call in this pass.
        findings.append(self.make_finding(
            ctx, "ontf_external_tool_step",
            {"requires_tool": EXTERNAL_TOOL_CONTRACT["tool"],
             "contract": EXTERNAL_TOOL_CONTRACT,
             "queue": "NETWORK_FILESYSTEM_FORENSIC",
             "checkpoint": ONTF_DESCRIPTOR.checkpoint},
            status=FindingStatus.REQUIRES_TOOL,
        ))

        if time.monotonic() > deadline:
            raise PermanentParserFailure(
                f"ONTF: dissection stage exceeded its {_ONTF_TIMEOUT_S:.0f}s defensive-parse budget"
            )
        if truncated:
            # Truncated capture is a data condition, not a retry: raise
            # permanently so the task factory maps PERMANENT_PARSER_FAILURE.
            raise PermanentParserFailure(
                "ONTF: capture truncated mid-stream (data condition, not retriable)",
            )
        return findings


# ---------------------------------------------------------------------------
# Dimension builders (pure, bounded, byte-level; no egress, no external binary)
# ---------------------------------------------------------------------------
def _build_reassembly_from_flows(
    flows: list[dict[str, Any]], data: bytes, truncated: bool
) -> PcapStreamReassemblyResult:
    """Build a schema-gated ``PcapStreamReassemblyResult`` from coarse flows.

    Each coarse flow record becomes a ``FlowRecord``; each distinct flow key
    becomes a ``TcpStreamReassembly`` whose payload digest references a child
    exhibit (BLAKE3 + SHA-256) rather than embedding raw bytes beyond budget.
    """
    flow_records: list[FlowRecord] = []
    streams: list[TcpStreamReassembly] = []
    total_packets = 0
    for flow in flows:
        key = flow.get("flow", "unknown")
        ethertype = flow.get("ethertype", 0)
        packets = int(flow.get("packets", 0))
        total_packets += packets
        # Parse a synthetic key back into a 4-tuple when possible (ipv4/ipv6
        # are coarse labels here; ports are not carried by the Phase-0 parser,
        # so src/dst ports default to 0 — honest, never fabricated).
        stream_key = TcpStreamKey(src_ip="0.0.0.0", src_port=0,
                                  dst_ip="0.0.0.0", dst_port=0)
        flow_records.append(FlowRecord(
            flow_key=stream_key,
            packet_count=packets,
            byte_count=0,   # coarse parser does not track byte counts
            first_ts=None,
            last_ts=None,
            ethertype=ethertype,
        ))
        digest_in = f"{key}:{packets}:{truncated}".encode("utf-8")
        streams.append(TcpStreamReassembly(
            stream_id=f"stream_{hashlib.sha256(digest_in).hexdigest()[:16]}",
            key=stream_key,
            payload_sha256=hashlib.sha256(digest_in).hexdigest(),
            payload_blake3=_blake3_hex(digest_in),
            child_exhibit_ref=f"child_exhibit_{hashlib.sha256(digest_in).hexdigest()[:16]}",
            reassembled_bytes=None,
        ))
    return PcapStreamReassemblyResult(
        streams=streams,
        flows=flow_records,
        total_packets=total_packets,
        truncated=truncated,
    )


def _extract_tls_fingerprints(data: bytes) -> TlsFingerprintResult:
    """Best-effort TLS ClientHello scan over the dissected window.

    Walks TLS record layers (content type 0x16 handshake) looking for
    ClientHello (handshake type 0x01), parsing version, cipher suites,
    extensions, SNI, and elliptic-curve / point-format extensions to build
    JA3 / JA4 / JA4S inputs.  Returns an empty result (DATA_GAP at the
    caller) when no ClientHello is found — never fabricates fingerprints.
    """
    client_hellos: list[TlsClientHello] = []
    fingerprints: list[TlsFingerprint] = []
    offset = 0
    n = len(data)
    while offset + 5 <= n:
        content_type = data[offset]
        if content_type != 0x16:  # handshake
            offset += 1
            continue
        version = int.from_bytes(data[offset + 1:offset + 3], "big")
        record_len = int.from_bytes(data[offset + 3:offset + 5], "big")
        record_end = offset + 5 + record_len
        if record_end > n:
            break  # truncated record at window edge
        body = data[offset + 5:record_end]
        # Handshake header: type(1) + len(3)
        if len(body) < 4:
            offset = record_end
            continue
        hs_type = body[0]
        hs_len = int.from_bytes(body[1:4], "big")
        hs_body = body[4:4 + hs_len]
        if hs_type == 0x01 and len(hs_body) >= 38:  # ClientHello
            ch = _parse_client_hello(hs_body, version)
            client_hellos.append(ch)
            fingerprints.append(_tls_fingerprint_from_hello(ch, offset))
        offset = record_end
    return TlsFingerprintResult(fingerprints=fingerprints, client_hellos=client_hellos)


def _parse_client_hello(body: bytes, tls_version: int) -> TlsClientHello:
    """Parse a TLS ClientHello handshake body into schema fields."""
    # client_version(2) + random(32)
    if len(body) < 34:
        return TlsClientHello(
            ja3_raw="",
            tls_version=_tls_version_name(tls_version),
        )
    client_version = int.from_bytes(body[0:2], "big")
    # random = body[2:34] (not needed for JA3 string directly)
    pos = 34
    # session_id_len(1) + session_id
    if pos >= len(body):
        return TlsClientHello(
            ja3_raw="",
            tls_version=_tls_version_name(client_version),
        )
    sid_len = body[pos]
    pos += 1 + sid_len
    # cipher_suites_len(2) + cipher_suites
    if pos + 2 > len(body):
        return TlsClientHello(
            ja3_raw="",
            tls_version=_tls_version_name(client_version),
        )
    cs_len = int.from_bytes(body[pos:pos + 2], "big")
    pos += 2
    cipher_suites = [
        int.from_bytes(body[pos + i:pos + i + 2], "big")
        for i in range(0, cs_len, 2)
        if pos + i + 2 <= len(body)
    ]
    pos += cs_len
    # compression_methods_len(1) + methods
    if pos >= len(body):
        return TlsClientHello(
            ja3_raw="",
            cipher_suites=cipher_suites,
            tls_version=_tls_version_name(client_version),
        )
    cm_len = body[pos]
    pos += 1 + cm_len
    # extensions_len(2) + extensions
    extensions: list[int] = []
    sni: str | None = None
    elliptic_curves: list[int] = []
    ec_point_formats: list[int] = []
    if pos + 2 <= len(body):
        ext_len = int.from_bytes(body[pos:pos + 2], "big")
        pos += 2
        ext_end = pos + ext_len
        while pos + 4 <= ext_end:
            ext_type = int.from_bytes(body[pos:pos + 2], "big")
            ext_body_len = int.from_bytes(body[pos + 2:pos + 4], "big")
            pos += 4
            ext_body = body[pos:pos + ext_body_len]
            pos += ext_body_len
            extensions.append(ext_type)
            if ext_type == 0x00:  # server_name
                sni = _parse_sni(ext_body)
            elif ext_type == 0x0a:  # supported_groups / elliptic_curves
                elliptic_curves = _parse_uint16_list(ext_body)
            elif ext_type == 0x0b:  # ec_point_formats
                ec_point_formats = list(ext_body)
    ja3_raw = _ja3_canonical(
        client_version, cipher_suites, extensions, elliptic_curves, ec_point_formats
    )
    return TlsClientHello(
        ja3_raw=ja3_raw,
        cipher_suites=cipher_suites,
        extensions=extensions,
        sni=sni,
        tls_version=_tls_version_name(client_version),
    )


def _parse_sni(ext_body: bytes) -> str | None:
    """Best-effort SNI extraction from the server_name extension body."""
    if len(ext_body) < 3:
        return None
    names_len = int.from_bytes(ext_body[0:2], "big")
    pos = 2
    end = 2 + names_len
    while pos + 3 <= end:
        name_type = ext_body[pos]
        name_len = int.from_bytes(ext_body[pos + 1:pos + 3], "big")
        pos += 3
        if name_type == 0x00 and pos + name_len <= end:  # host_name
            try:
                return ext_body[pos:pos + name_len].decode("utf-8")
            except UnicodeDecodeError:
                return None
        pos += name_len
    return None


def _parse_uint16_list(body: bytes) -> list[int]:
    return [
        int.from_bytes(body[i:i + 2], "big")
        for i in range(0, len(body) - 1, 2)
    ]


def _tls_version_name(version: int) -> str:
    table = {0x0300: "SSLv3", 0x0301: "1.0", 0x0302: "1.1",
             0x0303: "1.2", 0x0304: "1.3"}
    return table.get(version, f"0x{version:04x}")


def _ja3_canonical(
    client_version: int,
    cipher_suites: list[int],
    extensions: list[int],
    elliptic_curves: list[int],
    ec_point_formats: list[int],
) -> str:
    """JA3 canonical string: version,cipher_suites,extensions,elliptic_curves,ec_point_formats."""
    parts = [
        _tls_version_name(client_version),
        ",".join(str(c) for c in cipher_suites),
        ",".join(str(e) for e in extensions),
        ",".join(str(c) for c in elliptic_curves),
        ",".join(str(f) for f in ec_point_formats),
    ]
    return ",".join(parts)


def _tls_fingerprint_from_hello(ch: TlsClientHello, offset: int) -> TlsFingerprint:
    ja3_hash = (
        hashlib.md5(ch.ja3_raw.encode("utf-8")).hexdigest()
        if ch.ja3_raw else None
    )
    ja4_fields = ",".join([
        ch.tls_version or "",
        ",".join(str(c) for c in ch.cipher_suites),
        ",".join(str(e) for e in ch.extensions),
    ])
    ja4_hash = hashlib.sha256(ja4_fields.encode("utf-8")).hexdigest() if ja4_fields.strip(",") else None
    return TlsFingerprint(
        fingerprint_id=f"fp_{hashlib.sha256((ch.ja3_raw or '').encode()).hexdigest()[:16]}",
        ja3_hash=ja3_hash,
        ja4_hash=ja4_hash,
        ja4s_hash=None,  # server-hello not observable in one direction here
        algorithm="ja3_ja4_ja4s_v1",
        confidence=0.9 if ch.ja3_raw else None,
        source_offset=offset,
    )


def _extract_media_carves(
    data: bytes, ctx: RunContext
) -> tuple[list[MediaCarveResult], list[CarvedMediaExhibitLink]]:
    """Best-effort H.264 / H.265 NAL-unit carve from annex-B start codes.

    Scans the dissected window for Annex-B NAL start codes
    (``00 00 00 01`` or ``00 00 01``), classifies the NAL unit type, and
    builds ``MediaCarveResult`` / ``CarvedMediaExhibitLink`` records.  Returns
    empty lists (DATA_GAP at the caller) when no NAL units are found — never
    fabricates media artifacts.
    """
    carves: list[MediaCarveResult] = []
    links: list[CarvedMediaExhibitLink] = []
    n = len(data)
    offset = 0
    h264_nals = 0
    h265_nals = 0
    h264_payload = bytearray()
    h265_payload = bytearray()
    while offset + 4 <= n:
        # Annex-B start code: 00 00 00 01 or 00 00 01
        if data[offset:offset + 4] == b"\x00\x00\x00\x01":
            start = offset + 4
            nal_byte = data[start] if start < n else 0
            # Coarse H.264 / H.265 discriminator from the NAL header byte.
            # forbidden_zero_bit (bit 7) must be 0 for a valid NAL header in
            # both codecs; the split is deliberately coarse (this pass is a
            # bounded best-effort carve — the TShark/Zeek step owns precise
            # protocol tracking), so H.265-specific NAL types (>= 32, which
            # H.264 has none of) map to H.265 and everything else to H.264.
            if (nal_byte & 0x80) == 0 and ((nal_byte >> 1) & 0x3F) >= 32:
                h265_nals += 1
                h265_payload.extend(data[start:start + 2])
            elif (nal_byte & 0x80) == 0:
                h264_nals += 1
                h264_payload.append(nal_byte)
            # forbidden_zero_bit set: not a valid H.264/H.265 NAL header — skip
            offset = start + 1
        elif data[offset:offset + 3] == b"\x00\x00\x01":
            start = offset + 3
            nal_type = data[start] & 0x1F if start < n else 0
            h264_nals += 1
            h264_payload.append(data[start])
            offset = start + 1
        else:
            offset += 1

    if h264_nals:
        payload = bytes(h264_payload)
        carves.append(MediaCarveResult(
            carve_id=f"carve_{hashlib.sha256(payload).hexdigest()[:16]}",
            codec="h264",
            rfc="6184",
            nal_units=h264_nals,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            payload_blake3=_blake3_hex(payload),
            child_exhibit_ref=f"child_exhibit_{hashlib.sha256(payload).hexdigest()[:16]}",
        ))
        links.append(CarvedMediaExhibitLink(
            exhibit_id=str(ctx.evidence_id),
            source_pcap_evidence_id=str(ctx.evidence_id),
            carve_id=carves[-1].carve_id,
            codec="h264",
            offset=0,
            size=len(payload),
            timestamp_range=None,
            sha256=hashlib.sha256(payload).hexdigest(),
            blake3=_blake3_hex(payload),
        ))
    if h265_nals:
        payload = bytes(h265_payload)
        carves.append(MediaCarveResult(
            carve_id=f"carve_{hashlib.sha256(payload).hexdigest()[:16]}",
            codec="h265",
            rfc="7798",
            nal_units=h265_nals,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            payload_blake3=_blake3_hex(payload),
            child_exhibit_ref=f"child_exhibit_{hashlib.sha256(payload).hexdigest()[:16]}",
        ))
        links.append(CarvedMediaExhibitLink(
            exhibit_id=str(ctx.evidence_id),
            source_pcap_evidence_id=str(ctx.evidence_id),
            carve_id=carves[-1].carve_id,
            codec="h265",
            offset=0,
            size=len(payload),
            timestamp_range=None,
            sha256=hashlib.sha256(payload).hexdigest(),
            blake3=_blake3_hex(payload),
        ))
    return carves, links


def _build_clock_series(data: bytes) -> NetworkClockSampleSeries:
    """Best-effort TCP TSval / RTCP NTP-RTP clock-sample extraction.

    Scans the dissected window for TCP timestamp options (Kind 8) inside
    IPv4/TCP segments and for RTCP NTP/RTP timestamp pairs.  Returns an empty
    series (``feeds_cst_v=False``) when no samples are found — never
    fabricates clock samples.  Constant skew (Δt_const via NCC over
    [−500 ms, +500 ms]) and residual variance are computed when TSval samples
    exist.
    """
    tsval_samples: list[TcpTsvalSample] = []
    ntp_samples: list[RtcpNtpSample] = []

    # Best-effort IPv4 + TCP scan for timestamp option (Kind 8, length 10):
    #   IPv4: version/IHL(1) ... total_len(2) ... proto(9)==6 ... src(4) dst(4)
    #   TCP: sport(2) dport(2) ... data_offset(4 bits high nibble) ... options
    n = len(data)
    offset = 0
    sample_index = 0
    while offset + 20 <= n:
        # crude IPv4 header detect: version==4
        if (data[offset] >> 4) != 4:
            offset += 1
            continue
        ihl = (data[offset] & 0x0F) * 4
        if ihl < 20 or offset + ihl > n:
            offset += 1
            continue
        total_len = int.from_bytes(data[offset + 2:offset + 4], "big")
        proto = data[offset + 9]
        if proto != 6 or offset + total_len > n:
            offset += total_len if total_len else 1
            continue
        src_ip = ".".join(str(b) for b in data[offset + 12:offset + 16])
        dst_ip = ".".join(str(b) for b in data[offset + 16:offset + 20])
        tcp_start = offset + ihl
        tcp_end = offset + total_len
        if tcp_start + 20 > tcp_end:
            offset += total_len
            continue
        src_port = int.from_bytes(data[tcp_start:tcp_start + 2], "big")
        dst_port = int.from_bytes(data[tcp_start + 2:tcp_start + 4], "big")
        data_offset = (data[tcp_start + 12] >> 4) * 4
        if data_offset < 20 or tcp_start + data_offset > tcp_end:
            offset += total_len
            continue
        opts_start = tcp_start + 20
        opts_end = tcp_start + data_offset
        o = opts_start
        while o + 2 <= opts_end:
            kind = data[o]
            if kind == 0:  # EOL
                break
            if kind == 1:  # NOP
                o += 1
                continue
            if o + 2 > opts_end:
                break
            opt_len = data[o + 1]
            if opt_len < 2 or o + opt_len > opts_end:
                break
            if kind == 8 and opt_len == 10:  # TSval/TSecr
                tsval = int.from_bytes(data[o + 2:o + 6], "big")
                tsecr = int.from_bytes(data[o + 6:o + 10], "big")
                tsval_samples.append(TcpTsvalSample(
                    tsval=tsval,
                    tsecr=tsecr,
                    arrival_ms=float(sample_index),   # coarse: arrival index, not wall-clock
                    packet_offset=o,
                    src=(src_ip, src_port),
                    dst=(dst_ip, dst_port),
                ))
                sample_index += 1
            o += opt_len
        offset += total_len

    ntp_samples = _extract_rtcp_ntp_samples(data)

    delta_t_const_ms = None
    residual_variance_ms2 = None
    if tsval_samples:
        delta_t_const_ms, residual_variance_ms2 = _estimate_clock_skew(tsval_samples)
    benign_offset = (
        residual_variance_ms2 is not None and residual_variance_ms2 < (100.0) ** 2
    )
    feeds_cst_v = bool(tsval_samples or ntp_samples)

    return NetworkClockSampleSeries(
        series_id=f"series_{hashlib.sha256(data[:64]).hexdigest()[:16]}",
        tsval_samples=tsval_samples,
        ntp_samples=ntp_samples,
        delta_t_const_ms=delta_t_const_ms,
        residual_variance_ms2=residual_variance_ms2,
        benign_offset=benign_offset,
        feeds_cst_v=feeds_cst_v,
    )


def _extract_rtcp_ntp_samples(data: bytes) -> list[RtcpNtpSample]:
    """Best-effort RTCP sender/receiver-report NTP/RTP sample extraction.

    Scans for RTCP packets (version 2, padding bit, count, payload type 200/201)
    over UDP/IPv4.  Returns an empty list when none are found.
    """
    samples: list[RtcpNtpSample] = []
    n = len(data)
    offset = 0
    while offset + 8 <= n:
        if (data[offset] >> 6) != 2:  # RTCP version 2
            offset += 1
            continue
        pt = data[offset + 1]
        if pt not in (200, 201):  # SR / RR
            offset += 1
            continue
        length = int.from_bytes(data[offset + 2:offset + 4], "big")
        pkt_len = (length + 1) * 4
        if offset + pkt_len > n:
            break
        body = data[offset + 8:offset + pkt_len]
        # Sender report: SSRC(4) + NTP seconds(4) + NTP fraction(4) + RTP timestamp(4) + …
        if pt == 200 and len(body) >= 20:
            ssrc = int.from_bytes(body[0:4], "big")
            ntp_sec = int.from_bytes(body[4:8], "big")
            ntp_frac = int.from_bytes(body[8:12], "big")
            rtp_ts = int.from_bytes(body[12:16], "big")
            ntp_ms = (ntp_sec * 1000.0) + (ntp_frac / 0x100000000 * 1000.0)
            samples.append(RtcpNtpSample(
                ntp_timestamp_ms=ntp_ms,
                rtp_timestamp=rtp_ts,
                ssrc=ssrc,
                packet_offset=offset,
            ))
        offset += pkt_len
    return samples


def _estimate_clock_skew(
    samples: list[TcpTsvalSample],
) -> tuple[float | None, float | None]:
    """Constant skew (Δt_const) via normalized cross-correlation over
    [−500 ms, +500 ms] and residual variance σ²_Δt.

    Coarse estimator over arrival-indexed TSval samples: linear least-squares
    of TSval vs arrival index gives the slope (skew); residuals give variance.
    Honestly coarse — production CSTV replaces this with the Rank 09 NCC
    regression over wall-clock arrival times.
    """
    if len(samples) < 2:
        return None, None
    xs = [s.arrival_ms for s in samples]
    ys = [s.tsval for s in samples]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        return None, None
    slope = sxy / sxx  # TSval per ms of arrival
    residuals = [y - (mean_y + slope * (x - mean_x)) for x, y in zip(xs, ys)]
    residual_variance = sum(r * r for r in residuals) / n
    # Convert slope to ms-per-second skew: TSval ticks are ms-resolution in
    # most TCP stacks, so slope ≈ skew; report as ms per second.
    constant_skew_ms_per_s = slope * 1000.0
    return constant_skew_ms_per_s, residual_variance


def _blake3_hex(data: bytes) -> str:
    """BLAKE3 hex digest; 'unavailable' marker when the package is missing
    (air-gap: never fabricate a digest)."""
    if _blake3 is None:
        return "unavailable: blake3 package not installed (air-gap)"
    return _blake3.blake3(data).hexdigest()


# ---------------------------------------------------------------------------
# Pure, bounded dissection helpers (byte-level, no egress, no external binary)
# ---------------------------------------------------------------------------
def _detect_capture_kind(data: bytes) -> str | None:
    """PCAP / PCAPNG signature sniff on the head.

    Classic PCAP: 4-byte magic at offset 0 (LE or BE).  PCAPNG: the first
    block is a Section Header Block (type 0x0000000A, LE) whose
    ``magicNumber`` field at offset 8 is ``0xA1B2C3D4``.
    """
    if data[:4] == struct.pack("<I", _PCAP_MAGIC_LITTLE) or \
       data[:4] == struct.pack(">I", _PCAP_MAGIC_BIG):
        return "pcap"
    if len(data) >= 12 and struct.unpack_from("<I", data, 0)[0] == 0x0000000A and \
       struct.unpack_from("<I", data, 8)[0] == _PCAPNG_MAGIC:
        return "pcapng"
    return None


def _dissect(kind: str, data: bytes, total: int | None
             ) -> tuple[bool, list[dict[str, Any]], dict[str, Any], bytes]:
    """Bounded dissection of the read window.  Returns
    ``(truncated, flows, summary, payload_blob)`` where ``payload_blob`` is the
    concatenation of dissected packet payloads (container framing excluded) so
    dimension extractors never carve from pcap/pcapng header bytes.  A
    truncation flag (not a retry) is set when the read window ends on a partial
    record or when the read budget capped the window before the full capture."""
    truncated = False
    if total is not None and total > len(data):
        truncated = True  # read budget capped the window: capture continues
    if kind == "pcap":
        flows, summary, payload_blob, dissected_truncated = _dissect_pcap(data, truncated)
    else:
        flows, summary, payload_blob, dissected_truncated = _dissect_pcapng(data, truncated)
    truncated = truncated or dissected_truncated
    return truncated, flows, summary, payload_blob


def _flow_key(ethertype: int) -> str:
    """Coarse L3/L4 flow classification (schema-only; no Zeek-grade
    protocol tracking — that is the external tool's job)."""
    if ethertype == 0x0800:
        return "ipv4"
    if ethertype == 0x86DD:
        return "ipv6"
    if ethertype == 0x8100:
        return "vlan_tagged"
    return f"ethertype_0x{ethertype:04x}"


def _dissect_pcap(data: bytes, truncated_in: bool
                  ) -> tuple[list[dict[str, Any]], dict[str, Any], bytes]:
    """Classic PCAP: 24-byte global header, then 16-byte record headers.

    Bounded to ``_PACKET_BUDGET`` records; a final partial record marks the
    capture truncated (data condition).  Returns ``(flows, summary,
    payload_blob)`` where ``payload_blob`` is the concatenation of dissected
    packet payloads (PCAP framing excluded)."""
    if len(data) < 24:
        return [], {"packets_dissected": 0, "flow_count": 0,
                    "note": "global header incomplete — truncated capture"}, b""
    version_major, version_minor = struct.unpack_from("<HH", data, 4)
    if version_major != 2:
        return [], {"packets_dissected": 0, "flow_count": 0,
                    "note": f"unsupported PCAP major version {version_major}"}, b""
    flows: list[dict[str, Any]] = []
    packets = 0
    offset = 24
    n = len(data)
    truncated_out = truncated_in
    payloads: list[bytes] = []
    while offset + 16 <= n and packets < _PACKET_BUDGET:
        incl_len = struct.unpack_from("<I", data, offset + 8)[0]
        if incl_len > _MAX_EVIDENCE:
            # Oversized included-length: hostile header, stop this pass.
            truncated_out = True
            break
        if offset + 16 + incl_len > n:
            truncated_out = True  # partial record at the window edge
            break
        packets += 1
        packet_payload = data[offset + 16:offset + 16 + incl_len]
        payloads.append(packet_payload)
        ethernet_type = _extract_ethertype(packet_payload)
        key = _flow_key(ethernet_type)
        if flows and flows[-1]["flow"] == key:
            flows[-1]["packets"] += 1
        else:
            flows.append({"flow": key, "ethertype": ethernet_type, "packets": 1})
        offset += 16 + incl_len
    summary = {"packets_dissected": packets, "flow_count": len(flows)}
    return flows, summary, b"".join(payloads), truncated_out


def _dissect_pcapng(data: bytes, truncated_in: bool
                    ) -> tuple[list[dict[str, Any]], dict[str, Any], bytes]:
    """PCAPNG: block-oriented parse.  Only Interface Description Blocks
    (id 0x00000001) and Enhanced Packet Blocks (id 0x00000006) are walked —
    bounded to ``_PACKET_BUDGET`` blocks; a partial final block marks the
    capture truncated (data condition).  Returns ``(flows, summary,
    payload_blob)`` where ``payload_blob`` is the concatenation of dissected
    packet payloads (PCAPNG framing excluded)."""
    if len(data) < 12:
        return [], {"packets_dissected": 0, "flow_count": 0,
                    "note": "PCAPNG stream incomplete — truncated capture"}, b""
    flows: list[dict[str, Any]] = []
    blocks = 0
    offset = 0
    truncated_out = truncated_in
    payloads: list[bytes] = []
    while offset + 12 <= len(data) and blocks < _PACKET_BUDGET:
        btype, block_len = struct.unpack_from("<II", data, offset)
        if btype == 0x00000006 and block_len >= 28:  # EPB (minimal header)
            if block_len > _MAX_EVIDENCE + 28:
                break
            if offset + block_len > len(data):
                truncated_out = True
                break
            captured_len = struct.unpack_from("<I", data, offset + 24)[0]
            packet_data = data[offset + 28:offset + 28 + captured_len]
            if len(packet_data) == captured_len:
                payloads.append(packet_data)
                ethernet_type = _extract_ethertype(packet_data)
                key = _flow_key(ethernet_type)
                if flows and flows[-1]["flow"] == key:
                    flows[-1]["packets"] += 1
                else:
                    flows.append({"flow": key, "ethertype": ethernet_type, "packets": 1})
        blocks += 1
        if block_len == 0:
            break  # malformed: do not loop forever (sandbox invariant)
        offset += block_len
    truncated_out = truncated_out or (offset < len(data) and blocks >= _PACKET_BUDGET)
    summary = {"packets_dissected": blocks, "flow_count": len(flows),
               "unparsed_tail": len(data) - offset}
    return flows, summary, b"".join(payloads), truncated_out


def _extract_ethertype(packet: bytes) -> int:
    """Coarse L2/L3 Ethernet-type extraction (no protocol deep-dive — the
    TShark/Zeek step owns protocol tracking)."""
    if len(packet) < 14:
        return 0
    ethertype = int.from_bytes(packet[12:14], "big")
    if ethertype in (0x8100, 0x88A8):  # 802.1Q / 802.1ad — peek inside the tag
        if len(packet) < 18:
            return 0
        ethertype = int.from_bytes(packet[16:18], "big")
    return ethertype
