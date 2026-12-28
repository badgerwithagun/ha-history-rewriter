"""Zips the integration for the Marketplace, with the package its symlink points at copied in."""

import json
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

REPOSITORY = Path(__file__).parent.parent
INTEGRATION = REPOSITORY / "custom_components" / "history_rewriter"


def build_integration_zip(folder: Path) -> Path:
    path = folder / json.loads((REPOSITORY / "hacs.json").read_text())["filename"]
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for file in sorted(INTEGRATION.rglob("*", recurse_symlinks=True)):
            if file.is_file() and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(INTEGRATION))
    return path


if __name__ == "__main__":
    print(build_integration_zip(Path(sys.argv[1])))
