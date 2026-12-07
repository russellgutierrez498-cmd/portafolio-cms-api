# Documentación Técnica de la API — CMS Interno (`Russgg`)

- **Versión:** `1.0.0`
- **Tecnologías:** Python 3, FastAPI, Pydantic v2, SQLite (modo `WAL`)
- **Especificación OpenAPI 3.1:** [`openapi.json`](./openapi.json)
- **Documentación interactiva en local:** `http://127.0.0.1:8000/docs` (Swagger UI) y `http://127.0.0.1:8000/redoc` (ReDoc)

---

## 1. Arquitectura General

Esta API implementa un **CMS privado desacoplado (Headless + Static Export)**. No sirve HTML ni recibe tráfico de visitantes públicos:

1. **Panel de administración (`/admin-panel`)**: consume los endpoints REST autenticados bajo `/api/v1/items`.
2. **Persistencia (`api-cms/cms.db`)**: almacena borradores, contenidos publicados, contenidos archivados y claves de idempotencia en SQLite con `journal_mode = WAL` y candado de escritura en proceso.
3. **Exportación estática atómica (`sitio-publico/data/contenido.json`)**: cada vez que un registro pasa a `PUBLICADO`, se actualiza estando `PUBLICADO`, o pasa a `ARCHIVADO`, el servidor escribe un archivo temporal `.json.tmp` y reemplaza atómicamente `contenido.json` incluyendo **únicamente** los registros en estado `PUBLICADO`.

```mermaid
flowchart LR
    Admin["Panel CMS (admin-panel)"] -- "REST + Bearer Token" --> API["FastAPI (api-cms)"]
    API -- "Transacciones SQLite" --> DB[("cms.db")]
    API -- "Exportación atómica" --> JSON["sitio-publico/data/contenido.json"]
    Sitio["Sitio Público (index, blog, post)"] -- "fetch GET (solo lectura)" --> JSON
```

---

## 2. Seguridad, Autenticación e Idempotencia

### 2.1 Inicio de Sesión y Token (`Bearer`)
El panel CMS autentica al administrador mediante **`POST /api/v1/auth/login`** enviando `{ "username", "password" }` (configurados en `api-cms/.env` mediante `CMS_ADMIN_USER` y `CMS_ADMIN_PASSWORD`). El servidor devuelve un token de sesión firmado con `HMAC-SHA256` y vigencia de 12 horas (`s1.<payload>.<firma>`).

Todas las demás rutas bajo `/api/` exigen el encabezado HTTP:

```http
Authorization: Bearer <TOKEN_SESION_O_CMS_API_TOKEN>
```

- Se aceptan tanto los tokens de sesión emitidos por `/api/v1/auth/login` como el token estático `CMS_API_TOKEN` definido en `api-cms/.env` (para uso en CLI o scripts).
- La verificación de credenciales y firmas se realiza en tiempo constante mediante `secrets.compare_digest`.
- `GET /api/v1/auth/me` permite verificar si una sesión almacenada sigue vigente.
- `POST /api/v1/sync` importa ítems faltantes desde `contenido.json` (si existen) y fuerza la regeneración atómica del archivo público.
- Si falta el header o el token es inválido/expirado, la API responde **`401 Unauthorized`** con `WWW-Authenticate: Bearer`.

### 2.2 Idempotencia en Creación (`Idempotency-Key`)
`POST /api/v1/items` exige obligatoriamente el encabezado:

```http
Idempotency-Key: <identificador-unico>
```

- **Longitud permitida:** 1 a 200 caracteres imprimibles. Si falta o es inválido, responde **`400 Bad Request`**.
- **Reintento seguro:** si se envía la misma `Idempotency-Key` con exactamente el mismo cuerpo JSON (mismo hash SHA-256 canónico), el servidor devuelve exactamente el mismo código y cuerpo almacenados originalmente sin duplicar el registro.
- **Protección contra colisión:** si se reutiliza una `Idempotency-Key` existente con un cuerpo distinto, responde **`409 Conflict`**.

---

## 3. Modelo de Datos (`ContentItem`)

| Campo | Tipo | Acceso | Restricciones / Descripción |
| :--- | :--- | :--- | :--- |
| `item_id` | `string` (UUID) | Solo lectura | Identificador único generado por el servidor (UUIDv7 si está disponible, o UUIDv4). |
| `title` | `string` | Lectura/Escritura | Obligatorio (`1..120` caracteres, se recortan espacios extremos). |
| `slug` | `string` | Lectura/Escritura | Obligatorio (`1..160` caracteres), único globalmente, patrón `^[a-z0-9-]+$`. |
| `destino` | `Enum` | Lectura/Escritura | `"LANDING"` o `"BLOG"`. |
| `seccion` | `Enum` | Lectura/Escritura | `"PERFIL"`, `"PROYECTO"`, `"EVENTO"`, `"CERTIFICACION"` o `"NINGUNA"`. |
| `content` | `string` | Lectura/Escritura | Markdown o texto descriptivo (`0..100,000` caracteres). Opcional en `BORRADOR`; obligatorio para `PUBLICADO`. |
| `tags` | `list[string]` | Lectura/Escritura | Máximo `20` etiquetas; cada una de `1..40` caracteres; deduplicadas sin distinción de mayúsculas. |
| `status` | `Enum` | Solo lectura | `"BORRADOR"`, `"PUBLICADO"` o `"ARCHIVADO"`. Controlado exclusivamente por endpoints de transición. |
| `created_at` | `string` | Solo lectura | Marca temporal UTC en formato ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`). |
| `published_at` | `string \| null` | Solo lectura | `null` mientras es `BORRADOR`; fecha UTC ISO-8601 al publicarse. |

### Regla de coherencia `destino` ↔ `seccion`
- Si `destino == "BLOG"`, `seccion` **debe** ser `"NINGUNA"`.
- Si `destino == "LANDING"`, `seccion` **debe** ser `"PERFIL"`, `"PROYECTO"`, `"EVENTO"` o `"CERTIFICACION"`.
- Cualquier combinación inválida o campo adicional no declarado (`extra="forbid"`) produce **`422 Unprocessable Entity`**.

---

## 4. Ciclo de Vida e Invariantes de Negocio

```mermaid
stateDiagram-v2
    [*] --> BORRADOR : POST /api/v1/items
    BORRADOR --> BORRADOR : PUT /api/v1/items/{id}
    BORRADOR --> [*] : DELETE /api/v1/items/{id} (204)
    BORRADOR --> PUBLICADO : PATCH /publish (content no vacío)
    BORRADOR --> ARCHIVADO : PATCH /archive
    PUBLICADO --> PUBLICADO : PUT /api/v1/items/{id} (slug BLOG fijo)
    PUBLICADO --> ARCHIVADO : PATCH /archive
```

1. **Nacimiento en borrador:** todo contenido creado con `POST /api/v1/items` inicia en `BORRADOR` con `published_at = null` y no se exporta al sitio público.
2. **Contenido obligatorio al publicar:** `PATCH .../publish` verifica `content.strip() != ""`; de lo contrario responde `422`. Tampoco permite vaciar `content` vía `PUT` si el ítem ya está `PUBLICADO`.
3. **Inmutabilidad SEO del slug en Blog:** cuando un ítem tiene `destino == "BLOG"` y `status == "PUBLICADO"`, intentar cambiar su `slug` mediante `PUT` responde `409 Conflict`.
4. **Inmutabilidad terminal de archivados:** `ARCHIVADO` es un estado final; cualquier intento de editar (`PUT`), publicar (`PATCH .../publish`) o volver a archivar responde `409 Conflict`.
5. **Borrado físico restringido:** `DELETE /api/v1/items/{item_id}` elimina registros **únicamente** en estado `BORRADOR`. Si el registro está `PUBLICADO` o `ARCHIVADO`, responde `409 Conflict`.
6. **Sincronización automática del JSON público:** publicar, actualizar un ítem ya publicado o archivar regenera de inmediato `sitio-publico/data/contenido.json`.

---

## 5. Referencia de Endpoints

### 5.1 Listar contenidos — `GET /api/v1/items`
Devuelve una lista paginada ordenada por `created_at DESC`.

- **Query parameters opcionales:**
  - `destino`: `LANDING` | `BLOG`
  - `status`: `BORRADOR` | `PUBLICADO` | `ARCHIVADO`
  - `limit`: entero `1..100` (por defecto `20`)
  - `offset`: entero `>= 0` (por defecto `0`)
- **Respuesta `200 OK`:**
  ```json
  {
    "items": [
      {
        "item_id": "e0945363-0342-472a-9f81-3336e55fabb4",
        "title": "Arquitectura desacoplada con FastAPI",
        "slug": "arquitectura-desacoplada-fastapi",
        "destino": "BLOG",
        "seccion": "NINGUNA",
        "content": "## Contexto...",
        "tags": ["Python", "FastAPI"],
        "status": "PUBLICADO",
        "created_at": "2026-11-28T16:00:00Z",
        "published_at": "2026-11-28T16:30:00Z"
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0
  }
  ```
- **Errores:** `401` (token faltante/inválido), `422` (filtros o paginación fuera de rango).

---

### 5.2 Obtener un contenido — `GET /api/v1/items/{item_id}`
- **Path parameter:** `item_id` (UUID válido).
- **Respuesta `200 OK`:** objeto `ContentItemOut`.
- **Errores:** `401` (no autorizado), `404` (no existe), `422` (`item_id` no es UUID válido).

---

### 5.3 Crear borrador — `POST /api/v1/items`
- **Headers requeridos:** `Authorization: Bearer <token>`, `Idempotency-Key: <uuid>`.
- **Cuerpo JSON (`ContentCreate`):**
  ```json
  {
    "title": "Nuevo artículo técnico",
    "slug": "nuevo-articulo-tecnico",
    "destino": "BLOG",
    "seccion": "NINGUNA",
    "content": "",
    "tags": ["Python", "SQLite"]
  }
  ```
- **Respuesta `201 Created`:** objeto `ContentItemOut` con `status: "BORRADOR"` y `published_at: null`.
- **Errores:**
  - `400`: falta o es inválido `Idempotency-Key`.
  - `401`: falta o es inválido el `Bearer Token`.
  - `409`: `slug` ya ocupado, o `Idempotency-Key` reutilizada con un cuerpo distinto.
  - `422`: error de validación en esquema (`slug` inválido, incoherencia `destino`/`seccion`, campos extra).

---

### 5.4 Actualizar contenido — `PUT /api/v1/items/{item_id}`
Actualiza los campos editables sin cambiar el estado. Si el registro ya estaba `PUBLICADO`, regenera `contenido.json`.

- **Cuerpo JSON (`ContentUpdate`):** mismos campos que `ContentCreate`.
- **Respuesta `200 OK`:** objeto `ContentItemOut` actualizado.
- **Errores:**
  - `401`: no autorizado.
  - `404`: `item_id` no encontrado.
  - `409`: el ítem está `ARCHIVADO`, el nuevo `slug` colisiona con otro registro, o se intentó cambiar el `slug` de un artículo `BLOG` ya `PUBLICADO`.
  - `422`: datos inválidos o intento de dejar `content` vacío en un ítem `PUBLICADO`.

---

### 5.5 Publicar contenido — `PATCH /api/v1/items/{item_id}/publish`
Transiciona de `BORRADOR` a `PUBLICADO`, asigna `published_at` en UTC y exporta `sitio-publico/data/contenido.json`.

- **Respuesta `200 OK`:** objeto `ContentItemOut` con `status: "PUBLICADO"`.
- **Errores:**
  - `401`: no autorizado.
  - `404`: no encontrado.
  - `409`: ya estaba `PUBLICADO` o está `ARCHIVADO`.
  - `422`: `content` está vacío o solo contiene espacios en blanco.
  - `500`: error de E/S al escribir `contenido.json`.

---

### 5.6 Archivar contenido — `PATCH /api/v1/items/{item_id}/archive`
Transiciona a `ARCHIVADO` (conservando `published_at` histórico si existía) y regenera `contenido.json` retirándolo del sitio público.

- **Respuesta `200 OK`:** objeto `ContentItemOut` con `status: "ARCHIVADO"`.
- **Errores:** `401` (no autorizado), `404` (no encontrado), `409` (ya estaba `ARCHIVADO`), `500` (fallo de exportación).

---

### 5.7 Eliminar borrador — `DELETE /api/v1/items/{item_id}`
Elimina físicamente el registro de SQLite **solo** si se encuentra en `BORRADOR`.

- **Respuesta `204 No Content`:** sin cuerpo.
- **Errores:** `401` (no autorizado), `404` (no encontrado), `409` (el ítem está `PUBLICADO` o `ARCHIVADO`), `422` (`item_id` inválido).

---

## 6. Contrato del Archivo Estático (`sitio-publico/data/contenido.json`)

```json
{
  "generado_en": "2026-12-03T16:00:00Z",
  "perfil": { "...ContentItemOut o null..." },
  "proyectos": [ "...ContentItemOut (LANDING / PROYECTO)..." ],
  "eventos": [ "...ContentItemOut (LANDING / EVENTO)..." ],
  "certificaciones": [ "...ContentItemOut (LANDING / CERTIFICACION)..." ],
  "articulos": [ "...ContentItemOut (BLOG / NINGUNA)..." ],
  "items": [ "...todos los ContentItemOut en estado PUBLICADO..." ]
}
```

- Los registros se ordenan por `published_at DESC, created_at DESC`.
- Si existen varios registros `PERFIL` publicados, `perfil` toma el más reciente y todos permanecen en `items`.

---

## 7. Ejemplo de Flujo Completo con `curl`

```bash
# 1. Crear borrador
curl -X POST http://127.0.0.1:8000/api/v1/items \
  -H "Authorization: Bearer dev-cms-token" \
  -H "Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Introducción a FastAPI",
    "slug": "introduccion-a-fastapi",
    "destino": "BLOG",
    "seccion": "NINGUNA",
    "content": "## Qué es FastAPI\nFramework moderno para APIs en Python.",
    "tags": ["Python", "FastAPI"]
  }'

# 2. Publicar el borrador (reemplazar <ITEM_ID>)
curl -X PATCH http://127.0.0.1:8000/api/v1/items/<ITEM_ID>/publish \
  -H "Authorization: Bearer dev-cms-token"
```
