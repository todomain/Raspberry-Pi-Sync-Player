#!/usr/bin/env bash
# Makes one sync-test video per screen: screen1.mp4, screen2.mp4, ...
#
# Each video shows a running timecode, a frame counter and its screen number.
# At 1/6 and 5/6 of the length (5 s and 25 s for a 30 s video) the screen
# flashes gray and a beep plays. If all screens are in sync, the numbers match,
# the flashes come together and the beeps sound as one.
#
# Usage:   ./make.sh [screens] [width] [height] [fps] [seconds]
# Default: 5 screens, 1080x1920 (portrait), 25 fps, 30 seconds
# Example: ./make.sh 5 1920 1080 30 30      (landscape, 30 fps)
#
# Needs ffmpeg with libx264 and drawtext. The videos are made only from
# ffmpeg's own patterns and text, so they can be shared freely.
set -euo pipefail

N=${1:-5}
W=${2:-1080}
H=${3:-1920}
FPS=${4:-25}
SEC=${5:-30}

command -v ffmpeg >/dev/null || { echo "ffmpeg is not installed"; exit 1; }
cd "$(dirname "$0")"

# A monospace font. Cascadia Mono and DejaVu Sans Mono are free fonts.
# Set FONT=/path/to/font.ttf to use another one.
FONT=${FONT:-}
if [ -z "$FONT" ]; then
  for f in "/c/Windows/Fonts/CascadiaMono.ttf" \
           "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf" \
           "/usr/share/fonts/cascadia-code/CascadiaMono.ttf" \
           "/System/Library/Fonts/Menlo.ttc"; do
    if [ -f "$f" ]; then FONT="$f"; break; fi
  done
fi
[ -n "$FONT" ] || { echo "No font found. Set FONT=/path/to/font.ttf"; exit 1; }

# Copy the font next to the videos so its path never contains a drive letter
# (a colon would break the ffmpeg filter syntax).
TMPFONT="_font_$$.ttf"
trap 'rm -f "$TMPFONT"' EXIT
cp "$FONT" "$TMPFONT"

# Text sizes follow the shorter side of the video, so other resolutions look right.
S=$(( W < H ? W : H ))
BIG=$(( S * 125 / 1000 ))     # timecode
MID=$(( S * 78 / 1000 ))      # screen number
SMALL=$(( S * 60 / 1000 ))    # frame line
TINY=$(( S * 42 / 1000 ))     # hint at the bottom

B1=$(( SEC / 6 ))             # first beep and flash
B2=$(( SEC * 5 / 6 ))         # second beep and flash
PAD=$(printf '%02d' "$B1")
PAD2=$(printf '%02d' "$B2")

echo "making $N test videos: ${W}x${H}, ${FPS} fps, ${SEC} s (font: $(basename "$FONT"))"

for n in $(seq 1 "$N"); do
  ffmpeg -y -v error \
    -f lavfi -i "color=c=0x101418:s=${W}x${H}:r=${FPS}:d=${SEC}" \
    -f lavfi -i "sine=frequency=880:sample_rate=48000:duration=0.25" \
    -f lavfi -i "sine=frequency=880:sample_rate=48000:duration=0.25" \
    -filter_complex "
      [0:v]drawbox=x=0:y=0:w=iw:h=ih:color=0x9A9AA0:t=fill:enable='between(t,${B1},${B1}.4)+between(t,${B2},${B2}.4)',
          drawtext=fontfile=${TMPFONT}:text='SCREEN ${n}':fontsize=${MID}:fontcolor=white:x=(w-text_w)/2:y=(h/2-${BIG}-${MID}):shadowcolor=black@0.5:shadowx=3:shadowy=4,
          drawtext=fontfile=${TMPFONT}:text='%{pts\\:hms}':fontsize=${BIG}:fontcolor=white:x=(w-text_w)/2:y=(h/2-${BIG}):shadowcolor=black@0.5:shadowx=4:shadowy=6,
          drawtext=fontfile=${TMPFONT}:text='frame %{n}   SYNC TEST':fontsize=${SMALL}:fontcolor=0xB8BEC6:x=(w-text_w)/2:y=(h/2+${SMALL}):shadowcolor=black@0.5:shadowx=2:shadowy=3,
          drawtext=fontfile=${TMPFONT}:text='beep at ${PAD}s and ${PAD2}s':fontsize=${TINY}:fontcolor=0x8A9099:x=(w-text_w)/2:y=(h-${TINY}-30)[v];
      [1:a]afade=t=in:st=0:d=0.005,afade=t=out:st=0.2:d=0.05,adelay=${B1}000:all=1[a1];
      [2:a]afade=t=in:st=0:d=0.005,afade=t=out:st=0.2:d=0.05,adelay=${B2}000:all=1[a2];
      [a1][a2]amix=inputs=2:duration=longest:normalize=0,apad=whole_dur=${SEC},
           aformat=sample_fmts=fltp:channel_layouts=stereo[a]" \
    -map "[v]" -map "[a]" \
    -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p -g $(( FPS * 2 )) \
    -c:a aac -b:a 96k -movflags +faststart -t "${SEC}" \
    "screen${n}.mp4"
  echo "  screen${n}.mp4 done"
done

echo "done"
