"""Build the self-hosted leaderboard and rooms release archive."""

import argparse
from pathlib import Path
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "run.py", "README.md", "ROOM_API.md", ".dockerignore", ".gitignore",
    "SOURCE_RELEASE.md", "lan_room.py", "peer_client.py", "openssl-peer.cnf",
    "deploy/lan_play.py", "deploy/build-peer-windows.ps1",
    "deploy/.env.example", "deploy/Caddyfile", "deploy/Dockerfile",
    "deploy/compose.yaml", "deploy/README.zh-CN.md", "deploy/package.py",
)


def package(output):
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    files = [ROOT / name for name in FILES]
    files.extend(sorted((ROOT / "hleig_private").rglob("*.py")))
    files.extend(sorted((ROOT / "tests").rglob("*.py")))
    for file in files:
        if file.is_symlink() or not file.resolve().is_relative_to(ROOT):
            raise ValueError(f"Refusing external archive member: {file.name}")
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".zip", delete=False) as temporary:
        path = Path(temporary.name)
    try:
        with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for file in files:
                archive.write(file, file.relative_to(ROOT).as_posix())
        with ZipFile(path) as archive:
            invalid = archive.testzip()
            if invalid is not None:
                raise ValueError(f"Archive member failed CRC verification: {invalid}")
        path.replace(output)
    finally:
        path.unlink(missing_ok=True)
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    package(parser.parse_args().output)
