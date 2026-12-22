"""Логика прошивок модулей (firmware/) — чистый C++, собирается и
проверяется на компьютере, без платы."""
import pathlib
import shutil
import subprocess

import pytest

FIRMWARE = pathlib.Path(__file__).resolve().parent.parent / "firmware"


@pytest.mark.skipif(shutil.which("g++") is None, reason="нет g++")
@pytest.mark.parametrize("source", sorted(p.name for p in (FIRMWARE / "tests").glob("test_*.cpp")))
def test_logic(source, tmp_path):
    binary = tmp_path / "logic"
    subprocess.run(["g++", "-std=c++17", "-Wall", "-Werror", f"-I{FIRMWARE}/lib/control/src",
                    str(FIRMWARE / "tests" / source), "-o", str(binary)], check=True)
    result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout
