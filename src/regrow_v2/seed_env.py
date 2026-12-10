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
from zoneinfo import ZoneInfo

import requests
from jsonschema import Draft7Validator

from .consolidate import _JsonModel
from .prompts import _STRING, _array, _object

_DESKTOP_HOME = PurePosixPath("/home/user")
_ANDROID_STORAGE = PurePosixPath("/sdcard")
_MAIL_FOLDER = "Inbox_Seed"
_MAIL_RECIPIENT = "user@local.example"
_NAME = {"type": "string", "pattern": r"^(?!\.{1,2}$)[^/\x00]+$"}
_MINUTE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}"
_DATETIME = {**_STRING, "pattern": _MINUTE + r":[0-9]{2}$"}
_EVENT_TIME = {**_STRING, "pattern": _MINUTE + "$"}
_BOOL = {"type": "boolean"}
_TEXT_FILES = {"type": "object", "additionalProperties": _STRING,
               "propertyNames": {"pattern": r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[^\x00]+$"}}
_EMAIL = _object(folder=_NAME, sender=_STRING, recipient=_STRING, subject=_STRING, body=_STRING,
                 attachments=_array(_object(filename=_STRING, content=_STRING)))
_EMAIL["required"] = ["sender", "subject", "body"]
_FILE_APPS = {
    "desktop": {
        ".docx": "osworld_writer", ".odt": "osworld_writer",
        ".ods": "osworld_calc", ".csv": "osworld_calc", ".odp": "osworld_impress",
        ".png": "osworld_gimp", ".jpg": "osworld_gimp",
        ".wav": "osworld_vlc", ".mp3": "osworld_vlc", ".m3u": "osworld_vlc",
        ".html": "osworld_chrome", ".py": "osworld_vscode", ".json": "osworld_vscode",
        ".txt": "osworld_gedit", ".md": "osworld_gedit",
    },
    "android": {
        ".md": "android_markor", ".png": "android_gallery", ".jpg": "android_gallery",
        ".wav": "android_retromusic", ".mp3": "android_retromusic", ".m3u": "android_retromusic",
        ".gpx": "android_opentracks", ".ics": "android_calendar",
    },
}
_XML = '<?xml version="1.0" encoding="UTF-8"?>\n'
_ODF_NS = "urn:oasis:names:tc:opendocument:xmlns:"
_ODF_TYPES = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}
_ODF_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")


def _fixture(required, **optional):
    return {**_object(**required, **optional), "required": list(required)}


def _scenario_schema(platform: str) -> dict:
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
            "contacts": _array(_fixture({"name": _STRING, "phone": _STRING}, email=_STRING, company=_STRING, note=_STRING)),
            "call_logs": _array(_fixture(
                {"phone": _STRING, "call_type": {"enum": ["missed", "incoming", "outgoing"]}},
                name=_STRING, duration={"type": "integer", "default": 0}, datetime=_DATETIME)),
            "calendar_events": _array(_fixture({"title": _STRING, "start": _EVENT_TIME, "end": _EVENT_TIME},
                                              location=_STRING, description=_STRING)),
            "device_state": _fixture(
                {}, battery_level={"type": "integer", "minimum": 0, "maximum": 100},
                charging=_BOOL, geo=_object(lat={"type": "number"}, lon={"type": "number"}),
                dnd={"enum": ["off", "priority", "alarms", "none"]}, wifi=_BOOL, bluetooth=_BOOL),
        },
    }[platform]
    schema = _object(scenario={"type": "string", "minLength": 1}, platform={"type": "string", "enum": [platform]},
                     files=_array(file), system_time=_fixture({"datetime": _DATETIME}, timezone=_STRING),
                     clipboard=_STRING, notifications=_array(_fixture({"title": _STRING, "text": _STRING}, tag=_STRING)),
                     **fields)
    required_assets = ["trash_files", "emails"] if platform == "desktop" else ["sms"]
    schema["required"] = ["scenario", "platform", "files", *required_assets]
    # _JsonModel treats bare array types as required. Validate optional arrays with Draft7.
    for key, field in schema["properties"].items():
        if key not in schema["required"] and field["type"] == "array":
            field["type"] = ["array"]
    return schema


def _validate_scenario(scenario: dict, platform: str) -> dict:
    schema = _scenario_schema(platform)
    schema["required"] = ["scenario", "platform", "files"]
    error = next(Draft7Validator(schema).iter_errors(scenario), None)
    if error is not None:
        raise ValueError(f"{error.json_path}: {error.message}")
    return scenario


_ANDROID_PRIVATE_DB_APPS = frozenset({
    "android_audiorecorder", "android_broccoli", "android_expense", "android_joplin", "android_tasks",
})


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
    elif suffix in {".txt", ".md", ".csv", ".py", ".json", ".html"}:
        text = raw.decode("utf-8-sig")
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
                         changed=changed, missing=missing, forbidden_found=forbidden))
    return rows


def _site_url(site: dict) -> str:
    return f"http://127.0.0.1:{site['port']}/"


def build_base_env(scenario: dict) -> dict:
    apps = defaultdict(list)
    platform = scenario["platform"]
    desktop = platform == "desktop"
    default_app = "osworld_files" if desktop else "android_files"
    for item in scenario["files"]:
        path = _DESKTOP_HOME / item["path"] if desktop else _android_file_path(item["path"])
        suffix = path.suffix.lower()
        requested = item.get("app")
        if not desktop and (requested in _ANDROID_PRIVATE_DB_APPS or (requested == "android_calendar" and suffix != ".ics")):
            requested = None
        app = requested or _FILE_APPS[platform].get(suffix, default_app)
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
            "type": "email", "folder": f"Local Folders/{item.get('folder', _MAIL_FOLDER)}", "sender": item["sender"],
            "recipient": item.get("recipient", _MAIL_RECIPIENT), "subject": item["subject"],
            "body": item["body"][:1200], "attachments": [attachment["filename"] for attachment in item.get("attachments", [])],
        })
    for item in scenario.get("sms", []):
        apps["android_simple_sms"].append({"type": "sms", "sender": item["sender"],
                                            "address": item["address"], "body": item["body"][:1200]})
    for key, app, kind in (("contacts", "android_contacts", "contact"), ("call_logs", "android_call_log", "call_log"),
                           ("calendar_events", "android_calendar", "calendar_event")):
        for item in scenario.get(key, []):
            entry = {"type": kind, **item}
            if key == "call_logs":
                entry.setdefault("duration", 0)
            apps[app].append(entry)
    for repo in scenario.get("git_repos", []):
        apps["osworld_vscode"].append({"type": "git_repo", "path": str(_repo_root(repo["path"])),
            "branch": repo.get("branch", "main"), "commits": [c["message"] for c in repo["commits"]],
            "uncommitted": list(repo.get("uncommitted", {}))})
    for site in scenario.get("local_sites", []):
        apps["osworld_chrome"].append({"type": "local_site", "url": _site_url(site), "pages": list(site["pages"]),
            "previews": {name: page[:1200] for name, page in site["pages"].items()}})
        if site.get("bookmark_name"):
            apps["osworld_chrome"].append({"type": "bookmark", "name": site["bookmark_name"], "url": _site_url(site)})
    env = {"scenario": scenario["scenario"], "environment_source": "wave0_scripted_seed", "apps": dict(apps)}
    if clock := scenario.get("system_time"):
        env["system_time"] = {**clock, "weekday": datetime.fromisoformat(clock["datetime"]).strftime("%A")}
    env.update({key: scenario[key] for key in ("device_state", "clipboard", "notifications") if scenario.get(key)})
    return env


def generate_scenario_pack(theme: str, platform: str, apps: list[str], call_model) -> dict:
    platform_assets = (
        " Desktop settings use gsettings schema, key and value. Chrome bookmarks can use file:/// URLs to seeded HTML."
        " Use git_repos for commit history and local_sites for offline web pages, optionally bookmarked."
        if platform == "desktop" else
        " Android settings use uimode (night yes/no) or settings (namespace, key, value). Alarms take hour, minutes"
        " and optional message. Provide valid .gpx tracks or .ics calendars as files staged for later GUI import."
        " Use contacts, call_logs, calendar_events or device_state when relevant."
    )
    prompt = (
        "Create a small, realistic Wave 0 scenario pack in ASCII English. Use synthetic people and example-domain "
        "addresses. Reflect the theme and requested app slugs in the assets those apps can use. Connect assets "
        "through concrete dates, amounts, recipients, filenames, and action items so later tasks can read a fact "
        "in one app and act on it in another. Provide actual UTF-8 text content for .csv, .txt, .md, .py, "
        ".json, .html, or .m3u files (use seeded media paths in playlists). For matching apps, use plain "
        "text in .docx/.odt, CSV in .ods, text with --- on a line between slides in .odp, and distinct "
        "descriptions as the content of .png and .wav fixtures. Use paths under /home/user/Documents on desktop, "
        "/sdcard/Documents/markor for Markor .md notes, or /sdcard/Download for other Android files. Set each file's app slug when useful. Return empty arrays for unused "
        "required asset types. Use absolute original_path values for trash files and phone numbers for "
        f"SMS addresses. When useful, seed system_time, clipboard, notifications, file mtime or .zip files "
        f"(content is a JSON map of relative filenames to text). Seed only supported asset types.{platform_assets} "
        f"Today is {datetime.now().strftime('%Y-%m-%d')}. Schedule upcoming alarms, calendar events, and tasks "
        "for today or within the next 1-60 days so date pickers accept them. Use the simulated date when system_time is set."
    )

    def validate(pack):
        _validate_scenario(pack, platform)
        if not json.dumps(pack, ensure_ascii=False).isascii():
            raise ValueError("Use ASCII English throughout the scenario pack")
        return pack

    return _JsonModel(call_model).ask("seed_env", prompt, {"theme": theme, "platform": platform, "apps": apps},
                                     _scenario_schema(platform), validate=validate)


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
        subprocess.Popen(["python3", "-m", "http.server", str(site["port"]), "--bind", "127.0.0.1",
                          "--directory", str(root)], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def apply_desktop_scenario(scenario: dict, *, controller_url: str, dry_run: bool = False, post_fn=None) -> list[dict]:
    _validate_scenario(scenario, "desktop")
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
        mailboxes[item.get("folder", _MAIL_FOLDER)] += _mbox_message(item, now)
    repos = [dict(repo, path=str(_repo_root(repo["path"]))) for repo in scenario.get("git_repos", [])]
    sites = [dict(site, root=str(_DESKTOP_HOME / site["root"])) for site in scenario.get("local_sites", [])]
    bookmarks = list(scenario.get("bookmarks", []))
    bookmarks.extend({"name": site["bookmark_name"], "url": _site_url(site)} for site in sites if site.get("bookmark_name"))
    settings = scenario.get("settings", [])
    script = "from pathlib import Path\n"
    if clock := scenario.get("system_time"):
        commands = [["timedatectl", "set-ntp", "false"]]
        if "timezone" in clock:
            commands.append(["timedatectl", "set-timezone", clock["timezone"]])
        commands.append(["date", "-s", clock["datetime"]])
        script += f"""import shutil, subprocess
if shutil.which('sudo'):
    for args in {commands!r}:
        subprocess.run(['sudo', '-n', *args], check=False)
"""
    if media:
        script += "import math, struct, wave, zlib\nfrom hashlib import sha256\nfrom io import BytesIO\n"
        script += inspect.getsource(_png) + inspect.getsource(_wav)
    script += f"""files = {files!r}
for filename, spec in {media!r}:
    encode = _png if Path(filename).suffix.lower() == '.png' else _wav
    files.append((filename, encode(sha256(spec.encode('utf-8')).digest())))
mailboxes = {dict(mailboxes)!r}
if mailboxes:
    profiles = list(Path('/home/user/.thunderbird').glob('*/Mail/Local Folders'))
    if len(profiles) != 1:
        raise SystemExit('Expected one Thunderbird profile with Mail/Local Folders')
    local_folders = profiles[0]
for filename, content in files:
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding='utf-8')
for folder, content in mailboxes.items():
    with (local_folders / folder).open('w', encoding='utf-8') as stream:
        stream.write(content)
    (local_folders / (folder + '.msf')).unlink(missing_ok=True)
"""
    if settings:
        script += f"""import subprocess
for setting in {settings!r}:
    subprocess.run(['gsettings', 'set', setting['schema'], setting['key'], setting['value']], check=True)
"""
    if metadata:
        script += f"""import os
from datetime import datetime
from zoneinfo import ZoneInfo
tz = {scenario.get('system_time', {}).get('timezone')!r}
for filename, mtime, readonly in {metadata!r}:
    path = Path(filename)
    if mtime:
        stamp = datetime.fromisoformat(mtime).replace(tzinfo=ZoneInfo(tz) if tz else None).timestamp()
        os.utime(path, (stamp, stamp))
    if readonly:
        path.chmod(0o444)
"""
    if repos or sites:
        script += inspect.getsource(_seed_desktop_projects) + f"\n_seed_desktop_projects({repos!r}, {sites!r})\n"
    if "clipboard" in scenario:
        script += f"""import shutil, subprocess
for command in (['xclip', '-selection', 'clipboard'], ['xsel', '--clipboard', '--input']):
    if shutil.which(command[0]):
        subprocess.run(command, input={scenario['clipboard']!r}, text=True, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        break
"""
    if notifications := scenario.get("notifications"):
        script += f"""import shutil, subprocess
if shutil.which('notify-send'):
    for item in {notifications!r}:
        subprocess.run(['notify-send', '--', item['title'], item['text']], check=False)
"""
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


def apply_android_scenario(scenario: dict, *, serial: str, adb_bin: str = "adb",
                           dry_run: bool = False, run_fn=None) -> list[dict]:
    _validate_scenario(scenario, "android")
    adb = [adb_bin, "-s", serial]
    operations = []

    def emit(*args):
        operations.append({"command": [*adb, *args]})

    def shell(*args):
        emit("shell", shlex.join(args))

    def shell_args(*args):
        # adb joins its shell arguments with spaces before the device interprets them.
        emit("shell", *(shlex.quote(arg) for arg in args))

    clock = scenario.get("system_time", {})
    zone = ZoneInfo(clock.get("timezone", "UTC"))

    def local_time(value):
        return datetime.fromisoformat(value).replace(tzinfo=zone)

    if clock:
        emit("root")
        emit("wait-for-device")
        shell_args("settings", "put", "global", "auto_time", "0")
        shell_args("settings", "put", "global", "auto_time_zone", "0")
        if "timezone" in clock:
            shell_args("setprop", "persist.sys.timezone", clock["timezone"])
        utc = local_time(clock["datetime"]).astimezone(timezone.utc)
        emit("shell", f"toybox date -u {utc:%m%d%H%M%Y.%S} && am broadcast -a android.intent.action.TIME_SET")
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
            shell_args("touch", "-t", stamp, str(path))
        emit("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
             "-d", f"file://{quote(str(path), safe='/')}")

    for item in scenario.get("settings", []):
        if item["kind"] == "uimode":
            shell("cmd", "uimode", "night", item["value"])
        else:
            shell("settings", "put", item["namespace"], item["key"], item["value"])
    for alarm in scenario.get("alarms", []):
        extra = "android.intent.extra.alarm."
        label = ["--es", extra + "MESSAGE", alarm["message"]] if "message" in alarm else []
        shell("am", "start", "-a", "android.intent.action.SET_ALARM", "-p", "com.google.android.deskclock",
              "--ei", extra + "HOUR", str(alarm["hour"]), "--ei", extra + "MINUTES", str(alarm["minutes"]),
              *label, "--ez", extra + "SKIP_UI", "true")
    sms = scenario.get("sms", [])
    if sms:
        shell("cmd", "role", "add-role-holder", "android.app.role.SMS", "com.simplemobiletools.smsmessenger")
    raw_contacts = "content://com.android.contacts/raw_contacts"
    contacts = {(item["sender"], item["address"]): {} for item in sms}
    for contact in scenario.get("contacts", []):
        contacts.setdefault((contact["name"], contact["phone"]), {}).update(contact)
    for (sender, address), contact in contacts.items():
        # The content CLI does not return the inserted ID. Tag this row before looking it up.
        source = sha256(json.dumps([sender, address]).encode()).hexdigest()[:32] if dry_run else uuid4().hex
        shell("content", "insert", "--uri", raw_contacts, "--bind", f"sourceid:s:{source}")
        query = shlex.join(["content", "query", "--uri", raw_contacts, "--projection", "_id",
                            "--where", f"sourceid='{source}'"])
        insert = 'content insert --uri content://com.android.contacts/data --bind raw_contact_id:i:"$id"'
        data = [("name", sender), ("phone_v2", address)]
        data.extend((mime, contact[key]) for key, mime in (("email", "email_v2"), ("company", "organization"),
                                                          ("note", "note")) if key in contact)
        fields = [f"{insert} --bind mimetype:s:vnd.android.cursor.item/{mime} --bind {shlex.quote('data1:s:' + value)}"
                  for mime, value in data]
        script = " && ".join([f"id=$({query} | sed -n 's/^Row: [0-9]* _id=\\([0-9]*\\)$/\\1/p')",
                              '[ -n "$id" ]', *fields])
        operations.append({"command": [*adb, "shell", script]})
    for item in sms:
        operations.append({"command": [*adb, "emu", "sms", "send", item["address"], item["body"]]})

    def insert_row(uri, bindings):
        shell_args("content", "insert", "--uri", uri, *(arg for bind in bindings for arg in ("--bind", bind)))

    for call in scenario.get("call_logs", []):
        date = call.get("datetime", clock.get("datetime"))
        when = local_time(date) if date else datetime.now(zone)
        call_type = {"incoming": 1, "outgoing": 2, "missed": 3}[call["call_type"]]
        bindings = [f"number:s:{call['phone']}", f"type:i:{call_type}", f"duration:i:{call.get('duration', 0)}",
                    f"date:l:{int(when.timestamp() * 1000)}"]
        if "name" in call:
            bindings.append(f"name:s:{call['name']}")  # CallLog.Calls.CACHED_NAME
        insert_row("content://call_log/calls", bindings)
    for event in scenario.get("calendar_events", []):
        bindings = ["calendar_id:i:1", f"title:s:{event['title']}", f"eventTimezone:s:{zone.key}"]
        for key, column in (("start", "dtstart"), ("end", "dtend")):
            bindings.append(f"{column}:l:{int(local_time(event[key]).timestamp() * 1000)}")
        for key, column in (("location", "eventLocation"), ("description", "description")):
            if key in event:
                bindings.append(f"{column}:s:{event[key]}")
        insert_row("content://com.android.calendar/events", bindings)
    state = scenario.get("device_state", {})
    if "battery_level" in state:
        emit("emu", "power", "capacity", str(state["battery_level"]))
    if "charging" in state:
        emit("emu", "power", "ac", "on" if state["charging"] else "off")
    if "geo" in state:
        emit("emu", "geo", "fix", str(state["geo"]["lon"]), str(state["geo"]["lat"]))
    if "dnd" in state:
        shell_args("cmd", "notification", "set_dnd", state["dnd"])
    for service in ("wifi", "bluetooth"):
        if service in state:
            shell_args("svc", service, "enable" if state[service] else "disable")
    if "clipboard" in scenario:
        shell_args("cmd", "clipboard", "set", scenario["clipboard"])
    for index, item in enumerate(scenario.get("notifications", [])):
        shell_args("cmd", "notification", "post", "-t", item["title"], item.get("tag", f"seed-{index}"), item["text"])
    if sms:
        shell("cmd", "statusbar", "collapse")
        shell("input", "keyevent", "KEYCODE_HOME")
    if not dry_run and operations:
        run = run_fn or subprocess.run
        with TemporaryDirectory() as staging:
            for operation in operations:
                command = operation["command"]
                if "content" in operation:
                    local = Path(staging) / Path(command[-2]).name
                    if operation.get("encoding") == "base64":
                        local.write_bytes(base64.b64decode(operation["content"]))
                    else:
                        local.write_text(operation["content"], encoding="utf-8")
                    command = [*command[:-2], str(local), command[-1]]
                run(command, check=True, stdout=subprocess.DEVNULL)
    return operations
