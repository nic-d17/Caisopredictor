"""The one HTTP session every fetcher uses (OASIS, Open-Meteo and the caiso.com outage reports),
with the header that names this client. One module-level object keeps the connection pool shared.
The module is not called `http.py`: a file of that name would shadow the standard-library module
`requests` imports if this directory ever came first on `sys.path`."""

from __future__ import annotations

import requests


SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "caiso-dam-estimator/0.1"})
