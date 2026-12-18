"""Optional cryptography and digest helpers for extensions.

Uses ``cryptography`` when installed for AES decryption used by some remote
video hosts, and fails with an explicit actionable dependency error if an
extension attempts AES operations without it.
"""

from __future__ import annotations

import base64
import hashlib

try:
    import cryptography
    from cryptography.hazmat.primitives import padding as _crypto_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    CRYPTOGRAPHY_AVAILABLE = True
    CRYPTOGRAPHY_VERSION = str(getattr(cryptography, "__version__", "") or "")
except ImportError:  # pragma: no cover - tested via monkeypatch when installed
    cryptography = None  # type: ignore[assignment]
    _crypto_padding = None  # type: ignore[assignment]
    Cipher = None  # type: ignore[assignment]
    algorithms = None  # type: ignore[assignment]
    modes = None  # type: ignore[assignment]
    CRYPTOGRAPHY_AVAILABLE = False
    CRYPTOGRAPHY_VERSION = ""


class ExtensionDependencyError(RuntimeError):
    """Raised when an extension requires an optional pip dependency that is missing."""

    def __init__(self, package: str, detail: str = "") -> None:
        self.package = package
        self.install_hint = f"pip install {package}"
        msg = detail or (
            f"This extension feature requires '{package}'. "
            f"Install it with: {self.install_hint}"
        )
        super().__init__(msg)


def require_cryptography(feature: str = "AES decryption") -> None:
    """Verify ``cryptography`` is available or raise a user-friendly error."""
    if not CRYPTOGRAPHY_AVAILABLE or Cipher is None:
        raise ExtensionDependencyError(
            "cryptography",
            f"{feature} requires the optional 'cryptography' package. "
            "Install it with: pip install cryptography",
        )


def md5_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.md5(raw).hexdigest()


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def b64_decode(text: str, *, urlsafe: bool = False) -> bytes:
    cleaned = text.strip().replace("-", "+").replace("_", "/") if urlsafe else text.strip()
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned += "=" * pad
    return base64.b64decode(cleaned)


def aes_cbc_decrypt(
    key: bytes,
    iv: bytes,
    ciphertext: bytes,
    *,
    unpad_pkcs7: bool = True,
) -> bytes:
    """Decrypt AES-CBC payload using optional ``cryptography`` package."""
    require_cryptography("AES-CBC decryption")
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    plain = decryptor.update(ciphertext) + decryptor.finalize()
    if unpad_pkcs7 and _crypto_padding is not None:
        unpadder = _crypto_padding.PKCS7(128).unpadder()
        plain = unpadder.update(plain) + unpadder.finalize()
    return plain


def aes_cbc_encrypt(
    key: bytes,
    iv: bytes,
    plaintext: bytes,
    *,
    pad_pkcs7: bool = True,
) -> bytes:
    """Encrypt payload with AES-CBC using optional ``cryptography`` package."""
    require_cryptography("AES-CBC encryption")
    data = plaintext
    if pad_pkcs7 and _crypto_padding is not None:
        padder = _crypto_padding.PKCS7(128).padder()
        data = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    return encryptor.update(data) + encryptor.finalize()


def aes_ctr_decrypt(key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    """Decrypt AES-CTR payload using optional ``cryptography`` package."""
    require_cryptography("AES-CTR decryption")
    cipher = Cipher(algorithms.AES(key), modes.CTR(nonce))
    decryptor = cipher.decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()
