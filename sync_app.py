"""
sync_app.py — V-Saver Sync |  System Tray + Sync Window

Features:
  • Orange VS icon in the system tray (Windows taskbar overflow)
  • Click icon -> opens V-Saver window
  • Table: Table Name | Friendly Name | Status | Fetched | Created | Updated | Duration
  • Start Sync / Stop buttons
  • Auto-sync every 30 minutes (checkbox toggle)
  • Colour-coded rows: blue=running, green=done, red=error
  • Minimise -> hides to tray, stays running
  • Client ID shown in window header — set "client_id" in config.json
  • Auto-truncate: when enabled, deletes this client's old records before re-posting

Run:
  python sync_app.py
  python sync_app.py --minimized     <- start hidden (tray only)

Dependencies:
  pip install requests pystray pillow pyodbc
"""

import sys, os, json, time, threading, logging, argparse
from pathlib import Path
from datetime import datetime
import tkinter as tk
from tkinter import ttk
import requests

# ── Optional imports ──────────────────────────────────────
try:
    import pyodbc
    PYODBC_AVAILABLE = True
except ImportError:
    PYODBC_AVAILABLE = False

try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_AVAILABLE = True
except ImportError:
    TRAY_AVAILABLE = False

# ── Paths ─────────────────────────────────────────────────
# When frozen as exe: BASE_DIR = folder containing the exe
# When running as script: BASE_DIR = script folder
# INTERNAL_DIR = bundled assets inside exe (_MEIPASS)
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).parent

INTERNAL_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
CONFIG_FILE  = BASE_DIR / "config.json"   # client-facing: client_id + dsn

# ── Globals ───────────────────────────────────────────────
_cfg        = {}
_logger     = None
_stop_flag  = threading.Event()
_tray_icon  = None
_app_window = None

TABLE_DEFS = [
    ("acc_master",  "Debtors",   "/debtors/bulk/",   "/debtors/truncate/"),
    ("misel",       "Firm Info", "/misel/bulk/",      "/misel/truncate/"),
    ("acc_invmast", "Invoices",  "/invoices/bulk/",   "/invoices/truncate/"),
]

# ══════════════════════════════════════════════════════════
#  CONFIG & LOGGING
# ══════════════════════════════════════════════════════════

def load_config():
    """
    1. Load internal config bundled inside the exe (config.json).
       Falls back to config.json if config.json not found (legacy).
    2. Load client-facing config.json next to the exe.
       Reads: client_id, dsn
    3. Merge — client values override internal defaults.
    """
    global _cfg

    # 1. Internal config (hidden inside exe)
    internal_cfg = INTERNAL_DIR / "config.json"   # legacy fallback
    with open(internal_cfg, encoding="utf-8") as f:
        _cfg = json.load(f)

    # 2. Client config (next to exe)
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, encoding="utf-8") as f:
            client = json.load(f)
        if "client_id" in client:
            _cfg["client_id"] = client["client_id"]
        if "dsn" in client:
            _cfg.setdefault("source_db", {})["dsn"] = client["dsn"]
    else:
        raise FileNotFoundError(
            f"config.json not found at {CONFIG_FILE}\n"
            "Please place config.json next to vsaver.exe with:\n"
            '  { "client_id": "YOUR_ID", "dsn": "YOUR_DSN" }'
        )

    return _cfg


def setup_logging():
    global _logger
    cfg      = _cfg.get("sync", {})
    log_file = cfg.get("log_file", "sync.log")
    level    = getattr(logging, cfg.get("log_level", "INFO").upper(), logging.INFO)
    _logger  = logging.getLogger("vsaver_sync")
    _logger.setLevel(level)
    _logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    for h in [logging.FileHandler(log_file, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)]:
        h.setFormatter(fmt)
        _logger.addHandler(h)


def log(msg, level="info"):
    if _logger:
        getattr(_logger, level)(msg)


def get_client_id():
    cid = _cfg.get("client_id", "").strip()
    if not cid:
        raise ValueError(
            "No 'client_id' set in config.json. "
            "Add: \"client_id\": \"YOUR_CLIENT_ID\""
        )
    return cid


def build_headers():
    return {
        "Content-Type": "application/json",
        "X-Client-ID" : get_client_id(),
    }


# ════════════════════════════════════════════════════════
#  LICENSE VALIDATION
# ════════════════════════════════════════════════════════

LICENSE_PLATFORM_URL = "https://activate.imcbs.com/corporate-clientid/list/"

# Populated after successful license check — used in the UI header
_license_info = {
    "shop_name"     : "",
    "corporate_name": "",
}


def validate_license(client_id: str) -> tuple[bool, str, dict]:
    """
    Fetch the IMC license platform JSON and check if client_id is listed.
    API returns: {"success": true, "count": N, "data": [
        {"corporate_id": "...", "corporate_name": "...", "shops": [
            {"shop_name": "...", "client_id": "...", "projects": [...]}
        ]}
    ]}
    Returns (is_valid, message, info_dict).
    info_dict keys: shop_name, corporate_name
    """
    try:
        r = requests.get(LICENSE_PLATFORM_URL, timeout=15)
        r.raise_for_status()
        data = r.json()

        if not data.get("success"):
            return False, "License check FAILED: Platform returned an error response.", {}

        for corporate in data.get("data", []):
            corporate_name = corporate.get("corporate_name", "")
            for shop in corporate.get("shops", []):
                if shop.get("client_id", "").upper() == client_id.upper():
                    info = {
                        "shop_name"     : shop.get("shop_name", ""),
                        "corporate_name": corporate_name,
                    }
                    msg = (f"License validated: client_id '{client_id}' is active. "
                           f"Shop='{info['shop_name']}' Corporate='{info['corporate_name']}' ")
                    return True, msg, info

        return False, (
            f"License INVALID: client_id '{client_id}' was not found "
            f"in the IMC license platform.\n"
            f"Please contact IMC to activate your license."
        ), {}

    except requests.exceptions.ConnectionError:
        return False, (
            "License check FAILED: Cannot reach the IMC license platform.\n"
            "Please check your internet connection and try again."
        ), {}
    except requests.exceptions.Timeout:
        return False, (
            "License check FAILED: The IMC license platform did not respond in time.\n"
            "Please check your internet connection and try again."
        ), {}
    except Exception as e:
        return False, f"License check FAILED: Unexpected error — {e}", {}


def check_license_or_abort():
    """
    Called at startup. Validates client_id against the IMC license platform JSON API.
    On success, populates _license_info with shop/corporate names for the UI.
    On failure, shows an error dialog and exits.
    """
    global _license_info

    try:
        client_id = get_client_id()
    except ValueError as e:
        import tkinter.messagebox as mb
        _tmp = tk.Tk(); _tmp.withdraw()
        mb.showerror("V-Saver — Configuration Error", str(e))
        _tmp.destroy()
        sys.exit(1)

    log(f"Checking license for client_id: {client_id} ...")
    valid, msg, info = validate_license(client_id)
    log(msg, "info" if valid else "error")

    if not valid:
        import tkinter.messagebox as mb
        _tmp = tk.Tk(); _tmp.withdraw()
        mb.showerror("V-Saver — License Error", msg)
        _tmp.destroy()
        sys.exit(1)

    # Store names for the UI header
    _license_info["shop_name"]      = info.get("shop_name",      "")
    _license_info["corporate_name"] = info.get("corporate_name", "")



# ══════════════════════════════════════════════════════════
#  DATABASE & API
# ══════════════════════════════════════════════════════════

def get_connection():
    if not PYODBC_AVAILABLE:
        raise RuntimeError("pyodbc is not installed — run: pip install pyodbc")
    db = _cfg["source_db"]
    cs = (f"DSN={db['dsn']};UID={db['uid']};PWD={db['pwd']}"
          if db.get("dsn") else
          f"DRIVER={{{db['driver']}}};SERVER={db['server']};PORT={db.get('port',2638)};"
          f"DATABASE={db['database']};UID={db['uid']};PWD={db['pwd']}")
    return pyodbc.connect(cs, autocommit=True)


def check_health():
    base = _cfg["api"]["base_url"]
    root = base[:-4] if base.endswith("/api") else base
    root = root.rstrip("/")
    urls = [f"{base}/vsaver/status/", f"{base}/", f"{root}/"]
    for attempt in range(2):
        for url in urls:
            try:
                r = requests.get(url, timeout=15)
                if r.status_code < 500:
                    return True
            except Exception:
                continue
        time.sleep(3)
    return False


def fetch_table(conn, tbl):
    code = _cfg["sync"]["debtor_super_code"]
    days = _cfg["sync"].get("invoice_days", 60)

    if tbl == "acc_master":
        cur = conn.cursor()
        cur.execute(
            'SELECT "code","name","place","exregnodate","super_code","phone2" '
            'FROM "DBA"."acc_master" WHERE "super_code"=?', (code,))
        cols = [c[0] for c in cur.description]
        rows = [{col: (v.strip() if isinstance(v, str) else v)
                 for col, v in zip(cols, row)} for row in cur.fetchall()]
        cur.close()
        return rows

    elif tbl == "misel":
        cur = conn.cursor()
        cur.execute('SELECT "firm_name","address1" FROM "DBA"."misel"')
        rows = [{"firm_name": r[0].strip() if isinstance(r[0], str) else r[0],
                 "address1" : r[1].strip() if isinstance(r[1], str) else r[1]}
                for r in cur.fetchall()]
        cur.close()
        return rows

    elif tbl == "acc_invmast":
        cur = conn.cursor()
        cur.execute("""
            SELECT i."slno",i."invdate",i."customerid",i."nettotal"
            FROM "DBA"."acc_invmast" i
            INNER JOIN "DBA"."acc_master" a
                ON i."customerid"=a."code" AND a."super_code"=?
            WHERE i."invdate">=DATEADD(day,?,TODAY())
            ORDER BY i."slno"
        """, (code, -days))
        rows = [{"slno"      : int(r[0]) if r[0] is not None else None,
                 "invdate"   : r[1].isoformat() if r[1] else None,
                 "customerid": r[2].strip() if isinstance(r[2], str) else r[2],
                 "nettotal"  : float(r[3]) if r[3] is not None else None}
                for r in cur.fetchall()]
        cur.close()
        return rows

    return []


def truncate_remote(truncate_url, headers):
    try:
        client_id = get_client_id()
        r = requests.delete(
            truncate_url,
            params={"client_id": client_id},
            headers=headers,
            json={"client_id": client_id},
            timeout=30,
        )
        r.raise_for_status()
        result  = r.json()
        deleted = result.get("deleted", 0)
        srv_cid = result.get("client_id", "")
        if srv_cid and srv_cid != client_id:
            log(f"  WARNING: server deleted rows for client_id='{srv_cid}' "
                f"but we are '{client_id}' — check server!", "warning")
        log(f"  Truncated {deleted} records for client_id='{client_id}' "
            f"from {result.get('table', truncate_url)}")
        return deleted, True
    except Exception as e:
        log(f"  Truncate failed: {e}", "error")
        return 0, False


def _post_one_batch(url, batch, bn, nb, headers, client_id, timeout, retries, delay, progress_cb):
    """Send a single batch with retry logic. Returns (created, updated) or raises."""
    current_bs = len(batch)
    if progress_cb:
        progress_cb(f"Batch {bn}/{nb}...")

    for attempt in range(1, retries + 1):
        try:
            r = requests.post(
                url,
                json={"records": batch[:current_bs], "client_id": client_id},
                headers=headers,
                timeout=timeout,
            )
            r.raise_for_status()
            res = r.json()
            return res.get("created", 0), res.get("updated", 0)

        except requests.exceptions.ConnectionError:
            raise
        except (requests.exceptions.ReadTimeout, requests.exceptions.Timeout):
            if attempt < retries:
                log(f"  Timeout batch {bn} (attempt {attempt}/{retries}), retrying in {delay}s...", "warning")
                time.sleep(delay)
            else:
                log(f"  Batch {bn} failed after {retries} timeouts.", "error")
                raise
        except requests.exceptions.HTTPError as exc:
            try:
                err_detail = r.text[:2000]
            except Exception:
                err_detail = str(exc)
            log(f"  API error {r.status_code} batch {bn} attempt {attempt}: {err_detail}", "error")

            if r.status_code == 500 and attempt < retries and current_bs > 1:
                current_bs = max(1, current_bs // 2)
                log(f"  Retrying batch {bn} with reduced size {current_bs}...", "warning")
                time.sleep(delay)
                continue

            if r.status_code == 400:
                try:
                    log(f"  First record in failing batch: {batch[0]}", "error")
                except Exception:
                    pass
            raise

    return 0, 0


def post_in_batches(url, records, headers, progress_cb=None):
    """
    Upload records in parallel batches for maximum speed.
    parallel_workers in config controls how many batches upload simultaneously.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    api       = _cfg["api"]
    bs        = api["batch_size"]
    timeout   = api["timeout"]
    retries   = api.get("max_retries", 3)
    delay     = api.get("retry_delay", 5)
    workers   = api.get("parallel_workers", 4)   # concurrent uploads
    client_id = get_client_id()

    total   = len(records)
    nb      = max(1, (total + bs - 1) // bs)
    batches = [(records[i:i+bs], i // bs + 1) for i in range(0, total, bs)]

    created = updated = 0
    done    = 0
    errors  = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _post_one_batch,
                url, batch, bn, nb, headers, client_id,
                timeout, retries, delay, progress_cb
            ): bn
            for batch, bn in batches
            if not _stop_flag.is_set()
        }

        for future in as_completed(futures):
            if _stop_flag.is_set():
                break
            bn = futures[future]
            try:
                c, u     = future.result()
                created += c
                updated += u
                done    += 1
                if progress_cb:
                    progress_cb(f"Done {done}/{nb} batches...")
            except Exception as e:
                errors.append(f"Batch {bn}: {e}")
                log(f"  Batch {bn} failed: {e}", "error")

    if errors:
        raise RuntimeError(f"{len(errors)} batch(es) failed: {errors[0]}")

    return {"created": created, "updated": updated, "total": total}


# ══════════════════════════════════════════════════════════
#  MAIN APPLICATION WINDOW
# ══════════════════════════════════════════════════════════

class VSaverApp(tk.Tk):

    BG       = "#ececec"
    WHITE    = "#ffffff"
    DARK     = "#1a1a1a"
    ACCENT   = "#e8580c"
    GREEN    = "#2e7d32"
    RED      = "#c62828"
    BLUE     = "#1565c0"
    ORANGE   = "#e65100"
    GREY     = "#888888"
    BORDER   = "#c8c8c8"
    HDR_BG   = "#f0f0f0"
    ROW_ALT  = "#f8f8f8"

    def __init__(self, start_minimized=False):
        super().__init__()
        self._is_syncing = False
        self._auto_job   = None
        self._start_min  = start_minimized

        self._setup_window()
        self._apply_style()
        self._build_ui()
        self._schedule_auto_sync()

        if start_minimized:
            self.after(100, self.withdraw)

    def _setup_window(self):
        self.title("V-Saver")
        self.configure(bg=self.BG)
        self.resizable(True, True)
        W, H = 820, 540
        sw   = self.winfo_screenwidth()
        sh   = self.winfo_screenheight()
        self.geometry(f"{W}x{H}+{(sw-W)//2}+{(sh-H)//2}")
        self.minsize(640, 420)
        self.protocol("WM_DELETE_WINDOW", self._hide_window)
        try:
            if sys.platform == "win32":
                for _ico in [INTERNAL_DIR / "vcare.ico", BASE_DIR / "vcare.ico"]:
                    if _ico.exists():
                        self.iconbitmap(str(_ico))
                        break
                else:
                    ico = _make_tk_icon(self)
                    if ico:
                        self._icon_ref = ico
                        self.iconphoto(True, ico)
            else:
                ico = _make_tk_icon(self)
                if ico:
                    self._icon_ref = ico
                    self.iconphoto(True, ico)
        except Exception:
            pass

    def _apply_style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("Treeview",
                    background=self.WHITE, foreground=self.DARK,
                    rowheight=34, fieldbackground=self.WHITE,
                    font=("Segoe UI", 9), borderwidth=0, relief="flat")
        s.configure("Treeview.Heading",
                    background=self.HDR_BG, foreground="#333333",
                    font=("Segoe UI Semibold", 9), borderwidth=1,
                    relief="groove", padding=(6, 4))
        s.map("Treeview",
              background=[("selected", "#dce9f7")],
              foreground=[("selected", self.DARK)])
        s.configure("TScrollbar",
                    background=self.BG, troughcolor=self.BG, borderwidth=0)

    def _build_ui(self):
        # ── Header (clean, no logo) ───────────────────────
        hdr = tk.Frame(self, bg=self.BG)
        hdr.pack(fill="x", padx=24, pady=(18, 6))

        title_col = tk.Frame(hdr, bg=self.BG)
        title_col.pack(side="left")
        tk.Label(title_col, text="V-Saver",
                 bg=self.BG, fg=self.DARK,
                 font=("Segoe UI Black", 18, "bold")).pack(anchor="w")
        tk.Label(title_col, text="SYNC Tool",
                 bg=self.BG, fg=self.GREY,
                 font=("Segoe UI", 9)).pack(anchor="w")

        right = tk.Frame(hdr, bg=self.BG)
        right.pack(side="right")
        try:
            cid = get_client_id()
        except Exception:
            cid = "NOT SET — check config.json"

        # ── Shop / Corporate names — updated dynamically after license check ────
        self._corporate_var = tk.StringVar(value="")
        self._shop_var      = tk.StringVar(value="")
        self._corporate_lbl = tk.Label(right, textvariable=self._corporate_var,
                                       bg=self.BG, fg=self.DARK,
                                       font=("Segoe UI Black", 11))
        self._corporate_lbl.pack(anchor="e")
        self._shop_lbl = tk.Label(right, textvariable=self._shop_var,
                                  bg=self.BG, fg=self.GREY,
                                  font=("Segoe UI", 9))
        self._shop_lbl.pack(anchor="e")

        tk.Label(right, text=f"Client ID: {cid}",
                 bg=self.BG, fg=self.ACCENT,
                 font=("Segoe UI Semibold", 9)).pack(anchor="e", pady=(4, 0))
        self._next_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self._next_var,
                 bg=self.BG, fg=self.BLUE,
                 font=("Segoe UI", 9)).pack(anchor="e")
        self._lastsync_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self._lastsync_var,
                 bg=self.BG, fg=self.GREY,
                 font=("Segoe UI", 8)).pack(anchor="e", pady=(2, 0))

        tk.Frame(self, bg=self.BORDER, height=1).pack(fill="x", padx=16)

        # ── Powered-by footer (packed side=bottom first) ──
        footer = tk.Frame(self, bg=self.BG)
        footer.pack(side="bottom", fill="x", padx=20, pady=(2, 8))

        pill = tk.Frame(footer, bg=self.WHITE,
                        highlightbackground=self.BORDER,
                        highlightthickness=1)
        pill.pack(side="right")

        _lp = _logo_path()
        if _lp is not None:
            try:
                from PIL import ImageTk as _ITk
                _logo_raw = Image.open(_lp).convert("RGB")
                _ow, _oh = _logo_raw.size
                _lh = 34
                _lw = int(_ow * _lh / _oh)
                _logo_resized = _logo_raw.resize((_lw, _lh), Image.LANCZOS)
                _logo_img = _ITk.PhotoImage(_logo_resized)
                self._logo_ref = _logo_img
                tk.Label(pill, image=_logo_img, bg=self.WHITE,
                         padx=10, pady=6).pack(side="right")
            except Exception:
                tk.Label(pill, text="IMC Business Solutions",
                         bg=self.WHITE, fg=self.ACCENT,
                         font=("Segoe UI Black", 9),
                         padx=8, pady=6).pack(side="right")
        else:
            tk.Label(pill, text="IMC Business Solutions",
                     bg=self.WHITE, fg=self.ACCENT,
                     font=("Segoe UI Black", 9),
                     padx=8, pady=6).pack(side="right")

        tk.Label(pill, text="Powered by",
                 bg=self.WHITE, fg="#888888",
                 font=("Segoe UI", 8, "italic"),
                 padx=10, pady=6).pack(side="right")

        # ── Buttons row ───────────────────────────────────
        bottom = tk.Frame(self, bg=self.BG)
        bottom.pack(side="bottom", fill="x", padx=20, pady=(8, 4))
        btn_style = dict(relief="solid", bd=1, font=("Segoe UI", 10),
                         padx=20, pady=7, cursor="hand2")
        self._start_btn = tk.Button(
            bottom, text="  ▶  Start Sync", command=self._on_start,
            bg=self.WHITE, fg=self.DARK, activebackground="#e0e0e0", **btn_style)
        self._start_btn.pack(side="left", padx=(0, 8))
        self._stop_btn = tk.Button(
            bottom, text="  ■  Stop", command=self._on_stop,
            bg=self.WHITE, fg=self.GREY, activebackground="#e0e0e0",
            state="disabled", **btn_style)
        self._stop_btn.pack(side="left", padx=(0, 16))
        self._auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bottom, text="Auto-sync every 30 min",
                       variable=self._auto_var, command=self._on_auto_toggle,
                       bg=self.BG, fg="#555555", font=("Segoe UI", 9),
                       selectcolor=self.WHITE, activebackground=self.BG,
                       cursor="hand2").pack(side="left")
        self._truncate_var = tk.BooleanVar(
            value=_cfg.get("sync", {}).get("auto_truncate", False))
        tk.Checkbutton(bottom, text="Auto-truncate before sync",
                       variable=self._truncate_var, command=self._on_truncate_toggle,
                       bg=self.BG, fg="#555555", font=("Segoe UI", 9),
                       selectcolor=self.WHITE, activebackground=self.BG,
                       cursor="hand2").pack(side="left", padx=(16, 0))

        # Status bar
        sb = tk.Frame(self, bg=self.BG)
        sb.pack(side="bottom", fill="x", padx=20, pady=(0, 2))
        self._status_var = tk.StringVar(value="")
        self._status_lbl = tk.Label(sb, textvariable=self._status_var,
                                    bg=self.BG, fg=self.DARK,
                                    font=("Segoe UI", 10), anchor="w")
        self._status_lbl.pack(side="left")

        # ── Table ─────────────────────────────────────────
        tbl_wrap = tk.Frame(self, bg=self.BORDER, bd=1, relief="solid")
        tbl_wrap.pack(fill="both", expand=True, padx=20, pady=(12, 4))
        tbl_inner = tk.Frame(tbl_wrap, bg=self.WHITE)
        tbl_inner.pack(fill="both", expand=True)
        vsb = ttk.Scrollbar(tbl_inner, orient="vertical")
        hsb = ttk.Scrollbar(tbl_inner, orient="horizontal")
        cols = ("table", "display", "status", "fetched", "created", "updated", "duration")
        self._tree = ttk.Treeview(tbl_inner, columns=cols, show="headings",
                                  yscrollcommand=vsb.set, xscrollcommand=hsb.set,
                                  selectmode="none")
        vsb.config(command=self._tree.yview)
        hsb.config(command=self._tree.xview)
        vsb.pack(side="right",  fill="y")
        hsb.pack(side="bottom", fill="x")
        self._tree.pack(fill="both", expand=True)
        col_cfg = [
            ("table",    "Table Name",    170, "w"),
            ("display",  "Friendly Name", 130, "w"),
            ("status",   "Status",        150, "center"),
            ("fetched",  "Fetched Rows",  100, "center"),
            ("created",  "Created",        85, "center"),
            ("updated",  "Updated",        85, "center"),
            ("duration", "Duration",       75, "center"),
        ]
        for cid, head, width, anchor in col_cfg:
            self._tree.heading(cid, text=head,
                               anchor="center" if anchor == "center" else "w")
            self._tree.column(cid, width=width, anchor=anchor,
                              minwidth=60, stretch=(cid == "display"))
        self._tree.tag_configure("waiting", foreground="#999999")
        self._tree.tag_configure("running", foreground=self.BLUE,
                                            background="#e3f2fd",
                                            font=("Segoe UI", 9, "bold"))
        self._tree.tag_configure("ok",      foreground=self.GREEN, background="#f1f8e9")
        self._tree.tag_configure("error",   foreground=self.RED,   background="#ffebee")
        self._tree.tag_configure("stopped", foreground=self.ORANGE, background="#fff8e1")
        self._tree.tag_configure("alt",     background=self.ROW_ALT)
        for i, (tbl, disp, _, _t) in enumerate(TABLE_DEFS):
            tags = ("alt",) if i % 2 else ()
            self._tree.insert("", "end", iid=tbl,
                              values=(tbl, disp, "Waiting", "—", "—", "—", "—"),
                              tags=tags + ("waiting",))
    # ── Sync ──────────────────────────────────────────────

    def _on_start(self):
        if self._is_syncing:
            return
        _stop_flag.clear()
        self._is_syncing = True
        self._start_btn.config(state="disabled", fg=self.GREY)
        self._stop_btn.config(state="normal",   fg=self.DARK)
        self._reset_rows()
        self._set_status("Connecting...", self.BLUE)
        threading.Thread(target=self._sync_worker, daemon=True).start()

    def _on_stop(self):
        _stop_flag.set()
        self._set_status("Stopping...", self.ORANGE)

    def _on_truncate_toggle(self):
        _cfg.setdefault("sync", {})["auto_truncate"] = self._truncate_var.get()
        state = "enabled" if self._truncate_var.get() else "disabled"
        log(f"Auto-truncate {state} for this session.")

    def _reset_rows(self):
        for i, (tbl, disp, _, _t) in enumerate(TABLE_DEFS):
            alt = ("alt",) if i % 2 else ()
            self._tree.item(tbl,
                            values=(tbl, disp, "Waiting", "—", "—", "—", "—"),
                            tags=alt + ("waiting",))

    def _sync_worker(self):
        t_all = time.time()
        log("=" * 50)
        log(f"Sync started — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

        try:
            client_id = get_client_id()
            log(f"Client ID: {client_id}")
        except ValueError as e:
            self._set_status(f"Status: Failed — {e}", self.RED)
            self._done(ok=False)
            return

        # ── License validation ──────────────────────────────────────
        self._set_status("Validating license...", self.BLUE)
        log("Checking license against IMC platform...")
        valid, lic_msg, lic_info = validate_license(client_id)
        if not valid:
            log(lic_msg, "error")
            self._set_status(f"Status: License Error", self.RED)
            import tkinter.messagebox as _mb
            self.after(0, lambda m=lic_msg: _mb.showerror("V-Saver — License Error", m))
            self._done(ok=False)
            return
        log(lic_msg)
        # Store and push names to the UI header labels
        global _license_info
        _license_info["shop_name"]      = lic_info.get("shop_name",      "")
        _license_info["corporate_name"] = lic_info.get("corporate_name", "")
        corp = _license_info["corporate_name"]
        shop = _license_info["shop_name"]
        def _update_header(corp=corp, shop=shop):
            self._corporate_var.set(corp)
            # Only show shop name if it differs from corporate name
            self._shop_var.set(shop if shop and shop != corp else "")
        self.after(0, _update_header)

        headers       = build_headers()
        auto_truncate = _cfg.get("sync", {}).get("auto_truncate", False)

        self._set_status("Checking API connection...", self.BLUE)
        if not check_health():
            log("Health check failed — attempting sync anyway...", "warning")
            self._set_status("API unreachable — trying sync anyway...", self.ORANGE)

        self._set_status("Connecting to database...", self.BLUE)
        try:
            conn = get_connection()
            log("DB connected.")
        except Exception as e:
            msg = str(e)
            log(f"DB connection error: {msg}", "error")
            self._set_status(f"DB connect failed — {msg[:120]}", self.RED)
            for i, (tbl, disp, _, __) in enumerate(TABLE_DEFS):
                self._row_update(i, tbl, disp, "X DB connect failed", "—", "—", "—", "—", "error")
            self._done(ok=False)
            return

        log("Connected to DB and API.")
        overall_ok = True
        base       = _cfg["api"]["base_url"]

        for i, (tbl, disp, endpoint, trunc_endpoint) in enumerate(TABLE_DEFS):
            if _stop_flag.is_set():
                self._row_update(i, tbl, disp, "Stopped", "—", "—", "—", "—", "stopped")
                continue

            self._set_status(f"Syncing {disp}...", self.BLUE)
            self._row_update(i, tbl, disp, "Fetching...", "...", "—", "—", "—", "running")
            t0 = time.time()

            try:
                rows    = fetch_table(conn, tbl)
                fetched = len(rows)
                log(f"{disp}: fetched {fetched} rows")

                if auto_truncate and not _stop_flag.is_set():
                    self._row_update(i, tbl, disp,
                                     "Truncating...", fetched, "—", "—", "—", "running")
                    deleted, ok_t = truncate_remote(f"{base}{trunc_endpoint}", headers)
                    if not ok_t:
                        log(f"{disp}: truncate failed — proceeding with upsert anyway", "warning")

                self._row_update(i, tbl, disp,
                                 f"Posting ({fetched} rows)...",
                                 fetched, "...", "...", "—", "running")

                def cb(msg, _i=i, _t=tbl, _d=disp, _f=fetched):
                    self._row_update(_i, _t, _d, f"{msg}", _f, "...", "...", "—", "running")

                if not _stop_flag.is_set():
                    res = post_in_batches(f"{base}{endpoint}", rows, headers, progress_cb=cb)
                    dur = f"{time.time()-t0:.1f}s"
                    if _stop_flag.is_set():
                        self._row_update(i, tbl, disp, "Stopped",
                                         fetched, res["created"], res["updated"], dur, "stopped")
                    else:
                        self._row_update(i, tbl, disp, "Done",
                                         fetched, res["created"], res["updated"], dur, "ok")
                        log(f"{disp}: created={res['created']} updated={res['updated']} ({dur})")
                else:
                    dur = f"{time.time()-t0:.1f}s"
                    self._row_update(i, tbl, disp, "Stopped",
                                     fetched, "—", "—", dur, "stopped")

            except Exception as e:
                dur     = f"{time.time()-t0:.1f}s"
                err_str = str(e)
                if "IM002" in err_str or "HY000" in err_str or "08001" in err_str:
                    short = "DB connect failed — check DSN/driver"
                elif len(err_str) > 72:
                    short = err_str[:72] + "..."
                else:
                    short = err_str
                self._row_update(i, tbl, disp, f"X {short}",
                                 "—", "—", "—", dur, "error")
                log(f"{disp} ERROR: {e}", "error")
                overall_ok = False

        conn.close()
        elapsed = f"{time.time()-t_all:.1f}s"
        log(f"Sync finished in {elapsed}. OK={overall_ok}")
        log("=" * 50)

        if _stop_flag.is_set():
            self._set_status(f"Status: Stopped  ({elapsed})", self.ORANGE)
        elif overall_ok:
            self._set_status(f"Status: Success  ({elapsed})", self.GREEN)
        else:
            self._set_status(f"Status: Completed with errors  ({elapsed})", self.RED)

        self._done(ok=overall_ok)

    def _row_update(self, idx, tbl, disp, status, fetched, created, updated, dur, tag):
        alt = ("alt",) if idx % 2 else ()
        def _do():
            try:
                self._tree.item(tbl,
                                values=(tbl, disp, status, fetched, created, updated, dur),
                                tags=alt + (tag,))
            except Exception:
                pass
        self.after(0, _do)

    def _done(self, ok):
        self._is_syncing = False
        now = datetime.now().strftime("%H:%M:%S")
        self.after(0, lambda: self._start_btn.config(state="normal",  fg=self.DARK))
        self.after(0, lambda: self._stop_btn.config(state="disabled", fg=self.GREY))
        self.after(0, lambda: self._lastsync_var.set(f"Last sync: {now}"))
        self.after(0, lambda: _update_tray_icon(ok))

    def _set_status(self, msg, color=None):
        def _do():
            self._status_var.set(msg)
            self._status_lbl.config(fg=color or self.DARK)
        self.after(0, _do)

    # ── Auto-sync ─────────────────────────────────────────

    def _schedule_auto_sync(self):
        mins = _cfg.get("schedule", {}).get("interval_minutes", 30)
        self._auto_ms = mins * 60 * 1000
        self._next_var.set(f"Next auto-sync: {mins} min")
        if self._auto_var.get():
            self._auto_job = self.after(self._auto_ms, self._auto_tick)

    def _auto_tick(self):
        if self._auto_var.get() and not self._is_syncing:
            self._on_start()
        if self._auto_var.get():
            self._auto_job = self.after(self._auto_ms, self._auto_tick)

    def _on_auto_toggle(self):
        if self._auto_var.get():
            self._schedule_auto_sync()
            mins = _cfg.get("schedule", {}).get("interval_minutes", 30)
            self._next_var.set(f"Next auto-sync: {mins} min")
        else:
            if self._auto_job:
                self.after_cancel(self._auto_job)
                self._auto_job = None
            self._next_var.set("Auto-sync: off")

    def _hide_window(self):
        self.withdraw()

    def show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def sync_now(self):
        self._on_start()


# ══════════════════════════════════════════════════════════
#  SYSTEM TRAY ICON
# ══════════════════════════════════════════════════════════

def _icon_path():
    """vcare icon — window title bar & tray (black bg stripped)."""
    for name in ("vcare_icon_clean.png", "vcare_icon.png", "vcare_tray.png"):
        for d in (INTERNAL_DIR, BASE_DIR):
            p = d / name
            if p.exists():
                return p
    return INTERNAL_DIR / "vcare_icon.png"


def _logo_path():
    """IMC logo — footer only."""
    for name in ("imc_logo_white.png", "imc_logo.png", "IMC_Logo_final_july_9__1_-01.png"):
        for d in (INTERNAL_DIR, BASE_DIR):
            p = d / name
            if p.exists():
                return p
    return None


def _make_tray_image(ok=None):
    try:
        base = Image.open(_icon_path()).convert("RGBA")
        base = base.resize((64, 64), Image.LANCZOS)
    except Exception:
        base = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d    = ImageDraw.Draw(base)
        fill = (46,125,50) if ok is True else (198,40,40) if ok is False else (232,88,12)
        d.rounded_rectangle([2,2,62,62], radius=12, fill=(*fill,255))
        return base
    if ok is not None:
        d     = ImageDraw.Draw(base)
        color = (46, 125, 50, 255) if ok else (198, 40, 40, 255)
        d.ellipse([44, 44, 62, 62], fill=color, outline=(255,255,255,200), width=2)
    return base


def _make_tk_icon(win):
    if not TRAY_AVAILABLE:
        return None
    try:
        from PIL import ImageTk
        img = Image.open(_icon_path()).convert("RGBA")
        img = img.resize((64, 64), Image.LANCZOS)
        return ImageTk.PhotoImage(img)
    except Exception:
        return None


def _update_tray_icon(ok=None):
    global _tray_icon
    if _tray_icon and TRAY_AVAILABLE:
        _tray_icon.icon = _make_tray_image(ok)
        _tray_icon.title = (
            "V-Saver — Last sync: OK"     if ok is True  else
            "V-Saver — Last sync: FAILED" if ok is False else
            "V-Saver — Sync Tool"
        )


def _tray_open(icon=None, item=None):
    if _app_window:
        _app_window.after(0, _app_window.show_window)


def _tray_sync_now(icon=None, item=None):
    if _app_window:
        _app_window.after(0, _app_window.show_window)
        _app_window.after(100, _app_window.sync_now)


def _tray_quit(icon, item=None):
    global _tray_icon
    if _tray_icon:
        _tray_icon.stop()
    if _app_window:
        _app_window.after(0, _app_window.destroy)


def start_tray():
    global _tray_icon
    if not TRAY_AVAILABLE:
        print("NOTE: pystray / Pillow not installed — tray icon unavailable.")
        print("      Install with:  pip install pystray pillow")
        return
    _tray_icon = pystray.Icon(
        name  = "vsaver",
        icon  = _make_tray_image(None),
        title = "V-Saver — Sync Tool",
        menu  = pystray.Menu(
            pystray.MenuItem("Open V-Saver", _tray_open, default=True),
            pystray.MenuItem("Sync Now",     _tray_sync_now),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit",         _tray_quit),
        ),
    )
    threading.Thread(target=_tray_icon.run, daemon=True).start()


# ══════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════

def main():
    global _app_window, _stop_flag

    parser = argparse.ArgumentParser(description="V-Saver Sync Tool")
    parser.add_argument("--minimized", action="store_true",
                        help="Start minimised to tray (no window)")
    args = parser.parse_args()

    _stop_flag = threading.Event()

    load_config()
    setup_logging()

    log("V-Saver starting...")

    start_tray()

    _app_window = VSaverApp(start_minimized=args.minimized)
    _app_window.mainloop()

    log("V-Saver exited.")


if __name__ == "__main__":
    main()