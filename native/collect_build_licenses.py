from __future__ import annotations

import argparse
import importlib.metadata
import importlib
import shutil
import sys
from pathlib import Path


def collect(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not python_license.is_file():
        raise FileNotFoundError(f"CPython license file not found: {python_license}")
    shutil.copy2(python_license, destination / "CPython-LICENSE.txt")

    index = [
        "Third-party license files for components bundled with the portable application.",
        "Each notice is preserved from the matching runtime or build distribution.",
        "",
        f"CPython {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}: licenses/CPython-LICENSE.txt",
    ]

    pyinstaller = importlib.metadata.distribution("PyInstaller")
    bootloader_license = next(
        (item for item in pyinstaller.files or () if Path(str(item)).name.casefold() == "copying.txt"),
        None,
    )
    if bootloader_license is None:
        raise FileNotFoundError("PyInstaller's bootloader license notice is missing")
    pyinstaller_notice = Path(pyinstaller.locate_file(bootloader_license))
    target = destination / "PyInstaller-COPYING.txt"
    shutil.copy2(pyinstaller_notice, target)
    index.append(f"PyInstaller {pyinstaller.version} bootloader (GPLv2 with bootloader exception): licenses/{target.name}")

    runtime_internal = destination.parent / "native-runtime" / "worker" / "_internal"
    if runtime_internal.is_dir():
        openssl_dlls = (runtime_internal / "libcrypto-3.dll", runtime_internal / "libssl-3.dll")
        included = [path for path in openssl_dlls if path.is_file()]
        if included:
            if len(included) != len(openssl_dlls):
                raise RuntimeError("Frozen runtime contains only one of libcrypto-3.dll and libssl-3.dll")
            openssl_version = importlib.import_module("ssl").OPENSSL_VERSION.split()[1]
            openssl_license = Path(__file__).with_name(f"OpenSSL-{openssl_version}-LICENSE.txt")
            if not openssl_license.is_file():
                raise FileNotFoundError(f"OpenSSL {openssl_version} is bundled, but its upstream license is missing: {openssl_license}")
            target = destination / openssl_license.name
            shutil.copy2(openssl_license, target)
            index.append(f"OpenSSL {openssl_version}: licenses/{target.name}")
    (destination / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(index) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    collect(args.destination)


if __name__ == "__main__":
    main()
