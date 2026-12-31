# pyquivalent registry

The registry is a public record of comparisons run with
[pyquivalent](https://github.com/michalovadek/pyquivalent). A comparison runs two
implementations of the same computation, usually one in R and one in Python, on identical
data. Its record states how much their outputs differ and how long each one takes. The
registry gives no verdicts.

## How a comparison is run

A comparison is submitted through an issue form. Only each side's code is required, in R or
Python. The form also takes the data, the sizes and the operating systems to run on. An
optional box takes the other settings of a [comparison
file](https://github.com/michalovadek/pyquivalent/blob/main/docs/submissions.md), such as
package versions.

A workflow checks the submission and saves a copy in `submissions/` without running any of
its code. The issue then opens with the code of both sides, above the form as it was
submitted. A scheduler then starts a run on each requested operating system. Each run has
three jobs. The first runs the submitted code and holds no permissions. The second compares
the two sides' outputs and runs no submitted code. The third checks the record, commits it
to `records/`, updates the results on the issue and starts a rebuild of the site. The
results are one table with the latest run on each operating system, followed by the summary
that `pyquivalent run` prints for each. [Reading a
record](https://github.com/michalovadek/pyquivalent/blob/main/docs/records.md) explains the
summary. If one of the three jobs fails, a fourth queues the run again. A run is tried up to
three times a day.

A submission runs once if each side names its packages and pins all of them to exact versions
or commits. Any other submission is due to run again with the newest releases once its latest
run on an operating system is 30 days old. A `/rerun` comment on an accepted submission asks
for a run sooner.

A failure to install the packages or to fetch the data is published only if it happens again
on a later day. Every other result, disagreement included, is published at once.

## Labels

| Label | Meaning |
|---|---|
| `pyq:queued` | accepted and waiting for a run |
| `pyq:running` | a run is under way |
| `pyq:done` | the latest runs have their records and every requested operating system has run |
| `pyq:retrying` | three runs failed today; the submission is tried again the next day, up to 7 days in a row |
| `pyq:invalid` | refused by the checks (the author can edit the issue to fix it) or stopped by a maintainer |

## Limits

Each account can open 5 submissions and post 10 `/rerun` comments a day. Accounts younger
than 30 days are refused. Data goes up to 1,000,000 rows. Generated data goes up to 100,000
rows on macOS. Each side may spend 15 minutes starting and in calls. The job that runs the
code stops after 60 minutes. The registry's limits are in [`config.toml`](config.toml).

## Security

The job that runs submitted code holds no permissions. No workflow uses a cache, every action
is pinned to a commit and issue text never appears in a script. On Linux the submitted code
runs as one unprivileged user per side, with its network blocked. On macOS and Windows both
sides run as the same user. A record states which, as its integrity: `isolated-users` or
`shared-user`. `tests/test_workflows.py` checks these rules in the workflow files.

## Files

| Path | Contents |
|---|---|
| `submissions/` | accepted submissions by issue number, with their `/rerun` requests |
| `records/` | published run records |
| `pending/` | install and fetch failures that were held back |
| `envs/` | the environments the sides ran in, named by their hash |
| `tombstones/` | withdrawn runs |
| `tools/pyq_registry/` | the code the workflows call (`python -m pyq_registry`) |

The workflows only add files. A run is withdrawn by adding a tombstone, not by deleting its
record.

## Development

```sh
uv sync
uv run pytest -q
```

The tests need no network and no GitHub token. The registry pins the version of pyquivalent
it uses in `pyproject.toml`.

## Licence

The registry is released under the [MIT licence](LICENSE).
