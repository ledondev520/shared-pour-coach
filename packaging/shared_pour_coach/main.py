"""Started by the board's launcher from /maixapp/apps/shared_pour_coach/, next to the `shared_pour_coach` package.

Settings are NAME=value (or shell-style `export NAME="value"`) lines in /root/shared_pour_coach.env (chmod 600),
outside the app so that an update or a packaged copy never carries the key. Without MAP_API_KEY the coach still
works, by scale and timer alone. SHARED_POUR_ARGS adds options to `live`, for example --no-dry-run or --roi 0.2,0.1,0.6,0.8.
"""
import io
import os
import re
import shlex
import sys
from contextlib import redirect_stderr, suppress
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS = Path("/root/shared_pour_coach.env")


class _TeeStderr:
    """Mirror stderr to the original stream while capturing it for on-screen exit messages."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self._buf = io.StringIO()

    def write(self, text: str) -> int:
        self._buf.write(text)
        return self._stream.write(text)

    def flush(self) -> None:
        self._stream.flush()

    def getvalue(self) -> str:
        return self._buf.getvalue()


def _parse_env_value(raw: str, source: str) -> str:
    value = raw.strip()
    if not value or value.startswith("#"):
        return ""
    if value[0] in ("'", '"'):
        quote = value[0]
        out: list[str] = []
        i = 1
        while i < len(value):
            ch = value[i]
            if quote == '"' and ch == "\\" and i + 1 < len(value):
                nxt = value[i + 1]
                if nxt in ('"', "\\"):
                    out.append(nxt)
                    i += 2
                    continue
            if ch == quote:
                rest = value[i + 1:].strip()
                if rest and not rest.startswith("#"):
                    raise ValueError(f"{source}: 引号后有多余内容")
                return "".join(out)
            out.append(ch)
            i += 1
        raise ValueError(f"{source}: 引号未闭合")
    for i, ch in enumerate(value):
        if ch == "#" and value[i - 1].isspace():
            return value[:i].rstrip()
    return value


def load_settings(path: Path = SETTINGS) -> None:
    try:
        if not path.is_file():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        stripped = re.sub(r"^export\s+", "", stripped)
        name, found, raw = stripped.partition("=")
        name = name.strip()
        if not found or not name.isidentifier():
            continue
        value = _parse_env_value(raw, f"{path}:{lineno} ({name})")
        os.environ.setdefault(name, value)


def _requested_option(extra: list[str], flag: str) -> str | None:
    value: str | None = None
    prefix = f"{flag}="
    i = 0
    while i < len(extra):
        token = extra[i]
        if token == "--":
            break
        if token == flag and i + 1 < len(extra):
            value = extra[i + 1]
            i += 2
            continue
        if token.startswith(prefix):
            value = token.split("=", 1)[1]
        i += 1
    return value


def arguments() -> list[str]:
    has_key = bool(os.environ.get("MAP_API_KEY"))
    try:
        extra = shlex.split(os.environ.get("SHARED_POUR_ARGS", ""))
    except ValueError as e:
        raise ValueError(f"SHARED_POUR_ARGS 解析失败: {e}") from None
    mic = _requested_option(extra, "--mic")
    if mic not in (None, "none") and not has_key:
        raise ValueError("启用 --mic 需要先在 /root/shared_pour_coach.env 中配置 MAP_API_KEY")
    provider = _requested_option(extra, "--provider")
    effective_provider = provider if provider is not None else ("map" if has_key else "none")
    if has_key:
        models = ["--provider", "map", "--camera", "maix"]
        if effective_provider == "map":
            models.extend(["--mic", "touch"])
    else:
        models = ["--provider", "none", "--camera", "none"]
    return ["live", "--scale", "ble", *models, *extra]


def _set_exit_msg(message: str) -> None:
    text = message.strip()
    if not text:
        return
    key = os.environ.get("MAP_API_KEY")
    if key and key in text:
        text = text.replace(key, "***")
    with suppress(Exception):
        from maix import app, err

        app.set_exit_msg(err.Err.ERR_RUNTIME, text)


def run(settings: Path | None = None) -> int:
    os.chdir(HERE)  # audit trails go to runs/ here
    sys.path.insert(0, str(HERE))
    tee = _TeeStderr(sys.stderr)
    try:
        load_settings(SETTINGS if settings is None else settings)
        argv = arguments()
        from shared_pour_coach.cli import main

        with redirect_stderr(tee):
            return main(argv)
    except SystemExit as e:
        if isinstance(e.code, str) and e.code.strip():
            _set_exit_msg(e.code)
        elif e.code not in (None, 0):
            _set_exit_msg(tee.getvalue().strip() or f"退出码 {e.code}")
        raise
    except (ValueError, OSError, RuntimeError) as e:
        msg = str(e) or type(e).__name__
        _set_exit_msg(msg)
        raise SystemExit(msg) from None


if __name__ == "__main__":
    sys.exit(run())
