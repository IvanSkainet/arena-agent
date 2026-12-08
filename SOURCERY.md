# Review instructions for Sourcery

Sourcery reads this file, and `AGENTS.md`, from the target branch of a pull
request (<https://docs.sourcery.ai/reviews/agent-instruction-files/>, read
8 December 2026). No other tool reads it. The settings that are not in a file
(which pull requests are reviewed, the review profile, path filters) are in the
Sourcery dashboard.

## The project

arena-agent is a local HTTP and MCP bridge (aiohttp, Python 3.10 to 3.14) that
lets a remote AI agent run commands, read and write files and drive the desktop
of the machine it runs on. It ships for Windows, Linux, macOS and Android
(Termux); most desktop and process code has a separate path per platform. The
caller is a language model: it believes the answer it gets and cannot look at
the machine to check it.

## What to report

Report what can be shown to be wrong, and name the input that shows it.

- An answer that disagrees with what happened: `"ok": true` or a 2xx status
  when the action did not happen or happened in part; an error when it did
  happen; a caller's mistake answered with 5xx; an exception swallowed so that
  a failure reads as an empty or default result.
- Data cut, dropped or rewritten without a marker in the answer.
- A path, token or permission check that can be skipped; a secret in a log, an
  error message or an answer.
- A cancelled or timed-out request that leaves a child process, a held key, a
  lock, a temporary file or a socket behind.
- Code that is right on one platform and wrong on another.
- A test that cannot fail, or that depends on the clock, on the network, on the
  order of tests or on a process it does not end.

## Decided, do not raise again

- `arena/input_helper/helper_server.py` is one file on purpose: it runs in the
  user's desktop session with the standard library only (#746). Do not flag it
  for its size or for holding several concerns.
- The length limit for a module under `arena/` is 1000 lines (#757, decision of
  the repository's owner). Do not flag a module between 600 and 1000 lines.
- A dated document under `docs/` (a survey, an audit, a post-mortem) describes
  the repository as it was on its date. Do not flag it for being out of date.
- Style, naming, line length, docstrings and import order are checked by
  `ruff`, Codacy and qlty. Do not flag them.
