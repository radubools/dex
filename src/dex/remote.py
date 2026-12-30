"""The remote bridge: tasks submitted from the dex-remote web page, run here.

Nothing in the cloud runs code. The page (remote/web) is static files in a
bucket; it signs people in with Google through Firebase Auth and, for someone
granted a project, publishes the request straight to the Pub/Sub topic with
their Google token, the project as an attribute and their Firebase ID token in
the message. Attachments are uploaded to the files bucket as soon as they are
picked, each under its SHA-256 (its attachment id), and a request names them by
id; this end uses a copy the project already has, by content, and downloads
only what it lacks. Firestore is read-only to people: only this module writes
it.

This module is the other end, inside the dex server. For each project whose
Settings switch is on (`remote:<slug>`), it pulls that project's subscription,
checks the sender's ID token and then dex's own users and grants (the source
of truth: they decide who may publish, through the topic's IAM policy, and who
sees what, through `access/<email>`), queues an ordinary local task, records
the request as accepted or rejected, and acks. While the task runs, and after, it
mirrors the task to Firestore as one-liners -- "Reading foo.py", "Running
the tests", the closing summary -- never the agent's prose, thinking or code,
and uploads its package's files to the bucket, marking each one available once
it is there. The page polls Firestore every 15 seconds; nothing streams.

Every root task of a served project is mirrored, not only those submitted from
the page (`sweep_tasks`): tasks created in local dex, by ideation, by a power
task or by another machine all reach the page the same way, each through the
same thin one-liners. The project's page views that are not one task's are
mirrored beside them (`mirror_views`): the task graph in per-day slices, its
lineage, the library's package list, the ideas and their small documents, the
guide and the skills' docs, and the costs -- each written only when it changes.
An idea's approve or reject comes back the way the page's other actions do, as
a queued message (`todo` in `accept`), and the outcome is written to the task's
document so the page sees the badge move or the refusal.

Configuration is one file, `~/.config/dex/remote.json` (or `DEX_REMOTE_CONFIG`),
written by `remote/terraform` (see remote/README.md):

    {"gcpProject": "dex-remote", "bucket": "dex-remote-files",
     "topic": "dex-tasks", "credentials": "~/.config/dex/remote-sa.json"}

No file, no bridge: the Settings switch says so and does nothing.

Google APIs are called over REST with httpx; the service-account token is
signed here with `cryptography`, so no Google client library is needed.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .db import Database
from . import kg
from .models import EFFORT_CHOICES, model_choices
from .steps import step_title
from .store import SettingsStore, ThreadStore

log = logging.getLogger("dex.remote")

#: How often the bridge pulls, mirrors and uploads. The page polls on the same
#: cadence, so anything faster would only be seen 15 seconds later anyway.
TICK_S = 15.0
#: How often who-may-see-what is pushed to Firestore.
ACCESS_SYNC_S = 120.0
#: How often the admin state (skills, settings, users, projects) is re-read
#: and, when changed, re-mirrored under `admin/`.
ADMIN_SYNC_S = 120.0
#: How often each served project's `machines.<name>.seen` is refreshed.
SEEN_S = 60.0


#: Files the bridge will not upload: too big, or too many for one package.
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_FILES = 1000
#: Directories that are never part of what a package hands back.
SKIP_DIRS = {"__pycache__", "node_modules", ".venv", ".git", ".cues"}
#: A file modified this recently may still be being written.
SETTLE_S = 2.0

#: Events per task written per tick, so one chatty run cannot stall the rest.
EVENTS_PER_TICK = 200
#: The one event type whose text is a paragraph: the closing summary.
SUMMARY_CHARS = 6000
LINE_CHARS = 200

#: The project views that are not one task's: how often the disk-walking ones
#: (`mirror_packages`, `mirror_ideas`) run, and how many idea files upload per
#: pass, so a first backfill spreads out instead of stalling a tick.
VIEW_EVERY_S = 60.0
MAX_IDEA_UPLOADS = 40
#: How many of the backfilled rows one batch mirrors before the queue is read
#: again: a request submitted during a long backfill is taken within a batch,
#: not when the pass ends.
BACKFILL_BATCH = 10
#: Ideas per chunk of the mirrored list: a project's ideas with their uploaded
#: documents can outgrow a Firestore document's megabyte (chinese sits at
#: 1.1 MiB), and the write is refused whole -- so the entries are chunked the
#: way the usage rows are.
IDEA_ENTRIES_PER_DOC = 200
#: The ideas digest's format marker: bumped when the mirrored shape changes,
#: so every project's next pass rewrites it -- a digest that only covered the
#: content would keep a project on the old shape forever (chinese sat on the
#: unchunked document while the page read chunks and saw nothing).
IDEAS_FORMAT = "chunks-2"
#: A day of the task graph, in seconds (UTC days), and the cost documents'
#: chunk sizes: Firestore caps a document at a megabyte, and usage rows are
#: many where projects are old.
DAY_S = 86400.0
COST_ROWS_PER_DOC = 700
COST_TASKS_PER_DOC = 400

TERMINAL = {"succeeded", "failed", "cancelled", "archived"}

DEFAULT_CONFIG = Path("~/.config/dex/remote.json")


def setting_key(project: str) -> str:
    """The Settings switch for one project, e.g. `remote:ml`."""
    return f"remote:{project}"


def machine_id() -> str:
    """This machine's name as a Firestore map key: letters, digits, `_`."""
    host = socket.gethostname().split(".")[0] or "dex"
    return re.sub(r"[^A-Za-z0-9_]", "_", host).lower()


def subscription_for(project: str) -> str:
    """One subscription per project, shared by every machine that serves it:
    Pub/Sub hands each request to one of them."""
    return f"dex-tasks-{re.sub(r'[^A-Za-z0-9_.~+%-]', '-', project)}"


# ------------------------------------------------------------------ summaries


def _line(text: Any, limit: int = LINE_CHARS) -> str:
    first = " ".join(str(text or "").split())
    return first if len(first) <= limit else first[: limit - 1] + "…"


def _name(data: dict[str, Any]) -> str:
    path = data.get("file_path") or data.get("path") or data.get("notebook_path") or ""
    return Path(str(path)).name if path else ""


_STATES = {
    "queued": "Queued",
    "running": "Running",
    "awaiting_input": "Waiting for the operator",
    "paused": "Paused; it will continue",
    "blocked": "Waiting on other tasks",
    "succeeded": "Succeeded",
    "failed": "Failed",
    "cancelled": "Cancelled",
    "archived": "Archived",
    "todo": "Waiting for dex to be idle",
}


def summarize(type_: str, data: dict[str, Any], last_state: str | None = None, *,
              project: str | None = None, output_dir: str | None = None) -> tuple[str, str] | None:
    """(kind, text) for one local event, or None if the page does not get it.

    What goes out is deliberately thin: state changes, one line per tool
    step, errors, and the closing summary. Prose, thinking, diffs, inputs and
    outputs stay here. The tool line is dex's own translation of the step
    (`steps.step_title`, what local dex shows in its Activity): a verb and the
    paths it names, cut to what tells them apart -- never a file's content,
    and the command line itself only when nothing else can be said about it.
    """
    if type_ == "task_state":
        state = str(data.get("state") or "")
        if not state or state == last_state:
            return None
        return "state", _STATES.get(state, state.replace("_", " ").capitalize())
    if type_ == "tool":
        tool_input = dict(data.get("input") or {})
        name = str(data.get("name") or "")
        # Some runners leave the input out of the event; dex's own title for a
        # file step ("Write solutions.py") still names the file.
        title = str(data.get("title") or "")
        if name in ("Read", "Write", "Edit", "MultiEdit") and not _name(tool_input) and " " in title:
            tool_input["file_path"] = title.split(" ", 1)[1]
        return "step", step_title(name, tool_input, title, output_dir=output_dir, project=project)
    if type_ == "result":
        summary = str(data.get("summary") or "").strip()
        if not summary:
            return None
        if len(summary) > SUMMARY_CHARS:
            summary = summary[: SUMMARY_CHARS - 1] + "…"
        return "summary", summary
    if type_ == "error":
        return "error", _line(data.get("message") or data.get("error") or "error")
    if type_ == "question":
        return "question", _line(f"Asked: {data.get('question') or ''}", 300)
    if type_ == "question_answered":
        how = "dex answered" if data.get("auto") else "Answered"
        return "answer", _line(f"{how}: {data.get('answer') or ''}", 300)
    if type_ == "approval" and not data.get("auto"):
        return "wait", "Waiting for the operator to approve a step"
    return None


MIRRORED_TYPES = ["task_state", "tool", "result", "error", "question", "question_answered", "approval"]
#: A game chat's conversation is what its agent says, so a `chat` root (and its
#: subtasks) also mirrors the agent's messages, as `say` lines.
CHAT_TYPES = [*MIRRORED_TYPES, "text"]
#: The longest `say` line.
SAY_CHARS = 4000


def said_to_player(data: dict[str, Any]) -> tuple[str, str] | None:
    """A chat agent's message as a `say` line, without the hidden context block."""
    text = str(data.get("text") or "")
    text = re.sub(r"<dex-context>.*?(</dex-context>|$)", "", text, flags=re.S).strip()
    if not text:
        return None
    return "say", text if len(text) <= SAY_CHARS else text[: SAY_CHARS - 1] + "…"


# ---------------------------------------------------------------- credentials


class NotHere(Exception):
    """A message about a task this machine did not accept. Machines serving
    one project share its subscription, so it is handed back to Pub/Sub at
    once (nacked) for the machine that has the task."""


@dataclass
class RemoteConfig:
    gcp_project: str
    bucket: str
    topic: str
    credentials: dict[str, Any]
    database: str = "(default)"

    @classmethod
    def load(cls, path: Path | None = None) -> RemoteConfig | None:
        path = (path or Path(os.environ.get("DEX_REMOTE_CONFIG") or DEFAULT_CONFIG)).expanduser()
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        creds_path = Path(str(raw.get("credentials") or "~/.config/dex/remote-sa.json")).expanduser()
        if not creds_path.is_absolute():
            creds_path = path.parent / creds_path
        credentials = json.loads(creds_path.read_text(encoding="utf-8"))
        return cls(
            gcp_project=raw.get("gcpProject") or credentials.get("project_id") or "",
            bucket=raw["bucket"],
            topic=raw.get("topic") or "dex-tasks",
            credentials=credentials,
            database=raw.get("database") or "(default)",
        )


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Credentials:
    """An access token for the cloud-platform scope, from a service-account key
    or an `authorized_user` file (`gcloud auth application-default login`)."""

    SCOPE = "https://www.googleapis.com/auth/cloud-platform"

    def __init__(self, info: dict[str, Any], http: httpx.AsyncClient) -> None:
        self.info = info
        self.http = http
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    def _assertion(self) -> str:
        from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import padding  # noqa: PLC0415

        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT", "kid": self.info.get("private_key_id", "")}
        claims = {
            "iss": self.info["client_email"], "scope": self.SCOPE,
            "aud": self.info.get("token_uri") or "https://oauth2.googleapis.com/token",
            "iat": now, "exp": now + 3600,
        }
        signing = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
        key = serialization.load_pem_private_key(self.info["private_key"].encode(), password=None)
        signature = key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr,call-arg]
        return f"{signing}.{_b64url(signature)}"

    async def token(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._expires - 120:
                return self._token
            if self.info.get("type") == "service_account":
                form = {
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": self._assertion(),
                }
                url = self.info.get("token_uri") or "https://oauth2.googleapis.com/token"
            else:
                form = {
                    "grant_type": "refresh_token",
                    "client_id": self.info["client_id"],
                    "client_secret": self.info["client_secret"],
                    "refresh_token": self.info["refresh_token"],
                }
                url = "https://oauth2.googleapis.com/token"
            reply = await self.http.post(url, data=form)
            reply.raise_for_status()
            body = reply.json()
            self._token = body["access_token"]
            self._expires = time.time() + float(body.get("expires_in") or 3600)
            return self._token


def _rfc3339(value: Any) -> float | None:
    """Seconds since the epoch for a Pub/Sub or Firestore timestamp."""
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    # Python reads at most microseconds; Google sends up to nanoseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


class TokenVerifier:
    """Checks a Firebase Auth ID token: Google's signature, this project as its
    audience and issuer, a verified email, and validity at a given moment."""

    CERTS = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
    #: Clock skew allowed either side of the token's validity window.
    LEEWAY_S = 300

    def __init__(self, project: str, http: httpx.AsyncClient) -> None:
        self.project = project
        self.http = http
        self._certs: dict[str, Any] = {}
        self._fetched = 0.0

    async def _key(self, kid: str) -> Any:
        if kid not in self._certs or time.time() - self._fetched > 3600:
            from cryptography import x509  # noqa: PLC0415

            reply = await self.http.get(self.CERTS)
            reply.raise_for_status()
            # Keep keys seen before: a request can wait in the queue past a
            # rotation, and a key Google signed with is still Google's.
            for key_id, pem in reply.json().items():
                self._certs[key_id] = x509.load_pem_x509_certificate(pem.encode()).public_key()
            self._fetched = time.time()
        if kid not in self._certs:
            raise ValueError("signed with a key Google no longer publishes")
        return self._certs[kid]

    async def verify(self, token: str, at: float) -> dict[str, Any]:
        from cryptography.exceptions import InvalidSignature  # noqa: PLC0415
        from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import padding  # noqa: PLC0415

        def part(raw: str) -> bytes:
            return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))

        try:
            head_raw, body_raw, sig_raw = token.split(".")
            header = json.loads(part(head_raw))
            claims = json.loads(part(body_raw))
            signature = part(sig_raw)
        except ValueError as exc:
            raise ValueError("no sign-in token") from exc
        if header.get("alg") != "RS256":
            raise ValueError("unexpected token algorithm")
        key = await self._key(str(header.get("kid") or ""))
        try:
            key.verify(signature, f"{head_raw}.{body_raw}".encode(), padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise ValueError("bad token signature") from exc
        if claims.get("aud") != self.project or claims.get("iss") != f"https://securetoken.google.com/{self.project}":
            raise ValueError("token is for another project")
        if not claims.get("email") or claims.get("email_verified") is not True:
            raise ValueError("token has no verified email")
        if not (float(claims.get("iat", 0)) - self.LEEWAY_S <= at <= float(claims.get("exp", 0)) + self.LEEWAY_S):
            raise ValueError("token had expired when the request was sent")
        return claims


# ------------------------------------------------------------------ Firestore


def to_value(value: Any) -> dict[str, Any]:
    """A Python value as a Firestore REST `Value`."""
    if value is None:
        return {"nullValue": None}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, datetime):
        return {"timestampValue": value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    if isinstance(value, dict):
        return {"mapValue": {"fields": {str(k): to_value(v) for k, v in value.items()}}}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [to_value(v) for v in value]}}
    return {"stringValue": str(value)}


def from_value(value: dict[str, Any]) -> Any:
    """A Firestore REST `Value` as plain Python (timestamps stay strings)."""
    (kind, inner), = value.items() if value else (("nullValue", None),)
    match kind:
        case "nullValue":
            return None
        case "booleanValue":
            return bool(inner)
        case "integerValue":
            return int(inner)
        case "doubleValue":
            return float(inner)
        case "mapValue":
            return {k: from_value(v) for k, v in (inner.get("fields") or {}).items()}
        case "arrayValue":
            return [from_value(v) for v in inner.get("values") or []]
        case _:
            return inner


def field_path(*parts: str) -> str:
    """A Firestore field path, back-quoting any segment that is not a plain
    identifier (project slugs have dashes, machine names may have digits first)."""
    out = []
    for part in parts:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part):
            out.append(part)
        else:
            out.append("`" + part.replace("\\", "\\\\").replace("`", "\\`") + "`")
    return ".".join(out)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class Google:
    """The three Google APIs the bridge uses, over REST."""

    def __init__(self, config: RemoteConfig, http: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))
        self.creds = Credentials(config.credentials, self.http)
        self.root = f"projects/{config.gcp_project}/databases/{config.database}/documents"

    async def close(self) -> None:
        await self.http.aclose()

    async def _call(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {await self.creds.token()}", **kwargs.pop("headers", {})}
        return await self.http.request(method, url, headers=headers, **kwargs)

    # Firestore -----------------------------------------------------------

    def doc_name(self, path: str) -> str:
        return path if path.startswith("projects/") and "/documents/" in path else f"{self.root}/{path}"

    async def get_doc(self, path: str) -> dict[str, Any] | None:
        reply = await self._call("GET", f"https://firestore.googleapis.com/v1/{self.doc_name(path)}")
        if reply.status_code == 404:
            return None
        reply.raise_for_status()
        return {k: from_value(v) for k, v in (reply.json().get("fields") or {}).items()}

    async def delete_doc(self, path: str) -> None:
        """Drop a document; a missing one is already gone."""
        reply = await self._call("DELETE", f"https://firestore.googleapis.com/v1/{self.doc_name(path)}")
        if reply.is_error and reply.status_code != 404:
            raise RuntimeError(f"firestore delete: {reply.status_code} {reply.text[:300]}")

    def update(self, path: str, fields: dict[str, Any], mask: list[str] | None = None) -> dict[str, Any]:
        """One write for `commit`: set `fields`, or with `mask` only those paths
        (a masked path with no value is deleted)."""
        write: dict[str, Any] = {
            "update": {"name": self.doc_name(path), "fields": {k: to_value(v) for k, v in fields.items()}}
        }
        if mask is not None:
            write["updateMask"] = {"fieldPaths": mask}
        return write

    async def commit(self, writes: list[dict[str, Any]]) -> None:
        for start in range(0, len(writes), 400):
            reply = await self._call(
                "POST",
                f"https://firestore.googleapis.com/v1/projects/{self.config.gcp_project}"
                f"/databases/{self.config.database}/documents:commit",
                json={"writes": writes[start:start + 400]},
            )
            if reply.is_error:
                raise RuntimeError(f"firestore commit: {reply.status_code} {reply.text[:300]}")

    async def list_docs(self, collection: str) -> dict[str, dict[str, Any]]:
        """Every document in a top-level collection: id -> fields."""
        out: dict[str, dict[str, Any]] = {}
        token = ""
        while True:
            params = {"pageSize": 300, **({"pageToken": token} if token else {})}
            reply = await self._call("GET", f"https://firestore.googleapis.com/v1/{self.root}/{collection}", params=params)
            reply.raise_for_status()
            body = reply.json()
            for document in body.get("documents") or []:
                out[document["name"].rsplit("/", 1)[-1]] = {
                    k: from_value(v) for k, v in (document.get("fields") or {}).items()
                }
            token = body.get("nextPageToken") or ""
            if not token:
                return out

    # Pub/Sub IAM -----------------------------------------------------------

    async def topic_publishers(self, emails: set[str]) -> list[str]:
        """Make the topic's publishers exactly these people (plus any member
        that is not a person: a service account or group granted by hand).
        Returns the emails Google refused, e.g. ones with no Google account."""
        topic = f"https://pubsub.googleapis.com/v1/projects/{self.config.gcp_project}/topics/{self.config.topic}"
        reply = await self._call("GET", f"{topic}:getIamPolicy")
        reply.raise_for_status()
        policy = reply.json()
        role = "roles/pubsub.publisher"
        bindings = [b for b in policy.get("bindings") or [] if b.get("role") != role]
        current = next((b for b in policy.get("bindings") or [] if b.get("role") == role), {"members": []})
        others = [m for m in current.get("members") or [] if not m.startswith("user:")]
        refused: list[str] = []
        wanted = sorted(emails)
        while True:
            members = others + [f"user:{e}" for e in wanted if e not in refused]
            new = {**policy, "bindings": bindings + ([{"role": role, "members": members}] if members else [])}
            if sorted(current.get("members") or []) == sorted(members):
                return refused
            reply = await self._call("POST", f"{topic}:setIamPolicy", json={"policy": new})
            if not reply.is_error:
                return refused
            # "User a@b.c does not exist." (or "user:a@b.c ...") for an email with no Google account.
            bad = re.search(r"(?:[Uu]ser:?\s?)([^\s'\"]+@[^\s'\"]+?)\.? does not exist", reply.text)
            if reply.status_code != 400 or not bad or bad.group(1) in refused:
                raise RuntimeError(f"pubsub setIamPolicy: {reply.status_code} {reply.text[:300]}")
            refused.append(bad.group(1))

    # Pub/Sub -------------------------------------------------------------

    def subscription_path(self, project: str) -> str:
        return f"projects/{self.config.gcp_project}/subscriptions/{subscription_for(project)}"

    async def ensure_subscription(self, project: str) -> None:
        """The project's subscription, made on first use with a filter so it
        only ever holds that project's requests."""
        url = f"https://pubsub.googleapis.com/v1/{self.subscription_path(project)}"
        reply = await self._call("GET", url)
        if reply.status_code == 200:
            return
        body = {
            "topic": f"projects/{self.config.gcp_project}/topics/{self.config.topic}",
            "filter": f'attributes.project = "{project}"',
            "ackDeadlineSeconds": 120,
            "messageRetentionDuration": "604800s",
            "expirationPolicy": {},  # never expires while no machine polls
        }
        reply = await self._call("PUT", url, json=body)
        if reply.is_error and reply.status_code != 409:
            raise RuntimeError(f"pubsub subscription: {reply.status_code} {reply.text[:300]}")

    async def pull(self, project: str, limit: int = 10) -> list[dict[str, Any]]:
        reply = await self._call(
            "POST", f"https://pubsub.googleapis.com/v1/{self.subscription_path(project)}:pull",
            json={"maxMessages": limit, "returnImmediately": True},
        )
        reply.raise_for_status()
        return reply.json().get("receivedMessages") or []

    async def ack(self, project: str, ack_ids: list[str]) -> None:
        if not ack_ids:
            return
        reply = await self._call(
            "POST", f"https://pubsub.googleapis.com/v1/{self.subscription_path(project)}:acknowledge",
            json={"ackIds": ack_ids},
        )
        reply.raise_for_status()

    async def nack(self, project: str, ack_ids: list[str]) -> None:
        """Hand messages back for immediate redelivery, to whichever machine
        pulls next."""
        if not ack_ids:
            return
        reply = await self._call(
            "POST", f"https://pubsub.googleapis.com/v1/{self.subscription_path(project)}:modifyAckDeadline",
            json={"ackIds": ack_ids, "ackDeadlineSeconds": 0},
        )
        reply.raise_for_status()

    # Storage -------------------------------------------------------------

    async def upload(self, name: str, path: Path) -> None:
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

        async def chunks():  # noqa: ANN202
            with path.open("rb") as handle:
                while block := handle.read(1 << 20):
                    yield block

        reply = await self._call(
            "POST",
            f"https://storage.googleapis.com/upload/storage/v1/b/{self.config.bucket}/o",
            params={"uploadType": "media", "name": name},
            headers={"Content-Type": content_type, "Content-Length": str(path.stat().st_size)},
            content=chunks(),
        )
        if reply.is_error:
            raise RuntimeError(f"upload {name}: {reply.status_code} {reply.text[:300]}")

    async def upload_bytes(self, name: str, data: bytes, content_type: str = "application/json") -> None:
        reply = await self._call(
            "POST",
            f"https://storage.googleapis.com/upload/storage/v1/b/{self.config.bucket}/o",
            params={"uploadType": "media", "name": name},
            headers={"Content-Type": content_type},
            content=data,
        )
        if reply.is_error:
            raise RuntimeError(f"upload {name}: {reply.status_code} {reply.text[:300]}")

    async def set_token(self, name: str, token: str) -> str:
        """Give an object a Firebase download token and return its download URL:
        a capability URL, so viewers (`<img>`, `<video>`, a widget's bundle) can
        load it without a sign-in header. Only people the project is granted to
        ever see it, in the task's Firestore document."""
        reply = await self._call(
            "PATCH", f"https://storage.googleapis.com/storage/v1/b/{self.config.bucket}/o/{quote(name, safe='')}",
            json={"metadata": {"firebaseStorageDownloadTokens": token}},
        )
        if reply.is_error:
            raise RuntimeError(f"token {name}: {reply.status_code} {reply.text[:300]}")
        return download_url(self.config.bucket, name, token)

    async def download(self, name: str, limit: int = 100 * 1024 * 1024) -> bytes:
        reply = await self._call(
            "GET", f"https://storage.googleapis.com/storage/v1/b/{self.config.bucket}/o/{quote(name, safe='')}",
            params={"alt": "media"},
        )
        if reply.status_code == 404:
            return b""
        if reply.is_error:
            raise RuntimeError(f"download {name}: {reply.status_code}")
        return reply.content[:limit]

    async def delete_object(self, name: str) -> None:
        reply = await self._call(
            "DELETE", f"https://storage.googleapis.com/storage/v1/b/{self.config.bucket}/o/{quote(name, safe='')}"
        )
        if reply.is_error and reply.status_code != 404:
            raise RuntimeError(f"delete {name}: {reply.status_code}")


# -------------------------------------------------------------------- views

#: How much of a data file the page gets as a table: the viewer pages through
#: these rows itself, as nothing in the cloud can cut pages on request.
VIEW_TABLE_ROWS = 5000
VIEW_TABLE_BYTES = 8 * 1024 * 1024
ANIMATED = (".gif", ".mp4", ".webm", ".mov")


def download_url(bucket: str, name: str, token: str) -> str:
    return (f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o/{quote(name, safe='')}"
            f"?alt=media&token={token}")


def new_token() -> str:
    return secrets.token_hex(16)


def table_view(path: Path) -> dict[str, Any] | None:
    """A data file as the page's table viewer reads it: every sheet's columns
    and up to `VIEW_TABLE_ROWS` rows, cut by `tables` exactly as local dex's
    viewer would. None when it is not a table (a `.json` that is not a list of
    objects) or too large to send whole."""
    from . import tables  # noqa: PLC0415

    if not tables.readable(path):
        return None
    try:
        first = tables.read_page(path, offset=0, limit=tables.MAX_LIMIT)
        sheets = first.get("sheets") or None
        pages: dict[str, Any] = {}
        for sheet in sheets or [None]:
            rows: list[list[str]] = []
            columns: list[str] = []
            total = 0
            while len(rows) < VIEW_TABLE_ROWS:
                page = first if not rows and sheet in (None, first.get("sheet")) else tables.read_page(
                    path, sheet=sheet, offset=len(rows), limit=tables.MAX_LIMIT)
                columns, total = page["columns"], page["total"]
                rows += page["rows"]
                if not page["rows"] or len(rows) >= total:
                    break
            pages[sheet or ""] = {"columns": columns, "rows": rows[:VIEW_TABLE_ROWS], "total": total}
    except tables.Unreadable:
        return None
    return {"sheets": sheets, "pages": pages}


def animation_view(path: Path, default_speed: float) -> dict[str, Any] | None:
    """What local dex's players ask `/api/assets/animation` for. A video seeks
    to its sections by itself; a GIF's speeds and sections are re-encoded by
    the server, which the page does not have, so it plays as it is."""
    from . import animation  # noqa: PLC0415

    if path.suffix.lower() not in ANIMATED:
        return None
    try:
        info = animation.describe(path)
    except Exception as exc:  # noqa: BLE001 - a viewer extra, never a reason not to send the file
        log.info("remote: no animation info for %s: %s", path.name, exc)
        return None
    if info.get("kind") == "gif":
        return {**info, "checkpoints": [], "named": False, "speeds": [1.0], "defaultSpeed": 1.0}
    return {**info, "defaultSpeed": default_speed}


# --------------------------------------------------------------- attachments

#: An attachment's id is the SHA-256 of its bytes, so the same file is never
#: downloaded twice, and one already in the project's data is used where it is.
ATTACHMENT_ID = re.compile(r"[0-9a-f]{64}")
MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
#: How many files of a project's data to look through for a match by content.
ATTACHMENT_SCAN_FILES = 20_000


def attachment_object(project: str, uid: str, aid: str) -> str:
    """Where the page puts an attachment: the sender's own area of the project."""
    return f"projects/{project}/attachments/{uid}/{aid}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def find_attachment(root: Path, aid: str, size: int) -> Path | None:
    """A local copy of attachment `aid`: one downloaded before (kept under
    `remote/attachments/<id>/`), or any file in the project's data with the
    same size and contents. None when it has to be downloaded."""
    cache = root / "remote" / "attachments" / aid
    if cache.is_dir():
        for path in sorted(cache.iterdir()):
            if path.is_file() and sha256_file(path) == aid:
                return path
    if size < 0 or not root.is_dir():
        return None
    seen = 0
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            seen += 1
            if seen > ATTACHMENT_SCAN_FILES:
                return None
            path = Path(directory) / name
            try:
                if path.is_symlink() or path.stat().st_size != size:
                    continue
                if sha256_file(path) == aid:
                    return path
            except OSError:
                continue
    return None


def attached_ids(body: dict[str, Any], attached: list[Any]) -> list[tuple[str, Any]]:
    ids = [str((i or {}).get("id") or "").lower() for i in (body.get("attachments") or []) if isinstance(i, dict)]
    return list(zip(ids, attached))


# --------------------------------------------------------------------- files


def scan_files(root: Path, now: float | None = None) -> dict[str, tuple[int, int]]:
    """Every file a package hands back: relative path -> (size, mtime_ns).
    Hidden and tool directories are skipped, and so is anything still being
    written or too big to send."""
    now = time.time() if now is None else now
    found: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith(".") or filename.endswith((".tmp", ".pyc")):
                continue
            path = Path(dirpath) / filename
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_FILE_BYTES or now - stat.st_mtime < SETTLE_S:
                continue
            found[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
            if len(found) >= MAX_FILES:
                return found
    return found


def _read_text(path: Path) -> str | None:
    """A file's text, or None when there is nothing to read."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _graph_node(n: dict[str, Any]) -> dict[str, Any]:
    """A task-graph node as the page's boards draw it: the fields they render,
    with the two prose fields cut short (a graph document holds a whole day's
    chains, and an activity line is a line)."""
    node = {k: n.get(k) for k in ("kind", "id", "chain", "slug", "package", "state", "attempt",
                                  "threadId", "threadTitle", "costUsd", "createdAt", "finishedAt",
                                  "createdBy", "contextTokens", "tasks", "done")}
    node["title"] = _line(n.get("title") or "", 140)
    node["activity"] = _line(n.get("activity") or "", 160)
    return node


def _day_start(day: str) -> float:
    """Epoch seconds at UTC midnight of a `YYYY-MM-DD` day."""
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def _walk_packages(root: Path, project: str, made_by: dict[str, Any],
                   indexed: dict[str, list[str]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The library's package list, exactly as /api/packages builds it: every
    directory under the project's assets, the name and tags its manifest
    carries, the newest task behind it. A package the tag index has never seen
    is read once here -- the mirror does not write the watcher's index. Run in
    a thread: it walks every file of the project."""
    from .api import _manifest_title, _with_earned  # noqa: PLC0415
    from .store import read_manifest_tags  # noqa: PLC0415

    if not root.is_dir():
        return [], []
    packages: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for directory in sorted(p for p in root.iterdir() if p.is_dir()):
        files = [f for f in directory.rglob("*") if f.is_file() and not f.name.startswith(".")]
        earned = made_by[directory.name][3] if directory.name in made_by else []
        tags = _with_earned(indexed.get(directory.name)
                            or read_manifest_tags(directory / "manifest.json"), earned)
        for tag in tags:
            counts[tag] = counts.get(tag, 0) + 1
        packages.append({
            "slug": directory.name,
            "displayName": _manifest_title(directory / "manifest.json")
            or (made_by[directory.name][1] if directory.name in made_by else None)
            or directory.name.replace("-", " ").replace("_", " ").title(),
            "files": len(files),
            "path": f"{project}/{directory.name}",
            "tags": tags,
            "earnedTags": earned,
            "taskId": made_by[directory.name][0] if directory.name in made_by else None,
            "lastActivity": made_by[directory.name][2].timestamp() if directory.name in made_by else None,
        })
    # What was worked on last comes first; a package with no task goes last.
    packages.sort(key=lambda p: p["displayName"].lower())
    packages.sort(key=lambda p: p["lastActivity"] or 0, reverse=True)
    return packages, [{"name": name, "count": count}
                      for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _walk_ideas(root: Path, project: str, made_by: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The ideas list and the log's text, as /api/ideas builds them (the Linear
    issues are attached by the caller, which needs the database)."""
    from .api import _manifest_title, _with_earned  # noqa: PLC0415
    from .store import read_manifest_tags  # noqa: PLC0415

    if not root.is_dir():
        return [], None
    ideas: list[dict[str, Any]] = []
    for directory in (p for p in root.iterdir() if p.is_dir()):
        made = made_by.get(directory.name)
        ideas.append({
            "slug": directory.name,
            "displayName": _manifest_title(directory / "manifest.json") or (made[1] if made else directory.name),
            "files": sum(1 for f in directory.rglob("*") if f.is_file()),
            "path": f"ideas/{project}/{directory.name}",
            "tags": _with_earned(read_manifest_tags(directory / "manifest.json"),
                                 made[3] if made else ["origin:ideation"]),
            "taskId": made[0] if made else None,
            "lastActivity": made[2].timestamp() if made else None,
        })
    ideas.sort(key=lambda p: p["lastActivity"] or 0, reverse=True)
    log_file = root / "IDEAS.md"
    return ideas, (log_file.read_text(encoding="utf-8") if log_file.is_file() else None)


# -------------------------------------------------------------------- bridge


@dataclass
class BridgeStatus:
    configured: bool = False
    error: str | None = None
    last_poll: float | None = None
    machine: str = field(default_factory=machine_id)
    accepted: int = 0
    #: Attachments fetched from the bucket (not found locally).
    downloaded: int = 0
    #: Granted emails Google would not make publishers (no Google account).
    refused: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "configured": self.configured, "error": self.error,
            "lastPoll": self.last_poll, "machine": self.machine, "accepted": self.accepted,
            "downloaded": self.downloaded, "refused": self.refused,
        }


class RemoteBridge:
    """Pulls the remote queue for the projects switched on, and mirrors the
    tasks it started back to Firestore and the bucket."""

    def __init__(self, config: Any, db: Database, tasks: Any, threads: ThreadStore,
                 remote: RemoteConfig | None = None, google: Google | None = None) -> None:
        self.config = config
        self.db = db
        self.tasks = tasks
        self.threads = threads
        self.settings = SettingsStore(db)
        self.remote = remote
        self.google = google
        self.status = BridgeStatus()
        self._runtime: asyncio.Task[None] | None = None
        #: The mirror pass, run beside the loop: a long one (a first backfill of
        #: many subtasks' events) must not hold up new requests.
        self._mirroring: asyncio.Task[None] | None = None
        #: The live mirror, on its own beat beside the loop: the loop's other
        #: work can take longer than a tick, and a running task's turns must
        #: not wait for it.
        self._live_runtime: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._last_access = 0.0
        self._last_admin = 0.0
        self.verifier: Any = None
        self._seen: dict[str, float] = {}
        #: Subscriptions known to exist, so each is made (or checked) once.
        self._subscribed: set[str] = set()
        #: The number of the last step line written with no local event behind it.
        self._note_seq = 0.0
        #: Roots the live pass is mirroring right now; the mirror pass leaves
        #: them alone, so the two never write one row at the same time.
        self._hot: set[str] = set()

    # lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        if self.remote is None:
            try:
                self.remote = RemoteConfig.load()
            except Exception as exc:  # noqa: BLE001 - a bad file must not stop the server
                self.status.error = f"remote config: {exc}"
                log.warning("remote bridge off: %s", exc)
        if self.remote is None:
            return
        self.status.configured = True
        self.google = self.google or Google(self.remote)
        self.verifier = self.verifier or TokenVerifier(self.remote.gcp_project, self.google.http)
        self._runtime = asyncio.create_task(self._loop(), name="dex-remote-bridge")
        self._live_runtime = asyncio.create_task(self._live_loop(), name="dex-remote-live")

    async def stop(self) -> None:
        if self._mirroring:
            self._mirroring.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._mirroring
            self._mirroring = None
        if self._live_runtime:
            self._live_runtime.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._live_runtime
            self._live_runtime = None
        if self._runtime:
            self._runtime.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runtime
            self._runtime = None
        if self.google:
            await self.google.close()

    def wake(self) -> None:
        """Run a tick now: a switch was flipped."""
        self._last_access = 0.0
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
                self.status.error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep polling; say what failed
                self.status.error = _line(str(exc) or type(exc).__name__, 300)
                log.warning("remote bridge tick failed: %s", exc, exc_info=True)
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK_S)

    async def _live_loop(self) -> None:
        """The live mirror on its own beat, beside the bridge loop: the loop's
        other work — the pulls, the sweeps, the views and the costs — can take
        longer than a tick, and a running task's turns must reach the page
        within TICK_S of being written, whatever that work costs. It does not
        share the loop's `_wake`: a switch flipped now lands on the next beat,
        fifteen seconds out at the worst, like everything else on it."""
        while True:
            try:
                await self.mirror_live(await self.enabled_projects())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the beat; say what failed
                log.warning("remote: live mirror failed: %s", exc)
            await asyncio.sleep(TICK_S)

    # one pass ----------------------------------------------------------------

    async def enabled_projects(self) -> list[str]:
        rows = await self.db.pool.fetch(
            "SELECT key FROM settings WHERE key LIKE 'remote:%' AND (value->>'v')::boolean IS TRUE"
        )
        slugs = [row["key"].split(":", 1)[1] for row in rows]
        known = {r["slug"] for r in await self.db.pool.fetch("SELECT slug FROM projects")}
        return sorted(s for s in slugs if s in known)

    async def tick(self) -> None:
        enabled = await self.enabled_projects()
        if time.monotonic() - self._last_access > ACCESS_SYNC_S:
            await self.sync_access(enabled)
            self._last_access = time.monotonic()
        if time.monotonic() - self._last_admin > ADMIN_SYNC_S:
            await self.mirror_admin()
            self._last_admin = time.monotonic()
        for project in enabled:
            await self.poll(project)
            try:
                await self.sweep_tasks(project)
            except Exception as exc:  # noqa: BLE001 - the sweep retries next tick
                log.warning("remote: task sweep for %s failed: %s", project, exc)
            try:
                await self.mirror_ontology(project)
            except Exception as exc:  # noqa: BLE001 - the graph waits for the next tick
                log.warning("remote: ontology mirror for %s failed: %s", project, exc)
            try:
                await self.mirror_views(project)
            except Exception as exc:  # noqa: BLE001 - the views wait for the next tick
                log.warning("remote: project views for %s failed: %s", project, exc)
        self.status.last_poll = time.time()
        # Mirroring runs on its own: requests keep being pulled every tick while
        # a long pass is still writing, and the next pass starts once it ends.
        if self._mirroring is None or self._mirroring.done():
            self._mirroring = asyncio.create_task(self._mirror_pass(), name="dex-remote-mirror")

    async def _mirror_pass(self) -> None:
        try:
            await self.mirror_all()
            # The heavy view work runs here, beside the task mirror: every day
            # of the graph, recomputed at most once an hour.
            for project in await self.enabled_projects():
                try:
                    await self.mirror_graph_full(project)
                except Exception as exc:  # noqa: BLE001 - the next pass tries again
                    log.warning("remote: full graph mirror for %s failed: %s", project, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick starts another pass
            log.warning("remote mirror pass failed: %s", exc, exc_info=True)

    # who may do what -----------------------------------------------------------
    #
    # The list lives in Firestore, `users/<email>`, kept by hand in the Firebase
    # console: `role` is "user" (the projects in `projects`, a map of slug to
    # true) or "admin" (every project some dex serves). Anything else, or no
    # document, is not authorised. The page checks it at sign-in; the rules
    # check it on every read; this checks it again before running anything.

    @staticmethod
    def allows(user: dict[str, Any] | None, project: str) -> bool:
        if not user:
            return False
        role = user.get("role")
        if role == "admin":
            return True
        return role == "user" and (user.get("projects") or {}).get(project) is True

    async def authorized(self, email: str, project: str) -> bool:
        assert self.google is not None
        return self.allows(await self.google.get_doc(f"users/{email.lower()}"), project)

    async def sync_access(self, enabled: list[str]) -> None:
        """Publish `projects/<slug>` for the projects this machine serves (only
        this machine's own `machines.<name>` field, so two machines do not undo
        each other), and make the topic's publishers the authorised users."""
        assert self.google is not None
        published = await self.settings.get("remote_published", {}) or {}
        owned = sorted(set(enabled) | set(published.get("projects") or []))
        host = self.status.machine
        names = {
            r["slug"]: (r["name"], r["description"])
            for r in await self.db.pool.fetch("SELECT slug, name, description FROM projects")
        }
        writes: list[dict[str, Any]] = []
        for project in owned:
            fields: dict[str, Any] = {}
            mask = [field_path("machines", host)]
            if project in enabled:
                name, description = names.get(project, (project, ""))
                fields = {"slug": project, "name": name, "description": description,
                          "machines": {host: {"seen": now_utc()}}}
                mask += ["slug", "name", "description"]
            writes.append(self.google.update(f"projects/{project}", fields, mask))
        if writes:
            await self.google.commit(writes)
        # Every project on the page gets its subscription now, served or not:
        # Pub/Sub keeps a message only for subscriptions that exist when it is
        # published, so a request sent before any machine had served its
        # project was dropped rather than waiting for one.
        listed = set(await self.google.list_docs("projects")) | set(enabled)
        for project in sorted(listed - self._subscribed):
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
                continue
            try:
                await self.google.ensure_subscription(project)
                self._subscribed.add(project)
            except Exception as exc:  # noqa: BLE001 - tried again at the next sync
                log.warning("remote: subscription for %s: %s", project, exc)
        users = await self.google.list_docs("users")
        everyone = {email.lower() for email, user in users.items() if user.get("role") in ("user", "admin")}
        self.status.refused = await self.google.topic_publishers(everyone)
        await self.settings.set("remote_published", {"projects": sorted(enabled)})

    async def mirror_ontology(self, project: str) -> None:
        """Mirror the project's knowledge graph to `projects/<slug>/ontology/graph`,
        so the page draws it with dex's own Knowledge graph view. Written only when
        the graph changed — the digest of the last write stays in settings — so an
        idle project costs the page one read. A project with no graph database has
        nothing to mirror and is skipped; if its database goes away, the last copy
        stands rather than being blanked."""
        assert self.google is not None
        dsn = await kg.dsn_for(self.settings, self.config, project)
        graph = await kg.graph(dsn)
        if graph is None:
            return
        digest = hashlib.sha256(
            json.dumps(graph, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        key = f"ontology_hash:{project}"
        if await self.settings.get(key) == digest:
            return
        await self.google.commit([self.google.update(
            f"projects/{project}/ontology/graph",
            {"project": project, "nodes": graph["nodes"], "edges": graph["edges"],
             "updatedAt": now_utc()},
        )])
        await self.settings.set(key, digest)


    # project views -------------------------------------------------------------

    def _view_key(self, project: str, view: str) -> str:
        """The settings key holding one view's mirror state: what was last
        written, and when it was last computed."""
        return f"remote_views:{project}:{view}"

    async def sweep_tasks(self, project: str) -> None:
        """Give every root task of a served project a mirror row, so all of
        them are mirrored -- not only the ones submitted from the page. A task
        made in local dex, by ideation or on another machine reaches the page
        the way a request's does: its own id as the request id, its creator as
        the email, and a game chat mirrored as a conversation. Attempts are
        not swept -- they are mirrored with their root's chain. A started task
        is a root here, and also a subtask under whoever started it: the task
        list and the Subtasks tab each read what they need."""
        await self.db.pool.execute(
            """INSERT INTO remote_tasks (task_id, project, request_id, email, kind, created_at)
               SELECT t.id, $1, t.id, COALESCE(t.created_by, ''),
                      CASE WHEN t.scope = 'chat' THEN 'chat' ELSE 'task' END, t.created_at
                 FROM tasks t
                WHERE t.project = $1 AND t.parent_id IS NULL
                  AND NOT EXISTS (SELECT 1 FROM remote_tasks r WHERE r.task_id = t.id)
               ON CONFLICT DO NOTHING""",
            project)

    async def mirror_views(self, project: str) -> None:
        """The project's page views that are not one task's. Each is digest-
        gated -- computed here, written only when it differs from what was
        last written -- and one failing must not hold back the others."""
        for step in (self.mirror_graph_days, self.mirror_lineage, self.mirror_costs,
                     self.mirror_packages, self.mirror_ideas, self.mirror_guide,
                     self.mirror_design):
            try:
                await step(project)
            except Exception as exc:  # noqa: BLE001 - the view waits for the next tick
                log.warning("remote: %s for %s failed: %s", step.__name__, project, exc, exc_info=True)

    async def _graph_day(self, project: str, day: str, hashes: dict[str, str],
                         writes: list[dict[str, Any]]) -> None:
        """One day's task-graph document, queued when its digest differs: the
        chains with an attempt created in that UTC day, the window the page's
        graph view asks its own server for when it steps back a day."""
        start = _day_start(day)
        graph = await self.tasks.graph.store.graph(project, since=start, until=start + DAY_S)
        digest = hashlib.sha256(json.dumps(graph, sort_keys=True, default=str).encode()).hexdigest()
        if hashes.get(day) == digest:
            return
        hashes[day] = digest
        writes.append(self.google.update(f"projects/{project}/views/graph/days/{day}", {
            "day": day, "since": start, "until": start + DAY_S,
            "nodes": [_graph_node(n) for n in graph["nodes"]],
            "edges": graph["edges"], "updatedAt": now_utc(),
        }))

    async def mirror_graph_days(self, project: str) -> None:
        """The days that can have changed since the last pass: today's and
        yesterday's (the page's windows straddle the day line), and the days
        with an event since it. The rest wait for `mirror_graph_full`."""
        assert self.google is not None
        key = self._view_key(project, "graph")
        state = await self.settings.get(key) or {}
        hashes: dict[str, str] = state.get("hashes") or {}
        today = datetime.now(timezone.utc).date()
        days = {today.isoformat(), (today - timedelta(days=1)).isoformat()}
        rows = await self.db.pool.fetch(
            """SELECT DISTINCT to_char(ts AT TIME ZONE 'utc', 'YYYY-MM-DD') AS day
                 FROM events WHERE project = $1 AND ts > to_timestamp($2)""",
            project, float(state.get("sweep") or 0))
        days |= {str(r["day"]) for r in rows}
        writes: list[dict[str, Any]] = []
        for day in sorted(days):
            await self._graph_day(project, day, hashes, writes)
        if writes:
            await self.google.commit(writes)
        state["hashes"] = hashes
        state["sweep"] = time.time()
        await self.settings.set(key, state)

    async def mirror_graph_full(self, project: str) -> None:
        """Every day of the graph recomputed, at most once an hour, beside the
        task mirror pass: a re-run or a late decision changes an old day's node
        without an event in that day, which the tick's event-driven days do
        not see. It shares the graph state with `mirror_graph_days`; a lost
        race between them only costs a recomputation, never a wrong document
        (each writes its documents before it writes its state)."""
        assert self.google is not None
        key = self._view_key(project, "graphfull")
        state = await self.settings.get(key) or {}
        if time.time() - float(state.get("at") or 0) < 3600:
            return
        state["at"] = time.time()
        gkey = self._view_key(project, "graph")
        gstate = await self.settings.get(gkey) or {}
        hashes: dict[str, str] = gstate.get("hashes") or {}
        rows = await self.db.pool.fetch(
            "SELECT DISTINCT to_char(created_at AT TIME ZONE 'utc', 'YYYY-MM-DD') AS day"
            " FROM tasks WHERE project = $1", project)
        writes: list[dict[str, Any]] = []
        for r in rows:
            await self._graph_day(project, str(r["day"]), hashes, writes)
        if writes:
            await self.google.commit(writes)
        gstate["hashes"] = hashes
        await self.settings.set(gkey, gstate)
        await self.settings.set(key, state)

    async def mirror_lineage(self, project: str) -> None:
        """The project's lineage graph, as /api/lineage builds it: the tasks a
        lineage link touches and the links between them, whatever their age."""
        assert self.google is not None
        rows = await self.db.pool.fetch(
            """SELECT l.src_task, l.dst_task, l.note, l.origin_kind
                 FROM lineage l
                 JOIN tasks s ON s.id = l.src_task
                 JOIN tasks d ON d.id = l.dst_task
                WHERE s.project = $1 OR d.project = $1
                ORDER BY l.created_at DESC LIMIT 2000""", project)
        ids = sorted({r["src_task"] for r in rows} | {r["dst_task"] for r in rows})
        nodes: list[dict[str, Any]] = []
        if ids:
            made = await self.db.pool.fetch(
                """SELECT t.id, t.slug, t.title, t.state, t.activity, t.attempt, t.thread_id, t.cost_usd,
                          extract(epoch from t.created_at)::float8 AS created_at,
                          extract(epoch from t.finished_at)::float8 AS finished_at,
                          t.output_slug, t.created_by, t.context_tokens,
                          (SELECT th.title FROM threads th WHERE th.id = t.thread_id) AS thread_title
                     FROM tasks t WHERE t.id = ANY($1::text[])""", ids)
            nodes = [_graph_node({
                "kind": "task", "id": r["id"], "chain": r["id"], "slug": r["slug"],
                "package": r["output_slug"] or r["slug"], "title": r["title"], "state": r["state"],
                "activity": r["activity"], "attempt": r["attempt"], "threadId": r["thread_id"],
                "threadTitle": r["thread_title"], "costUsd": r["cost_usd"], "createdAt": r["created_at"],
                "finishedAt": r["finished_at"], "createdBy": r["created_by"],
                "contextTokens": r["context_tokens"],
            }) for r in made]
        edges = [{"from": r["src_task"], "to": r["dst_task"], "kind": "lineage",
                  "note": r["note"], "origin": r["origin_kind"]} for r in rows]
        key = self._view_key(project, "lineage")
        state = await self.settings.get(key) or {}
        digest = hashlib.sha256(json.dumps([nodes, edges], sort_keys=True, default=str).encode()).hexdigest()
        if digest == state.get("hash"):
            return
        await self.google.commit([self.google.update(f"projects/{project}/views/lineage", {
            "nodes": nodes, "edges": edges, "updatedAt": now_utc()})])
        state["hash"] = digest
        await self.settings.set(key, state)

    async def mirror_packages(self, project: str) -> None:
        """The library's list: every package in the project's assets, as
        /api/packages builds it. The disk walk runs in a thread; the write is
        digest-gated, so an idle project costs one walk a minute."""
        assert self.google is not None
        key = self._view_key(project, "packages")
        state = await self.settings.get(key) or {}
        if time.time() - float(state.get("at") or 0) < VIEW_EVERY_S:
            return
        state["at"] = time.time()
        made_by = await self.tasks.tasks.latest_by_package(project)
        from .store import PackageTagStore  # noqa: PLC0415
        indexed = await PackageTagStore(self.db).for_project(project)
        root = (self.config.assets_dir / project).resolve()
        packages, tags = await asyncio.to_thread(_walk_packages, root, project, made_by, indexed)
        digest = hashlib.sha256(json.dumps([packages, tags], sort_keys=True, default=str).encode()).hexdigest()
        if digest == state.get("hash"):
            await self.settings.set(key, state)
            return
        state["hash"] = digest
        await self.google.commit([self.google.update(f"projects/{project}/views/packages", {
            "packages": packages, "tags": tags, "updatedAt": now_utc()})])
        await self.settings.set(key, state)

    async def mirror_ideas(self, project: str) -> None:
        """The ideas list, the log's text, and each idea's small documents:
        what /api/ideas builds, plus the files under `ideas/<slug>/` uploaded
        to the bucket the way a task's package is, so the page's idea detail
        reads its explanation and SPEC from there. Uploads are budgeted per
        pass (`MAX_IDEA_UPLOADS`), so a first backfill spreads out."""
        assert self.google is not None
        key = self._view_key(project, "ideas")
        state = await self.settings.get(key) or {}
        if time.time() - float(state.get("at") or 0) < VIEW_EVERY_S:
            return
        state["at"] = time.time()
        root = self.config.ideas_dir / project
        made_by = await self.tasks.tasks.latest_by_package(project)
        entries, log_text = await asyncio.to_thread(_walk_ideas, root, project, made_by)
        if entries:
            from .linear import LinearStore  # noqa: PLC0415
            issues = await LinearStore(self.db).issues_for([e["taskId"] for e in entries if e["taskId"]])
            for e in entries:
                e["linear"] = issues.get(e["taskId"] or "")
        records: dict[str, dict[str, Any]] = state.get("files") or {}
        budget = MAX_IDEA_UPLOADS
        for entry in entries:
            directory = root / entry["slug"]
            found = await asyncio.to_thread(scan_files, directory)
            current: dict[str, Any] = records.get(entry["slug"]) or {}
            listing: list[dict[str, Any]] = []
            prefix = f"projects/{project}/views/ideas/{entry['slug']}/files"
            for p in sorted(found):
                size, mtime = found[p]
                rec = current.get(p)
                if rec and rec[0] == size and rec[1] == mtime and rec[2]:
                    listing.append({"path": p, "size": size, "available": True,
                                    "object": f"{prefix}/{p}", "url": rec[2]})
                    continue
                if budget <= 0:
                    listing.append({"path": p, "size": size, "available": False,
                                    "object": f"{prefix}/{p}"})
                    continue
                budget -= 1
                name = f"{prefix}/{p}"
                try:
                    await self.google.upload(name, directory / p)
                    url = await self.google.set_token(name, new_token())
                except Exception as exc:  # noqa: BLE001 - it goes again next pass
                    log.warning("remote: idea file %s upload failed: %s", name, exc)
                    listing.append({"path": p, "size": size, "available": False, "object": name})
                    continue
                current[p] = [size, mtime, url]
                listing.append({"path": p, "size": size, "available": True, "object": name, "url": url})
            records[entry["slug"]] = {p: v for p, v in current.items() if p in found}
            # `files` is the count the library lists by; the uploaded documents
            # are their own field -- a list there would crash the row that
            # renders the count.
            entry["uploads"] = listing
        digest = hashlib.sha256(
            json.dumps([IDEAS_FORMAT, entries, log_text], sort_keys=True, default=str).encode()).hexdigest()
        if digest != state.get("hash"):
            chunks = [entries[i:i + IDEA_ENTRIES_PER_DOC] for i in range(0, len(entries), IDEA_ENTRIES_PER_DOC)]
            writes = [self.google.update(f"projects/{project}/views/ideas/entries/{i}", {"entries": chunk})
                      for i, chunk in enumerate(chunks)]
            writes.append(self.google.update(f"projects/{project}/views/ideas", {
                "log": f"ideas/{project}/IDEAS.md" if log_text is not None else None,
                "logText": log_text, "entryChunks": len(chunks), "updatedAt": now_utc()}))
            await self.google.commit(writes)
            state["hash"] = digest
        state["files"] = records
        await self.settings.set(key, state)

    async def mirror_design(self, project: str) -> None:
        """The design thread's turns — what the page's Guide and Skills chat
        shows as its history: each design turn's request, and the task that
        answers it (its summary arrives with the task's own document). The
        turns themselves are tasks like any other and mirror as such; this is
        the list that ties them to the thread, in order."""
        assert self.google is not None
        key = self._view_key(project, "design")
        state = await self.settings.get(key) or {}
        rows = await self.db.pool.fetch(
            """SELECT t.id, t.problem, t.state, t.created_by,
                      extract(epoch from t.created_at)::float8 AS created_at,
                      extract(epoch from t.updated_at)::float8 AS updated_at
                 FROM tasks t JOIN threads th ON th.id = t.thread_id
                WHERE th.project = $1 AND th.kind = 'project_design'
                  AND t.parent_id IS NULL
                ORDER BY t.created_at""", project)
        turns = [{
            "taskId": r["id"], "problem": r["problem"], "state": r["state"],
            "createdBy": r["created_by"], "createdAt": r["created_at"], "updatedAt": r["updated_at"],
        } for r in rows]
        digest = hashlib.sha256(
            json.dumps(turns, sort_keys=True, default=str).encode()).hexdigest()
        if digest == state.get("digest"):
            return
        state["digest"] = digest
        await self.settings.set(key, state)
        await self.google.commit([self.google.update(f"projects/{project}/views/design", {
            "turns": turns, "updatedAt": now_utc()})])

    async def mirror_guide(self, project: str) -> None:
        """The project's guide (its AGENTS.md) and the skills it has on, with
        each skill's SKILL.md -- what the page's Guide view reads. An admin
        edits the guide from the page through the admin channel; the mirror
        follows on the next pass."""
        assert self.google is not None
        key = self._view_key(project, "guide")
        state = await self.settings.get(key) or {}
        writes: list[dict[str, Any]] = []

        text = await asyncio.to_thread(_read_text, self.config.guide_path(project)) or ""
        digest = hashlib.sha256(text.encode()).hexdigest()
        if digest != state.get("guide"):
            state["guide"] = digest
            writes.append(self.google.update(f"projects/{project}/views/guide", {
                "text": text, "updatedAt": now_utc()}))

        from . import skills as skills_mod  # noqa: PLC0415
        on = skills_mod.read_enabled(self.config.project_dir(project)).skills
        entries: list[dict[str, Any]] = []
        docs: dict[str, str] = state.get("docs") or {}
        for skill in skills_mod.all_skills(self.config.workspace):
            if on.get(skill.name) != skill.version:
                continue
            doc = skill.path / "SKILL.md"
            entries.append({**skill.to_json(), "doc": doc.is_file()})
            if not doc.is_file():
                continue
            body = await asyncio.to_thread(_read_text, doc) or ""
            name = f"{skill.name}@{skill.version}"
            h = hashlib.sha256(body.encode()).hexdigest()
            if docs.get(name) == h:
                continue
            docs[name] = h
            writes.append(self.google.update(f"projects/{project}/views/skilldocs/{skill.name}/{skill.version}", {
                "name": skill.name, "version": skill.version, "text": body, "updatedAt": now_utc()}))
        digest = hashlib.sha256(json.dumps(entries, sort_keys=True, default=str).encode()).hexdigest()
        if digest != state.get("skills"):
            state["skills"] = digest
            writes.append(self.google.update(f"projects/{project}/views/skills", {
                "skills": entries, "updatedAt": now_utc()}))
        state["docs"] = docs
        if writes:
            await self.google.commit(writes)
        await self.settings.set(key, state)

    async def mirror_costs(self, project: str) -> None:
        """The costs behind the dashboard, as raw usage rows and the task
        fields the drill-down lists: nothing is rolled up here, so the page
        answers any period, granularity or grouping from what it holds. The
        rows are chunked (Firestore caps a document at a megabyte, and old
        projects have many), keyed by index; a reader reads only the chunks
        the main document names, and stale ones are never looked at."""
        assert self.google is not None
        key = self._view_key(project, "costs")
        state = await self.settings.get(key) or {}
        check = await self.db.pool.fetchrow(
            """SELECT count(*) AS n, COALESCE(sum(u.cost_usd), 0) AS c,
                      COALESCE(extract(epoch from max(u.hour)), 0) AS h
                 FROM task_usage u JOIN tasks t ON t.id = u.task_id WHERE t.project = $1""", project)
        stamp = f"{check['n']}:{round(check['c'], 6)}:{check['h']}"
        if stamp == state.get("stamp"):
            return
        rows = await self.db.pool.fetch(
            """SELECT u.task_id, extract(epoch from u.hour)::float8 AS hour, u.skill, u.cost_usd,
                      u.input_tokens, u.cache_read_tokens, u.cache_write_tokens,
                      u.output_tokens, u.thinking_tokens, u.inferred
                 FROM task_usage u JOIN tasks t ON t.id = u.task_id
                WHERE t.project = $1 ORDER BY u.task_id, u.hour""", project)
        task_ids = sorted({r["task_id"] for r in rows})
        # The chain's root beside each task: usage is per attempt, and the
        # page's task documents are keyed by the root -- a re-run's row has to
        # open the task, not a document that does not exist.
        tasks = await self.db.pool.fetch(
            """WITH RECURSIVE root_of AS (
                   SELECT id, id AS root FROM tasks WHERE parent_id IS NULL
                   UNION ALL
                   SELECT t.id, r.root FROM tasks t JOIN root_of r ON t.parent_id = r.id)
               SELECT t.id, r.root, t.title, t.slug, t.model, t.state,
                      extract(epoch from t.created_at)::float8 AS created_at,
                      extract(epoch from t.started_at)::float8 AS started_at,
                      extract(epoch from t.finished_at)::float8 AS finished_at,
                      (SELECT th.title FROM threads th WHERE th.id = t.thread_id) AS thread_title,
                      c.code_lines, c.asset_lines
                 FROM tasks t
                 LEFT JOIN task_changes c ON c.task_id = t.id
                 JOIN root_of r ON r.id = t.id
                WHERE t.id = ANY($1::text[])""", task_ids)
        writes: list[dict[str, Any]] = []
        chunks = [rows[i:i + COST_ROWS_PER_DOC] for i in range(0, len(rows), COST_ROWS_PER_DOC)]
        for i, chunk in enumerate(chunks):
            writes.append(self.google.update(f"projects/{project}/views/costs/rows/{i}", {"rows": [
                {"t": r["task_id"], "h": r["hour"], "s": r["skill"], "c": r["cost_usd"],
                 "i": r["input_tokens"], "cr": r["cache_read_tokens"], "cw": r["cache_write_tokens"],
                 "o": r["output_tokens"], "th": r["thinking_tokens"], "f": bool(r["inferred"])}
                for r in chunk]}))
        tchunks = [tasks[i:i + COST_TASKS_PER_DOC] for i in range(0, len(tasks), COST_TASKS_PER_DOC)]
        for i, chunk in enumerate(tchunks):
            writes.append(self.google.update(f"projects/{project}/views/costs/tasks/{i}", {"tasks": {
                t["id"]: {"root": t["root"], "title": _line(t["title"] or "", 140), "slug": t["slug"],
                          "model": t["model"], "state": t["state"], "createdAt": t["created_at"],
                          "startedAt": t["started_at"], "finishedAt": t["finished_at"],
                          "threadTitle": t["thread_title"], "code": t["code_lines"] or 0,
                          "asset": t["asset_lines"] or 0}
                for t in chunk}}))
        writes.append(self.google.update(f"projects/{project}/views/costs", {
            "rowChunks": len(chunks), "taskChunks": len(tchunks), "updatedAt": now_utc()}))
        await self.google.commit(writes)
        state["stamp"] = stamp
        await self.settings.set(key, state)


    # queue -------------------------------------------------------------------

    async def poll(self, project: str) -> None:
        assert self.google is not None
        if project not in self._subscribed:
            await self.google.ensure_subscription(project)
            self._subscribed.add(project)
        messages = await self.google.pull(project)
        done: list[str] = []
        elsewhere: list[str] = []
        for message in messages:
            try:
                await self.accept(project, message)
                done.append(message["ackId"])
            except NotHere:
                elsewhere.append(message["ackId"])
            except Exception as exc:  # noqa: BLE001 - left unacked, Pub/Sub redelivers
                log.warning("remote request in %s not taken: %s", project, exc, exc_info=True)
        await self.google.ack(project, done)
        await self.google.nack(project, elsewhere)
        # Keep the project's `seen` fresh, so the page can say whether anyone
        # serves it: once a minute, not every tick, as it is a billed write.
        if time.monotonic() - self._seen.get(project, -1e9) < SEEN_S:
            return
        self._seen[project] = time.monotonic()
        await self.google.commit([self.google.update(
            f"projects/{project}", {"machines": {self.status.machine: {"seen": now_utc()}}},
            [field_path("machines", self.status.machine)],
        )])

    async def accept(self, project: str, received: dict[str, Any]) -> None:
        """Turn one queued request into a local task. Returns normally when the
        message is dealt with (taken, rejected, or already taken), so it is
        acked; raises when it should come back.

        Pub/Sub does not say who published a message, so the page puts the
        sender's Firebase ID token in it. It must have been valid when Pub/Sub
        stamped the message (`publishTime`, which the sender cannot set): that
        proves who sent it even when no dex was polling for days. The email in
        the token is the only one believed.
        """
        assert self.google is not None and self.remote is not None
        message = received.get("message") or {}
        try:
            body = json.loads(base64.b64decode(message.get("data") or "") or b"{}")
        except ValueError:
            log.warning("remote: unreadable message %s", message.get("messageId"))
            return
        if body.get("kind") == "answer":
            await self.answer(project, message, body)
            return
        if body.get("kind") == "followup":
            await self.followup(project, message, body)
            return
        if body.get("kind") == "stop":
            await self.stop_task(project, message, body)
            return
        if body.get("kind") == "todo":
            await self.todo_decision(project, message, body)
            return
        chat = body.get("kind") == "chat"
        request_id = str(body.get("requestId") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
            log.warning("remote: message %s has no usable request id", message.get("messageId"))
            return
        path = f"projects/{project}/requests/{request_id}"
        if await self.db.pool.fetchval(
            "SELECT 1 FROM remote_tasks WHERE request_id = $1", f"{project}/{request_id}"
        ):
            return
        existing = await self.google.get_doc(path)
        if existing is not None and existing.get("status") in ("accepted", "rejected"):
            return
        published = _rfc3339(message.get("publishTime")) or time.time()
        stamp = now_utc()
        record = {
            "id": request_id, "project": project, "title": _line(body.get("title") or "", 200),
            "createdAt": datetime.fromtimestamp(published, timezone.utc),
            "machine": self.status.machine, "updatedAt": stamp,
        }

        async def reject(reason: str, email: str = "") -> None:
            await self.google.commit([self.google.update(
                path, {**record, "email": email, "status": "rejected", "reason": reason}
            )])
            log.info("remote: %s rejected: %s", path, reason)

        try:
            claims = await self.verifier.verify(str(body.get("idToken") or ""), at=published)
        except ValueError as exc:
            # No trustworthy email, so nobody can be told on the page except
            # through the request id they hold.
            await reject(f"The sign-in on this request could not be checked ({exc}). Sign in again and resubmit.")
            return
        email = str(claims.get("email") or "").lower()
        if body.get("kind") == "admin":
            # An admin change, not a task: the gate is the admin role, and the
            # outcome lands in `adminResults/` for the page to poll.
            await self.admin_action(project, body, email)
            return
        problem = str(body.get("text" if chat else "problem") or "").strip()[:20000]
        title = _line(body.get("title") or "", 80) or None
        if existing is not None and existing.get("email") not in (None, email):
            await reject("That request id belongs to someone else.", email)
            return
        if not await self.authorized(email, project):
            await reject("You are not authorised for this project in dex-remote.", email)
            return
        if not problem:
            await reject("The request has no description.", email)
            return

        sources = self.config.project_datasets(project)
        uid = str(claims.get("user_id") or claims.get("sub") or "")
        attached, refused = await self.fetch_attachments(project, uid, body.get("attachments"))
        if refused:
            await reject(refused, email)
            return
        from . import uploads  # noqa: PLC0415

        problem = uploads.with_sources(problem, attached, sources)

        if chat:
            try:
                task, thread_id = await self.start_game_chat(project, email, problem, title, body)
            except ValueError as exc:
                await reject(str(exc), email)
                return
        else:
            thread_id = await self.thread_for(project, email)
            # The sender's email is who this task is attributed to, as a
            # local sign-in's username is: the runner passes it on as
            # `DEX_CREATED_BY`, and the skills' utilities sign their writes
            # with it (the ontology skill's `kg.py`). A project listed in
            # `remote_power_projects` takes its requests as power tasks: the
            # power skill changes code anywhere, dex itself included.
            power = set(await self.settings.get("remote_power_projects") or [])
            task = await self.tasks.submit(problem, title, None, thread_id, project=project,
                                           created_by=email,
                                           scope="power" if project in power else "package")
        await self.db.pool.execute(
            """INSERT INTO remote_tasks (task_id, project, request_id, email, kind)
               VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING""",
            task.id, project, f"{project}/{request_id}", email, "chat" if chat else "task",
        )
        with contextlib.suppress(Exception):
            await self.threads.touch(thread_id)
        await self.google.commit([
            self.google.update(path, {**record, "email": email, "status": "accepted", "taskId": task.id}),
            self.google.update(f"projects/{project}/tasks/{task.id}", {
                "id": task.id, "project": project, "requestId": request_id, "email": email,
                "kind": "chat" if chat else "task",
                "title": task.title, "problem": str(body.get("text" if chat else "problem") or "")[:20000],
                "state": task.state.value, "activity": "Queued", "machine": self.status.machine,
                "createdAt": stamp, "updatedAt": stamp, "summary": None, "error": None,
                "files": [], "attachments": [
                    {"id": a, "name": u.name, "size": u.bytes} for a, u in attached_ids(body, attached)
                ],
            }),
        ])
        self.status.accepted += 1
        log.info("remote: %s from %s became task %s", path, email, task.id)

    # ------------------------------------------------------------ admin ----
    #
    # The page is public and dex's database is not, so every admin change
    # travels as an admin message on the queue — the sender's Firebase ID
    # token verified as for any request — runs through the same stores the
    # local API runs, and its outcome lands in `adminResults/<id>` for the
    # page to poll. The read side is mirrored beside it (`admin/` docs, which
    # the rules let only an admin read). Only a person the Firebase user list
    # calls admin gets past the gate.

    async def admin_action(self, project: str, body: dict[str, Any], email: str) -> None:
        """One admin change from the page: gate, run, answer. A refused or
        failed command is answered as a result, never nacked — the page polls
        for its outcome either way."""
        assert self.google is not None
        request_id = str(body.get("requestId") or "")
        action = str(body.get("action") or "")
        # A document of its own, not under `admin/`: the state docs there are
        # read whole by the page, and a command's outcome is written once and
        # polled — different shapes, so different collections. (Firestore
        # paths alternate collection and document: `adminResults/<id>` is two,
        # `admin/results/<id>` would be three and is not a document.)
        path = f"adminResults/{request_id}"
        user = await self.google.get_doc(f"users/{email}")
        if not user or user.get("role") != "admin":
            await self.google.commit([self.google.update(path, {
                "id": request_id, "status": "refused", "email": email, "action": action,
                "reason": "Only an admin of dex-remote may run admin actions.", "at": now_utc(),
            })])
            log.info("remote: admin action %s from %s refused", action, email)
            return
        try:
            payload = await self._admin_apply(action, body, project, email)
            status = "error" if "error" in payload else "ok"
        except Exception as exc:  # noqa: BLE001 - answered, not retried
            log.warning("remote: admin action %s failed: %s", action, exc, exc_info=True)
            payload, status = {"error": _line(str(exc) or type(exc).__name__, 300)}, "error"
        await self.google.commit([self.google.update(path, {
            "id": request_id, "status": status, "email": email, "action": action,
            "project": project, **payload, "at": now_utc(),
        })])
        log.info("remote: admin action %s by %s: %s", action, email, status)

    async def _admin_apply(self, action: str, body: dict[str, Any],
                           project: str, email: str) -> dict[str, Any]:
        """The change itself, on dex's own stores: the same code the local API
        runs, so a guide saved here is the guide dex's tasks read."""
        from . import skills as skillmod  # noqa: PLC0415
        from .migrate import ensure_design_thread  # noqa: PLC0415
        from .projects import ProjectStore  # noqa: PLC0415

        if action == "state.get":
            return {"state": await self.admin_state()}
        if action == "guide.save":
            slug = str(body.get("project") or project)
            stores = ProjectStore(self.db, self.config.assets_dir, self.config.workspace)
            if await stores.get(slug) is None:
                raise ValueError(f"no project {slug!r}")
            stores.write_guide(slug, str(body.get("text") or ""))
            return {"project": slug}
        if action == "skill.set":
            slug = str(body.get("project") or "")
            skill = str(body.get("skill") or "")
            version = str(body.get("version") or "")
            if not slug or not skill:
                raise ValueError("skill.set needs a project and a skill")
            project_dir = self.config.project_dir(slug)
            current = dict(skillmod.read_enabled(project_dir).skills)
            if version:
                current[skill] = version
            else:
                current.pop(skill, None)
            now = skillmod.materialise(self.config.workspace, project_dir,
                                       list(current), versions=current)
            return {"project": slug, "skills": now.skills}
        if action == "skill.doc":
            skill = str(body.get("skill") or "")
            version = str(body.get("version") or "")
            text = str(body.get("text") or "")
            project = str(body.get("project") or "")
            source = skillmod.find(self.config.workspace, skill, version)
            if source is None:
                raise ValueError(f"no skill {skill!r} at {version or 'the current version'}")
            draft = skillmod.fork(self.config.workspace, skill, source.version)
            (draft.path / "SKILL.md").write_text(text, encoding="utf-8")
            # A new version, published under the skill's lock — and activated
            # in the project that asked for it only: the projects still on the
            # version before stay there, which is what the versions beside each
            # other exist for. (The local API's editor moves every project;
            # this one is the page's, and the page is one project at a time.)
            from .locks import skill_lock  # noqa: PLC0415

            with skill_lock(self.config.workspace / ".dex", skill):
                published = skillmod.publish(draft)
                project_dir = self.config.project_dir(project)
                current = dict(skillmod.read_enabled(project_dir).skills)
                current[skill] = published.version
                now = skillmod.materialise(self.config.workspace, project_dir,
                                           list(current), versions=current)
            return {"skill": skill, "version": published.version, "project": project,
                    "skills": now.skills}
        if action == "setting.set":
            return {"settings": await self._admin_set_setting(body, email)}
        if action == "user.set":
            target = str(body.get("email") or "").strip().lower()
            if not target or "@" not in target:
                raise ValueError("a user needs an email")
            doc = await self.google.get_doc(f"users/{target}") or {}
            fields = dict(doc)
            if body.get("role") is not None:
                role = str(body["role"])
                if role not in ("user", "admin"):
                    raise ValueError("a role is user or admin")
                fields["role"] = role
            if body.get("projects") is not None:
                fields["projects"] = {str(p): True for p in body["projects"]}
            if body.get("name"):
                fields["name"] = str(body["name"])[:80]
            fields.setdefault("role", "user")
            await self.google.commit([self.google.update(f"users/{target}", fields)])
            return {"email": target}
        if action == "user.remove":
            target = str(body.get("email") or "").strip().lower()
            await self.google.delete_doc(f"users/{target}")
            return {"email": target}
        if action == "design.message":
            slug = str(body.get("project") or project)
            text = str(body.get("text") or "").strip()
            if not text:
                raise ValueError("a design turn needs a message")
            stores = ProjectStore(self.db, self.config.assets_dir, self.config.workspace)
            if await stores.get(slug) is None:
                raise ValueError(f"no project {slug!r}")
            thread_id = await ensure_design_thread(self.db, stores, slug)
            if thread_id is None:
                raise ValueError(f"no design thread for {slug!r}")
            task = await self.tasks.submit(
                problem=text, title=_line(text.splitlines()[0], 80), thread_id=thread_id,
                project=slug, scope="design", created_by=email)
            return {"taskId": task.id}
        raise ValueError(f"unknown admin action {action!r}")

    async def _admin_set_setting(self, body: dict[str, Any], email: str) -> dict[str, Any]:
        """One setting, with the side effects the local API gives it: the
        concurrency keys move the queue, a project's remote switch wakes the
        bridge, the utility switch re-sequences the tasks."""
        from . import skills as skillmod  # noqa: PLC0415

        key = str(body.get("key") or "")
        value = body.get("value")
        slugs = {r["slug"] for r in await self.db.pool.fetch("SELECT slug FROM projects")}
        skills = {s.name for s in skillmod.all_skills(self.config.workspace)}
        if key in (SettingsStore.MODEL, SettingsStore.EFFORT, SettingsStore.AUTO_APPROVE,
                   SettingsStore.TASK_CONCURRENCY, SettingsStore.CHAT_CONCURRENCY,
                   SettingsStore.AUTO_ROUTE, SettingsStore.AUTO_COMPACT,
                   SettingsStore.COMPACT_FOLLOW_UPS, SettingsStore.UTILITY_PROPOSALS,
                   SettingsStore.ANIMATION_SPEED):
            pass
        elif key.startswith("model:") and key.split(":", 1)[1] in slugs:
            pass
        elif key.startswith("remote:") and key.split(":", 1)[1] in slugs:
            pass
        elif key.startswith("skill:") and key.split(":", 1)[1] in skills:
            pass
        else:
            raise ValueError(f"setting {key!r} is not one the page edits")
        await self.settings.set(key, value)
        if key in (SettingsStore.TASK_CONCURRENCY, SettingsStore.CHAT_CONCURRENCY):
            await self.tasks.set_concurrency(key, int(value))
        if key == SettingsStore.UTILITY_PROPOSALS:
            from .config import PARALLEL_CONCURRENCY, SEQUENTIAL_CONCURRENCY  # noqa: PLC0415

            await self.tasks.set_concurrency(
                SettingsStore.TASK_CONCURRENCY,
                SEQUENTIAL_CONCURRENCY if value else PARALLEL_CONCURRENCY)
            await self.tasks.rebalance()
        if key.startswith("remote:"):
            self.wake()
        return {key: value}

    async def admin_state(self) -> dict[str, Any]:
        """What the page's admin views read: the skills on disk and the version
        each project runs, the settings the Settings view edits, the Firebase
        user list the Users view edits, and which projects this machine
        serves. Digest-gated into `admin/` by mirror_admin."""
        from . import skills as skillmod  # noqa: PLC0415

        versions: dict[str, list[dict[str, Any]]] = {}
        for s in sorted(skillmod.all_skills(self.config.workspace), key=lambda s: (s.name, s.version)):
            versions.setdefault(s.name, []).append({
                "version": s.version, "updated": s.updated,
                "description": (s.description or "")[:400],
            })
        on: dict[str, dict[str, str]] = {}
        for d in sorted(p for p in self.config.assets_dir.iterdir() if p.is_dir()):
            enabled = skillmod.read_enabled(d).skills
            if enabled:
                on[d.name] = enabled
        global_keys = (SettingsStore.MODEL, SettingsStore.EFFORT, SettingsStore.AUTO_APPROVE,
                       SettingsStore.TASK_CONCURRENCY, SettingsStore.CHAT_CONCURRENCY,
                       SettingsStore.AUTO_ROUTE, SettingsStore.AUTO_COMPACT,
                       SettingsStore.COMPACT_FOLLOW_UPS, SettingsStore.UTILITY_PROPOSALS,
                       SettingsStore.ANIMATION_SPEED)
        settings = {k: await self.settings.get(k) for k in global_keys}
        # The picker's own lists, so the page's Settings view offers the same
        # choices the local one does.
        settings["models"] = await model_choices()
        settings["defaultModel"] = self.config.model
        settings["efforts"] = EFFORT_CHOICES
        projects: dict[str, dict[str, Any]] = {}
        for row in await self.db.pool.fetch("SELECT slug, name FROM projects ORDER BY name"):
            projects[row["slug"]] = {
                "name": row["name"],
                "model": await self.settings.get(SettingsStore.project_model_key(row["slug"])),
                "remote": bool(await self.settings.get(setting_key(row["slug"]))),
            }
        skill_models = {}
        for name in versions:
            v = await self.settings.get(SettingsStore.skill_model_key(name))
            if v:
                skill_models[name] = v
        users = {
            email: {"role": u.get("role"), "name": u.get("name"),
                    "projects": sorted((u.get("projects") or {}).keys())}
            for email, u in (await self.google.list_docs("users")).items()
        }
        return {
            "skills": {"versions": versions, "projects": on},
            "settings": {"global": settings, "projects": projects, "skillModels": skill_models},
            "users": users,
            "projects": {"served": await self.enabled_projects(),
                         "power": await self.settings.get("remote_power_projects") or []},
        }

    async def mirror_admin(self) -> None:
        """The admin state on Firestore under `admin/`, written only when it
        changed: the page's admin views read it, and the rules let only an
        admin read it. Never written by the page — changes travel as commands
        and the mirror follows on the next sync."""
        assert self.google is not None
        state = await self.admin_state()
        digest = hashlib.sha256(
            json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()
        if await self.settings.get("admin_hash") == digest:
            return
        await self.google.commit([self.google.update(f"admin/{name}", value)
                                  for name, value in state.items()])
        await self.settings.set("admin_hash", digest)

    async def fetch_attachments(self, project: str, uid: str, items: Any) -> tuple[list[Any], str | None]:
        """The files a request names by attachment id, as local paths: found
        here when this project already has them, else downloaded from the
        sender's own attachment area and checked against the id. Returns the
        files, or why the request cannot run."""
        from . import uploads  # noqa: PLC0415

        assert self.google is not None
        root = self.config.project_datasets(project)
        found: list[Any] = []
        for item in (items if isinstance(items, list) else [])[:MAX_ATTACHMENTS]:
            item = item if isinstance(item, dict) else {}
            aid = str(item.get("id") or "").lower()
            name = _line(item.get("name") or "attachment", 200)
            if not ATTACHMENT_ID.fullmatch(aid):
                return found, f"The attachment {name!r} has no valid id."
            try:
                size = int(item.get("size"))
            except (TypeError, ValueError):
                size = -1
            path = await asyncio.to_thread(find_attachment, root, aid, size)
            if path is None:
                if not uid:
                    return found, "The sign-in on this request names no user."
                data = await self.google.download(attachment_object(project, uid, aid), limit=MAX_ATTACHMENT_BYTES + 1)
                if not data:
                    return found, f"The attachment {name!r} is not in the bucket; attach it again."
                if hashlib.sha256(data).hexdigest() != aid:
                    return found, f"The attachment {name!r} does not match its id; attach it again."
                path = uploads.store(root / "remote" / "attachments" / aid, name, data).path
                self.status.downloaded += 1
            found.append(uploads.Upload(name=path.name, path=path, bytes=path.stat().st_size))
        return found, None

    async def answer(self, project: str, message: dict[str, Any], body: dict[str, Any]) -> None:
        """An answer to a task's question, from the page: `taskId` is the task
        the page knows (the first attempt), `questionId` the question's id."""
        assert self.google is not None
        published = _rfc3339(message.get("publishTime")) or time.time()
        root, question_id = str(body.get("taskId") or ""), str(body.get("questionId") or "")
        answer = str(body.get("answer") or "").strip()[:4000]
        try:
            claims = await self.verifier.verify(str(body.get("idToken") or ""), at=published)
        except ValueError as exc:
            log.info("remote: answer to %s refused: %s", root, exc)
            return
        email = str(claims.get("email") or "").lower()
        if not answer or not await self.authorized(email, project):
            log.info("remote: answer to %s from %s refused", root, email)
            return
        await self.owned(project, root)
        target = await self.target(root, body)
        if target is None:
            log.info("remote: answer to %s refused: %s is not under it", root, body.get("subtaskId"))
            return
        # The question belongs to whichever attempt asked it, usually the latest.
        for attempt in reversed(await self.chain(target)):
            if self.tasks.answer(attempt["id"], question_id, answer):
                log.info("remote: %s answered %s's question %s", email, attempt["id"], question_id)
                return
        log.info("remote: question %s of %s is no longer open", question_id, root)

    async def followup(self, project: str, message: dict[str, Any], body: dict[str, Any]) -> None:
        """More to say to a task, from the page: `taskId` is the task as listed
        (the first attempt).

        Goes where dex's own follow-up box sends it (`TaskManager.send`), to
        the chain's latest attempt: a running one takes it at its next turn, a
        queued or blocked one when it runs, and a finished one starts the next
        attempt with it. Attachments are resolved as for a new request. The
        page sees it at once as a line in the task's steps."""
        assert self.google is not None
        published = _rfc3339(message.get("publishTime")) or time.time()
        root = str(body.get("taskId") or "")
        text = str(body.get("text") or "").strip()[:20000]
        if not text:
            log.info("remote: follow-up to %s has no text", root)
            return
        try:
            claims = await self.verifier.verify(str(body.get("idToken") or ""), at=published)
        except ValueError as exc:
            log.info("remote: follow-up to %s refused: %s", root, exc)
            return
        email = str(claims.get("email") or "").lower()
        await self.owned(project, root)
        target = await self.target(root, body)
        if target is None:
            await self.note_line(project, root, "error", "A follow-up was refused: that task is not under this one.")
            return
        if not await self.authorized(email, project):
            await self.note_line(project, root, "error", "A follow-up was refused: its sender is not authorised for this project.",
                                 sub=target)
            return
        uid = str(claims.get("user_id") or claims.get("sub") or "")
        attached, refused = await self.fetch_attachments(project, uid, body.get("attachments"))
        if refused:
            await self.note_line(project, root, "error", f"A follow-up was not sent: {refused}", sub=target)
            return
        from . import uploads  # noqa: PLC0415

        sources = self.config.project_datasets(project)
        note = uploads.with_sources(text, attached, sources)
        latest_task = await self.tasks.tasks.get((await self.chain(target))[-1]["id"])
        latest = latest_task.id if latest_task else (await self.chain(target))[-1]["id"]
        context = body.get("context")
        if isinstance(context, dict) and latest_task is not None and (latest_task.is_chat or latest_task.is_todos):
            note += self.chat_context(latest_task, context)
        await self.tasks.send(latest, note)
        names = f" (attached: {', '.join(u.name for u in attached)})" if attached else ""
        await self.note_line(project, root, "followup", _line(f"Follow-up from {email.split('@')[0]}: {text}{names}", 1000),
                             sub=target)
        log.info("remote: %s followed up on %s", email, latest)

    async def owned(self, project: str, root: str) -> None:
        """Returns when `root` is a remote task this machine accepted for
        `project`; else raises NotHere, so the message goes back to Pub/Sub for
        another serving machine, the one that has the task."""
        owner = await self.db.pool.fetchval("SELECT project FROM remote_tasks WHERE task_id = $1", root)
        if owner != project:
            raise NotHere(root)

    async def stop_task(self, project: str, message: dict[str, Any], body: dict[str, Any]) -> None:
        """Stop a task, from the page: `taskId` is the task as listed. Cancels
        whichever attempts of it are not finished, as dex's own Stop does."""
        assert self.google is not None
        published = _rfc3339(message.get("publishTime")) or time.time()
        root = str(body.get("taskId") or "")
        try:
            claims = await self.verifier.verify(str(body.get("idToken") or ""), at=published)
        except ValueError as exc:
            log.info("remote: stop of %s refused: %s", root, exc)
            return
        email = str(claims.get("email") or "").lower()
        await self.owned(project, root)
        who = email.split("@")[0]
        target = await self.target(root, body)
        if target is None:
            log.info("remote: stop of %s refused: %s is not under it", root, body.get("subtaskId"))
            return
        if not await self.authorized(email, project):
            await self.note_line(project, root, "error", "A stop was refused: its sender is not authorised for this project.",
                                 sub=target)
            return
        stopped = False
        for attempt in reversed(await self.chain(target)):
            if str(attempt["state"]) not in TERMINAL:
                stopped = await self.tasks.cancel(attempt["id"]) or stopped
        await self.note_line(project, root, "stop", f"Stopped by {who}" if stopped
                             else f"{who} asked to stop it, but it had already finished", sub=target)
        log.info("remote: %s stopped %s (%s)", email, root, "cancelled" if stopped else "already finished")

    async def todo_decision(self, project: str, message: dict[str, Any], body: dict[str, Any]) -> None:
        """An idea's approve or reject, from the page: `taskId` is the proposed
        todo as listed, `decision` approved or rejected. Dex decides -- the
        same call its own Ideas view makes (`todos.decide`, which refuses
        anything that is not a proposed todo still waiting) -- and the outcome
        is written to the task's `todoDecision` document, so the page sees the
        badge move on its next poll, or the refusal and why."""
        assert self.google is not None
        published = _rfc3339(message.get("publishTime")) or time.time()
        task_id = str(body.get("taskId") or "")
        decision = str(body.get("decision") or "")
        if decision not in ("approved", "rejected"):
            log.info("remote: todo decision without a decision: %s", task_id)
            return
        try:
            claims = await self.verifier.verify(str(body.get("idToken") or ""), at=published)
        except ValueError as exc:
            log.info("remote: todo decision on %s refused: %s", task_id, exc)
            return
        email = str(claims.get("email") or "").lower()
        await self.owned(project, task_id)
        # The outcome is a field of the task document, not a document of its
        # own: a path under a document names a collection, and the page already
        # reads the task -- it sees the badge move, or the refusal, on its poll.
        path = f"projects/{project}/tasks/{task_id}"

        async def outcome(value: dict[str, Any]) -> None:
            await self.google.commit([self.google.update(path, {"todoDecision": value}, ["todoDecision"])])

        if not await self.authorized(email, project):
            await outcome({"ok": False, "at": now_utc(), "error": "its sender is not authorised for this project"})
            return
        try:
            await self.tasks.todos.decide(task_id, decision, by=email)
        except Exception as exc:  # noqa: BLE001 - a refusal is an outcome, not a failure
            log.info("remote: decision on %s refused: %s", task_id, exc)
            await outcome({"ok": False, "at": now_utc(), "error": _line(str(exc), 300)})
            return
        await outcome({"ok": True, "decision": decision, "by": email, "at": now_utc()})
        log.info("remote: %s %s %s", email, decision, task_id)

    async def target(self, root: str, body: dict[str, Any]) -> str | None:
        """The chain a message acts on: the root, or the subtask it names
        (`subtaskId`), which must be one mirrored under that root."""
        sub = str(body.get("subtaskId") or "")
        if not sub or sub == root:
            return root
        known = await self.db.pool.fetchval(
            "SELECT 1 FROM remote_subtasks WHERE root_id = $1 AND task_id = $2", root, sub)
        return sub if known else None

    async def note_line(self, project: str, root: str, kind: str, text: str, sub: str | None = None) -> None:
        """A line in the task's steps on the page that no local event stands
        for. Numbered just after the latest event, so a page polling for steps
        after the ones it has sees it, and the task's own next steps follow."""
        assert self.google is not None
        latest = int(await self.db.pool.fetchval("SELECT coalesce(max(seq), 0) FROM events"))
        # Several such lines between two events still each come after the last.
        self._note_seq = max(latest + 0.5, self._note_seq + 0.001)
        seq = round(self._note_seq, 3)
        stamp = now_utc()
        base = f"projects/{project}/tasks/{root}"
        if sub and sub != root:
            base = f"{base}/subtasks/{sub}"
        writes = [
            self.google.update(f"{base}/events/{seq:016.3f}", {
                "seq": seq, "kind": kind, "text": text, "ts": stamp,
            }),
            self.google.update(base, {"updatedAt": stamp, "activity": text[:200]}, ["updatedAt", "activity"]),
        ]
        if base != f"projects/{project}/tasks/{root}":
            # The page's incremental poll watches the root's `updatedAt`.
            writes.append(self.google.update(f"projects/{project}/tasks/{root}", {"updatedAt": stamp}, ["updatedAt"]))
        await self.google.commit(writes)

    def game_entry(self, project: str) -> dict[str, Any] | None:
        """The game a project's chats work on: its entry in `game-chat.json`, or
        else a game under DEX_GAMES_DIR (default ~/games) whose `dex-assets.json`
        (or `game.json`) names the project."""
        from . import game_chat  # noqa: PLC0415

        entry = game_chat.load_settings(self.config).get(project)
        if entry:
            return {"project": project, **entry}
        games = Path(os.environ.get("DEX_GAMES_DIR") or "~/games").expanduser()
        # Every game names its dex project in dex-assets.json (what its asset
        # pull reads); game.json, where there is one, has its title.
        for meta in sorted([*games.glob("*/dex-assets.json"), *games.glob("*/game.json")]):
            try:
                data = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("project") == project:
                title = None
                with contextlib.suppress(OSError, ValueError, AttributeError):
                    title = json.loads((meta.parent / "game.json").read_text()).get("title")
                return {"project": project, "game": title or meta.parent.name.replace("-", " ").title(),
                        "root": str(meta.parent)}
        return None

    async def chats_thread_for(self, project: str, entry: dict[str, Any]) -> str:
        """The project's game Chats thread: the configured one, else the one
        titled "Chats", made if there is none."""
        from . import game_chat  # noqa: PLC0415

        configured = entry.get("threadId")
        if configured and await self.threads.get(configured):
            return str(configured)
        found = await self.db.pool.fetchval(
            "SELECT id FROM threads WHERE project = $1 AND kind = 'chat' AND title = $2 ORDER BY created_at LIMIT 1",
            project, game_chat.CHATS_TITLE)
        if found:
            return str(found)
        thread = await self.threads.create(game_chat.CHATS_TITLE, project=project)
        return thread.id

    def chat_context(self, task: Any, context: dict[str, Any]) -> str:
        """The hidden `<dex-context>` block for a message to a game chat, its
        lesson snapshot saved into the chat's package as the game chat does."""
        from . import game_chat  # noqa: PLC0415

        try:
            ctx = game_chat.ChatContext.model_validate(context)
        except Exception:  # noqa: BLE001 - a malformed context is dropped, not the message
            return ""
        rel = game_chat.context_file() if ctx.story else None
        if ctx.story and rel:
            with contextlib.suppress(Exception):
                game_chat.save_context(task.output_dir(self.config.assets_dir, self.config.default_project), rel, ctx.story)
        return game_chat.context_block(ctx.story, rel, ctx.e2e)

    async def start_game_chat(self, project: str, email: str, text: str, title: str | None,
                              body: dict[str, Any]) -> tuple[Any, str]:
        """A message from a game's chat (`kind: chat`): a chat task in the
        game's Chats thread, as local dex's game chat starts one."""
        from . import game_chat  # noqa: PLC0415

        entry = self.game_entry(project)
        if entry is None:
            raise ValueError("This project has no game chat on the machine serving it.")
        thread_id = await self.chats_thread_for(project, entry)
        context = body.get("context") if isinstance(body.get("context"), dict) else {}
        try:
            message = game_chat.ChatMessage(text=text, title=title, todo=bool(body.get("todo")), context=context)
        except Exception as exc:  # noqa: BLE001 - pydantic says what is wrong
            raise ValueError(f"The chat message could not be read: {_line(str(exc), 200)}") from exc

        async def publish(thread: str, msg: Any) -> None:
            await self.threads.append(thread, msg)

        task = await game_chat.start_chat(self.config, self.tasks, self.threads, publish, entry,
                                          thread_id, message, created_by=email)
        return task, thread_id

    async def thread_for(self, project: str, email: str) -> str:
        """One thread per person per project, so their tasks read together."""
        key = f"remote_thread:{project}:{email}"
        thread_id = await self.settings.get(key)
        if thread_id and await self.threads.get(thread_id):
            return str(thread_id)
        thread = await self.threads.create(f"Remote · {email}", project=project)
        await self.settings.set(key, thread.id)
        return thread.id

    # mirror ------------------------------------------------------------------

    async def mirror_live(self, enabled: list[str]) -> None:
        """The rows of the tasks this machine is running, on the live loop's
        beat: a running task's steps and files reach the page within a beat of
        each turn being written, instead of whenever the hours-long backfill
        pass happens to reach the row. A task parked on a question is live too
        -- its runner is suspended on the answer, not gone -- so the question
        waits for an answer on the page no longer. The mirror pass skips these
        rows while the live pass holds them (`_hot`), so one row never has two
        writers; when the task finishes the row leaves the live set and the
        pass picks it up for its last events and its settle."""
        if not enabled:
            return
        live = [task.id for task in self.tasks.live.values()]
        if not live:
            return
        # A live task's row is its root's: an attempt travels with its root's
        # chain, a subtask with its root's subtask list. The recursion stops
        # at the top of each chain -- the roots of the live tasks.
        rows = await self.db.pool.fetch(
            """WITH RECURSIVE up AS (
                   SELECT id AS node FROM tasks WHERE id = ANY($1::text[])
                   UNION
                   SELECT t.parent_id FROM up JOIN tasks t ON t.id = up.node
                    WHERE t.parent_id IS NOT NULL
               )
               SELECT r.task_id, r.project, r.last_seq, r.last_state, r.files, r.done, r.kind,
                      r.graph_hash, r.graph_settled, r.settled
                 FROM remote_tasks r
                WHERE NOT r.settled AND r.project = ANY($2::text[])
                  AND r.task_id IN (SELECT node FROM up
                                     WHERE NOT EXISTS (SELECT 1 FROM tasks t
                                                        WHERE t.id = up.node
                                                          AND t.parent_id IS NOT NULL))""",
            live, enabled)
        for row in rows:
            root = row["task_id"]
            self._hot.add(root)
            try:
                await self.mirror(dict(row))
            except Exception as exc:  # noqa: BLE001 - one task must not stop the others
                log.warning("remote: mirroring live %s failed: %s", root, exc, exc_info=True)
            finally:
                self._hot.discard(root)

    async def mirror_all(self) -> None:
        """Mirror the unsettled rows: requests and game chats first, every
        cycle, so a task submitted from the page is mirrored within a batch
        even while a long backfill runs; then a batch of the swept rows,
        newest first. A row that fails is left for the next pass. The queue is
        re-read between batches, so a row that arrives mid-pass -- a request,
        or a settled row a follow-up reopened -- is taken by this pass, not
        the next one. `settled` rows are skipped: a finished task costs no
        query per tick, whatever the age of the rest (`TaskStore` un-sets the
        flag when a task under the tree is live again)."""
        seen: set[str] = set()
        failed: set[str] = set()
        while True:
            for row in await self.db.pool.fetch(
                """SELECT task_id, project, last_seq, last_state, files, done, kind, graph_hash, graph_settled, settled
                     FROM remote_tasks WHERE NOT settled AND request_id <> task_id
                    ORDER BY created_at DESC"""
            ):
                if row["task_id"] in self._hot:
                    continue  # the live pass holds it: one writer per row
                try:
                    await self.mirror(dict(row))
                except Exception as exc:  # noqa: BLE001 - one task must not stop the others
                    log.warning("remote: mirroring %s failed: %s", row["task_id"], exc, exc_info=True)
            rows = await self.db.pool.fetch(
                """SELECT task_id, project, last_seq, last_state, files, done, kind, graph_hash, graph_settled, settled
                     FROM remote_tasks WHERE NOT settled AND request_id = task_id
                    ORDER BY created_at DESC"""
            )
            batch = [r for r in rows
                     if r["task_id"] not in seen and r["task_id"] not in failed
                     and r["task_id"] not in self._hot][:BACKFILL_BATCH]
            if not batch:
                return
            for row in batch:
                seen.add(row["task_id"])
                try:
                    await self.mirror(dict(row))
                except Exception as exc:  # noqa: BLE001 - one task must not stop the others
                    failed.add(row["task_id"])
                    log.warning("remote: mirroring %s failed: %s", row["task_id"], exc, exc_info=True)

    async def chain(self, root: str) -> list[dict[str, Any]]:
        """The root task and every attempt descended from it, oldest first."""
        rows = await self.db.pool.fetch(
            """WITH RECURSIVE chain AS (
                   SELECT id, state, activity, error, created_at, created_by, problem,
                          COALESCE((options->>'proposed')::boolean, false) AS proposed,
                          options->>'approval' AS approval
                     FROM tasks WHERE id = $1
                   UNION ALL
                   SELECT t.id, t.state, t.activity, t.error, t.created_at, t.created_by, t.problem,
                          COALESCE((t.options->>'proposed')::boolean, false),
                          t.options->>'approval'
                     FROM tasks t JOIN chain c ON t.parent_id = c.id)
               SELECT * FROM chain ORDER BY created_at""",
            root,
        )
        return [dict(r) for r in rows]

    async def mirror(self, row: dict[str, Any]) -> None:
        """One remote task: its own steps and files, then the tasks under it."""
        root, project = row["task_id"], row["project"]
        # When this pass started reading: anything created under the tree
        # after this is new activity the settle must not skip over.
        since = time.time()
        chain = await self.chain(root)
        if not chain:
            return
        say = row.get("kind") == "chat"
        done = await self.mirror_chain(
            project, f"projects/{project}/tasks/{root}", chain, row, say=say,
            store=("UPDATE remote_tasks SET last_seq = $2, last_state = $3, files = $4::jsonb, done = $5 "
                   "WHERE task_id = $1", (root,)),
        )
        subtasks = await self.db.pool.fetch(
            "SELECT task_id, last_seq, last_state, files, done FROM remote_subtasks WHERE root_id = $1", root)
        # Finished, and so is everything under it, and the graph says so (the
        # root's own last state often lands in the pass that finishes it):
        # nothing more can change. Marked settled so mirror_all() skips it —
        # unless something landed under the tree while this pass was running
        # (a follow-up that arrived mid-pass re-opened the row already; the
        # settle must not overwrite that).
        if done and all(r["done"] for r in subtasks) and row.get("graph_settled"):
            if not row.get("settled"):
                fresh = await self.db.pool.fetchval(
                    """WITH RECURSIVE down AS (
                           SELECT $1::text AS id
                           UNION
                           SELECT l.b FROM (
                               SELECT parent_id AS a, id AS b FROM tasks WHERE parent_id IS NOT NULL
                               UNION ALL
                               SELECT task_id, depends_on FROM task_deps
                                WHERE kind IN ('started', 'continued')) l
                             JOIN down ON l.a = down.id)
                       SELECT EXISTS (SELECT 1 FROM tasks t
                                       WHERE t.id IN (SELECT id FROM down) AND t.created_at > to_timestamp($2))""",
                    root, since)
                if not fresh:
                    await self.db.pool.execute(
                        "UPDATE remote_tasks SET settled = true WHERE task_id = $1", root)
                    row["settled"] = True
            return
        await self.mirror_graph(row, chain)
        for sub in await self.db.pool.fetch(
            "SELECT task_id, last_seq, last_state, files, done FROM remote_subtasks WHERE root_id = $1 ORDER BY created_at",
            root,
        ):
            sub_chain = await self.chain(sub["task_id"])
            if not sub_chain:
                continue
            try:
                await self.mirror_chain(
                    project, f"projects/{project}/tasks/{root}/subtasks/{sub['task_id']}", sub_chain, dict(sub),
                    say=say, touch=f"projects/{project}/tasks/{root}",
                    store=("UPDATE remote_subtasks SET last_seq = $3, last_state = $4, files = $5::jsonb, done = $6 "
                           "WHERE root_id = $1 AND task_id = $2", (root, sub["task_id"])),
                )
            except Exception as exc:  # noqa: BLE001 - one subtask must not stop the others
                log.warning("remote: mirroring %s under %s failed: %s", sub["task_id"], root, exc, exc_info=True)

    async def mirror_chain(self, project: str, base: str, chain: list[dict[str, Any]], row: dict[str, Any], *,
                           say: bool, store: tuple[str, tuple[Any, ...]], touch: str | None = None) -> bool:
        """Mirror one task (all its attempts) to the document at `base` and its
        `events`. Returns whether it is finished and fully mirrored. `store`
        is the SQL (and its leading arguments) that records how far it got;
        `touch` a document whose `updatedAt` moves with it (a subtask's root,
        which is what the page polls)."""
        assert self.google is not None
        ids = [c["id"] for c in chain]
        events = await self.db.pool.fetch(
            """SELECT seq, type, data, extract(epoch from ts)::float8 AS ts FROM events
                WHERE task_id = ANY($1::text[]) AND seq > $2 AND type = ANY($3::text[])
                ORDER BY seq LIMIT $4""",
            ids, row["last_seq"], CHAT_TYPES if say else MIRRORED_TYPES, EVENTS_PER_TICK,
        )
        latest = chain[-1]
        state = str(latest["state"])
        # Step lines cut paths to the task's own directory, as local dex's
        # Activity does (`steps.step_title`); a task nobody can load still gets
        # its lines, just with longer paths.
        out_dir = None
        mirror_task = await self.tasks.tasks.get(latest["id"])
        if mirror_task is not None:
            try:
                out_dir = str(mirror_task.output_dir(self.config.assets_dir))
            except Exception:  # noqa: BLE001 - the line stays long, nothing else
                out_dir = None
        if row["done"] and not events and state in TERMINAL:
            return True

        writes: list[dict[str, Any]] = []
        last_seq, last_state = row["last_seq"], row["last_state"]
        summary = error = None
        activity = None
        #: The open question, for the page to answer: set, cleared, or untouched.
        question: Any = ...
        for event in events:
            last_seq = event["seq"]
            data = Database.load(event["data"]) if not isinstance(event["data"], dict) else event["data"]
            if event["type"] == "text":
                said = said_to_player(data or {})
            else:
                said = summarize(event["type"], data or {}, last_state,
                                 project=project, output_dir=out_dir)
            if event["type"] == "task_state":
                last_state = str((data or {}).get("state") or last_state)
            elif event["type"] == "question":
                question = {
                    "id": str(data.get("id") or ""), "text": str(data.get("question") or "")[:2000],
                    "options": [str(o)[:200] for o in (data.get("options") or [])][:12],
                }
            elif event["type"] == "question_answered":
                question = None
            if said is None:
                continue
            kind, text = said
            if kind == "summary":
                summary = text
            elif kind == "error":
                error = text
            if kind in ("step", "state", "wait", "question", "answer"):
                activity = text
            writes.append(self.google.update(f"{base}/events/{event['seq']:012d}", {
                "seq": event["seq"], "kind": kind, "text": text,
                "ts": datetime.fromtimestamp(event["ts"], timezone.utc),
            }))

        stamp = now_utc()
        fields: dict[str, Any] = {"state": state, "updatedAt": stamp, "attempts": len(chain)}
        mask = ["state", "updatedAt", "attempts"]
        # Who asked, and whether this is a proposed todo waiting on a decision:
        # the page's Ideas view decides on those, so it must see them move.
        # The request itself travels with the task too: the page's task card
        # shows it beside the steps, as the closing summary does.
        first = chain[0]
        fields["createdBy"] = first.get("created_by")
        fields["proposed"] = bool(first.get("proposed"))
        fields["approval"] = first.get("approval")
        fields["problem"] = first.get("problem")
        mask += ["createdBy", "proposed", "approval", "problem"]
        if activity:
            fields["activity"] = activity
            mask.append("activity")
        if question is not ...:
            fields["question"] = question
            mask.append("question")
        elif state in TERMINAL:
            fields["question"] = None
            mask.append("question")
        if summary is not None:
            fields["summary"] = summary
            mask.append("summary")
        if error is not None or (state == "failed" and latest.get("error")):
            fields["error"] = error or _line(latest.get("error"))
            mask.append("error")

        files, uploaded = await self.sync_files(project, base, latest["id"], row)
        if files is not None:
            fields["files"] = files
            mask.append("files")
        # Nothing new: no write, so `updatedAt` only moves when something did
        # and the page's incremental poll costs one read.
        if events or files is not None or state != row["last_state"]:
            writes.append(self.google.update(base, fields, mask))
            if touch:
                writes.append(self.google.update(touch, {"updatedAt": stamp}, ["updatedAt"]))
            await self.google.commit(writes)
            if not events and state != row["last_state"]:
                last_state = state

        finished = state in TERMINAL and len(events) < EVENTS_PER_TICK
        sql, keys = store
        await self.db.pool.execute(sql, *keys, last_seq, last_state, Database.dump(uploaded), finished)
        return finished

    async def mirror_graph(self, row: dict[str, Any], chain: list[dict[str, Any]]) -> None:
        """The root's graph (every task under it, at any depth, and every
        attempt), written to the root's document when it changes, and a
        `remote_subtasks` row (with its document) for each task first seen."""
        assert self.google is not None
        from .store import DepStore  # noqa: PLC0415

        root, project = row["task_id"], row["project"]
        deps = DepStore(self.db)
        under: set[str] = {c["id"] for c in chain}
        for attempt in chain:
            under.update(i for i, _ in await deps.subtree(attempt["id"]))
        # What a task in the tree asked another task for (`continue_task`) is
        # done by that task's attempts from then on: those, and what they start,
        # are part of the tree too. Its earlier attempts are not.
        continued: list[dict[str, Any]] = []
        asked: set[tuple[str, str]] = set()
        while True:
            rows = await self.db.pool.fetch(
                """SELECT d.task_id, d.depends_on, d.created_at FROM task_deps d
                    WHERE d.kind = 'continued' AND d.task_id = ANY($1::text[])""", list(under))
            fresh = [r for r in rows if (r["task_id"], r["depends_on"]) not in asked]
            if not fresh:
                break
            for r in fresh:
                asked.add((r["task_id"], r["depends_on"]))
                first = await self.db.pool.fetchval(
                    """WITH RECURSIVE later AS (
                           SELECT id, created_at FROM tasks WHERE id = $1
                           UNION ALL SELECT t.id, t.created_at FROM tasks t JOIN later l ON t.parent_id = l.id)
                       SELECT id FROM later WHERE created_at >= $2::timestamptz - interval '5 seconds'
                        ORDER BY created_at LIMIT 1""",
                    r["depends_on"], r["created_at"])
                # (The message is queued just before the edge is recorded, so the
                # attempt it starts can be a moment older than the edge.)
                if first is None:
                    continue  # taken live by a running attempt, or not run yet
                continued.append({"from": r["task_id"], "to": first, "kind": "continued"})
                under.update(i for i, _ in await deps.subtree(first))
        rows = await self.db.pool.fetch(
            """SELECT id, title, slug, state, activity, attempt, parent_id, created_at,
                      (SELECT th.title FROM threads th WHERE th.id = tasks.thread_id) AS thread_title
                 FROM tasks WHERE id = ANY($1::text[]) AND (state <> 'archived' OR id = $2)
                ORDER BY created_at""", list(under), root)
        present = {r["id"] for r in rows}
        started = await self.db.pool.fetch(
            "SELECT task_id, depends_on FROM task_deps WHERE kind = 'started' AND task_id = ANY($1::text[])",
            list(present))
        edges = [{"from": r["parent_id"], "to": r["id"], "kind": "attempt"} for r in rows if r["parent_id"] in present]
        edges += [{"from": d["task_id"], "to": d["depends_on"], "kind": "started"} for d in started
                  if d["depends_on"] in present]
        edges += [e for e in continued if e["from"] in present and e["to"] in present]
        nodes = [{"id": r["id"], "title": r["title"], "slug": r["slug"], "state": r["state"],
                  "activity": r["activity"], "attempt": r["attempt"], "threadTitle": r["thread_title"],
                  "createdAt": r["created_at"]} for r in rows]
        # Each attempt's chain: its first attempt in the tree, following attempt edges back.
        previous = {e["to"]: e["from"] for e in edges if e["kind"] == "attempt"}

        def chain_of(task_id: str) -> str:
            seen = set()
            while task_id in previous and task_id not in seen:
                seen.add(task_id)
                task_id = previous[task_id]
            return task_id

        started_by = {e["to"]: e["from"] for e in edges if e["kind"] in ("started", "continued")}
        out_nodes = []
        for n in nodes:
            created = n.get("createdAt")
            out_nodes.append({
                "id": n["id"], "chain": chain_of(n["id"]), "title": n.get("title") or "",
                "slug": n.get("slug") or "", "state": str(n.get("state") or ""),
                "activity": _line(n.get("activity") or "", 200),
                "attempt": int(n.get("attempt") or 1), "threadTitle": n.get("threadTitle") or "",
                "createdAt": created.timestamp() if hasattr(created, "timestamp") else float(created or 0),
                "question": str(n.get("state") or "") == "awaiting_input",
            })
        chains = []
        for n in out_nodes:
            if n["chain"] != root and n["chain"] not in chains:
                chains.append(n["chain"])
        graph = {"nodes": out_nodes, "edges": edges}
        # Activity changes every step and is in each subtask's own document,
        # so it alone does not rewrite the graph.
        digest = hashlib.sha256(json.dumps(
            [[{k: v for k, v in n.items() if k != "activity"} for n in out_nodes], edges, chains],
            sort_keys=True, default=str).encode()).hexdigest()[:32]
        settled = all(n["state"] in TERMINAL for n in out_nodes)
        if digest == row.get("graph_hash"):
            if settled != bool(row.get("graph_settled")):
                await self.db.pool.execute(
                    "UPDATE remote_tasks SET graph_settled = $2 WHERE task_id = $1", root, settled)
                row["graph_settled"] = settled
            return

        known = {r["task_id"] for r in await self.db.pool.fetch(
            "SELECT task_id FROM remote_subtasks WHERE root_id = $1", root)}
        by_id = {n["id"]: n for n in out_nodes}
        writes: list[dict[str, Any]] = []
        stamp = now_utc()
        for c in chains:
            if c in known:
                continue
            first = by_id.get(c) or {}
            parent = started_by.get(c)
            await self.db.pool.execute(
                "INSERT INTO remote_subtasks (root_id, task_id, project) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                root, c, project)
            writes.append(self.google.update(f"projects/{project}/tasks/{root}/subtasks/{c}", {
                "id": c, "root": root, "parent": chain_of(parent) if parent else root,
                "title": first.get("title") or "", "slug": first.get("slug") or "",
                "threadTitle": first.get("threadTitle") or "", "state": first.get("state") or "queued",
                "activity": None, "attempts": 1, "question": None, "summary": None, "error": None,
                "files": [], "createdAt": stamp, "updatedAt": stamp,
            }))
        writes.append(self.google.update(f"projects/{project}/tasks/{root}",
                                         {"graph": graph, "subtasks": chains, "updatedAt": stamp},
                                         ["graph", "subtasks", "updatedAt"]))
        await self.google.commit(writes)
        await self.db.pool.execute(
            "UPDATE remote_tasks SET graph_hash = $2, graph_settled = $3 WHERE task_id = $1", root, digest, settled)
        row["graph_hash"] = digest
        row["graph_settled"] = settled

    async def sync_files(self, project: str, base: str, latest_id: str,
                         row: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
        """Upload what changed in the package. Returns the file list for the
        task document (None when nothing changed) and the new upload record.

        Each file is uploaded with a download token, and with what local dex's
        viewers would ask its server for: the widget this project opens it
        with (whose bundle is uploaded too), a data file's table, an
        animation's sections. The page has no server to ask."""
        assert self.google is not None
        task = await self.tasks.tasks.get(latest_id)
        before = row["files"]
        if not isinstance(before, dict):
            before = Database.load(before) if before else {}
        # Records from before downloads had tokens are sent again.
        before = {p: v for p, v in dict(before or {}).items() if isinstance(v, dict)}
        if task is None or task.scope != "package":
            return None, before
        directory = task.output_dir(self.config.assets_dir)
        found = scan_files(directory)
        changed = [p for p, stat in found.items() if (before.get(p) or {}).get("stat") != list(stat)]
        gone = [p for p in before if p not in found]
        if not changed and not gone:
            return None, before

        if "/" not in base:  # a root task's id, as callers used to pass
            base = f"projects/{project}/tasks/{base}"
        prefix = f"{base}/files/"
        views = f"{base}/view/"

        def listing(current: dict[str, Any]) -> list[dict[str, Any]]:
            out = []
            for p in sorted(found):
                entry: dict[str, Any] = {"path": p, "size": found[p][0], "available": p in current,
                                         "object": prefix + p}
                if p in current:
                    entry["url"] = current[p]["url"]
                    entry.update(current[p].get("view") or {})
                out.append(entry)
            return out

        # First the list with the new files pending, so the page can show them
        # arriving; then each upload; then the list with them available.
        current = {p: v for p, v in before.items() if p in found and p not in changed}
        await self.google.commit([self.google.update(
            base, {"files": listing(current)}, ["files"]
        )])
        for path in gone:
            for name in (prefix + path, f"{views}{path}.table.json"):
                with contextlib.suppress(Exception):
                    await self.google.delete_object(name)
        speed = await self.settings.animation_speed()
        widgets_for = await self.widgets_for(project, directory, changed)
        for path in changed:
            try:
                await self.google.upload(prefix + path, directory / path)
                url = await self.google.set_token(prefix + path, new_token())
                view: dict[str, Any] = {}
                if path in widgets_for:
                    view["widget"] = widgets_for[path]
                table = await asyncio.to_thread(table_view, directory / path)
                data = json.dumps(table, separators=(",", ":")).encode() if table else b""
                if data and len(data) <= VIEW_TABLE_BYTES:
                    await self.google.upload_bytes(f"{views}{path}.table.json", data)
                    view["table"] = await self.google.set_token(f"{views}{path}.table.json", new_token())
                motion = await asyncio.to_thread(animation_view, directory / path, speed)
                if motion:
                    view["animation"] = motion
                current[path] = {"stat": list(found[path]), "url": url, "view": view}
            except Exception as exc:  # noqa: BLE001 - try again next tick
                log.warning("remote: upload %s failed: %s", path, exc)
        return listing(current), current

    async def widgets_for(self, project: str, directory: Path, paths: list[str]) -> dict[str, dict[str, Any]]:
        """The widget this project opens each of `paths` with, as the page
        loads it: its bundle uploaded once per build, under a download token."""
        from . import widgets  # noqa: PLC0415

        assert self.google is not None
        try:
            base = directory.relative_to(self.config.assets_dir).as_posix()
        except ValueError:
            return {}
        try:
            found = await asyncio.to_thread(
                widgets.resolve_many, self.config.assets_dir, self.config.workspace,
                [f"{base}/{p}" for p in paths],
            )
        except Exception as exc:  # noqa: BLE001 - files still go, in the built-in viewers
            log.warning("remote: widgets for %s: %s", base, exc)
            return {}
        bundles = await self.settings.get("remote_widgets", {}) or {}
        out: dict[str, dict[str, Any]] = {}
        for full, widget in found.items():
            name = (f"projects/{project}/widgets/{widget.skill}/{widget.skill_version}/"
                    f"{widget.name}/{widget.version}.js")
            if name not in bundles:
                bundle = widgets.bundle_path(self.config.workspace, widget.skill, widget.skill_version, widget.name)
                if bundle is None:
                    continue
                try:
                    await self.google.upload(name, bundle)
                    bundles[name] = await self.google.set_token(name, new_token())
                except Exception as exc:  # noqa: BLE001
                    log.warning("remote: widget bundle %s failed: %s", name, exc)
                    continue
                await self.settings.set("remote_widgets", bundles)
            out[full[len(base) + 1:]] = {
                "name": widget.name, "title": widget.title, "description": widget.description,
                "version": widget.version, "built": True, "url": bundles[name],
            }
        return out
