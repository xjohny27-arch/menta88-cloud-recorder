import base64
import datetime
import glob
import json
import os
import queue
import re
import smtplib
import subprocess
import threading
import time
from email.message import EmailMessage
import pytz
import requests
from faster_whisper import WhisperModel

# --- CONFIGURATION ---
STREAM_URL = "https://netradio.live24.gr/menta88ath?1793984763"
SAVE_DIR = os.path.abspath("./recordings")
MAGIC_WORDS_FILE = os.path.abspath("./magic_words.txt")
CHUNK_DURATION = 60

ATHENS_TZ = pytz.timezone("Europe/Athens")
TARGET_HOURS = [8, 10, 12, 14, 16, 18, 20]

SHIFT_DURATION_MINUTES = 330  # 5.5 hours per shift job (GitHub max is 360m)
HANDOFF_BUFFER_MINUTES = 15   # hand off to next shift at least 15m before a window starts

# Common words and ad phrases that should never be identified as the magic word
STOPWORDS = {
    "ΚΑΘΕ", "ΜΕΡΑ", "ΣΤΙΣ", "ΣΤΟ", "ΚΑΙ", "ΓΙΑ", "ΠΟΥ", "ΣΕ", "ΝΑ", "ΜΕ", "ΑΠΟ",
    "ΤΗΣ", "ΤΟΥ", "ΤΩΝ", "ΤΟΥΣ", "ΤΙΣ", "ΜΙΑ", "ΕΝΑ", "ΕΝΑΝ", "ΕΙΝΑΙ", "ΗΤΑΝ",
    "ΟΧΙ", "ΝΑΙ", "ΕΔΩ", "ΕΚΕΙ", "ΤΩΡΑ", "ΜΕΤΑ", "ΠΡΙΝ", "ΜΕΣΑ", "ΕΞΩ", "ΖΩΝΤΑΝΟΣ",
    "ΖΩΝΤΑΝΟ", "ΖΩΝΤΑΝΗ", "ΟΛΑ", "ΟΛΟΙ", "ΟΛΕΣ", "ΠΩΣ", "ΠΟΙΟΣ", "ΠΟΙΑ", "ΠΟΙΟ",
    "MENTA88", "META88", "GR", "WWW", "HTTP", "HTTPS", "RADIO",
    "ΔΙΑΓΩΝΙΣΜΟΣ", "ΔΙΑΓΩΝΙΣΜΟ", "ΔΙΑΓΩΝΙΣΜΟΥ",
    # Known Whisper hallucinations on music / jingles
    "ΥΠΟΤΙΤΛΟΙ", "AUTHORWAVE", "ΜΟΥΣΙΚΗ", "ΕΥΧΑΡΙΣΤΩ", "ΤΕΛΟΣ",
}


def strip_accents(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")

# Matches only the contest phrase: "λέξη (που) (σε) ταξιδεύει ... είναι <ΛΕΞΗ>".
# (Generic "λέξη ... είναι" matched ads like "λέξη στο flip.gr είναι εδώ".)
MAGIC_PATTERN = re.compile(
    r"λέξη[\s,.]+(?:που\s+)?(?:σε\s+|σας\s+)?ταξ\w*(?:[\s,.]+\S+){0,6}?[\s,.]+είναι[\s:,.\-…]+"
    r"(?:η\s+|το\s+|τα\s+|ο\s+|οι\s+)?([α-ωάέήίόύώϊϋΐΰa-zA-Z0-9]+)",
    re.IGNORECASE,
)


_LOG_CAPTURE: list[str] | None = None


def log(msg: str) -> None:
    now_str = datetime.datetime.now(ATHENS_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now_str}] {msg}", flush=True)
    if _LOG_CAPTURE is not None:
        _LOG_CAPTURE.append(msg)


def notify(word: str, snippet: str, window_label: str, spoken_at: datetime.datetime,
           attachments: list[str] | None = None) -> str:
    """Sends the email and returns a one-line status summary (also stored in magic_words.txt)."""
    global _LOG_CAPTURE
    _LOG_CAPTURE = []
    try:
        send_email_notification(word, snippet, window_label, spoken_at, attachments=attachments)
    except Exception as exc:
        log(f"[!] Email crashed: {exc}")
    finally:
        lines, _LOG_CAPTURE = _LOG_CAPTURE, None
    sent = [l for l in lines if "Email notification sent" in l]
    if sent:
        return "OK - " + sent[-1].replace("[+] ", "")
    problems = [l for l in lines if l.startswith("[!]") or "skipping" in l or "NOT found" in l]
    return "FAILED - " + " | ".join(problems)[-400:] if problems else "FAILED - unknown"


def fmt(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def send_email_notification(word: str, snippet: str, window_label: str, spoken_at: datetime.datetime,
                            attachments: list[str] | None = None) -> None:
    """Sends an email alert via Resend or Gmail SMTP."""
    email_user = os.environ.get("NOTIFY_EMAIL", "").strip() or "x.johny27@gmail.com"
    email_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    log(f"[*] Email setup: RESEND_API_KEY {'found' if resend_key else 'NOT found'}, "
        f"GMAIL_APP_PASSWORD {'found' if email_pass else 'NOT found'}, script version 5.3.")
    if not email_pass and not resend_key:
        log("[*] Neither RESEND_API_KEY nor GMAIL_APP_PASSWORD is set; skipping email notification.")
        return

    msg = EmailMessage()
    msg["Subject"] = f"🎉 Menta 88 Magic Word ({window_label}): {word}"
    msg["From"] = email_user
    msg["To"] = email_user
    body_text = (
        f"Βρέθηκε η μαγική λέξη του Menta 88!\n\n"
        f"Ώρα παραθύρου: {window_label}\n"
        f"Ώρα ομιλίας (εκτίμηση): {fmt(spoken_at)}\n"
        f"Μαγική Λέξη: {word}\n"
        f"Ακριβές απόσπασμα: \"{snippet}\"\n\n"
        f"Καταχώρησέ τη στο: https://menta88.gr/\n"
    )
    msg.set_content(body_text)

    for path in attachments or []:
        try:
            with open(path, "rb") as fh:
                msg.add_attachment(fh.read(), maintype="audio", subtype="mpeg", filename=os.path.basename(path))
        except Exception as exc:
            log(f"[!] Could not attach {path}: {exc}")

    if resend_key:
        try:
            payload = {
                "from": "Menta 88 <onboarding@resend.dev>",
                "to": [email_user],
                "subject": msg["Subject"],
                "text": body_text,
                "attachments": [
                    {
                        "filename": os.path.basename(path),
                        "content": base64.b64encode(open(path, "rb").read()).decode(),
                    }
                    for path in (attachments or [])
                    if os.path.exists(path)
                ],
            }
            resp = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}"},
                json=payload,
                timeout=30,
            )
            if resp.status_code < 300:
                log(f"[+] Email notification sent to {email_user} via Resend!")
                return
            log(f"[!] Resend failed ({resp.status_code}): {resp.text[:300]}")
        except Exception as exc:
            log(f"[!] Resend request failed: {exc}")

    if not email_pass:
        log("[!] No Gmail password set to fall back on; email not sent.")
        return

    for mode, port in [("ssl", 465), ("starttls", 587)]:
        for attempt in (1, 2):
            try:
                if mode == "ssl":
                    smtp_conn = smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=20)
                else:
                    smtp_conn = smtplib.SMTP("smtp.gmail.com", port, timeout=20)
                with smtp_conn as smtp:
                    if mode == "starttls":
                        smtp.starttls()
                    smtp.login(email_user, email_pass)
                    smtp.send_message(msg)
                log(f"[+] Email notification sent to {email_user} (port {port}, {mode})!")
                return
            except Exception as exc:
                log(f"[!] Email attempt {attempt} via port {port} ({mode}) failed: {exc}")
    log("[!] All email attempts failed. Check GMAIL_APP_PASSWORD and the log lines above.")


def append_to_magic_words_file(word: str, snippet: str, chunk_name: str, spoken_at: datetime.datetime,
                               email_status: str = "") -> None:
    logged_at = datetime.datetime.now(ATHENS_TZ)
    entry = (
        f"\n[{fmt(spoken_at)}] ΛΕΞΗ: {word}\n"
        f"  - Ώρα ομιλίας (εκτίμηση): {fmt(spoken_at)}\n"
        f"  - Καταγράφηκε: {fmt(logged_at)}\n"
        f"  - Αρχείο: {chunk_name}\n"
        f"  - Απόσπασμα: \"{snippet.strip()}\"\n"
        f"  - Email: {email_status}\n"
    )
    with open(MAGIC_WORDS_FILE, "a", encoding="utf-8") as mf:
        mf.write(entry)


def commit_and_push_magic_words() -> None:
    """Commits and pushes magic_words.txt immediately after a window finds a word."""
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain", "magic_words.txt"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        if not status:
            return
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=False)
        subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"], check=False)
        subprocess.run(["git", "add", "magic_words.txt"], check=False)
        subprocess.run(["git", "commit", "-m", "Update magic words"], check=False)
        subprocess.run(["git", "pull", "--rebase"], check=False)
        subprocess.run(["git", "push"], check=False)
        log("[+] Pushed updated magic_words.txt to GitHub.")
    except Exception as exc:
        log(f"[!] Could not push magic_words.txt: {exc}")


def find_magic(pieces: list[tuple[datetime.datetime, str]]):
    """
    pieces: (absolute start time of a Whisper segment, lowercased stripped text), in order.
    Returns (word, snippet, spoken_at) or (None, None, None).
    """
    full = " ".join(text for _, text in pieces)
    for match in MAGIC_PATTERN.finditer(full):
        word = match.group(1).upper()
        if len(word) >= 3 and strip_accents(word) not in STOPWORDS:
            pos = match.start()
            cursor = 0
            spoken_at = pieces[-1][0]
            for start_time, text in pieces:
                end = cursor + len(text)
                if pos <= end:
                    spoken_at = start_time
                    break
                cursor = end + 1
            return word, match.group(0), spoken_at
    return None, None, None


def nearby_recordings(audio_path: str | None) -> list[str]:
    files = sorted(glob.glob(os.path.join(SAVE_DIR, "chunk_*.mp3")))
    if audio_path is None or audio_path not in files:
        return files
    i = files.index(audio_path)
    return files[max(0, i - 1): i + 2]


def clear_old_recordings() -> None:
    for f in glob.glob(os.path.join(SAVE_DIR, "chunk_*.mp3")):
        try:
            os.remove(f)
        except OSError:
            pass


def init_drive():
    raw = os.environ.get("GDRIVE_SA_JSON", "").strip()
    if not raw:
        log("[*] GDRIVE_SA_JSON not set; skipping Google Drive uploads.")
        return None
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        info = json.loads(raw)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        log(f"[+] Google Drive enabled (service account: {info.get('client_email', 'unknown')}).")
        return service
    except Exception as exc:
        log(f"[!] Google Drive init failed: {exc}")
        return None


def upload_to_drive(drive_service, file_path: str) -> None:
    folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        return
    try:
        from googleapiclient.http import MediaFileUpload
        fname = os.path.basename(file_path)
        media = MediaFileUpload(file_path, mimetype="audio/mpeg", resumable=False)
        drive_service.files().create(
            body={"name": fname, "parents": [folder_id]},
            media_body=media,
            fields="id",
        ).execute()
        log(f"[+] Uploaded to Google Drive: {fname}")
    except Exception as exc:
        log(f"[!] Drive upload failed for {file_path}: {exc}")


def record_chunk(url: str, output_file: str, duration: int = 60) -> bool:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://menta88.gr/",
    }
    try:
        with requests.get(url, headers=headers, stream=True, timeout=15) as r:
            r.raise_for_status()
            start_time = time.time()
            with open(output_file, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
                    if time.time() - start_time >= duration:
                        break
        return os.path.exists(output_file) and os.path.getsize(output_file) > 1000
    except Exception as exc:
        log(f"[!] Σφάλμα εγγραφής ({output_file}): {exc}")
        return False


def stream_window_chunks(
    url: str,
    end_time: datetime.datetime,
    chunk_duration: int,
    audio_queue: queue.Queue,
) -> None:
    """Keeps a single HTTP stream open across the whole window and rotates MP3 files without gaps."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://menta88.gr/",
    }
    while datetime.datetime.now(ATHENS_TZ) < end_time:
        try:
            with requests.get(url, headers=headers, stream=True, timeout=15) as r:
                r.raise_for_status()
                it = r.iter_content(chunk_size=8192)
                while datetime.datetime.now(ATHENS_TZ) < end_time:
                    chunk_start = datetime.datetime.now(ATHENS_TZ)
                    now_str = chunk_start.strftime("%Y%m%d_%H%M%S")
                    chunk_path = os.path.join(SAVE_DIR, f"chunk_{now_str}.mp3")
                    log(f"[*] Εγγραφή chunk ({chunk_duration}s)...")
                    start_ts = time.time()
                    with open(chunk_path, "wb") as f:
                        for data in it:
                            if data:
                                f.write(data)
                            if (time.time() - start_ts >= chunk_duration
                                    or datetime.datetime.now(ATHENS_TZ) >= end_time):
                                break
                    if os.path.exists(chunk_path) and os.path.getsize(chunk_path) > 1024:
                        audio_queue.put((chunk_path, chunk_start))
                    else:
                        break
        except Exception as exc:
            log(f"[!] Σφάλμα ροής/εγγραφής: {exc}")
            time.sleep(3)


def get_next_window(now: datetime.datetime) -> tuple[datetime.datetime, datetime.datetime, str]:
    for h in TARGET_HOURS:
        # Έναρξη 10 λεπτά πριν (π.χ. 17:50:00) και λήξη 10 λεπτά μετά (π.χ. 18:10:00)
        w_start = now.replace(hour=h, minute=0, second=0, microsecond=0) - datetime.timedelta(minutes=10)
        w_end = now.replace(hour=h, minute=10, second=0, microsecond=0)
        if now < w_end:
            return w_start, w_end, f"{now.strftime('%Y-%m-%d')} {h:02d}:00"

    tomorrow = now + datetime.timedelta(days=1)
    first_h = TARGET_HOURS[0]
    w_start = tomorrow.replace(hour=first_h, minute=0, second=0, microsecond=0) - datetime.timedelta(minutes=10)
    w_end = tomorrow.replace(hour=first_h, minute=10, second=0, microsecond=0)
    return w_start, w_end, f"{tomorrow.strftime('%Y-%m-%d')} {first_h:02d}:00"
def sleep_until(target: datetime.datetime, description: str) -> None:
    while True:
        now = datetime.datetime.now(ATHENS_TZ)
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            break
        if remaining > 600:
            log(f"[*] Αναμονή {int(remaining // 60)}m μέχρι {target.strftime('%H:%M:%S')} ώρα Ελλάδας ({description})...")
            time.sleep(min(600.0, remaining))
        else:
            log(f"[*] Αναμονή {int(remaining)}s μέχρι {target.strftime('%H:%M:%S')} ώρα Ελλάδας ({description})...")
            time.sleep(remaining)
            break


def record_single_window(model: WhisperModel, drive, end_time: datetime.datetime, window_label: str) -> None:
    clear_old_recordings()
    log(f"[+] Έναρξη εγγραφής για το παράθυρο {window_label} (λήξη: {end_time.strftime('%H:%M:%S')})...")

    audio_queue: queue.Queue = queue.Queue()
    all_pieces: list[tuple[datetime.datetime, str]] = []
    found_words: list[str] = []

    def handle_match(word: str, snippet: str, spoken_at: datetime.datetime, chunk_name: str, audio_path: str | None) -> None:
        log("=" * 60)
        log(f"🎉 ΒΡΕΘΗΚΕ! Η λέξη είναι: {word} (στο {chunk_name}, ~{fmt(spoken_at)}) 🎉")
        log("=" * 60)
        if word not in found_words:
            found_words.append(word)
            status = notify(word, snippet, window_label, spoken_at,
                            attachments=nearby_recordings(audio_path))
            append_to_magic_words_file(word, snippet, chunk_name, spoken_at, status)

    def worker() -> None:
        while True:
            item = audio_queue.get()
            if item is None:
                audio_queue.task_done()
                break
            audio_path, chunk_start = item
            try:
                chunk_name = os.path.basename(audio_path)
                try:
                    segments, _ = model.transcribe(
                        audio_path,
                        language="el",
                        beam_size=5,
                        vad_filter=True,
                        condition_on_previous_text=False,
                        initial_prompt="Ραδιόφωνο Menta 88, Αθήνα.",
                    )
                except TypeError:
                    segments, _ = model.transcribe(
                        audio_path,
                        language="el",
                        beam_size=5,
                        condition_on_previous_text=False,
                        initial_prompt="Ραδιόφωνο Menta 88, Αθήνα.",
                    )

                pieces = []
                for seg in segments:
                    text = seg.text.strip().lower()
                    if text:
                        pieces.append((chunk_start + datetime.timedelta(seconds=seg.start), text))

                log(f"  -> Whisper ({chunk_name}): {' '.join(t for _, t in pieces)}")
                all_pieces.extend(pieces)

                if drive is not None:
                    upload_to_drive(drive, audio_path)

                word, snippet, spoken_at = find_magic(pieces)
                if word:
                    handle_match(word, snippet, spoken_at, chunk_name, audio_path)
            except Exception as exc:
                log(f"[!] Transcription error ({audio_path}): {exc}")
            finally:
                audio_queue.task_done()

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    stream_window_chunks(STREAM_URL, end_time, CHUNK_DURATION, audio_queue)

    log(f"[*] Ολοκλήρωση παραθύρου {window_label}. Αναμονή για τα τελευταία chunks...")
    audio_queue.put(None)
    t.join()

    # Fallback: the phrase may have been split across two chunks
    if not found_words:
        word, snippet, spoken_at = find_magic(all_pieces)
        if word:
            log(f"🎉 ΒΡΕΘΗΚΕ (στο συνολικό κείμενο)! Η λέξη είναι: {word} (~{fmt(spoken_at)}) 🎉")
            status = notify(word, snippet, window_label, spoken_at,
                            attachments=nearby_recordings(None))
            append_to_magic_words_file(word, snippet, "combined_session", spoken_at, status)
        else:
            log(f"[-] Δεν εντοπίστηκε η φράση στο παράθυρο {window_label}.")


def load_best_whisper_model() -> WhisperModel:
    """Tries loading large-v3-turbo / turbo first, falling back to medium or small."""
    candidates = [
        ("large-v3-turbo", "Large-v3-Turbo (State of the art)"),
        ("turbo", "Turbo (Faster-Whisper alias)"),
        ("medium", "Medium (High precision fallback)"),
        ("small", "Small (Fast fallback)"),
    ]
    for model_name, desc in candidates:
        try:
            log(f"Loading Whisper model: {desc}...")
            m = WhisperModel(model_name, device="cpu", compute_type="int8")
            log(f"[+] Successfully loaded model: {model_name}")
            return m
        except Exception as exc:
            log(f"[!] Could not load {model_name} ({exc}), trying next candidate...")
    raise RuntimeError("Failed to load any Whisper model")


def main() -> None:
    shift_num = os.environ.get("SHIFT_NUM", "1").strip()
    force_test = os.environ.get("TEST_NOW", "false").lower() == "true"
    send_test = os.environ.get("SEND_TEST_EMAIL", "false").lower() == "true"

    if (force_test or send_test) and shift_num != "1":
        log(f"[*] Shift #{shift_num} skipped because TEST_NOW / SEND_TEST_EMAIL was only for Shift #1.")
        return

    if send_test:
        log("[*] SEND_TEST_EMAIL enabled: sending a test email now.")
        send_email_notification(
            "TEST", "Δοκιμαστικό μήνυμα από το Menta 88 recorder", "TEST",
            datetime.datetime.now(ATHENS_TZ),
        )

    os.makedirs(SAVE_DIR, exist_ok=True)
    if not os.path.exists(MAGIC_WORDS_FILE):
        with open(MAGIC_WORDS_FILE, "w", encoding="utf-8") as mf:
            mf.write("# Menta 88 - Magic Words Log\n")

    model = load_best_whisper_model()
    drive = init_drive()

    if force_test:
        now = datetime.datetime.now(ATHENS_TZ)
        end_time = now + datetime.timedelta(minutes=2)
        log("[*] TEST_NOW enabled: running 2-minute test recording immediately.")
        record_single_window(model, drive, end_time, now.strftime("%Y-%m-%d %H:%M (TEST)"))
        commit_and_push_magic_words()
        return

    shift_start = datetime.datetime.now(ATHENS_TZ)
    shift_deadline = shift_start + datetime.timedelta(minutes=SHIFT_DURATION_MINUTES)
    log(f"[*] Βάρδια #{shift_num} ξεκίνησε στις {fmt(shift_start)} (διάρκεια έως {fmt(shift_deadline)})")

    while True:
        now = datetime.datetime.now(ATHENS_TZ)
        w_start, w_end, window_label = get_next_window(now)

        if w_end > shift_deadline and now < w_start:
            handoff_time = min(shift_deadline, w_start - datetime.timedelta(minutes=HANDOFF_BUFFER_MINUTES))
            if handoff_time > now:
                log(f"[*] Το επόμενο παράθυρο ({window_label}) ολοκληρώνεται μετά το τέλος της Βάρδιας #{shift_num}.")
                sleep_until(handoff_time, f"παράδοση σκυτάλης στη Βάρδια #{int(shift_num) + 1}")
            log(f"[*] Ολοκλήρωση Βάρδιας #{shift_num}. Παράδοση στην επόμενη βάρδια...")
            break

        if now < w_start:
            log(f"[*] Επόμενο προγραμματισμένο παράθυρο: {window_label} (έναρξη {w_start.strftime('%H:%M:%S')})")
            sleep_until(w_start, f"έναρξη παραθύρου {window_label}")

        record_single_window(model, drive, w_end, window_label)
        commit_and_push_magic_words()


if __name__ == "__main__":
    main()
