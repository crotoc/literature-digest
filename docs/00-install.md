# 0. 安装与部署

ScholarMind 是自托管的：数据在你自己的机器上。需要 Python 3.11+（或使用仓库里的 `Dockerfile`）。

## 本机运行

```bash
git clone https://github.com/crotoc/literature-digest.git
cd literature-digest
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env        # 把 APP_SECRET_KEY 改成你自己的随机字符串
scripts/dev-server.sh       # 网页，打开 http://127.0.0.1:18002
```

**再开一个终端，启动后台 worker**（同一个虚拟环境、同一个目录）：

```bash
python -m app.worker
```

导入文献、补全元数据、取全文、AI 打标签和点评、定时发现新文献，都是 worker 在后台跑的。**只开网页不开 worker，这些任务会一直显示「排队中」。**

可选的第三个进程是 Telegram 命令机器人（不用 Telegram 就不用开）：

```bash
python -m app.bot
```

首次启动会自动建好数据库，不需要另外初始化。升级到新版本后，先停掉 web、worker、bot，运行 `python -m app.migrate upgrade` 升级数据库结构，再重新启动。

## 用 Docker 部署

仓库里的 `Dockerfile` 可以构建镜像，同一个镜像分别以 web、worker、bot 三个服务运行（web 的启动命令先执行 `python -m app.migrate upgrade` 再起 `uvicorn app.main:app`，worker 是 `python -m app.worker`，bot 是 `python -m app.bot`）。三个服务共用同一个数据目录（挂载到容器的 `/app/data`）和同一份环境变量文件。参考仓库里的 `docker-compose.prod.yml`；其中的域名、Traefik 标签和外部网络是作者自己的环境，请按你的实际情况改掉。

## 关键配置（`.env`）

| 变量 | 作用 |
|---|---|
| `APP_SECRET_KEY` | 签名和加密用的密钥，**必须改成自己的，并妥善保管**；丢了，已保存的 AI 密钥等就解不开了 |
| `ALLOW_SELF_SIGNUP` | 是否开放自助注册，默认开放；只想自己用就改成 `false`（先注册好自己的账号再关） |
| `PUBLIC_BASE_URL` | 对外访问地址；要用 OneDrive / Google 的「跳转登录」时必须是 https 地址 |
| `TIMEZONE` | 定时任务用的时区 |

对外提供服务时，请放在 https 反向代理（Nginx、Caddy、Traefik 等）后面。

## 创建账号

打开 `/register`，填用户名、邮箱、密码。注册后自动得到一个个人文库。
