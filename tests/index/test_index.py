import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import orjson
import pytest
from model2vec import StaticModel

from semble import SembleIndex, _offline
from semble.cache import (
    find_index_from_cache_folder,
    get_validated_cache,
    load_previous_for_incremental,
    save_index_to_cache,
)
from semble.index.create import create_index_from_path
from semble.index.files import FileStatus, get_file_status
from semble.types import ContentType
from tests.conftest import make_chunk


@pytest.fixture
def indexed_index(mock_model: Any, tmp_project: Path) -> SembleIndex:
    """SembleIndex built from tmp_project."""
    with patch("semble.index.index.load_model", return_value=(mock_model, "")):
        return SembleIndex.from_path(tmp_project)


@pytest.mark.parametrize(
    ("content", "md_in_results"),
    [
        ([ContentType.CODE], False),
        ([ContentType.DOCS], True),
        ([ContentType.CODE, ContentType.DOCS], True),
    ],
)
def test_index_markdown_inclusion(
    mock_model: StaticModel, tmp_project: Path, content: list[ContentType], md_in_results: bool
) -> None:
    """Markdown files are excluded for code-only and included when docs is requested."""
    _, _, chunks, _ = create_index_from_path(tmp_project, mock_model, content=content)
    has_md = ".md" in {Path(c.file_path).suffix for c in chunks}
    assert has_md is md_in_results


def test_include_text_files_deprecated(mock_model: Any, tmp_project: Path) -> None:
    """include_text_files=True warns and expands to all content types; False warns and resets to code-only."""
    from semble.index.index import _ALL_CONTENT, _DEFAULT_CONTENT

    with patch("semble.index.index.load_model", return_value=(mock_model, "")):
        with pytest.warns(DeprecationWarning, match="include_text_files is deprecated"):
            idx = SembleIndex.from_path(tmp_project, include_text_files=True)
        assert idx._content == _ALL_CONTENT

        with pytest.warns(DeprecationWarning, match="include_text_files is deprecated"):
            idx = SembleIndex.from_path(tmp_project, include_text_files=False)
        assert idx._content == _DEFAULT_CONTENT


def test_from_git_include_text_files_deprecated(mock_model: Any, tmp_project: Path) -> None:
    """from_git raises DeprecationWarning when include_text_files is passed."""
    fake_result = MagicMock()
    fake_result.returncode = 0
    with patch("semble.index.index.load_model", return_value=(mock_model, "")):
        with patch("subprocess.run", return_value=fake_result):
            with patch("semble.index.index.create_index_from_path") as mock_create:
                mock_create.return_value = (MagicMock(), MagicMock(), [make_chunk("x = 1", "f.py")], {})
                with pytest.warns(DeprecationWarning, match="include_text_files is deprecated"):
                    SembleIndex.from_git("https://example.com/repo", include_text_files=True)


def test_index_empty_returns_zero_chunks(mock_model: StaticModel, tmp_path: Path) -> None:
    """Indexing an empty directory yields zero files and chunks."""
    with pytest.raises(ValueError):
        create_index_from_path(tmp_path, mock_model)


@pytest.mark.parametrize(("max_file_bytes", "indexed"), [(1_000, False), (10_000, True)])
def test_max_file_bytes(
    mock_model: StaticModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    max_file_bytes: int,
    indexed: bool,
) -> None:
    """Files over MAX_FILE_BYTES are skipped with a warning naming them; files under it are indexed."""
    monkeypatch.setattr("semble.index.files.MAX_FILE_BYTES", max_file_bytes)
    (tmp_path / "small.py").write_text("def f():\n    return 1\n")
    (tmp_path / "big.py").write_bytes(b"x = 1\n" + b"#" * 5_000)
    with caplog.at_level(logging.WARNING, logger="semble.index.create"):
        _, _, chunks, _ = create_index_from_path(tmp_path, mock_model)
    assert any(chunk.file_path.endswith("big.py") for chunk in chunks) is indexed
    assert ("big.py" in caplog.text) is not indexed


def test_tiny_invalid_utf8_file_status_does_not_crash(tmp_path: Path) -> None:
    """Tiny files with invalid UTF-8 bytes are treated as non-empty."""
    path = tmp_path / "latin1.py"
    path.write_bytes(b"\xff")
    assert get_file_status(path, path.stat()) is FileStatus.VALID


def test_merge(mock_model: Any, tmp_project: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A merged index prefixes paths per repo, records sources, and searches both repos at once."""
    other = tmp_path_factory.mktemp("other")
    (other / "client.py").write_text("def call_login(password):\n    return http_post('/login', password)\n")
    with patch("semble.index.index.load_model", return_value=(mock_model, "")):
        parts = [(str(tmp_project), SembleIndex.from_path(tmp_project)), (str(other), SembleIndex.from_path(other))]
    merged = SembleIndex.merge(parts)

    main, side = tmp_project.name, other.name
    assert merged.sources == {main: str(tmp_project), side: str(other)}
    assert {c.file_path for c in merged.chunks} == {f"{main}/auth.py", f"{main}/utils.py", f"{side}/client.py"}
    assert {r.chunk.file_path for r in merged.search("login password", top_k=5)} >= {
        f"{main}/auth.py",
        f"{side}/client.py",
    }
    seed = next(c for c in merged.chunks if c.file_path == f"{side}/client.py")
    assert all(r.chunk.file_path.startswith(main) for r in merged.find_related(seed, top_k=5))


def test_merge_labels(indexed_index: SembleIndex) -> None:
    """Labels are the repo name in sorted source order, so they do not depend on argument order; repeats get -N."""
    url = "https://github.com/org/repo.git"
    a, b, c, d, e = (str(Path(p).resolve()) for p in ("/a/repo", "/b/repo", "/c/repo-2", "/d/repo", "/e/other"))
    sources = [url, d, c, e, a, b]
    merged = SembleIndex.merge([(source, indexed_index) for source in sources])
    assert merged.sources == {"repo": a, "repo-2": b, "repo-2-2": c, "repo-3": d, "other": e, "repo-4": url}
    assert SembleIndex.merge([(source, indexed_index) for source in reversed(sources)]).sources == merged.sources


def test_merge_unions_content(mock_model: Any, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Merged content is the union of the parts' content in enum order, whichever source sorts first."""
    docs_dir = tmp_path_factory.mktemp("a_docs")
    code_dir = tmp_path_factory.mktemp("z_code")
    (docs_dir / "README.md").write_text("# Guide\n\nHow to log in.\n")
    (code_dir / "client.py").write_text("def call_login(password):\n    return http_post('/login', password)\n")
    with patch("semble.index.index.load_model", return_value=(mock_model, "")):
        docs = SembleIndex.from_path(docs_dir, content=[ContentType.DOCS])
        code = SembleIndex.from_path(code_dir, content=[ContentType.CODE])
    assert docs.content == (ContentType.DOCS,)
    assert str(docs_dir) < str(code_dir)

    expected = (ContentType.CODE, ContentType.DOCS)
    docs_first = SembleIndex.merge([(str(docs_dir), docs), (str(code_dir), code)])
    code_first = SembleIndex.merge([(str(code_dir), code), (str(docs_dir), docs)])
    assert docs_first.content == expected
    assert code_first.content == expected

    with patch("semble.index.index.search", return_value=[]) as mock_search:
        docs_first.search("login", top_k=3)
    assert mock_search.call_args.kwargs["rerank"] is True


def test_merge_rejects_invalid_parts(indexed_index: SembleIndex) -> None:
    """Merging refuses indexes from different models and the same repo passed under two spellings."""
    other = MagicMock(_bundled_model_id=None, _model_path="/other/model")
    with pytest.raises(ValueError, match="same model"):
        SembleIndex.merge([("/x/a", indexed_index), ("/x/b", other)])
    with pytest.raises(ValueError, match="more than once"):
        SembleIndex.merge([("/x/a", indexed_index), ("/x/a/../a", indexed_index)])


def test_index_language_counts(indexed_index: SembleIndex) -> None:
    """Language breakdown in stats includes python with at least one chunk."""
    stats = indexed_index.stats
    assert indexed_index.content == (ContentType.CODE,)
    assert "python" in stats.languages
    assert stats.languages["python"] > 0


@pytest.mark.parametrize(
    "query",
    [("authenticate token"), ("authenticate"), ("authentication")],
)
def test_search_modes(indexed_index: SembleIndex, query: str) -> None:
    """Each search mode returns a valid list of at most top_k results."""
    results = indexed_index.search(query, top_k=3)
    assert isinstance(results, list)
    assert len(results) <= 3


def test_search_constraints(indexed_index: SembleIndex) -> None:
    """search: top_k is respected; no duplicate chunks are returned."""
    assert len(indexed_index.search("function", top_k=1)) <= 1

    results = indexed_index.search("authenticate", top_k=5)
    assert len(results) == len(set(r.chunk for r in results))


def test_search_with_filter_paths_does_not_crash(indexed_index: SembleIndex) -> None:
    """Filtered search works regardless of where the selected chunk lives in the corpus."""
    target_path = indexed_index.chunks[-1].file_path
    results = indexed_index.search("function", top_k=3, filter_paths=[target_path])
    assert all(r.chunk.file_path == target_path for r in results)


def test_search_without_reranking(indexed_index: SembleIndex) -> None:
    """Filtered search works regardless of where the selected chunk lives in the corpus."""
    with patch("semble.search.rerank_topk") as mock:
        indexed_index.search("function", top_k=3, rerank=False)
        mock.assert_not_called()
    with patch("semble.search.rerank_topk") as mock:
        indexed_index.search("function", top_k=3, rerank=True)
        mock.assert_called()


@pytest.mark.parametrize(
    ("content", "expect_rerank"),
    [
        ([ContentType.CODE], True),
        ([ContentType.CODE, ContentType.DOCS], True),
        ([ContentType.DOCS], False),
        ([ContentType.CONFIG], False),
    ],
)
def test_search_rerank_default_by_content_type(
    mock_model: Any, content: list[ContentType], expect_rerank: bool
) -> None:
    """Reranking is on by default when code is indexed, off for non-code-only content."""
    index = SembleIndex(mock_model, MagicMock(), MagicMock(), [make_chunk("x = 1", "f.py")], "", content=content)
    with patch("semble.index.index.search", return_value=[]) as mock_search:
        index.search("function", top_k=3)
    assert mock_search.call_args.kwargs["rerank"] == expect_rerank


@pytest.mark.parametrize("query", ["", "   ", "\n\n"])
def test_search_empty_query_returns_empty(indexed_index: SembleIndex, query: str) -> None:
    """Empty / whitespace-only queries return [] across all modes."""
    assert indexed_index.search(query) == []


@pytest.mark.parametrize(
    ("disk_files", "chunk_paths", "expected"),
    [
        ({"foo.py": "hello world"}, ["foo.py", "foo.py"], {"foo.py": 11}),
        ({"unicode.py": "你好\n"}, ["unicode.py"], {"unicode.py": 3}),
        ({}, ["nonexistent.py"], {}),
    ],
    ids=["dedup-same-file", "unicode-characters", "missing-file-skipped"],
)
def test_compute_file_sizes(
    tmp_path: Path, disk_files: dict[str, str], chunk_paths: list[str], expected: dict[str, int]
) -> None:
    """File sizes count characters, deduplicate paths, and skip missing files."""
    for name, content in disk_files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    index = SembleIndex.__new__(SembleIndex)
    index.chunks = [make_chunk("c", p) for p in chunk_paths]
    assert index._compute_file_sizes(tmp_path) == expected


def test_find_related(indexed_index: SembleIndex) -> None:
    """find_related returns related chunks for a Chunk or SearchResult seed."""
    chunk = indexed_index.chunks[0]
    via_chunk = indexed_index.find_related(chunk, top_k=3)
    assert isinstance(via_chunk, list)
    assert len(via_chunk) <= 3
    assert all(r.chunk != chunk for r in via_chunk)

    # SearchResult form returns the same results as Chunk form.
    result = indexed_index.search("authenticate", top_k=1)[0]
    assert [r.chunk for r in indexed_index.find_related(result, top_k=3)] == [
        r.chunk for r in indexed_index.find_related(result.chunk, top_k=3)
    ]


@pytest.mark.parametrize("legacy", [False, True])
def test_roundtrip(tmp_path: Path, indexed_index: SembleIndex, legacy: bool) -> None:
    """Custom models round-trip with both current and legacy schema-2 metadata."""
    assert indexed_index.chunks[0].to_dict()["location"] == indexed_index.chunks[0].location
    indexed_index.save(tmp_path)
    if legacy:
        path = tmp_path / "metadata.json"
        metadata = orjson.loads(path.read_bytes())
        del metadata["model_id"]
        path.write_bytes(orjson.dumps(metadata))
    assert "location" not in orjson.loads((tmp_path / "chunks.json").read_bytes())[0]
    with patch.object(StaticModel, "from_pretrained"):
        index_2 = SembleIndex.load_from_disk(tmp_path)
    assert index_2.chunks == indexed_index.chunks
    assert index_2._root == indexed_index._root


def test_rebuild_legacy_bundled_cache_in_place(
    tmp_project: Path, mock_model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged files are re-embedded when schema 2 recorded only the bundled model path."""
    monkeypatch.delenv("SEMBLE_MODEL_NAME", raising=False)
    index_path = find_index_from_cache_folder(str(tmp_project))
    with patch("semble.index.dense._load_cached", return_value=mock_model):
        original = SembleIndex.from_path(tmp_project)
        save_index_to_cache(original, str(tmp_project))
        metadata_path = index_path / "metadata.json"
        metadata = orjson.loads(metadata_path.read_bytes())
        assert metadata["cache_version"] == 2
        del metadata["model_id"]
        metadata["model_path"] = str(_offline.bundled_model_dir())
        metadata_path.write_bytes(orjson.dumps(metadata))

        with pytest.raises(ValueError, match="no model revision"):
            SembleIndex.load_from_disk(index_path)
        mock_model.encode.reset_mock()
        rebuilt = SembleIndex.from_path(tmp_project)
        assert not rebuilt.loaded_from_disk
        assert rebuilt.chunks == original.chunks
        mock_model.encode.assert_called_once_with([chunk.content for chunk in original.chunks], max_length=None)
        save_index_to_cache(rebuilt, str(tmp_project))
        assert orjson.loads(metadata_path.read_bytes())["model_id"] == _offline.bundled_model_id()
        assert SembleIndex.from_path(tmp_project).loaded_from_disk


def test_bundled_model_cache_uses_installed_revision(
    tmp_path: Path, tmp_project: Path, mock_model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same model revision reuses indexes across installations and rejects mismatched revisions."""
    monkeypatch.delenv("SEMBLE_MODEL_NAME", raising=False)
    monkeypatch.setenv("SEMBLE_CACHE_LOCATION", str(tmp_path / "cache"))
    manifest = _offline.load_asset_manifest()
    first_bundle = tmp_path / "first" / "semble" / "_bundled"
    second_bundle = tmp_path / "second" / "semble" / "_bundled"
    for bundle in (first_bundle, second_bundle):
        model_dir = bundle / "model"
        model_dir.mkdir(parents=True)
        for name in manifest["model"]["files"]:
            (model_dir / name).touch()

    with patch("semble.index.dense._load_cached", return_value=mock_model) as load_model:
        monkeypatch.setattr(_offline, "_BUNDLED_DIR", first_bundle)
        original = SembleIndex.from_path(tmp_project)
        save_index_to_cache(original, str(tmp_project))
        index_path = find_index_from_cache_folder(str(tmp_project))
        metadata = orjson.loads((index_path / "metadata.json").read_bytes())
        assert metadata["cache_version"] == 2
        assert metadata["model_id"] == f"{manifest['model']['repository']}@{manifest['model']['revision']}"
        assert "model_path" not in metadata

        monkeypatch.setattr(_offline, "_BUNDLED_DIR", second_bundle)
        load_model.reset_mock()
        mock_model.encode.reset_mock()
        assert SembleIndex.from_path(tmp_project).loaded_from_disk
        load_model.assert_called_once_with(str(second_bundle / "model"))
        assert load_previous_for_incremental(str(tmp_project), None, [ContentType.CODE]) is not None
        mock_model.encode.assert_not_called()

        with monkeypatch.context() as custom:
            custom.setenv("SEMBLE_MODEL_NAME", str(first_bundle / "model"))
            assert get_validated_cache(str(tmp_project), None, [ContentType.CODE]) is None
            load_model.reset_mock()
            assert SembleIndex.load_from_disk(index_path).loaded_from_disk
            load_model.assert_called_once_with(str(second_bundle / "model"))

        new_manifest = {**manifest, "model": {**manifest["model"], "revision": "different-revision"}}
        monkeypatch.setattr(_offline, "load_asset_manifest", lambda: new_manifest)
        assert get_validated_cache(str(tmp_project), None, [ContentType.CODE]) is None
        assert load_previous_for_incremental(str(tmp_project), None, [ContentType.CODE]) is None
        load_model.reset_mock()
        with pytest.raises(ValueError, match="different bundled model revision"):
            SembleIndex.load_from_disk(index_path)
        load_model.assert_not_called()


def test_load_save_roundtrip_preserves_manifest(tmp_path: Path, indexed_index: SembleIndex) -> None:
    """load_from_disk followed by save must preserve the incremental manifest."""
    save_a = tmp_path / "a"
    save_b = tmp_path / "b"
    indexed_index.save(save_a)
    with patch.object(StaticModel, "from_pretrained"):
        loaded = SembleIndex.load_from_disk(save_a)
    loaded.save(save_b)
    import json

    manifest_a = json.loads((save_a / "metadata.json").read_text())["files"]
    manifest_b = json.loads((save_b / "metadata.json").read_text())["files"]
    assert manifest_b == manifest_a
    assert len(manifest_b) > 0


def test_load_non_existent(tmp_path: Path, indexed_index: SembleIndex) -> None:
    """Test that saving and loading a folder leads to the same data."""
    with pytest.raises(FileNotFoundError):
        SembleIndex.load_from_disk(tmp_path / "temp")


def test_load_from_disk_missing_files_reports_them(tmp_path: Path) -> None:
    """When the directory exists but required index files are missing, the error lists them."""
    index_dir = tmp_path / "incomplete_index"
    index_dir.mkdir()
    # Create only one of the four expected files so the rest are reported as missing.
    (index_dir / "chunks.json").write_text("[]")

    with pytest.raises(FileNotFoundError, match="Missing:") as exc_info:
        SembleIndex.load_from_disk(index_dir)

    error_msg = str(exc_info.value)
    # The three missing files should all appear in the error message.
    assert "bm25_index" in error_msg
    assert "semantic_index" in error_msg
    assert "metadata.json" in error_msg
    # The file we did create should NOT be listed as missing.
    assert "chunks.json" not in error_msg


@pytest.mark.parametrize(
    ("corruption", "message"),
    [
        ("version", "SembleIndex.from_path"),
        ("counts", "inconsistent document counts"),
        ("bundled_alias", "no model revision"),
    ],
)
def test_load_from_disk_rejects_incompatible_state(
    corruption: str, message: str, tmp_path: Path, indexed_index: SembleIndex
) -> None:
    """Incompatible persistence metadata and component counts are rejected."""
    indexed_index.save(tmp_path)
    if corruption in {"version", "bundled_alias"}:
        path = tmp_path / "metadata.json"
        data = orjson.loads(path.read_bytes())
        if corruption == "version":
            del data["cache_version"]
        else:
            alias = tmp_path / "local-model"
            alias.symlink_to(_offline.bundled_model_dir(), target_is_directory=True)
            data.update(model_path=str(alias))
    else:
        path = tmp_path / "chunks.json"
        data = orjson.loads(path.read_bytes())[:-1]
    path.write_bytes(orjson.dumps(data))

    with pytest.raises(ValueError, match=message):
        SembleIndex.load_from_disk(tmp_path)


def test_from_path_uses_cache_when_valid(tmp_project: Path) -> None:
    """from_path returns the cached index directly when get_validated_cache hits."""
    fake_cached = MagicMock(spec=SembleIndex)
    with patch("semble.index.index.get_validated_cache", return_value=tmp_project / "cache"):
        with patch.object(SembleIndex, "load_from_disk", return_value=fake_cached):
            result = SembleIndex.from_path(tmp_project)
    assert result is fake_cached


@pytest.mark.parametrize("ref", [None, "v1.0"])
def test_from_git_uses_cache_when_valid(ref: str | None) -> None:
    """from_git uses the cache for both URL-only and URL@ref cache keys."""
    fake_cached = MagicMock(spec=SembleIndex)
    with patch("semble.index.index.get_validated_cache", return_value=Path("/cache")):
        with patch.object(SembleIndex, "load_from_disk", return_value=fake_cached):
            result = SembleIndex.from_git("https://github.com/org/repo.git", ref=ref)
    assert result is fake_cached
