import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import socket
import sqlite3
import tempfile
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse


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
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from crypto_vault import decrypt_field, encrypt_field, has_wrapped_key, is_encrypted_field
from ai_engine import (
    analyze_multiple_reports,
    answer_portal_assistant,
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

    def lock_table_for_append(self, table_name: str) -> None:
        if table_name not in {"audit_logs", "emergency_handovers"}:
            raise ValueError("Unsupported append-only ledger table.")
        if self._postgres:
            self.execute(f"LOCK TABLE {table_name} IN EXCLUSIVE MODE")
        elif not self._connection.in_transaction:
            self.execute("BEGIN IMMEDIATE")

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


def _table_columns(conn: DatabaseConnection, table_name: str) -> set:
    if table_name not in {"doctors", "audit_logs", "emergency_handovers"}:
        raise ValueError("Unsupported migration table.")
    if DATABASE_URL:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (table_name,),
        ).fetchall()
        return {row["column_name"] for row in rows}
    return {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }


def _ensure_columns(
    conn: DatabaseConnection,
    table_name: str,
    column_definitions: Tuple[Tuple[str, str], ...],
) -> None:
    existing_columns = _table_columns(conn, table_name)
    for column_name, column_definition in column_definitions:
        if column_name in existing_columns:
            continue
        savepoint = f"migrate_{table_name}_{column_name}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            conn.execute(
                f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"
            )
        except Exception as exc:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            message = str(exc).lower()
            if "already exists" not in message and "duplicate column" not in message:
                raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            existing_columns.add(column_name)


def _sha256_chain_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def append_audit_log(
    conn: DatabaseConnection,
    health_id: str,
    accessor_role: str,
    accessed_at: Optional[str] = None,
) -> str:
    timestamp = accessed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.lock_table_for_append("audit_logs")
    last_row = conn.execute(
        "SELECT record_hash FROM audit_logs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    previous_hash = last_row["record_hash"] if last_row and last_row["record_hash"] else "GENESIS"
    record_hash = _sha256_chain_hash(previous_hash, health_id, accessor_role, timestamp)
    conn.execute(
        """
        INSERT INTO audit_logs
            (health_id, accessor_role, accessed_at, prev_hash, record_hash)
        VALUES (?, ?, ?, ?, ?)
        """,
        (health_id, accessor_role, timestamp, previous_hash, record_hash),
    )
    return record_hash


def _handover_record_hash(
    previous_hash: str,
    health_id: str,
    responder_name: str,
    responder_phone: str,
    responder_relation: str,
    biometric_method: str,
    biometric_token_hash: str,
    recorded_at: str,
) -> str:
    return _sha256_chain_hash(
        previous_hash,
        health_id,
        responder_name,
        responder_phone,
        responder_relation,
        biometric_method,
        biometric_token_hash,
        recorded_at,
    )


def verify_ledger_integrity(conn: DatabaseConnection) -> bool:
    previous_hash = "GENESIS"
    rows = conn.execute(
        """
        SELECT health_id, accessor_role, accessed_at, prev_hash, record_hash
        FROM audit_logs ORDER BY id
        """
    ).fetchall()
    for row in rows:
        expected_hash = _sha256_chain_hash(
            previous_hash,
            str(row["health_id"]),
            str(row["accessor_role"]),
            str(row["accessed_at"]),
        )
        if row["prev_hash"] != previous_hash or row["record_hash"] != expected_hash:
            return False
        previous_hash = expected_hash
    return True


def verify_handover_integrity(conn: DatabaseConnection) -> bool:
    previous_hash = "GENESIS"
    rows = conn.execute(
        """
        SELECT health_id, responder_name, responder_phone, responder_relation,
               biometric_method, biometric_token_hash, recorded_at, prev_hash,
               record_hash
        FROM emergency_handovers ORDER BY id
        """
    ).fetchall()
    for row in rows:
        expected_hash = _handover_record_hash(
            previous_hash,
            str(row["health_id"]),
            str(row["responder_name"]),
            str(row["responder_phone"]),
            str(row["responder_relation"]),
            str(row["biometric_method"]),
            str(row["biometric_token_hash"]),
            str(row["recorded_at"]),
        )
        if row["prev_hash"] != previous_hash or row["record_hash"] != expected_hash:
            return False
        previous_hash = expected_hash
    return True


def _backfill_audit_ledger(conn: DatabaseConnection) -> None:
    rows = conn.execute(
        """
        SELECT id, health_id, accessor_role, accessed_at, record_hash
        FROM audit_logs ORDER BY id
        """
    ).fetchall()
    if not rows or any(row["record_hash"] for row in rows):
        return
    previous_hash = "GENESIS"
    for row in rows:
        record_hash = _sha256_chain_hash(
            previous_hash,
            str(row["health_id"]),
            str(row["accessor_role"]),
            str(row["accessed_at"]),
        )
        conn.execute(
            "UPDATE audit_logs SET prev_hash = ?, record_hash = ? WHERE id = ?",
            (previous_hash, record_hash, row["id"]),
        )
        previous_hash = record_hash


def _backfill_handover_ledger(conn: DatabaseConnection) -> None:
    rows = conn.execute(
        """
        SELECT id, health_id, responder_name, responder_phone, responder_relation,
               biometric_method, biometric_token_hash, recorded_at, record_hash
        FROM emergency_handovers ORDER BY id
        """
    ).fetchall()
    if not rows or any(row["record_hash"] for row in rows):
        return
    previous_hash = "GENESIS"
    for row in rows:
        record_hash = _handover_record_hash(
            previous_hash,
            str(row["health_id"]),
            str(row["responder_name"]),
            str(row["responder_phone"]),
            str(row["responder_relation"]),
            str(row["biometric_method"]),
            str(row["biometric_token_hash"]),
            str(row["recorded_at"]),
        )
        conn.execute(
            "UPDATE emergency_handovers SET prev_hash = ?, record_hash = ? WHERE id = ?",
            (previous_hash, record_hash, row["id"]),
        )
        previous_hash = record_hash


def init_db() -> None:
    """Initialize tables, seed the demo doctor, and upgrade legacy patient PINs."""
    legacy_report_files: List[Path] = []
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
                accessed_at TEXT NOT NULL,
                prev_hash TEXT NOT NULL DEFAULT 'GENESIS',
                record_hash TEXT NOT NULL DEFAULT ''
            )
            """
        )
        _ensure_columns(
            conn,
            "audit_logs",
            (
                ("prev_hash", "TEXT NOT NULL DEFAULT 'GENESIS'"),
                ("record_hash", "TEXT NOT NULL DEFAULT ''"),
            ),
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
        _ensure_columns(
            conn,
            "doctors",
            (
                ("specialization", "TEXT NOT NULL DEFAULT 'General & Emergency Medicine'"),
                ("license_no", "TEXT NOT NULL DEFAULT 'NMC-VERIFIED'"),
                ("phone", "TEXT NOT NULL DEFAULT ''"),
                ("city", "TEXT NOT NULL DEFAULT ''"),
            ),
        )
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
            f"""
            CREATE TABLE IF NOT EXISTS emergency_handovers (
                id {auto_id_type},
                health_id TEXT NOT NULL,
                responder_name TEXT NOT NULL,
                responder_phone TEXT NOT NULL,
                responder_relation TEXT NOT NULL,
                responder_id_ref TEXT,
                biometric_method TEXT NOT NULL,
                biometric_token_hash TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                record_hash TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                charge_status TEXT NOT NULL DEFAULT 'PENDING_CONFIRMATION',
                confirmed_by_doctor_id TEXT NOT NULL DEFAULT '',
                confirmed_at TEXT NOT NULL DEFAULT '',
                discrepancy_note TEXT NOT NULL DEFAULT '',
                handover_token_hash TEXT NOT NULL DEFAULT ''
            )
            """
        )
        _ensure_columns(
            conn,
            "emergency_handovers",
            (
                ("health_id", "TEXT NOT NULL DEFAULT ''"),
                ("responder_name", "TEXT NOT NULL DEFAULT ''"),
                ("responder_phone", "TEXT NOT NULL DEFAULT ''"),
                ("responder_relation", "TEXT NOT NULL DEFAULT ''"),
                ("responder_id_ref", "TEXT"),
                ("biometric_method", "TEXT NOT NULL DEFAULT 'Legacy'"),
                ("biometric_token_hash", "TEXT NOT NULL DEFAULT ''"),
                ("prev_hash", "TEXT NOT NULL DEFAULT 'GENESIS'"),
                ("record_hash", "TEXT NOT NULL DEFAULT ''"),
                ("recorded_at", "TEXT NOT NULL DEFAULT ''"),
                ("charge_status", "TEXT NOT NULL DEFAULT 'PENDING_CONFIRMATION'"),
                ("confirmed_by_doctor_id", "TEXT NOT NULL DEFAULT ''"),
                ("confirmed_at", "TEXT NOT NULL DEFAULT ''"),
                ("discrepancy_note", "TEXT NOT NULL DEFAULT ''"),
                ("handover_token_hash", "TEXT NOT NULL DEFAULT ''"),
            ),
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
        doctor_rows = conn.execute(
            "SELECT doctor_id, password_hash FROM doctors"
        ).fetchall()
        for doctor_row in doctor_rows:
            stored_hash = doctor_row["password_hash"] or ""
            hash_parts = stored_hash.split("$")
            is_password_hash = (
                len(hash_parts) == 3
                and hash_parts[0].startswith(("scrypt:", "pbkdf2:"))
                and bool(hash_parts[1])
                and bool(hash_parts[2])
            )
            if not is_password_hash:
                conn.execute(
                    "UPDATE doctors SET password_hash = ? WHERE doctor_id = ?",
                    (_hash_secret(stored_hash), doctor_row["doctor_id"]),
                )
        patient_rows = conn.execute(
            "SELECT health_id, pin_code, medications, conditions, critical_alerts, "
            "hindi_summary, sos_sms "
            "FROM patients"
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
            medications = patient_row["medications"]
            conditions = patient_row["conditions"]
            hindi_summary = patient_row["hindi_summary"]
            sos_sms = patient_row["sos_sms"]
            critical_alerts = patient_row["critical_alerts"]
            encrypted_medications = (
                medications if is_encrypted_field(medications)
                else encrypt_field(str(medications or ""))
            )
            encrypted_conditions = (
                conditions if is_encrypted_field(conditions)
                else encrypt_field(str(conditions or ""))
            )
            encrypted_hindi_summary = (
                hindi_summary if is_encrypted_field(hindi_summary)
                else encrypt_field(str(hindi_summary or ""))
            )
            encrypted_sos_sms = (
                sos_sms if is_encrypted_field(sos_sms)
                else encrypt_field(str(sos_sms or ""))
            )
            encrypted_critical_alerts = (
                critical_alerts if is_encrypted_field(critical_alerts)
                else encrypt_field(str(critical_alerts or ""))
            )
            if (
                encrypted_medications != medications
                or encrypted_conditions != conditions
                or encrypted_hindi_summary != hindi_summary
                or encrypted_sos_sms != sos_sms
                or encrypted_critical_alerts != critical_alerts
            ):
                conn.execute(
                    "UPDATE patients SET medications = ?, conditions = ?, critical_alerts = ?, "
                    "hindi_summary = ?, sos_sms = ? "
                    "WHERE health_id = ?",
                    (
                        encrypted_medications,
                        encrypted_conditions,
                        encrypted_critical_alerts,
                        encrypted_hindi_summary,
                        encrypted_sos_sms,
                        patient_row["health_id"],
                    ),
                )

        report_rows = conn.execute(
            "SELECT id, report_title, image_path, ai_summary FROM medical_reports"
        ).fetchall()
        for report in report_rows:
            title_value = report["report_title"]
            if not is_encrypted_field(title_value):
                title_value = encrypt_field(str(title_value or ""))
            image_value = str(report["image_path"] or "")
            if not is_encrypted_field(image_value):
                if image_value.startswith("data:image/"):
                    pass
                else:
                    image_path = (BASE_DIR / "static" / image_value).resolve()
                    if image_path.parent == REPORT_DIR.resolve() and image_path.is_file():
                        extension = image_path.suffix.lower()
                        if extension in ALLOWED_EXTENSIONS:
                            image_value = _report_data_uri(
                                image_path.read_bytes(),
                                extension,
                            )
                            legacy_report_files.append(image_path)
                image_value = encrypt_field(image_value)

            summary_value = report["ai_summary"]
            if not is_encrypted_field(summary_value):
                summary_value = encrypt_field(str(summary_value or ""))
            conn.execute(
                "UPDATE medical_reports SET report_title = ?, image_path = ?, ai_summary = ? "
                "WHERE id = ?",
                (title_value, image_value, summary_value, report["id"]),
            )

        handover_rows = conn.execute(
            """
            SELECT id, responder_name, responder_phone, responder_id_ref
            FROM emergency_handovers
            """
        ).fetchall()
        for handover in handover_rows:
            responder_name = handover["responder_name"]
            responder_phone = handover["responder_phone"]
            responder_id_ref = handover["responder_id_ref"]
            encrypted_name = (
                responder_name if is_encrypted_field(responder_name)
                else encrypt_field(str(responder_name or ""))
            )
            encrypted_phone = (
                responder_phone if is_encrypted_field(responder_phone)
                else encrypt_field(str(responder_phone or ""))
            )
            encrypted_id_ref = (
                responder_id_ref
                if not responder_id_ref or is_encrypted_field(responder_id_ref)
                else encrypt_field(str(responder_id_ref))
            )
            if (
                encrypted_name != responder_name
                or encrypted_phone != responder_phone
                or encrypted_id_ref != responder_id_ref
            ):
                conn.execute(
                    """
                    UPDATE emergency_handovers
                    SET responder_name = ?, responder_phone = ?, responder_id_ref = ?
                    WHERE id = ?
                    """,
                    (encrypted_name, encrypted_phone, encrypted_id_ref, handover["id"]),
                )

        _backfill_audit_ledger(conn)
        _backfill_handover_ledger(conn)
        conn.commit()
    for report_path in legacy_report_files:
        try:
            report_path.unlink()
        except FileNotFoundError:
            pass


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


def _prepare_report_rows(
    rows: List[Any],
    include_images: bool = True,
) -> List[Dict[str, Any]]:
    reports = [dict(row) for row in rows]
    for report in reports:
        report["report_title"] = decrypt_field(str(report.get("report_title") or ""))
        report["ai_summary"] = decrypt_field(str(report.get("ai_summary") or ""))
        if include_images:
            image_path = decrypt_field(str(report.get("image_path") or ""))
            report["image_src"] = _report_image_src(image_path)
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


def _life_saving_alerts(patient: Dict[str, Any]) -> List[str]:
    alerts = []
    blood_group = str(patient.get("blood_group") or "").strip()
    allergies = str(patient.get("allergies") or "").strip()
    if blood_group:
        alerts.append(f"Blood group {blood_group} — verify before transfusion.")
    if allergies and allergies.lower() != "none reported":
        alerts.append(f"Check recorded allergies: {allergies}.")
    return alerts


def _hydrate_patient(row: Any, decrypt_tier2: bool = False) -> Dict[str, Any]:
    """Convert a patient row for a view; decrypt clinical fields only when authorized."""
    data = dict(row)
    if decrypt_tier2:
        for field_name in (
            "medications", "conditions", "critical_alerts", "hindi_summary",
        ):
            if field_name in data:
                data[field_name] = decrypt_field(str(data.get(field_name) or ""))
        data["alerts_list"] = _parse_alerts(data.get("critical_alerts"))
    else:
        data["alerts_list"] = []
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
                brief = generate_responder_brief({
                    "full_name": full_name,
                    "blood_group": blood_group,
                    "allergies": allergies,
                })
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
                ai_note = "(offline safety fallback — AI unavailable)"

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
                        encrypt_field(medications),
                        encrypt_field(conditions),
                        contact_name,
                        contact_phone,
                        encrypt_field(json.dumps(critical_alerts, ensure_ascii=False)),
                        encrypt_field(hindi_summary),
                        encrypt_field(sos_sms),
                    ),
                )
                append_audit_log(conn, health_id, "Patient Record Created")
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

            if not check_password_hash(row["pin_code"], pin_code):
                flash("Incorrect PIN Code.", "error")
                return redirect(url_for("patient_portal"))

            session["patient_health_id"] = row["health_id"]
            session["patient_family_owner_health_id"] = row["health_id"]
            flash(f"Unlocked Private Vault for {row['full_name']} ({row['health_id']}) via PIN.", "success")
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
                            encrypt_field(title_for_row),
                            encrypt_field(image_data_uri),
                            encrypt_field(ai_summary),
                            now_str,
                        ),
                    )
                    append_audit_log(conn, active_id, "Medical Report Uploaded")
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
    handover_records: List[Dict[str, Any]] = []
    ledger_integrity_verified = False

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
                accessor_role = (
                    f"Family Vault Access by Owner {family_owner_health_id}"
                    if active_health_id != family_owner_health_id
                    else "Patient Vault Access"
                )
                append_audit_log(conn, active_health_id, accessor_role)
                patient = _hydrate_patient(row, decrypt_tier2=True)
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
                handover_rows = conn.execute(
                    """
                    SELECT id, responder_name, responder_phone, responder_relation,
                           biometric_method, recorded_at, record_hash, charge_status
                    FROM emergency_handovers
                    WHERE health_id = ?
                    ORDER BY id DESC
                    LIMIT 20
                    """,
                    (active_health_id,),
                ).fetchall()
                handover_records = [dict(item) for item in handover_rows]
                for item in handover_records:
                    item["responder_name"] = decrypt_field(item["responder_name"])
                    item["responder_phone"] = decrypt_field(item["responder_phone"])
                    item["short_record_hash"] = str(item["record_hash"])[:12] + "…"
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
                ledger_integrity_verified = verify_ledger_integrity(conn)

    return render_template(
        "patient_vault.html",
        patient=patient,
        reports=reports,
        audit_logs=audit_logs,
        family_members=family_members,
        handover_records=handover_records,
        ledger_integrity_verified=ledger_integrity_verified,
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
        append_audit_log(
            conn,
            owner_health_id,
            f"Family Link Shared with {member_health_id} ({relationship})",
        )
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
        if family_link is not None and target_patient is not None:
            append_audit_log(
                conn,
                member_id,
                f"Family Vault Switch by Owner {owner_health_id}",
            )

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
        if updated:
            append_audit_log(conn, active_id, "Patient PIN Rotated")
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

        stored_image_path = decrypt_field(str(report["image_path"] or ""))
        if not (stored_image_path.startswith("data:image/") and ";base64," in stored_image_path):
            image_path = (BASE_DIR / "static" / stored_image_path).resolve()
            if image_path.parent != REPORT_DIR.resolve():
                abort(400, description="Invalid report image path.")
            if image_path.is_file():
                image_path.unlink()
        append_audit_log(conn, active_id, "REPORT_DELETED")
        conn.execute(
            "DELETE FROM medical_reports WHERE id = ? AND health_id = ?",
            (report_id, active_id),
        )
        conn.commit()

    flash("Medical report deleted.", "success")
    return redirect(url_for("patient_portal"))


def _clear_doctor_grant() -> None:
    for key in (
        "doctor_grant_health_id",
        "doctor_grant_visit_mode",
        "doctor_grant_clinical_scope",
        "doctor_grant_override",
        "doctor_grant_expires_at",
        "doctor_grant_method",
    ):
        session.pop(key, None)


def _specialization_matches_scope(specialization: str, clinical_scope: str) -> bool:
    normalized_specialization = specialization.lower().replace("&", "and")
    normalized_scope = clinical_scope.lower().strip()
    if "general" in normalized_specialization or "emergency" in normalized_specialization:
        return True
    aliases = {
        "cardiology": ("cardio", "heart"),
        "respiratory": ("respiratory", "pulmon", "chest", "asthma"),
        "orthopedics": ("orthop", "orthopa", "bone", "musculoskeletal"),
        "neurology": ("neuro", "brain"),
        "endocrinology": ("endocr", "diabet"),
        "other": (),
    }
    terms = aliases.get(normalized_scope, (normalized_scope,))
    return any(term in normalized_specialization for term in terms)


def _doctor_visit_data(
    conn: DatabaseConnection,
    health_id: str,
    visit_mode: str,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if visit_mode == "OPD":
        row = conn.execute(
            """
            SELECT health_id, full_name, blood_group, allergies, medications,
                   contact_name, contact_phone
            FROM patients WHERE health_id = ?
            """,
            (health_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Patient record was not found.")
        patient = dict(row)
        patient["medications"] = decrypt_field(str(patient.get("medications") or ""))
        patient["conditions"] = None
        patient["hindi_summary"] = None
        patient["alerts_list"] = _life_saving_alerts(patient)
        latest_report = conn.execute(
            """
            SELECT id, report_title, ai_summary, uploaded_at
            FROM medical_reports
            WHERE health_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (health_id,),
        ).fetchone()
        reports: List[Dict[str, Any]] = []
        if latest_report is not None:
            report = dict(latest_report)
            report["report_title"] = decrypt_field(
                str(report.get("report_title") or "")
            )
            report["ai_summary"] = decrypt_field(str(report.get("ai_summary") or ""))
            report["image_src"] = None
            reports = [report]
        return patient, reports, []

    row = conn.execute(
        """
        SELECT health_id, full_name, blood_group, allergies, medications,
               conditions, contact_name, contact_phone, critical_alerts, hindi_summary
        FROM patients WHERE health_id = ?
        """,
        (health_id,),
    ).fetchone()
    if row is None:
        raise LookupError("Patient record was not found.")
    patient = _hydrate_patient(row, decrypt_tier2=True)
    report_rows = conn.execute(
        """
        SELECT id, health_id, report_title, image_path, ai_summary, uploaded_at
        FROM medical_reports
        WHERE health_id = ?
        ORDER BY id DESC
        """,
        (health_id,),
    ).fetchall()
    reports = _prepare_report_rows(report_rows)
    handover_rows = conn.execute(
        """
        SELECT id, responder_name, responder_phone, responder_relation,
               biometric_method, recorded_at, record_hash, charge_status
        FROM emergency_handovers
        WHERE health_id = ? AND charge_status = 'CONFIRMED'
        ORDER BY id DESC
        LIMIT 10
        """,
        (health_id,),
    ).fetchall()
    handovers = [dict(item) for item in handover_rows]
    for item in handovers:
        item["responder_name"] = decrypt_field(item["responder_name"])
        item["responder_phone"] = decrypt_field(item["responder_phone"])
    return patient, reports, handovers


@app.route("/doctor", methods=["GET", "POST"])
def doctor_portal():
    """Authenticated doctor portal with consented, time-limited clinical access."""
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
    handover_records: List[Dict[str, Any]] = []
    pending_handovers: List[Dict[str, Any]] = []
    error_message: Optional[str] = None
    verified_method: Optional[str] = None
    searched_id = ""
    visit_mode = "OPD"
    clinical_scope = "General"
    grant_expires_at = session.get("doctor_grant_expires_at")
    handover_token_once = None
    ledger_integrity_verified = False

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
                with get_db_connection() as conn:
                    append_audit_log(
                        conn,
                        f"DOCTOR-{doctor_row['doctor_id']}",
                        "Doctor Login",
                    )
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
                    "SELECT doctor_id FROM doctors WHERE doctor_id LIKE ?",
                    ("DOC-%",),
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
                append_audit_log(conn, f"DOCTOR-{new_doctor_id}", "DOCTOR_REGISTERED")
                conn.commit()
            session.clear()
            session["doctor_id"] = new_doctor_id
            flash(f"Registration complete. Your Doctor ID is {new_doctor_id}.", "success")
            return redirect(url_for("doctor_portal"))

        if action == "doctor_logout":
            session.clear()
            flash("Doctor portal locked.", "success")
            return redirect(url_for("doctor_portal"))

        if doctor is None:
            flash("Log in as a doctor before searching patient records.", "error")
            return redirect(url_for("doctor_portal"))

        searched_id = (request.form.get("health_id") or "").strip().upper()
        visit_mode = (request.form.get("visit_mode") or "OPD").strip().upper()
        if visit_mode not in {"OPD", "EMERGENCY"}:
            visit_mode = "OPD"
        clinical_scope = (request.form.get("clinical_scope") or "General").strip()
        valid_scopes = {
            "General", "Cardiology", "Respiratory", "Orthopedics",
            "Neurology", "Endocrinology", "Other",
        }
        if clinical_scope not in valid_scopes:
            clinical_scope = "General"
        patient_pin = (request.form.get("patient_pin") or "").strip()
        override_reason = (request.form.get("emergency_override_reason") or "").strip()

        if not searched_id:
            error_message = "Please enter a valid Patient Health ID (e.g., MEDI-4829)."
        else:
            with get_db_connection() as conn:
                auth_row = conn.execute(
                    "SELECT pin_code FROM patients WHERE health_id = ?",
                    (searched_id,),
                ).fetchone()
                pending_rows = conn.execute(
                    """
                    SELECT id, health_id, responder_name, responder_phone,
                           responder_relation, biometric_method, recorded_at
                    FROM emergency_handovers
                    WHERE health_id = ? AND charge_status = 'PENDING_CONFIRMATION'
                    ORDER BY id DESC
                    """,
                    (searched_id,),
                ).fetchall()
                pending_handovers = [dict(item) for item in pending_rows]
                for item in pending_handovers:
                    item["responder_name"] = decrypt_field(item["responder_name"])
                    item["responder_phone"] = decrypt_field(item["responder_phone"])
                if auth_row is None:
                    error_message = f"No patient record found for Health ID '{searched_id}'."
                else:
                    pin_verified = bool(patient_pin) and check_password_hash(
                        auth_row["pin_code"], patient_pin
                    )
                    confirmed_handover = False
                    if visit_mode == "EMERGENCY":
                        confirmed_handover = conn.execute(
                            """
                            SELECT 1 FROM emergency_handovers
                            WHERE health_id = ? AND charge_status = 'CONFIRMED'
                            LIMIT 1
                            """,
                            (searched_id,),
                        ).fetchone() is not None
                    if not pin_verified and not confirmed_handover:
                        error_message = (
                            "Patient PIN is required; Emergency mode may also use "
                            "a confirmed emergency handover."
                        )
                    else:
                        specialization_matches = _specialization_matches_scope(
                            doctor["specialization"], clinical_scope
                        )
                        if not specialization_matches and not override_reason:
                            error_message = (
                                "Your specialization does not match this clinical scope. "
                                "Enter an Emergency Override Reason to continue."
                            )
                        elif not specialization_matches and len(override_reason) > 500:
                            error_message = (
                                "Emergency Override Reason must be 500 characters or fewer."
                            )
                        else:
                            verified_method = (
                                "Patient PIN"
                                if pin_verified
                                else "Confirmed Emergency Handover"
                            )
                            accessor_role = (
                                f"{doctor['doctor_name']} ({doctor['hospital_name']}; "
                                f"doctor_id={doctor['doctor_id']}; "
                                f"specialization={doctor['specialization']}) - "
                                f"{verified_method}; visit_mode={visit_mode}; "
                                f"clinical_scope={clinical_scope}"
                            )
                            if not specialization_matches:
                                accessor_role += (
                                    f"; Emergency Override Reason: {override_reason}"
                                )
                            append_audit_log(conn, searched_id, accessor_role)
                            session["doctor_grant_health_id"] = searched_id
                            session["doctor_grant_visit_mode"] = visit_mode
                            session["doctor_grant_clinical_scope"] = clinical_scope
                            session["doctor_grant_override"] = not specialization_matches
                            session["doctor_grant_method"] = verified_method
                            session["doctor_grant_expires_at"] = time.time() + 600
                            grant_expires_at = session["doctor_grant_expires_at"]
                            patient, reports, handover_records = _doctor_visit_data(
                                conn, searched_id, visit_mode
                            )
                            ledger_integrity_verified = verify_ledger_integrity(conn)
                conn.commit()
    elif doctor is not None:
        try:
            grant_expires_at = float(session.get("doctor_grant_expires_at", 0))
        except (TypeError, ValueError):
            grant_expires_at = 0
        if grant_expires_at and grant_expires_at <= time.time():
            _clear_doctor_grant()
            grant_expires_at = None
        grant_health_id = session.get("doctor_grant_health_id")
        if grant_health_id and grant_expires_at:
            visit_mode = session.get("doctor_grant_visit_mode", "OPD")
            clinical_scope = session.get("doctor_grant_clinical_scope", "General")
            specialization_matches = _specialization_matches_scope(
                doctor["specialization"], clinical_scope
            )
            if (
                visit_mode in {"OPD", "EMERGENCY"}
                and (specialization_matches or session.get("doctor_grant_override"))
            ):
                searched_id = grant_health_id
                verified_method = session.get("doctor_grant_method")
                with get_db_connection() as conn:
                    patient, reports, handover_records = _doctor_visit_data(
                        conn, searched_id, visit_mode
                    )
                    append_audit_log(
                        conn,
                        searched_id,
                        f"{doctor['doctor_name']} ({doctor['hospital_name']}; "
                        f"doctor_id={doctor['doctor_id']}; "
                        f"specialization={doctor['specialization']}) - "
                        f"Visit Refresh; visit_mode={visit_mode}",
                    )
                    ledger_integrity_verified = verify_ledger_integrity(conn)
            else:
                _clear_doctor_grant()
                grant_expires_at = None

    if doctor is not None:
        handover_token_once = session.pop("handover_token_once", None)

    return render_template(
        "doctor.html",
        patient=patient,
        reports=reports,
        handover_records=handover_records,
        pending_handovers=pending_handovers,
        error_message=error_message,
        verified_method=verified_method,
        searched_id=searched_id,
        local_ip=local_ip,
        doctor=doctor,
        visit_mode=visit_mode,
        clinical_scope=clinical_scope,
        grant_expires_at=grant_expires_at,
        handover_token_once=handover_token_once,
        ledger_integrity_verified=ledger_integrity_verified,
    )


@app.route("/doctor/close-visit", methods=["POST"])
def close_doctor_visit():
    if not session.get("doctor_id"):
        abort(403)
    health_id = session.get("doctor_grant_health_id")
    if health_id:
        with get_db_connection() as conn:
            append_audit_log(conn, health_id, "Doctor Visit Closed")
    _clear_doctor_grant()
    return redirect(url_for("doctor_portal"))


@app.route("/doctor/handover/<int:handover_id>/verify", methods=["POST"])
def verify_emergency_handover(handover_id: int):
    doctor_id = session.get("doctor_id")
    if not doctor_id:
        abort(403)
    raw_token = None
    with get_db_connection() as conn:
        doctor_row = conn.execute(
            "SELECT doctor_id, doctor_name, specialization, hospital_name "
            "FROM doctors WHERE doctor_id = ?",
            (doctor_id,),
        ).fetchone()
        if doctor_row is None:
            session.pop("doctor_id", None)
            abort(403)
        doctor = dict(doctor_row)
        handover = conn.execute(
            "SELECT id, health_id, charge_status FROM emergency_handovers WHERE id = ?",
            (handover_id,),
        ).fetchone()
        if handover is None:
            abort(404)
        decision = (request.form.get("decision") or "").strip().lower()
        if handover["charge_status"] != "PENDING_CONFIRMATION":
            flash("This handover has already been reviewed.", "warning")
            return redirect(url_for("doctor_portal"))
        confirmed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if decision == "confirm":
            raw_token = secrets.token_urlsafe(24)
            updated = conn.execute(
                """
                UPDATE emergency_handovers
                SET charge_status = 'CONFIRMED', confirmed_by_doctor_id = ?,
                    confirmed_at = ?, handover_token_hash = ?
                WHERE id = ? AND charge_status = 'PENDING_CONFIRMATION'
                """,
                (
                    doctor_id,
                    confirmed_at,
                    hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                    handover_id,
                ),
            ).rowcount
            if updated != 1:
                flash("This handover was reviewed by another doctor.", "warning")
                return redirect(url_for("doctor_portal"))
            audit_action = "HANDOVER_CONFIRMED"
            session["handover_token_once"] = raw_token
        elif decision == "flag":
            discrepancy_note = (request.form.get("discrepancy_note") or "").strip()
            if not discrepancy_note or len(discrepancy_note) > 500:
                flash("A discrepancy note of 1–500 characters is required.", "error")
                return redirect(url_for("doctor_portal"))
            updated = conn.execute(
                """
                UPDATE emergency_handovers
                SET charge_status = 'DISPUTED_FOR_POLICE',
                    confirmed_by_doctor_id = ?, confirmed_at = ?, discrepancy_note = ?
                WHERE id = ? AND charge_status = 'PENDING_CONFIRMATION'
                """,
                (doctor_id, confirmed_at, discrepancy_note, handover_id),
            ).rowcount
            if updated != 1:
                flash("This handover was reviewed by another doctor.", "warning")
                return redirect(url_for("doctor_portal"))
            audit_action = "DISPUTED_HANDOVER_LOGGED"
        else:
            flash("Select confirm or flag for this handover.", "error")
            return redirect(url_for("doctor_portal"))
        append_audit_log(
            conn,
            handover["health_id"],
            f"{audit_action} by {doctor['doctor_name']} ({doctor['hospital_name']}; "
            f"doctor_id={doctor['doctor_id']}; "
            f"specialization={doctor['specialization']}); "
            f"handover_id={handover_id}"
            + (
                f"; discrepancy_note_sha256="
                f"{hashlib.sha256(discrepancy_note.encode('utf-8')).hexdigest()}"
                if decision == "flag"
                else ""
            ),
        )
    flash("Handover review recorded.", "success")
    return redirect(url_for("doctor_portal"))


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


def _assistant_patient_context(
    conn: DatabaseConnection,
    health_id: str,
    family_owner_health_id: str,
) -> Optional[Dict[str, Any]]:
    patient_row = conn.execute(
        """
        SELECT health_id, full_name, blood_group, allergies, medications,
               conditions, contact_name, contact_phone
        FROM patients WHERE health_id = ?
        """,
        (health_id,),
    ).fetchone()
    if patient_row is None:
        return None

    if family_owner_health_id != health_id:
        linked = conn.execute(
            "SELECT 1 FROM family_links WHERE owner_health_id = ? AND member_health_id = ?",
            (family_owner_health_id, health_id),
        ).fetchone()
        if linked is None:
            family_owner_health_id = health_id

    append_audit_log(conn, health_id, "Patient AI Assistant Access")
    patient = dict(patient_row)
    patient["medications"] = decrypt_field(str(patient.get("medications") or ""))
    patient["conditions"] = decrypt_field(str(patient.get("conditions") or ""))

    family_rows = conn.execute(
        """
        SELECT p.health_id, p.full_name, p.blood_group, fl.relationship
        FROM family_links AS fl
        JOIN patients AS p ON p.health_id = fl.member_health_id
        WHERE fl.owner_health_id = ?
        ORDER BY fl.id
        """,
        (family_owner_health_id,),
    ).fetchall()
    family_members = [
        {
            "full_name": member["full_name"],
            "blood_group": member["blood_group"],
            "relationship": member["relationship"],
        }
        for member in family_rows
        if member["health_id"] != health_id
    ]
    if family_owner_health_id != health_id:
        owner_row = conn.execute(
            "SELECT full_name, blood_group FROM patients WHERE health_id = ?",
            (family_owner_health_id,),
        ).fetchone()
        if owner_row is not None:
            family_members.insert(0, {
                "full_name": owner_row["full_name"],
                "blood_group": owner_row["blood_group"],
                "relationship": "Account holder",
            })

    report_rows = conn.execute(
        """
        SELECT report_title, ai_summary, uploaded_at
        FROM medical_reports
        WHERE health_id = ?
        ORDER BY id DESC
        LIMIT 10
        """,
        (health_id,),
    ).fetchall()
    reports = [
        {
            "report_title": decrypt_field(str(report["report_title"] or "")),
            "ai_summary": decrypt_field(str(report["ai_summary"] or "")),
            "uploaded_at": report["uploaded_at"],
        }
        for report in report_rows
    ]
    audit_rows = conn.execute(
        """
        SELECT accessor_role, accessed_at
        FROM audit_logs
        WHERE health_id = ?
        ORDER BY id DESC
        LIMIT 20
        """,
        (health_id,),
    ).fetchall()
    handover_rows = conn.execute(
        """
        SELECT responder_name, responder_relation, biometric_method,
               recorded_at, charge_status
        FROM emergency_handovers
        WHERE health_id = ?
        ORDER BY id DESC
        LIMIT 10
        """,
        (health_id,),
    ).fetchall()
    handovers = [
        {
            "responder_name": decrypt_field(str(item["responder_name"] or "")),
            "responder_relation": item["responder_relation"],
            "biometric_method": item["biometric_method"],
            "recorded_at": item["recorded_at"],
            "charge_status": item["charge_status"],
        }
        for item in handover_rows
    ]
    return {
        "patient": patient,
        "family_members": family_members,
        "reports": reports,
        "audit_logs": [dict(item) for item in audit_rows],
        "handovers": handovers,
    }


def _assistant_doctor_context(
    conn: DatabaseConnection,
    doctor_id: str,
) -> Optional[Dict[str, Any]]:
    doctor_row = conn.execute(
        """
        SELECT doctor_id, doctor_name, specialization, hospital_name, city
        FROM doctors WHERE doctor_id = ?
        """,
        (doctor_id,),
    ).fetchone()
    if doctor_row is None:
        return None
    doctor = dict(doctor_row)
    context: Dict[str, Any] = {"doctor": doctor, "active_visit": None}

    try:
        grant_expires_at = float(session.get("doctor_grant_expires_at", 0))
    except (TypeError, ValueError):
        grant_expires_at = 0
    health_id = session.get("doctor_grant_health_id")
    visit_mode = session.get("doctor_grant_visit_mode")
    clinical_scope = session.get("doctor_grant_clinical_scope", "General")
    specialization_matches = _specialization_matches_scope(
        str(doctor.get("specialization") or ""),
        str(clinical_scope or "General"),
    )
    if (
        not health_id
        or grant_expires_at <= time.time()
        or visit_mode not in {"OPD", "EMERGENCY"}
        or (not specialization_matches and not session.get("doctor_grant_override"))
    ):
        if health_id or grant_expires_at:
            _clear_doctor_grant()
        return context

    if visit_mode == "OPD":
        patient_row = conn.execute(
            """
            SELECT full_name, blood_group, allergies, medications
            FROM patients WHERE health_id = ?
            """,
            (health_id,),
        ).fetchone()
    else:
        patient_row = conn.execute(
            """
            SELECT full_name, blood_group, allergies, medications, conditions,
                   hindi_summary
            FROM patients WHERE health_id = ?
            """,
            (health_id,),
        ).fetchone()
    if patient_row is None:
        _clear_doctor_grant()
        return context

    patient = dict(patient_row)
    for field_name in ("medications",):
        patient[field_name] = decrypt_field(str(patient.get(field_name) or ""))
    if visit_mode == "EMERGENCY":
        for field_name in ("conditions", "hindi_summary"):
            patient[field_name] = decrypt_field(str(patient.get(field_name) or ""))

    report_limit = 1 if visit_mode == "OPD" else 10
    report_rows = conn.execute(
        """
        SELECT report_title, ai_summary, uploaded_at
        FROM medical_reports
        WHERE health_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (health_id, report_limit),
    ).fetchall()
    reports = [
        {
            "report_title": decrypt_field(str(report["report_title"] or "")),
            "ai_summary": decrypt_field(str(report["ai_summary"] or "")),
            "uploaded_at": report["uploaded_at"],
        }
        for report in report_rows
    ]

    handovers: List[Dict[str, Any]] = []
    if visit_mode == "EMERGENCY":
        handover_rows = conn.execute(
            """
            SELECT responder_name, responder_relation, recorded_at, charge_status
            FROM emergency_handovers
            WHERE health_id = ?
            ORDER BY id DESC
            LIMIT 20
            """,
            (health_id,),
        ).fetchall()
        handovers = [
            {
                "responder_name": decrypt_field(str(item["responder_name"] or "")),
                "responder_relation": item["responder_relation"],
                "recorded_at": item["recorded_at"],
                "charge_status": item["charge_status"],
            }
            for item in handover_rows
        ]

    append_audit_log(
        conn,
        str(health_id),
        f"{doctor['doctor_name']} ({doctor['hospital_name']}) - "
        f"AI Assistant Access; visit_mode={visit_mode}",
    )
    context["active_visit"] = {
        "visit_mode": visit_mode,
        "patient": patient,
        "reports": reports,
        "handovers": handovers,
    }
    return context


@app.route("/api/assistant", methods=["POST"])
def api_portal_assistant():
    """Provide an in-process assistant with authenticated, role-limited context."""
    if not request.is_json:
        return jsonify({"error": "Send a JSON request."}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a JSON object."}), 400
    question = payload.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 500:
        return jsonify({"error": "Enter a question of 1–500 characters."}), 400
    target_lang = "hi" if payload.get("lang") == "hi" else "en"

    patient_health_id = session.get("patient_health_id")
    if patient_health_id:
        family_owner_health_id = (
            session.get("patient_family_owner_health_id") or patient_health_id
        )
        with get_db_connection() as conn:
            context_data = _assistant_patient_context(
                conn,
                str(patient_health_id),
                str(family_owner_health_id),
            )
        if context_data is None:
            session.pop("patient_health_id", None)
            session.pop("patient_family_owner_health_id", None)
            return jsonify({"error": "Please sign in first."}), 401
        role = "patient"
    else:
        doctor_id = session.get("doctor_id")
        if not doctor_id:
            return jsonify({"error": "Please sign in first."}), 401
        with get_db_connection() as conn:
            context_data = _assistant_doctor_context(conn, str(doctor_id))
        if context_data is None:
            session.pop("doctor_id", None)
            _clear_doctor_grant()
            return jsonify({"error": "Please sign in first."}), 401
        role = "doctor"

    answer = answer_portal_assistant(
        question.strip(),
        role,
        context_data,
        target_lang,
    )
    return jsonify({"answer": answer})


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

    conditions = decrypt_field(str(patient_row["conditions"] or "")).strip()
    medications = decrypt_field(str(patient_row["medications"] or "")).strip()
    report_title = (
        decrypt_field(str(latest_report["report_title"] or "")).strip()
        if latest_report
        else ""
    )
    report_summary = (
        decrypt_field(str(latest_report["ai_summary"] or "")).strip()
        if latest_report
        else ""
    )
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


def _webauthn_settings() -> Tuple[str, str]:
    origin = os.getenv("WEBAUTHN_ORIGIN", "").strip() or request.host_url.rstrip("/")
    parsed_origin = urlparse(origin)
    rp_id = os.getenv("WEBAUTHN_RP_ID", "").strip() or (
        parsed_origin.hostname or ""
    )
    if not rp_id:
        raise ValueError("WebAuthn relying-party ID is unavailable.")
    return origin, rp_id


def _append_handover(
    conn: DatabaseConnection,
    health_id: str,
    responder_name: str,
    responder_phone: str,
    responder_relation: str,
    responder_id_ref: str,
    biometric_method: str,
    biometric_token_hash: str,
    recorded_at: str,
) -> None:
    conn.lock_table_for_append("emergency_handovers")
    last_row = conn.execute(
        "SELECT record_hash FROM emergency_handovers ORDER BY id DESC LIMIT 1"
    ).fetchone()
    previous_hash = last_row["record_hash"] if last_row and last_row["record_hash"] else "GENESIS"
    record_hash = _handover_record_hash(
        previous_hash,
        health_id,
        responder_name,
        responder_phone,
        responder_relation,
        biometric_method,
        biometric_token_hash,
        recorded_at,
    )
    conn.execute(
        """
        INSERT INTO emergency_handovers (
            health_id, responder_name, responder_phone, responder_relation,
            responder_id_ref, biometric_method, biometric_token_hash,
            prev_hash, record_hash, recorded_at, charge_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_CONFIRMATION')
        """,
        (
            health_id, responder_name, responder_phone, responder_relation,
            responder_id_ref, biometric_method, biometric_token_hash,
            previous_hash, record_hash, recorded_at,
        ),
    )


@app.route("/emergency/<health_id>/webauthn-options", methods=["POST"])
def emergency_webauthn_options(health_id: str):
    normalized_id = (health_id or "").strip().upper()
    with get_db_connection() as conn:
        exists = conn.execute(
            "SELECT 1 FROM patients WHERE health_id = ?", (normalized_id,)
        ).fetchone()
    if exists is None:
        abort(404)
    try:
        from webauthn import generate_registration_options
        from webauthn.helpers import options_to_json
        from webauthn.helpers.structs import (
            AuthenticatorAttachment,
            AuthenticatorSelectionCriteria,
            UserVerificationRequirement,
        )

        origin, rp_id = _webauthn_settings()
        registration_options = generate_registration_options(
            rp_id=rp_id,
            rp_name="SASTRA Health Emergency Check-In",
            user_id=hashlib.sha256(normalized_id.encode("utf-8")).digest()[:16],
            user_name="emergency-responder",
            user_display_name="Emergency Responder",
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
        )
    except (ImportError, ValueError) as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400

    challenge = registration_options.challenge
    fallback_nonce = secrets.token_urlsafe(32)
    session["responder_challenge"] = base64.urlsafe_b64encode(challenge).decode("ascii").rstrip("=")
    session["responder_challenge_health_id"] = normalized_id
    session["responder_fallback_nonce"] = fallback_nonce
    session["responder_webauthn_origin"] = origin
    session["responder_webauthn_rp_id"] = rp_id
    return jsonify({
        "status": "success",
        "options": json.loads(options_to_json(registration_options)),
        "fallback_nonce": fallback_nonce,
    })


@app.route("/emergency/<health_id>/checkin", methods=["GET", "POST"])
def emergency_responder_checkin(health_id: str):
    normalized_id = (health_id or "").strip().upper()
    if request.method == "GET":
        return redirect(url_for("emergency_view", health_id=normalized_id))
    try:
        return _process_emergency_responder_checkin(normalized_id)
    except Exception as exc:
        traceback.print_exc()
        if isinstance(exc, HTTPException):
            raise
        flash("Responder check-in could not be completed. Please try again.", "error")
        return redirect(url_for("emergency_view", health_id=normalized_id))


def _process_emergency_responder_checkin(health_id: str):
    normalized_id = (health_id or "").strip().upper()
    responder_name = (request.form.get("responder_name") or "").strip()
    responder_phone = (request.form.get("responder_phone") or "").strip()
    responder_relation = (request.form.get("responder_relation") or "").strip()
    responder_id_ref = (request.form.get("responder_id_ref") or "").strip()
    biometric_method = (request.form.get("biometric_method") or "").strip()
    relation_options = {
        "Bystander", "Ambulance / 108 Staff", "Police", "Colleague",
        "Family Friend", "Family",
    }
    if (
        not responder_name or len(responder_name) > 120
        or not responder_phone or len(responder_phone) > 32
        or responder_relation not in relation_options
        or len(responder_id_ref) > 4
    ):
        flash("Complete the responder name, mobile number, role, and valid ID digits.", "error")
        return redirect(url_for("emergency_view", health_id=normalized_id))

    challenge_health_id = session.get("responder_challenge_health_id")
    biometric_token_hash = ""
    if challenge_health_id != normalized_id:
        flash("Complete the verification step before check-in.", "error")
        return redirect(url_for("emergency_view", health_id=normalized_id))

    if biometric_method == "WebAuthn Fingerprint":
        try:
            from webauthn import verify_registration_response
            from webauthn.helpers.exceptions import InvalidRegistrationResponse

            challenge_text = session.get("responder_challenge", "")
            challenge_bytes = base64.urlsafe_b64decode(
                challenge_text + "=" * (-len(challenge_text) % 4)
            )
            credential = json.loads(request.form.get("webauthn_credential") or "{}")
            verification = verify_registration_response(
                credential=credential,
                expected_challenge=challenge_bytes,
                expected_rp_id=session.get("responder_webauthn_rp_id"),
                expected_origin=session.get("responder_webauthn_origin"),
                require_user_verification=True,
            )
            if not verification.verified:
                raise ValueError("Platform user verification did not succeed.")
            attestation = credential.get("response", {}).get("attestationObject", "")
            biometric_token_hash = hashlib.sha256(
                base64.urlsafe_b64decode(attestation + "=" * (-len(attestation) % 4))
            ).hexdigest()
        except ImportError:
            flash("WebAuthn verification is unavailable. Use the clearly marked fallback.", "error")
            return redirect(url_for("emergency_view", health_id=normalized_id))
        except (
            InvalidRegistrationResponse,
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ):
            flash("WebAuthn verification failed. Try again or use the clearly marked fallback.", "error")
            return redirect(url_for("emergency_view", health_id=normalized_id))
    elif biometric_method == "Device Biometric Fallback":
        fallback_nonce = session.get("responder_fallback_nonce", "")
        supplied_hash = (request.form.get("biometric_token_hash") or "").strip().lower()
        expected_hash = hashlib.sha256(fallback_nonce.encode("utf-8")).hexdigest()
        if not fallback_nonce or not hmac.compare_digest(supplied_hash, expected_hash):
            flash("Hold-to-confirm fallback did not complete. Please try again.", "error")
            return redirect(url_for("emergency_view", health_id=normalized_id))
        biometric_token_hash = expected_hash
    else:
        flash("Complete platform verification or the timed fallback.", "error")
        return redirect(url_for("emergency_view", health_id=normalized_id))

    recorded_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    encrypted_name = encrypt_field(responder_name)
    encrypted_phone = encrypt_field(responder_phone)
    encrypted_id_ref = encrypt_field(responder_id_ref) if responder_id_ref else ""
    with get_db_connection() as conn:
        exists = conn.execute(
            "SELECT 1 FROM patients WHERE health_id = ?", (normalized_id,)
        ).fetchone()
        if exists is None:
            abort(404)
        _append_handover(
            conn,
            normalized_id,
            encrypted_name,
            encrypted_phone,
            responder_relation,
            encrypted_id_ref,
            biometric_method,
            biometric_token_hash,
            recorded_at,
        )
        append_audit_log(conn, normalized_id, "Emergency Responder Check-In")

    session[f"responder_verified_{normalized_id}"] = True
    session[f"responder_verified_at_{normalized_id}"] = time.time()
    for key in (
        "responder_challenge",
        "responder_challenge_health_id",
        "responder_fallback_nonce",
        "responder_webauthn_origin",
        "responder_webauthn_rp_id",
    ):
        session.pop(key, None)
    flash("Responder check-in recorded. A duty doctor must confirm the handover.", "success")
    return redirect(url_for("emergency_view", health_id=normalized_id))


@app.route("/emergency/<health_id>", methods=["GET"])
def emergency_view(health_id: str):
    """Expose Tier-1 emergency data, gating interactive actions behind responder check-in."""
    normalized_id = (health_id or "").strip().upper()
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT health_id, full_name, blood_group, allergies, contact_name,
                   contact_phone
            FROM patients WHERE health_id = ?
            """,
            (normalized_id,),
        ).fetchone()
        if row is None:
            abort(404, description="Emergency Medical Profile not found.")
        append_audit_log(conn, normalized_id, "Emergency QR Scan")

    profile = _hydrate_patient(row)
    verified_at = session.get(f"responder_verified_at_{normalized_id}", 0)
    responder_verified = (
        session.get(f"responder_verified_{normalized_id}") is True
        and isinstance(verified_at, (int, float))
        and time.time() - verified_at <= 1800
    )
    if not responder_verified:
        session.pop(f"responder_verified_{normalized_id}", None)
        session.pop(f"responder_verified_at_{normalized_id}", None)
    profile["alerts_list"] = _life_saving_alerts(profile)
    profile["sos_sms"] = ""

    return render_template(
        "responder.html",
        profile=profile,
        alerts=profile.get("alerts_list", []),
        responder_verified=responder_verified,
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
            ("handovers", "emergency_handovers"),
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
        patients = []
        patient_rows = conn.execute(
                """
                SELECT health_id
                FROM patients
                ORDER BY health_id
                """
            ).fetchall()
        for row in patient_rows:
            patients.append({
                "health_id": "MEDI-****",
                "full_name": "[PRIVATE]",
                "blood_group": "[PRIVATE]",
                "allergies": "[ENCRYPTED / PRIVATE]",
                "contact_name": "[PRIVATE]",
                "contact_phone": "[PRIVATE]",
                "qr_src": None,
            })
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
        reports = []
        report_rows = conn.execute(
                """
                SELECT id, health_id, image_path, ai_summary, uploaded_at
                FROM medical_reports
                ORDER BY id DESC
                """
            ).fetchall()
        for row in report_rows:
            reports.append({
                "id": row["id"],
                "health_id": "MEDI-****",
                "report_title": "[ENCRYPTED]",
                "image_src": None,
                "ai_summary": "[ENCRYPTED]",
                "uploaded_at": row["uploaded_at"],
                "wrapped_key_present": (
                    has_wrapped_key(row["image_path"])
                    and has_wrapped_key(row["ai_summary"])
                ),
            })
        audit_logs = []
        audit_rows = conn.execute(
                """
                SELECT id, health_id, accessor_role, accessed_at, prev_hash, record_hash
                FROM audit_logs
                ORDER BY id DESC
                LIMIT 50
                """
            ).fetchall()
        for row in audit_rows:
            role = str(row["accessor_role"])
            override_recorded = "; Emergency Override Reason:" in role
            if override_recorded:
                role = role.split("; Emergency Override Reason:", 1)[0]
                role += " [OVERRIDE RECORDED]"
            audit_logs.append({
                "id": row["id"],
                "health_id": "MEDI-****",
                "accessor_role": role,
                "accessed_at": row["accessed_at"],
                "prev_hash": str(row["prev_hash"])[:12],
                "record_hash": str(row["record_hash"])[:12],
            })
        handover_rows = conn.execute(
            """
            SELECT id, responder_id_ref, biometric_method, biometric_token_hash,
                   recorded_at, charge_status, record_hash
            FROM emergency_handovers
            ORDER BY id DESC
            LIMIT 100
            """
        ).fetchall()
        handovers = [
            {
                "id": row["id"],
                "health_id": "MEDI-****",
                "responder_id_ref": (
                    "[ENCRYPTED]" if row["responder_id_ref"] else "[NOT PROVIDED]"
                ),
                "biometric_method": row["biometric_method"],
                "biometric_token_hash_prefix": str(row["biometric_token_hash"])[:12],
                "recorded_at": row["recorded_at"],
                "charge_status": row["charge_status"],
                "record_hash": str(row["record_hash"])[:12],
            }
            for row in handover_rows
        ]
        ledger_integrity_verified = verify_ledger_integrity(conn)
        handover_integrity_verified = verify_handover_integrity(conn)

    return render_template(
        "admin_view.html",
        counts=counts,
        doctors=doctors,
        patients=patients,
        family_links=family_links,
        reports=reports,
        audit_logs=audit_logs,
        handovers=handovers,
        ledger_integrity_verified=ledger_integrity_verified,
        handover_integrity_verified=handover_integrity_verified,
    )





if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)

