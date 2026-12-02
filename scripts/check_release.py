"""Build isolated wheel/sdist artifacts and verify their version metadata.

With ``--smoke-install`` the wheel is then installed into a scratch venv
whose dependencies resolve from the package index exactly as a user's
``pip install`` would — a dependency floor that names a version nobody can
download yet fails here, before the upload, instead of at every install
afterwards. ``--expect-tag`` refuses a release ref that disagrees with the
source version.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path


def smoke_install(wheel: Path, entrypoints: list[str], imports: list[str]) -> None:
    """Install *wheel* into a scratch venv and exercise it."""
    with tempfile.TemporaryDirectory(prefix="lithe-release-smoke-") as tmp:
        venv = Path(tmp) / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        ext = ".exe" if os.name == "nt" else ""
        bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / f"python{ext}"
        subprocess.run(
            [str(python), "-m", "pip", "install", "--quiet",
             "--disable-pip-version-check", str(wheel)],
            check=True,
        )
        for module in imports:
            subprocess.run([str(python), "-c", f"import {module}"], check=True)
        for name in entrypoints:
            subprocess.run(
                [str(bin_dir / f"{name}{ext}"), "--version"], check=True)
    print(f"Smoke-installed {wheel.name}: {len(imports)} imports, "
          f"{len(entrypoints)} entry points")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distribution", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--clean", action="store_true",
                        help="remove stale build/dist/egg-info before checking")
    parser.add_argument("--clean-only", action="store_true",
                        help="remove generated build/dist/egg-info and exit")
    parser.add_argument("--expect-tag", metavar="REF",
                        help="the ref being released (GITHUB_REF_NAME); it must "
                             "equal v<version> — a tag that disagrees with the "
                             "source version must never upload")
    parser.add_argument("--smoke-install", action="store_true",
                        help="after validation, install the wheel into a scratch "
                             "venv (dependencies from the index) and exercise it")
    parser.add_argument("--smoke-entrypoint", action="append", default=[],
                        metavar="NAME",
                        help="console script to run with --version (repeatable)")
    parser.add_argument("--smoke-import", action="append", default=[],
                        metavar="MODULE",
                        help="module to import inside the scratch venv (repeatable)")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    version_file = root / args.package / "__init__.py"
    match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]',
                      version_file.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise SystemExit(f"Could not find literal __version__ in {version_file}")
    version = match.group(1)
    if args.expect_tag and args.expect_tag != f"v{version}":
        raise SystemExit(f"Ref {args.expect_tag!r} does not match the source "
                         f"version {version} — fix the tag or the version")

    def clean_generated() -> None:
        for generated in (root / "build", root / "dist",
                          root / f"{args.distribution.replace('-', '_')}.egg-info"):
            if generated.is_dir():
                shutil.rmtree(generated)
            elif generated.exists():
                generated.unlink()

    if args.clean or args.clean_only:
        clean_generated()
    if args.clean_only:
        return 0

    with tempfile.TemporaryDirectory(prefix="lithe-release-check-") as tmp:
        out = Path(tmp)
        subprocess.run([sys.executable, "-m", "build", "--outdir", str(out)],
                       cwd=root, check=True)
        artifacts = sorted(p for p in out.iterdir() if p.is_file())
        wheels = [p for p in artifacts if p.suffix == ".whl"]
        sdists = [p for p in artifacts if p.name.endswith(".tar.gz")]
        if len(wheels) != 1 or len(sdists) != 1 or len(artifacts) != 2:
            raise SystemExit(f"Expected exactly one wheel and sdist, got: {artifacts}")

        # PEP 625: both artifact stems carry the normalized (underscored)
        # distribution name — setuptools never emits dashes in file names.
        expected_stem = args.distribution.replace("-", "_")
        if wheels[0].name != f"{expected_stem}-{version}-py3-none-any.whl":
            raise SystemExit(f"Unexpected wheel name: {wheels[0].name}")
        if sdists[0].name != f"{expected_stem}-{version}.tar.gz":
            raise SystemExit(f"Unexpected sdist name: {sdists[0].name}")

        with zipfile.ZipFile(wheels[0]) as wheel:
            metadata_names = [n for n in wheel.namelist()
                              if n.endswith(".dist-info/METADATA")]
            if len(metadata_names) != 1:
                raise SystemExit("Wheel must contain exactly one METADATA file")
            wheel_metadata = wheel.read(metadata_names[0]).decode("utf-8")
        with tarfile.open(sdists[0], "r:gz") as archive:
            # A setuptools sdist carries TWO PKG-INFO files (top-level and
            # inside lithe_cli.egg-info/); the canonical one is top-level.
            top_pkg_info = f"{expected_stem}-{version}/PKG-INFO"
            if top_pkg_info not in archive.getnames():
                raise SystemExit(f"Sdist lacks top-level {top_pkg_info}")
            stream = archive.extractfile(top_pkg_info)
            assert stream is not None
            sdist_metadata = stream.read().decode("utf-8")

        def _field(metadata: str, name: str) -> str | None:
            # Line-ending agnostic: setuptools writes CRLF METADATA on
            # Windows and LF on Linux, so substring matches on "\n" break.
            for line in metadata.splitlines():
                if line.startswith(f"{name}:"):
                    return line.split(":", 1)[1].strip()
            return None

        for label, metadata in (("wheel", wheel_metadata),
                                ("sdist", sdist_metadata)):
            got_name = _field(metadata, "Name")
            if got_name != args.distribution:
                raise SystemExit(f"{label} has wrong distribution name: "
                                 f"{got_name!r}")
            got_version = _field(metadata, "Version")
            if got_version != version:
                raise SystemExit(f"{label} version differs from source "
                                 f"{version}: {got_version!r}")

        subprocess.run([sys.executable, "-m", "twine", "check", "--strict",
                        *(str(p) for p in artifacts)], check=True)
        if args.smoke_install:
            try:
                smoke_install(wheels[0], args.smoke_entrypoint, args.smoke_import)
            except subprocess.CalledProcessError as exc:
                raise SystemExit(
                    f"Smoke install failed (exit {exc.returncode}): the wheel's "
                    f"dependencies must resolve from the index and its entry "
                    f"points must import — nothing is uploaded until they do") from exc
        print(f"Validated {args.distribution} {version}: wheel + sdist")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
