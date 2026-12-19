# Young Router

[English](#young-router) · [简体中文](#漾路由young-router)

**One local address for all your AI tools — and it keeps working when a provider doesn't.**

Young Router is a native macOS and Windows app that runs a local AI gateway (built on [LiteLLM](https://github.com/BerriAI/litellm)). Point Codex, Claude Code, or any OpenAI-compatible tool at one local address, and Young Router spreads every request across your providers, keys, official accounts, and relay stations — with automatic failover and capability bridges. Its desktop releases bundle Python and the proxy runtime, so desktop users do not need Docker, Python, or a terminal.

## Highlights

- **Never stops.** Every model can have several routes, failing over same-order → next-order → wraparound. Incompatible protocols switch automatically and are remembered for 10 minutes. Failing routes cool down (2 failures / 300 s by default) and a background loop restores them as soon as they answer; stalled streams fail over instead of hanging. The app owns the service — start, health checks, shutdown — and an occupied local port refuses the start instead of moving: General ends the process holding it and starts on that same port.
- **Public-model context you control.** The **Routes** view groups every route under its public model; click a group to rename it across all of its routes and set the context window the whole group declares (**Public context**). The model detail states that number read-only under **Public model**, with a **Set** button that opens the public-model pane where it is written: the window tells a Codex client (with the model catalog enabled) how much conversation the model can hold before it compacts on its own — it does not cap the proxy. Leave the field empty to keep the value this app publishes for the model: its built-in GPT policy for a relay route, otherwise the value pi.dev and the built-in registry resolve. The recommendation beside the field still states the number the public catalogues name for the model.
- **A model's own concurrency cap.** A route can say how many requests it serves at once — the model detail sets one per route, and **Runtime** sets the default every route without its own number follows. A request arriving while a route is full is answered by the model's next route exactly as a cooled route is skipped; when every route of a model is full, a streaming turn queues with its stream kept open and is served as soon as a slot frees; a non-streaming request is told the limit was reached. Neither is sent to a different model. One route can also opt out of the cap entirely.
- **Vision bridge.** When a route explicitly rejects image input, Young Router describes the image (local OCR, Ollama / LM Studio, your HTTP vision providers, or a free fallback) and retries the same route with text context. Routes that support vision always get the original image untouched.
- **Image context for long tasks.** On by default for Codex, Claude, and Antigravity, with separate switches in **Runtime → Image Context**. Earlier pictures become placeholders with their id, turn, and size. Current user uploads and new tool pictures stay inline. Claude and Antigravity can ask for a specific original by writing "need IMG-xxx"; it comes back on the next request if the client still replays it. Codex also supports manual selection from Context Attachment Manager and its own image fetch settings. Tool pairing, thinking blocks, and cache breakpoints stay in place.
- **Search belongs to the upstream.** A hosted `web_search` declaration reaches the route exactly as the client sent it; capability flags only decide whether the protocol has to be converted, never whether the proxy searches. When a route refuses the tool, its own error is what the client sees — no local search engine and no synthesized answer stand in for it. Provider-native search items that do come back are still translated into the standard `web_search_call` lifecycle.
- **Standalone Codex search with Gemini.** Live queries use native Google Search when the configured Gemini API returns grounding sources. Other queries follow Young Router's existing search path on the same model, with browser guidance when the route has no search backend.
- **Relay-station management.** Add a New API / Sub2API station by URL — the app detects its type, you sign in inside the app, and it loads your API keys, groups, models, and balance. Key changes save and sync to the station as you make them; deleting a key first shows which models depend on it; keys auto-bind to providers with the same Base URL. Official OpenAI / Claude accounts live in the same window.
- **Authenticity deep test.** The model detail pane's probe names what it will run: it runs the bundled [modelprint](https://github.com/unclecode/modelprint) fingerprint table against the route — pinned-tokenizer counts, the serving template's own overhead, the lab's validation prose, the error-code family, the finish vocabulary, and the top-logprob geometry that separates a quantized deployment from full weights — then reports **which model actually answered**. A route that answers like another model is reported as that model (`疑似 qwen3.8-max`), never as a generic dilution grade, and a match too weak to name one says so. Naming needs a reference, so the tables are compared against the model's staged baseline, against a fingerprint this repository captured from the vendor's own endpoint, or against one the route recorded from an endpoint you trust. Every artifact build asks upstream whether the tables moved before staging them. A failed check is only reported — the model keeps its enable checkbox and its routing stays yours to change.
- **Image generation bridge.** Image-generation requests are routed to the deployments that support them, with a forced retry when a capable route returns nothing.
- **WorkBuddy accounts (China and international).** Add the product in the provider wizard: the second step lists the WorkBuddy desktop app's own catalog, and the models you tick are created with the entry. The app's sign-in stays in the **Service links** section, Young Router keeps its token refreshed, and the bundled [dsh-connect-workbuddy](https://github.com/dingminhua/dsh-connect-workbuddy) worker remains the single owner of the upstream protocol. The two gateways coexist as two regions, each keeping its own account, catalog, and credit.
- **Our Free Model.** The wizard's **Our Free Model** type reuses the bundled [dsh-our-free-model](https://github.com/Ebony-Vinyl/dsh-our-free-model) package. A small process bridge imports that package's protocol and loopback gateway in place; there is no account or key to enter. Its roster is served by several upstream producers, and the picker groups each model under the producer the upstream's own catalog names. Its model, region visibility, refresh, and probe settings live in **Runtime**.
- **Codex & Claude in one click.** Codex Settings writes the local endpoint and key without touching your other settings, and adds model catalog, fast tier, compaction, reasoning-effort compatibility, and usage normalization. Claude Settings offers **Use local API**, plus models, permissions, and sandbox.
- **Antigravity on the same routes.** **External settings → Antigravity → Use Young Router API** uses the Enterprise Gateway for catalogs with up to **32 model and reasoning level combinations**. Larger catalogs use the bundled standalone bridge (implemented in this repository) and a login-shell `CLOUD_CODE_URL` handoff. The native catalog requires Google sign-in and lists eligible chat models with their supported reasoning levels. Selecting a level sends that route and effort to the router. A personal Gemini API key in **Settings → Models → API Keys** takes precedence for local conversations, so Antigravity stops using these routes; delete it and relaunch Antigravity before using them. Restart Antigravity after turning the setting on or off. Neither path modifies or re-signs Antigravity. Switching off removes the gateway configuration or the local bridge, shell block and owned model rows. `python3 scripts/antigravity-addon.py install` installs the native route from a terminal.

  Model changes refresh the native catalog's Young Router entries and repair the gateway default if it is no longer available. The integration stays in its saved mode. You can edit `custom_models.json` from External settings; the next sync may replace generated entries and keeps rows you add yourself, but this bridge serves only the managed rows it generates.
- **Private by default.** Prompts, message bodies, authorization headers, and API keys never enter the request log.
- **Validated, safe configuration.** Every edit is validated as it is saved, a rejected change leaves the previous configuration untouched, and credentials stay in private storage.
- **Native and self-contained.** Menu bar / tray app with English and Chinese UI; release builds bundle Python, Node.js, and a pinned LiteLLM, so nothing else needs installing.

Also included: route-trace HTML reports, online usage, and optional WebDAV config sync.

## Quick start

1. Install the app (see below).
2. Open Young Router — the local service starts automatically; the menu bar / tray icon shows its state.
3. Open **Service Provider Management…** to sign in to OpenAI / Claude, or add a New API / Sub2API station by URL. Keys and models load automatically.
   Prefer plain API keys? Add them in **Providers & Models…**, or import your current Codex / Claude setup.
   WorkBuddy users: in the wizard pick WorkBuddy or WorkBuddy Global (the domestic and the international gateway) — the wizard fills that gateway's own address — then tick the models to import on the second step; **Finish** creates the entry with them. The desktop app's account is linked in the provider's **Service links** block.
   Our Free Model users: in the wizard pick **Our Free Model** — nothing is typed there — tick the models on the second step and press Finish; the bundled package creates the entry with them. If the anonymous producer refuses the current network location, that provider's probe reports the refusal on its own row instead of blaming the key.
4. Connect your tools:
   - **Codex** → **Codex Settings…** → choose a LiteLLM deployment
   - **Claude** → **Claude Settings…** → **Use local API**
   - **Antigravity** → **External settings → Antigravity → Use Young Router API**, then reopen the app
   - **Anything OpenAI-compatible** → Base URL `http://127.0.0.1:12390/v1` (actual port in **General**), with your local gateway key

In ChatGPT desktop, turn on **Settings → General → Persistent mode**, then choose ∞ beside the reasoning slider in Codex. Young Router checks each Responses deployment behind a public name. It recognizes the actual upstream's Codex profile and discovers new model IDs through the selected account or key's catalog when it advertises `supported_reasoning_levels` with `{"effort":"persistent"}`, or `supports_codex_persistent_mode: true`. Import the model with **Fetch models** to save the declaration on that deployment. For an existing route or a provider that only lists names, add `supports_codex_persistent_mode: true` to the route's `model_info` once the provider confirms Codex compatibility and set `upstream_url_surface: openai/responses`. An explicit `false` overrides a native match. A shared turn budget is published only when all of the deployments report the same budget; a new model never borrows Astra's budget from an unrelated profile.

## Installation

Requirements: macOS 14+ (prebuilt Cask: Apple silicon); Windows via source build.

Linux servers can run the [published container image](https://github.com/ysdj/young-router/pkgs/container/young-router)
on x86-64 or ARM64 with Docker Engine and Compose. The image includes the same
Core, proxy, WebUI, and headless Chromium; it keeps configuration and runtime
state in `/data` and publishes one local port for both `/ui` and `/v1`.
Keep [compose.yaml](compose.yaml) and [chromium-seccomp.json](chromium-seccomp.json)
in the same directory so Chromium can use its sandbox. From that directory, run:

```bash
docker compose up -d --wait
docker compose exec young-router python -m young_router.container api-key
docker compose exec young-router python -m young_router.container web-password
```

Open `http://127.0.0.1:12390/ui/`, use the printed Web password, and configure
providers in the page. Put the printed API key in clients using
`http://127.0.0.1:12390/v1`. Compose defaults to the latest Linux build
published from `main`. Run `docker compose pull` before `docker compose up -d --wait`
to update it. For production, set `YOUNG_ROUTER_IMAGE` in `.env` to a version,
commit tag (`sha-…`), or digest. Set `YOUNG_ROUTER_PORT` to change the local
port. Put TLS and any public reverse proxy in front of this local port.

```bash
brew tap ysdj/young-router https://github.com/ysdj/young-router && brew trust ysdj/young-router && brew install --cask ysdj/young-router/young-router
```

Open **Young Router** from Applications. Published macOS builds check for stable updates when the app starts and every six hours while it runs. The app installs the update and restarts automatically. **General → Automatic updates** is on by default. Development and prerelease builds are skipped. For a manual update, run `brew upgrade --cask young-router`.

<details>
<summary>Build from source</summary>

macOS:

```bash
git clone https://github.com/ysdj/young-router.git && cd young-router/rn
pnpm run bootstrap:rnmacos && pnpm install --frozen-lockfile
YOUNG_ROUTER_MACOS_OUTPUT="$PWD/../artifacts/Young Router.app" pnpm run build:macos
```

For local macOS development, run `pnpm run buildrestart` in `rn/`. It syncs changed Core, UI and web files and restarts once, even when nothing changed. It uses the installed development runtime without checking upstream versions or re-signing; a missing install, newer native or dependency inputs, or a different LiteLLM pin triggers a full build. Use `pnpm run build:macos` for a signed install with upstream checks.

Windows (Developer PowerShell, needs Windows App SDK + VS C++ desktop workload): `cd rn; pnpm install --frozen-lockfile; pnpm run build:windows`.

A machine that has never built React Native Windows has no prepared `Microsoft.ReactNative.dll` to swap in, and building that one from RNW sources is half an hour with an unusable PRI. Carry the prepared one over instead:

```
node rn/scripts/react-native-windows-wheel.mjs export --out <dir>      # on the machine that built it
pnpm run build:windows -- -FetchPrebuilt <dir|url>                     # on the new machine
```

The copy is verified against the digest in `rn/scripts/react-native-windows-wheel.json` and against the RNW release the tree stages, so a binary from a different release is refused rather than linked. `node rn/scripts/react-native-windows-wheel.mjs status` reports which build a tree currently carries. Without the artifact, such a machine can still build with the upstream wheel mapping, explicitly: `-AllowUpstreamWheel` (or `YOUNG_ROUTER_ALLOW_UPSTREAM_WHEEL=1`); the run says so, and nothing about the wheel distance is claimed.

For UI work there is no build at all: `pnpm run dev:windows` (or `scripts\dev-loop-windows.ps1` directly, which takes `-Check`, `-NoRestart`, `-StopMetro`) syncs the JavaScript, fetches the bundle from a Metro server it keeps running, and restarts the app — 13–17 s per edit. On a machine whose checkout is on its own disk it debugs that checkout in place; a checkout reached through a shared folder needs `-InitTree` once, because `node_modules` cannot live there.

Source builds also need Xcode, CocoaPods, Node.js 22+, pnpm 11, and [uv](https://docs.astral.sh/uv/).

To publish a stable macOS release, run `scripts/package-release.sh` and attach both archives to the GitHub release tagged `vX.Y.Z` before publishing. The Cask uses the `.tar.zst`, and the in-app updater uses the `.zip`.

</details>

## Configuration

**Card-based media tasks.** Enter the service's `/mnmx` API base or `/susu/` website and use **Fetch models**. Young Router reads the public API tables without sending the key. A reachability check uses a read-only task lookup; it does not verify generation or balance. For other mounts implementing the same `X-Card-Key`, multipart `task_name` and `/file-url` protocol, supply the complete `/api/v1/tasks` URL and enter task names manually. Ordinary `/v1` services retain their own protocol.

Use `/v1/images/generations` for text to image or `/v1/images/edits` with one image for `threeview`. Images wait for completion. For video, POST `/v1/videos`, poll `/v1/videos/{id}` every three seconds or longer, then fetch `/v1/videos/{id}/content`. Use the returned ID unchanged. Video size selects a tier and aspect ratio, not exact pixels.

Editable config: `~/.young-router/config.yaml` (sanitized example: [`config.example.yaml`](./config.example.yaml)). Every edit is validated as it is written and the service reloads itself when a saved change requires it; only the provider wizard, the raw file editor, and **Group Manager** stage their edits until their own Save/Close. Runtime knobs (timeouts, cool-downs, port, vision / computer settings) live in **Runtime**; the per-deployment fields a route carries (`upstream_protocol_mode`, `upstream_url_surface`, `supports_responses_image_generation_tool`) are shown on the example file's route and are set from the model detail pane.

<details>
<summary>Import / export, sync, deep links, development</summary>

- **Import/export:** bring providers in from Codex / Claude settings, files, or New API / CC Switch links; export configuration sections as JSON. Confirming the detected sections writes them right away. Optional WebDAV smart sync (push / pull / merge) is available under **Backup & Sync**.
- **Deep links:** open any screen directly — `open "young-router://open/<route>"` with `home`, `general-settings`, `providers-models`, `provider-wizard`, `codex-settings`, `claude-settings`, `runtime-settings`, `data-management`, or `logs?tab=…` (`requests`, `service`, `actions`, `route-trace`, `recovery`, `online-usage`). Links cannot carry values or trigger a configuration write.
- **Development:** contributor guide in [`AGENTS.md`](./AGENTS.md); focused Python tests live in `tests/`; run `pnpm exec tsc --noEmit` inside `rn/`. A UI edit costs a reload rather than a build: `scripts/dev-loop-macos.sh --metro` points the installed app at Metro and keeps it running, and `scripts/dev-loop-macos.sh --reload` makes the running app load the bundle again while Core and the proxy keep serving. Python edits use `--python`, and the isolated proxy loop is `--proxy`; `--help` lists every mode. A finished change is carried into the installed app by the loop, not by a build: `scripts/build-and-install-macos.sh` is the deploy that signs and installs; when the loop refuses a change because a native source must be compiled, run it by default to refresh and restart rather than ending the turn on that fact. `scripts/version.py` keeps `VERSION`, manifests, and the Cask in sync; builds advance `LITELLM_VERSION` to the latest stable release and bundle a matching Node.js 22 runtime.

</details>

## Repository layout

- The project and its distribution are named **young-router**; the Python import package is **young_router** (hyphens are not valid Python identifiers). `pyproject.toml` states that mapping, the package discovery, and the console entry points (`young-router-core`, `young-router-config`, `young-router-webdav`, …).
- `young_router/` is the one Python package: `core/` (Core IPC, domains, and the Core-owned document modules such as `codex_config.py` and `runtime_settings_io.py`), `proxy/` (LiteLLM data plane: hook, patches, routing, streaming, responses surfaces, state, trace), `adapters/` (bundled third-party worker adapters and their scripts), `config/` (configuration schema/editor), `webdav/` (sync client), and the shared modules at its root (`callbacks.py`, `browser_identity.py`, `api_base.py`, atomic/JSON helpers). `sitecustomize.py` is the one startup shim the build copies to the Core root.
- `rn/` is the React Native workspace (`apps/macos`, `apps/windows`, `apps/web`, `packages/shared`), `scripts/` the build/release/update tooling, and `tests/` the Python suites. `./scripts/test.sh` runs the full suite; `pnpm run check:macos` inside `rn/` runs the UI contract and type checks.
- `rn/apps/web` is the browser host: `pnpm run build:web` in `rn/` writes `apps/web/dist`, which the build places at `Core/web` and Core serves at `/ui` on the local port. That port is the proxy's own, so a person and a client share one address: the proxy forwards `/ui` and `/ipc` back to Core, and `/codex/models` is the model catalog a client fetches from that same address (everything else stays LiteLLM's `/v1`). The sign-in key is `YOUNG_ROUTER_WEB_PASSWORD`, generated on first use and editable only in **General**; `young-router-core --web-host <dir>` states a bundle explicitly for development. It is the third host for the same Core, for platforms neither native app builds for; it contains no component of its own.

## License

MIT License. See [LICENSE](./LICENSE).

---
---

# 漾路由（Young Router）

[English](#young-router) · [简体中文](#漾路由young-router)

**一个本地地址，接上你所有的 AI 工具——上游有问题，它也不轻易停。**

漾路由是一款 macOS 与 Windows 原生应用，用于运行基于 [LiteLLM](https://github.com/BerriAI/litellm) 的本地 AI 网关。把 Codex、Claude Code 或任意 OpenAI 兼容工具指向同一个本地地址，漾路由就会把每个请求分发到你的所有供应商、密钥、官方账号和中转站之间，并自动回退、自动补齐缺失能力。桌面版自带 Python 与代理运行时，桌面用户无需安装 Docker、Python 或使用命令行。

## 核心优势

- **永不停歇。** 每个模型可以配置多条线路，按同序 → 下一顺序 → 环绕自动回退；协议不兼容时自动切换并记忆 10 分钟；失败线路默认冷却（连续 2 次 / 300 秒），后台每 5 秒探测、恢复后自动重新启用；流式响应卡住会改走其他线路而不是一直挂起。服务由应用托管（启动、健康检查、退出关闭）；本地端口被占用时服务不会换端口启动，「常规」里可以结束占用它的进程，然后在同一端口重启服务。
- **公开模型的上下文由你决定。** **路由**视图把每条线路归到它的公开模型之下；点击一个分组，可以在它的全部线路上统一改名，并设置整个分组声明的上下文窗口（**公开上下文**）。模型详情在**公开模型**下只读显示这个数值，旁边的**设置**按钮打开写入它的公开模型面板：这个窗口告诉（开启了模型目录的）Codex 客户端，模型在自行压缩之前能容纳多少对话——它不限制代理本身。留空则沿用本应用为该模型发布的值：GPT 线路经中转站提供时用内置的 GPT 默认窗口，其余走 pi.dev 与内置注册表解析出的值；旁边的推荐值仍按公共目录为该模型给出的数字显示。
- **模型自带的并发上限。** 每条线路都能声明自己同时服务多少个请求——模型详情里按线路设置，**运行时**里设置所有未单独设置的路由所跟随的默认值。线路满时，请求交给同一公开模型的下一条线路，和路由冷却一样被跳过；某个模型的每条线路都满时，流式回合会排队等待、客户端流保持开启，名额空出后继续服务；非流式请求会看到明确的并发上限提示。两者都不会被换到别的模型。单条线路也可以完全退出该限制。
- **识图桥接。** 线路明确拒绝图片输入时，自动生成图片描述（本机 OCR、Ollama / LM Studio、你配置的 HTTP 视觉供应商或免费回退），转成文本后重试原线路；真正支持视觉的线路始终收到未被改动的原图。
- **长任务的图片上下文。** Codex、Claude 和 Antigravity 默认开启，可在**运行时 → 图片上下文**分别关闭。历史图换成保留编号、轮次和尺寸的占位符，本轮用户上传的图和刚返回的工具图保留。Claude 和 Antigravity 写“需要 IMG-xxx”后，只要客户端下一次仍回放这张图，代理就会带回原图。Codex 还可用 Context Attachment Manager 手动选图和设置取图方式。工具配对、思考块和缓存断点保持原样。
- **联网搜索由上游负责。** 客户端声明的 hosted `web_search` 原样送到线路；能力标志只决定是否需要协议转换，不代表代理会去搜索。线路拒绝该工具时，客户端看到的就是上游自己的报错——不会用本地搜索引擎或编造的答案替代。上游确实返回的原生搜索条目仍会被转换成标准的 `web_search_call` 生命周期。
- **Codex 使用 Gemini 时的独立搜索。** 实时查询优先使用能返回来源的 Gemini 原生 Google 搜索。其余情况沿用同模型线路现有的搜索流程；线路没有搜索后端时，继续提示用浏览器查证。
- **中转站智能管理。** 填一个 URL 即可添加 New API / Sub2API 中转站：自动识别类型、在应用内登录、自动加载 API 密钥、分组、模型和余额。密钥改动即时保存并同步到中转站；删除前会提示哪些模型正在使用；Base URL 相同的供应商会自动绑定这些密钥。OpenAI / Claude 官方账号也在同一个窗口管理。
- **真伪探测。** 模型详情页的按钮会说明它将要执行什么：对该线路跑一遍内置 [modelprint](https://github.com/unclecode/modelprint) 指纹表——固定分词文本的 token 数、服务模板自身的开销、厂商自己的参数校验文案、错误码家族、finish 词表，以及把量化部署与全精度权重分开的 top-logprob 几何——然后告诉你**这一路实际服务的是哪个模型**。像另一个模型的线路就按那个模型报告（`疑似 qwen3.8-max`），不给笼统的「注水」评级；指纹弱到指认不出具体模型时才说指认不出。指认要有参照物，所以对比对象是模型的已内置基线、本仓库从厂商自家端点录下的指纹，或这条线路自己从一个你信任的端点录下的指纹。每次构建产物前都会先向上游核对指纹表是否已更新，再落盘。核验未通过只作为结果展示——不会取消模型的启用勾选，路由怎么改仍由你决定。
- **上下文实测。** 探测菜单里的**上下文上限**先按这个公开模型声明的窗口发一次真实请求：线路接得下，读数就是它真正接受的下限（如 `≥ 1,000,000`）；接不下，才回落到阶梯下档（8k → 32k → 64k → 128k → 200k → 256k → 512k → 1M tokens）找出区间。因此 1M 线路只花约 100 万 tokens，而不是把整条阶梯重发一遍（约 220 万）。它是一项单独按下的探测，菜单行会在按下前说明先测多少。结果按区间陈述（接受 64k、拒绝 128k 时写 `> 64,000 ≤ 128,000`），不会编造精确上限；线路被限流、网络失败或拒绝的是参数/密钥时，报告的是那个原因而不是一个小窗口。仅生成图片的线路没有对话可量，不提供这一项。
- **图像生成桥接。** 图像生成请求会被路由到真正支持该能力的线路；能力线路返回空响应时会强制重试，避免请求白跑。
- **WorkBuddy 账号（国内版与国际版）。** 在添加向导中选出产品：第二步会列出 WorkBuddy 桌面 App 自己的模型目录，勾选的模型随供应商一起创建。App 的登录态仍在**服务商关联**里维护，漾路由自动续期，并通过内置的 [dsh-connect-workbuddy](https://github.com/dingminhua/dsh-connect-workbuddy) worker 调用——上游协议始终由这个第三方包负责。两个网关作为两个区域并存，各自使用自己的账号、模型列表与积分。
- **Our Free Model。** 向导里的 **Our Free Model** 类型使用内置的 [dsh-our-free-model](https://github.com/Ebony-Vinyl/dsh-our-free-model) 包。Young Router 的进程桥直接引用该包的协议与本地网关；无需账号或填写密钥。模型列表由多个上游渠道提供，选择器按上游目录自己标注的渠道分组。输出上限、地区受限模型、刷新间隔和可用性探测等设置位于 **Runtime**。
- **Codex 与 Claude 一键接入。** Codex 设置会写入本地端点与密钥且不碰你的其他配置，并提供模型目录、Fast 层级、压缩方式、推理强度兼容和用量归一化；Claude 设置提供**使用本机 API**，以及模型、权限和沙箱选项。
- **Antigravity 共用同一组路由。** **外部 → Antigravity → 使用漾路由 API** 在模型与推理档位的组合不超过 **32 条**时使用企业网关。超过 32 条时使用随包的独立桥（由本仓库实现），并在登录 shell 写入 `CLOUD_CODE_URL`。原生目录需要保持 Google 登录，列出符合条件的对话模型及其支持的推理档位；选中的模型和档位一起发给路由。若在 **设置 → 模型 → API 密钥** 中保存了个人 Gemini API 密钥，本地对话会优先使用该密钥，这些路由不再生效；请先删除该密钥并重启反重力。开启或关闭后请重启 Antigravity。两种方式都不修改或重签 Antigravity。关闭开关会移除网关配置，或停止桥、移除 shell 块并删除本路由添加的行。终端可用 `python3 scripts/antigravity-addon.py install` 安装原生目录方案。

  模型变更后会刷新漾路由生成的原生目录条目，并在网关默认模型失效时修正它。已保存的模式不会自动切换。「外部」可编辑 `custom_models.json`；后续同步可能重写漾路由生成的条目，自行添加的行会保留，但此桥只提供它自己生成的 managed 行。
- **默认保护隐私。** 提示词正文、消息内容、授权头和 API 密钥不会进入请求日志。
- **配置安全可控。** 每次修改都会先校验再保存；校验不通过的修改不会覆盖现有配置，原始凭据保存在私有存储中。
- **原生、零额外依赖。** 菜单栏 / 托盘应用，中英文界面；发布包内置 Python、Node.js 和锁定版本的 LiteLLM，无需安装其他依赖。

另外还包含：路由追踪 HTML 报告、在线用量，以及可选的 WebDAV 配置同步。

## 快速开始

1. 安装应用（见下）。
2. 打开漾路由——本地服务自动启动，菜单栏 / 托盘图标显示服务状态。
3. 打开**服务商管理…** 登录 OpenAI / Claude，或填入 URL 添加 New API / Sub2API 中转站，密钥和模型会自动加载。
   如果习惯直接用 API 密钥，可以在**供应商与模型…** 中添加，或导入现有的 Codex / Claude 配置。
   WorkBuddy 用户：在向导的供应商类型中选择 WorkBuddy 或 WorkBuddy Global（国内版网关与国际版网关，基础 URL 自动填入该网关的官方地址），然后在第二步勾选要随条目一起创建的模型；桌面 App 的账号在供应商详情页的**服务商关联**里维护。
   Our Free Model 用户：在向导中选择 **Our Free Model**（无需填写任何内容），在第二步勾选模型后点击完成，内置的包会把这些模型和条目一起创建。若匿名渠道拒绝当前网络出口，该渠道的探测会在自己的行上说明，而不是归咎于密钥。
4. 接入工具：
   - **Codex** → **Codex 设置…** → 选择一个 LiteLLM 部署
   - **Claude** → **Claude 设置…** → **使用本机 API**
   - **Antigravity** → **外部 → Antigravity → 使用漾路由 API**，然后重新打开应用
   - **其他 OpenAI 兼容工具** → Base URL `http://127.0.0.1:12390/v1`（实际端口见**常规**），密钥使用本地网关密钥

在 ChatGPT 桌面版的**设置 → 常规**打开**持续模式**，然后在 Codex 中选择模型并点击推理滑块旁的 ∞。漾路由按公开名背后的每条 Responses 线路检查：可继承实际上游的 Codex 原生档案，也可从当前账号或密钥的模型目录识别新模型。若目录的 `supported_reasoning_levels` 包含 `{"effort":"persistent"}`，或明确返回 `supports_codex_persistent_mode: true`，用**获取模型**导入即可保存该线路的声明。对现有线路或只返回名称的供应商，确认兼容 Codex 后，可在该线路的 `model_info` 设 `supports_codex_persistent_mode: true` 和 `upstream_url_surface: openai/responses`；显式 `false` 会覆盖原生档案。所有线路都确认支持才显示 ∞；只有它们声明的时限一致时才发布该时限。

## 安装

系统要求：macOS 14+（预构建 Cask 为 Apple silicon）；Windows 需从源码构建。

Linux 服务器可在 x86-64 或 ARM64 上使用 Docker Engine 与 Compose 运行
[发布镜像](https://github.com/ysdj/young-router/pkgs/container/young-router)。镜像包含同一套
Core、代理、WebUI 和无界面 Chromium；配置与运行状态保存在 `/data`，`/ui` 与
`/v1` 共用一个本地端口。将 [compose.yaml](compose.yaml) 和 [chromium-seccomp.json](chromium-seccomp.json)
放在同一目录，让 Chromium 可以启用自身的沙箱。在该目录执行：

```bash
docker compose up -d --wait
docker compose exec young-router python -m young_router.container api-key
docker compose exec young-router python -m young_router.container web-password
```

打开 `http://127.0.0.1:12390/ui/`，输入显示的 Web 密码，在页面中配置供应商；客户端
使用显示的 API key 和 `http://127.0.0.1:12390/v1`。Compose 默认使用从 `main` 发布的最新
Linux 镜像；更新时先执行 `docker compose pull`，再执行 `docker compose up -d --wait`。生产环境在
`.env` 中用 `YOUNG_ROUTER_IMAGE` 锁定版本、提交标签（`sha-…`）或摘要，用 `YOUNG_ROUTER_PORT`
调整本地端口。需要公开访问时，在该端口前配置 TLS 和反向代理。

```bash
brew tap ysdj/young-router https://github.com/ysdj/young-router && brew trust ysdj/young-router && brew install --cask ysdj/young-router/young-router
```

安装后从“应用程序”打开**漾路由**。macOS 正式版会在启动时及运行期间每六小时检查稳定更新，安装后自动重启。**常规 → 自动更新**默认开启，开发版和预发布版会被跳过。也可以运行 `brew upgrade --cask young-router` 手动更新。

<details>
<summary>从源码构建</summary>

macOS：

```bash
git clone https://github.com/ysdj/young-router.git && cd young-router/rn
pnpm run bootstrap:rnmacos && pnpm install --frozen-lockfile
YOUNG_ROUTER_MACOS_OUTPUT="$PWD/../artifacts/Young Router.app" pnpm run build:macos
```

macOS 日常开发在 `rn/` 下运行 `pnpm run buildrestart`。它同步有变化的 Core、桌面界面和网页，再后台重启一次；没有改动也会重启。快速路径复用已安装的开发版运行时，不检查上游更新，也不重新签名。首次安装、原生代码或依赖文件更新、LiteLLM 锁定版本不匹配时自动完整构建。需要检查上游并重新签名安装时，运行 `pnpm run build:macos`。

Windows（Developer PowerShell，需要 Windows App SDK 与 VS C++ 桌面工作负载）：`cd rn; pnpm install --frozen-lockfile; pnpm run build:windows`。

源码构建还需要 Xcode、CocoaPods、Node.js 22+、pnpm 11 和 [uv](https://docs.astral.sh/uv/)。

发布 macOS 正式版时，运行 `scripts/package-release.sh`，将两个归档都附到标签为 `vX.Y.Z` 的 GitHub Release 再发布。Cask 使用 `.tar.zst`，应用内更新使用 `.zip`。

</details>

## 配置

**卡密异步媒体任务。** 在供应商向导填入服务的 `/mnmx` 基址或 `/susu/` 官网地址，点击「获取模型」。路由读取官网公开 API 表格，读取时不发送密钥。连通性检查只查询任务接口，不验证生成权限或余额。其他使用同一套 `X-Card-Key`、multipart `task_name` 和 `/file-url` 的服务可以填完整的 `/api/v1/tasks` 地址，手动录入任务名。普通 `/v1` 地址按原协议处理。

文生图调用 `/v1/images/generations`；`threeview` 用 `/v1/images/edits` 上传一张图片。图片请求等待生成完成。视频示例：向 `/v1/videos` 提交 `{"model":"minimax_h3_v2","prompt":"池塘上的红纸船","seconds":"4","resolution":"480p","aspect_ratio":"4:3"}`。保留返回的完整 ID，每隔至少 3 秒查询 `/v1/videos/{id}`，完成后读取 `/v1/videos/{id}/content`。视频尺寸用于选择档位和比例，实际像素由上游决定。

可编辑配置：`~/.young-router/config.yaml`（脱敏示例：[`config.example.yaml`](./config.example.yaml)）。所有修改都会先校验再写入，需要重启的改动由服务自行重载；只有供应商向导、原始文件编辑器与分组管理会把修改暂存到各自的保存 / 关闭动作。超时、冷却、端口、识图 / 电脑操作等运行时项都在**运行时**中调整；每条路由自带的字段（`upstream_protocol_mode`、`upstream_url_surface`、`supports_responses_image_generation_tool`）可以在示例文件的那条路由上看到，日常在模型详情页里设置。

<details>
<summary>导入导出、同步、深链、开发</summary>

- **导入导出：** 可从 Codex / Claude 设置、文件或 New API / CC Switch 链接导入供应商，按配置段导出 JSON；确认导入的配置段会立即写入。**备份与同步**中提供可选的 WebDAV 智能同步（推送 / 拉取 / 合并）。
- **深链：** 直接打开指定页面——`open "young-router://open/<route>"`，可用 `home`、`general-settings`、`providers-models`、`provider-wizard`、`codex-settings`、`claude-settings`、`runtime-settings`、`data-management`、`logs?tab=…`（`requests`、`service`、`actions`、`route-trace`、`recovery`、`online-usage`）。深链不能携带配置值，也不会触发配置写入。
- **开发：** 贡献者指南见 [`AGENTS.md`](./AGENTS.md)；聚焦测试位于 `tests/`，共享 UI 在 `rn/` 下运行 `pnpm exec tsc --noEmit`。改界面只需要重新加载，不必重新构建：`scripts/dev-loop-macos.sh --metro` 让已安装的应用从 Metro 加载并保持其运行，`scripts/dev-loop-macos.sh --reload` 让运行中的应用重新加载 bundle，Core 与代理不中断。改 Python 用 `--python`，数据面的独立代理回路是 `--proxy`；`--help` 列出全部模式。改完由回路送进已安装的应用，而不是靠构建：`scripts/build-and-install-macos.sh` 是负责签名并安装的部署入口，只在要求部署或必须编译原生源码时运行；循环因原生源拒绝该改动时默认直接用它刷新并重启，不把「需要部署」当成结束一轮的理由。`scripts/version.py` 负责同步版本与 Cask；构建时会自动将 `LITELLM_VERSION` 推进到最新稳定版，并打包匹配的 Node.js 22 运行时。

</details>

## 目录结构

- 项目（及发行名）为 **young-router**，Python 导入包为 **young_router**（连字符不是合法的 Python 标识符）；`pyproject.toml` 声明了这一对应关系、包发现与命令行入口（`young-router-core`、`young-router-config`、`young-router-webdav` 等）。
- `young_router/` 是唯一的 Python 包：`core/`（Core IPC、各领域模块与 Core 自有的文档模块，如 `codex_config.py`、`runtime_settings_io.py`）、`proxy/`（LiteLLM 数据面：hook、patches、routing、streaming、responses 各层、状态与 trace）、`adapters/`（内置第三方 worker 适配器与脚本）、`config/`（配置 schema 与读写）、`webdav/`（同步客户端），以及包根部的共享模块（`callbacks.py`、`browser_identity.py`、`api_base.py`、原子写/JSON 工具）。`sitecustomize.py` 是唯一在包外的启动垫片，构建时按同名复制到 Core 根目录。
- `rn/` 是 React Native 工作区（`apps/macos`、`apps/windows`、`apps/web`、`packages/shared`），`scripts/` 是构建/发布/更新脚本，`tests/` 是 Python 测试。`./scripts/test.sh` 运行完整测试；`rn/` 下 `pnpm run check:macos` 运行 UI 契约与类型检查。
- `rn/apps/web` 是浏览器宿主：`rn/` 下 `pnpm run build:web` 产出 `apps/web/dist`，构建把它放到 `Core/web`，由 Core 在本地端口的 `/ui` 提供。那个端口就是代理自己的端口，所以人和客户端只记一个地址：代理把 `/ui` 与 `/ipc` 转回 Core，`/codex/models` 是客户端自取的模型目录（与 OpenAI 自家 Codex 后端同拼写），其余仍是 LiteLLM 的 `/v1`。登录密钥是 `YOUNG_ROUTER_WEB_PASSWORD`，首次使用时生成，并且只在**常规**中可改；开发时用 `young-router-core --web-host <dir>` 显式指定一份 bundle。

## 许可证

MIT 许可证。见 [LICENSE](./LICENSE)。
