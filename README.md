# AzerothCore Backup 0.1.1

<div align="center">

![Python](https://img.shields.io/badge/Python-3.8%2B-blue)
![AzerothCore](https://img.shields.io/badge/AzerothCore-WotLK%203.3.5a-orange)
[![Version](https://img.shields.io/badge/Version-0.1.1-green)](https://github.com/EvilTactician/azerothcore-backup)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

</div>

A backup tool for [AzerothCore](https://www.azerothcore.org/) servers, made for my own server to take
convenient snapshots before anything risky. The first goal is never losing characters and their
progress. The second is a straightforward way back if the server itself is lost.

**Author:** EvilTactician

<img width="777" height="305" alt="image" src="https://github.com/user-attachments/assets/85ce8b85-e940-49c7-9a41-7909bcf6d8e1" />

## What it backs up

| | |
|---|---|
| **Databases** | Every database on the server, each in its own file: auth, characters, playerbots and anything a module adds. Characters can be restored without touching the world. |
| **World database** | Only in a *full* backup, saved as its own file and kept separately, so a run of normal backups never removes your last world dump. |
| **Core and modules** | A list of every module with its repository, branch and commit. Uncommitted changes are saved as diffs. Modules with no remote or unpushed commits are copied in full. Small untracked files (such as a module's local `.env`) are copied too. |
| **Configs** | The whole config folder: worldserver, authserver, dbimport and every module's `.conf`, plus any scripts kept there. |
| **Docker files** | `docker-compose.yml`, `docker-compose.override.yml` and `.env`. |
| **Custom SQL** | `data/sql/custom`. |
| **Anything else** | Extra files or folders you list in the config. |

Each backup contains a `SUMMARY.md` (databases, core version, module list and your characters with
level, class and gold, a quick way to check the backup holds what you expect) and a `RESTORE.md`
with restore notes written for that backup.

Every dump is checked before it counts: it must end with MySQL's *Dump completed* line and its
compressed file is read back in full. Old backups are only removed after a new one succeeded.

> [!IMPORTANT]
> Backups contain your configs and `.env`, so passwords and API keys are included. Keep the
> destination private.

## Requirements

- Python 3.8 or newer (standard library only, nothing to install)
- `git`
- **Docker set-up:** the `docker` command. `mysqldump` runs inside the database container.
- **Native set-up:** `mysqldump` and `mysql` (MySQL or MariaDB client tools)

Tested with the standard AzerothCore Docker set-up on WSL2. Native mode and Windows should work
but haven't been tested yet; reports are welcome.

## Installing

```bash
cd ~
git clone https://github.com/EvilTactician/azerothcore-backup.git
cd azerothcore-backup
cp backup.conf.dist backup.conf
```

Open `backup.conf` and set at least `Destination`. Every setting is explained in the file.
For the standard Docker set-up in `~/azerothcore`, `Destination` is usually all you need.

Optionally add a short command for it:

```bash
echo "alias acbackup='python3 ~/azerothcore-backup/acbackup.py'" >> ~/.bashrc && source ~/.bashrc
```

### Backing up to a Windows drive from WSL

Keep backups outside WSL, so they survive if WSL breaks. Local Windows drives are already at
`/mnt/c`, `/mnt/d` and so on. A mapped network drive (for example `Z:`) has to be mounted once:

```bash
sudo mkdir -p /mnt/z
echo 'Z: /mnt/z drvfs defaults 0 0' | sudo tee -a /etc/fstab
sudo mount -a
```

Create the backup folder on the drive yourself (for example `Z:\Backups\AzerothCore`) and set
`Destination = /mnt/z/Backups/AzerothCore`. The script never creates the destination, so if the
drive isn't connected it stops with an error instead of quietly writing inside WSL.

## Using it

```bash
acbackup            # asks: y = normal backup, full = include the world database, N = skip
acbackup --yes      # normal backup without asking
acbackup --full     # full backup without asking
```

If the database container isn't running, only the database is started for the backup and
stopped again afterwards. If the worldserver is running, the backup still works; type
`.saveall` in the worldserver console first if you want every last minute in it.

Backups are named after `ServerName`:

```
AzerothCore_2026-12-09_094000.tar.gz         normal backup
AzerothCore_2026-12-09_094000_world.sql.gz   world dump, only from a full backup
```

`KeepBackups` and `KeepWorldBackups` set how many of each are kept.

### Before every build

To be offered a backup each time you rebuild, add this near the start of your build script:

```bash
python3 ~/azerothcore-backup/acbackup.py || exit 1
```

Answering N skips the backup and carries on. A failed backup stops the script.

## Restoring

Open `RESTORE.md` inside the backup. In short: rebuild the code from the module list, put the
configs, Docker files and custom SQL back, start the server once so it creates its databases,
then load the database files you want. Auth and characters go together. Restoring onto newer
code is fine: AzerothCore's updater applies any newer database updates on start-up.

## License

MIT, see [LICENSE](LICENSE).
