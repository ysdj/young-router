# Young Router 仓库规则

本文件只记录跨文件、无法从源码和测试直接看出的约束。实现细节、事故时间线、尺寸、命令的完整说明和单点陷阱写在所属源码注释或测试里；不要在这里复制第二份规则。仓库自足，不向父目录寻找项目说明。

## 结构与边界

- 项目名是 `young-router`，Python 包是 `young_router`。`core/` 负责 IPC、域和持久化，`proxy/` 负责 LiteLLM 数据面，`adapters/` 负责 staged worker，`config/` 和 `webdav/` 负责文档与同步，`rn/packages/shared` 是共享 UI、路由、i18n 和类型化 IPC，`rn/apps/{macos,windows,web}` 只放平台叶子，`scripts/` 负责构建发布，`tests/` 放测试。根目录的 `sitecustomize.py` 由构建复制到 Core 根目录，不能漏掉。
- 一个功能只拥有一套共享 UI 和一个 Core 域；不要增加第二套存储、配置写入器、应用外壳或旧启动路径。React 只保存视图状态，不直接写配置、启动 proxy、访问任意路径或持有原始密钥；版本化编辑器正文是唯一例外。
- 工作树可能同时包含多个任务的改动。每个任务只修改自己负责的文件和行为；发现其他任务的未提交改动时，保留它们，不覆盖、不回退、不顺手整理。若同一文件混有不同任务的改动，只做带精确上下文的最小补丁，并在验证时分别说明各自范围。
- IPC 的 schema、校验器、类型化客户端、两个 host bridge 和聚焦测试一起修改。每个 host 都传 Core 私有的 `--metadata` 路径。
- 生成的模型目录和客户端 catalog 不手改；目录字段必须由实际装载的客户端二进制和 Core 使用的 registry 共同验证，`model_catalog_json` 不能指向不存在的文件。目录条目写 `model_messages.instructions_template`，客户端在缺少模板时使用空系统提示词。发布持续模式时保留上游原生档案声明的 `model_messages.persistent_turn_budget`，客户端只从目录读取这个时限。`persistent_instructions` 等有客户端默认值的字段不写。顶层 `base_instructions` 是已弃用的兼容镜像，永不写。
- 公开模型名是大小写敏感的身份。导入入口统一使用 `public_names` 归一化并保留上游 id；读取、分组、重命名、删除、fallback、catalog 和上下文索引都使用同一份名字，不在消费者侧重新推导或做不区分大小写的匹配。

## 单一来源

- 每个派生值只有一个产者；显示名、标签、分组、协议、状态和格式化文本都通过共享函数或域输出，消费者不得从原始字段再算一遍。Claude 的 published id 和行为档由 `claude_picker` 产生，settings picker、Desktop discovery 和 canonical `/v1/models` 的 `claude_alias`/`behaves_as` 都读它；插件写出的 picker 只消费这些字段，不再自行推导。
- Claude Code 的模型表（`~/.claude/settings.json` 的 `modelPicker` 与 `modelSettings`）只有一个写者：客户端 `enabledPlugins` 启用 model-list-plugin 且插件配置打开 `claude` 目标时由插件写；「使用漾路由 API」打开时，插件已安装且 host 启用即视为插件所有权（即使 target 暂时暂停），后台刷新和 Apply 必须让出。否则 `refresh_model_lists` 继续维护已有列表。插件的 `initializedTargets` 不是所有权，停用后不得继续让出。编辑该文件的确认文案按当前写者区分。插件卡按安装状态各说一句：已安装时说明插件把网关 `/v1/models` 的模型与上下文窗口写入 `~/.claude/settings.json`（Claude Code 与 Claude Desktop 的 Code 模式共用）；未安装时说明客户端只认 200K 与 1M 两种上下文，网关的其他窗口值不生效。不得把插件说成可选装饰，也不得声称它改变 Desktop 主 Chat 的窗口——该 profile 只有默认窗口和 1M 标志。
- 具有耦合语义的字段只能经一个 setter 一起更新，例如 provider 与 relay station、key 名与 key id。不要在别处只改其中一半。
- 编辑 API 表单的 key 指纹只有一个产者 `codex_config.key_fingerprint(carrier, key)`，Codex 和 Claude 共用；指纹含承载位置，所以 key 在 `auth.json` 与 provider 行之间移动也会让干净的表单重读。表单里新输入的 key 必须落在客户端真正读取的文档里：`openai_auth` 行读 `auth.json`，能写入的只有 bearer 行，所以输入 key 时该行改用 bearer；`leave_local_api` 恢复记住的连接时按记录里的承载位置还原，不重写认证方式。
- 中转站一个 key 的模型目录只有一个产者：该 key 自己的 `/v1/models`。`分组管理`的「模型列表」是 Core 记录的答复加 `models_observed_at`，只在 `KEY_CATALOG_REUSE_SECONDS` 内有效，用户按刷新时每个 key 都重读；`获取模型` 的答复会写回同一个 key。车站的渠道页只是省掉 per-key 读取的来源（sub2api 对普通账号通常答 `data: []`），既不能代替该 key 的答复，也不能让旧目录无限期留在界面上——两边各读一份就会出现一个窗口列出车站已拒绝的模型、另一个窗口列不出来。
- 新增派生值时同步更新 `tests/test_single_source_rules.py` 的注册表；这项测试用于禁止规则拷贝，不用于替代实现测试。

## UI、宿主与安全

- 语言只有 `常规` 设置中的一个来源；协议值先经过 i18n 映射再上屏，中文和英文界面不混排。共享布局常量（尤其设置 pane 的 inset、字段栅格和间距）是唯一来源，pane 不得重述数字或套一层只改名的 style 别名。
- 控件保持紧凑的原生密度；列表保留边界，侧栏可使用无框 `SettingsRail`。启用、禁用和次级显示是不同状态；字段帮助只补充控件本身没有表达的信息。按钮上方不留空白带：子面板按表单自身高度定窗（`CHILD_SURFACE_*`），不用固定高度把按钮压到底。
- 按钮不写「取消」：子面板底部只有「关闭」和「保存并关闭」，关闭不写盘；确认类问题用其结果命名（如「继续编辑」「放弃」），登录中断用「停止登录」。新增或修改按钮时按这条审查。
- 自动 apply、读取和后台写入不把整窗锁死；只有用户触发的动作显示 busy。每个 pane 使用自己的 pending 状态，常驻状态条是唯一全局结果面，失败标在所属行。
- 一次用户动作至多一次外部往返。读取（模型目录、探测、目录刷新）以凭证或服务命名、不携带调用者的 revision：Core 不因草稿被移走而拒绝它（拒绝只换来一次重放），UI 的 rebase 重试不得重发它，按钮的复用守卫用 ref 而非渲染态 busy。一次 listing 的传输重试次数写在它自己的答案里（`attempts`），一次按下对应一条上游请求，这是下一次核对它的入口。
- 供应商向导、编辑器、路由备注、分组、登录、日志、模型选择等复杂面都用可拖动的 child panel（即「添加向导」「编辑 API」那样的独立子窗口）；任何关闭、失败或早退路径都释放父窗锁。确认、prompt、查看器和菜单由宿主的 `HostChrome`/原生决策面统一提供，不在共享 UI 另造遮罩或 DOM overlay。这条规则按**形状**执行，不按组件名：共享 UI 里不得出现遮罩色（`rgba(0, 0, 0, …)`）、`StyleSheet.absoluteFill` 点击层、`zIndex ≥ 10` 的抬高层，或给 pane 内容加 `accessibilityViewIsModal`；`tests/test_no_pane_sub_surface.py` 逐文件扫描，唯一例外（新建密钥表单）写在该测试里。要一个“弹窗”的表单，先做 child route（三宿主各登记），不要就地画卡片。
- 要一个“弹窗”的表单，做法是做 child route，不是就地画卡片、也不是把 pane 里的行改成编辑态。一个 child route 要在下列**全部**表中登记，缺一张该宿主就会把它画成别的东西（没标题、没有子窗口外框、深链静默失效、按设置窗尺寸开窗）：`routes.ts` 的 `CHILD_ROUTES`；网页 `platform/childLayers.ts` 的 `LAYER_SIZE`；macOS `AppKitNativeLeaf.swift` 的 `routeWindowTitle`/`RouteWindowLayout`/子面板呈现分支，以及 `AppDelegate.mm` 的 `standaloneRoutes` 与深链白名单；Windows `YoungRouter.cpp` 的 `IsChildRoute`/`AllowedRoute`/`ChildContentSize`，以及 `WinUI3NativeLeaf.cpp` 的 `RouteMinimumContentSize`/`RouteInitialContentSize`/`RouteTitle`。子窗口里的表单与向导、编辑 API 同一个形态：`PersistentScrollView` + `SETTINGS_PANE_CONTENT` + `NativeFormRow` 栅格 + `childSurfaceFooter`（只「关闭」「保存并关闭」），并按自身内容高度定窗。`tests/test_no_pane_sub_surface.py` 机械校验三点：各宿主登记齐全、带提交按钮的表单不得从 pane 可达、备注窗与向导同形态。
- 路径、密钥和裸原生能力不进普通 props。密钥只经 Core 的 read/stage capability；编辑器走版本化 IPC 并遵守消息大小上限。每个 `@objc` 导出都要在 bridge 声明，新增 codegen view 同时登记到 macOS `codegenConfig`。
- 页面和 API 共用 proxy 的一个端口：`/ui`、`/ipc` 由 Core 处理，`/v1` 留给 LiteLLM；`/codex/models` 是 Core 提供给 Codex 自取的模型目录（与 OpenAI 自家 `.../backend-api/codex/models` 同拼写），不算 LiteLLM 的产者：数据面 `?client_version=` 的翻译会丢 `model_messages` 与上下文窗口，不能当目录源。页面认证使用 Core 的 HttpOnly、SameSite cookie；首访凭据只在 URL fragment，绝不放进请求路径或普通页面状态。没有 Core 时仍明确返回“无页面/无 API”，不能落到 LiteLLM dashboard。模型列表是本机可读的公开数据：`GET`/`HEAD` 的 `/v1/models`、`/models`、`/codex/models` 在**对端为 loopback 且 `Host` 为 loopback 名**时由代理补上主密钥（`proxy/local_listing_key.py`），其余路径、其余方法、其余对端仍然要密钥；已自带凭据的请求一律不覆盖。`/codex/models` 的正文按正在服务的模型刷新，与本机客户端是否启用目录无关：远端客户端的唯一目录源就是它。没装本应用的 Codex 不会拿到这个地址，它按自己的发现协议取 `<base_url>/v1/models?client_version=`，那一条的推理档与生图过滤因此由 `proxy/patches.py` 的 `_install_codex_catalog_reasoning_patch` 从 `catalog_reasoning_for` 与 `route_serves_only_generation` 补上，不另写一套。宿主 profile 声明的 key 才是本机 proxy 实际接受的 key，目录探测、目录路由鉴权和「使用本 API」都经 `host_profile.effective_master_key` 读取；共享文档里的 `master_key` 是另一台机器的事实。Anthropic 形状的 `/v1/models` 与 canonical 一样带公开窗口（`proxy/claude_desktop_listing.with_published_windows`），并带 Claude picker 的元数据：`claude_alias` 是唯一 published id（桌面保留名或派生 alias，1M 带 `[1m]`），`behaves_as` 是对应的行为档，生图行 `type` 为 `image`；三者和 `claude_picker`/`_code_picker_id` 共用一个产者。LiteLLM 只给声明了窗口的部署写 `max_input_tokens`，缺省 null 会让按此形状读模型的客户端（如 model-list-plugin）去公共目录猜窗口。`/api/model_selector/{cc,ccd,ccr}` 是 Claude Code 的另一条鉴权目录接口：它返回 `model_selector_config`，模型行的上下文必须写在 `runtime.max_input_tokens`，自定义 public id 的客户端行为写在 `behaves_as`；该目录与 `/v1/models` 共用 LiteLLM 当前可见模型和 `ModelContextRegistry`，不能用 settings.json 的 camelCase 字段替代。
- 浏览器登录由 Core 驱动站点自己的 Chromium 页面和一次性 profile；页面不能代理别的源、读取别的标签页 cookie 或直接持有站点凭据。编辑器页面作为独立文档 iframe 提供，按其专用 CSP 和消息协议通信。
- relay 站点的登录表单、控制台、用量日志只来自 `relay_accounts.STATION_SURFACES`；三个宿主共享这张表。`remember_password` 与 `remember_session` 是独立开关，网络未知不能当作未登录，资源列表为空不能当作 key 不存在；key 标签始终保留账号/分组前缀。删除账号要同时清理本地 key、route 和同步墓碑。
- 中转站自动登录和续期只由 Core 在同一账号写入流程内执行，面板、资源和用量读取及后台任务共用。先复用当前凭据，再尝试站点的续期协议；只有站点明确拒绝且不能续期，或 Core 确认已退出且无可用会话时，才允许一次密码 POST。超时、普通 403、畸形响应、账号头错误和宿主缓存缺失均不构成拒绝。宿主只预填手动表单；站点的会话上限拒绝须跨 Core 重启继续退避。
- 记住登录态时，先持久化已验证会话和轮换的刷新凭据，再报告完成。刚签发的会话未被站点接受时，仍属于同一次恢复，即使重启也不得再次自动提交密码。旧请求、资源刷新、无关草稿及其回滚不得覆盖新会话；写盘失败只重试保存原会话。改动须验证明确拒绝、未知探测、并发、写盘失败和重启，按实际请求分别统计密码 POST 和续期次数，并读回会话文件。
- 会话数上限是中转站上次答复；没有新请求时不得显示为当前实时状态。用户明确重试可以跳过该次拒绝的退避，仍应先探测和续期；同一个旧拒绝不能授权重复提交，后台和页面重挂载不能跳过退避。

## 数据面

- 下游 header 默认逐字节透传，不改写、不伪造、不剥离；例外必须有聚焦回归测试。只有在切换 Responses/Chat/Anthropic wire 时，才按共享 helper 移除不被目标 wire 接受的 `extra_body` 字段，不要把整个容器误删。
- 保留 LiteLLM 的路由、Responses 流语义、工具顺序、id 和明确的终止错误；不要为某个请求或 provider 加临时路由 hack。路径错误、客户端 body 错误、上游拒绝、网络失败和本地重启要使用各自的状态与文案，不能用含糊的通用重试句掩盖原因。
- AGY 工具调用分两层处理：桥接层拒绝未声明的工具、不可解析或非对象的参数，以及用文本冒充的调用；已声明工具的对象参数由 AGY 本地执行器按 schema 校验。必填字段缺失等错误要作为原调用的工具结果交还模型修正，不转成 502、冷却或跨线路重试，不重放已成功的调用。桥接层只可纠正唯一匹配的必填键大小写；不猜别名、补参数值或激活 `Overwrite` 等可选开关。
- AGY 同一回复可能混有真实结构化调用和正文伪造的 XML 调用、工具回执（包括假报错）。实时输出与历史回放都要去掉伪记录，保留真调用、真实执行结果和围栏内示例，不能把正文转为执行指令。工具图片下标须包含前置系统消息；排查续作要一起复现系统提示、已确认的清单和工具返回图。
- AGY 续作只依据当前用户轮最近一次 `update_steps`；该调用成功确认且仍有待办时，复用现有的必需工具调用机制，不能把普通文本当作完成。新用户轮、已结束的清单和客户端明确禁用工具时尊重原请求。工具截图不是新用户轮，按原始消息位置识别。清单和聊天回复均不能证明已写盘；涉及文件须读回实际内容。
- Proxy worker 的滚动重启是正常生命周期事件：不要等待旧请求完成，也不要给旧请求合成 `response.failed`、`router_restarting` 或其他类似服务故障的终止响应。直接断开旧连接，让 Codex/其他客户端重连到已经接流的新 worker；用真实流请求验证旧连接确实断开、响应未带合成错误，且重试命中新 worker 后成功。
- fallback 只在仍有可用兄弟部署时移除失败路线；只有一条路线时不能把同一份字节无界重放。派发、首响应和首帧是不同计时阶段；head/first-frame hedge 不用于生图请求，任何已经交付给客户端的输出都不能被重复重放。
- 对 `response.incomplete`、工具调用、reasoning、搜索和流结束按 wire 的真实事件处理，不按 HTTP 是否正常关闭猜结局。跨 worker 的冷却、终止、重放缩短和 hedge 记账必须放在共享状态中。
- Codex 流遇到 `response.incomplete`（`max_messages`）时，只结束本次采样。保留已生成的进度和完整工具调用，让 Codex 自动续跑原任务；不重放已交付内容。只有无生成输出且历史过重时才尝试缩短历史；短请求即使空截断也要续跑，不能因此冷却唯一可用的部署。
- `incomplete`/`max_messages` 只结束本次采样，任务继续遵循真实工具结果。重复工具循环证据跨请求适配共享，比较时忽略 `Wall time` 等易变包装字段。确认当前仍无进展后，通过 developer checkpoint 引导模型核对交付、合并剩余编辑并验证，工具声明和客户端 `tool_choice` 继续有效。历史最大重复段用于诊断，恢复 checkpoint 或新进展启动新的活跃段。任务完成由实际交付和模型答复确认。
- Codex 编辑循环中，`functions.apply_patch` 是 namespaced freeform/custom 工具，不是缺失的 `exec_command` 别名；桥接必须保留 namespace、call id 和完整 raw patch，允许一次调用包含多个文件和多个 hunk，不要拆成多次 shell/Python 替换。上下文失配时只回传真实失败并引导模型重读后重建一个批量 patch；不得合成“任务完成/取消”或禁用工具。恢复 checkpoint 后清空当前活跃段但保留历史峰值，新 user turn 不得继承旧失败。
- reasoning/image 的 presence 和块顺序是协议的一部分；图片上下文的 Codex/Claude 开关和 wire 形状分别处理，模型上下文统一从 `ModelContextRegistry` 读取。历史压缩或 reasoning 修复第一次只能由上游拒绝触发，后续可依据共享的拒绝记录，且必须保持工具、图片、签名和消息顺序。
- 协议默认值由上游模型名和已写入的用户字段决定；生图模型走 Images 探测，其他模型按实际 wire 探测。客户端自带的 hosted tools 要保持声明形状；本路由不执行不支持的 computer-use，也不把 hosted 工具静默桥成普通 chat。
- 1M 上下文是模型 id 的一部分（如 `<id>[1m]`），不能依赖客户端本机偏好；带后缀和裸 id 的路由、上下文记录和客户端 picker 必须由同一套解析规则关联。推理等级和图像模型过滤也要使用共享解析器，不能在 listing、catalog 和请求入口各写一套。

## 测速与上游评测

- 首字（TTFT）是从发出请求到**第一个可见正文 token**（`response.output_text.delta` / Chat 的 `delta.content`）的时间；首个 SSE 事件的到达时间、HTTP 响应头时间、reasoning/thinking/tool 事件的到达时间都不是首字。评测表里必须把首字拆成「首事件 / 第一个非正文内容 / 首正文」三项时刻，单写一个数不算测过。
- **假慢**：第一个非正文内容先到、随后停好几秒到上百秒才出正文，且非正文项是 `reasoning`（`response.output_item.added {type: reasoning}` 或 `*.reasoning*` 事件）而不是正文。这是上层思考档位把隐藏 token 排在了前面，不是线路慢。识别方式：数 `response.output_item.added` 的 reasoning 条数与每条耗时；同一 key 再测一次带 `reasoning.effort=low`（必要时 `medium`/`high`）和带 `instructions` 的请求作对照，正文提前到 2–6 s 即归为假慢。报价/选路时按「首正文含思考」与「首正文不含思考（`effort=low` 或带 `instructions`）」两行分开写，不把思考时间混进线路速度。
- **真慢**：首事件或首个非正文内容到达之前就等待（HTTP 响应头/连接本身晚到），或事件序列里根本没有 reasoning 项（直接就是 `message`），等待期间没有任何 SSE 事件。改 `reasoning.effort` 不改善；这类按真实线路/上游排队延迟记。生成速率（tok/s）同样分开统计：`tok/s = 上游 usage 的 output_tokens ÷ 首正文到最后正文的实际输出秒数`，思考 token 不计入分母也不混进分子。
- 评测测量规则沿用 `young_router/core/domains/providers_models.py` 的 `_speed_test_*`：同一提示词、`stream: true`、6 s 输出窗口（5–8 s 夹取）、`max_output_tokens` 取 4096、读数标明 `counted_by` 是上游 usage 还是本地 `o200k_base` 估算。不写临时脚本把口径改掉；一次评测每线路至少 3 次采样并报中位数与区间，离群样本（如首字 >200 s 或上游声称 token 数与窗口不符）要剔除并记录。
- 报告必须注明请求形状（是否带 `instructions`/`reasoning.effort`、走 `/responses` 还是 `/chat/completions`、直连上游还是经本机 proxy）和命中的部署；经 proxy 时客户端看到的首字节会因 `responses_start_buffer_released` 的 thinking 放行而提前，结论不能拿 proxy 首字代替上游首字。临时评测脚本与原始 jsonl 只放系统临时目录或已声明的输出目录，工作树不保留。

## 运行、同步与发布

- 运行时从 `.litellm-runtime/config.yaml` 和当前 `runtime-root` 解出；配置变更必须经过 Core 的校验、staging 和 apply/reload，不能靠文件改动静默重启。主密钥更换需要替换 proxy 进程。
- WebDAV 的 settings、state、status、conflict 和 relay 文档跟随同一 runtime root，不跟随全局 `$HOME`。双端都改时以 state 中的祖先做语义三路合并；同一行冲突或校验失败时整轮不写并保留冲突文档。删除用 tombstone 传播，余额、读取时间等观测字段不参与编辑冲突。同步服务明确要求暂停（如 `BlockedTemporarily`）时按它的窗口停止请求，不能用短间隔探测把封锁续上；探测留下的临时文件由下一次成功协调清理。
- 共享账号续期和自动登录使用同一个账号级 WebDAV 排他锁。先读取其他设备已保存的会话，凭据写入前记录不含密钥的恢复声明；另一台即使重启或锁已释放，仍须等到较新的会话同步或明确可重试的站点结果。恢复声明带自己的窗口，超过窗口仍未带出会话时按该次尝试未完成处理，不得无限等待；声明保护的会话经成功同步发布后删除该声明。锁忙、协调失败或服务不支持锁均不授权密码 POST。新会话尽快同步；旧凭据更新的探测时间不能覆盖新会话。验证须覆盖两台独立 Core 在同步前后及重启时的实际请求次数。
- 页面、Core、proxy 的构建和安装使用仓库现有脚本；不要手改生成的 bundle、staged 包或安装目录。版本号由 `scripts/version.py` 管理，平台只在对应主机上构建。
- macOS 构建会同步 LiteLLM 版本。若依赖升级后安装在启动健康检查中回滚，先核对启动日志中的致命错误和旧服务是否恢复；与本次改动无关的版本回归，复测时用构建脚本支持的运行时来源选项保留已验证版本，确保构建锁定版本与运行时一致。
- 不在本规则文件或新脚本中增加 workflow、manifest、指纹、审批或其他自定义状态门禁；现有工具的必要校验保持原样。

## 验证与交付

- 测试源放 `tests/`；一次性探针放系统临时目录并清理，工作树不留 `work/`、`tmp/`、预览 bundle、日志、真实数据截图、trace、运行目录、虚拟环境或包安装。
- Python 改动运行相关聚焦测试；共享 UI 至少运行 `cd rn && pnpm exec tsc --noEmit` 和对应 RN 测试。UI 行为必须在运行中的安装包或隔离 Core 页面上用真实事件验证；截图、AX/DOM 结果比源码断言更有证明力。无法运行时明确写“未在运行中验证”。
- macOS 使用 `scripts/dev-loop-macos.sh`，Windows 使用 `scripts/dev-loop-windows.ps1`；Windows 共享目录只作源码树，依赖和构建输出放 VM 本地树，禁止在共享目录安装 `rn/node_modules`。Windows 架构、Metro、RNW wheel 和 native stale 的边界以脚本当前行为为准。
- 交付前必须用 devloop 在真实安装包里实测目标路径：原生源码改动先 `scripts/build-and-install-macos.sh`，再 `scripts/dev-loop-macos.sh --check` 确认无 stale，并读回写出的文档。只跑单测、网页宿主、源码断言、布局推算或在 `main.jsbundle` 里搜到新字符串不算实测；未实测不得结束。**验收顺序是单一的**：改完 → 构建（native 源改动）或 devloop 同步 → 在安装包窗口里打开目标路径 → 读 AX/DOM 几何或截图，逐条确认肉眼可见的属性（对齐、留白、窗体、标题、按钮位置、文案）→ 才允许说完成。先写测试、后补真机、或在真机发现偏差后只改代码不再看一次，都按未实测处理；用户贴出截图指出界面不对时，同一条路径要再走一遍并贴出新的几何数据或截图，不能用 diff 代替。本仓库为此有机械检查：`tests/test_no_pane_sub_surface.py` 要求每个 child route 都有在运行宿主里测量几何的驱动。用户报告界面行为与改动不符时按同一条复现安装包，读运行中窗口的 AX/DOM 或截图后再回答，不得用源码行号、diff 或“已经重新打包”代替。会写客户端文件的测试用隔离的临时 home，不碰用户真实配置。
- devloop 不能承载改动时必须构建重启，不得降级成交付：工作树里另一任务的 native 源比安装包新，或混合改动无法只同步一半时，直接运行 `scripts/build-and-install-macos.sh`，在重启后的安装包上实测目标路径。手工拷贝单个文件、只重启 worker、单测或源码断言都不能作为“已修复”的交付证据；这些只可用于临时排查。构建会把同一工作树里其他任务的未提交改动一并编入时，在交付说明中点名，不能当作没发生。
- 代理、协议和路由修复要用实际客户端或等价请求复现原场景，并通过本次修改后的运行实例重测。流式请求要读到终止事件，按请求核对命中的部署、实际尝试次数和响应结果。供应商专属改动要命中该上游实测，涉及重启时再核对新进程的健康和请求结果。
- 排查 AGY 中断先用会话 ID 对齐工具声明、`tool_choice`、会话步骤和路由记录；首轮尚无已确认清单时，不把参数报错归因于强制工具调用，也不凭网关 502 指认上游。修改桥接器后，用现有安装脚本构建并确认独立后台桥接进程已重启；Core 健康不代表桥接器已加载新版。用真实工具声明在临时目录复测报错、修正、单次写入、回读和正常结束；区分等价回放通过与原线程实际恢复。
- 界面验证优先使用 Computer Use 在后台操作已有窗口，先尝试从侧栏或标签页进入目标页面；不要仅因深链会激活应用就切到前台。后台无法完成时，允许短暂前置目标窗口，无需另行询问。验证后尽量恢复原焦点；若用户已切换应用，不再抢回焦点。构建、同步、重启仍在后台完成。
- 后台重启实测是默认动作，不是待批准事项：改动能由 devloop 承载时（`scripts/dev-loop-macos.sh`、`--check`、`scripts/restart-app.sh`、后台启动应用、读回客户端文档、curl 本机端点）直接执行，不逐次征询；停在那里等一句「要不要重启」只等于交付未实测。不把「未在运行中验证」当作合格交付。同样，交付说明不以「要不要我做 X / 是否需要 Y」收尾：能由源码、上游实现或本次实测裁决的，直接做或直接否掉，并写明依据；只有真正需要人做产品取舍且无法从既有约定推出的事项，才留作待定项。
- 提交前人工检查未跟踪文件和 diff 中的凭据、私有端点、provider/model 名、请求或任务 id、机器路径和抄入的配置。不要用 `--no-verify` 绕过已有检查。
- 上传前确认没有只存在于本地的残留工作：`git stash list` 无条目、`git branch -vv` 只有要推的分支、`git worktree list` 只有当前 checkout、`git remote prune origin` 后无过期的 remote-tracking ref。逐个判断残留是否还值得留下，值得的并进它该在的提交历史。`git fsck --lost-found` 里的 dangling 是已 drop 的 stash：仍需要的先捞回再 prune——不可达提交形式的 stash 仍是那份工作的第二份副本。
- 公开远端只用预期的公开或 noreply Git 身份：它记在每个克隆里，后来的提交改不了，所以要在对象存在之前检查。
- 排查 Codex 任务时先用精确 task/thread id 查看最近状态，再查对应 rollout 和窄时间窗日志；不要扫整个日志目录或 `~/.codex/sessions`。
