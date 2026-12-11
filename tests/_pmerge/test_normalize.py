"""测试 _pmerge.normalize 的 Git 仓库扫描、owner 规范目标计算与冲突检测。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from plum_tools._pmerge.constants import DEFAULT_IGNORE_NAMES, ConflictKind, PlanMode
from plum_tools._pmerge.normalize import compute_normalized_target, scan_normalize


def _init_git_repo(path: Path, remotes: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet"], cwd=path, check=True)  # nosec B603 B607
    for name, url in (remotes or {}).items():
        subprocess.run(["git", "remote", "add", name, url], cwd=path, check=True)  # nosec B603 B607
    return path


@pytest.mark.parametrize(
    "repo_path, owner_parts, expected",
    [
        (
            Path("/work/woqutech.com/qdeploy"),
            ("product-ui",),
            Path("/work/woqutech.com/product-ui/qdeploy"),
        ),
        (
            Path("/work/woqutech.com/woqu-ansible-qdata"),
            ("qdeploy",),
            Path("/work/woqutech.com/qdeploy/woqu-ansible-qdata"),
        ),
        (
            Path("/work/woqutech.com/product-ui/qdeploy"),
            ("product-ui",),
            None,
        ),
        (
            Path("/work/woqutech.com/product-ui/custom-local-name"),
            ("product-ui",),
            None,
        ),
        (
            Path("/work/woqutech.com/QCSS"),
            ("QCSS",),
            Path("/work/woqutech.com/QCSS/QCSS"),
        ),
        (
            Path("/work/woqutech.com/qdeploy"),
            ("group", "sub"),
            Path("/work/woqutech.com/group/sub/qdeploy"),
        ),
        (
            Path("/work/woqutech.com/group/my-svc"),
            ("group", "sub"),
            Path("/work/woqutech.com/group/sub/my-svc"),
        ),
        (
            Path("/work/woqutech.com/group/sub/my-svc"),
            ("group", "sub"),
            None,
        ),
    ],
)
def test_compute_normalized_target(
    repo_path: Path,
    owner_parts: tuple[str, ...],
    expected: Path | None,
) -> None:
    assert compute_normalized_target(repo_path, owner_parts) == expected


def test_scan_normalize_multiple_roots_preserves_dir_names_and_subgroups(tmp_path: Path) -> None:
    web = tmp_path / "WebProjects"
    py = tmp_path / "PythonProjects"

    qdeploy = _init_git_repo(
        web / "woqutech.com" / "qdeploy",
        {"origin": "git@gitlab.woqutech.com:product-ui/qdeploy.git"},
    )
    ansible = _init_git_repo(
        web / "woqutech.com" / "woqu-ansible",
        {"origin": "git@gitlab.woqutech.com:qdeploy/woqu-ansible.git"},
    )
    ansible_qdata = _init_git_repo(
        web / "woqutech.com" / "woqu-ansible-qdata",
        {"origin": "git@gitlab.woqutech.com:qdeploy/woqu-ansible.git"},
    )
    # 同名 owner/repo（如 QCSS -> QCSS/QCSS）允许通过中转移动，不报错
    qcss = _init_git_repo(
        web / "woqutech.com" / "QCSS",
        {"origin": "git@gitlab.woqutech.com:QCSS/QCSS.git"},
    )
    # 已符合规范的仓库跳过（即便本地目录名不同于远端 repo 名）
    _init_git_repo(
        web / "woqutech.com" / "product-ui" / "already-ok-custom",
        {"origin": "git@gitlab.woqutech.com:product-ui/already-ok.git"},
    )
    # 多级 subgroup 保留完整命名空间
    nested = _init_git_repo(
        py / "woqutech.com" / "svc",
        {"origin": "https://gitlab.woqutech.com/platform/core/svc.git"},
    )
    # 无 remote 的仓库跳过并记录在 notes 中
    _init_git_repo(py / "woqutech.com" / "no-remote")

    plan = scan_normalize((web, py), DEFAULT_IGNORE_NAMES)

    assert plan.mode == PlanMode.NORMALIZE
    assert plan.dest == tmp_path
    assert not plan.conflicts
    assert {(item.src, item.dst) for item in plan.items} == {
        (qdeploy, web / "woqutech.com" / "product-ui" / "qdeploy"),
        (ansible, web / "woqutech.com" / "qdeploy" / "woqu-ansible"),
        (ansible_qdata, web / "woqutech.com" / "qdeploy" / "woqu-ansible-qdata"),
        (qcss, web / "woqutech.com" / "QCSS" / "QCSS"),
        (nested, py / "woqutech.com" / "platform" / "core" / "svc"),
    }
    assert any("已规范 1 个" in note and "待调整 5 个" in note and "跳过 1 个" in note for note in plan.notes)
    assert any("no-remote" in note for note in plan.notes)


def test_scan_normalize_detects_target_exists_and_prefers_remote(tmp_path: Path) -> None:
    root = tmp_path / "WebProjects"
    # 目标已存在
    _init_git_repo(
        root / "woqutech.com" / "qdeploy",
        {"origin": "git@gitlab.woqutech.com:product-ui/qdeploy.git"},
    )
    (root / "woqutech.com" / "product-ui" / "qdeploy").mkdir(parents=True)

    plan = scan_normalize((root,), DEFAULT_IGNORE_NAMES)
    assert [conflict.kind for conflict in plan.conflicts] == [ConflictKind.TARGET_EXISTS]

    # 验证 --remote 优先选择指定 remote
    custom_root = tmp_path / "Custom"
    repo = _init_git_repo(
        custom_root / "woqutech.com" / "demo-local",
        {
            "origin": "git@gitlab.woqutech.com:fork-user/demo.git",
            "upstream": "git@gitlab.woqutech.com:official-org/demo.git",
        },
    )
    custom_plan = scan_normalize((custom_root,), DEFAULT_IGNORE_NAMES, preferred_remote="upstream")
    assert not custom_plan.conflicts
    assert len(custom_plan.items) == 1
    assert custom_plan.items[0].src == repo
    assert custom_plan.items[0].dst == custom_root / "woqutech.com" / "official-org" / "demo-local"
