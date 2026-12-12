"""Cache labels: which pages show what, and which pages a change affects.

A page that is rendered for an anonymous visitor gets a header with labels, one
for each thing it depends on.  A caching proxy keeps those labels with its copy
of the page.  When content changes, Plone sends the labels that the change
affects, and the proxy expires only the pages that have one of them.

Both sides are derived from the catalog:

- Each search while a page is rendered leaves labels for the part of the site,
  and the content types, that the search looks in.  A listing, a collection, a
  portlet and the navigation are all catalog searches, so templates and views
  need no changes.
- Each change of the catalog is compared with what the catalog had before.
  A label is only sent when something changed that a listing can show.

The labels of a search are broader than the search: they say "news items below
/news", not "news items below /news with the keyword plone".  So a page may be
expired when nothing on it changed, but not the other way around.
"""

from Acquisition import aq_base
from hashlib import blake2b
from plone.app.caching.interfaces import IPloneCacheSettings
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.cachepurging.utils import getURLsToPurge
from plone.cachepurging.utils import isCachePurgingEnabled
from plone.registry.interfaces import IRegistry
from zope.annotation.interfaces import IAnnotations
from zope.component import queryUtility
from zope.component.hooks import getSite
from zope.globalrequest import getRequest
from zope.interface import providedBy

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

# Varnish has a limit of 8 KB for one header; a label takes 12 bytes.
MAX_HEADER_LABELS = 400
MAX_LABELS_PER_PURGE = 100

# A search up to this many levels deep gets a label for each level, a deeper
# one gets the label for "everything below".
MAX_DEPTH = 3
# A search for more content types than this gets the label for "any type".
MAX_TYPES = 12

# A page can be rendered with the old content while the change is committed, and
# reach the proxy after the labels have expired.  With ZEO or RelStorage another
# instance can have the old content for a moment too.  So the labels are sent
# again after this many seconds; 0 for not.  Not 5: that is when Varnish closes
# an idle connection, and a purge at that moment gets lost.
REPEAT_AFTER = 7

ANY = "*"

# Who can see the results of a search, and what it looks at.
STRUCTURE = "s"  # what a visitor may see, all but the fields below
MINOR = "m"  # also the fields that change with every edit
NAVIGATION = "n"  # as STRUCTURE, not of an item that is excluded from navigation
POSITION = "p"  # the order in a folder
TITLE = "t"  # as STRUCTURE, also of an item that a visitor may not see
UNRESTRICTED = "u"  # any change of any item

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


def overflow_label(site):
    """On a page with too many labels: any change in the site."""
    return encode(["overflow", site])


def object_label(path, flavor):
    return encode(["object", path, flavor])


def missing_label(path):
    """On a 404: there is nothing at this path."""
    return encode(["missing", path])


def uid_label(uid, flavor):
    return encode(["uid", uid, flavor])


def search_label(path, distance, portal_type, flavor):
    return encode(["search", path, str(distance), portal_type, flavor])


def interface_label(site, interface, flavor):
    """For a search for an interface instead of a content type, site wide."""
    return encode(["interface", site, interface, flavor])


#
# The labels of a search
#


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _parse_types(value):
    """The content types that a search is limited to, or ``[ANY]``."""
    if isinstance(value, dict):
        if value.get("not"):
            return [ANY]
        value = value.get("query")
    types = _as_list(value)
    if not types or len(types) > MAX_TYPES:
        return [ANY]
    return [str(portal_type) for portal_type in types]


def _path_labels(value, site):
    """Yield ``(path, distance)`` for each part of the site in a path query."""
    depth = -1
    navtree = False
    if isinstance(value, dict):
        depth = value.get("depth", -1)
        navtree = bool(value.get("navtree"))
        navtree_start = value.get("navtree_start") or 0
        value = value.get("query")
    paths = [path.rstrip("/") for path in _as_list(value) if path]
    if not paths:
        paths = [site]
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        depth = -1
    if navtree and depth < 0:
        # As in the index: one level for each folder.
        depth = 1
    if depth < 0 or depth > MAX_DEPTH:
        distances = [ANY]
    else:
        distances = list(range(depth + 1))
    for path in paths:
        if path != site and not path.startswith(site + "/"):
            # Relative to the site, or above it.
            path = site
            distances = [ANY]
        bases = [path]
        if navtree:
            # The children of each folder on the way to the path.
            # ``navtree_start`` leaves out the first ones.
            bases = [
                base
                for base in (path, *ancestors(path, site))
                if base.count("/") >= navtree_start
            ]
        for base in bases:
            for distance in distances:
                yield base, distance


def labels_of_search(query, site, unrestricted=False, all_metadata=False):
    """The labels of a search in the catalog of the site at path ``site``.

    ``all_metadata``: the page has everything the catalog knows of the results,
    also what changes with every edit.
    """
    if unrestricted:
        flavors = [UNRESTRICTED]
    else:
        names = set(query)
        names.update(_as_list(query.get("sort_on")))
        flavors = [MINOR if names & (MINOR_NAMES | {DATE}) else STRUCTURE]
        if flavors == [STRUCTURE] and query.get(EXCLUDED) is False:
            flavors = [NAVIGATION]
        elif all_metadata:
            flavors = [MINOR]

    uids = query.get("UID")
    if isinstance(uids, dict):
        uids = None if uids.get("not") else uids.get("query")
    uids = _as_list(uids)
    if uids:
        return {uid_label(str(uid), flavors[0]) for uid in uids}

    types = _parse_types(query.get("portal_type"))
    interfaces = _parse_types(query.get(INTERFACES))
    if types == [ANY] and interfaces != [ANY] and not unrestricted:
        return {
            interface_label(site, interface, flavor)
            for interface in interfaces
            for flavor in flavors
        }
    parts = list(_path_labels(query.get("path"), site))
    labels = {
        search_label(path, distance, portal_type, flavor)
        for path, distance in parts
        for portal_type in types
        for flavor in flavors
    }
    if POSITION_INDEX in _as_list(query.get("sort_on")):
        # When the order changes, the types of the items are not known.
        labels |= {
            search_label(path, distance, ANY, POSITION) for path, distance in parts
        }
    return labels


#
# The labels of a change
#


def ancestors(path, site):
    """The paths above ``path``, up to and including the site."""
    while path != site and path.startswith(site + "/"):
        path = path.rpartition("/")[0]
        yield path


def labels_of_change(path, site, uid, portal_types, interfaces, flavors):
    """All labels that can be on a page that depends on the item at ``path``."""
    labels = {overflow_label(site)}
    labels.update(
        interface_label(site, interface, flavor)
        for interface in interfaces
        for flavor in flavors & {STRUCTURE, NAVIGATION, MINOR}
    )
    for flavor in flavors:
        labels.add(object_label(path, flavor))
        if uid:
            labels.add(uid_label(uid, flavor))
        for distance, base in enumerate([path, *ancestors(path, site)]):
            for portal_type in {ANY, *portal_types}:
                labels.add(search_label(base, ANY, portal_type, flavor))
                if distance <= MAX_DEPTH:
                    labels.add(search_label(base, distance, portal_type, flavor))
    return labels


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
    """The flavors of the labels for the change between two snapshots.

    ``show_modified``: listings show visitors when an item was modified.
    """
    flavors = {UNRESTRICTED}
    changed = before.visible() != after.visible() or (
        show_modified
        and before.metadata.get("ModificationDate")
        != after.metadata.get("ModificationDate")
    )
    if changed:
        flavors.add(TITLE)
    if before.public or after.public:
        flavors.add(MINOR)
        if changed:
            flavors.add(STRUCTURE)
            if before.in_navigation or after.in_navigation:
                flavors.add(NAVIGATION)
    return flavors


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
    """The set with the labels of the current page, or None."""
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
    labels = recorder()
    if labels is None:
        return
    site = site_path()
    if site is not None:
        # The JSON of plone.restapi can have the modification date of results.
        labels.update(
            labels_of_search(query, site, unrestricted, is_api_request(getRequest()))
        )


def record_object(path):
    """The page shows more of this item than the catalog knows."""
    labels = recorder()
    if labels is not None:
        labels.add(object_label(path, UNRESTRICTED))


def labels_of_page(request, context):
    """All labels of a page, sorted, or None when labels are not enabled."""
    labels = recorder(request)
    site = site_path()
    if labels is None or site is None:
        return None
    labels = set(labels)
    labels.add(site_label(site))
    path = getattr(aq_base(context), "getPhysicalPath", None)
    if path is not None:
        path = "/".join(context.getPhysicalPath())
        labels.add(object_label(path, UNRESTRICTED))
        # The title and the state of the folders above it, for instance in the
        # breadcrumbs.
        for base in ancestors(path, site):
            labels.add(object_label(base, TITLE))
    if len(labels) > MAX_HEADER_LABELS:
        return sorted([site_label(site), overflow_label(site)])
    return sorted(labels)


def labels_of_missing_page(request):
    """The labels of a 404: for the address, and for each folder in it."""
    if recorder(request) is None:
        return None
    site = site_path()
    if site is None:
        return None
    try:
        # Not the objects that were found: those can be acquired.
        path = "/".join(request.physicalPathFromURL(request["ACTUAL_URL"]))
    except ValueError:
        return None
    path = path.replace("/++api++", "", 1).rstrip("/")
    if not path.startswith(site + "/"):
        return None
    paths = [path, *ancestors(path, site)][:-1]
    # The highest ones, for an address that somebody made very long.
    return sorted(missing_label(path) for path in paths[-MAX_HEADER_LABELS:])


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
    pending.labels.update(labels)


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
    portal_types = {before.portal_type, after.portal_type} - {None}
    registry = queryUtility(IRegistry)
    show_modified = registry is not None and registry.get(
        "plone.allow_anon_views_about", False
    )
    flavors = compare(before, after, show_modified)
    labels = set()
    for uid in {before.uid, after.uid} - {None} or {None}:
        labels |= labels_of_change(
            path,
            site,
            uid,
            portal_types,
            before.interfaces | after.interfaces,
            flavors,
        )
    if not before.exists:
        labels.add(missing_label(path))
    expire(labels)


def expire_order(path):
    """The order of the items in the folder at ``path`` changed."""
    site = site_path()
    if site is None:
        return
    labels = set()
    for distance, base in enumerate([path, *ancestors(path, site)], start=1):
        # The items that moved are one level below the folder.  Their types
        # are not known, so searches for a type have no label for the order.
        labels.add(search_label(base, ANY, ANY, POSITION))
        if distance <= MAX_DEPTH:
            labels.add(search_label(base, distance, ANY, POSITION))
    expire(labels)


def expire_object(path):
    """The page at ``path`` changed, and not what others show of it."""
    site = site_path()
    if site is not None:
        expire({object_label(path, UNRESTRICTED), overflow_label(site)})


def expire_below(path):
    """Something changed that is on the page at ``path`` and all below it."""
    site = site_path()
    if site is not None:
        expire(
            {
                object_label(path, UNRESTRICTED),
                object_label(path, TITLE),
                overflow_label(site),
            }
        )


def expire_site():
    """The theme or a setting changed: every page may look different."""
    site = site_path()
    if site is not None:
        expire({site_label(site)})
