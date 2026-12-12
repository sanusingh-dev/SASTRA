import html
import json
import os
import random
import socket
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional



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

from ai_engine import extract_medical_data, generate_responder_brief

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "emergency.db"
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
REPORT_DIR = BASE_DIR / "static" / "reports"
QR_DIR = BASE_DIR / "static" / "qrcodes"
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
PASSWORD_HASH_METHOD = "pbkdf2:sha256"

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "mediai-dual-portal-vault-secret-2026")
app.config["MAX_CONTENT_LENGTH"] = 24 * 1024 * 1024  # 24 MB total upload limit

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)
QR_DIR.mkdir(parents=True, exist_ok=True)


def get_db_connection() -> sqlite3.Connection:
    """Open a SQLite connection with dict-like row access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _hash_secret(secret: str) -> str:
    return generate_password_hash(secret, method=PASSWORD_HASH_METHOD)


def init_db() -> None:
    """Initialize application tables and upgrade legacy plaintext patient PINs."""
    with get_db_connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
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
            """
            CREATE TABLE IF NOT EXISTS medical_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                health_id TEXT NOT NULL,
                report_title TEXT NOT NULL,
                image_path TEXT NOT NULL,
                ai_summary TEXT,
                uploaded_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                password_hash TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO doctors
                (doctor_id, doctor_name, hospital_name, password_hash)
            VALUES (?, ?, ?, ?)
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


def generate_unique_health_id(conn: sqlite3.Connection) -> str:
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


def _hydrate_patient(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert a SQLite patient row into a template-ready dictionary."""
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

                    stored_filename = f"{active_id}_{uuid.uuid4().hex[:10]}_{safe_name}"
                    dest_path = REPORT_DIR / stored_filename
                    file_obj.save(dest_path)

                    title_for_row = (
                        report_title if len(valid_files) == 1 else f"{report_title} ({idx})"
                    )
                    try:
                        extracted = extract_medical_data(
                            image_path=str(dest_path),
                            raw_text=f"Summarize clinical findings from this medical report titled '{title_for_row}'.",
                        )
                        ai_summary = _build_report_summary(extracted, title_for_row)
                    except Exception as exc:
                        ai_summary = (
                            f"Image saved for '{title_for_row}'. "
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
                            f"reports/{stored_filename}",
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

    if active_health_id:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT * FROM patients WHERE health_id = ?", (active_health_id,)
            ).fetchone()
            if row is None:
                session.pop("patient_health_id", None)
            else:
                patient = _hydrate_patient(row)
                report_rows = conn.execute(
                    "SELECT * FROM medical_reports WHERE health_id = ? ORDER BY id DESC",
                    (active_health_id,),
                ).fetchall()
                log_rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE health_id = ? ORDER BY id DESC LIMIT 50",
                    (active_health_id,),
                ).fetchall()
                reports = [dict(r) for r in report_rows]
                audit_logs = [dict(l) for l in log_rows]

    return render_template(
        "patient_vault.html",
        patient=patient,
        reports=reports,
        audit_logs=audit_logs,
        local_ip=local_ip,
    )


@app.route("/patient/logout", methods=["POST", "GET"])
def patient_logout():
    """Lock and clear the active Patient Health Vault session."""
    session.pop("patient_health_id", None)
    flash("Patient Health Vault locked.", "success")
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

        image_path = (BASE_DIR / "static" / report["image_path"]).resolve()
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
                "SELECT doctor_id, doctor_name, hospital_name FROM doctors WHERE doctor_id = ?",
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
            password = request.form.get("password") or ""
            if not doctor_name or not hospital_name or not password:
                flash("Name, hospital, and password are required for registration.", "error")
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
                    INSERT INTO doctors (doctor_id, doctor_name, hospital_name, password_hash)
                    VALUES (?, ?, ?, ?)
                    """,
                    (new_doctor_id, doctor_name, hospital_name, _hash_secret(password)),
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
                            f"{doctor['doctor_name']} ({doctor['hospital_name']}) - "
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
                    reports = [dict(r) for r in report_rows]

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
    admin_key = os.getenv("ADMIN_KEY", "sastra123")
    if request.args.get("key") != admin_key:
        return "Unauthorized", 403
    with get_db_connection() as conn:
        patients = [dict(r) for r in conn.execute("SELECT * FROM patients").fetchall()]
        reports = [dict(r) for r in conn.execute("SELECT * FROM medical_reports").fetchall()]
        logs = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id DESC").fetchall()]

    output = "<html><body style='font-family:sans-serif;background:#0f172a;color:#fff;padding:24px;'>"
    output += f"<h1>Admin Backend Monitor (Total Patients: {len(patients)})</h1>"
    
    output += "<h2>1. Registered Patients &amp; QR Codes</h2><div style='display:flex;gap:16px;flex-wrap:wrap;'>"
    for p in patients:
        output += f"""
        <div style='background:#1e293b;padding:16px;border-radius:12px;width:280px;'>
            <h3>{html.escape(str(p['full_name']))} ({html.escape(str(p['health_id']))})</h3>
            <p>Blood: <b>{html.escape(str(p['blood_group']))}</b> | PIN: <b>******** (hashed)</b></p>
            <p style='font-size:12px;color:#fbbf24;'>Allergies: {html.escape(str(p['allergies'] or ''))}</p>
            <img src='/static/qrcodes/{html.escape(str(p['health_id']))}.png' style='width:120px;background:#fff;padding:4px;border-radius:8px;'/>
        </div>"""
    output += "</div>"

    output += "<h2>2. Uploaded Medical Report Images (PNG/JPG)</h2><div style='display:flex;gap:16px;flex-wrap:wrap;'>"
    for r in reports:
        output += f"""
        <div style='background:#1e293b;padding:16px;border-radius:12px;width:300px;'>
            <h4>{html.escape(str(r['report_title']))} (Patient: {html.escape(str(r['health_id']))})</h4>
            <a href='/static/{html.escape(str(r['image_path']))}' target='_blank'>
                <img src='/static/{html.escape(str(r['image_path']))}' style='width:100%;height:180px;object-fit:cover;border-radius:8px;'/>
            </a>
            <p style='font-size:12px;color:#94a3b8;margin-top:8px;'>{html.escape(str(r['ai_summary'] or ''))}</p>
        </div>"""
    output += "</div></body></html>"
    return output




if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)

