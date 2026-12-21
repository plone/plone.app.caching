"""Put the cache labels on pages, and on the response to a change."""

from AccessControl import getSecurityManager
from DateTime import DateTime
from hashlib import blake2b
from plone.app.caching import dependencies
from plone.app.caching.interfaces import IRAMCached
from plone.app.caching.operations.utils import getContext
from plone.registry.interfaces import IRecordAddedEvent
from plone.registry.interfaces import IRecordModifiedEvent
from plone.registry.interfaces import IRecordRemovedEvent
from plone.transformchain.interfaces import ITransform
from Products.CMFCore.indexing import processQueue
from Products.CMFCore.interfaces import ICatalogTool
from Products.CMFCore.interfaces import IFolderish
from Products.CMFCore.interfaces import ISiteRoot
from Products.ZCatalog.ZCatalog import ZCatalog
from zope.component import adapter
from zope.component import queryUtility
from zope.component.hooks import getSite
from zope.container.interfaces import IContainerModifiedEvent
from zope.interface import implementer
from zope.interface import Interface
from zope.interface import noLongerProvides
from zope.lifecycleevent.interfaces import IObjectMovedEvent
from ZPublisher.interfaces import IPubBeforeCommit
from ZPublisher.Iterators import IUnboundStreamIterator

import re

SMAXAGE = re.compile(r"(s-maxage=)(\d+)")

# While Plone is down, the proxy may serve the copy that it has, for a day
# after it expired (RFC 5861).  A change expires the pages that show it, so
# this is also the only time that a proxy serves a changed page.
STALE_IF_ERROR = 86400


# Volto and its add-ons call services such as ``@site`` on the home page, for
# every page.  They show settings, or the results of a search, but not the home
# page: otherwise each edit of it would expire all pages.  These do show it.
SERVICES_WITH_CONTENT = ("@comments", "@inherit")

# When one of these passes, a page can change without a change in the catalog:
# publication, expiration, and the begin and end of an event.
DATE_INDEXES = ("effective", "expires", "start", "end")
# For a repeated event the catalog does not tell the next date.
UNKNOWN_DATE = 60


def seconds_to_next_date(catalog):
    """The time until the first date that changes a page by itself.

    Nothing is changed or indexed at that moment, so no label is sent.
    """
    now = DateTime()
    result = None
    for index in DATE_INDEXES:
        if index not in catalog.indexes():
            continue
        # Straight from ZCatalog: not a search of the page itself.
        brains = ZCatalog.searchResults(
            catalog,
            {
                index: {"query": now, "range": "min"},
                "sort_on": index,
                "sort_limit": 1,
            },
        )
        for brain in brains[:1]:
            value = getattr(brain, index, None)
            try:
                seconds = int((DateTime(value) - now) * 86400)
            except Exception:
                seconds = 0
            if seconds <= 0:
                seconds = UNKNOWN_DATE
            result = seconds if result is None else min(result, seconds)
    return result


@implementer(ITransform)
@adapter(Interface, Interface)
class Labels:
    # After the headers of plone.caching (12000), before the RAM cache (90000).
    order = 80000

    def __init__(self, published, request):
        self.published = published
        self.request = request

    def transformBytes(self, result, encoding):
        if self.set_headers():
            self.identify(result)

    def transformUnicode(self, result, encoding):
        if self.set_headers():
            self.identify(result.encode(encoding))

    def transformIterable(self, result, encoding):
        if self.set_headers():
            if IUnboundStreamIterator.providedBy(result):
                # A file can be too large to read into memory.
                self.identify(self.date_and_size())
                return
            result = b"".join(result)
            self.identify(result)
            return result

    def set_headers(self):
        """Returns True for a page that a proxy stores with its labels."""
        response = self.request.response
        if self.request.get("REQUEST_METHOD") not in ("GET", "HEAD"):
            return
        if dependencies.recorder(self.request) is None or getSite() is None:
            # Not enabled, or not a page of a site, such as a health check.
            return
        if response.getStatus() == 404:
            labels = dependencies.labels_of_missing_page(self.request)
            if labels:
                response.setHeader(
                    dependencies.HEADER, dependencies.format_groups(labels)
                )
            return
        if response.getStatus() != 200 or response.getHeader(dependencies.HEADER):
            # A 304 was not rendered: its labels are incomplete, and a proxy
            # would put them in place of the ones it has.  A page from the RAM
            # cache has the labels of when it was rendered.
            return
        if getSecurityManager().getUser().getId() is not None:
            return
        context = getContext(self.published)
        # The name of a service of plone.rest is "GET_application_json_@site".
        service = (getattr(self.published, "__name__", None) or "").partition("@")[2]
        if (
            service
            and f"@{service}" not in SERVICES_WITH_CONTENT
            and ISiteRoot.providedBy(context)
        ):
            context = None
        labels = dependencies.labels_of_page(self.request, context)
        if labels is None:
            return
        response.setHeader(dependencies.HEADER, dependencies.format_groups(labels))
        self.limit_age(response)
        cache_control = response.getHeader("Cache-Control") or ""
        if not SMAXAGE.search(cache_control):
            return False
        if "stale-if-error" not in cache_control:
            response.setHeader(
                "Cache-Control", f"{cache_control}, stale-if-error={STALE_IF_ERROR}"
            )
        return True

    def date_and_size(self):
        """What nginx makes the ETag of a file from.

        The date alone is not enough: with another size in the settings, a
        scale is another image with the same date.
        """
        response = self.request.response
        date = response.getHeader("Last-Modified")
        size = response.getHeader("Content-Length")
        if date and size:
            return f"{date} {size}".encode()

    def identify(self, content):
        """Make sure that an expired page is rendered again.

        The ETag of the caching operation only knows about some changes, such as
        those in the catalog.  After another one, such as a setting, the proxy
        and the browser would get a 304 for the old page, and the RAM cache
        would return it.  So the ETag says what is in the page.  Plone never
        answers it with a 304, but the proxy does.

        ``content`` is None when nothing identifies it: then without an ETag.
        """
        response = self.request.response
        if self.request.get("REQUEST_METHOD") == "GET" and content is not None:
            digest = blake2b(content, digest_size=16).hexdigest()
            response.setHeader("ETag", f'"{digest}"', literal=1)
        elif response.getHeader("ETag"):
            # Also for HEAD: there is no body.
            del response.headers["etag"]
        if IRAMCached.providedBy(self.request):
            noLongerProvides(self.request, IRAMCached)

    def limit_age(self, response):
        cache_control = response.getHeader("Cache-Control") or ""
        match = SMAXAGE.search(cache_control)
        catalog = queryUtility(ICatalogTool)
        if match is None or catalog is None:
            return
        seconds = seconds_to_next_date(catalog)
        if seconds is not None and seconds < int(match.group(2)):
            response.setHeader(
                "Cache-Control", SMAXAGE.sub(rf"\g<1>{seconds}", cache_control)
            )


@adapter(IPubBeforeCommit)
def set_invalidation_header(event):
    """The labels that expire, on the response to a change.

    Not in the transform: that is skipped for a response without a body, such
    as a redirect.
    """
    request = event.request
    if request.get("REQUEST_METHOD") in ("GET", "HEAD"):
        return
    if not dependencies.is_enabled():
        return
    # The changes that are still in the indexing queue, too.
    processQueue()
    labels = dependencies.pending_labels()
    if 0 < len(labels) <= dependencies.MAX_HEADER_LABELS:
        request.response.setHeader(
            dependencies.INVALIDATION_HEADER, dependencies.format_groups(labels)
        )


@adapter(IObjectMovedEvent)
def parent_changed(event):
    """Added, removed, moved or renamed: the catalog tells about that.

    After it Plone sends the same event for the folder as for another order.
    """
    if not dependencies.is_enabled():
        return
    for folder in (event.oldParent, event.newParent):
        if IFolderish.providedBy(folder):
            dependencies.added_or_removed("/".join(folder.getPhysicalPath()))


@adapter(IContainerModifiedEvent)
def order_changed(event):
    # Not for other containers, such as those for portlets.
    if IFolderish.providedBy(event.object) and dependencies.is_enabled():
        dependencies.expire_order("/".join(event.object.getPhysicalPath()))


def _setting_changed(event):
    dependencies.expire_site()


setting_added = adapter(IRecordAddedEvent)(lambda event: _setting_changed(event))
setting_modified = adapter(IRecordModifiedEvent)(lambda event: _setting_changed(event))
setting_removed = adapter(IRecordRemovedEvent)(lambda event: _setting_changed(event))
