"""Read bundled dashboard sources once, when their Python modules are imported."""

from pathlib import Path


_ROOT = Path(__file__).parent


def load_script(name: str) -> str:
    return (_ROOT / "scripts" / name).read_bytes().decode("utf-8")


def load_style(name: str) -> str:
    return (_ROOT / "styles" / "extra" / name).read_bytes().decode("utf-8")


def join_script_lines(name: str, *, include: str = "") -> str:
    """Reproduce adjacent Python literals for CSP: omit indentation and standalone // comments."""
    lines = (line.lstrip() for line in load_script(name).split("\n"))
    parts = [line for line in lines if not line.startswith("//")]
    if include:
        # The original multiline blocks ended with a newline and four spaces.
        parts[parts.index(f"/* {include} */")] = load_script(include) + "    "
    return "".join(parts)
