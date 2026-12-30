# Brasil Scout data

Match stats for Brazilian players in Europe, collected every hour for a personal, non-commercial fan site.

- `data/days/` has one file per match day, with a rating worked out from each player's stats
- `data/next.json` and `data/scoreboard.json` have coming games and the latest scores
- `photos/` has free photos from Wikimedia Commons. The author and licence of each one are in `data/photos.json`

Stats come from public ESPN and UEFA match pages. This project isn't connected to either of them, and there are no birth dates in here, only ages.

To run it by hand, open **Actions**, choose **Collect** and click **Run workflow**.

The workflow is scheduled at minute 17 of each hour. The recent scoreboards are checked on every run. The next ten days are refreshed every six hours or on a change of UTC date. `data/summary.json` records the last update and the latest request failure count. A missing match lineup will be tried again while the game remains in the recent window. New Commons photos need a human identity and license check before use. This repository supplies data only.
