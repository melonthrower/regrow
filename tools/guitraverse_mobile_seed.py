"""Manifest-driven synthetic seed and whole-AVD snapshot utility.

This is out-of-band environment setup.  It never creates exploration Attempts,
graph edges, Capabilities, or instruction trajectory records.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import datetime as dt
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import shlex
import struct
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable, Mapping, Sequence
import wave

from PIL import Image, ImageDraw
import yaml


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "data" / "dev_seed" / "guitraverse_mobile_seed_v1.yaml"
DEFAULT_REPORT_ROOT = ROOT / "artifacts" / "guitraverse_seed_reports"
PROFILE_RE = re.compile(r"^guitraverse_mobile_seed_v[1-9]\d*$")
AVD_RE = re.compile(r"^guitraverse_mobile_seed$")
SERIAL_RE = re.compile(r"^emulator-\d{4,5}$")
RESERVED_NUMBER_RE = re.compile(r"^55501\d{2}$")
PACKAGE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ALLOWED_DEVICE_ROOTS = {"DCIM", "Documents", "Download", "Music", "Pictures"}
FORBIDDEN_KEY_PARTS = {"api_key", "password", "secret", "token", "credential"}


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


def _expect_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ManifestError(f"{label} must be a mapping")
    return value


def _expect_keys(value: Mapping[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ManifestError(f"{label} has unsupported fields: {', '.join(unknown)}")


def _text(value: Any, label: str) -> str:
    result = str(value or "").strip()
    if not result:
        raise ManifestError(f"{label} must be non-empty")
    return result


def _check_synthetic_text(value: Any, label: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            lowered = str(key).casefold()
            if any(part in lowered for part in FORBIDDEN_KEY_PARTS):
                raise ManifestError(f"{label} contains credential field {key}")
            _check_synthetic_text(item, f"{label}.{key}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for index, item in enumerate(value):
            _check_synthetic_text(item, f"{label}[{index}]")
        return
    if not isinstance(value, str):
        return
    if re.search(r"https?://", value, flags=re.IGNORECASE):
        raise ManifestError(f"{label} contains URL")
    if re.search(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b", value):
        raise ManifestError(f"{label} contains email")


def _device_path(value: Any, label: str) -> str:
    text = _text(value, label).replace("\\", "/")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        raise ManifestError(f"{label} must be a safe relative device path")
    if path.parts[0] not in ALLOWED_DEVICE_ROOTS:
        raise ManifestError(f"{label} uses an unsupported device root")
    return str(path)


def _unique(values: Iterable[str], label: str) -> None:
    items = list(values)
    if len(items) != len(set(items)):
        raise ManifestError(f"{label} contains duplicate values")


def load_manifest(path: Path | str = DEFAULT_MANIFEST) -> SeedManifest:
    manifest_path = Path(path)
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ManifestError(f"manifest unavailable: {type(exc).__name__}") from exc
    payload = _expect_mapping(raw, "manifest")
    _expect_keys(payload, {
        "schema", "profile", "avd_name", "snapshot_name",
        "required_packages", "system", "contacts", "files", "messages",
        "calendar", "photos",
    }, "manifest")
    _check_synthetic_text(payload, "manifest")

    schema = _text(payload.get("schema"), "schema")
    if schema != "guitraverse.mobile_seed.v1":
        raise ManifestError("schema must be guitraverse.mobile_seed.v1")
    profile = _text(payload.get("profile"), "profile")
    if not PROFILE_RE.fullmatch(profile):
        raise ManifestError("profile must be versioned as guitraverse_mobile_seed_vN")
    avd_name = _text(payload.get("avd_name"), "avd_name")
    if not AVD_RE.fullmatch(avd_name):
        raise ManifestError("AVD name must be the dedicated guitraverse_mobile_seed")
    snapshot_name = _text(payload.get("snapshot_name"), "snapshot_name")
    if snapshot_name != profile or not PROFILE_RE.fullmatch(snapshot_name):
        raise ManifestError("snapshot must match the versioned profile")

    package_values = payload.get("required_packages")
    if not isinstance(package_values, list) or not package_values:
        raise ManifestError("required_packages must be a non-empty list")
    packages = tuple(_text(item, "required package") for item in package_values)
    _unique(packages, "required_packages")
    if any(not PACKAGE_RE.fullmatch(item) for item in packages):
        raise ManifestError("required package name is invalid")

    system_raw = _expect_mapping(payload.get("system"), "system")
    _expect_keys(system_raw, {"airplane_mode", "wifi", "rotation", "locale"}, "system")
    if not isinstance(system_raw.get("airplane_mode"), bool) or not isinstance(
            system_raw.get("wifi"), bool):
        raise ManifestError("system airplane_mode and wifi must be boolean")
    rotation = _text(system_raw.get("rotation"), "system.rotation")
    locale = _text(system_raw.get("locale"), "system.locale")
    if rotation != "portrait" or locale != "en-US":
        raise ManifestError("system requires portrait and en-US")
    system = SystemSeed(
        bool(system_raw["airplane_mode"]), bool(system_raw["wifi"]),
        rotation, locale,
    )

    contacts: list[ContactSeed] = []
    for index, item in enumerate(payload.get("contacts") or []):
        value = _expect_mapping(item, f"contacts[{index}]")
        _expect_keys(value, {"name", "number"}, f"contacts[{index}]")
        name = _text(value.get("name"), f"contacts[{index}].name")
        number = _text(value.get("number"), f"contacts[{index}].number")
        if not name.startswith("GUITRAVERSE Seed "):
            raise ManifestError("contact names must use the GUITRAVERSE Seed prefix")
        if not RESERVED_NUMBER_RE.fullmatch(number):
            raise ManifestError("contact number must use the reserved 55501xx range")
        contacts.append(ContactSeed(name, number))
    if not contacts:
        raise ManifestError("contacts must be non-empty")
    _unique((item.name for item in contacts), "contact names")
    _unique((item.number for item in contacts), "contact numbers")

    files: list[FileSeed] = []
    for index, item in enumerate(payload.get("files") or []):
        value = _expect_mapping(item, f"files[{index}]")
        _expect_keys(value, {"path", "kind", "content", "title"}, f"files[{index}]")
        path_value = _device_path(value.get("path"), f"files[{index}].path")
        kind = _text(value.get("kind"), f"files[{index}].kind")
        if kind not in {"text", "pdf", "image", "audio"}:
            raise ManifestError(f"files[{index}].kind is unsupported")
        content = str(value.get("content") or "")
        title = str(value.get("title") or "").strip()
        if kind == "text" and not content:
            raise ManifestError("text file content must be non-empty")
        if kind != "text" and not title.startswith("GUITRAVERSE Seed "):
            raise ManifestError("generated file title must use GUITRAVERSE Seed")
        files.append(FileSeed(path_value, kind, content, title))
    if not files:
        raise ManifestError("files must be non-empty")
    _unique((item.path for item in files), "file paths")

    contact_numbers = {item.number for item in contacts}
    messages: list[MessageSeed] = []
    for index, item in enumerate(payload.get("messages") or []):
        value = _expect_mapping(item, f"messages[{index}]")
        _expect_keys(value, {"from", "body"}, f"messages[{index}]")
        sender = _text(value.get("from"), f"messages[{index}].from")
        body = _text(value.get("body"), f"messages[{index}].body")
        if sender not in contact_numbers:
            raise ManifestError("message sender must be a reserved seed contact")
        messages.append(MessageSeed(sender, body))
    _unique((f"{item.sender}\0{item.body}" for item in messages), "messages")

    calendar: list[CalendarSeed] = []
    for index, item in enumerate(payload.get("calendar") or []):
        value = _expect_mapping(item, f"calendar[{index}]")
        _expect_keys(value, {
            "title", "offset_days", "hour", "duration_minutes",
        }, f"calendar[{index}]")
        title = _text(value.get("title"), f"calendar[{index}].title")
        if not title.startswith("GUITRAVERSE Seed "):
            raise ManifestError("calendar title must use GUITRAVERSE Seed")
        offset = int(value.get("offset_days", -1))
        hour = int(value.get("hour", -1))
        duration = int(value.get("duration_minutes", 0))
        if not 0 <= offset <= 31 or not 0 <= hour <= 23 or not 15 <= duration <= 480:
            raise ManifestError("calendar offset/hour/duration is out of range")
        calendar.append(CalendarSeed(title, offset, hour, duration))
    _unique((item.title for item in calendar), "calendar titles")

    photos: list[PhotoSeed] = []
    for index, item in enumerate(payload.get("photos") or []):
        value = _expect_mapping(item, f"photos[{index}]")
        _expect_keys(value, {"path", "label", "color"}, f"photos[{index}]")
        photo_path = _device_path(value.get("path"), f"photos[{index}].path")
        label = _text(value.get("label"), f"photos[{index}].label")
        color = _text(value.get("color"), f"photos[{index}].color")
        if not label.startswith("GUITRAVERSE Seed ") or not COLOR_RE.fullmatch(color):
            raise ManifestError("photo label/color is invalid")
        photos.append(PhotoSeed(photo_path, label, color))
    _unique((item.path for item in photos), "photo paths")
    _unique([item.path for item in files] + [item.path for item in photos], "all seed paths")

    return SeedManifest(
        schema, profile, avd_name, snapshot_name, packages, system,
        tuple(contacts), tuple(files), tuple(messages), tuple(calendar),
        tuple(photos),
    )


def canonical_manifest_digest(manifest: SeedManifest) -> str:
    encoded = json.dumps(
        asdict(manifest), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_seed_plan(manifest: SeedManifest) -> dict[str, Any]:
    return {
        "schema": "guitraverse.mobile_seed.plan.v1",
        "profile": manifest.profile,
        "avd_name": manifest.avd_name,
        "snapshot_name": manifest.snapshot_name,
        "manifest_digest": canonical_manifest_digest(manifest),
        "required_packages": list(manifest.required_packages),
        "preflight": [
            "exact local emulator serial", "exact dedicated AVD",
            "boot completed", "locale en-US", "required packages installed",
        ],
        "mutations": [
            {"kind": "system_settings", "count": 4},
            {"kind": "contacts", "count": len(manifest.contacts)},
            {"kind": "files", "count": len(manifest.files)},
            {"kind": "inbound_sms", "count": len(manifest.messages)},
            {"kind": "calendar", "count": len(manifest.calendar)},
            {"kind": "photos", "count": len(manifest.photos)},
            {"kind": "media_scan", "count": len(manifest.files) + len(manifest.photos)},
        ],
    }


class AdbClient:
    def __init__(
        self,
        adb_path: str,
        serial: str,
        *,
        run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.adb_path = str(adb_path)
        self.serial = str(serial)
        self.run_command = run_command
        self.history: list[list[str]] = []

    def run(self, *args: str, timeout: float = 30, check: bool = True) -> str:
        argv = [self.adb_path, "-s", self.serial, *map(str, args)]
        self.history.append(argv)
        result = self.run_command(
            argv, capture_output=True, text=True, timeout=timeout)
        output = f"{result.stdout or ''}{result.stderr or ''}"
        if check and result.returncode != 0:
            raise DeviceGuardError(
                f"ADB command failed ({' '.join(args[:3])}): {output.strip()[:300]}")
        return output

    def push(self, local_path: Path, remote_path: str) -> str:
        return self.run("push", str(local_path), remote_path, timeout=120)


def _avd_name(output: str) -> str:
    lines = [line.strip() for line in output.splitlines()
             if line.strip() and line.strip().upper() != "OK"]
    return lines[0] if lines else ""


def preflight_device(manifest: SeedManifest, adb: AdbClient) -> DeviceIdentity:
    if not SERIAL_RE.fullmatch(adb.serial):
        raise DeviceGuardError("seed mutations require a local emulator-<port> serial")
    if adb.run("get-state").strip() != "device":
        raise DeviceGuardError("device is not online")
    actual_avd = _avd_name(adb.run("emu", "avd", "name"))
    if actual_avd != manifest.avd_name:
        raise DeviceGuardError(
            f"AVD mismatch: expected {manifest.avd_name}, got {actual_avd or 'unknown'}")
    booted = adb.run("shell", "getprop", "sys.boot_completed").strip() == "1"
    if not booted:
        raise DeviceGuardError("emulator boot is incomplete")
    locale = adb.run("shell", "getprop", "persist.sys.locale").strip()
    if not locale:
        locale = adb.run("shell", "getprop", "ro.product.locale").strip()
    if locale != manifest.system.locale:
        raise DeviceGuardError(
            f"locale mismatch: expected {manifest.system.locale}, got {locale or 'unknown'}")
    installed: list[str] = []
    for package in manifest.required_packages:
        output = adb.run("shell", "pm", "path", package, check=False)
        if "package:" not in output:
            raise DeviceGuardError(f"required package is missing: {package}")
        installed.append(package)
    return DeviceIdentity(adb.serial, actual_avd, booted, locale, tuple(installed))


def _query_ok(output: str, expected: Iterable[str]) -> bool:
    normalized = output.casefold()
    return all(str(item).casefold() in normalized for item in expected)


def _content_bind(column: str, value_type: str, value: Any) -> str:
    return f"{column}:{value_type}:{shlex.quote(str(value))}"


def verify_seed(manifest: SeedManifest, adb: AdbClient) -> dict[str, Any]:
    identity = preflight_device(manifest, adb)
    errors: list[str] = []
    airplane = adb.run("shell", "settings", "get", "global", "airplane_mode_on").strip()
    wifi = adb.run("shell", "settings", "get", "global", "wifi_on").strip()
    rotation = adb.run("shell", "settings", "get", "system", "user_rotation").strip()
    if airplane != ("1" if manifest.system.airplane_mode else "0"):
        errors.append("system.airplane_mode")
    if wifi != ("1" if manifest.system.wifi else "0"):
        errors.append("system.wifi")
    if rotation != "0":
        errors.append("system.rotation")
    domains: dict[str, bool] = {"system": not errors}

    contacts = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.contacts/data", "--projection",
        "raw_contact_id:mimetype:data1")
    domains["contacts"] = _query_ok(
        contacts, [value for item in manifest.contacts for value in (item.name, item.number)])

    file_results = []
    for item in manifest.files:
        remote = PurePosixPath("/sdcard") / item.path
        output = adb.run(
            "shell", "find", str(remote.parent), "-maxdepth", "1",
            "-type", "f", "-name", remote.name, "-print", check=False)
        file_results.append(any(
            line.strip() == str(remote) for line in output.splitlines()))
    domains["files"] = all(file_results)

    messages = adb.run(
        "shell", "content", "query", "--uri", "content://sms/inbox",
        "--projection", "address:body")
    domains["messages"] = _query_ok(
        messages, [value for item in manifest.messages for value in (item.sender, item.body)])

    events = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.calendar/events", "--projection", "title")
    domains["calendar"] = _query_ok(events, [item.title for item in manifest.calendar])

    images = adb.run(
        "shell", "content", "query", "--uri",
        "content://media/external/images/media", "--projection", "_display_name")
    photos_ok = _query_ok(images, [PurePosixPath(item.path).name for item in manifest.photos])
    audio_files = [item for item in manifest.files if item.kind == "audio"]
    if audio_files:
        audio = adb.run(
            "shell", "content", "query", "--uri",
            "content://media/external/audio/media", "--projection", "_display_name")
        photos_ok = photos_ok and _query_ok(
            audio, [PurePosixPath(item.path).name for item in audio_files])
    domains["photos"] = photos_ok
    for name, ok in domains.items():
        if not ok:
            errors.append(name)
    return {
        "schema": "guitraverse.mobile_seed.verify.v1",
        "profile": manifest.profile,
        "manifest_digest": canonical_manifest_digest(manifest),
        "device": asdict(identity),
        "ok": not errors,
        "domains": domains,
        "errors": list(dict.fromkeys(errors)),
    }


def _make_pdf(path: Path, title: str) -> None:
    escaped = title.replace("(", "[").replace(")", "]")
    content = f"BT /F1 22 Tf 72 700 Td ({escaped}) Tj ET".encode("ascii")
    body = (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
        b"/Resources<</Font<</F1 5 0 R>>>>/Contents 4 0 R>>endobj\n"
        + f"4 0 obj<</Length {len(content)}>>stream\n".encode("ascii")
        + content
        + b"\nendstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    path.write_bytes(body)


def _make_image(path: Path, label: str, color: str) -> None:
    image = Image.new("RGB", (1080, 1440), color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((60, 620, 1020, 820), fill="#20252b")
    draw.text((90, 700), label, fill="white")
    image.save(path, "PNG" if path.suffix.casefold() == ".png" else "JPEG")


def _make_audio(path: Path, title: str) -> None:
    del title
    sample_rate = 8000
    frame_count = sample_rate * 2
    frames = bytearray()
    for index in range(frame_count):
        value = round(12000 * math.sin(2 * math.pi * 440 * index / sample_rate))
        frames.extend(struct.pack("<h", value))
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(bytes(frames))


def _local_assets(manifest: SeedManifest, root: Path) -> dict[str, Path]:
    assets: dict[str, Path] = {}
    for item in manifest.files:
        local = root / PurePosixPath(item.path).name
        if item.kind == "text":
            local.write_text(item.content, encoding="utf-8")
        elif item.kind == "pdf":
            _make_pdf(local, item.title)
        elif item.kind == "image":
            _make_image(local, item.title, "#3f7f5f")
        else:
            _make_audio(local, item.title)
        assets[item.path] = local
    for item in manifest.photos:
        local = root / PurePosixPath(item.path).name
        _make_image(local, item.label, item.color)
        assets[item.path] = local
    return assets


def _apply_system(manifest: SeedManifest, adb: AdbClient) -> None:
    airplane = "enable" if manifest.system.airplane_mode else "disable"
    wifi = "enable" if manifest.system.wifi else "disable"
    adb.run("shell", "cmd", "connectivity", "airplane-mode", airplane)
    adb.run("shell", "svc", "wifi", wifi)
    adb.run("shell", "settings", "put", "system", "accelerometer_rotation", "0")
    adb.run("shell", "settings", "put", "system", "user_rotation", "0")


def _apply_contacts(manifest: SeedManifest, adb: AdbClient) -> None:
    existing = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.contacts/data", "--projection",
        "raw_contact_id:mimetype:data1", check=False)
    used_raw_ids = {
        match.group(1)
        for line in existing.splitlines()
        if "mimetype=vnd.android.cursor.item/phone_v2" in line
        for match in [re.search(r"raw_contact_id=(\d+)", line)]
        if match is not None
    }
    for contact in manifest.contacts:
        if contact.name in existing and contact.number in existing:
            continue
        raw = adb.run(
            "shell", "content", "query", "--uri",
            "content://com.android.contacts/raw_contacts", "--projection",
            "_id:account_name:account_type", check=False)
        raw_ids = {
            match.group(1)
            for line in raw.splitlines()
            if "account_name=GUITRAVERSE" in line
            for match in [re.search(r"_id=(\d+)", line)]
            if match is not None
        }
        unused = sorted(raw_ids - used_raw_ids, key=int)
        if unused:
            raw_id = unused[0]
        else:
            inserted = adb.run(
                "shell", "content", "insert", "--uri",
                "content://com.android.contacts/raw_contacts",
                "--bind", _content_bind("account_name", "s", "GUITRAVERSE"),
                "--bind", _content_bind("account_type", "s", "LOCAL"),
            )
            match = re.search(r"raw_contacts/(\d+)", inserted)
            if match is not None:
                raw_id = match.group(1)
            else:
                refreshed = adb.run(
                    "shell", "content", "query", "--uri",
                    "content://com.android.contacts/raw_contacts", "--projection",
                    "_id:account_name:account_type", check=False)
                refreshed_ids = {
                    item.group(1)
                    for line in refreshed.splitlines()
                    if "account_name=GUITRAVERSE" in line
                    for item in [re.search(r"_id=(\d+)", line)]
                    if item is not None
                }
                new_ids = sorted(
                    refreshed_ids - raw_ids - used_raw_ids, key=int)
                if not new_ids:
                    raise DeviceGuardError(
                        "contact provider did not return a raw contact id")
                raw_id = new_ids[-1]
        adb.run(
            "shell", "content", "insert", "--uri",
            "content://com.android.contacts/data",
            "--bind", _content_bind("raw_contact_id", "i", raw_id),
            "--bind", _content_bind(
                "mimetype", "s", "vnd.android.cursor.item/name"),
            "--bind", _content_bind("data1", "s", contact.name),
        )
        adb.run(
            "shell", "content", "insert", "--uri",
            "content://com.android.contacts/data",
            "--bind", _content_bind("raw_contact_id", "i", raw_id),
            "--bind", _content_bind(
                "mimetype", "s", "vnd.android.cursor.item/phone_v2"),
            "--bind", _content_bind("data1", "s", contact.number),
            "--bind", _content_bind("data2", "i", 2),
        )
        used_raw_ids.add(raw_id)
        existing += f"\n{contact.name} {contact.number}"
    _deduplicate_seed_contact_rows(manifest, adb)


def _deduplicate_seed_contact_rows(
    manifest: SeedManifest,
    adb: AdbClient,
) -> None:
    raw = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.contacts/raw_contacts", "--projection",
        "_id:account_name:account_type", check=False)
    raw_ids = {
        match.group(1)
        for line in raw.splitlines()
        if "account_name=GUITRAVERSE" in line
        for match in [re.search(r"_id=(\d+)", line)]
        if match is not None
    }
    data = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.contacts/data", "--projection",
        "_id:raw_contact_id:mimetype:data1", check=False)
    allowed_values = {
        "vnd.android.cursor.item/name": {
            contact.name for contact in manifest.contacts},
        "vnd.android.cursor.item/phone_v2": {
            contact.number for contact in manifest.contacts},
    }
    groups: dict[tuple[str, str, str], list[int]] = {}
    for line in data.splitlines():
        data_id = re.search(r"(?:^| )_id=(\d+)", line)
        raw_id = re.search(r"raw_contact_id=(\d+)", line)
        mimetype = re.search(r"mimetype=([^,]+)", line)
        value = re.search(r"data1=(.*)$", line)
        if not all((data_id, raw_id, mimetype, value)):
            continue
        raw_value = raw_id.group(1)
        mime_value = mimetype.group(1)
        data_value = value.group(1)
        if (raw_value not in raw_ids
                or data_value not in allowed_values.get(mime_value, set())):
            continue
        groups.setdefault(
            (raw_value, mime_value, data_value), []).append(
                int(data_id.group(1)))
    for ids in groups.values():
        for duplicate_id in sorted(ids)[1:]:
            adb.run(
                "shell", "content", "delete", "--uri",
                "content://com.android.contacts/data", "--where",
                f"_id={duplicate_id}")


def _push_assets(manifest: SeedManifest, adb: AdbClient, assets: Mapping[str, Path]) -> None:
    for relative, local in assets.items():
        remote = f"/sdcard/{relative}"
        adb.run("shell", "mkdir", "-p", str(PurePosixPath(remote).parent))
        adb.push(local, remote)


def _apply_messages(manifest: SeedManifest, adb: AdbClient) -> None:
    existing = adb.run(
        "shell", "content", "query", "--uri", "content://sms/inbox",
        "--projection", "address:body", check=False)
    for message in manifest.messages:
        if message.sender in existing and message.body in existing:
            continue
        adb.run("emu", "sms", "send", message.sender, message.body)


def _calendar_id(adb: AdbClient) -> str:
    output = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.calendar/calendars", "--projection",
        "_id:account_name:calendar_displayName", check=False)
    match = re.search(
        r"_id=(\d+)[^\n]*(?:account_name|calendar_displayName)=GUITRAVERSE",
        output,
    )
    if match:
        return match.group(1)
    uri = (
        "content://com.android.calendar/calendars?caller_is_syncadapter=true"
        "&account_name=GUITRAVERSE&account_type=LOCAL"
    )
    adb.run(
        "shell", "content", "insert", "--uri", shlex.quote(uri),
        "--bind", _content_bind("account_name", "s", "GUITRAVERSE"),
        "--bind", _content_bind("account_type", "s", "LOCAL"),
        "--bind", _content_bind("name", "s", "GUITRAVERSE"),
        "--bind", _content_bind(
            "calendar_displayName", "s", "GUITRAVERSE"),
        "--bind", _content_bind("calendar_color", "i", -12627531),
        "--bind", _content_bind("calendar_access_level", "i", 700),
        "--bind", _content_bind("ownerAccount", "s", "GUITRAVERSE"),
        "--bind", _content_bind("visible", "i", 1),
        "--bind", _content_bind("sync_events", "i", 1),
    )
    output = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.calendar/calendars", "--projection",
        "_id:account_name:calendar_displayName")
    match = re.search(r"_id=(\d+)[^\n]*GUITRAVERSE", output)
    if match is None:
        raise DeviceGuardError("calendar provider did not return the seed calendar id")
    return match.group(1)


def _apply_calendar(manifest: SeedManifest, adb: AdbClient) -> None:
    existing = adb.run(
        "shell", "content", "query", "--uri",
        "content://com.android.calendar/events", "--projection", "title",
        check=False)
    calendar_id = _calendar_id(adb)
    today = dt.datetime.now(dt.timezone.utc).date()
    for event in manifest.calendar:
        if event.title in existing:
            continue
        start = dt.datetime.combine(
            today + dt.timedelta(days=event.offset_days),
            dt.time(event.hour, 0), tzinfo=dt.timezone.utc)
        end = start + dt.timedelta(minutes=event.duration_minutes)
        adb.run(
            "shell", "content", "insert", "--uri",
            "content://com.android.calendar/events",
            "--bind", _content_bind("calendar_id", "i", calendar_id),
            "--bind", _content_bind("title", "s", event.title),
            "--bind", _content_bind(
                "dtstart", "l", round(start.timestamp() * 1000)),
            "--bind", _content_bind(
                "dtend", "l", round(end.timestamp() * 1000)),
            "--bind", _content_bind("eventTimezone", "s", "UTC"),
        )


def _scan_media(manifest: SeedManifest, adb: AdbClient) -> None:
    for relative in [item.path for item in manifest.files] + [
            item.path for item in manifest.photos]:
        adb.run(
            "shell", "am", "broadcast", "-a",
            "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d",
            f"file:///sdcard/{relative}", check=False)


def apply_seed(
    manifest: SeedManifest,
    adb: AdbClient,
    *,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != manifest.profile:
        raise DeviceGuardError(
            f"apply confirmation must exactly equal {manifest.profile}")
    identity = preflight_device(manifest, adb)
    with tempfile.TemporaryDirectory(prefix="guitraverse_seed_") as directory:
        assets = _local_assets(manifest, Path(directory))
        _apply_system(manifest, adb)
        _apply_contacts(manifest, adb)
        _push_assets(manifest, adb, assets)
        _apply_messages(manifest, adb)
        _apply_calendar(manifest, adb)
        _scan_media(manifest, adb)
    result = verify_seed(manifest, adb)
    result["applied_to"] = asdict(identity)
    return result


def _snapshot(
    manifest: SeedManifest,
    adb: AdbClient,
    *,
    action: str,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != manifest.snapshot_name:
        raise DeviceGuardError(
            f"snapshot confirmation must exactly equal {manifest.snapshot_name}")
    identity = preflight_device(manifest, adb)
    adb.run("emu", "avd", "snapshot", action, manifest.snapshot_name, timeout=180)
    snapshots = adb.run("emu", "avd", "snapshot", "list", timeout=60)
    return {
        "schema": "guitraverse.mobile_seed.snapshot.v1",
        "action": action,
        "snapshot_name": manifest.snapshot_name,
        "device": asdict(identity),
        "listed": manifest.snapshot_name in snapshots,
    }


def save_snapshot(
    manifest: SeedManifest, adb: AdbClient, *, confirmation: str,
) -> dict[str, Any]:
    return _snapshot(
        manifest, adb, action="save", confirmation=confirmation)


def load_snapshot(
    manifest: SeedManifest, adb: AdbClient, *, confirmation: str,
) -> dict[str, Any]:
    return _snapshot(
        manifest, adb, action="load", confirmation=confirmation)


def _report_path(root: Path, profile: str, command: str) -> Path:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = root / profile
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{timestamp}_{command}.json"


def _write_report(
    root: Path,
    manifest: SeedManifest,
    command: str,
    result: Mapping[str, Any],
    history: Sequence[Sequence[str]] = (),
) -> Path:
    payload = {
        "schema": "guitraverse.mobile_seed.report.v1",
        "command": command,
        "profile": manifest.profile,
        "manifest_digest": canonical_manifest_digest(manifest),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "result": result,
        "adb_commands": [list(item[3:]) for item in history],
    }
    path = _report_path(root, manifest.profile, command)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--report-root", type=Path, default=DEFAULT_REPORT_ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    for name in ("apply", "verify", "snapshot-save", "snapshot-load"):
        command = sub.add_parser(name)
        command.add_argument("--adb", default="adb")
        command.add_argument("--serial", required=True)
        if name == "apply":
            command.add_argument("--confirm-apply", default="")
        elif name.startswith("snapshot-"):
            command.add_argument("--confirm-snapshot", default="")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    args = _parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        if args.command == "plan":
            result = build_seed_plan(manifest)
            history: Sequence[Sequence[str]] = ()
        else:
            adb = AdbClient(args.adb, args.serial, run_command=run_command)
            if args.command == "apply":
                result = apply_seed(
                    manifest, adb, confirmation=args.confirm_apply)
            elif args.command == "verify":
                result = verify_seed(manifest, adb)
            elif args.command == "snapshot-save":
                result = save_snapshot(
                    manifest, adb, confirmation=args.confirm_snapshot)
            else:
                result = load_snapshot(
                    manifest, adb, confirmation=args.confirm_snapshot)
            history = adb.history
        report = _write_report(
            args.report_root, manifest, args.command, result, history)
        print(json.dumps({"result": result, "report": str(report)},
                         ensure_ascii=False, indent=2))
        return 0 if bool(result.get("ok", True)) else 3
    except (ManifestError, DeviceGuardError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_MANIFEST", "AdbClient", "DeviceGuardError", "DeviceIdentity",
    "ManifestError", "SeedManifest", "apply_seed", "build_seed_plan",
    "canonical_manifest_digest", "load_manifest", "load_snapshot", "main",
    "preflight_device", "save_snapshot", "verify_seed",
]
