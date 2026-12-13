"""The labels on the JSON that Volto gets."""

from plone.app.caching import dependencies
from plone.app.caching.testing import PLONE_APP_CACHING_FIXTURE
from plone.app.caching.tests import test_labels
from plone.app.caching.tests.test_utils import test_image
from plone.app.testing import applyProfile
from plone.app.testing import FunctionalTesting
from plone.app.testing import PloneSandboxLayer
from plone.app.textfield.value import RichTextValue
from plone.testing.zope import Browser

import json
import transaction


class RestAPILayer(PloneSandboxLayer):
    defaultBases = (PLONE_APP_CACHING_FIXTURE,)

    def setUpZope(self, app, configurationContext):
        import plone.rest
        import plone.restapi

        self.loadZCML(package=plone.rest, name="meta.zcml")
        self.loadZCML(package=plone.rest)
        self.loadZCML(package=plone.restapi)

    def setUpPloneSite(self, portal):
        applyProfile(portal, "plone.restapi:default")


LAYER = FunctionalTesting(
    bases=(RestAPILayer(),), name="PloneAppCaching:RestAPIFunctional"
)

LISTING = {
    "@type": "listing",
    "querystring": {
        "query": [
            {
                "i": "portal_type",
                "o": "plone.app.querystring.operation.selection.any",
                "v": ["News Item"],
            }
        ],
        "sort_on": "effective",
        "sort_order": "descending",
    },
}


class TestLabelsRestAPI(test_labels.LabelsTestCase):
    layer = LAYER

    pages = (
        "/about",
        "/about/page",
        "/about/deep/leaf",
        "/about/deep/leaf/@breadcrumbs",
        "/about/deep/leaf?expand=breadcrumbs,navigation",
        "/news",
        "/news/item",
        "/@navigation",
        "/@search?portal_type=News%20Item&metadata_fields=_all",
    )

    def get(self, path):
        browser = Browser(self.app)
        browser.addHeader("Accept", "application/json")
        browser.open(self.portal.absolute_url() + "/++api++" + path)
        return browser

    def test_cached(self):
        for path in self.pages:
            with self.subTest(path):
                self.assertIn("s-maxage=60", self.get(path).headers["Cache-Control"])

    def test_breadcrumbs(self):
        self.assertExpires(
            lambda: self.edit(self.about, title="Changed A"),
            expired=[
                "/about",
                "/about/deep/leaf/@breadcrumbs",
                "/about/deep/leaf?expand=breadcrumbs,navigation",
            ],
            kept=["/news/item"],
        )
        data = json.loads(self.get("/about/deep/leaf/@breadcrumbs").contents)
        self.assertEqual(
            [item["title"] for item in data["items"]], ["Changed A", "Deep", "A leaf"]
        )

    def test_title(self):
        self.assertExpires(
            lambda: self.edit(self.item, title="Changed"),
            expired=[
                "/news",
                "/news/item",
                "/@search?portal_type=News%20Item&metadata_fields=_all",
            ],
            kept=["/about/page", "/about/deep/leaf/@breadcrumbs", "/@navigation"],
        )

    def test_menu(self):
        self.assertExpires(
            lambda: self.edit(self.news, title="Changed"),
            expired=["/@navigation", "/about/deep/leaf?expand=breadcrumbs,navigation"],
            kept=["/about/page"],
        )

    def test_text(self):
        self.assertExpires(
            lambda: self.edit(self.item, text=RichTextValue("<p>New</p>")),
            expired=["/news/item"],
            kept=["/about/page", "/@navigation"],
        )

    def test_home_page_in_the_response(self):
        """Its title is on the page in Volto, the teasers on it are not."""
        fti = self.portal.portal_types["Plone Site"]
        fti.behaviors = (*fti.behaviors, "volto.blocks")
        teaser = {"@type": "teaser", "href": [{"@id": f"resolveuid/{self.leaf.UID()}"}]}
        self.portal.blocks = {"teaser": teaser}
        self.portal.blocks_layout = {"items": ["teaser"]}
        transaction.commit()
        page = "/about/page?expand=navroot"
        self.assertIn("about/deep/leaf", str(self.get(page).contents))
        self.pages = (page, "")
        # The response does change, but not what Volto shows of it.
        labels = {path: self.labels(path) for path in self.pages}
        self.purger.reset()
        self.edit(self.leaf, text=RichTextValue("<p>New</p>"))
        transaction.commit()
        self.assertFalse(labels[page] & self.expired())
        self.assertTrue(labels[""] & self.expired())
        self.assertExpires(
            lambda: self.edit(self.portal, title="Changed"), expired=[page]
        )
        # What Volto and add-ons request on the home page, for every page.
        site = dependencies.label("a", "/plone")
        self.assertEqual(self.labels("/@site"), {site})
        self.assertEqual(
            self.labels("/@search?portal_type=Event"),
            {site, dependencies.label("b", "/plone", "Event")},
        )
        self.assertIn(dependencies.label("i", "/plone"), self.labels("/@comments"))

    def test_listing_block(self):
        """The homepage is a page with a listing block with the latest news."""
        self.portal.portal_types.Document.behaviors += ("volto.blocks",)
        home = self.add(self.portal, "Document", "home", "Home")
        home.blocks = {"b1": LISTING}
        home.blocks_layout = {"items": ["b1"]}
        workflow = self.portal.portal_workflow
        draft = self.add(self.news, "News Item", "second", "Second", publish=False)
        transaction.commit()
        self.pages = ("/home", "/about/page")
        self.check_listing(draft, workflow)

    def test_listing_request(self):
        """Volto asks for the items of a listing block separately."""
        from urllib.parse import quote

        query = quote(json.dumps(LISTING["querystring"]))
        workflow = self.portal.portal_workflow
        draft = self.add(self.news, "News Item", "second", "Second", publish=False)
        transaction.commit()
        self.pages = (f"/@querystring-search?query={query}", "/about/page")
        self.check_listing(draft, workflow)
        self.assertIn("First item", str(self.html(self.pages[0])))

    def check_listing(self, draft, workflow):
        for change in (
            lambda: self.edit(draft, title="Draft"),
            lambda: workflow.doActionFor(draft, "publish"),
            lambda: self.edit(draft, title="New title"),
            lambda: self.edit(draft, description="New description"),
            lambda: self.edit(draft, text=RichTextValue("<p>New</p>")),
            lambda: self.edit(draft, image=test_image()),
            lambda: workflow.doActionFor(draft, "retract"),
            lambda: self.news.manage_delObjects(["second"]),
        ):
            # Fails when the JSON is different and did not expire.
            self.assertExpires(change, kept=["/about/page"])
