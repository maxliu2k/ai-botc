# Table behaviour: planned fixes (on hold)

Status: **implemented** in 27b68ec (2026-09-25), with follow-ups:
- Tic suppression removed at the user's request: tics are welcome and fun to watch. Gone:
  the overused-words list, "don't open the way you did last time" (and `your_last_lines`),
  "don't copy pet phrases", and the "tendency, not a script" persona framing. Kept: one
  question max, no roll-call closers, one short paragraph, the rewritten personas.
- In the app, seats nominate *during discussion turns* after the ST announces nominations
  are open (the UI never calls `/st/ai/nominate`). The late-day speak prompt says to
  nominate if nominations are open, otherwise say who you'd nominate.

Originally written 2026-09-25 after storytelling a test game
myself and reading human games from The Megavoid: two Trouble Brewing games ("An Evil
Pair" and a Mayor-win game), one custom script (Everyone Can Play, by Ben Burns), one
Bad Moon Rising game (evil win) and two Sects & Violets games (both good wins). The
research is complete: six games in all. Ready to implement.

The goal: seats that play like real players, so the table can be used to test scripts.
The core problem: public discussion loops on demanding hard claims, which is not how
real tables play.

---

## What the human games showed

**Where the talking happens**
- Day 1 is mostly private chats. The public gathering before nominations was about a
  minute. Ours: public discussion is the main event (24 turns).
- Players build a small "circle of trust" by trading roles 1:1 ("role swap").
- Lines are short, messy and social: most are fragments under 15 words, with jokes,
  forgetting, and death flavour. Ours average 35 words, each a finished argument.

**Claims are about timing and role, not a ban**
- Low-risk roles claim early (Saint, Recluse; a Librarian confirmed the Saint in
  public), which lets the table count Outsiders.
- Info roles tend to share privately first.
- When someone declines to share, the table accepts it and moves on. No pile-on.
- Late in the game the table goes around and hard-claims, because the day count
  demands it.

**Good players lie too**
- A Mayor claimed Saint all game as cover. A Washerwoman told people she was the
  Undertaker to protect the real one (and the Demon killed based on the leak).

**Public talk is working out the setup, not interrogation**
- "Has anyone heard of any outsiders?" leads to Outsider counting, then "Baron world?",
  then what a Chef 1 implies (evil pair adjacent, or a Recluse next to one of them).

**Nominations are how you pressure and gather information**
- Day 1 of game 1: three nominations, 3 votes each, nobody executed. Normal.
- People nominate to hear someone out, including "I don't think we should execute
  today, I just want to hear from you" (0 votes, by design).
- The nominee can still decline to claim.
- Self-nomination: the Recluse nominated himself on Day 1 to clean up information.
- Deliberate confirmations: the Librarian nominated the Virgin, died, confirmed both.

**Executions are chosen for what they teach, and days are counted**
- They executed the already-confirmed Chef so the Undertaker could check her; a Virgin
  claimant who didn't trigger accepted execution to resolve the question.
- They count days ("we have to execute today and tomorrow"), and regret mistakes
  ("we should have killed someone yesterday"). A no-execution day is a counting decision.
- At final 3 they arranged a tied vote so nobody died and the Mayor won.

**The dead carry the game**
- A dead Librarian ran most of the late-game analysis; a dead Undertaker revealed
  their results. Ghosts talk constantly; they just can't nominate.

**Evil played like ours now does**
- The Demon took one bluff; the Minion took another from the Demon's three. The Poisoner
  hit the Fortune Teller every night; the Demon killed whoever leaks exposed.

**What the custom-script game added** (Everyone Can Play; confirms everything above)
- Soft claims have a vocabulary. "Are you top three?" (one of the first-night info
  roles at the top of the sheet) lets people narrow a role without hard-claiming it.
- The day again opened with "any starting info? any outsiders? Baron world?"
- Outsiders time their claim: the Moonchild planned to come out at the end of Day 1,
  once the Outsider count was known, so a double claim would expose a liar.
- Two linked players (Grandmother and her Gambler grandchild) publicly kept it
  ambiguous which was which, so the Demon faced a 50/50.
- Resources are weighed out loud. They executed the Grandmother rather than confirm
  the Fool, because executing the Fool would use up the Fool's extra life. Later they
  executed the Moonchild on purpose so his death ability would point at someone.
- Players question their own information. A Fortune Teller getting "yes" every night
  concluded he was probably drunk; the table built worlds around that.
- They read voting behaviour. "The two evil people want to tie it" was said out
  loud, and an accused player self-nominating to get ahead of the heat was named as a
  known evil move.
- Evil plans the timing of its abilities. The Imp decided to "fly under the radar" as
  a Fortune Teller; the Assassin held its kill for the final four.
- Evil used a public ability as cover: the Assassin claimed Slayer (one of the Demon's
  bluffs) and "shot" the Demon, which of course did nothing, to look good.
- Dead players again did much of the reasoning, including a dead Gambler working out
  the order of that night's deaths.

**What the Bad Moon Rising game added** (evil won; the first loss for good)
- **Who talked to whom is public, and it's evidence.** A player spotted that someone
  hadn't had a single private chat yet, so couldn't have received bluffs from the
  Demon. Later, "did he private talk with anybody?" was asked on a nomination. Our seats
  only ever see their own talks, not who paired with whom.
- The norm against grilling is stated outright: one player said they didn't want to
  grill people and would let them keep their secrets.
- Soft claims again: "a more or less passive role", "a more or less useful role".
- A circle of trust with a mechanical test: three players agreed to execute one of
  them, reasoning that survival would confirm all three.
- **Evil exploited the town's own habits.** A Minion (the Godfather) claimed Moonchild,
  an Outsider, because the town executes Outsiders for their death abilities. The town
  duly executed him on Day 1, and his fake Moonchild "pick" made a good player look
  suspicious.
- Evil coordination can fail. The Demon planned not to talk to its Minion until Day 2
  or 3, and the Minion never managed to pass on what it knew. The Lunatic spent the game
  wondering whether it was the real Demon, reasoning from which of its kills landed.
- The town reasoned about mechanics from outcomes: counting deaths per night to work out
  which Demon was in play, and a resurrection "hard confirming" it.
- Good lost the count. "We have to kill the demon today or tomorrow" came too late, a
  day was spent with no execution, and a crucial vote failed to tie. At the end the
  turned-evil Goon openly told the Demon "let's tie it".

**What the Sects & Violets game added** (good won on the final day)
- **Why info roles hold their info, in the players' own words:** the Clockmaker was told
  not to announce a number straight away, because evil can then shape its kills and
  claims so the number fits. Holding info isn't only self-protection; it denies evil
  the chance to build a world around it.
- **Good makes noise to protect the real info.** On the Juggler's day, nearly everyone
  made public "juggles", most of them jokes, so evil couldn't tell who the real Juggler
  was. The same idea as a cover claim, done by the whole table.
- **Evil coordinated fully and planned ahead.** The Demon talked to both Minions on
  Day 1 and split the three bluffs. A Minion laid out a "three-day plan" to be
  executed on Day 3 to gain trust.
- **The Demon chose kills to keep the frames alive:** it killed players who weren't
  coming up in conversation, leaving the suspected ones for the town to execute.
- **Fake info is hard to make.** The evil Savant complained about inventing daily
  statements, and the fake Mathematician's numbers were what eventually gave the Demon
  away ("just throwing out random numbers"). Evil seats need to invent info that fits
  their claimed ability, and keep it consistent.
- **Final day: everything goes public.** "Everything should be made public, it's the
  last day." Then a mix of mechanical and social reads ("socially she doesn't read
  evil") decided it. Hand-reading again: "people said it's Cameron, then raised their
  hands for Trey".
- Owning a mistake: the Snake Charmer made a noise at night and went straight to the
  player who heard it to explain.

**What the second Sects & Violets game added** (good won)
- **Good players manipulate the Demon's kills.** The Klutz acted suspicious on purpose
  so the Demon would leave him alive as a frame. The Sweetheart told people she had a
  one-time ability she'd use "tonight", as bait for a night kill. This is the other
  side of the Demon's keep-the-suspects-alive strategy.
- **Keeping evil guessing about which roles are gone.** A player sacrificed herself
  on Day 1 and still wouldn't name her role, because she didn't want evil to learn it
  was no longer in play.
- **Info shared privately, never publicly.** The Dreamer gave her results only to
  players she trusted, saying evil could use them to twist the story.
- **Evil caught by fitting too neatly.** An evil player confirmed a role the Dreamer
  said she'd seen for him ("yes, I'm the Flower Girl"), and it was held against him.
  The table also said out loud that things coming together too well was suspicious.
- **Unusual plays are read as signals.** The town debated a deliberate Day 1
  no-execution to test for the Vortox, with the odds argued out loud, and some called
  it suspicious because it wasn't how that player usually plays.
- The Demon counted too: skipping a night kill to leave four alive and shift the final
  day was read as a deliberate Demon move.
- Self-nomination as sacrifice again ("there are more important roles").

---

## Fixes

### 1. Table norms (new `TABLE_NORMS` block, appended to `RULES` in `app/botc_agents.py`)
About 150 words. Content:
- Most real talk happens in private: soft claims, role swaps with someone you trust,
  a small circle of trust.
- Claim timing depends on role: low-risk roles often claim early; info roles share
  privately first; everyone claims when the day count demands it (late game).
- If someone declines to share, accept it and move on. Pressure comes through
  nominations, not repeated demands.
- In public, reason about which setups fit: Outsider count, Baron worlds, what a
  claimed number implies.
- Nominate to hear someone out; failed votes are normal. Vote yes only if you'd be
  happy to see them die today.
- Good players may use a cover claim to protect a fragile or valuable role, and
  reveal it when it matters.
- Count the days: how many executions good can afford before evil wins at two alive.
- Soft claims can be partial: "I'm top three", "I'm an Outsider", "I wake every
  night", "I got info on night one only". (From the custom game.)
- Consider whether your own information could be wrong (Drunk, poisoned) and say so
  when the pattern suggests it. (From the custom game.)
- Read voting behaviour, not just words: who rushes, who ties a vote, who avoids
  voting. (From the custom game.)
- Why info roles hold info early: announcing it lets evil fit its claims and kills
  around it. Good can also add noise (vague or joke claims) to hide who really has
  the info. (From the Sects & Violets game.)
- On the final day, everything goes public. (Sects & Violets.)
- Good can influence the Demon's night kills: looking a little suspicious can keep
  you alive as a frame; hinting at an ability can bait a kill onto a low-value role.
  And a claim that fits other people's info too neatly deserves suspicion.
  (Second Sects & Violets game.)

For evil seats specifically (their night-kill and bluff prompts):
- Kill players nobody is talking about, and leave the suspected ones alive for the
  town to execute. (Sects & Violets.)
- If your claimed role gets information, invent information that fits its ability
  exactly, and keep it consistent day to day. Sloppy
  fake info is what caught the Demon in the Sects & Violets game.

### 2. Shape of the day (speak prompt: `speak_prompt` and `act(kind="speak")`)
- Tell the speaker how far into the day it is ("public turn 3 of about 10").
- Stage-aware ask: early = react, give a read, or a setup theory; late = who you'd
  nominate and why, or whether to hold off today.
- 1-2 short sentences. Fragments and the occasional joke are fine.
- Private-talk prompt: one line saying trading roles with someone you trust is normal.

### 3. Moderator (`_director_pick` in `app/botc_server.py`)
- Drop the priority on "a player whose claim is in question" and "a player sitting on
  information the table needs". That priority feeds the interrogation loop.
- Right of reply once, not endless back-and-forth.
- End when the talk starts repeating or is just demanding claims.
- Cap from 3x living to about 1.5x living (12 at 8 players); tell it the day's real
  argument happens in nominations.
- Include dead seats as eligible speakers (see 5).

### 4. Nominations and votes (`nominate_prompt`, `act(kind="vote")`)
- Nomination: "nominate to hear from someone", "nominate yourself" (a spent or low-risk
  role cleaning up information) and "no nomination from me today" are all valid.
  Currently the menu lists only *other* living players.
- Vote: yes only if you'd execute this person today.
- **Bug:** the vote prompt names the nominee by the engine's 0-based index ("execute
  seat 3" when it is seat 4). Use `_seat_out` plus the name.
- **Bug:** the vote prompt says "you updated your memory just before this vote"; the
  server deliberately skips that update. Remove the line.

### 5. Dead seats take part (new; more than a prompt change)
Since the initial commit, the moderator and private-talk pairing only consider living
seats, so the dead fall silent after their dawn final words. A dead Undertaker or
Ravenkeeper can't share what they learned after that one line.
- Moderator: dead seats are eligible speakers.
- Whispers: dead seats can send and receive them.
- They still can't nominate, and keep their one ghost vote.
- **Bug:** the ST chat tells a dead seat "You still take part in the discussion and
  may nominate". The dead can't nominate in the real rules; fix the wording.
- Needs its own testing: whispers with dead seats, moderator fairness, turn cap.

### 6. Day count in context (`_seat_status`)
- Do the arithmetic players do in their heads: alive count, and how many executions
  good can afford before evil wins at two alive.

### 6b. Who talked to whom: tried and removed
- Seats were shown each private-talk turn's pairings. Realistic, but dwarkeshsp/clocktower
  built the same list (v15) and removed it (v16): evil's win rate fell from about a third to
  4/19 and 4/20, because models never stop whispering to their teammates first. Our test game
  showed the same pairing habit.
- Extra norm: executing a claimed Outsider for their death ability can be exploited by
  a Minion faking that Outsider, so weigh it.

### 6c. Whispers replaced paired talks
- Taken from dwarkeshsp/clocktower (MIT). One click runs 5 rounds. Each round every seat, the
  dead too, may send one whisper to one or two players, or nothing.
- Everyone writes at once, so a reply waits for the next round. The upstream repo uses 3 waves per
  round, which allows replies within a round but triples the wait.
- There is no pairing or consent. A three-way talk is a whisper addressed to two people.

### 6d. The moderator was replaced by shuffled turns
- Section 3 is history: the moderator model is gone. Each discussion is 2 rounds (`TownSquare`).
- Every seat, the dead too, gets a turn in shuffled order and may pass.
- A living seat that was just named replies next, at most once a round.
- A round where nobody speaks ends the discussion.
- Public role claims are allowed; the claiming norm above covers when they tend to happen.

### 7. Personas (`RAINBOW_IDENTITIES` in `app/model_registry.py`): **needs approval**
Four of eight personas are interrogators, which feeds the loop.

| Seat | Now | Proposed |
|---|---|---|
| Red | blunt, pushes for decisions | unchanged (one pusher is realistic) |
| Orange | draws quiet players out with direct questions | warm and funny, builds a circle of trust in private |
| Yellow | cheerful, "a little scattered" (source of the crayon gag) | cheerful and chatty, remembers every claim |
| Cyan | precise, asks for specifics | the table's theorist: thinks out loud about which setups fit |
| Blue | organiser, tracks who hasn't spoken | cautious, keeps info close and shares it privately |
| Green, Purple, Magenta | - | unchanged |

### Not planned
- Leave out the inexperienced moments (the "I don't know" defence, asking whether you
  can vote for yourself). That's realism you don't want when testing scripts.
- Physical tells (a player laughed when drawing their token and was suspected for it)
  have no equivalent for the seats.
- Reads based on how someone usually plays across games ("that's not how he normally
  plays") would need memory across games. Possible later, not part of this plan.

---

## Custom scripts (future work, separate from the fixes above)

The engine only runs Trouble Brewing. The Everyone Can Play game shows what custom
scripts will need, as a checklist for when that work starts:
- **Load a script** in the official role JSON format and use it for the script sheet,
  the night order and the Demon's bluffs. `CharacterDef` already follows that schema.
- **Night prompts for new actions.** Every character that chooses at night needs an
  action the seat can be woken for: Gambler (guess a player's character; dies if
  wrong), Assassin (one kill per game, ignores protection), Moonchild (on death,
  choose a player; they die if good). Today `_night_action_request` only knows the
  Trouble Brewing actions.
- **Private questions to the Storyteller.** The Artist asks one yes/no question. The
  ST chat can carry it, but the seat has to know it may ask, and when.
- **Rule clarifications.** Players asked the Storyteller mid-game which deaths resolve
  first at night. With new characters, seats will need the night order, and jinxes,
  in their script sheet.
- Most rulings (Fool surviving, Grandmother dying with the grandchild, the Moonchild's
  pick) stay with the Storyteller in ST mode, as they do now.

From the Bad Moon Rising game:
- **Public day abilities beyond the Slayer.** The Gossip makes a public statement each
  day, and it kills someone that night if it's true. `TABLE_PROCEDURE` only covers the
  Slayer's shot; it needs a general form ("I use my ability: ...").
- **Seats that believe they're something else.** The Lunatic is told it's the Demon,
  gets fake Minions and bluffs, and "kills" every night to no effect. ST mode can handle
  this by the ST giving it Demon-style info in chat, but the seat's context must show
  the believed character (it already does for the Drunk) and its night prompt must
  offer a kill.
- **Alignment changes mid-game.** The Goon turned evil when the Demon picked it. The ST
  can flip alignment today (`toggle_alignment`), but the seat then needs to be told, and
  to learn its new team, the way evil seats learn theirs at setup.
- **Several possible Demons.** Players infer which Demon is in play from how many die
  each night. The script sheet covers the abilities; nothing else needed.

From the Sects & Violets game:
- **Nominating and executing the dead.** Under the Vortox (good must execute every
  day), the town executed an already-dead player to meet the requirement without
  losing anyone. Dead players can be nominated under the real rules; today the
  nomination prompt only lists living players. Rarely matters on Trouble Brewing.
- **A Demon changing character.** The Pit-Hag turned the Vortox into a Vigor Mortis.
  Like the Goon's alignment change, the seat must be told its new character, and its
  night prompt must change with it.
- **Good characters gaining abilities.** The Philosopher chose to become the Dreamer;
  the seat's believed character and ability text must update when that happens.
- **Public day statements**: the Juggler's juggles are another case for the general
  "I use my ability: ..." procedure.

From the second Sects & Violets game:
- **Madness.** The Mutant is executed if it claims to be an Outsider, and the
  Cerenovus makes a player "mad" about being a character. Seats need to be told what
  they must act mad about, and the prompt must make the penalty clear.
- **The Demon moving into another player.** The Fang Gu jumped into the Klutz, who
  became an evil Fang Gu mid-game. Same need as the Goon and Pit-Hag: the seat must be
  told its new character and team.
- **Death-triggered choices.** The Klutz, like the Moonchild, must pick a player when
  it dies. Needs a prompt at the moment of death.

---

## How to test

1. **Replay Day 1 from a fixed position.** Rewind the saved game by removing the day's
   public lines; memory doesn't consolidate until nightfall, so the position is exact.
   Compare against the two earlier runs: hard-claim demands, words per line, questions,
   whether the moderator ends before the cap, whether talk reaches nomination candidates.
2. **Full game on a test server** (separate port plus `BOTC_AUTOSAVE`, so the live save
   is untouched): night info via ST chat, a set of whisper rounds, a short discussion,
   nominations with the UI's accusation/defence/vote rite and `record_nomination`,
   executions and night deaths through to the end. This also re-checks the earlier
   fixes: bluff sharing, the phase line, recorded nominations and deaths, everyone
   paired, memory rules.

The ST client used for the earlier test lives in an old session scratchpad
(`st.py`, `ws_log.py`, `latency_probe.py`); worth moving into the repo as a script if
this becomes routine.

---

## Already done (for context)

| Commit | Change |
|---|---|
| 621bcdd | Demon shares bluffs; script sheet and own ability in every prompt; colour pronouns |
| 9f92f37 | Personas as tendencies, anti-repetition, own last lines in context |
| 27f76dc, 082d6cc | Moderator on the seats' model at minimal reasoning; schema fix for Meta |
| 0c9bfdb | Next speaker picked while the current voice plays |
| 8e89d28 | Phase line, memory rules, nominations and deaths recorded, everyone paired, shared OpenRouter client, thinking signals |
| 54a31b9 | Five thinking colours |
