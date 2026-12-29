# Account Switching (换号器)

> Status: **framework + first adapters landed**. See the table at the bottom for
> per-platform coverage.

## Why

AI Switch already had an *accounts* store (`core/accounts.py`): it could
**import** OAuth logins (Claude Code, Codex, Gemini, Grok), run browser OAuth,
and query official quotas. What it could **not** do was the thing people
actually want — *switch* which account a local tool is logged in as.

Everything under `backends/` writes **API keys** into tool configs. Accounts are
a different axis: they are *login identities*, and putting one into a tool means
writing the tool's own credential store (a Keychain item, `auth.json`, or a VS
Code `state.vscdb`).

Account records are stored under the dedicated `accounts` key in the local
SQLite `app_state` store. The former `~/.ai-switch/accounts.json` is a legacy
import source, not the current primary store. This is a logical separation from
vendor/API-Key records in the application document, not a separate database or
encryption boundary; protect the SQLite database as sensitive credential data.

This feature adds that missing half.

## Architecture

```
core/account_adapters/
  __init__.py     registry: providers() / get() / norm() / switch() / read_active()
  base.py         OS paths, atomic JSON writes + backups, StateVscdb, Keychain
  claude.py       ~/.claude/.credentials.json  |  macOS Keychain
  codex.py        ~/.codex/auth.json
  gemini.py       ~/.gemini/oauth_creds.json
  grok.py         ~/.grok/auth.json
  …               one module per supported tool
```

The registry **auto-discovers** every module in the package, so adding a tool is
"drop in a file" — there is no central list to keep in sync. `core/accounts.py`
sources `PROVIDERS` / `PROVIDER_LABELS` from the registry, and the UI builds its
type tabs and provider dropdowns from the same source.

### The adapter contract

```python
class AccountAdapter:
    provider: str                 # canonical id, e.g. "kiro"
    label: str                    # display name
    aliases: tuple[str, ...]      # "claude-code", "anthropic", ...
    supports_import / _switch / _oauth / _quota: bool

    def credential_path(self) -> Path | None   # primary on-disk location
    def detect(self) -> bool                   # tool present on this machine?
    def read(self) -> dict | None              # parse the *current* login
    def switch(self, account) -> dict          # write an account in (换号)
```

Rules the adapters follow:

- **Probes never raise.** `detect()` / `read()` return `False` / `None` on any
  problem, so one broken tool can never take down the accounts page.
- **`switch()` raises `SwitchError`** with a human-readable reason so the API can
  return a useful 400.
- **Never destroy data.** Every write goes through `atomic_write_json` or
  `StateVscdb.write`, both of which drop a `.ai-switch.bak` copy first.

### API

| Method | Path | Purpose |
|---|---|---|
| `GET`  | `/api/accounts` | List accounts; `providers[]` now carries `supports_switch` / `installed` / `credential_path` |
| `GET`  | `/api/accounts/pool?provider=codex` | Secret-free ordered eligibility and quota-pool diagnostics |
| `GET`  | `/api/accounts/pool/plan?provider=codex&current_account_id=...` | Read-only selection plan; never refreshes, switches, or dispatches |
| `POST` | `/api/accounts/pool/rotation-plan` | Read-only cooldown/rotation preview from caller-supplied or explicitly selected SQLite history |
| `POST` | `/api/accounts/<id>/activate` | **Switch** this account into its tool |
| `POST` | `/api/accounts/detect` | Probe tools for their *current* login (explicit action) |

`activate` is a mutation, so read-only mode blocks it (403) like every other
write. That is intentional: it edits files outside AI Switch.

### UI

The Accounts page gains a **切换 (Switch to)** button per row, a **检测本机登录**
button, and type tabs rendered from the registry. Switching asks for
confirmation, reports the target path, and never happens on page load.

## Safety notes

- **Backups.** First write to a file/DB leaves `<name>.ai-switch.bak`.
- **Running apps.** Writing a `state.vscdb` while the IDE is running can be
  overwritten by the IDE or lose the write; prefer switching while the tool is
  closed. (The SQLite writes use a 5 s timeout and an upsert, so they do not
  hang or duplicate rows.)
- **macOS Keychain.** Claude Code keeps its credential in the login Keychain
  (`Claude Code-credentials`). Reading it can show an access prompt, which is
  why the bulk `detect` only probes tools that are actually installed.
- **Keychain fallback.** If a Keychain write fails, `switch` raises instead of
  silently leaving the on-disk copy out of sync.

## Rotation: manual now, optional auto later

Two distinct things, deliberately kept separate:

1. **Manual switch (shipped).** The user picks an account and clicks *Switch to*.
   Predictable, one explicit action, no surprises.
2. **Auto-rotation (planned, default OFF).** When an account hits its quota,
   move to the next one. This is what tools like
   [`jlcodes99/cockpit-tools`](https://github.com/jlcodes99/cockpit-tools) and
   [`decolua/9router`](https://github.com/decolua/9router) do.

Design constraints for (2) when it lands:

- Opt-in per provider, **default off**, with a clear warning.
- Driven by the quota snapshots we already collect (`core/account_quota.py`) and
  the notification engine (`core/notify.py`) so a switch is observable.
- A cool-down and a "max switches per hour" cap, so a broken quota reading
  cannot cause a switch storm.
- Never rotate silently in a way that hides *why* a tool changed identity.

### Pool eligibility groundwork

`core/account_pool.py` provides a conservative, secret-free account-pool view.
`GET /api/accounts` includes `pool`, and `GET /api/accounts/pool?provider=codex`
returns ordered account eligibility. An account is blocked only for an explicit
supported quota window with no remaining capacity, or an expired access token
without a refresh token. Unsupported, missing, and errored quota data remains
eligible because unknown quota is not zero. Concurrent refresh requests for the
same account are single-flight and share one result; a later sequential manual
refresh is not served from a stale result cache.

OAuth access-token refresh is single-flight per account within the current
process. Concurrent callers share one refresh and its persisted result (or the
same safe failure); a later call rechecks expiry. A short SQLite
`account_refresh_leases` row now also coordinates refresh across processes. Its
key is a one-way opaque provider/account digest, and it stores only a random
owner and expiry. `BEGIN IMMEDIATE` serializes claim/renew/reclaim/release; an
active request renews its lease while waiting on the bounded token endpoint, and
an expired lease can be reclaimed after a crashed or paused process. A waiter
re-reads the account and returns the fresh persisted result instead of
submitting another refresh. If lease storage is unavailable or the wait
deadline expires, refresh fails closed rather than making an uncoordinated
provider request. Refresh writes use an atomic KV compare-and-swap on the stored
account state and verify the same unexpired lease in that transaction, so a
stale or displaced owner cannot commit its token response or failure diagnostic.
This fencing does not cancel an already in-flight HTTP request if its process is
paused long enough for another owner to take over; it prevents the old response
from being committed. Concurrent account edits remain subject to the existing
account-store write semantics.
Failures are stored as bounded diagnostics without raw token-endpoint bodies,
and token requests do not follow redirects. This coordination does not imply
gateway dispatch readiness.

The lease is refresh coordination only. It does not persist account rotation
history, authorize automatic switching, attach OAuth credentials to gateway
members, or establish any provider's OAuth audience/terms.

The loopback callback accepts only the registered path and an unambiguous,
bounded result. It requires the matching, unexpired pending `state`, claimed
once before code exchange. Invalid or replayed state cannot exchange a code;
callback HTML escapes its message. These checks do not attach OAuth credentials
to gateway API-key members.

Each pool row includes the quota status/source, last sync time, eligibility
reason, recovery time, and short redacted refresh diagnostics. The snapshot also
returns a `reasons` count so a future scheduler can explain why candidates were
selected or skipped without exposing OAuth credentials or raw response bodies.

`GET /api/accounts/pool/plan` requires an explicit `provider` and builds on that
snapshot for future gateway adapters; omitting it fails closed rather than
mixing identities from different providers. It retains an eligible
`current_account_id`; otherwise it selects the
best eligible account and reports `switch_reason`, candidates, and blocked rows.
The response is explicitly marked `dispatch_ready: false`: it is a local
recommendation only and does not refresh OAuth tokens, write tool credentials,
attach credentials to API-key gateway members, or call an upstream provider.

`POST /api/accounts/pool/rotation-plan` previews a policy using the supplied
`provider`, optional `current_account_id`, and caller-provided history of
completed changes (`switch_history`, up to 10,000 `{provider, at,
from_account_id, to_account_id}` records). Options are `enabled` (default
`false`), `cooldown_seconds` (default 300, range 0–604800), and
`max_switches_per_hour` (default 3, range 0–100). Only matching-provider
history affects the decision. `retry_after_seconds` waits for both the
cooldown and rolling hourly limit to clear; a zero hourly limit has no timed
retry.

`history_source` defaults to `caller`, preserving the supplied-history
simulation and its response. To preview from SQLite instead, set
`"history_source": "persisted"` and omit `switch_history`. The response echoes
the persisted source and includes the usual policy counts, not ledger entries.
An unavailable store, future-dated history, or more than 10,000 retained
records for the provider returns HTTP 503 (`rotation_history_unavailable`),
never a preview based on assumed empty history.

`switch_allowed` describes the preview only and `dispatch_ready` is always
`false`. Both plan endpoints work in read-only mode and read legacy accounts
without migrating them. They do not record switches, refresh tokens, edit
credentials, or send provider requests. A candidate must be eligible and match
the requested provider.

The `account_rotation_history` table stores only a server-generated event UUID,
canonical provider, completion time, and the distinct local account record IDs.
It reads the last seven days and prunes older rows on writes. An identical
retry in that window is deduplicated across processes; an event UUID reused
with different details is rejected. The internal writer has **no runtime
caller yet**: manual activation, quota refresh, and simulation do not populate
it, and there is no write API. An empty ledger is expected until a trusted
executor is wired. Before enabling any execution, an executor must atomically
check policy and reserve its scope across processes, verify the actual outcome,
and reconcile ambiguous outcomes without blindly retrying. A preview does not
reserve anything, and the OAuth refresh lease cannot serve as a rotation lock.

**Recovery contract for a future executor (not implemented):**

| Last durable evidence | Required recovery |
| --- | --- |
| Preview only | Re-read trusted policy, eligibility, current account and completed history inside a transaction; reserve the canonical provider scope with a stable operation UUID before starting a change. A competing worker must see the reservation. |
| Reserved, provably never started | A new owner may take over after fencing the old owner. Commit the move to `started` under the current ownership token **before** invoking any external action. |
| Started, outcome unknown | Keep the scope blocked even after lease expiry. Reconcile using authoritative evidence for this operation; a timeout or an empty history is not proof of failure. If the provider cannot confirm the outcome, require manual resolution. |
| Confirmed no change | Release the reservation without adding a completed event. |
| Confirmed change, acknowledgement lost | Retry **only the local ledger write**, with the same UUID, completion time and account IDs. Finalizing the reservation and recording completion must be atomic before another worker can reserve the scope. Outside the retention window, stop for reconciliation. |

`tests/test_account_rotation_history.py` exercises the local ledger boundary:
a process exit immediately before SQLite commit leaves no event; an exit after
commit leaves one. Replaying the identical confirmed event in either case
leaves exactly one row. This evidence does not establish the outcome of an
external action.

`POST /api/accounts/pool/request-preflight` diagnoses OAuth request metadata
without loading the account store. It requires `provider` and `protocol`
(`openai_chat`, `openai_responses`, `anthropic_messages`, or `gemini_generate`).
Optional fields are `credential_kind`, `endpoint`, `audience`, `scopes` (a list),
`header_policy` (`bearer`, `caller_passthrough`, or `provider_specific`), and
`refresh_method` (`client_managed`, `oauth_token_endpoint`, `workload_identity`,
or `none`). The endpoint, if supplied, must be an HTTPS URL without userinfo,
query parameters, or a fragment. These checks validate metadata syntax only.

Default credential kinds are `codex_login`, `claude_subscription`, `gemini_cli`,
and `grok_sso`. Explicit `claude_platform` and `gemini_api` kinds describe
separate future integrations; selecting one does not establish provenance or
convert a stored CLI login into an API credential. Existing credential kinds
report an unverified or restricted contract; the independent API kinds report
`separate_integration_required`.

The response reports contract status, a blocking reason, and `missing` or
`unverified` checks. Supplied metadata never becomes verified merely because it
is well formed. No executable adapter is registered, and `dispatch_ready` is
always `false`. Tokens, arbitrary headers, verification flags, and unknown
fields are rejected with HTTP 400; private metadata values are not echoed.
The endpoint uses the existing management authentication and works in read-only
mode. It performs no account reads/migration, refresh, switch, persistence, or
upstream request. Actual credential audience, application registration,
billing identity, and provider-specific request behavior still need independent
verification before an adapter can be implemented.

When multiple supported windows are exhausted, `next_reset_at` is exposed only
if every exhausted window has a trustworthy reset time. Otherwise recovery time
stays unknown, so the UI and future scheduler cannot imply a false recovery
deadline. Recovery uses the **last** reset among blocking windows: an earlier
reset cannot clear a second exhausted window. At the reset boundary, the old
remaining value (positive or zero) becomes unknown until a fresh snapshot.
Blocked rows sort by recovery, not by unused quota in other windows.

The Accounts table uses the same normalized `eligibility.windows` as the
selection plan. A missing or unrecognized snapshot status cannot supply a
balance. With no valid remaining percentage, the pool reports `quota_unknown`
unless a more specific error or blocking reason applies. Unknown quota alone
does not block an account. A positive balance below 0.01% displays as `<0.01%`.

`pool.recheck_after_ms` is the delay until the **first** known balance changes
window, or `null` if no such reset is known. While the Accounts page is open it
uses that delay to read `GET /api/accounts` again. This re-evaluates stored
data only. It never runs the quota probe, activates an account or dispatches a
gateway request. The estimated recovery time is shown in the browser's local
time zone and remains distinct from this earlier recheck.

This does not yet attach OAuth credentials to gateway API-key members or perform
automatic account rotation. Those steps remain provider-specific until each
tool's official request-authentication contract is verified.
Regression coverage in `tests/test_gateway.py` verifies that stored Codex,
Claude, and Gemini login records do not become gateway members: dispatch fails
without an explicit downstream API-Key route and uses only the explicitly
authorized API-Key member when one is present. The test also rejects account
pool reads from the gateway path and checks that synthetic OAuth tokens do not
enter member data or request traces. This is a code-separation test, not evidence
that any provider OAuth credential is authorized for gateway dispatch.

The official-contract research for Codex/ChatGPT, Claude, and Gemini is recorded
in [OAuth account credentials and gateway request contracts](account-oauth-gateway-contracts.md).
In particular, client-side gateway credential forwarding is not equivalent to
rotating stored login credentials as an upstream account pool; Gemini CLI OAuth
and Claude subscription OAuth have explicit documented restrictions on
third-party use. The repository's existing Claude browser-login/import and
token-persistence paths need a separate policy-scope review before further
expansion; they were not changed during the contract research.

> Note on terms of service: managing several accounts you own is normal;
> **rotating accounts specifically to work around a provider's per-account
> quota** is prohibited by most providers' ToS. That is why auto-rotation is
> opt-in and off by default.

### Relationship to 9router

[9router](https://github.com/decolua/9router) is a *local router*: it points
every CLI at `localhost:20128/v1`, then does quota tracking, OAuth token
refresh, per-provider multi-account round-robin and subscription → cheap → free
fallback. That is the same niche as our `core/downstream.py` relay, plus
rotation. When auto-rotation lands it should reuse our existing downstream
routing rather than re-implement a second gateway.

## Platform coverage

Credential locations were derived from the tools' own on-disk formats and
cross-checked against `cockpit-tools` — see
[docs/account-platform-credentials.md](account-platform-credentials.md) for the
full per-platform spec (exact paths, SQL keys, OAuth endpoints, quota URLs).

### Shipped — no extra dependency

| Platform | Credential store | Import | Switch |
|---|---|---|---|
| Claude Code | macOS Keychain `Claude Code-credentials` / `~/.claude/.credentials.json` | ✅ | ✅ |
| Codex / ChatGPT | `~/.codex/auth.json` (`tokens`) | ✅ | ✅ |
| Gemini CLI | `~/.gemini/oauth_creds.json` | ✅ | ✅ |
| Grok CLI | `~/.grok/auth.json` (OIDC registry) | ✅ | ✅ |
| Kiro | `~/.aws/sso/cache/kiro-auth-token.json` + `…/Kiro/…/kiro.kiroagent/profile.json` | ✅ | ✅ |
| Cursor | `…/Cursor/User/globalStorage/state.vscdb` — **plain-text** `cursorAuth/*` keys | ✅ | ✅ |
| Antigravity IDE | Keychain `service=gemini, account=antigravity` + `~/.gemini/jetski-standalone-oauth-token` | ✅ | ✅ |
| Zed | macOS Keychain internet-password `https://zed.dev` | ✅ | ✅ |

### Remaining — needs a crypto layer

These store their login **encrypted**, so switching them requires reproducing
the host app's encryption. That is a real dependency decision, not a small
patch:

| Platform | Credential store | Encryption |
|---|---|---|
| Windsurf | `…/Windsurf/User/globalStorage/state.vscdb` | VS Code `secret://` → Electron `safeStorage` |
| GitHub Copilot | VS Code `state.vscdb` | VS Code `secret://` → `safeStorage` |
| Qoder | `…/Qoder/User/globalStorage/state.vscdb` | `secret://aicoding.auth.*` → `safeStorage` |
| CodeBuddy / CN | `…/CodeBuddy[ CN]/User/globalStorage/state.vscdb` | `secret://…planning-genie.new.accessToken` → `safeStorage` |
| Trae / SOLO / CN / SOLO CN | `…/<name>/User/globalStorage/storage.json` | `byte_crypto_encrypt_v1` ("icube cipher") |
| ZCode | `~/.zcode/v2/credentials.json` | AES-256-GCM (`enc:v1:` values) |

The Electron scheme is Chromium's `os_crypt`:

- **macOS** — Keychain password for `<App> Safe Storage`, then
  PBKDF2-HMAC-SHA1(1 iteration, salt `saltysalt`) → AES-128-CBC, `v10` prefix.
- **Windows** — `os_crypt.encrypted_key` in `Local State` → DPAPI → AES-256-GCM.
- **Linux** — Secret Service (`v11` + AES-128-CBC) or the fixed `v10` key.

Planned approach: one `os_crypt.py` module that uses the `cryptography` package
**when it is installed**, and makes those adapters report
"crypto layer unavailable" instead of failing obscurely when it is not. That
keeps AI Switch installable without the dependency while still reaching parity
for users who want it.
