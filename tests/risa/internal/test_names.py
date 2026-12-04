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

from risa.internal import names


class Greeter:
    async def greet(self) -> None: ...

    def __call__(self) -> None: ...


def test_a_function_has_its_own_name_and_qualified_name() -> None:
    assert names.name_of(Greeter.greet) == "greet"
    assert names.qualname_of(Greeter.greet) == "Greeter.greet"


def test_a_partial_has_no_name_and_is_called_after_its_type_in_a_message() -> None:
    bound = functools.partial(Greeter.greet, Greeter())

    assert names.name_of(bound) is None
    assert names.qualname_of(bound) == "partial"


def test_a_callable_object_has_no_name_and_is_called_after_its_class_in_a_message() -> None:
    assert names.name_of(Greeter()) is None
    assert names.qualname_of(Greeter()) == "Greeter"
