# Colab compute from the terminal

Any repo's agent can rent a Google Colab VM from the shell with the `colab` CLI and pay in the compute units the
Google AI Ultra plan grants each month. It suits single-machine jobs on public data. Fan-out, pinned containers and
private data stay on Modal.

Everything under "Measured" was read from a live session on 2026-12-09 with CLI 0.8.1. Colab publishes none of these
limits and says they change, so re-probe before sizing a job that sits near one.

## Measured (2026-12-09)

| Shape | Flags | Cores | RAM | Disk | Units/hour | Result |
|---|---|---|---|---|---|---|
| CPU high-memory | `--high-mem` | 8 threads (4 physical, 2.2 GHz Xeon) | 50 GB | 226 GB | 0.26 | allocated |
| T4 standard | `--gpu T4` | 2 | 12 GB, 15 GB GPU | 236 GB | 1.32 | allocated |
| T4 high-memory | `--gpu T4 --high-mem` | – | – | – | – | `colab new` hung 170 s with no message; no session was left behind |
| A100, L4 | `--gpu A100`, `--gpu L4` | – | – | – | – | HTTP 503 (capacity, or Colab terms not yet accepted in a browser) |
| G4 | `--gpu G4` | – | – | – | – | not entitled on this account |

- Balance was 2,500 units. `colab usage` prints the balance and the live burn rate.
- The VM is Ubuntu 24.04 with Python 3.13, R, `gcloud`, `gsutil` and `apt-get`. It has no Docker or Apptainer.
- A 500 MB ranged download from a public GCS bucket ran at about 190 MB/s.
- A detached process kept running across three separate client connections. That was watched for 17 seconds only.

Not measured: the session cap (Colab's FAQ says 12 hours in general and 24 hours for Pro+), the idle reclaim rule for a
VM whose kernel is idle while a detached process works, and how many sessions can run at once.

## What fits

A job fits when it is one process (or a few threads) on public data, installs with pip, apt or R, and stays inside
8 threads and 50 GB of RAM, or inside a T4's 15 GB of GPU memory. Benchmarks, fuzzers, model-scoring experiments and
small training runs are the typical cases.

A job does not fit when it needs a pinned container image, many parallel workers, more than 50 GB of RAM, a
guaranteed GPU type, or an output another pipeline treats as a pinned artifact. Check the job's peak memory from its
last real run before moving it: SBayesRC polygenic-score training looked like a fit and was ruled out because its
MCMC step peaked at 79–81 GB.

Private or donor data does not go to Colab or to the Drive of a personal Google account unless the repo's owner rules
otherwise for that repo.

## Setup

The CLI is Google's `google-colab-cli` (`uv tool install google-colab-cli`, binary at `~/.local/bin/colab`). It is
already installed and logged in on this machine.

- Login uses the CLI's own OAuth flow and stores a refresh token in the macOS keychain. If a command prints a login URL,
  the token is gone: the operator runs `colab usage` in their own terminal, signed in as the personal Google account
  that holds the Ultra plan, and pastes the code. Google AI plans exist only on personal accounts, so the Workspace
  account that `gcloud` uses will not work.
- Do not switch to `--auth adc`. It needs `gcloud auth application-default login` with extra scopes, which overwrites
  the default credentials file that other tools on this machine read.

## Running a job

`colab skill` prints the CLI's own operator guide and `colab <command> --help` is authoritative for flags. The points
below are the ones that bit or would bite here.

```bash
colab new --high-mem -s myjob </dev/null          # billable from this moment
colab exec -s myjob -f job.py </dev/null          # runs a local file on the VM; kernel state persists between calls
colab upload -s myjob local.bin /content/local.bin
colab download -s myjob /content/out.parquet ./out.parquet
colab usage                                       # balance, burn rate, active assignments
colab stop -s myjob                               # always; an idle VM keeps burning units
```

- Name every session with `-s`, and pass `</dev/null` so a lost login fails fast with a URL in the output and never
  waits on a prompt.
- Print the command's full output. A `| tail` on `colab new` hid the reason an allocation failed.
- `colab run script.py` creates, runs and stops in one command, but it fails after 30 seconds without output unless
  `--timeout 0` is passed.
- For a job longer than a few minutes, start it detached inside the VM (`nohup … &` from a `colab exec`), have it write
  progress to a file under `/content`, and poll that file with short `colab exec` calls. Copy results off the VM before
  stopping: `/content` is deleted with the VM.
- `colab auth`, `colab drivemount`, `colab repl` and bare `colab ssh` need a person at a terminal. An agent that needs
  a bucket from inside the VM uses public URLs or uploads the inputs.
- Agents on this machine share one session state file. `colab stop --all` stopped a session that a different shell
  had started, so stop by name, or give a parallel run its own state file with `colab --config <path> …`.
- Wrap `colab new` in `timeout`: an allocation that will not succeed can hang without printing a reason.

## The other Ultra benefit

The plan also grants monthly Google Cloud credits ($40 or $100 depending on tier) through the Google Developer
Program. They are claimed at `me.developers.google.com/benefits` onto one billing account, cannot be moved afterwards,
and each month's grant expires after a year. They cover Gemini API usage as well as Cloud compute. As of 2026-12-09
they had not been claimed.

## Sources

- CLI: <https://github.com/googlecolab/google-colab-cli>
- Plan benefits: <https://support.google.com/googleone/answer/16286513>, <https://one.google.com/about/google-ai-plans/>
- Cloud credits: <https://developers.google.com/profile/help/benefits>
- Colab limits and restricted uses: <https://research.google.com/colaboratory/faq.html>
