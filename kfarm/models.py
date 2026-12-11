from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH
from .domain import MAX_ID, MIMES

ID = Annotated[int, Field(ge=0, le=MAX_ID)]
Threads = Annotated[int, Field(ge=1, le=128)]
RPS = Annotated[int, Field(ge=1, le=250)]
Short = Annotated[str, Field(min_length=1, max_length=80)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    username: Short
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class Registration(Input):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class Job(Input):
    mode: Literal["scan", "download"] = "download"
    name: Short
    range: str = Field(max_length=60)
    worker_ids: list[UUID] = Field(min_length=1, max_length=128)
    block_size: int = Field(default=1000, ge=1, le=10000)
    threads: Threads = 4
    timeout: int = Field(default=20, ge=1, le=120)
    retries: int = Field(default=4, ge=0, le=10)
    scan_rps: RPS = 20
    download_rps: RPS = 8
    max_downloads: Threads = 16
    max_ids: int | None = Field(default=None, ge=1, le=MAX_ID)
    stop_missing: int | None = Field(default=None, ge=1, le=1000000)
    max_seconds: int | None = Field(default=None, ge=5, le=2592000)


class JobPatch(Input):
    worker_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=128)
    threads: Threads | None = None
    scan_rps: RPS | None = None
    download_rps: RPS | None = None
    max_downloads: Threads | None = None


class WorkerSettings(Input):
    enabled: bool | None = None
    threads: Threads | None = None
    request_rps: RPS | None = None


    @model_validator(mode="after")
    def required_values(self):
        if any(key in self.model_fields_set and getattr(self, key) is None for key in ("enabled", "request_rps")):
            raise ValueError("Поле обязательно")
        return self


class WorkerProvision(Input):
    name: Short
    host: str = Field(max_length=45)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    host_key: str = Field(min_length=40, max_length=1500)
    auth: Literal["password", "key"]
    credential: str = Field(min_length=1, max_length=16384)
    storage_path: str = Field(default="/srv/kfarm", max_length=180)
    threads: Threads | None = None
    request_rps: RPS = 20
    min_free_space_gb: int = Field(default=2, ge=0, le=100000)
    min_ram_mb: int = Field(default=128, ge=16, le=262144)


class Heartbeat(Input):
    version: str = Field(pattern=r"^[0-9]{1,6}$")
    cpu: float = Field(ge=0, le=100)
    ram_percent: float = Field(ge=0, le=100)
    ram_free: int = Field(ge=0, le=2**60)
    disk_free: int = Field(ge=0, le=2**60)
    disk_total: int = Field(ge=0, le=2**60)
    ram_total: int = Field(ge=0, le=2**60)
    swap_used: int = Field(ge=0, le=2**60)
    net_rx: int = Field(ge=0, le=2**60)
    net_tx: int = Field(ge=0, le=2**60)
    disk_read: int = Field(ge=0, le=2**60)
    disk_write: int = Field(ge=0, le=2**60)
    load: float = Field(ge=0, le=100000)
    open_files: int = Field(ge=0, le=1000000)
    active_connections: int = Field(ge=0, le=1000000)
    uptime: int = Field(ge=0, le=2**40)
    inflight: int = Field(ge=0, le=128)


class Lease(Input):
    ticket_id: UUID
    epoch: int = Field(ge=1, le=2147483647)


class Metadata(Input):
    title: str = Field(min_length=1, max_length=250)
    download_allowed: bool
    delivery: Literal["file", "hls"] = "file"
    mime: str | None = None
    bytes: int | None = Field(default=None, ge=1, le=2**50)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # These URLs are populated by the coordinator after validation.
    provider_video_id: str | None = Field(default=None, max_length=36)
    provider_asset_id: str | None = Field(default=None, max_length=36)
    provider_md5: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    source_url: str | None = Field(default=None, max_length=512)
    download_url: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def allowed_download(self):
        if self.delivery == "hls":
            if not (self.download_allowed and self.mime == "video/mp4"
                    and self.provider_video_id and self.provider_asset_id):
                raise ValueError("Для HLS требуется разрешённый источник Kinescope")
            return self
        checksum = self.sha256 or (self.provider_md5 and self.provider_video_id and self.provider_asset_id)
        if self.download_allowed and (self.mime not in MIMES or not self.bytes or not checksum):
            raise ValueError("Размер, MIME и контрольная сумма обязательны для загрузок")
        return self


class SourceCheck(Lease):
    external_id: ID


class Check(Lease):
    external_id: ID
    status: Literal["not_found", "forbidden", "found", "skipped", "failed", "timeout",
                    "network", "rate_limited", "upstream", "interrupted"]
    http_status: int | None = Field(default=None, ge=100, le=599)
    retry_after: int = Field(default=0, ge=0, le=2147483647)
    duration_ms: int = Field(default=0, ge=0, le=1200000)
    metadata: Metadata | None = None

    @model_validator(mode="after")
    def consistent_metadata(self):
        if (self.status == "found") != (self.metadata is not None):
            raise ValueError("Метаданные допустимы только для найденного материала")
        return self


class DownloadResult(Lease):
    status: Literal["completed", "disk", "memory", "timeout", "network", "rate_limited", "upstream",
                    "interrupted", "forbidden", "skipped", "integrity", "failed"]
    bytes: int = Field(default=0, ge=0, le=2**50)
    http_status: int | None = Field(default=None, ge=100, le=599)
    provider_md5: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    retry_after: int = Field(default=0, ge=0, le=2147483647)


class FileProgress(Lease):
    phase: Literal["video", "audio", "assembling", "verifying"] | None = None
    bytes: int = Field(ge=0, le=2**50)
