# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# infra/gateway/safe_preflight.py

from __future__ import annotations
import io, re, asyncio, logging, zipfile, os, weakref
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List
from kdcube_ai_app.apps.chat.sdk.config import get_settings

from kdcube_ai_app.infra.service_hub.multimodality import MODALITY_IMAGE_MIME, MODALITY_DOC_MIME

logger = logging.getLogger(__name__)

# Text-like formats we allow even when mime is not text/*
TEXT_LIKE_MIME = {
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/html",
    "text/css",
    "text/xml",
    "text/yaml",
    "text/x-yaml",
    "text/javascript",
    "application/json",
    "application/x-ndjson",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "application/toml",
    "application/javascript",
}


# ---------- Config & Result ----------



@dataclass
class PreflightConfig:
    # AV
    av_scan: bool = False
    av_timeout_s: float = 3.0

    # Policy: generic ZIP archives (non-OOXML)
    allow_zip: bool = False

    # Policy: SVG. An SVG is a document that can execute, so it is accepted
    # only when it carries nothing executable and nothing that reaches off the
    # page. A viewer that renders one must still render it as an image.
    allow_svg: bool = True
    svg_max_bytes: int = 2 * 1024 * 1024

    # PDF limits
    pdf_max_pages: int = 500
    pdf_max_objects_hint: int = 100_000
    pdf_max_objstm: int = 2_000
    pdf_max_updates: int = 5
    pdf_total_declared_stream_len_max: int = 100 * 1024 * 1024  # best-effort

    # ZIP/OOXML limits
    zip_max_files: int = 2_000
    zip_max_uncompressed_total: int = 120 * 1024 * 1024
    zip_max_ratio: float = 200.0
    zip_disallow_nested_zip: bool = True

    # Text limits
    text_max_bytes: int = 10 * 1024 * 1024

    # Policy: audio. Recorded voice in a common container (OGG, WebM, MP4/M4A,
    # WAV), recognized by its leading bytes, never by the declared type alone.
    # Audio is data for a player or a transcriber, not something that executes.
    allow_audio: bool = True
    audio_max_bytes: int = 25 * 1024 * 1024

    # OOXML allowlist
    allow_docx: bool = True
    allow_pptx: bool = True
    allow_xlsx: bool = True
    allow_macros: bool = False  # block .docm/.pptm

@dataclass
class PreflightResult:
    allowed: bool
    reasons: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)
    def deny(self, reason: str):
        self.allowed = False
        self.reasons.append(reason)
        return self

# ---------- Utilities ----------

def sniff_magic(data: bytes, filename: str = "") -> str:
    try:
        import magic  # type: ignore
        m = magic.from_buffer(data, mime=True)
        if m:
            return m
    except Exception:
        pass
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data[:2] == b"PK":
        return "application/zip"
    fn = filename.lower()
    if fn.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if fn.endswith(".png"):
        return "image/png"
    if fn.endswith(".gif"):
        return "image/gif"
    if fn.endswith(".webp"):
        return "image/webp"
    if fn.endswith(".txt"):
        return "text/plain"
    if fn.endswith(".md"):
        return "text/markdown"
    if fn.endswith(".json"):
        return "application/json"
    if fn.endswith((".yml", ".yaml")):
        return "application/x-yaml"
    if fn.endswith(".csv"):
        return "text/csv"
    if fn.endswith(".toml"):
        return "application/toml"
    return "application/octet-stream"

# ---------- AV (async) ----------

AV_CLEAN = "clean"
AV_INFECTED = "infected"
AV_NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class AVCheck:
    """What a scan says about some bytes: ``AV_CLEAN``, ``AV_INFECTED`` (with the signature) or ``AV_NOT_CHECKED``
    (with why: the scanner didn't answer, was too slow, or refused the bytes)."""

    state: str
    detail: str = ""


#: Scans one process has under way at once. The others wait their turn: they would only wait in the scanner instead.
AV_SCANS_AT_ONCE = 4
_AV_UNIX_SOCKET = "/var/run/clamav/clamd.ctl"
_AV_CHUNK = 64 * 1024
_av_turns: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


async def _av_connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if os.path.exists(_AV_UNIX_SOCKET):
        try:
            return await asyncio.open_unix_connection(_AV_UNIX_SOCKET)
        except OSError:
            pass
    av = get_settings().PLATFORM.HOSTED_SERVICES.AV
    return await asyncio.open_connection(av.CLAMAV_HOST, av.CLAMAV_PORT)


async def _av_scan(data: bytes) -> AVCheck:
    """One scan in clamd's INSTREAM protocol. No thread is held, so a scanner that hangs keeps nobody else waiting."""
    reader, writer = await _av_connect()
    try:
        writer.write(b"nINSTREAM\n")
        for start in range(0, len(data), _AV_CHUNK):
            chunk = data[start:start + _AV_CHUNK]
            writer.write(len(chunk).to_bytes(4, "big") + chunk)
            await writer.drain()
        writer.write(bytes(4))
        await writer.drain()
        answer = (await reader.readline()).decode("utf-8", "replace").strip()
    finally:
        writer.transport.abort()
    if answer == "stream: OK":
        return AVCheck(AV_CLEAN)
    if answer.startswith("stream: ") and answer.endswith(" FOUND"):
        signature = answer[len("stream: "):-len(" FOUND")]
        if signature.startswith("Heuristics.Limits.Exceeded"):  # skipped for its size, not judged
            return AVCheck(AV_NOT_CHECKED, "over the scanner's own limits")
        return AVCheck(AV_INFECTED, signature)
    return AVCheck(AV_NOT_CHECKED, f"scanner answered {answer[:80] or 'nothing'}")


async def av_check_bytes_async(data: bytes, timeout_s: float) -> AVCheck:
    """
    Scan with ClamAV. Never raises: bytes that no scanner judged are ``AV_NOT_CHECKED``, with one line in the log.
    ``timeout_s`` bounds the wait for a turn, and then the whole scan, its connection included.
    """
    turns = _av_turns.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(AV_SCANS_AT_ONCE))
    try:
        await asyncio.wait_for(turns.acquire(), timeout_s)
    except asyncio.TimeoutError:
        check = AVCheck(AV_NOT_CHECKED, "too many scans at once")
    else:
        try:
            check = await asyncio.wait_for(_av_scan(data), timeout_s)
        except asyncio.TimeoutError:
            check = AVCheck(AV_NOT_CHECKED, "timeout")
        except Exception as exc:
            check = AVCheck(AV_NOT_CHECKED, type(exc).__name__)
        finally:
            turns.release()
    if check.state == AV_NOT_CHECKED:
        logger.warning("Upload not checked by the virus scanner: %s (%d bytes)", check.detail, len(data))
    return check


async def av_scan_bytes_async(data: bytes, timeout_s: float) -> tuple[bool, str]:
    """
    Returns (infected, signature_desc). Bytes that were not checked count as not infected here; a caller that must
    know uses ``av_check_bytes_async``.
    """
    check = await av_check_bytes_async(data, timeout_s)
    return (True, check.detail) if check.state == AV_INFECTED else (False, "")

# ---------- PDF preflight ----------

_P_LEN = re.compile(rb"/Length\s+(\d+)")
def preflight_pdf(data: bytes, cfg: PreflightConfig) -> PreflightResult:
    r = PreflightResult(allowed=True, meta={"type": "pdf"})
    if not data.startswith(b"%PDF"):
        return r.deny("Not a PDF")

    updates = data.count(b"startxref")
    if updates > cfg.pdf_max_updates:
        r.deny(f"Too many incremental updates: {updates}>{cfg.pdf_max_updates}")

    obj_hint = data.count(b" obj")
    if obj_hint > cfg.pdf_max_objects_hint:
        r.deny(f"Too many objects (hint): {obj_hint}>{cfg.pdf_max_objects_hint}")

    objstm = data.count(b"/ObjStm")
    if objstm > cfg.pdf_max_objstm:
        r.deny(f"Too many object streams: {objstm}>{cfg.pdf_max_objstm}")

    pages_hint = data.count(b"/Type /Page")
    if pages_hint > cfg.pdf_max_pages:
        r.deny(f"Too many pages (hint): {pages_hint}>{cfg.pdf_max_pages}")

    if len(data) <= 8 * 1024 * 1024:
        total_declared = 0
        for m in _P_LEN.finditer(data):
            try:
                total_declared += int(m.group(1))
                if total_declared > cfg.pdf_total_declared_stream_len_max:
                    r.deny("Declared stream lengths exceed limit")
                    break
            except Exception:
                continue
        r.meta["pdf_total_declared_stream_len"] = total_declared

    r.meta.update({
        "updates": updates,
        "objects_hint": obj_hint,
        "objstm": objstm,
        "pages_hint": pages_hint,
        "bytes": len(data),
    })
    return r

# ---------- ZIP/OOXML preflight ----------

def _is_zip_nested(name: str) -> bool:
    n = name.lower()
    return n.endswith((".zip", ".jar", ".war", ".apk"))

def preflight_zip_ooxml(data: bytes, cfg: PreflightConfig) -> PreflightResult:
    r = PreflightResult(allowed=True, meta={"type": "zip"})
    if data[:2] != b"PK":
        return r.deny("Not a ZIP")

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        return r.deny(f"ZIP open failed: {e!r}")

    infos = zf.infolist()
    files = len(infos)
    if files > cfg.zip_max_files:
        return r.deny(f"Too many entries: {files}>{cfg.zip_max_files}")

    total_uncomp = 0
    suspicious_ratio = False
    nested = False
    for zi in infos:
        total_uncomp += zi.file_size
        comp = max(1, zi.compress_size)
        if (zi.file_size / comp) > cfg.zip_max_ratio:
            suspicious_ratio = True
        if cfg.zip_disallow_nested_zip and _is_zip_nested(zi.filename):
            nested = True
        if total_uncomp > cfg.zip_max_uncompressed_total:
            return r.deny("ZIP expands too large")

    if suspicious_ratio:
        r.deny(f"Suspicious compression ratio > {cfg.zip_max_ratio}")
    if nested:
        r.deny("Nested archives not allowed")

    # OOXML policy
    ooxml_kind = None
    try:
        names = set(zf.namelist())
        if "[Content_Types].xml" in names:
            ct = zf.read("[Content_Types].xml").decode("utf-8", "replace")
            if "wordprocessingml.document" in ct:
                ooxml_kind = "docx"
            if "presentationml.presentation" in ct:
                ooxml_kind = "pptx"
            if "spreadsheetml.sheet" in ct:
                ooxml_kind = "xlsx"
            macro = ("macroEnabled" in ct) or (".vbaProject" in "\n".join(names))
            if macro and not cfg.allow_macros:
                r.deny("Macro-enabled OOXML is not allowed")
            if ooxml_kind == "docx" and not cfg.allow_docx:
                r.deny("DOCX not allowed by policy")
            if ooxml_kind == "pptx" and not cfg.allow_pptx:
                r.deny("PPTX not allowed by policy")
            if ooxml_kind == "xlsx" and not cfg.allow_xlsx:
                r.deny("XLSX not allowed by policy")
    except Exception:
        pass

    r.meta.update({"files": files, "total_uncompressed": total_uncomp, "ooxml_kind": ooxml_kind})
    return r

# ---------- Text preflight ----------

def preflight_text(data: bytes, cfg: PreflightConfig) -> PreflightResult:
    r = PreflightResult(allowed=True, meta={"type": "text", "bytes": len(data)})
    if len(data) > cfg.text_max_bytes:
        r.deny(f"Text too large: {len(data)}>{cfg.text_max_bytes}")
    return r

# ---------- Image preflight ----------

def preflight_image(data: bytes, mime: str) -> PreflightResult:
    return PreflightResult(allowed=True, meta={"type": "image", "mime": mime, "bytes": len(data)})

# ---------- SVG preflight ----------

# Every construct below either runs code or fetches something while the image is
# being drawn. An SVG carrying none of them is a picture; one carrying any of
# them is a page, and a surface that renders it has become an execution surface.
_SVG_FORBIDDEN_ELEMENTS = (
    "script", "foreignobject", "iframe", "embed", "object", "audio", "video",
    "animate", "animatetransform", "animatemotion", "set", "handler",
)
_SVG_FORBIDDEN_ATTR_PREFIXES = ("on",)          # onload, onclick, onbegin, ...
_SVG_FORBIDDEN_URI_SCHEMES = ("javascript:", "vbscript:", "data:text/html")

# CSS reaches the network too: url(...) in a <style> sheet, in style="...", or in a
# presentation attribute (fill="url(...)") is fetched by a browser that opens the
# SVG as a document, and @import loads a whole sheet. CSS escapes (\75rl, u\72l)
# and comments are undone first, so a disguised reference reads as what the
# browser will read.
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|(.))", re.S)
_CSS_URL = re.compile(r"url\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)]*?))\s*\)", re.S)
# Functions that take a bare string as an address, besides url().
_CSS_STRING_FETCH = re.compile(r"(?:-webkit-)?image-set\(|(?<![a-z-])image\(|@import", re.S)


def _css_plain(text: str) -> str:
    """CSS text as the browser tokenizes it: comments dropped, escapes decoded, lower case."""

    def unescape(match: re.Match) -> str:
        if match.group(1):
            code = int(match.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF else "\ufffd"
        return match.group(2)

    return _CSS_ESCAPE.sub(unescape, _CSS_COMMENT.sub("", text)).lower()


def _local_reference(target: str) -> bool:
    """A reference that stays inside the picture: a #fragment, or inline data."""

    target = target.strip()
    return target.startswith("#") or (target.startswith("data:") and not target.startswith("data:text/html"))


def _css_external_reference(text: str) -> Optional[str]:
    """What in this CSS makes the browser fetch from elsewhere, or None."""

    plain = _css_plain(text)
    fetch = _CSS_STRING_FETCH.search(plain)
    if fetch:
        return fetch.group(0).rstrip("(")
    matches = list(_CSS_URL.finditer(plain))
    for match in matches:
        target = next(group for group in match.groups() if group is not None)
        if not _local_reference(target):
            return "url()"
    if plain.count("url(") > len(matches):
        return "url()"  # an unterminated url( is refused rather than guessed at
    return None


def preflight_svg(data: bytes, cfg: PreflightConfig) -> PreflightResult:
    """Accept an SVG only when it is a drawing, and say which construct refused it."""

    r = PreflightResult(allowed=True, meta={"type": "image", "mime": "image/svg+xml", "bytes": len(data)})
    if not cfg.allow_svg:
        return r.deny("SVG not allowed by policy")
    if len(data) > cfg.svg_max_bytes:
        return r.deny(f"SVG too large: {len(data)}>{cfg.svg_max_bytes}")

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return r.deny("SVG is not valid UTF-8")

    # Parsed, not pattern-matched: a regex over the source is defeated by
    # entities and encoding, and the parser is what the renderer will use.
    import xml.etree.ElementTree as ElementTree

    # The default tree builder drops processing instructions, so a document-level
    # <?xml-stylesheet href="https://..."?> would never reach the walk below and
    # its sheet would be fetched by a browser opening the SVG. They are recorded
    # here and refused: a drawing needs none (the XML declaration is not one).
    class _Builder(ElementTree.TreeBuilder):
        instructions: List[str] = []

        def pi(self, target, data=None):  # noqa: D401 - parser callback
            self.instructions.append(str(target or ""))

    builder = _Builder()
    builder.instructions = []
    parser = ElementTree.XMLParser(target=builder)
    try:
        # Entity declarations are how an XML document reads local files and
        # expands until it exhausts memory. The stdlib parser does not expand
        # external entities, and a document that declares any is refused rather
        # than trusted to the parser's defaults.
        if "<!ENTITY" in text or "<!DOCTYPE" in text:
            return r.deny("SVG declares a DOCTYPE or entity")
        root = ElementTree.fromstring(text, parser=parser)
    except ElementTree.ParseError as exc:
        return r.deny(f"SVG is not well-formed XML: {exc}")

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    if builder.instructions:
        return r.deny(f"SVG contains the processing instruction <?{builder.instructions[0]}?>")

    if local(root.tag) != "svg":
        return r.deny(f"Root element is {local(root.tag)}, not svg")

    elements = 0
    for node in root.iter():
        elements += 1
        name = local(node.tag)
        if name in _SVG_FORBIDDEN_ELEMENTS:
            r.deny(f"SVG contains <{name}>")
        for raw_attr, value in node.attrib.items():
            attr = local(raw_attr)
            # xml:base re-roots every relative reference below it, a #fragment
            # included, at another address; refused, so a fragment stays local.
            if raw_attr == "{http://www.w3.org/XML/1998/namespace}base":
                r.deny("SVG sets xml:base")
            if attr.startswith(_SVG_FORBIDDEN_ATTR_PREFIXES) and len(attr) > 2:
                r.deny(f"SVG contains the event attribute {attr}")
            lowered = str(value or "").strip().lower().replace(" ", "")
            if lowered.startswith(_SVG_FORBIDDEN_URI_SCHEMES):
                r.deny(f"SVG references a script URI in {attr}")
            # An external reference makes rendering the image a network request
            # from the reader's browser, which leaks who opened it and when.
            # Any scheme or path other than a #fragment or inline data counts:
            # a relative path or file: is fetched just as https: is.
            if attr in ("href", "src") and value and not _local_reference(str(value)):
                r.deny(f"SVG references an external resource in {attr}")
            # The same reference written as CSS: style="...", or a presentation
            # attribute such as fill, stroke, filter, mask, clip-path or marker.
            css = _css_external_reference(str(value or ""))
            if css:
                r.deny(f"SVG references an external resource through CSS {css} in {attr}")
        if name == "style":
            css = _css_external_reference("".join(node.itertext()))
            if css:
                r.deny(f"SVG references an external resource through CSS {css} in <style>")

    r.meta["elements"] = elements
    return r


# ---------- Audio preflight ----------

# Declared types that ask for the audio branch. Browsers record WebM (Chrome,
# Firefox) or MP4 (Safari); Telegram voice notes are OGG/Opus.
AUDIO_MIME = {
    "audio/ogg", "audio/opus", "application/ogg",
    "audio/webm",
    "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac",
    "audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave",
}

# ISO base media (MP4/M4A) major brands an audio recording carries.
_MP4_AUDIO_BRANDS = {
    b"M4A ", b"M4B ", b"mp42", b"mp41", b"isom", b"iso2", b"iso5", b"iso6", b"dash", b"3gp4", b"3gp5",
}

# The type each recognized container is reported as.
_AUDIO_CONTAINER_MIME = {"ogg": "audio/ogg", "webm": "audio/webm", "mp4": "audio/mp4", "wav": "audio/wav"}


def sniff_audio(data: bytes) -> Optional[str]:
    """The audio container these bytes start with ("ogg", "webm", "mp4", "wav"), or None."""

    if data[:4] == b"OggS":
        return "ogg"
    # Matroska/WebM: the EBML header, and a "webm" DocType near the start.
    if data[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in data[:64]:
        return "webm"
    if data[4:8] == b"ftyp" and data[8:12] in _MP4_AUDIO_BRANDS:
        return "mp4"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    return None


# A track handler of type "vide" in an ISO base media file (the hdlr box:
# size, "hdlr", version and flags, pre_defined, then the handler type).
_MP4_HDLR = b"hdlr"
# Matroska CodecID element (ID 0x86, a one-byte size) naming a video codec.
_MKV_VIDEO_CODEC = re.compile(rb"\x86[\x81-\xbf]V_")
# The first Cluster (ID 0x1F43B675): Tracks precede it, so the search stops there.
_MKV_CLUSTER = b"\x1f\x43\xb6\x75"


def has_video_track(data: bytes, container: str) -> bool:
    """Whether an MP4, WebM or OGG container also carries a video track (it is then a video, not a recording)."""

    if container == "mp4":
        start = data.find(_MP4_HDLR)
        while start != -1:
            if data[start + 12:start + 16] == b"vide":
                return True
            start = data.find(_MP4_HDLR, start + 4)
        return False
    if container == "webm":
        cluster = data.find(_MKV_CLUSTER)
        header = data if cluster == -1 else data[:cluster]
        return _MKV_VIDEO_CODEC.search(header) is not None
    if container == "ogg":
        # A Theora stream's identification header sits in the first pages.
        return b"\x80theora" in data[:65536]
    return False


def preflight_audio(data: bytes, cfg: PreflightConfig) -> PreflightResult:
    """Accept audio only in a supported container, recognized by its bytes, within the size cap."""

    r = PreflightResult(allowed=True, meta={"type": "audio", "bytes": len(data)})
    if not cfg.allow_audio:
        return r.deny("Audio not allowed by policy")
    if len(data) > cfg.audio_max_bytes:
        return r.deny(f"Audio too large: {len(data)}>{cfg.audio_max_bytes}")
    container = sniff_audio(data)
    if container is None:
        return r.deny("Audio content is not a supported container (OGG, WebM, MP4, WAV)")
    # MP4, WebM and OGG are general containers: video uses the same brands, DocType and pages.
    # A file that carries a video track is a video, and video is not admitted here.
    if has_video_track(data, container):
        return r.deny(f"Audio container ({container}) carries a video track")
    r.meta.update({"container": container, "mime": _AUDIO_CONTAINER_MIME[container]})
    return r


# ---------- Dispatcher (async) ----------

async def preflight_async(
        data: bytes,
        filename: str,
        mime_hint: Optional[str],
        cfg: Optional[PreflightConfig] = None
) -> PreflightResult:
    cfg = cfg or PreflightConfig()
    mime = (mime_hint or "").lower().strip() or sniff_magic(data, filename)
    res = PreflightResult(allowed=True, meta={"mime": mime, "filename": filename})

    if cfg.av_scan:
        check = await av_check_bytes_async(data, cfg.av_timeout_s)
        # The caller decides about AV_NOT_CHECKED: it doesn't refuse the upload here.
        res.meta["av"] = check.state
        if check.state == AV_INFECTED:
            return res.deny(f"AV detected malware: {check.detail}")

    # Audio first, by its bytes or its declared type: a recording's leading bytes
    # never look like a PDF, ZIP or image, and an audio claim whose bytes are not
    # a supported container is refused here instead of falling through.
    if sniff_audio(data) is not None or mime.split(";", 1)[0].strip() in AUDIO_MIME:
        r = preflight_audio(data, cfg)
        res.meta.update(r.meta)
        if not r.allowed:
            res.allowed = False
            res.reasons.extend(r.reasons)
        return res

    if mime in MODALITY_DOC_MIME or data.startswith(b"%PDF"):
        r = preflight_pdf(data, cfg)
        res.meta.update(r.meta)
        if not r.allowed:
            res.allowed = False
            res.reasons.extend(r.reasons)
        return res

    if (
            mime in (
            "application/zip",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ) or data[:2] == b"PK"
    ):
        r = preflight_zip_ooxml(data, cfg)
        res.meta.update(r.meta)

        # If not OOXML (i.e., a generic archive), enforce policy switch
        if r.meta.get("ooxml_kind") is None and not cfg.allow_zip:
            return res.deny("Archives (ZIP) are disallowed by policy")

        if not r.allowed:
            res.allowed = False
            res.reasons.extend(r.reasons)
        return res

    if mime == "image/svg+xml":
        r = preflight_svg(data, cfg)
        res.meta.update(r.meta)
        if not r.allowed:
            res.allowed = False
            res.reasons.extend(r.reasons)
        return res

    if mime in MODALITY_IMAGE_MIME:
        r = preflight_image(data, mime)
        res.meta.update(r.meta)
        return res

    if mime in TEXT_LIKE_MIME or mime.startswith("text/"):
        r = preflight_text(data, cfg)
        res.meta.update(r.meta)
        if not r.allowed:
            res.allowed = False
            res.reasons.extend(r.reasons)
        return res

    return res.deny(f"Unsupported or unknown type: {mime}")
