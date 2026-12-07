"""Modelos de entrada y salida del CMS interno."""

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Destino(str, Enum):
    LANDING = "LANDING"
    BLOG = "BLOG"


class Seccion(str, Enum):
    PERFIL = "PERFIL"
    PROYECTO = "PROYECTO"
    EVENTO = "EVENTO"
    CERTIFICACION = "CERTIFICACION"
    NINGUNA = "NINGUNA"


class Status(str, Enum):
    BORRADOR = "BORRADOR"
    PUBLICADO = "PUBLICADO"
    ARCHIVADO = "ARCHIVADO"


SLUG_PATTERN = r"^[a-z0-9-]+$"


def normalizar_tags(tags: list[str]) -> list[str]:
    limpios: list[str] = []
    vistos: set[str] = set()
    for tag in tags:
        if not isinstance(tag, str):
            raise ValueError("Cada etiqueta debe ser texto")
        texto = tag.strip()
        if not texto:
            raise ValueError("Las etiquetas no pueden estar vacías")
        if len(texto) > 40:
            raise ValueError("Cada etiqueta admite como máximo 40 caracteres")
        clave = texto.casefold()
        if clave in vistos:
            continue
        vistos.add(clave)
        limpios.append(texto)
    if len(limpios) > 20:
        raise ValueError("Se admiten como máximo 20 etiquetas")
    return limpios


class ContentWrite(BaseModel):
    """Campos editables. El estado y el id los controla el servidor."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    slug: str = Field(min_length=1, max_length=160, pattern=SLUG_PATTERN)
    destino: Destino
    seccion: Seccion
    content: str = Field(default="", max_length=100_000)
    tags: list[str] = Field(default_factory=list)

    @field_validator("title", "slug", mode="before")
    @classmethod
    def recortar_obligatorios(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("tags")
    @classmethod
    def validar_tags(cls, tags: list[str]) -> list[str]:
        return normalizar_tags(tags)

    @model_validator(mode="after")
    def coherencia_destino_seccion(self) -> "ContentWrite":
        if self.destino == Destino.BLOG and self.seccion != Seccion.NINGUNA:
            raise ValueError("Un contenido de destino BLOG debe usar la sección NINGUNA")
        if self.destino == Destino.LANDING and self.seccion == Seccion.NINGUNA:
            raise ValueError(
                "Un contenido de destino LANDING requiere sección PERFIL, PROYECTO, EVENTO o CERTIFICACION"
            )
        return self


class ContentCreate(ContentWrite):
    """Cuerpo de POST /api/v1/items. El registro nace siempre en BORRADOR."""


class ContentUpdate(ContentWrite):
    """Cuerpo de PUT /api/v1/items/{item_id}. No cambia el estado."""


class ContentItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str
    title: str
    slug: str
    destino: Destino
    seccion: Seccion
    content: str
    tags: list[str]
    status: Status
    created_at: str
    published_at: str | None


class ItemListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ContentItemOut]
    total: int
    limit: int
    offset: int


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=60)
    password: str = Field(min_length=1, max_length=200)


class SessionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    token_type: str = "bearer"
    username: str
    expires_at: str


class SessionVerifyOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authenticated: bool
    username: str
    auth_mode: str
    expires_at: str | None = None


class SyncOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    imported: int
    exported_published: int
    export_path: str

