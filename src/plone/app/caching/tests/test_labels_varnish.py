"""All scenarios again, with a real Varnish in front of Plone.

Needs Docker, and the name of an image of plone-varnish 2.0.0 or later::

    PLONE_VARNISH_IMAGE=ghcr.io/zestsoftware/plone-varnish:2.0.0 zope-testrunner ...
"""

from pathlib import Path
from plone.app.caching import dependencies
from plone.app.caching import labels
from plone.app.caching.testing import PLONE_APP_CACHING_FIXTURE
from plone.app.caching.tests import test_labels
from plone.app.caching.tests import test_labels_restapi
from plone.app.testing import FunctionalTesting
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import SITE_OWNER_PASSWORD
from plone.cachepurging.interfaces import ICachePurgingSettings
from plone.cachepurging.interfaces import IPurger
from plone.cachepurging.purger import DefaultPurger
from plone.registry.interfaces import IRegistry
from plone.testing import Layer
from plone.testing.zope import WSGIServer
from Products.SiteAccess.VirtualHostMonster import manage_addVirtualHostMonster
from unittest import mock
from zope.component import getUtility
from zope.component import provideUtility

import os
import requests
import subprocess
import sys
import tempfile
import threading
import time
import transaction
import unittest

IMAGE = os.environ.get("PLONE_VARNISH_IMAGE")
HOST = "plone.test"
ROOT = f"/VirtualHostBase/http/{HOST}:80/plone/VirtualHostRoot"


def docker(*args):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class PloneServer(WSGIServer):
    """Plone where the Varnish container can reach it."""

    def setUpServer(self):
        if sys.platform == "linux":
            # Docker Desktop forwards to localhost.  Docker on Linux doesn't.
            self.host = "0.0.0.0"
        super().setUpServer()


class VarnishLayer(Layer):
    defaultBases = (PloneServer(),)

    def setUp(self):
        source = Path(__file__).parent / "data" / "varnish.vcl"
        self.directory = tempfile.TemporaryDirectory()
        vcl = Path(self.directory.name) / "default.vcl"
        vcl.write_text(source.read_text().replace("@PORT@", str(self["port"])))
        vcl.chmod(0o644)
        self.container = docker(
            "run",
            "--detach",
            "--add-host=host.docker.internal:host-gateway",
            "--publish=127.0.0.1::80",
            f"--volume={vcl}:/etc/varnish/default.vcl:ro",
            IMAGE,
            "-p",
            "vcc_feature=-err_unref",
        )
        address = docker("port", self.container, "80/tcp").splitlines()[0]
        self["varnish"] = f"http://{address}"
        for _ in range(50):
            try:
                # Answered by Varnish itself.
                requests.request("PURGE", self["varnish"] + "/", timeout=2)
                return
            except requests.ConnectionError:
                time.sleep(0.2)
        raise RuntimeError(docker("logs", self.container))

    def tearDown(self):
        docker("rm", "--force", self.container)
        self.directory.cleanup()
        del self["varnish"]


if IMAGE:
    LAYER = FunctionalTesting(
        bases=(PLONE_APP_CACHING_FIXTURE, VarnishLayer()),
        name="PloneAppCaching:VarnishFunctional",
    )


class ThroughVarnish:
    """Replaces the comparison of labels with what a visitor gets."""

    headers = {"Host": HOST}
    prefix = ""

    def setUp(self):
        super().setUp()
        if "virtual_hosting" not in self.app.objectIds():
            manage_addVirtualHostMonster(self.app, "virtual_hosting")
        self.varnish = self.layer["varnish"]
        # The pages of the previous test.
        response = requests.request("BAN", self.varnish + "/", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.old_purger = self.purger
        self.purger = DefaultPurger()
        provideUtility(self.purger, IPurger)
        registry = getUtility(IRegistry)
        registry.forInterface(ICachePurgingSettings).cachingProxies = (self.varnish,)
        transaction.commit()
        self.wait()

    def tearDown(self):
        self.purger.stopThreads(wait=True)
        provideUtility(self.old_purger, IPurger)
        super().tearDown()

    def wait(self):
        """Until all PURGE requests are sent."""
        for _ in range(500):
            if all(queue.empty() for queue in self.purger.queues.values()):
                break
            time.sleep(0.01)
        # The last one is out of the queue, but maybe not answered yet.
        time.sleep(0.1)

    def visit(self, path, **headers):
        return requests.get(
            self.varnish + self.prefix + (path or "/"),
            headers={**self.headers, **headers},
            allow_redirects=False,
        )

    def html(self, path):
        return self.visit(path).text

    def origin(self, path):
        """What Plone says now."""
        host, port = self.layer["host"], self.layer["port"]
        return requests.get(
            f"http://{host}:{port}{ROOT}{self.prefix}{path or '/'}",
            headers=self.headers,
            allow_redirects=False,
        ).text

    def assertExpires(self, change, expired=(), kept=()):
        # The purge of what the test itself has added.
        self.wait()
        for path in self.pages:
            status = 404 if path in self.missing else 200
            self.assertEqual(self.visit(path).status_code, status, path)
            self.assertEqual(
                self.visit(path).headers["X-Cache"], "HIT", f"{path} is not cached"
            )
        change()
        transaction.commit()
        self.wait()
        different = set()
        for path in self.pages:
            response = self.visit(path)
            with self.subTest(path=path):
                self.assertEqual(response.text, self.origin(path), "stale")
            if response.headers["X-Cache"] != "HIT":
                different.add(path)
        self.assertEqual(set(expired) - different, set(), "not expired")


@unittest.skipUnless(IMAGE, "PLONE_VARNISH_IMAGE is not set")
class TestLabelsVarnish(ThroughVarnish, test_labels.TestLabels):
    if IMAGE:
        layer = LAYER

    # About the headers of Plone: nothing to see behind Varnish.
    test_abort = None
    test_disabled = None
    test_file_is_a_stream = None
    test_logged_in = None
    test_publication_date = None

    def test_visit_during_a_save(self):
        """A page that was rendered before the save, but arrives after it."""
        rendered = threading.Event()
        saved = threading.Event()
        original = labels.Labels.set_headers

        def set_headers(transform):
            original(transform)
            if not rendered.is_set():
                rendered.set()
                saved.wait(10)

        with mock.patch.object(labels.Labels, "set_headers", set_headers):
            visitor = threading.Thread(target=self.visit, args=("/news/item",))
            visitor.start()
            self.assertTrue(rendered.wait(10))
            self.edit(self.item, title="Changed")
            with mock.patch.object(dependencies, "REPEAT_AFTER", 1):
                transaction.commit()
            self.wait()
            saved.set()
            visitor.join()
        # This visitor was too early.  The others must get the new title.
        deadline = time.time() + 3
        while "Changed" not in self.html("/news/item"):
            self.assertLess(time.time(), deadline, "stale")
            time.sleep(0.2)

    def test_expired_page_is_rendered_again(self):
        """Not a 304 because of an ETag that does not know what changed."""
        registry = getUtility(IRegistry)
        registry[
            "plone.app.caching.moderateCaching.plone.content.folderView.ramCache"
        ] = True
        transaction.commit()
        self.wait()
        self.assertNotIn("Other title", self.html("/news"))
        page = self.visit("/news")
        self.assertEqual(page.headers["X-Cache"], "HIT")
        old = {"If-None-Match": page.headers["ETag"]}
        self.assertEqual(self.visit("/news", **old).status_code, 304)
        registry["plone.site_title"] = "Other title"
        transaction.commit()
        self.wait()
        self.assertIn("Other title", self.origin("/news"))
        # A browser that has the old page.
        self.assertIn("Other title", self.visit("/news", **old).text)
        self.assertIn("Other title", self.html("/news"))

    def test_headers(self):
        """Labels stay between Plone and Varnish."""
        self.assertNotIn("Cache-Groups", self.visit("/news").headers)
        self.assertNotIn("xkey", self.visit("/news").headers)

    def test_response_to_a_change(self):
        """The pages have expired before the editor gets the response."""
        # Without PURGE requests.
        getUtility(IRegistry).forInterface(ICachePurgingSettings).cachingProxies = (
            "http://127.0.0.1:9",
        )
        transaction.commit()
        self.visit("/about/latest")
        self.assertEqual(self.visit("/about/latest").headers["X-Cache"], "HIT")
        response = requests.delete(
            self.varnish + "/news/item",
            # plone-varnish blocks a DELETE that does not ask for JSON, as WebDAV.
            headers={**self.headers, "Accept": "application/json"},
            auth=(SITE_OWNER_NAME, SITE_OWNER_PASSWORD),
        )
        self.assertLess(response.status_code, 300, response.text)
        self.assertNotIn("Cache-Group-Invalidation", response.headers)
        self.assertNotIn("First item", self.html("/about/latest"))


if IMAGE:
    REST_LAYER = FunctionalTesting(
        bases=(test_labels_restapi.RestAPILayer(), VarnishLayer()),
        name="PloneAppCaching:VarnishRestAPIFunctional",
    )


@unittest.skipUnless(IMAGE, "PLONE_VARNISH_IMAGE is not set")
class TestLabelsVarnishRestAPI(ThroughVarnish, test_labels_restapi.TestLabelsRestAPI):
    if IMAGE:
        layer = REST_LAYER
    headers = {"Host": HOST, "Accept": "application/json"}
    prefix = "/++api++"

    # About the headers of Plone.
    test_cached = None
    test_home_page_in_the_response = None

    def get(self, path):
        response = self.visit(path)
        response.contents = response.text
        return response
