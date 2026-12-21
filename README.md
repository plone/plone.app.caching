<p align="center">
    <img alt="Plone Logo" width="200px" src="https://raw.githubusercontent.com/plone/.github/main/plone-logo.png">
</p>

<h1 align="center">
  plone.app.caching
</h1>

<div align="center">

[![PyPI - Wheel](https://img.shields.io/pypi/wheel/plone.app.caching)](https://pypi.org/project/plone.app.caching/)
[![PyPI - License](https://img.shields.io/pypi/l/plone.app.caching)](https://pypi.org/project/plone.app.caching/)
[![PyPI - Status](https://img.shields.io/pypi/status/plone.app.caching)](https://pypi.org/project/plone.app.caching/)

[![GitHub contributors](https://img.shields.io/github/contributors/plone/plone.app.caching)](https://github.com/plone/plone.app.caching)
![GitHub Repo stars](https://img.shields.io/github/stars/plone/plone.app.caching?style=flat-square)

</div>

## Introduction

This package provides a Plone UI and default rules for managing HTTP response caching in Plone.
It builds on [z3c.caching](https://github.com/zopefoundation/z3c.caching), [plone.caching](https://github.com/plone/plone.caching) and [plone.cachepurging](https://github.com/plone/plone.cachepurging).


### Compatibility

| Version | Plone |
|------|-----|
| 3.x | 6.0 or above |
| 2.x | 5.2 |
| 1.x | 5.1, 5.0, 4.3, 4.2, 4.1 |


## Installation

`plone.app.caching` is shipped as a dependency of the *Plone* package, and it should be available on all Plone installations, but
Caching is **not enabled by default**, although it is highly recommended to configure caching for every new Plone site.

After creating a new Plone site, go to `Site Setup`, then `Addons` and install `HTTP caching support`.

Under the Advanced header, look for the Caching control panel -- currently only supported on the Classic UI.

### Troubleshooting

When the Caching control panel is not there, there can be various reasons for this:

- If your installation does not load the `Plone` package, but only `Products.CMFPlone`, then `plone.app.caching` is not included.
- If the package *is* included, but you add a Plone Site using the advanced form and disable caching, then the control panel is not there.

If you want to install it in an existing Plone Site:

1. Make sure the package is available in the Plone instance, by adding `plone.app.caching` or `Plone` to your installation.
2. From the Plone Site Setup go to the ZMI (Zope Management Interface).
3. Go to ``portal_setup``, and then to the Import tab.
4. Select the HTTP caching support profile, perhaps easiest by id: `profile-plone.app.caching:default`.
5. Click 'Import all steps'.


## What the caching proxy needs

Plone only sends headers; the caching proxy (Varnish, a CDN) does the caching.
What each feature needs from it:

| Feature | The proxy |
|---|---|
| Profiles "With caching proxy" | Stores responses; they expire after `s-maxage` seconds. Keeps nothing for a request with a login: an `Authorization` header, or an `__ac` or `auth_token` cookie. Keeps nothing with `Set-Cookie`, and follows `Vary`. |
| Purging | Accepts `PURGE` requests for the URLs of a changed item, from the addresses of the Plone servers only, and removes the responses for those URLs. With a virtual host, Plone purges the URLs that the visitors use. |
| Cache labels | Supports HTTP Cache Groups ([RFC 9875](https://www.rfc-editor.org/rfc/rfc9875)). It keeps the labels in `Cache-Groups` with each response, and expires all responses with a label that is named in `Cache-Group-Invalidation` (on the response to a change) or in a `PURGE` of `/@@purge-labels/<label>,<label>`. An expired response is not served while Plone answers. Plone gives these pages an `ETag` of their content, and files one of their date and size; the proxy may answer `If-None-Match` of browsers with a 304. |
| While Plone is down | Serves the response that it has, also an expired one, for `stale-if-error` seconds after it expired ([RFC 5861](https://www.rfc-editor.org/rfc/rfc5861)): a day for pages with cache labels. To serve it right away instead of after a timeout, it checks whether Plone is up (a health check). |

With Volto, the pages that Volto renders get the `Cache-Groups` of the REST API responses that they are made of, and the shortest `s-maxage` and `stale-if-error` of those.
One response without labels or `s-maxage` leaves the whole page without `Cache-Control`: the proxy then decides when it expires (plone-varnish: after 30 seconds). So:

- Set `querystringSearchGet` to `true` in the Volto settings. Otherwise Volto asks for the items of a listing block with a POST, which gets no labels.
- Volto needs the labels of the REST API responses. If the proxy between Volto and Plone removes them, let Volto call Plone directly (`RAZZLE_INTERNAL_API_PATH`).

[plone-varnish](https://github.com/zestsoftware/plone-varnish) is a Varnish configuration that does all of this.

## Source Code

Contributors, please read the document [Process for Plone core's development](https://5.docs.plone.org/develop/coredev/docs/index.html)

Sources are at the [Plone code repository hosted at Github ](https://github.com/plone/plone.app.caching).

## This project is supported by

<a href="https://plone.org/foundation/">
    <img alt="Plone Logo" width="200px" src="https://raw.githubusercontent.com/plone/.github/main/plone-foundation.png">
</a>

## License


The project is licensed under GPLv2.
