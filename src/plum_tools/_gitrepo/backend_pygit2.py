"""进程内 pygit2 后端：读取单仓库并产出与 subprocess 版等价的 Repository。

libgit2 进程内读取对象、索引与引用，避免 861 仓库 × 4 次 git 子进程的 fork/exec
开销。与 SubprocessBackend 共用 GitBackend 契约，可用差异测试互相校验输出。

已对齐的字段：bare / common_dir / worktree / remotes / 工作区计数 / 分支
upstream 与 ahead-behind / stash / detached / unborn。--fetch 暂不支持（保留
subprocess），submodule 归属判定为近似（无父项目时返回 False）。
"""

from __future__ import annotations

import os
import re
import threading

import pygit2
from pygit2.enums import FileStatus, ObjectType, ReferenceType, SortMode, SubmoduleIgnore, SubmoduleStatus

from plum_tools._gitrepo.constants import Status
from plum_tools._gitrepo.models import GitScanError, Repository
from plum_tools.utils.git import normalize_remote_url

# 子模块 gitlink 的索引模式位。
_GITLINK = 0o160000

# SubmoduleStatus 中描述子模块自身在父仓库索引/HEAD 间差异的位；
# 其中 INDEX_MODIFIED 对应 porcelain v2 中 gitlink 的暂存指针变化。
_SUBMODULE_INDEX_CHANGES = SubmoduleStatus.INDEX_ADDED | SubmoduleStatus.INDEX_DELETED | SubmoduleStatus.INDEX_MODIFIED
# SubmoduleStatus 中描述子模块工作区内容差异的位；WD_MODIFIED 单独表示检出提交指针变化，
# 其余位分别对应未初始化、增删、索引暂存、工作区修改与未跟踪内容。
_SUBMODULE_WD_CHANGES = (
    SubmoduleStatus.WD_UNINITIALIZED
    | SubmoduleStatus.WD_ADDED
    | SubmoduleStatus.WD_DELETED
    | SubmoduleStatus.WD_MODIFIED
    | SubmoduleStatus.WD_INDEX_MODIFIED
    | SubmoduleStatus.WD_WD_MODIFIED
    | SubmoduleStatus.WD_UNTRACKED
)
_SUBMODULE_CONTENT_CHANGES = _SUBMODULE_WD_CHANGES & ~SubmoduleStatus.WD_MODIFIED


class Pygit2Backend:
    """以 pygit2 读取仓库；同一扫描内按 common_dir 缓存共享分支查询。"""

    def __init__(self) -> None:
        self._shared: dict[str, tuple[str | None, list[str]]] = {}
        self._lock = threading.Lock()

    def scan(
        self,
        path: str,
        *,
        fetch: bool,
        stash: bool = True,
        detail: bool = False,
        ignored_statuses: tuple[str, ...] = (),
    ) -> Repository:
        """读取 path 并返回 Repository；单仓库失败记录到 errors 而非抛出。"""
        repo = Repository(path)
        try:
            lib = self._open(path)
        except GitScanError as exc:
            repo.errors.append(str(exc))
            return repo

        branches = None
        stage = "读取仓库信息"
        try:
            self._identify(repo, lib)
            branches, errors = self._shared_refs(repo, lib, fetch)
            repo.errors.extend(errors)
            stage = "读取仓库状态"
            if repo.bare:
                self._read_bare(repo, lib, stash, ignored_statuses)
            else:
                self._read_worktree(repo, lib, stash, detail, ignored_statuses)
            if repo.branch.startswith("HEAD@"):
                repo.commit_time = self._committer_time(lib, repo.commit)
        except (pygit2.GitError, KeyError, OSError, GitScanError) as exc:
            repo.errors.append(f"{stage}失败：{exc}")
        finally:
            # 批量扫描时立即释放 pack 文件句柄，避免累积到下一次垃圾回收。
            lib.free()
        if branches is not None:
            self._read_branches(repo, branches, ignored_statuses)
        return repo

    # ---- 打开与身份 ----

    def _open(self, path: str) -> pygit2.Repository:
        try:
            return pygit2.Repository(path)
        except Exception as exc:
            raise GitScanError(f"无法打开仓库 {path}：{exc}") from exc

    def _identify(self, repo: Repository, lib: pygit2.Repository) -> None:
        repo.bare = bool(lib.is_bare)
        repo.common_dir = self._common_dir(lib)
        repo.worktree = os.path.normpath(lib.path) != os.path.normpath(repo.common_dir)
        repo.submodule = self._in_submodule(lib)
        self._read_remotes(repo, lib)

    @staticmethod
    def _common_dir(lib: pygit2.Repository) -> str:
        """由 .git 目录推断 common-dir：linked worktree 的 .git 在 <common>/worktrees/<n> 下。"""
        git_path = lib.path.rstrip(os.sep)
        parts = git_path.split(os.sep)
        if "worktrees" in parts:
            idx = parts.index("worktrees")
            return os.sep.join(parts[:idx])
        return git_path

    @staticmethod
    def _in_submodule(lib: pygit2.Repository) -> bool:
        """本仓库是某父项目的子模块：父目录 discover 命中且父 index 含指向本 gitdir 的 gitlink。"""
        parent = pygit2.discover_repository(os.path.dirname(os.path.abspath(lib.path)))
        if not parent:
            return False
        parent_repo = pygit2.Repository(parent)
        try:
            my_gitdir = os.path.abspath(lib.path)
            for item in parent_repo.index:
                if item.mode == _GITLINK:
                    try:
                        sub_abs = os.path.abspath(os.path.join(parent_repo.workdir or parent, item.path))
                    except (OSError, ValueError):
                        continue
                    if os.path.abspath(f"{sub_abs}.git") == my_gitdir:
                        return True
            return False
        finally:
            parent_repo.free()

    def _read_remotes(self, repo: Repository, lib: pygit2.Repository) -> None:
        """读取全部 remote 的 url/pushurl，等价 config --get-regexp；无远程标记 no-remote。"""
        urls: dict[str, list[str]] = {}
        for entry in lib.config:
            match = re.fullmatch(r"remote\.(.+)\.(?:url|pushurl)", entry.name)
            if match is None:
                continue
            name, value = match.group(1), (entry.value or "").strip()
            if not value:
                repo.errors.append(f"无法解析远程 {name} 的地址")
                continue
            try:
                urls.setdefault(name, []).append(normalize_remote_url(value, repo.path))
            except (OSError, ValueError, RuntimeError):
                repo.errors.append(f"无法解析远程 {name} 的地址")
        for name in sorted(urls, key=lambda item: (item != "upstream", item != "origin", item)):
            unique = list(dict.fromkeys(urls[name]))
            if not unique:
                continue
            repo.remotes[name] = unique
            if not repo.remote_url:
                repo.remote_name, repo.remote_url = name, unique[0]
        if not repo.remotes and not repo.remote_url:
            repo.issues.append(Status.NO_REMOTE.desc)
            repo.statuses.append(Status.NO_REMOTE)

    # ---- 共享引用（分支查询 + 可选 fetch）----

    def _shared_refs(self, repo: Repository, lib: pygit2.Repository, fetch: bool) -> tuple[str | None, list[str]]:
        """同一 common_dir 的多个 worktree 复用一次分支读取；fetch 暂不支持。"""
        errors: list[str] = []
        if fetch:
            errors.append("pygit2 后端暂不支持 --fetch，请改用默认 subprocess 后端")
        key = repo.common_dir
        with self._lock:
            if key in self._shared:
                cached, cached_errors = self._shared[key]
                repo.errors.extend(cached_errors)
                return cached, []
            try:
                cached = self._branch_output(lib)
                cached_errors = []
            except (pygit2.GitError, KeyError, OSError, GitScanError) as exc:
                cached, cached_errors = None, [f"读取分支引用失败：{exc}"]
            self._shared[key] = (cached, cached_errors)
            repo.errors.extend(cached_errors)
            return cached, []

    def _branch_output(self, lib: pygit2.Repository) -> str:
        """生成与 for-each-ref _BRANCH_FORMAT 对齐的本地分支行，字段 \\0 分隔。"""
        lines: list[str] = []
        for refname in sorted(lib.references):
            if not refname.startswith("refs/heads/"):
                continue
            name = refname.removeprefix("refs/heads/")
            upstream, upstream_short, tracking, remote = "", "", "", ""
            up_refname = self._upstream_ref(lib, name)
            if up_refname is not None:
                upstream = up_refname
                upstream_short = up_refname.removeprefix("refs/remotes/")
                if up_refname.startswith("refs/heads/"):
                    remote = "."
                elif up_refname.startswith("refs/remotes/"):
                    remote = upstream_short.split("/", 1)[0]
                    ahead, behind = self._ahead_behind(lib, lib.references[refname].target, up_refname)
                    tracking = self._tracking_string(ahead, behind, lib, up_refname)
            commit = lib.get(lib.references[refname].target)
            lines.append(
                "\0".join(
                    [
                        name,
                        upstream,
                        upstream_short,
                        tracking,
                        remote,
                        str(int(commit.committer.time)) if commit else "0",
                    ]
                )
            )
        return "\n".join(lines)

    @staticmethod
    def _upstream_ref(lib: pygit2.Repository, branch: str) -> str | None:
        """读取分支 upstream 的完整 ref 名（如 refs/remotes/origin/main）；无则返回 None。"""
        try:
            br = lib.branches.local[branch]
        except (KeyError, pygit2.GitError):
            return None
        try:
            up = br.upstream
        except (KeyError, pygit2.GitError, AttributeError):
            return None
        return up.name if up is not None else None

    @staticmethod
    def _tracking_string(ahead: int, behind: int, lib: pygit2.Repository, up_refname: str) -> str:
        """upstream 指向 remote 但对应跟踪 ref 已删除时，等价 git 的 gone 状态。"""
        if ahead == 0 and behind == 0:
            return ""
        try:
            lib.references[up_refname]
        except (KeyError, pygit2.GitError):
            return "gone"
        parts = []
        if ahead:
            parts.append(f"ahead {ahead}")
        if behind:
            parts.append(f"behind {behind}")
        return ", ".join(parts)

    def _ahead_behind(self, lib: pygit2.Repository, local_oid, up_refname: str) -> tuple[int, int]:
        """等价 git rev-list：ahead=len(rev-list local ^base)，behind=len(rev-list up ^base)。"""
        try:
            up_oid = lib.references[up_refname].target
        except (KeyError, pygit2.GitError):
            return 0, 0
        base = lib.merge_base(local_oid, up_oid)

        def count(oid) -> int:
            walker = lib.walk(oid, SortMode.TIME | SortMode.TOPOLOGICAL)
            if base is not None:
                walker.hide(base)
            return sum(1 for _ in walker)

        return count(local_oid), count(up_oid)

    # ---- 工作区 ----

    def _read_head(self, repo: Repository, lib: pygit2.Repository, ignored: tuple[str, ...]) -> None:
        """解析 HEAD：symbolic→分支名（可能 unborn），direct→detached。"""
        try:
            head = lib.references["HEAD"]
        except pygit2.GitError:
            repo.branch, repo.commit = "", ""
            return
        if head.type == ReferenceType.DIRECT:
            commit = str(head.target)
            repo.commit = commit
            self._set_detached_head(repo, commit[:7], ignored)
            return
        target = str(head.target)
        repo.branch = target.removeprefix("refs/heads/") or target
        try:
            repo.commit = str(head.peel(ObjectType.COMMIT).id)
        except pygit2.GitError:
            repo.commit = ""

    def _read_worktree(  # pylint: disable=too-many-locals
        self,
        repo: Repository,
        lib: pygit2.Repository,
        stash: bool,
        detail: bool,
        ignored_statuses: tuple[str, ...],
    ) -> None:
        counts = dict.fromkeys((Status.STAGED, Status.UNSTAGED, Status.UNTRACKED, Status.CONFLICT), 0)
        submodules = 0
        repo.counts.update({"stash": 0} if stash else {})
        repo.changes = []
        # 与 subprocess `--untracked-files=all`（不含 --ignored）对齐：ignored=False。
        status_map = lib.status(untracked_files="all", ignored=False)
        for path, flags in sorted(status_map.items()):
            is_submodule = self._is_gitlink(lib, path)
            if is_submodule and "submodule-pointer" in ignored_statuses:
                pointer = self._worktree_pointer_change(lib, path, flags)
                if pointer == "drop":
                    continue
                if pointer == "unstaged":
                    flags &= ~FileStatus.WT_MODIFIED
            submodules += is_submodule
            staged = bool(flags & (FileStatus.INDEX_NEW | FileStatus.INDEX_MODIFIED | FileStatus.INDEX_RENAMED))
            unstaged = bool(flags & (FileStatus.WT_MODIFIED | FileStatus.WT_RENAMED | FileStatus.WT_TYPECHANGE))
            untracked = bool(flags & FileStatus.WT_NEW)
            conflicted = bool(flags & FileStatus.CONFLICTED)
            if untracked and not (staged or unstaged or conflicted):
                counts[Status.UNTRACKED] += 1
            if conflicted:
                counts[Status.CONFLICT] += 1
            counts[Status.STAGED] += staged
            counts[Status.UNSTAGED] += unstaged
            if detail and (staged or unstaged or untracked or conflicted):
                repo.changes.append(self._change_entry(path, flags, is_submodule))
        self._read_head(repo, lib, ignored_statuses)
        if stash:
            count = self._stash_count(lib)
            repo.counts["stash"] = count
            if count:
                repo.issues.append(f"{Status.STASH.desc} {count}")
                repo.statuses.append(Status.STASH)
        repo.issues.extend(f"{status.desc} {count}" for status, count in counts.items() if count)
        if submodules:
            repo.issues.append(f"其中子模块 {submodules}")
            repo.statuses.append("submodule")
        repo.counts.update({status.value: count for status, count in counts.items()})
        repo.statuses.extend(status.value for status, count in counts.items() if count)
        if detail and stash and repo.counts.get("stash"):
            repo.stashes = self._stash_list(lib)

    def _is_gitlink(self, lib: pygit2.Repository, path: str) -> bool:
        try:
            entry = lib.index[path]
            return entry.mode == _GITLINK
        except (KeyError, pygit2.GitError):
            return False

    @staticmethod
    def _worktree_pointer_change(lib: pygit2.Repository, path: str, flags: int) -> str | None:
        """判断子模块的未暂存差异是否仅为检出提交指针变化。

        对齐 subprocess 后端 `_without_worktree_pointer` 对 porcelain v2 `SC` 记录的处理：
        返回 "drop" 表示整条忽略（仅未暂存指针），"unstaged" 表示保留条目但去掉未暂存
        指针（已同时暂存指针），None 表示不做忽略处理。
        """
        if not flags & FileStatus.WT_MODIFIED:
            return None
        if flags & (
            FileStatus.WT_NEW
            | FileStatus.WT_DELETED
            | FileStatus.WT_TYPECHANGE
            | FileStatus.WT_RENAMED
            | FileStatus.CONFLICTED
        ):
            return None
        try:
            status = lib.submodules.status(path, ignore=SubmoduleIgnore.NONE)
        except (KeyError, pygit2.GitError, OSError):
            return None
        if not status & SubmoduleStatus.WD_MODIFIED:
            return None
        if status & _SUBMODULE_CONTENT_CHANGES:
            return None
        return "unstaged" if status & _SUBMODULE_INDEX_CHANGES else "drop"

    @staticmethod
    def _change_entry(path: str, flags: int, is_submodule: bool) -> dict[str, str]:
        """按 flag 生成 detail 变更项；kind 映射 subprocess porcelain v2 的 1/2/u/?。"""
        if flags & FileStatus.WT_NEW and not (flags & FileStatus.INDEX_NEW):
            kind = "?"
        elif flags & FileStatus.CONFLICTED:
            kind = "u"
        elif flags & FileStatus.INDEX_NEW:
            kind = "1"
        elif flags & FileStatus.WT_MODIFIED:
            kind = "2"
        else:
            kind = "1"
        entry = {"status": "??" if kind == "?" else _status_code(flags), "path": path}
        if is_submodule:
            entry["submodule"] = "子模块"
        return entry

    @staticmethod
    def _stash_count(lib: pygit2.Repository) -> int:
        try:
            return len(lib.listall_stashes())
        except (AttributeError, pygit2.GitError):
            return 0

    @staticmethod
    def _stash_list(lib: pygit2.Repository) -> list[str]:
        """对齐 `git stash list` 输出：每行 `stash@{n}: <subject>`。"""
        try:
            return [f"stash@{{{i}}}: {stash.message}" for i, stash in enumerate(lib.listall_stashes())]
        except (AttributeError, pygit2.GitError):
            return []

    # ---- 裸仓库 ----

    def _read_bare(self, repo: Repository, lib: pygit2.Repository, stash: bool, ignored: tuple[str, ...]) -> None:
        repo.counts.update(staged=0, unstaged=0, untracked=0, conflict=0)
        self._read_head(repo, lib, ignored)
        if stash:
            count = self._stash_count(lib)
            repo.counts["stash"] = count
            if count:
                repo.issues.append(f"{Status.STASH.desc} {count}")
                repo.statuses.append(Status.STASH)

    def _committer_time(self, lib: pygit2.Repository, commit: str) -> int:
        try:
            commit_obj = lib.get(commit)
            return int(commit_obj.committer.time) if commit_obj else 0
        except (KeyError, pygit2.GitError):
            return 0

    @staticmethod
    def _set_detached_head(repo: Repository, commit: str, ignored: tuple[str, ...]) -> None:
        repo.branch = f"HEAD@{commit}"
        if "detached" not in ignored:
            repo.issues.append("游离 HEAD")
            repo.statuses.append("detached")

    # ---- 分支（与 subprocess 版 _read_branches 对齐）----

    # pylint: disable=too-many-locals
    def _read_branches(self, repo: Repository, output: str, ignored: tuple[str, ...]) -> None:
        repo.local_branches = []
        repo.counts.update(ahead=0, behind=0)
        if not output and not repo.branch.startswith("HEAD@"):
            repo.issues.append("尚无提交")
            repo.statuses.append("unborn")
        # 与 subprocess 版一致：取各本地分支 tip 提交时间最大值，游离 HEAD 经 commit_time 并入。
        latest = repo.commit_time or 0
        for line in output.splitlines():
            if not line:
                continue
            name, upstream, upstream_name, tracking, remote, timestamp = line.split("\0")
            repo.local_branches.append(name)
            if timestamp and int(timestamp) > latest:
                latest = int(timestamp)
            if name == repo.branch and timestamp:
                repo.commit_time = int(timestamp)
            if not upstream:
                repo.add_branch_issue(name, "：无 upstream")
                repo.statuses.append("no-upstream")
                continue
            if tracking == "gone":
                repo.add_branch_issue(name, f"：upstream 已失效（{upstream_name}）")
                repo.statuses.append("gone")
                continue
            if remote == ".":
                repo.add_branch_issue(name, f"：跟踪本地分支（{upstream_name}）")
                repo.statuses.append("local-upstream")
            elif not tracking:
                repo.synced_upstreams[name] = upstream_name
            differences = [
                (kind, n) for kind, n in re.findall(r"(ahead|behind) (\d+)", tracking) if kind not in ignored
            ]
            for kind, count in differences:
                repo.counts[kind] += int(count)
            if differences:
                labels = {"ahead": "领先", "behind": "落后"}
                summary = "，".join(f"{labels[kind]} {count}" for kind, count in differences)
                repo.add_branch_issue(name, f" → {upstream_name}：{summary}")
                repo.statuses.extend(kind for kind, _ in differences)
        repo.max_commit_time = latest or None


def _status_code(flags: int) -> str:
    """把 FileStatus flag 折算成 porcelain 的 <index><worktree> 两位状态码。"""
    staged = "M" if flags & (FileStatus.INDEX_NEW | FileStatus.INDEX_MODIFIED | FileStatus.INDEX_RENAMED) else "."
    wt = "M" if flags & (FileStatus.WT_MODIFIED | FileStatus.WT_RENAMED | FileStatus.WT_TYPECHANGE) else "."
    return f"{staged}{wt}"
