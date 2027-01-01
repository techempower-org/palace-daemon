# A mine that seems stuck

On 2026-09-18 a drain mine waited 11 h 26 m at almost no CPU and ended before anyone had its stack (mempalace#548).
The daemon never kills a mine for taking long. Take the stack while it waits; afterwards it is gone.

1. **See whether it waits or works.** `GET /mine/status` has `active_mine`: `elapsed_s`, `cpu_s` and the mine's
   `phase` record. In the journal, `drain-mine: still running …` comes every 5 minutes with the CPU seconds since the
   last line. Elapsed time that climbs while CPU stays near zero is a wait.
2. **Read how to dump it.** Past its budget (`MEMPALACE_DRAIN_MINE_BUDGET_S`, 1 h) the journal has one warning with
   the exact command. Before that, use the `phase` record in `active_mine`:
   - It has `stack_signal: SIGUSR1` and a `stack_file`, and its `pid` is `active_mine.pid`: run `kill -USR1 <pid>` as
     the daemon's account, then read `stack_file`. It works while the mine is blocked and needs no ptrace right. The
     mine goes on.
   - It has no `stack_file`: **do not send SIGUSR1, it would end the mine.** Use `py-spy dump --pid <pid>`. It is not
     in the daemon's venv; install it in a venv of its own. Reading another process may need root
     (`kernel.yama.ptrace_scope`).
3. **Copy the stack file at once.** It is in the mine's private temp directory, which the daemon removes when the mine
   ends. A second signal adds a second dump: two, a minute apart, show whether anything moves.
4. **Keep with it** the `active_mine` answer and, if a thread waits on Postgres, what that session is waiting for
   (`pid`, `state`, `wait_event_type`, `wait_event`, `xact_start` from `pg_stat_activity`). Add them to
   mempalace#548. A stack names files and functions, not drawer text; the `target` names a transcript, so leave it
   out of a public issue.

After a mempalace upgrade, check this path once: while a drain mine runs, its `phase` record must name a `stack_file`.
Without it, step 2 falls back to a tool that is not installed.
