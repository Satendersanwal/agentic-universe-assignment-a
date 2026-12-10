# AI Usage Disclosure

## Tools used
- **Claude (Anthropic)**, used as an agent with a code-execution sandbox, to build the solution.
- **ChatGPT (OpenAI)**, used to prepare a repository overview and publish the project files to GitHub.
- **Claude Code (Anthropic)**, used for a second pass: auditing the repository against the brief before submission.

## What I used them for
- I gave Claude the two assignment specs and asked it to choose one and build it. It chose Assignment A,
  because the provided data generator lets every rule be run and verified locally (B depends on a mock server).
- Claude wrote the solution code (`solution/`), the tests (including the independent reference model
  in `solution/tests/reference.py`) and the first draft of `SUBMISSION.md`.
- Claude ran the pipeline on several generated seeds and on the large dataset, and used the measurements to
  fix problems (see below).
- ChatGPT published the existing source files; it did not write the pipeline.
- Claude Code re-ran everything from a clean clone on my laptop, fixed the problems it found, added two tests
  and finished the unfinished parts of `SUBMISSION.md` and this file.

## What I wrote or decided myself
I didn't write the code by hand. The technical design (SQLite, linking events to leads at report time, the HMAC
blind index for phones, file-level idempotency) was proposed and implemented by the AI. My part was directing the
work: giving it the brief and letting it choose the assignment, publishing the repository, and asking for the
second pass to find anything missing or broken before I submitted.

## Where the AI was wrong or unhelpful
- **Report performance:** the first version of the report SQL used CTEs that SQLite re-evaluated for
  every lead. It took about 4 s on the small dataset and over 2 minutes on the large one. This was caught by timing
  the large run and profiling each step. The fix was to materialise each step once into an indexed temp table.
- **Speed on a laptop:** the first large-scale timing (45 s) was measured on a cloud VM. On my Windows laptop the
  same code took 164 s, over the 2-minute target. Re-timing there caught it; tuning SQLite's page cache and
  checkpoints brought it to about 85 s, with identical reports.
- **Bad bytes crashed ingest:** one invalid UTF-8 byte in an event file stopped the whole run with a traceback.
  Now it counts as one malformed line, and there are tests for it.
- **Provided files were changed:** the publishing step rewrote the root `README.md` and re-formatted
  `assignment-b-workflow/fixtures/campaigns.json`, although the brief says to keep the originals unmodified.
  Diffing against the original repository caught it; both are restored.
- **Unverified claims:** a draft of `SUBMISSION.md` included a claim about which events become orphans. It was only
  kept after checking it against the large dataset with a separate script (the numbers are in the Results section).

## How I verified AI-generated code
These checks were run by the AI agents:
- 67 automated tests (`pytest`), including byte-for-byte comparison with an independent model on 4 seeds.
- A clean clone on Windows 11 with Python 3.12: install, tests, the documented commands, and a re-run that
  changed nothing.
- The same model comparison on ten more seeds and on the large dataset.
- The outputs reproduce the example values printed in the assignment spec (seed 42).
- The provided files were compared with the original assignment repository.
