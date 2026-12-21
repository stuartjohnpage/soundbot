# `/recent` and `/popular`

**Status:** approved 2026-12-21

## Intent

Let people find and play good sounds without scrolling the full `/board`.

## Behaviour

- `/recent`: the 10 most recently added sounds, newest first, each with a
  Discord relative date.
- `/popular`: the 10 most played sounds with play counts, ranked exactly as
  `/stats` ranks them. Never-played sounds are left out.
- Both post one public message: a numbered list with a play button per sound.
- Same permission check as `/board`.
- Posts are deleted when the bot leaves voice, as `/board` posts are.
- Nothing to show: a short ephemeral message.

## Non-goals

Options (count, tag, category), and any change to `/stats` output.

## Constraints

- `/popular` and `/stats` share `SoundStore.play_stats`, so they can't drift.
- `/recent` uses the existing `uploaded_at`. No schema change. Entries with a
  missing or unreadable date are left out rather than breaking the command.

## Approaches

1. **List plus play buttons (chosen).** Reuses `BoardView` and the board
   registry. Costs a message that disappears when the bot leaves voice.
2. **Text list only.** Simpler and permanent, but `/popular` would duplicate
   `/stats` and every sound would still need a `/play`.

## Left to the builder

Helper names and structure, exact wording, and tie-breaking for equal dates
(name ascending).
