"""An owned Python helper runtime for trusted profile-authentication fixtures."""

from __future__ import annotations

import shutil
import sys
import sysconfig
import venv
from pathlib import Path


def create_profile_auth_runtime(root: Path, *, source: str) -> tuple[Path, Path, Path]:
    """Create a helper without installed packages; callers own source and pinning."""
    runtime = root / "auth-venv"
    venv.EnvBuilder(with_pip=False, symlinks=sys.platform != "linux").create(runtime)
    interpreter = runtime / "bin/python"
    if sys.platform == "linux":
        interpreter.unlink()
        interpreter.symlink_to(f"python{sys.version_info.major}.{sys.version_info.minor}")
        # Keep the test base runtime private without copying the entire stdlib.
        base = root / "auth-base"
        base_bin = base / "bin"
        base_bin.mkdir(parents=True)
        base_python = base_bin / f"python{sys.version_info.major}.{sys.version_info.minor}"
        shutil.copy2(sys._base_executable, base_python)
        base_python.chmod(0o500)
        (base / "lib").mkdir()
        (base / "lib" / base_python.name).symlink_to(
            Path(sysconfig.get_path("stdlib")).resolve(strict=True), target_is_directory=True
        )
        config = runtime / "pyvenv.cfg"
        config.write_text(
            "\n".join(
                f"home = {base_bin}"
                if line.startswith("home = ")
                else f"executable = {base_python}"
                if line.startswith("executable = ")
                else line
                for line in config.read_text().splitlines()
            )
            + "\n"
        )
    packages = (
        runtime
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    module = packages / "profile_auth_impl.py"
    module.write_text(source)
    bin_dir = root / "trusted-bin"
    bin_dir.mkdir()
    executable = bin_dir / "profile-auth"
    executable.write_text(f"#!{interpreter}\nimport profile_auth_impl\n")
    executable.chmod(0o500)
    return interpreter, module, executable
