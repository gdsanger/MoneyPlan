from urllib.parse import urlsplit

from django import template

register = template.Library()


@register.filter
def uri_host(uri):
    """Hostname (with port, if any) of a URI, for the consent page."""
    return urlsplit(uri or '').netloc
