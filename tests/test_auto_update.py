from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auto_update


def result(code=0, output=''):
    return subprocess.CompletedProcess(['git'], code, stdout=output, stderr='')


class AutoUpdateTests(unittest.TestCase):
    def test_clean_worktree_checks_tracked_files_only(self):
        with patch('auto_update.run_git', return_value=result(0, '')) as run_git:
            self.assertTrue(auto_update.working_tree_clean())
        run_git.assert_called_once_with('status', '--porcelain', '--untracked-files=no')
        with patch('auto_update.run_git', return_value=result(0, ' M bot.py\n')):
            self.assertFalse(auto_update.working_tree_clean())

    def test_only_fast_forward_remote_update_is_accepted(self):
        calls = [result(), result(0, 'local\n'), result(0, 'remote\n'), result()]
        with patch('auto_update.run_git', side_effect=calls):
            self.assertTrue(auto_update.update_available())

    def test_diverged_history_is_not_automatically_applied(self):
        calls = [result(), result(0, 'local\n'), result(0, 'remote\n'), result(1)]
        with patch('auto_update.run_git', side_effect=calls):
            self.assertFalse(auto_update.update_available())


if __name__ == '__main__':
    unittest.main()


