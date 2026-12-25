## [1.15.0] - 2026-12-25

### 修复与合并

- **#40 v5 通道图片输入（多模态）**：
  - `trae_v5.py` 新增当前轮图片采集与上传：复用 `trae_agent_v3.upload_image()` 的官方三步流程（`get_resource_upload_url` → PUT `Content-CRC32` → `commit_resource_upload_result`，按 `(uid, sha256)` 缓存），把 `{"type":"image","image_id":...}` 追加进 `user_message.messages`，正文带 `[Image #N]` 标记。
  - 支持 http(s) 以外仅内联 base64 PNG/JPEG/WebP/GIF；远程 URL 明确报 `AgentV3ImageError`（400），不再静默替换成 `[image attached]` 文本。历史轮次/旧 assistant 消息里的图片只保留占位，不重复上传；纯文本请求不触发上传。
  - 真机验证：`minimax-m4` 经 `/v1/chat/completions` 发送内联 PNG（数字 42），模型正确回答 `42`；红方块测试回答“红色”。
- **#41 旧 SOLO 通道（`llm_utils_chat`）稳定 4011 → 透明回落 agent-v3**：
  - 借鉴 Magpie 最新插件的 `onV3` hold 策略：某账号在旧 SOLO 通道首字节前返回 4011（SSE `event:error` 或 HTTP 级 4011）时，把该账号临时钉到 agent-v3 `create_agent_task` 并**同一请求重试**；成功后 1 小时内该账号的 CN SOLO 模型直接走 agent-v3（`TRAE_SOLO_V3_FALLBACK_TTL` 可调，默认 3600s）。
  - 覆盖 `/v1/chat/completions` 流式/非流式、`/v1/agent/chat`、`/v1/responses`、`/v1/messages`（流式经 `_SoloV3FallbackResponse` 惰性探测首帧并切换，非流式经 `trae_solo_chat` 回落）。
  - 真机验证：本机账号旧通道 4011 的 `glm-5.3` 现经回落返回 `OK`/`STREAM_OK`/`RESP_OK`，日志出现 `pinned to agent-v3 for 3600s`；随后请求不再撞旧通道。
- **#42 多智能体负载下 agent-v3 流内 4011 放大**：
  - **主动取消上游任务**：`trae_agent_v3.interrupt_task()` 调用官方 `POST /api/agent/v3/interrupt`（body `{"task_id": ...}`，真机验证返回 200）。`iter_deltas` 记录 `task_created.task_id`，在客户端断连/流异常/首字节前 4011 轮换前主动 interrupt，避免被放弃的任务继续占用账号；任务正常结束（`turn_completion`/`done`/工具调用完成）不会误取消。
  - **首字节前 4011 仅轮换一次**：`_turn_events` 先 interrupt 旧任务，再用新 `conversation_id` 对同一账号重试一次；第二次 4011 立即上抛并进入账号冷却，不再按 1 秒间隔反复重开放大；已输出正文/思考后的 4011 不重试，只 interrupt + 短冷却。
  - **账号 4011 递增冷却**：同一账号连续 4011 冷却 60s → 120s → 240s → 480s → 900s 封顶，同时 `POOL.pick` 因冷却自动改选其他账号。
  - **真正落实 `TRAE_MAX_INFLIGHT`**：此前 `/v1/chat/completions` 的 SOLO/v5/agent-v3 流式与缓冲路径未占用账号 inflight 槽，导致多子代理共享会话前缀时全部粘在同一账号。现在所有 SOLO/agent-v3/v5 响应生命周期内持有 `trae_hold_slot`/`add_inflight`，粘性账号饱和后 `POOL.pick` 自动解绑并分散到其他账号。
  - **chunked 终止修复**：客户端带 `Connection: close` 时也始终写 `0\r\n\r\n` 终止块，修复 Python `urllib` 流式读取报 `IncompleteRead`。
- **合并 PR #45（工具调用历史复用）**：
  - 合并 `NanaaaNya` 的 `codex/agent-v3-tool-history`：仅在账号/调用方/会话/模型/工具定义/消息前缀/上次返回调用完全匹配且末尾是完整工具结果时，引用上游 `history_id_list` 并只发送增量结果；其余按角色+调用 ID 换行发送完整对话。过期历史（4000105）回退一次。
  - 工具显示名优先沿用客户端原名（仅与 Trae 调度工具重名时加 `client_` 前缀）；按 `history` 帧区分 ToolSearch/DeferExecuteTool 调度阶段与最终回答，检索旁白不进入正文；只转发需要客户端执行的已声明工具调用；无工具请求不缓冲。
  - 回归：`test_agent_v3`、`test_agent_v3_gateway` 在合并后全部通过（新增工具历史匹配/失效/并行调用/命名用例）。

### 验证

- 新增 `test_issue_v115.py`（14 项）：v5 当前轮图片上传/历史图片不重传/远程 URL 拒绝/多图顺序/纯文本不调用上传；agent-v3 interrupt 请求体、首字节前 4011 中断+重试一次、输出后 4011 不重试、提前关闭/失败中断任务、正常完成不中断、连续 4011 冷却升级；`_SoloV3FallbackResponse` 切换与透传、4011 信封不自动重开。
- `test_issue_solo_groups.py` 新增旧 SOLO 4011 回落 agent-v3、成功钉住账号的两项用例，并更新业务码测试（4011 不再直接 429）。
- 本地全量回归：核心 253、单元 425、用量 64、HTTP 115、SOLO 52、打包 67（跳过 5）、面板 57/29 全部通过。

## [1.14.1] - 2026-12-22

### 修复 #39：设备绑定成功后 agent-v3 仍持续 4011

- **根因（已真机复现）**：agent-v3 `create_agent_task` 的 `conversation_id` 由 `session_scope + 显式会话/首条 user 文本` 确定性派生。一旦某个 `conversation_id` 在上游被卡住（请求中途断开、任务未正常收尾、或 keyless 调用时 scope 为空导致同一句测试消息永久映射到同一个 id），该会话之后发往任何账号的 `create_agent_task` 都会返回 `event:error code=4011`，与设备绑定、账号余额、设备号形状均无关。
  - 实测：同一账号、同一请求体，`conversation_id=695be9c9-…`（空 scope 派生）持续 4011；换一个新 scope 派生出的 `conversation_id` 立即返回 `OK`。
- **修复：4011 前自动换会话 id 重试一次**：
  - `trae_proxy.py` 新增 `_AGENT_V3_CONV_SALTS` 会话盐表与 `_agent_v3_effective_scope()` / `_rotate_agent_v3_conversation()`；`_build_agent_v3_body()` 用加盐后的 scope 派生 `conversation_id`。
  - 流式路径在收到首帧前的 `ProviderRateLimit`（agent-v3 `event:error 4011`）时：轮换该会话的盐 → 用新的 `conversation_id` 对同一账号重试一次；只有重试仍失败才冷却账号并返回 429。缓冲路径 `_trae_agent_v3_chat` 同样重试一次。HTTP 层 4011 至少轮换会话盐，下一次请求直接使用新 id。
  - 实测：空 scope 的“中毒”会话首轮 4011 → 自动轮换 → 同一请求返回 `OK`（日志 `agent-v3 4011 before output; rotating conversation_id and retrying`）。
- **修复 `publicKeyPEM` 丢失（issue 指出的第二处问题）**：
  - `trae_accounts.Account.to_desktop_dict()` 现在透传 `publicKeyPEM`；`trae_client._cn_device_material()` 额外读取 `deviceInfo.DevicePublicKey`，并在只有私钥时用 `_public_pem_from_private()` 从私钥推导公钥，不再误判缺公钥而重新生成密钥对导致 `20403 Token device not match`。
- **说明**：旧版 OAuth 账号（16 位 device_id + 32-hex machine_id）无需重新登录；`cn_chat_device()` 仍按 #37 规则把聊天头归一化为 15 位数字 + 64 位 hex（实测绑定后 agent-v3 接受该组合）。

### 验证

- `test_issue_fixes.py` 新增 `Issue39StickyConversationTests`（6 项）：`publicKeyPEM` 透传、私钥推导公钥、`deviceInfo.DevicePublicKey` 回退、4011 轮换会话重试成功、连续两次 4011 继续上抛、加盐后 scope 变化。
- 本地全量回归：核心 253、单元 399、用量 64、HTTP 115、SOLO 52、打包 67（跳过 5）、面板 57/29 全部通过。

## [1.14.0] - 2026-12-22

### 修复与新增

- **#38 4008 配额耗尽同请求换号与余额隔离**：
  - 会话粘性或轮转选中的账号在上游返回 `4008`（或 HTTP 429 quota）且尚未向客户端输出任何字节时，立即解绑会话亲和、记录 `quota_refused_at` 并冷却该账号（默认 1800s），在**同一次请求内**排除已失败账号并换号重试；全池均返回 `4008` 时才向客户端返回 HTTP 429 `quota_exceeded`。
  - `Account.ready()` 在 `quota_refused_at >= usage_updated_at` 或剩余积分 `<= TRAE_LOW_CREDIT_FLOOR`（默认 `0`）时跳过该账号，避免冷却到期后 0 分号再次被选回；`status()` 新增 `exhausted`。刷新拿到新鲜官方权益快照后自动解除 `quota_refused_at`。
  - `account_refreshable` 不再因 `ready() == False` 过滤掉 4008/冷却账号，确保耗尽号仍可手动或自动刷新余额。
- **#37 / #34 CN 设备绑定 JWT 换票（解决 4011）**：
  - `trae_client.py` 接入 `POST /trae/api/v3/oauth/ExchangeToken` + ECDSA P-256 `DeviceProof`（DER 签名 base64，`\n` 连接 6 段消息），优先按 `en1oxy7wnw8j9n`（SOLO_PC）与 `ono9krqynydwx5`（IDE_PC）尝试绑定；桌面导入账号优先复用本机 `Trae CN` 客户端的 `icube-dc:<holderId>` 私钥与 `telemetry.machineId`；失败时回落旧换票接口并保留生成的设备材料。
  - `trae_fingerprint.py` 新增 `cn_chat_device()`，统一将 CN 请求头归一化为 **15 位数字 `device_id` + 64 位 hex `machine_id`**（`trae_client.py`、`trae_proxy.py`、`trae_agent_v3.py`、`trae_oauth.py`、`trae_v5.py` 共用）。
  - `trae_accounts.py` 持久化 `device_id` / `machine_id` / `privateKeyPEM` / `publicKeyPEM` / `deviceBound` / `deviceProofUsed` 等字段。
- **#28 积分明细列表与余额变更历史**：
  - `trae_accounts.py` 新增 `credit_packs()` / `credit_snapshot()`，兼容 CN credits 与 INTL USD 双口径，解析 `user_entitlement_pack_list` 的总额、已用、剩余、状态（有效/已用完/已过期）与构成。
  - `trae_proxy.py` 接入 `GET /accounts/credits/grants` 与 `GET /accounts/credits/usage` 真实数据；刷新积分时记录官方 `used` 正增量到 `usage/credit-history.jsonl` 生成日消耗趋势，累计消耗取官方 `usage_summary.consumed_amount`。
  - `dashboard.html` 账号行新增「明细」弹窗，展示剩余/累计消耗/累计发放/最近将过期 4 卡片、利用率条、权益包筛选/搜索/排序与手动刷新。
- **#20 接入 v5 / harness 推理通道**：
  - 新增 `trae_v5.py`，支持 `minimax-m4`、`minimax-m3.1-flash`、`qwen-3.6-plus`、`glm-5.4` 等 10 个新模型（`/v1/chat/completions`、`/v1/agent/chat`、`/v1/responses`、`/v1/messages` 均打通；可用 `TRAE_V5_DISABLE=1` 关闭）。
  - `trae_catalog.py` 将 v5 模型标记为 `available=true`、`catalog_only=false`、`solo_transport="v5"`；受套餐限制的模型由上游返回对应权限错误（如 Free 套餐下返回 `1005 plan:5`）。
- **面板实时自动刷新积分**：
  - 推理成功写账后按账号防抖后台刷新官方余额（`TRAE_CREDITS_AUTO_REFRESH` 默认 `1`，`TRAE_CREDITS_REFRESH_DELAY=1.2s`，`TRAE_CREDITS_REFRESH_MIN_INTERVAL=8s`）。
  - `dashboard.html` 账号列表轮询间隔调整为 **5s**，打开/刷新页面或余额超过 15s 未更新时自动调用 `/accounts/credits`；切回标签页/窗口聚焦立即刷新；积分明细弹窗打开时同步实时更新。
- **修复本地上下文预算误拦（975503 + 32768 > 1000000）**：
  - `estimate_context_tokens()` 将内联 `data:image/...;base64,...` 按固定 `1200` tokens 估算（不再把 base64 字符串当作数十万文本 token），并将非 CJK 字符估算系数从 `0.3` 调整为 `0.25`（~4 chars/token，贴近实测 `prompt_tokens`）。
  - `agent-v3` / `v5` 原生通道下，当估算 prompt 小于预算而客户端 `max_tokens` 输出预留使总和超出时，自动将预留夹紧到剩余预算（`clamp_reserve=True`）而非直接 400 中断；传统 SOLO/raw 通道仍保持严格拒绝语义。

### 验证

- 新增 `test_issue_fixes.py`（20 项）：覆盖 #38 换号/隔离/低额门槛、#37 设备号归一化与 P-256 `DeviceProof` 验签/持久化、#28 双口径积分包与变更历史、#20 v5 路由/目录/SSE 汇总、本地上下文预留夹紧与 base64 图片估算。
- 更新 `test_issue_risk.py`（4008 换号语义；Anthropic 流式响应头发出后保持不重开）、`_test_issue_usage.py`（适配 `_handle_agent_solo_attempt`）。
- 本地全量回归：核心 253、单元 393、用量 64、HTTP 115、SOLO 52、打包 67（跳过 5）、面板 57/29 全部通过。

## [1.13.1] - 2026-12-22

### 修复：缓存命中与积分消耗审计

- **旧 SOLO `llm_utils_chat` 补会话/请求标识**：请求体现在带稳定的 `session_id`（API Key 作用域 + 显式会话 ID，缺省用首条 user 消息；同一对话跨轮次、工具回灌、重试保持不变）和每请求唯一的 `request_id`。此前两者都缺失，Trae 把每轮当成新对话，前缀缓存不连续且用量明细碎片化。
- **SOLO Chat / Agent 增加前缀账号亲和**：没有显式 session id 时按前两条消息前缀 + API Key 作用域粘住同一账号（与 raw 通道一致），不再每轮在多账号间轮转导致 prompt cache 失效；显式会话 ID 仍然优先并保持按 Key 隔离。
- **Agent v3 前缀缓存稳定性**：同一对话复用稳定的 `conversation_id`（按作用域 + 显式会话/首条用户消息派生；`session_id` 每轮新生成），`render_context.variables.current_time` 固定为当日零点（`date` 仍按当天），避免秒级动态时间出现在长 transcript 前导致整段前缀缓存失效。
- **缓存命中解析统一**：新增 `trae_usage.py`，只从 prompt 侧字段（`prompt_cache_hit_tokens` / `cache_read_input_tokens` / `cached_tokens` / `prompt_tokens_details` 内同名字段）提取命中数；忽略 `completion_tokens_details` 中同名计数；非法/负数/布尔/小数视为未知；同一 usage 同时存在占位 0 与真实嵌套值时取最大值，不再让占位 0 覆盖真实命中。
- **不再伪造 0% 命中**：`trae_usage_to_openai()` 在上游未报任何有效 cache 字段时不再写入 `prompt_tokens_details.cached_tokens = 0` / `cache_read_input_tokens = 0`；显式有效 0 仍按已知 0 记录。OpenAI usage、Responses `input_tokens_details`、Anthropic `cache_read_input_tokens` 与统计层口径一致。
- **Agent v3 / SOLO 用量保留与合并**：Agent v3 `token_usage` 保留全部缓存别名（含 `cached_tokens` / `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` / 嵌套 details）、`credits`、`billable`、思考 token，并合并同一响应里多个 `token_usage` 帧而不是后帧覆盖前帧；SOLO `token_usage` 同步保留 reasoning/cache 创建/credits 等字段，流式与非流式记账一致。

### 验证

- 新增 `test_cache_accounting.py`（10 项）：多别名/嵌套/占位 0 覆盖/非法值/仅 completion 侧字段的缓存解析矩阵；OpenAI / Responses / Anthropic 出站命中口径；SOLO 与 Agent v3 的 `session_id` / `conversation_id` / `request_id` 稳定性及同日前缀字节稳定。
- 本地完整回归：核心 253、单元 373、用量 64、HTTP 115、SOLO 52、打包 67、面板 57/29 全部通过。

## [1.13.0] - 2026-12-21

### 新增

- #35：接入官方 agent-v3 通道（`POST https://api5-normal.mchost.guru/api/agent/v3/create_agent_task`），`deepseek-v4.1-flash-1214`（显示名 `DeepSeek-V4.1-Flash-1214`）默认走该通道，获得 1,000,000 上下文、128,000 最大输出、原生工具调用与图片输入。旧 SOLO `llm_utils_chat` 降级路保留（`TRAE_AGENT_V3_DISABLE=1` 可强制回退）。
- 请求体按 Trae 客户端协议做 AES-256-GCM 加密：`key = BASE_KEY` 前 8 字节与随机 `x-request-pin` 盐异或，`x-requested-at` 作 AAD；新增纯 Python AEAD 实现（通过 NIST 向量与随机交叉校验），本地有 `cryptography`/`pycryptodome` 时自动加速。
- 原生 MCP 工具声明：客户端的函数工具转换为 `mcp_tool_list`（`server_name: client`、`full_label: client_<name>`、`input_schema`）与 `mcp_tool_name`；上游 `run_mcp` 包装（含分片参数、`client_<name>` 标签）还原为 OpenAI `tool_calls`，支持并行与工具结果回灌。
- 图片输入：按官方 IDE 三步流程（`get_resource_upload_url` → `PUT` 带 `Content-CRC32` → `commit_resource_upload_result`）以执行任务的同一账号上传，按 `(uid, sha256)` 缓存 `image_id`（`override_resource_id` 优先）。支持 PNG / JPEG / WebP / GIF 内联 data URL。
- 历史图片与本轮新图隔离：只把末尾连续 `role=user` 消息段内的图片保留 `[Image #N]` 并放进 `user_input.messages` / `query`；更早轮次、assistant/tool 消息内的图片只保留文字占位 `[历史图片（早前轮次已发过，本轮未重新附上）]`，不再上传、不重传。纯文字续轮、工具结果回灌轮次均不会把旧图当新图。
- 模板变量与字段对齐：`agent_type=function=solo_agent`、`mode_type=2`、`is_solo_mode=true`、`session_type=side_chat`、`permission_profile_id=auto_approval`、`reasoning_effort_level` 归一化（`light`/`high`/`extra_high`）、`extra={auth_token, user_scope:"marscode"}`；固定关闭 `enable_chat_memory_user_config` 与 `enable_cloud_memory_client_config`，避免大上下文被 `chat_memory` 挂起后静默 `task_completion=false`。
- 通道接线：`/v1/chat/completions`（流式增量 / 非流式）、`/v1/agent/chat`、`/v1/responses`、`/v1/messages`（Anthropic）及账号「测试」探针均可路由到 agent-v3；`/v1/models` 中该模型展示 `context_window=1000000`、`max_output_tokens=128000`、`supports_vision=true`、`reasoning_efforts=[light, high, extra_high]`。
- 目录快照：`deepseek-v4.1-flash-1214` 的 `max_tokens` 128000、`prompt_max_tokens` 872000、`context_window` 1000000、`max_turn` 100000、`groups` 含 `solo_agent` / `solo_agent_remote`，并标注 `solo_transport=agent_v3`。
- 业务错误映射：agent-v3 SSE `error` 事件 4008/4011/4015/4019 保持终止类处理；4026（上下文超限）与 4000104（文档过大）映射为 HTTP 400；`task_completion=false` 且无内容时返回 502 而非空成功。

### 验证

- 新增 `test_agent_v3.py`（23 项：NIST GCM 向量、纯 Python 与原生后端交叉校验、请求体加密/解密、上传三步与缓存、历史/本轮图片矩阵、工具映射、SSE 文本/思考/并行工具/错误/静默失败）与 `test_agent_v3_gateway.py`（11 项：流式/非流式 OpenAI 端点、Responses/Anthropic/agent 入口、工具聚合、401 刷新后 token 重建、图片上传账号一致、错误映射）。
- 本地完整回归：核心 253、单元 363、用量 64、HTTP 115、SOLO 52、打包 67、面板 57/29 全部通过。

## [1.12.0] - 2026-12-21

### 新增

- #36 / #35（部分）：接入 `deepseek-v4.1-flash-1214`（显示名 `DeepSeek-V4.1-Flash-1214`），CN 目录 20 → 21 个对话模型。该模型只在 SOLO 组下发，走 `solo_agent_remote` 且请求体不带 `config_name`（带上会被上游回 4001）；兄弟模型仍按原样携带。官方 Max 的 agent-v3 `create_agent_task` 通道（1M 上下文 / 128k 输出 / 看图）不在本版本内。

### 修复

- #25（问题 2）：`/accounts/import` 导入或覆盖更新账号后自动拉取一次额度与订阅计划并落盘，响应新增 `creditsRefreshed`（成功刷新的 uid 列表）；新号导入后面板直接显示余额，不必再手动点刷新。单号拉取失败只记 WARN，不影响导入结果，跳过的重复账号不会重复拉取。
- #25（问题 3）：面板总额度改读后端真实字段 `limit` / `total`（旧快照兼容 `size`），个人与共享额度合并计算；总览「总积分」同样按合并后的总额度汇总，不再只显示剩余积分。
- #25（补充）：导入行缺少 uid 时先从 access token 的 JWT 载荷读取账号 ID（`data.id` / `uid`），WorkBuddy 导出的 `refreshToken` 驼峰字段也可识别；读不到时才回退到 token 哈希生成的合成 uid，避免拿到好 token 却因假 uid 被上游拒绝。

### 验证

- 本地完整回归（核心 253、单元 329、用量 64、HTTP 115、SOLO 52、打包 67、面板 57/29）与 Python 3.11 / 3.13 / 3.14 CI 通过；新增导入额度预热、JWT 派生 uid、额度字段归一化回归用例。

## [1.11.0] - 2026-12-14

### 修复

- #32 / #33：上游业务码 4011（限流）映射为 HTTP 429 `rate_limited`，不再兜底成 502；4011 与 4008 命中后冷却命中账号（60 秒 / 30 分钟），不再把持续撞墙的账号继续发往上游。终止类错误仍不换号、不重试。
- #24：本地上下文预算改为按 token 估算（CJK 0.6、非 CJK 0.3 token/字符），不再拿 UTF-8 字节数与 token 上限比较——中文场景此前约严 5 倍。
- #25：账号「测试」从目录选取真实可用模型，国内 SOLO 模型走 SOLO 通道；不再硬编码已下线的模型名导致所有账号恒 400。
- #23：SOLO 缓冲回放的流式 delta 补上 `reasoning_content`；SOLO 用量行记录请求档位与实际下发档位；`usage_ctx` 同时读取 `reasoning_effort_level`（内置模型）与 `reasoning_effort`。
- 风险记账对轻量账号对象安全：记账异常只记日志，不再中断响应。
- #31：批量签到的旧 1 秒间隔钳到 25 秒安全下限；单账号领取在上游静默丢单或状态滞后时等待后补领一次，不再把「接口 success」当成已签到。
- #29：OpenCode 一键配置的 `models` 改为按模型 ID 索引的对象映射（并带 `limit`），此前数组形式被 OpenCode 忽略，配置不生效。

### 验证

- 本地完整回归（核心 253、单元 316、用量 64、HTTP 112、SOLO 52、打包 67、面板 55/29）与 Python 3.11 / 3.13 / 3.14 CI 通过；限流冷却、预算估算与账号测试探针均有离线回归。

## [1.10.0] - 2026-12-14

### 新增

- #26：`/v1/chat/completions` 的 SOLO 模型改为增量流式，正文分片到达即下发，空闲期间发送心跳，客户端断连关闭上游；显式 `/v1/agent/chat` 仍走聚合回放。
- #22：SOLO 请求在提供显式会话 ID 时复用同一账号，并透传上游提示缓存读取量，区分「未上报」与「明确为 0」。

### 修复

- 增量流式在首个上游分片前不发送 SSE 响应头：首帧失败保留 HTTP 状态与业务码（4015/4019 → 403，4008 → 429）。
- 流中失败以错误帧加 `[DONE]` 结束；客户端断连按已产出的上游用量记一行，不重复记账。
- 帧顺序恢复为 OpenAI 约定：结束帧在前，用量帧（`choices: []`）作为最后一个数据帧。
- 会话亲和按 API Key 隔离（含重开路径），两个 Key 不会因相同会话 ID 或相同消息前缀被固定到同一上游账号。
- 提示缓存计数只读取提示侧字段；畸形 `metadata` 不再让会话键提取抛错。

### 验证

- 本地完整回归、Python 3.11 / 3.13 / 3.14 CI 与 Node 面板回归通过；增量流式、首帧状态、断连记账、亲和隔离与缓存计数均用本地 HTTP 与模拟上游验证。

## [1.9.0] - 2026-12-07

### 新增

- #21：`/v1/responses` 将国内 SOLO 模型路由到 SOLO 上游，替代会返回 4023 的 IDE raw 通道。支持 JSON 与流式 SSE、函数工具与自由格式工具，工具结果可用原 `call_id` 回传；多轮历史放在 `input` 中，`previous_response_id` 明确返回 400。
- SOLO 流式响应先发送首个文本分片；工具参数完整聚合并通过 JSON 校验后才下发，截断或非法参数以失败终态结束，不产生可执行的空调用。

### 修复

- SOLO 图片限额改为服务端配置：默认单图 5 MiB、整次请求 10 MiB（按 Base64 解码后字节计），可通过 `TRAE_SOLO_MAX_IMAGE_BYTES` / `TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES` 调整；错误信息区分单图与累计超限，Compose 默认透传这两个变量。
- SOLO Chat 与 `/v1/responses` 统一执行 CN 区服绑定：绑定国际出口的 Key 调用任何 SOLO 模型都会返回 400，不再静默走 CN 传输。上游 `4008` / `4015` / `4019` 保留业务码，分别返回 429 与 403，而非笼统 502。
- 上游用量的畸形字段不再中断 SOLO 流：按缺失记账，正文与终态事件照常完成。
- 启动端口探测只把本网关的 `/health` 认作已有实例。此前同机其它反代（如 wb-proxy）也带 `accounts` 字段，会被误报「已在运行」或导致绑定失败退出 1；现在明确报告占用端口的程序并给出排查命令。
- Windows 启动器显示并回传真实退出码，附带 `faulthandler`；控制台关闭/注销/关机与 Ctrl+C 会记录停止原因。

### 验证

- 本地完整回归、Python 3.11 / 3.13 / 3.14 CI 与 Node 面板回归通过。SOLO Responses 路由、工具回传、图片限额、端口探测均用本地 HTTP 与模拟上游验证；未用生产账号做端到端联调。

## [1.8.0] - 2026-12-05

### 修复

- #15 / #17：停用仍签到开关持久化，手动与定时签到遵守账号例外。停用账号不会恢复推理和其他维护任务资格。
- #16 / #17：签到徽标与上游确认状态一致；按服务端日期判断，重启可恢复，跨日不会把历史记录显示成今天已签到。

### 实时目录（#18 / #19）

- `/v1/models` 默认提供本区域的已知网关模型（快照与本地可用性），不读取上游账号目录、不改变推理路由。
- 面板模型库读取同区域官方实时目录，仅供诊断：新增模型标为 `catalog_only`；分组遗漏不代表模型下线，畸形或空目录回退本区域快照。实时结果按账号凭据隔离且不落盘。
- `?include_unavailable=1` 与 `/models/available` 需要面板会话。实时请求只使用该区域明确允许的 HTTPS 主机，不跟随重定向。

## [1.7.2] - 2026-11-23

### 修复

- #13 / #12：SOLO 流式响应在结束帧与 `[DONE]` 之间发送真实上游用量；未报告用量时不伪造。
- #14：SOLO 保留 `user` 消息中的内联 Base64 图片。限 PNG、JPEG、WebP、GIF，单图解码后 5 MiB、每请求 10 MiB；外链和不支持的格式返回 400。
- 两组 SOLO 流式用量及图片转发用本地 HTTP 和模拟上游验证，新增回归纳入 CI。

## [1.7.1] - 2026-11-21

### 修复

- SOLO 通道按模型所属分组选择 `function`。上游 `llm_utils_chat` 的 `solo_work_remote`（18 个）与 `solo_agent_remote`（20 个）模型集合不通用，`Doubao-Seed-Code`（显示名 Seed-Code）和 `qwen3.8-flash` 只在 agent 组。旧实现对所有模型统一发 `solo_work_lite`，这两个模型必被上游拒绝：`4001: We're sorry, the param is invalid`——错误文案容易被误判成 `max_tokens` / `messages` 问题，实际是模型与 function 不匹配。
- #10 补齐上述两个模型的目录别名和 `-solo` 入口，保留 Key 白名单规则，并检查模型封禁、上下文与出口绑定。
- #11 Trae 上游明确返回业务码 4015 / 4019 时终止本次请求，不再刷新凭据、换号或重开流；仅按对应冷却策略记录命中账号，普通 401 / 403 的处理保持不变。
- 上游配额耗尽（4008）不再误回 HTTP 502 或在 SSE 中反复重开。未发响应头时返回 429，已建 SSE 时发对应协议的错误终态；不冷却或换号。
- 新增 SOLO、风控与上游配额离线回归，纳入 CI；未使用真实账号触发风控。

## [1.7.0] - 2026-11-18

### 新增

- 合并经修复复审的 Qoder CN 第三上游（PR #8），仅通过显式 `qoder/<key>` 路由 Chat Completions，不抢占既有 Trae 模型。目录支持单区/合并视图，遵守 Key 与模型策略；Responses / Messages 明确返回不支持。
- 默认无配置时不读取桌面状态、不访问新上游。env 模式要求 TOKEN / UID / MACHINE_ID 三项完整；Windows 桌面只读导入须显式 QODER_DESKTOP_IMPORT=1，AES-GCM 路径额外需要可选 pycryptodome，核心 env 协议仍仅用标准库。

### 修复

- 接入统一模型封禁、Key 白名单、CN 出口约束、日配额与本地上下文预算；禁用开关覆盖显式请求，不因禁用或失败回落 Trae。
- 修复通用 Key 日配额读取10秒看板缓存导致连续请求超限仍放行：配额判断改为读取最新本地用量。
- 规范 Qoder 成功/错误记账为 canonical model + provider + CN realm + key/request id；保留真实流式用量，失败不再计成功。
- 流式首帧前错误保留 HTTP 状态，截断/空/非法 SSE 明确失败，客户端断连关闭上游；聚合分片工具调用并验证完整参数，截断不伪造可执行调用。
- 限制上游响应大小、脱敏错误，模型缓存按凭据指纹隔离；移除 fork 专用同步脚本，补 CI 与镜像资源自检。

### 验证与边界

- 新增适配器与真实本地 HTTP 隔离回归；不读取真实账号、不访问实际提供方。上游实时模型可用性以配置账号目录为准，不宣称已做真实账号端到端登录。
- #9 企业版仍缺少实际数据，继续保持开放；本版不虚构 Enterprise/SaaS 支持，保留 v1.6.1 的个人协议隔离。

## [1.6.1] - 2026-11-16

### 问题修复与支持范围

- 针对 #9，明确 Enterprise/SaaS 与个人 CN/INTL 为独立协议；增加账号类型识别及导入、加载、刷新、OAuth、raw/SOLO 的个人协议隔离。已知企业凭据不会回落到个人版默认主机，不会写入个人账号池。
- 修复 refreshToken 管理入口把未知/企业 realm 默认为 cn，以及鉴权头异常被内置 fallback 吞掉的问题。
- OAuth 授权页隐藏企业登录；面板、README 和 [企业版说明](docs/ENTERPRISE.md) 明确当前未实现企业租户代理。#9 的完整企业支持需求仍保留开放，不能把本次隔离修复视为企业端到端验收。
- 新增纯标准库账号类型辅助模块与企业隔离回归，保留协议客户端不可导入时的个人账号内置 fallback；镜像打包自检与 CI 同步覆盖。

### PR 审查

- PR #8（Qoder 第三上游）经隔离 AST/mock 复现存在模型/配额预检绕过、禁用开关失效、同名路由抢占、流式错误/成功重复记账、用量丢失及非流式工具调用丢失；已提交 changes requested，本次不合并、不打包未验收通道。

## [1.6.0] - 2026-11-12

### ✨ 新增功能

#### 浏览器 OAuth 登录

- 新增浏览器 native_ide + S256 PKCE 授权登录（CN / INTL），本机随机端口回调、面板会话绑定、一次性授权码交换、取消、过期及脱敏状态查询。
- 新增远程浏览器/容器部署的回调地址粘贴完成入口；移除旧设备授权探测，保留桌面、JSON 和 refreshToken 导入。
- OAuth 凭证先原子落盘再报告成功；重新登录保留账号启停、权重及路由配置；登录设备密钥与设备标识随账号持久化并用于后续请求。
- 新增隔离 OAuth 协议、真实本地 HTTP 和前端状态机回归，无真实账号登录；说明见 [docs/OAUTH.md](docs/OAUTH.md)。
- 安全约束：`state`/`login_trace_id` 双重绑定且单次消费，回调仅接受对应会话的 `127.0.0.1` 回环监听，交换与用户信息仅允许各区域官方主机，公共状态接口不返回任何令牌、PKCE verifier 或私钥。

## [1.5.1] - 2026-11-11

### 问题修复

- 修复添加账号读取不存在的 OAuth state 导致断连；不支持的设备授权返回 501 JSON，面板提供桌面凭证、JSON 和 refreshToken 三种真实导入入口（#2）。
- 修复桌面/JSON 导入返回结构不匹配、显式路径被忽略、macOS/Linux 凭证路径不正确及扫描结果被前端误过滤（#5）。
- 修复成功请求缺失 usage 时漏记、SOLO 未记账、未知缓存命中被算成 0%，以及用量统计日期窗口和日志路径不一致（#6）。
- 模型上下文配置实现持久化、读取/清除和模型列表回显，并在 raw/SOLO 入口实施本地 UTF-8 保守预算准入；不截断历史，不伪造上游窗口参数（#6）。
- 管理 POST 在执行前检查面板会话；SOLO 不再回退使用禁用账号，补齐成功/失败记账及配置预算检查。
- 修复所有 5 个 shell 启动/防火墙脚本的 Git 执行位；镜像增加脚本 chmod 和运行资源完整性检查（#4）。

### 运行参数与回归

- 每号默认并发由 8 调整为 2；后台签到默认错峰 45~120 秒，定时窗口增加 0~25 分钟抖动，保留手动同步接口短间隔兼容。
- 新增账号导入、上下文、用量、HTTP、SOLO、调度、前端和打包回归；CI 覆盖 Python 3.11 / 3.13 / 3.14。
- 本机离线回归：基线 240 项、上下文/桌面/调度 84 项、用量 64 项、HTTP 95 项、SOLO 52 项、前端 53 项、打包 63 项通过；Windows 下 5 项 POSIX 文件执行位检查跳过。

## [1.5.0] - 2026-11-09

### ✨ 新增功能

- **全新看板 UI 重构**：移植自包含单页 CPAMC 动效系统与仪表盘，支持流式吞吐监控、折线/柱状图表实时渲染。
- **路由与算力编排工作台**：新增账号编排优先层（Tiers）、调度策略（轮询 / 加权轮询 / 优先填满）、会话亲和性管理及模型决策实时命中预览。
- **深度用量统计分析**：单次日志扫描计算 6 大核心 KPI、Top 账号/提供商/模型贡献排行、近 24 小时缓存命中走势与 365 天活跃热力图。
- **多语言（i18n）动态切换**：新增国际化包结构，支持中/英双语无刷新即时切换。
- **Trae 业务深度适配**：完美融合国际版额度预警与自动降级至国内版备用模型，以及网关配置快照一键备份与恢复。

## [1.4.3] - 2026-11-05

### 问题修复
- SOLO 通道 device_id / machine_id 缺省值改为按账号 UID 派生，避免多个部署共用同一硬编码设备导致 4017 风控。
- 账号级 extra.device_id / machine_id 仍然优先。
- 版本号升级到 **1.4.3**。

## [1.4.2] - 2026-11-05

### 🐛 问题修复

- SOLO 通道（Agent 模型）遇到上游 `progress_notice` 的字符串 data 帧时抛
  `AttributeError: 'str' object has no attribute 'get'`，请求 502（实测 kimi-k3 连续 8 次失败 4 次）。
- 带 `tools` 的请求统一回 4001：上游 `FunctionDefinition.tools[].function.parameters` 要 string，
  网关直接送 OpenAI 的 dict。

### ✨ 新增功能

- SOLO 通道支持工具调用：上游 `tool_calls` 增量帧按 index 聚合，回填标准 OpenAI
  `tool_calls`（非流式）与 `delta.tool_calls`（流式），`finish_reason` 相应改为 `tool_calls`。
- SOLO 通道支持多轮工具往返：保留 `assistant.tool_calls` 消息，并给 `tool` 回执补上
  `tool_call_id` + `name`（name 由历史 `assistant.tool_calls` 的 id→name 映射）。
  修复第二轮回灌时报 `4027 tool_call_id is not found ... tool name: ''`。
- 工具调用严格校验：`arguments` 必须是**完整 JSON 对象**（截断/畸形直接报错，不自动修复）；
  上游 `finish_reason` 不是 `stop`（如 `length` 截断）时不再包装成可执行的 `tool_calls`。

### ✅ 测试

- `_test_trae.py` 新增 [6] SOLO 通道分组：非对象 data 帧、tools.parameters 归一、
  tool_calls 聚合、工具消息保留与各类缺字段报错，共 26 项断言。

- 版本号升级到 **1.4.2**。

## [1.4.1] - 2026-10-23

### 问题修复
- 账号测试不再使用非法 model=auto，CN/INTL 分别选择合法 raw 模型。
- 账号池装载时清理已过期冷却，避免 no usable account。
- 统计页补齐卡片、图表和热力图动效；日期区间可交互切换。
- 版本号升级到 1.4.1。

## [1.4.0] - 2026-10-23

### 新增功能
- 接入 Trae SOLO 纯 HTTP 通道：/api/agent/v3/llm_utils_chat。
- /v1/chat/completions 自动识别 20 个 SOLO/Agent 模型。
- 新增 /v1/agent/chat 显式入口，支持流式与非流式。
- 新增统计概览：KPI、Top 账号/提供商、365 天热力图、缓存窗口和趋势图。
- 版本号升级到 1.4.0。

## [1.1.5] - 2026-10-22

### ✨ 新增功能

- 模型页区分「网关可用」与「仅 App」：官方客户端目录存在、但 raw_chat model_list 未返回的模型不再标成「不可用」。
- 模型页统计改为「网关可用 N 个 · 仅 App M 个」。
- 前端按 upstream_key/id 去重，避免同一模型出现两行。
- 工具提示明确说明：官方 App 可见、网关 raw_chat 未接入、直接请求会 4023。

### 🐛 问题修复

- 修复国内版账号可在 App 使用、但看板显示「不可用」的误导。
- 修复 DeepSeek-V4-Flash / V4.1-Flash 等目录模型的状态文案不准确。
- 修复模型目录与动态清单叠加时可能出现重复行的问题。

### 🎨 体验优化

- 「仅 App」模型不再整体变灰，保留完整参数/价格/能力信息。
- 模型页统计更贴近真实：5 个网关可用 + 20 个仅 App。

### ⚠️ 其他变更

- 版本号升级到 **1.1.5**。
- 网关仍只支持 raw_chat 模型；仅 App 模型需要 Agent 通道，当前未接入。
## [1.1.4] - 2026-10-22

### ✨ 新增功能

- 账号页标题旁新增「总可用积分 899.61」，一眼可见。
- 积分汇总保留两位小数，不再把 899.61 截断为 899。

### 🐛 问题修复

- 修复账号页只有单个账号行显示积分、没有汇总入口的问题。
- 修复 `/credits/summary` 的 `by_realm` / `totals` 使用整数截断的问题。

### 🎨 体验优化

- 账号池始终展示国内版 + 国际版，区域徽标区分。
- 总积分、签到积分、套餐三个信息分层显示。

### ⚠️ 其他变更

- 版本号升级到 **1.1.4**。
## [1.1.3] - 2026-10-22

### ✨ 新增功能

- 账号行显示「总积分」：直接读取 Trae v2 `ide_user_ent_usage` 的 `usage_summary`。
- 总积分 = `total_amount - consumed_amount`（当前实测 900 - 0.39 = 899.61）。
- 保留签到积分与套餐展示，不再把签到积分误当总积分。
- 账号池同时显示国内版与国际版账号，不再只显示当前区域。

### 🐛 问题修复

- 修复只读取本地 entitlement、看不到 Trae 总可用积分的问题。
- 修复国内版使用 v1 entitlement 缺少 `usage_summary` 的问题；CN 改用 v2。
- 修复积分汇总把 899.61 截断成 899 的问题，保留两位小数。
- 修复账号池被当前视图过滤、国际版账号不显示的问题。

### 🎨 体验优化

- 账号行格式：`总积分 899.61 · 签到 100 · 免费`。
- 刷新权益覆盖双区全部账号。

### ⚠️ 其他变更

- 版本号升级到 **1.1.3**。
## [1.1.2] - 2026-10-22

### ✨ 新增功能

- 账号积分真实刷新：`/accounts/credits/fetch` 现在调用 Trae `fetch_usage` / `fetch_entitlement` 与国内版签到状态。
- 账号行显示签到积分、套餐、剩余/上限/已用额度。
- `/credits/summary` 增加 `checkin` / `checkin_at` 字段。

### 🐛 问题修复

- 修复「刷新权益」实际调用签到任务、从未刷新积分的错误。
- 修复 `Account.fetch_credits()` 只读本地快照、不请求上游的问题。
- 修复账号页 `credits` 字段缺失，导致积分显示不出来的问题。
- 修复刷新后上游 entitlement 未写回账号、重启后又变回旧值的问题。

### 🎨 体验优化

- 刷新按钮显示成功/失败账号数量与首个错误原因。
- 国际版无签到接口时仍展示套餐/额度，不误报失败。

### ⚠️ 其他变更

- 版本号升级到 **1.1.2**。

## [1.1.1] - 2026-10-20

### ✨ 新增功能

- 更新检测改为页面加载强制刷新，避免 6 小时缓存挡住新 Release。
- 后端检查缓存缩短为 5 分钟；顶部徽标与设置页会更快出现更新提示。

### 🐛 问题修复

- 修复 1.1.0 中自动检查命中旧缓存、发布新版本后不能立即提示的问题。

### 🎨 体验优化

- 更新提示与一键更新流程保持同一入口，减少等待。

### ⚠️ 其他变更

- 版本号升级到 **1.1.1**。

## [1.1.0] - 2026-10-20

### ✨ 新增功能

- 看板自动检测 GitHub 最新 Release，有更新时顶部显示「有新版本 → 一键更新」。
- 设置页「运行信息」增加一键更新按钮，展示当前版本与目标版本。
- 一键更新流程：下载 release tarball → 安全解压 → 自动备份 → 替换代码 → 自动重启网关。
- 更新完成后页面自动轮询 `/health`，版本一致后自动刷新。
- 更新失败时保留 `update.log` 与 `update-backups/update-*.tar.gz`，可手动回滚。
- Docker 部署检测：容器内拒绝自更新，提示使用 `docker compose pull`。

### 🐛 问题修复

- 修复 GitHub tarball 下载 `415 Unsupported Media Type`：改用 `application/vnd.github+json`。
- 修复更新检查没有返回 `tarball_url`，导致无法一键下载的问题。
- 修复看板顶部更新徽标只能跳 Releases、不能直接更新的问题。

### 🎨 体验优化

- 更新按钮显示目标版本号；下载、重启、完成都有状态提示。
- 更新包解压排除 `accounts/`、`usage/`、`.git/`、`update-backups/`，不会碰账号数据。
- 更新前自动生成 tar.gz 备份，更新日志写入 `update.log`。

### ⚠️ 其他变更

- 版本号升级到 **1.1.0**。
- 更新源固定为 `shuishuipingan/trae2api-hub` 的 GitHub Release。

# Changelog

所有重要变更都记录在这里。版本号遵循 [Semantic Versioning](https://semver.org/)。

## [1.0.0] - 2026-10-19

### ✨ 新增功能

- 国际版直连：使用当前客户端版本头 + `Authorization: Bearer`，不再依赖 Trae 桌面版、调试端口或 Agent 桥。
- 双区账号池：国内版 / 国际版独立选号、权重、冷却、会话亲和与自动换区。
- 模型目录：国内 25 个 / 国际 10 个，保留官方展示名、上下文、最大输出、思考档位与 Free / 升级标记。
- API Key 治理：模型白名单、每日请求上限、每日 Token 上限，超限返回 429。
- 额度预警：`/quota` / `/v1/quota` 暴露 `notify_usage` 剩余额度，面板顶部与账号行告警。
- 自动降级：额度耗尽或模型需升级时自动切换备用模型/出口，响应头 `X-Trae-Degraded`。
- 按 Key 图形化用量页：Token 趋势、模型分布、缓存命中率、平均延迟、日配额进度与最近请求。
- 配置备份 / 恢复：`/config/export` 与 `/config/restore`，恢复前自动写回滚备份。
- Docker / GHCR：多架构镜像（linux/amd64 + linux/arm64），Compose 一键部署。
- 8 页签玻璃拟态看板：总览、账号池、模型库、数据指标、Key 用量、维护任务、运行日志、设置。

### 🐛 问题修复

- 修复国际版旧版本头导致的 `4015`。
- 修复国际版使用 `Cloud-IDE-JWT` 导致的 `4023 model_unknown`。
- 修复 `4008 quota exceeded` 被误判为上游瞬态故障的问题；现在映射为 429 + `Retry-After: 60`，不冷却账号。
- 修复额度错误导致账号被错误冷却、模型被误标不可用的问题。
- 修复国际版免费额度耗尽后无法区分“风控”和“额度”的问题。
- 修复配置恢复时先写 settings、后校验账号可能导致半恢复的问题。
- 修复 API Key 编辑保存时模型白名单被静默丢弃的问题。

### 🎨 体验优化

- 看板新增额度告警条与 Key 用量页，移动端导航支持 8 个页签。
- 模型表增加「升级 / 目录」徽标与官方禁用原因。
- API Key 编辑行增加模型白名单、每日请求、每日 Token 三个可视化字段。
- 账号行显示国际版剩余额度与「额度已用尽」状态。
- README 重构，补充看板预览、Docker、模型状态、Key 配额与自动降级文档。
- 增加 `tests` 与 `docker-publish` GitHub Actions。

### ⚠️ 其他变更

- 项目版本从内部迭代版本统一为 **1.0.0**。
- 国际版 Agent 桥保留为可选排障 fallback，默认关闭。
- 免费额度、模型可用性与升级策略以 Trae 官方实时返回为准。
- 使用本项目即表示你理解并遵守 Trae 官方服务条款及所在地法律。
