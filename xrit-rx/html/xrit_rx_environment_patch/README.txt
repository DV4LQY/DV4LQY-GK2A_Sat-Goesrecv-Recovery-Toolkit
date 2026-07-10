Patched xrit-rx.py for dashboard environment support

What changed:
- Adds CPU temperature reading via vcgencmd
- Adds optional DHT11/DHT22 ambient temperature + humidity reading
- Publishes data to demux.environment in this format:
  {
    "cpu_temp": <float|None>,
    "ambient_temp": <float|None>,
    "humidity": <float|None>,
    "updated": <unix timestamp>
  }
- Refreshes environment data every 10 seconds

Files:
- xrit-rx.py : patched application file
- dash_backend_environment_snippet.txt : backend API route needed in dash.py

Notes:
- The dashboard front-end patch from the previous ZIP expects /api/environment.
- If you use a DHT sensor, install its Python library:
    pip3 install Adafruit_DHT
- Adjust these values near the top of xrit-rx.py if needed:
    env_interval = 10
    DHT_ENABLED = True
    DHT_TYPE = "DHT22"
    DHT_PIN = 4
