"""agent_config_sync CLI 核心实现。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from plum_tools._agent_config_sync.adapters import ADAPTERS
from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    dedupe,
    drop_mock_entries,
    unmock_template_value,
    write_or_diff,
)
from plum_tools.utils.constants import PathConfig
from plum_tools.utils.parser import get_base_parser
from plum_tools.utils.printer import AnsiStyle, display_path, emit, paint, print_styled
from plum_tools.utils.utils import YmlConfig

_MODE_HELP = "路径解析模式：chezmoi（经 chezmoi source-path 解析源文件）或 direct（直接读写目标路径）"

_DEFAULT_CHEZMOI_SOURCE = ".local/share/chezmoi"


def _default_root() -> Path:
    """默认 chezmoi 源目录：优先取 config.yaml 的 chezmoi_source，缺省回退 XDG 路径。"""
    fallback = Path.home() / _DEFAULT_CHEZMOI_SOURCE
    yml_path = Path(PathConfig.PLUM_YML_PATH)
    if not yml_path.exists():
        return fallback
    try:
        configured = YmlConfig.parse_config_yml(PathConfig.PLUM_YML_PATH).get("chezmoi_source")
    except SystemExit:
        return fallback
    return Path(str(configured)).expanduser() if configured else fallback


def _select_adapters(agent_arg: str | None) -> list[AgentAdapter]:
    if not agent_arg:
        return list(ADAPTERS.values())
    names = dedupe([x.strip() for x in agent_arg.split(",") if x.strip()])
    unknown = [n for n in names if n not in ADAPTERS]
    if unknown:
        raise SystemExit(f"未知 Agent: {', '.join(unknown)}；可选: {', '.join(ADAPTERS.keys())}")
    return [ADAPTERS[n] for n in names]


def _load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise SystemExit(f"配置文件不存在: {config_path}")
    return dict(json.loads(config_path.read_text(encoding="utf-8")))


def _make_resolver(args: argparse.Namespace) -> PathResolver:
    home = Path(args.home).resolve() if getattr(args, "home", None) else None
    return PathResolver(
        root=Path(args.root).resolve(),
        mode=args.mode,
        home=home,
        allow_create=bool(getattr(args, "create", False)),
    )


def _missing_targets(resolver: PathResolver, adapters: list[AgentAdapter]) -> list[Path]:
    """列出解析后仍不存在的目标文件。"""
    missing: list[Path] = []
    for adapter in adapters:
        for _target, path in adapter.resolve_targets(resolver):
            if not path.exists():
                missing.append(path)
    return missing


def cmd_sync(args: argparse.Namespace) -> int:
    """从统一配置同步到各 Agent 配置文件。"""
    resolver = _make_resolver(args)
    config = _load_config(Path(args.config).resolve())
    adapters = _select_adapters(args.agent)

    # chezmoi 模式下无法确定新建文件应带哪些前缀，默认拒绝猜测；需要新建时显式使用 --create。
    if resolver.mode == "chezmoi" and not resolver.allow_create:
        missing = _missing_targets(resolver, adapters)
        if missing:
            for path in missing:
                print_styled(f"[ERROR] 目标文件不存在: {path}", AnsiStyle.ERROR, file=sys.stderr)
            print_styled(
                "提示: chezmoi 源目录中未找到对应配置；如确认需要新建请加 --create。",
                AnsiStyle.WARN,
                file=sys.stderr,
            )
            return 1

    changed_all: list[str] = []
    for adapter in adapters:
        changed_all.extend(adapter.sync(resolver, config, dry_run=args.dry_run))

    if not changed_all:
        print_styled("所有目标配置均已是最新，无需更新。", AnsiStyle.OK)
    elif args.dry_run:
        print_styled(f"[dry-run] 预计更新 {len(changed_all)} 个文件: {', '.join(changed_all)}", AnsiStyle.WARN)
    else:
        print_styled(f"已更新 {len(changed_all)} 个文件。", AnsiStyle.OK)

    if args.dry_run:
        return 0
    check_code = cmd_check(args)
    if check_code != 0 and changed_all:
        print_styled("提示: 文件已写入但校验未通过，请根据上述错误检查配置。", AnsiStyle.WARN, file=sys.stderr)
    return check_code


def _merge_allow_commands(configured: list[str], extracted: list[str], blocked: set[str]) -> list[str]:
    """合并 allow 列表：保留显式配置项，并丢弃复合命令拆分产生的子命令回灌。"""
    configured_deduped = dedupe(configured)
    configured_set = set(configured_deduped)
    compound_parts = {
        part.strip() for cmd in configured_deduped if "&&" in cmd for part in cmd.split("&&") if part.strip()
    }
    merged = configured_deduped + [c for c in extracted if c not in configured_set]
    return [c for c in dedupe(merged) if c not in blocked and (c in configured_set or c not in compound_parts)]


def _merge_urls(urls_cfg: dict[str, Any], buckets: dict[str, list[str]]) -> dict[str, list[str]]:
    """合并域名：execute 优先级高于 read，仅表达并集的来源按既有分类决定归属。"""
    execute_urls = dedupe(buckets["execute_urls"])
    execute_set = set(execute_urls)
    any_urls = buckets.get("any_urls", [])
    read_urls = dedupe(
        [u for u in buckets["read_urls"] if u not in execute_set] + [u for u in any_urls if u not in execute_set]
    )
    return {**urls_cfg, "read": read_urls, "execute": execute_urls}


def _merge_config_data(config: dict[str, Any], extracted_list: list[dict[str, Any]]) -> dict[str, Any]:
    """按 deny > ask > allow 优先级将提取结果合并入配置字典，并保留所有扩展键。"""
    cmds_cfg = config.get("commands", {})
    paths_cfg = config.get("paths", {})
    urls_cfg = config.get("urls", {})

    buckets: dict[str, list[str]] = {
        "deny": list(cmds_cfg.get("deny", [])),
        "ask": list(cmds_cfg.get("ask", [])),
        "allow": list(cmds_cfg.get("allow", [])),
        "read": list(paths_cfg.get("read", [])),
        "write": list(paths_cfg.get("write", [])),
        "read_urls": list(urls_cfg.get("read", [])),
        "execute_urls": list(urls_cfg.get("execute", [])),
        "any_urls": [],
    }

    for extracted in extracted_list:
        for key in ("deny", "ask", "allow"):
            buckets[key].extend(extracted.get("commands", {}).get(key, []))
        for key in ("read", "write"):
            buckets[key].extend(extracted.get("paths", {}).get(key, []))
        buckets["read_urls"].extend(extracted.get("urls", {}).get("read", []))
        buckets["execute_urls"].extend(extracted.get("urls", {}).get("execute", []))
        # 只能表达并集的适配器（WebFetch/allowedUrls 等）把域名放在 any，不直接归入 read。
        buckets["any_urls"].extend(extracted.get("urls", {}).get("any", []))

    deny = dedupe(buckets["deny"])
    ask = [c for c in dedupe(buckets["ask"]) if c not in set(deny)]
    blocked = set(deny) | set(ask)

    merged_urls = _merge_urls(urls_cfg, buckets)
    merged_urls["read"] = drop_mock_entries(merged_urls["read"])
    merged_urls["execute"] = drop_mock_entries(merged_urls["execute"])

    return {
        **config,
        "commands": {
            **cmds_cfg,
            "deny": drop_mock_entries(deny),
            "ask": drop_mock_entries(ask),
            "allow": drop_mock_entries(
                _merge_allow_commands(list(cmds_cfg.get("allow", [])), buckets["allow"], blocked)
            ),
            "glob_allow": drop_mock_entries(dedupe(list(cmds_cfg.get("glob_allow", [])))),
        },
        "paths": {
            **paths_cfg,
            "read": drop_mock_entries(dedupe(buckets["read"])),
            "write": drop_mock_entries(dedupe(buckets["write"])),
        },
        "urls": merged_urls,
    }


def cmd_merge(args: argparse.Namespace) -> int:
    """反向采集各 Agent 配置的新增权限并按 deny > ask > allow 合并回 config.json。"""
    resolver = _make_resolver(args)
    config_path = Path(args.config).resolve()
    config = _load_config(config_path)
    # extract 读的是 chezmoi 源模板，内部经 render_template_mock 解析出 /mock/... 占位符，
    # 这里统一还原为 {{ .VAR }}，避免把占位符写回统一配置。
    extracted_list = [unmock_template_value(adapter.extract(resolver)) for adapter in _select_adapters(args.agent)]
    new_config = _merge_config_data(config, extracted_list)

    new_text = json.dumps(new_config, indent=2, ensure_ascii=False) + "\n"
    if not write_or_diff(config_path, new_text, args.dry_run, resolver.root):
        print_styled("未发现需要合入统一配置的新增权限。", AnsiStyle.OK)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """校验所有 Agent 配置语法与一致性。"""
    resolver = _make_resolver(args)
    config = _load_config(Path(args.config).resolve())
    adapters = _select_adapters(args.agent)

    all_errors: list[str] = []
    for adapter in adapters:
        all_errors.extend(adapter.validate(resolver, config))

    if all_errors:
        for err in all_errors:
            print_styled(f"[ERROR] {err}", AnsiStyle.ERROR, file=sys.stderr)
        return 1

    print_styled(
        f"校验通过: 已验证 {len(adapters)} 个 Agent ({', '.join(a.name for a in adapters)})。",
        AnsiStyle.OK,
    )
    return 0


def cmd_list_agents(_args: argparse.Namespace) -> int:
    """列出所有已注册的 Agent 适配器及说明。"""
    for adapter in ADAPTERS.values():
        name = paint(adapter.name.value.ljust(16), AnsiStyle.TITLE)
        emit(f"{name} {adapter.name.desc} ({len(adapter.targets)} 个配置)")
    return 0


def cmd_list_targets(args: argparse.Namespace) -> int:
    """列出各 Agent 会更新的配置文件及解析后的实际路径。"""
    resolver = _make_resolver(args)
    adapters = _select_adapters(args.agent)
    for adapter in adapters:
        print_styled(f"[{adapter.name.value}] {adapter.name.desc}", AnsiStyle.TITLE)
        for target, resolved in adapter.resolve_targets(resolver):
            exists = resolved.exists()
            status = paint("已存在" if exists else "将新建", AnsiStyle.OK if exists else AnsiStyle.WARN)
            emit(f"  - {target.desc}: ~/{target.value} -> {paint(display_path(resolved), AnsiStyle.PATH)} ({status})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 参数解析器。"""
    default_root = _default_root()
    default_config = default_root / ".agent-config-sync.json"

    parser = get_base_parser()
    parser.prog = "agent_config_sync"
    parser.description = "统一管理与同步多 Agent（Claude/Codex/Gemini/OpenCode/Copilot/Devin）权限与 MCP 配置。"
    parser.add_argument("--root", default=str(default_root), help="chezmoi 源目录路径（chezmoi 模式使用）")
    parser.add_argument("--config", default=str(default_config), help="统一配置文件路径")
    parser.add_argument("--mode", choices=("chezmoi", "direct"), default="chezmoi", help=_MODE_HELP)
    parser.add_argument("--home", default=None, help="覆盖目标主目录（默认使用当前用户 HOME）")

    sub = parser.add_subparsers(dest="command", required=True)

    def _add_mode(sub_parser: argparse.ArgumentParser) -> None:
        # SUPPRESS 默认值：子命令未显式传 --mode 时保留顶层解析结果。
        sub_parser.add_argument("--mode", choices=("chezmoi", "direct"), default=argparse.SUPPRESS, help=_MODE_HELP)

    p_sync = sub.add_parser("sync", help="从统一配置同步到各 Agent 配置文件")
    _add_mode(p_sync)
    p_sync.add_argument("--dry-run", action="store_true", help="仅预览 diff，不写入文件")
    p_sync.add_argument("--agent", help="仅同步指定 Agent（逗号分隔）")
    p_sync.add_argument("--create", action="store_true", help="允许 chezmoi 模式下新建不存在的源文件")
    p_sync.set_defaults(func=cmd_sync)

    p_merge = sub.add_parser("merge", help="反向采集各 Agent 新增权限合并回统一配置")
    _add_mode(p_merge)
    p_merge.add_argument("--dry-run", action="store_true", help="仅预览 diff，不写入文件")
    p_merge.add_argument("--agent", help="仅从指定 Agent 采集（逗号分隔）")
    p_merge.set_defaults(func=cmd_merge)

    p_check = sub.add_parser("check", help="校验所有 Agent 配置语法与一致性")
    _add_mode(p_check)
    p_check.add_argument("--agent", help="仅校验指定 Agent（逗号分隔）")
    p_check.set_defaults(func=cmd_check)

    p_list = sub.add_parser("list-agents", help="列出所有已注册的 Agent 适配器")
    p_list.set_defaults(func=cmd_list_agents)

    p_targets = sub.add_parser("list-targets", help="查看各 Agent 会更新的配置文件及解析路径")
    _add_mode(p_targets)
    p_targets.add_argument("--agent", help="仅查看指定 Agent（逗号分隔）")
    p_targets.set_defaults(func=cmd_list_targets)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口。"""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))
