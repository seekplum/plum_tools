"""Git 仓库扫描命令入口。"""

from typing import Any

from rich.console import Console
from rich.text import Text

from plum_tools._gitrepo.backend import resolve_backend
from plum_tools._gitrepo.cli import add_scan_arguments
from plum_tools._gitrepo.constants import DEFAULT_EXCLUDES
from plum_tools._gitrepo.models import GitScanError
from plum_tools._gitrepo.scanner import scan_projects
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.parser import get_base_parser, read_values_from_files


@cli_entry
def main() -> None:
    """解析扫描参数并展示仓库检查结果。"""
    parser = get_base_parser()
    add_scan_arguments(parser)
    args = parser.parse_args()
    if args.max_depth < 0:
        parser.error("--max-depth 不能为负数")
    if args.since is not None and args.until is not None and args.since > args.until:
        parser.error("--since 不能晚于 --until")
    display_options: dict[str, Any] = {}
    if args.compact:
        display_options["compact"] = True
    if args.sort:
        display_options["sort"] = args.sort
    if args.ignore_status:
        display_options["ignored_statuses"] = tuple(dict.fromkeys(args.ignore_status))
    try:
        base_excludes = DEFAULT_EXCLUDES if args.use_default_excludes else ()
        excludes = tuple(dict.fromkeys((*base_excludes, *args.exclude, *read_values_from_files(args.exclude_file))))
        # pygit2 后端不支持 --fetch；默认自动模式下改用 subprocess，显式指定时保持用户选择。
        backend = resolve_backend(args.backend or ("subprocess" if args.fetch else None))
    except (GitScanError, ValueError) as exc:
        Console(stderr=True).print(Text(f"读取失败：{exc}", style="red"))
        raise SystemExit(1) from exc
    scan_projects(
        args.path,
        args.group_by,
        tuple(dict.fromkeys(args.status or ("all",))),
        args.fetch,
        excludes,
        stash=args.stash,
        host_filter=args.host_filter,
        json_output=args.json_output,
        detail=args.detail,
        backend=backend,
        max_depth=args.max_depth,
        **display_options,
        commit_range=(args.since, args.until) if args.since is not None or args.until is not None else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
