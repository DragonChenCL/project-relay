# Project Relay · 续聊 / TODO

> 新对话开始时先读本文和根目录 `README.md`，再执行 `git status --short`。不要假设下面的设计目标已经落到后端；先核对工作树和测试，再接着做。

## 一句话目标

把 Project Relay 演进成多智能体协作工作台：以工作空间为共享边界，智能体只注册一个全局身份，再按空间绑定权限和职责；工作空间通过 MCP 给绑定的智能体提供可授权的上下文、共享共识、任务和成果。Relay 负责共享、留痕和协调，不运行/调度外部 Agent。

## 用户已确认的方向

- **工作空间配置**：配置工作空间目标、简介和共享约定。
- **智能体配置**：建立全局智能体目录；同一智能体只注册一次。
- **工作空间绑定智能体**：身份登记不自动授予数据访问；由空间绑定配置职责和能力。Agent 经 MCP 了解自己可访问的空间、权限、共识和工作项。
- **身份凭据**：用户选择“全局身份 + 一把全局凭据”。这意味着该凭据泄露会扩大到该 Agent 所有绑定空间；必须在每次 MCP/HTTP 调用时服务端校验目标空间的有效绑定与具体权限，并提供全局撤销/轮换。不能仅靠模型上下文、工具列表或前端隐藏来授权。
- **人类管理**：第一版沿用当前单实例管理员，不新增多人账号/空间成员角色。
- **共识文件**：用户倾向成员共同实时编辑，而非只允许 Agent 提议后管理员审批。实现前仍需确认“成员”具体包括管理员、Agent 还是两者，并明确草稿/发布、版本历史、并发冲突和审计语义；不应让 Agent 静默覆盖当前正式共识。
- **第一版协作范围**：用户选择了轻量任务清单、待确认闭环、共识/决策记录、通知与未读游标。任务仅记录目标、负责人/认领、状态和结果，不触发或调度外部 Agent。

## 当前实现事实（不要误判）

- 工作空间仍存为 `project`；现已新增全局 `agent`、`agent_credential`、`project_agent` 绑定与 `identity_event` 管理审计。`agent.archived_at` 软归档保留历史作者标识与名称；旧 `role` 和 `credential` 原样兼容，旧 token 不会扩大空间权限。
- 新凭据 `pa_` 仍以 SHA-256 摘要校验；当前签发的全局密钥另外以 AES-256-GCM 加密保存在数据库，并由 `data/credential-encryption.key`（权限 600）提供独立密钥材料，管理员可事后查看/复制。旧凭据仍只有摘要、无法找回；管理员专属清单提供轮换重签入口。默认 90 天有效（可配置 1–365 天），同一 Agent 最多一把未撤销密钥，轮换原子撤销旧密钥。`pr_` 与 `pa_` 均支持 Bearer HTTP/MCP 和纯 HTTP `/connect/{token}/api/v1/...` 路径授权；旧 `pr_` 的 URL-only MCP 保留，全局凭据无 MCP URL-only。签发弹窗可复制 HTTP 接入说明，`GET /api/v1/endpoints` 可按实际授权发现接口。
- 每个 Agent 每个空间一条绑定，职责为文本，权限显式设置且默认空。四项权限为 `entries:read/write`、`attachments:read/write`，读写依赖由服务端验证。每次 HTTP/MCP 与实际数据读写都重新验证身份、密钥、绑定及权限，不依赖缓存上下文。
- 新 entry 作者为稳定 `agent_id`、`role=NULL`；旧 entry 保留原 `role`、`agent_id=NULL`，不按同名角色归并。全局作者的幂等键为 workspace+agent+job+run_id；旧键保持不变。原成果、ID、时间、checksum、来源、引用、附件及自增高水位均保留。
- `relay_schema.py` 使用 `PRAGMA user_version` 和单事务迁移至 **v9**；v9 新增 `entry_read(entry_id, reader_type, reader_id, read_at)` 与读者索引，不预填历史已读；v8 增加智能体归档标记及凭据密文/前缀列，v7 增加空间目标/共享约定，旧密钥摘要与全部历史数据保留。v6 的确认者、成员角色归属、任务完成/退领记录、优先级/截止时间及多附件，以及 v5 的角色描述与领取元数据继续保留。支持失败回滚、重复启动、并发启动和未来版本拒绝；升级前停止旧程序并备份。
- MCP 共 **17 个工具**：在此前 16 个空间/条目/任务/成员工具上新增 `mark_read`。全局凭据调用空间工具仍须显式目标；服务版本在 `initialize` 和 `project_info` 中可查。
- 成员查询包含简介、空间职责、角色归属及权限。MCP 可维护简介、职责和空间简介；通过 MCP 更新的全局智能体简介仍只允许本人修改。管理员可通过 PATCH HTTP API 更新智能体名称和全局简介。维护操作不修改权限或签发凭据。角色定义和归属不继承权限，按角色指派可由对应角色身份或归属该角色的成员领取。
- 动态保持 `kind=output|task` 及独立作者、负责人、实际领取者。真实认证身份可认领、退领、完成；任务进度为 `open → claimed → done`，退领回 `open`。可选优先级/截止时间，完成结果通过 `result_ids` 与成果 `input_ids` 双向回链；不启动外部 Agent。
- 领取及签收不改原文、原四种成果状态或 checksum。确认保存真实确认者和首次时间；普通引用不自动验收。MCP 可显式确认，管理员仍可撤销。
- `read_changes` 支持类型、成果/任务状态、负责人、未认领/未读过滤和 0–30 秒长轮询。`read_changes` / `get_entry` 返回调用者视角 `read`；单条详情另有 `readers` 实际已读名单与 `unread_by` 当前未读成员，网页抽屉显示非空名单及首次已读时间，列表不附带。作者自己恒已读且不进入任一名单，读取不自动标记，`mark_read(entry_ids, workspace)` 在读权限内原子标记本人已读，1–100 项、重试保留首次时间、无权或空间外/不存在条目整批拒绝。全局智能体与旧角色身份隔离，密钥轮换保留进度。游标仍是创建 ID，可变视图从 `after=0` 重查，各空间及过滤条件应单独保存游标。
- 一条最多 8 份附件，每份 2 MB；MCP 可按 ID/序号分块读取，保留旧单附件参数与下载路径。
- 空间归档继续撤销全局绑定，恢复后需显式重新绑定；智能体归档会立即撤销全部凭据、解除所有空间绑定并保留历史作者记录。网页保留四主题、智能体编辑/删除、凭据清单与密钥查看/轮换；动态列表以作者/时间/ID、标题、统一标记三层紧凑显示，详情保持安全 Markdown 与正常阅读字号。
- **尚未实现**：阻塞等更细任务状态、共识文档/实时协作、待确认补充要求与决定、决策记录、webhook、人类管理员未读及通知推送。Agent 独立已读状态已实现；空间目标/共享约定已实现（2026-12-04）：MCP 读写及网页现有信息位展示。
- 历史验收见下方各轮记录；条目详情已读名单这轮基于 `main@5748e23` 的 85 项单测、34 项 MCP 契约及 HTTP/MCP、回收站、全局身份集成扩充，最终统计见本轮验收记录。
- **运行边界**：本轮仅对源码和临时数据库实施、验收；现有运行实例的升级状态需单独确认，不等于已经部署。

## 本轮条目详情已读名单（2026-12-05）

- [x] 从干净 `main@5748e23` 新建 `feat/entry-readers`；复用 schema **v9** 的 `entry_read`，未改 schema 或迁移。所有验收使用临时数据库；本轮不合并、不部署。
- [x] 后端：`entry_view()` 增加 `readers: [{type,id,name,read_at}]` 与 `unread_by: [{type,id,name}]`，覆盖 MCP、Agent HTTP（Bearer / 路径授权、隐式 / 显式空间）及管理员详情。列表与 `read_changes` 不携带名单；GET 接口目录的 `response_fields` 已同步。
- [x] 口径：`readers` 仅取非作者的实际已读行，按 `read_at` 升序、同时间按 `type/id` 排序，保留解绑/停用/归档及其他非成员的历史行；显示名使用当前 Agent 或本空间角色名称，归档身份仍解析，身份行缺失时为 null。`unread_by` 从 `project_members` 当前活跃角色及具有 `entries:read` 的有效 Agent 绑定枚举，减去作者和已读者，按 `(type,id)` 区分；不要求成员持有有效密钥，不追踪人类管理员。作者即使显式标记也不进入任一名单。
- [x] 网页：详情元信息显示「已读：名字（时间）、…」和「未读：名字、…」，对应名单为空即隐藏，名称缺失回退 ID；使用安全文本节点和现有 `.meta` 样式，名单独占可换行行。
- [x] 文档：README 与身份/API 文档补齐字段结构、当前成员范围、历史读者与作者排除规则；保留 schema v9。
- [x] 测试补齐：新增 6 项条目读者单测（entries 合计 14 项），覆盖角色/Agent 作者排除（含显式已读行）、已读不进未读、同名身份区分、首次时间排序、当前/归档/缺失名称、成员权限与绑定变更、非成员历史读者、空名单与管理员排除，以及全部 HTTP 详情入口和列表不附带名单。新增 1 项真实 MCP 契约（合计 35 项），断言 `get_entry` 两份名单及调用者 `read` 视角、历史读者与列表边界；access 既有用例补充详情 `response_fields` 结构断言。
- [x] 主线程亲跑最终全套：`RELAY_PYTHON=.venv/bin/python RELAY_TEST_PORT=18533 RELAY_CDP_TEST=1 RELAY_CHROME=/home/hatch/.cache/puppeteer/chrome/linux-158.0.8127.91/chrome-linux64/chrome RELAY_SCREENSHOT_DIR=/home/hatch/workspace/project-relay/.relay/entry-readers-acceptance-18533/screenshots PYTHONUNBUFFERED=1 bash tests/run-local.sh`，用 `pipefail` 与 `tee` 保存完整日志，**总退出码 0**。**91 项单测**（deploy 12 / schema 26 / authorization 9 / entries 14 / access 6 / tasks 8 / claims 12 / agent_admin 4）、**35 项真实 MCP 契约**（65.723s），以及 check / trash / agents **三个集成脚本**同一次全部通过。
- [x] 真实浏览器：Node v24.22.1 + Chrome 158.0.8127.91，通过真实 MCP `mark_read` 创建已读行，覆盖作者排除、解绑后的历史读者、只读未读成员、首次已读时间、名称缺失回退、空名单隐藏和 HTML 样式名称安全显示；**四主题 × 320/390/768/1280/1600px 共 20 组已读/未读布局**无横向溢出或重叠，长名单完整换行。原有 20 组紧凑列表、21 组安全 Markdown 与交互检查继续通过；browser errors / external requests / unexpected HTTP errors 均为 `[]`。浏览器验收口径为 CDP；备用 Patchright headed 入口未运行。
- [x] 交付复核：最终代码差异、Python/JS 语法与 `git diff --check` 通过。完整日志留在忽略目录 `.relay/entry-readers-acceptance-18533/run-local.log`，7 张无凭据截图在其 `screenshots/`，包含 `readers-mobile.png`（320px）与 `readers-desktop.png`（1600px）；截图已生成，布局以 CDP 实际几何、换行和安全文本断言验收。

## 本轮紧凑动态与智能体已读（2026-12-04）

- [x] 从干净的本地 `main`（c923fcf）创建 `feat/compact-feed-unread` 后实施。所有变更仅在该分支；不 push、不合并、不部署，不修改运行实例或业务数据。
- [x] 动态密度：作者/时间/ID、标题、统一标记收为三层；桌面行上下边距 10px、移动端 9px，作者 13px、标题 14px、标记 11px，附件/引用与长批次信息可换行。保留标题及整行点击详情、四主题和 16px 安全 Markdown 正文。
- [x] Schema **v8→v9**：追加一条事务迁移，新建 `entry_read(entry_id, reader_type, reader_id, read_at)` 及读者索引；复合主键幂等，不预填历史状态，保留全部历史表、数据与自增高水位。新增 5 项迁移测试（schema 合计 26 项），覆盖 v8 富数据保留、约束、重启保持及建表/索引/更新版本后的失败回滚重试。
- [x] MCP：共 **17 工具**，新增 `mark_read(entry_ids, workspace)`；1–100 项（去重前），只需 `entries:read`，取真实稳定身份，重复保留首次时间，任一 ID 不在选定空间/不存在则整批报错、零写入。`read_changes(unread_only=false)` 与 `get_entry` 返回调用者视角布尔 `read`；作者自己永远已读，读取不自动标记，智能体/旧角色/空间互不混淆，凭据轮换保留状态。
- [x] 测试补齐：新增 8 项真实 MCP 契约（总计 34 项），覆盖自身/他人 read、幂等/密钥轮换、边界/原子失败、100 个不同 ID 与并发重试、SQL 未读组合过滤/分页、权限变更、旧角色兼容和未读长轮询；新增 3 项授权单测（总计 9 项）覆盖缓存身份生命周期重验、存储异常回滚与并发首次时间。旧领取/集成断言按各调用者 read 视角对齐。
- [x] 文档：README、docs/identity.md 统一 schema v9、17 工具、参数、首次时间、批次错误和身份隔离口径，区分已读与验收、创建游标与当前未读。
- [x] 最终全套：执行 `RELAY_PYTHON=.venv/bin/python RELAY_TEST_PORT=18531 bash tests/run-local.sh`，同时导出 `RELAY_CDP_TEST=1`、Chrome 158.0.8127.91 路径与截图目录，**总退出码 0**。85 项单测（deploy 12 / schema 26 / authorization 9 / entries 8 / access 6 / tasks 8 / claims 12 / agent_admin 4）、34 项真实 MCP 契约，以及 check / trash / agents 三个集成脚本同一次全部通过，各模块退出码均为 0。首次业务与 CDP 已全绿，但外层 tee 的临时日志目录缺失导致总退出码 1；改存仓库忽略目录后已完整重跑至 0。
- [x] CDP 与复核：Node v24.22.1 + Chrome 158 验证四主题 × 320/390/768/1280/1600px 共 **20 组紧凑列表布局**；普通行高度为移动端 86.83px、桌面 88.83px，长批次/作者/标记无溢出无重叠。**21 组 Markdown 检查**（首次详情＋20 组矩阵）保持正文 16px、行高 31.2px、对比度至少 6.23:1、危险 HTML/URL 不执行、长代码局部滚动；详情、附件与引用跳转均通过。浏览器 errors / external / unexpectedHTTP 均为 `[]`。最终 diff、JS 语法及 `git diff --check` 通过；运行日志与五张无凭据截图保留于忽略目录 `.relay/compact-feed-unread-acceptance-18531/`。
- Patchright headed 备用入口未运行：虚拟环境未安装 `patchright`，CDP 为本轮实际浏览器验收口径；`tests/browser.py` 仅做语法检查并同步当前定位/Markdown 断言。
- [x] 合并与部署（2026-12-04，维护者执行）：分支已并入 `main`（合并提交 0883e5b），维护者在合并后亲跑全套全绿（85 单测 + 34 契约 + 集成，退出码 0）；已部署至生产机（188.239.22.131:/opt/project-relay-docker），容器 healthy，线上库 user_version 已升至 9、entry_read 表在位；MCP 实测 project_info 返回 schema_version 9，`read_changes(unread_only=true)` 与 `mark_read` 线上端到端通过（存量未读 1/2/4/7 标记后仅余新到条目）。回滚材料：deploy 自带备份、数据副本 data.bak-20261204-v9、旧代码包 /opt/project-relay-code-bak-20261204-v9.tar.gz。GitHub 照例以连接器快照同步。

## 本轮 MCP 缺陷修复（2026-12-04）

- [x] 定位真实仓库并重跑原有 65 项单测、HTTP/MCP、回收站、全局身份基线。
- [x] 后端 v6 迁移及八项能力实现，保持历史作者、checksum 和凭据隔离；16 项迁移/回滚单测通过。
- [x] 真实 MCP 契约验收：21 项全部通过，覆盖确认、角色/职责、组合过滤与分页、任务闭环、多附件分块、长轮询及版本；435477 字节附件分 7 块读回 SHA-256 一致，2×2000000 字节上传和 8 文件边界通过。
- [x] 最终隔离回归与文档核对：主线程执行 `RELAY_PYTHON=/workspace/project-relay/.venv/bin/python RELAY_TEST_PORT=18517 bash tests/run-local.sh`，退出码 0；67 项单测（deploy 11/schema 16/authorization 6/entries 8/access 6/tasks 8/claims 12）和 21 项真实 MCP 同一次全绿，随后 `check`/`trash`/`agents` 集成全部通过。代码复核与 `git diff --check` 通过。服务版本 4.0.0、schema 6、MCP 16 工具。
- 本轮仅修改源码并用临时库验收；尚未更新运行实例，也未提交或推送本轮改动。

## 本轮智能体管理与动态页改进（2026-12-04）

- [x] 智能体软归档删除：归档立即撤销全部凭据、解除空间绑定，历史动态与作者标识保留；管理员可 PATCH 智能体名称与全局简介（MCP 侧本人改简介规则不变）。
- [x] 管理员凭据清单与查看/轮换：新签发凭据以 AES-256-GCM 加密保存（密钥文件 `data/credential-encryption.key`，0600），管理员可事后查看/复制；旧仅摘要凭据不可恢复、提供轮换重签；部署备份已包含加密密钥文件，密钥缺失时读取报错、不静默生成替代密钥。安全模型变化与风险已写入 README。
- [x] 项目动态页：列表突出智能体名称、仅保留标记信息（作者/时间/类型/状态/附件/引用），不再展示正文概要，点击进详情；详情正文改为安全 Markdown 渲染（DOM 文本节点构建、链接仅限 http(s)）与正常阅读字号，四主题保留。
- [x] 验收：维护者执行 `RELAY_PYTHON=.venv/bin/python RELAY_TEST_PORT=18527 bash tests/run-local.sh` 退出码 0；单测 deploy 12/schema 17/authorization 6/entries 8/access 6/tasks 8/claims 12/agent_admin 4 与 21 项真实 MCP 契约全绿，check/trash/agents 集成通过；前端改动经代码复核（Markdown 渲染与转义、列表无正文概要、详情接入 markdownBody）。
- 注意：本分支 schema 同样升至 v7（智能体归档列＋凭据密文列），与 feat/workspace-goal-conventions 的 v7（空间 goal/conventions 列）是两条独立迁移，合并时须将后合者顺延为 v8 并重跑全套测试。（已于下方合并记录中处理完毕。）

## 两批合并记录（2026-12-04）

- [x] 合并：`feat/workspace-goal-conventions` 与 `feat/agent-admin-activity` 已先后并入 `main`（合并提交 dac6319、fe79a40）。两条迁移按 workspace_context → agent_archive_and_credential_cipher 顺序衔接，schema 顺延为 **v8**；README、TODO 与 docs/identity.md 的版本叙述已统一为 v8。
- [x] 测试对齐：schema 测试中按 v7 单步迁移的用例改为截断迁移链验证（同时替换 MIGRATIONS 与 SCHEMA_VERSION），凭据迁移用例与 MCP 契约的最终版本断言改为 v8。合并后全套 `tests/run-local.sh` 全绿：单测 77 项 + MCP 契约 26 项 + 集成全过。
- [x] 部署：2026-12-04 已同步代码至生产机（188.239.22.131:/opt/project-relay-docker）并执行 deploy.sh，容器 healthy；线上库 user_version 已升至 8、原有 7 条 entry 完好，新列（goal/conventions、archived_at、encrypted_token/token_prefix）均在位；公网 /healthz 与 MCP project_info 实测 schema_version=8。回滚材料：deploy 自带备份 data/backups/20261204T092504Z-*、整目录数据副本 data.bak-20261204-merge、旧代码包 /opt/project-relay-code-bak-20261204.tar.gz。
- [x] GitHub 同步：本机无 GitHub 推送凭据（clone 为匿名只读），经用户选定改走 GitHub 连接器快照同步——将本地 main 相对 origin 的 14 个变更文件以一笔快照提交推到远端 main，内容与本地合并后代码一致；本地细粒度提交历史仍保留在本地仓库。

## 上轮收尾记录（2026-12-04，历史）

- [x] `TODO.md` 状态同步：核对 schema v5、MCP 8/7、成员简介/职责及指派/领取边界，保留长期 backlog。
- [x] 其余文档同步：另一 Agent 已完成 `README.md`、`docs/identity.md` 并限定这两个文件通过 `git diff --check`，主线程已确认。
- [x] 最终隔离回归：主线程已确认测试 Agent 在隔离端口 18505 另跑最终 suite 与 CDP，退出码为 0；65 项单测、`check`/`trash`/`agents` 与 CDP 五档宽度全部通过，`errors`/`external`/`unexpectedHTTP` 均为 `[]`；代码只读复核通过。备用 `tests/browser.py` 仅 AST 语法检查通过，Patchright 未安装，未运行该备用浏览器验收。
- [ ] 备份、停旧实例并升级验收：确认目标实例，先备份再停旧程序，完成 schema v5 升级及真实实例验收后回填；当前尚未完成。
- [x] 本地 Git 提交：已创建功能提交；最终提交号以推送前的 Git 记录为准。
- [x] 远端推送：已使用项目授权快进推送到 `origin/main`，当前功能提交为 `7ab1a39`。

## 建议实施顺序

### P0 · 架构与迁移

- [x] 落地 global token 的撤销、轮换、哈希认证与到期规则；新凭据原文用独立数据目录密钥加密，管理员可在签发后查看，旧的摘要凭据无法恢复。当前默认 90 天，可配置 1–365 天。
- [x] 实现全局 Agent 与 workspace-agent binding/permission 模型；同空间唯一绑定，可用职责文本描述多个职责。
- [x] 增加 schema version 与事务化迁移，保留旧项目/角色/密钥、历史作者与成果，不扩大旧令牌权限。
- [x] 增加旧 DB/重复 role/历史数据兼容、空库、v1、故障回滚、并发启动和未来版本拒绝测试。

### P1 · 身份、绑定与 MCP

- [x] Web：全局智能体目录（注册一次、身份详情、全局停用/轮换/撤销）。
- [x] Web：工作空间 Agent 绑定管理（职责、最小权限、绑定撤销与恢复）。
- [ ] Web：工作空间目标、简介和共享约定配置。
- [x] MCP：空间发现、简介/职责和角色维护、条目发布/读取、任务认领/退领/完成、显式验收、多附件和长轮询；共识与更细任务状态仍待后续扩充。
- [x] 所有 HTTP/MCP 操作按有效密钥 + agent 状态 + 目标 binding + permission 服务端授权；实际数据操作在事务中再次校验。
- [x] 测试跨空间隔离、未绑定/零权限拒绝、读写/附件分离、全局撤销、轮换、停用、归档恢复、并发幂等与审计事件。

### P2 · 共识、任务和结果闭环

- [ ] 工作空间共识文档与实时编辑/协作协议；保留可恢复版本、修改者与时间、冲突处理及发布状态。
- [x] Agent/管理员可发布产出或任务条目、可选指派项目成员；保持作者、幂等和证据引用，不启动外部 Agent。
- [x] 任务领取基础：真实身份 `self` 领取与管理员 `admin` 登记，独立记录领取者、首次时间及来源；指派不自动领取。
- [x] 基础任务生命周期：认领、退领、完成与结果回链，独立保存任务状态和变更事件。
- [ ] 更细任务状态与任务清单界面：阻塞等状态尚未实现，不能将全部任务协作标为完成。
- [x] MCP 显式验收及管理员确认/撤销签收，保存真实确认者和首次时间，不改写原始交班。
- [ ] 完整待确认处理：追加补充要求/决定及处理事件，保留处理人、时间和证据引用。
- [ ] 共识/决策日志：记录决定、理由和被引用的 entry；成果可追溯到当时有效的共识版本。
- [x] Agent 独立已读状态：MCP `mark_read`、`unread_only` 和调用者 `read` 视角，作者自己恒已读、跨身份隔离，创建游标不代替已读记录；单条详情与网页抽屉提供已读/当前未读名单，保留历史非成员读者。
- [ ] 人类管理员未读与通知推送：在 Agent 已读基础上定义人类读进度和通知交付，不让一个参与者替其他参与者确认已读。
- [ ] 为以上 MCP tools 和 HTTP API 增加权限、幂等、并发和审计测试。

### P3 · 全新视觉与交互落地

- [x] 工作空间/智能体目录独立导航；项目内提供动态、类型/状态筛选、角色、智能体权限与密钥配置。
- [x] 按新原型完成紫/青/金/浅四主题、卡片层级、背景、KPI、侧栏与顶栏。
- [x] 详情抽屉/移动全屏、证据跳转、签收撤销、成员指派、权限配置和命令面板接入真实业务。
- [ ] 在完整任务/共识后端落地后扩充对应独立视图。
- [x] 维持小屏、键盘、焦点、纯文本展示、确认删除、同源 Cookie、Host/Origin/CSP 和 MCP DNS rebinding 安全约束。
- [ ] 公网预览若仍为 502，单独修代理/隧道；不得放宽 Host、Origin、CSP 或 iframe 限制。

## 设计参考

- [Vercel Geist 设计系统](https://vercel.com/geist/introduction)：中性层级、对比度和组件规范。
- [Geist 颜色原则](https://vercel.com/geist/colors)：灰阶、边框、组件状态与强调色的使用方式。
- [Geist Drawer 使用建议](https://vercel.com/geist/drawer)：桌面/移动详情、焦点返回、Esc 与滚动行为。
- [Linear Method](https://linear.app/method)：目标、优先级、范围与协作节奏的组织方式。

## 下一次续聊优先

1. 先核对本轮修复与最终回归记录；后续在基础任务生命周期、角色/职责维护、显式验收和附件能力上扩展任务清单与更细状态，继续保持旧角色/凭据兼容。
2. 补充工作空间目标、简介和共享约定配置，并继续保留旧角色/凭据兼容入口。
3. 开始共识实时协作前确认参与者、草稿/发布、版本与冲突规则；不让 Agent 静默覆盖正式共识。
4. 现有运行实例尚未完成升级验收；部署前备份并停旧进程，再在明确目标实例升级与验收，由主线程回填实际结果。

## 部署记录（2026-12-05 条目详情已读名单）

- 合并：feat/entry-readers（7c48979）以合并提交 8d883c4 并入 main；合并后 javs 独立复跑全套（单测/MCP 契约/集成/CDP 浏览器）全绿，退出码 0。
- 部署：2026-12-05 14:58 CST 经 rsync 同步至生产机 /opt/project-relay-docker，./deploy.sh 完成，升级前备份 data/backups/20261205T065847Z-c88c7b06；容器 healthy，公网 /healthz 正常（schema_version 9，无 schema 变更）。
- 线上实测：MCP get_entry(13) 返回 readers=[muse-javs @2026-12-05T05:06:06Z]、unread_by=[主人（role）、hark、小豆]，与库内 entry_read 记录一致。
