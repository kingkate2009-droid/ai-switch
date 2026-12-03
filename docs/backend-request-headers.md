# Backend request-header templates

Reviewed 2026-11-16 using web search, GitHub code search (`gh search code`),
official documentation, and upstream source snippets. The catalog and source
links live in `core/backend_headers.py` and are exposed in the engine detail UI.

## Behavior

Every registered backend has an editable template, including uninstalled engines
and engines for which no fixed headers could be verified. Templates are stored
in AI Switch's backend configuration as `request_headers`. Saving an empty object
intentionally removes all entries; it does not restore defaults.

Open an engine's details → **Header template** to edit/add/delete pairs or restore
the built-in template. Restoration updates the form; save to persist it.

In a vendor's header editor, choose **Import from backend engine**, select an
engine and inspect the preview. Import merges the saved template into the form.
Header-name matching is case-insensitive. Existing values win unless overwrite
is selected. Save the vendor to activate the imported headers through the existing
vendor-header handling (model discovery, probes, upstream proxy and OpenCode
configuration export). Imported values are copies, not live references.

These templates are managed by AI Switch for reuse at vendor level. Saving a
template does not rewrite an external engine's runtime configuration. Engine
native defaults remain controlled by that engine/SDK; configuration support and
header precedence differ among engines.

## Research coverage

| Engine | Verified scope / findings |
| --- | --- |
| Codex CLI | Official source: `originator: codex_cli_rs`; User-Agent includes build, host and terminal. Organization/project headers are environment dependent. |
| Claude Code | Official gateway docs: `anthropic-version`, dynamic beta/session/agent headers. Upstream issue capture: `x-app: cli`, versioned User-Agent and SDK headers. |
| OpenCode | Official source: `opencode/<channel>/<version>/<client>` User-Agent plus OpenRouter attribution (`HTTP-Referer`, `X-Title`). Template uses `ai-switch` as the integration channel; session IDs remain runtime references. |
| OpenClaw | Official source: OpenRouter attribution (`HTTP-Referer`, `X-OpenRouter-Title`, categories); Requesty has a different title header. |
| Cline | Official SDK source and upstream issue: app attribution on selected paths; task/client metadata depends on integration. |
| Continue | Merged upstream PR #11857: OpenRouter referer/title; custom request headers take precedence. |
| Hermes Agent | Official provider source: referer/title attribution and versioned HermesAgent User-Agent. |
| QwenCode | Official source: versioned QwenCode User-Agent on OpenAI paths; Anthropic proxy identity differs. |
| Kimi Code | Official source: KimiCLI User-Agent on Kimi paths; custom headers passed to other SDK providers. |
| Aider | Official source sets LiteLLM OpenRouter attribution (`HTTP-Referer: https://aider.chat`, `X-Title: Aider`); no universal static inference header list established. |
| Goose | Secondary source reports `agent-session-id`; no verified static template. |
| GitHub Copilot CLI | Public repo lacks request-builder source; third-party capture documents integration/User-Agent/session headers for Copilot API, not a universal BYOK contract. |
| ZCode | Official source: CLI referer/title; version, release channel, locale, timezone and platform are runtime dependent. |
| Cursor CLI | Third-party reverse engineering lists Cursor Connect API headers. Not treated as an OpenAI-compatible default. |
| Antigravity | Official repository issue #514 describes endpoint/header configuration limitations; no verified static template. |
| Devin CLI | Web search and public documentation did not establish a reusable static inference-header list. |
| Grok CLI | Public repository/code search did not establish client-specific static headers. |
| WorkBuddy | Community protocol descriptions found; no verified official reusable header list. |
| TRAE Work | Community descriptions differ by product/region; no universal static template established. |

The catalog is not a complete packet capture of every release. Defaults are
limited to values with evidence. Versioned client headers use the installed
binary version when available, otherwise an explicitly labeled reviewed release
version. Codex's terminal suffix identifies AI Switch. Credential headers,
request/session IDs, SDK metadata and beta lists remain references requiring
actual context. Adding a reference prompts for a real value; blank values cannot
be saved or imported. All template values are literal HTTP header strings.

Legacy empty template values are resolved from known defaults when available,
otherwise excluded. Valid custom values and intentionally empty templates are
preserved. API failures are displayed as failures rather than successful saves.
