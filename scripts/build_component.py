"""Bundle the library modules used by HA without installing a package in HA."""

from argparse import ArgumentParser
from io import BytesIO
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = Path("custom_components/chargeutils")


def _bundle(destination: Path | BytesIO) -> None:
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for path in sorted((ROOT / COMPONENT).rglob("*")):
            if (
                path.is_file()
                and (
                    path.suffix in {".json", ".py"}
                    or path == ROOT / COMPONENT / "services.yaml"
                    or path == ROOT / COMPONENT / "brand/icon.png"
                )
                and "lib" not in path.relative_to(ROOT / COMPONENT).parts
            ):
                archive.write(path, path.relative_to(ROOT))
        for name in (
            "__init__.py",
            "home_assistant.py",
            "checks.py",
            "directional.py",
            "simulator.py",
            "model.py",
            "sources.py",
            "verify.py",
            "trace.py",
        ):
            archive.write(ROOT / "src/chargeutils" / name, COMPONENT / "lib" / name)
        archive.write(ROOT / "LICENSE", COMPONENT / "LICENSE")


def build(destination: Path, *, marketplace: bool = False) -> None:
    """Marketplace extracts into the component folder, not the HA config root."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not marketplace:
        _bundle(destination)
        return
    with BytesIO() as data:
        _bundle(data)
        with (
            ZipFile(data) as source,
            ZipFile(destination, "w", compression=ZIP_DEFLATED) as target,
        ):
            for name in source.namelist():
                relative = PurePosixPath(name).relative_to(COMPONENT.as_posix())
                target.writestr(relative.as_posix(), source.read(name))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    output = parser.parse_args().output_dir
    build(output / "chargeutils-ha.zip")
    build(output / "chargeutils.zip", marketplace=True)
