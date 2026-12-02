# Rebuilding and releases

Build from a clean checkout, or remove a previous `build/` directory before rebuilding to avoid packaging stale Python modules. The checkout includes Linux grammar libraries; macOS requires a native bundle. Asset revisions are listed in [provenance](provenance.md).

## Linux wheel

On Linux x86_64, activate a development environment and run:

```bash
python -m pip install -e ".[dev,mcp]"
python -m pip install "build==1.5.0" "auditwheel==6.7.0"
export SOURCE_DATE_EPOCH="$(git log -1 --pretty=%ct)"
python -m build --wheel
python scripts/verify_wheel.py --check-linux-policy dist/semble-0.8.0+offline.1-py3-none-manylinux_2_34_x86_64.whl
```

The verifier uses `auditwheel`'s policy analysis to require compatibility with `manylinux_2_34_x86_64` or an older, wider-compatible policy; a filename alone is not sufficient evidence.

## macOS arm64 wheel

Run these commands on Apple Silicon macOS with the Xcode command line tools, rustup, and Node.js with npm installed. Build the extra grammars, then point setuptools at that bundle:

```bash
python -m pip install "build==1.5.0" "delocate==0.13.0" "GitPython==3.1.52" "anyio==4.14.2" "typing-extensions==4.16.0"
rustup toolchain install 1.91 --profile minimal
npm install --prefix /tmp/semble-tree-sitter-cli tree-sitter-cli@0.26.8
export PATH="/tmp/semble-tree-sitter-cli/node_modules/.bin:$PATH"
export MACOSX_DEPLOYMENT_TARGET=11.0
python scripts/build_grammar_bundle.py --platform macos-arm64 --grammar cuda --grammar zsh --output build/macos-arm64-bundle
export SEMBLE_OFFLINE_BUNDLE_DIR="$PWD/build/macos-arm64-bundle"
export SOURCE_DATE_EPOCH="$(git log -1 --pretty=%ct)"
python -m build --wheel
python scripts/verify_wheel.py dist/semble-0.8.0+offline.1-py3-none-macosx_11_0_arm64.whl
delocate-listdeps --all dist/semble-0.8.0+offline.1-py3-none-macosx_11_0_arm64.whl
delocate-wheel --require-archs arm64 --wheel-dir /tmp/semble-delocated dist/semble-0.8.0+offline.1-py3-none-macosx_11_0_arm64.whl
```

The verifier checks every Mach-O header, deployment target, and canonical `@rpath/<filename>` install name. Inspect the delocated audit copy: it should not gain a `.dylibs` directory, and dependencies should be system libraries only.

### Native macOS validation handoff

Install the built wheel into a fresh environment while connected, including test dependencies. Keep the source checkout available for tests, but verify that imports resolve to the installed wheel:

```bash
python -m venv /tmp/semble-macos-check
/tmp/semble-macos-check/bin/python -m pip install "${PWD}/dist/semble-0.8.0+offline.1-py3-none-macosx_11_0_arm64.whl[dev,mcp]"
/tmp/semble-macos-check/bin/python -c 'import pathlib, semble; print(pathlib.Path(semble.__file__).resolve())'
/tmp/semble-macos-check/bin/python -m pytest
```

Run lint, formatting, docstring and type checks from the development environment with `make lint typecheck`. Record the macOS and Python versions, the `delocate` output, and test results in the PR. Generated reports and wheel files stay outside Git.

For the offline check, start with empty caches after installing dependencies and deny networking for the diagnostic process:

```bash
export XDG_CACHE_HOME="$(mktemp -d)"
export SEMBLE_CACHE_LOCATION="$(mktemp -d)"
sandbox-exec -p '(version 1)(allow default)(deny network*)' /tmp/semble-macos-check/bin/python -m semble doctor --full
```

Require [full diagnostics](../README.md#install-and-verify) to pass and confirm dependency grammars appear in the new [grammar cache](provenance.md#grammar-sources). macOS search indexes otherwise default to `~/Library/Caches/semble/`; the explicit `SEMBLE_CACHE_LOCATION` above keeps this test isolated. Use the same `sandbox-exec` prefix for subsequent search commands. Disconnecting networking for the machine is also sufficient; proxy environment variables alone do not block every network client.

With networking denied, search a local fixture repository containing `.py`, `.cu`, `.cuh`, and `.zsh` files. Require the expected source in the search results and no parser errors or line-chunking fallback. An absent fallback warning alone is insufficient: parser failures can log an error instead, and unrecognized languages can fall back silently. A library probe can reject every fallback by patching `semble.chunking.chunking.chunk_lines` to raise, then assert the chunks' language identifiers are `python`, `cuda`, `cuda`, and `zsh`, respectively. On a local FAISS checkout, count indexed CUDA headers and emitted chunk contents that start with whitespace:

```python
from pathlib import Path
import semble
from semble import SembleIndex

index = SembleIndex.from_path("/path/to/faiss")
headers = {chunk.file_path for chunk in index.chunks if chunk.file_path.endswith(".cuh")}
cuda_chunks = [chunk for chunk in index.chunks if chunk.file_path.endswith(".cu")]
indented = [chunk for chunk in cuda_chunks if chunk.content.startswith((" ", "\t"))]
print("indexed CUDA headers:", len(headers))
print("CUDA chunks starting on whitespace:", len(indented), "of", len(cuda_chunks))
print("package MiB:", sum(p.stat().st_size for p in Path(semble.__file__).parent.rglob("*") if p.is_file()) / 2**20)
```

Linux validation of Semble Offline 0.7.3 on FAISS `7767c6396381c6586aba873fda72eec8d6819b7b` found 66 headers and zero of 1,429 emitted CUDA chunks starting with whitespace. That metric does not guarantee whole-function chunks: the upstream chunker splits oversized syntax nodes. Record the actual revision when comparing. The package-size measurement excludes the separate grammar dependency and its extraction cache.

Measure three CLI invocations using the same local FAISS checkout and query: first search with an empty index cache, an unchanged warm search, and a search after editing one source file in a disposable checkout. Use `/usr/bin/time -p sandbox-exec -p '(version 1)(allow default)(deny network*)' /tmp/semble-macos-check/bin/python -m semble search "GPU distance calculation" /path/to/faiss --format text` for each. Verify the persisted chunks contain the edit and a further CLI invocation reuses the updated index. A library probe can wrap `semble.index.create._chunk_file` and `embed_chunks` to require no work on a warm load and work only for the edited file on an incremental update; persist each result with `save_index_to_cache` before reopening it. Compare timing ratios on a sufficiently large repository: the one-file update should be close to the warm search and substantially faster than cold indexing. The earlier 0.7.3 run on two vCPUs took 6.1 s cold, 0.65 s warm, and 0.70 s after one edit; these are comparison ratios, not Mac latency targets.

## Bundle builder behavior

`scripts/build_grammar_bundle.py` checks out `tree-sitter-language-pack` commit `6bb9761028dfc3a72329d15f0f339ec7ccb56159`, checks source metadata against `grammar-sources.json`, applies the tracked C++ linker and exact-revision fetch patches, and compiles only the selected sources. `--grammar NAME` can be repeated; omitting it builds all extras declared in the manifest. Output contains `grammars/`, a platform manifest, and a platform-adjusted `grammar-sources.json`.

Adding an extra means declaring its source in `grammar-sources.json` and supplying its platform library. Bundle-size checks derive the expected set from that source manifest.

## Regenerating Linux asset metadata

After updating the pinned model or Linux grammar libraries, regenerate the asset metadata:

```bash
python scripts/generate_asset_manifest.py
```

The generator reads the declared source set, requires matching `.so` files, and hashes the model and extra libraries into `asset-manifest.json`. Review source pins and asset metadata with the payload change. Keep build outputs and validation reports untracked.

## Reproducibility and release

Release tooling builds clean source snapshots with the staged platform bundle and `SOURCE_DATE_EPOCH`, checks platform wheels, and publishes GitHub Release assets after a maintainer pushes a matching tag. It does not publish sdists. Check [release availability](../README.md#install-and-verify) before using published-wheel commands.
