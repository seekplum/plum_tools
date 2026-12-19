"""安全读写 pide_recent 替换计划文件，并校验完整性与运行环境。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

from plum_tools._ide_recent.constants import DEFAULT_PLAN_FILENAME, PLAN_VERSION, AppName
from plum_tools._ide_recent.models import RecentPlan, TargetResult
from plum_tools.utils.printer import display_path

_REQUIRED_KEYS = {"runtime", "created_at", "options", "targets"}


def default_plan_path() -> Path:
    """返回默认计划文件路径（当前目录下的 .pide-recent-plan.json）。"""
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
    """计算规范 JSON 摘要，防止计划损坏或手工篡改。"""
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_runtime() -> dict[str, Any]:
    """绑定当前用户与主机环境。"""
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


def save_plan(path: Path, plan: RecentPlan, *, allow_overwrite: bool) -> None:
    """原子写入替换计划文件，默认计划可刷新，显式 --save-plan 不覆盖已有文件。"""
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"计划路径不是普通文件: {display_path(path)}")
        if not allow_overwrite:
            raise ValueError(f"计划文件已存在，拒绝覆盖: {display_path(path)}")

    payload: dict[str, Any] = {
        "runtime": plan_runtime(),
        "created_at": plan.created_at,
        "options": {
            "apps": [str(app) for app in plan.apps],
            "mappings": list(plan.mappings),
            "replacements": list(plan.replacements),
            "skip_workspace_hash": plan.skip_workspace_hash,
        },
        "targets": [item.to_plan_dict() for item in plan.results],
    }
    payload["checksum"] = plan_checksum(payload)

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
    """读取并校验计划文件完整性与运行环境。"""
    if not os.path.lexists(path):
        raise ValueError(f"未找到替换计划文件: {display_path(path)}，请先运行 pide_recent scan 预览")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"替换计划不是普通文件: {display_path(path)}")

    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("替换计划必须为当前用户持有且其他用户不可写的普通文件")

    with path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("无效的替换计划格式")

    checksum = data.pop("checksum", None)
    calculated = plan_checksum(data)
    if checksum != calculated:
        raise ValueError("替换计划已损坏或被修改，请重新运行 pide_recent scan")
    if set(data) != _REQUIRED_KEYS:
        raise ValueError("替换计划格式不完整，请重新运行 pide_recent scan")
    if data.get("runtime") != plan_runtime():
        raise ValueError("替换计划与当前用户、主机或版本不一致，请重新生成")
    return data, file_signature(info), calculated


def load_plan(path: Path) -> tuple[RecentPlan, tuple[int, int, int, int], str]:
    """加载并反序列化替换计划。"""
    data, sig, checksum = read_plan_file(path)
    try:
        options = data["options"]
        apps = tuple(AppName(app) for app in options["apps"])
        mappings = tuple(str(m) for m in options["mappings"])
        replacements = tuple(str(r) for r in options.get("replacements", []))
        skip_workspace_hash = bool(options["skip_workspace_hash"])
        results = tuple(TargetResult.from_plan_dict(item) for item in data["targets"])
        created_at = float(data["created_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"替换计划内容无效: {exc}") from exc

    plan = RecentPlan(
        apps=apps,
        mappings=mappings,
        replacements=replacements,
        skip_workspace_hash=skip_workspace_hash,
        results=results,
        created_at=created_at,
    )
    return plan, sig, checksum
