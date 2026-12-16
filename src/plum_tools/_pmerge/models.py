"""pmerge 的数据模型与计划序列化结构。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from plum_tools._pmerge.constants import ConflictKind, EntryKind, PlanMode


@dataclass(frozen=True)
class MoveItem:  # pylint: disable=too-many-instance-attributes
    """单条待迁移的文件系统条目。"""

    src: Path
    dst: Path
    src_root: Path
    rel_path: str
    depth: int
    kind: EntryKind
    identity: tuple[int, int]
    is_git_repo: bool = False

    def to_plan_dict(self) -> dict[str, Any]:
        """转为可持久化的字典。"""
        return {
            "src": str(self.src),
            "dst": str(self.dst),
            "src_root": str(self.src_root),
            "rel_path": self.rel_path,
            "depth": self.depth,
            "kind": str(self.kind),
            "identity": [self.identity[0], self.identity[1]],
            "is_git_repo": self.is_git_repo,
        }

    @classmethod
    def from_plan_dict(cls, data: dict[str, Any]) -> MoveItem:
        """从持久化字典还原并校验基础字段类型。"""
        identity = data["identity"]
        if not isinstance(identity, list) or len(identity) != 2 or not all(isinstance(part, int) for part in identity):
            raise ValueError("迁移计划中的条目身份字段无效")
        depth = data["depth"]
        if not isinstance(depth, int) or depth < 1:
            raise ValueError("迁移计划中的条目层级无效")
        is_git_repo = data.get("is_git_repo", False)
        if not isinstance(is_git_repo, bool):
            raise ValueError("迁移计划中的 Git 仓库标记无效")
        return cls(
            src=Path(data["src"]),
            dst=Path(data["dst"]),
            src_root=Path(data["src_root"]),
            rel_path=str(data["rel_path"]),
            depth=depth,
            kind=EntryKind(data["kind"]),
            identity=(identity[0], identity[1]),
            is_git_repo=is_git_repo,
        )


@dataclass(frozen=True)
class Conflict:
    """扫描阶段发现的阻塞性冲突。"""

    kind: ConflictKind
    rel_path: str
    dst: Path
    sources: tuple[Path, ...]
    message: str


@dataclass(frozen=True)
class MergeOptions:
    """一次迁移任务的扫描配置。"""

    sources: tuple[Path, ...]
    dest: Path
    depth: int
    ignore: tuple[str, ...]
    mode: PlanMode = PlanMode.MERGE


@dataclass(frozen=True)
class MergePlan:
    """一次完整扫描或从计划文件加载的迁移方案。"""

    options: MergeOptions
    items: tuple[MoveItem, ...]
    conflicts: tuple[Conflict, ...]
    ignored_paths: tuple[Path, ...]
    empty_dirs: tuple[Path, ...]
    notes: tuple[str, ...]
    created_at: float

    @property
    def sources(self) -> tuple[Path, ...]:
        """返回源目录列表。"""
        return self.options.sources

    @property
    def dest(self) -> Path:
        """返回目标根目录。"""
        return self.options.dest

    @property
    def depth(self) -> int:
        """返回迁移层级。"""
        return self.options.depth

    @property
    def ignore(self) -> tuple[str, ...]:
        """返回忽略模式列表。"""
        return self.options.ignore

    @property
    def mode(self) -> PlanMode:
        """返回计划生成模式。"""
        return self.options.mode
