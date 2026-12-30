import asyncio
import io
import json
import os
import signal
import stat
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

MAX_BYTES = 256 * 1024
COMMAND_TIMEOUT = 60


class Filesystem:
    def __init__(self, root, state_file):
        self.root = Path(root).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("FS_ROOT must be a directory")
        if self.root == Path("/"):
            raise ValueError("Choose a specific directory, not /")
        self.state_file = Path(state_file).expanduser()
        self.cwd = self.root
        try:
            data = json.loads(self.state_file.read_text())
            if data["root"] == str(self.root):
                self.cwd = self.resolve(data["cwd"])
                if not self.cwd.is_dir():
                    self.cwd = self.root
        except (OSError, ValueError, KeyError, TypeError):
            self.cwd = self.root

    def resolve(self, raw="."):
        p = Path(raw or ".").expanduser()
        if not p.is_absolute():
            p = self.cwd / p
        # Check the requested path and the resolved target; reject hidden paths
        # and symlinks that escape the configured directory.
        for candidate in (Path(os.path.abspath(p)), p.resolve(strict=True)):
            if not candidate.is_relative_to(self.root):
                raise ValueError("Path is outside the allowed directory")
            if any(
                part.startswith(".") for part in candidate.relative_to(self.root).parts
            ):
                raise ValueError("Hidden files and directories are disabled")
        return p.resolve(strict=True)

    def cd(self, directory):
        target = self.resolve(directory) if directory else self.root
        if not target.is_dir():
            raise ValueError("Not a directory")
        self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.state_file.parent, delete=False
        ) as f:
            tmp = Path(f.name)
            try:
                json.dump({"root": str(self.root), "cwd": str(target)}, f)
                f.flush()
                os.fsync(f.fileno())
                os.replace(tmp, self.state_file)
            finally:
                tmp.unlink(missing_ok=True)
        self.cwd = target
        return str(target)

    def ls(self, directory="."):
        path = self.resolve(directory)
        if not path.is_dir():
            raise ValueError("Not a directory")
        lines = []
        for entry in path.iterdir():
            if entry.name.startswith("."):
                continue
            # Display names only, not contents or symlink targets.
            suffix = "@" if entry.is_symlink() else "/" if entry.is_dir() else ""
            name = entry.name.replace("\n", "\\n").replace("\r", "\\r")
            lines.append(name + suffix)
            if len(lines) >= 2000:
                lines.append("[Listing capped at 2000 entries]")
                break
        return "\n".join(sorted(lines)) or "(empty directory)"

    def cat(self, raw):
        path = self.resolve(raw)
        # O_NONBLOCK prevents hanging on a named pipe; fstat rejects special files.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("Only ordinary files can be read")
            data = f.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("File exceeds the 256 KiB text limit")
        if b"\x00" in data:
            raise ValueError("Binary files are not supported yet")
        try:
            return path, data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Only UTF-8 text files are supported") from None


async def run_command(cmd, cwd):
    if not cmd.strip():
        raise ValueError("Enter a shell command.")

    output = bytearray()
    truncated = False
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as pipe, os.fdopen(write_fd, "wb") as writer:
        # Own the output pipe so it can be closed even if a detached child keeps it open.
        reader = asyncio.StreamReader()
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), pipe
        )
        try:
            process = await asyncio.create_subprocess_shell(
                cmd,
                cwd=cwd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=writer,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            writer.close()
            try:
                async with asyncio.timeout(COMMAND_TIMEOUT):
                    while chunk := await reader.read(8192):
                        remaining = MAX_BYTES - len(output)
                        output.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            truncated = True
                    status = f"Exit code: {await process.wait()}"
            except (TimeoutError, asyncio.CancelledError) as exc:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                status = f"Command timed out after {COMMAND_TIMEOUT} seconds."
        finally:
            transport.close()

    text = output.decode("utf-8", errors="replace") or "(no output)"
    if truncated:
        text += "\n[Output truncated]"
    return f"{status}\n\n{text}"


def main():
    import discord
    from discord import app_commands

    def require_env(name):
        value = os.getenv(name)
        if value is None:
            raise RuntimeError(
                f"Missing required environment variable: {name} (add it to .env)"
            )
        return value

    token = require_env("DISCORD_TOKEN")
    owner_id = int(require_env("DISCORD_OWNER_ID"))
    guild_id = int(require_env("DISCORD_GUILD_ID"))
    channel_id = int(require_env("DISCORD_CHANNEL_ID"))
    fs = Filesystem(
        require_env("FS_ROOT"),
        os.getenv("FS_STATE", "~/.local/state/discord-fs-bot/state.json"),
    )
    guild = discord.Object(id=guild_id)
    lock = asyncio.Lock()

    class PrivateTree(app_commands.CommandTree):
        async def interaction_check(self, interaction):
            allowed = (
                interaction.user.id == owner_id
                and interaction.guild_id == guild_id
                and interaction.channel_id == channel_id
            )
            if not allowed:
                await interaction.response.send_message(
                    "Access denied.", ephemeral=True
                )
            return allowed

    class Client(discord.Client):
        async def setup_hook(self):
            await tree.sync(guild=guild)

        async def on_ready(self):
            print(f"Connected as {self.user}; filesystem commands ready.", flush=True)

    client = Client(
        intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none()
    )
    tree = PrivateTree(client)
    languages = {
        ".py": "python",
        ".js": "javascript",
        ".ts": "typescript",
        ".tsx": "tsx",
        ".json": "json",
        ".sh": "bash",
        ".rs": "rust",
        ".go": "go",
        ".c": "c",
        ".cpp": "cpp",
        ".html": "html",
        ".css": "css",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".sql": "sql",
    }

    async def send_output(interaction, output, filename, lang=""):
        output = output or "(empty file)"
        # Preserve exact content in an attachment if it cannot fit safely in a fenced block.
        if len(output.encode("utf-16-le")) // 2 <= 1800 and "```" not in output:
            await interaction.followup.send(f"```{lang}\n{output}\n```", ephemeral=True)
        else:
            await interaction.followup.send(
                "Output attached.",
                file=discord.File(io.BytesIO(output.encode()), filename=filename),
                ephemeral=True,
            )

    async def deliver(interaction, fn, filename="output.txt"):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with lock:
                result = await asyncio.to_thread(fn)
            if isinstance(result, tuple):
                path, output = result
                filename = path.name
                lang = languages.get(path.suffix.lower(), "")
            else:
                output, lang = result, ""
            await send_output(interaction, output, filename, lang)
        except (OSError, ValueError, RuntimeError) as exc:
            await interaction.followup.send(
                f"Cannot complete request: {str(exc)[:500]}", ephemeral=True
            )

    @tree.command(
        name="ping", description="Check whether the laptop bot is online", guild=guild
    )
    async def ping(interaction: discord.Interaction):
        await interaction.response.send_message("Laptop bot online.", ephemeral=True)

    @tree.command(
        name="pwd", description="Show your current working directory", guild=guild
    )
    async def pwd(interaction: discord.Interaction):
        await deliver(interaction, lambda: str(fs.cwd))

    @tree.command(
        name="cd",
        description="Change directory; omit path to return to the allowed root",
        guild=guild,
    )
    async def cd(interaction: discord.Interaction, path: str = ""):
        await deliver(interaction, lambda: fs.cd(path))

    @tree.command(name="ls", description="List files and directories", guild=guild)
    async def ls(interaction: discord.Interaction, path: str = "."):
        await deliver(interaction, lambda: fs.ls(path), "listing.txt")

    @tree.command(
        name="cat",
        description="Read a UTF-8 text file with code formatting",
        guild=guild,
    )
    async def cat(interaction: discord.Interaction, path: str):
        await deliver(interaction, lambda: fs.cat(path))

    @tree.command(
        name="run", description="Run a shell command on the laptop", guild=guild
    )
    @app_commands.describe(cmd="Shell command to execute")
    async def run(interaction: discord.Interaction, cmd: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with lock:
                cwd = fs.cwd
            output = await run_command(cmd, cwd)
            await send_output(interaction, output, "run.txt")
        except (OSError, ValueError, RuntimeError) as exc:
            await interaction.followup.send(
                f"Cannot complete request: {str(exc)[:500]}", ephemeral=True
            )

    client.run(token, log_level=20)


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        from tests.test_filesystem import FilesystemTest

        FilesystemTest("test_filesystem").debug()
        print("Filesystem self-test passed.")
    else:
        main()
