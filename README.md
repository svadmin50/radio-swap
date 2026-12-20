# GTA 6 Radio Swap

Put your own songs on the in-game radio of the **PC port of GTA VI**.

> **Unofficial fan tool. Not affiliated with or endorsed by Rockstar Games or Take-Two.**
> It edits the game's `audio.rpf` in place. Use it at your own risk, only on a copy of the game you own, and keep the
> backup it makes. No game files and no songs are included in this repository.

It was built and tested on one build of the port (`audio.rpf` = 28,543,454,672 bytes, 918 radio song slots).
On another build the program re-scans the file once; if the layout is different it may not work.

## Download and use

1. Download **`GTA.6.Radio.Swap.exe`** from the **[Releases](../../releases/latest)** section on the right side of this page (you can rename it, e.g. to `GTA 6 Radio Swap.exe`).
   Windows may show "Windows protected your PC" because the program isn't signed: click **More info -> Run anyway**.
2. **Close the game.**
3. Open the program and choose one of two options:

| Option | What it does |
|---|---|
| **Replace All** | Every radio song in the game is replaced with songs from **one folder**. Your songs play on every station and repeat if you have fewer songs than slots. Easiest. |
| **Station-wise** | Each of the 20 radio stations gets its own songs from **its own folder**. A station with no folder keeps its original songs. You can add a note name per station. |

There is also a **Restore Original** button on the home screen.

### Replace All
1. Choose **Game folder** (the folder containing `audio.rpf`, or its parent), **Songs folder** (MP3, M4A, WAV, FLAC, OGG...)
   and **Backup folder**.
2. Click **Replace Songs** and confirm. The first run copies the original `audio.rpf` into the backup folder
   (about 27 GB free space needed, once). Then it fills the slots, about 15-20 minutes, with a progress bar.
3. Start the game, get in a car, change the station.

### Station-wise
1. Choose **Game folder** and **Backup folder**.
2. For each station pick a songs folder (**Make a folder for each station** creates them for you). Leave a station
   empty to keep its original songs.
3. Click **Fill stations with their songs**. A summary lists each station before anything is written.
   A `Station Guide.txt` (in-game name -> your note name -> songs) is saved next to the program.

### Song counts
* **Fewer songs than slots**: every slot is still filled, songs repeat (the summary shows how often).
* **More songs than slots**: a list opens so you choose which songs to use (up to the slot count).
* Each song is volume-levelled once (cached for next time). A song longer than its slot is cut with a 3 s fade-out;
  a shorter one is followed by silence. DJ talk, ads and jingles are not changed.

### Undo
Click **Restore Original** (game closed). It copies the backup back over `audio.rpf` (a few minutes).
**Never delete the backup folder** - it is the only copy of the original audio.

## Console version (needs Python)
`Replace Songs.bat` / `Restore Original.bat` do the Replace All flow in a console, using the `Songs` and `backup`
folders next to them.

## Build from source
Requirements: Windows, Python 3.12, FFmpeg (`winget install Gyan.FFmpeg`).

```
pip install pyinstaller soundcard numpy
build_exe.bat
```
The result is `dist\GTA 6 Radio Swap.exe` (FFmpeg and the icon are packed inside). Prebuilt exe files are published in Releases, not in the repository itself.
Run without building: `python engine\gui.py`.

## Troubleshooting
* **"audio.rpf is in use"** - close the game completely.
* **Not enough space** - the backup needs about 27 GB free on the backup drive.
* **Backup and audio.rpf sizes differ** - the game was updated. Restore the old backup first or choose a new backup folder.
* **A station plays a song from its neighbour** - the table's edges are estimates; open an issue with the station and the
  song position.
