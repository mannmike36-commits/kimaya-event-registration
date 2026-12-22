import io
from pathlib import Path
import sqlite3
import hashlib
import hmac
import secrets
import re
from datetime import datetime, date
from urllib.parse import quote
import pandas as pd
import streamlit as st

st.set_page_config(page_title="Kimaya Ashram | Event Registration", page_icon="assets/swami.ico", layout="wide")


# ------------------------------------------------------------------------------
# Database Layer (Dual-Mode: Local SQLite in VS Code -> Layerbase MariaDB in Cloud)
# ------------------------------------------------------------------------------
def use_cloud_db() -> bool:
    try:
        return bool(st.secrets.get("DB_HOST", "").strip())
    except Exception:
        return False


def get_cloud_connection():
    import pymysql
    return pymysql.connect(
        host=st.secrets["DB_HOST"],
        port=int(st.secrets["DB_PORT"]),
        user=st.secrets["DB_USER"],
        password=st.secrets["DB_PASS"],
        database=st.secrets["DB_NAME"],
        ssl={"ssl_disabled": False},
        connect_timeout=10,
        autocommit=True,
    )


def init_local_db():
    conn = sqlite3.connect("local_events.db", check_same_thread=False)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            user_id TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS people (
            serial_no INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            contact_number TEXT NOT NULL,
            future_updates TEXT NOT NULL DEFAULT 'Interested',
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'Local Tester'
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            serial_no INTEGER PRIMARY KEY AUTOINCREMENT,
            event_date TEXT NOT NULL,
            event_name TEXT NOT NULL,
            place TEXT NOT NULL DEFAULT '',
            custom_message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS event_registrations (
            serial_no INTEGER PRIMARY KEY AUTOINCREMENT,
            event_serial_no INTEGER NOT NULL,
            event_name TEXT NOT NULL,
            event_date TEXT NOT NULL,
            person_serial_no INTEGER NOT NULL,
            full_name TEXT NOT NULL,
            contact_number TEXT NOT NULL,
            registered_at TEXT NOT NULL,
            registered_by TEXT NOT NULL,
            reg_id TEXT NOT NULL DEFAULT '',
            UNIQUE(event_serial_no, person_serial_no)
        )
        """
    )
    # Backward-compatible registration ID migration: numbering restarts for each event.
    reg_cols = {row[1] for row in cur.execute("PRAGMA table_info(event_registrations)").fetchall()}
    if "reg_id" not in reg_cols:
        cur.execute("ALTER TABLE event_registrations ADD COLUMN reg_id TEXT NOT NULL DEFAULT ''")
    rows = cur.execute("SELECT serial_no, event_serial_no, reg_id FROM event_registrations ORDER BY event_serial_no, serial_no").fetchall()
    counters = {}
    for serial_no, event_serial_no, current_reg_id in rows:
        counters[event_serial_no] = counters.get(event_serial_no, 0) + 1
        if not current_reg_id:
            cur.execute("UPDATE event_registrations SET reg_id=? WHERE serial_no=?", (f"REG-{counters[event_serial_no]:03d}", serial_no))
    # Migrate older People tables: mobile numbers are no longer unique.
    people_cols = {row[1] for row in cur.execute("PRAGMA table_info(people)").fetchall()}
    if "created_by" not in people_cols:
        cur.execute("ALTER TABLE people ADD COLUMN created_by TEXT NOT NULL DEFAULT 'Local Tester'")
    for idx in cur.execute("PRAGMA index_list(people)").fetchall():
        if idx[2]:  # unique index
            idx_cols = [r[2] for r in cur.execute(f'PRAGMA index_info("{idx[1]}")').fetchall()]
            if idx_cols == ["contact_number"]:
                cur.execute("""
                    CREATE TABLE people_new (
                        serial_no INTEGER PRIMARY KEY AUTOINCREMENT,
                        full_name TEXT NOT NULL,
                        contact_number TEXT NOT NULL,
                        future_updates TEXT NOT NULL DEFAULT 'Interested',
                        created_at TEXT NOT NULL,
                        created_by TEXT NOT NULL DEFAULT 'Local Tester'
                    )
                """)
                cur.execute("INSERT INTO people_new (serial_no, full_name, contact_number, future_updates, created_at, created_by) SELECT serial_no, full_name, contact_number, future_updates, created_at, created_by FROM people")
                cur.execute("DROP TABLE people")
                cur.execute("ALTER TABLE people_new RENAME TO people")
                break

    # A shared family mobile must not block two different people from registering.
    old_reg_unique = False
    for idx in cur.execute("PRAGMA index_list(event_registrations)").fetchall():
        if idx[2]:
            idx_cols = [r[2] for r in cur.execute(f'PRAGMA index_info("{idx[1]}")').fetchall()]
            if idx_cols == ["event_name", "event_date", "contact_number"]:
                old_reg_unique = True
                break
    if old_reg_unique:
        cur.execute("DROP INDEX IF EXISTS idx_event_reg_event_regid")
        cur.execute("""
            CREATE TABLE event_registrations_new (
                serial_no INTEGER PRIMARY KEY AUTOINCREMENT,
                event_serial_no INTEGER NOT NULL,
                event_name TEXT NOT NULL,
                event_date TEXT NOT NULL,
                person_serial_no INTEGER NOT NULL,
                full_name TEXT NOT NULL,
                contact_number TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                registered_by TEXT NOT NULL,
                reg_id TEXT NOT NULL DEFAULT '',
                UNIQUE(event_serial_no, person_serial_no)
            )
        """)
        cur.execute("INSERT INTO event_registrations_new (serial_no, event_serial_no, event_name, event_date, person_serial_no, full_name, contact_number, registered_at, registered_by, reg_id) SELECT serial_no, event_serial_no, event_name, event_date, person_serial_no, full_name, contact_number, registered_at, registered_by, reg_id FROM event_registrations")
        cur.execute("DROP TABLE event_registrations")
        cur.execute("ALTER TABLE event_registrations_new RENAME TO event_registrations")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_event_reg_event_regid ON event_registrations(event_serial_no, reg_id)")

    cur.execute("SELECT COUNT(*) FROM users")
    if cur.fetchone()[0] == 0:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "INSERT INTO users (name, user_id, password, role, created_at) VALUES (?, ?, ?, ?, ?)",
            ("Administrator", "admin", "admin123", "Master", now_str),
        )
    cur.execute("SELECT COUNT(*) FROM users WHERE role = 'Master'")
    if cur.fetchone()[0] == 0:
        cur.execute("UPDATE users SET role='Master' WHERE id=(SELECT id FROM users ORDER BY id LIMIT 1)")
    conn.commit()
    conn.close()


def init_cloud_db():
    conn = get_cloud_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS `users` (
                    `id` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `name` VARCHAR(150) NOT NULL,
                    `user_id` VARCHAR(100) NOT NULL UNIQUE,
                    `password` VARCHAR(150) NOT NULL,
                    `role` VARCHAR(50) NOT NULL,
                    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS `people` (
                    `serial_no` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `full_name` VARCHAR(150) NOT NULL,
                    `contact_number` VARCHAR(20) NOT NULL,
                    `future_updates` VARCHAR(30) NOT NULL DEFAULT 'Interested',
                    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    `created_by` VARCHAR(150) NOT NULL DEFAULT 'Local Tester'
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS `events` (
                    `serial_no` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `event_date` VARCHAR(30) NOT NULL,
                    `event_name` VARCHAR(150) NOT NULL,
                    `place` VARCHAR(255) NOT NULL DEFAULT '',
                    `custom_message` TEXT NOT NULL,
                    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    `created_by` VARCHAR(150) NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS `event_registrations` (
                    `serial_no` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `event_serial_no` INT NOT NULL,
                    `event_name` VARCHAR(150) NOT NULL,
                    `event_date` VARCHAR(30) NOT NULL,
                    `person_serial_no` INT NOT NULL,
                    `full_name` VARCHAR(150) NOT NULL,
                    `contact_number` VARCHAR(20) NOT NULL,
                    `registered_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    `registered_by` VARCHAR(150) NOT NULL,
                    `reg_id` VARCHAR(20) NOT NULL DEFAULT '',
                    UNIQUE KEY `uniq_ev_person` (`event_serial_no`, `person_serial_no`)
                )
                """
            )
            # Backward-compatible registration ID migration for existing cloud databases.
            cur.execute("SHOW COLUMNS FROM `event_registrations` LIKE 'reg_id'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE `event_registrations` ADD COLUMN `reg_id` VARCHAR(20) NOT NULL DEFAULT ''")
            cur.execute("SELECT `serial_no`, `event_serial_no`, `reg_id` FROM `event_registrations` ORDER BY `event_serial_no`, `serial_no`")
            rows = cur.fetchall()
            counters = {}
            for serial_no, event_serial_no, current_reg_id in rows:
                counters[event_serial_no] = counters.get(event_serial_no, 0) + 1
                if not current_reg_id:
                    cur.execute("UPDATE `event_registrations` SET `reg_id`=%s WHERE `serial_no`=%s", (f"REG-{counters[event_serial_no]:03d}", serial_no))
            cur.execute("SHOW INDEX FROM `event_registrations` WHERE Key_name = 'idx_event_reg_event_regid'")
            if not cur.fetchone():
                cur.execute("CREATE UNIQUE INDEX `idx_event_reg_event_regid` ON `event_registrations` (`event_serial_no`, `reg_id`)")

            # Remove any legacy UNIQUE index on people.contact_number.
            cur.execute("SHOW INDEX FROM `people`")
            people_indexes = {}
            for row in cur.fetchall():
                key_name, non_unique, seq, col_name = row[2], row[1], row[3], row[4]
                people_indexes.setdefault(key_name, {"unique": non_unique == 0, "cols": []})["cols"].append((seq, col_name))
            for key_name, meta in people_indexes.items():
                cols = [c for _, c in sorted(meta["cols"])]
                if key_name != "PRIMARY" and meta["unique"] and cols == ["contact_number"]:
                    cur.execute(f"ALTER TABLE `people` DROP INDEX `{key_name}`")

            # Replace the legacy event/mobile uniqueness rule with event/person uniqueness.
            cur.execute("SHOW INDEX FROM `event_registrations`")
            reg_indexes = {}
            for row in cur.fetchall():
                key_name, non_unique, seq, col_name = row[2], row[1], row[3], row[4]
                reg_indexes.setdefault(key_name, {"unique": non_unique == 0, "cols": []})["cols"].append((seq, col_name))
            has_person_unique = False
            for key_name, meta in reg_indexes.items():
                cols = [c for _, c in sorted(meta["cols"])]
                if key_name != "PRIMARY" and meta["unique"] and cols == ["event_serial_no", "person_serial_no"]:
                    has_person_unique = True
                if key_name != "PRIMARY" and meta["unique"] and cols == ["event_name", "event_date", "contact_number"]:
                    cur.execute(f"ALTER TABLE `event_registrations` DROP INDEX `{key_name}`")
            if not has_person_unique:
                cur.execute("CREATE UNIQUE INDEX `uniq_ev_person` ON `event_registrations` (`event_serial_no`, `person_serial_no`)")

            cur.execute("SELECT COUNT(*) FROM `users`")
            if cur.fetchone()[0] == 0:
                cur.execute(
                    "INSERT INTO `users` (`name`, `user_id`, `password`, `role`) VALUES (%s, %s, %s, %s)",
                    ("Administrator", "admin", "admin123", "Master"),
                )
            cur.execute("SELECT COUNT(*) FROM `users` WHERE `role`='Master'")
            if cur.fetchone()[0] == 0:
                cur.execute("UPDATE `users` SET `role`='Master' ORDER BY `id` ASC LIMIT 1")
    finally:
        conn.close()


if "db_initialized" not in st.session_state:
    if use_cloud_db():
        init_cloud_db()
    else:
        init_local_db()
    st.session_state["db_initialized"] = True
    # Backward-compatible migration for databases created before event places were added.
    if use_cloud_db():
        conn = get_cloud_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW COLUMNS FROM `events` LIKE 'place'")
                if not cur.fetchone():
                    cur.execute("ALTER TABLE `events` ADD COLUMN `place` VARCHAR(255) NOT NULL DEFAULT '' AFTER `event_name`")
                cur.execute("SHOW COLUMNS FROM `people` LIKE 'created_by'")
                if not cur.fetchone():
                    cur.execute("ALTER TABLE `people` ADD COLUMN `created_by` VARCHAR(150) NOT NULL DEFAULT 'Local Tester'")
        finally:
            conn.close()
    else:
        conn = sqlite3.connect("local_events.db", check_same_thread=False)
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(events)")
        if "place" not in [row[1] for row in cur.fetchall()]:
            cur.execute("ALTER TABLE events ADD COLUMN place TEXT NOT NULL DEFAULT ''")
        cur.execute("PRAGMA table_info(people)")
        if "created_by" not in [row[1] for row in cur.fetchall()]:
            cur.execute("ALTER TABLE people ADD COLUMN created_by TEXT NOT NULL DEFAULT 'Local Tester'")
        conn.commit()
        conn.close()


# ------------------------------------------------------------------------------
# Helper Functions
# ------------------------------------------------------------------------------
def clean_phone(mobile: str) -> str:
    digits = "".join(filter(str.isdigit, str(mobile)))
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits


def format_wa_phone(mobile: str) -> str:
    digits = "".join(filter(str.isdigit, str(mobile)))
    if len(digits) == 10:
        return "91" + digits
    return digits


def format_display_date(value) -> str:
    """Format dates consistently for all user-facing displays."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.strftime("%d %b %Y")
    raw = str(value).strip()
    if not raw or raw.lower() in {"nat", "none", "nan"}:
        return ""
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw[:19], fmt).strftime("%d %b %Y")
        except ValueError:
            continue
    try:
        parsed = pd.to_datetime(raw, errors="raise")
        return parsed.strftime("%d %b %Y")
    except Exception:
        return raw


def format_display_datetime(value) -> str:
    if value is None or str(value).strip().lower() in {"", "nat", "none", "nan"}:
        return ""
    try:
        parsed = pd.to_datetime(value, errors="raise")
        return parsed.strftime("%d %b %Y, %I:%M %p")
    except Exception:
        return str(value)


def format_dates_for_display(df: pd.DataFrame) -> pd.DataFrame:
    """Return a display/export copy; database values remain ISO formatted."""
    view = df.copy()
    for col in view.columns:
        name = str(col).lower()
        if name in {"event_date", "date"}:
            view[col] = view[col].map(format_display_date)
        elif name.endswith("_at") or name in {"created_at", "registered_at"}:
            view[col] = view[col].map(format_display_datetime)
    return view


def next_event_reg_id(event_serial_no: int) -> str:
    """Return the next REG-### sequence for this event only."""
    df = query_df(
        "SELECT COUNT(*) AS total FROM event_registrations WHERE event_serial_no = ?",
        "SELECT COUNT(*) AS total FROM `event_registrations` WHERE `event_serial_no` = %s",
        (int(event_serial_no),),
        (int(event_serial_no),),
    )
    next_number = int(df.iloc[0]["total"]) + 1 if not df.empty else 1
    return f"REG-{next_number:03d}"


def build_whatsapp_url(
    mobile: str,
    name: str,
    event_name: str,
    event_date: str,
    reg_no: str,
    custom_template: str,
) -> str:
    wa_num = format_wa_phone(mobile)
    try:
        msg = custom_template.format(
            name=name,
            event=event_name,
            date=event_date,
            reg_id=str(reg_no),
            mobile=mobile,
        )
    except Exception:
        msg = (
            f"Hello {name}! Your registration ({reg_no}) "
            f"for {event_name} on {event_date} is confirmed. {custom_template}"
        )
    return f"https://wa.me/{wa_num}?text={quote(msg)}"


def to_excel_bytes(df: pd.DataFrame, sheet_name: str = "Sheet1") -> bytes:
    output = io.BytesIO()
    export_df = format_dates_for_display(df)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name=sheet_name)
    return output.getvalue()


def query_df(
    sql_local: str,
    sql_cloud: str = None,
    params_local: tuple = (),
    params_cloud: tuple = None,
) -> pd.DataFrame:
    """Run a read query against SQLite or MariaDB with optional bound parameters."""
    if use_cloud_db():
        conn = get_cloud_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    sql_cloud or sql_local,
                    params_cloud if params_cloud is not None else params_local,
                )
                rows = cur.fetchall()
                cols = [d[0] for d in cur.description]
            return pd.DataFrame(rows, columns=cols)
        finally:
            conn.close()
    else:
        conn = sqlite3.connect("local_events.db", check_same_thread=False)
        try:
            return pd.read_sql_query(sql_local, conn, params=params_local)
        finally:
            conn.close()


def execute_write(
    sql_local: str,
    params_local: tuple,
    sql_cloud: str = None,
    params_cloud: tuple = None,
) -> int:
    if use_cloud_db():
        conn = get_cloud_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    sql_cloud or sql_local,
                    params_cloud if params_cloud is not None else params_local,
                )
                return cur.lastrowid
        finally:
            conn.close()
    else:
        conn = sqlite3.connect("local_events.db", check_same_thread=False)
        try:
            cur = conn.execute(sql_local, params_local)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()



# ------------------------------------------------------------------------------
# Authentication and user management
# ------------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 310000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if str(stored).startswith("pbkdf2_sha256$"):
        try:
            _, salt, expected = str(stored).split("$", 2)
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 310000).hex()
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    # Existing installations stored plain-text passwords. Accept once, then upgrade on login.
    return hmac.compare_digest(str(stored), str(password))


def find_login_user(login_name: str):
    if use_cloud_db():
        conn = get_cloud_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name, user_id, password, role FROM `users` WHERE LOWER(name)=LOWER(%s) OR LOWER(user_id)=LOWER(%s) LIMIT 1", (login_name.strip(), login_name.strip()))
                row = cur.fetchone()
            return None if not row else dict(zip(["id", "name", "user_id", "password", "role"], row))
        finally:
            conn.close()
    conn = sqlite3.connect("local_events.db", check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT id, name, user_id, password, role FROM users WHERE LOWER(name)=LOWER(?) OR LOWER(user_id)=LOWER(?) LIMIT 1", (login_name.strip(), login_name.strip())).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_user_password(user_id: int, password_hash: str):
    execute_write("UPDATE users SET password=? WHERE id=?", (password_hash, int(user_id)), "UPDATE `users` SET `password`=%s WHERE `id`=%s", (password_hash, int(user_id)))


def user_login_id(name: str, exclude_id=None) -> str:
    base = re.sub(r"[^a-zA-Z0-9._-]+", ".", name.strip()).strip(".-_").lower() or "user"
    candidate = base
    suffix = 1
    while True:
        exclusion_local = f" AND id<>{int(exclude_id)}" if exclude_id is not None else ""
        exclusion_cloud = f" AND `id`<>{int(exclude_id)}" if exclude_id is not None else ""
        found = query_df("SELECT id FROM users WHERE LOWER(user_id)=LOWER('" + candidate.replace("'", "''") + "')" + exclusion_local, "SELECT `id` FROM `users` WHERE LOWER(`user_id`)=LOWER('" + candidate.replace("'", "''") + "')" + exclusion_cloud)
        if found.empty:
            break
        suffix += 1
        candidate = f"{base}{suffix}"
    return candidate


def count_masters(exclude_id=None) -> int:
    if exclude_id is None:
        df = query_df("SELECT COUNT(*) AS n FROM users WHERE role='Master'", "SELECT COUNT(*) AS n FROM `users` WHERE `role`='Master'")
    else:
        df = query_df(f"SELECT COUNT(*) AS n FROM users WHERE role='Master' AND id<>{int(exclude_id)}", f"SELECT COUNT(*) AS n FROM `users` WHERE `role`='Master' AND id<>{int(exclude_id)}")
    return int(df.iloc[0]["n"]) if not df.empty else 0


@st.dialog("User details", width="medium")
def user_action_dialog(user_id: int, mode: str):
    df = query_df(f"SELECT id, name, user_id, role FROM users WHERE id={int(user_id)}", f"SELECT `id`, `name`, `user_id`, `role` FROM `users` WHERE `id`={int(user_id)}")
    if df.empty:
        st.warning("This user is no longer available.")
        return
    rec = df.iloc[0].to_dict()
    st.subheader(f"{mode} User")
    if mode == "View":
        st.write(f"**Name:** {rec['name']}")
        st.write(f"**Role:** {rec['role']}")
        st.write(f"**Login ID:** `{rec['user_id']}`")
        st.write("**Password:** Stored securely and cannot be viewed.")
        return
    if mode == "Delete":
        if int(rec["id"]) == int(st.session_state.auth_user["id"]):
            st.error("You cannot delete the account currently signed in.")
            return
        if rec["role"] == "Master" and count_masters(exclude_id=int(user_id)) == 0:
            st.error("The last Master account cannot be deleted.")
            return
        st.warning(f"Delete user **{rec['name']}**? This cannot be undone.")
        if st.button("Confirm Delete", type="primary", use_container_width=True, key=f"user_delete_confirm_{user_id}"):
            execute_write("DELETE FROM users WHERE id=?", (int(user_id),), "DELETE FROM `users` WHERE `id`=%s", (int(user_id),))
            st.rerun()
        return
    with st.form(f"user_edit_form_{user_id}"):
        name = st.text_input("Name *", value=str(rec["name"]))
        role = st.selectbox("Role *", ["Master", "Admin", "Registration"], index=["Master", "Admin", "Registration"].index(rec["role"]))
        new_password = st.text_input("New Password", type="password", help="Leave blank to keep the current password.")
        submitted = st.form_submit_button("Save Changes", type="primary", use_container_width=True)
        if submitted:
            name = name.strip()
            if not name:
                st.error("Name is required.")
            elif rec["role"] == "Master" and role != "Master" and count_masters(exclude_id=int(user_id)) == 0:
                st.error("At least one Master account must remain.")
            elif int(user_id) == int(st.session_state.auth_user["id"]) and role != rec["role"]:
                st.error("You cannot change your own role while signed in.")
            else:
                duplicate = query_df("SELECT id FROM users WHERE LOWER(name)=LOWER('" + name.replace("'", "''") + f"') AND id<>{int(user_id)}", "SELECT `id` FROM `users` WHERE LOWER(`name`)=LOWER('" + name.replace("'", "''") + f"') AND `id`<>{int(user_id)}")
                if not duplicate.empty:
                    st.error("Another user already has this name.")
                else:
                    if new_password and len(new_password) < 8:
                        st.error("Password must contain at least 8 characters.")
                        return
                    new_login = user_login_id(name, exclude_id=int(user_id)) if name.lower() != str(rec["name"]).lower() else str(rec["user_id"])
                    execute_write("UPDATE users SET name=?, user_id=?, role=? WHERE id=?", (name, new_login, role, int(user_id)), "UPDATE `users` SET `name`=%s, `user_id`=%s, `role`=%s WHERE `id`=%s", (name, new_login, role, int(user_id)))
                    if new_password:
                        update_user_password(int(user_id), hash_password(new_password))
                    st.success("User updated.")
                    if int(user_id) == int(st.session_state.auth_user["id"]):
                        st.session_state.auth_user["name"] = name
                        st.session_state.auth_user["user_id"] = new_login
                        st.session_state.auth_user["role"] = role
                    st.rerun()


@st.dialog("Add New Person", width="medium")
def add_person_dialog():
    with st.form("registration_add_person_form", clear_on_submit=True):
        name = st.text_input("Full Name *")
        mobile = st.text_input("Contact Number *", max_chars=15)
        updates = st.selectbox("Future Updates", ["Interested", "Not interested"])
        submitted = st.form_submit_button("Save Person", type="primary", use_container_width=True)
        if submitted:
            clean_mobile = clean_phone(mobile)
            if not name.strip() or len(clean_mobile) != 10:
                st.error("Enter a name and valid 10-digit mobile number.")
            else:
                try:
                    creator = st.session_state.auth_user["name"]
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    execute_write("INSERT INTO people (full_name, contact_number, future_updates, created_at, created_by) VALUES (?, ?, ?, ?, ?)", (name.strip(), clean_mobile, updates, now, creator), "INSERT INTO `people` (`full_name`, `contact_number`, `future_updates`, `created_by`) VALUES (%s, %s, %s, %s)", (name.strip(), clean_mobile, updates, creator))
                    st.success("Person added to the directory. Select them for registration.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Unable to add person: {exc}")


# Per-record actions shared by People, Events and Registration Log.
def _get_record(kind, record_id):
    queries = {
        "person": ("SELECT * FROM people WHERE serial_no = ?", "SELECT * FROM `people` WHERE `serial_no` = %s"),
        "event": ("SELECT * FROM events WHERE serial_no = ?", "SELECT * FROM `events` WHERE `serial_no` = %s"),
        "registration": ("SELECT * FROM event_registrations WHERE serial_no = ?", "SELECT * FROM `event_registrations` WHERE `serial_no` = %s"),
    }
    local, cloud = queries[kind]
    df = query_df(local.replace("?", str(int(record_id))), cloud.replace("%s", str(int(record_id))))
    return None if df.empty else df.iloc[0].to_dict()


@st.dialog("Record details", width="large")
def record_action_dialog(kind, record_id, mode):
    rec = _get_record(kind, record_id)
    if not rec:
        st.warning("This record is no longer available.")
        return
    names = {"person": "Person", "event": "Event", "registration": "Registration"}
    st.subheader(f"{mode} {names[kind]} · #{record_id}")
    if mode == "View":
        for key, value in rec.items():
            if key in ("event_date", "date"):
                value = format_display_date(value)
            elif key in ("created_at", "registered_at"):
                value = format_display_datetime(value)
            st.markdown(f"**{key.replace('_', ' ').title()}**  \n{value if value not in (None, '') else '—'}")
        return
    if mode == "Delete":
        st.warning("This action cannot be undone.")
        if kind == "person":
            st.caption("The person's event registrations will also be deleted.")
        elif kind == "event":
            st.caption("All registrations linked to this event will also be deleted.")
        if st.button("Confirm Delete", type="primary", use_container_width=True, key=f"confirm_delete_{kind}_{record_id}"):
            if kind == "person":
                execute_write("DELETE FROM event_registrations WHERE person_serial_no = ?", (int(record_id),), "DELETE FROM `event_registrations` WHERE `person_serial_no` = %s", (int(record_id),))
                execute_write("DELETE FROM people WHERE serial_no = ?", (int(record_id),), "DELETE FROM `people` WHERE `serial_no` = %s", (int(record_id),))
            elif kind == "event":
                execute_write("DELETE FROM event_registrations WHERE event_serial_no = ?", (int(record_id),), "DELETE FROM `event_registrations` WHERE `event_serial_no` = %s", (int(record_id),))
                execute_write("DELETE FROM events WHERE serial_no = ?", (int(record_id),), "DELETE FROM `events` WHERE `serial_no` = %s", (int(record_id),))
            else:
                execute_write("DELETE FROM event_registrations WHERE serial_no = ?", (int(record_id),), "DELETE FROM `event_registrations` WHERE `serial_no` = %s", (int(record_id),))
            st.success(f"{names[kind]} deleted.")
            st.rerun()
        return

    with st.form(f"edit_{kind}_{record_id}"):
        if kind == "person":
            name = st.text_input("Full Name", value=str(rec.get("full_name", "")))
            mobile = st.text_input("Contact Number", value=str(rec.get("contact_number", "")))
            updates = st.selectbox("Future Updates", ["Interested", "Not interested"], index=0 if rec.get("future_updates") == "Interested" else 1)
            submitted = st.form_submit_button("Save", type="primary", use_container_width=True)
            if submitted:
                mobile = clean_phone(mobile)
                if not name.strip() or len(mobile) != 10:
                    st.error("Enter a name and valid 10-digit contact number.")
                else:
                    execute_write("UPDATE people SET full_name = ?, contact_number = ?, future_updates = ? WHERE serial_no = ?", (name.strip(), mobile, updates, int(record_id)), "UPDATE `people` SET `full_name`=%s, `contact_number`=%s, `future_updates`=%s WHERE `serial_no`=%s", (name.strip(), mobile, updates, int(record_id)))
                    st.success("Person updated.")
                    st.rerun()
        elif kind == "event":
            name = st.text_input("Event Name", value=str(rec.get("event_name", "")))
            place = st.text_input("Place", value=str(rec.get("place", "")))
            try:
                event_day = datetime.strptime(str(rec.get("event_date", ""))[:10], "%Y-%m-%d").date()
            except Exception:
                event_day = date.today()
            event_day = st.date_input("Event Date", value=event_day, format="DD/MM/YYYY")
            message = st.text_area("Custom WhatsApp Message", value=str(rec.get("custom_message", "")))
            submitted = st.form_submit_button("Save", type="primary", use_container_width=True)
            if submitted:
                if not name.strip() or not place.strip() or not message.strip():
                    st.error("Event Name, Place and message are required.")
                else:
                    day = event_day.strftime("%Y-%m-%d")
                    execute_write("UPDATE events SET event_name=?, event_date=?, place=?, custom_message=? WHERE serial_no=?", (name.strip(), day, place.strip(), message.strip(), int(record_id)), "UPDATE `events` SET `event_name`=%s, `event_date`=%s, `place`=%s, `custom_message`=%s WHERE `serial_no`=%s", (name.strip(), day, place.strip(), message.strip(), int(record_id)))
                    execute_write("UPDATE event_registrations SET event_name=?, event_date=? WHERE event_serial_no=?", (name.strip(), day, int(record_id)), "UPDATE `event_registrations` SET `event_name`=%s, `event_date`=%s WHERE `event_serial_no`=%s", (name.strip(), day, int(record_id)))
                    st.success("Event updated.")
                    st.rerun()
        else:
            name = st.text_input("Full Name", value=str(rec.get("full_name", "")))
            mobile = st.text_input("Contact Number", value=str(rec.get("contact_number", "")))
            submitted = st.form_submit_button("Save", type="primary", use_container_width=True)
            if submitted:
                mobile = clean_phone(mobile)
                if not name.strip() or len(mobile) < 10:
                    st.error("Enter a name and valid 10-digit contact number.")
                else:
                    execute_write("UPDATE event_registrations SET full_name=?, contact_number=? WHERE serial_no=?", (name.strip(), mobile, int(record_id)), "UPDATE `event_registrations` SET `full_name`=%s, `contact_number`=%s WHERE `serial_no`=%s", (name.strip(), mobile, int(record_id)))
                    st.success("Registration updated.")
                    st.rerun()


def render_record_actions(df, kind):
    if df.empty:
        st.info("No records to display.")
        return
    for _, row in df.iterrows():
        record_id = int(row["serial_no"])
        cols = st.columns([5, 1, 1, 1])
        with cols[0]:
            if kind == "person":
                summary = f"**{row.get('full_name', '')}** · {row.get('contact_number', '')} · {row.get('future_updates', '')}"
            elif kind == "event":
                summary = f"**{row.get('event_name', '')}** · {format_display_date(row.get('event_date', ''))} · {row.get('place', '') or 'Place not specified'}"
            else:
                summary = f"**{row.get('full_name', '')}** · {row.get('contact_number', '')} · {row.get('event_name', '')} · {format_display_date(row.get('event_date', ''))}"
            st.markdown(summary)
        with cols[1]:
            if st.button("View", key=f"view_{kind}_{record_id}", use_container_width=True):
                record_action_dialog(kind, record_id, "View")
        with cols[2]:
            if st.button("Edit", key=f"editbtn_{kind}_{record_id}", use_container_width=True, disabled=False):
                record_action_dialog(kind, record_id, "Edit")
        with cols[3]:
            if st.button("Delete", key=f"del_{kind}_{record_id}", use_container_width=True):
                record_action_dialog(kind, record_id, "Delete")
        st.divider()

# ------------------------------------------------------------------------------
# KIMAYA ASHRAM — EVENT REGISTRATION INTERFACE
# ------------------------------------------------------------------------------
# Login is required for every application page. The seeded initial password must be changed before entry.
if "pending_password_change" in st.session_state:
    pending = st.session_state.pending_password_change
    st.markdown("<div class='ka-page-title'>Set a New Password</div>", unsafe_allow_html=True)
    st.info("For security, the initial administrator password must be replaced before continuing.")
    with st.form("mandatory_password_change_form"):
        first_password = st.text_input("New Password", type="password")
        confirm_password = st.text_input("Confirm New Password", type="password")
        change_submit = st.form_submit_button("Save New Password", type="primary", use_container_width=True)
    if change_submit:
        if len(first_password) < 8:
            st.error("Use a password with at least 8 characters.")
        elif first_password != confirm_password:
            st.error("The passwords do not match.")
        else:
            update_user_password(int(pending["id"]), hash_password(first_password))
            st.session_state.auth_user = pending
            st.session_state.pop("pending_password_change", None)
            st.rerun()
    st.stop()

if "auth_user" not in st.session_state:
    st.markdown("<div class='ka-page-title'>Sign in</div>", unsafe_allow_html=True)
    st.caption("Kimaya Ashram · Event Registration")
    with st.form("login_form"):
        login_name = st.text_input("Name / Login ID")
        login_password = st.text_input("Password", type="password")
        login_submit = st.form_submit_button("Sign in", type="primary", use_container_width=True)
    if login_submit:
        account = find_login_user(login_name)
        if account and verify_password(login_password, account["password"]):
            if str(account["user_id"]).lower() == "admin" and str(account["password"]) == "admin123":
                st.session_state.pending_password_change = {"id": int(account["id"]), "name": account["name"], "user_id": account["user_id"], "role": account["role"]}
                st.rerun()
            if not str(account["password"]).startswith("pbkdf2_sha256$"):
                update_user_password(int(account["id"]), hash_password(login_password))
            st.session_state.auth_user = {"id": int(account["id"]), "name": account["name"], "user_id": account["user_id"], "role": account["role"]}
            st.rerun()
        else:
            st.error("Invalid name/login ID or password.")
    st.stop()

# Re-read the account on each Streamlit rerun so role changes/deletions take effect promptly.
if "auth_user" in st.session_state:
    signed_id = int(st.session_state.auth_user["id"])
    fresh_user = query_df(f"SELECT id, name, user_id, role FROM users WHERE id={signed_id}", f"SELECT `id`, `name`, `user_id`, `role` FROM `users` WHERE `id`={signed_id}")
    if fresh_user.empty:
        st.session_state.pop("auth_user", None)
        st.warning("This account is no longer active. Sign in again.")
        st.stop()
    st.session_state.auth_user = fresh_user.iloc[0].to_dict()

user = st.session_state.auth_user
is_admin = user["role"] in ("Master", "Admin")
is_registration = user["role"] == "Registration"

APP_DIR = Path(__file__).resolve().parent
LOGO_PATH = APP_DIR / "assets" / "swami.ico"

# Restrained, responsive styling using Kimaya Ashram forest-green and neutral tones.
st.markdown(
    """
    <style>
    :root {
      --ka-forest: #214b3d;
      --ka-forest-hover: #17392f;
      --ka-bg: #f7f8f6;
      --ka-paper: #ffffff;
      --ka-ink: #27352e;
      --ka-muted: #6f7b73;
      --ka-line: #e2e8e2;
    }
    .stApp { background:var(--ka-bg); color:var(--ka-ink); }
    [data-testid="stHeader"] { background:rgba(247,248,246,.96); }
    .block-container { max-width:1320px; padding:1.35rem clamp(1rem,3vw,2.25rem) 2.5rem; }
    .ka-page-title { color:var(--ka-forest); font-size:1.65rem; font-weight:720; letter-spacing:-.03em; margin:0 0 1.25rem; padding-bottom:.85rem; border-bottom:1px solid var(--ka-line); }
    .ka-brand-name { color:var(--ka-forest); font-size:1.22rem; font-weight:760; letter-spacing:-.02em; line-height:1.1; }
    .ka-brand-sub { color:var(--ka-muted); font-size:.78rem; margin-top:.3rem; }
    h1,h2,h3 { color:var(--ka-forest) !important; letter-spacing:-.02em; }
    h2 { font-size:1.28rem !important; }
    h3 { font-size:1.05rem !important; }
    div[data-testid="stForm"], div[data-testid="stExpander"] { background:var(--ka-paper); border:1px solid var(--ka-line); border-radius:.7rem; padding:1rem; }
    div[data-testid="stForm"] { padding:1.15rem; }
    div.stButton > button, div.stDownloadButton > button, div.stFormSubmitButton > button, a[data-testid="stLinkButton"] { min-height:2.45rem; border-radius:.5rem; font-weight:600; white-space:normal; width:100%; }
    div[data-testid="stButton"] button[kind="primary"], div[data-testid="stFormSubmitButton"] button[kind="primary"], a[data-testid="stLinkButton"][kind="primary"] { background:var(--ka-forest) !important; border-color:var(--ka-forest) !important; color:#fff !important; }
    div[data-testid="stButton"] button[kind="primary"]:hover, div[data-testid="stFormSubmitButton"] button[kind="primary"]:hover { background:var(--ka-forest-hover) !important; border-color:var(--ka-forest-hover) !important; }
    input, textarea, div[data-baseweb="select"] > div { border-radius:.45rem !important; }
    div[data-testid="stDataFrame"] { border:1px solid var(--ka-line); border-radius:.65rem; overflow:hidden; }
    div[data-testid="stCaptionContainer"] { color:var(--ka-muted); }
    [data-testid="stSidebar"] { background:#f0f3ef; border-right:1px solid #e0e6df; }
    [data-testid="stSidebar"] > div:first-child { padding-top:1rem; }
    .ka-sidebar-brand { text-align:left; padding:.25rem .35rem .8rem; }
    .ka-sidebar-brand img { border-radius:.55rem; }
    [data-testid="stSidebar"] div[role="radiogroup"] { gap:.35rem; }
    [data-testid="stSidebar"] div[role="radiogroup"] label { border-radius:.5rem; padding:.5rem .6rem; min-height:2.7rem; border:1px solid transparent; color:#29483b; font-weight:600; background:transparent; transition:background .15s ease,border-color .15s ease; }
    [data-testid="stSidebar"] div[role="radiogroup"] label:hover { background:#e5ece5; border-color:#d5e0d5; }
    [data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) { background:#dce8dd; border-color:#cbd9cc; color:#173d33; }
    [data-testid="stSidebar"] div[role="radiogroup"] label p { font-size:.94rem; font-weight:650; }
    @media(max-width:768px) {
      .block-container { padding:.8rem .8rem 2rem; }
      div[data-testid="stHorizontalBlock"] { flex-wrap:wrap; gap:.6rem; }
      div[data-testid="stHorizontalBlock"] > div { min-width:min(100%,240px); flex:1 1 100%; }
      div[data-testid="stForm"] { padding:.8rem; }
      div[data-testid="stDataFrame"] { overflow-x:auto; }
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Primary navigation and brand identity.
with st.sidebar:
    st.markdown("<div class='ka-sidebar-brand'>", unsafe_allow_html=True)
    if LOGO_PATH.exists():
        st.image(str(LOGO_PATH), width=78)
    st.markdown(
        "<div class='ka-brand-name'>Kimaya Ashram</div>"
        "<div class='ka-brand-sub'>Event Registration</div></div>",
        unsafe_allow_html=True,
    )
    st.divider()
    st.caption(f"{user['name']} · {user['role']}")
    allowed_tabs = ["Registrations"] if is_registration else ["People", "Events", "Registrations", "Users"]
    selected_tab = st.radio("Navigation", allowed_tabs, label_visibility="collapsed", key="main_navigation")
    if st.button("Sign out", use_container_width=True):
        st.session_state.pop("auth_user", None)
        st.rerun()

# Keep the existing page logic intact while showing only the selected section.
tab_map = {label: (st.container() if label == selected_tab else st.empty()) for label in allowed_tabs}


# ==============================================================================
# TAB 1: REGISTER A PERSON (Admin & Registrar)
# ==============================================================================
if selected_tab == "People":
    with tab_map["People"]:
        st.markdown("<div class='ka-page-title'>People</div>", unsafe_allow_html=True)
        st.subheader("Register a Person")

        with st.form("register_person_form", clear_on_submit=True):
            c1, c2, c3 = st.columns([2, 2, 1.5])
            with c1:
                p_name = st.text_input("Full Name *", placeholder="Enter full name")
            with c2:
                p_mobile = st.text_input(
                    "Contact Number *", placeholder="10-digit mobile number", max_chars=15
                )
            with c3:
                p_updates = st.selectbox(
                    "Future Updates *", ["Interested", "Not interested"]
                )

            save_person = st.form_submit_button(
                "Save Person", type="primary", use_container_width=True
            )
            if save_person:
                clean_name = p_name.strip()
                clean_mob = clean_phone(p_mobile)
                if not clean_name:
                    st.error("Full Name is required.")
                elif len(clean_mob) != 10:
                    st.error("Please enter a valid 10-digit Contact Number.")
                else:
                    try:
                        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        creator = user["name"]
                        new_sr = execute_write(
                            "INSERT INTO people (full_name, contact_number, future_updates, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
                            (clean_name, clean_mob, p_updates, now_str, creator),
                            "INSERT INTO `people` (`full_name`, `contact_number`, `future_updates`, `created_by`) VALUES (%s, %s, %s, %s)",
                            (clean_name, clean_mob, p_updates, creator),
                        )
                        st.success(
                            f"Person registered! Serial No: **{new_sr}** | Name: **{clean_name}** ({clean_mob})"
                        )
                    except Exception as exc:
                        st.error(f"Error saving person: {exc}")

        df_people = query_df(
            "SELECT serial_no, full_name, contact_number, future_updates, created_at, created_by FROM people ORDER BY serial_no DESC",
            "SELECT `serial_no`, `full_name`, `contact_number`, `future_updates`, `created_at`, `created_by` FROM `people` ORDER BY `serial_no` DESC",
        )

        st.markdown("### People Directory")
        search_p = st.text_input(
            "Search People by Name or Contact Number", key="search_people"
        )
        if search_p and not df_people.empty:
            df_people_view = df_people[
                df_people["full_name"]
                .astype(str)
                .str.contains(search_p, case=False, na=False)
                | df_people["contact_number"]
                .astype(str)
                .str.contains(search_p, case=False, na=False)
            ]
        else:
            df_people_view = df_people

        render_record_actions(df_people_view, "person")

        if is_admin:
            st.markdown("---")
            ex_col, im_col = st.columns(2)
            with ex_col:
                st.download_button(
                    "Export",
                    data=to_excel_bytes(df_people, "People"),
                    file_name="people_directory.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
            with im_col:
                up_people = st.file_uploader(
                    "Import", type=["xlsx"], key="imp_people", label_visibility="collapsed"
                )
                if up_people is not None:
                    if st.button("Import", key="btn_imp_people", type="secondary", use_container_width=True):
                        try:
                            imp_df = pd.read_excel(up_people)
                            added, skipped = 0, 0
                            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            creator = user["name"]
                            for _, r in imp_df.iterrows():
                                nm = str(r.get("full_name", "")).strip()
                                mb = clean_phone(str(r.get("contact_number", "")))
                                fu = str(r.get("future_updates", "Interested")).strip()
                                if fu not in ("Interested", "Not interested"):
                                    fu = "Interested"
                                if nm and len(mb) >= 10:
                                    try:
                                        execute_write(
                                            "INSERT INTO people (full_name, contact_number, future_updates, created_at, created_by) VALUES (?, ?, ?, ?, ?)",
                                            (nm, mb, fu, now_str, creator),
                                            "INSERT INTO `people` (`full_name`, `contact_number`, `future_updates`, `created_by`) VALUES (%s, %s, %s, %s)",
                                            (nm, mb, fu, creator),
                                        )
                                        added += 1
                                    except Exception:
                                        skipped += 1
                            st.success(
                                f"Import complete: {added} added, {skipped} invalid or skipped."
                            )
                            st.rerun()
                        except Exception as e:
                            st.error(f"Import failed: {e}")


# ==============================================================================
# TAB 2: CREATE EVENT (Admin Only)
# ==============================================================================
if selected_tab == "Events":
    with tab_map["Events"]:
        st.markdown("<div class='ka-page-title'>Events</div>", unsafe_allow_html=True)
        st.subheader("Create Event")

        with st.form("create_event_form", clear_on_submit=True):
            ec1, ec2 = st.columns([1, 2])
            with ec1:
                ev_date = st.date_input("Event Date *", value=date.today(), format="DD/MM/YYYY")
            with ec2:
                ev_name = st.text_input(
                    "Event Name *", placeholder="e.g., Annual Business Summit 2026"
                )
                ev_place = st.text_input(
                    "Place *", placeholder="e.g., Kimaya Ashram, Pune"
                )

            ev_msg = st.text_area(
                "Custom Message for WhatsApp *",
                value="Hello {name}! ✅ Your registration for *{event}* on *{date}* is CONFIRMED. Registration ID: *{reg_id}*. Thank you!",
                height=110,
            )

            create_ev_btn = st.form_submit_button(
                "Create Event", type="primary", use_container_width=True
            )
            if create_ev_btn:
                if not ev_name.strip() or not ev_place.strip() or not ev_msg.strip():
                    st.error(
                        "Event Name, Place and Custom Message for WhatsApp are required."
                    )
                else:
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    ev_date_str = ev_date.strftime("%Y-%m-%d")
                    creator = user["name"]
                    new_ev_sr = execute_write(
                        "INSERT INTO events (event_date, event_name, place, custom_message, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?)",
                        (ev_date_str, ev_name.strip(), ev_place.strip(), ev_msg.strip(), now_str, creator),
                        "INSERT INTO `events` (`event_date`, `event_name`, `place`, `custom_message`, `created_by`) VALUES (%s, %s, %s, %s, %s)",
                        (ev_date_str, ev_name.strip(), ev_place.strip(), ev_msg.strip(), creator),
                    )
                    st.success(
                        f"Event created! Serial No: **{new_ev_sr}** | **{ev_name.strip()}** — {format_display_date(ev_date_str)} — **{ev_place.strip()}**"
                    )

        df_events = query_df(
            "SELECT serial_no, event_date, event_name, place, custom_message, created_at, created_by FROM events ORDER BY serial_no DESC",
            "SELECT `serial_no`, `event_date`, `event_name`, `place`, `custom_message`, `created_at`, `created_by` FROM `events` ORDER BY `serial_no` DESC",
        )
        st.markdown("### Event Directory")
        render_record_actions(df_events, "event")

        if is_admin:
            st.markdown("---")
            ex_ev, im_ev = st.columns(2)
            with ex_ev:
                st.download_button(
                    "Export",
                    data=to_excel_bytes(df_events, "Events"),
                    file_name="events_list.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
            with im_ev:
                up_events = st.file_uploader(
                    "Import", type=["xlsx"], key="imp_events"
                )
                if up_events is not None:
                    if st.button("Import", key="btn_imp_events"):
                        try:
                            imp_df = pd.read_excel(up_events)
                            added = 0
                            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            creator = user["name"]
                            for _, r in imp_df.iterrows():
                                ed = str(r.get("event_date", "")).strip()[:10]
                                en = str(r.get("event_name", "")).strip()
                                ep = str(r.get("place", "")).strip()
                                cm = str(r.get("custom_message", "")).strip()
                                cb = (
                                    str(r.get("created_by", creator)).strip() or creator
                                )
                                if ed and en and cm:
                                    execute_write(
                                        "INSERT INTO events (event_date, event_name, place, custom_message, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?)",
                                        (ed, en, ep, cm, now_str, cb),
                                        "INSERT INTO `events` (`event_date`, `event_name`, `place`, `custom_message`, `created_by`) VALUES (%s, %s, %s, %s, %s)",
                                        (ed, en, ep, cm, cb),
                                    )
                                    added += 1
                            st.success(f"Imported {added} events successfully!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Import failed: {e}")


# ==============================================================================
# TAB 3: REGISTRATIONS FOR EVENT (Admin & Registration)
# ==============================================================================
if selected_tab == "Registrations":
    with tab_map["Registrations"]:
        st.markdown("<div class='ka-page-title'>Registrations</div>", unsafe_allow_html=True)
        st.subheader("Register for an Event")

        df_ev_list = query_df(
            "SELECT serial_no, event_date, event_name, place, custom_message FROM events ORDER BY serial_no DESC",
            "SELECT `serial_no`, `event_date`, `event_name`, `place`, `custom_message` FROM `events` ORDER BY `serial_no` DESC",
        )
        df_ppl_list = query_df(
            "SELECT serial_no, full_name, contact_number, future_updates FROM people ORDER BY full_name ASC",
            "SELECT `serial_no`, `full_name`, `contact_number`, `future_updates` FROM `people` ORDER BY `full_name` ASC",
        )

        if df_ev_list.empty:
            st.warning(
                "No events found. Create an event before adding registrations."
            )
        else:
            event_options = [
                f"{r['event_name']} — {format_display_date(r['event_date'])} — {str(r.get('place', '') or 'Place not specified')}"
                for _, r in df_ev_list.iterrows()
            ]
            if (
                "sticky_event_idx" not in st.session_state
                or st.session_state["sticky_event_idx"] >= len(event_options)
            ):
                st.session_state["sticky_event_idx"] = 0

            sel_ev_label = st.selectbox(
                "Select Event *",
                options=event_options,
                index=st.session_state["sticky_event_idx"],
                key="ev_selector_box",
            )
            new_idx = event_options.index(sel_ev_label)
            selected_ev_row = df_ev_list.iloc[new_idx]

            selected_event_date = str(selected_ev_row["event_date"])[:10]

            st.markdown("---")
            add_person_col, search_col = st.columns([1, 2])
            with add_person_col:
                if st.button("Add New Person", type="secondary", use_container_width=True):
                    add_person_dialog()
            with search_col:
                search_q = st.text_input(
                    "Search by name or mobile number",
                    placeholder="Type name or mobile number...",
                    key="reg_event_search",
                )
            if df_ppl_list.empty:
                st.info("No people are currently available. Use Add New Person to create the participant record.")
            else:
                if search_q.strip():
                    filtered_ppl = df_ppl_list[
                        df_ppl_list["full_name"]
                        .astype(str)
                        .str.contains(search_q.strip(), case=False, na=False)
                        | df_ppl_list["contact_number"]
                        .astype(str)
                        .str.contains(search_q.strip(), case=False, na=False)
                    ]
                else:
                    filtered_ppl = df_ppl_list

                if filtered_ppl.empty:
                    st.warning("No matching person found.")
                else:
                    person_choices = [
                        f"#{r['serial_no']} — {r['full_name']} ({r['contact_number']})"
                        for _, r in filtered_ppl.iterrows()
                    ]
                    chosen_person_label = st.selectbox(
                        "Select Person *",
                        person_choices,
                        key="sel_person_reg",
                    )
                    chosen_person_idx = person_choices.index(chosen_person_label)
                    person_row = filtered_ppl.iloc[chosen_person_idx]

                    btn_c1, btn_c2 = st.columns(2)
                    do_reg_only = btn_c1.button("Register", use_container_width=True)
                    do_reg_and_wa = btn_c2.button(
                        "Register and Send WhatsApp Confirmation",
                        type="primary",
                        use_container_width=True,
                    )

                    if do_reg_only or do_reg_and_wa:
                        ev_sr = int(selected_ev_row["serial_no"])
                        ev_nm = str(selected_ev_row["event_name"])
                        ev_dt = selected_event_date
                        p_sr = int(person_row["serial_no"])
                        p_nm = str(person_row["full_name"])
                        p_mob = str(person_row["contact_number"])
                        reg_by = user["name"]
                        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                        try:
                            event_reg_id = next_event_reg_id(ev_sr)
                            reg_sr = execute_write(
                                """
                                INSERT INTO event_registrations
                                (event_serial_no, event_name, event_date, person_serial_no, full_name, contact_number, registered_at, registered_by, reg_id)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (ev_sr, ev_nm, ev_dt, p_sr, p_nm, p_mob, now_str, reg_by, event_reg_id),
                                """
                                INSERT INTO `event_registrations`
                                (`event_serial_no`, `event_name`, `event_date`, `person_serial_no`, `full_name`, `contact_number`, `registered_by`, `reg_id`)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (ev_sr, ev_nm, ev_dt, p_sr, p_nm, p_mob, reg_by, event_reg_id),
                            )
                            wa_link = build_whatsapp_url(
                                p_mob,
                                p_nm,
                                ev_nm,
                                format_display_date(ev_dt),
                                event_reg_id,
                                str(selected_ev_row["custom_message"]),
                            )
                            st.session_state["last_ev_reg"] = {
                                "reg_id": event_reg_id,
                                "name": p_nm,
                                "mobile": p_mob,
                                "event": ev_nm,
                                "date": ev_dt,
                                "wa_link": wa_link,
                                "open_wa": do_reg_and_wa,
                            }
                        except Exception as exc:
                            if (
                                "UNIQUE" in str(exc).upper()
                                or "DUPLICATE" in str(exc).upper()
                            ):
                                st.warning(
                                    f"**{p_nm}** is already registered for **{ev_nm}** on **{format_display_date(ev_dt)}**."
                                )
                            else:
                                st.error(f"Registration error: {exc}")

            if "last_ev_reg" in st.session_state:
                lr = st.session_state["last_ev_reg"]
                st.success(
                    f"Registered **{lr['name']}** ({lr['mobile']}) for **{lr['event']}** on **{format_display_date(lr['date'])}** "
                    f"(Reg ID: **{lr['reg_id']}**)"
                )
                if lr["open_wa"]:
                    st.link_button(
                        f"Open WhatsApp to send confirmation to {lr['mobile']}",
                        lr["wa_link"],
                        type="primary",
                        use_container_width=True,
                    )

            if is_admin:
                st.markdown("### Registration Records")
                df_ev_regs = query_df(
                    """
                    SELECT serial_no, reg_id, event_name, event_date, person_serial_no, full_name, contact_number, registered_at, registered_by
                    FROM event_registrations
                    ORDER BY serial_no DESC
                    """,
                    """
                    SELECT `serial_no`, `reg_id`, `event_name`, `event_date`, `person_serial_no`, `full_name`, `contact_number`, `registered_at`, `registered_by`
                    FROM `event_registrations`
                    ORDER BY `serial_no` DESC
                    """,
                )
                render_record_actions(df_ev_regs, "registration")
                st.markdown("---")
                ex_er, im_er = st.columns(2)
                with ex_er:
                    st.download_button(
                        "Export",
                        data=to_excel_bytes(df_ev_regs, "EventRegistrations"),
                        file_name="event_registrations.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True,
                    )
                with im_er:
                    up_er = st.file_uploader(
                        "Import",
                        type=["xlsx"],
                        key="imp_er",
                    )
                    if up_er is not None:
                        if st.button("Import", key="btn_imp_er"):
                            try:
                                imp_df = pd.read_excel(up_er)
                                added, skipped = 0, 0
                                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                                reg_by_def = user["name"]
                                for _, r in imp_df.iterrows():
                                    ev_sr = int(r.get("event_serial_no", 0))
                                    ev_nm = str(r.get("event_name", "")).strip()
                                    ev_dt = str(r.get("event_date", "")).strip()[:10]
                                    p_sr = int(r.get("person_serial_no", 0))
                                    p_nm = str(r.get("full_name", "")).strip()
                                    p_mob = clean_phone(
                                        str(r.get("contact_number", ""))
                                    )
                                    rb = (
                                        str(r.get("registered_by", reg_by_def)).strip()
                                        or reg_by_def
                                    )
                                    if (
                                        ev_nm
                                        and ev_dt
                                        and p_nm
                                        and len(p_mob) >= 10
                                    ):
                                        try:
                                            imported_reg_id = next_event_reg_id(ev_sr)
                                            execute_write(
                                                """
                                                INSERT INTO event_registrations
                                                (event_serial_no, event_name, event_date, person_serial_no, full_name, contact_number, registered_at, registered_by, reg_id)
                                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                                """,
                                                (ev_sr, ev_nm, ev_dt, p_sr, p_nm, p_mob, now_str, rb, imported_reg_id),
                                                """
                                                INSERT INTO `event_registrations`
                                                (`event_serial_no`, `event_name`, `event_date`, `person_serial_no`, `full_name`, `contact_number`, `registered_by`, `reg_id`)
                                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                                """,
                                                (ev_sr, ev_nm, ev_dt, p_sr, p_nm, p_mob, rb, imported_reg_id),
                                            )
                                            added += 1
                                        except Exception:
                                            skipped += 1
                                st.success(
                                    f"Import complete: {added} added, {skipped} duplicates/skipped."
                                )
                                st.rerun()
                            except Exception as e:
                                st.error(f"Import failed: {e}")

# ==============================================================================
# USERS — MASTER AND ADMIN ONLY
# ==============================================================================
if selected_tab == "Users" and is_admin:
    st.markdown("<div class='ka-page-title'>Users</div>", unsafe_allow_html=True)
    st.subheader("Create User")
    with st.form("create_user_form", clear_on_submit=True):
        uc1, uc2, uc3 = st.columns([2, 1.2, 1.5])
        with uc1:
            new_user_name = st.text_input("Name *", placeholder="Enter user's name")
        with uc2:
            new_user_role = st.selectbox("Role *", ["Admin", "Registration", "Master"])
        with uc3:
            new_user_password = st.text_input("Password *", type="password", help="Use at least 8 characters.")
        create_user = st.form_submit_button("Create User", type="primary", use_container_width=True)
    if create_user:
        clean_name = new_user_name.strip()
        if not clean_name:
            st.error("Name is required.")
        elif len(new_user_password) < 8:
            st.error("Password must contain at least 8 characters.")
        else:
            duplicate = query_df("SELECT id FROM users WHERE LOWER(name)=LOWER('" + clean_name.replace("'", "''") + "')", "SELECT `id` FROM `users` WHERE LOWER(`name`)=LOWER('" + clean_name.replace("'", "''") + "')")
            if not duplicate.empty:
                st.error("A user with this name already exists.")
            else:
                login_id = user_login_id(clean_name)
                execute_write("INSERT INTO users (name, user_id, password, role, created_at) VALUES (?, ?, ?, ?, ?)", (clean_name, login_id, hash_password(new_user_password), new_user_role, datetime.now().strftime("%Y-%m-%d %H:%M:%S")), "INSERT INTO `users` (`name`, `user_id`, `password`, `role`) VALUES (%s, %s, %s, %s)", (clean_name, login_id, hash_password(new_user_password), new_user_role))
                st.success(f"User created. Login ID: {login_id}")
                st.rerun()

    st.markdown("### User Accounts")
    df_users = query_df("SELECT id, name, user_id, role, created_at FROM users ORDER BY name", "SELECT `id`, `name`, `user_id`, `role`, `created_at` FROM `users` ORDER BY `name`")
    if df_users.empty:
        st.info("No user accounts found.")
    else:
        for _, account_row in df_users.iterrows():
            uid = int(account_row["id"])
            uc = st.columns([4, 2, 2, 1, 1, 1])
            with uc[0]:
                st.markdown(f"**{account_row['name']}**  \n`{account_row['user_id']}`")
            with uc[1]:
                st.write(str(account_row["role"]))
            with uc[2]:
                st.write("Password set")
            with uc[3]:
                if st.button("View", key=f"user_view_{uid}", use_container_width=True):
                    user_action_dialog(uid, "View")
            with uc[4]:
                if st.button("Edit", key=f"user_edit_{uid}", use_container_width=True):
                    user_action_dialog(uid, "Edit")
            with uc[5]:
                if st.button("Delete", key=f"user_delete_{uid}", use_container_width=True):
                    user_action_dialog(uid, "Delete")
            st.divider()

