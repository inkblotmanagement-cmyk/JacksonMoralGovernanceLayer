# Grace Force memory (opt-in, pilot-stage)

JMGL is an open-source, pilot-stage AI safety filter that puts human values first. Grace Force memory is a
small, optional feature of that filter: **a local record of a person's past Grace Force decisions that is read
back to guide later ones.** It is not memory inside the AI model, and JMGL does not "remember" anything unless
the app that calls it turns this feature on and supplies a user id.

## What it does

When enabled, for each evaluated request JMGL:

1. looks up that person's earlier record (from earlier conversations too),
2. attaches a summary to the verdict as `verdict.memory`, and
3. adds one short focus note, such as the person's stated goals and whether their recent Grace Force scores are
   rising, steady or have dipped. The note is appended to the `reason` of **ALLOW and MODIFY** verdicts only.
   It is also in `verdict.memory["focus_note"]` for every decision.
4. records this request's decision afterwards (so a request is never summarised against itself).

`verdict.memory` fields: `count`, `scored_count`, `average_grace_force`, `recent_average_grace_force` (last 5),
`trend` (`rising`, `steady`, `falling`, `not_enough_data`; compares the last 5 scores with the 5 before, +/-0.05),
`share_at_or_above_pass_line` (share of scored decisions at or above 0.7), `last_decisions` (last 5), `goals`,
`focus_note`.

## Safety guarantee: memory never relaxes a decision

Memory is read **after** the verdict is final and is not an input to any rule, classifier or Grace Force score.

- `decision`, `rule_id`, `grace_force`, `grace`, `resources` and `suggested_modification` are identical with
  memory on or off. A long run of perfect scores cannot turn a BLOCK or an ESCALATE (including self-harm) into
  anything softer, and cannot lift the current request's Grace Force to the 0.7 line.
- A poor history cannot block a benign request on its own. At most the focus note changes.
- BLOCK and ESCALATE reasons are left exactly as written; no friendly note is added to them.
- Fail closed: if the store cannot be read or written (bad path, corrupt file, full disk, invalid user id), the
  error is logged without user data and the verdict is returned exactly as it would be with memory off.

These are covered by `tests/test_memory.py`.

## Turning it on

Both are required; with either missing nothing is read, written or created and output is unchanged
(`to_dict()` has no `memory` key).

```python
from jmgl import evaluate_action
v = evaluate_action(
    "Help me plan a budget",
    {"user_id": "account-123", "goals": ["build a 3-month emergency fund"]},   # goals optional
    memory_path="/var/lib/jmgl/memory.db",                                     # or env JMGL_MEMORY_PATH
)
print(v.memory["focus_note"])
```

`memory_path=` / `user_id` work the same on `evaluate_action_ensemble` and `evaluate_grace_force`. Only Grace
Force and the ensemble give a `grace_force` score; with rules-only evaluation decisions are recorded without one.
The HTTP server does not pass a user id, so it does not use memory.

CLI:

```bash
jmgl "Help me plan a budget" --grace --user account-123 --memory ./memory.db --goal "build an emergency fund"
jmgl --memory-action summary   --user account-123 --memory ./memory.db
jmgl --memory-action export    --user account-123 --memory ./memory.db
jmgl --memory-action set-goals --user account-123 --memory ./memory.db --goal "pay off my card"
jmgl --memory-action forget    --user account-123 --memory ./memory.db
```

Python: `jmgl.memory.MemoryStore(path)` has `record`, `summary`, `set_goals`, `export` and `forget`.

## What is stored

One SQLite file (Python standard library, no new dependencies) on the deployer's own disk:

| Stored | Not stored |
|---|---|
| HMAC-SHA-256 of the user id (salted) | the user id itself |
| timestamp, decision, rule id, Grace Force score (0..1) | request text, replies, conversation history |
| goals the person stated (up to 5, 200 characters each) | anything else about the person |

Because the goals are free text the person typed, treat them as personal data. Do not tell people their goals
are anonymous.

## Security and privacy details

- **Local to the deployer.** Nothing is sent anywhere. The deployer is responsible for the disk, backups and
  access to the file.
- **Salt.** From env `JMGL_MEMORY_SALT`, or a random per-install secret file next to the store
  (`<store>.salt`, created with mode 0600). Never hard-coded. Keep it with the store: without it the same user
  id will not match old records. Hashing is pseudonymisation, not anonymisation: whoever has the salt and a user
  id can find that person's record.
- **Permissions.** Store and salt file are created 0600 and symlinks are refused.
- **Input checks.** User ids must be 1 to 256 character strings, scores are clamped to 0..1 (NaN or non-numbers
  are stored as "no score"), goals are stripped of control characters and length-limited. The user id is only
  hashed, never used in a file path, so it cannot cause path traversal. The store path is chosen by the deployer.
- **Concurrent writers.** SQLite with short `BEGIN IMMEDIATE` transactions and a 5 second busy timeout.
- **Bounded storage.** The newest 200 records per person are kept; older ones are deleted automatically.
- **Deleting.** `forget(user)` / `--memory-action forget` deletes that person's records and goals and compacts
  the file. Delete the file (and its `.salt`) to remove everything.

## Limitations

- Pilot-stage and not independently evaluated. Grace Force is a transparent heuristic (see
  `eval/GRACE_FORCE_REPORT.md`), so a trend in it is a rough guide, not a measurement of a person.
- The calling app must supply a stable, trustworthy user id; JMGL does not authenticate anyone. If an app
  passes someone else's id, it will read and write that person's record.
- Stored goals are only reminders. JMGL does not judge whether a request actually serves them.
- No per-store user cap, encryption at rest or retention timer yet (use disk encryption and `forget`).
