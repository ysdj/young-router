"""Shared process-lifecycle limits used by the Core and proxy workers.

Who waits for what -- the pair that keeps being got wrong:

* A stop waits for nothing.  A restart, an install, the app quitting and the
  Core stopping its own proxy all end the same way: the pids the bundle is
  running are killed together (``scripts/app-processes.sh stop``,
  ``CoreServiceController.stop``), and the replacement starts as soon as they
  are gone.  The loopback listener is free in that instant, and a turn cut
  there is one the client reconnects through.  No drain budget belongs in that
  path, and a signal ladder that gives the tree time to unwind is not a faster
  version of it -- it is the wait, put back.
* A worker that is *retired* rather than killed -- the rolling reload a settings
  apply performs, or a group signalled because its Core is gone -- ends its
  active requests immediately. The client reconnects to the replacement worker;
  the proxy does not synthesize a terminal error that describes the restart as
  an upstream failure.

There is no third case.  A marker file once meant to tell an app exit from a
replacement, and a stop grace that went with it, were never written by anything:
every stop was already a kill, so no worker was ever alive to read them.
"""

from __future__ import annotations


# Fallback graceful bound passed at startup. The installed shutdown patch
# overrides it for a rolling worker replacement.
PROXY_DRAIN_GRACE_SECONDS = 14_400.0


def proxy_drain_grace_seconds() -> float:
    """The graceful bound uvicorn is started with (see the constant).

    Not a budget for a restart or an install: those kill the captured tree and
    start the replacement without waiting for any drain at all (module
    docstring), so nothing in those paths may read this.
    """

    return PROXY_DRAIN_GRACE_SECONDS
