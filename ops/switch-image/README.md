# Switch the Databasus image on the server

Moves the running container from `ghcr.io/saurluca/databasus:sha-9789a92` to our
own image `ghcr.io/databiteslab/databasus:sha-9fd480d` and turns the anonymous
telemetry off. CRM ticket 5147.

Run it as root on the backup server, between 06:00 and 18:00 UTC and while the
object storage backup is off. Databasus is down for a few minutes.

1. Log in once with a GitHub token (classic) that only has `read:packages`. Enter
   the token at the password prompt, do not put it on the command line:

   ```bash
   docker login ghcr.io -u <github-user>
   ```

2. Check. Changes nothing except that it downloads the new image:

   ```bash
   bash switch-image.sh check
   ```

3. Switch:

   ```bash
   bash switch-image.sh switch
   ```

   It stops the container, copies the volume, changes the compose file, starts the
   new image and compares the number of workspaces, databases, schedules, storages
   and backups. If the new image does not start or a number differs, it goes back
   to the old image on its own.

4. In the UI on port 4005, log in, check the schedules and start one backup of a
   small database by hand.

## Go back

```bash
bash switch-image.sh rollback
```

It restores the copy of the volume, because the new image changes the internal
database and the old one cannot read it. **Everything Databasus recorded after the
switch is lost**, so go back on the same day, before the next night of backups.

## Clean up after a week

```bash
docker volume rm databasus-data-before-switch
rm /data/databites/docker-compose.yml.before-switch /data/databites/databasus-counts.before-switch
```

The same names block a second switch until they are gone.
