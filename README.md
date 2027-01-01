![PACh: a glowing light inside a speech bubble, with smaller lights joined by lines around it](docs/images/banner.png)

# PACh

PACh runs characters that remember you, have days of their own, and sometimes write to you first.
You talk to them on PACh's own dashboard, or from SillyTavern. It needs a model server that speaks the
OpenAI API, such as KoboldCpp or llama.cpp.

![The overview page, with a card for each of two characters: what they are doing, how they feel, and the latest from their day](docs/images/overview.png)

## What it looks like

**Chat.** They remember what you talked about, and can write to you first.

![A chat with a character called Teo, who wrote first about his day and is then asked about it](docs/images/chat.png)

**Feed.** What a character has been doing, thinking and feeling, whether or not you were there.

![Teo's feed: moods, moments from his day, and a message he decided to send](docs/images/feed.png)

**The paper.** Characters who share a world get a morning paper about what happened there the day before.

![A morning paper with short articles about the day two characters had](docs/images/paper.png)

**Worlds.** Set up the place your characters share: what it is, where its people go, who lives there, and the
bonds between them and with you. The model can suggest people to fill it. See
[Building a world](#building-a-world).

![The Worlds page for the Tessel Reach: its description, who lives there, and a bond between Teo and Nkechi with scores for affection and trust](docs/images/worlds.png)

## Windows

Download `PACh-<version>-setup.exe` from the [Releases page](https://github.com/fireshaper/PACh/releases) and run
it. You need neither Docker nor Python, and it does not ask for administrator rights. The installer is not
signed, so Windows may say it does not know the publisher: choose **More info**, then **Run anyway**.

PACh opens in your browser and asks for a name and a password, then for the address of your model server. If
KoboldCpp runs on the same computer, that is `http://localhost:5001/v1`.

- **It runs by the clock.** Click PACh's icon there to open it, or right-click it to quit. Characters live their
  days while PACh is running, so by default it starts when you sign in to Windows.
- **Updating:** run the newer installer. Your characters are kept.
- **Your data** is in `%LOCALAPPDATA%\PACh`, with a log of what PACh has been doing. Uninstalling asks whether
  to delete it, and keeps it unless you say so.
- **Only this computer can reach it.** To use PACh from your phone, run it with Docker, as below.
- **Voice notes need a Kokoro server,** which the installer does not include. Everything else works without one.
  If you have one, give its address in the first setup, or later on the Settings page under **Voice**. With
  Docker Desktop you can run one on the same computer, and its address is then `http://localhost:8880`:

  ```bash
  docker run -d --name kokoro --restart unless-stopped -p 8880:8880 ghcr.io/remsky/kokoro-fastapi-cpu:latest
  ```

To build the installer yourself, see the top of [windows/build.py](windows/build.py).

## First-time setup (Docker)

1. Clone the repository and go into its folder:

   ```bash
   git clone https://github.com/fireshaper/PACh.git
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
   Two characters come with PACh and are waiting there: Teo, a freight captain, and Nkechi, who runs
   the docks he flies from. They share a world; give them a bond on the **Worlds** page to have them
   write to each other. Press **Add** on either, both or
   neither.

   New to PACh? Press **Add Teo and show me round**: he walks you through the pages in ten short stops.
   The tour can be taken again from the Settings page, under **Getting started**.

Once you have a character or two, the same page can suggest more: **Look for people** has the model read
what each character's card, lorebook, memories and storylines say, and lists the people they mention who
have no card. **Start their card** puts what is known of one into the card writer, for you to change and
save. What a character told you in chat, or remembers, is shown to you but not copied into the new card.

A character is shown a lorebook entry when one of its trigger words is said, and also when your message
is plainly about it in other words: "siblings" finds an entry about a brother. You need not think of every
word yourself. This works in English.

Teo and Nkechi's cards are in the `cards` folder. Card files of your own that you copy into it are listed
on the **Add a character** page too.

If PACh does not start, `docker compose logs pach` shows why. An error about opening the database or
permission denied usually means the data folder has the wrong owner: repeat step 2, then
`docker compose restart pach`.

**Write it again**, under the last thing a character said, asks for a different reply. **Write it again with a
note** lets you say what the new one should keep to, such as "Teo has a son". The note is not shown in the
chat and is used once; tick **Remember this** to have the character keep it as a memory. Both work in group
chats, but somebody with only a mini card has no memory to keep it in.

**Edit**, under anything a character said, lets you put it in your own words. In a group chat, when it is not
the last line, **Save and rewrite the last line** has whoever spoke last answer the new words instead.

## Building a world

Characters who live in the same world share a morning paper, and those with a bond can write to each other and meet. The
**Worlds** page is where you set one up:

- **What it is**: a short description that everyone who lives there knows.
- **Who you are here**: the name everyone there calls you, and a few lines on what they all know of you. You can be
  the new doctor in one world and yourself in another. Leave it empty to be called what each of them calls you now.
- **People**: tick who lives there. A character lives in one world at a time.
- **People without a card**: everyone there knows of them, but they have no days of their own and cannot be
  written to. They are how a world gets full without wearing out the model server.
- **Places**: a name, and a line on what everyone knows of it.
- **Bonds**: characters only write to each other, or meet on their own, if they have a bond here. Two without one
  are strangers, though you can still put them in a group chat together. A bond is what is between two people (siblings, rivals, who owes whom), with a score from 0 to 100 for
  **Affection** and one for **Trust**. You can have a bond with each of them too. Both of the two know it, and
  nobody else is told, so it is not the place for something one is hiding from the other. The scores are what
  the pair share; they are put to the characters in words, such as "real fondness and little trust", and stay
  where you set them. One you have not set is left out.

**Suggest people** has the model propose up to eight people who fit the world, and the bonds they have with each
other and with those already there. Change or drop any of them, and add the rest to the list. Nobody in the
world hears of them before that.

Tick **Choose** beside those who should be more than a name. There are two sizes of card, both written by the
model from what the page says of them:

- **Mini card**: a few lines on how they look, are and talk, written in one request. They can join a group
  chat, or be the only one in it. They speak from the mini card and from what is said there, and have no days,
  no memory and no messages of their own.
- **Full character**: a whole card, and a life like anybody else's. It is five or six requests, so allow
  several minutes for each; you can leave the page meanwhile. Somebody with a mini card can be made a full
  character at any time: the new card is built on the mini one, and they keep their bonds, their place in
  group chats, and a memory of what was said there.

**Pronouns**: a model told nothing will guess whether somebody is a he or a she, and a group chat is where it shows.
PACh works it out from what is written of each person where that is plain, and you can set it: on a character's
Card tab, or beside somebody without a card on the Worlds page. They and those around them are told, the
morning paper keeps to it, and a line in a group chat that is plainly somebody else's is written again.

**Switching worlds**: once your characters live in more than one world, the name of a world stands above them in
the side list. Press it to list another world's people and chats, those who live in none, or **All worlds** at
once. The Everyone page follows it: its overview, paper and feed are of the world chosen, and what is new in the
others stays marked as new until you look there. "New" beside it means someone in another world has written to you. Opening a character from somewhere else,
such as a notification, switches to their world. The choice is kept on each browser.

**World chat**: every world has a chat of its own, listed with its name under your characters. Press **Bring
somebody in** to have anyone who lives there join you, mini cards included, and press a name to send them away
again. It can start with one person and hold up to six at once.

- Whoever comes in partway has not heard what was said before, and whoever leaves hears nothing after. Say how they
  arrive in your next message, if it matters.
- **Set the place** says where you all are, and can be changed as the scene moves.
- **End the scene** sends everyone away. The next one starts fresh, with the old one still there to read above it.
- Full characters each keep a note of what they were there for, about ten minutes after it goes quiet.

Read a new card through on the character's Card tab. Four to eight full characters is a good start for one world.

Changing a world's name here changes it on every card. The description is sent to the model with every
request, so a short paragraph works better than a page.

## Running a second PACh on the same machine

Each one needs its own `PACH_NAME`, `PACH_PORT`, `KOKORO_PORT` and `PACH_DATA`, for example:

```
PACH_NAME=pach-new
PACH_PORT=8500
KOKORO_PORT=8881
PACH_DATA=/srv/pach-new-data
```

`KOKORO_PORT` is easy to miss. Each PACh starts a voice server beside it, in a container of its own
(`pach-kokoro`), on port 8880 unless you change it. This matters even if the first PACh is stopped:
stopping only the `pach` container leaves its voice server running and holding the port, and the new
one fails to start with "port is already allocated".

Make the new data folder first, as in step 2. Two PACh must never share one.

## Connecting SillyTavern (optional)

API type Chat Completion, source Custom (OpenAI-compatible), Custom Endpoint
`http://<this machine>:8000/v1`, and your PACh password as the Custom API Key. Then pick the character
as the model.

## Your data

Everything PACh keeps is in the data folder. Deleting that folder deletes your characters' memories and
conversations. The dashboard's Settings page has a backup to download. If a deploy tool may delete
and re-clone the repository folder, set `PACH_DATA` to a folder outside it.

## Which version is running

The foot of the dashboard's side panel shows it (on a phone, the foot of the Settings page), and PACh
prints it in `docker compose logs pach` each time it starts. After an update, check it there to see that the new one was deployed.
The number is set in `pach/__init__.py`, and nowhere else. One ending in `-dev` is the `dev` branch: work
towards that version, not yet released.

## More

- [SHARING.md](SHARING.md): a second PACh for another person on the same machine.
- [.env.example](.env.example): all the settings.
- [LICENSE](LICENSE): MIT. Use it, change it and share it, keeping the copyright notice.
