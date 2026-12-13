"""Cache labels: a page says what it shows, a change says what it is.

A page that is rendered for an anonymous visitor gets a header with labels.  A
caching proxy keeps those with its copy of the page.  After a change Plone sends
the labels of that change, and the proxy expires the pages with one of them.

A label is a letter and a short hash.  The page shows:

``i``  this item;
``c``  the contents of this folder;
``b``  something below this folder, optionally of one type;
``n``  the navigation that starts at this folder, to a depth;
``t``  links to the translations in this group.

And for each folder above the page:

``a``  what pages have from the folders above them: the title in the
       breadcrumbs, the portlets.  For the site: its settings and the theme.

If a related item changes, the page expires; it does not matter which field
changed.  Only ``n`` and ``a``, which are on many pages, need a change of the
structure: of something that the catalog returns for the item.

Views and templates need no changes: each search in the catalog is recorded
while the page is rendered.
"""

from Acquisition import aq_base
from Acquisition import aq_inner
from Acquisition import aq_parent
from contextlib import contextmanager
from hashlib import blake2b
from plone.app.caching.interfaces import IPloneCacheSettings
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.cachepurging.utils import getURLsToPurge
from plone.cachepurging.utils import isCachePurgingEnabled
from plone.registry.interfaces import IRegistry
from Products.CMFCore.interfaces import ICatalogTool
from zope.annotation.interfaces import IAnnotations
from zope.component import queryUtility
from zope.component.hooks import getSite
from zope.globalrequest import getRequest

import base64
import logging
import threading
import transaction

logger = logging.getLogger("plone.app.caching")

# RFC 9875, HTTP Cache Groups.  Our labels are the groups.
HEADER = "Cache-Groups"
INVALIDATION_HEADER = "Cache-Group-Invalidation"
# For changes outside a request, and for proxies that the request does not go
# through: a PURGE of this path, with the labels after it.
PURGE_VIEW = "/@@purge-labels/"
ANNOTATION = "plone.app.caching.labels"

# About 350 bytes.  A normal page has 5 to 10.
MAX_PAGE_LABELS = 32
# For the response to a change.  Varnish has a limit of 8 KB for one header.
# With more labels, only the PURGE requests have them.
MAX_HEADER_LABELS = 400
MAX_LABELS_PER_PURGE = 100
# A search for more content types than this is one for all types.
MAX_TYPES = 4

# A page can be rendered with the old content while the change is committed, and
# reach the proxy after the labels have expired.  With ZEO or RelStorage another
# instance can have the old content for a moment too.  So the labels are sent
# again after this many seconds; 0 for not.  Not 5: that is when Varnish closes
# an idle connection, and a purge at that moment gets lost.
REPEAT_AFTER = 7

# Sent with every change.  For a page with too many labels, in Volto as well.
ANY_CHANGE = "any"

# In the catalog, but not part of the structure.
CHANGES_WITH_EVERY_SAVE = frozenset(
    [
        "ModificationDate",
        "commentators",
        "getObjSize",
        "last_comment_date",
        "modified",
        "total_comments",
    ]
)


def label(kind, *key):
    """Safe in a header and in a URL.  With equal hashes more pages expire."""
    key = "|".join(map(str, key)).encode("utf-8", "surrogateescape")
    digest = blake2b(key, digest_size=5).digest()
    return kind + base64.b32encode(digest).decode("ascii").lower()[:6]


def site_path():
    site = getSite()
    return None if site is None else "/".join(site.getPhysicalPath())


def lineage(path, site):
    """The path and all above it, up to and including the site."""
    while path.startswith(site + "/"):
        yield path
        path = path.rpartition("/")[0]
    yield site


def _setting(name, default=None):
    registry = queryUtility(IRegistry)
    return default if registry is None else registry.get(name, default)


def menu_depth():
    return max(_setting("plone.navigation_depth") or 1, 1)


def menu_types():
    return set(_setting("plone.displayed_types") or ())


def _values(query, name):
    """What a search asks of an index, or nothing for all values."""
    value = query.get(name)
    if isinstance(value, dict):
        value = None if value.get("not") else value.get("query")
    if not isinstance(value, (list, tuple, set, frozenset)):
        value = [value]
    return [str(item) for item in value if item]


def _is_navigation(query, types):
    """The menu, the navigation portlet, the sitemap."""
    return (
        bool(types)
        and menu_types().issuperset(types)
        and (query.get("exclude_from_nav") is False or "is_default_page" in query)
    )


def _paths(query, site):
    """Yield ``(path, depth)`` for each part of the site; depth -1 is all."""
    options = query.get("path")
    if not isinstance(options, dict):
        options = {}
    try:
        depth = int(options.get("depth", -1))
    except (TypeError, ValueError):
        depth = -1
    paths = {"/" + path.strip("/") for path in _values(query, "path")} or {site}
    if options.get("navtree"):
        # As in the index: the children of each folder on the way to the path.
        # ``navtree_start`` leaves out the first ones.
        depth = 1 if depth < 0 else depth
        start = options.get("navtree_start") or 0
        for path in tuple(paths):
            paths.update(p for p in lineage(path, site) if p.count("/") >= start)
    for path in paths:
        if path == "/" or site.startswith(path + "/"):
            yield site, -1
        else:
            # Also outside the site, for instance with a URL for a path: that
            # finds nothing.
            yield path, depth


#
# A page
#


def labels_of_search(query, site):
    """What a page shows with a search in the catalog of the site at ``site``."""
    if set(query) == {"UID"} and not isinstance(query["UID"], dict):
        # Plone looks for the UID ``None`` too: that is not a page.
        return {label("i", uid) for uid in _values(query, "UID")}
    for name, kind in (("UID", "i"), ("TranslationGroup", "t")):
        values = _values(query, name)
        if values:
            return {label(kind, value) for value in values}
    types = _values(query, "portal_type")
    interfaces = _values(query, "object_provides")
    if not types and len(interfaces) == 1:
        # A change has no label for each interface and each folder above it.
        return {label("b", site, interfaces[0])}
    navigation = _is_navigation(query, types)
    if len(types) > MAX_TYPES or "getObjPositionInParent" in _values(query, "sort_on"):
        # When the order changes, the types of the items are not known.
        types = []
    labels = set()
    for path, depth in _paths(query, site):
        if depth == 0:
            labels.add(label("i", path))
        elif navigation and 0 < depth <= menu_depth():
            labels.add(label("n", path, depth))
        elif depth == 1:
            labels.add(label("c", path))
        else:
            labels.update(label("b", path, kind) for kind in types or [""])
    return labels


def labels_of_references(context):
    """Links and images in its texts, and related items.

    From the relation catalog: Plone keeps a text with its links in memory, so
    not each page with that text looks them up.
    """
    try:
        from zc.relation.interfaces import ICatalog
        from zope.intid.interfaces import IIntIds
    except ImportError:
        return set()
    catalog, intids = queryUtility(ICatalog), queryUtility(IIntIds)
    source = None if intids is None else intids.queryId(context)
    if catalog is None or source is None:
        return set()
    content = queryUtility(ICatalogTool)
    return {
        label("i", Item(content, intids.refs[target].path).uid)
        for target in catalog.findValueTokens("to_id", {"from_id": source})
        if target in intids.refs
    }


def has_neighbours(parent):
    """Do the items in this folder link to the previous and the next one?"""
    try:
        from plone.app.dexterity.behaviors.nextprevious import INextPreviousProvider
    except ImportError:
        return False
    provider = INextPreviousProvider(parent, None)
    return provider is not None and provider.enabled


def is_enabled():
    registry = queryUtility(IRegistry)
    if registry is None:
        return False
    settings = registry.forInterface(IPloneCacheSettings, check=False)
    return bool(getattr(settings, "cacheLabels", False))


def recorder(request=None):
    """The set with the labels of the current page, or None."""
    request = getRequest() if request is None else request
    annotations = IAnnotations(request, None)
    if annotations is None:
        return None
    if ANNOTATION not in annotations:
        on = request.get("REQUEST_METHOD") in ("GET", "HEAD") and is_enabled()
        annotations[ANNOTATION] = set() if on else None
    return annotations[ANNOTATION]


def record_search(query):
    shown, site = recorder(), site_path()
    if shown is not None and site is not None:
        shown |= labels_of_search(query, site)


@contextmanager
def not_recorded():
    """For a part of the response that a visitor does not see."""
    shown = recorder()
    before = set(shown or ())
    try:
        yield
    finally:
        if shown is not None:
            shown.intersection_update(before)


def labels_of_page(request, context):
    """The labels of a page, sorted, or None when labels are not enabled."""
    shown, site = recorder(request), site_path()
    if shown is None or site is None:
        return None
    own = {label("a", site)}
    if getattr(aq_base(context), "getPhysicalPath", None) is not None:
        path = "/".join(context.getPhysicalPath())
        own.add(label("i", path))
        own.update(label("a", base) for base in lineage(path, site) if base != path)
        shown = shown | labels_of_references(context)
        # Not from the search: plone.app.multilingual keeps the result in memory.
        group = Item(queryUtility(ICatalogTool), path).group
        if group:
            shown.add(label("t", group))
        if path != site and has_neighbours(aq_parent(aq_inner(context))):
            shown.add(label("c", path.rpartition("/")[0]))
    if len(own | shown) > MAX_PAGE_LABELS:
        shown = {ANY_CHANGE}
    return sorted(own | shown)


def labels_of_missing_page(request):
    """The labels of a 404: the first things in the address that do not exist."""
    site, catalog = site_path(), queryUtility(ICatalogTool)
    if recorder(request) is None or site is None or catalog is None:
        return None
    try:
        # Not the objects that were found: those can be acquired.
        path = "/".join(request.physicalPathFromURL(request["ACTUAL_URL"]))
    except ValueError:
        return None
    path = path.replace("/++api++", "", 1).rstrip("/")
    if not path.startswith(site + "/"):
        return None
    missing = [p for p in lineage(path, site) if catalog._catalog.uids.get(p) is None]
    return sorted(label("i", p) for p in missing[-5:])


#
# A change
#


class Item:
    """What the catalog knows of an item."""

    def __init__(self, catalog, path):
        catalog = catalog._catalog
        rid = catalog.uids.get(path)
        self.exists = rid is not None
        data = catalog.getMetadataForRID(rid) if self.exists else {}

        def index(name):
            if self.exists and name in catalog.indexes:
                return catalog.getIndex(name).getEntryForObject(rid, None)

        # May an anonymous visitor see this item in a search?
        self.public = "Anonymous" in (index("allowedRolesAndUsers") or ())
        self.uid = data.get("UID")
        self.group = index("TranslationGroup") or None
        # Missing.Value for what has no type.
        self.type = str(data.get("portal_type") or "")
        self.interfaces = set(index("object_provides") or ())
        self.in_navigation = self.public and not data.get("exclude_from_nav")
        ignore = set(CHANGES_WITH_EVERY_SAVE)
        if data.get("Date") == data.get("ModificationDate"):
            # Not published yet.
            ignore.add("Date")
        self.structure = {k: v for k, v in data.items() if k not in ignore}
        self.structure["public"] = self.public


def labels_of_item(path, site, *versions):
    """The item itself, and the listings that it can be in."""
    labels = {label("i", path)}
    for item in versions:
        labels.add(label("i", item.uid))
    if any(item.public for item in versions):
        labels.add(label("c", path.rpartition("/")[0]))
        for item in versions:
            labels.update(label("b", site, name) for name in item.interfaces)
            for base in lineage(path, site):
                labels.update((label("b", base, ""), label("b", base, item.type)))
    return labels


def labels_of_navigation(path, site):
    """The menus that the item at ``path`` can be in."""
    return {
        label("n", base, depth)
        for distance, base in enumerate(lineage(path, site))
        for depth in range(max(distance, 1), menu_depth() + 1)
    }


def expire_change(path, before, after):
    site = site_path()
    if site is None:
        return
    labels = labels_of_item(path, site, before, after)
    if (before.public, before.group) != (after.public, after.group):
        # An edit does not change the translations.  Only their links to this
        # page do, when it comes, goes, or moves.
        groups = {before.group, after.group} - {None}
        labels.update(label("t", group) for group in groups)
    if before.structure != after.structure:
        labels.add(label("a", path))
        types = {item.type for item in (before, after) if item.in_navigation}
        if types & menu_types():
            labels |= labels_of_navigation(path, site)
    expire(labels)


def expire_display(catalog, path, names):
    """Another view or default page: that is not in the catalog.

    ``names``: the default pages before and after.
    """
    item, site = Item(catalog, path), site_path()
    if site is None:
        return
    labels = labels_of_item(path, site, item)
    for name in names:
        # The navigation leaves out default pages.
        labels.add(label("i", f"{path}/{name}"))
        labels |= labels_of_navigation(f"{path}/{name}", site)
    expire(labels)


def added_or_removed(path):
    """The next change of the folder at ``path`` is not one of its order."""
    _not_ordered().add(path)


def _not_ordered():
    key = "plone.app.caching.not_ordered"
    current = transaction.get()
    try:
        return current.data(key)
    except KeyError:
        paths = set()
        current.set_data(key, paths)
        return paths


def expire_order(path):
    """The order of the items in the folder at ``path`` changed."""
    if path in _not_ordered():
        _not_ordered().remove(path)
        return
    site = site_path()
    if site is None:
        return
    labels = {label("c", path)} | labels_of_navigation(path + "/*", site)
    expire(labels | {label("b", base, "") for base in lineage(path, site)})


def expire_below(path):
    """Something changed that is on the page at ``path`` and all below it."""
    expire({label("i", path), label("a", path)})


def expire_site():
    """The theme or a setting changed: every page may look different."""
    site = site_path()
    if site is not None:
        expire({label("a", site)})


class Pending:
    """The labels to expire when the current transaction is committed."""

    key = "plone.app.caching.pending"

    def __init__(self, proxies):
        self.proxies = proxies
        self.labels = set()
        # The purger has a thread for a server, which keeps a script running.
        request = getRequest()
        self.in_script = request is None or request.get("PUBLISHED") is None

    def send(self, success):
        if not success or not self.labels:
            return
        purger = queryUtility(IPurger)
        if purger is None:
            return
        self.purge(purger)
        if REPEAT_AFTER:
            timer = threading.Timer(REPEAT_AFTER, self.purge, (purger,))
            # A script waits for this, a server that stops does not.
            timer.daemon = not self.in_script
            timer.start()

    def purge(self, purger):
        labels = sorted(self.labels)
        for start in range(0, len(labels), MAX_LABELS_PER_PURGE):
            chunk = labels[start : start + MAX_LABELS_PER_PURGE]
            for url in getURLsToPurge(PURGE_VIEW + ",".join(chunk), self.proxies):
                if not self.in_script:
                    purger.purgeAsync(url)
                    continue
                result = purger.purgeSync(url)
                if result and result[0] == "ERROR":
                    logger.warning("Cannot purge %s", url)


def expire(labels):
    """Expire all pages with one of these labels, after the commit."""
    if not is_enabled():
        return
    registry = queryUtility(IRegistry)
    if not isCachePurgingEnabled(registry=registry):
        return
    settings = registry.forInterface(ICachePurgingSettings, check=False)
    if not settings.cachingProxies:
        return
    current = transaction.get()
    try:
        pending = current.data(Pending.key)
    except KeyError:
        pending = Pending(tuple(settings.cachingProxies))
        current.set_data(Pending.key, pending)
        current.addAfterCommitHook(pending.send)
    pending.labels.update(labels, (ANY_CHANGE,))


def pending_labels():
    """The labels that expire when the current transaction is committed."""
    try:
        return sorted(transaction.get().data(Pending.key).labels)
    except KeyError:
        return []


def format_groups(labels):
    """A List of Strings, as in RFC 9651 (Structured Fields)."""
    return ", ".join(f'"{label}"' for label in labels)
