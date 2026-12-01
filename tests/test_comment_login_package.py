"""Exercise the Docker COPY layout without building or contacting a registry."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


def test_main_image_layout_contains_login_dependencies(tmp_path):
    root = Path(__file__).resolve().parents[1]
    image = tmp_path/"image"
    image.mkdir()
    for line in (root/"Dockerfile").read_text().splitlines():
        if not line.startswith("COPY "): continue
        parts = shlex.split(line)
        if not parts or parts[0] != "COPY": continue
        sources, destination = parts[1:-1], image/parts[-1].removeprefix("./")
        sources = [source for source in sources if source.split("/")[0] in {"app", "web", "local_helper", "crawler_service"}]
        for source in sources:
            path = root/source
            if path.is_dir():
                shutil.copytree(path, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                destination.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination/path.name)
    env = {**os.environ, "PYTHONPATH": "", "PYTHON_DOTENV_DISABLED": "1",
           "VIDEOINSIGHT_DB_PATH": str(image/"data/main.db"), "VIDEOINSIGHT_AUTH_PASSWORD_HASH": "",
           "VIDEOINSIGHT_AUTH_TOKEN": "", "VIDEOINSIGHT_MOCK_MODE": "true"}
    process = subprocess.run([sys.executable, "-c", "import app.main; from app.comment_login import LoginManager; print('layout-import-ok')"],
                             cwd=image, env=env, capture_output=True, text=True, timeout=60)
    assert process.returncode == 0, process.stderr
    assert "layout-import-ok" in process.stdout
