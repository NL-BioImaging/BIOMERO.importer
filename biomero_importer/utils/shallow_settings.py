# -*- coding: utf-8 -*-
# Copyright (C) 2026 Torec Luik
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
"""Environment settings of shallow-Zarr handling, read and parsed in one place.

This module has no heavy imports so that the API, the importer and the
lifecycle can all use it without pulling in optional dependencies.
"""

import logging
import os

ENV_SHALLOW_ZARR = "BIOMERO_SHALLOW_ZARR"
ENV_SHALLOW_WORKERS = "BIOMERO_SHALLOW_ZARR_WORKERS"
ENV_REMOTE_SHALLOW_ZARR = "BIOMERO_REMOTE_SHALLOW_ZARR"

# Shallowing is opt-in; consuming remote receipts is on unless switched off.
DEFAULT_SHALLOW_ZARR = False
DEFAULT_REMOTE_SHALLOW_ZARR = True
DEFAULT_SHALLOW_WORKERS = 1

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def parse_flag(value, default: bool, name: str) -> bool:
    """
    Read a boolean setting the same way for every BIOMERO flag.

    Args:
        value: The setting as given: a bool, a string, or None when unset.
        default (bool): Value used when the setting is unset, empty or
            invalid.
        name (str): Name of the setting, used in the warning.

    Returns:
        bool: True for ``true``, ``1``, ``yes`` or ``on``; False for
        ``false``, ``0``, ``no`` or ``off`` (any case, surrounding spaces
        ignored); otherwise ``default``. An invalid value logs a warning.
    """
    if isinstance(value, bool):
        return value
    text = "" if value is None else str(value).strip().lower()
    if not text:
        return default
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    logging.getLogger(__name__).warning(
        f"Ignoring invalid {name} value {value!r}; using the default, "
        f"{'on' if default else 'off'}"
    )
    return default


def env_flag_enabled(name: str, default: bool) -> bool:
    """
    Read a boolean flag from the environment.

    Args:
        name (str): Environment variable to read.
        default (bool): Value used when the variable is unset, empty or
            invalid.

    Returns:
        bool: The flag, parsed by :func:`parse_flag`.
    """
    return parse_flag(os.getenv(name), default, name)
