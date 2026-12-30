"""Started by the board's launcher from /maixapp/apps/shared_pour_coach/, next to the `shared_pour_coach` package.

Settings are NAME=value lines in /root/shared_pour_coach.env (chmod 600), outside the app so that an update or a
packaged copy never carries the key. Without MAP_API_KEY the coach still works, by scale and timer alone.
SHARED_POUR_ARGS adds options to `live`, for example --no-dry-run or --roi 0.2,0.1,0.6,0.8.
"""
import os
import shlex
import sys
from contextlib import suppress
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS = Path("/root/shared_pour_coach.env")


def load_settings(path: Path = SETTINGS) -> None:
    try:
        if not path.is_file():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        name, found, value = line.partition("=")
        if found and not line.lstrip().startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("'\""))


def arguments() -> list[str]:
    models = ["--provider", "map", "--camera", "maix", "--mic", "touch"] if os.environ.get("MAP_API_KEY") else ["--provider", "none", "--camera", "none"]
    return ["live", "--scale", "ble", *models, *shlex.split(os.environ.get("SHARED_POUR_ARGS", ""))]


def run() -> int:
    os.chdir(HERE)  # audit trails go to runs/ here
    sys.path.insert(0, str(HERE))
    load_settings()
    from shared_pour_coach.cli import main

    try:
        return main(arguments())
    except SystemExit as e:
        if isinstance(e.code, str):  # nobody reads a log at the bar, so the launcher shows the reason
            with suppress(Exception):
                from maix import app, err

                app.set_exit_msg(err.Err.ERR_RUNTIME, e.code)
        raise


if __name__ == "__main__":
    sys.exit(run())
