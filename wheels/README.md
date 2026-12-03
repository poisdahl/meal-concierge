# Intel macOS wheel

Meal Concierge builds this Intel macOS wheel from PyCA's `cryptography`
50.0.1 source. PyCA ships Apple Silicon wheels for this version. The
repository's dependency lock keeps the same Python package version across
platforms and includes the Intel wheel's SHA-256. The installer adds this
directory to wheel discovery from the selected checkout. For development
environments, use the [local checks](../CONTRIBUTING.md#local-checks).

The build targets Intel macOS 13 or later and statically links OpenSSL 4.0.4.
The wheel includes the upstream licenses. The Intel CI job installs the hash
lock with pip, loads OpenSSL and exercises the synthetic MCP transport.
Use the wheel for development and externally managed installs. The
[runtime guide](../docs/runtime-reference.md) describes launchd on Apple Silicon.

## Build inputs

| Input | SHA-256 |
| --- | --- |
| [cryptography 50.0.1 source](https://pypi.org/project/cryptography/50.0.1/#files) | `5dd9bda1c12b4162f6ff568eeb5e0ff956c28d14406e875cfe8a63a2d414ff20` |
| [OpenSSL 4.0.4 source](https://github.com/openssl/openssl/releases/tag/openssl-4.0.4) | `88224ea8adb1e1802465e2c9095decc7ab8b44b55b9bcf734745bfc2acfa4cd2` |
| [Maturin 1.14.1 Intel wheel](https://pypi.org/project/maturin/1.14.1/#files) | `f3306078070c1508fd715b9116070cbcaff5959024272a9f1e6f5cb29768b86c` |
| [setuptools 84.2.1 wheel](https://pypi.org/project/setuptools/84.2.1/#files) | `ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2` |

Use native CPython 3.12.12 with CFFI 2.1.1, pycparser 3.0 and setuptools
84.2.1 in an isolated build environment. Verify the CFFI and pycparser wheels
against `runtime-requirements.txt`. The compiler inputs are
[Rust 1.94.1](https://static.rust-lang.org/dist/channel-rust-1.94.1.toml)
for `x86_64-apple-darwin`, Apple Clang 17.0.0 and the macOS 15.5 SDK.
Verify the `cargo`, `rustc` and `rust-std` archive hashes against that Rust
release manifest.

## Build procedure

Verify the source archive digests before extracting them. Set `build_root` to
the canonical absolute directory containing the two extracted archives and
`build_python` to the build environment's Python. Put the pinned `cargo`,
`rustc` and `maturin` on PATH. Use a separate Cargo cache under `build_root`.

```sh
cd "$build_root/openssl-4.0.4"
SOURCE_DATE_EPOCH=1796083200 MACOSX_DEPLOYMENT_TARGET=13.0 ./Configure \
  darwin64-x86_64-cc no-shared no-module no-tests \
  --prefix=/usr/local --openssldir=/etc/ssl
SOURCE_DATE_EPOCH=1796083200 MACOSX_DEPLOYMENT_TARGET=13.0 make -j8 build_libs
make install_dev DESTDIR="$build_root/openssl-404-stage"
```

Copy `openssl-4.0.4/LICENSE.txt` into the extracted cryptography source as
`LICENSE.OPENSSL` and add that filename to the project's `license-files`
array in `pyproject.toml`. The cryptography implementation and upstream
`Cargo.lock` stay intact.

```sh
cd "$build_root/cryptography-50.0.1"
CARGO_HOME="$build_root/cargo-home" cargo fetch --locked --target x86_64-apple-darwin
SOURCE_DATE_EPOCH=1796083200 MACOSX_DEPLOYMENT_TARGET=13.0 \
  CARGO_HOME="$build_root/cargo-home" OPENSSL_STATIC=1 \
  OPENSSL_DIR="$build_root/openssl-404-stage/usr/local" \
  RUSTFLAGS="--remap-path-prefix=$build_root=/build/meal-concierge-intel" \
  CFLAGS="-ffile-prefix-map=$build_root=/build/meal-concierge-intel" \
  maturin build --release --strip --locked --offline --target x86_64-apple-darwin \
    --features pyo3/abi3-py311 --interpreter "$build_python" --out "$build_root/built-wheel"
```

From the Meal Concierge checkout, use the original build wheel and the
original build root to normalize the SBOM references and update `RECORD`.
Pass an output pathname with the same wheel filename in a separate directory.

```sh
python3 wheels/normalize_sbom.py "$built_wheel" "$build_root" "$output_wheel"
```

Check the extension architecture and shared library dependencies with `file`
and `otool -L`, then run the pinned MCP probe on Intel. Record the normalized
wheel's hash in `runtime-requirements.txt`.
