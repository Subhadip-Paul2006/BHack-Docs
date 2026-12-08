"""Pydantic schemas for TCP stream reassembly and flow records (ONTF Rank 08).

Pure data contracts — no dissection logic lives here.  The
:class:`OntfPcapStreamBridgeEngine` constructs these from dissected bytes and
emits them inside :class:`ps05.engines.base.Finding` payloads, where they are
schema-gated by the durable task factory (invalid output →
``SCHEMA_VALIDATION_FAILURE``, never silently emitted).

All models are frozen: a reassembled stream or flow record is an immutable
evidence artifact, not a working buffer.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class TcpStreamKey(BaseModel):
    """Canonical key for one bidirectional TCP flow.

    ``(src_ip, src_port)`` and ``(dst_ip, dst_port)`` are stored exactly as
    observed.  Consumers that need a direction-independent flow identity should
    canonicalise the 4-tuple (sort the two endpoints) so that A→B and B→A map
    to the same flow key.
    """

    model_config = ConfigDict(frozen=True)

    src_ip: str = Field(min_length=1, description="Source IPv4/IPv6 address")
    src_port: int = Field(ge=0, le=65535, description="Source TCP port")
    dst_ip: str = Field(min_length=1, description="Destination IPv4/IPv6 address")
    dst_port: int = Field(ge=0, le=65535, description="Destination TCP port")


class FlowRecord(BaseModel):
    """Aggregated telemetry for one flow observed in the capture window."""

    model_config = ConfigDict(frozen=True)

    flow_key: TcpStreamKey
    packet_count: int = Field(ge=0, description="Packets observed in this flow")
    byte_count: int = Field(ge=0, description="Payload bytes observed in this flow")
    first_ts: float | None = Field(
        default=None, description="Arrival timestamp (ms) of the first packet, if any"
    )
    last_ts: float | None = Field(
        default=None, description="Arrival timestamp (ms) of the last packet, if any"
    )
    ethertype: int = Field(
        default=0,
        description="Ethernet ethertype (0x0800 IPv4, 0x86DD IPv6, 0x8100 VLAN, else raw)",
    )


class TcpStreamReassembly(BaseModel):
    """One reassembled TCP stream payload with cryptographic lineage.

    ``reassembled_bytes`` is intentionally ``bytes | None``: large streams must
    reference the child exhibit (``child_exhibit_ref``) rather than embed raw
    bytes beyond the engine's read budget.
    """

    model_config = ConfigDict(frozen=True)

    stream_id: str = Field(min_length=1, description="Stable stream identifier")
    key: TcpStreamKey
    payload_sha256: str = Field(
        default="",
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 hex digest of the reassembled payload",
    )
    payload_blake3: str = Field(
        default="",
        description="BLAKE3 hex digest of the reassembled payload, or "
        '"unavailable: blake3 package not installed (air-gap)"',
    )
    child_exhibit_ref: str | None = Field(
        default=None,
        description="CEIPL child-exhibit reference for the stored payload artifact",
    )
    reassembled_bytes: bytes | None = Field(
        default=None,
        description="Bounded in-memory payload; None when stored off-line as a "
        "child exhibit",
    )


class PcapStreamReassemblyResult(BaseModel):
    """Aggregate result of the stream-reassembly dimension of a dissection pass."""

    model_config = ConfigDict(frozen=True)

    streams: list[TcpStreamReassembly] = Field(
        default_factory=list, description="Reassembled streams in this pass"
    )
    flows: list[FlowRecord] = Field(
        default_factory=list, description="Aggregated flow records in this pass"
    )
    total_packets: int = Field(
        default=0, ge=0, description="Total packets dissected across all streams"
    )
    truncated: bool = Field(
        default=False,
        description="True when the read window ended on a partial record "
        "(data condition → PERMANENT_PARSER_FAILURE)",
    )
