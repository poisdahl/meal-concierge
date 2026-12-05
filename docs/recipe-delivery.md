# Receive your recipes

Ask for recipes from a saved menu whenever you need them. A grocery purchase
is not required.

> Give me the saved menu's recipes, with portions and cooking instructions.

New installations use chat text by default, with PDF and available images where
the agent supports them. You can choose formats and channels independently.
Email includes the complete recipes without a duplicate PDF by default. If email
is unavailable, ask for a PDF through the supported chat or file destination.
Older installations keep their existing delivery preferences.

`show_estimate_labels` controls whether internal estimate provenance is rendered
next to a quantity or portion in future chat, PDF and email output. Turning it
off does not remove or alter the stored evidence, nor does it change frozen
outbound jobs.

## After a purchase

Choose after-purchase email to receive the purchased menu as soon as the grocery
order is confirmed and your agent can use its email connection. Interactive-only
connections default to on-request email; you can explicitly choose after-purchase
email for use while that connection is available. If it needs your attention, the
original delivery waits rather than switching sender. It works for several
purchases in one week; scheduled delivery requires an unattended-capable sender. A grocery-only purchase does not send recipes. Pending payment is not a
confirmed order, and a delayed email never causes another purchase.

The title uses the delivery date when known. Each message contains the recipes
and portions attached to that purchase, even if you have since planned another
menu. Delivery-day reminders are separate and are not enabled automatically.
Changing delivery timing affects future purchases; existing pending messages
must be reviewed before moving them to avoid duplicate sends.

## Chat, PDF and images

- “Show the recipes here.”
- “Give me a PDF of the saved menu.”
- “Include recipe photos where available.”
- “Use text only from now on.”

Recipes use the portions and ingredients saved in that menu. Source credits
and missing information remain visible. Photos are included only when available.
For long menus, text or attachments may be split into several parts.

| Agent or destination | Practical limitation |
|---|---|
| Codex or Claude Code in a terminal | Can create local files; the terminal itself does not show a PDF/image preview. |
| Codex or Claude Code in a desktop app | Use the client's file viewer for PDF and images; file access and attachment support are required. |
| Grok Bot direct conversations | Exported menu PDFs and available image files can be returned as native cards in the same conversation, with preview and save controls. |
| ChatGPT Dots | The weekly menu and shopping list appear in chat. Ask for a printable PDF to receive a verified attachment or owner-only file link. [Dots file delivery](dots.md#attachments-and-scheduled-planning) |
| Grok Bot group rooms | Recipe text is supported; PDF and image attachments are not delivered through that room transport. |
| NanoClaw | The generated attachment exports recipe PDFs for supported native delivery. Managed email is unavailable in that attachment; use a verified native email/chat connection or another configured client. |
| Hermes, OpenClaw and other destinations | File delivery depends on the configured chat/sender. Have the agent check support rather than promise attachments. |

If a PDF or image cannot be delivered, the agent should identify the omission
and offer the supported format. It must not report a local file path as a
successfully delivered attachment on another computer.

## Email connection setup

> Set up recipe email using my existing email connection. Let me choose the
> sender, recipient and whether to send after a confirmed menu purchase, on request,
> or on delivery day.

Email is optional and starts disabled in a new installation. Setup checks the
agent host's existing email connection and records your choices; it does not
send a message. Installing Meal Concierge does not create a mailbox.

The sender must be available on the computer running the Meal Concierge agent
tools. An email connector available only in another app or cloud session is
not automatically usable there. The setup supports an existing Gmail connection,
SMTP configuration or a compatible host sender. If none is available, the
installing agent can follow the
[email setup reference](recipe-delivery-reference.md#email-connection-setup).
Keep credentials in that connection's private setup, never in chat.

After setup, request a send:

> Email me the recipes for the saved menu, including the PDF if supported.

The agent should show the selected sender, recipient and timing. Enabling email
does not turn off chat. An immediate email and a later delivery-day email are
separate choices; choose both only if you want both.

## Scheduled delivery

Delivery-day recipe email requires a supported persistent scheduler, an available
host and a sender that can run unattended. Email setup alone does not create
the schedule. Ask your agent to set it up and show the saved timing.

If a confirmed order's delivery date changes, its follow-up must be rescheduled.
If the order is cancelled, the follow-up should be removed. Ask the agent to
reconcile changes made directly on the store website.

Automatic chat delivery is not provided by the shared service itself. It needs
separately verified scheduling and destination support in the host agent.
A sleeping or unavailable host cannot be assumed to send on time.

## Change, pause or stop delivery

- “Show my recipe delivery settings and pending messages.”
- “Turn off recipe email.”
- “Pause recipe delivery.”
- “Resume delivery, and show which held messages still need a decision.”

Changes affect future deliveries. Messages already sent cannot be recalled.
Turning a channel back on does not automatically send an old backlog; ask to
release or discard the specific held messages. Pausing recipe delivery does not
pause grocery planning or ordering schedules.

## If a send fails

Ask the agent to check the original delivery before trying again. A timeout can
mean the email or attachment was already accepted. Unknown outcomes remain
unresolved until there is enough evidence; do not send a duplicate just because
a receipt is missing. A confirmed failure before sending can be retried explicitly.

Email acceptance means the mail service accepted the message, not that the
recipient read it. Keep private delivery records during upgrades and recovery.
The [technical delivery reference](recipe-delivery-reference.md) covers sender
integration and troubleshooting for installation agents and maintainers.
