"""Prefer CartConf, with the local Cartesian configuration parser as fallback."""

import logging
from importlib.metadata import PackageNotFoundError, version

# The shared Pylint hook does not install packaging.
# pylint: disable-next=import-error,no-name-in-module
from packaging.version import InvalidVersion

from .utils_version import VersionInterval

__all__ = ["IS_VARIANTER", "Parser", "ParserError"]

#: Both bounds are inclusive. Set either to None to disable it.
_MIN_VERSION = "1.0.0"
_MAX_VERSION = "1.0.0"


def _check_version():
    """Check the installed CartConf version against the configured bounds."""
    required = []
    if _MIN_VERSION:
        required.append(f">={_MIN_VERSION}")
    if _MAX_VERSION:
        required.append(f"<={_MAX_VERSION}")
    if not required:
        return

    try:
        installed = version("avocado-framework-plugin-varianter-cartconf")
    except PackageNotFoundError:
        return

    supported = VersionInterval(f"[{_MIN_VERSION or ''},{_MAX_VERSION or ''}]")
    try:
        is_supported = installed in supported
    except (InvalidVersion, TypeError) as error:
        raise ImportError(
            f"CartConf {','.join(required)} required, "
            f"found unparseable version {installed!r}"
        ) from error
    if not is_supported:
        raise ImportError(f"CartConf {','.join(required)} required, found {installed}")


_check_version()

try:
    from cartconf.parser import Parser, ParserError

    IS_VARIANTER = True
except ImportError:
    from .cartesian_config import Parser, ParserError

    IS_VARIANTER = False

    logging.getLogger("avocado.app").info(
        "Using the local cartesian_config module; "
        "consider installing and trying cartconf instead"
    )
