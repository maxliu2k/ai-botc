# Clocktower Arena

A game of [Blood on the Clocktower](https://bloodontheclocktower.com) (Trouble
Brewing) where every player is an AI model and **you are the Storyteller**.

You run the game from a browser page: deal the roles, give night information,
open public discussion and whisper rounds, run nominations and votes, and call
the winner. The AI players talk, lie, whisper to each other in private, and
vote. They can speak out loud through per-model voices, and a 3D city turns
slowly behind the board.

---

## Quick start

You need three things:

1. **Python 3.11 or newer.** Check with `python --version`.
2. **An [OpenRouter](https://openrouter.ai) API key**, with a few dollars of
   credit on it. Every AI player is called through OpenRouter.
3. **This repository** on your computer.

Then run the commands for your system. All of them run from the repository folder.

### Windows (PowerShell)

```powershell
cd path\to\ai-botc
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
New-Item -ItemType Directory -Force keys
Set-Content -Path keys\openkey.txt -Value 'sk-or-v1-PASTE-YOUR-KEY-HERE' -Encoding ascii -NoNewline
python -m uvicorn app.botc_server:app --port 8010
```

If PowerShell refuses to run `Activate.ps1`, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once and try again.

### macOS / Linux

```bash
cd path/to/ai-botc
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
mkdir -p keys
printf '%s' 'sk-or-v1-PASTE-YOUR-KEY-HERE' > keys/openkey.txt
python -m uvicorn app.botc_server:app --port 8010
```

### Open the page

When the terminal says `Uvicorn running on http://127.0.0.1:8010`, open
**<http://127.0.0.1:8010/>** in your browser. Leave the terminal open: closing it
stops the game server.

Next time you only need to activate the environment and run the last command:
`.venv\Scripts\Activate.ps1` (or `source .venv/bin/activate`), then the
`python -m uvicorn ...` line. There is no `python app/botc_server.py`; the server
is always started through uvicorn.

> **The role icons will show as broken images at first.** They are not included,
> for licensing reasons. The game works without them, and
> [Character art](#character-art) explains how to add your own copies.

---

## Your first game

You play the Storyteller, so nothing happens until you do it. A typical game:

1. **Choose the players: press `1`.** This opens the seat manager. Set how many
   seats (5 to 15) and which model sits in each. The page starts with the eight
   cheap [rainbow seats](#the-rainbow-seats). Swap in the big models when you
   want stronger, pricier play. The **Presets** row at the top fills every seat
   in one click: *Rainbow 8*, *Turing 8* (the Turing Games loadout: Sol, Terra,
   Sonnet, Opus, Flash, Pro, Kimi, Grok) or *Every model* (all fifteen). **+ Save current** stores
   the lineup below as your own preset in this browser; click its × to delete it.
2. **Deal: press `5`.** This opens the bag builder: every character as a round
   token, with the bag as a tray at the top. Click a token and it flies into the
   bag; click it there and it flies back. Hover one to read its ability. The
   counts on each team row say how many that team has against how many the player
   count needs. **Shuffle** (or `S`) sends the bag's tokens home and flies in a
   random legal setup. The Drunk is always greyed out because it never goes in
   the bag: to have one, put one extra Townsfolk in (one Outsider fewer). The
   bag is then tagged **Needs a Drunk** and counts as legal. Shuffle builds such a
   bag itself when the Baron needs a fourth Outsider (9, 12 and 15 players).
   Either way, after the deal you put *Is The Drunk* on whichever Townsfolk you
   choose. Then click **Deal & open grimoire**. Each seat's token now shows its
   true character.
3. **Night 1.** The panel on the right switches to tonight's wake order and
   names who holds each character. Work down it: click a row (or a player's
   name in it) to open that player's **private chat** with a starter message
   ready, e.g. "Night 1: you learn ___." with the blank selected. Fill it in and
   send; the row is ticked and the next one lights up. Minion and Demon info
   come filled in from the Grimoire. Rows that only wake when something
   happened (the Undertaker, Ravenkeeper, Scarlet Woman) are dimmed with the
   reason when they don't. You can also click any player's square to chat. The
   players answer in plain words; you apply the effects yourself, as a real
   Storyteller would.
4. **Advance to day: hold `N` for a second.** Holding `N` again later goes back to
   night. If someone is still on the block, it asks whether to execute them
   first, and it waits for a vote or a speaking turn to finish.
5. **Run the day** with the bar at the bottom of the board:
   - **Public discussion**: the players take turns at the table; a player can pass.
   - **Whispers**: private rounds where players message one or two others. Use
     **−** and **+** to set how many rounds. Fewer rounds are needed as the game
     goes on, and the last day usually needs none.
   - **Nominations**: one pass around the table. A player can nominate or pass.
     For each nomination, click **Run**: the accuser speaks, the nominee
     defends, then the players vote one at a time, clockwise, each seeing the
     hands already up. The votes are the players' own; you can't set them.
     When the count is done, one button appears: **Mark and Close** (enough
     votes), **Remove Mark and Close** (a tie with whoever is on the block,
     which empties it) or **Close**.
6. **Repeat** night and day until a side wins.
7. **End the game: hold `G`.** Choose who won. Then click each player to turn
   their token face up and hear their post-game thoughts.

### Controls

| Key or action | What it does |
| --- | --- |
| `1` | Seat manager: how many players and which models |
| `5` | Bag builder: pick the characters and deal (`S` shuffles a random bag) |
| hold `N` | Switch between night and day |
| hold `G` | End the game and reveal everyone |
| `P` | Every whisper so far |
| `C` | Game cost panel |
| `H` | Hide everything except the 3D backdrop |
| `Esc` | Close panels |
| Click a player's square | Private chat with that player |
| Click the top half of a token | Kill (it asks how: executed, the Slayer, the Virgin, the Demon…) / revive |
| Click the bottom half of a token | Add a reminder token |
| Right-click a player's square | Start a nomination by them (then pick who) |
| Right-click a token | Change their character, flip their alignment, or call a Slayer shot by them |
| A seat says "I claim Slayer and shoot…" | The floor waits while you rule: they die, nothing happens, or it wasn't a shot. Any living seat can bluff one |
| ⚙ in the header | Settings: keybinds, voice, 3D frame rate, Glass (Full / Light: the modern glass look and the futuristic city; Off: the gothic look and city) |

The game saves itself after every change. If you reload the page, it picks the
game back up by itself, even after a server restart; in a new tab, click
**Resume game** in the header. If nominations or a discussion were cut short,
the bar offers to continue them.
Finished and aborted games are kept in `app/games/`.

---

## What it costs

You pay OpenRouter (and ElevenLabs, if you turn voices on). The dollar amount in
the page header is this game's running total. Click it, or press `C`, for the
breakdown: cost per model, per activity (discussion, whispers, night...), per
day and night, and the cost of every single call.

Rough figures from real games:

- **The eight rainbow seats** (the default): about $0.16 for a long game
  (315 calls).
- **A table of eight frontier models**: one game cost $3.36 by Day 3. Prompt
  caching and shorter thinking have been added since, which should roughly
  halve that.
- **Voices**: about $0.50 a game on top.

The cost depends mostly on which models sit at the table and how many
discussion and whisper rounds you run.

---

## Troubleshooting

**`python` is not recognised / not found.** Install Python 3.11+ from
[python.org](https://www.python.org/downloads/). On Windows, tick *Add Python to
PATH* in the installer. On macOS and Linux, use `python3` instead.

**`No module named uvicorn` (or `fastapi`, `openai`).** The virtual environment is
not active, or the install was skipped. Activate it (see above) and run
`pip install -r requirements.txt` again.

**`address already in use` / port 8010 is taken.** Another server is still
running, probably in another terminal. Close it, or start this one on another
port with `--port 8020` and open <http://127.0.0.1:8020/>.

**An AI player shows an error instead of talking.**
- *"OpenRouter-only model"* or *401*: the key is missing or wrong. Check that
  `keys/openkey.txt` holds only the key: no quotes, no spaces, nothing else.
  A file saved by Notepad as "UTF-8 with BOM" also breaks it; the commands
  above write it correctly.
- *402*: the OpenRouter account is out of credit. Add some at
  <https://openrouter.ai/credits>.
- *Timeout*: a model provider was slow, so that player skips the turn. It
  usually clears up by the next one.

**Broken images on the tokens.** The character art is not in this repository.
See [Character art](#character-art).

**No voices.** Voices are optional and off until you add an ElevenLabs key
(`keys/11key.txt`) and turn them on with the 🔊 button.

**The page is slow or the fan spins up.** Open ⚙ and set *Background* to 15 fps
or *Paused*. The 3D city is the heaviest part of the page.

**I want to test without spending anything.** Send a POST to `/start` with
`{"use_llm": false}`. That runs a game on its own, with no Storyteller, where
every seat is played by the built-in rule-based agent and no API is called.

---

## API keys

Keys are read from a `keys/` folder at the repository root, or from an
environment variable if one is set. Each file holds just the key, on one line.
**`keys/` is gitignored and must stay that way**: the files in it are live
credentials.

| File | Environment variable | Used for |
| --- | --- | --- |
| `keys/openkey.txt` | `OPENROUTER_API_KEY` | Every model, via OpenRouter. **The only one you need.** |
| `keys/11key.txt` | `ELEVENLABS_API_KEY` | Spoken voices (optional) |
| `keys/claudekey.txt` | `ANTHROPIC_API_KEY` | First-party Anthropic, used only without an OpenRouter key |
| `keys/geminikey.txt` | `GEMINI_API_KEY` | First-party Gemini, used only without an OpenRouter key |
| `keys/gptkey.txt` | `OPENAI_API_KEY` | First-party OpenAI, used only without an OpenRouter key |

Most models are available only through OpenRouter. Without an OpenRouter key,
those seats raise an error rather than quietly playing worse.

---

## The models

The seat manager (`1`) offers two kinds of player:

- **Eight rainbow seats** (Red, Orange, Yellow, Green, Cyan, Blue, Purple,
  Magenta). All eight run the same cheap model. These are the default.
- **Fifteen named frontier models**, each a different model: GPT-6.2 Sol,
  GPT-6.1 Terra, GPT-6.2 Astra, Claude Sonnet 5.5, Claude Opus 5.5,
  Claude Fable 5.2, Gemini 3.8 Flash, Gemini 3.1 Pro, DeepSeek V4 Pro, Kimi K3.1
  Pro, GLM 5.3, Grok 4.7, Muse Spark 1.3, Muse Wonder and Qwen4 Max.

Model IDs, reasoning effort and provider routing for each live in
`app/avalon.py` (`OPENROUTER_MODEL_BY_ALIAS`, `REASONING_PIN`, `PROVIDER_PIN`).
Every player is told to keep its hidden thinking short, which keeps turns fast
and cheap. The Claude and Gemini seats also use prompt caching, so each turn
re-reads most of its prompt from cache at a fraction of the price.

### The rainbow seats

All eight rainbow seats run the **same** model, Meta's Muse Spark 1.3
Contributor (`meta/muse-spark-1.3-contributor`), through OpenRouter. Running one
model eight times, rather than eight different ones, is the point: persona and
private information are then the only things separating the seats. Set
`BOTC_RAINBOW_MODEL` to point them at another OpenRouter model; before December
2026 the default was `qwen/qwen3.8-flash`.

| Seat | Colour | Manner |
| --- | --- | --- |
| `Red` | #e6314a | Blunt and forward |
| `Orange` | #ef7f1a | Warm and talkative |
| `Yellow` | #e3c317 | Cheerful and a little scattered, but you remember exactly what people claimed and you bring up old contradictions at awkward moments. |
| `Green` | #3aad4e | Steady and evidence-driven |
| `Cyan` | #17aebc | Precise and a little cold |
| `Blue` | #3070d4 | Calm and organised |
| `Purple` | #8b3fd4 | Quiet and watchful |
| `Magenta` | #d6339c | Contrarian and provocative |

Personas describe *how* a seat argues, never what it knows and never its
alignment; the game deals that. A persona that leaked team information would
hand the table a free read.

The model costs $0.10 per million tokens in and $0.20 out. In a real game that
came to about $0.0005 a call: $0.16 for 315 calls. Turns come back in seconds.

It is a **reasoning** model, and on OpenRouter the reasoning shares
`max_tokens` with the answer: with the previous default, a 120-token call came
back empty because it spent the whole budget thinking. So the rainbow seats are pinned to
`reasoning: {effort: "low"}`, and `call_model_json` gives their structured
calls (votes, night targets) at least 1,600 tokens. Both are harmless if you
point `BOTC_RAINBOW_MODEL` at a non-reasoning model.

---

## Character art

**The role icons are not in this repository, and the tokens show broken images
until you supply them.** Everything else works: the game, the voices, the 3D
backdrop. Only the token art is missing.

They are left out deliberately. The icons are The Pandemonium Institute's
original visual assets, and [TPI's Terms of
Use](https://bloodontheclocktower.com/pages/terms-of-use) say you are "not
permitted to commercialise, monetise, or distribute the original visual assets
for Blood on the Clocktower", nor to "incorporate them into any digital tool or
app, online or otherwise". That rules out shipping them here, whether or not
the project makes money. The same policy approves "use of the original visual
assets for your own personal use, fan art, or other creative personal projects",
so getting a copy for your own local install is fine.

`ccc.png` **is** included. It is TPI's Community Created Content badge, which
the [Community Created Content
Policy](https://bloodontheclocktower.com/pages/community-created-content-policy)
explicitly allows.

### What to put where

Put the files in `app/static/botc/`. The page loads each one as
`/assets/<character_id>_<g|e>.webp`, where `g` is the good-team colouring and `e`
the evil one: `baron_g.webp`, `baron_e.webp`, and so on. Every role needs
both, because a role's alignment can change mid-game.

The 22 Trouble Brewing roles:

| | |
| --- | --- |
| **Townsfolk** | `washerwoman` `librarian` `investigator` `chef` `empath` `fortuneteller` `undertaker` `monk` `ravenkeeper` `virgin` `slayer` `soldier` `mayor` |
| **Outsiders** | `butler` `drunk` `recluse` `saint` |
| **Minions** | `poisoner` `spy` `scarletwoman` `baron` |
| **Demon** | `imp` |

Plus `custom.webp`, the generic gold squiggle shown for a role the page does not
recognise. That makes 45 files (22 × 2, plus `custom`).

Get them from the official Blood on the Clocktower app or the official online
Grimoire, both of which serve the current icon set. Save each at roughly
400×400 with transparency.

### Check what you are missing

```bash
python -c "
import pathlib
d = pathlib.Path('app/static/botc')
roles = 'washerwoman librarian investigator chef empath fortuneteller undertaker monk ravenkeeper virgin slayer soldier mayor butler drunk recluse saint poisoner spy scarletwoman baron imp'.split()
want = [f'{r}_{a}.webp' for r in roles for a in ('g','e')] + ['custom.webp']
missing = [f for f in want if not (d / f).exists()]
print(f'{len(want)-len(missing)}/{len(want)} present')
print('missing:', ' '.join(missing) if missing else 'none')
"
```

---

## For developers

### Layout

```
app/
  botc.py            engine: roles, night order, win conditions
  botc_agents.py     AI seat prompts (speak / whisper / nominate / vote / night)
  botc_server.py     FastAPI app + the entire browser UI, inline
  avalon.py          provider client: call_model_json, streaming, caching, usage
  model_registry.py  alias -> provider model ID tables
  static/botc/       3D city Web Worker (role art goes here, see above)
  logos/             per-model seat avatars
  games/             finished and aborted games (gitignored)
  test_botc.py       tests
keys/                API keys (gitignored, see above)
TABLE_PLAN.md        how real tables play, and what the arena changed to match
```

`botc_server.py` holds the UI as one inline HTML string rather than separate
asset files, which is why it is a large module. The running game is saved to
`app/.botc_autosave.json` after every change. Set `BOTC_AUTOSAVE` to another
path to run a second server, for example a test one, without touching the real
save.

`avalon.py` is the shared provider client: `call_model_json`,
`stream_model_text`, prompt caching and usage accounting all live there. It also
still carries the Avalon game logic it was named for, which this project does
not use; see Provenance.

### Tests

There is no pytest dependency. The suite is plain `test_*` functions:

```bash
python -c "import inspect, asyncio, app.test_botc as t; [ (asyncio.run(f()) if inspect.iscoroutinefunction(f) else f()) for n,f in inspect.getmembers(t, inspect.isfunction) if n.startswith('test_') ]; print('ok')"
```

### Provenance

Extracted from a larger multi-mode arena that also hosted Mafia, Secret Hitler
and Avalon. The extraction dropped `mafia.py`, `mafia_memory.py`,
`secret_hitler.py`, the multi-mode `server.py`, and `db.py` (a SQLite layer only
the seminar mode used). `agents.py` shrank from ~148KB of seminar-orchestration
machinery to the ~90-line `model_registry.py`, because the Clocktower code
referenced exactly four tables from it.

`avalon.py` came across whole and is the one remaining piece of dead weight: the
Clocktower arena uses only its provider-client layer, but the Avalon game logic
still ships alongside it. Splitting the two is the obvious next cleanup. It was
deliberately not attempted here, because the engine tests would not catch a
subtle break in the client layer.
