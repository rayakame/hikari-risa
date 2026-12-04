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
from __future__ import annotations

import functools
import typing
import unittest.mock

import hikari
import msgspec
import pytest

import risa
from risa import context
from risa.internal import codec
from risa.internal import constants
from risa.internal import registry
from risa.ui import build as build_


@risa.register(name="view-poll")
class Poll(risa.View):
    question: str
    votes: int = 0


@risa.register(name="view-machine")
class Machine(risa.View):
    count: int = 0

    @risa.handler
    async def press(self, _ctx: risa.ComponentContext) -> None:
        self.count += 1


@risa.register(name="view-submachine")
class SubMachine(Machine):
    @risa.handler
    async def reset(self, _ctx: risa.ComponentContext) -> None:
        self.count = 0


def component_context() -> risa.ComponentContext:
    return risa.ComponentContext(
        unittest.mock.Mock(spec=hikari.ComponentInteraction),
        rest=unittest.mock.Mock(spec=hikari.api.RESTClient),
        meta=meta_of(Machine),
        build=unittest.mock.AsyncMock(),
        slot=context.ViewSlot(view=Machine()),
    )


def meta_of(cls: type[risa.View]) -> registry.ViewMeta:
    return typing.cast("registry.ViewMeta", getattr(cls, constants.VIEW_META))


def engine(handler: object) -> risa.HandlerBinder:
    assert isinstance(handler, risa.HandlerBinder)
    return handler


def test_a_registered_view_carries_what_it_was_declared_with() -> None:
    meta = meta_of(Poll)
    assert meta.cls is Poll
    assert meta.name == "view-poll"
    assert meta.version == 1


def test_a_view_is_still_an_ordinary_struct() -> None:
    poll = Poll(question="Ship it?")
    assert poll.votes == 0
    poll.votes += 1
    assert poll == Poll(question="Ship it?", votes=1)


def test_registering_files_the_view_process_wide() -> None:
    assert registry.global_registry().get(meta_of(Poll).cookie) is meta_of(Poll)


def test_a_registered_view_is_keyed_by_its_cookie() -> None:
    assert meta_of(Poll).cookie == codec.make_cookie("view-poll", 1)


def test_a_version_is_part_of_what_a_view_is_looked_up_under() -> None:
    class Second(risa.View):
        pass

    risa.register(name="view-versioned", version=2)(Second)

    assert meta_of(Second).cookie == codec.make_cookie("view-versioned", 2)
    assert registry.global_registry().get(codec.make_cookie("view-versioned", 1)) is None


def test_a_view_needs_a_name() -> None:
    class Blank(risa.View):
        pass

    with pytest.raises(risa.ViewDeclarationError):
        risa.register(name="   ")(Blank)


def test_a_version_below_one_is_refused() -> None:
    class Zeroth(risa.View):
        pass

    with pytest.raises(risa.ViewDeclarationError):
        risa.register(name="view-zeroth", version=0)(Zeroth)


def test_two_views_cannot_answer_to_one_name() -> None:
    class First(risa.View):
        pass

    class Second(risa.View):
        pass

    risa.register(name="view-taken")(First)
    with pytest.raises(risa.DuplicateViewError):
        risa.register(name="view-taken")(Second)


def test_registering_the_same_view_twice_is_not_a_collision() -> None:
    meta = meta_of(Poll)
    registry.global_registry().register(meta)
    assert registry.global_registry().get(meta.cookie) is meta


def test_a_view_that_says_nothing_keeps_its_state_in_the_message() -> None:
    assert meta_of(Poll).state == risa.InMessage()


def test_a_view_can_place_its_state_in_a_store_instead() -> None:
    class Todo(risa.View):
        items: list[str] = msgspec.field(default_factory=list[str])

    risa.register(name="view-stored", state=risa.InStore(ttl=60, store="redis"))(Todo)

    assert meta_of(Todo).state == risa.InStore(ttl=60, store="redis")


def test_a_view_carries_the_partition_of_its_own_fields() -> None:
    schema = meta_of(Poll).schema

    assert [field.name for field in schema.fields] == ["question", "votes"]
    assert schema.durable is True


def test_a_prop_is_left_out_of_what_a_view_persists() -> None:
    class Board(risa.View):
        guild_id: int = 0
        rows: risa.Prop[list[str]] = msgspec.field(default_factory=list[str])

    risa.register(name="view-board")(Board)

    assert [field.name for field in meta_of(Board).schema.fields] == ["guild_id"]


def test_a_view_with_nothing_to_store_cannot_ask_for_a_store() -> None:
    class Ephemeral(risa.View):
        rows: risa.Prop[list[str]] = msgspec.field(default_factory=list[str])

    with pytest.raises(risa.ViewDeclarationError) as exc_info:
        risa.register(name="view-nothing-to-store", state=risa.InStore(ttl=60))(Ephemeral)

    assert "nothing" in str(exc_info.value)


def test_a_field_declaration_mistake_is_caught_when_the_view_is_declared() -> None:
    class Broken(risa.View):
        rows: risa.Prop[list[str]]

    with pytest.raises(risa.ViewDeclarationError) as exc_info:
        risa.register(name="view-broken-field")(Broken)

    assert "'rows'" in str(exc_info.value)


def test_a_view_that_never_refills_anything_has_no_loader() -> None:
    assert meta_of(Poll).loader is None
    assert meta_of(Poll).handles_load is False


def test_a_view_that_overrides_load_is_wired_for_dependency_injection() -> None:
    class Fetching(risa.View):
        rows: risa.Prop[list[str]] = msgspec.field(default_factory=list[str])

        @typing.override
        async def load(self) -> None:
            self.rows = ["one"]

    risa.register(name="view-loading")(Fetching)
    meta = meta_of(Fetching)

    assert meta.loader is not None
    assert meta.handles_load is True


async def test_a_loader_refills_the_props_of_the_view_it_is_given() -> None:
    class Fetching(risa.View):
        rows: risa.Prop[list[str]] = msgspec.field(default_factory=list[str])

        @typing.override
        async def load(self) -> None:
            self.rows = ["one"]

    risa.register(name="view-loading-runs")(Fetching)
    view = Fetching()

    loader = meta_of(Fetching).loader
    assert loader is not None
    await loader(view)

    assert view.rows == ["one"]


def test_class_access_yields_the_descriptor_itself() -> None:
    assert isinstance(Machine.press, risa.HandlerMethod)
    assert Machine.press is Machine.press


def test_instance_access_yields_a_bound_form() -> None:
    assert isinstance(Machine().press, risa.HandlerBinder)


def test_the_descriptor_carries_what_it_was_declared_with() -> None:
    assert Machine.press.handler_id == "press"
    assert Machine.press.version == 1


def test_the_token_is_the_codec_token_for_id_and_version() -> None:
    assert Machine.press.token == codec.make_handler_token("press", 1)


def test_a_version_bump_retires_the_token() -> None:
    async def press(view: Machine, ctx: risa.ComponentContext) -> None:
        pass

    assert risa.HandlerMethod(press, handler_id="press", version=2).token != Machine.press.token


def test_a_pinned_id_keeps_the_token_across_a_rename() -> None:
    async def renamed(view: Machine, ctx: risa.ComponentContext) -> None:
        pass

    assert risa.HandlerMethod(renamed, handler_id="press", version=1).token == Machine.press.token


def test_load_is_true_unless_the_handler_is_made_with_load_false() -> None:
    async def press(self: Machine, _ctx: risa.ComponentContext) -> None: ...

    assert risa.handler(press).load is True
    assert risa.handler(load=False)(press).load is False


@pytest.mark.parametrize("handler_id", [None, "press"])
def test_a_handler_made_of_something_without_a_name_is_refused(handler_id: str | None) -> None:
    with pytest.raises(TypeError, match="takes a method of a view, and got a partial without a __name__"):
        risa.handler(handler_id=handler_id)(functools.partial(Machine.press.func))


def test_bind_packages_identity_with_an_empty_payload() -> None:
    bound = engine(Machine().press).bind()
    expected = risa.Binding(
        handler_id="press",
        version=1,
        token=Machine.press.token,
        fingerprint="",
        frames=(),
        func_name="Machine.press",
        owner=Machine,
    )
    assert bound == expected
    assert not bound.fingerprint
    assert not bound.frames


def test_a_handler_is_callable_so_bind_accepts_it_but_refuses_to_run() -> None:
    bound = engine(Machine().press)

    assert callable(bound)
    with pytest.raises(risa.HandlerNotCallableError) as exc_info:
        bound()

    assert "risa.bind" in str(exc_info.value)
    assert exc_info.value.callback_name.endswith("press")


def test_the_bare_and_called_decorator_forms_are_equivalent() -> None:
    async def go(_view: Machine, _ctx: risa.ComponentContext) -> None:
        pass

    bare = risa.handler(go)
    called = risa.handler()(go)

    assert isinstance(bare, risa.HandlerMethod)
    assert bare.handler_id == called.handler_id == "go"
    assert bare.token == called.token


def test_the_decorator_pins_an_id_across_a_rename() -> None:
    async def renamed(_view: Machine, _ctx: risa.ComponentContext) -> None:
        pass

    pinned = risa.handler(handler_id="press")(renamed)

    assert pinned.token == Machine.press.token


def test_the_decorator_versions_the_token() -> None:
    async def press(_view: Machine, _ctx: risa.ComponentContext) -> None:
        pass

    bumped = risa.handler(version=2)(press)

    assert bumped.version == 2
    assert bumped.token != Machine.press.token


def test_registration_files_each_handler_under_its_token() -> None:
    record = meta_of(Machine).handlers[codec.make_handler_token("press", 1)]

    assert record.handler_id == "press"
    assert record.version == 1


def test_a_view_without_handlers_registers_an_empty_table() -> None:
    assert meta_of(Poll).handlers == {}


def test_inherited_handlers_are_collected() -> None:
    handlers = meta_of(SubMachine).handlers

    assert codec.make_handler_token("press", 1) in handlers
    assert codec.make_handler_token("reset", 1) in handlers


def test_the_same_id_at_different_versions_coexists() -> None:
    class Migrating(risa.View):
        @risa.handler(handler_id="act", version=1)
        async def act(self, _ctx: risa.ComponentContext) -> None:
            pass

        @risa.handler(handler_id="act", version=2)
        async def act_v2(self, _ctx: risa.ComponentContext) -> None:
            pass

    risa.register(name="view-migrating")(Migrating)

    handlers = meta_of(Migrating).handlers
    assert codec.make_handler_token("act", 1) in handlers
    assert codec.make_handler_token("act", 2) in handlers


def test_two_ids_hashing_to_the_same_token_collide_loudly() -> None:
    assert codec.make_handler_token("forced-13", 1) == codec.make_handler_token("forced-26", 1)

    class Colliding(risa.View):
        @risa.handler(handler_id="forced-13")
        async def first(self, _ctx: risa.ComponentContext) -> None:
            pass

        @risa.handler(handler_id="forced-26")
        async def second(self, _ctx: risa.ComponentContext) -> None:
            pass

    with pytest.raises(risa.DuplicateHandlerError) as exc_info:
        risa.register(name="view-colliding")(Colliding)

    assert {exc_info.value.first_id, exc_info.value.second_id} == {"forced-13", "forced-26"}


def test_declaring_the_same_identity_twice_raises() -> None:
    class Clashing(risa.View):
        @risa.handler(handler_id="act")
        async def one(self, _ctx: risa.ComponentContext) -> None:
            pass

        @risa.handler(handler_id="act")
        async def two(self, _ctx: risa.ComponentContext) -> None:
            pass

    with pytest.raises(risa.DuplicateHandlerError) as exc_info:
        risa.register(name="view-clashing")(Clashing)

    assert exc_info.value.view_name == "view-clashing"
    assert exc_info.value.first_id == "act"
    assert exc_info.value.second_id == "act"
    assert exc_info.value.first_version == exc_info.value.second_version == 1


class HelperService: ...


@risa.register(name="view-wired")
class Wired(risa.View):
    @risa.handler
    async def pick(self, _ctx: risa.ComponentContext, option: str, count: int = 1) -> None: ...

    @risa.handler
    async def page(self, _ctx: risa.ComponentContext, offset: int = 0) -> None: ...

    @risa.handler
    async def aim(self, _ctx: risa.ComponentContext, user: hikari.Snowflake) -> None: ...

    @risa.handler
    async def plain(self, _ctx: risa.ComponentContext) -> None: ...


def test_the_census_threads_the_signature_into_the_record() -> None:
    record = meta_of(Wired).handlers[codec.make_handler_token("pick", 1)]

    assert list(record.signature.converters) == ["option", "count"]
    assert [converter.type_id for converter in record.signature.converters.values()] == ["s", "i"]
    assert record.signature.required == 1


def test_the_signature_is_resolved_once_and_cached() -> None:
    record = meta_of(Wired).handlers[codec.make_handler_token("pick", 1)]

    assert Wired.pick.signature is Wired.pick.signature
    assert record.signature is Wired.pick.signature


def test_zero_arg_handlers_carry_an_empty_signature() -> None:
    record = meta_of(Machine).handlers[codec.make_handler_token("press", 1)]

    assert not record.signature.converters
    assert record.signature.required == 0


def test_decoration_alone_does_not_resolve_the_signature() -> None:
    class Unregistered(risa.View):
        @risa.handler
        async def act(self, _ctx: risa.ComponentContext, service: HelperService, count: int) -> None: ...

    with pytest.raises(risa.HandlerSignatureError) as exc_info:
        _ = Unregistered.act.signature

    assert exc_info.value.parameter == "count"


def test_bind_round_trips_wire_args_through_the_codec() -> None:
    signature = Wired.pick.signature

    bound = engine(Wired().pick).bind("Red", 5)

    assert bound.token == Wired.pick.token
    assert bound.fingerprint == signature.fingerprint
    assert [frame.name for frame in bound.frames] == ["option", "count"]
    decoded = [
        converter.decode(frame.data)
        for converter, frame in zip(signature.converters.values(), bound.frames, strict=True)
    ]
    assert decoded == ["Red", 5]


def test_bind_normalizes_keywords_to_positions() -> None:
    assert engine(Wired().pick).bind(count=5, option="Red") == engine(Wired().pick).bind("Red", 5)


def test_an_omitted_trailing_default_stays_off_the_wire() -> None:
    assert len(engine(Wired().pick).bind("Red").frames) == 1


def test_a_wire_handler_bound_with_nothing_still_carries_the_fingerprint() -> None:
    bound = engine(Wired().page).bind()

    assert bound.fingerprint == Wired.page.signature.fingerprint
    assert not bound.frames


def test_a_snowflake_survives_binding_as_a_snowflake() -> None:
    bound = engine(Wired().aim).bind(hikari.Snowflake(1364800923047857855))

    decoded = next(iter(Wired.aim.signature.converters.values())).decode(bound.frames[0].data)
    assert isinstance(decoded, hikari.Snowflake)
    assert decoded == 1364800923047857855


def test_binding_nothing_when_a_wire_parameter_is_required_names_it() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind()

    assert exc_info.value.parameter == "option"
    assert "required" in str(exc_info.value)


def test_binding_too_many_values_reports_the_counts() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind("Red", 5, 7)

    assert exc_info.value.parameter is None
    assert "declares 2" in str(exc_info.value)


def test_the_count_in_the_too_many_values_message_agrees_with_its_noun() -> None:
    with pytest.raises(risa.ArgBindError, match="received 1 wire argument, but"):
        engine(Wired().plain).bind(1)
    with pytest.raises(risa.ArgBindError, match="received 2 wire arguments, but"):
        engine(Wired().plain).bind(1, 2)


def test_binding_a_name_outside_the_wire_section_is_rejected() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind("Red", database=1)

    assert exc_info.value.parameter == "database"
    assert "not a wire parameter" in str(exc_info.value)


def test_binding_a_slot_positionally_and_by_keyword_is_rejected() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind("Red", option="Blue")

    assert exc_info.value.parameter == "option"
    assert "both positionally and by keyword" in str(exc_info.value)


def test_a_keyword_past_a_gap_names_the_missing_parameter() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind(count=5)

    assert exc_info.value.parameter == "option"
    assert "later wire parameter" in str(exc_info.value)


def test_a_wrong_value_type_fails_at_bind_time() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Wired().pick).bind(5)

    assert exc_info.value.parameter == "option"
    assert "expected a str" in str(exc_info.value)


def test_a_value_too_wide_for_one_frame_names_the_limit_at_render() -> None:
    layout = risa.ui.Row(risa.ui.Button(risa.bind(Wired().pick, "x" * 200)))

    with pytest.raises(risa.ArgBindError) as exc_info:
        build_.plan(layout, registry.require_meta(Wired))

    assert exc_info.value.parameter == "option"
    assert "frame limit" in str(exc_info.value)
    assert "base85" in str(exc_info.value)


def test_binding_values_onto_a_zero_arg_handler_overflows() -> None:
    with pytest.raises(risa.ArgBindError) as exc_info:
        engine(Machine().press).bind(5)

    assert exc_info.value.parameter is None
    assert "declares 0" in str(exc_info.value)


def test_a_bad_wire_signature_fails_at_registration() -> None:
    class Broken(risa.View):
        @risa.handler
        async def act(self, _ctx: risa.ComponentContext, service: HelperService, count: int) -> None: ...

    with pytest.raises(risa.HandlerSignatureError) as exc_info:
        risa.register(name="view-bad-wire")(Broken)

    assert exc_info.value.parameter == "count"
    assert exc_info.value.callback_name.endswith(".act")
