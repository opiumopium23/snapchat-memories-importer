# Snapchat Memories Importer

Turns your Snapchat Memories export into ordinary photos and videos that are ready for Apple Photos:

- **Correct dates and locations.** Each file gets the date it was taken and its GPS location, so Photos sorts it into the right place in your library and on the map.
- **Overlays applied.** Text, stickers and drawings are merged onto photos and videos, the way they looked in Snapchat.
- **Straight from the zips.** Point it at the downloaded `mydata~….zip` files; there's no need to unzip them.
- **Runs entirely on your Mac.** Nothing is uploaded anywhere.

It has a simple window and a command-line version.

> **Mac only.** Merging overlays onto videos uses Apple's hardware video encoder. Tested on Apple Silicon.

## 1. Get your Snapchat export

Request your data from Snapchat (in the app's settings under **My Data**, or at accounts.snapchat.com), and make sure **Memories** are included with their photos and videos. When Snapchat emails you, download **all** the `mydata~….zip` files into one folder.

## 2. Set up (once)

You need [Miniforge](https://github.com/conda-forge/miniforge), a free installer that sets up Python and the tools this program uses (exiftool and ffmpeg).

1. Install Miniforge by following the instructions on its page.
2. Download this project: the green **Code** button → **Download ZIP**, then unzip it.
3. Open **Terminal**, go to the project folder, and create the environment:

   ```
   cd ~/Downloads/snapchat-memories-importer-main
   conda env create -f environment.yml
   ```

   (Adjust the `cd` line if the folder is somewhere else. You can type `cd ` and drag the folder into Terminal.)

## 3. Run it

Double-click **`Start.command`** in the project folder.

The first time, macOS blocks it with **"Start.command" Not Opened** ("Apple could not verify… is free of malware"), because it was downloaded from the internet and isn't signed. To allow it:

1. Click **Done** (not Move to Trash).
2. Open **System Settings → Privacy & Security**, scroll down to **Security**, and click **Open Anyway** next to the message about `Start.command`. This button appears for about an hour after the blocked attempt.
3. Confirm with your password or Touch ID, then double-click `Start.command` again and choose **Open** if asked.

After that, a double-click works. Alternatively, run this once in Terminal to remove the "downloaded" flag from the folder:

```
xattr -dr com.apple.quarantine ~/Downloads/snapchat-memories-importer-main
```

Or start it from Terminal:

```
conda activate snapchat-memories
python snapchat_memories_gui.py
```

### Using the window

1. **Export folder:** the folder with your `mydata~….zip` files.
2. **Output folder:** where the finished files go. It needs about as much free space as the zips.
3. Press **Check first** to see how many photos and videos were found and how much space is needed. This writes nothing.
4. Press **Start.** A full export of a few thousand memories can take 20–30 minutes. The Mac is kept awake while it runs.

The other options:
- **Only include:** a date range and/or just photos or just videos. These are Snapchat's dates, which are in UTC.
- **Merge overlays onto videos:** on by default. Turning it off is faster, but the videos are saved without their overlays.
- **Stop:** finishes the current file and stops. Press Start again with the same output folder and choose **Yes** to pick up where it left off.
- **Open reports:** shows what was merged, and anything that couldn't be matched or needs a look.

### Command line

```
python snapchat_memories.py <folder with the zips> --output <output folder>
```

| Option | What it does |
|---|---|
| `--check` | Report what a run would do, without writing anything (`--output` optional). |
| `--from YYYY-MM`, `--to YYYY-MM` | Only memories in this month range (UTC). |
| `--only photos` or `--only videos` | Only one kind. |
| `--resume` | Skip memories an earlier run into the same output folder already finished. |
| `--no-video-overlays` | Copy videos without merging their overlays. |

## 4. Import into Apple Photos

In Photos, choose **File → Import** and select the files in the output folder. The `reports` folder isn't needed. The dates and locations come from inside each file.

## How it works, and its limits

Snapchat's export doesn't say which file belongs to which memory. The program matches each file to a memory by its timestamp, which lines up with the memory's date to within a second or two.

- **Uncertain matches are skipped, never guessed.** For example, two snaps saved in the same second can't be told apart. Those files are listed in `reports/unmatched_report.txt`.
- **Some memories have no file at all.** Some are videos where Snapchat only included the overlay. These are listed in the reports too.
- **Overlays can hide sensitive things,** such as a scribble over a number. If an overlay can't be applied, the file is saved without it, and you get a clear warning and a list of those files.

## Privacy

- Everything runs locally. There is no network code.
- Your zips are only read, never changed.
- Besides the finished files, the program writes the following:
  - the reports, which contain dates and locations;
  - a hidden list of finished memories, used by Resume;
  - when merging a video, a temporary copy of the original video in the output folder, deleted right after;
  - the window's last-used folders, in `~/Library/Application Support/Snapchat Memories Importer/`.
- The finished files contain GPS locations. Keep that in mind before sharing them.

## License

MIT. See [LICENSE](LICENSE).
