from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


class ManifestError(ValueError):
    pass


class DeviceGuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class SystemSeed:
    airplane_mode: bool
    wifi: bool
    rotation: str
    locale: str


@dataclass(frozen=True)
class ContactSeed:
    name: str
    number: str


@dataclass(frozen=True)
class FileSeed:
    path: str
    kind: str
    content: str = ""
    title: str = ""


@dataclass(frozen=True)
class MessageSeed:
    sender: str
    body: str


@dataclass(frozen=True)
class CalendarSeed:
    title: str
    offset_days: int
    hour: int
    duration_minutes: int


@dataclass(frozen=True)
class PhotoSeed:
    path: str
    label: str
    color: str


@dataclass(frozen=True)
class SeedManifest:
    schema: str
    profile: str
    avd_name: str
    snapshot_name: str
    required_packages: tuple[str, ...]
    system: SystemSeed
    contacts: tuple[ContactSeed, ...]
    files: tuple[FileSeed, ...]
    messages: tuple[MessageSeed, ...]
    calendar: tuple[CalendarSeed, ...]
    photos: tuple[PhotoSeed, ...]


@dataclass(frozen=True)
class DeviceIdentity:
    serial: str
    avd_name: str
    boot_completed: bool
    locale: str
    packages: tuple[str, ...]


@dataclass(frozen=True)
class SeedContext:
    serial: str
    avd_name: str
    release_id: str
    manifest_digest: str
    sdk: int
    locale: str
    system_fingerprint: str


@dataclass(frozen=True)
class StageResult:
    app_id: str
    status: Literal["passed", "failed", "skipped"]
    evidence: tuple[str, ...] = ()
    reason: str = ""
