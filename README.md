# pyquivalent registry

The registry is a public record of comparisons run with
[pyquivalent](https://github.com/michalovadek/pyquivalent). A comparison runs two
implementations of the same computation, usually one in R and one in Python, on identical
data. Its record states how many digits their outputs agree to and how fast each one is. The
registry gives no verdicts.

## How a comparison is run

A comparison is submitted through an issue form. The form asks for each side's code, the data
and the operating systems to run on. An optional box takes the other settings of a
[comparison file](https://github.com/michalovadek/pyquivalent/blob/main/docs/submissions.md),
such as package versions.

A workflow checks the submission and saves a copy in `submissions/` without running any of
its code. A scheduler then starts a run on each requested operating system. Each run has
three jobs. The first runs the submitted code and holds no permissions. The second, which runs
only the registry's own code, compares the two sides' outputs. The third checks the record,
commits it to `records/` and starts a rebuild of the site.

A submission whose packages are all pinned to exact versions or commits runs once. Any other
submission is due to run again with the newest releases once its latest run on an operating
system is 30 days old. A `/rerun` comment on an accepted submission asks for a run sooner.

A failure to install the packages or to fetch the code is published only if it happens again
on a later day. Every other result, disagreement included, is published at once.

## Labels

| Label | Meaning |
|---|---|
| `pyq:queued` | accepted and waiting for a run |
| `pyq:running` | a run is under way |
| `pyq:done` | each requested operating system has a record from the latest run |
| `pyq:retrying` | three attempts failed today; the run is tried again the next day, up to 7 days in a row |
| `pyq:invalid` | refused by the checks (the author can edit the issue to fix it) or stopped by a maintainer |

## Limits

Each account can open 5 submissions and post 10 `/rerun` comments a day. Accounts younger
than 30 days are refused. Generated data goes up to 1,000,000 rows, or 100,000 on macOS.
Each side's outputs may take up to 50 MB, and the job that runs the code stops after 60
minutes. All limits are in [`config.toml`](config.toml).

## Security

The job that runs submitted code holds no permissions. No workflow uses a cache, every action
is pinned to a commit and issue text never appears in a script. On Linux the submitted code
runs as one unprivileged user per side, with its network blocked. On macOS and Windows both
sides run as the same user. Each record states whether its two sides ran as separate users.
`tests/test_workflows.py` checks these rules in the workflow files.

## Files

| Path | Contents |
|---|---|
| `submissions/` | accepted submissions by issue number, with their `/rerun` requests |
| `records/` | published run records |
| `pending/` | failures held back until they happen again |
| `envs/` | the environments the sides ran in, named by their hash |
| `tombstones/` | withdrawn runs |
| `tools/pyq_registry/` | the code the workflows call (`python -m pyq_registry`) |

Files are only ever added. A run is withdrawn by adding a tombstone, not by deleting its
record.

## Development

```sh
uv sync
uv run pytest -q
```

The tests need no network and no GitHub token. The registry takes pyquivalent from a release
tag, set in `pyproject.toml`.

## Licence

The registry is released under the [MIT licence](LICENSE).
