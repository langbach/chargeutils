"""Bundle the library modules used by HA without installing a package in HA."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = Path("custom_components/chargeutils")


def build(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for path in sorted((ROOT / COMPONENT).rglob("*")):
            if (
                path.suffix in {".json", ".py"}
                and "lib" not in path.relative_to(ROOT / COMPONENT).parts
            ):
                archive.write(path, path.relative_to(ROOT))
        for name in ("__init__.py", "home_assistant.py", "model.py", "verify.py"):
            archive.write(ROOT / "src/chargeutils" / name, COMPONENT / "lib" / name)
        archive.write(ROOT / "LICENSE", COMPONENT / "LICENSE")


if __name__ == "__main__":
    build(ROOT / "dist/chargeutils-ha.zip")
