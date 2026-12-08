"""Pydantic schemas for RTP/RTSP media carving (RFC 6184 H.264 / RFC 7798 H.265)
(ONTF Rank 08).

Pure data contracts — NAL-unit parsing lives in the engine; these models are the
schema gate for emitted media-carve findings.  Every carved artifact carries
SHA-256 + BLAKE3 lineage back to the parent PCAP exhibit.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RtpPacket(BaseModel):
    """One observed RTP packet within a carved media stream."""

    model_config = ConfigDict(frozen=True)

    sequence: int = Field(ge=0, le=65535, description="RTP sequence number")
    timestamp: int = Field(ge=0, description="RTP timestamp")
    ssrc: int = Field(ge=0, description="Synchronization source identifier")
    payload_type: int = Field(ge=0, le=255, description="RTP payload type")
    marker: bool = Field(default=False, description="RTP marker bit")
    payload: bytes = Field(
        default=b"",
        description="RTP payload bytes (bounded; NAL units referenced by digest)",
    )
    offset: int = Field(
        default=0, ge=0, description="Byte offset of this packet in the capture"
    )


class RtspSession(BaseModel):
    """One observed RTSP control session."""

    model_config = ConfigDict(frozen=True)

    session_id: str = Field(min_length=1, description="RTSP session identifier")
    rtsp_url: str = Field(min_length=1, description="RTSP request URL")
    methods: list[str] = Field(
        default_factory=list, description="RTSP methods observed (DESCRIBE, SETUP, PLAY, …)"
    )
    first_ts: float | None = Field(
        default=None, description="Arrival timestamp (ms) of the first RTSP message"
    )
    last_ts: float | None = Field(
        default=None, description="Arrival timestamp (ms) of the last RTSP message"
    )


class MediaCarveResult(BaseModel):
    """One carved media artifact with cryptographic lineage."""

    model_config = ConfigDict(frozen=True)

    carve_id: str = Field(min_length=1, description="Stable carve identifier")
    codec: str = Field(
        default="unknown",
        description="'h264' | 'h265' | 'unknown'",
    )
    rfc: str = Field(
        default="",
        description="'6184' (H.264 over RTP) | '7798' (H.265 over RTP) | ''",
    )
    nal_units: int = Field(
        default=0, ge=0, description="Number of NAL units carved"
    )
    payload_sha256: str = Field(
        default="",
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 hex digest of the carved payload",
    )
    payload_blake3: str = Field(
        default="",
        description="BLAKE3 hex digest of the carved payload, or "
        '"unavailable: blake3 package not installed (air-gap)"',
    )
    child_exhibit_ref: str | None = Field(
        default=None,
        description="CEIPL child-exhibit reference for the stored carved artifact",
    )


class CarvedMediaExhibitLink(BaseModel):
    """Cryptographic lineage link from a carved media artifact to its parent exhibit.

    Consumed by Rank 09 CSTV to correlate carved-media timestamps with capture
    clock samples; also feeds the unified forensic dossier (Section 65B IEA /
    Section 63 BSA).
    """

    model_config = ConfigDict(frozen=True)

    exhibit_id: str = Field(
        min_length=1, description="Parent evidence exhibit identifier"
    )
    source_pcap_evidence_id: str = Field(
        min_length=1, description="Source PCAP/PCAPNG evidence identifier"
    )
    carve_id: str = Field(min_length=1, description="Source MediaCarveResult carve_id")
    codec: str = Field(default="unknown", description="'h264' | 'h265' | 'unknown'")
    offset: int = Field(default=0, ge=0, description="Byte offset of the carve in the capture")
    size: int = Field(default=0, ge=0, description="Size of the carved artifact in bytes")
    timestamp_range: tuple[float, float] | None = Field(
        default=None,
        description="(start_ms, end_ms) of the carved media's temporal extent",
    )
    sha256: str = Field(
        default="", pattern=r"^[a-f0-9]{64}$", description="SHA-256 hex digest"
    )
    blake3: str = Field(
        default="",
        description="BLAKE3 hex digest, or 'unavailable: blake3 package not "
        "installed (air-gap)'",
    )
