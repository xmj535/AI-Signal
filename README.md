<p align="center">
  <img src="frontend/workbench/static/brand/aisignal-icon.png" alt="" width="72">
</p>
<h1 align="center">AI-Signal</h1>
<p align="center">
  <a href="https://wdawd.art/">在线简报</a> ·
  <a href="#本地部署">本地部署</a> ·
  <a href="deploy/WORKBENCH_AUTH.md">服务器部署</a>
</p>

AI-Signal 将 GitHub 开源项目、全球时事和科技新闻汇编为按期发布的简报。每期覆盖北京时间前一天 08:00 至当天 08:00。条目附原始来源，发布后可按期回看。

## 流程

1. **采集。** 依据 GH Archive 的 Star 事件筛选 GitHub 项目，通过 GitHub API 补充仓库资料。从工作台中配置的 RSS 和 Atom 来源收集新闻。
2. **审阅。** DeepSeek 整理候选内容，程序核对条目结构和来源引用。工作台提供阶段记录、模型用量和草稿预览。
3. **发布。** 在工作台审批当前草稿，也可设置北京时间的每日计划，由工作台在校验通过后自动发布。最新一期和往期内容均写入 `index.html`，可交给静态服务器托管。

在期次详情中可删除一期。删除已发布往期会更新公开归档。删除最新一期后，最近的上一期成为首页并沿用原发布时间。删除最后一期后，静态站点在下次发布前返回 404。

## 本地部署

使用 Python 3.12 或更新版本。运行采集需要 `curl`。

```sh
git clone https://github.com/xmj535/AI-Signal.git
cd AI-Signal
```

**Linux / macOS**

```sh
python3 -m venv .venv
source .venv/bin/activate
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
. .\.venv\Scripts\Activate.ps1
```

激活虚拟环境后，安装依赖并启动工作台。

```sh
python -m pip install -e './backend[workbench]'
python -m ai_signal workbench --db var/workbench/brief.sqlite3 --output var/workbench/public/index.html
```

打开 [本地工作台](http://127.0.0.1:8765/)。在「采集设置」配置订阅源和 GitHub Token（[创建 GitHub Token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)），在「模型设置」保存 DeepSeek API Key（[获取 DeepSeek API Key](https://platform.deepseek.com/)）并选择默认模型。新建一个采集窗口已结束的期次，制作完成后即可预览草稿并发布。

## 服务端部署

Linux 安装脚本安装并启动工作台，在终端引导绑定管理员验证器，并为宿主机或容器中的 Caddy 生成站点配置。接入 Caddy 后，通过管理域名登录工作台，使用独立域名提供简报阅读。详见[Linux 安装与恢复指南](deploy/WORKBENCH_AUTH.md)。

## 技术架构

`backend/` 包含采集、整理、调度与发布逻辑。工作台和命令行共享 SQLite 运行库及配置。`frontend/` 包含 Flask 工作台使用的 Jinja2 模板、原生 JavaScript 和公开简报模板。发布时原子替换首页，并保存 SQLite 与 HTML 的配对快照。

## 测试

安装工作台依赖后，在仓库根目录运行：

```sh
python -m unittest discover -s tests -v
```

## 许可证

本项目代码采用 [GNU Affero General Public License v3.0](LICENSE)。

Copyright (c) 2026 xmj535
