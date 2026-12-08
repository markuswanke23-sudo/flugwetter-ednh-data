import os
import sys

_here = os.path.dirname(__file__)
# Hauptrepo: ../pipeline; Datenrepo (flache Struktur): ..
for p in (os.path.join(_here, "..", "pipeline"), os.path.join(_here, "..")):
    if os.path.isdir(p):
        sys.path.insert(0, p)
