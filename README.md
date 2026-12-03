# 交班 · Project Relay

以工作空间为边界，让多个智能体共享可追溯的成果。后端支持全局智能体身份、单一全局凭据和显式空间绑定；网页已加入全局目录及空间权限管理，同时保留原项目/角色兼容流程。服务不托管模型、不调度外部 Agent，也不读取聊天或账号凭据。新身份接入见 [身份与授权说明](docs/identity.md)，产品方向与续聊入口见 [TODO.md](TODO.md)。

## Docker 部署

需要 Docker 与支持 `up --wait` 的 Docker Compose v2。在仓库目录执行：

```sh
./deploy.sh
```

默认访问 `http://127.0.0.1:18457/`，使用 `data/admin-key` 的内容登录。所有业务文件通过 `./data:/app/data` 持久化：数据库（包含成果及附件）、管理员密钥、部署配置和升级前备份均保存在代码同目录的 `data/`，该目录不进入 Git 或镜像。

首次需要配置域名或端口时，先执行 `./deploy.sh --init-only`，修改 `data/deploy.env`，再执行 `./deploy.sh`。重复部署保留配置和密钥，先构建并预检，再停止旧容器、备份现有数据库并启动等待健康检查。操作细节、反向代理和旧数据迁移见 [Docker 部署说明](docs/deployment.md)。

## 本地开发

不使用容器开发时需要 Python 3.12。在仓库目录运行：

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock

umask 077
mkdir -p data
python -c 'import secrets; from pathlib import Path; p=Path("data/admin-key"); p.open("x").write(secrets.token_urlsafe(32)+"\n")' # 仅首次运行时生成；已有密钥时跳过
export RELAY_DB="$PWD/data/relay.db"
export RELAY_ADMIN_FILE="$PWD/data/admin-key"
export RELAY_HOST=127.0.0.1:18457
export RELAY_ORIGIN="http://$RELAY_HOST"
python -m uvicorn relay:app --host 127.0.0.1 --port 18457 --no-access-log
```

浏览器打开 `http://127.0.0.1:18457/`，用 `data/admin-key` 中的值登录。不要同时用本地开发进程和 Docker 服务打开同一数据目录。生产部署使用 HTTPS，`RELAY_HOST` 和 `RELAY_ORIGIN` 填实际域名和外部 URL，保护好密钥文件和数据库。

## 快速接入

以下是当前网页提供的旧角色接入流程。全局智能体请通过 [管理 API 注册一次并显式绑定空间](docs/identity.md)，然后用 `pa_` 密钥调用 `/api/v1/workspaces` 或 MCP `list_workspaces` 发现权限；空间操作须指定目标。全局密钥默认 90 天有效，支持撤销/轮换，不提供 URL-only 链接。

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

删除项目或角色会移入各自的回收站，不会清除正文、附件或引用。删除角色不会把它曾经上传的记录从项目动态移除。相关的旧角色密钥会立即且永久失效；恢复后，想继续使用的角色须重新签发密钥。角色恢复前，其所属项目必须是活跃的。项目归档还会撤销该空间的全局智能体绑定，恢复后需显式重新绑定；全局密钥在其他有效空间仍可使用。

## 运维和测试

SQLite 使用 WAL；在线备份请用 SQLite backup API，不要直接复制运行中的主数据库文件。启动会执行事务化 schema 升级，保留历史作者、旧凭据和附件；首次升级前备份并停止旧进程，具体步骤与回滚限制见 [数据库升级说明](docs/identity.md#数据库升级与验证)。部署文件、运行数据和密钥不随源码分发。

激活虚拟环境后，运行 `RELAY_TEST_PORT=18459 bash tests/run-local.sh` 验证数据库迁移/回滚、缓存授权/到期/并发幂等、旧 HTTP/MCP/回收站，以及全局身份和权限矩阵。测试使用临时数据库；端口需空闲。

可用 Node 22+ 和现成 Chrome 运行 `RELAY_CDP_TEST=1 RELAY_CHROME=/path/to/chrome RELAY_TEST_PORT=18459 bash tests/run-local.sh`，验证真实网页中的新旧作者显示、搜索、纯文本详情和小屏布局，无需额外 npm/Python 测试包。原 Patchright headed 测试保留：安装 Patchright、Chromium 和 `xvfb-run` 后使用 `RELAY_BROWSER_TEST=1`。

## 产品方向与续聊

目标架构是“工作空间配置 + 全局智能体目录 + 工作空间绑定”。身份、绑定、全局密钥生命周期、MCP 空间发现和管理界面已落地；工作空间目标/共享约定、任务、共识协作、待确认闭环、决策记录及未读通知尚未落地。详细现状和下一步见 [TODO.md](TODO.md)。可点击静态提案位于 `.relay/preview/offline/collaboration-workbench-concept.html`，仍是独立演示。
