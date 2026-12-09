# Workbench sample app

Workbench is a small, Conduit-inspired RealWorld target used for local Argus development. It keeps the familiar feed, topic filtering, story publishing, and favorite interactions while using original copy and route names. This starter is an independent minimal implementation, not a vendored upstream RealWorld fork.

## Run

From the repository root:

```sh
docker compose up --build sample-app
```

Open <http://localhost:3100>. The app is self-contained and uses only Python's standard library. Its default in-memory stories are restored whenever the container restarts.

## Reset

Reset the app's in-memory stories and signed-in user before each run:

```sh
curl -i -X POST http://localhost:3100/__test/reset
```

The endpoint returns `204 No Content` and resets synchronously.

## Sign in

A seeded account exists: username `mira`, password `workbench1`. New accounts can be created with **Sign up**.

## Bug flags

Unset `BUGS` (or set it to an empty string) for the clean behavior. Enable one or more comma-separated flags in the environment, or `DEMO` for all of them:

```sh
BUGS=BUG-FN-04,BUG-FN-09 docker compose up --build sample-app
BUGS=DEMO docker compose up --build sample-app
```

`BUGS` is read at process start, so recreate the service after changing it. Frontend bugs are switched in `index.html` from the `bugs` list that `GET /api/stories` returns.

| Flag | Layer | Bug |
|---|---|---|
| `BUG-FN-01` | BE | Favoriting adds 2 instead of 1 |
| `BUG-FN-02` | BE | Sign-up accepts an invalid email (`ada@`) |
| `BUG-FN-03` | BE | Signing in with an apostrophe in the username (`o'brien`) returns HTTP 500 |
| `BUG-FN-04` | BE | Saving an edit drops the story's last topic |
| `BUG-FN-05` | BE | Page 2 of the feed repeats page 1's last story |
| `BUG-FN-06` | FE | The comment count doesn't update after posting a comment |
| `BUG-FN-07` | FE | Closing the edit dialog silently discards unsaved changes |
| `BUG-FN-08` | FE | Publishing with an empty title shows no validation message |
| `BUG-FN-09` | FE | A deleted story stays visible in the feed |
| `BUG-NW-01` | BE | Bookmarking returns HTTP 500 behind a success toast |
| `BUG-NW-02` | BE | Feed list returns stale pre-edit data after updating a story |
| `BUG-NW-03` | BE | A favorite is committed twice after a short delay |
| `BUG-NW-04` | FE | Double-clicking Publish story creates duplicate stories |
| `BUG-A11Y-01` | FE | Card Delete button uses `display:none` until hover |
| `BUG-TM-01` | FE | Feed loading spinner never resolves |
| `BUG-TM-02` | FE | Comment list updates silently (no `aria-live`) |
| `BUG-VS-01` | FE | Profile canvas stats chart goes stale after updates |
| `BUG-SEC-01` | BE | `/login?next=` forwards to any address, including other sites (open redirect) |
| `BUG-SEC-02` | BE | State-changing requests sent from another site are accepted (no CSRF origin check) |

Ground truth for each bug is in `benchmarks/manifest.json`. `packages/agent/tests/test_realworld_bugs.py` checks that every bug appears with its flag on and is gone with it off, and that the clean app passes every journey.

**Delete story** is a destructive control, so Argus only clicks it with `ARGUS_ALLOW_DESTRUCTIVE=1`; set that for runs that should find `BUG-FN-09`. The app is in-memory and reset by `/__test/reset`, so nothing real is lost.

## Routes

- `GET /` and `GET /profile` serve the app and profile stats canvas view.
- `GET /api/stories?topic=<topic>&page=<n>` lists stories, 5 per page.
- `GET /api/stories/<slug>` returns one story with its comments.
- `GET /api/topics` lists available topics.
- `GET /api/stats` returns workspace counts (`stories`, `favorites`, `comments`, `authors`).
- `POST /api/users` signs up (`username`, `email`, `password`).
- `POST /api/auth/session` signs in (`username`, `password`).
- `POST /api/stories` publishes a story.
- `PUT /api/stories/<slug>` edits a story.
- `DELETE /api/stories/<slug>` deletes a story.
- `POST /api/stories/<slug>/favorite` favorites a story.
- `POST /api/stories/<slug>/bookmark` toggles a story's bookmark state.
- `POST /api/stories/<slug>/comments` adds a comment.
- `POST /__test/reset` restores the initial state.
- `GET /api/health` is the container health check.
