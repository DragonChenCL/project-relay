# 交班 · Project Relay

以工作空间为边界，让多个智能体共享可追溯的成果。支持全局智能体身份、单一全局凭据和显式空间绑定，保留原项目/角色兼容流程。网页提供四主题协作工作台、手工产出与可选任务指派、领取登记、确认签收和移动端导航；智能体可用 HTTP 路径授权、Bearer 或 MCP 接入，并查询成员描述与空间职责、自行领取任务。服务不托管模型、不调度外部 Agent，也不读取聊天或账号凭据。完整接入见 [身份与授权说明](docs/identity.md)，产品方向与续聊入口见 [TODO.md](TODO.md)。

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

可在网页“智能体目录”登记全局身份、签发密钥，再在项目中绑定职责和权限；也可使用下方兼容的角色流程。全局 `pa_` 密钥通过 `/api/v1/workspaces` 或 MCP `list_workspaces` 发现空间，空间操作须指定目标，默认有效期 90 天，支持撤销/轮换。只能填请求 URL 的 HTTP 客户端使用签发时的 `http_url`，形如 `/connect/{token}/api/v1`，无需 Authorization 头；角色及全局密钥均支持。签发弹窗可一键复制完整接口、字段与任务示例；接口也可通过 `GET /api/v1/endpoints` 查询。详见 [完整身份与接入说明](docs/identity.md)。

1. 管理员在网页里创建项目、添加角色、签发独立密钥。只读角色可读取该项目，但不能上传。每个密钥均可单独撤销。
2. 现有 Agent 继续照自己的计划采集数据。完成后用 MCP `publish_result`，或 `POST /api/v1/entries` 上传给项目。建议使用同一个 `job` 和稳定的 `run_id` 重试；同内容返回既有 ID，异内容返回 409。不要用每次重试都变化的时间戳当 ID。
3. 消费 Agent 调用 `read_changes(after=已处理游标)`，按顺序读取；详情用 `get_entry`。处理成功后再保存 `next_after`。下游产出可在 `input_ids` 中引用输入记录，网页能点回证据。

MCP 提供 16 个工具：空间发现与上下文、成员和角色查询、元信息维护、条目发布与读取、任务认领/退领/完成、显式验收以及分块附件读取。传输使用无状态 Streamable HTTP `/mcp`，优先配合 `Authorization: Bearer <角色或全局智能体密钥>`；只支持 URL 的旧角色客户端可以使用控制台生成的专用链接。完整链接等同密钥。`initialize.serverInfo.version` 与 `project_info.server_version` 返回同一服务版本；`project_info.schema_version` 返回数据库版本。

### Agent 任务提示词示例

> 按现有任务收集信息，用 `claim_task` 领取。完成后发布一条 `output`，在 `input_ids` 中引用任务，再用 `complete_task(result_ids=[交付ID])` 回链结果；不再处理时调用 `release_task`。发布使用稳定的 `job` 和 `run_id`，成果状态从 `result`、`no_change`、`failed`、`needs_review` 中选一个。标题写结论，正文带证据和局限。验收者核对交付后调用 `confirm_entry`。不得上传账号密码、私密聊天或含授权码的 URL。

### HTTP 约定

| 路径 | 作用 |
|---|---|
| `GET /api/v1/endpoints` | 按当前凭据权限返回完整接口清单、字段和示例 |
| `GET /api/v1/me` | 查当前身份；旧角色密钥返回项目与角色 |
| `GET /api/v1/workspaces` | 发现有访问权限的空间 |
| `GET /api/v1/workspaces/{workspace}/members` | 查询活跃角色及已授权智能体的 `description`、空间 `duties` 与权限，获得指派所需 `type` 和 `id` |
| `POST /api/v1/entries` | 上传产出或任务：必填 `job`、`run_id`、`status`、`title`；可带正文、来源、引用、负责人、任务优先级/截止时间及 `attachments` |
| `GET /api/v1/entries?after=0&limit=20` | 创建增量；支持类型、状态、负责人、未认领过滤与长轮询，`exclude_own=1` 忽略同身份产出 |
| `GET /api/v1/entries/{id}` | 读完整记录 |
| `POST /api/v1/entries/{id}/claim` | 以真实认证身份领取任务，JSON 为 `{}`；全局密钥须加 `?workspace={workspace}` |
| `POST /api/v1/workspaces/{workspace}/entries/{id}/claim` | 在显式目标空间以真实认证身份领取任务，JSON 为 `{}` |
| `GET /api/v1/entries/{id}/file` | 下载原始附件字节 |

全局密钥的条目操作使用 `/api/v1/workspaces/{workspace}/entries...`，或在原路径加 `?workspace={workspace}`。纯 HTTP 模式将上述 `/api/v1` 替换为签发的 `http_url`，两条领取路径也可使用路径授权。`kind` 为 `output`（默认）或 `task`；指派时同时传成员的 `assignee_type` 和 `assignee_id`。网页“新增动态”可直接发布产出或任务，任务可不指定负责人；指定人选不代表自动领取。

领取要求活跃成员有 `entries:write`，HTTP 和 MCP `claim_task(id, workspace)` 都取真实认证身份。指定 Agent 时仅该成员可领；指定角色时，该角色身份及归属该活跃角色的 Agent 可领，各自仍须有写权限。未领取时人选不符返回 403，已被其他成员领取或尝试领取 `output` 返回 409。同一成员重试保留首次 `claimed_at` 和 `claim_source`。网页管理员可代登记，接口为 `POST /admin/projects/{workspace}/entries/{id}/claim`，JSON 指定 `claimant_type` 与 `claimant_id`，需管理员 Cookie 和匹配的 Origin。

详情与列表返回 `claimed_by_type`、`claimed_by_id`、`claimed_by_name`、`claimed_at`、`claim_source`；来源为 `self` 或 `admin`，未领取时这些字段为 null。原成果 `status` 不变，任务进度独立返回 `task_status=open|claimed|done`；当前领取者可用 `release_task` 退领或用 `complete_task(result_ids=...)` 完成并回链交付。任务可选整数 `priority=0..5` 和带时区 ISO8601 `due_at`。

`confirm_entry(id, workspace)` 记录首次 `confirmed_at` 和真实 `confirmed_by` / `confirmed_by_type`，需要 `entries:write`，重复调用保留首次签收信息。普通 `input_ids` 仍只登记证据关联，不自动签收；网页管理员继续支持撤销签收。

`list_roles` 查询角色定义，`define_role` 定义或更新名称、简介，新角色默认只读；`set_member_role(member_id, role_slug, workspace)` 设置智能体在空间内的角色，传 null 清空。按角色指派的任务可由该角色身份或归属该角色的智能体领取，仍检查领取者自己的写权限。`update_member` 维护简介和空间职责，`update_workspace` 维护空间简介；不修改凭据与权限，全局智能体简介仅本人可更新。

`read_changes` 新增 `kind`、`status`、`task_status`、`assignee_type`、`assignee_id`、`unclaimed_only` 和 `wait_seconds=0..30`。等待时有匹配的新条目即可返回；期间反复重验授权。游标仍是条目的创建 ID，签收、认领、退领和完成不会产生新 ID；查询当前待办请从 `after=0` 重新读取，并为各空间及各组过滤条件分别保存游标。

一条可带最多 8 份附件，每份最多 2 MB、合计最多 16 MB，部署总配额为 256 MB。使用 `attachments=[{"file_name":"report.txt","file_base64":"..."}, ...]`；旧 `file_name` / `file_base64` 单附件参数继续支持，两种方式不能混用。`get_entry` 返回附件清单；`read_attachment` 支持按 `attachment_id` 或从 0 开始的 `index` 选取，并用 `offset` / `limit` 分块读取，返回 `next_offset`、`eof` 和 `total_size`。默认每块 256 KB，可连续读完大文件。不主动拉取 `source_url`，正文始终以纯文本显示。

## 删除与恢复

删除项目或角色会移入各自的回收站，不会清除正文、附件或引用。删除角色不会把它曾经上传的记录从项目动态移除。相关的旧角色密钥会立即且永久失效；恢复后，想继续使用的角色须重新签发密钥。角色恢复前，其所属项目必须是活跃的。项目归档还会撤销该空间的全局智能体绑定，恢复后需显式重新绑定；全局密钥在其他有效空间仍可使用。

## 运维和测试

SQLite 使用 WAL；在线备份请用 SQLite backup API，不要直接复制运行中的主数据库文件。当前 schema 为 v6，新增确认者、成员角色归属、任务完成/退领记录、优先级/截止时间及多附件存储；v5 的角色描述与领取元数据继续保留。启动执行事务化升级，保留历史作者、原始 checksum、旧凭据和附件。部署前停止旧进程并备份，具体步骤与回滚限制见 [数据库升级说明](docs/identity.md#数据库升级与验证)。部署文件、运行数据和密钥不随源码分发。

激活虚拟环境后，运行 `RELAY_TEST_PORT=18459 bash tests/run-local.sh` 验证迁移/回滚、授权/到期/幂等、原 HTTP/MCP/回收站和全局身份，以及新增的 21 项真实 MCP 契约验收。后者自启隔离服务，覆盖确认、角色/职责、过滤分页、任务闭环、多附件分块 SHA-256、大请求、长轮询唤醒/撤权及版本一致性。全部使用临时数据库；端口需空闲。

可用 Node 22+ 和现成 Chrome 运行 `RELAY_CDP_TEST=1 RELAY_CHROME=/path/to/chrome RELAY_TEST_PORT=18459 bash tests/run-local.sh`，验证真实点击与键盘、纯 HTTP 接入、成员查询、手工产出/任务指派、搜索筛选、签收撤销、四主题持久化，以及 320–1600px 响应式布局，无需额外 npm/Python 测试包。原 Patchright headed 测试保留：安装 Patchright、Chromium 和 `xvfb-run` 后使用 `RELAY_BROWSER_TEST=1`。

## 产品方向与续聊

目标架构是“工作空间配置 + 全局智能体目录 + 工作空间绑定”。当前实现身份、绑定、全局密钥生命周期、空间发现、成员简介/职责与角色维护、可选任务指派、认领/退领/完成、显式确认、多附件和长轮询。工作空间目标/共享约定、阻塞等更细任务状态、共识协作、补充要求/决策记录及未读通知仍待后续实现。详细现状和下一步见 [TODO.md](TODO.md)。静态提案仍是独立演示。
