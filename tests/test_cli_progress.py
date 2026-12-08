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
        with patch.object(stack.os, 'killpg', side_effect=PermissionError('exited')):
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
        stack.progress('restoring', 'ztreamer')
        with patch.object(stack, 'blockchain_info', side_effect=OSError('not ready')):
            self.assertEqual(stack.status(self.root)['phase'], 'restoring')
    def test_storage_keeps_reserved_blocks_out_of_used_space(self):
        disk = Mock(total=1000, used=600, free=350)
        with patch.object(stack.shutil, 'disk_usage', return_value=disk), patch.object(stack, 'blockchain_info', side_effect=OSError()):
            self.assertEqual(stack.status(self.root)['storage'],
                             {'total_bytes': 1000, 'used_bytes': 600, 'free_bytes': 350})

    def test_progress_does_not_break_recovery_when_disk_is_full(self):
        with patch.object(stack, 'write_json', side_effect=OSError('disk full')):
            stack.progress('error', message='original failure')
    def test_phase_changes_do_not_retain_stale_download_fields(self):
        stack.progress('downloading', 'zakura', completed_bytes=128, total_bytes=256)
        stack.progress('ready', compact_block_height=120)
        result = json.loads((self.root / 'status.json').read_text())
        self.assertNotIn('total_bytes', result)
        self.assertEqual(result['phase'], 'ready')

    def test_download_estimate_resumes_from_this_run_and_expires_on_stall(self):
        self.assertEqual(stack.download_estimate(0, 100, 10), {})
        self.assertEqual(stack.download_estimate(100, 20, 0.2), {})
        self.assertEqual(stack.download_estimate(100, 0, 5), {})
        estimate = stack.download_estimate(100, 21, 10)
        self.assertEqual(estimate, {'bytes_per_second': 10, 'eta_seconds': 3})
        with patch.object(stack.time, 'time', return_value=100):
            stack.progress('downloading', 'zakura', completed_bytes=9100, total_bytes=9121, **estimate)
        with patch.object(stack, 'blockchain_info', side_effect=OSError()), patch.object(stack.time, 'time', return_value=161):
            stalled = stack.status(self.root)
        self.assertNotIn('eta_seconds', stalled)
        self.assertNotIn('bytes_per_second', stalled)
        self.assertEqual(stalled['completed_bytes'], 9100)

    def test_optional_ztreamer_metric_does_not_decide_readiness(self):
        from io import BytesIO
        stack.progress('syncing', 'ztreamer')
        for body, expected in [
                (b'# HELP ztreamer_index_durable_block_height test\nztreamer_index_durable_block_height 124\n', 124),
                (b'ztreamer_index_durable_block_height{network="main net",shard="a"} 125 1234567\n', 125),
                (br'ztreamer_index_durable_block_height{source="a } b\"c"} 126', 126),
                (b'ztreamer_index_durable_block_height_extra{network="main"} 900\n', None),
                (b'ztreamer_index_durable_block_height{peer="a"} NaN\nztreamer_index_durable_block_height{peer="b"} 125\n', 125),
                (b'ztreamer_index_durable_block_height{peer="a"} 125\nztreamer_index_durable_block_height{peer="b"} 126\n', None),
                (b'ztreamer_index_durable_block_height NaN\n', None), (b'', None)]:
            with self.subTest(body=body), patch.object(stack, 'urlopen', return_value=BytesIO(body)), patch.object(stack, 'blockchain_info', return_value={'blocks': 200}):
                report = stack.status(self.root)
                self.assertEqual(report.get('wallet_server_height'), expected)
                self.assertEqual(report['phase'], 'syncing')
        with patch.object(stack, 'urlopen', side_effect=OSError('not listening')):
            self.assertIsNone(stack.ztreamer_index_height())


if __name__ == '__main__': unittest.main()
