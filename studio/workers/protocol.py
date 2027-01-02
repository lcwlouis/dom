"""Keep dependency logs away from the worker protocol, including native writes."""

import json
import os
import sys


def output_channel():
    output = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    return output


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
            emit(output, "error", **({"code": error.code} if isinstance(error, Failure) else {}))
            raise SystemExit(1) from None
        emit(output, "done")
