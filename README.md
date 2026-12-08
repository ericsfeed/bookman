# Bookmark Manager, aka Bookman

*This is Bookman, short for **bookmark manager**: a personal bookmark manager for Safari on macOS.
It isn't related to the [Bookman typeface](https://en.wikipedia.org/wiki/Bookman_(typeface)) or other software named Bookman.*

Search, sort, tag and triage thousands of bookmarks in a fast page in Safari, with nothing leaving your Mac.

- **Private by design:** it runs only on your Mac (127.0.0.1) and makes no outgoing connections, unless you choose to fetch site icons (it asks first).
- **One small program:** a single Python file using only the standard library, with one SQLite database. There's nothing to install from the internet.
- **Works with Safari:** it reads Safari's own bookmarks file, keeping real dates and your Reading List, and stays in step with later imports. It also reads Chrome and Firefox bookmarks.
  This isn't automatic: you bring bookmarks in when you choose. Reading Safari's file directly needs a special macOS permission, Full Disk Access, which you grant yourself. Or skip that and import a copied or exported file instead (see [Quick start](#quick-start)).
- **Open source:** MIT licensed (see [License](#license)). Bookman is distributed only as source code you can read: one Python file, four static files and a short shell launcher. There's no compiled binary. The two Spotlight apps are built on your Mac by `bookman install`, from a few lines of AppleScript that call the code here.
- **Built for triage:** an Inbox of bookmarks you haven't sorted yet, bulk tagging, auto-tag rules, and an Archive for things you want out of sight.

## Requirements

- macOS 12.3 or later, with Safari (Bookman's page runs in it; other browsers work too).
- Apple's **Command Line Tools**, a free download from Apple of well under 1 GB. You *don't* need the full Xcode app.
  They provide `python3` and `git`. Many Macs already have them, for example if you've installed Homebrew. Step 1 below checks.

That's all. Bookman uses only what comes with macOS and Python: nothing else is downloaded or installed.

<details><summary>Technical details</summary>

- Python 3.9 or later at `/usr/bin/python3` (Apple's), standard library only. Its built-in SQLite must be 3.24 or
  later; every supported macOS has a newer one.
- `osacompile`, built into macOS, builds the two Spotlight apps.
</details>

## Install

All steps are in **Terminal** (in Applications › Utilities, or type "Terminal" in Spotlight). Nothing needs an
administrator password.

**1. Get the Command Line Tools,** if you don't have them:

```sh
xcode-select --install
```

If a window opens, click **Install** and wait for it to finish (a few minutes). If it says they're
*already installed*, go on.

**2. Download Bookman** into any folder you like. This puts it in a `bookman` folder in Documents:

```sh
cd ~/Documents
git clone https://github.com/ericsfeed/bookman.git
cd bookman
```

No git? On the [GitHub page](https://github.com/ericsfeed/bookman), click **Code › Download ZIP** and unzip it (the folder is called `bookman-main`; rename it if you like). Move
the folder where you want it, then type `cd ` (with a space) in Terminal and drag the folder onto the window, and
press Return.

**3. Install:**

```sh
./bookman install
```

To keep your data somewhere other than the standard place (`~/Library/Application Support/Bookman`), add
`--data` and a folder, for example `./bookman install --data ~/my-data`.

**4. If `install` says to add a folder to your PATH,** run the one line it prints, then open a new Terminal window.
(On a new Mac it will.) This makes the `bookman` command work. The Spotlight apps work either way.

**5. Open Bookman:** type `Bookman` in Spotlight. It opens in Safari. Then see [Quick start](#quick-start) to bring
your bookmarks in.

From now on you won't need Terminal for everyday use. Spotlight has two apps:
- **Bookman** opens Bookman in Safari (starting it if needed).
- **Bookman Ingest** reads your browsers' bookmarks and shows what changed (see [Ingest](#ingest-read-browsers-directly)).

If Bookman can't start, for example because your disk is full, the app shows a message saying why.

### Updating, moving or reinstalling

The Spotlight apps are tiny scripts that run the code in your Bookman folder, by its full path. They aren't
updated by themselves, so **run `./bookman install` again** (in the Bookman folder) whenever:
- **You update the code** (`git pull`, or a new ZIP), so the apps match it.
- **You move or rename the Bookman folder.** The apps still point at the old place and stop working.
- **A Spotlight app does nothing or seems out of date.**

Reinstalling is always safe: it rebuilds the two apps and the `bookman` link, and never touches your bookmarks.
You don't need to give `--data` again: the folder you chose before is remembered.

After reinstalling:
- **The new code takes over the next time Bookman starts.** If Bookman is running, close its tab: it stops itself
  within 10 minutes. Then open it from Spotlight again.
- **If you gave Bookman Ingest Full Disk Access,** turn it off and on again in **System Settings › Privacy &
  Security › Full Disk Access**. macOS ties the permission to that exact build of the app.

To remove Bookman: `bookman uninstall` removes the command and both apps. Your data is kept: to delete it, use
**Settings › Delete all data** in Bookman first.

### What `install` does

Three things:
- **Adds the `bookman` command** as a link at `~/.local/bin/bookman`. If that folder isn't on your `PATH` yet
  (it isn't on a new Mac), `install` prints the one line to add to your shell settings.
- **Builds two small apps in `~/Applications`**, your own Applications folder, so Spotlight finds them:
  - **Bookman** opens Bookman in Safari.
  - **Bookman Ingest** reads your browsers' bookmarks, shows what changed, and offers to open Bookman.

  `install` only ever replaces or removes apps it built itself: an unrelated app with the same name is left alone.
- **Saves your data folder,** if you give `--data`. It must be outside the code folder, and `install` refuses a
  folder that iCloud Drive, Dropbox or another sync service copies to its servers, since that would send your
  bookmarks off your Mac (and syncing an open database can corrupt it).

**If the code is in Documents or Desktop,** macOS asks once whether Bookman may use that folder, the first time
you open it from Spotlight. Click **Allow**. If iCloud syncs your Desktop and Documents, the code is synced too,
which is harmless: your data is never kept in the code folder.

Run `bookman help` to see every command. In Bookman, click **Help** for a guide covering how it works and everything about importing.

## Quick start

**Run it:** type `Bookman` in Spotlight, or `bookman` in Terminal. It opens in Safari.

**Get your bookmarks in.** Pick one of two ways:

- **Automatic (ingest):** Bookman reads Safari, Chrome and Firefox's own bookmark files.
  macOS only allows reading Safari's after you grant **Full Disk Access**: read [Ingest](#ingest-read-browsers-directly) and [Security](#security-and-privacy) first.
  ```sh
  bookman ingest            # preview what would change, for every browser found
  bookman ingest --yes      # apply it
  ```
  Or type **Bookman Ingest** in Spotlight.
- **Manual (no special permissions):**
  1. In Finder, press ⇧⌘G, go to `~/Library/Safari`, and **Option-drag** `Bookmarks.plist` into your data folder's `imports/` folder.
     That makes a copy and leaves Safari's file untouched.
  2. In Bookman, click **Import**, keep **From: Safari**, choose the copied file, check the preview, and click **Apply import**.

Once you have bookmarks, Bookman asks whether to fetch their site icons. See [Site icons](#site-icons) for what that involves.

## Everyday use

### Views (left sidebar)
| View | Shows |
|---|---|
| **Inbox** (default) | Bookmarks without a tag of yours yet. Safari and Chrome folder tags don't count. Tag or archive a bookmark and it leaves the Inbox. |
| **All bookmarks** | Everything except the Archive |
| **Untagged** | Bookmarks with no tags at all, not even a folder |
| **Not from Safari** | Bookmarks added in Bookman or imported from Chrome |
| **Not in Safari any more** | Bookmarks that were in Safari but are missing from your latest import |
| **Archive** | Bookmarks you've archived (see below) |

Below the views is every tag with its count. Folder tags are nested, for example `Safari › Favorites`.
- **Click a tag** to show only bookmarks with that tag. Click it again to clear.
- **⌘-click more tags** to narrow to bookmarks that have all of them.
- **Option-click a tag** to hide bookmarks with it.
- **Click ▾ or ▸** beside a folder, such as Chrome or Safari, to collapse or expand it. Bookman remembers which ones you closed.

### Find and sort
- **Search:** press `/` to jump to the search box. Every word you type must appear in the title, link, tags or notes. Press Esc to clear it.
- **Sort:** sort by date added, title, site, Safari order or last edited, with the Sort menu or by clicking a column header. The arrow button reverses the order.
- **Group:** show the list in sections by site or by tag.

### Tag
- **One bookmark:** hover over it, click **Edit**, and type tags separated by commas. Notes, the title and the link can be edited there too.
- **Several bookmarks:** tick them (the box in the header selects everything shown).
  1. The tag box gets the cursor. Type a tag, or pick one from the suggestion list, which opens as you type, click or press ↓. Picking a suggestion applies it at once.
  2. **Add tag** becomes the default: press **Return** to apply it.
  3. The box clears after the tag is applied, ready for the next one.
- **Tags panel:** rename a tag, or merge two by renaming one to the other's name. You can also remove a tag from every bookmark.
- **Rules panel:** tag bookmarks automatically by site, for example `github.com → dev`, subdomains included. Rules apply to new bookmarks and imports, and **Apply rules to all bookmarks** applies them to existing ones.

### Archive
**Archive** (on each row, or for a selection) hides bookmarks without deleting them.
- **Undo:** an Undo button appears right after archiving.
- **Hidden everywhere else:** archived bookmarks don't appear in any other view, search or count. Open **Archive** to see them, and **Restore** to bring them back.
- **Imports keep them hidden:** archived bookmarks stay archived when you re-import from Safari or Chrome.
- **Deleting is permanent** and only possible from the Archive. A deleted bookmark that's still in Safari or Chrome comes back as a visible bookmark on the next import, so archiving is usually the better choice.

### Add a bookmark
Click **Add**, paste a link, and optionally give a title, tags and notes. If the link is in your Archive, Bookman offers to restore it.

### Settings
Click **Settings** in the toolbar.
- **Site icons:** turn icon fetching on or off (see [Site icons](#site-icons)).
- **Your data:** shows where Bookman keeps your data and how much there is, and lets you delete parts of it:
  - **Delete backups:** the automatic copies saved before each import. They can still hold bookmarks you've since deleted.
  - **Clear log:** start and stop times and errors (never links or titles).
  - **Delete icons:** the stored site icons, which show which sites you've bookmarked. If icons are on, they're fetched again.
- **Backups:** lists the automatic backups, newest first, with how many bookmarks each holds. **Restore…**
  goes back to one. **This replaces all your current data**: bookmarks, tags, notes, rules and settings become the
  backup's, and anything added or changed since is lost. You confirm by typing `restore`, and your current data is
  saved as a new backup first, so restoring that one undoes it.
- **Delete all data:** deletes every bookmark, tag, note and rule, plus icons, backups, the log and your settings. You confirm by typing `delete`. It can't be undone, so export a full backup first if you might want it.
  It doesn't touch your browsers' bookmarks, files you exported (check Downloads), or files you put in the data folder yourself.

Deleted data is overwritten in the database file, not just hidden. On an SSD, macOS can't guarantee old copies are erased from the disk itself: turn on FileVault so they're encrypted.

### Stop
Close the tab. Bookman shuts itself down after 10 minutes without a visible Bookman tab.
Start it again from Spotlight or with `bookman`.

## Importing

Ingest and import are safe to repeat as often as you like. Each one saves a backup first and only ever adds or flags bookmarks: it never deletes any.

### Ingest: read browsers directly
```sh
bookman ingest                        # preview Safari, Chrome and Firefox
bookman ingest safari                 # or just one browser: safari, chrome, firefox
bookman ingest chrome firefox --yes   # apply
```
**Bookman Ingest** in Spotlight does the same as `bookman ingest --yes` for every browser, then shows the summary.

| Browser | File read | Notes |
|---|---|---|
| Safari | `~/Library/Safari/Bookmarks.plist` | Needs Full Disk Access (below). Includes the Reading List and dates. |
| Chrome | `~/Library/Application Support/Google/Chrome/*/Bookmarks` | Every profile. Dates and folders included. |
| Firefox | `~/Library/Application Support/Firefox/Profiles/*/places.sqlite` | Every profile. Read from a temporary copy, because Firefox locks the file while it runs. Firefox's own tags aren't imported. |

Bookman only reads these files and never changes them. A browser that isn't installed is skipped.

**Granting Full Disk Access.** macOS protects Safari's folder, and sometimes other browsers', so reading it needs Full Disk Access for the app that runs Bookman:
1. Open **System Settings › Privacy & Security › Full Disk Access**.
2. Turn on **Terminal** (or the terminal you use) to run `bookman ingest`, and/or **Bookman Ingest** (click **+** and choose it from `~/Applications`).
3. If you rebuild the apps with `bookman install`, turn Bookman Ingest off and on again there: macOS ties the permission to that exact build.

Without it, ingest tells you what was refused, and the manual copy in Quick start still works. See [Security](#security-and-privacy) for what this permission means.

### From Safari, with a copied file
**Use a copy of `Bookmarks.plist`** (see Quick start). It's the best source: it includes the Reading List and dates.

What an import does:
- **New bookmarks** are added.
- **Changed titles and folders in Safari** are updated, unless you edited that title in Bookman. Your own tags, notes and titles are never overwritten.
- **Bookmarks removed from Safari** are **flagged, not deleted.** Review them under *Not in Safari any more*.
- **Bookmarks added in Bookman or from Chrome or Firefox** are never flagged.
- **Archived bookmarks** stay archived.
- **Dates:** Safari's own "date added" when it has one, otherwise the date iCloud first stored the bookmark. Bookmarks synced to iCloud together share that date, which then means "added on or before". A date is only ever replaced by an earlier one.
- **A backup of the database is saved first,** and you see a preview before anything changes.
  If your disk is too full for the backup and the changes, Bookman says so before changing anything. If deleting older backups would make room, the Import panel offers to, keeping the newest; nothing is deleted unless you agree.

Safari's **File › Export** (.zip) also works, but it has no dates and leaves out the Reading List.
Reading List items are never flagged as missing because of that.

### From Chrome or Firefox, with an exported file
`bookman ingest chrome` (or `firefox`) is simpler. To use an exported file instead:
1. In Chrome, open `chrome://bookmarks` and click **⋮ › Export bookmarks**. (Firefox: **Bookmarks › Manage Bookmarks › Import and Backup › Export Bookmarks to HTML**.)
2. In Bookman, click **Import**, set **From: Chrome**, and choose the file. Exports from Firefox are imported through this option too, and tagged `Chrome/…`.

What it does:
- **Dates:** Chrome bookmarks keep their real dates.
- **Folders** become folder tags under `Chrome/…` or `Firefox/…`. They don't count as your own tags, so these bookmarks stay in the Inbox until you tag them.
- **Bookmarks you already have** get Chrome's date if it's earlier. Nothing else of yours changes.

Each import option checks the file it's given: Safari files are refused as Chrome imports, and Chrome files as Safari imports. Bookman's own exports are refused by both.

### From the command line
```sh
bookman import Bookmarks.plist           # preview
bookman import Bookmarks.plist --yes     # apply
bookman import chrome.html --chrome      # preview a Chrome export (add --yes to apply)
```

## Export and backups

**Export** in the toolbar saves to your Downloads folder:
- **Full backup (.json):** everything, including tags, notes, dates and archived state. Restore it into an empty database with `bookman restore FILE.json`.
- **For Safari (.html):** a standard bookmarks file Safari can import. It leaves out your tags and notes, and archived bookmarks.

Bookman also keeps the **last 3 databases** in `backups/`, saved before every import and upgrade. To go back to one, use **Settings › Backups** (see [Settings](#settings)).
If your data folder isn't backed up, export a full backup now and then and keep it somewhere else. Bookman reminds you after 30 days.

## Site icons
Icons are **off until you turn them on.** Bookman asks once, when you first have bookmarks, and you can change your answer in **Settings** or with `bookman icons on` / `bookman icons off`.
- **What turning them on reveals:** to find a site's icon, Bookman contacts that site directly. Each site, your DNS provider and anyone who can watch your network (such as your ISP) can see which sites you have bookmarked. Links that use `http://` are fetched unencrypted. Nothing else is sent: no titles, tags, notes or full links.
- **They look like Safari:** icon requests identify themselves as Safari on a Mac. Some sites refuse or change their reply for unfamiliar software, and naming Bookman would tell every site you've bookmarked that you use Bookman. A common browser name blends in with ordinary visits.
- **Off means off:** with icons off, Bookman makes no connections outside your Mac. Icons already fetched stay stored and shown.
- **How they're fetched:** each site's icon is fetched once, directly from that site, and stored in the database. A site that already has an icon is never asked again.
- **Missing icons:** sites with no icon, or that didn't respond, show a coloured letter instead and are retried every 7 days.
- **Your own network is never contacted:** devices such as your router, printer or NAS, and other services on this Mac. This holds even if a bookmarked site tries to send Bookman there, through an icon link in its page, a redirect, or a name that leads to a local address: Bookman checks every address before connecting and refuses local ones. If you use a proxy (set in System Settings), the proxy looks up the addresses, so this last check is up to the proxy.
- **On demand:** `bookman icons` fetches any missing icons now, even while background fetching is off.

## Commands

**Commands you'll use**

| Command | Does |
|---|---|
| `bookman` | Start Bookman if needed and open it in Safari |
| `bookman help` | Show every command |
| `bookman ingest [safari\|chrome\|firefox\|all] [--yes]` | Bring in bookmarks straight from the browsers: preview, or apply with `--yes` |

**Other commands**

| Command | Does |
|---|---|
| `bookman import FILE [--chrome] [--yes]` | Preview, or apply, an import from a copied or exported file |
| `bookman icons [on\|off]` | Fetch missing site icons now (contacts each bookmarked site), or turn background fetching on or off |
| `bookman restore FILE.json` | Load a full backup into an empty database |
| `bookman where` | Show the data folder in use |
| `bookman install [--data DIR]` | Add the command and the two Spotlight apps (in `~/Applications`), and optionally choose the data folder |
| `bookman uninstall` | Remove the command and apps. Your data is kept: delete it first with **Settings › Delete all data**, or remove the data folder. |
| `bookman serve` | Run the server in the foreground (for troubleshooting) |

## Data folder

Bookman never stores data in the code folder. It uses the first of:
1. `$BOOKMAN_DATA`
2. the path saved in `~/.config/bookman/data-dir` (set with `bookman install --data DIR`)
3. `~/Library/Application Support/Bookman`

```
bookman.db     bookmarks, tags, notes, rules and site icons
backups/       the last 3 databases, saved before each import or upgrade
bookman.log    start/stop messages and errors (never URLs)
server-key     while Bookman runs: a random key that lets `bookman` recognise it as yours
imports/       a suggested place for Bookmarks.plist copies and export files
```

While Bookman is saving a change you may briefly see `bookman.db-journal` beside the database. Leave it: if the Mac stops mid-save, SQLite uses it to undo the half-finished change the next time Bookman opens. Each time Bookman opens, it checks that the database is undamaged. If it isn't, Bookman refuses to open it, rather than make it worse, and says how to put back the newest backup. Keep the data folder on this Mac's own disk, not on a network drive: SQLite's locking isn't reliable over network file systems.

## Security and privacy
- **Local only:** it listens on 127.0.0.1, so other computers can't connect.
- **One Bookman per account:** each account on the Mac uses its own port (47000 plus its user ID, for example 47501), and `bookman` only opens a Bookman that proves it belongs to your account. So on a shared Mac, nobody lands in someone else's Bookman by accident. If the port is taken, set `BOOKMAN_PORT` to use another.
- **Other accounts on this Mac can connect while Bookman is running.** Other computers can't, but any user account or program on this Mac can read and change your bookmarks through Bookman's local address while it runs. The token below only stops websites: Bookman's page hands it to anything on this Mac that asks. Your data folder itself stays private to you.
  - **On a Mac only you use,** this adds nothing: programs running as you can already read your files.
  - **On a Mac shared with other accounts,** close the Bookman tab when you're done. Bookman stops within 10 minutes, and nothing can be read through it after that.
- **Protected from websites:** other websites open in your browser can't read or change your bookmarks.
  - Every request must carry a random token that's new each time Bookman starts.
  - Requests must come from Bookman's own page. Host, Origin and Sec-Fetch-Site are checked, which also blocks DNS-rebinding attacks.
- **Strict Content-Security-Policy:** the page can't load scripts, images or anything else from outside, and every title and note is shown as plain text, never as HTML.
- **No network use unless you allow it:** the only outgoing connections fetch site icons, directly from each site and with no third-party services, and only after you turn icons on. A firewall such as Little Snitch can confirm this.
- **Private files:** the data folder is readable only by your user account (permissions 700 and 600). Turn on FileVault to encrypt the disk.
- **Nothing sensitive logged:** requests, URLs and titles are never written to the log.
- **You can delete it:** **Settings** deletes backups, the log, site icons, or all data. Deleted rows are overwritten in the database file.

### Full Disk Access: understand it before granting it
Full Disk Access isn't limited to bookmarks. It lets the app you grant it to read nearly everything in your account: mail, messages, other apps' data and every browser's history.
- **What Bookman reads with it:** only the three bookmark files listed under [Ingest](#ingest-read-browsers-directly). Check this in `read_browser` and `browser_files` in `bookman.py`.
- **Granted to Terminal,** it applies to *everything* you run in Terminal, not just Bookman. Granting it to **Bookman Ingest** alone is narrower. That app runs only `bookman ingest all --yes`; its AppleScript is in `cmd_install`.
- **It trusts the code folder.** Bookman Ingest runs whatever `bookman.py` in this folder contains, with Full Disk Access. So anything that can change files in this folder could gain that access the next time you run Bookman Ingest. Keep the folder somewhere only you write to, and review changes before running them. The launcher runs Python in isolated mode (`-I`), so Python's environment variables, your personal Python packages and stray files beside `bookman.py` can't add code.
- **The Bookman server never needs it.** Only ingest does.
- **You can avoid it entirely:** copy `Bookmarks.plist` in Finder, or export from Chrome or Firefox, and import the file.
- **To revoke it,** turn the switch off in System Settings at any time. Bookman keeps working; only ingest from Safari stops.

### Open source: what you're running
- **Shipped only as source.** Every part of Bookman is plain text you can read before running it: `bookman.py`, the `static/` files and the `bookman` launcher. There's no binary, installer, package download or auto-update.
- **Apps built on your Mac.** The Spotlight apps aren't shipped. `bookman install` builds them with Apple's `osacompile` from a few lines of AppleScript, shown in `cmd_install`. They only call the `bookman` launcher in this folder.
- **Nothing extra to install.** It runs on Apple's own Python with only the standard library, so no third-party code is downloaded.
- **Changes are yours to review.** Updating means pulling new source, which you can read (`git diff`) before running.

## Development

```
bookman          launcher (always uses /usr/bin/python3)
bookman.py       server, storage, imports and command line
static/          index.html, help.html, app.js and app.css (no build step)
tests/           unit and HTTP tests
```

Run the tests with:

```sh
/usr/bin/python3 -m unittest discover -s tests
```

The tests use temporary folders and a local test server. They never touch your data or the internet.

To check how Bookman behaves on a genuinely full disk, run `/usr/bin/python3 tests/full_disk_check.py`. It creates a tiny temporary disk image (hidden from Finder), fills it, runs Bookman's jobs against a throwaway data folder on it, then removes the image. Your data and your own disk aren't involved.
Database changes are applied automatically when Bookman starts, after a backup.

## Limitations
- **macOS only, with Safari as the interface.** Reading Safari's bookmarks directly needs Full Disk Access; without it, updates go through a copied `Bookmarks.plist` or an export.
- **One-way:** changes made in Bookman aren't written back to Safari.
- **No sync:** there's no syncing between Macs, by design.

## License

MIT. Copyright (c) 2026 Eric Hestenes. See [LICENSE](LICENSE).
