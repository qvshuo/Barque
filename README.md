<p align="center">
  <img src="app/static/logo.webp" alt="Barque logo" width="120">
</p>

# Barque

轻量自托管订阅提醒工具，在到期前通过 Bark 自动向 iPhone 推送通知。

## Docker Compose 部署

镜像 [`ghcr.io/qvshuo/barque`](https://github.com/users/qvshuo/packages/container/package/barque) 支持 Linux amd64 和 arm64。首次正式发布并公开镜像后，只需安装 Docker 和 Compose，在空目录执行以下命令。`compose.yaml` 自带默认值，按需下载并编辑 `.env`。

```sh
curl -fSLO https://raw.githubusercontent.com/qvshuo/Barque/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/qvshuo/Barque/main/.env.example -o .env
docker compose up -d --pull always
docker compose ps
```

在部署主机访问 <http://127.0.0.1:6730>，在「设置」中填写 Bark 推送地址并添加订阅。应用没有登录验证，默认只监听宿主机回环地址。远程访问请使用 SSH 隧道或带身份验证的反向代理。

| .env 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `BARQUE_VERSION` | `latest` | 跟随最新正式版，也可固定到已发布的 `vX.Y.Z` 或完整提交 SHA |
| `BARQUE_PORT` | `6730` | 宿主机端口，容器内固定为 6730 |
| `LOG_LEVEL` | `INFO` | Python 日志级别 |
| `BARQUE_TRUST_PROXY` | `0` | 仅在可信代理覆盖 `X-Forwarded-Proto` 且无法绕过代理时设为 `1` |

容器以 UID/GID 10001 运行，根文件系统只读，使用临时目录 `/tmp`。镜像自带 `/health` 检查。命名卷 `barque-data` 挂载到 `/app/data`，保存 SQLite 数据库及 WAL 文件。Bark 地址保存在数据库中，请保护数据卷和导出的配置文件。

## 升级与迁移

在原部署目录执行以下命令。固定版本时先修改 `.env` 中的 `BARQUE_VERSION`。

```sh
docker compose up -d --pull always
```

从旧版源码构建方式迁移时，先在原目录执行 `docker compose -f docker-compose.yml stop`，备份整个数据卷，再下载新版 `compose.yaml` 并执行升级命令。保持 Compose 项目名不变即可复用原卷。不要执行 `docker compose down -v`，它会删除数据卷。

## 发布镜像

在 GitHub 发布标签为 `vX.Y.Z` 的正式 Release。普通提交、单独推送标签和预发布均不发布镜像。Actions 运行项目检查并启动两种架构的容器，健康检查通过后用内置 `GITHUB_TOKEN` 推送版本和完整提交 SHA 标签。只有 GitHub 当前标记为 Latest 的正式 Release 才更新 `latest`。

首次发布后，维护者需在 GitHub Packages 的 `barque` 包设置中确认关联到 `qvshuo/Barque`，将可见性设为 **Public**，再从未登录 GHCR 的环境执行 `docker pull ghcr.io/qvshuo/barque:latest` 验证匿名拉取。

更多说明见 [配置与运行规范](docs/configuration.md)。
