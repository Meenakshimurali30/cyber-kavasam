"""
file_scanner.py: Extract text and inspect threats from uploaded files
(PDF, PNG/JPG/JPEG screenshots via OCR, ZIP, RAR, TXT, EML).
"""

import os
import re
import io
import shutil
import zipfile
import tempfile
import subprocess
from email import policy
from email.parser import BytesParser

from PIL import Image
import pytesseract
from pypdf import PdfReader

from app.engine import check_message, FAMILY_ADVICE, GENERIC_ADVICE, MODEL_VERSION

ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".zip", ".rar", ".txt", ".eml"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
TEXT_EXTENSIONS = {".txt", ".eml", ".csv", ".log", ".html", ".htm"}
DANGEROUS_EXTENSIONS = {
    ".apk", ".exe", ".bat", ".cmd", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".scr", ".msi", ".ps1", ".hta", ".jar", ".lnk",
    ".reg", ".dll", ".pif", ".com"
}

MAX_FILE_BYTES = 10 * 1024 * 1024        # 10 MB upload cap
MAX_ARCHIVE_FILES = 50                    # Max files inspected per archive
MAX_ARCHIVE_UNCOMPRESSED = 20 * 1024 * 1024  # 20 MB cap
MAX_EXTRACTED_CHARS = 4000


def _configure_tesseract():
    """Ensure pytesseract finds tesseract.exe on Windows if not on PATH."""
    if shutil.which("tesseract"):
        return
    win_default = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(win_default):
        pytesseract.pytesseract.tesseract_cmd = win_default


def _strip_html(html_text: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_text_from_pdf(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    chunks = []
    for page in reader.pages[:20]:
        txt = page.extract_text() or ""
        if txt.strip():
            chunks.append(txt.strip())
    return "\n".join(chunks).strip()


def extract_text_from_image(data: bytes) -> str:
    _configure_tesseract()
    img = Image.open(io.BytesIO(data))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    try:
        langs = set(pytesseract.get_languages(config=""))
        use_langs = "+".join([l for l in ("eng", "tam", "hin") if l in langs]) or "eng"
    except Exception:
        use_langs = "eng"
    return pytesseract.image_to_string(img, lang=use_langs).strip()


def extract_text_from_eml(data: bytes) -> str:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    parts = []
    for hdr in ("From", "Reply-To", "Subject"):
        val = msg.get(hdr)
        if val:
            parts.append(f"{hdr}: {val}")

    body_text = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition", ""))
            if "attachment" in disp.lower():
                continue
            if ctype == "text/plain":
                try:
                    body_text += part.get_content() + "\n"
                except Exception:
                    pass
            elif ctype == "text/html" and not body_text.strip():
                try:
                    body_text += _strip_html(part.get_content()) + "\n"
                except Exception:
                    pass
    else:
        try:
            content = msg.get_content()
            if msg.get_content_type() == "text/html":
                body_text = _strip_html(content)
            else:
                body_text = str(content)
        except Exception:
            body_text = data.decode("utf-8", errors="replace")

    if body_text.strip():
        parts.append(body_text.strip())
    return "\n".join(parts).strip()


def _is_dangerous_filename(name: str) -> bool:
    lower = name.lower().strip()
    _, ext = os.path.splitext(lower)
    if ext in DANGEROUS_EXTENSIONS:
        return True
    # Double extension check (e.g. invoice.pdf.exe)
    parts = os.path.basename(lower).split(".")
    if len(parts) >= 3 and ("." + parts[-1]) in DANGEROUS_EXTENSIONS:
        return True
    return False


def _extract_from_leaf_bytes(data: bytes, filename: str) -> str:
    _, ext = os.path.splitext(filename.lower())
    if ext == ".pdf":
        return extract_text_from_pdf(data)
    if ext in IMAGE_EXTENSIONS:
        return extract_text_from_image(data)
    if ext == ".eml":
        return extract_text_from_eml(data)
    if ext in {".html", ".htm"}:
        return _strip_html(data.decode("utf-8", errors="replace"))
    if ext in TEXT_EXTENSIONS:
        return data.decode("utf-8", errors="replace").strip()
    return ""


def _inspect_zip(data: bytes) -> tuple[str, list[str], list[str]]:
    """Return (extracted_text, dangerous_files, inspected_files)."""
    texts = []
    dangerous = []
    inspected = []
    total_bytes = 0

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        for info in zf.infolist()[:MAX_ARCHIVE_FILES]:
            if info.is_dir():
                continue
            name = info.filename
            # Guard against path traversal
            if os.path.isabs(name) or ".." in name.replace("\\", "/").split("/"):
                dangerous.append(f"{name} (suspicious path traversal)")
                continue

            inspected.append(name)
            if _is_dangerous_filename(name):
                dangerous.append(name)
                continue

            if total_bytes + info.file_size > MAX_ARCHIVE_UNCOMPRESSED:
                continue
            total_bytes += info.file_size

            _, ext = os.path.splitext(name.lower())
            if ext in {".pdf", ".eml", ".txt", ".html", ".htm"} | IMAGE_EXTENSIONS:
                try:
                    raw = zf.read(info)
                    txt = _extract_from_leaf_bytes(raw, name)
                    if txt:
                        texts.append(f"[{os.path.basename(name)}]\n{txt}")
                except Exception:
                    pass

    return "\n\n".join(texts).strip(), dangerous, inspected


def _inspect_rar(data: bytes) -> tuple[str, list[str], list[str]]:
    """Inspect RAR archive using system bsdtar (Windows built-in) or rarfile fallback."""
    texts = []
    dangerous = []
    inspected = []

    with tempfile.TemporaryDirectory() as tmpdir:
        rar_path = os.path.join(tmpdir, "upload.rar")
        extract_dir = os.path.join(tmpdir, "out")
        os.makedirs(extract_dir, exist_ok=True)
        with open(rar_path, "wb") as f:
            f.write(data)

        tar_bin = shutil.which("bsdtar") or shutil.which("tar")
        if tar_bin:
            list_res = subprocess.run(
                [tar_bin, "-tf", rar_path],
                capture_output=True, text=True, timeout=15
            )
            if list_res.returncode != 0:
                raise ValueError(f"Could not read RAR archive: {list_res.stderr.strip()}")

            entries = [line.strip() for line in list_res.stdout.splitlines() if line.strip()][:MAX_ARCHIVE_FILES]
            for name in entries:
                if name.endswith(("/", "\\")):
                    continue
                if os.path.isabs(name) or ".." in name.replace("\\", "/").split("/"):
                    dangerous.append(f"{name} (suspicious path traversal)")
                    continue
                inspected.append(name)
                if _is_dangerous_filename(name):
                    dangerous.append(name)

            subprocess.run(
                [tar_bin, "-xf", rar_path, "-C", extract_dir],
                capture_output=True, text=True, timeout=20
            )
            total_bytes = 0
            for root, _, files in os.walk(extract_dir):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    fsize = os.path.getsize(fpath)
                    if total_bytes + fsize > MAX_ARCHIVE_UNCOMPRESSED:
                        continue
                    total_bytes += fsize
                    _, ext = os.path.splitext(fname.lower())
                    if ext in {".pdf", ".eml", ".txt", ".html", ".htm"} | IMAGE_EXTENSIONS:
                        try:
                            with open(fpath, "rb") as fh:
                                txt = _extract_from_leaf_bytes(fh.read(), fname)
                            if txt:
                                texts.append(f"[{fname}]\n{txt}")
                        except Exception:
                            pass
        else:
            import rarfile
            with rarfile.RarFile(io.BytesIO(data)) as rf:
                for info in rf.infolist()[:MAX_ARCHIVE_FILES]:
                    if info.is_dir():
                        continue
                    inspected.append(info.filename)
                    if _is_dangerous_filename(info.filename):
                        dangerous.append(info.filename)

    return "\n\n".join(texts).strip(), dangerous, inspected


def scan_uploaded_file(file_bytes: bytes, filename: str) -> dict:
    """
    Extract text and archive metadata from an uploaded file and run Cyber Kavasam analysis.
    """
    _, ext = os.path.splitext(filename.lower())
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext or 'unknown'}'. "
            "Supported: PDF, PNG, JPG, JPEG, ZIP, RAR, TXT, EML."
        )

    if len(file_bytes) > MAX_FILE_BYTES:
        raise ValueError("File exceeds maximum allowed size of 10 MB.")

    extracted_text = ""
    dangerous_files = []
    inspected_files = []

    if ext == ".zip":
        extracted_text, dangerous_files, inspected_files = _inspect_zip(file_bytes)
    elif ext == ".rar":
        extracted_text, dangerous_files, inspected_files = _inspect_rar(file_bytes)
    else:
        extracted_text = _extract_from_leaf_bytes(file_bytes, filename)

    text_for_check = extracted_text[:MAX_EXTRACTED_CHARS].strip()

    if text_for_check:
        result = check_message(text_for_check)
    else:
        result = {
            "verdict": "Safe",
            "label": {"en": "Safe", "ta": "பாதுகாப்பானது"},
            "risk": 0,
            "confidence": 80,
            "rule_score": 0.0,
            "ml_score": 0.0,
            "final_score": 0.0,
            "reasons": [{
                "rule_id": "REASON_NO_TEXT_EXTRACTED",
                "en": "No readable text or scam patterns were found inside this file.",
                "ta": "இந்தக் கோப்பில் படிக்கக்கூடிய உரையோ மோசடி அறிகுறிகளோ கண்டறியப்படவில்லை.",
                "weight": 0.05
            }],
            "advice": list(GENERIC_ADVICE),
            "normalised_text": "",
            "highlight_spans": [],
            "detected_language": "en",
            "model_version": MODEL_VERSION
        }

    # Escalate if archive contains dangerous executables / APKs / scripts
    if dangerous_files:
        listed = ", ".join(dangerous_files[:5])
        danger_reason = {
            "rule_id": "RULE_ARCHIVE_DANGEROUS_FILE",
            "en": f"Archive contains potentially malicious executable/script file(s): {listed}",
            "ta": f"ஆபத்தான செயலி அல்லது ஸ்கிரிப்ட் கோப்புகள் ({listed}) இந்தக் கோப்புறையில் உள்ளன",
            "weight": 0.92
        }
        if result["verdict"] == "Safe":
            result["reasons"] = [danger_reason]
        else:
            result["reasons"] = [danger_reason] + result.get("reasons", [])[:4]

        result["rule_score"] = max(result.get("rule_score", 0.0), 0.92)
        result["final_score"] = max(result.get("final_score", 0.0), 0.90)
        result["risk"] = max(result.get("risk", 0), int(round(result["final_score"] * 100)))
        result["confidence"] = max(result.get("confidence", 85), 92)
        result["verdict"] = "Likely Scam"
        result["label"] = {"en": "Likely Scam", "ta": "மோசடி சாத்தியம்"}
        if "apk_malware" in FAMILY_ADVICE:
            result["advice"] = [FAMILY_ADVICE["apk_malware"]] + list(GENERIC_ADVICE)

    result["file_info"] = {
        "filename": os.path.basename(filename),
        "extension": ext,
        "extracted_chars": len(extracted_text),
        "extracted_preview": text_for_check[:1000],
        "inspected_files": inspected_files[:20],
        "dangerous_files": dangerous_files[:10],
    }
    return result
