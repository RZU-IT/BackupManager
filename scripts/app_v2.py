import ctypes
import theme
from backup_layout import BackupLayout
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import backup_core as core
import backup_windows as win
import mega_status

APP_NAME = "Backfold"
USER_DATA_DIR = (
    Path(os.getenv("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    / "RZU"
    / "BackupManager"
)
CONFIG_FILE = USER_DATA_DIR / "config.json"
ICON = Path(getattr(sys, "_MEIPASS", Path(__file__).parent / "images")) / "app_icon.ico"
DEFAULT_CONFIG = dict(
    source_path=str(Path.home() / "Documents"),
    backup_folder_name="RZU_BACKUPS",
    retention_count=10,
    require_mega_current=True,
)


def config_load():
    config = DEFAULT_CONFIG.copy()
    try:
        saved = core.read_json(CONFIG_FILE)
        if isinstance(saved, dict):
            config.update(
                {key: value for key, value in saved.items() if key in DEFAULT_CONFIG}
            )
    except (OSError, ValueError, RuntimeError):
        pass
    return config


def size(value):
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if value < 1024 or unit == "To":
            return f"{value:.1f} {unit}"
        value /= 1024


class BackupApp(BackupLayout, tk.Tk):
    def __init__(self, monitor=True):
        super().__init__()
        self.title(APP_NAME + " · " + theme.VERSION)
        self.geometry("1030x790")
        self.minsize(850, 700)
        self.configure(bg=theme.BACKGROUND)
        if ICON.exists():
            self.iconbitmap(str(ICON))
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=theme.BACKGROUND)
        style.configure(
            "TLabel",
            background=theme.BACKGROUND,
            foreground=theme.TEXT,
            font=("Segoe UI", 10),
        )
        style.configure("TNotebook", background=theme.BACKGROUND, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=theme.RAISED,
            foreground=theme.TEXT,
            padding=(16, 9),
            font=("Segoe UI", 10),
        )
        style.map("TNotebook.Tab", background=[("selected", theme.BORDER)])
        style.configure(
            "TButton",
            background=theme.RAISED,
            foreground="#ffffff",
            padding=(12, 8),
            font=("Segoe UI", 10),
        )
        style.map(
            "TButton",
            background=[("active", theme.BORDER), ("disabled", theme.PANEL)],
            foreground=[("disabled", theme.MUTED)],
        )
        style.configure(
            "TCheckbutton",
            background=theme.BACKGROUND,
            foreground=theme.TEXT,
            font=("Segoe UI", 10),
            padding=5,
        )
        style.map("TCheckbutton", background=[("active", theme.BACKGROUND)])
        style.configure(
            "TEntry",
            fieldbackground=theme.PANEL,
            foreground=theme.TEXT,
            insertcolor="white",
            padding=7,
        )
        style.configure(
            "TCombobox",
            fieldbackground=theme.PANEL,
            background=theme.PANEL,
            foreground=theme.TEXT,
            padding=7,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", theme.PANEL)],
            foreground=[("readonly", theme.TEXT)],
        )
        style.configure(
            "Treeview",
            background=theme.PANEL,
            fieldbackground=theme.PANEL,
            foreground=theme.TEXT,
            rowheight=29,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Treeview.Heading", background=theme.RAISED, foreground="white", padding=7
        )
        for component in (
            "TButton",
            "TEntry",
            "TCombobox",
            "TNotebook",
            "TNotebook.Tab",
            "Treeview",
        ):
            style.configure(
                component,
                bordercolor=theme.BORDER,
                lightcolor=theme.BORDER,
                darkcolor=theme.BORDER,
                borderwidth=0,
                relief="flat",
            )
        style.configure(
            "Accent.TButton",
            background=theme.ACCENT,
            foreground=theme.BACKGROUND,
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", theme.RAISED), ("active", theme.ACCENT)],
            foreground=[("disabled", theme.MUTED), ("active", theme.BACKGROUND)],
        )
        style.configure(
            "Horizontal.TProgressbar",
            background="#45bed7",
            troughcolor="#1a2b39",
            borderwidth=0,
        )
        self.config_data = config_load()
        self.source = tk.StringVar(value=self.config_data["source_path"])
        self.destination = tk.StringVar()
        self.require_mega = tk.BooleanVar(
            value=bool(self.config_data["require_mega_current"])
        )
        self.status = tk.StringVar(value="Prêt · aucune clé USB sélectionnée")
        self.operation_result = None
        self.mega = tk.StringVar(value="MEGA · contrôle en attente")
        self.mega_state = "unknown"
        self.progress_text = tk.StringVar(value="Débit —    Temps restant —")
        self.events = queue.Queue(maxsize=3000)
        self.latest_progress = None
        self.drives = []
        self.snapshots = {}
        self.controls = []
        self.running = False
        self.monitoring = False
        self.stop_event = threading.Event()
        self.close_after = False
        self.monitor_enabled = monitor
        self.log_file = None
        self.build_ui()
        self.after(0, lambda: theme.style_window(self))
        self.source.trace_add("write", self.source_changed)
        self.require_mega.trace_add("write", lambda *_: self.update_start())
        self.update_start()
        self.update_idletasks()
        self.power = win.PowerGuard(self.winfo_id())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(100, self.drain)
        if monitor:
            self.after(200, self.refresh_monitor)



    def choose_source(self):
        value = filedialog.askdirectory(
            title="Dossier source",
            initialdir=self.source.get()
            if Path(self.source.get()).is_dir()
            else str(Path.home()),
        )
        if value:
            self.source.set(value)
            self.mega.set("MEGA · contrôle en attente")
            self.refresh_monitor()

    def source_changed(self, *_):
        self.operation_result = None
        self.mega_state = "unknown"
        self.mega.set("MEGA · contrôle en attente pour ce dossier")
        self.mega_label.configure(foreground=theme.WARNING)
        self.last_monitor = 0
        self.update_start()

    def update_start(self):
        ready = (
            not self.running
            and self.selected_drive() is not None
            and bool(self.source.get().strip())
            and (not self.require_mega.get() or self.mega_state == "synced")
        )
        self.start_button.configure(state="normal" if ready else "disabled")
        if not self.running and self.operation_result is None:
            if not self.source.get().strip():
                self.status.set("Choisissez un dossier source.")
            elif self.selected_drive() is None:
                self.status.set("Choisissez une clé USB de destination.")
            elif self.require_mega.get() and self.mega_state != "synced":
                self.status.set("En attente de validation MEGA.")
            else:
                self.status.set("Prêt à créer une sauvegarde vérifiée.")

    def selected_drive(self):
        index = self.combo.current()
        return self.drives[index].copy() if 0 <= index < len(self.drives) else None

    def notify(self, event):
        if event["kind"] == "progress":
            self.latest_progress = event
        else:
            if event["kind"] != "log":
                self.events.put(event)
            else:
                try:
                    self.events.put_nowait(event)
                except queue.Full:
                    pass

    def refresh_monitor(self):
        if self.monitoring or self.close_after:
            return
        self.monitoring = True
        source = self.source.get()

        def worker():
            try:
                self.notify(
                    dict(
                        kind="monitor",
                        drives=win.list_usb_keys(),
                        mega=mega_status.query(source),
                        source=source,
                    )
                )
            except Exception as error:
                self.notify(
                    dict(
                        kind="monitor",
                        drives=[],
                        mega=dict(
                            state="unavailable",
                            message="Contrôle MEGA indisponible",
                            checked_at=time.time(),
                        ),
                        source=source,
                    )
                )
                self.notify(dict(kind="log", level="WARNING", message=str(error)))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_history(self):
        if self.running:
            return
        drive = self.selected_drive()
        self.tree.delete(*self.tree.get_children())
        self.snapshots = {}
        if not drive:
            return
        folder_name = self.config_data.get("backup_folder_name", "RZU_BACKUPS")

        def worker():
            try:
                win.usb_key(drive["root"])
                root = core.child(drive["root"], folder_name)
                entries = core.Engine.history(root)
                self.notify(
                    dict(kind="history", entries=entries, identity=drive["identity"])
                )
            except Exception as error:
                self.notify(
                    dict(
                        kind="log",
                        level="WARNING",
                        message="Historique non accessible : " + str(error),
                    )
                )

        threading.Thread(target=worker, daemon=True).start()

    def selected_snapshot(self):
        drive, selection = self.selected_drive(), self.tree.selection()
        if not drive or not selection or selection[0] not in self.snapshots:
            messagebox.showwarning(
                APP_NAME, "Sélectionnez une sauvegarde dans l’historique."
            )
            return None
        entry = self.snapshots[selection[0]]
        root = core.child(
            drive["root"], self.config_data.get("backup_folder_name", "RZU_BACKUPS")
        )
        folder = core.child(root, entry["folder"])
        return drive, entry, folder

    def start_backup(self):
        drive = self.selected_drive()
        if not drive or not Path(self.source.get()).is_dir():
            messagebox.showwarning(
                APP_NAME, "Choisissez un dossier source existant et une clé USB."
            )
            return
        source = str(Path(self.source.get()).absolute())
        config = self.config_data.copy()
        config.update(source_path=source, require_mega_current=self.require_mega.get())
        if not messagebox.askyesno(
            APP_NAME,
            f"Créer un nouvel instantané sur {drive['label']} ({drive['root']}) ?\n\nSource : {source}\n\nLes anciennes sauvegardes et les autres fichiers de la clé seront conservés.",
        ):
            return
        self.config_data = config
        try:
            core.atomic_json(CONFIG_FILE, config)
        except OSError as error:
            messagebox.showerror(
                APP_NAME, "Configuration non enregistrée : " + str(error)
            )
            return
        self.begin(lambda engine: engine.backup(source, drive, config), drive)

    def verify_selected(self):
        selected = self.selected_snapshot()
        if selected:
            drive, entry, folder = selected
            self.begin(
                lambda engine: (engine.verify(folder), "Sauvegarde vérifiée")[1], drive
            )

    def restore_selected(self):
        selected = self.selected_snapshot()
        if not selected:
            return
        drive, entry, folder = selected
        if entry.get("state") == "Incomplète":
            messagebox.showwarning(
                APP_NAME, "Reprenez d’abord cette sauvegarde incomplète."
            )
            return
        destination = filedialog.askdirectory(
            title="Dossier de restauration — un nouveau sous-dossier sera créé"
        )
        if destination and messagebox.askyesno(
            APP_NAME,
            f"Restaurer dans un nouveau sous-dossier de :\n{destination}\n\nAucun fichier existant ne sera remplacé.",
        ):
            self.begin(lambda engine: engine.restore(folder, destination), drive)

    def resume_selected(self):
        selected = self.selected_snapshot()
        if not selected:
            return
        drive, entry, folder = selected
        if entry.get("state") != "Incomplète":
            messagebox.showinfo(APP_NAME, "Cette sauvegarde n’est pas incomplète.")
            return
        try:
            job = core.read_json(
                USER_DATA_DIR / "jobs" / (core.check_id(entry["id"]) + ".json")
            )
            source = job["source"]
        except (OSError, ValueError, RuntimeError, KeyError):
            messagebox.showwarning(
                APP_NAME,
                "Journal local de reprise introuvable. Conservez l’incomplète et créez un nouvel instantané.",
            )
            return
        config = self.config_data.copy()
        config["require_mega_current"] = self.require_mega.get()
        if messagebox.askyesno(
            APP_NAME,
            f"Reprendre avec cette source ?\n{source}\n\nLes fichiers déjà copiés seront revérifiés.",
        ):
            self.begin(
                lambda engine: engine.backup(source, drive, config, entry["id"]), drive
            )

    def begin(self, operation, drive):
        if self.running:
            return
        logs = USER_DATA_DIR / "logs"
        try:
            logs.mkdir(parents=True, exist_ok=True)
            import uuid

            self.log_file = logs / (
                "backup_"
                + time.strftime("%Y%m%d-%H%M%S")
                + "_"
                + uuid.uuid4().hex[:8]
                + ".log"
            )
            handler = RotatingFileHandler(
                self.log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
        except OSError as error:
            messagebox.showerror(APP_NAME, "Journal non accessible : " + str(error))
            return
        self.running = True
        self.operation_result = None
        self.stop_event = threading.Event()
        self.latest_progress = None
        self.bar["value"] = 0
        self.bar.configure(mode="indeterminate")
        self.bar.start(15)
        self.status.set("Préparation et contrôles…")
        for control in self.controls:
            control.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.power.set(True)
        logger = logging.getLogger("rzu_backup")
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        def worker():
            engine = core.Engine(USER_DATA_DIR, self.notify, self.stop_event)
            engine.drive = drive
            try:
                current = win.usb_key(drive["root"])
                if current["identity"] != drive["identity"]:
                    raise RuntimeError("La clé sélectionnée a changé.")
                result = operation(engine)
                self.notify(dict(kind="finished", success=True, text=str(result)))
            except core.Cancelled as error:
                engine.event(str(error), "WARNING")
                self.notify(
                    dict(
                        kind="finished", success=False, cancelled=True, text=str(error)
                    )
                )
            except Exception as error:
                logger.exception("Opération arrêtée sans suppression des sources")
                self.notify(dict(kind="finished", success=False, text=str(error)))

        threading.Thread(target=worker, daemon=False).start()

    def cancel_operation(self):
        if self.running and messagebox.askyesno(
            APP_NAME,
            "Arrêter proprement ?\n\nLa source et les anciens instantanés restent intacts. Les fichiers incomplets sont conservés pour reprise de sauvegarde ou diagnostic.",
        ):
            self.stop_event.set()
            self.status.set("Arrêt propre en cours…")
            self.stop_button.configure(state="disabled")

    def drain(self):
        for _ in range(200):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            kind = event["kind"]
            if kind == "monitor":
                self.monitoring = False
                if event["source"] == self.source.get():
                    self.apply_mega(event["mega"])
                if not self.running:
                    old = self.selected_drive()
                    old_id = old["identity"] if old else None
                    self.drives = event["drives"]
                    self.combo["values"] = [item["display"] for item in self.drives]
                    index = next(
                        (
                            i
                            for i, item in enumerate(self.drives)
                            if item["identity"] == old_id
                        ),
                        0,
                    )
                    if self.drives:
                        self.combo.current(index)
                    else:
                        self.destination.set("")
                    self.refresh_history()
                    self.update_start()
            elif kind == "mega":
                self.apply_mega(event)
            elif kind == "history" and not self.running:
                drive = self.selected_drive()
                if drive and drive["identity"] == event["identity"]:
                    self.tree.delete(*self.tree.get_children())
                    self.snapshots = {item["id"]: item for item in event["entries"]}
                    for item in event["entries"]:
                        self.tree.insert(
                            "",
                            "end",
                            iid=item["id"],
                            values=(
                                item.get("created_at", "").replace("T", " "),
                                item.get("source_name", ""),
                                item["file_count"],
                                size(item["total_bytes"]),
                                item.get("state", "Inconnue"),
                            ),
                        )
            elif kind == "log":
                self.debug.configure(state="normal")
                self.debug.insert(
                    "end",
                    time.strftime("%H:%M:%S")
                    + " ["
                    + event["level"]
                    + "] "
                    + event["message"]
                    + "\n",
                )
                if int(self.debug.index("end-1c").split(".")[0]) > 1200:
                    self.debug.delete("1.0", "201.0")
                self.debug.see("end")
                self.debug.configure(state="disabled")
            elif kind == "finished":
                self.running = False
                self.operation_result = event["success"]
                self.power.set(False)
                self.bar.stop()
                self.bar.configure(mode="determinate")
                self.bar["value"] = 100 if event["success"] else 0
                self.latest_progress = None
                self.progress_text.set(
                    "Terminé"
                    if event["success"]
                    else "Arrêté · sources et anciens instantanés conservés"
                )
                self.status.set(
                    "Opération terminée et vérifiée"
                    if event["success"]
                    else "Arrêt propre"
                    if event.get("cancelled")
                    else "Opération à vérifier"
                )
                for control in self.controls:
                    control.configure(
                        state="readonly" if control is self.combo else "normal"
                    )
                self.stop_button.configure(state="disabled")
                self.update_start()
                self.refresh_history()
                if self.close_after:
                    self.finish_close()
                    return
                if not event.get("cancelled"):
                    (messagebox.showinfo if event["success"] else messagebox.showerror)(
                        APP_NAME,
                        event["text"]
                        + (
                            ""
                            if event["success"]
                            else "\n\nLa source n’a pas été supprimée. Consultez Diagnostic pour les détails."
                        ),
                    )
        progress = self.latest_progress
        if progress and self.running:
            self.status.set(progress["phase"])
            self.file_label.configure(text=progress["path"])
            if progress["total"]:
                self.bar.stop()
                self.bar.configure(mode="determinate")
                self.bar["value"] = min(99, progress["done"] / progress["total"] * 100)
            eta = progress["eta"]
            remaining = (
                "Calcul en cours…"
                if eta is None
                else f"≈ {int(eta / 60) + 1} min"
                if eta >= 60
                else f"≈ {int(eta) + 1} s"
            )
            self.progress_text.set(
                f"{size(progress['done'])} traités · {progress['rate'] / 1048576:.1f} Mo/s · {remaining}"
            )
        if (
            self.monitor_enabled
            and not self.monitoring
            and time.time() - getattr(self, "last_monitor", 0) > 10
        ):
            self.last_monitor = time.time()
            self.refresh_monitor()
        self.after(100, self.drain)

    def apply_mega(self, data):
        self.mega_state = data["state"]
        self.mega.set(
            "● "
            + data["message"]
            + " · "
            + time.strftime("%H:%M:%S", time.localtime(data["checked_at"]))
        )
        self.mega_label.configure(
            foreground="#75d5ab" if data["state"] == "synced" else theme.WARNING
        )
        self.update_start()

    def toggle_details(self):
        self.file_label.grid() if self.show_details.get() else self.file_label.grid_remove()

    def scroll_backup(self, event):
        if (
            self.tabs.index("current") == 0
            and self.backup_canvas.winfo_rootx()
            <= event.x_root
            <= self.backup_canvas.winfo_rootx() + self.backup_canvas.winfo_width()
            and self.backup_canvas.winfo_rooty()
            <= event.y_root
            <= self.backup_canvas.winfo_rooty() + self.backup_canvas.winfo_height()
        ):
            self.backup_canvas.yview_scroll(int(-event.delta / 120), "units")

    def settings(self):
        dialog = tk.Toplevel(self)
        dialog.title("Paramètres")
        dialog.geometry("570x235")
        dialog.configure(bg=theme.BACKGROUND)
        dialog.transient(self)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=20)
        frame.pack(fill="both", expand=True)
        folder = tk.StringVar(
            value=self.config_data.get("backup_folder_name", "RZU_BACKUPS")
        )
        ttk.Label(frame, text="Nom du dossier sur la clé USB").pack(anchor="w")
        ttk.Entry(frame, textvariable=folder).pack(fill="x", pady=8)

        def save():
            try:
                name = core.relative(folder.get())
                if "/" in name:
                    raise RuntimeError("Un seul nom de dossier est attendu.")
                self.config_data.update(
                    backup_folder_name=name,
                    source_path=self.source.get(),
                    require_mega_current=self.require_mega.get(),
                )
                core.atomic_json(CONFIG_FILE, self.config_data)
                dialog.destroy()
                self.refresh_history()
            except Exception as error:
                messagebox.showerror(APP_NAME, str(error))

        ttk.Button(frame, text="Enregistrer", command=save).pack(anchor="e")

    def open_logs(self):
        path = USER_DATA_DIR / "logs"
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def open_mega(self):
        for path in (
            Path(os.getenv("LOCALAPPDATA", "")) / "MEGAsync" / "MEGAsync.exe",
            Path(os.getenv("ProgramFiles", "")) / "MEGA" / "MEGAsync.exe",
        ):
            if path.is_file():
                subprocess.Popen([str(path)])
                return
        messagebox.showinfo(
            APP_NAME, "MEGA Desktop n’est pas trouvé dans ses emplacements habituels."
        )

    def close(self):
        if self.running:
            if messagebox.askyesno(
                APP_NAME,
                "Une opération est en cours. L’arrêter proprement puis fermer ?",
            ):
                self.close_after = True
                self.stop_event.set()
                self.status.set("Arrêt propre avant fermeture…")
            return
        self.finish_close()

    def finish_close(self):
        for callback in self.tk.call("after", "info"):
            self.after_cancel(callback)
        logger = logging.getLogger("rzu_backup")
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        self.power.close()
        self.destroy()

    def report_callback_exception(self, kind, error, trace):
        import traceback

        text = "".join(traceback.format_exception(kind, error, trace))
        logs = USER_DATA_DIR / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / "interface-errors.log").open("a", encoding="utf-8") as stream:
            stream.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + text + "\n")
        self.notify(
            dict(
                kind="log", level="ERROR", message="Erreur d’interface : " + str(error)
            )
        )
        messagebox.showerror(
            APP_NAME, "Une erreur d’interface a été enregistrée :\n" + str(error)
        )


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        import io
        import unittest
        import test_backup_v2

        records = []

        class Result(unittest.TextTestResult):
            def addSuccess(self, test):
                super().addSuccess(test)
                records.append(dict(test=test.id(), passed=True))

            def addError(self, test, error):
                super().addError(test, error)
                records.append(
                    dict(
                        test=test.id(),
                        passed=False,
                        detail=self._exc_info_to_string(error, test),
                    )
                )

            def addFailure(self, test, error):
                super().addFailure(test, error)
                records.append(
                    dict(
                        test=test.id(),
                        passed=False,
                        detail=self._exc_info_to_string(error, test),
                    )
                )

        output = Path(sys.argv[2])
        output.mkdir(parents=True, exist_ok=True)
        text = io.StringIO()
        result = unittest.TextTestRunner(
            stream=text, verbosity=2, resultclass=Result
        ).run(unittest.defaultTestLoader.loadTestsFromModule(test_backup_v2))
        core.atomic_json(
            output / "tests.json",
            dict(
                tests=result.testsRun, success=result.wasSuccessful(), records=records
            ),
        )
        (output / "tests.txt").write_text(text.getvalue(), encoding="utf-8")
        raise SystemExit(0 if result.wasSuccessful() else 1)
    if len(sys.argv) == 3 and sys.argv[1] == "--mega-probe":
        try:
            data = mega_status.probe(sys.argv[2])
        except Exception:
            data = dict(
                state="unavailable",
                message="MEGA : état indisponible",
                checked_at=time.time(),
            )
        if sys.stdout is not None:
            print(json.dumps(data))
        else:
            from ctypes import wintypes as w

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetStdHandle.argtypes = [w.DWORD]
            kernel.GetStdHandle.restype = w.HANDLE
            kernel.WriteFile.argtypes = [
                w.HANDLE,
                ctypes.c_void_p,
                w.DWORD,
                ctypes.POINTER(w.DWORD),
                ctypes.c_void_p,
            ]
            output = (json.dumps(data) + "\n").encode("utf-8")
            written = w.DWORD()
            kernel.WriteFile(
                kernel.GetStdHandle(0xFFFFFFF5),
                output,
                len(output),
                ctypes.byref(written),
                None,
            )
        return
    app = BackupApp()
    if len(sys.argv) == 3 and sys.argv[1] == "--ui-test":
        report_path = Path(sys.argv[2])

        def report():
            app.update_idletasks()
            mapped = [widget for widget in app.controls if widget.winfo_ismapped()]
            data = dict(
                version="2.0",
                require_mega_default=app.require_mega.get(),
                usb_destinations=len(app.drives),
                mega_display=app.mega.get(),
                width=app.winfo_width(),
                height=app.winfo_height(),
                controls_fit=all(
                    widget.winfo_rooty() + widget.winfo_height()
                    <= app.winfo_rooty() + app.winfo_height()
                    for widget in mapped
                ),
                power_handler=bool(app.power.previous),
                start_disabled_without_usb=str(app.start_button.cget("state"))
                == "disabled"
                if not app.drives
                else None,
            )
            app.geometry("850x700")
            app.update_idletasks()
            app.backup_canvas.yview_moveto(1)
            app.update_idletasks()
            data["small_window_scroll"] = app.backup_canvas.yview()[1] >= 0.99
            app.geometry("1030x790")
            app.backup_canvas.yview_moveto(0)
            core.atomic_json(report_path, data)

        app.after(4000, report)
        app.after(25000, app.close)
    app.mainloop()
    if len(sys.argv) == 3 and sys.argv[1] == "--ui-test" and Path(sys.argv[2]).exists():
        proof = core.read_json(sys.argv[2])
        proof["closed_cleanly"] = True
        core.atomic_json(sys.argv[2], proof)


# Copyright © 2026 RZU Informatique
