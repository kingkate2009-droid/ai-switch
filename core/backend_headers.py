"""Reviewed client-header templates, independent of engine config files.

Defaults include concrete client versions from installed binaries or reviewed
releases. Runtime identifiers remain references, never sent as placeholders.
User edits replace the template (including an intentionally empty template).
"""
from copy import deepcopy
from functools import lru_cache
import platform
import re
import shutil
import subprocess

from core.data import get_backend_config, save_backend_config

REVIEWED_AT = "2026-11-16"


def _profile(headers, sources, scope, reference=None):
    return {"headers": headers, "sources": sources, "scope": scope,
            "reference": reference or {}}


CATALOG = {
    "cherry-studio": _profile(
        {}, ["https://github.com/CherryHQ/cherry-studio/blob/main/src/main/services/protocol/handlers/providersImport.ts"],
        "Official provider-import link has no custom-header field. Runtime SDK headers are not inferred."),
    "cindy": _profile(
        {}, ["https://github.com/makecindy/cindy/blob/main/docs/provider-import-links.md"],
        "Official provider import accepts endpoint headers. Runtime Codex/Claude Code/Pi headers are not inferred."),
    "codex-cli": _profile(
        {"originator": "codex_cli_rs"},
        ["https://github.com/openai/codex/blob/687a119f0fcaace47e1f1abcc77cec6c813fd6da/codex-rs/login/src/auth/default_client.rs"],
        "Codex HTTP client. User-Agent includes the actual build, OS and terminal.",
        {"User-Agent": "codex_cli_rs/<version> (<OS>; <arch>) <terminal>",
         "OpenAI-Organization": "Account/environment dependent",
         "OpenAI-Project": "Account/environment dependent"}),
    "claude-code": _profile(
        {"anthropic-version": "2023-06-01", "x-app": "cli"},
        ["https://code.claude.com/docs/en/llm-gateway-protocol",
         "https://github.com/anthropics/claude-code/issues/2182"],
        "Anthropic Messages. x-app is documented in an upstream issue capture; beta flags vary by release and model.",
        {"User-Agent": "claude-cli/<version> (external, cli)",
         "anthropic-beta": "Capability list generated per request",
         "x-claude-code-session-id": "Current session ID",
         "x-claude-code-agent-id": "Current subagent ID, when present",
         "x-claude-code-parent-agent-id": "Parent subagent ID, when present",
         "X-Stainless-*": "SDK/runtime metadata; varies with installed SDK"}),
    "opencode": _profile(
        {"HTTP-Referer": "https://opencode.ai/", "X-Title": "opencode"},
        ["https://github.com/anomalyco/opencode/blob/dev/packages/core/src/plugin/provider/openrouter.ts",
         "https://github.com/anomalyco/opencode/blob/dev/packages/core/src/session/model-request.ts",
         "https://opencode.ai/v2/docs/providers"],
        "User-Agent follows OpenCode V2's channel/version/client format; ai-switch identifies this integration. Referer/title attribution applies to OpenRouter and selected gateways.",
        {"User-Agent": "App.useragent: version/platform/client dependent",
         "x-opencode-session-id": "Current session ID",
         "x-opencode-parent-session-id": "Parent session ID, when present",
         "x-session-affinity": "Session affinity value", "X-Session-Id": "Session affinity value"}),
    "openclaw": _profile(
        {"HTTP-Referer": "https://openclaw.ai", "X-OpenRouter-Title": "OpenClaw",
         "X-OpenRouter-Categories": "personal-agent,cli-agent"},
        ["https://github.com/openclaw/openclaw/blob/main/src/agents/provider-attribution.ts",
         "https://github.com/openclaw/openclaw/blob/main/src/agents/sessions/sdk.test.ts"],
        "OpenRouter attribution. Requesty uses X-Title: OpenClaw instead.",
        {"X-Title": "OpenClaw (Requesty)", "User-Agent": "openclaw (Cloudflare path); otherwise provider/SDK dependent"}),
    "cline": _profile(
        {"HTTP-Referer": "https://cline.bot", "X-Title": "Cline"},
        ["https://github.com/cline/cline/blob/8a6441fd/sdk/packages/shared/src/llms/requests.ts",
         "https://github.com/cline/cline/issues/8720"],
        "SDK and selected provider attribution. Not present on every Cline/provider version.",
        {"X-IS-MULTIROOT": "false in SDK defaults; workspace dependent",
         "X-CLIENT-TYPE": "cline-sdk on SDK requests", "X-Task-ID": "Current task ID"}),
    "continue": _profile(
        {"HTTP-Referer": "https://www.continue.dev/", "X-Title": "Continue"},
        ["https://github.com/continuedev/continue/pull/11857"],
        "OpenRouter only; user requestOptions.headers override defaults."),
    "hermes": _profile(
        {"HTTP-Referer": "https://hermes-agent.nousresearch.com", "X-Title": "Hermes Agent"},
        ["https://github.com/NousResearch/hermes-agent/blob/main/agent/anthropic_adapter.py",
         "https://github.com/NousResearch/hermes-agent/blob/main/plugins/model-providers/fireworks/__init__.py"],
        "Attribution on Anthropic and selected gateway/provider paths.",
        {"User-Agent": "HermesAgent/<version>"}),
    "qwencode": _profile(
        {}, ["https://github.com/QwenLM/qwen-code/blob/68e4819d/packages/core/src/core/openaiContentGenerator/provider/default.ts",
             "https://github.com/QwenLM/qwen-code/pull/4020"],
        "OpenAI path uses QwenCode User-Agent. Anthropic proxy identity differs from direct Anthropic.",
        {"User-Agent": "QwenCode/<version> (<platform>; <arch>)",
         "x-app": "cli on the Anthropic proxy path only"}),
    "kimi-code": _profile(
        {}, ["https://github.com/MoonshotAI/kimi-cli/blob/bfd9d273/src/kimi_cli/llm.py",
             "https://github.com/MoonshotAI/kimi-cli/blob/main/src/kimi_cli/constant.py"],
        "Kimi provider uses KimiCLI User-Agent; other provider types use SDK defaults plus custom_headers.",
        {"User-Agent": "KimiCLI/<version> (Kimi provider only)"}),
    "aider": _profile(
        {"HTTP-Referer": "https://aider.chat", "X-Title": "Aider"}, ["https://github.com/Aider-AI/aider/blob/main/aider/llm.py"],
        "Uses LiteLLM; OR_APP_NAME=Aider configures OpenRouter attribution. No universal Aider header set verified.",
        {"X-Title": "Aider via LiteLLM/OpenRouter OR_APP_NAME", "User-Agent": "LiteLLM/OpenAI SDK dependent"}),
    "goose": _profile(
        {}, ["https://github.com/block/goose", "https://lazu.ai/blog/coding-agent-user-agents"],
        "Secondary source reports a session header; no universal static header set verified.",
        {"agent-session-id": "Current session ID (secondary-source observation)"}),
    "copilot-cli": _profile(
        {}, ["https://github.com/github/copilot-cli",
             "https://docs.rs/tokn-headers/latest/tokn_headers/schemas/personas/copilot_cli/index.html"],
        "Public repo does not expose the request builder. Reference values are from a third-party capture, not a universal BYOK contract.",
        {"Copilot-Integration-Id": "copilot-developer-cli (captured Copilot API request)",
         "User-Agent": "copilot/<version> (client/sdk <platform> <runtime>) term/<terminal>",
         "X-Agent-Task-Id": "Current task ID", "X-Client-Session-Id": "Current session ID"}),
    "zcode": _profile(
        {"HTTP-Referer": "https://zcode.z.ai", "X-Title": "Z Code@cli"},
        ["https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/packages/bootstrap/src/model-config.ts"],
        "CLI source headers. Desktop uses Z Code@electron; origin can be overridden by runtime configuration.",
        {"User-Agent": "ZCode/<version>", "X-ZCode-App-Version": "Installed app version",
         "X-Release-Channel": "Runtime release channel", "X-Client-Language": "Runtime locale",
         "X-Client-Timezone": "Runtime timezone", "X-Platform": "<platform>-<arch>"}),
    "cursor-cli": _profile(
        {}, ["https://github.com/0xlane/reverse-cursor-agent/blob/main/docs/06-request-headers.md"],
        "Third-party reverse engineering of Cursor's own Connect API; not a verified OpenAI-compatible header template.",
        {"x-cursor-client-type": "cli (observed)", "x-cursor-client-version": "cli-<build>",
         "x-request-id": "Per-request UUID", "x-ghost-mode": "Privacy setting"}),
    "antigravity": _profile(
        {}, ["https://github.com/google-antigravity/antigravity-cli/issues/514"],
        "Official repository issue describes gateway/header configuration limitations. No verified static inference-header template."),
    "devin": _profile({}, ["https://docs.devin.ai/"], "No verified public static inference-header list found for this CLI."),
    "grok-cli": _profile({}, ["https://github.com/stevederico/grok-cli"], "No verified client-specific static inference-header list found; SDK/provider dependent."),
    "workbuddy": _profile({}, ["https://github.com/mmqz/cpa-multi-plugins/blob/main/docs/PROTOCOL.md"],
                          "Community protocol descriptions exist; no verified official reusable WorkBuddy header template."),
    "pi-cli": _profile({}, ["https://docs.pi.dev/latest/models-configuration"],
                        "Pi SDK/provider-dependent request headers; no static custom-provider headers are injected."),
    "factory-droid": _profile({}, ["https://docs.factory.ai/model-independence/byok"],
                               "BYOK model configuration selects the provider API; no verified universal custom-model header template."),
    "kilo": _profile({}, ["https://kilo.ai/docs/code-with-ai/agents/custom-models"],
                      "Kilo custom providers use protocol SDK defaults; no universal extra headers are injected."),
    "crush": _profile({}, ["https://github.com/charmbracelet/crush/blob/main/docs/config/README.md"],
                       "Crush custom providers use protocol defaults; provider-specific extra headers are not inferred."),
    "oh-my-pi": _profile({}, ["https://github.com/can1357/oh-my-pi/blob/main/docs/models.md"],
                           "Oh My Pi custom providers use protocol defaults; no static extra headers are inferred."),
    "deepseek-harness": _profile(
        {}, ["https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/llm/llm-pi-ai/README.md",
             "https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/llm/llm-pi-ai/src/config.ts"],
        "Custom provider headers are configured per route in cordis.patch.yml; Harness attribution overrides reserved names."),
    "deepseek-tui": _profile(
        {}, ["https://github.com/Hmbown/DeepSeek-TUI/blob/main/docs/CONFIGURATION.md"],
        "The current DeepSeek-TUI/Codewhale config accepts provider-local http_headers; Authorization and Content-Type are client-managed."),
    "trae-work": _profile({}, ["https://github.com/mmqz/cpa-multi-plugins/blob/main/docs/PROTOCOL.md"],
                          "Community protocol descriptions vary by region/product. No verified universal static template."),
}


# Release fallbacks are explicit snapshots, not a claim about the installed
# client. Looking up templates never makes network calls or starts an agent.
VERSION_DEFAULTS = {
    "opencode": ("opencode", "2.0.32", "https://github.com/anomalyco/opencode/blob/dev/packages/core/src/app.ts"),
    "codex-cli": ("codex", "0.169.0", "https://github.com/openai/codex/releases/tag/rust-v0.169.0"),
    "claude-code": ("claude", "2.1.269", "https://www.npmjs.com/package/@anthropic-ai/claude-code/v/2.1.269"),
    "qwencode": ("qwen", "0.27.4", "https://github.com/QwenLM/qwen-code/releases/tag/v0.27.4"),
    "kimi-code": ("kimi", "1.52.0", "https://github.com/MoonshotAI/kimi-cli/releases/tag/1.52.0"),
    "hermes": ("hermes", "0.23.1", "https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.1"),
    "zcode": ("zcode", "3.18.2", "https://github.com/zai-org/ZCode/releases/tag/v3.18.2"),
}


@lru_cache(maxsize=16)
def _installed_version(command):
    executable = shutil.which(command)
    if not executable:
        return ""
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=3)
        match = re.search(r"\b\d+\.\d+\.\d+(?:-[\w.]+)?", result.stdout)
        return match.group(0) if result.returncode == 0 and match else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _version_headers(name, version):
    system = platform.system()
    machine = platform.machine()
    node_platform = {"Darwin": "darwin", "Windows": "win32"}.get(system, system.lower())
    node_arch = {"aarch64": "arm64", "x86_64": "x64", "AMD64": "x64"}.get(machine, machine)
    os_version = platform.mac_ver()[0] if system == "Darwin" else platform.release()
    if name == "opencode":
        return {"User-Agent": f"opencode/ai-switch/{version}/opencode"}
    if name == "codex-cli":
        os_name = "Mac OS" if system == "Darwin" else system
        return {"User-Agent": f"codex_cli_rs/{version} ({os_name} {os_version}; {machine}) AI-Switch"}
    if name == "claude-code":
        return {"User-Agent": f"claude-cli/{version} (external, cli)"}
    if name == "qwencode":
        return {"User-Agent": f"QwenCode/{version} ({node_platform}; {node_arch})"}
    if name == "kimi-code":
        return {"User-Agent": f"KimiCLI/{version}"}
    if name == "hermes":
        return {"User-Agent": f"HermesAgent/{version}"}
    if name == "zcode":
        return {"User-Agent": f"ZCode/{version}", "X-ZCode-App-Version": version,
                "X-Platform": f"{node_platform}-{node_arch}"}
    return {}


def validate_headers(headers):
    if not isinstance(headers, dict) or len(headers) > 40:
        raise ValueError("Headers must be an object with at most 40 entries")
    out, seen = {}, set()
    for name, value in headers.items():
        if not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,80}", name):
            raise ValueError("Invalid HTTP header name")
        if not isinstance(value, str) or len(value) > 1000 or any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ValueError("Header values must be printable ASCII, at most 1000 characters")
        if not value.strip():
            raise ValueError(f"Header {name} requires a value; remove the row to omit it")
        if name.lower() in seen:
            raise ValueError("Duplicate header names (case-insensitive)")
        seen.add(name.lower())
        out[name] = value.strip()
    return out


def get_header_profile(name):
    profile = deepcopy(CATALOG.get(name, _profile({}, [], "No verified public header list found.")))
    if name in VERSION_DEFAULTS:
        command, fallback, source = VERSION_DEFAULTS[name]
        installed = _installed_version(command)
        version = installed or fallback
        profile["headers"].update(_version_headers(name, version))
        profile["version"] = version
        profile["version_source"] = "installed" if installed else "reviewed_release"
        profile["sources"].append(source)
    config = get_backend_config(name)
    profile["defaults"] = dict(profile["headers"])
    profile["customized"] = "request_headers" in config
    if profile["customized"]:
        # Repair blank rows created by the old reference 'Add' button without
        # overwriting valid user values or repopulating an intentionally empty map.
        defaults = {k.lower(): v for k, v in profile["defaults"].items()}
        profile["headers"] = {
            k: (v if str(v).strip() else defaults.get(k.lower(), ""))
            for k, v in config["request_headers"].items()
            if str(v).strip() or k.lower() in defaults
        }
    profile["reviewed_at"] = REVIEWED_AT
    return profile


def save_header_profile(name, headers):
    headers = validate_headers(headers)
    config = dict(get_backend_config(name))
    config["request_headers"] = headers
    save_backend_config(name, config)
    return get_header_profile(name)
