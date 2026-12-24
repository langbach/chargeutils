"""Check both distribution formats before attaching the release asset."""

import json
import runpy
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.build_component import COMPONENT, ROOT, build


def test_installation_layouts(tmp_path: Path) -> None:
    config = json.loads((ROOT / "hacs.json").read_text())
    assert config["zip_release"] is True
    assert config["filename"] == "chargeutils.zip"
    manual = tmp_path / "chargeutils-ha.zip"
    release = tmp_path / config["filename"]
    build(manual)
    build(release, marketplace=True)
    with ZipFile(manual) as original, ZipFile(release) as package:
        names = package.namelist()
        assert len(names) == len(set(names))
        assert set(original.namelist()) == {
            f"{COMPONENT.as_posix()}/{n}" for n in names
        }
        assert {
            "manifest.json",
            "services.yaml",
            "translations/da.json",
            "translations/en.json",
            "brand/icon.png",
            "lib/model.py",
            "lib/sources.py",
            "lib/home_assistant.py",
            "lib/__init__.py",
            "LICENSE",
            "__init__.py",
        } <= set(names)
        for name in names:
            assert not Path(name).is_absolute() and ".." not in Path(name).parts
            assert package.read(name) == original.read(f"{COMPONENT.as_posix()}/{name}")
        for name in ("model.py", "sources.py", "home_assistant.py", "__init__.py"):
            assert (
                package.read(f"lib/{name}")
                == (ROOT / "src/chargeutils" / name).read_bytes()
            )
        assert package.read("brand/icon.png").startswith(b"\x89PNG\r\n\x1a\n")
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["domain"] == COMPONENT.name
        assert manifest["name"] == config["name"]
        assert manifest["categories"] == ["energy.ev_charging"]
        package.extractall(tmp_path / COMPONENT)
    assert (tmp_path / COMPONENT / "manifest.json").is_file()


def test_release_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CI entry point must create both archives from a clean source tree."""
    script = ROOT / "scripts/build_component.py"
    monkeypatch.setattr(
        sys, "argv", [str(script), "--output-dir", str(tmp_path / "dist")]
    )
    runpy.run_path(str(script), run_name="__main__")
    with ZipFile(tmp_path / "dist/chargeutils.zip") as archive:
        assert "manifest.json" in archive.namelist()
    with ZipFile(tmp_path / "dist/chargeutils-ha.zip") as archive:
        assert f"{COMPONENT.as_posix()}/manifest.json" in archive.namelist()


def test_exclude_unrelated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shutil import copy2, copytree

    for folder in ("custom_components", "src"):
        copytree(ROOT / folder, tmp_path / folder)
    copy2(ROOT / "LICENSE", tmp_path)
    bundled = tmp_path / COMPONENT / "lib"
    bundled.mkdir(exist_ok=True)
    (bundled / "stale.py").write_text("stale")
    (tmp_path / COMPONENT / "other.png").write_bytes(b"other")
    monkeypatch.setattr("scripts.build_component.ROOT", tmp_path)
    build(tmp_path / "package.zip", marketplace=True)
    with ZipFile(tmp_path / "package.zip") as archive:
        assert "lib/stale.py" not in archive.namelist()
        assert "other.png" not in archive.namelist()


def test_minimum_home_assistant_version() -> None:
    """HA ships probatio, which the config flow imports, from 2026.9.0."""
    config = json.loads((ROOT / "hacs.json").read_text())
    assert config["homeassistant"] == "2026.9.0"
