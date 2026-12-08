# Backups

Database dump (run in the Paisa folder):

```sh
docker compose exec -T postgres pg_dump -U paisa -d paisa -Fc > paisa-$(date +%F).dump
```

Restore into an empty database:

```sh
docker compose exec -T postgres pg_restore -U paisa -d paisa --clean --if-exists < paisa-2026-01-01.dump
```

Also back up the `data_volume` Docker volume (receipt images) if you want them.

Keep `.env` and the database dumps in different places. `.env` holds `SECRETS_KEY`, which decrypts the remembered document passwords stored in the database, plus the JWT secret and your API keys. A dump without `.env` cannot reveal those passwords; `.env` without a dump reveals nothing. Keep your own copy of `.env`: without `SECRETS_KEY` remembered passwords are lost (you can enter them again).
