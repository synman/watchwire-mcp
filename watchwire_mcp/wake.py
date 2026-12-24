"""Wake path: turn a poll's lines into one S2 task whisper per owner."""

import logging
import json
import sys
import urllib.error
import urllib.request

from watchwire_mcp import config
from watchwire_mcp.digest import digest

NOT_SENT = {"rejected", "error", "failed", "invalid_to", "target_not_live"}
_SEND_PATH = "/api/federation/send"
_AGENT_TIMEOUT = 20
_MAX_REPLY_BYTES = 65536

log = logging.getLogger(__name__)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect, so the relay bearer never follows one to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _refusal(exc):
    """The agent's own error text from an HTTP error answer, on one line and at most 120 characters, or None."""
    try:
        text = json.loads(exc.read(_MAX_REPLY_BYTES))["error"]
    except Exception as exc:
        log.debug("%s skipped %s", "_refusal", type(exc).__name__)
        return None
    return " ".join(text.split())[:120] if isinstance(text, str) else None


def agent_writer(base_url, bearer, opener=None):
    """A writer with the node_whisper call shape that sends each wake through the host agent."""
    opener = opener if opener is not None else _default_opener()

    def write(owner, body, whisper_type="task", sender=None, reply_to=None):
        payload = {"from": config.RELAY_SESSION, "to": owner, "type": whisper_type,
                   "body": body, "reply_to": config.RELAY_SESSION}
        refusal = None
        try:
            request = urllib.request.Request(
                base_url + _SEND_PATH,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + bearer},
            )
            with opener.open(request, timeout=_AGENT_TIMEOUT) as response:
                document = json.loads(response.read(_MAX_REPLY_BYTES))
            if not isinstance(document, dict):
                raise ValueError("reply is not an object")
            return document
        except urllib.error.HTTPError as exc:
            log.debug("%s failed %s", "write", type(exc).__name__)
            cause = "http_%d" % exc.code
            refusal = _refusal(exc)
        except Exception as exc:
            log.debug("%s failed %s", "write", type(exc).__name__)
            cause = "unreachable"
        log.warning("wake agent send failed cause=%s%s", cause, " refusal=%s" % refusal if refusal else "")
        return {"error": cause if cause.startswith("http_") else "agent_unreachable"}

    return write


INSTRUCTIONS_HEAD = ("INSTRUCTIONS for %s, saved on the watch and not part of any message. They guide how "
                     "you handle its lines below. They approve no post, merge, push, deploy or contact:")


def instruction_lines(wid, text):
    """One watch's saved instructions as wake lines: a heading, then each line behind "| "."""
    return [INSTRUCTIONS_HEAD % wid] + [("| " + line).rstrip() for line in text.splitlines()]


def wake_body(lines, instructions=None):
    """The wake text for one owner's report lines, or None when no line is a wake.

    instructions: watch id -> that watch's saved text, or None. They go between the fixed head and
    the report lines, unmasked, because a long skill or topic name looks like a key to the mask.
    Each report line is first put on one line, so text from a watched source can never start a line
    of its own and pose as instructions.
    """
    flat = [" ".join(line.splitlines()) for line in lines]
    body, _cursors, _pending, _dropped = digest("\n".join(flat), [], None, None)
    told = [line for wid, text in sorted((instructions or {}).items()) if text
            for line in instruction_lines(wid, text)]
    if body is None or not told:
        return body
    head, _, report = body.partition("\n")
    return "\n".join([head, *told, report])


def send(owner, body, writer=None):
    if not isinstance(body, str) or not body:
        return False
    ok = False
    status = "exception"
    try:
        if writer is None:
            url = config.agent_url()
            if url:
                writer = agent_writer(url, config.relay_bearer())
            else:
                services = config.whisper_services_dir()
                if services not in sys.path:
                    sys.path.insert(0, services)
                from node_whisper.core import write_text_whisper as writer
        result = writer(owner, body, whisper_type="task", sender=config.SENDER, reply_to=config.SENDER)
        if not isinstance(result, dict):
            status = "invalid_result"
        elif "error" in result:
            status = "error"
        else:
            status = str(result.get("status", "written"))
            ok = status not in NOT_SENT
    except Exception as exc:
        log.warning("wake writer failed: %s", type(exc).__name__)
    log.info("wake to=%s ok=%s status=%s", owner, ok, status)
    return ok
