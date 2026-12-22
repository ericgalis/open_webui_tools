# Timesheet condenser (Open WebUI tool)

Turns a weekly subcontractor timesheet (`.xlsx`) into the JSON that InvoiceNinja's **Tasks > Import timesheet** dialog
takes. The tool reads the workbook and rounds; the model writes the client-ready descriptions, so a local model
(`local-private`) is enough and nothing leaves the host.

- `timesheet_read`: the attached `.xlsx` or `.csv` (or CSV text pasted into the chat, if the attachment cannot be read), as `{worker, days: [{date, raw_hours, notes}]}`.
- `timesheet_build`: checks the descriptions (1 to 2 short lines), rounds hours to quarter hours with the
  largest-remainder method per ISO week (same as the Clockify import, so the week's total is exact) and returns the file content.
- `../prompts/timesheet_agent.md` is the model's instructions: create a model in Open WebUI on `local-private` with this
  tool and prompt, Native function calling on.

The workbook layout it expects: a `Name` header row with day columns like `Mon 12-14`, the decimal hours in the row below
and the work notes under that; the year comes from the title lines. Another layout needs a change to `parse_timesheet`.

Output (`version` 1):

```json
{"version": 1, "worker": "...", "entries": [{"date": "2026-12-14", "raw_hours": 2.0, "hours": 2.0, "description": "..."}], "total_hours": 2.0}
```

The importer re-rounds from `raw_hours` itself; `hours` is for reading. After editing the tool run `python3 owui_timesheet/export.py`
and re-import `timesheet.json` in Workspace > Tools. Tests: `owui_timesheet/tests` (pytest, any Python).
