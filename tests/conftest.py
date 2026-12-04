"""The tests run without the caller's robot: ASTRO_*, HW_* and BASH_ENV (a dev container exports its robot's and has
every bash source dev.bashrc, which resolves it again) go before any test or setUpClass. Each test leaves os.environ
as it found it: astro's main sets ASTRO_ROBOT and the robot's environment for its children."""
import os

import pytest

for key in [k for k in os.environ if k.startswith(('ASTRO_', 'HW_')) or k == 'BASH_ENV']:
    del os.environ[key]


@pytest.fixture(autouse=True)
def own_environment():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
