#!/bin/sh
# The idle-wake hook of `Stop`: the native waiter for this host, or the Node command that does the same.
# Each is started with `exec`, so one process waits and its parent is Claude Code. A shell cannot go on
# after a failed `exec`, so the program must first answer a probe.
here=${0%/*}
program="$here/../lib/native/sessionyard-wait-$(uname -s)-$(uname -m)"
if [ "${AGENT_CHAT_NATIVE_WAIT:-1}" != 0 ] &&
  [ "$(exec 2>/dev/null; "$program" probe </dev/null)" = sessionyard-wait ]; then
  # A crashed Go program ends with code 2, which would wake the model. With `crash` it ends by a signal.
  export GOTRACEBACK=crash GOMAXPROCS=1
  ulimit -c 0
  exec "$program"
fi
exec node "$here/hook.js" wait
