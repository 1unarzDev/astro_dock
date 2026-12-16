"""astro.crane_stacks: team stack dirs land on crane's stack path once, other lines and comments stay."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

from astro import crane_stacks  # noqa: E402

HOME = Path('/home/ana')


class Merge(unittest.TestCase):
    def test_a_new_file_gets_the_dir_under_home_as_tilde(self):
        text, added = crane_stacks.merge('', ['/home/ana/astro_dock/src/nav/config/crane'], HOME)
        assert added == ['~/astro_dock/src/nav/config/crane']
        assert 'stacks: [~/astro_dock/src/nav/config/crane]' in text and text.startswith('#')

    def test_a_dir_already_there_changes_nothing(self):
        before = 'sim:\n  default: x\nstacks: [~/astro_dock/src/nav/config/crane]   # team\n'
        text, added = crane_stacks.merge(before, ['~/astro_dock/src/nav/config/crane'], HOME)
        assert (text, added) == (before, [])

    def test_another_dir_joins_the_one_line_list_and_the_rest_stays(self):
        before = '# mine\nstacks: [/opt/other]\ntests_file: ~/t.yaml\n'
        text, added = crane_stacks.merge(before, ['/srv/team/config/crane'], HOME)
        assert added == ['/srv/team/config/crane']
        assert text.splitlines()[0] == '# mine' and text.splitlines()[2] == 'tests_file: ~/t.yaml'
        assert text.splitlines()[1].startswith('stacks: [/opt/other, /srv/team/config/crane]')

    def test_a_block_list_is_left_for_a_person(self):
        text, added = crane_stacks.merge('stacks:\n  - /opt/other\n', ['/srv/team'], HOME)
        assert text is None and added == ['/srv/team']


if __name__ == '__main__':
    unittest.main()
