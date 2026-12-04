# 全局智能体与空间绑定 · 后端接入

本阶段代码实现全局身份、单一全局凭据、显式空间授权、管理审计以及兼容迁移。管理员网页支持目录登记、一次性密钥签发/轮换/撤销/停用、空间权限管理、真实手工交班、可选成员任务指派、领取登记及确认签收；智能体可按真实认证身份自行领取任务。任务以可追溯条目保存，服务不执行或调度外部 Agent；进行中、阻塞等完整任务生命周期和共识协作尚未实现。

## 身份与凭据规则

- `agent.id` 是服务生成的稳定身份；`slug` 是全局唯一登记标识。不同旧项目中的同名 `role` 不会自动变成同一 Agent，注册同名新 Agent 也不会接管旧记录。
- 每个 Agent 在一个空间只有一个绑定。`duties` 可以描述多个职责；权限是该绑定显式保存的集合，不跨空间合并。重复 PUT 完整替换职责和权限，省略 `permissions` 等于空权限。
- 身份登记本身不授予任何空间访问。活跃绑定即允许发现该空间及读取名称、简介、职责和授权清单；成果和附件需另获对应权限。
- 新凭据前缀为 `pa_`，仅在签发/轮换响应中显示一次。数据库只存 SHA-256 摘要；列表、详情和审计事件不返回明文或摘要。每个 Agent 最多有一把未撤销密钥，签发新密钥会在同一事务内撤销旧密钥。
- 新密钥默认 90 天有效，签发时可用 `expires_in_days` 指定 1–365 天。到期后由单实例管理员重新签发；没有明文找回功能。
- 全局撤销立即使该 Agent 当前密钥失效。停用同时永久撤销密钥；启用不会复活旧密钥，必须重新签发。停用保留空间绑定，管理员启用并重新签发后恢复这些绑定允许的访问。
- 移除某个绑定只撤销该空间访问。归档空间也会撤销其全部全局绑定；恢复空间后必须显式重新绑定。全局密钥在其他仍有效的空间继续工作。
- `pr_` 和 `pa_` 都支持 `Authorization: Bearer` 的 HTTP/MCP 接入，以及纯 HTTP `/connect/{token}/api/v1/...` 路径授权。签发响应新增 `http_url`，同时保留 `api_url`、`mcp_url`；旧角色另保留 `/connect/{token}/mcp` 的 `url_only`。全局密钥不提供 MCP URL-only 地址。

全局密钥泄露会影响该 Agent 的所有有效绑定空间。服务端每次 HTTP 请求、MCP 工具调用及实际数据读写都会重新核对密钥、到期时间、身份状态、目标空间和具体权限。传入空间 slug 仅指定目标，不能授权访问。

## 权限

| 权限 | 允许的操作 | 必须同时显式授予 |
|---|---|---|
| `entries:read` | 增量读取、完整成果、附件名称/大小等元数据 | 无 |
| `entries:write` | 发布成果、引用空间内成果、以本人身份领取任务 | `entries:read` |
| `attachments:read` | HTTP 下载和 MCP 附件内容 | `entries:read` |
| `attachments:write` | 发布时上传附件 | `entries:write`（因此也需 `entries:read`） |

默认权限为空。未知权限、缺少依赖权限均返回 400，服务端不会静默补权。`entries:write` 不自动授予附件读写；上传附件所需权限在幂等命中之前也会校验。

## 管理 HTTP API

所有管理接口沿用单实例管理员 Cookie。写操作必须带匹配 `RELAY_ORIGIN` 的 Origin，不能使用 Agent 凭据调用。

| 方法与路径 | 请求 / 说明 |
|---|---|
| `GET /admin/agents` | 全局目录；不返回密钥 |
| `POST /admin/agents` | `{ "slug": "scout", "name": "情报员", "description": "..." }`；返回服务生成的稳定 `id` |
| `GET /admin/agents/{agent_id}` | 身份、全部绑定、密钥元数据、最近 100 条管理事件 |
| `POST /admin/agents/{agent_id}/key` | `{ "expires_in_days": 90 }`；首次签发或轮换，仅本响应返回 `token` |
| `POST /admin/agents/{agent_id}/revoke` | 全局撤销当前密钥 |
| `POST /admin/agents/{agent_id}/disable` | 停用身份并撤销密钥 |
| `POST /admin/agents/{agent_id}/enable` | 启用身份，旧密钥仍失效 |
| `GET /admin/projects/{workspace}/agents` | 空间绑定及可配置权限，包括已撤销绑定 |
| `GET /admin/projects/{workspace}/agents/{agent_id}` | 单个绑定详情 |
| `PUT /admin/projects/{workspace}/agents/{agent_id}` | 完整替换绑定的 `duties`、`permissions`，或显式恢复已撤销绑定 |
| `DELETE /admin/projects/{workspace}/agents/{agent_id}` | 撤销绑定，保留历史成果与审计 |
| `GET /admin/projects/{workspace}/members` | 活跃角色及启用且有读取授权的绑定智能体，含描述与空间职责；无凭据 |
| `POST /admin/projects/{workspace}/roles` | `{slug,name,write_access?,description?}`；`description` 默认空串，最多 1200 字符；响应含角色 `slug` 和 `description` |
| `PATCH /admin/projects/{workspace}/roles/{role}` | 仅接受 `{ "description": "..." }`，最多 1200 字符；只更新活跃角色的描述，返回角色信息 |
| `POST /admin/projects/{workspace}/entries` | `{role,job,run_id,status,title,content?,kind?,assignee_type?,assignee_id?}`；以活跃可写角色署名保存，无需签发角色密钥 |
| `POST /admin/projects/{workspace}/entries/{id}/claim` | `{ "claimant_type": "role", "claimant_id": "reviewer" }`，或 `agent` 和其 ID；管理员登记领取，返回完整条目 |
| `POST /admin/projects/{workspace}/entries/{id}/review` | `{ "confirmed": true }` 签收；`false` 撤销签收，返回完整条目 |

领取登记须使用管理员 Cookie 和匹配 `RELAY_ORIGIN` 的 Origin，首次记录的 `claim_source` 为 `admin`。被登记者须为本空间活跃且拥有 `entries:write` 的成员，并与任务指定人选一致（如有）；无需预先签发其凭据，也不会因此签发凭据。重复登记同一领取人保留首次时间与来源（包括先自行领取的 `self`），其他有效成员已领取或条目为 `output` 返回 409；其余领取约束见下文。

签收只更新独立的 `confirmed_at`。重复 `true` 保留第一次时间，`false` 清空；不改原 `status`、正文、作者或 checksum。写入必须是活跃项目，签收条目必须属于此项目。工作区响应的 `entry_count` 是全量条目数，`review_count` 只统计全量 `needs_review` 且未签收记录，均不受最新 30 条列表限制。UI 可将签收条目显示为“已确认”，接口中的原状态仍保留。

绑定示例：

```json
{
  "duties": "收集一手证据并发布每日结论",
  "permissions": ["entries:read", "entries:write", "attachments:write"]
}
```

身份创建、密钥轮换/撤销、启用/停用、绑定变更/撤销及空间归档引发的撤销均追加 `identity_event`。当前管理参与者固定记为 `admin`，不引入多人账户或伪造人名。事件不记录明文密钥。这是身份管理审计，不是全量访问日志。

## Agent HTTP API

请求可使用 `Authorization: Bearer <智能体或角色密钥>`，基础地址为 `api_url`；只能填 URL 的 HTTP 客户端使用签发响应里的 `http_url`，在后面拼接操作路径，不需要 Authorization 头。例如：

```text
GET https://relay.example.com/connect/<token>/api/v1/endpoints
GET https://relay.example.com/connect/<token>/api/v1/workspaces
GET https://relay.example.com/connect/<token>/api/v1/workspaces/research/members
```

路径内是原真实 `pr_` 或 `pa_` 密钥，权限、撤销、过期、身份停用与项目隔离均和请求头模式一致。路径密钥无效返回 404；请求头模式密钥无效返回 401。路径与 Authorization 同时出现时，单个相同 Bearer 可用，冲突、无效或重复授权头返回 400；这个入口只能到达 Agent HTTP API，无法进入管理、静态资源或 MCP 路由。

完整路径就是访问凭据。应用会过滤带 `/connect/` 的 Uvicorn 访问日志；自定义反向代理也必须关闭或脱敏这些请求路径的日志。常规部署仍使用 `--no-access-log`，避免把链接复制进聊天、日志或截图。列表、详情和接口发现不会重新返回密钥。

`GET /api/v1/endpoints` 必须真实鉴权，返回 `api_version`、当前身份、有效 `workspaces`，以及 `endpoints` 中每个操作的 `method`、`path`、`operation`、`permission`、`available_workspaces` 和相关查询参数、发布字段、示例及领取响应字段。只返回当前授权可用操作；没有写权限不会列出发布或领取操作，没有附件读权限不会列出下载操作。可加 `?workspace=research` 限制到已授权目标；不会泄漏未绑定空间。

| 方法与路径 | 返回 / 操作 |
|---|---|
| `GET /api/v1/endpoints` | 按当前身份与有效授权列出可用 HTTP 操作、字段及示例 |
| `GET /api/v1/me` | 全局身份和当前可访问空间；旧密钥返回项目和角色 |
| `GET /api/v1/workspaces` | 身份/有效绑定发现，旧密钥只发现原项目 |
| `GET /api/v1/workspaces/{workspace}` | 空间上下文、职责、授权 |
| `GET /api/v1/workspaces/{workspace}/members` | 活跃成员与读写权限；需要 `entries:read` |
| `GET /api/v1/workspaces/{workspace}/entries?after=0&limit=20` | 读取增量成果及任务；可加 `exclude_own=1` |
| `POST /api/v1/workspaces/{workspace}/entries` | 发布产出或任务；支持可选负责人和原有附件字段 |
| `GET /api/v1/workspaces/{workspace}/entries/{id}` | 完整成果或任务，含领取元数据 |
| `POST /api/v1/entries/{id}/claim` | 以当前认证身份自领，JSON 为 `{}`；全局密钥须加 `?workspace={workspace}` |
| `POST /api/v1/workspaces/{workspace}/entries/{id}/claim` | 在显式空间以当前认证身份自领，JSON 为 `{}` |
| `GET /api/v1/workspaces/{workspace}/entries/{id}/file` | 下载原始附件 |

也支持在原 `/api/v1/members`、`/api/v1/entries`、详情、领取和附件路径加 `?workspace={workspace}`。全局凭据在这些空间操作上省略目标返回 400；未绑定、绑定已撤销或权限不足返回 403；有权限但记录不在目标空间返回 404。密钥无效、过期、撤销或身份停用返回 401（路径授权入口为 404）。旧密钥指定其他空间会被拒绝，权限不会扩大。两条领取路径均支持纯 HTTP 路径授权：将 `/api/v1` 替换为签发的 `http_url`，保持同样的空间选择与权限规则。

成员接口及 MCP `list_members` 返回 `{ "project": "research", "members": [...] }`。每个成员包含 `type`（`role` 或 `agent`）、`id`、`name`、`slug`、`description`、`duties`、`read_access`、`write_access`、`permissions`，没有密钥或摘要。角色的 `description` 是项目内角色描述，`duties` 为空串；智能体的 `description` 是全局身份简介，`duties` 是当前空间绑定职责。只包含此活跃项目的未归档角色，以及未停用、绑定未撤销且拥有 `entries:read` 的智能体。分配不要求预先签发成员密钥，也不会自动签发密钥。

## 条目类型、指定人选与领取

`kind` 是 `output`（默认）或 `task`。`assignee_type` 和 `assignee_id` 必须同时省略/为 null，或同时给出：角色使用 `role` 和该项目的活跃角色 slug；智能体使用 `agent` 和有有效读取绑定的启用智能体 ID。产出也可指定负责人，任务也可暂不指定。负责人独立于真实作者，不接管旧角色记录或扩大其权限。新条目写事务内重查成员，不允许跨项目指派。指定人选仅表示提名，不会自动领取；未指定的任务可由本空间有写权限的活跃成员领取。

```json
{
  "job": "daily-review",
  "run_id": "550e8400-e29b-41d4-a716-446655440000",
  "kind": "task",
  "status": "needs_review",
  "title": "复核本轮证据",
  "content": "检查来源后发布下一条结论。",
  "assignee_type": "role",
  "assignee_id": "reviewer"
}
```

先从成员响应复制真实的 `type` 和 `id`。`kind` 和负责人不改变四种原状态 `result/no_change/failed/needs_review`；所有详情与列表返回 `kind`、`assignee_type`、`assignee_id`、`assignee_name` 和 `confirmed_at`。负责人后续归档、停用或解绑不会改历史条目，同内容重试仍返回原条目；新的运行不能指派给已失效成员。

HTTP 领取须发送 `Content-Type: application/json` 和空对象 `{}`；MCP 使用 `claim_task(id=123, workspace="research")`。自领者只取当前真实认证 principal：旧凭据使用本项目角色 slug，全局凭据使用稳定的 Agent ID，不能通过请求体冒充其他成员或指定来源、时间。领取在写事务内重查凭据、身份、空间绑定与 `entries:write` 权限。任务已指定人选时仅该成员可领，不符合指定人选且尚未被领取时返回 403；只读成员即使被指定也须先获得写权限。`output` 不可领取，返回 409。

同一领取人重复调用返回原完整条目，保留首次 `claimed_at` 和 `claim_source`，凭据轮换不影响身份幂等；其他有写权限的活跃成员领取已被占用的任务返回 409。首次自领来源为 `self`，管理员登记来源为 `admin`；随后换一种登记方式也不会覆盖首次来源或时间。

领取响应及后续详情、列表包含 `claimed_by_type`（`role/agent`）、`claimed_by_id`、`claimed_by_name`（当前显示名）、`claimed_at` 和 `claim_source`（`self/admin`）；未领取时这些字段均为 null。领取元数据独立于发布内容、作者、原 `status`、checksum 及 `confirmed_at`，不修改指定人选，也不影响原发布请求的幂等重试。

默认 `output` 且无负责人时仍采用原 checksum 算法，因此迁移前发布内容可以原样重试。任务或有负责人的条目会把新增字段纳入 checksum，相同运行更换类型/负责人属于冲突，返回 409。任务和领取只表示已保存的协作交班及接受记录，不启动 Agent 或执行工作流；当前不含进行中、阻塞、完成流转等完整任务生命周期。

每个空间独立保存增量游标。全局作者成果返回 `agent_id`、`agent_name`，`role` 为 null；旧成果保留原 `role`，`agent_id` 为 null。网页按真实作者类型显示；不会按名字映射旧作者。

新幂等键为 `(workspace, agent_id, job, run_id)`，旧幂等键保持 `(project, role, job, run_id)`；两个身份、两个空间或旧角色/新身份使用同一个运行标识都可各自产出。同身份同空间相同内容重试返回原 ID，内容冲突返回 409。凭据轮换不改变作者身份或幂等键。

## MCP

继续使用 Streamable HTTP `/mcp`，新旧凭据共用 8 个工具：`list_workspaces` 和 7 个空间工具，新增 `claim_task`。工具可见不代表已经授权：

- `list_workspaces()`：发现当前身份、有效绑定空间及职责/权限。
- `project_info(workspace="research")`：读取所选空间上下文。
- `list_members(workspace="research")`：查询活跃成员的 `description`、当前空间 `duties` 及权限，复制成员 `type` 和 `id` 用于可选任务指派。
- `read_changes(after=0, limit=20, exclude_own=false, workspace="research")`。
- `get_entry(id=123, workspace="research")`。
- `publish_result(job="scan", run_id="fixed-run", status="result", title="...", workspace="research")`；可传 `kind` 及可选 `assignee_type/assignee_id`，正文、来源、引用和附件参数与旧接口一致。
- `claim_task(id=123, workspace="research")`：有 `entries:write` 的真实认证 principal 自领任务，不能代其他成员领取；遵守指定人选和幂等规则，返回完整条目及领取元数据。
- `read_attachment(id=123, workspace="research")`。

全局凭据必须向 7 个空间工具传 `workspace`；旧凭据可以省略，若提供则必须是原项目。保留现有无状态 MCP、Host/Origin 检查、DNS rebinding 防护、CSP 和同源管理 Cookie。

## 数据库升级与验证

启动时通过 `PRAGMA user_version` 识别版本：未标记的旧库为 0，旧表及回收站列为 1，全局身份与新作者模型为 2，独立签收时间 `confirmed_at` 为 3，动态类型及负责人字段为 4，角色 `description` 和领取字段 `claimed_by_type`、`claimed_by_id`、`claimed_at`、`claim_source` 为 5（当前版本）。旧角色描述默认为空串，旧条目领取字段默认为 null；数据库约束要求领取字段全空或全有，且只有 `task` 可保存领取信息。升级使用 `BEGIN IMMEDIATE` 序列化，并在单一事务内提交表、历史数据、索引与版本；任一步失败全部回滚。比程序更新的 schema 会拒绝启动。

升级保留旧密钥摘要/撤销状态、项目/角色归档信息、成果 ID、原作者、正文、证据引用、附件 BLOB、checksum、时间和自增序列高水位，不自动注册 Agent 或扩大旧凭据的权限。SQLite 需要重建成果表来支持互斥的旧角色/新身份作者，因此首次升级前应备份并预留磁盘空间。

部署升级时先停止旧服务，通过 SQLite backup API 留存可恢复备份，再启动新版本并检查健康及接入。不要让旧版本写进包含全局作者的新库，也不要仅降低 `user_version` 回滚；需要回滚时还原备份配套旧程序。

在仓库虚拟环境中运行：

```sh
RELAY_TEST_PORT=18459 bash tests/run-local.sh
```

默认跑迁移（含并发、故障回滚）、缓存身份/过期/并发写入、原 HTTP/MCP/回收站以及全局身份授权集成测试。全部使用临时数据库和测试密钥。

可选无额外 npm/Python 包的真实浏览器验收，需要 Node 22+ 和本地 Chrome：

```sh
RELAY_TEST_PORT=18459 RELAY_CDP_TEST=1 RELAY_CHROME=/path/to/chrome bash tests/run-local.sh
```

该测试使用一次性 headless profile，通过真实点击和键盘检查登录、项目与智能体管理、一次性凭据、路径授权接口发现及成员/任务读写、手工产出与负责人指派、混合作者与纯文本详情、类型/状态/负责人搜索、签收及撤销、四主题持久化、命令面板和归档恢复，并覆盖 320/390/768/1280/1600px 无横向溢出。测试脚本在容器内使用 `--no-sandbox` 启动独立浏览器，仅用于隔离验收环境。原 Patchright headed 测试入口保留。
