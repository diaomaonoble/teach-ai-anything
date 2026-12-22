"""Bounded, lossless offline evidence archive and HTTP batch decomposition.

No network, configuration files, third-party dependencies, or request execution.
Pass the SESSION root to CaptureArchive; every returned path is relative to that
same root. Objects use gzip level 1 by default; SHA-256/byte_length describe the
original uncompressed bytes, never character counts or the gzip wrapper.

One writer instance per root; threads sharing that instance are serialized.
Every successful put synchronously fsyncs a complete object and index.jsonl row.
Failures raise ArchiveError with a JSON-compatible .descriptor for the caller's
gap ledger. No truncation and no content-based event deduplication take place.
The index contains descriptors and bounded caller-supplied SUMMARY metadata, not
bodies. A process hard-kill/power loss can leave an orphan object or .part: these
are not indexed successes; do not infer success from directory enumeration.

read_archived_bytes/read_archived_text are STRICTLY read-only module entrypoints:
they do not instantiate an archive, make directories, create indexes, or repair
anything. Reading always checks path, compression, decompressed length and hash.
Header redaction is deliberately narrow and is NOT a general secrets guarantee.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from email.message import Message
import gzip
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import threading
import uuid
import zlib

DEFAULT_MAX_ITEM_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_ITEMS = 100_000
DEFAULT_MAX_METADATA_BYTES = 16 * 1024
DEFAULT_MIN_FREE_BYTES = 8 * 1024 * 1024
MAX_READ_BYTES = DEFAULT_MAX_TOTAL_BYTES
MAX_INDEX_LINE_BYTES = 128 * 1024
MAX_INDEX_RECORDS = 1_000_000
MAX_BATCH_DEPTH = 16
MAX_BATCH_ITEMS = 10_000
MAX_BATCH_BYTES = DEFAULT_MAX_ITEM_BYTES
_CHUNK = 1024 * 1024
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_KIND = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)), *("LPT" + str(i) for i in range(1, 10))}


class ArchiveError(Exception):
    """Recognizable failure; persist descriptor in the parent gap ledger."""

    def __init__(self, code, message, descriptor=None):
        super().__init__(message)
        self.code = code
        self.descriptor = {
            "path": None, "sha256": None, "byte_length": None,
            "encoding": None, "compression": None,
        }
        if descriptor:
            self.descriptor.update(descriptor)
        self.descriptor.update(status="error", truncated=False, error={"code": code, "message": message})


def _safe_relative_path(root, value):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value or ":" in value:
        raise ArchiveError("unsafe_path", "Archive path must be a safe relative path")
    parts = value.split("/")
    if any(part in ("", ".", "..") or part.endswith((" ", ".")) or any(ord(c) < 32 for c in part) for part in parts):
        raise ArchiveError("unsafe_path", "Archive path contains unsafe components")
    if Path(value).is_absolute() or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ArchiveError("unsafe_path", "Absolute archive paths are forbidden")
    base = Path(root).resolve()
    candidate = base.joinpath(*parts)
    cursor = base
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink() or (hasattr(cursor, "is_junction") and cursor.is_junction()):
            raise ArchiveError("unsafe_path", "Archive references cannot traverse symlinks or junctions")
    try:
        resolved = candidate.resolve()
        resolved.relative_to(base)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ArchiveError("unsafe_path", "Archive path escapes its root") from exc
    return resolved


def _validate_ref(root, ref):
    if not isinstance(ref, Mapping):
        raise ArchiveError("invalid_reference", "Archive reference must be a descriptor")
    path = _safe_relative_path(root, ref.get("path"))
    length = ref.get("byte_length")
    digest = ref.get("sha256")
    if (ref.get("status") not in ("saved", "ok") or ref.get("truncated") is not False
            or not isinstance(length, int) or isinstance(length, bool) or not 0 <= length <= MAX_READ_BYTES
            or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or ref.get("compression") not in ("gzip", "none")
            or ref.get("encoding") not in ("utf-8", "binary")):
        raise ArchiveError("invalid_reference", "Reference lacks valid integrity, encoding or compression fields")
    return path, length, digest


def read_archived_bytes(root, ref) -> bytes:
    """Read and verify a session-relative ref; no writes or archive construction."""
    path, expected_length, expected_hash = _validate_ref(root, ref)
    digest = hashlib.sha256()
    chunks = []
    length = 0
    try:
        with path.open("rb") as raw:
            stream = gzip.GzipFile(fileobj=raw, mode="rb") if ref["compression"] == "gzip" else raw
            try:
                while True:
                    chunk = stream.read(min(_CHUNK, expected_length - length + 1))
                    if not chunk:
                        break
                    length += len(chunk)
                    if length > expected_length:
                        raise ArchiveError("integrity_mismatch", "Decompressed bytes exceed reference length")
                    digest.update(chunk)
                    chunks.append(chunk)
            finally:
                if stream is not raw:
                    stream.close()
    except ArchiveError:
        raise
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ArchiveError("integrity_mismatch", "Compressed archive object is corrupt") from exc
    except OSError as exc:
        raise ArchiveError("read_failed", "Archive object could not be read") from exc
    if length != expected_length or digest.hexdigest() != expected_hash:
        raise ArchiveError("integrity_mismatch", "Archive byte length or SHA-256 does not match reference")
    return b"".join(chunks)


def read_archived_text(root, ref) -> str:
    """Read UTF-8 text with exact byte integrity, without modifying any files."""
    raw = read_archived_bytes(root, ref)
    if ref.get("encoding") != "utf-8":
        raise ArchiveError("not_text", "Binary archive reference is not UTF-8 text")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveError("invalid_utf8", "Archived text is not valid UTF-8") from exc


# Short names retained for simple local use; these too are strictly read-only.
read_bytes = read_archived_bytes
read_text = read_archived_text


def read_body_bytes(value, root=None) -> bytes:
    """Read a new ref/body_ref or legacy inline/CDP {body,base64Encoded}."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    if not isinstance(value, Mapping):
        raise ArchiveError("invalid_reference", "Body must be inline bytes/text, a CDP body, or an archive ref")
    if "body_ref" in value:
        return read_body_bytes(value["body_ref"], root)
    if "path" in value:
        if root is None:
            raise ArchiveError("missing_root", "A session root is required for archived content")
        return read_archived_bytes(root, value)
    body = value.get("body")
    if not isinstance(body, str):
        raise ArchiveError("invalid_reference", "Legacy inline body must be a string")
    if value.get("base64Encoded") is True:
        try:
            return base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ArchiveError("invalid_base64", "Legacy base64 body is malformed") from exc
    return body.encode("utf-8")


def read_body_text(value, root=None) -> str:
    """Resolve legacy inline/new ref and decode UTF-8 without changing values."""
    try:
        return read_body_bytes(value, root).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveError("invalid_utf8", "Body is not valid UTF-8") from exc


def _index_rows(root):
    path = _safe_relative_path(root, "index.jsonl")
    if not path.exists():
        return
    try:
        seen = set()
        with path.open("rb") as handle:
            for number in range(1, MAX_INDEX_RECORDS + 2):
                line = handle.readline(MAX_INDEX_LINE_BYTES + 1)
                if not line:
                    break
                if number > MAX_INDEX_RECORDS or len(line) > MAX_INDEX_LINE_BYTES or not line.endswith(b"\n"):
                    raise ValueError("Index record is oversized, incomplete or count is excessive")
                row = json.loads(line.decode("utf-8"))
                target, _, _ = _validate_ref(root, row)
                if (row.get("sequence") != number or row["path"] in seen
                        or not isinstance(row.get("meta"), dict) or not target.is_file()):
                    raise ValueError("Index record sequence, object or metadata is invalid")
                seen.add(row["path"])
                yield row
    except (OSError, ValueError, TypeError, UnicodeError, ArchiveError) as exc:
        raise ArchiveError("invalid_index", "Archive index is invalid; explicit recovery is required") from exc


class CaptureArchive:
    """Synchronous, per-instance thread-safe complete-content store.

    Budgets are uncompressed bytes (item/session) and count; exceeding any limit
    raises rather than storing a prefix. Metadata must be a small JSON summary.
    Reopening reconstructs budgets from the index; it never rewrites old rows.
    Do not concurrently construct multiple writer instances for the same root.
    """

    def __init__(self, root, *, max_item_bytes=DEFAULT_MAX_ITEM_BYTES,
                 max_total_bytes=DEFAULT_MAX_TOTAL_BYTES, max_items=DEFAULT_MAX_ITEMS,
                 max_metadata_bytes=DEFAULT_MAX_METADATA_BYTES,
                 min_free_bytes=DEFAULT_MIN_FREE_BYTES, compress=True):
        for name, value in (("max_item_bytes", max_item_bytes), ("max_total_bytes", max_total_bytes),
                            ("max_items", max_items), ("max_metadata_bytes", max_metadata_bytes)):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ArchiveError("invalid_budget", name + " must be a positive integer")
        if (max_item_bytes > MAX_READ_BYTES or max_total_bytes > MAX_READ_BYTES
                or max_items > MAX_INDEX_RECORDS or max_metadata_bytes > MAX_INDEX_LINE_BYTES // 2
                or not isinstance(min_free_bytes, int) or isinstance(min_free_bytes, bool) or min_free_bytes < 0
                or not isinstance(compress, bool)):
            raise ArchiveError("invalid_budget", "Archive budget exceeds supported bounds or has invalid type")
        self.root = Path(root).resolve()
        self.max_item_bytes = max_item_bytes
        self.max_total_bytes = max_total_bytes
        self.max_items = max_items
        self.max_metadata_bytes = max_metadata_bytes
        self.min_free_bytes = min_free_bytes
        self.compress = compress
        self._lock = threading.RLock()
        self._closed = False
        self._poisoned = False
        self._count = 0
        self._total_bytes = 0
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            for row in _index_rows(self.root):
                self._count += 1
                self._total_bytes += row["byte_length"]
        except ArchiveError:
            raise
        except OSError as exc:
            raise ArchiveError("write_failed", "Archive directory could not be initialized") from exc

    def put_text(self, kind, text, **meta):
        if not isinstance(text, str):
            raise ArchiveError("invalid_text", "put_text requires a string")
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ArchiveError("invalid_utf8", "Text contains invalid Unicode surrogate data") from exc
        return self._put(kind, data, "utf-8", meta)

    def put_bytes(self, kind, data, **meta):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ArchiveError("invalid_bytes", "put_bytes requires bytes-like input")
        return self._put(kind, bytes(data), "binary", meta)

    def _put(self, kind, data, encoding, meta):
        descriptor = {"path": None, "kind": kind if isinstance(kind, str) else None,
                      "byte_length": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                      "encoding": encoding, "compression": "gzip" if self.compress else "none",
                      "status": "saved", "truncated": False}
        def fail(code, message):
            raise ArchiveError(code, message, descriptor)
        with self._lock:
            if self._closed:
                fail("archive_closed", "Archive is closed; content was not stored")
            if self._poisoned:
                fail("index_write_failed", "Index requires explicit recovery before further writes")
            if (not isinstance(kind, str) or not _KIND.fullmatch(kind) or ".." in kind
                    or kind.endswith(".") or kind.split(".", 1)[0].upper() in _RESERVED):
                fail("invalid_kind", "Kind must be a safe non-reserved basename token")
            if len(data) > self.max_item_bytes:
                fail("item_budget_exceeded", "Complete content exceeds the per-item byte budget")
            if self._total_bytes + len(data) > self.max_total_bytes:
                fail("session_budget_exceeded", "Complete content exceeds the session byte budget")
            if self._count >= self.max_items:
                fail("item_count_exceeded", "Archive event count budget has been reached")
            try:
                metadata_json = json.dumps(meta, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                metadata_bytes = metadata_json.encode("utf-8")
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ArchiveError("invalid_metadata", "Summary metadata must be valid finite JSON", descriptor) from exc
            if len(metadata_bytes) > self.max_metadata_bytes:
                fail("metadata_budget_exceeded", "Summary metadata exceeds its byte budget")
            descriptor.update(sequence=self._count + 1, meta=json.loads(metadata_json))
            try:
                # Conservative incompressible-size allowance, plus index and reserve.
                needed = len(data) + len(data) // 1000 + _CHUNK + len(metadata_bytes) + self.min_free_bytes
                if shutil.disk_usage(self.root).free < needed:
                    fail("insufficient_disk", "Insufficient free disk space for complete content and reserve")
            except OSError as exc:
                raise ArchiveError("disk_check_failed", "Free disk space could not be checked", descriptor) from exc
            name = "%08d_%s_%s.bin%s" % (self._count + 1, uuid.uuid4().hex, kind, ".gz" if self.compress else "")
            target = _safe_relative_path(self.root, name)
            part = _safe_relative_path(self.root, name + ".part")
            published = False
            indexed = False
            failure_code = "write_failed"
            try:
                with part.open("xb") as raw:
                    if self.compress:
                        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=1, mtime=0) as stream:
                            for offset in range(0, len(data), _CHUNK):
                                stream.write(data[offset:offset + _CHUNK])
                    else:
                        for offset in range(0, len(data), _CHUNK):
                            view = memoryview(data)[offset:offset + _CHUNK]
                            while view:
                                written = raw.write(view)
                                if not written:
                                    raise OSError("Short archive write")
                                view = view[written:]
                    raw.flush()
                    os.fsync(raw.fileno())
                os.replace(part, target)
                published = True
                descriptor["path"] = name
                failure_code = "index_write_failed"
                self._append_index(descriptor)
                indexed = True
                self._count += 1
                self._total_bytes += len(data)
                return descriptor
            except BaseException as exc:
                cleanup_failed = []
                for path in (part, target if published and not indexed else None):
                    if path is not None:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            cleanup_failed.append(path.name)
                failure = dict(descriptor, path=None)
                if cleanup_failed:
                    failure["cleanup_required"] = cleanup_failed
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                if isinstance(exc, ArchiveError):
                    failure.update({key: value for key, value in exc.descriptor.items() if key not in ("status", "error", "path", "sha256", "byte_length", "encoding", "compression")})
                raise ArchiveError(failure_code, "Complete archive object/index could not be committed", failure) from exc

    def _append_index(self, descriptor):
        path = _safe_relative_path(self.root, "index.jsonl")
        line = (json.dumps(descriptor, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > MAX_INDEX_LINE_BYTES:
            raise ArchiveError("index_write_failed", "Index record exceeds the hard line bound")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        start = None
        try:
            start = os.lseek(fd, 0, os.SEEK_END)
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError("Short index write")
                view = view[written:]
            os.fsync(fd)
        except BaseException:
            if start is not None:
                try:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                except OSError:
                    self._poisoned = True
            raise
        finally:
            os.close(fd)

    def read_bytes(self, ref):
        return read_archived_bytes(self.root, ref)

    def read_text(self, ref):
        return read_archived_text(self.root, ref)

    def read_index(self):
        with self._lock:
            return list(_index_rows(self.root))

    def flush(self):
        # No buffered worker exists: every put is already fsynced before return.
        with self._lock:
            if self._poisoned:
                raise ArchiveError("index_write_failed", "Index recovery is required")

    def close(self):
        with self._lock:
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False


_AUTH_HEADERS = {
    "authorization", "proxyauthorization", "cookie", "setcookie",
    "apikey", "xapikey", "authkey", "xauthkey", "xauthtoken", "authtoken",
    "accesstoken", "xaccesstoken", "refreshtoken", "xrefreshtoken",
    "csrftoken", "xcsrftoken", "xsrftoken", "xxsrftoken",
    "clientsecret", "xclientsecret", "authsecret", "xauthsecret",
    "password", "xpassword", "secret", "xsecret",
}


def redact_headers(headers):
    """Copy a header mapping, redacting only explicit credential header names.

    Correlation IDs, entity IDs, dates, amounts and bodies are not altered. This
    does not sanitize secrets embedded in URLs, arbitrary headers, or raw bodies.
    """
    if not isinstance(headers, Mapping):
        raise TypeError("headers must be a mapping")
    return {key: "[REDACTED]" if re.sub(r"[-_]", "", str(key)).casefold() in _AUTH_HEADERS else value
            for key, value in headers.items()}


class _BatchFailure(Exception):
    def __init__(self, code, message, part_path):
        self.error = {"code": code, "message": message, "part_path": list(part_path)}


def _content_type(value, path, *, multipart_required=False):
    if not isinstance(value, str) or "\r" in value or "\n" in value or not value.strip():
        raise _BatchFailure("invalid_content_type", "Content-Type must be a valid single header value", path)
    media = value.split(";", 1)[0].strip().lower()
    if multipart_required and media != "multipart/mixed":
        raise _BatchFailure("invalid_content_type", "Batch requires multipart/mixed", path)
    message = Message()
    message["Content-Type"] = value
    params = message.get_params(header="content-type", failobj=[])[1:]
    boundaries = [item[1] for item in params if item[0].lower() == "boundary"]
    boundary = boundaries[0] if len(boundaries) == 1 else None
    if media == "multipart/mixed":
        if not boundary:
            raise _BatchFailure("missing_boundary", "Multipart boundary is missing or ambiguous", path)
        if (not isinstance(boundary, str) or len(boundary) > 70 or boundary.endswith(" ")
                or not re.fullmatch(r"[0-9A-Za-z'()+_,./:=? -]+", boundary)):
            raise _BatchFailure("invalid_boundary", "Multipart boundary is malformed", path)
    return media, boundary


def _split_headers_body(value, path):
    # After a start line, an empty header block has just one remaining newline.
    if value.startswith("\r\n"):
        return "", value[2:]
    if value.startswith("\n"):
        return "", value[1:]
    separator = re.search(r"\r?\n\r?\n", value)
    if separator is None:
        raise _BatchFailure("malformed_headers", "Header/body separator is missing", path)
    return value[:separator.start()], value[separator.end():]


def _headers(raw, path):
    pairs = []
    for line in re.split(r"\r?\n", raw) if raw else []:
        if line.startswith((" ", "\t")) and pairs:
            pairs[-1][1] += " " + line.strip()
            continue
        if ":" not in line:
            raise _BatchFailure("malformed_headers", "Invalid header line", path)
        key, value = line.split(":", 1)
        if not _TOKEN.fullmatch(key) or any(ord(c) < 32 and c != "\t" for c in value):
            raise _BatchFailure("malformed_headers", "Invalid header name or control character", path)
        pairs.append([key, value.strip(" \t")])
    result = {}
    canonical = {}
    for key, value in pairs:
        previous = canonical.setdefault(key.lower(), key)
        if previous in result:
            old = result[previous]
            result[previous] = old + [value] if isinstance(old, list) else [old, value]
        else:
            result[previous] = value
    return result


def _header(headers, name, path, default=None):
    for key, value in headers.items():
        if key.lower() == name.lower():
            if isinstance(value, list):
                raise _BatchFailure("ambiguous_header", "Repeated structural MIME header", path)
            return value
    return default


def _parts(body, boundary, path):
    delimiter = re.compile(r"(?m)^--" + re.escape(boundary) + r"(?P<close>--)?[ \t]*(?:\r?\n|$)")
    markers = iter(delimiter.finditer(body))
    current = next(markers, None)
    if current is None:
        raise _BatchFailure("boundary_not_found", "Declared multipart boundary was not found", path)
    if current.group("close"):
        raise _BatchFailure("empty_multipart", "Multipart batch contains no HTTP parts", path)
    # A lazy one-marker lookahead avoids allocating millions of regex Match
    # objects before the caller can enforce the part-count budget.
    number = 1
    for following in markers:
        segment = body[current.end():following.start()]
        # Exactly one framing newline belongs to MIME, not to the HTTP body.
        if segment.endswith("\r\n"):
            segment = segment[:-2]
        elif segment.endswith("\n"):
            segment = segment[:-1]
        else:
            raise _BatchFailure("malformed_multipart", "Multipart delimiter lacks framing newline", path + [number])
        yield number, segment
        if following.group("close"):
            if next(markers, None) is not None:
                raise _BatchFailure("malformed_multipart", "Boundary markers follow the closing delimiter", path)
            return
        current = following
        number += 1
    raise _BatchFailure("incomplete_multipart", "Multipart closing boundary is missing", path)


def _http_item(payload, path, mime_headers, sequence):
    line_end = re.search(r"\r?\n", payload)
    if line_end is None:
        raise _BatchFailure("malformed_http", "Embedded HTTP start line is missing", path)
    start_line = payload[:line_end.start()]
    response = re.fullmatch(r"HTTP/(\d(?:\.\d)?) ([1-5]\d\d)(?: ([^\r\n]*))?", start_line)
    request = re.fullmatch(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+) ([^\s]+) HTTP/(\d(?:\.\d)?)", start_line)
    if response is None and request is None:
        raise _BatchFailure("malformed_http", "Embedded HTTP start line is malformed", path)
    raw_headers, raw_body = _split_headers_body(payload[line_end.end():], path)
    result = {"index": sequence, "sequence": sequence, "part_path": list(path), "parent_path": list(path[:-1]),
              "content_id": _header(mime_headers, "Content-ID", path), "mime_headers": mime_headers,
              "headers": _headers(raw_headers, path), "headers_raw": raw_headers,
              "body": raw_body, "start_line": start_line}
    if response:
        result.update(type="response", http_version=response[1], status=int(response[2]), reason=response[3] or "")
    else:
        result.update(type="request", method=request[1], target=request[2], http_version=request[3])
    return result


def split_http_batch(body, content_type):
    """Decompose 目标网站 multipart/mixed (including nested changesets), never replay.

    Frozen contract: {ok:bool,items:list,error:str|None}. Additional fields are
    status, containers, item_count and (on failure) error_detail containing
    {code,message,part_path}. On error,
    items can contain earlier observations but MUST NOT be treated as complete.
    part_path and parent_path are 1-based MIME part positions; sequence orders
    leaves depth-first. HTTP error statuses are observations, not parse failures.
    UTF-8 body strings are preserved exactly apart from MIME framing newlines;
    no JSON parsing, numeric coercion, GUID masking, or business redaction occurs.
    """
    items = []
    containers = []
    try:
        if isinstance(body, bytes):
            if len(body) > MAX_BATCH_BYTES:
                raise _BatchFailure("batch_budget_exceeded", "Batch exceeds the parser byte budget", [])
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _BatchFailure("invalid_utf8", "Batch bytes are not valid UTF-8", []) from exc
        elif isinstance(body, str):
            try:
                if len(body.encode("utf-8")) > MAX_BATCH_BYTES:
                    raise _BatchFailure("batch_budget_exceeded", "Batch exceeds the parser byte budget", [])
            except UnicodeEncodeError as exc:
                raise _BatchFailure("invalid_utf8", "Batch text contains invalid Unicode", []) from exc
            text = body
        else:
            raise _BatchFailure("invalid_body", "Batch body must be text or bytes", [])
        _, boundary = _content_type(content_type, [], multipart_required=True)

        def walk(value, marker, parent):
            if len(parent) >= MAX_BATCH_DEPTH:
                raise _BatchFailure("max_depth_exceeded", "Multipart nesting exceeds the parser depth bound", parent)
            for number, segment in _parts(value, marker, parent):
                part_path = parent + [number]
                if len(items) + len(containers) >= MAX_BATCH_ITEMS:
                    raise _BatchFailure("batch_count_exceeded", "Batch exceeds the parser part count bound", part_path)
                raw_headers, payload = _split_headers_body(segment, part_path)
                mime_headers = _headers(raw_headers, part_path)
                declared = _header(mime_headers, "Content-Type", part_path, "")
                media, child_boundary = _content_type(declared, part_path)
                if media == "multipart/mixed":
                    containers.append({"part_path": part_path, "parent_path": parent,
                                       "content_id": _header(mime_headers, "Content-ID", part_path),
                                       "headers": mime_headers, "type": "changeset"})
                    walk(payload, child_boundary, part_path)
                elif media == "application/http":
                    items.append(_http_item(payload, part_path, mime_headers, len(items) + 1))
                else:
                    raise _BatchFailure("invalid_part_content_type", "Part must be application/http or multipart/mixed", part_path)
        walk(text, boundary, [])
        if not items:
            raise _BatchFailure("empty_multipart", "Batch contains no HTTP messages", [])
        return {"ok": True, "items": items, "error": None,
                "status": "ok", "containers": containers, "item_count": len(items)}
    except _BatchFailure as exc:
        return {"ok": False, "items": items,
                "error": exc.error["code"] + ": " + exc.error["message"],
                "status": "error", "containers": containers,
                "item_count": len(items), "error_detail": exc.error}
