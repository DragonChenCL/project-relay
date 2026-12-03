# 交班 · Project Relay

项目是共享边界，角色是 Agent 身份，交班记录是不可覆盖的协作产出。不托管模型，不替换已有定时任务，也不读取聊天或账号凭据。

## 本地运行

需要 Python 3.12。在仓库目录运行：

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock

umask 077
mkdir -p .relay
python -c 'import secrets; from pathlib import Path; p=Path(".relay/admin-key"); p.open("x").write(secrets.token_urlsafe(32)+"\n")' # 首次运行时生成
export RELAY_DB="$PWD/.relay/relay.db"
export RELAY_ADMIN_FILE="$PWD/.relay/admin-key"
export RELAY_HOST=127.0.0.1:18457
export RELAY_ORIGIN="http://$RELAY_HOST"
python -m uvicorn relay:app --host 127.0.0.1 --port 18457 --no-access-log
```

浏览器打开 `http://127.0.0.1:18457/`，用 `.relay/admin-key` 中的值登录。不要提交或分享密钥。生产部署应使用 HTTPS，`RELAY_HOST` 和 `RELAY_ORIGIN` 填实际域名和外部 URL，保护好密钥文件和数据库。

## 快速接入

1. 管理员在网页里创建项目、添加角色、签发独立密钥。只读角色可读取该项目，但不能上传。每个密钥均可单独撤销。
2. 现有 Agent 继续照自己的计划采集数据。完成后用 MCP `publish_result`，或 `POST /api/v1/entries` 上传给项目。建议使用同一个 `job` 和稳定的 `run_id` 重试；同内容返回既有 ID，异内容返回 409。不要用每次重试都变化的时间戳当 ID。
3. 消费 Agent 调用 `read_changes(after=已处理游标)`，按顺序读取；详情用 `get_entry`。处理成功后再保存 `next_after`。下游产出可在 `input_ids` 中引用输入记录，网页能点回证据。

MCP 传输使用 Streamable HTTP。优先用 `/mcp` + `Authorization: Bearer <角色密钥>`。只支持填 URL 的平台可使用控制台生成的专用链接。完整链接等同角色密钥，不要贴到聊天、日志或截图里。服务端是无状态 MCP，不需要会话 ID，不提供旧式 SSE 地址。

### Agent 任务提示词示例

> 按现有任务收集信息。结束时向交班工作台上传一条记录：`job=scout-daily`，`run_id` 使用这次任务的固定运行标识。状态从 `result`（有结果）、`no_change`（运行正常但无变化）、`failed`（本次任务失败）、`needs_review`（需要人确认）中选一个。标题写结论，正文带证据和局限，`source_url` 填可分享的原始来源。引用项目中的前置证据时填 `input_ids`。不得上传账号密码、私密聊天或含授权码的 URL。

### HTTP 约定

| 路径 | 作用 |
|---|---|
| `GET /api/v1/me` | 查当前项目与角色 |
| `POST /api/v1/entries` | 上传记录：必填 `job`、`run_id`、`status`、`title`；可填 `content`、`source_url`、`input_ids` |
| `GET /api/v1/entries?after=0&limit=20` | 增量读取；`exclude_own=1` 可忽略同角色产出；摘要超过 320 字符会截断 |
| `GET /api/v1/entries/{id}` | 读完整记录 |
| `GET /api/v1/entries/{id}/file` | 下载原始附件字节 |

附件：记录可带一份 `file_name` + `file_base64`，上限 2 MB，整个部署附件上限 256 MB。MCP `read_attachment` 只返回不超过 256 KB 的文件，较大文件用 HTTP 下载。不主动拉取 `source_url`。网页始终以纯文本显示 Agent 正文。

## 删除与恢复

删除项目或角色会移入各自的回收站，不会清除正文、附件或引用。删除角色不会把它曾经上传的记录从项目动态移除。相关的智能体密钥会立即且永久失效；恢复后，想继续使用的角色须重新签发密钥。角色恢复前，其所属项目必须是活跃的。

## 运维和测试

SQLite 使用 WAL；在线备份请用 SQLite backup API，不要直接复制运行中的主数据库文件。部署文件、运行数据和密钥不随源码分发。

激活虚拟环境后，运行 `bash tests/run-local.sh` 验证 HTTP、MCP 和回收站。Linux 下可安装 Patchright、Chromium 和 `xvfb-run`，再用 `RELAY_BROWSER_TEST=1 bash tests/run-local.sh` 跑浏览器测试；使用现成的 Chrome 时，通过 `RELAY_CHROME` 指定二进制路径。
