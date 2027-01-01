# Meshboard

A text-only app server for Meshtastic. It runs on a PC with a radio attached. Users need only the
normal Meshtastic app: they send your node a direct message, and it answers.

## Try it without a radio

    python -m pip install -r requirements.txt
    python -m meshboard sim

`/as bob` switches to another user, `/as admin` to the admin, and `/loss 30` drops 30% of replies.

## Run it with a radio

1. Copy `config.example.toml` to `config.toml` and put your own node's ID in `admins`. It must be a different node from the server's radio.
2. Plug in the radio and run `python -m meshboard run`. If you have several USB devices, set `serial_port`.
3. DM the server's node a `?` from your own node **before you tell anyone else about it**. The server
   remembers the first encryption key it sees from each node, so go first to claim the admin role.

You can also run admin commands on the PC: `python -m meshboard admin ROLE ANN editor`

To run it on another machine with Docker, see [DOCKER.md](DOCKER.md).

## Commands

| Text | Does |
|---|---|
| `?`, `?B` | Menu, help on one app |
| `+`, `=` | Next part of a long reply, repeat the last message |
| `NAME ANN` | Change your name to ANN |
| `WEB` | Get the web page's address, and a sign-in code if those are on |
| `B`, `B 1`, `B 1 P text` | List boards, open board 1, post to it |
| `M`, `M ANN text` | Inbox, send mail to ANN |
| `N`, `N P text` | News, publish (editors only) |
| `V`, `V 2`, `V 2 1` | Polls: list, see poll 2, vote for choice 1 |
| `V P Meet Sat? yes / no`, `V CLOSE 2` | Start a poll, close it |
| `C`, `C ok`, `C need a ladder` | Check-in: who has, check in, say what you need |
| `C SOS text` | Emergency: alerts the admins at once |
| `C OPEN name`, `C CALL`, `C CLOSE` | Run a roll call; CALL texts everyone who hasn't answered (editors only) |
| `J`, `J 3`, `J P text` | Jobs: list, details, add one (start with `!` if urgent) |
| `J TAKE 3`, `J DROP 3`, `J DONE 3 note`, `J OLD` | Take, give back or finish a job, list finished ones |
| `J GIVE 3 ANN` | Assign a job (editors only) |
| `L`, `L ANN` | Last known positions, details for ANN |
| `L P note`, `L P 39.739 -104.990 note` | Post your position from GPS, or by hand |
| `L ON`, `L OFF`, `L D` | Keep yours updated, stop, delete it |
| `K`, `K 3`, `K bleach`, `K 3 bleach` | Knowledge pages: list, read, search all, search in page 3 |
| `K P Title: text`, `A 3 text`, `D 3` | Write, add to or remove a page (editors only) |
| `W`, `W Denver CO` | Weather where you are (GPS), or in Denver |
| `W SET Denver CO`, `W SET GPS` | Make `W` always use Denver, or go back to GPS |
| `W L` | Sensors on the mesh |
| `U`, `U 39.74 -104.99` | Sun and moon where you are, or at a position. Works offline |
| `S`, `S Denver CO` | Skywarn: active alerts where you are, or in Denver (US) |
| `S ON`, `S OFF` | Get severe alerts texted to you, stop |
| `S P text`, `S R` | Post a spotter report, list recent ones |
| `T` | Signal test: how well the server hears you |
| `H`, `H L`, `H NAME` | Mesh health: summary, recent nodes, one node |
| `H ON NAME`, `H ON NAME 40`, `H OFF NAME` | Text me if that node goes quiet or its battery gets low (admins only) |
| `Q question`, `Q NEW` | Ask the AI on this server, start over. Works offline |
| `F question`, `F R 1` | Web search, details of source 1 |
| `R 5`, `A 5 text`, `D 5` | Read, answer or delete item 5 in the app you used last |
| `X`, `X S`, `X BK` | Admin commands, status, back up now |
| `X WEB NAME` | Web page account for someone without a radio (admins only) |

## Good to know

- **Mail is private from other users, not from you.** It is stored unencrypted in the database.
- **Web search needs internet on the PC**, and sends the question to the engines listed in `config.toml`.
  Ollama then summarizes the results on this PC. Without Ollama, users get the raw results.
- **Forecasts need internet on the PC** and send the place to Open-Meteo and weather.gov. GPS positions
  are rounded to about 1 km first. `W L` works offline.
- **Don't use Skywarn as your only warning.** It checks every few minutes, needs internet, and texts can get lost.
  Spotter reports stay on this server: they are not sent to the National Weather Service.
- **Positions are shared only by people who post them** (`L P`), and every user can then see them. Radios often
  share just a rough position: raise the precision on the primary channel's settings to get an exact one. Positions
  travel on the mesh channel without proof of who sent them, so don't treat one as certain.
- **`T` measures one direction**: how the server hears you. Through a relay, it's the last relay's signal. It gives
  a distance only if the server's radio shares its position, and only as exactly as the radio shares it.
- **`H` starts from what the radio remembers**, which can be hours old after a restart. It corrects itself as nodes
  are heard. Battery levels are whatever the node last sent.
- **The AI can be wrong**, and knows nothing about today. It reads your knowledge pages first, so adding pages makes it
  better on local matters. It remembers the last three questions.
- **Check-in is not an emergency service.** `C SOS` texts the admins, but texts can get lost.
- **Summaries can be wrong.** Don't rely on them for medical or safety decisions without checking the source.

## Web page

Open `http://` and the server's address with `:9080` in a browser on the same network. To sign in, type your
name. It takes the same commands as the radio, and replies aren't cut into parts.

- **Anyone on your network can sign in as anyone** and read their mail. For more privacy, set `sign_in_code = true` under
  `[web]` in `config.toml`: people then send `WEB` from their radio and type in the code it texts back.
- Someone without a radio can join by picking a new name. With codes on, an admin adds them: text `X WEB CARL`, or run
  `python -m meshboard admin WEB CARL`.
- **It isn't encrypted (plain HTTP)**, so someone who can watch your network traffic could read it. Admin commands
  don't work there for that reason. It refuses addresses outside the local network: don't forward the port.
- If port 9080 is taken, for example by a Meshtastic web client on the same machine, the radio side still runs and the
  log says so. Change `port` under `[web]` in `config.toml`.

## Backups

Every night at 3:00 the server saves a zip with the database, knowledge pages and settings in `backups`, and keeps
the newest 14. Change that under `[backup]` in `config.toml`. If a backup fails, admins get a text.

**Put them on another disk** (`folder = "E:/meshboard"`): a backup on the same disk is lost with it. The zips aren't
encrypted and hold everyone's mail, so keep them private.

- Back up now: `python -m meshboard backup`, or text `X BK`
- Restore: stop the server, then `python -m meshboard restore backups/meshboard-20261231-030000.zip`. What it replaces
  is moved to a `before-restore` folder. Your `config.toml` isn't changed; the saved one is put in that folder too.

## Knowledge pages

Each page is a `.md` or `.txt` file in the `knowledge` folder. Subfolders are fine. Add, edit or delete files
while the server runs, and changes show up the next time someone uses `K`. A first line like `# Safe water` sets
the title. Keep pages short: people read them 200 bytes at a time. Start each line with a key word, since
`K 3 bleach` sends only the lines that mention bleach. Pages removed by radio go to `knowledge/.removed`.

## Adding an app

Add a file to `meshboard/apps` with `HELP` and `handle(srv, user, s, args)` returning the reply text, then
list it in `APPS` and the menu in `meshboard/server.py`. Tests: `python -m pip install -r requirements-dev.txt`, then
`python -m pytest`

## License

[MIT](LICENSE)
