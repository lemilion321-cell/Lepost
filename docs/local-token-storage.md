# Local-only storage for pasted credentials

Adding an account or replacing its token now stores encrypted input in
`accounts.pending_token_enc`, sets `token_quarantined = TRUE`, and reports an
unknown validation status. No Discord request is made by paste/precheck/save.
There is deliberately no API to promote this pending value into the active token.

For replacement, the previous active ciphertext, account metadata, saved messages,
query definitions, and preferences remain stored. The account's running Gateway
is stopped. The quarantined account is unavailable to validation, profile/server/
channel fetching, presence/RPC activation, auto-reply activation, startup profile
backfill, and posting/Gateway workers. Related query definitions are not deleted.
Accounts not modified by this flow retain their existing behavior.

The interface layout is unchanged. Token-input/save messages describe local
storage. Pending accounts are not advertised as valid or as running 24/7.
Old cached frontends are also protected by backend precheck and account guards.

## Additive migration

Startup adds two account columns if missing:

- `pending_token_enc TEXT NOT NULL DEFAULT ''`
- `token_quarantined BOOLEAN NOT NULL DEFAULT FALSE`

Existing account rows keep their previous columns and values. The migration
performs no token conversion, account/query deletion, or external request.
It has an idempotence/preservation test using a legacy SQLite schema. No live
production PostgreSQL migration or real Discord credential has been tested.

Back up the database and encryption configuration before deploying; stop the
service while changing the code/schema. The two extra columns can remain if the
code is rolled back. Older code does not read pending credentials, but may resume
using the previous active credentials, so rollback is not an isolation mechanism.

## Limits

This prevents Lepost from automatically using newly pasted credentials. It does
not repair a credential already revoked by Discord, prove the original revocation
cause, or guarantee a source browser session cannot expire for another reason.
Quarantined accounts cannot perform Discord automation in this implementation.
