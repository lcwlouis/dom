"""Keep dependency logs away from the worker protocol, including native writes."""

import json
import os
import sys
import traceback

WORKERS = os.path.dirname(os.path.abspath(__file__))


def output_channel():
    output = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    # A worker that dies while loading (a library its lock moved on, a missing file) says where, for the studio's log.
    sys.excepthook = lambda _, error, __: emit(output, "error", where=where(error))
    return output


def where(error):
    """The kind of error and the worker's line it came from, never its text, which could hold what someone said."""
    frames = traceback.extract_tb(error.__traceback__)
    # The worker's own line says which step failed; the deepest one is often the same line of a library for all of them.
    ours = [frame for frame in frames if os.path.dirname(os.path.abspath(frame.filename)) == WORKERS] or frames
    place = f"{os.path.basename(ours[-1].filename)}:{ours[-1].lineno}" if ours else "unknown:0"
    return f"{type(error).__name__} at {place}"


class Failure(Exception):
    """A failure with a fixed reason code the studio reports. The code is all that crosses: no text, no paths."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def emit(output, event, **fields):
    print(json.dumps({"event": event, **fields}), file=output, flush=True)


def serve(output, render):
    emit(output, "ready")
    for row in sys.stdin:
        try:
            render(json.loads(row))
        except Exception as error:
            emit(output, "error", where=where(error), **({"code": error.code} if isinstance(error, Failure) else {}))
            raise SystemExit(1) from None
        emit(output, "done")
