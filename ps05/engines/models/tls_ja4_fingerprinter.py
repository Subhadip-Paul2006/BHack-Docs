"""Pydantic schemas for JA3 / JA4 / JA4S TLS fingerprinting (ONTF Rank 08).

Pure data contracts — hash computation lives in the engine; these models are the
schema gate for emitted fingerprint findings.  All fields are derived
deterministically from ClientHello/ServerHello bytes; no network name resolution
is performed (offline cipher-suite / extension lookup tables only).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class TlsClientHello(BaseModel):
    """Raw ClientHello fingerprint inputs, extracted from TLS handshake bytes."""

    model_config = ConfigDict(frozen=True)

    ja3_raw: str = Field(
        default="",
        description="JA3 canonical string: "
        "version,cipher_suites,extensions,elliptic_curves,elliptic_curve_point_formats",
    )
    ja4_fields: dict[str, str] = Field(
        default_factory=dict,
        description="JA4 field map: tls_version, tls_acknowledged, certificate_authority, "
        "signature_algorithms, key_share, padding",
    )
    ja4s_fields: dict[str, str] = Field(
        default_factory=dict,
        description="JA4S (server-hello) field map, when a ServerHello is present",
    )
    cipher_suites: list[int] = Field(
        default_factory=list, description="Offered TLS cipher-suite IDs"
    )
    extensions: list[int] = Field(
        default_factory=list, description="Offered TLS extension IDs"
    )
    sni: str | None = Field(
        default=None, description="Server Name Indication hostname, if present"
    )
    tls_version: str | None = Field(
        default=None, description="TLS version string (e.g. '1.2', '1.3')"
    )


class TlsFingerprint(BaseModel):
    """Computed JA3 / JA4 / JA4S fingerprint for one TLS endpoint observation."""

    model_config = ConfigDict(frozen=True)

    fingerprint_id: str = Field(min_length=1, description="Stable fingerprint identifier")
    ja3_hash: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{32}$",
        description="MD5 of the JA3 canonical string (32-hex), or None when absent",
    )
    ja4_hash: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 of the JA4 string (64-hex), or None when absent",
    )
    ja4s_hash: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 of the JA4S string (64-hex), or None when absent",
    )
    algorithm: str = Field(
        default="ja3_ja4_ja4s_v1",
        description="Fingerprint algorithm provenance (frozen for lineage)",
    )
    confidence: float | None = Field(
        default=None, ge=0.0, le=1.0, description="Extraction confidence, if estimable"
    )
    source_offset: int = Field(
        default=0, ge=0, description="Byte offset of the ClientHello in the capture"
    )


class TlsFingerprintResult(BaseModel):
    """Aggregate result of the TLS-fingerprinting dimension of a dissection pass."""

    model_config = ConfigDict(frozen=True)

    fingerprints: list[TlsFingerprint] = Field(
        default_factory=list, description="Computed TLS fingerprints"
    )
    client_hellos: list[TlsClientHello] = Field(
        default_factory=list, description="ClientHello inputs observed in this pass"
    )
