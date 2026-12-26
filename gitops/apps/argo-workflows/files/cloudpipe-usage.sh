# cloudpipe-usage.sh — run a step's command and report its container's CPU and
# memory use at exit (openspec replace-kubecost-with-billed-cost, D8).
#
#   sh /path/to/cloudpipe-usage.sh <command> [args...]
#
# POSIX sh only, so it runs unchanged under dash (Debian/Ubuntu images), BusyBox
# ash (Alpine) and bash. It is mounted from a ConfigMap, not baked into images.
#
# WHAT IT WRITES. At exit, one line of JSON to $CLOUDPIPE_USAGE_FILE (default
# /tmp/cloudpipe-usage.json), which the template reads as its `cloudpipe-usage`
# output parameter. Every usage field is null when it could not be read: the
# cost engine treats null as "unknown", never as zero.
#
#   v                     format version (1)
#   exit_code             the command's exit status, as this script exits with
#   signal                TERM or INT if one arrived during the run, else null
#   wall_seconds          command run time, whole seconds
#   cpu_usage_usec_start  cpu.stat usage_usec before the command started
#   cpu_usage_usec_end    cpu.stat usage_usec after it exited
#   mem_peak_bytes        memory.peak: the container's peak since it started
#   mem_mean_bytes        mean of memory.current sampled every interval while
#                         the command ran; null if it ended inside one interval
#   mem_samples           how many samples that mean is over
#   memory_max, cpu_max, cpu_weight
#                         the cgroup's limits, raw ("max", "200000 100000", ...)
#
# The cgroup is the container's own (cgroup v2, cgroup namespace), so the figures
# cover the main container: the command, its children, and this script, which is
# negligible. On a cgroup v1 node the files are absent and the fields are null.
#
# SIGNALS. The command runs in the FOREGROUND, and this script never forwards a
# signal to it. Argo's emissary starts the main command in its own process group
# and delivers every signal to the whole group (osspecific.Kill: kill(-pgid)), for
# kubelet's TERM and `argo stop` alike, so the command already receives each
# signal directly, exactly once. Forwarding would deliver it twice, which breaks
# a step whose TERM handler does cleanup, such as uploading a checkpoint. A
# foreground command also keeps the default INT disposition and its stdin, both
# of which a POSIX non-interactive shell takes away from a background job (and,
# under dash and BusyBox, `set -m` cannot restore without a terminal). This
# script only traps TERM and INT, so it outlives the command and writes the
# report. A signal sent to this script's PID alone (not its group) is noted but
# not passed on; nothing in Argo does that.
#
# NEVER CHANGES THE OUTCOME. It writes nothing to stdout (a script template's
# stdout is its `outputs.result`), exits with the command's own status, and
# swallows every error of its own: an unreadable cgroup or an unwritable report
# costs the report, never the step.
#
# Tunables (environment): CLOUDPIPE_USAGE_FILE, CLOUDPIPE_USAGE_INTERVAL (seconds,
# default 30), CLOUDPIPE_CGROUP_DIR (default /sys/fs/cgroup; tests point it at a
# fake tree).

if [ "$#" -eq 0 ]; then
  echo "cloudpipe-usage.sh: no command given" >&2
  exit 2
fi

_cu_out=${CLOUDPIPE_USAGE_FILE:-/tmp/cloudpipe-usage.json}
_cu_cg=${CLOUDPIPE_CGROUP_DIR:-/sys/fs/cgroup}
_cu_interval=${CLOUDPIPE_USAGE_INTERVAL:-30}
_cu_signal=

# A whole non-negative integer, or nothing.
_cu_int() {
  case $1 in
    '' | *[!0-9]*) return 1 ;;
  esac
  printf '%s' "$1"
}

# The first line of a cgroup file, or nothing.
_cu_read() {
  _cu_v=
  [ -r "$_cu_cg/$1" ] || return 1
  IFS= read -r _cu_v <"$_cu_cg/$1" 2>/dev/null || [ -n "$_cu_v" ] || return 1
  printf '%s' "$_cu_v"
}

_cu_cpu_usec() {
  [ -r "$_cu_cg/cpu.stat" ] || return 1
  while read -r _cu_k _cu_n; do
    if [ "$_cu_k" = usage_usec ]; then
      _cu_int "$_cu_n"
      return
    fi
  done <"$_cu_cg/cpu.stat" 2>/dev/null
  return 1
}

_cu_now() {
  _cu_int "$(date +%s 2>/dev/null)"
}

# JSON value: a number as is, anything else as a string, empty as null. The raw
# limit strings hold only digits, spaces and "max", so need no escaping beyond
# refusing anything with a quote or backslash.
_cu_num() {
  if [ -n "$1" ]; then printf '%s' "$1"; else printf null; fi
}
_cu_str() {
  case $1 in
    '' | *'"'* | *\\*) printf null ;;
    *) printf '"%s"' "$1" ;;
  esac
}

# Mean memory, sampled in the background so the command can stay in the
# foreground. The sampler is a background job, so it ignores INT; a group TERM
# ends it early, and the mean then covers the run up to the signal. It keeps a
# running "sum count" in a file because it is a separate process.
_cu_samples=${TMPDIR:-/tmp}/cloudpipe-usage.$$.samples
_cu_sampler() {
  # `$!`, not a variable assigned after the `&`: BusyBox runs a pending trap
  # between those two commands, and a stop landing there killed nothing and
  # left the sleep behind. `$!` is set by the `&` itself. Before the first
  # sleep it is empty here (this subshell has started no job), so the kill is
  # a harmless no-op.
  #
  # KILL, not TERM, for the sleep: a TERM that reaches the just-forked child
  # before it has exec'd `sleep` (or, under BusyBox, while it runs the sleep
  # applet in-process) lands on the handler it inherited from this shell, is
  # consumed, and the sleep runs out its interval. KILL cannot be caught or
  # deferred, and a sleep has nothing to clean up. (Even a stray sleep would be
  # harmless: this script never waits on it, emissary waits only for this
  # script's PID, and the container ends with emissary as PID 1.)
  trap 'kill -9 $! 2>/dev/null; exit 0' TERM
  _cu_sum=0
  _cu_cnt=0
  while :; do
    sleep "$_cu_interval" &
    wait $! || exit 0
    _cu_m=$(_cu_int "$(_cu_read memory.current)") || continue
    _cu_sum=$((_cu_sum + _cu_m))
    _cu_cnt=$((_cu_cnt + 1))
    printf '%s %s\n' "$_cu_sum" "$_cu_cnt" >"$_cu_samples" 2>/dev/null || exit 0
  done
}

_cu_cpu0=$(_cu_cpu_usec)
_cu_t0=$(_cu_now)

# The sampler is started BEFORE this script traps TERM. A freshly forked
# BusyBox subshell briefly keeps its parent's traps; had this script's
# `_cu_signal=TERM` trap been set, a TERM in that window (the stop below, after
# an instant command) ran it in the sampler, was swallowed, and the sampler
# slept on while `wait` hung. Started first, the sampler holds either the
# default disposition (TERM kills it) or its own exiting trap, nothing between.
_cu_sampler </dev/null >/dev/null 2>&1 &
_cu_sampler_pid=$!

trap '_cu_signal=TERM' TERM
trap '_cu_signal=INT' INT

# `( exec ... )`, not a bare "$@": BusyBox runs some applets (sleep among them)
# inside the shell process itself, where this script's TERM trap would catch the
# command's signal and the command would "exit 0". The subshell is always a
# separate process, and exec gives it the default signal dispositions.
(exec "$@")
_cu_rc=$?

kill "$_cu_sampler_pid" 2>/dev/null
wait "$_cu_sampler_pid" 2>/dev/null

_cu_report() {
  _cu_t1=$(_cu_now)
  _cu_wall=
  if [ -n "$_cu_t0" ] && [ -n "$_cu_t1" ]; then
    _cu_wall=$((_cu_t1 - _cu_t0))
  fi
  _cu_mean=
  _cu_n=0
  if [ -r "$_cu_samples" ] && read -r _cu_s _cu_c <"$_cu_samples" 2>/dev/null; then
    if _cu_int "$_cu_s" >/dev/null && _cu_int "$_cu_c" >/dev/null && [ "$_cu_c" -gt 0 ]; then
      _cu_mean=$((_cu_s / _cu_c))
      _cu_n=$_cu_c
    fi
  fi
  rm -f "$_cu_samples" 2>/dev/null
  printf '{"v":1,"exit_code":%s,"signal":%s,"wall_seconds":%s,"cpu_usage_usec_start":%s,"cpu_usage_usec_end":%s,"mem_peak_bytes":%s,"mem_mean_bytes":%s,"mem_samples":%s,"memory_max":%s,"cpu_max":%s,"cpu_weight":%s}\n' \
    "$_cu_rc" \
    "$(_cu_str "$_cu_signal")" \
    "$(_cu_num "$_cu_wall")" \
    "$(_cu_num "$_cu_cpu0")" \
    "$(_cu_num "$(_cu_cpu_usec)")" \
    "$(_cu_num "$(_cu_int "$(_cu_read memory.peak)")")" \
    "$(_cu_num "$_cu_mean")" \
    "$_cu_n" \
    "$(_cu_str "$(_cu_read memory.max)")" \
    "$(_cu_str "$(_cu_read cpu.max)")" \
    "$(_cu_num "$(_cu_int "$(_cu_read cpu.weight)")")" \
    >"$_cu_out"
}
_cu_report 2>/dev/null || :

exit "$_cu_rc"
