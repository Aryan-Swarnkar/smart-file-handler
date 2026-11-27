"""Worker processes (Celery + relay + pipelines). Nothing here runs inside
the API; worker code owns its engine (NullPool) and lifecycle. Celery app,
relay, beat and the per-kind processing pipelines all live here."""
