---
name: imessage
description: Send the operator an iMessage from a task (`utils.imessage`): when a long run finishes, a result needs their eyes, or the task is blocked on them. Goes to their own phone through Messages.app.
---

# iMessage the operator

```bash
<python> -m utils.imessage "romans: The Tiber floods story is published, 14 beats"
```

`<python>` is the interpreter your brief names, run from the project's directory.

```python
from utils import imessage
imessage.send("ml: sweep done, best val loss 0.412 (run 7)")
```

`send` returns True once Messages accepted the text, False (with the reason on stderr) when
it could not. It raises if no number is configured. The number is `DEX_IMESSAGE_TO`, else
`notify.imessage` in `~/.dex/router.json`: the operator's own phone.

## When to send one

- The operator asked to be told (by text, when done, if it fails ...).
- A long task (an hour or more) finished, or failed in a way that needs them.
- The task is blocked on something only they can do.

Not for progress updates, not for every task, and never more than one or two per task: each
one buzzes their phone. Start with the project and say the outcome in one or two sentences;
put details in the task's own output, not the message. Never put secrets, keys or passwords in
one. Send only to the operator's number: `to=` is for a number they gave for this purpose.

The model router texts the same number on its own when an API key starts or stops using the
local models (`scripts/router_notify.py`); a task does not need to report that.
