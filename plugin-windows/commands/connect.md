---
description: Connect this computer to your Hours AI account and send your AI coding sessions (passwords, keys, ID numbers, bank and card numbers, health records and images removed first) (for a computer that already has the plugin)
argument-hint: <site-address> <pairing-code> [repair]
disable-model-invocation: true
---

The user wants to connect this computer to Hours AI. They copied this line from the Hours AI connect page in their browser, where they already accepted the collection notice. Pairing refuses the code without that consent.

Site address: `$0`
Pairing code: `$1`
Third word (optional): `$2`

Follow these steps exactly. Do not run any other command, and do not read, open or summarize any transcript file.

1. Check both values before running anything.
   - The site address must match `^https://[a-z0-9.-]+(:[0-9]+)?/?$`, or for local testing `^http://(localhost|127\.0\.0\.1)(:[0-9]+)?/?$`.
   - The pairing code must match `^HRS-[A-Z2-9]{4}-[A-Z2-9]{4}$`.
   - If either check fails, stop. Tell the user: "That line does not look right. Copy the whole line from the Hours AI page and paste it again." Run nothing.

2. Pair this computer and send. Run this one command, putting the two checked values inside the single quotes. Use the Bash tool when it is there. With the PowerShell tool instead, put `& ` in front of the command and change nothing else.

   ```
   "${CLAUDE_PLUGIN_DATA}/python/python.exe" -I -B "${CLAUDE_PLUGIN_ROOT}/scripts/hours_collect.py" --data-dir "${CLAUDE_PLUGIN_DATA}" --pair '<PAIRING CODE>' --endpoint '<SITE ADDRESS>' --yes --detach
   ```

   It wakes the site, redeems the code and counts the sessions on this computer (Claude Code, Codex, Gemini CLI, Antigravity and Copilot CLI). Then it removes passwords, keys, ID numbers, bank and card numbers, health records and images on this computer and sends them, in a background process, so the command returns at once.

   If the command says the file `python.exe` is not found, stop and tell the user: "Hours AI needs its own Python on this computer. Paste the Windows line from the Hours AI page into PowerShell once." Run nothing else.

   Add ` --repair` to the end of that command only when the third word is exactly `repair`, or when the step below tells you to after the user said yes.

3. If the command's last JSON line has `"error": "already_paired"`, this computer is already connected to an Hours AI account on a different site (the plain-text lines name it). The pairing code was not used. Show the user those lines and ask: "Switch this computer to the new account?" Do nothing else until they answer. If they say yes, run the same command again with ` --repair` added. If they say no, stop; this computer stays as it was. Never add `--repair` without a clear yes from the user in this chat.

   If the last JSON line has `"error": "paired_elsewhere"`, this computer is connected to another Hours AI account. Show the user only the plain-text line it printed and stop. Do not run anything again, and never add `--repair`: only that other account can disconnect this computer.

4. Show the user the plain-text lines the command printed (not the JSON lines). If it failed, show its message and stop. If the lines say no sessions were found, say that and stop: nothing was sent and there is no score yet. Otherwise tell the user to go back to the Hours AI page in their browser, and that new sessions are sent each time a Claude Code session starts or ends.
