import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, jsonify, render_template, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    from twilio.rest import Client as TwilioClient
except ImportError:
    TwilioClient = None

try:
    import stripe
except ImportError:
    stripe = None

app = Flask(__name__)

# Trust X-Forwarded-Proto / X-Forwarded-Host from Cloudflare Tunnel, Render, Railway, etc.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

DB_PATH = os.environ.get("ERICALL_DB_PATH", "ericall.db")
JWT_SECRET = os.environ.get("ERICALL_JWT_SECRET", "dev-secret-change-in-production")
DEV_OTP_CODE = os.environ.get("ERICALL_DEV_OTP", "123456")

# Android / PWABuilder Digital Asset Links Configuration
ANDROID_PACKAGE_NAME = os.environ.get("ERICALL_ANDROID_PACKAGE", "com.ericall.app")
ANDROID_SHA256_CERT = os.environ.get("ERICALL_SIGNING_SHA256", "").strip()

# Twilio Configuration
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "ACa2d6211e60124cce767a54dc75ba831a")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "b7eaf8187076e3260e4c30d4268cf26e")
TWILIO_PHONE_NUMBER = os.environ.get("TWILIO_PHONE_NUMBER", "+251945473168")

# Stripe Configuration
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "").strip()
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY", "").strip()
if stripe and STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

RATES_TABLE = [
    {"country": "AF", "name": "Afghanistan", "flag": "🇦🇫", "prefix": "+93", "rate_usd_per_min": 0.24},
    {"country": "AL", "name": "Albania", "flag": "🇦🇱", "prefix": "+355", "rate_usd_per_min": 0.08},
    {"country": "DZ", "name": "Algeria", "flag": "🇩🇿", "prefix": "+213", "rate_usd_per_min": 0.14},
    {"country": "ER", "name": "Eritrea", "flag": "🇪🇷", "prefix": "+291", "rate_usd_per_min": 0.21},
    {"country": "ET", "name": "Ethiopia", "flag": "🇪🇹", "prefix": "+251", "rate_usd_per_min": 0.14},
    {"country": "US", "name": "United States", "flag": "🇺🇸", "prefix": "+1", "rate_usd_per_min": 0.02},
    {"country": "GB", "name": "United Kingdom", "flag": "🇬🇧", "prefix": "+44", "rate_usd_per_min": 0.03},
    {"country": "DE", "name": "Germany", "flag": "🇩🇪", "prefix": "+49", "rate_usd_per_min": 0.04},
    {"country": "SE", "name": "Sweden", "flag": "🇸🇪", "prefix": "+46", "rate_usd_per_min": 0.03},
    {"country": "NO", "name": "Norway", "flag": "🇳🇴", "prefix": "+47", "rate_usd_per_min": 0.04},
    {"country": "CH", "name": "Switzerland", "flag": "🇨🇭", "prefix": "+41", "rate_usd_per_min": 0.05},
    {"country": "CA", "name": "Canada", "flag": "🇨🇦", "prefix": "+1", "rate_usd_per_min": 0.02},
    {"country": "AU", "name": "Australia", "flag": "🇦🇺", "prefix": "+61", "rate_usd_per_min": 0.03},
    {"country": "AE", "name": "UAE", "flag": "🇦🇪", "prefix": "+971", "rate_usd_per_min": 0.16},
    {"country": "SA", "name": "Saudi Arabia", "flag": "🇸🇦", "prefix": "+966", "rate_usd_per_min": 0.12},
    {"country": "KE", "name": "Kenya", "flag": "🇰🇪", "prefix": "+254", "rate_usd_per_min": 0.09},
    {"country": "SD", "name": "Sudan", "flag": "🇸🇩", "prefix": "+249", "rate_usd_per_min": 0.18},
    {"country": "UG", "name": "Uganda", "flag": "🇺🇬", "prefix": "+256", "rate_usd_per_min": 0.11},
]

ESIM_PLANS = [
    {"id": "esim_ea_5gb", "region": "East Africa & Horn", "flag": "🇪🇷", "data": "5 GB · 15 Days", "price_usd": 14.00},
    {"id": "esim_eu_10gb", "region": "Europe (30 Countries)", "flag": "🇪🇺", "data": "10 GB · 30 Days", "price_usd": 18.00},
    {"id": "esim_us_10gb", "region": "United States & Canada", "flag": "🇺🇸", "data": "10 GB · 30 Days", "price_usd": 16.00},
    {"id": "esim_gl_5gb", "region": "Global Travel Pass", "flag": "🌐", "data": "5 GB · 30 Days", "price_usd": 22.00},
]


@app.after_request
def add_global_headers(response):
    origin = request.headers.get("Origin", "*")
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, Idempotency-Key"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


@app.route("/<path:dummy>", methods=["OPTIONS"])
def handle_options(dummy):
    return ("", 204)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db() -> sqlite3.Connection:
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    conn = get_db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                phone_e164 TEXT UNIQUE NOT NULL,
                full_name TEXT DEFAULT '',
                email TEXT DEFAULT '',
                stripe_customer_id TEXT DEFAULT '',
                balance_usd REAL NOT NULL DEFAULT 1.00,
                reserved_usd REAL NOT NULL DEFAULT 0.00,
                currency TEXT NOT NULL DEFAULT 'USD',
                language TEXT NOT NULL DEFAULT 'EN',
                auto_record INTEGER NOT NULL DEFAULT 0,
                dark_theme INTEGER NOT NULL DEFAULT 0,
                ask_quality INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payment_methods (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                stripe_pm_id TEXT NOT NULL,
                brand TEXT NOT NULL,
                last4 TEXT NOT NULL,
                exp_month INTEGER NOT NULL,
                exp_year INTEGER NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS otp_challenges (
                phone_e164 TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS refresh_tokens (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at REAL NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                phone_e164 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS topup_intents (
                payment_intent_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                idempotency_key TEXT UNIQUE NOT NULL,
                amount_usd REAL NOT NULL,
                method TEXT NOT NULL DEFAULT 'card',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                amount_usd REAL NOT NULL,
                reference_id TEXT,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS calls (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                to_number TEXT NOT NULL,
                country_name TEXT NOT NULL DEFAULT 'International',
                rate_usd_per_min REAL NOT NULL DEFAULT 0.21,
                reserved_usd REAL NOT NULL DEFAULT 0.00,
                billed_usd REAL NOT NULL DEFAULT 0.00,
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                recorded INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ringing',
                started_at TEXT NOT NULL,
                answered_at REAL,
                ended_at TEXT,
                last_billed_at REAL,
                provider_sid TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS esim_orders (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                region TEXT NOT NULL,
                data_plan TEXT NOT NULL,
                price_usd REAL NOT NULL,
                iccid TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            """
        )

        ensure_column(conn, "users", "full_name", "TEXT DEFAULT ''")
        ensure_column(conn, "users", "email", "TEXT DEFAULT ''")
        ensure_column(conn, "users", "stripe_customer_id", "TEXT DEFAULT ''")
        ensure_column(conn, "users", "currency", "TEXT NOT NULL DEFAULT 'USD'")
        ensure_column(conn, "users", "language", "TEXT NOT NULL DEFAULT 'EN'")
        ensure_column(conn, "users", "auto_record", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "users", "dark_theme", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "users", "ask_quality", "INTEGER NOT NULL DEFAULT 1")
        ensure_column(conn, "topup_intents", "method", "TEXT NOT NULL DEFAULT 'card'")
        ensure_column(conn, "wallet_transactions", "note", "TEXT DEFAULT ''")
        ensure_column(conn, "calls", "country_name", "TEXT NOT NULL DEFAULT 'International'")
        ensure_column(conn, "calls", "rate_usd_per_min", "REAL NOT NULL DEFAULT 0.21")
        ensure_column(conn, "calls", "reserved_usd", "REAL NOT NULL DEFAULT 0.00")
        ensure_column(conn, "calls", "billed_usd", "REAL NOT NULL DEFAULT 0.00")
        ensure_column(conn, "calls", "duration_seconds", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "calls", "recorded", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(conn, "calls", "status", "TEXT NOT NULL DEFAULT 'ringing'")
        ensure_column(conn, "calls", "started_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(conn, "calls", "answered_at", "REAL")
        ensure_column(conn, "calls", "ended_at", "TEXT")
        ensure_column(conn, "calls", "last_billed_at", "REAL")
        ensure_column(conn, "calls", "provider_sid", "TEXT")

        conn.commit()
    finally:
        conn.close()


def error_response(code: str, message: str, status: int = 400):
    return jsonify({"error": {"code": code, "message": message}}), status


def sign_token(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(JWT_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_token(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    expected = hmac.new(JWT_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = body + "=" * (-len(body) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded).decode())
    except Exception:
        return None
    if data.get("exp", 0) < time.time():
        return None
    return data


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return error_response("UNAUTHORIZED", "Missing Bearer token", 401)
        token = auth_header.split(" ", 1)[1].strip()
        claims = verify_token(token)
        if not claims or not claims.get("sub"):
            return error_response("UNAUTHORIZED", "Invalid or expired token", 401)
        request.user_id = claims["sub"]
        return fn(*args, **kwargs)

    return wrapper


def stripe_live_enabled() -> bool:
    return bool(stripe and STRIPE_SECRET_KEY and STRIPE_PUBLISHABLE_KEY)


def get_or_create_stripe_customer(conn: sqlite3.Connection, user: sqlite3.Row) -> str:
    if user["stripe_customer_id"]:
        return user["stripe_customer_id"]
    if not stripe_live_enabled():
        cust_id = f"cus_local_{uuid.uuid4().hex[:12]}"
    else:
        customer = stripe.Customer.create(
            phone=user["phone_e164"],
            name=user["full_name"] or None,
            email=user["email"] or None,
            metadata={"ericall_user_id": user["id"]},
        )
        cust_id = customer.id
    conn.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ?", (cust_id, user["id"]))
    conn.commit()
    return cust_id


def lookup_rate(to_number: str) -> dict:
    sorted_rates = sorted(RATES_TABLE, key=lambda r: len(r["prefix"]), reverse=True)
    for item in sorted_rates:
        if to_number.startswith(item["prefix"]):
            return item
    return {"country": "INTL", "name": "International", "flag": "🌐", "prefix": "+", "rate_usd_per_min": 0.21}


def get_twilio_client():
    if not TwilioClient or not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN:
        return None
    return TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)


def place_twilio_call(to_number: str) -> tuple[str | None, str | None]:
    client = get_twilio_client()
    if not client:
        return None, "Twilio SDK or credentials not configured"
    try:
        call = client.calls.create(
            to=to_number,
            from_=TWILIO_PHONE_NUMBER,
            twiml="<Response><Say>Connecting your Eri Call.</Say><Pause length='30'/></Response>",
        )
        return call.sid, None
    except Exception as exc:
        return None, str(exc)


def hangup_twilio_call(provider_sid: str | None) -> None:
    if not provider_sid:
        return
    client = get_twilio_client()
    if not client:
        return
    try:
        client.calls(provider_sid).update(status="completed")
    except Exception:
        pass


def get_or_create_user(
    conn: sqlite3.Connection, phone_e164: str, full_name: str = "", email: str = ""
) -> tuple[sqlite3.Row, bool]:
    row = conn.execute("SELECT * FROM users WHERE phone_e164 = ?", (phone_e164,)).fetchone()
    if row:
        if full_name or email:
            conn.execute(
                "UPDATE users SET full_name = COALESCE(NULLIF(?, ''), full_name), email = COALESCE(NULLIF(?, ''), email) WHERE id = ?",
                (full_name, email, row["id"]),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return row, False

    uid = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO users (id, phone_e164, full_name, email, balance_usd, reserved_usd, created_at)
        VALUES (?, ?, ?, ?, 1.00, 0.00, ?)
        """,
        (uid, phone_e164, full_name, email, utc_now_iso()),
    )
    return conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone(), True


def issue_token_pair(conn: sqlite3.Connection, user_id: str) -> dict:
    now = time.time()
    access = sign_token({"sub": user_id, "iat": now, "exp": now + 3600})
    refresh = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO refresh_tokens (token, user_id, expires_at, revoked) VALUES (?, ?, ?, 0)",
        (refresh, user_id, now + 86400 * 14),
    )
    return {"access_token": access, "refresh_token": refresh, "expires_in": 3600}


def settle_active_call(conn: sqlite3.Connection, call_id: str, user_id: str, finalize: bool = False) -> dict | None:
    call = conn.execute(
        "SELECT * FROM calls WHERE id = ? AND user_id = ?",
        (call_id, user_id),
    ).fetchone()
    if not call:
        return None

    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    now = time.time()
    status = call["status"]
    rate = float(call["rate_usd_per_min"] or 0.21)
    billed_so_far = float(call["billed_usd"] or 0.0)
    reserved_so_far = float(call["reserved_usd"] or 0.0)
    duration_sec = int(call["duration_seconds"] or 0)

    if status == "active" and call["answered_at"]:
        anchor = call["last_billed_at"] or call["answered_at"]
        elapsed = max(0.0, now - float(anchor))
        duration_sec = max(duration_sec, int(now - float(call["answered_at"])))
        incremental_charge = round((elapsed / 60.0) * rate, 4)
        available = max(0.0, float(user["balance_usd"]) - float(user["reserved_usd"]))
        actual_charge = min(incremental_charge, available)

        new_balance = round(float(user["balance_usd"]) - actual_charge, 4)
        new_billed = round(billed_so_far + actual_charge, 4)
        conn.execute("UPDATE users SET balance_usd = ? WHERE id = ?", (new_balance, user_id))

        if finalize or new_balance <= 0.001:
            final_status = "completed"
            release_res = max(0.0, reserved_so_far - actual_charge)
            new_reserved = max(0.0, round(float(user["reserved_usd"]) - release_res, 4))
            conn.execute("UPDATE users SET reserved_usd = ? WHERE id = ?", (new_reserved, user_id))
            conn.execute(
                """
                UPDATE calls
                SET status = ?, billed_usd = ?, reserved_usd = 0.0,
                    duration_seconds = ?, last_billed_at = ?, ended_at = ?
                WHERE id = ?
                """,
                (final_status, new_billed, duration_sec, now, utc_now_iso(), call_id),
            )
        else:
            conn.execute(
                """
                UPDATE calls
                SET billed_usd = ?, duration_seconds = ?, last_billed_at = ?
                WHERE id = ?
                """,
                (new_billed, duration_sec, now, call_id),
            )
    elif finalize:
        new_reserved = max(0.0, round(float(user["reserved_usd"]) - reserved_so_far, 4))
        final_status = "canceled" if status == "ringing" else status
        conn.execute("UPDATE users SET reserved_usd = ? WHERE id = ?", (new_reserved, user_id))
        conn.execute(
            """
            UPDATE calls
            SET status = ?, reserved_usd = 0.0, duration_seconds = ?, ended_at = ?
            WHERE id = ?
            """,
            (final_status, duration_sec, utc_now_iso(), call_id),
        )

    conn.commit()
    updated_call = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    updated_user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    avail = max(0.0, float(updated_user["balance_usd"]) - float(updated_user["reserved_usd"]))
    mins_remaining = (avail / rate) if rate > 0 else 0.0
    return {
        "call": dict(updated_call),
        "available_usd": round(avail, 2),
        "minutes_remaining": round(mins_remaining, 2),
    }


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "ericall"})


@app.route("/")
def index():
    return render_template("index.html", stripe_publishable_key=STRIPE_PUBLISHABLE_KEY)


@app.get("/manifest.json")
@app.get("/static/manifest.json")
def manifest_json():
    resp = send_from_directory("static", "manifest.json", mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory("static", "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/.well-known/assetlinks.json")
def assetlinks_json():
    fingerprints = [fp.strip().upper() for fp in ANDROID_SHA256_CERT.split(",") if fp.strip()]
    return jsonify(
        [
            {
                "relation": ["delegate_permission/common.handle_all_urls"],
                "target": {
                    "namespace": "android_app",
                    "package_name": ANDROID_PACKAGE_NAME,
                    "sha256_cert_fingerprints": fingerprints,
                },
            }
        ]
    )


@app.post("/auth/otp/request")
def otp_request():
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone_e164") or "").strip()
    if not re.match(r"^\+\d{7,15}$", phone):
        return error_response("INVALID_PHONE", "Use E.164 format, e.g. +251945473168")

    code_hash = hashlib.sha256(DEV_OTP_CODE.encode()).hexdigest()
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO otp_challenges (phone_e164, code_hash, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(phone_e164) DO UPDATE SET code_hash = excluded.code_hash, expires_at = excluded.expires_at
            """,
            (phone, code_hash, time.time() + 300),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"sent": True, "dev_hint": f"Use test code {DEV_OTP_CODE}"})


@app.post("/auth/otp/verify")
def otp_verify():
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone_e164") or "").strip()
    code = (data.get("code") or "").strip()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    if not re.match(r"^\+\d{7,15}$", phone) or not code:
        return error_response("INVALID_INPUT", "Phone and 6-digit code are required")

    conn = get_db()
    try:
        challenge = conn.execute(
            "SELECT * FROM otp_challenges WHERE phone_e164 = ?", (phone,)
        ).fetchone()
        valid = False
        if challenge and challenge["expires_at"] > time.time():
            given_hash = hashlib.sha256(code.encode()).hexdigest()
            valid = hmac.compare_digest(given_hash, challenge["code_hash"])
        elif code == DEV_OTP_CODE:
            valid = True

        if not valid:
            return error_response("INVALID_OTP", "Verification code is invalid or expired", 401)

        conn.execute("DELETE FROM otp_challenges WHERE phone_e164 = ?", (phone,))
        user, is_new = get_or_create_user(conn, phone, full_name=full_name, email=email)
        cards = conn.execute(
            "SELECT id, brand, last4, exp_month, exp_year, is_default FROM payment_methods WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        tokens = issue_token_pair(conn, user["id"])
        conn.commit()
        return jsonify(
            {
                "user_id": user["id"],
                "phone_e164": phone,
                "is_new_user": is_new,
                "has_saved_card": len(cards) > 0,
                "cards": [dict(c) for c in cards],
                **tokens,
            }
        )
    finally:
        conn.close()


@app.post("/auth/refresh")
def auth_refresh():
    data = request.get_json(silent=True) or {}
    rtok = (data.get("refresh_token") or "").strip()
    if not rtok:
        return error_response("INVALID_TOKEN", "refresh_token is required", 401)

    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM refresh_tokens WHERE token = ?", (rtok,)).fetchone()
        if not row or row["revoked"] or row["expires_at"] < time.time():
            return error_response("INVALID_TOKEN", "Refresh token invalid or expired", 401)
        conn.execute("UPDATE refresh_tokens SET revoked = 1 WHERE token = ?", (rtok,))
        tokens = issue_token_pair(conn, row["user_id"])
        conn.commit()
        return jsonify(tokens)
    finally:
        conn.close()


@app.delete("/account")
@require_auth
def delete_account():
    conn = get_db()
    try:
        conn.execute("DELETE FROM users WHERE id = ?", (request.user_id,))
        conn.commit()
        return jsonify({"deleted": True})
    finally:
        conn.close()


@app.post("/billing/setup-intent")
@require_auth
def create_setup_intent():
    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        if not user:
            return error_response("NOT_FOUND", "User not found", 404)

        customer_id = get_or_create_stripe_customer(conn, user)

        if not stripe_live_enabled():
            return jsonify(
                {
                    "stripe_live": False,
                    "publishable_key": "",
                    "client_secret": f"seti_local_secret_{uuid.uuid4().hex[:16]}",
                    "customer_id": customer_id,
                }
            )

        setup_intent = stripe.SetupIntent.create(
            customer=customer_id,
            automatic_payment_methods={"enabled": True},
            usage="off_session",
        )
        return jsonify(
            {
                "stripe_live": True,
                "publishable_key": STRIPE_PUBLISHABLE_KEY,
                "client_secret": setup_intent.client_secret,
                "customer_id": customer_id,
            }
        )
    except Exception as exc:
        return error_response("STRIPE_ERROR", str(exc), 400)
    finally:
        conn.close()


@app.post("/billing/confirm-card")
@require_auth
def confirm_card():
    data = request.get_json(silent=True) or {}
    setup_intent_id = (data.get("setup_intent_id") or "").strip()

    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        if not user:
            return error_response("NOT_FOUND", "User not found", 404)

        if stripe_live_enabled() and setup_intent_id and not setup_intent_id.startswith("seti_local_"):
            si = stripe.SetupIntent.retrieve(setup_intent_id, expand=["payment_method"])
            if si.status != "succeeded":
                return error_response("SETUP_INCOMPLETE", f"Card setup status: {si.status}")
            pm = si.payment_method
            pm_id = pm.id
            card_obj = pm.card
            brand = (card_obj.brand or "card").upper()
            last4 = card_obj.last4 or "4242"
            exp_month = int(card_obj.exp_month or 12)
            exp_year = int(card_obj.exp_year or 2029)
            if user["stripe_customer_id"]:
                stripe.Customer.modify(
                    user["stripe_customer_id"],
                    invoice_settings={"default_payment_method": pm_id},
                )
        else:
            raw_num = re.sub(r"\D", "", str(data.get("test_card_number") or "4242"))
            last4 = raw_num[-4:] if len(raw_num) >= 4 else "4242"
            brand = "VISA" if raw_num.startswith("4") else ("MASTERCARD" if raw_num.startswith("5") else "CARD")
            exp_month = int(data.get("exp_month") or 12)
            exp_year = int(data.get("exp_year") or 2029)
            pm_id = f"pm_local_{uuid.uuid4().hex[:14]}"

        conn.execute("UPDATE payment_methods SET is_default = 0 WHERE user_id = ?", (request.user_id,))
        row_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO payment_methods (id, user_id, stripe_pm_id, brand, last4, exp_month, exp_year, is_default, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (row_id, request.user_id, pm_id, brand, last4, exp_month, exp_year, utc_now_iso()),
        )
        conn.commit()
        cards = conn.execute(
            "SELECT id, brand, last4, exp_month, exp_year, is_default FROM payment_methods WHERE user_id = ? ORDER BY created_at DESC",
            (request.user_id,),
        ).fetchall()
        return jsonify({"saved": True, "cards": [dict(c) for c in cards]})
    except Exception as exc:
        return error_response("CARD_SAVE_FAILED", str(exc), 400)
    finally:
        conn.close()


@app.get("/wallet")
@require_auth
def get_wallet():
    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        if not user:
            return error_response("NOT_FOUND", "User not found", 404)
        cards = conn.execute(
            "SELECT id, brand, last4, exp_month, exp_year, is_default FROM payment_methods WHERE user_id = ? ORDER BY created_at DESC",
            (request.user_id,),
        ).fetchall()
        bal = float(user["balance_usd"])
        res_amt = float(user["reserved_usd"])
        avail = max(0.0, bal - res_amt)
        return jsonify(
            {
                "phone_e164": user["phone_e164"],
                "full_name": user["full_name"] or "",
                "email": user["email"] or "",
                "balance_usd": round(bal, 2),
                "reserved_usd": round(res_amt, 2),
                "available_usd": round(avail, 2),
                "rate_usd_per_min": 0.21,
                "currency": user["currency"] or "USD",
                "language": user["language"] or "EN",
                "auto_record": bool(user["auto_record"]),
                "dark_theme": bool(user["dark_theme"]),
                "ask_quality": bool(user["ask_quality"]),
                "rates": RATES_TABLE,
                "esim_plans": ESIM_PLANS,
                "cards": [dict(c) for c in cards],
            }
        )
    finally:
        conn.close()


@app.post("/settings")
@require_auth
def update_settings():
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        if not user:
            return error_response("NOT_FOUND", "User not found", 404)

        currency = (data.get("currency") or user["currency"] or "USD").upper()
        if currency not in ("USD", "ETB"):
            currency = "USD"
        language = (data.get("language") or user["language"] or "EN").upper()
        auto_record = 1 if ("auto_record" in data and data.get("auto_record")) else (
            user["auto_record"] if "auto_record" not in data else 0
        )
        dark_theme = 1 if ("dark_theme" in data and data.get("dark_theme")) else (
            user["dark_theme"] if "dark_theme" not in data else 0
        )
        ask_quality = 1 if ("ask_quality" in data and data.get("ask_quality")) else (
            user["ask_quality"] if "ask_quality" not in data else 0
        )

        conn.execute(
            """
            UPDATE users
            SET currency = ?, language = ?, auto_record = ?, dark_theme = ?, ask_quality = ?
            WHERE id = ?
            """,
            (currency, language, auto_record, dark_theme, ask_quality, request.user_id),
        )
        conn.commit()
        return jsonify(
            {
                "currency": currency,
                "language": language,
                "auto_record": bool(auto_record),
                "dark_theme": bool(dark_theme),
                "ask_quality": bool(ask_quality),
            }
        )
    finally:
        conn.close()


@app.post("/wallet/topup/intent")
@require_auth
def topup_intent():
    data = request.get_json(silent=True) or {}
    idem_key = (request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "").strip()
    amount = float(data.get("amount_usd") or 0)
    method = (data.get("method") or "card").strip()
    email = (data.get("email") or "").strip()
    if not idem_key:
        return error_response("MISSING_IDEMPOTENCY", "Idempotency-Key is required")
    if amount <= 0 or amount > 1000:
        return error_response("INVALID_AMOUNT", "Amount must be between $1 and $1000")

    conn = get_db()
    try:
        if email:
            conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, request.user_id))

        existing = conn.execute(
            "SELECT * FROM topup_intents WHERE idempotency_key = ?", (idem_key,)
        ).fetchone()
        if existing:
            return jsonify({"payment_intent_id": existing["payment_intent_id"], "status": existing["status"]})

        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        default_card = conn.execute(
            "SELECT * FROM payment_methods WHERE user_id = ? AND is_default = 1 LIMIT 1",
            (request.user_id,),
        ).fetchone()

        if (
            method == "card"
            and stripe_live_enabled()
            and user["stripe_customer_id"]
            and default_card
            and not default_card["stripe_pm_id"].startswith("pm_local_")
        ):
            pi = stripe.PaymentIntent.create(
                amount=int(round(amount * 100)),
                currency="usd",
                customer=user["stripe_customer_id"],
                payment_method=default_card["stripe_pm_id"],
                off_session=True,
                confirm=True,
                idempotency_key=idem_key,
            )
            intent_id = pi.id
            status = "succeeded" if pi.status == "succeeded" else "requires_confirmation"
        else:
            intent_id = f"pi_{uuid.uuid4().hex[:16]}"
            status = "requires_confirmation"

        conn.execute(
            """
            INSERT INTO topup_intents (payment_intent_id, user_id, idempotency_key, amount_usd, method, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (intent_id, request.user_id, idem_key, amount, method, status, utc_now_iso()),
        )
        if status == "succeeded":
            conn.execute("UPDATE users SET balance_usd = round(balance_usd + ?, 4) WHERE id = ?", (amount, request.user_id))
            conn.execute(
                """
                INSERT INTO wallet_transactions (id, user_id, tx_type, amount_usd, reference_id, note, created_at)
                VALUES (?, ?, 'topup', ?, ?, ?, ?)
                """,
                (str(uuid.uuid4()), request.user_id, amount, intent_id, f"Top up ({method})", utc_now_iso()),
            )
        conn.commit()
        return jsonify({"payment_intent_id": intent_id, "status": status, "method": method})
    except Exception as exc:
        return error_response("STRIPE_CHARGE_ERROR", str(exc), 400)
    finally:
        conn.close()


@app.post("/wallet/topup/confirm")
@require_auth
def topup_confirm():
    data = request.get_json(silent=True) or {}
    idem_key = (request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "").strip()
    intent_id = (data.get("payment_intent_id") or "").strip()
    if not idem_key or not intent_id:
        return error_response("INVALID_REQUEST", "idempotency_key and payment_intent_id required")

    conn = get_db()
    try:
        intent = conn.execute(
            "SELECT * FROM topup_intents WHERE payment_intent_id = ? AND user_id = ?",
            (intent_id, request.user_id),
        ).fetchone()
        if not intent:
            return error_response("NOT_FOUND", "Top-up intent not found", 404)

        if intent["status"] != "succeeded":
            amt = float(intent["amount_usd"])
            method = intent["method"] or "card"
            conn.execute("UPDATE topup_intents SET status = 'succeeded' WHERE payment_intent_id = ?", (intent_id,))
            conn.execute("UPDATE users SET balance_usd = round(balance_usd + ?, 4) WHERE id = ?", (amt, request.user_id))
            conn.execute(
                """
                INSERT INTO wallet_transactions (id, user_id, tx_type, amount_usd, reference_id, note, created_at)
                VALUES (?, ?, 'topup', ?, ?, ?, ?)
                """,
                (str(uuid.uuid4()), request.user_id, amt, intent_id, f"Top up ({method})", utc_now_iso()),
            )
            conn.commit()

        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        return jsonify({"status": "succeeded", "balance_usd": round(float(user["balance_usd"]), 2)})
    finally:
        conn.close()


@app.post("/wallet/share")
@require_auth
def share_balance():
    data = request.get_json(silent=True) or {}
    recipient_phone = re.sub(r"[\s\-()]", "", (data.get("recipient_phone") or "").strip())
    amount = round(float(data.get("amount_usd") or 0), 2)
    if not re.match(r"^\+\d{7,15}$", recipient_phone):
        return error_response("INVALID_PHONE", "Enter a valid recipient phone number with + country code")
    if amount <= 0:
        return error_response("INVALID_AMOUNT", "Enter an amount greater than $0")

    conn = get_db()
    try:
        sender = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        avail = max(0.0, float(sender["balance_usd"]) - float(sender["reserved_usd"]))
        if avail < amount:
            return error_response("INSUFFICIENT_FUNDS", "Insufficient available balance to share", 402)
        if sender["phone_e164"] == recipient_phone:
            return error_response("SAME_ACCOUNT", "Cannot share balance to your own number")

        recipient, _ = get_or_create_user(conn, recipient_phone)
        conn.execute("UPDATE users SET balance_usd = round(balance_usd - ?, 4) WHERE id = ?", (amount, sender["id"]))
        conn.execute("UPDATE users SET balance_usd = round(balance_usd + ?, 4) WHERE id = ?", (amount, recipient["id"]))

        now_iso = utc_now_iso()
        ref = f"shr_{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO wallet_transactions (id, user_id, tx_type, amount_usd, reference_id, note, created_at)
            VALUES (?, ?, 'share_out', ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), sender["id"], -amount, ref, f"Sent to {recipient_phone}", now_iso),
        )
        conn.execute(
            """
            INSERT INTO wallet_transactions (id, user_id, tx_type, amount_usd, reference_id, note, created_at)
            VALUES (?, ?, 'share_in', ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), recipient["id"], amount, ref, f"From {sender['phone_e164']}", now_iso),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (sender["id"],)).fetchone()
        return jsonify({"shared": True, "amount_usd": amount, "to": recipient_phone, "balance_usd": round(float(updated["balance_usd"]), 2)})
    finally:
        conn.close()


@app.get("/wallet/transactions")
@require_auth
def wallet_transactions():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM wallet_transactions WHERE user_id = ? ORDER BY created_at DESC LIMIT 40",
            (request.user_id,),
        ).fetchall()
        return jsonify({"items": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.post("/esim/order")
@require_auth
def order_esim():
    data = request.get_json(silent=True) or {}
    plan_id = (data.get("plan_id") or "").strip()
    plan = next((p for p in ESIM_PLANS if p["id"] == plan_id), None)
    if not plan:
        return error_response("INVALID_PLAN", "Select a valid travel eSIM plan")

    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        avail = max(0.0, float(user["balance_usd"]) - float(user["reserved_usd"]))
        price = float(plan["price_usd"])
        if avail < price:
            return error_response("INSUFFICIENT_FUNDS", f"Top up at least US${price:.2f} to activate this eSIM", 402)

        order_id = f"esim_{uuid.uuid4().hex[:12]}"
        iccid = f"8929100{int(time.time())}{uuid.uuid4().hex[:4].upper()}"
        now_iso = utc_now_iso()
        conn.execute("UPDATE users SET balance_usd = round(balance_usd - ?, 4) WHERE id = ?", (price, request.user_id))
        conn.execute(
            """
            INSERT INTO esim_orders (id, user_id, plan_id, region, data_plan, price_usd, iccid, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, request.user_id, plan["id"], plan["region"], plan["data"], price, iccid, now_iso),
        )
        conn.execute(
            """
            INSERT INTO wallet_transactions (id, user_id, tx_type, amount_usd, reference_id, note, created_at)
            VALUES (?, ?, 'esim', ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), request.user_id, -price, order_id, f"eSIM: {plan['region']}", now_iso),
        )
        conn.commit()
        orders = conn.execute(
            "SELECT * FROM esim_orders WHERE user_id = ? ORDER BY created_at DESC",
            (request.user_id,),
        ).fetchall()
        return jsonify({"ordered": True, "iccid": iccid, "orders": [dict(o) for o in orders]})
    finally:
        conn.close()


@app.get("/esim/orders")
@require_auth
def list_esim_orders():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM esim_orders WHERE user_id = ? ORDER BY created_at DESC",
            (request.user_id,),
        ).fetchall()
        return jsonify({"plans": ESIM_PLANS, "orders": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.get("/contacts")
@require_auth
def list_contacts():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM contacts WHERE user_id = ? ORDER BY name ASC",
            (request.user_id,),
        ).fetchall()
        return jsonify({"items": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.post("/contacts")
@require_auth
def add_contact():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    phone = re.sub(r"[\s\-()]", "", (data.get("phone_e164") or "").strip())
    if not name or not re.match(r"^\+\d{7,15}$", phone):
        return error_response("INVALID_CONTACT", "Provide a contact name and valid +country phone number")

    cid = str(uuid.uuid4())
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO contacts (id, user_id, name, phone_e164, created_at) VALUES (?, ?, ?, ?, ?)",
            (cid, request.user_id, name, phone, utc_now_iso()),
        )
        conn.commit()
        return jsonify({"id": cid, "name": name, "phone_e164": phone}), 201
    finally:
        conn.close()


@app.post("/voice/token")
@require_auth
def voice_token():
    return jsonify(
        {
            "webrtc_enabled": False,
            "token": None,
            "twilio_configured": bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_PHONE_NUMBER),
            "caller_id": TWILIO_PHONE_NUMBER,
        }
    )


@app.post("/calls/start")
@require_auth
def start_call():
    data = request.get_json(silent=True) or {}
    to_number = re.sub(r"[\s\-()]", "", (data.get("to_number") or "").strip())
    if not re.match(r"^\+\d{7,15}$", to_number):
        return error_response("INVALID_DESTINATION", "Enter a valid international number starting with +")

    route = lookup_rate(to_number)
    rate = float(route["rate_usd_per_min"])

    conn = get_db()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (request.user_id,)).fetchone()
        if not user:
            return error_response("NOT_FOUND", "User not found", 404)

        recorded = 1 if (data.get("record") or user["auto_record"]) else 0
        avail = max(0.0, float(user["balance_usd"]) - float(user["reserved_usd"]))
        if avail < rate:
            return error_response("INSUFFICIENT_FUNDS", "Please top up your balance before calling", 402)

        reserve_amt = round(min(avail, rate * 1.0), 4)
        call_id = str(uuid.uuid4())
        provider_sid, twilio_err = place_twilio_call(to_number)

        conn.execute(
            "UPDATE users SET reserved_usd = round(reserved_usd + ?, 4) WHERE id = ?",
            (reserve_amt, request.user_id),
        )
        conn.execute(
            """
            INSERT INTO calls (
                id, user_id, to_number, country_name, rate_usd_per_min,
                reserved_usd, billed_usd, duration_seconds, recorded,
                status, started_at, answered_at, ended_at, last_billed_at, provider_sid
            )
            VALUES (?, ?, ?, ?, ?, ?, 0.0, 0, ?, 'ringing', ?, NULL, NULL, NULL, ?)
            """,
            (
                call_id,
                request.user_id,
                to_number,
                route["name"],
                rate,
                reserve_amt,
                recorded,
                utc_now_iso(),
                provider_sid,
            ),
        )
        conn.commit()
        return jsonify(
            {
                "call_id": call_id,
                "to_number": to_number,
                "country_name": route["name"],
                "rate_usd_per_min": rate,
                "available_usd": round(avail, 2),
                "status": "ringing",
                "recorded": bool(recorded),
                "provider_sid": provider_sid,
                "twilio_note": twilio_err,
            }
        )
    finally:
        conn.close()


@app.post("/calls/<call_id>/answered")
@require_auth
def call_answered(call_id: str):
    now = time.time()
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM calls WHERE id = ? AND user_id = ?", (call_id, request.user_id)).fetchone()
        if not row:
            return error_response("NOT_FOUND", "Call not found", 404)
        if row["status"] == "ringing":
            conn.execute(
                "UPDATE calls SET status = 'active', answered_at = ?, last_billed_at = ? WHERE id = ?",
                (now, now, call_id),
            )
            conn.commit()
        settled = settle_active_call(conn, call_id, request.user_id, finalize=False)
        return jsonify(settled)
    finally:
        conn.close()


@app.post("/calls/<call_id>/status")
@require_auth
def call_status(call_id: str):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM calls WHERE id = ? AND user_id = ?", (call_id, request.user_id)).fetchone()
        if not row:
            return error_response("NOT_FOUND", "Call not found", 404)
        if row["status"] == "ringing":
            now = time.time()
            conn.execute(
                "UPDATE calls SET status = 'active', answered_at = ?, last_billed_at = ? WHERE id = ?",
                (now - 2, now - 2, call_id),
            )
            conn.commit()
        settled = settle_active_call(conn, call_id, request.user_id, finalize=False)
        settled["call"]["seconds_elapsed"] = settled["call"]["duration_seconds"]
        return jsonify(settled)
    finally:
        conn.close()


@app.post("/calls/<call_id>/record")
@require_auth
def call_record(call_id: str):
    data = request.get_json(silent=True) or {}
    rec = 1 if data.get("recorded") else 0
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM calls WHERE id = ? AND user_id = ?", (call_id, request.user_id)).fetchone()
        if not row:
            return error_response("NOT_FOUND", "Call not found", 404)
        conn.execute("UPDATE calls SET recorded = ? WHERE id = ?", (rec, call_id))
        conn.commit()
        return jsonify({"call_id": call_id, "recorded": bool(rec)})
    finally:
        conn.close()


@app.post("/calls/<call_id>/hangup")
@require_auth
def call_hangup(call_id: str):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM calls WHERE id = ? AND user_id = ?", (call_id, request.user_id)).fetchone()
        if not row:
            return error_response("NOT_FOUND", "Call not found", 404)
        hangup_twilio_call(row["provider_sid"])
        settled = settle_active_call(conn, call_id, request.user_id, finalize=True)
        return jsonify(settled)
    finally:
        conn.close()


@app.get("/calls")
@require_auth
def list_calls():
    recorded_only = request.args.get("recorded") == "1"
    conn = get_db()
    try:
        if recorded_only:
            rows = conn.execute(
                "SELECT * FROM calls WHERE user_id = ? AND recorded = 1 ORDER BY started_at DESC LIMIT 40",
                (request.user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM calls WHERE user_id = ? ORDER BY started_at DESC LIMIT 40",
                (request.user_id,),
            ).fetchall()
        return jsonify({"items": [dict(r) for r in rows]})
    finally:
        conn.close()


@app.delete("/calls")
@require_auth
def clear_calls():
    conn = get_db()
    try:
        conn.execute("DELETE FROM calls WHERE user_id = ?", (request.user_id,))
        conn.commit()
        return jsonify({"cleared": True})
    finally:
        conn.close()


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)