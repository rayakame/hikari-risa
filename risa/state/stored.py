# Copyright (c) 2025 Rayakame
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""The `InStore` placement: state in a store, behind a key the message carries."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import typing

import msgspec

from risa import errors
from risa.internal import codec
from risa.state import anchor as anchor_
from risa.state import backend
from risa.state import message
from risa.state import placement as placement_
from risa.state import serde
from risa.store import protocol

if typing.TYPE_CHECKING:
    import collections.abc

    import hikari

    from risa import view as view_
    from risa.internal import registry

__all__ = (
    "KEY_LAYOUT",
    "KeyNamespace",
    "StoredBackend",
    "StoredSession",
)

_LOGGER: typing.Final[logging.Logger] = logging.getLogger("risa.state.stored")

KEY_LAYOUT: typing.Final[str] = "1"


class _Target(msgspec.Struct, frozen=True):
    key: str
    located: anchor_.StoreAnchor | anchor_.TakenOverAnchor


class KeyNamespace:
    """Turns a store anchor's key into the full store key.

    Keys are `{prefix}:1:{hex key}`, the `1` being the key layout. The prefix is the
    client's `key_prefix`, or `risa:{application id}`. The application id comes from the
    click itself, and before the first click from one `fetch_application()` call, never
    from the bot token.
    """

    __slots__ = ("_application_id", "_fetching", "_key_prefix", "_rest")

    def __init__(self, rest: hikari.api.RESTClient, *, key_prefix: str | None = None) -> None:
        self._rest = rest
        self._key_prefix = key_prefix
        self._application_id: hikari.Snowflake | None = None
        self._fetching = asyncio.Lock()

    def for_click(self, token: str, application_id: hikari.Snowflake) -> str:
        """Return the store key for a click's anchor token."""
        if self._key_prefix is not None:
            return _compose(self._key_prefix, token)
        self._application_id = application_id
        return _compose(f"risa:{application_id}", token)

    async def for_build(self, token: str) -> str:
        """Return the store key for a newly built view's anchor token."""
        if self._key_prefix is not None:
            return _compose(self._key_prefix, token)
        return _compose(f"risa:{await self._application()}", token)

    async def _application(self) -> hikari.Snowflake:
        if self._application_id is not None:
            return self._application_id
        async with self._fetching:
            if self._application_id is None:  # ty: ignore[redundant-condition-strict]
                self._application_id = (await self._rest.fetch_application()).id
            return self._application_id


class StoredSession(backend.StateSession):
    """One click on an `InStore` view, or one update of it through `Client.open`.

    `open` locates the key in the origin's component and takes the store's lock. `restore`
    reads the record and remembers its version. `stage` writes only when the durable fields
    changed, with a compare-and-set on that version; otherwise it only restarts the record's
    TTL, and does nothing under `ttl=None`. A lost compare-and-set adopts the state that won
    as the new baseline and raises `StateConflictError`, so the handler can apply its change
    again and commit on top. A record that is gone, or a winner that cannot be read,
    detaches the session instead and raises `StateNotFoundError` or `StateUnreadableError`
    without adopting anything, so nothing more commits against a dead baseline. `close` restarts the TTL if nothing has
    yet, then releases the lock.

    A click on a component that still carries the message's own state, or an update of
    such a message, takes the key `TakenOverAnchor` derives from the message. If no record
    is there yet, `restore` writes one from the state in the message under
    `InStore(adopt=True)`, and reports the state as outdated without it. The message keeps
    its components until a rerender writes the taken-over anchor into them.
    """

    __slots__ = (
        "_backend",
        "_baseline",
        "_detached",
        "_from_message",
        "_held",
        "_meta",
        "_origin",
        "_placement",
        "_refreshed",
        "_target",
        "_version",
    )

    def __init__(
        self,
        owner: StoredBackend,
        *,
        meta: registry.ViewMeta,
        origin: backend.Origin,
    ) -> None:
        self._backend = owner
        self._meta = meta
        self._placement = _placement_of(meta)
        self._origin = origin
        self._held = contextlib.AsyncExitStack()
        self._target: _Target | None = None
        self._version = 0
        self._baseline: bytes | None = None
        self._detached: collections.abc.Callable[[], errors.StateError] | None = None
        self._refreshed = False
        self._from_message = False

    @property
    def key(self) -> str:
        """The store key of the record, once `open` has located it."""
        if self._target is None:
            msg = "the session has located no record"
            raise RuntimeError(msg)
        return self._target.key

    @typing.override
    async def open(self) -> None:
        located = self._locate()
        if located is None:
            return
        token = (
            located.token
            if isinstance(located, anchor_.StoreAnchor)
            else anchor_.TakenOverAnchor.token(self._origin.message.id, self._origin.component.cookie)
        )
        namespace = self._backend.namespace
        application_id = self._origin.application_id
        key = (
            namespace.for_click(token, application_id)
            if application_id is not None
            else await namespace.for_build(token)
        )
        self._target = _Target(key=key, located=located)
        store = self._backend.store
        timeout = self._backend.lock_timeout
        await _guarded(key, lambda: self._held.enter_async_context(store.lock(key, timeout=timeout)))

    def reread(self, origin: backend.Origin) -> bool:
        """Take the message as fetched under the lock for the origin, unless it names another record."""
        mine, theirs = self._origin.component, origin.component
        if (theirs.fragment, theirs.fragment_index, theirs.codec) != (mine.fragment, mine.fragment_index, mine.codec):
            return False
        self._origin = origin
        return True

    @typing.override
    async def close(self) -> None:
        if self._target is None:
            await self._held.aclose()
            return
        key = self._target.key
        try:
            if self._baseline is not None and self._detached is None and not self._refreshed:
                await self._touch(key)
        finally:
            await _guarded(key, self._held.aclose)

    @typing.override
    async def restore(self) -> backend.Restored | backend.Unreadably:
        if self._target is None:
            return backend.Unreadably.OUTDATED
        key = self._target.key
        store = self._backend.store
        entry = await _guarded(key, lambda: store.get_versioned(key))
        if entry is None:
            return await self._taken_over(key) if self._from_message else backend.Unreadably.MISSING
        values = self._unpack(key, entry.data)
        if values is None:
            return backend.Unreadably.OUTDATED
        view = backend.hydrate(self._meta, values)
        self._version = entry.version
        self._baseline = self._meta.schema.pack_view(view)
        return backend.Restored(view)

    @typing.override
    async def stage(self, view: view_.View) -> bytes:
        target = self._restored()
        if self._detached is not None:
            raise self._detached()
        packed = self._meta.schema.pack_view(view)
        if packed == self._baseline:
            await self._touch(target.key)
        elif not await self._commit(target.key, packed):
            raise await self._lost(target.key, view)
        return target.located.pack()

    @typing.override
    async def published(self, view: view_.View) -> None:
        pass

    @typing.override
    async def settle(self, view: view_.View) -> bool:
        self._restored()
        dirty = self._meta.schema.pack_view(view) != self._baseline
        if self._detached is not None:
            if dirty:
                _LOGGER.debug(
                    "%s on view %s changed durable state after its session was detached (%s); the change was discarded",
                    self._origin.asker,
                    self._meta.name,
                    self._detached(),
                )
            return False
        return dirty

    def _locate(self) -> anchor_.StoreAnchor | anchor_.TakenOverAnchor | None:
        found = codec.decode_text(self._origin.component.fragment, self._origin.component.codec)
        if isinstance(found, errors.CodecUnavailableError):
            raise found
        if found is not None and (
            self._origin.component.fragment_index != 0 or found[:1] in {b"", anchor_.PLACEMENT_MESSAGE}
        ):
            self._from_message = True
            return anchor_.TakenOverAnchor()
        parsed = None if found is None else anchor_.parse(found)
        if not isinstance(parsed, anchor_.StoreAnchor | anchor_.TakenOverAnchor):
            _LOGGER.warning(
                "%s routes to view %s, but its component carries no readable store key;"
                " the component may be forged or corrupted",
                self._origin.asker,
                self._meta.name,
            )
            return None
        return parsed

    def _unpack(self, key: str, data: bytes) -> collections.abc.Sequence[object] | None:
        envelope = serde.unpack_entry(data)
        if envelope is None or envelope.n != self._meta.name or envelope.v != self._meta.version:
            _LOGGER.warning(
                "%s routes to view %s (version %d), but the entry under %r is not one of its"
                " records; the key may be forged, or the entry written by something other than risa",
                self._origin.asker,
                self._meta.name,
                self._meta.version,
                key,
            )
            return None
        schema = self._meta.schema
        if not schema.accepts(envelope.f):
            _LOGGER.error(
                "%s routes to view %s, but the entry under %r was written by durable fields"
                " this code no longer accepts: a field was removed, reordered, retyped, or added without"
                " a default, without bumping version=%d; bump the version to retire these components",
                self._origin.asker,
                self._meta.name,
                key,
                self._meta.version,
            )
            return None
        values = schema.unpack(envelope.f, envelope.d)
        if values is None:
            _LOGGER.warning(
                "%s routes to view %s, but the entry under %r does not decode under its own"
                " fingerprint: a value of an enum or Literal field may have been removed, or the entry is"
                " corrupted",
                self._origin.asker,
                self._meta.name,
                key,
            )
        return values

    async def _taken_over(self, key: str) -> backend.Restored | backend.Unreadably:
        if not self._placement.adopt:
            _LOGGER.error(
                "%s routes to view %s, which keeps its state in a store, but the component"
                " carries no store key: the placement was switched without bumping version=%d; bump"
                " the version to retire these components, or take them over with InStore(adopt=True)",
                self._origin.asker,
                self._meta.name,
                self._meta.version,
            )
            return backend.Unreadably.OUTDATED
        read = message.read_anchor(self._meta, self._origin, self._origin.component.cookie)
        if read is None:
            return backend.Unreadably.OUTDATED
        if not isinstance(read, anchor_.MessageAnchor):
            # A stale component of a message already taken over, whose record is gone.
            return backend.Unreadably.MISSING
        values = message.unpack_anchor(self._meta, self._origin, read)
        if values is None:
            return backend.Unreadably.OUTDATED
        view = backend.hydrate(self._meta, values)
        packed = self._meta.schema.pack_view(view)
        store = self._backend.store
        entry = _entry(self._meta, packed)
        ttl = self._placement.ttl
        # The store has no create-if-absent, so only a lapsed lease lets another process write between get and put.
        await _guarded(key, lambda: store.put(key, entry, ttl=ttl))
        written = await _guarded(key, lambda: store.get_versioned(key))
        if written is None:
            return backend.Unreadably.MISSING
        _LOGGER.debug(
            "%s moved the state of view %s from message %s into the store under %r",
            self._origin.asker,
            self._meta.name,
            self._origin.message.id,
            key,
        )
        self._version = written.version
        self._baseline = packed
        self._refreshed = True
        return backend.Restored(view)

    def _restored(self) -> _Target:
        if self._target is None or self._baseline is None:
            msg = "the session has no restored state to commit against"
            raise RuntimeError(msg)
        return self._target

    async def _commit(self, key: str, packed: bytes) -> bool:
        store = self._backend.store
        entry = _entry(self._meta, packed)
        expected = self._version
        ttl = self._placement.ttl
        written = await _guarded(key, lambda: store.put_if_version(key, entry, expected=expected, ttl=ttl))
        if written is None:
            return False
        self._version = written
        self._baseline = packed
        self._refreshed = True
        return True

    async def _lost(self, key: str, view: view_.View) -> errors.StateError:
        store = self._backend.store
        expected = self._version
        entry = await _guarded(key, lambda: store.get_versioned(key))
        if entry is None:
            self._detached = functools.partial(errors.StateNotFoundError, key)
            return self._detached()
        values = self._unpack(key, entry.data)
        if values is None:
            self._detached = functools.partial(errors.StateUnreadableError, key)
            return self._detached()
        self._meta.schema.adopt(view, backend.hydrate(self._meta, values))
        self._version = entry.version
        self._baseline = self._meta.schema.pack_view(view)
        return errors.StateConflictError(key, expected=expected, found=entry.version)

    async def _touch(self, key: str) -> None:
        ttl = self._placement.ttl
        if ttl is None:
            return
        store = self._backend.store
        await _guarded(key, lambda: store.touch(key, ttl=ttl))
        self._refreshed = True


class StoredBackend(backend.StateBackend):
    """The `InStore` placement for one store of the client.

    Parameters
    ----------
    store
        The store.
    namespace
        How the client's store keys are composed.
    lock_timeout
        Seconds a click waits for the store's lock.
    """

    __slots__ = ("_lock_timeout", "_namespace", "_store")

    def __init__(
        self,
        store: protocol.Store,
        *,
        namespace: KeyNamespace,
        lock_timeout: float = protocol.DEFAULT_LOCK_TIMEOUT,
    ) -> None:
        self._store = store
        self._namespace = namespace
        self._lock_timeout = lock_timeout

    @property
    def store(self) -> protocol.Store:
        """The store state is kept in."""
        return self._store

    @property
    def namespace(self) -> KeyNamespace:
        """How store keys are composed."""
        return self._namespace

    @property
    def lock_timeout(self) -> float:
        """Seconds a click waits for the store's lock."""
        return self._lock_timeout

    @typing.override
    def session(self, *, meta: registry.ViewMeta, origin: backend.Origin) -> StoredSession:
        return StoredSession(self, meta=meta, origin=origin)

    @typing.override
    @contextlib.asynccontextmanager
    async def update(
        self,
        *,
        meta: registry.ViewMeta,
        message_id: hikari.Snowflake,
        origin: backend.OriginFetcher,
    ) -> collections.abc.AsyncGenerator[StoredSession]:
        session = await self._locked(meta, message_id, origin)
        try:
            yield session
        finally:
            await _release(session, meta, message_id)

    @typing.override
    def first_anchor(self, *, meta: registry.ViewMeta, view: view_.View) -> bytes:
        return anchor_.StoreAnchor.mint().pack()

    @typing.override
    async def commit_first(self, *, meta: registry.ViewMeta, view: view_.View, anchor: bytes) -> None:
        located = anchor_.parse(anchor)
        if not isinstance(located, anchor_.StoreAnchor):
            msg = "commit_first() takes the anchor first_anchor() minted"
            raise TypeError(msg)
        key = await self._namespace.for_build(located.token)
        entry = _entry(meta, meta.schema.pack_view(view))
        ttl = _placement_of(meta).ttl
        await _guarded(key, lambda: self._store.put(key, entry, ttl=ttl))

    async def _locked(
        self,
        meta: registry.ViewMeta,
        message_id: hikari.Snowflake,
        origin: backend.OriginFetcher,
    ) -> StoredSession:
        """Return a session that holds the lock of the record the message names.

        The message names the lock, so the first fetch runs without it, and a click can
        give the message to another record or end the view before the lock is held. A
        second fetch under the lock therefore has to name the same record; otherwise the
        lock is given back and the record that fetch names is tried.

        Returns
        -------
        StoredSession
            The session, whose origin is the fetch made under its lock.
        """
        seen = await origin()
        while True:
            session = StoredSession(self, meta=meta, origin=seen)
            current = False
            try:
                await session.open()
                seen = await origin()
                current = session.reread(seen)
            finally:
                if not current:
                    await _release(session, meta, message_id)
            if current:
                return session


async def _release(session: StoredSession, meta: registry.ViewMeta, message_id: hikari.Snowflake) -> None:
    try:
        await session.close()
    except Exception:
        _LOGGER.exception("releasing the state of view %s after an update of message %s failed", meta.name, message_id)


def _compose(prefix: str, token: str) -> str:
    return f"{prefix}:{KEY_LAYOUT}:{token}"


def _placement_of(meta: registry.ViewMeta) -> placement_.InStore:
    if not isinstance(meta.state, placement_.InStore):
        msg = f"view {meta.name!r} keeps its state in the message, not in a store"
        raise TypeError(msg)
    return meta.state


def _entry(meta: registry.ViewMeta, packed: bytes) -> bytes:
    """Wrap packed state in the envelope a store entry is written in.

    The envelope names the view and its version next to the field fingerprint, so a
    forged or foreign key cannot be read into the wrong view.

    Returns
    -------
    bytes
        The entry, ready for the store.
    """
    return serde.pack_entry(serde.Envelope(v=meta.version, n=meta.name, f=meta.schema.fingerprint, d=packed))


async def _guarded[T](key: str, call: collections.abc.Callable[[], collections.abc.Awaitable[T]]) -> T:
    """Run a store call, turning any failure into `StoreUnavailableError`.

    `LockTimeoutError` and `StoreUnavailableError` pass through as they are, so a
    timeout is never reported as an outage.

    Returns
    -------
    T
        What the call returned.

    Raises
    ------
    LockTimeoutError
        If the call timed out waiting for a lock.
    StoreUnavailableError
        If the call failed in any other way.
    """
    try:
        return await call()
    except (errors.LockTimeoutError, errors.StoreUnavailableError):
        raise
    except Exception as exc:
        raise errors.StoreUnavailableError(key, f"{type(exc).__name__}: {exc}") from exc
