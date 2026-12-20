from __future__ import annotations
from agentic_windows_mcp.uia import Control, ComboBoxControl, DocumentControl, CheckBoxControl, EditControl, ButtonControl, SliderControl, ScrollPattern, WindowControl, ImageControl, Rect, ExpandCollapseState, ToggleState, PatternId, PropertyId, AccessibleRoleNames, TreeScope, ControlFromHandle, UIADeadElementError, from_com_error, is_timeout_exception, TextPatternRangeEndpoint
from agentic_windows_mcp.tree.config import INTERACTIVE_CONTROL_TYPE_NAMES, DOCUMENT_CONTROL_TYPE_NAMES, INFORMATIVE_CONTROL_TYPE_NAMES, DEFAULT_ACTIONS, INTERACTIVE_ROLES, THREAD_MAX_RETRIES, STRUCTURAL_CONTROL_TYPE_NAMES
from agentic_windows_mcp.tree.views import TreeElementNode, ScrollElementNode, TextElementNode, Center, BoundingBox, TreeState, SemanticNode, _prune_structural, _reverse_children_order, apply_context_metadata, order_top_layer_first
from agentic_windows_mcp.tree.cache_utils import (
    CacheRequestFactory,
    CachedControlHelper,
    is_uia_dead_element_error,
)
from agentic_windows_mcp.tree.budget import TreeElementBudget, resolve_max_tree_elements
from agentic_windows_mcp.tree.utils import random_point_within_bounding_box
from agentic_windows_mcp.tree import ia2 as ia2_traversal
from typing import TYPE_CHECKING,Optional,Any
from time import sleep,perf_counter
from _ctypes import COMError
from psutil import Process
import logging
import weakref
import win32process
import os

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_COMTYPES_ORD_TYPEERROR_FRAGMENT = "ord() expected a character"
_COMTYPES_AUTOMATION_PATH_FRAGMENT = "comtypes/automation.py"


def _snapshot_profile_enabled() -> bool:
    value = os.getenv("AGENTIC_WINDOWS_MCP_PROFILE_SNAPSHOT", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _excluded_process_names(env: "os._Environ[str] | dict[str, str] | None" = None) -> set[str]:
    """Read the UI Automation traversal exclusion list from the environment.

    Args:
        env: Mapping to read from. Defaults to ``os.environ``.

    Returns:
        Case-folded process basenames listed in
        ``AGENTIC_WINDOWS_MCP_EXCLUDE_PROCESSES``, or an empty set when the variable is
        unset or holds no non-blank entry.
    """
    source = os.environ if env is None else env
    raw = source.get("AGENTIC_WINDOWS_MCP_EXCLUDE_PROCESSES", "")
    return {part.strip().casefold() for part in raw.split(",") if part.strip()}


def _window_process_name(handle: int) -> Optional[str]:
    """Return the executable basename that owns `handle`.

    Resolves HWND -> PID -> process name using Win32 and psutil only, never UI
    Automation: an excluded window's accessibility provider must not be entered
    just to decide whether to skip it.

    Returns:
        The process name, or None when no owning process can be resolved. A None
        result is treated as "not excluded" so traversal falls back to its
        previous behaviour.
    """
    try:
        _, pid = win32process.GetWindowThreadProcessId(handle)
        if not pid:
            return None
        return Process(pid).name()
    except Exception:
        return None


def _is_comtypes_variant_ord_typeerror(error: TypeError) -> bool:
    message = str(error)
    if _COMTYPES_ORD_TYPEERROR_FRAGMENT not in message:
        return False

    traceback_ref = error.__traceback__
    while traceback_ref is not None:
        filename = traceback_ref.tb_frame.f_code.co_filename.replace("\\", "/").lower()
        if filename.endswith(_COMTYPES_AUTOMATION_PATH_FRAGMENT):
            return True
        traceback_ref = traceback_ref.tb_next

    return False

def _safe_cached_text(node: Any, attribute: str) -> str:
    """Read a cached string property, degrading any failure to ''."""
    try:
        value = getattr(node, attribute)
    except Exception:
        return ""
    return value.strip() if isinstance(value, str) else ""


# Class-name fragments that mark a floating layer (popover/flyout/sheet)
# rather than ordinary window content (issue #43 item 3).
_TOP_LAYER_CLASS_FRAGMENTS = ("popup", "popover", "flyout", "sheet", "contextmenu")


def _is_top_layer_surface(control_type_name: str, class_name: str) -> bool:
    if control_type_name in {"MenuControl", "ToolTipControl"}:
        return True
    lowered = class_name.lower().replace(" ", "").replace("_", "")
    return any(fragment in lowered for fragment in _TOP_LAYER_CLASS_FRAGMENTS)


def _runtime_identity(node: Any) -> Optional[tuple[int, ...]]:
    """Return a hashable UIA RuntimeId for `node`, or None when none can be read.

    RuntimeId is already part of the tree-traversal cache request, so this reads a
    value cached in-process instead of issuing another cross-process UIA round-trip.
    """
    try:
        parts = tuple(int(part) for part in node.GetCachedPropertyValue(PropertyId.RuntimeIdProperty))
    except Exception:
        return None
    return parts or None


def _prepare_snapshot_cache(root):
    """Build one subtree cache at ``root``; return traversal cache inputs.

    Success returns ``(cached_root, None, snapshot_request)``: the root is
    already cached and every descendant is served from that one request, so
    traversal needs no per-element cache build.  The snapshot request is
    still passed as the children request so a branch whose cached children
    cannot be served can demote to the legacy per-parent build with the
    identical property set.  Generic provider failure returns the original
    root plus the legacy element/children requests.
    """
    snapshot_request = CacheRequestFactory.create_snapshot_cache()
    cached_root, snapshot_cached = CachedControlHelper.build_snapshot_cache(
        root, snapshot_request
    )
    if snapshot_cached:
        return cached_root, None, snapshot_request
    element_cache_req = CacheRequestFactory.create_tree_traversal_cache()
    element_cache_req.TreeScope = TreeScope.TreeScope_Element
    children_cache_req = CacheRequestFactory.create_tree_traversal_cache()
    return root, element_cache_req, children_cache_req


if TYPE_CHECKING:
    from agentic_windows_mcp.desktop.service import Desktop

class Tree:
    def __init__(self,desktop:'Desktop'):
        self.desktop=weakref.proxy(desktop)
        self.screen_size=desktop.get_screen_size()
        self.dom:Optional[Control]=None
        self.dom_bounding_box:BoundingBox=None
        self.dom_is_ia2:bool=False
        self.screen_box=desktop.get_screen_box()
        self.tree_state=None
        self.element_budget=TreeElementBudget(resolve_max_tree_elements())


    def get_state(self,active_window_handle:int|None,other_windows_handles:list[int],use_dom:bool=False,min_elements:int|None=None)->TreeState:
        # Reset DOM state to prevent leaks and stale data
        self.dom = None
        self.dom_bounding_box = None
        self.dom_is_ia2 = False
        # Fresh budget per capture — huge lists/grids (e.g. thousands of rows) must not
        # stall UI Automation or blow up the serialized response. Callers paging deep
        # into the element list (Snapshot offset/limit) raise the floor via min_elements
        # so later pages actually contain elements instead of hitting the default cap.
        self.element_budget = TreeElementBudget(
            max(resolve_max_tree_elements(), min_elements or 0)
        )
        start_time = perf_counter()
        profile_enabled = _snapshot_profile_enabled()

        active_window_flag=False
        if active_window_handle:
            active_window_flag=True
            windows_handles=[active_window_handle]+other_windows_handles
        else:
            windows_handles=other_windows_handles

        interactive_nodes,scrollable_nodes,dom_informative_nodes,failed_handles,window_sem_nodes=self.get_window_wise_nodes(windows_handles=windows_handles,active_window_flag=active_window_flag,use_dom=use_dom)
        root_node=TreeElementNode(
            name="Desktop",
            control_type="PaneControl",
            bounding_box=self.screen_box,
            center=self.screen_box.get_center(),
            window_name="Desktop",
            metadata={}
        )
        if self.dom:
            try:
                scroll_pattern:ScrollPattern=self.dom.GetCachedPattern(PatternId.ScrollPattern, True)
                metadata={
                    'has_focused': self.dom.CachedHasKeyboardFocus if self.dom else False,
                    'horizontal_scrollable':scroll_pattern.HorizontallyScrollable if scroll_pattern else False,
                    'horizontal_scroll_percent':round(scroll_pattern.HorizontalScrollPercent,2) if scroll_pattern and scroll_pattern.HorizontallyScrollable else 0,
                    'vertical_scrollable':scroll_pattern.VerticallyScrollable if scroll_pattern else False,
                    'vertical_scroll_percent':round(scroll_pattern.VerticalScrollPercent,2) if scroll_pattern and scroll_pattern.VerticallyScrollable else 0,
                }
                dom_node=ScrollElementNode(**{
                    'name':'DOM',
                    'control_type':'DocumentControl',
                    'bounding_box':self.dom_bounding_box,
                    'center':self.dom_bounding_box.get_center(),
                    'window_name':'DOM',
                    'metadata':metadata
                })
            except Exception as e:
                logger.debug(f"Failed to get DOM scroll pattern: {e}")
                dom_node=None
        elif self.dom_is_ia2 and self.dom_bounding_box is not None:
            # Firefox / IA2 path — no UIA scroll pattern, so emit a stub ScrollElementNode
            # with scrolling disabled. Downstream consumers (Scrape) only need a truthy
            # dom_node and the bounding box.
            dom_node=ScrollElementNode(**{
                'name':'DOM',
                'control_type':'DocumentControl',
                'bounding_box':self.dom_bounding_box,
                'center':self.dom_bounding_box.get_center(),
                'window_name':'DOM',
                'metadata':{
                    'has_focused': False,
                    'horizontal_scrollable': False,
                    'horizontal_scroll_percent': 0,
                    'vertical_scrollable': False,
                    'vertical_scroll_percent': 0,
                }
            })
        else:
            dom_node=None
        # Build semantic tree: desktop → windows → structural/interactive/scrollable
        desktop_root = SemanticNode(control_type='Desktop', element_type='desktop', name='Desktop', window_name='Desktop')
        for win_node in window_sem_nodes:
            desktop_root.add_child(win_node)
        _prune_structural(desktop_root)

        # Detect if tree capture failed for any windows
        status = len(failed_handles) == 0
        if not status:
            logger.warning(f"[Tree] {len(failed_handles)} window(s) failed to capture — UI services may be loading")
        end_time = perf_counter()
        if self.element_budget.truncated:
            logger.warning(
                "[Tree] Capture truncated at %d elements (limit=%d) — some UI elements were "
                "not visited. Set AGENTIC_WINDOWS_MCP_MAX_TREE_ELEMENTS to raise the limit.",
                self.element_budget.count,
                self.element_budget.limit,
            )
        if profile_enabled:
            logger.info(
                "Snapshot tree profile: windows=%d active_window=%s interactive_nodes=%d scrollable_nodes=%d dom_nodes=%d failed_windows=%d total_ms=%.1f use_dom=%s truncated=%s",
                len(windows_handles),
                active_window_handle is not None,
                len(interactive_nodes),
                len(scrollable_nodes),
                len(dom_informative_nodes),
                len(failed_handles),
                (end_time - start_time) * 1000,
                use_dom,
                self.element_budget.truncated,
            )
        logger.info(f"[Tree] Tree State capture took {end_time - start_time:.2f} seconds")
        return TreeState(
            status=status,
            root_node=root_node,
            dom_node=dom_node,
            interactive_nodes=interactive_nodes,
            scrollable_nodes=scrollable_nodes,
            dom_informative_nodes=dom_informative_nodes,
            capture_sec=end_time - start_time,
            semantic_tree_root=desktop_root,
            truncated=self.element_budget.truncated,
            element_limit=self.element_budget.limit,
        )

    def get_window_wise_nodes(self,windows_handles:list[int],active_window_flag:bool,use_dom:bool=False) -> tuple[list[TreeElementNode],list[ScrollElementNode],list[TextElementNode],list[int],list[SemanticNode]]:
        """Process windows sequentially to avoid COM apartment threading deadlock.

        UI Automation requires STA (Single-Threaded Apartment). Using ThreadPoolExecutor
        with worker threads that each call CoInitialize() creates multiple STA threads,
        causing cross-apartment marshaling deadlocks when the main thread also does
        COM operations (ControlFromHandle, is_window_browser). Sequential processing
        keeps all UIA COM calls in the main thread's STA.

        Windows whose owning process is listed in ``AGENTIC_WINDOWS_MCP_EXCLUDE_PROCESSES``
        are skipped before any UIA call, so their accessibility providers are never
        entered. Skipped windows are neither traversed nor reported as failures.
        """
        interactive_nodes, scrollable_nodes, dom_informative_nodes = [], [], []
        failed_handles = []
        window_sem_nodes: list[SemanticNode] = []

        excluded_processes = _excluded_process_names()
        task_inputs = []
        for handle in windows_handles:
            if excluded_processes:
                # Resolve the owning process before any UIA call: entering an
                # excluded provider is the very thing this skip exists to avoid.
                process_name = _window_process_name(handle)
                if process_name and process_name.casefold() in excluded_processes:
                    logger.debug(
                        "[Tree] Skipping UIA traversal for excluded process %s",
                        process_name,
                    )
                    continue
            is_browser = False
            try:
                temp_node = ControlFromHandle(handle)
                if active_window_flag and temp_node.ClassName == "Progman":
                    continue
                is_browser = self.desktop.is_window_browser(temp_node)
            except Exception as e:
                if is_timeout_exception(e):
                    logger.warning(
                        f"Window handle {handle} is not responding to UI Automation; "
                        f"skipping it for this capture. Error: {e}"
                    )
                    failed_handles.append(handle)
                    continue
            task_inputs.append((handle, is_browser))

        retry_counts = {handle: 0 for handle in windows_handles}
        for handle, is_browser in task_inputs:
            if self.element_budget.exhausted:
                logger.debug(
                    "[Tree] Element budget exhausted (%d/%d) — skipping remaining windows",
                    self.element_budget.count,
                    self.element_budget.limit,
                )
                break
            for attempt in range(THREAD_MAX_RETRIES + 1):
                try:
                    result = self.get_nodes(handle, is_browser, wait_time=0.5 * (2 ** (attempt - 1)) if attempt > 0 else 0, use_dom=use_dom)
                    if result:
                        element_nodes, scroll_nodes, info_nodes, win_sem_node = result
                        interactive_nodes.extend(element_nodes)
                        scrollable_nodes.extend(scroll_nodes)
                        dom_informative_nodes.extend(info_nodes)
                        if win_sem_node is not None:
                            window_sem_nodes.append(win_sem_node)
                    break
                except Exception as e:
                    if is_timeout_exception(e):
                        # The window's UI thread is not answering. Retrying, or even reading
                        # its Name for the log line, would pay the full timeout again.
                        logger.warning(
                            f"Window handle {handle} is not responding to UI Automation; "
                            f"skipping it for this capture. Error: {e}"
                        )
                        failed_handles.append(handle)
                        break
                    retry_counts[handle] = attempt + 1
                    try:
                        window_name = ControlFromHandle(handle).Name
                    except Exception:
                        window_name = "Unknown"
                    logger.warning(
                        f"Error in processing window '{window_name}' (handle {handle}), "
                        f"retry attempt {retry_counts[handle]}/{THREAD_MAX_RETRIES}\nError: {e}"
                    )
                    if attempt < THREAD_MAX_RETRIES:
                        wait_time = 0.5 * (2 ** attempt)
                        logger.debug(f"Retrying window {handle} in {wait_time}s...")
                        sleep(wait_time)
                    else:
                        logger.error(f"Task failed completely for handle {handle} after {THREAD_MAX_RETRIES} retries")
                        failed_handles.append(handle)
                        break

        return interactive_nodes, scrollable_nodes, dom_informative_nodes, failed_handles, window_sem_nodes

    def iou_bounding_box(self, window_box: Rect, element_box: Rect) -> BoundingBox:
        clipped = element_box.intersect(window_box).intersect(self.screen_box)
        if clipped.right > clipped.left and clipped.bottom > clipped.top:
            return BoundingBox(
                left=clipped.left,
                top=clipped.top,
                right=clipped.right,
                bottom=clipped.bottom,
                width=clipped.width(),
                height=clipped.height()
            )
        return BoundingBox(left=0, top=0, right=0, bottom=0, width=0, height=0)

    def _append_word_nodes(self, word_elements:list[tuple[str,Rect]], reference_box:Rect, window_name:str,
                            target_nodes:list[TreeElementNode], current_semantic_node:'Optional[SemanticNode]'=None, context_metadata:Optional[dict[str,Any]]=None):
        """Append one interactive `TreeElementNode` (control_type='Word') per (word, rect) pair."""
        for word, rect in word_elements:
            if not self.element_budget.try_consume():
                break
            bounding_box = self.iou_bounding_box(reference_box, rect)
            if bounding_box.width <= 0 or bounding_box.height <= 0:
                continue
            center = bounding_box.get_center()
            word_node = TreeElementNode(**{
                'name':word,
                'control_type':'Word',
                'bounding_box':bounding_box,
                'center':center,
                'window_name':window_name,
                'metadata':dict(context_metadata or {})
            })
            target_nodes.append(word_node)
            if current_semantic_node is not None:
                current_semantic_node.add_child(SemanticNode(
                    control_type='Word',
                    element_type='interactive',
                    name=word,
                    window_name=window_name,
                    center=center,
                    bounding_box=bounding_box,
                    metadata=dict(context_metadata or {}),
                ))



    def element_has_child_element(self, node:Control,control_type:str,child_control_type:str):
        # node is cached — use cached property
        if node.CachedLocalizedControlType==control_type:
            first_child=node.GetFirstChildControl()
            if first_child is None:
                return False
            # first_child from GetFirstChildControl() is NOT cached — use live access
            return first_child.LocalizedControlType==child_control_type

    def _dom_correction(self, node:Control, dom_interactive_nodes:list[TreeElementNode], window_name:str, context_metadata:Optional[dict[str,Any]]=None):
        if self.element_has_child_element(node,'list item','link') or self.element_has_child_element(node,'item','link') or self.element_has_child_element(node,"option","button"):
            dom_interactive_nodes.pop()
            return None
        elif node.CachedControlTypeName=='GroupControl':
            dom_interactive_nodes.pop()
            # Inlined is_keyboard_focusable logic for correction
            control_type_name_check = node.CachedControlTypeName
            is_kb_focusable = False
            if control_type_name_check in set(['EditControl','ButtonControl','CheckBoxControl','RadioButtonControl','TabItemControl']):
                 is_kb_focusable = True
            else:
                 is_kb_focusable = node.CachedIsKeyboardFocusable

            if is_kb_focusable:
                child=node
                try:
                    while child.GetFirstChildControl() is not None:
                        # Children from GetFirstChildControl() are NOT cached — use live access
                        if child.ControlTypeName in INTERACTIVE_CONTROL_TYPE_NAMES:
                            return None
                        child=child.GetFirstChildControl()
                except Exception:
                    return None
                if child.ControlTypeName!='TextControl':
                    return None
                metadata:dict[str,Any]={}
                # node is cached — use cached properties
                element_bounding_box = node.CachedBoundingRectangle
                bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
                center = bounding_box.get_center()
                has_focused=node.CachedHasKeyboardFocus
                accelerator_key=node.CachedAcceleratorKey
                metadata['has_focused']=has_focused
                if accelerator_key:
                    metadata['shortcut']=accelerator_key

                if isinstance(node,EditControl):
                    # Secure fields (#15): a password edit's value is never
                    # captured into metadata, in this DOM branch either.
                    try:
                        is_password = bool(node.CachedIsPassword)
                    except Exception:
                        is_password = False
                    if is_password:
                        metadata['is_password']=True
                    else:
                        try:
                            value = node.GetPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                            metadata['value']=value.strip() if value else '(empty)'
                        except Exception:
                            pass

                    try:
                        help_text = node.CachedHelpText
                        if help_text:
                            metadata['help_text']=help_text.encode('ascii', 'ignore').decode('ascii')
                    except Exception:
                        pass
                if context_metadata:
                    for key, value in context_metadata.items():
                        metadata.setdefault(key, value)
                if child.Name.strip():
                    dom_interactive_nodes.append(TreeElementNode(**{
                        'name':child.Name.strip(),
                        'control_type':node.CachedLocalizedControlType,
                        'bounding_box':bounding_box,
                        'center':center,
                        'window_name':window_name,
                        'metadata':metadata,
                    'runtime_id':_runtime_identity(child),
                    'window_handle':window_handle
                    }))
        elif self.element_has_child_element(node,'link','heading'):
            dom_interactive_nodes.pop()
            # child from GetFirstChildControl() is NOT cached — use live access
            node=node.GetFirstChildControl()
            control_type='link'
            value = node.GetPropertyValue(PropertyId.LegacyIAccessibleValueProperty) or ''
            element_bounding_box = node.BoundingRectangle
            bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
            center = bounding_box.get_center()
            is_focused=node.HasKeyboardFocus
            metadata:dict[str,Any]={}
            metadata['has_focused']=is_focused
            if context_metadata:
                for key, value in context_metadata.items():
                    metadata.setdefault(key, value)
            if node.Name.strip():
                dom_interactive_nodes.append(TreeElementNode(**{
                    'name':node.Name.strip(),
                    'control_type':control_type,
                    'bounding_box':bounding_box,
                    'center':center,
                    'window_name':window_name,
                    'metadata':metadata,
                'runtime_id':_runtime_identity(node),
                'window_handle':window_handle
                }))
        else:
            if not node.Name.strip():
                dom_interactive_nodes.pop()


    def tree_traversal(self, node: Control, window_bounding_box:Rect, window_name:str, is_browser:bool,
                    interactive_nodes:Optional[list[TreeElementNode]]=None, scrollable_nodes:Optional[list[ScrollElementNode]]=None,
                    dom_interactive_nodes:Optional[list[TreeElementNode]]=None, dom_informative_nodes:Optional[list[TextElementNode]]=None,
                    is_dom:bool=False, is_dialog:bool=False,
                    element_cache_req:Optional[Any]=None, children_cache_req:Optional[Any]=None,
                    current_semantic_node:'Optional[SemanticNode]'=None,
                    ancestor_runtime_ids:Optional[frozenset[tuple[int, ...]]]=None,
                    window_handle:int=0,
                    ancestor_name:Optional[str]=None,
                    dialog_title:Optional[str]=None,
                    top_layer:bool=False,
                    in_menu:bool=False):
        try:
            # Snapshot-cached nodes arrive with every property already
            # fetched by the root subtree request.  Only a node that fell
            # back to uncached children needs a legacy per-element build;
            # create that request lazily so the one-request path stays
            # exactly one cache build.
            if not getattr(node, '_is_cached', False):
                if element_cache_req is None:
                    element_cache_req = CacheRequestFactory.create_tree_traversal_cache()
                    element_cache_req.TreeScope = TreeScope.TreeScope_Element
                node = CachedControlHelper.build_cached_control(node, element_cache_req)

            # Checks to skip the nodes that are not interactive
            is_offscreen = node.CachedIsOffscreen
            control_type_name = node.CachedControlTypeName
            semantic_added = False

            # Layer/context for this node and its children (#43 item 3).
            # A child WindowControl subtree (is_dialog), an IsDialog
            # element, a menu/tooltip, or a popup/popover/flyout/sheet
            # surface is top-layer; everything under it inherits that.
            # MenuItems count only inside a MenuControl, so menu-bar
            # entries stay in the ordinary layer.  The nearest named
            # ancestor and enclosing dialog title ride along as metadata
            # so same-named controls can be told apart.
            node_name = _safe_cached_text(node, 'CachedName')
            class_name = _safe_cached_text(node, 'CachedClassName')
            try:
                own_is_dialog = (
                    node.GetCachedPropertyValue(PropertyId.IsDialogProperty) is True
                )
            except Exception:
                own_is_dialog = False
            effective_dialog_title = dialog_title or (
                node_name if (is_dialog or own_is_dialog) and node_name else None
            )
            effective_top_layer = bool(
                top_layer
                or is_dialog
                or own_is_dialog
                or _is_top_layer_surface(control_type_name, class_name)
                or (in_menu and control_type_name == 'MenuItemControl')
                or window_name == 'Context Menu'
            )
            child_ancestor_name = (
                node_name
                if node_name
                and control_type_name != 'WindowControl'
                and node_name != window_name
                else ancestor_name
            )
            child_top_layer = effective_top_layer
            child_in_menu = in_menu or control_type_name == 'MenuControl'
            context_metadata = apply_context_metadata(
                {},
                top_layer=effective_top_layer,
                ancestor=ancestor_name,
                dialog=effective_dialog_title,
            )

            # A provider can hand back a child whose RuntimeId equals one of its own
            # ancestors (seen with an expanded Edge <select>), which sends this recursion
            # around in circles. The element budget cannot catch that: a cyclic pane
            # appends no output nodes, so it never consumes budget and never trips the
            # limit — the walk just runs until RecursionError, and Snapshot never returns.
            # This sits after the property reads above so stale elements keep taking the
            # established dead-element path instead of failing on a missing accessor.
            runtime_id = _runtime_identity(node)
            if runtime_id is not None:
                if ancestor_runtime_ids is not None and runtime_id in ancestor_runtime_ids:
                    logger.warning(
                        "[Tree] Cutting cyclic UIA branch in '%s': element %s repeats an "
                        "ancestor's RuntimeId",
                        window_name,
                        runtime_id,
                    )
                    return
                ancestor_runtime_ids = (ancestor_runtime_ids or frozenset()) | {runtime_id}

            # Scrollable check
            if scrollable_nodes is not None:
                if (control_type_name not in (INTERACTIVE_CONTROL_TYPE_NAMES|INFORMATIVE_CONTROL_TYPE_NAMES)) and not is_offscreen:
                    try:
                        scroll_pattern:ScrollPattern=node.GetCachedPattern(PatternId.ScrollPattern, True)
                        if scroll_pattern and scroll_pattern.VerticallyScrollable:
                            box = node.CachedBoundingRectangle
                            x,y=random_point_within_bounding_box(node=node,scale_factor=0.8)
                            center = Center(x=x,y=y)
                            name = node.CachedName
                            automation_id = node.CachedAutomationId
                            localized_control_type = node.CachedLocalizedControlType
                            metadata:dict[str,Any]={}
                            metadata['has_focused']=node.CachedHasKeyboardFocus
                            if automation_id:
                                metadata['automation_id']=automation_id
                            metadata['horizontal_scrollable']=scroll_pattern.HorizontallyScrollable
                            metadata['horizontal_scroll_percent']=round(scroll_pattern.HorizontalScrollPercent,2) if scroll_pattern.HorizontallyScrollable else 0
                            metadata['vertical_scrollable']=scroll_pattern.VerticallyScrollable
                            metadata['vertical_scroll_percent']=round(scroll_pattern.VerticalScrollPercent,2) if scroll_pattern.VerticallyScrollable else 0
                            for key, value in context_metadata.items():
                                metadata.setdefault(key, value)

                            sem_scroll_name = name.strip() or automation_id or localized_control_type.capitalize() or "''"
                            self.element_budget.try_consume()
                            scrollable_nodes.append(ScrollElementNode(**{
                                'name':sem_scroll_name,
                                'control_type':localized_control_type.title(),
                                'bounding_box':BoundingBox(**{
                                    'left':box.left,
                                    'top':box.top,
                                    'right':box.right,
                                    'bottom':box.bottom,
                                    'width':box.width(),
                                    'height':box.height()
                                }),
                                'center':center,
                                'window_name':window_name,
                                'metadata':metadata,
                                'runtime_id':_runtime_identity(node),
                                'window_handle':window_handle
                            }))
                            if current_semantic_node is not None and not is_dom:
                                current_semantic_node.add_child(SemanticNode(
                                    control_type=localized_control_type.title(),
                                    element_type='scrollable',
                                    name=sem_scroll_name,
                                    window_name=window_name,
                                    center=center,
                                    bounding_box=BoundingBox(
                                        left=box.left, top=box.top, right=box.right, bottom=box.bottom,
                                        width=box.width(), height=box.height()
                                    ),
                                    metadata=dict(metadata),
                                ))
                                semantic_added = True
                    except Exception:
                        pass

            # Interactive and Informative checks
            # Pre-calculate common properties
            is_control_element = node.CachedIsControlElement
            element_bounding_box = node.CachedBoundingRectangle
            width = element_bounding_box.width()
            height = element_bounding_box.height()
            area = width * height

            # Is Visible Check
            is_visible = (area > 0) and (not is_offscreen or control_type_name=="EditControl" or (control_type_name=="ListItemControl" and is_browser)) and is_control_element

            if is_visible:
                is_enabled = node.CachedIsEnabled
                if is_enabled:
                    # Determine is_keyboard_focusable
                    if control_type_name in set(['EditControl','ButtonControl','CheckBoxControl','RadioButtonControl','TabItemControl','ListItemControl']):
                        is_keyboard_focusable = True
                    else:
                        #Experimentally, ListItemControl is keyboard focusable
                        is_keyboard_focusable = node.CachedIsKeyboardFocusable

                    # Interactive Check
                    if interactive_nodes is not None:
                        is_interactive = False
                        if is_browser and control_type_name in set(['DataItemControl']) and not is_keyboard_focusable:
                            is_interactive = False
                        elif not is_browser and control_type_name == "ImageControl" and is_keyboard_focusable:
                            is_interactive = True
                        elif control_type_name in (INTERACTIVE_CONTROL_TYPE_NAMES|DOCUMENT_CONTROL_TYPE_NAMES):
                             # Role check
                             try:
                                role = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleRoleProperty)
                                is_role_interactive = AccessibleRoleNames.get(role, "Default") in INTERACTIVE_ROLES
                             except Exception:
                                is_role_interactive = False

                             # Image check
                             is_image = False
                             if control_type_name == 'ImageControl': # approximated
                                 localized = node.CachedLocalizedControlType
                                 if localized == 'graphic' or not is_keyboard_focusable:
                                     is_image = True

                             if is_role_interactive and (not is_image or is_keyboard_focusable):
                                 is_interactive = True

                        elif control_type_name == 'GroupControl':
                             if is_browser:
                                try:
                                    has_expand_collapse = node.GetCachedPropertyValue(PropertyId.ExpandCollapseExpandCollapseStateProperty)
                                    if has_expand_collapse in ExpandCollapseState:
                                        is_interactive = True
                                except Exception:
                                    pass

                                try:
                                    role = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleRoleProperty)
                                    is_role_interactive = AccessibleRoleNames.get(role, "Default") in INTERACTIVE_ROLES
                                except Exception:
                                    is_role_interactive = False

                                is_default_action = False
                                try:
                                    default_action = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleDefaultActionProperty)
                                    if default_action and default_action.title() in DEFAULT_ACTIONS:
                                        is_default_action = True
                                except Exception:
                                    pass

                                if is_role_interactive and (is_default_action or is_keyboard_focusable):
                                    is_interactive = True
                                
                        if isinstance(node,DocumentControl):
                            is_interactive=True

                        if is_interactive:
                            is_focused = node.CachedHasKeyboardFocus
                            name = node.CachedName.strip()
                            localized_control_type = node.CachedLocalizedControlType
                            accelerator_key = node.CachedAcceleratorKey

                            metadata:dict[str,Any]={}
                            metadata['has_focused']=is_focused
                            # Identity evidence for strict ref resolution
                            # (#12): the element's AutomationId, when it has
                            # one, joins the ref's identity predicate.
                            try:
                                automation_id = node.CachedAutomationId
                                if automation_id:
                                    metadata['automation_id']=automation_id
                            except Exception:
                                pass
                            if accelerator_key:
                                metadata['shortcut']=accelerator_key

                            word_elements: list[tuple[str, Rect]] = []

                            try:
                                help_text = node.CachedHelpText
                                if help_text:
                                    metadata['help_text']=help_text.encode('ascii', 'ignore').decode('ascii')
                            except Exception:
                                pass
                            apply_context_metadata(
                                metadata,
                                top_layer=effective_top_layer,
                                ancestor=ancestor_name,
                                dialog=effective_dialog_title,
                                help_text=metadata.get('help_text'),
                            )

                            if isinstance(node,(ButtonControl,CheckBoxControl)):
                                try:
                                    toggle_state = node.GetCachedPropertyValue(PropertyId.ToggleToggleStateProperty)
                                    if toggle_state is not None:
                                        match toggle_state:
                                            case ToggleState.On:
                                                metadata['toggle_state'] = 'on'
                                            case ToggleState.Off:
                                                metadata['toggle_state'] = 'off'
                                            case _:
                                                pass
                                except Exception:
                                    pass

                            if isinstance(node,(EditControl,DocumentControl,ImageControl)):
                                is_password = False
                                try:
                                    is_password = bool(node.CachedIsPassword)
                                    if is_password:
                                        metadata['is_password']=True
                                except Exception:
                                    pass

                                # Secure fields (#15): when IsPassword is set the
                                # value is not read at all, so the secret never
                                # enters metadata, snapshot text, or logs.
                                if not is_password:
                                    try:
                                        value = node.GetPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                                        metadata['value']=value.strip() if value else '(empty)'
                                        if not is_dom:
                                            words=node.GetAllWordBoundingBoxes()
                                            for word,boxes in words:
                                                for box in boxes:
                                                    word_elements.append((word,box))
                                    except Exception:
                                        pass

                                # Selection state, reported only when there is a real (non-empty)
                                # selection — a bare caret is the resting state of every focused
                                # field and would be noise on every node.
                                if not is_password:
                                    try:
                                        text_pattern = node.GetPattern(PatternId.TextPattern)
                                        if text_pattern is not None:
                                            selection = text_pattern.GetSelection()
                                            if selection:
                                                selected_range = selection[0]
                                                selected_text = selected_range.GetText()
                                                if selected_text:
                                                    metadata['selected_text'] = selected_text
                                                    document_range = text_pattern.DocumentRange
                                                    starts_at_doc_start = selected_range.CompareEndpoints(
                                                        TextPatternRangeEndpoint.Start, document_range, TextPatternRangeEndpoint.Start
                                                    ) == 0
                                                    ends_at_doc_end = selected_range.CompareEndpoints(
                                                        TextPatternRangeEndpoint.End, document_range, TextPatternRangeEndpoint.End
                                                    ) == 0
                                                    if starts_at_doc_start and ends_at_doc_end:
                                                        metadata['all_selected'] = True
                                    except Exception:
                                        pass

                            if isinstance(node,ComboBoxControl):
                                # Values are never cached (issue #43 item 1):
                                # read live only after the cached IsPassword
                                # flag proves this is not a secure field.
                                try:
                                    if bool(node.CachedIsPassword):
                                        metadata['is_password']=True
                                    else:
                                        value = node.GetPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                                        metadata['value']=value.strip() if value else '(empty)'
                                except Exception:
                                    pass
                                
                                try:
                                    control_state=node.GetCachedPropertyValue(PropertyId.ExpandCollapseExpandCollapseStateProperty)
                                    match control_state:
                                        case ExpandCollapseState.Expanded:
                                            metadata['expand_collapse_state']='expanded'
                                        case ExpandCollapseState.Collapsed:
                                            metadata['expand_collapse_state']='collapsed'
                                        case ExpandCollapseState.PartiallyExpanded:
                                            metadata['expand_collapse_state']='partially expanded'
                                        case _:
                                            pass
                                except Exception:
                                    pass

                                try:
                                    can_select_multiple=node.GetCachedPropertyValue(PropertyId.SelectionCanSelectMultipleProperty)
                                    metadata['is_selection_required']=can_select_multiple
                                except Exception:
                                    pass

                                try:
                                    is_selection_required=node.GetCachedPropertyValue(PropertyId.SelectionIsSelectionRequiredProperty)
                                    metadata['is_selection_required']=is_selection_required
                                except Exception:
                                    pass

                                try:
                                    is_selected=node.GetCachedPropertyValue(PropertyId.SelectionItemIsSelectedProperty)
                                    metadata['is_selected']=is_selected
                                except Exception:
                                    pass

                                try:
                                    selection_raw = node.GetCachedPropertyValue(PropertyId.SelectionSelectionProperty)
                                    selected_items = Control.CreateControlsFromRawElementArray(selection_raw)
                                    selected_names = [item.Name for item in selected_items if item.Name]
                                    if selected_names:
                                        metadata['selection'] = selected_names
                                except Exception:
                                    pass

                            if isinstance(node, SliderControl):
                                try:
                                    value = node.GetCachedPropertyValue(PropertyId.RangeValueValueProperty)
                                    minimum = node.GetCachedPropertyValue(PropertyId.RangeValueMinimumProperty)
                                    maximum = node.GetCachedPropertyValue(PropertyId.RangeValueMaximumProperty)
                                    if value is not None:
                                        metadata['value'] = round(value, 2)
                                    if minimum is not None:
                                        metadata['min'] = round(minimum, 2)
                                    if maximum is not None:
                                        metadata['max'] = round(maximum, 2)
                                except Exception:
                                    pass

                            if is_browser and is_dom:
                                bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
                                center = bounding_box.get_center()
                                tree_node=TreeElementNode(**{
                                    'name':name,
                                    'control_type':localized_control_type.title(),
                                    'bounding_box':bounding_box,
                                    'center':center,
                                    'window_name':window_name,
                                    'metadata':metadata,
                                    'runtime_id':_runtime_identity(node),
                                    'window_handle':window_handle
                                })
                                self.element_budget.try_consume()
                                dom_interactive_nodes.append(tree_node)
                                self._dom_correction(node, dom_interactive_nodes, window_name, context_metadata=context_metadata)
                                self._append_word_nodes(word_elements, self.dom_bounding_box, window_name, dom_interactive_nodes, context_metadata=context_metadata)
                            else:
                                bounding_box=self.iou_bounding_box(window_bounding_box,element_bounding_box)
                                center = bounding_box.get_center()
                                if name:
                                    tree_node=TreeElementNode(**{
                                        'name':name,
                                        'control_type':localized_control_type.title(),
                                        'bounding_box':bounding_box,
                                        'center':center,
                                        'window_name':window_name,
                                        'metadata':metadata,
                                        'runtime_id':_runtime_identity(node),
                                        'window_handle':window_handle
                                    })
                                    self.element_budget.try_consume()
                                    interactive_nodes.append(tree_node)
                                    if current_semantic_node is not None:
                                        current_semantic_node.add_child(SemanticNode(
                                            control_type=tree_node.control_type,
                                            element_type='interactive',
                                            name=tree_node.name,
                                            window_name=tree_node.window_name,
                                            center=tree_node.center,
                                            bounding_box=tree_node.bounding_box,
                                            metadata=dict(tree_node.metadata),
                                        ))
                                        semantic_added = True
                                self._append_word_nodes(word_elements, window_bounding_box, window_name, interactive_nodes, current_semantic_node, context_metadata=context_metadata)

                    # Informative Check
                    if dom_informative_nodes is not None:
                         # is_element_text check
                         is_text = False
                         if control_type_name in INFORMATIVE_CONTROL_TYPE_NAMES:
                              # is_element_image check
                              is_image_check = False
                              if control_type_name == 'ImageControl':
                                   localized = node.CachedLocalizedControlType

                                   if not is_keyboard_focusable:
                                        if localized == 'graphic':
                                             is_image_check = True
                                        else:
                                             is_image_check = True
                                   elif localized == 'graphic':
                                        is_image_check = True

                              if not is_image_check:
                                  is_text = True

                         if is_text:
                             if is_browser and is_dom:
                                 name = node.CachedName
                                 self.element_budget.try_consume()
                                 dom_informative_nodes.append(TextElementNode(
                                     text=name.strip(),
                                 ))

            # Semantic tree: promote named structural containers to tree nodes
            semantic_parent = current_semantic_node
            if (current_semantic_node is not None and not is_dom and not is_offscreen
                    and not semantic_added and control_type_name in STRUCTURAL_CONTROL_TYPE_NAMES):
                try:
                    struct_name = node.CachedName.strip()
                    if struct_name:
                        struct_node = SemanticNode(
                            control_type=node.CachedLocalizedControlType.title(),
                            element_type='structural',
                            name=struct_name,
                            window_name=window_name,
                        )
                        current_semantic_node.add_child(struct_node)
                        semantic_parent = struct_node
                except Exception:
                    pass

            # Phase 3: Cached Children Retrieval
            children = CachedControlHelper.get_cached_children(node, children_cache_req)

            # Recursively traverse the tree the right to left for normal apps and for DOM traverse from left to right
            visited_children = 0
            for child in (children if is_dom else reversed(children)):
                if self.element_budget.exhausted:
                    # Stop descending once the element budget is spent — this is what
                    # bounds traversal time on huge flat lists/grids (thousands of rows),
                    # not just the size of the appended node lists.
                    break
                visited_children += 1
                try:
                    # Check if the child is a DOM element
                    if is_browser and child.CachedAutomationId=="RootWebArea":
                        bounding_box=child.CachedBoundingRectangle
                        self.dom_bounding_box=BoundingBox(left=bounding_box.left,top=bounding_box.top,
                        right=bounding_box.right,bottom=bounding_box.bottom,width=bounding_box.width(),
                        height=bounding_box.height())
                        self.dom=child
                        # enter DOM subtree
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=True, is_dialog=is_dialog, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=None, ancestor_runtime_ids=ancestor_runtime_ids, window_handle=window_handle, ancestor_name=child_ancestor_name, dialog_title=effective_dialog_title, top_layer=child_top_layer, in_menu=child_in_menu)
                    # Check if the child is a dialog
                    elif isinstance(child,WindowControl):
                        if not child.CachedIsOffscreen:
                            if is_dom:
                                bounding_box=child.CachedBoundingRectangle
                                if bounding_box.width() > 0.8*self.dom_bounding_box.width:
                                    # Because this window element covers the majority of the screen
                                    dom_interactive_nodes.clear()
                            else:
                                # Inline is_window_modal
                                is_modal = False
                                try:
                                    is_modal = child.GetCachedPropertyValue(PropertyId.WindowIsModalProperty)
                                except Exception:
                                    is_modal = False

                                if is_modal:
                                    interactive_nodes.clear()
                        # enter dialog subtree
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=is_dom, is_dialog=True, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=semantic_parent, ancestor_runtime_ids=ancestor_runtime_ids, window_handle=window_handle, ancestor_name=child_ancestor_name, dialog_title=effective_dialog_title or _safe_cached_text(child, 'CachedName') or None, top_layer=True, in_menu=child_in_menu)
                    else:
                        # normal non-dialog children
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=is_dom, is_dialog=is_dialog, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=semantic_parent, ancestor_runtime_ids=ancestor_runtime_ids, window_handle=window_handle, ancestor_name=child_ancestor_name, dialog_title=effective_dialog_title, top_layer=child_top_layer, in_menu=child_in_menu)
                except TypeError as e:
                    if not _is_comtypes_variant_ord_typeerror(e):
                        raise

                    logger.warning(
                        "Skipping UI element in '%s' due to comtypes VARIANT marshaling TypeError: %s",
                        window_name,
                        e,
                    )
                    continue
            if visited_children < len(children) and self.element_budget.exhausted:
                # The budget cut this node's children (#18): record the
                # partial observation explicitly — on the budget itself,
                # so the capture reports incomplete, and on the semantic
                # node these children belong to, so "children not shown"
                # is never mistaken for "no children".
                self.element_budget.truncated = True
                if semantic_parent is not None and not is_dom:
                    semantic_parent.metadata["children_count"] = len(children)
                    semantic_parent.metadata["children_shown"] = visited_children
                    semantic_parent.metadata["truncated"] = True
        except TypeError as e:
            if not _is_comtypes_variant_ord_typeerror(e):
                logger.error(f"Error in tree_traversal: {e}", exc_info=True)
                raise

            logger.warning(
                "Skipping subtree in '%s' due to comtypes VARIANT marshaling TypeError: %s",
                window_name,
                e,
            )
        except Exception as e:
            if is_uia_dead_element_error(e):
                logger.debug("Skipping dead UIA subtree in '%s': %s", window_name, e)
                return
            logger.error(f"Error in tree_traversal: {e}", exc_info=True)
            raise

    def app_name_correction(self,window_name:str)->str:
        match window_name:
            case "Progman":
                return "Desktop"
            case 'Shell_TrayWnd'|'Shell_SecondaryTrayWnd':
                return "Taskbar"
            case 'Microsoft.UI.Content.PopupWindowSiteBridge':
                return "Context Menu"
            case _:
                return window_name

    def get_nodes(self, handle: int, is_browser:bool=False, wait_time:float=0, use_dom:bool=False) -> tuple[list[TreeElementNode],list[ScrollElementNode],list[TextElementNode],Optional[SemanticNode]]:
        if wait_time > 0:
            sleep(wait_time)
        try:
            node = ControlFromHandle(handle)
            if not node:
                 raise RuntimeError(f"Failed to create Control from window handle {handle:#x}")

            # One subtree cache request for the whole top-level window
            # (issue #43 item 1); legacy per-parent builds remain only as
            # the provider-failure fallback inside the helper.
            node, element_cache_req, children_cache_req = _prepare_snapshot_cache(node)

            if getattr(node, "_snapshot_cached", False) is True:
                window_bounding_box=node.CachedBoundingRectangle
                raw_window_name=node.CachedName
            else:
                window_bounding_box=node.BoundingRectangle
                raw_window_name=node.Name

            interactive_nodes, dom_interactive_nodes, dom_informative_nodes, scrollable_nodes = [], [], [], []
            window_name=raw_window_name.strip()
            window_name=self.app_name_correction(window_name)

            window_sem_node: Optional[SemanticNode] = None
            if not is_browser:
                window_sem_node = SemanticNode(
                    control_type='Window',
                    element_type='window',
                    name=window_name,
                    window_name=window_name,
                )

            self.tree_traversal(node, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=False, is_dialog=False, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=window_sem_node, window_handle=handle)

            # IA2 fallback: Firefox doesn't expose RootWebArea via UIA, so the traversal
            # above finds no DOM content. If this is a browser window and UIA gave us no
            # DOM, walk the IAccessible tree (MSAA / IA2) instead.
            if is_browser and use_dom and self.dom is None:
                try:
                    window_box = BoundingBox(
                        left=window_bounding_box.left,
                        top=window_bounding_box.top,
                        right=window_bounding_box.right,
                        bottom=window_bounding_box.bottom,
                        width=window_bounding_box.width(),
                        height=window_bounding_box.height(),
                    )
                    ia2_t0 = perf_counter()
                    ia2_result = ia2_traversal.traverse_window(
                        hwnd=handle,
                        window_name=window_name,
                        window_bounding_box=window_box,
                    )
                    ia2_ms = (perf_counter() - ia2_t0) * 1000
                    if ia2_result:
                        # traverse_window() already walked the whole IAccessible tree before
                        # returning, so this can't bound traversal time — but it still caps
                        # how much of the result gets appended/serialized.
                        remaining = self.element_budget.remaining
                        capped_interactive = ia2_result.interactive_nodes[:remaining]
                        remaining_after_interactive = max(0, remaining - len(capped_interactive))
                        capped_informative = ia2_result.informative_nodes[:remaining_after_interactive]
                        if (
                            len(capped_interactive) < len(ia2_result.interactive_nodes)
                            or len(capped_informative) < len(ia2_result.informative_nodes)
                        ):
                            self.element_budget.truncated = True
                        self.element_budget.try_consume(len(capped_interactive) + len(capped_informative))
                        dom_interactive_nodes.extend(capped_interactive)
                        dom_informative_nodes.extend(capped_informative)
                        # Pin the bbox to the FIRST Firefox window walked (the active
                        # one — it's first in windows_handles). Subsequent windows
                        # contribute nodes but mustn't clobber the active window's bbox.
                        if not self.dom_is_ia2:
                            self.dom_bounding_box = ia2_result.dom_bounding_box or window_box
                            self.dom_is_ia2 = True
                        logger.info(
                            "IA2 fallback for '%s' produced %d interactive / %d informative nodes in %.1fms",
                            window_name,
                            len(ia2_result.interactive_nodes),
                            len(ia2_result.informative_nodes),
                            ia2_ms,
                        )
                except Exception as e:
                    logger.warning("IA2 fallback failed for '%s' (handle %#x): %s", window_name, handle, e)

            logger.debug(f'Window name:{window_name}')
            logger.debug(f'Interactive nodes:{len(interactive_nodes)}')
            if is_browser:
                logger.debug(f'DOM interactive nodes:{len(dom_interactive_nodes)}')
                logger.debug(f'DOM informative nodes:{len(dom_informative_nodes)}')
            logger.debug(f'Scrollable nodes:{len(scrollable_nodes)}')

            if not is_browser and window_sem_node is not None:
                # tree_traversal visits reversed(children) for native apps — fix ordering now
                _reverse_children_order(window_sem_node)
            elif is_browser:
                # Build browser window semantic tree post-hoc from flat DOM lists
                window_sem_node = SemanticNode(
                    control_type='Window',
                    element_type='window',
                    name=window_name,
                    window_name=window_name,
                )
                for n in dom_interactive_nodes:
                    window_sem_node.add_child(SemanticNode(
                        control_type=n.control_type,
                        element_type='interactive',
                        name=n.name,
                        window_name=n.window_name,
                        center=n.center,
                        bounding_box=n.bounding_box,
                        metadata=dict(n.metadata),
                    ))
                for text_node in dom_informative_nodes:
                    if text_node.text:
                        window_sem_node.add_child(SemanticNode(
                            control_type='Text',
                            element_type='informative',
                            name=text_node.text,
                            window_name=window_name,
                        ))

            if use_dom:
                if is_browser:
                    return (order_top_layer_first(dom_interactive_nodes), order_top_layer_first(scrollable_nodes), dom_informative_nodes, window_sem_node)
                else:
                    return ([], [], [], None)
            else:
                interactive_nodes.extend(dom_interactive_nodes)
                return (order_top_layer_first(interactive_nodes), order_top_layer_first(scrollable_nodes), dom_informative_nodes, window_sem_node)
        except COMError as e:
            uia_exc = from_com_error(e)
            if isinstance(uia_exc, UIADeadElementError):
                logger.debug(f"Window {handle:#x} is no longer accessible (dead element)")
            else:
                logger.error(f"UIA error for handle {handle:#x}: {uia_exc}")
            raise uia_exc from e
        except Exception as e:
            logger.error(f"Error getting nodes for handle {handle}: {e}")
            raise

    def get_subtree_state(self, root_control, window_handle: int) -> TreeState:
        """Capture only the subtree under one element (issue #18 drill-down).

        Runs the same native traversal get_nodes uses for a whole window,
        rooted at an arbitrary live element instead of a window handle, so
        the subtree's nodes carry the same identity evidence (RuntimeId,
        AutomationId, window handle) as a full capture and their refs can
        extend the parent snapshot's registry. The browser/DOM path is not
        entered: a drill-down observes the native UIA subtree.

        COM failures are converted with from_com_error before they leave
        this method — the same treatment get_nodes gives a whole window
        (issue #33). The drill path previously had no conversion at all:
        the root element is re-acquired live (not born cached like the
        elements of a window capture), so when the provider reports it
        unavailable — UIA_E_ELEMENTNOTAVAILABLE, 0x80040201, the code
        whose shared message text reads "An event was unable to invoke
        any of the subscribers" — the raw COMError escaped the tree
        service untouched. Callers now always see a typed UIAException.
        """
        try:
            return self._get_subtree_state(root_control, window_handle)
        except COMError as e:
            uia_exc = from_com_error(e)
            if isinstance(uia_exc, UIADeadElementError):
                logger.debug(
                    "Drill-down root is no longer available (dead element): %s",
                    uia_exc,
                )
            else:
                logger.error("UIA error in drill-down capture: %s", uia_exc)
            raise uia_exc from e

    def _get_subtree_state(self, root_control, window_handle: int) -> TreeState:
        self.dom = None
        self.dom_bounding_box = None
        self.dom_is_ia2 = False
        self.element_budget = TreeElementBudget(resolve_max_tree_elements())
        start_time = perf_counter()

        root_control, element_cache_req, children_cache_req = _prepare_snapshot_cache(
            root_control
        )

        window_name = ""
        try:
            window_control = ControlFromHandle(window_handle)
            if window_control is not None:
                window_name = self.app_name_correction(window_control.Name.strip())
        except Exception:
            window_name = ""
        root_name = ""
        try:
            root_name = (
                root_control.CachedName
                if getattr(root_control, "_snapshot_cached", False) is True
                else root_control.Name
            ).strip()
        except Exception:
            root_name = ""
        if not window_name:
            window_name = root_name

        window_bounding_box = (
            root_control.CachedBoundingRectangle
            if getattr(root_control, "_snapshot_cached", False) is True
            else root_control.BoundingRectangle
        )
        root_control_type = (
            root_control.CachedLocalizedControlType
            if getattr(root_control, "_snapshot_cached", False) is True
            else root_control.LocalizedControlType
        )
        root_sem_node = SemanticNode(
            control_type=root_control_type.title(),
            element_type="window" if isinstance(root_control, WindowControl) else "structural",
            name=root_name,
            window_name=window_name,
        )
        interactive_nodes: list[TreeElementNode] = []
        scrollable_nodes: list[ScrollElementNode] = []
        dom_interactive_nodes: list[TreeElementNode] = []
        dom_informative_nodes: list[TextElementNode] = []
        self.tree_traversal(
            root_control, window_bounding_box, window_name, False,
            interactive_nodes, scrollable_nodes, dom_interactive_nodes,
            dom_informative_nodes, is_dom=False, is_dialog=False,
            element_cache_req=element_cache_req,
            children_cache_req=children_cache_req,
            current_semantic_node=root_sem_node,
            window_handle=window_handle,
        )
        _reverse_children_order(root_sem_node)
        interactive_nodes.extend(dom_interactive_nodes)
        interactive_nodes = order_top_layer_first(interactive_nodes)
        scrollable_nodes = order_top_layer_first(scrollable_nodes)
        root_box = BoundingBox(
            left=window_bounding_box.left,
            top=window_bounding_box.top,
            right=window_bounding_box.right,
            bottom=window_bounding_box.bottom,
            width=window_bounding_box.width(),
            height=window_bounding_box.height(),
        )
        end_time = perf_counter()
        return TreeState(
            status=True,
            root_node=TreeElementNode(
                bounding_box=root_box,
                center=root_box.get_center(),
                name=root_name,
                control_type=root_sem_node.control_type,
                window_name=window_name,
                metadata={},
                runtime_id=_runtime_identity(root_control),
                window_handle=window_handle,
            ),
            dom_node=None,
            interactive_nodes=interactive_nodes,
            scrollable_nodes=scrollable_nodes,
            dom_informative_nodes=dom_informative_nodes,
            capture_sec=end_time - start_time,
            semantic_tree_root=root_sem_node,
            truncated=self.element_budget.truncated,
            element_limit=self.element_budget.limit,
        )

    def on_focus_change(self, sender: Any):
        """Handle focus change events."""
        # Debounce duplicate events
        current_time = perf_counter()
        element = Control.CreateControlFromElement(sender)
        runtime_id=element.GetRuntimeId()
        event_key = tuple(runtime_id)
        if hasattr(self, '_last_focus_event') and self._last_focus_event:
            last_key, last_time = self._last_focus_event
            if last_key == event_key and (current_time - last_time) < 1.0:
                return None
        self._last_focus_event = (event_key, current_time)

        try:
            logger.debug(f"[WatchDog] Focus changed to: '{element.Name}' ({element.ControlTypeName})")
        except Exception:
            pass
