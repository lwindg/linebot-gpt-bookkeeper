# Private configuration

This repository is public. Personal settings live in a separate **private** repository, checked out
next to this one as `../bookkeeper-private` (override with `BOOKKEEPER_PRIVATE_DIR`).

| Private file | Purpose | Public counterpart |
|---|---|---|
| `profile.yaml` | Telegram ID, bot handle, default projects, extra report commands, prompt hints | `app/config/profile.example.yaml` |
| `payment_methods.yaml` | Private accounts, merged over the public list | `app/config/payment_methods.yaml` |
| `automation_rules.yaml` | Recurring transfers and statement sources | `app/config/automation_rules.example.yaml` |
| `reporting.yaml` | Reporting scopes | `app/config/reporting.example.yaml` |

- Without the private directory (for example on Vercel), the public files are used.
- The `/settings` page writes to the private directory; commit those changes there.
- Restart the services after editing `profile.yaml` or `payment_methods.yaml`.
- Tests use the fake settings in `tests/fixtures/private`.
- Tokens and passwords belong in neither repository. They stay in `~/.openclaw` and `.env`.

**Do not add real names, account numbers, amounts or IDs to this repository, including tests and docs.**
