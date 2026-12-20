"""Token-flow metadata only. Never log credentials, payloads, or response bodies."""
import hashlib
import hmac
import json
import logging
import secrets
import time
import os
from contextlib import contextmanager
from contextvars import ContextVar

_log = logging.getLogger('autopost.token_flow')
_http_log = logging.getLogger('autopost.http_trace')
_process_key = secrets.token_bytes(32)
_trace_context = ContextVar('lepost_token_trace', default=('unspecified', None))
_ORIGINS = {'unspecified', 'account_precheck', 'account_add', 'account_replace',
            'account_validate', 'account_profile', 'account_presence', 'gateway'}


@contextmanager
def trace_scope(origin, account_id=None):
    marker = _trace_context.set((origin if origin in _ORIGINS else 'unspecified',
                                 account_id if isinstance(account_id, int) else None))
    try:
        yield
    finally:
        _trace_context.reset(marker)


def trace_context():
    return _trace_context.get()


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
            'event': event if event in {'begin', 'response', 'saved', 'quarantined', 'gateway_ready', 'gateway_closed'} else 'other',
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


def trace_http(token, event, *, source, method, path, request_id,
               origin, account_id, proxy_used, attempt, started_at, status=None):
    """Record metadata only; no headers, bodies, raw URLs or exception text."""
    try:
        if event not in {'begin', 'response', 'denied', 'cancelled', 'exception'}:
            return
        record = {
            'event': event,
            'token_ref': token_reference(token),
            'pid': os.getpid(),
            'origin': origin if origin in _ORIGINS else 'unspecified',
            'method': method if method in {'GET', 'POST', 'PATCH', 'PUT', 'DELETE'} else 'other',
            'route': route_name(path),
            'source': source if source in {'upstream', 'cache', 'client'} else 'other',
            'transport': 'proxy' if proxy_used else 'direct',
            'elapsed_ms': max(0, round((time.monotonic() - started_at) * 1000)),
        }
        if isinstance(account_id, int):
            record['account_id'] = account_id
        if isinstance(status, int):
            record['status'] = status
        if isinstance(attempt, int):
            record['attempt'] = attempt
        if (isinstance(request_id, str) and len(request_id) == 12
                and all(c in '0123456789abcdef' for c in request_id)):
            record['request_id'] = request_id
        _http_log.info('HTTP_TRACE %s', json.dumps(record, separators=(',', ':')))
    except Exception:
        # A diagnostic failure must not change the request result.
        pass
