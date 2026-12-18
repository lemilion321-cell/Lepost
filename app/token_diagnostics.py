"""Token-flow metadata only. Never log credentials, payloads, or response bodies."""
import hashlib
import hmac
import json
import logging
import secrets

_log = logging.getLogger('autopost.token_flow')
_process_key = secrets.token_bytes(32)
_ORIGINS = {'unspecified', 'account_precheck', 'account_add', 'account_replace',
            'account_validate', 'account_profile', 'account_presence', 'gateway'}


def token_reference(token):
    return hmac.new(_process_key, token.strip().encode(), hashlib.sha256).hexdigest()[:16]


def route_name(path):
    if path in {'/users/@me', '/users/@me/settings', '/gateway'}:
        return path
    if path.startswith('/channels/'):
        if path.endswith('/messages'):
            return '/channels/:id/messages'
        if path.endswith('/typing'):
            return '/channels/:id/typing'
    return 'other'


def trace_token(token, event, *, origin='unspecified', account_id=None,
                source=None, status=None, request_id=None, path=None,
                stored_match=None, stored_reference=None):
    # Diagnostics must never prevent an operation or leak an exception's details.
    try:
        record = {
            'event': event if event in {'begin', 'response', 'saved', 'gateway_ready', 'gateway_closed'} else 'other',
            'token_ref': token_reference(token),
            'origin': origin if origin in _ORIGINS else 'unspecified',
        }
        if isinstance(account_id, int):
            record['account_id'] = account_id
        if source in {'discord', 'cache', 'network', 'storage'}:
            record['source'] = source
        if isinstance(status, int) or status == 'NETWORK':
            record['status'] = status
        if request_id and len(request_id) == 12 and all(c in '0123456789abcdef' for c in request_id):
            record['request_id'] = request_id
        if path is not None:
            record['route'] = route_name(path)
        if isinstance(stored_match, bool):
            record['stored_match'] = stored_match
        if stored_reference and len(stored_reference) == 16 and all(c in '0123456789abcdef' for c in stored_reference):
            record['stored_ref'] = stored_reference
        _log.info('TOKEN_FLOW %s', json.dumps(record, separators=(',', ':')))
    except Exception:
        pass
