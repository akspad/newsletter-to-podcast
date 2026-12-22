"""Spoken forms for English article narration. Preserve the written source."""
import re

_NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
_DENOMINATORS = ("zero first half third quarter fifth sixth seventh eighth ninth tenth eleventh twelfth "
                 "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth").split()
_FRACTION = re.compile(
    r"(?<![\w/⁄.])(?:(?P<whole>\d{1,4})[ \u00a0]+)?(?P<n>[1-9]\d?)[/⁄](?P<d>[1-9]\d?)"
    r"(?![\w/⁄]|\.\d)"
)
_DATE_CONTEXT = re.compile(
    r"\b(?:on|by|until|since|from|as of|through|dated?|due|deadline|scheduled for|meet(?:ing)?|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)[:,]?\s*$", re.I)
_DOLLAR_RANGE = re.compile(r"\$(\d+(?:\.\d+)?)\s*[-–—]\s*\$?(\d+(?:\.\d+)?)\s+"
                           r"(thousand|million|billion|trillion)\b", re.I)


def spoken_numbers(text):
    """Resolve common fractions before the voice can infer month/day dates."""
    def fraction(match):
        whole, n, d = match.groups()
        numerator, denominator = int(n), int(d)
        if numerator >= denominator or denominator >= len(_DENOMINATORS):
            return match[0]
        if not whole and '/' in match[0]:
            before = text[max(0, match.start() - 40):match.start()]
            after = text[match.end():match.end() + 24]
            if (not re.match(r"\s+of\b", after, re.I) and _DATE_CONTEXT.search(before)
                    or re.match(r",?\s+(?:19|20)\d\d\b", after)
                    or re.search(r"\d/\d{1,2}\s*[-–]\s*$", before)
                    or re.match(r"\s*[-–]\s*\d{1,2}/\d", after)):
                return match[0]
        unit = _DENOMINATORS[denominator]
        if numerator > 1:
            unit += "s"
        prefix = ""
        if whole:
            prefix = (_NUMBERS[int(whole)] if int(whole) < len(_NUMBERS) else whole) + " and "
        return prefix + _NUMBERS[numerator] + " " + unit

    # Consume connected expressions together, so ordinary plus signs and
    # equals signs in unrelated prose are left alone.
    def equation(match):
        return re.sub(r"\s*([+=])\s*", lambda op: " plus " if op[1] == "+" else " equals ", match[0])

    text = re.sub(r"(?<![\w/])\d{1,2}[/⁄]\d{1,2}(?:[ \t]*[+=][ \t]*\d{1,2}[/⁄]\d{1,2})+(?![\w/])",
                  equation, text)
    text = _FRACTION.sub(fraction, text)
    return _DOLLAR_RANGE.sub(r"\1 \3 to \2 \3 dollars", text)


def sentence(value):
    return value if value.endswith((".", "!", "?")) else value + "."


def table_script(headers, rows):
    """Read short pairs compactly, but repeat column labels for wider tables."""
    if len(headers) == 2:
        result = [sentence(f"{headers[1]} by {headers[0]}")]
        result.extend(sentence(f"{key}, {value}") for key, value in rows)
    else:
        ranked = headers[0].casefold() in ("rank", "#")
        start = 2 if ranked else 1
        result = [sentence(headers[start - 1])] if headers[start - 1] else []
        for row in rows:
            topic = f"Number {row[0]}, {row[1]}" if ranked else row[0]
            details = [f"{label}, {value}" for label, value in zip(headers[start:], row[start:])]
            result.append(sentence(topic) + " " + sentence("; ".join(details)))
    return "\n".join(result)


def narrate_tables(soup):
    """Only map rectangular data tables whose column headings are explicit."""
    for table in soup.find_all("table"):
        if (table.find_parent(["table", "pre", "code"]) or table.get("role") in ("presentation", "none")
                or table.find(["table", "pre", "code"]) or table.select_one("[rowspan], [colspan]")):
            continue
        trs = table.find_all("tr")
        if len(trs) < 2:
            continue
        cells = [tr.find_all(["th", "td"], recursive=False) for tr in trs]
        first = cells[0]
        if not 2 <= len(first) <= 16 or not (
                trs[0].parent.name == "thead" or all(c.name == "th" for c in first)
                or all(c.find(["b", "strong"]) for c in first)):
            continue
        if any(len(row) != len(first) or all(c.name == "th" for c in row) for row in cells[1:]):
            continue
        # Never discard captions or article prose outside the grid.
        if any(s.strip() and not s.find_parent(["caption", "td", "th"]) for s in table.strings):
            continue

        def cell_text(cell):
            if cell.find(["p", "br", "div", "li"]):
                return " ".join(cell.get_text(" ").split())
            return " ".join(cell.get_text().split())

        headers, *rows = [[cell_text(cell) for cell in row] for row in cells]
        if (not all(headers[1:]) or (len(headers) == 2 and not headers[0])
                or max(map(len, headers)) > 80 or any(not all(row) for row in rows)):
            continue
        # Bound amplification by repeated column headings.
        if len(rows) * sum(map(len, headers)) > 50_000:
            continue
        caption = " ".join(c.get_text(" ", strip=True) for c in table.find_all("caption"))
        script = table_script(headers, rows)
        table.clear()
        table.append((sentence(caption) + "\n" if caption else "") + script)
