<p align="center">
  <a href="README-zh_CN.md">简体中文</a> ·
  <a href="README-zh_TW.md">繁體中文</a> ·
  <a href="README.md">English</a>
</p>

<h1 align="center">AI Switch</h1>
<p align="center"><a href="https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml"><img src="https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="CI (main)"></a></p>
<p align="center"><strong>Your local control center for AI keys, coding tools and model routing.</strong></p>
<p align="center">
  <a href="https://github.com/kingkate2009-droid/ai-switch/releases"><img alt="release" src="https://img.shields.io/github/v/release/kingkate2009-droid/ai-switch"></a>
  <a href="LICENSE"><img alt="license" src="https://img.shields.io/badge/license-Apache%202.0-blue.svg"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-blue">
</p>

Manage vendor credentials once, preview configuration changes, and connect compatible installed tools directly or through a scoped local gateway. Try models in the built-in chat, inspect observable sessions and background jobs, and distinguish reported usage costs from estimates.

**Local-first, not a hosted key service.** Application state stays on your machine. Probes, generation, quota checks, configured notifications and browser check-in can contact external services; use them deliberately.

[Quick start](#quick-start) · [Features](#features) · [Supported tools](#supported-tools) · [Screenshots](#screenshots) · [Security](#security-and-data) · [Docs](#documentation)

## What's new in v2.6.0

- **Cherry Studio and Cindy provider import:** official user-confirmed deep links; Cindy also supports complete JSON exports. No private client database writes or automatic sync.
- **Smart gateway:** model groups and independent client model IDs, priority/round-robin/sticky routing, pre-output fallback, protocol conversion and redacted request traces.
- **Chat and media:** searchable targets, streaming text, attachments and local document extraction, Markdown/tool-call cards, sandboxed HTML/SVG previews, history export/restore and recoverable video-task references.
- **Monitoring center:** backend inventory, browser-chat lifecycle, supported native OpenCode/Codex sessions, external Agent heartbeats and cooperative commands.
- **Usage and pricing:** incremental Codex usage import, editable model-price catalog, reported/estimated/unknown cost sources and explicit unpriced-cache totals.
- **Browser check-in:** Chrome extension reusing your existing profile, serial batches, per-day history, timezone-aware rollover, bounded waits and persisted click guards.

See the [release notes](docs/release-notes-2.6.0.md) for upgrade advice and verification boundaries.

## Quick start

### Download a desktop package

Get the matching archive from [Releases](https://github.com/kingkate2009-droid/ai-switch/releases), extract it, and launch `ai-switch`, `start.sh` or `start.bat`. Open **http://127.0.0.1:8787**.

| Platform | Package |
| --- | --- |
| Windows x64 | `ai-switch-<version>-windows-amd64.zip` |
| macOS Apple Silicon | `ai-switch-<version>-macos-arm64.tar.gz` |
| Linux x64 | `ai-switch-<version>-linux-amd64.tar.gz` |

Current automated builds target these three platforms. For macOS Intel, use the source installation or build locally; do not assume every release includes an Intel binary. Browser check-in requires the separately loaded [Chrome extension](browser-extension/README.md).

### Run from source

Use **Python 3.11+**; no frontend build is required.

```bash
git clone https://github.com/kingkate2009-droid/ai-switch.git
cd ai-switch
python3 -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python run.py
```

Optional local tools: **Poppler** (`pdfinfo`, `pdftotext`) for PDF extraction and **FFmpeg** (`ffprobe`) for video inspection. On macOS: `brew install poppler ffmpeg`; on Debian/Ubuntu: install `poppler-utils ffmpeg`. These executables are not bundled in the desktop binary.

### Docker

```bash
git clone https://github.com/kingkate2009-droid/ai-switch.git
cd ai-switch
docker compose up -d --build
docker compose logs
```

Compose publishes only `127.0.0.1:8787`. The container listens on `0.0.0.0`, so startup prints an access token; enter it on the login screen. The image includes Poppler and FFmpeg. Containers cannot automatically discover host-installed tools or reuse the host browser profile; the default OpenClaw mount is read-only, not a writable sync target.

### npm / npx launcher

```bash
npx github:kingkate2009-droid/ai-switch
# Or install the launcher from GitHub:
npm install -g github:kingkate2009-droid/ai-switch
ai-switch
```

The launcher still needs a compatible Python environment and application dependencies. This release does not imply publication to the npm registry.

### First useful workflow

1. Add a vendor and API key, or use batch import.
2. Select a model and run a health check. **Probes may consume provider quota.**
3. Open **Backends**, review installation status and the sync preview, then confirm the write.
4. Choose the model in your tool or in **Chat** and send a test only when you are ready for a real request.

For Cherry Studio/Cindy, choose **Import provider** in backend details instead of Sync. Review the credential-export warning, then confirm separately in the client. [Step-by-step guide](docs/quickstart.md).

## Features

### Keys, models and safe configuration

- Multiple vendors and keys, provider presets and custom endpoints, tags, search, batch import/undo and archive/restore.
- Per-model Chat Completions, Responses, Anthropic Messages and Gemini endpoint evidence; explicit protocol settings constrain sync rather than silently converting it.
- Scheduled health monitoring with per-key opt-out. A skipped probe is not proof of model capability.
- [Scheduled image generation](docs/scheduled-tasks.md): named tasks, supplier/key/model selection, one-time/daily/interval schedules, server output directory picker and run history. Disabled by default; enabling or running requires cost confirmation.
- Automatic model inventory refresh, or a manual per-key model list for APIs without a discovery endpoint. Failed discovery retains the previous inventory; a successful empty list clears it.
- Per-key display aliases preserve upstream model IDs. Backend header templates can be imported into vendor headers with explicit overwrite behavior.
- Sync previews, installed-tool checks and ownership-aware merging where supported. Adapter behavior varies: review the [backend matrix](docs/backends.md) before enabling writes.

### Smart downstream gateway

Create a downstream key with an explicit allowed model scope, then build groups from eligible vendor/key/model members. A group's client model ID can differ from its management name; requests use the member's real upstream ID.

- Priority, round-robin and explicit-session routing; cooldowns, Retry-After, attempt limits and a shared request deadline.
- Chat Completions, Responses, Messages and Gemini entry points, with capability-aware cross-protocol conversion and explicit rejection of unsupported fields.
- Failover before client output; no blind replay after output begins. Cross-protocol streams are buffered and reconstructed, not equivalent to native token streaming.
- Recent redacted traces show actual routes, attempts, errors, usage and available cost estimates. Additional budget, metrics and routing policies are described in the gateway guide.
- Supported tool adapters offer direct/gateway mode, credential-free previews and local restoration journals. Tool coverage and required metadata differ.

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer YOUR_DOWNSTREAM_KEY' \
  -H 'Content-Type: application/json' \
  -d '{"model":"YOUR_GROUP_MODEL_ID","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

This example sends a real request when used with configured credentials. Read [gateway setup, protocol limits and tool coverage](docs/smart-gateway.md).

### Chat, attachments and prompt library

- Streaming conversations with verified direct keys or eligible gateway groups; searchable vendor/key/model selectors and actual route attribution.
- Text/code/image attachments and bounded local PDF/DOCX/XLSX text extraction. Extracted content is sent with the message; this is not offline model inference or OCR.
- Capability-filtered image/video generation, audio input, transcription and speech paths. Provider support must be verified separately.
- Markdown, separate tool-call cards and isolated HTML/SVG artifact previews. The web chat **does not execute model-requested tools**.
- Browser-local history, manual export/restore, HTML/DOCX/PDF exports and original video-task lookup without creating a replacement task. Stopping local polling does not cancel provider billing.
- A source-attributed prompt/quality library and **78 pinned upstream Skills**, including complete licensed packages. Installation is explicit; downloaded scripts are not executed by the web UI.

[Chat behavior and limits](docs/chat.md) · [Skill sources and licensing](docs/original-skill-library.md).

### Monitoring center

See registered backend engines, observable background jobs, browser-chat lifecycle and supported local coding-client sessions. Vendor/key labels and status history appear in a filterable hierarchy without returning credential values.

Native session collection currently targets **OpenCode and Codex**. Other engines show adapter status or unavailable session collection—not fabricated sessions. OpenCode instruction dispatch requires a compatible active local API; accepted is not completed. External Agents can report heartbeats and poll cooperative commands; AI Switch does not forcibly terminate arbitrary processes.

[Monitoring API and collection boundaries](docs/monitoring-center.md).

### Usage, cost and diagnostics

- Import available local OpenClaw, OpenCode and Codex usage with deduplication; compare calls, tokens, models, vendors and engines over a date range.
- Separate provider-reported cost, local estimates and historical unknown sources. **Unpriced cached tokens remain explicit; an estimated subtotal is not a bill.**
- Edit per-model input/output prices with source metadata and JSON import/export. Reference rates, currency conversion and tier limitations affect estimates.
- Deterministic quality diagnostics: Community (8 graded tasks), Quick (12) and Standard (44), with progress, cancellation and per-case evidence. These consume quota and are not an official leaderboard benchmark.
- Optional budget/key/sync notifications via Feishu, Slack or generic webhooks; diagnostics and local audit logs for troubleshooting. Review exports before sharing.

[Quality methodology](docs/model-quality.md) · [Storage reliability](docs/sqlite-storage.md).

### Browser check-in

Load `browser-extension/` as an unpacked extension at `chrome://extensions`, refresh AI Switch in Chrome, then use the extension popup to approve configured check-in sites. Chrome requires an explicit user permission grant.

The extension opens task tabs in the same window/profile, reusing your existing login. It handles supported visible announcement/check-in controls, persists click guards, recognizes explicit already-checked-in states, and waits for manual login/CAPTCHA handling rather than bypassing it. Serial batch items have a five-minute deadline; status and failure reasons are saved by day using Asia/Shanghai dates.

Only task-owned tabs are eligible for cleanup. Cancellation/timeout does not undo a submitted claim. Vendor/Key-level tracking is **not** a multi-login username/password account manager. Real-site behavior depends on the site and your installed extension version; local DOM tests do not establish universal site compatibility.

[Extension installation and behavior](browser-extension/README.md).

### Login accounts

Login identities are separate from API keys. Supported adapters can import local credentials, query supported quotas and explicitly activate an account in a tool's credential store. Platform support, encryption and backup behavior vary.

Pool eligibility, selection and rotation **previews** are available, but automatic OAuth-account gateway dispatch and automatic rotation are not enabled. A well-formed credential is not proof it is authorized for third-party gateway use. Respect provider terms and review [account support](docs/account-switching.md) and [OAuth contract boundaries](docs/account-oauth-gateway-contracts.md).

## Supported tools

The registry includes tools with different capabilities; registration does not mean every protocol, platform, native session collector or sync mode is supported.

| Integration | Tools / behavior |
| --- | --- |
| Core coding tools | OpenClaw, OpenCode, Codex CLI, Claude Code |
| CLI / IDE configuration adapters | Aider, Cline, Continue, Hermes, Qwen Code, Kimi Code, Goose, Grok CLI/Build, Copilot CLI, WorkBuddy Code CLI |
| Additional model catalogs | Pi CLI, Oh My Pi, Factory Droid, Kilo CLI, Charm Crush |
| Product-specific / limited adapters | TRAE Work, Antigravity, Cursor CLI, Devin, ZCode, DeepSeek Harness, DeepSeek TUI; see individual restrictions |
| Manual desktop import | Cherry Studio and Cindy; skipped by automatic Sync |

**Cherry Studio:** official `providers/api-keys` v1 import, one compatible protocol at a time; custom-header keys are excluded because this format cannot preserve those headers.

**Cindy:** official `provider/import` v1, compatible endpoints, selected model IDs/aliases and custom headers; complete JSON fallback for payloads exceeding deep-link limits.

Both export **plaintext credentials** (Base64 is not encryption) after explicit confirmation. They do not prove OS scheme registration or final import on a real client. [Desktop import details](docs/desktop-client-imports.md) · [Full backend matrix](docs/backends.md).

## Screenshots

These are earlier-version UI examples from an isolated demo with **fictional data**, not evidence of current real-provider or desktop-client acceptance. Newer features and layouts may differ.

<p align="center"><img src="docs/screenshots/01-dashboard.png" alt="Demo dashboard" width="820"></p>
<p align="center">
  <img src="docs/screenshots/02-vendors.png" alt="Demo vendors and keys" width="390">
  <img src="docs/screenshots/03-backends.png" alt="Demo backend configuration" width="390">
</p>
<p align="center">
  <img src="docs/screenshots/06-routes.png" alt="Earlier downstream routing UI" width="390">
  <img src="docs/screenshots/08-stats.png" alt="Demo usage statistics" width="390">
</p>

## Security and data

- The default bind is **127.0.0.1:8787**. A routable bind requires a management token by default; a token explicitly saved in Settings also applies on loopback.
- The management token and downstream gateway keys have different purposes. Do not expose the management UI to untrusted users. Use a protected network and HTTPS termination for remote access.
- Primary configuration and KV state are in **`~/.ai-switch/ai-switch.db`**; protect the entire `~/.ai-switch/` directory, backups and client configurations as sensitive. Legacy JSON state may be migrated; back up before upgrading.
- Optional at-rest encryption does not protect exported plaintext or credentials written into client-native configuration files. Chat histories/backups and desktop import links can contain private material.
- **Known open security limitation:** the legacy provider-probe session disables TLS certificate verification ([issue #11](https://github.com/kingkate2009-droid/ai-switch/issues/11)). This release does not claim that issue is fixed. Avoid untrusted networks and assess this limitation before using sensitive keys.
- Not every legacy adapter has atomic writes or uniform malformed-config handling; those open issues are not silently considered resolved by this release. Preview changes and keep client-config backups.
- Generating, probing, refreshing quotas, opening check-in sites and sending notification webhooks can make external requests. Local test results are not provider certification.

```bash
# Remote access: review network protection before binding beyond loopback.
AI_SWITCH_HOST=0.0.0.0 python run.py
# Inject a management token without placing it in a command-line argument:
AI_SWITCH_ACCESS_TOKEN="$YOUR_MANAGEMENT_TOKEN" python run.py
# Local inspection without health or image-task schedulers:
AI_SWITCH_NO_SCHEDULER=1 AI_SWITCH_NO_TASK_SCHEDULER=1 python run.py
```

The scheduler switches affect that process only; they do not change saved monitoring/task settings. Health and image-task schedulers are independently controlled. An occupied configured port causes startup to fail rather than choosing a different port.

## Documentation

| Guide | Contents |
| --- | --- |
| [Quickstart](docs/quickstart.md) | Add, check, preview and sync |
| [Backend differences](docs/backends.md) | Paths, protocols and product restrictions |
| [Desktop imports](docs/desktop-client-imports.md) | Cherry Studio / Cindy formats and secrets |
| [Smart gateway](docs/smart-gateway.md) | Routing, policies, protocol conversion and tool setup |
| [Chat](docs/chat.md) | Attachments, media, history and recovery |
| [Monitoring](docs/monitoring-center.md) | Sessions, background jobs and external Agent API |
| [Accounts](docs/account-switching.md) | Credential adapters and preview-only account policies |
| [Model quality](docs/model-quality.md) | Task suites, scoring, cost and limits |
| [Model capabilities](docs/model-capabilities.md) | Declaration versus probe evidence |
| [Compatibility matrix](docs/provider-compatibility-matrix.md) | Mock/loopback versus real-provider evidence |
| [Header templates](docs/backend-request-headers.md) | Research sources and request-header handling |
| [Skill library](docs/original-skill-library.md) | Pinned upstream packages and licenses |
| [SQLite storage](docs/sqlite-storage.md) | Migration, concurrency and diagnostics |
| [Codex troubleshooting](docs/troubleshoot-codex.md) | Responses, environment and models |
| [Adapter contribution](docs/adapter-contribution.md) | Add an integration |

## Development and verification

```bash
python -m pip install -r requirements-dev.txt
# Node.js is required for JavaScript syntax checks.
python scripts/check.py
# Optional browser fixtures require Playwright and a browser; see requirements-browser.txt.
```

Tests redirect state into an isolated temporary home, block non-loopback network access, and use mocked/local upstreams. The check covers Python tests/compilation, a no-network provider validation plan, template JavaScript, CSS coverage and static JavaScript syntax. Browser-dependent tests may skip when their optional runtime is unavailable; a green check is not proof of real-client or paid-provider validation.

```bash
# Produce a plan only: no key loading or real model request.
python scripts/provider_matrix_plan.py --provider openai --model YOUR_MODEL --operations chat,stream
# Build a desktop package for the current host platform:
bash scripts/build_package.sh
```

**Stack:** Python + Flask · vanilla JavaScript · SQLite · pluggable adapters.

## Community and license

[Releases](https://github.com/kingkate2009-droid/ai-switch/releases) · [Report an issue](https://github.com/kingkate2009-droid/ai-switch/issues) · [Linux.do](https://linux.do/)

AI Switch is licensed under [Apache 2.0](LICENSE). Bundled third-party packages retain their own licenses and attribution.
