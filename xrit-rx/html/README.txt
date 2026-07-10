XRIT-RX Dashboard Environment Patch
===================================

Contents
--------
- index.html
- css/dash.css
- js/dash.js
- js/tools.js
- favicon.ico
- dash_backend_environment_snippet.txt

What this patch adds
--------------------
- Environment dashboard block
- CPU temperature display
- Ambient temperature display
- Humidity display
- Updated timestamp display
- Front-end polling for /api/environment

Important
---------
The front-end is ready, but the dashboard backend must expose:
  /api/environment

Use the file:
  dash_backend_environment_snippet.txt
as the backend change reference for dash.py.

Deployment
----------
1. Backup your current dashboard files.
2. Replace your dashboard files with the files in this package.
3. Apply the backend snippet to dash.py.
4. Restart xrit-rx.

Expected JSON response
----------------------
{
  "cpu_temp": 48.7,
  "ambient_temp": 31.4,
  "humidity": 68.5,
  "updated": 1776158400.0
}
