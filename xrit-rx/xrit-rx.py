"""

xrit-rx.py

https://github.com/sam210723/xrit-rx



Frontend for CCSDS demultiplexer and image generator

"""

from time import time
import logging
import sys
import os
import threading


import ast

from argparse import ArgumentParser

from collections import namedtuple

import colorama

from colorama import Fore, Back, Style

from configparser import ConfigParser, NoOptionError, NoSectionError

from os import mkdir, path

import socket
import subprocess

from time import time, sleep
import urllib.parse
import urllib.request


from demuxer import Demuxer

import ccsds as CCSDS

from dash import Dashboard





# Globals

args = None             # Parsed CLI arguments

config = None           # Config parser object

stime = None            # Processing start time

source = None           # Input source type

spacecraft = None       # Spacecraft name

downlink = None         # Downlink type (LRIT/HRIT)

output = None           # Output path root

output_images = None    # Flag for saving Images to disk

output_xrit = None      # Flag for saving xRIT files to disk

blacklist = []          # VCID blacklist

packetf = None          # Packet file object

keypath = None          # Decryption key file path

keys = {}               # Decryption keys

sck = None              # TCP/UDP socket object

buflen = 892            # Input buffer length (1 VCDU)

demux = None            # Demuxer class object

dash = None             # Dashboard class object

dashe = None            # Dashboard enabled flag

dashp = None            # Dashboard HTTP port

dashi = None            # Dashboard refresh interval (sec)

ver = "1.3.1"           # xrit-rx version

# Environment monitoring for dashboard
env_last_read = 0
env_interval = 5      # seconds

# Telegram monitoring / notifications
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
XRIT_MONITORING_ENABLED = os.getenv("XRIT_MONITORING_ENABLED", "1").strip() == "1"
XRIT_PACKET_STALL_SECONDS = int(os.getenv("XRIT_PACKET_STALL_SECONDS", "120").strip())
XRIT_MONITOR_POLL_SECONDS = int(os.getenv("XRIT_MONITOR_POLL_SECONDS", "5").strip())
XRIT_RECONNECT_DELAY_SECONDS = int(os.getenv("XRIT_RECONNECT_DELAY_SECONDS", "10").strip())
XRIT_RESTART_ON_STALL = os.getenv("XRIT_RESTART_ON_STALL", "1").strip() == "1"
XRIT_STALL_EXIT_CODE = int(os.getenv("XRIT_STALL_EXIT_CODE", "1").strip())

monitor_state = {
    "last_packet_ts": 0.0,
    "packet_count": 0,
    "stall_notified": False,
    "startup_notified": False,
}
monitor_lock = threading.Lock()

def get_cpu_temperature():
    try:
        out = subprocess.check_output(["/usr/bin/vcgencmd", "measure_temp"]).decode().strip()
        value = out.split("=")[1].split("'")[0]
        return round(float(value), 1)
    except Exception:
        return None


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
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
        logging.exception("Telegram send failed: %s", e)


def notify_monitoring_event(title, status, details=None):
    host = os.uname().nodename
    parts = [
        f"<b>{title}</b>",
        f"Host: <code>{host}</code>",
        f"Source: <code>{source or 'UNKNOWN'}</code>",
        f"Downlink: <code>{downlink or 'UNKNOWN'}</code>",
        f"Status: {status}",
    ]
    if details:
        parts.append(f"Details: <code>{details}</code>")
    send_telegram("\n".join(parts))


def mark_packet_activity():
    now = time()
    recovered = False

    with monitor_lock:
        if monitor_state["stall_notified"]:
            recovered = True
            monitor_state["stall_notified"] = False

        monitor_state["last_packet_ts"] = now
        monitor_state["packet_count"] += 1

    if recovered:
        notify_monitoring_event(
            "XRIT-RX Packet Recovery",
            "packet flow restored",
            f"packet_count={monitor_state['packet_count']}"
        )


def restart_due_to_stall(age):
    logging.error(
        "XRIT-RX stall detected: no packet activity for %ss; exiting for service restart",
        int(age)
    )

    try:
        send_telegram(
            f"<b>XRIT-RX Packet Stall Restart</b>\n"
            f"Host: <code>{os.uname().nodename}</code>\n"
            f"Source: <code>{source or 'UNKNOWN'}</code>\n"
            f"Downlink: <code>{downlink or 'UNKNOWN'}</code>\n"
            f"Status: exiting for automatic restart\n"
            f"Details: <code>last_packet_age={int(age)}s</code>"
        )
        sleep(2)
    except Exception:
        pass

    os._exit(XRIT_STALL_EXIT_CODE)


def packet_monitor_loop():
    while True:
        try:
            if XRIT_MONITORING_ENABLED and source != "FILE":
                with monitor_lock:
                    last_packet_ts = monitor_state["last_packet_ts"]
                    stall_notified = monitor_state["stall_notified"]

                if last_packet_ts > 0 and not stall_notified:
                    age = time() - last_packet_ts
                    if age >= XRIT_PACKET_STALL_SECONDS:
                        notify_monitoring_event(
                            "XRIT-RX Packet Stall",
                            "no packet activity detected",
                            f"last_packet_age={int(age)}s"
                        )
                        with monitor_lock:
                            monitor_state["stall_notified"] = True

                        if XRIT_RESTART_ON_STALL:
                            restart_due_to_stall(age)
        except Exception as e:
            logging.exception("packet monitor loop failed: %s", e)

        sleep(XRIT_MONITOR_POLL_SECONDS)


def start_packet_monitoring():
    if not XRIT_MONITORING_ENABLED or source == "FILE":
        return

    with monitor_lock:
        monitor_state["last_packet_ts"] = time()

    t = threading.Thread(target=packet_monitor_loop, name="xrit_packet_monitor", daemon=True)
    t.start()

    with monitor_lock:
        if monitor_state["startup_notified"]:
            return
        monitor_state["startup_notified"] = True

    notify_monitoring_event(
        "XRIT-RX Monitoring Started",
        "monitoring enabled",
        f"stall_threshold={XRIT_PACKET_STALL_SECONDS}s"
    )


def notify_input_loss(input_name, details=None):
    if not XRIT_MONITORING_ENABLED:
        return
    notify_monitoring_event(
        "XRIT-RX Input Lost",
        f"connection lost to {input_name}",
        details
    )


def notify_input_connected(input_name, details=None):
    if not XRIT_MONITORING_ENABLED:
        return

    notify_monitoring_event(
        "XRIT-RX Input Connected",
        f"connected to {input_name}",
        details
    )


def get_input_addr():

    if source == "GOESRECV":
        return (config.get('goesrecv', 'ip'), int(config.get('goesrecv', 'vchan')))
    elif source == "OSP":
        return (config.get('osp', 'ip'), int(config.get('osp', 'vchan')))
    elif source == "UDP":
        return (config.get('udp', 'ip'), int(config.get('udp', 'vchan')))
    return None


def reconnect_input(input_name, use_nanomsg=False):
    global sck

    addr = get_input_addr()
    if addr is None:
        logging.error("Reconnect requested but no address is available for source=%s", source)
        return False

    while True:
        try:
            try:
                if sck is not None:
                    sck.close()
            except Exception:
                pass

            sck = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

            print(
                Fore.YELLOW + Style.BRIGHT +
                "RECONNECTING TO {} ({}:{})...".format(input_name, addr[0], addr[1]),
                end=''
            )

            if not connect_socket(addr, fatal=False):
                raise ConnectionError("socket connect failed")

            if use_nanomsg and not nanomsg_init(fatal=False):
                raise ConnectionError("nanomsg init failed")

            with monitor_lock:
                monitor_state["last_packet_ts"] = time()
                monitor_state["stall_notified"] = False

            print(Fore.GREEN + Style.BRIGHT + "RECOVERED")
            notify_input_connected(input_name, "{}:{} reconnect ok".format(addr[0], addr[1]))
            return True

        except Exception as e:
            logging.exception("Reconnect to %s failed: %s", input_name, e)
            sleep(XRIT_RECONNECT_DELAY_SECONDS)


try:
    import board
    import adafruit_dht
except Exception as e:
    board = None
    adafruit_dht = None
    logging.exception("DHT libraries not available: %s", e)

# optional config
DHT_ENABLED = True
DHT_TYPE = "DHT11"   # "DHT11" or "DHT22"
DHT_PIN = 4          # BCM GPIO pin

_dht_device = None

# Keep last valid DHT values to avoid N/A on transient read failures
last_good_ambient_temp = None
last_good_humidity = None

def _get_board_pin(bcm_pin):
    """Convert BCM pin number like 4 -> board.D4."""
    if board is None:
        return None
    return getattr(board, f"D{int(bcm_pin)}", None)


def init_dht_sensor():
    """Initialise the DHT sensor once and reuse it."""
    global _dht_device

    if not DHT_ENABLED:
        logging.warning("DHT DIAG disabled")
        return None

    if board is None or adafruit_dht is None:
        logging.warning("DHT DIAG libraries unavailable: board=%s adafruit_dht=%s", board, adafruit_dht)
        return None

    if _dht_device is not None:
        return _dht_device

    try:
        board_pin = _get_board_pin(DHT_PIN)
        if board_pin is None:
            logging.error("Unsupported BCM pin for DHT sensor: %s", DHT_PIN)
            return None

        sensor_class = adafruit_dht.DHT22 if DHT_TYPE.upper() == "DHT22" else adafruit_dht.DHT11

        # use_pulseio=False is commonly needed on Raspberry Pi/Linux SBCs
        _dht_device = sensor_class(board_pin, use_pulseio=False)
        return _dht_device

    except Exception as e:
        logging.exception("Failed to initialise DHT sensor: %s", e)
        _dht_device = None
        return None
    

try:
    import board
    import adafruit_dht
    from adafruit_platformdetect import Detector

    logging.warning("DHT DIAG python executable: %s", sys.executable)
    logging.warning("DHT DIAG board module path: %s", getattr(board, "__file__", "built-in"))
    logging.warning("DHT DIAG adafruit_dht module path: %s", getattr(adafruit_dht, "__file__", "built-in"))

    d = Detector()
    logging.warning("DHT DIAG detected chip=%s board=%s model=%s",
                    d.chip.id, d.board.id, d.get_device_model())

except Exception as e:
    logging.exception("DHT DIAG import/init failed: %s", e)
    board = None
    adafruit_dht = None

def get_dht_reading():
    """Read ambient temperature and humidity from DHT sensor.
    Keep last good values to prevent dashboard N/A on transient failures.
    """
    global _dht_device
    global last_good_ambient_temp
    global last_good_humidity

    if not DHT_ENABLED:
        return last_good_ambient_temp, last_good_humidity

    sensor = init_dht_sensor()
    if sensor is None:
        return last_good_ambient_temp, last_good_humidity

    try:
        temperature = sensor.temperature
        humidity = sensor.humidity

        if temperature is not None:
            temperature = round(float(temperature), 1)
            last_good_ambient_temp = temperature

        if humidity is not None:
            humidity = round(float(humidity), 1)
            last_good_humidity = humidity

        return last_good_ambient_temp, last_good_humidity

    except RuntimeError as e:
        logging.warning("DHT transient read error: %s", e)
        return last_good_ambient_temp, last_good_humidity

    except Exception as e:
        logging.exception("DHT fatal read error: %s", e)
        try:
            if _dht_device is not None:
                _dht_device.exit()
        except Exception:
            pass
        _dht_device = None
        return last_good_ambient_temp, last_good_humidity   

def diagnose_dht_once():
    try:
        from adafruit_platformdetect import Detector
        import board
        import adafruit_dht
        logging.warning("DHT DIAG python=%s", sys.executable)
        logging.warning("DHT DIAG board path=%s", getattr(board, "__file__", "built-in"))
        logging.warning("DHT DIAG dht path=%s", getattr(adafruit_dht, "__file__", "built-in"))
        d = Detector()
        logging.warning("DHT DIAG chip=%s board=%s model=%s",
                        d.chip.id, d.board.id, d.get_device_model())
    except Exception as e:
        logging.exception("DHT DIAG failed: %s", e)

def read_environment():
    """Return live environment data for the dashboard."""
    ambient_temp, humidity = get_dht_reading()
    return {
        "cpu_temp": get_cpu_temperature(),
        "ambient_temp": ambient_temp,
        "humidity": humidity,
        "updated": round(time(), 1)
    }

def init_environment_state():
    """Initialise shared environment state on the demux object."""
    global demux
    global last_good_ambient_temp
    global last_good_humidity

    demux.environment = {
        "cpu_temp": get_cpu_temperature(),
        "ambient_temp": last_good_ambient_temp,
        "humidity": last_good_humidity,
        "updated": round(time(), 1)
    }


def update_environment():
    """Refresh shared environment state for the dashboard/API."""
    global demux
    if demux is not None:
        demux.environment = read_environment()



def init():

    print("┌──────────────────────────────────────────────┐")

    print("│                   xrit-rx                    │")

    print("│         LRIT/HRIT Downlink Processor         │")

    print("├──────────────────────────────────────────────┤")

    print("│     @sam210723         vksdr.com/xrit-rx     │")

    print("└──────────────────────────────────────────────┘\n")

    

    global args

    global config

    global stime

    global output

    global demux

    global dash



    # Initialise Colorama

    colorama.init(autoreset=True)



    # Handle arguments and config file

    args = parse_args()

    config = parse_config(args.config)

    print_config()



    # Configure directories and input source

    dirs()

    config_input()



    # Load decryption keys

    load_keys()



    # Create demuxer instance

    demux_config = namedtuple('demux_config', 'spacecraft downlink verbose dump output images xrit blacklist keys')

    output += "/" + downlink + "/"

    demux = Demuxer(
    demux_config(
        spacecraft,
        downlink,
        args.v,
        args.dump,
        output,
        output_images,
        output_xrit,
        blacklist,
        keys
        )
    )
        
    init_environment_state()
    diagnose_dht_once()
    update_environment()
    start_packet_monitoring()



    # Start dashboard server

    if dashe:

        dash_config = namedtuple('dash_config', 'port interval spacecraft downlink output images xrit blacklist version')

        dash = Dashboard(

            dash_config(

                dashp,

                dashi,

                spacecraft,

                downlink,

                output,

                output_images,

                output_xrit,

                blacklist,

                ver

            ),

            demux

        )



    # Check demuxer thread is ready

    if not demux.coreReady:

        print(Fore.WHITE + Back.RED + Style.BRIGHT + "DEMUXER CORE THREAD FAILED TO START")

        exit()



    print("──────────────────────────────────────────────────────────────────────────────────\n")



    # Get processing start time

    stime = time()



    # Enter main loop

    loop()



def loop():
    """
    Handles data from the selected input source
    """
    global demux
    global source
    global sck
    global buflen
    global env_last_read

    while True:
        now_env = time()
        if now_env - env_last_read >= env_interval:
            update_environment()
            env_last_read = now_env

        if source == "GOESRECV":
            try:
                data = sck.recv(buflen + 8)

                # Empty read means peer closed the socket
                if not data:
                    raise ConnectionResetError("empty read from GOESRECV")

            except (ConnectionResetError, BrokenPipeError, OSError, socket.error) as e:
                print(Fore.WHITE + Back.RED + Style.BRIGHT + "LOST CONNECTION TO GOESRECV")
                notify_input_loss("GOESRECV", str(e))
                reconnect_input("GOESRECV", use_nanomsg=True)
                continue

            if len(data) == buflen + 8:
                mark_packet_activity()
                demux.push(data[8:])


        elif source == "OSP":

            try:

                data = sck.recv(buflen)

            except ConnectionResetError:

                print(Fore.WHITE + Back.RED + Style.BRIGHT + "LOST CONNECTION TO OPEN SATELLITE PROJECT")
                notify_input_loss("OSP")

                safe_stop()

            

            if data:
                mark_packet_activity()
                demux.push(data)

        

        elif source == "UDP":

            try:

                data, address = sck.recvfrom(buflen)

            except Exception as e:

                print(e)
                notify_input_loss("UDP", str(e))

                safe_stop()

            

            if data:
                mark_packet_activity()
                demux.push(data)



        elif source == "FILE":

            global packetf

            global stime



            if not packetf.closed:

                # Read VCDU from file

                data = packetf.read(buflen)



                # No more data to read from file

                if data == b'':

                    #print("INPUT FILE LOADED")

                    packetf.close()



                    # Append single fill VCDU (VCID 63)

                    # Triggers TP_File processing inside channel handlers

                    demux.push(b'\x70\xFF\x00\x00\x00\x00')



                    continue

                

                # Push VCDU to demuxer

                mark_packet_activity()
                demux.push(data)

            else:

                # Demuxer has all VCDUs from file, wait for processing

                if demux.complete():

                    runTime = round(time() - stime, 3)

                    print("\nFINISHED PROCESSING FILE ({}s)".format(runTime))

                    safe_stop()

                else:

                    # Limit loop speed when waiting for demuxer to finish processing

                    sleep(0.5)





def config_input():

    """

    Configures the selected input source

    """



    global source

    global sck



    if source == "GOESRECV":

        sck = socket.socket(socket.AF_INET, socket.SOCK_STREAM)



        ip = config.get('goesrecv', 'ip')

        port = int(config.get('goesrecv', 'vchan'))

        addr = (ip, port)



        print("Connecting to goesrecv ({})...".format(ip), end='')

        connected = connect_socket(addr, fatal=False)

        if connected:
            if nanomsg_init(fatal=False):
                notify_input_connected("GOESRECV", "{}:{} initial connect ok".format(ip, port))
            else:
                reconnect_input("GOESRECV", use_nanomsg=True)
        else:
            reconnect_input("GOESRECV", use_nanomsg=True)

    

    elif source == "OSP":

        sck = socket.socket(socket.AF_INET, socket.SOCK_STREAM)



        ip = config.get('osp', 'ip')

        port = int(config.get('osp', 'vchan'))

        addr = (ip, port)



        print("Connecting to Open Satellite Project ({})...".format(ip), end='')

        connect_socket(addr)

    

    elif source == "UDP":

        sck = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)



        ip = config.get('udp', 'ip')

        port = int(config.get('udp', 'vchan'))

        addr = (ip, port)

        

        print("Binding UDP socket ({}:{})...".format(ip, port), end='')

        try:

            sck.bind(addr)

            print(Fore.GREEN + Style.BRIGHT + "SUCCESS")

        except socket.error as e:

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "FAILED")

            print(e)

            safe_stop()



    elif source == "FILE":

        global packetf



        # Check VCDU file exists

        if not path.exists(args.file):

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "INPUT FILE DOES NOT EXIST")

            safe_stop()

        

        packetf = open(args.file, 'rb')

        print(Fore.GREEN + Style.BRIGHT + "OPENED PACKET FILE")



    else:

        print(Fore.WHITE + Back.RED + Style.BRIGHT + "UNKNOWN INPUT MODE: \"{}\"".format(source))

        safe_stop()





def connect_socket(addr, fatal=True):

    """

    Connects TCP socket to address and handle exceptions

    """

    global sck

    try:

        sck.connect(addr)

        print(Fore.GREEN + Style.BRIGHT + "CONNECTED")
        return True

    except socket.error as e:

        if getattr(e, "errno", None) == 10061:

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "CONNECTION REFUSED")

        else:

            print(e)

        if fatal:
            safe_stop()
        return False


def nanomsg_init(fatal=True):

    """

    Sets up nanomsg publisher in goesrecv to send VCDUs over TCP

    """



    global sck

    try:

        sck.send(b'\x00\x53\x50\x00\x00\x21\x00\x00')

        nmres = sck.recv(8)



        # Check nanomsg response

        if nmres != b'\x00\x53\x50\x00\x00\x20\x00\x00':

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "  ERROR CONFIGURING NANOMSG (BAD RESPONSE)")
            notify_input_loss("GOESRECV", "nanomsg bad response")

            if fatal:
                safe_stop()
            return False

        return True

    except Exception as e:
        logging.exception("nanomsg init failed: %s", e)
        notify_input_loss("GOESRECV", "nanomsg init exception")

        if fatal:
            safe_stop()
        return False


def dirs():

    """

    Configures directories for demuxed files

    """



    global downlink

    global output



    absp = path.abspath(output)

    

    # Create output directory if it doesn't exist already

    if not path.isdir(absp):

        try:

            mkdir(absp)

        except OSError as e:

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "ERROR CREATING OUTPUT FOLDERS\n{}".format(e))

            safe_stop()

    

    if not path.isdir(absp + "/" + downlink + "/"):

        try:

            mkdir(absp + "/" + downlink + "/")



            print(Fore.GREEN + Style.BRIGHT + "CREATED OUTPUT FOLDERS")

        except OSError as e:

            print(Fore.WHITE + Back.RED + Style.BRIGHT + "ERROR CREATING OUTPUT FOLDERS\n{}".format(e))

            safe_stop()





def load_keys():

    """

    Loads key file and parses keys

    """



    global keypath

    global keys

    global output_images

    global output_xrit



    # Check key file exists

    if not path.exists(keypath):

        print(Fore.WHITE + Back.RED + Style.BRIGHT + "KEY FILE NOT FOUND: ONLY ENCRYPTED XRIT FILES WILL BE SAVED")

        

        # Only output xRIT files

        output_images = False

        output_xrit = True

        

        return False



    # Load key file

    keyf = open(keypath, mode='rb')

    fbytes = keyf.read()



    # Parse key count

    count = int.from_bytes(fbytes[:2], byteorder='big')



    # Parse keys

    for i in range(count):

        offset = (i * 10) + 2

        index = fbytes[offset : offset + 2]

        key = fbytes[offset + 2 : offset + 10]



        '''

        # Print keys

        i = hex(int.from_bytes(index, byteorder='big')).upper()[2:]

        k = hex(int.from_bytes(key, byteorder='big')).upper()[2:]

        print("{}: {}".format(i, k))

        '''



        # Add key to dictionary

        keys[index] = key



    print(Fore.GREEN + Style.BRIGHT + "DECRYPTION KEYS LOADED")

    return True





def parse_args():

    """

    Parses command line arguments

    """

    

    argp = ArgumentParser()

    argp.description = "Frontend for CCSDS demultiplexer"

    argp.add_argument("--config", action="store", help="Configuration file path (.ini)", default="xrit-rx.ini")

    argp.add_argument("--file", action="store", help="Path to VCDU packet file", default=None)

    argp.add_argument("-v", action="store_true", help="Enable verbose console output (only useful for debugging)", default=False)

    argp.add_argument("--dump", action="store", help="Dump VCDUs (except fill) to file (only useful for debugging)", default=None)



    return argp.parse_args()





def parse_config(path):

    """

    Parses configuration file

    """



    global source

    global spacecraft

    global downlink

    global output

    global output_images

    global output_xrit

    global blacklist

    global keypath

    global dashe

    global dashp

    global dashi



    cfgp = ConfigParser()

    cfgp.read(path)



    if args.file == None:

        source = cfgp.get('rx', 'input').upper()

    else:

        source = "FILE"

    

    try:

        spacecraft = cfgp.get('rx', 'spacecraft').upper()

        downlink = cfgp.get('rx', 'mode').upper()

        output = cfgp.get('output', 'path')

        output_images = cfgp.getboolean('output', 'images')

        output_xrit = cfgp.getboolean('output', 'xrit')

        bl = cfgp.get('output', 'channel_blacklist')

        keypath = cfgp.get('rx', 'keys')

        dashe = cfgp.getboolean('dashboard', 'enabled')

        dashp = cfgp.get('dashboard', 'port')

        dashi = round((float(cfgp.get('dashboard', 'interval'))), 1)

    except (NoSectionError, NoOptionError) as e:

        print(Fore.WHITE + Back.RED + Style.BRIGHT + "ERROR PARSING CONFIG FILE: " + str(e).upper())

        safe_stop()



    # Limit dashboard refresh interval

    if dashi < 1: dashi = 1



    # If VCID blacklist is not empty

    if bl != "":

        # Parse blacklist string into int or list

        blacklist = ast.literal_eval(bl)



        # If parsed into int, wrap int in list

        if type(blacklist) == int: blacklist = [blacklist]



    return cfgp





def print_config():

    """

    Prints configuration information

    """



    print("SPACECRAFT:       {}".format(spacecraft))



    if downlink == "LRIT":

        rate = "64 kbps"

    elif downlink == "HRIT":

        rate = "3 Mbps"

    print("DOWNLINK:         {} ({})".format(downlink, rate))



    if source == "GOESRECV":

        s = "goesrecv (github.com/sam210723/goestools)"

    elif source == "OSP":

        s = "Open Satellite Project (github.com/opensatelliteproject/xritdemod)"

    elif source == "FILE":

        s = "File ({})".format(args.file)

    else:

        s = "UNKNOWN"



    print("INPUT SOURCE:     {}".format(s))

    

    absp = path.abspath(output)

    absp = absp[0].upper() + absp[1:]  # Fix lowercase drive letter

    print("OUTPUT PATH:      {}".format(absp))



    if (len(blacklist) == 0):

        print("IGNORED VCIDs:    None")

    else:

        blacklist_str = ""

        for i, c in enumerate(blacklist):

            if i > 0: blacklist_str += ", "

            blacklist_str += "{} ({})".format(c, CCSDS.VCDU.get_VC(None, int(c)))

        

        print("IGNORED VCIDs:    {}".format(blacklist_str))

    

    print("KEY FILE:         {}".format(keypath))

    

    if dashe:

        print("DASHBOARD:        ENABLED (port {})".format(dashp))

    else:

        print("DASHBOARD:        DISABLED")

    

    print("VERSION:          {}\n".format(ver))

    

    if args.dump:

        print(Fore.GREEN + Style.BRIGHT + "WRITING PACKETS TO: \"{}\"".format(args.dump))





def safe_stop(message=True):

    """

    Safely kill threads and exit

    """



    if demux != None: demux.stop()

    if dash != None: dash.stop()



    if message: print("\nExiting...")

    exit()





try:

    init()

except KeyboardInterrupt:

    safe_stop()

