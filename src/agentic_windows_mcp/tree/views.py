from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agentic_windows_mcp.tree.text import clean_label_text


_ACTION_MAP: dict[str, str] = {
    "edit": "fill",
    "check box": "toggle",
    "checkbox": "toggle",
    "combo box": "select",
    "combobox": "select",
    "slider": "slide",
    "radio button": "select",
    "document": "scroll",
}


# Context metadata (#43 item 3): help/ancestor/dialog strings are rendered
# inline on every element line, so they are whitespace-normalized and
# truncated to keep snapshot output size sane on dense windows.
CONTEXT_TEXT_LIMIT = 80


def truncate_context_text(value: Any, limit: int = CONTEXT_TEXT_LIMIT) -> str:
    """Normalize a context string for inline snapshot rendering."""
    if value is None:
        return ""
    text = " ".join(clean_label_text(value).replace('"', "'").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def apply_context_metadata(
    metadata: dict[str, Any],
    *,
    top_layer: bool = False,
    ancestor: str | None = None,
    dialog: str | None = None,
    help_text: str | None = None,
) -> dict[str, Any]:
    """Attach layer/ancestor/dialog/help context to a node's metadata.

    Only present values are recorded, so absence stays absence (tests and
    consumers distinguish "no dialog" from an empty dialog title).  The
    legacy ``help_text`` key is kept alongside ``help`` for existing
    consumers; both carry the truncated form.
    """
    if top_layer:
        metadata["layer"] = "top"
    ancestor_text = truncate_context_text(ancestor)
    if ancestor_text:
        metadata["ancestor"] = ancestor_text
    dialog_text = truncate_context_text(dialog)
    if dialog_text:
        metadata["dialog"] = dialog_text
    help_value = truncate_context_text(help_text)
    if help_value:
        metadata["help"] = help_value
        metadata["help_text"] = help_value
    return metadata


def _context_meta_parts(metadata: dict[str, Any]) -> list[str]:
    parts = []
    if metadata.get("layer") == "top":
        parts.append("top-layer")
    dialog = truncate_context_text(metadata.get("dialog"))
    if dialog:
        parts.append(f'dialog:"{dialog}"')
    ancestor = truncate_context_text(metadata.get("ancestor"))
    if ancestor:
        parts.append(f'ancestor:"{ancestor}"')
    help_text = truncate_context_text(metadata.get("help") or metadata.get("help_text"))
    if help_text:
        parts.append(f'help:"{help_text}"')
    return parts


def order_top_layer_first(nodes: list) -> list:
    """Stable-partition top-layer nodes first within each window group.

    Menu/popover/sheet/dialog elements are what the user is interacting
    with right now, so they lead their window's list (#43 item 3).
    Window groups keep first-appearance order and relative order inside
    each layer is unchanged, so identity fields ride along untouched and
    refs minted from the ordered list resolve exactly as before.
    """
    windows: dict[str, list] = {}
    for node in nodes:
        windows.setdefault(node.window_name, []).append(node)
    ordered: list = []
    for window_nodes in windows.values():
        ordered.extend(
            node for node in window_nodes if node.metadata.get("layer") == "top"
        )
        ordered.extend(
            node for node in window_nodes if node.metadata.get("layer") != "top"
        )
    return ordered


def _action_for(control_type: str) -> str:
    return _ACTION_MAP.get(control_type.lower(), "click")


def _node_meta_str(metadata: dict[str, Any]) -> str:
    parts = _context_meta_parts(metadata)
    if metadata.get("has_focused"):
        parts.append("focused")
    if metadata.get("is_password"):
        parts.append("password")
    value = metadata.get("value")
    # Compare against None rather than testing truthiness: a slider sitting at its
    # minimum reports value 0.0, which is falsy, so a plain `if value` silently hides
    # the value of every zeroed volume/brightness/zoom control.
    # Secure fields (#15): a password node's value is never rendered, even if
    # some producer put one in metadata anyway (defense in depth — the capture
    # side already withholds it).
    if value is not None and value not in ("", "(empty)") and not metadata.get("is_password"):
        rendered = clean_label_text(value) if isinstance(value, str) else value
        parts.append(f'value:"{rendered}"')
    # Range bounds are meaningless for most controls but essential for a slider -- without
    # them an agent knows the current value yet has no idea how far it can be moved.
    minimum, maximum = metadata.get("min"), metadata.get("max")
    if minimum is not None and maximum is not None:
        parts.append(f"range:{minimum}-{maximum}")
    toggle = metadata.get("toggle_state")
    if toggle:
        parts.append(f"toggle:{toggle}")
    state = metadata.get("expand_collapse_state")
    if state:
        parts.append(f"state:{state}")
    shortcut = metadata.get("shortcut")
    if shortcut:
        parts.append(f"shortcut:{shortcut}")
    if not parts:
        return ""
    return "  " + "  ".join(f"[{p}]" for p in parts)


def _scroll_meta_str(metadata: dict[str, Any]) -> str:
    parts = _context_meta_parts(metadata)
    if metadata.get("has_focused"):
        parts.append("focused")
    if metadata.get("vertical_scrollable"):
        pct = metadata.get("vertical_scroll_percent", 0)
        parts.append(f"v:{pct}%")
    if metadata.get("horizontal_scrollable"):
        pct = metadata.get("horizontal_scroll_percent", 0)
        parts.append(f"h:{pct}%")
    if not parts:
        return ""
    return "  " + "  ".join(f"[{p}]" for p in parts)


def _render_tree(nodes: list, meta_fn, ref_prefix: str = "@e", index_offset: int = 0) -> str:
    windows: dict[str, list] = {}
    for idx, node in enumerate(nodes):
        windows.setdefault(node.window_name, []).append((idx + index_offset, node))

    lines = []
    for window_name, window_nodes in windows.items():
        lines.append(f'window "{window_name}"')
        for i, (idx, node) in enumerate(window_nodes):
            connector = "└──" if i == len(window_nodes) - 1 else "├──"
            coords = node.center.to_string()
            ctrl = node.control_type.lower()
            name = node.name
            action = _action_for(ctrl)
            meta = meta_fn(node.metadata)
            lines.append(f'{connector} {ref_prefix}{idx} {coords} {ctrl} "{name}"  [action: {action}]{meta}')
        lines.append("")
    return "\n".join(lines).rstrip()


def _render_interactive_page(nodes: list, start_index: int) -> str:
    """Render one page of the flat interactive list with global indices.

    The index is the element's position in ``TreeState.interactive_nodes`` —
    the same numbering the label-based tools (Click/Type ``label=``) resolve —
    so a caller paging through a dense window can act on what it sees.
    """
    windows: dict[str, list] = {}
    for idx, node in enumerate(nodes, start=start_index):
        windows.setdefault(node.window_name, []).append((idx, node))

    lines = []
    for window_name, items in windows.items():
        lines.append(f'window "{window_name}"')
        for j, (idx, node) in enumerate(items):
            connector = "└──" if j == len(items) - 1 else "├──"
            coords = node.center.to_string()
            ctrl = node.control_type.lower()
            action = _action_for(ctrl)
            meta = _node_meta_str(node.metadata)
            lines.append(f'{connector} @e{idx} {coords} {ctrl} "{node.name}"  [action: {action}]{meta}')
        lines.append("")
    return "\n".join(lines).rstrip()


def _truncation_note(element_limit: int) -> str:
    return (
        f"... [truncated: reached the {element_limit}-element capture limit — "
        "some elements were not visited. Narrow the view (filter by window, scroll to "
        "the area of interest, use_dom=True for a browser page) or raise "
        "AGENTIC_WINDOWS_MCP_MAX_TREE_ELEMENTS for a complete tree.]"
    )


_CLEANED_METADATA_KEYS = ("help", "help_text", "ancestor", "dialog", "value", "shortcut")


def _clean_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(metadata or {})
    for key in _CLEANED_METADATA_KEYS:
        value = cleaned.get(key)
        if isinstance(value, str):
            cleaned[key] = clean_label_text(value)
    return cleaned


# ---------------------------------------------------------------------------
# Semantic tree — full parent-child hierarchy (Option B)
# ---------------------------------------------------------------------------

@dataclass
class SemanticNode:
    """A node in the semantic UI tree.

    element_type is one of:
      'desktop'     — synthetic root
      'window'      — top-level window
      'structural'  — named container (toolbar, group, pane, …)
      'interactive' — actionable element with (x,y) coords
      'scrollable'  — scrollable region with (x,y) coords
    """
    control_type: str
    element_type: str
    name: str = ""
    window_name: str = ""
    center: Optional["Center"] = None
    bounding_box: Optional["BoundingBox"] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    children: list["SemanticNode"] = field(default_factory=list)

    def add_child(self, child: "SemanticNode") -> None:
        self.children.append(child)

    def __post_init__(self) -> None:
        # Snapshot text is cleaned at construction (#43 item 4) so no
        # producer can smuggle format-character disguises into a label,
        # window title, or context metadata.
        self.name = clean_label_text(self.name)
        self.window_name = clean_label_text(self.window_name)
        self.metadata = _clean_metadata(self.metadata)


def _format_semantic_node(node: SemanticNode) -> str:
    ctrl = node.control_type.lower()
    name = node.name
    if node.element_type == "window":
        return f'window "{name}"'
    if node.element_type == "structural":
        return f'{ctrl} "{name}"'
    if node.element_type in ("interactive", "scrollable"):
        coords = node.center.to_string() if node.center else "(?)"
        action = _action_for(ctrl)
        meta = _node_meta_str(node.metadata) if node.element_type == "interactive" else _scroll_meta_str(node.metadata)
        return f'{coords} {ctrl} "{name}"  [action: {action}]{meta}'
    return f'{ctrl} "{name}"'


def _render_semantic_node(node: SemanticNode, lines: list[str], prefix: str, is_last: bool) -> None:
    if node.element_type == "desktop":
        lines.append("desktop")
    else:
        connector = "└── " if is_last else "├── "
        line = f"{prefix}{connector}{_format_semantic_node(node)}"
        # Partial-observation marker (#18): the capture budget cut this
        # node's children, so an empty/short child list here means
        # "children not shown", never "no children".
        if node.metadata.get("truncated"):
            total = node.metadata.get("children_count")
            line += (
                f"  [truncated — {total} children, not all shown]"
                if total is not None
                else "  [truncated — children not all shown]"
            )
        lines.append(line)

    if not node.children:
        return

    extension = "    " if is_last else "│   "
    new_prefix = prefix + extension
    for i, child in enumerate(node.children):
        _render_semantic_node(child, lines, new_prefix, i == len(node.children) - 1)


def _prune_structural(node: SemanticNode) -> bool:
    """Remove structural nodes that ended up with no children. Returns True = keep."""
    node.children = [c for c in node.children if _prune_structural(c)]
    if node.element_type == "structural" and not node.children:
        # A budget-cut container (#18) stays even with no shown children:
        # removing it would hide the fact that children exist unseen.
        return bool(node.metadata.get("truncated"))
    return True


def _reverse_children_order(node: SemanticNode) -> None:
    """Fix child ordering: tree_traversal visits reversed(children) so we reverse back."""
    node.children.reverse()
    for child in node.children:
        _reverse_children_order(child)


@dataclass
class TreeState:
    status: bool = True
    root_node: "TreeElementNode | None" = None
    dom_node: "ScrollElementNode | None" = None
    interactive_nodes: list["TreeElementNode"] = field(default_factory=list)
    scrollable_nodes: list["ScrollElementNode"] = field(default_factory=list)
    dom_informative_nodes: list["TextElementNode"] = field(default_factory=list)
    capture_sec: float = 0.0
    semantic_tree_root: "SemanticNode | None" = None
    truncated: bool = False
    element_limit: int = 0

    def is_complete(self) -> bool:
        """True when this capture saw everything it set out to see (#18):
        no window failed and the element budget never cut the walk."""
        return bool(self.status) and not self.truncated

    def semantic_tree_to_string(self) -> str:
        if not self.semantic_tree_root:
            return "No elements"
        lines: list[str] = []
        _render_semantic_node(self.semantic_tree_root, lines, "", is_last=True)
        text = "\n".join(lines)
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text

    def interactive_elements_to_string(self) -> str:
        if not self.interactive_nodes:
            return "No interactive elements"
        text = _render_tree(self.interactive_nodes, _node_meta_str)
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text

    def interactive_page_to_string(self, offset: int, limit: int) -> str:
        """Render interactive elements ``[offset, offset+limit)`` with indices."""
        page = self.interactive_nodes[offset:offset + limit]
        if not page:
            return "No interactive elements in this page range."
        return _render_interactive_page(page, offset)

    def scrollable_elements_to_string(self) -> str:
        if not self.scrollable_nodes:
            return "No scrollable elements"
        # Scrollable refs share the label space of the interactive list: the
        # first scrollable element's label is len(interactive_nodes).
        text = _render_tree(
            self.scrollable_nodes,
            _scroll_meta_str,
            ref_prefix="@s",
            index_offset=len(self.interactive_nodes),
        )
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text


@dataclass
class BoundingBox:
    left: int
    top: int
    right: int
    bottom: int
    width: int
    height: int

    @classmethod
    def from_bounding_rectangle(cls, bounding_rectangle: Any) -> "BoundingBox":
        return cls(
            left=bounding_rectangle.left,
            top=bounding_rectangle.top,
            right=bounding_rectangle.right,
            bottom=bounding_rectangle.bottom,
            width=bounding_rectangle.width(),
            height=bounding_rectangle.height(),
        )

    def get_center(self) -> "Center":
        return Center(x=self.left + self.width // 2, y=self.top + self.height // 2)

    def xywh_to_string(self):
        return f"({self.left},{self.top},{self.width},{self.height})"

    def xyxy_to_string(self):
        x1, y1, x2, y2 = self.convert_xywh_to_xyxy()
        return f"({x1},{y1},{x2},{y2})"

    def convert_xywh_to_xyxy(self) -> tuple[int, int, int, int]:
        x1, y1 = self.left, self.top
        x2, y2 = self.left + self.width, self.top + self.height
        return x1, y1, x2, y2


@dataclass
class Center:
    x: int
    y: int

    def to_string(self) -> str:
        return f"({self.x},{self.y})"


@dataclass
class TreeElementNode:
    bounding_box: BoundingBox
    center: Center
    name: str = ""
    control_type: str = ""
    window_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    # UIA identity captured during traversal (issue #3): lets the ref-based
    # tools (Invoke/SetValue/Toggle) re-acquire this exact element later and
    # detect when it is gone. None for nodes without a UIA element behind
    # them (extracted words, IA2/MSAA nodes).
    runtime_id: Optional[tuple] = None
    window_handle: int = 0

    def __post_init__(self) -> None:
        self.name = clean_label_text(self.name)
        self.window_name = clean_label_text(self.window_name)
        self.metadata = _clean_metadata(self.metadata)

    def update_from_node(self, node: "TreeElementNode"):
        self.name = node.name
        self.control_type = node.control_type
        self.window_name = node.window_name
        self.bounding_box = node.bounding_box
        self.center = node.center
        self.metadata = node.metadata
        self.runtime_id = node.runtime_id
        self.window_handle = node.window_handle


@dataclass
class ScrollElementNode:
    name: str
    control_type: str
    window_name: str
    bounding_box: BoundingBox
    center: Center
    metadata: dict[str, Any] = field(default_factory=dict)
    runtime_id: Optional[tuple] = None
    window_handle: int = 0

    def __post_init__(self) -> None:
        self.name = clean_label_text(self.name)
        self.window_name = clean_label_text(self.window_name)
        self.metadata = _clean_metadata(self.metadata)


@dataclass
class TextElementNode:
    text: str

    def __post_init__(self) -> None:
        self.text = clean_label_text(self.text)


ElementNode = TreeElementNode | ScrollElementNode | TextElementNode
