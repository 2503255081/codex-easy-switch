"""Local Responses uploads: bound memory even with very large inline screenshots."""
from __future__ import annotations

import codecs
import gzip
import json
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import atomic_write
from .profiles import Profile, data_dir

MIB = 1024 * 1024
MAX_BODY = 128 * MIB
CHUNK = 256 * 1024


def _preference(profile: Profile) -> Path:
    # Keep older launchers able to open profiles.json. Scope opt-in to one URL.
    import hashlib
    digest = hashlib.sha256((profile.id + "\0" + profile.base_url).encode()).hexdigest()
    return data_dir() / "gzip-uploads" / (digest + ".enabled")


def compression_enabled(profile: Profile) -> bool:
    return _preference(profile).is_file()


def set_compression(profile: Profile, enabled: bool) -> None:
    path = _preference(profile)
    if enabled:
        atomic_write(path, b"1\n")
    else:
        path.unlink(missing_ok=True)


# Tokenize UTF-8 JSON in blocks. Long string contents never become Python objects.
_SPECIAL = re.compile(rb'["\\\x00-\x1f]')
_SPACE = re.compile(rb'[ \t\r\n]+')
_ATOM = re.compile(rb'[a-zA-Z0-9.+-]+')
_LITERAL = re.compile(rb'true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_ESCAPE = re.compile(rb'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _tokens(blocks):
    decoder = codecs.getincrementaldecoder("utf-8")()
    carry = b""
    string = None
    for block in blocks:
        decoder.decode(block)
        data = carry + block
        carry = b""
        i = 0
        while i < len(data):
            if string is not None:
                match = _SPECIAL.search(data, i)
                end = match.start() if match else len(data)
                if len(string) <= 1024:
                    string.extend(data[i:min(end, i + 1025)])
                if not match:
                    break
                i = end
                if data[i] == 34:
                    value = json.loads(b'"' + string + b'"') if len(string) <= 1024 else None
                    string = None
                    yield '"', value
                    i += 1
                    continue
                if data[i] != 92:
                    raise ValueError("control character")
                escape = _ESCAPE.match(data, i)
                if not escape:
                    if len(data) - i < 6:
                        carry = data[i:]
                        break
                    raise ValueError("invalid escape")
                if len(string) <= 1024:
                    string.extend(escape.group())
                i = escape.end()
                continue
            char = data[i]
            if char == 34:
                string = bytearray()
                i += 1
            elif char in b'{}[]:,':
                yield chr(char), None
                i += 1
            elif char in b' \t\r\n':
                i = _SPACE.match(data, i).end()
            else:
                atom = _ATOM.match(data, i)
                if not atom or atom.end() - i > 4096:
                    raise ValueError("invalid literal")
                if atom.end() == len(data):
                    carry = data[i:]
                    break
                if not _LITERAL.fullmatch(atom.group()):
                    raise ValueError("invalid literal")
                yield 'literal', None
                i = atom.end()
    decoder.decode(b"", final=True)
    if carry or string is not None:
        raise ValueError("incomplete JSON")


def _metadata(blocks):
    """Check the entire object, retaining only top-level model and service_tier."""
    tokens = _tokens(blocks)
    result = {}

    def container(opener, depth):
        if depth > 256:
            raise ValueError("too deeply nested")
        close = '}' if opener == '{' else ']'
        token, value = next(tokens)
        if token == close:
            return
        while True:
            key = None
            if opener == '{':
                if token != '"' or next(tokens)[0] != ':':
                    raise ValueError("invalid key")
                key = value
                token, value = next(tokens)
            if depth == 1 and key in ("model", "service_tier"):
                result[key] = value
            if token in ('{', '['):
                container(token, depth + 1)
            elif token not in ('"', 'literal'):
                raise ValueError("invalid value")
            sep = next(tokens)[0]
            if sep == close:
                return
            if sep != ',':
                raise ValueError("missing separator")
            token, value = next(tokens)

    try:
        if next(tokens)[0] != '{':
            raise ValueError("object required")
        container('{', 1)
        if next(tokens, None) is not None:
            raise ValueError("trailing data")
    except StopIteration:
        raise ValueError("incomplete JSON") from None
    return result


def _blocks(source, length):
    while length:
        block = source.read(min(length, CHUNK))
        if not block:
            raise ValueError("short request")
        length -= len(block)
        yield block


@contextmanager
def prepare_upload(source, length: int, compress: bool):
    """Validate before forwarding. Close/delete temporary data on every exit."""
    if not 0 < length <= MAX_BODY:
        raise ValueError("invalid length")
    if length < MIB:
        raw = source.read(length)
        if len(raw) != length:
            raise ValueError("short request")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("object required")
        meta = {k: v for k in ("model", "service_tier") if isinstance(v := obj.get(k), str)}
        del obj
        yield raw, length, False, meta
        return

    with tempfile.TemporaryFile() as body:
        def copy_to(output):
            for block in _blocks(source, length):
                output.write(block)
                yield block

        if compress:
            with gzip.GzipFile(fileobj=body, mode="wb", compresslevel=3, mtime=0) as output:
                meta = _metadata(copy_to(output))
        else:
            meta = _metadata(copy_to(body))
        size = body.tell()
        body.seek(0)
        # Respect the upstream decompression ratio guard. Decide before POST,
        # never retry a possibly billed inference.
        if compress and (size >= length or length > 190 * size):
            with gzip.GzipFile(fileobj=body, mode="rb") as decoded:
                yield _blocks(decoded, length), length, False, meta
        else:
            yield _blocks(body, size), size, compress, meta
