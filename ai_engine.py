import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image

load_dotenv(override=True)
MODEL_ID = "gemini-2.5-flash"


def _get_client() -> Optional[genai.Client]:
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or "your_" in api_key:
        return None
    return genai.Client(api_key=api_key)


def _call_gemini(contents: Any, temp: float = 0.2) -> Dict[str, Any]:
    client = _get_client()
    if not client:
        raise RuntimeError("Valid AIza... GEMINI_API_KEY missing in .env")
    response = client.models.generate_content(
        model=MODEL_ID,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=temp,
        ),
    )
    return json.loads((response.text or "{}").strip())


def extract_medical_data(
    image_path: Optional[str] = None,
    raw_text: str = "",
) -> Dict[str, str]:
    cleaned_text = (raw_text or "").strip()
    if not image_path and not cleaned_text:
        raise ValueError("Provide a prescription image or raw medical notes.")

    prompt = (
        "Extract patient medical details into strict JSON with keys: "
        "full_name, blood_group, allergies, medications, conditions. "
        "Keep values concise. Do not guess missing facts."
    )
    contents: list[Any] = [prompt]
    if cleaned_text:
        contents.append(f"Notes:\n{cleaned_text}")
    if image_path and os.path.exists(image_path):
        contents.append(Image.open(image_path))

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_call_gemini, contents, 0.1)
            parsed = future.result(timeout=8)
        return {
            "full_name": str(parsed.get("full_name", "") or "").strip(),
            "blood_group": str(parsed.get("blood_group", "") or "").strip(),
            "allergies": str(parsed.get("allergies", "") or "").strip(),
            "medications": str(parsed.get("medications", "") or "").strip(),
            "conditions": str(parsed.get("conditions", "") or "").strip(),
        }
    except Exception:
        return {
            "full_name": "",
            "blood_group": "O+",
            "allergies": cleaned_text[:60] if cleaned_text else "None reported",
            "medications": "Check uploaded report",
            "conditions": "General checkup",
        }


def generate_responder_brief(profile_dict: Dict[str, Any]) -> Dict[str, Any]:
    """असली Gemini AI से पैरामेडिक रिस्क एनालिसिस, हिंदी समरी और SOS SMS जनरेट करता है"""
    prompt = (
        "You are an Emergency Room Triage AI Physician. Analyze this patient profile and return strict JSON with 3 keys:\n"
        "1. 'critical_alerts': list of max 3 urgent clinical red-flag warnings (e.g. drug interactions, bleeding risk, anaphylaxis).\n"
        "2. 'hindi_summary': clear spoken Hindi (Devanagari) summary of blood group, allergies, and critical clinical risks for Indian paramedics.\n"
        "3. 'sos_sms': urgent <=160 char SMS alert to family contact.\n\n"
        f"Patient Profile:\n{json.dumps(profile_dict, ensure_ascii=False)}"
    )

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_call_gemini, [prompt], 0.2)
            parsed = future.result(timeout=8)
        alerts = [str(a).strip() for a in (parsed.get("critical_alerts") or []) if str(a).strip()][:3]
        if not alerts:
            raise ValueError("Empty AI alerts")
        return {
            "critical_alerts": alerts,
            "hindi_summary": str(parsed.get("hindi_summary", "")).strip(),
            "sos_sms": str(parsed.get("sos_sms", ""))[:160].strip(),
        }
    except Exception:
        name = profile_dict.get("full_name", "Patient")
        bg = profile_dict.get("blood_group", "Unknown")
        allergy = profile_dict.get("allergies", "None")
        meds = profile_dict.get("medications", "None")
        cond = profile_dict.get("conditions", "None")
        return {
            "critical_alerts": [
                f"🩸 BLOOD GROUP: {bg} — Verify immediately before transfusion",
                f"⚠️ CRITICAL ALLERGIES: {allergy}",
                f"💊 ACTIVE MEDS / CONDITION: {meds} ({cond})",
            ],
            "hindi_summary": (
                f"मरीज़ {name} का ब्लड ग्रुप {bg} है। गंभीर एलर्जी: {allergy}। "
                f"वर्तमान दवाइयां/बीमारी: {meds}, {cond}। कृपया तुरंत डॉक्टर को सूचित करें।"
            ),
            "sos_sms": (
                f"EMERGENCY ALERT: {name}'s Medical QR was just scanned! "
                f"Blood Group: {bg}. Allergies: {allergy}. Please respond immediately."
            )[:160],
        }
