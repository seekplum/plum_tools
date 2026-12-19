"""pide_recent 的数据模型与计划序列化结构。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from plum_tools._ide_recent.constants import AppName


@dataclass(frozen=True)
class PathRule:
    """单条源前缀到目标前缀的替换规则。"""

    old_abs: str
    new_abs: str
    old_tilde: str | None
    new_tilde: str | None


@dataclass(frozen=True)
class ChangeRecord:
    """单条被替换的原始值与目标值。"""

    old: str
    new: str


@dataclass(frozen=True)
class TargetResult:
    """单个存储目标（SQLite、JSON、文本或目录）的预览/执行结果。"""

    app: AppName
    path: Path
    kind: str
    changes: tuple[ChangeRecord, ...]
    target_type: str = ""
    applied: bool = False
    backup_path: Path | None = None

    def to_plan_dict(self) -> dict[str, Any]:
        """转为可持久化的计划条目字典。"""
        return {
            "app": str(self.app),
            "path": str(self.path),
            "kind": self.kind,
            "target_type": self.target_type,
            "changes": [{"old": c.old, "new": c.new} for c in self.changes],
        }

    @classmethod
    def from_plan_dict(cls, data: dict[str, Any]) -> TargetResult:
        """从持久化字典还原计划条目。"""
        raw_changes = data["changes"]
        if not isinstance(raw_changes, list):
            raise ValueError("计划中的变更列表格式无效")
        changes = tuple(ChangeRecord(old=str(item["old"]), new=str(item["new"])) for item in raw_changes)
        return cls(
            app=AppName(data["app"]),
            path=Path(data["path"]),
            kind=str(data["kind"]),
            target_type=str(data["target_type"]),
            changes=changes,
            applied=False,
            backup_path=None,
        )


@dataclass(frozen=True)
class RecentPlan:
    """一次 scan 保存或加载的替换计划。"""

    apps: tuple[AppName, ...]
    mappings: tuple[str, ...]
    replacements: tuple[str, ...]
    skip_workspace_hash: bool
    results: tuple[TargetResult, ...]
    created_at: float
