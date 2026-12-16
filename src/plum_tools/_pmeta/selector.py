"""基于 prompt_toolkit 的 worktree 集模糊匹配与交互式选择器。"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.styles import Style

from plum_tools._pmeta.config import WorktreeSet
from plum_tools.utils.printer import AnsiStyle, emit, paint

MAX_VISIBLE_ITEMS = 12


def _find_subsequence_positions(token: str, lowered: str) -> list[int] | None:
    """在目标串中查找子序列的字符索引列表，未命中返回 None。"""
    cursor = 0
    positions: list[int] = []
    for ch in token:
        found = lowered.find(ch, cursor)
        if found == -1:
            return None
        positions.append(found)
        cursor = found + 1
    return positions


def _score_token(token: str, target: str) -> int | None:
    """对单个小写查询词与目标文本计算匹配分数，越小表示相关度越高。

    1-2 个字符使用连续子串匹配以避免短词误命中；3 个及以上字符额外支持子序列模糊匹配。
    """
    if not token or token == target:
        return 0
    if not target:
        return None
    if target.startswith(token):
        return 10 + (len(target) - len(token))
    pos = target.find(token)
    if pos != -1:
        return 30 + pos
    positions = _find_subsequence_positions(token, target) if len(token) >= 3 else None
    if positions is None:
        return None
    span = positions[-1] - positions[0] + 1
    return 100 + positions[0] + (span - len(token))


def fuzzy_score(query: str, text: str) -> int | None:
    """对空白分词后的多词查询计算模糊匹配总分，任一词不命中则返回 None。"""
    tokens = [part for part in query.lower().split() if part]
    if not tokens:
        return 0
    lowered = text.lower()
    total = 0
    for token in tokens:
        score = _score_token(token, lowered)
        if score is None:
            return None
        total += score
    return total


def find_match_positions(query: str, text: str) -> set[int]:
    """返回查询词在展示文本中命中的字符索引集合，用于实时高亮。"""
    tokens = [part for part in query.lower().split() if part]
    if not tokens or not text:
        return set()
    lowered = text.lower()
    highlighted: set[int] = set()
    for token in tokens:
        pos = lowered.find(token)
        if pos != -1:
            highlighted.update(range(pos, pos + len(token)))
        elif len(token) >= 3:
            subseq = _find_subsequence_positions(token, lowered)
            if subseq is not None:
                highlighted.update(subseq)
    return highlighted


def score_worktree_set(query: str, item: WorktreeSet) -> int | None:
    """在集名、分支名、仓库别名上逐词评分，优先命中名称与分支，避免跨字段拼接产生误匹配。"""
    tokens = [part for part in query.lower().split() if part]
    if not tokens:
        return 0

    fields: list[tuple[str, int]] = [(item.name, 0)]
    fields.extend((branch, 5) for branch in item.branches)
    fields.extend((alias, 15) for alias in item.repo_aliases)

    total = 0
    for token in tokens:
        best: int | None = None
        for field_text, penalty in fields:
            raw = _score_token(token, field_text.lower())
            if raw is not None:
                weighted = raw + penalty
                if best is None or weighted < best:
                    best = weighted
        if best is None:
            return None
        total += best
    return total


def filter_worktree_sets(
    items: Sequence[WorktreeSet],
    query: str,
    *,
    current_name: str | None = None,
) -> list[WorktreeSet]:
    """按模糊查询过滤并排序 worktree 集列表。"""
    stripped = query.strip()
    if not stripped:
        return sorted(
            items,
            key=lambda item: (0 if item.name == current_name else 1, item.name.lower()),
        )

    scored: list[tuple[int, int, str, WorktreeSet]] = []
    for item in items:
        score = score_worktree_set(stripped, item)
        if score is not None:
            is_current_rank = 0 if item.name == current_name else 1
            scored.append((score, is_current_rank, item.name.lower(), item))
    scored.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return [entry[3] for entry in scored]


def format_worktree_label(item: WorktreeSet, *, is_current: bool = False) -> str:
    """格式化单条 worktree 集展示文本。"""
    marker = "*" if is_current else " "
    branches = ", ".join(item.branches) if item.branches else "-"
    repos = ", ".join(item.repo_aliases) if item.repo_aliases else "-"
    dirty_suffix = " (dirty)" if item.has_dirty else ""
    return f"{marker} {item.name}  [{branches}]  {repos}{dirty_suffix}"


class _SelectorState:  # pylint: disable=too-many-instance-attributes
    """维护交互选择器的过滤结果、光标位置、滚动窗口与多选勾选状态。"""

    def __init__(
        self,
        items: Sequence[WorktreeSet],
        *,
        initial_query: str = "",
        current_name: str | None = None,
        max_visible: int = MAX_VISIBLE_ITEMS,
        multi: bool = False,
    ) -> None:
        self.all_items = tuple(items)
        self.current_name = current_name
        self.max_visible = max(1, max_visible)
        self.multi = multi
        self.query = initial_query
        self.filtered: list[WorktreeSet] = []
        self.selected_index = 0
        self.scroll_offset = 0
        self.checked_names: set[str] = set()
        self.hint_message = ""
        self.set_query(initial_query)

    def set_query(self, query: str) -> None:
        """更新搜索词并重新计算过滤列表。"""
        self.query = query
        self.filtered = filter_worktree_sets(
            self.all_items,
            query,
            current_name=self.current_name,
        )
        self.selected_index = 0
        self.scroll_offset = 0
        self.hint_message = ""

    def move(self, delta: int) -> None:
        """上下移动选中项，支持首尾循环并自动调整滚动偏移。"""
        count = len(self.filtered)
        if count == 0:
            self.selected_index = 0
            self.scroll_offset = 0
            return
        self.selected_index = (self.selected_index + delta) % count
        if self.selected_index < self.scroll_offset:
            self.scroll_offset = self.selected_index
        elif self.selected_index >= self.scroll_offset + self.max_visible:
            self.scroll_offset = self.selected_index - self.max_visible + 1

    def toggle_current(self) -> None:
        """切换当前高亮项的勾选状态。"""
        item = self.selected
        if item is None:
            return
        if item.name in self.checked_names:
            self.checked_names.remove(item.name)
        else:
            self.checked_names.add(item.name)
        self.hint_message = ""

    def toggle_all_filtered(self) -> None:
        """对当前过滤结果执行全选或全部取消勾选。"""
        if not self.filtered:
            return
        filtered_names = {item.name for item in self.filtered}
        if filtered_names.issubset(self.checked_names):
            self.checked_names.difference_update(filtered_names)
        else:
            self.checked_names.update(filtered_names)
        self.hint_message = ""

    def checked_items(self) -> list[WorktreeSet]:
        """按原始顺序返回已勾选的 worktree 集。"""
        return [item for item in self.all_items if item.name in self.checked_names]

    @property
    def selected(self) -> WorktreeSet | None:
        """返回当前高亮的 worktree 集。"""
        if not self.filtered:
            return None
        return self.filtered[self.selected_index]

    def visible_slice(self) -> tuple[int, list[WorktreeSet]]:
        """返回当前视口起始索引及可见条目切片。"""
        end = self.scroll_offset + self.max_visible
        return self.scroll_offset, self.filtered[self.scroll_offset : end]


def _append_highlighted_line(
    fragments: StyleAndTextTuples,
    prefix: str,
    label: str,
    positions: set[int],
    base_style: str,
    match_style: str,
) -> None:
    fragments.append((base_style, prefix))
    if not positions:
        fragments.append((base_style, label))
        return
    chunk: list[str] = []
    chunk_hit = 0 in positions
    for idx, ch in enumerate(label):
        is_hit = idx in positions
        if is_hit != chunk_hit:
            fragments.append((match_style if chunk_hit else base_style, "".join(chunk)))
            chunk = [ch]
            chunk_hit = is_hit
        else:
            chunk.append(ch)
    if chunk:
        fragments.append((match_style if chunk_hit else base_style, "".join(chunk)))


def _render_selector_list(state: _SelectorState) -> StyleAndTextTuples:
    if not state.filtered:
        return [("class:empty", "  （无匹配的 worktree 集）")]
    start, visible = state.visible_slice()
    fragments: StyleAndTextTuples = []
    for offset, item in enumerate(visible):
        is_selected = (start + offset) == state.selected_index
        is_current = item.name == state.current_name
        prefix = "❯ " if is_selected else "  "
        if state.multi:
            prefix += "[x] " if item.name in state.checked_names else "[ ] "
        label = format_worktree_label(item, is_current=is_current)
        base_style = "class:selected" if is_selected else ("class:current" if is_current else "class:item")
        match_style = "class:selected-match" if is_selected else "class:match"
        _append_highlighted_line(
            fragments,
            prefix,
            label,
            find_match_positions(state.query, label),
            base_style,
            match_style,
        )
        if offset < len(visible) - 1:
            fragments.append(("", "\n"))
    return fragments


def _render_selector_status(state: _SelectorState) -> StyleAndTextTuples:
    if state.hint_message:
        return [("class:empty", state.hint_message)]
    if state.multi:
        return [
            (
                "class:status",
                f"已勾选 {len(state.checked_names)} 项 · ↑/↓ 移动 · Tab 勾选 · Ctrl+A 全选 · "
                f"Enter 确认 · Esc/Ctrl+C 取消 ({len(state.filtered)}/{len(state.all_items)})",
            )
        ]
    return [
        (
            "class:status",
            f"↑/↓ 选择 · 输入关键字实时过滤 · Enter 确认 · Esc/Ctrl+C 取消 ({len(state.filtered)}/{len(state.all_items)})",
        )
    ]


def _add_multi_key_bindings(kb: KeyBindings, state: _SelectorState) -> None:
    @kb.add("tab")  # noqa
    def _toggle_item(event: KeyPressEvent) -> None:
        state.toggle_current()
        event.app.invalidate()

    @kb.add("c-a")  # noqa
    def _toggle_all(event: KeyPressEvent) -> None:
        state.toggle_all_filtered()
        event.app.invalidate()


def _handle_accept(state: _SelectorState, event: KeyPressEvent) -> None:
    if state.multi:
        chosen = state.checked_items()
        if not chosen:
            state.hint_message = "请先按 Tab 勾选至少一个 worktree 集（或按 Esc 取消）"
            event.app.invalidate()
            return
        event.app.exit(result=chosen)
        return
    if state.selected is not None:
        event.app.exit(result=[state.selected])


def _build_selector_key_bindings(state: _SelectorState, search_buffer: Buffer) -> KeyBindings:
    kb = KeyBindings()

    @kb.add("up")  # noqa
    @kb.add("c-p")
    def _move_up(event: KeyPressEvent) -> None:
        state.move(-1)
        event.app.invalidate()

    @kb.add("down")  # noqa
    @kb.add("c-n")
    def _move_down(event: KeyPressEvent) -> None:
        state.move(1)
        event.app.invalidate()

    if state.multi:
        _add_multi_key_bindings(kb, state)

    @kb.add("enter")  # noqa
    def _accept(event: KeyPressEvent) -> None:
        _handle_accept(state, event)

    @kb.add("escape")  # noqa
    @kb.add("c-c")
    def _cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    @kb.add("c-u")  # noqa
    def _clear_input(event: KeyPressEvent) -> None:
        search_buffer.text = ""
        event.app.invalidate()

    return kb


def _run_selector_app(state: _SelectorState, *, prompt_text: str) -> list[WorktreeSet] | None:
    app_ref: list[Application[list[WorktreeSet] | None]] = []

    def on_text_changed(buf: Buffer) -> None:
        state.set_query(buf.text)
        if app_ref:
            app_ref[0].invalidate()

    search_buffer = Buffer(on_text_changed=on_text_changed)
    if state.query:
        search_buffer.text = state.query
        search_buffer.cursor_position = len(state.query)  # noqa

    layout = Layout(
        HSplit(
            [
                Window(
                    content=BufferControl(
                        buffer=search_buffer,
                        input_processors=[BeforeInput(prompt_text, style="class:prompt")],
                    ),
                    height=1,
                ),
                Window(
                    content=FormattedTextControl(lambda: _render_selector_list(state)),
                    height=Dimension(min=1, max=MAX_VISIBLE_ITEMS),
                ),
                Window(
                    content=FormattedTextControl(lambda: _render_selector_status(state)),
                    height=1,
                ),
            ]
        )
    )

    style = Style.from_dict(
        {
            "prompt": "bold ansicyan",
            "selected": "reverse bold",
            "selected-match": "reverse bold ansiyellow",
            "current": "ansigreen",
            "match": "bold ansiyellow",
            "item": "",
            "empty": "ansiyellow",
            "status": "ansibrightblack",
        }
    )

    app: Application[list[WorktreeSet] | None] = Application(
        layout=layout,
        key_bindings=_build_selector_key_bindings(state, search_buffer),
        style=style,
        full_screen=False,
        erase_when_done=True,
    )
    app.ttimeoutlen = 0.05  # noqa
    app.timeoutlen = 0.05  # noqa
    app_ref.append(app)
    return app.run()


def select_worktree_set(
    items: Sequence[WorktreeSet],
    *,
    initial_query: str = "",
    current_name: str | None = None,
) -> WorktreeSet | None:
    """启动 prompt_toolkit 单选交互选择器，支持上下键与实时模糊搜索。"""
    state = _SelectorState(items, initial_query=initial_query, current_name=current_name, multi=False)
    result = _run_selector_app(state, prompt_text="搜索 worktree > ")
    return result[0] if result else None


def select_worktree_sets(
    items: Sequence[WorktreeSet],
    *,
    initial_query: str = "",
    current_name: str | None = None,
) -> list[WorktreeSet] | None:
    """启动 prompt_toolkit 多选交互选择器，支持模糊搜索、Tab 勾选与 Ctrl+A 全选。"""
    state = _SelectorState(items, initial_query=initial_query, current_name=current_name, multi=True)
    return _run_selector_app(state, prompt_text="选择要删除的 worktree > ")


def confirm_open_workspace(editor: str) -> bool:
    """在交互模式下询问是否立即用编辑器打开 workspace，默认不打开。"""
    try:
        answer = input(f"是否使用 {editor} 打开? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        emit("", file=sys.stderr)
        return False
    return answer in {"y", "yes"}


def confirm_remove_worktrees(
    names: Sequence[str],
    *,
    dirty_names: Sequence[str] = (),
    force: bool = False,
) -> bool:
    """在批量删除 worktree 集前进行二次确认，默认不删除。"""
    emit(paint(f"即将删除 {len(names)} 个 worktree 集:", AnsiStyle.TITLE))
    dirty_set = set(dirty_names)
    for name in names:
        suffix = paint(" (dirty)", AnsiStyle.WARN) if name in dirty_set else ""
        emit(f"  - {paint(name, AnsiStyle.PATH)}{suffix}")
    if dirty_names and not force:
        emit(
            paint(
                "提示: 含未提交修改 (dirty) 的 worktree 集默认会被 meta 拒绝删除，如需强制删除请加 --force。",
                AnsiStyle.WARN,
            )
        )
    try:
        answer = input(f"确认删除以上 {len(names)} 个 worktree 集? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        emit("", file=sys.stderr)
        return False
    return answer in {"y", "yes"}
