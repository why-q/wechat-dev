"""Read bundled dashboard sources once, when their Python modules are imported."""

from pathlib import Path


_ROOT = Path(__file__).parent


def load_script(name: str, *, include: str = "") -> str:
    """Preserve JavaScript verbatim, replacing only the named include comment."""
    source = (_ROOT / "scripts" / name).read_bytes().decode("utf-8")
    if not include:
        return source
    marker = f"/* {include} */"
    if source.count(marker) != 1:
        raise ValueError(f"Expected one {marker} in {name}")
    return source.replace(marker, load_script(include))


def load_style(name: str) -> str:
    return (_ROOT / "styles" / "extra" / name).read_bytes().decode("utf-8")


def load_template(name: str) -> str:
    """Load a trusted HTML skeleton once when its renderer is imported."""
    return (_ROOT / "templates" / name).read_text(encoding="utf-8")
