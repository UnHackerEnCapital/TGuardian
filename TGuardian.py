# TGuardian.py — Ciberpatrullaje & Cibervigilancia en Telegram (con banner/ícono)
# Requiere: python-telegram-bot==20.7, tkinter (sistema), pillow (para escalar banner)
#   pip install python-telegram-bot==20.7 pillow

import os
import sys
import re
import sqlite3
import asyncio
import threading
import queue
from datetime import datetime, timezone
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# Pillow para redimensionar el banner (logo.png)
try:
    from PIL import Image, ImageTk
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes

DB_PATH = "tg_guard.sqlite"

# =========================
# Rutas de icono y logo (compatibles con PyInstaller)
# =========================
if getattr(sys, "frozen", False):
    RUTA_ICONO = os.path.join(sys._MEIPASS, "icono.png")
    RUTA_LOGO  = os.path.join(sys._MEIPASS, "logo.png")
else:
    BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
    RUTA_ICONO = os.path.join(BASE_DIR, "icono.png")
    RUTA_LOGO  = os.path.join(BASE_DIR, "logo.png")

# -------------------- DB helpers --------------------
CREATE_MESSAGES_SQL = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER,
  chat_title TEXT,
  msg_id INTEGER,
  from_id INTEGER,
  from_name TEXT,
  date_utc TEXT,
  text TEXT
);
"""

CREATE_ALERTS_SQL = """
CREATE TABLE IF NOT EXISTS alerts (
  term TEXT PRIMARY KEY,
  created_utc TEXT NOT NULL,
  hits INTEGER NOT NULL DEFAULT 0
);
"""

def db_init():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(CREATE_MESSAGES_SQL)
    cur.execute(CREATE_ALERTS_SQL)

    def ensure_cols(table, needed):
        cur.execute(f"PRAGMA table_info({table});")
        have = {row[1] for row in cur.fetchall()}
        for col, typ in needed.items():
            if col not in have:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ};")

    ensure_cols("messages", {
        "chat_id":"INTEGER", "chat_title":"TEXT", "msg_id":"INTEGER",
        "from_id":"INTEGER", "from_name":"TEXT", "date_utc":"TEXT", "text":"TEXT"
    })
    ensure_cols("alerts", {"term":"TEXT", "created_utc":"TEXT", "hits":"INTEGER"})
    con.commit()
    con.close()

def db_insert_message(row):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("""
      INSERT INTO messages(chat_id, chat_title, msg_id, from_id, from_name, date_utc, text)
      VALUES(?,?,?,?,?,?,?)
    """, row)
    con.commit()
    con.close()

def db_query_messages(terms=None, since_iso=None):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    base = "SELECT date_utc, chat_title, from_name, from_id, msg_id, text FROM messages"
    where, params = [], []
    if since_iso:
        where.append("date_utc >= ?")
        params.append(since_iso)
    if terms:
        ors = []
        for t in terms:
            ors.append("LOWER(text) LIKE ?")
            params.append(f"%{t}%")
        where.append("(" + " OR ".join(ors) + ")")
    if where:
        base += " WHERE " + " AND ".join(where)
    base += " ORDER BY id"
    cur.execute(base, params)
    rows = cur.fetchall()
    con.close()
    return rows

def db_export_csv(path_csv, current_rows):
    import csv
    with open(path_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date_utc","chat_title","from_name","from_id","msg_id","text"])
        w.writerows(current_rows)

def db_alert_add(term, created_iso):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("INSERT OR IGNORE INTO alerts(term, created_utc, hits) VALUES(?,?,0)", (term, created_iso))
    con.commit()
    con.close()

def db_alert_remove(term):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("DELETE FROM alerts WHERE term = ?", (term,))
    con.commit()
    con.close()

def db_alert_list():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("SELECT term, created_utc, hits FROM alerts ORDER BY term")
    rows = cur.fetchall()
    con.close()
    return rows

def db_alert_inc(term):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("UPDATE alerts SET hits = hits + 1 WHERE term = ?", (term,))
    con.commit()
    con.close()

# -------------------- Telegram runner (async en thread) --------------------
GUI_QUEUE = queue.Queue()
BOT_STOP_EVT = threading.Event()

class KeywordsRef:
    def __init__(self):
        self._lock = threading.Lock()
        self._kw = []

    def set_from_text(self, text):
        terms = [p.strip().lower() for p in text.split(",") if p.strip()]
        with self._lock:
            self._kw = terms

    def current(self):
        with self._lock:
            return list(self._kw)

class AlertsRef:
    def __init__(self):
        self._lock = threading.Lock()
        self._alerts = {}  # term -> created_utc

    def load_from_db(self):
        rows = db_alert_list()
        with self._lock:
            self._alerts = {term: created for term, created, hits in rows}

    def add(self, term, created_iso):
        with self._lock:
            self._alerts[term] = created_iso
        db_alert_add(term, created_iso)

    def remove(self, term):
        with self._lock:
            self._alerts.pop(term, None)
        db_alert_remove(term)

    def items(self):
        with self._lock:
            return list(self._alerts.items())

    def get_created(self, term):
        with self._lock:
            return self._alerts.get(term)

async def tg_on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE, alerts_ref: AlertsRef):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    text = (msg.text or msg.caption or "") or ""
    tlower = text.lower()
    from_id = msg.from_user.id if msg.from_user else None
    from_name = (msg.from_user.full_name if msg.from_user else "")[:200]
    chat_title = (chat.title or chat.username or "") if chat else ""
    date_iso = datetime.now(tz=timezone.utc).isoformat()

    db_insert_message((chat.id, chat_title, msg.message_id, from_id, from_name, date_iso, text[:4000]))

    hits = []
    for term, created in alerts_ref.items():
        if term in tlower and date_iso >= created:
            hits.append(term)
            db_alert_inc(term)

    GUI_QUEUE.put({
        "type": "message",
        "row": (date_iso, chat_title, from_name, from_id, msg.message_id, text),
        "hits": hits
    })

async def tg_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    GUI_QUEUE.put({"type": "error", "error": repr(context.error)})

async def tg_bot_runner(bot_token: str, alerts_ref: AlertsRef):
    app = Application.builder().token(bot_token).build()
    app.add_error_handler(tg_error)

    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await tg_on_message(update, ctx, alerts_ref)

    app.add_handler(MessageHandler(filters.ALL, handler))

    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=["message","channel_post"])

    try:
        while not BOT_STOP_EVT.is_set():
            await asyncio.sleep(0.3)
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()

def start_bot_in_thread(bot_token: str, alerts_ref: AlertsRef):
    BOT_STOP_EVT.clear()
    def _target():
        asyncio.run(tg_bot_runner(bot_token, alerts_ref))
    t = threading.Thread(target=_target, daemon=True)
    t.start()
    return t

def stop_bot_thread():
    BOT_STOP_EVT.set()

# -------------------- GUI --------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        try:
            db_init()
        except Exception as e:
            messagebox.showerror("DB error", f"No pude inicializar la DB: {e}")
            raise

        self.title("TGuardian — Ciberpatrullaje Telegram")
        # Ícono de la ventana (si existe)
        try:
            if os.path.isfile(RUTA_ICONO):
                self.iconphoto(False, tk.PhotoImage(file=RUTA_ICONO))
        except Exception as _e:
            print(f"[WARN] No pude cargar icono: {_e}")

        # Layout raíz por grid para poder ubicar banner arriba y el contenido debajo
        self.geometry("1320x860")
        self.minsize(1150, 700)
        self.rowconfigure(0, weight=0)  # banner
        self.rowconfigure(1, weight=1)  # contenido (login/main)
        self.columnconfigure(0, weight=1)

        # ==== PALETA & TEMA PROFESIONAL ====
        self.style = ttk.Style()
        try:
            self.style.theme_use("clam")
        except:
            pass

        PALETTE = {
            "bg":        "#0f172a",  # slate-900
            "panel":     "#111827",  # gray-900
            "panel2":    "#0b1220",  # custom darker
            "text":      "#E5E7EB",  # gray-200
            "muted":     "#9CA3AF",  # gray-400
            "primary":   "#2563EB",  # blue-600
            "success":   "#16A34A",  # green-600
            "danger":    "#DC2626",  # red-600
            "accent":    "#22D3EE",  # cyan-400
            "card":      "#0b1220",
            "table_bg":  "#0b1220",
            "row_alt":   "#0f192d",
            "row_sel":   "#1f2a44",
            "header_bg": "#0b1220",
            "header_fg": "#A5B4FC",  # indigo-300
            "border":    "#1F2937",  # gray-800
        }

        # Ventana base
        self.configure(bg=PALETTE["bg"])

        # Estilos base
        self.style.configure(".", background=PALETTE["bg"], foreground=PALETTE["text"], font=("Segoe UI", 10))
        self.style.configure("Card.TFrame", background=PALETTE["card"], relief="flat")
        self.style.configure("Toolbar.TFrame", background=PALETTE["panel2"])
        self.style.configure("TLabel", background=PALETTE["bg"], foreground=PALETTE["text"])
        self.style.configure("Muted.TLabel", background=PALETTE["bg"], foreground=PALETTE["muted"])

        # Botones acentuados
        self.style.configure("Primary.TButton", font=("Segoe UI Semibold", 10),
                             background=PALETTE["primary"], foreground="white", borderwidth=0, padding=8)
        self.style.map("Primary.TButton",
                       background=[("active", "#1d4ed8")], foreground=[("disabled", "#cbd5e1")])

        self.style.configure("Success.TButton", font=("Segoe UI Semibold", 10),
                             background=PALETTE["success"], foreground="white", borderwidth=0, padding=8)
        self.style.map("Success.TButton",
                       background=[("active", "#15803d")], foreground=[("disabled", "#cbd5e1")])

        self.style.configure("Danger.TButton", font=("Segoe UI Semibold", 10),
                             background=PALETTE["danger"], foreground="white", borderwidth=0, padding=8)
        self.style.map("Danger.TButton",
                       background=[("active", "#b91c1c")], foreground=[("disabled", "#cbd5e1")])

        self.style.configure("TButton", padding=8, background=PALETTE["panel2"], foreground=PALETTE["text"], borderwidth=0)

        # Treeview (tabla) pro
        self.style.configure("Treeview",
                             background=PALETTE["table_bg"],
                             fieldbackground=PALETTE["table_bg"],
                             foreground=PALETTE["text"],
                             bordercolor=PALETTE["border"],
                             rowheight=28)
        self.style.configure("Treeview.Heading",
                             background=PALETTE["header_bg"],
                             foreground=PALETTE["header_fg"],
                             font=("Segoe UI Semibold", 10))
        self.style.map("Treeview",
                       background=[("selected", PALETTE["row_sel"])],
                       foreground=[("selected", "white")])

        # -------- Banner superior (logo escalado a mitad de alto) --------
        self.banner_frame = ttk.Frame(self, style="Toolbar.TFrame", padding=0)
        self.banner_frame.grid(row=0, column=0, sticky="we")
        self.banner_frame.columnconfigure(0, weight=1)

        self._pix_banner = None
        try:
            if os.path.isfile(RUTA_LOGO):
                if _HAS_PIL:
                    img = Image.open(RUTA_LOGO)
                    w, h = img.size
                    max_width = 1320   # mismo ancho que definiste en self.geometry("1320x860")
                    ratio = max_width / w
                    new_w, new_h = int(w * ratio), int(h * ratio)
                    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                    self._pix_banner = ImageTk.PhotoImage(img)


                else:
                    # Fallback: sin Pillow (no se escala)
                    self._pix_banner = tk.PhotoImage(file=RUTA_LOGO)

                lbl_banner = ttk.Label(self.banner_frame, image=self._pix_banner)
                lbl_banner.grid(row=0, column=0, sticky="we")
            else:
                # Si no hay logo, dejamos el frame como una delgada barra
                ttk.Label(self.banner_frame, text="TGuardian", font=("Segoe UI Semibold", 14)).grid(row=0, column=0, sticky="w", padx=10, pady=6)
        except Exception as e:
            print(f"[WARN] No pude cargar el banner: {e}")
            ttk.Label(self.banner_frame, text="TGuardian", font=("Segoe UI Semibold", 14)).grid(row=0, column=0, sticky="w", padx=10, pady=6)

        # Almacenes
        self.keywords_ref = KeywordsRef()
        self.alerts_ref = AlertsRef()
        self.alerts_ref.load_from_db()

        self.bot_thread = None
        self.current_view_rows = []   # cache para export

        # Construcción de vistas (contenido va en row=1 debajo del banner)
        self._build_login(PALETTE)
        self._build_main(PALETTE)
        self._show_login()

        self.after(150, self._poll_gui_queue)

    # -------- Login pane --------
    def _build_login(self, P):
        self.login = ttk.Frame(self, padding=24, style="Card.TFrame")
        self.login.configure(borderwidth=1)
        self.login.grid_propagate(False)

        title = ttk.Label(self.login, text="TGuardian — Ciberpatrullaje en Telegram (Bot)",
                          font=("Segoe UI Semibold", 16))
        title.grid(row=0, column=0, sticky="w", pady=(0,12))
        sub = ttk.Label(self.login,
                        text="Ingrese el token del bot. En @BotFather: /setprivacy → Disable, luego re-invitar al grupo.",
                        style="Muted.TLabel")
        sub.grid(row=1, column=0, sticky="w", pady=(0,8))

        form = ttk.Frame(self.login, style="Card.TFrame")
        form.grid(row=2, column=0, sticky="we", pady=(8,8))
        ttk.Label(form, text="Token del Bot", foreground=P["accent"]).grid(row=0, column=0, sticky="w")
        self.entry_token = ttk.Entry(form, width=70)
        self.entry_token.grid(row=1, column=0, sticky="we", pady=6)
        form.columnconfigure(0, weight=1)

        btns = ttk.Frame(self.login, style="Card.TFrame")
        btns.grid(row=3, column=0, sticky="w")
        self.btn_start = ttk.Button(btns, text="Iniciar", style="Success.TButton", command=self._start_bot)
        self.btn_start.grid(row=0, column=0, padx=(0,8))

        self.login.columnconfigure(0, weight=1)

    # -------- Main pane --------
    def _build_main(self, P):
        self.main = ttk.Frame(self, style="Card.TFrame", padding=6)

        # Toolbar
        toolbar = ttk.Frame(self.main, style="Toolbar.TFrame", padding=(12,10))
        toolbar.grid(row=0, column=0, sticky="we")
        toolbar.columnconfigure(6, weight=1)

        ttk.Label(toolbar, text="Filtro (coma-separadas):", foreground=P["accent"]).grid(row=0, column=0, sticky="w", padx=(0,10))
        self.entry_filter = ttk.Entry(toolbar, width=50)
        self.entry_filter.grid(row=0, column=1, sticky="w")
        ttk.Button(toolbar, text="Aplicar filtro", style="Primary.TButton", command=self._apply_filter).grid(row=0, column=2, padx=8)
        ttk.Button(toolbar, text="Limpiar filtro", command=self._clear_filter).grid(row=0, column=3, padx=8)
        ttk.Button(toolbar, text="Exportar CSV (vista)", command=self._export_csv).grid(row=0, column=4, padx=8)

        self.lbl_status = ttk.Label(toolbar, text="Estado: detenido", style="Muted.TLabel")
        self.lbl_status.grid(row=0, column=7, sticky="e")

        # Paned (Alertas | Mensajes)
        paned = ttk.Panedwindow(self.main, orient="horizontal")
        paned.grid(row=1, column=0, sticky="nsew", padx=6, pady=6)
        self.main.rowconfigure(1, weight=1)
        self.main.columnconfigure(0, weight=1)

        # Panel de Alertas
        left = ttk.Frame(paned, style="Card.TFrame", padding=10)
        ttk.Label(left, text="Alertas activas", font=("Segoe UI Semibold", 12)).pack(anchor="w")

        a_top = ttk.Frame(left, style="Card.TFrame")
        a_top.pack(fill="x", pady=(8,4))
        ttk.Label(a_top, text="Nueva alerta", foreground=P["accent"]).grid(row=0, column=0, sticky="w")
        self.entry_alert = ttk.Entry(a_top, width=26)
        self.entry_alert.grid(row=1, column=0, sticky="we", padx=(0,8), pady=(4,0))
        ttk.Button(a_top, text="Agregar", style="Primary.TButton", command=self._add_alert).grid(row=1, column=1)
        ttk.Button(a_top, text="Eliminar", style="Danger.TButton", command=self._remove_alert).grid(row=1, column=2, padx=(8,0))
        a_top.columnconfigure(0, weight=1)

        self.tree_alerts = ttk.Treeview(left, columns=("term","created","hits"), show="headings", height=18)
        self.tree_alerts.heading("term", text="Término")
        self.tree_alerts.heading("created", text="Creada (UTC)")
        self.tree_alerts.heading("hits", text="Coincidencias")
        self.tree_alerts.column("term", width=180)
        self.tree_alerts.column("created", width=180)
        self.tree_alerts.column("hits", width=120, anchor="e")
        y1 = ttk.Scrollbar(left, orient="vertical", command=self.tree_alerts.yview)
        self.tree_alerts.configure(yscroll=y1.set)
        self.tree_alerts.pack(side="left", fill="both", expand=True, pady=(8,0))
        y1.pack(side="left", fill="y")
        self.tree_alerts.bind("<<TreeviewSelect>>", self._on_select_alert)

        # Panel de Mensajes
        right = ttk.Frame(paned, style="Card.TFrame", padding=10)
        ttk.Label(right, text="Mensajes", font=("Segoe UI Semibold", 12)).pack(anchor="w")

        cols = ("date","chat","user","user_id","msg_id","text")
        self.tree_msgs = ttk.Treeview(right, columns=cols, show="headings")
        for col, title, w, anchor in [
            ("date","Fecha (UTC)",190,"w"),
            ("chat","Chat",260,"w"),
            ("user","Usuario",180,"w"),
            ("user_id","ID Usuario",120,"e"),
            ("msg_id","Msg ID",90,"e"),
            ("text","Texto",720,"w"),
        ]:
            self.tree_msgs.heading(col, text=title)
            self.tree_msgs.column(col, width=w, anchor=anchor)
        y2 = ttk.Scrollbar(right, orient="vertical", command=self.tree_msgs.yview)
        self.tree_msgs.configure(yscroll=y2.set)
        self.tree_msgs.pack(side="left", fill="both", expand=True, pady=(8,0))
        y2.pack(side="left", fill="y")

        # Striping alterno para ambas tablas
        self.tree_alerts.tag_configure("oddrow", background="#0f192d")
        self.tree_alerts.tag_configure("evenrow", background="#0b1220")
        self.tree_msgs.tag_configure("oddrow", background="#0f192d")
        self.tree_msgs.tag_configure("evenrow", background="#0b1220")

        paned.add(left, weight=1)
        paned.add(right, weight=3)

        # Status bar
        statusbar = ttk.Frame(self.main, style="Toolbar.TFrame", padding=(12,6))
        statusbar.grid(row=2, column=0, sticky="we")
        self.lbl_mode = ttk.Label(statusbar, text="Vista: Todo", foreground="#cbd5e1")
        self.lbl_mode.pack(side="left")
        self.lbl_count = ttk.Label(statusbar, text="0 filas", foreground="#cbd5e1")
        self.lbl_count.pack(side="right")

    # ---------- Layout switching ----------
    def _show_login(self):
        # Mostrar login en row=1 (debajo del banner)
        self.main.grid_forget()
        self.login.grid(row=1, column=0, sticky="nsew", padx=18, pady=18)
        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)

    def _show_main(self):
        # Mostrar main en row=1 (debajo del banner)
        self.login.grid_forget()
        self.main.grid(row=1, column=0, sticky="nsew", padx=12, pady=12)
        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)
        self._load_alerts_into_tree()
        self._reload_messages()

    # ---------- Bot control ----------
    def _start_bot(self):
        token = self.entry_token.get().strip()
        if not token:
            messagebox.showwarning("Token requerido", "Ingresá el token de tu bot (BotFather).")
            return
        try:
            db_init()
        except Exception as e:
            messagebox.showerror("DB error", f"No pude inicializar la DB: {e}")
            return
        self.bot_thread = start_bot_in_thread(token, self.alerts_ref)
        self.lbl_status.config(text="Estado: bot en ejecución (recordá Privacy OFF + re-invitar)")
        self._show_main()

    # ---------- Filtering ----------
    def _apply_filter(self):
        txt = self.entry_filter.get().strip()
        self.keywords_ref.set_from_text(txt)
        self._reload_messages()
        if txt:
            self.lbl_mode.config(text=f"Vista: Filtro ({txt})")
        else:
            self.lbl_mode.config(text="Vista: Todo")

    def _clear_filter(self):
        self.entry_filter.delete(0, "end")
        self.keywords_ref.set_from_text("")
        self._reload_messages()
        self.lbl_mode.config(text="Vista: Todo")

    def _reload_messages(self, alert_term=None, since_iso=None):
        if alert_term is not None:
            terms = [alert_term.lower()]
        else:
            terms = self.keywords_ref.current()
        rows = db_query_messages(terms=terms if terms else None, since_iso=since_iso)
        self._fill_msgs_tree(rows)
        self.current_view_rows = rows
        self.lbl_count.config(text=f"{len(rows)} filas")

    def _fill_msgs_tree(self, rows):
        for iid in self.tree_msgs.get_children():
            self.tree_msgs.delete(iid)
        for idx, r in enumerate(rows):
            tag = "oddrow" if idx % 2 else "evenrow"
            self.tree_msgs.insert("", "end", values=r, tags=(tag,))

    # ---------- Alerts ----------
    def _load_alerts_into_tree(self):
        for iid in self.tree_alerts.get_children():
            self.tree_alerts.delete(iid)
        for idx, (term, created, hits) in enumerate(db_alert_list()):
            tag = "oddrow" if idx % 2 else "evenrow"
            self.tree_alerts.insert("", "end", values=(term, created, hits), tags=(tag,))

    def _add_alert(self):
        raw = self.entry_alert.get().strip()
        if not raw:
            return
        terms = [t.strip().lower() for t in raw.split(",") if t.strip()]
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        for term in terms:
            self.alerts_ref.add(term, now_iso)
        self.entry_alert.delete(0, "end")
        self._load_alerts_into_tree()

    def _remove_alert(self):
        sel = self.tree_alerts.selection()
        if not sel:
            return
        for iid in sel:
            term = self.tree_alerts.item(iid, "values")[0]
            self.alerts_ref.remove(term)
        self._load_alerts_into_tree()
        self._apply_filter()

    def _on_select_alert(self, _event):
        sel = self.tree_alerts.selection()
        if not sel:
            return
        iid = sel[0]
        term, created, hits = self.tree_alerts.item(iid, "values")
        self.lbl_mode.config(text=f"Vista: Alerta '{term}' (desde {created})")
        self._reload_messages(alert_term=term, since_iso=created)

    # ---------- Export ----------
    def _export_csv(self):
        path = filedialog.asksaveasfilename(
            title="Guardar CSV (vista actual)",
            defaultextension=".csv",
            filetypes=[("CSV","*.csv"), ("Todos","*.*")]
        )
        if not path:
            return
        try:
            db_export_csv(path, self.current_view_rows)
            messagebox.showinfo("Exportación", f"CSV guardado en:\n{path}")
        except Exception as e:
            messagebox.showerror("Error al exportar", str(e))

    # ---------- GUI queue polling ----------
    def _poll_gui_queue(self):
        try:
            while True:
                item = GUI_QUEUE.get_nowait()
                if item.get("type") == "error":
                    self.lbl_status.config(text=f"Error: {item['error'][:140]}")
                elif item.get("type") == "message":
                    row = item["row"]
                    hits = item.get("hits", [])
                    if hits:
                        self._load_alerts_into_tree()

                    mode = self.lbl_mode.cget("text")
                    if mode.startswith("Vista: Alerta '"):
                        try:
                            term = mode.split("'",2)[1]
                        except:
                            term = None
                        if term and any(h == term for h in hits):
                            tag = "oddrow" if (len(self.tree_msgs.get_children()) % 2) else "evenrow"
                            self.tree_msgs.insert("", "end", values=row, tags=(tag,))
                            self.current_view_rows.append(row)
                            self.lbl_count.config(text=f"{len(self.current_view_rows)} filas")
                    else:
                        terms = self.keywords_ref.current()
                        if not terms:
                            tag = "oddrow" if (len(self.tree_msgs.get_children()) % 2) else "evenrow"
                            self.tree_msgs.insert("", "end", values=row, tags=(tag,))
                            self.current_view_rows.append(row)
                            self.lbl_count.config(text=f"{len(self.current_view_rows)} filas")
                        else:
                            text_low = (row[5] or "").lower()
                            if any(t in text_low for t in terms):
                                tag = "oddrow" if (len(self.tree_msgs.get_children()) % 2) else "evenrow"
                                self.tree_msgs.insert("", "end", values=row, tags=(tag,))
                                self.current_view_rows.append(row)
                                self.lbl_count.config(text=f"{len(self.current_view_rows)} filas")
        except queue.Empty:
            pass
        self.after(200, self._poll_gui_queue)

# -------------------- Entry point --------------------
if __name__ == "__main__":
    try:
        db_init()
    except Exception as e:
        print("[DB INIT] Error inicializando DB:", e)

    app = App()
    app.mainloop()

