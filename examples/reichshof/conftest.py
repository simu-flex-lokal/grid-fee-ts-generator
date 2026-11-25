import sys
from pathlib import Path

# Paket aus src/ und dieses Beispiel importierbar machen, ohne Installation.
HERE = Path(__file__).resolve().parent
for path in (HERE.parents[1] / "src", HERE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
