"""Throwaway test PKI: root CA -> intermediate CA -> server leaf, like a corporate interception chain."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Example Corp"), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _cert(subject, issuer, pub, signer, *, ca: bool, days: int = 365, sans: list[str] | None = None, issuer_cert=None,
          bc_critical: bool = True):
    now = dt.datetime.now(dt.timezone.utc)
    b = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=bc_critical)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
    )
    if issuer_cert is not None:
        b = b.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_cert.public_key()), critical=False
        )
    if ca:
        b = b.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )
    else:
        import ipaddress

        names: list[x509.GeneralName] = []
        for s in sans or []:
            try:
                names.append(x509.IPAddress(ipaddress.ip_address(s)))
            except ValueError:
                names.append(x509.DNSName(s))
        b = b.add_extension(x509.SubjectAlternativeName(names), critical=False)
        b = b.add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return b.sign(signer, hashes.SHA256())


def pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


@dataclass
class Pki:
    dir: Path
    root_pem: Path
    inter_pem: Path
    leaf_pem: Path
    leaf_key: Path
    chain_pem: Path  # leaf + intermediate (no root), as servers usually send
    root_cn: str
    inter_cn: str


def make_pki(directory: Path, hosts: list[str] | None = None, root_cn: str = "Example Corp Root CA", inter_days: int = 365,
             ca_bc_critical: bool = True) -> Pki:
    """``ca_bc_critical=False`` makes CAs like many corporate ones: Basic Constraints not marked critical."""
    directory.mkdir(parents=True, exist_ok=True)
    rk, ik, lk = _key(), _key(), _key()
    root = _cert(_name(root_cn), _name(root_cn), rk.public_key(), rk, ca=True, bc_critical=ca_bc_critical)
    inter_cn = "Example Corp Issuing CA"
    inter = _cert(_name(inter_cn), root.subject, ik.public_key(), rk, ca=True, days=inter_days, issuer_cert=root,
                  bc_critical=ca_bc_critical)
    leaf = _cert(
        _name("localhost"), inter.subject, lk.public_key(), ik, ca=False, sans=hosts or ["localhost", "127.0.0.1"], issuer_cert=inter
    )
    paths = {
        "root": directory / "root.pem",
        "inter": directory / "inter.pem",
        "leaf": directory / "leaf.pem",
        "key": directory / "leaf.key",
        "chain": directory / "chain.pem",
    }
    paths["root"].write_bytes(pem(root))
    paths["inter"].write_bytes(pem(inter))
    paths["leaf"].write_bytes(pem(leaf))
    paths["chain"].write_bytes(pem(leaf) + pem(inter))
    paths["key"].write_bytes(
        lk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return Pki(directory, paths["root"], paths["inter"], paths["leaf"], paths["key"], paths["chain"], root_cn, inter_cn)
