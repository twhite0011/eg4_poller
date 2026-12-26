import pathlib
import sys

# app/ modules import each other by bare name, as they do in the container.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "app"))
