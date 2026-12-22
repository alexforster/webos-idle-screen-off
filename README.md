# Idle Screen Off

It turns out there's no way for stock LG webOS TVs to automatically sleep after a period of inactivity. **Idle Screen Off** turns off your rooted LG webOS TV after a period of inactivity, instead of showing the stock Clock screensaver.

This app replaces the stock screensaver with a new screensaver that calls the internal `powerOff` API with `reason: "remoteKey"` as soon as it's activated. In other words, this custom screensaver emulates you turning the TV off with your remote.

![Idle Screen Off UI](docs/screenshots/main.png)

## How it works

When **Idle Screen Off** is enabled:

1. The TV's idle timer triggers `tvpowerd` to launch `com.webos.app.screensaver`.
2. The replacement screensaver calls `com.webos.service.tvpower/power2/powerOff` with `{"reason":"remoteKey"}`, falling back to `power/powerOff` for compatibility.
3. The TV enters active standby (`POWER OFF / sub state: active standby`).

You can wake it again as you normally would with the remote's power button.

## Compatibility and verification

Tested on multiple LG G6 OLEDs running webOS TV 11.x (`starfish`). The app falls back to older APIs where possible, but runtime behavior on other models, webOS releases, and non-`alwaysReady` modes has not been tested.

On the tested TVs:

- Applying and reverting the replacement works, and both the idle timer and a manual screensaver trigger put the TV into active standby.
- The remote power button and `power2/powerOn` with `reason: "remoteKey"` both wake the TV in exactly the same way. SSH and Luna remain reachable depending on your sleep settings.
- Uninstalling the app reverts all changes using a background inotify watcher that restores the stock screensaver, removes the boot hook, disables `screenSaverEnabled`, and then deletes itself.

## Install and use

Install the IPK through webOS Brew's Homebrew Channel.

For local testing, copy the IPK to the TV and run the root app install service:

```sh
luna-send -t 1 -f luna://com.webos.appInstallService/dev/install \
  '{"id":"testing","ipkUrl":"/tmp/com.github.alexforster.idlescreenoff_1.0.0_all.ipk","subscribe":true}'
```

Once installed, open the **Idle Screen Off** app and choose `Off`, `3`, `10`, `20`, or `30 minutes`. The app verifies that the correct settings have been applied and displays the current status after each change.

To manage the app directly, run these commands as root on the TV:

```sh
cd /media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets
./apply.sh status
./apply.sh apply 10
./apply.sh revert
```

`apply [3|10|20|30]` checks the existing mount and boot hook, starts the uninstall watcher, mounts the replacement screensaver, refreshes SAM, enables `screenSaverEnabled`, and links the boot hook. It uses a non-blocking lifecycle lock and checks that existing mounts and hooks belong to this app. If you provide a duration, it sets and verifies `option.screenSaverTimer` and `option.checkChangedScreenSaverTimerByUser: "user"`; otherwise, it leaves the timer unchanged. It also verifies that SAM reports `appInfo.type == "web"`.

`revert` removes the mount and hook only if they belong to this app, refreshes SAM, disables `screenSaverEnabled`, and stops the watcher after cleanup succeeds. It verifies that SAM reports the stock app as `appInfo.type == "flutter"` and leaves the idle timer unchanged.

The background inotify watcher cannot guarantee cleanup on every uninstall path. For a guaranteed cleanup, choose **Off** in the app or run `apply.sh revert` before uninstalling.
