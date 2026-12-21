"""Git 仓库扫描的命令行参数和状态筛选说明。"""

import argparse
import fnmatch
import re
from datetime import datetime, timedelta
from functools import partial

from plum_tools._gitrepo.constants import DEFAULT_EXCLUDES, RepositorySortField, Status
from plum_tools.utils.constants import PROJECTS_DIR
from plum_tools.utils.parser import add_compact_argument
from plum_tools.utils.printer import display_path
from plum_tools.utils.sorting import add_sort_argument


def compile_host_glob(value: str) -> re.Pattern[str]:
    """将主机通配符编译为忽略大小写的匹配表达式。"""
    return re.compile("|".join(fnmatch.translate(pattern) for pattern in value.split("|")), re.IGNORECASE)


def compile_host_regex(value: str) -> re.Pattern[str]:
    """编译主机正则表达式，格式错误时报告命令行参数错误。"""
    try:
        return re.compile(value, re.IGNORECASE)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"无效的主机正则表达式：{exc}") from exc


# --since/--until 支持的相对日期关键字（不区分大小写），值为相对今天的天数偏移。
_RELATIVE_DAYS = {"today": 0, "yesterday": -1}


def parse_commit_time(value: str, *, end_of_day: bool = False) -> float:
    """解析 --since/--until 的本地时间为 Unix 时间戳；until 仅给日期时取当天结束。

    支持 today / yesterday 关键字及 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS] 等 ISO 格式。
    """
    text = value.strip()
    keyword = _RELATIVE_DAYS.get(text.lower())
    if keyword is not None:
        parsed = (datetime.now() + timedelta(days=keyword)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"无效的时间格式：{value}（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS]、today、yesterday）"
            ) from exc
    if end_of_day and (keyword is not None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", text)):
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    return parsed.timestamp()


def add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    """为 parser 添加扫描参数，默认检查 stash。"""
    parser.description = "递归检查 Git 仓库状态，查找重复克隆和本地差异。"  # noqa
    parser.epilog = (
        "示例：\n"
        "  gitrepo -p ~/PythonProjects --status duplicate\n"
        "  gitrepo -p . --status ahead stash\n"
        "  gitrepo -p . --status issues -d\n"
        "  gitrepo -p . --group-by name\n"
        "  gitrepo -p . --host '*.xxx.net|github.com'\n"
        "  gitrepo -p . --host-regex '.*\\.xxx\\.net|github\\.com' --json\n"
        "  gitrepo -p ~/GoProjects --exclude ~/GoProjects/pkg/mod\n"
        "  gitrepo -p . --since today --until today\n\n"
        "远程分组依据全部远程地址的直接或间接关联。\n"
        "默认只与本地缓存的远程跟踪引用比较，可用 --fetch 更新引用。\n\n"
        "重复状态、统计和提交对比使用 --group-by 指定的分组依据。\n"
        "name 模式跨主机按目录名判断重复、比较提交和标记最新时间，统一在一张表内展示。\n"
        "子模块改动随父仓库状态展示，不再单独列出；工作区内嵌套的独立克隆需显式指定其路径。\n"
        "依赖缓存、构建产物等大目录默认按目录名排除（.venv、node_modules 等），可通过 --exclude 追加，--no-ignore 取消默认排除。\n"
        "终端和 JSON 输出将当前用户 Home 路径缩写为 ~。\n\n"
        "状态（默认 unstaged untracked ahead detached unborn，多个值匹配任一；all 表示全部）：\n"
        + "\n".join(f"  {status:<16} {status.desc}" for status in Status)
    )
    scan = parser
    add_compact_argument(scan)
    add_sort_argument(
        scan,
        {field.value: field.desc for field in RepositorySortField},
        default_order="remote 模式按主机及仓库组键升序，name 模式按目录名升序；"
        "组内按提交时间降序，同时间按路径升序，无提交时间排最后",
    )
    scan.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="以 JSON 输出结果，默认使用表格；进度条写入标准错误",
    )
    scan.add_argument(
        "--ignore-stash",
        dest="stash",
        action="store_false",
        default=True,
        help="跳过已储藏记录的检查，默认检查",
    )
    scan.add_argument(
        "-p",
        "--path",
        nargs="+",
        default=[str(PROJECTS_DIR)],
        help=f"扫描目录，可指定多个；默认 {display_path(PROJECTS_DIR)}",
    )
    scan.add_argument(
        "--exclude",
        nargs="+",
        default=[],
        help="按目录名或具体路径排除整个子树，路径支持绝对路径、相对当前目录的路径及 ~；默认无额外排除",
    )
    scan.add_argument(
        "--no-ignore",
        dest="use_default_excludes",
        action="store_false",
        default=True,
        help=f"不应用默认排除目录（{'、'.join(DEFAULT_EXCLUDES)}），仅使用 --exclude/--exclude-file 指定的排除项",
    )
    scan.add_argument(
        "--exclude-file",
        nargs="+",
        default=[],
        metavar="文件",
        help="从文件读取排除规则，每行一个，# 开头为注释，与 --exclude 合并；可指定多个文件",
    )
    scan.add_argument(
        "-d",
        "--detail",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="显示工作区、分支差异、已储藏记录及重复仓库提交关系的详细信息，默认开启，可用 --no-detail 关闭",
    )
    scan.add_argument(
        "--group-by",
        choices=("remote", "name"),
        default="remote",
        help="重复判断及提交对比依据：remote 按远程关联并按主机分表、name 跨主机按目录名合并到一张表；默认 remote",
    )
    scan.add_argument(
        "--status",
        nargs="+",
        choices=tuple(Status),
        default=[Status.UNSTAGED, Status.UNTRACKED, Status.AHEAD, Status.DETACHED, Status.UNBORN],
        metavar="STATUS",
        help="按状态筛选目录，多个值用空格分隔，匹配任一；默认 unstaged untracked ahead detached unborn，all 表示全部",
    )
    scan.add_argument(
        "--ignore-status",
        nargs="+",
        choices=("submodule-pointer", "ahead", "behind", "detached"),
        default=["submodule-pointer"],
        help="筛选前忽略指定状态，多个值用空格分隔，替换默认值。submodule-pointer 仅忽略子模块未暂存的提交指针变化",
    )
    scan.add_argument(
        "--no-ignore-status",
        dest="ignore_status",
        action="store_const",
        const=(),
        help="不忽略任何状态，取消先前 --ignore-status 指定的忽略项",
    )
    scan.add_argument(
        "--since",
        dest="since",
        type=parse_commit_time,
        metavar="时间",
        help="仅展示任一本地分支最新提交时间不早于该时间的仓库；支持 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS] "
        "及 today、yesterday（不区分大小写），按本地时区，仅日期时从当天 00:00:00 起算；默认不限制",
    )
    scan.add_argument(
        "--until",
        dest="until",
        type=partial(parse_commit_time, end_of_day=True),
        metavar="时间",
        help="仅展示任一本地分支最新提交时间不晚于该时间的仓库；格式同 --since，"
        "仅日期或关键字时计到当天 23:59:59.999999；默认不限制",
    )
    scan.add_argument(
        "--max-depth",
        type=int,
        default=3,
        metavar="N",
        help="限制向下遍历深度（相对每个 -p 根目录，根目录为第 0 层），层数越小扫描越快但可能漏掉深层仓库；0 表示不限制；默认 3",
    )
    scan.add_argument("--fetch", action="store_true", help="先更新所有已配置远程的引用，再检查状态；默认不更新引用")
    scan.add_argument(
        "--backend",
        choices=("subprocess", "pygit2"),
        default=None,
        help="读取后端：默认优先 pygit2 进程内读 libgit2（更快），未安装时自动降级 subprocess；"
        "pygit2 不支持 --fetch，默认模式下使用 --fetch 会改用 subprocess",
    )
    hosts = scan.add_mutually_exclusive_group()
    hosts.add_argument(
        "--host",
        dest="host_filter",
        type=compile_host_glob,
        help="按通配符筛选仓库远程主机，多个模式用 | 分隔，例如 '*.xxx.net|github.com'；默认不筛选",
    )
    hosts.add_argument(
        "--host-regex",
        dest="host_filter",
        type=compile_host_regex,
        help="按正则完整匹配仓库远程主机，默认不筛选，与 --host 互斥；两种匹配均不区分大小写",
    )
