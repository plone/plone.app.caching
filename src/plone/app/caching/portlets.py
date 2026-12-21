"""Cache labels: a change of the portlets on a page.

Portlets are not in the catalog.  Those of a folder are also on the pages below
it, which all have the label for the title of that folder.

Only used when plone.app.portlets is installed, see ``patches`` and
``configure.zcml``.
"""

from Acquisition import aq_inner
from Acquisition import aq_parent
from plone.app.caching import dependencies
from plone.app.portlets.browser.editmanager import ManagePortletAssignments
from plone.portlets.assignable import LocalPortletAssignmentManager
from plone.portlets.constants import CONTEXT_CATEGORY
from plone.portlets.constants import USER_CATEGORY
from plone.portlets.interfaces import IPortletAssignment
from plone.portlets.interfaces import IPortletAssignmentMapping
from zope.component import adapter
from zope.container.interfaces import IContainerModifiedEvent
from zope.lifecycleevent.interfaces import IObjectModifiedEvent

import functools


def expire_mapping(mapping):
    """The pages that show the portlets in this mapping."""
    category = getattr(mapping, "__category__", None)
    if category == USER_CATEGORY:
        # A dashboard: not for anonymous visitors.
        return
    context = None
    if category == CONTEXT_CATEGORY:
        context = aq_parent(aq_inner(mapping))
    if hasattr(context, "getPhysicalPath"):
        dependencies.expire_below("/".join(context.getPhysicalPath()))
    else:
        # For a content type or a group, or a script that does not say where.
        dependencies.expire_site()


@adapter(IPortletAssignmentMapping, IContainerModifiedEvent)
def assignments_changed(mapping, event):
    """Added, deleted or moved."""
    expire_mapping(mapping)


@adapter(IPortletAssignment, IObjectModifiedEvent)
def assignment_modified(assignment, event):
    expire_mapping(aq_parent(aq_inner(assignment)))


# These have no events.  They belong in plone.portlets and plone.app.portlets.


def _wrap_set_blacklist_status(original):
    @functools.wraps(original)
    def setBlacklistStatus(self, category, status):
        original(self, category, status)
        dependencies.expire_below("/".join(self.context.getPhysicalPath()))

    return setBlacklistStatus


def _wrap_toggle_visibility(original):
    # With the same arguments: the publisher looks at their names.
    @functools.wraps(original)
    def toggle_visibility(self, name):
        result = original(self, name)
        expire_mapping(self.context)
        return result

    return toggle_visibility


def patch(patch_method):
    patch_method(
        LocalPortletAssignmentManager, "setBlacklistStatus", _wrap_set_blacklist_status
    )
    patch_method(ManagePortletAssignments, "toggle_visibility", _wrap_toggle_visibility)
