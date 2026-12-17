"""Move finished downloads into a Jellyfin/Plex-friendly layout.

pyload-ng only allows one folder level, so pyLoad saves e.g.
    <media>/TV/The.Bear.S02E05.1080p.mkv
Once the download has finished, this moves it to
    <media>/TV/The Bear/Season 02/The.Bear.S02E05.1080p.mkv
and films to
    <media>/Movies/Dune Part Two (2024)/<file>
"""

import logging
import os
import re
import shutil
import unicodedata

log = logging.getLogger("rd-pyload")


def secure_filename(name):
    """Same clean-up pyload-ng applies to package folders (werkzeug's
    secure_filename), so we can find the folder pyLoad actually created:
    'TV Shows' -> 'TV_Shows'."""
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    for sep in (os.sep, os.altsep):
        if sep:
            name = name.replace(sep, " ")
    return re.sub(r"[^A-Za-z0-9_.-]", "", "_".join(name.split())).strip("._")


def _safename(name):
    """pyLoad's clean-up of file names."""
    return re.sub(r'[<>:"/\\|?*\x00]', "", name)


def _find(src, filename):
    names = list(dict.fromkeys([filename, _safename(filename)]))
    for n in names:
        p = os.path.join(src, n)
        if os.path.isfile(p):
            return p
    # In case pyLoad put the files one folder further down.
    try:
        for entry in os.scandir(src):
            if entry.is_dir():
                for n in names:
                    p = os.path.join(entry.path, n)
                    if os.path.isfile(p):
                        return p
    except OSError:
        pass
    return None


def organise_download(info, media_path):
    """Move a finished download's files from pyLoad's top-level folder into
    info['folder'] (e.g. 'TV/The Bear/Season 02'). Returns the number moved."""
    folder = info.get("folder")
    files = [f for f in (info.get("files") or []) if f]
    if not folder or "/" not in folder or not files:
        return 0  # nothing to do (other/unsorted, or sent by an older version)

    if not os.path.isdir(media_path):
        log.warning("Can't organise '%s': media_path '%s' doesn't exist. Check the "
                    "media_path setting.", info.get("title"), media_path)
        return 0

    parts = folder.split("/")
    root = secure_filename(parts[0])                     # the folder pyLoad used
    src = os.path.join(media_path, root)
    dest = os.path.join(media_path, root, *parts[1:])    # keep it in the same library folder

    moved, missing = 0, []
    for name in files:
        path = _find(src, name)
        if path is None:
            missing.append(name)
            continue
        target = os.path.join(dest, os.path.basename(path))
        if os.path.abspath(path) == os.path.abspath(target):
            continue
        if os.path.exists(target):
            log.warning("Not moving '%s': '%s' already exists", name, target)
            continue
        os.makedirs(dest, exist_ok=True)
        shutil.move(path, target)
        moved += 1

    if moved:
        log.info("Moved %d file(s) for '%s' into %s", moved, info.get("title"), dest)
    if missing:
        log.warning("Couldn't find %d file(s) for '%s' in %s: %s", len(missing),
                    info.get("title"), src, ", ".join(missing[:5]))
    return moved
