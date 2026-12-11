"""安全读写迁移计划文件，并校验完整性与运行环境。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

from plum_tools._pmerge.constants import DEFAULT_PLAN_FILENAME, PLAN_VERSION, PlanMode
from plum_tools._pmerge.models import MergeOptions, MergePlan, MoveItem
from plum_tools.utils.printer import display_path

_REQUIRED_PLAN_KEYS = {"runtime", "created_at", "options", "items", "ignored_count", "empty_dirs", "notes"}


def default_plan_path() -> Path:
    """返回默认计划文件路径（当前目录下的 .pmerge-plan.json）。"""
    return (Path.cwd() / DEFAULT_PLAN_FILENAME).resolve(strict=False)


def resolve_plan_path(raw: str | None) -> Path:
    """规范化计划文件路径，要求其父目录已存在。"""
    if not raw:
        return default_plan_path()
    path = Path(raw).expanduser().absolute()
    if not path.parent.exists() or not path.parent.is_dir():
        raise ValueError(f"计划文件的父目录不存在: {display_path(path.parent)}")
    return path.parent.resolve(strict=True) / path.name


def plan_checksum(data: dict[str, Any]) -> str:
    """计算规范 JSON 摘要，防止计划文件损坏或被手工修改。"""
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_runtime() -> dict[str, Any]:
    """记录当前用户与主机信息，避免跨环境误用计划。"""
    return {
        "version": PLAN_VERSION,
        "uid": os.getuid(),
        "host": os.uname().nodename,
        "platform": sys.platform,
        "home": str(Path.home().resolve()),
    }


def file_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    """提取普通文件的身份摘要用于检测并发修改。"""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def serialize_plan(plan: MergePlan) -> dict[str, Any]:
    """将无冲突的 MergePlan 序列化为带校验和的 JSON 字典。"""
    payload: dict[str, Any] = {
        "runtime": plan_runtime(),
        "created_at": plan.created_at,
        "options": {
            "sources": [str(src) for src in plan.sources],
            "dest": str(plan.dest),
            "depth": plan.depth,
            "ignore": list(plan.ignore),
            "mode": str(plan.mode),
        },
        "items": [item.to_plan_dict() for item in plan.items],
        "ignored_count": len(plan.ignored_paths),
        "empty_dirs": [str(path) for path in plan.empty_dirs],
        "notes": list(plan.notes),
    }
    payload["checksum"] = plan_checksum(payload)
    return payload


def save_plan(path: Path, plan: MergePlan, *, allow_overwrite: bool) -> None:
    """原子写入迁移计划文件，拒绝保存含冲突的计划或覆盖显式指定的已有文件。"""
    if plan.conflicts:
        raise ValueError("存在冲突，拒绝保存迁移计划")
    for item in plan.items:
        if path == item.src or item.src in path.parents:
            raise ValueError(f"计划文件不能位于待迁移条目内部: {display_path(path)}")
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"计划路径不是普通文件: {display_path(path)}")
        if not allow_overwrite:
            raise ValueError(f"计划文件已存在，拒绝覆盖: {display_path(path)}")

    payload = serialize_plan(plan)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.lexists(tmp_path):
            os.unlink(tmp_path)


def read_plan_file(path: Path) -> tuple[dict[str, Any], tuple[int, int, int, int], str]:
    """读取并校验计划文件，返回去除了 checksum 的数据、文件签名与摘要。"""
    if not os.path.lexists(path):
        raise ValueError(f"未找到迁移计划文件: {display_path(path)}，请先运行 pmerge scan 预览")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"迁移计划不是普通文件: {display_path(path)}")

    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("迁移计划必须为当前用户持有且其他用户不可写的普通文件")

    with path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("无效的迁移计划格式")

    checksum = data.pop("checksum", None)
    calculated = plan_checksum(data)
    if checksum != calculated:
        raise ValueError("迁移计划已损坏或被修改，请重新运行 pmerge scan")
    if set(data) != _REQUIRED_PLAN_KEYS:
        raise ValueError("迁移计划格式不完整，请重新运行 pmerge scan")
    if data.get("runtime") != plan_runtime():
        raise ValueError("迁移计划与当前用户、主机或版本不一致，请重新生成")
    return data, file_signature(info), calculated


def load_plan(path: Path) -> tuple[MergePlan, tuple[int, int, int, int], str]:
    """加载并反序列化迁移计划文件。"""
    data, sig, checksum = read_plan_file(path)
    try:
        raw_options = data["options"]
        depth = raw_options["depth"]
        if not isinstance(depth, int) or depth < 1:
            raise ValueError("迁移计划中的层级参数无效")
        merge_options = MergeOptions(
            sources=tuple(Path(src) for src in raw_options["sources"]),
            dest=Path(raw_options["dest"]),
            depth=depth,
            ignore=tuple(str(pattern) for pattern in raw_options["ignore"]),
            mode=PlanMode(raw_options.get("mode", PlanMode.MERGE)),
        )
        plan = MergePlan(
            options=merge_options,
            items=tuple(MoveItem.from_plan_dict(entry) for entry in data["items"]),
            conflicts=(),
            ignored_paths=(),
            empty_dirs=tuple(Path(entry) for entry in data["empty_dirs"]),
            notes=tuple(str(note) for note in data["notes"]),
            created_at=float(data["created_at"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"迁移计划内容无效: {exc}") from exc

    return plan, sig, checksum
