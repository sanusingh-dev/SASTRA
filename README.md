# MediAI Emergency Pass

**100% AI-Powered Emergency Medical Profile & Zero-Login Crisis Triage System**

![Python](https://img.shields.io/badge/Python-3.14%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1.3-000000?style=for-the-badge&logo=flask&logoColor=white)
![Google GenAI](https://img.shields.io/badge/Google%20GenAI-Gemini%204%20Hydrogen-4285F4?style=for-the-badge&logo=google&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-Emergency%20DB-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind%20CSS-CDN-06B6D4?style=for-the-badge&logo=tailwindcss&logoColor=white)

---

## 1. The Problem & Solution

### The "Golden Hour" Bottleneck
In road accidents, cardiac events, or sudden medical crises, the first **60 minutes (the Golden Hour)** determine survival—yet first responders routinely hit four critical walls:

- **Locked Phones & Zero Access:** Paramedics cannot unlock a victim's smartphone to check blood group, allergies, or emergency contacts.
- **Dense Medical Jargon:** Unstructured handwritten prescriptions and discharge summaries take precious minutes to interpret under pressure.
- **Privacy vs. Speed Trade-off:** Patients hesitate to put full chronic histories and active prescriptions in plain sight on a public card or lock screen.
- **Language Barriers:** In India and multilingual regions, bystanders and local ambulance staff often struggle with English clinical terminology.

### Our Solution: Two-Tier QR + Gemini AI Triage
**MediAI Emergency Pass** turns any prescription photo or raw clinical note into a **zero-login, scannable Emergency QR Pass** in seconds:

- **Tier 1 (Instant Public Triage — Zero Login):** Scanning the QR immediately loads a high-contrast Red/Black/White mobile responder screen with Blood Group, Critical Allergies, up to 3 AI-distilled Red-Flag Paramedic Alerts, a spoken **Hindi (`hi-IN`) audio summary**, one-tap ICE calling, and a GPS-attached SOS SMS dispatch.
- **Tier 2 (Doctor PIN-Protected History):** Sensitive active medications and chronic conditions remain locked behind a configurable Doctor PIN (`pin_code`) until an attending clinician unlocks them.

---

## 2. Key AI & Security Features

| Feature | Implementation Details |
| :--- | :--- |
| **AI Prescription & Medical Note Extractor** | `extract_medical_data()` in `ai_engine.py` uses `google-genai` (`gemini-4-hydrogen` with automatic transient-load fallback to `gemini-3.5-flash-lite`, superseding legacy `gemini-2.5-flash`) + Pillow (`PIL.Image` + EXIF normalization) to convert prescription photos or raw notes into strict JSON (`full_name`, `blood_group`, `allergies`, `medications`, `conditions`) via `/api/extract`. |
| **AI Paramedic Red-Flag Triage Generator** | `generate_responder_brief()` synthesizes up to **3 high-priority `critical_alerts`** (e.g., bleeding risks from anticoagulants, anaphylaxis warnings, insulin/hypoglycemia risks) using strict JSON Schema structured outputs. |
| **Hindi Responder Summary & Voice Reader** | Generates a clear Devanagari `hindi_summary` of blood group, allergies, and critical warnings, paired with a **Web Speech API (`hi-IN`) "Speak Aloud"** button on `responder.html` for hands-free emergency playback. |
| **Two-Tier Privacy Architecture** | `GET /emergency/<profile_uuid>` exposes only life-critical **Tier 1** data without login. Submitting the **Doctor PIN** via `POST /emergency/<profile_uuid>` unlocks **Tier 2** (`medications` and `conditions`). |
| **Live QR Scan Audit Log & Family SOS Alert** | Every `GET` scan of `/emergency/<profile_uuid>` logs timestamp, client IP, and device `User-Agent` into SQLite `scan_logs` (visible on `dashboard.html`). Responders can also trigger a **Simulated GPS SOS SMS** (`<= 160`-char AI template + browser Geolocation link). |

---

## 3. System Architecture & Tech Stack

### Architecture Diagram

```text
+-----------------------------------------------------------------------------+
|                    1. PASS STUDIO (templates/dashboard.html)                |
|  [Prescription Photo / Notes] --AJAX POST /api/extract--> Auto-Fill Form    |
|  [Submit Profile Form]        --POST /------------------> Create Pass & QR  |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|                        2. FLASK BACKEND (app.py)                            |
|  * get_local_ip() via socket -> http://<LAN_IP>:5000/emergency/<uuid>       |
|  * qrcode[pil] -> saves high-contrast PNG to static/qrcodes/<uuid>.png      |
|  * SQLite (emergency.db) -> tables: profiles, scan_logs                     |
+--------------------+---------------------------------+----------------------+
                     |                                 |
                     v                                 v
+-----------------------------------+   +-------------------------------------+
|   3. AI ENGINE (ai_engine.py)     |   | 4. RESPONDER VIEW (responder.html)  |
| * google-genai Interactions API   |   | * Zero-login Tier 1 Red/Black/White |
| * gemini-4-hydrogen (fallback:    |   | * Hindi Summary + SpeechSynthesis   |
|   gemini-3.5-flash-lite)          |   | * One-Tap Call + GPS SOS SMS        |
| * Strict JSON Schema Outputs      |   | * Doctor PIN POST -> Tier 2 Unlock  |
+-----------------------------------+   +-------------------------------------+
```

### Tech Stack

| Layer | Technology | Role in Application |
| :--- | :--- | :--- |
| **Backend Web Framework** | Python `Flask` (`3.1.3`) | Routes (`/`, `/api/extract`, `/emergency/<profile_uuid>`), file uploads, PIN validation, and template rendering |
| **AI & Vision Engine** | `google-genai` SDK (`gemini-4-hydrogen` + `gemini-3.5-flash-lite` fallback; supersedes `gemini-2.5-flash`) | Multimodal prescription image + clinical text extraction and structured JSON triage brief generation |
| **Image Processing** | `Pillow` (`PIL.Image`, `ImageOps`) | EXIF orientation correction, RGB conversion, and payload resizing before base64 encoding |
| **Database** | `SQLite` (`emergency.db`) | Auto-initialized `profiles` and `scan_logs` tables for zero-setup persistence |
| **QR Code Engine** | `qrcode[pil]` | Generates scannable QR PNG passes embedding the host LAN IP URL |
| **Frontend UI** | `Tailwind CSS` (CDN) + Vanilla JS | Responsive dark studio dashboard and high-contrast outdoor-readable mobile responder UI |
| **Browser APIs** | Web Speech API (`hi-IN`) & Geolocation API | Spoken Hindi triage playback and GPS-tagged SOS SMS simulation |

---

## 4. Quick Setup & Run Instructions (Windows)

### 1. Create and Activate Virtual Environment
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

### 2. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 3. Configure `.env`
Ensure a `.env` file exists in the project root with your Gemini API key:
```env
GEMINI_API_KEY=your_api_key_here
```

### 4. Start the Application
```powershell
python app.py
```
The server starts on `0.0.0.0:5000` (`debug=True`) and initializes `emergency.db` automatically.

- **Local Dashboard:** `http://127.0.0.1:5000`
- **Live Smartphone QR Testing over Wi-Fi / Hotspot:**
  1. Connect your laptop and smartphone to the **same Wi-Fi network or mobile hotspot**.
  2. Check the **"Live Phone QR Host"** badge in the dashboard header (e.g., `http://<local_ip>:5000`).
  3. Scan any generated QR pass card using your phone's camera — it opens `http://<local_ip>:5000/emergency/<uuid>` directly on your phone (ensure Windows Firewall allows inbound TCP port `5000` if prompted).

---

## 5. Project Folder Structure

```text
emergency-medical-profile/
├── ai_engine.py              # Gemini AI extraction & responder brief generator
├── app.py                    # Flask backend, SQLite init, QR generator & routes
├── emergency.db              # Auto-generated SQLite database (profiles + scan_logs)
├── requirements.txt          # Python dependencies
├── .env                      # Environment config (GEMINI_API_KEY)
├── .gitignore                # Ignores venv/, .env, __pycache__/, *.db
├── README.md                 # Project documentation
├── static/
│   ├── qrcodes/              # Generated <uuid>.png Emergency QR Pass images
│   └── uploads/              # Uploaded prescription images for AI OCR
└── templates/
    ├── dashboard.html        # AI Auto-Fill, pass creation, QR cards & scan audit log
    └── responder.html        # High-contrast Red/Black/White zero-login responder UI
```

---

## 6. Hackathon Demo Flow (4-Step Judge Walkthrough)

1. **AI Prescription Extraction (`/`):**
   Open `http://127.0.0.1:5000`. In **1. Extract From Prescription**, upload a prescription photo or paste clinical notes (e.g., *"Aarav Sharma, Blood Group O+, severe Penicillin allergy, on Warfarin 5mg daily & Metformin 500mg, AFib & Type 2 Diabetes"*), then click **Auto-Fill Profile with Gemini AI**. Watch Gemini populate the form fields in real time via `/api/extract`.
2. **Generate Pass & AI Triage Brief (`/`):**
   Add an Emergency Contact Name, Phone, and Doctor Tier-2 PIN (default `1234`), then click **Generate AI Emergency Medical QR Pass**. Gemini generates up to 3 red-flag alerts, a Devanagari Hindi summary, and a 160-character SOS SMS template, while `app.py` saves a phone-scannable QR PNG.
3. **Zero-Login Responder Scan (`/emergency/<uuid>`):**
   Scan the QR card with a smartphone on the same Wi-Fi (or click **Open Responder View**). Point out the instant **Tier 1** view: large Blood Group badge, Critical Allergies, AI Paramedic Alerts, **Speak Aloud in Hindi** audio playback, one-tap Call ICE, and **Send SOS SMS** with live/simulated GPS coordinates.
4. **Tier 2 PIN Unlock & Live Audit Trail:**
   Enter the Doctor PIN (`1234`) in **Tier 2 Medical Records** and click **Unlock Records** to reveal protected medications and chronic conditions. Return to the dashboard and click **Refresh Logs** to show the timestamped IP and device entry captured in the **Live QR Scan Audit Log**.
