- An AI session can no longer start a new session past a resumable one by giving a reason.
  `-O` names a task that `[sessions_reuse] approval_command` checks for the owner's request,
  and the refusal's first line is the command to run instead.
- `ai c|cx|g NAME -r` restores a conversation that is missing on this machine with the
  `[resume_restore]` command, and starts nothing when it cannot.
