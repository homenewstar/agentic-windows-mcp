"""Issue #43 item 3 — snapshot layer ordering + dialog/ancestor/help context."""

from unittest.mock import MagicMock

from agentic_windows_mcp.desktop import service as desktop_service
from agentic_windows_mcp.desktop.service import Desktop
from agentic_windows_mcp.tree.service import Tree
from agentic_windows_mcp.tree.views import (
    BoundingBox,
    TreeElementNode,
    TreeState,
    apply_context_metadata,
    order_top_layer_first,
    truncate_context_text,
)
from agentic_windows_mcp.uia import PatternId, PropertyId, Rect


def _node(name, runtime_id, metadata=None, window_name="App"):
    box = BoundingBox(left=0, top=0, right=10, bottom=10, width=10, height=10)
    return TreeElementNode(
        bounding_box=box,
        center=box.get_center(),
        name=name,
        control_type="Button",
        window_name=window_name,
        metadata=dict(metadata or {}),
        runtime_id=runtime_id,
        window_handle=4242,
    )


def test_top_layer_first_within_window_groups():
    regular_save = _node("Save", (1,))
    dialog_save = _node(
        "Save", (2,), {"layer": "top", "dialog": "Confirm delete"}
    )
    other_window = _node("Save", (3,), window_name="Other")
    other_top = _node("OK", (4,), {"layer": "top"}, window_name="Other")
    ordered = order_top_layer_first(
        [regular_save, dialog_save, other_window, other_top]
    )
    # Window groups keep first-appearance order; top layer leads each group;
    # identity fields ride along untouched.
    assert [node.runtime_id for node in ordered] == [(2,), (1,), (4,), (3,)]
    rendered = TreeState(interactive_nodes=ordered).interactive_elements_to_string()
    assert '@e0' in rendered
    assert '[top-layer]' in rendered
    assert '[dialog:"Confirm delete"]' in rendered


def test_context_metadata_present_absent_and_truncated():
    metadata = apply_context_metadata(
        {},
        top_layer=True,
        ancestor="  Tools   group ",
        dialog="D" * 200,
        help_text="H" * 200,
    )
    assert metadata["layer"] == "top"
    assert metadata["ancestor"] == "Tools group"
    assert len(metadata["dialog"]) <= 80
    assert len(metadata["help"]) <= 80
    assert metadata["help_text"] == metadata["help"]
    assert truncate_context_text(None) == ""
    absent = apply_context_metadata({})
    assert absent == {}
    rendered = TreeState(
        interactive_nodes=[_node("Save", (1,), metadata), _node("Open", (2,))]
    ).interactive_elements_to_string()
    assert '[ancestor:"Tools group"]' in rendered
    assert '[help:"' in rendered
    # The absent-context node renders without context markers.
    open_line = next(line for line in rendered.splitlines() if '"Open"' in line)
    assert "top-layer" not in open_line
    assert "dialog:" not in open_line


class _FakePattern:
    def __init__(self):
        self.calls = []

    def Invoke(self):
        self.calls.append("Invoke")
        return True


class _FakeControl:
    def __init__(self, name, runtime_id, children=(), patterns=None):
        self.Name = name
        self._rid = list(runtime_id)
        self._children = list(children)
        self._patterns = patterns or {}

    def GetRuntimeId(self):
        return list(self._rid)

    def GetChildren(self):
        return list(self._children)

    def GetPattern(self, pattern_id):
        return self._patterns.get(pattern_id)


def test_refs_resolve_to_top_layer_identity_after_ordering(monkeypatch):
    regular_pattern = _FakePattern()
    dialog_pattern = _FakePattern()
    root = _FakeControl(
        "App",
        (0,),
        children=[
            _FakeControl(
                "Save", (1,), patterns={PatternId.InvokePattern: regular_pattern}
            ),
            _FakeControl(
                "Save", (2,), patterns={PatternId.InvokePattern: dialog_pattern}
            ),
        ],
    )
    ordered = order_top_layer_first(
        [
            _node("Save", (1,)),
            _node("Save", (2,), {"layer": "top", "dialog": "Confirm"}),
        ]
    )
    desktop = Desktop.__new__(Desktop)
    desktop._refs_generation = 0
    desktop._element_refs = {}
    generation = desktop.register_element_refs(
        TreeState(interactive_nodes=ordered)
    )
    monkeypatch.setattr(desktop_service.uia, "ControlFromHandle", lambda handle: root)
    ref = desktop.invoke_element(0, snapshot=generation)
    assert ref.runtime_id == (2,)
    assert dialog_pattern.calls == ["Invoke"]
    assert regular_pattern.calls == []


def _fake_control(control_type, name, localized, runtime_id, *, role=43,
                  help_text="", is_dialog=False):
    control = MagicMock()
    control.CachedIsOffscreen = False
    control.CachedControlTypeName = control_type
    control.CachedIsControlElement = True
    control.CachedBoundingRectangle = Rect(0, 0, 100, 50)
    control.CachedIsEnabled = True
    control.CachedIsKeyboardFocusable = True
    control.CachedHasKeyboardFocus = False
    control.CachedName = name
    control.CachedClassName = ""
    control.CachedAutomationId = ""
    control.CachedLocalizedControlType = localized
    control.CachedAcceleratorKey = ""
    control.CachedHelpText = help_text
    control.GetCachedPattern.return_value = None

    def get_cached_property(property_id):
        if property_id == PropertyId.RuntimeIdProperty:
            return list(runtime_id)
        if property_id == PropertyId.IsDialogProperty:
            return is_dialog
        if property_id == PropertyId.WindowIsModalProperty:
            return False
        return role

    control.GetCachedPropertyValue.side_effect = get_cached_property
    return control


def test_traversal_marks_dialog_and_menu_context(monkeypatch):
    regular_save = _fake_control("ButtonControl", "Save", "button", (1,))
    dialog_group = _fake_control(
        "GroupControl", "Confirm delete", "group", (2,), is_dialog=True
    )
    dialog_save = _fake_control(
        "ButtonControl", "Save", "button", (3,), help_text="Deletes the file " * 20
    )
    menu = _fake_control("MenuControl", "File menu", "menu", (4,))
    menu_open = _fake_control(
        "MenuItemControl", "Open", "menu item", (5,), role=44
    )
    menu_bar = _fake_control("MenuBarControl", "Menu bar", "menu bar", (6,))
    menu_bar_file = _fake_control(
        "MenuItemControl", "File", "menu item", (7,), role=44
    )
    root = _fake_control("PaneControl", "", "pane", (0,))
    children = {
        id(root): [regular_save, menu, dialog_group, menu_bar],
        id(dialog_group): [dialog_save],
        id(menu): [menu_open],
        id(menu_bar): [menu_bar_file],
    }
    monkeypatch.setattr(
        "agentic_windows_mcp.tree.service.CachedControlHelper.get_cached_children",
        lambda node, cache_request: children.get(id(node), []),
    )
    monkeypatch.setattr(
        "agentic_windows_mcp.tree.service.AccessibleRoleNames",
        {43: "PushButton", 44: "MenuItem"},
    )
    tree = Tree.__new__(Tree)
    from agentic_windows_mcp.tree.budget import TreeElementBudget

    tree.element_budget = TreeElementBudget(limit=100)
    tree.screen_box = Rect(0, 0, 1920, 1080)
    tree.dom = None
    tree.dom_bounding_box = None
    interactive_nodes = []
    tree.tree_traversal(
        root,
        Rect(0, 0, 500, 500),
        "App",
        False,
        interactive_nodes,
        [],
        [],
        [],
        window_handle=4242,
    )
    ordered = order_top_layer_first(interactive_nodes)
    by_runtime = {node.runtime_id: node for node in ordered}
    # Dialog and menu elements lead; regular and menu-bar items follow.
    assert [node.runtime_id for node in ordered[:2]] == [(3,), (5,)]
    assert by_runtime[(3,)].metadata["layer"] == "top"
    assert by_runtime[(3,)].metadata["dialog"] == "Confirm delete"
    assert by_runtime[(3,)].metadata["ancestor"] == "Confirm delete"
    assert len(by_runtime[(3,)].metadata["help"]) <= 80
    assert by_runtime[(5,)].metadata["layer"] == "top"
    assert by_runtime[(5,)].metadata["ancestor"] == "File menu"
    assert "layer" not in by_runtime[(1,)].metadata
    assert "dialog" not in by_runtime[(1,)].metadata
    assert "layer" not in by_runtime[(7,)].metadata
