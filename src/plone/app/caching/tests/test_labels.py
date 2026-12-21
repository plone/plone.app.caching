from DateTime import DateTime
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib.resources import files
from plone.app.caching import dependencies
from plone.app.caching.interfaces import IPloneCacheSettings
from plone.app.caching.testing import PLONE_APP_CACHING_FIXTURE
from plone.app.caching.testing import PLONE_APP_CACHING_FUNCTIONAL_TESTING
from plone.app.caching.tests.test_utils import test_image
from plone.app.discussion.interfaces import IConversation
from plone.app.discussion.interfaces import IDiscussionSettings
from plone.app.multilingual.browser.setup import SetupMultilingualSite
from plone.app.multilingual.interfaces import ITranslationManager
from plone.app.portlets.browser.editmanager import ManagePortletAssignments
from plone.app.portlets.portlets import news
from plone.app.portlets.utils import assignment_mapping_from_key
from plone.app.testing import applyProfile
from plone.app.testing import FunctionalTesting
from plone.app.testing import PloneSandboxLayer
from plone.app.testing import setRoles
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.app.testing import TEST_USER_ID
from plone.app.textfield.value import RichTextValue
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.caching.interfaces import ICacheSettings
from plone.namedfile.file import NamedBlobFile
from plone.namedfile.file import NamedBlobImage
from plone.portlet.collection import collection
from plone.portlet.static import static
from plone.portlets.constants import CONTENT_TYPE_CATEGORY
from plone.portlets.constants import CONTEXT_CATEGORY
from plone.portlets.interfaces import ILocalPortletAssignmentManager
from plone.portlets.interfaces import IPortletAssignmentMapping
from plone.portlets.interfaces import IPortletManager
from plone.registry.interfaces import IRegistry
from plone.testing.zope import Browser
from Products.Five import BrowserView
from unittest import mock
from urllib.error import HTTPError
from z3c.caching.registry import register as register_ruleset
from z3c.caching.registry import unregister as unregister_ruleset
from zope.component import adapter
from zope.component import createObject
from zope.component import getGlobalSiteManager
from zope.component import getMultiAdapter
from zope.component import getUtility
from zope.component import provideHandler
from zope.component.hooks import setSite
from zope.event import notify
from zope.interface import Interface
from zope.lifecycleevent import ObjectModifiedEvent
from ZPublisher.interfaces import IPubSuccess
from ZPublisher.Iterators import IStreamIterator

import plone.app.multilingual
import re
import subprocess
import sys
import threading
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

    # The pages that do not exist, before the change.
    missing = ()

    layer = PLONE_APP_CACHING_FUNCTIONAL_TESTING

    def setUp(self):
        # No PURGE of one test during the next one.
        patcher = mock.patch.object(dependencies, "REPEAT_AFTER", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = self.layer["app"]
        self.portal = self.layer["portal"]
        applyProfile(self.portal, "plone.app.caching:with-cache-labels")
        self.registry = getUtility(IRegistry)
        settings = self.registry.forInterface(ICacheSettings)
        settings.enabled = True
        purging = self.registry.forInterface(ICachePurgingSettings)
        purging.enabled = True
        purging.cachingProxies = ("http://varnish",)
        self.settings = self.registry.forInterface(IPloneCacheSettings, check=False)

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
        browser.raiseHttpErrors = path not in self.missing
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
        for url in self.purger._async + self.purger._sync:
            if dependencies.PURGE_VIEW in url:
                labels.update(url.rpartition("/")[2].split(","))
        return labels

    def assertExpires(self, change, expired=(), kept=()):
        pages = {path: self.labels(path) for path in self.pages}
        html = {path: self.html(path) for path in self.pages}
        for path, labels in pages.items():
            self.assertTrue(labels, f"{path} has no labels")
            self.assertLessEqual(len(labels), 16, f"{path} has too many labels")
        self.purger.reset()
        change()
        transaction.commit()
        sent = self.expired()
        # For Volto.
        self.assertTrue(not sent or "any" in sent)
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

    def test_text_after_a_change_of_the_content_type(self):
        """That changes an internal interface of each item, at its next edit."""
        self.registry["plone.navigation_depth"] = 3
        self.portal.portal_types.Document.description = "Changed"
        transaction.commit()
        self.assertExpires(
            lambda: self.edit(self.page, text=RichTextValue("<p>Other text</p>")),
            expired=["/about/page"],
            kept=["", "/news", "/news/item", "/about/deep/leaf"],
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

    def portlets(self, context, manager="plone.rightcolumn"):
        """As the management page gets them."""
        path = "/".join(context.getPhysicalPath())
        return self.app.unrestrictedTraverse(f"{path}/++contextportlets++{manager}")

    def test_portlet_in_folder(self):
        """A portlet is also on everything below its folder."""
        self.pages = ("", "/news", "/about", "/about/page", "/about/deep/leaf")
        below = ["/about", "/about/page", "/about/deep/leaf"]
        others = ["", "/news"]
        first = static.Assignment(header="One", text="<p>Text one</p>")
        second = static.Assignment(header="Two", text="<p>Text two</p>")
        portlets = self.portlets(self.about)
        request = self.layer["request"]

        def view():
            view = ManagePortletAssignments(self.portlets(self.about), request)
            view.authorize = view.finish_portlet_change = lambda: None
            return view

        def edit():
            assignment = self.portlets(self.about)["one"]
            assignment.header = "Changed"
            notify(ObjectModifiedEvent(assignment))

        for name, change in (
            ("add", lambda: portlets.__setitem__("one", first)),
            ("add second", lambda: portlets.__setitem__("two", second)),
            ("edit", edit),
            ("move", lambda: view().move_portlet_down("one")),
            ("hide", lambda: view().toggle_visibility("one")),
            ("show", lambda: view().toggle_visibility("one")),
            ("delete", lambda: view().delete_portlet("one")),
        ):
            with self.subTest(name):
                self.assertExpires(change, expired=below, kept=others)
        self.assertNotIn("Text one", self.html("/about/page"))
        self.assertIn("Text two", self.html("/about/page"))

    def test_portlet_and_default_page(self):
        """The folder shows its default page, with the portlets of both."""
        self.about.setDefaultPage("page")
        transaction.commit()
        self.pages = ("/about", "/about/page", "/about/deep/leaf", "/news")
        self.assertIn("A page", self.main_html("/about"))
        for context, name, expired, kept in (
            (self.about, "Folder", self.pages[:3], ["/news"]),
            (self.page, "Page", self.pages[:2], ["/about/deep/leaf", "/news"]),
        ):
            portlets = self.portlets(context)
            portlet = static.Assignment(header=name, text=f"<p>On {name}</p>")
            with self.subTest(f"add to {name}"):
                self.assertExpires(
                    lambda: portlets.__setitem__("one", portlet), expired, kept
                )
                self.assertIn(f"On {name}", self.html("/about"))
            with self.subTest(f"delete from {name}"):
                self.assertExpires(
                    lambda: self.portlets(context).__delitem__("one"), expired, kept
                )
                self.assertNotIn(f"On {name}", self.html("/about"))

    def test_view_and_default_page(self):
        """What the folder shows at its own address."""
        self.add(self.about, "Document", "second", "Second page")

        # Not a listing: it does not depend on what is in the folder.
        class Plain(BrowserView):
            def __call__(self):
                return "<html><body>Plain</body></html>"

        view = (Plain, (Interface, Interface), Interface, "plain")
        getGlobalSiteManager().registerAdapter(*view)
        self.addCleanup(getGlobalSiteManager().unregisterAdapter, *view)
        # A view without a rule is not cached at all.
        register_ruleset(Plain, "plone.content.folderView")
        self.addCleanup(unregister_ruleset, Plain)
        self.about.setLayout("plain")
        transaction.commit()
        self.pages = ("/about", "/news/item", "/about/deep")
        kept = ["/news/item", "/about/deep"]
        other_text = RichTextValue("<p>Other</p>", "text/html", "text/html")
        for name, change in (
            ("default page", lambda: self.about.setDefaultPage("page")),
            ("other page", lambda: self.about.setDefaultPage("second")),
            ("text", lambda: self.edit(self.about["second"], text=other_text)),
            ("no page", lambda: self.about.setDefaultPage(None)),
            ("view", lambda: self.about.setLayout("summary_view")),
            ("other view", lambda: self.about.setLayout("tabular_view")),
            ("page again", lambda: self.about.setDefaultPage("page")),
            ("view instead of page", lambda: self.about.setLayout("listing_view")),
        ):
            with self.subTest(name):
                self.assertExpires(change, expired=["/about"], kept=kept)

    def test_block_portlets(self):
        """A folder that does not show the portlets of the folders above it."""
        self.portlets(self.portal)["one"] = static.Assignment(
            header="One", text="<p>Text one</p>"
        )
        transaction.commit()
        self.assertIn("Text one", self.html("/about/page"))
        manager = getUtility(IPortletManager, name="plone.rightcolumn")
        assignable = getMultiAdapter(
            (self.about, manager), ILocalPortletAssignmentManager
        )
        self.assertExpires(
            lambda: assignable.setBlacklistStatus(CONTEXT_CATEGORY, True),
            expired=["/about", "/about/page"],
            kept=["", "/news", "/news/item"],
        )
        self.assertNotIn("Text one", self.html("/about/page"))

    def test_portlet_for_a_content_type(self):
        mapping = assignment_mapping_from_key(
            self.portal, "plone.rightcolumn", CONTENT_TYPE_CATEGORY, "News Item", True
        )
        transaction.commit()
        self.assertExpires(
            lambda: mapping.__setitem__(
                "one", static.Assignment(header="One", text="<p>Text one</p>")
            ),
            expired=["/news/item"],
        )
        self.assertIn("Text one", self.html("/news/item"))

    def test_image(self):
        self.portal.invokeFactory("Image", "image", title="Image", image=test_image())
        image = self.portal["image"]
        transaction.commit()
        scale = image.restrictedTraverse("@@images").scale("image", scale="mini")
        transaction.commit()
        self.pages = (
            scale.url.replace(self.portal.absolute_url(), ""),
            "/image/@@images/image/mini",
            "/image/@@images/image",
            "/image/@@download/image",
        )
        self.assertExpires(lambda: self.edit(self.page, title="Other"), kept=self.pages)
        self.assertExpires(lambda: self.edit(image, title="Other"), expired=self.pages)

    def test_image_size(self):
        """Another size of a scale: the image itself did not change."""
        data = (files("plone.namedfile") / "tests" / "image.jpg").read_bytes()
        self.portal.invokeFactory("Image", "photo", title="Photo")
        self.portal["photo"].image = NamedBlobImage(data, filename="photo.jpg")
        self.registry["plone.allowed_sizes"] = ["mini 200:200"]
        transaction.commit()
        path = "/photo/@@images/image/mini"
        self.pages = (path,)
        # A new scale is not a stream yet.
        self.get(path)
        old = self.get(path)

        def change():
            self.registry["plone.allowed_sizes"] = ["mini 100:100"]

        self.assertExpires(change, expired=self.pages)
        # A proxy or browser that has the old one asks if it changed: no 304.
        browser = Browser(self.app)
        browser.addHeader("If-Modified-Since", old.headers["Last-Modified"])
        browser.addHeader("If-None-Match", old.headers["ETag"])
        browser.open(self.portal.absolute_url() + path)
        self.assertLess(len(browser.contents), len(old.contents))
        self.assertNotEqual(browser.headers["ETag"], old.headers["ETag"])

    def test_file_is_a_stream(self):
        """A large file is never in memory completely."""
        self.portal.invokeFactory("File", "report", title="Report")
        data = b"text" * 100_000
        self.portal["report"].file = NamedBlobFile(data, filename="report.txt")
        transaction.commit()
        bodies = []

        @adapter(IPubSuccess)
        def remember_body(event):
            bodies.append(event.request.response.body)

        provideHandler(remember_body)
        self.addCleanup(getGlobalSiteManager().unregisterHandler, remember_body)
        browser = self.get("/report/@@download/file")
        self.assertEqual(len(browser.contents), len(data))
        self.assertTrue(IStreamIterator.providedBy(bodies[-1]), type(bodies[-1]))
        self.assertIn("Cache-Groups", browser.headers)
        self.assertIn("stale-if-error=86400", browser.headers["Cache-Control"])

    def test_missing_page(self):
        """Somebody tries an address before there is a page."""
        self.missing = ("/about/new", "/about/new/below", "/about/other")
        self.pages = ("/about/page", *self.missing)
        self.assertExpires(
            lambda: self.add(self.about, "Folder", "new", "New"),
            expired=["/about/new"],
            kept=["/about/other"],
        )
        self.missing = ("/about/new/below", "/about/other")
        self.assertIn("New", self.main_html("/about/new"))
        self.assertExpires(
            lambda: self.add(self.about["new"], "Document", "below", "Below"),
            expired=["/about/new/below"],
            kept=["/about/other"],
        )
        self.missing = ("/about/other",)
        self.assertExpires(
            lambda: self.about.manage_renameObject("new", "other"),
            expired=["/about/other"],
        )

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
        self.assertEqual(self.expired(), set())

    def test_logged_in(self):
        browser = Browser(self.app)
        browser.addHeader(
            "Authorization", f"Basic {SITE_OWNER_NAME}:{SITE_OWNER_PASSWORD}"
        )
        browser.open(self.news.absolute_url())
        self.assertNotIn("Cache-Groups", browser.headers)
        # No proxy may keep this page, also one that does not look at cookies.
        self.assertIn("private", browser.headers["Cache-Control"])
        self.assertNotIn("s-maxage", browser.headers["Cache-Control"])
        self.assertNotIn("stale-if-error", browser.headers["Cache-Control"])

    def test_comment(self):
        """Comments are below the page, in the catalog."""
        applyProfile(self.portal, "plone.app.discussion:default")
        registry = self.registry.forInterface(IDiscussionSettings, check=False)
        registry.globally_enabled = True
        self.page.allow_discussion = True
        transaction.commit()

        def add():
            comment = createObject("plone.Comment")
            comment.text = "First comment"
            IConversation(self.page).addComment(comment)

        def delete():
            conversation = IConversation(self.page)
            del conversation[next(iter(conversation.getComments())).comment_id]

        self.assertExpires(add, expired=["/about/page"], kept=["/news/item"])
        self.assertIn("First comment", self.html("/about/page"))
        self.assertExpires(delete, expired=["/about/page"], kept=["/news/item"])

    def test_site_before_the_upgrade(self):
        """The package is new, but the upgrade step did not run yet."""
        name = f"{IPloneCacheSettings.__identifier__}.cacheLabels"
        del self.registry.records[name]
        setup = self.portal.portal_setup
        setup.setLastVersionForProfile("plone.app.caching:default", "3")
        transaction.commit()
        self.assertIn("A page", self.html("/about/page"))
        self.assertNotIn("Cache-Groups", self.get("/about/page").headers)
        setup.upgradeProfile("plone.app.caching:default")
        self.assertIs(self.registry[name], False)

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

    def test_stale_if_error(self):
        """While Plone is down, the proxy may serve the page that it has."""
        self.assertIn(
            "stale-if-error=86400", self.get("/news").headers["Cache-Control"]
        )

    def test_publication_date(self):
        """The cached page expires when an item is published by its date."""
        self.assertIn("s-maxage=600", self.get("/news").headers["Cache-Control"])
        self.item.effective_date = DateTime() + 5 / 1440
        self.item.reindexObject()
        transaction.commit()
        match = re.search(r"s-maxage=(\d+)", self.get("/news").headers["Cache-Control"])
        self.assertLessEqual(int(match.group(1)), 300)
        self.assertGreater(int(match.group(1)), 200)


SCRIPT = """
from plone.app.caching import dependencies
from plone.cachepurging.interfaces import IPurger
from plone.cachepurging.purger import DefaultPurger
from zope.component import provideUtility
import sys

provideUtility(DefaultPurger(), IPurger)
dependencies.REPEAT_AFTER = 1
pending = dependencies.Pending((sys.argv[1],))
pending.labels.add("label")
pending.send(True)
"""


class TestManyItems(LabelsTestCase):
    """A listing that loads each item: not a label for each of them."""

    pages = ("", "/many", "/news", "/about/page", "/elsewhere")

    def setUp(self):
        super().setUp()
        self.many = self.add(self.portal, "Folder", "many", "Many")
        for number in range(60):
            self.add(self.many, "Document", f"page-{number}", f"Page {number}")
        # Shows the same items, from another place.
        self.elsewhere = self.add(self.portal, "Collection", "elsewhere", "Elsewhere")
        self.elsewhere.query = [
            {
                "i": "portal_type",
                "o": "plone.app.querystring.operation.selection.any",
                "v": ["Document"],
            }
        ]
        for item in (self.many, self.elsewhere):
            item.item_count = item.limit = 1000
        self.many.setLayout("full_view")
        self.elsewhere.setLayout("full_view")
        transaction.commit()

    def test_number_of_labels(self):
        for path in ("/many", "/elsewhere"):
            with self.subTest(path=path):
                self.assertIn("Page 1", self.main_html(path))
                self.assertLessEqual(len(self.labels(path)), 16)

    def test_text_of_an_item(self):
        self.assertExpires(
            lambda: self.edit(self.many["page-3"], text=RichTextValue("<p>New</p>")),
            expired=["/many", "/elsewhere"],
            kept=["", "/news", "/about/page"],
        )

    def test_delete_an_item(self):
        self.assertExpires(
            lambda: self.many.manage_delObjects(["page-3"]),
            expired=["/many", "/elsewhere"],
            kept=["/news"],
        )

    def test_view_of_an_item(self):
        """That does not change the catalog."""
        self.assertExpires(
            lambda: self.many["page-3"].setLayout("document_view"),
            expired=["/many", "/elsewhere"],
            kept=["", "/news", "/about/page"],
        )


class TestMenu(LabelsTestCase):
    """One label for all content types in the menu, not one for each."""

    def setUp(self):
        super().setUp()
        self.registry["plone.navigation_depth"] = 3
        transaction.commit()

    def test_changes(self):
        self.assertExpires(
            lambda: self.edit(self.leaf, title="Changed"), expired=self.pages
        )

    def test_menu_with_fewer_levels(self):
        """That is for the page to decide, as in Volto."""
        query = {"path": {"query": "/plone", "depth": 1}, "exclude_from_nav": False}
        query["portal_type"] = self.registry["plone.displayed_types"]
        (label,) = dependencies.labels_of_search(query, "/plone")
        self.assertIn(label, dependencies.labels_of_navigation("/plone/news", "/plone"))
        self.assertNotIn(
            label, dependencies.labels_of_navigation("/plone/news/item", "/plone")
        )

    def test_type_that_is_not_in_the_menu(self):
        file = self.add(self.deep, "File", "file", "File", publish=False)
        transaction.commit()
        self.assertExpires(
            lambda: self.edit(file, title="Changed"),
            expired=["/about/deep"],
            kept=["", "/news/item", "/about/page"],
        )

    def test_draft_at_the_top(self):
        self.assertExpires(
            lambda: self.add(self.portal, "Folder", "draft", "Draft", publish=False),
            kept=["/news/item", "/about/page"],
        )
        self.assertExpires(
            lambda: self.portal.manage_delObjects(["draft"]),
            kept=["/news/item", "/about/page"],
        )
        # That was not a change of the order, this is.
        self.assertExpires(
            lambda: self.portal.moveObjectsToTop(["about"]), expired=self.pages
        )

    def test_types_in_the_menu(self):
        types = self.registry["plone.displayed_types"]
        self.assertExpires(
            lambda: self.registry.__setitem__(
                "plone.displayed_types", tuple(t for t in types if t != "News Item")
            ),
            expired=self.pages,
        )


class TestSearch(unittest.TestCase):
    """The labels of a search in the catalog."""

    layer = PLONE_APP_CACHING_FUNCTIONAL_TESTING

    def assertLabels(self, query, *expected):
        self.assertEqual(
            dependencies.labels_of_search(query, "/plone"),
            {dependencies.label(*key) for key in expected},
        )

    def test_listings(self):
        self.assertLabels({}, ("b", "/plone", ""))
        self.assertLabels({"Subject": "x"}, ("b", "/plone", ""))
        self.assertLabels({"portal_type": "Event"}, ("b", "/plone", "Event"))
        self.assertLabels(
            {"portal_type": {"query": ["Event", "File"]}, "path": "/plone/a/"},
            ("b", "/plone/a", "Event"),
            ("b", "/plone/a", "File"),
        )
        self.assertLabels({"portal_type": {"not": "Event"}}, ("b", "/plone", ""))
        self.assertLabels({"portal_type": list("abcde")}, ("b", "/plone", ""))
        self.assertLabels({"object_provides": "x.IX"}, ("b", "/plone", "x.IX"))

    def test_paths(self):
        path = {"query": "/plone/a", "depth": 1}
        self.assertLabels({"path": path}, ("c", "/plone/a"))
        self.assertLabels({"path": {**path, "depth": 0}}, ("i", "/plone/a"))
        self.assertLabels({"path": {**path, "depth": 2}}, ("b", "/plone/a", ""))
        self.assertLabels({"path": {**path, "depth": "x"}}, ("b", "/plone/a", ""))
        self.assertLabels({"path": "/"}, ("b", "/plone", ""))
        # Finds nothing, until there is something at that path.
        self.assertLabels({"path": "/plone-2/a"}, ("b", "/plone-2/a", ""))
        path = {"query": "/plonehttp://nohost/plone/a", "depth": 0}
        self.assertLabels({"path": path}, ("i", path["query"]))

    def test_items(self):
        self.assertLabels({"UID": ["a", "b"]}, ("i", "a"), ("i", "b"))
        self.assertLabels({"UID": None})
        self.assertLabels({"UID": None, "Title": "x"}, ("b", "/plone", ""))
        self.assertLabels({"UID": {"not": "a"}}, ("b", "/plone", ""))
        self.assertLabels({"TranslationGroup": "x"}, ("t", "x"))


class TestRelations(LabelsTestCase):
    """Relations that are not a search of the page itself."""

    def setUp(self):
        super().setUp()
        # Without portlets: those have relations of their own.
        for manager in ("plone.leftcolumn", "plone.rightcolumn"):
            mapping = self.portlets(manager)
            for name in list(mapping):
                del mapping[name]
        self.pages = ("/news/item", "/about/page")
        transaction.commit()

    def portlets(self, manager):
        return assignment_mapping_from_key(
            self.portal, manager, CONTEXT_CATEGORY, "/plone"
        )

    def link(self, item, *targets):
        links = "".join(
            f'<a href="resolveuid/{target.UID()}">Link</a>' for target in targets
        )
        self.edit(item, text=RichTextValue(f"<p>{links}</p>", "text/html"))
        transaction.commit()

    def test_link_in_a_text(self):
        """Plone itself can still show the old address: that is in its memory."""
        self.link(self.item, self.leaf)
        for _ in range(2):
            # Also when the text comes from memory.
            self.assertExpires(
                lambda: self.edit(self.leaf, title="Changed"),
                expired=["/news/item"],
                kept=["/about/page"],
            )
        transaction.savepoint(optimistic=True)
        self.assertExpires(
            lambda: self.deep.manage_renameObject("leaf", "moved"),
            expired=["/news/item"],
            kept=["/about/page"],
        )

    def test_too_many_links(self):
        """That page expires with each change, also of a private item."""
        targets = [
            self.add(self.deep, "Document", f"d{number}", "D", publish=False)
            for number in range(40)
        ]
        self.link(self.item, *targets)
        self.assertExpires(
            lambda: self.edit(targets[0], title="Changed"),
            expired=["/news/item"],
            kept=["/about/page"],
        )

    def test_next_and_previous(self):
        self.about.nextPreviousEnabled = True
        self.add(self.about, "Document", "second", "Second page")
        self.about.moveObjectsToTop(["page", "second"])
        for item in (self.page, self.about["second"]):
            item.exclude_from_nav = True
            item.reindexObject()
        transaction.commit()
        self.assertIn("Second page", self.html("/about/page"))
        for change in (
            lambda: self.edit(self.about["second"], title="Changed"),
            lambda: self.about.manage_delObjects(["second"]),
        ):
            self.assertExpires(change, expired=["/about/page"], kept=["/news/item"])

    def test_settings_of_a_collection_in_a_portlet(self):
        self.portlets("plone.leftcolumn")["latest"] = collection.Assignment(
            header="Latest", uid=self.collection.UID(), limit=0
        )
        self.pages = ("/about/page", "/about/deep/leaf")
        transaction.commit()
        self.assertIn("First item", self.html("/about/page"))
        query = [{**self.collection.query[0], "v": ["Image"]}]
        self.assertExpires(
            lambda: self.edit(self.collection, query=query), expired=self.pages
        )


class MultilingualLayer(PloneSandboxLayer):
    defaultBases = (PLONE_APP_CACHING_FIXTURE,)

    def setUpZope(self, app, configurationContext):
        self.loadZCML(package=plone.app.multilingual)
        self.loadZCML(package=plone.app.multilingual, name="overrides.zcml")

    def setUpPloneSite(self, portal):
        getUtility(IRegistry)["plone.available_languages"] = ["en", "nl"]
        applyProfile(portal, "plone.app.multilingual:default")


MULTILINGUAL_LAYER = FunctionalTesting(
    bases=(MultilingualLayer(),), name="PloneAppCaching:Multilingual"
)


class TestTranslations(LabelsTestCase):
    """A change does not expire the translations, unless their link changes."""

    layer = MULTILINGUAL_LAYER
    pages = ("/en/page", "/nl/pagina")

    def setUp(self):
        super().setUp()
        SetupMultilingualSite(self.portal).setupSite(self.portal)
        page = self.add(self.portal.en, "Document", "page", "Page")
        self.translation = self.add(self.portal.nl, "Document", "pagina", "Pagina")
        for item, language in ((page, "en"), (self.translation, "nl")):
            item.setLanguage(language)
            item.reindexObject()
        ITranslationManager(page).register_translation("nl", self.translation)
        transaction.commit()

    def test_edit(self):
        for values in ({"title": "Changed"}, {"text": RichTextValue("<p>New</p>")}):
            self.assertExpires(
                lambda: self.edit(self.translation, **values),
                expired=["/nl/pagina"],
                kept=["/en/page"],
            )

    def test_link(self):
        workflow = self.portal.portal_workflow
        for transition in ("retract", "publish"):
            self.missing = ("/nl/pagina",)
            self.pages = ("/en/page",)
            # The links are in memory now.
            self.html("/en/page")
            self.assertExpires(
                lambda: workflow.doActionFor(self.translation, transition),
                expired=["/en/page"],
            )


class TestOutsideASite(unittest.TestCase):
    layer = PLONE_APP_CACHING_FUNCTIONAL_TESTING

    def test_health_check(self):
        setSite(None)
        self.addCleanup(setSite, self.layer["portal"])
        browser = Browser(self.layer["app"])
        with self.assertNoLogs("plone.transformchain", "ERROR"):
            browser.open("http://nohost/ok")
        self.assertNotIn("Cache-Groups", browser.headers)


WITHOUT_PORTLETS = """
import sys

# As if they are not installed.  Plone itself still needs them.
import Products.CMFPlone.CatalogTool
sys.modules["plone.app.portlets"] = sys.modules["plone.portlets"] = None
for name in list(sys.modules):
    if name.startswith(("plone.app.portlets.", "plone.portlets.")):
        del sys.modules[name]

from plone.app.caching import patches

assert patches.portlets is None
patches.apply()
"""


class TestWithoutPortlets(unittest.TestCase):
    def test_patches(self):
        subprocess.run([sys.executable, "-c", WITHOUT_PORTLETS], check=True)


class TestScript(unittest.TestCase):
    def test_script_ends(self):
        """A script sends everything before it ends, and it does end."""
        received = []

        class Proxy(BaseHTTPRequestHandler):
            def do_PURGE(self):
                received.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        subprocess.run([sys.executable, "-c", SCRIPT, url], check=True, timeout=60)
        self.assertEqual(received, ["/@@purge-labels/label"] * 2)


def notify_container_modified(container):
    from zope.container.contained import notifyContainerModified

    notifyContainerModified(container)
