"""Tell ``dependencies`` about each search in, and each change of, the catalog.

These belong in ``Products.CMFPlone.CatalogTool`` itself, as events.  Until
then the methods are wrapped here.
"""

from plone.app.caching import dependencies
from Products.CMFDynamicViewFTI.browserdefault import BrowserDefaultMixin
from Products.CMFPlone.CatalogTool import CatalogTool
from Products.ZCatalog.CatalogBrains import AbstractCatalogBrain

import functools

try:
    from plone.app.caching import portlets
except ImportError:
    # A site without plone.app.portlets.
    portlets = None


def _merge(query, kw):
    merged = dict(query) if isinstance(query, dict) else {}
    merged.update(kw)
    return merged


def _wrap_search(original, unrestricted=False):
    @functools.wraps(original)
    def wrapper(self, query=None, *args, **kw):
        dependencies.record_search(_merge(query, kw), unrestricted)
        return original(self, query, *args, **kw)

    return wrapper


def _wrap_change(original, get_path):
    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        if not dependencies.is_enabled():
            return original(self, *args, **kw)
        path = get_path(*args, **kw)
        before = dependencies.Snapshot(self, path)
        result = original(self, *args, **kw)
        after = dependencies.Snapshot(self, path)
        if before.exists or after.exists:
            dependencies.expire_change(path, before, after)
        return result

    return wrapper


def _catalog_object_path(object, uid=None, *args, **kw):
    return uid if uid else "/".join(object.getPhysicalPath())


def _uncatalog_object_path(uid, *args, **kw):
    return uid


def _wrap_get_object(original, unrestricted=False):
    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        portal_type = getattr(self, "portal_type", None)
        dependencies.record_object(self.getPath(), portal_type, unrestricted)
        return original(self, *args, **kw)

    return wrapper


def _wrap_display(original):
    """Another view or default page: not in the catalog."""

    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        result = original(self, *args, **kw)
        dependencies.expire_object(
            "/".join(self.getPhysicalPath()), getattr(self, "portal_type", None)
        )
        return result

    return wrapper


def _patch(class_, name, wrap, *args):
    original = getattr(class_, name)
    if getattr(original, "_plone_app_caching", False):
        return
    wrapper = wrap(original, *args)
    wrapper._plone_app_caching = True
    setattr(class_, name, wrapper)


def apply():
    _patch(CatalogTool, "searchResults", _wrap_search)
    _patch(CatalogTool, "search", _wrap_search)
    _patch(CatalogTool, "unrestrictedSearchResults", _wrap_search, True)
    _patch(CatalogTool, "catalog_object", _wrap_change, _catalog_object_path)
    _patch(CatalogTool, "uncatalog_object", _wrap_change, _uncatalog_object_path)
    _patch(AbstractCatalogBrain, "getObject", _wrap_get_object)
    _patch(AbstractCatalogBrain, "_unrestrictedGetObject", _wrap_get_object, True)
    _patch(BrowserDefaultMixin, "setLayout", _wrap_display)
    _patch(BrowserDefaultMixin, "setDefaultPage", _wrap_display)
    if portlets is not None:
        portlets.patch(_patch)
