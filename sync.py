"""
sync.py - Syncs data from SQL Anywhere → Django REST API
         + Windows System Tray with auto-sync every 30 minutes

Tables:
  acc_master   → /api/debtors/bulk/   (super_code = DEBTO)
  misel        → /api/misel/bulk/
  acc_invmast  → /api/invoices/bulk/  (customerid must be a DEBTO account)

Client ID:
  Set "client_id" in config.json.
  It is sent as the X-Client-ID header on every API request so the server
  stores and filters data per client.

Auto-truncate:
  When "auto_truncate": true in config.json sync section, the tool will
  DELETE all existing records for this client_id from the server before
  posting the fresh batch — ensuring a clean, full-replace sync.

Usage:
  python sync.py                       # all tables (one-shot)
  python sync.py --tray                # run in system tray with auto-sync
  python sync.py --table acc_master
  python sync.py --table misel
  python sync.py --table acc_invmast
  python sync.py --dry-run
  python sync.py --schedule
"""

import json, logging, sys, argparse, time, threading, os
from datetime import datetime
from pathlib import Path
import requests

try:
    import pyodbc
    PYODBC_AVAILABLE = True
except ImportError:
    PYODBC_AVAILABLE = False

# ── System tray imports (optional — only needed for --tray mode) ──
try:
    import pystray
    from pystray import MenuItem as item
    from PIL import Image, ImageDraw
    TRAY_AVAILABLE = True
except ImportError:
    TRAY_AVAILABLE = False

BASE_DIR     = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
INTERNAL_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
CONFIG_FILE  = BASE_DIR / "config.json"

# ── Global tray state ─────────────────────────────────────
_tray_icon      = None          # pystray.Icon instance
_last_sync_time = "Never"
_last_sync_ok   = None          # True / False / None
_next_sync_time = "—"
_sync_lock      = threading.Lock()
_stop_event     = threading.Event()


def load_config():
    # 1. Load internal full config (bundled inside exe, or same folder when running as script)
    internal_cfg = INTERNAL_DIR / "config.json"
    with open(internal_cfg, encoding="utf-8") as f:
        cfg = json.load(f)

    # 2. Load client-facing config.json (next to exe) — only client_id + dsn
    if CONFIG_FILE != internal_cfg and CONFIG_FILE.exists():
        with open(CONFIG_FILE, encoding="utf-8") as f:
            client = json.load(f)
        if "client_id" in client:
            cfg["client_id"] = client["client_id"]
        if "dsn" in client:
            cfg.setdefault("source_db", {})["dsn"] = client["dsn"]

    return cfg


def setup_logging(cfg):
    log_cfg   = cfg.get("sync", {})
    log_file  = log_cfg.get("log_file", "sync.log")
    log_level = getattr(logging, log_cfg.get("log_level", "INFO").upper(), logging.INFO)
    logger = logging.getLogger("vsaver_sync")
    logger.setLevel(log_level)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        for h in [logging.StreamHandler(sys.stdout), logging.FileHandler(log_file)]:
            h.setFormatter(fmt)
            logger.addHandler(h)
    return logger


def get_connection(cfg):
    if not PYODBC_AVAILABLE:
        raise RuntimeError("pyodbc not installed. Run: pip install pyodbc")
    db = cfg["source_db"]
    conn_str = f"DSN={db['dsn']};UID={db['uid']};PWD={db['pwd']}" if db.get("dsn") else (
        f"DRIVER={{{db['driver']}}};SERVER={db['server']};PORT={db.get('port',2638)};"
        f"DATABASE={db['database']};UID={db['uid']};PWD={db['pwd']}"
    )
    return pyodbc.connect(conn_str, autocommit=True)


def get_client_id(cfg):
    """Return client_id from config. Raises ValueError if missing."""
    cid = cfg.get("client_id", "").strip()
    if not cid:
        raise ValueError(
            "No 'client_id' set in config.json. "
            "Add: \"client_id\": \"YOUR_CLIENT_ID\""
        )
    return cid


def build_headers(cfg):
    """Build the HTTP headers dict with X-Client-ID."""
    return {
        "Content-Type": "application/json",
        "X-Client-ID" : get_client_id(cfg),
    }


# ── Fetch functions ───────────────────────────────────────

def fetch_acc_master(conn, debtor_code):
    sql = """
        SELECT "code","name","place","exregnodate","super_code","phone2"
        FROM "DBA"."acc_master"
        WHERE "super_code" = ?
    """
    cur = conn.cursor()
    cur.execute(sql, (debtor_code,))
    cols = [c[0] for c in cur.description]
    rows = []
    for row in cur.fetchall():
        rec = {}
        for col, val in zip(cols, row):
            rec[col] = val.strip() if isinstance(val, str) else val
        rows.append(rec)
    cur.close()
    return rows


def fetch_misel(conn):
    cur = conn.cursor()
    cur.execute('SELECT "firm_name","address1" FROM "DBA"."misel"')
    rows = []
    for row in cur.fetchall():
        rows.append({
            'firm_name': row[0].strip() if isinstance(row[0], str) else row[0],
            'address1' : row[1].strip() if isinstance(row[1], str) else row[1],
        })
    cur.close()
    return rows


def fetch_acc_invmast(conn, debtor_code, days=60):
    """Fetch invoices where customerid is a DEBTO account — last N days only."""
    sql = """
        SELECT
            i."slno",
            i."invdate",
            i."customerid",
            i."nettotal"
        FROM "DBA"."acc_invmast" i
        INNER JOIN "DBA"."acc_master" a
            ON i."customerid" = a."code"
           AND a."super_code" = ?
        WHERE i."invdate" >= DATEADD(day, ?, TODAY())
        ORDER BY i."slno"
    """
    cur = conn.cursor()
    cur.execute(sql, (debtor_code, -days))
    rows = []
    for row in cur.fetchall():
        rows.append({
            'slno'      : int(row[0])   if row[0] is not None else None,
            'invdate'   : row[1].isoformat() if row[1] else None,
            'customerid': row[2].strip() if isinstance(row[2], str) else row[2],
            'nettotal'  : float(row[3]) if row[3] is not None else None,
        })
    cur.close()
    return rows


# ── Truncate helpers ──────────────────────────────────────

def truncate_table(truncate_url, headers, logger):
    """
    Send DELETE to a truncate endpoint to wipe records for this client_id ONLY.
    client_id is sent in THREE places to be bulletproof:
      1. ?client_id= query param
      2. X-Client-ID header (already in `headers`)
      3. JSON body  ← fallback if proxy strips query params from DELETE
    Returns True on success, False on failure.
    """
    client_id = headers.get("X-Client-ID", "")
    try:
        r = requests.delete(
            truncate_url,
            headers=headers,
            params={"client_id": client_id},     # query string
            json={"client_id": client_id},        # body fallback
            timeout=30,
        )
        r.raise_for_status()
        result = r.json()
        srv_cid = result.get("client_id", "")
        if srv_cid and srv_cid != client_id:
            logger.warning(
                f"  WARNING: server deleted rows for client_id='{srv_cid}' "
                f"but we are '{client_id}' — check server!"
            )
        logger.info(
            f"  Truncated {result.get('deleted', '?')} records "
            f"for client_id='{client_id}' "
            f"from {result.get('table', truncate_url)}"
        )
        return True
    except requests.exceptions.ConnectionError:
        logger.error(f"  Cannot connect to {truncate_url} for truncate.")
        return False
    except requests.exceptions.HTTPError as e:
        logger.error(f"  Truncate API error {r.status_code}: {r.text[:300]}")
        return False
    except Exception as e:
        logger.error(f"  Truncate failed: {e}")
        return False


# ── POST helpers ──────────────────────────────────────────

def post_bulk(url, records, headers, timeout, logger, max_retries=3, retry_delay=5):
    client_id = headers.get("X-Client-ID", "")
    current_records = list(records)
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.post(url,
                              json={"records": current_records, "client_id": client_id},
                              headers=headers, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except requests.exceptions.ConnectionError:
            logger.error(f"Cannot connect to {url}. Is the API server running?")
            raise
        except (requests.exceptions.ReadTimeout, requests.exceptions.Timeout):
            if attempt < max_retries:
                logger.warning(f"  Timeout (attempt {attempt}/{max_retries}), retrying in {retry_delay}s…")
                time.sleep(retry_delay)
            else:
                logger.error("  All retries failed. Increase 'timeout' or reduce 'batch_size' in config.json.")
                raise
        except requests.exceptions.HTTPError:
            try:
                err_detail = r.text[:2000]
            except Exception:
                err_detail = "unknown"
            logger.error(f"  API error {r.status_code} (attempt {attempt}): {err_detail}")
            if r.status_code == 500 and attempt < max_retries and len(current_records) > 1:
                current_records = current_records[:max(1, len(current_records) // 2)]
                logger.warning(f"  Retrying with reduced batch size {len(current_records)}…")
                time.sleep(retry_delay)
                continue
            if r.status_code == 400:
                try:
                    logger.error(f"  First record in failing batch: {current_records[0]}")
                except Exception:
                    pass
            raise


def post_in_batches(url, records, headers, batch_size, timeout, logger, max_retries=3, retry_delay=5):
    created = updated = 0
    total = len(records)
    nb = (total + batch_size - 1) // batch_size
    for i in range(0, total, batch_size):
        batch = records[i:i+batch_size]
        bn = i // batch_size + 1
        logger.info(f"  Posting batch {bn}/{nb} ({len(batch)} records)…")
        res = post_bulk(url, batch, headers, timeout, logger, max_retries, retry_delay)
        created += res.get("created", 0)
        updated += res.get("updated", 0)
    return {"created": created, "updated": updated, "total": total}


def check_health(base_url, timeout, logger):
    root = base_url[:-4] if base_url.endswith("/api") else base_url
    root = root.rstrip("/")
    urls_to_try = [
        f"{base_url}/vsaver/status/",
        f"{base_url}/",
        f"{root}/",
    ]
    for url in urls_to_try:
        try:
            r = requests.get(url, timeout=10)
            if r.status_code < 500:
                logger.info(f"API reachable (status {r.status_code}).")
                return True
        except Exception:
            continue
    logger.error(f"API not reachable at {base_url}")
    return False


# ── Sync functions ────────────────────────────────────────

def sync_acc_master(conn, cfg, logger, headers, dry_run=False):
    code         = cfg["sync"]["debtor_super_code"]
    auto_truncate = cfg["sync"].get("auto_truncate", False)
    logger.info(f"Fetching acc_master (super_code='{code}')…")
    records = fetch_acc_master(conn, code)
    logger.info(f"  Found {len(records)} debtor records.")
    if dry_run:
        for r in records[:3]: logger.info(f"    {r}")
        return
    api = cfg["api"]
    if auto_truncate:
        logger.info("  Auto-truncate enabled — clearing existing debtor records for this client…")
        truncate_table(f"{api['base_url']}/debtors/truncate/", headers, logger)
    res = post_in_batches(f"{api['base_url']}/debtors/bulk/", records, headers,
                          api["batch_size"], api["timeout"], logger,
                          api.get("max_retries", 3), api.get("retry_delay", 5))
    logger.info(f"  acc_master done: created={res['created']}, updated={res['updated']}, total={res['total']}")


def sync_misel(conn, cfg, logger, headers, dry_run=False):
    auto_truncate = cfg["sync"].get("auto_truncate", False)
    logger.info("Fetching misel…")
    records = fetch_misel(conn)
    logger.info(f"  Found {len(records)} record(s): {records}")
    if dry_run: return
    api = cfg["api"]
    if auto_truncate:
        logger.info("  Auto-truncate enabled — clearing existing misel records for this client…")
        truncate_table(f"{api['base_url']}/misel/truncate/", headers, logger)
    res = post_in_batches(f"{api['base_url']}/misel/bulk/", records, headers,
                          api["batch_size"], api["timeout"], logger,
                          api.get("max_retries", 3), api.get("retry_delay", 5))
    logger.info(f"  misel done: created={res['created']}, updated={res['updated']}, total={res['total']}")


def sync_acc_invmast(conn, cfg, logger, headers, dry_run=False):
    code          = cfg["sync"]["debtor_super_code"]
    days          = cfg["sync"].get("invoice_days", 60)
    auto_truncate = cfg["sync"].get("auto_truncate", False)
    logger.info(f"Fetching acc_invmast (DEBTO invoices, last {days} days)…")
    records = fetch_acc_invmast(conn, code, days=days)
    logger.info(f"  Found {len(records)} invoice records.")
    if dry_run:
        for r in records[:3]: logger.info(f"    {r}")
        return
    api = cfg["api"]
    if auto_truncate:
        logger.info("  Auto-truncate enabled — clearing existing invoice records for this client…")
        truncate_table(f"{api['base_url']}/invoices/truncate/", headers, logger)
    res = post_in_batches(f"{api['base_url']}/invoices/bulk/", records, headers,
                          api["batch_size"], api["timeout"], logger,
                          api.get("max_retries", 3), api.get("retry_delay", 5))
    logger.info(f"  acc_invmast done: created={res['created']}, updated={res['updated']}, total={res['total']}")


# ── Core sync runner ──────────────────────────────────────

VALID_TABLES = {"acc_master", "misel", "acc_invmast"}


def run_sync(dry_run=False, table=None):
    """Run a single sync pass. Returns True on success, False on failure."""
    cfg    = load_config()
    logger = setup_logging(cfg)
    logger.info("=" * 60)
    logger.info(f"V-Saver Sync started at {datetime.now().isoformat()}")
    if dry_run: logger.info("MODE: DRY RUN")
    if table:   logger.info(f"SCOPE: {table} only")

    # Validate client_id early
    try:
        client_id = get_client_id(cfg)
        logger.info(f"Client ID: {client_id}")
    except ValueError as e:
        logger.error(str(e))
        return False

    headers = build_headers(cfg)

    if not dry_run:
        api = cfg["api"]
        if not check_health(api["base_url"], api["timeout"], logger):
            logger.error("Aborting: API not available.")
            return False

    logger.info("Connecting to source DB…")
    try:
        conn = get_connection(cfg)
        logger.info("Connected.")
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        return False

    start = time.time()
    success = True
    try:
        tables = [table] if table else cfg["sync"].get("tables", list(VALID_TABLES))
        if table and table not in VALID_TABLES:
            logger.error(f"Unknown table '{table}'. Valid: {', '.join(VALID_TABLES)}")
            return False
        if "acc_master"  in tables: sync_acc_master(conn, cfg, logger, headers, dry_run)
        if "misel"       in tables: sync_misel(conn, cfg, logger, headers, dry_run)
        if "acc_invmast" in tables: sync_acc_invmast(conn, cfg, logger, headers, dry_run)
    except Exception as e:
        logger.error(f"Sync error: {e}")
        success = False
    finally:
        conn.close()
        logger.info("DB connection closed.")

    elapsed = time.time() - start
    logger.info(f"Sync {'completed' if success else 'FAILED'} in {elapsed:.2f}s")
    logger.info("=" * 60)
    return success


# ── System Tray ───────────────────────────────────────────

def _make_tray_icon_image(ok=None):
    """
    Draw a small coloured circle icon:
      Grey  = never synced / idle
      Green = last sync OK
      Red   = last sync failed
      Blue  = syncing in progress
    """
    size = 64
    img  = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if ok is None:
        colour = (120, 120, 120, 255)   # grey — idle
    elif ok == "running":
        colour = (30, 120, 220, 255)    # blue — syncing
    elif ok:
        colour = (34, 180, 34, 255)     # green — success
    else:
        colour = (210, 40, 40, 255)     # red — error
    draw.ellipse([4, 4, size-4, size-4], fill=colour)
    return img


def _build_tray_menu():
    global _last_sync_time, _next_sync_time, _last_sync_ok

    status_text = (
        f"Last sync: {_last_sync_time}"
        + (" ✓" if _last_sync_ok is True else " ✗" if _last_sync_ok is False else "")
    )
    next_text = f"Next sync: {_next_sync_time}"

    return pystray.Menu(
        item(status_text,  lambda: None, enabled=False),
        item(next_text,    lambda: None, enabled=False),
        pystray.Menu.SEPARATOR,
        item("Sync Now",           _tray_sync_now),
        item("Open Log File",      _tray_open_log),
        item("Open Config",        _tray_open_config),
        pystray.Menu.SEPARATOR,
        item("Quit",               _tray_quit),
    )


def _refresh_tray():
    """Rebuild the menu and redraw the icon after a sync."""
    global _tray_icon, _last_sync_ok
    if _tray_icon:
        _tray_icon.icon = _make_tray_icon_image(_last_sync_ok)
        _tray_icon.menu = _build_tray_menu()


def _tray_sync_now(icon, menu_item=None):
    """Triggered from 'Sync Now' menu item — runs in its own thread."""
    def _do():
        global _last_sync_time, _last_sync_ok, _tray_icon
        if not _sync_lock.acquire(blocking=False):
            return   # already syncing
        try:
            if _tray_icon:
                _tray_icon.icon = _make_tray_icon_image("running")
                _tray_icon.title = "V-Saver Sync — syncing…"
            ok = run_sync()
            _last_sync_ok   = ok
            _last_sync_time = datetime.now().strftime("%H:%M:%S")
        finally:
            _sync_lock.release()
        _refresh_tray()
        if _tray_icon:
            _tray_icon.title = (
                f"V-Saver Sync — {'OK' if _last_sync_ok else 'FAILED'} at {_last_sync_time}"
            )
        _notify("Sync complete ✓" if ok else "Sync FAILED ✗",
                f"V-Saver sync finished at {_last_sync_time}.")
    threading.Thread(target=_do, daemon=True).start()


def _tray_open_log(icon=None, item=None):
    log_file = Path(load_config().get("sync", {}).get("log_file", "sync.log"))
    if not log_file.is_absolute():
        log_file = CONFIG_FILE.parent / log_file
    if sys.platform == "win32":
        os.startfile(str(log_file))
    else:
        os.system(f"xdg-open '{log_file}'")


def _tray_open_config(icon=None, item=None):
    if sys.platform == "win32":
        os.startfile(str(CONFIG_FILE))
    else:
        os.system(f"xdg-open '{CONFIG_FILE}'")


def _tray_quit(icon, item=None):
    global _stop_event
    _stop_event.set()
    icon.stop()


def _notify(title, message):
    """Show a Windows toast / balloon notification if possible."""
    try:
        if sys.platform == "win32":
            from win10toast import ToastNotifier
            ToastNotifier().show_toast(title, message, duration=4, threaded=True)
    except Exception:
        pass  # notifications are optional


def _auto_sync_loop(interval_minutes):
    """Background thread: sync every N minutes."""
    global _last_sync_time, _last_sync_ok, _next_sync_time

    while not _stop_event.is_set():
        if not _sync_lock.acquire(blocking=False):
            time.sleep(10)
            continue
        try:
            if _tray_icon:
                _tray_icon.icon  = _make_tray_icon_image("running")
                _tray_icon.title = "V-Saver Sync — syncing…"
            ok = run_sync()
            _last_sync_ok   = ok
            _last_sync_time = datetime.now().strftime("%H:%M:%S")
        except Exception:
            _last_sync_ok = False
            _last_sync_time = datetime.now().strftime("%H:%M:%S")
        finally:
            _sync_lock.release()

        _refresh_tray()
        if _tray_icon:
            _tray_icon.title = (
                f"V-Saver Sync — {'OK' if _last_sync_ok else 'FAILED'} at {_last_sync_time}"
            )
        _notify(
            "Sync complete ✓" if _last_sync_ok else "Sync FAILED ✗",
            f"Completed at {_last_sync_time}."
        )

        next_run = time.time() + interval_minutes * 60
        while time.time() < next_run and not _stop_event.is_set():
            remaining = int(next_run - time.time())
            mins, secs = divmod(remaining, 60)
            _next_sync_time = f"{mins:02d}:{secs:02d}"
            if _tray_icon:
                _tray_icon.menu = _build_tray_menu()
            time.sleep(5)

    _next_sync_time = "—"


def run_tray():
    """Launch the app in the Windows system tray with auto-sync."""
    global _tray_icon

    if not TRAY_AVAILABLE:
        print("ERROR: pystray and Pillow are required for tray mode.")
        print("Install with:  pip install pystray pillow")
        sys.exit(1)

    cfg              = load_config()
    interval_minutes = cfg.get("schedule", {}).get("interval_minutes", 30)

    t = threading.Thread(target=_auto_sync_loop, args=(interval_minutes,), daemon=True)
    t.start()

    _tray_icon = pystray.Icon(
        name  = "vsaver_sync",
        icon  = _make_tray_icon_image(None),
        title = "V-Saver Sync — starting…",
        menu  = _build_tray_menu(),
    )
    _tray_icon.run()


# ── Scheduled (headless) mode ─────────────────────────────

def run_scheduled():
    cfg    = load_config()
    logger = setup_logging(cfg)
    mins   = cfg.get("schedule", {}).get("interval_minutes", 30)
    logger.info(f"Scheduled mode: every {mins} minutes.")
    while True:
        run_sync()
        logger.info(f"Next run in {mins} minutes…")
        time.sleep(mins * 60)


# ── Window-open helper ────────────────────────────────────

def is_double_clicked():
    if sys.platform == "win32":
        try:
            import ctypes
            return ctypes.windll.kernel32.GetConsoleWindow() == 0 or \
                   os.environ.get("PROMPT") is None and os.environ.get("TERM") is None
        except Exception:
            return False
    return False


def pause_if_double_clicked():
    if is_double_clicked() or (sys.platform == "win32" and len(sys.argv) == 1):
        try:
            input("\nPress Enter to close this window...")
        except (KeyboardInterrupt, EOFError):
            pass


# ── Entry point ───────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="V-Saver Sync Tool")
    parser.add_argument("--dry-run",  action="store_true", help="Fetch but do NOT post to API")
    parser.add_argument("--schedule", action="store_true", help="Headless repeat sync (no tray)")
    parser.add_argument("--tray",     action="store_true", help="Run in Windows system tray with auto-sync")
    parser.add_argument("--table",    type=str, default=None,
                        help="acc_master | misel | acc_invmast")
    args = parser.parse_args()

    try:
        if args.tray:
            run_tray()
        elif args.schedule:
            run_scheduled()
        else:
            ok = run_sync(dry_run=args.dry_run, table=args.table)
            if not ok:
                pause_if_double_clicked()
                sys.exit(1)
    except SystemExit as e:
        if e.code != 0:
            pause_if_double_clicked()
        raise
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        pause_if_double_clicked()
        sys.exit(1)

    pause_if_double_clicked()