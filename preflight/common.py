"""Shared building blocks: notes (analysis caveats) and dataclass <-> JSON helpers."""

from __future__ import annotations

import dataclasses
import errno
import os
import enum
import types
import typing
from dataclasses import dataclass, field
from typing import Any


# Referential action codes, shared by pg_constraint.confdeltype/confupdtype and the
# parser's Constraint.fk_del_action/fk_upd_action (src/include/nodes/parsenodes.h).
FK_ACTIONS = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}


class Severity(str, enum.Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class Note:
    """A caveat or observation attached to an analysis result.

    ``code`` is a stable machine-readable identifier (English, for IDE/CI consumers),
    ``message`` is the user-facing explanation (Turkish).

    Every analyzer must emit a note whenever it could not fully analyze something,
    instead of silently reporting "safe".
    """

    code: str
    message: str
    severity: Severity = Severity.INFO


class InputError(ValueError):
    """Bad input from the user (file, snapshot, option); the CLI exits with code 2.

    Other ValueErrors are bugs and are not turned into an input error."""


def write_private(path: Any, text: str) -> None:
    """Write ``text`` (UTF-8) to a file only its owner can read (0600 on POSIX).

    The file is created with that mode, so it is never readable by others, not even for a moment;
    an existing file is narrowed to it before anything is written. Windows ignores the mode bits
    (the file inherits the directory's ACL).

    A symbolic link at ``path`` is refused (O_NOFOLLOW where the OS has it): a link left in a
    checkout could otherwise send production data to a file elsewhere."""
    from preflight.i18n import msg

    path = os.fspath(path)
    refused = InputError(msg(f"{path} bir sembolik bağlantı; üzerine yazılmadı.",
                             f"{path} is a symbolic link; it was not written to."))
    if os.path.islink(path):
        raise refused
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:   # replaced by a link between the check and the open
            raise refused from exc
        raise
    with os.fdopen(fd, "wb") as f:
        if hasattr(os, "fchmod"):
            os.fchmod(f.fileno(), 0o600)
        f.write(text.encode("utf-8"))


def to_jsonable(value: Any) -> Any:
    """Convert dataclasses / enums / tuples into plain JSON-serializable structures."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    return value


def from_dict(cls: type, data: Any) -> Any:
    """Rebuild a (possibly nested) dataclass instance from :func:`to_jsonable` output."""
    return _convert(cls, data)


def _convert(tp: Any, data: Any) -> Any:
    if data is None:
        return None
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _convert(non_none[0], data)
        return data
    if origin in (list, tuple):
        inner = args[0] if args else Any
        items = [_convert(inner, v) for v in data]
        return tuple(items) if origin is tuple else items
    if origin is dict:
        val_t = args[1] if len(args) == 2 else Any
        return {k: _convert(val_t, v) for k, v in data.items()}
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return tp(data)
    if dataclasses.is_dataclass(tp):
        hints = typing.get_type_hints(tp)
        kwargs = {
            f.name: _convert(hints[f.name], data[f.name])
            for f in dataclasses.fields(tp)
            if f.name in data
        }
        return tp(**kwargs)
    return data


__all__ = ["Note", "Severity", "to_jsonable", "from_dict", "field", "dataclass"]
