# Changelog

All notable changes to convoy are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project is pre-1.0,
so changes accumulate under **Unreleased** and are cut into tagged releases.

An addition to a public protocol a consumer keys on — a new process exit code, a new
telemetry `outcome` / `error_kind` value, event, or field, or a new series.toml key — is
marked
**(consumer-affecting)** even though it is additive, so a tool driving convoy as an
engine knows to sync rather than silently mis-handle the new value. See the versioning
discipline in [docs/design/02-formats.md](docs/design/02-formats.md).

## [Unreleased]

### Added

- **(consumer-affecting) An account has a file of settings, `config.toml` in `CONVOY_HOME`
  (CONV-B108).** `record` (true by default), `store` (the folder its gates record in) and
  `store_keep_days` (a number of days, 1 or more, or `"forever"`; 90 by default) are read;
  `series_state` and `notice_command` are taken and checked for later use. It may carry the schema
  stamp. An unknown key or a wrong value is a usage refusal, naming the file and the key, of `convoy
  gate`, `convoy_gate` and `convoy store prune`, and the hook answers it as a gate file that does not
  load. With `record = false` no gate of the account writes a run folder, not even one `--log-dir`
  names, and an advisory of kind `record` says so.
- **(consumer-affecting) `convoy store prune` deletes old run folders (CONV-B108).** For good, when
  called and never by a gate: those of the account's store whose newest line is older than
  `store_keep_days` of `config.toml`, 90 days where the file or the key is absent; stderr says which
  limit it used and where that came from. It deletes only what has the name of a run folder and
  holds nothing but what a gate puts in one, or nothing at all, leaves a run that is still being
  written, follows no link, begins with the oldest, and tells each folder as it deletes it, and what it
  left and why. What it leaves is what `convoy verify` then answers by. It prints `pruned`, also as `--json`
  (`removed`, `kept`, `left`), and refuses with exit 3, deleting nothing, a store that is a link,
  belongs to another account or cannot be read, and where the per-user directory, so the file, is
  not known.
- **(consumer-affecting) The hook records its gates (CONV-B108)**, in the store of the account, whole
  outputs and envelope like `convoy gate`, and prints nothing of it. Each line of the hook log that
  tells of a gate has `log_dir` and `run_id`, and its `advisories` say why there is no record. In a
  clean tree such a record is evidence for `convoy verify --results <store>`, which did not see the
  hook's verdicts before; so its red counts there too. For that the hook asks git which tree it judges
  and whether it is clean, which it did not before: before the first check and after the last, at most
  10 s each time. A git that does not answer by then leaves those fields `null` and changes no verdict.
  The time plan of the hook keeps those 20 s, so a firing waits that much less for its turn, and the
  budget warning of `convoy validate` counts them.
- **(consumer-affecting) New fields (CONV-B108).** `run_id`, the name of the run folder, in the
  envelope, beside `log_dir`. In each of the `runs` of a check entry, `output_path` now names the log
  of that run, where it was `null`.
- **(consumer-affecting) The gates of every account of a machine can take turns (CONV-B107).**
  `convoy machine init`, run once by an administrator, makes one folder (`%ProgramData%\convoy`,
  `/var/lib/convoy` or `/Library/Application Support/convoy`; `CONVOY_MACHINE_DIR` moves it) with
  `machine.toml`, which every account reads and only the one that made it writes, and `slots/`, where
  every account locks the files of the slots, and only the one that made it moves or deletes it. It
  prints `created` or `exists`, also as `--json`, and refuses with exit 3, changing nothing, a folder
  of which a part is a link or belongs to another account. On a machine without the folder the gates
  of one account take turns as before, and every verdict that asked for a slot has an advisory of
  kind `slot` that says so, as a line of the hook log does. A folder in the system's place counts as
  none when a part of it is a link, cannot be examined, or belongs neither to the account of the gate
  nor to the system's own (root, or on Windows the system and the administrators): the advisory then
  names the path and says why. One that `CONVOY_MACHINE_DIR` names is taken as it is.
- **(consumer-affecting) `hook_waits_for_slot` in `machine.toml`**, true by default. With `false` a
  gate of the hook takes no slot and runs beside whatever holds one, and its log line says so.
- **(consumer-affecting) A check may state `silence_seconds` (CONV-B107)**, 1 to 2592000: it is ended
  when it prints nothing for that long. Its red has the new class `silent`, for the operator, with
  `timed_out` `false` and `exit_code` `null`, and the gate repeats it as it repeats one past its time
  limit. `convoy run` honours the key. It is read only in a file with the schema stamp.
- **(consumer-affecting) A red by a limit says what ended the check and whether anything is left
  (CONV-B107).** Each check entry of the envelope, each of its `runs` and each line of `results.jsonl` has
  `killed_by` (`job object`, `control group`, `process group` or `process tree`) and `survivor`
  (`true`, `false` when the means proves that no process is left, `null` when nobody can say); both
  are `null` for a check no limit ended. A hook log line has them when a limit ended one of its checks.
- **(consumer-affecting) A gate judges at one of two points, and may name its tasks
  (CONV-B104).** A check says with `judged_at` where it is judged: `attempt`, on a task's own
  tree, `integration`, on the tree that joins the task to the base, or `both`, the default.
  `convoy gate --at attempt|integration` (`at` on `convoy_gate`), `--task <id>` at `attempt`,
  `--members <ids>` at `integration` and `--base <commit>` (`task`, `members` and `base`) say
  what is judged. The checks that gate the phases of the tasks run, which `--phase` or `--check`
  narrow; a named task with no blocking check at the point is a usage refusal that names it,
  unless its `[[prs]]` table states `ungated = true`, and so is a task argument against a file
  with no `[[prs]]`. A check named with `--check` that is not judged at the point asked for is
  refused by name. The envelope gains `at`, `task`, `members`, `base` and `not_applicable`, the
  checks of the other point, and `left_out` lists only those of the point judged. In plain text,
  and beside `--brief`, `convoy gate` names on stderr the checks a selection left out and those of
  the other point, and says when no check ran. A hook log line of a firing that had nothing left
  to judge has `nothing_left`. The hook's time plan, and the budget warning of `convoy validate`,
  count only the checks a hook may run.
- **(consumer-affecting) A check may say what it reads besides the tree (CONV-B104).**
  `reads`, a list among `base`, `history` and `branch`, has the gate give the check
  `CONVOY_BASE` with `CONVOY_TASK` or `CONVOY_MEMBER_TASKS`, in its environment and where its
  `run` names them in braces; without what it needs the gate is refused, as it is for a task id
  that is not made of ASCII letters, digits, `.`, `_`, `/` and `-`, is empty or starts with `-`
  or `/`. `convoy verify` says in the `note` of a covered `reads` check that the base and the
  tasks of its results were not compared. A hook does not run
  such a check, nor one judged at `integration`: it lists them in `left_out`, and when no
  blocking check is left it writes a `not_judged` line and exits 0. `convoy run` refuses in
  pre-flight a file with a `reads` check and names `convoy gate`; `convoy validate` accepts it.
  `convoy run` ignores `judged_at`.
- `judged_at`, `reads` and `[[prs]] ungated` are read only in a file with the schema stamp.
  `ungated` is for the gate: pre-flight advises such a PR as it advises any other.

  Blast radius. A file that already writes `CONVOY_TASK`, `CONVOY_MEMBER_TASKS` or
  `CONVOY_BASE` in a `run` (as `${NAME}`, `$NAME`, `%NAME%` or `$env:NAME`), filled until now from
  the environment convoy is started with, is refused at load from this release by everything that
  loads the file; so is a `${...}` of one of them in `asset`, `env`, `[env]` or `pins`. A variable of your own needs another name. A value of one of the three in that
  environment no longer reaches any check of a gate, also one whose own script reads it;
  `convoy run` leaves it as it was. A stamped file that already uses `judged_at`, `reads` or
  `ungated` for something of its own is now read as above, and an unstamped one is refused.

- **(consumer-affecting) Every red carries a class, which says who acts on it.** `product` (the
  command ran and failed: the implementer), `seal` (a pinned file is not as pinned: the check
  author), `environment` (a shell that cannot be started, a missing command or a listed exit
  code: the operator) and `cap` (killed by its time limit: the operator). `blocked` still means
  any blocking check that is not green. A shell that cannot be started, as for a command line longer
  than the system takes, is such a red and the next check runs, where the gate ended in an error. Each check entry of the envelope, each line of
  `results.jsonl` and each check of a hook log line has `class` and, in the first two, `runs`;
  the brief envelope has `classes`; a hook log line has `left_out`, and a stop the hook lets
  through without a verdict has the `outcome` `not_judged` and a `reason`.
- **(consumer-affecting) A check may list what it needs.** `requires` lists programs, looked up
  before it runs on the `PATH` it runs with (on Windows by its `PATHEXT`), on every caller,
  `convoy run` included: a
  missing one is `environment` and the command does not run. `environment_exit_codes` lists
  exit codes that mean the same, and refuses a 0, which is a green. Both are read only in a file with the schema stamp. `convoy
  validate` advises each check that names no `requires`, with the advisory kind `requires`.
- **(consumer-affecting) The gate repeats a killed or unsteady check.** A check a limit killed is
  run again `[gate] repeat_after_kill` times (0 to 3, **default 1**, so a hung check now takes
  twice its limit), and a `product` red of a check as often as its `reruns` (0 to 3, default 0),
  where one green run makes it green. The result is that of the last run, also when the next one
  could not run its command; each check entry lists them in `runs`, says in `not_repeated` why a
  repeat did not run, and the run folder keeps each output (`<NN>-<name>.run<K>.log`). Under the
  hook a repeat starts only when it and the checks still to run fit before the hook's deadline.
  `convoy run` repeats nothing. The two keys, and the
  `[gate]` table, are read only in a file with the schema stamp; a file that already has a
  `[gate]` table of its own is refused.
- **(consumer-affecting) A series file may carry a schema stamp, and under it an unknown key is
  refused (CONV-B102).** `convoy_schema = 1` at the top of the file, above its first table. In a
  file with it, a name no loader reads is refused with exit 3, and the refusal names it and,
  when one is close, the key it was likely meant to be. `[extra]` is reserved in such a file:
  convoy never reads it, so another tool keeps what it needs there, and an `extra` that is not a
  table is refused. A newer stamp than the engine reads is refused, naming both, and `convoy
  gate --trust` pins nothing for a stamp it cannot read. A stamp written
  under `[series]` is no stamp, and is told, or refused beside a real one, with the place where
  it is read. `machine.toml` may carry the stamp too, and nothing written there refuses a gate.
  `convoy init` and `convoy gate --init` write it.
- **The keys of the series file are listed in `docs/design/02-formats.md`** as settings,
  declarations and structural keys, with their values and defaults, and a test holds the lists to
  the loader.

### Changed

- **(consumer-affecting) A gate records in the store of its account, and no longer in the system's
  temporary folder (CONV-B108).** The store is what `CONVOY_GATE_LOG_ROOT` names, as before, else
  `store` in `config.toml`, else `~/.convoy/store`.

  Blast radius. A program that looked for `convoy-gate-…` in the temporary folder finds the folder in
  `log_dir`. Nothing cleans the store but `convoy store prune`, and it holds all that the checks of
  the account printed, secrets included; `record = false` turns the record off. The run folders
  that earlier versions left in the temporary folder stay there. A folder that `CONVOY_GATE_LOG_ROOT`
  puts in the repository that is judged is no longer used, also outside the workspace: the gate runs
  without a record and says so.
- **(consumer-affecting) `results.jsonl` has one line for each finished run of a check, and its
  `schema_version` is `2` (CONV-B108).** It had one for each check, whatever its runs. Each line is
  written as the run ends and says of that run what the envelope says of the check, with the new
  `run_id`, `ts` and `key` (`null` for now). A reader takes the last line of a check for its result.
  `convoy verify` reads both versions.
- **(consumer-affecting) A hook whose wait for a slot ends runs no check, and ends `busy`
  (CONV-B107).** Until this release it ran its gate beside the other one. The first such stop of a
  subagent is refused with exit 2; at the second it may stop, recorded as `not_judged`, which the
  messenger reports with exit 2. A line of either kind has the new `waited_for`, `slot` or `tree`,
  which a stop held up by the judge lock of its tree has too. `convoy gate` and `convoy_gate` run
  without a slot when `wait_seconds` passes, as before, and so does any gate, the hook's too, when the
  queue cannot be used.

  Blast radius. It happens when the slot stays taken for as long as the hook may wait: a short
  `wait_seconds` makes that frequent, and so does a file whose limits leave little of the hook's
  timeout. The checks of such a stop were never run, which is what `convoy verify` reports, so
  nothing turns green by it. A stop that ended `busy` is the first of the two, so a red found at the
  second is not handed back to the subagent: the hook lets it stop, and the `reason` of that log line
  is now `red on the retry; the subagent may stop`.
  `hook_waits_for_slot = false` in `machine.toml` judges beside whatever holds the slot, as such a
  hook did. And a machine-wide file, once made, is used in place of the
  `machine.toml` of every account, whole and not key by key: `convoy machine init` says so, and names
  the file of the account that runs it when there is one.
- **(consumer-affecting) A killed check takes every process it started with it (CONV-B107).** On
  Windows a check runs in a job object, so a process whose parent had exited no longer outlives the
  kill; a program a check starts can no longer leave that job, so one that insists on it
  (`CREATE_BREAKAWAY_FROM_JOB`) fails to start. On Linux a check runs in a control group of its own where the
  account may make one, and elsewhere in its process group as before. This holds for a check of
  `convoy run` too. An agent and a git command are ended as before, and a check that ends by itself
  leaves running what it left running.
- **(consumer-affecting) `independent_red` counts only `product` reds, and the telemetry
  `schema_version` is `2`.** A held-out check killed by its limit, or an isolation that nothing
  backed under `convoy run`, counted before and no longer does. Every telemetry line carries the
  new number.
- **(consumer-affecting) A failed pin is for the check author, and only the work's reds are to be
  repaired.** The brief lists the `product` reds to repair and, apart from them, the others with
  the role of each; a pinned file in the workspace is named for the implementer that changed it
  to put back. Both legs of the hook ask for a fix only when some red is `product`: otherwise the
  judge blocks once, runs the gate again at the next stop and lets the agent go as
  `not_judged`, which the messenger reports with exit 2. A stop let through because the judge
  lock was still held is `not_judged` too, where it was `busy`, and the orchestrator hears it.
- **The exit codes live in `convoy.core.exit_codes`.** `convoy run` imports them from there, and
  no module of the gate loads the run driver. The codes are unchanged.
- **(consumer-affecting) A top-level `check` table is refused (CONV-B102).** Written `[[check]]`
  or `[check]`, it is `[[checks]]` misspelt: the checks in it did not run while the gate was
  green, and 0.21.0 only told it. `convoy gate`, `convoy gate --trust`, `convoy_gate`, `convoy
  verify` and `convoy validate` now refuse the file, stamp or no stamp, and name `[[checks]]`;
  `--trust` pins nothing, and the hook judges nothing by it. `convoy run` neither refuses nor
  tells it in a file without the stamp.
- **(consumer-affecting) More unread keys are told (CONV-B102).** Since 0.21.0 an unread key
  inside `[governance]`, `[series]` or `[[prs]]` got no advisory; the gate now tells them, and
  `convoy validate` of a series tells those of `[branches]`, `[paths]`, `[review]` and the two
  role tables as well. No verdict or exit code changes for a file without the stamp.
- **What this release can refuse in a file that loaded before.** Without the stamp, only a file
  with a top-level `check` table (a hook whose file holds one judges nothing until the file is
  corrected and trusted again) and one with a top-level `extra` of its own, an `[extra]` table
  included, which is refused with the instruction to add the stamp. A file that already uses,
  for something of its own, a name
  that later work on the gate takes (`[gate]`, `[policy]`, `[roles]`, `[harness]`, `[loop]`,
  `[requirements]`, or a check key such as `covers`) is refused from the release that adds the
  name; a file that adds the stamp moves tables of its own under `[extra]`. The keys that shipped
  before the stamp stay known to a file without it: `[env]`, and on a check `phases_from`, `env`,
  `timeout_seconds` and `pins`.

### Fixed

- **(consumer-affecting) A stop let through because the gate could not run is told to the orchestrator
  (CONV-B109).** At the second stop of a subagent, a gate that could not run, as for a spec that does
  not load, a full disk or a folder in the place of a lock, was logged as `usage`, which the messenger
  passes over: it ran a gate of its own or, for an agent with a worktree of its own, said that the
  judge had left no record, with exit 0. Such a stop is `not_judged` now, its `reason` has the error,
  and the messenger reports it with exit 2. The first stop is refused and logged `usage` as before.
- **(consumer-affecting) An error that convoy did not foresee no longer lets an agent stop unjudged
  (CONV-B109).** Such an error ended the hook with exit 1, which Claude Code does not read as a
  refusal, and left no line in the log. It is now a gate that could not run: the first stop is refused
  with exit 2 and a `usage` line, and the next one is let through as `not_judged`, which the messenger
  reports with exit 2. An error that comes before the hook knows that the spec is trusted, as for an
  event whose folder no system takes or a trust list that cannot be read, writes no line, since the
  project may be one nobody trusts: the next stop then says the reason on stderr, with exit 0, and so
  does one of a user whose home folder is not known, which said nothing. A line of the log that cannot
  be written, for whatever reason, is told on stderr and changes no verdict.
- **A pipe, a device or a folder in the place of a file of `.convoy/` no longer costs a verdict
  (CONV-B109).** On POSIX the hook opened a pipe that the judged agent had put at `hook.log`,
  `hook.log.lock` or `judge.lock`, and waited until Claude Code ended it with nothing said. Such a
  thing is not opened any more. A log that is none is told on stderr, and the verdict stands. What
  stands in the place of a lock goes by its age, as a lock that names no process does, and a folder
  there is a gate that could not run, which says what to remove. On Windows a judge lock is no longer
  made at the target of a symbolic link that leads to nothing. A lock file that holds no text no
  longer ends the hook in an error, and neither does one that became a folder while a gate ran.
- **A pipe behind the `.git` file of the judged agent's tree no longer keeps the hook (CONV-B109).** The
  `.git` of a worktree names a folder whose `commondir` and `gitdir` the guard of the plugin and the
  hook read, and on POSIX a pipe there kept both until Claude Code ended them. Such a tree is read as
  no linked worktree, as for any pointer git did not write. The spec of a project and the trust list
  are opened only as regular files too; a series file that the operator names may still be a pipe.
- **(consumer-affecting) A NUL in the `run` or the `asset` of a check is refused when a gate loads
  the file (CONV-B109)**, naming the check and the key, by `convoy gate`, `convoy gate --trust`,
  `convoy_gate`, `convoy verify`, `convoy validate` and the hook. In `asset` it ended a gate,
  `convoy validate` and the hook in an error, and the exit 1 of the hook let the agent stop
  unjudged. `convoy run` still loads such a file.
- **An `asset` that the system cannot look at is an isolation that nothing backs (CONV-B109)**, as one
  that does not exist is: the refusal of `convoy gate` and `convoy validate`, exit 3, names the check.
  On Windows a path longer than some 32,000 characters ended both in an error. The pre-flight of `convoy
  run` makes the same look, so it refuses there too, a NUL in `asset` included, where it ended in an
  error.
- **A TOML file nested too deep is refused as one that is no TOML (CONV-B109)**, a series file, also
  by `convoy run`, and the trust list, where it ended the command or the hook in an error. So is a
  trust list that holds a number longer than Python reads. `convoy gate --trust` refuses a list that
  is no text, too, and names it, where it ended in an error.
- **A verdict whose text holds U+2028, U+2029 or U+0085 reaches the messenger (CONV-B109).** The
  hook log was split at those characters too, so the line of such a verdict was lost for it, and it
  judged again or said that nobody had.
- **A JSON text nested very deep, and half a character, no longer end the hook in an error
  (CONV-B109).** Such a line of a transcript is passed over, as in the hook log, such an event is
  none, and half a character that an event names is logged as JSON escapes it.
- **The hook keeps its exit code when nobody reads its stderr any more (CONV-B109).** It ended with
  exit 120, which Claude Code does not read as a refusal, while its log line said 2.
- **Whether a process still runs is asked of the system itself (CONV-B109).** On Windows convoy
  asked `tasklist`, with no limit, so the judge lock, `convoy status` and `convoy unlock` could wait
  for ever; and when that program failed, or the name of the process held a comma, a live process
  read as dead, and a second gate took the judge lock of the first. A process that cannot be asked
  about now counts as alive.
- **The lock of a run is released while another program reads it (CONV-B109).** On Windows a
  `convoy status` at that moment made the release fail: the run ended in an error, and the lock stayed.

## [0.21.0] - 2026-12-27

**Minor**, by the test in `docs/design/02-formats.md`: twelve entries below carry
**(consumer-affecting)**. They add series keys, envelope fields, advisory kinds, options, a command and
an exit code, and some change what an existing file or request does.

What changes for whoever changes nothing. Gates of one user on one machine run one at a time, so a gate
that starts beside another waits for it, the hook for part of its time limit; `[gate] slots` in
`~/.convoy/machine.toml` changes the number, and `slots = 0` lets them run side by side as before. Each `convoy gate` and `convoy_gate` run leaves a
folder with its record in the system's temporary folder, which convoy does not delete. A request for
several phases is refused when no blocking check covers one of them. A `timeout_seconds` above 30 days
is refused. A key convoy does not read is named in an advisory, and `timeout_seconds`, `phases_from`,
`env` or `pins` on a check, or a top-level `[env]`, ignored until now, is applied or refused. A check
that times out always ends, and is red also when the system cannot start the kill command. An independent
check whose `asset` lies inside the judged folder is refused also when the path is written in the
`\\?\` form.

What is new and used only when asked for: `convoy verify`, `--check`, `--log-dir`, and those keys. The
runner stays frozen. It takes no slot and leaves no such folder, but it loads its series and runs its
checks with the code of the gate, so those keys, the ceiling and the end of a check hold there too. A run
whose agent times out halts as at any timeout also when the system cannot start the kill command.

### Added

- **(consumer-affecting) A check can have a limit of its own, and gates of one machine take turns
  (CONV-B91).** One `[governance] timeout_seconds` bounded every check, so a slow suite raised the
  limit of the quick checks beside it; and gates that ran side by side slowed each other until a
  limit decided a verdict. `timeout_seconds` on a `[[checks]]` table, a whole number above 0, now
  replaces the file's for that check, in `run` and `gate` alike; each check entry of the envelope
  gains `timeout_seconds`, the limit that applied, and the hook's plan and the budget warning of
  `convoy validate` add up the limits of the checks. A file that already carried the key, ignored
  until now, has it applied, or refused when it is no such number. An earlier convoy ignores it.
  `convoy gate`, `convoy_gate` and `convoy hook` now run their checks inside a slot of the machine,
  by default one gate at a time for each user, in the order they came. **A gate that starts while
  another runs now waits**, the hook for part of what its timeout leaves and the other two without a
  limit. The wait of an MCP call counts towards what its client allows it. `[gate] slots` and
  `[gate] wait_seconds` in `~/.convoy/machine.toml` (in `CONVOY_HOME` when that is set), or
  `CONVOY_GATE_SLOTS` and `CONVOY_GATE_WAIT_SECONDS`, change both numbers; `slots = 0` lets gates
  run side by side as before. A wrong value in a variable is a usage refusal, and one in the file an
  advisory. The envelope gains `waited_s`, the seconds waited for a slot, 0 when one was free and
  `null` when the gate ran without one, and advisories of the new kind `slot`; `convoy gate` says on
  stderr when a wait begins and ends. The system frees a slot when its gate ends, however it ends; a
  waiting gate that was suspended is passed over until it goes on; one whose file in the queue was
  deleted makes it again and keeps its place; a gate that a check starts does
  not wait for the one around it, which it knows by the variable `CONVOY_GATE_RUN`, but one that a
  check of `convoy run` starts does, inside that check's limit; and when no slot can be managed the
  gate runs without one, with an advisory that gives the error, as when the file system fails on a
  file's name. A fault of the queue changes no verdict and no exit code. The hook takes
  the judge lock of the tree after the slot, and writes `waited_s` and `advisories` to its log line,
  whose `gate_ms` leaves the waits out and is 0 for a gate that never started. Its plan now counts
  the time to end each check that passes its limit, so a firing may have less time to wait than
  before, and `convoy validate` warns when a gate-only file leaves it under 60 s
  ([ADR-0016](docs/adr/0016-one-gate-at-a-time-on-a-machine.md)).
- **(consumer-affecting) `convoy verify` says which blocking checks a tree has passed, and an
  envelope names the tree it judged (CONV-B90).** Whether a commit had passed every check was worked
  out by hand from several envelopes, and none of them said whether the work was committed or the
  check still the same. The full envelope gains `tree` (the tree hash of `HEAD`), `path_in_tree`
  (the judged folder in it), `clean` (git reported no change before the first check and none after
  the last, with `HEAD` unmoved; `null` when it could not say or was told not to look at some file)
  and `left_out` (the checks the run did not select), `environment` gains `platform`, and each check
  entry, and so each line of `results.jsonl`, `definition`, a SHA-256 over the check's `run`,
  `independent`, `asset`, `pins` and environment names, before `${CONVOY_*}` expands. `head` is now
  that of the repository the workspace lies in, also with `GIT_DIR` set, and is `null` where only
  such variables name one; the checks still inherit them. `convoy verify [SERIES] --results DIR`
  reads the envelopes under a folder and answers for the tree of `--commit` and the folder of the
  workspace. A result counts when `clean` was true, the `definition` is still the same, the check
  blocked then and its command ran. The latest one on each platform decides, and a red on one is not
  hidden by a green on another; a red whose command did not run, as after a failed pin, does not
  count and hides none. A red of a check the file no longer asks about is listed in `unasked_reds`,
  with a reason that says so when its command did not run, and changes no answer. An envelope that
  contradicts itself does not count, and the `note` of a check it lists says when it is the newer
  one. What else a verdict depends on is not compared: a time limit, an environment value, what a
  check reads from the commit or a remote, the version of a tool. [02-formats](docs/design/02-formats.md)
  has the list. Exit codes: 0 `covered`, 1 `uncovered`, 3 `usage`, and the new 5, `accepted`, when
  every check that is not green is a red somebody signed for in the file `--accepted` names;
  `--pass-accepted` makes it 0. Envelopes of earlier versions name no tree and do not count. The
  answer is coverage and not authorship: whoever merges takes envelopes and a series file the
  implementer cannot write ([ADR-0015](docs/adr/0015-verify-answers-for-a-tree.md)).
- **(consumer-affecting) A check can pin the files it runs (CONV-B87).** A helper or a fixture of a
  held-out check could change while the check kept its name and its command, and the gate reported
  the verdict of the changed check without a word. `pins` on a `[[checks]]` table maps a path to the
  SHA-256 its bytes must have; `${CONVOY_*}` expands in a path as in `asset`, and a relative one
  resolves against the workspace. The gate hashes the files just before the check, after its
  isolation guard. When one is missing, unreadable or changed, the command does not run and that
  check is red, with a `detail` that begins with `pin failed` and names each file with both digests;
  the other checks run. The red blocks when the check does, so `blocked` can now mean that a file of
  the gate changed and not that the work is bad: each check entry, and so each line of
  `results.jsonl`, gains `pin_failed`, such a red does not count towards `independent_red`, and
  `repair_brief` lists it for the operator, apart from what the implementer repairs; the one thing
  it asks of the implementer is to put back a pinned file it changed itself. When no other blocking
  red is there, neither header of `convoy hook` asks for a fix; a line of `hook.log` has `pin_failed`
  for each check when one that its gate selected has pins. `convoy validate` reports a pin that fails
  on a file outside the workspace with the new kind `pins`: a problem when the check blocks, an
  advisory when it does not.
  `run` and `gate` apply pins alike, and a run does not look at them before its gate. The formats
  document says what each field means for a check that did not run, what a pin is worth, and that git
  may change a pinned file's line endings
  ([ADR-0014](docs/adr/0014-held-out-files-are-pinned-per-check.md)). A check that already had a key
  `pins`, ignored until now, has it applied, or refused when it is not such a table. An earlier convoy
  ignores the key.
- **(consumer-affecting) A series can set the environment of its checks, and the envelope shows
  the locale (CONV-B86).** A check inherited whatever shell started the gate, so a locale or a
  cache variable could change a verdict with no place in the series to fix it, and the envelope
  named `LANG` alone. A top-level `[env]` table and an `env` table on a check, string values, are
  now set over the host's environment in that order, the check's winning, by `run` and `gate`
  alike. The tables set and never remove. `${CONVOY_*}` expands in a value as in `run`, except
  that `;` is taken. Refused when the file loads, with no message quoting a value: a name that is
  not an ASCII identifier, a NUL, any other `${...}`, a `PATH` that names itself (the file
  replaces it whole; extend it in `run`), a value the system cannot encode or, on Linux, a
  variable over 131072 bytes, and two names of one table that differ only in case with two
  values (with one value both are kept, and Windows is given one). On Windows a file's name
  replaces the host's in any case, and the WSL `bash` advisory is judged by the host's `PATH`,
  or by the one the file sets for the check. Each check
  entry gains `env_names`, the sorted names the file set, the hook's log gains it when a check that
  ran has any, and `environment` gains `lc_all` and `lc_ctype`. `env` under `[series]` is told as
  unread, and `convoy validate` gives the gate loader's reason for a file with `[[checks]]` and
  neither `[branches]` nor `[[prs]]`. Values appear in no envelope field or record file; what a
  command prints is its own, so keep no secret in the file. A file that already carried an `env`
  table, ignored until now, has it applied, or refused when it is not as above. An earlier convoy
  ignores it.
- **(consumer-affecting) A check can hold from one phase on, and a gate can run chosen checks
  (CONV-B85).** A check that should hold from one PR onward had to list every later phase, a
  list that drifted as PRs were added. `phases_from = "<phase>"` on a `[[checks]]` table now
  stands for that phase and the phase of every `[[prs]]` table after the first one carrying it,
  in file order (a run executes `depends_on` order), joined with any `phases` the check lists.
  Both loaders resolve it into `phases` when the file loads; a value that names no phase, or
  stands in a file without `[[prs]]`, is refused. In a file with the key, both loaders refuse a
  broken graph of `[[prs]]` (an `id` given twice, a `depends_on` that names no PR, a cycle), and
  a file in which a PR that depends, directly or through others, on a PR the key of a blocking
  check reaches would go without that check: a run would integrate it after the check began to
  hold. The gate also knows every phase `[[prs]]` declares, so `--phase` with one that no check
  lists runs the unscoped checks, as a run does for that PR; for the same reason the gate then
  refuses a check that lists a tag no `[[prs]]` declares, as pre-flight does, with the ways out,
  and both loaders do for the check that carries the key. In such a file, phases of `[[prs]]`
  that differ only in case or in end spaces get a `spec` advisory. An earlier convoy does not
  read the key: it runs such a check after every PR, or only for the `phases` it also lists.
  `convoy gate --check <name>`, repeatable, and `checks` over `convoy_gate` run the named
  checks alone, in declaration order, under the same guards. A name no check has, and a name
  together with a phase tag, are usage refusals (exit 3). The full envelope and the brief one
  gain `partial`, always present and true exactly when the checks were selected by name; in
  plain text the CLI says so on stderr. `convoy validate` also advises, with kind `gate`, a PR
  whose tag `--phase` would refuse in a series that scopes a check; a run and its dry run do
  not.
- **(consumer-affecting) The gate says what it does not read (CONV-B84).** A key convoy does not
  know was dropped without a word, so a misspelt key did nothing and nothing
  said so. A top-level key or table, or a key of a `[[checks]]` table, that convoy does not read now
  gets an advisory of kind `spec`, with the nearest known name when one is close. The gate envelope
  lists them in `advisories`, before the `shell` ones, `convoy gate` prints them
  on stderr before the checks, and `convoy validate` prints them for a gate-only file and for a
  series. A file that is accepted otherwise loads and runs as before: no verdict or exit code
  changes, and what `validate` accepted it still accepts; a required table under a mistyped name
  and under no right one is still refused as missing, with no suggestion, while a `[[check]]`
  beside `[[checks]]` is not run and gets the advisory. The brief envelope, a refusal's usage
  envelope,
  the hook and a run's report do not carry them. Keys inside `[series]`, `[branches]`, `[paths]`,
  `[governance]`, `[review]` and `[[prs]]`, other than `env` under `[series]`, get no advisory.
- **(consumer-affecting) Each gate leaves a folder with its record (CONV-B83).** The envelope keeps
  about 2,000 characters of a check's output, so a failure that printed early could not be read from
  it, and a gate that was stopped, or whose MCP call was dropped, left nothing. Every `convoy gate`
  and `convoy_gate` run that starts its checks now writes a folder outside the workspace: the whole
  output of each check under `checks/`, `results.jsonl` with one line per finished check
  (`schema_version`, now 1, then the envelope's entry), written before the next one starts, and
  `envelope.json`, the full envelope. By default it is a new `convoy-gate-…` folder in the system's
  temporary folder, or in the folder `CONVOY_GATE_LOG_ROOT` names in the environment convoy is
  started with; `--log-dir <dir>` (`log_dir` over MCP) names the folder itself. `~` at the start of
  either is the home folder. The CLI prints the path on stderr before the first check; the MCP
  server prints nothing and returns it in the full envelope. A named folder that is not empty,
  that is the workspace or lies
  inside it, or that cannot be made is a usage refusal (exit 3, `error_kind: spec`) before any check
  runs; the default one, `CONVOY_GATE_LOG_ROOT` included, never refuses a gate. The envelope gains
  `log_dir`, and each check entry `output_path` and `output_truncated`; the usage envelope gains
  `log_dir`; an advisory of the new kind `record` says why a gate has no folder or which of its
  files a failed write left out, with no effect on a verdict or an exit code. The brief envelope,
  `detail`, `output_tail`, `repair_brief`, run telemetry and the hook are unchanged, and the hook
  leaves no folder. Convoy never deletes one: many systems clean their temporary folder, Windows
  does not by itself, and whoever sets the variable cleans that folder
  ([ADR-0013](docs/adr/0013-a-gate-run-leaves-a-folder.md)).

### Changed

- **(consumer-affecting) Each phase asked for must be covered by a blocking check (CONV-B95).**
  `--phase a --phase b`, `phases=['a', 'b']` and `[convoy-phase: a, b]` ran the union of their
  checks and judged it as one, so a phase no blocking check covers, scoped to it or unscoped,
  passed unseen beside one that was covered. The gate is now refused, naming every such phase,
  whether it has no check or only advising ones, as each is refused when asked alone. A tag the
  gate does not know is still refused first, and that refusal names only the unknown tags; it now
  quotes the declared ones, so that a space at the end of one shows. `convoy gate` and
  `convoy verify` exit 3, and `convoy_gate` answers `usage`. Under the hook the marker's refusal
  is exit 2 at the first stop, and on the retry the agent ends without a judgement, with `usage`
  in `hook.log`. A request an earlier convoy answered green can now be refused.
- **(consumer-affecting) A `timeout_seconds` above 2592000, 30 days, is refused at load (CONV-B97).**
  It holds for `[governance]` and for a check. A larger number loaded; one too large for a wait then
  ended the gate in a traceback when the command had started already, and left the command running.
  `convoy run` reads the same table, so a series with such a value does not start, one that a longer
  wait would have taken included, and `convoy status`, `clean` and `unlock` and `convoy_status` refuse
  the file of an earlier run too. Write 2592000 or less in its place. A whole number with more digits
  than Python reads, 4300 by default, is refused at load as well, in any key, where `convoy gate`,
  `validate` and `run` ended in a traceback.
- **The `convoy_gate` description and the skill say how to run a long gate (CONV-B83).** One whose
  checks can sum past 30 minutes runs as `convoy gate --log-dir <dir>` in a background shell,
  because an MCP client may drop a call that long. A call that may be dropped, or is `brief`,
  passes `log_dir`, because otherwise only the full answer names the folder.

### Fixed

- **(consumer-affecting) An independent check's `asset` inside the judged tree is refused by any name
  of that folder (CONV-B101).** The guard compared the text of the two paths, so on Windows an asset
  written in the `\\?\` form, `\\?\C:\work\held.py` for a file of the workspace `C:\work`, passed as
  out of the tree and its check ran. It now asks of the folders, as the run's record and `pins` do. A
  file whose `asset` was written so is refused by `convoy gate`, `convoy_gate`, `convoy validate` and
  the pre-flight of `convoy run`.
- **With no home folder known, convoy says to set `CONVOY_HOME` (CONV-B96).** Without that variable,
  and where Python cannot tell the user's home folder, `convoy gate`, `convoy verify`, `convoy
  validate` of a project's gate file, `gate --trust` and `gate --init --independent` ended in a
  traceback with exit 1, which reads as a blocking red. They exit 3 with a message, and
  `convoy_gate` answers `usage`. The hook exits 2 at the first stop, as for any gate that could not
  run, also in a project this machine does not trust, and lets the agent stop on the retry. With
  `CONVOY_ORACLES` set `convoy gate` runs, without a slot of the machine.
- **`convoy validate` of a gate-only `.convoy/gate.toml` in a linked worktree looks in the folder of
  held-out files that the gate uses.** It looked in one named after the worktree, and reported as
  missing an oracle or a pinned file that a gate which finds that file by itself has. A worktree with
  a spec of its own still has a folder of its own. The list of trusted projects decides that, so
  `validate` of such a file exits 3, as the gate does, when the list cannot be opened or is not UTF-8.
- **(consumer-affecting) A kill command that cannot start no longer ends the gate.** On Windows
  convoy ends a check that timed out through a command of the system, which one short of memory may
  refuse to start. The gate then ended as a usage refusal, with no result of any check. The check is
  now red and timed out as always, its first process is ended directly, and the next check runs. What
  that process had started may live on, and the `detail` says so when it holds the check's output. A
  check of `convoy run` is red in the same way, and the run goes on as after any red, to the repair
  when the check blocks and attempts are left, where it stopped with a usage error.
- **(consumer-affecting) A kill command that cannot start no longer ends `convoy run` (CONV-B98).** A
  run whose agent timed out then ended with a usage error, exit 3, recorded no cost, and left the
  agent alive. It now halts as at any timeout of an agent, with the exit code of an infrastructure
  failure: the agent's first process is ended directly, and what it had streamed, its cost included
  when it had reported one, reaches the ledger. What that process had started may live on, and the
  diagnosis says so when it holds the agent's output.
- **Phases that look alike are told apart in a refusal.** A letter of another alphabet can look like
  a Latin one, and the refusal of a phase nobody declares showed the same word as asked for and as
  declared. In that refusal a phase that is not plain ASCII is now followed by its escaped form.
- **`--phase` and `--check` say what they do in `convoy gate --help`, and `--phase` in `convoy verify
  --help` (CONV-B95).** The text was written and never shown, for `--phase` since it exists; the
  options themselves worked.
- **An agent spawn that times out always ends (CONV-B89).** After killing a timed-out agent, a run
  waited for the agent's output to end, with no limit. A process the kill did not reach keeps that
  output open, so the run stood still for as long as that process lived. The spawn now waits the way
  a check does since CONV-B82: at most 10 s for the kill command and then 5 s for the output to end.
  What streamed by then is kept, so the turns and the tokens of the last message reach the ledger.
  The full token count and the cost do only when the agent had already reported them, in its last
  event: one that hung before that is recorded with a cost of 0, as before. The result is still
  `infrastructure`, which halts the run, and its `diagnosis` still begins
  `no result within the <limit>s timeout`. It goes on to say when the agent or a process it started
  survived it and may still write in the workspace. Only a process that holds the agent's output,
  or the agent itself, is noticed; otherwise the `diagnosis` reads as before, which does not show
  that nothing is left. Convoy does not look for the survivor or try again to end it, and the run,
  which now ends, frees its lock on the workspace: look for a leftover process before the next run
  there. Of convoy's own output only the seat probe's problem quotes a `diagnosis`: a run's report
  and ledger show the halt as before. An agent that ends by itself gives the result
  it gave before, and no field, exit code or series key is added. The runner stays frozen; this wait
  is excepted ([ADR-0011](docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md)).
- **The refusal of an untrusted spec no longer says how to skip it (CONV-B84).** When `convoy_gate`
  refused a discovered spec this machine does not trust, the message ended by telling the caller to
  pass `series_file` explicitly, and the caller reading it is a model. The refusal and what it tells
  the operator to do are unchanged; that sentence is gone. An explicit `series_file` still runs, as
  the caller's own act. The skill listed `series_file` as required, which made a model pass it
  every time and never meet the question; it is listed as optional.
- **`convoy validate` answers when nobody reads its stderr (CONV-B84).** With a stderr whose
  reader had gone, whatever `validate` itself had to print there decided how it ended: an advisory or a
  warning on the way to `ok` left stdout empty and the exit code 120, and a refusal ended with
  another code than 3. Each line is now said or dropped, and the answer and the exit code
  stand.
- **The skill writes its amounts as `0.04 USD` (CONV-B84).** A host may read a dollar sign before a
  digit in skill text as an argument placeholder, which garbles the amount.
- **A gate's answer survives a workspace that was remade and a stderr nobody reads (CONV-B83).** A
  check that removes and makes again the directory `convoy gate -w .` was started in ended `--json`
  with a traceback; the workspace is now made absolute before anything runs. When the reader of
  stderr had left, or its disk was full, `convoy gate` ended with exit 1 or 120, and with a spec it
  discovered it ended before the checks. What `convoy gate` itself prints there now changes
  nothing: the exit code is that of the verdict, or 3 for a refusal. An error of the command-line
  parser (an unknown option, `--series`) is not covered.
- **A check that times out always ends (CONV-B82).** After killing a timed-out check, the gate
  waited for the check's output to end, with no limit. A process the kill did not reach keeps that
  output open, so the gate stood still for as long as that process lived. It now waits at most 10 s
  for the kill command and then 5 s for the output to end, and goes on to the next check. What the
  check had printed by then is kept, on Windows too, where it used to be out of reach until the
  output closed. The check's `detail` still begins `timed out after <limit>s`, and says when a
  process it started survived it. Convoy does not look for that process and does not end it.
  Only a process that holds the check's output, or the check's own, is noticed; otherwise the
  `detail` reads as before, which does not show that nothing is left. No envelope field, exit code
  or series key is added. The limit on the kill command also holds for a run's spawns.

## [0.20.0] - 2026-12-22

**Minor**, by the test in `docs/design/02-formats.md`: the entry below carries
**(consumer-affecting)**, since it adds an input to the discovery order and to trust anchoring. No
envelope field, exit code, telemetry value or `series.toml` key changes.

The session project, which the gate reads to find a project spec and to anchor a linked worktree's
trust, can now be named by any host or CI job through `CONVOY_PROJECT_DIR`. With it unset, the gate
behaves as it did in 0.19.1.

### Added

- **(consumer-affecting) The session project is a host-neutral input, `CONVOY_PROJECT_DIR`
  (CONV-B81).** The gate finds the project spec, and the tree a linked worktree takes its trust
  from, partly through the session project, and only `CLAUDE_PROJECT_DIR` could name it, so a host
  that is not Claude Code, or a CI job, had none: a workspace outside the project found no spec, and
  a worktree or a nested spec under a trusted project was refused as untrusted by `convoy_gate` and
  not judged by the hook. `convoy gate`, `convoy_gate`, `convoy hook` and the plugin's guard now
  read `CONVOY_PROJECT_DIR` first, then `CLAUDE_PROJECT_DIR`, then go without. The value is the
  absolute path of one existing folder; a relative value, or one that names no folder, is a usage
  refusal naming the variable (`error_kind: spec` and exit 3, exit 2 from the hook) wherever the
  project spec is discovered. It grants no trust: `convoy_gate` and the hook run the spec it leads
  to only when the machine trusts it, while `convoy gate` runs the spec it discovers as the
  operator's own act, with a note on stderr when the hook would not. When no spec is found, the
  message names the variable that was taken. With `CONVOY_PROJECT_DIR` unset nothing changes:
  envelopes, exit codes, messages and hook decisions are what they were, and no envelope field, exit
  code or `error_kind` value is added. The serving design says what a host that runs no Claude Code
  hooks gets ([ADR-0012](docs/adr/0012-the-session-project-is-a-host-neutral-input.md)).

## [0.19.1] - 2026-12-22

**Patch**, by the test in `docs/design/02-formats.md`: no entry below carries
**(consumer-affecting)**; the lock moves to the December Dependabot versions, with no change to engine
behaviour, to any envelope or to the install requirement.

The December Dependabot round in one change. typer 0.29 adds pydantic to typer's own dependencies,
and pydantic was already in convoy's runtime closure through mcp, so the closure keeps the same
packages.

### Changed

- **The lock takes typer 0.29.3** (from 0.27.3) **and filelock 4.3.0** (from 4.2.4), the two runtime
  packages in the round. `pyproject.toml` keeps its floors.
- **Development tools: ty 0.0.94 to 0.0.112, hypothesis 6.170.13 to 6.170.23, ruff 0.17.3 to 0.17.6
  and pytest 9.1.1 to 9.2.0.** The gates pass unchanged.

## [0.19.0] - 2026-12-07

**Minor**, by the test in `docs/design/02-formats.md`: the gate envelope entries below carry
**(consumer-affecting)**, since the `convoy_gate` envelope and `convoy gate --json` gain fields a
consumer may key on. The round corrects two false statements in shipped text (the red-detail sentences
in the gate runner, the skill's Setup section), records the check shell and Windows shell advisories,
and turns the gate envelope into a run record.

### Added

- **(consumer-affecting) The gate envelope is a run record (T102a).** A green check carried an
  empty `detail`, and nothing said how long a check took, what it ran, or when and on which
  commit the gate ran; eight reports re-ran pipelines by hand with the output redirected to
  recover it. Each `checks` entry of the `convoy_gate` envelope (and `convoy gate --json`) gains
  `duration_s` (wall time in seconds, `null` for a check that never ran), `command` (the check's
  `run`) and `output_tail` (the labelled tails of both streams under the same 2,000-character
  budget as a red's `detail`, kept on a pass as on a red), and the envelope gains `started_at`
  and `finished_at` (ISO 8601, UTC) and `head`, the workspace's `HEAD` commit at gate time
  (`null` outside a git work tree or without `git`), which is the commit the work stands on and
  no claim that the tree was clean. `detail` and `repair_brief` are unchanged, the brief envelope
  keeps its four fields, and `CheckResult` gains only defaulted fields, so run telemetry is
  unchanged. The skill, the serving design, the README and the tool docstring name the fields.
- **(consumer-affecting) The gate envelope records the check shell and advises on Windows shell
  traps (T95a).** Checks run through `shell=True`, which is `cmd.exe` on Windows and `/bin/sh`
  elsewhere, and on Windows `sh` and `env` are found only when Git's `usr/bin` is on PATH while
  `bash` often resolves to the WSL launcher under `System32`; five reports lost gate runs to
  it. The `convoy_gate` envelope (and `convoy gate --json`) gains `environment`,
  `{shell, bash, lang}`, and its `advisories`, always empty until now, carry `shell` advisories
  from the new `core.gate.shell_advisories`: one when `bash` is the WSL launcher (the
  `System32` one or the `WindowsApps` alias) and one per check whose command opens with `sh `,
  `bash ` or `env `, none off Windows. The brief envelope is unchanged. `Advisory` moves to the
  leaf module `core/advisory.py` and `core.preflight` re-exports it, so existing imports keep
  working. The skill and the serving design name the new field and the advisory kind and say
  which shell runs a check on each platform. The `convoy_run` tool docstring now says
  "per-role budget" where it said "per-phase budget" (T84b's remainder, wording only).

### Fixed

- **The skill's Setup section names both CLI forms (T118a).** The skill tells its reader to run
  `convoy validate` and `convoy gate`, but a plugin install puts no `convoy` on PATH and Setup named only
  the MCP server's launch form, so three sessions found `uvx --from <plugin cache> convoy` by trying.
  Item 1 now gives `uv tool install git+https://github.com/grimaldost/convoy` and
  `uvx --from ${CLAUDE_PLUGIN_ROOT} convoy ...` beside the server form.

## [0.18.2] - 2026-11-17

**Patch**, by the test in `docs/design/02-formats.md`: no entry below carries
**(consumer-affecting)**; the entries are dependency, tooling and test changes with no change to engine
behaviour.

The lock takes opentelemetry-api 1.45.2, the fix for Dependabot alert #51, together with the
other lock bumps of the 2026-11-01 round and the development-tool bumps. CI, the commit hooks and the tag-watch move to railform 0.4.0. The unit suite
pins `CLAUDE_CONFIG_DIR`, so the seat-probe tests no longer read the developer's credential.

### Security

- **The lock takes opentelemetry-api 1.45.2**, which fixes the medium-severity advisory behind Dependabot
  alert #51. The development lock also takes hypothesis 6.170.13, ruff 0.17.3 and ty 0.0.94; ty 0.0.94
  deprecates `Iterator[T]` as the return type of a `@contextmanager` function, so `isolated_config`,
  `workspace_lock` and `judge_lock` are annotated `Generator[T]`. No behaviour changes.

- **The 2026-11-01 lock round (#144), recorded here:** filelock 3.32.4 to 4.2.4 and virtualenv 21.7.13
  to 21.14.13 move past the open Dependabot alerts, and typer 0.27.2 to 0.27.3 is the one runtime package
  in the round that the lock records. In development, ruff 0.16.9 to 0.17.1, pre-commit 4.6.2 to 4.7.0,
  hypothesis 6.168.3 to 6.170.1, packaging 26.2 to 26.3 and python-discovery 1.6.0 to 1.9.0; ruff and
  hypothesis then moved again, to the versions in the entry above. No behaviour changes.

### Changed

- **CI, the commit hooks and the tag-watch move to railform 0.4.0.** `railform adopt` at `3e6f27f` rewrites
  the pin (from `300d175`) in `.github/workflows/ci.yml`, `.github/workflows/railform-tag-watch.yml` and
  `.pre-commit-config.yaml`, the two `.githooks/` wrappers, and the `runs-on` line of the caller-level
  `gate` job. `pr-text` gains two findings, `unclosed-fence` and `carriage-return`, that fail a pull
  request body with an unclosed fence or a lone carriage return. From this pin `railform private-refs`,
  in the hook and in CI, judges home-directory paths only: no project gate checks names, and that check
  takes an environment's egress hook, which railform does not ship. No engine behaviour changes.

- **The unit suite pins `CLAUDE_CONFIG_DIR` to an empty per-test directory**, so the seat-probe tests no
  longer read the developer's real credential and no longer fail on a machine whose on-disk credential is
  expired. Tests only; no behaviour changes.

## [0.18.1] - 2026-10-27

**Patch**, by the test in `docs/design/02-formats.md`: neither entry below carries
**(consumer-affecting)**; one is a wording change in the manual and manifests, the other a test
behaviour outside a git repository.

The manual, the plugin manifests and the design overview now call the budget and tool tables
"per role", as the governance keys are, and the doc-claims tests that read `railform frame` skip
instead of failing in a snapshot without `.git`.

### Changed

- The seven tests of `tests/test_doc_claims.py` that read `railform frame` skip, with the reason
  `not inside a git repository`, in a snapshot without `.git` (a `lab run` copy) instead of failing;
  CONTRIBUTING says so and names the throwaway `git init` that runs them.
- **The manual, the plugin manifests and the design overview call the budget and tool tables "per role".**
  `[governance.budgets]` and `[governance.tools]` are keyed by the role (implementation, review, fix),
  not by `[[prs]].phase`, yet `skills/convoy/SKILL.md`, `.claude-plugin/plugin.json`,
  `.claude-plugin/marketplace.json` and `docs/design/00-overview.md` still said "per-phase".
  `tests/test_doc_claims.py` now guards those four files with the three it already guarded.
  Wording only; no behaviour changes.

## [0.18.0] - 2026-10-27

**Minor**, by the test in `docs/design/02-formats.md`: two entries below carry
**(consumer-affecting)** — the gate spec discovery order and the `hook.log` fields of a
worktree-isolated subagent's verdict, and the hook's report of a worktree-isolated dispatch that
has no judge record.

A subagent dispatched with worktree isolation is now judged in its own worktree instead of the
main checkout, and the orchestrator's messenger says so when such a dispatch was not judged at
all instead of running the gate in its own tree. Alongside them, `convoy validate` scopes its
gate-budget warning, the skill names the per-check timeout key, and the Workflow gate recipe and
the `--trust` notes describe the new behaviour.

### Changed

- **`convoy validate` scopes its gate-budget warning, and the skill names the per-check timeout.**
  The warning put the hook-timeout consequence (Claude Code kills a hook that outlasts it, or a
  waiting firing gives up) in front of every gate-only file, though a file given only to
  `convoy_gate` or `convoy gate <file>` never runs under the hook. It now says "if this file is
  the project's hook spec" before that consequence and that such a file does not run under the
  hook timeout. The `convoy_gate` section of `skills/convoy/SKILL.md` names `[governance]
  timeout_seconds` as the per-check timeout a gate-only file sets, so an operator who reads
  `timed out after` in a result knows which key to raise. A check's own `detail` is unchanged: it
  is copied into the repair brief the judged agent reads, and no hint to raise the timeout belongs
  there.
- **`convoy gate --trust` run inside a linked worktree: what it pins.** Inside a linked worktree
  that carries its own `.convoy/gate.toml`, `--trust` pins that worktree's root and spec, and a
  firing in it takes `.convoy/judge.lock` beside the worktree's own hook log (`judge_lock_path`
  in `hook.py`) unless the worktree is judged by the project's spec, when it takes
  `.convoy/judge.lock.` followed by 16 hex digits (`visiting_lock_path`). Inside a linked worktree
  without one, `--trust` pins the main checkout's root and its spec as it stands on disk,
  uncommitted edits included, from a tree the operator did not name. Both cases are now tested;
  the recipe's rule "Never run `--trust` inside an agent's worktree" states its reason for each.
  No behaviour changes.
- **The Workflow gate recipe describes the worktree fix below.** In
  [`docs/recipes/workflow-gate.md`](docs/recipes/workflow-gate.md) the "Read this first" warning
  and the known limit that a worktree-isolated agent is judged against the main checkout are
  gone; a new section, "Worktree-isolated agents", says by which spec an isolated agent is judged
  in its worktree, to pin the spec from the project, and the three cases in which the agent's work
  is not judged, with the trace each leaves. The outcome table gains `untrusted`. The example
  script reads `tree_mismatch` and reports `green in another tree` for a pass judged in the
  project checkout while the agent worked in another tree. The `--init`/`--trust` help-text note,
  fixed in 0.17.2, is dropped, and the version the recipe was checked against is restated.
  Documentation only.

### Fixed

- **A worktree-isolated dispatch with no judge record is reported unjudged, not gated in the
  orchestrator's checkout.** **(consumer-affecting)** — the hook's behaviour changes for that
  case. With no judge record for the agent, the `PostToolUse` messenger ran the gate in the tree
  it found, which for an agent dispatched with `isolation: "worktree"` is the orchestrator's
  checkout, so a red that existed only in the agent's worktree read as a silent green. When the
  payload's `tool_input.isolation` is `"worktree"` and no judge record is found, the messenger now
  runs no gate: it exits 0 with a stderr line, `convoy gate: subagent <id> was not judged — it was
  worktree-isolated ...`, and appends a `skipped` line to `hook.log` with a reason naming the
  case (an existing outcome value, so no consumer meets a new one). A dispatch without worktree
  isolation and with no judge record behaves as before, because that path is also the fallback
  when the judge could not run at the agent's stop. Isolation declared in an agent's definition
  and Workflow agents are not covered; the recipe lists them. That a `PostToolUse` payload carries
  the `Agent` call's `isolation` key is inferred from a recorded call, not captured live.
  The recipe's table of unjudged cases, the serving design, the skill and the CONV-B75 status say
  the same.

- **A worktree-isolated subagent is judged in its own worktree, not the main checkout.**
  **(consumer-affecting)** — the gate spec discovery order changes, and `hook.log` lines
  gain fields. `find_gate_spec` tried `$CLAUDE_PROJECT_DIR/.convoy/gate.toml` before the walk
  up from the starting directory, so a subagent working in `<project>/.claude/worktrees/<id>`
  was judged against the main checkout's files: a red that existed only in the worktree
  passed. Discovery now walks up from the event's `cwd` (the workspace, for `convoy gate` and
  `convoy_gate`) and uses the nearest `.convoy/gate.toml`; `$CLAUDE_PROJECT_DIR` is the
  fallback when the walk finds none, and a linked worktree's main checkout after it. A directory
  that has its own spec under a `$CLAUDE_PROJECT_DIR` that also has one now runs its own.

  A linked git worktree that is not itself on the trust list runs on its anchor's entry: the
  session project (`$CLAUDE_PROJECT_DIR`) when the worktree lies in it or belongs to the same
  repository and the project is trusted, otherwise git's main checkout. It does so only while
  the anchor's own spec is the one its entry pins and the worktree's spec matches it with
  CRLF and CR line endings read as LF. A worktree spec that differs is refused loudly once
  (`spec_changed`, a message to the operator that never tells the subagent to run
  `--trust`); on the judge's retry the subagent stops unjudged and the refusal is logged,
  and the messenger reports it to the orchestrator. When the nearest spec cannot be vouched
  for (an unpinned entry, a root trusted only through `CONVOY_TRUSTED_ROOTS`, no anchor), the
  spec the old discovery order found is judged instead if it is trusted, and the verdict
  says so, so no tree that was gated goes ungated. A trusted spec from another checkout of the
  same repository — that fallback's, or the main checkout's when the worktree has no spec of
  its own because it is untracked — runs in the agent's worktree, not in its own tree, with a
  judge lock of its own beside the anchor's log, so the checks see the agent's edits; this is
  what `convoy_gate` and `convoy gate` given the worktree already did. A worktree spec nothing
  trusted vouches for, under a trusted anchor with no spec of its own, is not run: the firing
  says so on stderr (exit 0) and leaves an `untrusted` line in the anchor's `hook.log`. A
  worktree's verdict is logged in its
  anchor's `.convoy/hook.log`, where the orchestrator's messenger finds and reuses it. The
  default oracles dir keys on one decision, `gate_service.anchor_of`, which the scaffold, the
  hook, `convoy gate` and `convoy_gate` all call: a tree with its own trust entry, or a spec of
  its own, keys on itself, and a worktree checking out its anchor's spec keys where the anchor
  does. `convoy_gate` goes through the hook's own decision and fallback, and no message tells
  anyone to run `convoy gate --trust` inside an agent's worktree: the advice names the checkout
  it is made from. `convoy gate`'s note on whether the hook is armed follows the hook's own
  decision, fallback included. The plugin's guard mirrors discovery and these trust sources.

  A blocked verdict, to the subagent or to the orchestrator, carries
  `convoy gate: judged <tree> against <spec>`. A green verdict in another working tree than
  the agent's (a separate repository nested in the project, which no spec of the project runs
  in) writes that line to stderr with exit 0, which Claude Code does not put in the model's
  context. New `hook.log` fields: `anchor`, `agent_tree`, `tree_mismatch`, and
  `fallback_from` when the fallback judged another tree; a reused verdict carries
  `judged_workspace`, `judged_spec` and `judged_tree_mismatch`.

  What is not judged: when the anchor's own spec changed since it was trusted, or the worktree's
  spec differs from it, the agent's work is refused once, then let through on the retry and
  reported by the messenger.

## [0.17.2] - 2026-10-24

**Patch**, by the test in `docs/design/02-formats.md`: no entry below carries
**(consumer-affecting)**.

CI, the commit hooks and the changelog gate move to railform, and the Workflow gate recipe, a
per-role wording fix and a `--trust` help-text fix land. No engine behaviour changes.

### Added

- **A recipe for judging Claude Code Workflow agents with `convoy gate`.**
  [`docs/recipes/workflow-gate.md`](docs/recipes/workflow-gate.md) gives a minimal
  `.convoy/gate.toml`, the `convoy gate --trust` step that arms it, the `[convoy-phase: <tag>]`
  marker for `agent()` prompts, an example Workflow script, the `.convoy/hook.log` lines for a
  pass, a red and a residual red, and the three known limits from the 2026-10-08 probe. It says
  plainly that until CONV-B75 lands a worktree-isolated agent is judged against the main
  checkout. Documentation only; no behaviour changes.

### Changed

- **CI, the commit hooks and the changelog gate run through railform, pinned to one commit.**
  `.github/workflows/ci.yml` now calls railform's reusable workflow (the lock check, the sync,
  the format check, the lint over `src tests`, `ty`, pytest and the repository's checks, on
  Ubuntu and Windows) and keeps the required `gate` status as the caller-level job `railform
  adopt` writes. The pipeline runs the format check before the lint; the zizmor job and the
  `changelog` workflow are replaced by railform's `audit` and `changelog` jobs, and
  `scripts/changelog_gate.py` with its tests is deleted. The git hooks move from
  `scripts/git-hooks/` to `.githooks/` (the old directory keeps stubs that fail with the
  re-arm command); re-arm a clone with `railform arm` or `git config core.hooksPath .githooks`.
  The frame is `railform.toml`; `tests/test_doc_claims.py` reads the gate commands from
  `railform frame --json` instead of `ci.yml`, and `tests/test_changelog_headings.py` keeps the
  `[Unreleased]` section-heading vocabulary that railform's gate does not read. No engine
  behaviour changes.

### Fixed

- **The README, the formats table and the authoring guide call the budget and tool tables per
  role, not per phase.** They are keyed by the governance role (implementation / review / fix);
  "phase" is the `[[prs]].phase` tag. A test pins the wording in those three files.
  Documentation only; no behaviour changes.
- **The `convoy gate --trust` help no longer says `--init` trusts the project it scaffolds.** It
  does not: `--init` writes `.convoy/gate.toml` and names `--trust` as the arming step. Help text
  only; no behaviour changes.

## [0.17.1] - 2026-10-08

**Patch**, by the test in `docs/design/02-formats.md`: no entry below carries
**(consumer-affecting)**.

The floor lineup moves to the 5.5 models, and ADR-0011 freezes the runner and keeps the gate
as the product.

### Changed

- **The floor's `weak` and `mid` tiers resolve to the 5.5 models.** `DEFAULT_TIER_MODELS` now maps
  `weak` to `claude-haiku-5-5` and `mid` to `claude-sonnet-5-5`, with `LINEUP_RECONCILED` and its
  `lineup synced` stamp at 2026-10-08; `strong` and `frontier` are unchanged. The two previous
  ids, `claude-haiku-4-5` and `claude-sonnet-5`, are listed as legacy by the platform model page.
  The `convoy init` starter model is `claude-haiku-5-5`, and the example series in
  `docs/design/02-formats.md` follows. A series that reaches the floor for `weak` or `mid` now runs
  a different model; an explicit `model` or a series `[governance.tier_models]` is unaffected.
- **The runner is frozen; the gate is the product.** [ADR-0011](docs/adr/0011-the-runner-is-frozen-the-gate-is-the-product.md),
  accepted on 2026-10-08, freezes `convoy run` and `convoy_run`, the headless driver, the
  spawn adapter, the seat probe, detached runs and the run telemetry: they take only security
  fixes, fixes for defects that corrupt data or a workspace, the replacement of a floor model
  id the platform lists as legacy or retires, and backlog rows that retire parts of the
  runner. `convoy gate`, `convoy hook`, the gate spec and the trust list keep being
  developed. The runner is retired only after an end-to-end run in which the gate's judge
  fires for agents the Workflow tool starts; the ADR removes nothing, and the frozen runner
  stays installed, documented and tested except for the parts an excepted retire row
  removes. The freeze is stated in text, not enforced by a check. `AGENTS.md`, `README.md`
  and `skills/convoy/SKILL.md` say which half is developed, and the backlog rows that wait
  on the freeze or are excepted from it say so.

## [0.17.0] - 2026-10-08

**Minor**, by the test in `docs/design/02-formats.md`: one entry below carries
**(consumer-affecting)** — a new telemetry field, a new envelope field and a new advisory kind
for the remote refs and PRs a spawn created.

A run now reports what a spawned agent pushed or opened outside the workspace, the plugin hook
stops paying for a full `convoy` start on a firing that has no gate to run, the skill no longer
names a model id, and a dated note records how the hook behaves under the Workflow tool.

### Added

- **The run result records the remote refs and PRs a spawn created.**
  **(consumer-affecting)** — a new telemetry field, a new envelope field and a new advisory
  kind. A run integrates locally and never pushes, so a branch pushed or a PR opened by a
  spawned agent is outside what the run governs and what its gate judged; in one recorded run
  an implementer opened a branch and a PR in a repository the workspace depends on, and the
  orchestrator learned of it from a commit body. The driver now scans every spawn's own
  stream — implementation and fix — for the shell commands it issued that write to a remote:
  `git ... push` (`git_push`), `gh pr create` (`gh_pr_create`), and a writing `gh` verb
  against a repository named with `-R` / `--repo` (`gh_repo_write`; reads such as
  `gh pr view -R x` are not recorded). Each `spawn_complete` line carries them as
  `external_writes`, a list of `{kind, command, target, failed}`, `[]` when there were none.
  The result envelope that `convoy run --json`, `convoy status` and `convoy_status` share
  gains a top-level `external_writes` list, each finding with its `pr_id`, `role` and
  `attempt`, and one advisory per finding in `advisories`, of kind `external_write`; the
  envelope's `advisories` now holds the pre-flight advisories and then these. The run prints
  one line per finding on stderr when the spawn finishes, and `convoy status` shows a count.
  Report, not enforce: no outcome, exit code or integration changes. The scan sees the
  commands the agent typed that match these patterns, skipping comments, heredoc bodies and
  PowerShell here-strings; it does not see a push made by a script the agent ran.

- **A dated note on the hook under the Workflow tool.**
  [`docs/notes/2026-10-08-subagentstop-under-workflow.md`](docs/notes/2026-10-08-subagentstop-under-workflow.md)
  records a probe: `SubagentStop` fires for agents the Workflow tool starts, with and without
  worktree isolation, and the judge ran the project gate in the session project root even for
  the worktree-isolated agent. Docs only.

### Changed

- **A hook firing with no gate to run no longer starts `convoy`.** The plugin registers its
  hook on every `SubagentStop` and every `Agent`/`Task` `PostToolUse`, so every session that
  installs it paid for uv's environment check, an interpreter and the whole CLI import on
  each subagent stop, although the hook does nothing until a project has a
  `.convoy/gate.toml` this machine trusts. Both handlers in `hooks/hooks.json` now run a
  standard-library guard first (`uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen
  --no-sync -- python -I "${CLAUDE_PLUGIN_ROOT}/src/convoy/interface/hook_guard.py"`, still
  in shell form, timeout unchanged). It exits 0 silently when no spec is found or the spec's
  project is neither in `CONVOY_TRUSTED_ROOTS` nor on the trust list, and otherwise runs
  `uv run --project <plugin root> convoy hook` with the same stdin and returns its exit
  code; an explicit `CONVOY_GATE_SPEC`, a payload that is not a JSON object, and a trust file
  it cannot read are all handed to `convoy hook`. `convoy hook` itself is unchanged. A
  synthetic `SubagentStop` in a directory with no gate, over five back-to-back pairs on one
  Windows 11 machine (10 runs each after one warm-up), had a median of 173-233 ms with this
  change and 501-687 ms with v0.16.1 (197 ms and 587 ms across the five). Reproduce with `uv run python scripts/hook_latency.py` on this
  tree, and with `git worktree add <tmp> v0.16.1` followed by `uv run python
  scripts/hook_latency.py --plugin-root <tmp>` for the earlier release. An armed firing now
  starts uv twice, once for the guard and once for `convoy hook`; a SIGTERM or SIGINT the
  guard receives while `convoy hook` runs is passed on to it, so a hook ended at its timeout
  does not leave `convoy hook` running behind it.

- **The skill names no model id; it points at the resolution chain.** `skills/convoy/SKILL.md`
  no longer writes `claude-haiku-4-5` in the resolution-order bullet, the example series or the
  cost figure, which went stale when that model became a legacy one. The bullet now says where
  a resolved model is reported (`convoy validate` or `dry_run`, the `lineup` advisory, and each
  PR's `effective_model`) and points at ADR-0010; the example series and the README's use
  `tier = "weak"`; the cost figure is stated for the `weak` tier as measured at v0.1.0. A test in
  `tests/test_doc_claims.py` fails if the skill names a model id again. The skill's advisory
  paragraph also now lists the `lineup` kind and all four advisory producers.

## [0.16.1] - 2026-10-07

**Patch**, by the test in `docs/design/02-formats.md`: no entry below carries
**(consumer-affecting)**.

The CLI help prints the TOML section names again (`[[checks]]`, `[series]` and the rest were
read as Rich markup and dropped), and three docs now match the code: the `convoy_status`
signature, the ADR index, and the hook's exit code for a payload that is not a hook event.

### Fixed

- **`convoy --help`, `convoy gate --help` and `convoy validate --help` keep the TOML section names.**
  typer renders help through Rich markup, which read `[checks]`, `[series]`, `[branches]`, `[paths]`,
  `[review]` and `[[prs]]` as style tags and dropped them, leaving help text such as "Run a series' ``
  against a workspace once". The app now turns Rich markup off, so the section names print as written.

### Changed

- **Docs match the code in three places.** The README shows the `convoy_status` tool with its
  `workspace` argument; the ADR index lists ADR 0010 once; and the README's `convoy hook` row,
  the skill and the design doc's verb table state that a payload that is not a hook event (empty, malformed, or not a JSON object on
  stdin) exits 2, which tests already pinned.

## [0.16.0] - 2026-10-07

**Minor**, by the test in `docs/design/02-formats.md`: two entries below carry
**(consumer-affecting)** — a dirty-tree refusal and a new `busy` outcome in `.convoy/hook.log`.

A feedback-maintenance round and one isolation fix. A run refuses a working tree with
uncommitted changes instead of committing its stray files into the first PR; hook firings that
gate one tree take turns under a judge lock whose wait fits inside the hook timeout; and a scored
spawn no longer reads the operator's own CLAUDE.md from above its working directory, which
restores the isolation the C5 agent-spawn invariant promises.

### Added

- **A gate's checks are compared with the hook timeout.** `hooks/hooks.json` gives both hook events
  1800 s, and a gate runs its checks one after another, each bounded by `timeout_seconds`, so a
  gate whose checks can together outlast 1800 s is killed by Claude Code without a word. A
  gate's worst case (`checks x timeout_seconds`) may now use 1500 s of the 1800 s: the rest
  holds 30 s for the hook's own start-up and at least 270 s for a firing to wait while another
  firing gates the same tree (see the judge lock under Fixed). `convoy gate --init` lowers
  `timeout_seconds` until the scaffolded checks fit that budget: a Python project's five
  checks keep the default 300 s, and the six that `--independent` writes get 250 s (they got
  300 s, which filled the timeout and left no time to wait). `convoy validate` on a gate-only
  file prints a warning on stderr when the worst case exceeds the budget, naming the kill when
  it also exceeds the timeout. The exit code stays 0 and stdout stays `ok (gate-only)`. The
  numbers are the package constants `HOOK_TIMEOUT_SECONDS` and `GATE_BUDGET_SECONDS`, and a
  manifest test pins the first to `hooks/hooks.json`.

### Changed

- **The fallback tier table names Opus 5.5 for `strong`.** `DEFAULT_TIER_MODELS['strong']`
  moves from `claude-opus-5` to `claude-opus-5-5`, the successor in the same line, and
  `LINEUP_RECONCILED` moves to 2026-09-26. The table stays a floor: a series that resolves its
  own tier or names a `model` never reaches it, and a tier that falls through still raises the
  pre-flight advisory naming this date.
- **A run refuses to start on a working tree with uncommitted changes.**
  **(consumer-affecting)** A run commits each PR with `git add -A`, and its checkouts carry
  uncommitted changes along, so a modified tracked file, a staged file, or an untracked file
  the repository does not ignore was committed into the first PR and reached the integration
  branch. One untracked JSON file in a workspace root came close. The start pre-flight now reads
  `git status --porcelain` and refuses with a new problem kind, `workspace`, located at the
  workspace path, naming up to three paths and counting the rest: `convoy run` exits 3, and
  `convoy_run` answers `outcome: "usage"` with the problem. `reset` / `--fresh` skips the
  check, since it discards those changes, and a workspace that is not a git repository is not
  read. Runs that used to start on a dirty tree now refuse, and there is no override flag.
  Without `resume` the message offers to commit, ignore or remove the files, and says that
  `--fresh` also clears the tree but deletes every untracked file without listing it, and the
  series' branches with them. Under `resume` the message names a cleanup that touches only the
  tree, `git reset --hard` and then `git clean -fd`, two commands run in that order (Windows
  PowerShell 5.1 does not parse `&&`), which keep every branch and every ignored file; never
  `convoy clean`, which deletes the integration branch the resume continues from, and not
  `git checkout -- .`, which leaves a staged file staged. The `dead` status message gains the
  same step between `convoy unlock` and `--resume`. `convoy_run` with `dry_run: true` now runs
  the start pre-flight a real run and a detached launch already gate on, so it also reports
  the `workspace` problem and the problems of the `reset` / `resume` options as passed
  (`resume` with no integration branch, `resume` with `reset`), which it used to ignore. Its
  envelope keys are unchanged. `convoy validate` does not read the tree: it takes no
  `--fresh` or `--resume`, so it cannot tell whether the run would read it, and the MCP
  `dry_run` is the one rehearsal of this refusal.

### Fixed

- **The CLI names the positional series file when given `--series` or `--series-file`.** All six
  verbs that take a series file (`validate`, `run`, `clean`, `unlock`, `status`, `gate`) take it
  positionally, but the MCP tools call it `series_file=`, so a caller carrying that name over to
  the command line typed a flag that does not exist and got Click's bare "No such option". Each
  verb now declares both spellings as a hidden, eager option that exits 2, the same code as before,
  with `the series file is positional, not a flag: convoy <verb> <series.toml>`. The exit-code
  table is unchanged and the flags stay out of `--help`.
- **Hook firings that gate one tree take turns.** Several subagents stopping at once each ran the
  whole gate in the same tree, sharing its caches and build output, and appended to
  `.convoy/hook.log` with a plain `open('a')`, which is not atomic across processes on Windows. A
  firing that runs a gate now holds `.convoy/judge.lock` from just before the gate until its log
  line is written, and every append holds `.convoy/hook.log.lock`. A firing waits at most 600 s
  (a third of the hook timeout), and less when its own gate needs the time: it waits only as long
  as leaves the gate's worst case (checks x `timeout_seconds`) and a 30 s margin inside the 1800 s
  hook timeout. A gate inside the 1500 s budget (see the timeout entry under Added) waits at
  least 270 s; a gate whose worst case fills the timeout does not wait at all. A firing that
  waits out its bound exits 2 with a one-line reason, as a gate that could not run does, and
  is recorded in `.convoy/hook.log` with a new outcome, `busy`. **(consumer-affecting)** On the
  judge's retry a lock still held lets the subagent stop, as for any gate that could not run,
  recorded as `busy` with the reason `judge lock still held on the retry; the subagent stops
  ungated`: the one stop the judge lets through without a verdict, kept apart from `usage` so
  the log counts it. A lock that names a process that is gone, left by a firing
  Claude Code killed, is taken over, and so is a lock that names no pid and is older than ten
  seconds, or a `judge.lock.break` file left by a waiter killed mid-takeover; the error for a lock
  that cannot be taken over names both files. The error for a lock whose holder may still run
  says that another firing is at work in the tree and gives no advice to remove the lock, since
  the subagent reading it cannot tell whether the holder runs, and deleting a live lock would
  let two gates run in one tree; on the subagent's first stop it adds that stopping again
  retries. The run lock is unchanged: `convoy status`,
  `convoy unlock` and `convoy clean` never read the judge lock. `convoy gate --init` now writes a
  `.convoy/.gitignore` that also ignores the locks; in a project scaffolded earlier,
  `.convoy/judge.lock` shows as untracked while a gate runs. The lock orders judges and does not
  make concurrent writers safe: subagents that edit at the same time need a tree each.

- **A scored spawn no longer reads the operator's own CLAUDE.md from above its working
  directory.** Claude Code reads `CLAUDE.md`, `CLAUDE.local.md` and `.claude/CLAUDE.md` in every
  directory above its working directory, whatever `CLAUDE_CONFIG_DIR` says. A spawn working in
  a repository under the operator's home therefore read the operator's `~/.claude/CLAUDE.md`
  despite the credential-only config, which broke the isolation the C5 invariant promises.
  Under isolation each spawn now gets a settings layer (`--settings`, written into the isolated
  config dir and named after the spawn's working directory). Its `claudeMdExcludes` lists the
  instruction files above that directory. The repository's own instruction files still reach
  the spawn. The account's claude.ai connectors, which reach a session whatever its config dir,
  are turned off too (`ENABLE_CLAUDEAI_MCP_SERVERS=false`). `--no-config-isolation` leaves both
  as they were.

## [0.15.0] - 2026-09-13

**Minor**, by the install-requirement rule this release adds to
`docs/design/02-formats.md`. Nothing in the *emitted* surface moves — no new event,
field, `outcome`, `error_kind`, exit code or series.toml key, so nothing here is marked
**(consumer-affecting)** — but what convoy requires of the environment it is installed
into does move, and the version number is a contract with installers too. mcp 2.x is a
different major; `httpx` becomes `httpx2`, `pydantic-settings` and `python-dotenv` leave
the runtime closure, and `opentelemetry-api` and `truststore` join it. A patch should be
safe to take without thinking, and this is not one.

mcp 2.0 deleted `mcp.server.fastmcp`, so a fresh resolve of the old `mcp>=1.28.1` floor
built a convoy whose serving surface could not import. The four tools themselves are
unchanged, and that was measured rather than assumed: the tool descriptors an agent
discovers (name, description, input and output schema) and the envelopes `convoy_init` /
`convoy_run --dry-run` / `convoy_gate` / `convoy_status` answer with are byte-identical
under 1.28.1 and 2.2.0, compared by dumping both.

### Added

- **The versioning discipline covers the install requirement**
  (`docs/design/02-formats.md`). The rule tested only the emitted surface, so a change
  that leaves every envelope identical while forcing a dependency major or reshaping the
  transitive runtime closure read as a patch. It is a minor. This release is the worked
  example, and the inverse of the `outcome="budget"` one already there: additive-looking
  by the old test, consequential to whoever installs it.

### Changed

- **`mcp>=2.2.0,<3`** (was `>=1.28.1`). `FastMCP` was renamed `MCPServer` in mcp 2.0 and
  its module removed, so `build_server` now constructs `MCPServer` from
  `mcp.server.mcpserver`. Tool registration (`server.tool()` over the annotated
  coroutines), the stdio transport, and `list_tools()` keep the shape 1.x had, so nothing
  else in `interface/mcp/server.py` moves. The floor is a real floor now rather than a
  formality: convoy cannot run under an mcp 1.x, and the old specifier let a resolver
  choose one.
- **The upper cap is a deliberate exception to this repository's uncapped-floor idiom**,
  and the reason is on the dependency line so it is not re-opened. It is not there for the
  red-PR signal — a checked-in `uv.lock` plus the `uv` dependabot ecosystem produces that
  on a major either way, which is how this break surfaced. It is there for the install
  routes that resolve without reading the lock: the plugin route is safe (`plugin.json`
  launches the server through `uv run --project`), but README's
  `uv tool install git+…` resolves fresh from `pyproject.toml`, and uncapped it would
  silently take an mcp whose API convoy has not been migrated to yet. `mcp` is also the
  only dependency convoy imports a module *path* from, so it is the only one where a
  major relocating a symbol breaks an import rather than a call.
- **The SDK's own models name their fields in snake_case in 2.x**, camelCase surviving
  only as the wire alias — `Tool.input_schema`, `CallToolResult.structured_content`. The
  tests that read a descriptor or a tool result off the SDK were renamed with it. No key
  convoy itself emits changed; this is how the tests reach the SDK's objects, not what
  those objects carry.
- **`tests/test_mcp_stdio_integration.py` drives all four tools, not two.** The module
  exists because the unit tests call the tool coroutines directly and so exercise neither
  the transport nor the registration — precisely the halves an SDK major bump moves. It
  now discovers the advertised tool names over the wire, calls every tool, and reads
  `convoy_version` and `convoy_status`'s `state` back off the transport. `convoy_gate`
  joins `convoy_init` as a second shell-out under the stdio server, which is the hang
  class the module was written for.

## [0.14.0] - 2026-09-13

**Minor**, by the test in `docs/design/02-formats.md`: two entries below carry
**(consumer-affecting)** — a new CLI recovery verb and a new field on the run/status
envelope.

A triage-delta round. None of its four source reports found a bad PR reaching
integration; what had drifted was everything convoy says about itself. The clearest
instance: a dead run's own recovery message recommended the one command that deletes
the branches `--resume` needs, which would have destroyed five gate-green PRs
($52.09 of metered spend) had it been followed literally. The rest is the same class
at smaller scale — a session that could not name its own engine version, a seat's
failure state that cost a spawn to learn when two fields on disk already say it for
free, and a fact (`changelog_gate.py`'s watched prefixes) that lived in code with a
hand-maintained description next to it, comparable but never compared.

### Added

- **`convoy unlock <series.toml>`** (consumer-affecting: new verb). Releases a stale
  workspace lock and nothing else — no discarded changes, no deleted untracked files,
  no deleted branches. The surgical half of `clean`, wired to `remove_stale_lock`
  (`interface/workspace_lock.py`), which existed with exactly one caller before this:
  `clean` itself. Also closes the killed run's ledger entry with a terminal
  `run_abandoned` line, exactly as `clean` does. **Refuses when the lock's owner
  process is still alive**, naming the pid, unless `--force` is given: a verb named
  for the *stale* case must confirm that before it acts, or it reproduces exactly the
  defect this release exists to fix, one command over. Checked with the new
  `workspace_lock.lock_ownership`, which composes `lock_owner_pid` with
  `process_is_alive` — the same predicate `convoy_status`'s `dead`/`running` split
  now derives from, so the two surfaces can never silently disagree about what
  "stale" means.
- **`convoy_run` and `convoy_status` envelopes carry `convoy_version`**
  (consumer-affecting), reusing the pattern the gate envelope has carried since
  0.11.0. Covers a finished, running or dead run under both surfaces
  (`summarize_run`, `status_of`'s unknown-state shape) and the MCP `detach` handshake,
  which has no CLI twin to inherit the field from.
- **The seat probe reads the on-disk credential's expiry before spending a spawn.** A
  failed refresh leaves `~/.claude/.credentials.json` with `claudeAiOauth.expiresAt`
  in the past and `refreshTokenExpiresAt` still valid, and no spawn can authenticate
  from it until a human logs in again. `seat_problem` now reads those two fields
  (never the token) and names the state directly — re-authenticate, or log in again —
  at zero spawn cost, instead of learning it from an `infrastructure` classification
  after paying for the probe.
- **`scripts/changelog_gate.py --explain`** prints the watched prefixes, the trailer
  opt-out and the merge policy from the constants themselves, so a porting author (or
  a reviewer) reads the policy instead of a hand-written paraphrase of it.
  `tests/test_changelog_gate.py` checks the prefixes half against this repository's
  own `CONTRIBUTING.md` in both directions.
- **`docs/GUARDRAILS.md` gains a test-doctrine rule**: a fail-closed guard's tests
  assert the wrong-answer case rather than the degenerate one, a "these two surfaces
  agree" test invokes both surfaces, and a fixture cited as proof of a boundary sits
  on the hard side of it. One rule absorbing three independent, previously-shipped
  failure modes (four `run_gate` refusals, a vacuous CLI/MCP parity test, three
  `changelog_gate.py` docstring claims), not one append per finding.

### Changed

- **The `dead` state's recovery message names `convoy unlock`, not `convoy clean`.**
  The two clauses of the old message — "run `convoy clean`" then "re-run with
  `--resume`" — could not both hold, since `clean` force-deletes the integration and
  PR branches `--resume` continues from. `clean` is unchanged and still available
  for when a wipe is actually wanted.
- **`skills/convoy/SKILL.md` states its own version** in its opening lines, locked to
  `.claude-plugin/plugin.json` as a fourth site by
  `tests/test_manifest.py::test_versions_are_locked`. A served-versus-installed skew
  now costs a glance at the skill body rather than a walk through the plugin cache.

## [0.13.0] - 2026-09-05

**Minor**, by the test in `docs/design/02-formats.md`: three `[Unreleased]` entries
carry **(consumer-affecting)** — a new `series.toml` key (`[governance.tier_models]`),
a load-time rejection that a spec relying on an ignored key will now hit, and a
telemetry field frozen to `false` after its writer was deleted.

What it serves: the lineup this engine carries stops being what decides a run.
`[governance.tier_models]` lets the series file carry its own resolved tier table, so
a run is reproducible from its own artefact; the built-in table is documented and
stamped as the floor it always was, and announces itself in pre-flight whenever it is
actually consulted. `core/pricing.py` is gone — a second copy of a price list this
repository has to keep in sync with a lineup it does not own, backing a branch
measured dead across 76 production spawns. And `[governance]` now rejects an unknown
field rather than dropping it, which is the precondition that keeps the first change
from silently doing nothing on an older build. ADR-0010 records the decision.


### Added

- **`[governance.tier_models]`: the series carries its own tier-to-model table**
  (consumer-affecting, additive; ADR-0010). Resolution order, strongest first: an
  explicit `model`; a table injected by the caller (the operator/test seam); the
  table **this series carries**; then `DEFAULT_TIER_MODELS`, the built-in floor. The
  first two live in the artefact, so a run is reproducible from its own file rather
  than from whatever lineup the installed build happens to ship. A partial table is
  fine — a tier it does not name falls through to the floor. `dump_series` is taught
  the field, so a read-modify-write cannot silently erase the lineup a file carried.
- **A pre-flight advisory when a tier resolves through the floor**
  (`Advisory(kind='lineup')`), naming the model and the floor's `LINEUP_RECONCILED`
  date, once per distinct model rather than once per PR. It rides `run_start` like
  every other advisory, so the fact is reconstructible from the ledger alone, and it
  prints to stderr in `validate` and pre-flight without touching the exit code.
  **Advice, not a refusal**: blocking would strand exactly the operator the floor
  exists for. This is the difference the whole change is about — before it, a run
  resolved from a months-old built-in table was indistinguishable, in every artefact
  and every telemetry line, from one resolved from the file.
- **`implementation_model_sources` reports an origin** (`explicit` / `series-table`
  / `floor`) as a third element. `where` says which section of the file chose the
  model; origin says whether the file chose it at all.

### Removed

- **`core/pricing.py` and `apply_cost_fallback` are gone (consumer-affecting).**
  They substituted a token x local-price estimate whenever the provider reported
  `cost_usd == 0.0`, on the premise that subscription auth reports no cost. The
  premise is false and was measured so: `cost_estimated` was true **0 times across
  76 production spawns**, 0 of 22 more re-counted on 2026-09-05, and a direct check
  against the installed CLI on a subscription seat returns a real `total_cost_usd`.
  The module was also internally inconsistent — its docstring promised a
  conservative fallback while its default rate under-counted a frontier-priced model
  two-fold — and it was a second copy of a price list convoy had to keep in sync with
  a lineup it does not own. `cost_usd` is now always the provider's number.
  **`cost_estimated` stays in the telemetry schema, permanently `false`**: the schema
  is a public contract, and removing a key a consumer reads is worse than freezing
  one. A future zero-cost provider gets `cost_usd: null` and a consumer that decides,
  not a price table here.

### Added

- **`[governance]` rejects an unknown field (consumer-affecting).** The parser read
  only the keys it named and dropped the rest, so a series authored against a newer
  convoy would load, have the unread key silently ignored, and run every PR on
  whatever the built-in table resolves — a wrong run with plausible telemetry and no
  signal anywhere. It is now an allow-list, because the failure is always the key
  nobody thought to forbid, and the error names the near-miss (`'permision_mode'; did
  you mean 'permission_mode'?`) rather than sending the author to a schema doc.
  ADR-0005 already refuses an unknown per-PR governance key; this closes the same
  hole on the series block. A spec that relied on a typo being ignored now fails at
  load, which is the point.

### Changed

- **The `frontier` tier resolves to `claude-fable-5-1`**, and `DEFAULT_TIER_MODELS`
  is documented as the **floor** it always was, with a `LINEUP_RECONCILED` stamp. The
  stamp records when the upstream tier data was reconciled against the platform's
  model list, **not** when this file was edited: dating the edit would let a table
  copied from an already-stale source certify itself fresh, and an age check would
  then be measuring the stamp rather than the lineup. A series that resolves its own
  model never reaches this table; it exists so convoy installs and runs for someone
  with no access to whatever maintains a lineup, and it goes stale between releases
  by design. `skills/convoy/SKILL.md` says the same instead of restating the ids.

### Fixed

- The changelog gate (`scripts/changelog_gate.py`) no longer lets one commit's
  `Changelog: none (<reason>)` trailer exempt every other commit in the pushed range,
  and no longer accepts merely touching `CHANGELOG.md` — a deletion, or an edit that
  only rearranges text that was already there — as recording a change. The
  record-or-declare check is now judged per commit: a commit that changes the engine
  passes only if the PR's CHANGELOG diff adds at least one line that the same diff
  does not also remove once whitespace is collapsed, or that same commit carries the
  trailer. That rules out an appended blank line, a trailing space or a re-indent on
  an existing line, a CRLF conversion, and a reordering of existing bullets.
- The changelog gate stops skipping merge commits, and charges one only with its
  *resolution* — the content an automatic merge of its parents would not have
  produced, computed with `git merge-tree --write-tree` and diffed against the merge's
  own tree. A conflict resolution that edits `src/` now needs the same recording as
  any other commit, while a clean auto-merge is charged nothing: two branches editing
  one engine file in different hunks, and the synthetic `refs/pull/N/merge` that CI
  checks out once the base branch has moved, both merge without a human writing
  anything. Charging a two-parent merge needs git 2.38 or newer, and the gate fails
  naming the git it ran under rather than guessing on an older one, while a pair git
  refuses outright (unrelated histories) has no automatic merge to compare against
  and falls back to the combined diff instead of failing — an approximation that
  under-charges a resolution taking one root's file verbatim; an octopus merge
  is outside that scope and keeps the combined (`--cc`) diff.
- Judging the changelog gate per commit trades in a new false positive: an
  intermediate commit whose own diff touches the engine but is reverted later in the
  same range must still carry the trailer or a changelog line, even though the pushed
  range's net diff shows nothing for it — declare it with the trailer, same as any
  other commit.

### Security

- `cryptography` moves from 49.0.0 to 50.0.1, closing the high-severity advisory that
  covers `>= 44.0.0, < 50.0.0`. It reaches convoy transitively, through `pyjwt[crypto]`;
  only `uv.lock` changes. The alert had no pull request behind it because Dependabot was
  configured to watch GitHub Actions and nothing else, which `.github/dependabot.yml`
  now fixes for the Python dependencies as well.

## [0.12.0] - 2026-09-02

The gate becomes a hook, and a project can carry one. Written at cut time, over the
entries below as they stand: **this release is consumer-affecting** — a new command
(`convoy hook`) and two plugin-shipped hooks, a per-project spec (`.convoy/gate.toml`)
with discovery and a scaffold, a per-machine trust list the hooks require, `${CONVOY_*}`
expansion in check commands, `--brief`, and an optional `series_file` on `convoy_gate`.
Two blind reviews ran on the candidate; every blocker, high and medium they found is
closed here, and the two limits that remain are stated where they apply: an
asynchronous dispatch's residual red reaches the orchestrator only through the
subagent's own message, and a gate whose checks together outrun the hook's timeout is
killed silently. Smoked end to end in a real session: an asynchronous dispatch judged at
the subagent's stop, blocked once with the brief, repaired by the subagent itself, and
passed on the retry.

### Changed

- A literal `${...}` in a `[[checks]]` `run` or `asset` is no longer passed to the
  shell **(consumer-affecting)**: `${CONVOY_*}` names expand at load and every other
  braced reference is refused, so a spec that carried one now needs the variable set
  and named in the `CONVOY_` namespace. An expanded value carrying shell syntax is
  refused at load; the default oracles directory derived from the project name is
  sanitised before it can reach a command.
- `convoy_gate` lists `workspace` before `series_file` **(consumer-affecting)**, so the
  latter can default; parameters are keyword-addressed over the protocol. A discovered
  spec (no `series_file`) must be trusted on this machine, the standard the hook holds.
- `convoy gate --init` no longer trusts the project it scaffolds: the scaffold is red
  until edited, and arming is a second, deliberate act (`convoy gate --trust`).

### Added

- `convoy gate` and `convoy_gate` discover the project gate spec
  **(consumer-affecting)**. The series argument is optional on both surfaces: omitted,
  `$CONVOY_GATE_SPEC` is used when the launching process set it (a set but missing file
  is refused, never walked past), then `$CLAUDE_PROJECT_DIR/.convoy/gate.toml`, then
  `.convoy/gate.toml` in the workspace and each of its parents, and nothing found is a
  usage failure
  (`error_kind: spec`) naming where it looked. A project spec — one living at
  `.convoy/gate.toml` — loads with `CONVOY_ORACLES` defaulted to
  `~/.convoy/oracles/<project dir name>` when the caller has not set it, so the
  `${CONVOY_ORACLES}/...` references a scaffold writes resolve on a machine that never
  exported the variable; an explicit series file gets no default. The presence of the
  project spec is the per-project switch the hook keys on; a spec found outside
  `.convoy/` governs the workspace — trust, the hook log and the oracles default key
  on the workspace, not on the directory the file sits in. Over the MCP protocol
  the tool's parameters are keyword-addressed, so the reorder that makes `series_file`
  optional (`workspace` now first) changes no caller.
- `convoy hook` and the plugin-shipped hooks **(consumer-affecting)**. Installing the
  plugin now registers `hooks/hooks.json`, which runs `convoy hook` with the event JSON
  on stdin on two events. `SubagentStop` is the judge: when a subagent tries to finish,
  the project gate runs in the session's tree; a blocking red is exit 2 with the repair
  brief on stderr, which Claude Code hands to the subagent as the reason it may not
  stop yet — the implementer repairs its own work, the same shape as a governed run's
  fix spawn — once; on the retry (`stop_hook_active`) a residual red is recorded and
  the subagent may stop. A subagent whose transcript shows no mutating tool use is not
  gated. `PostToolUse` on `Agent` (or `Task`) is the messenger for synchronous
  dispatch: when the dispatch returns completed, the hook reuses the judge's verdict
  for that subagent from the log (or runs the gate when there is none) and on a
  residual red exits 2 with the brief, which Claude Code shows to the orchestrator as
  feedback on the completed tool call — its cue to dispatch a fix subagent. An
  asynchronous dispatch (`async_launched`, the Agent tool's default when
  `run_in_background` is unset — observed, not documented) is recorded, not gated, at
  the tool call; its subagent is still judged at its stop. The hook discovers the
  project spec the way `convoy gate` does and does nothing where none exists — the spec
  is the per-project switch, so the plugin arms nothing until a project opts in. Green:
  exit 0, no output, nothing in any model's context. A gate that cannot run is exit 2
  with a one-line reason, never a silent green. `[convoy-phase: <tag>]` in the
  subagent's brief scopes the gate on both legs; orchestrator feedback needs a
  synchronous dispatch (`run_in_background: false`). The judge reads the subagent
  transcript for the brief (string or block content), the model and the tool use —
  anything not on the read-only list (Read, Grep, Glob, web fetches, todo) counts as a
  write, so an MCP writer or a nested dispatch is gated; a gate that cannot run lets the
  subagent stop on the retry. The event is read as UTF-8 bytes whatever the locale. Each
  firing appends one JSON line to `.convoy/hook.log` — `leg` (judge / messenger),
  `event`, `outcome`, the hook's `exit_code`, `agent_id`, `agent_type`, `model` (from
  the transcript on the judge leg), `phases`, `stop_hook_active`, per-check facts
  (`exit_code`, `timed_out`, `detail`), `repair_brief`, `gate_ms`, `series_id`, `spec`,
  `spec_sha256`, `workspace`, `cwd`, `session_id`, `tool_use_id`, `convoy_version`,
  millisecond `ts` — the attestation an experiment counts from (count the judge's
  lines). The messenger reuses the judge's record keyed on session and agent, a
  read-only verdict as silence. A gate whose checks together exceed the hook timeout
  (1800 s) is killed by Claude Code and says nothing — keep the sum under it. Exit codes
  are the hook protocol's (0, 2),
  not convoy's (0, 1, 3). Config isolation keeps the hook out of every scored spawn.
  The hook executes a project's checks only where this machine trusts the project:
  `convoy gate --trust` records the project root and the hash of its spec in
  `CONVOY_HOME/hook-trust.toml` (default `~/.convoy/`, `[[projects]]` tables of `root`
  and `spec_sha256`); an untrusted project executes nothing and gets no file written
  into it, and a spec that changed since it was trusted is refused loudly (exit 2) —
  a cloned repository's gate file must not run commands on dispatch until the operator
  says so, and the implementer must not be able to rewrite the gate it is judged by
  (a new guardrail). A workspace a `convoy run` holds the lock on is refused. An
  explicit `convoy gate` on an untrusted project still runs, and says on stderr that
  the hook is not armed there. `CONVOY_HOME` overrides `~/.convoy`
  for the trust list and the default oracles home; `CONVOY_TRUSTED_ROOTS` (path-separated
  roots) lets the process that launches Claude Code — a harness, a CI job staging a
  fresh workspace — vouch for roots it cannot have listed in advance.
  The captured Claude Code 2.1.258 event payloads and one subagent transcript are
  committed as test fixtures, so the fields the hook reads are the protocol as sent,
  not as read.
- `convoy gate --init [--independent NAME]` **(consumer-affecting)**: scaffold the
  project gate spec at `.convoy/gate.toml` (plus `.convoy/.gitignore` for the hook
  log) from the toolchain found in the workspace — Python: the uv lockfile check, ruff
  lint and format, the type checker the pyproject names, pytest, under `uv run` when
  the project is uv-managed; Node: the `lint`, `typecheck` and `test` scripts; nothing
  detected: a `configure` placeholder that stays red until the checks are declared —
  as blocking, non-independent checks, with repair hints. The file's header says what
  that default is (the project's own suite, which an implementer can satisfy by
  self-report) and names the next step. `--independent NAME` also scaffolds a
  placeholder held-out oracle `NAME.py` under `CONVOY_ORACLES` (default
  `~/.convoy/oracles/<project dir name>/`) and declares it as a blocking independent
  check through `${CONVOY_ORACLES}`; the placeholder is red until written — the judge
  is appointed before the defendant, and the authoring guide now says so. Refuses to
  overwrite any target before writing anything. `core.spec.dump_gate_spec` serializes
  the gate-only shape it writes.
- `convoy gate --brief` and `convoy_gate(brief=true)` **(consumer-affecting)**: the
  compact envelope `{ok, outcome, repair_brief, convoy_version}` and nothing else, for
  a caller that must read the verdict inside a model turn — the four fields a repair
  decision needs, without a per-check list to skim past. Usage paths are unchanged.
- `[[checks]]` `run` and `asset` expand `${NAME}` from the environment at load
  **(consumer-affecting)**. Only the braced form expands — `$NAME` and `%NAME%` pass
  through untouched, so a command keeps its own shell syntax on either platform — and an
  unset name is a `SpecError` naming the field and the variable: a check whose oracle
  path cannot resolve on this machine is not runnable on this machine, and the loader
  says so instead of handing the shell a reference that expands to nothing. The
  convention it serves is `${CONVOY_ORACLES}`, the out-of-tree home for a project's
  held-out oracles, so a spec names its independent check's asset without baking one
  machine's path in. A spec that carried a literal `${...}` in `run` or `asset` before
  this change now needs the variable set. `repair_hint` is prose and is never expanded.

## [0.11.0] - 2026-09-01

The gate becomes something an orchestrator can consume without reading prose. Written at
cut time, over the entries below as they stand: **this release is consumer-affecting** —
the gate envelope gains two fields and `convoy validate` answers a new input class — and it
also closes a defect one of those changes shipped with (a broken series file validating as
a gate), found by a blind review after merge and fixed before this cut.

### Added

- The gate envelope carries `repair_brief` and `convoy_version`
  **(consumer-affecting)**. `repair_brief` is the failing-checks section — each blocking
  red's name, `detail` and declared `repair_hint`, plus the independence note — in the
  exact form the run's own fix loop appends to a fix spawn's brief, and `''` when the
  gate is green. It was previously private to the driver, so an orchestrator that ran
  the gate standalone and repaired the red itself had to reassemble the same text from
  the per-check fields; the section is now `core.gate.repair_brief`, one pure function
  both paths read. `convoy_version` names the engine that produced the verdict, so a
  stored envelope stays interpretable as the shape grows.

- `convoy validate` accepts a gate-only file **(consumer-affecting)**. `validate` was
  bound to `load_series`, so the minimal `[series] id` + `[[checks]]` file `convoy gate`
  documents as valid input failed with `missing required section [branches]` — the one
  surface that could have told a gate-only adopter their file was sound instead told
  them it was a broken series. It now falls through to `load_gate_spec` when
  `load_series` refuses and the file carries no orchestration section, applies the two
  refusals the gate decides from the spec alone (the selection must contain a blocking
  check; every blocking independent check must back its isolation), and prints `ok
  (gate-only)` on stdout. Two surfaces a consumer keys on move for one input class,
  gate-only files: stdout gains a second success token beside the contracted `ok`, and
  a valid gate-only file now exits `0` where it exited `3`. Everything else is
  unchanged — a file carrying `[branches]`, `[paths]`, `[review]` or `[[prs]]` is
  validated as the full series it is, defects and exit code included, and a file that is
  neither a series nor a gate still reports the series loader's message.

### Changed

- `docs/authoring-series.md` states the condition gate adoption carries: a gate whose
  checks are the implementer's own suite is not an oracle, so the surface alone changes
  nothing.

## [0.10.0] - 2026-09-01

The round the gate stopped being part of the run. Convoy's most valuable mechanism — the
deterministic, fail-closed gate — was reachable only by buying the whole engine, so a
dispatch decision that rejected the runner on its merits discarded the gate with it. It is
now a surface of its own, and the engine needed no new gate semantics to expose it.

**This release is consumer-affecting**: two new surfaces with a shared result envelope,
two new `CheckResult` fields, and one input a loader now refuses. A tool driving convoy as
an engine should read the marked entries below rather than assume the contract stood still.

The round also finished the guardrail work it started as: two review-enforced guardrails
became mechanisms, two prose disciplines became gates, and CI gained the second operating
system the engine's failure history keeps naming.

### Added

- A commit-time lane. `.pre-commit-config.yaml` runs the fast half of the gate — `uv lock
  --check`, then both ruff checks, in CI's order — plus a commit-message lane: the
  conventional subject shape, and a rejection of AI-attribution trailers. Installed via
  the tracked wrapper scripts in `scripts/git-hooks/` (`git config core.hooksPath
  scripts/git-hooks`), which go through `uv run python -m pre_commit` rather than the
  bare `pre-commit` shim a locked-down machine silently never runs. `ty check` and
  `pytest` stay CI-owned deliberately: the slow half of the gate does not belong in front
  of every commit. `tests/test_doc_claims.py` reads the hook config the way it already
  reads `ci.yml`, so the lane cannot drift from the gate it mirrors.

- The changelog rule is now a gate. "Docs and CHANGELOG in the same change" was prose in
  `AGENTS.md` and `CONTRIBUTING.md`; the last build round followed it five times out of
  five, and nothing would have caught the sixth. The `changelog` workflow
  (`scripts/changelog_gate.py`) fails a PR that touches `src/` without touching
  `CHANGELOG.md` unless a commit declares the exemption (`Changelog: none (<reason>)`),
  pins an added release heading to an actual version bump, and — advisory, a warning
  that never fails the job until it has proven quiet on ordinary PRs — flags a
  contract-surface diff whose entry never says **(consumer-affecting)**.

- The changelog gate also asserts this file's *shape*: an added `### ` section heading
  must be one of the six Keep a Changelog words (Added / Changed / Deprecated / Removed /
  Fixed / Security). A heading outside the vocabulary reached `main` once, caught by a
  merge-conflict resolution rather than by anything mechanical — content claims were
  gated while shape stayed prose. Only added diff lines are read, so history is
  grandfathered by construction.

- The unit suite now hard-fails a real agent spawn. The spawn path was stubbed per test
  by convention — the arrangement under which a live seat once turned five CLI tests into
  five real spawns per suite pass. A second autouse guard in `tests/conftest.py` makes a
  `HeadlessSpawn` left on the default `claude` binary raise instead of launch; subprocess
  tests point the spawn at a stub executable, which the guard passes through. The
  guardrail document now names the fixture instead of the convention.

- CI runs the gate on Windows as well as Linux. The engine's failure history is
  platform-shaped — the locale-decode class and the path-separator class were each caught
  after merge, on a Windows machine, invisible to a Linux-only leg.

  The matrix arrives behind an aggregating job that keeps the name. A matrix job reports one
  check per leg (`gate (ubuntu-latest)`, `gate (windows-latest)`) and never the bare `gate`
  context the branch ruleset requires, so adding the second operating system stopped that
  context from being reported at all and left this pull request unmergeable with all eight of
  its checks green — the change breaking the requirement it had to satisfy. The matrix job is
  now `checks`, and a plain `gate` job depending on it asserts every leg passed. The name is
  kept here rather than re-pointing the ruleset at the two leg names, so the matrix can gain
  or lose an operating system without the merge requirement being edited again.
  `tests/test_doc_claims.py` asserts the three properties that ruleset depends on — a `gate`
  job exists, is not itself a matrix, and carries `needs: checks` with `if: always()` — because
  the ruleset lives in repository settings and is invisible from the tree.

- The gate without the run. **(consumer-affecting)** `convoy gate` (CLI) and
  `convoy_gate` (MCP) run a series' `[[checks]]` against a workspace once — the same
  runner, the same fail-closed independence guard on `independent` checks, and the same
  verdict rules the run applies after every PR, with no spawn, no branch, no merge, no
  lock and no telemetry. The engine always had the primitive (`SubprocessGateRunner`
  had exactly one production call site, inside the per-PR loop); this exposes it, for
  verifying work produced outside convoy instead of letting the implementer self-report.
  Both surfaces emit the same envelopes from one fold (`interface/gate_service.py`),
  the failure paths included: per-check verdicts with structured failure facts
  (`exit_code`, `timed_out`) beside the prose `detail`, `blocking_red` /
  `independent_red`, counts (`total` / `selected` / `passed` / `failed`), an
  always-present `advisories` list, the run envelope's `truncated` report (the
  per-check list caps at 50), and the CLI-equivalent `exit_code` — 0 green, 1 blocking
  red, 3 usage, reusing the run's own codes and outcome words (`completed` / `blocked`
  / `usage`). `series_file` may be a full series.toml or a minimal file carrying only
  `[series] id` and `[[checks]]` (`load_gate_spec`; a missing
  `[governance] timeout_seconds` defaults to the runner's 300s; duplicate check names,
  an empty `[[checks]]`, and a malformed `[governance]` are refused at load). `--phase
  TAG` (repeatable; MCP `phases`) runs exactly the checks a PR carrying those tags
  would be gated on. An invocation that cannot produce a meaningful answer is refused
  as `usage`, never answered green: a phase tag no check declares (the run-side
  pre-flight treats the same typo as a blocking problem — a silently narrowed gate
  still looks gated), a selection with no blocking check, an empty selection, and a
  blocking independent check whose isolation is not backed (a red there would point a
  repair loop keyed on `independent_red` at a spec defect no repair can fix — the run
  classifies it as pre-flight usage, and now so does the gate).

- `Check` results carry the structured half of their prose: `CheckResult` gains
  `exit_code` (the command's own, `None` on a timeout) and `timed_out`, populated by
  the gate runner. **(consumer-affecting)** for the gate envelope's `checks[]` entries;
  telemetry lines are unchanged.

- `[governance] timeout_seconds` must now be positive in both loaders. A `0` loaded as
  "every check times out instantly", which reads as a full red gate — a one-character
  typo masquerading as a code failure, with no pre-flight in between on the gate-only
  path.

### Changed

- Convoy's presentation names the gate as separable. The skill's trigger description
  now states two capabilities dispatched separately — the runner and the standalone
  gate — displacing the single-package framing under which a dispatch decision that
  rejected the runner discarded the gate with it (measured cost, one production round:
  11 externally orchestrated PRs verified only by the agents that implemented them).
  `docs/authoring-series.md` opens with the separability doctrine and the
  one-PR-series pattern, under a word budget set at the file's birth; the skill's
  gate-only section points at it.

- The two spawn sites that spelled the decode policy as literals now import
  `TEXT_ENCODING`/`TEXT_ERRORS` from `interface/proc.py`, and `tests/test_proc.py` fails
  on the next literal respelled outside `proc.py` and `streams.py` — the guardrail's
  "one decode policy" sentence is now true, and mechanical.

- The release checklist opens with a step 0 that makes the version-bump decision
  mechanical: minor when any `[Unreleased]` entry carries **(consumer-affecting)**, patch
  when none does, citing the enumeration in `docs/design/02-formats.md`. It was the one
  judgement call in the cut that no document signposted — steps 1–4 were mechanized, and
  the rule deciding the number lived in a document the checklist never pointed at — and
  it produced a wrong recommendation once (0.10.0 where the rule said 0.9.1).

## [0.9.1] - 2026-08-28

The delta triage build round: nothing in the engine's contract moves, so this is a patch
cut — no new event, field, `outcome`, `error_kind`, exit code or series.toml key, and
therefore nothing marked consumer-affecting. What changes is what convoy *says*. The skill's
trigger no longer fires only after someone has chosen convoy; a pre-flight advisory that two
production workspaces had drowned in vendored files is readable again; a failing engine-side
`git` command reports what git actually said; and two engine behaviours an operator could
previously only discover by paying for them are in the manual.

Consumers parsing advisory *message text* — never a promised contract, but worth naming
rather than leaving to be discovered — will see two changes: paths are POSIX-separated on
every platform, and a long uncovered-test list now names directories with counts instead of
three file names.

### Changed

- The skill's trigger description now states the **pre-condition** — a plan, spec or PR
  manifest that already names two or more PR-sized changes — instead of leading with
  convoy's own artifacts. The old wording opened on the MCP tool names and its first
  trigger was "when running a convoy series.toml", a condition that only becomes true after
  someone has already chosen convoy: the trigger fired after the decision it exists to
  inform. Both clauses are displaced, not appended to. A documented program recorded zero
  convoy invocations across two sessions doing governed multi-PR work; a post-hoc telemetry
  pass over the same window recorded the skill entered 3 times against 271 engine
  invocations, while more than half the feedback corpus cites the skill document as what a
  series was authored from — the content is load-bearing and the trigger was not reaching
  it.

- The manual now describes two engine behaviours it was silent about, both of which cost an
  operator in production. **Mid-series gate repair**: `resume` re-reads the series file, so
  `[[checks]]` edited between two PRs govern every PR the resumed run still has to run while
  already-integrated PRs are skipped rather than re-gated — a supported pattern that one
  night used to put five added checks in front of the remaining PRs of a seven-PR series
  without re-paying for four. **A driven workspace is not safe to write to**: the engine
  moves `HEAD` between branches for the run's duration, so an outside commit lands on
  whichever branch is checked out at that instant. Both are engine behaviour the manual is
  supposed to carry, not new advice.

### Fixed

- The pre-flight advisory naming the test files a blocking gate will not run now skips the
  files the workspace's **own** ignore rules exclude, and names the directories holding
  them once the list is too long to read as a list. Two production workspaces had turned
  the advisory into noise the same way — a virtualenv under a name no hardcoded list
  anticipated (526 site-packages test files), and a build directory of archived sibling
  repositories (474) — which trains an operator to skip advisories, including the ones that
  are right. `git check-ignore` answers with the repository's rules rather than convoy's
  guess at what a borrowed directory is called; a workspace that is not a repository, or a
  machine with no `git`, is unchanged. Advisory paths are now POSIX-separated on every
  platform.

- `CONTRIBUTING.md` and the PR template now list **every** command CI runs, in CI's
  order. Both listed four of the six and CONTRIBUTING called it "the same set CI runs";
  the omitted `uv lock --check` is the step whose position the same file elsewhere calls
  load-bearing, and skipping it is how `uv.lock` recorded `convoy-engine 0.1.1` through
  the whole of `0.2.0`. `tests/test_doc_claims.py` now reads the workflow and fails on a
  documented gate that is missing a step or lists them out of order, so the fourth
  recurrence of this class is the last one prose has to catch.

- A failing engine-side `git` command now reports what git said on **either** stream. The
  detail was read from stderr alone, so `git commit` with nothing staged — which says why on
  stdout and leaves stderr empty — produced a bare `git commit -m '…': exited 1`. In
  production an engine-side commit failed exactly that way and the message did not
  distinguish an empty commit from a hook rejection or an index lock, so it was diagnosed by
  inspecting the workspace by hand. Stderr, then stdout, then the exit code, which still
  stands in when git genuinely said nothing anywhere. This is the same stream-precedence
  mistake the gate's failure detail was corrected for in 0.8.0, in the engine's own
  subprocess calls.

## [0.9.0] - 2026-08-12

One consumer-affecting change and nothing else: the `strong` tier resolves to a different
model than 0.8.0 gave it. A tier is a name a series pins, so the switch needs a version a
consumer can pin against rather than arriving as a silent change of meaning under a
constant name.

### Changed

- **(consumer-affecting)** The `strong` tier now resolves to `claude-opus-5`
  (`DEFAULT_TIER_MODELS`, the skill's tier map). The previous id is still served, so
  existing explicit `model =` pins keep working; only series that say `tier = "strong"`
  pick up the new model. Mirror sync with the model-policy owner's canonical lineup
  (reconciled 2026-08-11); family-keyed pricing needed no change.

## [0.8.0] - 2026-08-11

Backlog wave 1 (`docs/backlog.md`): the run becomes legible and honest under failure —
budget nearing before the bust, a dead driver distinguishable from a running one, a
refused spawn never scored clean, the manual held to the engine by test, and a series
pinned to the spec it was decomposed from.

### Added

- **A series can now pin the spec it was decomposed from, and a run refuses to start against
  a spec that has moved.** `[series]` accepts two optional keys, set together: `spec_path`,
  the spec's repo-relative path in the workspace, and `spec_sha256`, its content hash at
  decomposition time. Pre-flight resolves the path and compares the hash **before the first
  spawn is purchased**, which is what "before any paid run" means — blocking, not advisory,
  because the point is that no paid run executes against a spec that has changed since it
  was decomposed. A matching pin is then recorded on the `run_start` line, so the join key
  reaches the run record rather than stopping at the series file.

  Without it a run recorded nowhere which spec produced it, so "which version of which spec
  produced this run" was simply unanswerable afterwards — the same silent shape as an
  unvalidated `effort`: nothing fails at run time, and the comparison the ledger exists to
  support is missing when someone finally needs it. Like a hash comparison generally, this
  needs no heuristic and has no false-positive budget. The path must be relative and an
  absolute one is rejected at load, because a series directory travels by copy and a
  machine-absolute path in it is wrong on arrival. A series with no pin behaves exactly as
  before the keys existed (`core/spec.py`, `interface/preflight_probe.py`,
  `core/telemetry.py`, `interface/drivers/headless.py`). **(consumer-affecting: two new
  series.toml keys, two new `run_start` fields, and a new `spec_pin` pre-flight problem
  kind)** Serves backlog row CONV-B36.

- **Pre-flight now says what the blocking gate will not run.** Phase scoping made subset
  gates possible and convoy said nothing about how to scope one. The quiet failure is the
  expensive one: a subtree-scoped suite cannot see the repository-wide guards a PR mutates,
  so a 16-PR wave gated 16/16 green while two of them were red — found only by running the
  full suite by hand after the run reported `completed`, which means the series' own quality
  claim was stronger than the tree warranted.

  A third `kind='gate'` advisory answers it for free at `dry_run`, since convoy already
  holds both the gate commands and the workspace: it names the test files present in the
  workspace that no blocking check's declared paths cover. Unlike a path detector this needs
  no heuristic and has no false-positive budget — it compares the paths a command *names*
  against the files the test runners' own discovery globs *find*, and it stays silent
  wherever the answer would be a guess. A blocking check that names no existing path runs
  whatever its tool discovers (the whole tree), so one of those silences the advisory
  entirely; a check naming only out-of-tree paths is an independent oracle and is passed
  over rather than counted as either. Advice, not a problem: a deliberately narrow gate is a
  legitimate authoring choice, and it is now a visible one
  (`interface/preflight_probe.py`). Serves backlog row CONV-B05 (T31b); the two
  authoring-side halves of that row still ride CONV-B08.

- **The ledger now says which PR is in flight, not only which ones are done.** A new
  `spawn_start` line is written immediately before each agent spawn launches, carrying
  `run_id`, `pr_id` and `role` and no economy — nothing has been spent yet, and a line
  promising numbers it could not have would be worse than none.

  Until now the ledger recorded only completions, so for the 30–90 minutes a spawn takes, a
  PR in progress looked exactly like a PR the run had not reached. Pairing `spawn_start`
  with `spawn_complete` on `(run_id, pr_id, role)` closes that, and also separates a driver
  that is dead from one that is alive but stuck: the second leaves a started spawn that
  never completes. The result envelope folds it into a per-PR `in_flight` field — the role
  in flight, or `null` (`core/telemetry.py`, `interface/drivers/headless.py`,
  `interface/run_summary.py`). **(consumer-affecting: a new `spawn_start` event and a new
  per-PR `in_flight` field in the run envelope)** Serves backlog row CONV-B02 (c).

- **`convoy clean` closes a killed run's ledger entry instead of leaving it open for ever.**
  Clearing a stale workspace lock now also appends a terminal `run_abandoned` line for the
  run that left it behind, when that run recorded no outcome of its own. It has to happen
  at that moment: the lock names the process that owned the run, and a pid is reusable once
  that process is gone, so after the lock is cleared nothing can establish the fact. The
  entry then reads `finished` with `outcome: "abandoned"`, `integrated: false`, and the
  infrastructure exit code — outside the work, and re-runnable with `--resume`.

  A distinct event rather than another `run_complete` outcome, because the writer is not
  the run: every other line is the engine's account of its own work, and this one is a
  later process's account of a run that never reached a verdict. There is deliberately no
  `halt` and no `integrated` on the line — whoever wrote it was not there. `--dry-run`
  names the record it would write and writes nothing; a workspace with no stale lock is
  left alone, since the lock is what identifies the tree a killed run left behind
  (`core/telemetry.py`, `interface/run_summary.py`, `interface/run_service.py`,
  `interface/cli.py`). **(consumer-affecting: a new `run_abandoned` event, and `abandoned`
  joins the reconstructed `outcome` vocabulary)** Serves backlog row CONV-B02 (b).

- **A run whose driver is gone now reads `dead` instead of `running` forever.** The ledger
  records only completions, so `convoy_status` derived `running` from the *absence* of a
  terminal line — which is precisely what a hard-killed driver leaves behind. Two runs on
  disk (9 spawns, about $47) have no terminal record at all and reported `running`
  indefinitely, and every driver death in the last campaign was diagnosed by hand with an
  OS process query.

  The fact was already on disk and unused: a run takes the workspace lock before its first
  ledger line and holds it to the end, and that lock has always recorded its owner's pid.
  `convoy status` and `convoy_status` now accept a `--workspace` / `workspace` argument and
  read it — nothing else, nothing written — so a run with ledger lines, no `run_complete`,
  and a lock naming a process that no longer exists is reported `dead`, with a `message`
  naming the recovery. The terminal fields stay `null`, because `dead` is the absence of an
  outcome rather than one of them, and the economy is final rather than partial.

  Deliberately one-sided: `dead` is claimed only on the positive evidence of a lock whose
  owner is gone. No lock, or no `workspace` argument, reads `running` exactly as before —
  the commonest way to see no lock is asking from the wrong directory, and a false `dead`
  would send an operator to restart a run that is still spending
  (`interface/workspace_lock.py`, `interface/proc.py`, `interface/run_summary.py`,
  `interface/cli.py`, `interface/mcp/server.py`). **(consumer-affecting: `state` gains the
  value `dead`; a consumer branching on `running` / `finished` / `unknown` must add it
  rather than fall through)** Serves backlog row CONV-B02 (a).

- **A spawn that runs close to its cap now says so, while there is still a run to save.**
  `spawn_complete` carries two new fields: `budget_cap_usd`, the ceiling that spawn ran
  under, and `budget_nearing`, true once the spend reaches 90% of it. The same moment is
  narrated on stderr as a `near cap` line, so the operator watching a long run hears it
  without tailing the JSONL.

  The hard cap is deliberately untouched — a spawn that busts it is still truncated and
  the PR still halts, which is the whole feature. What moves is when the ceiling becomes
  visible. Until now the halt was the first thing in the record that mentioned a cap at
  all, and by then the series was already forfeit: two of ten terminal runs on disk halted
  on overshoots of 0.3% and 0.4%, skipping five downstream PRs between them and discarding
  the truncated spawn's uncommitted work. The workaround that got reached for was raising
  the cap for every PR in a wave, which weakens the ceiling for every cheap PR — the
  opposite of what the cap is for. A signal on the spawn *before* the busting one is the
  cheaper half of that fix (`core/telemetry.py`, `interface/drivers/headless.py`,
  `interface/reporter.py`). **(consumer-affecting: two new telemetry fields)** Serves
  backlog row CONV-B01.

- **An `asset` nothing will ever read is now said out loud.** `[[checks]].asset` is consumed
  in exactly one place — the fail-closed isolation guard, which returns early unless the
  check is **both** blocking and independent. Anywhere else the field is accepted by the
  parser, written back by `dump_series`, and read by nothing: an author who declares an
  out-of-tree oracle on a non-blocking or non-independent check has written down an
  intention convoy silently does not act on, and the isolation they believe they bought is
  not being verified.

  Pre-flight now emits an advisory naming **which flag is missing** — `not independent`,
  `not blocking`, or `neither blocking nor independent` — since which one to set is the
  whole actionable content. It is advice, not a problem: the field changes no behaviour, the
  check still runs and still reports, so refusing the run over it would be the paternalism
  the ungated-PR advisory deliberately avoids.

  Second producer on the advisory channel, and the first one added since that channel
  started reaching the run path — so unlike the first, this one is visible on the run
  itself, not only on `convoy validate`. It is appended after the ungated-PR remark, so a
  consumer that has been reading `advisories[0]` since 0.3.0 still finds that one there
  (`core/preflight.py`, `interface/preflight_probe.py`). Serves backlog row T26a.

- **A visual identity.** `assets/` now carries the brand kit — mark, wordmark, lockup,
  README hero, and social-preview card, in light and dark — as self-contained SVGs:
  every shape is a drawn path, so nothing depends on an installed font or a network
  fetch. Tokens, embedding, and usage rules live in `assets/README.md`.

### Changed

- **`--fresh` / `reset=true` now restores the tree, not just the branches.** There were two
  destructive paths with overlapping names and a gap between them. `--fresh` touched branches
  only, while by convoy's own documentation a `budget` or `infrastructure` halt returns
  *before* the truncated spawn's work is committed — so it leaves exactly the uncommitted
  changes and untracked files `--fresh` could not remove, and that could abort its own
  checkout. The documented recovery was therefore "run `clean` by hand, then run `--fresh`",
  which means the flag did not do what its name implies in the case that most needs it.
  Budget halts were two of ten terminal runs on disk, so that is the common path.

  `--fresh` now performs `convoy clean`'s tree-restoring steps first — discard uncommitted
  changes to tracked files, delete untracked files and directories — and then deletes the
  branches as before. One destructive path, one mental model. `convoy clean` keeps its own
  job, which `--fresh` cannot do: restoring a workspace **without** starting a run, so it
  takes no lock, pays for no seat probe, and closes the killed run's ledger entry. With the
  flag off, nothing in the tree is touched and a leftover branch fails loud exactly as
  before (`interface/run_service.py`). **(consumer-affecting: `--fresh` / `reset=true` is
  more destructive than it was — it now discards uncommitted work in the workspace)** Serves
  backlog row CONV-B31.

- **The shipped documents no longer contradict the shipped engine, and a test now fails
  when they do.** Corrected: the manual's claim that "there is no resume — a halted run does
  not check-point-and-continue" (`--resume` shipped in 0.4.0 and was documented 300 lines
  above it) and that a re-run "re-spends it in full"; the §Cost & latency claim that
  `convoy_run` is synchronous and cannot be polled (false since `convoy_status` in 0.5.0 and
  `detach` in 0.6.0); the absence of `convoy clean` from the manual entirely, which cost two
  operators a hand-deleted branch that `--resume` already deletes; "two tools" in the MCP
  server docstring and in `docs/design/03-serving.md` while three are registered;
  `marketplace.json` advertising only `convoy_run` and `convoy_init`, so `convoy_status`
  shipped unadvertised for three releases; and `docs/design/00-overview.md` §7's claim that
  convoy's CI gate includes an independent check over convoy itself, which `ci.yml` has
  never had.

  The mechanism is `tests/test_doc_claims.py`, in the shape of `test_versions_are_locked`:
  every registered MCP tool name appears where the tools are listed, every CLI verb appears
  where the verbs are listed, every `convoy_run` argument is documented in the manual, and a
  stated tool count matches the registered one. Deliberately narrow — it pins the claims
  that have actually drifted and reads no prose for meaning — and it carries a non-vacuity
  guard, since the whole module is a set difference against two registries and would pass
  silently if either stopped answering. This is the third occurrence of the class and the
  first two fixes were both prose, which is the escalation trigger; `AGENTS.md` already
  carried the right rule, and what was missing was something that fails. Recorded in
  `docs/GUARDRAILS.md` with its enforcer. Serves backlog row CONV-B04.

- **A spawn the agent CLI refuses is no longer scored as a clean result with zero economy.**
  `_classify` matched the CLI's prose on stderr and returned `'ok'` for any non-success spawn
  carrying no auth, usage or retry signature. So a spawn refused at argument parse — a flag
  renamed upstream, a value dropped from a choice list — was recorded as a clean task result
  with $0 economy, and the seat probe, which blocks only on `'infrastructure'`, waved it
  through. The operator then met a `blocked` run with $0 spend and no diagnosis.

  The CLI's structured signals are now preferred over its prose wherever one exists. A
  nonzero exit with **no `result` event at all** is `infrastructure`: the CLI never got as
  far as running the task, and it says so in the `diagnosis`. And the `result` subtypes
  convoy has a decision for are named in one table, with a non-success spawn carrying
  anything else classified `infrastructure` rather than scored — an unrecognised error name
  is a reason convoy does not understand, and "clean task result" is the one guess that is
  wrong silently. When the CLI ships a new subtype the fix is to record a decision for it,
  which a test now forces. Matching a vendor CLI's prose is a permanent tax with a silent
  failure mode; this pays less of it (`interface/headless_spawn.py`). Serves backlog row
  CONV-B07.

- **`effort` is validated at load, and recorded on every spawn line.** It was an
  unvalidated free-form string. Verified against the installed agent CLI: an unknown
  `--effort` value prints a warning on stderr, then runs at the CLI's own default and exits
  `0`. So a typo produced a run whose series file and whose ledger both claimed a level the
  spawn never used — silent, undetectable downstream, and corrupting exactly the comparison
  the ledger exists to support. `effort` now gets the allow-list treatment `permission_mode`
  already had (`low`, `medium`, `high`, `xhigh`, `max`), on `[governance]` and on a per-PR
  override alike, and the resolved value is written on each `spawn_complete` line as
  `effort` so a divergence is at least visible after the fact.

  `PERMISSION_MODES` is refreshed against the same CLI in the same change: it accepts
  `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk` and `plan`, plus the
  legacy `default`. convoy's four-value list was rejecting three modes the CLI supports
  (`core/spec.py`, `core/telemetry.py`, `interface/drivers/headless.py`).
  **(consumer-affecting: a new `effort` telemetry field; `[governance].effort` and
  `[[prs]].effort` are now allow-listed, so a series carrying an unknown level — which
  never ran at that level anyway — now fails pre-flight instead of running silently
  mis-labelled)** Serves backlog row CONV-B06.

- **A failing check's `detail` is now chosen by content rather than by stream, and cut at a
  line boundary.** `_red_detail` was `stderr.strip() or stdout.strip()`, so *any* content on
  stderr meant stdout was never read at all. The case that proves it: a subset-scoped pytest
  run whose coverage-floor failure (`Required test coverage of 80% not reached`) went to
  stdout while stderr held only a launcher warning — the real answer was not truncated, it
  was discarded. `detail` is also what the bounded fix loop re-briefs the repair spawn with,
  so a discarded answer aims a paid spawn at a non-problem.

  A red now carries a bounded, labelled tail of **each** stream that said anything, split by
  one budget so neither can crowd the other out and a short stream donates its unused share
  to a long one. The bound is applied at a **line** boundary rather than a character count:
  a tail that begins mid-word reads as though the fragment were the failure, observed twice
  in production (a detail opening inside an unrelated xfail reason, and one inside a
  structured log line). Any cut is marked with a leading `...`, so a reader — and the fix
  spawn — can tell a tail from the start of the output.

  This is the third fix at this layer. The first two removed a then-known pollutant; this
  one changes how the detail is *selected*, which is the thing that kept recurring.
  `gate_complete.checks[].detail` is free-form prose and stays a string, so
  `schema_version` does not move — but a consumer that parses it will see the new shape
  (`interface/gate_runner.py`). Serves backlog row CONV-B03.

- **The release-tag workflow now gates the release page too.** No behaviour change to
  convoy; this is repo discipline, and a follow-up to T24a's own argument. Mechanizing the
  tag left its sibling artifact unmechanized: every version from `0.2.0` through `0.6.0`
  carried a tag and **no GitHub release**, so the repository's front page advertised `0.1.2`
  for six versions while the tags said otherwise. The six were backfilled from their
  `CHANGELOG.md` sections.

  The workflow checks the two **separately** rather than treating one as evidence of the
  other, because a tag with no release page is precisely the state those five versions sat
  in. `CONTRIBUTING.md` gains publishing the release as step 4, and names which artifact
  carries which weight: the tag is what the marketplace serves, the release is what the
  front page advertises.

- **The README opens with the front door.** Hero banner and badge row first, the pitch
  in one paragraph, and the quick start — install, scaffold, validate, run — within the
  first screenful, ahead of the concept walkthrough; the reference sections are
  unchanged in substance, and the docs links consolidate under one Documentation
  heading. Also fixes the plugin-install note that still counted two MCP tools while
  the agent-surface section on the same page listed three.

## [0.7.0] - 2026-07-25

### Fixed

- **A pre-flight advisory now reaches the run that provokes it.** *(consumer-affecting: a
  new `advisories` field on the `run_start` telemetry event, and a new `advisories` key on
  the run envelope both surfaces return.)* `preflight` returns `problems` **and**
  `advisories`, but the run path kept only the problems, so the only things that ever
  surfaced an advisory were `convoy validate` and `convoy_run(dry_run=true)`. ADR-0008's
  ungated-PR advisory therefore said nothing on the run that actually integrated the
  unverified PR — its stated rationale, "the advisory makes the consequence visible without
  taking the decision", held only for an operator who happened to validate first, which is
  not the operator with the problem.

  Advisories now ride the **`run_start`** line, the same way `halt` rides `run_complete`
  rather than being threaded through `RunOutcome`: the fact stays reconstructible from the
  ledger alone, so one mechanism serves the CLI reporter (a line under the run header), the
  run envelope both surfaces return, and `convoy_status` — which reports a run this process
  never started, and so could not have pre-flighted it. It also makes the channel's firing
  rate measurable for the first time, which matters for any future producer whose
  calibration would need revisiting on evidence.

  `AdvisoryLine` is telemetry's own nested record, like `GateCheckLine` and `HaltDetail`, so
  the wire model stays independent of the pre-flight model — but it serializes to the same
  `{kind, where, message}` object the dry-run envelope already returns, because meeting one
  idea in two shapes is a cost paid by every consumer. The envelope key is always present
  and empty when there is nothing to say, matching the guarantee dry-run already gave.

  Advice still never becomes failure: only `problems` gates a run, and a test pins that
  carrying advisories did not change it (`core/telemetry.py`, `core/preflight.py`,
  `interface/reporter.py`, `interface/drivers/headless.py`, `interface/run_service.py`,
  `interface/run_summary.py`). Serves backlog row T25a.

### Changed

- **A dead seat now says what is wrong before it says everything else.** The seat probe's
  pre-flight `Problem` carried a 500-character tail of the CLI's own output — newline-
  delimited JSON plus stderr — so an expired login read as a wall of noise with the one
  actionable sentence buried somewhere inside it, if it survived the cut at all. Messages
  now lead with the diagnosis and keep the stream behind it:

  ```
  seat probe failed for model 'claude-haiku-4-5': Invalid API key · Please run /login
  [raw tail: {"type":"result","subtype":"error",...]
  ```

  The text was never missing, only unextracted: the spawn adapter already decides the
  classification by reading a specific channel — the CLI's stderr, the terminal `result`
  event's text, or its `subtype` — and then threw that knowledge away into a concatenated
  `output`. `SpawnResult` gains a **`diagnosis`** field carrying it, and the classification
  and the diagnosis are now produced by one function, so the verdict and its evidence
  cannot drift: whichever channel decided the verdict is the one quoted. A timeout states
  itself (`no result within the 120s timeout`) rather than quoting whatever the CLI was
  mid-sentence about when it was killed.

  Two properties are load-bearing. The diagnosis is the **head** of the deciding text, not
  the tail, because a diagnosis leads with the diagnosis. And its whitespace is collapsed:
  the destination is a one-line message — `format_problems` renders one problem per line —
  so an embedded newline would silently break that layout for every reader downstream.

  Strictly additive for the reader: an empty diagnosis falls back to the tail alone, which
  is exactly the previous behaviour, so this can inform but never take away. Not
  consumer-affecting — `SpawnResult` is not serialized (`_record_spawn` writes named fields)
  and a `Problem` message is prose, not a keyed protocol (`interface/spawn.py`,
  `interface/headless_spawn.py`, `interface/seat_probe.py`). Serves backlog row T21a.

- **The release checklist's two unmechanized steps now have mechanisms.** No behaviour
  change to convoy itself; this is repo discipline. `test_versions_are_locked` gated the
  three hand-edited version fields agreeing, and that half always held — the halves that
  failed were the ones nothing checked.

  **The lockfile.** `uv.lock` is a fourth place the version lives, named nowhere in the
  documented cut, and it recorded `convoy-engine 0.1.1` through the whole of `0.2.0`. CI
  now runs **`uv lock --check`** before any step that would rewrite it, and `AGENTS.md`
  lists it first among the gates with the reason the order is load-bearing: `--check`
  reports a stale lockfile, while `uv sync` and every later `uv run` silently repair one.
  That is also why this is not a test — an assertion in `test_versions_are_locked` was
  written and then deliberately removed, because `uv run` re-locks before pytest reads the
  file, so it could never have gone red. A test that cannot fail is worse than no test.

  **The tag.** The marketplace serves tags, so an untagged release is invisible to every
  installed consumer however correct the merge was: `0.2.0` was bumped, changelogged and
  merged while consumers went on being served `0.1.2` for ten days. A new **`release-tag`**
  workflow checks daily that `main`'s `pyproject.toml` version has a matching `v<version>`
  tag. Scheduled (plus `workflow_dispatch`) rather than push-triggered on purpose: the tag
  is created *after* the release PR merges, so a push gate would fail every release by
  construction and leave that commit permanently red even once tagged — an alarm that is
  always wrong at first is one people learn to ignore. A scheduled run re-evaluates, so it
  clears itself.

  `CONTRIBUTING.md` now names four version locations rather than three, says to tag the
  release PR's **merge commit** rather than `main`'s tip, and states why the tag is the
  step that matters. Serves backlog row T24a — the second occurrence of this family, the
  first having been answered with documentation, which is exactly why it recurred.

## [0.6.0] - 2026-07-25

### Added

- **`convoy_run(detach=true)` — start a run and get a handle back at once.**
  *(consumer-affecting: a new MCP tool argument, a new `outcome` value `started`, a new
  `--run-id` CLI flag, and a new `problems[].kind` value `run_id`.)* `convoy_run` blocked
  for the whole series — minutes to hours — with no job handle and no progress stream, so
  the only way an agent could start a long run was to hold the call open for it.
  `detach=true` returns `{ok: true, outcome: "started", state: "running", run_id, pid,
  telemetry_path, result_path, log_path, next}`: a handle, not a result. `ok` reports the
  launch, since the run has no verdict yet, and `state` uses `convoy_status`' vocabulary so
  one branch handles both envelopes.

  The child is convoy's own CLI, started as `sys.executable -m convoy run --run-id <id>
  --json` (a new `convoy/__main__.py`, so the launcher never has to guess where the console
  script installed). One run path stays one run path. Three consequences:

  - **The parent pins the run id.** A handle the caller cannot poll by is not a handle, and
    the child cannot be asked afterwards what id it chose — hence **`--run-id`**, also
    useful to any harness that must know the id up front. An id the ledger already holds
    lines for is refused (`kind: "run_id"`): every fold selects by `run_id`, so reusing one
    would sum two runs' economies into a single envelope, wrong in a way nothing downstream
    can detect.
  - **The child records its own verdict.** Under `--json` its stdout is exactly one
    envelope on every path, so `result_path` holds the answer even for a run that died
    before the engine wrote a ledger line. `convoy_status` now reads that file when the
    ledger holds nothing under the id — otherwise a detached run that hit a busy workspace
    or an expired seat would report `running` forever. The ledger wins whenever it has
    anything; a half-written file does not parse and is treated as absent.
  - **The free pre-flight still runs in the calling process**, so a malformed series is
    refused immediately: detaching is about not waiting for the run, not deferring what is
    knowable now. `dry_run` takes precedence over `detach` — a pre-flight is free and
    instant, so there is nothing to detach.

  Detachment is `start_new_session` on POSIX and `DETACHED_PROCESS |
  CREATE_NEW_PROCESS_GROUP` on Windows. Neither escapes a **job object**: a host confining
  its children to a kill-on-close job still takes the run down when it exits. Convoy does
  not attempt `CREATE_BREAKAWAY_FROM_JOB` — that limit is usually deliberate host policy,
  and breaking out of it silently would be worse than honouring it; the run then stops
  advancing, which is what `convoy_status` reports (`interface/detached.py`,
  `interface/run_service.py`, `interface/run_summary.py`, `interface/mcp/server.py`,
  `interface/cli.py`). Completes backlog row T14b's cluster as row T14c.

### Fixed

- **The skill and README documented two MCP tools; there are three.** `convoy_status`
  shipped in 0.5.0 and reached neither, so the agent-facing manual described a surface
  without the one tool that makes a long run followable. Both now list all three, and the
  skill documents `convoy_status`' arguments and its `state` field alongside the rest of
  the envelope. The skill's `problems[].kind` list was also three values short (`resume`,
  `run_id`, `seat`).

### Changed

- **The commit convoy sweeps after each spawn now names the work, not just the PR id.** The
  driver commits whatever an implementation or fix spawn left uncommitted — a no-op when the
  agent committed properly — so that message is the message of record in the integration
  branch's history. It was the bare `pr.id`, which made `git log --oneline` a column of
  opaque identifiers, and the id is also the branch name: the one thing a reader could
  already get elsewhere. Subjects now read `pr-3: Wire the queue consumer` and
  `pr-3-fix-1: Wire the queue consumer`.

  A `[[prs]]` entry carries no `title`, so the summary is the prompt's own opening line —
  the closest thing to a human title the series holds, and free, since the driver has the
  brief in hand at that point. Leading `#` marks are stripped for a prompt written as
  markdown. An opening line with no alphanumeric character (a `---` frontmatter fence, a
  code fence) is punctuation rather than a title and falls back to the bare id, as does an
  empty prompt — so this never invents a subject where the prompt offers none. A long line
  is cut at a word boundary to keep the whole subject inside 72 columns rather than dropped:
  convoy's own starter prompt opens with an 85-character sentence. A fix commit takes the
  PR's brief, not the fix brief, so both name the same work and the `-fix-N` suffix says
  which is which.

  Not consumer-affecting: no new flag, field, exit code, telemetry value or `series.toml`
  key. The PR id remains the subject's prefix, so anything matching on it by prefix is
  unaffected — only an exact-equality match on the whole subject would see the change
  (`interface/drivers/headless.py`). Serves backlog row T4a.

- **A git failure now names the command that failed.** `GitError` carried git's stderr and
  nothing else, so a message like `fatal: pathspec did not match any file(s) known to git`
  arrived with no indication of which invocation asked — and convoy shells a dozen of them
  per PR (branch setup, staging, the per-PR commit, integration). The command is the half a
  reader cannot recover from the text; git never repeats it. Messages now read
  `git checkout -b pr-3: fatal: a branch named 'pr-3' already exists`.

  Enriched at the `_run_checked` choke point, so every call site gains it at once rather
  than each wrapper prepending its own prefix. The hermetic `-c` flags convoy adds to every
  command are left out — including them would bury the subcommand in constant noise, which
  is the burial this message exists to undo — and an argument carrying whitespace is quoted,
  so a commit message cannot be read as further operands. When git exits nonzero having
  written nothing to stderr the exit code stands in; that path is real rather than
  defensive, since `git commit` reports "nothing to commit" on *stdout*, which used to
  produce a `GitError` whose message was the empty string. `error_kind` is unchanged
  (`git`), and no consumer keys on the message text (`interface/git.py`). Serves backlog
  row T15a.

## [0.5.0] - 2026-07-25

### Added

- **`convoy status` / `convoy_status` — ask a run how it is doing, including one still in
  progress.** *(consumer-affecting: a new CLI verb, a new MCP tool, and a new `state` key
  on the run envelope both surfaces return.)* `convoy_run` blocks for the whole series and
  the documented pattern for a long run is the CLI in a background shell — but nothing
  could then ask that run anything. Status reads only the append-only ledger, so it reports
  on a run **this process never started**, spends nothing, holds no state between calls,
  and never touches the workspace. Polling is cheap and safe.

  The envelope gains **`state`**, the field to branch on first:
  - `running` — no `run_complete` line yet, so `outcome` / `integrated` / `exit_code` are
    `null` and `economy` is a partial running total (what it has spent so far).
  - `finished` — the terminal fields are meaningful, exactly as from `convoy_run`,
    `halt` included.
  - `unknown` — nothing recorded under that id. Not an error: a run that has not written
    its first line yet is a legitimate thing to observe.

  A finished run's outcome is **rebuilt from the ledger**, not from a live `RunOutcome`:
  `run_complete` carries `outcome` and `integrated`, and the exit code follows from
  `outcome` by the published mapping in `docs/design/02-formats.md`. The absence of that
  line is itself the "still running" signal, which is what lets this work with no
  server-side state. `run_id` defaults to the most recent run in the ledger — run ids sort
  lexicographically by start time by construction, which is what makes "the latest run"
  answerable from a ledger that accumulates many (`interface/run_summary.py`,
  `interface/cli.py`, `interface/mcp/server.py`). Serves the polling half of backlog row
  T14b; the detached-launch half is now tracked separately as T14c.

- **A halted run now says where and why it stopped.** *(consumer-affecting: a new
  `classification` field on every `spawn_complete` line, a new `halt` object on
  `run_complete`, and a new `halt` key in the run envelope both surfaces return.)* The
  terminal record carried only `run_id` / `outcome` / `integrated`, so the first question
  a halt raises — which PR, in which phase, and how close to which cap — meant hand-reading
  the whole ledger. The cap itself was recorded nowhere at all.

  `run_complete` now carries **`halt`**: `null` on a clean run, else
  `{pr_id, phase, role, spend_usd, cap_usd}`. `role` is the spawn role that hit it
  (`implementation` / `fix`) or `gate` when the bounded fix loop was exhausted — a repair
  exhausting its own smaller ceiling is a different diagnosis from the implementation
  doing so, and the fix role's cap is what gets reported in that case. `spend_usd` /
  `cap_usd` are populated **only** for a `budget` outcome; they stay `null` for `blocked`
  and `infrastructure`, because naming a ceiling that did not cause the halt would point
  the reader at the wrong fix.

  Each `spawn_complete` line also carries **`classification`** (`ok` / `infrastructure` /
  `budget`) — the adapter verdict that drove the run's control flow all along. Without it
  a consumer had to infer the cause from `exit_code` plus the shape of `output_tail`, an
  inference that is wrong exactly when it matters, since a budget cut and an auth failure
  can both exit `1`.

  The envelope reads `halt` from the `run_complete` line rather than threading it through
  `RunOutcome`, keeping `RunOutcome` a control-flow value and the envelope reconstructible
  from the ledger alone (`core/telemetry.py`, `interface/drivers/headless.py`,
  `interface/run_summary.py`). Serves backlog row T12b.

- **`convoy run --json` — the run summary on stdout, as one JSON object.**
  *(consumer-affecting: new CLI flag, and stdout gains structured output on a verb that
  previously wrote nothing there.)* The folded envelope — outcome, exit code, economy
  totals, the per-PR view, and the `telemetry_path` holding the full trace — existed only
  on the MCP surface, so every CLI-driven measurement harness re-implemented the
  per-spawn fold over the raw `spawns.jsonl` itself. Off by default, so stdout stays
  empty for a caller that only reads the exit code, and progress narration stays on
  stderr either way. The exit code is unchanged: `--json` adds output, it does not
  replace the contract.

  Under `--json`, stdout carries exactly one JSON object **on every path** — including a
  run that could not start, which returns the same `outcome: "usage"` shape (with
  `problems`, or `error` plus `error_kind`) the MCP tool returns. A machine consumer needs
  the failure case to be parseable most of all; prose on stderr would force it to
  special-case exactly what it is trying to classify.

  This required lifting `summarize_run` and the `error_kind` classifier out of
  `interface/mcp/server.py` into a shared `interface/run_summary.py`. They were
  surface-bound by accident, not by coupling — one implementation is what keeps the two
  surfaces from reporting different totals for the same run, and there is a test asserting
  the CLI envelope equals the module's for one ledger. No behaviour change to the MCP tool
  (`interface/cli.py`, `interface/run_summary.py`, `interface/mcp/server.py`). Serves
  backlog row T20a.


### Fixed

- **A gate check's `detail` no longer opens with a warning convoy itself provoked.**
  Checks run in the scored workspace, which is not the environment convoy was launched
  from, so an inherited `VIRTUAL_ENV` pointing elsewhere makes a Python launcher announce
  an environment mismatch on stderr before the check has done anything. That mattered more
  than it looks: `_red_detail` prefers stderr, so the warning became the *first* thing in
  `detail` — and `detail` is exactly what the bounded fix loop re-briefs the repair spawn
  with, so a repair could be aimed at a non-problem while the real failure sat further
  down. Checks now run under a sanitized environment (`gate_env`) with `VIRTUAL_ENV`,
  `VIRTUAL_ENV_PROMPT` and `UV_PROJECT` removed; everything else is inherited unchanged,
  since a check legitimately needs `PATH` and the repo's own tooling variables. Stripping
  at the source beats filtering the text downstream, which would rot with every launcher
  release. Same posture as `_ENV_STRIP` in `headless_spawn` — that one keeps billing and
  routing overrides out of a scored spawn; this is its check-environment counterpart
  (`interface/gate_runner.py`). Serves backlog row T13a.

## [0.4.0] - 2026-07-25

### Added

- **`convoy run --resume` / `convoy_run(resume=true)` — continue a halted run instead of
  paying for it twice.** *(consumer-affecting: a new CLI flag and MCP tool argument, a new
  `resume` pre-flight problem `kind`, and a new `pr_skipped.reason` value — `already
  integrated before this resume` — that a consumer folding a resumed run must distinguish
  from the halt reasons, because "done" and "never ran" are opposite outcomes.)*

  After any halt the integration branch provably retains every green merge, so the work is
  already on disk; re-running re-spawned it anyway. Measured against this corpus,
  implementation spawns run ~$0.20–0.90 each, so a 4-PR series halting at PR4 discarded
  roughly $0.6–2.7 of verified work per attempt — and an agent-CLI auth session that
  expires mid-run makes that halt class recur by construction on any long series, not just
  on a git flake.

  `--resume` checks out the existing integration branch instead of creating one, skips
  every PR whose work it already contains, and re-attempts the rest. **Containment alone
  is the wrong test**: a PR branch whose implementation committed nothing points at the
  *same commit* as the integration branch, which `merge-base --is-ancestor` reports as
  contained — skipping it would silently drop a PR that never landed and still report
  `completed`. Because the driver always integrates with `merge --no-ff`, a genuinely
  merged branch is a **strict** ancestor, and that is the signal (`Git.is_merged_into`). A
  PR branch carrying unmerged commits is a failed attempt: it is deleted and re-attempted
  from the current integration state rather than built on.

  Two incoherent requests are rejected in pre-flight, before the lock, the seat probe, or
  any git mutation: `--resume` with `--fresh` (fresh deletes the branch resume continues
  from), and `--resume` with no integration branch (falling back to a full run would be
  friendlier but far more expensive when the real cause is a wrong workspace). A first run
  takes no flag (`interface/drivers/headless.py`, `interface/git.py`, `interface/cli.py`,
  `interface/run_service.py`, `interface/mcp/server.py`). Serves backlog row T11a.

- **`convoy clean <series.toml>` — a destructive recovery verb for a halted or killed
  run.** In order: discard uncommitted changes to tracked files, delete untracked files
  and directories (ignored files are kept — a local venv survives), check out the base
  branch, delete the series' integration and PR branches, and remove a stale run lock.
  `--dry-run` / `-n` prints exactly what that means for this workspace and changes
  nothing; the preview is built from git's stable porcelain status rather than parsing
  `git clean`'s prose, so it reads the same under any locale.

  This is deliberately not `run --fresh`. `--fresh` acquires the workspace lock and pays
  for a seat probe *before* it resets anything, so it cannot clear a lock left by a
  hard-killed run — the exact situation recovery is needed in. `clean` starts no run: no
  lock, no probe, no spend. Recovering by hand was otherwise the only option, and one
  campaign needed it five times (`interface/cli.py`, `interface/git.py`
  `discard_changes` / `clean_untracked` / `status_porcelain` / `branch_exists`,
  `interface/workspace_lock.py` `remove_stale_lock` / `lock_path`). Serves backlog row
  T10a.

- **`convoy run` / `convoy validate` take `--workspace DIR` (`-w`), defaulting to the
  current directory.** The workspace was implicitly the process working directory, which
  is not discoverable from `--help` and does not survive being run from anywhere else —
  four separate reports across four campaigns hit it. The default is unchanged, so every
  existing invocation behaves identically; the flag makes the coupling explicit and lets
  either verb target a tree the shell is not sitting in, mirroring the `workspace`
  argument the MCP tool always took explicitly. A path that is not an existing directory
  is now a located usage error instead of a confusing git or filesystem failure later
  (`interface/cli.py`). Serves backlog row T16a.

## [0.3.0] - 2026-07-25

### Added

- **Phase-scoped `[[checks]]` — a check may declare the PR phases it gates.**
  *(consumer-affecting: a new optional series.toml key `[[checks]].phases`, and a new
  `phases` pre-flight problem `kind` a caller may branch on. An older engine rejects a
  series that sets the key outright.)* The gate ran the whole check tuple after every PR,
  so an **incremental** series was unrunnable: if PR1 lands a core slice and PR2–PR4
  extend it, the full suite is red until the last PR and PR1 cannot pass its own gate.
  That forced every real series into one fat PR or per-PR full-suite green, which left
  `depends_on` — the reason the engine walks a DAG at all — with no workable incremental
  use case.

  A check with no `phases` gates every PR, so a series that scopes nothing is
  bit-for-bit unchanged. A check that names `phases` gates only the PRs whose
  `[[prs]].phase` is among them. Scoping decides *which* checks run and nothing else:
  whatever is selected is judged under the existing rules, a blocking red still blocks,
  and a PR's checks resolve once so the fix re-gate is judged by exactly the checks that
  failed it. `[[prs]].phase` — parsed and serialized since v1 but read by nothing — is
  now load-bearing. A `phases` tag no PR declares is a pre-flight problem, because a typo
  would silently reduce the check to gating nothing, and a check that never runs is worse
  than a missing one (ADR-0008; `core/spec.py`, `core/gate.py`, `core/preflight.py`,
  `interface/drivers/headless.py`, `docs/design/01-gate.md`, `02-formats.md`,
  `skills/convoy/SKILL.md`).

- **A non-blocking advisory channel in pre-flight.** *(consumer-affecting: adds an
  `advisories` list to the `convoy_run(dry_run=true)` result.)* Phase scoping makes it
  possible for a PR to end up with no blocking check, so it integrates unverified. That
  is a legitimate authoring choice (a docs-only PR), so it does not block the run — but
  it is silent and expensive to discover afterwards. Pre-flight had nowhere to put a
  non-fatal remark: every `Problem` is fatal and both surfaces treat a non-empty list as
  failure. Pre-flight now returns a `PreflightReport` carrying `problems` and
  `advisories` side by side; only `problems` decides runnability. `Advisory` is a
  distinct type rather than a severity flag on `Problem`, so no surface can turn advice
  into a failure — or lose a failure among advice — by accident.

  **`convoy validate` can now write to stderr and still exit `0`**: a caller that treated
  any stderr output as failure must key on the exit code instead. On the MCP surface
  `advisories` is always present (empty when there is nothing to say) and never affects
  `ok` or `outcome` (`core/preflight.py`, `interface/preflight_probe.py`,
  `interface/cli.py`, `interface/mcp/server.py`, `interface/run_service.py`).

### Fixed

- **`docs/design/03-serving.md` is now actually in the repository.** Six references across
  five tracked files point at it — the 0.1.2 notes below list it as added, `AGENTS.md`
  puts it in the canonical read order, `docs/README.md` maps it, `docs/adr/0001` cites it,
  and `00-overview.md` links it twice — but the file was never committed on any branch and
  is not ignored, so every clone at 0.1.2 and 0.2.0 carries six dangling references to a
  design doc it does not have. Committed, and resynced with 0.2.0
  in the same pass: the seat probe covers **every distinct model** the run can spawn on
  (not one), with the `kind='seat'` problem located at the section that declared the
  failing model and probing stopping at the first dead one; and the result envelope's
  per-PR view carries **`effective_model`**.

### Changed

- **The `independent` gate lane now cites convoy's own measurement**
  (`docs/design/01-gate.md`, `skills/convoy/SKILL.md`). The doc previously rested on an
  external study. An in-house blind-implementer trial (the implementer sees only the spec;
  a held-out acceptance suite it cannot reach is the gate) corroborates every existing
  claim — the lane is bounded, opt-in, and **null at the strong/default tier** — and adds
  the weak-tier magnitude (gate red 3/3, bounded fix loop recovered 3/3, three `fix`-role
  spawns in the ledger, against a no-gate control that shipped failing trees 3/3). It also
  makes explicit a usage condition the doc previously only implied: when the acceptance
  tests are visible in the workspace the gate is **redundant, not vacuous** — the
  implementer runs them and self-corrects — so the lane's correctness value requires a
  blind implementer. Three trials per cell: mechanism evidence, not an effect size.

## [0.2.0] - 2026-07-15

### Added

- **Optional per-PR `model` / `tier` / `effort` in `[[prs]]` — a PR's own governance,
  falling back to `[governance]`.** *(consumer-affecting: three new optional series.toml
  keys, and the spec parser no longer rejects them — a series may now vary the model per
  PR, so a consumer that relied on the parser rejecting these keys to hold every PR on one
  model must pin it itself; an older engine rejects a series that sets them outright.)* A
  `[[prs]]` table may set its own `model`, `tier`, and `effort`. Absent means the PR
  inherits `[governance]` — behaviour is bit-for-bit unchanged for a series that sets none
  of them. A PR that sets `model` **or** `tier` supplies both (its `(model, tier)` pair
  replaces the series pair, which is not consulted, so a series `model` never shadows a
  per-PR `tier`); both spawns of a PR — implementation and fix — resolve the same value.
  `[governance]` must still resolve a model even when every PR overrides it (it is the
  fallback and the audit baseline). The pre-flight now resolves every overriding PR's
  governance, so an unknown per-PR tier fails `convoy validate` instead of raising mid-run
  after earlier PRs already spent money. `budget` / `budgets` stay rejected per PR —
  budgets are per-role (`implementation`/`review`/`fix`), so a per-PR scalar has no role to
  bind to. (ADR-0007, supersedes ADR-0005; `core/spec.py`, `core/governance.py`,
  `core/preflight.py`, `interface/drivers/headless.py`, `docs/design/02-formats.md`,
  `skills/convoy/SKILL.md`.)

- **The per-PR model is in the run summary.** *(consumer-affecting: adds an
  `effective_model` field to each `prs[]` entry in the `convoy_run` result.)* The model a PR
  ran under was already on disk on every `spawn_complete` line, but the result envelope
  dropped it, so answering "which model ran this PR" meant hand-reading the raw trace.
  `prs[]` entries now carry **`effective_model`** — the model the PR's implementation spawn
  actually ran under, `null` for a PR that never spawned (skipped) — joinable against the
  per-PR `gate` already in the envelope, so "which model ran this PR, and did it gate green
  at attempt 0" is answerable from the result itself (`interface/mcp/server.py`).
  A PR's spawns normally share one model; where an implementation and a fix spawn diverge,
  the field reports the implementation spawn's — the spawn the gate judged — and the
  per-spawn breakdown stays in the trace at `telemetry_path`.

  The signal is asymmetric, and worth stating plainly: it can show that a model failed to
  clear the gate, never that a cheaper one would have sufficed.

### Changed

- **The seat probe now covers every distinct model the run can spawn on**, not just the
  `[governance]`-resolved one — one probe per distinct model (the series model plus any
  per-PR override), in first-PR-seen order, stopping at the first dead model. Not
  consumer-affecting: it adds no key, event, field, exit code, or `outcome`/`error_kind`
  value, and the `kind='seat'` pre-flight problem already exists. The only visible change
  is pre-flight cost and coverage — $0.05 per distinct model (usually 1-3) instead of a
  flat $0.05 — so a per-PR model the seat cannot access fails in pre-flight rather than at
  that PR after branches were staged (`core/governance.py`, `interface/seat_probe.py`,
  `interface/run_service.py`, `skills/convoy/SKILL.md`).

## [0.1.2] - 2026-07-09

### Added

- **Contributor and agent governance.** `AGENTS.md` is the canonical playbook for
  working on the repo (`CLAUDE.md` now redirects to it); `docs/GUARDRAILS.md`
  states the non-negotiable invariants, each naming its mechanical enforcer — with
  a new architecture test (`tests/test_architecture.py`) enforcing the
  core→interface import boundary; `CONTRIBUTING.md` adds setup, workflow, and the
  release discipline (a change is done only when a tagged release serves it);
  `docs/adr/` records the five founding decisions plus the feedback-tracking
  decision (ADR-0006); `docs/README.md` maps the docs; a PR template carries the
  checklist.
- **`docs/design/03-serving.md`** — design doc for the serving layer (run service,
  MCP stdio server and tools, result envelope, config isolation, plugin packaging,
  subprocess hygiene, CLI↔MCP parity), which postdated the founding docs.
- **`docs/backlog.md`** — the tracked improvement ledger fed by feedback triage.
  Raw feedback reports and triage passes are now local-only
  (`docs/feedback/.gitignore`); decisions and the buildable backlog are what
  history carries (ADR-0006).

- **Seat and infra halts are diagnosable and preflighted.** *(consumer-affecting: adds an
  `output_tail` field to `spawn_complete` lines and a `seat` pre-flight problem `kind` a
  caller may branch on.)* Two production runs halted on an expired seat with telemetry
  showing only `exit_code: 1, $0` — the operator had to re-run the spawn by hand to see
  `Not logged in`. Two changes close that:
  - `spawn_complete` lines now carry **`output_tail`** — the last 2 KB of the spawn's
    combined stdout+stderr, populated only on a non-`ok` classification (`''` on ok
    lines) — so the halt reason is on the telemetry line itself (`core/telemetry.py`,
    `interface/drivers/headless.py::_record_spawn`).
  - A real run now starts with a **seat probe**: one minimal, tool-less, budget-capped
    ($0.05, unmetered) spawn through the same credential-only config and resolved model
    the scored run will use, before the `--fresh` reset or any branch is staged. An
    `infrastructure` classification (expired seat, usage limit) or a CLI that cannot
    start raises a located `kind: "seat"` pre-flight problem and the run stops with zero
    side effects (`interface/seat_probe.py`, wired in `interface/run_service.py`;
    `dry_run` never spawns, probe included).
- **Optional per-check `repair_hint` in `[[checks]]` — the repo's own repair recipe,
  briefed to the fix spawn.** *(consumer-affecting: a new optional series.toml key an
  author may rely on — an older engine parses a series that sets it but silently ignores
  the hint.)* A check may declare a command or one-line instruction (e.g. its generated-
  artifact regeneration script); when THAT check goes red, the fix brief carries the hint
  verbatim under the failing check's line, so whether the repair lands no longer depends
  on the fix agent inferring the recipe from the failure text (`core/spec.py`,
  `interface/drivers/headless.py::_fix_brief`, `docs/design/02-formats.md`,
  `skills/convoy/SKILL.md`).
- **`convoy run --fresh` / `convoy_run(reset=true)` — opt-in workspace reset for a clean
  re-run.** Before staging, it checks out the base branch, deletes the integration branch and
  every PR branch the series names, and lets the run recreate them — so a completed or halted
  run can be re-run without the manual git surgery a leftover branch otherwise forces. Off by
  default: without it, a leftover branch still fails loud exactly as before (`interface/git.py`
  `Git.reset_to_base`, threaded through `interface/run_service.py`, `interface/cli.py`, and
  `interface/mcp/server.py`).
- **A workspace lock so concurrent runs fail loud instead of corrupting the tree.**
  *(consumer-affecting: adds a `busy` MCP `error_kind` value a caller may branch on.)* A run now
  holds an exclusive lock (`<workspace>/.git/convoy-run.lock`, out of the tracked tree) from
  after a clean pre-flight through the end of the run; a second `convoy run` against the same
  workspace raises `WorkspaceBusyError` (CLI: exit `usage`; MCP: `error_kind: "busy"`) rather
  than interleaving git operations. Released on both normal and error exit
  (`interface/workspace_lock.py`, wired in `interface/run_service.py`).

### Changed

- **README rewritten** for first contact: how a run works, install (plugin + CLI),
  a CLI quickstart, a trimmed real series exemplar, CLI reference, the MCP tool
  signatures (including the previously undocumented `reset` argument), telemetry,
  adoption notes, architecture, and development pointers.
- **`skills/convoy/SKILL.md` brought current and extended**: documents
  `convoy_run`'s `reset` argument and the `--fresh` re-run path (replacing the
  manual-surgery instructions) with the honest reset scope (branches only — a
  budget/infrastructure halt's uncommitted debris needs a hand clean), the `busy`
  `error_kind`, budget-calibration guidance (a `fix` budget scales with repair
  complexity, not the impl estimate), the supported long-run pattern (the MCP
  call blocks; use the CLI in a background shell), and a new "Adopting convoy in
  an existing project" section with the deliberate non-features.
- **Design docs resynced with shipped code**: `00-overview.md` repo-layout map
  regenerated (serving-layer modules were missing) and the spawn Protocol/impl
  split corrected; the `oracles/` committable-asset convention recorded as the
  resolution of the open independence-asset-home decision in `02-formats.md`
  (worked example updated), `00-overview.md`, and `01-gate.md`; series.toml keys
  added to the consumer-affecting enumeration in `02-formats.md` and this file's
  header, matching shipped practice.
- **`pyproject.toml` metadata**: license (Apache-2.0), authors, keywords,
  classifiers, and project URLs.
- **`pr_skipped.reason` no longer implies a dependency edge.** Wording changed from
  `upstream <id> halted (<cause>)` / `upstream <id> blocked` to
  `series halted at <id> (<cause>) before this PR started` — "upstream" read as a DAG
  edge, but the skip is sequence-positional: every PR after the halt is skipped,
  dependent or not. The field is documented free-form (`02-formats.md`); a consumer that
  grepped `upstream` should key on the parenthesised cause tag instead
  (`interface/drivers/headless.py`).

### Removed

- **`structlog` dropped as a runtime dependency.** It was declared but imported
  nowhere in `src/` — dead weight in every install. Removed from
  `pyproject.toml`; `uv.lock` re-resolved.

### Fixed

- **Two decode-boundary gaps at the serving layer.** A legacy-encoded (non-UTF-8)
  series file made `convoy_run` raise `UnicodeDecodeError` out of the tool call
  instead of returning the structured usage envelope (now `error_kind: "spec"`,
  matching the CLI path, which already handled it); and the scaffold's git
  children still decoded via the locale default, bypassing the
  `TEXT_ENCODING`/`TEXT_ERRORS` policy every other subprocess site follows
  (`interface/mcp/server.py`, `interface/scaffold.py`).

- **A Windows locale default can no longer crash or garble a run — UTF-8 is pinned at
  every text boundary.** Gate-check and git subprocess output, the driver's prompt read,
  and the CLI's series-file read all decoded via the locale default (cp1252 on Windows),
  so one agent-produced byte in `{0x81, 0x8D, 0x8F, 0x90, 0x9D}` raised
  `UnicodeDecodeError` and killed the run after its green PRs. Subprocess decoding now
  follows one policy — `TEXT_ENCODING`/`TEXT_ERRORS` (UTF-8, replace) in
  `interface/proc.py`, applied in `run_with_timeout` and `Git._run`; the prompt read pins
  UTF-8 with replacement (mid-series, degrade beats halt); the series read pins UTF-8
  strict and a legacy-encoded file exits as a usage error, not a traceback. Both entry
  points also reconfigure stdout/stderr to UTF-8-with-replacement
  (`interface/streams.py`), so convoy's own narration cannot raise `UnicodeEncodeError`
  on a cp1252 stream. The `PLW1514` (unspecified-encoding) lint rule is enabled to keep
  every future file-read site explicit; operators no longer need a standing
  `PYTHONUTF8=1`.
- **Spawn economy no longer under-reports turns to zero.** When the terminal
  `result` stream event omits or mistypes `num_turns`, the per-spawn economy now
  falls back to the assistant turns counted during the run rather than recording
  `0` — the assistant-turn fallback previously ran only when no `result` event
  arrived at all (`interface/headless_spawn.py`).
- **A budget-capped spawn is classified `budget`, not `infrastructure`, when its
  partial output mentions a usage phrase.** Classification is now explicitly
  ordered so the authoritative `error_max_budget_usd` subtype beats a weaker
  agent-authored result-text signal; the CLI's own stderr signature still takes
  precedence and overrides a budget cap (`interface/headless_spawn.py`).

## [0.1.1] - 2026-07-04

Fixes found by the 0.1.0 install verification (a blind-agent probe passed the docs, and
the smoke-call-through-the-installed-plugin step caught the blocker below).

### Fixed

- **MCP tools no longer hang the client when they shell out (the blocker).** Under a stdio
  MCP server, a `git` subprocess that inherited the server's JSON-RPC stdin — or left a
  Git-for-Windows background daemon (fsmonitor / auto-maintenance / auto-gc) holding an
  inherited pipe — kept `subprocess` from ever seeing EOF, so `convoy_init` completed its
  scaffold yet never returned its result, and a real `convoy_run` (which drives git and
  `claude -p`) would hang the same way. Every subprocess convoy spawns now runs with
  `stdin=subprocess.DEVNULL`, and every `git` invocation is passed
  `-c core.fsmonitor=false -c maintenance.auto=false -c gc.auto=0` to suppress those
  daemons (`interface/proc.py` `GIT_HERMETIC_FLAGS`, applied in `interface/git.py`,
  `interface/scaffold.py`, and `interface/proc.py::run_with_timeout`). A new integration
  test (`tests/test_mcp_stdio_integration.py`) drives the tools over a **real** stdio server
  subprocess and asserts they return — the unit tests call the coroutines directly and could
  not catch this.

### Changed

- **`[review].blocking` is now optional (default `false`).** It is reserved for an optional
  blocking LLM self-review the v1 headless driver does not run, so requiring it forced
  authors to set a field with no v1 effect (and read as contradicting `[[checks]].blocking`).
  The deterministic `[[checks]]` gate remains the sole merge arbiter (`core/spec.py`,
  `docs/design/02-formats.md`, `skills/convoy/SKILL.md`). Additive/loosening — existing
  series that set it still parse.
- **A could-not-start `convoy_run` result now carries an `error_kind`** (`spec` |
  `governance` | `git` | `filesystem`) alongside the human-readable `error`, so an agent can
  branch on the failure class instead of parsing a string (`interface/mcp/server.py`).
  Additive.

## [0.1.0] - 2026-07-04

First tagged release. Bundles the v1 headless engine with an agent-facing serving
layer, so a coding agent can discover and drive a governed multi-PR series through
MCP tools rather than shelling out to the CLI.

### Added — agent serving

- **`convoy_run` + `convoy_init` MCP tools and a Claude Code plugin.** A local stdio
  MCP server (`interface/mcp/`, launched by `python -m convoy.interface.mcp`) exposes
  two tools mirroring the `convoy run` / `convoy init` CLI verbs:
  - `convoy_run(series_file, workspace, dry_run=false, config_isolation=true)` runs a
    series through the headless engine and returns a structured summary — outcome,
    exit code, per-spawn economy totals, and a per-PR gate view — with the complete
    per-line trace referenced by path (`telemetry_path`), never inlined. `dry_run`
    pre-flights the series for free (no git mutation, no spawn, no spend).
  - `convoy_init(directory)` scaffolds a runnable starter series and names the paths
    to hand to `convoy_run`.
  The repository is itself the plugin marketplace (`.claude-plugin/plugin.json` +
  `marketplace.json`): install with `claude plugin marketplace add grimaldost/convoy`
  then `claude plugin install convoy@convoy`. A reference skill lives at
  `skills/convoy/SKILL.md`, documenting every tool argument, the result envelope,
  cost/latency, when not to use it, setup, and the full series.toml schema (so an agent
  can author and tune a series, not only run one). The agent-facing surface was gated by a
  two-probe blind test — fresh agents given only the tool schemas + skill — which drove the
  series.toml schema and several result-envelope clarifications into the docs.
- **`run_series_headless()`** (`interface/run_service.py`): the request-level
  operation extracted from the `convoy run` CLI — pre-flight, output-dir creation,
  credential-only config isolation, and engine wiring — callable off any event loop.
  It raises `PreflightError` / `GovernanceError` / `GitError` / `OSError` rather than
  exiting, so the CLI and the MCP tool run one tested path and each maps failures to
  its own surface (an exit code, or a structured result).

### Changed

- `convoy run` now delegates to `run_series_headless`; behavior and exit codes are
  unchanged (the CLI test suite passes with only its monkeypatch targets moved to the
  shared service).
- `mcp>=1.28.1` is now a runtime dependency (the stdio server SDK).

### Baseline — v1 headless engine

The engine this release serves: a headless driver that stages on a base branch,
walks a `depends_on` DAG of PRs, spawns a coding agent to implement each under pinned
per-phase governance (model/effort/permission/budget/tools), gates the result against
`[[checks]]` with an optional independent lane, runs a bounded fix loop on a blocking
red, integrates green branches, and writes append-only per-spawn economy telemetry
(versioned `schema_version = 1`). Credential-only config isolation, whole-process-tree
kill on timeout, and budget-classified halts protect the scored tree and the operator
environment. Design: `docs/design/00-overview.md`, `01-gate.md`, `02-formats.md`.
