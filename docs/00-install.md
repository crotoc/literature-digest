# 0. 安装与部署

ScholarMind 是自托管的：数据在你自己的机器上。需要 Python 3.11+（或使用仓库里的 `Dockerfile`）。

## 本机运行

```bash
git clone https://github.com/crotoc/literature-digest.git
cd literature-digest
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env        # 把 APP_SECRET_KEY 改成你自己的随机字符串
scripts/dev-server.sh       # 打开 http://127.0.0.1:18002
```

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
