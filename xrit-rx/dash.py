"""

dash.py

https://github.com/sam210723/xrit-rx



Dashboard HTTP server

"""



from colorama import Fore, Back, Style

import csv

import datetime as dt

import http.server

import json

import mimetypes

import os

import re

import smtplib

import socketserver

import urllib.parse

from email.message import EmailMessage

from threading import Thread



dash_config = None

demuxer_instance = None



BASE_DIR = os.path.dirname(os.path.abspath(__file__))

HTML_DIR = os.path.join(BASE_DIR, "html")

REQUEST_LOG_FILE = os.getenv(

    "POST_PROCESS_REQUEST_LOG",

    os.path.join(BASE_DIR, "postprocess_requests.csv"),

)



SMTP_HOST = os.getenv("SMTP_HOST", "").strip()

SMTP_PORT = int(os.getenv("SMTP_PORT", "587").strip())

SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()

SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()

SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USERNAME).strip()

SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "1").strip() == "1"

POST_PROCESS_NOTIFY_TO = os.getenv("POST_PROCESS_NOTIFY_TO", "").strip()



EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")





class Dashboard:

    def __init__(self, config, demuxer):

        global dash_config

        global demuxer_instance



        dash_config = config

        demuxer_instance = demuxer



        try:

            self.socket = socketserver.TCPServer(("", int(dash_config.port)), Handler)

        except OSError as e:

            if e.errno == 10048:

                print("\n" + Fore.WHITE + Back.RED + Style.BRIGHT + "DASHBOARD NOT STARTED: PORT ALREADY IN USE")

            else:

                print(e)

            return



        # Start HTTP server thread

        self.httpd_thread = Thread()

        self.httpd_thread.name = "HTTP SERVER"

        self.httpd_thread.run = self.http_server

        self.httpd_thread.start()



    def http_server(self):

        """

        HTTP server and request handler thread

        """



        self.socket.serve_forever()



    def stop(self):

        """

        Stops the HTTP server thread

        """



        try:

            self.socket.shutdown()

        except AttributeError:

            return





def now_text():

    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")





def make_request_id():

    return "PIP-{}".format(dt.datetime.now().strftime("%Y%m%d-%H%M%S"))





def valid_email(value):

    return bool(value and EMAIL_RE.match(value.strip()))





def valid_date_range(start_date, end_date):

    try:

        start_obj = dt.datetime.strptime(start_date, "%Y-%m-%d").date()

        end_obj = dt.datetime.strptime(end_date, "%Y-%m-%d").date()

        return start_obj <= end_obj

    except Exception:

        return False





def valid_process_type(value):

    return value in {"CLUT", "Grayscale"}





def valid_timelapse(value):

    return value in {"Yes", "No"}





def append_request_log(request_id, submitted_at, start_date, end_date, email_to, purpose, process_type, timelapse, remote_addr):

    file_exists = os.path.exists(REQUEST_LOG_FILE)

    os.makedirs(os.path.dirname(REQUEST_LOG_FILE), exist_ok=True)



    with open(REQUEST_LOG_FILE, "a", newline="", encoding="utf-8") as f:

        writer = csv.DictWriter(

            f,

            fieldnames=[

                "request_id", "submitted_at", "start_date", "end_date", "email",

                "purpose", "process_type", "timelapse", "remote_addr"

            ]

        )

        if not file_exists:

            writer.writeheader()

        writer.writerow({

            "request_id": request_id,

            "submitted_at": submitted_at,

            "start_date": start_date,

            "end_date": end_date,

            "email": email_to,

            "purpose": purpose,

            "process_type": process_type,

            "timelapse": timelapse,

            "remote_addr": remote_addr,

        })





def smtp_send_message(msg):

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:

        server.ehlo()

        if SMTP_USE_TLS:

            server.starttls()

            server.ehlo()

        if SMTP_USERNAME:

            server.login(SMTP_USERNAME, SMTP_PASSWORD)

        server.send_message(msg)





def send_postprocess_admin_notification(request_id, submitted_at, start_date, end_date, requestee_email, purpose, process_type, timelapse):

    if not SMTP_HOST or not SMTP_FROM:

        raise RuntimeError("SMTP_HOST or SMTP_FROM is not configured")

    if not POST_PROCESS_NOTIFY_TO:

        raise RuntimeError("POST_PROCESS_NOTIFY_TO (admin email) is not configured")



    msg = EmailMessage()

    msg["Subject"] = "GK-2A Post Image Processing Request for Admin - {}".format(request_id)

    msg["From"] = SMTP_FROM

    msg["To"] = POST_PROCESS_NOTIFY_TO

    msg["Reply-To"] = requestee_email



    msg.set_content(

        "This is a system-generated admin notification for a post image processing request.\n\n"

        "Request ID: {request_id}\n"

        "Submitted at: {submitted_at}\n"

        "Requested date range: {start_date} to {end_date}\n"

        "Requestee email: {requestee_email}\n\n"

        "Please process this request and reply to the requestee if needed.\n".format(

            request_id=request_id,

            submitted_at=submitted_at,

            start_date=start_date,

            end_date=end_date,

            requestee_email=requestee_email,

        )

    )



    smtp_send_message(msg)





def send_postprocess_requestee_confirmation(request_id, submitted_at, start_date, end_date, requestee_email, purpose, process_type, timelapse):

    if not SMTP_HOST or not SMTP_FROM:

        raise RuntimeError("SMTP_HOST or SMTP_FROM is not configured")



    admin_text = POST_PROCESS_NOTIFY_TO if POST_PROCESS_NOTIFY_TO else "configured admin mailbox"



    msg = EmailMessage()

    msg["Subject"] = "GK-2A Request Confirmation - Sent to Admin - {}".format(request_id)

    msg["From"] = SMTP_FROM

    msg["To"] = requestee_email



    msg.set_content(

        "This is a system-generated confirmation message.\n\n"

        "Your post image processing request has been submitted successfully and sent to the admin.\n\n"

        "Request ID: {request_id}\n"

        "Submitted at: {submitted_at}\n"

        "Requested date range: {start_date} to {end_date}\n"

        "Your email: {requestee_email}\n"

        "Admin recipient: {admin_text}\n\n"

        "Please keep this email for your reference.\n".format(

            request_id=request_id,

            submitted_at=submitted_at,

            start_date=start_date,

            end_date=end_date,

            requestee_email=requestee_email,

            admin_text=admin_text,

        )

    )



    smtp_send_message(msg)





class Handler(http.server.SimpleHTTPRequestHandler):

    """

    Custom HTTP request handler

    """



    def __init__(self, request, client_address, server):

        try:

            super().__init__(request, client_address, server)

        except ConnectionResetError:

            return



    def do_GET(self):

        """

        Respond to GET requests

        """



        request_path = urllib.parse.urlparse(self.path).path

        if request_path == "/":

            request_path = "/index.html"



        try:

            if request_path.startswith("/api/") or request_path == "/api":

                content, status, mime = self.handle_api(request_path)



                self.send_response(status)

                self.send_header("Content-type", mime)

                self.end_headers()

                self.wfile.write(content)

            else:

                self.serve_local_file(request_path)

        except ConnectionAbortedError:

            return



    def do_POST(self):

        """

        Respond to POST requests

        """



        request_path = urllib.parse.urlparse(self.path).path



        try:

            if request_path == "/api/postprocess/request":

                content, status, mime = self.handle_postprocess_request()

                self.send_response(status)

                self.send_header("Content-type", mime)

                self.end_headers()

                self.wfile.write(content)

            else:

                self.send_response(404)

                self.end_headers()

        except ConnectionAbortedError:

            return



    def local_file_path(self, request_path):

        clean = request_path.lstrip("/")

        full_path = os.path.normpath(os.path.join(HTML_DIR, clean))

        html_root = os.path.abspath(HTML_DIR)

        if not full_path.startswith(html_root + os.sep) and full_path != html_root:

            return None

        return full_path



    def serve_local_file(self, request_path):

        full_path = self.local_file_path(request_path)

        if not full_path or not os.path.isfile(full_path):

            self.send_response(404)

            self.end_headers()

            return



        self.send_response(200)

        mime = mimetypes.guess_type(full_path)[0] or "application/octet-stream"

        self.send_header("Content-type", mime)

        self.end_headers()

        with open(full_path, "rb") as f:

            self.wfile.write(f.read())



    def handle_postprocess_request(self):

        content_length = int(self.headers.get("Content-Length", "0"))

        raw_body = self.rfile.read(content_length).decode("utf-8", "replace")

        form = urllib.parse.parse_qs(raw_body)



        start_date = (form.get("start_date", [""]) or [""])[0].strip()

        end_date = (form.get("end_date", [""]) or [""])[0].strip()

        email_to = (form.get("email", [""]) or [""])[0].strip()

        purpose = (form.get("purpose", [""]) or [""])[0].strip()

        process_type = (form.get("process_type", [""]) or [""])[0].strip()

        timelapse = (form.get("timelapse", [""]) or [""])[0].strip()



        if not start_date or not end_date or not email_to or not purpose or not process_type or not timelapse:

            return self.html_message(

                "Incomplete Request",

                "All fields are required: date range, recipient email, purpose, type of process, and timelapse selection.",

                400,

            )



        if not valid_email(email_to):

            return self.html_message(

                "Invalid Email",

                "The email address entered is not valid.",

                400,

            )



        if not valid_date_range(start_date, end_date):

            return self.html_message(

                "Invalid Date Range",

                "The start date must not be later than the end date.",

                400,

            )



        if not valid_process_type(process_type):

            return self.html_message(

                "Invalid Process Type",

                "Please select a valid type of process: CLUT or Grayscale.",

                400,

            )



        if not valid_timelapse(timelapse):

            return self.html_message(

                "Invalid Timelapse Selection",

                "Please select Yes or No for the timelapse video request.",

                400,

            )



        request_id = make_request_id()

        submitted_at = now_text()

        remote_addr = self.client_address[0] if self.client_address else ""



        try:

            append_request_log(request_id, submitted_at, start_date, end_date, email_to, purpose, process_type, timelapse, remote_addr)

            send_postprocess_admin_notification(request_id, submitted_at, start_date, end_date, email_to, purpose, process_type, timelapse)

            send_postprocess_requestee_confirmation(request_id, submitted_at, start_date, end_date, email_to, purpose, process_type, timelapse)

        except Exception as e:

            return self.html_message(

                "Request Saved but Email Failed",

                "The request was recorded, but the confirmation email could not be sent.<br>"

                "Reason: <code>{}</code>".format(str(e)),

                500,

            )



        success_html = """

<!DOCTYPE html>

<html>

<head>

    <title>Request Submitted</title>

    <meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>

    <style>

        body {{ font-family: Roboto, Arial, sans-serif; background:#0f172a; color:#e2e8f0; padding:30px; }}

        .card {{ max-width:720px; margin:0 auto; background:#111827; border:1px solid #334155; border-radius:16px; padding:28px; }}

        h2 {{ margin-top:0; color:#38bdf8; }}

        .row {{ margin:10px 0; }}

        .label {{ color:#94a3b8; display:block; font-size:14px; }}

        .value {{ font-size:16px; }}

        a.button {{ display:inline-block; margin-top:18px; padding:10px 16px; background:#2563eb; color:white; text-decoration:none; border-radius:10px; }}

        code {{ background:#1e293b; padding:2px 6px; border-radius:6px; }}

    </style>

</head>

<body>

    <div class="card">

        <h2>Post Image Processing Request Submitted</h2>

        <p>The request has been emailed to the admin, and a separate system-generated confirmation has been sent to the requestee email you provided.</p>



        <div class="row"><span class="label">Request ID</span><div class="value"><code>{request_id}</code></div></div>

        <div class="row"><span class="label">Submitted At</span><div class="value">{submitted_at}</div></div>

        <div class="row"><span class="label">Requested Date Range</span><div class="value">{start_date} to {end_date}</div></div>

        <div class="row"><span class="label">Purpose</span><div class="value">{purpose}</div></div>

        <div class="row"><span class="label">Type of Process</span><div class="value">{process_type}</div></div>

        <div class="row"><span class="label">Timelapse Video Requested</span><div class="value">{timelapse}</div></div>

        <div class="row"><span class="label">Recipient Email</span><div class="value">{email_to}</div></div>



        <a class="button" href="/index.html">Back to Dashboard</a>

    </div>

</body>

</html>

""".format(

            request_id=request_id,

            submitted_at=submitted_at,

            start_date=start_date,

            end_date=end_date,

            purpose=purpose,

            process_type=process_type,

            timelapse=timelapse,

            email_to=email_to,

        )

        return success_html.encode("utf-8"), 200, "text/html; charset=utf-8"



    def html_message(self, title, body, status):

        html = """

<!DOCTYPE html>

<html>

<head>

    <title>{title}</title>

    <meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>

    <style>

        body {{ font-family: Roboto, Arial, sans-serif; background:#0f172a; color:#e2e8f0; padding:30px; }}

        .card {{ max-width:720px; margin:0 auto; background:#111827; border:1px solid #334155; border-radius:16px; padding:28px; }}

        h2 {{ margin-top:0; color:#f59e0b; }}

        a.button {{ display:inline-block; margin-top:18px; padding:10px 16px; background:#2563eb; color:white; text-decoration:none; border-radius:10px; }}

        code {{ background:#1e293b; padding:2px 6px; border-radius:6px; }}

    </style>

</head>

<body>

    <div class="card">

        <h2>{title}</h2>

        <p>{body}</p>

        <a class="button" href="/request_postprocess.html">Back to Request Form</a>

    </div>

</body>

</html>

""".format(title=title, body=body)

        return html.encode("utf-8"), status, "text/html; charset=utf-8"



    def handle_api(self, path):

        """

        Handle API endpoint request

        """



        content = b""

        status = 404

        mime = "application/json"



        path = path.replace("/api", "").split("/")

        path = None if len(path) == 1 else path[1:]



        if path is None:

            content = {

                "version": dash_config.version,

                "spacecraft": dash_config.spacecraft,

                "downlink": dash_config.downlink,

                "vcid_blacklist": dash_config.blacklist,

                "output_path": dash_config.output,

                "images": dash_config.images,

                "xrit": dash_config.xrit,

                "interval": int(dash_config.interval),

            }



        elif "/".join(path).startswith(dash_config.output):

            target_path = "/".join(path)

            if os.path.isfile(target_path):

                mime = mimetypes.guess_type(target_path)[0] or "application/octet-stream"

                with open(target_path, "rb") as f:

                    content = f.read()



        elif path[0] == "current" and len(path) == 2:

            if path[1] == "vcid":

                content = {

                    "vcid": demuxer_instance.currentVCID

                }



        elif path[0] == "latest" and len(path) == 2:

            if path[1] == "image":

                content = {

                    "image": demuxer_instance.lastImage

                }

            elif path[1] == "xrit":

                content = {

                    "xrit": demuxer_instance.lastXRIT

                }

        elif path[0] == "environment":

            env = getattr(demuxer_instance, "environment", None) or {}

            content = {

                "cpu_temp": env.get("cpu_temp"),

                "ambient_temp": env.get("ambient_temp"),

                "humidity": env.get("humidity"),

                "updated": env.get("updated"),

            }



        if content != b"":

            status = 200



        if type(content) is dict:

            content = json.dumps(content, sort_keys=False).encode("utf-8")



        return content, status, mime



    def log_message(self, format, *args):

        """

        Silence HTTP server log messages

        """



        return

