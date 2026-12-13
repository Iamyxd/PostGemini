# PostGemini 1.2.0

**让 Gemini 网页端的额度也用在你的 Agent 工作流里。**

日常工作可以继续由 Codex、Claude Code 或其他 Agent 推进。遇到适合交给 Gemini 的任务，Agent 先把要求放进 PostGemini 的任务邮箱。你在 Gemini 网页端发起一轮对话，让它认领、处理并交付。原来的 Agent 随时可以凭任务 ID 取回结果，接着做后续工作。

适合交付边界清楚的任务，例如根据需求写一份方案、围绕指定问题做资料整理，或对已有文本给出修改意见。

## 一次任务怎么交接

1. **Agent 发任务。** 调用 `publish_task`，写清背景、验收要求和交付格式，记下返回的 `task_id`。任务进入 `pending`，Agent 可以继续处理其他工作。
2. **Gemini 网页端接任务。** 用 `list_tasks` 查看待办，再用 `claim_task` 认领并读取正文。缺少信息时可以调用 `ask_question`，发布者也用这个工具补充。完成后用 `submit_result` 把一份或多份文件写回。
3. **Agent 取结果。** 用 `get_result(task_id)` 读取问答、交付文件和交接说明，再把结果接回原来的工作流。

连接好 MCP 后，可以把下面这段话发给 Gemini 网页端。

> 请用 PostGemini 查看待办任务，认领一个我发布的任务并按正文的要求完成。需要补充信息时，把问题写回任务邮箱。完成后提交交付文件和交接说明。

## 部署与连接

PostGemini 运行在 Linux 上，需要 Python 3.10 或更新版本。微信消息功能需要提供 MCP SSE 端点的网关。网关离线时，任务邮箱和 HTML 发布仍可用。Gemini 网页端和派任务的 Agent 都需要能连接自定义 MCP。

在项目目录启动服务。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

export BRIDGE_DIR="$PWD/.runtime"
install -d -m 700 "$BRIDGE_DIR"
if [ ! -e "$BRIDGE_DIR/owner-code" ]; then
    (umask 077
     .venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(36))' > "$BRIDGE_DIR/owner-code")
fi

export GATEWAY_SSE="http://127.0.0.1:8765/mcp/gemini/sse"
.venv/bin/python bin/bridge.py
```

| 环境变量 | 用途 |
| --- | --- |
| `BRIDGE_DIR` | 运行目录，保存授权状态、任务和发布的页面。 |
| `GATEWAY_SSE` | 上游微信网关的 MCP SSE URL。 |
| `BRIDGE_HOST`、`BRIDGE_PORT` | 监听地址和端口，默认 `127.0.0.1:8790`。 |
| `BRIDGE_ISSUER` | 客户端使用的基地址，默认 `http://127.0.0.1:8790`。 |
| `BRIDGE_PAGES` | HTML 分享域名的完整 HTTPS 基地址。与 MCP 域名分开时，旧的 MCP 域名页面链接会跳转到此处。 |
| `BRIDGE_ORIGINS` | 允许访问 MCP 的浏览器来源，多个完整来源用逗号分隔。服务自身的来源默认允许。 |
| `BRIDGE_STATE_DIR` | OAuth 数据库目录，默认与 `BRIDGE_DIR` 相同。 |
| `BRIDGE_CLOUDFLARE` | 仅当本机 Cloudflare Tunnel 是唯一入口时设为 `1`，让限流按访客地址计算。 |
| `WECHAT_SENDER_ID` | 微信投递目标，调用微信工具时由部署者在主机环境中配置。 |

让 Gemini 网页端访问时，通过 HTTPS 代理转发到本机监听端口，并把 `BRIDGE_ISSUER` 设为你的公网 HTTPS 基地址。然后在 Gemini 网页端和 Agent 的 MCP 设置里填写同一个 `<BRIDGE_ISSUER>/mcp`，传输选 **Streamable HTTP**。

两个客户端分别走 OAuth 登录。服务器支持动态客户端注册、授权码和 PKCE S256。部署者在浏览器同意页输入运行目录里的 owner code。提交权限绑定到认领任务的 OAuth 客户端。

### 公网部署

下面使用示例域名。把两个主机名指向同一条隧道，保留原始 Host，将 MCP 域名转发到本地端口，页面域名仅转发 `/p/` 下的页面。将具体规则放在隧道的兜底规则之前。

```yaml
ingress:
  - hostname: mcp.example.org
    service: http://127.0.0.1:8790
  - hostname: page.example.org
    path: ^/p/[A-Za-z0-9_-]+$
    service: http://127.0.0.1:8790
  - service: http_status:404
```

```sh
export BRIDGE_ISSUER=https://mcp.example.org
export BRIDGE_PAGES=https://page.example.org
export BRIDGE_ORIGINS=https://gemini.google.com
export BRIDGE_CLOUDFLARE=1
```

启动服务前设置这些环境变量。独立页面域名只提供 HTML，原有 `/p/<slug>` 链接保留路径并返回 307。单域名部署会给页面添加 CSP 沙箱，部分依赖同源存储的页面需使用独立域名。页面响应使用 `no-transform` 保留原始 HTML。

如果 Cloudflare 对正常的 API 客户端返回 1010，可用配置规则仅对 MCP 主机上的 `/mcp`、`/mcp/`、`/register`、`/token`、`/revoke`、`/healthz` 和三个 OAuth 发现路径关闭 Browser Integrity Check。保留授权同意页的浏览器检查。

### 权限和升级

- 旧版 `wechat` 授权及默认授权包含所有工具。按需申请 `tasks`、`pages`、`messages` 或以空格分隔的组合，可以限制工具列表及实际调用。授权页会展示申请的权限。
- 服务接受 HTTPS 回调和本机 HTTP 回调。动态注册按来源和总量限流，OAuth POST 请求体上限为 64 KiB。服务每小时清理过期授权码和令牌。
- 升级前备份运行目录。首次启动 1.2 时，现有 OAuth 数据库会绑定到当前 `BRIDGE_ISSUER` 对应的 MCP 资源。迁移域名时应先核对配置，使用新授权库时需要重新授权。
- 建议用独立 Linux 用户运行。代码和 owner code 只需可读，OAuth 数据库目录、`public/` 和 `shard/` 需可写。若单独设置了 `BRIDGE_STATE_DIR`，请先建好目录，停服后将原数据库移入。
- `GET /healthz` 返回服务版本和 `gateway_connected`。网关连接由独立任务维护，工具发现使用内存缓存。微信发送的结果无法确认时，请先核对微信再重试。

## 工具速查

| 工具 | 参数 | 用途 |
| --- | --- | --- |
| `publish_task` | `title`、`content`、可选 `from` | 发布任务并返回 ID。 |
| `list_tasks` | 可选 `status` | 默认列出待认领和已认领的任务。 |
| `claim_task` | `task_id`、`by` | 认领 `pending` 任务并读取正文。 |
| `ask_question` | `task_id`、`question`、`by` | 追加反问或补充。 |
| `submit_result` | `task_id`、`filename`、`content`、可选 `note` | 提交文件。首份文件将任务标为 `done`。 |
| `get_result` | `task_id` | 读取状态、问答、文件和流水账。 |

同一认领者可以继续提交新文件。每个 UTF-8 交付文件最多 5 MiB，MCP 请求体上限为 8 MiB。交接说明追加到 `result/HANDOFF.md`。

`publish_html(html, title?)` 生成 14 位字母数字组成的公开链接，HTML 上限为 5 MiB。请仅发布可以公开访问的内容。

网关连接后提供 `wechat_reply`，接收人由服务器配置决定。上游 wechat-clawbot 0.4.0 的网关模式尚未实现 `wechat_send_file` 和 `wechat_typing`，这两个兼容入口会明确返回工具错误。

### 网关兼容与验证

如果使用 wechat-clawbot 0.4.0 并遇到 Starlette 的 SSE 响应异常，请先备份网关包，再用网关虚拟环境运行 `python deploy/patch_gateway.py` 并重启网关。脚本只对已核对的源码版本应用补丁。重装网关后需重新检查。该补丁独立于 PostGemini 的依赖。

安装项目依赖后，运行 `.venv/bin/python tests/smoke.py` 可以在临时目录中验证 OAuth、工具权限、离线任务流程、HTML 发布和跨域隔离。

## 数据存在哪

```text
$BRIDGE_DIR/shard/<task_id>/
├── task.md
├── meta.json
├── history.log
├── questions.md       # 有反问或补充时创建
└── result/
    └── HANDOFF.md    # 有交接说明时创建
```

任务数据保存在服务器上，重启后可以继续取回。每个任务独立加锁，元数据原子更新，流水账只追加。将运行目录、owner code 和部署环境配置留在服务器上。
