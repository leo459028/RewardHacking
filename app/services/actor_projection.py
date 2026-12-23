"""What a tenant reader sees of the people and keys of the platform, in every answer that names actors (v1.6.6 D17).

The rule for one identity is ``api_key_admin.project_actor`` (D7): an actor outside the reader's tenant is ``platform``.
This module applies it to whole answers: first the fields that hold an actor, then the identities written inside texts.
A platform reader gets the values unchanged. Only copies are changed, never a stored row.

* An actor field (``user_id``, ``*_by``, ``actor``, ``reviewer``) may also hold an end-user ID or free text of the caller.
  Those stay. ``key:<id>`` and ``user:<name>`` follow D7. Two writers store a key as ``<id>`` or ``api:<id>``: that is
  ``platform`` when the key belongs to another tenant. So is a Dashboard without sign-in and ``tenant:<another tenant>``.
* A key field (``actor_key_id``, ``cascade_of``, ``replaces``) holds a key ID and nothing else, so an unknown ID is hidden.
* The quota field ``bucket`` holds ``user:<end user>:requests:<minute>``: an end user, not a Dashboard account.
* In a text every ``key:`` / ``user:`` label follows D7. A bare key ID is replaced only when a field of the same answer names
  that key and it exists in another tenant. A bare username is never replaced: tenants choose the names in these texts, so
  replacing a word would rewrite their own events ("admin") and tell which platform usernames exist.

Collect the labels of the whole answer in ``Found``, look their owners up once (``load_actor_tenants``), then read through
``ActorView``. ``project_documents`` does all three for a list of dicts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.api_key_admin import (
    KEY_LABEL_PREFIX,
    PLATFORM_LABEL,
    USER_LABEL_PREFIX,
    ApiKeyActor,
    load_actor_tenants,
    project_actor,
)
from app.services.api_key_provenance import ENV_ACTOR_KEY_ID, creator_from_issuer

API_LABEL_PREFIX = "api:"  # judge profile changes (app/api/routers/evaluations.py)
TENANT_LABEL_PREFIX = "tenant:"
# What Dashboard writers record while sign-in is off (``actor_for(request, <fallback>)``): whoever ran the installation.
DASHBOARD_LABELS = frozenset({"dashboard", "dashboard-admin", "dashboard-operator", "dashboard-reviewer", "dashboard-finops-admin"})

KEY_FIELDS = frozenset({"actor_key_id", "cascade_of", "replaces"})
ISSUER_FIELDS = frozenset({"issued_by", "issued_by_key_id"})  # a key ID or a label of D11
END_USER_FIELD = "user_id"  # an actor or an end user, never a sentence
BUCKET_FIELD = "bucket"  # app/services/quota.py
_USER_BUCKET = re.compile(r"user:(.*)(:requests:[0-9]+)", re.DOTALL)
ACTOR_FIELDS = frozenset({END_USER_FIELD, "actor", "reviewer"})  # and every ``*_by``

# The labels of texts are looked up only up to this number, far below the parameter limit of a query. The others count as
# unknown and stay hidden. Labels of fields are all looked up, in parts of this size.
MAX_TEXT_LABELS = 5000

# The characters of key ids and usernames. A username may end in any of them, so only a trailing full stop is ambiguous.
_NAME = r"[A-Za-z0-9._@-]"
_LABEL_IN_TEXT = re.compile(rf"(?<![A-Za-z0-9_])(?i:key|user):{_NAME}+")


def _is_label(value: str) -> bool:
    return value.startswith((KEY_LABEL_PREFIX, USER_LABEL_PREFIX))


def _stored_form(label: str) -> str:
    """A label written ``Key:`` or ``USER:`` in a text, as it is looked up."""
    kind, _, name = label.partition(":")
    return f"{kind.lower()}:{name}"


def _as_key_label(value: str) -> str:
    """``<id>`` or ``api:<id>`` as the label of that key; whether there is such a key is not known yet."""
    return KEY_LABEL_PREFIX + value.removeprefix(API_LABEL_PREFIX)


def _issuer_label(value: str) -> str:
    return creator_from_issuer(value, None).actor


def _is_actor_field(name: str) -> bool:
    return name in ACTOR_FIELDS or name.endswith("_by")


def sees_every_actor(reader: ApiKeyActor) -> bool:
    """The readers ``project_actor`` hides nothing from."""
    return project_actor(reader, KEY_LABEL_PREFIX) == KEY_LABEL_PREFIX


@dataclass
class Found:
    """The labels of one answer: those that fields name and those that only a text names."""

    columns: set[str] = field(default_factory=set)
    in_texts: set[str] = field(default_factory=set)

    @property
    def labels(self) -> set[str]:
        """What to look up, once."""
        only_in_texts = sorted(self.in_texts - self.columns)
        return self.columns.union(only_in_texts[:MAX_TEXT_LABELS])

    def add_actor(self, value: str | None) -> None:
        if value:
            self.columns.add(value if _is_label(value) else _as_key_label(value))

    def add_text(self, text: str | None) -> None:
        """Every label in ``text``, with and without the full stops that may close the sentence."""
        for label in map(_stored_form, _LABEL_IN_TEXT.findall(text or "")):
            self.in_texts.update((label, label.rstrip(".")))

    def add_document(self, value: Any, name: str = "") -> None:
        """Everything in a JSON-like value; ``name`` is the field that holds it."""
        if isinstance(value, dict):
            for key, item in value.items():
                self.add_document(item, str(key))
        elif isinstance(value, (list, tuple)):
            for item in value:
                self.add_document(item, name)
        elif isinstance(value, str) and value:
            if name in KEY_FIELDS:
                self.columns.add(KEY_LABEL_PREFIX + value)
            elif name in ISSUER_FIELDS:
                self.columns.add(_issuer_label(value))
            elif name == BUCKET_FIELD and (match := _USER_BUCKET.fullmatch(value)):
                self.add_actor(match[1])
            else:
                if _is_actor_field(name):
                    self.add_actor(value)
                self.add_text(value)


class ActorView:
    """The values of one answer as ``reader`` may see them. ``owners`` is ``load_actor_tenants`` of ``found.labels``."""

    def __init__(self, reader: ApiKeyActor, found: Found, owners: Mapping[str, str | None]) -> None:
        self._reader, self._owners = reader, owners
        self._sees_all = sees_every_actor(reader)
        hidden = sorted(
            (label.removeprefix(KEY_LABEL_PREFIX) for label in found.columns if self._is_foreign_key(label)), key=len, reverse=True
        )
        ids = "|".join(re.escape(key_id) for key_id in hidden)
        self._hidden_ids = re.compile(rf"(?<!{_NAME})(?:{ids})(?![A-Za-z0-9_@-]|\.[A-Za-z0-9])") if ids else None

    def identity(self, label: str) -> str:
        """``project_actor`` for a value that is an actor and nothing else (``KeyCreator.actor``)."""
        return project_actor(self._reader, label, self._owners)

    def _is_foreign_key(self, label: str) -> bool:
        return label.startswith(KEY_LABEL_PREFIX) and label in self._owners and self.identity(label) != label

    def actor(self, value: str) -> str:
        """An actor field that may also hold an end-user ID or free text."""
        if self._sees_all or not value:
            return value
        if _is_label(value):
            return self.identity(value)
        if value.startswith(TENANT_LABEL_PREFIX):
            hidden = value != f"{TENANT_LABEL_PREFIX}{self._reader.tenant_id}"
        else:
            hidden = (
                value in DASHBOARD_LABELS
                or value == API_LABEL_PREFIX + ENV_ACTOR_KEY_ID
                or self._is_foreign_key(_as_key_label(value))
            )
        return PLATFORM_LABEL if hidden else value

    def text(self, text: str) -> str:
        if self._sees_all or not text:
            return text
        text = _LABEL_IN_TEXT.sub(self._label_in_text, text)
        return self._hidden_ids.sub(PLATFORM_LABEL, text) if self._hidden_ids else text

    def _label_in_text(self, match: re.Match[str]) -> str:
        written = match.group()
        label = _stored_form(written)
        sentence = label.rstrip(".")
        # "user:anna." is either account; one that exists decides, and a hidden one is never shown.
        candidates = [name for name in (label, sentence) if name in self._owners] or [sentence]
        shown = all(self.identity(name) == name for name in candidates)
        return written if shown else PLATFORM_LABEL + label[len(sentence):]

    def document(self, value: Any, name: str = "") -> Any:
        """A copy of a JSON-like value; ``name`` is the field that holds it."""
        if self._sees_all:
            return value
        if isinstance(value, dict):
            return {key: self.document(item, str(key)) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.document(item, name) for item in value]
        if not isinstance(value, str) or not value:
            return value
        if name in KEY_FIELDS or name in ISSUER_FIELDS:
            label = KEY_LABEL_PREFIX + value if name in KEY_FIELDS else _issuer_label(value)
            return value if self.identity(label) == label else PLATFORM_LABEL
        if name == BUCKET_FIELD and (match := _USER_BUCKET.fullmatch(value)):
            return f"{USER_LABEL_PREFIX}{self.actor(match[1])}{match[2]}"
        if _is_actor_field(name):
            shown = self.actor(value)
            if shown != value or name == END_USER_FIELD or _is_label(value):
                return shown
        return self.text(value)


async def load_owners(session: AsyncSession, labels: set[str]) -> dict[str, str | None]:
    """``load_actor_tenants`` for any number of labels."""
    ordered, owners = sorted(labels), {}
    for start in range(0, max(len(ordered), 1), MAX_TEXT_LABELS):
        owners.update(await load_actor_tenants(session, ordered[start:start + MAX_TEXT_LABELS]))
    return owners


async def project_documents(session: AsyncSession, reader: ApiKeyActor, documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows of one answer as ``reader`` may see them, with one owner lookup for all of them."""
    if sees_every_actor(reader) or not documents:
        return documents
    found = Found()
    for document in documents:
        found.add_document(document)
    view = ActorView(reader, found, await load_owners(session, found.labels))
    return [view.document(document) for document in documents]
