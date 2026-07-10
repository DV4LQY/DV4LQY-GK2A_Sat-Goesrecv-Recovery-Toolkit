#!/usr/bin/env python3
import os
import re
import sys
import time
import json
import csv
import signal
import shutil
import selectors
import subprocess
import urllib.parse
import urllib.request
import smtplib
import statistics
import mimetypes
from datetime import datetime, timedelta
from email.message import EmailMessage

STATE_FILE = "/home/lqy/.goesrecv-watchdog-state.json"

#STRONG_PACKET_THRESHOLD = int(os.getenv("STRONG_PACKET_THRESHOLD", "7").strip())
STRONG_PACKETS = {7, 8}
LOSS_PACKET_THRESHOLD = int(os.getenv("LOSS_PACKET_THRESHOLD", "0").strip())

INTERVAL_SECONDS = 1
STARTUP_TIMEOUT = 60
LOSS_STREAK_TRIGGER = 100

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_OFFSET_FILE = "/home/lqy/.goesrecv-telegram-offset"
TELEGRAM_POLL_SECONDS = 2
_last_telegram_poll = 0.0

SLA_DIR = "/mnt/GK2A_Received/Goesrecv_SLA_logs"
SLA_RAW_CSV = os.path.join(SLA_DIR, "gk2a_viterbi_signal_samples.csv")
SLA_REPORT_DIR = os.path.join(SLA_DIR, "reports")
SLA_CHECK_INTERVAL = 300  # seconds
SLA_SAMPLE_PERIOD_SECONDS = int(os.getenv("SLA_SAMPLE_PERIOD_SECONDS", "60").strip())
ENVIRONMENT_API_URLS = [
    x.strip() for x in os.getenv(
        "ENVIRONMENT_API_URLS",
        "http://127.0.0.1:1695/api/environment,http://127.0.0.1:1692/api/environment,http://127.0.0.1:9000/api/environment",
    ).split(",") if x.strip()
]
ENVIRONMENT_API_TIMEOUT = float(os.getenv("ENVIRONMENT_API_TIMEOUT", "5").strip())
ENVIRONMENT_CACHE_TTL = int(os.getenv("ENVIRONMENT_CACHE_TTL", "30").strip())
_last_sla_check = 0.0

VITERBI_GOOD_THRESHOLD = float(os.getenv("VITERBI_GOOD_THRESHOLD", "25").strip())
VITERBI_FAIR_THRESHOLD = float(os.getenv("VITERBI_FAIR_THRESHOLD", "100").strip())
VITERBI_WEAK_THRESHOLD = float(os.getenv("VITERBI_WEAK_THRESHOLD", "500").strip())

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587").strip())
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USERNAME).strip()
SMTP_TO = os.getenv("SMTP_TO", "").strip()  # comma-separated
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "1").strip() == "1"

PACKETS_RE = re.compile(r"packets\s*[:=]?\s*(\d+)", re.IGNORECASE)
VITERBI_RE = re.compile(r"(?:vit(?:erbi)?(?:\s*\(\s*avg\s*\))?|vitavg)\s*[:=]?\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
GAIN_RE = re.compile(r"(?:gain)\s*[:=]?\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
FREQUENCY_RE = re.compile(r"(?:freq(?:uency)?)(?![\s_-]*offset)\s*[:=]?\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
DROPS_RE = re.compile(r"(?:drops?)\s*[:=]?\s*(\d+)", re.IGNORECASE)

proc = None
_last_environment_fetch_ts = 0.0
_last_environment_snapshot = {
    "cpu_temp": None,
    "ambient_temp": None,
    "humidity": None,
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def find_goesrecv() -> str:
    candidates = [
        "/usr/local/bin/goesrecv",
        "/usr/bin/goesrecv",
        shutil.which("goesrecv"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""


def find_config() -> str:
    candidates = [
        "/home/lqy/goesrecv.conf",
        os.path.expanduser("~/goesrecv.conf"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


def load_state() -> dict:
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
                if isinstance(state, dict):
                    state.setdefault("pending_recovery", False)
                    state.setdefault("failure_notified", False)
                    state.setdefault("last_monthly_sla_sent", "")
                    return state
    except Exception as e:
        log(f"[state] load failed: {e}")
    return {
        "pending_recovery": False,
        "failure_notified": False,
        "last_monthly_sla_sent": "",
    }


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        log(f"[state] save failed: {e}")


def set_recovery_pending() -> None:
    state = load_state()
    state["pending_recovery"] = True
    state["failure_notified"] = False
    save_state(state)


def clear_recovery_state() -> None:
    state = load_state()
    state["pending_recovery"] = False
    state["failure_notified"] = False
    save_state(state)


def is_pending_recovery() -> bool:
    state = load_state()
    return bool(state.get("pending_recovery", False))


def is_failure_notified() -> bool:
    state = load_state()
    return bool(state.get("failure_notified", False))


def set_failure_notified() -> None:
    state = load_state()
    state["failure_notified"] = True
    save_state(state)


def send_telegram(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("[telegram] skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        data = urllib.parse.urlencode(payload).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as e:
        log(f"[telegram] send failed: {e}")


def send_telegram_document(file_path: str, caption: str = "") -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("[telegram] document skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set")
        return False
    if not file_path or not os.path.exists(file_path):
        log(f"[telegram] document skipped: file not found: {file_path}")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    boundary = f"----gk2a{int(time.time() * 1000)}"
    filename = os.path.basename(file_path)
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    try:
        with open(file_path, "rb") as f:
            file_data = f.read()

        body = bytearray()

        def add_field(name: str, value: str):
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            body.extend(str(value).encode("utf-8"))
            body.extend(b"\r\n")

        add_field("chat_id", TELEGRAM_CHAT_ID)
        if caption:
            add_field("caption", caption)
            add_field("parse_mode", "HTML")

        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode("utf-8")
        )
        body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
        body.extend(file_data)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))

        req = urllib.request.Request(url, data=bytes(body))
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return True
    except Exception as e:
        log(f"[telegram] document send failed for {file_path}: {e}")
        return False


def send_telegram_graphs(graph_paths, report_title: str, month_key: str) -> bool:
    valid_paths = [p for p in graph_paths if p and os.path.exists(p)]
    if not valid_paths:
        log("[telegram] no graph files available to send")
        return False

    sent_any = False
    for i, graph_path in enumerate(valid_paths):
        caption = ""
        if i == 0:
            caption = (
                f"<b>{report_title}</b>\n"
                f"Month: <code>{month_key}</code>\n"
                f"Generated graph delivery"
            )
        if send_telegram_document(graph_path, caption):
            sent_any = True
    return sent_any


def load_telegram_offset() -> int:
    try:
        if os.path.exists(TELEGRAM_OFFSET_FILE):
            with open(TELEGRAM_OFFSET_FILE, "r", encoding="utf-8") as f:
                return int(f.read().strip() or "0")
    except Exception as e:
        log(f"[telegram] offset load failed: {e}")
    return 0


def save_telegram_offset(offset: int) -> None:
    try:
        with open(TELEGRAM_OFFSET_FILE, "w", encoding="utf-8") as f:
            f.write(str(offset))
    except Exception as e:
        log(f"[telegram] offset save failed: {e}")


def telegram_api(method: str, payload=None) -> dict:
    if not TELEGRAM_BOT_TOKEN:
        return {}

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"

    try:
        data = None
        if payload is not None:
            data = urllib.parse.urlencode(payload).encode()

        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        log(f"[telegram] api {method} failed: {e}")
        return {}


def reboot_host() -> None:
    host = os.uname().nodename
    send_telegram(
        f"<b>System Reboot</b>\n"
        f"Host: <code>{host}</code>\n"
        f"Status: reboot command accepted"
    )

    try:
        time.sleep(2)
        subprocess.Popen(
            ["sudo", "/sbin/reboot"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log(f"[telegram] reboot failed: {e}")
        send_telegram(
            f"<b>System Reboot Failed</b>\n"
            f"Host: <code>{host}</code>\n"
            f"Reason: <code>{e}</code>"
        )


def handle_telegram_command(text: str, chat_id: str) -> None:
    cmd = (text or "").strip().lower()

    if str(chat_id) != str(TELEGRAM_CHAT_ID):
        log(f"[telegram] unauthorized chat id: {chat_id}")
        return

    if cmd == "/reboot":
        reboot_host()
    elif cmd == "/status":
        pending = is_pending_recovery()
        failed = is_failure_notified()
        send_telegram(
            f"<b>GK2A Watchdog Status</b>\n"
            f"Pending recovery: <code>{pending}</code>\n"
            f"Failure notified: <code>{failed}</code>"
        )
    elif cmd == "/help":
        send_telegram(
            "<b>GK2A Watchdog Commands</b>\n"
            "<code>/help</code> - show available commands\n"
            "<code>/status</code> - show watchdog recovery state\n"
            "<code>/sendgraph</code> - email CSV+graphs and send graphs to Telegram\n"
            "<code>/analysis</code> - same as /sendgraph\n"
            "<code>/analysis_graph</code> - same as /sendgraph\n"
            "<code>/reboot</code> - reboot the Raspberry Pi"
        )
    elif cmd in ("/analysis_graph", "/analysis", "/sendgraph"):
        send_requested_analysis_graph()


def poll_telegram_commands() -> None:
    global _last_telegram_poll

    now = time.time()
    if now - _last_telegram_poll < TELEGRAM_POLL_SECONDS:
        return
    _last_telegram_poll = now

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    offset = load_telegram_offset()
    result = telegram_api("getUpdates", {"timeout": 0, "offset": offset})
    if not result or not result.get("ok"):
        return

    for update in result.get("result", []):
        update_id = update.get("update_id")
        if update_id is not None:
            save_telegram_offset(int(update_id) + 1)

        message = update.get("message", {})
        chat = message.get("chat", {})
        text = message.get("text", "")
        chat_id = str(chat.get("id", ""))

        if text:
            handle_telegram_command(text, chat_id)


def _safe_float(value):
    try:
        if value in (None, "", "N/A"):
            return None
        return float(value)
    except Exception:
        return None


def get_local_cpu_temp():
    try:
        result = subprocess.run(
            ["vcgencmd", "measure_temp"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        output = (result.stdout or "").strip()
        m = re.search(r"temp=([0-9]+(?:\.[0-9]+)?)", output)
        if m:
            return round(float(m.group(1)), 2)
    except Exception:
        pass
    return None


def fetch_environment_snapshot(force=False):
    global _last_environment_fetch_ts, _last_environment_snapshot

    now_ts = time.time()
    if not force and (now_ts - _last_environment_fetch_ts) < ENVIRONMENT_CACHE_TTL:
        return dict(_last_environment_snapshot)

    snapshot = dict(_last_environment_snapshot)
    fetched = False

    for env_url in ENVIRONMENT_API_URLS:
        try:
            with urllib.request.urlopen(env_url, timeout=ENVIRONMENT_API_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(payload, dict):
                found_any = False
                for key in ("cpu_temp", "ambient_temp", "humidity"):
                    val = _safe_float(payload.get(key))
                    if val is not None:
                        snapshot[key] = round(val, 2)
                        found_any = True
                if found_any:
                    fetched = True
                    break
        except Exception as e:
            log(f"[env] api fetch failed from {env_url}: {e}")

    if snapshot.get("cpu_temp") is None:
        cpu_temp = get_local_cpu_temp()
        if cpu_temp is not None:
            snapshot["cpu_temp"] = cpu_temp
            fetched = True

    if not fetched:
        log("[env] no environment data available; CSV environment fields will remain blank")

    _last_environment_snapshot = snapshot
    _last_environment_fetch_ts = now_ts
    return dict(snapshot)

def environment_stats(rows):
    cpu_values = [r["cpu_temp"] for r in rows if r.get("cpu_temp") is not None]
    ambient_values = [r["ambient_temp"] for r in rows if r.get("ambient_temp") is not None]
    humidity_values = [r["humidity"] for r in rows if r.get("humidity") is not None]
    return {
        "avg_cpu_temp": round(sum(cpu_values) / len(cpu_values), 2) if cpu_values else None,
        "max_cpu_temp": round(max(cpu_values), 2) if cpu_values else None,
        "min_cpu_temp": round(min(cpu_values), 2) if cpu_values else None,
        "avg_ambient_temp": round(sum(ambient_values) / len(ambient_values), 2) if ambient_values else None,
        "max_ambient_temp": round(max(ambient_values), 2) if ambient_values else None,
        "min_ambient_temp": round(min(ambient_values), 2) if ambient_values else None,
        "avg_humidity": round(sum(humidity_values) / len(humidity_values), 2) if humidity_values else None,
        "max_humidity": round(max(humidity_values), 2) if humidity_values else None,
        "min_humidity": round(min(humidity_values), 2) if humidity_values else None,
    }


def ensure_sla_dirs() -> None:
    os.makedirs(SLA_DIR, exist_ok=True)
    os.makedirs(SLA_REPORT_DIR, exist_ok=True)


def parse_gain(line: str):
    m = GAIN_RE.search(line or "")
    if not m:
        return None
    try:
        return round(float(m.group(1)), 3)
    except Exception:
        return None


def parse_frequency(line: str):
    m = FREQUENCY_RE.search(line or "")
    if not m:
        return None
    try:
        return round(float(m.group(1)), 3)
    except Exception:
        return None


def parse_drops(line: str):
    m = DROPS_RE.search(line or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def viterbi_to_signal_percent(viterbi: float) -> float:
    """
    Convert Viterbi error to signal percentage.
    <= 25 = 100%
    > 500 = 0%
    25..500 declines linearly.
    """
    try:
        good = float(VITERBI_GOOD_THRESHOLD)
        weak = float(VITERBI_WEAK_THRESHOLD)
        if weak <= good:
            weak = good + 1.0

        v = float(viterbi)
        if v <= good:
            return 100.0
        if v >= weak:
            return 0.0

        pct = ((weak - v) / (weak - good)) * 100.0
        if pct < 0:
            pct = 0.0
        if pct > 100:
            pct = 100.0
        return round(pct, 1)
    except Exception:
        return 0.0


def classify_signal_quality(viterbi: float) -> str:
    try:
        v = float(viterbi)
    except Exception:
        return "NO SIGNAL"

    if v <= float(VITERBI_GOOD_THRESHOLD):
        return "STRONG"
    if v <= float(VITERBI_FAIR_THRESHOLD):
        return "FAIR"
    if v < float(VITERBI_WEAK_THRESHOLD):
        return "WEAK"
    return "NO SIGNAL"


def _mean_or_none(values, digits=3):
    cleaned = [float(v) for v in values if v is not None]
    if not cleaned:
        return None
    return round(sum(cleaned) / len(cleaned), digits)


def _last_or_none(values):
    for value in reversed(values):
        if value is not None:
            return value
    return None


def _max_or_none(values):
    cleaned = [v for v in values if v is not None]
    if not cleaned:
        return None
    return max(cleaned)


def init_sla_minute_buffer() -> dict:
    return {
        "bucket_start": None,
        "viterbi": [],
        "packets": [],
        "gain": [],
        "frequency": [],
        "drops": [],
        "cpu_temp": [],
        "ambient_temp": [],
        "humidity": [],
    }


def flush_sla_minute_buffer(buffer: dict) -> dict:
    bucket_start = buffer.get("bucket_start")
    viterbi_values = buffer.get("viterbi", [])

    if bucket_start is None or not viterbi_values:
        return init_sla_minute_buffer()

    avg_viterbi = _mean_or_none(viterbi_values, digits=3)
    avg_gain = _mean_or_none(buffer.get("gain", []), digits=3)
    avg_frequency = _mean_or_none(buffer.get("frequency", []), digits=3)
    avg_cpu_temp = _mean_or_none(buffer.get("cpu_temp", []), digits=2)
    avg_ambient_temp = _mean_or_none(buffer.get("ambient_temp", []), digits=2)
    avg_humidity = _mean_or_none(buffer.get("humidity", []), digits=2)
    last_packets = _last_or_none(buffer.get("packets", []))
    max_drops = _max_or_none(buffer.get("drops", []))

    if avg_viterbi is not None:
        append_sla_sample(
            float(bucket_start),
            avg_viterbi,
            last_packets,
            avg_gain,
            avg_frequency,
            max_drops,
            avg_cpu_temp,
            avg_ambient_temp,
            avg_humidity,
        )
        log(
            f"[sla] minute sample saved: "
            f"ts={datetime.fromtimestamp(bucket_start).strftime('%Y-%m-%d %H:%M:00')} "
            f"vit={avg_viterbi} packets={last_packets if last_packets is not None else 'N/A'} "
            f"cpu={avg_cpu_temp if avg_cpu_temp is not None else 'N/A'}C "
            f"ambient={avg_ambient_temp if avg_ambient_temp is not None else 'N/A'}C "
            f"humidity={avg_humidity if avg_humidity is not None else 'N/A'}%"
        )

    return init_sla_minute_buffer()


def collect_sla_minute_sample(buffer: dict, ts: float, viterbi: float, packets=None, gain=None, frequency=None, drops=None, cpu_temp=None, ambient_temp=None, humidity=None) -> dict:
    bucket_start = int(ts // SLA_SAMPLE_PERIOD_SECONDS) * SLA_SAMPLE_PERIOD_SECONDS

    if buffer.get("bucket_start") is None:
        buffer["bucket_start"] = bucket_start
    elif bucket_start != buffer.get("bucket_start"):
        buffer = flush_sla_minute_buffer(buffer)
        buffer["bucket_start"] = bucket_start

    buffer["viterbi"].append(float(viterbi))
    buffer["packets"].append(packets)
    buffer["gain"].append(gain)
    buffer["frequency"].append(frequency)
    buffer["drops"].append(drops)
    if cpu_temp is not None:
        buffer["cpu_temp"].append(cpu_temp)
    if ambient_temp is not None:
        buffer["ambient_temp"].append(ambient_temp)
    if humidity is not None:
        buffer["humidity"].append(humidity)
    return buffer


def flush_sla_minute_buffer_if_due(buffer: dict, now_ts: float) -> dict:
    bucket_start = buffer.get("bucket_start")
    if bucket_start is None:
        return buffer

    active_bucket = int(now_ts // SLA_SAMPLE_PERIOD_SECONDS) * SLA_SAMPLE_PERIOD_SECONDS
    if bucket_start < active_bucket:
        return flush_sla_minute_buffer(buffer)
    return buffer


def append_sla_sample(ts: float, viterbi: float, packets=None, gain=None, frequency=None, drops=None, cpu_temp=None, ambient_temp=None, humidity=None) -> None:
    ensure_sla_dirs()

    file_exists = os.path.exists(SLA_RAW_CSV)
    dt = datetime.fromtimestamp(ts)
    signal_percent = viterbi_to_signal_percent(viterbi)
    row = {
        "timestamp": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "month_key": dt.strftime("%Y-%m"),
        "viterbi": round(float(viterbi), 3),
        "signal_percent": signal_percent,
        "packets": int(packets) if packets is not None else "",
        "gain": round(float(gain), 3) if gain is not None else "",
        "freq": round(float(frequency), 3) if frequency is not None else "",
        "drops": int(drops) if drops is not None else "",
        "quality": classify_signal_quality(viterbi),
        "cpu_temp": round(float(cpu_temp), 2) if cpu_temp is not None else "",
        "ambient_temp": round(float(ambient_temp), 2) if ambient_temp is not None else "",
        "humidity": round(float(humidity), 2) if humidity is not None else "",
    }

    try:
        with open(SLA_RAW_CSV, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["timestamp", "month_key", "viterbi", "signal_percent", "packets", "gain", "freq", "drops", "quality", "cpu_temp", "ambient_temp", "humidity"]
            )
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        log(f"[sla] append sample failed: {e}")


def get_previous_month_key(now_ts=None) -> str:
    now_dt = datetime.fromtimestamp(now_ts or time.time())
    first_of_this_month = now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_last_day = first_of_this_month - timedelta(days=1)
    return prev_month_last_day.strftime("%Y-%m")


def get_current_month_key(now_ts=None) -> str:
    now_dt = datetime.fromtimestamp(now_ts or time.time())
    return now_dt.strftime("%Y-%m")


def read_month_samples(month_key: str):
    rows = []
    if not os.path.exists(SLA_RAW_CSV):
        return rows

    try:
        with open(SLA_RAW_CSV, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("month_key") != month_key:
                    continue
                try:
                    packets_raw = row.get("packets", "")
                    gain_raw = row.get("gain", "")
                    freq_raw = row.get("freq", row.get("frequency", ""))
                    drops_raw = row.get("drops", "")
                    cpu_temp_raw = row.get("cpu_temp", "")
                    ambient_temp_raw = row.get("ambient_temp", "")
                    humidity_raw = row.get("humidity", "")
                    rows.append({
                        "timestamp": row["timestamp"],
                        "viterbi": float(row["viterbi"]),
                        "signal_percent": float(row["signal_percent"]),
                        "packets": int(packets_raw) if str(packets_raw).strip() != "" else None,
                        "gain": float(gain_raw) if str(gain_raw).strip() != "" else None,
                        "freq": float(freq_raw) if str(freq_raw).strip() != "" else None,
                        "drops": int(drops_raw) if str(drops_raw).strip() != "" else None,
                        "quality": row.get("quality", ""),
                        "cpu_temp": float(cpu_temp_raw) if str(cpu_temp_raw).strip() != "" else None,
                        "ambient_temp": float(ambient_temp_raw) if str(ambient_temp_raw).strip() != "" else None,
                        "humidity": float(humidity_raw) if str(humidity_raw).strip() != "" else None,
                    })
                except Exception:
                    continue
    except Exception as e:
        log(f"[sla] read month samples failed: {e}")

    return rows


def get_available_month_keys():
    month_keys = []

    if not os.path.exists(SLA_RAW_CSV):
        return month_keys

    try:
        with open(SLA_RAW_CSV, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            seen = set()
            for row in reader:
                mk = row.get("month_key", "").strip()
                if mk and mk not in seen:
                    seen.add(mk)
                    month_keys.append(mk)
    except Exception as e:
        log(f"[sla] get available month keys failed: {e}")

    month_keys.sort()
    return month_keys


def get_best_available_month_key(preferred_month=None):
    if preferred_month:
        rows = read_month_samples(preferred_month)
        if rows:
            return preferred_month

    prev_month = get_previous_month_key()
    rows = read_month_samples(prev_month)
    if rows:
        return prev_month

    available = get_available_month_keys()
    if available:
        return available[-1]

    return preferred_month or get_current_month_key()


def build_monthly_csv(month_key: str, rows) -> str:
    ensure_sla_dirs()
    out_csv = os.path.join(SLA_REPORT_DIR, f"gk2a_viterbi_signal_sla_{month_key}.csv")

    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["timestamp", "viterbi", "signal_percent", "packets", "gain", "freq", "drops", "quality", "cpu_temp", "ambient_temp", "humidity"])
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    return out_csv



def _rolling_median(values, window=5):
    """Light smoothing to reduce one-off spikes in plotted series."""
    if not values:
        return []
    if window < 3 or len(values) < 3:
        return list(values)
    if window % 2 == 0:
        window += 1

    radius = window // 2
    smoothed = []
    for i in range(len(values)):
        start = max(0, i - radius)
        end = min(len(values), i + radius + 1)
        segment = values[start:end]
        smoothed.append(round(float(statistics.median(segment)), 3))
    return smoothed


def _despike_series(values, neighbor_tolerance=0.12, spike_ratio=3.5):
    """
    Replace obvious single-point spikes when adjacent points agree closely.
    This keeps the trend while removing erratic vertical lines.
    """
    if len(values) < 3:
        return list(values)

    cleaned = list(values)
    for i in range(1, len(cleaned) - 1):
        prev_v = cleaned[i - 1]
        cur_v = cleaned[i]
        next_v = cleaned[i + 1]

        neighbor_scale = max(abs(prev_v), abs(next_v), 1.0)
        neighbor_delta = abs(prev_v - next_v) / neighbor_scale
        spike_delta = abs(cur_v - ((prev_v + next_v) / 2.0)) / neighbor_scale

        if neighbor_delta <= neighbor_tolerance and spike_delta >= spike_ratio:
            cleaned[i] = round((prev_v + next_v) / 2.0, 3)

    return cleaned


def _prepare_graph_rows(rows, max_points=2000):
    """
    Sort, deduplicate timestamps, filter invalid values, smooth, and lightly downsample.
    """
    if not rows:
        return [], [], []

    ordered = {}
    for row in rows:
        try:
            dt = datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M:%S")
            vit = float(row["viterbi"])
            pct = float(row["signal_percent"])
        except Exception:
            continue

        if vit < 0:
            continue
        if pct < 0 or pct > 150:
            continue

        ordered[dt] = (vit, pct)

    if not ordered:
        return [], [], []

    x_vals = sorted(ordered.keys())
    vit_vals = [ordered[x][0] for x in x_vals]
    pct_vals = [ordered[x][1] for x in x_vals]

    vit_vals = _rolling_median(vit_vals, window=5)
    pct_vals = _rolling_median(pct_vals, window=5)

    vit_vals = _despike_series(vit_vals, neighbor_tolerance=0.12, spike_ratio=3.5)
    pct_vals = _despike_series(pct_vals, neighbor_tolerance=0.10, spike_ratio=2.5)

    if len(x_vals) > max_points:
        step = max(1, len(x_vals) // max_points)
        x_vals = x_vals[::step]
        vit_vals = vit_vals[::step]
        pct_vals = pct_vals[::step]

    return x_vals, vit_vals, pct_vals

def build_monthly_graph(month_key: str, rows):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except Exception as e:
        log(f"[sla] matplotlib not available, graph skipped: {e}")
        return None

    png_path = os.path.join(SLA_REPORT_DIR, f"gk2a_viterbi_signal_sla_{month_key}.png")

    try:
        x_vals, vit_vals, pct_vals = _prepare_graph_rows(rows)
        if not x_vals:
            log(f"[sla] graph skipped: no valid rows to plot for {month_key}")
            return None

        fig = plt.figure(figsize=(13, 6))
        ax1 = fig.add_subplot(111)

        line1, = ax1.plot(
            x_vals,
            vit_vals,
            color="royalblue",
            linewidth=1.8,
            label="Viterbi Error"
        )
        ax1.set_title(f"GK2A Viterbi Error vs Signal Quality - {month_key}")
        ax1.set_xlabel("Time")
        ax1.set_ylabel("Viterbi Error", color="royalblue")
        ax1.tick_params(axis="y", labelcolor="royalblue")
        ax1.grid(True, alpha=0.35)
        ax1.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M"))

        ax2 = ax1.twinx()
        line2, = ax2.plot(
            x_vals,
            pct_vals,
            color="green",
            linestyle="--",
            linewidth=2.0,
            label="Signal Quality %"
        )
        ax2.set_ylabel("Signal Quality Percentage", color="green")
        ax2.tick_params(axis="y", labelcolor="green")
        ax2.set_ylim(0, 150)

        lines = [line1, line2]
        labels = [line.get_label() for line in lines]
        ax1.legend(lines, labels, loc="upper right", frameon=True)

        fig.autofmt_xdate()
        fig.tight_layout()
        fig.savefig(png_path, dpi=150)
        plt.close(fig)
        return png_path
    except Exception as e:
        log(f"[sla] graph build failed: {e}")
        return None


def send_email_smtp(subject: str, body: str, attachments) -> bool:
    if not SMTP_HOST or not SMTP_FROM or not SMTP_TO:
        log("[smtp] skipped: SMTP_HOST / SMTP_FROM / SMTP_TO not set")
        return False

    recipients = [x.strip() for x in SMTP_TO.split(",") if x.strip()]
    if not recipients:
        log("[smtp] skipped: no valid SMTP_TO recipient")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    for file_path in attachments:
        if not file_path or not os.path.exists(file_path):
            continue
        try:
            with open(file_path, "rb") as f:
                data = f.read()
            filename = os.path.basename(file_path)
            if filename.lower().endswith(".png"):
                maintype, subtype = "image", "png"
            else:
                maintype, subtype = "text", "csv"
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
        except Exception as e:
            log(f"[smtp] attachment failed for {file_path}: {e}")

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            if SMTP_USE_TLS:
                server.starttls()
                server.ehlo()
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)
        log("[smtp] monthly SLA email sent")
        return True
    except Exception as e:
        log(f"[smtp] send failed: {e}")
        return False




def cleanup_generated_report_files(file_paths) -> None:
    """Delete only the specific generated report files for this email run."""
    for file_path in file_paths:
        try:
            if not file_path:
                continue
            if os.path.exists(file_path):
                os.remove(file_path)
                log(f"[sla] deleted generated report file: {file_path}")
        except Exception as e:
            log(f"[sla] cleanup failed for {file_path}: {e}")


def build_environment_graph(month_key: str, rows):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except Exception as e:
        log(f"[sla] matplotlib not available, environment graph skipped: {e}")
        return None

    data_rows = []
    for row in rows:
        try:
            dt_obj = datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        cpu_temp = row.get("cpu_temp")
        ambient_temp = row.get("ambient_temp")
        humidity = row.get("humidity")
        if cpu_temp is None and ambient_temp is None and humidity is None:
            continue
        data_rows.append((dt_obj, cpu_temp, ambient_temp, humidity))

    if not data_rows:
        log(f"[sla] environment graph skipped: no environment samples for {month_key}")
        return None

    data_rows.sort(key=lambda x: x[0])
    step = max(1, len(data_rows) // 2000)
    data_rows = data_rows[::step]

    x_vals = [x[0] for x in data_rows]
    nan = float("nan")
    cpu_vals = [x[1] if x[1] is not None else nan for x in data_rows]
    ambient_vals = [x[2] if x[2] is not None else nan for x in data_rows]
    humidity_vals = [x[3] if x[3] is not None else nan for x in data_rows]

    png_path = os.path.join(SLA_REPORT_DIR, f"gk2a_environment_sla_{month_key}.png")

    try:
        fig = plt.figure(figsize=(13, 6))
        ax1 = fig.add_subplot(111)
        line1, = ax1.plot(x_vals, cpu_vals, linewidth=1.8, label="CPU Temp (C)")
        line2, = ax1.plot(x_vals, ambient_vals, linewidth=1.8, label="Ambient Temp (C)")
        ax1.set_xlabel("Timestamp")
        ax1.set_ylabel("Temperature (C)")
        ax1.grid(True, alpha=0.3)

        ax2 = ax1.twinx()
        line3, = ax2.plot(x_vals, humidity_vals, linewidth=1.6, linestyle="--", label="Humidity (%)")
        ax2.set_ylabel("Humidity (%)")
        ax2.set_ylim(0, 100)

        ax1.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d\n%H:%M"))
        fig.autofmt_xdate()
        plt.title(f"GK2A Environment SLA - {month_key}")

        lines = [line1, line2, line3]
        labels = [l.get_label() for l in lines]
        ax1.legend(lines, labels, loc="upper left")

        fig.tight_layout()
        fig.savefig(png_path, dpi=150)
        plt.close(fig)
        return png_path
    except Exception as e:
        log(f"[sla] environment graph failed: {e}")
        try:
            plt.close("all")
        except Exception:
            pass
        return None



def maybe_send_monthly_sla_report(now_ts: float) -> None:
    global _last_sla_check

    if now_ts - _last_sla_check < SLA_CHECK_INTERVAL:
        return
    _last_sla_check = now_ts

    now_dt = datetime.fromtimestamp(now_ts)
    if now_dt.day > 7:
        return

    month_key = get_previous_month_key(now_ts)
    state = load_state()
    if state.get("last_monthly_sla_sent", "") == month_key:
        return

    rows = read_month_samples(month_key)
    if not rows:
        log(f"[sla] no rows found for {month_key}, monthly report skipped")
        return

    csv_path = build_monthly_csv(month_key, rows)
    png_path = build_monthly_graph(month_key, rows)
    env_png_path = build_environment_graph(month_key, rows)

    viterbi_values = [r["viterbi"] for r in rows]
    signal_values = [r["signal_percent"] for r in rows]
    gain_values = [r["gain"] for r in rows if r.get("gain") is not None]
    freq_values = [r["freq"] for r in rows if r.get("freq") is not None]
    drop_values = [r["drops"] for r in rows if r.get("drops") is not None]
    strong_count = sum(1 for r in rows if r["quality"] == "STRONG")
    fair_count = sum(1 for r in rows if r["quality"] == "FAIR")
    weak_count = sum(1 for r in rows if r["quality"] == "WEAK")
    no_signal_count = sum(1 for r in rows if r["quality"] == "NO SIGNAL")
    total = len(rows)
    avg_viterbi = round(sum(viterbi_values) / total, 2) if total else 0
    avg_signal = round(sum(signal_values) / total, 2) if total else 0
    avg_gain = round(sum(gain_values) / len(gain_values), 3) if gain_values else None
    avg_freq = round(sum(freq_values) / len(freq_values), 3) if freq_values else None
    avg_drops = round(sum(drop_values) / len(drop_values), 3) if drop_values else None
    env_stats = environment_stats(rows)

    subject = f"GK2A Monthly SLA Analysis Report - {month_key}"
    body = (
        f"GK2A Monthly SLA Analysis Report\n\n"
        f"Month: {month_key}\n"
        f"Samples: {total}\n"
        f"Average VIT(avg): {avg_viterbi}\n"
        f"Maximum Viterbi: {max(viterbi_values) if viterbi_values else 0}\n"
        f"Minimum Viterbi: {min(viterbi_values) if viterbi_values else 0}\n"
        f"Average Signal Percentage: {avg_signal}%\n"
        f"Maximum Signal Percentage: {max(signal_values) if signal_values else 0}%\n"
        f"Minimum Signal Percentage: {min(signal_values) if signal_values else 0}%\n"
        f"Average Gain: {avg_gain if avg_gain is not None else 'N/A'}\n"
        f"Maximum Gain: {max(gain_values) if gain_values else 'N/A'}\n"
        f"Minimum Gain: {min(gain_values) if gain_values else 'N/A'}\n"
        f"Average Freq: {avg_freq if avg_freq is not None else 'N/A'}\n"
        f"Maximum Freq: {max(freq_values) if freq_values else 'N/A'}\n"
        f"Minimum Freq: {min(freq_values) if freq_values else 'N/A'}\n"
        f"Average Drops: {avg_drops if avg_drops is not None else 'N/A'}\n"
        f"Maximum Drops: {max(drop_values) if drop_values else 'N/A'}\n"
        f"Minimum Drops: {min(drop_values) if drop_values else 'N/A'}\n"
        f"Average CPU Temp: {env_stats['avg_cpu_temp'] if env_stats['avg_cpu_temp'] is not None else 'N/A'} C\n"
        f"Maximum CPU Temp: {env_stats['max_cpu_temp'] if env_stats['max_cpu_temp'] is not None else 'N/A'} C\n"
        f"Minimum CPU Temp: {env_stats['min_cpu_temp'] if env_stats['min_cpu_temp'] is not None else 'N/A'} C\n"
        f"Average Ambient Temp: {env_stats['avg_ambient_temp'] if env_stats['avg_ambient_temp'] is not None else 'N/A'} C\n"
        f"Maximum Ambient Temp: {env_stats['max_ambient_temp'] if env_stats['max_ambient_temp'] is not None else 'N/A'} C\n"
        f"Minimum Ambient Temp: {env_stats['min_ambient_temp'] if env_stats['min_ambient_temp'] is not None else 'N/A'} C\n"
        f"Average Humidity: {env_stats['avg_humidity'] if env_stats['avg_humidity'] is not None else 'N/A'} %\n"
        f"Maximum Humidity: {env_stats['max_humidity'] if env_stats['max_humidity'] is not None else 'N/A'} %\n"
        f"Minimum Humidity: {env_stats['min_humidity'] if env_stats['min_humidity'] is not None else 'N/A'} %\n"
        f"Viterbi quality bands: <= {VITERBI_GOOD_THRESHOLD}=STRONG, > {VITERBI_GOOD_THRESHOLD} to <= {VITERBI_FAIR_THRESHOLD}=FAIR, > {VITERBI_FAIR_THRESHOLD} and < {VITERBI_WEAK_THRESHOLD}=WEAK, else NO SIGNAL\n"
        f"Strong samples: {strong_count}\n"
        f"Fair samples: {fair_count}\n"
        f"Weak samples: {weak_count}\n"
        f"No Signal samples: {no_signal_count}\n"
    )

    attachments = [csv_path]
    if png_path:
        attachments.append(png_path)
    if env_png_path:
        attachments.append(env_png_path)

    if send_email_smtp(subject, body, attachments):
        send_telegram_graphs(
            [png_path, env_png_path],
            "GK2A Monthly SLA Analysis Report",
            month_key,
        )
        state["last_monthly_sla_sent"] = month_key
        save_state(state)
        cleanup_generated_report_files(attachments)


def send_requested_analysis_graph(month_key=None) -> bool:
    preferred_month = month_key or get_current_month_key()
    target_month = get_best_available_month_key(preferred_month)
    rows = read_month_samples(target_month)

    if not rows:
        send_telegram(
            f"<b>GK2A Analysis Request</b>\n"
            f"Month requested: <code>{preferred_month}</code>\n"
            f"Status: no SLA samples found"
        )
        return False

    csv_path = build_monthly_csv(target_month, rows)
    png_path = build_monthly_graph(target_month, rows)
    env_png_path = build_environment_graph(target_month, rows)

    viterbi_values = [r["viterbi"] for r in rows]
    signal_values = [r["signal_percent"] for r in rows]
    gain_values = [r["gain"] for r in rows if r.get("gain") is not None]
    freq_values = [r["freq"] for r in rows if r.get("freq") is not None]
    drop_values = [r["drops"] for r in rows if r.get("drops") is not None]
    strong_count = sum(1 for r in rows if r["quality"] == "STRONG")
    fair_count = sum(1 for r in rows if r["quality"] == "FAIR")
    weak_count = sum(1 for r in rows if r["quality"] == "WEAK")
    no_signal_count = sum(1 for r in rows if r["quality"] == "NO SIGNAL")
    total = len(rows)
    avg_viterbi = round(sum(viterbi_values) / total, 2) if total else 0
    avg_signal = round(sum(signal_values) / total, 2) if total else 0
    avg_gain = round(sum(gain_values) / len(gain_values), 3) if gain_values else None
    avg_freq = round(sum(freq_values) / len(freq_values), 3) if freq_values else None
    avg_drops = round(sum(drop_values) / len(drop_values), 3) if drop_values else None
    env_stats = environment_stats(rows)

    subject = f"GK2A SLA Analysis Report - {target_month}"
    body = (
        f"GK2A On-Demand SLA Analysis Report\n\n"
        f"Month used: {target_month}\n"
        f"Samples: {total}\n"
        f"Average VIT(avg): {avg_viterbi}\n"
        f"Maximum Viterbi: {max(viterbi_values) if viterbi_values else 0}\n"
        f"Minimum Viterbi: {min(viterbi_values) if viterbi_values else 0}\n"
        f"Average Signal Percentage: {avg_signal}%\n"
        f"Maximum Signal Percentage: {max(signal_values) if signal_values else 0}%\n"
        f"Minimum Signal Percentage: {min(signal_values) if signal_values else 0}%\n"
        f"Average Gain: {avg_gain if avg_gain is not None else 'N/A'}\n"
        f"Maximum Gain: {max(gain_values) if gain_values else 'N/A'}\n"
        f"Minimum Gain: {min(gain_values) if gain_values else 'N/A'}\n"
        f"Average Freq: {avg_freq if avg_freq is not None else 'N/A'}\n"
        f"Maximum Freq: {max(freq_values) if freq_values else 'N/A'}\n"
        f"Minimum Freq: {min(freq_values) if freq_values else 'N/A'}\n"
        f"Average Drops: {avg_drops if avg_drops is not None else 'N/A'}\n"
        f"Maximum Drops: {max(drop_values) if drop_values else 'N/A'}\n"
        f"Minimum Drops: {min(drop_values) if drop_values else 'N/A'}\n"
        f"Average CPU Temp: {env_stats['avg_cpu_temp'] if env_stats['avg_cpu_temp'] is not None else 'N/A'} C\n"
        f"Maximum CPU Temp: {env_stats['max_cpu_temp'] if env_stats['max_cpu_temp'] is not None else 'N/A'} C\n"
        f"Minimum CPU Temp: {env_stats['min_cpu_temp'] if env_stats['min_cpu_temp'] is not None else 'N/A'} C\n"
        f"Average Ambient Temp: {env_stats['avg_ambient_temp'] if env_stats['avg_ambient_temp'] is not None else 'N/A'} C\n"
        f"Maximum Ambient Temp: {env_stats['max_ambient_temp'] if env_stats['max_ambient_temp'] is not None else 'N/A'} C\n"
        f"Minimum Ambient Temp: {env_stats['min_ambient_temp'] if env_stats['min_ambient_temp'] is not None else 'N/A'} C\n"
        f"Average Humidity: {env_stats['avg_humidity'] if env_stats['avg_humidity'] is not None else 'N/A'} %\n"
        f"Maximum Humidity: {env_stats['max_humidity'] if env_stats['max_humidity'] is not None else 'N/A'} %\n"
        f"Minimum Humidity: {env_stats['min_humidity'] if env_stats['min_humidity'] is not None else 'N/A'} %\n"
        f"Environment graph status: {'available and attached' if env_png_path else 'no environment data found in CSV for this month'}\n"
        f"Viterbi quality bands: <= {VITERBI_GOOD_THRESHOLD}=STRONG, > {VITERBI_GOOD_THRESHOLD} to <= {VITERBI_FAIR_THRESHOLD}=FAIR, > {VITERBI_FAIR_THRESHOLD} and < {VITERBI_WEAK_THRESHOLD}=WEAK, else NO SIGNAL\n"
        f"Strong samples: {strong_count}\n"
        f"Fair samples: {fair_count}\n"
        f"Weak samples: {weak_count}\n"
        f"No Signal samples: {no_signal_count}\n"
    )

    attachments = [csv_path]
    if png_path:
        attachments.append(png_path)
    if env_png_path:
        attachments.append(env_png_path)

    if send_email_smtp(subject, body, attachments):
        graph_paths = [png_path, env_png_path]
        telegram_ok = send_telegram_graphs(
            graph_paths,
            "GK2A SLA Analysis Report",
            target_month,
        )
        if telegram_ok:
            sent_graphs = ["Viterbi/Signal"]
            if env_png_path:
                sent_graphs.append("Environment")
            send_telegram(
                f"<b>GK2A Analysis Delivery Complete</b>\n"
                f"Month used: <code>{target_month}</code>\n"
                f"Telegram graphs sent: <code>{', '.join(sent_graphs)}</code>\n"
                f"Email sent: <code>graphs + CSV</code>\n"
                f"Recipients: <code>{SMTP_TO}</code>"
            )
        else:
            send_telegram(
                f"<b>GK2A Email Sent, Telegram Graph Upload Failed</b>\n"
                f"Month used: <code>{target_month}</code>\n"
                f"Email sent: <code>graphs + CSV</code>\n"
                f"Telegram graph upload: <code>failed</code>"
            )
        return True

    attempted_graphs = ["Viterbi/Signal"]
    if env_png_path:
        attempted_graphs.append("Environment")
    send_telegram(
        f"<b>GK2A Analysis Graph Send Failed</b>\n"
        f"Month used: <code>{target_month}</code>\n"
        f"Graphs attempted: <code>{', '.join(attempted_graphs)}</code>\n"
        f"Status: email delivery failed"
    )
    return False


def notify_loss() -> None:
    host = os.uname().nodename
    send_telegram(
        f"<b>GK2A Signal Lost</b>\n"
        f"Host: <code>{host}</code>\n"
        f"Loss threshold: <code><= {LOSS_PACKET_THRESHOLD}</code>\n"
        f"Status: signal lost detected"
    )


def notify_recovered(packets: int) -> None:
    host = os.uname().nodename
    send_telegram(
        f"<b>GK2A Recovery Success</b>\n"
        f"Host: <code>{host}</code>\n"
        f"Packets: <code>{packets}</code>\n"
        f"Status: signal restored successfully"
    )


def notify_recovery_failed(reason: str) -> None:
    host = os.uname().nodename
    send_telegram(
        f"<b>GK2A Recovery Failed</b>\n"
        f"Host: <code>{host}</code>\n"
        f"Status: signal recovery failed\n"
        f"Reason: <code>{reason}</code>"
    )


def stop_child() -> None:
    global proc, sla_minute_buffer
    sla_minute_buffer = flush_sla_minute_buffer(sla_minute_buffer)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def handle_signal(signum, frame):
    log(f"[watchdog] received signal {signum}, stopping goesrecv")
    stop_child()
    sys.exit(0)


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)

GOESRECV_BIN = find_goesrecv()
GOESRECV_CONF = find_config()

if not GOESRECV_BIN:
    log("[watchdog] goesrecv binary not found")
    sys.exit(1)

if not GOESRECV_CONF:
    log("[watchdog] goesrecv.conf not found")
    sys.exit(1)

cmd = [
    GOESRECV_BIN,
    "-v",
    "-i", str(INTERVAL_SECONDS),
    "-c", GOESRECV_CONF,
]

log(f"[watchdog] starting: {' '.join(cmd)}")

proc = subprocess.Popen(
    cmd,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
)

if proc.stdout is None:
    log("[watchdog] unable to capture goesrecv output")
    sys.exit(1)

sel = selectors.DefaultSelector()
sel.register(proc.stdout, selectors.EVENT_READ)

start_time = time.time()
last_packet_seen = None
loss_streak = 0
last_packets = None
last_gain = None
last_frequency = None
last_drops = None
sla_minute_buffer = init_sla_minute_buffer()

while True:
    now = time.time()
    poll_telegram_commands()
    maybe_send_monthly_sla_report(now)
    sla_minute_buffer = flush_sla_minute_buffer_if_due(sla_minute_buffer, now)
    events = sel.select(timeout=1)

    if events:
        line = proc.stdout.readline()

        if line:
            print(line, end="", flush=True)

            m = PACKETS_RE.search(line)
            if m:
                packets = int(m.group(1))
                last_packets = packets
                last_packet_seen = now

            gain = parse_gain(line)
            if gain is not None:
                last_gain = gain

            frequency = parse_frequency(line)
            if frequency is not None:
                last_frequency = frequency

            drops = parse_drops(line)
            if drops is not None:
                last_drops = drops

            vm = VITERBI_RE.search(line)
            if vm:
                try:
                    env_snapshot = fetch_environment_snapshot()
                    sla_minute_buffer = collect_sla_minute_sample(
                        sla_minute_buffer,
                        now,
                        float(vm.group(1)),
                        last_packets,
                        last_gain,
                        last_frequency,
                        last_drops,
                        env_snapshot.get("cpu_temp"),
                        env_snapshot.get("ambient_temp"),
                        env_snapshot.get("humidity"),
                    )
                except Exception as e:
                    log(f"[sla] invalid viterbi sample skipped: {e}")

            if m:
                packets = int(m.group(1))

                if packets in STRONG_PACKETS:
                    loss_streak = 0

                    if is_pending_recovery():
                        log(f"[watchdog] recovery success: packets={packets}")
                        notify_recovered(packets)
                        clear_recovery_state()

                elif packets <= LOSS_PACKET_THRESHOLD:
                    loss_streak += 1

                    if loss_streak >= LOSS_STREAK_TRIGGER:
                        if is_pending_recovery():
                            if not is_failure_notified():
                                log("[watchdog] recovery failed: packets stayed at or below threshold after restart")
                                notify_recovery_failed(f"packets remained <= {LOSS_PACKET_THRESHOLD} after restart")
                                set_failure_notified()
                        else:
                            log(f"[watchdog] signal lost detected: packets<={LOSS_PACKET_THRESHOLD}")
                            notify_loss()
                            set_recovery_pending()

                        log(f"[watchdog] restarting due to packets<={LOSS_PACKET_THRESHOLD} for {loss_streak} check(s)")
                        stop_child()
                        sys.exit(1)

                else:
                    loss_streak = 0

    if proc.poll() is not None:
        rc = proc.returncode
        sla_minute_buffer = flush_sla_minute_buffer(sla_minute_buffer)
        log(f"[watchdog] goesrecv exited with code {rc}")

        if is_pending_recovery() and not is_failure_notified():
            notify_recovery_failed(f"goesrecv exited with code {rc}")
            set_failure_notified()

        sys.exit(rc if rc != 0 else 1)

    if last_packet_seen is None and (now - start_time) > STARTUP_TIMEOUT:
        sla_minute_buffer = flush_sla_minute_buffer(sla_minute_buffer)
        log("[watchdog] startup timeout: no packet statistics detected")

        if is_pending_recovery() and not is_failure_notified():
            notify_recovery_failed("no packet statistics detected during startup")
            set_failure_notified()

        stop_child()
        sys.exit(1)
