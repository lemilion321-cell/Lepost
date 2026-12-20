"""Audit stored credential encryption without rewriting unreadable records."""
from app.credentials import CredentialError, decrypt_credential
from app.models import SessionLocal, Account


def re_encrypt_all():
    with SessionLocal() as db:
        readable = unreadable = 0
        try:
            for account in db.query(Account).all():
                try:
                    decrypt_credential(account.token_enc)
                    readable += 1
                except CredentialError:
                    unreadable += 1
            print(f"Kredensial dapat dibaca: {readable}")
            print(f"Kredensial perlu pemeriksaan: {unreadable}")
            print("Data asli dipertahankan. Tidak ada perubahan database.")
        except Exception:
            print("Pemeriksaan kredensial gagal.")


if __name__ == "__main__":
    re_encrypt_all()
