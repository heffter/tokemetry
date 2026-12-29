# Collector on macOS

Install it as described in the [collector guide](collector.md):

```bash
deploy/collector/install.sh \
  --server-url http://192.168.1.20:8787 \
  --machine-name my-mac
```

This page has only what is special about macOS. The installer has not been tested
on a real Mac yet; please
[open an issue](https://github.com/heffter/tokemetry/issues) if something does
not work.

## How it runs

It runs as a **launchd agent**: it starts at login and is started again when it
ends.

## Restart and logs

```bash
# After a change of the config:
launchctl unload ~/Library/LaunchAgents/com.tokemetry.collector.plist
launchctl load   ~/Library/LaunchAgents/com.tokemetry.collector.plist

launchctl list | grep tokemetry                 # is it loaded?
tail -f ~/Library/Logs/tokemetry-collector.log  # the log
```

## Problems

- **`limits for anthropic unavailable: no OAuth token`.** Claude Code keeps its
  sign-in in the macOS keychain, where the collector does not look. Usage is
  uploaded all the same. Limits belong to the account, so another computer on the
  same account can report them.
- **`Operation not permitted`.** The files are in a place that macOS protects.
  Give the terminal (or the collector program) Full Disk Access under System
  Settings > Privacy & Security.
- **It does not start at login.** Check that the paths under `ProgramArguments`
  in the plist file exist.

## Register the agent by hand

After an install with `--no-service`:

```bash
cp deploy/collector/launchd/com.tokemetry.collector.plist ~/Library/LaunchAgents/
```

Replace every `CHANGE_ME` in the copy with your macOS user name, then load it:

```bash
launchctl load ~/Library/LaunchAgents/com.tokemetry.collector.plist
```
