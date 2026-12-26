# Backport of Python 3.8+ dataclass features to Python 3.6+.
#
# Derived from Eric V. Smith's dataclasses backport
# (https://github.com/ericvsmith/dataclasses, Apache License 2.0)
# and from CPython's Lib/dataclasses.py (PSF License).
#
# Licensed under the Apache License, Version 2.0; see the LICENSE
# file in the source repository:
# https://github.com/arvidma/dataclasses

import abc
import builtins
import copy
import itertools
import keyword
import re
import sys
import types
from reprlib import recursive_repr
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if sys.version_info >= (3, 14):
    import annotationlib

__all__ = [
    "dataclass",
    "field",
    "Field",
    "FrozenInstanceError",
    "InitVar",
    "KW_ONLY",
    "MISSING",
    # Helper functions.
    "fields",
    "asdict",
    "astuple",
    "make_dataclass",
    "replace",
    "is_dataclass",
]

# Conditions for adding methods.  The boxes indicate what action the
# dataclass decorator takes.  For all of these tables, when I talk
# about init=, repr=, eq=, order=, unsafe_hash=, or frozen=, I'm
# referring to the arguments to the @dataclass decorator.  When
# checking if a dunder method already exists, I mean check for an
# entry in the class's __dict__.  I never check to see if an attribute
# is defined in a base class.

# Key:
# +=========+=========================================+
# + Value   | Meaning                                 |
# +=========+=========================================+
# | <blank> | No action: no method is added.          |
# +---------+-----------------------------------------+
# | add     | Generated method is added.              |
# +---------+-----------------------------------------+
# | raise   | TypeError is raised.                    |
# +---------+-----------------------------------------+
# | None    | Attribute is set to None.               |
# +=========+=========================================+

# __init__
#
#   +--- init= parameter
#   |
#   v     |       |       |
#         |  no   |  yes  |  <--- class has __init__ in __dict__?
# +=======+=======+=======+
# | False |       |       |
# +-------+-------+-------+
# | True  | add   |       |  <- the default
# +=======+=======+=======+

# __repr__
#
#    +--- repr= parameter
#    |
#    v    |       |       |
#         |  no   |  yes  |  <--- class has __repr__ in __dict__?
# +=======+=======+=======+
# | False |       |       |
# +-------+-------+-------+
# | True  | add   |       |  <- the default
# +=======+=======+=======+


# __setattr__
# __delattr__
#
#    +--- frozen= parameter
#    |
#    v    |       |       |
#         |  no   |  yes  |  <--- class has __setattr__ or __delattr__ in __dict__?
# +=======+=======+=======+
# | False |       |       |  <- the default
# +-------+-------+-------+
# | True  | add   | raise |
# +=======+=======+=======+
# Raise because not adding these methods would break the "frozen-ness"
# of the class.

# __eq__
#
#    +--- eq= parameter
#    |
#    v    |       |       |
#         |  no   |  yes  |  <--- class has __eq__ in __dict__?
# +=======+=======+=======+
# | False |       |       |
# +-------+-------+-------+
# | True  | add   |       |  <- the default
# +=======+=======+=======+

# __lt__
# __le__
# __gt__
# __ge__
#
#    +--- order= parameter
#    |
#    v    |       |       |
#         |  no   |  yes  |  <--- class has any comparison method in __dict__?
# +=======+=======+=======+
# | False |       |       |  <- the default
# +-------+-------+-------+
# | True  | add   | raise |
# +=======+=======+=======+
# Raise because to allow this case would interfere with using
# functools.total_ordering.

# __hash__

#    +------------------- unsafe_hash= parameter
#    |       +----------- eq= parameter
#    |       |       +--- frozen= parameter
#    |       |       |
#    v       v       v    |        |        |
#                         |   no   |  yes   |  <--- class has explicitly defined __hash__
# +=======+=======+=======+========+========+
# | False | False | False |        |        | No __eq__, use the base class __hash__
# +-------+-------+-------+--------+--------+
# | False | False | True  |        |        | No __eq__, use the base class __hash__
# +-------+-------+-------+--------+--------+
# | False | True  | False | None   |        | <-- the default, not hashable
# +-------+-------+-------+--------+--------+
# | False | True  | True  | add    |        | Frozen, so hashable, allows override
# +-------+-------+-------+--------+--------+
# | True  | False | False | add    | raise  | Has no __eq__, but hashable
# +-------+-------+-------+--------+--------+
# | True  | False | True  | add    | raise  | Has no __eq__, but hashable
# +-------+-------+-------+--------+--------+
# | True  | True  | False | add    | raise  | Not frozen, but hashable
# +-------+-------+-------+--------+--------+
# | True  | True  | True  | add    | raise  | Frozen, so hashable
# +=======+=======+=======+========+========+
# For boxes that are blank, __hash__ is untouched and therefore
# inherited from the base class.  If the base is object, then
# id-based hashing is used.
#
# Note that a class may already have __hash__=None if it specified an
# __eq__ method in the class body (not one that was created by
# @dataclass).
#
# See _hash_action (below) for a coded version of this table.


# Raised when an attempt is made to modify a frozen class.
class FrozenInstanceError(AttributeError):
    pass


# A sentinel object for default values to signal that a default
# factory will be used.  This is given a nice repr() which will appear
# in the function signature of dataclasses' constructors.
class _HAS_DEFAULT_FACTORY_CLASS:  # noqa: N801
    def __repr__(self) -> str:
        return "<factory>"


_HAS_DEFAULT_FACTORY = _HAS_DEFAULT_FACTORY_CLASS()


# The base class of our public sentinels.  In CPython 3.15 these are
# instances of the new builtin type sentinel; this provides the same
# repr, and the same preserved identity when copied or pickled.
class _Sentinel:
    __slots__ = ()
    _name = ""

    def __repr__(self) -> str:
        return self._name

    def __reduce__(self) -> str:
        # Returning a string means "the global variable with this name".
        return self._name


# A sentinel object to detect if a parameter is supplied or not.
class _MISSING_TYPE(_Sentinel):  # noqa: N801
    __slots__ = ()
    _name = "MISSING"


MISSING = _MISSING_TYPE()

# Since most per-field metadata will be unused, create an empty
# read-only proxy that can be shared among all fields.
_EMPTY_METADATA: Any = types.MappingProxyType({})

# Types that asdict()/astuple() can return as-is instead of going
# through copy.deepcopy() (CPython 3.12, gh-91896).  Spelled with
# type(...) where the named aliases (types.NoneType and friends) only
# exist on Python 3.10+.
_ATOMIC_TYPES = frozenset(
    {
        # Common JSON Serializable types
        type(None),
        bool,
        int,
        float,
        str,
        # Other common types
        complex,
        bytes,
        # Other types that are also unaffected by deepcopy
        type(...),
        type(NotImplemented),
        types.CodeType,
        types.BuiltinFunctionType,
        types.FunctionType,
        type,
        range,
        property,
    }
)

# The mapping types that asdict()/astuple() recurse into.  frozendict is
# a builtin since Python 3.15, and is not a subclass of dict.
_DICT_TYPES: Tuple[Any, ...] = (dict,)
if hasattr(builtins, "frozendict"):
    _DICT_TYPES += (builtins.frozendict,)


# Markers for the various kinds of fields and pseudo-fields.
class _FIELD_BASE:  # noqa: N801
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


_FIELD = _FIELD_BASE("_FIELD")
_FIELD_CLASSVAR = _FIELD_BASE("_FIELD_CLASSVAR")
_FIELD_INITVAR = _FIELD_BASE("_FIELD_INITVAR")

# The name of an attribute on the class where we store the Field
# objects.  Also used to check if a class is a Data Class.
_FIELDS = "__dataclass_fields__"

# The name of an attribute on the class that stores the parameters to
# @dataclass.
_PARAMS = "__dataclass_params__"

# The name of the function, that if it exists, is called at the end of
# __init__.
_POST_INIT_NAME = "__post_init__"

# String regex that string annotations for ClassVar, InitVar or KW_ONLY
# must match.  Allows a dotted name of any length, optionally followed
# by "[" and anything else.
# https://github.com/python/cpython/issues/77634 for details.
_MODULE_IDENTIFIER_RE = re.compile(r"^\s*(\w+(?:\s*\.\s*\w+)*)")


# A sentinel object to indicate that following fields are keyword-only
# by default.
class _KW_ONLY_TYPE(_Sentinel):  # noqa: N801
    __slots__ = ()
    _name = "KW_ONLY"


KW_ONLY = _KW_ONLY_TYPE()


class _InitVarMeta(type):
    def __getitem__(cls, tp: Any) -> "InitVar":
        return InitVar(tp)


class InitVar(metaclass=_InitVarMeta):
    __slots__ = ("type",)

    def __init__(self, tp: Any) -> None:
        self.type = tp

    def __repr__(self) -> str:
        if isinstance(self.type, type) and not isinstance(self.type, InitVar):
            type_name = self.type.__qualname__
        else:
            type_name = repr(self.type)
        return f"dataclasses.InitVar[{type_name}]"


# Instances of Field are only ever created from within this module,
# and only from the field() function, although Field instances are
# exposed externally as (conceptually) read-only objects.
#
# name and type are filled in after the fact, not in __init__.
# They're not known at the time this class is instantiated, but it's
# convenient if they're available later.
#
# When cls._FIELDS is filled in with a list of Field objects, the name
# and type fields will have been populated.
class Field:
    __slots__ = (
        "name",
        "type",
        "default",
        "default_factory",
        "repr",
        "hash",
        "init",
        "compare",
        "metadata",
        "kw_only",
        "doc",
        "_field_type",  # Private: not to be used by user code.
    )

    def __init__(
        self,
        default: Any,
        default_factory: Any,
        init: bool,
        repr: bool,  # noqa: A002
        hash: Optional[bool],  # noqa: A002
        compare: bool,
        metadata: Optional[Mapping[str, Any]],
        kw_only: Any,
        doc: Optional[str],
    ) -> None:
        self.name: Any = None
        self.type: Any = None
        self.default = default
        self.default_factory = default_factory
        self.init = init
        self.repr = repr
        self.hash = hash
        self.compare = compare
        self.metadata: Any = (
            _EMPTY_METADATA if metadata is None else types.MappingProxyType(metadata)
        )
        self.kw_only = kw_only
        self.doc = doc
        self._field_type: Optional[_FIELD_BASE] = None

    @recursive_repr()
    def __repr__(self) -> str:
        return (
            "Field("
            f"name={self.name!r},"
            f"type={self.type!r},"
            f"default={self.default!r},"
            f"default_factory={self.default_factory!r},"
            f"init={self.init!r},"
            f"repr={self.repr!r},"
            f"hash={self.hash!r},"
            f"compare={self.compare!r},"
            f"metadata={self.metadata!r},"
            f"kw_only={self.kw_only!r},"
            f"doc={self.doc!r},"
            f"_field_type={self._field_type}"
            ")"
        )

    # This is used to support the PEP 487 __set_name__ protocol in the
    # case where we're using a field that contains a descriptor as a
    # default value.  For details on __set_name__, see
    # https://www.python.org/dev/peps/pep-0487/#implementation-details.
    #
    # Note that in _process_class, this Field object is overwritten
    # with the default value, so the end result is a descriptor that
    # had __set_name__ called on it at the right time.
    def __set_name__(self, owner: type, name: str) -> None:
        func = getattr(type(self.default), "__set_name__", None)
        if func:
            # There is a __set_name__ method on the descriptor, call
            # it.
            func(self.default, owner, name)


class _DataclassParams:
    __slots__ = (
        "init",
        "repr",
        "eq",
        "order",
        "unsafe_hash",
        "frozen",
        "match_args",
        "kw_only",
        "slots",
        "weakref_slot",
    )

    def __init__(
        self,
        init: bool,
        repr: bool,  # noqa: A002
        eq: bool,
        order: bool,
        unsafe_hash: bool,
        frozen: bool,
        match_args: bool,
        kw_only: bool,
        slots: bool,
        weakref_slot: bool,
    ) -> None:
        self.init = init
        self.repr = repr
        self.eq = eq
        self.order = order
        self.unsafe_hash = unsafe_hash
        self.frozen = frozen
        self.match_args = match_args
        self.kw_only = kw_only
        self.slots = slots
        self.weakref_slot = weakref_slot

    def __repr__(self) -> str:
        return (
            "_DataclassParams("
            f"init={self.init!r},"
            f"repr={self.repr!r},"
            f"eq={self.eq!r},"
            f"order={self.order!r},"
            f"unsafe_hash={self.unsafe_hash!r},"
            f"frozen={self.frozen!r},"
            f"match_args={self.match_args!r},"
            f"kw_only={self.kw_only!r},"
            f"slots={self.slots!r},"
            f"weakref_slot={self.weakref_slot!r}"
            ")"
        )


# This function is used instead of exposing Field creation directly,
# so that a type checker can be told (via overloads) that this is a
# function whose type depends on its parameters.
def field(
    *,
    default: Any = MISSING,
    default_factory: Any = MISSING,
    init: bool = True,
    repr: bool = True,  # noqa: A002
    hash: Optional[bool] = None,  # noqa: A002
    compare: bool = True,
    metadata: Optional[Mapping[str, Any]] = None,
    kw_only: Any = MISSING,
    doc: Optional[str] = None,
) -> Field:
    """Return an object to identify dataclass fields.

    default is the default value of the field.  default_factory is a
    0-argument function called to initialize a field's value.  If init
    is True, the field will be a parameter to the class's __init__()
    function.  If repr is True, the field will be included in the
    object's repr().  If hash is True, the field will be included in
    the object's hash().  If compare is True, the field will be used
    in comparison functions.  metadata, if specified, must be a
    mapping which is stored but not otherwise examined by dataclass.
    If kw_only is true, the field will become a keyword-only parameter
    to __init__().  doc is an optional docstring for this field, which
    is also used for the slot if the class is created with slots=True.

    It is an error to specify both default and default_factory.
    """

    if default is not MISSING and default_factory is not MISSING:
        raise ValueError("cannot specify both default and default_factory")
    return Field(
        default, default_factory, init, repr, hash, compare, metadata, kw_only, doc
    )


def _tuple_str(obj_name: str, fields: Sequence[Field]) -> str:
    # Return a string representing each field of obj_name as a tuple
    # member.  So, if fields is ['x', 'y'] and obj_name is "self",
    # return "(self.x,self.y)".

    # Special case for the 0-tuple.
    if not fields:
        return "()"
    # Note the trailing comma, needed if this turns out to be a 1-tuple.
    return f"({','.join([f'{obj_name}.{f.name}' for f in fields])},)"


class _FuncBuilder:
    # Collects the source of all the methods we're going to add to a
    # class, then generates them with a single compile/exec when
    # add_fns_to_class() is called.  This is dramatically faster than
    # one exec per method (CPython 3.13, gh-107550).  All generated
    # functions become siblings in one __create_fn__ closure, so they
    # share the closed-over locals (every name is dunder-prefixed and
    # method-specific, so there are no collisions).

    def __init__(self, globals: Dict[str, Any]) -> None:  # noqa: A002
        self.names: List[str] = []
        self.src: List[str] = []
        self.globals = globals
        self.locals: Dict[str, Any] = {}
        self.overwrite_errors: Dict[str, Any] = {}
        self.unconditional_adds: Dict[str, bool] = {}
        self.annotation_fields: Dict[str, List[Field]] = {}

    def add_fn(
        self,
        name: str,
        args: Sequence[str],
        body: Sequence[str],
        *,
        locals: Optional[Dict[str, Any]] = None,  # noqa: A002
        return_type: Any = MISSING,
        overwrite_error: Any = False,
        unconditional_add: bool = False,
        decorator: Optional[str] = None,
        annotation_fields: Optional[List[Field]] = None,
    ) -> None:
        if locals is not None:
            self.locals.update(locals)

        # Keep track if this method is allowed to be overwritten if it
        # already exists in the class.  The error is method-specific,
        # so keep it with the name.  We'll use this when we generate
        # all of the functions in the add_fns_to_class call.
        # overwrite_error is either True, in which case we'll raise an
        # error, or it's a string, in which case we'll raise an error
        # and append this string.
        if overwrite_error:
            self.overwrite_errors[name] = overwrite_error

        # Should this function always overwrite anything that's
        # already in the class?  The default is to not overwrite a
        # function that already exists.
        if unconditional_add:
            self.unconditional_adds[name] = True

        self.names.append(name)

        if annotation_fields is not None:
            self.annotation_fields[name] = annotation_fields

        if return_type is not MISSING:
            self.locals[f"__dataclass_{name}_return_type__"] = return_type
            return_annotation = f"->__dataclass_{name}_return_type__"
        else:
            return_annotation = ""
        args_str = ",".join(args)
        body_str = "\n".join(body)

        # Compute the text of the entire function, add it to the text
        # we're generating.
        decoration = f" {decorator}\n" if decorator else ""
        self.src.append(
            f"{decoration} def {name}({args_str}){return_annotation}:\n{body_str}"
        )

    def add_fns_to_class(self, cls: type) -> None:
        # The source to all of the functions we're generating.
        fns_src = "\n".join(self.src)

        # The locals they use.
        local_vars = ",".join(self.locals.keys())

        # The names of all of the functions, used for the return value
        # of the outer function.  Need to handle the 0-tuple specially.
        if len(self.names) == 0:
            return_names = "()"
        else:
            return_names = f"({','.join(self.names)},)"

        # txt is the entire function we're going to execute, including
        # the bodies of the functions we're defining.  Here's a greatly
        # simplified version:
        # def __create_fn__():
        #  def __init__(self, x, y):
        #   self.x = x
        #   self.y = y
        #  @recursive_repr
        #  def __repr__(self):
        #   return f"cls(x={self.x!r},y={self.y!r})"
        # return __init__,__repr__
        txt = f"def __create_fn__({local_vars}):\n{fns_src}\n return {return_names}"
        ns: Dict[str, Any] = {}
        # exec() of generated source is how dataclasses builds __init__
        # and friends; the text is assembled here, never user-supplied.
        exec(txt, self.globals, ns)  # noqa: S102
        fns = ns["__create_fn__"](**self.locals)

        # Now that we've generated the functions, assign them into cls.
        for name, fn in zip(self.names, fns):
            fn.__qualname__ = f"{cls.__qualname__}.{fn.__name__}"
            if sys.version_info >= (3, 14) and name in self.annotation_fields:
                fn.__annotate__ = _make_annotate_function(
                    cls, name, self.annotation_fields[name]
                )
            if self.unconditional_adds.get(name, False):
                setattr(cls, name, fn)
            else:
                already_exists = _set_new_attribute(cls, name, fn)

                # See if it's an error to overwrite this particular
                # function.
                if already_exists:
                    msg_extra = self.overwrite_errors.get(name)
                    if msg_extra:
                        error_msg = (
                            f"Cannot overwrite attribute {fn.__name__} "
                            f"in class {cls.__name__}"
                        )
                        if msg_extra is not True:
                            error_msg = f"{error_msg} {msg_extra}"

                        raise TypeError(error_msg)


def _get_annotations(cls: type) -> Dict[str, Any]:
    # Return the annotations defined in this class (not in base
    # classes), without failing on names that can't be resolved yet.
    if sys.version_info >= (3, 14):
        # Annotations are evaluated lazily (PEP 649/749), so they're not
        # in the class's __dict__.  Unresolvable names become
        # annotationlib.ForwardRef objects.
        return annotationlib.get_annotations(
            cls, format=annotationlib.Format.FORWARDREF
        )
    annotations: Dict[str, Any] = cls.__dict__.get("__annotations__", {})
    return annotations


if sys.version_info >= (3, 14):

    def _make_annotate_function(
        __class__: type,
        method_name: str,
        annotation_fields: List[Field],
    ) -> Callable[[Any], Dict[str, Any]]:
        # Create an __annotate__ function (PEP 649) for a generated
        # method that takes the given fields as parameters and returns
        # None.  The annotations are looked up in the classes that
        # define the fields, so that forward references are resolved
        # when the annotations are requested, and so that the STRING
        # format doesn't show our internal type names (gh-137530).
        #
        # The parameter is called __class__ so that _add_slots() can
        # redirect the closure to the new class.

        def __annotate__(format: Any) -> Dict[str, Any]:  # noqa: A002, N807
            formats = annotationlib.Format
            if format not in (formats.VALUE, formats.FORWARDREF, formats.STRING):
                raise NotImplementedError(format)

            cls_annotations: Dict[str, Any] = {}
            for base in reversed(__class__.__mro__):
                if _FIELDS in base.__dict__:
                    cls_annotations.update(
                        annotationlib.get_annotations(base, format=format)
                    )

            annotations: Dict[str, Any] = {}
            for f in annotation_fields:
                # gh-142214: the annotation may be missing in unusual
                # dynamic cases.  If so, just skip it.
                if f.name in cls_annotations:
                    a_type = cls_annotations[f.name]
                    # As for Field.type, show InitVar[T] as T.
                    annotations[f.name] = (
                        a_type.type if type(a_type) is InitVar else a_type
                    )
            annotations["return"] = "None" if format == formats.STRING else None
            return annotations

        # A flag for _add_slots(), which needs to update this function.
        setattr(__annotate__, "__generated_by_dataclasses__", True)  # noqa: B010
        __annotate__.__qualname__ = (
            f"{__class__.__qualname__}.{method_name}.__annotate__"
        )
        return __annotate__


def _field_assign(frozen: bool, name: str, value: str, self_name: str) -> str:
    # If we're a frozen class, then assign to our fields in __init__
    # via __dataclass_builtins_object__.__setattr__.  Otherwise, just
    # use a simple assignment.
    #
    # self_name is what "self" is called in this function: don't
    # hard-code "self", since that might be a field name.
    if frozen:
        return (
            f"  __dataclass_builtins_object__.__setattr__({self_name},{name!r},{value})"
        )
    return f"  {self_name}.{name}={value}"


def _field_init(
    f: Field,
    frozen: bool,
    globals: Dict[str, Any],  # noqa: A002
    self_name: str,
    slots: bool,
) -> Optional[str]:
    # Return the text of the line in the body of __init__ that will
    # initialize this field.

    default_name = f"__dataclass_dflt_{f.name}__"
    if f.default_factory is not MISSING:
        if f.init:
            # This field has a default factory.  If a parameter is
            # given, use it.  If not, call the factory.
            globals[default_name] = f.default_factory
            value = (
                f"{default_name}() "
                f"if {f.name} is __dataclass_HAS_DEFAULT_FACTORY__ "
                f"else {f.name}"
            )
        else:
            # This is a field that's not in the __init__ params, but
            # has a default factory function.  It needs to be
            # initialized here by calling the factory function,
            # because there's no other way to initialize it.

            # For a field initialized with a default=defaultvalue, the
            # class dict just has the default value
            # (cls.fieldname=defaultvalue).  But that won't work for a
            # default factory, the factory must be called in __init__
            # and we must assign that to self.fieldname.  We can't
            # fall back to the class dict's value, both because it's
            # not set, and because it might be different per-class
            # (which, after all, is why we have a factory function!).

            globals[default_name] = f.default_factory
            value = f"{default_name}()"
    else:
        # No default factory.
        if f.init:
            if f.default is MISSING:
                # There's no default, just do an assignment.
                value = f.name
            elif f.default is not MISSING:
                globals[default_name] = f.default
                value = f.name
        else:
            # If the class has slots, then initialize this field.
            if slots and f.default is not MISSING:
                globals[default_name] = f.default
                value = default_name
            else:
                # This field does not need initialization: reading from
                # it will just use the class attribute that contains
                # the default.  Signify that to the caller by
                # returning None.
                return None

    # Only test this now, so that we can create variables for the
    # default.  However, return None to signify that we're not going
    # to actually do the assignment statement for InitVars.
    if f._field_type is _FIELD_INITVAR:
        return None

    # Now, actually generate the field assignment.
    return _field_assign(frozen, f.name, value, self_name)


def _init_param(f: Field) -> str:
    # Return the __init__ parameter string for this field.  For
    # example, the equivalent of 'x:int=3' (except instead of 'int',
    # reference a variable set to int, and instead of '3', reference a
    # variable set to 3).
    if f.default is MISSING and f.default_factory is MISSING:
        # There's no default, and no default_factory, just output the
        # variable name and type.
        default = ""
    elif f.default is not MISSING:
        # There's a default, this will be the name that's used to look
        # it up.
        default = f"=__dataclass_dflt_{f.name}__"
    elif f.default_factory is not MISSING:
        # There's a factory function.  Set a marker.
        default = "=__dataclass_HAS_DEFAULT_FACTORY__"
    return f"{f.name}:__dataclass_type_{f.name}__{default}"


def _fields_in_init_order(
    fields: List[Field],
) -> Tuple[Tuple[Field, ...], Tuple[Field, ...]]:
    # Returns a tuple of (std_fields, kw_only_fields).
    # std_fields are fields with init=True that are not kw_only.
    # kw_only_fields are fields with init=True that are kw_only.
    return (
        tuple(f for f in fields if f.init and not f.kw_only),
        tuple(f for f in fields if f.init and f.kw_only),
    )


def _init_fn(
    fields: List[Field],
    std_fields: Tuple[Field, ...],
    kw_only_fields: Tuple[Field, ...],
    frozen: bool,
    has_post_init: bool,
    self_name: str,
    func_builder: _FuncBuilder,
    slots: bool = False,
) -> None:
    # fields contains both real fields and InitVar pseudo-fields.

    # Make sure we don't have fields without defaults following fields
    # with defaults.  This actually would be caught when exec-ing the
    # function source code, but catching it here gives a better error
    # message, and future-proofs us in case we build up the function
    # using ast.
    seen_default = None
    for f in std_fields:
        # Only consider the non-kw-only fields in the __init__ call.
        if f.init:
            if not (f.default is MISSING and f.default_factory is MISSING):
                seen_default = f
            elif seen_default:
                raise TypeError(
                    f"non-default argument {f.name!r} follows "
                    f"default argument {seen_default.name!r}"
                )

    locals = {f"__dataclass_type_{f.name}__": f.type for f in fields}  # noqa: A001
    locals.update(
        {
            "__dataclass_HAS_DEFAULT_FACTORY__": _HAS_DEFAULT_FACTORY,
            "__dataclass_builtins_object__": object,
        }
    )

    body_lines = []
    for f in fields:
        line = _field_init(f, frozen, locals, self_name, slots)
        # line is None means that this field doesn't require
        # initialization (it's a pseudo-field).  Just skip it.
        if line:
            body_lines.append(line)

    # Does this class have a post-init function?
    if has_post_init:
        params_str = ",".join(f.name for f in fields if f._field_type is _FIELD_INITVAR)
        body_lines.append(f"  {self_name}.{_POST_INIT_NAME}({params_str})")

    # If no body lines, use 'pass'.
    if not body_lines:
        body_lines = ["  pass"]

    # Build the parameter list: std fields first, then kw_only fields
    # after a '*' separator.
    _init_params = [_init_param(f) for f in std_fields]
    if kw_only_fields:
        _init_params += ["*"]
        _init_params += [_init_param(f) for f in kw_only_fields]

    func_builder.add_fn(
        "__init__",
        [self_name, *_init_params],
        body_lines,
        locals=locals,
        return_type=None,
        annotation_fields=[f for f in fields if f.init],
    )


def _frozen_set_del_attr(
    cls: type, fields: List[Field], func_builder: _FuncBuilder
) -> None:
    locals = {"__class__": cls, "FrozenInstanceError": FrozenInstanceError}  # noqa: A001
    condition = "type(self) is __class__"
    if fields:
        condition += " or name in {" + ", ".join(repr(f.name) for f in fields) + "}"

    func_builder.add_fn(
        "__setattr__",
        ("self", "name", "value"),
        (
            f"  if {condition}:",
            '   raise FrozenInstanceError(f"cannot assign to field {name!r}")',
            "  super(__class__, self).__setattr__(name, value)",
        ),
        locals=locals,
        overwrite_error=True,
    )
    func_builder.add_fn(
        "__delattr__",
        ("self", "name"),
        (
            f"  if {condition}:",
            '   raise FrozenInstanceError(f"cannot delete field {name!r}")',
            "  super(__class__, self).__delattr__(name)",
        ),
        locals=locals,
        overwrite_error=True,
    )


def _is_classvar(a_type: Any, typing: Any) -> bool:
    # This test uses typing internals, but it's the best way to test
    # if this is a ClassVar.  Python 3.6 represents ClassVar[T] as an
    # instance of typing._ClassVar; 3.7+ removed that class and uses a
    # _GenericAlias with __origin__ set to ClassVar (this is the same
    # check CPython's own dataclasses uses, unchanged from 3.7 through
    # at least 3.13).
    if hasattr(typing, "_ClassVar"):
        return type(a_type) is typing._ClassVar
    return a_type is typing.ClassVar or (
        type(a_type) is typing._GenericAlias and a_type.__origin__ is typing.ClassVar
    )


def _is_kw_only(a_type: Any, dataclasses: Any) -> bool:
    return a_type is dataclasses.KW_ONLY


def _is_initvar(a_type: Any, dataclasses: Any) -> bool:
    # The module we're checking against is the module we're
    # currently in (dataclasses.py).
    return a_type is dataclasses.InitVar or type(a_type) is dataclasses.InitVar


def _get_type_from_annotation(annotation: Any, cls: type) -> Any:
    # If annotation is a string, loosely parse it and return the object
    # that it refers to, ignoring any subscript, or None if there's no
    # such object.  Anything but a string is returned as is.

    # We can't perform a full type hint evaluation at the point where
    # @dataclass was invoked because the class's module is not fully
    # initialized yet.  So we resort to parsing the string annotation
    # using a regexp, and extracting the type before the first square
    # bracket (CPython 3.15).

    # - annotation is a type annotation
    # - cls is the class that this annotation was found in

    # Since this test does not do a local namespace lookup (and
    # instead only a module (global) lookup), there are some things it
    # gets wrong.

    # With string annotations, cv0 will be detected as a ClassVar:
    #   CV = ClassVar
    #   @dataclass
    #   class C0:
    #     cv0: CV

    # But in this example cv1 will not be detected as a ClassVar:
    #   @dataclass
    #   class C1:
    #     CV = ClassVar
    #     cv1: CV

    # In C1, the code in this function (_get_type_from_annotation) will look up "CV" in
    # the module and not find it, so it will not consider cv1 as a
    # ClassVar.  This is a fairly obscure corner case, and the best
    # way to fix it would be to eval() the string "CV" with the
    # correct global and local namespaces.  However that would involve
    # a eval() penalty for every single field of every dataclass
    # that's defined.  It was judged not worth it.

    if not isinstance(annotation, str):
        return annotation

    match = _MODULE_IDENTIFIER_RE.match(annotation)
    if not match:
        return None

    obj: Any = sys.modules.get(cls.__module__)
    for name in match.group(1).split("."):
        try:
            obj = getattr(obj, name.strip(), None)
        except Exception:  # noqa: BLE001
            # A module's __getattr__() can do anything.  Ignore names
            # that cannot be resolved.
            return None
        if obj is None:
            return None
    return obj


def _get_field(cls: type, a_name: str, a_type: Any, default_kw_only: bool) -> Field:
    # Return a Field object for this field name and type.  ClassVars
    # and InitVars are also returned, but marked as such (see
    # f._field_type).
    # default_kw_only is the value of kw_only to use if there isn't a
    # field() that defines it.

    # If the default value isn't derived from Field, then it's only a
    # normal default value.  Convert it to a Field().
    default = getattr(cls, a_name, MISSING)
    if isinstance(default, Field):
        f = default
    else:
        if isinstance(default, types.MemberDescriptorType):
            # This is a field in __slots__, so it has no default value.
            default = MISSING
        f = field(default=default)

    # Only at this point do we know the name and the type.  Set them.
    f.name = a_name
    f.type = a_type

    # Assume it's a normal field until proven otherwise.  We're next
    # going to decide if it's a ClassVar or InitVar, everything else
    # is just a normal field.
    f._field_type = _FIELD

    # In addition to checking for actual types here, also check for
    # string annotations.  get_type_hints() won't always work for us
    # (see https://github.com/python/typing/issues/508 for example),
    # plus it's expensive and would require an eval for every string
    # annotation.  So, make a best effort to see if this is a ClassVar
    # or InitVar using regex's and checking that the thing referenced
    # is actually of the correct type.

    # For the complete discussion, see https://bugs.python.org/issue33453
    resolved_type = _get_type_from_annotation(a_type, cls)

    # If typing has not been imported, then it's impossible for any
    # annotation to be a ClassVar.  So, only look for ClassVar if
    # typing has been imported by any module (not necessarily cls's
    # module).
    typing = sys.modules.get("typing")
    if typing and _is_classvar(resolved_type, typing):
        f._field_type = _FIELD_CLASSVAR

    # If the type is InitVar, or if it's a matching string annotation,
    # then it's an InitVar.
    if f._field_type is _FIELD:
        # The module we're checking against is the module we're
        # currently in (dataclasses.py).
        dataclasses = sys.modules[__name__]
        if _is_initvar(resolved_type, dataclasses):
            f._field_type = _FIELD_INITVAR
            # If the type is InitVar[T], extract the inner type so that
            # f.type is T rather than InitVar[T].  This matches CPython
            # 3.12+ behavior (not 3.8 which kept the InitVar wrapper).
            if type(a_type) is InitVar:
                f.type = a_type.type

    # Validations for individual fields.  This is delayed until now,
    # instead of in the Field() constructor, since only here do we
    # know the field name, which allows for better error reporting.

    # Special restrictions for ClassVar and InitVar.
    if f._field_type in (_FIELD_CLASSVAR, _FIELD_INITVAR):
        if f.default_factory is not MISSING:
            raise TypeError(f"field {f.name} cannot have a default factory")
        # Should I check for other field settings? default_factory
        # seems the most serious to check for.  Maybe add others.  For
        # example, how about init=False (or really,
        # init=<not-the-default-init-value>)?  It makes no sense for
        # ClassVar and InitVar to specify init=<anything>.

    # kw_only validation and assignment.
    if f._field_type in (_FIELD, _FIELD_INITVAR):
        # For real and InitVar fields, if kw_only wasn't specified use the
        # default value.
        if f.kw_only is MISSING:
            f.kw_only = default_kw_only
    else:
        # Make sure kw_only isn't set for ClassVars
        if f.kw_only is not MISSING:
            raise TypeError(f"field {f.name} is a ClassVar but specifies kw_only")

    # For real fields, disallow mutable defaults for known types.
    if f._field_type is _FIELD and f.default.__class__.__hash__ is None:
        raise ValueError(
            f"mutable default {type(f.default)} for field "
            f"{f.name} is not allowed: use default_factory"
        )

    return f


def _set_new_attribute(cls: type, name: str, value: Any) -> bool:
    # Never overwrites an existing attribute.  Returns True if the
    # attribute already exists.
    if name in cls.__dict__:
        return True
    setattr(cls, name, value)
    return False


# Decide if/how we're going to create a hash function.  Key is
# (unsafe_hash, eq, frozen, does-hash-exist).  Value is the action to
# take.  The common case is to do nothing, so instead of providing a
# function that is a no-op, use None to signify that.


def _hash_set_none(cls: type, fields: List[Field], func_builder: _FuncBuilder) -> None:
    # It's sort of a hack that I'm setting this here, instead of at
    # func_builder.add_fns_to_class time, but since this is an
    # exceptional case (it's not setting an attribute to a function,
    # but to a scalar value), just do it directly here.
    cls.__hash__ = None  # type: ignore[assignment]


def _hash_add(cls: type, fields: List[Field], func_builder: _FuncBuilder) -> None:
    flds = [f for f in fields if (f.compare if f.hash is None else f.hash)]
    self_tuple = _tuple_str("self", flds)
    func_builder.add_fn(
        "__hash__",
        ("self",),
        [f"  return hash({self_tuple})"],
        unconditional_add=True,
    )


def _hash_exception(cls: type, fields: List[Field], func_builder: _FuncBuilder) -> None:
    # Raise an exception.
    raise TypeError(f"Cannot overwrite attribute __hash__ in class {cls.__name__}")


#
#                +-------------------------------------- unsafe_hash?
#                |      +------------------------------- eq?
#                |      |      +------------------------ frozen?
#                |      |      |      +----------------  has-explicit-hash?
#                |      |      |      |
#                |      |      |      |        +-------  action
#                |      |      |      |        |
#                v      v      v      v        v
_hash_action = {
    (False, False, False, False): None,
    (False, False, False, True): None,
    (False, False, True, False): None,
    (False, False, True, True): None,
    (False, True, False, False): _hash_set_none,
    (False, True, False, True): None,
    (False, True, True, False): _hash_add,
    (False, True, True, True): None,
    (True, False, False, False): _hash_add,
    (True, False, False, True): _hash_exception,
    (True, False, True, False): _hash_add,
    (True, False, True, True): _hash_exception,
    (True, True, False, False): _hash_add,
    (True, True, False, True): _hash_exception,
    (True, True, True, False): _hash_add,
    (True, True, True, True): _hash_exception,
}
# See https://bugs.python.org/issue32929#msg312829 for an if-statement
# version of this table.


def _dataclass_getstate(self: Any) -> List[Any]:
    return [getattr(self, f.name) for f in fields(self)]


def _dataclass_setstate(self: Any, state: List[Any]) -> None:
    for field, value in zip(fields(self), state):
        # use setattr because dataclass may be frozen
        object.__setattr__(self, field.name, value)


def _get_slots(cls: type) -> List[str]:
    slots = cls.__dict__.get("__slots__")
    if slots is None:
        result = []
        if getattr(cls, "__weakrefoffset__", -1) != 0:
            result.append("__weakref__")
        if getattr(cls, "__dictoffset__", -1) != 0:
            result.append("__dict__")
        return result
    elif isinstance(slots, str):
        return [slots]
    elif hasattr(slots, "__next__"):
        raise TypeError(f"Slots of '{cls.__name__}' cannot be determined")
    else:
        return list(slots)


def _update_func_cell_for__class__(f: Any, oldcls: type, newcls: type) -> bool:
    # Returns True if we update a cell, else False.
    if f is None:
        # Functions in a class namespace can be None.
        return False
    try:
        idx = f.__code__.co_freevars.index("__class__")
    except ValueError:
        # This function doesn't reference __class__, so nothing to do.
        return False
    # Fix the cell to point to the new class, if it's already pointing
    # at the old class.
    closure = f.__closure__[idx]
    try:
        contents = closure.cell_contents
    except ValueError:
        # Cell is empty.
        return False
    if contents is oldcls:
        try:
            closure.cell_contents = newcls
        except AttributeError:
            # cell_contents became writable in Python 3.7
            # (bpo-30486); on 3.6 set it through the C API instead.
            import ctypes  # noqa: PLC0415

            ctypes.pythonapi.PyCell_Set(
                ctypes.py_object(closure), ctypes.py_object(newcls)
            )
        return True
    return False


def _add_slots(cls: type, is_frozen: bool, weakref_slot: bool) -> type:
    # Need to create a new class, since we can't set __slots__
    # after a class has been created.

    # Make sure __slots__ isn't already set.
    if "__slots__" in cls.__dict__:
        raise TypeError(f"{cls.__name__} already specifies __slots__")

    # gh-135228: On Python 3.14, the __dict__ and __weakref__ descriptors
    # have to be removed from the original class for it to be garbage
    # collected.  The function only exists in the versions that need it.
    clear_type_descriptors = getattr(sys, "_clear_type_descriptors", None)
    if clear_type_descriptors is not None:
        clear_type_descriptors(cls)

    # Create a new dict for our new class.
    cls_dict = dict(cls.__dict__)
    field_names = tuple(f.name for f in fields(cls))
    # Make sure slots don't overlap with those in base classes.
    inherited_slots = set(
        itertools.chain.from_iterable(map(_get_slots, cls.__mro__[1:-1]))
    )
    # The slots for our class.  Remove slots from our base classes.  Add
    # '__weakref__' if weakref_slot was given, unless it is already present.
    slots = tuple(
        itertools.filterfalse(
            inherited_slots.__contains__,
            itertools.chain(
                # gh-93521: '__weakref__' also needs to be filtered out if
                # already present in inherited_slots
                field_names,
                ("__weakref__",) if weakref_slot else (),
            ),
        ),
    )
    # If any of the fields has a docstring, __slots__ is a dict that maps
    # names to docstrings, which is where inspect.getdoc() looks.
    defined_fields = getattr(cls, _FIELDS)
    slot_docs = {slot: getattr(defined_fields.get(slot), "doc", None) for slot in slots}
    if any(doc is not None for doc in slot_docs.values()):
        cls_dict["__slots__"] = slot_docs
    else:
        cls_dict["__slots__"] = slots

    for field_name in field_names:
        # Remove our attributes, if present. They'll still be
        # available in _MARKER.
        cls_dict.pop(field_name, None)

    # Remove __dict__ itself.
    cls_dict.pop("__dict__", None)

    # Clear existing __weakref__ descriptor, it belongs to a previous type.
    cls_dict.pop("__weakref__", None)

    # And finally create the class.
    qualname = getattr(cls, "__qualname__", None)
    newcls = type(cls)(cls.__name__, cls.__bases__, cls_dict)
    if qualname is not None:
        newcls.__qualname__ = qualname

    if is_frozen:
        # Need this for pickling frozen classes with slots.
        # setattr(), not plain assignment: newcls is typed as `type`,
        # which has no __setstate__ and whose __getstate__ has a
        # different signature, so mypy rejects the direct form.
        if "__getstate__" not in cls_dict:
            setattr(newcls, "__getstate__", _dataclass_getstate)  # noqa: B010
        if "__setstate__" not in cls_dict:
            setattr(newcls, "__setstate__", _dataclass_setstate)  # noqa: B010

    # Fix up any closures which reference __class__.  This is used to
    # fix zero argument super so that it points to the correct class
    # (the newly created one, which we're returning) and not the
    # original class.  We can break out of this loop as soon as we
    # make an update, since all closures for a class will share a
    # given cell.  (gh-90562)
    for member in newcls.__dict__.values():
        # If this is a wrapped function, unwrap it, however many times
        # it has been wrapped.
        if not isinstance(member, type) and hasattr(member, "__wrapped__"):
            import inspect  # noqa: PLC0415

            member = inspect.unwrap(member)  # noqa: PLW2901

        if isinstance(member, types.FunctionType):
            if _update_func_cell_for__class__(member, cls, newcls):
                break
        elif isinstance(member, property):
            if (
                _update_func_cell_for__class__(member.fget, cls, newcls)
                or _update_func_cell_for__class__(member.fset, cls, newcls)
                or _update_func_cell_for__class__(member.fdel, cls, newcls)
            ):
                break

    if sys.version_info >= (3, 14):
        # Get new annotations, to remove references to the original
        # class from forward references.
        newcls_annotations = _get_annotations(newcls)
        for f in getattr(newcls, _FIELDS).values():
            if f.name in newcls_annotations:
                a_type = newcls_annotations[f.name]
                f.type = a_type.type if type(a_type) is InitVar else a_type

        # Fix the class reference in the generated __annotate__ function.
        init_annotate = getattr(getattr(newcls, "__init__"), "__annotate__", None)  # noqa: B009
        if getattr(init_annotate, "__generated_by_dataclasses__", False):
            _update_func_cell_for__class__(init_annotate, cls, newcls)

    return newcls


def _update_abstractmethods(cls: Any) -> None:
    # Recalculate the set of abstract methods of cls, since we may have
    # implemented some of them after the class was created.
    if sys.version_info >= (3, 10):
        abc.update_abstractmethods(cls)
        return

    # The equivalent for older versions.
    if not hasattr(cls, "__abstractmethods__"):
        # Not an abstract base class.
        return
    names = set(cls.__dict__)
    for base in cls.__bases__:
        names.update(getattr(base, "__abstractmethods__", ()))
    cls.__abstractmethods__ = frozenset(
        name
        for name in names
        if getattr(getattr(cls, name, None), "__isabstractmethod__", False)
    )


class _AutoDocstring:
    # A non-data descriptor that generates the class docstring from the
    # signature of its __init__ method on demand (CPython 3.15).  Few
    # programs read these docstrings, and computing the signature is a
    # large part of the cost of creating a dataclass.  It also lets us
    # avoid importing inspect up front.

    def __get__(self, _obj: Any, cls: Any) -> str:
        import inspect  # noqa: PLC0415

        try:
            # In some cases fetching a signature is not possible.
            # But, we surely should not fail in this case.
            if sys.version_info >= (3, 14):
                signature = inspect.signature(
                    cls, annotation_format=annotationlib.Format.FORWARDREF
                )
            else:
                signature = inspect.signature(cls)
            text_sig = str(signature).replace(" -> None", "")
        except (TypeError, ValueError):
            text_sig = ""

        doc: str = cls.__name__ + text_sig
        cls.__doc__ = doc
        return doc


_auto_docstring: Any = _AutoDocstring()


def _process_class(
    cls: type,
    init: bool,
    repr: bool,  # noqa: A002
    eq: bool,
    order: bool,
    unsafe_hash: bool,
    frozen: bool,
    match_args: bool,
    kw_only: bool,
    slots: bool = False,
    weakref_slot: bool = False,
) -> type:
    # Now that dicts retain insertion order, there's no reason to use
    # an ordered dict.  I am leveraging that ordering here, because
    # derived class fields overwrite base class fields, but the order
    # is defined by the base class, which is found first.
    fields = {}

    if cls.__module__ in sys.modules:
        globals = sys.modules[cls.__module__].__dict__  # noqa: A001
    else:
        # Theoretically this can happen if someone writes
        # a custom string to cls.__module__.  In which case
        # such dataclass won't be fully introspectable
        # (w.r.t. typing.get_type_hints) but will still function
        # correctly.
        globals = {}  # noqa: A001

    setattr(
        cls,
        _PARAMS,
        _DataclassParams(
            init,
            repr,
            eq,
            order,
            unsafe_hash,
            frozen,
            match_args,
            kw_only,
            slots,
            weakref_slot,
        ),
    )

    # Find our base classes in reverse MRO order, and exclude
    # ourselves.  In reversed order so that more derived classes
    # override earlier field definitions in base classes.  As long as
    # we're iterating over them, see if any or all are frozen.
    any_frozen_base = False
    all_frozen_bases = True
    has_dataclass_bases = False
    for b in cls.__mro__[-1:0:-1]:
        # Only process classes that have been processed by our
        # decorator.  That is, they have a _FIELDS attribute.
        base_fields = getattr(b, _FIELDS, None)
        if base_fields is not None:
            has_dataclass_bases = True
            for f in base_fields.values():
                fields[f.name] = f
            if getattr(b, _PARAMS).frozen:
                any_frozen_base = True
            else:
                all_frozen_bases = False

    # Annotations that are defined in this class (not in base
    # classes).  If __annotations__ isn't present, then this class
    # adds no new annotations.  We use this to compute fields that are
    # added by this class.
    #
    # Fields are found from cls_annotations, which is guaranteed to be
    # ordered.  Default values are from class attributes, if a field
    # has a default.  If the default value is a Field(), then it
    # contains additional info beyond (and possibly including) the
    # actual default value.  Pseudo-fields ClassVars and InitVars are
    # included, despite the fact that they're not real fields.  That's
    # dealt with later.
    cls_annotations = _get_annotations(cls)

    # Now find fields in our class.  While doing so, validate some
    # things, and set the default values (as class attributes) where
    # we can.
    cls_fields = []
    # Get a reference to this module for the _is_kw_only() test.
    KW_ONLY_seen = False  # noqa: N806
    dataclasses = sys.modules[__name__]
    for name, type in cls_annotations.items():  # noqa: A001
        # See if this is a marker to change the value of kw_only.
        if _is_kw_only(_get_type_from_annotation(type, cls), dataclasses):
            # Switch the default to kw_only=True, and ignore this
            # annotation: it's not a real field.
            if KW_ONLY_seen:
                raise TypeError(
                    f"{name!r} is KW_ONLY, but KW_ONLY has already been specified"
                )
            KW_ONLY_seen = True  # noqa: N806
            kw_only = True
        else:
            # Otherwise it's a field of some type.
            cls_fields.append(_get_field(cls, name, type, kw_only))

    for f in cls_fields:
        fields[f.name] = f

        # If the class attribute (which is the default value for this
        # field) exists and is of type 'Field', replace it with the
        # real default.  This is so that normal class introspection
        # sees a real default value, not a Field.
        if isinstance(getattr(cls, f.name, None), Field):
            if f.default is MISSING:
                # If there's no default, delete the class attribute.
                # This happens if we specify field(repr=False), for
                # example (that is, we specified a field object, but
                # no default value).  Also if we're using a default
                # factory.  The class attribute should not be set at
                # all in the post-processed class.
                delattr(cls, f.name)
            else:
                setattr(cls, f.name, f.default)

    # Do we have any Field members that don't also have annotations?
    for name, value in cls.__dict__.items():
        if isinstance(value, Field) and name not in cls_annotations:
            raise TypeError(f"{name!r} is a field but has no type annotation")

    # Check rules that apply if we are derived from any dataclasses.
    if has_dataclass_bases:
        # Raise an exception if any of our bases are frozen, but we're not.
        if any_frozen_base and not frozen:
            raise TypeError("cannot inherit non-frozen dataclass from a frozen one")

        # Raise an exception if we're frozen, but any of our bases aren't.
        if frozen and not all_frozen_bases:
            raise TypeError("cannot inherit frozen dataclass from a non-frozen one")

    # Remember all of the fields on our class (including bases).  This
    # also marks this class as being a dataclass.
    setattr(cls, _FIELDS, fields)

    # Was this class defined with an explicit __hash__?  Note that if
    # __eq__ is defined in this class, then python will automatically
    # set __hash__ to None.  This is a heuristic, as it's possible
    # that such a __hash__ == None was not auto-generated, but it
    # close enough.
    class_hash = cls.__dict__.get("__hash__", MISSING)
    has_explicit_hash = not (
        class_hash is MISSING or (class_hash is None and "__eq__" in cls.__dict__)
    )

    # If we're generating ordering methods, we must be generating the
    # eq methods.
    if order and not eq:
        raise ValueError("eq must be true if order is true")

    # Include InitVars and regular fields (so, not ClassVars).  This is
    # initialized here, outside of the "if init:" test, because
    # std_init_fields is used with match_args, below.
    all_init_fields = [
        f for f in fields.values() if f._field_type in (_FIELD, _FIELD_INITVAR)
    ]
    (std_init_fields, kw_only_init_fields) = _fields_in_init_order(all_init_fields)

    func_builder = _FuncBuilder(globals)

    if init:
        # Does this class have a post-init function?
        has_post_init = hasattr(cls, _POST_INIT_NAME)

        _init_fn(
            all_init_fields,
            std_init_fields,
            kw_only_init_fields,
            frozen,
            has_post_init,
            # The name to use for the "self"
            # param in __init__.  Use "self"
            # if possible.
            "__dataclass_self__" if "self" in fields else "self",
            func_builder,
            slots,
        )

    # Set __match_args__ if match_args is true and __init__ is being
    # generated.  Use the std_init_fields (non-kw-only) for this.
    if match_args:
        _set_new_attribute(
            cls, "__match_args__", tuple(f.name for f in std_init_fields)
        )

    # Get the fields as a list, and include only real fields.  This is
    # used in all of the following methods.
    field_list = [f for f in fields.values() if f._field_type is _FIELD]

    if repr:
        flds = [f for f in field_list if f.repr]
        func_builder.add_fn(
            "__repr__",
            ("self",),
            [
                '  return f"{self.__class__.__qualname__}('
                + ", ".join([f"{f.name}={{self.{f.name}!r}}" for f in flds])
                + ')"'
            ],
            locals={"__dataclasses_recursive_repr": recursive_repr},
            decorator="@__dataclasses_recursive_repr()",
        )

    if eq:
        # Create __eq__ method.  There's no need for a __ne__ method,
        # since python will call __eq__ and negate it.  The
        # self-identity short-circuit is checked before the class
        # check to avoid unnecessary work; matches CPython 3.13
        # (gh-109870).
        flds = [f for f in field_list if f.compare]
        terms = [f"self.{f.name}==other.{f.name}" for f in flds]
        field_comparisons = " and ".join(terms) or "True"
        func_builder.add_fn(
            "__eq__",
            ("self", "other"),
            [
                "  if self is other:",
                "   return True",
                "  if other.__class__ is self.__class__:",
                f"   return {field_comparisons}",
                "  return NotImplemented",
            ],
        )

    if order:
        # Create and set the ordering methods.
        flds = [f for f in field_list if f.compare]
        self_tuple = _tuple_str("self", flds)
        other_tuple = _tuple_str("other", flds)
        for name, op in [
            ("__lt__", "<"),
            ("__le__", "<="),
            ("__gt__", ">"),
            ("__ge__", ">="),
        ]:
            # Create a comparison function.  If the fields in the
            # object are named 'x' and 'y', then self_tuple is the
            # string '(self.x,self.y)' and other_tuple is the string
            # '(other.x,other.y)'.
            func_builder.add_fn(
                name,
                ("self", "other"),
                [
                    "  if other.__class__ is self.__class__:",
                    f"   return {self_tuple}{op}{other_tuple}",
                    "  return NotImplemented",
                ],
                overwrite_error="Consider using functools.total_ordering",
            )

    _set_new_attribute(cls, "__replace__", _replace)

    if frozen:
        _frozen_set_del_attr(cls, field_list, func_builder)

    # Decide if/how we're going to create a hash function.
    hash_action = _hash_action[
        bool(unsafe_hash), bool(eq), bool(frozen), has_explicit_hash
    ]
    if hash_action:
        cls.__hash__ = hash_action(cls, field_list, func_builder)  # type: ignore[assignment]

    # Generate the methods and add them to the class.
    func_builder.add_fns_to_class(cls)

    if not cls.__doc__:
        # Create the class doc-string lazily, via the descriptor protocol.
        cls.__doc__ = _auto_docstring

    if slots:
        cls = _add_slots(cls, frozen, weakref_slot)
    elif weakref_slot:
        raise TypeError("weakref_slot requires slots=True")

    _update_abstractmethods(cls)

    return cls


# _cls should never be specified by keyword, so start it with an
# underscore.  The presence of _cls is used to detect if this
# decorator is being called with parameters or not.
def dataclass(
    _cls: Optional[type] = None,
    *,
    init: bool = True,
    repr: bool = True,  # noqa: A002
    eq: bool = True,
    order: bool = False,
    unsafe_hash: bool = False,
    frozen: bool = False,
    match_args: bool = True,
    kw_only: bool = False,
    slots: bool = False,
    weakref_slot: bool = False,
) -> Any:
    """Returns the same class as was passed in, with dunder methods
    added based on the fields defined in the class.

    Examines PEP 526 __annotations__ to determine fields.

    If init is true, an __init__() method is added to the class. If repr
    is true, a __repr__() method is added. If eq is true, an __eq__()
    method is added. If order is true, rich comparison dunder methods are
    added. If unsafe_hash is true, a __hash__() method is added. If frozen
    is true, fields may not be assigned to after instance creation. If
    match_args is true, the __match_args__ tuple is added. If kw_only is
    true, then by default all fields are keyword-only. If slots is true, a
    new class with a __slots__ attribute is returned, and if weakref_slot
    is also true, that __slots__ includes __weakref__ so instances can be
    weakly referenced.
    """

    def wrap(cls: type) -> type:
        return _process_class(
            cls,
            init,
            repr,
            eq,
            order,
            unsafe_hash,
            frozen,
            match_args,
            kw_only,
            slots,
            weakref_slot,
        )

    # See if we're being called as @dataclass or @dataclass().
    if _cls is None:
        # We're called with parens.
        return wrap

    # We're called as @dataclass without parens.
    return wrap(_cls)


def fields(class_or_instance: Any) -> Tuple[Field, ...]:
    """Return a tuple describing the fields of this dataclass.

    Accepts a dataclass or an instance of one. Tuple elements are of
    type Field.
    """

    # Might it be worth caching this, per class?
    try:
        fields = getattr(class_or_instance, _FIELDS)
    except AttributeError:
        raise TypeError("must be called with a dataclass type or instance") from None

    # Exclude pseudo-fields.  Note that fields is sorted by insertion
    # order, so the order of the tuple is as the fields were defined.
    return tuple(f for f in fields.values() if f._field_type is _FIELD)


def _is_dataclass_instance(obj: Any) -> bool:
    """Returns True if obj is an instance of a dataclass."""
    return hasattr(type(obj), _FIELDS)


def is_dataclass(obj: Any) -> bool:
    """Returns True if obj is a dataclass or an instance of a
    dataclass."""
    cls = obj if isinstance(obj, type) else type(obj)
    return hasattr(cls, _FIELDS)


def asdict(obj: Any, *, dict_factory: Callable[..., Any] = dict) -> Any:
    """Return the fields of a dataclass instance as a new dictionary mapping
    field names to field values.

    Example usage:

      @dataclass
      class C:
          x: int
          y: int

      c = C(1, 2)
      assert asdict(c) == {'x': 1, 'y': 2}

    If given, 'dict_factory' will be used instead of built-in dict.
    The function applies recursively to field values that are
    dataclass instances. This will also look into built-in containers:
    tuples, lists, dicts, and frozendicts.
    """
    if not _is_dataclass_instance(obj):
        raise TypeError("asdict() should be called on dataclass instances")
    return _asdict_inner(obj, dict_factory)


def _asdict_inner(obj: Any, dict_factory: Callable[..., Any]) -> Any:
    obj_type = type(obj)
    if obj_type in _ATOMIC_TYPES:
        return obj
    elif hasattr(obj_type, _FIELDS):
        # dataclass instance: fast path for the common case
        if dict_factory is dict:
            return {
                f.name: _asdict_inner(getattr(obj, f.name), dict) for f in fields(obj)
            }
        else:
            return dict_factory(
                [
                    (f.name, _asdict_inner(getattr(obj, f.name), dict_factory))
                    for f in fields(obj)
                ]
            )
    # handle the builtin types first for speed; subclasses handled below
    elif obj_type is list:
        return [_asdict_inner(v, dict_factory) for v in obj]
    elif obj_type is dict:
        return {
            _asdict_inner(k, dict_factory): _asdict_inner(v, dict_factory)
            for k, v in obj.items()
        }
    elif obj_type is tuple:
        return tuple([_asdict_inner(v, dict_factory) for v in obj])
    elif issubclass(obj_type, tuple):
        if hasattr(obj, "_fields"):
            # obj is a namedtuple.  Recurse into it, but the returned
            # object is another namedtuple of the same type.  This is
            # similar to how other list- or tuple-derived classes are
            # treated (see below), but we just need to create them
            # differently because a namedtuple's __new__ needs to be
            # called differently (see bpo-34363).
            return obj_type(*[_asdict_inner(v, dict_factory) for v in obj])
        else:
            return obj_type(_asdict_inner(v, dict_factory) for v in obj)
    elif issubclass(obj_type, _DICT_TYPES):
        if hasattr(obj_type, "default_factory"):
            # obj is a defaultdict, which has a different constructor from
            # dict as it requires the default_factory as its first arg.
            result = obj_type(obj.default_factory)
            for k, v in obj.items():
                result[_asdict_inner(k, dict_factory)] = _asdict_inner(v, dict_factory)
            return result
        return obj_type(
            (_asdict_inner(k, dict_factory), _asdict_inner(v, dict_factory))
            for k, v in obj.items()
        )
    elif issubclass(obj_type, list):
        # Assume we can create an object of this type by passing in a
        # generator.
        return obj_type(_asdict_inner(v, dict_factory) for v in obj)
    else:
        return copy.deepcopy(obj)


def astuple(obj: Any, *, tuple_factory: Callable[..., Any] = tuple) -> Any:
    """Return the fields of a dataclass instance as a new tuple of field values.

    Example usage::

      @dataclass
      class C:
          x: int
          y: int

    c = C(1, 2)
    assert astuple(c) == (1, 2)

    If given, 'tuple_factory' will be used instead of built-in tuple.
    The function applies recursively to field values that are
    dataclass instances. This will also look into built-in containers:
    tuples, lists, dicts, and frozendicts.
    """

    if not _is_dataclass_instance(obj):
        raise TypeError("astuple() should be called on dataclass instances")
    return _astuple_inner(obj, tuple_factory)


def _astuple_inner(obj: Any, tuple_factory: Callable[..., Any]) -> Any:
    if type(obj) in _ATOMIC_TYPES:
        return obj
    elif _is_dataclass_instance(obj):
        return tuple_factory(
            [_astuple_inner(getattr(obj, f.name), tuple_factory) for f in fields(obj)]
        )
    elif isinstance(obj, tuple) and hasattr(obj, "_fields"):
        # obj is a namedtuple.  Recurse into it, but the returned
        # object is another namedtuple of the same type (see
        # bpo-34363 and _asdict_inner above).
        return type(obj)(*[_astuple_inner(v, tuple_factory) for v in obj])
    elif isinstance(obj, (list, tuple)):
        return type(obj)(_astuple_inner(v, tuple_factory) for v in obj)
    elif isinstance(obj, _DICT_TYPES):
        if hasattr(type(obj), "default_factory"):
            # obj is a defaultdict, see _asdict_inner above.
            result = type(obj)(obj.default_factory)
            for k, v in obj.items():
                result[_astuple_inner(k, tuple_factory)] = _astuple_inner(
                    v, tuple_factory
                )
            return result
        return type(obj)(
            (_astuple_inner(k, tuple_factory), _astuple_inner(v, tuple_factory))
            for k, v in obj.items()
        )
    else:
        return copy.deepcopy(obj)


def make_dataclass(
    cls_name: str,
    fields: Sequence[Any],
    *,
    bases: Tuple[type, ...] = (),
    namespace: Optional[Dict[str, Any]] = None,
    init: bool = True,
    repr: bool = True,  # noqa: A002
    eq: bool = True,
    order: bool = False,
    unsafe_hash: bool = False,
    frozen: bool = False,
    match_args: bool = True,
    kw_only: bool = False,
    slots: bool = False,
    weakref_slot: bool = False,
    module: Optional[str] = None,
    qualname: Optional[str] = None,
    decorator: Optional[Callable[..., Any]] = None,
) -> Any:
    """Return a new dynamically created dataclass.

    The dataclass name will be 'cls_name'.  'fields' is an iterable
    of either (name), (name, type) or (name, type, Field) objects. If type is
    omitted, use the string 'typing.Any'.  Field objects are created by
    the equivalent of calling 'field(name, type [, Field-info])'.

      C = make_dataclass('C', ['x', ('y', int), ('z', int, field(init=False))], bases=(Base,))

    is equivalent to:

      @dataclass
      class C(Base):
          x: 'typing.Any'
          y: int
          z: int = field(init=False)

    For the bases and namespace parameters, see the builtin type() function.

    The parameters init, repr, eq, order, unsafe_hash, frozen, match_args,
    kw_only, slots, and weakref_slot are passed to dataclass().  If decorator
    is given, it is used instead of the default dataclass() decorator.

    If module is given, the '__module__' attribute of the dataclass is set to
    that value; by default it is the module of the caller.  If qualname is
    given, the '__qualname__' attribute is set to that value; by default it is
    'cls_name'.
    """

    if namespace is None:
        namespace = {}
    else:
        # Copy namespace since we're going to mutate it.
        namespace = namespace.copy()

    # While we're looking through the field names, validate that they
    # are identifiers, are not keywords, and not duplicates.
    seen = set()
    anns = {}
    for item in fields:
        if isinstance(item, str):
            name = item
            tp = "typing.Any"
        elif len(item) == 2:
            (
                name,
                tp,
            ) = item
        elif len(item) == 3:
            name, tp, spec = item
            namespace[name] = spec
        else:
            raise TypeError(f"Invalid field: {item!r}")

        if not isinstance(name, str) or not name.isidentifier():
            raise TypeError(f"Field names must be valid identifiers: {name!r}")
        if keyword.iskeyword(name):
            raise TypeError(f"Field names must not be keywords: {name!r}")
        if name in seen:
            raise TypeError(f"Field name duplicated: {name!r}")

        seen.add(name)
        anns[name] = tp

    namespace["__annotations__"] = anns
    # We use `types.new_class()` instead of simply `type()` to allow dynamic creation
    # of generic dataclassses.
    assert namespace is not None  # noqa: S101
    _ns = namespace
    cls = types.new_class(cls_name, bases, {}, lambda ns: ns.update(_ns))

    # For pickling to work, the __module__ variable needs to be set to
    # the module where the dataclass is created.
    if module is None:
        try:
            module = sys._getframe(1).f_globals.get("__name__", "__main__")
        except (AttributeError, ValueError):
            # Not all implementations have sys._getframe().
            module = None
    if module is not None:
        cls.__module__ = module

    if qualname:
        cls.__qualname__ = qualname

    if decorator is None:
        decorator = dataclass
    return decorator(
        cls,
        init=init,
        repr=repr,
        eq=eq,
        order=order,
        unsafe_hash=unsafe_hash,
        frozen=frozen,
        match_args=match_args,
        kw_only=kw_only,
        slots=slots,
        weakref_slot=weakref_slot,
    )


def replace(obj: Any, **changes: Any) -> Any:
    """Return a new object replacing specified fields with new values.

    This is especially useful for frozen classes.  Example usage:

      @dataclass(frozen=True)
      class C:
          x: int
          y: int

      c = C(1, 2)
      c1 = replace(c, x=3)
      assert c1.x == 3 and c1.y == 2
    """

    if not _is_dataclass_instance(obj):
        raise TypeError("replace() should be called on dataclass instances")
    return _replace(obj, **changes)


# Also added to dataclasses as __replace__(), for copy.replace() (CPython
# 3.13).  The odd parameter name is there to not collide with field names;
# positional-only parameters don't exist before Python 3.8.
def _replace(__dataclass_self__: Any, **changes: Any) -> Any:
    # We're going to mutate 'changes', but that's okay because it's a
    # new dict, even if called with 'replace(obj, **my_changes)'.

    # It's an error to have init=False fields in 'changes'.
    # If a field is not in 'changes', read its value from the provided object.

    for f in getattr(__dataclass_self__, _FIELDS).values():
        # Only consider normal fields or InitVars.
        if f._field_type is _FIELD_CLASSVAR:
            continue

        if not f.init:
            # Error if this field is specified in changes.
            if f.name in changes:
                raise TypeError(
                    f"field {f.name} is declared with "
                    "init=False, it cannot be specified with "
                    "replace()"
                )
            continue

        if f.name not in changes:
            if f._field_type is _FIELD_INITVAR and f.default is MISSING:
                raise TypeError(f"InitVar {f.name!r} must be specified with replace()")
            changes[f.name] = getattr(__dataclass_self__, f.name)

    # Create the new object, which calls __init__() and
    # __post_init__() (if defined), using all of the init fields we've
    # added and/or left in 'changes'.  If there are values supplied in
    # changes that aren't fields, this will correctly raise a
    # TypeError.
    return __dataclass_self__.__class__(**changes)
