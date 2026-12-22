# PACh

PACh runs characters that remember you, have days of their own, and sometimes write to you first.
You talk to them on PACh's own dashboard, or from SillyTavern. It needs a model server that speaks the
OpenAI API, such as KoboldCpp or llama.cpp.

## First-time setup (Docker)

1. Clone the repository and go into its folder:

   ```bash
   git clone https://gitea.belowland.com/rory/PACh.git
   cd PACh
   ```

2. **Make the data folder before the first start.** It is not in the repository, and if it is missing
   Docker normally creates it owned by root, where PACh cannot write:

   ```bash
   mkdir -p data
   sudo chown 1000:1000 data
   ```

   1000:1000 is the user PACh runs as unless you change `PUID` and `PGID` in the next step. If you do,
   use those numbers here. If you set `PACH_DATA` to another folder, make that one instead.

3. Make your settings file:

   ```bash
   cp .env.example .env
   nano .env
   ```

   Only `PACH_BASE_URL`, the address of your model server, has to be set. Do not use `localhost`:
   inside the container that means the container itself. Every setting is explained in the file.

4. Start it:

   ```bash
   docker compose up -d --build
   ```

5. Open `http://<this machine>:8000/` straight away. Unless you set `PACH_PASSWORD`, whoever opens it
   first chooses the name and password. If a short setup is shown, follow it.

6. Press **+ Add a character**. You can send a card from your browser (JSON or PNG), or write one there.
   PACh comes with no characters.

The `cards` folder is already there, so you do not have to make it. It is optional: card files you copy
into it are listed on the **Add a character** page.

If PACh does not start, `docker compose logs pach` shows why. An error about opening the database or
permission denied usually means the data folder has the wrong owner: repeat step 2, then
`docker compose restart pach`.

## Connecting SillyTavern (optional)

API type Chat Completion, source Custom (OpenAI-compatible), Custom Endpoint
`http://<this machine>:8000/v1`, and your PACh password as the Custom API Key. Then pick the character
as the model.

## Your data

Everything PACh keeps is in the data folder. Deleting that folder deletes your characters' memories and
conversations. The dashboard's Settings page has a backup to download. If a deploy tool may delete
and re-clone the repository folder, set `PACH_DATA` to a folder outside it.

## More

- [SHARING.md](SHARING.md): a second PACh for another person on the same machine.
- [.env.example](.env.example): all the settings.
