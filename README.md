# API del CMS (`portafolio-cms-api`)

Backend FastAPI + SQLite del panel administrativo del portafolio y blog técnico **Russgg**. Gestiona autenticación por sesión firmada (`HMAC-SHA256`), idempotencia en creación, ciclo de vida editorial (`BORRADOR`, `PUBLICADO`, `ARCHIVADO`), exportación atómica de `contenido.json` y un feed JSON público de solo lectura (`/api/v1/public/contenido.json`) para entornos cloud desacoplados.

- **Documentación detallada de endpoints e invariantes:** [`DOCUMENTACION_API.md`](./DOCUMENTACION_API.md)
- **Especificación OpenAPI 3.1 (Postman / Swagger):** [`openapi.json`](./openapi.json)
- **Repositorio del Frontend y Panel CMS:** [russellgutierrez498-cmd/portafolio-cms-frontend](https://github.com/russellgutierrez498-cmd/portafolio-cms-frontend)

## Ejecución en local

Desde `api-cms`, en PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

- Swagger UI: `http://127.0.0.1:8000/docs`
- Healthcheck: `http://127.0.0.1:8000/health`
- Feed JSON público (`PUBLICADO`): `http://127.0.0.1:8000/api/v1/public/contenido.json`

## Despliegue en la Nube (Render / Railway / Docker)

Este repositorio incluye descriptores listos para desplegar en un clic:

### Opción A — Render (Plan gratuito con `render.yaml`)
1. Entra a [dashboard.render.com](https://dashboard.render.com) → **New +** → **Blueprint** (o **Web Service**).
2. Selecciona el repositorio `russellgutierrez498-cmd/portafolio-cms-api`.
3. Define la variable `CMS_ADMIN_PASSWORD` con tu contraseña de administrador (`CMS_ADMIN_USER` viene preconfigurado como `russell`, y `CMS_API_TOKEN` / `CMS_SESSION_SECRET` se generan automáticamente).
4. En el primer arranque, `seed_contenido.json` inicializa automáticamente la base SQLite con los contenidos base del portafolio y del blog.

### Opción B — Railway (`railway.json` / `Dockerfile`)
1. Entra a [railway.com](https://railway.com) → **New Project** → **Deploy from GitHub repo** → `portafolio-cms-api`.
2. En **Variables**, configura `CMS_ADMIN_USER=russell`, `CMS_ADMIN_PASSWORD=<tu-clave>` y `CMS_API_TOKEN=<token-seguro>`.
3. (Opcional) Monta un **Volume** en `/app/data` para persistir `cms.db` entre reinicios de contenedor.
