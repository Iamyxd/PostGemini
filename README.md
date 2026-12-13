# PostGemini 2.0.0

**让 Gemini 网页端的额度也用在你的 Agent 工作流里。**

日常工作可以继续由 Codex、Claude Code 或其他 Agent 推进。遇到适合交给 Gemini 的任务，Agent 先把要求放进 PostGemini 的任务邮箱。你在 Gemini 网页端发起一轮对话，让它认领、处理并交付。原来的 Agent 随时可以凭任务 ID 取回结果，接着做后续工作。

适合交付边界清楚的任务，例如根据需求写一份方案、围绕指定问题做资料整理，或对已有文本给出修改意见。

## 从一份需求到两份交付文件

1. **发布任务。** Agent 或工作台发布任务，要求 Gemini 审阅一份方案，提交审阅意见和修订稿。调用 `publish_task` 时设置 `attachment_count=1`，再用 `upload_attachment` 上传方案。附件到齐后任务才能被认领。
2. **在 Gemini 网页端发起对话。** 让 Gemini 认领任务、读取附件。需要补充信息时，Gemini 用 `ask_question` 提问，发布者通过 `answer_question` 或工作台回复。
3. **分批交付。** 提交审阅意见时设置 `final=false`，提交修订稿时设置 `final=true`。最后一份成功写入后任务变为 `done`。
4. **验收和返工。** Agent 用 `list_result_files` 查看清单，按需读取文件。需要继续修改时，发布者调用 `request_revision`，上一轮文件会归档，原认领者可以用相同文件名提交新版。

连接好 MCP 后，可将下面这段话发给 Gemini 网页端。

> 请用 PostGemini 列出待认领任务，认领我刚发布的方案审阅任务，查看附件并按任务要求完成。缺少信息时在任务里提问。提交多份文件时只把最后一份标记为完成，并在交接说明中列出主要改动。

Gemini 网页端由你发起对话。`wait_for_task` 用来让已运行的客户端等待任务变化。

## 私人工作台

配置 `BRIDGE_ADMIN` 后，用浏览器打开管理域名，使用与 OAuth 同意页相同的 Owner Code 登录。登录会话有效期为 8 小时，服务重启后需要重新登录。MCP 访问令牌只用于工具调用。

| 页面 | 可以做什么 |
| --- | --- |
| 任务邮箱 | 发布任务、上传附件、回复问题、分配或释放认领、取消任务、发起返工 |
| 交付中心 | 按版本预览和下载文件，按行对比相邻版本中的同名文件 |
| 公开网页 | 复制链接、设置到期时间、下线或恢复页面 |
| 授权管理 | 查看客户端指纹、回调主机和有效权限，撤销指定客户端的授权 |
| 运行与统计 | 查看任务完成情况、认领者统计、磁盘空间、网关状态，以及本次启动后最近 2,000 次工具调用的耗时和失败数 |
| 微信通知 | 选择任务完成、新问题、交付异常通知。默认关闭，网关断线期间保留待发送队列 |

## 部署与连接

PostGemini 运行在 Linux 上，需要 Python 3.10 或更新版本。微信消息功能需要提供 MCP SSE 端点的网关。网关离线时，任务邮箱和 HTML 发布仍可用。Gemini 网页端和派任务的 Agent 都需要能连接自定义 MCP。

在项目目录安装依赖，创建运行目录并生成 Owner Code。以下示例使用占位域名，首次启动前请先替换为自己的域名。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

export BRIDGE_DIR="$PWD/.runtime"
install -d -m 700 "$BRIDGE_DIR"
if [ ! -e "$BRIDGE_DIR/owner-code" ]; then
    (umask 077
     .venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(36))' > "$BRIDGE_DIR/owner-code")
fi

export BRIDGE_ISSUER=https://mcp.example.org
export BRIDGE_PAGES=https://page.example.org
export BRIDGE_ADMIN=https://admin.example.org
export BRIDGE_ORIGINS=https://gemini.google.com
export GATEWAY_SSE="http://127.0.0.1:8765/mcp/gemini/sse"
.venv/bin/python bin/bridge.py
```

| 环境变量 | 用途 |
| --- | --- |
| `BRIDGE_DIR` | 运行目录，保存授权状态、任务和发布的页面。 |
| `GATEWAY_SSE` | 上游微信网关的 MCP SSE URL。 |
| `BRIDGE_HOST`、`BRIDGE_PORT` | 监听地址和端口，默认 `127.0.0.1:8790`。 |
| `BRIDGE_ISSUER` | 客户端使用的基地址，默认 `http://127.0.0.1:8790`。 |
| `BRIDGE_ADMIN` | 私人工作台的独立 HTTPS 来源，需与 MCP 和页面域名分开。留空时关闭工作台。 |
| `BRIDGE_PAGES` | HTML 分享域名的完整 HTTPS 基地址。与 MCP 域名分开时，旧的 MCP 域名页面链接会跳转到此处。 |
| `BRIDGE_ORIGINS` | 允许访问 MCP 的浏览器来源，多个完整来源用逗号分隔。服务自身的来源默认允许。 |
| `BRIDGE_STATE_DIR` | OAuth 数据库、工作台设置与通知队列目录，默认与 `BRIDGE_DIR` 相同。 |
| `BRIDGE_CLOUDFLARE` | 仅当本机 Cloudflare Tunnel 是唯一入口时设为 `1`，让限流按访客地址计算。 |
| `WECHAT_SENDER_ID` | 微信投递目标，调用微信工具时由部署者在主机环境中配置。 |

让 Gemini 网页端访问时，通过 HTTPS 代理转发到本机监听端口，并把 `BRIDGE_ISSUER` 设为你的公网 HTTPS 基地址。然后在 Gemini 网页端和 Agent 的 MCP 设置里填写同一个 `<BRIDGE_ISSUER>/mcp`，传输选 **Streamable HTTP**。

两个客户端分别走 OAuth 登录。服务器支持动态客户端注册、授权码和 PKCE S256。部署者在浏览器同意页输入运行目录里的 owner code。提交权限绑定到认领任务的 OAuth 客户端。

### 公网部署

下面使用示例域名。把三个主机名指向同一条隧道，保留原始 Host，将 MCP 域名转发到本地端口，页面域名仅转发 `/p/` 下的页面。将具体规则放在隧道的兜底规则之前。

```yaml
ingress:
  - hostname: mcp.example.org
    service: http://127.0.0.1:8790
  - hostname: admin.example.org
    service: http://127.0.0.1:8790
  - hostname: page.example.org
    path: ^/p/[A-Za-z0-9_-]+$
    service: http://127.0.0.1:8790
  - service: http_status:404
```

仅当本机 Cloudflare Tunnel 是唯一入口时，在启动前设置 `BRIDGE_CLOUDFLARE=1`。代理需要转发原始 Host，并允许工作台的同源请求。独立页面域名只提供 HTML，原有 `/p/<slug>` 链接保留路径并返回 307。单域名部署会给页面添加 CSP 沙箱，部分依赖同源存储的页面需使用独立域名。页面响应使用 `no-transform` 保留原始 HTML。

如果 Cloudflare 对正常的 API 客户端返回 1010，可用配置规则仅对 MCP 主机上的 `/mcp`、`/mcp/`、`/register`、`/token`、`/revoke`、`/healthz` 和三个 OAuth 发现路径关闭 Browser Integrity Check。保留授权同意页的浏览器检查。

### 从 v1.2.0 升级

1. 备份运行目录和单独配置的 `BRIDGE_STATE_DIR`，保留原有 `BRIDGE_ISSUER`、Owner Code、OAuth 数据库和 `shard/`。
2. 更新整个 `bin/`，包括 `control.py` 和 `web/`。工作台静态文件随项目发布，可直接使用。为运行用户授予代码读取权限，以及状态目录、任务和网页目录的读写权限。
3. 如需工作台，配置独立的 `BRIDGE_ADMIN` 和代理路由。重启服务后，检查 `/healthz` 返回的 `version` 为 `2.0.0`，然后在 MCP 客户端刷新工具列表。
4. 旧任务可以继续读取。需要对旧任务执行发布者操作时，所有者可在任务详情中核对客户端指纹，重新绑定发布者。旧客户端省略 `final` 时仍会在提交首个文件后完成任务。

### 授权与运行

- 旧版 `wechat` 授权及默认授权包含所有工具。按需申请 `tasks`、`pages`、`messages` 或以空格分隔的组合，可以限制工具列表及实际调用。授权页会展示申请的权限。
- 服务接受 HTTPS 回调和本机 HTTP 回调。动态注册按来源和总量限流，OAuth POST 请求体上限为 64 KiB。服务每小时清理过期授权码和令牌。
- 升级前备份运行目录。首次使用 v1.2 或更高版本时，现有 OAuth 数据库会绑定到当前 `BRIDGE_ISSUER` 对应的 MCP 资源。迁移域名时应先核对配置，使用新授权库时需要重新授权。
- 建议用独立 Linux 用户运行。代码和 owner code 只需可读，OAuth 数据库目录、`public/` 和 `shard/` 需可写。若单独设置了 `BRIDGE_STATE_DIR`，请先建好目录，停服后将原数据库移入。
- `GET /healthz` 返回服务版本和 `gateway_connected`。网关连接由独立任务维护，工具发现使用内存缓存。微信发送的结果无法确认时，请先核对微信再重试。

## 工具速查

完整任务权限包含 18 个工具。表中的 `?` 表示可选参数。

| 工具 | 参数 | 用途 |
| --- | --- | --- |
| `publish_task` | `title, content, from?, attachment_count?` | 发布任务，最多声明 100 份附件 |
| `upload_attachment` | `task_id, filename, content` | 发布者在认领前上传附件 |
| `list_attachments` | `task_id` | 查看输入文件和就绪状态 |
| `read_attachment` | `task_id, filename, offset?, limit?` | 读取附件或片段 |
| `list_tasks` | `status?` | 默认列出 `pending` 和 `claimed` |
| `claim_task` | `task_id, by` | 认领任务，获取正文和附件清单 |
| `update_progress` | `task_id, progress, percent?` | 记录进展和 0–100 的进度值 |
| `ask_question` | `task_id, question, by` | 提问，返回 `question_id` |
| `answer_question` | `task_id, question_id, answer` | 发布者回答指定问题 |
| `submit_result` | `task_id, filename, content, note?, final?` | 提交文件，`final` 默认为 `true` |
| `get_task_status` | `task_id` | 获取阶段、待答问题 ID 和事件游标 |
| `wait_for_task` | `task_id, timeout?, after?` | 等待 0–30 秒，默认 20 秒。传入上次的 `cursor` 续读 |
| `list_result_files` | `task_id, version?` | 查看指定版本的交付清单 |
| `read_result_file` | `task_id, filename, offset?, limit?, version?, etag?` | 分段读取并核对文件版本 |
| `get_result` | `task_id` | 返回任务、问答、当前交付文件和完整历史 |
| `request_revision` | `task_id, feedback` | 归档已完成的一版，重新进入认领中状态 |
| `release_task` | `task_id, reason?` | 认领者或发布者释放认领，归档本轮已提交文件 |
| `cancel_task` | `task_id, reason?` | 发布者取消待认领或已认领的任务 |

附件和交付文件均为 UTF-8 文本，单文件最多 5 MiB，MCP 请求体上限为 8 MiB。文件名只能包含单个文件名，交接说明自动追加到 `result/HANDOFF.md`。分段读取按 Unicode 字符计数，默认每次 32,768 个字符。使用返回的 `next_offset` 继续读取，直到其为 `null`。

状态保留 `pending / claimed / done / cancelled`，工作阶段通过 `phase` 表示。处于 `working`、`waiting_input` 或 `revision` 阶段的已认领任务仍能由 `list_tasks(status="claimed")` 找到。

### HTML 和微信工具

`publish_html(html, title?)` 生成 14 位字母数字组成的公开链接，HTML 上限为 5 MiB。请仅发布可以公开访问的内容。

网关连接后提供 `wechat_reply`，接收人由服务器配置决定。上游 wechat-clawbot 0.4.0 的网关模式尚未实现 `wechat_send_file` 和 `wechat_typing`，这两个兼容入口会明确返回工具错误。

### 网关兼容与验证

如果使用 wechat-clawbot 0.4.0 并遇到 Starlette 的 SSE 响应异常，请先备份网关包，再用网关虚拟环境运行 `python deploy/patch_gateway.py` 并重启网关。脚本只对已核对的源码版本应用补丁。重装网关后需重新检查。该补丁独立于 PostGemini 的依赖。

安装项目依赖后，运行 `.venv/bin/python tests/smoke.py` 可以在临时目录中验证 OAuth、工具权限、并发认领、问答、分批交付、返工归档、工作台登录与退出、网页上下线和跨域隔离。

## 数据存在哪

```text
$BRIDGE_DIR/shard/<task_id>/
├── task.md
├── meta.json
├── history.log
├── attachments/      # 输入文件
├── version-1/        # 有归档时按版本创建
├── questions.md       # 有反问或补充时创建
└── result/
    └── HANDOFF.md    # 有交接说明时创建
```

任务数据保存在服务器上，重启后可以继续取回。每个任务独立加锁，元数据原子更新，流水账只追加。将运行目录、owner code 和部署环境配置留在服务器上。
