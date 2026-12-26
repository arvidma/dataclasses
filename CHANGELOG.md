# Changelog

## 0.10.0 (unreleased)

### Upgrading from 0.9.2

These changes bring the module closer to current CPython, but can affect
existing code:

- `replace()` raises `TypeError` instead of `ValueError` when given an
  `init=False` field, or when a required `InitVar` is missing (CPython 3.13).
- A dataclass can no longer combine frozen and non-frozen dataclass bases, and
  the check now includes bases without fields. Such class definitions raise
  `TypeError` (CPython 3.12).
- `make_dataclass()` sets `__module__` to the module of the caller; it used to
  be `"types"`. This also overrides a `__module__` given in `namespace`: use the
  new `module` parameter instead (CPython 3.12).
- String annotations that refer to `ClassVar`, `InitVar` or `KW_ONLY` through a
  longer dotted name or an alias, such as `"pkg.typing.ClassVar[int]"`, are now
  recognized. They used to create ordinary fields (CPython 3.15).

### Added

- Support for Python 3.14 and later, where annotations are evaluated lazily.
  Earlier versions of this module found no fields there.
- `module` and `qualname` parameters for `make_dataclass()`.
- `doc` parameter for `field()`.
- `__replace__()` method on dataclasses, for `copy.replace()`.
- `defaultdict` support in `asdict()` and `astuple()`, and `frozendict` support
  on Python 3.15+.

### Changed

- All methods of a class are generated with a single `exec()`, which makes
  creating dataclasses faster.
- `asdict()` and `astuple()` are faster for common types.
- Class docstrings are generated when first read, and `inspect` is only
  imported when needed.
- `MISSING` and `KW_ONLY` have a readable `repr()`, and keep their identity when
  copied or pickled.

### Fixed

- Generated methods now count as implementations of abstract methods.
- Creating a dataclass no longer fails when `inspect.signature()` does.
- With `slots=True`, `__class__` and `super()` work in methods that have been
  wrapped more than once, and the original class can be garbage collected on
  Python 3.14.
- `Field.metadata` reflects later changes to a mapping that was empty when it
  was passed to `field()`.
