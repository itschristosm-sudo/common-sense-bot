# Game Updates Bot

Posts official game updates (patch notes, hotfixes, maintenance, seasons, news) for about 166 games
into Discord, one channel per kind of game, through webhooks. Each channel keeps a pinned list of
its games up to date.

Runs every 30 minutes on GitHub Actions (`.github/workflows/game-updates.yml`). Standard library
Python only, nothing to install.

## How it works

* `config/games.json` lists the games, their genre and where their updates come from:
  `steam` (the developer's Steam announcements), `feed` (RSS/Atom), `json` (a JSON API or JSON
  embedded in a page) or `scrape` (a list read from an official page).
* `config/settings.json` holds the genres and their channels (`channels`: genre -> webhook key),
  the role each genre pings (`genre_roles`), which kinds of update ping (`ping_kinds`, here patch
  notes, hotfixes and big updates), the look of a post (`post_style`: `card` = game as the author,
  big picture, short summary, link to the full notes), limits and filters.
* Each run fetches every source, keeps what is new, skips ads and noise (sales, merch, award
  campaigns, ban lists, esports match days, streams), and posts in time order to the channel of
  each game's genre. Several updates of one game share one message.
* `state/state.json` remembers what was already posted. The job commits it back after each run.
* A run gives all sources together 25 seconds (`limits.fetch_seconds`; full article texts get
  `limits.enrich_seconds`). A site that is slower is skipped and asked again next run, so a run
  stays inside one billed GitHub minute. The run log ends with the time taken and the slowest sources.
* A source seen for the first time posts at most its newest item (silently) and remembers the rest,
  so adding a game never floods the channel.

## Commands

```
python -m gub run [--dry-run] [--only key1,key2]   # fetch and post (dry run posts nothing)
python -m gub check [--only key]                   # health table of every source
python -m gub preview --game cs2 [--full]          # print the message a game would get
python -m gub board [--init [--missing]]           # refresh / create the pinned list of each channel
python -m gub backfill [--days 7] [--channels k1,k2] [--dry-run]   # one-off for new channels: note, past week, list
python -m gub validate                             # check the catalog, channels and roles
python -m unittest discover -s tests               # tests
```

On GitHub, Actions > Game updates > Run workflow runs `run` by default; choose `backfill` or
`board-init` there for the one-off commands.

The backfill is meant to run right after switching to new channels. It posts, per channel, a
note that pings the channel's role once, then the latest already-known update of each game from
the past week (quietly, at most 15 per channel, newest games first), then the pinned list. New
updates the bot has not handled yet are left to the next normal run (they ping as usual), and so
are games whose latest post is already in that channel. Its progress is kept per channel in
`state.json` (`backfill`), so running it again only finishes what an earlier attempt left undone.
If a channel is ever recreated, delete its entries under `backfill` and `board` > `channels` in
`state.json`, then run `python -m gub backfill --channels <key>`. `--dry-run` previews exactly
what a real run would send.

If the webhook of a channel is missing from the secret or was deleted, the other channels keep
posting, that genre's sources wait (they are not read), and the job ends with exit code 2 so the
run shows red on GitHub. A leftover single-channel key (`updates`) never takes a genre's place
while there are several channels. A job always starts from the newest saved state, and it fails
loudly if its state could not be saved.

If a channel's pinned list gets deleted, Run workflow > `board-init` posts a new one for that
channel only; pin it. `board --init` without `--missing` replaces every list and deletes the old
ones, also when it fails part-way.

The webhook URLs come from the `DISCORD_WEBHOOKS` secret: a JSON object with one URL per channel
key, e.g. `{"shooter": "<url>", "rpg": "<url>", ...}` (a bare URL still works for a single
channel). Locally they are read from `../secrets/game-updates-webhooks.json`.

## Adding a game

Add an entry to `config/games.json`, for a Steam game for example:

```json
{"key": "my-game", "name": "My Game", "genre": "shooter", "sources": [{"type": "steam", "appid": 123456}]}
```

then run `python -m gub validate` and `python -m gub check --only my-game`.
