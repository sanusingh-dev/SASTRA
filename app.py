import base64
import json
import os
import random
import socket
import sqlite3
import tempfile
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus



import qrcode
from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from ai_engine import (
    analyze_multiple_reports,
    check_patient_task_image,
    extract_medical_data,
    generate_care_guide,
    generate_responder_brief,
)

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = BASE_DIR / "emergency.db"
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
REPORT_DIR = BASE_DIR / "static" / "reports"
QR_DIR = BASE_DIR / "static" / "qrcodes"
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
MAX_REPORT_ANALYSIS_FILES = 6
CAMERA_TASKS = {
    "Using Asthma Inhaler",
    "Checking BP Cuff Position",
    "Guided Breathing Exercise",
    "Deep Breathing for High BP",
    "Shoulder Rehab Raises",
    "Neck & Cervical Mobility",
    "Knee Extension Rehab",
    "Lower Back Cat-Cow Stretch",
    "Seated Arm Curls",
    "Post-Surgery Lung Spirometry",
    "Wrist Carpal Tunnel Stretch",
    "Balance & Posture Hold",
}
CARE_GUIDE_VIDEOS = (
    {
        "keywords": ("asthma inhaler", "inhaler technique"),
        "video_id": "MVbXUdV5mHU",
        "title": "How to use a pMDI inhaler",
        "source": "Asthma + Lung UK",
        "note": "This demonstration is for pMDI inhalers; follow the instructions for your own device.",
    },
    {
        "keywords": ("blood pressure cuff", "bp cuff", "blood pressure measurement"),
        "video_id": "rAwliNWe1bI",
        "title": "How To Monitor Your Blood Pressure at Home",
        "source": "American Heart Association",
        "note": "Follow your clinician's advice and your monitor's instructions.",
    },
    {
        "keywords": ("knee",),
        "video_id": "t-EeQXBC8uI",
        "title": "Joint School - Knee Exercises",
        "source": "NHS Fife",
        "note": "Only try movements that your clinician has advised are appropriate for you.",
    },
    {
        "keywords": ("lower back", "back pain", "cat-cow", "cat cow"),
        "video_id": "VDf43fOTH1E",
        "title": "Back stretches",
        "source": "NHS",
        "note": "This is general back-mobility information, not a personalised plan; stop if a movement causes pain.",
    },
)
PASSWORD_HASH_METHOD = "pbkdf2:sha256"

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "mediai-dual-portal-vault-secret-2026")
app.config["MAX_CONTENT_LENGTH"] = 24 * 1024 * 1024  # 24 MB total upload limit


@app.errorhandler(500)
def log_internal_server_error(error: Any):
    """Log the original traceback while keeping the response generic."""
    original_exception = getattr(error, "original_exception", None)
    exception = original_exception or error
    traceback.print_exception(
        type(exception),
        exception,
        exception.__traceback__,
    )
    return "Internal Server Error", 500


UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)
QR_DIR.mkdir(parents=True, exist_ok=True)


class DatabaseConnection:
    """Keep the application's SQLite-style execute API on both database backends."""

    def __init__(self, connection: Any, postgres: bool = False):
        self._connection = connection
        self._postgres = postgres

    def execute(self, query: str, parameters: Tuple[Any, ...] = ()) -> Any:
        placeholder_count = query.count("?")
        if placeholder_count != len(parameters):
            raise ValueError(
                f"SQL expects {placeholder_count} parameters, received {len(parameters)}."
            )
        if self._postgres:
            cursor = self._connection.cursor()
            postgres_query = query.replace("?", "%s")
            if parameters:
                cursor.execute(postgres_query, parameters)
            else:
                cursor.execute(postgres_query)
            return cursor
        if parameters:
            return self._connection.execute(query, parameters)
        return self._connection.execute(query)

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def __enter__(self) -> "DatabaseConnection":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self._connection.close()
        return False


def get_db_connection() -> DatabaseConnection:
    """Connect to PostgreSQL when configured, otherwise use local SQLite."""
    if DATABASE_URL:
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL is set, but psycopg2 is unavailable. "
                "Install dependencies from requirements.txt."
            ) from exc
        connection = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=RealDictCursor,
        )
        return DatabaseConnection(connection, postgres=True)

    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return DatabaseConnection(connection)


def _hash_secret(secret: str) -> str:
    return generate_password_hash(secret, method=PASSWORD_HASH_METHOD)


def init_db() -> None:
    """Initialize tables, seed the demo doctor, and upgrade legacy patient PINs."""
    with get_db_connection() as conn:
        if not DATABASE_URL:
            conn.execute("PRAGMA journal_mode=WAL")
        auto_id_type = (
            "SERIAL PRIMARY KEY"
            if DATABASE_URL
            else "INTEGER PRIMARY KEY AUTOINCREMENT"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS patients (
                health_id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                pin_code TEXT NOT NULL,
                blood_group TEXT NOT NULL,
                allergies TEXT,
                medications TEXT,
                conditions TEXT,
                contact_name TEXT,
                contact_phone TEXT,
                critical_alerts TEXT,
                hindi_summary TEXT,
                sos_sms TEXT
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS medical_reports (
                id {auto_id_type},
                health_id TEXT NOT NULL,
                report_title TEXT NOT NULL,
                image_path TEXT NOT NULL,
                ai_summary TEXT,
                uploaded_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id {auto_id_type},
                health_id TEXT NOT NULL,
                accessor_role TEXT NOT NULL,
                accessed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS doctors (
                doctor_id TEXT PRIMARY KEY,
                doctor_name TEXT NOT NULL,
                hospital_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                specialization TEXT NOT NULL DEFAULT 'General & Emergency Medicine',
                license_no TEXT NOT NULL DEFAULT 'NMC-VERIFIED',
                phone TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT ''
            )
            """
        )
        if DATABASE_URL:
            doctor_columns = {
                row["column_name"]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'doctors'"
                ).fetchall()
            }
        else:
            doctor_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(doctors)").fetchall()
            }
        doctor_profile_columns = (
            ("specialization", "TEXT NOT NULL DEFAULT 'General & Emergency Medicine'"),
            ("license_no", "TEXT NOT NULL DEFAULT 'NMC-VERIFIED'"),
            ("phone", "TEXT NOT NULL DEFAULT ''"),
            ("city", "TEXT NOT NULL DEFAULT ''"),
        )
        for column_name, column_definition in doctor_profile_columns:
            if column_name in doctor_columns:
                continue
            conn.execute("SAVEPOINT doctor_profile_migration")
            try:
                conn.execute(
                    f"ALTER TABLE doctors ADD COLUMN {column_name} {column_definition}"
                )
            except Exception as exc:
                conn.execute("ROLLBACK TO SAVEPOINT doctor_profile_migration")
                conn.execute("RELEASE SAVEPOINT doctor_profile_migration")
                if "already exists" not in str(exc).lower() and "duplicate column" not in str(exc).lower():
                    raise
            else:
                conn.execute("RELEASE SAVEPOINT doctor_profile_migration")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS family_links (
                id {auto_id_type},
                owner_health_id TEXT NOT NULL,
                member_health_id TEXT NOT NULL,
                relationship TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                UNIQUE (owner_health_id, member_health_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO doctors
                (doctor_id, doctor_name, hospital_name, password_hash)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (doctor_id) DO NOTHING
            """,
            ("DOC-101", "Dr. Sharma", "City Hospital", _hash_secret("doc123")),
        )
        patient_rows = conn.execute(
            "SELECT health_id, pin_code FROM patients"
        ).fetchall()
        for patient_row in patient_rows:
            stored_pin = patient_row["pin_code"] or ""
            hash_parts = stored_pin.split("$")
            is_password_hash = (
                len(hash_parts) == 3
                and hash_parts[0].startswith(("scrypt:", "pbkdf2:"))
                and bool(hash_parts[1])
                and bool(hash_parts[2])
            )
            if not is_password_hash:
                conn.execute(
                    "UPDATE patients SET pin_code = ? WHERE health_id = ?",
                    (_hash_secret(stored_pin), patient_row["health_id"]),
                )
        legacy_reports = conn.execute(
            "SELECT id, image_path FROM medical_reports "
            "WHERE image_path NOT LIKE 'data:image/%'"
        ).fetchall()
        for report in legacy_reports:
            stored_path = str(report["image_path"] or "")
            image_path = (BASE_DIR / "static" / stored_path).resolve()
            if image_path.parent != REPORT_DIR.resolve() or not image_path.is_file():
                continue
            extension = image_path.suffix.lower()
            if extension not in ALLOWED_EXTENSIONS:
                continue
            conn.execute(
                "UPDATE medical_reports SET image_path = ? WHERE id = ?",
                (_report_data_uri(image_path.read_bytes(), extension), report["id"]),
            )
        conn.commit()


def get_local_ip() -> str:
    """Detect the host's LAN IPv4 address for live smartphone QR scanning."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def generate_unique_health_id(conn: DatabaseConnection) -> str:
    """Generate a unique MEDI-XXXX Health ID not already present in patients."""
    while True:
        candidate = f"MEDI-{random.randint(1000, 9999)}"
        exists = conn.execute(
            "SELECT 1 FROM patients WHERE health_id = ?", (candidate,)
        ).fetchone()
        if exists is None:
            return candidate


def generate_qr_image(health_id: str, target_url: str) -> Path:
    """Generate and save a high-contrast QR PNG for the given emergency URL."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=3,
    )
    qr.add_data(target_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    output_path = QR_DIR / f"{health_id}.png"
    img.save(output_path)
    return output_path


def ensure_qr_image(health_id: str, target_url: str) -> Path:
    """Recreate a QR PNG when ephemeral storage no longer contains it."""
    output_path = QR_DIR / f"{health_id}.png"
    if not output_path.is_file():
        return generate_qr_image(health_id, target_url)
    return output_path


def _report_data_uri(image_bytes: bytes, extension: str) -> str:
    mime_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
    }
    mime_type = mime_types.get(extension)
    if not mime_type:
        raise ValueError(f"Unsupported report image extension: {extension}")
    encoded_image = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{encoded_image}"


def _save_temporary_image(uploaded_file: Any, directory: Path) -> Path:
    filename = secure_filename(uploaded_file.filename or "")
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported image format. Use PNG, JPG, JPEG, WEBP, BMP, or GIF.")
    image_path = directory / f"{uuid.uuid4().hex}{extension}"
    uploaded_file.save(str(image_path))
    if image_path.stat().st_size == 0:
        raise ValueError("The uploaded image is empty.")
    return image_path


def _report_image_src(image_path: str) -> str:
    """Serve database-backed data URIs and legacy static report paths."""
    if image_path.startswith("data:image/") and ";base64," in image_path:
        return image_path
    return url_for("static", filename=image_path)


def _prepare_report_rows(rows: List[Any]) -> List[Dict[str, Any]]:
    reports = [dict(row) for row in rows]
    for report in reports:
        report["image_src"] = _report_image_src(str(report.get("image_path") or ""))
    return reports


def _parse_alerts(raw_alerts: Optional[str]) -> List[str]:
    """Decode stored JSON critical_alerts string safely into a list of strings."""
    if not raw_alerts:
        return []
    try:
        parsed = json.loads(raw_alerts)
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return [raw_alerts] if raw_alerts.strip() else []


def _hydrate_patient(row: Any) -> Dict[str, Any]:
    """Convert a database patient row into a template-ready dictionary."""
    data = dict(row)
    data["alerts_list"] = _parse_alerts(data.get("critical_alerts"))
    return data


def _build_report_summary(extracted: Dict[str, str], report_title: str) -> str:
    """Format structured fields from ai_engine.extract_medical_data into a concise summary."""
    parts: List[str] = []
    if extracted.get("conditions"):
        parts.append(f"Findings/Conditions: {extracted['conditions']}")
    if extracted.get("medications"):
        parts.append(f"Medications: {extracted['medications']}")
    if extracted.get("allergies"):
        parts.append(f"Allergies: {extracted['allergies']}")
    if extracted.get("blood_group"):
        parts.append(f"Blood Group: {extracted['blood_group']}")
    if parts:
        return " | ".join(parts)
    return f"Uploaded medical report '{report_title}' stored securely for clinical review."


init_db()


@app.route("/", methods=["GET"])
def home():
    """Role Selection Portal landing page."""
    return render_template("home.html", local_ip=get_local_ip())


@app.route("/patient", methods=["GET", "POST"])
def patient_portal():
    """Private Patient Health Vault: Register, Login, Medical Reports Vault & Audit Log."""
    local_ip = get_local_ip()

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        if action == "register":
            full_name = (request.form.get("full_name") or "").strip()
            blood_group = (request.form.get("blood_group") or "").strip().upper()
            allergies = (request.form.get("allergies") or "").strip() or "None reported"
            medications = (request.form.get("medications") or "").strip() or "None reported"
            conditions = (request.form.get("conditions") or "").strip() or "None reported"
            contact_name = (request.form.get("contact_name") or "").strip()
            contact_phone = (request.form.get("contact_phone") or "").strip()
            pin_code = (request.form.get("pin_code") or "").strip() or "1234"

            if not full_name or not blood_group:
                flash("Full Name and Blood Group are required to register your Health ID.", "error")
                return redirect(url_for("patient_portal"))

            profile_payload = {
                "full_name": full_name,
                "blood_group": blood_group,
                "allergies": allergies,
                "medications": medications,
                "conditions": conditions,
                "contact_name": contact_name,
                "contact_phone": contact_phone,
            }

            try:
                brief = generate_responder_brief(profile_payload)
                critical_alerts = brief.get("critical_alerts", [])
                hindi_summary = brief.get("hindi_summary", "")
                sos_sms = brief.get("sos_sms", "")
                ai_note = "with AI Triage Brief"
            except Exception as exc:
                critical_alerts = [
                    f"Blood Group {blood_group} — verify before transfusion",
                    f"Allergies: {allergies[:75]}",
                ]
                hindi_summary = (
                    f"मरीज का नाम: {full_name}। ब्लड ग्रुप: {blood_group}। "
                    f"एलर्जी: {allergies}। कृपया तुरंत डॉक्टर को दिखाएं।"
                )
                sos_sms = (
                    f"SOS MEDICAL ALERT: {full_name} (Blood: {blood_group}) needs urgent medical help. "
                    f"Allergies: {allergies[:45]}."
                )[:160]
                ai_note = f"(offline safety fallback — AI unavailable: {exc})"

            with get_db_connection() as conn:
                health_id = generate_unique_health_id(conn)
                conn.execute(
                    """
                    INSERT INTO patients (
                        health_id, full_name, pin_code, blood_group, allergies,
                        medications, conditions, contact_name, contact_phone,
                        critical_alerts, hindi_summary, sos_sms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        health_id,
                        full_name,
                        _hash_secret(pin_code),
                        blood_group,
                        allergies,
                        medications,
                        conditions,
                        contact_name,
                        contact_phone,
                        json.dumps(critical_alerts, ensure_ascii=False),
                        hindi_summary,
                        sos_sms,
                    ),
                )
                conn.commit()

            base_url = request.host_url.rstrip("/")
            emergency_url = f"{base_url}/emergency/{health_id}"

            generate_qr_image(health_id, emergency_url)
            session["patient_health_id"] = health_id
            session["patient_family_owner_health_id"] = health_id
            flash(
                f"Vault created! Your Unique Health ID is {health_id} {ai_note}.",
                "success",
            )
            return redirect(url_for("patient_portal"))

        if action == "login":
            health_id = (request.form.get("health_id") or "").strip().upper()
            pin_code = (request.form.get("pin_code") or "").strip()
            biometric_verified = (request.form.get("biometric_verified") or "").strip() == "1"

            if not health_id:
                flash("Enter your Unique Health ID (e.g., MEDI-4829) to unlock your vault.", "error")
                return redirect(url_for("patient_portal"))

            with get_db_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM patients WHERE health_id = ?", (health_id,)
                ).fetchone()

            if row is None:
                flash(f"No Patient Health Vault found for ID '{health_id}'.", "error")
                return redirect(url_for("patient_portal"))

            if not biometric_verified and not check_password_hash(row["pin_code"], pin_code):
                flash("Incorrect PIN Code. Use your Doctor/Vault PIN or Biometric Thumbprint.", "error")
                return redirect(url_for("patient_portal"))

            session["patient_health_id"] = row["health_id"]
            session["patient_family_owner_health_id"] = row["health_id"]
            method_label = "Biometric Thumbprint" if biometric_verified else "PIN"
            flash(f"Unlocked Private Vault for {row['full_name']} ({row['health_id']}) via {method_label}.", "success")
            return redirect(url_for("patient_portal"))

        if action == "upload_report":
            active_id = session.get("patient_health_id")
            if not active_id:
                flash("Please log in to your Patient Vault before uploading medical reports.", "error")
                return redirect(url_for("patient_portal"))

            report_title = (request.form.get("report_title") or "").strip() or "Medical Report"
            files = request.files.getlist("report_images")
            valid_files = [f for f in files if f and f.filename]

            if not valid_files:
                flash("Select one or more report images (PNG/JPG) to upload.", "error")
                return redirect(url_for("patient_portal"))

            saved_count = 0
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with get_db_connection() as conn:
                for idx, file_obj in enumerate(valid_files, start=1):
                    safe_name = secure_filename(file_obj.filename)
                    ext = Path(safe_name).suffix.lower() or ".jpg"
                    if ext not in ALLOWED_EXTENSIONS:
                        flash(f"Skipped '{file_obj.filename}': unsupported image format.", "warning")
                        continue

                    image_bytes = file_obj.read()
                    if not image_bytes:
                        flash(f"Skipped '{file_obj.filename}': the image file is empty.", "warning")
                        continue
                    image_data_uri = _report_data_uri(image_bytes, ext)

                    title_for_row = (
                        report_title if len(valid_files) == 1 else f"{report_title} ({idx})"
                    )
                    try:
                        with tempfile.TemporaryDirectory() as temp_dir:
                            temp_image_path = Path(temp_dir) / f"report{ext}"
                            temp_image_path.write_bytes(image_bytes)
                            extracted = extract_medical_data(
                                image_path=str(temp_image_path),
                                raw_text=(
                                    "Summarize clinical findings from this medical report "
                                    f"titled '{title_for_row}'."
                                ),
                            )
                        ai_summary = _build_report_summary(extracted, title_for_row)
                    except Exception as exc:
                        ai_summary = (
                            f"Image stored for '{title_for_row}'. "
                            f"(AI summary unavailable: {exc})"
                        )

                    conn.execute(
                        """
                        INSERT INTO medical_reports (
                            health_id, report_title, image_path, ai_summary, uploaded_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            active_id,
                            title_for_row,
                            image_data_uri,
                            ai_summary,
                            now_str,
                        ),
                    )
                    saved_count += 1
                conn.commit()

            if saved_count:
                flash(
                    f"Uploaded {saved_count} medical report image(s) to {active_id} with Gemini AI summaries.",
                    "success",
                )
            return redirect(url_for("patient_portal"))

        flash("Unsupported vault action.", "error")
        return redirect(url_for("patient_portal"))

    # GET /patient — enforce strict session isolation
    active_health_id = session.get("patient_health_id")
    patient = None
    reports: List[Dict[str, Any]] = []
    audit_logs: List[Dict[str, Any]] = []
    family_members: List[Dict[str, Any]] = []

    if active_health_id:
        family_owner_health_id = session.get("patient_family_owner_health_id") or active_health_id
        session["patient_family_owner_health_id"] = family_owner_health_id
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT * FROM patients WHERE health_id = ?", (active_health_id,)
            ).fetchone()
            if row is None:
                session.pop("patient_health_id", None)
                session.pop("patient_family_owner_health_id", None)
            else:
                patient = _hydrate_patient(row)
                ensure_qr_image(
                    active_health_id,
                    f"{request.host_url.rstrip('/')}/emergency/{active_health_id}",
                )
                report_rows = conn.execute(
                    "SELECT * FROM medical_reports WHERE health_id = ? ORDER BY id DESC",
                    (active_health_id,),
                ).fetchall()
                log_rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE health_id = ? ORDER BY id DESC LIMIT 50",
                    (active_health_id,),
                ).fetchall()
                reports = _prepare_report_rows(report_rows)
                audit_logs = [dict(l) for l in log_rows]
                family_rows = conn.execute(
                    """
                    SELECT p.health_id, p.full_name, p.blood_group, p.allergies,
                           fl.relationship
                    FROM family_links AS fl
                    JOIN patients AS p ON p.health_id = fl.member_health_id
                    WHERE fl.owner_health_id = ?
                    ORDER BY fl.id
                    """,
                    (family_owner_health_id,),
                ).fetchall()
                family_members = [
                    dict(member)
                    for member in family_rows
                    if member["health_id"] != active_health_id
                ]
                if active_health_id != family_owner_health_id:
                    owner_row = conn.execute(
                        "SELECT health_id, full_name, blood_group, allergies "
                        "FROM patients WHERE health_id = ?",
                        (family_owner_health_id,),
                    ).fetchone()
                    if owner_row is not None:
                        owner_member = dict(owner_row)
                        owner_member["relationship"] = "Account holder"
                        owner_member["is_account_owner"] = True
                        family_members.insert(0, owner_member)

    return render_template(
        "patient_vault.html",
        patient=patient,
        reports=reports,
        audit_logs=audit_logs,
        family_members=family_members,
        local_ip=local_ip,
    )


@app.route("/patient/logout", methods=["POST", "GET"])
def patient_logout():
    """Lock and clear the active Patient Health Vault session."""
    session.pop("patient_health_id", None)
    session.pop("patient_family_owner_health_id", None)
    flash("Patient Health Vault locked.", "success")
    return redirect(url_for("patient_portal"))


@app.route("/patient/link-family", methods=["POST"])
def link_family_member():
    """Link another patient's vault after verifying their Health ID and PIN."""
    active_health_id = session.get("patient_health_id")
    if not active_health_id:
        flash("Sign in to your Patient Vault before linking a family member.", "error")
        return redirect(url_for("patient_portal"))

    owner_health_id = session.get("patient_family_owner_health_id") or active_health_id
    member_health_id = (request.form.get("member_health_id") or "").strip().upper()
    member_pin = (request.form.get("member_pin") or "").strip()
    relationship = (request.form.get("relationship") or "").strip()
    valid_relationships = {
        "Parent/Guardian",
        "Child",
        "Spouse",
        "Sibling",
        "Other",
    }

    if (
        len(member_health_id) != 9
        or not member_health_id.startswith("MEDI-")
        or not member_health_id[5:].isdigit()
        or len(member_health_id[5:]) != 4
        or not member_pin
        or relationship not in valid_relationships
    ):
        flash("Enter a valid Health ID, PIN, and relationship.", "error")
        return redirect(url_for("patient_portal"))

    if member_health_id == owner_health_id:
        flash("You cannot link your own Health ID as a family member.", "error")
        return redirect(url_for("patient_portal"))

    with get_db_connection() as conn:
        owner_row = conn.execute(
            "SELECT health_id FROM patients WHERE health_id = ?",
            (owner_health_id,),
        ).fetchone()
        if owner_row is None:
            session.pop("patient_family_owner_health_id", None)
            flash("Your primary patient record could not be verified. Sign in again.", "error")
            return redirect(url_for("patient_portal"))
        if active_health_id != owner_health_id:
            active_link = conn.execute(
                "SELECT 1 FROM family_links WHERE owner_health_id = ? AND member_health_id = ?",
                (owner_health_id, active_health_id),
            ).fetchone()
            if active_link is None:
                session.pop("patient_family_owner_health_id", None)
                flash("Your family access could not be verified. Sign in again.", "error")
                return redirect(url_for("patient_portal"))

        member_row = conn.execute(
            "SELECT pin_code FROM patients WHERE health_id = ?",
            (member_health_id,),
        ).fetchone()
        if member_row is None or not check_password_hash(member_row["pin_code"], member_pin):
            flash("The Health ID or PIN could not be verified.", "error")
            return redirect(url_for("patient_portal"))

        existing_link = conn.execute(
            "SELECT 1 FROM family_links WHERE owner_health_id = ? AND member_health_id = ?",
            (owner_health_id, member_health_id),
        ).fetchone()
        if existing_link is not None:
            flash("This family member is already linked.", "warning")
            return redirect(url_for("patient_portal"))

        link_cursor = conn.execute(
            """
            INSERT INTO family_links
                (owner_health_id, member_health_id, relationship, linked_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (owner_health_id, member_health_id) DO NOTHING
            """,
            (
                owner_health_id,
                member_health_id,
                relationship,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        if link_cursor.rowcount == 0:
            flash("This family member is already linked.", "warning")
            return redirect(url_for("patient_portal"))
    flash("Family member linked successfully.", "success")
    return redirect(url_for("patient_portal"))


@app.route("/patient/switch-family/<member_id>", methods=["POST"])
def switch_family_vault(member_id: str):
    """Switch to a family vault linked to the authenticated primary account."""
    active_health_id = session.get("patient_health_id")
    if not active_health_id:
        flash("Sign in to your Patient Vault first.", "error")
        return redirect(url_for("patient_portal"))

    owner_health_id = session.get("patient_family_owner_health_id") or active_health_id
    with get_db_connection() as conn:
        if member_id == owner_health_id and active_health_id != owner_health_id:
            link_owner, linked_member = owner_health_id, active_health_id
        else:
            link_owner, linked_member = owner_health_id, member_id
        family_link = conn.execute(
            "SELECT 1 FROM family_links WHERE owner_health_id = ? AND member_health_id = ?",
            (link_owner, linked_member),
        ).fetchone()
        target_patient = conn.execute(
            "SELECT health_id FROM patients WHERE health_id = ?",
            (member_id,),
        ).fetchone()

    if family_link is None or target_patient is None:
        abort(403)

    session["patient_health_id"] = member_id
    session["patient_family_owner_health_id"] = owner_health_id
    flash("Family member's Health Vault opened.", "success")
    return redirect(url_for("patient_portal"))


@app.route("/patient/regenerate-pin", methods=["POST"])
def regenerate_patient_pin():
    """Change the active patient's PIN without exposing its stored hash."""
    active_id = session.get("patient_health_id")
    new_pin = (request.form.get("pin_code") or "").strip()
    if not active_id:
        flash("Please log in before changing your PIN.", "error")
        return redirect(url_for("patient_portal"))
    if not new_pin:
        flash("Enter a new PIN to regenerate access.", "error")
        return redirect(url_for("patient_portal"))

    with get_db_connection() as conn:
        updated = conn.execute(
            "UPDATE patients SET pin_code = ? WHERE health_id = ?",
            (_hash_secret(new_pin), active_id),
        ).rowcount
        conn.commit()
    if not updated:
        session.pop("patient_health_id", None)
        flash("Patient vault was not found. Please log in again.", "error")
    else:
        flash("Your PIN was changed. The previous PIN can no longer unlock your vault.", "success")
    return redirect(url_for("patient_portal"))


@app.route("/patient/delete-report/<int:report_id>", methods=["POST"])
def delete_patient_report(report_id: int):
    """Delete an uploaded report only when it belongs to the active patient."""
    active_id = session.get("patient_health_id")
    if not active_id:
        flash("Please log in before deleting a report.", "error")
        return redirect(url_for("patient_portal"))

    with get_db_connection() as conn:
        report = conn.execute(
            "SELECT id, image_path FROM medical_reports WHERE id = ? AND health_id = ?",
            (report_id, active_id),
        ).fetchone()
        if report is None:
            abort(404)

        stored_image_path = str(report["image_path"] or "")
        if not (stored_image_path.startswith("data:image/") and ";base64," in stored_image_path):
            image_path = (BASE_DIR / "static" / stored_image_path).resolve()
            if image_path.parent != REPORT_DIR.resolve():
                abort(400, description="Invalid report image path.")
            if image_path.is_file():
                image_path.unlink()
        conn.execute(
            "DELETE FROM medical_reports WHERE id = ? AND health_id = ?",
            (report_id, active_id),
        )
        conn.commit()

    flash("Medical report deleted.", "success")
    return redirect(url_for("patient_portal"))


@app.route("/doctor", methods=["GET", "POST"])
def doctor_portal():
    """Authenticated doctor portal with patient biometric or PIN verification."""
    local_ip = get_local_ip()
    doctor_id = session.get("doctor_id")
    doctor = None
    if doctor_id:
        with get_db_connection() as conn:
            doctor_row = conn.execute(
                "SELECT doctor_id, doctor_name, hospital_name, specialization, "
                "license_no, phone, city FROM doctors WHERE doctor_id = ?",
                (doctor_id,),
            ).fetchone()
        if doctor_row is None:
            session.pop("doctor_id", None)
        else:
            doctor = dict(doctor_row)

    patient = None
    reports: List[Dict[str, Any]] = []
    error_message: Optional[str] = None
    verified_method: Optional[str] = None
    searched_id = ""

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        if action == "doctor_login":
            login_id = (request.form.get("doctor_id") or "").strip().upper()
            password = request.form.get("password") or ""
            with get_db_connection() as conn:
                doctor_row = conn.execute(
                    "SELECT doctor_id, password_hash FROM doctors WHERE doctor_id = ?",
                    (login_id,),
                ).fetchone()
            if doctor_row is None or not check_password_hash(doctor_row["password_hash"], password):
                flash("Invalid doctor ID or password.", "error")
            else:
                session.clear()
                session["doctor_id"] = doctor_row["doctor_id"]
                flash("Doctor portal unlocked.", "success")
            return redirect(url_for("doctor_portal"))

        if action == "doctor_register":
            doctor_name = (request.form.get("doctor_name") or "").strip()
            hospital_name = (request.form.get("hospital_name") or "").strip()
            specialization = (
                (request.form.get("specialization") or "").strip()
                or "General & Emergency Medicine"
            )
            license_no = (request.form.get("license_no") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            city = (request.form.get("city") or "").strip()
            password = request.form.get("password") or ""
            if not doctor_name or not hospital_name or not license_no or not password:
                flash("Name, hospital, license number, and password are required.", "error")
                return redirect(url_for("doctor_portal"))
            with get_db_connection() as conn:
                doctor_ids = conn.execute(
                    "SELECT doctor_id FROM doctors WHERE doctor_id LIKE 'DOC-%'"
                ).fetchall()
                numeric_ids = []
                for item in doctor_ids:
                    suffix = item["doctor_id"][4:]
                    if suffix.isdigit():
                        numeric_ids.append(int(suffix))
                new_doctor_id = f"DOC-{max(numeric_ids, default=100) + 1}"
                conn.execute(
                    """
                    INSERT INTO doctors (
                        doctor_id, doctor_name, hospital_name, password_hash,
                        specialization, license_no, phone, city
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_doctor_id,
                        doctor_name,
                        hospital_name,
                        _hash_secret(password),
                        specialization,
                        license_no,
                        phone,
                        city,
                    ),
                )
                conn.commit()
            session.clear()
            session["doctor_id"] = new_doctor_id
            flash(f"Registration complete. Your Doctor ID is {new_doctor_id}.", "success")
            return redirect(url_for("doctor_portal"))

        if action == "doctor_logout":
            session.pop("doctor_id", None)
            flash("Doctor portal locked.", "success")
            return redirect(url_for("doctor_portal"))

        if doctor is None:
            flash("Log in as a doctor before searching patient records.", "error")
            return redirect(url_for("doctor_portal"))

        searched_id = (request.form.get("health_id") or "").strip().upper()
        biometric_verified = (request.form.get("biometric_verified") or "").strip() == "1"
        verified_method = (
            (request.form.get("verification_method") or "Biometric Thumbprint").strip()
            if biometric_verified
            else "Patient PIN"
        )
        patient_pin = (request.form.get("patient_pin") or "").strip()

        if not searched_id:
            error_message = "Please enter a valid Patient Health ID (e.g., MEDI-4829)."
        else:
            with get_db_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM patients WHERE health_id = ?", (searched_id,)
                ).fetchone()
                if row is None:
                    error_message = f"No patient record found for Health ID '{searched_id}'."
                elif not biometric_verified and not check_password_hash(row["pin_code"], patient_pin):
                    error_message = "Patient PIN or Biometric Thumbprint verification is required."
                else:
                    accessed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    conn.execute(
                        "INSERT INTO audit_logs (health_id, accessor_role, accessed_at) VALUES (?, ?, ?)",
                        (
                            searched_id,
                            f"{doctor['doctor_name']} ({doctor['hospital_name']}; "
                            f"{doctor['specialization']}; license {doctor['license_no']}; "
                            f"city {doctor['city'] or 'not provided'}; "
                            f"phone {doctor['phone'] or 'not provided'}) - "
                            f"{'Biometric Verified' if biometric_verified else 'Patient PIN Verified'}",
                            accessed_at,
                        ),
                    )
                    conn.commit()
                    patient = _hydrate_patient(row)
                    report_rows = conn.execute(
                        "SELECT * FROM medical_reports WHERE health_id = ? ORDER BY id DESC",
                        (searched_id,),
                    ).fetchall()
                    reports = _prepare_report_rows(report_rows)

    return render_template(
        "doctor.html",
        patient=patient,
        reports=reports,
        error_message=error_message,
        verified_method=verified_method,
        searched_id=searched_id,
        local_ip=local_ip,
        doctor=doctor,
    )


@app.route("/api/extract", methods=["POST"])
def api_extract():
    """Extract structured medical fields from a prescription image or raw notes."""
    uploaded_file = request.files.get("prescription_image") or request.files.get("image")
    raw_text = (request.form.get("raw_text") or "").strip()

    if not raw_text and request.is_json:
        json_body = request.get_json(silent=True) or {}
        raw_text = str(json_body.get("raw_text") or "").strip()

    saved_image_path: Optional[Path] = None
    if uploaded_file and uploaded_file.filename:
        safe_name = secure_filename(uploaded_file.filename)
        ext = Path(safe_name).suffix.lower() or ".jpg"
        if ext not in ALLOWED_EXTENSIONS:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Unsupported image type '{ext}'. Use PNG, JPG, JPEG, or WEBP.",
                    }
                ),
                400,
            )
        saved_image_path = UPLOAD_DIR / f"{uuid.uuid4().hex}_{safe_name}"
        uploaded_file.save(saved_image_path)

    if not saved_image_path and not raw_text:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Upload a prescription image or enter raw clinical text.",
                }
            ),
            400,
        )

    try:
        extracted = extract_medical_data(
            image_path=str(saved_image_path) if saved_image_path else None,
            raw_text=raw_text,
        )
        return jsonify({"status": "success", "data": extracted})
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/translate-reports", methods=["POST"])
def api_translate_reports():
    """Translate a patient's uploaded reports into plain language on request."""
    if not session.get("patient_health_id"):
        return jsonify({"status": "error", "message": "Sign in to your patient vault first."}), 401

    uploaded_files = request.files.getlist("files[]") or request.files.getlist("files")
    uploaded_files = [file_obj for file_obj in uploaded_files if file_obj and file_obj.filename]
    doctor_notes = (request.form.get("doctor_notes") or "").strip()
    if len(doctor_notes) > 12000:
        return jsonify({"status": "error", "message": "Doctor notes exceed the 12,000 character limit."}), 400
    if not uploaded_files and not doctor_notes:
        return jsonify({"status": "error", "message": "Add report images or doctor notes to continue."}), 400
    if len(uploaded_files) > MAX_REPORT_ANALYSIS_FILES:
        return jsonify({
            "status": "error",
            "message": f"Upload no more than {MAX_REPORT_ANALYSIS_FILES} report images at a time.",
        }), 400

    target_lang = "hi" if (request.form.get("target_lang") or "en").lower().startswith("hi") else "en"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_paths = [
                str(_save_temporary_image(file_obj, Path(temp_dir)))
                for file_obj in uploaded_files
            ]
            result = analyze_multiple_reports(image_paths, doctor_notes, target_lang)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400

    response_payload = {"status": "success", "data": result}
    if result.get("ai_note"):
        response_payload["message"] = f"AI note: {result['ai_note']}"
    return jsonify(response_payload)


@app.route("/api/camera-check", methods=["POST"])
def api_camera_check():
    """Analyze one camera snapshot for a patient-selected technique task."""
    if not session.get("patient_health_id"):
        return jsonify({"status": "error", "message": "Sign in to your patient vault first."}), 401

    task_name = (request.form.get("task_name") or "").strip()
    if task_name not in CAMERA_TASKS:
        return jsonify({"status": "error", "message": "Choose a supported care task."}), 400
    uploaded_file = request.files.get("image")
    if not uploaded_file or not uploaded_file.filename:
        return jsonify({"status": "error", "message": "Capture an image before requesting feedback."}), 400

    target_lang = "hi" if (request.form.get("target_lang") or "en").lower().startswith("hi") else "en"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = _save_temporary_image(uploaded_file, Path(temp_dir))
            result = check_patient_task_image(str(image_path), task_name, target_lang)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400

    response_payload = {"status": "success", "data": result}
    if result.get("ai_note"):
        response_payload["message"] = f"AI note: {result['ai_note']}"
    return jsonify(response_payload)


@app.route("/api/care-guide", methods=["POST"])
def api_care_guide():
    """Build a care guide using only the signed-in patient's saved health context."""
    active_id = session.get("patient_health_id")
    if not active_id:
        return jsonify({"status": "error", "message": "Sign in to your patient vault first."}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    issue = str(payload.get("issue") or request.form.get("issue") or "").strip()
    auto_detect_value = payload.get("auto_detect", request.form.get("auto_detect", False))
    auto_detect = auto_detect_value is True or str(auto_detect_value).lower() in {
        "1",
        "true",
        "yes",
    }
    target_lang = "hi" if str(
        payload.get("target_lang") or request.form.get("target_lang") or "en"
    ).lower().startswith("hi") else "en"
    if len(issue) > 180:
        return jsonify({"status": "error", "message": "Health topic must be 180 characters or fewer."}), 400

    with get_db_connection() as conn:
        patient_row = conn.execute(
            "SELECT conditions, medications FROM patients WHERE health_id = ?",
            (active_id,),
        ).fetchone()
        if patient_row is None:
            session.pop("patient_health_id", None)
            return jsonify({"status": "error", "message": "Patient session has expired. Sign in again."}), 401
        latest_report = conn.execute(
            "SELECT report_title, ai_summary FROM medical_reports "
            "WHERE health_id = ? ORDER BY id DESC LIMIT 1",
            (active_id,),
        ).fetchone()

    conditions = str(patient_row["conditions"] or "").strip()
    medications = str(patient_row["medications"] or "").strip()
    report_title = str(latest_report["report_title"] or "").strip() if latest_report else ""
    report_summary = str(latest_report["ai_summary"] or "").strip() if latest_report else ""
    if auto_detect or not issue:
        issue = " ".join(
            value for value in (report_title, conditions, medications) if value
        )[:180] or "General health care"

    result = generate_care_guide(
        issue=issue,
        conditions=conditions[:1200],
        medications=medications[:1200],
        report_title=report_title[:300],
        report_summary=report_summary[:5000],
        target_lang=target_lang,
    )
    video_query = str(result.get("video_query") or issue).strip()[:180]
    normalized_issue = issue.lower()
    video = next(
        (
            candidate
            for candidate in CARE_GUIDE_VIDEOS
            if any(keyword in normalized_issue for keyword in candidate["keywords"])
        ),
        None,
    )
    result.update({
        "video_id": video["video_id"] if video else "",
        "video_title": video["title"] if video else "",
        "video_source": video["source"] if video else "",
        "video_note": (
            video["note"]
            if video
            else "No verified embedded tutorial is mapped to this topic. The player keeps its default video; use the search button for topic-specific tutorials."
        ),
        "video_embed_url": (
            f"https://www.youtube.com/embed/{video['video_id']}" if video else ""
        ),
        "video_search_url": (
            "https://www.youtube.com/results?search_query="
            f"{quote_plus(video_query)}"
        ),
    })
    response_payload = {"status": "success", "data": result}
    if result.get("ai_note"):
        response_payload["message"] = f"AI note: {result['ai_note']}"
    return jsonify(response_payload)


@app.route("/emergency/<health_id>", methods=["GET", "POST"])
def emergency_view(health_id: str):
    """Zero-login 5-second paramedic responder view with audit logging & Tier 2 PIN unlock."""
    normalized_id = (health_id or "").strip().upper()
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM patients WHERE health_id = ?", (normalized_id,)
        ).fetchone()
        if row is None:
            abort(404, description="Emergency Medical Profile not found.")

        if request.method == "GET":
            accessed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO audit_logs (health_id, accessor_role, accessed_at) VALUES (?, ?, ?)",
                (normalized_id, "Emergency QR Scan", accessed_at),
            )
            conn.commit()

    profile = _hydrate_patient(row)
    unlocked = False
    pin_error = None

    if request.method == "POST":
        entered_pin = (request.form.get("pin_code") or "").strip()
        stored_pin = (profile.get("pin_code") or "").strip()
        if stored_pin and check_password_hash(stored_pin, entered_pin):
            unlocked = True
            with get_db_connection() as conn:
                conn.execute(
                    "INSERT INTO audit_logs (health_id, accessor_role, accessed_at) VALUES (?, ?, ?)",
                    (
                        normalized_id,
                        "Emergency QR (Tier 2 PIN Unlocked)",
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
                conn.commit()
        else:
            pin_error = "Invalid Doctor PIN. Tier 2 medications & conditions remain locked."

    return render_template(
        "responder.html",
        profile=profile,
        alerts=profile.get("alerts_list", []),
        unlocked=unlocked,
        pin_error=pin_error,
    )


@app.route("/admin-view")
def admin_view():
    if request.args.get("key") != os.getenv("ADMIN_KEY", "sastra123"):
        return "Unauthorized", 403
    with get_db_connection() as conn:
        counts = {}
        for label, table_name in (
            ("doctors", "doctors"),
            ("patients", "patients"),
            ("family_links", "family_links"),
            ("reports", "medical_reports"),
            ("audit_logs", "audit_logs"),
        ):
            count_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM {table_name}"
            ).fetchone()
            counts[label] = int(count_row["total"])

        doctors = [
            dict(row)
            for row in conn.execute(
                """
                SELECT doctor_id, doctor_name, specialization, license_no,
                       hospital_name, city, phone
                FROM doctors
                ORDER BY doctor_id
                """
            ).fetchall()
        ]
        patients = [
            dict(row)
            for row in conn.execute(
                """
                SELECT health_id, full_name, blood_group, allergies,
                       contact_name, contact_phone
                FROM patients
                ORDER BY health_id
                """
            ).fetchall()
        ]
        family_links = [
            dict(row)
            for row in conn.execute(
                """
                SELECT owner_health_id, member_health_id, relationship, linked_at
                FROM family_links
                ORDER BY id DESC
                """
            ).fetchall()
        ]
        reports = _prepare_report_rows(
            conn.execute(
                """
                SELECT id, health_id, report_title, image_path, ai_summary, uploaded_at
                FROM medical_reports
                ORDER BY id DESC
                """
            ).fetchall()
        )
        audit_logs = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, health_id, accessor_role, accessed_at
                FROM audit_logs
                ORDER BY id DESC
                LIMIT 50
                """
            ).fetchall()
        ]

    base_url = request.host_url.rstrip("/")
    for patient in patients:
        ensure_qr_image(
            patient["health_id"],
            f"{base_url}/emergency/{patient['health_id']}",
        )

    return render_template(
        "admin_view.html",
        counts=counts,
        doctors=doctors,
        patients=patients,
        family_links=family_links,
        reports=reports,
        audit_logs=audit_logs,
    )





if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)

