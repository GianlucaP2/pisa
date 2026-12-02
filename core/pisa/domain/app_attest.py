"""Apple App Attest: the proof that a signing key's kind is what the PISA app declared (contract 2.8). Pure:
no
I/O.

The app makes its signing key in the Secure Enclave with an access control (`.userPresence`: `presence`;
`.biometryAny` or `.biometryCurrentSet`: `biometric`), then asks the server for an `attest` challenge naming
that key, its public key and the declared kind. The challenge's text (`client_data`) is the attestation's
client data: the app passes its SHA-256 to `DCAppAttestService.attestKey(_:clientDataHash:)`, so the
declared kind is inside what Apple's attestation signs. Only the PISA app, genuine and on a genuine device,
can produce that attestation, and the app sets the access control it declares.

`verify` follows Apple's "Validating apps that connect to your server" (DeviceCheck), step by step:
1. `x5c` is the credential certificate and its intermediate, chaining to Apple's App Attest root (pinned
   here, `APPLE_ROOT_PEM`), each valid now;
2. `nonce` = SHA-256(authData ‖ clientDataHash) equals the credential certificate's extension
   1.2.840.113635.100.8.2 (a sequence holding one octet string);
3. SHA-256 of the certificate's public key (X9.62 uncompressed point) is the key identifier the app sent;
4. the RP ID hash is SHA-256 of the App ID (`<team id>.<bundle id>`);
5. the counter is 0;
6. the AAGUID is `appattestdevelop` in the development environment, `appattest` and seven zero bytes in
   production;
7. the credential id is the key identifier;
8. when authData carries extensions, `apple_validation_category_01` is an App Store or TestFlight build in
   production (a development-signed build in development);
9. the receipt is there (it is kept with the key; asking Apple for a fraud metric needs a network call the
   server does not make).
The server's challenge nonce is single use (`phone_challenges`), so an attestation is spent once.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

# Apple App Attestation Root CA, from https://www.apple.com/certificateauthority/Apple_App_Attestation_Root_CA.pem
# (Apple PKI, https://www.apple.com/certificateauthority/). SHA-256 fingerprint:
# 1C:B9:82:3B:A2:8B:A6:AD:2D:33:A0:06:94:1D:E2:AE:4F:51:3E:F1:D4:E8:31:B9:F7:E0:FA:7B:62:42:C9:32
APPLE_ROOT_SOURCE = "https://www.apple.com/certificateauthority/Apple_App_Attestation_Root_CA.pem"
APPLE_ROOT_SHA256 = "1cb9823ba28ba6ad2d33a006941de2ae4f513ef1d4e831b9f7e0fa7b6242c932"
APPLE_ROOT_PEM = b"""-----BEGIN CERTIFICATE-----
MIICITCCAaegAwIBAgIQC/O+DvHN0uD7jG5yH2IXmDAKBggqhkjOPQQDAzBSMSYw
JAYDVQQDDB1BcHBsZSBBcHAgQXR0ZXN0YXRpb24gUm9vdCBDQTETMBEGA1UECgwK
QXBwbGUgSW5jLjETMBEGA1UECAwKQ2FsaWZvcm5pYTAeFw0yMDAzMTgxODMyNTNa
Fw00NTAzMTUwMDAwMDBaMFIxJjAkBgNVBAMMHUFwcGxlIEFwcCBBdHRlc3RhdGlv
biBSb290IENBMRMwEQYDVQQKDApBcHBsZSBJbmMuMRMwEQYDVQQIDApDYWxpZm9y
bmlhMHYwEAYHKoZIzj0CAQYFK4EEACIDYgAERTHhmLW07ATaFQIEVwTtT4dyctdh
NbJhFs/Ii2FdCgAHGbpphY3+d8qjuDngIN3WVhQUBHAoMeQ/cLiP1sOUtgjqK9au
Yen1mMEvRq9Sk3Jm5X8U62H+xTD3FE9TgS41o0IwQDAPBgNVHRMBAf8EBTADAQH/
MB0GA1UdDgQWBBSskRBTM72+aEH/pwyp5frq5eWKoTAOBgNVHQ8BAf8EBAMCAQYw
CgYIKoZIzj0EAwMDaAAwZQIwQgFGnByvsiVbpTKwSga0kP0e8EeDS4+sQmTvb7vn
53O5+FRXgeLhpJ06ysC5PrOyAjEAp5U4xDgEgllF7En3VcE3iexZZtKeYnpqtijV
oyFraWVIyd/dganmrduC1bmTBGwD
-----END CERTIFICATE-----
"""
NONCE_OID = x509.ObjectIdentifier("1.2.840.113635.100.8.2")
AAGUID_PRODUCTION = b"appattest" + b"\x00" * 7
AAGUID_DEVELOPMENT = b"appattestdevelop"
FORMAT = "apple-appattest"
CLIENT_DATA_HEADER = "pisa-attest/1"
ATTESTABLE = ("presence", "biometric")  # what an attestation may declare; `device` needs none
# `apple_validation_category_01`: 2 TestFlight, 4 App Store; 3 a development-signed build
CATEGORIES_PRODUCTION = frozenset({2, 4})
CATEGORIES_DEVELOPMENT = frozenset({3})
MAX_ATTESTATION = 16_384  # bytes: an attestation is about 5 KB


class AttestError(ValueError):
    """An attestation that does not hold; `str(err)` is a code word for the logs (never content)."""


@dataclass(frozen=True)
class AttestConfig:
    """What the server checks an attestation against: the App ID (`<team id>.<bundle id>`), the environment
    and the trusted roots (Apple's; a test injects its own)."""

    app_id: str
    development: bool = False
    roots: tuple[x509.Certificate, ...] = ()

    def trusted(self) -> tuple[x509.Certificate, ...]:
        return self.roots or (apple_root(),)


@dataclass(frozen=True)
class Attested:
    key_identifier: bytes
    receipt: bytes
    category: int | None
    bundle_version: str | None


def apple_root() -> x509.Certificate:
    return x509.load_pem_x509_certificate(APPLE_ROOT_PEM)


def client_data(key_id: str, public_key_sha256: str, kind: str, nonce: str, expires_at: str) -> str:
    """The text whose SHA-256 is the attestation's clientDataHash: the key, its declared kind and the
    server's one-time challenge."""
    return "\n".join(
        [
            CLIENT_DATA_HEADER,
            f"key_id={key_id}",
            f"public_key={public_key_sha256}",
            f"kind={kind}",
            f"nonce={nonce}",
            f"expires_at={expires_at}",
        ]
    )


# --- CBOR (RFC 8949), the subset an attestation uses: definite lengths only --------------------------------
def cbor_decode(data: bytes, at: int = 0, depth: int = 0) -> tuple[Any, int]:
    """One CBOR item from `data` at offset `at`: (value, the offset after it). ValueError for anything
    malformed, indefinite, too deep or past the end."""
    if depth > 8 or at >= len(data):
        raise ValueError("cbor")
    first = data[at]
    major, info = first >> 5, first & 0x1F
    at += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if at + size > len(data):
            raise ValueError("cbor")
        arg = int.from_bytes(data[at : at + size], "big")
        at += size
    else:
        raise ValueError("cbor")  # indefinite lengths and reserved values: never in an attestation
    if major == 0:
        return arg, at
    if major == 1:
        return -1 - arg, at
    if major in (2, 3):
        if at + arg > len(data):
            raise ValueError("cbor")
        raw = data[at : at + arg]
        at += arg
        if major == 2:
            return bytes(raw), at
        try:
            return raw.decode("utf-8"), at
        except UnicodeDecodeError:
            raise ValueError("cbor") from None
    if major == 4:
        if arg > 64:
            raise ValueError("cbor")
        items = []
        for _ in range(arg):
            item, at = cbor_decode(data, at, depth + 1)
            items.append(item)
        return items, at
    if major == 5:
        if arg > 64:
            raise ValueError("cbor")
        out: dict[Any, Any] = {}
        for _ in range(arg):
            key, at = cbor_decode(data, at, depth + 1)
            value, at = cbor_decode(data, at, depth + 1)
            if not isinstance(key, str | int) or key in out:
                raise ValueError("cbor")
            out[key] = value
        return out, at
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], at
    raise ValueError("cbor")


# --- DER, the one shape of the nonce extension
# ---------------------------------------------------------------
def _der(data: bytes, at: int, tag: int) -> tuple[bytes, int]:
    if at + 2 > len(data) or data[at] != tag:
        raise ValueError("der")
    length, at = data[at + 1], at + 2
    if length & 0x80:
        size = length & 0x7F
        if size == 0 or size > 2 or at + size > len(data):
            raise ValueError("der")
        length, at = int.from_bytes(data[at : at + size], "big"), at + size
    if at + length > len(data):
        raise ValueError("der")
    return data[at : at + length], at + length


def nonce_of(extension_value: bytes) -> bytes:
    """The octet string inside the extension: SEQUENCE { [1] EXPLICIT OCTET STRING }."""
    seq, end = _der(extension_value, 0, 0x30)
    if end != len(extension_value):
        raise ValueError("der")
    tagged, end = _der(seq, 0, 0xA1)
    if end != len(seq):
        raise ValueError("der")
    octets, end = _der(tagged, 0, 0x04)
    if end != len(tagged):
        raise ValueError("der")
    return octets


def _point(cert: x509.Certificate) -> bytes:
    key = cert.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise AttestError("credential_key")
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _valid_at(cert: x509.Certificate, now: datetime) -> bool:
    return cert.not_valid_before_utc <= now <= cert.not_valid_after_utc


def _chain(x5c: Sequence[bytes], roots: Sequence[x509.Certificate], now: datetime) -> x509.Certificate:
    """The credential certificate, once it chains through its intermediate to one of `roots`, each valid
    now; the intermediate must be a CA."""
    if len(x5c) != 2 or not all(isinstance(c, bytes) for c in x5c):
        raise AttestError("chain")
    try:
        leaf, middle = (x509.load_der_x509_certificate(c) for c in x5c)
    except ValueError:
        raise AttestError("chain") from None
    try:
        basic = middle.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound:
        raise AttestError("chain") from None
    if not basic.ca or not all(_valid_at(c, now) for c in (leaf, middle)):
        raise AttestError("chain")
    try:
        leaf.verify_directly_issued_by(middle)
    except (ValueError, TypeError, InvalidSignature):
        raise AttestError("chain") from None
    for root in roots:
        if not _valid_at(root, now):
            continue
        try:
            middle.verify_directly_issued_by(root)
        except (ValueError, TypeError, InvalidSignature):
            continue
        return leaf
    raise AttestError("chain")


def verify(
    attestation: bytes, key_identifier: bytes, client_data_hash: bytes, config: AttestConfig, now: datetime
) -> Attested:
    """The attestation checked by Apple's steps (the module's docstring); AttestError names the first one
    that fails."""
    if len(attestation) > MAX_ATTESTATION or len(key_identifier) != 32 or len(client_data_hash) != 32:
        raise AttestError("format")
    try:
        doc, end = cbor_decode(attestation)
    except ValueError:
        raise AttestError("format") from None
    if end != len(attestation) or not isinstance(doc, dict) or doc.get("fmt") != FORMAT:
        raise AttestError("format")
    statement, auth = doc.get("attStmt"), doc.get("authData")
    if not isinstance(statement, dict) or not isinstance(auth, bytes) or len(auth) < 55:
        raise AttestError("format")
    x5c, receipt = statement.get("x5c"), statement.get("receipt")
    if not isinstance(x5c, list):
        raise AttestError("format")
    leaf = _chain(x5c, config.trusted(), now)  # 1
    try:
        extension = leaf.extensions.get_extension_for_oid(NONCE_OID).value
        nonce = nonce_of(extension.value if isinstance(extension, x509.UnrecognizedExtension) else b"")
    except (x509.ExtensionNotFound, ValueError):
        raise AttestError("nonce") from None
    if nonce != hashlib.sha256(auth + client_data_hash).digest():  # 2
        raise AttestError("nonce")
    if hashlib.sha256(_point(leaf)).digest() != key_identifier:  # 3
        raise AttestError("key_identifier")
    if auth[:32] != hashlib.sha256(config.app_id.encode()).digest():  # 4
        raise AttestError("rp_id")
    flags = auth[32]
    if int.from_bytes(auth[33:37], "big") != 0:  # 5
        raise AttestError("counter")
    if auth[37:53] != (AAGUID_DEVELOPMENT if config.development else AAGUID_PRODUCTION):  # 6
        raise AttestError("aaguid")
    if not flags & 0x40:  # attested credential data present
        raise AttestError("format")
    size = int.from_bytes(auth[53:55], "big")
    if auth[55 : 55 + size] != key_identifier:  # 7
        raise AttestError("credential_id")
    category, version = _extensions(auth, 55 + size, flags)
    allowed = CATEGORIES_DEVELOPMENT if config.development else CATEGORIES_PRODUCTION
    if category is not None and category not in allowed:  # 8
        raise AttestError("category")
    if not isinstance(receipt, bytes) or not receipt:  # 9
        raise AttestError("receipt")
    return Attested(key_identifier, receipt, category, version)


def _extensions(auth: bytes, at: int, flags: int) -> tuple[int | None, str | None]:
    """The launch category and bundle version from authData's extensions (after the COSE public key), when
    the ED flag says they are there."""
    try:
        _, at = cbor_decode(auth, at)  # the credential's COSE key
        if not flags & 0x80:
            if at != len(auth):
                raise ValueError("trailing")
            return None, None
        ext, at = cbor_decode(auth, at)
    except ValueError:
        raise AttestError("format") from None
    if at != len(auth) or not isinstance(ext, dict):
        raise AttestError("format")
    category, version = ext.get("apple_validation_category_01"), ext.get("apple_bundle_version_01")
    if category is not None and (not isinstance(category, int) or isinstance(category, bool)):
        raise AttestError("category")
    if version is not None and not isinstance(version, str):
        raise AttestError("format")
    return category, version
