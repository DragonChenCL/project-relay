# Docker 部署

推荐通过项目根目录的 `deploy.sh` 部署。宿主机需要 Bash、Docker 和支持 `up --wait --wait-timeout` 的 Docker Compose v2；不需要宿主机 Python 或 Node。脚本使用当前宿主机用户的 UID/GID 运行服务，请始终用同一用户部署，并确保该用户能连接 Docker daemon。

## 首次运行

```sh
./deploy.sh
```

默认只发布宿主机 `127.0.0.1:18457`，访问 `http://127.0.0.1:18457/`，使用 `data/admin-key` 的文件内容登录。脚本只打印密钥文件位置，不打印密钥本身。容器内部监听 `0.0.0.0:18457`，宿主机发布地址由配置控制。

如果需要提前配置域名、绑定地址或端口：

```sh
./deploy.sh --init-only
# 编辑 data/deploy.env
./deploy.sh
```

`--init-only` 不连接 Docker，也不会覆盖已有配置。默认配置：

```dotenv
RELAY_BIND=127.0.0.1
RELAY_PORT=18457
RELAY_HOST=127.0.0.1:18457
RELAY_ORIGIN=http://127.0.0.1:18457
```

`RELAY_HOST` 必须匹配客户端访问时的 Host（包括非默认端口）；`RELAY_ORIGIN` 必须是对应的 HTTP(S) origin，不带路径或末尾斜杠。更换本地端口需要同时修改 `RELAY_PORT`、`RELAY_HOST` 和 `RELAY_ORIGIN`。

通过宿主机上的 HTTPS 反向代理发布时可以保持本地端口：

```dotenv
RELAY_BIND=127.0.0.1
RELAY_PORT=18457
RELAY_HOST=relay.example.com
RELAY_ORIGIN=https://relay.example.com
```

反向代理转发到 `http://127.0.0.1:18457`，保留外部 `Host`，并设置正确的 `X-Forwarded-Proto`。MCP 路径是 `/mcp`，代理应保留 Authorization 和 Origin，不改写路径。若代理运行在其他容器，需按其网络拓扑调整发布地址；本项目没有额外部署代理或申请证书。

## 持久化文件

容器仅将项目根目录的 `data/` 绑定到 `/app/data`：

```text
data/
  deploy.env                 部署配置
  admin-key                  管理员密钥，首次生成后保留
  credential-encryption.key  全局智能体凭据加密密钥，创建后保留（0600）
  relay.db                   SQLite 数据库，包含成果、引用和附件
  relay.db-wal               SQLite 运行时文件，可能存在
  relay.db-shm               SQLite 运行时文件，可能存在
  backups/
    <UTC时间>-<随机后缀>/
      relay.db               升级前的一致性数据库备份
      admin-key              与该备份配套的管理员密钥
      credential-encryption.key  若已创建，则与密文数据库配套
```

目录和新文件分别使用 0700/0600 权限，`data/` 不进入 Git。镜像构建采用文件白名单，不包含 `data/`、`.relay/`、`.git/`、虚拟环境、测试输出或本地凭据。容器应用目录只读，临时文件使用 tmpfs；业务持久化内容仍在绑定的数据目录中。

容器日志交给 Docker，单文件最大 10 MB、保留 3 份，不另写入应用数据目录。附件本身存于 SQLite，不需要再挂载附件目录。

## 更新与日常操作

更新源码后重新运行：

```sh
./deploy.sh
```

脚本依次检查 Docker、验证 Compose 配置、构建镜像、只读预检配置和数据文件，再停止旧服务。然后通过 SQLite backup API 创建现有数据库的备份，首次部署则只生成管理员密钥；最后启动服务，等待健康检查通过。新的 schema migration 由应用启动执行。

预检失败不会停止旧容器；停止后的备份或启动失败会返回非零退出码并保留现有数据。失败时不自动回滚代码或数据库，也不会删除备份。备份尚无自动清理策略，可按需要另行归档。

查看状态和日志、停止服务：

```sh
docker compose --project-name project-relay --env-file data/deploy.env ps
docker compose --project-name project-relay --env-file data/deploy.env logs --tail=100 -f relay
docker compose --project-name project-relay --env-file data/deploy.env stop relay
```

以上命令在仓库目录运行。日常更新使用 `deploy.sh`，它会设置正确的 UID/GID 并执行升级前备份。仅替换或删除容器不会删除绑定的 `data/`。

## 迁移旧实例与恢复

旧版本可能使用 `.relay/relay.db` 和 `.relay/admin-key`。迁移前先停止旧实例，通过 SQLite backup API 将数据库备份到新 `data/relay.db`，将原管理员密钥复制到 `data/admin-key`，确认文件归部署用户所有，再执行 `./deploy.sh`。不要复制运行中的主库文件来代替 SQLite 备份。

脚本发现旧 `.relay/relay.db` 而新目录还没有数据库时会拒绝启动空库；不会自动移动旧目录、读取预览库、停止非 Compose 进程或重置管理员密钥。

恢复备份前停止当前服务，并另行保存当前数据。将选定备份中的数据库和配套密钥恢复至 `data/`，确保没有遗留的当前库 WAL/SHM 文件，再使用与备份 schema 兼容的代码启动。不能只降低 `user_version` 或让旧程序继续写入新 schema；详细兼容规则见 [身份与授权说明](identity.md#数据库升级与验证)。

## 验证

```sh
bash -n deploy.sh
.venv/bin/python tests/deploy.py
RELAY_PYTHON="$PWD/.venv/bin/python" RELAY_TEST_PORT=18459 bash tests/run-local.sh
```

部署测试使用临时目录和 Docker 命令替身，验证配置保留、密钥生成/保留、SQLite WAL 备份、拒绝无效数据及预检失败时的执行顺序；不连接实际 Docker daemon。实际镜像构建、启动与健康状态仍需在具备 daemon 权限的环境使用 `./deploy.sh` 验证。
