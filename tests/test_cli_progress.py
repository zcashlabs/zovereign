"""Progress contract tests that need neither Docker nor a chain download."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

MODULE = os.environ.get("STACK_MODULE") or Path(__file__).resolve().parents[1] / "docker/stack.py"
spec = importlib.util.spec_from_file_location("stack", MODULE)
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)

class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        stack.STATUS_ROOT = self.root
    def tearDown(self):
        stack.STATUS_ROOT = None
        self.temp.cleanup()
    def test_cleanup_accepts_exit_between_poll_and_signal(self):
        child = Mock(pid=9999)
        child.poll.return_value = None
        child.wait.return_value = 0
        with patch.object(stack.sys, 'platform', 'linux'), \
                patch.object(stack.os, 'killpg', side_effect=PermissionError('exited')):
            stack.stop(child)
        child.wait.assert_any_call(timeout=0.1)
    def test_cleanup_preserves_the_original_signal_error_for_a_live_child(self):
        for error in (PermissionError('live'), ProcessLookupError('live')):
            with self.subTest(error=type(error).__name__):
                child = Mock(pid=9999)
                child.poll.return_value = None
                child.wait.side_effect = stack.subprocess.TimeoutExpired('child', 0.1)
                with patch.object(stack.os, 'killpg', side_effect=error):
                    with self.assertRaises(type(error)) as caught:
                        stack.stop(child)
                self.assertIs(caught.exception, error)
    def test_atomic_progress_and_live_node_checkpoint(self):
        stack.progress('downloading', 'zakura', completed_bytes=128, total_bytes=256)
        before = (self.root / 'status.json').read_bytes()
        with patch.object(stack, 'blockchain_info', return_value={'blocks': 120, 'estimatedheight': 121, 'bestblockhash': 'a', 'chain': 'main', 'pruned': False}):
            result = stack.status(self.root)
        self.assertEqual(result['completed_bytes'], 128)
        self.assertEqual(result['node']['bestblockhash'], 'a')
        self.assertEqual((self.root / 'status.json').read_bytes(), before)
        self.assertFalse((self.root / 'status.json.tmp').exists())
    def test_probe_before_node_start_reports_progress(self):
        stack.progress('restoring', 'lightwalletd')
        with patch.object(stack, 'blockchain_info', side_effect=OSError('not ready')):
            self.assertEqual(stack.status(self.root)['phase'], 'restoring')
    def test_progress_does_not_break_recovery_when_disk_is_full(self):
        with patch.object(stack, 'write_json', side_effect=OSError('disk full')):
            stack.progress('error', message='original failure')
    def test_phase_changes_do_not_retain_stale_download_fields(self):
        stack.progress('downloading', 'zakura', completed_bytes=128, total_bytes=256)
        stack.progress('ready', compact_block_height=120)
        result = json.loads((self.root / 'status.json').read_text())
        self.assertNotIn('total_bytes', result)
        self.assertEqual(result['phase'], 'ready')

if __name__ == '__main__': unittest.main()
