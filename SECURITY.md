# Security policy

## Supported versions

AFKeeper is pre-1.0 beta software. Security fixes go to the `main` branch only.
There are no backports to older versions yet.

## Reporting a vulnerability

Report security problems **privately**.

- On GitHub, open the repository's **Security** tab and choose
  **Report a vulnerability** (private vulnerability reporting).
- If private reporting is not available, contact the maintainer directly
  through GitHub. Do not open a public issue.

Please do not post details in public issues, discussions, chat rooms or social
media before a fix is available.

Include as much as you can:

- the affected part (WebBackend, BotServer, website, deploy files)
- the version, commit or branch you tested
- steps to reproduce on **your own** test instance
- the impact you expect
- an idea for a fix, if you have one

Remove real passwords, session cookies, tokens, invite links, encryption keys
and personal data from reports, logs and screenshots.

## In scope

- Sign-in, invite, password-reset and session flaws: bypass, account takeover,
  token or link leaks, missing expiry, reuse of a used link
- Admin checks: privilege escalation, disabling or demoting the last admin,
  missing audit entries, self-service limits that bypass admin controls
- Quota bypasses: linked-account limit, bot limit, Smart bot limit, commands
  without a Smart slot, automatic restore beyond limits
- Secrets: stored Minecraft tokens, the BotServer shared token, TLS setup,
  configuration or log leaks
- Web flaws in WebBackend and the website: injection, cross-site request
  forgery, cross-site scripting, open redirects
- BotServer WebSocket handler flaws: commands without a valid token, or one
  session affecting another session's bots
- Bots used to reach internal or private network targets (planned fix in
  step 8 of `progress/README.md`)

## Out of scope

- Attacks that need a valid admin account on your own instance
- Brute force or denial of service without a bypass
- Bugs in Botcraft itself. Report those to the
  [Botcraft project](https://github.com/adepierre/Botcraft). Tell us too if
  AFKeeper's integration makes the problem worse.
- Minecraft or Microsoft account bans, and Microsoft or Mojang API policy
- Demo mode: it simulates accounts and is for loopback use only

## What to expect

This project is run by volunteers and has no bug bounty.

- We aim to confirm receipt within 7 days.
- We agree a fix and a disclosure date with you.
- Please give us time to ship a fix before you publish details.
- Tell us if you want credit in the release notes.

Thank you for helping keep AFKeeper users safe.
