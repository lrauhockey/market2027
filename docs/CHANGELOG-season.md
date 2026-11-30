# Season changelog

The rules freeze on 2027-01-01 (`docs/PLAN.md` fairness rule 6). From then on
every change to the season clone is logged here, and the leaderboard shows this
list in its **Season changes** card:

- every release checked out in the season clone (`docs/RUNBOOK.md` "Release"),
  the launch release `season-2027-r1` included;
- each bug fix;
- each model swap (a change to `config/models.toml`);
- each restore of the season database from a backup, with the window it lost.

The entry is added in the development checkout and committed before the
release is tagged, so the tag that changes the clone carries its own entry.

## Entry format

One line per entry under `## Entries`, newest at the bottom:

`- YYYY-MM-DD <tag> <kind>: <text>`

- `YYYY-MM-DD`: the day the change reaches the season clone.
- `<tag>`: the release tag, `season-2027-rN`.
- `<kind>`: `launch`, `fix`, `model` or `restore`.
- `<text>`: what changed and why, on one line.

For example `- 2027-02-10 season-2027-r2 fix: the congress parser keeps the
owner column`. A line under `## Entries` that does not match is shown on the
leaderboard with an `unreadable entry` badge.

## Entries
