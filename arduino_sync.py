from zoneinfo import ZoneInfo

import serial
import time
import requests
import json
import csv
from datetime import datetime, timedelta, timezone
import re
import os
import base64
import subprocess
import sys
from playwright.sync_api import sync_playwright

ARDUINO_PORT = 'COM3'
BAUD_RATE = 9600

API_URL = "https://api.myteaspoon.tech/api/v2/assignments?semester_code=2027_WINTER"

BASE_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
    "Origin": "https://myteaspoon.tech",
    "Referer": "https://myteaspoon.tech/"
}

# Absolute paths: Task Scheduler runs with cwd = C:\Windows\System32
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, ".teaspoon_token")   # add to .gitignore
PROFILE_DIR = os.path.join(BASE_DIR, "tea_profile")      # add to .gitignore
LOGIN_TIMEOUT_SEC = 180
WARN_DAYS = 3
DEBUG_PORT = 9223

CSV_FILE = os.path.join(BASE_DIR, "study_analytics.csv")
ser = None

COURSE_MAP = {
    "1040012": "Calculus:",
    "1040064": "Algebra:",
    "0450002": "ECE Intro:",
    "1140071": "Physics:",
    "2340117": "C Intro:",
}

TYPE_MAP = {
    "Assignment": "HW", "other": "", "Webwork": "WW", "Exam": "Exam",
}

# Placeholder rows (no real assignment behind them) use id None
PLACEHOLDER_ID = None


# ---------------- Token handling ----------------

def token_exp(token: str) -> int:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))["exp"]


def token_valid(token, margin_sec=300) -> bool:
    try:
        return token_exp(token) > time.time() + margin_sec
    except Exception:
        return False


def find_chrome() -> str:
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    raise RuntimeError("chrome.exe not found - set the path in find_chrome()")


def _read_token_from_pages(browser):
    for ctx in browser.contexts:
        for page in ctx.pages:
            if not page.url.startswith("https://myteaspoon.tech"):
                continue
            try:
                token = page.evaluate("() => localStorage.getItem('teaspoon_jwt')")
            except Exception:
                continue  # page is mid-navigation
            if token and token_valid(token):
                return token
    return None


def fetch_token_with_browser() -> str:
    """Launch a normal Chrome (not automation-controlled, so Google login works)
    with a dedicated profile + debug port, then read teaspoon_jwt over CDP."""
    print("\n[*] TeaSpoon token missing/expired - opening Chrome...")
    print("    If you see a login screen, sign in with Google (waiting up to 3 min).")

    proc = subprocess.Popen([
        find_chrome(),
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={os.path.abspath(PROFILE_DIR)}",
        "--no-first-run",
        "--no-default-browser-check",
        "https://myteaspoon.tech",
    ])

    token = None
    try:
        with sync_playwright() as p:
            browser = None
            for _ in range(40):  # wait for Chrome's debug port to come up
                try:
                    browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
                    break
                except Exception:
                    time.sleep(0.5)
            if browser is None:
                raise RuntimeError("Could not connect to Chrome debug port")

            deadline = time.time() + LOGIN_TIMEOUT_SEC
            while time.time() < deadline:
                token = _read_token_from_pages(browser)
                if token:
                    break
                time.sleep(1)
    finally:
        proc.terminate()

    if not token or not token_valid(token):
        raise RuntimeError("Could not get a valid TeaSpoon token (login not completed?)")
    print("[+] Got fresh TeaSpoon token.")
    return token


class TokenExpired(Exception):
    pass


_token = None

def get_token(force_refresh=False, allow_browser=False) -> str:
    """Return a valid token from memory / TOKEN_FILE.
    Opens the browser only when allow_browser=True (the --login mode);
    the scheduled worker never blocks on a login window."""
    global _token
    if not force_refresh:
        if _token and token_valid(_token):
            return _token
        if os.path.exists(TOKEN_FILE):
            with open(TOKEN_FILE, encoding="utf-8") as f:
                cached = f.read().strip()
            if token_valid(cached):
                _token = cached
                return _token

    if not allow_browser:
        raise TokenExpired("TeaSpoon token expired - run: python study_station.py --login")

    _token = fetch_token_with_browser()
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(_token)
    return _token


def days_left(token) -> float:
    try:
        return (token_exp(token) - time.time()) / 86400
    except Exception:
        return 0


def get_headers() -> dict:
    return {**BASE_HEADERS, "Authorization": f"Bearer {get_token()}"}


# ---------------- CSV ----------------

def init_csv():
    if not os.path.exists(CSV_FILE):
        with open(CSV_FILE, mode='w', newline='', encoding='utf-8') as file:
            writer = csv.writer(file)
            writer.writerow(['Date', 'Time', 'Task', 'Duration (Minutes)'])


def log_session(task_name, duration):
    with open(CSV_FILE, mode='a', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        now = datetime.now()
        writer.writerow([now.strftime('%Y-%m-%d'), now.strftime('%H:%M:%S'), task_name, duration])
    print(f"\n[+] Logged {duration} mins for {task_name}")


# ---------------- Parsing ----------------

def parse_task_name(summary, additional_info):
    course_prefix = ""
    for course_num, eng_name in COURSE_MAP.items():
        if course_num in summary or course_num in additional_info:
            course_prefix = eng_name + " "
            summary = summary.replace(course_num, "")
            break

    summary = re.sub(r'[א-ת]', '', summary)
    summary = summary.replace("()", "").replace("[]", "").replace("-", "")

    clean_action = " ".join(summary.split())
    return (course_prefix + clean_action).strip()


def parse_teaspoon_time(deadline_str):
    """UTC ISO string -> naive local datetime (handles DST correctly)."""
    if not deadline_str:
        return None
    try:
        dt = datetime.fromisoformat(deadline_str.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Asia/Jerusalem")).replace(tzinfo=None)


def extract_all_digits(text):
    if not text:
        return ""
    digits = ''.join(char for char in str(text) if char.isdigit())
    return int(digits) if digits else ""


# ---------------- API ----------------

def get_all_tasks_from_api():
    now = datetime.now()
    upcoming_events = []

    try:
        response = requests.get(API_URL, headers=get_headers(), timeout=15)
        if response.status_code == 401:
            raise TokenExpired("401 from TeaSpoon")
        response.raise_for_status()
        tasks_data = response.json()

        for task in tasks_data:
            if task.get("is_completed") is True:
                continue
            course_code = str(task.get("course_code", ""))
            task_id = str(task.get("id", ""))

            if not any(my_course in course_code for my_course in COURSE_MAP):
                continue

            deadline_dt = parse_teaspoon_time(task.get("deadline"))
            if deadline_dt is None or deadline_dt < now:
                continue

            summary = TYPE_MAP.get(task.get("type", "other"), "N/A")
            number = extract_all_digits(task.get("title", "N/A"))
            summary += f" {number}" if number else ""
            upcoming_events.append((task_id, deadline_dt, summary, course_code))

        if not upcoming_events:
            return [(PLACEHOLDER_ID, "All Tasks Done!", "Great Job!")]

        upcoming_events.sort(key=lambda x: x[1])

        parsed_tasks = []
        for task_id, dt, summary, course_code in upcoming_events:
            time_str = dt.strftime("%H:%M %d/%m")
            final_text = parse_task_name(summary, course_code)
            parsed_tasks.append((task_id, final_text[:16], f"Due: {time_str}"[:16]))

        # Early warning on the LCD so you renew while you're at the computer
        left = days_left(_token)
        if left < WARN_DAYS:
            parsed_tasks.insert(0, (PLACEHOLDER_ID, "Token expires", f"in {left:.1f} days"[:16]))
        return parsed_tasks

    except TokenExpired as e:
        print(f"[!] {e}")
        return [(PLACEHOLDER_ID, "Login needed", "run --login")]
    except Exception as e:
        print(f"API Error: {e}")
        return [(PLACEHOLDER_ID, "Network Error", "Check API/WiFi")]


def toggle_teaspoon_task(assignment_id):
    print(f"\n[>] Toggling assignment {assignment_id} in TeaSpoon...")
    url = f"https://api.myteaspoon.tech/api/v2/assignments/{assignment_id}/toggle"

    try:
        headers = get_headers()
        headers["Accept"] = "*/*"
        response = requests.post(url, headers=headers, data="", timeout=15)
        if response.status_code == 200:
            print(f"✅ Successfully toggled assignment {assignment_id} in TeaSpoon!")
            return True
        print(f"❌ Failed to update TeaSpoon. Status: {response.status_code}")
    except Exception as e:
        print(f"⚠️ Error connecting to TeaSpoon API: {e}")
    return False


# ---------------- Serial ----------------

def close_serial_connection():
    global ser
    if ser and ser.is_open:
        try:
            ser.close()
            print("Serial connection closed cleanly.")
        except Exception as e:
            print(f"Error closing serial connection: {e}")


def run_background_worker():
    global ser
    init_csv()

    print(f"Connecting to Arduino on {ARDUINO_PORT}...")
    try:
        ser = serial.Serial(ARDUINO_PORT, BAUD_RATE, timeout=1)
        time.sleep(2)

        task_list = get_all_tasks_from_api()
        print(f"\n[>] Fetched {len(task_list)} tasks from TeaSpoon API.")
        current_index = 0

        def send_current_task():
            line0, line1, line2 = task_list[current_index]
            ser.write(f"{line1}|{line2}\n".encode('utf-8'))
            print(f"[{current_index + 1}/{len(task_list)}] Task Sent: {line0} | {line1} | {line2}")

        send_current_task()
        print("\n[System is running in background]")
        print("Commands: NEXT (>>|), PREV (|<<), REFRESH (>||), DONE (EQ)")

        while True:
            if ser.in_waiting > 0:
                incoming = ser.readline().decode('utf-8', errors='ignore').strip()

                if incoming.startswith("WORK_DONE"):
                    parts = incoming.split('|')
                    duration = parts[1] if len(parts) > 1 else "25"
                    current_task_name = task_list[current_index][1] if task_list else "Unknown"
                    log_session(current_task_name, duration)

                elif incoming == "NEXT":
                    current_index = (current_index + 1) % len(task_list)
                    send_current_task()

                elif incoming == "PREV":
                    current_index = (current_index - 1) % len(task_list)
                    send_current_task()

                elif incoming == "REFRESH":
                    print("\n[Refreshing data from TeaSpoon API...]")
                    task_list = get_all_tasks_from_api()
                    current_index = 0
                    send_current_task()

                elif incoming == "DONE":
                    task_id = task_list[current_index][0] if task_list else PLACEHOLDER_ID
                    if task_id is PLACEHOLDER_ID:
                        print("\n[!] Nothing to mark as done.")
                        continue

                    completed_task = task_list.pop(current_index)
                    print(f"\n[V] Task Completed: {completed_task[1]}")
                    toggle_teaspoon_task(task_id)

                    if task_list:
                        if current_index >= len(task_list):
                            current_index = 0
                    else:
                        task_list = [(PLACEHOLDER_ID, "All Tasks Done!", "Great Job!")]
                        current_index = 0
                        print("All tasks completed.")
                    send_current_task()
            time.sleep(0.1)

    except serial.SerialException:
        print("Connection failed. Make sure Serial Monitor is closed.")
    except KeyboardInterrupt:
        print("\nExiting by user...")
    finally:
        close_serial_connection()


if __name__ == '__main__':
    if "--login" in sys.argv:
        tok = get_token(force_refresh=True, allow_browser=True)
        print(f"Token saved, valid for {days_left(tok):.1f} more days.")
    else:
        run_background_worker()