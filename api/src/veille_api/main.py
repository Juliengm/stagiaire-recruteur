"""API de l'interface (SPEC §3.6) : offres, candidatures, sources et leur état."""
import os

import sentry_sdk
from fastapi import FastAPI

from veille_api import applications, drafts, health, manual, offers, runs, sources

if dsn := os.environ.get("SENTRY_DSN"):
    # ni corps de requête ni variables locales : CV et candidatures restent sur le serveur
    sentry_sdk.init(dsn=dsn, environment="production", send_default_pii=False,
                    max_request_body_size="never", include_local_variables=False)

app = FastAPI(title="stagiaire-recruteur")
app.include_router(manual.router)  # avant offers : /offers/manual
app.include_router(offers.router)
app.include_router(applications.router)
app.include_router(drafts.router)
app.include_router(sources.router)
app.include_router(health.router)
app.include_router(runs.router)
