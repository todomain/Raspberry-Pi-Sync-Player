# syncplayer

Plays one show on many screens at the same time. Each screen has its own
Raspberry Pi. One Pi is the **host**. It starts the show and keeps all the
other Pis in sync.

Built and tested with 5 Raspberry Pi 5 and 5 portrait screens.

## What you need

- One Raspberry Pi (4 or 5) for each screen, with a power supply for each
- One SD card for each Pi (16 GB or more)
- One Wi-Fi router. It does not need internet. All Pis join this router.
- One video for each screen. All videos must have the **same length** and the
  **same frame rate**.
- A keyboard, a mouse and a monitor for the install

## Try it first (test videos)

A test video is included for each of 5 screens. It shows a clock, so you can
see with your own eyes if the screens are in sync.

1. Copy this `syncplayer` folder to every Pi.
2. On the Pi for screen 1, open the `test-video` folder and move `screen1.mp4`
   one level up, into the `syncplayer` folder. Do the same with `screen2.mp4`
   on the Pi for screen 2, and so on.
3. Install on every Pi (step 4 of "Install" below).
4. Look at the screens. Each one shows its screen number and a clock. All
   clocks must show the same time. At 5 seconds and at 25 seconds, all screens
   flash gray and beep together.

## Install

1. **Make the SD cards.** Use [Raspberry Pi Imager](https://www.raspberrypi.com/software/).
   Choose Raspberry Pi OS (the version with desktop is the easiest). In the
   imager, set the Wi-Fi name and password of your router, and a username and
   password. Use the same on all Pis.
2. **Copy the folder.** Copy the `syncplayer` folder to every Pi. A USB stick
   works. So does a network share.
3. **Add the videos.** Put the videos in the folder, named by screen number:
   `screen1.mp4` on the Pi for screen 1, `screen2.mp4` on the Pi for screen 2,
   and so on. Use lower-case names.
4. **Run one command.** On every Pi, open a terminal in the folder and run:

   ```bash
   sudo ./install.sh
   ```

   The Pi with `screen1.mp4` becomes the host. All other Pis become slaves.
   You do not need to answer any questions.
   The install needs internet one time, to install the video player (mpv).

5. **Power everything off and on.** Done. From now on, the show starts by
   itself every time you power on the Pis.

To change a video: replace the file, then run `sudo ./install.sh` again on
that Pi.

## Every day

- **Start the show:** turn on the power of all Pis. The host waits until the
  other Pis are ready. Then all screens start together.
- **Stop the show:** turn off the power.

## If something is wrong

| Problem | What to do |
|---|---|
| A screen shows the wrong video | The videos are swapped. Copy each `screenN.mp4` to the Pi for screen N, then install again. |
| A screen stays black | Check the cable. Then look at the log on that Pi: `sudo journalctl -u syncplayer -f` |
| The screens are not in sync | All videos must have the same length and frame rate. Ask whoever made the videos. |
| The show does not start | All Pis must be on the same Wi-Fi, and the Pi for screen 1 (the host) must be on. |
| `No screen video found` | The video must be in the `syncplayer` folder and named like `screen2.mp4` (lower case). |
| `More than one screen video` | Keep only the video of this screen in the folder. |

## For technicians

**How it works.** The host tells every Pi the moment to start. The host then
sends its playback position once a second. A Pi that is more than 30 ms off
changes its speed a little (up to 5%). A Pi that is more than 3 s off jumps
back. A Pi that restarts joins the running show by itself.

**Live sync view** (on the host):

```bash
python3 /opt/syncplayer/syncplayer.py --mon
```

**Remote control** from any computer on the same network:

```bash
python3 syncplayer.py --send "status" --to <ip of the host>
python3 syncplayer.py --send "pause"  --to <ip of the host>
```

Commands: `play [FILE]`, `pause`, `resume`, `stop`, `seek SEC`, `loop on|off`,
`status`, `ls`.

**Configuration.** `/etc/syncplayer.conf` is a JSON file. Keys:

| key | meaning |
|---|---|
| `role` | `host` or `slave` (set by the installer) |
| `channel` | name of this screen, for example `screen3` (set by the installer) |
| `media_dir` | folder with the video (set by the installer) |
| `port` | UDP port, default `5005` |
| `host_ip` | slave only: the address of the host. Set it if your router blocks broadcast packets. |
| `slaves` | host only: how many slaves to wait for. Default `0` means: wait for every slave that checks in. |
| `mpv_extra` | extra arguments for mpv, for example `["--video-rotate=90"]` |
| `mute` | `true` to silence this screen |
| `step_clock` | `true` lets a slave set the system clock of its Pi to the clock of the host. Off by default. It needs a sudoers rule for `/bin/date -s`. |

**Uninstall:**

```bash
sudo systemctl disable --now syncplayer
sudo rm -rf /opt/syncplayer /etc/syncplayer.conf /etc/systemd/system/syncplayer.service
rm -f ~/.syncplayer_last.json
```

**Try it without any Pi (simulator).** `--sim` replaces the video player with a
clock, so the whole system runs on one computer. Run each line in its own
terminal window:

```bash
python syncplayer.py --role host --sim --channel screen1
python syncplayer.py --role slave --sim --channel screen2 --port 5006 --host-ip 127.0.0.1
python syncplayer.py --role slave --sim --channel screen3 --port 5007 --host-ip 127.0.0.1 --sim-drift 1.02
python syncplayer.py --role slave --sim --channel screen4 --port 5008 --host-ip 127.0.0.1 --sim-offset-ms 150
python syncplayer.py --role slave --sim --channel screen5 --port 5009 --host-ip 127.0.0.1
python syncplayer.py --send "play show.mp4" --to 127.0.0.1
python syncplayer.py --send "status" --to 127.0.0.1
```

`--sim-drift` makes a clock run too fast. `--sim-offset-ms` gives a screen a
wrong clock time. The show stays in sync anyway.

**Tests** (they use the simulator, so they need no Pi):

```bash
python -m pip install pytest
python -m pytest
```

**Test videos for other setups.** `test-video/make.sh` makes test videos with
ffmpeg: `./make.sh screens width height fps seconds`. The default is
`5 1080 1920 25 30`.

**Security.** The connection has no password. Use your own router. Anyone on
that network can control the show.

**Known limits.** Frame-exact sync between different screens is not possible
with HDMI. Expect a difference of one or two frames.

## License

MIT, see `LICENSE`. The test videos are made by `test-video/make.sh` with
ffmpeg and can be used freely.
