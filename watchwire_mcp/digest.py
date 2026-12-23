"""Digest for watchwire-mcp: mask key-like tokens in a poll's report lines and build one wake body from
the result. Lines that are not wakes are held as pending notes for the next wake."""
import re


WAKE = ("NEW ", "MEMBER ", "FLAG ", "CAPPED ", "CLOSED ", "STOPPED ", "EXPIRED ")

HEAD = "Watchwire wake (relay, read-only). Handle each NEW line, then reply to close."

HEX_RUN = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{32,}(?![0-9A-Za-z])")

B64_RUN = re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_-]*[0-9])(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{40,}={0,2}")

# What watch.py writes after a chat text it cut at text_chars, so a reader knows to fetch the rest.
CUT = " [cut: %d more characters]"

# A key cut short at the end of the text, with or without the CUT mark after it, so it is shorter than
# B64_RUN's 40.
END_RUN = re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_-]*[0-9])(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{16,}(?=(?: \[cut: \d+ more characters\])?$)")

SAFE_HEADS = ("FLAG", "CAPPED", "NOTE", "OWN")

# The start of a kb watch's text. The topic key is the owner's own watch target, so it stays readable: a dated
# key is long enough to look like a token. The rest of the text is masked as usual.
KB_TOPIC = re.compile(r"KB topic [A-Za-z0-9][A-Za-z0-9._-]{0,199}(?= (?:written:|changed:|removed$))")

WATCH_HEAD = re.compile(r"(NEW|CLOSED|EXPIRED) \S+ src=[a-z][a-z0-9_]*")


def _masked(match):
    return "[masked %d chars]" % len(match.group(0))


def mask_all(text):
    """Mask every key-like run in a whole string: hex, base64-like, then a short run at the end."""
    return END_RUN.sub(_masked, B64_RUN.sub(_masked, HEX_RUN.sub(_masked, text)))


def mask(line):
    """The text after the first ' :: ' is masked and the header stays whole, and a line without ' :: ' is masked in full unless its first word is in SAFE_HEADS. A watch line (NEW, CLOSED or EXPIRED from a source) whose header is only its id and src= keeps its header, and its text gets the token masks but not the hex mask, so a watch id is never masked while a token in its text still is. The session reads the raw message in-process when it needs it.
    """
    head, sep, text = line.partition(" :: ")
    if sep:
        if WATCH_HEAD.fullmatch(head):
            if head.endswith(" src=kb"):
                topic = KB_TOPIC.match(text)
                if topic:
                    head, text = head + sep + topic.group(0), text[topic.end():]
                    sep = ""
            return head + sep + END_RUN.sub(_masked, B64_RUN.sub(_masked, text))
        return head + sep + mask_all(text)
    if line.split(" ", 1)[0] in SAFE_HEADS:
        return line
    return mask_all(line)


def api_self_re(operator_id):
    """Match a NEW line whose sender is the contact-URL form of the operator's Teams id."""
    return re.compile(r" from=\S*8:orgid:%s :: " % re.escape(operator_id), re.I)


def digest(out, pending, duty, api_self):
    """Turn one watch.py stdout into (body or None, cursors, new pending, dropped count).

    body is None when no line is a wake: the report lines become pending notes. Own API posts
    matching api_self are dropped first. The text after ' :: ' on every report line is masked.
    A wake body is the fixed head, the duty line if any, the pending notes, then the report lines.
    """
    lines = (out or "").strip().splitlines()
    all_report = [l for l in lines if not l.startswith("CURSOR ")]
    cursors = [l.split() for l in lines if l.startswith("CURSOR ")]
    report = [l for l in all_report if not (api_self and l.startswith("NEW ") and api_self.search(l))]
    dropped = len(all_report) - len(report)
    report = [mask(line) for line in report]
    if not any(l.startswith(WAKE) for l in report):
        return None, cursors, pending + report, dropped
    body = [HEAD] + (["ALSO, on every wake: " + duty] if duty else []) + pending + report
    return "\n".join(body), cursors, [], dropped
