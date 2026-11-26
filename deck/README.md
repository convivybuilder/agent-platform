# Deck's session→theme mapping

Deck's pane for a crew's session should look like that crew's iTerm session.
Deck ships a palette, not a mapping: its ten themes are named for colors
(`ember`, `gold`, `azure`, …) rather than for crews, because a table keyed to
Convivy's session names would be unreadable and uneditable for anyone else
running Deck — they would install it, match nothing, and fall off the end of a
table of ours.

## Where the mapping lives

This file, `theme.json`, carries only settings that are not per-crew —
`appearance` today. A crew's session COLOUR comes from its crews.d spec's
`theme` field, served by `session-agent crews` (CQ-693) and read by Deck
directly — not from this file, and not from the registry's `co_deck_theme`
(CQ-695 stopped rendering that field; it is read by nobody now).

Each session's RAIL LABEL is still rendered from the registry's `co_label`
field at install time, on the crew machine (`bin/render-co-style`, called
from `install.sh` phase 5, CQ-590), into a generated `railNames` map outside
any repository — alongside the `iterm/co-*.json` profiles that moved there
the same way. Neither this file nor the registry names a crew session
directly in a way the Builder release name scan would flag; `co_label` is an
ordinary registry field set per unit.

A unit with no `co_label` gets no entry in `railNames`, the same as an
operator who hasn't picked a rail label yet. Adjust a session's theme by
right-clicking its rail row in Deck, which writes to the installed file
directly, independent of the registry.

A session with no entry at all is not broken — Deck hashes the session name
into its catalog, so it gets a stable, distinct color with no configuration.

## Install behavior

tools/install-crew-ssh-config.sh, run on the laptop, merges the rendered seed
into `~/.config/convivy/deck/theme.json` **key by key, on every run**, through
`lib/agent-platform/deck_config.py`'s `merge_file`: a key already present in
that file is left untouched, and a key missing from it is filled in from this
seed, whether the file is new or already exists.

This differs from the iTerm profiles, which are overwritten every run, and the
difference is deliberate: Deck's theme picker writes to this same path, so
replacing the whole file would silently discard every choice made in the app.
Merging per key rather than per file is also why a present file is no longer
skipped outright: Deck writes this file on any preference change, so a file
could already exist with no `sessions` block at all, and skipping on mere
existence meant that file never received this mapping.

To reset a key to what ships here, remove that key (or the whole file) from
`~/.config/convivy/deck/theme.json` and re-run the installer; an absent key is
always filled.
