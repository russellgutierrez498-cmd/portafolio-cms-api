"""API interna del CMS. No renderiza HTML ni atiende al sitio público.

El panel de administración se autentica mediante inicio de sesión (/api/v1/auth/login)
o token Bearer interno. Cada publicación, edición de un ítem ya publicado o archivado
regenera sitio-publico/data/contenido.json.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware.base import BaseHTTPMiddleware

from database import (
    actualizar_item,
    ahora_utc,
    cambiar_estado,
    candado_escritura,
    conexion,
    eliminar_item,
    exportar_sitio_estatico,
    guardar_idempotencia,
    importar_desde_json_publico,
    init_db,
    insertar_item,
    listar_items,
    nuevo_item_id,
    obtener_documento_publico,
    obtener_idempotencia,
    obtener_item,
    slug_ocupado,
)
from schemas import (
    ContentCreate,
    ContentItemOut,
    ContentUpdate,
    Destino,
    ItemListOut,
    LoginRequest,
    SessionOut,
    SessionVerifyOut,
    Status,
    SyncOut,
)

logger = logging.getLogger("cms.api")
bearer_scheme = HTTPBearer(auto_error=False, description="Token de sesión o token interno del CMS")
TOKEN_DESARROLLO = "dev-cms-token"
USUARIO_DESARROLLO = "russell"
CLAVE_DESARROLLO = "russell2026"
DURACION_SESION_SEGUNDOS = 12 * 3600
_INICIO_PROCESO = time.time()
_METRICAS_TRAFICO: dict[str, int] = {
    "feed_requests": 0,
    "landing": 0,
    "blog": 0,
    "post": 0,
    "cms_landing": 0,
}
_token_avisado = False


def cargar_env() -> None:
    ruta = Path(__file__).resolve().parent / ".env"
    if not ruta.is_file():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        texto = linea.strip()
        if not texto or texto.startswith("#") or "=" not in texto:
            continue
        clave, valor = texto.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip('"').strip("'"))


def token_configurado() -> str:
    global _token_avisado
    token = os.environ.get("CMS_API_TOKEN", "").strip()
    if token:
        return token
    if not _token_avisado:
        logger.warning(
            "CMS_API_TOKEN no está definido. Se usa el token de desarrollo %r. "
            "Defínelo en api-cms/.env antes de exponer el proceso.",
            TOKEN_DESARROLLO,
        )
        _token_avisado = True
    return TOKEN_DESARROLLO


def credenciales_admin() -> tuple[str, str]:
    usuario = os.environ.get("CMS_ADMIN_USER", "").strip() or USUARIO_DESARROLLO
    clave = os.environ.get("CMS_ADMIN_PASSWORD", "").strip() or CLAVE_DESARROLLO
    return usuario, clave


def _secreto_firma() -> bytes:
    semilla = os.environ.get("CMS_SESSION_SECRET", "").strip() or f"cms-session::{token_configurado()}"
    return hashlib.sha256(semilla.encode("utf-8")).digest()


def _b64_encode(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode("ascii")


def _b64_decode(texto: str) -> bytes:
    relleno = "=" * (-len(texto) % 4)
    return base64.urlsafe_b64decode(texto + relleno)


def emitir_token_sesion(username: str) -> tuple[str, str]:
    ahora = int(time.time())
    exp = ahora + DURACION_SESION_SEGUNDOS
    cuerpo = json.dumps({"sub": username, "iat": ahora, "exp": exp}, separators=(",", ":")).encode("utf-8")
    cuerpo_b64 = _b64_encode(cuerpo)
    firma = hmac.new(_secreto_firma(), cuerpo_b64.encode("ascii"), hashlib.sha256).digest()
    token = f"s1.{cuerpo_b64}.{_b64_encode(firma)}"
    exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return token, exp_iso


def validar_token_acceso(token: str) -> dict | None:
    if token.startswith("s1."):
        partes = token.split(".")
        if len(partes) != 3:
            return None
        _, cuerpo_b64, firma_b64 = partes
        esperada = _b64_encode(
            hmac.new(_secreto_firma(), cuerpo_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not secrets.compare_digest(firma_b64, esperada):
            return None
        try:
            datos = json.loads(_b64_decode(cuerpo_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        exp = int(datos.get("exp", 0))
        if exp <= int(time.time()):
            return None
        exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "authenticated": True,
            "username": str(datos.get("sub") or USUARIO_DESARROLLO),
            "auth_mode": "session",
            "expires_at": exp_iso,
        }

    if secrets.compare_digest(token, token_configurado()):
        usuario, _ = credenciales_admin()
        return {
            "authenticated": True,
            "username": usuario,
            "auth_mode": "api_token",
            "expires_at": None,
        }
    return None


def no_autorizado(detalle: str) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"detail": detalle},
        headers={"WWW-Authenticate": "Bearer"},
    )


def token_de_request(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if not header:
        return None
    esquema, _, resto = header.partition(" ")
    if esquema.lower() != "bearer" or not resto.strip():
        return None
    return resto.strip()


RUTAS_PUBLICAS_API = {
    "/api/v1/auth/login",
    "/api/v1/public/contenido.json",
    "/api/v1/public/metrics",
    "/api/v1/public/metrics/hit",
}


class AutenticacionInternaMiddleware(BaseHTTPMiddleware):
    """Exige sesión o token Bearer en /api y Idempotency-Key en la creación."""

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)

        ruta = request.url.path.rstrip("/") or "/"
        if ruta.startswith("/api/") and ruta not in RUTAS_PUBLICAS_API:
            token = token_de_request(request)
            if token is None:
                return no_autorizado("Falta el header Authorization con esquema Bearer")
            sesion = validar_token_acceso(token)
            if sesion is None:
                return no_autorizado("Sesión expirada o token de autorización inválido")
            request.state.sesion = sesion

        if request.method == "POST" and ruta == "/api/v1/items":
            clave = request.headers.get("idempotency-key", "").strip()
            if not clave or len(clave) > 200 or any(ord(caracter) < 32 for caracter in clave):
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Falta o es inválido el header Idempotency-Key"},
                )

        return await call_next(request)


def exigir_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict:
    """Valida credenciales y documenta el esquema Bearer en OpenAPI."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Falta el header Authorization con esquema Bearer",
            headers={"WWW-Authenticate": "Bearer"},
        )
    sesion = validar_token_acceso(credentials.credentials)
    if sesion is None:
        raise HTTPException(
            status_code=401,
            detail="Sesión expirada o token de autorización inválido",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return sesion


def normalizar_item_id(item_id: str) -> str:
    try:
        return str(uuid.UUID(item_id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="item_id debe ser un UUID válido") from exc


def huella_cuerpo(payload: ContentCreate | ContentUpdate) -> str:
    canonico = json.dumps(payload.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonico.encode("utf-8")).hexdigest()


def requerir_item(conn, item_id: str) -> dict:
    item = obtener_item(conn, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Contenido no encontrado")
    return item


def exportar_o_fallar() -> Path:
    try:
        return exportar_sitio_estatico()
    except OSError as exc:
        logger.exception("No se pudo escribir contenido.json")
        raise HTTPException(
            status_code=500,
            detail="El estado se guardó, pero falló la exportación de contenido.json",
        ) from exc


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


cargar_env()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(
    title="CMS interno",
    summary="API privada del panel de administración. No renderiza el sitio público.",
    version="1.1.0",
    lifespan=lifespan,
)
app.add_middleware(AutenticacionInternaMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)

router_kwargs = {"dependencies": [Depends(exigir_token)]}


@app.get("/health", tags=["system"])
def healthcheck() -> dict:
    """Verificación de estado para plataformas cloud (Render, Railway, Docker)."""
    return {"status": "ok", "service": "portafolio-cms-api", "version": app.version}


@app.get("/api/v1/public/contenido.json", tags=["public"])
def obtener_contenido_publico(response: Response) -> dict:
    """API de generación/hidratación de sitios estáticos (exclusivamente registros PUBLICADO)."""
    _METRICAS_TRAFICO["feed_requests"] += 1
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return obtener_documento_publico()


@app.post("/api/v1/public/metrics/hit", status_code=202, tags=["metrics"])
def registrar_visita_estatica(page: str = Query(default="landing", max_length=40)) -> dict:
    """Registra una visita ligera desde los sitios estáticos públicos."""
    clave = page.strip().lower()
    if clave in ("landing", "blog", "post", "cms_landing"):
        _METRICAS_TRAFICO[clave] += 1
    return {"accepted": True, "page": clave}


@app.get("/api/v1/public/metrics", tags=["metrics"])
def obtener_metricas_sitio_estatico(response: Response) -> dict:
    """API de métricas editoriales y de consumo para los sitios estáticos."""
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    doc = obtener_documento_publico()
    articulos = doc.get("articulos") or []
    items = doc.get("items") or []

    total_palabras = 0
    total_minutos = 0
    conteo_tags: dict[str, int] = {}
    for item in items:
        for tag in item.get("tags") or []:
            conteo_tags[tag] = conteo_tags.get(tag, 0) + 1
    for art in articulos:
        texto = (art.get("content") or "").strip()
        palabras = len(texto.split()) if texto else 0
        total_palabras += palabras
        total_minutos += max(1, (palabras + 199) // 200) if palabras else 1

    top_tags = [
        {"tag": k, "count": v}
        for k, v in sorted(conteo_tags.items(), key=lambda par: (-par[1], par[0].lower()))[:10]
    ]
    vistas_totales = sum(
        _METRICAS_TRAFICO[k] for k in ("landing", "blog", "post", "cms_landing")
    )

    return {
        "service": "portafolio-cms-api",
        "generated_at": doc.get("generado_en"),
        "uptime_seconds": int(time.time() - _INICIO_PROCESO),
        "published_summary": {
            "total_published_items": len(items),
            "blog_articles": len(articulos),
            "landing_projects": len(doc.get("proyectos") or []),
            "landing_certifications": len(doc.get("certificaciones") or []),
            "has_active_profile": doc.get("perfil") is not None,
        },
        "editorial_metrics": {
            "total_blog_words": total_palabras,
            "estimated_total_reading_minutes": total_minutos,
            "unique_tags": len(conteo_tags),
            "top_tags": top_tags,
        },
        "traffic_metrics": {
            "total_pageviews": vistas_totales,
            "public_json_feed_requests": _METRICAS_TRAFICO["feed_requests"],
            "pageviews_by_site": {
                "landing_portafolio": _METRICAS_TRAFICO["landing"],
                "blog_dev": _METRICAS_TRAFICO["blog"],
                "lector_articulos": _METRICAS_TRAFICO["post"],
                "landing_cms": _METRICAS_TRAFICO["cms_landing"],
            },
        },
    }


@app.post("/api/v1/auth/login", response_model=SessionOut, tags=["auth"])
def iniciar_sesion(payload: LoginRequest) -> SessionOut:
    usuario_cfg, clave_cfg = credenciales_admin()
    usuario_ok = secrets.compare_digest(payload.username.strip(), usuario_cfg)
    clave_ok = secrets.compare_digest(payload.password, clave_cfg)
    if not (usuario_ok and clave_ok):
        raise HTTPException(
            status_code=401,
            detail="Usuario o contraseña incorrectos",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token, exp_iso = emitir_token_sesion(usuario_cfg)
    return SessionOut(access_token=token, username=usuario_cfg, expires_at=exp_iso)


@app.get("/api/v1/auth/me", response_model=SessionVerifyOut, tags=["auth"])
def sesion_actual(sesion: dict = Depends(exigir_token)) -> SessionVerifyOut:
    return SessionVerifyOut(**sesion)


@app.post("/api/v1/sync", response_model=SyncOut, tags=["sync"], **router_kwargs)
def sincronizar_sitio() -> SyncOut:
    importados = importar_desde_json_publico()
    destino = exportar_o_fallar()
    with conexion() as conn:
        _, publicados = listar_items(conn, None, Status.PUBLICADO.value, 1, 0)
    return SyncOut(
        imported=importados,
        exported_published=publicados,
        export_path=str(destino),
    )


@app.get("/api/v1/items", response_model=ItemListOut, tags=["items"], **router_kwargs)
def listar(
    destino: Destino | None = None,
    status: Status | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ItemListOut:
    with conexion() as conn:
        items, total = listar_items(
            conn,
            destino.value if destino else None,
            status.value if status else None,
            limit,
            offset,
        )
    return ItemListOut(items=items, total=total, limit=limit, offset=offset)


@app.get("/api/v1/items/{item_id}", response_model=ContentItemOut, tags=["items"], **router_kwargs)
def obtener(item_id: str) -> dict:
    item_id = normalizar_item_id(item_id)
    with conexion() as conn:
        return requerir_item(conn, item_id)


@app.post(
    "/api/v1/items",
    response_model=ContentItemOut,
    status_code=201,
    tags=["items"],
    responses={409: {"description": "Slug duplicado o Idempotency-Key reutilizada con otro cuerpo"}},
    **router_kwargs,
)
def crear_item(
    payload: ContentCreate,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
):
    clave = idempotency_key.strip()
    if not clave:
        raise HTTPException(status_code=400, detail="Falta o es inválido el header Idempotency-Key")
    huella = huella_cuerpo(payload)

    with candado_escritura:
        with conexion(escritura=True) as conn:
            previo = obtener_idempotencia(conn, clave)
            if previo is not None:
                if previo["request_hash"] != huella:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key reutilizada con un cuerpo distinto",
                    )
                return JSONResponse(
                    status_code=previo["status_code"],
                    content=json.loads(previo["response_body"]),
                )

            item = {
                "item_id": nuevo_item_id(),
                "title": payload.title,
                "slug": payload.slug,
                "destino": payload.destino.value,
                "seccion": payload.seccion.value,
                "content": payload.content,
                "tags": payload.tags,
                "status": Status.BORRADOR.value,
                "created_at": ahora_utc(),
                "published_at": None,
            }
            conflicto = {"detail": "Ya existe un contenido con ese slug"}
            if slug_ocupado(conn, payload.slug):
                guardar_idempotencia(conn, clave, huella, 409, conflicto)
                return JSONResponse(status_code=409, content=conflicto)
            try:
                insertar_item(conn, item)
            except sqlite3.IntegrityError:
                guardar_idempotencia(conn, clave, huella, 409, conflicto)
                return JSONResponse(status_code=409, content=conflicto)

            publico = ContentItemOut.model_validate(item).model_dump(mode="json")
            guardar_idempotencia(conn, clave, huella, 201, publico)
            return publico


@app.put("/api/v1/items/{item_id}", response_model=ContentItemOut, tags=["items"], **router_kwargs)
def actualizar(item_id: str, payload: ContentUpdate) -> dict:
    item_id = normalizar_item_id(item_id)
    with candado_escritura:
        with conexion(escritura=True) as conn:
            actual = requerir_item(conn, item_id)
            if actual["status"] == Status.ARCHIVADO.value:
                raise HTTPException(
                    status_code=409,
                    detail="Un contenido archivado es inmutable y no puede modificarse",
                )
            if (
                actual["status"] == Status.PUBLICADO.value
                and actual["destino"] == Destino.BLOG.value
                and payload.slug != actual["slug"]
            ):
                raise HTTPException(
                    status_code=409,
                    detail="El slug de un artículo BLOG publicado es inmutable",
                )
            if actual["status"] == Status.PUBLICADO.value and not payload.content.strip():
                raise HTTPException(
                    status_code=422,
                    detail="Un contenido publicado no puede quedar con content vacío",
                )
            if slug_ocupado(conn, payload.slug, excluir=item_id):
                raise HTTPException(status_code=409, detail="Ya existe un contenido con ese slug")

            actualizado = actualizar_item(
                conn,
                item_id,
                {
                    "title": payload.title,
                    "slug": payload.slug,
                    "destino": payload.destino.value,
                    "seccion": payload.seccion.value,
                    "content": payload.content,
                    "tags": payload.tags,
                },
            )
            estaba_publicado = actualizado["status"] == Status.PUBLICADO.value
        if estaba_publicado:
            exportar_o_fallar()
        return actualizado


@app.patch("/api/v1/items/{item_id}/publish", response_model=ContentItemOut, tags=["items"], **router_kwargs)
def publicar(item_id: str) -> dict:
    item_id = normalizar_item_id(item_id)
    with candado_escritura:
        with conexion(escritura=True) as conn:
            actual = requerir_item(conn, item_id)
            if actual["status"] == Status.ARCHIVADO.value:
                raise HTTPException(
                    status_code=409,
                    detail="Un contenido archivado es inmutable y no puede publicarse",
                )
            if actual["status"] == Status.PUBLICADO.value:
                raise HTTPException(status_code=409, detail="El contenido ya está publicado")
            if not actual["content"].strip():
                raise HTTPException(
                    status_code=422,
                    detail="No se puede publicar un contenido con content vacío",
                )
            actualizado = cambiar_estado(conn, item_id, Status.PUBLICADO.value, ahora_utc())
        exportar_o_fallar()
        return actualizado


@app.patch("/api/v1/items/{item_id}/archive", response_model=ContentItemOut, tags=["items"], **router_kwargs)
def archivar(item_id: str) -> dict:
    item_id = normalizar_item_id(item_id)
    with candado_escritura:
        with conexion(escritura=True) as conn:
            actual = requerir_item(conn, item_id)
            if actual["status"] == Status.ARCHIVADO.value:
                raise HTTPException(status_code=409, detail="El contenido ya está archivado")
            actualizado = cambiar_estado(
                conn,
                item_id,
                Status.ARCHIVADO.value,
                actual["published_at"],
            )
        exportar_o_fallar()
        return actualizado


@app.delete("/api/v1/items/{item_id}", status_code=204, tags=["items"], **router_kwargs)
def eliminar(item_id: str) -> Response:
    item_id = normalizar_item_id(item_id)
    with candado_escritura:
        with conexion(escritura=True) as conn:
            actual = requerir_item(conn, item_id)
            if actual["status"] != Status.BORRADOR.value:
                raise HTTPException(
                    status_code=409,
                    detail="Solo se puede eliminar un contenido en estado BORRADOR",
                )
            eliminar_item(conn, item_id)
    return Response(status_code=204)
