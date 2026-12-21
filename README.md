# Chimeleon

Change the ring sound on a **UniFi G4 Doorbell Pro** from a web page. Upload a sound, trim it, preview it,
send it to the doorbell, change its idle screen picture or GIF, and let schedules swap them for you (Halloween, Christmas, quieter at night).
It keeps the sound and picture applied if the doorbell forgets it after a reboot.

> Unofficial. Not affiliated with or endorsed by Ubiquiti. It works over SSH, which Ubiquiti does not
> support, and their SSH notice says changes made this way can void a warranty. The tool saves the
> doorbell's sound and screen settings before it first changes anything, and "Restore original sound" and
> "Restore original image" undo it. Tested so far on G4 Doorbell Pro firmware 5.6.27 only, and image
> support is newer than sound support, so treat it as the less proven half.

## What it does
- **Sound library:** upload MP3, WAV, M4A or OGG. Converted to mono 44.1 kHz WAV, kept under the doorbell's 1 MB limit.
- **Trim and tune:** waveform with a highlighted selection, start, length, fade out and boost/cut. The original file is kept so you can re-edit.
- **Screen images:** upload a GIF, picture or short video. It is cropped (or padded) to 240x240, trimmed and shrunk under 1 MB, and shown as the doorbell's idle (WELCOME) screen. You can pick another screen name in the Images section, but only WELCOME is confirmed to work. Previews animate in the page.
- **Presets and schedule:** a preset is a sound, an idle image and an optional volume (any can be left blank to leave it alone). Switch preset by date range (ranges can cross New Year) and turn the volume down at night.
- **Stays applied:** re-checks every N minutes and re-sends the sound if Protect has put the default back.
- **Safety:** settings backup before the first change (download or restore any time), firmware check, one-click diagnostics for bug reports, optional web password and API token, SSH key login.
- **Home Assistant:** MQTT discovery (sound picker, idle image picker, scheduling switch, status sensor, Check now button), a webhook for failures, and a small REST API.

## 1. Enable SSH on the doorbell
1. UniFi OS: Settings > Control Plane > Console > tick SSH, set a password, restart the console.
2. SSH to the console (`ssh root@<console-ip>`) and add `"enableSsh": true` to `/etc/unifi-protect/config.json`.
   If the file is empty or missing you can create it with
   `echo '{ "enableSsh": true }' > /etc/unifi-protect/config.json`. Do not use that command if the file
   already has settings in it, because it overwrites them. Then run `systemctl restart unifi-protect`.
3. The doorbell's SSH user is `ubnt`. Its password is the Recovery Code: Protect > the doorbell > Settings > Manual Recovery.
4. Give the doorbell a fixed IP (DHCP reservation).

## 2. Run it
### Docker / Docker Compose
```
docker compose up -d --build
```
Open `http://<host>:8099`, open Settings, enter the doorbell IP, `ubnt` and the recovery code, then press **Test connection**.
Set your timezone (Presets and schedule) so dates and quiet hours line up.

### Unraid
Copy this folder to `/mnt/user/appdata/doorbell-sounds-src`, then in the terminal:
```
cd /mnt/user/appdata/doorbell-sounds-src
docker build --no-cache -t doorbell-sounds ./doorbell_sounds
docker rm -f doorbell-sounds
docker run -d --name doorbell-sounds --restart unless-stopped -p 8099:8099 \
  -e TZ=Europe/London -v /mnt/user/appdata/doorbell-sounds:/data doorbell-sounds
```
Change `TZ` to yours. Your sounds and settings live in the appdata folder, so rebuilding keeps them.
`templates/chimeleon.xml` is included if you would like it to appear on the Docker tab with a WebUI link
(copy it to `/boot/config/plugins/dockerMan/templates-user/`).

### Home Assistant add-on
Copy the `doorbell_sounds` folder into your Home Assistant `addons` share, then Settings > Add-ons > Add-on store >
Check for updates. It appears under Local add-ons. Enable "Show in sidebar".

## Using it
1. **Add a sound**, optionally open **Trim and tune**, then press **Use this sound**.
2. For the screen, add an image under **Idle screen images** and press **Use this image**. The doorbell display restarts within a few seconds.
3. Press the doorbell button **twice**: the first press makes the doorbell pick up the change.
4. For seasons: save presets, add date ranges, tick "Change the doorbell automatically". Changes are applied at the next check.

## Home Assistant
- **MQTT:** enter your broker in Settings. A "Doorbell sounds" device appears with a ring sound selector, an idle image selector, a Scheduling switch, a Status sensor and a Check now button.
- **Webhook:** paste a Home Assistant webhook URL in Settings to get a message when the doorbell cannot be reached, when it recovers, and when a schedule switches sound.
  Payload: `{"event": "failed|recovered|switched|reapplied", "message": "...", "doorbell": "...", "time": "..."}`.
- **REST API** (`Authorization: Bearer <token>`; create the token in Settings > Security):

      GET  /api/status
      POST /api/apply/<sound-id>
      POST /api/image/<image-id>
      POST /api/preset/<preset-name>
      POST /api/automation/on | off
      POST /api/check

## Security
- With no password set, anyone on your network can use the page. Set a web password (Settings > Security, or `UI_PASSWORD`), and keep it off the internet.
- If a web password is set, the API needs a token (`API_TOKEN` or created in Settings). Tokens are stored hashed.
- The SSH password or key and the MQTT password are stored in `config.json` in the data folder (file mode 600).
- The page has no HTTPS. Put it behind a reverse proxy if you need that.

## Troubleshooting
- **Silent doorbell after sending a sound:** the checksum file next to the sound must have no trailing newline (this tool writes it correctly). Use Collect diagnostics and Restore original sound if needed.
- **Screen picture does nothing:** use Collect diagnostics and send the text. "Restore original image" puts Protect's own animation entry back.
- **Sound reverts after a reboot:** Protect reapplies its own setting when the doorbell reconnects. The re-check puts yours back within the check interval.
- **Cannot connect:** confirm SSH is enabled (step 1), the IP is right, and the recovery code is the password. Test connection explains what failed.
- **Untested firmware warning:** it probably still works. A backup exists. Send the diagnostics text if something is off.

## Tests
```
cd doorbell_sounds
python3 -m unittest discover -s tests -t .
```
The tests use a simulated doorbell, so they need no hardware.

## Not supported
- **Fob, card and fingerprint sounds (G4 Doorbell Pro Access):** tried on firmware 5.6.27. A custom entry for `NFC_ACCESS_GRANTED` was accepted but never played and was later removed, so these sounds appear to be controlled by UniFi Access. Use the Access app for them.

## Licence
Chimeleon is free software under the [GNU General Public License v3.0](LICENSE). You can use, change and share it, and anything you distribute based on it must stay under the same licence.

## Project
Made by [joey-90](https://github.com/joey-90). Source, issues and releases: https://github.com/joey-90/chimeleon.
Bug reports are easiest with the text from **Collect diagnostics** in the app.

## Support
Chimeleon is free and made in spare time. If it saved you some effort, you can buy me a coffee. It is never expected.

[![Buy me a coffee](https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20coffee&emoji=&slot=joey90&button_colour=FFDD00&font_colour=000000&font_family=Cookie&outline_colour=000000&coffee_colour=ffffff)](https://buymeacoffee.com/joey90)

Bug reports and ideas are welcome as [GitHub issues](https://github.com/joey-90/chimeleon/issues).

## Credits
The method comes from community write-ups, in particular ChrisHansenTech ("Using SCP and SSH to Update UniFi Doorbell G4 Animations and Tones"),
Scott Helme ("Holiday fun with my UniFi G4 Doorbell Pro") and TheQuib's G4 custom chime script.
