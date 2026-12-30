"""Resolve only an explicit owner declaration, before any ticket reaches ACP."""

import os
import pwd
import re
import socket
import stat
from dataclasses import dataclass
from pathlib import Path

import yaml

CAPABILITY = "compose-derived"
DECLARATION = "- Compose-derived reserved services"
RESERVED = DECLARATION + " (v1): "
OWNED = "- Owned services eligible for ticket-requested deployment: "
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]*")
MAX_COMPOSE_BYTES = 1024 * 1024


class ScopeError(ValueError):
    """Never expose file contents, host details or parser diagnostics."""


def field(text: str, prefix: str) -> str:
    matches = [line.removeprefix(prefix) for line in text.splitlines() if line.startswith(prefix)]
    if len(matches) != 1:
        raise ScopeError
    return matches[0]


def service_name(name: str) -> bool:
    return bool(SERVICE.fullmatch(name)) and name.upper() != "NONE"


def check_identity(text: str) -> None:
    if (
        field(text, "- Host: ") != socket.gethostname()
        or field(text, "- Execution OS user: ") != pwd.getpwuid(os.geteuid()).pw_name
    ):
        raise ScopeError


def project_file(declaration: str) -> tuple[Path, str]:
    """Validate the declaration without reading a host file."""
    file, _, project = declaration.partition(" ")
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", file) or not PROJECT.fullmatch(project):
        raise ScopeError
    path = Path(file)
    if str(path) != file or path.anchor != "/" or ".." in path.parts:
        raise ScopeError
    return path, project


def verify_fixed(text: str, values: dict[str, str]) -> None:
    """Require affirmative owner evidence without ever consulting a Compose file."""
    check_identity(text)
    if (
        DECLARATION in text
        or "HOST_RESERVED_SERVICES" in values
        or text.count("## Installed host scope") != 1
        or text.count("Owner restrictions (remain binding):") != 1
    ):
        raise ScopeError
    scope = text.partition("## Installed host scope\n\n")[2].partition("\n\n")[0]
    for label, key in (
        ("- Host: ", "HOSTNAME"),
        ("- Execution OS user: ", "OS_USER"),
        ("- Compose file and project: ", "COMPOSE_PROJECT"),
        (OWNED, "OWNED_SERVICES"),
    ):
        value = values[key]
        if (
            not value.strip()
            or value.strip().upper() == "NONE"
            or text.count(label) != 1
            or field(text, label) != value
            or field(scope, label) != value
        ):
            raise ScopeError
    project = values["COMPOSE_PROJECT"]
    if not PROJECT.fullmatch(project):
        _, project = project_file(project)
        if project.upper() == "NONE":
            raise ScopeError
    names = [name.strip(" ") for name in values["OWNED_SERVICES"].split(",")]
    if not all(map(service_name, names)) or len(names) != len(set(names)):
        raise ScopeError


@dataclass(frozen=True)
class ComposeScope:
    file: Path
    project: str
    reserved: frozenset[str]

    @classmethod
    def parse(cls, text: str) -> "ComposeScope | None":
        if DECLARATION not in text:
            return None
        check_identity(text)
        declaration = field(text, "- Compose file and project: ")
        path, project = project_file(declaration)
        if (
            text.count(DECLARATION) != 1
            or text.count(OWNED) != 1
            or field(text, OWNED) != "NONE"
            or "{{" in text
            or "}}" in text
        ):
            raise ScopeError
        value = field(text, RESERVED)
        reserved = [] if value == "[]" else value.split(",")
        if not all(map(service_name, reserved)) or len(reserved) != len(set(reserved)):
            raise ScopeError
        return cls(path, project, frozenset(reserved))

    def services(self) -> list[str]:
        document = yaml.compose(read_owned(self.file), Loader=yaml.SafeLoader)
        root = mapping(document)
        if "include" in root or "services" not in root:
            raise ScopeError
        if "name" in root and scalar(root["name"]) != self.project:
            raise ScopeError
        services = mapping(root["services"])
        if not services:
            raise ScopeError
        # Do not follow recursive or shared service definitions. Aliases can
        # otherwise cause repeated traversal of a large mapping for every key.
        seen = {document, root["services"]}
        for name, node in services.items():
            if node in seen:
                raise ScopeError
            seen.add(node)
            definition = mapping(node)
            if not service_name(name) or not definition or "extends" in definition:
                raise ScopeError
        return sorted(services.keys() - self.reserved)


def read_owned(path: Path, *, private: bool = False) -> bytes:
    """Walk without following links. Reject replaceable paths and special files."""
    directory = os.open("/", os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            if info.st_uid not in (0, os.geteuid()) or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise ScopeError
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in (0, os.geteuid())
                or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))
                or info.st_mode & 0o022
                or info.st_nlink != 1
            ):
                raise ScopeError
            data = source.read(MAX_COMPOSE_BYTES + 1)
            after = os.fstat(source.fileno())
            if (
                not data
                or len(data) > MAX_COMPOSE_BYTES
                or len(data) != info.st_size
                or after.st_ctime_ns != info.st_ctime_ns
            ):
                raise ScopeError
            return data
    finally:
        os.close(directory)


def scalar(node: yaml.Node) -> str:
    if not isinstance(node, yaml.ScalarNode) or node.tag != "tag:yaml.org,2002:str":
        raise ScopeError
    return node.value


def mapping(node: yaml.Node | None) -> dict[str, yaml.Node]:
    # Inspect nodes before construction so duplicate keys cannot silently win.
    if not isinstance(node, yaml.MappingNode) or node.tag != "tag:yaml.org,2002:map":
        raise ScopeError
    result = {}
    for key, value in node.value:
        name = scalar(key)
        if name in result:
            raise ScopeError
        result[name] = value
    return result


def session_policy(text: str) -> str:
    try:
        scope = ComposeScope.parse(text)
        if scope is None:
            return text
        names = ", ".join(scope.services()) or "NONE"
        return text.replace(OWNED + "NONE", OWNED + names, 1)
    except (OSError, KeyError, ValueError, RecursionError, yaml.YAMLError):
        raise ScopeError("compose_scope_unavailable") from None
