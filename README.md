# Clocktower Arena

A Blood on the Clocktower table where every seat is a different frontier model,
refereed by a human Storyteller through a browser UI.

Twelve model aliases are available; eight are dealt by default. Each seat keeps
its own private, subjective read of the table, talks to other seats in
one-on-one whispers the others never see, argues in public discussion, and
votes. Seats speak aloud through per-model ElevenLabs voices. Behind the town
square, a procedurally generated city renders in a Web Worker.

## Running it

```bash
pip install -r requirements.txt
```

```bash
uvicorn app.botc_server:app --port 8010
```

Then open <http://127.0.0.1:8010/>. There is no `__main__` block — launch it
through uvicorn.

For a run with no API keys and no network calls, POST to `/start` with
`{"use_llm": false}`; every seat is played by the built-in heuristic agent.

## API keys

Keys are read from a `keys/` directory at the repository root, or from the
environment if the variable is set. **`keys/` is gitignored** and must stay that
way — the files in it are live credentials.

| File | Environment variable | Used for |
| --- | --- | --- |
| `keys/openkey.txt` | `OPENROUTER_API_KEY` | Every model, via OpenRouter. The main path. |
| `keys/claudekey.txt` | `ANTHROPIC_API_KEY` | First-party Sonnet / Opus / Haiku |
| `keys/geminikey.txt` | `GEMINI_API_KEY` | First-party Flash / Pro |
| `keys/gptkey.txt` | `OPENAI_API_KEY` | First-party GPT aliases |
| `keys/11key.txt` | `ELEVENLABS_API_KEY` | Voice narration (optional) |

Nine of the twelve aliases are OpenRouter-only and will raise rather than
silently degrade if no OpenRouter key is present. Voice narration is the one
genuinely optional key: without it the arena runs silently.

## Character art

**The role icons are not in this repository, and the UI will show broken images
until you supply them.** Everything else works -- the game, the voices, the 3D
backdrop -- only the token art is missing.

They are left out deliberately. The icons are The Pandemonium Institute's
original visual assets, and [TPI's Terms of
Use](https://bloodontheclocktower.com/pages/terms-of-use) state you are "not
permitted to commercialise, monetise, or distribute the original visual assets
for Blood on the Clocktower", nor to "incorporate them into any digital tool or
app, online or otherwise". That rules out shipping them here regardless of
whether the project makes any money. The same policy does approve "use of the
original visual assets for your own personal use, fan art, or other creative
personal projects" -- so obtaining a copy for your own local install is fine.
Each user fetching their own copy is the arrangement the policy allows; this
repo redistributing them is not.

`ccc.png` **is** included: that is TPI's Community Created Content badge, which
the [Community Created Content
Policy](https://bloodontheclocktower.com/pages/community-created-content-policy)
explicitly grants permission to use.

### What to put where

Drop the files in `app/static/botc/`. The UI builds each path as
`/assets/<character_id>_<g|e>.webp`, where `g` is the good-team recolour and `e`
the evil one -- so `baron_g.webp`, `baron_e.webp`, and so on. Every role needs
both, because a role's alignment can change mid-game.

Twenty-two roles, the Trouble Brewing script:

| | |
| --- | --- |
| **Townsfolk** | `washerwoman` `librarian` `investigator` `chef` `empath` `fortuneteller` `undertaker` `monk` `ravenkeeper` `virgin` `slayer` `soldier` `mayor` |
| **Outsiders** | `butler` `drunk` `recluse` `saint` |
| **Minions** | `poisoner` `spy` `scarletwoman` `baron` |
| **Demon** | `imp` |

Plus one more, `custom.webp` -- the generic gold squiggle shown for a role the
UI does not recognise. That makes 45 files in total (22 x 2, plus `custom`).

Source them from the official Blood on the Clocktower app or the official
online Grimoire, both of which serve the current icon set. Save each at roughly
400x400 with transparency.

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

## The rainbow seats

Eight seats run the **same** model, `qwen/qwen3.8-flash`, through OpenRouter.
Running one model eight times rather than eight different ones is the point: it
leaves persona and private information as the only things separating the seats.

They are the default lineup, so pressing **5** deals them. All you need is
`keys/openkey.txt` (or `OPENROUTER_API_KEY`).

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

Each seat's colour is its identity throughout the UI -- avatar tile, nametag,
and the Qwen logo it wears. Supply `app/logos/qwen.png`; without it a seat falls
back to a text badge.

Personas describe *how* a seat argues, never what it knows and never its
alignment -- the game deals that. A persona that leaked team information would
hand the table a free read.

### Cost and speed

About **$0.0001-0.0002 per call** ($0.15/M in, $0.47/M out), so a full game runs
to a few cents. Turns come back in seconds.

An earlier version ran these seats against a local Ollama instance. It worked,
but the arithmetic did not: a ~5,000-token belief grimoire at the single-digit
tokens/sec an integrated GPU manages is roughly twenty minutes, which put a day
cycle into the hours. `BOTC_RAINBOW_MODEL` overrides the model if you want to
point the eight somewhere else.

### One thing to know about this model

Qwen3.8 Flash is a **reasoning** model, and on OpenRouter the reasoning shares
`max_tokens` with the answer. Measured: a 120-token call produced **zero
characters** -- it spent the whole budget thinking and returned an empty string,
which the strict-JSON path then burns retries on.

Two guards are in place, so this should not bite you:

* the eight aliases are pinned to `reasoning: {effort: "low"}`;
* `call_model_json` floors their budget at 1,600 tokens, because the tightest
  schema calls (vote, partner pick, night targets) ask for only 700 and have no
  room left for the JSON itself once reasoning has taken its share.

If you point `BOTC_RAINBOW_MODEL` at a non-reasoning model, both guards are
harmless -- a ceiling only costs the tokens actually generated.

## Layout

```
app/
  botc.py            engine — roles, night order, win conditions
  botc_agents.py     LLM seat agents (speak / nominate / vote / night / reflect)
  botc_server.py     FastAPI app + the entire browser UI, inline
  avalon.py          provider client layer — call_model_json, streaming, usage
  model_registry.py  alias -> provider model ID tables
  static/botc/       3D city Web Worker (role art goes here -- see above)
  logos/             per-model seat avatars
  test_botc.py       engine tests
keys/                gitignored; see above
```

`botc_server.py` holds the UI as one inline HTML string rather than separate
asset files. It is a large module for that reason.

`avalon.py` is the shared provider client — `call_model_json`,
`stream_model_text`, and usage accounting all live there. It also still carries
the Avalon game logic it was named for, which this project does not use; see
Provenance.

## Tests

No pytest dependency. The suite is plain `test_*` functions:

```bash
python -c "import inspect, asyncio, app.test_botc as t; [ (asyncio.run(f()) if inspect.iscoroutinefunction(f) else f()) for n,f in inspect.getmembers(t, inspect.isfunction) if n.startswith('test_') ]; print('ok')"
```

## Provenance

Extracted from a larger multi-mode arena that also hosted Mafia, Secret Hitler,
and Avalon. The extraction dropped `mafia.py`, `mafia_memory.py`,
`secret_hitler.py`, the multi-mode `server.py`, and `db.py` (a SQLite layer only
the seminar mode used). `agents.py` shrank from ~148KB of seminar-orchestration
machinery to the ~90-line `model_registry.py`, because the Clocktower code
referenced exactly four tables from it.

`avalon.py` came across whole and is the one piece of remaining dead weight: the
Clocktower arena uses nine symbols from it, all in the provider-client layer,
but the Avalon game logic still ships alongside them. Splitting the two is the
obvious next cleanup and was deliberately not attempted here — the engine tests
would not catch a subtle break in the client layer.
