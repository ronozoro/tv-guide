# tv-guide

A TV guide as one small SQLite file, rebuilt every day by GitHub: what runs on about 18,000 channels in 48 countries, today and the next three days.

**Download:** `https://github.com/ronozoro/tv-guide/releases/download/latest/guide.db.gz`

- Programmes come from the free XMLTV files of [epgshare01.online](https://epgshare01.online), real matches from ESPN's public scoreboards, Egypt's football with its channels from [FilGoal](https://www.filgoal.com), club logos ESPN does not have from [TheSportsDB](https://www.thesportsdb.com).
- The matches also correct a guide whose clock is wrong, fill in who plays where a guide only says "NBA Basketball", and tell which channels show a match live.
- A source that fails for a day is taken from the last file.

The tables are described at the top of `build.py`. `python3 build.py guide.db.gz` makes the file, `python3 build.py` alone runs the self-check. Python 3.12, no packages.
