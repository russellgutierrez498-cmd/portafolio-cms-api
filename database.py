"""SQLite del CMS interno y exportación del sitio estático."""

import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from schemas import Destino, Seccion, Status

logger = logging.getLogger("cms.database")

# Serializa escrituras y la regeneración de contenido.json dentro del proceso.
candado_escritura = threading.RLock()


def ruta_base() -> Path:
    override = os.environ.get("CMS_DB_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "cms.db"


def ruta_exportacion() -> Path:
    override = os.environ.get("CMS_EXPORT_PATH", "").strip()
    if override:
        return Path(override)
    hermano = Path(__file__).resolve().parent.parent / "sitio-publico"
    if hermano.is_dir():
        return hermano / "data" / "contenido.json"
    return Path(__file__).resolve().parent / "data" / "contenido.json"


def ruta_semilla() -> Path:
    return Path(__file__).resolve().parent / "seed_contenido.json"


def ahora_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def nuevo_item_id() -> str:
    generador = getattr(uuid, "uuid7", None)
    return str(generador() if generador else uuid.uuid4())


def conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(ruta_base(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def conexion(*, escritura: bool = False):
    conn = conectar()
    try:
        conn.execute("BEGIN IMMEDIATE" if escritura else "BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    ruta_base().parent.mkdir(parents=True, exist_ok=True)
    with conexion(escritura=True) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                item_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                destino TEXT NOT NULL,
                seccion TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                published_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                request_hash TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response_body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_status ON items(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_destino ON items(destino)")

    with conexion() as conn:
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if total == 0:
        if ruta_exportacion().is_file():
            importar_desde_json_publico(ruta_exportacion())
        elif ruta_semilla().is_file():
            importar_desde_json_publico(ruta_semilla())
            exportar_sitio_estatico()


def importar_desde_json_publico(origen_override: Path | None = None) -> int:
    """Importa registros desde contenido.json que aún no existan en SQLite."""
    origen = origen_override or ruta_exportacion()
    if not origen.is_file() and ruta_semilla().is_file():
        origen = ruta_semilla()
    if not origen.is_file():
        return 0
    try:
        documento = json.loads(origen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("No se pudo leer %s para importación inicial", origen)
        return 0

    candidatos = documento.get("items") if isinstance(documento, dict) else None
    if not isinstance(candidatos, list) or not candidatos:
        return 0

    insertados = 0
    with candado_escritura:
        with conexion(escritura=True) as conn:
            for bruto in candidatos:
                if not isinstance(bruto, dict):
                    continue
                slug = str(bruto.get("slug", "")).strip()
                item_id = str(bruto.get("item_id", "")).strip() or nuevo_item_id()
                if not slug or slug_ocupado(conn, slug) or obtener_item(conn, item_id) is not None:
                    continue
                tags = bruto.get("tags")
                insertar_item(
                    conn,
                    {
                        "item_id": item_id,
                        "title": str(bruto.get("title", "")).strip() or slug,
                        "slug": slug,
                        "destino": str(bruto.get("destino", Destino.BLOG.value)),
                        "seccion": str(bruto.get("seccion", Seccion.NINGUNA.value)),
                        "content": str(bruto.get("content", "")),
                        "tags": tags if isinstance(tags, list) else [],
                        "status": str(bruto.get("status", Status.PUBLICADO.value)),
                        "created_at": str(bruto.get("created_at") or ahora_utc()),
                        "published_at": bruto.get("published_at") or ahora_utc(),
                    },
                )
                insertados += 1
    if insertados:
        logger.info("Importados %s contenidos iniciales desde %s", insertados, origen)
    return insertados


def fila_a_item(fila: sqlite3.Row) -> dict:
    try:
        tags = json.loads(fila["tags"])
    except json.JSONDecodeError:
        tags = []
    if not isinstance(tags, list):
        tags = []
    return {
        "item_id": fila["item_id"],
        "title": fila["title"],
        "slug": fila["slug"],
        "destino": fila["destino"],
        "seccion": fila["seccion"],
        "content": fila["content"],
        "tags": tags,
        "status": fila["status"],
        "created_at": fila["created_at"],
        "published_at": fila["published_at"],
    }


def obtener_item(conn: sqlite3.Connection, item_id: str) -> dict | None:
    fila = conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()
    if fila is None:
        return None
    return fila_a_item(fila)


def listar_items(
    conn: sqlite3.Connection,
    destino: str | None,
    status: str | None,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    clausulas: list[str] = []
    params: list[object] = []
    if destino is not None:
        clausulas.append("destino = ?")
        params.append(destino)
    if status is not None:
        clausulas.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clausulas)}" if clausulas else ""
    total = conn.execute(f"SELECT COUNT(*) FROM items {where}", params).fetchone()[0]
    filas = conn.execute(
        f"""
        SELECT * FROM items
        {where}
        ORDER BY created_at DESC, item_id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    ).fetchall()
    return [fila_a_item(fila) for fila in filas], int(total)


def slug_ocupado(conn: sqlite3.Connection, slug: str, excluir: str | None = None) -> bool:
    if excluir is None:
        fila = conn.execute("SELECT 1 FROM items WHERE slug = ?", (slug,)).fetchone()
    else:
        fila = conn.execute(
            "SELECT 1 FROM items WHERE slug = ? AND item_id != ?",
            (slug, excluir),
        ).fetchone()
    return fila is not None


def insertar_item(conn: sqlite3.Connection, item: dict) -> None:
    conn.execute(
        """
        INSERT INTO items (
            item_id, title, slug, destino, seccion, content, tags, status, created_at, published_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["item_id"],
            item["title"],
            item["slug"],
            item["destino"],
            item["seccion"],
            item["content"],
            json.dumps(item["tags"], ensure_ascii=False),
            item["status"],
            item["created_at"],
            item["published_at"],
        ),
    )


def actualizar_item(conn: sqlite3.Connection, item_id: str, datos: dict) -> dict:
    conn.execute(
        """
        UPDATE items
        SET title = ?, slug = ?, destino = ?, seccion = ?, content = ?, tags = ?
        WHERE item_id = ?
        """,
        (
            datos["title"],
            datos["slug"],
            datos["destino"],
            datos["seccion"],
            datos["content"],
            json.dumps(datos["tags"], ensure_ascii=False),
            item_id,
        ),
    )
    item = obtener_item(conn, item_id)
    if item is None:
        raise LookupError(item_id)
    return item


def cambiar_estado(conn: sqlite3.Connection, item_id: str, status: str, published_at: str | None) -> dict:
    conn.execute(
        "UPDATE items SET status = ?, published_at = ? WHERE item_id = ?",
        (status, published_at, item_id),
    )
    item = obtener_item(conn, item_id)
    if item is None:
        raise LookupError(item_id)
    return item


def eliminar_item(conn: sqlite3.Connection, item_id: str) -> None:
    conn.execute("DELETE FROM items WHERE item_id = ?", (item_id,))


def obtener_idempotencia(conn: sqlite3.Connection, key: str) -> dict | None:
    fila = conn.execute(
        "SELECT key, request_hash, status_code, response_body FROM idempotency_keys WHERE key = ?",
        (key,),
    ).fetchone()
    if fila is None:
        return None
    return {
        "key": fila["key"],
        "request_hash": fila["request_hash"],
        "status_code": int(fila["status_code"]),
        "response_body": fila["response_body"],
    }


def guardar_idempotencia(
    conn: sqlite3.Connection,
    key: str,
    request_hash: str,
    status_code: int,
    body: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO idempotency_keys (key, request_hash, status_code, response_body, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (key, request_hash, status_code, json.dumps(body, ensure_ascii=False), ahora_utc()),
    )


def _items_publicados(conn: sqlite3.Connection) -> list[dict]:
    filas = conn.execute(
        """
        SELECT * FROM items
        WHERE status = ?
        ORDER BY published_at DESC, created_at DESC
        """,
        (Status.PUBLICADO.value,),
    ).fetchall()
    return [fila_a_item(fila) for fila in filas]


def ensamblar_documento(items: list[dict]) -> dict:
    """Contrato de data/contenido.json. Solo entran registros ya filtrados como PUBLICADO."""

    def landing(seccion: str) -> list[dict]:
        return [
            item
            for item in items
            if item["destino"] == Destino.LANDING.value and item["seccion"] == seccion
        ]

    perfiles = landing(Seccion.PERFIL.value)
    return {
        "generado_en": ahora_utc(),
        "perfil": perfiles[0] if perfiles else None,
        "proyectos": landing(Seccion.PROYECTO.value),
        "eventos": landing(Seccion.EVENTO.value),
        "certificaciones": landing(Seccion.CERTIFICACION.value),
        "articulos": [item for item in items if item["destino"] == Destino.BLOG.value],
        "items": items,
    }


def _volcar_documento(documento: dict) -> Path:
    destino = ruta_exportacion()
    destino.parent.mkdir(parents=True, exist_ok=True)
    temporal = destino.with_suffix(".json.tmp")
    texto = json.dumps(documento, ensure_ascii=False, indent=2) + "\n"
    temporal.write_text(texto, encoding="utf-8", newline="\n")
    temporal.replace(destino)
    logger.info("Sitio estático exportado en %s (%s publicados)", destino, len(documento["items"]))
    return destino


def obtener_documento_publico() -> dict:
    """Devuelve en memoria el contrato de contenido.json (solo estado PUBLICADO)."""
    with conexion() as conn:
        items = _items_publicados(conn)
    return ensamblar_documento(items)


def exportar_sitio_estatico() -> Path:
    """Regenera ../sitio-publico/data/contenido.json con los registros en estado PUBLICADO.

    El sitio público (landing, blog y post) solo lee este archivo. Los borradores
    y los archivados quedan fuera. Si hay varios perfiles publicados, `perfil`
    es el de `published_at` más reciente; el resto sigue visible en `items`.
    """
    with candado_escritura:
        with conexion() as conn:
            items = _items_publicados(conn)
        return _volcar_documento(ensamblar_documento(items))
