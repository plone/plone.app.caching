from plone.base.interfaces import INonInstallable
from plone.registry.events import RecordRemovedEvent
from plone.registry.interfaces import IRegistry
from Products.CMFCore.utils import getToolByName
from zope.component import getUtility
from zope.event import notify
from zope.interface import implementer

import transaction


@implementer(INonInstallable)
class NonInstallable:

    def getNonInstallableProfiles(self):
        return [
            "plone.app.caching:uninstall",
            "plone.app.caching:v2",
            "plone.app.caching:v4",
        ]


def enableExplicitMode():
    """ZCML startup hook to put the ruleset registry into explicit mode.
    This means we require people to declare ruleset types before using them.
    """
    from z3c.caching.registry import getGlobalRulesetRegistry

    registry = getGlobalRulesetRegistry()
    if registry is not None:
        registry.explicit = True


def post_handler(context):
    error_log = getToolByName(context, "error_log")

    properties = error_log.getProperties()
    ignored = properties.get("ignored_exceptions", ())

    modified = False
    for exceptionName in ("Intercepted",):
        if exceptionName not in ignored:
            ignored += (exceptionName,)
            modified = True

    if modified:
        error_log.setProperties(
            properties.get("keep_entries", 10),
            properties.get("copy_to_zlog", True),
            ignored,
        )


def post_uninstall_handler(context):
    registry = getUtility(IRegistry)
    keys = registry.records
    keys_to_handle = []

    for key in keys:
        if "plone.app.caching" in key:
            keys_to_handle.append(key)

    for key in keys_to_handle:
        try:
            record = registry.records[key]
        except KeyError:
            record = None

        del registry._records._fields[key]
        del registry._records._values[key]

        # borrow from: https://github.com/plone/plone.registry/blob/28ee4f258e138897d39530ac67e2affc302458ea/src/plone/registry/registry.py#L254
        # not sure is this really needed
        if record:
            notify(RecordRemovedEvent(record))

    registry._records._invalidate_cache()

    transaction.commit()
