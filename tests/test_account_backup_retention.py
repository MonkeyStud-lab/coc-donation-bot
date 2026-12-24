"""Account backup retention is per profile, independent of wall clock and mtime."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from coc_bot.accounts.backup_retention import prune_account_backups
from coc_bot.accounts.store import backup, write


class BackupRetentionTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / 'data'
        self.base = self.data / 'account_backups'

    def save(self, number, root=None):
        root = root or self.root
        write(root / 'data/runtime_state.json', {'number': number})
        write(root / 'data/upgrades/state.json', {'history': [number]})
        when = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=number)
        with patch('coc_bot.accounts.store.datetime') as clock:
            clock.now.return_value = when
            return backup(root)

    def snapshots(self, count=6):
        with patch('coc_bot.accounts.store.prune_account_backups'):
            return [self.save(i) for i in range(count)]

    def test_five_newest_per_profile_with_manifests_and_no_weekly_extras(self):
        other = self.data / 'accounts/profiles' / ('b' * 32)
        preserved = [self.root / 'backups/old', self.data / 'calibration_backups/old',
                     self.base / 'manual-copy', self.data / 'collection/old']
        for item in preserved:
            write(item / 'state.json', {'keep': True})
        for i in range(8):
            self.save(i)
            self.save(i + 20, other)
        for root, start in ((self.root, 3), (other, 23)):
            copies = sorted((root / 'data/account_backups').glob('*Z'))
            self.assertEqual(len(copies), 5)
            for expected, folder in enumerate(copies, start):
                manifest = json.loads((folder / 'manifest.json').read_text())
                for name, digest in manifest.items():
                    self.assertEqual(hashlib.sha256((folder/name).read_bytes()).hexdigest(), digest)
                self.assertEqual(json.loads((folder/'runtime_state.json').read_text())['number'], expected)
            self.assertEqual(prune_account_backups(root), 0)
        for item in preserved:
            self.assertTrue((item / 'state.json').exists())

    def test_preview_uses_utc_name_then_expires_only_older_copies(self):
        folders = self.snapshots(9)
        os.utime(folders[0], (2000000000, 2000000000))
        self.assertEqual(prune_account_backups(self.root, dry_run=True), 4)
        self.assertEqual(sorted(self.base.iterdir()), folders)
        self.assertEqual(prune_account_backups(self.root), 4)
        self.assertEqual(sorted(self.base.iterdir()), folders[-5:])

    def test_failed_copy_or_incomplete_newest_never_expires_a_good_backup(self):
        folders = self.snapshots(5)
        with patch('coc_bot.accounts.store.shutil.copy2', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.save(6)
        self.assertEqual(prune_account_backups(self.root), 0)
        self.assertTrue(all(folder.exists() for folder in folders))

    def test_bad_newest_checksum_or_clock_rollback_keeps_old_copies(self):
        folders = self.snapshots()
        self.assertEqual(prune_account_backups(self.root, just_saved=folders[0]), 0)
        (folders[-1] / 'runtime_state.json').write_bytes(b'changed')
        self.assertEqual(prune_account_backups(self.root), 0)
        self.assertEqual(sorted(self.base.iterdir()), folders)

    def test_manual_additions_invalid_manifest_and_tampered_paths_are_not_removed(self):
        folders = self.snapshots(11)
        (folders[0]/'personal.txt').write_text('keep')
        (folders[1]/'runtime_state.json').write_text('changed')
        (folders[2]/'manifest.json').write_text('x')
        write(folders[3]/'manifest.json', {'../../runtime_state.json': 'a'*64})
        (folders[4]/'upgrades/state.json').unlink()
        self.assertEqual(prune_account_backups(self.root), 1)
        self.assertEqual(sorted(self.base.iterdir()), folders[:5]+folders[6:])
        self.assertTrue((self.data/'runtime_state.json').exists())

    def test_pending_recovery_defers_expiry_and_saved_drafts_remain_intact(self):
        folders = self.snapshots()
        path = self.data / 'layouts/state.json'
        for state in ({'pending': {'backup': str(folders[0])}},
                      {'draft': {'placement': {'step': 'held'}}},
                      {'last_survey': {'payment': {'step': 'sent'}}}):
            write(path, state)
            self.assertEqual(prune_account_backups(self.root), 0)
        write(path, {'draft': {'status': 'draft_needs_placement'}})
        original = path.read_bytes()
        setup = self.data / 'builder_base/setup.json'
        write(setup, {'phase': 'rebuilding_free_boat'})
        self.assertEqual(prune_account_backups(self.root), 0)
        write(setup, {'phase': 'complete'})
        self.assertEqual(prune_account_backups(self.root), 1)
        self.assertEqual(path.read_bytes(), original)

    def test_links_inside_a_snapshot_are_never_followed(self):
        folders = self.snapshots()
        target = self.data / 'upgrades'
        try:
            (folders[0]/'link').symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest('Creating symlinks is not available here')
        self.assertEqual(prune_account_backups(self.root), 0)
        self.assertTrue((target/'state.json').is_file())
        self.assertTrue(folders[0].exists())

    def test_redirected_backup_folder_is_refused(self):
        outside = self.root / 'other'
        folders = [self.save(i, outside) for i in range(5)]
        self.data.mkdir()
        try:
            self.base.symlink_to(outside/'data/account_backups', target_is_directory=True)
        except OSError:
            self.skipTest('Creating symlinks is not available here')
        with self.assertRaises(ValueError):
            self.save(9)
        with self.assertRaises(ValueError):
            prune_account_backups(self.root)
        self.assertTrue(all(folder.exists() for folder in folders))

    def test_housekeeping_failure_does_not_break_a_successful_snapshot(self):
        folders = self.snapshots(5)
        with patch('coc_bot.accounts.store.prune_account_backups', side_effect=PermissionError):
            with self.assertLogs('coc_bot.accounts.store', level='WARNING'):
                newest = self.save(7)
        self.assertTrue((newest/'manifest.json').exists())
        self.assertTrue(all(folder.exists() for folder in folders))
