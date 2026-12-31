# Bot Commands

## /create-event

Opens a form to create a new event and post its RSVP message.

**Command options:**
- `channel` — the channel to post the RSVP message in.
- `rsvp_options` — comma-separated list of RSVP choices (min 2). Autocompletes with presets: `Yes, No, Maybe` / `Playing, Watching, Can't make it` / `Going, Not Going` / `Available, Unavailable, Maybe`. You can also type your own.
- `recurrence` — `One-off`, `Weekly`, or `Monthly`.
- `instances` — how many upcoming occurrences to keep posted at once for a recurring event (1–10, default 1). As one instance expires or is cancelled, the next one is automatically posted to keep this many active.

**Form fields (after running the command):**
- `Event Name`
- `When?` — natural language, e.g. `Saturday 2pm`, `5 July 14:00`, `next Friday 3pm`. Interpreted in the server's timezone (see `/set-timezone`, default `UTC`).
- `Duration` — e.g. `90 minutes`, `2 hours`, `1h 30m`
- `Description` (optional)
- `Image URL` (optional) — shown as the embed image

The event date must be in the future.

## /edit-event

Edit an active event. Autocompletes to a list of events you created — or, if you have **Manage Server**, every active event in the server.

Opens a pre-filled form with the same fields as `/create-event` (minus channel/RSVP options/recurrence — those can't be changed after creation). Updates the RSVP message and the linked Discord scheduled event in place.

For a recurring event, pass `apply_to_future: True` to apply the changes to this and every later active instance in the series (name, description, duration, and image apply identically; each instance's date/time shifts by the same amount you moved this one). Defaults to editing just this one instance.

**Only the event's creator, or someone with Manage Server, can edit it.**

## /cancel-event

Cancel an active event. Autocompletes to a list of events you created — or, if you have **Manage Server**, every active event in the server.

**Command options:**
- `event_id` — the event to cancel.
- `apply_to_future` — `true` cancels this and every later active instance of a recurring event; default (`false`) cancels only this one instance (and, if recurring, immediately posts the next instance to keep the pool full).

**Only the event's creator, or someone with Manage Server, can cancel it.**

## /set-timezone

Sets the timezone used to interpret event times typed into `/create-event` and `/edit-event` forms in this server (default: `UTC`).

**Command options:**
- `timezone` — an IANA timezone name, e.g. `Pacific/Auckland`, `Australia/Sydney`, `Europe/London`. Autocompletes as you type.

Requires **Manage Server** permission. Discord always displays event times to each viewer in their own local time regardless of this setting — it only controls how the bot interprets what you *type* when creating or editing an event.

## /schedule

Posts an "Upcoming Events" list in the current channel, showing all active events grouped by day (for the coming week) and by month (further out), with RSVP counts and a link to each event's RSVP message.

Optionally pass `channel` to only list events that were posted in that channel. To include more channels, also fill in `channel_2` … `channel_5` — the list then shows events from any of the chosen channels.

Running `/schedule` again in the same channel deletes the old list and reposts a fresh one — the list is also auto-refreshed any time an event is created, edited, cancelled, or RSVPed to, so it stays at the bottom of the channel. The channel filter (if any) is remembered and preserved across those auto-refreshes.

## /missing-rsvps

Posts a list of everyone on the team roster who hasn't responded to an event yet, grouped by their assigned leader and labeled with that group's position (e.g. **Leader 2** (Back Row)). Any response (including "No") counts as responded. Names are shown as mentions so leaders can click through to message people — nobody gets pinged.

**Command options:**
- `event_id` — the event to check. Autocompletes to active events in the server, with dates so recurring instances can be told apart.

The roster is read live from the Google Sheet set in the `ROSTER_SHEET_URL` environment variable, so edits to the sheet apply immediately. The sheet must be shared as **Anyone with the link → Viewer** and have `Name`, `Leader assigned` and `Discord ID` columns, plus optionally `Position group`, in its first row (other columns are ignored). An optional `Ignore` column leaves out any row set to `Yes` (or a ticked checkbox) — e.g. players on another team. Other rows without a valid Discord ID are skipped and counted in the footer, so missing IDs are easy to spot; people with no leader are listed under **Unassigned**.

## RSVP message buttons

Every event's RSVP message has:
- **One button per RSVP option** (e.g. Yes / No / Maybe) — anyone can click to RSVP. Clicking again changes your existing RSVP.
- **Edit** — opens the same form as `/edit-event`. Creator or Manage Server only.
- **Delete** — cancels the event, removes it from the schedule, cancels its Discord scheduled event, and deletes the RSVP message. Creator or Manage Server only.

## Facebook reel embeds

Off unless the `REEL_EMBED_HOST` environment variable is set. When on, posting a Facebook reel link (`facebook.com/reel/…` or `facebook.com/share/r/…`) makes the bot reply with a version of the link that plays inside Discord, without pinging anyone, and hide Facebook's own preview on the original message.

To enable:
1. In the Discord Developer Portal, open the app's **Bot** page and turn on **Message Content Intent**. Do this first — the bot can't log in if the variable is set without it.
2. Set `REEL_EMBED_HOST=facebed.com` and restart the bot.
3. Optionally give the bot **Manage Messages** so it can hide the original preview. It also needs **Send Messages**, **Read Message History** and **Embed Links** in the channel.

Only those two kinds of link are touched — every other Facebook link is left alone. Unset the variable to turn it off again. To skip a single link, wrap it in `<…>`; links in spoiler tags stay spoilered.

Videos are served through [facebed](https://github.com/facebed/facebed), a third-party open-source service, which sees the reel links but not the message or who posted it. It can be self-hosted — set the variable to your own host name. Private, friends-only and 18+ reels won't play.

## Automatic behavior

- Events expire automatically 5 minutes after checking past `event start time + duration`: the RSVP message is deleted, the linked Discord scheduled event is cancelled, and — if the event is recurring — the next instance in the series is posted.
- Every event also gets a matching native Discord "Scheduled Event" that mirrors its time and name.
