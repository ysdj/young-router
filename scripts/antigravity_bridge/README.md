# Antigravity bridge

This directory is Young Router's own standalone bridge. Antigravity's language
server reaches it through `CLOUD_CODE_URL`; the bridge projects the router's
managed rows into Antigravity's native model catalog and translates each turn
between the Gemini-shaped native protocol and the OpenAI Chat routes Young
Router serves.

It is intentionally small and dependency-free:

- `src/config.js` reads `custom_models.json`, keeps only `youngRouter: true`
  rows, and decrypts their local AES-GCM router key.
- `src/catalog.js` reuses the saved `custom_model_identities.json` placeholder
  assignments (so an open conversation keeps its selection), builds family and
  effort groups plus checkpoint experiments, and attaches managed IDs to the
  first group of Google's recommended model sort. Without that sort attachment
  the native picker can show an empty list even when `models` is populated.
- `src/translate.js` maps Gemini contents, tools, tool results, images,
  system instructions, and generation settings to Chat Completions.
- `src/router.js` opens the managed route and marks the request as an
  Antigravity turn.
- `src/service.js` serves the native endpoints, translates the streamed SSE
  answer back, and exposes only the authenticated health/stop pair used by the
  launcher.
- `src/google.js` forwards the Code Assist calls that are not the catalog.
- `desktop-service.mjs` starts/stops the owned process through a state file.

There is no model manager, provider editor, account pool, fallback chain, or
bundled UI. Hand-added rows remain in `custom_models.json` but are not served
by this bridge.

## Build

```bash
node scripts/antigravity_bridge/build.mjs --output young_router/adapters/antigravity-proxy
```

The builder copies the JavaScript source into `dist/`; it does not download
packages or compile TypeScript.

## Tests

`tests/test_antigravity_native_picker.mjs` runs the built service against a
loopback fixture. Point `ANTIGRAVITY_BRIDGE_TEST_ROOT` at the output directory
when it is not the default `young_router/adapters/antigravity-proxy`.

Set `ANTIGRAVITY_BRIDGE_DEBUG=1` on the launcher to log request shapes and
catalog counts to the service log while diagnosing a native client.
