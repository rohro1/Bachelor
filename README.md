# Bachelor

Private video library. `channels.txt` lists the Febspot channels; `engine/sync.py` mirrors them into
this repo's GitHub release assets, keeps the best copy of each episode, and publishes `data/library.json`
plus the `site/` player to GitHub Pages. Older episodes are still served from the former storage repo's
release files (URLs inside `data/library.json`), so that repo must stay public and intact.
