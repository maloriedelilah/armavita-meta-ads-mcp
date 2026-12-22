# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-300: the one folder a local (stdio) install may upload files from.

Ported from upstream's `open_local_media`: a path is relative to META_MEDIA_ROOT,
with no absolute paths and no '..', and it must still be inside the folder once
symlinks are resolved. With META_MEDIA_ROOT unset, local files are off. In HTTP
mode the server's disk is never read at all (ADS-50); callers check that first.
"""

import os
import stat

ENV_NAME = "META_MEDIA_ROOT"
MAX_RELATIVE_PATH_CHARS = 512

NOT_CONFIGURED = (
    "Local image files are off: set META_MEDIA_ROOT to the one folder uploads may come from, "
    "then pass a path relative to it. Or send the image as base64 or a data URL."
)


class MediaRefused(ValueError):
    """The path isn't one this server will read."""


def looks_like_path(value: str) -> bool:
    """A local path, as opposed to raw base64 (which has no '.', '\\' or leading '~').

    A leading '/' isn't enough: JPEG base64 begins '/9j/'.
    """
    return "." in value or "\\" in value or value.startswith("~")


def resolve(relative_path: str) -> str:
    """The real path of a regular file inside META_MEDIA_ROOT, or MediaRefused."""
    root_setting = os.environ.get(ENV_NAME, "").strip()
    if not root_setting:
        raise MediaRefused(NOT_CONFIGURED)
    if not os.path.isabs(root_setting) or not os.path.isdir(root_setting):
        raise MediaRefused("META_MEDIA_ROOT must be an existing absolute folder.")
    root = os.path.realpath(root_setting)

    path = relative_path.strip()
    if not path or len(path) > MAX_RELATIVE_PATH_CHARS or "\x00" in path:
        raise MediaRefused("Give a short path relative to META_MEDIA_ROOT, such as campaign/image.jpg.")
    if os.path.isabs(path) or path.startswith(("~", "\\")) or (len(path) > 1 and path[1] == ":"):
        raise MediaRefused("Image paths are relative to META_MEDIA_ROOT; absolute paths are refused.")
    if ".." in path.replace("\\", "/").split("/"):
        raise MediaRefused("Image paths can't contain '..'.")

    real = os.path.realpath(os.path.join(root, path))
    try:
        inside = os.path.commonpath([root, real]) == root
    except ValueError:  # Windows: a link to another drive has no common path (Errata's Low, ADS-85)
        inside = False
    if not inside:
        raise MediaRefused("That path leads outside META_MEDIA_ROOT (through a link), so it's refused.")
    try:
        mode = os.stat(real).st_mode
    except OSError as exc:
        raise MediaRefused("No readable file at that path under META_MEDIA_ROOT.") from exc
    if not stat.S_ISREG(mode):
        # A FIFO or device could block the read forever.
        raise MediaRefused("That path isn't a regular file.")
    return real
