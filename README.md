# PostGemini

PostGemini 是一个 Streamable HTTP MCP 服务。它把微信网关暴露的工具、HTML 发布和文件式任务邮箱放在同一个 `/mcp` 端点。Agent 可以发布任务，Gemini 可以认领、反问和交付，Agent 随后取回结果。

## 启动

需要 Linux、Python 3.10 或更新版本，以及一个提供 MCP SSE 端点的微信网关。在项目目录运行以下命令。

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
| `BRIDGE_DIR` | 运行目录。保存 owner code、OAuth 状态、任务和已发布页面。 |
| `GATEWAY_SSE` | 微信网关的 MCP SSE URL。 |
| `WECHAT_SENDER_ID` | 部署者在主机上配置的微信投递目标。调用微信工具时必填。 |
| `BRIDGE_ISSUER` | OAuth 和 HTML 链接对客户端显示的基地址，默认 `http://127.0.0.1:8790`。 |
| `BRIDGE_HOST`、`BRIDGE_PORT` | 监听地址和端口，默认 `127.0.0.1` 和 `8790`。 |

在部署主机的环境配置里设置 `WECHAT_SENDER_ID` 后重启服务。供公网客户端使用时，通过 HTTPS 代理转发到本机监听端口，并将 `BRIDGE_ISSUER` 设为公网 HTTPS 基地址。

## 连接 MCP 客户端

使用 **Streamable HTTP**，服务 URL 为 `<BRIDGE_ISSUER>/mcp`。登录走 OAuth 动态客户端注册、授权码和 PKCE S256。由部署者在浏览器的同意页输入运行目录内的 owner code。

## 任务邮箱

| 工具 | 参数与用途 |
| --- | --- |
| `publish_task` | `title`、`content`、可选 `from`。创建 `pending` 任务并返回 ID。 |
| `list_tasks` | 可选 `status`。默认列出 `pending` 和 `claimed`。 |
| `claim_task` | `task_id`、`by`。认领待办任务并读取正文。 |
| `ask_question` | `task_id`、`question`、`by`。追加反问或补充。 |
| `submit_result` | `task_id`、`filename`、`content`、可选 `note`。写入交付文件并标记 `done`。 |
| `get_result` | `task_id`。读取任务、状态、问答、交付文件和流水账。 |

认领绑定到登录使用的 OAuth 客户端。该客户端可在任务完成后继续提交其他文件。每个 UTF-8 交付文件最多 5 MiB，文件名使用单个文件名。交接说明追加到 `result/HANDOFF.md`。MCP 请求体上限为 8 MiB。

```text
$BRIDGE_DIR/
└── shard/<task_id>/
    ├── task.md
    ├── meta.json
    ├── history.log
    ├── questions.md
    └── result/
        └── HANDOFF.md
```

`questions.md` 和 `HANDOFF.md` 在首次写入时创建。每个任务独立加锁，元数据原子更新，流水账只追加。

`publish_html` 生成公开的页面链接。微信工具由所配置的网关提供。部署时将运行目录、环境配置和备份留在服务器上。
