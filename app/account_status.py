"""Persist authentication observations from existing requests, without probing Discord."""
from app.discord_client import is_credential_rejection
from app.models import Account


def record_auth_observation(db, account_id, encrypted, result, checked_at, *, authenticated=False):
    if is_credential_rejection(result):
        valid = False
    elif (isinstance(result, dict)
          and result.get('error') == 'AUTH_UNCONFIRMED'
          and result.get('http_status') == 401):
        # A failed authentication request cannot leave a historical success green.
        # Unconfirmed evidence is unknown, rather than proof of an invalid token.
        valid = None
    elif authenticated and (
        isinstance(result, list)
        or (isinstance(result, dict) and 'error' not in result and result.get('id'))
    ):
        # Callers opt in only after an existing authenticated operation succeeded.
        valid = True
    else:
        return False
    query = db.query(Account).filter(
        Account.id == account_id, Account.token_enc == encrypted,
        Account.deleted_at.is_(None),
        (Account.token_checked_at.is_(None)) | (Account.token_checked_at <= checked_at),
    )
    if valid is None:
        # Ambiguous failures must not undo a confirmed rejection either.
        query = query.filter(Account.token_valid.is_not(False))
    changed = query.update({Account.token_valid: valid, Account.token_checked_at: checked_at},
                           synchronize_session=False)
    db.commit()
    return bool(changed)
