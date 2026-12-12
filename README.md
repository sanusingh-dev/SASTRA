# SASTRA — MediAI Emergency Pass & Zero-Trust Health Vault

*AI-Powered Golden-Hour Paramedic Triage, Two-Tier QR Access & Biometric-Gated Clinical Vault*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-Web%20App-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Gemini](https://img.shields.io/badge/Google-Gemini%203.5%20Flash%20Lite-4285F4?logo=google&logoColor=white)](https://ai.google.dev/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Cloud%20Database-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Local%20Fallback-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/wal.html)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind%20CSS-CDN-06B6D4?logo=tailwindcss&logoColor=white)](https://tailwindcss.com/)
[![Werkzeug Security](https://img.shields.io/badge/Werkzeug-PBKDF2%20Security-2F855A)](https://werkzeug.palletsprojects.com/)
[![Live on Render](https://img.shields.io/badge/Live%20on%20Render-sastra--xrbc.onrender.com-46E3B7?logo=render&logoColor=white)](https://sastra-xrbc.onrender.com)

> **Built for the golden hour:** get the most important emergency facts in front of responders quickly, while keeping deeper clinical history behind patient and doctor access gates.

---

## 1. The “Golden Hour” Problem & Our Solution

### The problem

In an emergency, a patient may be unable to unlock a phone, explain a complex prescription, locate paper records, or communicate in a responder’s preferred language. At the same time, publishing a complete medical history to anyone who scans a QR code creates a serious privacy risk.

### The solution: three access layers

| Layer | Audience | What it provides |
|---|---|---|
| **Zero-Login Responder View** | Paramedics and emergency helpers | QR-linked blood group, allergy warning, AI triage summary, Hindi speech, call actions, and a Tier 2 PIN gate |
| **Private Patient Health Vault** | The patient | A `MEDI-XXXX` profile, PIN login, reports, PIN rotation, report deletion, and an access log |
| **Authenticated Doctor Portal** | Registered doctors | Doctor sign-in followed by a patient Health ID and patient PIN or the demo biometric flow |

This is a prototype access model, not a certified clinical identity or authorization system. See [Security, Privacy & Production Readiness](#security-privacy--production-readiness) before using real patient data.

---

## 2. Core Innovations & Enterprise Security Architecture

### Multimodal Gemini AI extraction

The application uses Google’s `gemini-3.5-flash-lite` model through the Google GenAI SDK:

- Prescription images and typed notes can be sent for structured JSON extraction of a name, blood group, allergies, medications, and conditions.
- Profile data can produce up to three urgent triage alerts, a Devanagari Hindi summary, and an SMS-length emergency message.
- The signed-in patient can generate a three-point report summary and observable camera checkpoints from their saved profile and latest report. The care studio starts with an Asthma + Lung UK inhaler tutorial, offers 10+ topics and custom searches, and links to YouTube results whenever there is no verified topic-matched embed.
- AI operations catch failures and provide local fallbacks; report explanations and care guides allow up to 20 seconds, while camera checks use an eight-second timeout.
- A browser-side Web Speech API reader speaks the Hindi summary with the `hi-IN` locale. Voice availability depends on the device and browser.
- AI-generated content is advisory and may be incorrect or incomplete. A clinician must verify clinical decisions.

### Two-tier access model

| Tier | Access | Data and controls |
|---|---|---|
| **Tier 1 — Emergency QR** | Public to anyone who has the QR URL; no login | Blood group, allergies, triage alerts, Hindi/English summary, emergency-call actions, and a location/SMS handoff simulation |
| **Tier 2 — Vault and clinical history** | Patient session, doctor session plus patient verification, or responder PIN | Medications, conditions, reports, and patient-specific management controls |

Credential hashes are generated with `werkzeug.security` using **PBKDF2-HMAC-SHA256** for newly created or changed PINs and passwords. Existing Werkzeug hash formats remain verifiable during upgrades. Patient report deletion checks that the report belongs to the Health ID in the current patient session.

The doctor demo account is seeded as `DOC-101` / `doc123`. Doctor registration creates additional `DOC-###` accounts. The animated biometric scanner is a **demo simulation**: it checks whether a platform authenticator is available but does not perform a WebAuthn challenge/response ceremony or server-side biometric verification.

### Privacy audit trail

The application records emergency QR page views, successful Tier 2 PIN unlocks, and successful doctor record access with a timestamp and accessor description. Doctor entries include the registered doctor name and hospital.

These are application-level audit rows—not cryptographically immutable records. Failed login and failed PIN attempts are not comprehensively logged, and a person with direct database or filesystem access can alter the SQLite file.

---

## 3. System Architecture & Data Flow Diagram

### Mermaid flowchart

```mermaid
graph TD
    Browser[Patient, Doctor, or Responder Browser]
    Home[Flask Role Portal]
    Patient[Patient Vault]
    Doctor[Authenticated Doctor Portal]
    Emergency[Public Emergency QR View]
    API[Medical Extraction API]
    Gemini[Google Gemini 3.5 Flash Lite]
    Speech[Browser Web Speech API hi-IN]
    Database[(PostgreSQL DATABASE_URL or local SQLite WAL)]
    Files[(Generated QR files and temporary extraction images)]

    Browser --> Home
    Home --> Patient
    Home --> Doctor
    Patient -->|Register, login, rotate PIN, manage reports| Database
    Patient -->|Base64 report image data URIs| Database
    Patient -->|Regenerate missing QR images| Files
    Patient -->|Prescription image or notes| API
    API --> Gemini
    Gemini -->|Structured fields and triage brief| API
    API --> Patient
    Patient -->|Create emergency QR URL| Emergency
    Emergency -->|Read Tier 1 profile| Database
    Emergency -->|QR scan and PIN-unlock audit rows| Database
    Emergency --> Speech
    Doctor -->|Doctor session + patient PIN or demo biometric flow| Database
    Doctor -->|Successful access audit row and report gallery| Database
```

### ASCII data flow and database schema

```text
                         +----------------------+
                         | Flask Role Portal    |
                         | /                    |
                         +----------+-----------+
                                    |
                +-------------------+-------------------+
                |                   |                   |
        +-------v--------+  +-------v--------+  +-------v--------+
        | Patient Vault  |  | Doctor Portal  |  | Emergency QR   |
        | /patient       |  | /doctor        |  | /emergency/... |
        +---+---------+--+  +-------+--------+  +---+---------+--+
            |         |             |               |         |
            |         +-- images ---+               |         +--> hi-IN speech,
            |                                       |              call/SMS handoff
            +----------------------+----------------+
                                   |
                       +-----------v-----------+
                       | DATABASE_URL set?     |
                       | PostgreSQL : SQLite   |
                       |             WAL       |
                       +-----------------------+

  patients
  ├─ health_id TEXT PRIMARY KEY
  ├─ full_name, pin_code (Werkzeug hash), blood_group
  ├─ allergies, medications, conditions
  ├─ contact_name, contact_phone
  └─ critical_alerts, hindi_summary, sos_sms

  medical_reports
  ├─ id SERIAL (PostgreSQL) / INTEGER AUTOINCREMENT (SQLite)
  ├─ health_id, report_title, image_path (Base64 data URI)
  └─ ai_summary, uploaded_at

  doctors
  ├─ doctor_id TEXT PRIMARY KEY (for example DOC-101)
  ├─ doctor_name, hospital_name, specialization, license_no
  ├─ phone, city
  └─ password_hash

  audit_logs
  ├─ id SERIAL (PostgreSQL) / INTEGER AUTOINCREMENT (SQLite)
  ├─ health_id, accessor_role
  └─ accessed_at

  family_links
  ├─ id SERIAL (PostgreSQL) / INTEGER AUTOINCREMENT (SQLite)
  ├─ owner_health_id, member_health_id, relationship
  └─ linked_at (unique owner/member pair)
```

The current schema uses application-level `health_id` relationships; it does not declare SQLite foreign-key constraints.

### Main routes

| Route | Methods | Purpose |
|---|---|---|
| `/` | GET | Role-selection landing page |
| `/patient` | GET, POST | Patient registration, login, and report upload |
| `/patient/link-family` | POST | Link a family vault after verifying the member's Health ID and PIN |
| `/patient/switch-family/<member_id>` | POST | Switch to a linked family vault and back to the primary account |
| `/patient/regenerate-pin` | POST | Rotate the active patient’s PIN |
| `/patient/delete-report/<report_id>` | POST | Delete an owned report image and database row |
| `/patient/logout` | GET, POST | End the patient vault session |
| `/doctor` | GET, POST | Doctor registration/login, logout, and verified patient lookup |
| `/emergency/<health_id>` | GET, POST | Public Tier 1 responder view and Tier 2 PIN unlock |
| `/api/extract` | POST | Extract structured medical fields from an image or notes |
| `/api/translate-reports` | POST | Patient-session-only plain-language analysis of up to six report images and doctor notes |
| `/api/camera-check` | POST | Patient-session-only visual technique guidance for a care-task snapshot |
| `/api/care-guide` | POST | Patient-session-only care summary and verified topic-matched medical video, using the latest saved report and profile |
| `/admin-view?key=...` | GET | Searchable admin database explorer protected by `ADMIN_KEY`; credential hashes are excluded |

The patient vault can explain multiple medical reports in English or Hindi, build an issue-specific care guide, and offer camera-based visual technique guidance. Camera frames are resized to at most 800 pixels on the longest side and AI uploads use temporary server-side files removed after analysis; results are not saved to the patient record. The care guide embeds selected topic-matched videos from Asthma + Lung UK, the American Heart Association, NHS Fife, and the NHS; other topics keep a safe default player and provide a YouTube search link. MediaPipe Pose is loaded from jsDelivr when tracking starts, with optical-motion-only fallback if unavailable. Estimated full movement cycles are counted for shoulder raises, knee extensions, and seated arm curls only when required landmarks and movement thresholds are visible; this is not clinical form assessment, and unsupported tasks do not receive rep counts. Camera checks run every four seconds while active. All AI and camera guidance is informational and is not a diagnosis. The responder view can prepare an emergency message containing the patient's name, blood group, critical allergies, and live location when the user grants GPS access. WhatsApp requires connectivity; the SMS link and `tel:108` action rely on the phone's native messaging/calling support.

---

## 4. Security, Privacy & Production Readiness

| Threat / data path | Current protection | Important boundary |
|---|---|---|
| Public QR disclosure | Tier 1 responder page; Tier 2 fields remain PIN-gated in the interface | The QR URL is public and the four-digit Health ID is not a secret. Do not store sensitive Tier 2 data in public fields. |
| Patient PIN or doctor password at rest | Werkzeug PBKDF2-HMAC-SHA256 for new/changed credentials; legacy hashes are supported | The database itself is not encrypted at rest. |
| Database or report loss on redeploy | PostgreSQL is selected when `DATABASE_URL` is set; local development falls back to SQLite. New report images are Base64 data URIs in `medical_reports`. | Use a managed PostgreSQL database with backups. Existing SQLite databases are not automatically copied into PostgreSQL. |
| PIN reuse after rotation | Patient can replace their PIN; the previous PIN hash is overwritten | Rotation does not invalidate already-active sessions. |
| Cross-patient report deletion | The route selects and deletes only where both report ID and session Health ID match | New report images are stored in the database; legacy static report paths remain supported. |
| Doctor record access | Doctor ID must be present in the Flask session; patient PIN is checked server-side | The animated biometric path is simulated and client-asserted, not production WebAuthn. |
| Family vault access | A member's PIN is verified before linking; vault switching checks the primary account's stored link and prevents duplicate/self links | A linked family session can manage the member vault; protect the authenticated device and revoke access operationally if needed. |
| Patient AI analysis uploads | Both new AI endpoints require a patient session; upload types/count are checked and temporary images are deleted after processing | Do not upload records unless you understand the AI provider's data processing terms; never use AI output as a diagnosis. |
| Emergency location sharing | Browser geolocation requires user permission; WhatsApp/SMS links are user-reviewed before sending | Location sharing depends on device permissions and service availability; no demo coordinates are substituted. |
| Audit manipulation | Access events are written to `audit_logs` by the application | Logs are not tamper-evident or immutable against direct database access. |
| Admin access | `ADMIN_KEY` environment variable, with a development fallback | The key is passed as a query parameter; URLs can appear in logs/history. Use a long secret and restrict access at the hosting layer. |
| Session signing | Flask session uses `FLASK_SECRET_KEY` | The source contains a development fallback. Always set a unique production secret. |
| AI output and data sharing | Gemini calls are optional; local fallback behavior allows limited offline use | Submitted clinical data is sent to Google’s API when configured. Obtain appropriate consent and review applicable data-handling terms. |
| Availability and abuse | 24 MiB request upload limit; extension allow-list for images | No comprehensive rate limiting, account lockout, CSRF framework, encrypted media storage, or immutable audit service is configured here. |

**Deployment status:** the hosted Render URL is a hackathon/demo deployment, not a production medical-record service. Configure a managed PostgreSQL database through `DATABASE_URL` for durable records; if it is unset, the app uses local `emergency.db` with WAL. New report images are stored in PostgreSQL/SQLite as Base64 data URIs, while generated QR PNGs are recreated on demand after filesystem loss. Configure backups, rate limits, CSRF protection, secure cookie settings, real WebAuthn verification, and applicable healthcare compliance controls before handling real patient data.

---

## 5. Tech Stack Matrix

| Technology | Role | Why it is used |
|---|---|---|
| **Python 3.11+** | Application runtime | Readable route and AI-integration code; use Python 3.11 or newer for local and hosted runs. |
| **Flask** | Web framework | Small route surface for the patient, doctor, responder, admin, and extraction flows. |
| **Gunicorn** | WSGI server | Production-style process runner for Render; avoids Flask’s built-in development server. |
| **Google GenAI SDK / Gemini 3.5 Flash Lite** | Vision and structured generation | Handles image-plus-text extraction, care guides, and the emergency triage brief; fallback data supports missing keys and model failures. |
| **PostgreSQL + psycopg2-binary** | Cloud relational storage | Uses `DATABASE_URL`, dictionary-style rows, and parameter translation for managed Render PostgreSQL. |
| **SQLite with WAL** | Local relational storage | Automatic zero-service fallback when `DATABASE_URL` is empty. |
| **Werkzeug Security** | Credential hashing | PBKDF2-HMAC-SHA256 hashes are produced for newly set PINs and passwords; verification uses `check_password_hash`. |
| **Tailwind CSS CDN** | Responsive UI styling | Utility-based layouts without a frontend build step; requires a network connection to load the CDN. |
| **QRCode + Pillow** | QR and image handling | Generates emergency QR PNGs and opens uploaded images for AI extraction. |
| **python-dotenv** | Local configuration | Loads local `.env` values for API keys and application secrets. |
| **Browser Web APIs** | Voice, geolocation, and SMS handoff | Web Speech API (`hi-IN`), browser geolocation, `tel:` links, and native `sms:` links keep emergency actions device-friendly. |

Dependencies are listed in [`requirements.txt`](./requirements.txt). The legacy [`dashboard.html`](./templates/dashboard.html) is retained in the repository but is not connected to a route in the current `app.py`.

---

## 6. Local Setup & Cloud Deployment Guide (Windows & Render)

### Local Windows setup

Open PowerShell in the cloned project directory:

```powershell
py -3.11 -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Create `.env` and generate strong local secrets:

```powershell
$flaskSecret = python -c "import secrets; print(secrets.token_hex(32))"
$adminSecret = python -c "import secrets; print(secrets.token_hex(32))"
@"
GEMINI_API_KEY=
FLASK_SECRET_KEY=$flaskSecret
ADMIN_KEY=$adminSecret
DATABASE_URL=
"@ | Set-Content -Encoding ascii .env
notepad .env
```

Paste a valid Google AI Studio API key after `GEMINI_API_KEY=` and save the file. Leave `DATABASE_URL` empty for the local SQLite database, or set it to a PostgreSQL connection URL. The API key is optional for local startup; AI features use fallback content when the key is missing or the model call fails. Keep `.env` private and never commit it.

Start the development server:

```powershell
python app.py
```

Open `http://127.0.0.1:5000`. To test the QR with a phone, keep the phone and computer on the same network, allow the server through the local firewall, and open the LAN address shown in the page header before scanning the QR. For local biometric-scanner demos, use localhost or HTTPS because browser authenticator APIs require a secure context.

### Render deployment

1. Push the repository to a Git provider and create a **Web Service** in Render using that repository.
2. Create a managed **PostgreSQL** database in Render and copy its internal connection URL. Configure it as `DATABASE_URL` on the web service.
3. Select Python and set the build command to:

   ```text
   pip install -r requirements.txt
   ```

4. Set the start command to:

   ```text
   gunicorn app:app
   ```

5. Add these environment variables in the Render dashboard:

   | Variable | Value |
   |---|---|
   | `GEMINI_API_KEY` | A valid key from Google AI Studio |
   | `FLASK_SECRET_KEY` | A unique random secret generated locally with `python -c "import secrets; print(secrets.token_hex(32))"` |
   | `ADMIN_KEY` | A separate long random secret |
   | `DATABASE_URL` | Internal connection URL for the managed Render PostgreSQL database |

6. Deploy and open the service URL. The public demo is [sastra-xrbc.onrender.com](https://sastra-xrbc.onrender.com).

The application selects PostgreSQL when `DATABASE_URL` is present and retains SQLite as its automatic local fallback. Patient records, audit rows, doctor accounts, and uploaded report image data URIs therefore survive Render filesystem replacement when PostgreSQL is configured. QR PNGs are regenerated when `/patient` or `/admin-view` finds them missing. Existing local SQLite data is not automatically imported into a newly configured PostgreSQL database; migrate it deliberately before switching an existing deployment. Do not expose the demo credentials on a real clinical deployment.

---

## 7. Live Hackathon Demo Walkthrough & Test Credentials

### Doctor demo account

| Field | Value |
|---|---|
| Doctor ID | `DOC-101` |
| Password | `doc123` |

The account is inserted when the database is initialized if `DOC-101` does not already exist. On an existing database, an existing account is preserved. These demo credentials are intentionally simple—replace the demo account and secret configuration before any non-demo use.

### Three-minute judge script

| Time | Demo action | What to show |
|---|---|---|
| **0:00–0:25** | Open the role portal and switch Dark/Light mode. | The theme selection persists when navigating between the pages. |
| **0:25–1:00** | Open Patient Vault, register a sample profile, set a PIN, and create its Health ID. | A `MEDI-XXXX` ID is generated; the vault shows its QR and patient-specific management controls. |
| **1:00–1:35** | Open the QR responder page on a phone or second browser. | Public blood group/allergy/triage summary, English/Hindi view, Hindi speech, emergency call link, and geolocation/SMS handoff. |
| **1:35–2:00** | Demonstrate Tier 2 lock, then enter the patient PIN. | Medication and condition details remain behind the PIN gate; the successful unlock is added to the audit table. |
| **2:00–2:35** | Return to the vault, rotate the PIN, and delete a sample uploaded report. | Old PIN no longer verifies, and the patient can remove their own report image and row. |
| **2:35–3:00** | Open Doctor Portal, sign in as `DOC-101` / `doc123`, enter the Health ID, and verify with the patient PIN (or demonstrate the simulated scanner). | The full clinical view opens and the audit row records doctor name, hospital, verification method, and time. |

AI extraction is optional during the demo. When enabled, upload a prescription image or enter notes and review all extracted values—the model and fallback summaries are not substitutes for clinical review.

---

## 8. Future Roadmap (v2.0)

- **ABDM integration:** connect verified Ayushman Bharat Digital Mission health identifiers and consent-based record exchange.
- **Hardware NFC wristbands:** add a durable, rapid emergency lookup option alongside printed QR passes.
- **End-to-end Fernet payload encryption:** encrypt sensitive emergency payloads and private report data, with managed key rotation and recovery.
- **Offline SMS gateway:** replace the browser handoff simulation with a consent-aware, audited SMS provider that works when data connectivity is unavailable.
- **Production authorization:** implement server-verified WebAuthn, patient session revocation, rate limiting, CSRF controls, and tamper-evident external audit storage.
- **Durable storage and operations:** use a managed database, private object storage, backups, retention policies, monitoring, and disaster-recovery tests.

---

## Repository Layout

```text
app.py                  Flask routes, SQLite schema, authentication, and uploads
ai_engine.py            Gemini extraction, triage generation, and fallbacks
requirements.txt        Python dependencies
templates/
  home.html             Role-selection page
  patient_vault.html    Patient registration, login, records, and audit view
  doctor.html           Doctor login/registration and clinical portal
  responder.html        Public emergency QR and Tier 2 PIN view
  dashboard.html        Legacy template; no current route renders it
static/
  theme.css             Shared persisted dark/light theme styling
  theme.js              Theme and password/PIN visibility controls
  qrcodes/              Regenerable emergency QR images
  reports/              Legacy report files retained for compatibility
  uploads/              Prescription extraction uploads
emergency.db            Local SQLite fallback, created at application startup
```

## License and Clinical Disclaimer

This repository is a hackathon/demo prototype. It is not a medical device, emergency dispatch service, or substitute for professional medical judgment. Validate all AI-generated content, follow local privacy and healthcare regulations, and obtain informed consent before processing real health information.
