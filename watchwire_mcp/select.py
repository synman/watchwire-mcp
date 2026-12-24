"""The select path grammar: parse a dotted path and pick its values out of a JSON value.

A leaf: stdlib re only. The mcp watch adapter and the check validator both use it.
"""

import logging
import re

log = logging.getLogger(__name__)
MAX_SELECT_CHARS = 120
MAX_VALUES = 1000
# select grammar: dot-separated parts; each part is a key, then any number of [*] or [n].
SELECT_PART = re.compile(r"([A-Za-z0-9_-]*)((?:\[\*\]|\[\d{1,4}\])*)")
SELECT_STEP = re.compile(r"\[(\*|\d+)\]")


def _labelled(message, label):
    """The message with its leading words "mcp select" replaced by label."""
    return label + message[len("mcp select"):]


def parse_select(text, label="mcp select"):
    """The steps of a select path: a key name, "*" for every item of a list, or an int index.
    Raises ValueError unless text is dot-separated parts such as rows[*].status_set[*]."""
    if not isinstance(text, str) or not text or len(text) > MAX_SELECT_CHARS:
        raise ValueError(_labelled("mcp select must be 1 to %d characters" % MAX_SELECT_CHARS, label))
    steps = []
    for part in text.split("."):
        match = SELECT_PART.fullmatch(part)
        if not match or not part:
            raise ValueError(_labelled("mcp select must be keys and [*] or [n], joined by dots: %s" % part[:40], label))
        if match.group(1):
            steps.append(match.group(1))
        for step in SELECT_STEP.findall(match.group(2)):
            steps.append("*" if step == "*" else int(step))
    return steps


def pick(value, steps, label="mcp select"):
    """The values a select path finds in value, as a list. A key or index that is absent finds nothing."""
    found = [value]
    for step in steps:
        out = []
        for item in found:
            if step == "*":
                if isinstance(item, list):
                    out.extend(item)
            elif isinstance(step, int):
                if isinstance(item, list) and step < len(item):
                    out.append(item[step])
            elif isinstance(item, dict) and step in item:
                out.append(item[step])
        if len(out) > MAX_VALUES:
            raise RuntimeError(_labelled("mcp select found over %d values; narrow it" % MAX_VALUES, label))
        found = out
    return found
