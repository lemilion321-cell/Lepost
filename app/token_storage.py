"""Credential storage shared by API, startup migration, and workers."""
import base64
from cryptography.fernet import Fernet, InvalidToken
from config import TOKEN_ENC_KEY

_cipher = Fernet(TOKEN_ENC_KEY)


def is_encrypted(value: str) -> bool:
    try:
        data = base64.urlsafe_b64decode(value.encode())
        return len(data) >= 73 and data[0] == 128
    except (ValueError, UnicodeError):
        return False


def decrypt_token(value: str) -> str:
    try:
        return _cipher.decrypt(value.encode()).decode()
    except InvalidToken as exc:
        if is_encrypted(value):
            raise ValueError("Token tersimpan gagal didekripsi. Periksa kunci enkripsi server.") from exc
        return value


def encrypt_legacy_token(value: str) -> str:
    # Preserve ciphertext even when the current key cannot decrypt it.
    if is_encrypted(value):
        return value
    return _cipher.encrypt(value.encode()).decode()
