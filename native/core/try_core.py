"""Ask the installed compiled part something: scripts/try_wheels.py runs this on every system.

It lies beside the core because it knows the core's own functions; the two change together.
"""

from pineforge_data import _core

assert _core.add(2, 3) == 5
try:
    _core.refuse("no such market")
except ValueError as error:
    assert str(error) == "no such market"
else:
    raise AssertionError("an error of the compiled part must reach Python")
print(_core.__file__)
