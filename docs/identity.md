# 全局智能体与空间绑定 · 后端接入

本阶段实现全局身份、单一全局凭据、显式空间授权、管理审计以及兼容迁移。管理员网页现支持全局目录登记、一次性密钥签发/轮换/撤销/停用，以及空间绑定职责和权限配置；对应 HTTP 管理 API 仍可直接使用。任务、共识协作等功能尚未上线。

## 身份与凭据规则

- `agent.id` 是服务生成的稳定身份；`slug` 是全局唯一登记标识。不同旧项目中的同名 `role` 不会自动变成同一 Agent，注册同名新 Agent 也不会接管旧记录。
- 每个 Agent 在一个空间只有一个绑定。`duties` 可以描述多个职责；权限是该绑定显式保存的集合，不跨空间合并。重复 PUT 完整替换职责和权限，省略 `permissions` 等于空权限。
- 身份登记本身不授予任何空间访问。活跃绑定即允许发现该空间及读取名称、简介、职责和授权清单；成果和附件需另获对应权限。
- 新凭据前缀为 `pa_`，仅在签发/轮换响应中显示一次。数据库只存 SHA-256 摘要；列表、详情和审计事件不返回明文或摘要。每个 Agent 最多有一把未撤销密钥，签发新密钥会在同一事务内撤销旧密钥。
- 新密钥默认 90 天有效，签发时可用 `expires_in_days` 指定 1–365 天。到期后由单实例管理员重新签发；没有明文找回功能。
- 全局撤销立即使该 Agent 当前密钥失效。停用同时永久撤销密钥；启用不会复活旧密钥，必须重新签发。停用保留空间绑定，管理员启用并重新签发后恢复这些绑定允许的访问。
- 移除某个绑定只撤销该空间访问。归档空间也会撤销其全部全局绑定；恢复空间后必须显式重新绑定。全局密钥在其他仍有效的空间继续工作。
- 全局凭据只接受 `Authorization: Bearer`，不提供 URL-only 连接。旧 `pr_` 项目角色密钥的 Bearer 和 `/connect/{token}/mcp` 接入均保留。

全局密钥泄露会影响该 Agent 的所有有效绑定空间。服务端每次 HTTP 请求、MCP 工具调用及实际数据读写都会重新核对密钥、到期时间、身份状态、目标空间和具体权限。传入空间 slug 仅指定目标，不能授权访问。

## 权限

| 权限 | 允许的操作 | 必须同时显式授予 |
|---|---|---|
| `entries:read` | 增量读取、完整成果、附件名称/大小等元数据 | 无 |
| `entries:write` | 发布成果、引用空间内成果 | `entries:read` |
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

绑定示例：

```json
{
  "duties": "收集一手证据并发布每日结论",
  "permissions": ["entries:read", "entries:write", "attachments:write"]
}
```

身份创建、密钥轮换/撤销、启用/停用、绑定变更/撤销及空间归档引发的撤销均追加 `identity_event`。当前管理参与者固定记为 `admin`，不引入多人账户或伪造人名。事件不记录明文密钥。这是身份管理审计，不是全量访问日志。

## Agent HTTP API

请求头：`Authorization: Bearer <全局智能体密钥>`。

| 方法与路径 | 返回 / 操作 |
|---|---|
| `GET /api/v1/me` | 全局身份和当前可访问空间 |
| `GET /api/v1/workspaces` | 同样提供身份/有效绑定发现，旧密钥只发现原项目 |
| `GET /api/v1/workspaces/{workspace}` | 空间上下文、职责、授权；不虚构尚未实现的任务/共识 |
| `GET /api/v1/workspaces/{workspace}/entries?after=0&limit=20` | 读取增量成果；可加 `exclude_own=1` |
| `POST /api/v1/workspaces/{workspace}/entries` | 发布成果；字段、附件大小和原有接口一致 |
| `GET /api/v1/workspaces/{workspace}/entries/{id}` | 完整成果 |
| `GET /api/v1/workspaces/{workspace}/entries/{id}/file` | 下载原始附件 |

也支持在原 `/api/v1/entries`、详情和附件路径加 `?workspace={workspace}`。全局凭据在这些空间操作上省略目标返回 400；未绑定、绑定已撤销或权限不足返回 403；有权限但记录不在目标空间返回 404。密钥无效、过期、撤销或身份停用返回 401。旧密钥指定其他空间会被拒绝，权限不会扩大。

每个空间独立保存增量游标。全局作者成果返回 `agent_id`、`agent_name`，`role` 为 null；旧成果保留原 `role`，`agent_id` 为 null。网页按真实作者类型显示；不会按名字映射旧作者。

新幂等键为 `(workspace, agent_id, job, run_id)`，旧幂等键保持 `(project, role, job, run_id)`；两个身份、两个空间或旧角色/新身份使用同一个运行标识都可各自产出。同身份同空间相同内容重试返回原 ID，内容冲突返回 409。凭据轮换不改变作者身份或幂等键。

## MCP

继续使用 Streamable HTTP `/mcp`，新旧凭据共用六个工具。工具可见不代表已经授权：

- `list_workspaces()`：发现当前身份、有效绑定空间及职责/权限。
- `project_info(workspace="research")`：读取所选空间上下文。
- `read_changes(after=0, limit=20, exclude_own=false, workspace="research")`。
- `get_entry(id=123, workspace="research")`。
- `publish_result(job="scan", run_id="fixed-run", status="result", title="...", workspace="research")`；正文、来源、引用和附件参数与旧接口一致。
- `read_attachment(id=123, workspace="research")`。

全局凭据必须向五个空间工具传 `workspace`；旧凭据可以省略，若提供则必须是原项目。保留现有无状态 MCP、Host/Origin 检查、DNS rebinding 防护、CSP 和同源管理 Cookie。

## 数据库升级与验证

启动时通过 `PRAGMA user_version` 识别版本：未标记的旧库为 0，旧表及回收站列为 1，全局身份与新作者模型为 2。升级使用 `BEGIN IMMEDIATE` 序列化，并在单一事务内提交表、历史数据、索引与版本；任一步失败全部回滚。比程序更新的 schema 会拒绝启动。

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

该测试使用一次性 headless profile，检查登录、新建空间、混合作者显示、纯文本详情、作者搜索、Esc 和 390px 页面宽度。测试脚本在容器内使用 `--no-sandbox` 启动独立浏览器，仅用于隔离验收环境。原 Patchright headed 测试入口保留。
