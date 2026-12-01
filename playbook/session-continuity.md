# Private session journal

Use the journal when you want Oryx to remember your conversation on this machine. Recording starts after you enable it.

```sh
python3 tools/pm.py journal enable
python3 tools/pm.py journal status
python3 tools/pm.py journal retention 30
```

Trust the project hooks in your client. A submitted PM message enters the journal immediately. The completed assistant reply enters when the client delivers it. Recording runs silently during normal work. Context and cache suggestions have separate controls.

Say “off the record” to pause the current client session, including that request. Say “back on the record” to resume with your next request. The other client keeps its own session policy.

```sh
python3 tools/pm.py journal pause --client claude --session SESSION_ID
python3 tools/pm.py journal resume --client claude --session SESSION_ID
python3 tools/pm.py journal disable
```

## Recover a conversation

Name the work you want to continue. A reviewed handoff identifies its objective, open question, scope, and next action. A linked exchange supplies the most recent messages from the same work and permission interval.
The first returned message reports how many earlier events were omitted when the handoff reaches its limit.

For an explicit session inspection, choose the client and its session ID. The command shows the latest 20 turns. Use `--limit` to change this number.

```sh
python3 tools/pm.py journal show --client codex --session SESSION_ID
python3 tools/pm.py journal reference --client codex --session SESSION_ID --scope JOURNAL_SCOPE
```

Use the exact `journal_scope` returned for the selected handoff. The second command returns only a matching reference. To attach an unscoped exchange, first review the exact exchange and destination. Run `journal attach` with its client, session, `--event`, `--scope JOURNAL_SCOPE`, and `--approved`.

A missing reply appears as a gap. When available, Oryx checks the client’s own transcript from that submission’s saved file position. It accepts a completed reply only within that turn. A missing file, interrupted stream, ambiguous speaker, or changed file can leave a gap.

The journal records visible human and assistant text. It excludes tool events, delegated output, private reasoning, attachments, and client metadata from conversation text. Recognized credential patterns and oversized messages produce gaps. Use off-record mode for sensitive discussion.

## Storage and deletion

Each Studio keeps its journal in `studio/.oryx/journal/`. Only your user account can open it. Studio Git ignores the folder, so sync never commits or pushes it. General context search omits it. Oryx installation backups include it.

Before it records, Oryx checks that Git ignores the journal. A Studio without the rule gets it in its local Git exclude file. A restored backup includes the journal. A Studio cloned from its remote starts without one. Local transcript references can be unavailable on another computer.

Retention defaults to 90 days. Launching the journal hooks or running a journal command expires old turns. Expiry removes their text, checkpoints, and lookup entries together. Shortening retention takes effect immediately.

```sh
python3 tools/pm.py journal prune
python3 tools/pm.py journal delete --client codex --session SESSION_ID
python3 tools/pm.py journal delete-all
```

Deletion removes Oryx’s journal copies. Your client controls its own history. Disabling recording stops recovery and hides saved conversations until you enable recording again. Use deletion to erase them.


## Manage a moved or removed Studio

The journal moves with its Studio. Removing Studio removes its journal. A newly created Studio starts with recording disabled.

Releases before 0.17 kept journals in your local state directory. On first use, Oryx moves this Studio's journal into Studio and removes the old copy. Journals of other Studios stay there. List and erase them from your terminal.

```sh
python3 tools/pm.py journal stores
python3 tools/pm.py journal delete-store STORE_ID
```

These commands also work from a core checkout without Studio. Choose the exact store ID. Deleting a store erases its conversations, pauses, and recording consent.
