"""После сборки — образ в dist/ под понятным именем: <вид>-<версия>-<плата>.bin.
Их все сразу можно выбрать на сайте, «Прошивки модулей»."""
import pathlib
import re
import shutil

Import("env")  # noqa: F821 — даёт PlatformIO


def collect(source, target, env):
    image = pathlib.Path(str(target[0]))
    kind, version, board = re.search(rb"GARAGE-MODULE\|([a-z0-9_]+)\|([0-9.]+)\|([a-z0-9]+)\|", image.read_bytes()).groups()
    folder = pathlib.Path(env["PROJECT_DIR"]) / "dist"
    folder.mkdir(exist_ok=True)
    shutil.copy(image, folder / f"{kind.decode()}-{version.decode()}-{board.decode()}.bin")


env.AddPostAction("$BUILD_DIR/${PROGNAME}.bin", collect)  # noqa: F821
