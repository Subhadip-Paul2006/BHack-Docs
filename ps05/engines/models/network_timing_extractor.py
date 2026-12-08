"""Pydantic schemas for TCP TSval / RTCP NTP-RTP timing extraction (ONTF Rank 08).

Pure data contracts — clock-sample collection and drift computation live in the
engine; these models are the schema gate for emitted timing findings.  The
:class:`NetworkClockSampleSeries` is the Rank 09 CSTV handoff artifact.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class TcpTsvalSample(BaseModel):
    """One TCP timestamp-option (Kind 8) sample observed in the capture."""

    model_config = ConfigDict(frozen=True)

    tsval: int = Field(ge=0, description="TCP TSval (timestamp value)")
    tsecr: int = Field(ge=0, description="TCP TSecr (timestamp echo reply)")
    arrival_ms: float = Field(
        description="Packet arrival timestamp (ms) within the capture window"
    )
    packet_offset: int = Field(
        default=0, ge=0, description="Byte offset of the packet in the capture"
    )
    src: tuple[str, int] = Field(
        description="(source IP, source port) of the TCP segment"
    )
    dst: tuple[str, int] = Field(
        description="(destination IP, destination port) of the TCP segment"
    )


class RtcpNtpSample(BaseModel):
    """One RTCP sender/receiver-report NTP/RTP timestamp pair."""

    model_config = ConfigDict(frozen=True)

    ntp_timestamp_ms: float = Field(
        description="NTP timestamp (ms) from the RTCP report"
    )
    rtp_timestamp: int = Field(ge=0, description="RTP timestamp from the report")
    ssrc: int = Field(ge=0, description="Synchronization source identifier")
    packet_offset: int = Field(
        default=0, ge=0, description="Byte offset of the RTCP packet in the capture"
    )


class NetworkClockSampleSeries(BaseModel):
    """Accumulated clock-sample series for Rank 09 CSTV clock-drift regression.

    ``feeds_cst_v=True`` signals the series is ready for CSTV ingestion.
    ``benign_offset=True`` when residual variance σ²_Δt < (100 ms)², indicating
    the observed offset is a benign constant clock offset rather than drift.
    """

    model_config = ConfigDict(frozen=True)

    series_id: str = Field(min_length=1, description="Stable series identifier")
    tsval_samples: list[TcpTsvalSample] = Field(
        default_factory=list, description="TCP TSval/TSecr clock samples"
    )
    ntp_samples: list[RtcpNtpSample] = Field(
        default_factory=list, description="RTCP NTP/RTP timestamp samples"
    )
    delta_t_const_ms: float | None = Field(
        default=None,
        description="Constant skew Δt_const (ms) via NCC over [−500 ms, +500 ms]",
    )
    residual_variance_ms2: float | None = Field(
        default=None,
        description="Residual variance σ²_Δt (ms²) after removing Δt_const",
    )
    benign_offset: bool = Field(
        default=False,
        description="True iff σ²_Δt < (100 ms)² (benign constant offset)",
    )
    feeds_cst_v: bool = Field(
        default=False,
        description="True when the series is ready for Rank 09 CSTV ingestion",
    )


class ClockDriftAnalysis(BaseModel):
    """Interpreted clock-drift outcome for one capture."""

    model_config = ConfigDict(frozen=True)

    constant_skew_ms_per_s: float = Field(
        default=0.0, description="Estimated constant clock skew (ms per second)"
    )
    residual_std_ms: float = Field(
        default=0.0, description="Residual standard deviation (ms)"
    )
    verdict: str = Field(
        default="indeterminate",
        description="'benign_offset' | 'clock_drift' | 'indeterminate'",
    )
