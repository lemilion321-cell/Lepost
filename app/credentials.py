"""Fail closed when stored credentials cannot be decrypted."""
from cryptography.fernet import Fernet, InvalidToken
from config import TOKEN_ENC_KEY


class CredentialError(ValueError):
    pass


def decrypt_credential(encrypted: str) -> str:
    try:
        raw = Fernet(TOKEN_ENC_KEY).decrypt(encrypted.encode()).decode()
    except (InvalidToken, AttributeError, TypeError, ValueError):
        raise CredentialError("Kredensial tersimpan tidak dapat didekripsi.") from None
    if not raw.strip():
        raise CredentialError("Kredensial tersimpan kosong.")
    return raw
