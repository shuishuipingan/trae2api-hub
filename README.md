# Trae2API-Hub — 国际版、国内版双区多账号网关中枢

<p align="center">
  <img src="https://img.shields.io/badge/Release-v1.1.5-2496ED?style=flat-square" alt="Version 1.0.0">
  <img src="https://img.shields.io/badge/Python-3.11+-blue.svg?style=flat-square" alt="Python">
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-412991?style=flat-square" alt="OpenAI API">
  <img src="https://img.shields.io/badge/Dual_Realm-CN_%26_Intl-0DBD8B?style=flat-square" alt="Dual Realm">
  <img src="https://img.shields.io/badge/Docker-amd64_%7C_arm64-2496ED?style=flat-square" alt="Docker">
  <img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/Zero-Dependency-ff69b4?style=flat-square" alt="Zero Dependency">
</p>

**Trae2API-Hub** 把 Trae **国际版**与**国内版**的原生模型服务封装成标准 **OpenAI 兼容 API**，支持 Chat Completions、Responses（Codex / Claude Code）与 Anthropic Messages。项目提供双区账号池、自动换区、模型目录、流式推理、工具调用，以及一套完整的 Web 监控看板。

> **1.1.5 的核心变化：模型状态更准确。** 官方客户端可用、但网关 raw_chat 未接入的模型标为「仅 App」，不再误显示为「不可用」；同 Key 模型行自动去重。 看板现在直接读取 Trae v2 entitlement 的 usage_summary，并同时展示国内版与国际版账号。 看板检测到新版本后会显示顶部徽标与「一键更新」按钮，点击即可下载、备份、替换并自动重启。
>
> **1.0.0 的基础：国际版不再需要 Trae 桌面版。**  
> 修复了旧版本头导致的 `4015` 和错误鉴权方案导致的 `4023`，国际版现在使用当前客户端版本头 + `Authorization: Bearer <access_token>` 直接调用官方 `llm_raw_chat`。**Docker / Linux 无桌面环境可以直接运行**，不需要启动 Trae、调试端口或 `websocket-client`。

---

## 🖼️ 看板预览

**网关总览** — 双区状态、账号池、调度器与实时请求：

![网关总览](docs/img/dashboard.png)

**模型库** — 双区模型、上下文/最大输出/思考档位、Free / 升级标记：

![模型库](docs/img/models.png)

**API Key 用量** — 按 Key 的 Token 趋势、模型分布、延迟、日配额与最近请求：

![Key 用量](docs/img/key-usage.png)

**设置** — API Key、模型白名单、日配额、自动降级、配置备份：

![设置](docs/img/settings.png)

---

## ✨ 功能矩阵

### 双区与直连

- 🌐 **国际版**：`core-normal.traeapi.us`，直接 HTTP，不依赖桌面版
- 🇨🇳 **国内版**：`api.trae.com.cn`，沿用成熟链路
- 🔁 **自动换区**：按模型归属自动路由，显式 `?realm=` / `X-Realm` 永远优先
- 🧠 **模型目录**：`/v1/models` 使用同区快照和本网关可用性，保持客户端模型 ID 稳定。面板会话可通过 `/models/available` 查看账号实时目录；异常时回落同区快照，目录独有模型仅供诊断。
- 🔒 **升级模型标记**：Claude Opus/Sonnet、GPT-6/GPT-5.5 等返回 `upgrade_required=true`，不会伪装成“风控”

### 账号与稳定性

**支持范围：国内版/国际版个人账号。Trae Enterprise/SaaS 尚未接入**，不是选择 `intl` 即可使用的同一协议；显式企业登录态会在导入、刷新和请求前报 `unsupported_enterprise_account`，不回退个人版主机。详见 [企业版支持说明](docs/ENTERPRISE.md)。

- **浏览器 OAuth 登录**：在「添加账号」选择国内版/国际版，打开官方授权页；支持本机自动回调、远程浏览器粘贴回调、取消与超时处理，详见 [OAuth 登录说明](docs/OAUTH.md)。
- 多账号池、权重、启停、冷却、失败重试与自动轮换
- 双区独立选号，Key 可绑定固定出口
- 会话亲和：同一对话优先固定账号，提升上游 prompt cache 命中
- 额度快照：解析 `notify_usage`，提供 `/quota`、`/v1/quota`
- **额度预警 + 自动降级**：额度耗尽或模型需升级时，自动切到备用模型/出口，响应头 `X-Trae-Degraded`

### API Key 治理

- 多 Key、独立出口、启停、随机生成、掩码展示
- **模型白名单**：`Gemini-*`、`Kimi-*` 等 fnmatch 通配
- **Key 级日配额**：`daily_requests` / `daily_tokens`，0 = 不限制
- 超限 429，模型不匹配 400，均带中文可执行说明
- 按 Key 的用量透视：请求、Token、缓存、平均延迟、模型分布、最近请求

### 协议与客户端

- OpenAI **Chat Completions**：`/v1/chat/completions`
- OpenAI **Responses**：`/v1/responses`（Codex / Claude Code）
- **Anthropic Messages**：`/v1/messages`
- 流式 SSE、`reasoning_content`、工具调用、DSML 回退解析
- 兼容 Cursor、Continue、Cline、Codex、Claude Code、OpenAI SDK 等

### 运维与部署

- 7×24 定时任务：Token 保活、用量刷新、签到、模型探测
- 配置备份 / 恢复：`GET /config/export`、`POST /config/restore`
- 单进程、标准库实现，CN/INTL 推理链路零 pip 依赖
- Docker Compose / GHCR 多架构镜像（amd64 + arm64）
- 玻璃拟态看板：桌面 / 移动端自适应，8 个页签

---

## 🚀 快速开始

### 方式一：本机直接运行（推荐先试）

Windows：

`§bat
start-trae2api-hub.bat
`§

Linux / macOS：

`§bash
chmod +x start-trae2api-hub.sh
./start-trae2api-hub.sh
`§

- API Base：`http://127.0.0.1:8791/v1`
- 看板：`http://127.0.0.1:8791/`
- 面板默认密码：`admin`（登录后请立即修改）

### 方式二：Docker Compose

`§bash
git clone https://github.com/shuishuipingan/trae2api-hub.git
cd trae2api-hub
docker compose up -d --build
docker compose logs -f
`§

- 端口：`8791`
- 持久化：`./accounts`（凭证 / 设置）、`./usage`（用量流水）
- 首次以 LAN 模式启动会生成随机 API Key，打印在日志：

`§bash
docker compose logs trae2api-hub | grep -i "api key"
`§

### 方式三：GHCR 预构建镜像

`§bash
docker pull ghcr.io/shuishuipingan/trae2api-hub:latest

docker run -d --name trae2api-hub --restart unless-stopped \
  -p 8791:8791 \
  -v $(pwd)/accounts:/app/accounts \
  -v $(pwd)/usage:/app/usage \
  -e TZ=Asia/Shanghai \
  ghcr.io/shuishuipingan/trae2api-hub:latest
`§

- 包页面：[GHCR Packages](https://github.com/shuishuipingan/trae2api-hub/pkgs/container/trae2api-hub)
- 版本记录：[Releases](https://github.com/shuishuipingan/trae2api-hub/releases)

---

## 📡 调用示例

### Chat Completions

`§bash
curl http://127.0.0.1:8791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{
    "model": "Gemini-3.1-Pro-Preview",
    "messages": [{"role": "user", "content": "用三句话介绍 Trae"}],
    "stream": true
  }'
`§

### OpenAI Python SDK

`§python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8791/v1",
    api_key="YOUR_API_KEY",
)

resp = client.chat.completions.create(
    model="Doubao-1.5-pro",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
`§

### 模型列表

`§bash
curl "http://127.0.0.1:8791/v1/models?realm=intl"
curl "http://127.0.0.1:8791/v1/models?realm=cn"
`§

---

## 🔀 Qoder CN 中转（可选）

除 Trae 双区外，网关还可以把 **Qoder CN** 当作第三个上游，与 Trae 并列共用
`/v1/chat/completions`。配置完整凭据后才可用；未配置时不读取桌面登录态、不访问 Qoder 上游。当前仅支持 Chat Completions，不支持 Qoder 的 Responses / Anthropic Messages。

### 模型命名

Qoder 的模型 id 一律带 `qoder/` 前缀。两家都有 GLM-5.3 / Kimi-K3，裸名会选到错的那一家：

| id | 模型 | id | 模型 |
|---|---|---|---|
| `qoder/auto` | Auto | `qoder/gmodel` | GLM-5.3 |
| `qoder/qmodel_latest` | Qwen4-Max-Preview | `qoder/gfmodel` | GLM-5.3-Flash |
| `qoder/qmodel_38max` | Qwen3.8-Max | `qoder/kmodel_latest` | Kimi-K3.1-Pro |
| `qoder/qfmodel` | Qwen3.8-Flash | `qoder/kmodel` | Kimi-K2.8-Preview |
| `qoder/dmodel` | DeepSeek-V4-Pro | `qoder/jmodel` | Step-5-Preview |
| `qoder/dfmodel` | DeepSeek-Flash | `qoder/mmodel` | MiniMax-M3.1-Flash |

**仅接受 `qoder/<key>`**。裸 key / 显示名不选择 Qoder，避免抢占 Trae 路由；以上为示例，实际可用模型以配置账号的 `/v1/models` 目录为准。Qoder 归属 CN：绑定国际出口的 Key 不可调用；既有模型白名单、封禁、日配额与本地上下文预算同样生效。`tool_choice` 仅支持省略或 `auto`，其他取值明确报错。

```bash
curl http://127.0.0.1:8791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"qoder/gmodel","messages":[{"role":"user","content":"hi"}],"stream":false}'
```

### 凭据

推荐通过以下三个**必填**环境变量配置；任一认证变量存在即使用 env 模式，缺项明确失败，不从个人文件补齐。核心网络协议只用标准库。Windows 桌面导入默认关闭，须显式设置 `QODER_DESKTOP_IMPORT=1`；此可选路径使用 DPAPI，并额外需要 `pycryptodome`（`python -m pip install pycryptodome`），不包含在默认镜像中。

| 变量 | 用途 |
|---|---|
| `QODER_CN_TOKEN` | `dt-` 开头的访问令牌（给了就不读桌面端） |
| `QODER_CN_UID` | 账号 uid |
| `QODER_CN_MACHINE_ID` | 必填机器标识；env 模式不回退个人缓存 |
| `QODER_DESKTOP_IMPORT` | `1` 显式开启 Windows 桌面只读导入；默认关闭 |
| `QODER_CN_DATA_DIR` | 覆盖桌面端数据目录 |
| `QODER_DISABLE` | 设为 `1` 整体关闭 Qoder 通道 |

自检：`python trae_qoder.py`（打印凭据、模型列表，并跑一次对话）。

> 思考型模型（如 `qoder/kmodel_latest`）会先吐大量 `reasoning_content`，
> `max_tokens` 给小了会只拿到思考、`content` 为空。正文在 `message.content`，
> 思考过程在 `message.reasoning_content`。

---

## 🧭 国际版模型与额度

国际版 `/v1/models` 当前目录 10 个，其中 6 个 Free 可用：

| 模型 | 状态 |
|---|---|
| Gemini-3.1-Pro-Preview | ✅ Free |
| Gemini-3-Flash-Preview | ✅ Free |
| Gemini-2.5-Pro | ✅ Free |
| Gemini-2.5-Flash | ✅ Free |
| Kimi-K2-0905 | ✅ Free |
| Grok-4 | ✅ Free |
| Claude-Opus-4.7 | ⬆️ 需升级 |
| Claude-Sonnet-4.6 | ⬆️ 需升级 |
| GPT-5.5 | ⬆️ 需升级 |
| GPT-6-Astra | ⬆️ 需升级 |

官方免费额度用尽时返回 `4008 quota exceeded`，网关统一转成 **HTTP 429** + `Retry-After: 60`，不会冷却账号，也不会伪装成 4015 风控。

`§http
HTTP/1.1 429 Too Many Requests
Retry-After: 60

{
  "error": {
    "type": "quota_exceeded",
    "message": "Trae 免费额度已用尽（4008 quota exceeded）..."
  }
}
`§

查看剩余额度：

`§bash
curl -H "X-Panel-Token: $PANEL_TOKEN" http://127.0.0.1:8791/quota
`§

---

## 🛡️ API Key 配额与模型白名单

设置页「API Key 与出口绑定」每个 Key 支持：

`§json
{
  "name": "Cursor",
  "realm": "intl",
  "models": ["Gemini-*", "Kimi-*"],
  "daily_requests": 200,
  "daily_tokens": 2000000
}
`§

- `models`：大小写不敏感，支持 `*` 通配；空 = 不限制
- `daily_requests`：当日成功请求数；0 = 不限制
- `daily_tokens`：当日成功请求 token；0 = 不限制
- 计数来源：`usage.jsonl`，10 秒缓存，不增加上游调用

---

## 🪂 额度预警与自动降级

设置页可配置：

`§json
{
  "enabled": true,
  "fallback_model": "Doubao-1.5-pro",
  "fallback_realm": "cn",
  "on_quota": true,
  "on_upgrade": true,
  "warn_below": 10
}
`§

触发后自动换模型/出口：

`§http
X-Trae-Degraded: Gemini-3.1-Pro-Preview -> Doubao-1.5-pro (quota)
`§

- 面板顶部显示国际版额度告警
- 账号行显示 `INTL 额度已用尽`
- 自动降级默认关闭，可在设置页显式开启

---

## 💾 配置备份 / 恢复

设置页「配置备份 / 恢复」：

- 一键导出 `settings`（面板密码、API Key、limits、auto_degrade）+ 双区账号凭证
- 恢复前自动写 `accounts/config-backup-<时间>.json`
- 恢复后面板可能需要重新登录

接口：

`§http
GET  /config/export?download=1
POST /config/restore
`§

两者都需要 **面板 token**，不接受普通 API Key。

---

## 🔄 版本检测与一键更新

- 看板加载时强制检查 GitHub 最新 Release；有更新时顶部出现「有新版本 → 一键更新」。
- 设置 → 运行信息也会显示当前版本、最新版本与「一键更新」按钮。
- 点击后自动：下载 release tarball → 安全解压 → 备份到 `update-backups/` → 替换代码 → 重启网关。
- 页面轮询 `/health`，检测到新版本后自动刷新；进度与错误写入 `update.log`。
- 更新过程不会覆盖 `accounts/`、`usage/`、`.git/`、`update-backups/`。

回滚：停止网关，解压最近的 `update-backups/update-*.tar.gz` 覆盖项目目录，再重新启动。

> Docker 部署不支持容器内自更新（重建后文件会丢失）。请使用 `docker compose pull && docker compose up -d`。

## 🐳 Docker 说明

- 镜像内监听 `0.0.0.0:8791`
- 必须挂载 `/app/accounts` 和 `/app/usage`
- `HOST` / `PORT` / `API_KEY` / `TZ` 环境变量可覆盖
- 健康检查：`GET /ping`
- 数据目录 **不要提交到 Git**；`.gitignore` 已排除

---

## 🧱 项目结构

`§text
trae2api-hub/
├── trae_proxy.py          # HTTP 网关、路由、看板 API、SSE
├── trae_client.py         # CN / INTL 上游协议与流式解析
├── trae_accounts.py       # 账号池、凭证、冷却、导出
├── trae_catalog.py        # 双区模型目录与元数据
├── trae_anthropic.py      # Anthropic Messages 适配
├── trae_pricing.py        # 成本估算
├── trae_scheduler.py      # 定时任务
├── trae_tasks.py          # 签到 / 保活 / 刷新
├── dashboard.html         # 看板（8 页签）
├── dashboard-v3.js/.css   # 看板交互与玻璃拟态主题
├── dashboard-charts.js    # 零依赖 Canvas 图表
├── Dockerfile
├── docker-compose.yml
├── docs/img/              # 看板截图
└── .github/workflows/     # 测试 + GHCR 多架构构建
`§

---

## 🧪 自检

`§bash
python _test_trae.py
`§

当前基线：

`§text
PASS=204  FAIL=0  SKIP=0
`§

诊断：

`§bash
python _diag_gateway.py --chat
`§

---

## 🔐 数据与安全

- `accounts/` 内含 token、refresh token、面板密码哈希、API Key；**绝不要提交**
- `usage/` 含请求流水；同样不要提交
- 配置导出文件包含密钥，妥善保管
- 建议生产环境修改默认面板密码、启用 API Key、限制网络入口

---

## 🗺️ Roadmap

- [x] 国际版直连（无桌面 / Docker）
- [x] 双区账号池 / 自动换区
- [x] 模型目录与升级标记
- [x] 额度预警与自动降级
- [x] API Key 日配额 / 模型白名单
- [x] 按 Key 图形化用量页
- [x] 配置一键备份 / 恢复
- [x] 版本检测与一键自动更新
- [ ] 定时配置备份与保留策略
- [ ] Webhook / 飞书 / Telegram 告警
- [ ] 智能成本-延迟路由
- [ ] 多租户账单与预算


---

## Agent 通道（SOLO，1.4.3）

CN 的 SOLO/Agent 模型通过纯 HTTP 通道执行：

    POST https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat
    function = solo_agent_remote  # Seed-Code (Doubao-Seed-Code), Qwen3.8-Flash (qwen3.8-flash)
    function = solo_work_lite     # 其余已接入的 SOLO 模型

这条通道只需要：

    Authorization: Cloud-IDE-JWT <accessToken>
    X-Cloudide-Token / X-Ide-Token / X-Uid
    X-Machine-Id / X-Device-Id

不需要 SQLCipher、不需要 AHA、不需要本机 Trae CN 进程。

### 已接入

    /v1/chat/completions  -> 自动识别 21 个 SOLO 模型
    /v1/responses         -> 同一批国内版模型，支持 JSON 回复和流式 SSE
    /v1/agent/chat        -> 显式 Agent 入口

三个入口均支持上述两个 Agent 专有模型的目录别名，也接受这些名称加 `-solo` 后缀。

Codex 的自定义提供商可将 `base_url` 指向网关的 `/v1`，使用 `wire_api = "responses"` 和 `supports_websockets = false`。流式请求会逐段返回正文。函数工具和自由格式工具由客户端执行，工具结果使用同一个 `call_id` 回传。多轮请求需要把历史放在 `input` 中。

支持视觉的 SOLO 模型可在 `user` 消息中接收 `image_url`，其中 `image_url.url`
必须是 `data:image/png;base64,...` 等内联图片（PNG、JPEG、WebP 或 GIF）。
默认按 Base64 解码后的字节数计限：单图 5 MiB、整次请求 10 MiB（含历史消息中的图片）。图片过大时可以在发送端压缩或移除旧图；自管网关也可以在启动前通过环境变量调整：

```dotenv
TRAE_SOLO_MAX_IMAGE_BYTES=10485760
TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES=25165824
```

上例分别设为 10 MiB 和 24 MiB。两个配置均须为正整数字节数，单图上限不能大于请求合计上限。使用本仓库 Compose 时，可把配置写入同目录的 `.env`，然后执行 `docker compose up -d --build trae2api-hub`。自定义 Compose 文件需在服务的 `environment` 中显式传入配置。JSON 请求体另受 `TRAE_MAX_PAYLOAD_BYTES` 限制（默认 50 MiB，按编码后大小，Base64 约增加三分之一）；提高网关上限不会改变上游模型的图片限制。SOLO 不接收远程图片 URL；这些请求会返回 400，而非静默丢图。

示例：

    curl -X POST http://127.0.0.1:8791/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d "{\"model\":\"deepseek-v4.1-flash\",\"messages\":[{\"role\":\"user\",\"content\":\"只回答好\"}]}"

### Agent v3（DeepSeek-V4.1-Flash-1214 Max 通道）

`deepseek-v4.1-flash-1214`（显示名 `DeepSeek-V4.1-Flash-1214`）默认走 `POST https://api5-normal.mchost.guru/api/agent/v3/create_agent_task`，不再使用 `llm_utils_chat` 降级路：

- **能力**：1,000,000 上下文 / 128,000 最大输出 / 原生工具调用 / 图片输入；目录快照的 `context_window`、`max_output_tokens`、`supports_vision` 均按此声明。
- **请求加密**：AES-256-GCM；`key = BASE_KEY` 前 8 字节与随机盐（`x-request-pin`）异或，`x-requested-at` 作为 AAD；请求体为 `base64(nonce || ciphertext || tag)`。纯 Python 实现，无额外依赖。
- **工具**：Chat Completions / Responses / Anthropic 声明的函数转换为 Trae `mcp_tool_list`。显示名优先沿用客户端原名，和 Trae 调度工具重名时才加前缀。Agent v3 的 `tool_call` 只转发本次声明、符合 `tool_choice` 且需要客户端执行的调用；兼容旧版 `client_<name>` 标签。
- **工具续轮**：客户端仍须发送完整历史。仅当账号、调用方、会话、模型、工具定义、消息前缀和上次返回的工具调用都匹配，且末尾只有成套的工具结果时，才引用上游 `history_id_list` 并只发送新增结果。进程内最多缓存 256 条记录（摘要、上游历史 ID 和过期时间，有效期 30 分钟）。新用户消息、编辑历史、换账号或缓存未命中时，改用按角色和调用 ID 分行的完整对话。上游在生成前明确报历史失效（4000105）时，按完整对话重试一次。
- **流式行为**：上游在生成后才标明 `ToolSearch` 和 `DeferExecuteTool` 阶段。工具请求收到历史帧后会暂存短开头，去除检索阶段的旁白和调度阶段的推理，保留工具调用和执行进度。后续帧到达时若已累计 160 个正文字、4096 个推理字符、1024 帧或约 2 秒，恢复直传。普通无工具请求不等待；已发出的文字不会撤回，也不按关键词改写回答。
- **图片（多模态）**：只能放在 `user` 消息的 `image_url` 内联 data URI（PNG/JPEG/WebP/GIF）。网关按 `(uid, sha256)` 缓存上传结果，并只用执行任务的同一账号走官方三步上传（get_resource_upload_url → PUT 带 Content-CRC32 → commit_resource_upload_result）。
- **本轮图片 vs 历史图片**：只把末尾连续 `role=user` 消息段内的图片视为本轮新图：保留 `[Image #N]` 标记并上传到 `user_input`。更早轮次、assistant/tool 消息中的图片只保留文字占位 `[历史图片（早前轮次已发过，本轮未重新附上）]`，不再上传、不再放进本轮 `user_input`。纯文字续轮不会重传旧图，工具结果回灌轮次同样不重传。
- **禁用自动持久记忆**：请求固定 `enable_chat_memory_user_config=false`、`enable_cloud_memory_client_config=false`，避免大上下文时被 `obtain_context(chat_memory)` 挂起后静默 `task_completion=false`。

可调环境变量：

```dotenv
TRAE_AGENT_V3_DISABLE=0            # 设为 1 时 1214 退回旧 SOLO llm_utils_chat 降级路
TRAE_AGENT_V3_ORIGIN=https://api5-normal.mchost.guru
TRAE_AGENT_V3_BASE_KEY=            # 32 字节 hex；默认使用内置 Trae 客户端常量
TRAE_AGENT_V3_IDE_VERSION=3.4.38
TRAE_AGENT_V3_IDE_VERSION_CODE=20261124
TRAE_AGENT_V3_MAX_IMAGE_BYTES=8388608
TRAE_AGENT_V3_MAX_TOTAL_IMAGE_BYTES=20971520
```

三个入口均支持该模型：`/v1/chat/completions`（流式增量 / 非流式）、`/v1/responses`、`/v1/messages`（Anthropic Messages），以及 `/v1/agent/chat` 与账号「测试」。旧 SOLO `llm_utils_chat` 通道继续服务其他 CN 模型；`TRAE_SOLO_MAX_IMAGE_BYTES` / `TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES` 仍只作用于旧 SOLO 通道。

### v5 新模型通道、设备绑定、积分明细与实时刷新（v1.14.0）

- **v5 通道（#20）**：新增 `trae_v5.py`，`minimax-m4`、`minimax-m3.1-flash`、`qwen-3.6-plus`、`glm-5.4` 等 10 个新模型在 `/v1/models` 中默认标记为可用并走 v5 推理通道；套餐不包含的模型会如实返回上游错误。设置 `TRAE_V5_DISABLE=1` 可禁用。
- **CN 设备绑定换票（#37 / #34）**：刷新 CN token 时优先走 `/trae/api/v3/oauth/ExchangeToken` + ECDSA P-256 `DeviceProof`（桌面导入账号自动复用本机 `icube-dc:<holderId>` 私钥与 `telemetry.machineId`），全链路请求头统一为 15 位数字 `device_id` + 64 位 hex `machine_id`。
- **4008 换号与余额隔离（#38）**：未输出任何字节前遇 `4008` 自动解绑会话粘性、标记账号 `exhausted` 并同请求换号；冷却到期但未拿到新鲜正余额快照前不会重新选中。
- **积分明细与实时刷新（#28）**：账号页提供「明细」弹窗与 `GET /accounts/credits/grants`、`GET /accounts/credits/usage` 接口（日消耗趋势落盘 `usage/credit-history.jsonl`）；面板每 5s 拉取最新账号与余额，超过 15s 自动触发一次后台刷新，推理写账后也会防抖刷新该账号官方余额。
- **本地上下文预算估算**：`estimate_context_tokens()` 对内联 base64 图片按固定 1200 tokens 估算，非 CJK 字符按 0.25 token/char 估算；agent-v3 / v5 原生通道在 prompt 未超窗时自动夹紧客户端输出预留，避免误报 400。
- **agent-v3 会话卡死自愈（v1.14.1，#39）**：`conversation_id` 一旦在上游被卡住，后续同 id 请求会持续返回 4011（与账号、设备绑定无关）。网关现在在首帧前遇到 4011 会自动轮换该会话的盐、换用新的 `conversation_id` 对同一账号重试一次；同时修复 `to_desktop_dict()` 丢失 `publicKeyPEM` 导致的误换设备密钥问题。

相关环境变量：

```dotenv
TRAE_V5_DISABLE=0                  # 设为 1 禁用 v5 新模型通道
TRAE_LOW_CREDIT_FLOOR=0            # 剩余积分 <= 该值时跳过选号
TRAE_CREDITS_AUTO_REFRESH=1        # 推理成功后自动防抖刷新官方余额
TRAE_CREDITS_REFRESH_DELAY=1.2     # 推理完成后延迟多少秒触发刷新
TRAE_CREDITS_REFRESH_MIN_INTERVAL=8 # 单账号最小自动刷新间隔（秒）
```

### 缓存命中与积分消耗

- **旧 SOLO**：请求体带稳定的 `session_id`（按 API Key + 显式会话 ID，缺省用首条 user 消息派生）和每请求唯一的 `request_id`。Trae 按 `session_id` 归组多轮用量；不带它时每轮都会被当成新对话，prompt cache 无法连续命中、用量明细也会碎成多条。
- **账号粘性**：Chat Completions / Agent 的 SOLO 请求在没有显式 session id 时也会用前两条消息前缀做账号亲和（默认 `QD_AFFINITY_BY_PREFIX=1`），避免同一对话在多账号间轮转导致缓存失效；显式 session id 仍按 API Key 隔离。
- **Agent v3**：同一对话复用稳定 `conversation_id`（按 API Key + 对话派生），`session_id` 每轮仍新生成；`render_context.variables.current_time` 固定为当日零点（`date` 仍随日期变化），避免秒级时间戳出现在长 transcript 之前破坏前缀缓存。
- **命中口径**：只读 prompt 侧字段（`prompt_cache_hit_tokens` / `cache_read_input_tokens` / `cached_tokens` / `prompt_tokens_details.cached_tokens`），不把 `completion_tokens_details` 当命中；多个别名同时存在时取有效正值。上游未报缓存字段时保持「未知」（`cached_reported=false`），不伪造 0% 命中；显式的有效 0 仍记为 0。

### v1.15.0：v5 读图、旧 SOLO 自动回落 agent-v3、4011 放大治理、工具历史复用

- **v5 模型读图（#40）**：`minimax-m4`、`qwen4-max`、`glm-5.4` 等 v5 模型现在支持 OpenAI/Anthropic 格式的内联图片（`data:image/png|jpeg|webp|gif;base64,...`）。网关用执行账号走官方三步上传换取 `image_id` 并附在 `user_message` 上；只上传当前轮图片，历史图片保留占位；远程图片 URL 明确返回 400。
- **旧 SOLO 4011 自动回落（#41）**：某账号在 `llm_utils_chat` 首字节前返回 4011 时，临时固定走 agent-v3 `create_agent_task` 并同请求重试；成功后该账号 1 小时内（`TRAE_SOLO_V3_FALLBACK_TTL`）的 CN 模型直接走 agent-v3，覆盖 Chat（流/非流）、agent、Responses、Anthropic 入口。
- **agent-v3 4011 治理（#42）**：通过官方 `POST /api/agent/v3/interrupt` 在断连/失败/轮换前取消未完成任务；首字节前 4011 只轮换一次会话 id，二次 4011 进入账号冷却（60s 起指数递增至 900s）；`TRAE_MAX_INFLIGHT` 现在对 SOLO/v5/agent-v3 全部生效，多个子代理不再全挤在同一账号。
- **工具历史复用（PR #45）**：严格匹配的工具续轮只发新增工具结果并复用上游 `history_id_list`，减少重复的 ToolSearch 检索；不匹配时回退完整对话，不改变模型正文。

### 跨设备 / 跨账号

每个账号需要自己有效的 accessToken，以及该账号登录设备的：

    machine_id
    device_id

网关优先从账号 extra 的 machine_id/device_id 读取，其次读环境变量：

    TRAE_DEVICE_ID
    TRAE_MACHINE_ID

因此换设备时把该设备的 device_id/machine_id 写进账号或环境变量即可；换账号时导入该账号自己的 accessToken。不会再依赖本机 App 或 SQLCipher。

### 兼容层

旧的 UI/AHA 桥还保留在 tools/trae_ui_agent.mjs，只有在设置：

    TRAE_AGENT_UI_FALLBACK=1

且本机 Trae CN 以 CDP 9335 启动时才作为 fallback 使用。

### 边界

没有有效 CN accessToken，或 device_id/machine_id 与该账号设备不匹配时，SOLO 通道会被上游拒绝。这不是无账号方案。

---

## 📄 License

[MIT](LICENSE)

> Trae 是其所属公司的商标。本项目为个人学习与自托管网关实践，与官方无隶属关系；请遵守你所在地法律及官方服务条款，仅使用你拥有合法访问权的账号。
