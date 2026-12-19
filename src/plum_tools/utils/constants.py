"""命令间共用的默认值、命令模板和配置路径。"""

import os
from enum import IntEnum, StrEnum
from pathlib import Path

STASH_UUID = "plum123456789987654321plum"
COMMAND_TIMEOUT = 3  # 执行命令超时时间
PROCESSES_NUMBER = 100  # 进程数量
LOCAL_HOST = "__localhost__"
# 扫描类命令缺省的项目根目录
PROJECTS_DIR = Path.home() / "projects"


class GitCommand(StrEnum):
    """git 相关命令"""

    STASH_LIST = "git stash list"  # 检查是否有文件在储藏区
    STATUS_DEFAULT = "git status"  # 检查文件状态
    STATUS_SHORT = "git status -s"  # 检查文件状态，简短输出，只能看到文件是否有改动，无法确认是否落后、超前远程分支
    BRANCH_ABBREV = "git rev-parse --abbrev-ref HEAD"  # 查询当前分支名
    STASH_SAVE = 'git stash save "%s"'  # 保存修改的文件到储藏区
    STASH_POP = "git stash pop --index %s"  # 把储藏的文件恢复
    GIT_CHECKOUT = "git checkout %s"  # 切换分支

    PULL_KEYWORD = '"git pull"'  # 落后远程分支关键字
    PUSH_KEYWORD = '"git push"'  # 超前远程分支关键字


class OsCommand(StrEnum):
    """系统 相关命令"""

    FIND_COMMAND = 'find %s -name ".git"'  # 通过系统命令查找文件路径
    PING_COMMAND = "ping -W 3 -c 1 %s"  # ping命令 -W 超时时间 -c 次数
    # ipmi命令
    IPMI_COMMAND = "ipmitool -I lanplus -H %(ip)s -U %(user)s -P %(password)s %(command)s"
    STAT_COMMAND = "stat %s"


class SSHConfig(IntEnum):
    """ssh配置相关"""

    DEFAULT_SSH_PORT = 22
    CONNECT_TIMEOUT = 3


class PathConfig(StrEnum):
    """相关配置文件"""

    HOME = os.environ["HOME"]
    ROOT = str(Path(__file__).resolve().parents[1])
    PLUM_YML_NAME = "config.yaml"  # 配置文件名（包内示例与用户配置同名）
    PLUM_YML_PATH = os.path.join(HOME, ".config", "plum_tools", PLUM_YML_NAME)  # 用户配置文件路径
    PLUM_YML_EXAMPLE_PATH = os.path.join(ROOT, PLUM_YML_NAME)  # 包内示例配置文件路径
    SSH_CONFIG_NAME = ".ssh/config"  # ssh配置文件名
    SSH_CONFIG_PATH = os.path.join(HOME, SSH_CONFIG_NAME)  # ssh配置文件路径
