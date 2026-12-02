# Linux 部署指南

准备一台使用 systemd 的 Linux 服务器，安装 Git、Python 3.12 或更新版本及其 `venv` 支持、`curl` 和 Caddy。将管理域名与简报域名的 DNS 记录指向服务器，检查 Caddy 的 80 和 443 端口可从公网访问。首次安装需要交互终端。

## 1. 安装工作台

将公开仓库检出到服务单元使用的目录。

```sh
sudo git clone https://github.com/xmj535/AI-Signal.git /opt/aisignal
```

将两个示例域名换成实际域名，运行安装脚本。

```sh
sudo bash /opt/aisignal/deploy/install.sh \
  --admin-domain manage.example.org \
  --brief-domain brief.example.org
```

脚本安装 Python 依赖、准备运行账户和目录、生成认证密钥，并启动工作台和设置开机启动。首次运行按终端提示设置管理员密码，再把绑定密钥录入验证器 App（例如 [2FAS Auth](https://2fas.com/auth/)）。验证器使用 TOTP、SHA-1、6 位、30 秒。输入当前码完成绑定，首次网页登录使用下一组动态码。

## 2. 接入 Caddy

安装脚本在 `/etc/aisignal/` 生成两份站点配置。选择适合当前 Caddy 的一份，接入 Caddy 后即可访问管理端。

### Caddy 运行在宿主机

将 Caddy 的运行账户加入代理组。示例使用默认账户 `caddy`。

```sh
sudo usermod -aG aisignal-proxy caddy
```

在 `/etc/caddy/Caddyfile` 的顶层引用生成的站点配置。

```caddyfile
import /etc/aisignal/Caddyfile.host
```

校验配置并重启 Caddy，使新增的组权限生效。

```sh
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl restart caddy
```

### Caddy 运行在容器中

为 Caddy 容器添加 `aisignal-proxy` 的宿主机数字 GID，并配置以下只读挂载。用 `getent group aisignal-proxy` 查看 GID。在容器的 Caddyfile 中引用 `/etc/caddy/aisignal-sites.caddy`，保留持久化的 Caddy 证书数据目录。

| 宿主机路径 | 容器路径 |
| --- | --- |
| `/etc/aisignal/Caddyfile.docker` | `/etc/caddy/aisignal-sites.caddy` |
| `/run/aisignal-workbench` | `/run/aisignal-workbench` |
| `/srv/aisignal-release/aisignal-public` | `/srv/aisignal-public` |

校验配置后使容器应用新的挂载和组权限。

## 3. 制作

打开管理域名，测试并保存 GitHub Token 与 DeepSeek API Key。手动制作并审批，再从公开域名核对 HTTPS 和期次。每日定时在工作台设置。

## 升级与维护

等当前制作或发布完成后，将源码更新到所需版本，再用原来的两个域名重跑安装命令。已有数据库、管理员和密钥会继续使用。安装脚本遇到与生成内容不同的现有配置时会停下来，便于维护者合并差异。

自行维护了 systemd 或 Caddy 配置的实例，可单独更新应用依赖并重启工作台。修改管理域名时，同时更新服务单元中的 `--host` 和 Caddy 站点配置，再校验并加载配置。

```sh
cd /opt/aisignal
sudo .venv/bin/python -m pip install -e './backend[workbench]'
sudo systemctl restart aisignal-workbench.service
```

查看工作台状态和近期日志。

```sh
sudo systemctl status aisignal-workbench.service --no-pager
sudo journalctl -u aisignal-workbench.service -n 40 --no-pager
```

## 备份与恢复

简报快照包含同一期 SQLite 和 `index.html`，保存在简报库相邻的 `backups/`。恢复时将两份文件成对复制到其他目录，核对期次后再切换正式路径。

同一天的首页内容变化后，新快照使用 `backups/<期次>-<首页 SHA-256>/`。恢复旧快照前，在独立目录核对其中的已发布期次与当前库的删除记录。遇到公开首页更新中断时，在工作台期次列表查看或重试，保留私有暂存文件直到更新完成。

将认证库与 `totp.key`、`session.key` 一起加密备份。使用 SQLite 在线备份接口，或停服务后复制认证库。恢复旧认证库后，重新开放管理入口前执行密码重置或验证器重绑以吊销旧会话。

忘记密码时单独重置密码。

```sh
sudo -u aisignal /opt/aisignal/.venv/bin/python -m ai_signal auth reset-password \
  --auth-db /var/lib/aisignal/auth/auth.sqlite3 \
  --totp-key-file /var/lib/aisignal/auth/totp.key
```

更换手机验证器时重新绑定动态码。

```sh
sudo -u aisignal /opt/aisignal/.venv/bin/python -m ai_signal auth reset-totp \
  --auth-db /var/lib/aisignal/auth/auth.sqlite3 \
  --totp-key-file /var/lib/aisignal/auth/totp.key
```
