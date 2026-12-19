"""Git 仓库扫描命令入口。"""

from typing import Any

from rich.console import Console
from rich.text import Text

from plum_tools._gitrepo.backend import resolve_backend
from plum_tools._gitrepo.cli import add_scan_parser
from plum_tools._gitrepo.models import GitScanError
from plum_tools._gitrepo.scanner import scan_projects
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.parser import get_base_parser, read_values_from_files


@cli_entry
def main() -> None:
    """解析扫描参数并展示仓库检查结果。"""
    parser = get_base_parser()
    add_scan_parser(parser)
    args = parser.parse_args()
    display_options: dict[str, Any] = {}
    if args.compact:
        display_options["compact"] = True
    if args.sort:
        display_options["sort"] = args.sort
    if args.ignore_status:
        display_options["ignored_statuses"] = tuple(dict.fromkeys(args.ignore_status))
    try:
        excludes = tuple(dict.fromkeys((*args.exclude, *read_values_from_files(args.exclude_file))))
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
        **display_options,
    )


if __name__ == "__main__":
    raise SystemExit(main())
