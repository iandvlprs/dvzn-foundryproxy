"""HTTPS fake Foundry for the mitmproxy TLS test (docker/docker-compose.tls-test.yml).

Serves tests/helpers/upstream.FakeFoundry on https://origin:8443 with a throwaway
self-signed certificate. mitmproxy sits in front of it with its own CA, like a
corporate TLS-inspecting proxy.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tests.helpers.upstream import FakeFoundry


def self_signed(directory: Path, host: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "origin.pem", directory / "origin.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


if __name__ == "__main__":
    d = Path(tempfile.mkdtemp())
    cert, key = self_signed(d, "origin")
    foundry = FakeFoundry()
    foundry.stream_delay = 0.05
    uvicorn.run(foundry.app, host="0.0.0.0", port=8443, ssl_certfile=str(cert), ssl_keyfile=str(key),
                log_level="warning")
