"""
UIA Caching Utilities for Performance Optimization

This module provides utilities for implementing UI Automation caching
to reduce cross-process COM calls during tree traversal.
"""

from _ctypes import COMError

from agentic_windows_mcp.uia import (
    CacheRequest,
    PropertyId,
    PatternId,
    TreeScope,
    Control,
    UIADeadElementError,
    from_com_error,
    is_timeout_exception,
)
from typing import Optional, Any
import logging

logger = logging.getLogger(__name__)


def is_uia_dead_element_error(error: BaseException) -> bool:
    """Return True for UIA failures that mean the element no longer exists."""
    if isinstance(error, UIADeadElementError):
        return True
    if isinstance(error, COMError):
        return isinstance(from_com_error(error), UIADeadElementError)
    return False


# Properties fetched for every element in a snapshot.  This is deliberately a
# closed list: traversal reads these values from the cache, while anything not
# listed here remains a live read at its call site.  In particular neither
# ValuePattern.Value nor LegacyIAccessible.Value is cached.  A field's value is
# read live only after CachedIsPassword has proved it is not a password field,
# so a secret is never pulled into the snapshot cache merely to be discarded.
SNAPSHOT_CACHE_PROPERTIES = (
    # Identity and basic classification.  RuntimeId is the exact element
    # identity used by strict ref resolution; AutomationId/name/control type
    # are the rest of that predicate, and the native handle/process id pin the
    # owning window without another round-trip.
    PropertyId.NameProperty,
    PropertyId.AutomationIdProperty,
    PropertyId.LocalizedControlTypeProperty,
    PropertyId.AcceleratorKeyProperty,
    PropertyId.ClassNameProperty,
    PropertyId.ControlTypeProperty,
    PropertyId.RuntimeIdProperty,
    PropertyId.NativeWindowHandleProperty,
    PropertyId.ProcessIdProperty,
    PropertyId.IsContentElementProperty,
    PropertyId.FrameworkIdProperty,
    PropertyId.ClickablePointProperty,
    # State used for visibility and interaction checks.
    PropertyId.IsEnabledProperty,
    PropertyId.IsOffscreenProperty,
    PropertyId.IsControlElementProperty,
    PropertyId.HasKeyboardFocusProperty,
    PropertyId.IsKeyboardFocusableProperty,
    PropertyId.IsPasswordProperty,
    # Layout and descriptive metadata.
    PropertyId.BoundingRectangleProperty,
    PropertyId.HelpTextProperty,
    # LegacyIAccessible classification (not its Value; see above).
    PropertyId.LegacyIAccessibleRoleProperty,
    PropertyId.LegacyIAccessibleDefaultActionProperty,
    PropertyId.LegacyIAccessibleStateProperty,
    # Pattern state read during traversal.
    PropertyId.ScrollHorizontallyScrollableProperty,
    PropertyId.ScrollVerticallyScrollableProperty,
    PropertyId.ScrollHorizontalScrollPercentProperty,
    PropertyId.ScrollVerticalScrollPercentProperty,
    PropertyId.ExpandCollapseExpandCollapseStateProperty,
    PropertyId.SelectionCanSelectMultipleProperty,
    PropertyId.SelectionIsSelectionRequiredProperty,
    PropertyId.SelectionSelectionProperty,
    PropertyId.SelectionItemIsSelectedProperty,
    PropertyId.SelectionItemSelectionContainerProperty,
    PropertyId.WindowIsModalProperty,
    PropertyId.IsDialogProperty,
    PropertyId.ToggleToggleStateProperty,
    PropertyId.RangeValueValueProperty,
    PropertyId.RangeValueMinimumProperty,
    PropertyId.RangeValueMaximumProperty,
)

SNAPSHOT_CACHE_PATTERNS = (
    PatternId.LegacyIAccessiblePattern,
    PatternId.ScrollPattern,
    PatternId.WindowPattern,
)


class CacheRequestFactory:
    """Factory for the snapshot cache request and its legacy fallback."""

    @staticmethod
    def _create(scope: int) -> CacheRequest:
        cache_request = CacheRequest()
        cache_request.TreeScope = scope
        for property_id in SNAPSHOT_CACHE_PROPERTIES:
            cache_request.AddProperty(property_id)
        for pattern_id in SNAPSHOT_CACHE_PATTERNS:
            cache_request.AddPattern(pattern_id)
        return cache_request

    @staticmethod
    def create_snapshot_cache() -> CacheRequest:
        """Create the one-request cache for a whole top-level window/subtree.

        ``TreeScope_Subtree`` asks UIA to cache the root and every descendant
        in the single ``BuildUpdatedCache`` call made at the root.  Traversal
        then walks ``GetCachedChildren`` recursively instead of issuing a
        fresh cache build for every parent.  The element budget still bounds
        how much of the returned tree is converted into snapshot nodes; it
        cannot bound the provider-side fetch itself, which is the explicit
        trade-off of the one-request design (issue #43 item 1).
        """
        return CacheRequestFactory._create(TreeScope.TreeScope_Subtree)

    @staticmethod
    def create_tree_traversal_cache() -> CacheRequest:
        """Create the legacy element+children request used as a fallback.

        Kept for providers that reject a subtree cache build and for callers
        that explicitly build one element at a time.  It carries exactly the
        same property/pattern set as the snapshot request, so the two paths
        expose equivalent cached data.
        """
        return CacheRequestFactory._create(
            TreeScope.TreeScope_Element | TreeScope.TreeScope_Children
        )


class CachedControlHelper:
    """Helper class for working with cached controls."""

    @staticmethod
    def _wrap_cached_children(element_array, *, snapshot_cached: bool) -> list[Control]:
        children: list[Control] = []
        if not element_array:
            return children
        for i in range(element_array.Length):
            child_control = Control.CreateControlFromElement(element_array.GetElement(i))
            if child_control:
                child_control._is_cached = True
                child_control._snapshot_cached = snapshot_cached
                children.append(child_control)
        return children

    @staticmethod
    def build_snapshot_cache(
        node: Control, cache_request: Optional[CacheRequest] = None
    ) -> tuple[Control, bool]:
        """Build the whole subtree cache at ``node`` in one UIA request.

        Returns ``(root, True)`` when the subtree cache was built.  A generic
        provider failure returns ``(node, False)`` so traversal can fall back
        to the legacy per-parent cache builds with the same property set.
        Dead-element and timeout failures propagate: retrying them through
        the fallback would either resurrect a stale root or pay the same
        provider timeout repeatedly.
        """
        if cache_request is None:
            cache_request = CacheRequestFactory.create_snapshot_cache()
        try:
            cached_node = node.BuildUpdatedCache(cache_request)
        except Exception as e:
            if is_uia_dead_element_error(e) or is_timeout_exception(e):
                raise
            logger.debug("Snapshot subtree cache failed; using legacy cache builds: %s", e)
            return node, False
        cached_node._is_cached = True
        cached_node._snapshot_cached = True
        return cached_node, True

    @staticmethod
    def build_cached_control(node: Control, cache_request: Optional[CacheRequest] = None) -> Control:
        """
        Build a cached version of a control.

        Args:
            node: The control to cache
            cache_request: Optional custom cache request. If None, uses tree traversal cache.

        Returns:
            A control with cached properties, or the original control if caching fails
        """
        if cache_request is None:
            cache_request = CacheRequestFactory.create_tree_traversal_cache()

        try:
            cached_node = node.BuildUpdatedCache(cache_request)
            cached_node._is_cached = True
            cached_node._snapshot_cached = False
            return cached_node
        except Exception as e:
            logger.debug(f"Failed to build cached control: {e}")
            return node

    @staticmethod
    def get_cached_children(node: Control, cache_request: Optional[CacheRequest] = None) -> list[Control]:
        """
        Get children with pre-cached properties.

        When ``node`` came from :meth:`build_snapshot_cache`, its descendants
        are already cached by the single root request, so this only unwraps
        ``GetCachedChildren`` and marks the children as snapshot-cached for
        the next level.  Otherwise it performs the legacy per-parent cache
        build (children scope only, cloned so the shared request is never
        mutated), falling back to uncached children on generic provider
        failure.
        """
        if getattr(node, "_snapshot_cached", False) is True:
            try:
                return CachedControlHelper._wrap_cached_children(
                    node.Element.GetCachedChildren(), snapshot_cached=True
                )
            except Exception as e:
                if is_uia_dead_element_error(e):
                    logger.debug("UIA element is no longer available; pruning stale subtree")
                    return []
                if is_timeout_exception(e):
                    raise
                # The provider claimed a subtree cache but cannot serve the
                # cached children.  Demote this branch to the legacy path
                # rather than silently reporting it childless.
                logger.debug(
                    "Snapshot cached children unavailable; falling back to legacy cache: %s", e
                )
                node._snapshot_cached = False

        if cache_request is None:
            cache_request = CacheRequestFactory.create_tree_traversal_cache()

        # To avoid redundant COM property fetches for the parent node, only
        # the Children scope is needed.  When TreeScope_Element is omitted,
        # BuildUpdatedCache returns a dummy element without valid properties,
        # so use the raw IUIAutomationElement instead of the wrapper.
        req_clone = cache_request.Clone()
        req_clone.TreeScope = TreeScope.TreeScope_Children

        try:
            updated_element = node.Element.BuildUpdatedCache(req_clone.check_request)
            children = CachedControlHelper._wrap_cached_children(
                updated_element.GetCachedChildren(), snapshot_cached=False
            )
            logger.debug(f"Retrieved {len(children)} cached children (newly built)")
            return children
        except Exception as e:
            if is_uia_dead_element_error(e):
                logger.debug("UIA element is no longer available; pruning stale subtree")
                return []
            if is_timeout_exception(e):
                # The provider did not answer; the uncached fallback would wait out the
                # same timeout again (once per child call). Let the window fail now.
                raise

            logger.debug(f"Failed to get cached children, falling back to regular access: {e}")
            try:
                return node.GetChildren()
            except Exception as fallback_error:
                if is_uia_dead_element_error(fallback_error):
                    logger.debug("UIA element died during fallback; pruning stale subtree")
                    return []
                raise
