# linux 小工具

[![LICENSE](https://img.shields.io/github/license/seekplum/plum_tools.svg)](https://github.com/seekplum/plum_tools/blob/master/LICENSE)
[![codecov](https://codecov.io/gh/seekplum/plum_tools/branch/master/graph/badge.svg)](https://codecov.io/gh/seekplum/plum_tools)
[![CI](https://github.com/copier-org/copier/workflows/CI/badge.svg)](https://github.com/copier-org/copier/actions?query=branch%3Amaster)
[![pypi version](https://img.shields.io/pypi/v/plum_tools?logo=pypi&logoColor=%23959DA5)](https://pypi.python.org/pypi/plum_tools)
[![pyversions](https://img.shields.io/pypi/pyversions/plum_tools?logo=python&logoColor=%23959DA5)](https://pypi.python.org/pypi/plum_tools)
[![Checked with mypy](http://www.mypy-lang.org/static/mypy_badge.svg)](http://mypy-lang.org/)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)


## 目录结构

所有命令的安装入口统一位于 `src/plum_tools/cli/`，文件名与终端命令名一致。例如，`gitrepo` 的入口是 `cli/gitrepo.py`，`pcompare` 的入口是 `cli/pcompare.py`。入口映射在 `pyproject.toml` 的 `[project.scripts]` 中。

## 安装

支持 Python 3.11 至 3.14。在项目目录安装依赖后，通过 `uv run` 运行命令。

```bash
# 推荐
curl -LsSf https://astral.sh/uv/install.sh | sh

# 或
pip install uv
uv sync
```

## 命令

使用 `uv run <命令> --help` 查看各工具的参数和示例。

| 命令 | 用途 |
| --- | --- |
| `gitrepo` | 扫描 Git 仓库状态，查找重复仓库 |
| `gitstash` | 按分支保存和恢复已储藏的修改 |
| `pcompare` | 比较本地或 SSH 远端的目录、文件 |
| `pforkcheck` | 检查 fork 与父仓库的本地目录 |
| `pfind_imports` | 分析 Python 项目的导入依赖 |
| `pclean` | 扫描缓存、构建产物和依赖，生成清理计划 |
| `pmerge` | 按指定层级合并多个目录树到目标目录（先预览后执行） |
| `porder` | 按基准文件或 Git HEAD 的 key 顺序重排 JSON（含 JSONC）/TOML/YAML/INI/ENV 配置文件 |
| `pide_recent` | 批量替换 VS Code / Cursor / Claude / Codex / Antigravity 历史与配置路径（先预览后写入） |
| `pmeta` | meta 多仓工作区辅助工具（`sync` 同步 `.vscode/settings.json`/`.ignore`/`.gitignore`、worktree 切换与清理、hook 自动化） |
| `agent_usage_report` | 汇总本机 Agent 使用记录 |
| `pssh` | 通过 IP 或 SSH 别名登录服务器 |
| `prn` | 通过 rsync 同步项目文件 |
| `pping` | 并发探测网段中的可达 IP |
| `pipmi` | 通过跳板机执行 IPMI 命令 |

## 常用示例

以下示例用于仓库检查、文件比较、清理预览和使用记录查询。

```bash
# 查找存在异常的 Git 仓库
gitrepo -p ~/PythonProjects --status issues

# 按目录名集中展示重复仓库及提交对比
gitrepo -p ~/PythonProjects --group-by name --status duplicate --detail

# 比较两个目录
pcompare ./backup_a ./backup_b

# 预览项目中的清理候选
pclean scan --root ~/PythonProjects

# 查看本机 Agent 使用记录
agent_usage_report --client claude codex
```

## 配置

SSH、同步等工具使用 `~/.config/plum_tools/config.yaml`，格式可参考
[示例配置](src/plum_tools/config.yaml)。SSH 别名读取 `~/.ssh/config`。

## 开发

命令入口位于 `src/plum_tools/cli/`，业务实现位于 `src/plum_tools/`，
测试位于 `tests/`，开发任务脚本位于 `bin/`。

```bash
# 运行测试
uv run poe test

# 检查代码规范
uv run poe lint
```

## 更新版本

版本号、发布日期和构建提交集中维护在 `src/plum_tools/_version.py`，
Hatch 直接从该文件读取包版本。使用 `bump-my-version` 同步更新版本号与发布日期，
日期采用执行环境的本地日期（`YYYY-MM-DD`），并按现有配置创建提交和标签。

```bash
# 小版本
uv run bump-my-version bump patch

# 中版本
uv run bump-my-version bump minor
```
