# -*- coding: utf-8 -*-
"""Atomic, checked handoff of one completed session; never removes originals.

Only call after capture/media writers and material generation have stopped. The
ZIP is staged alongside the session, fully read for CRC, then atomically renamed.
"""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import tempfile
import uuid
import zipfile
from evidence_view import EventStream, decode_payload, iter_refs

TRANSCRIBE_KIT_FILES = (
    "retranscribe.py", "transcribe.py", "analyze.py", "finalize.py", "av_recorder.py", "paths.py",
    "capture_archive.py", "evidence_view.py", "coverage_audit.py",
)
_CORE_FILES = (
    "manifest.json", "events.jsonl", "report.md", "timeline.html",
    "field_dictionary.json", "api_contract.json",
)
_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "cache", ".cache"}
_SKIP_SUFFIXES = {".zip", ".part", ".pyc", ".pyo", ".tmp"}


def _write_manifest(path, meta):
    """Atomic JSON update; preserve the previous manifest if writing fails."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         prefix=".manifest-", suffix=".part", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(meta, stream, ensure_ascii=False, indent=1, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _members(root):
    """Enumerate this session only; reject symlink/junction traversal."""
    found = []
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        keep = []
        for name in sorted(dirs):
            directory = base / name
            if name.lower() in _CACHE_DIRS:
                continue
            if directory.is_symlink() or directory.is_junction():
                raise ValueError(f"不打包跨目录链接：{directory.relative_to(root)}")
            keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = base / name
            if path.suffix.lower() in _SKIP_SUFFIXES or ".part." in name.lower():
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(f"不打包跨目录链接：{path.relative_to(root)}")
            found.append(path)
    return found


def _validate(root, meta, files):
    required = list(_CORE_FILES)
    deep = meta.get('capture_schema') == 'deep-v1' or 'capture_quality' in meta
    if deep:
        required.extend(('capture_audit.json', '采集完整性.md', 'evidence_index.jsonl'))
    av_file = meta.get("av_file")
    if av_file:
        av = Path(str(av_file))
        if av.is_absolute() or ".." in av.parts or not (root / av).resolve().is_relative_to(root):
            raise ValueError(f"av_file 必须在本会话目录内：{av_file}")
        required.append(av.as_posix())
    if meta.get("transcribed_on_recording_machine") or meta.get("transcribed_offline"):
        required.append("transcript.json")
    if meta.get("has_audio") and not (root / "transcript.json").is_file():
        kit = TRANSCRIBE_KIT_FILES
        required.extend(("audio.m4a", "audio.wav", "补转录.bat", "怎么补转录.txt", *kit))
    included = {p.relative_to(root).as_posix() for p in files}
    missing = [name for name in required if name not in included or
               (name not in ('events.jsonl', 'evidence_index.jsonl') and (root / name).stat().st_size == 0)]
    if missing:
        raise FileNotFoundError("完整材料缺少关键文件：" + "、".join(missing))
    for field in ("audio_export_error", "transcribe_kit_error"):
        if meta.get(field):
            raise RuntimeError(f"{field}: {meta[field]}")
    if deep:
        audit = json.loads((root/'capture_audit.json').read_text(encoding='utf-8'))
        summary = audit.get('summary') if isinstance(audit, dict) else None
        if not isinstance(summary, dict) or not summary.get('status'):
            raise ValueError('capture_audit.json 缺少真实 summary/status')
        if 'capture_quality' in meta and meta['capture_quality'] != summary:
            raise ValueError('manifest capture_quality 与 capture_audit.json summary 不一致')
        meta['capture_quality'] = summary
        _validate_references(root, included)


def _validate_references(root, included):
    """CRC is not evidence integrity: verify original bytes and dependency closure."""
    from capture_archive import read_archived_bytes
    verified = set()
    def visit(value, depth=0):
        if depth > 32:
            raise ValueError('archive ref dependency depth exceeded')
        for field, ref in iter_refs(value):
            name = ref.get('path')
            if not isinstance(name, str) or name not in included:
                raise FileNotFoundError(f'archive ref missing from ZIP members: {name}')
            identity = (field, *(ref.get(k) for k in ('path','sha256','byte_length','encoding','compression','status','truncated')))
            if identity in verified:
                continue
            try:
                raw = read_archived_bytes(root, ref)
            except Exception as exc:
                raise ValueError(f'archive ref {name}: {type(exc).__name__}: {exc}') from exc
            # Independently assert the public contract even for older readers.
            if len(raw) != ref.get('byte_length') or hashlib.sha256(raw).hexdigest() != ref.get('sha256'):
                raise ValueError(f'archive ref hash/length mismatch: {name}')
            verified.add(identity)
            if field == 'payload_ref':
                try:
                    payload = decode_payload(raw.decode(ref.get('encoding') or 'utf-8'), ref)
                except (ValueError, UnicodeError) as exc:
                    raise ValueError(f'payload_ref invalid JSON object: {name}: {exc}') from exc
                visit(payload, depth + 1)
    for event in EventStream(root/'events.jsonl'):
        visit(event)
    for entry in EventStream(root/'evidence_index.jsonl'):
        visit(entry)


def _sha256_stream(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(block)
    return digest.hexdigest()


def export_session(out_dir):
    """Return archive/archive_error/status and persist the same receipt in manifest.

    A failure never returns a usable archive path. An existing ZIP is never
    overwritten: repeat exports receive a unique session-derived sibling name.
    Failure to persist its diagnostic is also returned, not swallowed.
    """
    root = Path(out_dir).resolve()
    manifest = root / "manifest.json"
    meta = None
    temporary = None
    try:
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("manifest.json 必须是 JSON 对象")
        files = _members(root)
        _validate(root, meta, files)
        target = root.parent / (root.name + ".zip")
        if target.exists():
            target = root.parent / f"{root.name}_{uuid.uuid4().hex}.zip"
        receipt = {"archive": str(target), "archive_error": "", "archive_status": "complete"}
        if meta.get('capture_schema') == 'deep-v1' or 'capture_quality' in meta:
            receipt['capture_quality'] = meta.get('capture_quality') or {'status':'unverified'}
            receipt['archive_note'] = '材料已打包；采集完整性另见 capture_quality 和采集完整性.md'
        # The receipt is packaged with the exact media/events/material snapshot.
        # Until the verified atomic rename below, it is only a candidate; all
        # failures replace it with an explicit failed receipt before returning.
        meta.update(receipt)
        _write_manifest(manifest, meta)
        with tempfile.NamedTemporaryFile(prefix=f".{root.name}-", suffix=".zip.part",
                                         dir=root.parent, delete=False) as stream:
            temporary = Path(stream.name)
        expected = {f"{root.name}/{p.relative_to(root).as_posix()}" for p in files}
        before = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in files}
        hashes = {}
        for path in files:
            with path.open('rb') as stream:
                hashes[path] = _sha256_stream(stream)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=1, allowZip64=True) as archive:
            for path in files:
                arcname = f"{root.name}/{path.relative_to(root).as_posix()}"
                archive.write(path, arcname=arcname,
                              compress_type=(zipfile.ZIP_STORED if path.suffix.lower() in
                                             {".mp4", ".m4a", ".mp3", ".png", ".jpg", ".jpeg"}
                                             else zipfile.ZIP_DEFLATED))
        with zipfile.ZipFile(temporary, "r") as archive:
            if set(archive.namelist()) != expected or len(archive.infolist()) != len(expected):
                raise ValueError("ZIP 成员集合不完整或有重复")
            bad = archive.testzip()
            if bad is not None:
                raise zipfile.BadZipFile(f"ZIP CRC 校验失败：{bad}")
            for item in archive.infolist():
                original = root / Path(item.filename).relative_to(root.name)
                if item.file_size != before[original][0]:
                    raise ValueError(f"ZIP 文件长度不匹配：{item.filename}")
                with archive.open(item) as stream:
                    if _sha256_stream(stream) != hashes[original]:
                        raise ValueError(f'ZIP SHA-256 校验失败：{item.filename}')
        after_files = _members(root)
        if set(after_files) != set(files) or any(
                (p.stat().st_size, p.stat().st_mtime_ns) != stamp for p, stamp in before.items()):
            raise RuntimeError("打包过程中会话文件发生变化，未发布 ZIP")
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
        return receipt
    except Exception as exc:  # Keep source materials and give the GUI an explicit failure.
        error = f"完整会话 ZIP 生成失败：{type(exc).__name__}: {exc}"
        receipt = {"archive": None, "archive_error": error, "archive_status": "failed"}
        if meta is None and root.is_dir() and not manifest.exists():
            # A missing manifest cannot be archived, but the surviving session
            # still gets an explicit diagnostic rather than a silent empty ZIP.
            meta = {"session_id": root.name}
        if isinstance(meta, dict):
            meta.update(receipt)
            try:
                _write_manifest(manifest, meta)
            except Exception as manifest_exc:
                receipt["archive_error"] += f"；manifest 错误状态写入失败：{type(manifest_exc).__name__}: {manifest_exc}"
        return receipt
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Never delete originals to recover from a staging-file cleanup failure.
