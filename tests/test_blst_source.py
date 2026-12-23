import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_dockerfile_builds_blst_of_the_submodule_commit():
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text()
    pinned = re.findall(r'^ADD https://github\.com/supranational/blst\.git#([0-9a-f]{40}) ', dockerfile, re.M)
    try:
        staged = subprocess.run(
            ['git', 'ls-files', '--stage', 'vendor/blst'], cwd=REPO_ROOT, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip('Not a git checkout: the submodule commit is unknown')
    if not staged:
        pytest.skip('Not a git checkout: the submodule commit is unknown')

    assert pinned == [staged.split()[1]]
