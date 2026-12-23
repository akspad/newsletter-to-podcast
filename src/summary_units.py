"""A deterministic, deliberately bounded numeric-unit guard for spoken summaries.

Recognizes explicit technical quantities in digit and ordinary English number
forms. Compare dimensions and normalized amounts, allowing exact conversions
and small explicitly approximate rounding. This is not semantic verification:
associated entities, unsupported unit forms, and inferred claims still require
source review. Never include source or draft content in diagnostic output.
"""
from decimal import Decimal, InvalidOperation
import re

_SMALL = {word: n for n, word in enumerate('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split())}
_TENS = {word: n * 10 for n, word in enumerate('twenty thirty forty fifty sixty seventy eighty ninety'.split(), 2)}
_SCALE = {'thousand': 1000, 'million': 10**6, 'billion': 10**9, 'trillion': 10**12}
_NUMBER_WORDS = '|'.join((*_SMALL, *_TENS, 'hundred', *_SCALE, 'point', 'and'))
_FIRST_WORD = '|'.join((*_SMALL, *_TENS))
_WORD_NUMBER = rf'(?:{_FIRST_WORD})(?:[ -]+(?:{_NUMBER_WORDS})){{0,15}}'
_DIGITS = r'(?:\d{1,3}(?:,\d{3})+|\d{1,18})(?:\.\d{1,12})?|\.\d{1,12}'
_NUMBER = rf'(?:(?:{_DIGITS})(?:[ ]+(?:{"|".join(_SCALE)}))?|(?:half[ ]+an?|an?[ ]+half)|an?|{_WORD_NUMBER})'

# Separate SI symbols (case-sensitive) from spelled-out aliases. Avoid ambiguous
# standalone symbols such as m (million/metre), s, t, B and A.
_SYMBOLS = {}
_WORDS = {}

def _add(dimension, factor, symbols, words):
    value = (dimension, Decimal(str(factor)))
    _SYMBOLS.update((s, value) for s in symbols.split())
    _WORDS.update((w, value) for w in words.split('|'))

for prefix, symbol, factor in (('', '', 1), ('kilo', 'k', 10**3), ('mega', 'M', 10**6),
                               ('giga', 'G', 10**9), ('tera', 'T', 10**12)):
    _add('power', factor, symbol + 'W', prefix + 'watt|' + prefix + 'watts')
    _add('energy', factor, symbol + 'Wh', '|'.join(prefix + w for w in ('watt-hour', 'watt-hours', 'watt hour', 'watt hours', 'watthour', 'watthours')))
    _add('frequency', factor, symbol + 'Hz', prefix + 'hertz')
    _add('apparent_power', factor, symbol + 'VA', '|'.join(prefix + w for w in ('volt-ampere', 'volt-amperes', 'volt ampere', 'volt amperes')))
    if prefix:
        _add('data', factor * 8, symbol + 'B', prefix + 'byte|' + prefix + 'bytes')
        _add('data', factor, symbol + 'b', prefix + 'bit|' + prefix + 'bits')
        _add('data_rate', factor * 8, symbol + 'B/s', prefix + 'byte per second|' + prefix + 'bytes per second')
        _add('data_rate', factor, symbol + 'bps ' + symbol + 'b/s', prefix + 'bit per second|' + prefix + 'bits per second')
_add('data', 8, '', 'byte|bytes')
# Bare 'bit' is commonly idiomatic in prose. Larger explicit data units
# and bytes are much less ambiguous.
for prefix, symbol, factor in (('kibi', 'Ki', 2**10), ('mebi', 'Mi', 2**20), ('gibi', 'Gi', 2**30), ('tebi', 'Ti', 2**40)):
    _add('data', factor * 8, symbol + 'B', prefix + 'byte|' + prefix + 'bytes')
    _add('data', factor, symbol + 'b', prefix + 'bit|' + prefix + 'bits')
_add('length', 1000, 'km', 'kilometer|kilometers|kilometre|kilometres')
_add('length', 1, '', 'meter|meters|metre|metres')
_add('length', '.01', 'cm', 'centimeter|centimeters|centimetre|centimetres')
_add('length', '.001', 'mm', 'millimeter|millimeters|millimetre|millimetres')
_add('length', '1609.344', '', 'mile|miles')
_add('length', '.3048', '', 'foot|feet')
_add('length', '.0254', '', 'inch|inches')
_add('mass', 1, 'kg', 'kilogram|kilograms')
_add('mass', 1000, '', 'tonne|tonnes|metric ton|metric tons')
_add('mass', '.001', '', 'gram|grams')
_add('mass', '.000001', 'mg', 'milligram|milligrams')
_add('mass', '.45359237', 'lb lbs', 'pound of mass|pounds of mass')
# These time units are unambiguous technical latency measurements; deliberately
# don't enforce general calendar durations or derived percentages/currencies.
_add('latency', '.001', 'ms', 'millisecond|milliseconds')
_add('latency', '.000001', 'µs μs us', 'microsecond|microseconds')
_add('latency', '.000000001', 'ns', 'nanosecond|nanoseconds')

def _alternatives(values):
    return '|'.join(re.escape(v) for v in sorted(values, key=len, reverse=True))

_UNIT = rf'(?:(?P<symbol>{_alternatives(_SYMBOLS)})|(?P<word>(?i:{_alternatives(_WORDS)})))'
# Match the longest recognized unit, excluding compound rates/prices for which
# we don't have a dimension. Avoid treating a number inside an identifier as
# a quantity. Do not strip punctuation or case from unit symbols.
_QUANTITY = re.compile(rf'(?<![\w.,])(?P<approx>(?i:approximately|about|roughly|around|nearly|estimated at)\s+|[~≈]\s*)?(?P<number>(?i:(?:[-−]|(?:minus|negative)\s+)?{_NUMBER}))(?:\s*[-–]\s*|\s*){_UNIT}(?![\w/-]|\s+(?i:per|an hour|a second|hours?|seconds?)\b)')


def _number(value):
    """Return value and last represented decimal place, or None for unclear grammar."""
    value = value.lower().replace(',', '')
    sign = Decimal(1)
    if value.startswith(('-', '−', 'minus ', 'negative ')):
        sign = Decimal(-1)
        value = re.sub(r'^(?:[-−]|minus\s+|negative\s+)', '', value)
    if value in ('a', 'an'):
        return sign, Decimal(1)
    if value in ('half a', 'half an', 'a half', 'an half'):
        return sign * Decimal('.5'), Decimal('.5')
    tokens = value.replace('-', ' ').split()
    if not tokens:
        return None
    if re.fullmatch(r'(?:\d+(?:\.\d+)?|\.\d+)', tokens[0]):
        if len(tokens) > 2 or (len(tokens) == 2 and tokens[1] not in _SCALE):
            return None
        n = Decimal(tokens[0])
        scale = Decimal(_SCALE[tokens[1]]) if len(tokens) == 2 else Decimal(1)
        return sign * n * scale, Decimal(10) ** n.as_tuple().exponent * scale
    # Exact conventional English cardinal syntax, with a decimal made of digits.
    if tokens.count('point') > 1:
        return None
    point = tokens.index('point') if 'point' in tokens else len(tokens)
    whole, fraction = tokens[:point], tokens[point + 1:]
    fractional_scale = Decimal(1)
    if fraction and fraction[-1] in _SCALE:
        fractional_scale = Decimal(_SCALE[fraction.pop()])
    if point < len(tokens) and (not fraction or any(t not in _SMALL or _SMALL[t] > 9 for t in fraction)):
        return None
    total = group = 0
    last_scale = 10**15
    previous = ''
    for token in whole:
        if token == 'and':
            if previous not in ('hundred', *_SCALE):
                return None
        elif token in _SMALL:
            if previous in _SMALL or (previous in _TENS and not 0 < _SMALL[token] < 10):
                return None
            group += _SMALL[token]
        elif token in _TENS:
            if previous in _SMALL or previous in _TENS:
                return None
            group += _TENS[token]
        elif token == 'hundred':
            if previous not in _SMALL or not 0 < group < 10:
                return None
            group *= 100
        elif token in _SCALE:
            scale = _SCALE[token]
            if not group or scale >= last_scale:
                return None
            total += group * scale
            group = 0
            last_scale = scale
        else:
            return None
        previous = token
    if previous == 'and':
        return None
    decimal = Decimal(total + group)
    step = Decimal(1)
    if fraction:
        decimal += Decimal('0.' + ''.join(str(_SMALL[t]) for t in fraction))
        step = Decimal(10) ** -len(fraction)
    elif previous in _SCALE:
        step = Decimal(_SCALE[previous])
    elif previous == 'hundred':
        step = Decimal(100)
    return sign * decimal * fractional_scale, step * fractional_scale


def quantities(text):
    for match in _QUANTITY.finditer(text):
        try:
            parsed = _number(match['number'])
        except InvalidOperation:
            continue
        if parsed is None:
            continue
        if match['number'].lower() in ('a', 'an') and match['word'] and match['word'].lower() in {'meter', 'metre', 'foot', 'inch', 'mile', 'gram', 'byte'}:
            # Indefinite articles plus common nouns are not reliable quantities.
            continue
        number, step = parsed
        dimension, factor = (_SYMBOLS[match['symbol']] if match['symbol'] is not None else _WORDS[match['word'].lower()])
        yield dimension, number * factor, step * factor, bool(match['approx'])


def supported_quantities(source, draft):
    """Require explicit evidence for recognized draft quantities, not entity linkage.

    An approximate claim may round by at most half its last place and five
    percent. Exact conversions must otherwise agree. A rejected claim follows
    the existing retry path; no guessed replacements or semantic pass verdict.
    """
    seen = {}
    for dimension, amount, _, _ in quantities(source):
        seen.setdefault(dimension, set()).add(amount)
    for dimension, amount, step, approx in quantities(draft):
        candidates = seen.get(dimension, ())
        if amount in candidates:
            continue
        if approx:
            tolerance = min(step / 2, abs(amount) * Decimal('.05'))
            if any(abs(amount - value) <= tolerance for value in candidates):
                continue
        return False
    return True
