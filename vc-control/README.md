# VC Control

One web page to manage meeting-room video devices. You add a device with its IP address and admin
login. The app then shows whether it is online, and lets you mute, change volume, reboot and open the
device's own page.

It runs on your own computer when you need it. macOS is the main target. Windows and Linux work too.
It needs no server, no Docker and no paid software.

> **Not tested on real devices.** Everything was built from HP's published API documents and tested
> with simulated devices. See [What still needs a real test](#what-still-needs-a-real-test).

## Start it on a Mac

Works on Apple silicon and Intel. The Mac must be on a network that can reach the devices.

1. **Install Python** (free). Download the macOS installer from
   [python.org](https://www.python.org/downloads/macos/) and run it. One installer covers both kinds of
   Mac. It asks for the name and password of a Mac administrator. The Python that comes with Apple's
   developer tools is too old, so the app does not use it.
2. **Get the app.** On the GitHub page, choose **Code > Download ZIP** and open the ZIP. Move the
   `vc-control` folder to your home folder. In Downloads, Desktop or Documents, macOS asks for one more
   permission.
3. **Double-click `start-mac.command`.** The first time, macOS blocks it, because it is not signed with a
   paid Apple developer account. Click **Done**, not Move to Trash. Then open **System Settings >
   Privacy & Security**, scroll down to **Security** and click **Open Anyway**. macOS asks for your
   password. The button stays for about an hour after you tried to open the file
   ([Apple's steps](https://support.apple.com/guide/mac-help/open-an-app-by-overriding-security-settings-mh40617/mac)).
   You do this once for each copy you download. Do it only for a copy that you got from this repository.
4. **Choose the admin password** in the Terminal window. The letters stay hidden while you type. The first
   start also downloads some free packages, so it needs the internet.
5. Your browser opens `http://127.0.0.1:8443`. Sign in as `admin`.

**To start it again,** double-click `start-mac.command`. If it is already running, this only opens the page.

**To stop it,** click **Stop VC Control** in the page, or close the Terminal window and confirm.

**To start it when you log in,** add `start-mac.command` under **System Settings > General > Login Items**.

### Local Network permission

macOS controls which programs may reach other devices on your network.

- Started by double-click, the app runs in Apple's Terminal. Apple says that programs run from Terminal are
  [allowed automatically](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy),
  so you should see no question.
- Started from another program, such as iTerm or an editor, macOS may ask whether that program may find
  devices on your local network. Click **Allow**. To change it later, open **System Settings > Privacy &
  Security > Local Network**.
- Do not start it with a `launchd` agent. Apple does not give agents this permission automatically, and
  devices then look offline.

If every device shows "Offline" with a note about local network access, check this setting first.

### After the Mac sleeps

The app pauses while the Mac sleeps. When it wakes, the app drops all old results, shows **Checking** and
asks every device again. A result that is too old is never shown as current.

## Start it on Windows

1. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/windows/). It can be
   installed for your user only, without admin rights.
2. Download and unpack the app as above.
3. Double-click `start-windows.cmd`. If SmartScreen appears, choose **More info > Run anyway**.
4. Choose the admin password. The browser opens. Stop it with the **Stop VC Control** button, or close the
   window.

To start it at sign-in, put a shortcut to `start-windows.cmd` in the folder that `shell:startup` opens.

## Start it on Linux

Install Python 3.11 or newer with its `venv` package, then run `./start.sh --open`. To run it all the time,
start `start.sh` from a systemd user service. Run it once in a terminal first, to choose the password.

## Your data

| System | Folder |
| --- | --- |
| macOS | `~/Library/Application Support/VCControl` |
| Windows | `%LOCALAPPDATA%\VCControl` |
| Linux | `~/.local/share/vccontrol` |

Devices, users and the audit log stay there between runs and updates. To update the app, replace the
`vc-control` folder. To back up, stop the app and copy the data folder. The backup holds `secret.key`, which
unlocks the saved device passwords, so keep it as safe as the passwords. Without that file they cannot be read.

Forgot the admin password? Run `./start.sh --reset-admin` in Terminal, or
`start-windows.cmd --reset-admin` on Windows.

## What each device type can do

| | Poly Studio X30, X32 and other VideoOS models | Logitech | Lenovo ThinkSmart | LG | TC8 / TC10 used alone |
| --- | --- | --- | --- | --- | --- |
| Status | Signed-in check | Answers or not | Not checked | Answers or not | Answers or not |
| Mute, reboot | Yes | No | No | No | No |
| Volume | Not in Zoom or Google Meet | No | No | No | No |
| Change admin password | Only where VideoOS 5.0 or newer offers it | No | No | No | No |
| Open its page signed in | Yes, admins only | No, link asks for login | No web page documented | No, link asks for login | No, link asks for login |

A TC8 or TC10 paired with a Studio X appears on that Studio X. Do not add it on its own.

**Why only Poly opens signed in.** HP documents a login that uses cookies. The app signs in itself, keeps the
password and cookies on your computer, and passes the page through. The Logitech API returns a token that its
web page does not take from us. LG's page has its own password form. Lenovo documents no local page.

### Zoom Rooms and Google Meet

- HP says the web page stays available in these modes. HP staff say the API is
  [supported only in Poly Video mode](https://h30434.www3.hp.com/t5/Meeting-Room-Solutions/G7500-in-Poly-Partner-Mode-Serial-APIs/td-p/8811836).
- HP's API file says volume is refused in these modes. The app hides it when the device refuses.
- Mute may not match what the meeting app shows. The app reads the state back from the device and shows a
  note, but it cannot see the meeting app's own button.
- An X30 may not report that it is in a meeting, so a reboot can end one. The app says so before it reboots.
- The app does not start, join or end meetings. The portals below do.
- **Zoom Device Management** can restart, upgrade and reset rooms. It comes with Zoom Rooms.
- **Google Admin console** can mute, hang up, connect and reboot. It needs a Google Meet hardware licence
  for each device. Only people in the room can unmute.
- **Google ended Meet support for the Studio X30 in July 2026.** The X32 is supported to August 2030
  ([list](https://knowledge.workspace.google.com/admin/meet-hardware/google-meet-hardware-certification-program-for-chromeos-and-aosp)).
- **Keep an X32 that runs Google Meet on VideoOS 4.x.** HP's 5.0 and 5.1 releases do not list Google Meet,
  and the upgrade cannot be undone. A TC8 does not work with an X32 on VideoOS 5.

### Admin passwords

The app can change a password it already knows, and only on devices that offer HP's documented call. HP
documents that call for VideoOS 5.0, which the X30 cannot run. For other devices, change it on the device's
page or in Poly Lens, then enter the new one under **Edit**. No tool can read back a forgotten password.

## Import from CSV

```csv
name,ip,type,username,password,port,room,app,groups
Board room,192.168.1.20,poly,admin,device-password,,Floor 2,zoom,Floor 2;Zoom rooms
```

Only `name` and `ip` are always needed. Types: `poly`, `logitech`, `lenovo`, `lg`, `poly-touch`, `generic`.
Delete the file afterwards, because it holds readable passwords.

## Security

- Only your own computer can open the app, unless you start it with `--lan`.
- Device passwords are encrypted with AES-256-GCM. The key is a separate file that only your user can read.
  Someone who can use your computer account can read both, so lock your screen and use FileVault or BitLocker.
- Each device's certificate is remembered. If it changes, the app sends nothing until an admin approves it.
- A refused password is not tried again automatically, so the app does not lock the device.
- A signed-in device page closes after 15 minutes without use, after one hour, or when you sign out. It has
  the full rights of the device's admin account.
- Viewers can look. Operators can also mute, set volume and reboot. Admins can do everything. Actions are
  written to an audit log that the app cannot change.

### Let other office computers open it

Run `./start.sh --lan` (or `start-windows.cmd --lan`). The app then uses HTTPS and prints its addresses.
Browsers warn about its self-made certificate. To avoid that, set both `VCC_CERT_FILE` and `VCC_CERT_KEY_FILE`
to your own. The firewall must allow ports 8443 to 8451. macOS or Windows may ask, and that can need an
administrator. The device pages use ports 8444 to 8451, and some browsers show the warning for each port.

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `VCC_DATA_DIR` | see above | Data folder |
| `VCC_LAN` | off | `1` is the same as `--lan` |
| `VCC_PORT` | `8443` | Port of the app |
| `VCC_PORTAL_PORTS` | `8444-8451` | One port for each open device page |
| `VCC_ALLOWED_NETWORKS` | private ranges | Where devices may be |
| `VCC_POLL_SECONDS` | `30` | Time between checks |
| `VCC_KEY_FILE` | in the data folder | Encryption key |

## What still needs a real test

**On a real Mac.** No Mac was available. Automatic checks run on GitHub's Intel Mac machines, starting the
app the same way a person does and opening the start file in Terminal, but these points need a person at a Mac:

- [ ] The Gatekeeper block and **Open Anyway** for a downloaded ZIP
- [ ] Reaching a device on the office network, with and without a Local Network question
- [ ] Sleep: close the lid for a few minutes, open it, and see **Checking** and then the right status
- [ ] Closing the Terminal window stops the app
- [ ] Safari, including a device page that opens signed in

**On a Studio X30 with TC8 and a Studio X32 with TC10,** in Zoom Rooms and in Google Meet:

- [ ] Adding the device works and shows **Online**
- [ ] Model, software version and TC8 or TC10 are shown (HP documents these calls only for VideoOS 5.0)
- [ ] **Open device portal** shows the settings without a login page, and a setting can be saved there
- [ ] Mute and unmute: does the room really go silent, and does Zoom or Meet show it?
- [ ] Volume is shown as not available
- [ ] Reboot outside a meeting: **Restarting**, then **Online**
- [ ] **In a call** is right during a meeting
- [ ] X32 on VideoOS 5: the password change works, and Poly Lens does not change it back
- [ ] The device does not run out of login sessions after a day

## Development

Needs Python 3.11 or newer. On a Mac, use the python.org Python, not Apple's `python3`, which is too old.

```sh
python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest ruff
.venv/bin/python -m pytest && .venv/bin/ruff check .
```

Try it without a real device. The simulator has X30 and X32 profiles for Zoom and Google Meet:

```sh
.venv/bin/python -m vccontrol.simulator
VCC_ALLOW_LOOPBACK=1 VCC_DATA_DIR=/tmp/vcc .venv/bin/python -m vccontrol --open
```

Then add `127.0.0.1` with port `9441`, user `admin` and password `simulated-admin`.

To add a vendor, write an adapter in `vccontrol/adapters/`. It reports what the device supports, and the app
shows only that.

Newer `cryptography` releases have no ready-made package for Intel Macs. There the setup installs 48.0.1, the
last release that has one. It is used only to encrypt saved passwords and to create the app's certificate.
