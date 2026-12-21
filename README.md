# syncplayer

![Five screens playing one show, in sync](demo.gif)

Plays one show on many screens at the same time. Each screen has its own
Raspberry Pi. One Pi is the **host**. It starts the show and keeps all the
other Pis in sync.

Built and tested with 5 Raspberry Pi 5 and 5 portrait screens.

**New here?** The easiest way to install is to let an AI agent do it for you.
See way 1 under "Install".

**Made with AI.** An AI agent wrote most of this tool. See "Made with AI" at
the end before you use it.

## How the sync works (plain words)

```
             Wi-Fi router (no internet needed)
             /      |      |      \
       screen 1  screen 2  screen 3  ...  screen 5
       (host)    follows   follows        follows
```

Every screen has its own Pi, and every Pi plays its own video. The Pis are
not connected to each other with cables. They only talk over Wi-Fi.

- **One Pi is the host.** It is the Pi for screen 1. All the other Pis
  follow it.
- **They agree on a start moment.** A message over Wi-Fi can arrive fast or
  slow. So the host does not say "start now". It says: "We all start at
  10:00:00 and 25 hundredths of a second." Then every Pi starts by itself at
  exactly that moment.
- **The host tells the others where the show is.** Once every second it
  says: "I am at 3 minutes 12 seconds and 4 tenths." A Pi that is a little
  ahead plays a little slower. A Pi that is a little behind plays a little
  faster. This is too small to see.
- **A Pi that is far off jumps back.** If it is more than 3 seconds apart,
  it jumps to the right place at once.
- **A Pi that restarts joins the show again by itself.** If a screen loses
  power, it comes back, asks where the show is, and continues with the
  others.

This is why all videos must have the **same length** and the **same frame
rate**: the screens always show the same moment of the show.

## What you need

- One Raspberry Pi (4 or 5) for each screen, with a power supply for each
- One SD card for each Pi (16 GB or more)
- One Wi-Fi router. All Pis join this router. It needs internet only for the
  install.
- One video for each screen, with the same length and the same frame rate
- A computer to copy the files from. A screen and a keyboard for the Pis are
  not needed.

## Try it first (test videos)

A test video is included for each of 5 screens. It shows a clock, so you can
see with your own eyes if the screens are in sync.

1. Copy this `syncplayer` folder to every Pi.
2. Put the video of each screen in that folder: `screen1.mp4` on the Pi for
   screen 1, `screen2.mp4` on the Pi for screen 2, and so on. For the test,
   the videos are in the `test-video` folder.
3. Install on every Pi (see "Install" below).
4. Look at the screens. Each one shows its screen number and a clock. All
   clocks must show the same time. At 5 seconds and at 25 seconds, all
   screens flash gray and beep together.

## Install

Each Pi is installed on its own, with one command. There are three ways. All
three do the same. Way 1 is the one we recommend.

1. **Let an AI agent do it (recommended).** This is the easiest way for most
   people. You make the SD cards and look at the screens. The agent does the
   rest.
2. **From your computer** over the network (SSH). You run the commands
   yourself. No screen is needed for the Pis.
3. **With a screen and a keyboard** connected to the Pi.

### Step 1 for all three ways: make the SD cards

Use [Raspberry Pi Imager](https://www.raspberrypi.com/software/). Choose
Raspberry Pi OS (the version with desktop is the easiest). In the settings
of the imager, set:

- the Wi-Fi name and the password of your router,
- a user name and a password. Use the same on all Pis.

For way 1 and way 2, also turn on **SSH** (in the services settings of the
imager, with a password). And give each Pi its own name: `screen1`,
`screen2`, and so on.

### Way 1: let an AI agent do it (recommended)

An AI agent is a program on your computer that reads instructions and runs
commands for you. Claude Code, Cursor and ZCode are examples. The agent does
the steps of way 2 for you, so you do not need to read them.

1. Make the SD cards as in step 1, with SSH on and a name for each Pi. Put
   the cards in the Pis and start them.
2. Open the agent in this folder, or give it the link to this repository.
   Then write, for example:

   > Read README.md in this repository. Install syncplayer on my 5 Raspberry
   > Pis. They are named screen1 to screen5. Start with the test videos.

3. The agent asks you for the user name and the password of the Pis. Type
   them only when it asks. Do not put the password in a file.
4. **Look at the screens yourself.** Each one must show its screen number,
   and all clocks must show the same time. An agent can make mistakes, like a
   person can. If a screen stays black, see "If something is wrong".

**Notes for an AI agent that does the install**

- One Pi is one screen. The Pi named `screenN` gets the file `screenN.mp4`
  (lower case, for example `screen3.mp4`). `screen1` is the host. All other
  Pis follow it.
- The folder on the Pi must hold exactly one `screenN.mp4`, next to
  `install.sh`. If there is none, or more than one, the installer stops.
- The install command is `sudo bash install.sh`, run from inside that
  folder. It needs root. Without a terminal, use `sudo -S` and send the
  password on the input.
- The installer needs internet one time. It installs mpv and Python 3, and
  it sets up the service `syncplayer`. The service starts at every power-on.
- After the install, `systemctl is-active syncplayer` must print `active`.
  The log is in `journalctl -u syncplayer -n 20`.
- Never write the password of a Pi into a file.

### Way 2: from your computer (SSH)

SSH is a tool to run commands on another computer. Windows, macOS and Linux
all have it. The Pis and your computer must be on the same network. The Pis
need internet for the install.

The examples use the user name `pi` and the Pi name `screen2`. Change them to
yours. Open a terminal on your computer. Go to the folder that has the
`syncplayer` folder inside it (for example your Downloads folder).

1. Put the cards in the Pis and start them. Wait two minutes.
2. **Copy the folder** to the Pi. Do this only once for each Pi. The first
   time, the computer asks `Are you sure you want to continue connecting?`.
   Answer `yes`:

   ```bash
   scp -r syncplayer pi@screen2.local:~
   ```

3. **Put the video in the folder.** For the test, copy the test video:

   ```bash
   ssh pi@screen2.local "cp ~/syncplayer/test-video/screen2.mp4 ~/syncplayer/"
   ```

   For your own show, copy your video instead:

   ```bash
   scp my-video.mp4 pi@screen2.local:~/syncplayer/screen2.mp4
   ```

4. **Install.** The Pi asks for its password:

   ```bash
   ssh -t pi@screen2.local "cd ~/syncplayer && sudo bash install.sh"
   ```

5. **Check.** This must print `active`:

   ```bash
   ssh pi@screen2.local "systemctl is-active syncplayer"
   ```

Do steps 2 to 5 for every Pi, each with its own name and its own video.

### Way 3: with a screen and a keyboard

1. Put the card in the Pi and start it. Copy the `syncplayer` folder to the
   Pi. A USB stick works. So does a network share.
2. **Add the video.** Put the video of this screen in the folder, named by
   screen number: `screen1.mp4` on the Pi for screen 1, `screen2.mp4` on the
   Pi for screen 2, and so on. Use lower-case names. Keep only this one
   video in the folder.
3. **Run one command.** Open a terminal in the folder and run:

   ```bash
   sudo bash install.sh
   ```

   The Pi with `screen1.mp4` becomes the host. All other Pis become slaves.
   You do not need to answer any questions.
   The install needs internet one time, to install the video player (mpv).

### Last step

When every Pi is installed, power them all off and on. From now on, the show
starts by itself every time you power on the Pis.

To change a video: replace the file, then run `sudo bash install.sh` again on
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
| `Could not resolve hostname` | The name of the Pi is wrong, or the Pi is not on the network yet. Wait two minutes and try again. |
| `Connection refused` | SSH is off on this Pi. Make the SD card again with SSH on. |

## For technicians

**How it works, with numbers.** The host tells every Pi the moment to start.
The host then sends its playback position once a second. A Pi that is more
than 30 ms off changes its speed a little (up to 5%). A Pi that is more than
3 s off jumps back. A Pi that restarts joins the running show by itself.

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
ffmpeg: `bash test-video/make.sh screens width height fps seconds`. The
default is `5 1080 1920 25 30`.

**Security.** The connection has no password. Use your own router. Anyone on
that network can control the show. SSH on the Pis uses a password, so use a
long one.

**Known limits.** Frame-exact sync between different screens is not possible
with HDMI. Expect a difference of one or two frames.

## Made with AI

This tool was made with AI. An AI agent wrote most of the code, the installer,
this README and the test videos. A person set the goals, reviewed the work
and decided what goes in.

The tests in the `tests` folder pass. They need no Pi. The latest changes were
tested in the simulator only. So try the test videos on your own equipment
before you use the tool for your show.

## License

MIT, see `LICENSE`. The test videos are made by `test-video/make.sh` with
ffmpeg and can be used freely.
