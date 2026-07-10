# Goesrecv Recovery Toolkit

Watchdog and reporting script for a GK-2A `goesrecv` receiver. The script runs `goesrecv`, watches its live packet and Viterbi output, records signal-quality samples, sends Telegram alerts, generates SLA graphs, and exits with a failure code when recovery should be handled by a process supervisor such as `systemd`.

## What It Does

- Starts `goesrecv` with verbose statistics every second.
- Detects sustained signal loss when packet counts stay at or below the configured threshold.
- Marks recovery state so the next run can report whether the receiver recovered or failed.
- Sends Telegram alerts for signal loss, recovery success, recovery failure, and requested reports.
- Collects monthly SLA samples into CSV files.
- Builds Viterbi/signal-quality graphs and optional environment graphs.
- Sends monthly and on-demand SLA reports by email, with graph uploads to Telegram.
- Accepts Telegram commands for status, reports, and Raspberry Pi reboot.

## Repository File Connections

This repository contains both the watchdog and the downstream `xrit-rx` processing chain. The service files show how the pieces are expected to run together on the receiver host.

```mermaid
flowchart LR
    ENV[".env<br/>runtime secrets and settings"]
    GOSVC["goesrecv.service<br/>systemd unit"]
    XRSVC["xrit-rx.service<br/>systemd unit"]
    WATCHDOG["goesrecv-recovery.py<br/>watchdog, alerts, SLA logging"]
    GOESCONF["/home/lqy/goesrecv.conf<br/>receiver config"]
    GOESBIN["goesrecv binary<br/>/usr/local/bin or /usr/bin"]
    XRITAPP["xrit-rx/xrit-rx.py<br/>LRIT/HRIT processor"]
    XRITINI["xrit-rx/xrit-rx.ini<br/>input/output/dashboard config"]
    XRITREQ["xrit-rx/requirements.txt<br/>Python dependencies"]
    DASH["xrit-rx dashboard<br/>localhost:1695"]
    SLA["/mnt/GK2A_Received/Goesrecv_SLA_logs<br/>CSV and generated reports"]
    OUT["/mnt/GK2A_Received<br/>decoded image output"]
    DOCS["README.md and docs/goesrecv-recovery-flow.mmd<br/>GitHub documentation"]
    ARCHIVE["goesrecv-recovery.rar<br/>backup/distribution archive"]

    ENV -->|"EnvironmentFile"| GOSVC
    ENV -->|"EnvironmentFile"| XRSVC
    GOSVC -->|"ExecStart"| WATCHDOG
    WATCHDOG -->|"launches and monitors"| GOESBIN
    WATCHDOG -->|"uses"| GOESCONF
    WATCHDOG -->|"writes"| SLA
    WATCHDOG -->|"reads environment API"| DASH

    XRSVC -->|"starts after goesrecv.service"| XRITAPP
    XRITAPP -->|"loads"| XRITINI
    XRITAPP -->|"needs"| XRITREQ
    XRITINI -->|"connects to goesrecv localhost:5004"| GOESBIN
    XRITAPP -->|"serves"| DASH
    XRITAPP -->|"writes decoded products"| OUT

    DOCS -->|"documents"| WATCHDOG
    DOCS -->|"documents"| XRITAPP
    ARCHIVE -.->|"optional backup"| WATCHDOG
```

## Project Layout

| Path | Role |
| --- | --- |
| `.env` | Local runtime configuration loaded by both service files. Keep real secrets out of GitHub. |
| `goesrecv-recovery.py` | Main watchdog script. Starts `goesrecv`, monitors packet/Viterbi output, sends alerts, logs SLA data, and exits non-zero when systemd should restart it. |
| `goesrecv.service` | `systemd` service that runs `goesrecv-recovery.py` from `/home/lqy` and loads `/home/lqy/.env`. |
| `xrit-rx.service` | `systemd` service that starts after `goesrecv.service` and runs the downstream `xrit-rx` processor. |
| `xrit-rx/` | LRIT/HRIT decoding and dashboard application. It connects to `goesrecv` at `localhost:5004` based on `xrit-rx/xrit-rx.ini`. |
| `xrit-rx/xrit-rx.ini` | Configures spacecraft mode, input type, output path, `goesrecv` host/port, and dashboard port. |
| `xrit-rx/requirements.txt` | Python packages required by the `xrit-rx` processor. |
| `xrit-rx/ccsds.py`, `xrit-rx/demuxer.py`, `xrit-rx/products.py`, `xrit-rx/dash.py` | Supporting modules used by `xrit-rx/xrit-rx.py` for packet parsing, demuxing, product handling, and dashboard output. |
| `xrit-rx/EncryptionKeyMessage.bin` | Key message file referenced by `xrit-rx/xrit-rx.ini`. |
| `xrit-rx/html/`, `xrit-rx/received/`, `xrit-rx/schedule_cache/`, `xrit-rx/tools/` | Runtime/dashboard assets, received-product workspace, schedule cache, and helper tools for `xrit-rx`. |
| `docs/goesrecv-recovery-flow.mmd` | Standalone Mermaid diagram for the repository/runtime connection map. |
| `goesrecv-recovery.rar` | Optional archive copy; not required by the active runtime path. |
| `.agents/`, `.git/` | Local workspace/Git metadata. They are not part of the Raspberry Pi runtime chain. |

## Watchdog Runtime Flow

GitHub renders this Mermaid diagram directly in the README.

```mermaid
flowchart TD
    A["Start watchdog script"] --> B["Find goesrecv binary"]
    B --> C["Find goesrecv.conf"]
    C --> D["Launch goesrecv -v -i 1 -c goesrecv.conf"]
    D --> E["Read merged stdout/stderr line by line"]

    E --> F{"Line contains packets?"}
    F -->|yes| G["Update last packet count"]
    G --> H{"Packets in {7, 8}?"}
    H -->|yes| I["Clear loss streak"]
    I --> J{"Pending recovery?"}
    J -->|yes| K["Send recovery success alert and clear state"]
    J -->|no| L["Continue monitoring"]

    H -->|no| M{"Packets <= LOSS_PACKET_THRESHOLD?"}
    M -->|yes| N["Increment loss streak"]
    N --> O{"Loss streak >= 100?"}
    O -->|yes| P{"Already pending recovery?"}
    P -->|no| Q["Send signal lost alert and mark pending recovery"]
    P -->|yes| R["Send recovery failed alert once"]
    Q --> S["Stop goesrecv and exit 1"]
    R --> S
    O -->|no| L
    M -->|no| T["Reset loss streak"]
    T --> L

    E --> U{"Line contains Viterbi?"}
    U -->|yes| V["Fetch cached environment data"]
    V --> W["Buffer sample by minute"]
    W --> X["Append SLA CSV row"]

    A --> Y["Poll Telegram commands"]
    Y --> Z{"/status, /sendgraph, /reboot?"}
    Z --> AA["Send status, build reports, or reboot host"]

    A --> AB["Monthly SLA check"]
    AB --> AC{"Day 1-7 and previous month not sent?"}
    AC -->|yes| AD["Build CSV and PNG graphs"]
    AD --> AE["Email report and send graphs to Telegram"]

    D --> AF{"goesrecv exits or startup timeout?"}
    AF -->|yes| AG["Flush SLA buffer, notify failure if needed, exit non-zero"]
```

## Runtime Requirements

- Linux host, typically Raspberry Pi.
- Python 3.8 or newer.
- Installed `goesrecv` binary at one of:
  - `/usr/local/bin/goesrecv`
  - `/usr/bin/goesrecv`
  - any executable found in `PATH`
- `goesrecv.conf` at one of:
  - `/home/lqy/goesrecv.conf`
  - `~/goesrecv.conf`
- Optional Python package for graph generation:
  - `matplotlib`
- Optional Raspberry Pi command for local CPU temperature:
  - `vcgencmd`

## Important Paths

The script is currently tailored for user `lqy` and this storage layout:

| Purpose | Path |
| --- | --- |
| Recovery state | `/home/lqy/.goesrecv-watchdog-state.json` |
| Telegram update offset | `/home/lqy/.goesrecv-telegram-offset` |
| SLA root directory | `/mnt/GK2A_Received/Goesrecv_SLA_logs` |
| Raw SLA CSV | `/mnt/GK2A_Received/Goesrecv_SLA_logs/gk2a_viterbi_signal_samples.csv` |
| Generated reports | `/mnt/GK2A_Received/Goesrecv_SLA_logs/reports` |

If your Linux username or mounted storage differs, update these constants near the top of `goesrecv-recovery.py`.

## Installation

Clone or copy the project onto the receiver host:

```bash
git clone https://github.com/<your-user>/<your-repo>.git
cd <your-repo>
```

Install the optional graph dependency:

```bash
python3 -m pip install matplotlib
```

Make the script executable:

```bash
chmod +x goesrecv-recovery.py
```

Create the SLA output directory if needed:

```bash
sudo mkdir -p /mnt/GK2A_Received/Goesrecv_SLA_logs/reports
sudo chown -R "$USER:$USER" /mnt/GK2A_Received/Goesrecv_SLA_logs
```

## Configuration

Configuration is done through environment variables.

| Variable | Default | Description |
| --- | --- | --- |
| `LOSS_PACKET_THRESHOLD` | `0` | Packet value considered signal loss. |
| `SLA_SAMPLE_PERIOD_SECONDS` | `60` | SLA aggregation window in seconds. |
| `TELEGRAM_BOT_TOKEN` | empty | Telegram bot token. Required for Telegram alerts and commands. |
| `TELEGRAM_CHAT_ID` | empty | Authorized Telegram chat ID. |
| `ENVIRONMENT_API_URLS` | `http://127.0.0.1:1695/api/environment,http://127.0.0.1:1692/api/environment,http://127.0.0.1:9000/api/environment` | Comma-separated environment telemetry endpoints. |
| `ENVIRONMENT_API_TIMEOUT` | `5` | Timeout for environment API calls. |
| `ENVIRONMENT_CACHE_TTL` | `30` | Seconds to cache environment readings. |
| `VITERBI_GOOD_THRESHOLD` | `25` | Viterbi value mapped to strong/100% signal. |
| `VITERBI_FAIR_THRESHOLD` | `100` | Upper bound for fair quality. |
| `VITERBI_WEAK_THRESHOLD` | `500` | Viterbi value mapped to no signal/0%. |
| `SMTP_HOST` | empty | SMTP server hostname. Required for email reports. |
| `SMTP_PORT` | `587` | SMTP server port. |
| `SMTP_USERNAME` | empty | SMTP login username. |
| `SMTP_PASSWORD` | empty | SMTP login password. |
| `SMTP_FROM` | `SMTP_USERNAME` | Sender address. |
| `SMTP_TO` | empty | Comma-separated report recipients. |
| `SMTP_USE_TLS` | `1` | Use STARTTLS when set to `1`. |

Example:

```bash
export TELEGRAM_BOT_TOKEN="123456:bot-token"
export TELEGRAM_CHAT_ID="123456789"
export SMTP_HOST="smtp.gmail.com"
export SMTP_PORT="587"
export SMTP_USERNAME="receiver@example.com"
export SMTP_PASSWORD="app-password"
export SMTP_FROM="receiver@example.com"
export SMTP_TO="operator@example.com"
python3 ./goesrecv-recovery.py
```

## Telegram Commands

Only messages from `TELEGRAM_CHAT_ID` are accepted.

| Command | Action |
| --- | --- |
| `/help` | Show available commands. |
| `/status` | Show pending recovery and failure notification state. |
| `/sendgraph` | Build and email the current/best available SLA report, then send graphs to Telegram. |
| `/analysis` | Same as `/sendgraph`. |
| `/analysis_graph` | Same as `/sendgraph`. |
| `/reboot` | Send confirmation and run `sudo /sbin/reboot`. |

## Recovery Logic

The script treats packets `7` and `8` as strong signal. If packet readings stay at or below `LOSS_PACKET_THRESHOLD` for `100` checks, the script:

1. Sends a signal-loss alert if this is the first failure.
2. Saves `pending_recovery=true`.
3. Stops the child `goesrecv` process.
4. Exits with status `1`.

On the next run, if packets return to `7` or `8`, the script sends a recovery-success alert and clears recovery state. If the signal remains lost, exits unexpectedly, or produces no packet stats during startup, it sends one recovery-failed alert.

## Running With systemd

The script is designed to exit non-zero so `systemd` can restart it.

This repository already includes `goesrecv.service`, which runs the watchdog from `/home/lqy/goesrecv-recovery.py` and loads `/home/lqy/.env`:

```ini
[Unit]
Description=goesrecv reception chain for GEO-KOMPSAT-2A with SDR packet detection, recovery, and Telegram notification
Documentation=https://pietern.github.io/goestools/
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=lqy
WorkingDirectory=/home/lqy
EnvironmentFile=-/home/lqy/.env
ExecStartPre=/usr/bin/test -x /usr/local/bin/goesrecv
ExecStartPre=/usr/bin/test -f /home/lqy/goesrecv.conf
ExecStart=/usr/bin/python3 /home/lqy/goesrecv-recovery.py
Restart=always
RestartSec=30
Nice=-5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=goesrecv-gk2a

[Install]
WantedBy=multi-user.target
```

The repository also includes `xrit-rx.service`, which waits for `goesrecv.service` and runs `/home/lqy/xrit-rx/xrit-rx.py`. Install both service files on the receiver host:

```bash
sudo cp goesrecv.service /etc/systemd/system/goesrecv.service
sudo cp xrit-rx.service /etc/systemd/system/xrit-rx.service
sudo systemctl daemon-reload
sudo systemctl enable --now goesrecv.service
sudo systemctl enable --now xrit-rx.service
sudo journalctl -u goesrecv.service -u xrit-rx.service -f
```

## SLA Reports

Raw SLA rows are appended to:

```text
/mnt/GK2A_Received/Goesrecv_SLA_logs/gk2a_viterbi_signal_samples.csv
```

Each row includes timestamp, month key, Viterbi average, computed signal percentage, packets, gain, frequency, drops, quality band, CPU temperature, ambient temperature, and humidity.

During days 1-7 of each month, the script sends the previous month report once. Reports include:

- Monthly CSV export.
- Viterbi error vs signal quality PNG graph.
- Optional environment PNG graph when temperature or humidity samples exist.

## Environment Telemetry

The script can enrich SLA samples with:

- `cpu_temp`
- `ambient_temp`
- `humidity`

It checks each URL in `ENVIRONMENT_API_URLS` for a JSON payload with those keys. If no API provides `cpu_temp`, it tries `vcgencmd measure_temp` locally.

Example environment API response:

```json
{
  "cpu_temp": 48.2,
  "ambient_temp": 31.4,
  "humidity": 64.5
}
```

## Notes For GitHub Users

- Do not commit real Telegram tokens, SMTP passwords, or chat IDs.
- Treat `.env` as local-only deployment configuration. If this repository is pushed to GitHub, add `.env` to `.gitignore` or replace it with a sanitized `.env.example`.
- Prefer setting secrets in `systemd` environment files or your deployment secret manager.
- This script is Linux/Raspberry Pi oriented and uses `os.uname`, `/sbin/reboot`, and optional `vcgencmd`.
- The included `.rar` archive is not required to run the Python script unless you use it as a distribution backup.
# GK2A-Goesrecv-Recovery-Toolkit
# GK2A-Goesrecv-Recovery-Toolkit
# DV4LQY-GK2A_Sat-Goesrecv-Recovery-Toolkit
