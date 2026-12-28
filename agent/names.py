from __future__ import annotations

import re

# The first character is never a dash (an option) or a dot (a hidden or parent folder)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")
DATABASE_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,511}")
# With a dot, so never a keyword of nginx's map block such as `default`
DOMAIN = re.compile(r"(\*\.)?[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)+")
HOST_AND_PORT = re.compile(r"[A-Za-z0-9._-]+(:[0-9]{1,5})?|\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?")


class InvalidNameException(ValueError):
    pass


def _check(pattern: re.Pattern, kind: str, value) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value:
        raise InvalidNameException(f"Invalid {kind}: {value!r}")
    return value


def check_name(value) -> str:
    """The name of a bench, site or app. It becomes a folder and part of commands."""
    return _check(NAME, "name", value)


def check_database_name(value) -> str:
    """A database name from site_config.json, which code inside the container can change.

    It is used unquoted in queries that run as the database's root user.
    """
    return _check(DATABASE_NAME, "database name", value)


def is_domain(value) -> bool:
    """Whether a domain from site_config.json may go into the server's nginx config"""
    return isinstance(value, str) and len(value) <= 253 and bool(DOMAIN.fullmatch(value))


def is_host_and_port(value: str) -> bool:
    return bool(HOST_AND_PORT.fullmatch(value))


def check_image(value) -> str:
    return _check(IMAGE, "image", value)
