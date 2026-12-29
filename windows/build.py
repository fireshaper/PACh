"""Build the Windows installer: windows/out/PACh-<version>-setup.exe

    python windows/build.py --python-zip python-3.13.12-embed-amd64.zip [--iscc path/to/ISCC.exe]

The zip is the "Windows embeddable package (64-bit)" from python.org; it goes into the installer as it
is, so that nobody needs to have Python. ISCC.exe is Inno Setup's compiler (jrsoftware.org).
Run it on Windows.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYTHON_ZIP = "76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0"       # 3.13.12, 64-bit
CARDS = ("teo.json", "nkechi.json")         # the two that come with PACh, and no others that are lying about


def lay_out(python_zip: Path, files: Path) -> None:
    if files.exists():
        shutil.rmtree(files)
    with zipfile.ZipFile(python_zip) as z:
        z.extractall(files / "python")
    # Where this Python looks for modules: its own, and the folder PACh is in.
    for pth in (files / "python").glob("python*._pth"):
        pth.write_text(pth.read_text("utf-8").replace("\n.\n", "\n.\n..\n", 1), "utf-8")
    shutil.copytree(ROOT / "pach", files / "pach", ignore=shutil.ignore_patterns("__pycache__"))
    (files / "cards").mkdir()
    for card in CARDS:
        shutil.copy2(ROOT / "cards" / card, files / "cards")
    shutil.copy2(ROOT / "LICENSE", files / "LICENSE.txt")
    # Compiled here, by the Python that will run it, so it starts quickly and writes nothing beside itself.
    subprocess.run([files / "python" / "python.exe", "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash",
                    "-s", files, files / "pach"], check=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--python-zip", type=Path, required=True)
    ap.add_argument("--iscc", type=Path, default=Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"))
    ap.add_argument("--any-python", action="store_true", help="take a zip other than the one this was made with")
    args = ap.parse_args()
    if not args.any_python and hashlib.sha256(args.python_zip.read_bytes()).hexdigest() != PYTHON_ZIP:
        raise SystemExit("That is not the python-3.13.12-embed-amd64.zip this was made with. For another version: --any-python")
    if not args.iscc.exists():
        raise SystemExit(f"No Inno Setup at {args.iscc}. Install it, or say where it is with --iscc")

    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "pach" / "__init__.py").read_text("utf-8"))[1]
    files, out = HERE / "files", HERE / "out"
    lay_out(args.python_zip, files)
    subprocess.run([args.iscc, "/Qp", f"/DVersion={version}", f"/DNumbers={version.split('-')[0]}", f"/DFiles={files}",
                    f"/DOutput={out}", HERE / "pach.iss"], check=True)
    made = out / f"PACh-{version}-setup.exe"
    print(f"{made}  {made.stat().st_size / 1e6:.1f} MB\nsha256 {hashlib.sha256(made.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    sys.exit(main())
