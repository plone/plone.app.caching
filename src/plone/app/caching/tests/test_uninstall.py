from plone.app.caching.testing import PLONE_APP_CACHING_FUNCTIONAL_TESTING
from plone.app.testing import applyProfile
from plone.registry.interfaces import IRegistry
from zope.component import getUtility

import unittest


class TestFullUninstall(unittest.TestCase):
    """Test to remove ALL registry settings"""

    layer = PLONE_APP_CACHING_FUNCTIONAL_TESTING

    def setUp(self):
        self.app = self.layer["app"]
        self.portal = self.layer["portal"]

        applyProfile(self.portal, "plone.app.caching:with-caching-proxy")

    def test_uninstall(self):

        self.registry = getUtility(IRegistry)

        keys = self.registry.records
        keys_to_handle = []

        for key in keys:
            if "plone.app.caching" in key:
                keys_to_handle.append(key)

        # registry keys exists
        self.assertTrue(len(keys_to_handle) > 0)

        # remove all registry entries via post setuphandler in uninstall profile
        applyProfile(self.portal, "plone.app.caching:uninstall")

        self.registry = getUtility(IRegistry)

        keys = self.registry.records
        keys_to_handle = []

        for key in keys:
            if "plone.app.caching" in key:
                keys_to_handle.append(key)

        # registry keys doesn't exits
        self.assertTrue(len(keys_to_handle) == 0)
