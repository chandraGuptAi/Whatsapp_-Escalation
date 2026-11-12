# WhatsApp escalation service

The application lives in **`saas/`**. Feature modules, shared services, workers, integration tools,
migrations and tests are maintained there; the former root application has been removed.

The existing ERP contract remains `/api/escalation/...`, including groups, clusters, master and
quick reports, performance, logistics, saved reports, exports, cancellation and WhatsApp sessions.

## Run the existing ERP service

```powershell
cd saas
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev,whatsapp]"
.venv\Scripts\python -m app.serve 8201
```

The existing repository `.env` is supported as a fallback. For a new installation, copy
`saas/.env.erp.example` to `saas/.env` and configure PostgreSQL and the service token.
Keep one ERP API worker, since it owns its scheduler and native WhatsApp child process.

```powershell
# From the repository root; builds the application in saas/:
docker compose up -d --build

# From saas/:
.venv\Scripts\python -m pytest -q
```

[Application structure and setup](saas/README.md) · [ERP deployment](saas/docs/ERP_DEPLOYMENT.md)

The tenant platform also remains available through `app.main:create_app` and `/v1/...`.
Use `python -m app.serve --saas 8000` for that API. The ERP compatibility routes retain their
existing data schema and gateway authentication; this source restructure does not migrate
production data into the tenant schema. Existing `.env`, data and session files are preserved.
