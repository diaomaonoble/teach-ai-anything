# -*- coding: utf-8 -*-
"""Replayable disk evidence and lazy, checked archive consumers.

No event/body cache: one iteration opens one file and holds one JSONL record.
Raw DOM evidence remains on disk; callers may retain only selected summaries.
"""
from __future__ import annotations
import json
from pathlib import Path


class EventStream:
    def __init__(self, path):
        self.path = Path(path)

    def __iter__(self):
        with self.path.open('r', encoding='utf-8-sig') as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise ValueError(f'{self.path.name}:{line_number}: invalid event JSON') from exc
                if not isinstance(event, dict):
                    raise ValueError(f'{self.path.name}:{line_number}: event must be an object')
                yield event

    def __len__(self):
        return sum(1 for _ in self)


def _checked_ref(ref, name):
    if not isinstance(ref, dict) or not isinstance(ref.get('path'), str) or not ref['path']:
        raise ValueError(f'malformed archive ref: {name}')
    return ref


def iter_refs(value):
    """Yield every actual archive reference, including nested batch/DOM refs."""
    if isinstance(value, dict):
        for name, item in value.items():
            if name.endswith('_ref'):
                yield name, _checked_ref(item, name)
            else:
                yield from iter_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_refs(item)


def archived_text(root, ref):
    _checked_ref(ref, 'archive_ref')
    if root is None:
        raise ValueError('archive ref requires explicit session root; preview is not original evidence')
    from capture_archive import read_archived_text
    try:
        return read_archived_text(root, ref)
    except Exception as exc:
        raise ValueError(f"archive ref {ref.get('path')!r}: {type(exc).__name__}: {exc}") from exc


def decode_payload(text, ref):
    """Shared consumer/export contract: payload originals must be JSON objects."""
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError(f"payload_ref {ref.get('path')!r} must decode to a JSON object")
    return payload


def event_payload(event, root=None):
    """Hydrate one event only. Retain original identity header over its payload."""
    if 'payload_ref' not in event:
        return event
    ref = _checked_ref(event['payload_ref'], 'payload_ref')
    payload = decode_payload(archived_text(root, ref), ref)
    return {**payload, **event}


def event_text(event, field, root=None):
    if field + '_ref' in event:
        ref = _checked_ref(event[field + '_ref'], field + '_ref')
        if ref.get('encoding') == 'binary':
            if root is None:
                raise ValueError('binary archive ref requires explicit session root')
            from capture_archive import read_archived_bytes
            try:
                read_archived_bytes(root, ref)
            except Exception as exc:
                raise ValueError(f"archive ref {ref.get('path')!r}: {type(exc).__name__}: {exc}") from exc
            return None  # Verified binary original is not a JSON field sample.
        return archived_text(root, ref)
    if event.get(field + '_preview') or (field == 'body' and event.get('truncated')):
        return None  # Legacy truncation/preview is not a complete JSON body.
    return event.get(field)
