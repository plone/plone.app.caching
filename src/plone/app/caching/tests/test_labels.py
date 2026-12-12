from DateTime import DateTime
from plone.app.caching import dependencies
from plone.app.caching.interfaces import IPloneCacheSettings
from plone.app.caching.testing import PLONE_APP_CACHING_FUNCTIONAL_TESTING
from plone.app.caching.tests.test_utils import test_image
from plone.app.portlets.portlets import news
from plone.app.testing import applyProfile
from plone.app.testing import setRoles
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.app.testing import TEST_USER_ID
from plone.app.textfield.value import RichTextValue
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.caching.interfaces import ICacheSettings
from plone.portlets.interfaces import IPortletAssignmentMapping
from plone.portlets.interfaces import IPortletManager
from plone.registry.interfaces import IRegistry
from plone.testing.zope import Browser
from unittest import mock
from urllib.error import HTTPError
from zope.component import getMultiAdapter
from zope.component import getUtility
from zope.event import notify
from zope.lifecycleevent import ObjectModifiedEvent

import re
import transaction
import unittest


class LabelsTestCase(unittest.TestCase):
    """Which pages expire after a change?

    ``assertExpires`` loads all pages as a visitor, makes a change, and
    compares the labels on the pages with those in the PURGE requests: what a
    caching proxy does.  Then it loads all pages again: each page that is
    different now must have expired, whatever the test expects.
    """

    pages = (
        "",
        "/news",
        "/news/item",
        "/about",
        "/about/page",
        "/about/latest",
        "/about/deep",
        "/about/deep/leaf",
        "/sitemap",
    )

    layer = PLONE_APP_CACHING_FUNCTIONAL_TESTING

    def setUp(self):
        # No PURGE of one test during the next one.
        patcher = mock.patch.object(dependencies, "REPEAT_AFTER", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = self.layer["app"]
        self.portal = self.layer["portal"]
        applyProfile(self.portal, "plone.app.caching:with-caching-proxy")
        self.registry = getUtility(IRegistry)
        settings = self.registry.forInterface(ICacheSettings)
        settings.enabled = True
        settings.operationMapping = {
            **settings.operationMapping,
            "plone.content.itemView": "plone.app.caching.moderateCaching",
            "plone.content.folderView": "plone.app.caching.moderateCaching",
        }
        purging = self.registry.forInterface(ICachePurgingSettings)
        purging.enabled = True
        purging.cachingProxies = ("http://varnish",)
        self.settings = self.registry.forInterface(IPloneCacheSettings, check=False)
        self.settings.cacheLabels = True

        setRoles(self.portal, TEST_USER_ID, ("Manager",))
        self.news = self.add(self.portal, "Folder", "news", "News")
        self.item = self.add(self.news, "News Item", "item", "First item")
        self.about = self.add(self.portal, "Folder", "about", "About")
        self.page = self.add(self.about, "Document", "page", "A page")
        self.deep = self.add(self.about, "Folder", "deep", "Deep")
        self.leaf = self.add(self.deep, "Document", "leaf", "A leaf")
        self.collection = self.add(self.about, "Collection", "latest", "Latest")
        self.collection.query = [
            {
                "i": "portal_type",
                "o": "plone.app.querystring.operation.selection.any",
                "v": ["News Item"],
            }
        ]
        # Only the sections, so that a title is not in the menu of every page.
        self.registry["plone.navigation_depth"] = 1
        transaction.commit()
        self.purger = getUtility(IPurger)
        self.purger.reset()

    def add(self, container, portal_type, id, title, publish=True):
        container.invokeFactory(portal_type, id, title=title)
        item = container[id]
        if publish:
            self.portal.portal_workflow.doActionFor(item, "publish")
        return item

    def edit(self, item, **values):
        for name, value in values.items():
            setattr(item, name, value)
        notify(ObjectModifiedEvent(item))

    def get(self, path):
        browser = Browser(self.app)
        browser.open(self.portal.absolute_url() + path)
        return browser

    def html(self, path):
        try:
            return self.get(path).contents
        except HTTPError as error:
            return str(error)

    def main_html(self, path):
        """A page without the menu: that may show a title too."""
        return re.sub(r"(?s)<nav.*?</nav>", "", self.html(path))

    def breadcrumbs(self, path):
        match = re.search(
            r'(?s)<nav[^>]*id="portal-breadcrumbs".*?</nav>', self.html(path)
        )
        items = re.findall(r"(?s)<li[^>]*>(.*?)</li>", match.group(0))
        return [" ".join(re.sub(r"<[^>]+>", " ", item).split()) for item in items]

    def labels(self, path):
        header = self.get(path).headers.get("Cache-Groups", "")
        return set(re.findall(r'"([^"]+)"', header))

    def expired(self):
        labels = set()
        for url in self.purger._async:
            if dependencies.PURGE_VIEW in url:
                labels.update(url.rpartition("/")[2].split(","))
        return labels

    def assertExpires(self, change, expired=(), kept=()):
        pages = {path: self.labels(path) for path in self.pages}
        html = {path: self.html(path) for path in self.pages}
        for path, labels in pages.items():
            self.assertTrue(labels, f"{path} has no labels")
        self.purger.reset()
        change()
        transaction.commit()
        sent = self.expired()
        result = {path for path, labels in pages.items() if labels & sent}
        different = {path for path in self.pages if self.html(path) != html[path]}
        self.assertEqual(different - result, set(), "stale pages")
        self.assertEqual(set(expired) - result, set(), "not expired")
        self.assertEqual(set(kept) & result - different, set(), "for nothing")


class TestLabels(LabelsTestCase):
    def test_text(self):
        self.assertExpires(
            lambda: self.edit(self.item, text=RichTextValue("<p>New</p>")),
            expired=["/news/item"],
            # Not /news and /about/latest: the listing loads the whole object.
            kept=["/about", "/about/page", "/about/deep/leaf", ""],
        )

    def test_title(self):
        self.assertExpires(
            lambda: self.edit(self.item, title="Changed"),
            expired=["/news/item", "/news", "/about/latest"],
            kept=["/about", "/about/page", "/about/deep/leaf"],
        )

    def test_description(self):
        self.assertExpires(
            lambda: self.edit(self.item, description="Changed"),
            expired=["/news/item", "/news", "/about/latest"],
            kept=["/about", "/about/page"],
        )

    def test_new_item(self):
        """A collection expires for an item that it does not show yet."""
        self.assertExpires(
            lambda: self.add(self.deep, "News Item", "new", "New"),
            expired=["/about/latest", "/about/deep"],
            kept=["/news", "/news/item", "/about/page"],
        )

    def test_draft(self):
        """Nobody sees a draft."""
        draft = self.add(self.news, "News Item", "draft", "Draft", publish=False)
        transaction.commit()
        self.assertExpires(
            lambda: self.edit(draft, title="Changed"),
            kept=["/news", "/news/item", "/about/latest", ""],
        )

    def test_hide(self):
        self.assertExpires(
            lambda: self.portal.portal_workflow.doActionFor(self.item, "reject"),
            expired=["/news/item", "/news", "/about/latest"],
            kept=["/about/page"],
        )

    def test_delete(self):
        self.assertExpires(
            lambda: self.news.manage_delObjects(["item"]),
            expired=["/news/item", "/news", "/about/latest"],
            kept=["/about/page"],
        )

    def test_folder_title(self):
        """The breadcrumbs of everything below it."""
        self.assertExpires(
            lambda: self.edit(self.deep, title="Changed"),
            expired=["/about/deep", "/about/deep/leaf", "/about"],
            kept=["/news/item", "/about/latest"],
        )

    def test_breadcrumbs(self):
        """/ Folder A / Folder B / Page 1: each title is in those below it."""
        folder_a = self.add(self.portal, "Folder", "a", "Folder A")
        folder_b = self.add(folder_a, "Folder", "b", "Folder B")
        page = self.add(folder_b, "Document", "page-1", "Page 1")
        # Not in the menu or the navigation portlet: only the breadcrumbs.
        for item in (folder_a, folder_b, page):
            item.exclude_from_nav = True
            item.reindexObject()
        transaction.commit()
        self.pages = ("", "/a", "/a/b", "/a/b/page-1", "/about/page", "/news/item")
        self.assertEqual(
            self.breadcrumbs("/a/b/page-1"), ["Home", "Folder A", "Folder B", "Page 1"]
        )

        self.assertExpires(
            lambda: self.edit(folder_a, title="Changed A"),
            expired=["/a", "/a/b", "/a/b/page-1"],
            kept=["/about/page", "/news/item"],
        )
        self.assertEqual(
            self.breadcrumbs("/a/b/page-1"), ["Home", "Changed A", "Folder B", "Page 1"]
        )

        self.assertExpires(
            lambda: self.edit(folder_b, title="Changed B"),
            expired=["/a", "/a/b", "/a/b/page-1"],
            kept=["/about/page", "/news/item"],
        )
        self.assertEqual(
            self.breadcrumbs("/a/b/page-1"),
            ["Home", "Changed A", "Changed B", "Page 1"],
        )

        # The title of the page itself is not in the folder above its parent.
        self.assertExpires(
            lambda: self.edit(page, title="Changed 1"),
            expired=["/a/b", "/a/b/page-1"],
            kept=["/a", "/about/page", "/news/item"],
        )

    def test_breadcrumbs_of_a_hidden_folder(self):
        """A visitor sees the title of a private folder in the breadcrumbs."""
        folder = self.add(self.portal, "Folder", "a", "Folder A", publish=False)
        self.add(folder, "Document", "page-1", "Page 1")
        transaction.commit()
        self.pages = ("/a/page-1", "/about/page")
        self.assertExpires(
            lambda: self.edit(folder, title="Changed A"),
            expired=["/a/page-1"],
            kept=["/about/page"],
        )

    def check_latest_news(self):
        """The homepage shows the latest news."""
        workflow = self.portal.portal_workflow
        draft = self.add(self.news, "News Item", "second", "Second item", publish=False)
        transaction.commit()
        self.pages = ("", "/news", "/news/item", "/about/page")
        self.assertIn("First item", self.main_html(""))
        self.assertNotIn("Second item", self.html(""))

        def check(change, shown=(), hidden=()):
            self.assertExpires(change, expired=[""])
            html = self.main_html("")
            for text in shown:
                self.assertIn(text, html)
            for text in hidden:
                self.assertNotIn(text, html)

        # A draft is nobody's business.
        self.assertExpires(lambda: self.edit(draft, title="Second draft"), kept=[""])
        # Published, retracted, and published again.
        check(lambda: workflow.doActionFor(draft, "publish"), shown=["Second draft"])
        check(lambda: workflow.doActionFor(draft, "retract"), hidden=["Second draft"])
        check(lambda: workflow.doActionFor(draft, "publish"), shown=["Second draft"])
        # The content changes.
        check(lambda: self.edit(draft, title="New title"), shown=["New title"])
        self.assertExpires(
            lambda: self.edit(draft, description="New description"), expired=[""]
        )
        self.assertExpires(
            lambda: self.edit(draft, image=test_image()),
            expired=[""],
        )
        # assertExpires fails when the homepage shows the text and did not expire.
        self.assertExpires(
            lambda: self.edit(draft, text=RichTextValue("<p>New text</p>"))
        )
        # News elsewhere in the site, and deleted news.
        check(
            lambda: self.add(self.deep, "News Item", "third", "Third item"),
            shown=["Third item"],
        )
        check(lambda: self.news.manage_delObjects(["second"]), hidden=["New title"])
        # Something else than news.
        self.assertExpires(
            lambda: self.edit(self.leaf, title="Changed"),
            expired=[],
            kept=["", "/news", "/news/item"],
        )

    def test_homepage_collection(self):
        """A collection with the latest news is the homepage."""
        home = self.add(self.portal, "Collection", "home", "Home")
        home.query = self.collection.query
        home.sort_on = "effective"
        home.sort_reversed = True
        self.portal.setDefaultPage("home")
        transaction.commit()
        self.check_latest_news()

    def test_homepage_portlet(self):
        """The homepage is a page, with the latest news in a portlet."""
        self.add(self.portal, "Document", "home", "Home")
        self.portal.setDefaultPage("home")
        for name in ("plone.leftcolumn", "plone.rightcolumn"):
            assignments = getMultiAdapter(
                (self.portal, getUtility(IPortletManager, name=name)),
                IPortletAssignmentMapping,
            )
            for key in list(assignments):
                del assignments[key]
        assignments["news"] = news.Assignment(count=5, state=("published",))
        transaction.commit()
        self.assertIn("portletNews", self.html(""))
        self.check_latest_news()

    def test_menu(self):
        """A section is in the menu of every page."""
        self.assertExpires(
            lambda: self.edit(self.news, title="Changed"),
            expired=["/news", "/news/item", "/about/page", "/about/deep/leaf", ""],
        )

    def test_deep_menu(self):
        """With a menu of three levels, the default, the title is everywhere."""
        self.registry["plone.navigation_depth"] = 3
        transaction.commit()
        self.assertExpires(
            lambda: self.edit(self.item, title="Changed"),
            expired=["", "/about/page", "/about/deep/leaf"],
        )
        self.assertExpires(
            lambda: self.edit(self.item, text=RichTextValue("<p>New</p>")),
            expired=["/news/item"],
            kept=["", "/about/page", "/about/deep/leaf"],
        )

    def test_move(self):
        def change():
            self.portal.manage_pasteObjects(self.about.manage_cutObjects(["deep"]))

        self.assertExpires(
            change, expired=["/about", "/about/deep", "/about/deep/leaf", ""]
        )

    def test_order(self):
        self.assertExpires(
            lambda: (
                self.about.moveObjectsToTop(["deep"]),
                notify_container_modified(self.about),
            ),
            expired=["/about"],
            kept=["/news", "/news/item", "/about/latest"],
        )

    def test_setting(self):
        def change():
            self.registry["plone.site_title"] = "Changed"

        self.assertExpires(change, expired=["", "/news", "/about/page"])

    def test_abort(self):
        self.purger.reset()
        self.edit(self.item, title="Changed")
        transaction.abort()
        self.assertEqual(self.purger._async, [])

    def test_logged_in(self):
        browser = Browser(self.app)
        browser.addHeader(
            "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
        )
        browser.open(self.news.absolute_url())
        self.assertNotIn("Cache-Groups", browser.headers)

    def test_disabled(self):
        self.settings.cacheLabels = False
        transaction.commit()
        self.purger.reset()
        self.assertEqual(self.labels("/news"), set())
        self.edit(self.item, title="Changed")
        transaction.commit()
        self.assertEqual(self.expired(), set())

    def test_response_to_a_change(self):
        """The proxy can expire the pages before the editor sees the result."""
        labels = self.labels("/about/latest")
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.followRedirects = False
        browser.addHeader(
            "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
        )
        browser.open(self.item.absolute_url() + "/edit")
        browser.getControl(name="form.widgets.IDublinCore.title").value = "Changed"
        browser.getControl("Save").click()
        header = browser.headers.get("Cache-Group-Invalidation", "")
        self.assertTrue(labels & set(re.findall(r'"([^"]+)"', header)), header)

    def test_publication_date(self):
        """The cached page expires when an item is published by its date."""
        self.assertIn("s-maxage=86400", self.get("/news").headers["Cache-Control"])
        self.item.effective_date = DateTime() + 1 / 24
        self.item.reindexObject()
        transaction.commit()
        match = re.search(r"s-maxage=(\d+)", self.get("/news").headers["Cache-Control"])
        self.assertLessEqual(int(match.group(1)), 3600)


def notify_container_modified(container):
    from zope.container.contained import notifyContainerModified

    notifyContainerModified(container)
