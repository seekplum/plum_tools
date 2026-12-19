"""解析路径替换映射，并递归重写 file:// URI、绝对路径与 ~/ 路径。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse, urlunparse

from plum_tools._ide_recent.models import ChangeRecord, PathRule


def _normalize_abs(raw: str, home: Path) -> str:
    """将用户输入路径规范化为不含末尾斜杠的 POSIX 绝对路径。"""
    text = raw.strip()
    if text == "~":
        expanded = home
    elif text.startswith("~/"):
        expanded = home / text[2:]
    else:
        expanded = Path(text).expanduser()
    resolved = os.path.normpath(str(expanded.absolute()))
    if resolved != "/" and resolved.endswith("/"):
        return resolved.rstrip("/")
    return resolved


def _to_tilde(abs_path: str, home_str: str) -> str | None:
    """若路径位于用户主目录下，返回 ~ 缩写形式，否则返回 None。"""
    if abs_path == home_str:
        return "~"
    if abs_path.startswith(f"{home_str}/"):
        return f"~{abs_path[len(home_str) :]}"
    return None


def parse_path_rules(raw_mappings: Sequence[str], *, home: Path | None = None) -> tuple[PathRule, ...]:
    """解析 OLD=NEW 映射列表并按源前缀长度降序排列（最长前缀优先）。"""
    if not raw_mappings:
        raise ValueError("至少需要提供一组 OLD=NEW 路径映射")
    home_path = (home or Path.home()).resolve(strict=False)
    home_str = str(home_path).rstrip("/") or "/"

    seen_old: set[str] = set()
    rules: list[PathRule] = []
    for raw in raw_mappings:
        if raw.count("=") != 1:
            raise ValueError(f"无效的映射格式: {raw!r}，应为 OLD=NEW")
        old_raw, new_raw = raw.split("=", 1)
        if not old_raw.strip() or not new_raw.strip():
            raise ValueError(f"映射路径不能为空: {raw!r}")
        old_abs = _normalize_abs(old_raw, home_path)
        new_abs = _normalize_abs(new_raw, home_path)
        if old_abs == new_abs:
            raise ValueError(f"源路径与目标路径相同: {raw!r}")
        if old_abs in seen_old:
            raise ValueError(f"存在重复的源路径映射: {old_abs}")
        seen_old.add(old_abs)
        rules.append(
            PathRule(
                old_abs=old_abs,
                new_abs=new_abs,
                old_tilde=_to_tilde(old_abs, home_str),
                new_tilde=_to_tilde(new_abs, home_str),
            )
        )

    rules.sort(key=lambda rule: len(rule.old_abs), reverse=True)
    return tuple(rules)


def parse_text_rules(raw_replacements: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """解析 OLD=NEW 字面替换列表，以最后一个 = 分隔（OLD 可包含 =，NEW 不可）。"""
    rules: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in raw_replacements:
        if "=" not in raw:
            raise ValueError(f"无效的替换格式: {raw!r}，应为 OLD=NEW")
        old, new = raw.rsplit("=", 1)
        if not old or not new:
            raise ValueError(f"替换内容不能为空: {raw!r}")
        if old == new:
            raise ValueError(f"替换两侧内容相同: {raw!r}")
        if old in seen:
            raise ValueError(f"存在重复的替换源: {old!r}")
        seen.add(old)
        rules.append((old, new))
    return tuple(rules)


def _replace_prefix(path: str, old: str, new: str) -> str | None:
    """按路径边界替换前缀，避免 /foo 误匹配 /foobar。"""
    if path == old:
        return new
    if path.startswith(f"{old}/"):
        return f"{new}{path[len(old) :]}"
    return None


def rewrite_text(text: str, rules: tuple[PathRule, ...]) -> str:
    """按规则替换单个字符串中的 file:// URI、绝对路径或 ~/ 路径。"""
    if text.startswith("file://"):
        parsed = urlparse(text)
        decoded_path = unquote(parsed.path)
        for rule in rules:
            replaced = _replace_prefix(decoded_path, rule.old_abs, rule.new_abs)
            if replaced is not None:
                return urlunparse(parsed._replace(path=quote(replaced, safe="/")))
        return text

    for rule in rules:
        replaced = _replace_prefix(text, rule.old_abs, rule.new_abs)
        if replaced is not None:
            return replaced
        if rule.old_tilde and rule.new_tilde:
            replaced_tilde = _replace_prefix(text, rule.old_tilde, rule.new_tilde)
            if replaced_tilde is not None:
                return replaced_tilde
    return text


def rewrite_json(obj: Any, rules: tuple[PathRule, ...], changes: list[ChangeRecord]) -> Any:
    """递归替换 JSON 对象中的键与字符串值，并记录所有变更。"""
    if isinstance(obj, str):
        updated = rewrite_text(obj, rules)
        if updated != obj:
            changes.append(ChangeRecord(old=obj, new=updated))
        return updated
    if isinstance(obj, list):
        return [rewrite_json(item, rules, changes) for item in obj]
    if isinstance(obj, dict):
        result: dict[str, Any] = {}
        for key, value in obj.items():
            new_key = rewrite_text(key, rules) if isinstance(key, str) else key
            if new_key != key:
                changes.append(ChangeRecord(old=str(key), new=str(new_key)))
            result[new_key] = rewrite_json(value, rules, changes)
        return result
    return obj


def _dedup_list(items: list[Any]) -> list[Any]:
    seen: set[str] = set()
    unique: list[Any] = []
    for item in items:
        sig = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if sig not in seen:
            seen.add(sig)
            unique.append(item)
    return unique


def dedup_recent_entries(data: Any) -> Any:
    """对最近打开记录（entries）及工作区信任列表（uriInfo）去重并保持首次出现顺序。"""
    if not isinstance(data, dict):
        return data
    updated = dict(data)
    if isinstance(updated.get("entries"), list):
        updated["entries"] = _dedup_list(updated["entries"])
    if isinstance(updated.get("uriInfo"), list):
        updated["uriInfo"] = _dedup_list(updated["uriInfo"])
    return updated


def compute_workspace_hash(folder_path: Path) -> str:
    """按 VS Code 单文件夹工作区算法计算 workspaceStorage 目录哈希。"""
    st = os.stat(folder_path)
    if sys.platform == "darwin" and hasattr(st, "st_birthtime"):
        salt = str(int(st.st_birthtime * 1000))
    else:
        salt = str(st.st_ino)
    digest = hashlib.md5(usedforsecurity=False)
    digest.update(str(folder_path).encode("utf-8"))
    digest.update(salt.encode("utf-8"))
    return digest.hexdigest()


def _build_plain_text_replacements(rules: tuple[PathRule, ...]) -> list[tuple[re.Pattern[str], str, str]]:
    """构造按路径边界匹配的文本替换正则（避免 /PythonProjects 误匹配 /PythonProjects2）。"""
    patterns: list[tuple[re.Pattern[str], str, str]] = []
    seen: set[str] = set()
    for rule in rules:
        candidates: list[tuple[str, str]] = [(rule.old_abs, rule.new_abs)]
        if rule.old_tilde and rule.new_tilde:
            candidates.append((rule.old_tilde, rule.new_tilde))
        encoded_old = quote(rule.old_abs, safe="/")
        encoded_new = quote(rule.new_abs, safe="/")
        if encoded_old != rule.old_abs:
            candidates.append((encoded_old, encoded_new))
        for old_str, new_str in candidates:
            if old_str in seen:
                continue
            seen.add(old_str)
            # 左侧不能紧邻单词字符（允许引号、空白、file://、冒号等），右侧必须是路径分隔符或非路径边界。
            regex = re.compile(rf"(?<![\w~.-]){re.escape(old_str)}(?=/|$|[^A-Za-z0-9_.-])")
            patterns.append((regex, old_str, new_str))
    return patterns


def rewrite_plain_text(
    content: str,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...] = (),
) -> tuple[str, list[ChangeRecord]]:
    """先按字面规则精确替换，再按路径边界批量替换旧路径前缀，返回新文本与变更记录。"""
    updated = content
    changes: list[ChangeRecord] = []
    for old, new in literals:
        count = updated.count(old)
        if count:
            updated = updated.replace(old, new)
            changes.append(ChangeRecord(old=f"{old} (×{count})", new=new))
    patterns = _build_plain_text_replacements(rules)
    # 先用 C 层子串包含快速预筛，未命中任何规则前缀时跳过正则扫描以加速大目录扫描。
    if not any(old_str in updated for _, old_str, _ in patterns):
        return updated, changes
    for pattern, old_str, new_str in patterns:
        if old_str not in updated:
            continue
        updated, count = pattern.subn(new_str, updated)
        if count:
            changes.append(ChangeRecord(old=f"{old_str} (×{count})", new=new_str))
    return updated, changes


def encode_claude_project_prefix(abs_path: str) -> str:
    """将绝对路径编码为 Claude Code ~/.claude/projects/ 使用的目录名前缀。"""
    return re.sub(r"[/.\\_]", "-", abs_path)


def rewrite_claude_dir_name(dir_name: str, rules: tuple[PathRule, ...]) -> str:
    """按规则替换 Claude Code 项目目录名中的编码路径前缀。"""
    for rule in rules:
        old_enc = encode_claude_project_prefix(rule.old_abs)
        new_enc = encode_claude_project_prefix(rule.new_abs)
        if dir_name == old_enc:
            return new_enc
        if dir_name.startswith(f"{old_enc}-"):
            return f"{new_enc}{dir_name[len(old_enc) :]}"
    return dir_name
