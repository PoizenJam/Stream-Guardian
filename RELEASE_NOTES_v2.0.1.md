## Stream Guardian 2.0.1

Dashboard fixes.

### Fixed
- **Session Stats no longer overlap.** In a window that wasn't very tall, the Session Stats box on the dashboard got squeezed until its rows overlapped. The cards on the right are now more compact, and the column scrolls when the window is too short instead of squashing.
- **The graph's bitrate axis is labelled correctly.** It could read "kkbps" with values like 1.2 (meaning 1,200 kbps). It now always shows kbps with real values.
- **The graph legend shows its entries.** The small empty box in the top-left corner of the graph now lists Bitrate and Average.

### Install
Download `StreamGuardian-2.0.1-Setup.exe` (installer) or `StreamGuardian-2.0.1-Windows.zip` (portable: extract and run `StreamGuardian.exe`). Before upgrading, quit the old version: right-click the tray icon, then Quit. Your settings are kept.
