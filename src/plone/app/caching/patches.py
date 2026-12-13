"""Tell ``dependencies`` about each search in, and each change of, the catalog.

These belong in ``Products.CMFPlone.CatalogTool`` itself, as events.  Until
then the methods are wrapped here.
"""

from plone.app.caching import dependencies
from plone.app.uuid import utils as uuid_utils
from Products.CMFCore.utils import getToolByName
from Products.CMFDynamicViewFTI.browserdefault import BrowserDefaultMixin
from Products.CMFPlone.CatalogTool import CatalogTool

import functools

try:
    from plone.app.caching import portlets
except ImportError:
    # A site without plone.app.portlets.
    portlets = None


try:
    from plone.restapi.services.navroot.get import Navroot
except ImportError:
    # A site without plone.restapi.
    Navroot = None


def _merge(query, kw):
    merged = dict(query) if isinstance(query, dict) else {}
    merged.update(kw)
    return merged


def _wrap_search(original):
    @functools.wraps(original)
    def wrapper(self, query=None, *args, **kw):
        dependencies.record_search(_merge(query, kw))
        return original(self, query, *args, **kw)

    return wrapper


def _wrap_change(original, get_path):
    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        if not dependencies.is_enabled():
            return original(self, *args, **kw)
        path = get_path(*args, **kw)
        before = dependencies.Item(self, path)
        result = original(self, *args, **kw)
        after = dependencies.Item(self, path)
        if before.exists or after.exists:
            dependencies.expire_change(path, before, after)
        return result

    return wrapper


def _catalog_object_path(object, uid=None, *args, **kw):
    return uid if uid else "/".join(object.getPhysicalPath())


def _uncatalog_object_path(uid, *args, **kw):
    return uid


def _wrap_uuid(original):
    """This looks in the index, without a search."""

    @functools.wraps(original)
    def wrapper(uuid):
        dependencies.record_search({"UID": uuid})
        return original(uuid)

    return wrapper


def _wrap_display(original):
    """Another view or default page: not in the catalog."""

    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        path = "/".join(self.getPhysicalPath())
        names = {self.getDefaultPage()}
        result = original(self, *args, **kw)
        names.add(self.getDefaultPage())
        catalog = getToolByName(self, "portal_catalog")
        names = names - {None} if len(names) > 1 else ()
        dependencies.expire_display(catalog, path, names)
        return result

    return wrapper


def _wrap_navroot(original):
    """Each page for Volto contains the complete home page.

    Nothing shows the teasers and links on it: those are no relations of the
    page.  Its title is, for that the page has the label ``a`` of the home page.
    """

    @functools.wraps(original)
    def wrapper(self, *args, **kw):
        with dependencies.not_recorded():
            return original(self, *args, **kw)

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
    _patch(CatalogTool, "unrestrictedSearchResults", _wrap_search)
    _patch(CatalogTool, "catalog_object", _wrap_change, _catalog_object_path)
    _patch(CatalogTool, "uncatalog_object", _wrap_change, _uncatalog_object_path)
    _patch(BrowserDefaultMixin, "setLayout", _wrap_display)
    _patch(BrowserDefaultMixin, "setDefaultPage", _wrap_display)
    _patch(uuid_utils, "uuidToPhysicalPath", _wrap_uuid)
    if Navroot is not None:
        _patch(Navroot, "__call__", _wrap_navroot)
    if portlets is not None:
        portlets.patch(_patch)
