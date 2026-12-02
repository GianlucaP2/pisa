"""A stand-in for Apple's App Attest in tests: our own root CA (injected in place of Apple's), an
intermediate,
and a credential certificate carrying the nonce extension, with authData and the CBOR attestation object built
as Apple's documentation describes them. Synthetic keys only, made per run; never a real device's."""

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pisa.domain import app_attest

APP_ID = "EXAMPLETEAM.com.example.pisa"  # the suite's PISA_APNS_TEAM_ID and PISA_APNS_TOPIC


def cbor(value: Any) -> bytes:
    """The CBOR subset an attestation uses (definite lengths, canonical enough for a test)."""

    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError(n)

    if isinstance(value, bool):
        return bytes([0xF5 if value else 0xF4])
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return head(3, len(raw)) + raw
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(
    subject: str,
    issuer: str,
    public: Any,
    signer: Any,
    *,
    ca: bool,
    now: datetime,
    extra: tuple[Any, ...] = (),
) -> x509.Certificate:
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=3650))  # the suite's clocks are fixed, years apart
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    for ext in extra:
        builder = builder.add_extension(ext, critical=False)
    return builder.sign(signer, hashes.SHA256())


@dataclass
class FakeApple:
    """Our root and intermediate in Apple's place."""

    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    root_key: Any = field(default_factory=lambda: ec.generate_private_key(ec.SECP384R1()))
    middle_key: Any = field(default_factory=lambda: ec.generate_private_key(ec.SECP384R1()))

    def __post_init__(self) -> None:
        self.root = _cert("Example Attestation Root", "Example Attestation Root", self.root_key.public_key(),
                          self.root_key, ca=True, now=self.now)  # fmt: skip
        self.middle = _cert("Example Attestation CA 1", "Example Attestation Root",
                            self.middle_key.public_key(), self.root_key, ca=True, now=self.now)  # fmt: skip

    def config(self, app_id: str = APP_ID, development: bool = False) -> app_attest.AttestConfig:
        return app_attest.AttestConfig(app_id, development=development, roots=(self.root,))

    def attest(
        self,
        client_data: str,
        *,
        app_id: str = APP_ID,
        counter: int = 0,
        aaguid: bytes = app_attest.AAGUID_PRODUCTION,
        category: int | None = 4,
        receipt: bytes = b"synthetic-receipt",
        nonce: bytes | None = None,
        key_identifier: bytes | None = None,
        middle: x509.Certificate | None = None,
    ) -> tuple[str, str]:
        """(attestation, key identifier), both base64: App Attest's answer over `client_data` (the server's
        `attest` challenge text). Each keyword breaks one of Apple's checks for a negative test."""
        credential = ec.generate_private_key(ec.SECP256R1())
        point = credential.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        key_id = hashlib.sha256(point).digest()
        cred_id = key_identifier or key_id
        cose = cbor({1: 2, 3: -7, -1: 1, -2: point[1:33], -3: point[33:]})
        flags = 0x40 | (0x80 if category is not None else 0)
        auth = (
            hashlib.sha256(app_id.encode()).digest() + bytes([flags]) + counter.to_bytes(4, "big") + aaguid
            + len(cred_id).to_bytes(2, "big") + cred_id + cose
        )  # fmt: skip
        if category is not None:
            auth += cbor({"apple_validation_category_01": category, "apple_bundle_version_01": "74"})
        client_data_hash = hashlib.sha256(client_data.encode()).digest()
        value = nonce if nonce is not None else hashlib.sha256(auth + client_data_hash).digest()
        der = b"\x30\x24\xa1\x22\x04\x20" + value
        leaf = _cert(
            "synthetic credential", "Example Attestation CA 1", credential.public_key(), self.middle_key,
            ca=False, now=self.now,
            extra=(x509.UnrecognizedExtension(app_attest.NONCE_OID, der),),
        )  # fmt: skip
        chain = [leaf.public_bytes(serialization.Encoding.DER),
                 (middle or self.middle).public_bytes(serialization.Encoding.DER)]  # fmt: skip
        doc = {"fmt": "apple-appattest", "attStmt": {"x5c": chain, "receipt": receipt}, "authData": auth}
        return base64.b64encode(cbor(doc)).decode(), base64.b64encode(key_id).decode()
