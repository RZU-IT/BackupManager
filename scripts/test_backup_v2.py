import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import backup_core as core
import backup_windows as win
import mega_status

class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rzu-backup-v2-")
        self.root = Path(self.temp.name)
        self.source = self.root / "Source éè 中文"
        self.usb = self.root / "usb"
        self.local = self.root / "local"
        self.restore_to = self.root / "restaurer"
        for folder in (self.source, self.usb, self.local, self.restore_to):
            folder.mkdir()
        (self.source / "vide").mkdir()
        (self.source / "fichier.txt").write_text("Données importantes αβγ", encoding="utf-8")
        (self.source / "manifest.json").write_text("Ce fichier est une donnée utilisateur.", encoding="utf-8")
        (self.source / "backup.json").write_text("Autre donnée utilisateur.", encoding="utf-8")
        (self.source / "binaire.bin").write_bytes(os.urandom(2 * 1024 * 1024))
        self.drive = dict(root=str(self.usb), identity="USB-TEST-1", filesystem="NTFS", free=1024 ** 3, total=2 * 1024 ** 3, label="TEST UNIQUEMENT")
        self.config = dict(backup_folder_name="RZU_BACKUPS", require_mega_current=True)
        self.mega_state = "synced"
        self.events = []

    def tearDown(self):
        self.temp.cleanup()

    def guard(self, root):
        return self.drive.copy()

    def query(self, source):
        return dict(state=self.mega_state, message="État MEGA simulé : " + self.mega_state, checked_at=time.time())

    def engine(self, notify=None, cancel=None):
        return core.Engine(self.local, notify or self.events.append, cancel, self.guard, self.query)

    def backup(self):
        return self.engine().backup(self.source, self.drive.copy(), self.config)

    def partial(self):
        return next((self.usb / "RZU_BACKUPS").glob(".incomplet-*"))

    def test_copy_hash_and_reserved_metadata_names(self):
        folder = self.backup()
        engine = self.engine()
        files, dirs, base = engine.verify(folder)
        self.assertEqual(len(files), 4)
        self.assertTrue((base / "vide").is_dir())
        for file in self.source.iterdir():
            if file.is_file():
                self.assertEqual(file.read_bytes(), (base / file.name).read_bytes())
        self.assertNotIn(str(self.source), (folder / "meta" / "backup.json").read_text(encoding="utf-8"))

    def test_restore_verified_new_folder(self):
        folder = self.backup()
        existing = self.restore_to / "fichier.txt"
        existing.write_text("Ne pas remplacer")
        restored = self.engine().restore(folder, self.restore_to)
        self.assertEqual(existing.read_text(), "Ne pas remplacer")
        self.assertEqual((restored / "fichier.txt").read_bytes(), (self.source / "fichier.txt").read_bytes())
        self.assertTrue((restored / "vide").is_dir())

    def test_mega_pending_blocks_backup(self):
        self.mega_state = "pending"
        with self.assertRaisesRegex(RuntimeError, "MEGA"):
            self.backup()
        self.assertTrue((self.source / "fichier.txt").exists())
        self.assertFalse(list(self.usb.iterdir()))

    def test_inaccessible_source_names_blocked_path_before_usb_write(self):
        blocked = self.source / ".ansible-tmp"
        error = PermissionError(13, "Accès refusé", str(blocked))
        with patch.object(core, "source_plan", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, r"Lecture de la source impossible.*\.ansible-tmp.*Accès refusé"):
                self.backup()
        self.assertFalse(list(self.usb.iterdir()))
        self.assertFalse((self.local / "jobs").exists())

    def test_low_space_explains_requirement_before_usb_write(self):
        self.drive["free"] = 0
        with self.assertRaisesRegex(RuntimeError, r"Espace insuffisant.*[0-9.]+ Mio.*0\.0 Mio libres"):
            self.backup()
        self.assertFalse(list(self.usb.iterdir()))
        self.assertFalse((self.local / "jobs").exists())

    def test_mega_unknown_is_not_green(self):
        for code in (1, 2, 3, 4, 8, 9, 10, 42):
            self.assertNotEqual(mega_status.state_from_code(code)["state"], "synced")
        self.assertEqual(mega_status.state_from_code(0)["state"], "synced")

    def test_local_backup_explicitly_allowed(self):
        self.mega_state = "unavailable"
        self.config["require_mega_current"] = False
        folder = self.backup()
        self.assertTrue(core.read_json(folder / "meta" / "backup.json")["local_only"])

    def test_mega_changes_before_finalization(self):
        def notify(event):
            if event.get("phase") == "Contrôle final de la source":
                self.mega_state = "paused"
        with self.assertRaisesRegex(RuntimeError, "MEGA"):
            self.engine(notify).backup(self.source, self.drive.copy(), self.config)
        self.assertTrue(self.partial().exists())
        self.assertFalse(list((self.usb / "RZU_BACKUPS").glob("20*")))

    def test_space_error_preserves_old_backups(self):
        old = self.backup()
        self.drive["free"] = 0
        with self.assertRaisesRegex(RuntimeError, "Espace"):
            self.backup()
        self.assertTrue(old.exists())
        self.engine().verify(old)

    def test_cancel_mid_copy_and_resume(self):
        cancel = threading.Event()
        engine = self.engine(cancel=cancel)
        def hook(phase):
            if phase == "copy-chunk":
                cancel.set()
        engine.test_hook = hook
        with self.assertRaises(core.Cancelled):
            engine.backup(self.source, self.drive.copy(), self.config)
        partial = self.partial()
        self.assertEqual(core.Engine.history(partial.parent)[0]["state"], "Incomplète")
        folder = self.engine().backup(self.source, self.drive.copy(), self.config, partial.name[11:])
        self.engine().verify(folder)

    def test_source_changes_refuse_resume(self):
        cancel = threading.Event()
        engine = self.engine(cancel=cancel)
        engine.test_hook = lambda phase: cancel.set() if phase == "copy-chunk" else None
        with self.assertRaises(core.Cancelled):
            engine.backup(self.source, self.drive.copy(), self.config)
        (self.source / "fichier.txt").write_text("Nouvelle version")
        with self.assertRaisesRegex(RuntimeError, "source a changé"):
            self.engine().backup(self.source, self.drive.copy(), self.config, self.partial().name[11:])

    def test_source_modified_during_backup_stays_incomplete(self):
        def notify(event):
            if event.get("phase") == "Contrôle final de la source":
                (self.source / "fichier.txt").write_text("Modification externe")
        with self.assertRaisesRegex(RuntimeError, "source a changé"):
            self.engine(notify).backup(self.source, self.drive.copy(), self.config)
        self.assertTrue(self.partial().exists())

    def test_source_change_with_original_size_and_date_is_detected(self):
        path = self.source / "backup.json"
        def notify(event):
            if event.get("phase") == "Contrôle final de la source":
                stat = path.stat()
                path.write_bytes(b"x" * stat.st_size)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaisesRegex(RuntimeError, "altéré"):
            self.engine(notify).backup(self.source, self.drive.copy(), self.config)

    def test_resume_rechecks_source_even_if_original_date_preserved(self):
        cancel = threading.Event()
        engine = self.engine(cancel=cancel)
        def hook(phase):
            if phase == "copy-chunk" and hasattr(engine, "completed_store") and "backup.json" in engine.completed_store:
                cancel.set()
        engine.test_hook = hook
        with self.assertRaises(core.Cancelled):
            engine.backup(self.source, self.drive.copy(), self.config)
        path = self.source / "backup.json"
        stat = path.stat()
        path.write_bytes(b"x" * stat.st_size)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaisesRegex(RuntimeError, "altéré"):
            self.engine().backup(self.source, self.drive.copy(), self.config, self.partial().name[11:])

    def test_usb_identity_change_stops_without_purge(self):
        original = self.drive.copy()
        engine = self.engine()
        def hook(phase):
            if phase == "copy-chunk":
                self.drive["identity"] = "AUTRE-CLE"
                engine.last_check = 0
        engine.test_hook = hook
        with self.assertRaisesRegex(RuntimeError, "support USB a changé"):
            engine.backup(self.source, original, self.config)
        self.assertEqual((self.source / "fichier.txt").read_text(encoding="utf-8"), "Données importantes αβγ")

    def test_checksum_detects_changed_backup(self):
        folder = self.backup()
        (folder / "data" / "fichier.txt").write_text("Altération")
        with self.assertRaisesRegex(RuntimeError, "altéré"):
            self.engine().verify(folder)

    def test_extra_file_refused(self):
        folder = self.backup()
        (folder / "data" / "ajout.txt").write_text("Étranger")
        with self.assertRaisesRegex(RuntimeError, "hors manifeste"):
            self.engine().verify(folder)

    def test_manifest_traversal_refused_before_restore(self):
        folder = self.backup()
        path = folder / "meta" / "manifest.json"
        manifest = core.read_json(path)
        manifest["files"][0]["path"] = "../../hors.txt"
        core.atomic_json(path, manifest)
        with self.assertRaisesRegex(RuntimeError, "hors sauvegarde"):
            self.engine().restore(folder, self.restore_to)
        self.assertEqual(list(self.restore_to.iterdir()), [])

    def test_manifest_absolute_and_ads_injection_refused(self):
        for path in ("C:/Windows/fichier", "../fichier", "/fichier", "dossier\\fichier", "NUL", "COM1.txt", "a/./b", "a//b", "a:stream"):
            with self.assertRaises(RuntimeError):
                core.relative(path)

    def test_reparse_points_rejected(self):
        target = self.root / "extérieur"
        target.mkdir()
        os.symlink(target, self.source / "lien", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "Lien"):
            self.backup()

    def test_ntfs_streams_backup_restore(self):
        path = self.source / "fichier.txt"
        with open(str(path) + ":Zone.Identifier", "w") as stream:
            stream.write("[ZoneTransfer]\nZoneId=3")
        folder = self.backup()
        self.engine().verify(folder)
        restored = self.engine().restore(folder, self.restore_to)
        with open(str(restored / "fichier.txt") + ":Zone.Identifier") as stream:
            self.assertEqual(stream.read(), "[ZoneTransfer]\nZoneId=3")

    def test_ntfs_streams_refused_on_exfat(self):
        with open(str(self.source / "fichier.txt") + ":Zone.Identifier", "w") as stream:
            stream.write("ZoneId=3")
        self.drive["filesystem"] = "exFAT"
        with self.assertRaisesRegex(RuntimeError, "flux NTFS"):
            self.backup()
        self.assertFalse(list(self.usb.iterdir()))

    def test_fat32_large_file_preflight(self):
        plan = core.source_plan(self.source)
        plan["files"][0]["streams"][""] = 5 * 1024 ** 3
        self.drive["filesystem"] = "FAT32"
        with patch.object(core, "source_plan", return_value=plan), self.assertRaisesRegex(RuntimeError, "FAT32"):
            self.backup()
        self.assertFalse(list(self.usb.iterdir()))

    def test_metadata_names_do_not_hide_user_files(self):
        (self.source / "vide" / "manifest.json").write_text("Aussi à copier")
        folder = self.backup()
        files, _, _ = self.engine().verify(folder)
        self.assertIn("vide/manifest.json", [file["path"] for file in files])

    def test_history_recovers_without_catalogue(self):
        folder = self.backup()
        (folder.parent / "history.json").write_text("INVALID")
        self.assertEqual(core.Engine.history(folder.parent)[0]["id"], folder.name)

    def test_prepublication_interruption_remains_resumable_in_history(self):
        engine = self.engine()
        def hook(phase):
            if phase == "before-publish":
                raise OSError("Interruption avant publication")
        engine.test_hook = hook
        with self.assertRaises(OSError):
            engine.backup(self.source, self.drive.copy(), self.config)
        partial = self.partial()
        self.assertEqual(core.Engine.history(partial.parent)[0]["state"], "Incomplète")
        folder = self.engine().backup(self.source, self.drive.copy(), self.config, partial.name[11:])
        self.engine().verify(folder)

    def test_postpublication_interruption_recovers_published_snapshot(self):
        engine = self.engine()
        def hook(phase):
            if phase == "after-publish":
                raise OSError("Interruption après publication")
        engine.test_hook = hook
        with self.assertRaises(OSError):
            engine.backup(self.source, self.drive.copy(), self.config)
        folder = next((self.usb / "RZU_BACKUPS").glob("20*"))
        recovered = self.engine().backup(self.source, self.drive.copy(), self.config, folder.name)
        self.assertEqual(folder, recovered)

    def test_legacy_snapshot_verification_and_restore(self):
        folder = self.usb / "RZU_BACKUPS" / "20200101-120000"
        folder.mkdir(parents=True)
        (folder / "ancien.txt").write_bytes(b"ancien contenu")
        core.atomic_json(folder / "manifest.json", [dict(path="ancien.txt", size=14, sha256=hashlib.sha256(b"ancien contenu").hexdigest())])
        core.atomic_json(folder / "backup.json", dict(id=folder.name, folder=folder.name, state="Disponible", file_count=1, total_bytes=14))
        restored = self.engine().restore(folder, self.restore_to)
        self.assertEqual((restored / "ancien.txt").read_bytes(), b"ancien contenu")

    def test_restore_target_corruption_not_published(self):
        folder = self.backup()
        engine = self.engine()
        def hook(phase):
            if phase == "copied":
                partial = next(self.restore_to.glob(".rzu-restauration-*"))
                next(partial.rglob(".rzu-part-*")).write_bytes(b"corrompu")
        engine.test_hook = hook
        with self.assertRaisesRegex(RuntimeError, "altéré"):
            engine.restore(folder, self.restore_to)
        self.assertFalse(list(self.restore_to.glob("Restauration_*")))

    def test_unknown_backup_folder_is_not_overwritten(self):
        root = self.usb / "RZU_BACKUPS"
        root.mkdir()
        (root / "client.txt").write_text("Important")
        with self.assertRaisesRegex(RuntimeError, "pas une sauvegarde"):
            self.backup()
        self.assertEqual((root / "client.txt").read_text(), "Important")

    def test_multiple_snapshots_preserved_no_automatic_deletion(self):
        first = self.backup()
        self.config["retention_count"] = 1
        second = self.backup()
        self.assertTrue(first.exists() and second.exists())
        self.assertEqual(len(core.Engine.history(first.parent)), 2)

    def test_internal_disks_never_listed_as_usb_keys(self):
        for drive in ("C:\\", "D:\\", "J:\\"):
            with self.assertRaises(RuntimeError):
                win.usb_key(drive)

    def test_malformed_history_entry_does_not_hide_valid_snapshot(self):
        good = self.backup()
        bad = good.parent / "20200101-120000"
        bad.mkdir()
        core.atomic_json(bad / "backup.json", dict(id=bad.name, folder=bad.name, state="Disponible", source_name=[], created_at=42, file_count=1, total_bytes=10))
        self.assertEqual([entry["id"] for entry in core.Engine.history(good.parent)], [good.name])

    def test_readonly_file_preserved_and_restored(self):
        path = self.source / "fichier.txt"
        os.chmod(path, 0o444)
        folder = self.backup()
        restored = self.engine().restore(folder, self.restore_to)
        self.assertEqual((restored / "fichier.txt").read_bytes(), path.read_bytes())
        self.assertFalse((restored / "fichier.txt").stat().st_mode & 0o200)

    def test_readonly_temporary_file_can_resume_after_interruption(self):
        path = self.source / "backup.json"
        os.chmod(path, 0o444)
        engine = self.engine()
        def hook(phase):
            if phase == "" and hasattr(engine, "partial"):
                parts = list((engine.partial / "data").rglob(".rzu-part-*"))
                if any(not part.stat().st_mode & 0o200 for part in parts):
                    raise core.Cancelled("Arrêt après conservation du mode lecture seule")
        engine.test_hook = hook
        with self.assertRaises(core.Cancelled):
            engine.backup(self.source, self.drive.copy(), self.config)
        folder = self.engine().backup(self.source, self.drive.copy(), self.config, self.partial().name[11:])
        self.engine().verify(folder)

    def test_read_lock_blocks_external_writes(self):
        path = self.source / "fichier.txt"
        before = path.read_bytes()
        with win.locked_read(path):
            with self.assertRaises(OSError):
                path.write_bytes(b"Modification interdite")
        self.assertEqual(path.read_bytes(), before)

    def test_root_exclusive_lock_blocks_other_operation(self):
        first = self.engine()
        root, owner = first.root(self.drive.copy(), "RZU_BACKUPS")
        try:
            with self.assertRaisesRegex(RuntimeError, "autre opération"):
                self.backup()
        finally:
            first.root_lock.close()

    def test_disk_io_error_does_not_replace_previous_snapshot(self):
        old = self.backup()
        engine = self.engine()
        def hook(phase):
            if phase == "copy-chunk":
                raise OSError("Erreur CRC simulée")
        engine.test_hook = hook
        with self.assertRaises(OSError):
            engine.backup(self.source, self.drive.copy(), self.config)
        self.engine().verify(old)
        self.assertTrue(all(path.exists() for path in self.source.iterdir()))

    def test_all_empty_folders_preserved(self):
        for path in self.source.iterdir():
            if path.is_file():
                path.unlink()
        (self.source / "vide" / "encore vide").mkdir()
        folder = self.backup()
        restored = self.engine().restore(folder, self.restore_to)
        self.assertTrue((restored / "vide" / "encore vide").is_dir())

    def test_added_empty_folder_is_detected(self):
        folder = self.backup()
        (folder / "data" / "étranger").mkdir()
        with self.assertRaisesRegex(RuntimeError, "Dossier absent ou ajouté"):
            self.engine().verify(folder)

    def test_long_paths_and_large_file(self):
        deep = self.source / ("a" * 80) / ("b" * 80) / ("c" * 80)
        deep.mkdir(parents=True)
        path = deep / "grand.bin"
        with path.open("wb") as stream:
            for _ in range(32):
                stream.write(b"x" * 1024 * 1024)
        folder = self.backup()
        restored = self.engine().restore(folder, self.restore_to)
        self.assertEqual((restored / path.relative_to(self.source)).stat().st_size, 32 * 1024 * 1024)

if __name__ == "__main__":
    unittest.main(verbosity=2)

# Copyright © 2026 RZU Informatique
