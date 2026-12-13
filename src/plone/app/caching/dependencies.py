"""Cache labels: which pages show what, and which pages a change affects.

A page that is rendered for an anonymous visitor gets a header with at most five
labels.  A caching proxy keeps those with its copy of the page.  When content
changes, Plone sends the labels that the change affects, and the proxy expires
only the pages that have one of them.

The labels of a page:

1. the site: a setting, the theme, or the front page itself changed;
2. the menu: an item that is in it changed;
3. the page itself;
4. and 5. what else the page shows: "news items below /news", "the items in
   /about".

While a page is rendered, each search in the catalog is recorded.  A listing, a
collection, a portlet and the navigation are all catalog searches, so templates
and views need no changes.  What was recorded is merged until it fits: ten news
items become "the items in /news".  So a page may be expired when nothing on it
changed, but not the other way around.

The work is done by the change, which happens far less often than a visit.  It
compares the item with what the catalog had before, and sends all labels that
can stand for the item.  For the title of a folder, which is in the breadcrumbs
of all pages below it, it looks up those pages.
"""

from Acquisition import aq_base
from hashlib import blake2b
from plone.app.caching.interfaces import IPloneCacheSettings
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.cachepurging.utils import getURLsToPurge
from plone.cachepurging.utils import isCachePurgingEnabled
from plone.registry.interfaces import IRegistry
from Products.CMFCore.interfaces import ICatalogTool
from Products.ZCatalog.ZCatalog import ZCatalog
from typing import NamedTuple
from zope.annotation.interfaces import IAnnotations
from zope.component import queryUtility
from zope.component.hooks import getSite
from zope.globalrequest import getRequest
from zope.interface import providedBy

import base64
import itertools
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

# On a page.
MAX_PAGE_LABELS = 5
# For the response to a change.  Varnish has a limit of 8 KB for one header; a
# label takes 12 bytes.  With more, only the PURGE requests have them.
MAX_HEADER_LABELS = 400
MAX_LABELS_PER_PURGE = 100

# More different things than this on one page are not compared with each other:
# the page gets the label for "any change".
MAX_MERGE = 30
# When a folder changes that has more pages below it than this, all pages expire.
MAX_BELOW = 500

# A page can be rendered with the old content while the change is committed, and
# reach the proxy after the labels have expired.  With ZEO or RelStorage another
# instance can have the old content for a moment too.  So the labels are sent
# again after this many seconds; 0 for not.  Not 5: that is when Varnish closes
# an idle connection, and a purge at that moment gets lost.
REPEAT_AFTER = 7

ANY = "*"
# Sent with every change.  Plone puts it on no page itself: Volto makes a page
# from several responses, and uses it when those have too many labels together.
ANY_CHANGE = "any"

# How much a page shows of an item.  A change sends its level and all above it.
VISIBLE = 0  # what a visitor can see in a listing
EDITED = 1  # also the fields that change with every edit, such as the date
ALL = 2  # any change, also of an item that a visitor may not see
LEVELS = (VISIBLE, EDITED, ALL)

# What a page shows.
ITEM = "item"  # the item at the path
CHILDREN = "children"  # that item, and the items in it
BELOW = "below"  # that item, and all below it
MENU = "menu"  # the menu that starts at the path, ``what`` is its depth
UID = "uid"  # an item that does not exist, for instance in a broken link

# These change with each edit.  A search that uses one of them is affected by
# every change; for other searches they are ignored.
MINOR_NAMES = frozenset(
    [
        "ModificationDate",
        "SearchableText",
        "commentators",
        "getObjSize",
        "last_comment_date",
        "modified",
        "sync_uid",
        "total_comments",
    ]
)
POSITION_INDEX = "getObjPositionInParent"
# ``Date`` is the publication date, or else the modification date.
DATE = "Date"
INTERFACES = "object_provides"
EXCLUDED = "exclude_from_nav"
# The interface that Dexterity makes for a content type.  Its name has the time
# of the last change of that type.
GENERATED = "plone.dexterity.schema.generated."


#
# Labels
#


def encode(parts):
    """A short label, safe in a header and in a URL."""
    key = "|".join(parts).encode("utf-8", "surrogateescape")
    digest = blake2b(key, digest_size=5).digest()
    return base64.b32encode(digest).decode("ascii").lower()


def site_path():
    site = getSite()
    if site is None:
        return None
    return "/".join(site.getPhysicalPath())


def site_label(site):
    """On every page: the theme, or a setting of the site, changed."""
    return encode(["site", site])


def missing_label(path):
    """On a 404: there is nothing at this path."""
    return encode(["missing", path])


class Shows(NamedTuple):
    """Something that a page shows."""

    scope: str
    path: str
    level: int = ALL
    # The content type, ``ANY``, the identifier of an interface, or a depth.
    what: str = ANY

    def label(self, site):
        if self.scope == ITEM and self.path == site:
            return site_label(site)
        what = ANY if self.scope == ITEM else self.what
        return encode([self.scope, self.path, what, str(self.level)])

    def covers(self, other):
        """Is each change of ``other`` also one of this?"""
        if self == other:
            return True
        if self.level < other.level or other.scope == MENU:
            return False
        if self.scope == ITEM:
            return other.scope == ITEM and self.path == other.path
        if self.scope == CHILDREN:
            if other.scope == CHILDREN:
                return self.path == other.path
            return other.scope == ITEM and self.path in (other.path, parent(other.path))
        if self.scope == BELOW:
            return self.what in (ANY, other.what) and is_below(other.path, self.path)
        return False

    def merge(self, other):
        """What covers both."""
        level = max(self.level, other.level)
        for path in (self.path, parent(self.path)):
            children = Shows(CHILDREN, path, level)
            if children.covers(self) and children.covers(other):
                return children
        path = self.path
        while not is_below(other.path, path):
            path = parent(path)
        return Shows(BELOW, path, level, self.what if self.what == other.what else ANY)


def parent(path):
    return path.rpartition("/")[0]


def is_below(path, base):
    return path == base or path.startswith(base + "/")


def fit(shown, size, site):
    """Merge until there are at most ``size``."""
    shown = set(shown)
    if len(shown) > MAX_MERGE:
        # Many items, often from the same folder.
        items = {item for item in shown if item.scope == ITEM and item.path != site}
        shown -= items
        shown |= {Shows(CHILDREN, parent(item.path), item.level) for item in items}
    if len(shown) > MAX_MERGE:
        return {Shows(BELOW, site)}
    while True:
        # One by one: two can cover each other.
        for item in sorted(shown):
            if any(other != item and other.covers(item) for other in shown):
                shown.remove(item)
        if len(shown) <= size:
            return shown
        # The two that are closest to each other in the site.
        first, second = max(
            itertools.combinations(sorted(shown), 2), key=lambda pair: _closeness(*pair)
        )
        shown -= {first, second}
        shown.add(first.merge(second))


def _closeness(first, second):
    merged = first.merge(second)
    return (
        merged.path.count("/"),
        merged.what != ANY,
        merged.scope == CHILDREN,
        merged in (first, second),
        -merged.level,
    )


#
# The labels of a search
#


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _parse(value):
    """The content types or interfaces that a search is for, or ``[ANY]``."""
    if isinstance(value, dict):
        if value.get("not"):
            return [ANY]
        value = value.get("query")
    return [str(name) for name in _as_list(value)] or [ANY]


def _setting(name, default=None):
    registry = queryUtility(IRegistry)
    return default if registry is None else registry.get(name, default)


def menu_depth():
    return max(_setting("plone.navigation_depth") or 1, 1)


def menu_types():
    return frozenset(_setting("plone.displayed_types") or ())


def _parse_path(value, site):
    """Yield ``(path, depth)`` for each part of the site; depth -1 is all."""
    depth = -1
    navtree = False
    start = 0
    if isinstance(value, dict):
        depth = value.get("depth", -1)
        navtree = bool(value.get("navtree"))
        start = value.get("navtree_start") or 0
        value = value.get("query")
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        depth = -1
    if navtree and depth < 0:
        # As in the index: one level for each folder.
        depth = 1
    paths = [path.rstrip("/") for path in _as_list(value) if path]
    for path in paths or [site]:
        if not is_below(path, site):
            # Relative to the site, or above it.
            yield site, -1
            continue
        yield path, depth
        if navtree:
            # The children of each folder on the way to the path.
            # ``navtree_start`` leaves out the first ones.
            for base in ancestors(path, site):
                if base.count("/") >= start:
                    yield base, depth


def shown_by_search(query, site, unrestricted=False, all_metadata=False):
    """What a page shows with a search in the catalog of the site at ``site``.

    ``all_metadata``: the page has everything the catalog knows of the results,
    also what changes with every edit.
    """
    names = set(query)
    names.update(_as_list(query.get("sort_on")))
    types = _parse(query.get("portal_type"))
    in_menu = query.get(EXCLUDED) is False and menu_types().issuperset(types)
    level = VISIBLE
    if unrestricted:
        level = ALL
    elif names & (MINOR_NAMES | {DATE}) or (all_metadata and not in_menu):
        level = EDITED

    uids = query.get("UID")
    if isinstance(uids, dict):
        uids = None if uids.get("not") else uids.get("query")
    uids = _as_list(uids)
    if uids:
        return {Shows(UID, str(uid), level) for uid in uids}

    if len(types) > 1 or POSITION_INDEX in names:
        # When the order changes, the types of the items are not known.
        what = ANY
    else:
        what = types[0]
    interfaces = _parse(query.get(INTERFACES))
    if what == ANY and len(interfaces) == 1 and level == VISIBLE:
        what = interfaces[0]
        # A change has no label for each interface and each folder above it.
        if what != ANY:
            return {Shows(BELOW, site, level, what)}
    shown = set()
    for path, depth in _parse_path(query.get("path"), site):
        if in_menu and level == VISIBLE and 0 <= depth <= menu_depth():
            shown.add(Shows(MENU, path, level, str(depth)))
        elif depth == 0:
            shown.add(Shows(ITEM, path, level))
        elif depth == 1:
            shown.add(Shows(CHILDREN, path, level))
        else:
            shown.add(Shows(BELOW, path, level, what))
    return shown


def find_uids(shown, site):
    """Replace each ``UID`` by the item."""
    # Sorted by level: the highest one counts.
    by_uid = {item.path: item for item in sorted(shown) if item.scope == UID}
    catalog = queryUtility(ICatalogTool)
    if not by_uid or catalog is None:
        return shown
    result = {item for item in shown if item.scope != UID}
    # Straight from ZCatalog: not a search of the page itself.
    for brain in ZCatalog.searchResults(catalog, {"UID": list(by_uid)}):
        item = by_uid.pop(brain.UID, None)
        if item is not None:
            result.add(Shows(ITEM, brain.getPath(), item.level, brain.portal_type))
    if by_uid:
        # It may still be added, at any place.
        result.add(Shows(BELOW, site, VISIBLE))
    return result


#
# The labels of a change
#


def ancestors(path, site):
    """The paths above ``path``, up to and including the site."""
    while path != site and path.startswith(site + "/"):
        path = parent(path)
        yield path


def labels_of_item(path, site, kinds=(), levels=LEVELS):
    """All labels that can stand for the item at ``path`` on a page.

    ``kinds``: its content type, and its interfaces.
    """
    labels = set()
    for level in levels:
        labels.add(Shows(ITEM, path, level).label(site))
        labels.add(Shows(CHILDREN, path, level).label(site))
        if path != site:
            labels.add(Shows(CHILDREN, parent(path), level).label(site))
        for base in (path, *ancestors(path, site)):
            for kind in {ANY, *kinds}:
                labels.add(Shows(BELOW, base, level, kind).label(site))
    return labels


def labels_of_menu(path, site):
    """The menus that the item at ``path`` can be in."""
    deepest = menu_depth()
    return {
        Shows(MENU, base, VISIBLE, str(depth)).label(site)
        for distance, base in enumerate([path, *ancestors(path, site)])
        for depth in range(distance, deepest + 1)
    }


def labels_below(path, site):
    """The pages below ``path``: they show something of the folder."""
    catalog = queryUtility(ICatalogTool)
    if catalog is None:
        return {site_label(site)}
    brains = ZCatalog.searchResults(catalog, {"path": path})
    if path == site or len(brains) > MAX_BELOW:
        return {site_label(site)}
    labels = set()
    for brain in brains:
        labels |= labels_of_item(
            brain.getPath(), site, _kinds(brain.portal_type), levels=(ALL,)
        )
    return labels


def _kinds(*portal_types):
    # Missing.Value for what has no type.
    return {name for name in portal_types if name and isinstance(name, str)}


class Snapshot:
    """What the catalog knows about one item, to compare before and after."""

    def __init__(self, catalog, path):
        self.metadata = {}
        self.indexes = {}
        _catalog = catalog._catalog
        rid = _catalog.uids.get(path)
        self.exists = rid is not None
        if not self.exists:
            return
        self.metadata = _catalog.getMetadataForRID(rid)
        for name in _catalog.indexes:
            if name in MINOR_NAMES or name in self.metadata:
                continue
            if name in (POSITION_INDEX, "path", "effectiveRange"):
                continue
            try:
                value = _catalog.getIndex(name).getEntryForObject(rid, None)
            except Exception:
                # Not every index can tell.
                continue
            if isinstance(value, list):
                value = sorted(value, key=str)
            if name == INTERFACES and value:
                value = [
                    identifier
                    for identifier in value
                    if not identifier.startswith(GENERATED)
                ]
            self.indexes[name] = value

    @property
    def public(self):
        """May an anonymous visitor see this item in a search?"""
        return "Anonymous" in (self.indexes.get("allowedRolesAndUsers") or ())

    @property
    def in_navigation(self):
        if not self.exists:
            return False
        excluded = self.metadata.get(EXCLUDED, self.indexes.get(EXCLUDED))
        # Not known is not excluded: rather one page too many.
        return excluded is not True and excluded != 1

    @property
    def uid(self):
        return self.metadata.get("UID") or self.indexes.get("UID")

    @property
    def portal_type(self):
        return self.metadata.get("portal_type")

    @property
    def interfaces(self):
        return set(self.indexes.get(INTERFACES) or ())

    def visible(self):
        """What a visitor can see of it, or search for."""
        ignore = set(MINOR_NAMES)
        if self.metadata.get(DATE) == self.metadata.get("ModificationDate"):
            ignore.add(DATE)
        metadata = {
            name: value for name, value in self.metadata.items() if name not in ignore
        }
        return metadata, self.indexes


def compare(before, after, show_modified=False):
    """Which levels does the change between two snapshots affect?

    Also returns if anything but the minor fields changed, which is possible
    for an item that visitors may not see.
    ``show_modified``: listings show visitors when an item was modified.
    """
    changed = before.visible() != after.visible() or (
        show_modified
        and before.metadata.get("ModificationDate")
        != after.metadata.get("ModificationDate")
    )
    if not (before.public or after.public):
        return (ALL,), changed
    return (LEVELS if changed else (EDITED, ALL)), changed


#
# While a page is rendered
#


def is_enabled():
    registry = queryUtility(IRegistry)
    if registry is None:
        return False
    settings = registry.forInterface(IPloneCacheSettings, check=False)
    return bool(getattr(settings, "cacheLabels", False))


def is_api_request(request):
    """By name: plone.rest is not a dependency of this package."""
    return any(
        interface.__identifier__ == "plone.rest.interfaces.IAPIRequest"
        for interface in providedBy(request).flattened()
    )


def recorder(request=None):
    """The set with what the current page ``Shows``, or None."""
    if request is None:
        request = getRequest()
    if request is None:
        return None
    annotations = IAnnotations(request, None)
    if annotations is None:
        return None
    labels = annotations.get(ANNOTATION)
    if labels is None:
        if request.get("REQUEST_METHOD") not in ("GET", "HEAD") or not is_enabled():
            labels = False
        else:
            labels = set()
        annotations[ANNOTATION] = labels
    return None if labels is False else labels


def record_search(query, unrestricted=False):
    shown = recorder()
    if shown is None:
        return
    site = site_path()
    if site is not None:
        # The JSON of plone.restapi can have the modification date of results.
        shown.update(
            shown_by_search(query, site, unrestricted, is_api_request(getRequest()))
        )


def record_object(path, portal_type=None, unrestricted=False):
    """The page shows more of this item than the catalog knows."""
    shown = recorder()
    if shown is not None:
        # A visitor only gets the items that everybody may see.
        level = ALL if unrestricted else EDITED
        kinds = _kinds(portal_type) or [ANY]
        shown.update(Shows(ITEM, path, level, kind) for kind in kinds)


def labels_of_page(request, context):
    """The labels of a page, sorted, or None when labels are not enabled."""
    shown = recorder(request)
    site = site_path()
    if shown is None or site is None:
        return None
    shown = find_uids(shown, site)
    if getattr(aq_base(context), "getPhysicalPath", None) is not None:
        path = "/".join(context.getPhysicalPath())
        kinds = _kinds(getattr(aq_base(context), "portal_type", None)) or [ANY]
        shown = shown | {Shows(ITEM, path, ALL, kind) for kind in kinds}
    # The front page has the label of the site.
    shown = {item for item in shown if (item.scope, item.path) != (ITEM, site)}
    labels = {site_label(site)}
    menus = {item for item in shown if item.scope == MENU}
    shown -= menus
    if menus:
        # The deepest one: that covers the others with the same start.
        first = max(menus, key=lambda menu: (int(menu.what), menu.path))
        labels.add(first.label(site))
        # A part of the site with a menu of its own.
        others = {menu.path for menu in menus} - {first.path}
        shown.update(Shows(BELOW, path, VISIBLE) for path in others)
    shown = fit(shown, MAX_PAGE_LABELS - len(labels), site)
    labels.update(item.label(site) for item in shown)
    return sorted(labels)


def labels_of_missing_page(request):
    """The labels of a 404: the first things in the address that do not exist."""
    if recorder(request) is None:
        return None
    site = site_path()
    catalog = queryUtility(ICatalogTool)
    if site is None or catalog is None:
        return None
    try:
        # Not the objects that were found: those can be acquired.
        path = "/".join(request.physicalPathFromURL(request["ACTUAL_URL"]))
    except ValueError:
        return None
    path = path.replace("/++api++", "", 1).rstrip("/")
    if not path.startswith(site + "/"):
        return None
    paths = [path, *ancestors(path, site)][-2::-1]
    missing = [path for path in paths if catalog._catalog.uids.get(path) is None]
    return sorted(missing_label(path) for path in missing[:MAX_PAGE_LABELS])


#
# After a change
#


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


def expire_change(path, before, after):
    site = site_path()
    if site is None:
        return
    levels, changed = compare(
        before, after, bool(_setting("plone.allow_anon_views_about"))
    )
    types = _kinds(before.portal_type, after.portal_type)
    labels = labels_of_item(path, site, types, levels)
    if VISIBLE in levels:
        for interface in before.interfaces | after.interfaces:
            labels.add(Shows(BELOW, site, VISIBLE, interface).label(site))
        if types & menu_types() and (before.in_navigation or after.in_navigation):
            labels |= labels_of_menu(path, site)
    if changed and before.exists and after.exists:
        # The title and the state are in the breadcrumbs of the pages below it.
        labels |= labels_below(path, site)
    if not before.exists:
        labels.add(missing_label(path))
    expire(labels)


def expire_order(path):
    """The order of the items in the folder at ``path`` changed."""
    site = site_path()
    if site is None:
        return
    labels = set()
    for level in LEVELS:
        labels.add(Shows(CHILDREN, path, level).label(site))
        for base in (path, *ancestors(path, site)):
            labels.add(Shows(BELOW, base, level).label(site))
    # The items that moved are one level below the folder.
    labels |= labels_of_menu(f"{path}/*", site)
    expire(labels)


def expire_object(path, portal_type=None):
    """The page at ``path`` changed, and not what others show of it."""
    site = site_path()
    if site is not None:
        expire(labels_of_item(path, site, _kinds(portal_type), levels=(EDITED, ALL)))


def expire_below(path):
    """Something changed that is on the page at ``path`` and all below it."""
    site = site_path()
    if site is not None:
        expire(labels_of_item(path, site, levels=(ALL,)) | labels_below(path, site))


def expire_site():
    """The theme or a setting changed: every page may look different."""
    site = site_path()
    if site is not None:
        expire({site_label(site)})
