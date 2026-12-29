"""Entry point for Streamlit Community Cloud: runs the dashboard (app.py) from the project folder.

Streamlit Cloud installs deploy/requirements.txt (the dashboard's packages only, without the translation model and
collector libraries) because it sits next to this file. Collection runs in GitHub Actions
(.github/workflows/collect.yml); both use the database in the OUTBREAK_DB_URL secret."""
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
runpy.run_path(str(ROOT / "app.py"), run_name="__main__")
