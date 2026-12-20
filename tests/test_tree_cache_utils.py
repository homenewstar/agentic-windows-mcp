from _ctypes import COMError
from unittest.mock import MagicMock

from agentic_windows_mcp.tree.cache_utils import CachedControlHelper


UIA_E_ELEMENTNOTAVAILABLE = -2147220991


def _cache_request():
    request = MagicMock()
    clone = MagicMock()
    request.Clone.return_value = clone
    clone.check_request = object()
    return request


def _stale_element_error():
    return COMError(
        UIA_E_ELEMENTNOTAVAILABLE,
        "An event was unable to invoke any of the subscribers",
        (None, None, None, 0, None),
    )


def test_unavailable_element_skips_regular_children_fallback():
    node = MagicMock()
    node.Element.BuildUpdatedCache.side_effect = _stale_element_error()

    children = CachedControlHelper.get_cached_children(node, _cache_request())

    assert children == []
    node.GetChildren.assert_not_called()


def test_unavailable_element_during_fallback_is_pruned():
    node = MagicMock()
    node.Element.BuildUpdatedCache.side_effect = RuntimeError("cache provider failed")
    node.GetChildren.side_effect = _stale_element_error()

    children = CachedControlHelper.get_cached_children(node, _cache_request())

    assert children == []


def test_unexpected_cache_failure_still_uses_regular_children():
    node = MagicMock()
    expected = [MagicMock(), MagicMock()]
    node.Element.BuildUpdatedCache.side_effect = RuntimeError("cache provider failed")
    node.GetChildren.return_value = expected

    assert CachedControlHelper.get_cached_children(node, _cache_request()) == expected


# ---------------------------------------------------------------------------
# Issue #43 item 1 — one subtree cache request per top-level window
# ---------------------------------------------------------------------------

import pytest

from agentic_windows_mcp.tree import cache_utils
from agentic_windows_mcp.tree.cache_utils import (
    SNAPSHOT_CACHE_PATTERNS,
    SNAPSHOT_CACHE_PROPERTIES,
    CacheRequestFactory,
)
from agentic_windows_mcp.uia import PatternId, PropertyId, TreeScope
from agentic_windows_mcp.uia.exceptions import UIATimeoutError


class _FakeCacheRequest:
    instances = []

    def __init__(self):
        self.TreeScope = None
        self.properties = []
        self.patterns = []
        self.check_request = object()
        type(self).instances.append(self)

    def AddProperty(self, property_id):
        self.properties.append(property_id)

    def AddPattern(self, pattern_id):
        self.patterns.append(pattern_id)

    def Clone(self):
        clone = _FakeCacheRequest()
        clone.TreeScope = self.TreeScope
        clone.properties = list(self.properties)
        clone.patterns = list(self.patterns)
        return clone


def test_snapshot_cache_is_one_subtree_request_without_values(monkeypatch):
    _FakeCacheRequest.instances = []
    monkeypatch.setattr(cache_utils, "CacheRequest", _FakeCacheRequest)

    snapshot = CacheRequestFactory.create_snapshot_cache()
    legacy = CacheRequestFactory.create_tree_traversal_cache()

    assert snapshot.TreeScope == TreeScope.TreeScope_Subtree
    assert legacy.TreeScope == (
        TreeScope.TreeScope_Element | TreeScope.TreeScope_Children
    )
    # The fallback exposes exactly the same cached data as the one-request
    # path; only the scope (and therefore the number of builds) differs.
    assert snapshot.properties == legacy.properties == list(SNAPSHOT_CACHE_PROPERTIES)
    assert snapshot.patterns == legacy.patterns == list(SNAPSHOT_CACHE_PATTERNS)
    # Identity evidence and the password flag are cached...
    for required in (
        PropertyId.RuntimeIdProperty,
        PropertyId.AutomationIdProperty,
        PropertyId.NameProperty,
        PropertyId.ControlTypeProperty,
        PropertyId.NativeWindowHandleProperty,
        PropertyId.ProcessIdProperty,
        PropertyId.IsPasswordProperty,
        PropertyId.HelpTextProperty,
    ):
        assert required in snapshot.properties
    # ...but no field value ever is: neither ValuePattern.Value nor the
    # LegacyIAccessible value may be pulled into the cache, because the
    # cache is built before traversal knows which fields are passwords.
    assert PropertyId.ValueValueProperty not in snapshot.properties
    assert PropertyId.LegacyIAccessibleValueProperty not in snapshot.properties
    assert PatternId.ValuePattern not in snapshot.patterns


class _FakeElementArray:
    def __init__(self, elements):
        self._elements = elements
        self.Length = len(elements)

    def GetElement(self, index):
        return self._elements[index]


class _FakeRawElement:
    def __init__(self, name, children=()):
        self.name = name
        self.children = list(children)
        self.build_updated_cache_calls = 0
        self.get_cached_children_calls = 0

    def GetCachedChildren(self):
        self.get_cached_children_calls += 1
        return _FakeElementArray(self.children)

    def BuildUpdatedCache(self, _request):
        self.build_updated_cache_calls += 1
        raise AssertionError("descendants must not rebuild the cache")


class _FakeControl:
    def __init__(self, raw):
        self.Element = raw
        self.build_updated_cache_calls = 0

    def BuildUpdatedCache(self, _request):
        self.build_updated_cache_calls += 1
        return _FakeControl(self.Element)


def test_snapshot_cache_walks_descendants_with_one_build(monkeypatch):
    leaf = _FakeRawElement("leaf")
    branch = _FakeRawElement("branch", [leaf])
    root_raw = _FakeRawElement("root", [branch])
    wrappers = {}

    def create_control(raw):
        return wrappers.setdefault(id(raw), _FakeControl(raw))

    monkeypatch.setattr(
        cache_utils.Control, "CreateControlFromElement", staticmethod(create_control)
    )
    root = _FakeControl(root_raw)
    request = MagicMock()

    cached_root, snapshot_cached = CachedControlHelper.build_snapshot_cache(root, request)
    children = CachedControlHelper.get_cached_children(cached_root, request)
    grandchildren = CachedControlHelper.get_cached_children(children[0], request)

    assert snapshot_cached is True
    assert root.build_updated_cache_calls == 1
    assert [child.Element.name for child in children] == ["branch"]
    assert [child.Element.name for child in grandchildren] == ["leaf"]
    assert children[0]._snapshot_cached is True
    assert grandchildren[0]._snapshot_cached is True
    # The one root build is the only cache build in the whole walk.
    assert branch.build_updated_cache_calls == 0
    assert leaf.build_updated_cache_calls == 0
    assert root_raw.get_cached_children_calls == 1
    assert branch.get_cached_children_calls == 1


def test_snapshot_cache_generic_failure_falls_back_to_legacy():
    root = MagicMock()
    root.BuildUpdatedCache.side_effect = RuntimeError("provider rejected subtree")

    returned, snapshot_cached = CachedControlHelper.build_snapshot_cache(
        root, MagicMock()
    )

    assert returned is root
    assert snapshot_cached is False


@pytest.mark.parametrize(
    "error",
    [
        _stale_element_error(),
        UIATimeoutError(-2147220992),
    ],
)
def test_snapshot_cache_dead_or_timeout_root_does_not_fallback(error):
    root = MagicMock()
    root.BuildUpdatedCache.side_effect = error

    with pytest.raises(type(error)):
        CachedControlHelper.build_snapshot_cache(root, MagicMock())
