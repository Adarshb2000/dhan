# Publishing paisa (for the repository owner)

This page takes you from the local repository to a working one-line install that anyone can run on a server. You do it once, then repeat the last section for each release.

## 1. Push to GitHub

1. On GitHub, create a new **public** repository named `paisa` under your user or organisation. Leave it empty (no README, licence or .gitignore). It must be public: the one-liner downloads `install.sh` from `raw.githubusercontent.com` without a login, and servers clone the repository without credentials.
2. Check that no secrets are committed. `.env` must not be tracked: `git ls-files .env` prints nothing.
3. In your local repository, add the remote and push the main branch:

   ```
   git remote add origin https://github.com/YOUR-NAME/paisa.git
   git push -u origin main
   ```

   If `origin` already exists, use `git remote set-url origin https://github.com/YOUR-NAME/paisa.git` instead.

## 2. Edit install.sh

Open `install.sh` and change the two lines near the top:

```
PAISA_REPO="${PAISA_REPO:-https://github.com/OWNER/paisa.git}"
PAISA_DEFAULT_REF="main"
```

- Replace `OWNER` with your GitHub user or organisation (the same name you used above). While `OWNER` is still there, `install.sh` stops with "Set PAISA_REPO in install.sh to your GitHub repository". Replace `OWNER` (and the example tag) in the install commands of `README.md` and `docs/selfhost/README.md` too: `grep -rn OWNER README.md docs/` lists every place.
- Set `PAISA_DEFAULT_REF` to the release tag you are about to create, for example `"v1.0.0"`. This is the version the installer checks out when the user does not choose one.

Commit and push the change:

```
git add install.sh
git commit -m "chore: point install.sh at the public repository"
git push
```

## 3. Create the release tag

```
git tag v1.0.0
git push --tags
```

The tag must point at the commit from step 2, so that the `install.sh` inside the tag already has the right repository and ref. If you tagged first and edited afterwards, move the tag: `git tag -f v1.0.0 && git push -f origin v1.0.0` (only before anyone has installed it).

## 4. The one-liner

Anyone with Docker on a Linux server can now run (replace `YOUR-NAME` and the tag):

```
curl -fsSL https://raw.githubusercontent.com/YOUR-NAME/paisa/v1.0.0/install.sh | sh
```

Pinning the tag in the URL means the server runs exactly the code you released and not whatever is on `main`. Put this command, with your real name filled in, at the top of your repository's README so visitors can copy it. Then follow the [production guide](README.md) for what the installer asks and what to do after it.

To test it before announcing anything, run it on a throw-away server and sign in.

## 5. Cutting later releases

1. Merge your changes to `main` and make sure the backend tests pass.
2. Edit `PAISA_DEFAULT_REF` in `install.sh` to the new tag (for example `"v1.1.0"`), commit and push.
3. Tag that commit and push the tag:

   ```
   git tag v1.1.0
   git push --tags
   ```

4. Servers upgrade by running `./setup.sh` in the paisa folder and choosing option 3 (update). It asks for the tag to move to, fetches it and rebuilds. The database is migrated automatically when the backend starts. See [Upgrading](README.md#7-upgrading).

Never move or delete a tag that people have installed. Publish a new tag instead.
