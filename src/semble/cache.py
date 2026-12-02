import hashlib
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import orjson

from semble._offline import bundled_model_id, is_bundled_model_path, is_legacy_bundled_model_path
from semble.chunking.chunking import _DESIRED_CHUNK_LENGTH_CHARS
from semble.index.bm25 import BM25
from semble.index.dense import SelectableBasicBackend
from semble.index.file_walker import walk_files
from semble.index.files import FileStatus, get_extensions, get_file_status
from semble.index.types import (
    CACHE_FORMAT_VERSION,
    FileManifestEntry,
    PersistencePath,
    PreviousIndex,
    make_chunk_id,
    stored_model_path,
)
from semble.types import Chunk, ContentType
from semble.utils import is_git_url, resolve_model_name

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from semble.index import SembleIndex


def cache_key(path: str) -> str:
    """Compute the sha256 cache key for a local path or git URL."""
    if is_git_url(path):
        data = path.encode("utf-8")
    else:
        normalized = Path(path).expanduser().resolve()
        data = str(normalized).encode("utf-8")
    return hashlib.new("sha256", data).hexdigest()


def find_index_from_cache_folder(path: str, content: Sequence[ContentType] = (ContentType.CODE,)) -> Path:
    """Find an exact content index in the cache for a project path."""
    cache_dir = resolve_cache_folder() / cache_key(path)
    scope = "-".join(sorted({content_type.value for content_type in content}))
    return cache_dir / ("index" if scope == ContentType.CODE.value else f"index-{scope}")


def _windows_cache_dir(name: str) -> Path:
    """Get the default windows cache dir."""
    env_base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
    base = Path(env_base) if env_base is not None else Path.home() / "AppData" / "Local"
    return base / name / "Cache"


def _macos_cache_dir(name: str) -> Path:
    """Get the default macOS cache dir."""
    return Path.home() / "Library" / "Caches" / name


def _linux_cache_dir(name: str) -> Path:
    """Get the default Linux cache dir."""
    env_base = os.getenv("XDG_CACHE_HOME")
    base = Path(env_base) if env_base else Path.home() / ".cache"
    return base / name


def _get_valid_user_cache_dir() -> Path | None:
    """Gets the user cache dir if it is set and is a valid path."""
    user_cache_location = os.getenv("SEMBLE_CACHE_LOCATION")
    if user_cache_location is None:
        return None
    user_cache_dir = Path(user_cache_location)
    if not user_cache_dir.is_absolute():
        logger.warning("SEMBLE_CACHE_LOCATION is not an absolute path: %s", user_cache_location)
        return None

    return user_cache_dir


def cached_index_paths(cache_folder: Path) -> Iterator[Path]:
    """Yield Semble's per-repository index directories in the selected cache."""
    for key in cache_folder.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", key.name) or key.is_symlink():
            continue
        for path in key.glob("index*"):
            if re.fullmatch(r"index(?:-(?:code|config|docs))*", path.name) and not path.is_symlink():
                yield path


def _is_potion_index(path: Path) -> bool:
    """Identify pre-Blink indexes by the model and format recorded by earlier releases."""
    try:
        metadata = orjson.loads((path / "metadata.json").read_bytes())
    except (OSError, orjson.JSONDecodeError):
        return False
    if not isinstance(metadata, dict) or "model_id" in metadata or metadata.get("cache_version", 0) not in (0, 1, 2):
        return False
    model = metadata.get("model_path")
    return isinstance(model, str) and (model == "minishlab/potion-code-16M-v2" or is_legacy_bundled_model_path(model))


def clear_potion_indexes(cache_folder: Path, *, before_save: bool = False) -> None:
    """Prune once per cache. Only writers need to wait for an active cleanup."""
    marker = cache_folder / ".potion-indexes-cleared"
    try:
        if not cache_folder.is_dir() or (marker.exists() and marker.stat().st_size):
            return
        import fcntl

        lock = marker.open("a+b")
    except ImportError:  # Platforms without flock can still use the index cache.
        return
    except OSError as error:
        logger.debug("Skipping Potion index cleanup in %s: %s", cache_folder, error)
        return

    try:
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX if before_save else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if os.fstat(lock.fileno()).st_size:
                return
            for path in cached_index_paths(cache_folder):
                if not _is_potion_index(path):
                    continue
                try:
                    shutil.rmtree(path)
                except OSError as error:
                    logger.warning("Could not remove old Potion index %s: %s", path, error)
                    continue
                with suppress(OSError):  # Other content scopes can share this directory.
                    path.parent.rmdir()
            lock.write(b"done\n")
    except OSError as error:
        logger.warning("Could not finish clearing old Potion indexes in %s: %s", cache_folder, error)


def resolve_cache_folder(*, create: bool = True) -> Path:
    """Resolve the cache folder.

    An absolute SEMBLE_CACHE_LOCATION wins; a relative one is ignored with a warning. Otherwise the platform
    default applies: ``~/Library/Caches/semble`` on macOS, ``semble/Cache`` under LOCALAPPDATA on Windows, and
    ``$XDG_CACHE_HOME/semble`` (falling back to ``~/.cache/semble``) on Linux. XDG_CACHE_HOME is read only on
    Linux and other platforms that are neither macOS nor Windows.

    :param create: Create the folder if it does not exist.
    :return: The selected cache folder.
    """
    name = "semble"
    if user_cache_dir := _get_valid_user_cache_dir():
        cache_dir = user_cache_dir
    elif sys.platform == "win32":
        cache_dir = _windows_cache_dir(name)
    elif sys.platform == "darwin":
        cache_dir = _macos_cache_dir(name)
    else:
        cache_dir = _linux_cache_dir(name)

    if create:
        cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def save_index_to_cache(index: "SembleIndex", path: str) -> None:
    """Save an index to the cache folder if it was freshly built."""
    if not index.loaded_from_disk:
        # Cleanup must finish before a writer replaces an old index in place.
        clear_potion_indexes(resolve_cache_folder(), before_save=True)
        index.save(find_index_from_cache_folder(path, index.content))


def _metadata_matches(metadata: dict, model_path: str, content: Sequence[ContentType]) -> bool:
    """Return True if the stored metadata is compatible with the requested parameters."""
    try:
        content_type = tuple(ContentType(s) for s in metadata["content_type"])
        # chunk_size and cache_version are absent in indexes built before those fields were added;
        # treat that as a mismatch so old caches are transparently rebuilt in the current format.
        chunk_size_ok = metadata.get("chunk_size") == _DESIRED_CHUNK_LENGTH_CHARS
        version_ok = metadata.get("cache_version") == CACHE_FORMAT_VERSION
        if not (chunk_size_ok and version_ok and set(content_type) == set(content)):
            return False
        if metadata.get("model_id") is not None:
            return is_bundled_model_path(model_path) and metadata["model_id"] == bundled_model_id()
        return stored_model_path(metadata) == model_path
    except (KeyError, ValueError):
        return False


def _load_matching_metadata(
    path: str, model_path: str | None, content: Sequence[ContentType]
) -> tuple[PersistencePath, dict] | None:
    """Return the cached index files and metadata for path, or None if absent or built with other settings."""
    persistence_path = PersistencePath.from_path(find_index_from_cache_folder(path, content))
    if persistence_path.non_existing():
        return None
    try:
        metadata = json.loads(persistence_path.metadata.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):  # Removed during cleanup or truncated during a save.
        return None
    if model_path is None:
        model_path = resolve_model_name()
    if not _metadata_matches(metadata, model_path, content):
        return None
    return persistence_path, metadata


def get_validated_cache(path: str, model_path: str | None, content: Sequence[ContentType]) -> Path | None:
    """Validates the cache folder and returns the index path."""
    loaded = _load_matching_metadata(path, model_path, content)
    if loaded is None:
        return None
    persistence_path, metadata = loaded
    index_path = persistence_path.metadata.parent

    if is_git_url(str(path)):
        return index_path

    extensions = get_extensions(content)

    path_as_path = Path(path).resolve()
    root_prefix = os.path.join(str(path_as_path), "")
    stored_files = metadata.get("files", {})
    current_files = []
    for file_path in walk_files(path_as_path, extensions=extensions):
        try:
            stat = file_path.stat()
            if get_file_status(file_path, stat) != FileStatus.VALID:
                continue
        except FileNotFoundError:
            continue  # deleted mid-walk
        indexed_path = str(file_path)[len(root_prefix) :]
        stored = stored_files.get(indexed_path)
        if stored is not None and stored.get("mtime_ns") != stat.st_mtime_ns:
            return None
        current_files.append(indexed_path)

    if set(current_files) != set(stored_files):
        return None

    return index_path


def load_previous_for_incremental(
    path: str, model_path: str | None, content: Sequence[ContentType]
) -> PreviousIndex | None:
    """Load compatible index state for incremental reuse.

    :param path: Source path used to locate the cached index.
    :param model_path: Requested model, or None to use the default.
    :param content: Content types the cached index must support.
    :return: Previous index state, or None if the cache is unavailable or invalid.
    """
    try:
        loaded = _load_matching_metadata(path, model_path, content)
        if loaded is None:
            return None
        persistence_path, metadata = loaded

        raw_manifest = metadata.get("files")
        if not raw_manifest:
            return None
        manifest = {indexed_path: FileManifestEntry(**entry) for indexed_path, entry in raw_manifest.items()}

        chunks = [Chunk.from_dict(item) for item in orjson.loads(persistence_path.chunks.read_bytes())]

        vectors = SelectableBasicBackend.load(persistence_path.semantic_index).vectors
        bm25_index = BM25.load(persistence_path.bm25_index)
        chunk_count = len(chunks)
        if not (chunk_count == vectors.shape[0] == len(bm25_index.doc_order)):
            return None
        expected_ids: list[str] = []
        next_start = 0
        for indexed_path, entry in manifest.items():
            if entry.start != next_start or any(
                chunk.file_path != indexed_path for chunk in chunks[entry.start : entry.end]
            ):
                return None
            expected_ids.extend(make_chunk_id(indexed_path, slot) for slot in range(entry.count))
            next_start += entry.count
        if next_start != chunk_count or bm25_index.doc_order != expected_ids:
            return None

        return PreviousIndex(chunks=chunks, vectors=vectors, manifest=manifest, bm25_index=bm25_index)
    except (OSError, orjson.JSONDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        logger.debug("Unable to reuse incremental cache for %s", path, exc_info=True)
        return None
