# Collector on Linux

Install it as described in the [collector guide](collector.md):

```bash
deploy/collector/install.sh \
  --server-url http://192.168.1.20:8787 \
  --machine-name my-laptop
```

This page has only what is special about Linux.

## How it runs

It runs as a **systemd user service**: it starts at login and is started again
after a crash. The installer also runs `loginctl enable-linger`, so that the
collector keeps running when you are logged out. If that needs more rights, the
installer prints the `sudo` command for it.

## Restart and logs

```bash
systemctl --user restart tokemetry-collector    # after a change of the config
systemctl --user status tokemetry-collector
journalctl --user -u tokemetry-collector -f     # the log
```

## Problems

- **It stops when you log out.** Run `sudo loginctl enable-linger "$USER"`.
- **It finds no files or may not read them.** The service runs as the user who
  installed it. Install it, without `sudo`, as the user who runs your AI tools.

## Register the service by hand

After an install with `--no-service`:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/collector/systemd/tokemetry-collector.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tokemetry-collector
loginctl enable-linger "$USER"
```

Edit `ExecStart` in the file if your paths differ.
