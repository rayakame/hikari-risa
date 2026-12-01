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
"""The `custom_id` layout, and the converters wire arguments travel through.

Every interactive component risa renders carries one `custom_id` of at most 100
characters, laid out as:

```text
ver:1  codec:1  cookie:6  handler:2  idx:1  frag_len:1  fragment  [fingerprint:2 frames]
```

`ver` is the layout version and `codec` the tag of the codec the byte fields are
written in. `cookie` and `handler` route the click. `idx` and `frag_len` frame the
component's slice of the view's anchor (`risa.state.anchor`). What remains is the
handler's wire arguments: a signature fingerprint, then one length-prefixed frame per
argument, or nothing for a handler without wire parameters.
"""

from __future__ import annotations

import abc
import enum
import inspect
import re
import typing

import hikari
import linkd
import msgspec

from risa import codecs
from risa import errors
from risa.internal import constants
from risa.internal import names
from risa.internal import wire

if typing.TYPE_CHECKING:
    import collections.abc

__all__ = (
    "CODEC_LENGTH",
    "COOKIE_LENGTH",
    "FINGERPRINT_LENGTH",
    "FRAGMENT_INDEX_WIDTH",
    "FRAGMENT_LEN_WIDTH",
    "FRAME_LEN_WIDTH",
    "HANDLER_LENGTH",
    "HEADER_LENGTH",
    "MAX_FRAGMENTS",
    "MAX_FRAGMENT_LENGTH",
    "MAX_FRAME_LENGTH",
    "VERSION",
    "ArgConverter",
    "BoolConverter",
    "CustomID",
    "EnumConverter",
    "HandlerSignature",
    "IntConverter",
    "StrConverter",
    "decode_text",
    "make_cookie",
    "make_handler_token",
    "pack_frames",
    "parse_custom_id",
    "resolve_converter",
    "resolve_signature",
    "unpack_frames",
)

VERSION: typing.Final[str] = "1"

CODEC_LENGTH: typing.Final[int] = 1
COOKIE_LENGTH: typing.Final[int] = 6
HANDLER_LENGTH: typing.Final[int] = 2
FRAGMENT_INDEX_WIDTH: typing.Final[int] = 1
FRAGMENT_LEN_WIDTH: typing.Final[int] = 1
HEADER_LENGTH: typing.Final[int] = (
    len(VERSION) + CODEC_LENGTH + COOKIE_LENGTH + HANDLER_LENGTH + FRAGMENT_INDEX_WIDTH + FRAGMENT_LEN_WIDTH
)
MAX_FRAGMENTS: typing.Final[int] = wire.largest_value(FRAGMENT_INDEX_WIDTH) + 1
MAX_FRAGMENT_LENGTH: typing.Final[int] = constants.MAX_CUSTOM_ID_LENGTH - HEADER_LENGTH
FRAME_LEN_WIDTH: typing.Final[int] = 1
MAX_FRAME_LENGTH: typing.Final[int] = wire.largest_value(FRAME_LEN_WIDTH)
FINGERPRINT_LENGTH: typing.Final[int] = 2


def make_cookie(name: str, version: int) -> str:
    """Return the cookie a view routes under, a digest of its name and schema version.

    Hashing the version in makes a schema bump retire every component sent before it:
    their cookie no longer matches any view.

    Returns
    -------
    str
        The six-character cookie.
    """
    return wire.pack_digest(f"{name}:{version}", chars=COOKIE_LENGTH)


def make_handler_token(handler_id: str, version: int) -> str:
    """Return the token a handler routes under, a digest of its id and version.

    It depends on nothing about the handler's siblings, so adding, removing or reordering
    other handlers never moves it.

    Returns
    -------
    str
        The two-character token.
    """
    return wire.pack_digest(f"{handler_id}:{version}", chars=HANDLER_LENGTH)


class CustomID(msgspec.Struct, frozen=True):
    """One component's `custom_id`, split into its fields.

    Attributes
    ----------
    cookie
        The view's cookie.
    handler
        The handler's token.
    fragment_index
        Which slice of the anchor `fragment` is.
    fragment
        The component's slice of the anchor, encoded with `codec`.
    tail
        The wire arguments: the signature fingerprint and the frames, or empty.
    codec
        The codec the fragment and the frames are written in.
    """

    cookie: str
    handler: str
    fragment_index: int
    fragment: str
    tail: str
    codec: codecs.Codec = codecs.BASE85

    def encode(self) -> str:
        """Write the fields out as one `custom_id`.

        Returns
        -------
        str
            The `custom_id`.

        Raises
        ------
        ValueError
            If the cookie or the handler token has the wrong length.
        CustomIdOverflowError
            If it would exceed Discord's 100 characters.
        """
        if len(self.cookie) != COOKIE_LENGTH:
            msg = f"cookie must be exactly {COOKIE_LENGTH} characters, got {len(self.cookie)}"
            raise ValueError(msg)
        if len(self.handler) != HANDLER_LENGTH:
            msg = f"handler token must be exactly {HANDLER_LENGTH} characters, got {len(self.handler)}"
            raise ValueError(msg)

        encoded = "".join(
            (
                VERSION,
                self.codec.tag,
                self.cookie,
                self.handler,
                wire.pack_uint(self.fragment_index, FRAGMENT_INDEX_WIDTH),
                wire.pack_uint(len(self.fragment), FRAGMENT_LEN_WIDTH),
                self.fragment,
                self.tail,
            ),
        )
        if len(encoded) > constants.MAX_CUSTOM_ID_LENGTH:
            raise errors.CustomIdOverflowError(view_name=f"cookie: {self.cookie}", length=len(encoded))

        return encoded


def parse_custom_id(raw: str) -> CustomID | None:
    """Split `raw` into its fields, or return `None` if risa did not write it.

    `None` covers every `custom_id` of another layout, an unknown codec tag, or a frame
    that does not fit; dispatch ignores those, so risa can share a bot with other
    component handlers.

    Returns
    -------
    CustomID | None
        The fields, or `None` for a `custom_id` that is not risa's.
    """
    if not (HEADER_LENGTH <= len(raw) <= constants.MAX_CUSTOM_ID_LENGTH) or raw[0] != VERSION:
        return None
    wire_codec = codecs.by_tag(raw[len(VERSION)])
    if wire_codec is None:
        return None

    cookie_start = len(VERSION) + CODEC_LENGTH
    cookie_end = cookie_start + COOKIE_LENGTH
    handler_end = cookie_end + HANDLER_LENGTH
    index_end = handler_end + FRAGMENT_INDEX_WIDTH
    if (fragment_index := wire.unpack_uint(raw[handler_end:index_end])) is None:
        return None
    if (fragment_length := wire.unpack_uint(raw[index_end : index_end + FRAGMENT_LEN_WIDTH])) is None:
        return None
    if HEADER_LENGTH + fragment_length > len(raw):
        return None

    return CustomID(
        cookie=raw[cookie_start:cookie_end],
        handler=raw[cookie_end:handler_end],
        fragment_index=fragment_index,
        fragment=raw[HEADER_LENGTH : HEADER_LENGTH + fragment_length],
        tail=raw[HEADER_LENGTH + fragment_length :],
        codec=wire_codec,
    )


def decode_text(text: str, wire_codec: codecs.Codec) -> bytes | errors.CodecUnavailableError | None:
    """Decode a fragment or frame with `wire_codec`.

    Returns
    -------
    bytes | CodecUnavailableError | None
        The bytes; the error, unraised, when the codec's extra is missing, so the caller
        can tell an unreadable host from forged text; or `None` for text the codec cannot
        read.
    """
    try:
        return wire_codec.decode(text)
    except errors.CodecUnavailableError as exc:
        return exc
    except ValueError:
        return None


class ArgConverter(abc.ABC):
    """How one wire parameter's values are written into a frame and read back.

    `type_id` names the converter in the signature fingerprint. It names the type's
    shape, never the parameter, so renaming a parameter or switching `int` to
    `hikari.Snowflake` leaves live components routable.
    """

    __slots__ = ()

    @property
    @abc.abstractmethod
    def type_id(self) -> str:
        """The converter's part of the signature fingerprint."""

    @abc.abstractmethod
    def encode(self, value: object) -> bytes:
        """Write `value` as bytes, raising `TypeError` for a value of the wrong type."""

    @abc.abstractmethod
    def decode(self, data: bytes) -> object | None:
        """Read `data` back into a value, or return `None` if it is not one of this converter's."""


class IntConverter(ArgConverter):
    __slots__ = ("_target",)

    def __init__(self, target: collections.abc.Callable[[int], object]) -> None:
        self._target = target

    @property
    @typing.override
    def type_id(self) -> str:
        return "i"

    @typing.override
    def encode(self, value: object) -> bytes:
        if type(value) is bool or not isinstance(value, int):
            msg = f"expected an int, got {type(value).__name__}"
            raise TypeError(msg)
        return value.to_bytes((value.bit_length() + 8) // 8, "little", signed=True)

    @typing.override
    def decode(self, data: bytes) -> object | None:
        if not data:
            return None
        return self._target(int.from_bytes(data, "little", signed=True))


class StrConverter(ArgConverter):
    __slots__ = ()

    @property
    @typing.override
    def type_id(self) -> str:
        return "s"

    @typing.override
    def encode(self, value: object) -> bytes:
        if not isinstance(value, str):
            msg = f"expected a str, got {type(value).__name__}"
            raise TypeError(msg)
        return value.encode()

    @typing.override
    def decode(self, data: bytes) -> object | None:
        try:
            return data.decode()
        except UnicodeDecodeError:
            return None


class BoolConverter(ArgConverter):
    __slots__ = ()

    @property
    @typing.override
    def type_id(self) -> str:
        return "b"

    @typing.override
    def encode(self, value: object) -> bytes:
        if type(value) is not bool:
            msg = f"expected a bool, got {type(value).__name__}"
            raise TypeError(msg)
        return b"\x01" if value else b"\x00"

    @typing.override
    def decode(self, data: bytes) -> object | None:
        if len(data) != 1 or data[0] > 1:
            return None
        return data == b"\x01"


class EnumConverter(ArgConverter):
    __slots__ = ("_enum", "_inner", "_type_id")

    def __init__(self, enum_cls: type[enum.Enum], inner: ArgConverter, type_id: str) -> None:
        self._enum = enum_cls
        self._inner = inner
        self._type_id = type_id

    @property
    @typing.override
    def type_id(self) -> str:
        return self._type_id

    @typing.override
    def encode(self, value: object) -> bytes:
        if not isinstance(value, self._enum):
            msg = f"expected {self._enum.__name__}, got {type(value).__name__}"
            raise TypeError(msg)
        return self._inner.encode(value.value)

    @typing.override
    def decode(self, data: bytes) -> object | None:
        inner = self._inner.decode(data)
        if inner is None:
            return None
        try:
            return self._enum(inner)
        except ValueError:
            return None

    def reads(self, data: bytes) -> bool:
        """Whether `data` holds a value of the enum's kind, whichever members the enum has now."""
        return self._inner.decode(data) is not None


def _enum_converter(enum_cls: type[enum.Enum]) -> EnumConverter:
    value_types: set[type[object]] = {type(member.value) for member in enum_cls}
    if all(t is str for t in value_types) and value_types:
        return EnumConverter(enum_cls, StrConverter(), "es")
    if all(t is not bool and issubclass(t, int) for t in value_types) and value_types:
        return EnumConverter(enum_cls, IntConverter(int), "ei")
    msg = "enum values must be all int or all str"
    raise ValueError(msg)


def resolve_converter(annotation: object) -> ArgConverter | None:
    """Return the converter for a wire parameter annotated `annotation`.

    Returns
    -------
    ArgConverter | None
        The converter, or `None` for a type that is not a wire type and is therefore
        injected.

    Raises
    ------
    ValueError
        If `annotation` is an enum whose values are not all `int` or all `str`.
    """
    if annotation is bool:
        return BoolConverter()
    if annotation is int:
        return IntConverter(int)
    if annotation is hikari.Snowflake:
        return IntConverter(hikari.Snowflake)
    if annotation is str:
        return StrConverter()
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return _enum_converter(annotation)
    return None


def pack_frames(parts: collections.abc.Sequence[str]) -> str:
    """Join encoded arguments, each led by its length in one base-92 digit."""
    return "".join(wire.pack_uint(len(part), FRAME_LEN_WIDTH) + part for part in parts)


def unpack_frames(raw: str) -> list[str] | None:
    """Split joined frames back apart, or return `None` if their lengths do not add up."""
    parts: list[str] = []
    position = 0
    while position < len(raw):
        length = wire.unpack_uint(raw[position : position + FRAME_LEN_WIDTH])
        if length is None:
            return None
        start = position + FRAME_LEN_WIDTH
        end = start + length
        if end > len(raw):
            return None
        parts.append(raw[start:end])
        position = end
    return parts


class HandlerSignature(msgspec.Struct, frozen=True):
    """A handler's wire parameters, resolved once at registration.

    Attributes
    ----------
    converters
        One converter per wire parameter, in order.
    required
        How many of them have no default.
    fingerprint
        The digest of the converters' type ids, which every component with wire arguments
        carries.
    """

    converters: collections.abc.Mapping[str, ArgConverter]
    required: int
    fingerprint: str


def _find_unresolvable_parameter(func: collections.abc.Callable[..., object], missing: str) -> str:
    try:
        annotations: dict[str, object] = getattr(func, "__annotations__", {})
    except NameError:
        return missing
    pattern = re.compile(rf"\b{re.escape(missing)}\b")
    for name, raw in annotations.items():
        if name != "return" and isinstance(raw, str) and pattern.search(raw):
            return name
    return missing


def _resolve_hints(func: collections.abc.Callable[..., object]) -> dict[str, object]:
    try:
        return typing.get_type_hints(func)
    except NameError as exc:
        missing = exc.name or "?"
        reason = (
            f"has annotation {missing!r}, which is not importable at runtime; annotations on"
            " handler parameters must be imported outside TYPE_CHECKING"
        )
        raise errors.HandlerSignatureError(
            names.qualname_of(func),
            _find_unresolvable_parameter(func, missing),
            reason,
        ) from exc


def resolve_signature(func: collections.abc.Callable[..., object]) -> HandlerSignature:
    """Split a handler's parameters after `self` and `ctx` into wire and injected ones.

    Wire parameters are the leading positional parameters with a wire type. The first
    parameter that is keyword-only, unannotated, defaulted to `linkd.INJECTED` or of
    another type starts the injected section, and nothing after it may be a wire type
    again.

    Returns
    -------
    HandlerSignature
        The converters, the count of required ones, and their fingerprint.

    Raises
    ------
    HandlerSignatureError
        If a wire-typed parameter follows the injected section, or an enum cannot be a
        wire type.
    """
    hints = _resolve_hints(func)
    params = list(inspect.signature(func).parameters.values())[2:]
    converters: dict[str, ArgConverter] = {}
    required_count = 0

    di_flag = False
    for param in params:
        if param.kind in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}:
            di_flag = True
            continue
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            di_flag = True
        if param.name not in hints:
            di_flag = True
            continue
        if param.default is linkd.INJECTED:
            di_flag = True
            continue
        try:
            converter = resolve_converter(hints[param.name])
        except ValueError as exc:
            raise errors.HandlerSignatureError(names.qualname_of(func), param.name, str(exc)) from exc

        if converter is None:
            di_flag = True
            continue
        if di_flag:
            raise errors.HandlerSignatureError(
                names.qualname_of(func),
                param.name,
                "is converter-typed but sits after the wire-argument section; "
                "move it before the first injected parameter, or wrap it in its own type",
            )

        if param.default is inspect.Parameter.empty:
            required_count += 1

        converters[param.name] = converter
    fingerprint = wire.pack_digest("".join(c.type_id for c in converters.values()), chars=FINGERPRINT_LENGTH)
    return HandlerSignature(converters=converters, required=required_count, fingerprint=fingerprint)
