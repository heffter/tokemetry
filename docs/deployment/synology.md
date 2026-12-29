# tokemetry on a Synology NAS (optional)

You do not need a NAS for tokemetry: it runs on any machine with Docker, and
[docker.md](docker.md) is the guide for all of them. This page is only for people
who have a Synology NAS and want to set it up by clicking in **Container
Manager**. It covers what is different there; everything else is in docker.md.

The steps follow Synology's menus for DSM 7.2. They have not been tested on a
real Synology yet; the container itself was tested with the same restrictions
elsewhere. If a menu looks different on yours, please open an issue.

## What you need

- A NAS that offers **Container Manager** in Package Center (DSM 7.2 or later),
  with an Intel, AMD or 64-bit ARM processor.
- A fixed address for the NAS. Reserve it in your router; the examples use
  `192.168.1.20`.

## 1. Prepare the folder

In File Station create this folder in the shared folder `docker` (Container
Manager creates that one):

```
docker/tokemetry/
  docker-compose.yml     from deploy/synology/docker-compose.yml
  tokemetry.env          from deploy/standalone/tokemetry.env.example
  data/                  empty: the database
  backups/               empty: daily copies of it
```

Create `data` and `backups` yourself; Container Manager may refuse to start when
they are missing.

Set the administrator token in `tokemetry.env`, as
[docker.md](docker.md#2-set-the-administrator-token) describes. The other
[settings](docker.md#settings) are the same too.

The folder holds secrets. Give nobody but yourself access: right-click it in File
Station > Properties > Permission.

## 2. Set the DSM user

The container runs as the DSM user who owns the two folders. In
`docker-compose.yml` set `user:` to the numbers of that user. To see them, switch
on SSH (Control Panel > Terminal & SNMP) and run `id your-dsm-user`;
`uid=1026 gid=100` becomes `'1026:100'`. That is the first DSM user, and the
default in the file. Switch SSH off again afterwards.

## 3. Get the image

Usually there is nothing to do: the project in step 4 downloads it.

To use an image **file** instead, for a NAS without internet access or for your
own build, make it on a computer with Docker, in a clone of the repository:

```bash
docker build --platform linux/amd64 -f deploy/Dockerfile \
  -t ghcr.io/heffter/tokemetry-server:0.2.1 .
docker save ghcr.io/heffter/tokemetry-server:0.2.1 -o tokemetry-server.tar
```

Use `linux/arm64` for an ARM NAS; `uname -m` over SSH says `x86_64` or `aarch64`.
In Container Manager choose **Image > Action > Import > Add from file**.

## 4. Start it

Container Manager > **Project** > **Create**: name `tokemetry`, path
`docker/tokemetry`, and use the existing `docker-compose.yml`. Skip the web
portal and start it.

If the DSM firewall is on, allow port 8787 for your home network (Control Panel >
Security > Firewall). Do not forward the port in your router.

Open `http://192.168.1.20:8787` and sign in with the token from `tokemetry.env`.
Then [connect your AI tools](docker.md#connect-your-ai-tools).

After a change in `tokemetry.env`, stop and build the project again. A restart
alone does not read the file.

## HTTPS

Control Panel > Login Portal > Advanced > Reverse Proxy: from an HTTPS host name
of the NAS to `http://localhost:8787`. Add the WebSocket headers under Custom
Header; the dashboard's live view needs them. In `docker-compose.yml` publish
`'127.0.0.1:8787:8787'`, so that only the proxy reaches the plain port. Use a
certificate that your computers trust, for example from Let's Encrypt.

When you need this, and the alternative with a VPN, is in
[docker.md](docker.md#reach-it-from-other-computers).

## Backups and restore

The daily copies are in the folder `docker/tokemetry/backups`, on the same NAS.
Let Hyper Backup copy that folder to another device.

To restore: stop the project, move everything out of `data/` (also
`tokemetry.db-wal` and `tokemetry.db-shm`), copy a backup there as
`tokemetry.db`, and start the project. The user of step 2 must be allowed to
write to the file.

To bring a database from another server, make `move.db` as in
[docker.md](docker.md#move-an-existing-database), then put it in place the same
way.

## Upgrades

Make sure there is a recent backup. Then Container Manager > Project >
`tokemetry` > Stop, change the version behind `tokemetry-server:` in the YAML
configuration (or import the new image file first), and Action > Build. The
[general notes](docker.md#upgrades) apply here too.

## When it does not work

| What you see | Cause |
|---|---|
| The container stops; its log ends with `unable to open database file` | The user in `docker-compose.yml` may not write to `data/`. Check the numbers with `id`, and the permissions of the folder in File Station. |
| The page does not open from another computer | The project is not running, or the DSM firewall blocks port 8787. |
| `backups/` stays empty | Look for `database backup failed` in the log of the container. The user may not write to the folder. |

Everything else: [docker.md](docker.md#when-it-does-not-work).
