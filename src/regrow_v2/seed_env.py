"""Plan and apply Wave 0 fixtures on a fresh desktop or Android environment."""
import base64
import csv
import inspect
import json
import math
import re
import shlex
import struct
import subprocess
import wave
import zlib
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timezone
from email.generator import Generator
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import requests
from jsonschema import Draft7Validator

from .consolidate import _JsonModel
from .prompts import _STRING, _array, _object

_DESKTOP_HOME = PurePosixPath("/home/user")
_ANDROID_STORAGE = PurePosixPath("/sdcard")
_MAIL_FOLDER = "Inbox"
_MAIL_RECIPIENT = "user@local.example"
_NAME = {"type": "string", "pattern": r"^(?!\.{1,2}$)[^/\x00]+$"}
_MINUTE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}"
_DATETIME = {**_STRING, "pattern": _MINUTE + r":[0-9]{2}$"}
_EVENT_TIME = {**_STRING, "pattern": _MINUTE + "$"}
_BOOL = {"type": "boolean"}
_TEXT_FILES = {"type": "object", "additionalProperties": _STRING,
               "propertyNames": {"pattern": r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[^\x00]+$"}}
_EMAIL = _object(folder={**_STRING, "pattern": r"^(?:Local Folders/)?(?!\.{1,2}$)[^/\x00]+$"}, sender=_STRING, recipient=_STRING, subject=_STRING, body=_STRING,
                 attachments=_array(_object(filename=_STRING, content=_STRING)))
_EMAIL["required"] = ["sender", "subject", "body"]
_FILE_FORMATS = {
    "desktop": {"writer": "docx odt", "calc": "csv ods", "impress": "odp", "gimp": "png", "vlc": "wav m3u",
                "chrome": "html", "gedit": "txt md", "vscode": "py json md txt html csv",
                "files": "docx odt csv ods odp png wav m3u html txt md py json zip"},
    "android": {"markor": "md txt", "gallery": "png", "draw": "png", "retromusic": "wav m3u", "vlc": "wav m3u",
                "opentracks": "gpx", "calendar": "ics", "files": "docx odt csv ods odp png wav m3u html txt md py json zip gpx ics"},
}
_FIELD_OWNERS = {"trash_files": ("files",), "emails": ("thunderbird",), "bookmarks": ("chrome",),
                 "git_repos": ("vscode",), "local_sites": ("chrome",), "settings": ("settings",),
                 "sms": ("simple_sms", "messages"), "alarms": ("clock",), "calendar_events": ("calendar",),
                 "device_state": ("settings",)}
_XML = '<?xml version="1.0" encoding="UTF-8"?>\n'
_ODF_NS = "urn:oasis:names:tc:opendocument:xmlns:"
_ODF_TYPES = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}
_ODF_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def _fixture(required, **optional):
    return {**_object(**required, **optional), "required": list(required)}


def _file_rules(platform, apps):
    prefix = "osworld_" if platform == "desktop" else "android_"
    for name, formats in _FILE_FORMATS[platform].items():
        owner = prefix + name
        if apps and owner not in apps:
            continue
        directory = ""
        if platform == "android":
            folder = {"markor": "Documents/markor", "gallery": "Pictures", "draw": "Pictures",
                      "retromusic": "Music", "vlc": "Music"}.get(name, "(?:Download|Documents)")
            directory = rf"^(?:/sdcard/)?{folder}/"
        extensions = "|".join("".join(f"[{c}{c.upper()}]" for c in ext) for ext in formats.split())
        yield owner, directory + r".*\.(?:" + extensions + ")$"


def _scenario_schema(platform: str, apps: Sequence[str] = ()) -> dict:
    alarm = _fixture({"hour": {"type": "integer", "minimum": 0, "maximum": 23},
                      "minutes": {"type": "integer", "minimum": 0, "maximum": 59}}, message=_STRING)
    file = _fixture({"path": {**_STRING, "minLength": 1}, "content": _STRING}, app=_STRING, mtime=_DATETIME)
    if platform == "desktop":
        file["properties"]["readonly"] = _BOOL
    fields = {
        "desktop": {
            "trash_files": _array(_object(name=_NAME, original_path=_STRING, content=_STRING)),
            "emails": _array(_EMAIL),
            "bookmarks": _array(_object(name=_STRING, url=_STRING)),
            "settings": _array(_object(schema=_STRING, key=_STRING, value=_STRING)),
            "git_repos": _array(_fixture(
                {"path": _STRING, "commits": _array(_object(message=_STRING, files=_TEXT_FILES))},
                branch={**_STRING, "default": "main"}, uncommitted=_TEXT_FILES)),
            "local_sites": _array(_fixture(
                {"port": {"type": "integer", "minimum": 1024, "maximum": 65535}, "root": _STRING, "pages": _TEXT_FILES},
                bookmark_name=_STRING)),
        },
        "android": {
            "sms": _array(_object(sender=_STRING, address=_STRING, body=_STRING)),
            "settings": _array({"oneOf": [
                _object(kind={"const": "uimode"}, value={"enum": ["yes", "no"]}),
                _object(kind={"const": "settings"}, namespace=_STRING, key=_STRING, value=_STRING),
            ]}),
            "alarms": _array(alarm),
            "calendar_events": _array(_fixture({"title": _STRING, "start": _EVENT_TIME, "end": _EVENT_TIME},
                                              location=_STRING, description=_STRING)),
            "device_state": _fixture(
                {}, battery_level={"type": "integer", "minimum": 0, "maximum": 100},
                charging=_BOOL, geo=_object(lat={"type": "number"}, lon={"type": "number"}),
                dnd={"enum": ["off", "priority", "alarms", "none"]}, wifi=_BOOL, bluetooth=_BOOL),
        },
    }[platform]
    files = _array(file)
    if apps:
        prefix = "osworld_" if platform == "desktop" else "android_"
        fields = {key: field for key, field in fields.items() if any(prefix + name in apps for name in _FIELD_OWNERS[key])}
        rules = list(_file_rules(platform, apps))
        if rules:
            file["anyOf"] = [{"required": ["path", "app"], "properties": {"path": {"pattern": pattern}, "app": {"const": owner}}}
                             for owner, pattern in rules]
            file["properties"]["app"] = {"enum": [owner for owner, _ in rules]}
        else:
            files["maxItems"] = 0
    schema = _fixture({"scenario": {"type": "string", "minLength": 1}, "platform": {"type": "string", "enum": [platform]},
                       "files": files}, **fields)
    # _JsonModel treats bare array types as required. Validate optional arrays with Draft7.
    for key, field in schema["properties"].items():
        if key not in schema["required"] and field["type"] == "array":
            field["type"] = ["array"]
    return schema


def _validate_scenario(scenario: dict, platform: str, apps: Sequence[str] = ()) -> dict:
    schema = _scenario_schema(platform, apps)
    error = next(Draft7Validator(schema).iter_errors(scenario), None)
    if error is not None:
        raise ValueError(f"{error.json_path}: {error.message}")
    for item in scenario["files"]:
        home = _DESKTOP_HOME if platform == "desktop" else _ANDROID_STORAGE
        path = PurePosixPath(item["path"])
        validate_guest_rel_path(str(path.relative_to(home) if path.is_absolute() else path))
    return scenario


def _android_file_path(filename: str) -> PurePosixPath:
    path = _ANDROID_STORAGE / filename
    if path.parent == _ANDROID_STORAGE / "Download" and path.suffix.lower() == ".gpx":
        return path.parent / "Tracks" / path.name
    return path


def _repo_root(filename: str) -> PurePosixPath:
    path = _DESKTOP_HOME / filename
    if _DESKTOP_HOME not in path.parents or ".." in path.parts:
        raise ValueError(f"Expected a fixture directory under {_DESKTOP_HOME}: {filename}")
    return path


def validate_guest_rel_path(path: str) -> str:
    if (not isinstance(path, str) or not path.strip() or "\\" in path
            or re.match(r"^[A-Za-z]:", path) or any(ord(char) < 32 for char in path)
            or path.startswith("/") or not PurePosixPath(path).parts or ".." in PurePosixPath(path).parts):
        raise ValueError(f"Expected a safe relative guest path: {path!r}")
    return path


def validate_local_site_urls(texts, local_sites) -> None:
    pages = {}
    for site in local_sites:
        port = site["port"] if "port" in site else urlsplit(site["url"]).port
        pages[port] = {"/", *("/" + key for key in site["pages"])}

    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, (dict, list, tuple)):
            for item in (value.values() if isinstance(value, dict) else value):
                yield from strings(item)

    pattern = r"""http://127\.0\.0\.1:[0-9]+(?:[/?#][^\s"'<>，。；：、！？（）【】《》“”‘’]*)?"""
    for text in strings(texts):
        for raw in re.findall(pattern, text, re.IGNORECASE):
            url = urlsplit(raw)
            valid_paths = pages.get(url.port, ())
            if unquote(url.path or "/") not in valid_paths:
                # English prose may attach punctuation directly to a URL.
                path = urlsplit(raw.rstrip(".,;:!?)]")).path
                if unquote(path or "/") not in valid_paths:
                    raise ValueError(f"Guest URL does not map to a seeded local page: {raw}")


def snapshot_file_checks(checks, read_file_fn) -> dict:
    states = {}
    for check in checks:
        path = validate_guest_rel_path(check["path"])
        if path not in states:
            raw = read_file_fn(path)
            states[path] = None if raw is None else _file_state(path, raw)
    return states


def _file_state(path, raw):
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in {".docx", ".odt", ".ods", ".odp"}:
        member = "word/document.xml" if suffix == ".docx" else "content.xml"
        with ZipFile(BytesIO(raw)) as archive:
            text = "".join(ElementTree.fromstring(archive.read(member)).itertext())
    elif suffix == ".pdf":
        if not raw.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF payload")
        from pypdf import PdfReader

        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(raw)).pages)
    elif suffix in {".txt", ".md", ".csv", ".tsv", ".py", ".json", ".html", ".htm", ".xml", ".svg",
                    ".gpx", ".ics", ".vcf", ".m3u", ".m3u8", ".ini", ".cfg", ".conf", ".yaml", ".yml",
                    ".log", ".rtf"}:
        text = raw.decode("utf-8-sig")
    elif suffix == ".zip":
        with ZipFile(BytesIO(raw)) as archive:
            parts = archive.namelist()
            for member in archive.infolist():
                if not member.is_dir():
                    try:
                        parts.append(archive.read(member).decode("utf-8"))
                    except UnicodeDecodeError:
                        continue
            text = "\n".join(parts)
    elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".xcf", ".wav", ".mp3", ".ogg",
                    ".flac", ".mp4", ".mkv", ".gz"}:
        if not raw:
            raise ValueError(f"Empty {suffix} payload")
        text = ""
    else:
        raise ValueError(f"Unsupported file type: {suffix}")
    return {"sha256": sha256(raw).hexdigest(), "text": text}


def verify_file_checks(checks, before, after) -> list[dict]:
    rows = []
    for check in checks:
        path = check["path"]
        old, new = before[path], after[path]
        both_exist = old is not None and new is not None
        changed = both_exist and old["sha256"] != new["sha256"]
        matched = {"modified": changed, "unchanged": both_exist and not changed,
                   "created": old is None and new is not None}[check["expect"]]
        text = new["text"] if new is not None else ""
        missing = [value for value in check["must_contain"] if value not in text]
        forbidden = [value for value in check["must_not_contain"] if value in text]
        rows.append(dict(path=path, expect=check["expect"], passed=matched and not missing and not forbidden,
                         before_sha256=old["sha256"] if old is not None else None,
                         after_sha256=new["sha256"] if new is not None else None,
                         changed=changed, missing=missing, forbidden_found=forbidden,
                         sha256_matched=matched, text=text[:4000]))
    return rows


def _site_url(site: dict) -> str:
    return f"http://127.0.0.1:{site['port']}/"


def build_base_env(scenario: dict, apps: Sequence[str] = (), *, manifest_path=None) -> dict:
    selected = apps
    _validate_scenario(scenario, scenario["platform"], selected)
    apps = defaultdict(list)
    platform = scenario["platform"]
    desktop = platform == "desktop"
    private_apps = {"android_audiorecorder", "android_broccoli", "android_expense", "android_joplin", "android_tasks"}
    if not desktop and private_apps.intersection(selected):
        path = (Path(manifest_path) if manifest_path is not None else Path(__file__).resolve().parents[2]
                / "artifacts/runs/20261202_v2_sol12/seeds/seeded_android_manifest.json")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))["apps"]
        except FileNotFoundError:
            manifest = {}
        fields = ("name", "title", "kind", "description", "notes", "markdown", "category", "amount",
                  "amount_cents", "currency", "notebook", "priority",
                  "is_completed", "tag", "parent_name", "seconds", "bookmark", "servings", "minutes", "favorite")
        for app in dict.fromkeys(selected):
            if app in private_apps:
                for entity in manifest.get(app, {}).get("entities", []):
                    summary = {k: value[:500] if isinstance(value, str) else value
                               for k, value in entity.items() if k in fields}
                    apps[app].append({"type": "preseeded_entity", **summary})
    default_app = "osworld_files" if desktop else "android_files"
    for item in scenario["files"]:
        path = _DESKTOP_HOME / item["path"] if desktop else _android_file_path(item["path"])
        suffix = path.suffix.lower()
        requested = item.get("app")
        if not selected and not desktop:
            if requested and suffix[1:] not in _FILE_FORMATS["android"].get(requested.removeprefix("android_"), "").split():
                requested = None
        app = requested or next((owner for owner, pattern in _file_rules(platform, selected)
                                 if re.search(pattern, item["path"])), default_app)
        entry = {"type": "file", "name": path.name, "path": str(path)}
        entry.update({key: item[key] for key in ("mtime", "readonly") if key in item})
        if suffix == ".png":
            entry["asset_note"] = "synthetic 160x120 solid/striped RGB PNG (no drawn scene)"
        elif suffix == ".wav":
            entry.update(asset_note="synthetic 20-second 8kHz PCM WAV tone", duration_seconds=20)
        elif suffix == ".zip":
            entry["archive_entries"] = list(_archive_entries(item["content"]))
        else:
            entry["preview"] = item["content"][:1200]
        if not desktop and suffix in (".gpx", ".ics"):
            entry["ready_for_import"] = True
        apps[app].append(entry)
    for item in scenario.get("settings", []):
        apps["osworld_settings" if desktop else "android_settings"].append({"type": "setting", **item})
    for item in scenario.get("alarms", []):
        apps["android_clock"].append({"type": "alarm", **item})
    for item in scenario.get("bookmarks", []):
        apps["osworld_chrome"].append({"type": "bookmark", "name": item["name"], "url": item["url"]})
    for item in scenario.get("trash_files", []):
        apps["osworld_files"].append({"type": "file", "name": item["name"], "in_trash": True,
                                      "original_path": item["original_path"], "preview": item["content"][:1200]})
    for item in scenario.get("emails", []):
        apps["osworld_thunderbird"].append({
            "type": "email", "folder": f"Local Folders/{item.get('folder', _MAIL_FOLDER).removeprefix('Local Folders/')}", "sender": item["sender"],
            "recipient": item.get("recipient", _MAIL_RECIPIENT), "subject": item["subject"],
            "body": item["body"][:1200], "attachments": [attachment["filename"] for attachment in item.get("attachments", [])],
        })
    for item in scenario.get("sms", []):
        apps[_sms_owner(selected)].append({"type": "sms", "sender": item["sender"],
                                            "address": item["address"], "body": item["body"][:1200]})
    for item in scenario.get("calendar_events", []):
        apps["android_calendar"].append({"type": "calendar_event", **item})
    for repo in scenario.get("git_repos", []):
        apps["osworld_vscode"].append({"type": "git_repo", "path": str(_repo_root(repo["path"])),
            "branch": repo.get("branch", "main"), "commits": [c["message"] for c in repo["commits"]],
            "uncommitted": list(repo.get("uncommitted", {}))})
    for site in scenario.get("local_sites", []):
        apps["osworld_chrome"].append({"type": "local_site", "url": _site_url(site), "pages": list(site["pages"]),
            "previews": {name: page[:1200] for name, page in site["pages"].items()}})
        if site.get("bookmark_name"):
            apps["osworld_chrome"].append({"type": "bookmark", "name": site["bookmark_name"], "url": _site_url(site)})
    if state := scenario.get("device_state"):
        apps["android_settings"].append({"type": "device_state", **state})
    return {"scenario": scenario["scenario"], "environment_source": "wave0_scripted_seed", "apps": dict(apps)}


def _sms_owner(apps):
    return "android_messages" if "android_messages" in apps and "android_simple_sms" not in apps else "android_simple_sms"


_TYPOGRAPHY = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                             "…": "...", "\u00a0": " "})


def normalize_typography(value: str) -> str:
    return value.translate(_TYPOGRAPHY)


def _normalize_scenario(value):
    if isinstance(value, str):
        return normalize_typography(value)
    if isinstance(value, dict):
        return {normalize_typography(k): _normalize_scenario(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_scenario(v) for v in value]
    return value


def generate_scenario_pack(theme: str, platform: str, apps: list[str], call_model) -> dict:
    prompt = (
        "Create a small realistic ASCII English scenario. Seed only the requested apps using the fields, file "
        "owners and formats permitted by the schema. Apps with private data may have no external fixtures. "
        "Connect assets through dates, amounts, recipients and action items that another app can use. "
        "Use synthetic people, example-domain emails and phone numbers for SMS addresses. Use actual text "
        "for text files, CSV for spreadsheets, --- between slides, descriptions for PNG/WAV, a JSON filename "
        "to text map for ZIPs and seeded media paths in playlists. Use /home/user/Documents on desktop, "
        "/sdcard/Documents/markor/ for Markor, /sdcard/Pictures/ for Gallery and Draw, /sdcard/Music/ for "
        "Retro Music and VLC, and /sdcard/Download/ or /sdcard/Documents/ for OpenTracks, Calendar and Files. "
        "Include the owning app on every file. Use absolute trash "
        "original_path values. Calendar events use local app records. GPX and ICS are staged for import. "
        f"Today is {datetime.now().strftime('%Y-%m-%d')}. Schedule upcoming alarms, calendar events, and tasks "
        "for today or within the next 1-60 days so date pickers accept them."
    )

    def validate(pack):
        pack = _normalize_scenario(pack)
        _validate_scenario(pack, platform, apps)
        if not json.dumps(pack, ensure_ascii=False).isascii():
            raise ValueError("Use ASCII English throughout the scenario pack")
        return pack

    return _JsonModel(call_model).ask("seed_env", prompt, {"theme": theme, "platform": platform, "apps": apps},
                                     _scenario_schema(platform, apps), validate=validate)


def _docx(content: str) -> bytes:
    document_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    package_ns = "http://schemas.openxmlformats.org/package/2006"
    relationship = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    paragraphs = "".join(f'<w:p><w:r><w:t xml:space="preserve">{escape(line)}</w:t></w:r></w:p>'
                         for line in content.splitlines() or [""])
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _XML + f'''<Types xmlns="{package_ns}/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>''')
        archive.writestr("_rels/.rels", _XML + f'''<Relationships xmlns="{package_ns}/relationships">
<Relationship Id="rId1" Type="{relationship}" Target="word/document.xml"/>
</Relationships>''')
        archive.writestr("word/document.xml", _XML + f'<w:document xmlns:w="{document_ns}">'
                         f"<w:body>{paragraphs}</w:body></w:document>")
    return buffer.getvalue()


def _odf_paragraphs(lines: list[str]) -> str:
    return "".join(f"<text:p>{escape(line)}</text:p>" for line in lines)


def _odf_sheet(content: str) -> str:
    rows = []
    for row in csv.reader(StringIO(content, newline="")):
        cells = []
        for cell in row or [""]:
            number = cell.strip()
            if _ODF_NUMBER.fullmatch(number) and not re.fullmatch(r"[+-]?0[0-9]+", number):
                attributes = f'office:value-type="float" office:value="{number}"'
            else:
                attributes = 'office:value-type="string"'
            cells.append(f"<table:table-cell {attributes}><text:p>{escape(cell)}</text:p></table:table-cell>")
        rows.append(f'<table:table-row>{"".join(cells)}</table:table-row>')
    return f'<table:table table:name="Sheet1">{"".join(rows)}</table:table>'


def _odf_slides(content: str) -> str:
    slides = [[]]
    for line in content.splitlines():
        if line == "---":
            slides.append([])
        else:
            slides[-1].append(line)
    return "".join(
        f'<draw:page draw:name="Slide {index}"><draw:frame svg:x="1cm" svg:y="1cm" '
        'svg:width="20cm" svg:height="12cm"><draw:text-box>'
        f'{_odf_paragraphs(lines or [""])}</draw:text-box></draw:frame></draw:page>'
        for index, lines in enumerate(slides, 1)
    )


def _odf(suffix: str, content: str) -> bytes:
    body_type = _ODF_TYPES[suffix]
    mime_type = f"application/vnd.oasis.opendocument.{body_type}"
    if suffix == ".odt":
        body = _odf_paragraphs(content.splitlines() or [""])
    elif suffix == ".ods":
        body = _odf_sheet(content)
    else:
        body = _odf_slides(content)
    document = _XML + f'''<office:document-content xmlns:office="{_ODF_NS}office:1.0"
 xmlns:text="{_ODF_NS}text:1.0" xmlns:table="{_ODF_NS}table:1.0"
 xmlns:draw="{_ODF_NS}drawing:1.0" xmlns:svg="{_ODF_NS}svg-compatible:1.0" office:version="1.2">
<office:body><office:{body_type}>{body}</office:{body_type}></office:body>
</office:document-content>'''
    manifest = _XML + f'''<manifest:manifest xmlns:manifest="{_ODF_NS}manifest:1.0" manifest:version="1.2">
<manifest:file-entry manifest:full-path="/" manifest:media-type="{mime_type}" manifest:version="1.2"/>
<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
</manifest:manifest>'''
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", mime_type, compress_type=ZIP_STORED)
        archive.writestr("META-INF/manifest.xml", manifest)
        archive.writestr("content.xml", document)
    return buffer.getvalue()


def _png(digest: bytes) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    width, height = 160, 120
    color = digest[:3]
    scanline = b"\x00" + color * width
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(scanline * height)) + chunk(b"IEND", b""))


def _wav(digest: bytes) -> bytes:
    rate = 8000
    frequency = 220 + int.from_bytes(digest[:2], "big") % 661
    frames = bytes(int(128 + 60 * math.sin(math.tau * frequency * index / rate)) for index in range(20 * rate))
    buffer = BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 1, rate, len(frames), "NONE", "not compressed"))
        audio.writeframes(frames)
    return buffer.getvalue()


def _normalize_gpx(content: str) -> str:
    """Ensure every GPX <trkpt> has a <time> element so OpenTracks can import it."""
    if "<trkpt" not in content:
        return content
    idx = 0

    def _add_time(match: re.Match) -> str:
        nonlocal idx
        open_tag, body, close_tag = match.group(1), match.group(2) or "", match.group(3)
        if "<time>" in body:
            return match.group(0)
        ts = f"2026-12-07T08:{idx // 60:02d}:{idx % 60:02d}Z"
        idx += 30
        if close_tag is None:
            return f"{open_tag}><time>{ts}</time></trkpt>"
        return f"{open_tag}>{body}<time>{ts}</time>{close_tag}"

    return re.sub(r"(<trkpt\b[^>]*?)(?:/>|>(.*?)(</trkpt>))", _add_time, content, flags=re.S)


def _archive_entries(content: str) -> dict[str, str]:
    try:
        entries = json.loads(content)
    except ValueError:
        entries = None
    if not isinstance(entries, dict):
        sections = re.split(r"^=== ([^\r\n]+?) ===[ \t]*(?:\r?\n|$)", content, flags=re.M)
        entries = dict(zip(sections[1::2], sections[2::2])) if len(sections) > 1 else {"README.txt": content}
    for name, value in entries.items():
        if (not name or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                or "\x00" in name or not isinstance(value, str)):
            raise ValueError("ZIP members require relative filenames and text content")
    return entries


def _file_payload(path: PurePosixPath, content: str) -> str | bytes:
    suffix = path.suffix.lower()
    if suffix == ".zip":
        buffer = BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            for name, value in _archive_entries(content).items():
                archive.writestr(name, value)
        return buffer.getvalue()
    if suffix == ".docx":
        return _docx(content)
    if suffix in _ODF_TYPES:
        return _odf(suffix, content)
    if suffix == ".png":
        return _png(sha256(content.encode("utf-8")).digest())
    if suffix == ".wav":
        return _wav(sha256(content.encode("utf-8")).digest())
    if suffix == ".gpx":
        return _normalize_gpx(content)
    return content


def _mbox_message(item: dict, now: datetime) -> str:
    message = EmailMessage()
    message.set_unixfrom(f"From - {now.ctime()}")
    message["From"] = item["sender"]
    message["To"] = item.get("recipient", _MAIL_RECIPIENT)
    message["Subject"] = item["subject"]
    message["Date"] = format_datetime(now)
    message["Message-ID"] = make_msgid(domain="local.example")
    message.set_content(item["body"])
    for attachment in item.get("attachments", []):
        filename = attachment["filename"]
        payload = _file_payload(PurePosixPath(filename), attachment["content"])
        if isinstance(payload, bytes):
            message.add_attachment(payload, maintype="application", subtype="octet-stream", filename=filename)
        else:
            message.add_attachment(payload, filename=filename)
    stream = StringIO()
    Generator(stream, mangle_from_=True).flatten(message, unixfrom=True)
    return stream.getvalue() + "\n"


def _seed_desktop_projects(repos, sites):
    """Runs inside the guest as part of the controller's Python program."""
    import subprocess
    import time
    import socket

    def write_files(root, files):
        root.mkdir(parents=True, exist_ok=True)
        directory = root.resolve()
        for name, content in files.items():
            path = root / name
            relative = path.resolve().relative_to(directory)
            if not relative.parts or ".git" in relative.parts:
                raise ValueError(f"Invalid fixture file: {name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    for repo in repos:
        root = Path(repo["path"])
        root.mkdir(parents=True, exist_ok=True)

        def git(*args):
            subprocess.run(["git", *args], cwd=root, check=True)

        git("init", "-b", repo.get("branch", "main"))
        git("config", "--local", "user.name", "Wave 0")
        git("config", "--local", "user.email", "seed@local.example")
        for commit in repo["commits"]:
            write_files(root, commit["files"])
            if commit["files"]:
                git("--literal-pathspecs", "add", "-f", "--", *commit["files"])
            git("commit", "--allow-empty", "-m", commit["message"])
        write_files(root, repo.get("uncommitted", {}))

    for site in sites:
        root = Path(site["root"])
        write_files(root, site["pages"])
        server = subprocess.Popen(["python3", "-m", "http.server", str(site["port"]), "--bind", "127.0.0.1",
                          "--directory", str(root)], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if server.poll() is not None:
                raise RuntimeError(f"Local server exited at port {site['port']}")
            try:
                with socket.create_connection(("127.0.0.1", site["port"]), timeout=1):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            server.terminate()
            raise RuntimeError(f"Local server unavailable at port {site['port']}")


def apply_desktop_scenario(scenario: dict, *, controller_url: str, apps: Sequence[str] = (), dry_run: bool = False, post_fn=None) -> list[dict]:
    _validate_scenario(scenario, "desktop", apps)
    now = datetime.now().astimezone()
    files = []
    media = []
    metadata = []
    for item in scenario["files"]:
        path = _DESKTOP_HOME / item["path"]
        if "mtime" in item or item.get("readonly"):
            metadata.append((str(path), item.get("mtime"), item.get("readonly", False)))
        if path.suffix.lower() in (".png", ".wav"):
            media.append((str(path), item["content"]))
        else:
            files.append((str(path), _file_payload(path, item["content"])))
    trash = _DESKTOP_HOME / ".local/share/Trash"
    for item in scenario.get("trash_files", []):
        name = item["name"]
        original_path = quote(item["original_path"], safe="/")
        info = f"[Trash Info]\nPath={original_path}\nDeletionDate={now:%Y-%m-%dT%H:%M:%S}\n"
        files.extend([(str(trash / "files" / name), item["content"]), (str(trash / "info" / f"{name}.trashinfo"), info)])
    mailboxes = defaultdict(str)
    for item in scenario.get("emails", []):
        mailboxes[item.get("folder", _MAIL_FOLDER).removeprefix("Local Folders/")] += _mbox_message(item, now)
    repos = [dict(repo, path=str(_repo_root(repo["path"]))) for repo in scenario.get("git_repos", [])]
    sites = [dict(site, root=str(_DESKTOP_HOME / site["root"])) for site in scenario.get("local_sites", [])]
    bookmarks = list(scenario.get("bookmarks", []))
    bookmarks.extend({"name": site["bookmark_name"], "url": _site_url(site)} for site in sites if site.get("bookmark_name"))
    settings = scenario.get("settings", [])
    script = """from pathlib import Path
import subprocess, time
for app in ('thunderbird', 'google-chrome', 'chrome', 'soffice', 'soffice.bin', 'code', 'gedit',
            'gimp', 'gimp-2.10', 'vlc', 'nautilus', 'gnome-control-center'):
    name = app[:15]
    if subprocess.run(['pkill', '-TERM', '-x', name]).returncode == 0:
        for _ in range(40):
            if subprocess.run(['pgrep', '-x', name], stdout=subprocess.DEVNULL).returncode == 1:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError(f'Cannot stop {name} before writing fixtures')
"""
    if media:
        script += "import math, struct, wave, zlib\nfrom hashlib import sha256\nfrom io import BytesIO\n"
        script += inspect.getsource(_png) + inspect.getsource(_wav)
    script += f"""files = {files!r}
for filename, spec in {media!r}:
    encode = _png if Path(filename).suffix.lower() == '.png' else _wav
    files.append((filename, encode(sha256(spec.encode('utf-8')).digest())))
mailboxes = {dict(mailboxes)!r}
local_folders = None
if mailboxes or {'osworld_thunderbird' in apps!r}:
    profiles = list(Path('/home/user/.thunderbird').glob('*/Mail/Local Folders'))
    if mailboxes and len(profiles) != 1:
        raise SystemExit('Expected one Thunderbird profile with Mail/Local Folders')
    if len(profiles) == 1:
        local_folders = profiles[0]
for filename, content in files:
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding='utf-8')
for folder, content in mailboxes.items():
    path = local_folders / folder
    sep = '' if not path.exists() or not path.stat().st_size or path.read_bytes().endswith(b'\\n\\n') else ('\\n' if path.read_bytes().endswith(b'\\n') else '\\n\\n')
    with path.open('a', encoding='utf-8') as stream:
        stream.write(sep + content)
    (local_folders / (folder + '.msf')).unlink(missing_ok=True)
"""
    if mailboxes or "osworld_thunderbird" in apps:
        script += r"""if local_folders and (local_folders.parents[1] / 'prefs.js').exists():
    import json, re
    profile = local_folders.parents[1]
    prefs_path = profile / 'prefs.js'
    prefs = prefs_path.read_text(encoding='utf-8')
    for folder in ('Inbox', 'Drafts', 'Sent'):
        (local_folders / folder).touch(exist_ok=True)
    updates = {'mailnews.start_page.enabled': False}
    identities = sorted({'id1', *re.findall(r'"mail\.identity\.(id\d+)\.', prefs)})
    local_server = (re.search(r'"mail\.accountmanager\.localfoldersserver",\s*"(server\d+)"', prefs)
                    or re.search(r'"mail\.server\.(server\d+)\.type",\s*"none"', prefs))
    if local_server:
        server_id = local_server.group(1)
        account = re.search(rf'"mail\.account\.(account\d+)\.server",\s*"{server_id}"', prefs)
        local_account = account.group(1) if account else 'account2'
        if not account:
            updates[f'mail.account.{local_account}.server'] = server_id
        updates['mail.accountmanager.accounts'] = local_account
        updates['mail.accountmanager.defaultaccount'] = local_account
        updates[f'mail.account.{local_account}.identities'] = ','.join(identities)
        if '"mail.identity.id1.useremail"' not in prefs:
            updates['mail.identity.id1.useremail'] = 'user@local.example'
    for server in sorted(set(re.findall(r'"mail\.server\.(server\d+)\.', prefs))):
        for key in ('login_at_startup', 'check_new_mail'):
            updates[f'mail.server.{server}.{key}'] = False
    for identity in identities:
        for key, folder in [('draft_folder', 'Drafts'), ('fcc_folder', 'Sent')]:
            updates[f'mail.identity.{identity}.{key}'] = 'mailbox://nobody@Local%20Folders/' + folder
    for calendar in sorted(set(re.findall(r'"calendar\.registry\.([^".]+)\.', prefs))):
        for key in ('readOnly', 'disabled'):
            updates[f'calendar.registry.{calendar}.{key}'] = False
    with prefs_path.open('a', encoding='utf-8') as stream:
        stream.write('\n')
        for key, value in updates.items():
            stream.write(f'user_pref({json.dumps(key)}, {json.dumps(value)});\n')
    for filename in ('global-messages-db.sqlite', 'session.json', 'sessionCheckpoints.json'):
        (profile / filename).unlink(missing_ok=True)
"""
    if settings:
        script += f"""import subprocess
for setting in {settings!r}:
    subprocess.run(['gsettings', 'set', setting['schema'], setting['key'], setting['value']], check=True)
"""
    if metadata:
        script += f"""import os
from datetime import datetime
for filename, mtime, readonly in {metadata!r}:
    path = Path(filename)
    if mtime:
        stamp = datetime.fromisoformat(mtime).timestamp()
        os.utime(path, (stamp, stamp))
    if readonly:
        path.chmod(0o444)
"""
    if repos or sites:
        script += inspect.getsource(_seed_desktop_projects) + f"\n_seed_desktop_projects({repos!r}, {sites!r})\n"
    if bookmarks:
        script += f"\nbookmarks = {bookmarks!r}\n" + """import json
from hashlib import md5
from uuid import uuid4

path = Path('/home/user/.config/google-chrome/Default/Bookmarks')
document = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'version': 1, 'roots': {}}
roots = document['roots']
root_names = {'bookmark_bar': 'Bookmarks bar', 'other': 'Other bookmarks', 'synced': 'Mobile bookmarks'}
for id_, (key, name) in enumerate(root_names.items(), 1):
    roots.setdefault(key, {'id': str(id_), 'name': name, 'type': 'folder', 'children': []})

def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.get('children', []))

permanent = [roots[key] for key in root_names]
next_id = max(int(node.get('id', '0')) for node in walk(permanent)) + 1
children = roots['bookmark_bar']['children']
existing = {(node.get('name'), node.get('url')) for node in children}
for item in bookmarks:
    pair = (item['name'], item['url'])
    if pair not in existing:
        children.append(dict(item, type='url', id=str(next_id), guid=str(uuid4())))
        existing.add(pair)
        next_id += 1

# Chrome hashes the permanent roots and their descendants in display order.
checksum = md5()
for node in walk(permanent):
    checksum.update(node.get('id', '').encode('utf-8'))
    checksum.update(node.get('name', '').encode('utf-16le'))
    checksum.update(node.get('type', '').encode('utf-8'))
    checksum.update(node.get('url', '').encode('utf-8'))
document['checksum'] = checksum.hexdigest()
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(document, indent=2), encoding='utf-8')
"""
    registry = _DESKTOP_HOME / ".config/libreoffice/4/user/registrymodifications.xcu"
    script += f"""from xml.dom.minidom import parseString
registry = Path({str(registry)!r})
if registry.exists():
    document = parseString(registry.read_bytes())
    geometry_names = ('WindowState', 'ooSetupFactoryWindowAttributes')
    stale = [node for node in document.getElementsByTagName('*')
             if (node.tagName == 'item' and any(name in node.getAttribute('oor:path') for name in geometry_names))
             or node.getAttribute('oor:name') in geometry_names]
    for node in stale:
        if node.parentNode:
            node.parentNode.removeChild(node)
    if stale:
        registry.write_bytes(document.toxml(encoding='UTF-8'))
"""
    url = f"{controller_url.rstrip('/')}/execute"
    scripts = [script]
    source = script.encode("utf-8")
    if len(source) > 60_000:
        # Stage one complete program so even a single oversized mailbox or file works.
        staged = str(_DESKTOP_HOME / f".regrow-seed-{uuid4().hex}.py")
        scripts = []
        for offset in range(0, len(source), 42_000):
            chunk = base64.b64encode(source[offset:offset + 42_000]).decode("ascii")
            mode = "xb" if offset == 0 else "ab"
            scripts.append(f"import base64\nwith open({staged!r}, {mode!r}) as f:\n"
                           f"    f.write(base64.b64decode('{chunk}'))")
        scripts.append(f"from pathlib import Path\np = Path({staged!r})\ns = p.read_bytes()\np.unlink()\nexec(s)")
    operations = [{"url": url, "command": ["python3", "-c", part]} for part in scripts]
    if dry_run:
        return operations
    for operation in operations:
        response = (post_fn or requests.post)(url, json={"command": operation["command"], "shell": False}, timeout=30)
        try:
            response.raise_for_status()
        except requests.HTTPError as error:
            raise requests.HTTPError(f"{error}: {response.text[:300]}", response=response) from error
        body = response.json()
        if body.get("returncode") != 0:
            raise RuntimeError(f"Desktop seed failed (returncode={body.get('returncode')}): {body.get('error', '')}")
    return operations


def _sql_text(value):
    return "'" + value.replace("'", "''") + "'"


def _calendar_script(events):
    package = "com.simplemobiletools.calendar.pro"
    path = f"/data/data/{package}/databases/events.db"
    columns = ("start_ts,end_ts,title,location,description,reminder_1_minutes,reminder_2_minutes,reminder_3_minutes,"
               "reminder_1_type,reminder_2_type,reminder_3_type,repeat_interval,repeat_rule,repeat_limit,"
               "repetition_exceptions,attendees,import_id,time_zone,flags,event_type,parent_id,last_updated,"
               "source,availability,color,type")
    sql = ["BEGIN IMMEDIATE;", "CREATE TEMP TABLE seed_ids(id INTEGER);"]
    for event in events:
        times = [int(datetime.fromisoformat(event[k]).replace(tzinfo=timezone.utc).timestamp()) for k in ("start", "end")]
        texts = [_sql_text(event.get(k, "")) for k in ("title", "location", "description")]
        values = ",".join([*map(str, times), *texts])
        sql.append(f"INSERT INTO events ({columns}) VALUES ({values},-1,-1,-1,0,0,0,0,0,0,"
                   "'[]','','','Etc/UTC',0,1,0,strftime('%s','now'),'local',0,0,0);")
        sql.append("INSERT INTO seed_ids VALUES(last_insert_rowid());")
    sql.extend(["CREATE TEMP TABLE verified(n INTEGER CHECK(n = %d));" % len(events),
                "INSERT INTO verified SELECT COUNT(*) FROM events JOIN seed_ids ON events.id=seed_ids.id;", "COMMIT;"])
    return (f'uid=$(su 0 stat -c %u {path}) && [ -n "$uid" ] && '
            f'su "$uid" sqlite3 -bail {path} {shlex.quote(" ".join(sql))}')


def apply_android_scenario(scenario: dict, *, serial: str, adb_bin: str = "adb",
                           dry_run: bool = False, run_fn=None, apps: Sequence[str] = ()) -> list[dict]:
    _validate_scenario(scenario, "android", apps)
    from .adapter import AndroidAdapter
    adb = [adb_bin, "-s", serial]
    operations = []

    def emit(*args):
        operations.append({"command": [*adb, *args]})

    def shell(*args):
        emit("shell", shlex.join(args))

    for index, item in enumerate(scenario["files"]):
        path = _android_file_path(item["path"])
        payload = _file_payload(path, item["content"])
        push = {"command": [*adb, "push", f"<staging>/{index}", str(path)], "content": payload}
        if isinstance(payload, bytes):
            push.update(content=base64.b64encode(payload).decode("ascii"), encoding="base64")
        shell("mkdir", "-p", str(path.parent))
        operations.append(push)
        if "mtime" in item:
            stamp = datetime.fromisoformat(item["mtime"]).strftime("%Y%m%d%H%M.%S")
            shell("touch", "-t", stamp, str(path))
        emit("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
             "-d", f"file://{quote(str(path), safe='/')}")
        scan = shlex.join(["content", "call", "--uri", "content://media", "--method", "scan_file", "--arg", str(path)])
        emit("shell", scan if path.suffix.lower() in (".png", ".wav", ".m3u") else scan + " || true")

    for item in scenario.get("settings", []):
        if item["kind"] == "uimode":
            shell("cmd", "uimode", "night", item["value"])
        else:
            shell("settings", "put", item["namespace"], item["key"], item["value"])
    for alarm in scenario.get("alarms", []):
        extra = "android.intent.extra.alarm."
        label = ["--es", extra + "MESSAGE", alarm["message"]] if "message" in alarm else []
        shell("am", "start", "-W", "-a", "android.intent.action.SET_ALARM", "-p", "com.google.android.deskclock",
              "--ei", extra + "HOUR", str(alarm["hour"]), "--ei", extra + "MINUTES", str(alarm["minutes"]),
              *label, "--ez", extra + "SKIP_UI", "true")
        where = f"hour={alarm['hour']} AND minutes={alarm['minutes']}"
        if "message" in alarm:
            where += " AND label=" + _sql_text(alarm["message"])
        query = shlex.join(["su", "0", "sqlite3", "-readonly",
                            "/data/user_de/0/com.google.android.deskclock/databases/alarms.db",
                            f"SELECT 1 FROM alarm_templates WHERE {where} LIMIT 1;"])
        emit("shell", f'for i in $(seq 1 30); do [ "$({query})" = 1 ] && exit 0; sleep 1; done; '
                      "echo 'Alarm missing from DeskClock database' >&2; exit 1")
    sms = scenario.get("sms", [])
    if sms:
        shell("cmd", "role", "add-role-holder", "android.app.role.SMS",
              AndroidAdapter._APP_PACKAGES[_sms_owner(apps).replace("_", "")])
    raw_contacts = "content://com.android.contacts/raw_contacts"
    for sender, address in dict.fromkeys((item["sender"], item["address"]) for item in sms):
        # The content CLI does not return the inserted ID. Tag this row before looking it up.
        source = sha256(json.dumps([sender, address]).encode()).hexdigest()[:32] if dry_run else uuid4().hex
        shell("content", "insert", "--uri", raw_contacts, "--bind", f"sourceid:s:{source}")
        query = shlex.join(["content", "query", "--uri", raw_contacts, "--projection", "_id",
                            "--where", f"sourceid='{source}'"])
        insert = 'content insert --uri content://com.android.contacts/data --bind raw_contact_id:i:"$id"'
        data = [("name", sender), ("phone_v2", address)]
        fields = [f"{insert} --bind mimetype:s:vnd.android.cursor.item/{mime} --bind {shlex.quote('data1:s:' + value)}"
                  for mime, value in data]
        script = " && ".join([f"id=$({query} | sed -n 's/^Row: [0-9]* _id=\\([0-9]*\\)$/\\1/p')",
                              '[ -n "$id" ]', *fields])
        operations.append({"command": [*adb, "shell", script]})
    for item in sms:
        operations.append({"command": [*adb, "emu", "sms", "send", item["address"], item["body"]]})

    for body in dict.fromkeys(item["body"] for item in sms):
        query = shlex.join(["content", "query", "--uri", "content://sms/inbox", "--projection", "_id",
                            "--where", "body=" + _sql_text(body)])
        emit("shell", f"for i in $(seq 1 30); do {query} | grep -q '^Row: .* _id=[0-9]' && exit 0; "
                      "sleep 1; done; echo 'SMS missing from inbox' >&2; exit 1")
    if events := scenario.get("calendar_events"):
        shell("am", "force-stop", "com.simplemobiletools.calendar.pro")
        emit("shell", _calendar_script(events))
    state = scenario.get("device_state", {})
    if "battery_level" in state:
        emit("emu", "power", "capacity", str(state["battery_level"]))
    if "charging" in state:
        emit("emu", "power", "ac", "on" if state["charging"] else "off")
    if "geo" in state:
        emit("emu", "geo", "fix", str(state["geo"]["lon"]), str(state["geo"]["lat"]))
    if "dnd" in state:
        shell("cmd", "notification", "set_dnd", state["dnd"])
    for service in ("wifi", "bluetooth"):
        if service in state:
            shell("svc", service, "enable" if state[service] else "disable")
    reset_start = len(operations)
    if operations or not dry_run:
        for package in dict.fromkeys(AndroidAdapter._APP_PACKAGES.values()):
            shell("am", "force-stop", package)
        shell("cmd", "statusbar", "collapse")
        shell("input", "keyevent", "KEYCODE_HOME")
    if not dry_run:
        run = run_fn or subprocess.run
        try:
            with TemporaryDirectory() as staging:
                for operation in operations[:reset_start]:
                    command = operation["command"]
                    if "content" in operation:
                        local = Path(staging) / Path(command[-2]).name
                        data = operation["content"]
                        local.write_bytes(base64.b64decode(data) if operation.get("encoding") == "base64" else data.encode())
                        command = [*command[:-2], str(local), command[-1]]
                    run(command, check=True, stdout=subprocess.DEVNULL)
        finally:
            failures = []
            for operation in operations[reset_start:]:
                try:
                    run(operation["command"], check=True, stdout=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError) as error:
                    failures.append(str(error))
            if failures:
                raise RuntimeError("Android reset failed: " + "; ".join(failures))
    return operations
