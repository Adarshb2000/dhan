"""Mail encryption, format v1. Pure functions: no DB, no FastAPI.

Every primitive here is available in the browser's WebCrypto (PBKDF2, AES-GCM, X25519,
HKDF), so the browser can unwrap the private key and open sealed mail without any library.

* User key pair: X25519. The public key is stored raw (32 bytes); the private key is
  serialised as PKCS#8 DER.
* Wrapping: ``KEK = PBKDF2-HMAC-SHA256(password, salt, iterations, 32)`` and
  ``wrapped = nonce(12) || AES-256-GCM(KEK, nonce, pkcs8, aad=b"paisa-key-v1|" + key_id.bytes)``.
* Sealing: an ephemeral X25519 key agrees a secret with the user's public key,
  ``k = HKDF-SHA256(shared, salt=eph_pub || user_pub, info=b"paisa-mail-v1", 32)`` and
  ``sealed = 0x01 || eph_pub(32) || nonce(12) || AES-256-GCM(k, nonce, plaintext,
  aad=b"paisa-mail-v1|" + message_id.bytes + b"|" + part_name)``.
* Passkey wrapping (Phase 24.2), made and opened only in the browser (frontend/src/crypto/mailCrypto.js defines it).
  The authenticator's WebAuthn PRF extension is asked for ``prf = PRF(eval.first = b"paisa-passkey-prf-v1")``, 32
  bytes, the same input for every passkey (the output is already unique to the credential, and the browser does not
  know which discoverable credential will answer before it does). Then
  ``KEK = HKDF-SHA256(prf, salt=passkey.prf_salt, info=b"paisa-passkey-mail-v1", 32)`` and
  ``mail_key_wrapped = nonce(12) || AES-256-GCM(KEK, nonce, pkcs8, aad=b"paisa-passkey-key-v1|" + key_id.bytes)``,
  stored on the passkey row with ``mail_key_id``. The server only stores and returns those bytes: it never sees the
  PRF output, the KEK or the private key. A wrap whose ``mail_key_id`` is not the user's current key id is stale (an
  admin reset made a new key) and is cleared, never used.

Plaintext keys, passwords and mail contents must never be logged or put in exceptions.
"""

import os
import uuid
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

KDF_ITERATIONS = 600_000
SALT_LEN = 16
NONCE_LEN = 12
KEY_AAD_PREFIX = b"paisa-key-v1|"
MAIL_INFO = b"paisa-mail-v1"
SEAL_VERSION = b"\x01"
PART_META = b"meta"
PART_RAW = b"raw"


class WrongKeyPassword(Exception):
    """The password does not open the wrapped private key."""


class SealedMailError(Exception):
    """A sealed part is malformed, tampered with, or sealed to a different key."""


@dataclass(frozen=True)
class KeyBundle:
    key_id: uuid.UUID
    public_key: bytes  # raw X25519, 32 bytes
    wrapped: bytes  # nonce(12) || AES-GCM ciphertext of the PKCS#8 private key
    salt: bytes
    iterations: int


def _kek(password: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password.encode("utf-8"))


def _pkcs8(priv: X25519PrivateKey) -> bytes:
    return priv.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _raw_public(pub: X25519PublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _wrap(pkcs8: bytes, password: str, key_id: uuid.UUID, salt: bytes, iterations: int) -> bytes:
    nonce = os.urandom(NONCE_LEN)
    return nonce + AESGCM(_kek(password, salt, iterations)).encrypt(nonce, pkcs8, KEY_AAD_PREFIX + key_id.bytes)


def generate_user_key(password: str, iterations: int | None = None) -> KeyBundle:
    """A fresh key pair wrapped by ``password``. ``iterations`` defaults to KDF_ITERATIONS."""
    iterations = iterations or KDF_ITERATIONS
    priv = X25519PrivateKey.generate()
    key_id = uuid.uuid4()
    salt = os.urandom(SALT_LEN)
    return KeyBundle(
        key_id=key_id,
        public_key=_raw_public(priv.public_key()),
        wrapped=_wrap(_pkcs8(priv), password, key_id, salt, iterations),
        salt=salt,
        iterations=iterations,
    )


def _unwrap_pkcs8(bundle: KeyBundle, password: str) -> bytes:
    if len(bundle.wrapped) <= NONCE_LEN:
        raise WrongKeyPassword()
    nonce, ciphertext = bundle.wrapped[:NONCE_LEN], bundle.wrapped[NONCE_LEN:]
    try:
        return AESGCM(_kek(password, bundle.salt, bundle.iterations)).decrypt(
            nonce, ciphertext, KEY_AAD_PREFIX + bundle.key_id.bytes
        )
    except InvalidTag:
        raise WrongKeyPassword() from None


def unwrap_private_key(bundle: KeyBundle, password: str) -> X25519PrivateKey:
    pkcs8 = _unwrap_pkcs8(bundle, password)
    try:
        key = serialization.load_der_private_key(pkcs8, password=None)
    except ValueError:
        raise WrongKeyPassword() from None
    if not isinstance(key, X25519PrivateKey):
        raise WrongKeyPassword()
    return key


def rewrap(bundle: KeyBundle, old_password: str, new_password: str) -> KeyBundle:
    """Wrap the same private key under a new password. Same key_id and public key, fresh salt and nonce."""
    pkcs8 = _unwrap_pkcs8(bundle, old_password)
    salt = os.urandom(SALT_LEN)
    iterations = bundle.iterations
    return KeyBundle(
        key_id=bundle.key_id,
        public_key=bundle.public_key,
        wrapped=_wrap(pkcs8, new_password, bundle.key_id, salt, iterations),
        salt=salt,
        iterations=iterations,
    )


def _message_key(shared: bytes, eph_pub: bytes, user_pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + user_pub, info=MAIL_INFO).derive(shared)


def _mail_aad(message_id: uuid.UUID, part_name: bytes) -> bytes:
    return MAIL_INFO + b"|" + message_id.bytes + b"|" + part_name


def seal(user_pub: bytes, message_id: uuid.UUID, part_name: bytes, plaintext: bytes) -> bytes:
    """Encrypt one message part to the user's public key. Anyone can seal; only the key holder can open."""
    eph = X25519PrivateKey.generate()
    eph_pub = _raw_public(eph.public_key())
    shared = eph.exchange(X25519PublicKey.from_public_bytes(user_pub))
    nonce = os.urandom(NONCE_LEN)
    key = _message_key(shared, eph_pub, user_pub)
    return SEAL_VERSION + eph_pub + nonce + AESGCM(key).encrypt(nonce, plaintext, _mail_aad(message_id, part_name))


def open_sealed(priv: X25519PrivateKey, message_id: uuid.UUID, part_name: bytes, sealed: bytes) -> bytes:
    """Reference implementation of opening (the browser does this in production)."""
    if len(sealed) < 1 + 32 + NONCE_LEN + 16 or sealed[:1] != SEAL_VERSION:
        raise SealedMailError("malformed sealed part")
    eph_pub = sealed[1:33]
    nonce = sealed[33 : 33 + NONCE_LEN]
    ciphertext = sealed[33 + NONCE_LEN :]
    user_pub = _raw_public(priv.public_key())
    try:
        shared = priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
        key = _message_key(shared, eph_pub, user_pub)
        return AESGCM(key).decrypt(nonce, ciphertext, _mail_aad(message_id, part_name))
    except (InvalidTag, ValueError):
        raise SealedMailError("cannot open sealed part") from None
