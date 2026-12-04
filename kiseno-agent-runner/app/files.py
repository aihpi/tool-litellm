"""Files an agent creates with the built-in tool create_file (agent.yaml `create_files: true`).

They never leave the runner while the agent works: the runner keeps them for the one request and returns them as
A2A file parts next to the answer, and the caller (the Slack bot) uploads them. Only text formats are allowed, so a
file is always something the model wrote itself.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

CREATE_FILE = "create_file"
FILE_TYPES = {".csv": "text/csv", ".md": "text/markdown", ".txt": "text/plain"}
MAX_FILES = 5
MAX_FILE_BYTES = 1_000_000
_UNSAFE = re.compile(r"[^\w.\- ]")


class FileRejected(ValueError):
    pass


@dataclass(frozen=True)
class OutputFile:
    name: str
    media_type: str
    data: bytes


def create_file_spec() -> dict[str, Any]:
    endings = ", ".join(FILE_TYPES)
    return {
        "type": "function",
        "function": {
            "name": CREATE_FILE,
            "description": "Attach a file to your answer that the person can download: a table as .csv, a protocol or "
            "longer text as .md, plain text as .txt. Write the complete content. Calling it again with the same name "
            "replaces that file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": f"File name ending in {endings}, for example teilnehmer.csv"},
                    "content": {
                        "type": "string",
                        "description": "The complete content. CSV: a header row, comma-separated, quoted where a value "
                        "contains a comma or a line break.",
                    },
                },
                "required": ["name", "content"],
            },
        },
    }


def clean_name(raw: str) -> str:
    """The last path segment, with anything but letters, digits, dot, dash, underscore and space replaced."""
    name = PurePosixPath(raw.replace("\\", "/")).name
    return _UNSAFE.sub("_", name).strip(" .")[:100]


def make_file(arguments: Mapping[str, Any], existing: Sequence[OutputFile]) -> OutputFile:
    """The file the model asked for; FileRejected says what to fix."""
    raw_name, content = arguments.get("name"), arguments.get("content")
    if not isinstance(raw_name, str) or not isinstance(content, str):
        raise FileRejected("name and content must both be text")
    name = clean_name(raw_name)
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in FILE_TYPES or not PurePosixPath(name).stem:
        raise FileRejected(f"the name must end in {', '.join(FILE_TYPES)}, for example liste.csv")
    if not content.strip():
        raise FileRejected("the content is empty")
    replaces = any(f.name == name for f in existing)
    if not replaces and len(existing) >= MAX_FILES:
        raise FileRejected(f"an answer can carry at most {MAX_FILES} files")
    # Excel only reads a CSV as UTF-8 (umlauts) when it starts with a byte order mark.
    data = (("﻿" if suffix == ".csv" else "") + content).encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise FileRejected(f"the file is larger than {MAX_FILE_BYTES // 1_000_000} MB; shorten it")
    return OutputFile(name=name, media_type=FILE_TYPES[suffix], data=data)


def add_file(files: list[OutputFile], new: OutputFile) -> None:
    """Add the file, replacing one with the same name."""
    files[:] = [f for f in files if f.name != new.name] + [new]


def describe(file: OutputFile) -> str:
    lines = len(file.data.decode("utf-8-sig").splitlines())
    size = max(1, round(len(file.data) / 1000))
    return (
        f"Created {file.name} ({lines} lines, {size} KB). It is attached to your answer; "
        "mention it in one sentence instead of repeating its content."
    )
