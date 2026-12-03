# API del CMS interno (`api-cms`)

FastAPI privado para el panel de administración. No sirve HTML. El sitio público lee únicamente `sitio-publico/data/contenido.json`, que esta API regenera de forma atómica al publicar, al editar un ítem ya publicado o al archivar.

- **Documentación detallada de endpoints e invariantes:** [`DOCUMENTACION_API.md`](./DOCUMENTACION_API.md)
- **Especificación OpenAPI 3.1 (importable en Postman / Swagger):** [`openapi.json`](./openapi.json)
- **Repositorio del Frontend y Panel CMS:** [russellgutierrez498-cmd/portafolio-cms-frontend](https://github.com/russellgutierrez498-cmd/portafolio-cms-frontend)

## Instalación y ejecución

Desde `api-cms`, en PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edita `.env` y define `CMS_API_TOKEN`. Si no existe `.env`, el proceso arranca con el token de desarrollo `dev-cms-token` y lo avisa en el log.

```powershell
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

- Documentación interactiva Swagger UI: `http://127.0.0.1:8000/docs`
- Documentación ReDoc: `http://127.0.0.1:8000/redoc`
- Base de datos SQLite: `api-cms/cms.db`
- Archivo público exportado: `../sitio-publico/data/contenido.json`

## Autenticación e Idempotencia

Todas las rutas bajo `/api/` exigen:

```http
Authorization: Bearer <CMS_API_TOKEN>
```

`POST /api/v1/items` exige además `Idempotency-Key`. La misma clave con el mismo cuerpo repite la respuesta original; la misma clave con otro cuerpo responde `409 Conflict`.
