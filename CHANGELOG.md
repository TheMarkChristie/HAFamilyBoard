# Changelog

## 0.4.2

- Removing the last set-up and adding one again brings the card back without restarting Home Assistant.

## 0.4.1 (29 November 2026)

A code review found these. Each fix has a test that fails without it.

| What changed | Why |
|---|---|
| A ticked calendar or to-do list that no longer exists gets its own box, marked "(gone)", under the account's Configure. | The form could not be saved while a gone item was ticked, so the repair that asked you to untick it could not be done. Items that went before this version are shown by their entity id, because their names were not kept. |
| A sign-in that expires, is declined, uses the wrong account or cannot connect now returns to "Sign in again" with the reason. | Before, the flow ended and took the repair with it, and nothing asked again until a restart. |
| A To Do due date is read as the nearest UTC midnight, and a tick sends only the status. | Dates set in a time zone east of UTC showed a day early, and every tick from Home Assistant wrote the early date back to To Do. Dates already moved by earlier ticks are not repaired. |
| A calendar or list the account reports as gone counts as missing: the board stays current and a repair names it. The log names what keeps a board stale. | One deleted calendar kept the whole board showing "Last updated" for ever, with nothing saying why. |
| The tests, the test fixture and the examples use an invented household. | A public project should hold sample data only. |

The project history was restarted from this version, so earlier versions and releases are no longer published.
