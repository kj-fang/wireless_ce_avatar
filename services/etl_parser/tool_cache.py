"""Tools shipped with AVATAR, refreshed from a share only when the share's copy changed."""
import json
import logging
import os
import shutil

log = logging.getLogger("WPP_DDD_parser")

MANIFEST_NAME = "versions.json"


def share_signature(path: str) -> str:
    """Cheap fingerprint of a file or folder tree, to spot a changed copy without downloading it."""
    if os.path.isfile(path):
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime_ns}"

    count, total_size, newest_mtime = 0, 0, 0
    for walk_root, _, files in os.walk(path):
        for name in files:
            st = os.stat(os.path.join(walk_root, name))
            count += 1
            total_size += st.st_size
            newest_mtime = max(newest_mtime, st.st_mtime_ns)
    return f"{count}:{total_size}:{newest_mtime}"


def _remove(path: str) -> None:
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        os.remove(path)


def _swap_in(src: str, dst: str) -> None:
    """Copy src to dst through a temp name, so a failed or locked update leaves the previous copy intact."""
    tmp, old = dst + ".new", dst + ".old"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    _remove(tmp)
    try:
        if os.path.isdir(src):
            shutil.copytree(src, tmp)
        else:
            shutil.copy2(src, tmp)
        had_previous = os.path.exists(dst)
        if had_previous:
            _remove(old)
            os.rename(dst, old)
        try:
            os.rename(tmp, dst)
        except OSError:
            if had_previous:
                os.rename(old, dst)
            raise
        _remove(old)
    finally:
        _remove(tmp)


def _read_text(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _bundled_signature(bundled_dir: str, name: str):
    """Signature of the share copy the bundled tool was taken from (written by refresh_bundled_tools.py)."""
    try:
        with open(os.path.join(bundled_dir, MANIFEST_NAME), "r", encoding="utf-8") as f:
            return json.load(f)[name]["signature"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ensure_tool(name: str, share_path: str, cache_dir: str, bundled_dir: str, info=log.info):
    """Local path of tool `name` (a file or a folder), or None if there is no copy at all.

    Uses the copy shipped in bundled_dir. The share is only stat'ed; if its copy differs from the
    bundled one, the share's copy is downloaded to cache_dir and used from then on. An unreachable
    share means the local copy is used. Never raises.
    """
    bundled = os.path.join(bundled_dir, name)
    cached = os.path.join(cache_dir, name)
    sig_path = cached + ".sig"
    local = cached if os.path.exists(cached) else (bundled if os.path.exists(bundled) else None)

    try:
        if not os.path.exists(share_path):
            log.warning(f"{share_path} is not reachable; using the local copy of {name}")
            return local

        share_sig = share_signature(share_path)
        if os.path.exists(bundled) and share_sig == _bundled_signature(bundled_dir, name):
            return bundled
        if os.path.exists(cached) and share_sig == _read_text(sig_path):
            return cached

        info(f"updating {name} from {share_path}")
        _swap_in(share_path, cached)
        with open(sig_path, "w", encoding="utf-8") as f:
            f.write(share_sig)
        return cached
    except Exception as exc:
        log.warning(f"could not check/refresh {name} against {share_path} ({exc!r}); using the local copy")
        return local
