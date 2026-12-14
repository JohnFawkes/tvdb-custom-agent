# tvdb-custom-agent

An unofficial, self-hosted **Plex custom metadata provider** that gets TV
metadata from the **TheTVDB v4 API**, using your own TheTVDB API key.

> This is an independent community project. It is not affiliated with,
> endorsed by, or supported by TheTVDB, Plex, IMDb, TMDB, Rotten Tomatoes or
> MDBList. Please don't contact them for help with it.

Plex is dropping its built-in TVDB support. Plex Media Server 1.43.0 and later can
use custom metadata providers instead (see the
[Plex docs](https://developer.plex.tv/pms/index.html#section/API-Info/Metadata-Providers)).
This project is one of those providers. Run it next to Plex, point Plex at it, and
your TV libraries get show, season and episode metadata from TheTVDB again,
**with every TVDB episode ordering**: aired, DVD, absolute, alternate, regional,
alternate DVD and alternate 2. You can choose the ordering **per library and per show**.

## Features

- Full Plex provider API: provider root, `GET /library/metadata/{ratingKey}`,
  `/children`, `/grandchildren` (paged), `/images`, and `POST /library/metadata/matches`
  (automatic and manual "Fix Match").
- Shows: title, original title, summary, first-aired date, year, content rating
  (per `X-Plex-Country`), runtime, studio, networks, genres, country, cast and crew,
  posters, backgrounds, clear logos, theme music, and IMDb/TMDB/TVDB GUIDs.
- Seasons: titles (including named seasons), posters, summaries, air dates.
- Episodes: titles (plus the original-language title), summaries, air dates,
  runtime, stills, cast, guest stars, directors, writers, producers, content
  rating, and IMDb/TMDB GUIDs. Plex refreshes a show through its seasons and never
  asks for single episodes, so the agent includes these details in every season it
  returns.
- Ratings: IMDb ratings for shows and episodes from IMDb's free public dataset
  (no key needed). With an optional TMDB key you also get TMDB ratings, and any
  TMDB/IMDb ids TheTVDB lacks are filled in. With an optional MDBList key, shows
  get Rotten Tomatoes critic and audience scores with Plex's own icons: a fresh
  tomato, the Certified Fresh badge, or a green splat for critics, and an
  upright or spilled popcorn bucket for audiences.
- Translations: follows `X-Plex-Language` (for example `de-DE`), with fallback
  languages for anything TVDB hasn't translated.
- Episode orderings:
  - **Per library**: each ordering is its own Plex agent, so you pick the
    ordering in the library's **Agent** setting. **Register in Plex** (admin page
    or CLI) adds the agents for you. You can define your own profiles too.
  - **Per show**: Plex's own **Episode ordering** setting on each show lists the
    orderings TheTVDB has for it. You can also set overrides in the agent.
- Matching: by title and year, `{tvdb-12345}` / `{imdb-tt…}` / `{tmdb-…}` tags in
  folder names, TVDB/IMDb/TMDB GUIDs, season and episode numbers, or air date.
  The year comes from Plex or, failing that, the folder name (`Tracker (2024)`),
  and a show that first aired more than two years away from it is never matched
  automatically. When TheTVDB's search finds nothing for a title, the agent tries
  shorter searches and, with `TMDB_API_KEY` set, TMDB's title search (TMDB
  records the TheTVDB id of most shows; the agent checks that TheTVDB's names
  for that id match).
- A small admin web page (`/admin`) for searching shows, seeing which orderings
  each one has, and setting per-show overrides.
- Optional [multi-user mode](#hosting-it-for-others-multi-user-mode): host one
  agent for many Plex servers. People sign in with Plex, get a private agent URL,
  pick the features they want, set their own per-show episode orderings and
  bring their own MDBList key; everyone shares your TheTVDB key and cache.
- Works with [Kometa and TitleCardMaker](#kometa-and-titlecardmaker): items carry
  TVDB/IMDb/TMDB GUIDs, and Fix Match accepts `tvdb-<id>` like Plex's own agents.
- In-memory caching with request coalescing, TVDB token renewal, and retries.

## Requirements

- Plex Media Server **1.43.0 or newer** (custom metadata providers).
- A **TheTVDB v4 API key** from <https://thetvdb.com/api-information>. If it is
  a "user-supported" key, you also need your subscriber **PIN**.
- Docker, or Python 3.11+.
- Plex must be able to reach the agent over HTTP. TVDB image URLs are public, so
  Plex clients load artwork straight from TheTVDB.

## Quick start (Docker)

Images for `linux/amd64` and `linux/arm64` are published to the GitHub Container
Registry as `ghcr.io/johnfawkes/tvdb-custom-agent`:

| Tag | Built from |
|---|---|
| `latest` | the `main` branch |
| `1.2.3`, `1.2` | release tags `v1.2.3` |
| `sha-<commit>` | every published commit |

Get the compose file into an empty folder:

```bash
mkdir tvdb-agent && cd tvdb-agent
```

```bash
curl -fsSLO https://raw.githubusercontent.com/JohnFawkes/tvdb-custom-agent/main/docker-compose.yml
```

Create a `.env` file next to `docker-compose.yml`:

```dotenv
TVDB_API_KEY=your-key
# TVDB_PIN=1234
ADMIN_TOKEN=pick-a-long-random-string
# TVDB_AGENT_TAG=1.2.3     # pin a release instead of latest
# TVDB_AGENT_PORT=8000     # host port
# PUID=1000                # user/group that owns ./data
# PGID=1000
```

```bash
mkdir -p data config
```

```bash
docker compose up -d
```

The container runs as UID/GID 1000 by default. Set `PUID` and `PGID` in `.env` if
`./data` belongs to a different user. The agent must be able to write there to
save per-show overrides. Put an optional `config.yaml` in `./config`.

Check that it runs: `http://<host>:8000/health` should return `{"status":"ok",…}`,
and `http://<host>:8000/` should return a `MediaProvider` document.

To update, run `docker compose pull` and then `docker compose up -d`.

Without compose:

```bash
docker run -d --name tvdb-agent --restart unless-stopped -p 8000:8000 -e TVDB_API_KEY=your-key -e ADMIN_TOKEN=change-me -v "$PWD/data:/data" ghcr.io/johnfawkes/tvdb-custom-agent:latest
```

### Building the image yourself

From a clone of this repository, uncomment `build: .` in `docker-compose.yml`
and run `docker compose up -d --build`, or:

```bash
docker build -t tvdb-custom-agent .
```

The [`docker` workflow](.github/workflows/docker.yml) builds the image on every
pull request and runs a smoke test with `docker-compose.yml`. It publishes to
GHCR from `main` and from `v*.*.*` tags.

### Without Docker

```bash
pip install .
```

```bash
TVDB_API_KEY=your-key tvdb-agent --port 8000
```

## Adding it to Plex

The easiest way is **Register in Plex** on the admin page
(`http://<agent-host>:8000/admin`), or the same thing from the command line:

```bash
docker exec tvdb-agent tvdb-agent register-plex --plex-url http://192.168.1.10:32400 --token YOUR_PLEX_TOKEN --agent-url http://192.168.1.10:8000
```

This adds one Plex **agent** per episode ordering. By default those are
"TVDB Custom Agent - TVDB default order", "… - DVD order", "… - Absolute order",
plus every profile in your `config.yaml`. Use `--all` for every TVDB ordering, or
repeat `--profile NAME` to choose. Running it again is safe: it updates the URL
and name of agents that already exist.

- `--plex-url` is Plex as the **agent** reaches it.
- `--agent-url` is the agent as **Plex** reaches it. If Plex runs in Docker,
  `localhost` inside the Plex container is not the agent. Use the host's LAN IP,
  or put both containers on one Docker network and use `http://tvdb-agent:8000`.
- The token is the server owner's
  [X-Plex-Token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).
  Set `PLEX_URL`, `PLEX_TOKEN` and `PUBLIC_URL` to avoid passing them each time.

Then, in Plex, open a TV library's **Edit Library > Advanced > Agent**, pick the
ordering the library should use, save, and run **Refresh All Metadata**.

Good to know before you switch a library:

- **The agent has to be the library's agent.** Fix Match in a library that uses
  Plex's own agent can list this agent's results, and Plex accepts the match,
  but it never fetches metadata from the agent for that show.
- **Plex removes the shows from their collections** when a library switches
  agents, and on every Fix Match. Re-add them afterwards (Kometa can do this
  once it supports custom agents; see [Kometa and TitleCardMaker](#kometa-and-titlecardmaker)).
- **Watch history is kept.**
- **Large libraries:** if some shows still say "Updating Metadata" after a long
  time, or many episodes have no title, restart Plex and run **Refresh All
  Metadata** again. Plex's metadata queue can stall during a big switch.

These steps were tested against Plex Media Server 1.43.5.

### Registering by hand (Plex API)

1. Register the provider. Use the root URL, or a profile URL such as
   `http://agent-host:8000/profiles/dvd`, URL-encoded in `uri`. Plex answers
   `409` if a provider with the same identifier already exists. In that case,
   change its URL with `PUT /media/providers/metadata/{id}?uri=…`.

   ```bash
   curl -X POST "http://PLEX:32400/media/providers/metadata?uri=http%3A%2F%2Fagent-host%3A8000&X-Plex-Token=TOKEN"
   ```

2. Create an agent (provider group) with that provider as the primary:

   ```bash
   curl -X POST "http://PLEX:32400/media/providers/metadata/group?title=TheTVDB&primaryIdentifier=tv.plex.agents.custom.tvdbcustomagent&X-Plex-Token=TOKEN"
   ```

3. Choose the agent in the library's settings, or call
   `PUT /library/sections/{id}?agent=<identifier>&metadataAgentProviderGroupId=<group id>`.
   Then run **Refresh All Metadata**.

## Episode ordering

TheTVDB keeps every alternative numbering of a show as a separate set of seasons.
This provider exposes all of them.

| Order | Profile URL | Plex `episodeOrder` id |
|---|---|---|
| Series default (usually aired) | `/` | — |
| Aired | `/profiles/aired` | `tvdbAiring` |
| DVD | `/profiles/dvd` | `tvdbDvd` |
| Absolute | `/profiles/absolute` | `tvdbAbsolute` |
| Alternate | `/profiles/alternate` | `tvdbAlternate` |
| Regional | `/profiles/regional` | `tvdbRegional` |
| Alternate DVD | `/profiles/altdvd` | `tvdbAltdvd` |
| Alternate 2 | `/profiles/alttwo` | `tvdbAlttwo` |

### Per library: pick the agent

Plex doesn't show a separate "Episode ordering" setting in the library settings
for custom agents. In Plex 1.43.5 the list of library settings is fixed by Plex,
and it refuses `showOrdering` on libraries that use a custom agent. So each
ordering is its own agent, and the library's **Agent** setting is where you
choose the ordering:

| Agent in Plex | Provider URL |
|---|---|
| TVDB Custom Agent - TVDB default order | `http://agent:8000/` |
| TVDB Custom Agent - DVD order | `http://agent:8000/profiles/dvd` |
| TVDB Custom Agent - Absolute order | `http://agent:8000/profiles/absolute` |

After switching a library to another agent, run **Refresh All Metadata**. Plex
matches the shows again with the new agent and renumbers the episodes. Each
profile has its own identifier (`tv.plex.agents.custom.tvdbcustomagent.dvd`), so
the show GUIDs change with the agent.

To set a library-wide language, a custom agent name, or library-specific show
overrides, define your own profiles in `config.yaml`. **Register in Plex** adds
them as agents too.

```yaml
profiles:
  anime:
    title: "TheTVDB (Anime)"
    episode_order: absolute
    show_overrides:
      12345: aired     # this one show uses aired order in the anime library
```

If a show doesn't have the agent's ordering, the provider uses the show's
default ordering, so a DVD library still works for shows without a DVD order.
Set `fallback_to_default_order: false` to turn this off.

### Per show

1. **In Plex**, open the show's **Edit > Advanced > Episode ordering**. Plex
   fills this list from the orderings TheTVDB has for that show, such as
   "TheTVDB (Aired)", "TheTVDB (DVD)" and "TheTVDB (Absolute)". It also offers
   **Library default**, which means the ordering of the library's agent. Pick
   one, save, and run **Refresh Metadata** on the show. Plex then asks the
   agent for that ordering (`episodeOrder=tvdbDvd`).
2. **In the agent.** These overrides win over everything else, including the
   ordering chosen in Plex:
   - in `config.yaml`, under `show_overrides` (all agents) or under a profile's
     `show_overrides` (that agent only), keyed by TVDB series id;
   - or at runtime on the admin page `http://agent:8000/admin`, or through the API:

     ```bash
     curl -X PUT -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{"order":"dvd"}' http://agent:8000/admin/api/overrides/global/72108
     ```

     Use a profile name instead of `global` to scope the override to one agent.
     Runtime overrides are saved in `DATA_DIR/overrides.json`.
3. **On the account page** (multi-user mode only). Each user can set an
   ordering per show for their own agent URL. It wins over both of the above,
   for that user only.

After you change an ordering, run **Refresh Metadata** on the show in Plex. The
new numbering applies on the next refresh.

### Which ordering wins

1. In multi-user mode, the user's own per-show override from the account page
2. Per-show override for this agent's profile (runtime, then `config.yaml`)
3. Global per-show override (runtime, then `config.yaml`)
4. The show's **Episode ordering** in Plex, sent as `episodeOrder`. It's ignored
   if the profile sets `honor_plex_episode_order: false`. "Library default" sends
   nothing.
5. The `episode_order` of the agent the library uses
6. The show's TVDB default ordering

The admin page shows, for each provider URL, which ordering a show will use and why.

## Hosting it for others (multi-user mode)

One agent can serve many Plex servers. In multi-user mode it uses your TheTVDB
key and one shared cache for everybody, so a show that one person's Plex has
already loaded costs nobody another TheTVDB request. People don't need their own
TheTVDB key and don't run anything themselves:

1. They open `PUBLIC_URL/account` and **sign in with Plex**.
2. They get a private agent URL, `PUBLIC_URL/u/<secret>`, plus one per ordering
   (`…/u/<secret>/profiles/dvd`). **Add to Plex** adds them to a server they own
   (the server needs Plex Remote Access, so the agent can reach it), or they copy
   the URLs into Plex by hand.
3. They choose the features they want: IMDb ratings, TMDB ratings and ids,
   Rotten Tomatoes scores, the Certified Fresh badge, episode cast and crew,
   theme music and season titles. They can only turn off what the server offers.
4. Rotten Tomatoes scores use **their own MDBList key**, entered on the account
   page. Scores already fetched with anyone's key are shared, so most shows cost
   them no MDBList request. `MDBLIST_API_KEY` is not used in this mode.
5. Under **Episode order per show**, they search for a show, see each ordering
   TheTVDB has with its season and episode counts, and pick one. It applies to
   their agent URLs only and wins over your overrides and over Plex's
   **Episode ordering** setting. They run **Refresh Metadata** on the show
   afterwards.

Plex sends a provider nothing that identifies the server or account, so the
secret in the URL is what tells users apart. Anyone with someone's URL gets
metadata as them. People can get a new URL from the account page at any time.

To turn it on:

```yaml
server:
  public_url: "https://tvdb.example.com"   # required; put it behind an HTTPS reverse proxy
  admin_token: "change-me"                 # required for /admin in this mode
provider:
  identifier: "tv.plex.agents.custom.tvdbhosted"  # so it doesn't clash with self-hosted copies
multi_user:
  enabled: true
  # allowed_users: ["alice", "bob@example.com"]  # Plex usernames or emails; empty = anyone
  # max_users: 50
```

| Variable | Default | Meaning |
|---|---|---|
| `MULTI_USER` | `false` | Turn on multi-user mode. Needs `PUBLIC_URL` |
| `SECRET_KEY` | *(generated)* | Signs sign-in cookies, derives everyone's agent URLs and encrypts their MDBList keys. If unset, one is generated in `DATA_DIR/secret.key`. Back it up with `DATA_DIR/users.db`: if it changes, every user's URL changes and saved MDBList keys can't be read |
| `MULTI_USER_ALLOWED_USERS` | | Comma-separated Plex usernames or emails allowed to sign up. Empty means anyone |
| `MULTI_USER_MAX_USERS` | `0` | Stop new sign-ups at this many users (`0` = no limit) |
| `MULTI_USER_RATE_LIMIT` | `600` | Requests a minute per user. Requests over it wait their turn, up to 15 seconds, then get `429`. `0` turns the limit off |
| `MULTI_USER_MAX_CONCURRENT` | `4` | Requests handled at once per user, so one big library refresh can't hold up everyone else |
| `MULTI_USER_LOG_LINES` | `1000` | Lines kept of each user's log (see [Logs](#logs-in-multi-user-mode)). `0` keeps no per-user logs |
| `MULTI_USER_LOG_DAYS` | `30` | Days a line stays in a user's log |

What it stores, in `DATA_DIR/users.db`: each user's Plex account id and
username, a hash of their URL secret, their feature choices, their MDBList key
(encrypted), their per-show orderings (TVDB id, ordering and show title), and a
request count with the time of the last request. Their logs are kept in
`DATA_DIR/logs.db` (see below). Plex tokens
are not stored: the token from sign-in is kept, encrypted, in the user's sign-in
cookie only, for listing their servers and **Add to Plex**. **Add to Plex** only
contacts public addresses, never private or local ones. Logs show
`[user 7]` instead of URL secrets. Users can delete their account, which deletes
their row, their orderings and their log.

The admin page (`/admin`) lists users and can disable or delete them, and shows
each user's log with their titles hidden. Per-show
overrides and profiles from `config.yaml` apply to every user, except where a
user has set their own ordering for a show.

### Logs in multi-user mode

What the agent logs while it works for someone goes to **that user's own log**
instead of the container's output. That covers requests to their agent URL and
what they do on the account page. The log holds:

- which show each folder matched, with its score, and folders that didn't match;
- requests the agent refused or couldn't answer (`404`, `429`, `500`…);
- warnings and errors, such as a TheTVDB search that failed.

Requests that went fine aren't kept, so a library refresh doesn't push out the
lines that matter. Each user keeps their last `MULTI_USER_LOG_LINES` lines for up
to `MULTI_USER_LOG_DAYS` days.

- **Users** read their own log in full under **Your log** on the account page,
  and can filter and copy it.
- **You** open it from **Log** in the admin page's user list. You get the same
  lines with the titles, show names and file names from that user's library
  replaced by `<title>`, `<name>` and `<filename>`. Server addresses become
  `<url>`. TVDB ids, years, scores, request paths and status codes are kept, which
  is usually enough to see what went wrong:

  ```text
  Matched <title> (2016) to TVDB 307837 <name> (2016), score 92
  No match for <title> (2019); best was TVDB 360893 <name> (2019), score 61
  GET /library/metadata/series-465973 -> 404 (3 ms)
  ```

  When you need the titles, for example to work out a wrong match, ask the user
  to copy their log from the account page.

The container's output keeps the server's own lines (startup, sign-ins, new and
deleted accounts, account page requests) plus every user's warnings and errors,
redacted the same way and tagged `[user 7]`. With `LOG_LEVEL=DEBUG` it shows all
of the users' lines, still redacted. `MULTI_USER_LOG_LINES=0` keeps no per-user
logs: users' warnings and errors still reach the container's output, redacted,
and nothing else of theirs is logged.

Redaction keeps users' libraries out of your everyday view. It isn't a guarantee
against the server's owner: `logs.db` holds the full lines, so users can read
them.

Before you open it to the public, read the terms of the data you serve:

- **TheTVDB**: the account page shows the attribution TheTVDB asks for. Check
  [TheTVDB's API terms](https://thetvdb.com/api-information) and the
  [v4 API README](https://github.com/thetvdb/v4-api) to see which license fits
  your project, for example whether it makes money.
- **IMDb**: the ratings dataset is for personal and non-commercial use. Set
  `IMDB_RATINGS=false` if that doesn't fit how you host it.
- **TMDB**: the account page shows TMDB's required notice when `TMDB_API_KEY` is set.

## Configuration

Settings come from environment variables and/or a YAML file
(`/config/config.yaml`, `./config.yaml`, or the path in `CONFIG_FILE`).
Environment variables take precedence. See [`config.example.yaml`](config.example.yaml)
for every option.

| Variable | Default | Meaning |
|---|---|---|
| `TVDB_API_KEY` | *(required)* | TheTVDB v4 API key |
| `TVDB_PIN` | | Subscriber PIN for user-supported keys |
| `ADMIN_TOKEN` | | Protects `/admin` and `/admin/api/*`. If unset, the admin page is open (in multi-user mode it is turned off instead) |
| `PROVIDER_IDENTIFIER` | `tv.plex.agents.custom.tvdbcustomagent` | Provider identifier and GUID scheme. Choose it once: changing it changes every GUID |
| `PROVIDER_TITLE` | `TVDB Custom Agent` | Name shown in Plex. Each ordering adds a suffix, such as " - DVD order" |
| `DEFAULT_LANGUAGE` | `en` | Language used when Plex doesn't send one |
| `DEFAULT_EPISODE_ORDER` | `default` | Ordering for the root provider |
| `HONOR_PLEX_EPISODE_ORDER` | `true` | Honor the ordering chosen in Plex |
| `BUILTIN_PROFILES` | `true` | Expose `/profiles/<ordering>` for every TVDB ordering |
| `THEME_MUSIC` | `true` | Add Plex's theme song URL for each show |
| `IMDB_RATINGS` | `true` | IMDb ratings from IMDb's public dataset (`title.ratings.tsv.gz`, about 9 MB, refreshed daily, cached in `DATA_DIR/imdb`, about 14 MB of memory). Set to `false` to skip the download |
| `MDBLIST_API_KEY` | | Optional. [MDBList](https://mdblist.com) API key (free account, *Preferences > API*, 1,000 requests a day). Adds Rotten Tomatoes Tomatometer and Popcornmeter scores to shows. Results are kept for a week in `DATA_DIR/mdblist.json` |
| `MDBLIST_CERTIFIED_KEYWORD` | `certified fresh` | MDBList keyword that marks a Certified Fresh title. Such titles get Plex's Certified Fresh badge instead of the tomato. The match ignores case, spaces and punctuation, so `certified-fresh` also matches. `off` always uses the tomato |
| `TMDB_API_KEY` | | Optional. TMDB "API Read Access Token" (or v3 API key): adds TMDB ratings, fills in TMDB/IMDb ids TheTVDB lacks, and finds shows by their TMDB title when TheTVDB's search doesn't |
| `EPISODE_DETAILS` | `true` | Fetch each episode's full TVDB record (cast, crew, IMDb/TMDB ids) when Plex loads a season. That is one TVDB call per episode, cached. Set to `false` to make fewer TVDB requests |
| `CACHE_TTL` | `43200` | Seconds to cache TVDB responses |
| `DATA_DIR` | `./data` (`/data` in Docker) | Where runtime overrides are stored |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Listen address |
| `PUBLIC_URL` | | The agent's URL as Plex reaches it. Default for **Register in Plex**, and shown on the admin page |
| `PLEX_URL` | | Plex Media Server URL, for **Register in Plex** |
| `PLEX_TOKEN` | | Plex token, for **Register in Plex**. It can also be typed on the admin page instead |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs every match request Plex sends |

## How items are identified

| Item | ratingKey | GUID |
|---|---|---|
| Show | `series-<tvdbId>` | `<identifier>://show/series-81189` |
| Season | `season-<tvdbId>-<order>-<number>` | `<identifier>://season/season-81189-dvd-1` |
| Episode | `episode-<tvdbId>-<order>-<tvdbEpisodeId>` | `<identifier>://episode/episode-81189-dvd-349232` |

The ordering is part of each season and episode key. Once Plex has stored a
season, later `/children` calls return the same numbering whichever URL they
come through. Shows also carry `tvdb://`, `imdb://` and `tmdb://` GUIDs, so you
can combine this provider with others in a Plex agent group.

## Kometa and TitleCardMaker

Both read the external ids Plex stores for each item (`tvdb://`, `imdb://`,
`tmdb://`), which the agent provides for shows and episodes. Neither checks
which agent a library uses.

- **TitleCardMaker** finds a show by id with plexapi's `library.getGuid()`.
  That asks the library's agent to match the title `tvdb-<id>`, which this agent
  answers with exactly that show. If that lookup fails, TitleCardMaker falls
  back to the show's title and year. It pairs its episodes with Plex's by TVDB
  episode id first, then by season and episode number plus title, so cards land
  on the right episodes even in a DVD or absolute library, as long as
  TitleCardMaker's episode data has TVDB ids (Sonarr and TheTVDB provide them).
  For a show in a non-default ordering, setting its **Episode Data Source** to
  Plex makes TitleCardMaker number episodes the way Plex shows them.
- **Kometa** needs the change in
  [Kometa-Team/Kometa#3991](https://github.com/Kometa-Team/Kometa/pull/3991), or a
  release that includes it. Without it, Kometa only recognizes the GUIDs of
  Plex's own and legacy agents, so it can't find the ids of this agent's items.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` or `/profiles/<name>` | `MediaProvider` definition |
| GET | `…/library/metadata/<ratingKey>` | Item metadata (`includeChildren=1` adds `Children`) |
| GET | `…/library/metadata/<ratingKey>/children` | Seasons of a show, or episodes of a season (paged) |
| GET | `…/library/metadata/<ratingKey>/grandchildren` | All episodes of a show (paged) |
| GET | `…/library/metadata/<ratingKey>/images` | All artwork for an item |
| GET | `…/library/metadata/<ratingKey>/extras` | Always empty (TVDB has no extras); Plex asks on every refresh |
| POST | `…/library/metadata/matches` | Match from hints (`type`, `title`, `year`, `guid`, `index`, `parentIndex`, `date`, `filename`, `manual`, …) |
| GET | `/profiles` | All provider URLs and identifiers |
| GET | `/health` | Health check |
| GET | `/admin` | Admin page |
| GET | `/account` | Multi-user mode: sign in with Plex, agent URLs, features, MDBList key |
| any | `/u/<secret>/…` | Multi-user mode: the provider API above, as one user |
| POST | `/admin/api/plex/register` | Register in Plex: `{"plexUrl", "token", "agentUrl", "profiles": ["", "dvd"]}` |

Paging uses `X-Plex-Container-Start` and `X-Plex-Container-Size`, sent as headers
or query parameters. Without them, `/children` and `/grandchildren` return the
first 20 items, as the Plex spec requires. `includeFields`, `excludeFields`,
`includeElements` and `excludeElements` are supported.

## Troubleshooting

- **Plex says the provider is offline.** From the Plex host or container, check
  that `curl http://agent:8000/` returns JSON.
- **All requests return 500 "TVDB authentication failed".** Check `TVDB_API_KEY`
  and, for user-supported keys, `TVDB_PIN`.
- **Wrong match.** Use **Fix Match** in Plex (it sends `manual=1` and shows
  ranked results) and type `tvdb-<id>`, or add `{tvdb-<id>}` to the show's
  folder name, for example `Galaxy Patrol (2001) {tvdb-12345}`. A Fix Match
  sticks; Plex doesn't re-match it on later refreshes. The log says why each
  show matched, for example
  `Matched 'Tracker' (2024) to TVDB 428433 'Tracker' (2024), score 100` or
  `No match for 'Ludwig' (2024); best was TVDB … (1977), score 55`. If TheTVDB
  is down or rate-limiting, matching fails with an error instead of guessing,
  and Plex keeps the match it had. In multi-user mode these lines are in each
  user's own log (**Your log** on the account page), not the container's output.
- **No match, or Fix Match shows no results.** TheTVDB's search only finds
  titles that contain every word you search for, so a long English title worded
  differently from TheTVDB's finds nothing. The agent then searches each half
  of the title, and TMDB if `TMDB_API_KEY` is set; the log says what it tried.
  Results found only by a shorter search are listed in Fix Match but matched
  automatically only when the title is a near-exact match. You can also type
  `tvdb-<id>`, `tmdb-<id>` or `imdb-tt…` (with or without braces) into Fix
  Match's search box, or add `{tvdb-<id>}` to the folder name.
- **Episodes don't line up.** Your files probably follow a different ordering.
  Use the admin page to see which orderings the show has and how many episodes
  each contains, then set an override or move the show to a library with
  the matching profile.
- **An agent's changes don't show up.** Plex keeps each agent's definition in
  memory until Plex restarts. New agents appear right away.
- **Missing ratings.** IMDb ratings need the IMDb id of the show or episode.
  TheTVDB has it for most shows and many episodes. Set `TMDB_API_KEY` to fill in
  the rest from TMDB, which also adds TMDB ratings. `/health` shows whether the
  IMDb dataset has loaded. Rotten Tomatoes scores need `MDBLIST_API_KEY`. They
  are for shows only, because Rotten Tomatoes doesn't rate single episodes. Some
  shows have only one of the two scores. If the log says the MDBList request
  limit was reached, Rotten Tomatoes lookups pause and resume later.
- **Seeing what Plex sends.** Set `LOG_LEVEL=DEBUG`. Every request is logged,
  including match bodies. In multi-user mode, users' titles and file names are
  hidden in them.

## Development

```bash
python -m venv .venv
```

```bash
.venv/bin/pip install -e ".[dev]"
```

```bash
.venv/bin/pytest -q
```

The tests run the full HTTP stack against an in-process fake of the TVDB API
(`tests/fake_tvdb.py`), so they need no API key or network.

Dependency updates come from [Renovate](https://docs.renovatebot.com/), set up
in `renovate.json`. Every Monday before 6am (UTC) it looks for new GitHub
Actions and a new `python` base image. Minor, patch and digest updates merge
on their own once CI passes; major updates and a newer Python in the image
wait for a review. Renovate needs the [Renovate GitHub App](https://github.com/apps/renovate)
installed on the repository. Python packages in `pyproject.toml` are minimum
versions, so the image gets their newest releases whenever it is rebuilt.

Layout:

```
src/tvdb_agent/
  app.py        FastAPI routes, paging, profile prefixes, admin API
  service.py    order resolution, show/season/episode builders, matching
  mapper.py     TVDB record -> Plex field helpers (artwork, people, ratings, GUIDs)
  tvdb.py       async TVDB v4 client (auth, retries, pagination, caching)
  orders.py     TVDB season types <-> Plex SeasonType / episodeOrder
  config.py     env + YAML settings and profiles
  overrides.py  per-show order overrides (config + runtime JSON store)
  plex.py       "Register in Plex": one Plex agent per ordering
  multiuser.py  multi-user mode: per-user URLs, rate limits, account page API
  users.py      multi-user mode: user store (SQLite), URL secrets, encryption
  plextv.py     multi-user mode: sign in with Plex, list a user's servers
  keys.py       ratingKey / GUID helpers, {tvdb-…} folder tag parsing
  matching.py   title normalisation and scoring
  i18n.py       Plex language/country -> TVDB codes
```

## Notes

IMDb ratings come from IMDb's
[non-commercial datasets](https://developer.imdb.com/non-commercial-datasets/),
which are for personal and non-commercial use only.

Rotten Tomatoes scores come from [MDBList](https://mdblist.com).

This project is not affiliated with, endorsed by, or supported by Plex,
TheTVDB, IMDb, TMDB, Rotten Tomatoes or MDBList. Their names are used only to
describe where the data comes from. Follow TheTVDB's API terms for your key.
Metadata and artwork belong to TheTVDB and its contributors.
