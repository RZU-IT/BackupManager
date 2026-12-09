from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import threading
import time
import uuid

import backup_windows as win
import mega_status

MAGIC = "RZU_BACKUP_V2"
ID = re.compile(r"^\d{8}-\d{6}(?:_[0-9a-f]{12})?$")
HEX = re.compile(r"^[0-9a-f]{64}$")

class Cancelled(Exception):
    pass

def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temp.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)

def read_json(path):
    path = Path(path)
    if path.stat().st_size > 256 * 1024 * 1024:
        raise RuntimeError("Métadonnées trop volumineuses.")
    return json.loads(path.read_text(encoding="utf-8-sig"))

def relative(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value:
        raise RuntimeError("Chemin du manifeste invalide.")
    parts = value.split("/")
    if any(p in ("", ".", "..") or p.endswith((".", " ")) or p.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]} for p in parts) or PurePosixPath(value).is_absolute():
        raise RuntimeError("Chemin du manifeste hors sauvegarde.")
    return value

def child(root, value):
    path = Path(root).joinpath(*relative(value).split("/"))
    win.check_path(path)
    return path

def check_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise RuntimeError("Identifiant de sauvegarde invalide.")
    return value

def source_plan(source, checkpoint=None):
    source = win.check_path(source)
    if not source.is_dir():
        raise RuntimeError("Le dossier source est introuvable.")
    files, directories = [], []
    for root, dirs, names in os.walk(source, onerror=lambda error: (_ for _ in ()).throw(error), followlinks=False):
        if checkpoint:
            checkpoint()
        for name in sorted(dirs):
            path = win.check_path(Path(root) / name)
            stat = path.stat()
            directories.append(dict(path=path.relative_to(source).as_posix(), mtime_ns=stat.st_mtime_ns, mode=stat.st_mode))
        for name in sorted(names):
            if checkpoint:
                checkpoint()
            path = win.check_path(Path(root) / name)
            if not path.is_file():
                raise RuntimeError("Élément spécial non pris en charge : " + str(path))
            info = win.streams(path)
            files.append(dict(path=path.relative_to(source).as_posix(), sig=win.fingerprint(path), streams=info))
    return dict(files=sorted(files, key=lambda x: x["path"]), directories=sorted(directories, key=lambda x: x["path"]))

def validate_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("files"), list) or not isinstance(plan.get("directories"), list):
        raise RuntimeError("Plan de reprise invalide.")
    seen = set()
    for entry in plan["files"] + plan["directories"]:
        rel = relative(entry["path"])
        if rel in seen:
            raise RuntimeError("Chemin dupliqué dans le plan.")
        seen.add(rel)

def validate_manifest(value):
    legacy = isinstance(value, list)
    if legacy:
        files = value
        directories = []
    else:
        if not isinstance(value, dict) or value.get("magic") != MAGIC or value.get("version") != 2:
            raise RuntimeError("Format du manifeste non reconnu.")
        files, directories = value.get("files"), value.get("directories")
        if not isinstance(files, list) or not isinstance(directories, list):
            raise RuntimeError("Manifeste incomplet.")
    seen = set()
    for entry in files:
        rel = relative(entry.get("path"))
        if rel in seen:
            raise RuntimeError("Fichier dupliqué dans le manifeste.")
        seen.add(rel)
        if type(entry.get("size")) is not int or entry["size"] < 0 or not isinstance(entry.get("sha256"), str) or not HEX.fullmatch(entry["sha256"]):
            raise RuntimeError("Empreinte ou taille invalide.")
        for name, details in entry.get("extra_streams", {}).items():
            if not re.fullmatch(r":[^:/\\\x00]+:\$DATA", name) or not isinstance(details, dict) or type(details.get("size")) is not int or details["size"] < 0 or not HEX.fullmatch(details.get("sha256", "")):
                raise RuntimeError("Flux NTFS invalide dans le manifeste.")
    dir_seen = set()
    for entry in directories:
        rel = relative(entry.get("path"))
        if rel in seen or rel in dir_seen:
            raise RuntimeError("Dossier dupliqué ou confondu avec un fichier.")
        dir_seen.add(rel)
    return files, directories, legacy

class CompletedStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, body TEXT NOT NULL)")
        self.db.commit()

    def __contains__(self, path):
        return self.db.execute("SELECT 1 FROM files WHERE path=?", (path,)).fetchone() is not None

    def __getitem__(self, path):
        row = self.db.execute("SELECT body FROM files WHERE path=?", (path,)).fetchone()
        if row is None:
            raise KeyError(path)
        return json.loads(row[0])

    def __setitem__(self, path, value):
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (path, json.dumps(value)))
        self.db.commit()

    def values(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT body FROM files ORDER BY path")]

    def close(self):
        self.db.close()

class Engine:
    def __init__(self, data_dir, notify=None, cancel=None, usb_guard=None, mega_query=None):
        self.data_dir = Path(data_dir)
        self.notify = notify or (lambda event: None)
        self.cancel = cancel or threading.Event()
        self.usb_guard = usb_guard or win.usb_key
        self.mega_query = mega_query or mega_status.query
        self.log = logging.getLogger("rzu_backup")
        self.completed = 0
        self.total = 0
        self.started = time.monotonic()
        self.last_check = 0
        self.test_hook = None
        self.journal_path = None
        self.last_mega = time.monotonic()

    def emit(self, phase, path="", amount=0):
        self.completed += amount
        elapsed = time.monotonic() - self.started
        rate = self.completed / max(elapsed, .001)
        eta = max(0, self.total - self.completed) / rate if rate and elapsed >= 3 else None
        self.notify(dict(kind="progress", phase=phase, path=str(path), done=self.completed, total=self.total, rate=rate, eta=eta))

    def event(self, message, level="INFO"):
        self.log.log(getattr(logging, level), message)
        self.notify(dict(kind="log", level=level, message=message))

    def checkpoint(self, phase="", force=False):
        if self.cancel.is_set():
            raise Cancelled("Arrêt demandé ; les fichiers incomplets sont conservés.")
        if hasattr(self, "drive") and (force or time.monotonic() - self.last_check > 2):
            current = self.usb_guard(self.drive["root"])
            if current["identity"] != self.drive["identity"]:
                raise RuntimeError("Le support USB a changé. Arrêt sans suppression des sauvegardes.")
            self.last_check = time.monotonic()
        if self.test_hook:
            self.test_hook(phase)
        if getattr(self, "require_mega", False) and time.monotonic() - self.last_mega > 30:
            self.last_mega = time.monotonic()
            state = self.mega_query(self.mega_source)
            self.notify(dict(kind="mega", **state))
            if state["state"] != "synced":
                raise RuntimeError("État MEGA modifié pendant la sauvegarde : " + state["message"])

    def digest(self, path, phase="Vérification"):
        digest = hashlib.sha256()
        with win.locked_read(path) as stream:
            while True:
                self.checkpoint()
                buffer = stream.read(1024 * 1024)
                if not buffer:
                    break
                digest.update(buffer)
                self.emit(phase, path, len(buffer))
        return digest.hexdigest()

    def verify_file(self, path, entry):
        win.check_path(path)
        with win.locked_read(path):
            expected = {"": dict(size=entry["size"], sha256=entry["sha256"]), **entry.get("extra_streams", {})}
            actual = win.streams(path)
            if set(actual) != set(expected):
                raise RuntimeError("Flux manquant ou ajouté : " + path.name)
            for name, data in expected.items():
                if actual[name] != data["size"] or self.digest(str(path) + name) != data["sha256"]:
                    raise RuntimeError("Contenu altéré ou incomplet : " + path.name)

    def selected_drive(self, drive):
        current = self.usb_guard(drive["root"])
        if current["identity"] != drive["identity"]:
            raise RuntimeError("La clé sélectionnée n’est plus la même.")
        return current

    def check_backup_space(self, plan, completed):
        files = plan["files"]
        sizes = [size for entry in files for size in entry["streams"].values()]
        if self.output_fs == "FAT32" and any(size >= 0xFFFFFFFF for size in sizes):
            raise RuntimeError("Un fichier dépasse la limite de 4 Go de FAT32. Utilisez une clé exFAT ou NTFS.")
        if self.output_fs != "NTFS" and any(len(entry["streams"]) > 1 for entry in files):
            raise RuntimeError("Cette source contient des flux NTFS. Une clé NTFS est nécessaire pour les conserver.")
        needed = sum(size for entry in files if entry["path"] not in completed for size in entry["streams"].values())
        required = needed + 4 * 1024 * 1024
        free = self.selected_drive(self.drive)["free"]
        if free < required:
            mib = 1024 * 1024
            raise RuntimeError(f"Espace insuffisant. Il faut au moins {required / mib:.1f} Mio, "
                               f"et la clé a {free / mib:.1f} Mio libres. Les sauvegardes existantes sont conservées.")
        return sum(sizes)

    def destination_path(self, drive, name):
        if not isinstance(name, str) or relative(name) != name or "/" in name:
            raise RuntimeError("Nom du dossier de sauvegarde invalide.")
        return child(drive["root"], name)

    def root(self, drive, name):
        self.drive = self.selected_drive(drive)
        root = self.destination_path(self.drive, name)
        if not root.exists():
            root.mkdir()
        self.root_lock = win.exclusive_lock(root / ".rzu-active.lock")
        marker = root / ".rzu-owner.json"
        if marker.exists():
            value = read_json(marker)
            if value.get("magic") != MAGIC or not re.fullmatch(r"[0-9a-f]{32}", value.get("owner", "")):
                raise RuntimeError("Le dossier RZU_BACKUPS n’est pas reconnu ; aucun fichier n’est remplacé.")
            return root, value["owner"]
        other = [path for path in root.iterdir() if path.name != ".rzu-active.lock"]
        if other and not (root / "history.json").is_file():
            raise RuntimeError("Ce dossier existe et n’est pas une sauvegarde RZU reconnue. Choisissez un autre nom dans les paramètres.")
        if other:
            history = read_json(root / "history.json")
            if not isinstance(history, list) or any(not ID.fullmatch(str(e.get("folder", ""))) for e in history):
                raise RuntimeError("Ancien catalogue invalide ; il est conservé intact.")
        owner = uuid.uuid4().hex
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(dict(magic=MAGIC, owner=owner), stream)
            stream.flush()
            os.fsync(stream.fileno())
        return root, owner

    def save_job(self, job):
        plan_path = self.journal_path.with_suffix(".plan.json")
        if not plan_path.exists():
            atomic_json(plan_path, job["plan"])
        atomic_json(self.journal_path, {key: value for key, value in job.items() if key not in ("plan", "completed")})

    def copy_file(self, source, target, entry, job=None):
        win.check_path(source)
        win.check_path(target)
        if target.exists():
            raise RuntimeError("Le fichier destination existe déjà ; il est conservé : " + target.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(".rzu-part-" + uuid.uuid4().hex)
        try:
            with win.locked_read(source):
                if entry.get("sig") and win.fingerprint(source) != entry["sig"]:
                    raise RuntimeError("La source a changé depuis l’analyse : " + source.name)
                if job is not None and job.get("part"):
                    old = child(self.partial, job["part"]["path"])
                    if old.exists():
                        if job["part"].get("source") != entry["path"] or win.fingerprint(old)[:2] != job["part"]["sig"][:2] or not old.name.startswith(".rzu-part-"):
                            raise RuntimeError("Temporaire non reconnu, conservé pour inspection.")
                        if not old.stat().st_mode & 0o200:
                            os.chmod(old, old.stat().st_mode | 0o200)
                        old.unlink()
                    job["part"] = None
                    self.save_job(job)
                source_streams = win.streams(source)
                if len(source_streams) > 1 and self.output_fs != "NTFS":
                    raise RuntimeError("Des flux NTFS sont présents ; une destination NTFS est nécessaire : " + source.name)
                result = dict(path=entry["path"], size=source_streams[""], extra_streams={})
                with part.open("xb") as empty:
                    empty.flush()
                    os.fsync(empty.fileno())
                if job is not None:
                    job["part"] = dict(path=part.relative_to(self.partial).as_posix(), sig=win.fingerprint(part), source=entry["path"])
                    self.save_job(job)
                for name, length in source_streams.items():
                    digest = hashlib.sha256()
                    with win.locked_read(str(source) + name) as input_file, open(str(part) + name, "wb" if not name else "xb") as output:
                        while True:
                            self.checkpoint("copy-chunk")
                            buffer = input_file.read(1024 * 1024)
                            if not buffer:
                                break
                            output.write(buffer)
                            digest.update(buffer)
                            self.emit("Copie", source, len(buffer))
                        output.flush()
                        os.fsync(output.fileno())
                    value = dict(size=length, sha256=digest.hexdigest())
                    if name:
                        result["extra_streams"][name] = value
                    else:
                        result["sha256"] = value["sha256"]
                self.checkpoint("copied", force=True)
                self.verify_file(part, result)
                if entry.get("sig") and win.fingerprint(source) != entry["sig"]:
                    raise RuntimeError("Source modifiée pendant la copie : " + source.name)
                shutil.copystat(source, part, follow_symlinks=False)
                self.checkpoint(force=True)
                os.rename(part, target)
                self.event("Copié et vérifié : " + entry["path"])
                return result
        except BaseException:
            self.event("Copie interrompue ; la source et le temporaire sont conservés : " + entry["path"], "WARNING")
            raise

    def backup(self, source, drive, config, resume_id=None):
        try:
            return self._backup(source, drive, config, resume_id)
        finally:
            if hasattr(self, "completed_store"):
                self.completed_store.close()
            if hasattr(self, "root_lock"):
                self.root_lock.close()

    def _backup(self, source, drive, config, resume_id=None):
        source = win.check_path(source)
        if source.anchor.casefold() == Path(drive["root"]).anchor.casefold() and self.usb_guard == win.usb_key:
            raise RuntimeError("La source ne peut pas être sur la clé de destination.")
        name = config.get("backup_folder_name", "RZU_BACKUPS")
        self.drive = self.selected_drive(drive)
        self.output_fs = self.drive["filesystem"]
        root = self.destination_path(self.drive, name)
        if root == source or root.is_relative_to(source) or source.is_relative_to(root):
            raise RuntimeError("Source et sauvegarde ne peuvent pas être imbriquées.")
        require = bool(config.get("require_mega_current", True))
        self.require_mega, self.mega_source = require, source
        mega = self.mega_query(source)
        if require and mega["state"] != "synced":
            raise RuntimeError(mega["message"] + ". Attendez un état à jour ou choisissez explicitement une sauvegarde locale sans contrôle MEGA.")
        if not resume_id:
            self.emit("Vérification de la source et de la clé")
            try:
                plan = source_plan(source, self.checkpoint)
            except OSError as error:
                path = error.filename or source
                reason = error.strerror or str(error)
                raise RuntimeError(f"Lecture de la source impossible : {path} ({reason}). "
                                   "La copie n’a pas commencé.") from error
            validate_plan(plan)
            total_bytes = self.check_backup_space(plan, ())
        self.checkpoint(force=True)
        root, owner = self.root(drive, name)
        if resume_id:
            snapshot_id = check_id(resume_id)
            self.journal_path = self.data_dir / "jobs" / (snapshot_id + ".json")
            job = read_json(self.journal_path)
            if job.get("magic") != MAGIC or job.get("source") != str(source) or job.get("drive_identity") != drive["identity"] or job.get("owner") != owner:
                raise RuntimeError("Le journal ne correspond pas à cette source et à cette clé.")
            job["plan"] = read_json(self.journal_path.with_suffix(".plan.json"))
            validate_plan(job["plan"])
            self.completed_store = CompletedStore(self.journal_path.with_suffix(".sqlite3"))
            job["completed"] = self.completed_store
            self.partial = root / (".incomplet-" + snapshot_id)
            win.check_path(self.partial)
            final = root / snapshot_id
            if final.is_dir() and not self.partial.exists():
                self.verify(final)
                job["state"] = "Terminé"
                self.save_job(job)
                self.event("Instantané publié retrouvé et vérifié après interruption : " + snapshot_id)
                return final
            if source_plan(source, self.checkpoint) != job["plan"]:
                raise RuntimeError("La source a changé depuis l’interruption. Créez un nouvel instantané ; l’incomplet est conservé.")
            total_bytes = self.check_backup_space(job["plan"], job["completed"])
        else:
            snapshot_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:12]
            job = dict(magic=MAGIC, id=snapshot_id, owner=owner, source=str(source), drive_identity=drive["identity"], plan=plan, completed={}, part=None)
            self.partial = root / (".incomplet-" + snapshot_id)
            self.partial.mkdir()
            (self.partial / "data").mkdir()
            (self.partial / "meta").mkdir()
            self.journal_path = self.data_dir / "jobs" / (snapshot_id + ".json")
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            self.completed_store = CompletedStore(self.journal_path.with_suffix(".sqlite3"))
            job["completed"] = self.completed_store
            self.save_job(job)
        self.total = total_bytes * 4
        atomic_json(self.partial / "meta" / "backup.json", dict(magic=MAGIC, version=2, owner=owner, id=snapshot_id, folder=self.partial.name, source_name=source.name, created_at=datetime.now().isoformat(timespec="seconds"), state="Incomplète", file_count=len(job["plan"]["files"]), total_bytes=total_bytes))
        for directory in job["plan"]["directories"]:
            child(self.partial / "data", directory["path"]).mkdir(parents=True, exist_ok=True)
        for entry in job["plan"]["files"]:
            self.checkpoint(force=True)
            src, target = child(source, entry["path"]), child(self.partial / "data", entry["path"])
            if entry["path"] in job["completed"]:
                self.verify_file(target, job["completed"][entry["path"]])
                self.verify_file(src, job["completed"][entry["path"]])
                continue
            if target.exists():
                candidate = dict(path=entry["path"], size=entry["streams"][""], sha256=self.digest(src), extra_streams={name: dict(size=size, sha256=self.digest(str(src) + name)) for name, size in entry["streams"].items() if name})
                self.verify_file(target, candidate)
                copied = candidate
            else:
                copied = self.retry(lambda: self.copy_file(src, target, entry, job))
            job["completed"][entry["path"]] = copied
            job["part"] = None
            self.save_job(job)
        self.emit("Contrôle final de la source")
        if source_plan(source, self.checkpoint) != job["plan"]:
            raise RuntimeError("La source a changé pendant la sauvegarde : l’instantané reste incomplet, les précédents sont conservés.")
        self.emit("Revérification du contenu source")
        for entry in job["completed"].values():
            self.verify_file(child(source, entry["path"]), entry)
        final_mega = self.mega_query(source)
        if require and final_mega["state"] != "synced":
            raise RuntimeError("L’état MEGA a changé pendant la copie : " + final_mega["message"] + ". Reprise possible après synchronisation.")
        manifest = dict(magic=MAGIC, version=2, files=list(job["completed"].values()), directories=job["plan"]["directories"])
        atomic_json(self.partial / "meta" / "manifest.json", manifest)
        self.verify(self.partial, allow_incomplete=True)
        metadata = read_json(self.partial / "meta" / "backup.json")
        metadata.update(state="Disponible", folder=snapshot_id, mega_at_start=mega, mega_at_end=final_mega, local_only=not require)
        atomic_json(self.partial / "meta" / "backup.json", metadata)
        self.checkpoint("before-publish", force=True)
        final = root / snapshot_id
        os.rename(self.partial, final)
        self.checkpoint("after-publish", force=True)
        job["state"] = "Terminé"
        self.save_job(job)
        self.emit("Sauvegarde terminée")
        self.event("Sauvegarde terminée et vérifiée : " + snapshot_id)
        return final

    def retry(self, operation):
        for attempt in range(3):
            try:
                return operation()
            except OSError as error:
                if getattr(error, "winerror", None) not in (32, 33) or attempt == 2:
                    raise
                self.event(f"Fichier occupé : nouvelle tentative {attempt + 2}/3.", "WARNING")
                if self.cancel.wait(attempt + 1):
                    raise Cancelled("Arrêt demandé.")

    def verify(self, folder, allow_incomplete=False):
        folder = win.check_path(folder)
        modern = (folder / "meta" / "manifest.json").is_file()
        metadata = read_json(folder / "meta" / "backup.json" if modern else folder / "backup.json")
        if modern:
            if metadata.get("magic") != MAGIC or metadata.get("version") != 2:
                raise RuntimeError("Identité de l’instantané invalide.")
            snapshot_id = check_id(metadata.get("id"))
            if folder.name not in (snapshot_id, ".incomplet-" + snapshot_id):
                raise RuntimeError("Le nom de l’instantané ne correspond pas à ses métadonnées.")
        if not allow_incomplete and metadata.get("state") not in ("Disponible", "Vérifiée"):
            raise RuntimeError("Cette sauvegarde n’est pas complète.")
        files, directories, legacy = validate_manifest(read_json(folder / "meta" / "manifest.json" if modern else folder / "manifest.json"))
        if metadata.get("file_count") != len(files):
            raise RuntimeError("Le nombre de fichiers ne correspond pas au manifeste.")
        base = folder if legacy else folder / "data"
        actual, actual_dirs = set(), set()
        for root, dirs, names in os.walk(base, onerror=lambda error: (_ for _ in ()).throw(error), followlinks=False):
            for name in dirs:
                directory = win.check_path(Path(root) / name)
                actual_dirs.add(directory.relative_to(base).as_posix())
            for name in names:
                path = win.check_path(Path(root) / name)
                rel = path.relative_to(base).as_posix()
                if legacy and rel in ("manifest.json", "backup.json"):
                    continue
                actual.add(rel)
        expected = {entry["path"] for entry in files}
        if actual != expected:
            raise RuntimeError("Fichier absent ou ajouté hors manifeste : vérification arrêtée.")
        if not legacy and actual_dirs != {entry["path"] for entry in directories}:
            raise RuntimeError("Dossier absent ou ajouté hors manifeste.")
        for directory in directories:
            if not child(base, directory["path"]).is_dir():
                raise RuntimeError("Dossier manquant : " + directory["path"])
        for entry in files:
            self.checkpoint()
            self.verify_file(child(base, entry["path"]), entry)
        self.event(f"Contrôle réussi : {len(files)} fichiers vérifiés.")
        return files, directories, base

    def restore(self, folder, destination):
        destination = win.check_path(destination)
        folder = win.check_path(folder)
        if destination == folder or destination.is_relative_to(folder):
            raise RuntimeError("La restauration ne peut pas se trouver dans l’instantané.")
        self.emit("Vérification avant restauration")
        files, directories, base = self.verify(folder)
        required = sum(e["size"] + sum(v["size"] for v in e.get("extra_streams", {}).values()) for e in files)
        self.output_fs = win.volume_info(destination.anchor)["filesystem"]
        if self.output_fs != "NTFS" and any(e.get("extra_streams") for e in files):
            raise RuntimeError("Une destination NTFS est requise pour restaurer les flux NTFS.")
        if self.output_fs == "FAT32" and any(e["size"] >= 0xFFFFFFFF for e in files):
            raise RuntimeError("La destination FAT32 ne peut contenir ces fichiers.")
        if shutil.disk_usage(destination).free < required + 4 * 1024 * 1024:
            raise RuntimeError("Espace de restauration insuffisant.")
        token = uuid.uuid4().hex
        partial = destination / (".rzu-restauration-" + token)
        partial.mkdir()
        final = destination / ("Restauration_" + datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + token[:8])
        self.total = self.completed + required * 2
        for directory in directories:
            child(partial, directory["path"]).mkdir(parents=True, exist_ok=True)
        for entry in files:
            result = self.retry(lambda: self.copy_file(child(base, entry["path"]), child(partial, entry["path"]), entry))
            if result["sha256"] != entry["sha256"] or result.get("extra_streams", {}) != entry.get("extra_streams", {}):
                raise RuntimeError("La sauvegarde a changé pendant la restauration. La restauration reste incomplète.")
        for directory in reversed(directories):
            if type(directory.get("mtime_ns")) is int:
                os.utime(child(partial, directory["path"]), ns=(directory["mtime_ns"], directory["mtime_ns"]))
        self.checkpoint(force=True)
        os.rename(partial, final)
        self.event("Restauration terminée et revérifiée : " + str(final))
        return final

    @staticmethod
    def history(root):
        root = win.check_path(root)
        if not root.exists():
            return []
        result = []
        for path in root.iterdir():
            if not path.is_dir() or not (ID.fullmatch(path.name) or path.name.startswith(".incomplet-") and ID.fullmatch(path.name[11:])):
                continue
            try:
                win.check_path(path)
                modern = (path / "meta" / "backup.json").is_file()
                entry = read_json(path / "meta" / "backup.json" if modern else path / "backup.json")
                if not isinstance(entry, dict):
                    continue
                check_id(entry.get("id"))
                if entry.get("folder") not in (path.name, entry["id"] if path.name.startswith(".incomplet-") else path.name) or type(entry.get("file_count")) is not int or type(entry.get("total_bytes")) is not int:
                    continue
                if entry["file_count"] < 0 or entry["total_bytes"] < 0 or not all(isinstance(entry.get(key, ""), str) for key in ("created_at", "source_name", "state")):
                    continue
                if path.name.startswith(".incomplet-"):
                    entry.update(folder=path.name, state="Incomplète")
                entry["legacy"] = not modern
                result.append(entry)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                continue
        return sorted(result, key=lambda e: e["id"], reverse=True)

# Copyright © 2026 RZU Informatique
