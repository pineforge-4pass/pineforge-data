"""Stands where the compiled part would be, and says so.

The packages for five systems bring a compiled module of this name beside this file, and Python
takes that one first. Everywhere else this file answers.
"""

raise ImportError(
    "This installation of pineforge-data has no compiled part (pineforge_data._core): that one "
    "comes only in the packages for standard Python 3.11 or newer on Linux x86_64 and aarch64 "
    "(glibc 2.28 or newer), macOS x86_64 and arm64, and Windows x86_64; everything else in "
    "pineforge-data works without it.",
    name=__name__,
    path=__file__,
)
