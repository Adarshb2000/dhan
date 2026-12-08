# Publishing paisa (for the repository owner)

This page is for the person who owns the GitHub repository. It explains how a release gets to servers, what you do once, and what you do for each release.

## 1. How a release works

Servers do not build paisa. A release is a git tag, and everything else is automatic:

1. You push a tag that starts with `v`, for example `v1.2.0`.
2. The GitHub Actions workflow `.github/workflows/release.yml` starts. Its job `images` builds each of two images on a native runner per platform (amd64 and arm64, no emulation) and pushes them by digest. Its job `merge` joins the two platforms of each image into one multi-arch tag on the GitHub Container Registry:
   - `ghcr.io/adarshb2000/dhan-backend:<tag>`, used by `backend`, `ai-worker` and `mail`;
   - `ghcr.io/adarshb2000/dhan-frontend:<tag>`.

   Both also get `:latest`, except for pre-releases (a tag with a `-`, such as `v1.3.0-rc1`).
3. Its job `bundle` runs `scripts/make-deploy-bundle.sh`, which packs `docker-compose.yml`, `docker-compose.gpu.yml`, `setup.sh`, `nginx-real-ip.sh`, `Caddyfile`, `.env.example`, a `VERSION` file and `docs/selfhost/` into `paisa-deploy.tar.gz`, plus a `paisa-deploy.tar.gz.sha256` checksum. It then creates the GitHub release for the tag with both files attached and generated release notes. If the release already exists (a re-run), it replaces the two files instead.
4. `install.sh` downloads that bundle, verifies the checksum and unpacks it. `setup.sh` writes `PAISA_VERSION=<tag>` to `.env`, and `docker compose pull` fetches the images of that tag. Updating (option 3 of `./setup.sh`) does the same for a newer tag.

No secrets are needed: the workflow uses the `GITHUB_TOKEN` that GitHub provides.

## 2. One-time set-up: make the packages public

The first release creates the packages `dhan-backend` and `dhan-frontend`, and GitHub makes them private. Servers pull without logging in, so both must be public. Do this once, after the first workflow run finishes:

1. Open `https://github.com/Adarshb2000?tab=packages` (for an organisation: its page, then the **Packages** tab).
2. Click the package `dhan-backend`.
3. On the right, click **Package settings**.
4. Scroll to **Danger Zone**, click **Change visibility**, choose **Public**, type the package name to confirm and click the confirm button.
5. Repeat steps 2 to 4 for `dhan-frontend`.

The repository must be public too, because `install.sh` downloads the release from it without a login. Check that no secrets are committed: `git ls-files .env` prints nothing.

## 3. Cutting a release

1. Merge your changes to `main` and make sure the backend tests pass.
2. Bump the version where it is written down, and commit:
   - `PAISA_DEFAULT_REF` in `install.sh` (for example `"v1.3.0"`), and the tag in its header comment;
   - the tag in the install commands of `README.md` and `docs/selfhost/README.md`: `grep -rn 'dhan/v' README.md docs install.sh` lists them.

   The bundle and the images take their version from the tag itself.
3. Push `main`, then tag that commit and push the tag:

   ```
   git push
   git tag v1.3.0
   git push origin v1.3.0
   ```

   The tag must point at the commit with the bumped `install.sh`, because the one-liner downloads `install.sh` from the tag.

Never move or delete a tag that people have installed. Publish a new tag instead.

## 4. Check that the release finished

1. On GitHub open the **Actions** tab and the `release` run for your tag. All jobs, `images` (four matrix runs), `merge` (two) and `bundle`, must be green.
2. Open the **Releases** page: the release must list `paisa-deploy.tar.gz` and `paisa-deploy.tar.gz.sha256`.
3. From a machine that is **not** logged in to ghcr.io (or after `docker logout ghcr.io`), pull the image:

   ```
   docker pull ghcr.io/adarshb2000/dhan-backend:v1.3.0
   docker pull ghcr.io/adarshb2000/dhan-frontend:v1.3.0
   ```

   "denied" or "unauthorized" means the package is still private: see section 2.
4. Optionally test the installer on a throw-away server, with the one-liner from the README.

## 5. The one-liner

Anyone with Docker and curl on a Linux server can run (the tag is the release):

```
curl -fsSL https://raw.githubusercontent.com/Adarshb2000/dhan/v1.3.0/install.sh | sh
```

Pinning the tag in the URL means the server runs exactly the code you released. Then follow the [production guide](README.md).

## 6. Manual fallback (no Actions)

If the workflow cannot run, do the same by hand from a checkout of the tag, on a machine with Docker Buildx and the `qemu` emulators (Docker Desktop has both).

1. Create a classic personal access token on GitHub with the scope `write:packages` (and `read:packages`), then log in:

   ```
   echo "$GITHUB_TOKEN" | docker login ghcr.io -u Adarshb2000 --password-stdin
   ```

2. Build and push both images for both platforms:

   ```
   TAG=v1.3.0
   docker buildx build --platform linux/amd64,linux/arm64 \
     -t ghcr.io/adarshb2000/dhan-backend:$TAG -t ghcr.io/adarshb2000/dhan-backend:latest \
     --push backend
   docker buildx build --platform linux/amd64,linux/arm64 --target production \
     -f frontend/Dockerfile \
     -t ghcr.io/adarshb2000/dhan-frontend:$TAG -t ghcr.io/adarshb2000/dhan-frontend:latest \
     --push .
   ```

   Leave out the `:latest` tags for a pre-release. Make the packages public (section 2) if this is the first release.
3. Build the bundle and create the release:

   ```
   sh scripts/make-deploy-bundle.sh $TAG dist
   gh release create $TAG --generate-notes --title $TAG \
     dist/paisa-deploy.tar.gz dist/paisa-deploy.tar.gz.sha256
   ```

## 7. Forks

A fork changes two things so that it installs its own releases and images:

- `PAISA_REPO` in `install.sh` (the GitHub URL of the fork; the `OWNER` placeholder makes `install.sh` stop until it is set);
- `PAISA_IMAGE_PREFIX`, the image name prefix without `-backend` or `-frontend`, for example `ghcr.io/your-name/dhan`. Its default is in `docker-compose.yml`; servers can also set it in `.env`.

The workflow itself needs no change: it lowercases the repository owner for the image names.
