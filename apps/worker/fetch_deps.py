#!/usr/bin/env python3
"""
Download the pinned transcribe.cpp wheels and the model into a directory,
checking every checksum. Usage: fetch_deps.py TARGET_DIR
"""

import hashlib
import os
import platform
import shutil
import sys
import urllib.request
import zipfile

PYPI = "https://files.pythonhosted.org/packages/"
PURE = (
    "a0/92/2350316ca99dde116d9e596161ad06df46899e982db027a5da379b22cb34/transcribe_cpp-0.6.0-py3-none-any.whl",
    "332a5bd73a62b6d63d6b2f06e4b52d9b3c2322de3674ba34609e75947cfae6b1",
)
NATIVE = {
    "x86_64": (
        "dd/91/ef1aaf3a0c59aab00cee9c0c7fc86491684b0d2a8f290a9a9fb9b34eed43/transcribe_cpp_native-0.6.0-py3-none-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
        "3e3bad2ba39de3ba6ebd3e9bee2a7a8bc50cf90e016394ba5be4d9703af90fbb",
    ),
    "aarch64": (
        "17/b6/905482118cf5a6ea1a26fd59ef6aa3aa80f12b9d0e30ca9e08ab2aa04557/transcribe_cpp_native-0.6.0-py3-none-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl",
        "31e6657b3d9f10c2feb9a2b5988f08dda54ffd6c055c583bce774ab9ebc5f789",
    ),
}
MODEL = (
    "https://huggingface.co/handy-computer/cohere-transcribe-2.0-nano-gguf/resolve/e964315c3683c5c767418452ccce0819f455ac11/cohere-transcribe-2.0-nano-Q8_0.gguf",
    "2afb16bce03e75f2c25aefc3dbc0eaba8734a98a6ddb3bba50147d6b6fcbcd89",
)


def digest(path):
    total = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            total.update(block)
    return total.hexdigest()


def fetch(url, path, sha256):
    if not os.path.exists(path) or digest(path) != sha256:
        print("downloading", os.path.basename(path), flush=True)
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with (
            urllib.request.urlopen(request, timeout=60) as response,
            open(path + ".part", "wb") as out,
        ):
            shutil.copyfileobj(response, out, 1 << 20)
        if digest(path + ".part") != sha256:
            sys.exit(f"STOP: checksum mismatch on {path}")
        os.replace(path + ".part", path)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    target = sys.argv[1]
    arch = platform.machine()
    if arch not in NATIVE:
        sys.exit(f"STOP: no build for {arch}")
    lib = os.path.join(target, "lib")
    os.makedirs(lib, exist_ok=True)
    for name, sha256 in (PURE, NATIVE[arch]):
        wheel = os.path.join(target, name.rsplit("/", 1)[1])
        fetch(PYPI + name, wheel, sha256)
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(lib)
    fetch(MODEL[0], os.path.join(target, "model.gguf"), MODEL[1])
    print("done:", target)


if __name__ == "__main__":
    main()
