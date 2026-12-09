import tkinter as tk
from tkinter import ttk
import theme


class BackupLayout:
    def build_ui(self):
        header = ttk.Frame(self, padding=(24, 18, 24, 12))
        header.pack(fill="x")
        ttk.Label(
            header,
            text="Backfold",
            font=("Segoe UI", 27, "bold"),
            foreground=theme.ACCENT,
        ).pack(anchor="w")
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(4, 10))
        self.backup_tab, self.history_tab, self.debug_tab = (
            ttk.Frame(self.tabs, padding=18) for _ in range(3)
        )
        for frame, label in (
            (self.backup_tab, "Sauvegarder"),
            (self.history_tab, "Historique / restaurer"),
            (self.debug_tab, "Diagnostic"),
        ):
            self.tabs.add(frame, text=label)
        self.backup_canvas = tk.Canvas(
            self.backup_tab, bg=theme.BACKGROUND, highlightthickness=0
        )
        self.backup_scroll = ttk.Scrollbar(
            self.backup_tab, orient="vertical", command=self.backup_canvas.yview
        )
        self.backup_scroll.pack(side="right", fill="y")
        self.backup_canvas.pack(side="left", fill="both", expand=True)
        self.backup_canvas.configure(yscrollcommand=self.backup_scroll.set)
        page = ttk.Frame(self.backup_canvas)
        content_id = self.backup_canvas.create_window(0, 0, window=page, anchor="nw")
        page.bind(
            "<Configure>",
            lambda _: self.backup_canvas.configure(
                scrollregion=self.backup_canvas.bbox("all")
            ),
        )
        self.backup_canvas.bind(
            "<Configure>",
            lambda event: self.backup_canvas.itemconfigure(
                content_id, width=event.width
            ),
        )
        self.bind("<MouseWheel>", self.scroll_backup, add="+")
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="Dossier source", font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        entry = ttk.Entry(page, textvariable=self.source)
        entry.grid(row=1, column=0, sticky="ew", pady=(6, 16))
        self.button(page, "Choisir…", self.choose_source).grid(
            row=1, column=1, padx=(12, 0), pady=(6, 16)
        )
        self.controls.append(entry)
        ttk.Label(
            page, text="Synchronisation MEGA", font=("Segoe UI", 11, "bold")
        ).grid(row=2, column=0, sticky="w")
        self.mega_label = ttk.Label(
            page, textvariable=self.mega, foreground=theme.WARNING, wraplength=730
        )
        self.mega_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 8))
        check = ttk.Checkbutton(
            page,
            text="Vérifier la synchronisation MEGA",
            variable=self.require_mega,
        )
        check.grid(row=4, column=0, columnspan=2, sticky="w")
        self.controls.append(check)
        ttk.Label(
            page, text="Clé USB de destination", font=("Segoe UI", 11, "bold")
        ).grid(row=6, column=0, sticky="w")
        self.combo = ttk.Combobox(page, textvariable=self.destination, state="readonly")
        self.combo.grid(row=7, column=0, sticky="ew", pady=(6, 10))
        self.combo.bind(
            "<<ComboboxSelected>>",
            lambda _: (self.refresh_history(), self.update_start()),
        )
        self.controls.append(self.combo)
        self.button(page, "Actualiser", self.refresh_monitor).grid(
            row=7, column=1, padx=(12, 0), pady=(6, 10)
        )
        self.bar = ttk.Progressbar(page, maximum=100)
        self.bar.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        ttk.Label(page, textvariable=self.status, wraplength=780).grid(
            row=10, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(page, textvariable=self.progress_text, foreground=theme.MUTED).grid(
            row=11, column=0, columnspan=2, sticky="w", pady=(8, 12)
        )
        actions = ttk.Frame(page)
        actions.grid(row=12, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.start_button = self.button(
            actions, "Créer la sauvegarde", self.start_backup
        )
        self.start_button.configure(style="Accent.TButton")
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            actions,
            text="Arrêter proprement",
            command=self.cancel_operation,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=10)
        self.button(actions, "Paramètres", self.settings).pack(side="left")
        self.show_details = tk.BooleanVar()
        ttk.Checkbutton(
            page,
            text="Fichier en cours",
            variable=self.show_details,
            command=self.toggle_details,
        ).grid(row=13, column=0, sticky="w", pady=(14, 4))
        self.file_label = ttk.Label(
            page, text="", foreground=theme.ACCENT, wraplength=780
        )
        self.file_label.grid(row=14, column=0, columnspan=2, sticky="w")
        self.file_label.grid_remove()
        hist = self.history_tab
        hist.rowconfigure(0, weight=1)
        hist.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            hist,
            columns=("date", "source", "files", "size", "state"),
            show="headings",
            selectmode="browse",
        )
        for key, label, width in (
            ("date", "Date", 165),
            ("source", "Dossier", 200),
            ("files", "Fichiers", 75),
            ("size", "Taille", 95),
            ("state", "État", 145),
        ):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=60)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(hist, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        buttons = ttk.Frame(hist)
        buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=12)
        for label, action in (
            ("Actualiser", self.refresh_history),
            ("Vérifier", self.verify_selected),
            ("Restaurer vers…", self.restore_selected),
            ("Reprendre l’incomplète", self.resume_selected),
        ):
            self.button(buttons, label, action).pack(side="left", padx=(0, 8))
        self.debug = tk.Text(
            self.debug_tab,
            bg=theme.PANEL,
            fg=theme.TEXT,
            insertbackground="white",
            relief="flat",
            font=("Consolas", 10),
            wrap="word",
            state="disabled",
        )
        self.debug.pack(fill="both", expand=True)
        debug_actions = ttk.Frame(self.debug_tab)
        debug_actions.pack(fill="x", pady=(10, 0))
        ttk.Button(
            debug_actions, text="Ouvrir les journaux", command=self.open_logs
        ).pack(side="left")
        ttk.Button(debug_actions, text="Ouvrir MEGA", command=self.open_mega).pack(
            side="left", padx=10
        )
        footer = ttk.Frame(self, padding=(22, 2, 22, 12))
        footer.pack(fill="x")
        ttk.Label(
            footer,
            text="Backfold " + theme.VERSION + " · RZU Informatique",
            foreground=theme.MUTED,
        ).pack(side="left")


    def button(self, parent, label, command):
        widget = ttk.Button(parent, text=label, command=command)
        self.controls.append(widget)
        return widget
