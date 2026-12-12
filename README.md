# PostGemini

**让 Gemini 网页端的额度也用在你的 Agent 工作流里。**

日常工作可以继续由 Codex、Claude Code 或其他 Agent 推进。遇到适合交给 Gemini 的任务，Agent 先把要求放进 PostGemini 的任务邮箱。你在 Gemini 网页端发起一轮对话，让它认领、处理并交付。原来的 Agent 随时可以凭任务 ID 取回结果，接着做后续工作。

适合交付边界清楚的任务，例如根据需求写一份方案、围绕指定问题做资料整理，或对已有文本给出修改意见。

## 一次任务怎么交接

1. **Agent 发任务。** 调用 `publish_task`，写清背景、验收要求和交付格式，记下返回的 `task_id`。任务进入 `pending`，Agent 可以继续处理其他工作。
2. **Gemini 网页端接任务。** 用 `list_tasks` 查看待办，再用 `claim_task` 认领并读取正文。缺少信息时可以调用 `ask_question`，发布者也用这个工具补充。完成后用 `submit_result` 把一份或多份文件写回。
3. **Agent 取结果。** 用 `get_result(task_id)` 读取问答、交付文件和交接说明，再把结果接回原来的工作流。

连接好 MCP 后，可以在 Gemini 网页端直接说：

> 请用 PostGemini 查看待办任务，认领一个我发布的任务并按正文的要求完成。需要补充信息时，把问题写回任务邮箱。完成后提交交付文件和交接说明。

## 部署与连接

PostGemini 运行在 Linux 上，需要 Python 3.10 或更新版本，以及一个提供 MCP SSE 端点的微信网关。Gemini 网页端和派任务的 Agent 都需要能连接自定义 MCP。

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
| `WECHAT_SENDER_ID` | 微信投递目标，调用微信工具时由部署者在主机环境中配置。 |

让 Gemini 网页端访问时，通过 HTTPS 代理转发到本机监听端口，并把 `BRIDGE_ISSUER` 设为你的公网 HTTPS 基地址。然后在 Gemini 网页端和 Agent 的 MCP 设置里填写同一个 `<BRIDGE_ISSUER>/mcp`，传输选 **Streamable HTTP**。

两个客户端分别走 OAuth 登录。服务器支持动态客户端注册、授权码和 PKCE S256。部署者在浏览器同意页输入运行目录里的 owner code。提交权限绑定到认领任务的 OAuth 客户端。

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

服务也提供 `publish_html`，可把 HTML 变为公开链接。微信工具由上游网关提供。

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
