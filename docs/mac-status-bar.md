# Status indicator

AgentBridge can display subscription usage in the macOS menu bar or the Windows and Linux system tray while its gateway is running. The dashboard's **Status indicator** page controls the display on the machine running the gateway.

![AgentBridge Status Bar in macOS Menu Bar](assets/status-bar-bars.png)

## Start and configure

```sh
agentbridge start
agentbridge dashboard
```

Clicking the indicator opens the live dropdown menu showing current usage percentages, reset times, provider toggles, and dashboard shortcuts:

![AgentBridge Status Bar Dropdown Menu](assets/status-bar-menu.png)

The indicator is enabled by default. On **Status indicator** in the web dashboard, you can turn it off or on, choose one or two providers, select a display style and refresh interval, then save:

![Status indicator settings in dashboard](assets/ui-status-indicator.png)

Changes reach the indicator on its next poll; hiding it does not stop the gateway or usage tracking. If you started with `--no-tray`, restart without that option to use the indicator. Install and sign in to the relevant agent CLIs separately; available usage data and reset times depend on the provider and platform.

- **Usage bars:** on macOS, the top bar represents the 5-hour window and the lower bar represents the weekly window. On Windows and Linux, the tray icon shows colored provider dots alongside stacked 5-hour and weekly remaining-capacity bars (for up to two selected providers). Hover for percentages and left-click on Windows (or open the tray menu) for all providers, reset times, and controls.
  
  ![Usage bars style](assets/status-bar-bars.png)

- **Compact icon:** shows the AgentBridge mark. Click it to see available provider usage and reset times.
  
  ![Compact icon style](assets/status-bar-compact.png)

Click the indicator for details, provider selection, dashboard access, and refresh. A missing value is shown as unavailable; it does not mean the limit is zero. The Windows and Linux tray uses compact graphics, with percentages in its menu. An always-visible desktop widget is not currently available.

Claude usage refreshes in the background every two minutes using your existing Claude Code login. The indicator refresh interval controls how often it reads the gateway, rather than how often the gateway contacts Claude. The dashboard and macOS menu show the usage update time; failed refreshes retain the last values and display an error, with longer retry intervals after rate limiting. If the login expires, sign in through Claude Code again. A custom Claude JSON path is read as a local snapshot and does not use the default account's live login.

The Linux tray requires a supported graphical X11 desktop with a system tray. Windows and Linux packages pass CI smoke tests, but interactive desktop and provider login behavior still needs real-device testing. If a helper fails to start, the gateway can continue running; check `~/.agentbridge/status-bar.log` on macOS or `~/.agentbridge/tray.log` on Windows and Linux. Running `agentbridge start` again will restart a missing helper without restarting the gateway.

## Source-based macOS helper

The packaged CLI starts the native macOS helper automatically. For a source checkout, `./menubar/build.sh` builds the helper and `agentbridge start` manages it with the gateway. `manage-service.sh` forwards personal service commands to the installed CLI. Existing multi-user server deployments can retain the legacy manager by setting `AGENTBRIDGE_LEGACY_SERVICE=1`; do not enable both startup methods for the same gateway. A source-installed launcher depends on the checkout path: macOS privacy protections can prevent login jobs from accessing a checkout under Desktop, Documents, or Downloads even when starting it manually works. Prefer a packaged installation or a checkout in an accessible location, and check `~/.agentbridge/autostart.log` after login. The source service and the packaged CLI are separate launch methods; avoid running both gateways on the same port.
