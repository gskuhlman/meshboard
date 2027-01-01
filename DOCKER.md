# Running Meshboard in Docker

Written for a Linux machine (a PC or a 64-bit Raspberry Pi) with Docker and the Compose plugin.

## Set up

1. Stop Meshboard on the old machine. Move the radio to the new one.
2. Unzip the bundle and open a terminal in its folder. Or, to start from a fresh copy of the repository:

       mkdir -p data/backups
       cp config.example.toml data/config.toml
       cp -r knowledge data/

   Then, in `data/config.toml`, put your node's ID in `admins` and set `serial_port = "/dev/ttyACM0"`.
3. Find the radio with `ls /dev/ttyACM* /dev/ttyUSB*`. If it isn't `/dev/ttyACM0`, create a file named `.env`
   with a line such as `RADIO=/dev/ttyUSB0`.
4. Start it and watch the log:

       docker compose up -d --build
       docker compose logs -f

   You should see "connected to radio". Then text it `?`.

## Ollama

Web search summaries need Ollama on the new machine. Without it, people get the raw search results.

- Already installed there: run `ollama pull gemma4`. Nothing else to change.
- Not installed: run it in Docker too.

      docker compose --profile ollama up -d
      docker compose exec ollama ollama pull gemma4

- On a different computer: set `url` under `[ollama]` in `data/config.toml`. That computer's Ollama must accept
  network connections (`OLLAMA_HOST=0.0.0.0`). Ollama has no password, so do this only on a network you trust.

A small machine may be too slow for `gemma4`. Pull a smaller model and set `model` in `data/config.toml` to match.

## Web page

It's at `http://` and the machine's address with `:9080`. Text `WEB` to be told it. If the machine has a
firewall, allow the port from your own network, for example `sudo ufw allow from 192.168.1.0/24 to any port 9080 proto tcp`.
If a Meshtastic web client on that machine already uses 9080, change `port` under `[web]` in `data/config.toml`.

## Everyday use

| Do this | Command |
|---|---|
| Apply changes to `data/config.toml` | `docker compose restart` |
| Run an admin command | `docker compose exec meshboard python -m meshboard admin U` |
| Try the simulator | `docker compose exec meshboard python -m meshboard sim --db /tmp/sim.db` |
| Install new code | `docker compose up -d --build` |
| Back up now | `docker compose exec meshboard python -m meshboard backup` |

Everything you'd want to keep is in `data`: settings, the database and the knowledge pages.

## Backups

They're made nightly in `data/backups`. An SD card can fail, so send them to a USB stick or network drive instead:

    mkdir -p /mnt/usb/meshboard
    sudo chown 1000:1000 /mnt/usb/meshboard
    echo "BACKUPS=/mnt/usb/meshboard" >> .env
    docker compose up -d

(On a FAT or exFAT stick, `chown` doesn't work. Mount it with `uid=1000,gid=1000` instead.)

To restore one:

    docker compose stop
    docker compose run --rm meshboard python -m meshboard restore backups/meshboard-20261231-030000.zip
    docker compose up -d

## If it doesn't start

- **"no such file or directory" for /dev/ttyACM0:** the radio isn't plugged in, or has another name (step 3).
- **Permission denied on /dev/ttyACM0:** run `stat -c %g /dev/ttyACM0` and put `RADIO_GROUP=<that number>` in `.env`.
- **"unable to open database file" or "readonly database":** the container can't write to `data`. Run
  `sudo chown -R 1000:1000 data`, or set `PUID` and `PGID` in `.env` to your own numbers from `id`.
- **The radio was unplugged and it doesn't recover:** `docker compose restart`.
- **Only one program can use the radio.** Close the Meshtastic web client or command line if they're connected by USB.

## Windows or Mac

Docker Desktop can't pass a USB radio straight through. Connect the radio to Wi-Fi instead: delete `devices` and
`group_add` from `compose.yaml` and set `tcp_host` in `data/config.toml` to the radio's IP address. Host networking
must also be turned on in Docker Desktop's settings.
