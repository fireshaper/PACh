# A PACh for another person

Each person has a PACh of their own: their own characters, record, password and SillyTavern
connection. Several can run on one machine and share one model server.

## What the second person needs

| | Yours | Theirs (example) |
|---|---|---|
| Container name (`PACH_NAME`) | `pach` | `pach-sam` |
| Port (`PACH_PORT`) | `8000` | `8001` |
| Voice server's port (`KOKORO_PORT`) | `8880` | `8881` |
| Data folder (`PACH_DATA`) | your folder | a different folder |
| Model server (`PACH_BASE_URL`) | the same for both | the same for both |

Two PACh must never share a data folder: each keeps its record, pictures and account there.

## Setting it up

1. Make a second stack from the same repository. In Komodo: a new Stack with the same repository
   and `compose.yaml`, under a different name. By hand: clone the repository into a second folder.
2. Give it this environment (a `.env` file beside `compose.yaml`, or the stack's Environment):

   ```
   PACH_NAME=pach-sam
   PACH_PORT=8001
   KOKORO_PORT=8881
   PACH_DATA=/srv/pach-sam/data
   PACH_BASE_URL=http://192.168.1.50:5001/v1
   PACH_MODEL_WAIT=600
   PACH_PASSWORD=
   ```

   Make the data folder first and give it to the user the container runs as (`PUID`/`PGID`,
   1000 unless you set them): `mkdir -p /srv/pach-sam/data && chown 1000:1000 /srv/pach-sam/data`.
3. Start it: `docker compose up -d --build`.
4. Have them open `http://<this machine>:8001/` straight away. With `PACH_PASSWORD` empty, the
   page asks whoever opens it first for a name and a password, and it is theirs from then on.
   They can change the password later on the Settings page.
5. In their SillyTavern (their own, or their own user account on yours): API type Custom
   (OpenAI-compatible), Custom Endpoint `http://<this machine>:8001/v1`, Custom API Key their
   PACh password.

Set `PACH_MODEL_WAIT=600` on your own PACh as well.

## Sharing the model server

A model server answers one request at a time and queues the rest, so each person sometimes waits
for another's reply to finish. PACh does three things about it:

- What characters do in their own time (their days, meetings, the morning paper) holds off while
  you are being answered, and while the model server is busy with anyone's request. KoboldCpp
  reports when it is busy; with another kind of server PACh cannot tell, and only gives way to
  its own chats.
- After ten minutes of holding off, one piece of that work goes ahead and queues, so a server that
  is always busy does not stop the characters' days.
- `PACH_MODEL_WAIT` is how long a reply is waited for before giving up. Own-time work waits twice
  as long.

Expect chat replies to be slower when two people write at once: the second waits for the first.

## What is not shared

Characters, memories, settings, backups, notifications (each PACh has its own ntfy topic and
`PACH_PUBLIC_URL`) and passwords. Card files can be shared: point both at the same `PACH_CARDS`
folder, which is only read.
