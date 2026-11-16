// PACh Messages: puts into the open chat what a PACh character has for you that SillyTavern never got.
//
//  1. Messages she started on her own while you were away.
//  2. Her reply to your latest message, when the browser went to sleep (a phone, a closed lid)
//     before it arrived. PACh finishes and keeps the reply either way.
//
// It also keeps the Custom model set to the character whose chat is open. SillyTavern sends your
// messages to whichever model is selected, not to the character of the chat, so without this a
// message typed in Wren's chat goes to Teo if Teo was the last one picked.
//
// It talks to PACh through SillyTavern's own server, over the connection already set up under
// API > Chat Completion > Custom. The browser never contacts PACh directly, so it works wherever
// SillyTavern itself works. Nothing is asked unless that connection is the active one.
//
// Type /pach in the chat box to run a check now and be told what it found.

const POLL_MS = 60 * 1000;
const TAG = '[PACh Messages]';

let generating = false;      // SillyTavern is waiting for a reply of its own
let busy = false;            // one check at a time
let retries = 0;             // quick re-checks after a failed one (a phone's network waking up)
const notPach = new Map();   // connections that answered like an ordinary model: url|name -> when

const ctx = () => SillyTavern.getContext();

// Characters PACh has answered for, by endpoint, so the model can be switched the moment their chat
// opens without waiting for a check. Kept across page loads.
const KNOWN_KEY = 'pach-messages.known';
const known = new Set();
try { for (const key of JSON.parse(localStorage.getItem(KNOWN_KEY) ?? '[]')) known.add(key); } catch { /* starts empty */ }

function remember(conn) {
    if (known.has(conn.key)) return;
    known.add(conn.key);
    try { localStorage.setItem(KNOWN_KEY, JSON.stringify([...known])); } catch { /* still known until reload */ }
}

/** Point SillyTavern's Custom model at the character of the open chat. True if it had to change. */
function useModel(conn) {
    const c = ctx();
    const s = c.chatCompletionSettings;
    if (s.custom_model === conn.name) return false;
    // The model field is what SillyTavern reads the setting from and saves it by.
    const field = document.getElementById('custom_model_id');
    if (field) {
        field.value = conn.name;
        if (globalThis.jQuery) globalThis.jQuery(field).trigger('input');
        else field.dispatchEvent(new Event('input', { bubbles: true }));
    }
    if (s.custom_model !== conn.name) {         // no field, or nothing listening to it
        s.custom_model = conn.name;
        c.saveSettingsDebounced?.();
    }
    const list = document.getElementById('model_custom_select');
    if (list && [...list.options].some((o) => o.value === conn.name)) list.value = conn.name;
    globalThis.toastr?.info(`Your messages now go to ${conn.name}.`, 'PACh Messages', { timeOut: 4000 });
    console.log(TAG, `model set to ${conn.name}`);
    return true;
}

/** The PACh connection for the open chat, or a sentence saying why there is none. */
function connection() {
    const c = ctx();
    const s = c.chatCompletionSettings;
    if (c.mainApi !== 'openai') return 'the API is not Chat Completion';
    if (!s || s.chat_completion_source !== 'custom') return 'the Chat Completion source is not Custom';
    if (!s.custom_url) return 'no Custom endpoint address is set';
    if (c.groupId) return 'group chats are not handled';
    if (c.characterId === undefined || c.characterId === null || !c.name2) return 'no character chat is open';
    return { url: s.custom_url, name: c.name2, key: `${s.custom_url}|${c.name2}` };
}

/** Send one PACh command and return the reply text. PACh answers commands without calling the model. */
async function ask(conn, command) {
    const response = await fetch('/api/backends/chat-completions/generate', {
        method: 'POST',
        headers: ctx().getRequestHeaders(),
        cache: 'no-cache',
        body: JSON.stringify({
            chat_completion_source: 'custom',
            custom_url: conn.url,
            model: conn.name,
            messages: [{ role: 'user', content: command }],
            stream: false,
            max_tokens: 1,      // if this is not PACh after all, a real model stops after one token
            temperature: 0,
        }),
    });
    if (!response.ok) throw new Error(`SillyTavern answered ${response.status} when asked to reach PACh`);
    const data = await response.json();
    if (data?.error) throw new Error(`PACh could not be reached: ${data.error.message ?? JSON.stringify(data.error)}`);
    const text = data?.choices?.[0]?.message?.content;
    if (typeof text !== 'string') throw new Error('the answer had no text in it');
    return text;
}

const squash = (s) => String(s ?? '').replace(/\s+/g, ' ').trim();

/** The same message. What PACh received can have had text put around it by SillyTavern or an extension. */
function sameMessage(mine, theirs) {
    const a = squash(mine), b = squash(theirs);
    return a.length > 0 && b.length > 0 && (a === b || b.includes(a) || a.includes(b));
}

/** Was her reply written after my message was sent? null when my message's time cannot be read. */
function repliedAfter(replyTs, sendDate) {
    try {
        const sent = ctx().timestampToMoment(sendDate);
        const replied = Date.parse(replyTs);
        if (!sent || !sent.isValid() || Number.isNaN(replied)) return null;
        return replied >= sent.valueOf() - 5000;
    } catch {
        return null;
    }
}

async function addToChat(text, when) {
    const c = ctx();
    const stamp = Number.isNaN(Date.parse(when)) ? new Date() : new Date(when);
    const message = {
        name: c.name2,
        is_user: false,
        is_system: false,
        send_date: stamp.toISOString(),
        mes: text,
        extra: { pach: true },
    };
    c.chat.push(message);
    c.addOneMessage(message);
    await c.saveChat();
}

/** One check. Returns a sentence saying what happened, for /pach and the console. */
async function look() {
    const conn = connection();
    if (typeof conn === 'string') return `Nothing asked: ${conn}.`;
    if (Date.now() - (notPach.get(conn.key) ?? 0) < 60 * 60 * 1000) {
        return `Nothing asked: ${conn.url} did not answer like PACh earlier.`;
    }
    const chatId = ctx().getCurrentChatId();
    const answer = await ask(conn, '!pending');
    if (!answer.startsWith('(PACh:pending ')) {
        notPach.set(conn.key, Date.now());             // some other model lives at this address
        return `${conn.url} did not answer like PACh. It said: ${answer.slice(0, 80)}`;
    }
    const data = JSON.parse(answer.slice('(PACh:pending '.length, answer.lastIndexOf(')')));
    const c = ctx();
    // The chat may have been switched while waiting, and PACh with a single character answers
    // for her whatever name it is asked about.
    if (c.getCurrentChatId() !== chatId) return 'The chat was switched while asking.';
    if (data.character !== c.name2) return `PACh answered for ${data.character}, but this chat is with ${c.name2}.`;

    const did = [];
    remember(conn);
    if (useModel(conn)) did.push(`set the model to ${conn.name}`);
    // Her reply to my latest message, if it never arrived.
    const mine = c.chat[c.chat.length - 1];
    let why;
    if (!data.last || !data.last.reply) why = 'PACh has no finished exchange on record';
    else if (!mine) why = 'this chat is empty';
    else if (!mine.is_user) why = 'the last message here is not yours, so no reply is missing';
    else if (!sameMessage(mine.mes, data.last.user)) {
        why = `your last message here ("${squash(mine.mes).slice(0, 40)}") is not the one PACh last answered `
            + `("${squash(data.last.user).slice(0, 40)}")`;
    } else {
        const after = repliedAfter(data.last.ts, mine.send_date);
        // While SillyTavern still thinks it is waiting, only step in once the reply has plainly
        // had time to arrive and did not.
        if (after === false) why = `PACh's reply (${data.last.ts}) is older than your message (${mine.send_date})`;
        else if (generating && !(after === true && data.last.age > 20)) why = 'SillyTavern is still waiting for the reply itself';
        else {
            await addToChat(data.last.reply, data.last.ts);
            did.push('added the reply that never arrived');
        }
    }
    if (why) did.push(`no reply added: ${why}`);

    // Messages she started on her own.
    const waiting = Array.isArray(data.messages) ? data.messages : [];
    if (waiting.length && generating) did.push(`${waiting.length} of her own messages wait until SillyTavern is idle`);
    else if (waiting.length) {
        const shown = [];
        for (const m of waiting) {
            if (ctx().getCurrentChatId() !== chatId) break;
            await addToChat(m.text, m.ts);
            shown.push(m.id);
        }
        if (shown.length) {
            await ask(conn, `!delivered ${shown.join(',')}`);
            globalThis.toastr?.info(`${c.name2} sent you ${shown.length === 1 ? 'a message' : `${shown.length} messages`} while you were away.`);
            did.push(`added ${shown.length} of her own messages`);
        }
    } else did.push('no messages of her own waiting');
    return `Asked PACh about ${c.name2}: ${did.join('; ')}.`;
}

async function check(manual = false) {
    if (busy) return 'A check is already running.';
    if (!manual && document.visibilityState !== 'visible') return 'The page is hidden.';
    busy = true;
    let outcome;
    try {
        outcome = await look();
        retries = 0;
        console.log(TAG, outcome);
    } catch (error) {
        outcome = `Check failed: ${error?.message ?? error}`;
        console.warn(TAG, outcome);
        // A phone that has just woken often has no network for a few seconds.
        if (!manual && retries < 3) { retries += 1; setTimeout(check, 5000); }
    } finally {
        busy = false;
    }
    return outcome;
}

const soon = (ms) => setTimeout(check, ms);

(function start() {
    const c = ctx();
    const { eventSource, eventTypes } = c;
    eventSource.on(eventTypes.GENERATION_STARTED, (_type, _options, dryRun) => { if (!dryRun) generating = true; });
    eventSource.on(eventTypes.GENERATION_ENDED, () => { generating = false; soon(3000); });
    eventSource.on(eventTypes.GENERATION_STOPPED, () => { generating = false; soon(3000); });
    eventSource.on(eventTypes.CHAT_CHANGED, () => {
        generating = false;
        // A character PACh is known to have: switch at once, before anything can be typed.
        const conn = connection();
        if (typeof conn !== 'string' && known.has(conn.key)) useModel(conn);
        soon(1500);
    });
    eventSource.on(eventTypes.APP_READY, () => soon(3000));
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') soon(1500); });
    setInterval(check, POLL_MS);

    // /pach: check now and say what was found. The only way to see what happened on a phone.
    const report = async () => {
        notPach.clear();
        const outcome = await check(true);
        globalThis.toastr?.info(outcome, 'PACh Messages', { timeOut: 15000, extendedTimeOut: 15000 });
        return '';
    };
    try {
        c.SlashCommandParser.addCommandObject(c.SlashCommand.fromProps({
            name: 'pach',
            callback: report,
            helpString: 'Ask PACh now for anything this chat is missing, and say what was found.',
        }));
    } catch (error) {
        console.warn(TAG, 'could not add the /pach command', error);
    }
    console.log(TAG, 'loaded');
})();
