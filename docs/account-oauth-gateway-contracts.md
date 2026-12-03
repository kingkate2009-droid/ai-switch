# OAuth account credentials and gateway request contracts

> Research checked 2026-11-19 against the official documentation linked below.
> This records documented product boundaries, not legal advice or live-provider
> verification. It does not authorize using credentials outside their stated
> purpose.

## Decision summary

| Account credential | What official docs establish | GW-09 decision |
|---|---|---|
| Codex / ChatGPT sign-in | Codex can connect to a gateway. For direct OpenAI inference, the gateway docs recommend forwarding the authenticated caller's `Authorization` and `ChatGPT-Account-ID` unchanged. Codex also has a distinct native OAuth flow for authenticating the client to an organization's gateway. | Do not treat stored Codex login tokens as generic OpenAI API keys or automatically select them from the account pool. Caller-token forwarding and gateway OAuth are separate paths; the docs do not specify using this project's imported account tokens as a rotating upstream credential pool. |
| Claude Code / claude.ai subscription OAuth | Claude Code documents gateway routing and forwarding the user's `Authorization` plus OAuth capability header. Anthropic's legal/compliance page says subscription OAuth is for ordinary use of native Anthropic applications and prohibits third-party developers from offering Claude.ai login in their apps or routing requests through Free/Pro/Max/Ultra credentials on users' behalf; it also says developers may not collect, store, or intermediate Claude.ai credentials or session tokens. | Do not use Claude Code subscription OAuth accounts for this gateway or account-pool dispatch. Review the scope of the existing account import/browser-login feature against the current Anthropic terms before further expanding it. |
| Claude Platform OAuth | A separate beta OAuth product exists for a customer to link a Claude Platform organization to an app for user-directed API usage. It uses PAR + PKCE and `private_key_jwt` backed by registered workload identity; inference is associated with the app's operator service account/workspace and has explicit customer billing rules. | This is not Claude Code subscription OAuth and is not interchangeable with the existing `claude.ai` token flow. A separately registered/approved app and its operator identity, customer connection, billing and token contracts would be prerequisites for a distinct adapter. No adapter is enabled by this research. |
| Gemini CLI Google-account OAuth | Gemini CLI's official terms say accessing the Gemini Code Assist service through third-party software/tools/services using Gemini CLI OAuth (including an OpenClaw example) violates applicable terms/policies. | Do not relay or rotate Gemini CLI OAuth credentials through this gateway. |
| Gemini API OAuth | The Gemini API has a separate OAuth quickstart for a developer's own Google Cloud project/client, enabled Generative Language API, appropriate OAuth scopes, and bearer-authenticated Gemini API requests. The guide calls its setup simplified/testing and directs production users to choose credentials under Google Cloud auth guidance. | Potential separate first-party API OAuth adapter, using a properly configured project/client and production-reviewed scopes. Do not reuse Gemini CLI OAuth credentials or infer their scopes/audience from the Gemini API quickstart. |

## Platform notes and sources

### Codex / ChatGPT

- [Connect to a gateway](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway.md)
  separates gateway authentication from ChatGPT sign-in. When the deployment
  forwards the user's credential to OpenAI, it says to preserve `Authorization`
  and, when available, `ChatGPT-Account-ID`; when the gateway uses its own
  inference-provider credential, the user's ChatGPT token must not be sent
  upstream.
- [Gateway compatibility](https://learn.chatgpt.com/docs/enterprise/gateway-compatibility.md)
  describes client/developer authentication separately from the gateway's
  upstream provider identity and calls for renewal and revocation testing.
- [Authentication](https://learn.chatgpt.com/docs/auth.md) describes
  `~/.codex/auth.json` as a sensitive local login cache and says Codex access
  tokens are for trusted non-interactive Codex local workflows; for general
  OpenAI API calls it directs developers to Platform API keys.

These documents establish supported Codex-to-gateway configurations. They do
not establish that an independently stored/selected account token may be used
as a generic API credential, nor do they define this project's pool rotation,
refresh persistence, or multi-process coordination contract.

The distinction is important for this repository's current implementation:

- The browser login in `core/account_oauth.py` uses a Codex/ChatGPT login flow,
  while `core/account_import.py` accepts the CLI `auth.json` token bundle.
- The official [Codex access-token guide](https://learn.chatgpt.com/docs/enterprise/access-tokens.md)
  says those workspace access tokens are for trusted non-interactive Codex CLI
  and app-server workflows; general OpenAI API calls require Platform API keys.
- The official [Codex CI/CD guide](https://learn.chatgpt.com/docs/auth/ci-cd-auth.md)
  says refresh should be performed by running Codex and persisting its updated
  `auth.json`; it does not support independently calling the refresh endpoint.

Therefore the authenticated-caller forwarding path described in the gateway
guide must not be generalized into server-side selection of separately
imported credentials. The documented credential audience and refresh lifecycle
do not establish that pool use.

### Claude

- [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance.md)
  states the subscription OAuth restrictions summarized above, including that
  developers may not collect, store, or intermediate Claude.ai credentials or
  session tokens.
- [Other LLM gateways](https://code.claude.com/docs/en/llm-gateway.md) documents
  technical routing behavior, including forwarding a claude.ai login's
  `Authorization` and OAuth capability header. This technical forwarding
  guidance does not override the narrower credential-use restrictions or
  establish permission for a third-party account pool to select stored
  subscription tokens.
- [Claude Platform OAuth overview](https://platform.claude.com/docs/en/manage-claude/oauth-apps/overview.md)
  and [OAuth reference](https://platform.claude.com/docs/en/manage-claude/oauth-apps/oauth-reference.md)
  specify a distinct beta flow. Linked billing requires app setup, workload
  identity client assertions, an operator service account, customer/user
  profiles, and connection-scoped token handling. The OAuth reference also
  documents rotating refresh tokens and a narrow retry window, which requires
  provider-specific persistence and concurrency handling.

### Gemini

- [Gemini CLI terms and privacy](https://geminicli.com/docs/resources/tos-privacy.md)
  explicitly distinguishes Google-account sign-in to Gemini Code Assist from
  Gemini Developer API and Vertex AI API keys, and states the third-party
  tooling restriction for Gemini CLI OAuth.
- [Gemini CLI authentication](https://geminicli.com/docs/get-started/authentication.md)
  lists Google-account sign-in, Gemini API keys, and Vertex AI authentication
  as distinct choices with different project, quota, pricing, and terms
  implications.
- [Gemini API OAuth quickstart](https://ai.google.dev/gemini-api/docs/oauth.md)
  documents a separate Google Cloud OAuth client and API authorization path.
  It identifies itself as simplified testing setup and refers production
  deployments to Google Cloud's credential-selection guidance.

The CLI's cached `oauth_creds.json` is therefore not an approved substitute for
credentials created for an independently configured Gemini API OAuth client.

## Existing Claude subscription-token paths: review required

The current repository contains Claude Code / claude.ai credential handling,
not just a future gateway adapter:

- `core/account_oauth.py` offers browser login against `claude.ai`, exchanges
  and refreshes tokens, and stores the returned OAuth credentials.
- `core/account_import.py` parses Claude Code's `claudeAiOauth` credential
  format and accepts raw Claude OAuth token strings.
- `app.py` exposes account import and OAuth-login endpoints; the account store
  persists credentials separately from API-key vendor records.
- `core/account_quota.py` uses stored Claude credentials to call the OAuth
  usage endpoint. Manual activation can also write credentials into the local
  Claude Code credential store.

Anthropic's current legal/compliance wording explicitly prohibits third-party
developers from collecting, storing, or intermediating Claude.ai credentials
or session tokens. That wording creates a material policy concern for the
browser-login and import/persistence paths above, even though those paths do not
currently dispatch gateway inference. This note is not a legal determination
about this self-hosted tool or an existing user's local credential management;
the precise applicability should be confirmed with Anthropic or qualified
counsel. Until that is resolved, do not expand Claude subscription-token
collection, refresh, quota access, or gateway use. The research turn did not
disable or delete existing records or features.

## Implementation gate

Before a provider-specific OAuth request adapter is implemented, its contract
must identify the allowed credential product, token audience/scopes, exact
request endpoint and headers, refresh/revocation behavior, billing/attribution,
credential storage, and safe retry semantics from the provider's current
official documentation. For Gemini CLI OAuth and Claude subscription OAuth,
the documented restriction is a blocker for account-pool gateway dispatch.
Until each gate is met, OAuth accounts remain separate from API-Key gateway
members and all account-selection/rotation plans remain read-only with
`dispatch_ready=false`.

`core/account_request.py` and
`POST /api/accounts/pool/request-preflight` now expose these unresolved
boundaries as metadata-only diagnostics. They contain no executable adapters
and do not load stored accounts. Caller-supplied endpoint, audience, scopes,
header policy, and refresh method remain unverified even when their syntax is
valid. Independent API credential-kind labels cannot enable dispatch or prove
credential provenance. See [account switching](account-switching.md) for the
input fields and read-only API behavior.

OAuth refresh reliability is separate from gateway eligibility. The account
store coordinates refreshes across processes with a short-lived SQLite lease
whose key is an opaque provider/account digest and whose row contains no token.
A live request renews its lease; persistence checks credential state and the
same unexpired lease atomically. A waiter re-reads the account after the owner
commits. A displaced/expired owner cannot commit a late token response, though
an already in-flight HTTP request cannot be cancelled by lease expiry. This is
local refresh coordination only; it does not authorize using the resulting
login token as a gateway upstream credential.
