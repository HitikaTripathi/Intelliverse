import os
import re
import json
import logging
import google.generativeai as genai
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

api_key = os.getenv("GEMINI_API_KEY")
if api_key:
    genai.configure(api_key=api_key)


# ── Regex fallbacks ────────────────────────────────────────────────────────────

def _regex_extract_email(text: str) -> str:
    """Extract first email address found in text."""
    match = re.search(r'[\w.\-+]+@[\w.\-]+\.[a-zA-Z]{2,}', text)
    return match.group(0).strip() if match else ""

def _regex_extract_phone(text: str) -> str:
    """Extract first phone number found in text."""
    match = re.search(
        r'(\+?\d[\d\s\-().]{7,}\d)',
        text
    )
    return match.group(0).strip() if match else ""

def _regex_extract_name(text: str) -> str:
    """
    Heuristic: the candidate's name is usually in the first 5 non-empty lines
    as a short (1-4 word) line that is NOT an email/phone/URL/address.
    """
    skip_patterns = re.compile(
        r'(@|http|www|linkedin|github|curriculum|resume|vitae|cv\b|'
        r'\d{6,}|\+\d|address|email|phone|mobile|tel:)',
        re.IGNORECASE
    )
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for line in lines[:15]:
        words = line.split()
        if 1 < len(words) <= 5 and not skip_patterns.search(line):
            # Looks like a proper name (each word title-cased or all caps)
            if all(w[0].isupper() for w in words if w.isalpha()):
                return line
    return ""

def _ensure_fields(result: dict, resume_text: str) -> dict:
    """
    If AI returned empty/Unknown name or email, try regex fallback.
    """
    if not result.get("email"):
        result["email"] = _regex_extract_email(resume_text)
        if result["email"]:
            logger.info(f"[Fallback] Email extracted via regex: {result['email']}")

    if not result.get("phone"):
        result["phone"] = _regex_extract_phone(resume_text)

    name = result.get("name", "").strip()
    if not name or name.lower() in ("unknown", "n/a", ""):
        fallback_name = _regex_extract_name(resume_text)
        if fallback_name:
            result["name"] = fallback_name
            logger.info(f"[Fallback] Name extracted via heuristic: {fallback_name}")

    return result


# ── Model selection ────────────────────────────────────────────────────────────

def _get_model():
    preferred = [
        "models/gemini-1.5-flash",
        "models/gemini-1.5-pro",
        "models/gemini-pro",
    ]
    try:
        available = [m.name for m in genai.list_models()
                     if 'generateContent' in m.supported_generation_methods]
        for p in preferred:
            if p in available:
                return p
        return available[0] if available else None
    except Exception as e:
        logger.error(f"Model listing failed: {e}")
        return "models/gemini-1.5-flash"


# ── Main analyzer ──────────────────────────────────────────────────────────────

def analyze_resume_with_jd(resume_text: str, job_description: str = None, job_title: str = "") -> dict:
    """
    Analyze a resume against a job description using Gemini AI.
    Returns structured JSON with candidate info, score, and skill analysis.
    """
    if not api_key:
        logger.warning("No Gemini API key — returning mock data.")
        return _mock_analysis(resume_text)

    model_name = _get_model()
    if not model_name:
        return {"error": "No AI models available."}

    prompt = f"""
You are an expert resume parser and AI recruiter. Your FIRST priority is to accurately extract contact information from the resume.

CRITICAL EXTRACTION RULES:
- "name": Look at the very top of the resume. It is almost always the largest/first text — usually the first 1-4 word line. Do NOT return "Unknown".
- "email": Scan the ENTIRE resume for any text matching pattern user@domain.com. It is always present near the top. Do NOT return empty string if you see an email anywhere.
- "phone": Look for any number sequence that looks like a phone number (with country code, dashes, spaces). 

{'Compare the resume against the Job Description to compute a match score.' if job_description else 'Score the resume on overall quality (0-100).'}

Return ONLY a raw JSON object — no markdown fences, no explanation, no extra text before or after:
{{
    "name": "<full name from top of resume — never Unknown if text exists>",
    "email": "<email found in resume — search carefully, never leave empty if present>",
    "phone": "<phone number or empty string>",
    "experience_years": "<e.g. 3 years or Fresher>",
    "current_role": "<current or most recent job title>",
    "skills": ["<skill1>", "<skill2>"],
    "education": "<highest degree and institution>",
    "score": <integer 0-100>,
    "reasoning": "<2-3 sentences explaining the score>",
    "matching_skills": ["<skills in both resume and JD>"],
    "missing_skills": ["<skills in JD but NOT in resume>"],
    "verdict": "<Interview | Shortlist | Reject>",
    "strengths": ["<strength1>", "<strength2>"],
    "red_flags": ["<concern1>"]
}}

{'JOB TITLE: ' + job_title if job_title else ''}
{'JOB DESCRIPTION:\\n' + job_description[:4000] if job_description else ''}

RESUME TEXT (parse this carefully):
---
{resume_text[:8000]}
---
"""

    try:
        model = genai.GenerativeModel(model_name)
        response = model.generate_content(prompt)
        raw = response.text.strip()

        # Strip markdown fences if present
        clean = re.sub(r'```(?:json)?\s*|\s*```', '', raw, flags=re.MULTILINE).strip()

        # Sometimes the model adds text before the JSON — find the first '{'
        brace_start = clean.find('{')
        brace_end = clean.rfind('}')
        if brace_start != -1 and brace_end != -1:
            clean = clean[brace_start:brace_end + 1]

        result = json.loads(clean)

        # Always apply regex fallback to catch anything the AI missed
        result = _ensure_fields(result, resume_text)

        logger.info(f"Analyzed: name={result.get('name')}, email={result.get('email')}, score={result.get('score')}")
        return result

    except json.JSONDecodeError as e:
        logger.error(f"JSON parse error: {e}\nRaw response: {raw[:600]}")
        # Return regex-extracted fields so at least name/email work
        fallback = {
            "error": "AI response parsing failed.",
            "score": 0,
            "name": _regex_extract_name(resume_text) or "Unknown",
            "email": _regex_extract_email(resume_text),
            "phone": _regex_extract_phone(resume_text),
            "matching_skills": [], "missing_skills": [],
            "reasoning": "", "verdict": "Reject"
        }
        return fallback
    except Exception as e:
        logger.error(f"AI analysis failed: {e}")
        return {
            "error": str(e), "score": 0,
            "name": _regex_extract_name(resume_text) or "Unknown",
            "email": _regex_extract_email(resume_text),
            "phone": _regex_extract_phone(resume_text),
            "matching_skills": [], "missing_skills": [],
            "reasoning": "", "verdict": "Reject"
        }

def _mock_analysis(resume_text: str) -> dict:
    """Fallback mock when no API key is set (for local dev/demo)."""
    import random
    score = random.randint(45, 95)
    return {
        "name": "Demo Candidate",
        "email": "demo@example.com",
        "phone": "+91-9876543210",
        "experience_years": "3 years",
        "current_role": "Software Engineer",
        "skills": ["Python", "Flask", "SQL", "REST APIs"],
        "education": "B.Tech Computer Science",
        "score": score,
        "reasoning": f"Candidate scored {score}/100 based on skills and experience alignment.",
        "matching_skills": ["Python", "Flask"],
        "missing_skills": ["AWS", "Docker"],
        "verdict": "Interview" if score >= 80 else "Shortlist" if score >= 60 else "Reject",
        "strengths": ["Strong Python background", "Relevant project experience"],
        "red_flags": ["No cloud experience mentioned"]
    }
