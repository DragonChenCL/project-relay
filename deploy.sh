#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DATA="$ROOT/data"
CONFIG="$DATA/deploy.env"

fail() {
    printf '部署失败：%s\n' "$*" >&2
    exit 1
}

if (( $# > 1 )); then fail '只支持 --init-only 或 --help'; fi
case "${1:-}" in
    --help)
        printf '用法：./deploy.sh [--init-only]\n'
        printf '默认构建并部署；--init-only 只生成 data/deploy.env。\n'
        exit 0
        ;;
    ''|--init-only) ;;
    *) fail '未知参数；请运行 ./deploy.sh --help' ;;
esac

if [[ "${1:-}" != --init-only ]]; then
    command -v docker >/dev/null 2>&1 || fail '未安装 Docker'
    docker compose version >/dev/null 2>&1 || fail '需要 Docker Compose v2'
    docker info >/dev/null 2>&1 || fail '无法连接 Docker，请检查服务状态和当前用户权限'
fi

[[ ! -L "$DATA" ]] || fail 'data 目录不能是符号链接'
umask 077
mkdir -p -- "$DATA"
chmod 700 "$DATA"

if [[ ! -e "$CONFIG" && ! -L "$CONFIG" ]]; then
    printf '%s\n' \
        'RELAY_BIND=127.0.0.1' \
        'RELAY_PORT=18457' \
        'RELAY_HOST=127.0.0.1:18457' \
        'RELAY_ORIGIN=http://127.0.0.1:18457' \
        > "$CONFIG"
fi
[[ -f "$CONFIG" && ! -L "$CONFIG" ]] || fail 'data/deploy.env 必须是普通文件'
chmod 600 "$CONFIG"

if [[ "${1:-}" == --init-only ]]; then
    printf '部署配置已就绪（保留已有配置）：%s\n' "$CONFIG"
    exit 0
fi

if [[ -f "$ROOT/.relay/relay.db" && ! -f "$DATA/relay.db" ]]; then
    fail '发现旧 .relay/relay.db；请先停旧实例并将数据库备份及原 admin-key 迁移到 data/，避免启动空库'
fi

# Match the host owner so bind-mounted data does not become owned by another UID.
export RELAY_UID="$(id -u)"
export RELAY_GID="$(id -g)"

compose=(
    docker compose
    --project-name "${RELAY_PROJECT_NAME:-project-relay}"
    --project-directory "$ROOT"
    --env-file "$CONFIG"
    --file "$ROOT/compose.yaml"
)

trap 'printf "部署未完成，请检查上方输出。已有数据和备份保留在 data/。\n" >&2' ERR

"${compose[@]}" config --quiet
printf '构建镜像……\n'
"${compose[@]}" build --pull relay

# Validate before stopping the existing service. No key or backup is written here.
"${compose[@]}" run --rm --no-deps -T \
    --entrypoint python relay prepare_data.py --check

printf '停止旧服务并创建升级前备份……\n'
"${compose[@]}" stop --timeout 30 relay
"${compose[@]}" run --rm --no-deps -T \
    --entrypoint python relay prepare_data.py

printf '启动服务并等待健康检查……\n'
"${compose[@]}" up --detach --no-build --wait --wait-timeout 120 relay

trap - ERR
printf '\n部署完成。\n'
printf '部署配置：%s\n' "$CONFIG"
printf '管理员密钥：%s/admin-key\n' "$DATA"
printf '数据库：%s/relay.db\n' "$DATA"
"${compose[@]}" ps
