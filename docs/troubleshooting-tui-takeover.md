# Troubleshooting: the Tanukura Bento TUI takeover

Code Puppy's chat screen is a `pax` `LivePrompt`. `install_tui_takeover()` swaps
`pax_terminal.LivePrompt` for `BentoEditorMixin` over `LivePrompt`. The mixin is **chrome
only**: it forces the full screen, takes the terminal's first row for the Bento title bar,
and splits the window while the drawer is out — `pax` keeps the left pane, the drawer owns
the right-hand columns. The drawer's chords are Bento's too: `Ctrl+D` on an empty prompt opens
and closes it, `alt+←`/`alt+→` resize it, and `ctrl+f`/`ctrl+t` show and hide its GPU and token
sections — all of them named on the drawer's own bottom row. Everything else you type, paste,
complete or cancel is still pax's own code; the one thing Bento adds to pasting is a pointer at
`alt+v`, because Windows Terminal never forwards `Ctrl+V` when the clipboard holds only a
screenshot.

## What the takeover deliberately does not touch

| pax owns | why the mixin leaves it alone |
| --- | --- |
| `frame()` | it wraps a tall draft, scrolls it so the cursor stays visible, and opens the `/` completion popup |
| `paint()` | it diffs against the previous screen, so a keystroke costs a few cells instead of a whole repaint |
| `PromptSurface._paint` | the mixin wraps **this editor's own** surface to stamp its rows after the diff; the painting itself, including `render_diff`, is still pax's |
| `PromptSurface.size` | the mixin hands this surface, and only this one, the chat's width — that is the whole split, and pax's painter still decides what fills it |
| `feed(key, data)` | wheel and page scrolling, Ctrl+C, Esc, and bracketed paste. Only the drawer chords are Bento's (`ctrl+d`, `alt+←`/`alt+→`, `ctrl+f`, `ctrl+t`), plus an empty bracketed paste that has a screenshot behind it |
| the buffer | undo, history search, selection, and multi-line editing |

## The title bar owns the top row

Code Puppy prints its figlet wordmark from `code_puppy.branding.print_welcome`, which runs
**before** any plugin loads: `app._create_home_shell` prints the welcome at `app.py:369` and
builds the shell, plugins and all, at `app.py:370`. A plugin can therefore never own the first
row of a launch. Two hooks do:

- `tanukura-pup` (`pup_entry.py`) patches `code_puppy.branding.print_banner` before
  `code_puppy.main` runs, so a launch through that shim opens on
  `狸 TANUKURA · BENTO · code puppy`.
- The plugin patches the same function when it loads, which covers `/clear` and every session
  after the first banner — a plain `pup` launch included.

`print_welcome` looks `print_banner` up in the module globals at call time, so replacing that
one name is enough: puppy's version line, hints and project report stay exactly where they
were. Set `TANUKURA_NO_BANNER_TAKEOVER=1` to keep the figlet wordmark.

That banner is on the **main** screen, and the takeover starts on the alternate screen — so
the title bar has to own the first row there too, which is what the header row below does.

## Symptom: the title bar sits at the bottom of the screen

### Root cause

pax pins its frame to the bottom of the terminal: the transcript fills every row above it,
and the rows the editor hands to the `panel` callback land right above the queue. A title
bar passed to that callback therefore renders a few rows above the prompt — near the bottom
of the screen — while the top of the screen is transcript, scrolling away as the session
grows.

### Fix

`BentoEditorMixin._install_header_row()` takes row 1 from the surface, in two steps, both on
this editor's own `PromptSurface`:

- the transcript view is wrapped to draw one row lower, so pax's
  `frame.region(Rect(0, 0, width, bottom))` starts at row 1 and leaves row 0 blank;
- `_paint` is wrapped to stamp the wordmark on row 1 after pax's diff has been written.

The stamp repeats after every paint, so a resize, a full repaint, or a scroll cannot lose it.
When a surface cannot spare the row, `_install_header_row()` returns `False` and the title
bar falls back to the panel slot, which is still correct, just lower.

The panel keeps the status row. The drawer takes the right-hand column instead — see
"Ctrl+D pulls up a horizon band" below — and only falls back into the panel slot when the
terminal is too narrow to split. Its chords are chords in both places: `+`/`-` are plain
characters in pax's prompt and would type instead, so the drawer resizes on `alt+←`/`alt+→`.

## Symptom: `Ctrl+D` pulls up a horizon band above the prompt

### Root cause

The takeover used to put the drawer in pax's `panel` slot — the rows pinned above the queue.
Those rows are a horizontal strip at the bottom of the screen, so opening the drawer pulled
the Wagara canvas up over the editor and left the chat squeezed above it, instead of giving
the drawer a side of its own.

### Fix

`BentoEditorMixin._install_frame_split()` splits the window instead:

- `output.size` — the callable `PromptSurface` uses for its geometry — reports the chat's
  width, so pax paints the transcript and pins its own rows into the left pane;
- the instance's `frame` is wrapped to hand pax a `_NarrowConsole` for the length of one
  call, so `buffer.rows(width - 2)` wraps the draft and scrolls the cursor inside that pane,
  while every row stays pax's own;
- after each paint, `_stamp_split_column()` writes the gutter, the divider and the drawer at
  column `left_width + 1` for every row under the title bar.

Closing the drawer changes the surface's size, which makes `render_diff` clear and repaint
the whole screen — so no glyph of the drawer survives the toggle. Under `MIN_SPLIT_COLUMNS`
(60) the chat pane would be too thin to live beside the drawer, so the split is skipped and
the drawer goes back to riding above the editor.

## Symptom: `/` lists no commands, a tall draft scrolls out of sight, paste does nothing

### Root cause

The mixin used to replace `frame()` with a Bento screen of its own and paint it straight to
the terminal. But pax's `frame()` is what emits the completion popup (`self._completions`),
the wrapped draft (`buffer.rows(width - 2, limit=...)`, which scrolls to the cursor), and the
footer hint. A hand-built screen drew `buffer.text` on one truncated row, so anything past the
first line — a wrapped draft, a pasted block, the `/` menu — was never drawn at all. Paste was
accepted by pax and invisible on screen, which reads as "it did not take".

### Fix

The mixin no longer defines `frame()`, `paint()` or `_paint_bento`. pax draws its own layout
again, so the popup, the wrapped draft with its cursor, and the footer are pax's. The takeover
adds the title bar on row 1, the drawer's column down the right-hand side, and — when the
screen is too narrow to split — the drawer in its `panel` slot, via `ChatFrame.panel_rows()`.

## Symptom: every keystroke feels slow

### Root cause

The mixin painted the whole terminal on every key: `compose_framed_screen()` rebuilt every
cell of every row, then `write_pinned_frame()` wrote them all out.

### Fix

The mixin does not paint. A keystroke now costs pax's `render_diff()` — the cells that
changed — instead of a full screen. The header row adds one `width`-cell write per paint, not
a repaint.

## Symptom: `Ctrl+D` closes Code Puppy instead of opening the drawer

### Root cause

`Ctrl+D` is pax's own `c-d` case in `feed()`: it deletes forward, and on an empty prompt it
raises `EOFError`, which pax's terminal turns into a quit. But the Bento status row advertises
`ctrl+d drawer`, so the key quit the session while the screen promised a drawer.

### Fix

`BentoEditorMixin` wraps **this editor's** `feed` routing — and the `keys.feed` callback pax's
reader was handed, so the wrapper is the one that runs — for exactly one case: `ctrl-d` with
an empty draft toggles the drawer and repaints. With text in the prompt, `Ctrl+D` stays pax's
forward delete, and every other key, payload included, goes straight through.

Quitting is still pax's: `Ctrl+C` cancels a running turn and quits on a second press within two
seconds; on an idle prompt `Ctrl+C` quits at once. `Esc` is **not** a way out — it dismisses a
completion or rewinds.

## Symptom: a `/tanukura` menu waits for the turn to finish

### Root cause

pax queues commands behind a streaming turn, because a command's changes could be visible to a
turn that is still running. `Commands.runs_during_turn()` only answers `True` for a command
declared `during_turn`, or for the bare form of a subcommand named in
`during_turn_subcommands`. Ours were declared neither, so the Control Center, the Settings
screen and the Theme Studio sat in the queue: the menu appeared only once the agent had
finished the turn it was asked for during.

### Fix

All three names (`/tanukura`, `/t`, `/狸`) declare
`during_turn=True, during_turn_subcommands=("tui", "settings", "themes")`, so:

| entered mid-turn | what happens |
| --- | --- |
| `/tanukura`, `/tanukura settings`, `/tanukura themes`, `/tanukura tui` | runs at once, inside `screen.overlay()`, in a task beside the streaming turn |
| `/tanukura dash`, `/tanukura image …` | queued, as before: they change nothing a running turn can see |

pax's overlay is what makes the concurrent case safe, and it is why the menu needs no hold of
its own: `overlay()` steps the editor's surface off the screen, and the turn's output is held
(`holding_output`) so its stream does not paint over the menu. When the menu closes, the
overlay's exit repaints and the turn carries on from where it had got to — still streaming,
never paused.

## The drawer: what it shows, and the chords that move it

The drawer is a strip of tabs over a panel. Every tab exists from the first frame, so an
idle session shows `GPU` and its empty state ("no GPU samples yet") rather than nothing —
a tab that only appeared once it had data used to leave a remembered tab missing, and the
fallback then landed on whichever panel registered first.

| tab | what it draws | where the numbers come from |
| --- | --- | --- |
| `gpu` | utilisation, memory pressure and temperature sparks per card | `nvidia-smi`, through `telemetry.GpuPoller` |
| `tokens` | context pressure, `~tok/s` throughput, the last turn's output and cost | pax's own `Status`, read every frame |
| `tensor` | the Tanukura Tensor panel, when the add-on is installed | the `tanukura-tensor` bridge |

| chord | what it does |
| --- | --- |
| `ctrl+d` | open/close the drawer — on an empty prompt; with text it stays pax's forward delete |
| `alt+←` / `alt+→` | widen / narrow it, in 5% steps inside 20%–50% — the drawer is on the right, so the divider moves left to give it room |
| `alt+y` | cycle the tabs, wrapping — the one chord that reaches every dashboard and comes back to the main one |
| `ctrl+f` / `ctrl+t` | jump straight to the GPU / token tab |
| `ctrl+pgdn` / `alt+]` | next tab, wrapping |
| `ctrl+pgup` / `alt+[` | previous tab, wrapping |
| `ctrl+1` … `ctrl+9` | jump to the nth tab; a number past the last tab does nothing |

A tab chord also **opens** the drawer. Picking a tab on a closed drawer used to change
nothing you could see, which is exactly what a dead key looks like.

The drawer shows **one panel at a time** behind a tab strip, not a stack. Stacking was fine
with three sections, but the planned Easel and Relay panels would have left nothing readable
in the drawer's 22 cells at 66 columns, so a chord now *selects* a tab instead of hiding a
stacked section. The strip is windowed: at 22 cells `GPU [TOKENS] TENSOR` fits, and when a
fourth panel arrives the tabs nearest the active one are kept so the active tab is never the
one that gets clipped.

`alt+y`, not `ctrl+y`: pax owns `ctrl+y` as redo, and a chord that also edited the draft would
be a trap. A recognised tab chord is consumed even when the tab it names has nothing to show
yet, so it can never fall through and land in the prompt as text.

### The draw call must never fetch

`TensorPanel.render` reads `TensorFeed.latest()`, never `TensorFeed.poll()`. `render` runs on
the UI thread, so a GET there is a freeze you feel as a stutter in every animation — and one
that even swallows keystrokes. The feed's throttled GETs run on a daemon thread started once
(`TensorFeed.start()`, idempotent); `poll()` remains the inline fetch for a command that is
already waiting on the answer. If the drawer ever stutters again, the first thing to check is
whether a panel's `render` grew a network call.

The chord row sits on the drawer's own bottom row and sheds items from the end as the column
narrows, so the drawer's own chords are always named and the rest appears as soon as there is
room. Plain `+`/`-` resize nothing: they are characters in the draft, and a screen that also
resized on them would fight the person typing.

The active tab is remembered in `config.json` (`settings.active_drawer_panel`) and comes back
next session. If that panel was never installed — an add-on was removed, say — the drawer
falls back to the first tab rather than showing nothing. A panel that is merely still empty is
*not* missing: every tab exists from the first frame, so the fallback cannot race a panel that
has not sampled yet (that race is what used to steal the tab back to `tensor` and make every
chord look dead).

Panels are painted over the Wagara canvas, not stacked in front of it: the canvas is drawn for
the drawer's whole body every frame and a panel covers its top rows. Switching tabs therefore
reveals more background rather than resizing it, so the pattern underneath never jumps when a
panel comes or goes.

### Where the numbers come from

`tanukura-tui` only knows how to *draw* a `GpuSample` and a `TokenSample`; `telemetry.py` is
the other half, and both halves are polled once a frame:

- **GPU** — `GpuPoller` keeps a daemon thread that runs
  `nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu` once a
  second into a cache. A frame reads the cache, never the hardware, so a slow card cannot stall
  a repaint. No `nvidia-smi`, a sleeping laptop GPU, or `[N/A]` for a value reads as "nothing to
  graph", never as an error.
- **tokens** — `install_status_telemetry()` wraps `StatusLine.__init__` and keeps a weak
  reference to the `Status` pax builds for each turn. That object is where pax's own status row
  gets the context figure, the live `streamed_chars` count and the settled `output_tokens`, so
  the drawer reads the same numbers pax paints rather than guessing. Throughput is
  `Δstreamed_chars / Δt / 4` — pax counts characters live and settles tokens only when a turn
  ends — so the drawer writes it as `~tok/s`. While a subagent runs, the reading follows pax's
  own rule and shows the child's figures.

Both sources answer `None`/`()` instead of raising, and every frame reads that as "nothing to
draw": a drawer that breaks the prompt is worse than a drawer that says nothing.

## Symptom: a menu comes back to a chat screen mixed with old scrollback

### Root cause

A Tanukura menu (`/tanukura`, `/t themes`, the Control Center) enters and leaves the alternate
screen itself, through `bento_terminal_session()`. A plugin command runs with the editor
*released*, not *held* — pax's `suspended()` keeps its own alternate screen on the assumption
that whatever runs next paints through pax's surface. So the menu left the alternate screen
behind pax's back while pax still believed it owned one: its next paint diffed a few cells
against a stale frame, onto the **main** screen, over whatever the scrollback was showing —
last session's transcript, old CLI typing, the launch banner. The chrome landed on top of that,
which is why the title bar and drawer looked right while everything between them was old.

### Fix

`held_pax_screen()` — used by `_host_or_standalone_session()` around `bento_terminal_session()`
— holds the live editor's surface first. pax's `held()` leaves the alternate screen and forgets
its previous frame, so on the way back `_paint` re-enters the screen, clears it, and writes the
whole frame: the conversation where it was, the title bar back on row 1. This is exactly what
pax's own menus do for themselves (`full_terminal()` in `menu_worker.py`); plugin commands get
no such hold, so the takeover supplies one.

## Symptom: a blinking caret sits in the drawer's bottom-right corner

### Root cause

`_stamp_chrome()` writes the title bar first and the drawer's column last, each line padded to
the drawer's width. The terminal's cursor follows the last cell written, so it parked at the
bottom-right of the drawer and blinked there — restamped every frame by the animation clock,
which made it look like the corner was refreshing. pax draws its caret as a cell and keeps the
hardware cursor hidden, so this one was the stamp's, not the prompt's.

### Fix

The whole stamp is wrapped in `ESC 7` / `ESC 8` (DECSC/DECRC): the caret is saved before the
chrome and restored after it, back wherever pax left it. One write per frame, cursor included.

## Symptom: pasting a screenshot does nothing, but pasting code works

### Root cause

Windows Terminal handles `Ctrl+V` itself: it pastes the clipboard's **text** into the app and
sends nothing at all when the clipboard holds only an image. pax's `ctrl-v` binding therefore
never fires for a screenshot — no key, no payload, nothing to see. Text paste works because the
terminal forwards the text it pasted; an image has nothing to forward.

### Fix

- `clipboard_image.py` asks `IsClipboardFormatAvailable` — no clipboard lock, no decode — and
  `_poll_clipboard()` names the chord in the status row while an image is waiting:
  `clipboard image · alt+v`. `alt+v` is a chord the terminal forwards, and pax's own
  clipboard-image paste (`ImageGrab`, attachments, notices) runs on it;
- an **empty** bracketed paste now falls back to pax's clipboard-image path too, for terminals
  that send an empty paste rather than nothing when the clipboard has no text;
- the probe reads a locked clipboard, a missing Win32 call, or a non-Windows machine as "no
  screenshot" and nothing else: a hint is never worth a broken prompt.

## Symptom: `TypeError: ...feed() takes 2 positional arguments but 3 were given`

A historical bug, kept because the traceback is distinctive.

`pax` declares the reader callback as `feed: Callable[[str, str], None]` and calls it as
`self.feed(name, key_data)` — two arguments after `self`. `LivePrompt` implements exactly that:

```python
# pydantic_ai_pax/ui/prompt/live_prompt.py
def feed(self, key: str, data: str = '') -> None:
```

The mixin once replaced it with a one-argument version:

```python
def feed(self, key: Any) -> None:   # wrong: pax passes (name, key_data)
```

Every key press raised before reaching `super().feed()`, so nothing worked: not typing, not
scrolling, and not Ctrl+C, Ctrl+D or Esc. The mixin still does not define `feed()`; the wrapper
it installs takes `(key, data='')` and hands both to pax.

## Backing out of a broken install

Any of these get you a vanilla Code Puppy:

| Situation | What to do |
| --- | --- |
| Plugin installed, takeover crashing | Set `TANUKURA_NO_TUI_TAKEOVER=1` and start Code Puppy again |
| Want puppy's figlet banner back | Set `TANUKURA_NO_BANNER_TAKEOVER=1` |
| Takeover crashing mid-session | `Ctrl+C` while a turn runs cancels it — press again within two seconds to quit. On an idle prompt `Ctrl+C` quits at once |
| Terminal wedged | Close the terminal window; nothing on disk is lost |
| Want the plugin gone | `python uninstall.py` in `tanukura-tui` — it removes the plugin dir, the `config.db` rows, the approvals, the MCP entries, the skills, the shims and Bento's home |
| Unsure what is installed | `python install.py --status` |

Deleting `~/.code_puppy/plugins/tanukura` by hand is not enough: it leaves the `plugins` row
in `config.db`, the approval in `approved_files`, and the `tanukura-bento` MCP entry in every
other harness pointing at a shim that no longer exists. That is why the uninstall prints every
path it deleted.

`install_tui_takeover()` returns `False` without touching pax when
`TANUKURA_NO_TUI_TAKEOVER` is set, so the rest of the plugin (splash, spinners, drawer,
GPU panel, `/tanukura`) keeps working.

## Verifying the fix

```console
$ uv run pytest tests/test_bento_editor.py tests/test_chat_tui.py tests/test_banner_takeover.py -q
$ uv run ruff check src/tanukura_bento/code_puppy/bento_editor.py src/tanukura_bento/code_puppy/chat_tui.py src/tanukura_bento/code_puppy/banner_takeover.py src/tanukura_bento/code_puppy/pup_entry.py
```

The regression guards that matter:

- `test_the_mixin_defines_no_frame_paint_or_feed` — `BentoEditorMixin` must not define
  `frame`, `paint`, `_paint` or `feed`; pax's layout is what makes the editor usable.
- `test_frame_is_paxes_own` / `test_paint_runs_paxes_painter_with_paxes_rows` — the editor
  hands back pax's rows and runs pax's painter.
- `test_every_key_reaches_pax_with_its_payload` — keys and their payloads reach pax.
- `test_paxs_transcript_is_drawn_below_the_title_row` — pax's transcript starts at row 1, so
  the wordmark gets row 0.
- `test_the_title_bar_is_stamped_on_the_first_row_after_each_paint` — every paint restamps
  row 0, so a resize or full repaint cannot lose it.
- `test_an_inline_panel_keeps_its_hands_off_the_first_row` — before the alternate screen, the
  launch banner owns row 0 and the takeover writes nothing.
- `test_ctrl_d_on_an_empty_prompt_toggles_the_drawer` — the key the status row advertises.
- `test_ctrl_d_with_a_draft_is_still_paxes_forward_delete` — with text, the key stays pax's.
- `test_the_panel_gains_the_status_row_and_leaves_the_title_to_the_top_row` — the panel no
  longer draws the title, and the drawer's chord row rides along its bottom.
- `test_the_drawer_takes_the_right_hand_columns` — `Ctrl+D` splits the window; the drawer is
  stamped from the row under the title bar down to the last row.
- `test_paxs_transcript_is_narrowed_to_the_left_pane` / `test_the_surface_is_told_the_chat_width`
  — pax paints inside the chat's columns, not across the drawer's.
- `test_paxes_frame_sees_the_chat_width_and_the_real_console_back` — a tall draft wraps in the
  left pane, and the real console is handed back after the call.
- `test_closing_the_drawer_hands_pax_the_whole_width_back` — folding the drawer away gives the
  chat the whole terminal and stamps no column.
- `test_a_narrow_terminal_keeps_the_drawer_in_the_panel` — under `MIN_SPLIT_COLUMNS` the drawer
  rides above the editor rather than squeezing the chat.
- `test_an_idle_drawer_is_the_canvas_down_the_right_hand_column` — an empty drawer is the
  Wagara canvas, never a placeholder and never a missing drawer.
- `test_a_broken_drawer_falls_back_to_paxes_panel` — a failing drawer costs you the drawer,
  not the prompt.
- `test_the_panel_never_overflows_the_width` — the panel rows stay inside the terminal.
- `test_the_width_chords_resize_within_the_band` / `test_plain_plus_and_minus_do_not_resize_the_drawer`
  — `alt+←` widens and `alt+→` narrows inside the band, and `+`/`-` stay text.
- `test_the_left_arrow_widens_and_the_right_arrow_narrows` — the drawer is on the right, so
  the arrow that moves the divider left is the one that gives it room.
- `test_a_section_covers_the_background_instead_of_resizing_it` — a section paints over the
  Wagara canvas; the canvas underneath keeps its place, and hiding the section restores the
  column exactly.
- `test_the_width_chords_resize_the_drawer` / `test_plain_plus_and_minus_stay_text` — the same
  two rules through pax's key routing, where a resize must never eat a character.
- `test_the_drawer_names_its_chords_on_its_own_bottom_row` / `test_the_chord_row_sheds_items_before_it_overflows`
  — the drawer lists what it listens for, and drops whole items rather than half a chord.
- `test_a_section_chord_hides_and_shows_only_that_section` / `test_a_hidden_section_is_remembered_by_the_frame`
  / `test_any_section_can_be_toggled_by_name` — one chord moves one section, and a host's own
  section gets the same toggle.
- `test_a_panel_chord_toggles_that_section_and_remembers_it` — the choice is written back for
  the next session, and the chord never reaches pax as text.
- `test_the_shared_frame_polls_the_real_sources` — the shared frame reads the GPU poller and
  pax's status, not a demo feed.
- `test_a_card_line_becomes_a_sample` / `test_unreadable_output_is_no_cards` / `test_a_poller_never_raises`
  — `nvidia-smi` output parses, junk reads as no cards, and a failing reader never raises.
- `test_a_status_becomes_a_sample` / `test_a_focused_subagent_is_what_the_drawer_shows` /
  `test_installing_the_seam_records_the_status_pax_draws` — the token reading is pax's own
  `Status`, the focused subagent's while one runs, recorded by one constructor wrapper.
- `test_saving_writes_a_sorted_list_and_leaves_the_rest_alone` / `test_a_failed_save_is_swallowed`
  — the hidden sections persist without disturbing the rest of the config, and a read-only
  config directory cannot stop the drawer.
- `test_the_caret_goes_back_where_pax_left_it` — the chrome stamp is wrapped in DECSC/DECRC,
  so the drawer's corner never keeps the blinking caret.
- `test_a_bento_menu_steps_pax_off_the_screen_first` — `held_pax_screen()` holds the editor's
  surface, so pax clears and repaints after a menu instead of diffing onto the scrollback.
- `test_a_bento_menu_session_holds_paxes_screen` — the VT session takes the screen only after
  pax has been stepped off it.
- `test_a_waiting_screenshot_is_named_in_the_status_row` — a clipboard image names `alt+v`, and
  the hint goes away with the image.
- `test_an_empty_paste_with_a_screenshot_attaches_it` / `test_an_empty_paste_without_a_screenshot_stays_paxes`
  — an empty paste is pax's clipboard-image path when an image is waiting, and pax's own
  otherwise.
- `test_a_screenshot_on_the_clipboard_is_reported` / `test_any_trouble_reads_as_no_screenshot`
  — the probe answers, and never raises, whatever the clipboard or the platform does.
- `test_install_replaces_the_figlet_wordmark` — the launch banner is the Bento title bar, and
  puppy's version line is still the row under it.
- `test_the_pup_entry_patches_the_banner_before_code_puppy_starts` — `tanukura-pup` gets to
  the banner before `code_puppy.main` does.

## Known limitation

The drawer is passive: it graphs what the sources hand it and listens to four chords. With
nothing to graph it is still out, filling its spare rows with the Wagara canvas, so `Ctrl+D`
always opens something you can see rather than an empty rectangle. `Ctrl+D` folds it away and
back, `alt+←`/`alt+→` resize it, and `ctrl+f`/`ctrl+t` show and hide its sections; there is no
key that scrolls it, because pax owns every other key. Wheel scrolling, page keys, selection
and drag-to-copy are pax's and behave exactly as they do without the takeover.

Below `MIN_SPLIT_COLUMNS` (60) the drawer has no side to live on: it goes back into pax's
panel slot, the rows above the queue, where the split does not exist.
