# Cherry Studio and Cindy: manual provider import

AI Switch registers Cherry Studio and Cindy as **manual-import backends**. The
Backends page never writes their private databases, and “Sync all” explicitly
skips them. The user chooses one vendor/key, reviews a warning, generates an
import link (or Cindy JSON file), then separately reviews and confirms inside
the client. This is a credential export, not a model test, runtime sync, or
proof that the client accepted the import.

No upstream request is sent while listing choices or generating the export.
The generated URI and downloaded Cindy JSON contain the API key in plaintext;
Base64 is only transport encoding. Treat both as secrets, do not share them,
and revoke the key if accidentally exposed. AI Switch marks the response
`no-store` and the page keeps the generated link only in transient DOM state.

## Cherry Studio

The adapter emits the official `cherrystudio://providers/api-keys?v=1&data=…`
payload with `id`, `name`, `type`, `baseUrl` and `apiKey`. Each export selects
one supported wire protocol: OpenAI Chat, OpenAI Responses, or Anthropic
Messages. Cherry Studio's deep-link importer currently resolves one default
endpoint from `type`; it does not import arbitrary endpoint lists or custom
headers. Vendors with configured custom headers are therefore excluded rather
than silently losing headers. Model discovery/selection occurs in Cherry
Studio after import and may contact the configured upstream when the user
confirms there.

Source reviewed at Cherry Studio commit
[`9a1f5348e109707c9d20a91a492ee9790b901527`](https://github.com/CherryHQ/cherry-studio/commit/9a1f5348e109707c9d20a91a492ee9790b901527):
[`providersImport.ts`](https://github.com/CherryHQ/cherry-studio/blob/9a1f5348e109707c9d20a91a492ee9790b901527/src/main/services/protocol/handlers/providersImport.ts),
[`useProviderDeepLinkImport.ts`](https://github.com/CherryHQ/cherry-studio/blob/9a1f5348e109707c9d20a91a492ee9790b901527/src/renderer/pages/settings/ProviderSettings/hooks/useProviderDeepLinkImport.ts),
and [`UrlSchemaInfoPopup.tsx`](https://github.com/CherryHQ/cherry-studio/blob/9a1f5348e109707c9d20a91a492ee9790b901527/src/renderer/pages/settings/ProviderSettings/UrlSchemaInfoPopup.tsx).

## Cindy

The adapter emits the official `cindy://provider/import?v=1&data=…` v1
structure, with the compatible Chat / Responses / Messages endpoints, selected
model IDs and display aliases, shared API-key auth, and saved custom headers.
It includes models when inventory is available; it does not invent models. If
the full JSON is too large for the deep-link limit, a complete JSON file is
offered instead of truncating endpoints, models, or headers. Cindy confirms
before saving; when models are omitted it may query the provider after that
confirmation. The source input was reviewed at Cindy commit
[`46fdad624d0add29ef1e6a6eb6917b8df9fb1077`](https://github.com/makecindy/cindy/commit/46fdad624d0add29ef1e6a6eb6917b8df9fb1077),
including its [`provider-import-links.md`](https://github.com/makecindy/cindy/blob/46fdad624d0add29ef1e6a6eb6917b8df9fb1077/docs/provider-import-links.md)
and parser/validation in
[`providerImport.ts`](https://github.com/makecindy/cindy/blob/46fdad624d0add29ef1e6a6eb6917b8df9fb1077/apps/desktop/src/main/provider-import/providerImport.ts).

Limits followed by the exporter include API keys up to 4 KiB, provider names
up to 60 characters, endpoint URLs up to 2 KiB, 24 headers per endpoint,
10,000 models per endpoint in files and 256 per endpoint in deep links, 24 KiB
decoded JSON for deep links, and 4 MiB for JSON files. Other Cindy options such
as runtime-specific `targets`, `requestPath`, OAuth and per-endpoint keys are
not guessed from AI Switch settings.

## Eligibility and endpoints

Only enabled, unarchived keys with a valid HTTP(S) upstream URL and a current
healthy key verdict (or an explicit health-monitoring opt-out) appear. Disabled
or deselected models, known unhealthy keys, media-only vendors and unsupported
protocols are excluded. Explicit API proxy targets are used as upstream URLs;
the local AI Switch proxy itself is not exported. A vendor header is retained
only in Cindy exports; Cherry exports refuse the key if a custom header exists.

## Verification boundary

Tests use the isolated test home, synthetic `FAKE-EXAMPLE-KEY` credentials and
`example.invalid` addresses. They decode payloads, check API confirmation/auth
gates, simulate browser confirmation/cancellation and verify sync skipping.
They do not open a real desktop client, exercise OS scheme registration, send
provider requests, or establish that a real user client imported successfully.
Packaged-client smoke testing remains a separate release check.
