# AI Usage Disclosure

## Tools used
- **Claude (Anthropic)**, used as an agent with a code-execution sandbox.
- **ChatGPT (OpenAI)**, used to prepare the repository overview and publish the project files to GitHub; it did not generate or modify the implementation code.

## What I used them for
- I gave Claude the two assignment specs and asked it to choose one and build it. It chose Assignment A,
  because the provided data generator lets every rule be run and verified locally (B depends on a mock server).
- Claude wrote the solution code (`solution/`), the tests (including the independent reference model
  in `solution/tests/reference.py`) and the first draft of `SUBMISSION.md`.
- Claude ran the pipeline on several generated seeds and on the large dataset, and used the measurements to
  fix problems (see below).
- ChatGPT helped add the repository overview and publish the existing source files; it did not author the pipeline implementation.

## What I wrote or decided myself
_TODO, in your own words: e.g. which design choices you reviewed and agree with (lazy linking at report time,
HMAC blind index for phones, file-level idempotency), anything you changed, and how you'd explain them._

## Where the AI was wrong or unhelpful
- **Report performance:** the first version of the report SQL used CTEs that SQLite re-evaluated for
  every lead. It took about 4 s on the small dataset and over 2 minutes on the large one. This was caught by timing
  the large run and profiling each step. The fix was to materialise each step once into an indexed temp table;
  the report step now takes 7 s at large scale.
- **Unverified claims:** a draft of `SUBMISSION.md` included a claim about which events become orphans. It was only
  kept after checking it against the large dataset with a separate script (the numbers are now in the Results section).
- _TODO: add anything you found yourself while reviewing._

## How I verified AI-generated code
- 65 automated tests (`pytest`), including byte-for-byte comparison with an independent model on 4 seeds.
- Manual runs of `ingest` / `report` on fresh seeds, re-runs to confirm idempotency, and the large-scale run.
- Checked that the outputs reproduce the example values printed in the assignment spec (seed 42).
- _TODO: what you read line by line, and what you changed or tried live._
