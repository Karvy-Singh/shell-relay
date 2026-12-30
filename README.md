# shell-relay
An agent using discord interface to remotely access Linux system shell commands and filesystem with OpenCode (AI coding agent) integration.

## Running shell commands

Use `/run cmd:` followed by a command, for example `/run cmd:uname -a` or
`/run cmd:printf 'hello\n' | wc -l`. Any tool on the bot's `PATH` is available.

The command runs in a fresh, non-interactive shell starting in the directory set
by `/cd`. It has the bot's OS permissions and can access paths outside `FS_ROOT`.
The reply is private and contains the exit status and combined stdout/stderr;
long output is attached. Commands time out after 60 seconds.
