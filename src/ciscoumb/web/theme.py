"""CUCM's own images on the config page: the contract with cisco-apps.

The config page copies the look of CUCM's administration pages. The images of that look (Cisco logo,
header and toolbar gradients, toolbar and status icons, the login page's picture, the favicon) are
Cisco's and are not part of Cisco UMB. cisco-apps, the host's foundation, fetches them from the CUCM
publisher's public files (the ones any browser loads on CUCM's login page, without logging in) into
/var/www/cisco-apps/cucm/, and Apache serves that folder at <web.admin_base_url>/static/cucm/
(deploy/apache/cisco-umb-ssl.conf). The pages name them there, on this site, as their
Content-Security-Policy requires (img-src 'self'): base.html, login.html and help.html the favicon,
static/cisco-umb.css the others (cucm/<file>, next to the stylesheet). Cisco UMB never serves them.

IMAGES is every image the pages use. Each must be one that cisco-apps provides at the level
deploy/install.sh requires (CISCO_APPS_LEVEL; cisco-apps' README.md, "CUCM's images"): a page that
needs another one waits for a cisco-apps that provides it, and the installer then requires that
level. Any of them may be missing (no publisher set, CUCM out of reach): the pages keep the same
colours, drawn by the CSS, without them.
"""

from __future__ import annotations

IMAGES: frozenset[str] = frozenset({
    # ccmadmin's theme (VtgBlaf): the header, the menus, the toolbars and the Status box.
    "HeaderBegLTR.gif",
    "HeaderMidLTR.gif",
    "HeaderEndLTR.gif",
    "ciscoLogo12pxMargin.gif",
    "down-arrow.gif",
    "menuItemBg.gif",
    "toolbarGradient.gif",
    "Save24.gif",
    "RowDelete24.gif",
    "Delete24.gif",
    "New24.gif",
    "Back24.gif",
    "Information24.gif",
    "Warning24.gif",
    "Stop24.gif",
    "About24.gif",
    "required.gif",
    "SortAscending16.gif",
    # ccmadmin's images: the picture of the login page's and About's band.
    "masthead.jpg",
    # CUCM's favicon.
    "favicon.ico",
})
