"""Link a fresh Blood static library into the CPython extension."""

import subprocess
import sys
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext

ROOT = Path(__file__).parent.resolve()


class BuildNative(build_ext):
    def build_extension(self, ext):
        dest = Path(self.build_temp).resolve() / "blood"
        dest.mkdir(exist_ok=True, parents=True)
        archive = dest / "libvena.a"
        subprocess.run(["blood", "pkg", "fetch"], cwd=ROOT / "native", check=True)
        subprocess.run(
            [
                "blood",
                "--frozen",
                "build",
                "vena",
                "--release",
                "--emit",
                "staticlib",
                "--emit-header",
                str(dest / "vena.h"),
                "-o",
                str(archive),
            ],
            cwd=ROOT / "native",
            check=True,
        )
        ext.extra_objects = [str(archive)]
        ext.include_dirs.append(str(dest))
        super().build_extension(ext)


setup(
    cmdclass={"build_ext": BuildNative},
    ext_modules=[
        Extension(
            "vena._native",
            ["native/bridge.c"],
            depends=["native/reactor.blood", "native/package.blood", "native/package.lock"],
            libraries=["pthread", "dl", "m"] if sys.platform == "linux" else [],
        )
    ],
)
