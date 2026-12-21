"""Convert column values between text, integer ordinals and SQL literals.

Every type the planner can split maps each value to an integer, its ordinal,
so that the order of ordinals is the order of the values (spec section 2).
The planner works on ordinals only; a codec reads values from PostgreSQL's
text form and writes them back to text and to SQL literals. The ordinal of a
``text`` or ``bpchar`` value, or of a ``numeric`` without a declared scale,
depends on the other values of the input, so its codec is built from them, with
:meth:`Codec.for_values`.

>>> from skewsplit.core.codecs import codec_for
>>> codec = codec_for("date", None)
>>> codec.parse("2026-11-18")
20775
>>> codec.literal(20775)
"'2026-11-18'::date"
"""

from __future__ import annotations

import datetime as dt
import re
import struct
from abc import ABC, abstractmethod
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Final

from skewsplit.core.errors import SpecError

if TYPE_CHECKING:
    from collections.abc import Iterable

INT64_MIN: Final = -(2**63)
INT64_MAX: Final = 2**63 - 1
MAX_SCALE: Final = 1000
# The largest int64 has 19 digits, so a value with more is out of range. Checking
# the length first also keeps int() away from very long strings.
_MAX_DIGITS: Final = 19
# How much of a value an error message quotes.
_SHOWN_CHARS: Final = 40
_EPOCH_ORDINAL: Final = dt.date(1970, 1, 1).toordinal()
_DATE_MIN: Final = dt.date.min.toordinal() - _EPOCH_ORDINAL
_DATE_MAX: Final = dt.date.max.toordinal() - _EPOCH_ORDINAL
_US_PER_SECOND: Final = 10**6
_US_PER_DAY: Final = 86400 * _US_PER_SECOND
# What PostgreSQL prints for infinite dates and timestamps and for NaN and
# infinite numerics. None of them has an ordinal.
_SPECIAL_VALUES: Final = frozenset({"infinity", "+infinity", "-infinity", "nan"})

# [0-9] rather than \d, which also matches digits of other scripts.
_INTEGER: Final = re.compile(r"-?(?:0|[1-9][0-9]*)")
_NUMERIC: Final = re.compile(r"(-?)(0|[1-9][0-9]*)(?:\.([0-9]+))?")
_NEGATIVE_ZERO: Final = re.compile(r"-0+(?:\.0+)?")
_DATE: Final = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_TIMESTAMP: Final = (
    r"([0-9]{4})-([0-9]{2})-([0-9]{2}) ([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])"
    r"(?:\.([0-9]{1,6}))?"
)
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# A uuid's ordinal is its 128-bit number minus 2^127, so the ordinals run
# from -2^127 to 2^127 - 1, the range of a signed 128-bit integer.
_UUID_OFFSET: Final = 2**127
# The ordinals of a numeric without a declared scale: those of a signed 128-bit
# integer, whose largest has 39 digits.
_INT128_MIN: Final = -(2**127)
_INT128_MAX: Final = 2**127 - 1
_INT128_DIGITS: Final = 39
# The most digits PostgreSQL's numeric holds before and after the point.
_NUMERIC_WHOLE_DIGITS: Final = 131072
_NUMERIC_FRACTION_DIGITS: Final = 16383
# Where the hyphens go: after 8, 12, 16 and 20 of the 32 hexadecimal digits.
_UUID_GROUPS: Final = ((0, 8), (8, 12), (12, 16), (16, 20), (20, 32))
# A float as PostgreSQL prints it: digits, maybe a fraction, maybe an exponent.
# The text must also be the value's shortest, which the codec checks by printing
# the value again.
_FLOAT: Final = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-][0-9]{2,3})?")
# PostgreSQL's longest float text has 24 characters, such as
# -2.2250738585072014e-308; anything much longer is not in the form.
_FLOAT_CHARS: Final = 32
# A float4's text has at most 9 significant digits and a float8's at most 17.
_FLOAT4_DIGITS: Final = 9
_FLOAT8_DIGITS: Final = 17
_DOUBLE_EXPONENT_BITS: Final = 11
# PostgreSQL writes a float with an exponent when its first digit is below 10^-4.
_FLOAT_LOWEST_FIXED: Final = 4


class Codec(ABC):
    """The conversions for one column type.

    Attributes:
        type_name: The PostgreSQL type name used in the input and in casts.
        min_ordinal: The smallest ordinal of the type (spec section 2).
        max_ordinal: The largest ordinal of the type.
    """

    def __init__(self, type_name: str, min_ordinal: int, max_ordinal: int, form: str) -> None:
        """Create a codec; ``form`` describes the text form in error messages."""
        self.type_name = type_name
        self.min_ordinal = min_ordinal
        self.max_ordinal = max_ordinal
        self._form = form

    def for_values(self, texts: Iterable[str]) -> Codec:  # noqa: ARG002 -- subclasses use them
        """Return the codec for an input that holds these values.

        Only ``text``, ``bpchar`` and ``numeric`` without a scale have ordinals that depend
        on the input; the codec of any other type is returned as it is, and does
        not read the values.

        Raises:
            SpecError: ``invalid_value`` for the first value that is not in the
                type's form.
        """
        return self

    def canonical(self, text: str) -> str:
        """Return a value in its output form, as :meth:`text` writes it.

        Raises:
            SpecError: As :meth:`parse`.
        """
        return self.text(self.parse(text))

    def shown(self, ordinal: int) -> str:
        """Return the value of an ordinal as a message for people names it."""
        return self.text(ordinal)

    def parse(self, text: str) -> int:
        """Return the ordinal of a value in the type's text form.

        Raises:
            SpecError: ``invalid_value`` if the text is not in the form, or
                ``value_out_of_range`` if its ordinal is outside the type's range.
        """
        ordinal = self._parse(text)
        if ordinal is None:
            raise self._invalid(text)
        if not self.min_ordinal <= ordinal <= self.max_ordinal:
            raise self._out_of_range(_shown(text))
        return ordinal

    def text(self, ordinal: int) -> str:
        """Return the canonical text form of an ordinal.

        Raises:
            SpecError: ``value_out_of_range`` if the ordinal is outside the range.
        """
        if not self.min_ordinal <= ordinal <= self.max_ordinal:
            what = f"ordinal {ordinal}"
            raise self._out_of_range(what)
        return self._format(ordinal)

    def literal(self, ordinal: int) -> str:
        """Return the SQL literal of an ordinal, as written in a predicate."""
        return self.text(ordinal)

    @abstractmethod
    def _parse(self, text: str) -> int | None:
        """Return the ordinal, which may be out of range, or None if the form is wrong."""

    @abstractmethod
    def _format(self, ordinal: int) -> str:
        """Return the text form of an ordinal within the range."""

    def _invalid(self, text: str) -> SpecError:
        message = f"{_shown(text)} is not a valid {self.type_name} value: {self._reason(text)}"
        return SpecError("invalid_value", message)

    def _reason(self, text: str) -> str:
        """Say why a text is not in the type's form."""
        lowered = text.strip().lower()
        if lowered in _SPECIAL_VALUES:
            return "special values such as infinity and NaN have no ordinal and cannot be planned"
        if lowered.endswith(" bc"):
            return "values before year 1 (BC) are not supported"
        if _NEGATIVE_ZERO.fullmatch(text) and not isinstance(self, FloatCodec):
            return "zero is written without a minus sign"
        return f"expected {self._form}"

    def _out_of_range(self, what: str) -> SpecError:
        low, high = self._format(self.min_ordinal), self._format(self.max_ordinal)
        message = f"{what} is outside the {self.type_name} range, {low} to {high}"
        return SpecError("value_out_of_range", message)


class IntegerCodec(Codec):
    """``int2``, ``int4`` and ``int8``: the ordinal is the value."""

    def __init__(self, type_name: str, bits: int) -> None:
        """Create the codec for a signed integer of ``bits`` bits."""
        half = 2 ** (bits - 1)
        super().__init__(type_name, -half, half - 1, "an integer such as 42 or -5")

    def _parse(self, text: str) -> int | None:
        if not _INTEGER.fullmatch(text) or text == "-0":
            return None
        if len(text.lstrip("-")) > _MAX_DIGITS:
            return INT64_MAX + 1
        return int(text)

    def _format(self, ordinal: int) -> str:
        return str(ordinal)


class NumericCodec(Codec):
    """``numeric`` with a declared scale: the ordinal is the value times 10^scale."""

    def __init__(self, scale: int) -> None:
        """Create the codec for ``numeric`` with ``scale`` digits after the point."""
        form = f"a number with at most {scale} digits after the point, such as 12.5"
        super().__init__("numeric", INT64_MIN, INT64_MAX, form)
        self.scale = scale

    def _parse(self, text: str) -> int | None:
        match = _NUMERIC.fullmatch(text)
        if not match:
            return None
        sign, whole, fraction = match.group(1), match.group(2), match.group(3) or ""
        if len(fraction) > self.scale:
            return None
        digits = (whole + fraction.ljust(self.scale, "0")).lstrip("0") or "0"
        if sign and digits == "0":
            return None
        if len(digits) > _MAX_DIGITS:
            return INT64_MAX + 1
        return -int(digits) if sign else int(digits)

    def _format(self, ordinal: int) -> str:
        if self.scale == 0:
            return str(ordinal)
        whole, fraction = divmod(abs(ordinal), 10**self.scale)
        sign = "-" if ordinal < 0 else ""
        return f"{sign}{whole}.{fraction:0{self.scale}d}"


class UnscaledNumericCodec(Codec):
    """``numeric`` without a declared scale, for an input that holds some values.

    The input scale is the most digits after the point among the values, without
    the zeros at the end of those digits. The ordinal is the value times
    10^(input scale) when every value then fits in a signed 128-bit integer, and
    otherwise the value's position among the distinct values, as for ``text``
    (spec section 2, ADR 0009). Either way, a value's output form leaves out
    the zeros at the end of its digits after the point, so it does not depend
    on the other values.
    """

    def __init__(self, texts: Iterable[str] = ()) -> None:
        """Create the codec for an input that holds ``texts``, in any order."""
        form = (
            f"a number such as 12.5 or -7, with at most {_NUMERIC_WHOLE_DIGITS} digits "
            f"before the point and {_NUMERIC_FRACTION_DIGITS} after it"
        )
        super().__init__("numeric", _INT128_MIN, _INT128_MAX, form)
        values = {self.canonical(text) for text in texts}
        self._input_scale = max((len(value.partition(".")[2]) for value in values), default=0)
        # None while the ordinals are the values times 10^(input scale).
        self._values: list[str] | None = None
        if any(self._scaled(value) is None for value in values):
            # Canonical texts of equal values are equal, so a set holds each value once.
            self._values = sorted(values, key=Decimal)
            self._positions = {value: position for position, value in enumerate(self._values)}
            self.min_ordinal, self.max_ordinal = 0, len(self._values) - 1

    def for_values(self, texts: Iterable[str]) -> Codec:
        """Return the codec for an input that holds these values."""
        return UnscaledNumericCodec(texts)

    def canonical(self, text: str) -> str:
        """Return the value without the zeros at the end of its digits after the point.

        It need not be one of the codec's values.

        Raises:
            SpecError: ``invalid_value`` if the text is not in the form.
        """
        value = _unscaled_canonical(text)
        if value is None:
            raise self._invalid(text)
        return value

    def _scaled(self, value: str) -> int | None:
        """Return a canonical value times 10^(input scale), or None if that does not fit."""
        number, _, fraction = value.lstrip("-").partition(".")
        zeros = self._input_scale - len(fraction)
        digits = (number + fraction).lstrip("0")
        if zeros < 0:
            return None
        if not digits:
            return 0
        if len(digits) + zeros > _INT128_DIGITS:
            return None
        ordinal = int(digits) * 10**zeros
        ordinal = -ordinal if value.startswith("-") else ordinal
        return ordinal if _INT128_MIN <= ordinal <= _INT128_MAX else None

    def _parse(self, text: str) -> int | None:
        value = _unscaled_canonical(text)
        if value is None:
            return None
        # A value that is not among the input's, or that has more digits after
        # the point than the input scale, is out of range.
        if self._values is not None:
            return self._positions.get(value, len(self._values))
        ordinal = self._scaled(value)
        return _INT128_MAX + 1 if ordinal is None else ordinal

    def _format(self, ordinal: int) -> str:
        if self._values is not None:
            return self._values[ordinal]
        sign = "-" if ordinal < 0 else ""
        digits = str(abs(ordinal))
        if not self._input_scale:
            return sign + digits
        digits = digits.rjust(self._input_scale + 1, "0")
        number, fraction = digits[: -self._input_scale], digits[-self._input_scale :].rstrip("0")
        return f"{sign}{number}.{fraction}" if fraction else f"{sign}{number}"

    def _out_of_range(self, what: str) -> SpecError:
        if self._values is None:
            return super()._out_of_range(what)
        message = f"{what} is not among the {len(self._values)} distinct values of the input"
        return SpecError("value_out_of_range", message)


def _unscaled_canonical(text: str) -> str | None:
    """Return a ``numeric`` value without the zeros at the end of its fraction, or None.

    None if the text is not in the form: a negative zero, or more digits than
    PostgreSQL's ``numeric`` holds, is not.
    """
    match = _NUMERIC.fullmatch(text)
    if not match:
        return None
    sign, number, fraction = match.group(1), match.group(2), match.group(3) or ""
    if len(number) > _NUMERIC_WHOLE_DIGITS or len(fraction) > _NUMERIC_FRACTION_DIGITS:
        return None
    fraction = fraction.rstrip("0")
    if sign and number == "0" and not fraction:
        return None
    return f"{sign}{number}.{fraction}" if fraction else f"{sign}{number}"


class DateCodec(Codec):
    """``date``: the ordinal is days since 1970-01-01."""

    def __init__(self) -> None:
        """Create the codec for dates from 0001-01-01 to 9999-12-31."""
        super().__init__("date", _DATE_MIN, _DATE_MAX, "a calendar date such as 2026-11-18")

    def _parse(self, text: str) -> int | None:
        match = _DATE.fullmatch(text)
        return None if match is None else _days(*match.groups())

    def _format(self, ordinal: int) -> str:
        return _date_text(ordinal)

    def literal(self, ordinal: int) -> str:
        """Return the value quoted, with a cast: ``'2026-11-18'::date``."""
        return f"'{self.text(ordinal)}'::date"


class TimestampCodec(Codec):
    """``timestamp`` and ``timestamptz``: the ordinal is microseconds since 1970-01-01 (UTC)."""

    def __init__(self, type_name: str, suffix: str) -> None:
        """Create the codec; ``suffix`` follows every value (``+00`` for UTC)."""
        low, high = _DATE_MIN * _US_PER_DAY, (_DATE_MAX + 1) * _US_PER_DAY - 1
        form = f"a timestamp such as 2026-11-18 15:30:00.25{suffix}"
        super().__init__(type_name, low, high, form)
        self._suffix = suffix
        self._pattern = re.compile(_TIMESTAMP + re.escape(suffix))

    def _parse(self, text: str) -> int | None:
        match = self._pattern.fullmatch(text)
        if match is None:
            return None
        year, month, day, hour, minute, second, fraction = match.groups()
        days = _days(year, month, day)
        if days is None:
            return None
        seconds = days * 86400 + int(hour) * 3600 + int(minute) * 60 + int(second)
        return seconds * _US_PER_SECOND + int((fraction or "").ljust(6, "0"))

    def _format(self, ordinal: int) -> str:
        days, micros = divmod(ordinal, _US_PER_DAY)
        seconds, fraction = divmod(micros, _US_PER_SECOND)
        minutes, second = divmod(seconds, 60)
        hour, minute = divmod(minutes, 60)
        text = f"{_date_text(days)} {hour:02d}:{minute:02d}:{second:02d}"
        if fraction:
            text += "." + f"{fraction:06d}".rstrip("0")
        return text + self._suffix

    def literal(self, ordinal: int) -> str:
        """Return the value quoted, with a cast: ``'2026-11-18 15:30:00'::timestamp``."""
        return f"'{self.text(ordinal)}'::{self.type_name}"


class UuidCodec(Codec):
    """``uuid``: the ordinal is the value's 128-bit number minus 2^127."""

    def __init__(self) -> None:
        """Create the codec for every 128-bit uuid."""
        form = (
            "32 lowercase hexadecimal digits in groups of 8, 4, 4, 4 and 12,"
            " such as a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"
        )
        super().__init__("uuid", -_UUID_OFFSET, _UUID_OFFSET - 1, form)

    def _parse(self, text: str) -> int | None:
        if not _UUID.fullmatch(text):
            return None
        return int(text.replace("-", ""), 16) - _UUID_OFFSET

    def _format(self, ordinal: int) -> str:
        digits = f"{ordinal + _UUID_OFFSET:032x}"
        return "-".join(digits[start:end] for start, end in _UUID_GROUPS)

    def literal(self, ordinal: int) -> str:
        """Return the value quoted, with a cast: ``'a0eebc99-...-6bb9bd380a11'::uuid``."""
        return f"'{self.text(ordinal)}'::uuid"


class FloatCodec(Codec):
    """``float4`` and ``float8``: the ordinal is a finite value's sign and magnitude bits.

    The bits of a non-negative IEEE 754 value, read as an unsigned integer,
    increase with the value: its magnitude. The ordinal is the magnitude of a
    positive value and minus the magnitude of a negative one, so ``-0`` and
    ``0`` both have ordinal 0, as PostgreSQL treats them as equal. ``NaN`` and
    the infinities have no ordinal (spec section 2).
    """

    def __init__(self, type_name: str, exponent_bits: int, fraction_bits: int, fixed: int) -> None:
        """Create the codec for a binary float with these field widths.

        ``fixed`` is where PostgreSQL's text switches to an exponent: a value
        whose first digit is at 10^``fixed`` or above, or below 10^-4.
        """
        self._fraction_bits = fraction_bits
        self._bias = (1 << (exponent_bits - 1)) - 1
        # The magnitude of infinity, one above the largest finite value's.
        self._infinity = ((1 << exponent_bits) - 1) << fraction_bits
        self._fixed = fixed
        self._double = exponent_bits == _DOUBLE_EXPONENT_BITS
        self._digits = _FLOAT8_DIGITS if self._double else _FLOAT4_DIGITS
        form = (
            "a number with the shortest digits closer to the value than to any other float, as"
            " PostgreSQL prints it, such as 0.1, -2.5 or 1e+20"
        )
        largest = self._infinity - 1
        super().__init__(type_name, -largest, largest, form)

    def _parse(self, text: str) -> int | None:
        if text == "-0":
            return 0
        if len(text) > _FLOAT_CHARS or not _FLOAT.fullmatch(text):
            return None
        negative = text.startswith("-")
        magnitude = self._nearest(Fraction(text.lstrip("-")))
        if magnitude > self.max_ordinal:
            magnitude = self.max_ordinal + 1
            return -magnitude if negative else magnitude
        ordinal = -magnitude if negative else magnitude
        return ordinal if self._format(ordinal) == text else None

    def _format(self, ordinal: int) -> str:
        if ordinal == 0:
            return "0"
        digits, exponent = self._shortest(abs(ordinal))
        text = _float_layout(digits, exponent, self._fixed)
        return "-" + text if ordinal < 0 else text

    def literal(self, ordinal: int) -> str:
        """Return the value quoted, with a cast: ``'0.1'::float4``.

        A bare ``0.1`` is a ``numeric``, which PostgreSQL compares with a
        ``float4`` column as ``float8``, where ``0.1`` is a different value.
        """
        return f"'{self.text(ordinal)}'::{self.type_name}"

    def _value(self, magnitude: int) -> Fraction:
        """Return the exact value of a magnitude; that of infinity is the overflow step."""
        exponent, fraction = divmod(magnitude, 1 << self._fraction_bits)
        if exponent:
            fraction += 1 << self._fraction_bits
        else:
            exponent = 1
        power = exponent - self._bias - self._fraction_bits
        if power >= 0:
            return Fraction(fraction << power)
        return Fraction(fraction, 1 << -power)

    def _rounds_to(self, magnitude: int, value: Fraction) -> bool:
        """Whether a non-negative value rounds to the float of this magnitude.

        Rounding goes to the nearest float, and a value halfway between two
        goes to the one with an even magnitude (round half to even).
        """
        here = self._value(magnitude)
        even = magnitude % 2 == 0
        if magnitude > 0:
            low = (self._value(magnitude - 1) + here) / 2
            if value < low or (value == low and not even):
                return False
        if magnitude == self._infinity:
            return True
        high = (here + self._value(magnitude + 1)) / 2
        return value < high or (value == high and even)

    def _inside(self, magnitude: int, value: Fraction) -> bool:
        """Whether a value is closer to this positive magnitude's float than to either neighbour.

        A value exactly halfway between two floats reads back as the one with
        an even magnitude, but PostgreSQL never prints one: its output must
        not rely on the reader rounding a tie to even.
        """
        here = self._value(magnitude)
        low = (self._value(magnitude - 1) + here) / 2
        high = (here + self._value(magnitude + 1)) / 2
        return low < value < high

    def _nearest(self, value: Fraction) -> int:
        """Return the magnitude a non-negative value rounds to, or that of infinity."""
        try:
            estimate = float(value)
            packed = struct.pack(">d" if self._double else ">f", estimate)
        except OverflowError:
            magnitude = self._infinity
        else:
            magnitude = int.from_bytes(packed, "big")
        # Reading a float4 through a float8 rounds twice, which can be one off.
        while not self._rounds_to(magnitude, value):
            magnitude += 1 if value > self._value(magnitude) else -1
        return magnitude

    def _shortest(self, magnitude: int) -> tuple[str, int]:
        """Return the shortest digits closer to this magnitude's value than to any other float.

        Returns the digits, with no zero at either end, and the decimal
        exponent of the first one. Of two candidates of that length, the one
        closer to the value wins, and of two as close, the one whose last
        digit is even, as PostgreSQL chooses: 33539.0625 is 33539.062. A text
        halfway between two floats is never a candidate: the float4
        724435968 is 7.2443597e+08, not 7.24436e+08.
        """
        if self._double:
            # repr gives the shortest digits that read back, the closest of
            # them, and of two as close the one with an even last digit. They
            # are the answer unless they are halfway to a neighbour.
            text = repr(self._as_double(magnitude))
            if self._inside(magnitude, Fraction(text)):
                _, digit_tuple, exponent = Decimal(text).as_tuple()
                digits = "".join(map(str, digit_tuple)).rstrip("0")
                return digits, int(exponent) + len(digit_tuple) - 1
        value = self._value(magnitude)
        first = _decimal_exponent(value)
        for precision in range(1, self._digits + 1):
            step = Fraction(10) ** (first - precision + 1)
            below = value // step
            fits = [count for count in (below, below + 1) if self._inside(magnitude, count * step)]
            if fits:
                count = min(fits, key=lambda count: (abs(count * step - value), count % 2))
                digits = str(count)
                return digits.rstrip("0"), first - precision + len(digits)
        raise AssertionError(magnitude)  # pragma: no cover -- 9 or 17 digits always fit

    def _as_double(self, magnitude: int) -> float:
        """Return the float8 of a magnitude."""
        return float(struct.unpack(">d", magnitude.to_bytes(8, "big"))[0])


class TextCodec(Codec):
    """``text``: the ordinal is the position among the input's distinct texts, from 0.

    The texts are in the order of their code points, which is the order of
    their UTF-8 bytes. Neighbouring texts have neighbouring ordinals, so every
    split point is a text of the input (spec section 2, ADR 0007).
    """

    _TYPE_NAME = "text"

    def __init__(self, texts: Iterable[str] = ()) -> None:
        """Create the codec for an input that holds ``texts``, in any order."""
        super().__init__(self._TYPE_NAME, 0, -1, "text without U+0000 or an unpaired surrogate")
        self._texts = sorted({self.canonical(text) for text in texts})
        self._positions = {text: position for position, text in enumerate(self._texts)}
        self.max_ordinal = len(self._texts) - 1

    def for_values(self, texts: Iterable[str]) -> Codec:
        """Return the codec for an input that holds these texts."""
        return type(self)(texts)

    def canonical(self, text: str) -> str:
        """Return the text itself, which need not be one of the codec's texts."""
        if not _is_text(text):
            raise self._invalid(text)
        return text

    def shown(self, ordinal: int) -> str:
        """Return the text quoted and shortened, as it can hold any character."""
        return _shown(self.text(ordinal))

    def literal(self, ordinal: int) -> str:
        r"""Return the text quoted, as ``'it''s'``, or as ``E'a\\b'`` if it has a backslash.

        Whether a backslash escapes the next character of a plain literal
        depends on ``standard_conforming_strings``. In an ``E`` literal it
        always does, so doubling it there is right for both settings.
        """
        text = self.text(ordinal).replace("'", "''")
        if "\\" in text:
            return "E'" + text.replace("\\", "\\\\") + "'"
        return f"'{text}'"

    def _parse(self, text: str) -> int | None:
        if not _is_text(text):
            return None
        return self._positions.get(self.canonical(text), len(self._texts))

    def _format(self, ordinal: int) -> str:
        return self._texts[ordinal]

    def _reason(self, _: str) -> str:
        return f"expected {self._form}"

    def _out_of_range(self, what: str) -> SpecError:
        message = f"{what} is not among the {len(self._texts)} distinct texts of the input"
        return SpecError("value_out_of_range", message)


class BpcharCodec(TextCodec):
    """``bpchar``, as ``char(n)``: a ``text`` value without the spaces at its end.

    PostgreSQL pads these values with spaces and compares them without the
    spaces (U+0020) at their ends, so ``ab`` and ``ab  `` are one value. The
    values without those spaces are ordered and given ordinals as ``text``
    (spec section 2, ADR 0010).
    """

    _TYPE_NAME = "bpchar"

    def canonical(self, text: str) -> str:
        """Return the text without its trailing spaces; it need not be one of the codec's values."""
        return super().canonical(text).rstrip(" ")


def _is_text(text: str) -> bool:
    """Whether PostgreSQL can hold the text in UTF-8: no U+0000 and no unpaired surrogate."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return "\0" not in text


def _decimal_exponent(value: Fraction) -> int:
    """Return the exponent of the first digit of a positive value: 10^e <= value < 10^(e+1)."""
    # A numerator of a digits and a denominator of b digits give a value from
    # above 10^(a-b-1) to below 10^(a-b+1), so the exponent is a-b or a-b-1.
    exponent = len(str(value.numerator)) - len(str(value.denominator))
    return exponent - 1 if Fraction(10) ** exponent > value else exponent


def _float_layout(digits: str, exponent: int, fixed: int) -> str:
    """Lay out digits as PostgreSQL prints a float: ``0.001``, ``1500``, ``1.5e+20``."""
    if -_FLOAT_LOWEST_FIXED <= exponent < fixed:
        if exponent < 0:
            return "0." + "0" * (-exponent - 1) + digits
        if exponent + 1 >= len(digits):
            return digits + "0" * (exponent + 1 - len(digits))
        return digits[: exponent + 1] + "." + digits[exponent + 1 :]
    mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
    return f"{mantissa}e{'-' if exponent < 0 else '+'}{abs(exponent):02d}"


def _shown(text: str) -> str:
    """Quote a value for a message, shortened if it is long."""
    return repr(text) if len(text) <= _SHOWN_CHARS else f"{text[:_SHOWN_CHARS]!r}..."


def _days(year: str, month: str, day: str) -> int | None:
    """Return days since 1970-01-01, or None if the date is not in the calendar."""
    try:
        date = dt.date(int(year), int(month), int(day))
    except ValueError:
        return None
    return date.toordinal() - _EPOCH_ORDINAL


def _date_text(days: int) -> str:
    return dt.date.fromordinal(days + _EPOCH_ORDINAL).isoformat()


_FIXED: Final[dict[str, Codec]] = {
    "int2": IntegerCodec("int2", 16),
    "int4": IntegerCodec("int4", 32),
    "int8": IntegerCodec("int8", 64),
    "date": DateCodec(),
    "timestamp": TimestampCodec("timestamp", ""),
    "timestamptz": TimestampCodec("timestamptz", "+00"),
    "uuid": UuidCodec(),
    "float4": FloatCodec("float4", 8, 23, 6),
    "float8": FloatCodec("float8", 11, 52, 15),
    "text": TextCodec(),
    "bpchar": BpcharCodec(),
}
TYPE_NAMES: Final = (*_FIXED, "numeric")


def _unsupported_type(message: str) -> SpecError:
    return SpecError("unsupported_type", message)


def codec_for(type_name: str, scale: int | None) -> Codec:
    """Return the codec for a column type and, for ``numeric`` only, its scale.

    The codecs of ``text``, ``bpchar`` and ``numeric`` without a scale know no values
    yet: :meth:`Codec.for_values` gives the one for an input.

    Raises:
        SpecError: ``unsupported_type`` if the type is not supported, ``scale``
            is given for a type other than ``numeric``, or ``scale`` is outside
            0 to 1000.
    """
    if type_name == "numeric":
        if scale is None:
            return UnscaledNumericCodec()
        if not 0 <= scale <= MAX_SCALE:
            message = f"numeric scale {scale} is outside 0 to {MAX_SCALE}"
            raise _unsupported_type(message)
        return NumericCodec(scale)
    codec = _FIXED.get(type_name)
    if codec is None:
        message = f"type {type_name!r} is not supported; expected one of {', '.join(TYPE_NAMES)}"
        raise _unsupported_type(message)
    if scale is not None:
        message = f"scale is only for numeric, not {type_name}"
        raise _unsupported_type(message)
    return codec
