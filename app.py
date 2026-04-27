from flask import Flask, render_template, request, redirect, session, flash, jsonify, url_for
import sqlite3, os, requests as http_requests, base64
from datetime import date, datetime, timedelta
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
load_dotenv()

UPLOAD_FOLDER = os.path.join("static", "avatars")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

OPEN_HOUR  = 10
CLOSE_HOUR = 24

app = Flask(__name__)
app.secret_key = "karaoke_secret_key"
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

ROOM_PRICES = {
    "Room 1": 149,
    "Room 2": 249,
    "Room 3": 499,
    "Room 4": 799,
}

PAYMONGO_SECRET_KEY = os.getenv("PAYMONGO_SECRET_KEY", "")
PAYMONGO_PUBLIC_KEY = os.getenv("PAYMONGO_PUBLIC_KEY", "")

def get_db():
    conn = sqlite3.connect("database.db")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()

    c.execute("""
    CREATE TABLE IF NOT EXISTS users(
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        username  TEXT UNIQUE NOT NULL,
        password  TEXT NOT NULL,
        is_admin  INTEGER DEFAULT 0,
        full_name TEXT DEFAULT '',
        email     TEXT DEFAULT '',
        phone     TEXT DEFAULT '',
        avatar    TEXT DEFAULT ''
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS rooms(
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        name           TEXT UNIQUE NOT NULL,
        capacity       INTEGER,
        price_per_hour REAL,
        tag            TEXT,
        is_active      INTEGER DEFAULT 1
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS bookings(
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER NOT NULL,
        room_id    INTEGER NOT NULL,
        date       TEXT NOT NULL,
        time       TEXT DEFAULT '',
        hours      INTEGER NOT NULL,
        contact    TEXT DEFAULT '',
        notes      TEXT DEFAULT '',
        status     TEXT DEFAULT 'confirmed',
        created_at TEXT DEFAULT (datetime('now','localtime')),
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(room_id) REFERENCES rooms(id) ON DELETE CASCADE
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS booking_receipts(
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id     INTEGER UNIQUE NOT NULL,
        total          REAL NOT NULL,
        price_snapshot REAL NOT NULL,
        hours_snapshot INTEGER NOT NULL,
        issued_at      TEXT DEFAULT (datetime('now','localtime')),
        FOREIGN KEY(booking_id) REFERENCES bookings(id) ON DELETE CASCADE
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS ratings(
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id INTEGER UNIQUE NOT NULL,
        user_id    INTEGER NOT NULL,
        stars      INTEGER NOT NULL CHECK(stars BETWEEN 1 AND 5),
        comment    TEXT DEFAULT '',
        rated_at   TEXT DEFAULT (datetime('now','localtime')),
        FOREIGN KEY(booking_id) REFERENCES bookings(id) ON DELETE CASCADE,
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS reschedule_requests(
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id   INTEGER NOT NULL,
        new_room_id  INTEGER NOT NULL,
        new_date     TEXT NOT NULL,
        new_time     TEXT NOT NULL,
        new_hours    INTEGER NOT NULL,
        new_total    REAL NOT NULL,
        reason       TEXT NOT NULL,
        status       TEXT DEFAULT 'pending',
        requested_at TEXT DEFAULT (datetime('now','localtime')),
        FOREIGN KEY(booking_id) REFERENCES bookings(id) ON DELETE CASCADE,
        FOREIGN KEY(new_room_id) REFERENCES rooms(id)
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS payments(
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id         INTEGER UNIQUE NOT NULL,
        user_id            INTEGER NOT NULL,
        gcash_ref          TEXT NOT NULL,
        amount             REAL NOT NULL,
        status             TEXT DEFAULT 'pending',
        payment_method     TEXT DEFAULT 'manual',
        paymongo_session   TEXT DEFAULT '',
        submitted_at       TEXT DEFAULT (datetime('now','localtime')),
        verified_at        TEXT DEFAULT NULL,
        admin_note         TEXT DEFAULT '',
        FOREIGN KEY(booking_id) REFERENCES bookings(id) ON DELETE CASCADE,
        FOREIGN KEY(user_id)    REFERENCES users(id)    ON DELETE CASCADE
    )
    """)

    # Migrate old bookings table if it uses TEXT user/room_type
    old_booking_cols = [row[1] for row in c.execute("PRAGMA table_info(bookings)").fetchall()]
    if "user" in old_booking_cols:
        old_bookings = c.execute("SELECT * FROM bookings").fetchall()
        existing_tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "bookings_old" not in existing_tables:
            c.execute("ALTER TABLE bookings RENAME TO bookings_old")
            c.execute("""
            CREATE TABLE bookings(
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                room_id    INTEGER NOT NULL,
                date       TEXT NOT NULL,
                time       TEXT DEFAULT '',
                hours      INTEGER NOT NULL,
                contact    TEXT DEFAULT '',
                notes      TEXT DEFAULT '',
                status     TEXT DEFAULT 'confirmed',
                created_at TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(room_id) REFERENCES rooms(id) ON DELETE CASCADE
            )
            """)
            for ob in old_bookings:
                user_row = c.execute("SELECT id FROM users WHERE username=?", (ob["user"],)).fetchone()
                room_row = c.execute("SELECT id FROM rooms WHERE name=?", (ob["room_type"],)).fetchone()
                if not user_row or not room_row:
                    continue
                c.execute("""
                    INSERT INTO bookings(id, user_id, room_id, date, time, hours, contact, notes, status)
                    VALUES (?,?,?,?,?,?,?,?,?)
                """, (ob["id"], user_row[0], room_row[0],
                      ob["date"], ob["time"] or '', ob["hours"],
                      ob["contact"] or '', ob["notes"] or '', ob["status"] or 'confirmed'))
                total = ob["total"] if ob["total"] else 0
                price = total / ob["hours"] if ob["hours"] else 0
                c.execute("""
                    INSERT OR IGNORE INTO booking_receipts(booking_id, total, price_snapshot, hours_snapshot)
                    VALUES (?,?,?,?)
                """, (ob["id"], total, price, ob["hours"]))
            c.execute("DROP TABLE bookings_old")

    # Migrate GCash refs from notes into payments table
    old_bookings_with_ref = c.execute(
        "SELECT b.id, b.user_id, b.notes, COALESCE(br.total,0) as total "
        "FROM bookings b LEFT JOIN booking_receipts br ON br.booking_id=b.id "
        "WHERE b.notes LIKE '%GCash Ref:%'"
    ).fetchall()
    for ob in old_bookings_with_ref:
        existing = c.execute("SELECT id FROM payments WHERE booking_id=?", (ob["id"],)).fetchone()
        if not existing:
            try:
                ref = ob["notes"].split("GCash Ref:")[1].split("|")[0].strip()
                if ref:
                    c.execute(
                        "INSERT OR IGNORE INTO payments(booking_id, user_id, gcash_ref, amount, status) VALUES (?,?,?,?,?)",
                        (ob["id"], ob["user_id"], ref, ob["total"], "pending")
                    )
            except Exception:
                pass

    # Ensure profile columns exist (for older DBs)
    existing_user_cols = [row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()]
    for col, definition in [("full_name","TEXT DEFAULT ''"),("email","TEXT DEFAULT ''"),
                             ("phone","TEXT DEFAULT ''"),("avatar","TEXT DEFAULT ''")]:
        if col not in existing_user_cols:
            c.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")

    # Ensure payments columns exist (for older DBs)
    existing_pay_cols = [row[1] for row in c.execute("PRAGMA table_info(payments)").fetchall()]
    for col, definition in [("payment_method","TEXT DEFAULT 'manual'"),
                             ("paymongo_session","TEXT DEFAULT ''")]:
        if col not in existing_pay_cols:
            c.execute(f"ALTER TABLE payments ADD COLUMN {col} {definition}")

    # Seed admin
    c.execute("SELECT id FROM users WHERE username='admin'")
    if not c.fetchone():
        c.execute("INSERT INTO users(username, password, is_admin) VALUES (?,?,?)",
                  ("admin", "admin1234", 1))

    # Seed default rooms
    c.execute("SELECT COUNT(*) FROM rooms")
    if c.fetchone()[0] == 0:
        c.executemany(
            "INSERT INTO rooms(name, capacity, price_per_hour, tag) VALUES (?,?,?,?)",
            [("Room 1",6,149,"Cozy"),("Room 2",10,249,"Popular"),
             ("Room 3",16,499,"Party"),("Room 4",25,799,"Big Stage")]
        )

    conn.commit()
    conn.close()

init_db()


# ─── Helpers ──────────────────────────────────────────────────────────────────

def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def get_booking_with_details(conn, booking_id, user_id=None):
    query = """
        SELECT b.id, b.date, b.time, b.hours, b.contact, b.notes, b.status, b.created_at,
               u.username as user, u.id as user_id,
               r.name as room_type, r.price_per_hour,
               COALESCE(br.total, 0) as total,
               COALESCE(br.price_snapshot, r.price_per_hour) as price_snapshot,
               COALESCE(br.hours_snapshot, b.hours) as hours_snapshot
        FROM bookings b
        JOIN users u ON b.user_id = u.id
        JOIN rooms r ON b.room_id = r.id
        LEFT JOIN booking_receipts br ON br.booking_id = b.id
        WHERE b.id = ?
    """
    params = [booking_id]
    if user_id is not None:
        query += " AND b.user_id = ?"
        params.append(user_id)
    return conn.execute(query, params).fetchone()

def get_current_user_id(conn):
    row = conn.execute("SELECT id FROM users WHERE username=?", (session["user"],)).fetchone()
    return row["id"] if row else None



# ─── Public routes ────────────────────────────────────────────────────────────

@app.route("/")
def home():
    conn = get_db()
    rooms = conn.execute("SELECT * FROM rooms WHERE is_active=1 ORDER BY name").fetchall()
    conn.close()
    return render_template("index.html", rooms=rooms)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        full_name = request.form["full_name"].strip()
        email     = request.form["email"].strip()
        phone     = request.form["phone"].strip()
        username  = request.form["username"].strip()
        password  = request.form["password"]

        if not full_name:
            flash("Full name is required.")
            return render_template("signup.html")
        if len(password) < 8:
            flash("Password must be at least 8 characters long.")
            return render_template("signup.html")

        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO users(username, password, full_name, email, phone) VALUES (?,?,?,?,?)",
                (username, password, full_name, email, phone)
            )
            conn.commit()
        except Exception:
            flash("Username already exists.")
            conn.close()
            return render_template("signup.html")
        conn.close()
        flash("Account created successfully! Please log in.")
        return redirect("/login")
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        conn.close()
        if user:
            if user["password"] == password:
                session["user"]     = username
                session["user_id"]  = user["id"]
                session["is_admin"] = bool(user["is_admin"])
                return redirect("/admin" if session["is_admin"] else "/booking")
            flash("Incorrect password. Try again.")
        else:
            flash("Username not found.")
    return render_template("login.html")


@app.route("/booking", methods=["GET", "POST"])
def booking():
    if "user" not in session:
        flash("Please log in to book a room.")
        return redirect("/login")
    if session.get("is_admin"):
        flash("Admins cannot make bookings.")
        return redirect("/admin")

    conn = get_db()
    rooms = conn.execute("SELECT * FROM rooms WHERE is_active=1 ORDER BY name").fetchall()

    import json
    prices_json     = json.dumps({r["name"]: r["price_per_hour"] for r in rooms})
    room_names_json = json.dumps([r["name"] for r in rooms])

    tpl_ctx = dict(
        rooms=rooms,
        open_hour=OPEN_HOUR,
        close_hour=CLOSE_HOUR,
        today=date.today().isoformat(),
        prices_json=prices_json,
        room_names_json=room_names_json,
    )

    if request.method == "POST":
        room_name = request.form["room"]
        bdate     = request.form["date"]
        btime     = request.form.get("time", "")
        hours     = int(request.form["hours"])
        contact   = request.form.get("contact", "")
        notes     = request.form.get("notes", "")

        try:
            start_dt = datetime.strptime(f"{bdate} {btime}", "%Y-%m-%d %H:%M")
        except ValueError:
            flash("Invalid date or time.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        if start_dt < datetime.now():
            flash("You cannot book a time in the past.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        start_hour = start_dt.hour + start_dt.minute / 60
        end_hour   = start_hour + hours

        if start_hour < OPEN_HOUR:
            flash(f"We open at {OPEN_HOUR}:00 AM. Please choose a later time.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        if end_hour > CLOSE_HOUR:
            max_h = int(CLOSE_HOUR - start_hour)
            flash(f"Booking would exceed closing time (midnight). Max {max_h}h from {btime}.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        if hours < 1:
            flash("Minimum booking is 1 hour.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        room_row = conn.execute("SELECT id, price_per_hour FROM rooms WHERE name=?", (room_name,)).fetchone()
        if not room_row:
            flash("Selected room not found.")
            conn.close()
            return render_template("booking.html", **tpl_ctx)

        existing = conn.execute(
            "SELECT b.time, b.hours FROM bookings b WHERE b.room_id=? AND b.date=? AND b.status != 'cancelled'",
            (room_row["id"], bdate)
        ).fetchall()

        new_start = start_dt.hour * 60 + start_dt.minute
        new_end   = new_start + hours * 60

        for ex in existing:
            if not ex["time"]:
                continue
            try:
                ex_h, ex_m = map(int, ex["time"].split(":"))
            except Exception:
                continue
            ex_start = ex_h * 60 + ex_m
            ex_end   = ex_start + int(ex["hours"]) * 60
            if new_start < ex_end and new_end > ex_start:
                flash(f"{room_name} is already booked from {ex['time']} for {ex['hours']}h on that date.")
                conn.close()
                return render_template("booking.html", **tpl_ctx)

        price = room_row["price_per_hour"]
        total = price * hours
        user_id = get_current_user_id(conn)

        cursor = conn.execute(
            "INSERT INTO bookings(user_id, room_id, date, time, hours, contact, notes, status) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, room_row["id"], bdate, btime, hours, contact, notes, "confirmed")
        )
        booking_id = cursor.lastrowid

        conn.execute(
            "INSERT INTO booking_receipts(booking_id, total, price_snapshot, hours_snapshot) VALUES (?,?,?,?)",
            (booking_id, total, price, hours)
        )
        conn.commit()
        conn.close()
        return redirect(f"/booking/payment/{booking_id}")

    conn.close()
    return render_template("booking.html", **tpl_ctx)


@app.route("/booking/confirmation/<int:booking_id>")
def booking_confirmation(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b    = get_booking_with_details(conn, booking_id, user_id)
    user = conn.execute(
        "SELECT username, is_admin, full_name, email, phone, avatar FROM users WHERE id=?",
        (user_id,)
    ).fetchone()
    conn.close()
    if not b:
        flash("Booking not found.")
        return redirect("/booking")
    return render_template("confirmation.html", b=b, user=user)


@app.route("/booking/payment/<int:booking_id>")
def payment_page(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b    = get_booking_with_details(conn, booking_id, user_id)
    user = conn.execute(
        "SELECT username, is_admin, full_name, email, phone, avatar FROM users WHERE id=?",
        (user_id,)
    ).fetchone()
    payment = conn.execute(
        "SELECT gcash_ref, status, submitted_at, admin_note FROM payments WHERE booking_id=?",
        (booking_id,)
    ).fetchone()
    conn.close()
    if not b:
        flash("Booking not found.")
        return redirect("/booking")
    return render_template("payment.html", b=b, user=user, payment=payment)


@app.route("/booking/payment/<int:booking_id>/confirm", methods=["POST"])
def payment_confirm(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b = conn.execute(
        "SELECT id, status, user_id FROM bookings WHERE id=? AND user_id=?",
        (booking_id, user_id)
    ).fetchone()
    if not b:
        flash("Booking not found.")
        conn.close()
        return redirect("/profile")

    ref = request.form.get("gcash_ref", "").strip()
    if not ref:
        flash("Please enter your GCash reference number.")
        conn.close()
        return redirect(f"/booking/payment/{booking_id}")

    # Check if payment already submitted
    existing = conn.execute("SELECT id, status FROM payments WHERE booking_id=?", (booking_id,)).fetchone()
    if existing:
        if existing["status"] != "rejected":
            flash("Payment already submitted. Please wait for admin verification.")
            conn.close()
            return redirect(f"/booking/confirmation/{booking_id}")
        else:
            # Allow resubmit on rejected — update the existing row
            conn.execute(
                "UPDATE payments SET gcash_ref=?, status='pending', admin_note='', submitted_at=datetime('now','localtime'), verified_at=NULL WHERE id=?",
                (ref, existing["id"])
            )
            conn.commit()
            conn.close()
            flash("Payment resubmitted! We'll verify shortly.")
            return redirect(f"/booking/confirmation/{booking_id}")

    amount = conn.execute(
        "SELECT COALESCE(total,0) as total FROM booking_receipts WHERE booking_id=?",
        (booking_id,)
    ).fetchone()
    amount = amount["total"] if amount else 0

    conn.execute(
        "INSERT INTO payments(booking_id, user_id, gcash_ref, amount, status, payment_method) VALUES (?,?,?,?,?,?)",
        (booking_id, user_id, ref, amount, "pending", "manual")
    )
    conn.commit()
    conn.close()
    flash("Payment reference submitted! We'll verify and confirm your booking.")
    return redirect(f"/booking/confirmation/{booking_id}")


@app.route("/booking/payment/<int:booking_id>/paymongo", methods=["POST"])
def paymongo_pay(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")

    conn = get_db()
    user_id = get_current_user_id(conn)
    b = get_booking_with_details(conn, booking_id, user_id)
    conn.close()

    if not b:
        flash("Booking not found.")
        return redirect("/profile")

    auth = base64.b64encode(f"{PAYMONGO_SECRET_KEY}:".encode()).decode()
    amount_centavos = int(b["total"] * 100)

    payload = {
        "data": {
            "attributes": {
                "billing": {"name": session.get("user", "Customer")},
                "line_items": [
                    {
                        "currency": "PHP",
                        "amount": amount_centavos,
                        "name": f"Karaoke Night - {b['room_type']}",
                        "description": f"Booking #{booking_id} on {b['date']} at {b['time'] or 'TBD'} for {b['hours']}h",
                        "quantity": 1
                    }
                ],
                "payment_method_types": ["gcash"],
                "success_url": url_for("paymongo_success", booking_id=booking_id, _external=True),
                "cancel_url":  url_for("payment_page",     booking_id=booking_id, _external=True),
                "metadata": {"booking_id": str(booking_id), "user_id": str(user_id)}
            }
        }
    }

    try:
        resp = http_requests.post(
            "https://api.paymongo.com/v1/checkout_sessions",
            json=payload,
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            timeout=10
        )
        data = resp.json()
        if resp.status_code == 200:
            checkout_url = data["data"]["attributes"]["checkout_url"]
            session_id   = data["data"]["id"]
            # Store session ID in Flask session for reference on success
            session[f"pm_session_{booking_id}"] = session_id
            return redirect(checkout_url)
        else:
            error_msg = data.get("errors", [{}])[0].get("detail", "Unknown error")
            flash(f"PayMongo error: {error_msg}")
    except Exception as e:
        flash("Could not connect to payment gateway. Please try again.")

    return redirect(f"/booking/payment/{booking_id}")


@app.route("/booking/payment/<int:booking_id>/success")
def paymongo_success(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")

    conn = get_db()
    user_id = get_current_user_id(conn)

    amount_row = conn.execute(
        "SELECT COALESCE(total, 0) as total FROM booking_receipts WHERE booking_id=?",
        (booking_id,)
    ).fetchone()
    amount = amount_row["total"] if amount_row else 0

    pm_session = session.pop(f"pm_session_{booking_id}", "PayMongo")

    existing = conn.execute("SELECT id FROM payments WHERE booking_id=?", (booking_id,)).fetchone()
    if not existing:
        conn.execute(
            "INSERT INTO payments(booking_id, user_id, gcash_ref, amount, status, payment_method, paymongo_session, verified_at) "
            "VALUES (?,?,?,?,'verified','paymongo',?, datetime('now','localtime'))",
            (booking_id, user_id, "PayMongo-GCash", amount, pm_session)
        )
    else:
        conn.execute(
            "UPDATE payments SET status='verified', gcash_ref='PayMongo-GCash', "
            "payment_method='paymongo', paymongo_session=?, verified_at=datetime('now','localtime') WHERE booking_id=?",
            (pm_session, booking_id)
        )

    conn.commit()
    conn.close()

    flash("Payment successful! Your booking is confirmed.")
    return redirect(f"/booking/confirmation/{booking_id}")


@app.route("/receipt/<int:booking_id>")
def print_receipt(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b    = get_booking_with_details(conn, booking_id, user_id)
    user = conn.execute(
        "SELECT username, is_admin, full_name, email, phone, avatar FROM users WHERE id=?",
        (user_id,)
    ).fetchone()
    conn.close()
    if not b:
        flash("Booking not found.")
        return redirect("/profile")
    return render_template("receipt_print.html", b=b, user=user)


@app.route("/booking/reschedule/<int:booking_id>", methods=["GET", "POST"])
def reschedule_booking(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b = conn.execute(
        """SELECT b.id, b.date, b.time, b.hours, b.status, b.room_id,
                  r.name as room_type, r.price_per_hour
           FROM bookings b JOIN rooms r ON b.room_id=r.id
           WHERE b.id=? AND b.user_id=?""",
        (booking_id, user_id)
    ).fetchone()

    if not b:
        flash("Booking not found.")
        conn.close()
        return redirect("/profile")

    if b["status"] in ("cancelled", "checked_in"):
        flash("Cannot reschedule a booking that is cancelled or already checked in.")
        conn.close()
        return redirect("/profile")

    if b["status"] == "pending_reschedule":
        flash("You already have a pending reschedule request for this booking. Please wait for admin approval.")
        conn.close()
        return redirect("/profile")

    rooms = conn.execute("SELECT * FROM rooms WHERE is_active=1 ORDER BY name").fetchall()
    import json
    prices_json     = json.dumps({r["name"]: r["price_per_hour"] for r in rooms})
    room_names_json = json.dumps([r["name"] for r in rooms])

    tpl_ctx = dict(
        b=b, rooms=rooms,
        open_hour=OPEN_HOUR, close_hour=CLOSE_HOUR,
        today=date.today().isoformat(),
        prices_json=prices_json, room_names_json=room_names_json,
    )

    if request.method == "POST":
        new_room_name = request.form["room"]
        new_date      = request.form["date"]
        new_time      = request.form.get("time", "")
        new_hours     = int(request.form["hours"])
        reason        = request.form.get("reason", "").strip()

        if not reason:
            flash("Please provide a reason for rescheduling.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        try:
            start_dt = datetime.strptime(f"{new_date} {new_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            flash("Invalid date or time.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        if start_dt < datetime.now():
            flash("You cannot reschedule to a time in the past.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        start_hour = start_dt.hour + start_dt.minute / 60
        end_hour   = start_hour + new_hours

        if start_hour < OPEN_HOUR:
            flash(f"We open at {OPEN_HOUR}:00. Please choose a later time.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        if end_hour > CLOSE_HOUR:
            max_h = int(CLOSE_HOUR - start_hour)
            flash(f"Booking would exceed closing time. Max {max_h}h from {new_time}.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        new_room_row = conn.execute("SELECT id, price_per_hour FROM rooms WHERE name=?", (new_room_name,)).fetchone()
        if not new_room_row:
            flash("Selected room not found.")
            conn.close()
            return render_template("reschedule.html", **tpl_ctx)

        existing = conn.execute(
            "SELECT time, hours FROM bookings WHERE room_id=? AND date=? AND status NOT IN ('cancelled','pending_reschedule') AND id != ?",
            (new_room_row["id"], new_date, booking_id)
        ).fetchall()

        new_start = start_dt.hour * 60 + start_dt.minute
        new_end   = new_start + new_hours * 60

        for ex in existing:
            if not ex["time"]:
                continue
            try:
                ex_h, ex_m = map(int, ex["time"].split(":"))
            except Exception:
                continue
            ex_start = ex_h * 60 + ex_m
            ex_end   = ex_start + int(ex["hours"]) * 60
            if new_start < ex_end and new_end > ex_start:
                flash(f"{new_room_name} is already booked from {ex['time']} for {ex['hours']}h on that date.")
                conn.close()
                return render_template("reschedule.html", **tpl_ctx)

        new_total = new_room_row["price_per_hour"] * new_hours

        conn.execute(
            """INSERT INTO reschedule_requests
               (booking_id, new_room_id, new_date, new_time, new_hours, new_total, reason)
               VALUES (?,?,?,?,?,?,?)""",
            (booking_id, new_room_row["id"], new_date, new_time, new_hours, new_total, reason)
        )
        conn.execute("UPDATE bookings SET status='pending_reschedule' WHERE id=?", (booking_id,))
        conn.commit()
        conn.close()
        flash("Reschedule request submitted. Please wait for admin approval.")
        return redirect("/profile")

    conn.close()
    return render_template("reschedule.html", **tpl_ctx)


@app.route("/booking/cancel/<int:booking_id>", methods=["POST"])
def cancel_booking(booking_id):
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    b = conn.execute(
        "SELECT id, status, date, time FROM bookings WHERE id=? AND user_id=?",
        (booking_id, user_id)
    ).fetchone()

    if not b:
        flash("Booking not found.")
        conn.close()
        return redirect("/profile")

    if b["status"] == "checked_in":
        flash("Cannot cancel a booking that is already checked in.")
        conn.close()
        return redirect("/profile")

    if b["status"] == "cancelled":
        flash("This booking is already cancelled.")
        conn.close()
        return redirect("/profile")

    try:
        booking_dt = datetime.strptime(f"{b['date']} {b['time']}", "%Y-%m-%d %H:%M")
        if datetime.now() >= booking_dt - timedelta(hours=1):
            flash("Cancellations must be made at least 1 hour before the booking time.")
            conn.close()
            return redirect("/profile")
    except Exception:
        pass

    old_status = b["status"]
    conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
    conn.commit()
    conn.close()
    flash("Your booking has been cancelled.")
    return redirect("/profile")


@app.route("/api/availability")
def availability():
    bdate = request.args.get("date", "")
    room  = request.args.get("room", "")
    if not bdate:
        return jsonify([])

    conn = get_db()
    if room:
        rows = conn.execute(
            """SELECT b.time, b.hours FROM bookings b
               JOIN rooms r ON b.room_id=r.id
               WHERE r.name=? AND b.date=? AND b.status != 'cancelled'""",
            (room, bdate)
        ).fetchall()
        conn.close()
        return jsonify([{"time": r["time"], "hours": r["hours"]} for r in rows if r["time"]])
    else:
        rooms = conn.execute("SELECT id, name, capacity, price_per_hour, tag FROM rooms WHERE is_active=1 ORDER BY name").fetchall()
        result = []
        for rm in rooms:
            rows = conn.execute(
                "SELECT time, hours FROM bookings WHERE room_id=? AND date=? AND status != 'cancelled'",
                (rm["id"], bdate)
            ).fetchall()
            slots = [{"time": r["time"], "hours": r["hours"]} for r in rows if r["time"]]
            result.append({
                "name": rm["name"], "capacity": rm["capacity"],
                "price": rm["price_per_hour"], "tag": rm["tag"], "slots": slots
            })
        conn.close()
        return jsonify(result)


@app.route("/api/rate", methods=["POST"])
def submit_rating():
    if "user" not in session:
        return jsonify({"ok": False, "error": "Not logged in"}), 401
    data       = request.get_json()
    booking_id = int(data.get("booking_id", 0))
    stars      = int(data.get("stars", 0))
    comment    = data.get("comment", "").strip()

    if not 1 <= stars <= 5:
        return jsonify({"ok": False, "error": "Invalid rating"}), 400

    conn    = get_db()
    user_id = get_current_user_id(conn)

    b = conn.execute(
        "SELECT id FROM bookings WHERE id=? AND user_id=? AND status='checked_in'",
        (booking_id, user_id)
    ).fetchone()
    if not b:
        conn.close()
        return jsonify({"ok": False, "error": "Booking not eligible for rating"}), 400

    try:
        conn.execute(
            "INSERT INTO ratings(booking_id, user_id, stars, comment) VALUES (?,?,?,?)",
            (booking_id, user_id, stars, comment)
        )
        conn.commit()
    except Exception:
        conn.close()
        return jsonify({"ok": False, "error": "Already rated"}), 400

    conn.close()
    return jsonify({"ok": True})


@app.route("/how-it-works")
def how_it_works():
    return render_template("how_it_works.html")


@app.route("/pricing")
def pricing():
    conn = get_db()
    rooms = conn.execute("SELECT * FROM rooms WHERE is_active=1 ORDER BY name").fetchall()
    conn.close()
    return render_template("pricing.html", rooms=rooms)


@app.route("/profile")
def profile():
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")
    conn = get_db()
    user_id = get_current_user_id(conn)
    user = conn.execute(
        "SELECT u.id, u.username, u.is_admin, u.full_name, u.email, u.phone, u.avatar "
        "FROM users u WHERE u.id=?",
        (user_id,)
    ).fetchone()
    bookings = conn.execute(
        """SELECT b.id, b.date, b.time, b.hours, b.contact, b.notes, b.status, b.created_at,
                  r.name as room_type,
                  COALESCE(br.total, 0) as total
           FROM bookings b
           JOIN rooms r ON b.room_id=r.id
           LEFT JOIN booking_receipts br ON br.booking_id=b.id
           WHERE b.user_id=?
           ORDER BY b.date DESC, b.id DESC""",
        (user_id,)
    ).fetchall()
    unrated = conn.execute(
        """SELECT b.id, r.name as room_type, b.date, b.time
           FROM bookings b
           JOIN rooms r ON r.id = b.room_id
           LEFT JOIN ratings rt ON rt.booking_id = b.id
           WHERE b.user_id=? AND b.status='checked_in' AND rt.id IS NULL
           ORDER BY b.date DESC LIMIT 1""",
        (user_id,)
    ).fetchone()

    conn.close()
    return render_template("profile.html", user=user, bookings=bookings,
                           unrated=unrated)


@app.route("/profile/update", methods=["POST"])
def profile_update():
    if "user" not in session:
        return redirect("/login")
    if session.get("is_admin"):
        return redirect("/admin")

    full_name = request.form["full_name"].strip()
    email     = request.form["email"].strip()
    phone     = request.form["phone"].strip()
    new_pass  = request.form["password"].strip()

    conn = get_db()
    user_id = get_current_user_id(conn)

    avatar_filename = None
    file = request.files.get("avatar")
    if file and file.filename and allowed_file(file.filename):
        ext = file.filename.rsplit(".", 1)[1].lower()
        avatar_filename = secure_filename(f"{session['user']}_avatar.{ext}")
        file.save(os.path.join(app.config["UPLOAD_FOLDER"], avatar_filename))

    if new_pass and len(new_pass) < 8:
        flash("New password must be at least 8 characters.")
        conn.close()
        return redirect("/profile")

    if new_pass:
        conn.execute("UPDATE users SET password=? WHERE id=?", (new_pass, user_id))

    if avatar_filename:
        conn.execute(
            "UPDATE users SET full_name=?, email=?, phone=?, avatar=? WHERE id=?",
            (full_name, email, phone, avatar_filename, user_id)
        )
    else:
        conn.execute(
            "UPDATE users SET full_name=?, email=?, phone=? WHERE id=?",
            (full_name, email, phone, user_id)
        )

    conn.commit()
    conn.close()
    flash("Profile updated successfully.")
    return redirect("/profile")


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")


# ─── Admin routes ─────────────────────────────────────────────────────────────

def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect("/login")
        return f(*args, **kwargs)
    return decorated


@app.route("/admin")
@admin_required
def admin():
    today = date.today().isoformat()
    conn  = get_db()

    bookings = conn.execute(
        """SELECT b.id, b.date, b.time, b.hours, b.contact, b.notes, b.status, b.created_at,
                  u.username as user, r.name as room_type,
                  COALESCE(br.total, 0) as total
           FROM bookings b
           JOIN users u ON b.user_id=u.id
           JOIN rooms r ON b.room_id=r.id
           LEFT JOIN booking_receipts br ON br.booking_id=b.id
           ORDER BY b.date DESC, b.id DESC"""
    ).fetchall()

    users = conn.execute(
        """SELECT u.id, u.username, u.is_admin, u.full_name, u.email, u.phone,
                  COUNT(b.id) as booking_count
           FROM users u
           LEFT JOIN bookings b ON b.user_id = u.id AND b.status != 'cancelled'
           GROUP BY u.id ORDER BY u.id"""
    ).fetchall()
    rooms = conn.execute("SELECT * FROM rooms ORDER BY name").fetchall()

    today_bookings = conn.execute(
        """SELECT b.id, b.date, b.time, b.hours, b.status, b.notes,
                  u.username as user, r.name as room_type,
                  COALESCE(br.total, 0) as total
           FROM bookings b
           JOIN users u ON b.user_id=u.id
           JOIN rooms r ON b.room_id=r.id
           LEFT JOIN booking_receipts br ON br.booking_id=b.id
           WHERE b.date=? ORDER BY b.time""",
        (today,)
    ).fetchall()

    revenue = conn.execute(
        "SELECT COALESCE(SUM(total),0) as rev FROM booking_receipts"
    ).fetchone()["rev"]

    today_revenue = conn.execute(
        """SELECT COALESCE(SUM(br.total),0) as rev
           FROM bookings b
           JOIN booking_receipts br ON br.booking_id=b.id
           WHERE b.date=? AND b.status != 'cancelled'""",
        (today,)
    ).fetchone()["rev"]

    active_count = conn.execute(
        "SELECT COUNT(*) as cnt FROM bookings WHERE status='checked_in'"
    ).fetchone()["cnt"]

    reschedule_requests = conn.execute(
        """SELECT rr.id, rr.reason, rr.requested_at, rr.status,
                  rr.new_date, rr.new_time, rr.new_hours, rr.new_total,
                  b.id as booking_id, b.date as old_date, b.time as old_time,
                  b.hours as old_hours,
                  u.username,
                  ro.name as old_room,
                  rn.name as new_room
           FROM reschedule_requests rr
           JOIN bookings b ON b.id = rr.booking_id
           JOIN users u ON u.id = b.user_id
           JOIN rooms ro ON ro.id = b.room_id
           JOIN rooms rn ON rn.id = rr.new_room_id
           WHERE rr.status = 'pending'
           ORDER BY rr.requested_at DESC"""
    ).fetchall()

    pending_reschedule_count = len(reschedule_requests)

    payments = conn.execute(
        """SELECT p.id, p.gcash_ref, p.amount, p.status, p.submitted_at, p.verified_at,
                  p.admin_note, p.payment_method, p.paymongo_session,
                  u.username, b.id as booking_id, b.date, b.time, r.name as room_type
           FROM payments p
           JOIN users u ON u.id = p.user_id
           JOIN bookings b ON b.id = p.booking_id
           JOIN rooms r ON r.id = b.room_id
           ORDER BY p.submitted_at DESC"""
    ).fetchall()

    pending_payments_count = sum(1 for p in payments if p["status"] == "pending")

    conn.close()
    return render_template("admin.html",
        bookings=bookings, users=users, rooms=rooms,
        today=today, today_bookings=today_bookings,
        revenue=revenue, today_revenue=today_revenue,
        active_count=active_count,
        reschedule_requests=reschedule_requests,
        pending_reschedule_count=pending_reschedule_count,
        payments=payments,
        pending_payments_count=pending_payments_count,
    )


@app.route("/admin/add_room", methods=["POST"])
@admin_required
def add_room():
    name     = request.form["name"].strip()
    capacity = int(request.form["capacity"])
    price    = float(request.form["price"])
    tag      = request.form.get("tag", "").strip()
    conn = get_db()
    try:
        conn.execute("INSERT INTO rooms(name, capacity, price_per_hour, tag) VALUES (?,?,?,?)",
                     (name, capacity, price, tag))
        conn.commit()
        flash(f"Room '{name}' added.")
    except Exception:
        flash("Room name already exists.")
    conn.close()
    return redirect("/admin#rooms")


@app.route("/admin/delete_room/<int:room_id>", methods=["POST"])
@admin_required
def delete_room(room_id):
    conn = get_db()
    conn.execute("DELETE FROM rooms WHERE id=?", (room_id,))
    conn.commit()
    conn.close()
    flash("Room deleted.")
    return redirect("/admin#rooms")


@app.route("/admin/edit_room/<int:room_id>", methods=["POST"])
@admin_required
def edit_room(room_id):
    name     = request.form.get("name", "").strip()
    capacity = request.form.get("capacity", "").strip()
    price    = request.form.get("price", "").strip()
    tag      = request.form.get("tag", "").strip()
    if not name or not capacity or not price:
        flash("Name, capacity, and price are required.")
        return redirect("/admin#rooms")
    conn = get_db()
    try:
        conn.execute(
            "UPDATE rooms SET name=?, capacity=?, price_per_hour=?, tag=? WHERE id=?",
            (name, int(capacity), float(price), tag, room_id)
        )
        conn.commit()
        flash(f"Room updated successfully.")
    except Exception:
        flash("Room name already exists or invalid data.")
    conn.close()
    return redirect("/admin#rooms")


@app.route("/admin/toggle_room/<int:room_id>", methods=["POST"])
@admin_required
def toggle_room(room_id):
    conn = get_db()
    room = conn.execute("SELECT is_active FROM rooms WHERE id=?", (room_id,)).fetchone()
    new_status = 0 if room["is_active"] else 1
    conn.execute("UPDATE rooms SET is_active=? WHERE id=?", (new_status, room_id))
    conn.commit()
    conn.close()
    flash("Room status updated.")
    return redirect("/admin#rooms")


@app.route("/admin/checkin/<int:booking_id>", methods=["POST"])
@admin_required
def checkin(booking_id):
    conn = get_db()
    b = conn.execute(
        "SELECT b.status, b.user_id, b.date, b.time, r.name as room_type "
        "FROM bookings b JOIN rooms r ON b.room_id=r.id WHERE b.id=?",
        (booking_id,)
    ).fetchone()

    old_status = b["status"]
    new_status = "confirmed" if old_status == "checked_in" else "checked_in"
    conn.execute("UPDATE bookings SET status=? WHERE id=?", (new_status, booking_id))

    if new_status == "checked_in":
        msg = (f"You have been checked in for your booking on {b['date']} "
               f"at {b['time'] or 'N/A'} — {b['room_type']}. Enjoy your session!")

    conn.commit()
    conn.close()
    return redirect("/admin#bookings")


@app.route("/admin/delete_booking/<int:booking_id>", methods=["POST"])
@admin_required
def delete_booking(booking_id):
    conn = get_db()
    conn.execute("DELETE FROM bookings WHERE id=?", (booking_id,))
    conn.commit()
    conn.close()
    flash("Booking deleted.")
    return redirect("/admin#bookings")


@app.route("/admin/update_booking_status/<int:booking_id>", methods=["POST"])
@admin_required
def update_booking_status(booking_id):
    new_status = request.form.get("status", "").strip()
    allowed = {"confirmed", "cancelled", "checked_in", "pending_reschedule"}
    if new_status not in allowed:
        flash("Invalid status.")
        return redirect("/admin#bookings")
    conn = get_db()
    b = conn.execute("SELECT status, user_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not b:
        flash("Booking not found.")
        conn.close()
        return redirect("/admin#bookings")
    conn.execute("UPDATE bookings SET status=? WHERE id=?", (new_status, booking_id))
    conn.commit()
    conn.close()
    flash(f"Booking #{booking_id} status updated to {new_status}.")
    return redirect("/admin#bookings")


@app.route("/admin/payment/verify/<int:payment_id>", methods=["POST"])
@admin_required
def verify_payment(payment_id):
    conn = get_db()
    p = conn.execute(
        "SELECT p.booking_id, p.user_id FROM payments p WHERE p.id=?", (payment_id,)
    ).fetchone()
    if not p:
        flash("Payment not found.")
        conn.close()
        return redirect("/admin#payments")
    conn.execute(
        "UPDATE payments SET status='verified', verified_at=datetime('now','localtime') WHERE id=?",
        (payment_id,)
    )
    conn.commit()
    conn.close()
    flash("Payment verified.")
    return redirect("/admin#payments")


@app.route("/admin/payment/reject/<int:payment_id>", methods=["POST"])
@admin_required
def reject_payment(payment_id):
    admin_note = request.form.get("admin_note", "").strip() or "No reason provided."
    conn = get_db()
    p = conn.execute(
        "SELECT p.booking_id, p.user_id FROM payments p WHERE p.id=?", (payment_id,)
    ).fetchone()
    if not p:
        flash("Payment not found.")
        conn.close()
        return redirect("/admin#payments")
    conn.execute(
        "UPDATE payments SET status='rejected', admin_note=?, verified_at=datetime('now','localtime') WHERE id=?",
        (admin_note, payment_id)
    )
    conn.commit()
    conn.close()
    flash("Payment rejected.")
    return redirect("/admin#payments")


@app.route("/admin/delete_user/<int:user_id>", methods=["POST"])
@admin_required
def delete_user(user_id):
    conn = get_db()
    user = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
    if user and user["username"] == "admin":
        flash("Cannot delete the admin account.")
    else:
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()
        flash("User deleted.")
    conn.close()
    return redirect("/admin#users")


@app.route("/admin/update_user/<int:user_id>", methods=["POST"])
@admin_required
def update_user(user_id):
    new_username = request.form["username"].strip()
    new_password = request.form["password"].strip()
    conn = get_db()
    try:
        if new_password:
            conn.execute("UPDATE users SET username=?, password=? WHERE id=?",
                         (new_username, new_password, user_id))
        else:
            conn.execute("UPDATE users SET username=? WHERE id=?", (new_username, user_id))
        conn.commit()
        flash("User updated.")
    except Exception:
        flash("Username already taken.")
    conn.close()
    return redirect("/admin#users")


@app.route("/admin/reschedule/approve/<int:req_id>", methods=["POST"])
@admin_required
def approve_reschedule(req_id):
    conn = get_db()
    req = conn.execute(
        """SELECT rr.*, r.name as new_room_name, r.price_per_hour,
                  b.user_id, b.date as old_date, b.time as old_time,
                  ro.name as old_room
           FROM reschedule_requests rr
           JOIN rooms r ON r.id = rr.new_room_id
           JOIN bookings b ON b.id = rr.booking_id
           JOIN rooms ro ON ro.id = b.room_id
           WHERE rr.id=? AND rr.status='pending'""",
        (req_id,)
    ).fetchone()

    if not req:
        flash("Request not found or already processed.")
        conn.close()
        return redirect("/admin#reschedule")

    conn.execute(
        "UPDATE bookings SET room_id=?, date=?, time=?, hours=?, status='confirmed' WHERE id=?",
        (req["new_room_id"], req["new_date"], req["new_time"], req["new_hours"], req["booking_id"])
    )
    conn.execute(
        """INSERT INTO booking_receipts(booking_id, total, price_snapshot, hours_snapshot)
           VALUES (?,?,?,?)
           ON CONFLICT(booking_id) DO UPDATE SET
             total=excluded.total,
             price_snapshot=excluded.price_snapshot,
             hours_snapshot=excluded.hours_snapshot,
             issued_at=datetime('now','localtime')""",
        (req["booking_id"], req["new_total"], req["price_per_hour"], req["new_hours"])
    )
    conn.execute("UPDATE reschedule_requests SET status='approved' WHERE id=?", (req_id,))
    conn.commit()
    conn.close()
    flash("Reschedule approved.")
    return redirect("/admin#reschedule")


@app.route("/admin/reschedule/reject/<int:req_id>", methods=["POST"])
@admin_required
def reject_reschedule(req_id):
    conn = get_db()
    req = conn.execute(
        "SELECT rr.*, b.user_id FROM reschedule_requests rr JOIN bookings b ON b.id=rr.booking_id WHERE rr.id=? AND rr.status='pending'",
        (req_id,)
    ).fetchone()

    if not req:
        flash("Request not found or already processed.")
        conn.close()
        return redirect("/admin#reschedule")

    admin_note = request.form.get("reject_reason", "").strip() or "No reason provided."
    conn.execute("UPDATE bookings SET status='confirmed' WHERE id=?", (req["booking_id"],))
    conn.execute("UPDATE reschedule_requests SET status='rejected' WHERE id=?", (req_id,))
    conn.commit()
    conn.close()
    flash("Reschedule rejected.")
    return redirect("/admin#reschedule")


@app.route("/admin/reports")
@admin_required
def admin_reports():
    import json
    conn = get_db()

    monthly = conn.execute("""
        SELECT strftime('%Y-%m', b.date) as month,
               COALESCE(SUM(br.total), 0) as revenue,
               COUNT(b.id) as bookings
        FROM bookings b
        LEFT JOIN booking_receipts br ON br.booking_id = b.id
        WHERE b.status != 'cancelled'
          AND b.date >= date('now', '-12 months')
        GROUP BY month ORDER BY month
    """).fetchall()

    by_room = conn.execute("""
        SELECT r.name as room, r.tag,
               COALESCE(SUM(br.total), 0) as revenue,
               COUNT(b.id) as bookings,
               COALESCE(SUM(b.hours), 0) as total_hours
        FROM rooms r
        LEFT JOIN bookings b ON b.room_id = r.id AND b.status != 'cancelled'
        LEFT JOIN booking_receipts br ON br.booking_id = b.id
        GROUP BY r.id ORDER BY revenue DESC
    """).fetchall()

    by_dow = conn.execute("""
        SELECT CASE strftime('%w', b.date)
               WHEN '0' THEN 'Sun' WHEN '1' THEN 'Mon' WHEN '2' THEN 'Tue'
               WHEN '3' THEN 'Wed' WHEN '4' THEN 'Thu' WHEN '5' THEN 'Fri'
               ELSE 'Sat' END as dow,
               strftime('%w', b.date) as dow_num,
               COUNT(*) as bookings
        FROM bookings b WHERE b.status != 'cancelled'
        GROUP BY dow_num ORDER BY dow_num
    """).fetchall()

    top_users = conn.execute("""
        SELECT u.username, u.full_name,
               COUNT(b.id) as bookings,
               COALESCE(SUM(br.total), 0) as spent
        FROM users u
        LEFT JOIN bookings b ON b.user_id = u.id AND b.status != 'cancelled'
        LEFT JOIN booking_receipts br ON br.booking_id = b.id
        WHERE u.is_admin = 0
        GROUP BY u.id ORDER BY spent DESC LIMIT 10
    """).fetchall()

    totals = conn.execute("""
        SELECT COALESCE(SUM(br.total), 0) as total_revenue,
               COUNT(b.id) as total_bookings,
               COALESCE(SUM(b.hours), 0) as total_hours
        FROM bookings b
        LEFT JOIN booking_receipts br ON br.booking_id = b.id
        WHERE b.status != 'cancelled'
    """).fetchone()

    conn.close()

    monthly_labels  = json.dumps([r["month"] for r in monthly])
    monthly_revenue = json.dumps([round(r["revenue"], 2) for r in monthly])
    monthly_counts  = json.dumps([r["bookings"] for r in monthly])
    dow_labels      = json.dumps([r["dow"] for r in by_dow])
    dow_counts      = json.dumps([r["bookings"] for r in by_dow])
    room_labels     = json.dumps([r["room"] for r in by_room])
    room_revenue    = json.dumps([round(r["revenue"], 2) for r in by_room])

    return render_template("admin_reports.html",
        monthly=monthly, by_room=by_room, by_dow=by_dow, top_users=top_users,
        totals=totals,
        monthly_labels=monthly_labels, monthly_revenue=monthly_revenue,
        monthly_counts=monthly_counts,
        dow_labels=dow_labels, dow_counts=dow_counts,
        room_labels=room_labels, room_revenue=room_revenue,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
