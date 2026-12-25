# The example project

A made-up research project, small enough to read in two minutes. It shows the folders that Branches' research features expect, and the test suite runs on it. Nothing in it is real research.

- `research/` is the record: `brief.md`, `log.md`, `labels.md`, `spec/`, `decisions/` and a notation pack.
- `workshop/` is where work is in flight: `todo.md`, `leanings.md`, `ideas/`, `relay/` and `instructions/`.

To try it with stand-in AIs that cost nothing, run this from the folder above `.branch/`:

```
python3 .branch/branch.py scratch /tmp/branches-example --stub --example
cd /tmp/branches-example && python3 .branch/branch.py serve
```

Then open http://localhost:8799. Delete the folder when you're done.
