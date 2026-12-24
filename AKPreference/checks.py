from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import Error, register


@register()
def check_base_url(app_configs, **kwargs):  # pylint: disable=unused-argument
    """
    Check that the configured ``BASE_URL`` (if any) can be used to build absolute links
    (see :func:`AKPreference.views.absolute_url`)

    It must be a string consisting of an http(s) scheme and a host (optionally with port) only:
    the path (including the script prefix) is added by ``reverse``, so a path in the base URL would be duplicated
    or lead to broken links. Since the links are built by concatenating the configured string, characters that
    ``urlsplit`` would silently drop or normalize (empty query or fragment, surrounding whitespace) are rejected
    as well, and so are credentials, which would end up in every link.
    """
    base_url = getattr(settings, "BASE_URL", None)
    if not base_url:
        return []
    hint = "Use only scheme and host, e.g., 'https://ak.example.com'."
    if not isinstance(base_url, str):
        return [Error(f"BASE_URL {base_url!r} is not a string.", hint=hint, id="AKPreference.E001")]
    try:
        parts = urlsplit(base_url)
        valid = (parts.scheme in ("http", "https") and parts.hostname
                 and parts.path in ("", "/") and not parts.query and not parts.fragment
                 and parts.username is None and parts.password is None
                 and not any(c in base_url for c in "?#") and not any(c.isspace() for c in base_url))
        # Accessing the port validates it (raises ValueError if invalid)
        _ = parts.port
    except (ValueError, TypeError):
        valid = False
    if valid:
        return []
    return [Error(f"BASE_URL {base_url!r} is not a valid base URL.", hint=hint, id="AKPreference.E001")]
