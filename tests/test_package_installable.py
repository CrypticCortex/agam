import subprocess
import pathlib


def test_uv_sync_succeeds():
    root = pathlib.Path(__file__).resolve().parent.parent
    r = subprocess.run(["uv", "sync"], cwd=root, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_wheel_includes_installer_resources(tmp_path):
    """A source checkout can hide missing wheel data via _find_resource."""
    import zipfile

    root = pathlib.Path(__file__).resolve().parents[1]
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
        cwd=root,
        check=True,
        capture_output=True,
        timeout=60,
    )
    (wheel,) = tmp_path.glob("*.whl")
    files = [
        root / "knowledge/graph-schema.sql",
        *root.glob("prompts/*.txt"),
        *root.glob("templates/*.template"),
        *root.glob("templates/agam-watchdog.*"),
    ]
    with zipfile.ZipFile(wheel) as archive:
        for path in files:
            key = "agam/" + path.relative_to(root).as_posix()
            assert archive.read(key) == path.read_bytes()
        assert not any(name.endswith((".db", ".sqlite")) for name in archive.namelist())
